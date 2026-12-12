"""MG-149: na een herstart of stroomstoring geen vals SQLite-conflict meer (ZFS geeft de dataset
een nieuw ``st_dev``), meldingen met webpagina en exact commando, en de keuze veilig op de
probleempagina (aanmelding of eenmalige herstelcode, CSRF, Origin, grootte, rem).

De HTTP-tests draaien zonder PostgreSQL; de tests van de toestandsmachine en van de
beheerderscontrole gebruiken het echte PostgreSQL 18-cluster van ``test_pg_omzetting``.
"""
from __future__ import annotations

import http.client
import os
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

import pytest
import test_pg_omzetting as s5
from test_pg_export import _export_proces
from test_pg_omzetting import (
    ENCODER_MIGRATIES,
    Kill,
    _bronsets,
    _kill_na,
    _met_export,
    _meta,
    _q,
    bron_afdruk,
    maak_kern,
    zet_om,
)

from mediaguard import aio
from mediaguard.auth import hash_password
from mediaguard.maintenance import bundle
from mediaguard.pg import export, omzetting, status

COMMANDO = "/opt/venv/bin/python -m mediaguard.pg.status kies pg --bevestig"
cluster, omg = s5.cluster, s5.omg  # fixtures: het echte PostgreSQL 18-cluster
IDENT = {"core": [10, 1, 2, 3], "core_wal": None, "encode": [10, 4, 5, 6], "encode_wal": None}


# -- 1. sqlite_identiteit_gelijk ------------------------------------------------------------------
def _met(**kw):
    return {**IDENT, **kw}


def test_identiteit_gelijk_negeert_st_dev_ook_3_tegen_4_velden():
    assert status.sqlite_identiteit_gelijk(IDENT, IDENT)
    assert status.sqlite_identiteit_gelijk(IDENT, _met(core=[99, 1, 2, 3], encode=[77, 4, 5, 6]))
    assert status.sqlite_identiteit_gelijk(IDENT, _met(core=[1, 2, 3], encode=(4, 5, 6)))
    assert status.sqlite_identiteit_gelijk(_met(core=[1, 2, 3]), _met(core=[5, 1, 2, 3]))


@pytest.mark.parametrize("ander", [
    _met(core=[10, 9, 2, 3]),          # st_ino
    _met(core=[10, 1, 9, 3]),          # st_size
    _met(core=[10, 1, 2, 9]),          # st_mtime_ns
    _met(core=None),                   # bestand verdwenen
    _met(core_wal=[10, 7, 0, 1]),      # nieuw bestand
    _met(core=[1, 2]),                 # andere vorm
    _met(core=[0, 1, 2, 3, 4]),
    _met(core="1,2,3"),
    {k: v for k, v in IDENT.items() if k != "encode_wal"},  # ontbrekende sleutel
    {**IDENT, "extra": None},
    None, [], "x",
])
def test_identiteit_ongelijk_bij_echte_wijziging_of_andere_vorm(ander):
    assert not status.sqlite_identiteit_gelijk(IDENT, ander)
    assert not status.sqlite_identiteit_gelijk(ander, IDENT)


def test_identiteit_van_echte_bestanden_formaat_ongewijzigd(tmp_path):
    (tmp_path / "core").mkdir()
    (tmp_path / "core" / "mediaguard.db").write_bytes(b"x")
    ident = status.sqlite_identiteit(tmp_path)
    info = os.lstat(tmp_path / "core" / "mediaguard.db")
    assert ident["core"] == [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]
    assert ident["encode"] is None and status.FORMAAT == 1


# -- 2./3. toestandsmachine bij een herstart (echt PostgreSQL) ------------------------------------
def _herstart(monkeypatch, delta: int = 7) -> None:
    """Bootst een ZFS-herstart na: elk bestaand bestand krijgt een ander ``st_dev``."""
    echt = status.sqlite_identiteit

    def na_herstart(config):  # type: ignore[no-untyped-def]
        return {k: None if v is None else [v[0] + delta, *v[1:]]
                for k, v in echt(config).items()}

    monkeypatch.setattr(status, "sqlite_identiteit", na_herstart)


def _tokens(config: Path) -> list:
    return [status.lees_bestand(p) for p in status.bestanden(config)]


def test_herstart_met_ander_st_dev_start_op_pg_en_werkt_token_bij(omg, monkeypatch):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    oud = _meta(cl)["sqlite"]
    voor = bron_afdruk(config)
    _herstart(monkeypatch)
    nieuw = status.sqlite_identiteit(config)
    assert nieuw != oud and status.sqlite_identiteit_gelijk(nieuw, oud)

    besluit = status.beslis(config, cl)
    assert besluit.soort == "pg", besluit.reden
    assert status.ST_DEV_MELDING in besluit.log
    assert besluit.log.count(status.ST_DEV_MELDING) == 1
    assert _meta(cl)["sqlite"] == nieuw and _meta(cl)["export"] is None
    assert all(t["sqlite"] == nieuw for t in _tokens(config))
    assert bron_afdruk(config) == voor  # alleen ge-stat, niets aangeraakt
    assert status.lees_wacht(config) is None
    # de volgende start: alles gelijk, geen bijwerking meer
    besluit = status.beslis(config, cl)
    assert besluit.soort == "pg" and status.ST_DEV_MELDING not in besluit.log


def test_herstart_met_export_trekt_export_in_met_nieuwe_identiteit(omg, monkeypatch):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    _met_export(cl, config, rij_in_sqlite=True)
    _herstart(monkeypatch)
    nieuw = status.sqlite_identiteit(config)
    besluit = status.beslis(config, cl)
    assert besluit.soort == "pg", besluit.reden
    assert status.ST_DEV_MELDING in besluit.log and any("ingetrokken" in r for r in besluit.log)
    meta = _meta(cl)
    assert meta["export"] is None and meta["sqlite"] == nieuw
    assert all(t["export"] is None and t["sqlite"] == nieuw for t in _tokens(config))
    assert status.beslis(config, cl).soort == "pg"


def test_herstart_zonder_tokenbestanden_herschrijft_ze_met_nieuwe_identiteit(omg, monkeypatch):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    for path in status.bestanden(config):
        path.unlink()
    _herstart(monkeypatch)
    nieuw = status.sqlite_identiteit(config)
    besluit = status.beslis(config, cl)
    assert besluit.soort == "pg", besluit.reden
    assert status.ST_DEV_MELDING in besluit.log
    assert _meta(cl)["sqlite"] == nieuw
    assert all(t["sqlite"] == nieuw for t in _tokens(config))


def test_keuze_van_voor_de_herstart_blijft_geldig(omg, monkeypatch):
    monkeypatch.delenv("PUID", raising=False)
    cl, config, werk = omg
    maak_kern(config, "1.3.6")
    zet_om(cl, config, werk)
    (config / "core" / "mediaguard.db-wal").write_bytes(b"")  # echt gewijzigd
    assert status.beslis(config, cl).soort == "conflict"
    assert status._kies(config, "pg") == 0
    _herstart(monkeypatch)  # stroomstoring tussen kiezen en uitvoeren
    besluit = status.beslis(config, cl, status.lees_keuze(config))
    assert besluit.soort == "pg", besluit.reden


@pytest.mark.parametrize("wijziging", ["mtime", "grootte", "weg", "nieuw"])
def test_echte_wijziging_blijft_conflict_met_webpagina_en_commando(omg, monkeypatch, wijziging):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    db = config / "core" / "mediaguard.db"
    if wijziging == "mtime":
        info = db.stat()
        os.utime(db, ns=(info.st_atime_ns, info.st_mtime_ns + 10**9))
    elif wijziging == "grootte":
        with db.open("ab") as f:
            f.write(b"\0" * 512)
    elif wijziging == "weg":
        db.unlink()
    else:
        (config / "core" / "mediaguard.db-wal").write_bytes(b"")
    _herstart(monkeypatch)  # ook samen met een herstart: strikt
    oud = _meta(cl)["sqlite"]
    besluit = status.beslis(config, cl)
    assert besluit.soort == "conflict"
    assert besluit.keuzes == ("pg", "sqlite")
    assert COMMANDO in besluit.reden
    assert "/opt/venv/bin/python -m mediaguard.pg.status kies sqlite --bevestig" in besluit.reden
    assert ("MediaGuard-webpagina (beheerder-aanmelding of herstelcode uit het containerlog)"
            in besluit.reden)
    assert status.ST_DEV_MELDING not in besluit.log
    assert _meta(cl)["sqlite"] == oud  # niets bijgewerkt
    wacht = status.lees_wacht(config)
    assert wacht is not None and COMMANDO in wacht["reden"] and wacht["keuzes"] == ["pg", "sqlite"]


def test_beheerderscontrole_tegen_core_users(omg):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    _q(cl, "DELETE FROM core.users")
    for naam, rol, uit in (("beheer", "admin", 0), ("uitgezet", "admin", 1),
                           ("operator", "operator", 0)):
        _q(cl, "INSERT INTO core.users (username, password_hash, role, disabled, created_at) "
               "VALUES (%s, %s, %s, %s, 'nu')", naam, hash_password("lang-geheim-1"), rol, uit)
    env = {"MG_AIO_CONFIG": str(config), "MG_PG_BIN": str(cl.bin),
           "MG_PG_SOCKET_DIR": str(cl.socket_dir)}
    controleer, heeft = aio._pg_beheerders(env)
    assert heeft()
    assert controleer("beheer", "lang-geheim-1")
    assert not controleer("beheer", "lang-geheim-2")
    assert not controleer("uitgezet", "lang-geheim-1")
    assert not controleer("operator", "lang-geheim-1")
    assert not controleer("onbekend", "lang-geheim-1")
    _q(cl, "UPDATE core.users SET disabled = 1 WHERE role = 'admin'")
    assert not heeft()
    weg = {**env, "MG_PG_SOCKET_DIR": str(cl.socket_dir.with_name("weg"))}
    controleer, heeft = aio._pg_beheerders(weg)
    assert not heeft() and not controleer("beheer", "lang-geheim-1")


def _pg_env(cl, config: Path) -> dict[str, str]:  # type: ignore[no-untyped-def]
    return {"MG_AIO_CONFIG": str(config), "MG_PG_BIN": str(cl.bin),
            "MG_PG_SOCKET_DIR": str(cl.socket_dir)}


def _beheerder(cl, naam: str, wachtwoord_hash: str, totp: int | None = None) -> None:  # type: ignore[no-untyped-def]
    _q(cl, "INSERT INTO core.users (username, password_hash, role, disabled, created_at) "
           "VALUES (%s, %s, 'admin', 0, 'nu')", naam, wachtwoord_hash)
    if totp is not None:
        _q(cl, "INSERT INTO core.user_totp (user_id, enabled, created_at) SELECT id, %s, 'nu' "
               "FROM core.users WHERE username = %s", totp, naam)


def test_beheerder_met_2fa_niet_via_wachtwoord_maar_herstelcode(omg, capsys):
    """H2: de wachtwoordroute omzeilt nooit 2FA; zijn alle beheerders met 2FA, dan de
    herstelcode uit het log."""
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    _q(cl, "DELETE FROM core.users")
    _beheerder(cl, "met2fa", hash_password("lang-geheim-1"), totp=1)
    _beheerder(cl, "uitgezet2fa", hash_password("lang-geheim-1"), totp=0)
    controleer, heeft = aio._pg_beheerders(_pg_env(cl, config))
    assert not controleer("met2fa", "lang-geheim-1")
    assert controleer("uitgezet2fa", "lang-geheim-1")  # 2FA-rij uit: telt als zonder 2FA
    assert heeft()
    _q(cl, "UPDATE core.user_totp SET enabled = 1")
    assert not heeft() and not controleer("uitgezet2fa", "lang-geheim-1")
    # de probleempagina valt dan terug op de herstelcode; een wachtwoord helpt niet
    status.schrijf_wacht(config, status.Besluit("conflict", "c", keuzes=("pg", "sqlite"),
                                                database_id="db-2fa"),
                         status.sqlite_identiteit(config))
    srv = aio._ProblemServer(0, config=config, host="127.0.0.1", auth_verifier=controleer,
                             has_admin_fn=heeft)
    try:
        csrf = _csrf(srv)
        _, _, page = _verzoek(srv, "GET")
        assert "name=herstelcode" in page and "name=wachtwoord" not in page
        assert _post(srv, {"keuze": "pg", "csrf_token": csrf, "gebruikersnaam": "met2fa",
                           "wachtwoord": "lang-geheim-1"})[0] == 401
        assert _geen_keuze(config)
    finally:
        srv.close()
    assert len(re.findall("Herstelcode voor de webpagina", capsys.readouterr().out)) == 1
    # een oudere/minimale database zonder core.user_totp: gewone controle
    _q(cl, "DROP TABLE core.user_totp")
    assert heeft() and controleer("met2fa", "lang-geheim-1")


def test_onbekende_naam_kost_ook_scrypt_en_kapotte_hash_is_geen_aanmelding(omg, monkeypatch):
    """L2: geen looptijdverschil tussen bekende en onbekende namen; L3: een kapotte hash
    (binascii.Error) geeft False, geen afgebroken verbinding."""
    import mediaguard.auth as auth

    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    _q(cl, "DELETE FROM core.users")
    _beheerder(cl, "kapot", "scrypt$abc$abc")
    _beheerder(cl, "met2fa", hash_password("lang-geheim-1"), totp=1)
    controleer, _heeft = aio._pg_beheerders(_pg_env(cl, config))
    assert not controleer("kapot", "lang-geheim-1")
    echt, hashes = auth.verify_password, []
    monkeypatch.setattr(auth, "verify_password",
                        lambda w, h: hashes.append(h) or echt(w, h))
    assert not controleer("onbekend", "lang-geheim-1")
    assert not controleer("met2fa", "lang-geheim-1")
    assert hashes == [aio._NEPHASH, aio._NEPHASH]  # scrypt liep, tegen de vaste hash


# -- 4. de probleempagina over echte HTTP ---------------------------------------------------------
WACHTWOORD = "juist-wachtwoord-1"
XSS = "<script>alert(1)</script>\"'"


def _conflict(config: Path, keuzes=("pg", "sqlite")) -> None:
    status.schrijf_wacht(config, status.Besluit("conflict", f"reden {XSS}", keuzes=keuzes,
                                                database_id="db-1"),
                         status.sqlite_identiteit(config))


@pytest.fixture
def appdata(tmp_path, monkeypatch):
    monkeypatch.delenv("PUID", raising=False)
    monkeypatch.delenv("PGID", raising=False)
    config = tmp_path / "config"
    (config / "core").mkdir(parents=True)
    (config / "core" / "mediaguard.db").write_bytes(b"sqlite")
    return config


@pytest.fixture
def maak_server(appdata):
    servers: list[aio._ProblemServer] = []

    def maak(*, beheerder: bool | None = True, conflict: bool = True, keuzes=("pg", "sqlite"),
             config: Path | None = appdata):
        if conflict:
            _conflict(appdata, keuzes)
        heeft = None if beheerder is None else (lambda: beheerder)
        srv = aio._ProblemServer(0, config=config, host="127.0.0.1", wakeup=threading.Event(),
                                 has_admin_fn=heeft,
                                 auth_verifier=lambda u, p: u == "beheer" and p == WACHTWOORD)
        srv.body = aio.problem_page([f"reden {XSS}"])  # zoals show() het doet
        servers.append(srv)
        return srv

    yield maak
    for srv in servers:
        srv.close()


def _poort(srv) -> int:  # type: ignore[no-untyped-def]
    return srv.server.server_address[1]


def _verzoek(srv, methode: str, pad: str = "/", body: bytes | None = None,  # type: ignore[no-untyped-def]
             koppen: dict[str, str] | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", _poort(srv), timeout=10)
    try:
        conn.request(methode, pad, body=body, headers=koppen or {})
        r = conn.getresponse()
        return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read().decode()
    finally:
        conn.close()


def _csrf(srv) -> str:  # type: ignore[no-untyped-def]
    code, _, page = _verzoek(srv, "GET")
    assert code == 503
    return re.search(r'name=csrf_token value="([^"]+)"', page).group(1)


def _post(srv, velden: dict[str, str], koppen: dict[str, str] | None = None):  # type: ignore[no-untyped-def]
    return _verzoek(srv, "POST", "/pg-keuze", urlencode(velden).encode(), {
        "Content-Type": "application/x-www-form-urlencoded",
        "Origin": f"http://127.0.0.1:{_poort(srv)}", "Sec-Fetch-Site": "same-origin",
        **(koppen or {})})


def _geldig(srv, keuze: str = "pg", **extra: str) -> dict[str, str]:  # type: ignore[no-untyped-def]
    return {"keuze": keuze, "gebruikersnaam": "beheer", "wachtwoord": WACHTWOORD,
            "csrf_token": _csrf(srv), **extra}


def _geen_keuze(config: Path) -> bool:
    return not (config / "core" / status.KEUZE_BESTAND).exists()


def test_get_toont_keuzes_csrf_en_veiligheidskoppen(maak_server):
    srv = maak_server()
    code, koppen, page = _verzoek(srv, "GET")
    assert code == 503
    for naam, waarde in aio.VEILIGHEIDSKOPPEN.items():
        assert koppen[naam.lower()] == waarde
    assert "form-action 'self'" in koppen["content-security-policy"]
    assert 'value="pg"' in page and 'value="sqlite"' in page
    assert 'value="tokenbestanden-herstellen"' not in page
    assert "aanbevolen" in page and "backups/voor-terugzetten" in page
    assert re.search(r'name=csrf_token value="[A-Za-z0-9_-]{32}"', page)
    assert "name=bevestig_naam" in page and "name=wachtwoord" in page
    assert "<script>" not in page and "&lt;script&gt;alert(1)&lt;/script&gt;&quot;&#x27;" in page
    assert "http-equiv=refresh" not in page  # niet verversen terwijl iemand typt
    code, koppen, body = _verzoek(srv, "HEAD")
    assert code == 503 and body == "" and koppen["x-frame-options"] == "DENY"


def test_zonder_conflict_geen_formulier_en_post_409(maak_server, appdata):
    srv = maak_server(conflict=False)
    code, _, page = _verzoek(srv, "GET")
    assert code == 503 and "/pg-keuze" not in page and "http-equiv=refresh" in page
    code, _, _ = _post(srv, {"keuze": "pg", "csrf_token": "x"})
    assert code == 409 and _geen_keuze(appdata)


def test_zonder_config_gedraagt_zich_als_vroeger(maak_server, appdata):
    srv = maak_server(config=None)
    code, _, page = _verzoek(srv, "GET")
    assert code == 503 and "/pg-keuze" not in page
    assert _post(srv, {"keuze": "pg"})[0] == 404 and _geen_keuze(appdata)


@pytest.mark.parametrize("koppen", [
    {"Origin": "https://evil.example"},
    {"Origin": "http://127.0.0.1:1"},
    {"Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Site": "same-site"},
    {"Origin": "null", "Referer": "https://evil.example/x"},
])
def test_cross_origin_geweigerd(maak_server, appdata, koppen):
    srv = maak_server()
    code, _, page = _post(srv, _geldig(srv), koppen)
    assert code == 403 and "Geweigerd" in page and _geen_keuze(appdata)
    assert not srv.wakeup.is_set()


@pytest.mark.parametrize("token", [None, "", "verkeerd"])
def test_ontbrekend_of_verkeerd_csrf_token(maak_server, appdata, token):
    srv = maak_server()
    velden = _geldig(srv)
    if token is None:
        del velden["csrf_token"]
    else:
        velden["csrf_token"] = token
    assert _post(srv, velden)[0] == 403 and _geen_keuze(appdata)


@pytest.mark.parametrize("anders", ["database_id", "sqlite", "keuzes"])
def test_csrf_token_van_een_vorig_conflict_geweigerd(maak_server, appdata, anders):
    srv = maak_server()
    velden = _geldig(srv)
    if anders == "database_id":
        status.schrijf_wacht(appdata, status.Besluit("conflict", "r", keuzes=("pg", "sqlite"),
                                                     database_id="db-2"),
                             status.sqlite_identiteit(appdata))
    elif anders == "sqlite":
        (appdata / "core" / "mediaguard.db").write_bytes(b"sqlite, maar anders")
        _conflict(appdata)
    else:
        _conflict(appdata, ("pg",))
    assert _post(srv, velden)[0] == 403 and _geen_keuze(appdata)


def _met_ander_st_dev(ident: dict) -> dict:
    return {k: None if v is None else [v[0] + 3, *v[1:]] for k, v in ident.items()}


def _codes(capsys) -> list[str]:  # type: ignore[no-untyped-def]
    return re.findall(r"Herstelcode voor de webpagina: ([0-9A-F]{4}-[0-9A-F]{4})",
                      capsys.readouterr().out)


@pytest.mark.parametrize("beheerder", [True, False])
def test_bewakerronde_tussen_get_en_post_houdt_token_en_code_geldig(maak_server, appdata,
                                                                    capsys, beheerder):
    """H1: de bewaker schrijft elke 30 s dezelfde toestand; zolang het conflict gelijk blijft
    (ook met een andere reden of alleen een ander st_dev) blijven token en code geldig."""
    srv = maak_server(beheerder=beheerder)
    velden = _geldig(srv)
    op = status.lees_wacht(appdata)["op"]
    time.sleep(1.1)  # nu() geeft een ander tijdstip
    _conflict(appdata)  # bewakerronde, ongewijzigd: niet herschreven
    status.schrijf_wacht(appdata, status.Besluit("conflict", "andere reden", keuzes=("pg",
                                                 "sqlite"), database_id="db-1"),
                         _met_ander_st_dev(status.sqlite_identiteit(appdata)))
    assert status.lees_wacht(appdata)["op"] == op
    assert status.lees_wacht(appdata)["reden"] == "andere reden"
    _verzoek(srv, "GET")  # de pagina opnieuw geladen in een ander tabblad: zelfde token
    if not beheerder:
        (code,) = _codes(capsys)  # één code, ook na de ronde en de tweede GET
        velden = {"keuze": "pg", "csrf_token": velden["csrf_token"], "herstelcode": code}
    assert _post(srv, velden)[0] == 303
    assert status.lees_keuze(appdata)["keuze"] == "pg" and srv._fouten == {}
    assert _codes(capsys) == []


def test_schrijf_wacht_herschrijft_niet_zonder_wijziging(appdata):
    _conflict(appdata)
    pad = appdata / "core" / status.WACHT_BESTAND
    voor = pad.stat().st_ino
    _conflict(appdata)
    assert pad.stat().st_ino == voor  # niet opnieuw geschreven (atomisch = nieuwe inode)


def test_echte_bewakerronde_met_beslis_houdt_herstelcode_geldig(omg, monkeypatch, capsys):
    """H1 + M2 met het echte cluster: de code staat in het log zodra de bewaker het conflict
    toont, en blijft geldig na een volgende ronde van ``beslis``."""
    monkeypatch.delenv("PUID", raising=False)
    monkeypatch.delenv("PGID", raising=False)
    cl, config, werk = omg
    maak_kern(config, "1.3.6")
    zet_om(cl, config, werk)
    (config / "core" / "mediaguard.db-wal").write_bytes(b"")  # echt gewijzigd
    assert status.beslis(config, cl).soort == "conflict"
    srv = aio._ProblemServer(0, config=config, host="127.0.0.1", wakeup=threading.Event(),
                             has_admin_fn=lambda: False)
    try:
        srv.bereid_voor()  # zoals show() na elke ronde
        (code,) = _codes(capsys)  # al vóór iemand de pagina opent
        csrf = _csrf(srv)
        op = status.lees_wacht(config)["op"]
        time.sleep(1.1)
        assert status.beslis(config, cl).soort == "conflict"  # de volgende ronde (30 s)
        srv.bereid_voor()
        assert status.lees_wacht(config)["op"] == op and _codes(capsys) == []
        resp = _post(srv, {"keuze": "pg", "csrf_token": csrf, "herstelcode": code})
        assert resp[0] == 303, resp[2]
    finally:
        srv.close()
    assert status.beslis(config, cl, status.lees_keuze(config)).soort == "pg"


def test_herstelcode_staat_in_het_log_voor_de_eerste_get(maak_server, appdata, capsys):
    """M2: zonder beheerder voor de wachtwoordroute logt de bewakerronde de code meteen."""
    srv = maak_server(beheerder=False)
    srv.bereid_voor()
    srv.bereid_voor()
    (code,) = _codes(capsys)
    _verzoek(srv, "GET")
    assert _codes(capsys) == []
    velden = {"keuze": "pg", "csrf_token": _csrf(srv), "herstelcode": code}
    assert _post(srv, velden)[0] == 303
    met = maak_server(beheerder=True)  # wachtwoordroute: geen code in het log
    met.bereid_voor()
    geen = maak_server(beheerder=False, conflict=False)
    (appdata / "core" / status.WACHT_BESTAND).unlink()
    geen.bereid_voor()  # niets te kiezen: geen code
    assert _codes(capsys) == []


def test_keuze_hint_noemt_de_herstelcode():
    assert "(beheerder-aanmelding of herstelcode uit het containerlog)" in \
        status.keuze_hint(("pg", "sqlite"))
    hint = status.keuze_hint(("cluster-weggooien",))
    assert "(herstelcode uit het containerlog)" in hint and "beheerder" not in hint
    assert "kies cluster-weggooien --bevestig" in hint


@pytest.mark.parametrize("kop", ["CF-Connecting-IP", "cf-connecting-ip", "X-Forwarded-For",
                                 "x-forwarded-for", "Forwarded", "X-Real-IP"])
def test_post_via_tunnel_of_proxy_geweigerd(maak_server, appdata, kop):
    """H2 + M1: alleen rechtstreeks vanaf het LAN; telt niet als fout voor andere clients."""
    srv = maak_server()
    code, _, page = _post(srv, _geldig(srv), {kop: "203.0.113.9"})
    assert code == 403 and "alleen rechtstreeks vanaf het lokale netwerk (LAN)" in page
    assert _geen_keuze(appdata) and not srv.wakeup.is_set() and srv._fouten == {}
    assert _post(srv, _geldig(srv))[0] == 303  # rechtstreeks: gewoon


def _post_ruw(srv, velden: dict[str, str], koppen: dict[str, str]):  # type: ignore[no-untyped-def]
    return _verzoek(srv, "POST", "/pg-keuze", urlencode(velden).encode(),
                    {"Content-Type": "application/x-www-form-urlencoded", **koppen})


def test_origin_null_alleen_met_sec_fetch_site_same_origin(maak_server, appdata):
    """L1: Referrer-Policy same-origin; 'Origin: null' zonder same-origin-melding: 403."""
    srv = maak_server()
    assert aio.VEILIGHEIDSKOPPEN["Referrer-Policy"] == "same-origin"
    assert _post_ruw(srv, _geldig(srv), {"Origin": "null"})[0] == 403
    assert _post_ruw(srv, _geldig(srv), {"Origin": "null", "Sec-Fetch-Site": "none"})[0] == 403
    assert _geen_keuze(appdata)
    assert _post_ruw(srv, _geldig(srv), {"Origin": "null",
                                         "Sec-Fetch-Site": "same-origin"})[0] == 303


def test_verkeerd_wachtwoord_401_en_na_vijf_fouten_429(maak_server, appdata):
    srv = maak_server()
    for _ in range(5):
        code, _, page = _post(srv, _geldig(srv, wachtwoord="fout"))
        assert code == 401 and "niets vastgelegd" in page and WACHTWOORD not in page
    code, _, page = _post(srv, _geldig(srv))  # ook het juiste wachtwoord: eerst afkoelen
    assert code == 429 and "Te veel" in page
    assert _geen_keuze(appdata) and not srv.wakeup.is_set()


def test_rem_vergeet_na_een_minuut_en_blijft_begrensd(maak_server, monkeypatch):
    srv = maak_server()
    nu = [1000.0]
    monkeypatch.setattr(aio.time, "monotonic", lambda: nu[0])
    for i in range(50):
        srv._fout(f"10.0.0.{i}")
    for _ in range(5):
        srv._fout("10.0.0.99")
    assert srv._te_vaak("10.0.0.99", nu[0])
    nu[0] += aio.FOUT_VENSTER + 1
    assert not srv._te_vaak("10.0.0.99", nu[0]) and srv._fouten == {}


def test_geldige_keuze_pg_legt_vast_en_wekt_de_bewaker(maak_server, appdata, capsys):
    srv = maak_server()
    velden = _geldig(srv)
    code, koppen, _ = _post(srv, velden)
    assert code == 303 and koppen["location"] == "/?keuze=pg"
    keuze = status.lees_keuze(appdata)
    assert keuze["keuze"] == "pg" and keuze["bevestigd"] is True
    assert keuze["database_id"] == "db-1"
    assert keuze["sqlite"] == status.sqlite_identiteit(appdata)
    assert oct((appdata / "core" / status.KEUZE_BESTAND).stat().st_mode & 0o777) == "0o600"
    assert not list((appdata / "core").glob(".*.tmp"))  # atomisch: geen restanten
    assert srv.wakeup.is_set()
    assert WACHTWOORD not in capsys.readouterr().out  # nooit het wachtwoord in het log
    code, _, page = _verzoek(srv, "GET", "/?keuze=pg")
    assert code == 503 and "Keuze 'pg' vastgelegd" in page
    assert "ververst vanzelf" in page and "content='5;url=/'" in page
    (appdata / "core" / status.KEUZE_BESTAND).unlink()
    assert _post(srv, velden)[0] == 403 and _geen_keuze(appdata)  # replay


def test_ingrijpende_keuze_sqlite_vraagt_de_keuzenaam(maak_server, appdata):
    srv = maak_server()
    for bevestiging in (None, "", "SQLITE", "pg", "sql ite"):
        velden = _geldig(srv, "sqlite")
        if bevestiging is not None:
            velden["bevestig_naam"] = bevestiging
        code, _, page = _post(srv, velden)
        assert code == 400 and "letterlijk" in page and _geen_keuze(appdata)
    code, koppen, _ = _post(srv, _geldig(srv, "sqlite", bevestig_naam="sqlite"))
    assert code == 303 and koppen["location"] == "/?keuze=sqlite"
    assert status.lees_keuze(appdata)["keuze"] == "sqlite"


def test_keuze_die_niet_getoond_wordt_geweigerd(maak_server, appdata):
    srv = maak_server(keuzes=("tokenbestanden-herstellen",))
    _, _, page = _verzoek(srv, "GET")
    assert "name=bevestig_naam" not in page  # niet ingrijpend
    assert _post(srv, _geldig(srv, "pg"))[0] == 400 and _geen_keuze(appdata)
    assert _post(srv, _geldig(srv, "tokenbestanden-herstellen"))[0] == 303


def test_gewijzigde_sqlite_na_het_tonen_wordt_niet_vastgelegd(maak_server, appdata):
    srv = maak_server()
    velden = _geldig(srv)
    (appdata / "core" / "mediaguard.db").write_bytes(b"sqlite, maar langer")
    code, _, page = _post(srv, velden)
    assert code == 409 and "niet worden vastgelegd" in page and _geen_keuze(appdata)
    assert not srv.wakeup.is_set()


@pytest.mark.parametrize("beheerder", [False, None, "fout"])
def test_herstelcode_zonder_leesbare_beheerder(maak_server, appdata, capsys, beheerder):
    srv = maak_server(beheerder=beheerder)
    if beheerder == "fout":  # PostgreSQL onleesbaar
        srv.has_admin_fn = lambda: 1 / 0
    _, _, page = _verzoek(srv, "GET")
    assert "Herstelcode (uit het containerlog)" in page and "name=wachtwoord" not in page
    _verzoek(srv, "GET")
    regels = re.findall(r"Herstelcode voor de webpagina: ([0-9A-F]{4}-[0-9A-F]{4})",
                        capsys.readouterr().out)
    assert len(regels) == 1  # één keer per conflict gelogd
    code = regels[0]
    velden = {"keuze": "pg", "csrf_token": _csrf(srv)}
    assert _post(srv, {**velden, "herstelcode": "0000-0000"})[0] == 401
    assert _post(srv, {**velden, "herstelcode": ""})[0] == 401
    assert _geen_keuze(appdata)
    invoer = f" {code.lower().replace('-', ' - ')} "  # hoofdletters/streepjes/spaties vrij
    resp = _post(srv, {**velden, "herstelcode": invoer})
    assert resp[0] == 303 and status.lees_keuze(appdata)["keuze"] == "pg"
    (appdata / "core" / status.KEUZE_BESTAND).unlink()
    assert _post(srv, {**velden, "herstelcode": code})[0] == 403  # replay, oud token
    nieuw = {"keuze": "pg", "csrf_token": _csrf(srv), "herstelcode": code}
    assert _post(srv, nieuw)[0] == 401  # oude code is verbruikt
    assert _geen_keuze(appdata)
    assert len(re.findall("Herstelcode voor de webpagina", capsys.readouterr().out)) == 1


def test_ongeldige_puid_geeft_500_en_legt_niets_vast(maak_server, appdata, monkeypatch):
    """L3: ``int(PUID)`` in ``_kies`` breekt de verbinding niet af."""
    srv = maak_server()
    monkeypatch.setenv("PUID", "apps")
    monkeypatch.setenv("PGID", "568")
    code, _, page = _post(srv, _geldig(srv))
    assert code == 500 and "PUID/PGID" in page and _geen_keuze(appdata)
    assert not srv.wakeup.is_set()


def test_falende_wachtwoordcontrole_geeft_401(maak_server, appdata):
    srv = maak_server()
    srv.auth_verifier = lambda _u, _p: int("geen getal")
    assert _post(srv, _geldig(srv))[0] == 401 and _geen_keuze(appdata)


def test_beheerdercontrole_kort_gecachet_en_buiten_het_slot(maak_server):
    """L4: een stroom GETs opent geen stroom verbindingen, en een trage controle (3 s
    PostgreSQL) houdt andere bezoekers niet tegen."""
    srv = maak_server()
    vrij, aanroepen = threading.Event(), []

    def traag() -> bool:
        aanroepen.append(1)
        if len(aanroepen) == 1:
            assert vrij.wait(10)
        return True

    srv.has_admin_fn = traag
    eerste = threading.Thread(target=_verzoek, args=(srv, "GET"))
    eerste.start()
    while not aanroepen:
        time.sleep(0.01)
    begin = time.monotonic()
    assert _verzoek(srv, "GET")[0] == 503  # niet geblokkeerd door de eerste
    assert time.monotonic() - begin < 5
    vrij.set()
    eerste.join(10)
    for _ in range(5):
        _verzoek(srv, "GET")
    assert len(aanroepen) == 2  # daarna uit de cache


def test_te_grote_body_413(maak_server, appdata):
    srv = maak_server()
    velden = _geldig(srv, bevestig_naam="x" * 5000)
    code, koppen, _ = _post(srv, velden)
    assert code == 413 and koppen["cache-control"] == "no-store" and _geen_keuze(appdata)


def test_onbekend_pad_404_methode_405_en_ander_type_400(maak_server, appdata):
    srv = maak_server()
    assert _verzoek(srv, "POST", "/anders", b"keuze=pg",
                    {"Content-Type": "application/x-www-form-urlencoded"})[0] == 404
    code, koppen, _ = _verzoek(srv, "PUT", "/pg-keuze", b"")
    assert code == 405 and koppen["allow"] == "GET, HEAD, POST"
    assert _verzoek(srv, "DELETE")[0] == 405
    velden = urlencode(_geldig(srv)).encode()
    assert _verzoek(srv, "POST", "/pg-keuze", velden, {"Content-Type": "text/plain"})[0] == 400
    assert _geen_keuze(appdata)


# -- direct wakker -------------------------------------------------------------------------------
def test_wacht_keert_direct_terug_op_wekker_of_stop():
    stop, wakker = threading.Event(), threading.Event()
    threading.Timer(0.1, wakker.set).start()
    begin = time.monotonic()
    assert aio._wacht(stop, wakker, 30) is False
    assert time.monotonic() - begin < 5 and not wakker.is_set()
    threading.Timer(0.1, stop.set).start()
    assert aio._wacht(stop, wakker, 30) is True
    assert aio._wacht(threading.Event(), None, 0.01) is False  # zonder wekker: zoals vroeger


def test_pg_fase_wordt_gewekt_door_de_webkeuze(monkeypatch, tmp_path):
    """Een keuze tijdens de pauze van 30 s: pg_fase beslist meteen opnieuw."""
    from types import SimpleNamespace

    besluiten = iter([status.Besluit("conflict", "conflict", keuzes=("pg", "sqlite")),
                      status.Besluit("pg")])
    monkeypatch.setattr(status, "beslis", lambda *_a: next(besluiten))
    monkeypatch.setattr(status, "lees_keuze", lambda _c: None)
    monkeypatch.setattr("mediaguard.maintenance.bundle.herstel_afronden", lambda *_a: [])
    monkeypatch.setattr("mediaguard.pg.cluster.Cluster.from_env", lambda _env: None)
    stop, wakker = threading.Event(), threading.Event()
    threading.Timer(0.2, wakker.set).start()
    pg = SimpleNamespace(proc=SimpleNamespace(poll=lambda: None))
    begin = time.monotonic()
    assert aio.pg_fase({}, tmp_path, stop, lambda _t: None, None, pg, wakeup=wakker) is pg
    assert time.monotonic() - begin < 10


# -- M3: st_dev op elke plek die na een herstart vergelijkt ----------------------------------------
def test_kies_blijft_geldig_als_alleen_st_dev_wijzigt(appdata, monkeypatch):
    _conflict(appdata)
    _herstart(monkeypatch)
    assert status._kies(appdata, "pg") == 0
    assert status.lees_keuze(appdata)["keuze"] == "pg"


def test_herstart_midden_in_de_omzetting_hervat_met_bronset_en_werkkopie(omg, monkeypatch):
    """omzetting (bronset, werkkopie/klaar.json, hervatting) en ``_stap_b_zonder_token``."""
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    gezien: list[str] = []

    def na(tabel: str) -> None:
        gezien.append(tabel)
        if len(gezien) == 3:
            raise Kill(tabel)

    omzetting.na_tabel = na
    with pytest.raises(Kill):
        zet_om(cl, config, werk)
    omzetting.na_tabel = lambda _t: None
    sets = _bronsets(config)
    (werk / omzetting.WERKMAP / "merkteken").write_text("x")
    _herstart(monkeypatch)
    besluit = status.beslis(config, cl)
    assert besluit.soort == "omzetten" and not any("opgeruimd" in r for r in besluit.log)
    assert _q(cl, "SELECT count(*) FROM core.pg_omzetting WHERE status = 'klaar'")[0][0] == 3
    echt_werk, echt_kopie = omzetting.werkkopie, omzetting.kopieer
    hergebruikt: list[bool] = []
    gekopieerd: list[str] = []

    def werkkopie(*a):  # type: ignore[no-untyped-def]
        paden = echt_werk(*a)
        hergebruikt.append((werk / omzetting.WERKMAP / "merkteken").exists())
        return paden

    def kopieer(conn, bron, tabel, *a):  # type: ignore[no-untyped-def]
        gekopieerd.append(tabel)
        return echt_kopie(conn, bron, tabel, *a)

    monkeypatch.setattr(omzetting, "werkkopie", werkkopie)
    monkeypatch.setattr(omzetting, "kopieer", kopieer)
    zet_om(cl, config, werk)
    assert hergebruikt == [True]
    assert not set(gekopieerd) & set(gezien)  # de klare tabellen zijn overgeslagen
    assert _bronsets(config) == sets
    assert status.beslis(config, cl).soort == "pg"


def test_achterhaald_exportjournaal_na_herstart_alleen_opgeruimd(omg, monkeypatch):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    assert _export_proces(cl, config, kill_na="journaal").returncode == -9
    voor = bron_afdruk(config)
    _herstart(monkeypatch)
    log = export.ruim_op(config, cl)
    assert len(log) == 1 and "journaal van een onderbroken export opgeruimd" in log[0], log
    assert bron_afdruk(config) == voor and not config.joinpath(*export.JOURNAAL).exists()


def test_export_na_herstart_weigert_niet(omg, monkeypatch):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    _herstart(monkeypatch)
    uit = export.exporteer(config, ENCODER_MIGRATIES, cl, log=lambda _m: None)
    assert _meta(cl)["export"]["export_id"] == uit["export_id"]


def test_terugzetting_afronden_na_herstart(omg, monkeypatch):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    database_id = _meta(cl)["database_id"]
    pad = config.joinpath(*bundle.HERSTEL_JOURNAAL)
    pad.parent.mkdir(parents=True, exist_ok=True)
    pad.write_text(f'{{"database_id": "{database_id}"}}', encoding="utf-8")
    for path in status.bestanden(config):
        path.unlink()
    _herstart(monkeypatch)
    regels = bundle.herstel_afronden(cl, config)
    assert regels == [f"terugzetten afgerond: database {database_id} is nu de stand"], regels
    assert all(isinstance(t, dict) for t in _tokens(config)) and not pad.exists()


@pytest.mark.parametrize(("geval", "stap"), [("token", "pg_meta"), ("token", "hoofdbestand"),
                                             ("beide weg", "pg_meta"), ("beide weg", "kopie")])
def test_kill_tijdens_het_bijwerken_van_st_dev(omg, monkeypatch, geval, stap):
    """Een harde stop in ``_werk_st_dev_bij``: tussen ``pg_meta`` en de tokenbestanden, en
    tussen de twee tokenbestanden. De volgende start herstelt via stap A, zonder conflict."""
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    if geval == "beide weg":
        for path in status.bestanden(config):
            path.unlink()
    _herstart(monkeypatch)
    nieuw = status.sqlite_identiteit(config)
    status.na_stap = _kill_na(stap)
    with pytest.raises(Kill):
        status.beslis(config, cl)
    status.na_stap = lambda _s: None
    assert _meta(cl)["sqlite"] == nieuw  # pg_meta was al bijgewerkt
    besluit = status.beslis(config, cl)
    assert besluit.soort == "pg", besluit.reden
    assert status.lees_wacht(config) is None
    assert all(t["sqlite"] == nieuw and t["export"] is None for t in _tokens(config))
    assert status.beslis(config, cl).soort == "pg"

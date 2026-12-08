"""MG-140 S6: export PostgreSQL → SQLite in het 1.3.8-schema (§4.3), tokenvolgorde (§3.5) en
de exportmodus van de bewaker, tegen een echt PostgreSQL 18-cluster (zoals test_pg_omzetting).
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path

import pytest
from test_pg_omzetting import (  # noqa: F401 - fixtures
    ENCODER_MIGRATIES,
    MIGRATIETIJD,
    REPO,
    _meta,
    _q,
    _token_1_3_8,
    bron_afdruk,
    cluster,
    maak_av1,
    maak_kern,
    omg,
    schrijf_state,
    zet_om,
)

from mediaguard import aio, schema
from mediaguard.pg import export, omzetting, status


@pytest.fixture
def exp(omg):  # noqa: F811 - de omgeving van test_pg_omzetting (cluster, config, werk)
    return omg


def exporteer(cl, config: Path) -> dict:
    return export.exporteer(config, ENCODER_MIGRATIES, cl, log=lambda _m: None)


def _sqlite(path: Path):
    return contextlib.closing(sqlite3.connect(path))


def _tabelhashes(path: Path, schema_: str, doel: dict) -> dict[str, tuple]:
    k = omzetting.kaart()
    with _sqlite(path) as db:
        return {t: omzetting.bronhash(db, t, omzetting.kolommen(t, doel[t], db, k))
                for t in doel if t.startswith(schema_ + ".")}


def _voor_terugzetten(config: Path) -> list[Path]:
    basis = config / "core" / "backups" / "voor-terugzetten"
    return sorted(basis.iterdir()) if basis.is_dir() else []


def _inhoud(afdruk: dict) -> dict[str, str]:
    """bestandsnaam → sha256 (zonder pad, stat of inode)."""
    return {Path(p).parent.name + "/" + Path(p).name: v[0] for p, v in afdruk.items()}


# -- rondreis fixture → PostgreSQL → export --------------------------------------------------------
@pytest.mark.parametrize("versie", ["1.2.2", "1.3.7"])
def test_rondreis_fixture_pg_export_schema_en_inhoud_gelijk(exp, versie):
    cl, config, werk = exp
    maak_kern(config, versie)
    maak_av1(config)
    origineel = bron_afdruk(config)
    database_id = zet_om(cl, config, werk)
    bronset_voor = {p: p.read_bytes() for p in config.joinpath(*omzetting.BRONSET_MAP).rglob("*")
                    if p.is_file()}
    # de bron zoals 1.3.8 haar zou hebben: een verse, gemigreerde kopie (onafhankelijk)
    kopie = Path(tempfile.mkdtemp(dir=werk))
    referentie = omzetting.werkkopie(config, kopie, ENCODER_MIGRATIES, {"ref": versie})
    with status.verbind(cl) as conn:
        doel = omzetting.doeltabellen(conn)
        pg_tellingen = {t: conn.execute(f'SELECT count(*) FROM {t}').fetchone()[0]
                        for t in doel}
        reeks = conn.execute("SELECT last_value FROM core.outbox_events_id_seq").fetchone()[0]
        generaties = (
            conn.execute("SELECT generation FROM core.offsite_target_generation").fetchall(),
            conn.execute("SELECT generation FROM core.outbox_generation").fetchall(),
            sorted(conn.execute("SELECT event_id, birth FROM core.outbox_source").fetchall()))

    uit = exporteer(cl, config)

    live = {"core": config / "core" / "mediaguard.db", "encode": config / "encode" / "app.db"}
    # 1) schema: sqlite_master gelijk aan de gemigreerde bron én aan een verse 1.3.8-database
    vers = export.leeg_schema(Path(tempfile.mkdtemp(dir=werk)), config, ENCODER_MIGRATIES)
    for schema_ in ("core", "encode"):
        with _sqlite(live[schema_]) as e, _sqlite(referentie[schema_]) as r, \
                _sqlite(vers[schema_]) as v:
            assert export.master(e) == export.master(v) == export.master(r), schema_
            assert e.execute("PRAGMA journal_mode").fetchone() == ("delete",)
            assert e.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    assert not any(os.path.lexists(f"{p}-wal") for p in live.values())
    # 2) inhoud: per tabel gelijk aan de bron (behalve rijen die een migratie met de
    #    toepassingstijd maakt) en aan PostgreSQL (zonder de PG-eigen 200_basis/100)
    afwijkend = set()
    for schema_ in ("core", "encode"):
        e = _tabelhashes(live[schema_], schema_, doel)
        r = _tabelhashes(referentie[schema_], schema_, doel)
        for tabel in e:
            verwacht = (pg_tellingen[tabel] - (tabel in export.PG_EIGEN)
                        + (tabel == "core.system_state"))  # + de token-rij pg_export
            assert e[tabel][0] == verwacht, tabel
            if tabel == "core.system_state":
                continue  # + de token-rij pg_export
            assert e[tabel][0] == r[tabel][0], tabel
            if e[tabel][1] != r[tabel][1]:
                afwijkend.add(tabel)
    # schema_migrations.applied_at: de referentie is later gemigreerd (telling wel gelijk)
    assert afwijkend <= MIGRATIETIJD | {"core.schema_migrations"}, afwijkend
    with _sqlite(live["core"]) as e, _sqlite(referentie["core"]) as r:
        # 3) geen dubbele birth; offsite-generation en outbox-generation ongewijzigd
        assert sorted(e.execute("SELECT event_id, birth FROM outbox_source")) == generaties[2]
        assert e.execute("SELECT generation FROM offsite_target_generation").fetchall() == \
            generaties[0]
        assert e.execute("SELECT generation FROM outbox_generation").fetchall() == generaties[1]
        # AUTOINCREMENT: sqlite_sequence volgt de PostgreSQL-reeks (nooit een id opnieuw)
        seq = dict(e.execute("SELECT name, seq FROM sqlite_sequence"))
        if reeks:
            assert seq.get("outbox_events", 0) >= reeks
        assert seq.get("outbox_events") == dict(r.execute(
            "SELECT name, seq FROM sqlite_sequence")).get("outbox_events")
        rij = e.execute("SELECT value_json FROM system_state WHERE key='pg_export'").fetchone()
        triggers = e.execute("SELECT count(*) FROM sqlite_master WHERE type='trigger'"
                             ).fetchone()[0]
    assert triggers >= 5
    # 4) token: pg_meta → kopie → hoofdbestand, en 1.3.8 mag schrijven (regels 1-7 van §10.1)
    meta = _meta(cl)
    assert meta["export"] == uit and meta["database_id"] == database_id
    assert meta["sqlite"] == status.sqlite_identiteit(config)
    for path in status.bestanden(config):
        assert json.loads(path.read_bytes()) == {k: meta[k] for k in status.TOKENVELDEN}
    reden, verwacht = _token_1_3_8(config)
    assert reden is None and verwacht == (database_id, uit["export_id"])
    assert schema.pg_token_matches(rij[0], verwacht)
    # 5) de originele SQLite staat bytegelijk in backups/voor-terugzetten; de bronset is heel
    (set_,) = _voor_terugzetten(config)
    terug = {f"{p.parent.name}/{p.name}": p for p in set_.rglob("*") if p.is_file()}
    assert {n: hashlib.sha256(p.read_bytes()).hexdigest()
            for n, p in terug.items()} == _inhoud(origineel)
    assert {p: p.read_bytes() for p in config.joinpath(*omzetting.BRONSET_MAP).rglob("*")
            if p.is_file()} == bronset_voor
    assert not config.joinpath(*export.JOURNAAL).exists()
    assert not config.joinpath(*export.EXPORT_MAP).exists()


def test_export_en_terug_naar_1_4_0(exp):
    """§3.3: export zonder latere wijziging → ingetrokken en verder op PG; 1.3.8 schreef op de
    export → PG bewaard en opnieuw omgezet, met de wijziging van 1.3.8 erin."""
    cl, config, werk = exp
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    exporteer(cl, config)
    besluit = status.beslis(config, cl)
    assert besluit.soort == "pg" and _meta(cl)["export"] is None
    assert _token_1_3_8(config) == ("geen export", None)
    exporteer(cl, config)
    schrijf_state(config, "door-1.3.8", '"ja"')  # 1.3.8 werkt schrijvend op de export
    besluit = status.beslis(config, cl)
    assert besluit.soort == "omzetten" and "bewaard als" in besluit.log[0]
    cl.ensure_roles()  # zoals de bewaker vóór de omzetting
    zet_om(cl, config, werk)
    assert _q(cl, "SELECT value_json FROM core.system_state WHERE key='door-1.3.8'") == \
        [('"ja"',)]


def test_export_na_de_vervolgmigraties_van_deze_versie(exp):
    """MG-144: na de eerste start van deze versie staan de vervolgmigraties na 200_basis in
    core.schema_migrations (201_interleave_hercontrole); de export naar 1.3.8 slaagt en laat
    die PG-eigen versies en core.interleave_checks weg."""
    from mediaguard.db import PG_MIGRATIONS_DIR, PgDatabase

    cl, config, werk = exp
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    appdb = PgDatabase(config / "core" / "mediaguard.db", dsn=cl.dsn("mg_core"))
    try:
        appdb.initialize()
    finally:
        appdb.close()
    versies = {r[0] for r in _q(cl, "SELECT version FROM core.schema_migrations")}
    pg_versies = {f.stem for f in PG_MIGRATIONS_DIR.glob("*.sql")}
    assert "201_interleave_hercontrole" in pg_versies and pg_versies <= versies
    assert pg_versies <= export.PG_EIGEN["core.schema_migrations"][1]  # elk een terugvertaling
    exporteer(cl, config)
    with _sqlite(config / "core" / "mediaguard.db") as e:
        geexporteerd = {r[0] for r in e.execute("SELECT version FROM schema_migrations")}
        assert not geexporteerd & pg_versies
        assert not e.execute("SELECT name FROM sqlite_master WHERE name = 'interleave_checks'"
                             ).fetchall()


# -- kill en fouten: het token blijft export: null en de kern bruikbaar ----------------------------
_KILL = """
import os, signal, sys
from mediaguard.pg import export, status
stap = sys.argv[1]
def na(s):
    if s == stap:
        os.kill(os.getpid(), signal.SIGKILL)
status.na_stap = na
sys.exit(export.main(sys.argv[2:]))
"""


def _export_proces(cl, config: Path, kill_na: str | None = None):
    env = {**os.environ, "MG_AIO_CONFIG": str(config), "MG_PG_BIN": str(cl.bin),
           "MG_PG_SOCKET_DIR": str(cl.socket_dir),
           "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    args = ["--config", str(config), "--encoder-migrations", str(ENCODER_MIGRATIES)]
    argv = ([sys.executable, "-c", _KILL, kill_na, *args] if kill_na
            else [sys.executable, "-m", "mediaguard.pg.export", *args])
    return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=600,
                          check=False)


@pytest.mark.parametrize("stap", ["geverifieerd", "journaal", "verplaatst", "omgewisseld",
                                  "pg_meta", "kopie", "hoofdbestand"])
def test_kill_tijdens_de_export_laat_pg_bruikbaar_en_token_zonder_export(exp, stap):
    cl, config, werk = exp
    maak_kern(config, "1.3.7")
    maak_av1(config)
    zet_om(cl, config, werk)
    origineel = bron_afdruk(config)
    proc = _export_proces(cl, config, kill_na=stap)
    assert proc.returncode == -signal.SIGKILL, proc.stderr
    besluit = status.beslis(config, cl)  # de volgende start van 1.4.0
    assert besluit.soort == "pg", besluit
    meta = _meta(cl)
    assert meta["klaar"] and meta["export"] is None
    assert meta["sqlite"] == status.sqlite_identiteit(config)
    assert _token_1_3_8(config) == ("geen export", None)  # 1.3.8: alleen-lezen
    for path in status.bestanden(config):
        assert json.loads(path.read_bytes())["export"] is None
    assert not config.joinpath(*export.JOURNAAL).exists()
    assert not config.joinpath(*export.EXPORT_MAP).exists()
    if stap in ("geverifieerd", "journaal", "verplaatst", "omgewisseld"):
        # vóór pg_meta: het omwisselen is teruggedraaid, bytegelijk en met dezelfde stat
        assert bron_afdruk(config) == origineel
        assert all(not any(p.rglob("*")) for p in _voor_terugzetten(config))
    else:
        # pg_meta had de export al: ingetrokken; de originelen staan in voor-terugzetten
        (set_,) = _voor_terugzetten(config)
        bewaard = {f"{p.parent.name}/{p.name}": hashlib.sha256(
            p.read_bytes()).hexdigest() for p in set_.rglob("*") if p.is_file()}
        assert bewaard == _inhoud(origineel)
    assert any("export" in regel for regel in besluit.log) or stap == "geverifieerd"


_KILL_START = """
import os, signal, sys
from pathlib import Path
from mediaguard.pg import export, status
from mediaguard.pg.cluster import Cluster
stap, config = sys.argv[1], Path(sys.argv[2])
def dood():
    os.kill(os.getpid(), signal.SIGKILL)
status.na_stap = lambda s: dood() if s == stap else None
echt = status.verwijder_bestand
def weg(path):
    if stap == "journaal-weg" and path.name == export.JOURNAAL[-1]:
        dood()
    return echt(path)
status.verwijder_bestand = weg
status.beslis(config, Cluster.from_env(os.environ))
"""


@pytest.mark.parametrize(("eerste", "tweede"), [
    ("omgewisseld", "journaal-weg"), ("pg_meta", "pg_meta"), ("kopie", "hoofdbestand"),
    ("kopie", "kopie"), ("kopie", "pg_meta"), ("kopie", "journaal-weg")])
def test_tweede_kill_tijdens_het_opruimen_laat_pg_bruikbaar(exp, eerste, tweede):
    """Review S6: een kill tijdens de export én daarna een kill tijdens het opruimen bij de
    start (intrekken of terugdraaien); de derde start kiest PG met ``export: null``."""
    cl, config, werk = exp
    maak_kern(config, "1.3.7")
    maak_av1(config)
    zet_om(cl, config, werk)
    origineel = _inhoud(bron_afdruk(config))
    assert _export_proces(cl, config, kill_na=eerste).returncode == -signal.SIGKILL
    env = {**os.environ, "MG_AIO_CONFIG": str(config), "MG_PG_BIN": str(cl.bin),
           "MG_PG_SOCKET_DIR": str(cl.socket_dir),
           "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    tweede_start = subprocess.run([sys.executable, "-c", _KILL_START, tweede, str(config)],
                                  env=env, capture_output=True, text=True, timeout=300,
                                  check=False)
    assert tweede_start.returncode == -signal.SIGKILL, tweede_start.stderr[-2000:]
    besluit = status.beslis(config, cl)
    assert besluit.soort == "pg", besluit
    meta = _meta(cl)
    assert meta["export"] is None and meta["sqlite"] == status.sqlite_identiteit(config)
    assert _token_1_3_8(config) == ("geen export", None)
    assert not config.joinpath(*export.JOURNAAL).exists()
    bewaard = {f"{p.parent.name}/{p.name}": hashlib.sha256(p.read_bytes()).hexdigest()
               for set_ in _voor_terugzetten(config) for p in set_.rglob("*") if p.is_file()}
    live = _inhoud(bron_afdruk(config))
    assert all(bewaard.get(n) == h or live.get(n) == h for n, h in origineel.items())


def test_kill_na_hoofdbestand_en_1_3_8_schreef_geeft_nieuwe_omzetting(exp):
    """§4.3 punt 8: de export was voltooid (hoofdbestand), alleen het journaal bleef staan;
    1.3.8 schreef erop. 1.4.0 zet opnieuw om, zonder conflictpagina en zonder verlies."""
    cl, config, werk = exp
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    assert _export_proces(cl, config, kill_na="hoofdbestand").returncode == -signal.SIGKILL
    assert config.joinpath(*export.JOURNAAL).exists()
    assert _token_1_3_8(config)[0] is None  # 1.3.8 mag schrijven
    schrijf_state(config, "door-1.3.8", '"ja"')
    besluit = status.beslis(config, cl)
    assert besluit.soort == "omzetten", besluit
    assert not config.joinpath(*export.JOURNAAL).exists()
    cl.ensure_roles()
    zet_om(cl, config, werk)
    assert _q(cl, "SELECT value_json FROM core.system_state WHERE key='door-1.3.8'") == \
        [('"ja"',)]


def test_controle_weigert_een_1_3_8_tabel_zonder_pg_tegenhanger(exp):
    cl, config, werk = exp
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    vers = export.leeg_schema(Path(tempfile.mkdtemp(dir=werk)), config, ENCODER_MIGRATIES)
    with status.verbind(cl) as conn:
        doel = omzetting.doeltabellen(conn)
    doel.pop("core.policy_profiles")
    with _sqlite(vers["core"]) as db, _sqlite(vers["core"]) as ref, \
            pytest.raises(export.ExportFout, match="alleen in 1.3.8: \\['policy_profiles'\\]"):
        export.controleer(db, ref, "core", doel, omzetting.kaart(), {})


def test_export_weigert_bij_sessies_van_diensten_en_wijzigt_niets(exp):
    import psycopg

    cl, config, werk = exp
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    voor, token = bron_afdruk(config), _meta(cl)
    with psycopg.connect(cl.dsn("mg_core")), pytest.raises(export.ExportFout, match="mg_core"):
        exporteer(cl, config)
    assert bron_afdruk(config) == voor and _meta(cl) == token
    assert _voor_terugzetten(config) == []


def test_fout_in_de_controle_laat_alles_ongewijzigd(exp, monkeypatch):
    cl, config, werk = exp
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    voor, token = bron_afdruk(config), _meta(cl)

    def kapot(*_a, **_k):
        raise export.ExportFout("hash anders")

    monkeypatch.setattr(export, "controleer", kapot)
    with pytest.raises(export.ExportFout):
        exporteer(cl, config)
    assert bron_afdruk(config) == voor and _meta(cl) == token
    assert not config.joinpath(*export.EXPORT_MAP).exists()


def test_fout_na_het_omwisselen_draait_terug(exp, monkeypatch):
    cl, config, werk = exp
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    voor, token = bron_afdruk(config), _meta(cl)

    def vol(*_a, **_k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(status, "schrijf_meta", vol)
    with pytest.raises(OSError):
        exporteer(cl, config)
    assert bron_afdruk(config) == voor and _meta(cl) == token
    assert not config.joinpath(*export.JOURNAAL).exists()


def test_export_weigert_als_de_sqlite_niet_de_stand_van_het_token_heeft(exp):
    cl, config, werk = exp
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    schrijf_state(config, "door-1.3.6", "1")
    voor = bron_afdruk(config)
    with pytest.raises(export.ExportFout, match="conflict"):
        exporteer(cl, config)
    assert bron_afdruk(config) == voor


# -- de exportmodus van de bewaker -----------------------------------------------------------------
_DIENST = """
import os, signal, sys, time
import psycopg
dsn, start, klaar, verzoek_map = sys.argv[1:5]
conn = psycopg.connect(dsn, autocommit=True)
def schrijf(key):
    conn.execute("INSERT INTO core.system_state(key, value_json, updated_at) "
                 "VALUES (%s, '1', 'nu')", (key,))
gestopt = []
signal.signal(signal.SIGTERM, lambda *_: gestopt.append(1))
open(klaar, "w").close()
while not os.path.exists(start) and not gestopt:
    time.sleep(0.02)
if not gestopt and not os.path.exists(klaar + ".verzoek"):  # één verzoek, ook na herstart
    open(klaar + ".verzoek", "w").close()
    from mediaguard.pg import export
    from pathlib import Path
    schrijf("voor-verzoek")
    export.schrijf_verzoek(Path(verzoek_map), "test")  # zoals de UI-knop
    schrijf("na-verzoek")  # na de klik, vóór de stop
while not gestopt:
    time.sleep(0.02)
schrijf("bij-stop")
conn.close()
"""


def _bewaker(cl, config: Path, tmp: Path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1]))
    env = {"MG_AIO_CONFIG": str(config), "MG_PG_BIN": str(cl.bin),
           "MG_PG_SOCKET_DIR": str(cl.socket_dir),
           "MG_AIO_ENCODER_DIR": str(ENCODER_MIGRATIES.parents[1])}
    start, klaar = tmp / "start", tmp / "klaar"
    kern = aio.Spec("core", [sys.executable, "-c", _DIENST, cl.dsn("mg_core"), str(start),
                             str(klaar), str(config / "core")],
                    {"PATH": os.environ["PATH"], "PYTHONPATH": os.environ["PYTHONPATH"]},
                    stop_rank=9, grace=600)
    web = aio.Spec("web", [sys.executable, "-c", "import time; time.sleep(600)"],
                   {"PATH": os.environ["PATH"]}, stop_rank=1, grace=600)
    stop, getoond = threading.Event(), []
    sup = aio.Supervisor([web, kern], None, None, stop_budget=20, shutdown=stop,
                         exportverzoek=config.joinpath(*export.VERZOEK),
                         exporteer=lambda: aio._export_subproces(env, config, stop),
                         toon=getoond.append)
    draad = threading.Thread(target=sup.run, daemon=True)
    draad.start()
    for _ in range(200):
        if klaar.exists():
            break
        time.sleep(0.05)
    return sup, stop, getoond, draad, start, (web, kern)


def test_bewaker_exportmodus_schrijfactie_na_het_verzoek_staat_in_de_export(exp, tmp_path,
                                                                           monkeypatch):
    cl, config, werk = exp
    maak_kern(config, "1.3.7")
    maak_av1(config)
    zet_om(cl, config, werk)
    sup, stop, getoond, draad, start, (web, kern) = _bewaker(cl, config, tmp_path, monkeypatch)
    try:
        start.touch()
        for _ in range(1200):
            if getoond:
                break
            time.sleep(0.1)
        assert getoond == [aio.EXPORT_KLAAR], export.lees_uitkomst(config / "core")
        time.sleep(2.5)  # meerdere rondes: niets wordt herstart (geparkeerd)
        assert sup.geparkeerd and web.proc is None and kern.proc is None
    finally:
        stop.set()
        draad.join(60)
    with _sqlite(config / "core" / "mediaguard.db") as db:
        sleutels = {r[0] for r in db.execute("SELECT key FROM system_state")}
    assert {"voor-verzoek", "na-verzoek", "bij-stop", "pg_export"} <= sleutels
    assert not config.joinpath(*export.VERZOEK).exists()
    assert export.lees_uitkomst(config / "core")["status"] == "klaar"
    assert _meta(cl)["export"] is not None and _token_1_3_8(config)[0] is None


def test_bewaker_mislukte_export_start_de_diensten_weer_op_pg(exp, tmp_path, monkeypatch):
    import psycopg

    cl, config, werk = exp
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    voor = bron_afdruk(config)
    blijft = psycopg.connect(cl.dsn("mg_encode"))  # een dienst die niet stopt
    sup, stop, getoond, draad, start, (web, kern) = _bewaker(cl, config, tmp_path, monkeypatch)
    try:
        start.touch()
        for _ in range(1200):
            uit = export.lees_uitkomst(config / "core")
            if uit and uit["status"] == "mislukt":
                break
            time.sleep(0.1)
        assert "mg_encode" in uit["melding"]
        for _ in range(100):
            if web.proc is not None and kern.proc is not None:
                break
            time.sleep(0.1)
        assert web.proc is not None and kern.proc is not None  # weer gestart
        assert not sup.geparkeerd and getoond == []
    finally:
        blijft.close()
        stop.set()
        draad.join(60)
    assert bron_afdruk(config) == voor
    assert _meta(cl)["export"] is None and _token_1_3_8(config) == ("geen export", None)


def test_onderbroken_export_uitkomst_wordt_mislukt_bij_de_start(exp):
    cl, config, werk = exp
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    export.schrijf_uitkomst(config, "bezig", "loopt")
    assert status.beslis(config, cl).soort == "pg"
    assert export.lees_uitkomst(config / "core")["status"] == "mislukt"


# -- 1.3.8 zelf leest de export (alleen als de 1.3.8-broncode in de kloon staat) -------------------
_LEES_138 = """
import json, sys
from pathlib import Path
from mediaguard.maintenance import preupdate
from mediaguard.db import Database
import mediaguard
assert "v138" in mediaguard.__file__, mediaguard.__file__  # echt de 1.3.8-code
config, enc = Path(sys.argv[1]), Path(sys.argv[2])
preupdate.pg_guard(config)
assert preupdate.inspect_schema(config, encoder_migrations=enc) == (None, False)
db = Database(config / "core" / "mediaguard.db")
assert db.check_schema() is False, db.read_only_message  # schrijfbaar
tellingen = {r["name"]: db.fetch_one(f'SELECT count(*) AS n FROM "{r["name"]}"')["n"]
             for r in db.fetch_all("SELECT name FROM sqlite_master WHERE type='table'")}
db.execute("INSERT INTO system_state(key, value_json, updated_at) VALUES ('door-138', '1', 'nu')")
print(json.dumps(tellingen))
"""


def test_1_3_8_leest_en_schrijft_de_export(exp):
    cl, config, werk = exp
    bron = werk / "v138"
    git = subprocess.run(["git", "-C", str(REPO), "archive", "origin/hotfix-1.3.8",
                          "apps/core/mediaguard", "services/encoder/app/migrations"],
                         capture_output=True, check=False)
    if git.returncode:
        reden = "origin/hotfix-1.3.8 staat niet in deze kloon (ci.yml haalt hem op)"
        if os.environ.get("MG_PG_VERPLICHT") == "1":
            pytest.fail(reden)
        pytest.skip(reden)
    bron.mkdir()
    with tempfile.TemporaryFile() as tar:
        tar.write(git.stdout)
        tar.seek(0)
        with tarfile.open(fileobj=tar) as archief:
            archief.extractall(bron, filter="data")
    maak_kern(config, "1.3.7")
    maak_av1(config)
    zet_om(cl, config, werk)
    exporteer(cl, config)
    env = {**os.environ, "PYTHONPATH": str(bron / "apps" / "core")}
    proc = subprocess.run([sys.executable, "-c", _LEES_138, str(config),
                           str(bron / "services" / "encoder" / "app" / "migrations")],
                          env=env, cwd=bron, capture_output=True, text=True, timeout=300,
                          check=False)
    assert proc.returncode == 0, proc.stderr[-3000:]
    tellingen = json.loads(proc.stdout.strip().splitlines()[-1])
    with status.verbind(cl) as conn:
        for tabel in omzetting.doeltabellen(conn):
            if tabel.startswith("core."):
                n = conn.execute(f"SELECT count(*) FROM {tabel}").fetchone()[0]
                n -= tabel in export.PG_EIGEN
                n += tabel == "core.system_state"  # + pg_export
                assert tellingen[tabel.split(".", 1)[1]] == n, tabel



def test_exportsubproces_melding_en_voltooide_export(tmp_path, monkeypatch):
    """Zonder PostgreSQL: 'bezig' niet te schrijven → niets begonnen (diensten weer starten);
    subproces gekild na het hoofdbestand → de export staat, dus 'klaar' (geparkeerd)."""
    stop = threading.Event()

    def vol(*_a):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as m:
        m.setattr(export, "schrijf_uitkomst", vol)
        assert aio._export_subproces({}, tmp_path, stop).startswith("export niet begonnen")
    monkeypatch.setattr(aio, "_pg_subproces", lambda *_a: (-9, ""))
    monkeypatch.setattr(export, "ruim_op", lambda *_a: [])
    monkeypatch.setattr(export, "voltooid", lambda *_a: True)
    (tmp_path / "core").mkdir()
    assert aio._export_subproces({}, tmp_path, stop) is None
    assert export.lees_uitkomst(tmp_path / "core")["status"] == "klaar"

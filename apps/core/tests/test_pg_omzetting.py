"""MG-140 S5: omzetting SQLite → PostgreSQL, toestandsmachine §3.3 en tokencontract §3.5,
tegen een echt PostgreSQL 18-cluster (``MG_PG_BIN``; in de CI verplicht met MG_PG_VERPLICHT=1).

Eén cluster per module; elke test begint met een lege database ``mediaguard`` en een eigen
appdata-inhoud (SQLite-bron, tokenbestanden).
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from mediaguard import aio, bootstrap, schema
from mediaguard.pg import cluster as pgc
from mediaguard.pg import legacy_sqlite, omzetting, status, vergelijk

REPO = Path(__file__).resolve().parents[3]
FIXTURES = REPO / "tests" / "fixtures" / "aio"
ENCODER_MIGRATIES = REPO / "services" / "encoder" / "app" / "migrations"
# tabellen waarin een migratie rijen met de toepassingstijd of randomblob() schrijft (de
# onafhankelijke kopie is later gemigreerd dan de werkkopie)
MIGRATIETIJD = {"core.offsite_target_generation", "core.connector_evidence_origin",
                "core.outbox_generation", "core.outbox_cursor_history", "encode.functie"}
VERSIES = ["1.2.1", "1.2.2", "1.3.0", "1.3.1", "1.3.2", "1.3.3", "1.3.5", "1.3.6", "1.3.7"]


class Kill(BaseException):  # noqa: N818 - nabootsing van een harde stop
    """Een harde stop op een vast punt: er draait daarna niets meer van deze poging."""


def _bin() -> Path:
    for kandidaat in (os.environ.get("MG_PG_BIN"), "/usr/lib/postgresql/18/bin"):
        if kandidaat and (Path(kandidaat) / "initdb").is_file():
            return Path(kandidaat)
    if os.environ.get("MG_PG_VERPLICHT") == "1":
        pytest.fail("PostgreSQL verplicht (MG_PG_VERPLICHT=1): initdb niet gevonden")
    pytest.skip("geen PostgreSQL 18-binaries (zet MG_PG_BIN)")


@pytest.fixture(scope="module")
def cluster():
    pg_bin = _bin()  # eerst: zonder PostgreSQL 18 (Python 3.12-job) overslaan
    try:
        import psycopg  # noqa: F401
    except ImportError as exc:  # ook zonder libpq
        if os.environ.get("MG_PG_VERPLICHT") == "1":
            pytest.fail(f"PostgreSQL verplicht (MG_PG_VERPLICHT=1): psycopg/libpq ontbreekt: {exc}")
        pytest.skip(f"psycopg/libpq ontbreekt: {exc}")
    basis = Path(tempfile.mkdtemp(prefix="mgs5-"))  # kort pad: Unix-socket
    os.environ.setdefault("MG_UID", str(os.getuid()))
    os.environ.setdefault("MG_GID", str(os.getgid()))
    config = basis / "config"
    (config / "core").mkdir(parents=True)
    bootstrap.run(config / "secrets", [], [])
    cl = pgc.Cluster(config, bin=pg_bin, socket_dir=basis / "pg")
    spec = aio.Spec("postgres", cl.argv(), {"PATH": os.environ["PATH"], "LC_ALL": "C.UTF-8"},
                    check=cl.ping, before_start=cl.prepare, ready_wait=60, stop_rank=10,
                    stop_signal=signal.SIGINT, probe_timeout=2.0)
    sup = aio.Supervisor([spec], None, None, stop_budget=20)
    sup.start(spec)
    assert spec.proc is not None, spec.start_error
    assert sup.wait_check(spec, 60), list(spec.recent)
    cl.ensure_roles()
    try:
        yield cl
    finally:
        sup.stop(budget=20)
        shutil.rmtree(basis, ignore_errors=True)


def _reset(cl: pgc.Cluster) -> None:
    with status.verbind(cl, "postgres") as conn:
        for (naam,) in conn.execute("SELECT datname FROM pg_database WHERE datname LIKE "
                                    "'mediaguard%'").fetchall():
            conn.execute(f'DROP DATABASE "{naam}" WITH (FORCE)')
    cl.ensure_roles()
    config = cl.config
    for sub in ("encode", "core/backups", "core/postgres/export-controle", "core/postgres/export"):
        shutil.rmtree(config / sub, ignore_errors=True)
    for path in [*config.joinpath("core").glob("mediaguard.db*"),
                 *config.joinpath("core").glob("pg-export-*.json"),
                 config / "core" / "postgres" / "export-bezig.json",
                 *status.bestanden(config), config / "core" / status.KEUZE_BESTAND]:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()


@pytest.fixture
def omg(cluster, tmp_path):
    _reset(cluster)
    status.na_stap = lambda _s: None
    omzetting.na_tabel = lambda _t: None
    werk = tmp_path / "work"
    werk.mkdir()
    yield cluster, cluster.config, werk
    status.na_stap = lambda _s: None
    omzetting.na_tabel = lambda _t: None


# -- bronnen ------------------------------------------------------------------------------------
def maak_kern(config: Path, versie: str) -> None:
    (config / "core").mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(config / "core" / "mediaguard.db")) as conn:
        conn.executescript((FIXTURES / f"core-{versie}.sql").read_text("utf-8"))
        conn.execute("PRAGMA journal_mode=WAL")


def maak_av1(config: Path) -> None:
    """AV1-engine (app.db) op schema 027 met rijen in elke tabel die een generieke rij
    accepteert, plus randwaarden (unicode, grote getallen, float, blob)."""
    (config / "encode").mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(config / "encode" / "app.db")) as conn:
        legacy_sqlite.migreer_encoder(conn, ENCODER_MIGRATIES, basis_only=True)
        conn.isolation_level = None
        conn.execute("PRAGMA foreign_keys=ON")  # zoals de engine: alleen geldige verwijzingen
        waarden = {"INTEGER": [7, 2**62, -3], "TEXT": ["é☃ tekst", "x" * 3000, "b"],
                   "REAL": [1.5, 1e300, -0.0], "BLOB": [b"\x00\x01", b"", b"\xff"]}
        tabellen = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
            "AND name <> 'schema_versie'")]
        for _ronde in range(3):  # ouders vóór kinderen, in welke volgorde dan ook
            for tabel in tabellen:
                kolommen = conn.execute(f'PRAGMA table_info("{tabel}")').fetchall()
                for i in range(3):
                    # eerst een rij met randwaarden in elke kolom; lukt dat niet (CHECK, FK),
                    # dan alleen sleutel en verplichte kolommen, met id-achtige getallen
                    vol = {k[1]: waarden.get((k[2] or "TEXT").upper().split("(")[0],
                                             waarden["TEXT"])[i] for k in kolommen}
                    minimaal = {k[1]: (1000 + i if (k[2] or "").upper() == "INTEGER"
                                       else vol[k[1]])
                                for k in kolommen if k[5] or (k[3] and k[4] is None)}
                    for k in kolommen:
                        if k[5] and (k[2] or "").upper() == "INTEGER":
                            vol[k[1]] = 1000 + i
                    for rij in (vol, minimaal):
                        try:
                            conn.execute(f'INSERT INTO "{tabel}" ({", ".join(rij)}) VALUES '
                                         f'({", ".join("?" * len(rij))})', list(rij.values()))
                            break
                        except sqlite3.Error:
                            pass


def schrijf_state(config: Path, key: str, value: str) -> None:
    """Een schrijvende oude versie (1.3.6 of 1.3.8) op de live SQLite."""
    with contextlib.closing(sqlite3.connect(config / "core" / "mediaguard.db")) as conn:
        conn.execute("INSERT INTO system_state(key, value_json, updated_at) VALUES (?, ?, 'nu')",
                     (key, value))
        conn.commit()


def bron_afdruk(config: Path) -> dict[str, tuple]:
    """Inhoud en stat van alle live SQLite-bestanden (ook of er een -shm bij kwam)."""
    uit = {}
    for map_ in ("core", "encode"):
        for path in sorted((config / map_).glob("*.db*")):
            info = path.stat()
            uit[str(path)] = (hashlib.sha256(path.read_bytes()).hexdigest(), info.st_size,
                              info.st_mtime_ns, info.st_ino)
    return uit


def zet_om(cl, config: Path, werk: Path, **kw) -> str:
    return omzetting.omzetten(config, werk, ENCODER_MIGRATIES, cl, log=lambda _m: None, **kw)


def _q(cl, sql: str, *args, db: str | None = None):
    with status.verbind(cl, db) as conn:
        cur = conn.execute(sql, args or None)
        return cur.fetchall() if cur.description else None


def _meta(cl) -> dict | None:
    with status.verbind(cl) as conn:
        return status.lees_meta(conn)


def _token_1_3_8(config: Path):
    """Wat 1.3.8 (regel 1-5) van de tokenbestanden vindt: (reden, verwacht)."""
    return schema.pg_status(config / "core")


# -- omzetting van elke fixture ------------------------------------------------------------------
@pytest.mark.parametrize("versie", VERSIES)
def test_omzetting_van_elke_fixture_telling_en_hash_gelijk(omg, versie):
    cl, config, werk = omg
    maak_kern(config, versie)
    if versie == "1.3.7":
        maak_av1(config)
    voor = bron_afdruk(config)
    database_id = zet_om(cl, config, werk)
    assert bron_afdruk(config) == voor  # de live SQLite is nooit aangeraakt
    meta = _meta(cl)
    assert meta["klaar"] and meta["database_id"] == database_id
    assert meta["sqlite"] == status.sqlite_identiteit(config) and meta["export"] is None
    for path in status.bestanden(config):
        assert json.loads(path.read_bytes()) == {k: meta[k] for k in status.TOKENVELDEN}
        assert path.stat().st_mode & 0o777 == 0o600
    assert _token_1_3_8(config) == ("geen export", None)  # 1.3.8: alleen-lezen
    # 1) elke doeltabel heeft precies de telling en hash die tijdens het kopiëren van de
    #    werkkopie zijn vastgelegd; 2) onafhankelijk nagerekend op een verse, gemigreerde kopie
    #    van dezelfde bron: tellingen gelijk, hash gelijk behalve rijen die een migratie met de
    #    toepassingstijd maakt
    k = omzetting.kaart()
    kopie = Path(tempfile.mkdtemp(dir=werk))
    paden = omzetting.werkkopie(config, kopie, ENCODER_MIGRATIES, {"nieuw": versie})
    vastgelegd = {r[0]: (r[1], r[2]) for r in _q(
        cl, "SELECT tabel, doel_rijen, bron_hash FROM core.pg_omzetting WHERE tabel <> %s",
        omzetting.AFRONDEN)}
    afwijkend = set()
    with status.verbind(cl) as conn:
        conn.autocommit = False
        doel = omzetting.doeltabellen(conn)
        assert set(vastgelegd) == set(doel)
        gevuld = 0
        for tabel, kols in doel.items():
            with contextlib.closing(sqlite3.connect(paden[tabel.split(".")[0]])) as bron:
                kolommen = omzetting.kolommen(tabel, kols, bron, k)
                b = omzetting.bronhash(bron, tabel, kolommen)
            d = vergelijk.pg_tabel(conn, tabel, [c.naam for c in kolommen])
            extra = tabel in ("core.schema_migrations", "encode.schema_versie")
            if not extra:
                assert d == vastgelegd[tabel], tabel
            assert d[0] == b[0] + extra, tabel  # + 200_basis / 100
            if d[1] != b[1] and not extra:
                afwijkend.add(tabel)
            gevuld += bool(d[0])
        conn.rollback()
    assert afwijkend <= MIGRATIETIJD, afwijkend
    assert gevuld >= (20 if versie != "1.2.1" else 5)
    # identity: de volgende waarde ligt boven max(id), ook voor AUTOINCREMENT-tabellen
    with status.verbind(cl) as conn:
        omzetting.verifieer(conn, sorted(doel))
    if versie == "1.3.7":
        assert _q(cl, "SELECT count(*) FROM encode.job")[0][0] >= 1
        assert len([t for t, (n, _h) in vastgelegd.items() if t.startswith("encode.") and n]) >= 25


def test_outbox_reeks_volgt_sqlite_sequence_na_gewiste_hoogste_rij(omg):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    with contextlib.closing(sqlite3.connect(config / "core" / "mediaguard.db")) as conn:
        hoogste = conn.execute("SELECT max(id) FROM outbox_events").fetchone()[0] or 0
        conn.execute("INSERT OR REPLACE INTO sqlite_sequence(name, seq) VALUES "
                     "('outbox_events', ?)", (hoogste + 50,))
        conn.commit()
    zet_om(cl, config, werk)
    laatste, geroepen = _q(cl, "SELECT last_value, is_called FROM "
                               "core.outbox_events_id_seq")[0]
    assert geroepen and laatste == hoogste + 50


# -- live SQLite ongewijzigd over tien starts ----------------------------------------------------
def test_live_sqlite_ongewijzigd_over_tien_starts(omg, monkeypatch):
    """Tien starts van 1.4.0 na het token, met de echte voorbereiding: ``aio.prepare_start``
    (met ``aio.prepare``: bootstrap en event_keys, niet nagebootst), daarna de toestandsmachine en
    de schemacontrole van de kern. De live SQLite blijft bytegelijk (review S5 r2)."""
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    maak_av1(config)
    zet_om(cl, config, werk)
    voor = bron_afdruk(config)
    env = {"MG_AIO_CONFIG": str(config), "MG_AIO_WORK": str(werk),
           "MG_AIO_DATA": str(werk / "data"), "MG_PG_BIN": str(cl.bin),
           "MG_PG_SOCKET_DIR": str(cl.socket_dir)}
    for naam in ("MG_BOOTSTRAP_SECRETS", "MG_BOOTSTRAP_APPDATA", "MG_BOOTSTRAP_WORK",
                 "MG_BOOTSTRAP_DATA"):
        monkeypatch.delenv(naam, raising=False)
    echt_prepare, voorbereid = aio.prepare, []
    monkeypatch.setattr(aio, "prepare", lambda e: voorbereid.append(1) or echt_prepare(e))
    from mediaguard.db import Database

    for _ in range(10):
        start_env = dict(env)
        meldingen = aio.prepare_start(start_env, config, None)
        assert all("niet gekoppeld" in m for m in meldingen), meldingen  # geen echte mounts
        assert not start_env.get(schema.AIO_RECOVERY_ENV)
        assert status.beslis(config, cl).soort == "pg"
        db = Database(config / "core" / "mediaguard.db")
        assert db.check_schema() is True  # alleen-lezen, zonder de SQLite te openen
    assert len(voorbereid) == 10  # de echte aio.prepare liep elke start
    assert bron_afdruk(config) == voor
    assert not (config / "core" / "mediaguard.db-shm").exists()


# -- hervatten ----------------------------------------------------------------------------------
_KILL_NA = """
import os, signal, sys
from mediaguard.pg import omzetting
n = int(sys.argv[1]); gezien = []
def na(tabel):
    gezien.append(tabel)
    if len(gezien) == n:
        os.kill(os.getpid(), signal.SIGKILL)
omzetting.na_tabel = na
sys.exit(omzetting.main(sys.argv[2:]))
"""


def _omzet_proces(cl, config: Path, werk: Path, kill_na: int | None = None):
    env = {**os.environ, "MG_AIO_CONFIG": str(config), "MG_PG_BIN": str(cl.bin),
           "MG_PG_SOCKET_DIR": str(cl.socket_dir),
           "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    args = ["--config", str(config), "--work", str(werk), "--encoder-migrations",
            str(ENCODER_MIGRATIES)]
    argv = ([sys.executable, "-c", _KILL_NA, str(kill_na), *args] if kill_na
            else [sys.executable, "-m", "mediaguard.pg.omzetting", *args])
    return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=600,
                          check=False)


def test_kill_na_n_tabellen_en_daarna_hervatten(omg):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    maak_av1(config)
    voor = bron_afdruk(config)
    proc = _omzet_proces(cl, config, werk, kill_na=12)
    assert proc.returncode == -signal.SIGKILL, proc.stderr
    assert not any(map(os.path.lexists, status.bestanden(config)))  # geen token
    klaar = _q(cl, "SELECT tabel, bron_hash FROM core.pg_omzetting WHERE status = 'klaar'")
    assert len(klaar) == 12
    assert status.beslis(config, cl).soort == "omzetten"  # zelfde bron: hervatten
    proc = _omzet_proces(cl, config, werk)
    assert proc.returncode == 0, proc.stderr
    regels = [r for r in proc.stdout.splitlines() if " rijen" in r]
    gekopieerd = {r.split(": ")[1] for r in regels}
    assert not gekopieerd & {t for t, _h in klaar}  # de klare tabellen zijn overgeslagen
    assert _meta(cl)["klaar"]
    assert status.beslis(config, cl).soort == "pg"
    assert bron_afdruk(config) == voor


def test_half_cluster_van_een_gewijzigde_bron_wordt_opgeruimd(omg):
    cl, config, werk = omg
    maak_kern(config, "1.3.6")
    assert _omzet_proces(cl, config, werk, kill_na=5).returncode == -signal.SIGKILL
    # 1.3.8 heeft intussen gedraaid (de bron schreef: geen token, dus mocht dat)
    schrijf_state(config, "tussendoor", "1")
    besluit = status.beslis(config, cl)
    assert besluit.soort == "omzetten" and "opgeruimd" in besluit.log[0]
    assert _q(cl, "SELECT to_regclass('core.pg_meta')")[0][0] is None
    zet_om(cl, config, werk)
    assert _q(cl, "SELECT value_json FROM core.system_state WHERE key = 'tussendoor'") == [("1",)]


# -- stap B --------------------------------------------------------------------------------------
def test_geen_token_geen_cluster_wordt_omzetten_en_verse_installatie_zonder_bron(omg):
    cl, config, werk = omg
    assert status.beslis(config, cl).soort == "omzetten"
    zet_om(cl, config, werk)  # verse installatie: lege, gemigreerde werkkopie
    assert status.beslis(config, cl).soort == "pg"
    assert not (config / "core" / "mediaguard.db").exists()
    assert _q(cl, "SELECT count(*) FROM core.offsite_target_generation")[0][0] == 1
    assert _q(cl, "SELECT version FROM core.schema_migrations WHERE version = '200_basis'")


def test_token_en_gelijke_identiteit_start_op_pg_zonder_sqlite_te_openen(omg):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    voor = bron_afdruk(config)
    assert status.beslis(config, cl).soort == "pg"
    assert bron_afdruk(config) == voor


def test_n1_oude_versie_schrijft_na_de_omzetting_geeft_conflict(omg):
    """N1: 1.3.6 (zonder wacht op het token) schrijft na de omzetting op SQLite."""
    cl, config, werk = omg
    maak_kern(config, "1.3.6")
    zet_om(cl, config, werk)
    schrijf_state(config, "door-1.3.6", "1")
    voor = bron_afdruk(config)
    besluit = status.beslis(config, cl)
    assert besluit.soort == "conflict" and "kiest niet zelf" in besluit.reden
    assert bron_afdruk(config) == voor and _meta(cl)["klaar"]  # niets aangeraakt


def test_conflictkeuze_pg_verplaatst_sqlite_en_start_op_pg(omg):
    cl, config, werk = omg
    maak_kern(config, "1.3.6")
    zet_om(cl, config, werk)
    database_id = _meta(cl)["database_id"]
    (config / "core" / "mediaguard.db-wal").write_bytes(b"")  # 'gewijzigd'
    assert status.beslis(config, cl).soort == "conflict"  # de bewaker toont het conflict
    assert status.main(["--config", str(config), "kies", "pg"]) == 2  # zonder --bevestig niets
    assert status.lees_keuze(config) is None
    assert status.main(["--config", str(config), "kies", "pg", "--bevestig"]) == 0
    besluit = status.beslis(config, cl, status.lees_keuze(config))
    assert besluit.soort == "pg"
    bewaard = list((config / "core" / "backups" / "voor-terugzetten").glob("*/core/*"))
    assert {p.name for p in bewaard} >= {"mediaguard.db", "mediaguard.db-wal"}
    assert not (config / "core" / "mediaguard.db").exists()
    assert _meta(cl)["database_id"] == database_id
    assert status.lees_keuze(config) is None
    assert status.beslis(config, cl).soort == "pg"


def test_conflictkeuze_sqlite_bewaart_pg_en_zet_opnieuw_om(omg):
    cl, config, werk = omg
    maak_kern(config, "1.3.6")
    zet_om(cl, config, werk)
    oud = _meta(cl)["database_id"]
    schrijf_state(config, "na", "2")
    assert status.beslis(config, cl).soort == "conflict"
    assert status.main(["--config", str(config), "kies", "sqlite", "--bevestig"]) == 0
    besluit = status.beslis(config, cl, status.lees_keuze(config))
    assert besluit.soort == "omzetten"
    assert not any(map(os.path.lexists, status.bestanden(config)))
    bewaard = [r[0] for r in _q(cl, "SELECT datname FROM pg_database WHERE datname LIKE "
                                    "'mediaguard_voor_%'", db="postgres")]
    assert len(bewaard) == 1
    assert _q(cl, "SELECT database_id::text FROM core.pg_meta", db=bewaard[0]) == [(oud,)]
    cl.ensure_roles()  # zoals de bewaker na de herstart: een nieuwe, lege database
    zet_om(cl, config, werk)
    assert _meta(cl)["database_id"] != oud
    assert _q(cl, "SELECT value_json FROM core.system_state WHERE key = 'na'") == [("2",)]


def _kies(config: Path, keuze: str) -> int:
    return status.main(["--config", str(config), "kies", keuze, "--bevestig"])


def test_kies_weigert_zonder_actueel_conflict_en_wordt_gewist_bij_pg(omg, monkeypatch):
    """Ronde 2 (§3.3): geen keuze 'op voorhand'; een besluit zonder conflict wist alles."""
    monkeypatch.delenv("PUID", raising=False)
    cl, config, werk = omg
    maak_kern(config, "1.3.6")
    zet_om(cl, config, werk)
    assert status.beslis(config, cl).soort == "pg"
    assert _kies(config, "sqlite") == 2 and status.lees_keuze(config) is None
    # ook een met de hand gezette keuze geldt niet en wordt bij 'pg' gewist
    (config / "core" / status.KEUZE_BESTAND).write_text(json.dumps(
        {"keuze": "sqlite", "bevestigd": True}))
    assert status.beslis(config, cl, status.lees_keuze(config)).soort == "pg"
    assert status.lees_keuze(config) is None
    assert not (config / "core" / status.WACHT_BESTAND).exists()
    # het N1-conflict daarna wordt niet automatisch beslist
    schrijf_state(config, "door-1.3.6", "1")
    voor = bron_afdruk(config)
    assert status.beslis(config, cl, status.lees_keuze(config)).soort == "conflict"
    assert bron_afdruk(config) == voor and _meta(cl)["klaar"]
    # een keuze die niet bij het getoonde conflict hoort: geweigerd
    assert _kies(config, "cluster-weggooien") == 2


def test_keuze_geldt_alleen_bij_dezelfde_sqlite_toestand(omg, monkeypatch):
    monkeypatch.delenv("PUID", raising=False)
    cl, config, werk = omg
    maak_kern(config, "1.3.6")
    zet_om(cl, config, werk)
    schrijf_state(config, "a", "1")
    assert status.beslis(config, cl).soort == "conflict"
    assert _kies(config, "sqlite") == 0
    keuze = status.lees_keuze(config)
    assert keuze["database_id"] == _meta(cl)["database_id"]
    assert keuze["sqlite"] == status.sqlite_identiteit(config)
    schrijf_state(config, "b", "2")  # 1.3.6 schrijft na het kiezen nog eens
    voor = bron_afdruk(config)
    assert _kies(config, "sqlite") == 2  # de getoonde toestand is achterhaald
    besluit = status.beslis(config, cl, status.lees_keuze(config))
    assert besluit.soort == "conflict" and bron_afdruk(config) == voor
    assert len(_q(cl, "SELECT 1 FROM pg_database WHERE datname LIKE 'mediaguard_voor_%'",
                  db="postgres")) == 0  # niets hernoemd
    assert _kies(config, "sqlite") == 0  # opnieuw kiezen voor de nieuwe toestand werkt
    assert status.beslis(config, cl, status.lees_keuze(config)).soort == "omzetten"


def test_kies_eigenaar_uit_puid_of_configmap_en_luid_falen(omg, monkeypatch):
    cl, config, werk = omg
    maak_kern(config, "1.3.6")
    zet_om(cl, config, werk)
    schrijf_state(config, "a", "1")
    assert status.beslis(config, cl).soort == "conflict"
    path = config / "core" / status.KEUZE_BESTAND
    monkeypatch.setenv("PUID", str(os.getuid() + 1))  # de bewaker is een ander (geen root hier)
    monkeypatch.setenv("PGID", str(os.getgid()))
    assert _kies(config, "pg") == 1 and not path.exists()
    monkeypatch.delenv("PUID")
    monkeypatch.delenv("PGID")
    assert status._eigenaar(config) == (os.stat(config / "core").st_uid,
                                        os.stat(config / "core").st_gid)
    assert _kies(config, "pg") == 0 and path.stat().st_uid == os.getuid()


def _met_export(cl, config: Path, *, rij_in_sqlite: bool) -> dict:
    """Bootst een export (S6) na: token met export, en eventueel de rij in de SQLite."""
    meta = _meta(cl)
    export = {"export_id": status.nieuw_database_id(), "geexporteerd_op": status.nu(),
              "door": "1.4.0"}
    if rij_in_sqlite:
        with contextlib.closing(sqlite3.connect(config / "core" / "mediaguard.db")) as conn:
            conn.execute("INSERT OR REPLACE INTO system_state(key, value_json, updated_at) VALUES "
                         "('pg_export', ?, 'nu')", (json.dumps({
                             "formaat": 1, "database_id": meta["database_id"],
                             "export_id": export["export_id"],
                             "geexporteerd_op": export["geexporteerd_op"]}),))
            conn.commit()
    nieuw = {**meta, "export": export, "sqlite": status.sqlite_identiteit(config)}
    with status.verbind(cl) as conn:
        status.schrijf_meta(conn, export=export, sqlite=nieuw["sqlite"])
    status.schrijf_bestanden_uit_meta(config, nieuw)
    return nieuw


def test_export_zonder_latere_wijziging_wordt_ingetrokken(omg):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    _met_export(cl, config, rij_in_sqlite=True)
    assert _token_1_3_8(config)[1] is not None  # 1.3.8 zou nu mogen schrijven
    besluit = status.beslis(config, cl)
    assert besluit.soort == "pg" and "ingetrokken" in besluit.log[0]
    assert _meta(cl)["export"] is None
    assert _token_1_3_8(config) == ("geen export", None)


def test_export_waarop_1_3_8_schreef_wordt_opnieuw_omgezet(omg):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    _met_export(cl, config, rij_in_sqlite=True)
    schrijf_state(config, "door-1.3.8", "1")
    besluit = status.beslis(config, cl)
    assert besluit.soort == "omzetten" and "bewaard als mediaguard_voor_" in besluit.log[0]
    assert not any(map(os.path.lexists, status.bestanden(config)))
    cl.ensure_roles()
    zet_om(cl, config, werk)
    assert _q(cl, "SELECT value_json FROM core.system_state WHERE key = 'door-1.3.8'") == [
        ("1",)]


def test_export_gewijzigd_zonder_eigen_exporttoken_geeft_conflict(omg):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    _met_export(cl, config, rij_in_sqlite=False)
    schrijf_state(config, "vreemd", "1")
    assert status.beslis(config, cl).soort == "conflict"
    assert _meta(cl)["klaar"]


def test_onleesbaar_cluster_geeft_probleem_en_wist_niets(omg, monkeypatch):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    voor = bron_afdruk(config)
    elders = pgc.Cluster(config, bin=cl.bin, socket_dir=cl.socket_dir.with_name("weg"))
    besluit = status.beslis(config, elders)
    assert besluit.soort == "probleem" and besluit.cluster_onleesbaar
    assert "niets gewist" in besluit.reden and bron_afdruk(config) == voor
    assert (cl.data / "PG_VERSION").exists()
    zet_om(cl, config, werk)
    besluit = status.beslis(config, elders)  # met token: geen 'cluster weggooien'
    assert besluit.soort == "probleem" and not besluit.cluster_onleesbaar


def test_keuze_cluster_weggooien_via_pg_fase_bewaart_het_cluster(omg, monkeypatch):
    import threading
    import types

    monkeypatch.delenv("PUID", raising=False)
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    nep = Path(tempfile.mkdtemp(prefix="mgs5-nep-"))  # nooit het cluster van deze module
    env = {"MG_AIO_CONFIG": str(nep), "MG_AIO_WORK": str(werk), "MG_PG_BIN": str(cl.bin),
           "MG_PG_SOCKET_DIR": str(cl.socket_dir.with_name("weg"))}
    elders = pgc.Cluster.from_env(env)  # onbereikbaar, met een eigen (nep)datamap
    elders.data.mkdir(parents=True)
    (elders.data / "PG_VERSION").write_text("18\n")
    assert _kies(config, "cluster-weggooien") == 2  # nog niets getoond: geweigerd
    besluit = status.beslis(config, elders)
    assert besluit.soort == "probleem" and besluit.keuzes == ("cluster-weggooien",)
    assert _kies(config, "cluster-weggooien") == 0
    voor = bron_afdruk(config)

    def tot_gezond(env_, config_, _stop, _show, _early, **_k):
        aio._cluster_bewaren_op_verzoek(env_, config_)
        return None  # daarna zou initdb een nieuw cluster maken

    monkeypatch.setattr(aio, "postgres_tot_gezond", tot_gezond)
    getoond: list[str] = []
    pg = types.SimpleNamespace(proc=None, next_start=0)
    assert aio.pg_fase(env, config, threading.Event(), getoond.append, None, pg) is None
    assert getoond == [] and not elders.data.exists()
    assert [p.name for p in elders.base.glob("data.bewaard-*/PG_VERSION")] == ["PG_VERSION"]
    assert status.lees_keuze(config) is None and status.lees_wacht(config) is None
    assert bron_afdruk(config) == voor
    shutil.rmtree(nep)


def test_afgerond_zonder_token_en_werkkopie_weg_ruimt_op_en_zet_om(omg, monkeypatch):
    """Ronde 2 (omgekeerde van de proef p5): AFRONDEN klaar, /work leeg, een opnieuw gemaakte
    werkkopie wijkt af → het halve cluster (klaar = false) gaat weg en de omzetting loopt af."""
    cl, config, werk = omg
    maak_kern(config, "1.3.0")  # bron met SQLite-migraties op de kopie
    voor = bron_afdruk(config)
    echte = omzetting.verifieer

    def kill(*_a, **_k):
        raise Kill("verifieer")

    monkeypatch.setattr(omzetting, "verifieer", kill)
    with pytest.raises(Kill):
        zet_om(cl, config, werk)
    monkeypatch.setattr(omzetting, "verifieer", echte)
    shutil.rmtree(werk / omzetting.WERKMAP)
    assert status.beslis(config, cl).soort == "omzetten"
    zet_om(cl, config, werk)
    assert _meta(cl)["klaar"] and all(path.exists() for path in status.bestanden(config))
    assert status.beslis(config, cl).soort == "pg"
    assert bron_afdruk(config) == voor


# -- stap A --------------------------------------------------------------------------------------
@pytest.mark.parametrize("bestand", ["hoofdbestand", "kopie"])
@pytest.mark.parametrize("schade", ["weg", "kapot"])
def test_n2_een_tokenbestand_weg_of_kapot_wordt_hersteld_uit_pg_meta(omg, bestand, schade):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    path = dict(zip(("hoofdbestand", "kopie"), status.bestanden(config), strict=True))[bestand]
    goed = path.read_bytes()
    if schade == "weg":
        path.unlink()
    else:
        path.write_text("{kapot")
    assert _token_1_3_8(config)[0] is not None  # 1.3.8 blijft intussen alleen-lezen
    besluit = status.beslis(config, cl)
    assert besluit.soort == "pg" and "hersteld" in besluit.log[0]
    assert path.read_bytes() == goed and _meta(cl)["klaar"]


def test_beide_tokenbestanden_weg_en_bron_gelijk_worden_herschreven(omg):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    for path in status.bestanden(config):
        path.unlink()
    assert status.beslis(config, cl).soort == "pg"
    assert all(path.exists() for path in status.bestanden(config))


def test_beide_tokenbestanden_weg_en_bron_gewijzigd_geeft_conflict(omg):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    for path in status.bestanden(config):
        path.unlink()
    schrijf_state(config, "schreef", "1")
    assert status.beslis(config, cl).soort == "conflict"
    assert not any(path.exists() for path in status.bestanden(config))


def test_beide_tokenbestanden_onleesbaar_probleem_daarna_herstellen_via_keuze(omg):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    for path in status.bestanden(config):
        path.write_text("niet-json")
    besluit = status.beslis(config, cl)
    assert besluit.soort == "probleem" and "onleesbaar" in besluit.reden
    assert _meta(cl)["klaar"]  # niets gewist
    assert _kies(config, "tokenbestanden-herstellen") == 0
    assert status.beslis(config, cl, status.lees_keuze(config)).soort == "pg"
    assert status.lees_keuze(config) is None


def test_tokenbestand_van_een_andere_database_geeft_probleem(omg):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    hoofd = status.bestanden(config)[0]
    vreemd = {**json.loads(hoofd.read_bytes()), "database_id": status.nieuw_database_id()}
    status.schrijf_bestand(hoofd, vreemd)
    besluit = status.beslis(config, cl)
    assert besluit.soort == "probleem" and "andere database" in besluit.reden
    assert json.loads(hoofd.read_bytes()) == vreemd


def test_vreemd_tokenbestand_keuze_herstellen_wordt_uitgevoerd(omg):
    """Review S5 r2: de aangeboden keuze 'tokenbestanden-herstellen' werd nooit uitgevoerd."""
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    hoofd, kopie = status.bestanden(config)
    goed = kopie.read_bytes()
    status.schrijf_bestand(hoofd, {**json.loads(goed), "database_id": status.nieuw_database_id()})
    assert status.beslis(config, cl).soort == "probleem"
    assert _kies(config, "tokenbestanden-herstellen") == 0
    besluit = status.beslis(config, cl, status.lees_keuze(config))
    assert besluit.soort == "pg" and "SQLite ongewijzigd" in besluit.log[0]
    assert hoofd.read_bytes() == kopie.read_bytes() == goed
    assert status.lees_keuze(config) is None


def test_vreemd_tokenbestand_keuze_herstellen_met_gewijzigde_sqlite_geeft_conflict(omg):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    hoofd = status.bestanden(config)[0]
    vreemd = {**json.loads(hoofd.read_bytes()), "database_id": status.nieuw_database_id()}
    status.schrijf_bestand(hoofd, vreemd)
    assert status.beslis(config, cl).soort == "probleem"
    assert _kies(config, "tokenbestanden-herstellen") == 0
    keuze = status.lees_keuze(config)
    schrijf_state(config, "tussendoor", "1")
    keuze["sqlite"] = status.sqlite_identiteit(config)  # dezelfde keuze, nu gewijzigde SQLite
    assert status.beslis(config, cl, keuze).soort == "conflict"
    assert json.loads(hoofd.read_bytes()) == vreemd  # niets herschreven


def test_tokenbestanden_zonder_voltooide_database_geven_probleem(omg):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    _q(cl, "UPDATE core.pg_meta SET klaar = false")
    besluit = status.beslis(config, cl)
    assert besluit.soort == "probleem"
    assert all(path.exists() for path in status.bestanden(config))


def test_onderbroken_export_in_de_bestanden_wordt_afgemaakt_volgens_pg_meta(omg):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    meta = _meta(cl)
    export = {"export_id": status.nieuw_database_id(), "geexporteerd_op": status.nu(),
              "door": "1.4.0"}
    with status.verbind(cl) as conn:  # export: pg_meta gezet, daarna gestopt
        status.schrijf_meta(conn, export=export)
    assert _token_1_3_8(config) == ("geen export", None)
    besluit = status.beslis(config, cl)
    # afgemaakt volgens pg_meta, daarna (zelfde identiteit) weer ingetrokken
    assert besluit.soort == "pg" and "hersteld" in besluit.log[0]
    assert _meta(cl)["export"] is None and meta["database_id"] == _meta(cl)["database_id"]


# -- kill tussen elke schrijfstap van §3.5 ------------------------------------------------------
def _kill_na(stap: str):
    def na(gezien: str) -> None:
        if gezien == stap:
            raise Kill(stap)
    return na


@pytest.mark.parametrize("stap", ["pg_meta", "kopie", "hoofdbestand"])
def test_kill_tijdens_het_vastleggen_van_het_token(omg, stap):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    status.na_stap = _kill_na(stap)
    with pytest.raises(Kill):
        zet_om(cl, config, werk)
    status.na_stap = lambda _s: None
    reden, verwacht = _token_1_3_8(config)
    assert verwacht is None  # 1.3.8 schrijft in geen enkele tussentoestand
    assert reden is not None or not any(map(os.path.lexists, status.bestanden(config)))
    assert status.beslis(config, cl).soort == "pg"
    assert all(path.exists() for path in status.bestanden(config))


@pytest.mark.parametrize("stap", ["hoofdbestand", "kopie", "pg_meta"])
def test_kill_tijdens_het_intrekken_van_een_export(omg, stap):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    zet_om(cl, config, werk)
    _met_export(cl, config, rij_in_sqlite=True)
    status.na_stap = _kill_na(stap)
    with pytest.raises(Kill):
        status.beslis(config, cl)
    status.na_stap = lambda _s: None
    assert _token_1_3_8(config)[1] is None  # na de eerste stap al alleen-lezen voor 1.3.8
    assert status.beslis(config, cl).soort == "pg"
    assert _meta(cl)["export"] is None and _token_1_3_8(config) == ("geen export", None)


@pytest.mark.parametrize("stap", ["hernoemd", "hoofdbestand"])
def test_kill_tijdens_hernoemen_na_conflictkeuze_sqlite(omg, stap):
    cl, config, werk = omg
    maak_kern(config, "1.3.6")
    zet_om(cl, config, werk)
    (config / "core" / "mediaguard.db-wal").write_bytes(b"")
    assert status.beslis(config, cl).soort == "conflict"
    assert _kies(config, "sqlite") == 0
    status.na_stap = _kill_na(stap)
    with pytest.raises(Kill):
        status.beslis(config, cl, status.lees_keuze(config))
    status.na_stap = lambda _s: None
    cl.ensure_roles()  # de bewaker start PostgreSQL opnieuw: een lege database mediaguard
    besluit = status.beslis(config, cl, status.lees_keuze(config))
    assert besluit.soort == "omzetten", besluit.reden
    assert not any(map(os.path.lexists, status.bestanden(config)))


# -- nette stop: type, NUL, ruimte, disk-full ---------------------------------------------------
@pytest.mark.parametrize("geval", ["tekst-in-integer", "nul-in-tekst", "blob-in-tekst",
                                   "null-in-sleutel"])
def test_onverwacht_type_of_nul_stopt_netjes(omg, geval):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    with contextlib.closing(sqlite3.connect(config / "core" / "mediaguard.db")) as conn:
        if geval == "tekst-in-integer":
            conn.execute("UPDATE users SET disabled = 'ja'")
        elif geval == "nul-in-tekst":
            conn.execute("INSERT INTO system_state VALUES ('nul', ?, 'nu')", ("a\x00b",))
        elif geval == "blob-in-tekst":
            conn.execute("INSERT INTO system_state VALUES ('blob', ?, 'nu')", (b"\x01\x02",))
        else:
            conn.execute("INSERT INTO locks VALUES (NULL, 'o', 'p', 'nu', 'later')")
        conn.commit()
    voor = bron_afdruk(config)
    with pytest.raises(omzetting.OmzetFout) as fout:
        zet_om(cl, config, werk)
    assert "niets gegokt" in str(fout.value) or "NUL" in str(fout.value), fout.value
    assert bron_afdruk(config) == voor
    assert not any(map(os.path.lexists, status.bestanden(config)))
    assert not _meta(cl)["klaar"]
    assert _q(cl, "SELECT count(*) FROM core.pg_omzetting WHERE status = 'mislukt'")[0][0] == 1


def test_te_weinig_ruimte_stopt_voor_er_iets_gebeurt(omg):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    voor = bron_afdruk(config)
    with pytest.raises(omzetting.OmzetFout, match="te weinig vrije ruimte"):
        zet_om(cl, config, werk, vrij=lambda _p: 10 * 2**20)
    assert bron_afdruk(config) == voor
    assert not (werk / omzetting.WERKMAP).exists()
    assert _meta(cl) is None  # niets aangemaakt


def _bronsets(config: Path) -> list[Path]:
    return sorted(p for p in config.joinpath(*omzetting.BRONSET_MAP).glob("*") if p.is_dir())


def test_bronset_voor_de_omzetting_bytegelijk_en_bron_ongewijzigd(omg, monkeypatch):
    """§3.1 (ronde 2b): ruwe kopie vóór de eerste omzetting, in plaats van _preupdate."""
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    maak_av1(config)
    # zoals na een harde stop van 1.3.x: -wal en -shm blijven liggen
    script = ("import os, sqlite3, sys; c = sqlite3.connect(sys.argv[1]); "
              "c.execute('PRAGMA wal_autocheckpoint=0'); "
              "c.execute(\"INSERT INTO system_state VALUES ('na-stop', '1', 'nu')\"); "
              "c.commit(); os._exit(0)")
    subprocess.run([sys.executable, "-c", script, str(config / "core" / "mediaguard.db")],
                   check=True)
    assert (config / "core" / "mediaguard.db-wal").stat().st_size > 0
    assert (config / "core" / "mediaguard.db-shm").exists()
    ident = status.sqlite_identiteit(config)
    bronbytes = {p.relative_to(config): p.read_bytes()
                 for map_ in ("core", "encode") for p in (config / map_).glob("*.db*")}
    voor = bron_afdruk(config)
    echte, gezien = omzetting.werkkopie, []

    def werkkopie(*args, **kw):
        gezien.append(_bronsets(config))
        return echte(*args, **kw)

    monkeypatch.setattr(omzetting, "werkkopie", werkkopie)
    zet_om(cl, config, werk)
    assert len(gezien) == 1 and len(gezien[0]) == 1  # de set stond er vóór de werkkopie
    (bronset,) = _bronsets(config)
    assert not bronset.name.startswith(".")
    kopie = {p.relative_to(bronset): p.read_bytes() for p in bronset.rglob("*.db*")}
    assert kopie == bronbytes  # bytegelijk, ook -wal/-shm
    assert json.loads((bronset / "bron.json").read_text()) == ident
    assert all(p.stat().st_mode & 0o777 == (0o700 if p.is_dir() else 0o600)
               for p in (bronset, *bronset.rglob("*")))
    assert bron_afdruk(config) == voor  # inhoud, grootte, mtime en inode van de live SQLite
    assert _q(cl, "SELECT value_json FROM core.system_state WHERE key = 'na-stop'") == [("1",)]


def test_bronset_niet_opnieuw_bij_hervatten(omg):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    omzetting.na_tabel = lambda _t: (_ for _ in ()).throw(Kill("na tabel"))
    with pytest.raises(Kill):
        zet_om(cl, config, werk)
    omzetting.na_tabel = lambda _t: None
    eerste = _bronsets(config)
    assert len(eerste) == 1
    zet_om(cl, config, werk)
    assert _bronsets(config) == eerste


def test_nieuwe_bron_in_dezelfde_seconde_krijgt_een_eigen_set(omg, monkeypatch):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    monkeypatch.setattr(status, "tijdlabel", lambda: "20261204-000000")
    eerste = omzetting.bronset(config, werk, status.sqlite_identiteit(config))
    inhoud = {p: p.read_bytes() for p in eerste.rglob("*") if p.is_file()}
    schrijf_state(config, "anders", "1")
    tweede = omzetting.bronset(config, werk, status.sqlite_identiteit(config))
    assert tweede != eerste and tweede.name == "20261204-000000-2"
    assert {p: p.read_bytes() for p in eerste.rglob("*") if p.is_file()} == inhoud


def test_ruimtetekort_voor_de_bronset_geen_omzetting_niets_gewist(omg):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    voor = bron_afdruk(config)
    bron = omzetting.bron_grootte(config)
    genoeg_zonder_set = 3 * bron + omzetting.MAX_WAL + omzetting.GB  # net te weinig voor de set
    with pytest.raises(omzetting.OmzetFout, match="te weinig vrije ruimte"):
        zet_om(cl, config, werk, vrij=lambda _p: genoeg_zonder_set)
    assert _bronsets(config) == [] and bron_afdruk(config) == voor
    assert _meta(cl) is None and not any(map(os.path.lexists, status.bestanden(config)))


def test_disk_full_tijdens_kopieren_probleem_niets_gewist_bron_heel(omg, monkeypatch):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    voor = bron_afdruk(config)
    import psycopg

    echt = omzetting.kopieer
    teller = []

    def vol(conn, bron, tabel, kols, ident):
        teller.append(tabel)
        if len(teller) == 3:
            conn.execute("SELECT 1")
            raise psycopg.errors.DiskFull("could not extend file: No space left on device")
        return echt(conn, bron, tabel, kols, ident)

    monkeypatch.setattr(omzetting, "kopieer", vol)
    with pytest.raises(psycopg.errors.DiskFull):
        zet_om(cl, config, werk)
    assert bron_afdruk(config) == voor
    assert not any(map(os.path.lexists, status.bestanden(config)))
    assert len(_q(cl, "SELECT tabel FROM core.pg_omzetting WHERE status = 'klaar'")) == 2
    assert status.beslis(config, cl).soort == "omzetten"  # hervatten, niets weggegooid
    monkeypatch.setattr(omzetting, "kopieer", echt)
    zet_om(cl, config, werk)
    assert status.beslis(config, cl).soort == "pg"


def test_disk_full_in_het_subproces_geeft_probleempagina_met_reden(omg, monkeypatch):
    """Het subproces stopt met exitcode 3 en de reden; de bewaker toont die en wist niets."""
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    voor = bron_afdruk(config)
    env = {"MG_AIO_CONFIG": str(config), "MG_AIO_WORK": str(werk), "MG_PG_BIN": str(cl.bin),
           "MG_PG_SOCKET_DIR": str(cl.socket_dir)}
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1]))
    monkeypatch.setattr(omzetting, "MAX_WAL", 2**62)  # alleen in dit proces: geen invloed
    import threading

    # ruimtetekort in het subproces: werkmap op een niet-bestaand pad
    reden = aio._omzet_subproces({**env, "MG_AIO_WORK": str(werk / "bestaat-niet")}, config,
                                 threading.Event())
    assert reden is not None and "niets gewist" in reden
    assert bron_afdruk(config) == voor
    assert not any(map(os.path.lexists, status.bestanden(config)))


# -- de fase vóór de diensten (aio.pg_fase) ------------------------------------------------------
class _Pg:
    """De PostgreSQL-dienst zoals pg_fase hem doorgeeft (draait: proc.poll() is None)."""

    class proc:  # noqa: N801
        @staticmethod
        def poll():
            return None


def _fase(cl, config: Path, werk: Path, monkeypatch, stop=None):
    import threading

    getoond: list[str] = []
    stop = stop or threading.Event()
    env = {"MG_AIO_CONFIG": str(config), "MG_AIO_WORK": str(werk), "MG_PG_BIN": str(cl.bin),
           "MG_PG_SOCKET_DIR": str(cl.socket_dir)}

    def omzetten_hier(_env, _config, _stop, _early, pg):
        try:
            zet_om(cl, config, werk)
        except omzetting.OmzetFout as exc:
            return f"omzetting gestopt: {exc}. Er is niets gewist", pg
        return None, pg

    monkeypatch.setattr(aio, "omzetten", omzetten_hier)

    def toon(reden: str) -> None:
        getoond.append(reden)
        stop.set()  # na de eerste probleempagina: de container stopt

    uit = aio.pg_fase(env, config, stop, toon, None, _Pg())
    return uit, getoond


def test_fase_zonder_token_zet_om_en_start_daarna_op_pg(omg, monkeypatch):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    voor = bron_afdruk(config)
    uit, getoond = _fase(cl, config, werk, monkeypatch)
    assert isinstance(uit, _Pg) and getoond == []
    assert all(path.exists() for path in status.bestanden(config))
    assert bron_afdruk(config) == voor


def test_fase_conflict_toont_probleempagina_en_start_geen_diensten(omg, monkeypatch):
    cl, config, werk = omg
    maak_kern(config, "1.3.6")
    zet_om(cl, config, werk)
    schrijf_state(config, "door-1.3.6", "1")
    voor = bron_afdruk(config)
    uit, getoond = _fase(cl, config, werk, monkeypatch)
    assert uit is None and len(getoond) == 1 and "kiest niet zelf" in getoond[0]
    assert bron_afdruk(config) == voor and _meta(cl)["klaar"]


class _Stop:
    """Een stop die de wachttijden van pg_fase vastlegt en na ``n`` pauzes stopt."""

    def __init__(self, n: int) -> None:
        self.n, self.pauzes = n, []

    def is_set(self) -> bool:
        return len(self.pauzes) >= self.n

    def wait(self, t: float) -> bool:
        self.pauzes.append(t)
        return self.is_set()

    def set(self) -> None:
        self.n = len(self.pauzes)


def test_fase_vaste_omzetfout_wacht_oplopend(omg, monkeypatch):
    """Ronde 2: een deterministische fout (NUL) niet elke 30 s opnieuw: 30 s → 15 min."""
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    schrijf_state(config, "nul", "a\x00b")
    voor = bron_afdruk(config)
    pogingen: list[int] = []

    def omzetten_hier(_env, _config, _stop, _early, pg):
        pogingen.append(1)
        try:
            zet_om(cl, config, werk)
        except omzetting.OmzetFout as exc:
            return f"omzetting gestopt: {exc}.", pg
        return None, pg

    monkeypatch.setattr(aio, "omzetten", omzetten_hier)
    getoond: list[str] = []
    stop = _Stop(7)
    env = {"MG_AIO_CONFIG": str(config), "MG_AIO_WORK": str(werk), "MG_PG_BIN": str(cl.bin),
           "MG_PG_SOCKET_DIR": str(cl.socket_dir)}
    assert aio.pg_fase(env, config, stop, getoond.append, None, _Pg()) is None
    assert stop.pauzes == [30, 60, 120, 240, 480, 900, 900] and len(pogingen) == 7
    assert "NUL" in getoond[-1] and "over 15 min" in getoond[-1]
    assert bron_afdruk(config) == voor


def test_fase_mislukte_omzetting_toont_reden_en_wist_niets(omg, monkeypatch):
    cl, config, werk = omg
    maak_kern(config, "1.3.7")
    schrijf_state(config, "nul", "a\x00b")
    voor = bron_afdruk(config)
    uit, getoond = _fase(cl, config, werk, monkeypatch)
    assert uit is None and len(getoond) == 1
    assert "NUL" in getoond[0] and "niets gewist" in getoond[0]
    assert bron_afdruk(config) == voor
    assert not any(map(os.path.lexists, status.bestanden(config)))


# -- integratie: aio.omzetten echt (ronde 2) ----------------------------------------------------
def test_aio_omzetten_echt_en_tien_starts_met_gelijke_bron(cluster, tmp_path, monkeypatch):
    """stop → omzettingsconfiguratie → subproces → normale configuratie, met een eigen echt
    PostgreSQL 18 (niet het modulecluster); daarna 10 herstarts van PostgreSQL (met de echte
    ``Cluster.prepare``) en de toestandsmachine, telkens met een gelijke afdruk van de live
    SQLite. De echte ``aio.prepare_start`` met ``aio.prepare`` en de schemacontrole staan in
    ``test_live_sqlite_ongewijzigd_over_tien_starts``."""
    import threading

    echt_build = aio.build_specs

    def zonder_landlock(env):  # de proefpaden liggen onder één tijdelijke map
        specs = echt_build(env)
        for spec in specs:
            if spec.name == "postgres":
                spec.restricted_roots = None
        return specs

    monkeypatch.setattr(aio, "build_specs", zonder_landlock)
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1]))
    monkeypatch.delenv("PUID", raising=False)
    config = tmp_path / "config"
    (config / "core").mkdir(parents=True)
    bootstrap.run(config / "secrets", [], [])
    maak_kern(config, "1.3.7")
    maak_av1(config)
    sock = Path(tempfile.mkdtemp(prefix="mgs5i-"))
    env = {"MG_AIO_CONFIG": str(config), "MG_AIO_WORK": str(tmp_path / "work"),
           "MG_AIO_DATA": str(tmp_path / "data"), "PATH": os.environ["PATH"],
           "MG_PG_BIN": str(cluster.bin), "MG_PG_SOCKET_DIR": str(sock / "pg"),
           "MG_AIO_ENCODER_DIR": str(ENCODER_MIGRATIES.parents[1])}
    (tmp_path / "work").mkdir()
    eigen = pgc.Cluster.from_env(env)
    early = aio.Supervisor([], None, None, stop_budget=20)
    voor = bron_afdruk(config)
    try:
        pg = aio.start_postgres(env, early)
        assert pg is not None and not pg.start_error, pg and pg.start_error
        assert status.beslis(config, eigen).soort == "omzetten"
        echt_sub, tijdens = aio._omzet_subproces, []

        def sub(*args):
            tijdens.append((eigen.data / "postgresql.conf").read_text())
            return echt_sub(*args)

        monkeypatch.setattr(aio, "_omzet_subproces", sub)
        problem, pg = aio.omzetten(env, config, threading.Event(), early, pg)
        assert problem is None and not pg.start_error
        assert "wal_level = minimal" in tijdens[0]  # het subproces liep in de omzettingsconfig
        assert "wal_level = minimal" not in (eigen.data / "postgresql.conf").read_text()
        assert all(path.exists() for path in status.bestanden(config))
        assert _meta(eigen)["klaar"] and bron_afdruk(config) == voor
        for _ in range(10):
            aio.stop_postgres(pg)
            pg = aio.start_postgres(env, early)
            assert pg is not None and not pg.start_error, pg and pg.start_error
            assert status.beslis(config, eigen).soort == "pg"
            assert bron_afdruk(config) == voor
    finally:
        early.stop()
        shutil.rmtree(sock, ignore_errors=True)

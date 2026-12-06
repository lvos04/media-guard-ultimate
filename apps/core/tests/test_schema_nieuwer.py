"""Bescherm bestaande voortgang als de database bij een andere release hoort."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_upgradebewijs import ub

from mediaguard import db as db_module
from mediaguard import emergency
from mediaguard.app import create_app
from mediaguard.config import Settings
from mediaguard.db import Database
from mediaguard.schema import SchemaTooNew

MELDING = ("database is van een nieuwere MediaGuard-versie; zet de bijpassende versie "
           "of de set van vóór de update terug")


@pytest.fixture
def nieuw_schema(tmp_path: Path) -> Path:
    path = tmp_path / "mediaguard.db"
    db = Database(path)
    db.initialize()
    db.close()
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("INSERT INTO schema_migrations VALUES ('001_andere_migratie', 'fixture')")
        # Ook een bekende migratie ontbreekt. Die mag nu niet worden toegepast.
        conn.execute("DELETE FROM schema_migrations WHERE version='005_api_key_scopes'")
    return path


def test_initialize_weigert_onbekende_migratie(nieuw_schema: Path) -> None:
    voor = ub.meet_db(nieuw_schema)
    db = Database(nieuw_schema)
    db.initialize()
    db.close()
    assert ub.meet_db(nieuw_schema) == voor
    assert not (nieuw_schema.parent / "backups").exists()
    assert db.read_only


@pytest.mark.sqlite_motor("SQLite schema_migrations herstelweergave; PG staat in test_db_pg.py")
@pytest.mark.parametrize("rol", ["core", "recovery"])
def test_herstelweergave_blokkeert_alle_routes_en_achtergrondwerk(
    nieuw_schema: Path, rol: str,
) -> None:
    voor = ub.meet_db(nieuw_schema)
    settings = Settings(role=rol, data_dir=nieuw_schema.parent, start_background=True)
    app = create_app(settings)
    assert emergency.active(app.state.ctx)
    with TestClient(app) as client:
        for verb, path in (
            ("GET", "/api/v1/auth/me"), ("POST", "/api/v1/auth/login"),
            ("POST", "/api/v1/backups"), ("POST", "/api/v1/backups/kopie/restore"),
            ("POST", "/api/v1/system/emergency-stop"), ("POST", "/api/v1/hooks/pre-grab"),
            ("GET", "/api/v1/onbekend"), ("GET", "/connector/v1/discover"),
        ):
            response = client.request(verb, path, json={} if verb == "POST" else None)
            assert response.status_code == 409
            assert response.json()["code"] == "schema_nieuwer"
            assert response.json()["message"] == MELDING
            assert response.json()["trace_id"]
        for path in ("/api/v1/health", "/healthz", "/readyz", "/connector/v1/health",
                     "/api/v1/health/summary", "/api/v1/admin/health"):
            response = client.get(path)
            assert response.status_code == 503
            assert response.json()["status"] == "down"
            assert response.json()["reason_code"] == "schema_nieuwer"
            if path == "/connector/v1/health":
                health = response.json()
                assert health["observed_at"]
                assert {check["name"]: check["status"] for check in health["checks"]} == {
                    "database": "down", "worker": "unknown", "jobs": "unknown",
                }
    assert ub.meet_db(nieuw_schema) == voor
    assert not (nieuw_schema.parent / "backups").exists()


def _pg_sql(app, *statements: str) -> None:  # type: ignore[no-untyped-def]
    import psycopg

    with psycopg.connect(app.state.ctx.db.dsn, autocommit=True) as conn:
        for statement in statements:
            conn.execute(statement)


_ENCODE_TABEL = ("CREATE SCHEMA IF NOT EXISTS encode",
                 "CREATE TABLE IF NOT EXISTS encode.schema_versie (versie INTEGER PRIMARY KEY, "
                 "naam TEXT NOT NULL, toegepast_op TEXT NOT NULL)",
                 "INSERT INTO encode.schema_versie VALUES (1, 'basis', 'fixture'), "
                 "(100, 'basis', 'fixture')")


@pytest.mark.parametrize("rol", ["core", "recovery"])
@pytest.mark.parametrize("te_nieuw", [
    "INSERT INTO core.schema_migrations VALUES ('999_toekomstig', 'fixture')",
    "INSERT INTO encode.schema_versie VALUES (999, 'toekomstig', 'fixture')",
], ids=["core", "encode"])
def test_pg_nieuwer_schema_geeft_herstelweergave(
    tmp_path: Path, pg_server: str, rol: str, te_nieuw: str,
) -> None:
    """MG-140 PG → PG: een te nieuw kern- of AV1-schema op PostgreSQL geeft 503/409
    ``schema_nieuwer`` en nooit een crash (AttributeError) of een gezonde app."""
    eerst = create_app(Settings(data_dir=tmp_path, start_background=False))
    if not isinstance(eerst.state.ctx.db, db_module.PgDatabase):
        pytest.skip("domein draait niet op PostgreSQL")
    _pg_sql(eerst, *_ENCODE_TABEL, te_nieuw)
    eerst.state.ctx.db.close()

    app = create_app(Settings(role=rol, data_dir=tmp_path, start_background=True))
    try:
        assert app.state.ctx.db.read_only
        assert app.state.ctx.db.read_only_message == MELDING
        assert emergency.active(app.state.ctx)
        with TestClient(app) as client:
            for verb, path in (("GET", "/api/v1/auth/me"), ("POST", "/api/v1/auth/login"),
                               ("POST", "/api/v1/backups"), ("GET", "/connector/v1/discover")):
                response = client.request(verb, path, json={} if verb == "POST" else None)
                assert response.status_code == 409
                assert response.json()["code"] == "schema_nieuwer"
                assert response.json()["message"] == MELDING
            for path in ("/api/v1/health", "/healthz", "/readyz", "/connector/v1/health"):
                response = client.get(path)
                assert response.status_code == 503
                assert response.json()["status"] == "down"
                assert response.json()["reason_code"] == "schema_nieuwer"
    finally:
        app.state.ctx.db.close()


def test_pg_bekend_av1_schema_start_gewoon(tmp_path: Path, pg_server: str) -> None:
    """Een bestaand ``encode.schema_versie`` met alleen bekende versies blokkeert niets
    (zonder ``encode``-schema dekt ``test_huidig_schema_start_gewoon`` het)."""
    eerst = create_app(Settings(data_dir=tmp_path, start_background=False))
    if not isinstance(eerst.state.ctx.db, db_module.PgDatabase):
        pytest.skip("domein draait niet op PostgreSQL")
    _pg_sql(eerst, *_ENCODE_TABEL)
    eerst.state.ctx.db.close()
    app = create_app(Settings(data_dir=tmp_path, start_background=False))
    with TestClient(app) as client:
        assert client.get("/api/v1/health").json()["status"] == "ok"
    assert not app.state.ctx.db.read_only
    app.state.ctx.db.close()


def test_huidig_schema_start_gewoon(tmp_path: Path) -> None:
    app = create_app(Settings(data_dir=tmp_path, start_background=False))
    with TestClient(app) as client:
        assert client.get("/api/v1/health").json()["status"] == "ok"
        assert client.get("/api/v1/auth/setup-status").status_code == 200
    assert not app.state.ctx.db.read_only
    assert not emergency.active(app.state.ctx)
    app.state.ctx.db.close()


def test_verbinding_weigert_onbekend_schema_zonder_initialize(nieuw_schema: Path) -> None:
    voor = ub.meet_db(nieuw_schema, intern=True)
    db = Database(nieuw_schema)
    with pytest.raises(SchemaTooNew):
        db.execute("CREATE TABLE proef (id INTEGER)")
    with pytest.raises(SchemaTooNew):
        db.fetch_all("SELECT 1")
    with pytest.raises(SchemaTooNew), db.transaction():
        pytest.fail("schrijftransactie geopend")
    assert ub.meet_db(nieuw_schema, intern=True) == voor


@pytest.mark.parametrize("in_wal", [False, True])
def test_voorcontrole_leest_ook_wal_en_maakt_geen_hulpbestanden(
    tmp_path: Path, in_wal: bool,
) -> None:
    db_path = tmp_path / "mediaguard.db"
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE schema_migrations (version TEXT PRIMARY KEY)")
        conn.commit()
        conn.execute("INSERT INTO schema_migrations VALUES ('999_toekomst')")
        conn.commit()
        if in_wal:
            assert db_path.with_suffix(".db-wal").stat().st_size > 0
            with pytest.raises(SchemaTooNew):
                Database(db_path).require_writable()
            return
    files = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    with pytest.raises(SchemaTooNew):
        Database(db_path).require_writable()
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == files


def test_ontbrekende_av1_migratiemap_heeft_eigen_melding(tmp_path: Path) -> None:
    from mediaguard.maintenance import preupdate

    with closing(sqlite3.connect(tmp_path / "app.db")) as conn, conn:
        conn.execute("CREATE TABLE schema_versie (versie INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO schema_versie VALUES (1)")
    with pytest.raises(RuntimeError, match="Migratiemap van de AV1-engine ontbreekt"):
        preupdate._encoder_pending(tmp_path, tmp_path / "ontbreekt")


@pytest.mark.sqlite_motor("SQLite schema_migrations en encode; PG in test_db_pg.py")
@pytest.mark.parametrize("gewijzigd", ["core", "encode"])
def test_schema_verandert_tussen_twee_processen(tmp_path: Path, gewijzigd: str) -> None:
    core = tmp_path / "core"
    encode = tmp_path / "encode" / "app.db"
    encode.parent.mkdir()
    with closing(sqlite3.connect(encode)) as conn, conn:
        conn.execute("CREATE TABLE schema_versie (versie INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO schema_versie VALUES (1)")
    app = create_app(Settings(data_dir=core, start_background=False))
    db = app.state.ctx.db
    gewijzigd_pad, toevoeging, verwijdering = {
        "core": (db.path, "INSERT INTO schema_migrations VALUES ('999_toekomst', 'proef')",
                 "DELETE FROM schema_migrations WHERE version='999_toekomst'"),
        "encode": (encode, "INSERT INTO schema_versie VALUES (999)",
                   "DELETE FROM schema_versie WHERE versie=999"),
    }[gewijzigd]
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/api/v1/health").status_code == 200
        with subprocess.Popen(  # noqa: S603 - vaste proefcode op een wegwerpdatabase
            [sys.executable, "-u", "-c", """
import sys
from pathlib import Path
from mediaguard.db import Database
from mediaguard.schema import SchemaTooNew
db = Database(Path(sys.argv[1]))
db.fetch_one('SELECT 1')
print('gereed', flush=True)
if sys.stdin.readline().strip() != 'schrijf':
    sys.exit(2)
try:
    db.execute('CREATE TABLE proef (id INTEGER)')
except SchemaTooNew:
    sys.exit(0)
sys.exit(1)
""", str(db.path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        ) as worker:
            try:
                assert worker.stdout is not None and worker.stdout.readline() == "gereed\n"
                with closing(sqlite3.connect(gewijzigd_pad)) as conn, conn:
                    conn.execute(toevoeging)
                voor = ub.meet(tmp_path, intern=True)
                # een nieuwer encoderschema ziet een ander proces binnen SCHEMA_RECHECK_S (1.3.4)
                time.sleep(db_module.SCHEMA_RECHECK_S + 0.1)
                assert worker.communicate("schrijf\n", timeout=10)[0] == ""
                assert worker.returncode == 0
                for route in ("/api/v1/health", "/healthz", "/readyz", "/connector/v1/health"):
                    response = client.get(route)
                    assert response.status_code == 503
                    assert response.json()["reason_code"] == "schema_nieuwer"
                response = client.post("/api/v1/auth/setup", json={})
                assert response.status_code == 409
                assert response.json()["code"] == "schema_nieuwer"
                assert emergency.active(app.state.ctx)
                assert ub.meet(tmp_path, intern=True) == voor
                assert not db.path.with_name("backups").exists()
                with closing(sqlite3.connect(gewijzigd_pad)) as conn, conn:
                    conn.execute(verwijdering)
                assert client.get("/api/v1/health").status_code == 503
                with pytest.raises(SchemaTooNew):
                    db.execute("CREATE TABLE andere_proef (id INTEGER)")
            finally:
                if worker.poll() is None:
                    worker.kill()
    db.close()


@pytest.mark.sqlite_motor("SQLite backup_to herstelroute; PG in test_terugzetten_pg.py")
def test_herstelroute_weigert_gekozen_nieuwere_kopie(client, ctx) -> None:
    folder = ctx.settings.backup_dir
    folder.mkdir()
    copy = folder / "mediaguard-proef.db"
    ctx.db.backup_to(copy)
    with closing(sqlite3.connect(copy)) as conn, conn:
        conn.execute("INSERT INTO schema_migrations VALUES ('999_toekomst', 'proef')")
    ctx.db.execute("UPDATE sessions SET last_seen_at='2000-01-01T00:00:00+00:00'")
    voor = ub.meet_db(ctx.db.path, intern=True)
    bestanden = {p.name for p in folder.iterdir()}
    response = client.post(f"/api/v1/backups/{copy.name}/restore", json={"confirm": copy.name})
    assert response.status_code == 409
    assert response.json()["code"] == "schema_nieuwer"
    assert ub.meet_db(ctx.db.path, intern=True) == voor
    assert {p.name for p in folder.iterdir()} == bestanden


@pytest.mark.sqlite_motor("SQLite backup_to/preupdate bij nieuw schema; PG in test_db_pg.py")
def test_noodtoegang_en_backups_weigeren(nieuw_schema: Path, capsys) -> None:
    from mediaguard import noodtoegang, schema
    from mediaguard.maintenance import api, preupdate

    voor = ub.meet_db(nieuw_schema)
    assert noodtoegang.main(["--db", str(nieuw_schema), "uitloggen"]) != 0
    assert MELDING in capsys.readouterr().err
    ctx = create_app(Settings(data_dir=nieuw_schema.parent)).state.ctx
    with pytest.raises(schema.SchemaTooNew):
        api.create_backup(ctx)
    assert api.run_cycle(ctx) == {}
    with pytest.raises(schema.SchemaTooNew):
        Database(nieuw_schema).backup_to(nieuw_schema.parent / "backups" / "kopie.db")
    with pytest.raises(schema.SchemaTooNew):
        preupdate.make_set(nieuw_schema.parent / "backups", nieuw_schema, encode_dir=None)
    assert not (nieuw_schema.parent / "backups").exists()
    assert ub.meet_db(nieuw_schema) == voor


def test_haakt_nieuwe_download_af_zonder_forklog(nieuw_schema: Path) -> None:
    from mediaguard.hookguard import REJECT, Guard

    voor = ub.meet_db(nieuw_schema)
    guard = Guard("localhost", 1, timeout=0.1, flag=None, db=nieuw_schema)
    code, body = guard.fallback("/api/v1/hooks/pre-grab")
    assert code == 200
    assert json.loads(body) == REJECT
    assert ub.meet_db(nieuw_schema) == voor


def test_bewaker_weigert_voorbereiding_en_snapshot(nieuw_schema: Path, monkeypatch) -> None:
    from mediaguard import aio, schema

    core = nieuw_schema.parent / "core"
    core.mkdir()
    db = core / nieuw_schema.name
    nieuw_schema.rename(db)
    voor = ub.meet_db(db)
    env: dict[str, str] = {}
    monkeypatch.setattr(aio, "prepare", lambda _env: pytest.fail("mapvoorbereiding aangeroepen"))
    assert aio.prepare_start(env, core.parent, None) == [MELDING]
    assert env[schema.AIO_RECOVERY_ENV] == "1"
    assert MELDING in aio.before_services({}, core.parent, None)
    specs = aio.build_specs(env)
    assert {spec.name for spec in specs} == {"postgres", "core", "web", "hookguard"}
    assert not (core / "backups").exists()
    assert ub.meet_db(db) == voor


def test_onbekend_av1_schema_houdt_hele_aio_stil(tmp_path: Path, monkeypatch, capsys) -> None:
    from mediaguard import aio, noodtoegang, schema
    from mediaguard.maintenance import bundle

    env = {"MG_AIO_ENCODER_DIR": str(ub.ROOT / "services" / "encoder")}
    monkeypatch.setenv("MG_AIO_ENCODER_DIR", env["MG_AIO_ENCODER_DIR"])
    core = tmp_path / "core" / "mediaguard.db"
    db = Database(core)
    db.initialize()
    db.close()
    encoder = tmp_path / "encode" / "app.db"
    encoder.parent.mkdir()
    with closing(sqlite3.connect(encoder)) as conn, conn:
        conn.execute("CREATE TABLE schema_versie (versie INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO schema_versie VALUES (999)")
        conn.execute("CREATE TABLE backup_status (id INTEGER PRIMARY KEY)")
    voor = ub.meet(tmp_path, intern=True)
    monkeypatch.setattr(aio, "prepare", lambda _env: pytest.fail("mapvoorbereiding aangeroepen"))

    assert aio.prepare_start(env, tmp_path, None) == [MELDING]
    assert env[schema.AIO_RECOVERY_ENV] == "1"
    assert MELDING in aio.before_services(env.copy(), tmp_path, None)
    assert noodtoegang.main(["--db", str(core), "uitloggen"]) != 0
    assert MELDING in capsys.readouterr().err
    with pytest.raises(schema.SchemaTooNew):
        bundle.restore(tmp_path / "bundel", "fixture", tmp_path / "sleutel", tmp_path)
    assert ub.meet(tmp_path, intern=True) == voor
    assert not list(tmp_path.glob("*/backups"))


def test_bewaker_past_alleen_eerder_klaargezet_herstel_toe(tmp_path: Path, monkeypatch) -> None:
    from mediaguard import aio, schema
    from mediaguard.maintenance import preupdate

    core = tmp_path / "core" / "mediaguard.db"
    db = Database(core)
    db.initialize()
    db.close()
    voor = ub.meet_db(core, intern=True)
    sets = core.parent / "backups" / preupdate.FOLDER
    made = preupdate.make_set(sets, core, encode_dir=None)
    preupdate.stage(core.parent, made, actor="fixture")
    with closing(sqlite3.connect(core)) as conn, conn:
        conn.execute("INSERT INTO schema_migrations VALUES ('999_toekomstig', 'fixture')")
    nieuw = ub.meet_db(core, intern=True)

    monkeypatch.setattr(aio, "prepare", lambda _env: [])
    env: dict[str, str] = {}
    assert any("teruggezet" in regel for regel in aio.prepare_start(env, tmp_path, None))
    assert not env.get(schema.AIO_RECOVERY_ENV)
    assert aio.before_services(env, tmp_path, None) == []
    assert list(sets.iterdir()) == [made]
    assert ub.meet_db(core, intern=True) == voor
    eerdere_db, = (core.parent / "backups" / preupdate.ASIDE_FOLDER).glob("*/core__mediaguard.db")
    assert ub.meet_db(eerdere_db, intern=True) == nieuw
    result = preupdate.take_result(core.parent)
    assert result and result["ok"]


@pytest.mark.parametrize("ingang", ["core", "snapshot"])
def test_start_leest_schema_opnieuw_na_wachten_op_startslot(
    tmp_path: Path, monkeypatch, ingang: str,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from mediaguard import schema
    from mediaguard.db import MIGRATIONS_DIR
    from mediaguard.maintenance import preupdate

    core = tmp_path / "core" / "mediaguard.db"
    db = Database(core)
    db.initialize()
    db.close()
    gelezen = Event()
    echt = schema.applied_versions

    def meet(*args, **kwargs):
        gelezen.set()
        return echt(*args, **kwargs)

    monkeypatch.setattr(schema, "applied_versions", meet)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with schema.startup_lock(core.parent):
            if ingang == "core":
                toekomst = pool.submit(db.initialize)
            else:
                toekomst = pool.submit(preupdate.snapshot_before_start, tmp_path,
                                       core_migrations=MIGRATIONS_DIR,
                                       encoder_migrations=None, app_version="test")
            assert not gelezen.wait(timeout=0.15)
            with closing(sqlite3.connect(core)) as conn, conn:
                conn.execute("INSERT INTO schema_migrations VALUES ('999_toekomstig', 'fixture')")
                conn.execute("DELETE FROM schema_migrations WHERE version='005_api_key_scopes'")
            voor = ub.meet_db(core, intern=True)
        if ingang == "core":
            toekomst.result(timeout=2)
            assert db.read_only
        else:
            with pytest.raises(schema.SchemaTooNew):
                toekomst.result(timeout=2)
    assert ub.meet_db(core, intern=True) == voor
    assert not (core.parent / "backups").exists()


@pytest.mark.parametrize("ingang", ["execute", "execute_insert", "transaction"])
@pytest.mark.parametrize("startslot", [False, True])
def test_wachtende_schrijver_weigert_nieuw_schema(
    tmp_path: Path, monkeypatch, ingang: str, startslot: bool,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import nullcontext
    from threading import Event

    db = Database(tmp_path / "mediaguard.db")
    db.initialize()
    db.close()
    gestart, gelezen = Event(), Event()
    echte_toets = db.check_schema

    def toets():
        result = echte_toets()
        gelezen.set()
        return result

    def schrijf():
        gestart.set()
        sql = "INSERT INTO system_state VALUES ('proef', '1', 'proef')"
        try:
            if ingang == "transaction":
                with db.transaction() as conn:
                    conn.execute(sql)
            else:
                getattr(db, ingang)(sql)
        finally:
            db.close()

    monkeypatch.setattr(db, "check_schema", toets)
    slot = db.startup_lock() if startslot else nullcontext()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with slot, closing(sqlite3.connect(db.path)) as migratie:
            migratie.execute("BEGIN IMMEDIATE")
            migratie.execute("INSERT INTO schema_migrations VALUES ('999_toekomst', 'proef')")
            toekomst = pool.submit(schrijf)
            assert gestart.wait(2)
            gelezen.wait(0.2)  # Basiscode heeft de versie al gelezen vóór de schrijfgrens.
            assert not toekomst.done()
            migratie.commit()
            voor = ub.meet_db(db.path, intern=True) if startslot else None
        with pytest.raises(SchemaTooNew):
            toekomst.result(timeout=5)
    with closing(sqlite3.connect(db.path)) as conn:
        rij = conn.execute("SELECT count(*) FROM system_state WHERE key='proef'").fetchone()
        assert rij == (0,)
    if voor is not None:
        assert ub.meet_db(db.path, intern=True) == voor


def test_bewaker_onderscheidt_ongezond_van_vastgelopen(tmp_path: Path, monkeypatch) -> None:
    import io
    import urllib.error
    import urllib.request

    from mediaguard import aio

    def antwoord(*_args, **_kwargs):
        body = io.BytesIO(b'{"status":"down","reason_code":"schema_nieuwer"}')
        raise urllib.error.HTTPError("http://localhost", 503, "onbeschikbaar", {}, body)

    monkeypatch.setattr(urllib.request, "urlopen", antwoord)
    def herstart(*_args, **_kwargs):
        pytest.fail("de bewaker behandelt schemaherstel als een vastgelopen proces")

    monkeypatch.setattr(aio.Supervisor, "_terminate", staticmethod(herstart))
    spec = aio.Spec("core", [], {}, health="http://localhost", grace=0)
    spec.proc = type("Draait", (), {"poll": lambda _self: None, "pid": 2})()
    vlag = tmp_path / "gezondheid"
    supervisor = aio.Supervisor([spec], None, None, health_path=vlag, schema_recovery=True)
    for _ in range(4):
        assert supervisor.check_health() == []
    assert spec.fails == 0
    assert supervisor.snapshot()["healthy"] is False
    supervisor.write_state()
    assert vlag.read_text() == "fail schema_nieuwer\n"


@pytest.mark.parametrize("startslot", [False, True])
def test_initialisatie_wacht_op_schrijver_van_nieuw_schema(tmp_path, monkeypatch, startslot):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import nullcontext
    from threading import Event

    path = tmp_path / "core" / "mediaguard.db"
    ub.herstel(ub.FIXTURES / "core-1.2.2.sql", path)
    db = Database(path)
    gestart, bij_sqlite = Event(), Event()
    connect = db._connect

    def verbinden():
        conn = connect()
        conn.set_trace_callback(lambda sql: bij_sqlite.set() if sql == "BEGIN IMMEDIATE" else None)
        return conn

    def starten():
        gestart.set()
        try:
            db.initialize()
        finally:
            db.close()

    monkeypatch.setattr(db, "_connect", verbinden)
    with ThreadPoolExecutor(1) as pool:
        slot = db.startup_lock() if startslot else nullcontext()
        with slot, closing(sqlite3.connect(path)) as peer:
            peer.execute("PRAGMA journal_mode=WAL")
            peer.execute("BEGIN IMMEDIATE")
            peer.execute("INSERT INTO schema_migrations VALUES ('999_toekomst', 'proef')")
            taak = pool.submit(starten)
            assert gestart.wait(5)
            if not startslot:
                assert bij_sqlite.wait(5)
            assert not taak.done()
            verwacht = {row[0] for row in peer.execute("SELECT version FROM schema_migrations")}
            peer.commit()
        taak.result(timeout=5)
    with closing(sqlite3.connect(path)) as conn:
        assert {row[0] for row in conn.execute("SELECT version FROM schema_migrations")} == verwacht
    assert db.read_only
    assert not (path.parent / "backups").exists()
    assert not (path.parent / "migratie-mislukt.json").exists()


def test_iedere_kernmigratie_toetst_haar_eigen_transactie(tmp_path, monkeypatch):
    path = tmp_path / "core" / "mediaguard.db"
    ub.herstel(ub.FIXTURES / "core-1.2.2.sql", path)
    db = Database(path)
    apply = db._apply_migration
    voor = None

    def volgende_migratie(conn, file):
        nonlocal voor
        if file.stem == "150_mediaserver_servers":
            with closing(sqlite3.connect(path)) as peer, peer:
                peer.execute("INSERT INTO schema_migrations VALUES ('999_toekomst', 'proef')")
            voor = ub.meet_db(path, intern=True)
        apply(conn, file)

    monkeypatch.setattr(db, "_apply_migration", volgende_migratie)
    db.initialize()
    db.close()
    assert voor and ub.meet_db(path, intern=True) == voor
    assert db.read_only
    assert not (path.parent / "migratie-mislukt.json").exists()

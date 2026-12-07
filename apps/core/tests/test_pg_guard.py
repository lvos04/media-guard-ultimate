"""1.3.8 schrijft nooit op een door 1.4.0 (PostgreSQL) ingehaalde SQLite (MG-140 §10.1)."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mediaguard import aio, schema
from mediaguard.app import create_app
from mediaguard.config import Settings
from mediaguard.db import Database
from mediaguard.maintenance import preupdate

pytestmark = pytest.mark.sqlite_motor("1.3.8 SQLite alleen-lezen bescherming tegen PG-tokens")

DB_ID, EXPORT_ID = "0b3c2a8e-1111-4c4c-9d9d-000000000001", "7e7e7e7e-2222-4b4b-8a8a-000000000002"
EXPORT = {"export_id": EXPORT_ID, "geexporteerd_op": "2026-12-03T10:00:00Z", "door": "1.4.0"}


def token(export: dict | None = EXPORT, **extra) -> bytes:
    return json.dumps({"formaat": 1, "database_id": DB_ID, "omgezet_op": "2026-12-01T10:00:00Z",
                       "omgezet_door": "1.4.0", "sqlite": {}, "export": export, **extra}).encode()


def leg(core: Path, hoofd: bytes | None, kopie: bytes | None) -> None:
    for path, inhoud in zip(schema.pg_status_files(core), (hoofd, kopie), strict=True):
        if inhoud is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(inhoud)


def rij(db: Path, value: str | None = None) -> None:
    value = value if value is not None else json.dumps(
        {"formaat": 1, "database_id": DB_ID, "export_id": EXPORT_ID})
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("INSERT OR REPLACE INTO system_state VALUES ('pg_export', ?, 'fixture')",
                     (value,))


def meet(folder: Path) -> dict[str, tuple[bytes, int]]:
    return {str(p.relative_to(folder)): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in sorted(folder.rglob("*")) if p.is_file()}


@pytest.fixture
def core(tmp_path: Path) -> Path:
    db = Database(tmp_path / "core" / "mediaguard.db")
    db.initialize()
    db.close()
    return tmp_path / "core"


def geblokkeerd(core: Path) -> bool:
    try:
        preupdate.check_pg(core)
    except schema.ConvertedToPg:
        return True
    return False


def test_geen_bestanden_is_normaal(core: Path) -> None:
    assert schema.pg_status(core) == (None, None)
    assert not geblokkeerd(core)


def test_lege_postgresmap_zonder_token_is_normaal(core: Path) -> None:
    (core / "postgres").mkdir()
    (core / "postgres" / "PG_VERSION").write_text("17\n")
    assert schema.pg_status(core) == (None, None)
    assert not geblokkeerd(core)


KAPOT = {
    "alleen hoofdbestand": (token(), None),
    "alleen kopie": (None, token()),
    "kapotte json": (b"{\"formaat\": 1,", token()),
    "formaat 2": (token(formaat=2), token(formaat=2)),
    "formaat als tekst": (token(formaat="1"), token(formaat="1")),
    "formaat als bool": (token(formaat=True), token(formaat=True)),
    "database_id leeg": (token(database_id=""), token(database_id="")),
    "database_id geen tekst": (token(database_id=5), token(database_id=5)),
    "geen object": (b"[1]", b"[1]"),
    "export zonder export_id": (token({"door": "1.4.0"}), token({"door": "1.4.0"})),
    "export_id verschilt": (token(), token({**EXPORT, "export_id": "ander"})),
    "database_id verschilt": (token(), token(database_id="ander")),
    "geen export": (token(None), token(None)),
}


@pytest.mark.parametrize("hoofd,kopie", KAPOT.values(), ids=KAPOT.keys())
def test_twijfel_aan_de_tokenbestanden_is_alleen_lezen(core: Path, hoofd, kopie) -> None:
    rij(core / "mediaguard.db")
    leg(core, hoofd, kopie)
    reden, verwacht = schema.pg_status(core)
    assert reden and verwacht is None
    assert geblokkeerd(core)


@pytest.mark.skipif(os.geteuid() == 0, reason="root leest elk bestand")
def test_onleesbaar_tokenbestand_is_alleen_lezen(core: Path) -> None:
    rij(core / "mediaguard.db")
    leg(core, token(), token())
    schema.pg_status_files(core)[0].chmod(0)
    assert geblokkeerd(core)


def test_passende_export_is_normaal_en_leest_alleen(core: Path) -> None:
    db = core / "mediaguard.db"
    rij(db)
    leg(core, token(), token())
    for tail in ("-wal", "-shm"):  # schone WAL-database na een nette stop
        (core / f"mediaguard.db{tail}").unlink(missing_ok=True)
    voor = (db.read_bytes(), db.stat().st_mtime_ns)
    assert schema.pg_status(core) == (None, (DB_ID, EXPORT_ID))
    assert not geblokkeerd(core)
    preupdate.pg_guard(core.parent)
    assert (db.read_bytes(), db.stat().st_mtime_ns) == voor


@pytest.mark.parametrize("waarde", [
    None,
    json.dumps({"database_id": DB_ID, "export_id": "ander"}),
    json.dumps({"database_id": "ander", "export_id": EXPORT_ID}),
    json.dumps([DB_ID, EXPORT_ID]),
    "geen json",
], ids=["rij ontbreekt", "ander export_id", "ander database_id", "geen object", "kapot"])
def test_rij_die_niet_bij_de_export_hoort_is_alleen_lezen(core: Path, waarde) -> None:
    db = core / "mediaguard.db"
    if waarde is not None:
        rij(db, waarde)
    leg(core, token(), token())
    voor = (db.read_bytes(), db.stat().st_mtime_ns)
    assert geblokkeerd(core)
    assert (db.read_bytes(), db.stat().st_mtime_ns) == voor


@pytest.mark.parametrize("stand", ["ontbreekt", "kapot"])
def test_database_ontbreekt_of_kapot_is_alleen_lezen(tmp_path: Path, stand: str) -> None:
    core = tmp_path / "core"
    leg(core, token(), token())
    if stand == "kapot":
        (core / "mediaguard.db").write_bytes(b"geen sqlite" * 100)
    assert geblokkeerd(core)
    assert (stand == "kapot") == (core / "mediaguard.db").exists()


def test_tokenregel_is_zuiver() -> None:
    goed = json.dumps({"database_id": DB_ID, "export_id": EXPORT_ID})
    assert schema.pg_token_matches(goed, (DB_ID, EXPORT_ID))
    assert not schema.pg_token_matches(goed, (DB_ID, "ander"))
    assert not schema.pg_token_matches(None, (DB_ID, EXPORT_ID))
    assert not schema.pg_token_matches(json.dumps({"database_id": DB_ID}), (DB_ID, EXPORT_ID))


# -- preupdate: vóór elke schrijfactie --------------------------------------------------------

def test_preupdate_raakt_niets_aan_bij_geblokkeerd_token(core: Path) -> None:
    leg(core, token(None), None)
    (core / preupdate.COMMIT_MARKER).write_bytes(b"voor-update-202")
    voor = meet(core)
    with pytest.raises(schema.ConvertedToPg):
        preupdate.inspect_schema(core.parent, encoder_migrations=None)
    with pytest.raises(schema.ConvertedToPg):
        preupdate.snapshot_before_start(core.parent, core_migrations=preupdate.MIGRATIONS_DIR,
                                        encoder_migrations=None, app_version="1.3.8",
                                        migrate_core=True)
    with pytest.raises(schema.ConvertedToPg):
        preupdate.resume_standalone_start(core, preupdate.MIGRATIONS_DIR)
    assert meet(core) == voor


def test_preupdate_cli_geeft_eigen_code(core: Path) -> None:
    args = ["--config", str(core.parent), "--core-migrations", str(preupdate.MIGRATIONS_DIR)]
    assert preupdate.main(["pg-guard", *args]) == 0
    leg(core, token(None), token(None))
    assert preupdate.main(["inspect", *args]) == schema.EXIT_CODE_PG == 80
    assert preupdate.main(["pg-guard", *args]) == 80


def test_alleen_een_tokenbestand_vraagt_inspectie(tmp_path: Path) -> None:
    assert not preupdate.requires_inspection(tmp_path)
    leg(tmp_path / "core", None, token())
    assert preupdate.requires_inspection(tmp_path)


# -- bewaker (aio) ---------------------------------------------------------------------------

def test_bewaker_start_alleen_lezen_zonder_herstel(core: Path, monkeypatch) -> None:
    """1.4.0 (S5): omgezet maar PostgreSQL ontbreekt in het image: probleem, geen klaargezet
    herstel, geen mapvoorbereiding, niets aangeraakt (shortcut tot S8: probleempagina)."""
    made = preupdate.make_set(core / "backups" / preupdate.FOLDER, core / "mediaguard.db",
                              encode_dir=None)
    preupdate.stage(core, made, actor="fixture")
    assert (core / preupdate.STAGE_MARKER).exists()
    leg(core, token(None), token(None))
    voor = meet(core)
    monkeypatch.setattr(aio, "prepare", lambda _env: pytest.fail("mapvoorbereiding aangeroepen"))
    monkeypatch.setattr(aio, "apply_staged_restore",
                        lambda *_a, **_k: pytest.fail("klaargezet herstel uitgevoerd"))
    env: dict[str, str] = {"MG_PG_BIN": str(core / "geen-postgres")}
    out = aio.prepare_start(env, core.parent, None)
    assert len(out) == 1 and "PostgreSQL ontbreekt" in out[0]
    assert env["MG_AIO_SCHEMA_CHECK_FAILED"] == "1"
    assert meet(core) == voor


def test_bewaker_met_passende_export_start_gewoon(core: Path, monkeypatch) -> None:
    """1.4.0 (S5): met tokenbestanden en PostgreSQL opent de bewaker de SQLite niet meer (ook
    niet bij een export); de toestandsmachine (pg_fase) beslist na de start van PostgreSQL."""
    from mediaguard.pg.cluster import Cluster

    rij(core / "mediaguard.db")
    leg(core, token(), token())
    voor = meet(core)
    monkeypatch.setattr(Cluster, "available", lambda _self: True)
    monkeypatch.setattr(aio, "prepare", lambda _env: [])
    monkeypatch.setattr(aio, "_preupdate", lambda *_a, **_k: pytest.fail("SQLite geopend"))
    monkeypatch.setattr(aio, "apply_staged_restore",
                        lambda *_a, **_k: pytest.fail("klaargezet herstel uitgevoerd"))
    env: dict[str, str] = {"MG_AIO_SCHEMA_CHECK_FAILED": "1"}
    assert aio.prepare_start(env, core.parent, None) == []
    assert not env.get(schema.AIO_RECOVERY_ENV) and "MG_AIO_SCHEMA_CHECK_FAILED" not in env
    assert meet(core) == voor


# -- losse core: Database en API -------------------------------------------------------------

def test_losse_core_is_alleen_lezen_met_pg_melding(core: Path) -> None:
    leg(core, token(), token())  # rij ontbreekt
    voor = meet(core)
    db = Database(core / "mediaguard.db")
    db.initialize()
    assert db.read_only and db.read_only_message == schema.PG_MESSAGE
    with pytest.raises(schema.SchemaTooNew):
        db.execute("CREATE TABLE proef (id INTEGER)")
    db.close()
    app = create_app(Settings(data_dir=core, start_background=True))
    with TestClient(app) as client:
        health = client.get("/api/v1/health")
        assert health.status_code == 503
        assert health.json()["reason_code"] == schema.REASON
        assert health.json()["message"] == schema.PG_MESSAGE
        schrijf = client.post("/api/v1/backups", json={})
        assert schrijf.status_code == 409
        assert schrijf.json()["message"] == schema.PG_MESSAGE
    app.state.ctx.db.close()
    # mode=ro op een WAL-database maakt een lege -wal en een -shm (eigenaar: deze gebruiker);
    # het hoofdbestand en de rest blijven byte- en mtime-gelijk
    na = meet(core)
    assert na.pop("mediaguard.db-wal", (b"",))[0] == b""
    na.pop("mediaguard.db-shm", None)
    assert na == voor


def test_herstelwaarde_pg_van_de_bewaker(core: Path, monkeypatch) -> None:
    monkeypatch.setenv(schema.AIO_RECOVERY_ENV, "pg")
    db = Database(core / "mediaguard.db")
    assert db.check_schema() and db.read_only_message == schema.PG_MESSAGE
    monkeypatch.setenv(schema.AIO_RECOVERY_ENV, "1")
    db = Database(core / "mediaguard.db")
    assert db.check_schema() and db.read_only_message == schema.MESSAGE


# -- ronde 2 ---------------------------------------------------------------------------------

def test_zet_klaar_wacht_op_het_token(core: Path) -> None:
    made = preupdate.make_set(core / "backups" / preupdate.FOLDER, core / "mediaguard.db",
                              encode_dir=None)
    leg(core, token(None), token(None))
    voor = meet(core)
    assert preupdate.main(["zet-klaar", "--kernmap", str(core), "--set", made.name]) == 80
    assert meet(core) == voor
    assert not (core / preupdate.STAGE_MARKER).exists()


def test_oude_herstelset_na_geldige_terugweg_wordt_geweigerd(core: Path) -> None:
    """1.4.0 (S5): met een tokenbestand is PostgreSQL de waarheid. Een nieuwe SQLite-set
    maken weigert (alleen-lezen) en een oude set klaarzetten blijft geweigerd."""
    oud = preupdate.make_set(core / "backups" / preupdate.FOLDER, core / "mediaguard.db",
                             encode_dir=None)
    rij(core / "mediaguard.db")
    leg(core, token(), token())
    with pytest.raises(schema.SchemaTooNew):
        preupdate.make_set(core / "backups" / preupdate.FOLDER, core / "mediaguard.db",
                           encode_dir=None)
    with pytest.raises(preupdate.SetError, match="vóór de terugweg"):
        preupdate.stage(core, oud, actor="fixture")
    assert not (core / preupdate.STAGE_MARKER).exists()
    assert not (core / ("mediaguard.db" + preupdate.STAGED_SUFFIX)).exists()


def test_eerder_klaargezette_oude_set_wordt_na_terugweg_niet_ingewisseld(
        core: Path, monkeypatch) -> None:
    """1.4.0 (S5): een vóór de omzetting klaargezette SQLite-set wordt niet uitgevoerd; de set,
    de markering en de SQLite blijven staan (1.3.8 weigert haar later zelf)."""
    from mediaguard.pg.cluster import Cluster

    oud = preupdate.make_set(core / "backups" / preupdate.FOLDER, core / "mediaguard.db",
                             encode_dir=None)
    preupdate.stage(core, oud, actor="fixture")  # nog vóór de omzetting
    rij(core / "mediaguard.db")
    leg(core, token(), token())
    voor = meet(core)
    monkeypatch.setattr(Cluster, "available", lambda _self: True)
    monkeypatch.setattr(aio, "prepare", lambda _env: [])
    monkeypatch.setattr(aio, "apply_staged_restore",
                        lambda *_a, **_k: pytest.fail("klaargezet herstel uitgevoerd"))
    env: dict[str, str] = {}
    assert aio.prepare_start(env, core.parent, None) == []
    assert not env.get(schema.AIO_RECOVERY_ENV)
    assert (core / preupdate.STAGE_MARKER).exists() and oud.exists()
    assert meet(core) == voor


@pytest.mark.parametrize("soort", ["fifo", "symlink", "te groot"])
def test_tokenbestand_wordt_begrensd_gelezen(core: Path, tmp_path: Path, soort: str) -> None:
    rij(core / "mediaguard.db")
    leg(core, None, token())
    hoofd = schema.pg_status_files(core)[0]
    if soort == "fifo":
        os.mkfifo(hoofd)
    elif soort == "symlink":
        (tmp_path / "echt.json").write_bytes(token())
        hoofd.symlink_to(tmp_path / "echt.json")
    else:
        hoofd.write_bytes(token() + b" " * (schema.PG_STATUS_MAX + 1))
    assert schema.pg_status(core)[0]
    assert geblokkeerd(core)


def test_bezette_sqlite_houdt_core_niet_blijvend_alleen_lezen(core: Path) -> None:
    """1.4.0 (S5): de kern leest het token alleen met lstat. Een bezette SQLite blokkeert
    check_schema niet, en met een tokenbestand blijft de SQLite alleen-lezen (ook bij een
    passende export: 1.4.0 schrijft nooit op SQLite)."""
    db_path = core / "mediaguard.db"
    rij(db_path)
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
    leg(core, token(), token())
    db = Database(db_path)
    with closing(sqlite3.connect(db_path, isolation_level=None)) as houder:
        houder.execute("BEGIN EXCLUSIVE")
        assert db.check_schema() and db.read_only_message == schema.PG_MESSAGE
        houder.execute("ROLLBACK")
    assert db.check_schema()
    db.close()


def test_bewaker_herkent_afwijkende_rij(core: Path) -> None:
    leg(core, token(), token())  # geldige bestanden, rij ontbreekt
    assert aio._converted(core)
    rij(core / "mediaguard.db")
    assert not aio._converted(core)


def test_fout_in_de_tokencontrole_faalt_gesloten(core: Path, monkeypatch) -> None:
    leg(core, token(None), token(None))

    def kapot(command, *_a):
        raise OSError("proef")

    monkeypatch.setattr(aio, "_preupdate", kapot)
    with pytest.raises(RuntimeError, match="niet gestart"):
        aio.before_services({}, core.parent, None, migrate_core=True)


def test_websocket_sluit_met_pg_melding(core: Path) -> None:
    from starlette.websockets import WebSocketDisconnect

    leg(core, token(None), token(None))
    app = create_app(Settings(data_dir=core, start_background=False))
    with TestClient(app) as client, pytest.raises(WebSocketDisconnect) as dicht, \
            client.websocket_connect("/api/v1/encoder/ws") as ws:
        ws.receive_text()
    app.state.ctx.db.close()
    assert dicht.value.code == 1013
    assert len(dicht.value.reason.encode()) <= 123
    assert schema.PG_MESSAGE.startswith(dicht.value.reason)

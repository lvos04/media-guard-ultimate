"""PG-facade van de encoder (MG-140 S4, ontwerp §2 en §7).

Bewijst: elke schrijfroute houdt het advisory lock van de encoder; de leesroute is alleen-lezend;
de encoder heeft eigen sleutels, zodat een lange core-transactie of het core-bestandswerkslot de
encodertick niet ophoudt (de oorzaak van het 04:16-incident).
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from mg_helpers import container_settings

from app import db as encdb
from app.db import (
    LOCK_KEY_ENCODE_FILES,
    LOCK_KEY_ENCODE_WRITE,
    PgDatabase,
    SchemaTooNew,
    pg_dialect,
)

_SLOT = ("SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND granted "
         "AND pid=pg_backend_pid() AND objid=(?::bigint & 4294967295)::oid")
_SLOT_ANDER = ("SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND granted "
               "AND objid=(?::bigint & 4294967295)::oid")


@pytest.fixture
def enc(pg_dsn: str, tmp_path: Path) -> Iterator[PgDatabase]:
    settings = container_settings(tmp_path)
    settings.config_root.mkdir(parents=True, exist_ok=True)
    database = PgDatabase(settings, dsn=pg_dsn)
    database.initialize()
    try:
        yield database
    finally:
        database.close()


def _slot_in(conn: encdb.PgConnection, key: int = LOCK_KEY_ENCODE_WRITE) -> int:
    return int(conn.execute(_SLOT, (key,)).fetchone()[0])


def test_connection_houdt_het_schrijfslot_ook_na_commit(enc: PgDatabase) -> None:
    with enc.connection() as conn:
        assert _slot_in(conn) == 1
        conn.execute("INSERT INTO onderhoud_status(sleutel) VALUES ('a')")
        conn.commit()
        # Na commit start de volgende opdracht een nieuwe transactie, weer onder het slot.
        assert _slot_in(conn) == 1
        conn.execute("INSERT INTO onderhoud_status(sleutel) VALUES ('b')")
        conn.commit()
    assert enc.fetch_one("SELECT count(*) AS n FROM onderhoud_status")["n"] == 2


def test_execute_en_execute_insert_houden_het_schrijfslot(enc: PgDatabase) -> None:
    enc.execute(
        "INSERT INTO onderhoud_status(sleutel,resultaat) SELECT 'slot', count(*)::text "
        "FROM pg_locks WHERE locktype='advisory' AND granted AND pid=pg_backend_pid() "
        "AND objid=(?::bigint & 4294967295)::oid", (LOCK_KEY_ENCODE_WRITE,))
    new_id = enc.execute_insert(
        "INSERT INTO logregel(niveau,tekst,tijd) SELECT 'info', count(*)::text, 'nu' "
        "FROM pg_locks WHERE locktype='advisory' AND granted AND pid=pg_backend_pid() "
        "AND objid=(?::bigint & 4294967295)::oid", (LOCK_KEY_ENCODE_WRITE,))
    assert enc.fetch_one("SELECT resultaat FROM onderhoud_status")["resultaat"] == "1"
    assert enc.fetch_one("SELECT tekst FROM logregel WHERE id=?", (new_id,))["tekst"] == "1"


def test_exclusive_connection_houdt_het_schrijfslot(enc: PgDatabase) -> None:
    with enc.exclusive_connection() as conn:
        assert _slot_in(conn) == 1
        conn.execute("VACUUM (ANALYZE) onderhoud_status")


def test_leesroute_is_alleen_lezend(enc: PgDatabase) -> None:
    with pytest.raises(sqlite3.OperationalError), enc.connection(write=False) as conn:
        conn.execute("INSERT INTO onderhoud_status(sleutel) VALUES ('x')")
    assert enc.fetch_one("SELECT count(*) AS n FROM onderhoud_status")["n"] == 0


def test_zonder_commit_gaat_alles_terug_en_eigen_savepoints_werken(enc: PgDatabase) -> None:
    with enc.connection() as conn:
        conn.execute("INSERT INTO onderhoud_status(sleutel) VALUES ('weg')")
    with enc.connection() as conn:
        conn.execute("INSERT INTO onderhoud_status(sleutel) VALUES ('blijft')")
        # Een fout in één opdracht breekt de transactie niet (savepoint per opdracht).
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO onderhoud_status(sleutel) VALUES ('blijft')")
        conn.execute("SAVEPOINT eigen")
        conn.execute("INSERT INTO onderhoud_status(sleutel) VALUES ('terug')")
        conn.execute("ROLLBACK TO eigen")
        conn.execute("RELEASE eigen")
        conn.commit()
    rows = enc.fetch_all("SELECT sleutel FROM onderhoud_status ORDER BY sleutel")
    assert [r["sleutel"] for r in rows] == ["blijft"]


def test_lezen_wijzigen_schrijven_verliest_niets(enc: PgDatabase) -> None:
    enc.execute("INSERT INTO onderhoud_status(sleutel,resultaat) VALUES ('teller','0')")

    def ophogen() -> None:
        for _ in range(20):
            with enc.connection() as conn:
                value = int(conn.execute(
                    "SELECT resultaat FROM onderhoud_status WHERE sleutel='teller'"
                ).fetchone()[0])
                conn.execute("UPDATE onderhoud_status SET resultaat=? WHERE sleutel='teller'",
                             (str(value + 1),))
                conn.commit()

    second = PgDatabase(enc.settings, dsn=enc.dsn)  # tweede proces: alleen het PG-slot
    try:
        threads = [threading.Thread(target=ophogen)]
        threads.append(threading.Thread(target=lambda: _ophogen_via(second)))
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    finally:
        second.close()
    row = enc.fetch_one("SELECT resultaat FROM onderhoud_status WHERE sleutel='teller'")
    assert row["resultaat"] == "40"


def _ophogen_via(database: PgDatabase) -> None:
    for _ in range(20):
        with database.connection() as conn:
            value = int(conn.execute(
                "SELECT resultaat FROM onderhoud_status WHERE sleutel='teller'").fetchone()[0])
            conn.execute("UPDATE onderhoud_status SET resultaat=? WHERE sleutel='teller'",
                         (str(value + 1),))
            conn.commit()


def test_niet_blokkerend_schrijven_geeft_op_als_het_slot_bezet_is(enc: PgDatabase) -> None:
    other = PgDatabase(enc.settings, dsn=enc.dsn)
    try:
        with other.connection() as _held, pytest.raises(BlockingIOError), \
                enc.connection(blocking=False):
            pass
    finally:
        other.close()


def test_bestandswerkslot_eigen_sleutel_en_gedeeld_is_geen_slot(enc: PgDatabase) -> None:
    with enc.startup_lock(shared=True), enc.connection(write=False) as conn:
        assert int(conn.execute(_SLOT_ANDER, (LOCK_KEY_ENCODE_FILES,)).fetchone()[0]) == 0
    with enc.startup_lock(), enc.connection(write=False) as conn:
        assert int(conn.execute(_SLOT_ANDER, (LOCK_KEY_ENCODE_FILES,)).fetchone()[0]) == 1
        with enc.startup_lock():  # herintredend per draad
            pass
    with enc.connection(write=False) as conn:
        assert int(conn.execute(_SLOT_ANDER, (LOCK_KEY_ENCODE_FILES,)).fetchone()[0]) == 0


def test_folder_holder_meldt_alleen_het_bestandswerkslot_van_de_encoder(enc: PgDatabase) -> None:
    """MG-138 op PostgreSQL: planner, bewaking en scanscheduler vragen zonder wachten of het
    bestandswerk-slot bezet is (``folder_busy``)."""
    assert enc.folder_holder() is None
    assert encdb.folder_busy(enc, "Test") is False  # type: ignore[arg-type]
    held, release = threading.Event(), threading.Event()

    def houder() -> None:
        with enc.startup_lock():
            held.set()
            release.wait(30)

    worker = threading.Thread(target=houder)
    worker.start()
    try:
        assert held.wait(30)
        holder = enc.folder_holder()
        assert holder is not None and holder.startswith("bestandswerk-slot: pid ")
        assert encdb.folder_busy(enc, "Test") is True  # type: ignore[arg-type]
    finally:
        release.set()
        worker.join(30)
    assert enc.folder_holder() is None
    assert encdb.folder_busy(enc, "Test") is False  # type: ignore[arg-type]


def test_core_transactie_en_bestandsslot_houden_de_encodertick_niet_op(
    enc: PgDatabase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core houdt een lange schrijftransactie én zijn bestandswerkslot vast; de encoder schrijft
    en leest gewoon door (04:16-incident)."""
    from mediaguard.db import LOCK_KEY_CORE_FILES, LOCK_KEY_CORE_WRITE
    from mediaguard.db import PgDatabase as CorePgDatabase

    from app import planner as planner_module
    from app.planner import Planner

    for lane in ("cpu", "gpu"):  # de tick zet baanblokkades globaal; na de test terug
        monkeypatch.setitem(planner_module.LANE_BLOCK_REASON, lane, None)
    for root in (enc.settings.cache_root, enc.settings.work_root):
        root.mkdir(parents=True, exist_ok=True)
    core = CorePgDatabase(tmp_path / "mediaguard.db", dsn=enc.dsn)
    held, release = threading.Event(), threading.Event()

    def lange_core_transactie() -> None:
        with core.startup_lock(), core.transaction():
            held.set()
            release.wait(30)

    worker = threading.Thread(target=lange_core_transactie)
    try:
        core.initialize()
        worker.start()
        assert held.wait(30)
        with enc.connection(write=False) as conn:
            assert int(conn.execute(_SLOT_ANDER, (LOCK_KEY_CORE_WRITE,)).fetchone()[0]) == 1
            assert int(conn.execute(_SLOT_ANDER, (LOCK_KEY_CORE_FILES,)).fetchone()[0]) == 1
        assert enc.folder_holder() is None  # het slot van de kern houdt de encoder niet op
        started = time.monotonic()
        with enc.startup_lock(blocking=False):
            enc.execute("INSERT INTO onderhoud_status(sleutel) VALUES ('tick')")
        enc.fetch_all("SELECT * FROM job")
        import asyncio

        asyncio.run(Planner(enc, enc.settings).tick())
        assert time.monotonic() - started < 5
        assert enc.fetch_one("SELECT sleutel FROM onderhoud_status")["sleutel"] == "tick"
    finally:
        release.set()
        worker.join(30)
        core.close()


def test_schema_te_nieuw_maakt_alleen_lezend(enc: PgDatabase) -> None:
    with enc.connection() as conn:
        conn.execute("INSERT INTO schema_versie(versie,naam,toegepast_op) "
                     "VALUES (999,'999_toekomst.sql','nu')")
        conn.commit()
    fresh = PgDatabase(enc.settings, dsn=enc.dsn)
    try:
        with pytest.raises(SchemaTooNew):
            fresh.execute("INSERT INTO onderhoud_status(sleutel) VALUES ('x')")
        assert fresh.read_only
    finally:
        fresh.close()


def test_migraties_zijn_idempotent(enc: PgDatabase) -> None:
    before = enc.applied_versions()
    enc.initialize()
    assert enc.applied_versions() == before


def test_json_extract_vertaling(enc: PgDatabase) -> None:
    assert "json_extract" not in pg_dialect("SELECT json_extract(payload,'$.crf') FROM besluit")
    row = enc.fetch_one(
        "SELECT json_extract(p,'$.crf') AS crf, json_extract(p,'$.aan') AS aan, "
        "json_extract(p,'$.ontbreekt') AS niets FROM (SELECT CAST(? AS text) AS p) t",
        ('{"crf": 28, "aan": true}',))
    assert int(row["crf"]) == 28 and int(row["aan"]) == 1 and row["niets"] is None


def test_weekonderhoud_en_uurcyclus_op_pg(enc: PgDatabase) -> None:
    from datetime import UTC, datetime

    from app.onderhoud import run_maintenance, weekly_database_maintenance

    enc.settings.cache_root.mkdir(parents=True, exist_ok=True)
    enc.settings.backup_root.mkdir(parents=True, exist_ok=True)
    enc.execute("UPDATE functie SET ingeschakeld=1 WHERE sleutel='automatische_backups'")
    import psycopg

    with psycopg.connect(enc.dsn, autocommit=True) as admin:  # een core-tabel ernaast
        admin.execute("CREATE SCHEMA IF NOT EXISTS core")
        admin.execute("CREATE TABLE IF NOT EXISTS core.weekproef (x int)")
        admin.execute("INSERT INTO core.weekproef VALUES (1)")
    assert weekly_database_maintenance(enc, datetime.now(UTC))
    assert not weekly_database_maintenance(enc, datetime.now(UTC))  # pas over een week weer
    run_maintenance(enc, enc.settings)
    keys = {r["sleutel"] for r in enc.fetch_all("SELECT sleutel FROM onderhoud_status")}
    # De app.db-back-up bestaat op PG niet (S7a): de uurcyclus slaat hem over en loopt door.
    assert {"sqlite_weekonderhoud", "algemeen"} <= keys and "automatische_backup" not in keys
    label = enc.fetch_one("SELECT resultaat FROM onderhoud_status "
                          "WHERE sleutel='sqlite_weekonderhoud'")["resultaat"]
    assert "PRAGMA" not in label and "VACUUM (ANALYZE)" in label
    # Alleen de encode-tabellen: core-tabellen in dezelfde database blijven ongemoeid.
    rows = enc.fetch_all("SELECT schemaname, last_analyze FROM pg_stat_user_tables "
                         "WHERE schemaname IN ('encode','core')")
    assert any(r["schemaname"] == "encode" and r["last_analyze"] for r in rows)
    assert any(r["schemaname"] == "core" for r in rows)
    assert not any(r["schemaname"] == "core" and r["last_analyze"] for r in rows)


def test_los_image_zonder_kernmigraties_schrijft_en_leest_de_bestanden_een_keer(
    enc: PgDatabase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Los encoder-image: geen mediaguard-pakket en geen repopad. De eigen kopie van
    migrations_pg/encode volstaat en de migratiebestanden worden niet per schrijfactie gelezen."""
    leeg = tmp_path / "geen-kern"
    monkeypatch.setenv("MG_PG_MIGRATIONS", str(leeg))
    monkeypatch.setenv("MG_SCHEMA_CORE_MIGRATIONS", str(leeg))
    fresh = PgDatabase(enc.settings, dsn=enc.dsn)
    gelezen: list[int] = []
    origineel = fresh.pg_migration_files

    def tellen() -> list[tuple[int, Path]]:
        gelezen.append(1)
        return origineel()

    monkeypatch.setattr(fresh, "pg_migration_files", tellen)
    try:
        for nummer in range(3):
            fresh.execute("INSERT INTO onderhoud_status(sleutel) VALUES (?)", (f"los{nummer}",))
        assert not fresh.read_only
        assert len(gelezen) == 1
    finally:
        fresh.close()


def test_eigen_kopie_van_de_encodemigratie_is_gelijk_aan_die_van_de_kern() -> None:
    eigen = Path(encdb.__file__).with_name("migrations_pg") / "encode"
    kern = Path(encdb.__file__).resolve().parents[3] / "apps/core/mediaguard/migrations_pg/encode"
    if not kern.is_dir():
        pytest.skip("kernmigraties niet aanwezig (los encoder-image)")
    assert sorted(p.name for p in eigen.glob("*.sql")) == sorted(p.name for p in kern.glob("*.sql"))
    for path in kern.glob("*.sql"):
        assert (eigen / path.name).read_bytes() == path.read_bytes(), path.name


def test_mislukte_migratie_rolt_alle_openstaande_terug(
    enc: PgDatabase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MG-140 S7b: alle openstaande PG-migraties in één transactie. Faalt er één, dan blijft
    het oude schema staan (ook de migratie die wel lukte), zodat de vorige versie erop start."""
    echte = enc.pg_migration_files()
    goed, kapot = tmp_path / "900_s7b_proef.sql", tmp_path / "901_s7b_kapot.sql"
    goed.write_text("CREATE TABLE s7b_proef (x int);\n", encoding="utf-8")
    kapot.write_text("SELECT * FROM bestaat_niet;\n", encoding="utf-8")
    monkeypatch.setattr(enc, "pg_migration_files", lambda: [*echte, (900, goed), (901, kapot)])
    voor = enc.applied_versions()
    with pytest.raises(encdb.MigrationError, match="bestaat_niet"):
        enc.apply_migrations()
    assert enc.applied_versions() == voor
    assert enc.fetch_one("SELECT to_regclass('encode.s7b_proef') AS t")["t"] is None
    monkeypatch.setattr(enc, "pg_migration_files", lambda: [*echte, (900, goed)])
    enc.apply_migrations()
    assert enc.applied_versions() == voor | {900}

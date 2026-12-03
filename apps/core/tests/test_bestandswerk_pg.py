"""MG-140 S3b (ontwerp §2.8): het bestandswerk-slot tussen core en recovery op PostgreSQL.

Twee app-contexten op dezelfde database staan voor twee processen: elk heeft eigen
Python-sloten, dus alleen het sessie-advisory-lock van PostgreSQL scheidt ze. Zonder
PostgreSQL draaien dezelfde proeven op SQLite (het mapslot), behalve met MG_PG_VERPLICHT=1.
"""

from __future__ import annotations

import io
import os
import threading
import time
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mediaguard import db as dbmod
from mediaguard.db import dumps, utcnow

HOUD_S = 1.0


@pytest.fixture
def tweede_proces(ctx):  # type: ignore[no-untyped-def]
    """Een tweede core- of recoveryproces op dezelfde database."""
    import asyncio

    from mediaguard import storage_forecast
    from mediaguard.app import create_app

    other = create_app(ctx.settings).state.ctx
    yield other
    asyncio.run(storage_forecast.shutdown(other))
    other.db.close()


def _houd_bestandswerk(other, log: list[tuple[str, float]], binnen, *,  # type: ignore[no-untyped-def]
                       klaar: threading.Event) -> threading.Thread:
    def werk() -> None:
        with other.db.startup_lock():
            log.append(("begin", time.monotonic()))
            klaar.set()
            binnen()
            time.sleep(HOUD_S)
            log.append(("eind", time.monotonic()))

    thread = threading.Thread(target=werk)
    thread.start()
    assert klaar.wait(10)
    return thread


def test_wissen_van_weesbestand_nooit_tegelijk_met_terugzetten(  # type: ignore[no-untyped-def]
        ctx, tweede_proces, tmp_path, monkeypatch):
    """Recovery wist een weesbestand (orphans.py) terwijl core hetzelfde pad terugzet."""
    from mediaguard.recovery import orphans

    root = tmp_path / "lib"
    ctx.settings.library_roots[:] = [str(root)]
    lib = root / "b.mkv"
    weesbestand = root / ".mediaguard-quarantine" / "txn-2" / "b.mkv"
    weesbestand.parent.mkdir(parents=True)
    lib.write_bytes(b"nieuw-av1")
    weesbestand.write_bytes(b"oud-origineel")
    now = utcnow()
    insert = ("INSERT INTO replacement_transactions(kind,library_path,final_path,staged_path,"
              "source_snapshot_json,state,refresh_json,created_at,updated_at,finished_at) "
              "VALUES ('replace',?,?,'/s','{}',?,?,?,?,?)")
    oud = ctx.db.execute_insert(insert, (str(lib), str(lib), "aborted", dumps({}), now, now, now))
    ctx.db.execute_insert(
        "INSERT INTO quarantine_items(transaction_id,original_path,quarantine_path,method,"
        "status,size,created_at) VALUES (?,?,?,'link','discarded',4,?)",
        (oud, str(lib), str(weesbestand), now))
    lang_geleden = (datetime.now(UTC) - timedelta(days=30)).isoformat(timespec="seconds")
    ctx.db.execute_insert(insert, (str(lib), str(lib), "committed", dumps({}), lang_geleden,
                                   lang_geleden, lang_geleden))
    verleden = time.time() - 7200
    os.utime(weesbestand, (verleden, verleden))

    log: list[tuple[str, float]] = []
    echt = os.unlink

    def unlink(path, *args, **kwargs):  # type: ignore[no-untyped-def]
        if Path(path) == weesbestand:
            log.append(("wis", time.monotonic()))
        return echt(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink)
    # De poolpauze (S3c, storage_forecast) staat los van dit slot: hier altijd vrij.
    monkeypatch.setattr("mediaguard.storage_forecast.pool_cleanup_pause_reason",
                        lambda c, **_: None)
    teruggezet = tmp_path / "teruggezet.mkv"

    def terugzetten() -> None:  # core leest hetzelfde pad terug (zoals een restore)
        teruggezet.write_bytes(weesbestand.read_bytes())

    thread = _houd_bestandswerk(tweede_proces, log, terugzetten, klaar=threading.Event())
    result = orphans.sweep(ctx)
    thread.join()
    assert teruggezet.read_bytes() == b"oud-origineel"
    assert result["removed"] == 1 and not weesbestand.exists()
    assert [stap for stap, _ in log] == ["begin", "eind", "wis"]


def test_downloadindex_nooit_tegelijk_in_twee_processen(  # type: ignore[no-untyped-def]
        ctx, tweede_proces, monkeypatch):
    """connector/download_ids.py: lezen en schrijven van de aliassen is één stap per keer."""
    from mediaguard.connector import download_ids as mod

    binnen = 0
    hoogste = 0
    teller = threading.Lock()
    echt = mod._read_index

    def read_index(path, generation):  # type: ignore[no-untyped-def]
        nonlocal binnen, hoogste
        with teller:
            binnen += 1
            hoogste = max(hoogste, binnen)
        try:
            time.sleep(0.5)
            return echt(path, generation)
        finally:
            with teller:
                binnen -= 1

    monkeypatch.setattr(mod, "_read_index", read_index)
    fouten: list[BaseException] = []

    def meet(c) -> None:  # type: ignore[no-untyped-def]
        try:
            assert mod.download_ids(c, [], datetime.now(UTC)) == []
        except BaseException as exc:  # noqa: BLE001 - doorgeven aan de test
            fouten.append(exc)

    threads = [threading.Thread(target=meet, args=(c,)) for c in (ctx, tweede_proces) * 2]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not fouten
    assert hoogste == 1


def test_noodtoegang_wacht_op_het_bestandswerk_van_core(  # type: ignore[no-untyped-def]
        ctx, tweede_proces, client, monkeypatch):
    """noodtoegang.py: op PostgreSQL via de verbinding van core (MG_PG_DSN), en pas na het
    bestandswerk van een draaiende core."""
    from mediaguard import noodtoegang

    if isinstance(ctx.db, dbmod.PgDatabase):
        monkeypatch.setenv("MG_PG_DSN", ctx.db.dsn)
    assert ctx.db.fetch_one("SELECT COUNT(*) AS n FROM sessions")["n"] >= 1
    log: list[tuple[str, float]] = []
    thread = _houd_bestandswerk(tweede_proces, log, lambda: None, klaar=threading.Event())
    out = io.StringIO()
    with redirect_stdout(out):
        code = noodtoegang.main(["--db", str(ctx.settings.db_path), "uitloggen"])
    log.append(("noodtoegang", time.monotonic()))
    thread.join()
    assert code == 0 and "sessie(s) beëindigd" in out.getvalue()
    assert [stap for stap, _ in log] == ["begin", "eind", "noodtoegang"]
    assert ctx.db.fetch_one("SELECT COUNT(*) AS n FROM sessions")["n"] == 0
    assert ctx.db.fetch_one("SELECT 1 FROM audit_events WHERE actor='cli:noodtoegang'")
    assert client.get("/api/v1/auth/me").status_code == 401


def test_durable_transaction_wacht_op_fsync_en_houdt_beide_sloten(ctx):  # type: ignore[no-untyped-def]
    if not isinstance(ctx.db, dbmod.PgDatabase):
        pytest.skip("alleen PostgreSQL: SQLite heeft eigen proeven voor de duurzame boeking")
    held = ("SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND granted "
            "AND objid=?")
    with ctx.db.durable_transaction() as conn:
        assert conn.execute("SELECT current_setting('synchronous_commit')").fetchone()[0] == "on"
        assert conn.execute(held, (dbmod.LOCK_KEY_CORE_WRITE,)).fetchone()[0] == 1
        assert conn.execute(held, (dbmod.LOCK_KEY_CORE_FILES,)).fetchone()[0] == 1
        conn.execute("INSERT INTO system_state(key,value_json,updated_at) VALUES (?,?,?)",
                     ("s3b:duurzaam", "1", utcnow()))
        with pytest.raises(RuntimeError), ctx.db.durable_transaction():
            pass  # een bestandsbewerking binnen een open boeking: nooit
    assert ctx.db.fetch_one("SELECT value_json FROM system_state WHERE key='s3b:duurzaam'")
    with pytest.raises(ZeroDivisionError), ctx.db.durable_transaction() as conn:
        conn.execute("UPDATE system_state SET value_json='2' WHERE key='s3b:duurzaam'")
        1 / 0  # noqa: B018 - fout midden in de boeking
    assert ctx.db.fetch_one("SELECT value_json FROM system_state "
                            "WHERE key='s3b:duurzaam'")["value_json"] == "1"

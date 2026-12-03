"""MG-140 S3a (ontwerp §2.9): de rondes van mediaserver, bibliotheek, ontbrekend en
anime-routering houden de event loop vrij, ook als een ander proces het schrijfslot vasthoudt.

Draait op PostgreSQL via ``domein_op_postgres`` (conftest, ``pg_domeinen.txt``); zonder
PostgreSQL 18 op SQLite. De kern commit met ``synchronous_commit=on`` (besluit 2026-12-03).
"""

from __future__ import annotations

import asyncio
import contextlib
import statistics
import threading
import time

from mediaguard import taskwatch
from mediaguard.db import PgDatabase
from mediaguard.library import api as library_api
from mediaguard.mediaserver import api as mediaserver_api
from mediaguard.routing import api as routing_api
from mediaguard.wanted import api as wanted_api

HOLD_S = 3.0
MAX_LAG_S = 0.100


def _tweede_proces(ctx):  # type: ignore[no-untyped-def]
    """Een tweede facade op dezelfde database: eigen Python-sloten, zoals een ander proces."""
    if isinstance(ctx.db, PgDatabase):
        return PgDatabase(ctx.db.path, dsn=ctx.db.dsn)
    return type(ctx.db)(ctx.db.path)


async def _meet_lag(stop: asyncio.Event, lags: list[float]) -> None:
    while not stop.is_set():
        start = time.monotonic()
        await asyncio.sleep(0.005)
        lags.append(time.monotonic() - start - 0.005)


async def test_rondes_houden_de_loop_vrij_terwijl_een_ander_het_slot_houdt(ctx) -> None:  # type: ignore[no-untyped-def]
    ander = _tweede_proces(ctx)
    vast, los = threading.Event(), threading.Event()

    def houd_slot() -> None:
        with ander.transaction() as conn:
            conn.execute("UPDATE system_state SET updated_at=updated_at WHERE key='x'")
            vast.set()
            los.wait(30)

    houder = threading.Thread(target=houd_slot)
    houder.start()
    try:
        assert vast.wait(10)
        stop, lags = asyncio.Event(), []
        meter = asyncio.create_task(_meet_lag(stop, lags))
        rondes = asyncio.gather(
            taskwatch.off_loop(mediaserver_api._round, ctx, 1),
            taskwatch.off_loop(library_api._round, ctx),
            taskwatch.off_loop(wanted_api._round, ctx),
            taskwatch.off_loop(routing_api._round, ctx),
        )
        await asyncio.sleep(HOLD_S)
        los.set()
        uitkomst = await asyncio.wait_for(rondes, 60)
        stop.set()
        await meter
    finally:
        los.set()
        houder.join(30)
        ander.close()
    assert len(lags) > 100
    print(f"\nloop-lag met vastgehouden slot ({type(ctx.db).__name__}): "
          f"max {max(lags) * 1000:.1f} ms, mediaan {statistics.median(lags) * 1000:.2f} ms, "
          f"{len(lags)} metingen")
    assert max(lags) < MAX_LAG_S
    # De synchrone planrondes wachtten op het slot en lukten daarna.
    assert uitkomst[1] is True and uitkomst[2] is True
    assert ctx.state_get(taskwatch.PREFIX + "library_scheduler")["last_ok_at"]


async def test_off_loop_annuleren_stopt_ook_de_ronde() -> None:
    gestart, gestopt = threading.Event(), threading.Event()

    async def ronde() -> None:
        gestart.set()
        try:
            await asyncio.sleep(30)
        finally:
            gestopt.set()

    taak = asyncio.create_task(taskwatch.off_loop(ronde))
    assert await asyncio.to_thread(gestart.wait, 5)
    taak.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await taak
    assert await asyncio.to_thread(gestopt.wait, 5)

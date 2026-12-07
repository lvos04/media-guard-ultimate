"""MG-138: houdt de kern /config/core exclusief vast (nachtronde of back-up), dan wachten de
planner, de integratiebewaking en de scanscheduler netjes: één logregel met de houder, geen
traceback per ronde, en de event loop blijft vrij (de engine meldt zich niet als onbereikbaar)."""

from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import time

import pytest
from test_planner import _planner_case

from app import db as db_module
from app.integraties import IntegrationMonitor
from app.planner import LANE_BLOCK_REASON, Planner
from app.scanscheduler import LibraryScanScheduler


async def _loop_vrij(seconden: float) -> float:
    grootste, vorige, eind = 0.0, time.monotonic(), time.monotonic() + seconden
    while time.monotonic() < eind:
        await asyncio.sleep(0.05)
        nu = time.monotonic()
        grootste, vorige = max(grootste, nu - vorige), nu
    return grootste


@pytest.mark.alleen_sqlite  # flock op map (SQLite-pad); PG: test_db_pg.py + onderstaande PG-test
@pytest.mark.asyncio
async def test_planner_en_bewaking_wachten_netjes_op_een_bezet_mapslot(tmp_path, caplog,
                                                                       monkeypatch):
    for baan in list(LANE_BLOCK_REASON):  # de wachtreden van deze planner niet laten lekken
        monkeypatch.setitem(LANE_BLOCK_REASON, baan, LANE_BLOCK_REASON[baan])
    getattr(db_module, "_waiting_for_folder", set()).clear()  # zonder herstel: bestaat niet
    caplog.set_level(logging.INFO)
    database, configured, _jobs = _planner_case(tmp_path)
    planner = Planner(database, configured, storage_validator=lambda: None,
                      machine_guard=lambda _lane: (False, "test: geen claims"))
    planner._wake = asyncio.Event()
    monitor = IntegrationMonitor(database, configured)
    scans = LibraryScanScheduler(database)
    rondes = 0
    echte_tick = planner.tick

    async def tel() -> None:
        nonlocal rondes
        rondes += 1
        await echte_tick()

    planner.tick = tel  # type: ignore[method-assign]
    houder = os.open(database.path.parent, os.O_RDONLY | os.O_DIRECTORY)
    fcntl.flock(houder, fcntl.LOCK_EX)
    try:
        taken = [asyncio.ensure_future(planner._loop_until_stopped(0.05)),
                 asyncio.ensure_future(monitor.run_forever()),
                 asyncio.ensure_future(scans.run_forever(interval=0.05))]
        grootste = await _loop_vrij(2.0)
        assert grootste < 1.0, grootste
        assert rondes == 0  # de planner stelt zijn ronde uit
    finally:
        os.close(houder)
    await asyncio.sleep(0.3)  # slot vrij: de volgende ronde loopt weer
    planner.stopping = monitor.stopping = scans.stopping = True
    planner._wake.set()
    await asyncio.wait_for(taken[0], 30)
    taken[1].cancel()
    await asyncio.wait_for(taken[2], 5)
    assert rondes >= 1
    assert not [r for r in caplog.records if r.exc_info], "geen traceback per ronde"
    uitgesteld = [r.getMessage() for r in caplog.records if "uitgesteld" in r.getMessage()]
    assert len(uitgesteld) == 3, uitgesteld  # één regel per onderdeel per wachtperiode
    assert all(f"houder: {database.path.parent}: pid {os.getpid()} (exclusief" in m
               for m in uitgesteld)
    assert any("Planner-tick: mapslot weer vrij" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_planner_wacht_oplopend_op_een_bezet_pg_schrijfslot(tmp_path, caplog):
    """MG-140 S5: Busy (PostgreSQL-schrijfslot bezet) in de tick: oplopend wachten en één
    logregel per minuut, geen traceback en geen tick per interval."""
    caplog.set_level(logging.INFO)
    database, configured, _jobs = _planner_case(tmp_path)
    planner = Planner(database, configured, storage_validator=lambda: None,
                      machine_guard=lambda _lane: (False, "test: geen claims"))
    planner._wake = asyncio.Event()
    rondes = 0

    async def bezet() -> None:
        nonlocal rondes
        rondes += 1
        raise db_module.Busy("schrijfslot niet binnen 5 s")

    planner.tick = bezet  # type: ignore[method-assign]
    taak = asyncio.ensure_future(planner._loop_until_stopped(0.05))
    await asyncio.sleep(1.0)
    planner.stopping = True
    planner._wake.set()
    await asyncio.wait_for(taak, 30)
    # 0,05 s vast zou ~20 rondes geven; oplopend (0,1 + 0,2 + 0,4 + 0,8 …) hooguit 5
    assert 2 <= rondes <= 5, rondes
    meldingen = [r for r in caplog.records if "databaseslot" in r.getMessage()]
    assert len(meldingen) == 1 and not [r for r in caplog.records if r.exc_info]

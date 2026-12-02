"""1.3.6, verslag 2026-12-02: core en recovery hingen zonder einde op het startslot.

Stackdumps: ``mediaserver/service.py tick -> collect_handoffs -> db._write_transaction ->
schema.startup_lock`` (core, op de event loop) en ``recovery -> state_set -> db.execute ->
_write_transaction -> startup_lock``. Elke gewone schrijfactie nam het mapslot gedeeld; zolang
een ander proces het exclusief hield (nachtwerk van de AV1-engine, beide banen actief), wachtte
elke schrijver zonder time-out en zonder melding. De supervisor killde de core en na de herstart
liep hij er opnieuw in (herstartlus).
"""

from __future__ import annotations

import fcntl
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from mediaguard import aio, schema
from mediaguard.db import Database
from mediaguard.mediaserver import service as S

HOUDER = """
import sys, time
from pathlib import Path
from mediaguard import schema
with schema.startup_locks(Path(sys.argv[1]), Path(sys.argv[2])):
    print("vast", flush=True)
    time.sleep(120)
"""


def _houder(core: Path, encode: Path) -> subprocess.Popen[str]:
    """Een ander proces (zoals de encoder 's nachts) houdt het slot exclusief vast."""
    proc = subprocess.Popen([sys.executable, "-c", HOUDER, str(core), str(encode)],
                            stdout=subprocess.PIPE, text=True,
                            env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
    assert proc.stdout is not None and proc.stdout.readline() == "vast\n"
    return proc


def _klaar_binnen(seconden: float, werk) -> bool:  # type: ignore[no-untyped-def]
    fouten: list[BaseException] = []

    def loop() -> None:
        try:
            werk()
        except BaseException as exc:  # noqa: BLE001 - doorgeven aan de test
            fouten.append(exc)

    draad = threading.Thread(target=loop, daemon=True)
    draad.start()
    draad.join(seconden)
    if fouten:
        raise fouten[0]
    return not draad.is_alive()


def _mappen(ctx) -> tuple[Path, Path]:  # type: ignore[no-untyped-def]
    core = ctx.db.path.parent
    encode = schema.encoder_dir(core)
    encode.mkdir(parents=True, exist_ok=True)
    return core, encode


def test_schrijvers_van_kern_en_recovery_wachten_niet_op_een_slothouder(ctx) -> None:
    """Reproductie van de hang: vóór 1.3.6 bleven beide aanroepen hangen (geen time-out)."""
    core, encode = _mappen(ctx)
    S.collect_handoffs(ctx, [])  # eerste ronde zet de cursor
    houder = _houder(core, encode)
    try:
        assert _klaar_binnen(5, lambda: S.collect_handoffs(ctx, []))  # core: tick
        assert _klaar_binnen(5, lambda: ctx.state_set("proef.recovery", {"x": 1}))  # recovery
        assert ctx.state_get("proef.recovery") == {"x": 1}
    finally:
        houder.kill()
        houder.wait()


def test_startslot_komt_vrij_na_een_harde_stop(tmp_path: Path) -> None:
    core, encode = tmp_path / "core", tmp_path / "encode"
    core.mkdir()
    encode.mkdir()
    houder = _houder(core, encode)
    fd = os.open(core, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(BlockingIOError):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        houder.send_signal(signal.SIGKILL)
        houder.wait()
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # direct vrij, zonder opruimwerk
    finally:
        os.close(fd)


def test_time_out_meldt_de_houder_met_pid_en_sinds(tmp_path: Path, caplog) -> None:
    core, encode = tmp_path / "core", tmp_path / "encode"
    core.mkdir()
    encode.mkdir()
    houder = _houder(core, encode)
    try:
        caplog.set_level(logging.WARNING, logger="mediaguard.schema")
        start = time.monotonic()
        with pytest.raises(TimeoutError) as fout, schema.startup_lock(core, timeout=0.5):
            pass
        assert time.monotonic() - start < 5
        assert f"pid {houder.pid} (exclusief, sinds 20" in str(fout.value)
        assert f"pid {houder.pid}" in caplog.text and "niet verkregen" in caplog.text
    finally:
        houder.kill()
        houder.wait()


def test_mapslot_binnen_een_schrijftransactie_keert_de_volgorde_niet_om(tmp_path: Path) -> None:
    """Zonder mapslot in _write_transaction mag een genest startslot (bv. poolmeting) niet
    alsnog op het mapslot wachten terwijl deze draad het SQLite-schrijfslot houdt."""
    db = Database(tmp_path / "core" / "mediaguard.db")
    db.initialize()
    encode = schema.encoder_dir(db.path.parent)
    encode.mkdir(parents=True, exist_ok=True)
    houder = _houder(db.path.parent, encode)
    try:
        def genest() -> None:
            with db.transaction(), db.startup_lock():
                db.execute("INSERT INTO system_state VALUES ('genest', '1', 'nu')")

        assert _klaar_binnen(5, genest)
    finally:
        houder.kill()
        houder.wait()
        db.close()


def test_supervisor_ruimt_een_achtergebleven_slothouder_op_bij_de_start(tmp_path: Path) -> None:
    core, encode = tmp_path / "core", tmp_path / "encode"
    core.mkdir()
    encode.mkdir()
    houder = _houder(core, encode)
    oud = Path(schema.tempfile.gettempdir()) / f"{schema._NOTE_PREFIX}0-1.json"
    oud.write_text('{"pid": 999999999, "since": "gisteren"}')
    regels: list[str] = []
    sup = aio.Supervisor([], None, None, config_dir=tmp_path, shutdown=threading.Event())
    sup.log = regels.append  # type: ignore[method-assign]
    sup.shutdown.set()
    sup.run()
    assert houder.wait(5) == -signal.SIGKILL
    assert any(f"pid {houder.pid}" in r and "achtergebleven" in r for r in regels), regels
    assert not oud.exists()
    with schema.startup_lock(core, blocking=False):
        pass


def test_waakhond_maakt_stackdump_tijdens_het_opstarten_en_grijpt_daarna_in(monkeypatch):
    core = aio.Spec("core", [sys.executable, "-c", "import time; time.sleep(60)"],
                    {"PATH": os.environ["PATH"]}, health="http://127.0.0.1:9/api/v1/health",
                    grace=0, startup_limit=600, stack_dump=True)
    sup = aio.Supervisor([core], None, None, max_fails=2)
    dumps: list[str] = []
    regels: list[str] = []
    monkeypatch.setattr(sup, "probe", lambda url, timeout=5.0: False)
    monkeypatch.setattr(sup, "_dump_stack", lambda spec: dumps.append(spec.name))
    sup.start(core)
    sup.log = regels.append  # type: ignore[method-assign]
    try:
        start = core.started_at
        for ronde in range(11):  # 'bezig met opstarten': de 1e en de 11e ronde een stackdump
            assert sup.check_health(now=start + 30 + ronde) == []
        assert dumps == ["core", "core"] and core.fails == 0
        assert sup.check_health(now=start + 601) == [] and core.fails == 1
        assert any("grijpt in" in r for r in regels), regels
        assert sup.check_health(now=start + 631) == ["core"]
    finally:
        sup.stop(budget=2)


def test_op_de_event_loop_wacht_het_startslot_niet_lang(tmp_path: Path, monkeypatch) -> None:
    """Duurtest 1.3.6: de poolmeting van de bewaking nam het startslot op de event loop terwijl
    het nachtonderhoud het vasthield; core gaf dan minutenlang geen health. Op de loop mislukt
    die ronde nu op tijd; buiten de loop (draad, migratie) blijft het gewone wachten."""
    import asyncio

    from mediaguard import db as dbmod

    monkeypatch.setattr(dbmod, "LOOP_LOCK_WAIT_S", 0.3)
    db = Database(tmp_path / "core" / "mediaguard.db")
    db.initialize()
    encode = schema.encoder_dir(db.path.parent)
    encode.mkdir(parents=True, exist_ok=True)
    houder = _houder(db.path.parent, encode)

    async def ronde() -> float:
        start = time.monotonic()
        with pytest.raises(TimeoutError), db.startup_lock():
            pass
        return time.monotonic() - start

    try:
        assert asyncio.run(ronde()) < 3
        with pytest.raises(TimeoutError), db.startup_lock(timeout=0.3):  # buiten de loop: expliciet
            pass
        assert not _klaar_binnen(1, lambda: db.startup_lock().__enter__())  # buiten de loop: wacht
    finally:
        houder.kill()
        houder.wait()
        db.close()

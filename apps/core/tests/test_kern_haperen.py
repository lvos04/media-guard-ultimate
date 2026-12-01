"""1.3.4: de kern blijft antwoorden terwijl de encoder schrijft en het opstartwerk loopt.

Verslag 2026-12-01 (1.3.3): de core reageerde minutenlang niet, de supervisor killde hem en een
Radarr-webhook kreeg 503. Oorzaak: elke schrijfactie van de kern wachtte op het exclusieve mapslot
dat elke encoderschrijfactie vasthield, en elke query opende de kern- en encoderdatabase opnieuw
voor de schemacontrole; die wachttijd viel op de event loop.
"""

from __future__ import annotations

import asyncio
import fcntl
import os
import socket
import sqlite3
import sys
import threading
import time
import traceback
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient

from mediaguard.app import create_app
from mediaguard.config import load_settings
from mediaguard.db import Database


def _maak_encoderdatabase(encode: Path) -> None:
    encode.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(encode / "app.db") as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE IF NOT EXISTS schema_versie (versie INTEGER PRIMARY KEY)")


@contextmanager
def _mapslot(*mappen: Path, mode: int) -> Iterator[None]:
    """Een tweede houder (zoals de encoder): eigen fd's, dus echt een ander slot."""
    fds = [os.open(m, os.O_RDONLY | os.O_DIRECTORY) for m in mappen]
    try:
        for fd in fds:
            fcntl.flock(fd, mode)
        yield
    finally:
        for fd in fds:
            os.close(fd)


def _database(tmp_path: Path) -> tuple[Database, Path, Path]:
    core, encode = tmp_path / "core", tmp_path / "encode"
    _maak_encoderdatabase(encode)
    db = Database(core / "mediaguard.db")
    db.initialize()
    return db, core, encode


def test_gewone_schrijfactie_wacht_niet_op_een_gewone_encoderschrijver(tmp_path: Path) -> None:
    db, core, encode = _database(tmp_path)
    sql = ("INSERT OR REPLACE INTO system_state(key,value_json,updated_at) "
           "VALUES ('proef','1','nu')")
    with _mapslot(core, encode, mode=fcntl.LOCK_SH):
        assert db.try_execute(sql)  # 1.3.3: False (exclusief mapslot nodig)
    # migratie, herstel en omwisseling (exclusief) sluiten schrijvers nog steeds uit
    with _mapslot(core, encode, mode=fcntl.LOCK_EX):
        assert not db.try_execute(sql)
    with db.transaction():
        for mode in (fcntl.LOCK_EX, fcntl.LOCK_SH):
            fd = os.open(core, os.O_RDONLY | os.O_DIRECTORY)
            try:
                if mode == fcntl.LOCK_EX:
                    with pytest.raises(BlockingIOError):
                        fcntl.flock(fd, mode | fcntl.LOCK_NB)
                else:
                    fcntl.flock(fd, mode | fcntl.LOCK_NB)
            finally:
                os.close(fd)


def test_lezen_opent_de_databases_niet_per_query(tmp_path: Path,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    db, _, _ = _database(tmp_path)
    db.fetch_one("SELECT 1")
    geopend = []
    echt = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: geopend.append(a) or echt(*a, **k))
    for _ in range(200):
        db.fetch_one("SELECT value_json FROM system_state WHERE key=?", ("x",))
    assert len(geopend) <= 4  # 1.3.3: 400 (kern- en encoderdatabase per query)


def test_webhook_wacht_op_een_trage_schemacontrole_in_plaats_van_503(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = load_settings(data_dir=tmp_path / "config", staging_dir=tmp_path / "staging",
                             quarantine_dir=tmp_path / "q", start_background=False,
                             internal_token="proef-token")
    app = create_app(settings)
    ctx = app.state.ctx
    ctx.set_hook_key("radarr-films", "proef-sleutel")
    echt = Database.check_schema

    def traag(self: Database) -> bool:
        time.sleep(1.0)  # gedegradeerde opslag
        return echt(self)

    with TestClient(app) as client:
        monkeypatch.setattr(Database, "check_schema", traag)
        r = client.post("/api/v1/hooks/arr-webhook/radarr-films",
                        json={"eventType": "Grab", "movie": {"id": 7, "title": "Proef"},
                              "release": {"releaseTitle": "Proef.2020.1080p"},
                              "downloadId": "PROEF1"},
                        headers={"X-MediaGuard-Hook-Key": "proef-sleutel"})
        assert r.status_code == 202, r.text  # 1.3.3: 503 na 0,5 s
        assert r.json()["status"] == "stored"
        # pre-grab houdt zijn korte termijn (de hookwacht wacht 2,5 s)
        r = client.post("/api/v1/hooks/pre-grab", json={"instance_id": "radarr-films"},
                        headers={"X-MediaGuard-Hook-Key": "proef-sleutel"})
        assert r.status_code == 503
        monkeypatch.setattr(Database, "check_schema", echt)
    assert ctx.db.fetch_one("SELECT event_type FROM import_events WHERE download_id='PROEF1'")[
        "event_type"] == "Grab"
    ctx.db.close()


WACHTPUNTEN = ("startup_lock", "_write_transaction", "check_schema", "_read_versions")


def _vrije_poort() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_event_loop_blijft_vrij_terwijl_de_encoder_schrijft(tmp_path: Path) -> None:
    """Achtergrondwerk aan, een drukke encoder (mapslot steeds 0,4 s gedeeld vast) en webhooks
    onder last: de loop wacht nooit langer dan 200 ms op een slot of schemacontrole en elke
    levenscontrole antwoordt."""
    duur = float(os.environ.get("MG_PROEF_HAPEREN_S", "15"))
    config = tmp_path / "config"
    _maak_encoderdatabase(config / "encode")
    settings = load_settings(data_dir=config / "core", staging_dir=tmp_path / "staging",
                             quarantine_dir=tmp_path / "q", start_background=True,
                             internal_token="proef-token",
                             encoder_url="http://127.0.0.1:9", recovery_url="http://127.0.0.1:9")
    app = create_app(settings)
    ctx = app.state.ctx
    poort = _vrije_poort()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=poort, log_level="error"))
    lus: list[asyncio.AbstractEventLoop] = []

    async def serve() -> None:
        lus.append(asyncio.get_running_loop())
        await server.serve()

    draad = threading.Thread(target=asyncio.run, args=(serve(),), daemon=True)
    draad.start()
    stop = threading.Event()

    def encoder() -> None:
        while not stop.is_set():
            with _mapslot(config / "core", config / "encode", mode=fcntl.LOCK_SH):
                stop.wait(0.4)  # schrijftransactie met fsync op trage opslag
            stop.wait(0.1)

    try:
        deadline = time.monotonic() + 60
        while not server.started:
            assert time.monotonic() < deadline and draad.is_alive(), "core startte niet"
            time.sleep(0.05)
        ctx.set_hook_key("radarr-films", "proef-sleutel")
        threading.Thread(target=encoder, daemon=True).start()
        lags: list[float] = []
        fouten: list[str] = []
        webhooks = 0

        stacks: list[str] = []

        def meet() -> None:
            while not stop.is_set():
                klaar = threading.Event()
                t0 = time.monotonic()
                lus[0].call_soon_threadsafe(klaar.set)
                if not klaar.wait(0.2):  # wie houdt de loop vast?
                    frame = sys._current_frames().get(draad.ident or 0)
                    stacks.append(" <- ".join(f"{Path(f.filename).name}:{f.lineno} {f.name}"
                                              for f in traceback.extract_stack(frame)[::-1][:8]))
                    klaar.wait(30)
                lags.append(time.monotonic() - t0)
                stop.wait(0.02)

        threading.Thread(target=meet, daemon=True).start()

        async def achtergrondlus() -> None:
            # zoals de achtergrondtaken van de kern: synchroon schrijven in een async def
            while not stop.is_set():
                ctx.state_set("proef:achtergrond", {"at": time.time()})
                await asyncio.sleep(0.05)

        lus[0].call_soon_threadsafe(lambda: lus[0].create_task(achtergrondlus()))
        einde = time.monotonic() + duur
        volgende_health = 0.0
        while time.monotonic() < einde:
            if time.monotonic() >= volgende_health:
                volgende_health = time.monotonic() + 1
                try:
                    with urllib.request.urlopen(  # noqa: S310 - lokale proefserver
                            f"http://127.0.0.1:{poort}/api/v1/health", timeout=5) as r:
                        assert r.status == 200
                except Exception as exc:  # noqa: BLE001
                    fouten.append(f"health: {exc}")
            body = (b'{"eventType":"Grab","movie":{"id":7},"downloadId":"L%d"}' % webhooks)
            verzoek = urllib.request.Request(
                f"http://127.0.0.1:{poort}/api/v1/hooks/arr-webhook/radarr-films", data=body,
                headers={"X-MediaGuard-Hook-Key": "proef-sleutel",
                         "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(verzoek, timeout=10) as r:  # noqa: S310
                    assert r.status == 202
                webhooks += 1
            except Exception as exc:  # noqa: BLE001
                fouten.append(f"webhook: {exc}")
            time.sleep(0.2)
    finally:
        stop.set()
        server.should_exit = True
        draad.join(30)
    assert not fouten, fouten[:5]
    # Elke hapering > 200 ms waarin de loop op een databaseslot of schemacontrole wacht, is fout.
    # Een korte stop door CPU-tekort op een drukke CI-runner telt niet, maar blijft onder 1 s.
    wachten = [s for s in stacks if any(n in s for n in WACHTPUNTEN)]
    assert lags and not wachten, f"max loop-lag {max(lags):.3f} s, loop wachtte in: {wachten[:3]}"
    assert max(lags) < 1.0, f"max loop-lag {max(lags):.3f} s; {stacks[:3]}"
    opgeslagen = ctx.db.fetch_one("SELECT COUNT(*) AS n FROM import_events WHERE "
                                  "instance_id='radarr-films' AND download_id LIKE 'L%'")["n"]
    assert opgeslagen == webhooks > 0
    ctx.db.close()

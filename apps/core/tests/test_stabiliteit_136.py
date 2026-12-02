"""1.3.6, verslag 2026-12-02: bugs 4 (dubbele arr), 5 (trage health/summary, 503 op
pre-import) en 6 (noodstop-PUT bij elke poll)."""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mediaguard import aio, health_summary
from mediaguard.app import create_app
from mediaguard.config import load_settings
from mediaguard.db import Database
from mediaguard.encoding import service as enc

LUISTER = ("import socket, sys, time\n"
           "s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
           "s.bind(('127.0.0.1', int(sys.argv[1]))); s.listen(); print('op', flush=True)\n"
           "time.sleep(120)\n")


def _vrije_poort() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _luisteraar(argv0: str, poort: int) -> subprocess.Popen[str]:
    proc = subprocess.Popen([argv0, "-c", LUISTER, str(poort)], stdout=subprocess.PIPE, text=True)
    assert proc.stdout is not None and proc.stdout.readline() == "op\n"
    return proc


def test_achtergebleven_arr_op_zijn_poort_wordt_gestopt_voor_de_nieuwe_start(tmp_path):
    """Bug 4: geen tweede exemplaar naast het achtergebleven proces ('address already in use')."""
    poort = _vrije_poort()
    oud = _luisteraar(sys.executable, poort)
    spec = aio.Spec("sonarr-anime", [sys.executable, "-c", LUISTER, str(poort)],
                    {"PATH": os.environ["PATH"]}, port=poort)
    sup = aio.Supervisor([spec], None, None)
    regels: list[str] = []
    sup.log = regels.append  # type: ignore[method-assign]
    try:
        sup.start(spec)
        assert oud.wait(20) is not None
        assert spec.proc is not None and spec.proc.poll() is None
        assert any("achtergebleven proces op poort" in r for r in regels), regels
        deadline = time.monotonic() + 10
        while set(aio.port_listeners(poort)) != {spec.proc.pid}:
            assert time.monotonic() < deadline, aio.port_listeners(poort)
            time.sleep(0.05)
    finally:
        oud.kill()
        sup.stop(budget=2)


def test_vreemd_proces_op_de_poort_blijft_staan_en_de_dienst_wacht(tmp_path):
    poort = _vrije_poort()
    vreemd = _luisteraar(sys.executable, poort)
    spec = aio.Spec("sonarr-anime", ["/app/sonarr/bin/Sonarr", "-nobrowser"],
                    {"PATH": os.environ["PATH"]}, port=poort)
    sup = aio.Supervisor([spec], None, None)
    regels: list[str] = []
    sup.log = regels.append  # type: ignore[method-assign]
    try:
        sup.start(spec)
        assert spec.proc is None and spec.next_start > time.monotonic() + 20
        assert vreemd.poll() is None
        assert any(f"poort {poort} is bezet" in r for r in regels), regels
    finally:
        vreemd.kill()
        vreemd.wait()


def test_vrije_poort_start_gewoon(tmp_path):
    poort = _vrije_poort()
    assert aio.port_listeners(poort) == {}
    spec = aio.Spec("x", [sys.executable, "-c", "import time; time.sleep(30)"],
                    {"PATH": os.environ["PATH"]}, port=poort)
    sup = aio.Supervisor([spec], None, None)
    try:
        sup.start(spec)
        assert spec.proc is not None
    finally:
        sup.stop(budget=2)


def test_health_summary_geeft_de_vorige_stand_direct_en_ververst_op_de_achtergrond(
        ctx, monkeypatch):
    """Bug 5: een verlopen cache liet de vraag 2-10 s wachten op de nieuwe berekening."""
    async def traag(_ctx):  # type: ignore[no-untyped-def]
        await asyncio.sleep(1.0)
        return {"nieuw": True}

    monkeypatch.setattr(health_summary, "build", traag)

    async def proef() -> None:
        ctx.services["health_summary_cache"] = (time.monotonic() - 60, {"oud": True})
        start = time.monotonic()
        assert await health_summary.summary(None, ctx) == {"oud": True}
        assert time.monotonic() - start < 0.3
        await asyncio.sleep(1.3)
        assert await health_summary.summary(None, ctx) == {"nieuw": True}
        ctx.services.pop("health_summary_cache")  # geen stand (start, na 'Bewust zo'): wachten
        assert await health_summary.summary(None, ctx) == {"nieuw": True}

    asyncio.run(proef())


def test_pre_import_geeft_nooit_503(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Bug 5: trage schemacontrole of trage beslissing: uitstellen (200, defer), nooit 503.
    Pre-grab houdt zijn 503 (de hookwacht past dan de noodstopregel toe)."""
    from mediaguard.hooks import api as hooks_api
    from mediaguard.hooks import service as hooks_service

    settings = load_settings(data_dir=tmp_path / "config", staging_dir=tmp_path / "staging",
                             quarantine_dir=tmp_path / "q", start_background=False)
    app = create_app(settings)
    app.state.ctx.set_hook_key("radarr-films", "proef-sleutel")
    echt = Database.check_schema

    def traag(self: Database) -> bool:
        time.sleep(1.0)
        return echt(self)

    with TestClient(app) as client:
        kop = {"X-MediaGuard-Hook-Key": "proef-sleutel"}
        monkeypatch.setattr(Database, "check_schema", traag)
        r = client.post("/api/v1/hooks/pre-import", json={"instance_id": "radarr-films"},
                        headers=kop)
        assert r.status_code == 200 and r.json()["decision"] == "defer", r.text
        assert client.post("/api/v1/hooks/pre-grab", json={"instance_id": "radarr-films"},
                           headers=kop).status_code == 503
        monkeypatch.setattr(Database, "check_schema", echt)

        def trage_beslissing(*_a, **_k):  # type: ignore[no-untyped-def]
            time.sleep(hooks_api.HOOK_BUDGET_S + 0.5)
            return {"decision": "accept"}

        monkeypatch.setattr(hooks_service, "pre_import", trage_beslissing)
        r = client.post("/api/v1/hooks/pre-import", json={"instance_id": "radarr-films"},
                        headers=kop)
        assert r.status_code == 200 and r.json() == hooks_api.BUSY_DEFER, r.text
    app.state.ctx.db.close()


def test_noodstop_alleen_bij_wijziging_of_na_tien_minuten(ctx, monkeypatch):
    """Bug 6: de poll zette elke ~32 s dezelfde noodstop opnieuw (PUT in het log)."""
    puts: list[bool] = []

    class Engine:
        async def set_emergency_stop(self, active, reason=""):  # type: ignore[no-untyped-def]
            puts.append(active)
            return {"active": active}

    monkeypatch.setattr(enc, "get_encoder_client", lambda _ctx: Engine())
    poll = lambda: asyncio.run(enc.push_emergency_stop(ctx, max_age_s=600))  # noqa: E731
    assert poll()["pushed"] is True  # eerste keer: nog nooit gezet
    for _ in range(5):
        assert poll()["pushed"] is False
    ctx.state_set("emergency_stop", {"active": True, "reason": "proef"})
    assert poll()["pushed"] is True and puts == [False, True]
    last = ctx.state_get(enc.EMERGENCY_PUSH_STATE)
    ctx.state_set(enc.EMERGENCY_PUSH_STATE, {**last, "at": "2026-01-01T00:00:00+00:00"})
    assert poll()["pushed"] is True  # vangnet: hooguit elke 10 minuten
    assert poll()["pushed"] is False and len(puts) == 3

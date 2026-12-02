"""Continu optimaliseren (MG-CONTINU, wens 2026-12-01): MediaGuard maakt zelf steeds een plan
en voert het uit via de bestaande route; quota vervallen, veiligheid blijft."""

from __future__ import annotations

import asyncio
import shutil
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from test_encoding_support import FakeInstance, FakeRegistry, install
from test_optimization import items

from mediaguard import jobs
from mediaguard.optimization import continuous, planner
from mediaguard.optimization.provider import LibraryItem, StaticProvider

GB = 1024**3
T0 = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


@pytest.fixture
def opt(client, ctx, tmp_path, monkeypatch):
    ctx.services["library_provider"] = StaticProvider(items(tmp_path))
    reg = FakeRegistry(FakeInstance("sonarr-anime", "anime"))
    ctx.services["instance_registry"] = reg
    ctx.config.set("global", "", "resources.encodes_gpu", 0, "test")
    usage = shutil._ntuple_diskusage(10**13, 0, 10**13)  # type: ignore[attr-defined]
    monkeypatch.setattr("mediaguard.optimization.runner.shutil.disk_usage", lambda _p: usage)
    ctx.settings.staging_dir.mkdir(parents=True, exist_ok=True)
    fake = install(ctx, ctx.settings.staging_dir)
    for it in items(tmp_path):
        if it.provider_id in ("5", "12"):
            fake.add_source(tmp_path / "lib" / "Show - S01E05.mkv", codec="h264", height=1080)
    return reg


def _plans(ctx):
    return ctx.db.fetch_dicts("SELECT id,status,created_by FROM optimization_plans ORDER BY id")


def _aan(ctx):
    ctx.config.set("global", "", "optimization.continuous", True, "t")


def test_standaard_uit_en_dan_doet_de_lus_niets(ctx, opt):
    assert ctx.registry.get_def("optimization.continuous").default is False
    assert continuous.round_once(ctx, T0) == {"waiting": "uit"}
    assert _plans(ctx) == []


def test_aan_maakt_en_start_plan_via_de_bestaande_route_zonder_dubbel_plan(ctx, opt):
    _aan(ctx)
    r = continuous.round_once(ctx, T0)
    assert r["started"] and r["planned"] > 0
    plans = _plans(ctx)
    assert [(p["status"], p["created_by"]) for p in plans] == [("running", continuous.ACTOR)]
    job = ctx.db.fetch_one("SELECT * FROM jobs WHERE job_type='optimize.run'")
    assert job is not None and job["target_id"] == str(plans[0]["id"])
    # alleen items met werk opgeslagen; telling over de hele bibliotheek
    rows = planner.items(ctx, plans[0]["id"], limit=1000)
    assert rows and {i["status"] for i in rows} == {"planned"}
    assert planner.get_plan(ctx, plans[0]["id"])["item_count"] == 12
    # geen dubbel plan zolang dit loopt (ook niet na de minimale tussentijd)
    assert continuous.round_once(ctx, T0 + timedelta(hours=2))["waiting"] == "plan loopt"
    assert len(_plans(ctx)) == 1


def test_gepauzeerd_plan_houdt_de_lus_tegen(ctx, opt):
    _aan(ctx)
    continuous.round_once(ctx, T0)
    ctx.db.execute("UPDATE optimization_plans SET status='paused', "
                   "created_at='2000-01-01T00:00:00+00:00'")
    assert continuous.round_once(ctx, T0)["waiting"] == "plan loopt"
    assert len(_plans(ctx)) == 1


def test_nieuw_plan_na_klaar_en_na_verlopen(ctx, opt):
    _aan(ctx)
    now = datetime.now(UTC)
    first = continuous.round_once(ctx, now)["plan_id"]
    # klaar met nuttig werk: volgende ronde pas na MIN_GAP_S vanaf de start
    ctx.db.execute("UPDATE optimization_items SET status='search_sent' WHERE plan_id=?",
                   (first,))
    ctx.db.execute("UPDATE optimization_plans SET status='completed' WHERE id=?", (first,))
    assert continuous.round_once(ctx, now + timedelta(minutes=10))["waiting"] == \
        "volgende ronde"
    status = continuous.status(ctx)
    assert status["enabled"] and status["next_at"] == continuous._iso(
        now + timedelta(seconds=continuous.MIN_GAP_S))
    second = continuous.round_once(ctx, now + timedelta(hours=1, seconds=1))
    assert second["started"] and second["plan_id"] != first
    # verlopen (ouder dan dry_run_valid_hours): oude job weg, plan 'expired', nieuw plan
    old_job = ctx.db.fetch_one("SELECT run_job_id FROM optimization_plans WHERE id=?",
                               (second["plan_id"],))["run_job_id"]
    ctx.db.execute("UPDATE optimization_plans SET created_at='2000-01-01T00:00:00+00:00' "
                   "WHERE id=?", (second["plan_id"],))
    third = continuous.round_once(ctx, now + timedelta(hours=30))
    assert third["started"]
    st = {p["id"]: p["status"] for p in _plans(ctx)}
    assert st[second["plan_id"]] == "expired" and st[third["plan_id"]] == "running"
    assert ctx.db.fetch_one("SELECT status FROM jobs WHERE id=?", (old_job,))["status"] == \
        "cancelled"
    assert sum(1 for s in st.values() if s == "running") == 1


def test_leeg_plan_geeft_oplopende_backoff(ctx, opt, tmp_path):
    _aan(ctx)
    ctx.services["library_provider"] = StaticProvider([
        LibraryItem(provider_id="6", title="al av1", codec="av1", height=1080,
                    instance_id="sonarr-anime", media_kind="episode_file", path="/x.mkv",
                    size=GB, audio_languages=["en", "ja"])])
    r = continuous.round_once(ctx, T0)
    assert r == {"started": False, "plan_id": r["plan_id"], "planned": 0}
    assert _plans(ctx)[0]["status"] == "completed"
    assert not ctx.db.fetch_one("SELECT 1 FROM jobs WHERE job_type='optimize.run'")
    assert continuous.round_once(ctx, T0 + timedelta(hours=1, minutes=59))["waiting"] == \
        "volgende ronde"
    assert continuous.round_once(ctx, T0 + timedelta(hours=2))["planned"] == 0
    st = ctx.state_get(continuous.STATE)
    assert st["empty_rounds"] == 2
    assert st["next_at"] == continuous._iso(T0 + timedelta(hours=6))
    assert continuous.gap_s(10) == continuous.MAX_GAP_S


def test_noodstop_stopt_de_lus(ctx, opt):
    _aan(ctx)
    ctx.state_set("emergency_stop", {"active": True})
    assert continuous.round_once(ctx, T0) == {"waiting": "noodstop actief"}
    assert _plans(ctx) == []


async def test_grenzen_vervallen_maar_veiligheid_blijft(client, ctx, opt):
    # quota zo streng mogelijk: in de continue modus gelden ze niet
    for key, value in (("optimization.max_searches_per_hour", 0),
                       ("optimization.max_active_downloads", 0),
                       ("optimization.max_gb_per_day", 0),
                       ("optimization.downloads_need_confirmation", True),
                       ("optimization.window_enabled", True),
                       ("optimization.window", {"start": "00:00", "end": "00:00"}),
                       ("optimization.staging_reserve_gb", 0)):
        ctx.config.set("global", "", key, value, "t")
    _aan(ctx)
    plan_id = continuous.round_once(ctx)["plan_id"]
    await jobs.JobRunner(ctx).run_until_idle()
    statuses = {i["provider_id"]: i["status"] for i in planner.items(ctx, plan_id)}
    assert statuses["1"] == statuses["2"] == statuses["3"] == statuses["4"] == "search_sent"
    assert "encode_submitted" in (statuses["5"], statuses["12"])
    assert len(opt.arr.commands) == 4
    # volgende ronde: dezelfde zoekopdrachten niet opnieuw binnen de afkoeltijd
    ctx.db.execute("UPDATE optimization_plans SET status='completed' WHERE id=?", (plan_id,))
    second = continuous.round_once(ctx, datetime.now(UTC) + timedelta(hours=2))["plan_id"]
    ctx.db.execute("UPDATE jobs SET run_after=NULL WHERE job_type='optimize.run'")
    await jobs.JobRunner(ctx).run_until_idle()
    again = {i["provider_id"]: i["status"] for i in planner.items(ctx, second)}
    assert again["1"] == again["2"] == "search_recent"
    assert len(opt.arr.commands) == 4


async def test_schijfreserve_en_noodstop_gelden_ook_continu(client, ctx, opt, monkeypatch):
    usage = shutil._ntuple_diskusage(10**13, 10**13 - 50 * GB, 50 * GB)  # type: ignore[attr-defined]
    monkeypatch.setattr("mediaguard.optimization.runner.shutil.disk_usage", lambda _p: usage)
    ctx.config.set("global", "", "optimization.staging_reserve_gb", 100, "t")
    _aan(ctx)
    plan_id = continuous.round_once(ctx)["plan_id"]
    from mediaguard.optimization import runner

    r = await runner.run_batch(ctx, plan_id)
    assert r["processed"] > 0  # alleen 'verify' (geen schijfruimte nodig)
    assert "onvoldoende stagingruimte (incl. reserve)" in r["deferred"]
    assert not opt.arr.commands
    statuses = {i["provider_id"]: i["status"] for i in planner.items(ctx, plan_id)}
    assert statuses["1"] == statuses["5"] == "planned"
    ctx.state_set("emergency_stop", {"active": True})
    assert (await runner.run_batch(ctx, plan_id))["waiting"] == "noodstop actief"


def test_status_endpoint(client, ctx, opt):
    r = client.get("/api/v1/optimization/continuous")
    assert r.status_code == 200 and r.json()["enabled"] is False
    _aan(ctx)
    continuous.round_once(ctx)
    body = client.get("/api/v1/optimization/continuous").json()
    assert body["enabled"] and body["plan_status"] == "running" and body["next_at"]


async def test_lus_blokkeert_de_core_niet(app, ctx, opt, monkeypatch):
    """Les 1.3.5: een trage bibliotheekronde (2 s) mag /health en de event loop niet ophouden."""
    _aan(ctx)
    base = list(items(ctx.settings.staging_dir.parent))

    class Traag(StaticProvider):
        def items(self, c, f):  # type: ignore[no-untyped-def]
            time.sleep(2.0)  # blokkerend lezen, zoals een grote bibliotheek
            return super().items(c, f)

    ctx.services["library_provider"] = Traag(base)
    monkeypatch.setattr(continuous, "START_DELAY_S", 0)
    monkeypatch.setattr(continuous, "CHECK_S", 0.05)
    task = asyncio.create_task(continuous._loop(ctx))
    lat: list[float] = []
    lag = 0.0
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
            end = time.monotonic() + 3.0
            while time.monotonic() < end:
                t = time.monotonic()
                resp = await http.get("/api/v1/health")
                lat.append(time.monotonic() - t)
                assert resp.status_code in (200, 401), resp.text
                t = time.monotonic()
                await asyncio.sleep(0.01)
                lag = max(lag, time.monotonic() - t - 0.01)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert len(_plans(ctx)) == 1  # de ronde liep echt, tijdens de metingen
    assert max(lat) < 0.5, f"/health max {max(lat):.3f} s"
    assert lag < 0.5, f"event loop lag {lag:.3f} s"

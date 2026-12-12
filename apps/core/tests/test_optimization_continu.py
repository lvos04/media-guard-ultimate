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
from mediaguard.optimization import api as opt_api
from mediaguard.optimization import continuous, planner, runner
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
    # quota zo streng mogelijk: in de continue modus gelden ze niet. De downloadgrens geldt
    # sinds MG-148 wel (instelbaar, geen vaste 10 meer); hier ruim genoeg.
    for key, value in (("optimization.max_searches_per_hour", 0),
                       ("optimization.max_active_downloads", 10),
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
    r = await runner.run_batch(ctx, plan_id)
    assert r["processed"] > 0  # alleen 'verify' (geen schijfruimte nodig)
    assert "onvoldoende schijfruimte (incl. reserve)" in r["deferred"]  # zoeken
    assert "onvoldoende stagingruimte (incl. reserve)" in r["deferred"]  # AV1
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


# --- ronde 2 (review MG-CONTINU): reproducties van de tegenspreker + vaste grenzen ---------

def _cutoff_items(tmp_path, n):
    f = tmp_path / "lib"
    f.mkdir(exist_ok=True)
    src = f / "Show - S02E01.mkv"
    src.write_bytes(b"x")
    return [LibraryItem(provider_id=str(100 + i), title=f"cutoff {i}", cutoff_unmet=True,
                        instance_id="sonarr-anime", media_kind="episode_file",
                        media_type="anime", series_id=12, path=str(src), size=3 * GB,
                        audio_languages=["en", "ja"], episode_ids=[100 + i]) for i in range(n)]


async def test_reserve_geldt_over_batches_en_op_de_downloadschijf(client, ctx, opt, monkeypatch):
    """Vrij = reserve + ruimte voor precies één download: er gaat er ook maar één uit, ook al
    meet elke batch opnieuw (lopende downloads tellen mee), en de bibliotheekschijf telt."""
    seen = []
    ctx.config.set("global", "", "optimization.staging_reserve_gb", 100, "t")
    ctx.config.set("global", "", "optimization.batch_size", 1, "t")
    _aan(ctx)
    plan_id = continuous.round_once(ctx)["plan_id"]
    est = max(int(i["est_bytes"] or 0) for i in planner.items(ctx, plan_id, limit=1000)
              if i["action"] in runner.SEARCH_ACTIONS)
    free = 100 * GB + est + 1

    def du(p):
        seen.append(str(p))
        return shutil._ntuple_diskusage(10**13, 10**13 - free, free)  # type: ignore[attr-defined]

    monkeypatch.setattr("mediaguard.optimization.runner.shutil.disk_usage", du)
    for _ in range(12):
        await runner.run_batch(ctx, plan_id)
    sent = [i for i in planner.items(ctx, plan_id, limit=1000) if i["status"] == "search_sent"]
    assert sum(int(i["est_bytes"] or 0) for i in sent) <= free - 100 * GB
    assert len(sent) == 1
    assert any("/lib/" in p for p in seen), seen  # de schijf van de bibliotheek


async def test_write_enabled_uit_geen_plan_en_geen_zoekopdracht(client, ctx, opt):
    _aan(ctx)
    ctx.config.set("global", "", "library.write_enabled", False, "t")
    assert continuous.round_once(ctx) == {
        "waiting": "bibliotheek nog vergrendeld (vóór de overstap)"}
    assert _plans(ctx) == []
    assert client.get("/api/v1/optimization/continuous").json()["blocked"] == \
        "bibliotheek nog vergrendeld (vóór de overstap)"
    # ook een continu plan dat al liep, stuurt dan niets naar Arr
    ctx.config.set("global", "", "library.write_enabled", True, "t")
    plan_id = continuous.round_once(ctx)["plan_id"]
    ctx.config.set("global", "", "library.write_enabled", False, "t")
    r = await runner.run_batch(ctx, plan_id)
    assert not opt.arr.commands
    assert "bibliotheek nog vergrendeld" in r["deferred"]


def test_race_handmatig_plan_tijdens_ronde(client, ctx, opt, tmp_path):
    base = items(tmp_path)
    state = {"done": False}

    class Race(StaticProvider):
        def items(self, c, f):  # type: ignore[no-untyped-def]
            if not state["done"]:
                state["done"] = True  # gebruiker start een plan terwijl de ronde leest
                p = planner.dry_run(ctx, {}, "user:x")
                opt_api.start_plan(ctx, p, "user:x")
            return super().items(c, f)

    ctx.services["library_provider"] = Race(base)
    _aan(ctx)
    assert continuous.round_once(ctx) == {"waiting": "plan loopt"}
    plans = _plans(ctx)
    assert [p["created_by"] for p in plans if p["status"] == "running"] == ["user:x"]
    assert [p["status"] for p in plans if p["created_by"] == continuous.ACTOR] == ["cancelled"]


def test_run_weigert_als_er_al_een_plan_loopt(client, ctx, opt):
    _aan(ctx)
    continuous.round_once(ctx)
    plan = client.post("/api/v1/optimization/dry-run", json={}).json()
    r = client.post("/api/v1/optimization/run", json={"plan_id": plan["id"], "confirm": True})
    assert r.status_code == 409 and "al een optimalisatieplan" in r.json()["detail"]
    assert sum(1 for p in _plans(ctx) if p["status"] == "running") == 1


async def test_zoektempo_hooguit_6_per_minuut(client, ctx, opt, tmp_path):
    ctx.services["library_provider"] = StaticProvider(_cutoff_items(tmp_path, 15))
    ctx.config.set("global", "", "optimization.staging_reserve_gb", 0, "t")
    ctx.config.set("global", "", "optimization.max_active_downloads", 50, "t")
    _aan(ctx)
    plan_id = continuous.round_once(ctx)["plan_id"]
    r = await runner.run_batch(ctx, plan_id)
    assert len(opt.arr.commands) == runner.CONTINUOUS_SEARCHES_PER_MIN == 6
    assert "zoektempo (continu)" in r["deferred"]
    r = await runner.run_batch(ctx, plan_id)  # zelfde minuut: niets erbij
    assert len(opt.arr.commands) == 6 and r["waiting"] == "zoektempo (continu)"
    if ctx.db.DIALECT == "postgres":  # de JobRunner (jobs.py) gaat in S3b naar PG
        return
    # de job wacht dan één minuut, niet de gewone 10
    job = ctx.db.fetch_one("SELECT id FROM jobs WHERE job_type='optimize.run'")
    ctx.db.execute("UPDATE jobs SET run_after=NULL WHERE id=?", (job["id"],))
    await jobs.JobRunner(ctx).run_until_idle()
    row = ctx.db.fetch_one("SELECT run_after FROM jobs WHERE id=?", (job["id"],))
    wait = datetime.fromisoformat(row["run_after"]) - datetime.now(UTC)
    assert timedelta(seconds=30) < wait <= timedelta(seconds=61)


async def test_hooguit_ingestelde_lopende_downloads_tot_import(client, ctx, opt, tmp_path,
                                                             monkeypatch):
    # MG-148: de grens is optimization.max_active_downloads (hier 10), geen vaste waarde
    monkeypatch.setattr(runner, "CONTINUOUS_SEARCHES_PER_MIN", 100)
    ctx.services["library_provider"] = StaticProvider(_cutoff_items(tmp_path, 15))
    ctx.config.set("global", "", "optimization.staging_reserve_gb", 0, "t")
    ctx.config.set("global", "", "optimization.max_active_downloads", 10, "t")
    _aan(ctx)
    plan_id = continuous.round_once(ctx)["plan_id"]
    r = await runner.run_batch(ctx, plan_id)
    assert len(opt.arr.commands) == 10
    assert "max lopende downloads (continu)" in r["deferred"]
    # na de grabwachttijd telt alleen nog een grab zonder import
    old = (datetime.now(UTC) - timedelta(minutes=30)).isoformat(timespec="seconds")
    ctx.db.execute("UPDATE optimization_items SET started_at=? WHERE status='search_sent'",
                   (old,))
    now = datetime.now(UTC).isoformat(timespec="seconds")
    ctx.db.execute(
        "INSERT INTO release_provenance(instance_id,event_type,download_id,series_id,"
        "idempotency_key,received_at) VALUES ('sonarr-anime','Grab','d1',12,'g1',?)", (now,))
    assert len(runner.pending_downloads(ctx)) == 10
    await runner.run_batch(ctx, plan_id)
    assert len(opt.arr.commands) == 10
    ctx.db.execute(
        "INSERT INTO import_events(instance_id,event_type,download_id,series_id,"
        "idempotency_key,payload_json,received_at) VALUES ('sonarr-anime','Download','d1',12,"
        "'i1','{}',?)", (now,))
    assert runner.pending_downloads(ctx) == []
    await runner.run_batch(ctx, plan_id)
    assert len(opt.arr.commands) == 15


async def test_handmatig_plan_houdt_quota_ook_als_continu_aan_staat(client, ctx, opt):
    ctx.config.set("global", "", "optimization.max_searches_per_hour", 0, "t")
    _aan(ctx)
    plan = planner.dry_run(ctx, {}, "user:x")
    opt_api.start_plan(ctx, plan, "user:x")
    r = await runner.run_batch(ctx, int(plan["id"]))
    assert not opt.arr.commands and "zoekquotum per uur bereikt" in r["deferred"]


def test_continu_uit_stopt_lopend_continu_plan_niet(ctx, opt):
    _aan(ctx)
    plan_id = continuous.round_once(ctx)["plan_id"]
    ctx.config.set("global", "", "optimization.continuous", False, "t")
    assert continuous.round_once(ctx) == {"waiting": "uit"}
    assert planner.get_plan(ctx, plan_id)["status"] == "running"
    assert planner.is_continuous(ctx, plan_id)


def test_opruimen_bewaart_laatste_3_en_alle_voortgang(ctx, opt):
    _aan(ctx)
    now = datetime.now(UTC)
    ids = []
    for n in range(6):
        pid = continuous.round_once(ctx, now + timedelta(hours=13 * n))["plan_id"]
        ids.append(pid)
        if n == 0:  # voortgang in het oudste plan
            ctx.db.execute("UPDATE optimization_items SET status='search_sent' WHERE plan_id=? "
                           "AND provider_id='1'", (pid,))
        ctx.db.execute("UPDATE optimization_plans SET status='completed' WHERE id=?", (pid,))
    continuous.prune(ctx)  # (loopt ook na elke ronde)
    left = {p["id"] for p in _plans(ctx)}
    assert set(ids[-3:]) <= left  # de laatste 3 afgeronde blijven heel
    assert ids[0] in left and ids[1] not in left and ids[2] not in left
    rows = ctx.db.fetch_dicts("SELECT status FROM optimization_items WHERE plan_id=?", (ids[0],))
    assert [r["status"] for r in rows] == ["search_sent"]
    from mediaguard.maintenance.housekeeping import prune

    prune(ctx)
    assert ids[0] in {p["id"] for p in _plans(ctx)}


async def test_lock_tijdens_grote_ronde(client, ctx, opt, tmp_path):
    """Meting van de tegenspreker (klein): schrijfactie op de event loop tijdens een ronde van
    60k items blijft kort (de invoeg-transactie houdt het procesbrede slot vast)."""
    p = tmp_path / "x.mkv"
    p.write_bytes(b"x")
    its = [LibraryItem(provider_id=str(i), title=f"t{i}", codec="h264", height=1080,
                       bitrate_kbps=12000, instance_id="sonarr-anime", media_kind="episode_file",
                       media_type="anime", series_id=12, path=str(p), size=3 * GB,
                       audio_languages=["en", "ja"], episode_ids=[i]) for i in range(60000)]
    ctx.services["library_provider"] = StaticProvider(its)
    _aan(ctx)
    task = asyncio.create_task(asyncio.to_thread(continuous.round_once, ctx))
    worst = 0.0
    while not task.done():
        t = time.monotonic()
        ctx.db.execute("UPDATE system_state SET key=key WHERE 1=0")
        worst = max(worst, time.monotonic() - t)
        await asyncio.sleep(0.005)
    assert (await task)["started"]
    # PG houdt de ene invoegtransactie van 60k items langer vast (lokaal ~1,8 s, op de drukke
    # runner 2,4 s); SQLite blijft op 2 s. shortcut: grens per motor, bij V2 in brokken splitsen.
    grens = 2.0 if ctx.db.DIALECT == "sqlite" else 6.0
    assert worst < grens, f"schrijfactie op de loop wachtte {worst:.3f} s"


async def test_write_enabled_uit_lopend_continu_plan_encodeert_niet(client, ctx, opt):
    # review R2-A: zelfde poort als de autopilot, ook vóór de encoder
    _aan(ctx)
    plan_id = continuous.round_once(ctx)["plan_id"]
    ctx.config.set("global", "", "library.write_enabled", False, "t")
    r = await runner.run_batch(ctx, plan_id)
    st = {i["provider_id"]: i["status"] for i in planner.items(ctx, plan_id, limit=1000)}
    assert "encode_submitted" not in st.values(), st
    assert ctx.db.fetch_one("SELECT COUNT(*) AS n FROM encoding_jobs")["n"] == 0
    assert "bibliotheek nog vergrendeld" in r["deferred"]


def test_lus_laat_handmatig_plan_ongemoeid_na_geldigheid(client, ctx, opt):
    # review R2-B: alleen eigen (continue) plannen laten verlopen
    plan = planner.dry_run(ctx, {}, "user:x")
    opt_api.start_plan(ctx, plan, "user:x")
    ctx.db.execute("UPDATE optimization_plans SET created_at='2000-01-01T00:00:00+00:00'")
    _aan(ctx)
    assert continuous.round_once(ctx) == {"waiting": "plan loopt", "plan_id": plan["id"]}
    assert [(p["created_by"], p["status"]) for p in _plans(ctx)] == [("user:x", "running")]
    assert ctx.db.fetch_one("SELECT status FROM jobs WHERE job_type='optimize.run'")["status"] \
        != "cancelled"


def test_fout_tussen_claim_en_enqueue_zet_plan_terug(client, ctx, opt, monkeypatch):
    # review R2-C: geen plan op 'running' zonder job
    plan = planner.dry_run(ctx, {}, "user:x")

    def boom(*a, **k):  # type: ignore[no-untyped-def]
        raise RuntimeError("crash")

    monkeypatch.setattr(jobs, "enqueue", boom)
    with pytest.raises(RuntimeError):
        opt_api.start_plan(ctx, plan, "user:x")
    assert _plans(ctx)[0]["status"] == "dry_run"
    monkeypatch.undo()
    assert opt_api.start_plan(ctx, plan, "user:x")  # daarna gewoon te starten


async def test_zoektempo_wacht_een_minuut_ook_naast_andere_wachtreden(ctx, monkeypatch):
    # review R2-D: alfabetisch wint 'max gelijktijdige encodes', toch 60 s
    async def batch(_c, _p, *_track):  # type: ignore[no-untyped-def]
        deferred = ["max gelijktijdige encodes bereikt", "zoektempo (continu)"]
        return {"processed": 0, "remaining": 3, "waiting": deferred[0], "deferred": deferred}

    monkeypatch.setattr(runner, "run_batch", batch)
    job_id = jobs.enqueue(ctx.db, "optimize.run", {"plan_id": 1})
    jc = jobs.JobContext(job_id, "optimize.run", {"plan_id": 1}, None, None, ctx)
    with pytest.raises(jobs.Waiting) as exc:
        await opt_api._run(jc)
    assert exc.value.delay_seconds == 60

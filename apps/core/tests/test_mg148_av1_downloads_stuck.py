"""MG-148 (NAS-meting 12 dec, MediaGuard 1.4.7): AV1 wacht nooit op downloads, geen vaste
grens van 10, vastgelopen imports houden geen plek bezet en worden slim afgehandeld,
watchdog voor een stilstaand plan, en de oude encodergrens remt niets meer af."""

from __future__ import annotations

import asyncio
import inspect
from datetime import UTC, datetime, timedelta

import pytest
from test_arr_fakes import FakeArr, b1ctx, iso, make_series, wire  # noqa: F401
from test_optimization_continu import _aan, opt  # noqa: F401

from mediaguard import jobs
from mediaguard.db import dumps, utcnow
from mediaguard.downloads import janitor as J
from mediaguard.downloads import recovery
from mediaguard.downloads.clients import ClientItem, Root
from mediaguard.encoding import lanes
from mediaguard.optimization import api as opt_api
from mediaguard.optimization import continuous, planner, runner
from mediaguard.wanted import stuck

NOW = datetime.now(UTC)
DID = "SABnzbd_nzo_bleach37"
BLEACH = "BLEACH.Thousand.Year.Blood.War.S01E37.1080p.WEB.H264-GRP"


def _ago(**kw: float) -> str:
    return (datetime.now(UTC) - timedelta(**kw)).isoformat(timespec="seconds")


def _plan(ctx, created_by: str | None = None) -> int:
    now = utcnow()
    return ctx.db.execute_insert(
        "INSERT INTO optimization_plans(status,created_by,created_at,updated_at) VALUES "
        "('running',?,?,?)", (created_by, now, now))


def _item(ctx, plan: int, action: str, path: str = "/m/a.mkv", status: str = "planned",
          started_at: str | None = None, context: dict | None = None,
          provider: str = "1") -> int:
    return ctx.db.execute_insert(
        "INSERT INTO optimization_items(plan_id,priority,instance_id,media_kind,provider_id,"
        "title,path,size,est_bytes,action,bucket,reason_nl,context_json,status,started_at) "
        "VALUES (?,1,'sonarr-anime','episode_file',?,'t',?,1,1,?,'b','r',?,?,?)",
        (plan, provider, path, action, dumps(context or {"movie_id": 1}), status, started_at))


def _reject(ctx, download_id: str, code: str | None = "IDENTITY_MISMATCH", decision: str = "reject",
            ts: str | None = None, instance_id: str = "sonarr-anime") -> None:
    ctx.db.execute(
        "INSERT INTO hook_decisions(ts,instance_id,hook,release_title,download_id,decision,"
        "reason_code,message) VALUES (?,?,'pre_import','x',?,?,?,'m')",
        (ts or utcnow(), instance_id, download_id, decision, code))


def _grab(ctx, download_id: str, series_id: int = 12) -> None:
    ctx.db.execute(
        "INSERT INTO release_provenance(instance_id,event_type,download_id,series_id,"
        "idempotency_key,received_at) VALUES ('sonarr-anime','Grab',?,?,?,?)",
        (download_id, series_id, f"g-{download_id}", utcnow()))


def _status(ctx, item_id: int) -> str:
    return ctx.db.fetch_one("SELECT status FROM optimization_items WHERE id=?",
                            (item_id,))["status"]


def _notifications(ctx, like: str) -> list[dict]:
    return ctx.db.fetch_dicts("SELECT * FROM notifications WHERE dedupe_key LIKE ?", (like,))


# -- 1. AV1-baan wacht nooit op downloads ----------------------------------------------------
async def test_av1_baan_verwerkt_direct_terwijl_downloadgrens_vol_zit(client, ctx, opt,  # noqa: F811
                                                                      monkeypatch):
    ctx.config.set("global", "", "optimization.max_active_downloads", 25, "t")
    _aan(ctx)
    plan_id = continuous.round_once(ctx)["plan_id"]
    monkeypatch.setattr(runner, "pending_downloads", lambda _c: [0] * 25)  # 100% vol
    search = await runner.run_batch(ctx, plan_id, "search")
    assert "max lopende downloads (continu)" in search["deferred"]
    assert not opt.arr.commands
    av1 = await runner.run_batch(ctx, plan_id, "av1")
    statuses = {i["provider_id"]: i["status"] for i in planner.items(ctx, plan_id)}
    assert "encode_submitted" in (statuses["5"], statuses["12"])
    assert av1["track"] == "av1" and av1["processed"] >= 1
    assert not any("download" in d for d in av1["deferred"])
    assert ctx.db.fetch_one("SELECT status FROM optimization_plans WHERE id=?",
                            (plan_id,))["status"] == "running"  # zoekwerk staat nog open


async def test_start_plan_maakt_beide_banen_en_annuleren_stopt_beide(client, ctx, opt):  # noqa: F811
    _aan(ctx)
    plan_id = continuous.round_once(ctx)["plan_id"]
    rows = ctx.db.fetch_dicts("SELECT job_type, payload, status FROM jobs WHERE "
                              "target_type='optimization_plan' AND target_id=?", (str(plan_id),))
    assert sorted(r["job_type"] for r in rows) == ["optimize.run", "optimize.run_av1"]
    assert {r["job_type"]: r["payload"] for r in rows}["optimize.run"].find('"search"') > 0
    r = client.post(f"/api/v1/optimization/plans/{plan_id}/pause")
    assert r.status_code == 200
    assert {r["status"] for r in ctx.db.fetch_dicts(
        "SELECT status FROM jobs WHERE target_id=?", (str(plan_id),))} == {"cancelled"}
    r = client.post(f"/api/v1/optimization/plans/{plan_id}/resume")
    assert r.status_code == 200
    live = ctx.db.fetch_dicts("SELECT job_type FROM jobs WHERE target_id=? AND status='queued'",
                              (str(plan_id),))
    assert sorted(j["job_type"] for j in live) == ["optimize.run", "optimize.run_av1"]
    client.post(f"/api/v1/optimization/plans/{plan_id}/cancel").raise_for_status()
    assert not ctx.db.fetch_dicts("SELECT id FROM jobs WHERE target_id=? AND status='queued'",
                                  (str(plan_id),))


async def test_bestaand_plan_zonder_track_plant_meteen_een_av1_job(client, ctx, opt,  # noqa: F811
                                                                   monkeypatch):
    """Plan #13 na de update: de oude job (payload zonder 'track') wacht op downloads, maar
    zet zelf de AV1-baan in, zonder het plan te herstarten."""
    _aan(ctx)
    plan_id = continuous.round_once(ctx)["plan_id"]
    # toestand van vóór 1.4.8: één job zonder baan
    ctx.db.execute("UPDATE jobs SET status='cancelled' WHERE job_type='optimize.run_av1'")
    old = ctx.db.fetch_one("SELECT id FROM jobs WHERE job_type='optimize.run'")["id"]
    ctx.db.execute("UPDATE jobs SET payload=? WHERE id=?", (dumps({"plan_id": plan_id}), old))
    monkeypatch.setattr(runner, "pending_downloads", lambda _c: [0] * 100)
    jc = jobs.JobContext(old, "optimize.run", {"plan_id": plan_id}, None, None, ctx)
    with pytest.raises(jobs.RetryLater):  # eerste ronde: verify-item verwerkt
        await opt_api._run(jc)
    av1_job = ctx.db.fetch_one("SELECT id, payload FROM jobs WHERE job_type='optimize.run_av1' "
                               "AND status='queued'")
    assert av1_job is not None and '"av1"' in av1_job["payload"]
    # tweede ronde van de oude job: wacht op downloads, geen tweede AV1-job
    with pytest.raises(jobs.Waiting, match="grens 3"):
        await opt_api._run(jc)
    assert ctx.db.fetch_one("SELECT COUNT(*) AS n FROM jobs WHERE job_type='optimize.run_av1' "
                            "AND status='queued'")["n"] == 1
    jc2 = jobs.JobContext(av1_job["id"], "optimize.run_av1", {"plan_id": plan_id,
                                                               "track": "av1"}, None, None, ctx)
    with pytest.raises(jobs.RetryLater):  # één baan bezet, de tweede wacht op plek
        await opt_api._run_av1(jc2)
    statuses = {i["provider_id"]: i["status"] for i in planner.items(ctx, plan_id)}
    assert "encode_submitted" in (statuses["5"], statuses["12"])


def test_plan_pas_klaar_als_alle_acties_verwerkt_zijn(ctx, monkeypatch):
    plan = _plan(ctx)
    av1 = _item(ctx, plan, "av1")
    srch = _item(ctx, plan, "quality-upgrade", "/m/b.mkv")
    monkeypatch.setattr(runner, "in_window", lambda _ctx: True)
    monkeypatch.setattr(runner, "_base_limits", lambda _ctx, **_kw: {
        "searches_last_hour": 0, "bytes_today": 0, "active_encodes": 0,
        "active_downloads": 0, "staging_free_bytes": 10**15})

    async def fake_submit(_ctx, **_kw):
        return {"id": 42, "status": "submitted", "lane": "gpu"}

    monkeypatch.setattr(runner.enc, "submit", fake_submit)
    res = asyncio.run(runner.run_batch(ctx, plan, "av1"))
    assert _status(ctx, av1) == "encode_submitted"
    assert res["remaining"] == 0 and res["plan_remaining"] == 1
    assert ctx.db.fetch_one("SELECT status FROM optimization_plans WHERE id=?",
                            (plan,))["status"] == "running"
    ctx.db.execute("UPDATE optimization_items SET status='search_sent' WHERE id=?", (srch,))
    asyncio.run(runner.run_batch(ctx, plan, "search"))
    assert ctx.db.fetch_one("SELECT status FROM optimization_plans WHERE id=?",
                            (plan,))["status"] == "completed"


# -- 2. instelbare grens, limits_state en API ------------------------------------------------
async def test_continu_gebruikt_ingestelde_grens_en_api_toont_banen(client, ctx, opt,  # noqa: F811
                                                                    monkeypatch):
    assert not hasattr(runner, "CONTINUOUS_MAX_PENDING")
    ctx.config.set("global", "", "optimization.max_active_downloads", 50, "t")
    ctx.config.set("global", "", "resources.encodes_gpu", 5, "t")
    ctx.config.set("global", "", "resources.encodes_cpu", 2, "t")
    monkeypatch.setattr(runner, "CONTINUOUS_SEARCHES_PER_MIN", 1000)
    _aan(ctx)
    plan_id = continuous.round_once(ctx)["plan_id"]
    monkeypatch.setattr(runner, "pending_downloads", lambda _c: [0] * 49)
    await runner.run_batch(ctx, plan_id, "search")
    assert len(opt.arr.commands) == 1  # 49 lopend, grens 50: precies één erbij
    monkeypatch.setattr(runner, "pending_downloads", lambda _c: [0] * 50)
    r = await runner.run_batch(ctx, plan_id, "search")
    assert "max lopende downloads (continu)" in r["deferred"]
    for n in range(4):  # vier vastgelopen imports
        ctx.db.execute("INSERT INTO stuck_import_actions(instance_id,queue_id,download_id,"
                       "title,reason,first_seen_at) VALUES ('sonarr-anime',?,?,'t','r',?)",
                       (n, f"stuck{n}", utcnow()))
    body = client.get(f"/api/v1/optimization/plan?plan_id={plan_id}").json()
    limits = body["limits"]
    assert limits["max_active_downloads"] == 50 and limits["stuck_imports"] == 4
    assert (limits["encodes_gpu_cap"], limits["encodes_cpu_cap"]) == (5, 2)
    assert limits["encodes_gpu_busy"] == 0 and limits["encodes_cpu_busy"] >= 0
    assert "grens 50" in limits["waiting_downloads"]
    assert "4 vast op import" in limits["waiting_downloads"]
    assert "10 downloads" not in limits["waiting_downloads"]
    assert limits["waiting_reason"] and "downloads:" in limits["waiting_reason"]
    assert limits["waiting_av1"] is None
    for key in ("searches_last_hour", "bytes_today", "active_encodes", "active_downloads",
                "staging_free_bytes"):
        assert key in limits  # bestaande sleutels blijven
    text = runner.waiting_nl("max lopende downloads (continu)", ctx)
    assert "grens 50" in text and "4 vast op import" in text


def test_grens_nul_betekent_continu_minstens_een(ctx):
    ctx.config.set("global", "", "optimization.max_active_downloads", 0, "t")
    assert runner.max_downloads(ctx) == 1


# -- 3. vastgelopen downloads tellen niet mee ------------------------------------------------
def test_identity_mismatch_telt_niet_als_lopende_download(b1ctx, monkeypatch):  # noqa: F811
    ctx = b1ctx
    for did in ("D1", "D2", "D3"):
        _grab(ctx, did)
    assert runner.active_downloads(ctx) == 3
    _reject(ctx, "d1")  # ander hoofdlettergebruik: zelfde download
    _reject(ctx, "D2", code="IDENTITY_REVIEW", decision="defer")  # tijdelijk: telt wel
    assert stuck.blocked_download_ids(ctx) == {"D1"}
    assert runner.active_downloads(ctx) == 2
    # een latere akkoord-beslissing heft de blokkade op
    _reject(ctx, "D3", code="IDENTITY_MISMATCH")
    _reject(ctx, "D3", code=None, decision="accept")
    assert "D3" not in stuck.blocked_download_ids(ctx)
    # open rij in stuck_import_actions blokkeert ook
    ctx.db.execute("INSERT INTO stuck_import_actions(instance_id,queue_id,download_id,title,"
                   "reason,first_seen_at) VALUES ('sonarr-anime',1,'D3','t','r',?)", (utcnow(),))
    assert runner.active_downloads(ctx) == 1

    # pending_downloads: zoekopdracht waarvan de grab vastzit, loopt niet meer
    plan = _plan(ctx, planner.CONTINUOUS_ACTOR)
    _item(ctx, plan, "quality-upgrade", status="search_sent", started_at=_ago(minutes=30),
          context={"series_id": 77, "episode_ids": [1]})
    ctx.db.execute(
        "INSERT INTO release_provenance(instance_id,event_type,download_id,series_id,"
        "idempotency_key,received_at) VALUES ('sonarr-anime','Grab','P1',77,'gp1',?)",
        (utcnow(),))
    assert len(runner.pending_downloads(ctx)) == 1
    _reject(ctx, "p1")
    assert runner.pending_downloads(ctx) == []

    # live_active_downloads: ook uit de clientwachtrij
    from mediaguard.downloads import live

    async def clients(_ctx):
        return ([{"download_id": "d1", "status": "downloading", "category": "tv"},
                 {"download_id": "D9", "status": "downloading", "category": "tv"}], [])

    monkeypatch.setattr(live, "client_downloads", clients)
    monkeypatch.setattr("mediaguard.downloads.janitor.managed_categories",
                        lambda _c, _s: set())
    assert asyncio.run(runner.live_active_downloads(ctx)) == 1


# -- 4. wanted/stuck.py: eerst juiste aflevering, anders blocklist ---------------------------
def _bleach(ctx, *, title: str = BLEACH, scene: bool = True) -> FakeArr:
    fake = wire(ctx, "sonarr-anime", FakeArr("sonarr"))
    series = make_series(50, "Bleach", 74796, series_type="anime", seasons={1: True, 17: True})
    eps = [{"id": 5001, "seriesId": 50, "seasonNumber": 1, "episodeNumber": 1,
            "absoluteEpisodeNumber": 1},
           {"id": 5217, "seriesId": 50, "seasonNumber": 2, "episodeNumber": 17,
            "absoluteEpisodeNumber": 37},
           {"id": 5137, "seriesId": 50, "seasonNumber": 17, "episodeNumber": 37,
            "absoluteEpisodeNumber": 403}]
    if scene:
        eps[2] |= {"sceneSeasonNumber": 1, "sceneEpisodeNumber": 37}
    fake.add_series(series, eps)
    message = "MediaGuard: Download is gegrabd voor S02E17 [IDENTITY_MISMATCH]"
    fake.queue = [{"id": 31, "downloadId": DID, "title": title, "status": "completed",
                   "trackedDownloadState": "importPending", "trackedDownloadStatus": "warning",
                   "seriesId": 50, "episodeId": 5217, "series": series,
                   "statusMessages": [{"title": title, "messages": [message]}]}]
    fake.manual_import = [{
        "path": f"/downloads/complete/tv/{title}/{title}.mkv", "series": {"id": 50},
        "episodes": [{"id": 5217}], "quality": {"quality": {"id": 3}}, "languages": [],
        "releaseGroup": "GRP", "rejections": [{"reason": message},
                                              {"reason": "Invalid season or episode"}]}]

    def on_command(cmd: dict) -> None:
        if cmd["name"] == "ManualImport":
            fake.history.append({"id": len(fake.history) + 1, "downloadId": DID,
                                 "eventType": "downloadFolderImported", "date": iso()})

    fake.on_command = on_command
    _reject(ctx, DID)
    return fake


def _age_stuck(ctx, hours: float, naive: bool = False) -> None:
    at = datetime.now(UTC) - timedelta(hours=hours)
    text = at.replace(tzinfo=None).isoformat(timespec="seconds") if naive else \
        at.isoformat(timespec="seconds")
    ctx.db.execute("UPDATE stuck_import_actions SET first_seen_at=?", (text,))


def test_standaard_wachttijden_6_uur_vastgelopen_en_2_uur_geblokkeerd(ctx):
    d = ctx.registry.get_def("imports.stuck_after_hours")
    assert (d.default, d.minimum, d.maximum) == (6, 1, 168)
    b = ctx.registry.get_def("imports.blocked_after_hours")
    assert (b.default, b.minimum, b.maximum) == (2, 1, 168)
    assert b.label_nl == "Wachttijd geblokkeerde import (uur)"
    assert b.label_en == "Blocked import grace period (hours)"


async def test_anime_mismatch_wordt_via_scene_nummering_op_juiste_aflevering_geimporteerd(
        b1ctx):  # noqa: F811
    ctx = b1ctx
    fake = _bleach(ctx)
    first = await stuck.check_instance(ctx, "sonarr-anime")
    assert first == {"checked": 1, "fixed": 0, "retargeted": 0}  # binnen de wachttijd
    _age_stuck(ctx, 1.9)
    assert (await stuck.check_instance(ctx, "sonarr-anime"))["retargeted"] == 0
    _age_stuck(ctx, 2.1, naive=True)  # tijd zonder zone: veilig als UTC gelezen
    res = await stuck.check_instance(ctx, "sonarr-anime")
    assert res["retargeted"] == 1 and res["fixed"] == 0
    imports = [c for c in fake.commands.values() if c["name"] == "ManualImport"]
    assert len(imports) == 1
    assert imports[0]["body"]["files"][0]["episodeIds"] == [5137]  # S17E37, niet S02E17
    assert imports[0]["body"]["files"][0]["downloadId"] == DID
    row = ctx.db.fetch_one("SELECT action, detail FROM stuck_import_actions")
    assert row["action"] == "retargeted_import" and "S17E37" in row["detail"]
    assert "zekerheid 85" in row["detail"]
    assert not fake.calls_to("DELETE", "/api/v3/queue/31")  # niets weggegooid
    assert len(_notifications(ctx, "stuck-retarget|%")) == 1
    assert ctx.db.fetch_one("SELECT 1 AS x FROM audit_events WHERE "
                            "action='imports.stuck_retargeted_import'") is not None


@pytest.mark.parametrize("title,scene", [
    ("Naruto.Shippuden.S01E37.1080p.WEB.H264-GRP", True),  # andere serie
    ("BLEACH.S17E37.1080p.WEB.H264-GRP", False),  # alleen de naam: zekerheid < 80
])
async def test_onkoppelbare_mismatch_blocklist_weg_opnieuw_zoeken_en_een_melding(
        b1ctx, title, scene):  # noqa: F811
    from mediaguard.downloads.failures import refused_titles
    from mediaguard.hooks import service as hooks

    ctx = b1ctx
    fake = _bleach(ctx, title=title, scene=scene)
    await stuck.check_instance(ctx, "sonarr-anime")
    _age_stuck(ctx, 2.1)
    res = await stuck.check_instance(ctx, "sonarr-anime")
    assert res["fixed"] == 1 and res["retargeted"] == 0
    assert not [c for c in fake.commands.values() if c["name"] == "ManualImport"]
    deletes = fake.calls_to("DELETE", "/api/v3/queue/31")
    assert deletes and deletes[-1][2].get("blocklist") == "true"
    assert deletes[-1][2].get("removeFromClient") == "true"
    searches = [c["body"] for c in fake.commands.values() if c["name"] == "EpisodeSearch"]
    assert searches == [{"name": "EpisodeSearch", "episodeIds": [5217]}]
    assert title in refused_titles(ctx, "sonarr-anime")  # MediaGuard-blocklist
    verdict = hooks.pre_grab(ctx, "sonarr-anime", {"release": {"title": title}})
    assert verdict["decision"] == "reject" and verdict["reason_code"] == "RELEASE_REFUSED"
    row = ctx.db.fetch_one("SELECT action, detail FROM stuck_import_actions")
    assert row["action"] == "removed_blocklisted" and "opnieuw gezocht" in row["detail"]
    # volgende ronde: geen tweede melding of zoekopdracht
    fake.queue = []
    await stuck.check_instance(ctx, "sonarr-anime")
    assert len(_notifications(ctx, "stuck-import|%")) == 1
    assert len([c for c in fake.commands.values() if c["name"] == "EpisodeSearch"]) == 1


async def test_lege_wachtrij_reset_klok_niet_bij_blijvende_weigering(b1ctx):  # noqa: F811
    ctx = b1ctx
    fake = _bleach(ctx)
    await stuck.check_instance(ctx, "sonarr-anime")
    _age_stuck(ctx, 1)
    seen = ctx.db.fetch_one("SELECT first_seen_at FROM stuck_import_actions")["first_seen_at"]
    fake.queue = []  # tijdelijke lege poll
    await stuck.check_instance(ctx, "sonarr-anime")
    row = ctx.db.fetch_one("SELECT first_seen_at FROM stuck_import_actions")
    assert row is not None and row["first_seen_at"] == seen
    _reject(ctx, DID, code=None, decision="accept")  # weigering voorbij: vergeten
    await stuck.check_instance(ctx, "sonarr-anime")
    assert ctx.db.fetch_one("SELECT 1 AS x FROM stuck_import_actions") is None


async def test_mislukte_wachtrij_oproep_vergeet_niets(b1ctx):  # noqa: F811
    from mediaguard.arr.client import ArrError

    ctx = b1ctx
    fake = _bleach(ctx)
    await stuck.check_instance(ctx, "sonarr-anime")
    fake.fail_paths["/api/v3/queue"] = 500
    with pytest.raises(ArrError):
        await stuck.check_instance(ctx, "sonarr-anime")
    assert ctx.db.fetch_one("SELECT 1 AS x FROM stuck_import_actions") is not None


def test_janitor_ruimt_blijvend_geweigerde_download_op_na_unimported_days(
        b1ctx, tmp_path):  # noqa: F811
    ctx = b1ctx
    tv = tmp_path / "data" / "downloads" / "complete" / "tv"
    (tv / "bleach_rej").mkdir(parents=True)
    (tv / "bleach_rej" / "video.mkv").write_bytes(b"x")
    (tv / "fresh_rej").mkdir()
    (tv / "fresh_rej" / "video.mkv").write_bytes(b"x")
    old = ClientItem("sab", "nzb", "BLEACH_REJ", "bleach_rej", "tv", str(tv / "bleach_rej"),
                     active=False, completed_at=NOW - timedelta(days=8))
    fresh = ClientItem("sab", "nzb", "FRESH_REJ", "fresh_rej", "tv", str(tv / "fresh_rej"),
                       active=False, completed_at=NOW - timedelta(days=2))
    snap = J.Snapshot(roots=[Root(str(tv), "sab", "complete", "tv")],
                      library_roots=[str(tmp_path / "data" / "media")], items=[old, fresh],
                      managed={"tv"})
    p = J.plan(ctx, snap, NOW)
    assert p.actions == []  # zonder herstelpoging of weigering blijft alles staan
    assert not recovery.janitor_may_remove(ctx, "BLEACH_REJ")
    _reject(ctx, "bleach_rej")
    _reject(ctx, "fresh_rej")
    assert recovery.janitor_may_remove(ctx, "BLEACH_REJ")
    p = J.plan(ctx, snap, NOW)
    assert [a.path.name for a in p.actions if a.path] == ["bleach_rej"]  # pas na 7 dagen
    # ook een download die als vastgelopen is afgehandeld
    ctx.db.execute("DELETE FROM hook_decisions")
    ctx.db.execute("INSERT INTO stuck_import_actions(instance_id,queue_id,download_id,title,"
                   "reason,first_seen_at,action) VALUES ('sonarr-anime',1,'bleach_rej','t','r',"
                   "?,'removed_blocklisted')", (utcnow(),))
    assert recovery.janitor_may_remove(ctx, "BLEACH_REJ")


# -- 5. watchdog ---------------------------------------------------------------------------
def test_watchdog_een_melding_met_oorzaak_en_reset_bij_voortgang(ctx):
    d = ctx.registry.get_def("optimization.stall_watchdog_hours")
    assert (d.default, d.minimum, d.maximum, d.advanced) == (2, 1, 48, True)
    plan = _plan(ctx, planner.CONTINUOUS_ACTOR)
    _item(ctx, plan, "quality-upgrade")
    for n in range(4):
        ctx.db.execute("INSERT INTO stuck_import_actions(instance_id,queue_id,download_id,"
                       "title,reason,first_seen_at) VALUES ('sonarr-anime',?,?,'t','r',?)",
                       (n, f"s{n}", utcnow()))
    ctx.state_set(runner.waiting_key(plan), {"search": "max lopende downloads (continu)",
                                             "av1": None})
    assert runner.watchdog(ctx, plan, 1) is False  # eerste keer: klok start
    ctx.state_set(runner.progress_key(plan), {"at": _ago(hours=1), "notified": False})
    assert runner.watchdog(ctx, plan, 1) is False  # nog geen 2 uur
    ctx.state_set(runner.progress_key(plan), {"at": _ago(hours=3), "notified": False})
    assert runner.watchdog(ctx, plan, 1) is True
    assert runner.watchdog(ctx, plan, 1) is False  # precies één melding
    rows = _notifications(ctx, f"optimization-stall|{plan}")
    assert len(rows) == 1 and int(rows[0]["count"] or 1) == 1
    assert (f"Optimalisatieplan #{plan} verwerkt al 3 uur niets terwijl de AV1-wachtrij leeg "
            "is (wacht op downloads: 4 vast op import)") in rows[0]["body"]
    # voortgang wist de vlag; een nieuwe stilstand wordt weer gemeld
    runner.mark_progress(ctx, plan)
    assert runner.watchdog(ctx, plan, 1) is False
    ctx.state_set(runner.progress_key(plan), {"at": _ago(hours=3), "notified": False})
    assert runner.watchdog(ctx, plan, 1) is True
    # AV1-wachtrij niet leeg: geen melding
    runner.mark_progress(ctx, plan)
    ctx.state_set(runner.progress_key(plan), {"at": _ago(hours=3), "notified": False})
    ctx.db.execute("INSERT INTO encoding_jobs(status,lane,source_path,policy_json,created_at,"
                   "updated_at) VALUES ('running','gpu','/x.mkv','{}',?,?)", (utcnow(), utcnow()))
    assert runner.watchdog(ctx, plan, 1) is False
    # einde van het plan: vlag en klok weg
    runner.clear_progress(ctx, plan)
    assert ctx.state_get(runner.progress_key(plan)) is None


def test_voortgang_in_een_batch_zet_de_klok_terug(ctx, monkeypatch):
    plan = _plan(ctx)
    _item(ctx, plan, "verify")
    _item(ctx, plan, "verify", "/m/b.mkv")
    ctx.config.set("global", "", "optimization.batch_size", 1, "t")
    monkeypatch.setattr(runner, "in_window", lambda _ctx: True)
    ctx.state_set(runner.progress_key(plan), {"at": _ago(hours=5), "notified": True})
    asyncio.run(runner.run_batch(ctx, plan, "search"))
    prog = ctx.state_get(runner.progress_key(plan))
    assert prog["notified"] is False and prog["at"] >= _ago(minutes=1)


# -- 6. optimization.max_concurrent_encodes remt niets ---------------------------------------
def test_oude_encodergrens_begrenst_de_banen_niet(ctx, monkeypatch):
    ctx.config.set("global", "", "optimization.max_concurrent_encodes", 1, "t")
    ctx.config.set("global", "", "resources.encodes_gpu", 5, "t")
    ctx.config.set("global", "", "resources.encodes_cpu", 2, "t")
    ctx.config.set("global", "", "optimization.batch_size", 20, "t")
    assert lanes.LaneBudget.load(ctx, buffer=False).caps == {"cpu": 2, "gpu": 5}
    plan = _plan(ctx)
    ids = [_item(ctx, plan, "av1", f"/m/{i}.mkv") for i in range(9)]
    monkeypatch.setattr(runner, "in_window", lambda _ctx: True)
    monkeypatch.setattr(runner, "_base_limits", lambda _ctx, **_kw: {
        "active_encodes": 0, "staging_free_bytes": 10**15})
    calls: list[str] = []

    async def fake_submit(_ctx, **_kw):
        lane = "gpu" if len(calls) < 5 else "cpu"
        calls.append(lane)
        return {"id": len(calls), "status": "submitted", "lane": lane}

    monkeypatch.setattr(runner.enc, "submit", fake_submit)
    res = asyncio.run(runner.run_batch(ctx, plan, "av1"))
    assert calls.count("gpu") == 5 and calls.count("cpu") == 2  # 5 GPU + 2 CPU volledig
    assert [_status(ctx, i) for i in ids].count("encode_submitted") == 7
    assert "max gelijktijdige encodes bereikt" in res["deferred"]
    # de oude sleutel wordt in de encoderketen nergens gelezen
    from mediaguard.encoding import autopilot, resources

    for mod in (runner, lanes, autopilot, resources, opt_api):
        assert "max_concurrent_encodes" not in inspect.getsource(mod)
    help_text = ctx.registry.get_def("optimization.max_concurrent_encodes").help_nl
    assert "resources.encodes_gpu" in help_text and "resources.encodes_cpu" in help_text



# -- 1.4.8 A: live downloadteller (Sonarr/Radarr + clients), geen verouderde grab-administratie
def _live_setup(ctx, monkeypatch, *, clients=None, client_errors=None) -> FakeArr:
    from mediaguard.downloads import live

    fake = wire(ctx, "sonarr-anime", FakeArr("sonarr"))
    fake.queue = [{"id": 70 + n, "downloadId": f"LIVE{n}", "title": f"Show.S01E0{n}",
                   "status": "downloading", "trackedDownloadState": "downloading",
                   "protocol": "usenet", "episodeId": 900 + n, "seriesId": 12,
                   "size": 4000, "sizeleft": 1000 * (n + 1)} for n in range(2)]

    async def downloads(_ctx):
        return list(clients or []), list(client_errors or [])

    monkeypatch.setattr(live, "client_downloads", downloads)
    monkeypatch.setattr("mediaguard.downloads.janitor.managed_categories", lambda _c, _s: set())
    monkeypatch.setattr(runner, "_staging_free", lambda _c: 10**15)
    monkeypatch.setattr(runner, "free_bytes", lambda _p: 10**15)
    monkeypatch.setattr(runner, "CONTINUOUS_SEARCHES_PER_MIN", 100)
    ctx.config.set("global", "", "optimization.max_active_downloads", 3, "t")
    ctx.config.set("global", "", "optimization.staging_reserve_gb", 0, "t")
    ctx.config.set("global", "", "library.write_enabled", True, "t")
    return fake


def _stale_admin(ctx, plan: int, n: int = 10) -> None:
    """10 oude grabs (release_provenance + search_sent) die buiten MediaGuard om al zijn
    geïmporteerd of verwijderd: de eigen administratie weet dat niet."""
    for i in range(n):
        _grab(ctx, f"OLD{i}")
        _item(ctx, plan, "quality-upgrade", f"/m/old{i}.mkv", status="search_sent",
              started_at=_ago(minutes=30), context={"series_id": 12, "episode_ids": [100 + i]},
              provider=f"old{i}")


async def test_a_live_wachtrij_leidend_na_handmatige_import_of_verwijdering(
        b1ctx, monkeypatch):  # noqa: F811
    ctx = b1ctx
    fake = _live_setup(ctx, monkeypatch)
    plan = _plan(ctx, planner.CONTINUOUS_ACTOR)
    _stale_admin(ctx, plan)
    new = _item(ctx, plan, "quality-upgrade", "/m/new.mkv",
                context={"series_id": 99, "episode_ids": [77]}, provider="77")
    assert len(runner.pending_downloads(ctx)) == 10  # eigen administratie: verouderd
    assert runner.active_downloads(ctx) == 10
    assert await runner.running_downloads(ctx) == [1000, 2000]  # live: 2, met openstaande bytes
    res = await runner.run_batch(ctx, plan, "search")
    assert res["processed"] == 1 and _status(ctx, new) == "search_sent"
    assert [c for c in fake.commands.values() if c["name"] == "EpisodeSearch"]
    limits = runner.limits_state(ctx, plan)
    assert limits["active_downloads"] == 2
    text = runner.waiting_nl("max lopende downloads (continu)", ctx)
    assert "er lopen al 2 downloads" in text and "10 downloads" not in text
    # handmatige (niet-continue) plannen: zelfde live meting
    assert await runner.live_active_downloads(ctx) == 3  # 2 live + net verstuurde zoekopdracht


async def test_a_burst_alleen_binnen_het_grabvenster(b1ctx, monkeypatch):  # noqa: F811
    ctx = b1ctx
    fake = _live_setup(ctx, monkeypatch)
    plan = _plan(ctx, planner.CONTINUOUS_ACTOR)
    first = _item(ctx, plan, "quality-upgrade", "/m/a.mkv",
                  context={"series_id": 99, "episode_ids": [77]}, provider="77")
    second = _item(ctx, plan, "quality-upgrade", "/m/b.mkv",
                   context={"series_id": 98, "episode_ids": [78]}, provider="78")
    res = await runner.run_batch(ctx, plan, "search")
    # 2 live + 1 net gezocht = 3 = grens: de tweede wacht (geen blinde golf vóór de grabs)
    assert _status(ctx, first) == "search_sent" and _status(ctx, second) == "planned"
    assert "max lopende downloads (continu)" in res["deferred"]
    assert len(await runner.running_downloads(ctx)) == 3
    # de grab staat nu in de wachtrij: hij telt één keer (live), niet dubbel
    fake.queue.append({"id": 80, "downloadId": "LIVE77", "title": "t", "status": "downloading",
                       "trackedDownloadState": "downloading", "episodeId": 77, "seriesId": 99,
                       "sizeleft": 5})
    assert len(await runner.running_downloads(ctx)) == 3
    # buiten MediaGuard om geïmporteerd/verwijderd: alleen nog de echte wachtrij
    fake.queue = [q for q in fake.queue if q["id"] != 80]
    ctx.db.execute("UPDATE optimization_items SET started_at=? WHERE id=?",
                   (_ago(minutes=runner.GRAB_WAIT_MIN + 1), first))
    assert len(await runner.running_downloads(ctx)) == 2
    await runner.run_batch(ctx, plan, "search")
    assert _status(ctx, second) == "search_sent"


async def test_a_geblokkeerde_imports_tellen_niet_en_fallback_zonder_live_bron(
        b1ctx, monkeypatch):  # noqa: F811
    ctx = b1ctx
    fake = _live_setup(ctx, monkeypatch, clients=[
        {"download_id": "live0", "status": "downloading", "protocol": "usenet",
         "category": "tv", "size_left": 7}])
    _reject(ctx, "LIVE1")  # IDENTITY_MISMATCH: loopt niet meer
    # LIVE0 komt uit de client (actueler), LIVE1 is geblokkeerd
    assert await runner.running_downloads(ctx) == [7]
    # alle Sonarr/Radarr en clients onbereikbaar: terugval op de eigen administratie
    from mediaguard.downloads import live

    async def unreachable(_ctx):
        return [], [{"client": "qbit", "error": "weg"}]

    fake.fail_paths["/api/v3/queue"] = 500
    monkeypatch.setattr(live, "client_downloads", unreachable)
    assert await runner.running_downloads(ctx) is None
    plan = _plan(ctx, planner.CONTINUOUS_ACTOR)
    _stale_admin(ctx, plan, 3)
    new = _item(ctx, plan, "quality-upgrade", "/m/new.mkv",
                context={"series_id": 99, "episode_ids": [77]}, provider="77")
    res = await runner.run_batch(ctx, plan, "search")
    assert _status(ctx, new) == "planned" and "max lopende downloads (continu)" in res["deferred"]
    assert runner.live_count(ctx) is None


# -- 1.4.8 B: dode 0%-torrents zonder seeders ------------------------------------------------
DEAD = "DEADHASH0001"
STARGIRL = "Stargirl.S01E01.2160p.WEB-DL.DDP5.1.H.265-GRP"


def _torrent(did: str, *, hours: float, seeds: int = 0, progress: float = 0.0,
             complete: int | None = 0, state: str = "stalledDL") -> dict:
    return {"download_id": did, "client": "qBittorrent", "protocol": "torrent",
            "release": STARGIRL if did == DEAD else did, "category": "tv",
            "status": "stalled" if state == "stalledDL" else "downloading", "state": state,
            "progress": progress, "size": 9000, "size_left": int(9000 * (1 - progress / 100)),
            "num_seeds": seeds, "num_complete": complete, "dlspeed": 0,
            "added_on": int((datetime.now(UTC) - timedelta(hours=hours)).timestamp())}


def test_b_dode_torrent_herkenning():
    from mediaguard.downloads import live

    now = datetime.now(UTC)
    assert live.dead_torrent(_torrent(DEAD, hours=7))
    # H1: nooit op de eerste waarneming, ook niet met een oude added_on
    assert not live.expired_dead(_torrent(DEAD, hours=7), 6, None)
    assert not live.expired_dead(_torrent(DEAD, hours=7), 6, now)
    assert not live.expired_dead(_torrent(DEAD, hours=7), 6, now - timedelta(minutes=59))
    assert live.expired_dead(_torrent(DEAD, hours=7), 6, now - timedelta(hours=1))
    assert not live.expired_dead(_torrent(DEAD, hours=5), 6, now - timedelta(hours=1))
    # added_on in de toekomst (klok van de client): telt niet, eigen waarneming beslist
    assert not live.expired_dead(_torrent(DEAD, hours=-3), 6, now - timedelta(hours=2))
    assert live.expired_dead(_torrent(DEAD, hours=-3), 6, now - timedelta(hours=6, minutes=1))
    assert not live.dead_torrent(_torrent(DEAD, hours=7, seeds=2))
    assert not live.dead_torrent(_torrent(DEAD, hours=7, progress=12.5))
    assert not live.dead_torrent(_torrent(DEAD, hours=7, complete=1))
    assert not live.dead_torrent({**_torrent(DEAD, hours=7), "dlspeed": 10})
    assert not live.dead_torrent({**_torrent(DEAD, hours=7), "protocol": "usenet"})
    assert not live.dead_torrent({**_torrent(DEAD, hours=7), "num_seeds": None})
    # zonder num_complete alleen bij een vastgelopen qBittorrent-toestand
    assert live.dead_torrent(_torrent(DEAD, hours=7, complete=None, state="metaDL"))
    assert not live.dead_torrent({**_torrent(DEAD, hours=7, complete=None),
                                  "state": "downloading"})
    # zonder added_on: vanaf het eerste moment gezien
    old = {**_torrent(DEAD, hours=7), "added_on": None}
    assert not live.expired_dead(old, 6, None)
    assert not live.expired_dead(old, 6, now - timedelta(hours=5))
    assert live.expired_dead(old, 6, now - timedelta(hours=6, minutes=1))
    # niet meer dood (seeds terug): nooit verlopen, hoe oud de rij ook is
    assert not live.expired_dead(_torrent(DEAD, hours=7, seeds=1), 6, now - timedelta(hours=9))


def test_b_qbit_levert_zwermvelden(b1ctx):  # noqa: F811
    import httpx

    from mediaguard.downloads import live

    class DC:
        name, host, port, use_ssl, url_base, username = "qb", "qb", 8080, False, "", ""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[{
            "hash": "abc", "name": "n", "category": "tv", "state": "stalledDL",
            "progress": 0, "size": 10, "amount_left": 10, "eta": 8640000, "num_seeds": 0,
            "num_complete": 0, "dlspeed": 0, "added_on": 1700000000}])

    b1ctx.services["live_download_transport"] = httpx.MockTransport(handler)
    [row] = asyncio.run(live._qbit(b1ctx, DC()))
    assert (row["state"], row["num_seeds"], row["num_complete"], row["dlspeed"],
            row["added_on"]) == ("stalledDL", 0, 0, 0, 1700000000)
    assert row["status"] == "stalled" and row["download_id"] == "ABC"  # bestaande velden
    assert live.dead_torrent(row)


def _dead_setup(ctx, monkeypatch, hours: float) -> FakeArr:
    from mediaguard.downloads import live

    fake = wire(ctx, "sonarr-series", FakeArr("sonarr"))
    fake.queue = [{"id": 41, "downloadId": DEAD, "title": STARGIRL, "status": "warning",
                   "trackedDownloadState": "downloading", "trackedDownloadStatus": "warning",
                   "protocol": "torrent", "seriesId": 60, "episodeId": 6001, "size": 9000,
                   "sizeleft": 9000}]
    items = [_torrent(DEAD, hours=hours), _torrent("OKHASH", hours=1, seeds=8, progress=40.0,
                                                   state="downloading")]

    async def downloads(_ctx):
        return items, []

    monkeypatch.setattr(live, "client_downloads", downloads)
    monkeypatch.setattr("mediaguard.downloads.janitor.managed_categories", lambda _c, _s: set())
    return fake


async def test_b_dode_torrent_telt_niet_en_wordt_vervangen_met_usenet_voorrang(
        b1ctx, monkeypatch):  # noqa: F811
    from mediaguard.downloads.failures import refused_titles
    from mediaguard.hooks import service as hooks

    ctx = b1ctx
    assert ctx.registry.get_def("imports.stuck_after_hours").default == 6
    assert ctx.registry.get_def("imports.blocked_after_hours").default == 2
    fake = _dead_setup(ctx, monkeypatch, hours=5)
    assert await runner.live_active_downloads(ctx) == 2  # binnen 6 uur: loopt nog
    assert await stuck.check_instance(ctx, "sonarr-series") == {
        "checked": 1, "fixed": 0, "retargeted": 0}
    assert stuck.blocked_download_ids(ctx) == set()  # geen blokkade vóór de wachttijd
    fake = _dead_setup(ctx, monkeypatch, hours=7)  # al 7 uur op 0% zonder seeders
    _age_stuck(ctx, 1)  # MediaGuard zag hem al een uur geleden dood (vorige controle)
    assert await runner.live_active_downloads(ctx) == 1  # bezet geen plek meer
    res = await stuck.check_instance(ctx, "sonarr-series")
    assert res["replaced_no_seeders"] == 1
    [delete] = fake.calls_to("DELETE", "/api/v3/queue/41")
    assert (delete[2].get("removeFromClient"), delete[2].get("blocklist"),
            delete[2].get("skipRedownload")) == ("true", "true", "true")
    searches = [c["body"] for c in fake.commands.values() if c["name"] == "EpisodeSearch"]
    assert searches == [{"name": "EpisodeSearch", "episodeIds": [6001]}]
    assert STARGIRL in refused_titles(ctx, "sonarr-series")
    row = ctx.db.fetch_one("SELECT action, detail FROM stuck_import_actions")
    assert row["action"] == "replaced_no_seeders" and "opnieuw gezocht" in row["detail"]
    assert len(_notifications(ctx, "stuck-noseed|%")) == 1
    assert ctx.db.fetch_one("SELECT 1 AS x FROM audit_events WHERE "
                            "action='imports.stuck_replaced_no_seeders'") is not None
    # volgende ronde: geen tweede zoekopdracht of melding
    await stuck.check_instance(ctx, "sonarr-series")
    assert len([c for c in fake.commands.values() if c["name"] == "EpisodeSearch"]) == 1
    assert len(_notifications(ctx, "stuck-noseed|%")) == 1
    # pre-grab: Usenet eerst, torrent zonder seeders geweigerd
    body = {"series": {"id": 60, "title": "Stargirl", "series_type": "standard"},
            "episodes": [{"id": 6001, "season_number": 1, "episode_number": 1}]}
    rel = {"title": "Stargirl.S01E01.2160p.WEB-DL.DDP5.1.H.265-OTHER", "size": 9 * 1024**3}
    nzb = hooks.pre_grab(ctx, "sonarr-series", {**body, "release": {**rel, "protocol": "usenet"}})
    dead = hooks.pre_grab(ctx, "sonarr-series", {**body, "release": {
        **rel, "title": rel["title"] + "2", "protocol": "torrent", "seeders": 0}})
    seeded = hooks.pre_grab(ctx, "sonarr-series", {**body, "release": {
        **rel, "title": rel["title"] + "3", "protocol": "torrent", "seeders": 30}})
    assert nzb["decision"] == "accept" and nzb["reason_code"] == "USENET_PREFERENCE"
    assert dead["decision"] == "reject" and dead["reason_code"] == "NO_SEEDERS"
    assert seeded["decision"] == "accept"
    assert nzb["score_adjustment"] > seeded["score_adjustment"]
    # ander item: geen voorkeur
    other = hooks.pre_grab(ctx, "sonarr-series", {
        **body, "episodes": [{"id": 6002, "season_number": 1, "episode_number": 2}],
        "release": {**rel, "title": "Stargirl.S01E02.2160p.WEB-DL-GRP", "protocol": "torrent",
                    "seeders": 0}})
    assert other["reason_code"] != "NO_SEEDERS"


async def test_b_dode_torrent_alleen_in_qbittorrent_veilig_weg(b1ctx, monkeypatch):  # noqa: F811
    ctx = b1ctx
    fake = _dead_setup(ctx, monkeypatch, hours=8)
    fake.queue = []  # Sonarr kent hem niet meer, qBittorrent wel
    ctx.db.execute(
        "INSERT INTO release_provenance(instance_id,event_type,download_id,series_id,"
        "episodes_json,idempotency_key,received_at) VALUES ('sonarr-series','Grab',?,60,?,"
        "'g-dead',?)", (DEAD.lower(), dumps([{"id": 6001, "season_number": 1,
                                               "episode_number": 1}]), _ago(hours=8)))
    removed: list[str] = []

    class Qbit:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return None

        async def remove(self, torrent_hash: str) -> None:
            removed.append(torrent_hash)

    async def qbit_for(_ctx, name):
        assert name == "qBittorrent"
        return Qbit()

    monkeypatch.setattr(stuck, "_qbit_for", qbit_for)
    first = await stuck.check_instance(ctx, "sonarr-series")
    assert "replaced_no_seeders" not in first and removed == []  # eerste waarneming
    _age_stuck(ctx, 1.5)
    res = await stuck.check_instance(ctx, "sonarr-series")
    assert res["replaced_no_seeders"] == 1 and removed == [DEAD]
    assert not fake.calls_to("DELETE", "/api/v3/queue")
    assert [c["body"]["episodeIds"] for c in fake.commands.values()
            if c["name"] == "EpisodeSearch"] == [[6001]]
    # een andere instantie zonder eigen grab laat hem staan
    wire(ctx, "sonarr-anime", FakeArr("sonarr"))
    assert "replaced_no_seeders" not in await stuck.check_instance(ctx, "sonarr-anime")


async def test_b_h1_oude_added_on_eerste_waarneming_nooit_weg(b1ctx, monkeypatch):  # noqa: F811
    """N4 H1: torrent met added_on 7 uur geleden (wachtrij, herstart, tracker-hik) wordt bij
    de eerste waarneming niet weggehaald of geblokkeerd en telt nog als lopend. Pas na een
    tweede waarneming (≥ 1 uur later, nog steeds 0 seeds/0 complete/0%) wel vervangen."""
    from mediaguard.downloads.failures import refused_titles

    ctx = b1ctx
    fake = _dead_setup(ctx, monkeypatch, hours=7)
    assert await runner.live_active_downloads(ctx) == 2  # nog niet bevestigd dood: telt mee
    res = await stuck.check_instance(ctx, "sonarr-series")
    assert "replaced_no_seeders" not in res and res["checked"] == 1
    assert not fake.calls_to("DELETE", "/api/v3/queue/41")
    assert STARGIRL not in refused_titles(ctx, "sonarr-series")
    assert not [c for c in fake.commands.values() if c["name"] == "EpisodeSearch"]
    assert await runner.live_active_downloads(ctx) == 2
    # 40 minuten later: nog te kort waargenomen
    _age_stuck(ctx, 40 / 60)
    assert "replaced_no_seeders" not in await stuck.check_instance(ctx, "sonarr-series")
    assert await runner.live_active_downloads(ctx) == 2
    # tussendoor seeds terug: de trackingrij gaat weg, een latere hik begint weer op 0
    fake = _dead_setup(ctx, monkeypatch, hours=7)
    from mediaguard.downloads import live

    async def alive(_ctx):
        return [_torrent(DEAD, hours=7, seeds=3, state="downloading")], []

    monkeypatch.setattr(live, "client_downloads", alive)
    await stuck.check_instance(ctx, "sonarr-series")
    assert ctx.db.fetch_one("SELECT COUNT(*) AS n FROM stuck_import_actions")["n"] == 0
    fake = _dead_setup(ctx, monkeypatch, hours=7)
    assert "replaced_no_seeders" not in await stuck.check_instance(ctx, "sonarr-series")
    assert not fake.calls_to("DELETE", "/api/v3/queue/41")
    # tweede waarneming ruim een uur later, nog steeds dood: nu wel vervangen
    _age_stuck(ctx, 1.2)
    assert await runner.live_active_downloads(ctx) == 1
    res = await stuck.check_instance(ctx, "sonarr-series")
    assert res["replaced_no_seeders"] == 1
    assert len(fake.calls_to("DELETE", "/api/v3/queue/41")) == 1
    assert STARGIRL in refused_titles(ctx, "sonarr-series")


async def test_m5_arr_weg_client_bereikbaar_zonder_items_telt_nul(b1ctx, monkeypatch):  # noqa: F811
    """Sonarr/Radarr onbereikbaar, downloadclient wel (0 items): 0 lopende downloads, geen
    terugval op de verouderde grab-administratie."""
    from types import SimpleNamespace

    ctx = b1ctx
    fake = _live_setup(ctx, monkeypatch)
    fake.fail_paths["/api/v3/queue"] = 500
    cfg = SimpleNamespace(download_clients=[SimpleNamespace(enabled=True, name="qb")])
    monkeypatch.setattr("mediaguard.provisioning.store.load", lambda _ctx: cfg)
    plan = _plan(ctx, planner.CONTINUOUS_ACTOR)
    _stale_admin(ctx, plan)
    assert runner.active_downloads(ctx, hours=6) == 10  # de terugval zou 10 zeggen
    assert await runner.running_downloads(ctx) == []
    assert await runner.live_active_downloads(ctx) == 0
    assert runner.live_count(ctx) == 0
    # client geeft een fout: dan pas de terugval
    from mediaguard.downloads import live

    async def broken(_ctx):
        return [], [{"client": "qb", "error": "weg"}]

    monkeypatch.setattr(live, "client_downloads", broken)
    assert await runner.running_downloads(ctx) is None
    assert await runner.live_active_downloads(ctx) == 10


async def test_b_geblokkeerde_import_2_uur_andere_vastloper_6_uur(b1ctx):  # noqa: F811
    ctx = b1ctx
    fake = _bleach(ctx, title="Naruto.Shippuden.S01E37.1080p.WEB.H264-GRP")
    fake.queue[0]["trackedDownloadState"] = "importFailed"  # geen geblokkeerde import
    fake.queue[0]["statusMessages"] = [{"messages": ["Kan niet uitpakken"]}]
    ctx.db.execute("DELETE FROM hook_decisions")
    await stuck.check_instance(ctx, "sonarr-anime")
    _age_stuck(ctx, 3)
    assert (await stuck.check_instance(ctx, "sonarr-anime"))["fixed"] == 0  # < 6 uur
    _age_stuck(ctx, 6.1)
    assert (await stuck.check_instance(ctx, "sonarr-anime"))["fixed"] == 1


# -- 1.4.8 C: Bleach TYBW, afleveringstitel + nummer ----------------------------------------
TYBW = "BLEACH.Thousand.Year.Blood.War.S01E37.SHADOWS.GONE.1080p.WEB-DL"
WRATH = "BLEACH.Thousand.Year.Blood.War.S01E05.WRATH.AS.A.LIGHTNING.1080p"


def _tybw(ctx, grabbed: dict) -> dict:
    ctx.config.set("global", "", "hooks.preimport_defer_on_uncertain", True, "t")
    ctx.db.execute(
        "INSERT INTO lib_episodes(instance_id,provider_id,series_provider_id,season_number,"
        "episode_number,absolute_episode_number,title,synced_at) VALUES "
        "('sonarr-series',5137,50,17,37,403,'SHADOWS GONE',?)", (utcnow(),))
    ctx.db.execute(
        "INSERT INTO release_provenance(instance_id,event_type,download_id,series_id,"
        "episodes_json,release_title,idempotency_key,received_at) VALUES "
        "('sonarr-series','Grab','TYBW1',50,?,'x','g-tybw',?)", (dumps([grabbed]), utcnow()))
    return {"series": {"id": 50, "tvdb_id": 74796, "title": "Bleach",
                       "series_type": "standard"},
            "episodes": [{"id": 5137, "season_number": 17, "episode_number": 37,
                          "absolute_episode_number": 403}],
            "download_id": "TYBW1"}


@pytest.mark.parametrize("grabbed", [
    {"season_number": 2, "episode_number": 17},
    {"season_number": 1, "episode_number": 37},
    {"season_number": 2, "episode_number": 17, "absolute_episode_number": 37},
])
def test_c_tybw_titel_en_nummer_geen_identity_mismatch(b1ctx, grabbed):  # noqa: F811
    from mediaguard.hooks import service as hooks
    from mediaguard.identity import service as identity

    ctx = b1ctx
    body = _tybw(ctx, grabbed)
    res = hooks._pre_import(ctx, "sonarr-series", {
        **body, "path": f"/downloads/complete/tv/{TYBW}/{TYBW}.mkv", "release_title": TYBW})
    assert res["decision"] == "accept", res
    latest = identity.latest(ctx, "sonarr-series", "episode_file", "5137")
    assert latest["status"] in ("verified", "probable")
    ev = {e["source"]: e for e in latest["evidence"]}
    assert ev["episode_title_number"]["relation"] == "supports"
    assert ev["episode_title_number"]["weight"] == 85
    assert "SHADOWS GONE" in ev["episode_title_number"]["detail_nl"]
    assert ev["download_history"]["relation"] == "neutral"


def test_c_andere_titel_blijft_strikt_identity_mismatch(b1ctx):  # noqa: F811
    from mediaguard.hooks import service as hooks

    ctx = b1ctx
    body = _tybw(ctx, {"season_number": 1, "episode_number": 5})
    res = hooks._pre_import(ctx, "sonarr-series", {
        **body, "path": f"/downloads/complete/tv/{WRATH}/{WRATH}.mkv", "release_title": WRATH})
    assert res["decision"] == "reject" and res["reason_code"] == "IDENTITY_MISMATCH"


def test_c_engine_en_ranker_titel_nummer(b1ctx):  # noqa: F811
    from mediaguard.hooks import service as hooks
    from mediaguard.identity.engine import EpisodeRef, ref_match, title_number_match

    want = EpisodeRef(17, 37, 403, title="SHADOWS GONE")
    assert title_number_match(want, f"/x/{TYBW}.mkv", "Bleach")
    assert not title_number_match(want, f"{WRATH}.mkv", "Bleach")
    assert not title_number_match(want, "BLEACH.S01E12.SHADOWS.GONE.1080p", "Bleach")  # nummer
    assert not title_number_match(EpisodeRef(1, 5, title="Episode 5"), "Show.S01E05.Episode.5")
    assert not title_number_match(EpisodeRef(1, 1, title="Bleach"), "Bleach.S01E01", "Bleach")
    assert title_number_match(EpisodeRef(1, 9, title="Homecoming"), "Show.S01E09.Homecoming")
    # scene-nummering telt als dezelfde aflevering
    scene = EpisodeRef(17, 37, 403, scene_season=1, scene_episode=37)
    assert ref_match(scene, EpisodeRef(1, 37)) is True
    assert ref_match(EpisodeRef(17, 37, 403, scene_absolute=37), EpisodeRef(absolute=37)) is True
    assert EpisodeRef.from_dict({"seasonNumber": 17, "episodeNumber": 37, "title": "X",
                                 "sceneSeasonNumber": 1, "sceneEpisodeNumber": 37,
                                 "sceneAbsoluteEpisodeNumber": 403}) == EpisodeRef(17, 37)
    # pre-grab (geen anime): titel + nummer = geen IDENTITY_MISMATCH, andere titel wel
    ctx = b1ctx
    body = _tybw(ctx, {"season_number": 2, "episode_number": 17})
    ok = hooks.pre_grab(ctx, "sonarr-series", {**body, "release": {"title": TYBW + "-GRP"}})
    bad = hooks.pre_grab(ctx, "sonarr-series", {**body, "release": {"title": WRATH + "-GRP"}})
    assert ok["reason_code"] != "IDENTITY_MISMATCH" and ok["decision"] == "accept", ok
    assert bad["decision"] == "reject" and bad["reason_code"] == "IDENTITY_MISMATCH"


# -- N4-herstel H2: strikt titelsegment, strikte nummerregel, veto van gebruiker en hash ---
HALLOWEEN_II = "Show.S02E05.Halloween.II.1080p.WEB-DL.H264-GRP"


def _halloween(ctx, *, absolute: bool = False) -> dict:
    """Serie 70: S01E05 'Halloween' en S02E05 'Halloween II'; de download is gegrabd voor
    S02E05, Sonarr wil hem als S01E05 importeren."""
    rows = [(7105, 1, 5, 5, "Halloween"), (7205, 2, 5, 30, "Halloween II"),
            (7107, 1, 7, 7, "Sweet Revenge"), (7407, 4, 7, 52, "Sweet Revenge Returns")]
    for pid, season, ep, abs_, title in rows:
        ctx.db.execute(
            "INSERT INTO lib_episodes(instance_id,provider_id,series_provider_id,season_number,"
            "episode_number,absolute_episode_number,title,synced_at) VALUES "
            "('sonarr-series',?,70,?,?,?,?,?)",
            (pid, season, ep, abs_ if absolute else None, title, utcnow()))
    ctx.db.execute(
        "INSERT INTO release_provenance(instance_id,event_type,download_id,series_id,"
        "episodes_json,release_title,idempotency_key,received_at) VALUES "
        "('sonarr-series','Grab','HAL1',70,?,?,'g-hal',?)",
        (dumps([{"id": 7205, "season_number": 2, "episode_number": 5}]), HALLOWEEN_II,
         utcnow()))
    return {"series": {"id": 70, "tvdb_id": 7070, "title": "Show", "series_type": "standard"},
            "episodes": [{"id": 7105, "season_number": 1, "episode_number": 5}],
            "download_id": "HAL1"}


def test_h2_titelbotsingen_tussen_seizoenen_geen_titeltreffer():
    from mediaguard.identity.engine import EpisodeRef, title_number_match, title_segment

    assert title_segment("Show.S02E05.Halloween.II.1080p") == ["halloween", "ii"]
    assert not title_number_match(EpisodeRef(1, 5, title="Halloween"),
                                  "Show.S02E05.Halloween.II.1080p")
    assert not title_number_match(EpisodeRef(2, 7, title="Revenge"),
                                  "Show.S04E07.Sweet.Revenge.1080p")
    assert title_segment("Show.S01E05.1080p.Remastered.WEB-DL") == []
    assert not title_number_match(EpisodeRef(1, 5, title="Remastered"),
                                  "Show.S01E05.1080p.Remastered.WEB-DL")
    # ook als de serie absolute nummers heeft: een andere seizoensordening telt alleen bij
    # een titel van minstens 2 woorden, en niet als de genoemde aflevering die titel draagt
    assert not title_number_match(EpisodeRef(1, 5, 5, title="Halloween"),
                                  "Show.S02E05.Halloween.1080p")
    assert not title_number_match(
        EpisodeRef(1, 7, 7, title="Sweet Revenge"), "Show.S04E07.Sweet.Revenge.1080p",
        known_titles={(4, 7): "Sweet Revenge Returns"})
    # Bleach TYBW blijft een exacte treffer, ook in Sonarr- en fansub-naamgeving
    want = EpisodeRef(17, 37, absolute=403, title="SHADOWS GONE")
    for name in ("BLEACH.Thousand.Year.Blood.War.S01E37.SHADOWS.GONE.1080p.WEB-DL.mkv",
                 "Bleach - S17E37 - SHADOWS GONE WEBDL-1080p.mkv",
                 "[Grp] Bleach - 403 - Shadows Gone (1080p) [ABCD1234].mkv"):
        assert title_segment(name) == ["shadows", "gone"], name
        assert title_number_match(want, name, "Bleach"), name
    assert not title_number_match(want, "BLEACH.S01E37.SHADOWS.GONE.AGAIN.1080p", "Bleach")


@pytest.mark.parametrize("absolute", [False, True])
@pytest.mark.parametrize("name", [HALLOWEEN_II, "Show.S02E05.Halloween.1080p.WEB-DL-GRP"])
def test_h2_downloadhistorie_naar_andere_echte_aflevering_blijft_mismatch(
        b1ctx, name, absolute):  # noqa: F811
    from mediaguard.hooks import service as hooks
    from mediaguard.identity import service as identity

    ctx = b1ctx
    body = _halloween(ctx, absolute=absolute)
    res = hooks._pre_import(ctx, "sonarr-series", {
        **body, "path": f"/downloads/complete/tv/{name}/{name}.mkv", "release_title": name})
    assert res["decision"] == "reject" and res["reason_code"] == "IDENTITY_MISMATCH", res
    latest = identity.latest(ctx, "sonarr-series", "episode_file", "7105")
    assert latest["status"] == "mismatch"
    assert "episode_title_number" not in {e["source"] for e in latest["evidence"]}
    # pre-grab (ranker): zelfde striktheid
    grab = hooks.pre_grab(ctx, "sonarr-series", {**body, "release": {"title": HALLOWEEN_II}})
    assert grab["decision"] == "reject" and grab["reason_code"] == "IDENTITY_MISMATCH"


def test_h2_gebruikersafwijzing_en_hashconflict_winnen_van_titeltreffer(b1ctx):  # noqa: F811
    from mediaguard.hooks import service as hooks
    from mediaguard.identity.engine import EpisodeRef, Observation, resolve

    want = [EpisodeRef(17, 37, absolute=403, title="SHADOWS GONE")]
    path = f"/downloads/{TYBW}.mkv"
    base = resolve(want, Observation(path=path, series_title="Bleach"))
    assert "episode_title_number" in {e.source for e in base.evidence
                                      if e.relation == "supports"}
    rejected = resolve(want, Observation(path=path, series_title="Bleach", user_rejected=True))
    assert rejected.status == "mismatch" and not rejected.actionable
    hashed = resolve(want, Observation(path=path, series_title="Bleach",
                                       hash_episodes=[EpisodeRef(2, 17)]))
    assert hashed.status == "mismatch"
    assert hashed.actual == [EpisodeRef(2, 17)]
    # met grab-historie erbij (sterk ondersteunend, 85): nog steeds mismatch, nooit uncertain
    both = resolve(want, Observation(path=path, series_title="Bleach",
                                     grabbed_episodes=list(want),
                                     hash_episodes=[EpisodeRef(2, 17)]))
    assert both.status == "mismatch" and not both.actionable
    # in de hook (uitstel bij twijfel staat standaard uit): de afwijzing van de gebruiker
    # leidt nooit tot importeren
    ctx = b1ctx
    body = _tybw(ctx, {"season_number": 17, "episode_number": 37})
    ctx.config.set("global", "", "hooks.preimport_defer_on_uncertain", False, "t")
    ctx.db.execute(
        "INSERT INTO identity_results(instance_id,kind,provider_id,status,confidence,"
        "actionable,expected_json,actual_json,evidence_json,reason_nl,source,created_at) "
        "VALUES ('sonarr-series','episode_file','5137','mismatch',1,0,'[]','[]','[]','x',"
        "'user',?)", (utcnow(),))
    res = hooks._pre_import(ctx, "sonarr-series", {
        **body, "path": f"/downloads/complete/tv/{TYBW}/{TYBW}.mkv", "release_title": TYBW})
    assert res["decision"] != "accept", res


def test_h2_tybw_met_foute_historie_naar_andere_echte_aflevering_blijft_geaccepteerd(
        b1ctx):  # noqa: F811
    from mediaguard.hooks import service as hooks

    ctx = b1ctx
    body = _tybw(ctx, {"season_number": 2, "episode_number": 17})
    ctx.config.set("global", "", "hooks.preimport_defer_on_uncertain", False, "t")
    # S02E17 bestaat echt in de bibliotheek, met een heel andere titel
    ctx.db.execute(
        "INSERT INTO lib_episodes(instance_id,provider_id,series_provider_id,season_number,"
        "episode_number,absolute_episode_number,title,synced_at) VALUES "
        "('sonarr-series',5217,50,2,17,37,'Rukia Returns',?)", (utcnow(),))
    name = "BLEACH.Thousand.Year.Blood.War.S01E37.SHADOWS.GONE.1080p.WEB-DL.mkv"
    res = hooks._pre_import(ctx, "sonarr-series", {
        **body, "path": f"/downloads/complete/tv/{name}", "release_title": name[:-4]})
    assert res["decision"] == "accept", res


# -- N4-herstel M1: retarget-import toetst het audiobeleid met media_info en download-ID --
@pytest.mark.parametrize("media_info,ok", [
    ({"audioLanguages": "jpn", "subtitles": "eng"}, False),
    ({"audioLanguages": "dut/jpn"}, True),
    (None, False),  # niet te bepalen en verplicht: niet blind importeren
])
async def test_m1_retarget_toetst_audiobeleid(b1ctx, media_info, ok):  # noqa: F811
    ctx = b1ctx
    fake = _bleach(ctx)
    ctx.config.set("instance", "sonarr-anime", "audio.nl_audio_mode", "required", "t")
    # zelfde beleid als de gewone pre-import (afdwingen staat standaard uit)
    ctx.config.set("global", "", "hooks.preimport_enforce_audio", True, "t")
    if media_info is not None:
        fake.manual_import[0]["mediaInfo"] = media_info
    await stuck.check_instance(ctx, "sonarr-anime")
    _age_stuck(ctx, 2.1)
    res = await stuck.check_instance(ctx, "sonarr-anime")
    imports = [c for c in fake.commands.values() if c["name"] == "ManualImport"]
    check = ctx.db.fetch_one(
        "SELECT download_id, decision, reason_code FROM hook_decisions WHERE "
        "hook='pre_import' AND instance_id='sonarr-anime' ORDER BY id DESC LIMIT 1")
    assert check["download_id"] == DID  # de echte download-ID gaat mee
    if ok:
        assert res["retargeted"] == 1 and len(imports) == 1
        assert check["decision"] == "accept"
    else:
        assert res["retargeted"] == 0 and res["fixed"] == 1 and not imports
        assert (check["decision"], check["reason_code"]) == ("reject", "AUDIO_REQUIREMENT")
        row = ctx.db.fetch_one("SELECT action FROM stuck_import_actions")
        assert row["action"] == "removed_blocklisted"
        [note] = _notifications(ctx, "stuck-import|%")
        assert "Nederlandse audio" in str(note)


# -- N4-herstel M2: AV1-baan met alleen volle encoderbanen wacht zonder poging -------------
async def test_m2_av1_alleen_volle_banen_geeft_waiting_en_watchdog_herstelt_job(ctx):
    from mediaguard.encoding.autopilot import _remember_skip

    plan = _plan(ctx, planner.CONTINUOUS_ACTOR)
    _item(ctx, plan, "av1", "/m/vol.mkv")
    _remember_skip(ctx, "/m/vol.mkv", "LANE_FULL", "baan vol")
    job = opt_api._enqueue_track(ctx, plan, "av1", "t")
    jc = jobs.JobContext(job, "optimize.run_av1", {"plan_id": plan, "track": "av1"}, None,
                         None, ctx)
    with pytest.raises(jobs.Waiting) as exc:
        await opt_api._run_av1(jc)
    assert exc.value.delay_seconds == 60 and "alle AV1-banen zijn bezet" in str(exc.value)
    # de job is (bv. na 6 dagen RetryLater in een oude versie) gestorven: de watchdog van de
    # continue lus plant hem opnieuw in, zolang het plan loopt en AV1-werk heeft
    ctx.db.execute("UPDATE jobs SET status='failed' WHERE id=?", (job,))
    runner.watchdog_tick(ctx)
    again = ctx.db.fetch_dicts("SELECT id FROM jobs WHERE job_type='optimize.run_av1' AND "
                               "status='queued'")
    assert len(again) == 1 and again[0]["id"] != job
    runner.watchdog_tick(ctx)  # geen tweede
    assert ctx.db.fetch_one("SELECT COUNT(*) AS n FROM jobs WHERE job_type='optimize.run_av1' "
                            "AND status='queued'")["n"] == 1
    # gepauzeerd plan: niets opnieuw inplannen
    ctx.db.execute("UPDATE jobs SET status='cancelled'")
    ctx.db.execute("UPDATE optimization_plans SET status='paused' WHERE id=?", (plan,))
    runner.watchdog_tick(ctx)
    assert ctx.db.fetch_one("SELECT COUNT(*) AS n FROM jobs WHERE status='queued'")["n"] == 0

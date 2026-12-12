"""MG-146: plan-items volgen hun encode-job, vrijkomende plekken en een plan afsluiten."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from mediaguard.db import dumps
from mediaguard.encoding import lanes
from mediaguard.optimization import runner


def _plan(ctx, status="running") -> int:
    now = datetime.now(UTC).isoformat()
    return ctx.db.execute_insert(
        "INSERT INTO optimization_plans(status,created_at,updated_at) VALUES (?,?,?)",
        (status, now, now))


def _item(ctx, plan: int, status: str, job: int | None = None) -> int:
    return ctx.db.execute_insert(
        "INSERT INTO optimization_items(plan_id,priority,action,bucket,reason_nl,status,"
        "result_json) VALUES (?,?,?,?,?,?,?)",
        (plan, 1, "av1", "AV1", "t", status,
         dumps({"encoding_job_id": job}) if job is not None else None))


def _job(ctx, status: str, lane: str | None = "cpu", encoder_job_id: str | None = "7",
         age_min: int = 0) -> int:
    at = (datetime.now(UTC) - timedelta(minutes=age_min)).isoformat()
    return ctx.db.execute_insert(
        "INSERT INTO encoding_jobs(source_path,status,lane,encoder_job_id,policy_json,"
        "created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
        ("/x.mkv", status, lane, encoder_job_id, "{}", at, at))


def _status(ctx, item: int) -> str:
    return ctx.db.fetch_one("SELECT status FROM optimization_items WHERE id=?", (item,))[0]


def test_items_krijgen_de_eindtoestand_van_hun_job(ctx):
    plan = _plan(ctx)
    cases = {"committed": "encode_done", "rejected": "encode_rejected",
             "failed": "encode_failed", "skipped": "encode_skipped",
             "cancelled": "encode_cancelled", "running": "encode_submitted",
             "queued": "encode_submitted", "awaiting_commit": "encode_submitted"}
    ids = {st: _item(ctx, plan, "encode_submitted", _job(ctx, st)) for st in cases}
    weg = _item(ctx, plan, "encode_submitted", 999999)  # job bestaat niet meer
    assert runner.sync_items(ctx) == 6
    for st, verwacht in cases.items():
        assert _status(ctx, ids[st]) == verwacht, st
    assert _status(ctx, weg) == "encode_cancelled"
    assert runner.sync_items(ctx) == 0  # idempotent


def test_vastgelopen_job_zonder_encoder_geeft_zijn_baanplek_vrij(ctx):
    oud = _job(ctx, "submitted", encoder_job_id=None, age_min=120)
    nieuw = _job(ctx, "submitted", encoder_job_id=None, age_min=1)
    assert lanes.busy_by_lane(ctx)["cpu"] == 2
    runner.sync_items(ctx)
    st = {r["id"]: r["status"] for r in ctx.db.fetch_dicts("SELECT id,status FROM encoding_jobs")}
    assert st[oud] == "failed" and st[nieuw] == "submitted"
    assert lanes.busy_by_lane(ctx)["cpu"] == 1


def test_plan_afsluiten_stopt_alleen_geplande_items(client, ctx):
    plan = _plan(ctx)
    gepland = _item(ctx, plan, "planned")
    klaar = _item(ctx, plan, "encode_done", _job(ctx, "committed"))
    zoek = _item(ctx, plan, "search_sent")
    r = client.post(f"/api/v1/optimization/plans/{plan}/close")
    assert r.status_code == 200 and r.json()["closed_items"] == 1, r.text
    assert (_status(ctx, gepland), _status(ctx, klaar), _status(ctx, zoek)) == (
        "closed", "encode_done", "search_sent")
    assert ctx.db.fetch_one("SELECT status FROM optimization_plans WHERE id=?",
                            (plan,))[0] == "cancelled"
    assert client.post(f"/api/v1/optimization/plans/{plan}/close").status_code == 409
    assert client.post("/api/v1/optimization/plans/99999/close").status_code == 404


def test_engine_committed_zonder_core_transactie_telt_niet_als_vervangen(ctx, monkeypatch):
    """B2: net als _volg_engine: conflict_review, geen 'committed' (canary, AV1-lijsten)."""
    import asyncio

    from mediaguard.encoding import service

    class Engine:
        async def get_job(self, _eid):
            return {"status": "committed", "progress": 100}

    monkeypatch.setattr(service, "get_encoder_client", lambda _ctx: Engine())
    jid = _job(ctx, "queued")
    vooraf = ctx.db.fetch_one("SELECT COUNT(*) FROM encoding_jobs WHERE status='committed'")[0]
    res = asyncio.run(service.sync_job(ctx, jid))
    assert res["status"] == "conflict_review" and not res.get("transaction_id")
    assert "geen vervanging" in res["error"]
    assert ctx.db.fetch_one(
        "SELECT COUNT(*) FROM encoding_jobs WHERE status='committed'")[0] == vooraf
    assert ctx.db.fetch_one(
        "SELECT COUNT(*) FROM audit_events WHERE action='encoding.engine_afgesloten' "
        "AND target_id=?", (str(jid),))[0] == 1


async def test_afgesloten_item_blijft_afgesloten_tijdens_een_lopende_batch(ctx, monkeypatch):
    """K1: het slot-UPDATE van run_batch overschrijft geen intussen 'closed' item."""
    from mediaguard.db import dumps
    from mediaguard.optimization import runner

    plan = _plan(ctx)
    item = ctx.db.execute_insert(
        "INSERT INTO optimization_items(plan_id,priority,instance_id,media_kind,provider_id,"
        "title,path,size,action,bucket,reason_nl,est_bytes,est_saving_bytes,context_json,status)"
        " VALUES (?,5,'sonarr-anime','episode_file','1','t','/m/a.mkv',10,'av1','av1','r',0,0,?,"
        "'planned')", (plan, dumps({"series_id": 1})))
    ctx.config.set("global", "", "resources.encodes_gpu", 1, "t")
    monkeypatch.setattr(runner, "in_window", lambda _ctx: True)
    monkeypatch.setattr(runner, "_base_limits", lambda _ctx, **_kw: {
        "searches_last_hour": 0, "bytes_today": 0, "active_encodes": 0,
        "active_downloads": 0, "staging_free_bytes": 10**15})

    async def submit_en_sluit(_ctx, **kw):
        _ctx.db.execute("UPDATE optimization_items SET status='closed' WHERE id=?", (item,))
        return {"id": 9, "status": "queued", "lane": "gpu"}

    monkeypatch.setattr(runner.enc, "submit", submit_en_sluit)
    await runner.run_batch(ctx, plan)
    assert _status(ctx, item) == "closed"

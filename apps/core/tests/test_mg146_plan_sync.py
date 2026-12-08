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

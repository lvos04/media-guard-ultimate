"""1.3.7 releasereview: het optimalisatieplan volgt de overslaanregels van de AV1-autopilot.
Continu: een afgekeurd of mislukt bestand komt niet elke ronde terug. Altijd: wat net bekeken
is, gaat niet meteen naar AV1 (mediaserver.skip_recent_watch)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from test_optimization_continu import _aan, opt  # noqa: F401

from mediaguard import jobs
from mediaguard.db import utcnow
from mediaguard.optimization import continuous, planner


def _status(ctx, plan_id):
    return {i["provider_id"]: i["status"] for i in planner.items(ctx, plan_id)}


def _encodes(ctx):
    return ctx.db.fetch_one("SELECT COUNT(*) n FROM encoding_jobs")["n"]


def _bekeken(ctx):
    path = next(i.path for i in ctx.services["library_provider"].items(ctx, {}))
    ctx.db.execute("INSERT INTO mediaserver_watch(path,title,user_name,last_seen) "
                   "VALUES (?,?,?,?)", (path, "x", "kijker", utcnow()))


async def test_afgekeurde_av1_komt_niet_elke_ronde_terug(client, ctx, opt):  # noqa: F811
    _aan(ctx)
    first = continuous.round_once(ctx)["plan_id"]
    await jobs.JobRunner(ctx).run_until_idle()
    sub = [p for p, s in _status(ctx, first).items() if s == "encode_submitted"]
    assert sub
    n1 = _encodes(ctx)
    ctx.db.execute("UPDATE encoding_jobs SET status='rejected'")  # encoder keurde af
    ctx.db.execute("UPDATE optimization_plans SET status='completed' WHERE id=?", (first,))
    for k in range(1, 4):
        # een ronde zonder nuttig werk geeft backoff (max 12 uur): ruim daarna opnieuw
        nxt = continuous.round_once(ctx, datetime.now(UTC) + timedelta(hours=13 * k))["plan_id"]
        ctx.db.execute("UPDATE jobs SET run_after=NULL WHERE job_type='optimize.run'")
        await jobs.JobRunner(ctx).run_until_idle()
        st = _status(ctx, nxt)
        assert all(st[p] == "encode_skipped" for p in sub), st
        ctx.db.execute("UPDATE optimization_plans SET status='completed' WHERE id=?", (nxt,))
    assert _encodes(ctx) == n1


async def test_net_bekeken_wordt_continu_niet_omgezet(client, ctx, opt):  # noqa: F811
    _bekeken(ctx)
    _aan(ctx)
    plan_id = continuous.round_once(ctx)["plan_id"]
    await jobs.JobRunner(ctx).run_until_idle()
    st = _status(ctx, plan_id)
    assert "encode_submitted" not in st.values() and st["5"] == "encode_skipped", st
    assert _encodes(ctx) == 0


async def test_net_bekeken_handmatig_plan_ook_niet(client, ctx, opt):  # noqa: F811
    _bekeken(ctx)
    plan = client.post("/api/v1/optimization/dry-run", json={}).json()
    assert client.post("/api/v1/optimization/run",
                       json={"plan_id": plan["id"], "confirm": True}).status_code == 200
    await jobs.JobRunner(ctx).run_until_idle()
    st = _status(ctx, plan["id"])
    assert st["5"] == st["12"] == "encode_skipped", st
    assert _encodes(ctx) == 0
    # met de instelling uit gaat hetzelfde bestand wel naar AV1
    ctx.config.set("global", "", "mediaserver.skip_recent_watch", False, "t")
    plan = client.post("/api/v1/optimization/dry-run", json={}).json()
    client.post("/api/v1/optimization/run", json={"plan_id": plan["id"], "confirm": True})
    await jobs.JobRunner(ctx).run_until_idle()
    assert "encode_submitted" in _status(ctx, plan["id"]).values()

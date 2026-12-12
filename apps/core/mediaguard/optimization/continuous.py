"""Continu optimaliseren (``optimization.continuous``, wens gebruiker 2026-12-01).

Aan: MediaGuard maakt zelf steeds een nieuw plan (dezelfde ``planner.dry_run``) en start het
via dezelfde route als de knop (``api.start_plan`` → job ``optimize.run`` → ``runner``). Een
nieuwe ronde komt zodra het lopende plan klaar of verlopen is, hooguit eens per
``MIN_GAP_S``; deed de vorige ronde niets, dan wacht de lus steeds langer (backoff).

Les uit 1.3.5 (startslot): de ronde draait in een werkdraad, houdt geen schrijftransactie
open terwijl ze de bibliotheek leest, en buiten de rondes doet de lus niets dan wachten.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends

from mediaguard import jobs, taskwatch
from mediaguard.auth import Principal, require_viewer
from mediaguard.context import AppContext, get_app_context
from mediaguard.db import utcnow
from mediaguard.optimization import planner

LOGGER = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/optimization", tags=["optimization"])
ACTOR = planner.CONTINUOUS_ACTOR
STATE = "optimization_continuous"
CHECK_S = 60  # alleen kijken (één statusquery); werk pas als er een ronde nodig is
START_DELAY_S = 60
MIN_GAP_S = 3600  # minstens zoveel tussen twee rondes die iets deden
MAX_GAP_S = 12 * 3600  # langste wachttijd na lege rondes
ACTIVE = ("running", "paused")
# voortgang: blijft bij het opruimen staan
USEFUL = ("search_sent", "encode_submitted", "encode_done")
KEEP_PLANS = 3  # zoveel afgeronde continue plannen blijven volledig bewaard


def enabled(ctx: AppContext) -> bool:
    return bool(ctx.config.value("optimization.continuous"))


def blocked_reason(ctx: AppContext) -> str | None:
    """Waarom de lus nu geen plan maakt (dezelfde poorten als de AV1-autopilot)."""
    if ctx.emergency_stopped():
        return "noodstop actief"
    if not bool(ctx.config.value("library.write_enabled")):
        return "bibliotheek nog vergrendeld (vóór de overstap)"
    return None


def prune(ctx: AppContext) -> int:
    """Oude continue plannen opruimen: de laatste ``KEEP_PLANS`` afgeronde en alle lopende
    blijven heel; van oudere gaan alleen items zónder voortgang weg (zoekopdracht of encode
    blijft, net als jobs en vervangingen, die niet aan deze tabellen hangen). Een plan
    verdwijnt pas als er geen item meer aan hangt."""
    from mediaguard.maintenance.housekeeping import _batched_delete

    old = [int(r["id"]) for r in ctx.db.fetch_all(
        "SELECT id FROM optimization_plans WHERE created_by=? AND status NOT IN "
        "('running','paused') AND id NOT IN (SELECT id FROM optimization_plans WHERE "
        "created_by=? AND status NOT IN ('running','paused') ORDER BY id DESC LIMIT ?)",
        (ACTOR, ACTOR, KEEP_PLANS))]
    marks = ",".join("?" for _ in USEFUL)
    removed = 0
    for plan_id in old:
        removed += _batched_delete(ctx, "optimization_items",
                                   f"plan_id=? AND status NOT IN ({marks})",
                                   (plan_id, *USEFUL), key="id")
        ctx.db.execute("DELETE FROM optimization_plans WHERE id=? AND NOT EXISTS (SELECT 1 "
                       "FROM optimization_items WHERE plan_id=?)", (plan_id, plan_id))
    return removed


def gap_s(empty_rounds: int) -> int:
    return min(MAX_GAP_S, MIN_GAP_S * 2 ** max(0, empty_rounds))


def _at(text: str | None) -> datetime | None:
    if not text:
        return None
    at = datetime.fromisoformat(text)
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _iso(at: datetime) -> str:
    return at.isoformat(timespec="seconds")


def _useful(ctx: AppContext, plan_id: int) -> bool:
    marks = ",".join("?" for _ in USEFUL)
    row = ctx.db.fetch_one(
        f"SELECT 1 FROM optimization_items WHERE plan_id=? AND status IN ({marks}) "  # noqa: S608
        "LIMIT 1", (plan_id, *USEFUL))
    return row is not None


def round_once(ctx: AppContext, now: datetime | None = None) -> dict[str, Any]:
    """Eén ronde (synchroon; de lus roept dit in een werkdraad aan)."""
    now = now or datetime.now(UTC)
    if not enabled(ctx):
        return {"waiting": "uit"}
    reason = blocked_reason(ctx)
    if reason:
        return {"waiting": reason}
    st: dict[str, Any] = ctx.state_get(STATE, {}) or {}
    active = [dict(r) for r in ctx.db.fetch_all(
        "SELECT * FROM optimization_plans WHERE status IN ('running','paused') ORDER BY id")]
    # een handmatig plan laat de lus altijd met rust; alleen een eigen plan mag verlopen
    keep = [p for p in active if p["status"] == "paused" or p["created_by"] != ACTOR
            or planner.plan_valid(ctx, p)]
    if keep:  # geen dubbel plan; een gepauzeerd plan is een keuze van de gebruiker
        return {"waiting": "plan loopt", "plan_id": int(keep[-1]["id"])}
    from mediaguard.optimization.api import plan_jobs
    from mediaguard.optimization.runner import clear_progress

    for p in active:  # verlopen: vervangen, zodat nieuwe items erbij komen (beide banen)
        for jid in plan_jobs(ctx, int(p["id"]), p.get("run_job_id")):
            jobs.cancel(ctx.db, jid)
        ctx.db.execute("UPDATE optimization_plans SET status='expired', updated_at=? "
                       "WHERE id=? AND status='running'", (utcnow(), int(p["id"])))
        clear_progress(ctx, int(p["id"]))
    if st.get("plan_id") and not st.get("evaluated"):
        empty = 0 if _useful(ctx, int(st["plan_id"])) else int(st.get("empty_rounds") or 0) + 1
        started = _at(st.get("started_at")) or now
        st.update(evaluated=True, empty_rounds=empty,
                  next_at=_iso(started + timedelta(seconds=gap_s(empty))))
        ctx.state_set(STATE, st)
    nxt = _at(st.get("next_at"))
    if nxt is not None and now < nxt:
        return {"waiting": "volgende ronde", "next_at": st["next_at"]}
    # leest de hele bibliotheek zonder open transactie; alleen het wegschrijven is één korte
    plan = planner.dry_run(ctx, {}, ACTOR, only_actionable=True)
    planned = int((plan.get("progress") or {}).get("planned") or 0)
    empty_rounds = int(st.get("empty_rounds") or 0)
    st = {"plan_id": int(plan["id"]), "started_at": _iso(now), "evaluated": False,
          "empty_rounds": empty_rounds, "planned": planned}
    if planned:
        from mediaguard.optimization.api import PlanBusy, start_plan

        try:
            start_plan(ctx, plan, ACTOR)
        except PlanBusy:  # de gebruiker startte intussen zelf een plan: dat gaat voor
            ctx.db.execute("UPDATE optimization_plans SET status='cancelled', updated_at=? "
                           "WHERE id=?", (utcnow(), int(plan["id"])))
            return {"waiting": "plan loopt"}
    else:  # niets te doen: plan meteen klaar, volgende ronde na de backoff
        ctx.db.execute("UPDATE optimization_plans SET status='completed', updated_at=? "
                       "WHERE id=?", (utcnow(), int(plan["id"])))
        st.update(evaluated=True, empty_rounds=empty_rounds + 1,
                  next_at=_iso(now + timedelta(seconds=gap_s(empty_rounds + 1))))
    ctx.state_set(STATE, st)
    prune(ctx)
    return {"started": bool(planned), "plan_id": int(plan["id"]), "planned": planned}


def status(ctx: AppContext) -> dict[str, Any]:
    st: dict[str, Any] = ctx.state_get(STATE, {}) or {}
    row = ctx.db.fetch_one("SELECT id, status, created_at FROM optimization_plans WHERE "
                           "status IN ('running','paused') ORDER BY id DESC LIMIT 1")
    next_at = st.get("next_at") if st.get("evaluated") else None
    if row is not None:  # loopt: uiterlijk een nieuw plan als dit verloopt
        hours = int(ctx.config.value("optimization.dry_run_valid_hours"))
        created = _at(str(row["created_at"]))
        next_at = _iso(created + timedelta(hours=hours)) if created else None
    return {"enabled": enabled(ctx), "next_at": next_at, "blocked": blocked_reason(ctx),
            "plan_id": int(row["id"]) if row is not None else st.get("plan_id"),
            "plan_status": row["status"] if row is not None else None,
            "empty_rounds": int(st.get("empty_rounds") or 0),
            "last": ctx.state_get(f"{STATE}_last", {})}


async def _loop(ctx: AppContext) -> None:
    await asyncio.sleep(START_DELAY_S)
    while True:
        try:
            from mediaguard.optimization.runner import sync_items, watchdog_tick

            await asyncio.to_thread(sync_items, ctx)  # ook vastgelopen oude plannen
            await asyncio.to_thread(watchdog_tick, ctx)  # stilstaand plan melden (MG-148)
            result = await asyncio.to_thread(round_once, ctx)
            if "started" in result:
                await asyncio.to_thread(ctx.state_set, f"{STATE}_last",
                                        {**result, "at": utcnow()})
            taskwatch.ok(ctx, "optimization_continuous")
        except Exception as exc:  # noqa: BLE001 - lus nooit laten sterven
            LOGGER.exception("continu optimaliseren mislukt")
            taskwatch.fail(ctx, "optimization_continuous", exc)
        await asyncio.sleep(CHECK_S)


async def startup(ctx: AppContext) -> None:
    if ctx.settings.start_background and ctx.settings.role in ("core", "all"):
        ctx.services["optimization_continuous_task"] = taskwatch.spawn(
            ctx, "optimization_continuous", _loop, label_nl="Continu optimaliseren",
            every=CHECK_S)


async def shutdown(ctx: AppContext) -> None:
    task = ctx.services.pop("optimization_continuous_task", None)
    if task is not None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


@router.get("/continuous")
def get_status(_: Principal = Depends(require_viewer),
               ctx: AppContext = Depends(get_app_context)) -> dict[str, Any]:
    return status(ctx)

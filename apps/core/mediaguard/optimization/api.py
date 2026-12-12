"""Optimalisatie-API: dry-run, plan, start (alleen na dry-run + bevestiging), pauze,
hervatten, export (CSV/JSON) en dashboardtellingen."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from mediaguard import jobs
from mediaguard.audit import audit
from mediaguard.auth import Principal, require_operator, require_viewer
from mediaguard.context import AppContext, get_app_context
from mediaguard.db import loads, utcnow
from mediaguard.optimization import planner, runner
from mediaguard.settings_registry import REGISTRY

router = APIRouter(prefix="/api/v1/optimization", tags=["optimization"])


def register_settings() -> None:
    REGISTRY.register(*planner.setting_defs())


RUN_JOBS = ("optimize.run", "optimize.run_av1")
LIVE_JOB = ("queued", "retry_scheduled", "running", "paused")


@jobs.job_handler("optimize.run")
async def _run(jc: jobs.JobContext) -> dict[str, Any]:
    track = str(jc.payload.get("track") or "all")
    if track == "all":
        # MG-148: plan van vóór de splitsing (bv. na een update): AV1 meteen als eigen baan,
        # deze job doet voortaan alleen nog het zoekwerk. Geen herstart van het plan nodig.
        ensure_av1_job(jc.app, int(jc.payload["plan_id"]), "svc:optimize")
        track = "search"
    return await _drive(jc, track)


@jobs.job_handler("optimize.run_av1")
async def _run_av1(jc: jobs.JobContext) -> dict[str, Any]:
    return await _drive(jc, "av1")


async def _drive(jc: jobs.JobContext, track: str) -> dict[str, Any]:
    plan_id = int(jc.payload["plan_id"])
    result = await runner.run_batch(jc.app, plan_id, track)
    jc.log(f"Batch ({track}): {result}")
    if result.get("stopped"):
        return result
    if result.get("remaining") or "remaining" not in result:  # noodstop/tijdvenster: wachten
        if track == "av1" and not result.get("processed") and \
                set(result.get("deferred") or []) == {runner.LANE_WAIT}:
            # alleen volle encoderbanen: Waiting telt niet als poging, de job sterft nooit
            raise jobs.Waiting("alle AV1-banen zijn bezet; verder zodra er een plek vrijkomt",
                               60)
        if result.get("waiting"):
            # het zoektempo is per minuut: niet 10 minuten wachten (anders 6 per 10 min)
            delay = 60 if "zoektempo (continu)" in (result.get("deferred") or []) else 600
            raise jobs.Waiting(runner.waiting_nl(str(result["waiting"]), jc.app), delay)
        raise jobs.RetryLater("volgende batch", 5)
    return result


def plan_jobs(ctx: AppContext, plan_id: int, run_job_id: Any = None) -> list[int]:
    """Lopende uitvoerjobs van het plan (beide banen; ook een oude job zonder doel)."""
    marks = ",".join("?" for _ in LIVE_JOB)
    rows = ctx.db.fetch_all(
        f"SELECT id FROM jobs WHERE target_type='optimization_plan' AND target_id=? AND "  # noqa: S608
        f"job_type IN (?,?) AND status IN ({marks})", (str(plan_id), *RUN_JOBS, *LIVE_JOB))
    ids = {int(r["id"]) for r in rows}
    if run_job_id:
        ids.add(int(run_job_id))
    return sorted(ids)


def _enqueue_track(ctx: AppContext, plan_id: int, track: str, actor: str) -> int:
    job_type = "optimize.run_av1" if track == "av1" else "optimize.run"
    return jobs.enqueue(ctx.db, job_type, {"plan_id": plan_id, "track": track},
                        target_type="optimization_plan", target_id=plan_id,
                        idempotency_key=f"{job_type}:{plan_id}:{utcnow()}",
                        max_attempts=100000, created_by=actor)


def ensure_av1_job(ctx: AppContext, plan_id: int, actor: str) -> int | None:
    """AV1-baan inplannen als het plan nog AV1-werk heeft en er geen AV1-job loopt."""
    marks = ",".join("?" for _ in LIVE_JOB)
    live = ctx.db.fetch_one(
        f"SELECT id FROM jobs WHERE job_type='optimize.run_av1' AND "  # noqa: S608
        f"target_type='optimization_plan' AND target_id=? AND status IN ({marks}) LIMIT 1",
        (str(plan_id), *LIVE_JOB))
    if live is not None or not runner._left(ctx, plan_id, "av1"):
        return None
    job_id = _enqueue_track(ctx, plan_id, "av1", actor)
    runner_ = ctx.services.get("jobs")
    if runner_ is not None:
        runner_.wake()
    return job_id


class Filters(BaseModel):
    instance_ids: list[str] = Field(default_factory=list)
    media_types: list[str] = Field(default_factory=list)
    series_ids: list[int] = Field(default_factory=list)
    movie_ids: list[int] = Field(default_factory=list)
    season: int | None = None


class DryRunBody(BaseModel):
    filters: Filters = Field(default_factory=Filters)
    limit: int | None = Field(default=None, ge=1, le=1_000_000)


@router.post("/dry-run")
def dry_run(body: DryRunBody, principal: Principal = Depends(require_operator),
            ctx: AppContext = Depends(get_app_context)) -> dict[str, Any]:
    plan = planner.dry_run(ctx, body.filters.model_dump(), principal.actor, body.limit)
    audit(ctx.db, actor=principal.actor, action="optimization.dry_run",
          target_type="optimization_plan", target_id=plan["id"],
          new_value={"summary": plan["summary"]})
    return plan


@router.get("/plan")
def get_plan(plan_id: int | None = None, bucket: str | None = None, offset: int = 0,
             limit: int = Query(200, le=5000), _: Principal = Depends(require_viewer),
             ctx: AppContext = Depends(get_app_context)) -> dict[str, Any]:
    plan = planner.get_plan(ctx, plan_id)
    if plan is None:
        raise HTTPException(404, "Nog geen optimalisatieplan; maak eerst een dry-run")
    plan["items"] = _with_encode_state(ctx, planner.items(
        ctx, int(plan["id"]), bucket=bucket, offset=offset, limit=limit))
    plan["limits"] = runner.limits_state(ctx, int(plan["id"]))
    return plan


def _with_encode_state(ctx: AppContext, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """AV1-items krijgen de stand van hun encode (status + encoder-job voor de wachtrij-link)."""
    for row in rows:
        result = loads(row.get("result_json"), {}) if row.get("result_json") else {}
        job_id = result.get("encoding_job_id") if isinstance(result, dict) else None
        row["encode"] = None
        if job_id is None:
            continue
        job = ctx.db.fetch_one("SELECT id,status,encoder_job_id FROM encoding_jobs WHERE id=?",
                               (int(job_id),))
        if job is not None:
            row["encode"] = {"id": int(job["id"]), "status": job["status"],
                             "encoder_job_id": job["encoder_job_id"]}
    return rows


@router.get("/plans")
def list_plans(_: Principal = Depends(require_viewer),
               ctx: AppContext = Depends(get_app_context)) -> list[dict[str, Any]]:
    rows = ctx.db.fetch_all("SELECT id FROM optimization_plans ORDER BY id DESC LIMIT 100")
    return [p for r in rows if (p := planner.get_plan(ctx, int(r["id"]))) is not None]


class RunBody(BaseModel):
    plan_id: int
    confirm: bool = False


@router.post("/run")
def run(body: RunBody, principal: Principal = Depends(require_operator),
        ctx: AppContext = Depends(get_app_context)) -> dict[str, Any]:
    plan = planner.get_plan(ctx, body.plan_id)
    if plan is None:
        raise HTTPException(404, "Plan niet gevonden")
    if not body.confirm:
        raise HTTPException(422, "Expliciete bevestiging vereist ('confirm': true) na het "
                                 "bekijken van de dry-run")
    if plan["status"] != "dry_run":
        raise HTTPException(409, f"Plan heeft status '{plan['status']}'; alleen een nieuwe "
                                 "dry-run kan gestart worden")
    if not planner.plan_valid(ctx, plan):
        ctx.db.execute("UPDATE optimization_plans SET status='expired' WHERE id=?",
                       (body.plan_id,))
        raise HTTPException(409, "Dry-run is verlopen; maak een nieuwe dry-run")
    if ctx.emergency_stopped():
        raise HTTPException(409, "Noodstop actief")
    try:
        job_id = start_plan(ctx, plan, principal.actor)
    except PlanBusy as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"plan_id": body.plan_id, "job_id": job_id, "status": "running"}


class PlanBusy(RuntimeError):
    """Er loopt (of pauzeert) al een ander plan: nooit twee plannen tegelijk."""


def start_plan(ctx: AppContext, plan: dict[str, Any], actor: str) -> int:
    """Eén startroute voor de knop en de continue modus (geen tweede uitvoerpad)."""
    plan_id = int(plan["id"])
    # claim en controle in één statement (atomair): geen tweede plan naast een lopend plan
    claimed = ctx.db.execute(
        "UPDATE optimization_plans SET status='running', confirmed_by=?, confirmed_at=?, "
        "updated_at=? WHERE id=? AND status='dry_run' AND NOT EXISTS (SELECT 1 FROM "
        "optimization_plans o WHERE o.status IN ('running','paused') AND o.id<>?)",
        (actor, utcnow(), utcnow(), plan_id, plan_id))
    if not claimed:
        raise PlanBusy("Er loopt al een optimalisatieplan; pauzeer of stop dat eerst")
    try:
        # twee onafhankelijke banen: AV1 wacht nooit op downloads (MG-148)
        job_id = _enqueue_track(ctx, plan_id, "search", actor)
        ensure_av1_job(ctx, plan_id, actor)
        ctx.db.execute("UPDATE optimization_plans SET run_job_id=? WHERE id=?",
                       (job_id, plan_id))
    except Exception:  # geen plan op 'running' zonder job: claim terugdraaien
        for jid in plan_jobs(ctx, plan_id):
            jobs.cancel(ctx.db, jid)
        ctx.db.execute("UPDATE optimization_plans SET status='dry_run', confirmed_by=NULL, "
                       "confirmed_at=NULL, updated_at=? WHERE id=? AND status='running'",
                       (utcnow(), plan_id))
        raise
    runner.mark_progress(ctx, plan_id)
    audit(ctx.db, actor=actor, action="optimization.run",
          target_type="optimization_plan", target_id=plan_id,
          new_value={"summary": plan["summary"], "forecast": plan["forecast"]},
          undo_hint="Pauzeer het plan; vervangingen zijn per item herstelbaar")
    runner_ = ctx.services.get("jobs")
    if runner_ is not None:
        runner_.wake()
    return job_id


class ConfirmDownloadsBody(BaseModel):
    confirm: bool = False


@router.post("/plans/{plan_id}/confirm-downloads")
def confirm_downloads(plan_id: int, body: ConfirmDownloadsBody,
                      principal: Principal = Depends(require_operator),
                      ctx: AppContext = Depends(get_app_context)) -> dict[str, Any]:
    """Rapport 2 / N16: downloaden van betere versies (bv. 10 TB) is een apart besluit."""
    plan = planner.get_plan(ctx, plan_id)
    if plan is None:
        raise HTTPException(404, "Plan niet gevonden")
    if not body.confirm:
        raise HTTPException(422, "Bevestiging vereist ('confirm': true)")
    ctx.state_set(f"optimization_downloads_ok:{plan_id}", {"by": principal.actor,
                                                          "at": utcnow()})
    audit(ctx.db, actor=principal.actor, action="optimization.downloads_confirmed",
          target_type="optimization_plan", target_id=plan_id,
          new_value=(plan.get("display") or {}).get("downloads"))
    runner_ = ctx.services.get("jobs")
    if runner_ is not None:
        runner_.wake()
    return {"plan_id": plan_id, "downloads_confirmed": True}


@router.post("/plans/{plan_id}/pause")
def pause(plan_id: int, principal: Principal = Depends(require_operator),
          ctx: AppContext = Depends(get_app_context)) -> dict[str, Any]:
    with ctx.db.transaction() as conn:
        plan = conn.execute("SELECT status,run_job_id FROM optimization_plans WHERE id=?",
                            (plan_id,)).fetchone()
        if plan is None:
            raise HTTPException(404, "Plan niet gevonden")
        if plan["status"] != "running":
            raise HTTPException(409, f"Plan loopt niet (status {plan['status']})")
        for jid in plan_jobs(ctx, plan_id, plan["run_job_id"]):
            jobs.cancel(ctx.db, jid)
        conn.execute("UPDATE optimization_plans SET status='paused', updated_at=? WHERE id=?",
                     (utcnow(), plan_id))
        audit(ctx.db, actor=principal.actor, action="optimization.pause",
              target_type="optimization_plan", target_id=plan_id)
    return {"plan_id": plan_id, "status": "paused"}


@router.post("/plans/{plan_id}/resume")
def resume(plan_id: int, principal: Principal = Depends(require_operator),
           ctx: AppContext = Depends(get_app_context)) -> dict[str, Any]:
    plan = planner.get_plan(ctx, plan_id)
    if plan is None:
        raise HTTPException(404, "Plan niet gevonden")
    if plan["status"] != "paused":
        raise HTTPException(409, f"Plan is niet gepauzeerd (status {plan['status']})")
    if ctx.emergency_stopped():
        raise HTTPException(409, "Noodstop actief")
    job_id = _enqueue_track(ctx, plan_id, "search", principal.actor)
    ctx.db.execute("UPDATE optimization_plans SET status='running', run_job_id=?, "
                   "updated_at=? WHERE id=?", (job_id, utcnow(), plan_id))
    ensure_av1_job(ctx, plan_id, principal.actor)
    runner.mark_progress(ctx, plan_id)
    audit(ctx.db, actor=principal.actor, action="optimization.resume",
          target_type="optimization_plan", target_id=plan_id)
    return {"plan_id": plan_id, "status": "running", "job_id": job_id}


@router.post("/plans/{plan_id}/cancel")
def cancel(plan_id: int, principal: Principal = Depends(require_operator),
           ctx: AppContext = Depends(get_app_context)) -> dict[str, Any]:
    plan = planner.get_plan(ctx, plan_id)
    if plan is None:
        raise HTTPException(404, "Plan niet gevonden")
    for jid in plan_jobs(ctx, plan_id, plan.get("run_job_id")):
        jobs.cancel(ctx.db, jid)
    ctx.db.execute("UPDATE optimization_plans SET status='cancelled', updated_at=? WHERE id=?",
                   (utcnow(), plan_id))
    runner.clear_progress(ctx, plan_id)
    audit(ctx.db, actor=principal.actor, action="optimization.cancel",
          target_type="optimization_plan", target_id=plan_id)
    return {"plan_id": plan_id, "status": "cancelled"}


@router.post("/plans/{plan_id}/close")
def close(plan_id: int, principal: Principal = Depends(require_operator),
          ctx: AppContext = Depends(get_app_context)) -> dict[str, Any]:
    """MG-146: een lopend of gepauzeerd plan afsluiten. Alleen nog niet verstuurde
    ('planned') items worden afgesloten; verstuurde zoekopdrachten, lopende en afgeronde
    encodes en de historie blijven staan. De gekoppelde jobs lopen gewoon door."""
    with ctx.db.transaction() as conn:
        plan = conn.execute("SELECT status,run_job_id FROM optimization_plans WHERE id=?",
                            (plan_id,)).fetchone()
        if plan is None:
            raise HTTPException(404, "Plan niet gevonden")
        if plan["status"] not in ("running", "paused"):
            raise HTTPException(409, f"Alleen een lopend of gepauzeerd plan kan worden "
                                     f"afgesloten (status {plan['status']})")
        for jid in plan_jobs(ctx, plan_id, plan["run_job_id"]):
            jobs.cancel(ctx.db, jid)
        closed = ctx.db.execute(
            "UPDATE optimization_items SET status='closed', finished_at=? WHERE plan_id=? "
            "AND status='planned'", (utcnow(), plan_id))
        ctx.db.execute("UPDATE optimization_plans SET status='cancelled', updated_at=? "
                       "WHERE id=?", (utcnow(), plan_id))
        audit(ctx.db, actor=principal.actor, action="optimization.close",
              target_type="optimization_plan", target_id=plan_id,
              new_value={"closed_items": closed})
    runner.sync_items(ctx, plan_id)  # al klare jobs krijgen hun eindstatus
    runner.clear_progress(ctx, plan_id)
    return {"plan_id": plan_id, "status": "cancelled", "closed_items": closed}


@router.get("/plans/{plan_id}/export")
def export(plan_id: int, format: Literal["csv", "json"] = "csv",  # noqa: A002
           _: Principal = Depends(require_viewer),
           ctx: AppContext = Depends(get_app_context)) -> PlainTextResponse:
    if planner.get_plan(ctx, plan_id) is None:
        raise HTTPException(404, "Plan niet gevonden")
    body = planner.export(ctx, plan_id, format)
    media = "text/csv" if format == "csv" else "application/json"
    return PlainTextResponse(body, media_type=media, headers={
        "Content-Disposition": f'attachment; filename="optimalisatie-{plan_id}.{format}"'})


@router.get("/dashboard")
def dashboard(_: Principal = Depends(require_viewer),
              ctx: AppContext = Depends(get_app_context)) -> dict[str, Any]:
    plan = planner.get_plan(ctx)
    # alleen het laatste plan (index status+plan_id): oude plannen hebben elk ~100k rijen
    failed = ctx.db.fetch_dicts(
        "SELECT id, title, action, result_json FROM optimization_items WHERE plan_id=? AND "
        "status IN ('failed','blocked') ORDER BY id DESC LIMIT 50",
        (int((plan or {}).get("id") or 0),))
    return {"latest_plan": plan, "limits": runner.limits_state(ctx), "failed": failed,
            "in_progress": (plan or {}).get("progress", {})}

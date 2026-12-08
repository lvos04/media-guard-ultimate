"""Uitvoering van een bevestigd optimalisatieplan, in batches en binnen limieten.

Respecteert: noodstop, tijdvenster, max actieve downloads, max GB/dag, zoekquota per
uur, max gelijktijdige encodes (CPU/GPU) en stagingreserve. Voor plannen van de continue
lus (``optimization.continuous``) vervallen de quota (tijdvenster, actieve downloads, GB/dag,
zoekopdrachten/uur, akkoord voor downloaden); daar gelden vaste grenzen: hooguit
``CONTINUOUS_SEARCHES_PER_MIN`` zoekopdrachten per minuut, hooguit ``CONTINUOUS_MAX_PENDING``
lopende downloads, en de schijfreserve op staging én de bibliotheekschijf (waar de downloads
landen) met de lopende downloads meegeteld. Noodstop, ``library.write_enabled``,
encoderbanen en de poorten van de encode blijven. Bestaande goede media blijft
bruikbaar: zoeken vervangt pas na import, AV1 pas na verificatie + recovery-commit.
"""

from __future__ import annotations

import logging
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mediaguard.db import dumps, loads, utcnow
from mediaguard.encoding import service as enc
from mediaguard.optimization.planner import CONTINUOUS_ACTOR, SEARCH_ACTIONS, in_window
from mediaguard.policy.ports import arr_client

if TYPE_CHECKING:
    from mediaguard.context import AppContext

LOGGER = logging.getLogger(__name__)
GB = 1024**3
# continue modus: hetzelfde item niet elke ronde opnieuw laten zoeken (dubbele grabs)
SEARCH_COOLDOWN_HOURS = 24
# vaste grenzen van de continue modus (besluit regisseur 2026-12-02, bewust niet instelbaar)
CONTINUOUS_SEARCHES_PER_MIN = 6  # indexers niet in backoff jagen; ook geen golf na 24 uur
CONTINUOUS_MAX_PENDING = 10  # lopende downloads die nog niet geïmporteerd zijn
GRAB_WAIT_MIN = 15  # zolang na een zoekopdracht kan er nog een grab komen


def _since(hours: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours)).isoformat(timespec="seconds")


def _today() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


def active_downloads(ctx: AppContext, hours: float = 48) -> int:
    """Grabs (48 uur) die nog op import wachten. Mislukte, genegeerde of door MediaGuard als
    mislukt gemarkeerde downloads tellen niet mee (rapport 6: 'er lopen al zoveel downloads
    als ingesteld' terwijl er niets liep)."""
    rows = ctx.db.fetch_all(
        "SELECT DISTINCT p.instance_id, p.download_id FROM release_provenance p WHERE "
        "p.event_type='Grab' AND p.received_at >= ? AND NOT EXISTS (SELECT 1 FROM "
        "import_events i WHERE i.instance_id=p.instance_id AND i.download_id=p.download_id "
        "AND i.event_type IN ('Download','Upgrade')) AND NOT EXISTS (SELECT 1 FROM "
        "release_provenance f WHERE f.instance_id=p.instance_id AND "
        "f.download_id=p.download_id AND f.event_type IN ('DownloadFailed',"
        "'DownloadIgnored'))", (_since(hours),))
    outcomes = ctx.state_get("download_outcomes", {}) or {}
    return sum(1 for r in rows
               if (outcomes.get(str(r["download_id"] or "")) or {}).get("outcome")
               not in ("failed", "imported"))


LIVE_ACTIVE = {"downloading", "queued", "stalled"}


async def live_active_downloads(ctx: AppContext) -> int:
    """Downloads die NU lopen, uit dezelfde bron als Activiteit (rapport 8, A7): de wachtrijen
    van SABnzbd/qBittorrent in de MediaGuard-categorieën. Pas als een client niet antwoordt,
    valt het terug op de grabs van de laatste 6 uur zonder import."""
    from mediaguard.downloads import live
    from mediaguard.downloads.janitor import managed_categories
    from mediaguard.provisioning.store import load

    try:
        items, errors = await live.client_downloads(ctx)
    except Exception:  # noqa: BLE001
        items, errors = [], [{"error": "onbekend"}]
    if errors:
        return active_downloads(ctx, hours=6)
    try:
        cats = managed_categories(ctx, load(ctx))
    except Exception:  # noqa: BLE001
        cats = set()
    return sum(1 for i in items if i.get("status") in LIVE_ACTIVE
               and (not cats or str(i.get("category") or "") in cats))


def limits_state(ctx: AppContext) -> dict[str, Any]:
    searches_hour = ctx.db.fetch_one(
        "SELECT COUNT(*) AS n FROM optimization_items WHERE status='search_sent' AND "
        "started_at >= ?", (_since(1),))
    bytes_today = ctx.db.fetch_one(
        "SELECT COALESCE(SUM(est_bytes),0) AS b FROM optimization_items WHERE status="
        "'search_sent' AND substr(started_at,1,10)=?", (_today(),))
    encodes = ctx.db.fetch_one(
        "SELECT COUNT(*) AS n FROM encoding_jobs WHERE status IN ('submitted','queued',"
        "'running','verifying','awaiting_commit')")
    try:
        staging_free = shutil.disk_usage(ctx.settings.staging_dir).free \
            if ctx.settings.staging_dir.exists() else 0
    except OSError:
        staging_free = 0
    return {
        "searches_last_hour": int(searches_hour["n"] if searches_hour else 0),
        "bytes_today": int(bytes_today["b"] if bytes_today else 0),
        "active_encodes": int(encodes["n"] if encodes else 0),
        "active_downloads": active_downloads(ctx),
        "staging_free_bytes": staging_free,
    }


def pending_downloads(ctx: AppContext) -> list[int]:
    """Geschatte grootte van zoekopdrachten (24 uur) die nog schijfruimte gaan kosten: nog
    geen grab binnen ``GRAB_WAIT_MIN``, of een grab zonder import of mislukking. Telt over
    alle batches en plannen heen.
    shortcut: koppelt grab aan item op serie/film (Arr-webhooks), niet per aflevering;
    per aflevering pas als de grab-provenance episode-ID's betrouwbaar per item heeft."""
    if ctx.db.DIALECT == "postgres":  # context_json is tekst; getypte waarde zoals json_extract
        movie, series = (f"(CASE WHEN i.context_json IS JSON THEN (i.context_json::jsonb ->> "
                         f"'{k}')::bigint END)" for k in ("movie_id", "series_id"))
    else:
        movie, series = (f"json_extract(i.context_json,'$.{k}')" for k in ("movie_id", "series_id"))
    rows = ctx.db.fetch_all(
        "SELECT i.est_bytes FROM optimization_items i WHERE i.status='search_sent' AND "
        "i.started_at>=? AND (i.started_at>=? OR EXISTS (SELECT 1 FROM release_provenance g "
        "WHERE g.instance_id=i.instance_id AND g.event_type='Grab' AND "
        f"g.received_at>=i.started_at AND (g.movie_id={movie} OR g.series_id={series}) AND "
        "NOT EXISTS (SELECT 1 FROM import_events m WHERE m.instance_id=g.instance_id AND "
        "m.download_id=g.download_id AND m.event_type IN ('Download','Upgrade')) AND NOT "
        "EXISTS (SELECT 1 FROM release_provenance f WHERE f.instance_id=g.instance_id AND "
        "f.download_id=g.download_id AND f.event_type IN ('DownloadFailed',"
        "'DownloadIgnored'))))",
        (_since(SEARCH_COOLDOWN_HOURS), _since(GRAB_WAIT_MIN / 60)))
    return [int(r["est_bytes"] or 0) for r in rows]


def free_bytes(path: str | None) -> int:
    """Vrije ruimte op de schijf van ``path`` (eerste bestaande map erboven); 0 bij twijfel."""
    p = Path(path or "/")
    while not p.exists() and p != p.parent:
        p = p.parent
    try:
        return shutil.disk_usage(p).free
    except OSError:
        return 0


async def _search(ctx: AppContext, item: dict[str, Any], context: dict[str, Any]) -> str:
    client = arr_client(ctx, item["instance_id"])
    if client is None:
        raise RuntimeError("instance-registry niet beschikbaar")
    from mediaguard.downloads import holds

    if item["media_kind"].startswith("movie"):
        movie_id = context.get("movie_id")
        hold = holds.hold_for(ctx, holds.item_key(item["instance_id"], "movie", movie_id or 0))
        if hold is not None:
            raise RuntimeError(f"zoeken gepauzeerd: {hold['reason_nl']}")
        await client.command("MoviesSearch", movieIds=[movie_id])
        return f"MoviesSearch {movie_id}"
    episode_ids = context.get("episode_ids") or []
    if not episode_ids:
        raise RuntimeError("geen episode-ID's bekend voor dit bestand")
    await client.command("EpisodeSearch", episodeIds=episode_ids)
    return f"EpisodeSearch {episode_ids}"


WAITING_NL = {
    "max actieve downloads bereikt": "er lopen al zoveel downloads als ingesteld; het plan "
                                     "gaat vanzelf verder zodra er een klaar is",
    "zoekquotum per uur bereikt": "het zoekquotum voor dit uur is op; volgend uur verder",
    "max GB per dag bereikt": "het downloadmaximum voor vandaag is bereikt; morgen verder",
    "max gelijktijdige encodes bereikt": "de AV1-encoder heeft genoeg werk (per baan, CPU en "
                                         "GPU apart); verder zodra er plek is",
    "onvoldoende stagingruimte (incl. reserve)": "te weinig vrije werkruimte; verder zodra "
                                                 "er ruimte is",
    "noodstop actief": "noodstop staat aan",
    "bibliotheek nog vergrendeld": "de bibliotheek is nog niet vrijgegeven (vóór de overstap); "
                                   "er gaat geen zoekopdracht naar Sonarr/Radarr",
    "zoektempo (continu)": f"continu zoekt MediaGuard hooguit {CONTINUOUS_SEARCHES_PER_MIN} "
                           "keer per minuut; verder zo",
    "max lopende downloads (continu)": f"er lopen al {CONTINUOUS_MAX_PENDING} downloads; "
                                       "verder zodra er een is geïmporteerd",
    "onvoldoende schijfruimte (incl. reserve)": "te weinig vrije ruimte voor nog een download "
                                                "(lopende downloads meegeteld); verder zodra "
                                                "er ruimte is",
    "wacht op akkoord voor downloaden": "betere versies downloaden start pas als jij dat "
                                        "bevestigt; de AV1-omzetting loopt via de autopilot",
    "buiten tijdvenster": "buiten het ingestelde tijdvenster; verder binnen het venster",
}


def waiting_nl(code: str, ctx: AppContext | None = None) -> str:
    text = WAITING_NL.get(code, code)
    if ctx is not None and code == "wacht op akkoord voor downloaden":
        from mediaguard.encoding.autopilot import next_round_at, stalled_since
        from mediaguard.textfmt import time_nl

        since = stalled_since(ctx)
        if since:
            return (f"{text}. Let op: de AV1-omzetting staat stil sinds {time_nl(since)}; "
                    "zie Overzicht")
        nxt = next_round_at(ctx)
        if nxt:
            return f"{text} (volgende ronde {time_nl(nxt)})"
    return text


def _recent_searches(ctx: AppContext) -> set[tuple[Any, Any, Any]]:
    """Items waarvoor (in welk plan dan ook) kort geleden een zoekopdracht ging."""
    return {(r["instance_id"], r["media_kind"], r["provider_id"]) for r in ctx.db.fetch_all(
        "SELECT instance_id, media_kind, provider_id FROM optimization_items WHERE "
        "status='search_sent' AND started_at>=?", (_since(SEARCH_COOLDOWN_HOURS),))}


# MG-146: eindtoestand van de gekoppelde encode-job -> definitieve status van het planitem.
# Een item op 'encode_submitted' ("naar AV1") telt als in uitvoering; zodra de job klaar is
# (of weg), krijgt het zijn eindstatus en is de plek in het plan weer vrij.
ITEM_END = {"committed": "encode_done",
            "rejected": "encode_rejected", "conflict_review": "encode_rejected",
            "failed": "encode_failed", "skipped": "encode_skipped",
            "cancelled": "encode_cancelled"}
ITEM_GONE = "encode_cancelled"  # job verdwenen uit encoding_jobs
STALE_SUBMIT_MIN = 30  # 'submitted' zonder encoderjob na zo lang: nooit aangekomen


def sync_items(ctx: AppContext, plan_id: int | None = None) -> int:
    """Laat plan-items hun gekoppelde encode-job volgen (ook voor oude, vastgelopen
    plannen: elke tick/start). Geeft het aantal bijgewerkte items."""
    # een job die nooit bij de encoder aankwam houdt anders voor altijd een baanplek vast
    stale = (datetime.now(UTC) - timedelta(minutes=STALE_SUBMIT_MIN)).isoformat(
        timespec="seconds")
    ctx.db.execute(
        "UPDATE encoding_jobs SET status='failed', updated_at=?, error=COALESCE(error,"
        "'Nooit bij de encoder aangekomen') WHERE status='submitted' AND "
        "COALESCE(encoder_job_id,'')='' AND updated_at<?", (utcnow(), stale))
    where, args = "status='encode_submitted'", ()
    if plan_id is not None:
        where, args = where + " AND plan_id=?", (plan_id,)
    rows = ctx.db.fetch_dicts(
        f"SELECT id, result_json FROM optimization_items WHERE {where}", args)  # noqa: S608
    changed = 0
    for row in rows:
        result = loads(row.get("result_json"), {}) or {}
        job_id = result.get("encoding_job_id") if isinstance(result, dict) else None
        job = ctx.db.fetch_one("SELECT status, error FROM encoding_jobs WHERE id=?",
                               (int(job_id),)) if job_id is not None else None
        end = ITEM_END.get(str(job["status"])) if job is not None else ITEM_GONE
        if end is None:
            continue  # job loopt nog
        if job is not None and job["error"]:
            result["reason"] = str(job["error"])[:500]
        elif job is None:
            result["reason"] = "De encodejob bestaat niet meer"
        ctx.db.execute(
            "UPDATE optimization_items SET status=?, result_json=?, finished_at=? WHERE id=? "
            "AND status='encode_submitted'", (end, dumps(result), utcnow(), row["id"]))
        changed += 1
    return changed


async def run_batch(ctx: AppContext, plan_id: int) -> dict[str, Any]:
    plan = ctx.db.fetch_one("SELECT status, created_by FROM optimization_plans WHERE id=?",
                            (plan_id,))
    if plan is None or plan["status"] != "running":
        return {"stopped": True, "reason": f"plan status {plan['status'] if plan else '?'}"}
    # eerst de eindtoestanden binnenhalen: plekken van afgeronde jobs komen zo direct vrij
    sync_items(ctx)
    if ctx.emergency_stopped():
        return {"waiting": "noodstop actief", "processed": 0}
    # alleen plannen van de continue lus; uitzetten stopt een lopend continu plan niet
    continuous = plan["created_by"] == CONTINUOUS_ACTOR
    if not continuous and not in_window(ctx):
        return {"waiting": "buiten tijdvenster", "processed": 0}
    batch = int(ctx.config.value("optimization.batch_size"))
    # Rapport 8 / A7: AV1-items en zoek/download-items apart ophalen. Voorheen kwamen de eerste
    # N items (op prioriteit) samen; waren dat zoekitems die op de downloadlimiet wachtten,
    # dan bereikte het plan de AV1-items nooit en kreeg de GPU geen werk.
    # Bestanden die net 'baan vol' kregen (alleen op de volle CPU te doen) even overslaan,
    # zodat de rest van het plan de GPU kan voeden (verbeterpunt 6).
    from mediaguard.encoding import lanes as _lanes

    # Zit een baan vol (bv. CPU met 4K/DV), kijk dan verder dan de eerste ``batch`` items:
    # anders vullen de eerste, CPU-only items elke ronde het venster en komt het GPU-werk
    # erachter nooit aan de beurt (MG-146).
    scan = batch * (8 if _lanes.LaneBudget.load(ctx, buffer=False).full_lanes() else 1)
    rows = ctx.db.fetch_dicts(
        "SELECT * FROM optimization_items WHERE plan_id=? AND status='planned' "
        "AND action='av1' AND COALESCE(path,'') NOT IN (SELECT path FROM "
        "encoding_autopilot_skips WHERE code='LANE_FULL' AND retry_after>?) "
        "ORDER BY priority, id LIMIT ?", (plan_id, utcnow(), scan))
    rows += ctx.db.fetch_dicts(
        "SELECT * FROM optimization_items WHERE plan_id=? AND status='planned' "
        "AND action<>'av1' ORDER BY priority, id LIMIT ?", (plan_id, batch))
    state = limits_state(ctx)
    searching = any(r["action"] in SEARCH_ACTIONS for r in rows)
    if searching and not continuous:
        state["active_downloads"] = await live_active_downloads(ctx)
    recent = _recent_searches(ctx) if searching and continuous else set()
    # continu: zelfde poort als de AV1-autopilot, voor zoeken én encoderen
    write_ok = not continuous or bool(ctx.config.value("library.write_enabled"))
    if searching and continuous:
        pending = pending_downloads(ctx)
        minute = ctx.db.fetch_one(
            "SELECT COUNT(*) AS n FROM optimization_items WHERE status='search_sent' AND "
            "started_at>=?", (_since(1 / 60),))
        state["searches_last_minute"] = int(minute["n"] if minute else 0)
    from mediaguard.encoding import lanes

    # per baan (CPU en GPU apart): CPU-werk kan de GPU niet meer uithongeren
    budget = lanes.LaneBudget.load(ctx, buffer=False)
    reserve = int(ctx.config.value("optimization.staging_reserve_gb")) * GB
    # zelfde overslaanregels als de AV1-autopilot: net bekeken altijd (het bestand wordt
    # anders tijdens het kijken vervangen); continu ook eerdere resultaten en backoff
    watched: set[str] = set()
    known: set[str] = set()
    if any(r["action"] == "av1" for r in rows):
        from mediaguard.encoding.autopilot import _known_paths
        from mediaguard.mediaserver.service import watched_paths

        watched = watched_paths(ctx)
        known = _known_paths(ctx) if continuous else set()
    processed, deferred = 0, []
    for item in rows:
        context = loads(item.get("context_json"), {}) or {}
        chain = {"instance": item["instance_id"]} if item["instance_id"] else None
        action = item["action"]
        result: dict[str, Any] = {}
        status = item["status"]
        if action in SEARCH_ACTIONS and continuous:
            key = (item["instance_id"], item["media_kind"], item["provider_id"])
            if key in recent:
                status = "search_recent"
                result["reason"] = (f"In de afgelopen {SEARCH_COOLDOWN_HOURS} uur al gezocht; "
                                    "een volgende ronde zoekt opnieuw als het nog nodig is")
            elif not write_ok:  # zelfde poort als de AV1-autopilot
                deferred.append("bibliotheek nog vergrendeld")
                continue
            elif state["searches_last_minute"] >= CONTINUOUS_SEARCHES_PER_MIN:
                deferred.append("zoektempo (continu)")
                continue
            elif len(pending) >= CONTINUOUS_MAX_PENDING:
                deferred.append("max lopende downloads (continu)")
                continue
            elif min(state["staging_free_bytes"], free_bytes(item["path"])) - sum(pending) \
                    < reserve + int(item["est_bytes"] or 0):
                # zonder GB-per-dag-grens houdt de schijfreserve de schijf vrij; downloads
                # landen op de bibliotheekschijf, lopende downloads tellen mee
                deferred.append("onvoldoende schijfruimte (incl. reserve)")
                continue
            else:
                try:
                    result["command"] = await _search(ctx, item, context)
                    status = "search_sent"
                    recent.add(key)
                    pending.append(int(item["est_bytes"] or 0))
                    state["searches_last_minute"] += 1
                except Exception as exc:  # noqa: BLE001 - per item vastleggen
                    status, result["error"] = "failed", f"{type(exc).__name__}: {exc}"
        elif action in SEARCH_ACTIONS:
            from mediaguard.optimization.planner import downloads_confirmed

            if not downloads_confirmed(ctx, plan_id):
                deferred.append("wacht op akkoord voor downloaden")
                continue
            if state["active_downloads"] >= int(ctx.config.value(
                    "optimization.max_active_downloads", chain)):
                deferred.append("max actieve downloads bereikt")
                continue
            if state["searches_last_hour"] >= int(ctx.config.value(
                    "optimization.max_searches_per_hour", chain)):
                deferred.append("zoekquotum per uur bereikt")
                continue
            if state["bytes_today"] + int(item["est_bytes"] or 0) > int(ctx.config.value(
                    "optimization.max_gb_per_day", chain)) * GB:
                deferred.append("max GB per dag bereikt")
                continue
            try:
                result["command"] = await _search(ctx, item, context)
                status = "search_sent"
                state["searches_last_hour"] += 1
                state["bytes_today"] += int(item["est_bytes"] or 0)
            except Exception as exc:  # noqa: BLE001 - per item vastleggen
                status, result["error"] = "failed", f"{type(exc).__name__}: {exc}"
        elif action == "av1" and item["path"] in watched:
            status = "encode_skipped"
            result["reason"] = ("Kort geleden bekeken; MediaGuard zet het later naar AV1 om "
                                "(autopilot of een volgende ronde)")
        elif action == "av1" and item["path"] in known:
            status = "encode_skipped"
            result["reason"] = ("Eerder al aangeboden (afgekeurd, mislukt, bezig of in backoff); "
                                "de autopilot bepaalt of en wanneer het opnieuw mag")
        elif action == "av1":
            if not write_ok:
                deferred.append("bibliotheek nog vergrendeld")
                continue
            if not budget.has_room() or budget.refusals() >= lanes.MAX_LANE_FULL_PER_ROUND:
                deferred.append("max gelijktijdige encodes bereikt")
                continue
            if state["staging_free_bytes"] < reserve + int(item["size"] or 0):
                deferred.append("onvoldoende stagingruimte (incl. reserve)")
                continue
            try:
                refresh = ({"command": "RefreshMovie", "movieIds": [context["movie_id"]],
                            "movie_id": context["movie_id"]} if context.get("movie_id") else
                           {"command": "RescanSeries", "seriesId": context.get("series_id"),
                            "episode_ids": context.get("episode_ids") or []})
                job = await enc.submit(
                    ctx, path=item["path"], instance_id=item["instance_id"],
                    media_kind=item["media_kind"], provider_id=item["provider_id"],
                    series_id=context.get("series_id"), movie_id=context.get("movie_id"),
                    media_type=context.get("media_type"), actor=f"svc:optimize:{plan_id}",
                    refresh=refresh, avoid_lanes=budget.full_lanes())
                result["encoding_job_id"] = job.get("id")
                status = "encode_skipped" if job.get("status") == "skipped" else \
                    "encode_submitted"
                if status == "encode_submitted":
                    state["active_encodes"] += 1
                    budget.take(job.get("lane"))
                else:
                    result["reason"] = job.get("skip_reason")
            except enc.GateError as exc:
                if exc.code == "LANE_FULL":
                    # geen blokkade: blijft gepland en komt terug zodra die baan ruimte heeft
                    from mediaguard.encoding.autopilot import _remember_skip

                    _remember_skip(ctx, item["path"] or "", exc.code, exc.message)
                    budget.refused(exc.lane)
                    deferred.append("max gelijktijdige encodes bereikt")
                    continue
                status, result["error"] = "blocked", f"{exc.code}: {exc.message}"
        elif action == "verify":
            # Twijfel over de aflevering: de identiteitsautomatisering (opnieuw beoordelen,
            # AI-tiebreaker, bij zwak bewijs houden) handelt dit zelf af — geen gebruikerstaak.
            status = "auto_identity"
            result["reason"] = ("MediaGuard controleert dit zelf (identiteitscontrole, zo nodig "
                                "de AI-adviseur); bij zwak bewijs blijft het bestand staan")
        else:  # repair (dubbel/verkeerd gekoppeld): veilig laten staan, alleen ter info
            status = "kept_info"
            result["reason"] = "Bestand blijft staan; MediaGuard vervangt alleen bij sterk bewijs"
        ctx.db.execute(
            "UPDATE optimization_items SET status=?, result_json=?, started_at=? WHERE id=? "
            "AND status='planned'",  # een intussen afgesloten item blijft afgesloten
            (status, dumps(result), utcnow(), item["id"]))
        processed += 1
    remaining = ctx.db.fetch_one(
        "SELECT COUNT(*) AS n FROM optimization_items WHERE plan_id=? AND status='planned'",
        (plan_id,))
    left = int(remaining["n"] if remaining else 0)
    if left == 0:
        ctx.db.execute("UPDATE optimization_plans SET status='completed', updated_at=? "
                       "WHERE id=?", (utcnow(), plan_id))
    return {"processed": processed, "remaining": left,
            "waiting": sorted(set(deferred))[0] if deferred and not processed else None,
            "deferred": sorted(set(deferred))}

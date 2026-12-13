"""Uitvoering van een bevestigd optimalisatieplan, in batches en binnen limieten.

Respecteert: noodstop, tijdvenster, max actieve downloads, max GB/dag, zoekquota per
uur, max gelijktijdige encodes (CPU/GPU) en stagingreserve. Voor plannen van de continue
lus (``optimization.continuous``) vervallen de quota (tijdvenster, GB/dag, zoekopdrachten/uur,
akkoord voor downloaden); daar gelden: hooguit ``CONTINUOUS_SEARCHES_PER_MIN`` zoekopdrachten
per minuut, hooguit ``optimization.max_active_downloads`` lopende downloads (minstens 1), en
de schijfreserve op staging én de bibliotheekschijf (waar de downloads landen) met de lopende
downloads meegeteld. Noodstop, ``library.write_enabled``, encoderbanen en de poorten van de
encode blijven. Bestaande goede media blijft bruikbaar: zoeken vervangt pas na import, AV1
pas na verificatie + recovery-commit.

MG-148: twee onafhankelijke banen per plan. ``track="av1"`` (job ``optimize.run_av1``) kijkt
alleen naar de encodergrenzen en wacht nooit op downloads; ``track="search"`` (job
``optimize.run``) doet zoeken/vervangen/controleren. Downloads die op een blijvende
importblokkade staan (``wanted.stuck.blocked_download_ids``) tellen niet als lopend.
1.4.8: het aantal lopende downloads komt uit de live wachtrijen (``running_downloads``); de
eigen grab-administratie (``pending_downloads``) is alleen nog de terugval.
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
from mediaguard.wanted.stuck import blocked_download_ids

if TYPE_CHECKING:
    from mediaguard.context import AppContext

LOGGER = logging.getLogger(__name__)
GB = 1024**3
# continue modus: hetzelfde item niet elke ronde opnieuw laten zoeken (dubbele grabs)
SEARCH_COOLDOWN_HOURS = 24
# vaste grenzen van de continue modus (besluit regisseur 2026-12-02, bewust niet instelbaar)
CONTINUOUS_SEARCHES_PER_MIN = 6  # indexers niet in backoff jagen; ook geen golf na 24 uur
GRAB_WAIT_MIN = 10  # zolang na een zoekopdracht kan er nog een grab komen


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
    blocked = blocked_download_ids(ctx)
    return sum(1 for r in rows
               if (outcomes.get(str(r["download_id"] or "")) or {}).get("outcome")
               not in ("failed", "imported")
               and str(r["download_id"] or "").upper() not in blocked)


LIVE_ACTIVE = {"downloading", "queued", "stalled"}
LIVE_KEY = "optimization_live_downloads"
LIVE_FRESH_MIN = 10  # zo lang geldt de laatste live meting voor meldingen en limietstand


async def _arr_queues(ctx: AppContext) -> tuple[list[tuple[str, dict[str, Any]]], int]:
    """(instantie, wachtrijrij) van alle actieve MediaGuard-instanties, en hoeveel er
    antwoordden. Een instantie zonder API-sleutel is niet ingericht en telt niet."""
    from mediaguard.downloads.live import TIMEOUT
    from mediaguard.instances import registry

    out: list[tuple[str, dict[str, Any]]] = []
    answered = 0
    for inst in registry.list_instances(ctx):
        if inst.suspended or not ctx.secrets.get(registry.apikey_secret(inst.id)):
            continue
        try:
            async with registry.arr_client(ctx, inst.id, timeout=TIMEOUT) as client:
                queue = await client.queue(all_pages=True)
        except Exception:  # noqa: BLE001 - onbereikbaar: telt niet als bron
            LOGGER.info("wachtrij van %s niet bereikbaar voor de downloadteller", inst.id)
            continue
        answered += 1
        records = queue.get("records") if isinstance(queue, dict) else queue
        out += [(inst.id, r) for r in records or [] if isinstance(r, dict)]
    return out, answered


def _id_exprs(ctx: AppContext) -> tuple[str, str]:
    """SQL-expressies voor movie_id/series_id uit ``optimization_items.context_json`` (i)."""
    if ctx.db.DIALECT == "postgres":  # context_json is tekst; getypte waarde zoals json_extract
        pg = "(CASE WHEN i.context_json IS JSON THEN (i.context_json::jsonb ->> '{}')::bigint END)"
        return pg.format("movie_id"), pg.format("series_id")
    return ("json_extract(i.context_json,'$.movie_id')",
            "json_extract(i.context_json,'$.series_id')")


def _burst(ctx: AppContext, records: list[tuple[str, dict[str, Any]]]) -> list[int]:
    """Geschatte grootte van zoekopdrachten van de laatste ``GRAB_WAIT_MIN`` minuten waarvan
    de grab nog niet geland is en die nog geen download in de live wachtrij hebben: alleen in
    dat korte venster tellen ze mee (geen 50 zoekopdrachten tegelijk vóór de grabs landen)."""
    movie, series = _id_exprs(ctx)
    rows = ctx.db.fetch_dicts(  # noqa: S608 - vaste expressies
        "SELECT i.instance_id, i.est_bytes, i.context_json FROM optimization_items i WHERE "
        "i.status='search_sent' AND i.started_at>=? AND NOT EXISTS (SELECT 1 FROM "
        "release_provenance g WHERE g.instance_id=i.instance_id AND g.event_type='Grab' AND "
        f"g.received_at>=i.started_at AND (g.movie_id={movie} OR g.series_id={series}))",
        (_since(GRAB_WAIT_MIN / 60),))
    eps = {(iid, int(r["episodeId"])) for iid, r in records if r.get("episodeId")}
    movies = {(iid, int(r["movieId"])) for iid, r in records if r.get("movieId")}
    out = []
    for row in rows:
        c = loads(row.get("context_json"), {}) or {}
        iid = row["instance_id"]
        if (c.get("movie_id") and (iid, int(c["movie_id"])) in movies) or any(
                (iid, int(e)) in eps for e in c.get("episode_ids") or []):
            continue  # de download staat er al: die telt live
        out.append(int(row["est_bytes"] or 0))
    return out


async def running_downloads(ctx: AppContext) -> list[int] | None:
    """Openstaande bytes per download die NU loopt, uit de live wachtrijen van Sonarr/Radarr
    en de downloadclients (SABnzbd, qBittorrent; MediaGuard-categorieën), plus net verstuurde
    zoekopdrachten (``_burst``). Niet mee: geblokkeerde imports (``blocked_download_ids``) en
    dode 0%-torrents voorbij ``imports.stuck_after_hours``. Handmatig geïmporteerde of
    verwijderde downloads staan niet meer in de wachtrij en tellen dus ook niet (MG-148 A).
    None als geen enkele instantie of client antwoordt: dan geldt de eigen administratie."""
    from mediaguard.downloads import live
    from mediaguard.downloads.janitor import managed_categories
    from mediaguard.provisioning.store import load
    from mediaguard.wanted.stuck import expired_dead_ids

    records, arr_ok = await _arr_queues(ctx)
    try:
        items, errors = await live.client_downloads(ctx)
    except Exception:  # noqa: BLE001
        items, errors = [], [{"error": "onbekend"}]
    try:
        cfg = load(ctx)
        n_clients = sum(1 for dc in cfg.download_clients if dc.enabled)
        cats = managed_categories(ctx, cfg)
    except Exception:  # noqa: BLE001
        n_clients, cats = 0, set()
    if not arr_ok and not (items or n_clients > len(errors)):
        return None
    skip = blocked_download_ids(ctx) | expired_dead_ids(ctx, items)
    in_client = {str(i.get("download_id") or "").upper() for i in items} - {""}
    left: dict[str, int] = {}
    anonymous: list[int] = []
    for i in items:
        did = str(i.get("download_id") or "").upper()
        if i.get("status") not in LIVE_ACTIVE or did in skip or \
                (cats and str(i.get("category") or "") not in cats):
            continue
        if did:
            left[did] = int(i.get("size_left") or 0)
        else:
            anonymous.append(int(i.get("size_left") or 0))
    for _iid, r in records:  # alleen wat de clients niet (actueler) zelf tonen
        did = str(r.get("downloadId") or "").upper()
        state = str(r.get("trackedDownloadState") or "").lower()
        if not did or did in skip or did in in_client or did in left or \
                state not in ("", "downloading") or \
                str(r.get("status") or "").lower() in ("completed", "failed"):
            continue
        try:
            left[did] = max(0, int(float(r.get("sizeleft") or 0)))
        except (TypeError, ValueError):
            left[did] = 0
    return [*left.values(), *anonymous, *_burst(ctx, records)]


def _remember_live(ctx: AppContext, count: int | None) -> None:
    ctx.state_set(LIVE_KEY, {"at": utcnow(), "count": count})


def live_count(ctx: AppContext) -> int | None:
    """Aantal lopende downloads van de laatste live meting (``LIVE_FRESH_MIN``), anders None."""
    data = ctx.state_get(LIVE_KEY, {}) or {}
    if data.get("count") is None or str(data.get("at") or "") < _since(LIVE_FRESH_MIN / 60):
        return None
    return int(data["count"])


async def live_active_downloads(ctx: AppContext) -> int:
    """Downloads die NU lopen (``running_downloads``). Antwoordt geen enkele bron, dan de
    grabs van de laatste 6 uur zonder import."""
    running = await running_downloads(ctx)
    _remember_live(ctx, None if running is None else len(running))
    return active_downloads(ctx, hours=6) if running is None else len(running)


def _base_limits(ctx: AppContext, *, downloads: bool = True) -> dict[str, Any]:
    """Tellingen voor de grenzen; ``downloads=False`` (AV1-baan) telt geen downloads."""
    searches_hour = ctx.db.fetch_one(
        "SELECT COUNT(*) AS n FROM optimization_items WHERE status='search_sent' AND "
        "started_at >= ?", (_since(1),))
    bytes_today = ctx.db.fetch_one(
        "SELECT COALESCE(SUM(est_bytes),0) AS b FROM optimization_items WHERE status="
        "'search_sent' AND substr(started_at,1,10)=?", (_today(),))
    encodes = ctx.db.fetch_one(
        "SELECT COUNT(*) AS n FROM encoding_jobs WHERE status IN ('submitted','queued',"
        "'running','verifying','awaiting_commit')")
    return {
        "searches_last_hour": int(searches_hour["n"] if searches_hour else 0),
        "bytes_today": int(bytes_today["b"] if bytes_today else 0),
        "active_encodes": int(encodes["n"] if encodes else 0),
        "staging_free_bytes": _staging_free(ctx),
    } | ({"active_downloads": _running_count(ctx)} if downloads else {})


def _running_count(ctx: AppContext, continuous: bool = False) -> int:
    """Lopende downloads: de laatste live meting, anders de eigen administratie."""
    live = live_count(ctx)
    if live is not None:
        return live
    return len(pending_downloads(ctx)) if continuous else active_downloads(ctx)


def limits_state(ctx: AppContext, plan_id: int | None = None) -> dict[str, Any]:
    """Stand van de grenzen (dashboard, ``GET /plan``), met de encoderbanen en de laatste
    wachtreden per baan van ``plan_id`` (standaard: het lopende plan)."""
    from mediaguard.encoding import lanes

    budget = lanes.LaneBudget.load(ctx, buffer=False)
    row = ctx.db.fetch_one(
        "SELECT id, created_by FROM optimization_plans WHERE id=?", (plan_id,)) \
        if plan_id is not None else ctx.db.fetch_one(
        "SELECT id, created_by FROM optimization_plans WHERE status='running' "
        "ORDER BY id DESC LIMIT 1")
    waiting = (ctx.state_get(waiting_key(int(row["id"])), {}) or {}) if row else {}
    av1 = waiting_nl(waiting["av1"], ctx) if waiting.get("av1") else None
    downloads = waiting_nl(waiting["search"], ctx) if waiting.get("search") else None
    configured = int(ctx.config.value("optimization.max_active_downloads"))
    continuous = row is not None and row["created_by"] == CONTINUOUS_ACTOR
    return {
        **_base_limits(ctx),
        # continu geldt minstens 1; een handmatig plan houdt de ingestelde waarde (ook 0)
        "max_active_downloads": max(1, configured) if continuous else configured,
        "stuck_imports": len(blocked_download_ids(ctx)),
        "encodes_gpu_busy": int(budget.busy.get("gpu", 0)),
        "encodes_gpu_cap": int(budget.caps.get("gpu", 0)),
        "encodes_cpu_busy": int(budget.busy.get("cpu", 0)),
        "encodes_cpu_cap": int(budget.caps.get("cpu", 0)),
        "waiting_av1": av1,
        "waiting_downloads": downloads,
        "waiting_reason": "; ".join(f"{k}: {v}" for k, v in (("AV1", av1),
                                                              ("downloads", downloads)) if v)
        or None,
    }


def max_downloads(ctx: AppContext, chain: dict[str, str] | None = None) -> int:
    """Actieve downloadgrens (``optimization.max_active_downloads``), minstens 1."""
    return max(1, int(ctx.config.value("optimization.max_active_downloads", chain)))


def waiting_key(plan_id: int | None) -> str:
    return f"optimization_waiting:{plan_id}"


def progress_key(plan_id: int) -> str:
    return f"optimization_progress:{plan_id}"


def pending_downloads(ctx: AppContext) -> list[int]:
    """Geschatte grootte van zoekopdrachten (24 uur) die nog schijfruimte gaan kosten: nog
    geen grab binnen ``GRAB_WAIT_MIN``, of een grab zonder import of mislukking. Telt over
    alle batches en plannen heen.
    shortcut: koppelt grab aan item op serie/film (Arr-webhooks), niet per aflevering;
    per aflevering pas als de grab-provenance episode-ID's betrouwbaar per item heeft."""
    movie, series = _id_exprs(ctx)
    # een grab die op een blijvende importblokkade staat (IDENTITY_MISMATCH) loopt niet meer
    blocked = sorted(blocked_download_ids(ctx))
    skip = (" AND upper(g.download_id) NOT IN (" + ",".join("?" for _ in blocked) + ")") \
        if blocked else ""
    rows = ctx.db.fetch_all(  # noqa: S608 - alleen placeholders ingevoegd
        "SELECT i.est_bytes FROM optimization_items i WHERE i.status='search_sent' AND "
        "i.started_at>=? AND (i.started_at>=? OR EXISTS (SELECT 1 FROM release_provenance g "
        "WHERE g.instance_id=i.instance_id AND g.event_type='Grab' AND "
        f"g.received_at>=i.started_at AND (g.movie_id={movie} OR g.series_id={series}) AND "
        "NOT EXISTS (SELECT 1 FROM import_events m WHERE m.instance_id=g.instance_id AND "
        "m.download_id=g.download_id AND m.event_type IN ('Download','Upgrade')) AND NOT "
        "EXISTS (SELECT 1 FROM release_provenance f WHERE f.instance_id=g.instance_id AND "
        "f.download_id=g.download_id AND f.event_type IN ('DownloadFailed',"
        f"'DownloadIgnored')){skip}))",
        (_since(SEARCH_COOLDOWN_HOURS), _since(GRAB_WAIT_MIN / 60), *blocked))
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


LANE_WAIT = "max gelijktijdige encodes bereikt"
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
    "max lopende downloads (continu)": "er lopen al zoveel downloads als ingesteld; verder "
                                       "zodra er een is geïmporteerd",
    "onvoldoende schijfruimte (incl. reserve)": "te weinig vrije ruimte voor nog een download "
                                                "(lopende downloads meegeteld); verder zodra "
                                                "er ruimte is",
    "wacht op akkoord voor downloaden": "betere versies downloaden start pas als jij dat "
                                        "bevestigt; de AV1-omzetting loopt via de autopilot",
    "buiten tijdvenster": "buiten het ingestelde tijdvenster; verder binnen het venster",
}


DOWNLOAD_LIMITS = ("max actieve downloads bereikt", "max lopende downloads (continu)")


def waiting_nl(code: str, ctx: AppContext | None = None) -> str:
    text = WAITING_NL.get(code, code)
    if ctx is not None and code in DOWNLOAD_LIMITS:
        # de echte grens en tellingen, nooit een vaste waarde
        running = _running_count(ctx, code == DOWNLOAD_LIMITS[1])
        stuck = len(blocked_download_ids(ctx))
        extra = f"; {stuck} vast op import (tellen niet mee)" if stuck else ""
        return (f"er lopen al {running} downloads (grens {max_downloads(ctx)}{extra}); "
                "verder zodra er een is geïmporteerd")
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


TRACKS = ("all", "av1", "search")
# per baan: welke acties (SQL-voorwaarde op optimization_items.action)
TRACK_WHERE = {"all": "1=1", "av1": "action='av1'", "search": "action<>'av1'"}


def _left(ctx: AppContext, plan_id: int, track: str) -> int:
    row = ctx.db.fetch_one(
        f"SELECT COUNT(*) AS n FROM optimization_items WHERE plan_id=? AND "  # noqa: S608
        f"status='planned' AND {TRACK_WHERE[track]}", (plan_id,))
    return int(row["n"] if row else 0)


def _remember_waiting(ctx: AppContext, plan_id: int, track: str, code: str | None) -> None:
    data = dict(ctx.state_get(waiting_key(plan_id), {}) or {})
    for t in (("av1", "search") if track == "all" else (track,)):
        data[t] = code
    ctx.state_set(waiting_key(plan_id), data)


async def run_batch(ctx: AppContext, plan_id: int, track: str = "all") -> dict[str, Any]:
    """Eén batch van het plan. ``track``: 'av1' (alleen AV1, alleen encodergrenzen),
    'search' (zoeken/vervangen/controleren) of 'all' (beide, zoals vóór MG-148).
    ``remaining`` telt de items van deze baan; ``plan_remaining`` die van het hele plan."""
    if track not in TRACKS:
        raise ValueError(f"onbekende baan {track!r}")
    plan = ctx.db.fetch_one("SELECT status, created_by FROM optimization_plans WHERE id=?",
                            (plan_id,))
    if plan is None or plan["status"] != "running":
        return {"stopped": True, "reason": f"plan status {plan['status'] if plan else '?'}"}
    # eerst de eindtoestanden binnenhalen: plekken van afgeronde jobs komen zo direct vrij
    sync_items(ctx)
    if ctx.emergency_stopped():
        _remember_waiting(ctx, plan_id, track, "noodstop actief")
        return {"waiting": "noodstop actief", "processed": 0}
    # alleen plannen van de continue lus; uitzetten stopt een lopend continu plan niet
    continuous = plan["created_by"] == CONTINUOUS_ACTOR
    if not continuous and not in_window(ctx):
        _remember_waiting(ctx, plan_id, track, "buiten tijdvenster")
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
    rows: list[dict[str, Any]] = []
    if track != "search":
        scan = batch * (8 if _lanes.LaneBudget.load(ctx, buffer=False).full_lanes() else 1)
        rows += ctx.db.fetch_dicts(
            "SELECT * FROM optimization_items WHERE plan_id=? AND status='planned' "
            "AND action='av1' AND COALESCE(path,'') NOT IN (SELECT path FROM "
            "encoding_autopilot_skips WHERE code='LANE_FULL' AND retry_after>?) "
            "ORDER BY priority, id LIMIT ?", (plan_id, utcnow(), scan))
    if track != "av1":
        rows += ctx.db.fetch_dicts(
            "SELECT * FROM optimization_items WHERE plan_id=? AND status='planned' "
            "AND action<>'av1' ORDER BY priority, id LIMIT ?", (plan_id, batch))
    searching = any(r["action"] in SEARCH_ACTIONS for r in rows)
    # de AV1-baan kijkt nooit naar downloads: alleen stagingruimte uit de limietstand
    state = _base_limits(ctx, downloads=searching)
    if searching and not continuous:
        state["active_downloads"] = await live_active_downloads(ctx)
    recent = _recent_searches(ctx) if searching and continuous else set()
    # continu: zelfde poort als de AV1-autopilot, voor zoeken én encoderen
    write_ok = not continuous or bool(ctx.config.value("library.write_enabled"))
    if searching and continuous:
        live = await running_downloads(ctx)  # live wachtrij leidend (MG-148 A)
        _remember_live(ctx, None if live is None else len(live))
        pending = pending_downloads(ctx) if live is None else live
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
    known: dict[str, str] = {}
    states: dict[str, dict[str, Any]] = {}
    from mediaguard.encoding.autopilot import diag_budget, dir_skipped

    if any(r["action"] == "av1" for r in rows):
        from mediaguard.encoding.autopilot import known_reasons, retry_states
        from mediaguard.mediaserver.service import watched_paths

        watched = watched_paths(ctx)
        if continuous:
            states = retry_states(ctx)
            known = known_reasons(ctx, states)
    processed, deferred = 0, []
    encoder_down = False
    diag = diag_budget(ctx)  # begrensde diagnose van onleesbare bestanden per batch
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
            elif len(pending) >= max_downloads(ctx, chain):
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
            # 1.4.11: blijft een open planitem; de autopilot neemt het mee zodra het mag
            # (zelfde padstatus) en laat het item dan meebewegen
            status = "encode_skipped"
            # alleen bij backoff of poortweigering komt het vanzelf terug; niet bij klaar,
            # bezig of definitief afgekeurd (K2)
            again = (states.get(item["path"]) or {}).get("state") in (None, "wait")
            result["reason"] = (f"{known[item['path']]}. De autopilot biedt het vanzelf opnieuw "
                                "aan zodra dat mag" if again else known[item["path"]])[:500]
        elif action == "av1":
            if encoder_down:
                deferred.append("encoder onbereikbaar")
                continue
            if dir_skipped(diag, item["path"] or ""):
                deferred.append("map onleesbaar voor de encoder")  # andere mappen gaan voor
                continue
            if not write_ok:
                deferred.append("bibliotheek nog vergrendeld")
                continue
            if not budget.has_room() or budget.refusals() >= lanes.MAX_LANE_FULL_PER_ROUND:
                deferred.append(LANE_WAIT)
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
                diag["streak"].clear()
                status = "encode_skipped" if job.get("status") == "skipped" else \
                    "encode_submitted"
                if status == "encode_submitted":
                    state["active_encodes"] += 1
                    budget.take(job.get("lane"))
                else:
                    result["reason"] = job.get("skip_reason")
            except enc.GateError as exc:
                from mediaguard.encoding.autopilot import remember_gate_skip

                wide = await remember_gate_skip(ctx, item["path"] or "", exc, diag)
                if exc.code == "LANE_FULL":
                    # geen blokkade: blijft gepland en komt terug zodra die baan ruimte heeft
                    budget.refused(exc.lane)
                    deferred.append(LANE_WAIT)
                    continue
                if exc.code == "ENCODER_UNAVAILABLE" or wide:
                    # de encoder zelf is weg (of leest geen enkel bestand meer): gepland laten,
                    # niet elk item apart laten falen
                    encoder_down = True
                    deferred.append("encoder onbereikbaar")
                    continue
                if exc.code == "UNREADABLE_SOURCE":
                    # alleen dit bestand: overslaan met backoff, de autopilot meldt en herkanst
                    status = "encode_skipped"
                    result["reason"] = (f"Onleesbaar voor de encoder ({exc.message}); "
                                        "opnieuw na backoff")[:500]
                else:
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
    plan_left = _left(ctx, plan_id, "all")
    left = plan_left if track == "all" else _left(ctx, plan_id, track)
    if track == "av1" and left and not rows:  # alles net 'baan vol' (LANE_FULL): wachten
        deferred.append(LANE_WAIT)
    waiting = sorted(set(deferred))[0] if deferred and not processed else None
    _remember_waiting(ctx, plan_id, track, waiting if left else None)
    if processed:
        mark_progress(ctx, plan_id)
    if plan_left == 0:  # pas klaar als álle acties van het plan verwerkt zijn
        ctx.db.execute("UPDATE optimization_plans SET status='completed', updated_at=? "
                       "WHERE id=? AND status='running'", (utcnow(), plan_id))
        clear_progress(ctx, plan_id)
    else:
        watchdog(ctx, plan_id, plan_left)
    return {"processed": processed, "remaining": left, "plan_remaining": plan_left,
            "track": track, "waiting": waiting, "deferred": sorted(set(deferred))}


def _staging_free(ctx: AppContext) -> int:
    try:
        return shutil.disk_usage(ctx.settings.staging_dir).free \
            if ctx.settings.staging_dir.exists() else 0
    except OSError:
        return 0


# -- watchdog: stilstaand plan (MG-148) ------------------------------------------------------
def mark_progress(ctx: AppContext, plan_id: int) -> None:
    """Voortgang (of start/hervatten): klok opnieuw, meldingsvlag weg."""
    ctx.state_set(progress_key(plan_id), {"at": utcnow(), "notified": False})


def clear_progress(ctx: AppContext, plan_id: int) -> None:
    ctx.db.execute("DELETE FROM system_state WHERE key IN (?,?)",
                   (progress_key(plan_id), waiting_key(plan_id)))


def stall_cause(ctx: AppContext, plan_id: int) -> str:
    """Korte oorzaak voor de melding, uit de laatste wachtreden per baan."""
    waiting = ctx.state_get(waiting_key(plan_id), {}) or {}
    code = waiting.get("search")
    if code in DOWNLOAD_LIMITS:
        return f"wacht op downloads: {len(blocked_download_ids(ctx))} vast op import"
    for c in (code, waiting.get("av1")):
        if c:
            return waiting_nl(str(c), ctx)
    return "geen wachtreden bekend; het plan krijgt geen werk verwerkt"


def watchdog(ctx: AppContext, plan_id: int, remaining: int,
             now: datetime | None = None) -> bool:
    """Eén melding als een lopend plan ``optimization.stall_watchdog_hours`` niets verwerkte
    terwijl de AV1-wachtrij leeg is. True als er nu gemeld is."""
    from mediaguard.encoding import lanes

    now = now or datetime.now(UTC)
    prog = dict(ctx.state_get(progress_key(plan_id), {}) or {})
    at = None
    if prog.get("at"):
        at = datetime.fromisoformat(str(prog["at"]))
        at = at if at.tzinfo else at.replace(tzinfo=UTC)
    if at is None:  # plan van vóór de watchdog: klok start nu
        mark_progress(ctx, plan_id)
        return False
    hours = int(ctx.config.value("optimization.stall_watchdog_hours"))
    if remaining <= 0 or prog.get("notified") or now - at < timedelta(hours=hours):
        return False
    if lanes.LaneBudget.load(ctx, buffer=False).total_busy() > 0:
        return False  # de encoder heeft werk: geen stilstand
    from mediaguard.api.system import notify

    stalled = int((now - at).total_seconds() // 3600)
    notify(ctx, "warning", f"Optimalisatieplan #{plan_id} staat stil",
           f"Optimalisatieplan #{plan_id} verwerkt al {stalled} uur niets terwijl de "
           f"AV1-wachtrij leeg is ({stall_cause(ctx, plan_id)})", link="/kwaliteit",
           dedupe_key=f"optimization-stall|{plan_id}")
    ctx.state_set(progress_key(plan_id), {**prog, "notified": True})
    return True


def watchdog_tick(ctx: AppContext) -> int:
    """Voor de continue lus: ook een plan waarvan de job niet meer draait, wordt bewaakt, en
    een lopend plan met AV1-werk zonder AV1-job (gestorven, of plan van vóór de splitsing)
    krijgt die job terug (M2)."""
    from mediaguard.optimization.api import ensure_av1_job

    sent = 0
    for row in ctx.db.fetch_all("SELECT id FROM optimization_plans WHERE status='running'"):
        ensure_av1_job(ctx, int(row["id"]), "svc:optimize")
        sent += watchdog(ctx, int(row["id"]), _left(ctx, int(row["id"]), "all"))
    return sent

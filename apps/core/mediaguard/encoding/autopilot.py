"""AV1-autopilot: MediaGuard kiest, de encoder voert uit.

De AV1-engine maakt in de container zelf geen keuzes meer (geen eigen scans, beslissingen
of AI). Deze lus doet dat in core, met exact dezelfde beslisboom als het
optimalisatieplan (``optimization.planner.classify``: drempels per resolutie, profielen,
DV-/HDR-beleid) en dezelfde poorten als een handmatige encode (identiteit, sloten,
quarantainequotum, noodstop). Alleen als de bibliotheek is vrijgegeven
(``library.write_enabled``, na de overstap) worden er bestanden aangeboden.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import re
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from mediaguard import taskwatch
from mediaguard.audit import audit
from mediaguard.auth import Principal, require_operator, require_viewer
from mediaguard.context import AppContext, get_app_context
from mediaguard.db import utcnow
from mediaguard.downloads import paths as P
from mediaguard.encoding import lanes
from mediaguard.encoding import service as enc
from mediaguard.settings_registry import REGISTRY, SettingDef

LOGGER = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/encoding/autopilot", tags=["encoding"])
CATEGORY = "AV1"
# Bezet: alles wat ruimte in staging of een encoderplek inneemt
IN_FLIGHT = ("submitted", "queued", "running", "verifying", "awaiting_commit",
             "awaiting_activation", "handing_off", "handed_off")
# Een eerder resultaat voor hetzelfde pad: niet automatisch opnieuw (wel handmatig)
DONE_OR_BLOCKED = IN_FLIGHT + ("committed", "rejected", "failed", "skipped",
                               "conflict_review")
SKIP_HOURS = {"DUPLICATE": 6, "ALREADY_AV1": 24 * 7,
              "IDENTITY": 24, "LOCKED": 1, "ENCODER_UNAVAILABLE": 0.25,
              "ENCODER_ERROR": 6, "QUARANTINE_FULL": 1, "EMERGENCY_STOP": 0.25,
              "LANE_FULL": lanes.LANE_FULL_SKIP_HOURS, "UNREADABLE_SOURCE": 24,
              "ENCODER_UNREADABLE": 1}


def register_settings() -> None:
    REGISTRY.register(
        SettingDef("encoding.autopilot_enabled", "bool", True, CATEGORY,
                   "AV1-autopilot (MediaGuard kiest bestanden)",
                   "AV1 autopilot (MediaGuard picks files)",
                   help_nl="MediaGuard zoekt zelf de bestanden die AV1 waard zijn en stuurt ze "
                           "naar de encoder. Werkt pas als de bibliotheek is vrijgegeven (na de "
                           "overstap). De encoder maakt zelf geen keuzes."),
        SettingDef("encoding.autopilot_queue_depth", "int", 0, CATEGORY,
                   "Bestanden tegelijk bij de encoder (0 = automatisch)",
                   "Files queued at the encoder (0 = automatic)",
                   help_nl="Zoveel bestanden mogen in totaal tegelijk bij de encoder liggen "
                           "(wachtend of bezig). Automatisch = per baan (CPU en GPU) de "
                           "encodes tegelijk plus de voorraad hieronder.",
                   minimum=0, maximum=50, advanced=True),
        SettingDef("encoding.autopilot_lane_buffer", "int", 1, CATEGORY,
                   "Voorraad per baan (CPU en GPU)", "Queued extra per lane (CPU and GPU)",
                   help_nl="Zoveel bestanden mogen per baan klaarliggen naast de encodes die "
                           "al lopen. Werk voor de CPU (zoals Dolby Vision) kan zo nooit de "
                           "hele wachtrij vullen: de GPU krijgt altijd eigen werk.",
                   help_en="How many files may wait per lane on top of the running encodes, "
                           "so CPU-only work never fills the whole queue.",
                   minimum=0, maximum=10, advanced=True),
        SettingDef("encoding.autopilot_interval_minutes", "int", 10, CATEGORY,
                   "Interval AV1-autopilot", "AV1 autopilot interval",
                   minimum=1, maximum=1440, unit="min", advanced=True),
        SettingDef("encoding.autopilot_empty_rounds_alert", "int", 3, CATEGORY,
                   "Melding na zoveel lege autopilotrondes",
                   "Alert after this many empty autopilot rounds",
                   help_nl="Vindt de autopilot zoveel rondes achter elkaar geen enkel bestand "
                           "terwijl een lopend plan nog open AV1-items heeft, dan volgt één "
                           "melding met de oorzaak (backoff, afgekeurd, onleesbaar).",
                   minimum=1, maximum=1000, advanced=True),
    )


# Alleen deze bezetten een plek in de encoder. Resultaten die op plaatsing wachten
# (awaiting_activation e.d.) tellen NIET mee: 9 niet-geplaatste films vulden de hele
# wachtrijdiepte en hielden de autopilot 14 uur stil (rapport 3, R3).
ENCODER_BUSY = lanes.BUSY
AWAITING_PLACEMENT = ("awaiting_commit", "awaiting_activation", "handed_off")


def _count_status(ctx: AppContext, statuses: tuple[str, ...]) -> int:
    marks = ",".join("?" for _ in statuses)
    row = ctx.db.fetch_one(f"SELECT COUNT(*) AS n FROM encoding_jobs WHERE status IN ({marks})",
                           statuses)
    return int(row["n"] if row else 0)


def _in_flight(ctx: AppContext) -> int:
    return _count_status(ctx, ENCODER_BUSY)


def placement_backlog_cap(depth: int) -> int:
    """Zoveel resultaten mogen op plaatsing wachten voordat er geen nieuwe bij komen
    (werkruimte), ruim boven de wachtrijdiepte."""
    return max(20, depth * 4)


def next_round_at(ctx: AppContext) -> str | None:
    state = ctx.state_get("encoding_autopilot", {}) or {}
    return state.get("next_at")


def stalled_since(ctx: AppContext, *, threshold_minutes: int = 60) -> str | None:
    """Tijdstip sinds wanneer de AV1-omzetting stilstaat terwijl er werk is (None = loopt).

    Stil = geen encode bezig en de laatste indiening langer dan ``threshold_minutes``
    geleden, terwijl de laatste ronde nog kandidaten zag of een plan AV1-items heeft."""
    if blocked_reason(ctx) or _in_flight(ctx):
        return None
    last = ctx.state_get("encoding_autopilot_last_submit", None)
    if not last:
        return None
    state = ctx.state_get("encoding_autopilot", {}) or {}
    planned = ctx.db.fetch_one(
        "SELECT COUNT(*) AS n FROM optimization_items i JOIN optimization_plans p ON "
        "p.id=i.plan_id WHERE p.status='running' AND i.status='planned' AND i.action='av1'")
    if not int(state.get("candidates") or 0) and not int((planned or {"n": 0})["n"]):
        return None
    try:
        at = datetime.fromisoformat(str(last))
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    if datetime.now(UTC) - at < timedelta(minutes=threshold_minutes):
        return None
    return at.isoformat(timespec="seconds")


# Afgewezen door een opslag-/rechtenprobleem bij het vervangen (niet door de encode zelf):
# de encode was goed en mag opnieuw (eindige backoff, zie ``backoff_wait``).
ENV_ERROR_HINTS = ("PermissionError", "Operation not permitted", "Permission denied",
                   "[Errno 1]", "[Errno 13]", "[Errno 28]", "[Errno 30]", "No space left",
                   "Read-only file system", "Geen schrijfrechten", "Onvoldoende ruimte")
# Slaagt de schrijftest later wél voor de map van het bestand, dan was de oorzaak opgelost:
# meteen opnieuw, hooguit zo vaak (drie films in rapport 4, S7).
ENV_MAX_AFTER_PROBE = 5
# Onderbroken, niet kapot: container-stop/update, SIGTERM (ffmpeg 255), engine-herstart,
# encoder onbereikbaar of job kwijt, time-outs. Eerst kort opnieuw.
TRANSIENT_HINTS = ("hersteld na backendherstart", "onderbroken", "servicestop", "sigterm",
                   "exitcode 255", "exit code 255", "returncode 255", "kent deze job niet meer",
                   "niet bereikbaar", "onbereikbaar", "timeout", "timed out", "time-out",
                   "connecterror", "connection", "readerror", "remoteprotocolerror",
                   "http 502", "http 503", "http 504", "servicestop", "herstart",
                   # tijdelijke omstandigheden die de encoder zelf benoemt (verbeterpunt 28)
                   "geen ruimte meer op de cacheschijf", "te weinig werkgeheugen")
TRANSIENT_BACKOFF_MINUTES = (15, 30, 60)
# 1.4.11: elke backoff is eindig. 24 u → 48 u → 96 u → 168 u (grens), ook na vele pogingen.
BACKOFF_BASE_HOURS = 24
BACKOFF_MAX_HOURS = 24 * 7
# 'Te traag voor de CPU' (overgeslagen): geen fout en geen eindoordeel. De meting kan
# verstoord zijn (noodstop, andere zware taken); later opnieuw met dezelfde backoff.
SLOW_MARKER = "te traag voor de cpu"
USER_CANCEL = "door gebruiker geannuleerd"
# Annulering door MediaGuard zelf (service.cancel met een svc:-actor): een onderbreking, geen keuze.
SYSTEM_CANCEL = "geannuleerd door MediaGuard"
# Alleen een bewuste afkeuring op kwaliteit of winst is definitief (teksten van de encoder:
# uitvoerder.quality_rejection, bitrate-ondergrens, besparing). 'Kwaliteitsmeting mislukt'
# is een meetfout en valt hier bewust niet onder.
QUALITY_HINTS = ("kwaliteit te laag", "vmaf te laag", "ssim te laag", "onder de ondergrens",
                 "geen besparing", "besparing te klein", "te weinig besparing")
FAILURE_STATUSES = ("failed", "rejected", "cancelled")
# De engine annuleert een nog niet gestarte CPU-job als "Naar GPU" de afgekeurde job van hetzelfde
# bestand opnieuw plant (tekst uit services/encoder api.requeue). Die annulering is geen keuze en
# geen fout: ze telt niet mee, zodat een latere mislukking van de opvolger gewoon herkanst wordt.
REPLACED_MARK = "vervangen door job"
# Definitief afgekeurd: (code, reden). Alleen deze slaan permanent over (tot 'Opnieuw aanbieden').
PERMANENT_KINDS = {
    "quality": ("QUALITY", "Definitief afgekeurd op kwaliteit (VMAF/SSIM, bitrate-ondergrens "
                           "of te weinig besparing)"),
    "not_worth": ("NOT_WORTH", "Definitief overgeslagen door encoder of beleid (geen winst of "
                               "niet toegestaan)"),
    "declined": ("DECLINED", "Bewust afgewezen of afgebroken ('Origineel houden' of "
                             "'Afbreken')"),
    # na ROLLED_BACK_FINAL keer achter elkaar terugzetten na activatie (zie retry_states)
    "rolled_back_final": ("ROLLED_BACK_FINAL", "Definitief: na activatie herhaaldelijk "
                                               "teruggezet (AV1-versie bleef onvolledig)"),
}
# Zoveel keer achter elkaar 'na activatie teruggezet' en het bestand is definitief (tot
# 'Opnieuw aanbieden'): een deterministische afkeuring herhaalt zich anders elke 7 dagen stil.
ROLLED_BACK_FINAL = 3
# Eindige backoff: (code, reden).
BACKOFF_KINDS = {
    "transient": ("INTERRUPTED", "Onderbroken (herstart, time-out of encoder even weg)"),
    "environment": ("STORAGE_ERROR", "Opslag- of rechtenprobleem bij het vervangen"),
    "deterministic": ("ENCODE_FAILED", "Encode of controle mislukt"),
    "rolled_back": ("ROLLED_BACK", "Na activatie teruggezet (AV1-versie was niet compleet)"),
    "slow": ("TOO_SLOW", "Te traag voor de CPU"),
    "source_gone": ("SOURCE_GONE", "Bron was niet meer aanwezig (verplaatst of verwijderd)"),
}
# Deze tellen als AV1-fout in Problemen; teruggezet en te traag niet (rapport 4, S7; vp 28).
ERROR_KINDS = ("environment", "transient", "deterministic")
REQUEUE_KEY = "encoding_autopilot_requeue"  # {pad: hoogste job-id bij 'Opnieuw aanbieden'}


def environment_rejected(error: str | None) -> bool:
    return bool(error) and any(h in str(error) for h in ENV_ERROR_HINTS)


def classify_failure(status: str, error: str | None) -> str | None:
    """Soort uitkomst van een afgeronde job. Definitief: 'quality', 'not_worth', 'declined'.
    Eindige backoff: 'environment', 'transient', 'deterministic', 'rolled_back', 'slow'.
    None: geen afgeronde mislukking (loopt nog of is geplaatst)."""
    text = str(error or "")
    low = text.lower()
    if status == "skipped":
        if SLOW_MARKER in low:
            return "slow"
        if "bron niet meer aanwezig" in low:  # encoder: BronNietBeschikbaar
            return "source_gone"
        return "transient" if any(h in low for h in TRANSIENT_HINTS) else "not_worth"
    if status == "cancelled":
        # Alleen een aantoonbare systeemonderbreking wordt herkanst. Een lege reden, 'Afbreken'
        # in de wachtrij ('door gebruiker afgebroken'), 'Annuleren gevraagd' en 'Origineel
        # houden' zijn een keuze: definitief, tot 'Opnieuw aanbieden'.
        if USER_CANCEL not in text and (SYSTEM_CANCEL.lower() in low
                                        or any(h in low for h in TRANSIENT_HINTS)):
            return "transient"
        return "declined"
    if status not in ("failed", "rejected"):
        return None
    if "origineel teruggezet" in low:
        # teruggedraaid na plaatsing (o.a. 1.4.2-resultaten): systeemafkeuring, geen keuze
        return "rolled_back"
    if any(h in low for h in QUALITY_HINTS):
        return "quality"
    if status == "rejected" and environment_rejected(text):
        return "environment"
    if status == "failed" and (not text or any(h in low for h in TRANSIENT_HINTS)):
        return "transient"
    return "deterministic"


def backoff_wait(kind: str, attempts: int) -> timedelta:
    """Eindig en exponentieel: 24 u → 48 u → 96 u → 168 u (grens). Onderbrekingen eerst kort
    (15/30/60 min), daarna dezelfde reeks; nooit langer dan ``BACKOFF_MAX_HOURS``."""
    n = max(1, int(attempts))
    if kind == "transient":
        if n <= len(TRANSIENT_BACKOFF_MINUTES):
            return timedelta(minutes=TRANSIENT_BACKOFF_MINUTES[n - 1])
        n -= len(TRANSIENT_BACKOFF_MINUTES)
    return timedelta(hours=min(BACKOFF_BASE_HOURS * 2 ** min(n - 1, 16), BACKOFF_MAX_HOURS))


def _passing_probe_roots(ctx: AppContext) -> list[tuple[str, str]]:
    """(map, tijdstip) van mappen waar de laatste schrijftest (incl. titelmap) slaagde."""
    from mediaguard.recovery import probe

    state = ctx.state_get(probe.STATE_KEY, {}) or {}
    return [(str(r.get("path")), str(r.get("checked_at") or state.get("checked_at") or ""))
            for r in state.get("roots") or [] if r.get("ok") and r.get("path")]


def _probe_passed_since(roots: list[tuple[str, str]], path: str, since: str) -> bool:
    for root, at in roots:
        under = path == root or path.startswith(root.rstrip("/") + "/")
        if under and at and at > since:
            return True
    return False


def _reason(label: str, error: Any) -> str:
    return f"{label}: {str(error)[:300]}" if error else label


def retry_states(ctx: AppContext) -> dict[str, dict[str, Any]]:
    """Eén bron van waarheid per bronpad, voor autopilot, plan en UI.

    ``state``: 'busy' (loopt, wacht op plaatsing of beoordeling), 'done' (geplaatst),
    'permanent' (definitief afgekeurd), 'wait' (eindige backoff tot ``retry_after``) of
    'retry' (mag nu opnieuw). Verder ``code``, ``reason_nl``, ``attempts``, ``retry_after``,
    ``permanent``, ``disposition`` en ``exhausted`` (backoff staat op de grens van 7 dagen).
    Jobs van vóór 'Opnieuw aanbieden' (``REQUEUE_KEY``) tellen niet mee."""
    statuses = (*DONE_OR_BLOCKED, "cancelled")
    marks = ",".join("?" for _ in statuses)
    busy = (*IN_FLIGHT, "conflict_review")
    busy_marks = ",".join("?" for _ in busy)
    # Een handmatige proefkopie of DV-test telt alleen zolang hij loopt: mislukt hij, dan nooit
    # via _resubmit_due een productie-encode met vervanging (N7). Een proefkopie die de
    # autopilot of het plan zelf indiende (DV-beleid) is wél een eigen poging met backoff.
    rows = ctx.db.fetch_dicts(
        f"SELECT id, source_path, status, COALESCE(error, skip_reason) AS error, updated_at "  # noqa: S608
        f"FROM encoding_jobs WHERE status IN ({marks}) AND (status IN ({busy_marks}) OR "
        f"(trial_only=0 AND dv_test_id IS NULL) OR COALESCE(created_by,'') LIKE ?) "
        f"ORDER BY id", (*statuses, *busy, "svc:%"))
    requeued = ctx.state_get(REQUEUE_KEY, {}) or {}
    by_path: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        path = str(r["source_path"])
        if int(r["id"]) <= int(requeued.get(path) or 0):
            continue
        if r["status"] == "cancelled" and REPLACED_MARK in str(r["error"] or "").lower():
            continue
        by_path.setdefault(path, []).append(r)
    now = datetime.now(UTC)
    out: dict[str, dict[str, Any]] = {}
    probe_roots = _passing_probe_roots(ctx)
    for path, jobs in by_path.items():
        last = jobs[-1]
        running = [j for j in jobs if j["status"] in busy]
        if running:
            job = running[-1]
            out[path] = {"state": "busy", "code": "BUSY", "job_id": job["id"],
                         "job_status": job["status"],
                         "reason_nl": f"Bezig of wacht op plaatsing ({job['status']})",
                         "attempts": 0, "permanent": False, "disposition": "bezig",
                         "error": job["error"]}
            continue
        if last["status"] == "committed":
            out[path] = {"state": "done", "code": "DONE", "job_id": last["id"],
                         "reason_nl": "Al omgezet en geplaatst", "attempts": 0,
                         "permanent": False, "disposition": "klaar", "error": None}
            continue
        kind = str(classify_failure(str(last["status"]), last["error"]))
        # pogingen sinds de laatste geplaatste versie
        tail = jobs[max((i for i, j in enumerate(jobs) if j["status"] == "committed"),
                        default=-1) + 1:]
        kinds = [classify_failure(str(j["status"]), j["error"]) for j in tail]
        attempts = max(1, sum(1 for k in kinds if k in BACKOFF_KINDS))
        rolled = 0  # achter elkaar teruggezet, vanaf de laatste poging
        for k in reversed(kinds):
            if k != "rolled_back":
                break
            rolled += 1
        if rolled >= ROLLED_BACK_FINAL:
            kind = "rolled_back_final"
        if kind in PERMANENT_KINDS:
            code, label = PERMANENT_KINDS[kind]
            out[path] = {"state": "permanent", "kind": kind, "code": code,
                         "job_id": last["id"], "error": last["error"],
                         "reason_nl": _reason(label, last["error"]), "attempts": len(tail),
                         "permanent": True, "disposition": "afgekeurd", "retry_after": None}
            continue
        code, label = BACKOFF_KINDS.get(kind, BACKOFF_KINDS["deterministic"])
        try:
            at = datetime.fromisoformat(str(last["updated_at"]))
        except ValueError:
            at = now
        if at.tzinfo is None:
            at = at.replace(tzinfo=UTC)
        wait = backoff_wait(kind, attempts)
        due = at + wait
        info = {"kind": kind, "code": code, "job_id": last["id"], "error": last["error"],
                "attempts": attempts, "reason_nl": _reason(label, last["error"]),
                "permanent": False, "disposition": "backoff",
                "exhausted": wait >= timedelta(hours=BACKOFF_MAX_HOURS)}
        if kind == "environment" and attempts <= ENV_MAX_AFTER_PROBE \
                and _probe_passed_since(probe_roots, path, str(last["updated_at"])):
            stamp = now.isoformat(timespec="seconds")
            out[path] = {"state": "retry", "due": stamp, "retry_after": stamp,
                         "after_probe": True, **info}
            continue
        stamp = due.isoformat(timespec="seconds")
        out[path] = {"state": "retry" if due <= now else "wait", "due": stamp,
                     "retry_after": stamp, **info}
    return out


def _active_skips(ctx: AppContext) -> list[dict[str, Any]]:
    """Poortweigeringen die nu gelden. Ook oude rijen (1.4.9/1.4.10, bv. 30 dagen 'al AV1')
    gelden hooguit ``BACKOFF_MAX_HOURS`` na hun laatste wijziging."""
    oldest = (datetime.now(UTC) - timedelta(hours=BACKOFF_MAX_HOURS)).isoformat(
        timespec="seconds")
    return ctx.db.fetch_dicts(
        "SELECT path, code, reason_nl, retry_after, updated_at FROM encoding_autopilot_skips "
        "WHERE retry_after>? AND updated_at>?", (utcnow(), oldest))


def known_reasons(ctx: AppContext,
                  states: dict[str, dict[str, Any]] | None = None) -> dict[str, str]:
    """Paden die de autopilot (en een continu plan) nu níet aanbiedt, met de reden."""
    from mediaguard.mediaserver.service import watched_paths  # recent bekeken: nog niet
    from mediaguard.textfmt import time_nl

    states = retry_states(ctx) if states is None else states
    out: dict[str, str] = {}
    for path, st in states.items():
        if st["state"] == "retry":
            continue
        if st["state"] == "wait":
            out[path] = (f"Wacht op backoff tot {time_nl(st['retry_after'])} "
                         f"(poging {st['attempts']}): {st['reason_nl']}")
        else:
            out[path] = str(st["reason_nl"])
    for r in _active_skips(ctx):
        out.setdefault(str(r["path"]), f"Wacht tot {time_nl(r['retry_after'])}: "
                                       f"{r['reason_nl']}")
    for path in watched_paths(ctx):
        out.setdefault(path, "Kort geleden bekeken")
    return out


def _known_paths(ctx: AppContext) -> set[str]:
    return set(known_reasons(ctx))


# Per-bestand-problemen: elke herhaling verdubbelt de wachttijd (tot BACKOFF_MAX_HOURS).
DOUBLING_CODES = ("IDENTITY", "ENCODER_ERROR", "UNREADABLE_SOURCE")
# shortcut: het aantal pogingen van een poortweigering staat als "(poging N)" achter de reden
# (geen schemawijziging: houdt de 1.3.8-export gelijk); naar een kolom bij de volgende migratie.
_ATTEMPT_RE = re.compile(r" \(poging (\d+)\)$")


def skip_attempts(reason: Any) -> int:
    m = _ATTEMPT_RE.search(str(reason or ""))
    return int(m.group(1)) if m else 1


def _remember_skip(ctx: AppContext, path: str, code: str, reason: str) -> str:
    """Poortweigering vastleggen; geeft het tijdstip tot wanneer ze geldt."""
    hours = float(SKIP_HOURS.get(code, BACKOFF_BASE_HOURS))
    suffix = ""
    if code in DOUBLING_CODES:
        prev = ctx.db.fetch_one("SELECT code, reason_nl FROM encoding_autopilot_skips "
                                "WHERE path=?", (path,))
        attempts = skip_attempts(prev["reason_nl"]) + 1 \
            if prev is not None and prev["code"] == code else 1
        hours *= 2 ** min(attempts - 1, 16)
        suffix = f" (poging {attempts})"
    hours = min(hours, BACKOFF_MAX_HOURS)
    until = (datetime.now(UTC) + timedelta(hours=hours)).isoformat(timespec="seconds")
    text = _ATTEMPT_RE.sub("", reason)[:500 - len(suffix)] + suffix
    ctx.db.execute(
        "INSERT INTO encoding_autopilot_skips(path,code,reason_nl,retry_after,updated_at) "
        "VALUES (?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET code=excluded.code, "
        "reason_nl=excluded.reason_nl, retry_after=excluded.retry_after, "
        "updated_at=excluded.updated_at", (path, code, text, until, utcnow()))
    return until


# Begrensde diagnose van een onleesbaar bestand: hooguit zoveel per ronde, elk in een eigen
# werkdraad met een harde wachttijd (downloads.paths.run) en samen binnen een rondebudget.
DIAG_PER_ROUND = 10
DIAG_TIMEOUT_S = 20                   # ffprobe in core
DIAG_FILE_S = DIAG_TIMEOUT_S + 5      # hard per bestand (stat + ffprobe), ook bij D-state
DIAG_ROUND_S = 60                     # alle diagnoses van één ronde samen
# Onleesbaar zonder dat core een defect bevestigt, achter elkaar uit zoveel verschillende
# groepen (source_group): encoderbreed (één wortel zonder mount in de encoder legt de rest
# niet stil)
UNREADABLE_STREAK = 3
# Zoveel bestanden uit één groep onleesbaar voor de encoder voordat de groep wacht: één vreemd
# bestand bovenaan een wortel legt de rest van die wortel niet stil (dat wacht via zijn eigen rij)
ENCODER_GROUP_THRESHOLD = 2
ENCODER_SIDE = "De encoder kan dit bestand niet lezen, MediaGuard wel"
# Eigen code (per bestand, korte wachttijd zonder verdubbeling): de encoder leest het bestand
# niet, core wel; geen baan_vol/encoderstoring, wel zichtbaar in melding, backoff en plan
ENCODER_UNREADABLE = "ENCODER_UNREADABLE"
ENCODER_HINT = "mount, mediaroots of rechten van de encoder controleren"
UNREADABLE_CODES = ("UNREADABLE_SOURCE", ENCODER_UNREADABLE)


def library_roots(ctx: AppContext) -> list[str]:
    """Bekende bibliotheekwortels (hoofdmappen uit Sonarr/Radarr, ``MG_LIBRARY_ROOTS``),
    langste eerst. Alleen de database: geen I/O op shares."""
    rows = ctx.db.fetch_all("SELECT DISTINCT root_folder_path AS p FROM lib_items WHERE "
                            "COALESCE(root_folder_path,'')<>''")
    roots = {str(r["p"]).rstrip("/") for r in rows} | \
        {str(p).rstrip("/") for p in ctx.settings.library_roots}
    return sorted(roots - {""}, key=len, reverse=True)


def source_group(path: str, roots: list[str]) -> str:
    """Groep voor 'onleesbaar voor de encoder': de bibliotheekwortel (één map per film blijft
    zo één groep), anders de echte mount plus de eerste map eronder, anders de map zelf."""
    root = next((r for r in roots if P.under(path, r)), None)
    if root:
        return root
    mount, parent = P.mount_key(path), PurePosixPath(path).parent
    if P.under(str(parent), mount):  # echte submount (niet / of /tmp)
        return str(PurePosixPath(mount, *parent.relative_to(mount).parts[:1]))
    return str(parent)


def diag_budget(ctx: AppContext | None = None) -> dict[str, Any]:
    """Diagnosebudget voor één ronde (aantal, tijd, reeks onbevestigd onleesbaar, groepen die
    alleen de encoder niet leest met hun aantal, encoderbrede stop)."""
    roots = [] if ctx is None else library_roots(ctx)
    return {"left": DIAG_PER_ROUND, "deadline": time.monotonic() + DIAG_ROUND_S,
            "streak": [], "stop": False, "wide": False, "roots": roots,
            "groups": Counter() if ctx is None else _unreadable_counts(ctx, roots)}


def dir_skipped(diag: dict[str, Any], path: str) -> bool:
    """Al ``ENCODER_GROUP_THRESHOLD`` bestanden uit deze groep (``source_group``) die alleen de
    encoder niet leest (actieve rijen plus deze ronde): de rest van die groep overslaan."""
    return bool(path and diag["groups"]) and \
        diag["groups"][source_group(path, diag["roots"])] >= ENCODER_GROUP_THRESHOLD


def _unreadable_counts(ctx: AppContext, roots: list[str]) -> Counter[str]:
    """Aantal actieve ``ENCODER_UNREADABLE``-rijen per groep."""
    return Counter(source_group(str(r["path"]), roots) for r in _active_skips(ctx)
                   if r["code"] == ENCODER_UNREADABLE)


def _unreadable_groups(ctx: AppContext, roots: list[str]) -> set[str]:
    """Groepen met minstens ``ENCODER_GROUP_THRESHOLD`` actieve ``ENCODER_UNREADABLE``-rijen
    (N8): die bieden we niet aan tot de rijen verlopen, dus hooguit zoveel probes per groep per
    wachttijd."""
    return {g for g, n in _unreadable_counts(ctx, roots).items()
            if n >= ENCODER_GROUP_THRESHOLD}


def diagnose_source(path: str) -> tuple[str, str]:
    """Bestaat het bestand, hoe groot is het en wat zegt ffprobe (kort, met tijdslimiet).

    Oordeel: 'healthy' (bestaat en ffprobe in core leest een videostroom: het ligt aan de
    encoder), 'defect' (bestaat niet of ffprobe faalt: het ligt aan het bestand) of 'unknown'."""
    import os
    import shutil
    import subprocess

    try:
        size = os.stat(path).st_size
    except FileNotFoundError:
        return "bestand bestaat niet (meer)", "defect"
    except OSError as exc:
        return f"bestand niet te openen: {exc.strerror or exc}", "unknown"
    parts = [f"bestaat, {size / 1024**3:.1f} GB ({size} bytes)"]
    if not shutil.which("ffprobe"):
        return "; ".join([*parts, "ffprobe niet beschikbaar in core"]), "unknown"
    try:
        # 'file:' zodat een pad nooit als optie of protocol wordt gelezen
        run = subprocess.run(  # noqa: S603 - vaste argumenten, geen shell
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "format=format_name,duration:stream=codec_type", "-of", "compact=p=0",
             f"file:{path}"],
            capture_output=True, text=True, timeout=DIAG_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        return "; ".join([*parts, f"ffprobe gaf na {DIAG_TIMEOUT_S} s geen antwoord"]), "unknown"
    except OSError as exc:
        return "; ".join([*parts, f"ffprobe niet te starten: {exc}"]), "unknown"
    said = " | ".join((run.stderr or run.stdout or "").split("\n")).strip(" |")
    parts.append(f"ffprobe (code {run.returncode}): {said[-300:] or 'geen uitvoer'}")
    healthy = run.returncode == 0 and "video" in (run.stdout or "")
    return "; ".join(parts), "healthy" if healthy else "defect"


async def _diagnose(path: str, diag: dict[str, Any] | None) -> tuple[str, str | None]:
    """Diagnose met harde wachttijd per bestand en per ronde; nooit op de event loop en
    nooit onbeperkt in de gedeelde threadpool (een hangende share houdt hooguit één eigen
    daemon-draad vast). Oordeel None: niet gediagnosticeerd (budget op)."""
    if diag is not None:
        if diag["left"] <= 0:
            return "diagnose volgt in een volgende ronde", None
        diag["left"] -= 1
    try:
        text, verdict = await P.run_async(
            diagnose_source, path, timeout=DIAG_FILE_S,
            deadline=None if diag is None else diag["deadline"], key=path)
    except P.RoundLimit:
        return "diagnose volgt in een volgende ronde (tijdbudget van deze ronde op)", None
    except P.PathTimeout:
        return f"diagnose: geen antwoord binnen {DIAG_FILE_S:g} s (share hangt?)", "unknown"
    except OSError as exc:
        return f"diagnose mislukt: {exc}", "unknown"
    return f"diagnose: {text}", verdict


def skip_plan_items(ctx: AppContext, path: str, reason: str) -> int:
    """Per-bestand-weigering: open items van lopende plannen op 'encode_skipped' met de
    actuele reden (niet stil op een oude 'blocked'-tekst)."""
    from mediaguard.db import dumps

    marks = ",".join("?" for _ in PLAN_OPEN)
    return ctx.db.execute(
        f"UPDATE optimization_items SET status='encode_skipped', result_json=?, "  # noqa: S608
        f"finished_at=? WHERE action='av1' AND path=? AND status IN ({marks}) AND "
        f"{_RUNNING_PLAN}", (dumps({"reason": reason[:500], "by": "svc:av1-autopilot"}),
                             utcnow(), path, *PLAN_OPEN))


def _skip_for_file(ctx: AppContext, path: str, code: str, reason: str) -> None:
    from mediaguard.textfmt import time_nl

    until = _remember_skip(ctx, path, code, reason)
    skip_plan_items(ctx, path, f"Wacht tot {time_nl(until)}: {reason}")


async def remember_gate_skip(ctx: AppContext, path: str, exc: Any,
                             diag: dict[str, Any] | None = None) -> bool:
    """Poortweigering onthouden; een onleesbaar bestand krijgt er een diagnose bij.

    Leest core het bestand wel (oordeel 'healthy'), dan krijgt alleen dat bestand een korte
    wachttijd zonder verdubbeling (``ENCODER_UNREADABLE``); vanaf het tweede zo'n bestand in
    die groep slaat de ronde de rest van de groep over (``dir_skipped``). True: bestanden uit
    minstens ``UNREADABLE_STREAK`` verschillende groepen achter elkaar onleesbaar zonder defect
    in core; dat is encoderbreed (kapotte ffprobe), de aanroeper stopt de ronde en
    ``diag['wide']`` wordt gezet."""
    code, reason = str(exc.code), str(exc.message)
    streak: list[str] = [] if diag is None else diag["streak"]
    roots: list[str] = [] if diag is None else diag["roots"]
    if code != "UNREADABLE_SOURCE" or not path:
        streak.clear()
        if code in GLOBAL_SKIPS or not path:
            _remember_skip(ctx, path, code, reason)
        else:
            _skip_for_file(ctx, path, code, reason)
        return False
    text, verdict = await _diagnose(path, diag)
    if verdict == "defect":
        streak.clear()
    elif verdict in ("healthy", "unknown"):
        streak.append(path)
    if len({source_group(p, roots) for p in streak}) >= UNREADABLE_STREAK:
        why = (f"{len(streak)} bestanden uit verschillende bibliotheekmappen achter elkaar "
               "onleesbaar voor "
               "de encoder zonder dat MediaGuard een defect ziet: waarschijnlijk een "
               "encoderprobleem")
        for p in streak:
            _remember_skip(ctx, p, "ENCODER_UNAVAILABLE",
                           f"{why}: {reason} — {text}" if p == path else why)
        streak.clear()
        if diag is not None:
            diag["wide"] = True
        return True
    if verdict == "healthy":
        if diag is not None:
            diag["groups"][source_group(path, roots)] += 1
        _skip_for_file(ctx, path, ENCODER_UNREADABLE,
                       f"{ENCODER_SIDE} ({ENCODER_HINT}; geen defect bestand): {reason} — {text}")
        return False
    _skip_for_file(ctx, path, code, f"{reason} — {text}")
    return False


def queue_depth(ctx: AppContext) -> int:
    """Ingesteld aantal, of automatisch: per baan de encodes tegelijk plus de voorraad
    (rapport 6/7/8: één gezamenlijke grens liet CPU-werk de GPU uithongeren)."""
    explicit = int(ctx.config.value("encoding.autopilot_queue_depth"))
    return explicit if explicit > 0 else max(1, sum(lanes.lane_caps(ctx).values()))


def blocked_reason(ctx: AppContext) -> str | None:
    """Waarom de autopilot nu niets aanbiedt (None = mag)."""
    from mediaguard.recovery.release_check import quota_exceeded

    if not bool(ctx.config.value("encoding.autopilot_enabled")):
        return "uitgeschakeld"
    if ctx.emergency_stopped():
        return "noodstop actief"
    if not bool(ctx.config.value("library.write_enabled")):
        return "bibliotheek nog vergrendeld (vóór de overstap)"
    if quota_exceeded(ctx):
        return "quarantaine vol"
    return None


SCAN_BATCH = 4000


def _pick_candidates(ctx: AppContext, free: int,
                     cpu_full: bool = False) -> list[Any]:
    """Grootste niet-AV1-bestanden eerst, in porties van ``SCAN_BATCH`` met een doorlopende
    cursor: per ronde hooguit een paar duizend bestanden beoordelen (was: de hele
    bibliotheek, ~10 s per ronde bij 100k bestanden). Stopt zodra er genoeg kandidaten zijn;
    na het einde begint de cursor weer bij de grootste bestanden."""
    import os

    from mediaguard.optimization.planner import classify
    from mediaguard.optimization.provider import get_provider
    from mediaguard.recovery import probe

    known = _known_paths(ctx)
    failing = [str(r["path"]) for r in probe.status(ctx)["failing"]]
    want = max(free * 20, 20)
    roots = library_roots(ctx)
    held_groups = _unreadable_groups(ctx, roots)

    def held(path: str) -> bool:  # N8: zo'n groep vult het venster niet
        return bool(held_groups) and source_group(path, roots) in held_groups

    # 1.4.11: eerst de open AV1-items van lopende plannen (ook 'encode_skipped'), zodat plan en
    # autopilot hetzelfde werk zien, ongeacht waar de bibliotheekcursor staat.
    candidates: list[Any] = _plan_candidates(ctx, known, failing, want, held)
    if len(candidates) >= want:
        return _order(candidates, cpu_full)
    known |= {c.item.path for c in candidates}
    state = ctx.state_get("encoding_autopilot_cursor", {}) or {}
    offset = int(state.get("offset") or 0)
    seen = 0
    provider = get_provider(ctx)
    batch = list(provider.items(ctx, {"av1_candidates": True, "stat": False,
                                      "limit": SCAN_BATCH, "offset": offset}))
    if not batch and offset:
        offset = 0
        batch = list(provider.items(ctx, {"av1_candidates": True, "stat": False,
                                          "limit": SCAN_BATCH, "offset": 0}))
    for item in batch:
        seen += 1
        if not item.path or item.path in known or not item.has_file or held(item.path):
            continue
        if failing and any(probe._under(item.path, root) for root in failing):
            continue  # schrijftest van die map faalt: vervangen zou toch niet lukken
        c = classify(ctx, item)
        if c.action != "av1":
            continue
        # hardlinks (seeding) pas controleren voor echte kandidaten: één stat i.p.v. 100k
        if item.nlink is None:
            try:
                item.nlink = os.stat(item.path).st_nlink
            except OSError:
                item.nlink = None
            if (item.nlink or 1) > 1:
                c = classify(ctx, item)
                if c.action != "av1":
                    continue
        candidates.append(c)
        if len(candidates) >= want:
            break
    # cursor verder (of terug naar het begin als de portie niet vol was)
    next_offset = offset + seen if len(batch) >= SCAN_BATCH or seen < len(batch) else 0
    ctx.state_set("encoding_autopilot_cursor", {"offset": next_offset})
    return _order(candidates, cpu_full)


def _order(candidates: list[Any], cpu_full: bool) -> list[Any]:
    candidates.sort(key=lambda c: (c.priority, -c.est_saving))
    if cpu_full:
        # CPU zit vol: eerst wat waarschijnlijk naar de GPU kan (geen DV/HDR10+). Alleen de
        # volgorde; de encoder bepaalt de echte baan.
        candidates.sort(key=lambda c: lanes.likely_cpu(c.item))
    return candidates


# Open AV1-planitems: nog niet omgezet, wat er ook eerder mee gebeurde. De padstatus
# (retry_states, poortweigeringen) beslist of ze nu mogen.
PLAN_OPEN = ("planned", "encode_skipped", "blocked", "encode_failed", "encode_rejected",
             "encode_cancelled")
_DV_HINT = re.compile(r"\b(DV|DoVi|HDR10\+|HDR10Plus)\b", re.IGNORECASE)
_RUNNING_PLAN = "plan_id IN (SELECT id FROM optimization_plans WHERE status='running')"


def _plan_rows(ctx: AppContext) -> list[dict[str, Any]]:
    marks = ",".join("?" for _ in PLAN_OPEN)
    return ctx.db.fetch_dicts(
        f"SELECT * FROM optimization_items WHERE {_RUNNING_PLAN} AND action='av1' AND "  # noqa: S608
        f"status IN ({marks}) AND COALESCE(path,'')<>'' "
        f"ORDER BY priority, est_saving_bytes DESC, id", PLAN_OPEN)


def _plan_candidates(ctx: AppContext, known: set[str], failing: list[str],
                     want: int, held: Any = lambda _p: False) -> list[Any]:
    from mediaguard.db import loads
    from mediaguard.optimization.planner import Classified
    from mediaguard.optimization.provider import LibraryItem
    from mediaguard.recovery import probe

    out: list[Any] = []
    seen: set[str] = set()
    for r in _plan_rows(ctx):
        path = str(r["path"])
        if path in seen or path in known or held(path):
            continue
        if failing and any(probe._under(path, root) for root in failing):
            continue  # schrijftest van die map faalt: vervangen zou toch niet lukken
        seen.add(path)
        c = loads(r.get("context_json"), {}) or {}
        item = LibraryItem(
            instance_id=r["instance_id"], media_kind=r["media_kind"],
            provider_id=str(r["provider_id"] or ""), title=r["title"] or "", path=path,
            size=r["size"], media_type=c.get("media_type"), series_id=c.get("series_id"),
            movie_id=c.get("movie_id"), episode_ids=list(c.get("episode_ids") or []),
            # alleen voor de volgorde bij een volle CPU; de encoder kiest de echte baan
            dynamic_range="DV" if _DV_HINT.search(path) else "")
        out.append(Classified(item, "av1", int(r["priority"]), str(r["reason_nl"]),
                              int(r["est_bytes"] or 0), int(r["est_saving_bytes"] or 0)))
        if len(out) >= want:
            break
    return out


def link_plan_items(ctx: AppContext, path: str, job: dict[str, Any]) -> int:
    """De autopilot diende ``path`` in (of het loopt al): open items van lopende plannen
    volgen die job; ``runner.sync_items`` zet ze daarna op hun eindstatus."""
    from mediaguard.db import dumps

    if not path or not job.get("id"):
        return 0
    skipped = job.get("status") == "skipped"
    result: dict[str, Any] = {"encoding_job_id": job["id"], "by": "svc:av1-autopilot"}
    if skipped:
        result["reason"] = job.get("skip_reason")
    marks = ",".join("?" for _ in PLAN_OPEN)
    return ctx.db.execute(
        f"UPDATE optimization_items SET status=?, result_json=?, started_at=?, "  # noqa: S608
        f"finished_at=NULL WHERE action='av1' AND path=? AND status IN ({marks}) AND "
        f"{_RUNNING_PLAN}", ("encode_skipped" if skipped else "encode_submitted",
                             dumps(result), utcnow(), path, *PLAN_OPEN))


def sync_plan_items(ctx: AppContext, states: dict[str, dict[str, Any]]) -> int:
    """Open planitems waarvan het bestand al bezig of geplaatst is, laten meebewegen."""
    from mediaguard.optimization.runner import sync_items

    changed = 0
    items: dict[str, set[str]] = {}
    for r in _plan_rows(ctx):
        items.setdefault(str(r["path"]), set()).add(str(r["status"]))
    for path, item_states in items.items():
        st = states.get(path)
        if not st or st["state"] not in ("busy", "done"):
            continue
        if st.get("job_status") == "conflict_review" and item_states == {"encode_rejected"}:
            continue  # al op zijn eindstatus (sync_items); niet elke ronde heen en weer
        changed += link_plan_items(ctx, path, {"id": st["job_id"]})
    if changed:
        sync_items(ctx)
    return changed


async def tick(ctx: AppContext) -> dict[str, Any]:
    """Eén ronde: vul de encoderwachtrij per baan aan (CPU en GPU apart begrensd)."""

    reason = blocked_reason(ctx)
    if reason:
        return {"submitted": 0, "waiting": reason}
    depth = queue_depth(ctx)
    if not enc.canary_passed(ctx):
        depth = 1  # voorzichtige start: één tegelijk tot de eerste conversies geslaagd zijn
    budget = lanes.LaneBudget.load(ctx, depth=depth)
    if not budget.has_room():
        return {"submitted": 0, "waiting": "encoder heeft genoeg werk", "lanes": budget.view()}
    awaiting = _count_status(ctx, AWAITING_PLACEMENT)
    if awaiting >= placement_backlog_cap(depth):
        return {"submitted": 0, "waiting": f"{awaiting} omgezette bestanden wachten op "
                                           "plaatsing; nieuwe pas als die geplaatst zijn"}
    sync_plan_items(ctx, retry_states(ctx))
    diag = diag_budget(ctx)
    # Eerst bestanden die nu opnieuw mogen (bv. PermissionError en de schrijftest slaagt
    # weer): niet wachten tot de bibliotheekscan ze toevallig weer tegenkomt (rapport 5, T8).
    retried, skipped = await _resubmit_due(ctx, budget, diag)
    if not budget.has_room() or diag["stop"]:
        _note_submit(ctx, retried)
        return {"submitted": retried, "retried": retried, "skipped": skipped,
                "candidates": 0, "lanes": budget.view(), "encoder_wide": diag["wide"]}
    # De selectie leest de hele bibliotheek en draait daarom buiten de event loop (was:
    # ~17 s geblokkeerd per ronde bij 100k bestanden; hooks en UI stonden dan stil).
    candidates = await asyncio.to_thread(_pick_candidates, ctx, budget.free_total(),
                                         "cpu" in budget.full_lanes())
    submitted = tried = 0
    complete = False
    for c in candidates:
        if not budget.has_room() or budget.refusals() >= lanes.MAX_LANE_FULL_PER_ROUND:
            break
        tried += 1
        it = c.item
        if dir_skipped(diag, it.path or ""):
            continue  # map onleesbaar voor de encoder: andere mappen gaan voor
        refresh = ({"command": "RefreshMovie", "movieIds": [it.movie_id],
                    "movie_id": it.movie_id} if it.movie_id else
                   {"command": "RescanSeries", "seriesId": it.series_id,
                    "episode_ids": it.episode_ids})
        try:
            job = await enc.submit(
                ctx, path=it.path or "", instance_id=it.instance_id, media_kind=it.media_kind,
                provider_id=it.provider_id, series_id=it.series_id, movie_id=it.movie_id,
                media_type=it.media_type, actor="svc:av1-autopilot", refresh=refresh,
                avoid_lanes=budget.full_lanes())
        except enc.GateError as exc:
            wide = await remember_gate_skip(ctx, it.path or "", exc, diag)
            skipped += 1
            if exc.code == "LANE_FULL":
                budget.refused(exc.lane)
                continue  # zoek door naar werk voor de baan met ruimte
            if wide or exc.code in STOP_CODES:
                break  # geldt voor alles: deze ronde stoppen (een defect bestand niet)
            continue
        diag["streak"].clear()
        link_plan_items(ctx, it.path or "", job)
        if job.get("status") != "skipped":
            submitted += 1
            budget.take(job.get("lane"))
    else:
        complete = True
    _note_submit(ctx, submitted + retried)
    # Kandidaten die waarschijnlijk naar de GPU kunnen maar deze ronde niet aan de beurt
    # kwamen. Alleen die maken een stilstaande GPU een probleem; zijn ze er niet, dan is
    # al het gevonden werk CPU-werk (bv. Dolby Vision) en volgt geen pushmelding.
    gpu_left = sum(1 for c in candidates[tried:] if not lanes.likely_cpu(c.item))
    # 'complete': de ronde zag alle kandidaten of stopte alleen omdat de banen vol zijn (niet
    # door een encoderstoring); pas dan mag de melding over onleesbare bestanden weg (K7)
    return {"submitted": submitted + retried, "retried": retried, "skipped": skipped,
            "candidates": len(candidates), "gpu_left": gpu_left, "lanes": budget.view(),
            "encoder_wide": diag["wide"], "complete": complete or not budget.has_room()
            or budget.refusals() >= lanes.MAX_LANE_FULL_PER_ROUND}


def _note_submit(ctx: AppContext, submitted: int) -> None:
    if submitted:
        ctx.state_set("encoding_autopilot_last_submit", utcnow())
        audit(ctx.db, actor="svc:av1-autopilot", action="encoding.autopilot",
              target_type="encoding", target_id=None, new_value={"submitted": submitted})


RETRY_ORDER = {"environment": 0, "transient": 1, "deterministic": 2, "rolled_back": 3,
               "slow": 4, "source_gone": 5}
EXISTS_TIMEOUT_S = 5.0  # bestaat het bestand nog (eigen werkdraad, harde wachttijd)
# Gelden voor alles: de ronde stopt (een onleesbaar bestand niet).
STOP_CODES = ("ENCODER_UNAVAILABLE", "EMERGENCY_STOP", "QUARANTINE_FULL")


async def _resubmit_due(ctx: AppContext, budget: lanes.LaneBudget | int,
                        diag: dict[str, Any] | None = None) -> tuple[int, int]:
    """Paden met retry-status direct opnieuw indienen, met de gegevens van de vorige job.
    Houdt de ruimte per baan aan (een getal = alleen een totaal, voor oude aanroepers).
    Zet ``diag['stop']`` als de ronde moet stoppen (encoder weg, noodstop, quarantaine)."""
    diag = diag_budget() if diag is None else diag
    if isinstance(budget, int):
        budget = lanes.LaneBudget(caps={"cpu": budget, "gpu": budget},
                                  busy={"cpu": 0, "gpu": 0}, depth=budget)

    due = [(p, st) for p, st in retry_states(ctx).items() if st.get("state") == "retry"]
    due.sort(key=lambda x: (RETRY_ORDER.get(str(x[1].get("kind")), 9), x[1]["job_id"]))
    skips = {r["path"] for r in _active_skips(ctx)}
    done = skipped = 0
    for path, st in due:
        if not budget.has_room() or budget.refusals() >= lanes.MAX_LANE_FULL_PER_ROUND:
            break
        if path in skips or dir_skipped(diag, path):
            continue
        last = enc.get_job(ctx, int(st["job_id"])) or {}
        if last.get("lane") in budget.full_lanes():
            continue  # vorige keer op een baan die nu vol zit: eerst werk voor de andere (K8)
        try:  # nooit een stat op de event loop: een hangende share bevriest anders de kern
            if not await asyncio.to_thread(P.exists, path, timeout=EXISTS_TIMEOUT_S):
                continue
        except OSError:
            continue  # hangt of onbereikbaar: deze ronde niet
        meta = last.get("decision") or {}
        try:
            job = await enc.submit(
                ctx, path=path, instance_id=last.get("instance_id"),
                media_kind=last.get("media_kind"), provider_id=last.get("provider_id"),
                series_id=meta.get("series_id"), movie_id=meta.get("movie_id"),
                actor="svc:av1-autopilot", refresh=meta.get("refresh") or None,
                avoid_lanes=budget.full_lanes())
        except enc.GateError as exc:
            wide = await remember_gate_skip(ctx, path, exc, diag)
            skipped += 1
            if exc.code == "LANE_FULL":
                budget.refused(exc.lane)
                continue
            if wide or exc.code in STOP_CODES:
                diag["stop"] = True
                break
            continue
        diag["streak"].clear()
        link_plan_items(ctx, path, job)
        if job.get("status") != "skipped":
            done += 1
            budget.take(job.get("lane"))
            audit(ctx.db, actor="svc:av1-autopilot", action="encoding.retry",
                  target_type="encoding_job", target_id=job.get("id"),
                  instance_id=last.get("instance_id"),
                  reason=f"Opnieuw na eerdere fout ({st.get('kind')}): "
                         f"{str(st.get('error') or '')[:200]}")
    return done, skipped


UNREADABLE_KEY = "av1-autopilot-onleesbaar"
WIDE_KEY = "av1-encoder-probe-wide"
EMPTY_KEY = "av1-autopilot-lege-rondes"
EMPTY_STATE = "encoding_autopilot_empty_rounds"
# wereldwijde omstandigheden, geen eigenschap van het bestand: niet in het overzicht per bestand
GLOBAL_SKIPS = ("LANE_FULL", "EMERGENCY_STOP", "QUARANTINE_FULL", "ENCODER_UNAVAILABLE")


ROUND_BUSY = "er loopt al een autopilotronde"


async def run_round(ctx: AppContext) -> dict[str, Any]:
    """Eén ronde plus de meldingen die erbij horen (onleesbare bestanden, lege rondes).
    Nooit twee rondes tegelijk (lus, 'Nu proberen', 'Opnieuw aanbieden'): de baangrenzen
    gelden per ronde."""
    lock = ctx.services.setdefault("encoding_autopilot_round_lock", asyncio.Lock())
    if lock.locked():
        return {"submitted": 0, "waiting": ROUND_BUSY}
    async with lock:
        result = await tick(ctx)
        try:
            notify_unreadable(ctx, result)
            notify_encoder_wide(ctx, result)
            watch_empty_rounds(ctx, result)
        except Exception:  # noqa: BLE001 - een melding mag de ronde nooit laten mislukken
            LOGGER.exception("autopilotmeldingen mislukt")
        return result


def notify_unreadable(ctx: AppContext, result: dict[str, Any] | None = None) -> int:
    """Eén gegroepeerde melding met alle onleesbare bestanden en hun diagnose; bijgewerkt als
    de lijst verandert, vanzelf opgelost als de lijst leeg is. Stopte de ronde vroeg
    (``result`` zonder 'complete'), dan zijn verlopen paden niet opnieuw geprobeerd: de
    melding blijft dan staan."""
    from mediaguard.api.system import notify, resolve_notifications

    rows = sorted((r for r in _active_skips(ctx) if r["code"] in UNREADABLE_CODES),
                  key=lambda r: (r["code"] != ENCODER_UNREADABLE, str(r["path"])))
    state_key = "encoding_autopilot_unreadable"
    paths = [str(r["path"]) for r in rows]
    if not rows and result is not None and not result.get("complete") \
            and (ctx.state_get(state_key, {}) or {}).get("paths"):
        return 0
    if not rows:
        resolve_notifications(ctx, UNREADABLE_KEY)
        ctx.state_set(state_key, {"paths": []})
        return 0
    if (ctx.state_get(state_key, {}) or {}).get("paths") == paths:
        return len(rows)
    lines = [f"- {Path(r['path']).name} ({r['path']}): {str(r['reason_nl'])[:400]}"
             for r in rows[:50]]
    if len(rows) > 50:
        lines.append(f"- en nog {len(rows) - 50} bestand(en); zie Ruimte > Wachtrij")
    side = sum(1 for r in rows if r["code"] == ENCODER_UNREADABLE)
    intro = (f"{side} bestand(en) zijn onleesbaar voor de encoder, wel voor MediaGuard "
             f"({ENCODER_HINT}); MediaGuard probeert ze over een uur opnieuw en gaat intussen "
             "door met andere mappen. " if side else "")
    if len(rows) > side:
        intro += (f"{len(rows) - side} bestand(en) kan de encoder niet lezen met ffprobe. "
                  "MediaGuard slaat ze over met een oplopende wachttijd en zet de rest gewoon "
                  "om. Controleer of de bestanden heel zijn. ")
    notify(ctx, "warning", f"{len(rows)} bestand(en) onleesbaar voor AV1",
           intro + "Bestanden:\n" + "\n".join(lines),
           link="/av1/wachtrij", dedupe_key=UNREADABLE_KEY)
    ctx.state_set(state_key, {"paths": paths})
    return len(rows)


def notify_encoder_wide(ctx: AppContext, result: dict[str, Any]) -> bool:
    """Encoderbrede stop zichtbaar maken (niet stil als 'baan vol'); vanzelf opgelost zodra
    een encode is ingediend of een ronde zonder die stop volledig doorloopt."""
    from mediaguard.api.system import notify, resolve_notifications

    if result.get("encoder_wide"):
        notify(ctx, "warning", "AV1 staat stil: de encoder leest geen enkel bestand",
               "De encoder leest geen enkel bestand, terwijl MediaGuard ze wel kan lezen of er "
               "geen defect in ziet (controleer encoder-mounts, mediaroots of ffprobe). Bestanden "
               f"uit {UNREADABLE_STREAK} verschillende bibliotheekmappen waren achter elkaar "
               "onleesbaar; MediaGuard probeert het over 15 minuten opnieuw.",
               link="/av1/wachtrij", dedupe_key=WIDE_KEY)
        return True
    if result.get("submitted") or result.get("complete"):
        resolve_notifications(ctx, WIDE_KEY)
    return False


def plan_breakdown(ctx: AppContext) -> dict[str, Any]:
    """Waarom de open AV1-items van lopende plannen nu niet worden aangeboden."""
    from mediaguard.mediaserver.service import watched_paths
    from mediaguard.recovery import probe

    states = retry_states(ctx)
    skips = {str(r["path"]): r for r in _active_skips(ctx)}
    watched = watched_paths(ctx)
    failing = [str(r["path"]) for r in probe.status(ctx)["failing"]]
    roots = library_roots(ctx)
    held_groups = _unreadable_groups(ctx, roots)
    counts: dict[str, int] = dict.fromkeys(
        ("klaar", "afgekeurd", "bezig", "baan_vol", "backoff", "onleesbaar",
         "encoder_onleesbaar", "poort", "bekeken", "schrijftest", "kandidaat"), 0)
    earliest: str | None = None
    for path in {str(r["path"]) for r in _plan_rows(ctx)}:
        st = states.get(path) or {}
        state, skip, when = st.get("state"), skips.get(path), None
        if state in ("done", "permanent", "busy"):
            counts[{"done": "klaar", "permanent": "afgekeurd", "busy": "bezig"}[state]] += 1
            continue
        if skip is not None and skip["code"] in GLOBAL_SKIPS:
            # baan vol, encoder weg of noodstop: wacht op ruimte, geen blokkade van het bestand
            counts["baan_vol"] += 1
            continue
        if skip is not None:
            counts[{"UNREADABLE_SOURCE": "onleesbaar", ENCODER_UNREADABLE: "encoder_onleesbaar"}
                   .get(skip["code"], "poort")] += 1
            when = str(skip["retry_after"])
        elif state == "wait":
            counts["backoff"] += 1
            when = str(st["retry_after"])
        elif path in watched:
            counts["bekeken"] += 1
        elif failing and any(probe._under(path, root) for root in failing):
            counts["schrijftest"] += 1
        elif held_groups and source_group(path, roots) in held_groups:
            counts["encoder_onleesbaar"] += 1  # groep wacht op de probes van die bestanden
        else:
            counts["kandidaat"] += 1
        if when and (earliest is None or when < earliest):
            earliest = when
    open_ = sum(v for k, v in counts.items()
                if k not in ("klaar", "afgekeurd", "bezig", "baan_vol"))
    return {"open": open_, "counts": counts, "earliest_retry_after": earliest}


def _cause_nl(info: dict[str, Any]) -> str:
    from mediaguard.textfmt import time_nl

    c = info["counts"]
    parts = []
    if c["backoff"]:
        parts.append(f"{c['backoff']} wachten op backoff")
    if c["onleesbaar"]:
        parts.append(f"{c['onleesbaar']} onleesbaar (zie de melding over onleesbare bestanden)")
    if c.get("encoder_onleesbaar"):
        parts.append(f"{c['encoder_onleesbaar']} onleesbaar voor de encoder, wel voor "
                     f"MediaGuard ({ENCODER_HINT})")
    if c["poort"]:
        parts.append(f"{c['poort']} tegengehouden door een poort (identiteit, slot, encoderfout)")
    if c["bekeken"]:
        parts.append(f"{c['bekeken']} kort geleden bekeken")
    if c["schrijftest"]:
        parts.append(f"{c['schrijftest']} in een map waar de schrijftest faalt")
    if c["kandidaat"]:
        parts.append(f"{c['kandidaat']} zonder bekende reden")
    if c["afgekeurd"]:
        parts.append(f"daarnaast {c['afgekeurd']} definitief afgekeurd")
    if c.get("baan_vol"):
        parts.append(f"daarnaast {c['baan_vol']} wachten op een volle baan of de encoder")
    text = "; ".join(parts) or "geen open items"
    if info.get("earliest_retry_after"):
        text += f". Vroegste volgende poging: {time_nl(info['earliest_retry_after'])}"
    return text


def watch_empty_rounds(ctx: AppContext, result: dict[str, Any]) -> bool:
    """Melding als de autopilot ``encoding.autopilot_empty_rounds_alert`` rondes achter elkaar
    niets vindt terwijl lopende plannen open AV1-items hebben. True als er nu gemeld is."""
    from mediaguard.api.system import notify, resolve_notifications

    found = sum(int(result.get(k) or 0) for k in ("candidates", "submitted", "retried"))
    if result.get("waiting") and not found:
        if result["waiting"] == "uitgeschakeld":  # zie blocked_reason: oude melding weg
            ctx.state_set(EMPTY_STATE, {"rounds": 0})
            resolve_notifications(ctx, EMPTY_KEY)
        return False  # uitgeschakeld, noodstop, encoder vol: geen lege ronde
    info = plan_breakdown(ctx) if not found else {"open": 0}
    if found or not info["open"]:
        ctx.state_set(EMPTY_STATE, {"rounds": 0})
        resolve_notifications(ctx, EMPTY_KEY)
        return False
    state = dict(ctx.state_get(EMPTY_STATE, {}) or {})
    rounds = int(state.get("rounds") or 0) + 1
    state["rounds"] = rounds
    threshold = max(1, int(ctx.config.value("encoding.autopilot_empty_rounds_alert")))
    cause = _cause_nl(info)
    notified = rounds >= threshold and state.get("cause") != cause
    if notified:
        notify(ctx, "warning", "AV1-autopilot vindt geen bestanden terwijl het plan werk heeft",
               f"De AV1-autopilot vond {rounds} rondes achter elkaar geen kandidaten, terwijl "
               f"lopende optimalisatieplannen nog {info['open']} open AV1-items hebben. "
               f"Oorzaak: {cause}.", link="/av1/wachtrij", dedupe_key=EMPTY_KEY)
        state["cause"] = cause
    ctx.state_set(EMPTY_STATE, state)
    return notified


def overview(ctx: AppContext, limit: int = 500) -> dict[str, Any]:
    """Per bestand: wacht op backoff of definitief afgekeurd, met code, reden, pogingen en
    volgende poging. Eén lijst uit dezelfde bron als de autopilot."""
    items: dict[str, dict[str, Any]] = {}
    for path, st in retry_states(ctx).items():
        if st["state"] in ("wait", "permanent"):
            items[path] = {"path": path, "title": Path(path).name, "code": st["code"],
                           "reason_nl": st["reason_nl"], "attempts": int(st["attempts"]),
                           "retry_after": st.get("retry_after"),
                           "permanent": bool(st["permanent"]),
                           "disposition": st["disposition"], "source": "encode",
                           "job_id": st.get("job_id")}
    for r in _active_skips(ctx):
        path = str(r["path"])
        if r["code"] in GLOBAL_SKIPS or (items.get(path) or {}).get("permanent"):
            continue
        items[path] = {"path": path, "title": Path(path).name, "code": r["code"],
                       "reason_nl": r["reason_nl"], "attempts": skip_attempts(r["reason_nl"]),
                       "retry_after": r["retry_after"], "permanent": False,
                       "disposition": "onleesbaar" if r["code"] in UNREADABLE_CODES
                       else "backoff", "source": "poort", "job_id": None}
    rows = sorted(items.values(), key=lambda i: (i["permanent"], str(i["retry_after"] or ""),
                                                  i["path"]))
    waiting = [i for i in rows if not i["permanent"]]
    return {"waiting": len(waiting), "permanent": len(rows) - len(waiting),
            "unreadable": sum(1 for i in rows if i["disposition"] == "onleesbaar"),
            "earliest_retry_after": min((str(i["retry_after"]) for i in waiting
                                         if i["retry_after"]), default=None),
            "total": len(rows), "items": rows[:limit], "truncated": len(rows) > limit}


def requeue_paths(ctx: AppContext, paths: list[str], *, actor: str) -> dict[str, Any]:
    """'Opnieuw aanbieden': backoff, definitieve afkeuring en poortweigering vergeten en open
    planitems weer op 'planned'. De eerstvolgende ronde (of het plan) biedt ze aan."""
    with ctx.db.transaction():  # alles of niets: markering, skips, planitems en audit samen
        return _requeue(ctx, paths, actor)


def _requeue(ctx: AppContext, paths: list[str], actor: str) -> dict[str, Any]:
    from mediaguard.db import dumps

    states = retry_states(ctx)
    marks = dict(ctx.state_get(REQUEUE_KEY, {}) or {})
    done: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    reopen = tuple(s for s in PLAN_OPEN if s != "planned")
    reopen_marks = ",".join("?" for _ in reopen)
    for path in dict.fromkeys(paths):
        st = states.get(path) or {}
        if not path.startswith("/") or "\x00" in path or len(path) > 4096:
            skipped.append({"path": path, "reason_nl": "Ongeldig pad"})
            continue
        if st.get("state") in ("busy", "done"):
            skipped.append({"path": path, "reason_nl": st["reason_nl"]})
            continue
        row = ctx.db.fetch_one("SELECT MAX(id) AS id FROM encoding_jobs WHERE source_path=?",
                               (path,))
        if row is not None and row["id"] is not None:
            marks[path] = int(row["id"])
        ctx.db.execute("DELETE FROM encoding_autopilot_skips WHERE path=?", (path,))
        reopened = ctx.db.execute(
            f"UPDATE optimization_items SET status='planned', result_json=?, "  # noqa: S608
            f"started_at=NULL, finished_at=NULL WHERE action='av1' AND path=? AND status IN "
            f"({reopen_marks}) AND {_RUNNING_PLAN}",
            (dumps({"reason": f"Opnieuw aangeboden door {actor}"}), path, *reopen))
        audit(ctx.db, actor=actor, action="encoding.autopilot_requeue", target_type="file",
              target_id=path[:500], reason="Opnieuw aangeboden aan de AV1-autopilot",
              old_value={"state": st.get("state"), "code": st.get("code"),
                         "attempts": st.get("attempts")},
              new_value={"plan_items": reopened})
        done.append({"path": path, "previous_code": st.get("code"), "plan_items": reopened})
    # opschonen (K4): een markering zonder jobs meer op of onder haar id telt nergens meer
    for path, mark in list(marks.items()):
        if ctx.db.fetch_one("SELECT 1 AS x FROM encoding_jobs WHERE source_path=? AND id<=? "
                            "LIMIT 1", (path, int(mark or 0))) is None:
            del marks[path]
    ctx.state_set(REQUEUE_KEY, marks)
    return {"requeued": len(done), "items": done, "skipped": skipped}


async def _loop(ctx: AppContext) -> None:
    await asyncio.sleep(30)
    while True:
        try:
            minutes = max(1, int(ctx.config.value("encoding.autopilot_interval_minutes")))
        except Exception:  # noqa: BLE001 - instelling onleesbaar: standaard
            minutes = 10
        next_at = (datetime.now(UTC) + timedelta(minutes=minutes)).isoformat(timespec="seconds")
        try:
            result = await run_round(ctx)
            if result.get("waiting") != ROUND_BUSY:  # de lopende ronde legt zelf vast
                ctx.state_set("encoding_autopilot",
                              {**result, "at": utcnow(), "next_at": next_at})
            taskwatch.ok(ctx, "av1_autopilot")
        except Exception as exc:  # noqa: BLE001 - lus nooit laten sterven
            LOGGER.exception("AV1-autopilot mislukt")
            taskwatch.fail(ctx, "av1_autopilot", exc)
        try:
            # ook als niemand de app opent: GPU > 30 min leeg terwijl er werk is → melding
            lanes.check_gpu_idle(ctx)
        except Exception:  # noqa: BLE001
            LOGGER.exception("controle stilstaande GPU mislukt")
        await asyncio.sleep(60 * minutes)


async def startup(ctx: AppContext) -> None:
    if ctx.settings.start_background and ctx.settings.role in ("core", "all"):
        ctx.services["encoding_autopilot_task"] = taskwatch.spawn(
            ctx, "av1_autopilot", _loop, label_nl="AV1-autopilot",
            every=lambda c: 60 * int(c.config.value("encoding.autopilot_interval_minutes")))


async def shutdown(ctx: AppContext) -> None:
    task = ctx.services.pop("encoding_autopilot_task", None)
    if task is not None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


@router.get("")
def status(_: Principal = Depends(require_viewer),
           ctx: AppContext = Depends(get_app_context)) -> dict[str, Any]:
    # zelfde grens als de autopilot: oude 30-dagenrijen (1.4.9) tellen niet meer (K5)
    skips = [{k: r[k] for k in ("path", "code", "reason_nl", "retry_after")}
             for r in sorted(_active_skips(ctx), key=lambda r: str(r["updated_at"]),
                             reverse=True)[:100]]
    budget = lanes.LaneBudget.load(ctx)
    return {"enabled": bool(ctx.config.value("encoding.autopilot_enabled")),
            "blocked": blocked_reason(ctx), "in_flight": _in_flight(ctx),
            "queue_depth": queue_depth(ctx), "lanes": budget.view(),
            "gpu_idle": lanes.gpu_idle(ctx),
            "awaiting_placement": _count_status(ctx, AWAITING_PLACEMENT),
            "next_at": next_round_at(ctx), "stalled_since": stalled_since(ctx),
            "last": ctx.state_get("encoding_autopilot", {}), "skipped": skips}


@router.post("/run")
async def run_now(principal: Principal = Depends(require_operator),
                  ctx: AppContext = Depends(get_app_context)) -> dict[str, Any]:
    result = await run_round(ctx)
    if result.get("waiting") != ROUND_BUSY:
        ctx.state_set("encoding_autopilot", {**result, "at": utcnow(), "by": principal.actor})
    return result


class RequeueBody(BaseModel):
    paths: list[str] = Field(min_length=1, max_length=500)
    run_now: bool = False


@router.get("/backoff")
def backoff(limit: int = Query(500, ge=1, le=5000), _: Principal = Depends(require_viewer),
            ctx: AppContext = Depends(get_app_context)) -> dict[str, Any]:
    """Bestanden die op backoff wachten of definitief zijn afgekeurd (per bestand: code,
    reden, pogingen, volgende poging)."""
    return overview(ctx, limit)


@router.post("/requeue")
async def requeue(body: RequeueBody, principal: Principal = Depends(require_operator),
                  ctx: AppContext = Depends(get_app_context)) -> dict[str, Any]:
    """Eén of meer bestanden opnieuw aanbieden; met ``run_now`` meteen een ronde."""
    # tot 500 paden: buiten de event loop (eigen transactie, gewone wachttijden van de facade)
    result = await taskwatch.off_loop(functools.partial(
        requeue_paths, ctx, body.paths, actor=principal.actor))
    if body.run_now and result["requeued"]:
        round_ = await run_round(ctx)
        if round_.get("waiting") != ROUND_BUSY:
            ctx.state_set("encoding_autopilot",
                          {**round_, "at": utcnow(), "by": principal.actor})
        result["round"] = round_
    return result

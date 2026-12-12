"""Vastgelopen imports zelf oplossen (set-and-forget).

Een download die al uren 'klaar, wacht op import' of 'import geblokkeerd' staat, komt
zonder ingrijpen nooit verder. Na de ingestelde wachttijd (geblokkeerde import, o.a.
``IDENTITY_MISMATCH``: ``imports.blocked_after_hours``, standaard 2 uur; andere vastgelopen
imports: ``imports.stuck_after_hours``, standaard 6 uur):

1. Weigerde MediaGuard de import als verkeerde aflevering (``IDENTITY_MISMATCH``), dan
   zoekt MediaGuard eerst of het bestand met zekerheid (≥ ``identity.mismatch_min_weight``)
   bij precies één andere aflevering van dezelfde serie hoort, via Sonarr's scene-/absolute
   nummering en de TheXEM-cache (anime: 'Thousand Year Blood War S01E37' = S17E37). Lukt
   dat en geeft de importcontrole van MediaGuard akkoord, dan importeert MediaGuard het via
   ManualImport op die aflevering. Nooit bij twijfel.
2. Anders: release op de MediaGuard-blocklist én de blocklist van Sonarr/Radarr, download
   uit de client, meteen opnieuw zoeken, en één melding.

Dode 0%-torrents zonder seeders (qBittorrent) die langer dan ``imports.stuck_after_hours``
staan: release op de MediaGuard-blocklist, weg uit Sonarr/Radarr (blocklist, zonder dat die
zelf opnieuw zoeken), 48 uur voorkeur voor Usenet bij dat item, en precies één nieuwe
zoekopdracht (``replaced_no_seeders``).

Tijdelijke weigeringen (MediaGuard even onbereikbaar, bibliotheek nog vergrendeld tijdens de
migratie, identiteitsreview) worden nooit zo afgehandeld. ``blocked_download_ids`` levert de
downloads die zo vaststaan; die houden geen downloadplek bezet (optimalisatie).
"""

from __future__ import annotations

import asyncio
import logging
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from mediaguard import emergency
from mediaguard.arr.client import ArrError
from mediaguard.audit import audit
from mediaguard.db import utcnow
from mediaguard.settings_registry import SettingDef

if TYPE_CHECKING:
    from mediaguard.context import AppContext

LOGGER = logging.getLogger(__name__)
ACTOR = "svc:stuck-imports"
STUCK_STATES = {"importpending", "importblocked", "importfailed", "failedpending"}
# weigeringen die vanzelf overgaan: niet weggooien. Ook niet als MediaGuard zelf de import
# uitstelt tot de identiteitscontrole (AI of review) klaar is (verbeterlijst 5).
TRANSIENT_MARKERS = ("MEDIAGUARD_UNAVAILABLE", "niet bereikbaar", "LIBRARY_LOCKED",
                     "vergrendeld", "shadow", "schaduw", "IDENTITY_REVIEW",
                     "IDENTITY_UNCERTAIN", "INSTANCE_SUSPENDED", emergency.REASON_CODE,
                     "Noodstop")
# reason_codes van pre-import die vanzelf overgaan (zelfde betekenis als hierboven)
TRANSIENT_CODES = {"MEDIAGUARD_UNAVAILABLE", "LIBRARY_LOCKED", "IDENTITY_REVIEW",
                   "IDENTITY_UNCERTAIN", "INSTANCE_SUSPENDED", "SHADOW", emergency.REASON_CODE}
REJECT_WINDOW_HOURS = 48  # Sonarr/Radarr vragen elke cyclus opnieuw: recente rijen volstaan
REFUSED_LOOKBACK_HOURS = 30 * 24  # standaard bewaartermijn van hook_decisions
# na zo lang nog vast in de wachtrij: de her-koppelde import is toch niet gelukt
RETARGET_CONFIRM_HOURS = 1
# Sonarr's eigen scene-/absolute nummering of TheXEM wijst één aflevering aan: even sterk als
# de downloadhistorie (de grab zelf is hier juist het verkeerde gegeven)
RETARGET_WEIGHT = 85
# afwijzingen in ManualImport die over de oude (verkeerde) koppeling gaan, niet over het bestand
RETARGET_BENIGN = ("[identity_mismatch]", "invalid season or episode")
# reden-voorvoegsel van een dode 0%-torrent in stuck_import_actions: telt pas na de wachttijd
NO_SEEDERS = "NO_SEEDERS"
BLOCKED_STATES = {"importblocked", "importpending"}


def setting_defs() -> list[SettingDef]:
    return [
        SettingDef("imports.stuck_auto_fix", "bool", True, "Downloaden",
                   "Vastgelopen downloads automatisch oplossen",
                   "Fix stuck downloads automatically",
                   help_nl="Staat een voltooide download te lang op 'wacht op import' of "
                           "'geblokkeerd', dan koppelt MediaGuard hem bij zekerheid aan de "
                           "juiste aflevering; anders haalt MediaGuard hem weg, zet de release "
                           "op de blocklist en laat opnieuw zoeken.",
                   scopes=("global", "instance")),
        SettingDef("imports.stuck_after_hours", "int", 6, "Downloaden",
                   "Wachttijd vastgelopen download", "Stuck download grace period",
                   minimum=1, maximum=168, unit="uur", advanced=True,
                   scopes=("global", "instance")),
        SettingDef("imports.blocked_after_hours", "int", 2, "Downloaden",
                   "Wachttijd geblokkeerde import (uur)", "Blocked import grace period (hours)",
                   help_nl="Na hoeveel uur een geblokkeerde import (bv. verkeerde aflevering, "
                           "'import geblokkeerd' of 'wacht op import') wordt afgehandeld. Voor "
                           "andere vastgelopen downloads en dode torrents zonder seeders geldt "
                           "'Wachttijd vastgelopen download'.",
                   minimum=1, maximum=168, unit="uur", advanced=True,
                   scopes=("global", "instance")),
    ]


def _since(hours: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours)).isoformat(timespec="seconds")


def _utc(value: Any) -> datetime | None:
    """Tijdstip uit de database altijd als UTC-aware datetime (None bij onzin)."""
    try:
        at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def permanent_rejects(ctx: AppContext, instance_id: str | None = None,
                      hours: float = REJECT_WINDOW_HOURS) -> dict[str, str]:
    """Download-ID (hoofdletters) → reason_code, voor downloads waarvan de laatste
    pre-import-beslissing een blijvende weigering is (bv. ``IDENTITY_MISMATCH``). Een latere
    andere beslissing (akkoord, tijdelijk uitstel) heft dat op."""
    # per instantie: gebruikt de index (instance_id, ts); de tabel bevat ook alle pre-grabs
    ids = [instance_id] if instance_id is not None else \
        [str(r["id"]) for r in ctx.db.fetch_all("SELECT id FROM instances")]
    rows = [r for iid in ids for r in ctx.db.fetch_all(
        "SELECT download_id, decision, reason_code FROM hook_decisions WHERE instance_id=? "
        "AND ts>=? AND hook='pre_import' AND download_id IS NOT NULL ORDER BY ts, id",
        (iid, _since(hours)))]
    out: dict[str, str] = {}
    for r in rows:
        did = str(r["download_id"] or "").upper()
        code = str(r["reason_code"] or "")
        if did and r["decision"] == "reject" and code not in TRANSIENT_CODES:
            out[did] = code or "REJECTED"
        else:
            out.pop(did, None)
    return out


def blocked_download_ids(ctx: AppContext) -> set[str]:
    """Download-ID's (hoofdletters) die op een blijvende importblokkade staan: open of
    mislukte rijen in ``stuck_import_actions`` en recente blijvende pre-import-weigeringen.
    Ze lopen niet meer en tellen dus niet als lopende download."""
    # een dode torrent binnen zijn wachttijd loopt nog (expired_dead_ids beslist daarover)
    rows = ctx.db.fetch_all(
        "SELECT download_id FROM stuck_import_actions WHERE download_id IS NOT NULL AND "
        "((action IS NULL AND COALESCE(reason,'') NOT LIKE ?) OR action='failed')",
        (f"{NO_SEEDERS}%",))
    return {str(r["download_id"]).upper() for r in rows if r["download_id"]} | \
        set(permanent_rejects(ctx))


def expired_dead_ids(ctx: AppContext, items: list[dict[str, Any]]) -> set[str]:
    """Download-ID's (hoofdletters) van dode 0%-torrents zonder seeders die al langer dan
    ``imports.stuck_after_hours`` staan (``added_on``, anders het eerste moment gezien).
    shortcut: globale wachttijd (clientitems hebben geen instantie); per instantie pas als
    de clientrij betrouwbaar aan een instantie gekoppeld is."""
    from mediaguard.downloads.live import dead_torrent, expired_dead

    dead = [i for i in items if dead_torrent(i)]
    if not dead:
        return set()
    hours = float(ctx.config.value("imports.stuck_after_hours"))
    seen = {str(r["download_id"]).upper(): _utc(r["first_seen_at"]) for r in ctx.db.fetch_all(
        "SELECT download_id, first_seen_at FROM stuck_import_actions WHERE reason LIKE ?",
        (f"{NO_SEEDERS}%",)) if r["download_id"]}
    return {did for i in dead if (did := str(i.get("download_id") or "").upper())
            and expired_dead(i, hours, seen.get(did))}


def refused_download_ids(ctx: AppContext) -> set[str]:
    """Alle download-ID's (hoofdletters) die ``permanently_refused`` zijn, in twee queries:
    één keer per ronde ophalen en de set doorgeven (geen 30 dagen ``hook_decisions`` per
    item)."""
    rows = ctx.db.fetch_all(
        "SELECT download_id FROM stuck_import_actions WHERE download_id IS NOT NULL AND action "
        "IN ('removed_blocklisted','replaced_no_seeders','failed')")
    # hele bewaartermijn van hook_decisions: de opruimer kijkt pas na unimported_days
    return {str(r["download_id"]).upper() for r in rows if r["download_id"]} | \
        set(permanent_rejects(ctx, hours=REFUSED_LOOKBACK_HOURS))


def permanently_refused(ctx: AppContext, download_id: str,
                        refused: set[str] | None = None) -> bool:
    """Afgehandeld als vastgelopen (weg + blocklist) of blijvend geweigerd: nooit meer te
    importeren, de opruimer mag hem na ``downloads.unimported_days`` weggooien. Geef bij een
    lus ``refused`` (``refused_download_ids``) mee."""
    did = str(download_id or "").upper()
    if not did:
        return False
    return did in (refused if refused is not None else refused_download_ids(ctx))


def _messages(q: dict[str, Any]) -> str:
    messages = [m for s in q.get("statusMessages") or [] for m in s.get("messages") or []]
    return " · ".join([str(q.get("errorMessage") or ""), *map(str, messages)]).strip(" ·")


def _stuck(q: dict[str, Any], rejects: dict[str, str] | None = None) -> tuple[bool, str]:
    state = str(q.get("trackedDownloadState") or "").lower()
    tracked = str(q.get("trackedDownloadStatus") or "").lower()
    status = str(q.get("status") or "").lower()
    reject = (rejects or {}).get(str(q.get("downloadId") or "").upper())
    finished = state in STUCK_STATES or status in ("completed", "warning", "failed")
    flagged = state in STUCK_STATES or tracked in ("warning", "error") or reject is not None
    if not finished or not flagged or state in ("downloading", "queued", "paused"):
        return False, ""
    text = _messages(q)
    if reject and reject not in text:
        text = f"{text} [{reject}]".strip()
    if any(m.lower() in text.lower() for m in TRANSIENT_MARKERS):
        return False, text
    return True, text


# -- stap 1: juiste aflevering zoeken --------------------------------------------------------
def _hits(eps: list[dict[str, Any]], season: int | None, number: int | None,
          absolute: int | None, mapped: list[Any]) -> tuple[set[int], set[int], list[str]]:
    """(alle kandidaten, kandidaten uit sterke bronnen, namen van die bronnen)."""
    def ids(pred: Any) -> set[int]:
        return {int(e["id"]) for e in eps if e.get("id") and pred(e)}

    strong: dict[str, set[int]] = {}
    if season is not None and number is not None:
        strong["scene-nummering van Sonarr"] = ids(
            lambda e: (e.get("sceneSeasonNumber"), e.get("sceneEpisodeNumber"))
            == (season, number))
    if absolute is not None:
        strong["absolute nummering"] = ids(
            lambda e: absolute in (e.get("absoluteEpisodeNumber"),
                                   e.get("sceneAbsoluteEpisodeNumber")))
    if mapped:
        pairs = {(r.season, r.episode) for r in mapped if r.season is not None}
        strong["TheXEM"] = ids(lambda e: (e.get("seasonNumber"), e.get("episodeNumber"))
                                         in pairs)
    direct = ids(lambda e: (e.get("seasonNumber"), e.get("episodeNumber")) == (season, number)) \
        if season is not None and number is not None else set()
    strong = {k: v for k, v in strong.items() if v}
    union_strong = set().union(*strong.values()) if strong else set()
    return union_strong | direct, union_strong, sorted(strong)


def _names_series(title: str, series: dict[str, Any]) -> bool:
    from mediaguard.identity.engine import _find, _title_tokens
    from mediaguard.identity.parser import parse_release

    toks = _title_tokens(parse_release(title).title or "")
    names = [series.get("title"), *[a.get("title") for a in series.get("alternateTitles") or []
                                    if isinstance(a, dict)]]
    return any(_find(toks, _title_tokens(str(n))) == 0 for n in names if n)


async def find_target(ctx: AppContext, client: Any, instance_id: str,
                      q: dict[str, Any]) -> dict[str, Any]:
    """Hoort de vastgelopen download met zekerheid ≥ drempel bij precies één aflevering van
    deze serie? {'ok': True, 'files', 'episode', 'confidence', 'reason_nl'} of
    {'ok': False, 'reason_nl'}. Doet geen import."""
    from mediaguard.activity.manual_import import VIDEO, _blocking, _file_payload
    from mediaguard.hooks.service import _pre_import
    from mediaguard.identity import adapters
    from mediaguard.identity.engine import (
        EpisodeRef,
        Evidence,
        Observation,
        decide,
        gather_evidence,
    )
    from mediaguard.identity.parser import parse_release
    from mediaguard.policy.profiles import build_chain

    def no(reason: str) -> dict[str, Any]:
        return {"ok": False, "reason_nl": reason}

    did = str(q.get("downloadId") or "")
    series = q.get("series") or {}
    sid = q.get("seriesId") or series.get("id")
    if client.app != "sonarr" or not sid or not did:
        return no("alleen voor Sonarr-afleveringen met een bekende serie")
    sid = int(sid)
    if not series.get("title"):
        series = await client.series_get(sid) or {}
    items = await client.get("manualimport", downloadId=did, seriesId=sid,
                             filterExistingFiles=False) or []
    videos = [i for i in items if str(i.get("path", "")).lower().endswith(VIDEO)
              and "sample" not in str(i.get("path", "")).lower()]
    if len(videos) != 1:
        return no(f"{len(videos)} videobestanden in de download; alleen bij precies één")
    v = videos[0]
    vsid = (v.get("series") or {}).get("id")
    if vsid and int(vsid) != sid:
        return no("het bestand hoort bij een andere serie")
    blocking = _blocking([r for r in v.get("rejections") or [] if not any(
        b in str(r.get("reason") or "").lower() for b in RETARGET_BENIGN)])
    if blocking:
        return no("Sonarr weigert het bestand: " + "; ".join(blocking)[:200])
    title = str(q.get("title") or "")
    name = PurePosixPath(str(v.get("path"))).name
    if not _names_series(title or name, series):
        return no("de releasenaam noemt een andere serie")
    parsed = parse_release(name)
    if parsed.season is None and not parsed.absolute_episodes:
        parsed = parse_release(title)
    numbers = parsed.episodes if parsed.season is not None else []
    absolute = parsed.absolute_episodes[0] if len(parsed.absolute_episodes) == 1 else None
    if len(numbers) > 1 or len(parsed.absolute_episodes) > 1 or (not numbers and absolute is None):
        return no("geen eenduidig afleveringsnummer in de naam")
    number = numbers[0] if numbers else None
    key = adapters.series_key(series)
    ref = EpisodeRef(parsed.season, number) if number is not None else \
        EpisodeRef(absolute=absolute)
    mapped = (adapters.map_refs(ctx.db, key, [ref]) or []) if key else []
    eps = await client.get("episode", seriesId=sid) or []
    every, strong, sources = _hits(eps, parsed.season, number, absolute, mapped)
    if len(every) != 1:
        return no(f"{len(every)} afleveringen passen bij de naam; alleen bij precies één")
    if not strong:
        return no("alleen de naam zelf wijst de aflevering aan (zekerheid te laag)")
    eid = every.pop()
    ep = next(e for e in eps if int(e.get("id") or 0) == eid)
    expected = [EpisodeRef.from_dict(ep)]
    threshold = int(ctx.config.value("identity.mismatch_min_weight",
                                     build_chain(instance_id=instance_id, series_id=sid)))
    obs = Observation(path=str(v.get("path")), release_title=title or None, fork_linked=False)
    evidence = gather_evidence(expected, obs) + [Evidence(
        "anime_mapping", "supports", f"{', '.join(sources)} wijst naar {expected[0].label()}",
        claimed=expected, weight=RETARGET_WEIGHT)]
    result = decide(expected, evidence, mismatch_threshold=threshold)
    confidence = max((e.weight for e in result.evidence
                      if e.relation == "supports" and e.independent), default=0)
    if result.status not in ("verified", "probable") or confidence < threshold:
        return no(f"zekerheid {confidence} onder de drempel {threshold}: {result.reason_nl}")
    # zelfde importcontrole als Sonarr bij de import vraagt, met de echte download-ID en het
    # audiobeleid; de grab zelf is hier het verkeerde gegeven en telt niet als bewijs (retarget)
    check = _pre_import(ctx, instance_id, {
        "series": {"id": sid, "tvdb_id": series.get("tvdbId"), "title": series.get("title"),
                   "series_type": series.get("seriesType")},
        "episodes": [{"id": eid, "season_number": ep.get("seasonNumber"),
                      "episode_number": ep.get("episodeNumber"),
                      "absolute_episode_number": ep.get("absoluteEpisodeNumber")}],
        "path": v.get("path"), "release_title": title or name, "download_id": did,
        "media_info": v.get("mediaInfo") or await _probe(str(v.get("path") or ""))},
        retarget=True)
    if check.get("decision") != "accept":
        return no(f"MediaGuard-importcontrole: {check.get('message')}")
    return {"ok": True, "confidence": confidence, "episode": expected[0].label(),
            "files": [{**_file_payload(v, did), "seriesId": sid, "episodeIds": [eid]}],
            "reason_nl": f"{name} hoort bij {expected[0].label()} ({', '.join(sources)}, "
                         f"zekerheid {confidence})"}


async def _probe(path: str) -> dict[str, Any]:
    """ffprobe-uitvoer van het bestand als MediaGuard het pad zelf ziet, anders {}."""
    from mediaguard.recovery.release_check import _ffprobe

    if not path or not Path(path).is_file():
        return {}
    try:
        return await asyncio.to_thread(_ffprobe, Path(path))
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
        return {}


async def _manual_import(client: Any, did: str, files: list[dict[str, Any]]) -> bool:
    from mediaguard.activity.manual_import import IMPORT_WAIT_SECONDS, _outcome

    started = utcnow()
    cmd = await client.post("command", {"name": "ManualImport", "importMode": "auto",
                                        "files": files}) or {}
    res = await _outcome(client, {"command_id": int(cmd.get("id") or 0) or None,
                                  "started": started, "count": len(files)},
                         did, IMPORT_WAIT_SECONDS)
    # None = loopt nog: blijft het daarna vastzitten, dan volgt stap 2 (RETARGET_CONFIRM_HOURS)
    return res is None or bool(res.get("imported"))


# -- stap 2: weg, blocklist, opnieuw zoeken --------------------------------------------------
async def _replace(ctx: AppContext, client: Any, instance_id: str, q: dict[str, Any],
                   reason: str, *, no_seeders: bool = False, qbit: Any = None) -> str:
    """Release op de blocklist, download weg, één nieuwe zoekopdracht, één melding.
    ``no_seeders``: dode 0%-torrent; daarna 48 uur voorkeur voor Usenet. ``qbit``: de torrent
    staat alleen nog in qBittorrent (``q`` zonder wachtrij-ID); weg zonder bestanden (0%)."""
    from mediaguard.api.system import notify
    from mediaguard.downloads import holds
    from mediaguard.downloads.failures import mark_outcome_failed, prefer_usenet, refuse_release

    did = str(q.get("downloadId") or q.get("id"))
    title = str(q.get("title") or did)
    why = f"no_seeders: {reason}" if no_seeders else f"Vastgelopen import: {reason}"
    await refuse_release(ctx, {"release": title, "instance_id": instance_id,
                               "episode_id": q.get("episodeId"), "movie_id": q.get("movieId")},
                         why[:300], hold=False)
    if qbit is not None:
        await qbit.remove(did)
    else:  # Sonarr/Radarr zoeken niet zelf: MediaGuard start precies één zoekopdracht
        await client.queue_remove(int(q["id"]), remove_from_client=True, blocklist=True,
                                  skip_redownload=True)
    mark_outcome_failed(ctx, did)
    searched = ""
    movie, episode = q.get("movieId"), q.get("episodeId")
    kind, ref = ("movie", movie) if movie else ("episode", episode)
    if ref and no_seeders:
        prefer_usenet(ctx, instance_id, kind, ref)
    if ref and holds.hold_for(ctx, holds.item_key(instance_id, kind, ref)) is None:
        try:
            if movie:
                await client.command("MoviesSearch", movieIds=[int(ref)])
            else:
                await client.command("EpisodeSearch", episodeIds=[int(ref)])
            searched = "; opnieuw gezocht"
        except ArrError as exc:
            searched = f"; opnieuw zoeken mislukt ({exc.message})"
    if no_seeders:
        notify(ctx, "warning", f"Torrent zonder seeders vervangen: {title}",
               f"De torrent stond op 0% zonder bronnen ({reason[:200]}). MediaGuard heeft hem "
               f"verwijderd, de release op de blocklist gezet{searched}; de komende 48 uur "
               "heeft Usenet voorrang voor dit item.", link="/downloads",
               instance_id=instance_id, dedupe_key=f"stuck-noseed|{instance_id}|{did}")
        return (f"Dode torrent zonder seeders vervangen: op de blocklist gezet, weggehaald"
                f"{searched}; Usenet heeft 48 uur voorrang")
    notify(ctx, "warning", f"Vastgelopen download vervangen: {title}",
           f"De download stond te lang vast op de import ({reason[:200] or 'geen reden'}). "
           f"MediaGuard heeft hem verwijderd, de release op de blocklist gezet{searched}.",
           link="/downloads", instance_id=instance_id,
           dedupe_key=f"stuck-import|{instance_id}|{did}")
    return f"Weggehaald, op de blocklist gezet (MediaGuard en Sonarr/Radarr){searched}"


async def _dead_torrents(ctx: AppContext) -> dict[str, dict[str, Any]]:
    """Download-ID → clientrij van dode 0%-torrents (qBittorrent). Leeg als de clients niet
    te lezen zijn: dan blijft alles staan."""
    from mediaguard.downloads import live

    try:
        items, _errors = await live.client_downloads(ctx)
    except Exception:  # noqa: BLE001 - zonder meting nooit iets weggooien
        return {}
    return {str(i["download_id"]).upper(): i for i in items if live.dead_torrent(i)}


def _seen_row(ctx: AppContext, instance_id: str, q: dict[str, Any], did: str,
              reason: str, now: str) -> dict[str, Any] | None:
    # open rij van de andere soort (dode torrent ↔ vastgelopen import): de klok begint opnieuw
    ctx.db.execute(
        "UPDATE stuck_import_actions SET first_seen_at=? WHERE instance_id=? AND download_id=? "
        "AND action IS NULL AND (CASE WHEN COALESCE(reason,'') LIKE ? THEN 1 ELSE 0 END)<>?",
        (now, instance_id, did, f"{NO_SEEDERS}%", int(reason.startswith(NO_SEEDERS))))
    ctx.db.execute(
        "INSERT INTO stuck_import_actions(instance_id,queue_id,download_id,title,reason,"
        "first_seen_at) VALUES (?,?,?,?,?,?) ON CONFLICT(instance_id,download_id) DO "
        "UPDATE SET queue_id=excluded.queue_id, reason=excluded.reason",
        (instance_id, int(q.get("id") or 0), did, q.get("title"), reason[:500], now))
    return ctx.db.fetch_dicts(
        "SELECT id, first_seen_at, action, acted_at FROM stuck_import_actions WHERE "
        "instance_id=? AND download_id=?", (instance_id, did))[0]


def _client_only(ctx: AppContext, instance_id: str, dead: dict[str, dict[str, Any]],
                 queued: set[str]) -> list[dict[str, Any]]:
    """Dode torrents van deze instantie (eigen grab in ``release_provenance``) die niet meer
    in de wachtrij van Sonarr/Radarr staan, als wachtrij-achtige rij zonder ``id``."""
    from mediaguard.db import loads

    out = []
    for did, item in dead.items():
        if did in queued:
            continue
        row = ctx.db.fetch_one(
            "SELECT movie_id, episodes_json FROM release_provenance WHERE instance_id=? AND "
            "upper(download_id)=? AND event_type='Grab' ORDER BY id DESC LIMIT 1",
            (instance_id, did))
        if row is None:
            continue
        eps = [e.get("id") for e in loads(row["episodes_json"], []) or [] if e.get("id")]
        out.append({"id": None, "downloadId": did, "title": item.get("release"),
                    "movieId": row["movie_id"], "episodeId": eps[0] if len(eps) == 1 else None,
                    "client": item.get("client")})
    return out


async def _qbit_for(ctx: AppContext, name: str | None) -> Any:
    from mediaguard.downloads.clients import QbitClient
    from mediaguard.provisioning import store

    dc = next((d for d in store.load(ctx).download_clients
               if d.name == name and d.implementation == "QBittorrent"), None)
    if dc is None:
        raise ArrError(f"downloadclient {name} niet gevonden")
    return QbitClient(ctx, dc, ctx.secrets.get(store.dc_secret(dc.name, "password")))


async def check_instance(ctx: AppContext, instance_id: str) -> dict[str, Any]:
    from mediaguard.api.system import notify
    from mediaguard.downloads.live import expired_dead as live_expired
    from mediaguard.instances.registry import arr_client, get_instance

    inst = get_instance(ctx, instance_id)
    if inst is None or inst.suspended or inst.archived:
        return {"checked": 0, "fixed": 0}
    if inst.shadow_mode:
        return {"checked": 0, "fixed": 0}  # proefmodus: nooit iets weggooien
    if emergency.skip(ctx, "vastgelopen downloads oplossen"):
        return {"checked": 0, "fixed": 0, "skipped": "noodstop"}
    chain = {"instance": instance_id}
    enabled = bool(ctx.config.value("imports.stuck_auto_fix", chain))
    hours = int(ctx.config.value("imports.stuck_after_hours", chain))
    blocked_hours = int(ctx.config.value("imports.blocked_after_hours", chain))
    rejects = permanent_rejects(ctx, instance_id)
    dead = await _dead_torrents(ctx) if enabled else {}
    async with arr_client(ctx, instance_id) as client:
        # mislukt de wachtrij-oproep, dan stopt het hier: geen rij wordt vergeten
        queue = await client.queue(all_pages=True)
        records = queue.get("records") if isinstance(queue, dict) else queue
        now = utcnow()
        seen: set[str] = set()
        fixed = retargeted = replaced = 0
        queued = {str(q.get("downloadId") or "").upper() for q in records or []}
        for q in [*(records or []), *_client_only(ctx, instance_id, dead, queued)]:
            did = str(q.get("downloadId") or q.get("id"))
            item = dead.get(did.upper())
            if item is not None:  # dode 0%-torrent zonder seeders
                seen.add(did)
                row = _seen_row(ctx, instance_id, q, did, f"{NO_SEEDERS}: 0%, geen seeders "
                                f"({item.get('state') or item.get('status')})", now)
                if row["action"] or emergency.active(ctx) or not live_expired(
                        item, hours, _utc(row["first_seen_at"])):
                    continue
                try:
                    qbit = await _qbit_for(ctx, item.get("client")) if q.get("id") is None \
                        else None
                    if qbit is not None:
                        async with qbit:
                            detail = await _replace(ctx, client, instance_id, q, "0%, geen "
                                                    "seeders", no_seeders=True, qbit=qbit)
                    else:
                        detail = await _replace(ctx, client, instance_id, q, "0%, geen seeders",
                                                no_seeders=True)
                    action = "replaced_no_seeders"
                    replaced += 1
                except Exception as exc:  # noqa: BLE001 - per download vastleggen
                    action, detail = "failed", f"Weghalen mislukt: {getattr(exc, 'message', exc)}"
                _done(ctx, row["id"], instance_id, did, q, action, detail, "0%, geen seeders")
                continue
            stuck, reason = _stuck(q, rejects)
            if not stuck:
                continue
            seen.add(did)
            row = _seen_row(ctx, instance_id, q, did, reason, now)
            if not enabled or emergency.active(ctx):
                continue
            # een her-koppelde import die na een uur nog vastzit, is niet gelukt: stap 2
            failed_retarget = row["action"] == "retargeted_import" and \
                (_utc(row["acted_at"]) or datetime.now(UTC)) <= datetime.now(UTC) - \
                timedelta(hours=RETARGET_CONFIRM_HOURS)
            if row["action"] and not failed_retarget:
                continue
            since = _utc(row["first_seen_at"]) or datetime.now(UTC)
            state = str(q.get("trackedDownloadState") or "").lower()
            wait = blocked_hours if state in BLOCKED_STATES or "IDENTITY_MISMATCH" in reason \
                else hours
            if datetime.now(UTC) - since < timedelta(hours=wait):
                continue
            target: dict[str, Any] = {"ok": False}
            if "IDENTITY_MISMATCH" in reason and not failed_retarget:
                try:
                    target = await find_target(ctx, client, instance_id, q)
                except ArrError as exc:
                    target = {"ok": False, "reason_nl": f"Sonarr: {exc.message}"}
            try:
                if target.get("ok") and await _manual_import(client, did, target["files"]):
                    action = "retargeted_import"
                    detail = f"Geïmporteerd op de juiste aflevering: {target['reason_nl']}"
                    retargeted += 1
                    notify(ctx, "success", f"Vastgelopen download alsnog geïmporteerd: "
                           f"{q.get('title') or did}", detail[:400], link="/downloads",
                           instance_id=instance_id,
                           dedupe_key=f"stuck-retarget|{instance_id}|{did}")
                else:
                    why = reason if not target.get("reason_nl") else \
                        f"{reason} (niet te koppelen: {target['reason_nl']})"
                    action, detail = "removed_blocklisted", await _replace(
                        ctx, client, instance_id, q, why)
                    fixed += 1
            except ArrError as exc:
                action, detail = "failed", f"Weghalen mislukt: {exc.message}"
            _done(ctx, row["id"], instance_id, did, q, action, detail, reason)
        # niet meer in de wachtrij en nooit afgehandeld: vergeten. Een download die nog op een
        # blijvende weigering staat (lege poll) houdt zijn klok.
        keep = {d.upper() for d in seen} | set(rejects)
        rows = ctx.db.fetch_all("SELECT id, download_id FROM stuck_import_actions WHERE "
                                "instance_id=? AND action IS NULL", (instance_id,))
        gone = [int(r["id"]) for r in rows if str(r["download_id"] or "").upper() not in keep]
        for rid in gone:
            ctx.db.execute("DELETE FROM stuck_import_actions WHERE id=?", (rid,))
    return {"checked": len(seen), "fixed": fixed, "retargeted": retargeted} | (
        {"replaced_no_seeders": replaced} if replaced else {})


def _done(ctx: AppContext, row_id: int, instance_id: str, did: str, q: dict[str, Any],
          action: str, detail: str, reason: str) -> None:
    ctx.db.execute("UPDATE stuck_import_actions SET action=?, acted_at=?, detail=? WHERE id=?",
                   (action, utcnow(), detail[:1000], row_id))
    audit(ctx.db, actor=ACTOR, action=f"imports.stuck_{action}", target_type="download",
          target_id=did, instance_id=instance_id, reason=reason[:500],
          new_value={"title": q.get("title"), "detail": detail[:500]})

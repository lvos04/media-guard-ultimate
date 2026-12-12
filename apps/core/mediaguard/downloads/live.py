"""Wat er nú gedownload wordt, rechtstreeks uit SABnzbd en qBittorrent (rapport 7, A2).

Activiteit → Downloads las alleen de wachtrijen van de MediaGuard-instanties. Grabs van de
oude Sonarr/Radarr (tijdens de migratie nog leidend) of downloads die meteen in de client
staan, bleven zo onzichtbaar ("0 · Er wordt nu niets gedownload"). Hier lezen we de
downloadclients zelf (alleen-lezen) en de wachtrijen van de oude installaties zolang de
migratie loopt. Een client die niet antwoordt geeft een fout, nooit stilzwijgend '0'.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx

from mediaguard.db import Error as DbError
from mediaguard.provisioning.templates import owned_name
from mediaguard.read_observation import observation_read

if TYPE_CHECKING:
    from mediaguard.context import AppContext

LOGGER = logging.getLogger(__name__)
TIMEOUT = 8.0

# qBittorrent-toestanden waarin nog (echt) gedownload wordt of de download wacht
QBIT_ACTIVE = {"downloading", "forcedDL", "metaDL", "forcedMetaDL", "stalledDL", "queuedDL",
               "pausedDL", "stoppedDL", "checkingDL", "allocating"}
QBIT_DOWNLOADING = {"downloading", "forcedDL", "metaDL", "forcedMetaDL"}
SAB_DOWNLOADING = {"Downloading", "Fetching", "Grabbing"}
STATUS_NL = {"downloading": "Downloaden", "queued": "In wachtrij", "paused": "Gepauzeerd",
             "stalled": "Geen bronnen", "processing": "Uitpakken/controleren"}
# qBittorrent-toestanden van een torrent die geen bron vindt (MG-148 B)
QBIT_DEAD = {"stalledDL", "metaDL", "forcedMetaDL"}


class DownloadLoginRequired(RuntimeError):
    """De client vereist een aanmelding die de leesconnector niet mag uitvoeren."""


def _base(dc: Any) -> str:
    scheme = "https" if dc.use_ssl else "http"
    sub = str(dc.url_base or "").strip("/")
    return f"{scheme}://{dc.host}:{dc.port}" + (f"/{sub}" if sub else "")


def _transport(ctx: AppContext) -> Any:
    return ctx.services.get("live_download_transport") or \
        ctx.services.get("failure_lookup_transport")


def _float(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _sab_status(status: str) -> str:
    if status in SAB_DOWNLOADING:
        return "downloading"
    if status == "Paused":
        return "paused"
    if status in ("Queued", "Propagating", "Checking"):
        return "queued"
    return "processing"


def _download_id(row: dict[str, Any], field: str) -> str:
    value = row.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Downloadrij zonder identiteit")
    return value.strip().upper()


async def _sab(ctx: AppContext, dc: Any) -> list[dict[str, Any]]:
    from mediaguard.provisioning.store import dc_secret

    key = ctx.secrets.get(dc_secret(dc.name, "api_key"))
    if not key:
        raise ValueError("geen API-sleutel ingesteld")
    params: dict[str, Any] = {"mode": "queue", "output": "json", "apikey": key, "limit": 500}
    async with httpx.AsyncClient(timeout=TIMEOUT, transport=_transport(ctx)) as client:
        resp = await client.get(f"{_base(dc)}/api", params=params)
        resp.raise_for_status()
        data = resp.json()
    queue = data.get("queue") if isinstance(data, dict) and not data.get("error") else None
    if not isinstance(queue, dict) or not isinstance(queue.get("slots"), list):
        raise ValueError("SABnzbd gaf geen wachtrij")
    paused_all = bool(queue.get("paused"))
    out = []
    for s in queue.get("slots") or []:
        mb, left = _float(s.get("mb")), _float(s.get("mbleft"))
        status = "paused" if paused_all else _sab_status(str(s.get("status") or ""))
        out.append({
            "download_id": _download_id(s, "nzo_id"), "client": dc.name,
            "protocol": "usenet", "release": str(s.get("filename") or ""),
            "category": str(s.get("cat") or ""), "status": status,
            "status_nl": STATUS_NL.get(status, status),
            "progress": round(_float(s.get("percentage")), 1) if mb else None,
            "size": int(mb * 1024**2), "size_left": int(left * 1024**2),
            "time_left": s.get("timeleft") or None})
    return out


async def _qbit(ctx: AppContext, dc: Any) -> list[dict[str, Any]]:
    from mediaguard.provisioning.store import dc_secret

    password = ctx.secrets.get(dc_secret(dc.name, "password")) or ""
    if observation_read.get() and (dc.username or password):
        raise DownloadLoginRequired
    async with httpx.AsyncClient(base_url=_base(dc), timeout=TIMEOUT,
                                 transport=_transport(ctx)) as client:
        if dc.username or password:
            login = await client.post("/api/v2/auth/login",
                                      data={"username": dc.username, "password": password})
            login.raise_for_status()
            if login.text.strip().lower().startswith("fails"):
                raise ValueError("inloggen geweigerd")
        resp = await client.get("/api/v2/torrents/info")
        resp.raise_for_status()
        rows = resp.json()
    if not isinstance(rows, list):
        raise ValueError("qBittorrent gaf geen downloadlijst")
    out = []
    for t in rows:
        identity = _download_id(t, "hash")
        state = str(t.get("state") or "")
        if state not in QBIT_ACTIVE:
            continue
        status = "downloading" if state in QBIT_DOWNLOADING else \
            "stalled" if state == "stalledDL" else \
            "paused" if state in ("pausedDL", "stoppedDL") else "queued"
        size, left = int(_float(t.get("size"))), int(_float(t.get("amount_left")))
        eta = int(_float(t.get("eta")))
        added = int(_float(t.get("added_on")))
        out.append({
            "download_id": identity, "client": dc.name,
            "protocol": "torrent", "release": str(t.get("name") or ""),
            "category": str(t.get("category") or ""), "status": status,
            "status_nl": STATUS_NL.get(status, status),
            "progress": round(_float(t.get("progress")) * 100, 1),
            "size": size, "size_left": left,
            "time_left": (f"{eta // 3600}:{eta % 3600 // 60:02d}:{eta % 60:02d}"
                          if 0 < eta < 8640000 else None),
            "state": state, "num_seeds": _int(t.get("num_seeds")),
            "num_complete": _int(t.get("num_complete")), "dlspeed": int(_float(t.get("dlspeed"))),
            "added_on": added if added > 0 else None})
    return out


def _int(v: Any) -> int | None:
    return None if v is None else int(_float(v))


def dead_torrent(item: dict[str, Any]) -> bool:
    """0%-torrent zonder bronnen: geen voortgang, geen snelheid, vastgelopen en geen seeders
    (en geen complete kopieën in de zwerm). Zonder ``num_complete`` alleen bij een
    vastgelopen qBittorrent-toestand. Onbekend aantal seeders: nooit dood."""
    if item.get("protocol") != "torrent" or item.get("num_seeds") is None:
        return False
    size, left = int(item.get("size") or 0), int(item.get("size_left") or 0)
    if not (_float(item.get("progress")) <= 0.0 or (size > 0 and left >= size)) or \
            _float(item.get("dlspeed")) > 0 or int(item["num_seeds"]) != 0:
        return False
    if item.get("num_complete") is None:
        return item.get("state") in QBIT_DEAD
    return int(item["num_complete"]) == 0 and (item.get("state") in QBIT_DEAD
                                               or item.get("status") == "stalled")


def dead_since(item: dict[str, Any], first_seen: datetime | None = None,
               now: datetime | None = None) -> datetime | None:
    """Vanaf wanneer de torrent er staat: ``added_on`` van qBittorrent (als die geldig is,
    dus niet in de toekomst), anders het eerste moment dat MediaGuard hem dood zag
    (``stuck_import_actions.first_seen_at``)."""
    added = item.get("added_on")
    if isinstance(added, int | float) and added > 0:
        at = datetime.fromtimestamp(added, UTC)
        if at <= (now or datetime.now(UTC)):
            return at
    return first_seen


def expired_dead(item: dict[str, Any], hours: float, first_seen: datetime | None,
                 now: datetime | None = None) -> bool:
    """Bevestigd dode 0%-torrent (H1). Alle drie nodig:

    1. nu dood (``dead_torrent``);
    2. MediaGuard zag hem zelf over minstens twee controles dood: ``first_seen`` komt uit de
       eigen trackingrij, die gewist wordt zodra de torrent niet meer dood is, en ligt minstens
       ``min(hours, 1)`` uur terug. Een herstart, wachtrij of tracker-hik leidt zo nooit bij de
       eerste waarneming tot verwijderen;
    3. in totaal minstens ``hours`` (``imports.stuck_after_hours``) oud (``dead_since``)."""
    if first_seen is None or not dead_torrent(item):
        return False
    now = now or datetime.now(UTC)
    if now - first_seen < timedelta(hours=min(float(hours), 1.0)):
        return False
    since = dead_since(item, first_seen, now)
    return since is not None and now - since >= timedelta(hours=hours)


async def client_downloads(ctx: AppContext) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(lopende downloads per client, fouten per client). Alleen-lezen."""
    from mediaguard.provisioning.store import load

    try:
        clients = [dc for dc in load(ctx).download_clients if dc.enabled]
    except (sqlite3.Error, DbError, OSError, ValueError):
        return [], [{"client": "Inrichting", "code": "configuratie_onbeschikbaar",
                     "error": "Downloadconfiguratie niet beschikbaar."}]

    async def one(dc: Any) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        try:
            if dc.implementation == "Sabnzbd":
                return await _sab(ctx, dc), None
            if dc.implementation == "QBittorrent":
                return await _qbit(ctx, dc), None
            return [], {"client": dc.name, "code": "capability_unavailable",
                        "error": "Meting van deze client niet ondersteund."}
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
            LOGGER.info("bron_onbereikbaar: downloadclient niet bereikbaar of onleesbaar.")
            return [], {"client": dc.name, "code": "bron_onbereikbaar",
                        "error": "Downloadclient niet bereikbaar of onleesbaar."}

    results = await asyncio.gather(*(one(dc) for dc in clients))
    items = [i for r in results for i in r[0]]
    errors = [r[1] for r in results if r[1]]
    return items, errors


def _migration_active(ctx: AppContext) -> bool:
    row = ctx.db.fetch_one("SELECT COUNT(*) AS n FROM migration_runs WHERE status='active'")
    return bool(row and int(row["n"]))


async def source_queues(ctx: AppContext) -> tuple[list[tuple[Any, list[dict[str, Any]]]],
                                                  list[dict[str, Any]]]:
    """Wachtrijen van de OUDE Sonarr/Radarr zolang de migratie loopt (alleen-lezen)."""
    from mediaguard.migration.sources import list_sources, source_client

    if not _migration_active(ctx):
        return [], []
    out: list[tuple[Any, list[dict[str, Any]]]] = []
    errors: list[dict[str, Any]] = []
    for row in list_sources(ctx):
        if row["kind"] != "live" or not row.get("api_key_set"):
            continue
        try:
            async with source_client(ctx, row["id"], timeout=TIMEOUT) as client:
                extra = ({"includeSeries": "true", "includeEpisode": "true"}
                         if row["app"] == "sonarr" else {"includeMovie": "true"})
                queue = await client.get("queue", page=1, pageSize=100, **extra)
        except Exception:  # noqa: BLE001 - geen externe fouttekst in de gedeelde activiteit
            errors.append({"instance_id": f"source:{row['id']}",
                           "name": f"{row['name']} (oude installatie)",
                           "error": "De wachtrij van de oude installatie is niet bereikbaar."})
            continue
        records = (queue.get("records") if isinstance(queue, dict) else queue) or []
        out.append((row, records))
    return out, errors


class ClientDownload(dict[str, Any]):
    """Activiteitsrij die de clientwachtrij zelf bevestigt. De herkomst blijft buiten de JSON."""


def merge(arr_items: list[dict[str, Any]], client_items: list[dict[str, Any]]
          ) -> list[dict[str, Any]]:
    """Voeg clientdownloads toe die geen enkele Sonarr/Radarr-wachtrij kent, en vul bij
    gekoppelde items voortgang/status uit de client aan (die is actueler)."""
    by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for client in client_items:
        by_id[client["download_id"]].append(client)
    linked: set[tuple[str, str, str]] = set()
    out = []
    for hit in arr_items:
        candidates = [
            c for c in by_id.get(str(hit.get("download_id") or "").upper(), [])
            if (not hit.get("protocol") or hit["protocol"].lower() == c["protocol"])
            and (not hit.get("client") or hit["client"] in (c["client"], owned_name(c["client"])))
        ]
        if len(candidates) != 1:
            out.append(hit)
            continue
        c = candidates[0]
        if hit.get("progress") is None:
            hit["progress"] = c["progress"]
        if c["status"] == "downloading" and hit.get("status") in ("queued", "", None):
            hit["status"] = "downloading"
        hit.setdefault("time_left", c.get("time_left"))
        # Een reeds benoemde Arr-rij houdt haar bronnaam, ook wanneer de client haar ziet.
        hit["client"] = hit.get("client") or c["client"]
        hit["protocol"] = c["protocol"]
        out.append(ClientDownload(hit))
        linked.add((c["protocol"], c["download_id"], c["client"]))
    for c in client_items:
        if (c["protocol"], c["download_id"], c["client"]) in linked:
            continue
        out.append(ClientDownload({
            "id": None, "instance_id": None, "instance_name": None,
            "title": c["release"], "release": c["release"], "protocol": c["protocol"],
            "client": c["client"], "status": c["status"], "state": c["status"],
            "status_nl": c["status_nl"], "progress": c["progress"], "size": c["size"],
            "size_left": c["size_left"], "eta": None, "time_left": c["time_left"],
            "quality": None, "warning": False, "messages": [], "messages_nl": [],
            "link": None, "awaiting_import": False, "download_id": c["download_id"],
            "movie_id": None, "series_id": None, "episode_id": None, "can_import": False,
            "category": c["category"], "only_in_client": True}))
    return out

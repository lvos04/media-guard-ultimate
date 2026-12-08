"""MG-144: interleave-hercontrole van bestaande AV1-bestanden en verliesloos remuxherstel.

Vóór 1.4.3 kwamen AV1-encodes (CPU-hervatpunten uit 1.3.5–1.3.8, GPU uit 1.4.2) soms met al
het geluid achter het eerste beeldblok op schijf; Emby's HLS-transcode begon dan met een
segment met het geluid van de hele aflevering. Deze module:

1. **Hercontrole** (``interleave.scan``): alle AV1-resultaten (afgeronde encodes én AV1 in
   de bibliotheek, ontdubbeld op pad) één voor één via de streamende interleavecontrole van
   de encoder. Uitkomst per bestand in ``interleave_checks``; ongewijzigde bestanden met een
   vaste uitkomst worden overgeslagen. Pauzeert bij de noodstop.
2. **Herstel** (``encode.interleave_repair``): de encoder remuxt verliesloos naar staging en
   verifieert volledig; daarna vervangt een gewone vervangingstransactie (met quarantaine) het
   bibliotheekbestand. Eén bestand tegelijk; de noodstop houdt het tegen.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from mediaguard import jobs
from mediaguard.arr.client import ArrError, ArrNotFound, real_path
from mediaguard.audit import audit
from mediaguard.auth import Principal, require_operator, require_viewer
from mediaguard.context import AppContext, get_app_context
from mediaguard.db import dumps, loads, utcnow
from mediaguard.encoding.client import EncoderError, EncoderUnavailable, get_encoder_client
from mediaguard.instances.registry import arr_client, get_instance
from mediaguard.recovery.fsops import FileStat

if TYPE_CHECKING:
    from mediaguard.jobs import JobContext

LOGGER = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/encoding/interleave", tags=["encoding"])

JOB_SCAN = "interleave.scan"
JOB_REPAIR = "encode.interleave_repair"  # "encode."-voorvoegsel: de noodstop houdt hem tegen
ACTIEF = ("queued", "running", "retry_scheduled")
LOPEND_HERSTEL = ("wachtend", "bezig")
#: Een ongewijzigd bestand met deze uitkomst wordt niet opnieuw gelezen.
VAST = ("ok", "afwijkend")
NOODSTOP_WACHT_S = 300
TRANSACTIE_POLL_S = 2.0
#: Langer dan dit wachten op een transactie: de job geeft het op (Waiting) en volgt hem later.
TRANSACTIE_MAX_S = 6 * 3600
#: Transactiestaten waarin de transactie niets meer doet; alleen dan mag een oud id weg.
_EINDSTATEN = "('committed','rolled_back','aborted','conflict')"
#: Wis een transactie-id (en staging) alleen als die transactie klaar is; een lopende volgen we.
_LOPEND = ("herstel_transactie_id IN (SELECT id FROM replacement_transactions "
           f"WHERE state NOT IN {_EINDSTATEN})")
_WIS_KLAAR_TXN = (f"herstel_transactie_id=CASE WHEN {_LOPEND} THEN herstel_transactie_id END, "
                  f"herstel_staged_pad=CASE WHEN {_LOPEND} THEN herstel_staged_pad END")


# ── kandidaten ─────────────────────────────────────────────────────────────────
def _codec_expr(ctx: AppContext) -> str:
    return ("(CASE WHEN media_info_json IS JSON THEN media_info_json::jsonb ->> 'videoCodec' END)"
            if ctx.db.DIALECT == "postgres" else "json_extract(media_info_json,'$.videoCodec')")


def kandidaten(ctx: AppContext) -> dict[str, dict[str, Any]]:
    """Pad → herkomst. Afgeronde encodes (ook van vóór 1.4, origineel al weg uit quarantaine)
    en AV1-bestanden in de bibliotheek (Arr-mediainfo), ontdubbeld op pad."""
    uit: dict[str, dict[str, Any]] = {}
    for r in ctx.db.fetch_dicts(
            "SELECT e.id, e.instance_id, e.media_kind, e.provider_id, e.source_path, "
            "e.decision_json, t.final_path FROM encoding_jobs e LEFT JOIN "
            "replacement_transactions t ON t.id = e.transaction_id "
            "WHERE e.status = 'committed' AND e.trial_only = 0 ORDER BY e.id"):
        pad = str(r["final_path"] or r["source_path"] or "")
        if pad:
            uit[pad] = {"instance_id": r["instance_id"], "media_kind": r["media_kind"],
                        "provider_id": r["provider_id"], "encoding_job_id": r["id"],
                        "refresh": (loads(r["decision_json"], {}) or {}).get("refresh") or {}}
    for r in ctx.db.fetch_dicts(
            "SELECT instance_id, kind, provider_id, owner_provider_id, path FROM lib_files "
            f"WHERE path IS NOT NULL AND LOWER(COALESCE({_codec_expr(ctx)},'')) "
            "IN ('av1','av01') ORDER BY id"):
        film = r["kind"] == "movie"
        uit.setdefault(str(r["path"]), {
            "instance_id": r["instance_id"], "media_kind": f"{r['kind']}_file",
            "provider_id": str(r["provider_id"]), "encoding_job_id": None,
            "refresh": {"command": "RefreshMovie", "movieIds": [r["owner_provider_id"]],
                        "movie_id": r["owner_provider_id"]} if film else
            {"command": "RescanSeries", "seriesId": r["owner_provider_id"]}})
    return uit


def bijwerken_kandidaten(ctx: AppContext) -> int:
    nieuw = 0
    for pad, h in kandidaten(ctx).items():
        nieuw += ctx.db.execute(
            "INSERT INTO interleave_checks(pad,instance_id,media_kind,provider_id,"
            "encoding_job_id,refresh_json,bijgewerkt_op) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT (pad) DO NOTHING",
            (pad, h["instance_id"], h["media_kind"], h["provider_id"], h["encoding_job_id"],
             dumps(h["refresh"]), utcnow()))
    return nieuw


def _stat(pad: str) -> FileStat | None:
    try:
        return FileStat.of(Path(pad))
    except (FileNotFoundError, NotADirectoryError):
        return None


# ── actueel pad bij Sonarr/Radarr (MG-146 punt 4) ──────────────────────────────
REDEN_WEG = "Bestand niet gevonden (ook niet bij Sonarr/Radarr)"
REDEN_ONBEREIKBAAR = "Bestand niet gevonden; instantie niet bereikbaar"
REDEN_ONBEKEND = "Bestand niet gevonden"


class ArrPaden:
    """Per scan: hoofdmappen eenmalig per instantie, en een onbereikbare instantie wordt
    daarna met rust gelaten (geen herhaalde time-outs, geen dubbele API-aanroepen)."""

    def __init__(self, ctx: AppContext) -> None:
        self.ctx = ctx
        self.roots: dict[str, list[dict[str, Any]]] = {}
        self.onbereikbaar: set[str] = set()

    async def _roots(self, client: Any, instance_id: str) -> list[dict[str, Any]]:
        if instance_id not in self.roots:
            try:
                self.roots[instance_id] = list(await client.root_folders())
            except ArrError:  # zonder hoofdmappen: het pad zoals Sonarr/Radarr het geeft
                self.roots[instance_id] = []
        return self.roots[instance_id]

    def _ids(self, rij: dict[str, Any]) -> tuple[int | None, int | None]:
        """(bestand-id, aflevering- of film-id) uit de rij en de bibliotheekcache."""
        db, iid = self.ctx.db, rij["instance_id"]
        film = str(rij["media_kind"] or "").startswith("movie")
        fid = int(rij["provider_id"]) if str(rij["provider_id"] or "").isdigit() and \
            str(rij["media_kind"] or "").endswith("_file") else None
        kind = "movie" if film else "episode"
        lib = db.fetch_one("SELECT provider_id, owner_provider_id FROM lib_files WHERE "
                           "instance_id=? AND kind=? AND (provider_id=? OR path=?) "
                           "ORDER BY (provider_id=?) DESC", (iid, kind, fid or -1, rij["pad"],
                                                              fid or -1))
        if fid is None and lib:
            fid = int(lib["provider_id"])
        if film:
            refresh = loads(rij["refresh_json"], {}) or {}
            owner = (lib["owner_provider_id"] if lib else None) or refresh.get("movie_id")
            return fid, int(owner) if owner else None
        ep = db.fetch_one("SELECT provider_id FROM lib_episodes WHERE instance_id=? AND "
                          "episode_file_id=?", (iid, fid)) if fid else None
        return fid, int(ep["provider_id"]) if ep else None

    async def _bestanden(self, client: Any, app: str, fid: int | None, oid: int | None
                         ) -> AsyncIterator[dict[str, Any]]:
        """Kandidaat-bestandsrecords, één voor één (de aanroeper stopt bij het eerste dat op
        schijf staat): eerst via het bekende bestand-id (hernoemd = zelfde id), daarna via
        aflevering/film (opnieuw gedownload = nieuw bestand-id, zelfde aflevering)."""
        sonarr = app == "sonarr"
        if fid:
            with contextlib.suppress(ArrNotFound):
                yield await (client.episode_file_get(fid) if sonarr else client.movie_file_get(fid))
        if not oid:
            return
        try:
            if sonarr:
                nieuw = int((await client.episode_get(oid)).get("episodeFileId") or 0)
                if nieuw and nieuw != fid:
                    yield await client.episode_file_get(nieuw)
            else:
                for f in await client.movie_files(oid):
                    if f.get("id") != fid:
                        yield f
        except ArrNotFound:
            pass

    async def zoek(self, rij: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        """(actueel bestandsrecord met bestaand pad | None, reden bij ontbreken). Gooit nooit."""
        iid = str(rij["instance_id"] or "")
        inst = get_instance(self.ctx, iid) if iid else None
        if inst is None or inst.app not in ("sonarr", "radarr"):
            return None, REDEN_ONBEKEND
        if iid in self.onbereikbaar:
            return None, REDEN_ONBEREIKBAAR
        fid, oid = self._ids(rij)
        if not fid and not oid:
            return None, REDEN_ONBEKEND
        try:
            async with arr_client(self.ctx, iid) as client:
                roots = await self._roots(client, iid)
                async for f in self._bestanden(client, inst.app, fid, oid):
                    if not f.get("path"):
                        continue
                    pad = real_path(roots, str(f["path"]))
                    if await asyncio.to_thread(_stat, pad) is not None:
                        return {**f, "path": pad}, ""
        except ArrError as exc:
            LOGGER.warning("actueel pad niet op te vragen (%s): %s", iid, exc.message)
            self.onbereikbaar.add(iid)
            return None, REDEN_ONBEREIKBAAR
        except Exception:  # noqa: BLE001 - de scan mag hier nooit op stranden
            LOGGER.warning("actueel pad niet op te vragen (%s)", iid, exc_info=True)
            return None, REDEN_ONBEKEND
        return None, REDEN_WEG


def _verplaats(ctx: AppContext, rij: dict[str, Any], f: dict[str, Any]) -> dict[str, Any] | None:
    """Zet pad (en bestand-id) van de rij en de bibliotheekcache op het actuele bestand.
    None als dat pad al een eigen rij heeft: de verouderde rij verdwijnt dan."""
    nieuw = str(f["path"])
    if nieuw == rij["pad"]:
        return rij
    if ctx.db.fetch_one("SELECT 1 AS x FROM interleave_checks WHERE pad=?", (nieuw,)):
        ctx.db.execute("DELETE FROM interleave_checks WHERE id=?", (rij["id"],))
        return None
    kind = "movie" if str(rij["media_kind"] or "").startswith("movie") else "episode"
    ctx.db.execute("UPDATE lib_files SET path=?, relative_path=NULL, size=COALESCE(?,size) "
                   "WHERE instance_id=? AND kind=? AND (path=? OR provider_id=?)",
                   (nieuw, f.get("size"), rij["instance_id"], kind, rij["pad"],
                    f.get("id") or -1))
    fid = str(f["id"]) if f.get("id") else rij["provider_id"]
    ctx.db.execute("UPDATE interleave_checks SET pad=?, provider_id=?, status='nieuw', "
                   "bestandsgrootte=NULL, mtime_ns=NULL, bijgewerkt_op=? WHERE id=?",
                   (nieuw, fid, utcnow(), rij["id"]))
    return _rij(ctx, int(rij["id"]))


def _geen_av1(f: dict[str, Any]) -> bool:
    codec = str((f.get("mediaInfo") or {}).get("videoCodec") or "").lower()
    return bool(codec) and codec not in ("av1", "av01")


def _rij(ctx: AppContext, rid: int) -> dict[str, Any] | None:
    rows = ctx.db.fetch_dicts("SELECT * FROM interleave_checks WHERE id=?", (rid,))
    return rows[0] if rows else None


def _zet(ctx: AppContext, rid: int, where: str = "", ruw: str = "", *,
         where_args: tuple[Any, ...] = (), **velden: Any) -> int:
    kolommen = ",".join([f"{k}=?" for k in velden] + ([ruw] if ruw else []))
    return ctx.db.execute(f"UPDATE interleave_checks SET {kolommen},bijgewerkt_op=? "  # noqa: S608
                          f"WHERE id=?{where}", (*velden.values(), utcnow(), rid, *where_args))


# ── hercontrole ────────────────────────────────────────────────────────────────
def scanvolgorde(ctx: AppContext) -> list[dict[str, Any]]:
    """MG-146: eerst de eigen encodes (sinds 1.3.5 allemaal met hervatpunten, nieuwste eerst:
    daar zat de fout), daarna de overige AV1-bestanden uit de bibliotheek, kleinste eerst
    zodat series niet achter 4K-remuxen verdwijnen. Bestanden met een vaste uitkomst
    volgen achteraan: nieuw werk gaat voor."""
    return ctx.db.fetch_dicts(
        "SELECT c.id FROM interleave_checks c LEFT JOIN lib_files f ON f.path=c.pad "
        "AND f.instance_id=c.instance_id ORDER BY "
        "CASE WHEN c.status IN ('ok','afwijkend') AND c.gescand_op IS NOT NULL THEN 1 ELSE 0 END, "
        "CASE WHEN c.encoding_job_id IS NOT NULL THEN 0 ELSE 1 END, "
        "CASE WHEN c.encoding_job_id IS NOT NULL THEN -c.encoding_job_id ELSE "
        "COALESCE(f.size, 0) END, c.id")


@jobs.job_handler(JOB_SCAN)
async def _scan_job(jc: JobContext) -> dict[str, Any]:
    ctx = jc.app
    await asyncio.to_thread(bijwerken_kandidaten, ctx)
    _ruim_wees(ctx)
    rijen = scanvolgorde(ctx)
    client = get_encoder_client(ctx)
    arr = ArrPaden(ctx)
    gelezen = overgeslagen = 0
    for i, r in enumerate(rijen):
        jc.progress(i / max(1, len(rijen)))
        jc.check_cancelled()
        if ctx.emergency_stopped():
            raise jobs.Waiting("Noodstop actief: AV1-hercontrole gepauzeerd", NOODSTOP_WACHT_S)
        rij = _rij(ctx, int(r["id"]))
        if rij is None or rij["herstel_status"] in LOPEND_HERSTEL:
            continue
        st = await asyncio.to_thread(_stat, rij["pad"])
        if st is not None and rij["status"] in VAST and \
                (st.size, st.mtime_ns) == (rij["bestandsgrootte"], rij["mtime_ns"]):
            overgeslagen += 1
            continue
        reden = REDEN_ONBEKEND
        if st is None:
            # MG-146: hernoemd of opnieuw gedownload? Vraag het actuele pad bij Sonarr/Radarr
            actueel, reden = await arr.zoek(rij)
            if actueel is not None:
                rij = await asyncio.to_thread(_verplaats, ctx, rij, actueel)
                if rij is None:  # dat pad heeft al een eigen rij; die volgt de scan
                    continue
                st = await asyncio.to_thread(_stat, rij["pad"])
                if _geen_av1(actueel):
                    _zet(ctx, rij["id"], status="ok", max_offset_s=None,
                         toelichting="Vervangen door een bestand dat geen AV1 is",
                         bestandsgrootte=st.size if st else None,
                         mtime_ns=st.mtime_ns if st else None, gescand_op=utcnow(),
                         herstel_status=None, herstel_fout=None)
                    continue
        if st is None:
            uitslag: dict[str, Any] = {"status": "ontbrekend", "max_offset_s": None,
                                       "toelichting": reden}
        else:
            try:
                uitslag = await client.interleave_check(rij["pad"])
            except EncoderUnavailable:
                raise  # hele scan later opnieuw; gedane bestanden worden overgeslagen
            except EncoderError as exc:
                uitslag = {"status": "onbeslist", "max_offset_s": None,
                           "toelichting": f"Controle niet gelukt: {str(exc)[:300]}"}
            gelezen += 1
        nieuw = uitslag.get("status") if uitslag.get("status") in (
            "ok", "afwijkend", "onbeslist", "ontbrekend") else "onbeslist"
        # een gewijzigd bestand is een ander bestand: een oude hersteluitkomst geldt niet meer
        # Race-vrij (MG-146): herstel loopt tijdens de scan. Schrijf alleen als de rij sinds
        # het lezen niet is aangeraakt (herstel, wijziging): een verse uitkomst wordt nooit
        # met verouderde scandata overschreven; de volgende scan beoordeelt hem opnieuw.
        _zet(ctx, rij["id"], " AND bijgewerkt_op=? AND (herstel_status IS NULL OR "
             "herstel_status NOT IN ('wachtend','bezig'))", _WIS_KLAAR_TXN,
             where_args=(rij["bijgewerkt_op"],), status=nieuw,
             max_offset_s=uitslag.get("max_offset_s"),
             toelichting=str(uitslag.get("toelichting") or "")[:1000],
             bestandsgrootte=uitslag.get("size", st.size if st else None),
             mtime_ns=uitslag.get("mtime_ns", st.mtime_ns if st else None),
             gescand_op=utcnow(), herstel_status=None, herstel_fout=None)
    ctx.events.publish("encoding.interleave", {"scan": "klaar"}, persist=False)
    return {"bestanden": len(rijen), "gelezen": gelezen, "overgeslagen": overgeslagen,
            "afwijkend": _telling(ctx).get("afwijkend", 0)}


def _actieve_job(ctx: AppContext, job_type: str) -> dict[str, Any] | None:
    rows = ctx.db.fetch_dicts(
        "SELECT id,status FROM jobs WHERE job_type=? AND status IN (?,?,?) ORDER BY id "
        "LIMIT 1", (job_type, *ACTIEF))
    return rows[0] if rows else None


def _start_job(ctx: AppContext, job_type: str, actor: str) -> tuple[int, bool]:
    """(job-id, al bezig). Eén actieve job per soort; de runner draait ze exclusief."""
    if (actief := _actieve_job(ctx, job_type)) is not None:
        return int(actief["id"]), True
    job_id = jobs.enqueue(ctx.db, job_type, {}, max_attempts=3, created_by=actor,
                          priority=150)
    runner = ctx.services.get("jobs")
    if runner is not None:
        runner.wake()
    return job_id, False


# ── herstel ────────────────────────────────────────────────────────────────────
class Herstelfout(Exception):
    """Dit bestand niet; de bibliotheek is onaangeroerd. Volgende bestand mag verder."""


async def _bewaar_staging(ctx: AppContext, staged: str | None) -> None:
    if not staged:
        return
    try:
        await get_encoder_client(ctx).interleave_discard(staged)
    except EncoderError as exc:  # opruimen is niet kritisch; volgende poging ruimt ook op
        LOGGER.warning("staging van de remux niet opgeruimd: %s", exc)


async def _herstel(jc: JobContext, rij: dict[str, Any]) -> None:
    ctx = jc.app
    if not rij["herstel_transactie_id"]:
        await _remux_en_transactie(ctx, rij)
        rij = _rij(ctx, rij["id"]) or rij
    await _volg_transactie(jc, rij)


async def _remux_en_transactie(ctx: AppContext, rij: dict[str, Any]) -> None:
    from mediaguard.recovery import service as recovery_service
    from mediaguard.recovery.release_check import quota_exceeded

    ready = recovery_service.readiness(ctx)
    if not ready["ready"]:
        raise Herstelfout("Vervangen kan nu niet: " + "; ".join(ready["reasons"]))
    if quota_exceeded(ctx):
        raise Herstelfout("Quarantaine vol: eerst ruimte maken")
    st = await asyncio.to_thread(_stat, rij["pad"])
    if st is None:
        raise Herstelfout("Bestand niet gevonden")
    if (st.size, st.mtime_ns) != (rij["bestandsgrootte"], rij["mtime_ns"]):
        raise Herstelfout("Bestand is gewijzigd sinds de controle; controleer opnieuw")
    try:
        res = await get_encoder_client(ctx).interleave_remux(rij["pad"], st.size, st.mtime_ns)
    except EncoderUnavailable:
        raise
    except EncoderError as exc:
        if exc.status == 409 and "Noodstop" in str(exc):
            raise jobs.Waiting("Noodstop actief: herstel gepauzeerd", NOODSTOP_WACHT_S) from exc
        if exc.status == 507:
            raise jobs.Waiting("Te weinig vrije ruimte in de werkmap", 3600) from exc
        raise Herstelfout(f"Remux geweigerd: {str(exc)[:300]}") from exc
    if res.get("uitkomst") != "goedgekeurd":
        raise Herstelfout("Remux niet goedgekeurd, bestand onaangeroerd: "
                          f"{str(res.get('toelichting') or '')[:500]}")
    staged = str(res["staged_path"])
    # Snapshot van core zelf (vóór de remux genomen; de encoder bevestigde dat het bestand
    # tijdens de remux niet veranderde). De transactie vergelijkt hem nog eens vlak vóór
    # het veiligstellen en vlak vóór activeren.
    snapshot = {"size": st.size, "mtime_ns": st.mtime_ns, "inode": st.inode,
                "device": st.device}
    try:
        txn_id, _ = recovery_service.create_transaction(
            ctx, library_path=rij["pad"], staged_path=staged,
            staged_size=int(res["staged_size"]), source_snapshot=snapshot,
            instance_id=rij["instance_id"], media_kind=rij["media_kind"],
            provider_id=rij["provider_id"], refresh=loads(rij["refresh_json"], {}) or {},
            actor="svc:interleave-herstel")
    except Exception:
        await _bewaar_staging(ctx, staged)
        raise
    _zet(ctx, rij["id"], herstel_transactie_id=txn_id, herstel_staged_pad=staged,
         herstel_fout=None, toelichting=str(res.get("toelichting") or "")[:1000],
         max_offset_s=res.get("max_offset_s"))
    audit(ctx.db, actor="svc:interleave-herstel", action="encoding.interleave_remux",
          target_type="file", target_id=rij["id"], instance_id=rij["instance_id"],
          new_value={"transaction_id": txn_id, "max_offset_s": res.get("max_offset_s")})


async def _volg_transactie(jc: JobContext, rij: dict[str, Any]) -> None:
    from mediaguard.recovery.executor import TERMINAL

    ctx = jc.app
    txn_id = int(rij["herstel_transactie_id"])
    begin = time.monotonic()
    while True:
        txn = ctx.db.fetch_one("SELECT state,error FROM replacement_transactions WHERE id=?",
                               (txn_id,))
        if txn is None or txn["state"] in TERMINAL:
            break
        jc.check_cancelled()
        if ctx.emergency_stopped():
            # de transactie zelf breekt bij de noodstop veilig af; daarna hier verder
            raise jobs.Waiting("Noodstop actief: herstel gepauzeerd", NOODSTOP_WACHT_S)
        if time.monotonic() - begin > TRANSACTIE_MAX_S:
            raise jobs.Waiting(f"Transactie {txn_id} is nog niet afgerond; later verder", 600)
        await asyncio.sleep(TRANSACTIE_POLL_S)
    if txn is not None and txn["state"] == "conflict":
        # onverklaarbare toestand: de staging kan de laatste kopie zijn, dus niet opruimen
        _zet(ctx, rij["id"], herstel_status="mislukt", herstel_transactie_id=None,
             herstel_staged_pad=None,
             herstel_fout=("Handmatige beoordeling nodig; staging bewaard in "
                           f"{rij['herstel_staged_pad'] or 'onbekend'}: "
                           f"{txn['error'] or 'conflict'}")[:1000])
        return
    await _bewaar_staging(ctx, rij["herstel_staged_pad"])
    if txn is not None and txn["state"] == "committed":
        st = await asyncio.to_thread(_stat, rij["pad"])
        _zet(ctx, rij["id"], status="ok", herstel_status="hersteld", herstel_fout=None,
             bestandsgrootte=st.size if st else None, mtime_ns=st.mtime_ns if st else None,
             gescand_op=utcnow(), herstel_staged_pad=None, herstel_transactie_id=None)
        return
    _zet(ctx, rij["id"], herstel_status="mislukt", herstel_transactie_id=None,
         herstel_staged_pad=None,
         herstel_fout=("Vervanging niet uitgevoerd, origineel staat er nog: "
                       f"{(txn['error'] if txn else None) or 'transactie onbekend'}")[:1000])


@jobs.job_handler(JOB_REPAIR)
async def _repair_job(jc: JobContext) -> dict[str, Any]:
    ctx = jc.app
    hersteld = mislukt = 0
    try:
        while True:
            if ctx.emergency_stopped():
                raise jobs.Waiting("Noodstop actief: herstel gepauzeerd", NOODSTOP_WACHT_S)
            jc.check_cancelled()
            # een onderbroken 'bezig' (herstart) eerst afmaken
            rows = ctx.db.fetch_dicts(
                "SELECT * FROM interleave_checks WHERE herstel_status IN ('bezig','wachtend') "
                "ORDER BY CASE WHEN herstel_status='bezig' THEN 0 ELSE 1 END, "
                "max_offset_s DESC NULLS LAST, id LIMIT 1")
            if not rows:
                break
            rij = rows[0]
            if not _zet(ctx, rij["id"], " AND herstel_status IN ('bezig','wachtend')",
                        herstel_status="bezig"):
                continue
            ctx.events.publish("encoding.interleave", {"id": rij["id"], "status": "bezig"},
                               persist=False)
            try:
                await _herstel(jc, rij)
            except Herstelfout as exc:
                _zet(ctx, rij["id"], herstel_status="mislukt", herstel_fout=str(exc)[:1000])
            nu = (_rij(ctx, rij["id"]) or {}).get("herstel_status")
            hersteld += nu == "hersteld"
            mislukt += nu == "mislukt"
            ctx.events.publish("encoding.interleave", {"id": rij["id"], "status": nu},
                               persist=False)
    except jobs.JobCancelled:
        # door de gebruiker gestopt: wat nog wachtte, gaat terug naar 'afwijkend'
        ctx.db.execute("UPDATE interleave_checks SET herstel_status=NULL, bijgewerkt_op=? "
                       "WHERE herstel_status='wachtend'", (utcnow(),))
        raise
    except BaseException:
        # containerstop of tijdelijke fout: 'bezig' zonder transactie mag opnieuw beginnen;
        # met transactie volgt de volgende run die transactie (nooit dubbel vervangen)
        ctx.db.execute("UPDATE interleave_checks SET herstel_status='wachtend', bijgewerkt_op=? "
                       "WHERE herstel_status='bezig' AND herstel_transactie_id IS NULL",
                       (utcnow(),))
        raise
    return {"hersteld": hersteld, "mislukt": mislukt}


# ── overzicht ──────────────────────────────────────────────────────────────────
def _telling(ctx: AppContext) -> dict[str, int]:
    uit: dict[str, int] = {}
    for r in ctx.db.fetch_dicts(
            "SELECT status, herstel_status, COUNT(*) AS n FROM interleave_checks "
            "GROUP BY status, herstel_status"):
        uit[r["status"]] = uit.get(r["status"], 0) + int(r["n"])
        if r["herstel_status"]:
            uit[r["herstel_status"]] = uit.get(r["herstel_status"], 0) + int(r["n"])
    return uit


def te_herstellen(ctx: AppContext) -> int:
    row = ctx.db.fetch_one("SELECT COUNT(*) AS n FROM interleave_checks WHERE status='afwijkend' "
                           "AND (herstel_status IS NULL OR herstel_status='mislukt')")
    return int(row["n"]) if row else 0


def _job_view(ctx: AppContext, job_type: str) -> dict[str, Any] | None:
    rows = ctx.db.fetch_dicts(
        "SELECT id,status,progress,error,created_at,started_at,finished_at,result FROM jobs "
        "WHERE job_type=? ORDER BY id DESC LIMIT 1", (job_type,))
    if not rows:
        return None
    job = rows[0]
    job["result"] = loads(job.get("result"), None)
    job["active"] = job["status"] in ACTIEF
    return job


#: Vanaf zoveel seconden voorsprong is het bestand echt kapot voor een transcoder (1.4.2: 100+ s).
ERNSTIG_S = 30.0


def ernst(offset: Any) -> str | None:
    """'ernstig' (>= 30 s: speelt niet goed af), 'licht' (5-30 s: speelt meestal gewoon)."""
    if offset is None:
        return None
    return "ernstig" if float(offset) >= ERNSTIG_S else "licht"


def overzicht(ctx: AppContext) -> dict[str, Any]:
    _ruim_wees(ctx)
    items = ctx.db.fetch_dicts(
        "SELECT id,pad,instance_id,media_kind,status,max_offset_s,toelichting,gescand_op,"
        "herstel_status,herstel_fout,herstel_transactie_id,bestandsgrootte FROM "
        "interleave_checks WHERE status IN ('afwijkend','onbeslist','ontbrekend') "
        "OR herstel_status IS NOT NULL ORDER BY CASE WHEN status='afwijkend' THEN 0 ELSE 1 END, "
        "max_offset_s DESC NULLS LAST, id LIMIT 1000")
    for item in items:
        item["ernst"] = ernst(item["max_offset_s"]) if item["status"] == "afwijkend" else None
    totaal = ctx.db.fetch_one("SELECT COUNT(*) AS n, COUNT(gescand_op) AS gescand "
                              "FROM interleave_checks")
    return {"telling": _telling(ctx), "totaal": int(totaal["n"]) if totaal else 0,
            "gescand": int(totaal["gescand"]) if totaal else 0,
            "te_herstellen": te_herstellen(ctx), "scan": _job_view(ctx, JOB_SCAN),
            "herstel": _job_view(ctx, JOB_REPAIR), "items": items}


# ── API ────────────────────────────────────────────────────────────────────────
class RepairAllBody(BaseModel):
    ids: list[int] | None = Field(default=None, max_length=5000)


@router.get("")
async def get_overview(_: Principal = Depends(require_viewer),
                       ctx: AppContext = Depends(get_app_context)) -> dict[str, Any]:
    return await asyncio.to_thread(overzicht, ctx)


@router.post("/scan")
async def start_scan(principal: Principal = Depends(require_operator),
                     ctx: AppContext = Depends(get_app_context)) -> dict[str, Any]:
    job_id, bezig = _start_job(ctx, JOB_SCAN, principal.actor)
    if not bezig:
        audit(ctx.db, actor=principal.actor, action="encoding.interleave_scan",
              target_type="job", target_id=job_id)
    return {"job_id": job_id, "al_bezig": bezig}


def _markeer(ctx: AppContext, ids: list[int] | None) -> int:
    sql = ("UPDATE interleave_checks SET herstel_status='wachtend', herstel_fout=NULL, "
           f"{_WIS_KLAAR_TXN}, bijgewerkt_op=? WHERE status='afwijkend' AND "
           "(herstel_status IS NULL OR herstel_status='mislukt')")
    if ids is None:
        return ctx.db.execute(sql, (utcnow(),))
    if not ids:
        return 0
    return ctx.db.execute(sql + f" AND id IN ({','.join('?' * len(ids))})",  # noqa: S608
                          (utcnow(), *ids))


def _ruim_wees(ctx: AppContext) -> None:
    """Zonder actieve herstel-job (opgegeven na fouten): 'wachtend' en 'bezig' mogen opnieuw.
    Een nog lopende transactie blijft aan de rij hangen; de volgende herstelronde volgt die."""
    if _actieve_job(ctx, JOB_REPAIR) is None:
        ctx.db.execute("UPDATE interleave_checks SET herstel_status=NULL, bijgewerkt_op=? "
                       "WHERE herstel_status IN ('wachtend','bezig')", (utcnow(),))


def _start_herstel(ctx: AppContext, ids: list[int] | None, actor: str) -> dict[str, Any]:
    if ctx.emergency_stopped():
        raise HTTPException(409, "Noodstop actief: herstellen kan nu niet")
    _ruim_wees(ctx)
    gemarkeerd = _markeer(ctx, ids)
    if not gemarkeerd and not _actieve_job(ctx, JOB_REPAIR):
        raise HTTPException(409, "Niets te herstellen (al bezig, al hersteld of niet afwijkend)")
    job_id, _ = _start_job(ctx, JOB_REPAIR, actor)
    audit(ctx.db, actor=actor, action="encoding.interleave_repair", target_type="job",
          target_id=job_id, new_value={"bestanden": gemarkeerd, "ids": ids})
    return {"job_id": job_id, "gemarkeerd": gemarkeerd}


@router.post("/{item_id}/repair")
async def repair_one(item_id: int, principal: Principal = Depends(require_operator),
                     ctx: AppContext = Depends(get_app_context)) -> dict[str, Any]:
    rij = _rij(ctx, item_id)
    if rij is None:
        raise HTTPException(404, "Onbekend bestand")
    _ruim_wees(ctx)
    rij = _rij(ctx, item_id) or rij
    if rij["herstel_status"] in LOPEND_HERSTEL:
        raise HTTPException(409, "Herstel loopt al voor dit bestand")
    if rij["status"] != "afwijkend":
        raise HTTPException(409, "Dit bestand is niet afwijkend; niets te herstellen")
    return _start_herstel(ctx, [item_id], principal.actor)


@router.post("/repair-all")
async def repair_all(body: RepairAllBody | None = None,
                     principal: Principal = Depends(require_operator),
                     ctx: AppContext = Depends(get_app_context)) -> dict[str, Any]:
    return _start_herstel(ctx, (body or RepairAllBody()).ids, principal.actor)

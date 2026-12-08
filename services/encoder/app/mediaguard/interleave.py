"""MG-144: bestaande AV1-bestanden op interleaving controleren en verliesloos remuxen.

De encoder leest en schrijft hier alleen in zijn eigen stagingmap; de bibliotheek vervangt
uitsluitend core met een gewone vervangingstransactie (met quarantaine).

Remuxroute (empirisch vergeleken met mkvmerge, zie RAPPORT-BOUW MG-144): ``ffmpeg -copyts -c copy``
met dezelfde invoerindeling als ``hervatpunten._mux``: één invoer voor het beeld, één per
geluidsspoor en één gedeelde voor ondertitels, bijlagen en overige sporen, plus de Cues voorin.
Alle pakketten blijven bit-identiek, met dezelfde tijden (ook een begintijd ≠ 0); mkvmerge
schreef taalcodes om (nld → dut) en kortte de containerduur in.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from app import noodstop, verificatie
from app.config import Settings
from app.media.commandos import CUES_VOORIN
from app.media.dv_controle import kleur_gelijk, mediainfo_kleur
from app.media.probe import probe
from app.mediaguard.service import BridgeError, resolve_media_path

STAGING_PREFIX = "interleave-"
#: Leesgrens voor één controle; ``controleer_interleaving`` neemt minstens de speelduur.
CONTROLE_TIMEOUT_S = 3600.0
REMUX_TIMEOUT_S = 6 * 3600.0
MARGE_MIN = 1 << 30  # vrije ruimte op /work: bron + max(1 GiB, 5 %)
_BEZIG = threading.Lock()  # één remux tegelijk (schijf en RAM sparen)

STATUS = {verificatie.GOEDGEKEURD: "ok", verificatie.AFGEKEURD: "afwijkend",
          verificatie.ONBESLIST: "onbeslist"}


def _stat(path: Path) -> dict[str, int]:
    st = path.stat()
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "inode": st.st_ino,
            "device": st.st_dev}


def controleer(settings: Settings, raw: str) -> dict[str, Any]:
    """Interleavecontrole van één bibliotheekbestand: ok, afwijkend, onbeslist of ontbrekend."""
    try:
        path = resolve_media_path(settings, raw)
    except BridgeError as exc:
        if exc.status_code == 404:
            return {"status": "ontbrekend", "toelichting": "Bestand niet gevonden",
                    "max_offset_s": None}
        raise
    voor = _stat(path)
    uitslag = verificatie.controleer_interleaving(path, None, CONTROLE_TIMEOUT_S, kop=True)
    status = STATUS[uitslag.status]
    toelichting = uitslag.toelichting
    if _stat(path) != voor:
        status, toelichting = "onbeslist", "Bestand veranderde tijdens de controle"
    return {"status": status, "max_offset_s": round(uitslag.max_voorsprong, 3),
            "toelichting": toelichting, "size": voor["size"], "mtime_ns": voor["mtime_ns"]}


def _sporen(path: Path) -> dict[str, Any]:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_chapters", "-show_format",
         "-of", "json", str(path)], capture_output=True, text=True, timeout=300, check=False)
    if result.returncode:
        raise ValueError((result.stderr.strip() or "ffprobe faalde")[:200])
    data: dict[str, Any] = json.loads(result.stdout or "{}")
    return data


def remux_opdracht(bron: Path, doel: Path, streams: list[dict[str, Any]]) -> list[str]:
    """Invoerindeling als ``hervatpunten._mux`` (MG-143): een spoor zonder of met ijle
    pakketten (bijlage, ondertitel) mag nooit een invoer met geluid delen."""
    beeld = next((s["index"] for s in streams if s.get("codec_type") == "video"
                  and not (s.get("disposition") or {}).get("attached_pic")), None)
    if beeld is None:
        raise ValueError("geen videospoor")
    geluid = [s["index"] for s in streams if s.get("codec_type") == "audio"]
    overig = [s["index"] for s in streams if s["index"] != beeld and s["index"] not in geluid]
    invoeren = 1 + len(geluid) + (1 if overig else 0)
    kaarten = ["-map", f"0:{beeld}"]
    for i, spoor in enumerate(geluid):
        kaarten += ["-map", f"{1 + i}:{spoor}"]
    for spoor in overig:
        kaarten += ["-map", f"{1 + len(geluid)}:{spoor}"]
    return ["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-y", "-copyts",
            *(["-i", str(bron)] * invoeren), *kaarten, "-c", "copy",
            "-map_metadata", "0", "-map_chapters", "0", "-max_muxing_queue_size", "9999",
            *CUES_VOORIN, "-f", "matroska", str(doel)]


def _draai(cmd: list[str], timeout: float) -> None:
    """ffmpeg met noodstop- en tijdsbewaking; stderr naar een bestand (geen volle pijp)."""
    with tempfile.TemporaryFile() as fouten, subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=fouten) as proc:
        einde = time.monotonic() + timeout
        while proc.poll() is None:
            if noodstop.active() or time.monotonic() > einde:
                proc.kill()
                proc.wait()
                if noodstop.active():
                    raise BridgeError(409, "Noodstop actief: remux gestopt")
                raise ValueError("remux duurde te lang")
            time.sleep(0.5)
        if proc.returncode:
            fouten.seek(0)
            raise ValueError("ffmpeg: " + fouten.read(400).decode(errors="replace").strip())


def pakketvingerafdruk(path: Path, timeout: float) -> dict[str, str]:
    """sha256 per spoor over alle pakketten (data-sha256, dts, pts, duur, grootte) plus de
    spoorkoppen (extradata, tijdbasis, codec). Eén leesronde, vast geheugen."""
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-map", "0", "-c", "copy",
           "-f", "framehash", "-hash", "sha256", "-"]
    per_spoor: dict[str, Any] = {}
    kop = hashlib.sha256()
    with tempfile.TemporaryFile() as fouten, subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=fouten, text=True, bufsize=1 << 16) as proc:
        wekker = threading.Timer(timeout, proc.kill)
        wekker.start()
        try:
            assert proc.stdout is not None
            for regel in proc.stdout:
                if regel.startswith("#"):
                    if not regel.startswith("#software"):
                        kop.update(regel.encode())
                    continue
                spoor, _, rest = regel.partition(",")
                per_spoor.setdefault(spoor.strip(), hashlib.sha256()).update(rest.encode())
            proc.wait()
        finally:
            wekker.cancel()
        if proc.returncode:
            fouten.seek(0)
            raise ValueError("pakketten niet leesbaar: "
                             + fouten.read(300).decode(errors="replace").strip())
    return {"kop": kop.hexdigest(), **{k: v.hexdigest() for k, v in per_spoor.items()}}


def _soorten(data: dict[str, Any]) -> list[str]:
    return [f"{s.get('codec_type')}:{s.get('codec_name')}" for s in data.get("streams") or []]


def _spoormeta(data: dict[str, Any]) -> list[tuple[Any, ...]]:
    """Per spoor taal, titel, default/forced: Emby leunt erop; de vingerafdruk dekt ze niet."""
    return [((s.get("tags") or {}).get("language"), (s.get("tags") or {}).get("title"),
             (s.get("disposition") or {}).get("default"),
             (s.get("disposition") or {}).get("forced")) for s in data.get("streams") or []]


def _pariteit(bron: Path, doel: Path) -> str | None:
    """Sporen, taal/titel/disposition, hoofdstukken, duur, HDR/DV gelijk? Anders de reden."""
    voor, na = _sporen(bron), _sporen(doel)
    if _soorten(voor) != _soorten(na):
        return f"sporen wijken af ({_soorten(voor)} → {_soorten(na)})"
    if not any(s == "video:av1" for s in _soorten(na)):
        return "geen AV1-videospoor"
    if _spoormeta(voor) != _spoormeta(na):
        return "taal, titel of default/forced van een spoor wijkt af"
    titels = [[(c.get("tags") or {}).get("title") for c in d.get("chapters") or []]
              for d in (voor, na)]
    if titels[0] != titels[1]:
        return "hoofdstukken wijken af"
    duur_voor = (voor.get("format") or {}).get("duration")
    duur_na = (na.get("format") or {}).get("duration")
    if not verificatie._duration_ok(duur_voor, duur_na):
        return f"speelduur wijkt af ({duur_voor} → {duur_na} s)"
    pv, pn = probe(str(bron)) or {}, probe(str(doel)) or {}
    for sleutel in ("is_hdr10", "mastering_display", "content_light", "dv_profile", "hdr10plus"):
        if pv.get(sleutel) != pn.get(sleutel):
            return f"{sleutel} wijkt af"
    kleur_ok, reden = kleur_gelijk(pv.get("kleur"), pn.get("kleur"))
    if not kleur_ok:
        return reden
    if pv.get("is_hdr10") or int(pv.get("dv_profile") or 0):
        container = mediainfo_kleur(doel)
        if container is not None and container["conflicts"]:
            return "container- en bitstreamkleur verschillen"
    return None


def staging_map(settings: Settings, bron: Path) -> Path:
    sleutel = hashlib.sha256(str(bron).encode()).hexdigest()[:16]
    return settings.effective_staging_root / f"{STAGING_PREFIX}{sleutel}"


def remux(settings: Settings, raw: str, size: int, mtime_ns: int) -> dict[str, Any]:
    """Remux naar staging en volledige verificatie. ``uitkomst``: goedgekeurd (core mag
    vervangen), afgekeurd of onbeslist (staging weg, bibliotheek onaangeroerd)."""
    bron = resolve_media_path(settings, raw)
    if bron.suffix.lower() != ".mkv":
        raise BridgeError(422, "Alleen MKV-bestanden worden zo hersteld")
    if noodstop.active():
        raise BridgeError(409, "Noodstop actief")
    snapshot = _stat(bron)
    if (snapshot["size"], snapshot["mtime_ns"]) != (int(size), int(mtime_ns)):
        raise BridgeError(409, "Bestand is gewijzigd sinds de controle; controleer opnieuw")
    if not _BEZIG.acquire(blocking=False):
        raise BridgeError(409, "Er loopt al een remux")
    try:
        root = settings.effective_staging_root
        root.mkdir(parents=True, exist_ok=True)
        nodig = snapshot["size"] + max(MARGE_MIN, snapshot["size"] // 20)
        if shutil.disk_usage(root).free < nodig:
            raise BridgeError(507, "Te weinig vrije ruimte in de werkmap voor de remux")
        map_ = staging_map(settings, bron)
        shutil.rmtree(map_, ignore_errors=True)  # resten van een afgebroken poging
        map_.mkdir()
        doel = map_ / bron.name
        try:
            uitslag = _remux_en_controleer(bron, doel, snapshot)
        except BaseException:
            shutil.rmtree(map_, ignore_errors=True)
            raise
        if uitslag["uitkomst"] != "goedgekeurd":
            shutil.rmtree(map_, ignore_errors=True)
        return uitslag
    finally:
        _BEZIG.release()


def _remux_en_controleer(bron: Path, doel: Path, snapshot: dict[str, int]) -> dict[str, Any]:
    def nee(uitkomst: str, reden: str) -> dict[str, Any]:
        return {"uitkomst": uitkomst, "toelichting": reden}

    try:
        voor = _sporen(bron)
        duur = float((voor.get("format") or {}).get("duration") or 0)
        timeout = max(CONTROLE_TIMEOUT_S, duur)
        _draai(remux_opdracht(bron, doel, voor.get("streams") or []), REMUX_TIMEOUT_S)
        interleave = verificatie.controleer_interleaving(doel, duur, timeout)
        if not interleave.passed:
            return nee("afgekeurd" if interleave.status == verificatie.AFGEKEURD
                       else "onbeslist", interleave.toelichting)
        if (reden := _pariteit(bron, doel)) is not None:
            return nee("afgekeurd", f"Remux niet verliesloos: {reden}")
        if pakketvingerafdruk(bron, timeout) != pakketvingerafdruk(doel, timeout):
            return nee("afgekeurd", "Remux niet verliesloos: pakketten wijken af van de bron")
        spoel = verificatie.controleer_spoelbaarheid(doel, duur or None, 0, timeout)
        beperkt = ""
        if spoel.status == verificatie.ONBESLIST:
            return nee("onbeslist", spoel.toelichting)
        if not spoel.passed:
            # Een oude encode zonder (genoeg) keyframes wordt door remuxen niet spoelbaarder,
            # maar ook niet slechter: alleen dan toch vervangen, met een eerlijke melding.
            bronspoel = verificatie.controleer_spoelbaarheid(bron, duur or None, 0, timeout)
            if bronspoel.passed or bronspoel.status == verificatie.ONBESLIST \
                    or spoel.keyframes < bronspoel.keyframes:
                return nee("afgekeurd", spoel.toelichting)
            beperkt = ("Spoelen blijft beperkt: de bron zelf heeft te weinig keyframes "
                       f"({bronspoel.keyframes}); alleen een nieuwe encode lost dat op. ")
        if _stat(bron) != snapshot:
            return nee("onbeslist", "Bronbestand veranderde tijdens de remux")
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return nee("onbeslist", f"Remux of controle mislukt: {str(exc)[:300]}")
    return {"uitkomst": "goedgekeurd", "staged_path": str(doel),
            "staged_size": doel.stat().st_size, "source_snapshot": snapshot,
            "max_offset_s": round(interleave.max_voorsprong, 3),
            "spoelbaarheid_beperkt": bool(beperkt),
            "toelichting": f"{beperkt}{interleave.toelichting}; {spoel.toelichting}"}


def opruimen(settings: Settings, raw: str) -> bool:
    """Verwijder uitsluitend een eigen ``interleave-*``-stagingmap direct onder de root."""
    map_ = Path(raw).parent
    root = settings.effective_staging_root.resolve()
    if not map_.name.startswith(STAGING_PREFIX) or not map_.exists():
        return False
    if map_.is_symlink() or map_.resolve().parent != root:
        raise BridgeError(403, "stagingmap ligt buiten de beheerde stagingroot")
    shutil.rmtree(map_)
    return True

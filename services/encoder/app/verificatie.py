"""Vergelijk een encoderesultaat uitsluitend met vóór de encode opgeslagen metadata."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.media import commandos
from app.media.beslissen import Besluit
from app.media.dv_controle import controleer_dv, kleur_gelijk, mediainfo_kleur
from app.media.hdr10plus_controle import controleer_hdr10plus
from app.media.probe import probe


@dataclass(frozen=True, slots=True)
class VerificationResult:
    passed: bool
    reason: str
    result_probe: dict[str, Any] | None
    mastering_equal: bool
    # MediaGuard: teruggelezen DV-metadata (leeg als het besluit geen DV droeg).
    dv: dict[str, Any] | None = None
    # MediaGuard: per-frame HDR10+-vergelijking (alleen bij hdr10plus_route "behouden").
    hdr10plus: dict[str, Any] | None = None


def _duration_ok(source: Any, result: Any) -> bool:
    """Speelduur mag hooguit 1 s of 1 % afwijken (containerafronding).

    Bekende bronduur maar onbekende resultaatduur is níet goed (verbeterpunt 29): een
    afgebroken of kapot resultaat zonder duur ging anders ongezien door."""

    try:
        voor = float(source or 0)
    except (TypeError, ValueError):
        return True
    try:
        na = float(result or 0)
    except (TypeError, ValueError):
        na = 0.0
    if voor <= 0:
        return True  # niets om mee te vergelijken
    if na <= 0:
        return False
    return abs(voor - na) <= max(1.0, voor * 0.01)


def _known_duration(value: Any) -> bool:
    try:
        return float(value or 0) > 0
    except (TypeError, ValueError):
        return False


def _content_light_equal(source: object, result: object) -> bool:
    """Behandel uitsluitend ontbrekend en 0,0 als dezelfde lege CLL-waarde."""

    source_value = str(source or "")
    result_value = str(result or "")
    if source_value == result_value:
        return True
    # MaxCLL=0 en MaxFALL=0 bevatten geen gemeten lichtinformatie. libsvtav1
    # accepteert die waarden, maar laat de lege record in AV1 weg. Niet-nul
    # waarden blijven hieronder bewust exact vergeleken.
    empty_values = {"", "0,0"}
    return source_value in empty_values and result_value in empty_values


KORTE_CLIP_S = 15.0
EERSTE_KEYFRAME_S = 10.0


@dataclass(frozen=True, slots=True)
class Spoelcontrole:
    passed: bool
    reason: str
    keyframes: int
    max_interval: float
    cues_vooraan: bool

    @property
    def toelichting(self) -> str:
        oordeel = "goedgekeurd" if self.passed else "afgekeurd"
        cues = "Cues voorin" if self.cues_vooraan else "Cues niet voorin"
        return (f"Spoelcontrole {oordeel}: {self.keyframes} keyframes, maximaal interval "
                f"{self.max_interval:.1f} s, {cues}; {self.reason}")


def _cues_vooraan(path: Path) -> bool:
    """Matroska Cues-ID binnen de gereserveerde eerste MiB (na EBML/segmentheaders)."""
    with path.open("rb") as stream:
        return b"\x1c\x53\xbb\x6b" in stream.read(1024 * 1024)


def _video_pakketten(path: Path, interval: list[str], timeout: float) -> list[tuple[float, bool]]:
    """(pts, keyframe) van de videopakketten; leest alleen pakketkoppen, decodeert niets."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-threads", "1", "-select_streams", "v:0", *interval,
         "-show_entries", "packet=pts_time,flags", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, timeout=timeout, check=False)
    if result.returncode:
        raise ValueError((result.stderr.strip() or f"exitcode {result.returncode}")[:200])
    pakketten = []
    for regel in result.stdout.splitlines():
        pts, _, flags = regel.partition(",")
        if pts and pts != "N/A":
            pakketten.append((float(pts), "K" in flags))
    return pakketten


def controleer_spoelbaarheid(path: Path, duration: float, gop: int = 0,
                             timeout: float = 600) -> Spoelcontrole:
    """Spoelbaarheid van een geëncodeerd resultaat (MG-141). None = goed, anders de reden.

    Eist minstens twee keyframes, de eerste binnen 10 s, geen gat tussen keyframes (en tot het
    einde) groter dan max(15 s, 2,5 × de GOP-lengte) en een werkende spoelproef naar het
    midden.
    Gat, GOP en midden rekenen vanaf het laatste videopakket, niet vanaf de containerduur
    (audio of ondertitels mogen langer lopen dan het beeld). Clips van hooguit 15 s worden
    niet gecontroleerd."""
    if duration <= KORTE_CLIP_S:
        # De bestaande uitzondering leest bewust geen bestand; meld daarom de indexstatus als
        # niet vastgesteld zonder de lookahead-poort met een kunstmatig testpad te breken.
        return Spoelcontrole(True, "korte clip; Cues-positie niet vastgesteld", 0, 0.0, False)
    timeout = max(timeout, duration)  # trage opslag mag een lange film niet afkeuren
    try:
        pakketten = _video_pakketten(path, [], timeout)
        keys = sorted(t for t, key in pakketten if key)
        cues = _cues_vooraan(path)
        if len(keys) < 2:
            return Spoelcontrole(False, f"{len(keys)} keyframe(s) in het videospoor",
                                  len(keys), 0.0, cues)
        start = min(t for t, _ in pakketten)
        if keys[0] - start > EERSTE_KEYFRAME_S:
            return Spoelcontrole(False, f"eerste keyframe pas na {keys[0] - start:.1f} s",
                                  len(keys), 0.0, cues)
        # GOP in seconden met de gemeten beeldsnelheid: r_frame_rate kan bij VFR misleiden.
        beeld = (max(t for t, _ in pakketten) - start) / max(1, len(pakketten) - 1)
        video_einde = max(t for t, _ in pakketten) + beeld
        video_duur = max(0.0, video_einde - start)
        gop_s = (gop or commandos.GOP_TERUGVAL) * video_duur / len(pakketten)
        drempel = max(KORTE_CLIP_S, 2.5 * gop_s)
        grenzen = zip(keys, [*keys[1:], video_einde], strict=True)
        gat, waar = max((b - a, a) for a, b in grenzen)
        if gat > drempel:
            return Spoelcontrole(False, f"{gat:.1f} s zonder keyframe vanaf "
                                  f"{waar - start:.1f} s (grens {drempel:.1f} s)",
                                  len(keys), gat, cues)
        midden = start + video_duur / 2
        # Spoelproef: de demuxer moet op een keyframe vlak vóór het midden landen.
        eerste = _video_pakketten(path, ["-read_intervals", f"{midden:.3f}%+#1"], timeout)
        if not eerste or not eerste[0][1] or not midden - drempel <= eerste[0][0] <= midden + 1:
            return Spoelcontrole(False, f"spoelen naar {midden - start:.0f} s landt niet op "
                                  "een keyframe", len(keys), gat, cues)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return Spoelcontrole(False, f"keyframes niet leesbaar ({exc})", 0, 0.0, False)
    if not cues:
        return Spoelcontrole(False, "Matroska-zoekindex staat niet voorin", len(keys), gat, cues)
    return Spoelcontrole(True, "keyframe-afstanden en middenzoekproef zijn goed",
                          len(keys), gat, cues)


def controleer_keyframes(path: Path, duration: float, gop: int = 0,
                         timeout: float = 600) -> str | None:
    """Compatibele buitenkant: None bij goedkeuring, anders de concrete afkeurreden."""
    uitslag = controleer_spoelbaarheid(path, duration, gop, timeout)
    return None if uitslag.passed else uitslag.reason


def verify_result(
    source_probe: dict[str, Any],
    result_path: Path,
    source_size: int,
    decision: Besluit,
) -> VerificationResult:
    result = probe(str(result_path))
    if result is None:
        return VerificationResult(False, "resultaat is niet leesbaar", None, False)
    if bool(source_probe.get("hdr10plus")) and not decision.hdr10plus_route:
        return VerificationResult(False, "HDR10+ had nooit uitgevoerd mogen worden", result, False)
    mastering_equal = source_probe.get("mastering_display") == result.get(
        "mastering_display"
    ) and _content_light_equal(
        source_probe.get("content_light"), result.get("content_light")
    )
    if bool(source_probe.get("is_hdr10")) and (
        not bool(result.get("is_hdr10")) or not mastering_equal
    ):
        return VerificationResult(
            False, "HDR10 mastering display of content light is gewijzigd", result, False
        )
    if getattr(decision, "dv_naar_hdr10", False):
        # Rapport 7 §4.3: bewust DV 8.1 → HDR10. Dan mag er géén DV-restant in zitten
        # (een half DV-bestand toont op een DV-tv verkeerde kleuren).
        if int(result.get("dv_profile") or 0) or result.get("dv_rpu_frames") is True:
            return VerificationResult(False, "DV 8.1 → HDR10: er zit nog Dolby Vision in het "
                                      "resultaat", result, mastering_equal)
    elif int(source_probe.get("dv_profile") or 0) and not int(result.get("dv_profile") or 0):
        return VerificationResult(False, "Dolby Vision-RPU is verdwenen", result, mastering_equal)
    elif (int(source_probe.get("dv_profile") or 0) and source_probe.get("dv_rpu_frames") is True
            and result.get("dv_rpu_frames") is False):
        # Het configuratierecord staat er wel, maar de beelden dragen geen RPU meer: een
        # speler toont dan geen Dolby Vision. Alleen als ffprobe het bij de bron wél zag.
        return VerificationResult(
            False, "Dolby Vision-configuratie aanwezig, maar de beelden missen hun RPU",
            result, mastering_equal)
    if int(result.get("size") or result_path.stat().st_size) > source_size:
        return VerificationResult(False, "resultaat is groter dan de bron", result, mastering_equal)
    # Alleen een bron mét audio moet een resultaat met audio opleveren.
    if source_probe.get("audio") and not result.get("audio"):
        return VerificationResult(False, "resultaat bevat geen audiospoor", result, mastering_equal)
    if decision.audio_houden and len(result["audio"]) != len(decision.audio_houden):
        return VerificationResult(
            False, "aantal bewaarde audiosporen wijkt af", result, mastering_equal
        )
    if decision.attachments_houden and int(result.get("attachments") or 0) < int(
        source_probe.get("attachments") or 0
    ):
        return VerificationResult(
            False, "ondertitellettertypen zijn verdwenen", result, mastering_equal
        )
    # ── MediaGuard-uitbreidingen (alleen strenger, nooit soepeler) ──────────
    if decision.subs_houden and "subs" in result and len(result["subs"]) != len(
        decision.subs_houden
    ):
        return VerificationResult(
            False, "aantal bewaarde ondertitelsporen wijkt af", result, mastering_equal
        )
    if not _duration_ok(source_probe.get("duration"), result.get("duration")):
        reason = ("speelduur wijkt af van de bron" if _known_duration(result.get("duration"))
                  else "speelduur van het resultaat is onbekend")
        return VerificationResult(False, reason, result, mastering_equal)
    if bool(source_probe.get("is_hdr10")) or int(source_probe.get("dv_profile") or 0):
        kleur_ok, kleur_reden = kleur_gelijk(source_probe.get("kleur"), result.get("kleur"))
        if not kleur_ok:
            return VerificationResult(False, kleur_reden, result, mastering_equal)
        container = mediainfo_kleur(result_path) if result_path.exists() else None
        if container is not None and container["conflicts"]:
            return VerificationResult(
                False,
                "container- en bitstreamkleur verschillen: " + "; ".join(container["conflicts"]),
                result,
                mastering_equal,
            )
    dv_details: dict[str, Any] | None = None
    if decision.dolby_vision:
        dv_ok, dv_reden, dv_details = controleer_dv(source_probe, result_path)
        if not dv_ok:
            return VerificationResult(False, dv_reden, result, mastering_equal, dv_details)
    hdr10plus_details: dict[str, Any] | None = None
    if bool(source_probe.get("hdr10plus")) and decision.hdr10plus_route == "behouden":
        ok, reden, hdr10plus_details = controleer_hdr10plus(
            str(source_probe.get("pad") or ""),
            result_path,
            float(source_probe.get("duration") or 0),
        )
        if not ok:
            return VerificationResult(
                False, reden, result, mastering_equal, dv_details, hdr10plus_details
            )
    spoeltekst = ""
    if decision.actie != "opschonen" and result_path.exists():
        gop = max(commandos.auto_gop(source_probe), commandos.gpu_gop(source_probe))
        spoel = controleer_spoelbaarheid(
            result_path, float(source_probe.get("duration") or 0), gop)
        spoeltekst = spoel.toelichting
        if not spoel.passed:
            return VerificationResult(False, spoeltekst, result, mastering_equal,
                                      dv_details, hdr10plus_details)
    return VerificationResult(
        True,
        "metadata en verplichte sporen zijn behouden" + (f"; {spoeltekst}" if spoeltekst else ""),
        result,
        mastering_equal,
        dv_details,
        hdr10plus_details,
    )

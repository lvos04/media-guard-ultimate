"""Vergelijk een encoderesultaat uitsluitend met vóór de encode opgeslagen metadata."""

from __future__ import annotations

import io
import math
import subprocess
import tempfile
import threading
from collections.abc import Iterator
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


OVERGESLAGEN = "Spoelcontrole overgeslagen (korte clip < 15 s)"
#: Uitkomsten van de spoelcontrole: inhoudelijk goed, inhoudelijk fout, of niet te bepalen
#: (lees-/time-outfout, ffprobe ontbreekt of faalt). Alleen "afgekeurd" mag werk weggooien.
GOEDGEKEURD, AFGEKEURD, ONBESLIST = "ok", "afgekeurd", "onbeslist"
_CUES_TEKST = {"voorin": "Cues voorin", "achteraan": "Cues achteraan (SeekHead aanwezig)",
               "ontbreekt": "geen Cues", "onbekend": "Cues-positie onbekend"}


@dataclass(frozen=True, slots=True)
class Spoelcontrole:
    status: str
    reason: str
    keyframes: int = 0
    max_interval: float = 0.0
    cues: str = "onbekend"

    @property
    def passed(self) -> bool:
        return self.status == GOEDGEKEURD

    @property
    def toelichting(self) -> str:
        if self.reason == OVERGESLAGEN:
            return OVERGESLAGEN
        if self.status == ONBESLIST:
            return f"Spoelcontrole niet vastgesteld: {self.reason}"
        oordeel = "goedgekeurd" if self.passed else "afgekeurd"
        return (f"Spoelcontrole {oordeel}: {self.keyframes} keyframes, maximaal interval "
                f"{self.max_interval:.1f} s, {_CUES_TEKST.get(self.cues, self.cues)}; "
                f"{self.reason}")


_EBML, _SEGMENT, _SEEKHEAD, _SEEK = 0x1A45DFA3, 0x18538067, 0x114D9B74, 0x4DBB
_SEEKID, _SEEKPOS, _CUES, _CLUSTER = 0x53AB, 0x53AC, 0x1C53BB6B, 0x1F43B675


def _vint(stream: Any, als_id: bool) -> tuple[int, int] | None:
    """EBML-VINT: (waarde, lengte); bij een ID blijft de lengtemarkering staan. -1 = onbekend."""
    eerste = stream.read(1)
    if not eerste or not eerste[0]:
        return None
    lengte = 9 - eerste[0].bit_length()
    rest = stream.read(lengte - 1)
    if len(rest) != lengte - 1:
        return None
    waarde = int.from_bytes(eerste + rest, "big")
    if als_id:
        return waarde, lengte
    waarde &= (1 << (7 * lengte)) - 1
    return (-1 if waarde == (1 << (7 * lengte)) - 1 else waarde), lengte


def _uint(data: bytes) -> int:
    return int.from_bytes(data, "big")


def _cues_positie(path: Path) -> str:
    """Positie van het echte Matroska-``Cues``-element t.o.v. het eerste ``Cluster``.

    Loopt de top-level-kinderen van ``Segment`` af (geen bytezoektocht: de Cues-ID staat ook
    als verwijzing in de SeekHead). "voorin": Cues vóór het eerste Cluster; "achteraan": na
    het eerste Cluster, gevonden via de SeekHead (zoals ``mkvmerge`` bij ``herstel_hdr``);
    "ontbreekt": geen Cues; "onbekend": geen (leesbare) Matroska. OSError gaat door."""
    with path.open("rb") as stream:
        kop = _vint(stream, True)
        grootte = _vint(stream, False) if kop else None
        if not kop or kop[0] != _EBML or not grootte or grootte[0] < 0:
            return "onbekend"
        stream.seek(grootte[0], 1)
        kop, grootte = _vint(stream, True), _vint(stream, False)
        if not kop or kop[0] != _SEGMENT or not grootte:
            return "onbekend"
        segment = stream.tell()
        verwijzing: int | None = None
        for _ in range(10_000):
            kop = _vint(stream, True)
            grootte = _vint(stream, False) if kop else None
            if not kop or not grootte:
                break
            if kop[0] == _CUES:
                return "voorin"
            if kop[0] == _CLUSTER or grootte[0] < 0:
                break
            if kop[0] == _SEEKHEAD and verwijzing is None and grootte[0] <= 1 << 20:
                verwijzing = _seekhead_cues(stream.read(grootte[0]))
            else:
                stream.seek(grootte[0], 1)
        if verwijzing is None:
            return "ontbreekt"
        stream.seek(segment + verwijzing)
        kop = _vint(stream, True)
        return "achteraan" if kop and kop[0] == _CUES else "ontbreekt"


def _seekhead_cues(data: bytes) -> int | None:
    """SeekPosition (relatief aan de Segment-data) van de Cues uit een SeekHead."""
    stream, cues = io.BytesIO(data), None
    while (kop := _vint(stream, True)) and (grootte := _vint(stream, False)):
        inhoud = stream.read(max(0, grootte[0]))
        if kop[0] != _SEEK:
            continue
        sub, seek_id, positie = io.BytesIO(inhoud), None, None
        while (k := _vint(sub, True)) and (g := _vint(sub, False)):
            waarde = sub.read(max(0, g[0]))
            if k[0] == _SEEKID:
                seek_id = _uint(waarde)
            elif k[0] == _SEEKPOS:
                positie = _uint(waarde)
        if seek_id == _CUES and positie is not None:
            cues = positie
    return cues


def _duur(path: Path, timeout: float) -> float:
    """Containerduur via ffprobe (de snapshot van oude jobs mist hem soms)."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
         str(path)], capture_output=True, text=True, timeout=timeout, check=False)
    if result.returncode:
        raise ValueError((result.stderr.strip() or f"exitcode {result.returncode}")[:200])
    return float(result.stdout.strip() or 0)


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


def controleer_spoelbaarheid(path: Path, duration: float | None, gop: int = 0,
                             timeout: float = 600) -> Spoelcontrole:
    """Spoelbaarheid van een geëncodeerd resultaat (MG-141).

    Eist minstens twee keyframes, de eerste binnen 10 s, geen gat tussen keyframes (en tot het
    einde) groter dan max(15 s, 2,5 × de GOP-lengte) en een werkende spoelproef naar het
    midden.
    Gat, GOP en midden rekenen vanaf het laatste videopakket, niet vanaf de containerduur
    (audio of ondertitels mogen langer lopen dan het beeld). Clips van hooguit 15 s worden
    niet gecontroleerd (ook bij duur ≤ 0); ``None`` (onbekend, hercontrole) leest de duur
    eerst uit het bestand.
    De Cues-positie wordt gemeld maar keurt niet af: ``herstel_hdr`` (mkvmerge) zet de Cues
    achteraan met een SeekHead voorin, en dat spoelt goed. Lees-, time-out- en
    ffprobe-fouten geven ``onbeslist``, nooit ``afgekeurd``."""
    try:
        if duration is None:
            duration = _duur(path, timeout)
        if duration <= KORTE_CLIP_S:
            return Spoelcontrole(GOEDGEKEURD, OVERGESLAGEN)
        timeout = max(timeout, duration)  # trage opslag mag een lange film niet afkeuren
        pakketten = _video_pakketten(path, [], timeout)
        keys = sorted(t for t, key in pakketten if key)
        cues = _cues_positie(path)
        if len(keys) < 2:
            return Spoelcontrole(AFGEKEURD, f"{len(keys)} keyframe(s) in het videospoor",
                                 len(keys), 0.0, cues)
        start = min(t for t, _ in pakketten)
        if keys[0] - start > EERSTE_KEYFRAME_S:
            return Spoelcontrole(AFGEKEURD, f"eerste keyframe pas na {keys[0] - start:.1f} s",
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
            return Spoelcontrole(AFGEKEURD, f"{gat:.1f} s zonder keyframe vanaf "
                                 f"{waar - start:.1f} s (grens {drempel:.1f} s)",
                                 len(keys), gat, cues)
        midden = start + video_duur / 2
        # Spoelproef: de demuxer moet op een keyframe vlak vóór het midden landen.
        eerste = _video_pakketten(path, ["-read_intervals", f"{midden:.3f}%+#1"], timeout)
        if not eerste or not eerste[0][1] or not midden - drempel <= eerste[0][0] <= midden + 1:
            return Spoelcontrole(AFGEKEURD, f"spoelen naar {midden - start:.0f} s landt niet "
                                 "op een keyframe", len(keys), gat, cues)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return Spoelcontrole(ONBESLIST, f"keyframes niet leesbaar ({exc})")
    return Spoelcontrole(GOEDGEKEURD, "keyframe-afstanden en middenzoekproef zijn goed",
                         len(keys), gat, cues)


INTERLEAVE_GRENS_S = 5.0
INTERLEAVE_OVERGESLAGEN = "Interleavecontrole overgeslagen (geen beeld én geluid)"


@dataclass(frozen=True, slots=True)
class Interleavecontrole:
    status: str
    reason: str
    max_voorsprong: float = 0.0

    @property
    def passed(self) -> bool:
        return self.status == GOEDGEKEURD

    @property
    def toelichting(self) -> str:
        if self.reason == INTERLEAVE_OVERGESLAGEN:
            return INTERLEAVE_OVERGESLAGEN
        if self.status == ONBESLIST:
            return f"Interleavecontrole niet vastgesteld: {self.reason}"
        oordeel = "goedgekeurd" if self.passed else "afgekeurd"
        return (f"Interleavecontrole {oordeel}: beeld en geluid hooguit "
                f"{self.max_voorsprong:.1f} s uit de pas op schijf; {self.reason}")


def _pakketten_op_schijf(path: Path, timeout: float
                        ) -> Iterator[tuple[int | None, bool, float | None]]:
    """(bytepositie, is_beeld, dts) van elk beeld- en geluidspakket, in leesvolgorde.

    I-N2: een stroom, regel voor regel; niets wordt gebufferd (TrueHD: 1200 pakketten/s).
    Na ``timeout`` s wordt ffprobe gestopt (``TimeoutExpired``); een stoppende lezer of een
    fout stopt het proces ook. Positie of tijd ``N/A`` wordt ``None``."""
    cmd = ["ffprobe", "-v", "error", "-threads", "1", "-show_entries",
           "packet=codec_type,pts_time,dts_time,pos", "-of", "compact=p=0:nk=0", str(path)]
    verlopen = threading.Event()
    # stderr naar een bestand: een volle pijp zou ffprobe (en dus deze lus) laten hangen
    with tempfile.TemporaryFile() as fouten, subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=fouten, text=True, bufsize=1 << 16) as proc:
        def stop() -> None:
            verlopen.set()
            proc.kill()

        wekker = threading.Timer(timeout, stop)
        wekker.start()
        try:
            assert proc.stdout is not None
            for regel in proc.stdout:
                velden = dict(veld.partition("=")[::2] for veld in regel.rstrip("\n").split("|"))
                soort = velden.get("codec_type")
                if soort not in ("video", "audio"):
                    continue
                pos = velden.get("pos", "N/A")
                tijd = velden.get("dts_time", "N/A")
                tijd = velden.get("pts_time", "N/A") if tijd == "N/A" else tijd
                yield (None if pos == "N/A" else int(pos), soort == "video",
                       None if tijd == "N/A" else float(tijd))
            proc.wait()
        finally:
            wekker.cancel()
            if proc.poll() is None:  # lezer gestopt of fout: ffprobe niet laten doorlopen
                proc.kill()
                proc.wait()
        if verlopen.is_set():
            raise subprocess.TimeoutExpired(cmd, timeout)
        if proc.returncode:
            fouten.seek(0)
            tekst = fouten.read(400).decode(errors="replace").strip()
            raise ValueError((tekst or f"exitcode {proc.returncode}")[:200])


#: MG-146 snelle kopscan voor de bibliotheekscan: eerst minstens 32 MiB lezen en stoppen zodra
#: beeld en geluid dan hooguit de grens uit elkaar lopen; zo niet, lees door tot het gat is
#: ingelopen, hooguit 256 MiB (dan afgekeurd met het open gat als ondergrens).
KOP_BYTES = 32 << 20
KOP_MAX_BYTES = 256 << 20


def controleer_interleaving(path: Path, duration: float | None = None,
                            timeout: float = 600, kop: bool = False) -> Interleavecontrole:
    """Liggen beeld en geluid op schijf afgewisseld (MG-143)? Een speler of transcoder die
    het bestand van voor naar achter leest, moet bij elk tijdstip beeld én geluid vinden.

    Over alle paren (geluid, beeld) in bestandsvolgorde: hoe ver loopt geluid vóór op beeld
    dat er ná staat, en hoe ver achter op beeld dat er vóór staat? Meer dan 5 s keurt af
    (1.4.2: het geluid van de hele aflevering stond na het eerste beeldblok). Een lang
    stilstaand beeld (VFR) of geluid dat langer loopt dan het beeld keurt zo niet af. Zonder
    beeld of zonder geluid in de hele stroom is er niets te controleren. Lees-, time-out- en
    ffprobe-fouten geven ``onbeslist``, nooit ``afgekeurd``.

    I-N2: in één doorgang met vast geheugen. Het maximum over de paren is exact gelijk aan,
    per beeldpakket, (hoogste geluidstijd tot dan) − beeldtijd, en per geluidspakket,
    (hoogste beeldtijd tot dan) − geluidstijd.

    ``kop`` (MG-146): alleen het begin van het bestand lezen, zie ``KOP_BYTES``. Een bestand
    dat vooraan afgewisseld is, is dat achteraan ook (het mux-schema is overal gelijk). Een
    kapotte mux (1.4.2) houdt het gat open; dat is ook zonder tweede beeldpakket zichtbaar.
    Bij een afwijking die binnen de leesgrens niet is ingelopen is het getal een ondergrens,
    en de toelichting zegt dat."""
    aantal = {True: 0, False: 0}
    hoogste = {True: -math.inf, False: -math.inf}  # hoogste beeld-/geluidstijd tot nu toe
    slechtste, reden, vorige_pos = 0.0, "", -1
    afgekapt = False
    stroom = None
    try:
        stroom = _pakketten_op_schijf(path, max(timeout, duration or 0))
        for pos, beeld, t in stroom:
            if pos is not None:
                if pos < vorige_pos:
                    raise ValueError("pakketten niet in bestandsvolgorde")
                vorige_pos = pos
            # vroeg stoppen alleen als ook het lopende gat dicht is (B1: een beeldpakket
            # vooraan gevolgd door alleen geluid laat `slechtste` op 0 staan)
            if kop and vorige_pos >= KOP_BYTES and aantal[True] and aantal[False] and (
                    abs(hoogste[True] - hoogste[False]) <= INTERLEAVE_GRENS_S):
                break
            if kop and vorige_pos >= KOP_MAX_BYTES:
                afgekapt = True
                break
            aantal[beeld] += 1
            if t is None:
                continue
            achter = hoogste[not beeld] - t
            if achter > slechtste:
                slechtste = achter
                reden = (f"geluid van {hoogste[False]:.1f} s staat vóór beeld van {t:.1f} s"
                         if beeld else
                         f"geluid van {t:.1f} s staat pas na beeld van {hoogste[True]:.1f} s")
            hoogste[beeld] = max(hoogste[beeld], t)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return Interleavecontrole(ONBESLIST, f"pakketvolgorde niet leesbaar ({exc})")
    finally:
        if stroom is not None and hasattr(stroom, "close"):
            stroom.close()  # stopt ffprobe meteen bij een vroege stop
    if kop:
        reden = (reden + "; ondergrens: gemeten aan het begin van het bestand") if (
            afgekapt and reden) else reden
    if kop and afgekapt and aantal[False] and not aantal[True] and hoogste[False] > (
            INTERLEAVE_GRENS_S):
        # 256 MiB aan alleen geluid: het beeld begint minstens zo ver achter
        return Interleavecontrole(
            AFGEKEURD, f"geluid tot {hoogste[False]:.1f} s staat vóór het eerste beeld "
            f"(grens {INTERLEAVE_GRENS_S:.0f} s); ondergrens: gemeten aan het begin van het "
            "bestand", hoogste[False])
    if not aantal[True] or not aantal[False]:
        return Interleavecontrole(GOEDGEKEURD, INTERLEAVE_OVERGESLAGEN)
    gat = abs(hoogste[True] - hoogste[False])
    if kop and afgekapt and INTERLEAVE_GRENS_S < gat < math.inf:
        # leesgrens bereikt en het ene spoor loopt nog steeds ver op het andere voor
        voor = "geluid" if hoogste[False] > hoogste[True] else "beeld"
        return Interleavecontrole(
            AFGEKEURD, f"{voor} loopt {gat:.1f} s voor op het andere spoor na 256 MiB "
            f"(grens {INTERLEAVE_GRENS_S:.0f} s); ondergrens: gemeten aan het begin van het "
            "bestand", max(slechtste, gat))
    if math.inf in (-hoogste[True], -hoogste[False]):
        # K2: wel beeld én geluid, maar zonder tijden: niet stil goedkeuren
        return Interleavecontrole(ONBESLIST, "pakketten zonder tijd; volgorde niet te toetsen")
    if slechtste > INTERLEAVE_GRENS_S:
        return Interleavecontrole(AFGEKEURD, f"{reden} (grens {INTERLEAVE_GRENS_S:.0f} s)",
                                  slechtste)
    return Interleavecontrole(GOEDGEKEURD, "beeld en geluid zijn afgewisseld", slechtste)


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
        # MG-143: elk eindbestand, ook na herstel_hdr (mkvmerge); niet vastgesteld weigert ook.
        interleave = controleer_interleaving(result_path, float(source_probe.get("duration") or 0))
        spoeltekst += f"; {interleave.toelichting}"
        if not interleave.passed:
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

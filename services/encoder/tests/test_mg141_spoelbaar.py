"""MG-141: AV1 altijd met begrensde keyframe-afstand, Matroska-index vooraan en een verplichte
spoelbaarheidscontrole (eindcontrole en lookahead-poort). Lokaal met libsvtav1; de Arc A310
zelf is NIET GEVALIDEERD."""

from __future__ import annotations

import asyncio
import json
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from app import afstelling, hervatpunten, uitvoerder, verificatie
from app.media import commandos, gpuvarianten
from app.media.beslissen import Besluit


@pytest.fixture
def knobs() -> Iterator[dict[str, Any]]:
    yield afstelling._CACHE
    for key in ("gpu_gop", "gpu_lookahead_aenc", "gpu_ratemodus"):
        afstelling._CACHE.pop(key, None)


def _value(cmd: list[str], flag: str) -> str:
    return cmd[cmd.index(flag) + 1]


INFO = {"height": 1080, "width": 1920, "fps": "24000/1001", "is_hdr10": False, "audio": [],
        "subs": [], "video_indices": [0], "attached_pics": [], "duration": 3600.0}
INST = {"crf_1080": 30, "preset_1080": 6, "film_grain": 0, "doel_bitrate_1080_kbps": 4000}


@pytest.mark.parametrize("fps,gop", [
    ("24000/1001", 120), ("24/1", 120), ("25/1", 125), ("30000/1001", 150), ("30/1", 150),
    ("50/1", 250), ("60000/1001", 300), ("60/1", 300), ("120/1", 300), ("5/1", 48),
    ("0/0", 120), ("0/1", 120), ("", 120), (None, 120), ("onzin", 120), ("-24/1", 120),
])
def test_automatische_gop_is_vijf_seconden_begrensd(fps: Any, gop: int) -> None:
    assert commandos.auto_gop({"fps": fps}) == gop


def _gpu(variant_id: str, **kwargs: Any) -> list[str]:
    variant = next(v for v in gpuvarianten.VARIANTEN if v["id"] == variant_id)
    return commandos.encode_gpu(INFO, Besluit(actie="hercoderen", encoder="av1_qsv"), INST,
                                "in.mkv", "uit.mkv", variant=variant, **kwargs)


@pytest.mark.parametrize("lookahead", [False, True])
def test_av1_qsv_altijd_g_en_forced_idr(knobs: dict[str, Any], lookahead: bool) -> None:
    knobs.update({"gpu_gop": 0, "gpu_lookahead_aenc": True, "gpu_ratemodus": "vbr"})
    cmd = _gpu("qsv_va_lp_p010", lookahead=lookahead)
    assert (_value(cmd, "-g"), _value(cmd, "-forced_idr")) == ("120", "1")
    assert "-force_key_frames" in cmd
    assert ("-look_ahead_depth" in cmd) is lookahead
    knobs["gpu_gop"] = 240
    cmd = _gpu("qsv_va_lp_p010", lookahead=lookahead)
    assert (_value(cmd, "-g"), _value(cmd, "-forced_idr")) == ("240", "1")
    assert cmd.count("-g") == 1
    # 240 beelden bij 24000/1001 fps = 10,01 s
    assert _value(cmd, "-force_key_frames") == "expr:gte(t,n_forced*10.01)"
    assert cmd[-5:] == [*commandos.CUES_VOORIN, "uit.mkv"]


def test_av1_qsv_force_key_frames_auto_en_zonder_fps(knobs: dict[str, Any]) -> None:
    knobs.update({"gpu_gop": 0, "gpu_lookahead_aenc": False, "gpu_ratemodus": "vbr"})
    assert _value(_gpu("qsv_va_lp_p010"), "-force_key_frames") == "expr:gte(t,n_forced*5)"
    knobs["gpu_gop"] = 240
    variant = next(v for v in gpuvarianten.VARIANTEN if v["id"] == "qsv_va_lp_p010")
    cmd = commandos.encode_gpu({**INFO, "fps": ""}, Besluit(actie="hercoderen", encoder="av1_qsv"),
                               INST, "in.mkv", "uit.mkv", variant=variant)
    assert _value(cmd, "-force_key_frames") == "expr:gte(t,n_forced*10)"


def test_av1_vaapi_krijgt_g_zonder_qsv_idr_vlag(knobs: dict[str, Any]) -> None:
    knobs["gpu_gop"] = 0
    vaapi = next(v for v in gpuvarianten.VARIANTEN if gpuvarianten.is_vaapi(v))["id"]
    cmd = _gpu(vaapi)
    assert _value(cmd, "-g") == "120" and "-forced_idr" not in cmd
    assert "-force_key_frames" not in cmd
    assert cmd[-5:] == [*commandos.CUES_VOORIN, "uit.mkv"]


def test_cpu_routes_altijd_g_en_index_vooraan(knobs: dict[str, Any]) -> None:
    knobs["gpu_gop"] = 600  # de GPU-knop geldt niet voor de CPU
    besluit = Besluit(actie="hercoderen", encoder="libsvtav1")
    svt = commandos.encode_cpu({**INFO, "fps": "25/1"}, besluit, INST, "in.mkv", "uit.mkv")
    aom = commandos.encode_cpu_aom(INFO, besluit, INST, "in.mkv", "uit.mkv", ffmpeg="ffmpeg")
    assert _value(svt, "-c:v") == "libsvtav1" and _value(svt, "-g") == "125"
    assert _value(aom, "-c:v") == "libaom-av1" and _value(aom, "-g") == "120"
    for cmd in (svt, aom):
        assert cmd[-5:] == [*commandos.CUES_VOORIN, "uit.mkv"]
    opschonen = commandos.opschonen({**INFO, "container": "mov"}, besluit, "in.mp4", "uit.mkv")
    assert "-g" not in opschonen and "-reserve_index_space" not in opschonen


def _state(tmp_path: Path) -> hervatpunten.Hervatpunt:
    return hervatpunten.Hervatpunt(tmp_path, "x", 10.0,
                                   [hervatpunten.Fragment(24, 0.0, 1.0, "0" * 64)])


def test_segmentmuxer_krijgt_geen_indexopties_eindbestand_wel(tmp_path: Path) -> None:
    besluit = Besluit(actie="hercoderen", encoder="libsvtav1")
    args = commandos.encode_cpu(INFO, besluit, INST, "in.mkv", str(tmp_path / "uit.mkv.deel"))
    args = [*args[:-1], "-f", "matroska", args[-1]]
    video = hervatpunten._video(args, _state(tmp_path), 0)
    assert "-reserve_index_space" not in video and "-cues_to_front" not in video
    assert _value(video, "-g") == "120" and _value(video, "-f") == "segment"
    mux = hervatpunten._mux(args, _state(tmp_path), set())
    assert mux[-7:] == [*commandos.CUES_VOORIN, "-f", "matroska", args[-1]]
    assert _value(mux, "-f") == "concat"


# ── Spoelbaarheidscontrole ────────────────────────────────────────────────────

def _pakketten(monkeypatch: pytest.MonkeyPatch, keys: list[float], duur: float = 60.0,
               fps: int = 24, seek: tuple[float, bool] | None = None) -> None:
    alle = [(i / fps, round(i / fps, 6) in keys) for i in range(int(duur * fps))]

    def nep(_path: Path, interval: list[str], _timeout: float) -> list[tuple[float, bool]]:
        if not interval:
            return alle
        midden = float(interval[1].partition("%")[0])
        if seek is not None:
            return [seek]
        return [(max(k for k in keys if k <= midden), True)]

    monkeypatch.setattr(verificatie, "_video_pakketten", nep)
    monkeypatch.setattr(verificatie, "_cues_positie", lambda _path: "voorin")


@pytest.mark.parametrize("keys,reden", [
    ([0.0], "1 keyframe(s)"),
    ([12.0, 17.0, 22.0, 27.0, 32.0, 37.0, 42.0, 47.0, 52.0, 57.0], "eerste keyframe pas na 12.0 s"),
    ([0.0, 5.0, 10.0, 40.0, 45.0, 50.0, 55.0], "30.0 s zonder keyframe vanaf 10.0 s"),
    ([0.0, 5.0, 10.0, 15.0, 20.0, 25.0, 30.0], "30.0 s zonder keyframe vanaf 30.0 s"),
])
def test_controle_keurt_te_weinig_keyframes_af(monkeypatch: pytest.MonkeyPatch,
                                               keys: list[float], reden: str) -> None:
    _pakketten(monkeypatch, keys)
    uitslag = verificatie.controleer_keyframes(Path("x.mkv"), 60.0, 120)
    assert uitslag is not None and reden in uitslag


def test_controle_laat_regelmatige_keyframes_door(monkeypatch: pytest.MonkeyPatch) -> None:
    _pakketten(monkeypatch, [i * 5.0 for i in range(12)])
    assert verificatie.controleer_keyframes(Path("x.mkv"), 60.0, 120) is None
    # Een expliciet hoge GOP (600 beelden = 25 s) verruimt de grens tot 62,5 s.
    _pakketten(monkeypatch, [0.0, 25.0, 50.0])
    assert verificatie.controleer_keyframes(Path("x.mkv"), 60.0, 600) is None
    assert verificatie.controleer_keyframes(Path("x.mkv"), 60.0, 120) is not None


def test_audio_langer_dan_video_is_geen_afkeuring(monkeypatch: pytest.MonkeyPatch) -> None:
    """40 s beeld met keyframes om de 5 s, maar de container meldt 80 s (audio loopt door)."""
    _pakketten(monkeypatch, [i * 5.0 for i in range(8)], duur=40.0)
    assert verificatie.controleer_keyframes(Path("x.mkv"), 80.0, 120) is None


def test_spoelproef_moet_op_een_keyframe_landen(monkeypatch: pytest.MonkeyPatch) -> None:
    _pakketten(monkeypatch, [i * 5.0 for i in range(12)], seek=(30.5, False))
    assert "spoelen naar 30 s" in str(verificatie.controleer_keyframes(Path("x.mkv"), 60.0))


def test_korte_clip_wordt_niet_gecontroleerd(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(verificatie, "_video_pakketten",
                        lambda *_a: pytest.fail("korte clip hoort niet gelezen te worden"))
    uitslag = verificatie.controleer_spoelbaarheid(Path("x.mkv"), 15.0, 120)
    assert uitslag.passed and uitslag.toelichting == verificatie.OVERGESLAGEN
    assert verificatie.controleer_keyframes(Path("x.mkv"), 15.0, 120) is None


@pytest.mark.parametrize("fout", [OSError("Input/output error"),
                                  subprocess.TimeoutExpired("ffprobe", 600),
                                  ValueError("ffprobe: exitcode 1")])
def test_lees_of_timeoutfout_is_niet_vastgesteld_en_geen_afkeur(
    monkeypatch: pytest.MonkeyPatch, fout: Exception,
) -> None:
    def kapot(*_a: Any) -> list[tuple[float, bool]]:
        raise fout

    monkeypatch.setattr(verificatie, "_video_pakketten", kapot)
    uitslag = verificatie.controleer_spoelbaarheid(Path("x.mkv"), 60.0, 120)
    assert uitslag.status == verificatie.ONBESLIST and not uitslag.passed
    assert uitslag.toelichting.startswith("Spoelcontrole niet vastgesteld: keyframes niet leesbaar")


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-y", *args], check=True)


@pytest.fixture(scope="module")
def av1(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """20 s AV1 op 24 fps: één keyframe (kapot) en elke 5 s een keyframe met de index vooraan."""
    folder = tmp_path_factory.mktemp("mg141")
    bron = folder / "bron.mkv"
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=s=160x96:r=24:d=20", "-c:v", "mpeg4", str(bron))
    svt = ["-c:v", "libsvtav1", "-preset", "12", "-crf", "50"]
    kapot, goed = folder / "kapot.mkv", folder / "goed.mkv"
    _ffmpeg("-i", str(bron), *svt, "-g", "9999", str(kapot))
    _ffmpeg("-i", str(bron), *svt, "-g", "120", *commandos.CUES_VOORIN, str(goed))
    return {"bron": bron, "kapot": kapot, "goed": goed}


def test_echte_av1_kapot_af_en_goed_door(av1: dict[str, Path]) -> None:
    assert verificatie.controleer_keyframes(av1["kapot"], 20.0, 120) == \
        "1 keyframe(s) in het videospoor"
    assert verificatie.controleer_keyframes(av1["goed"], 20.0, 120) is None
    weg = verificatie.controleer_keyframes(av1["bron"].parent / "weg.mkv", 20.0, 120)
    assert str(weg).startswith("keyframes niet leesbaar")
    assert verificatie.controleer_spoelbaarheid(
        av1["bron"].parent / "weg.mkv", 20.0, 120).status == verificatie.ONBESLIST


def test_onbekende_duur_wordt_uit_het_bestand_gelezen(av1: dict[str, Path]) -> None:
    """N4-A1: een snapshot zonder duur mag de korte-clip-uitzondering niet openzetten."""
    kapot = verificatie.controleer_spoelbaarheid(av1["kapot"], None, 120)
    assert kapot.status == verificatie.AFGEKEURD and "1 keyframe(s)" in kapot.reason
    assert verificatie.controleer_spoelbaarheid(av1["goed"], None, 120).passed
    # 0 (lookahead-poort zonder bekende duur) blijft de oude korte-clip-uitzondering: geen ffprobe
    assert verificatie.controleer_spoelbaarheid(av1["kapot"], 0.0, 120).reason == \
        verificatie.OVERGESLAGEN


@pytest.fixture(scope="module")
def cues(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Echte Matroska-bestanden (40 s, elke 2 s een keyframe) met de Cues op verschillende
    plekken; ``mkvmerge`` zoals in ``herstel_hdr`` (SeekHead voorin, Cues achteraan)."""
    folder = tmp_path_factory.mktemp("cues")
    bron = ["-f", "lavfi", "-i", "testsrc2=s=160x96:r=24:d=40", "-c:v", "mpeg4", "-g", "48"]
    achter, voor, mkvmerge = folder / "achter.mkv", folder / "voor.mkv", folder / "mkvmerge.mkv"
    _ffmpeg(*bron, str(achter))
    _ffmpeg(*bron, *commandos.CUES_VOORIN, str(voor))
    subprocess.run(["mkvmerge", "-q", "-o", str(mkvmerge), str(voor)], check=True)
    mp4 = folder / "geen.mp4"
    _ffmpeg(*bron, str(mp4))
    return {"achter": achter, "voor": voor, "mkvmerge": mkvmerge, "mp4": mp4}


def test_cues_positie_echte_bestanden(cues: dict[str, Path]) -> None:
    # De Cues-ID staat in alle drie de bestanden ook als SeekHead-verwijzing voorin: een
    # bytezoektocht zag daarom overal "voorin" (N5-I1).
    for naam in ("achter", "voor", "mkvmerge"):
        assert b"\x1c\x53\xbb\x6b" in cues[naam].read_bytes()[:4096]
    assert verificatie._cues_positie(cues["achter"]) == "achteraan"
    assert verificatie._cues_positie(cues["voor"]) == "voorin"
    assert verificatie._cues_positie(cues["mkvmerge"]) == "achteraan"
    assert verificatie._cues_positie(cues["mp4"]) == "onbekend"


def test_cues_achteraan_keurt_niet_af_maar_wordt_eerlijk_gemeld(cues: dict[str, Path]) -> None:
    """herstel_hdr (mkvmerge) zet de Cues achteraan; spoelen werkt, dus geen afkeur."""
    for naam, tekst in (("achter", "Cues achteraan (SeekHead aanwezig)"),
                        ("mkvmerge", "Cues achteraan (SeekHead aanwezig)"),
                        ("voor", "Cues voorin")):
        uitslag = verificatie.controleer_spoelbaarheid(cues[naam], 40.0, 48)
        assert uitslag.passed, uitslag
        assert uitslag.toelichting.startswith("Spoelcontrole goedgekeurd: 20 keyframes")
        assert tekst in uitslag.toelichting


def _verify(path: Path, actie: str, duur: float, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(verificatie, "probe", lambda _p: {"size": 1, "duration": duur})
    return verificatie.verify_result({"duration": duur, "fps": "24/1"}, path, 10**9,
                                     Besluit(actie=actie))


def test_eindcontrole_vervangt_nooit_door_niet_spoelbaar_resultaat(
    av1: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    uitslag = _verify(av1["kapot"], "hercoderen", 20.0, monkeypatch)
    assert not uitslag.passed
    assert "Spoelcontrole afgekeurd:" in uitslag.reason
    assert "1 keyframe(s) in het videospoor" in uitslag.reason
    assert _verify(av1["goed"], "hercoderen", 20.0, monkeypatch).passed
    # Opschonen kopieert de bronvideo en korte clips (≤ 15 s) blijven buiten de controle.
    assert _verify(av1["kapot"], "opschonen", 20.0, monkeypatch).passed
    assert _verify(av1["kapot"], "hercoderen", 15.0, monkeypatch).passed


def test_lookahead_poort_keurt_niet_spoelbaar_af_voor_de_beeldtelling(
    av1: dict[str, Path],
) -> None:
    # Zonder database en met een onbestaande bron: een afkeuring hier komt vóór de telling.
    reden = asyncio.run(uitvoerder.lookahead_gate(
        None, 1, av1["bron"].parent / "weg.mkv", av1["kapot"], 60, 1, 20.0, 120))  # type: ignore[arg-type]
    assert reden == "niet goed doorspoelbaar: 1 keyframe(s) in het videospoor"


# --- Hervatten van een deelbestand uit een pre-1.4.1 plan ---
_NIEUW_CPU = ["ffmpeg", "-i", "in.mkv", "-c:v", "libsvtav1", "-svtav1-params", "lp=2", "-g", "120",
              "-an", *commandos.CUES_VOORIN, "uit.mkv"]
_OUD_CPU = ["ffmpeg", "-i", "in.mkv", "-c:v", "libsvtav1", "-svtav1-params", "lp=4", "-an",
            "uit.mkv"]
_OUD_GPU = ["ffmpeg", "-i", "in.mkv", "-c:v", "av1_qsv", "-an", "uit.mkv"]


def test_oud_cpu_plan_zonder_g_en_cues_wordt_hervat() -> None:
    hervatpunten.controleer_oud_plan(json.dumps(_OUD_CPU), _NIEUW_CPU)


def test_oud_gpu_plan_zonder_keyframevlaggen_wordt_geweigerd() -> None:
    nieuw = ["ffmpeg", "-i", "in.mkv", "-c:v", "av1_qsv", "-g", "120", "-forced_idr", "1", "-an",
             *commandos.CUES_VOORIN, "uit.mkv"]
    with pytest.raises(hervatpunten.Hervatfout):
        hervatpunten.controleer_oud_plan(json.dumps(_OUD_GPU), nieuw)


def test_afwijkende_g_wordt_geweigerd() -> None:
    oud = [a if a != "lp=4" else "lp=2" for a in _OUD_CPU]
    oud[oud.index("-an"):oud.index("-an")] = ["-g", "120"]
    hervatpunten.controleer_oud_plan(json.dumps(oud), _NIEUW_CPU)  # gelijke -g mag
    nieuw = ["240" if a == "120" else a for a in _NIEUW_CPU]
    with pytest.raises(hervatpunten.Hervatfout):
        hervatpunten.controleer_oud_plan(json.dumps(oud), nieuw)

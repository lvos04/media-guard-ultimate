"""MG-143-INTERLEAVE: het eind-MKV van de hervatbare encode moet beeld en geluid afgewisseld
op schijf hebben. 1.4.2 nam geluid, ondertitels en bijlagen uit één tweede invoer; de
FFmpeg-planner las die invoer dan steeds voor (een bijlage of ijle ondertitel ligt altijd
achter) en het hele geluid kwam vóór het beeld te staan. Emby's HLS-transcode gaf dan een
eerste segment met het geluid van de hele aflevering.

Echt pad: ``hervatpunten.encode`` (``_video`` met segmentmuxer + ``_mux``) met libsvtav1, de
exacte ``_mux`` uit CPU- én GPU-parameters, en een echte HLS-transcode naar H.264 @ 4 Mbps.
De Arc A310 (av1_qsv) zelf is NIET GEVALIDEERD."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from app import afstelling, hervatpunten, verificatie
from app.media import commandos, gpuvarianten
from app.media.beslissen import Besluit
from app.media.probe import probe

DUUR = 32

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or "libsvtav1" not in subprocess.run(
        ["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout,
    reason="ffmpeg met libsvtav1 ontbreekt")

INST = {"crf_720": 50, "preset_720": 12, "film_grain": 0, "doel_bitrate_720_kbps": 500,
        "crf_1080": 50, "preset_1080": 12, "doel_bitrate_1080_kbps": 500}


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-y", *args],
                   check=True, timeout=300)


def _maak_bron(map_: Path, offset: float) -> Path:
    """Aflevering in het klein: beeld, twee geluidssporen, een ondertitel die na 12 s stopt,
    een ondertitel met één regel op 25 s en een lettertypebijlage."""
    srt = map_ / "a.srt"
    srt.write_text("".join(f"{i + 1}\n00:00:{i * 4:02d},000 --> 00:00:{i * 4 + 2:02d},000\n"
                           f"Regel {i}\n\n" for i in range(4)))
    laat = map_ / "laat.srt"
    laat.write_text("1\n00:00:25,000 --> 00:00:26,000\nGeforceerd\n\n")
    font = map_ / "font.ttf"
    font.write_bytes(b"\x00\x01\x00\x00" + bytes(2048))
    ruw, bron = map_ / "ruw.mkv", map_ / "bron.mkv"
    _ffmpeg("-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=24000/1001:duration={DUUR}",
            "-f", "lavfi", "-i", f"sine=f=440:duration={DUUR}:sample_rate=48000",
            "-f", "lavfi", "-i", f"sine=f=660:duration={DUUR}:sample_rate=48000",
            "-i", str(srt), "-i", str(laat),
            "-map", "0:v", "-map", "1:a", "-map", "2:a", "-map", "3:s", "-map", "4:s",
            "-attach", str(font), "-metadata:s:t", "mimetype=application/x-truetype-font",
            "-c:v", "libx264", "-preset", "ultrafast", "-g", "48",
            "-c:a:0", "aac", "-c:a:1", "ac3", "-c:s", "srt", str(ruw))
    # Eén invoer: een schoon afgewisselde bron, eventueel met een begintijd zoals Blu-ray.
    _ffmpeg("-i", str(ruw), "-map", "0", "-c", "copy",
            *(["-output_ts_offset", str(offset)] if offset else []), str(bron))
    return bron


def _info(bron: Path) -> dict[str, Any]:
    return {"height": 180, "width": 320, "fps": "24000/1001", "is_hdr10": False,
            "audio": [], "subs": [{"index": 3, "codec": "subrip"}, {"index": 4,
                                                                    "codec": "subrip"}],
            "video_indices": [0], "attached_pics": [], "duration": float(DUUR),
            "attachments": 1}


BESLUIT = {"actie": "hercoderen", "audio_houden": [1, 2], "subs_houden": [3, 4],
           "attachments_houden": True}


def _cpu_args(bron: Path, doel: Path) -> list[str]:
    besluit = Besluit(encoder="libsvtav1", **BESLUIT)
    return commandos.encode_cpu(_info(bron), besluit, INST, str(bron), str(doel))


def _gpu_args(bron: Path, doel: Path) -> list[str]:
    afstelling._CACHE.update({"gpu_gop": 0, "gpu_lookahead_aenc": False,
                              "gpu_ratemodus": "vbr"})
    try:
        variant = next(v for v in gpuvarianten.VARIANTEN if v["id"] == "qsv_va_lp_p010")
        return commandos.encode_gpu(_info(bron), Besluit(encoder="av1_qsv", **BESLUIT), INST,
                                    str(bron), str(doel), variant=variant, lookahead=False)
    finally:
        for key in ("gpu_gop", "gpu_lookahead_aenc", "gpu_ratemodus"):
            afstelling._CACHE.pop(key, None)


async def _run(cmd: list[str]) -> bool:
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL,
                                                stderr=asyncio.subprocess.PIPE)
    _, fout = await proc.communicate()
    assert proc.returncode == 0, fout.decode()[-2000:]
    return True


@pytest.fixture(scope="module", params=[0.0, 1.0], ids=["start0", "start1s"])
def encode(request: pytest.FixtureRequest,
           tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Echte hervatbare CPU-encode in fragmenten van 10 s, plus de muxen uit de GPU-opdracht
    en de muxopdracht van 1.4.2 (alle sporen uit één tweede invoer) op dezelfde fragmenten."""
    map_ = tmp_path_factory.mktemp("interleave")
    bron = _maak_bron(map_, request.param)
    cache = map_ / "cache"
    cache.mkdir()
    doel = cache / "resultaat.mkv.deel"
    interval = hervatpunten.INTERVAL
    hervatpunten.INTERVAL = 10
    try:
        assert asyncio.run(hervatpunten.encode(_cpu_args(bron, doel), bron, 1, DUUR, _run,
                                               lambda _p: None))
    finally:
        hervatpunten.INTERVAL = interval
    cpu = map_ / "cpu.mkv"
    doel.replace(cpu)
    state = hervatpunten.Hervatpunt.lees(cache)
    assert state is not None and len(state.delen) >= 3  # echte concat over fragmentgrenzen
    geluid = hervatpunten.geluidsporen(bron)
    assert geluid == {1, 2}
    gpu, oud = map_ / "gpu.mkv", map_ / "oud-142.mkv"
    gpu_mux = hervatpunten._mux(_gpu_args(bron, gpu), state, geluid)
    # Zelfde muxopdracht voor CPU en GPU (alleen het ffmpeg-programma kan verschillen).
    assert gpu_mux[1:] == [*hervatpunten._mux(_cpu_args(bron, gpu), state, geluid)[1:]]
    asyncio.run(_run(gpu_mux))
    # Zonder bekende geluidssporen valt alles in invoer 1: precies de indeling van 1.4.2.
    oud_mux = hervatpunten._mux(_cpu_args(bron, oud), state, set())
    assert oud_mux.count("-i") == 2 and "1:t?" in oud_mux
    asyncio.run(_run(oud_mux))
    return {"bron": bron, "cpu": cpu, "gpu": gpu, "oud": oud, "map": map_}


NOMINAAL_SEGMENT = 4_000_000 * 3 / 8  # 3 s H.264 @ 4 Mbit/s in bytes


def _hls_eerste_segment(pad: Path, map_: Path) -> dict[str, float]:
    """Emby-achtige transcode: H.264 4 Mbps + AAC, HLS-segmenten van 3 s."""
    uit = map_ / f"hls-{pad.stem}"
    shutil.rmtree(uit, ignore_errors=True)
    uit.mkdir()
    _ffmpeg("-i", str(pad), "-map", "0:v:0", "-map", "0:a:0", "-c:v", "libx264", "-preset",
            "ultrafast", "-b:v", "4M", "-force_key_frames", "expr:gte(t,n_forced*3)",
            "-c:a", "aac", "-ac", "2", "-f", "hls", "-hls_time", "3", "-hls_list_size", "0",
            str(uit / "s.m3u8"))
    segment = sorted(uit.glob("*.ts"))[0]
    meting = {"grootte": float(segment.stat().st_size)}
    for soort in ("v", "a"):
        uitvoer = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", f"{soort}:0", "-show_entries",
             "packet=pts_time", "-of", "csv=p=0", str(segment)],
            capture_output=True, text=True, check=True).stdout.split()
        tijden = [float(t.strip(",")) for t in uitvoer if t.strip(",") not in ("", "N/A")]
        meting[soort] = max(tijden) - min(tijden)
    return meting


@pytest.mark.parametrize("route", ["cpu", "gpu"])
def test_eind_mkv_is_afgewisseld_spoelbaar_en_streamt(encode: dict[str, Path],
                                                      route: str) -> None:
    pad = encode[route]
    interleave = verificatie.controleer_interleaving(pad, DUUR)
    assert interleave.passed and interleave.max_voorsprong <= 1.0, interleave.toelichting
    spoel = verificatie.controleer_spoelbaarheid(pad, DUUR, 120)
    assert spoel.passed and spoel.cues == "voorin" and spoel.keyframes >= 6, spoel.toelichting
    sporen = probe(str(pad))
    assert sporen is not None and len(sporen["audio"]) == 2 and len(sporen["subs"]) == 2
    assert int(sporen.get("attachments") or 0) == 1
    segment = _hls_eerste_segment(pad, encode["map"])
    assert 2.0 <= segment["v"] <= 5.0 and 2.0 <= segment["a"] <= 5.0, segment
    assert segment["grootte"] <= 2 * NOMINAAL_SEGMENT, segment  # 1.4.2-film: 45 MB


def test_muxopdracht_van_142_wordt_afgekeurd_en_breekt_hls(encode: dict[str, Path]) -> None:
    pad = encode["oud"]
    interleave = verificatie.controleer_interleaving(pad, DUUR)
    assert interleave.status == verificatie.AFGEKEURD, interleave.toelichting
    assert interleave.toelichting.startswith("Interleavecontrole afgekeurd:")
    assert interleave.max_voorsprong > 10
    # De spoelcontrole alleen ziet het probleem niet: keyframes en Cues zijn in orde.
    assert verificatie.controleer_spoelbaarheid(pad, DUUR, 120).passed
    segment = _hls_eerste_segment(pad, encode["map"])
    assert segment["a"] > 10, segment  # het geluid van (bijna) de hele clip in segment 1


def test_eindcontrole_weigert_het_142_resultaat(encode: dict[str, Path]) -> None:
    bron = encode["bron"]
    bronprobe = probe(str(bron))
    assert bronprobe is not None
    besluit = Besluit(encoder="libsvtav1", **BESLUIT)
    goed = verificatie.verify_result(bronprobe, encode["cpu"], 10**12, besluit)
    assert goed.passed and "Interleavecontrole goedgekeurd" in goed.reason, goed.reason
    fout = verificatie.verify_result(bronprobe, encode["oud"], 10**12, besluit)
    assert not fout.passed and fout.reason.startswith("Spoelcontrole goedgekeurd")
    assert "; Interleavecontrole afgekeurd:" in fout.reason


# ── Beslisregels zonder ffmpeg ───────────────────────────────────────────────

def _nep(monkeypatch: pytest.MonkeyPatch, pakketten: list[tuple[int, bool, float]]) -> None:
    monkeypatch.setattr(verificatie, "_pakketten_op_schijf",
                        lambda _p, _t: sorted(pakketten, key=lambda p: p[0]))


def _afgewisseld(duur: float, stap: float = 0.5) -> list[tuple[int, bool, float]]:
    uit: list[tuple[int, bool, float]] = []
    for i in range(int(duur / stap)):
        uit += [(len(uit), True, i * stap), (len(uit) + 1, False, i * stap)]
    return uit


def test_lang_stilstaand_beeld_en_langer_geluid_keuren_niet_af(
        monkeypatch: pytest.MonkeyPatch) -> None:
    # VFR: één beeld van 20 s met het geluid ertussen, en 30 s geluid na het laatste beeld.
    pakketten = [(0, True, 0.0), *((1 + i, False, i * 0.5) for i in range(40)),
                 (41, True, 20.0), *((42 + i, False, 20 + i * 0.5) for i in range(100))]
    _nep(monkeypatch, pakketten)
    uitslag = verificatie.controleer_interleaving(Path("x.mkv"))
    assert uitslag.passed and uitslag.max_voorsprong < 1, uitslag.toelichting


@pytest.mark.parametrize("schuif,afgekeurd", [(4.0, False), (6.0, True), (-6.0, True)])
def test_grens_van_vijf_seconden(monkeypatch: pytest.MonkeyPatch, schuif: float,
                                 afgekeurd: bool) -> None:
    # Geluid structureel `schuif` s vóór (positief) of achter (negatief) op het beeld.
    pakketten = [(p, beeld, t + (0 if beeld else schuif))
                 for p, beeld, t in _afgewisseld(60)]
    _nep(monkeypatch, pakketten)
    uitslag = verificatie.controleer_interleaving(Path("x.mkv"))
    assert (uitslag.status == verificatie.AFGEKEURD) is afgekeurd, uitslag.toelichting


def test_alle_geluid_achter_het_eerste_beeldblok(monkeypatch: pytest.MonkeyPatch) -> None:
    beeld = [(i, True, i / 24) for i in range(24)]
    geluid = [(100 + i, False, i * 0.032) for i in range(3000)]
    rest = [(10_000 + i, True, 1 + i / 24) for i in range(2000)]
    _nep(monkeypatch, beeld + geluid + rest)
    uitslag = verificatie.controleer_interleaving(Path("x.mkv"))
    assert uitslag.status == verificatie.AFGEKEURD
    assert "staat vóór beeld van 1.0 s" in uitslag.reason


def test_zonder_geluid_of_beeld_niets_te_controleren(monkeypatch: pytest.MonkeyPatch) -> None:
    for pakketten in ([(i, True, i / 24) for i in range(100)],
                      [(i, False, i / 24) for i in range(100)], []):
        _nep(monkeypatch, pakketten)
        uitslag = verificatie.controleer_interleaving(Path("x.mkv"))
        assert uitslag.passed
        assert uitslag.toelichting == verificatie.INTERLEAVE_OVERGESLAGEN


@pytest.mark.parametrize("fout", [OSError("Input/output error"),
                                  subprocess.TimeoutExpired("ffprobe", 600),
                                  ValueError("exitcode 1")])
def test_leesfout_is_onbeslist_nooit_afgekeurd(monkeypatch: pytest.MonkeyPatch,
                                               fout: Exception) -> None:
    def hapering(_p: Path, _t: float) -> list[tuple[int, bool, float]]:
        raise fout

    monkeypatch.setattr(verificatie, "_pakketten_op_schijf", hapering)
    uitslag = verificatie.controleer_interleaving(Path("x.mkv"))
    assert uitslag.status == verificatie.ONBESLIST and not uitslag.passed
    assert uitslag.toelichting.startswith("Interleavecontrole niet vastgesteld:")


def test_muxindeling_per_geluidsspoor_een_invoer(tmp_path: Path) -> None:
    state = hervatpunten.Hervatpunt(tmp_path, "x", 10.0,
                                    [hervatpunten.Fragment(24, 0.0, 1.0, "0" * 64)])
    args = ["ffmpeg", "-i", "b.mkv", "-map", "0:v:0", "-map", "0:1", "-map", "0:2",
            "-map", "0:3", "-map", "0:t?", "-c:s:0", "srt", "uit.mkv"]
    mux = hervatpunten._mux(args, state, {1, 2})
    invoeren = [mux[i + 1] for i, a in enumerate(mux) if a == "-i"]
    assert invoeren == [str(tmp_path / "beeld.ffconcat"), "b.mkv", "b.mkv", "b.mkv"]
    kaarten = [mux[i + 1] for i, a in enumerate(mux) if a == "-map"]
    assert kaarten == ["0:v:0", "1:1", "2:2", "3:3", "3:t?"]
    assert mux[mux.index("-map_metadata") + 1] == mux[mux.index("-map_chapters") + 1] == "1"
    # Alleen geluid: geen extra invoer; geen geluid: alles uit invoer 1.
    alleen = hervatpunten._mux(["ffmpeg", "-i", "b.mkv", "-map", "0:v:0", "-map", "0:1",
                                "uit.mkv"], state, {1})
    assert alleen.count("-i") == 2 and "1:1" in alleen
    stil = hervatpunten._mux(["ffmpeg", "-i", "b.mkv", "-map", "0:v:0", "-map", "0:3",
                              "uit.mkv"], state, set())
    assert stil.count("-i") == 2 and "1:3" in stil


# ── I-N2: stroomverwerking met vast geheugen ──────────────────────────────────

NEP_FFPROBE = '''#!{python}
import sys, time
modus = {modus!r}
if modus == "hangt":
    time.sleep(60)
if modus == "fout":
    sys.stderr.write("onleesbaar\\n" * 50000)
    sys.exit(1)
if modus == "zonder_tijd":
    for i in range(10):
        print(f"codec_type=video|pts_time=N/A|dts_time=N/A|pos={{2 * i}}")
        print(f"codec_type=audio|pts_time=N/A|dts_time=N/A|pos={{2 * i + 1}}")
    sys.exit(0)
# TrueHD: 1200 pakketten/s geluid, 24 beelden/s, in bestandsvolgorde per 1/24 s.
# 'slecht': het geluid van 100-107 s staat vóór het beeld van 100 s.
pos = 0
def uit(soort, t):
    global pos
    pos += 1000
    sys.stdout.write(f"codec_type={{soort}}|pts_time={{t:.6f}}|dts_time={{t:.6f}}|pos={{pos}}\\n")
    if soort == "audio" and pos % 7 == 0:
        sys.stdout.write("codec_type=subtitle|pts_time=N/A|dts_time=N/A|pos=N/A\\n")
blok = 0
while blok * 50 < 300_000:
    if modus == "slecht" and blok == 2400:  # 100 s
        for b in range(2400, 2568):  # 7 s geluid eerst
            for k in range(50):
                uit("audio", b / 24 + k / 1200)
        for b in range(2400, 2568):
            uit("video", b / 24)
        blok = 2568
        continue
    uit("video", blok / 24)
    for k in range(50):
        uit("audio", blok / 24 + k / 1200)
    blok += 1
'''


def _nep_ffprobe(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, modus: str) -> None:
    import os
    import sys

    bin_ = tmp_path / f"bin-{modus}"
    bin_.mkdir()
    script = bin_ / "ffprobe"
    script.write_text(NEP_FFPROBE.format(python=sys.executable, modus=modus))
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}{os.pathsep}{os.environ['PATH']}")


@pytest.mark.parametrize("modus", ["goed", "slecht"])
def test_300000_truehd_pakketten_met_klein_geheugen(monkeypatch: pytest.MonkeyPatch,
                                                    tmp_path: Path, modus: str) -> None:
    import tracemalloc

    _nep_ffprobe(monkeypatch, tmp_path, modus)
    tracemalloc.start()
    try:
        uitslag = verificatie.controleer_interleaving(tmp_path / "film.mkv", 250.0)
        _, piek = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert piek < 30 * 1024 * 1024, piek  # was: alle pakketten als tuples (GB's bij UHD)
    if modus == "goed":
        assert uitslag.status == verificatie.GOEDGEKEURD, uitslag.toelichting
        assert uitslag.max_voorsprong == 0.0  # geluid van elk blok ligt vóór het volgende beeld
    else:
        assert uitslag.status == verificatie.AFGEKEURD, uitslag.toelichting
        # laatste geluid van het blok (107 s − 1/1200) vóór het beeld van 100 s
        assert uitslag.max_voorsprong == pytest.approx(7 - 1 / 1200, abs=1e-6)
        assert "geluid van 107.0 s staat vóór beeld van 100.0 s" in uitslag.reason


@pytest.mark.parametrize("modus", ["hangt", "fout", "zonder_tijd"])
def test_stroomfouten_zijn_onbeslist(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                     modus: str) -> None:
    import time

    _nep_ffprobe(monkeypatch, tmp_path, modus)
    begin = time.monotonic()
    uitslag = verificatie.controleer_interleaving(tmp_path / "film.mkv", None, timeout=2)
    assert time.monotonic() - begin < 20  # time-out stopt ffprobe, ook bij veel stderr
    assert uitslag.status == verificatie.ONBESLIST and not uitslag.passed, uitslag.toelichting
    if modus == "hangt":
        assert "timed out" in uitslag.reason


def test_pakketten_buiten_bestandsvolgorde_zijn_onbeslist(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(verificatie, "_pakketten_op_schijf",
                        lambda _p, _t: [(10, True, 0.0), (5, False, 0.0)])
    uitslag = verificatie.controleer_interleaving(Path("x.mkv"))
    assert uitslag.status == verificatie.ONBESLIST

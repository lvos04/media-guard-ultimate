"""Gebruikersrapport 1.3.3 (anime, CPU-baan): VMAF 48,9-85,7 en een slechtste steekproef
tot 6,4 bij x264-bronnen, plus proefstukken met negatieve besparing die toch doorgingen.

Oorzaak meting: ``-ss`` telt vanaf de bestandsstart (het vroegste spoor). Valt bij de encode
een spoor weg dat eerder begint dan het beeld (bv. een extra dub), dan zoekt de meting in
bron en resultaat een ander beeld op en vergelijkt ze verschoven beelden.

De clips zijn klein (160x90, 6 s, lossless ffv1) en worden per test gemaakt."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from pathlib import Path

import pytest

from app import kwaliteit, uitvoerder

needs_ffmpeg = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg ontbreekt")


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def _bron_met_vroege_dub(directory: Path, delay: str = "0.5") -> tuple[Path, Path]:
    """Bron: beeld + jpn-audio beginnen ``delay`` s na een ger-dub. Resultaat: dezelfde
    beelden (kopie, dus een foutloze 'encode') zonder de dub, zoals MediaGuard die weglaat."""
    source, result = directory / "bron.mkv", directory / "resultaat.mkv"
    # ruis per beeld: één beeld verschoven valt direct op (zoals korrel in anime)
    video = "testsrc2=s=160x90:r=24000/1001:d=6,noise=alls=30:allf=t"
    _ffmpeg("-itsoffset", delay, "-f", "lavfi", "-i", video,
            "-itsoffset", delay, "-f", "lavfi", "-i", "sine=f=440:d=6",
            "-f", "lavfi", "-i", "sine=f=660:d=6.5",
            "-map", "0:v", "-map", "1:a", "-map", "2:a", "-c:v", "ffv1", "-c:a", "flac",
            "-metadata:s:a:0", "language=jpn", "-metadata:s:a:1", "language=ger", str(source))
    _ffmpeg("-i", str(source), "-map", "0:v", "-map", "0:a:0", "-c", "copy", str(result))
    return source, result


@needs_ffmpeg
def test_beeldspoor_begint_later_dan_bestand(tmp_path: Path) -> None:
    source, result = _bron_met_vroege_dub(tmp_path)
    offset, rate = asyncio.run(kwaliteit.video_timing(source))
    assert offset == pytest.approx(0.5, abs=0.002)
    assert rate == pytest.approx(24000 / 1001)
    assert asyncio.run(kwaliteit.video_timing(result))[0] == pytest.approx(0.0, abs=0.002)


@needs_ffmpeg
def test_weggelaten_dub_verschuift_de_meting_niet(tmp_path: Path) -> None:
    """Zelfde beelden moeten (bijna) 1 scoren; 1.3.3 vergeleek beelden 0,5 s uit elkaar."""
    source, result = _bron_met_vroege_dub(tmp_path)
    score, problem = asyncio.run(kwaliteit.ssim_sample(result, source, 2.0, 2.0))
    assert problem is None and score is not None and score > 0.99


@needs_ffmpeg
def test_kleine_verschuiving_onder_een_beeld(tmp_path: Path) -> None:
    """Regressie: een verschuiving van minder dan een beeld blijft beeld naast beeld."""
    source, result = _bron_met_vroege_dub(tmp_path, "0.020")
    score, problem = asyncio.run(kwaliteit.ssim_sample(result, source, 1.01, 3.0))
    assert problem is None and score is not None and score > 0.99


def _vervaagd(source: Path, directory: Path) -> Path:
    """Slechte encode: zelfde beelden, zonder dub, maar zwaar vervaagd."""
    blurred = directory / "vervaagd.mkv"
    _ffmpeg("-i", str(source), "-map", "0:v", "-map", "0:a:0", "-vf", "boxblur=4:2",
            "-c:v", "ffv1", "-c:a", "copy", str(blurred))
    return blurred


def _eist_libvmaf() -> None:
    if asyncio.run(kwaliteit.vmaf_available()):
        return
    version = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True).stdout
    # de eigen FFmpeg-build (encoder-image, CI) heeft libvmaf: daar is overslaan een fout
    assert "-mediaguard" not in version.split("\n", 1)[0], "libvmaf ontbreekt in het encoder-image"
    pytest.skip("libvmaf ontbreekt in deze ffmpeg (zit wel in het encoder-image)")


@needs_ffmpeg
def test_vmaf_met_echt_libvmaf(tmp_path: Path) -> None:
    _eist_libvmaf()
    source, result = _bron_met_vroege_dub(tmp_path)
    score, problem = asyncio.run(kwaliteit.vmaf_sample(result, source, 2.0, 2.0))
    assert problem is None and score is not None and score > 95


@needs_ffmpeg
def test_vmaf_keurt_een_vervaagde_encode_af(tmp_path: Path) -> None:
    """Negatieve proef: de uitlijning mag een slechte encode niet goedpraten."""
    _eist_libvmaf()
    source, _result = _bron_met_vroege_dub(tmp_path)
    score, problem = asyncio.run(kwaliteit.vmaf_sample(_vervaagd(source, tmp_path), source, 2.0,
                                                       2.0))
    assert problem is None and score is not None
    assert score < uitvoerder.VMAF_MINIMUM_DEFAULT


@needs_ffmpeg
def test_ssim_keurt_een_vervaagde_encode_af(tmp_path: Path) -> None:
    """Terugval zonder libvmaf: zelfde negatieve proef op SSIM (draait overal)."""
    source, _result = _bron_met_vroege_dub(tmp_path)
    score, problem = asyncio.run(kwaliteit.ssim_sample(_vervaagd(source, tmp_path), source, 2.0,
                                                       2.0))
    assert problem is None and score is not None and score < 0.9


@needs_ffmpeg
def test_proefstuk_begint_op_exact_dezelfde_plek(tmp_path: Path) -> None:
    """Proefstuk en meting gebruiken dezelfde -ss (vroeger afgerond op hele seconden)."""
    source, _result = _bron_met_vroege_dub(tmp_path)
    sample = tmp_path / "proef.mkv"
    args = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(source),
            "-map", "0:v:0", "-map", "0:a", "-c", "copy", "-c:v", "ffv1", "-f", "matroska",
            "uit.deel"]
    subprocess.run(uitvoerder.sample_arguments(args, 1.37, str(sample)), check=True)
    inputs = asyncio.run(kwaliteit.aligned_inputs(sample, source, 1.37, 2.0, 0.0))
    assert inputs[:2] == ["-ss", "0.000"] and inputs[6:8] == ["-ss", "1.370"]
    graph = f"[0:v]{kwaliteit.NORMALIZE}[a];[1:v]{kwaliteit.NORMALIZE}[b];[a][b]ssim"
    output = subprocess.run(["ffmpeg", "-hide_banner", *inputs, "-lavfi", graph, "-f", "null",
                             "-"], capture_output=True, text=True, check=True).stderr
    assert float(output.rsplit("All:", 1)[1].split()[0]) > 0.99


def test_proefstuk_commando() -> None:
    args = ["ffmpeg", "-y", "-i", "bron.mkv", "-c:v", "libsvtav1", "-f", "matroska", "uit.deel"]
    sample = uitvoerder.sample_arguments(args, 1234.567, "proef.mkv")
    assert sample[:5] == ["ffmpeg", "-y", "-ss", "1234.567", "-i"]
    # beeldtijden zoals in de echte encode (hervatpunten): geen fps-raster
    assert sample[-7:] == ["-t", "60", "-fps_mode", "passthrough", "-enc_time_base:v", "-1",
                           "proef.mkv"]


def _proefstuk(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sample_bytes: int,
               sample_video: int | None, minimum: float) -> str | None:
    from test_planner import _planner_case

    database, _configured, job_ids = _planner_case(tmp_path)

    async def fake_run(_db, _job, arguments, _log, _duration):  # type: ignore[no-untyped-def]
        Path(arguments[-1]).write_bytes(b"x" * sample_bytes)
        return True

    async def windows(path: Path, _duration: float, window: float = 60.0,
                      timeout: float = 120.0) -> dict[int, int] | None:
        if path.name == "proefstuk.mkv":
            return {0: sample_video} if sample_video is not None else None
        return {i: 1_000_000 for i in range(100)}  # bron: 1 MB beeld per minuut

    monkeypatch.setattr(uitvoerder, "_run_process", fake_run)
    monkeypatch.setattr(uitvoerder, "packet_windows", windows)
    args = ["ffmpeg", "-i", "bron.mkv", "-c:v", "libsvtav1", "uit.deel"]
    return asyncio.run(uitvoerder._sample_saving_check(
        database, job_ids[0], args, tmp_path, 100_000_000, 6000.0, minimum, tmp_path / "log"))


def test_negatieve_besparing_stopt_ook_zonder_minimum(monkeypatch: pytest.MonkeyPatch,
                                                      tmp_path: Path) -> None:
    reason = _proefstuk(monkeypatch, tmp_path, 1_258_000, 1_258_000, 0.0)
    assert reason is not None and "geen besparing verwacht" in reason
    assert "-25,8 %" in reason and "origineel behouden" in reason


def test_bijlagen_in_het_proefstuk_tellen_niet_als_beeld(monkeypatch: pytest.MonkeyPatch,
                                                         tmp_path: Path) -> None:
    """Proefstuk van 1,3 MB waarvan 0,4 MB beeld (rest: audio en lettertypen) = 60 % winst."""
    assert _proefstuk(monkeypatch, tmp_path, 1_300_000, 400_000, 15.0) is None
    # zonder pakketscan van het proefstuk blijft de oude, voorzichtige vergelijking
    (tmp_path / "b").mkdir()
    assert _proefstuk(monkeypatch, tmp_path / "b", 1_300_000, None, 15.0) is not None

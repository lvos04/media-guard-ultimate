"""MG-138: proefstuk-VMAF op de GPU 2,8-43 bij de hoogste bitrate terwijl de eindmeting 89-94
gaf, en een kapotte meting bij mp4-bronnen (bbb 25,2, pioneer 25,7).

Oorzaken (lokaal gereproduceerd met de iGPU, zie RAPPORT-VMAF):
- QSV-decode na een ``-ss`` levert beelden van ± 0,3 s later dan gevraagd; het proefstuk
  vergeleek dus verschoven beelden. Het proefstuk decodeert nu op de CPU.
- mp4 telt in 1/24000 s, mkv in hele ms: de standaardkoppeling nam bij de helft van de
  beelden het vorige bronbeeld. De meting koppelt nu aan het dichtstbijzijnde beeld.
- Vangnet: een onmogelijk lage proefstuk-VMAF is een meetfout en leidt niet om."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from test_gpu_hdr10 import _naar_gpu
from test_planner import _planner_case
from test_uitvoerder import _case

from app import afstelling, kwaliteit, uitvoerder
from app.media import commandos

needs_ffmpeg = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg ontbreekt")


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


@needs_ffmpeg
def test_mp4_bron_tegen_mkv_resultaat_blijft_beeld_naast_beeld(tmp_path: Path) -> None:
    """Zelfde beelden (kopie in mkv, zoals het resultaat): ~1. Voorheen ~0,6 door de
    afronding op ms in mkv tegenover 1/24000 s in mp4."""
    source, result = tmp_path / "bron.mp4", tmp_path / "resultaat.mkv"
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=s=160x90:r=24000/1001:d=6,noise=alls=40:allf=t",
            "-c:v", "mpeg4", "-q:v", "1", "-g", "12", str(source))
    _ffmpeg("-i", str(source), "-map", "0:v", "-c", "copy", str(result))
    score, problem = asyncio.run(kwaliteit.ssim_sample(result, source, 1.0, 3.0))
    assert problem is None and score is not None and score > 0.99
    assert "ts_sync_mode=nearest" in kwaliteit.PAIRING


@needs_ffmpeg
def test_laat_beeldspoor_achter_veel_audio_in_het_bestand(tmp_path: Path) -> None:
    """Resultaat met beeld vanaf 0,5 s waarvan het eerste beeldpakket pas na ruim 5 s audio
    in het bestand staat (encoderlatentie, zoals SVT-AV1 op 1080p). ffprobe meldt dan de
    bestandsstart als begin van het beeld; de meting zocht daardoor 0,5 s ernaast."""
    source, result = tmp_path / "bron.mkv", tmp_path / "resultaat.mkv"
    _ffmpeg("-itsoffset", "0.5", "-f", "lavfi", "-i",
            "testsrc2=s=160x90:r=24000/1001:d=12,noise=alls=40:allf=t",
            "-f", "lavfi", "-i", "sine=f=660:d=12.5", "-map", "0:v", "-map", "1:a",
            "-c:v", "ffv1", "-c:a", "flac", str(source))
    _ffmpeg("-i", str(source), "-map", "0:v", "-map", "0:a", "-c:v", "libx264", "-qp", "0",
            "-x264-params", "rc-lookahead=250:sync-lookahead=250", "-c:a", "aac",
            "-max_interleave_delta", "1", str(result))
    offset, _rate = asyncio.run(kwaliteit.video_timing(result))
    # 0,5 s plus eventueel de aac-voorloop (ffmpeg-versieafhankelijk); voorheen 0,0
    assert 0.49 <= offset <= 0.53
    score, problem = asyncio.run(kwaliteit.ssim_sample(result, source, 4.0, 3.0))
    assert problem is None and score is not None and score > 0.99


def _mg_policy(database: Any, job_id: int) -> None:
    database.execute(
        "UPDATE job SET mg_policy=? WHERE id=?", ('{"min_saving_percent": 0}', job_id))


@pytest.mark.asyncio
async def test_gpu_proefstuk_decodeert_op_de_cpu(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database, configured, _source, job_id = _case(tmp_path, "sdr-meertalig.mkv")
    _naar_gpu(database, job_id)
    row = database.fetch_one(  # in Python: ook op PostgreSQL (geen json_set)
        "SELECT b.id, b.payload FROM besluit b JOIN job j ON j.besluit_id=b.id WHERE j.id=?",
        (job_id,))
    payload = json.loads(row["payload"])
    payload["herstel_hdr_na"] = False
    database.execute("UPDATE besluit SET payload=? WHERE id=?", (json.dumps(payload), row["id"]))
    _mg_policy(database, job_id)
    seen: dict[str, list[str]] = {}

    async def fake_phase(_db: Any, _job: int, build: Any, *_a: Any, **kwargs: Any) -> Any:
        seen["proefstuk"] = build(1.0)
        return None, kwargs.get("start_factor", 1.0), None

    async def fake_encode(args: list[str], *_a: Any, **_k: Any) -> bool:
        seen["encode"] = list(args)
        Path(args[-1]).write_bytes(b"x")
        return True

    # een eerdere test kan de GPU-decode als kapot gemarkeerd hebben (procesbrede staat)
    monkeypatch.setitem(commandos._HW_DECODE_STATE, "broken", False)
    monkeypatch.setattr(uitvoerder, "_sample_phase", fake_phase)
    monkeypatch.setattr(uitvoerder.hervatpunten, "encode", fake_encode)
    await uitvoerder.run_job(database, configured, job_id, storage_validator=lambda: None)
    assert "-hwaccel" in seen["encode"], "voorwaarde: de echte encode decodeert op de GPU"
    assert "av1_qsv" in seen["proefstuk"] and "-hwaccel" not in seen["proefstuk"]
    assert "hwupload" in " ".join(seen["proefstuk"])


def _logs(database: Any, job_id: int) -> str:
    return " ".join(str(r[0]) for r in database.fetch_all(
        "SELECT tekst FROM logregel WHERE job_id=?", (job_id,)))


def _phase(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
           scores: list[float]) -> tuple[Any, int, tuple[Any, float, Any], list[float]]:
    database, _configured, job_ids = _planner_case(tmp_path)
    afstelling.refresh(database)
    used: list[float] = []

    async def fake_run(_db, _job, arguments, _log, _duration):  # type: ignore[no-untyped-def]
        Path(arguments[-1]).write_bytes(b"x" * 300_000)
        return True

    remaining = iter(scores)

    async def fake_vmaf(*_a, **_k):  # type: ignore[no-untyped-def]
        used.append(1.0)
        return next(remaining)

    async def yes() -> bool:
        return True

    monkeypatch.setattr(uitvoerder, "_run_process", fake_run)
    monkeypatch.setattr(kwaliteit, "compute_vmaf", fake_vmaf)
    monkeypatch.setattr(kwaliteit, "vmaf_available", yes)
    out = asyncio.run(uitvoerder._sample_phase(
        database, job_ids[0], lambda f: ["ffmpeg", "-i", "bron.mkv", "uit.deel"], tmp_path,
        tmp_path / "bron.mkv", 104_000_000, 1400.0, 15.0, tmp_path / "log", steer=True))
    return database, job_ids[0], out, used


def test_onmogelijk_lage_proefstuk_vmaf_is_meetfout_en_leidt_niet_om(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    database, job_id, (skip, factor, reroute), used = _phase(monkeypatch, tmp_path, [14.3])
    assert reroute is None and factor == 1.0
    assert len(used) == 1, "geen bijsturing op een meetfout"
    log = _logs(database, job_id)
    assert "Meetfout" in log and "VMAF 14,3" in log and "eindmeting" in log
    assert "GPU haalt de kwaliteit niet" not in log
    assert skip is None


def test_meetfout_na_bijsturing_leidt_ook_niet_om(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _db, _job, (_skip, factor, reroute), used = _phase(monkeypatch, tmp_path, [80.0, 31.5])
    assert reroute is None and len(used) == 2
    assert factor == pytest.approx(1.6), "de bitrate van het laatst gemaakte proefstuk"


def test_omleidmelding_noemt_ondergrens_en_bron(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _db, _job, (_skip, _factor, reroute), _used = _phase(
        monkeypatch, tmp_path, [78.0, 82.0, 86.0])
    assert reroute is not None and "VMAF 86,0" in reroute
    assert "ondergrens 93,0 (standaard)" in reroute

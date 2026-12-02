"""MG-137: lookahead bij av1_qsv als keuze van de gebruiker (standaard uit), met de eigen
vpl-gpu-rt-build met AEnc in het image. Altijd -async_depth 1 (upstream #370), een terugval
op VBR zonder lookahead bij afbreken, en een corruptiepoort (beelden + decodeerfouten)."""

from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import pad
from test_gpu_hdr10 import _naar_gpu
from test_uitvoerder import _case

from app import afstelling, hervatpunten, uitvoerder
from app.media import commandos, gpuvarianten
from app.media.beslissen import STANDAARD, beslis
from app.media.probe import probe

KNOBS = ("gpu_lookahead", "gpu_lookahead_diepte", "gpu_ratemodus")


@pytest.fixture
def knobs() -> Iterator[dict[str, Any]]:
    yield afstelling._CACHE
    for key in KNOBS:
        afstelling._CACHE.pop(key, None)


def _cmd(info: dict[str, Any] | None = None, variant: str = "qsv_va_lp_p010",
         **kwargs: Any) -> list[str]:
    info = info or probe(pad("sdr-meertalig.mkv"))
    assert info is not None
    inst = {**STANDAARD, "drempel_1080": 500, "drempel_720": 300}
    v = next(x for x in gpuvarianten.VARIANTEN if x["id"] == variant)
    return commandos.encode_gpu(info, beslis(info, inst), inst, "in.mkv", "uit.mkv",
                                variant=v, **kwargs)


def _after(cmd: list[str], flag: str) -> str:
    return cmd[cmd.index(flag) + 1]


def test_lookahead_aan_bij_vbr_met_async_depth_1(knobs: dict[str, Any]) -> None:
    knobs["gpu_lookahead"] = True
    cmd = _cmd()
    i = cmd.index("-extbrc")
    assert cmd[i:i + 6] == ["-extbrc", "1", "-look_ahead_depth", "40", "-async_depth", "1"]
    assert "-b:v" in cmd and "-maxrate" in cmd  # VBR blijft VBR
    frames = int(re.search(r"extra_hw_frames=(\d+)", " ".join(cmd)).group(1))  # type: ignore[union-attr]
    assert frames >= 48  # diepte + 8 beelden in het videogeheugen
    knobs["gpu_lookahead_diepte"] = afstelling._coerce(
        afstelling.BY_KEY["gpu_lookahead_diepte"], 250)
    assert _after(_cmd(), "-look_ahead_depth") == "100"
    uhd = {**probe(pad("sdr-meertalig.mkv")), "height": 2160, "width": 3840}  # type: ignore[dict-item]
    assert _after(_cmd(uhd), "-look_ahead_depth") == "50"  # 4K: de helft
    # expliciet uit (terugval) en bij ICQ of VA-API nooit
    assert "-look_ahead_depth" not in _cmd(lookahead=False)
    assert "-async_depth" not in _cmd(variant=next(
        v["id"] for v in gpuvarianten.VARIANTEN if gpuvarianten.is_vaapi(v)))
    knobs["gpu_ratemodus"] = "icq"
    assert "-look_ahead_depth" not in _cmd() and not commandos.lookahead_enabled()


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-y", *args], check=True)


@pytest.fixture(scope="module")
def clips(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg ontbreekt")
    folder = tmp_path_factory.mktemp("poort")
    bron, heel, kort = folder / "bron.mkv", folder / "heel.mkv", folder / "kort.mkv"
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=s=320x240:r=24:d=4", "-c:v", "libx264",
            "-preset", "ultrafast", str(bron))
    av1 = ["-c:v", "libsvtav1", "-preset", "12", "-g", "12"]
    _ffmpeg("-i", str(bron), *av1, str(heel))
    _ffmpeg("-i", str(bron), "-frames:v", "90", *av1, str(kort))
    stuk = folder / "stuk.mkv"
    data = bytearray(heel.read_bytes())
    for pos in range(len(data) // 3, 2 * len(data) // 3, 97):
        data[pos] ^= 0x5A  # beeldgegevens beschadigen, de container blijft leesbaar
    stuk.write_bytes(bytes(data))
    return {"bron": bron, "heel": heel, "kort": kort, "stuk": stuk}


def test_poort_keurt_verloren_beelden_en_decodeerfouten_af(clips: dict[str, Path]) -> None:
    assert uitvoerder.lookahead_gate(clips["bron"], clips["heel"], 120) is None
    assert uitvoerder.lookahead_gate(clips["bron"], clips["kort"], 120) == "90 van 96 beelden"
    reden = uitvoerder.lookahead_gate(clips["bron"], clips["stuk"], 120)
    assert reden is not None and ("decodeerfout" in reden or "van 96 beelden" in reden)
    weg = clips["bron"].parent / "bestaat-niet.mkv"
    assert uitvoerder.lookahead_gate(weg, clips["heel"], 120) == \
        "aantal beelden van de bron onbekend"


def _gpu_job(tmp_path: Path) -> tuple[Any, Any, int]:
    database, configured, _source, job_id = _case(tmp_path, "sdr-meertalig.mkv")
    _naar_gpu(database, job_id)
    database.execute(
        "UPDATE besluit SET payload=json_set(payload,'$.herstel_hdr_na',json('false')) "
        "WHERE id=(SELECT besluit_id FROM job WHERE id=?)", (job_id,))
    return database, configured, job_id


def _logs(database: Any, job_id: int) -> str:
    return " ".join(str(r[0]) for r in database.fetch_all(
        "SELECT tekst FROM logregel WHERE job_id=?", (job_id,)))


@pytest.mark.asyncio
async def test_afbreken_met_lookahead_valt_terug_op_vbr_zonder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, knobs: dict[str, Any],
) -> None:
    knobs["gpu_lookahead"] = True
    database, configured, job_id = _gpu_job(tmp_path)
    seen: list[list[str]] = []

    async def failing(_db: Any, _job: int, arguments: list[str], *_a: Any, **_k: Any) -> bool:
        seen.append(list(arguments))
        return False

    monkeypatch.setattr(uitvoerder, "_run_process", failing)
    assert not await uitvoerder.run_job(database, configured, job_id,
                                        storage_validator=lambda: None)
    encodes = [a for a in seen if "av1_qsv" in a]
    assert "-look_ahead_depth" in encodes[0] and _after(encodes[0], "-async_depth") == "1"
    assert len(encodes) >= 2 and "-look_ahead_depth" not in encodes[1]
    assert "met lookahead afgekeurd (encode afgebroken)" in _logs(database, job_id)


@pytest.mark.asyncio
async def test_poort_afgekeurd_uitvoer_weg_en_opnieuw_zonder_lookahead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, knobs: dict[str, Any],
) -> None:
    knobs["gpu_lookahead"] = True
    database, configured, job_id = _gpu_job(tmp_path)
    calls: list[list[str]] = []

    async def fake_encode(args: list[str], *_a: Any, **_k: Any) -> bool:
        deel = Path(args[-1])
        map_ = deel.parent / hervatpunten.MAP
        if not calls:
            map_.mkdir(exist_ok=True)
            (map_ / "beeld-000000.mkv").write_bytes(b"x")
        else:
            assert not map_.exists() and not deel.exists()  # eerste uitvoer is weg
        calls.append(list(args))
        deel.write_bytes(b"geen echte video")
        return True

    gates: list[Path] = []

    def gate(_source: Path, result: Path, _timeout: float) -> str:
        gates.append(result)
        return "17505 van 17620 beelden"

    monkeypatch.setattr(uitvoerder.hervatpunten, "encode", fake_encode)
    monkeypatch.setattr(uitvoerder, "lookahead_gate", gate)
    assert not await uitvoerder.run_job(database, configured, job_id,
                                        storage_validator=lambda: None)
    assert len(calls) == 2 and len(gates) == 1  # de poort alleen na de lookahead-encode
    assert "-look_ahead_depth" in calls[0] and "-look_ahead_depth" not in calls[1]
    assert "afgekeurd (17505 van 17620 beelden)" in _logs(database, job_id)
    row = database.fetch_one("SELECT status FROM job WHERE id=?", (job_id,))
    assert row[0] != "klaar"  # de nep-uitvoer zonder lookahead haalt de keuring niet


@pytest.mark.asyncio
async def test_zonder_lookahead_geen_poort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, knobs: dict[str, Any],
) -> None:
    knobs["gpu_lookahead"] = False
    database, configured, job_id = _gpu_job(tmp_path)

    async def fake_encode(args: list[str], *_a: Any, **_k: Any) -> bool:
        assert "-look_ahead_depth" not in args
        Path(args[-1]).write_bytes(b"x")
        return True

    def gate(*_a: Any) -> str:
        raise AssertionError("poort mag alleen na lookahead draaien")

    monkeypatch.setattr(uitvoerder.hervatpunten, "encode", fake_encode)
    monkeypatch.setattr(uitvoerder, "lookahead_gate", gate)
    await uitvoerder.run_job(database, configured, job_id, storage_validator=lambda: None)

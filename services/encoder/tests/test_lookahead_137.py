"""MG-137: lookahead bij av1_qsv als keuze van de gebruiker (eigen sleutel, standaard uit), met
de eigen vpl-gpu-rt-build met AEnc in het image. Altijd -async_depth 1 (upstream #370), een
terugval op VBR zonder lookahead alleen bij een lookahead-oorzaak, en een corruptiepoort
(gedecodeerde beelden van bron en resultaat + decodeerfouten) als geregistreerd mediaproces."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import pad
from test_gpu_hdr10 import _naar_gpu
from test_uitvoerder import _case

from app import afstelling, gpubench, hervatpunten, uitvoerder
from app.media import commandos, gpuvarianten
from app.media.beslissen import STANDAARD, beslis
from app.media.probe import probe

KNOBS = ("gpu_lookahead_aenc", "gpu_lookahead_diepte", "gpu_ratemodus")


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
    knobs["gpu_lookahead_aenc"] = True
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


def _count(path: Path, mode: str) -> int:
    key = "nb_read_packets" if mode == "packets" else "nb_read_frames"
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "V:0", f"-count_{mode}",
                          "-show_entries", f"stream={key}", "-of", "csv=p=0", str(path)],
                         capture_output=True, text=True, check=True).stdout
    return int(out.strip())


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
    # HEVC met open GOP, gesneden op een CRA: de RASL-beelden erna tellen als pakket maar
    # worden niet gedecodeerd (review punt 1)
    lang, cra, cra_av1 = folder / "x265.mp4", folder / "cra.mkv", folder / "cra-av1.mkv"
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=s=320x240:r=24:d=8", "-c:v", "libx265",
            "-x265-params", "open-gop=1:keyint=48:min-keyint=48:scenecut=0:bframes=3:log-level=0",
            str(lang))
    _ffmpeg("-ss", "2.1", "-i", str(lang), "-c", "copy", str(cra))  # snijdt op de CRA van 2,0 s
    _ffmpeg("-i", str(cra), *av1, str(cra_av1))
    return {"bron": bron, "heel": heel, "kort": kort, "stuk": stuk, "cra": cra,
            "cra_av1": cra_av1}


def _gate(database: Any, job_id: int, source: Path, result: Path, timeout: float = 120,
          threads: int = 2) -> str | None:
    return asyncio.run(uitvoerder.lookahead_gate(database, job_id, source, result, timeout,
                                                 threads))


def _gpu_job(tmp_path: Path) -> tuple[Any, Any, int]:
    database, configured, _source, job_id = _case(tmp_path, "sdr-meertalig.mkv")
    _naar_gpu(database, job_id)
    row = database.fetch_one(
        "SELECT b.id, b.payload FROM besluit b JOIN job j ON j.besluit_id=b.id WHERE j.id=?",
        (job_id,))
    payload = json.loads(row["payload"])
    payload["herstel_hdr_na"] = False
    database.execute("UPDATE besluit SET payload=? WHERE id=?", (json.dumps(payload), row["id"]))
    return database, configured, job_id


def test_poort_keurt_verloren_beelden_en_decodeerfouten_af(
    clips: dict[str, Path], tmp_path: Path,
) -> None:
    database, _configured, job_id = _gpu_job(tmp_path)
    assert _gate(database, job_id, clips["bron"], clips["heel"]) is None
    assert _gate(database, job_id, clips["bron"], clips["kort"]) == "90 van 96 beelden"
    reden = _gate(database, job_id, clips["bron"], clips["stuk"])
    assert reden is not None and ("decodeerfout" in reden or "van 96 beelden" in reden)
    weg = clips["bron"].parent / "bestaat-niet.mkv"
    assert _gate(database, job_id, weg, clips["heel"]) == "aantal beelden van de bron onbekend"


def test_poort_telt_gedecodeerde_bronbeelden_bij_open_gop_met_cra_start(
    clips: dict[str, Path], tmp_path: Path,
) -> None:
    # het scenario uit de review bestaat echt: pakketten en gedecodeerde beelden van de bron
    # verschillen (hoe precies hangt van de FFmpeg-versie af)
    assert _count(clips["cra"], "packets") != _count(clips["cra"], "frames")
    assert _count(clips["cra_av1"], "frames") == _count(clips["cra"], "frames")
    database, _configured, job_id = _gpu_job(tmp_path)
    assert _gate(database, job_id, clips["cra"], clips["cra_av1"]) is None


def _fake_ffprobe(folder: Path, monkeypatch: pytest.MonkeyPatch, seconds: int) -> Path:
    """Een trage ffprobe in PATH die zijn argumenten en pid vastlegt."""
    folder.mkdir()
    record = folder / "args.json"
    script = folder / "ffprobe"
    script.write_text("#!/usr/bin/env python3\nimport json, os, sys, time\n"
                      f"open({str(record)!r}, 'w').write(json.dumps([os.getpid(), sys.argv]))\n"
                      f"time.sleep({seconds})\nprint(5)\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    return record


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    with open(f"/proc/{pid}/stat") as stat:
        return stat.read().split(")")[-1].split()[0] != "Z"


def test_poort_is_geregistreerd_proces_binnen_threadbudget_en_stopt_bij_afbreken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    database, _configured, job_id = _gpu_job(tmp_path)
    record = _fake_ffprobe(tmp_path / "bin", monkeypatch, 60)

    async def scenario() -> None:
        gate = asyncio.ensure_future(uitvoerder.lookahead_gate(
            database, job_id, Path("bron.mkv"), Path("uit.mkv"), 600, 3))
        for _ in range(100):
            await asyncio.sleep(0.1)
            if record.exists():
                break
        pid, argv = json.loads(record.read_text())
        assert argv[argv.index("-threads") + 1] == "3" and "-count_frames" in argv
        row = database.fetch_one("SELECT proces_pid FROM job WHERE id=?", (job_id,))
        assert int(row[0]) == pid  # geregistreerd: dienststop en herstel vinden hem
        database.execute("UPDATE job SET afbreken_gevraagd=1 WHERE id=?", (job_id,))
        started = time.monotonic()
        with pytest.raises(uitvoerder.JobAborted):
            await gate
        assert time.monotonic() - started < 10
        await asyncio.sleep(0.2)
        assert not _alive(pid)

    asyncio.run(scenario())


def test_poort_time_out_is_eigen_uitkomst_en_stopt_het_proces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    database, _configured, job_id = _gpu_job(tmp_path)
    record = _fake_ffprobe(tmp_path / "bin", monkeypatch, 60)
    with pytest.raises(uitvoerder.GateTimeout):
        _gate(database, job_id, Path("bron.mkv"), Path("uit.mkv"), timeout=1.5)
    pid, _argv = json.loads(record.read_text())
    time.sleep(0.2)
    assert not _alive(pid)


def test_poort_bevriest_tijdens_noodstop_en_telt_die_tijd_niet_mee(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    database, _configured, job_id = _gpu_job(tmp_path)
    record = _fake_ffprobe(tmp_path / "bin", monkeypatch, 2)
    state = {"aan": True}
    monkeypatch.setattr(uitvoerder.noodstop, "active", lambda: state["aan"])

    async def scenario() -> str | None:
        gate = asyncio.ensure_future(uitvoerder.lookahead_gate(
            database, job_id, Path("bron.mkv"), Path("uit.mkv"), 6, 1))
        for _ in range(100):
            await asyncio.sleep(0.1)
            if record.exists():
                break
        await asyncio.sleep(1.5)
        pid, _argv = json.loads(record.read_text())
        with open(f"/proc/{pid}/stat") as stat:
            assert stat.read().split(")")[-1].split()[0] == "T"  # bevroren (SIGSTOP)
        # samen ± 4 s bevroren; bron + resultaat lopen elk 2 s: zonder verlenging van de
        # termijn (6 s) zou de tweede telling in de time-out lopen
        await asyncio.sleep(2.5)
        state["aan"] = False
        return await gate

    # bron en resultaat geven elk 5 beelden: de poort laat door, zonder time-out
    assert asyncio.run(scenario()) is None


def _logs(database: Any, job_id: int) -> str:
    return " ".join(str(r[0]) for r in database.fetch_all(
        "SELECT tekst FROM logregel WHERE job_id=?", (job_id,)))


def _failing_process(seen: list[list[str]], line: str) -> Any:
    async def failing(_db: Any, job: int, arguments: list[str], *_a: Any, **_k: Any) -> bool:
        seen.append(list(arguments))
        uitvoerder.LAST_PROCESS_FAILURE[job] = {"tool": "ffmpeg", "returncode": 1,
                                                "lines": [line]}
        return False
    return failing


@pytest.mark.asyncio
async def test_afbreken_door_lookahead_valt_terug_op_vbr_zonder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, knobs: dict[str, Any],
) -> None:
    knobs["gpu_lookahead_aenc"] = True
    database, configured, job_id = _gpu_job(tmp_path)
    seen: list[list[str]] = []
    monkeypatch.setattr(uitvoerder, "_run_process", _failing_process(
        seen, "[av1_qsv @ 0x1] Error during encoding: Invalid FrameType (-15)"))
    assert not await uitvoerder.run_job(database, configured, job_id,
                                        storage_validator=lambda: None)
    encodes = [a for a in seen if "av1_qsv" in a]
    assert "-look_ahead_depth" in encodes[0] and _after(encodes[0], "-async_depth") == "1"
    assert len(encodes) >= 2 and all("-look_ahead_depth" not in a for a in encodes[1:])
    assert "met lookahead afgekeurd (encoderproces faalde" in _logs(database, job_id)


@pytest.mark.asyncio
async def test_andere_procesfout_met_lookahead_geeft_geen_lookahead_terugval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, knobs: dict[str, Any],
) -> None:
    knobs["gpu_lookahead_aenc"] = True
    database, configured, job_id = _gpu_job(tmp_path)
    seen: list[list[str]] = []
    monkeypatch.setattr(uitvoerder, "_run_process", _failing_process(
        seen, "av1_qsv: No space left on device"))
    assert not await uitvoerder.run_job(database, configured, job_id,
                                        storage_validator=lambda: None)
    assert "met lookahead afgekeurd" not in _logs(database, job_id)
    encodes = [a for a in seen if "av1_qsv" in a]
    # alleen de bestaande terugval (CPU-decode) mag nog, en die zonder lookahead (geen poort)
    assert all("-look_ahead_depth" not in a for a in encodes[1:])
    assert all("-hwaccel" not in a for a in encodes[1:])


def _fragmenten(deel: Path, aantal: int) -> Path:
    map_ = deel.parent / hervatpunten.MAP
    map_.mkdir(exist_ok=True)
    for i in range(aantal):
        (map_ / f"beeld-{i:06d}.mkv").write_bytes(b"x")
    return map_


@pytest.mark.asyncio
async def test_hervatfout_door_volle_schijf_bewaart_de_fragmenten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, knobs: dict[str, Any],
) -> None:
    """Review punt 2: een opslagoorzaak gedraagt zich als in 1.3.6 (pauzeren, voortgang
    bewaren); de lookahead-terugval mag de hervatpunten dan niet wissen."""
    knobs["gpu_lookahead_aenc"] = True
    database, configured, job_id = _gpu_job(tmp_path)
    calls: list[list[str]] = []
    holder: dict[str, Path] = {}

    async def fake_encode(args: list[str], *_a: Any, **_k: Any) -> bool:
        calls.append(list(args))
        holder["map"] = _fragmenten(Path(args[-1]), 90)
        raise hervatpunten.Hervatfout("geen ruimte meer op de cacheschijf")

    monkeypatch.setattr(uitvoerder.hervatpunten, "encode", fake_encode)
    assert not await uitvoerder.run_job(database, configured, job_id,
                                        storage_validator=lambda: None)
    assert len(calls) == 1 and "-look_ahead_depth" in calls[0]
    assert len(list(holder["map"].glob("beeld-*.mkv"))) == 90
    assert "met lookahead afgekeurd" not in _logs(database, job_id)
    row = database.fetch_one("SELECT foutsoort FROM job WHERE id=?", (job_id,))
    assert row[0] == "Hervatfout"


@pytest.mark.asyncio
async def test_hervatfout_door_lookahead_gooit_fragmenten_weg_en_herkanst(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, knobs: dict[str, Any],
) -> None:
    knobs["gpu_lookahead_aenc"] = True
    database, configured, job_id = _gpu_job(tmp_path)
    calls: list[list[str]] = []

    async def fake_encode(args: list[str], *_a: Any, **_k: Any) -> bool:
        deel = Path(args[-1])
        if not calls:
            calls.append(list(args))
            _fragmenten(deel, 3)
            raise hervatpunten.Hervatfout(
                "encoderproces faalde (ffmpeg, exitcode 1): de GPU weigerde de encode "
                "(QSV/VA-API) — laatste melding: \"Invalid FrameType\"")
        assert not (deel.parent / hervatpunten.MAP).exists()
        calls.append(list(args))
        deel.write_bytes(b"geen echte video")
        return True

    monkeypatch.setattr(uitvoerder.hervatpunten, "encode", fake_encode)
    await uitvoerder.run_job(database, configured, job_id, storage_validator=lambda: None)
    assert len(calls) == 2 and "-look_ahead_depth" not in calls[1]
    assert "met lookahead afgekeurd" in _logs(database, job_id)


@pytest.mark.asyncio
async def test_poort_afgekeurd_uitvoer_weg_en_opnieuw_zonder_lookahead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, knobs: dict[str, Any],
) -> None:
    knobs["gpu_lookahead_aenc"] = True
    database, configured, job_id = _gpu_job(tmp_path)
    calls: list[list[str]] = []

    async def fake_encode(args: list[str], *_a: Any, **_k: Any) -> bool:
        deel = Path(args[-1])
        map_ = deel.parent / hervatpunten.MAP
        if not calls:
            _fragmenten(deel, 1)
        else:
            assert not map_.exists() and not deel.exists()  # eerste uitvoer is weg
        calls.append(list(args))
        deel.write_bytes(b"geen echte video")
        return True

    gates: list[tuple[Path, int, float, int]] = []

    async def gate(_db: Any, _job: int, _source: Path, result: Path, _timeout: float,
                   threads: int = 1, duration: float = 0.0, gop: int = 0) -> str:
        gates.append((result, threads, duration, gop))
        return "17505 van 17620 beelden"

    monkeypatch.setattr(uitvoerder.hervatpunten, "encode", fake_encode)
    monkeypatch.setattr(uitvoerder, "lookahead_gate", gate)
    assert not await uitvoerder.run_job(database, configured, job_id,
                                        storage_validator=lambda: None)
    assert len(calls) == 2 and len(gates) == 1  # de poort alleen na de lookahead-encode
    assert gates[0][1] >= 1  # threadbudget meegegeven
    assert gates[0][2] > 0 and gates[0][3] >= 48  # MG-141: duur en GOP voor de keyframecontrole
    assert "-look_ahead_depth" in calls[0] and "-look_ahead_depth" not in calls[1]
    assert "afgekeurd (17505 van 17620 beelden)" in _logs(database, job_id)
    row = database.fetch_one("SELECT status FROM job WHERE id=?", (job_id,))
    assert row[0] != "klaar"  # de nep-uitvoer zonder lookahead haalt de keuring niet


@pytest.mark.asyncio
async def test_poort_time_out_heeft_eigen_logtekst(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, knobs: dict[str, Any],
) -> None:
    knobs["gpu_lookahead_aenc"] = True
    database, configured, job_id = _gpu_job(tmp_path)
    calls: list[list[str]] = []

    async def fake_encode(args: list[str], *_a: Any, **_k: Any) -> bool:
        calls.append(list(args))
        Path(args[-1]).write_bytes(b"x")
        return True

    async def gate(*_a: Any, **_k: Any) -> str:
        raise uitvoerder.GateTimeout()

    monkeypatch.setattr(uitvoerder.hervatpunten, "encode", fake_encode)
    monkeypatch.setattr(uitvoerder, "lookahead_gate", gate)
    await uitvoerder.run_job(database, configured, job_id, storage_validator=lambda: None)
    logs = _logs(database, job_id)
    assert "Corruptiepoort na lookahead niet afgerond" in logs and "(time-out)" in logs
    assert "decodeerfout" not in logs
    assert len(calls) == 2 and "-look_ahead_depth" not in calls[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("vooruitkijken", [True, False])
async def test_hervatten_volgt_de_lookahead_keuze_van_het_hervatpunt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, knobs: dict[str, Any],
    vooruitkijken: bool,
) -> None:
    """Review punt 5: het hervatpunt bepaalt de opdracht (anders past de binding niet), ook
    als de instelling inmiddels anders staat; met lookahead volgt daarna de poort."""
    knobs["gpu_lookahead_aenc"] = not vooruitkijken  # instelling wijkt bewust af
    database, configured, job_id = _gpu_job(tmp_path)
    (configured.cache_root / str(job_id)).mkdir()
    punt = SimpleNamespace(delen=[object()], percent=40.0, compleet=False,
                           gpu=hervatpunten.GpuKeuze(1.0, False, vooruitkijken),
                           pad=lambda _i: tmp_path / "bestaat-niet")
    monkeypatch.setattr(uitvoerder.hervatpunten.Hervatpunt, "lees",
                        classmethod(lambda _cls, _cache: punt))
    calls: list[list[str]] = []
    gates: list[Path] = []

    async def fake_encode(args: list[str], *_a: Any, **_k: Any) -> bool:
        calls.append(list(args))
        Path(args[-1]).write_bytes(b"x")
        return True

    async def gate(_db: Any, _job: int, _source: Path, result: Path, *_a: Any) -> None:
        gates.append(result)

    monkeypatch.setattr(uitvoerder.hervatpunten, "encode", fake_encode)
    monkeypatch.setattr(uitvoerder, "lookahead_gate", gate)
    await uitvoerder.run_job(database, configured, job_id, storage_validator=lambda: None)
    assert calls, "geen encode gestart"
    assert ("-look_ahead_depth" in calls[0]) is vooruitkijken
    assert "-hwaccel" not in calls[0]  # hardwaredecode volgt ook het hervatpunt
    assert len(gates) == (1 if vooruitkijken else 0)


def test_vingerafdruk_alleen_anders_met_lookahead_aan(knobs: dict[str, Any]) -> None:
    settings = SimpleNamespace(render_node="/dev/dri/renderD128", gpu_variant=None)
    uit = gpubench.fingerprint(settings, "8.0")
    assert "lookahead" not in json.loads(uit)
    knobs["gpu_lookahead_aenc"] = True
    knobs["gpu_ratemodus"] = "vbr"
    aan = gpubench.fingerprint(settings, "8.0")
    assert json.loads(aan) == {**json.loads(uit), "lookahead": True}
    knobs["gpu_ratemodus"] = "icq"  # bij ICQ geen lookahead: weer de oude vingerafdruk
    assert gpubench.fingerprint(settings, "8.0") == uit


def test_oude_sleutel_gpu_lookahead_wordt_genegeerd_en_blijft_staan(tmp_path: Path) -> None:
    """Review punt 3 (besluit regisseur): een opgeslagen true uit 1.3.5/1.3.6 zet de nieuwe
    lookahead niet aan, en de rij blijft staan voor een terugzet naar 1.3.6."""
    database, _configured, _job_id = _gpu_job(tmp_path)
    database.execute("INSERT INTO afstelling(sleutel,waarde) VALUES ('gpu_lookahead','true')")
    afstelling.refresh(database)
    try:
        assert "gpu_lookahead" not in afstelling.BY_KEY
        assert afstelling.get("gpu_lookahead_aenc") is False
        assert not commandos.lookahead_enabled() and "-look_ahead_depth" not in _cmd()
        assert database.fetch_one(
            "SELECT waarde FROM afstelling WHERE sleutel='gpu_lookahead'")[0] == "true"
        with pytest.raises(ValueError, match="onbekende instelling"):
            afstelling.update(database, {"gpu_lookahead": True})
    finally:
        afstelling._CACHE.clear()


@pytest.mark.asyncio
async def test_zonder_lookahead_geen_poort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, knobs: dict[str, Any],
) -> None:
    knobs["gpu_lookahead_aenc"] = False
    database, configured, job_id = _gpu_job(tmp_path)

    async def fake_encode(args: list[str], *_a: Any, **_k: Any) -> bool:
        assert "-look_ahead_depth" not in args
        Path(args[-1]).write_bytes(b"x")
        return True

    async def gate(*_a: Any, **_k: Any) -> str:
        raise AssertionError("poort mag alleen na lookahead draaien")

    monkeypatch.setattr(uitvoerder.hervatpunten, "encode", fake_encode)
    monkeypatch.setattr(uitvoerder, "lookahead_gate", gate)
    await uitvoerder.run_job(database, configured, job_id, storage_validator=lambda: None)


_GPU_WEG = ["[AVHWDeviceContext @ 0x5] Failed to initialise VAAPI connection: -1 (unknown libva "
            "error).", "Device creation failed: -5."]


@pytest.mark.asyncio
async def test_gpu_weg_bij_hervatten_bewaart_fragmenten_en_pauzeert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, knobs: dict[str, Any],
) -> None:
    """Review ronde 2, A: een apparaatfout is geen lookahead-oorzaak, ook al zegt de
    Nederlandse oorzaaktekst 'QSV/VA-API'. Zoals 1.3.6: pauzeren, fragmenten blijven."""
    knobs["gpu_lookahead_aenc"] = True
    database, configured, job_id = _gpu_job(tmp_path)
    tekst = uitvoerder.describe_process_failure(
        "encoderproces faalde", {"tool": "ffmpeg", "returncode": 1, "lines": _GPU_WEG})
    assert "qsv/va-api" in tekst.lower() and not uitvoerder.lookahead_failure(tekst)
    calls: list[list[str]] = []
    holder: dict[str, Path] = {}

    async def fake_encode(args: list[str], *_a: Any, **_k: Any) -> bool:
        calls.append(list(args))
        if len(calls) == 1:
            holder["map"] = _fragmenten(Path(args[-1]), 90)
            raise hervatpunten.Hervatfout(tekst)
        uitvoerder.LAST_PROCESS_FAILURE[job_id] = {"tool": "ffmpeg", "returncode": 1,
                                                   "lines": _GPU_WEG}
        return False

    monkeypatch.setattr(uitvoerder.hervatpunten, "encode", fake_encode)
    await uitvoerder.run_job(database, configured, job_id, storage_validator=lambda: None)
    assert len(calls) == 1
    assert len(list(holder["map"].glob("beeld-*.mkv"))) == 90
    assert "met lookahead afgekeurd" not in _logs(database, job_id)
    # gepauzeerd zoals 1.3.6: foutsoort Hervatfout ("Hervatten gepauzeerd"), geen ExecutionError
    row = database.fetch_one("SELECT foutsoort,fout FROM job WHERE id=?", (job_id,))
    assert row[0] == "Hervatfout" and row[1].startswith("Hervatten gepauzeerd")


def test_lookahead_oorzaak_alleen_uit_de_ruwe_foutregel() -> None:
    def tekst(line: str) -> str:
        return uitvoerder.describe_process_failure(
            "encoderproces faalde", {"tool": "ffmpeg", "returncode": 1, "lines": [line]})

    assert uitvoerder.lookahead_failure(
        tekst("[av1_qsv @ 0x1] Error during encoding: Invalid FrameType (-15)"))
    assert uitvoerder.lookahead_failure(tekst("[av1_qsv @ 0x1] MFX_ERR_UNDEFINED_BEHAVIOR"))
    for line in ("Device creation failed: -5.", "Failed to open /dev/dri/renderD128",
                 "[av1_qsv @ 0x1] Error creating a MFX session: -9.",
                 "No device available for encoder (hardware device)",
                 "[av1_qsv @ 0x1] Error submitting the frame for encoding",
                 "[av1_qsv @ 0x1] MFX_ERR_UNDEFINED_BEHAVIOR: No space left on device"):
        assert not uitvoerder.lookahead_failure(tekst(line)), line


@pytest.mark.asyncio
async def test_crash_zonder_voortgang_valt_eenmaal_terug_zonder_lookahead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, knobs: dict[str, Any],
) -> None:
    """Review ronde 2, B: een segfault (exitcode -11) zonder vastgelegde voortgang valt
    terug naar VBR zonder lookahead; er gaat niets verloren."""
    knobs["gpu_lookahead_aenc"] = True
    database, configured, job_id = _gpu_job(tmp_path)
    seen: list[list[str]] = []

    async def crash(_db: Any, job: int, arguments: list[str], *_a: Any, **_k: Any) -> bool:
        seen.append(list(arguments))
        uitvoerder.LAST_PROCESS_FAILURE[job] = {"tool": "ffmpeg", "returncode": -11,
                                                "lines": []}
        return False

    monkeypatch.setattr(uitvoerder, "_run_process", crash)
    assert not await uitvoerder.run_job(database, configured, job_id,
                                        storage_validator=lambda: None)
    encodes = [a for a in seen if "av1_qsv" in a]
    assert "-look_ahead_depth" in encodes[0]
    assert len(encodes) >= 2 and all("-look_ahead_depth" not in a for a in encodes[1:])
    assert "met lookahead afgekeurd (encoderproces faalde (ffmpeg, exitcode -11)" in _logs(
        database, job_id)


def test_poort_stopt_bij_afbreken_tijdens_noodstop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review ronde 2, C: afbreken geldt ook terwijl de noodstop de poort bevriest."""
    database, _configured, job_id = _gpu_job(tmp_path)
    record = _fake_ffprobe(tmp_path / "bin", monkeypatch, 60)
    monkeypatch.setattr(uitvoerder.noodstop, "active", lambda: True)

    async def scenario() -> None:
        gate = asyncio.ensure_future(uitvoerder.lookahead_gate(
            database, job_id, Path("bron.mkv"), Path("uit.mkv"), 600, 1))
        for _ in range(100):
            await asyncio.sleep(0.1)
            if record.exists():
                break
        await asyncio.sleep(1.5)  # bevroren
        database.execute("UPDATE job SET afbreken_gevraagd=1 WHERE id=?", (job_id,))
        started = time.monotonic()
        with pytest.raises(uitvoerder.JobAborted):
            await gate
        assert time.monotonic() - started < 10
        await asyncio.sleep(0.2)
        assert not _alive(json.loads(record.read_text())[0])

    asyncio.run(scenario())


def test_poort_draait_met_lage_cpu_en_io_voorrang(tmp_path: Path,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    """Releasereview 1.3.7: de poort decodeert de hele bron; zelfde lage voorrang als de encode
    en VMAF (nice 10 + ionice c2 n7), na de CPU-afbakening."""
    database, _c, job_id = _gpu_job(tmp_path)
    seen: list[tuple[str, ...]] = []

    async def fake_exec(*argv: str, **_k: Any) -> Any:
        seen.append(argv)
        raise RuntimeError("stop")

    monkeypatch.setattr(uitvoerder.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(uitvoerder.asyncio, "create_subprocess_exec", fake_exec)
    with pytest.raises(RuntimeError):
        _gate(database, job_id, Path("b.mkv"), Path("u.mkv"), 600)
    argv = list(seen[0])
    start = argv.index("ffprobe")
    assert argv[start - 8:start] == ["nice", "-n", "10", "ionice", "-c", "2", "-n", "7"], argv

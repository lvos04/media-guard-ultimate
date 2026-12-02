"""Gebruikersrapport 1.3.5: lookahead echt in het av1_qsv-commando (variant A) en de
varianten B (adaptieve I/B), C (GOP) en D (LA_ICQ) apart instelbaar, VBR als standaard.
Lokaal geen Arc: dit toetst de commandoregel, niet de beeldkwaliteit (NAS-meting nodig)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import pad
from test_gpu_hdr10 import _naar_gpu
from test_uitvoerder import _case

from app import afstelling, uitvoerder
from app.media import commandos, gpuvarianten
from app.media.beslissen import STANDAARD, beslis
from app.media.probe import probe
from app.mediaguard.policy import MediaGuardPolicy, to_profile_inst

KNOBS = ("gpu_lookahead", "gpu_lookahead_diepte", "gpu_adaptief_ib", "gpu_gop",
         "gpu_ratemodus", "gpu_global_quality")


@pytest.fixture
def knobs() -> Iterator[dict[str, Any]]:
    yield afstelling._CACHE
    for key in KNOBS:
        afstelling._CACHE.pop(key, None)
    commandos._LOOKAHEAD_STATE.clear()


def _inst() -> dict[str, Any]:
    policy = MediaGuardPolicy.model_validate({"encoder": "auto"})
    return {**STANDAARD, **to_profile_inst(policy, gpu_lane_available=True),
            "drempel_1080": 500, "drempel_720": 300}


def _cmd(info: dict[str, Any] | None = None, **kwargs: Any) -> list[str]:
    info = info or probe(pad("sdr-meertalig.mkv"))
    assert info is not None
    lp = next(v for v in gpuvarianten.VARIANTEN if v["id"] == "qsv_va_lp_p010")
    return commandos.encode_gpu(info, beslis(info, _inst()), _inst(), "in.mkv", "uit.mkv",
                                variant=lp, **kwargs)


def _value(cmd: list[str], flag: str) -> str:
    return cmd[cmd.index(flag) + 1]


def test_standaard_vbr_met_lookahead_40_en_zonder_b_c_d(knobs: dict[str, Any]) -> None:
    cmd = _cmd()
    assert _value(cmd, "-extbrc") == "1" and _value(cmd, "-look_ahead_depth") == "40"
    assert cmd.index("-extbrc") < cmd.index("-look_ahead_depth")
    assert "-b:v" in cmd and "-maxrate" in cmd and "-global_quality" not in cmd
    assert _value(cmd, "-low_power") == "1" and "-preset" in cmd
    for flag in ("-adaptive_i", "-adaptive_b", "-b_strategy", "-g"):
        assert flag not in cmd
    assert cmd[-1] == "uit.mkv"


def test_lookahead_uit_of_diepte_100(knobs: dict[str, Any]) -> None:
    knobs["gpu_lookahead"] = False
    assert "-look_ahead_depth" not in _cmd() and "-extbrc" not in _cmd()
    knobs["gpu_lookahead"] = True
    afstelling._CACHE["gpu_lookahead_diepte"] = afstelling._coerce(
        afstelling.BY_KEY["gpu_lookahead_diepte"], 250)
    cmd = _cmd()
    assert _value(cmd, "-look_ahead_depth") == "100"  # begrensd op 100
    import re

    frames = int(re.search(r"extra_hw_frames=(\d+)", " ".join(cmd)).group(1))  # type: ignore[union-attr]
    assert frames >= 108
    uhd = {**probe(pad("sdr-meertalig.mkv")), "height": 2160, "width": 3840}  # type: ignore[dict-item]
    assert _value(_cmd(uhd), "-look_ahead_depth") == "50"  # 4K: de helft


def test_varianten_b_c_d_elk_apart(knobs: dict[str, Any]) -> None:
    knobs["gpu_adaptief_ib"] = True
    cmd = _cmd()
    assert (_value(cmd, "-adaptive_i"), _value(cmd, "-adaptive_b"),
            _value(cmd, "-b_strategy")) == ("1", "1", "1")
    assert "-g" not in cmd
    knobs["gpu_adaptief_ib"] = False
    knobs["gpu_gop"] = 240
    cmd = _cmd()
    assert _value(cmd, "-g") == "240" and "-adaptive_i" not in cmd
    knobs["gpu_gop"] = 0
    knobs["gpu_ratemodus"] = "la_icq"
    knobs["gpu_global_quality"] = 21
    cmd = _cmd()
    assert _value(cmd, "-global_quality") == "21" and "-b:v" not in cmd
    # met -maxrate valt av1_qsv terug op CQP (vaste QP): daarom geen plafond bij LA_ICQ
    assert "-maxrate" not in cmd and "-bufsize" not in cmd and _value(cmd, "-extbrc") == "1"
    assert _cmd(rate_factor=1.5) == cmd
    # weigert de driver de lookahead bij VBR, dan blijft hij bij LA_ICQ beschikbaar
    knobs["gpu_ratemodus"] = "vbr"
    commandos.mark_lookahead_broken()
    assert not commandos.lookahead_enabled()
    knobs["gpu_ratemodus"] = "la_icq"
    assert commandos.lookahead_enabled() and "-look_ahead_depth" in _cmd()
    with pytest.raises(ValueError):
        afstelling._coerce(afstelling.BY_KEY["gpu_ratemodus"], "cqp")


def test_vaapi_krijgt_geen_qsv_vlaggen(knobs: dict[str, Any]) -> None:
    knobs.update({"gpu_adaptief_ib": True, "gpu_gop": 240, "gpu_ratemodus": "la_icq"})
    info = probe(pad("sdr-meertalig.mkv"))
    assert info is not None
    vaapi = next(v for v in gpuvarianten.VARIANTEN if gpuvarianten.is_vaapi(v))
    cmd = commandos.encode_gpu(info, beslis(info, _inst()), _inst(), "in.mkv", "uit.mkv",
                               variant=vaapi)
    for flag in ("-adaptive_i", "-g", "-global_quality", "-look_ahead_depth"):
        assert flag not in cmd
    assert "-b:v" in cmd


@pytest.mark.asyncio
async def test_mislukte_gpu_encode_zet_de_lookahead_niet_stil_uit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, knobs: dict[str, Any],
) -> None:
    """Rapport 1.3.5: lookahead stond aan maar ontbrak in het commando. Oorzaak: elke
    mislukte GPU-encode (vastloper, bronfout) zette hem voor de hele sessie uit."""
    database, configured, _source, job_id = _case(tmp_path, "sdr-meertalig.mkv")
    _naar_gpu(database, job_id)
    database.execute(
        "UPDATE besluit SET payload=json_set(payload,'$.herstel_hdr_na',json('false')) "
        "WHERE id=(SELECT besluit_id FROM job WHERE id=?)", (job_id,))
    seen: list[list[str]] = []

    async def failing(_db: Any, _job: int, arguments: list[str], *_a: Any, **_k: Any) -> bool:
        seen.append(list(arguments))
        return False

    monkeypatch.setattr(uitvoerder, "_run_process", failing)
    assert not await uitvoerder.run_job(database, configured, job_id,
                                        storage_validator=lambda: None)
    encodes = [a for a in seen if "av1_qsv" in a]
    assert encodes and "-look_ahead_depth" in encodes[0]
    assert any("-look_ahead_depth" not in a for a in encodes)  # wel één poging zonder
    assert commandos.lookahead_enabled(), json.dumps(encodes[0])


def test_gpu_plekkenmeting_gebruikt_de_echte_opbouw(tmp_path: Path,
                                                    knobs: dict[str, Any]) -> None:
    """Bug 7: de proef bouwt het commando met encode_gpu (lp-variant, lookahead, matroska
    naar een echt bestand) in plaats van een eigen regel naar '-f null'."""
    from app import gpubench

    clip = tmp_path / "bron.mkv"
    assert gpubench.make_clip(clip) is None
    lp = next(v for v in gpuvarianten.VARIANTEN if v["id"] == "qsv_va_lp_p010")
    make = gpubench.bench_commands(clip, tmp_path, lp, "/dev/dri/renderD128", lookahead=True)
    command, target = make(1)
    assert target == tmp_path / "proef-1.mkv" and command[-1] == str(target)
    assert command[-3:-1] == ["-f", "matroska"] and "null" not in command
    assert _value(command, "-c:v") == "av1_qsv" and _value(command, "-low_power") == "1"
    assert _value(command, "-look_ahead_depth") == "40" and "-b:v" in command
    assert make(0)[1] != target  # elk parallel proces een eigen uitvoer


def test_gpu_plekken_alleen_bij_volledig_gelukte_meting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from datetime import UTC, datetime, timedelta

    from test_planner import _planner_case

    from app import gpubench

    database, configured, _ids = _planner_case(tmp_path)

    async def partial(_make: Any, count: int) -> dict[str, Any]:
        if count == 4:
            return {"plekken": 4, "ok": False, "fout": "Nothing was written into output file"}
        return {"plekken": count, "ok": True, "fps": 100.0 * count, "seconden": 4.0}

    monkeypatch.setattr(gpubench, "_run_parallel", partial)
    result = asyncio.run(gpubench.run(database, configured, configured=4, ffmpeg_version="8.1"))
    assert result["beste"] is None and "ingestelde aantal blijft" in result["uitleg_nl"]
    assert "Nothing was written" in result["uitleg_nl"]
    assert gpubench.lane_cap(database, 4) == 4  # niets veranderd
    # mislukt: na een dag opnieuw meten, niet eerder
    assert not gpubench.due(database, configured, True, False, "8.1")
    state = gpubench.load(database) or {}
    state["gemeten_op"] = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    gpubench._save(database, state)
    assert gpubench.due(database, configured, True, False, "8.1")
    # een meting van vóór 1.3.6 (andere opbouw) wordt ook opnieuw gedaan
    state.update({"beste": 2, "vingerafdruk": state["vingerafdruk"].replace(
        gpubench.BENCH_BUILD, "oud")})
    gpubench._save(database, state)
    assert gpubench.due(database, configured, True, False, "8.1")


def test_ondergrens_is_eenduidig_en_toont_wat_echt_geldt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rapport 1.3.5: VMAF 87,6 goedgekeurd bij 'doel 95' en 'standaard 93'. De keuring is
    alleen ``vmaf_minimum``; de melding noemt de geldende waarde en waar die vandaan komt."""
    monkeypatch.delenv("MG_VMAF_MIN", raising=False)
    afstelling._CACHE["vmaf_minimum"] = 80.0
    try:
        quality = {"metric": "vmaf", "score": 87.6, "minimum": 86.0}
        assert uitvoerder.quality_rejection(quality) is None  # 87,6 ≥ 80: goed, niet op 95
        low = uitvoerder.quality_rejection({**quality, "score": 79.0})
        assert low is not None and "ondergrens 80,0 (ingesteld; standaard 93,0)" in low
        item = next(i for i in afstelling.view()["items"] if i["sleutel"] == "vmaf_minimum")
        assert (item["waarde"], item["bron"]) == (80.0, "ingesteld")
        doel = next(i for i in afstelling.view()["items"] if i["sleutel"] == "vmaf_doel")
        assert "geen keuring" in doel["uitleg_nl"]
    finally:
        afstelling._CACHE.pop("vmaf_minimum", None)
    monkeypatch.setenv("MG_VMAF_MIN", "85")
    assert afstelling.explain("vmaf_minimum") == "85,0 (omgeving; standaard 93,0)"
    monkeypatch.delenv("MG_VMAF_MIN")
    assert afstelling.explain("vmaf_minimum") == "93,0 (standaard)"

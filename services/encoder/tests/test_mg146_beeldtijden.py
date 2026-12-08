"""MG-146: beeldtijdcontrole met bronmeldingen en terugval zonder hervatpunten (echte ffmpeg)."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from test_uitvoerder import _case

from app import hervatpunten, uitvoerder
from app.hervatpunten import Segmentfout, _beeldtijden


def _bron_met_decodeerfouten(tmp: Path) -> Path:
    """MPEG-4 met B-beelden, geknoeid in het midden: ffprobe meldt fouten maar eindigt met 0."""
    schoon = tmp / "schoon.mkv"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=160x90:rate=24", "-t", "6", "-c:v", "mpeg4", "-bf", "2",
                    "-f", "mpegts", str(schoon.with_suffix(".ts"))], check=True, timeout=60)
    data = bytearray(schoon.with_suffix(".ts").read_bytes())
    for i in range(len(data) // 2, len(data) // 2 + 4000, 7):
        data[i] ^= 0xFF
    kapot = tmp / "kapot.ts"
    kapot.write_bytes(data)
    return kapot


def test_bronmeldingen_breken_de_controle_niet_maar_eigen_uitvoer_blijft_streng(tmp_path):
    kapot = _bron_met_decodeerfouten(tmp_path)
    streng = subprocess.run(["ffprobe", "-v", "error", "-threads", "1", "-select_streams", "v:0",
                             "-show_frames", "-of", "compact", str(kapot)],
                            capture_output=True, text=True)
    assert streng.returncode == 0 and streng.stderr.strip(), "fixture moet decodeermeldingen geven"
    with pytest.raises(Segmentfout, match="konden niet worden gecontroleerd"):
        _beeldtijden(kapot, [])
    try:
        tijden = _beeldtijden(kapot, [], bron=True)
    except Segmentfout as exc:  # tijdstempels van een geknoeid bestand mogen niet oplopen
        assert "meetbare beeldtijd" in str(exc)
    else:
        assert len(tijden) > 10


def test_segmentfout_valt_eenmalig_terug_op_gewone_encode(tmp_path):
    db, settings, source, job = _case(tmp_path)
    cache = settings.cache_root / str(job)
    aantal = {"hervat": 0}

    async def kapot_hervat(args, *rest):
        aantal["hervat"] += 1
        (cache / hervatpunten.MAP).mkdir(parents=True, exist_ok=True)
        raise Segmentfout("De laatste beeldtijden konden niet worden gecontroleerd")

    with patch.object(hervatpunten, "encode", kapot_hervat):
        assert asyncio.run(uitvoerder.run_job(db, settings, job, storage_validator=lambda: None))
    assert aantal["hervat"] == 1
    assert db.fetch_one("SELECT geslaagd FROM verificatie WHERE job_id=?", (job,))[0] == 1
    logs = [r[0] for r in db.fetch_all("SELECT tekst FROM logregel WHERE job_id=?", (job,))]
    assert any("zonder hervatpunten" in t for t in logs)
    assert db.fetch_one("SELECT foutsoort FROM job WHERE id=?", (job,))[0] != "Hervatfout"

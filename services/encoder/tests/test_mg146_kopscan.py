"""MG-146: snelle kopscan van de interleavecontrole op gesynthetiseerde MKV's (echte ffmpeg)."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from app import verificatie

# Beeld ~12 Mbit/s zodat 32 MiB al snel gelezen is; 600 s film met 100 kbit/s ruis als geluid.
LENGTE = 300


def _maak(tmp: Path, naam: str, voorloop: float) -> Path:
    """MKV met geluid dat ``voorloop`` s vóór het beeld staat (0 = netjes afgewisseld)."""
    beeld, geluid = tmp / "b.mkv", tmp / "a.mka"
    if not beeld.exists():
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                        f"testsrc2=size=1280x720:rate=24:duration={LENGTE}", "-c:v", "mpeg4",
                        "-b:v", "6M", "-g", "24", str(beeld)], check=True, timeout=600)
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                        f"sine=d={LENGTE}", "-c:a", "aac", "-b:a", "96k", str(geluid)],
                       check=True, timeout=120)
    uit = tmp / f"{naam}.mkv"
    if voorloop == 0:
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(beeld), "-i",
                        str(geluid), "-map", "0", "-map", "1", "-c", "copy", str(uit)],
                       check=True, timeout=300)
    else:
        # De 1.4.2-fout: geluid met een bijlage (die achterligt) uit één invoer, beeld uit een
        # andere. De muxer leest het geluid dan eerst helemaal door: voorloop = hele speelduur.
        font = tmp / "f.ttf"
        font.write_text("x")
        met_bijlage = tmp / "a2.mka"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(geluid), "-attach",
                        str(font), "-metadata:s:t", "mimetype=application/x-truetype-font",
                        "-c", "copy", str(met_bijlage)], check=True, timeout=120)
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(beeld), "-i",
                        str(met_bijlage), "-map", "0:v", "-map", "1:a", "-map", "1:t", "-c",
                        "copy", str(uit)], check=True, timeout=300)
    return uit


@pytest.fixture(scope="module")
def bestanden(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    tmp = tmp_path_factory.mktemp("kop")
    return {"goed": _maak(tmp, "goed", 0), "gat": _maak(tmp, "gat", 1)}


def test_goed_bestand_is_snel_en_gelijk_aan_volledige_controle(bestanden):
    begin = time.monotonic()
    snel = verificatie.controleer_interleaving(bestanden["goed"], None, 60, kop=True)
    duur = time.monotonic() - begin
    volledig = verificatie.controleer_interleaving(bestanden["goed"], None, 60)
    assert snel.passed and volledig.passed and snel.max_voorsprong <= 1.0
    assert abs(snel.max_voorsprong - volledig.max_voorsprong) <= 1.0
    assert duur < 2.0, duur


def test_groot_gat_wordt_aan_de_kop_gevonden_met_juiste_ernst(bestanden):
    snel = verificatie.controleer_interleaving(bestanden["gat"], None, 60, kop=True)
    volledig = verificatie.controleer_interleaving(bestanden["gat"], None, 60)
    assert snel.status == verificatie.AFGEKEURD and volledig.status == verificatie.AFGEKEURD
    assert snel.max_voorsprong > 30
    assert snel.max_voorsprong <= volledig.max_voorsprong + 1


def test_kopscan_leest_niet_het_hele_bestand(bestanden, monkeypatch):
    gelezen = []
    echt = verificatie._pakketten_op_schijf

    def tel(*a, **k):
        for p in echt(*a, **k):
            gelezen.append(p[0])
            yield p

    monkeypatch.setattr(verificatie, "_pakketten_op_schijf", tel)
    verificatie.controleer_interleaving(bestanden["goed"], None, 60, kop=True)
    assert gelezen and max(p for p in gelezen if p is not None) < 40 << 20 < (
        bestanden["goed"].stat().st_size)


def _ac3_bron(tmp: Path, lengte: int) -> tuple[Path, Path]:
    beeld, geluid = tmp / "b.mkv", tmp / "a.ac3"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                    f"testsrc2=size=320x180:rate=24:duration={lengte}", "-c:v", "mpeg4",
                    "-b:v", "300k", "-g", "24", str(beeld)], check=True, timeout=600)
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                    f"sine=d={lengte}", "-c:a", "ac3", "-b:a", "640k", str(geluid)],
                   check=True, timeout=300)
    return beeld, geluid


def _kapot_mux(tmp: Path, lengte: int) -> Path:
    """1.4.2-mux: geluid met bijlage eerst helemaal gelezen, dan pas beeld (AC3 640k)."""
    beeld, geluid = _ac3_bron(tmp, lengte)
    font = tmp / "f.ttf"
    font.write_text("x")
    met = tmp / "a2.mka"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(geluid), "-attach",
                    str(font), "-metadata:s:t", "mimetype=application/x-truetype-font",
                    "-c", "copy", str(met)], check=True, timeout=120)
    uit = tmp / "kapot.mkv"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(beeld), "-i", str(met),
                    "-map", "0:v", "-map", "1:a", "-map", "1:t", "-c", "copy", str(uit)],
                   check=True, timeout=300)
    return uit


def test_ac3_met_beeldpakket_vooraan_wordt_door_kop_en_volledig_afgekeurd(tmp_path):
    """B1: 600 s AC3 640k = ~48 MB geluid na het eerste beeldpakket (> 32 MiB)."""
    uit = _kapot_mux(tmp_path, 600)
    assert uit.stat().st_size > 40 << 20
    for kop in (True, False):
        uitslag = verificatie.controleer_interleaving(uit, None, 120, kop=kop)
        assert uitslag.status == verificatie.AFGEKEURD, (kop, uitslag)
        assert uitslag.max_voorsprong > 30, (kop, uitslag)


def test_gat_van_zes_seconden_wordt_door_kop_en_volledig_afgekeurd(tmp_path):
    uit = _kapot_mux(tmp_path, 17)  # de muxer buffert ~10 s: gat ~7 s
    for kop in (True, False):
        uitslag = verificatie.controleer_interleaving(uit, None, 120, kop=kop)
        assert uitslag.status == verificatie.AFGEKEURD, (kop, uitslag)
        assert 5 < uitslag.max_voorsprong < 9, (kop, uitslag)

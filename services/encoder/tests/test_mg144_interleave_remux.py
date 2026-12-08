"""MG-144: een niet-geïnterleaved AV1-MKV (indeling van 1.4.2 / hervatpunten 1.3.5–1.3.8)
verliesloos opnieuw muxen in de stagingmap, met volledige verificatie. De bibliotheek blijft
onaangeroerd: vervangen doet alleen core met een vervangingstransactie (quarantaine)."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from mg_helpers import HEADERS
from test_mg143_interleave_hls import _hls_eerste_segment

from app import noodstop, verificatie
from app.mediaguard import interleave

DUUR = 32
B = "/api/mediaguard/v1"

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or "libsvtav1" not in subprocess.run(
        ["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout,
    reason="ffmpeg met libsvtav1 ontbreekt")


def _ff(*args: str) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-y", *args],
                   check=True, timeout=300)


@pytest.fixture(scope="module")
def bronnen(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """AV1 met twee geluidssporen (nld/eng), twee ondertitels, een bijlage, hoofdstukken en
    een begintijd van 1 s; daarna kapot gemuxt zoals 1.4.2 (al het overige uit één invoer)."""
    m = tmp_path_factory.mktemp("mg144")
    (m / "a.srt").write_text("1\n00:00:01,000 --> 00:00:03,000\nRegel een\n\n"
                             "2\n00:00:12,000 --> 00:00:13,000\nRegel twee\n\n")
    (m / "b.srt").write_text("1\n00:00:25,000 --> 00:00:26,000\nGeforceerd\n\n")
    (m / "meta.txt").write_text(";FFMETADATA1\ntitle=Proeftitel\n[CHAPTER]\nTIMEBASE=1/1000\n"
                                "START=0\nEND=16000\ntitle=Deel 1\n[CHAPTER]\nTIMEBASE=1/1000\n"
                                "START=16000\nEND=32000\ntitle=Deel 2\n")
    (m / "font.ttf").write_bytes(b"\x00\x01\x00\x00" + bytes(2048))
    _ff("-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=24000/1001:duration={DUUR}",
        "-c:v", "libsvtav1", "-preset", "12", "-crf", "50", "-g", "120", "-pix_fmt", "yuv420p",
        str(m / "v.mkv"))
    goed = m / "goed.mkv"
    _ff("-i", str(m / "v.mkv"),
        "-f", "lavfi", "-i", f"sine=f=440:duration={DUUR}:sample_rate=48000",
        "-f", "lavfi", "-i", f"sine=f=660:duration={DUUR}:sample_rate=48000",
        "-i", str(m / "a.srt"), "-i", str(m / "b.srt"), "-i", str(m / "meta.txt"),
        "-map", "0:v", "-map", "1:a", "-map", "2:a", "-map", "3:s", "-map", "4:s",
        "-map_metadata", "5", "-map_chapters", "5",
        "-attach", str(m / "font.ttf"), "-metadata:s:t", "mimetype=application/x-truetype-font",
        "-c:v", "copy", "-c:a:0", "aac", "-c:a:1", "ac3", "-c:s", "srt",
        "-metadata:s:a:0", "language=nld", "-metadata:s:a:1", "language=eng",
        "-disposition:s:1", "forced", "-output_ts_offset", "1.0", str(goed))
    kapot = m / "kapot.mkv"
    _ff("-i", str(goed), "-i", str(goed), "-map", "0:v:0", "-map", "1:a", "-map", "1:s",
        "-map", "1:t?", "-c", "copy", "-map_metadata", "1", "-map_chapters", "1",
        "-max_muxing_queue_size", "9999", "-reserve_index_space", "500k", "-cues_to_front", "1",
        "-f", "matroska", str(kapot))
    return {"map": m, "kapot": kapot}


def _in_bibliotheek(settings: Any, bron: Path, naam: str = "Show - S01E01.mkv") -> Path:
    doel = settings.media_roots[0] / "Show" / naam
    doel.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(bron, doel)
    return doel


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _meta(p: Path) -> dict[str, Any]:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_chapters",
                          "-show_format", "-of", "json", str(p)],
                         capture_output=True, text=True, check=True).stdout
    data = json.loads(out)
    return {"start": data["format"].get("start_time"),
            "titel": (data["format"].get("tags") or {}).get("title"),
            "hoofdstukken": [c["tags"]["title"] for c in data["chapters"]],
            "sporen": [(s["codec_type"], s["codec_name"], (s.get("tags") or {}).get("language"),
                        (s.get("disposition") or {}).get("forced")) for s in data["streams"]]}


def test_kapot_bestand_remux_verliesloos_en_hls_hersteld(mg_client, bronnen):  # type: ignore[no-untyped-def]
    client, _db, settings = mg_client
    pad = _in_bibliotheek(settings, bronnen["kapot"])
    voor_sha = _sha(pad)
    r = client.post(f"{B}/interleave/check", headers=HEADERS, json={"path": str(pad)})
    assert r.status_code == 200, r.text
    check = r.json()
    assert check["status"] == "afwijkend" and check["max_offset_s"] > 10, check
    # zo ziet Emby het: het eerste segment bevat (bijna) al het geluid
    assert _hls_eerste_segment(pad, bronnen["map"])["a"] > 10

    r = client.post(f"{B}/interleave/remux", headers=HEADERS, json={
        "path": str(pad), "size": check["size"], "mtime_ns": check["mtime_ns"]})
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["uitkomst"] == "goedgekeurd", res
    staged = Path(res["staged_path"])
    assert staged.parent.parent == settings.effective_staging_root
    assert staged.parent.name.startswith(interleave.STAGING_PREFIX)
    assert res["max_offset_s"] <= 1.0 and res["staged_size"] == staged.stat().st_size
    # de bibliotheek is niet aangeraakt
    assert _sha(pad) == voor_sha
    # verliesloos: elk pakket (data, dts, pts, duur) gelijk; metadata gelijk
    assert interleave.pakketvingerafdruk(pad, 300) == interleave.pakketvingerafdruk(staged, 300)
    assert _meta(pad) == _meta(staged)
    spoel = verificatie.controleer_spoelbaarheid(staged, DUUR, 120)
    assert spoel.passed and spoel.cues == "voorin", spoel.toelichting
    seg = _hls_eerste_segment(staged, bronnen["map"])
    assert 2.0 <= seg["v"] <= 5.0 and 2.0 <= seg["a"] <= 5.0, seg

    # opruimen: alleen de eigen stagingmap
    r = client.post(f"{B}/interleave/discard", headers=HEADERS, json={"path": str(staged)})
    assert r.status_code == 200 and not staged.parent.exists()


def test_weigeringen_en_noodstop(mg_client, bronnen, monkeypatch):  # type: ignore[no-untyped-def]
    client, _db, settings = mg_client
    pad = _in_bibliotheek(settings, bronnen["kapot"])
    st = pad.stat()
    body = {"path": str(pad), "size": st.st_size, "mtime_ns": st.st_mtime_ns}
    # gewijzigd sinds de controle
    r = client.post(f"{B}/interleave/remux", headers=HEADERS, json={**body, "size": 1})
    assert r.status_code == 409
    # geen MKV
    mp4 = settings.media_roots[0] / "Show" / "x.mp4"
    mp4.write_bytes(b"x")
    r = client.post(f"{B}/interleave/remux", headers=HEADERS, json={
        "path": str(mp4), "size": 1, "mtime_ns": mp4.stat().st_mtime_ns})
    assert r.status_code == 422
    # buiten de mediaroots
    r = client.post(f"{B}/interleave/check", headers=HEADERS,
                    json={"path": str(bronnen["kapot"])})
    assert r.status_code in (403, 404) or r.json()["status"] == "ontbrekend"
    # ontbrekend bestand
    r = client.post(f"{B}/interleave/check", headers=HEADERS,
                    json={"path": str(settings.media_roots[0] / "weg.mkv")})
    assert r.status_code == 200 and r.json()["status"] == "ontbrekend"
    # noodstop
    monkeypatch.setattr(noodstop, "active", lambda: True)
    r = client.post(f"{B}/interleave/remux", headers=HEADERS, json=body)
    assert r.status_code == 409 and "Noodstop" in r.text
    # opruimen buiten de stagingroot wordt geweigerd
    vreemd = settings.media_roots[0] / "interleave-x" / "a.mkv"
    vreemd.parent.mkdir()
    vreemd.write_bytes(b"x")
    r = client.post(f"{B}/interleave/discard", headers=HEADERS, json={"path": str(vreemd)})
    assert r.status_code == 403 and vreemd.exists()


def test_afwijkende_remux_wordt_afgekeurd_en_opgeruimd(mg_client, bronnen, monkeypatch):  # type: ignore[no-untyped-def]
    client, _db, settings = mg_client
    pad = _in_bibliotheek(settings, bronnen["kapot"])
    voor_sha = _sha(pad)
    echte = interleave.remux_opdracht

    def zonder_tweede_geluidsspoor(bron: Path, doel: Path, streams: list[dict[str, Any]]
                                   ) -> list[str]:
        cmd = echte(bron, doel, streams)
        i = cmd.index("2:2")  # -map van het tweede geluidsspoor weg
        return cmd[:i - 1] + cmd[i + 1:]

    monkeypatch.setattr(interleave, "remux_opdracht", zonder_tweede_geluidsspoor)
    st = pad.stat()
    r = client.post(f"{B}/interleave/remux", headers=HEADERS, json={
        "path": str(pad), "size": st.st_size, "mtime_ns": st.st_mtime_ns})
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["uitkomst"] == "afgekeurd" and "sporen wijken af" in res["toelichting"], res
    assert "staged_path" not in res
    assert not list(settings.effective_staging_root.glob(f"{interleave.STAGING_PREFIX}*"))
    assert _sha(pad) == voor_sha


def _data(taal: str = "nld", forced: int = 0, titel: str = "Deel 1") -> dict[str, Any]:
    return {"streams": [{"codec_type": "video", "codec_name": "av1"},
                        {"codec_type": "audio", "codec_name": "aac",
                         "tags": {"language": taal},
                         "disposition": {"default": 1, "forced": forced}}],
            "chapters": [{"tags": {"title": titel}}], "format": {"duration": "10.0"}}


def test_pariteit_keurt_afwijkende_spoormetadata_en_hdr_af(monkeypatch):  # type: ignore[no-untyped-def]
    hdr = {"is_hdr10": True, "mastering_display": "m", "content_light": "c", "kleur": None}
    uit: dict[str, Any] = {"bron": _data(), "doel": _data(), "hdr": dict(hdr)}
    monkeypatch.setattr(interleave, "_sporen", lambda p: uit[p.name])
    monkeypatch.setattr(interleave, "probe", lambda p: uit["hdr" if p == "bron" else "hdr_doel"])
    monkeypatch.setattr(interleave, "kleur_gelijk", lambda a, b: (True, ""))
    monkeypatch.setattr(interleave, "mediainfo_kleur", lambda p: None)
    uit["hdr_doel"] = dict(hdr)
    assert interleave._pariteit(Path("bron"), Path("doel")) is None
    for afwijking, woord in ((_data(taal="eng"), "taal"), (_data(forced=1), "forced"),
                             (_data(titel="Ander"), "hoofdstukken")):
        uit["doel"] = afwijking
        assert woord in str(interleave._pariteit(Path("bron"), Path("doel")))
    uit["doel"] = _data()
    uit["hdr_doel"] = {**hdr, "is_hdr10": False, "mastering_display": None}
    assert "wijkt af" in str(interleave._pariteit(Path("bron"), Path("doel")))


def test_bron_zonder_keyframes_wordt_eerlijk_beperkt_goedgekeurd(mg_client, bronnen, tmp_path):  # type: ignore[no-untyped-def]
    client, _db, settings = mg_client
    bron = tmp_path / "enkel.mkv"
    _ff("-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=24000/1001:duration={DUUR}",
        "-c:v", "libsvtav1", "-preset", "12", "-crf", "50", "-g", "100000", "-pix_fmt", "yuv420p",
        str(bron))
    pad = _in_bibliotheek(settings, bron, "Show - S01E02.mkv")
    st = pad.stat()
    r = client.post(f"{B}/interleave/remux", headers=HEADERS, json={
        "path": str(pad), "size": st.st_size, "mtime_ns": st.st_mtime_ns})
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["uitkomst"] == "goedgekeurd" and res["spoelbaarheid_beperkt"] is True, res

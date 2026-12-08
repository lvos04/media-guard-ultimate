"""MG-146: scanvolgorde, ernst-sortering en race-vrij herstel tijdens een lopende scan."""

from __future__ import annotations

from test_mg144_interleave_herstel import _draai, _per_pad, fx  # noqa: F401

from mediaguard.encoding import interleave as il


async def test_scanvolgorde_eigen_encodes_eerst_dan_kleine_bibliotheekbestanden(ctx, fx):  # noqa: F811
    nep, kapot, heel, h264 = fx
    il.bijwerken_kandidaten(ctx)
    # een groot (4K-remux) en een klein bibliotheekbestand zonder eigen encode
    for pid, naam, size in ((90, "Groot.mkv", 40 << 30), (91, "Klein.mkv", 1 << 30)):
        pad = kapot.parent / naam
        pad.write_bytes(b"x")
        ctx.db.execute(
            "INSERT INTO lib_files(instance_id,kind,provider_id,owner_provider_id,path,size,"
            "media_info_json,synced_at) VALUES ('sonarr-series','episode',?,5,?,?,"
            "'{\"videoCodec\": \"AV1\"}','t')", (pid, str(pad), size))
    il.bijwerken_kandidaten(ctx)
    pad_van = {r["id"]: r["pad"]
               for r in ctx.db.fetch_dicts("SELECT id,pad FROM interleave_checks")}
    volgorde = [pad_van[r["id"]].rsplit("/", 1)[1] for r in il.scanvolgorde(ctx)]
    assert volgorde[0] == "Show - S01E01.mkv"  # eigen encode (hervatpunten) voorop
    assert volgorde.index("Klein.mkv") < volgorde.index("Groot.mkv")


async def test_afwijkend_gesorteerd_op_ernst_en_ernstlabel(client, ctx, fx):  # noqa: F811
    nep, kapot, heel, h264 = fx
    il.bijwerken_kandidaten(ctx)
    ctx.db.execute("UPDATE interleave_checks SET status='afwijkend', max_offset_s=6.0 "
                   "WHERE pad=?", (str(heel),))
    ctx.db.execute("UPDATE interleave_checks SET status='afwijkend', max_offset_s=1412.5 "
                   "WHERE pad=?", (str(kapot),))
    items = client.get("/api/v1/encoding/interleave").json()["items"]
    assert [(i["pad"], i["ernst"]) for i in items] == [
        (str(kapot), "ernstig"), (str(heel), "licht")]


async def test_herstel_tijdens_scan_en_scan_overschrijft_vers_herstelde_rij_niet(
        client, ctx, fx, monkeypatch):  # noqa: F811
    nep, kapot, heel, h264 = fx
    il.bijwerken_kandidaten(ctx)
    rid = _per_pad(ctx)[str(kapot)]["id"]
    oorspronkelijk = nep.interleave_check

    async def trage_check(path):
        uitslag = await oorspronkelijk(path)
        if path == str(kapot):
            # tijdens het lezen wordt het bestand hersteld (ander proces/job)
            ctx.db.execute("UPDATE interleave_checks SET status='ok', herstel_status="
                           "'hersteld', max_offset_s=0.0, bijgewerkt_op='9999' WHERE id=?",
                           (rid,))
        return uitslag

    nep.interleave_check = trage_check
    client.post("/api/v1/encoding/interleave/scan")
    await _draai(ctx)
    rij = _per_pad(ctx)[str(kapot)]
    assert (rij["status"], rij["herstel_status"]) == ("ok", "hersteld")  # niet teruggedraaid


async def test_herstelknop_werkt_tijdens_lopende_scan(client, ctx, fx):  # noqa: F811
    nep, kapot, heel, h264 = fx
    client.post("/api/v1/encoding/interleave/scan")
    await _draai(ctx)
    assert client.post("/api/v1/encoding/interleave/scan").status_code == 200  # scan staat aan
    assert client.get("/api/v1/encoding/interleave").json()["scan"]["active"] is True
    rid = _per_pad(ctx)[str(kapot)]["id"]
    r = client.post(f"/api/v1/encoding/interleave/{rid}/repair")
    assert r.status_code == 200 and r.json()["gemarkeerd"] == 1, r.text
    assert client.post("/api/v1/encoding/interleave/repair-all").status_code in (200, 409)
    ov = client.get("/api/v1/encoding/interleave").json()
    assert ov["scan"]["active"] is True and ov["herstel"]["active"] is True

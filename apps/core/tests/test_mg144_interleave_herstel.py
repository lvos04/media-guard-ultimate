"""MG-144: interleave-hercontrole van bestaande AV1-bestanden en remuxherstel via een gewone
vervangingstransactie met quarantaine (core-kant, met een nep-encoder)."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import pytest
from test_backup_pg import _op_pg

from mediaguard import jobs
from mediaguard.attention import collect
from mediaguard.db import utcnow
from mediaguard.encoding import interleave as il
from mediaguard.encoding.client import EncoderError
from mediaguard.recovery import executor
from mediaguard.recovery import service as recovery

KAPOT = b"AV1-NIET-GEINTERLEAVED" * 4000
HEEL = b"AV1-GEINTERLEAVED-REMUX" * 4000


class NepEncoder:
    def __init__(self, staging: Path) -> None:
        self.staging = staging
        self.uitslag: dict[str, dict[str, Any]] = {}
        self.gecontroleerd: list[str] = []
        self.remuxen: list[str] = []
        self.weggegooid: list[str] = []
        self.remux_uitkomst = "goedgekeurd"
        self.remux_fout: EncoderError | None = None

    async def interleave_check(self, path: str) -> dict[str, Any]:
        self.gecontroleerd.append(path)
        st = os.stat(path)
        return {**self.uitslag.get(path, {"status": "ok", "max_offset_s": 0.0,
                                          "toelichting": "ok"}),
                "size": st.st_size, "mtime_ns": st.st_mtime_ns}

    async def interleave_remux(self, path: str, size: int, mtime_ns: int) -> dict[str, Any]:
        self.remuxen.append(path)
        if self.remux_fout is not None:
            raise self.remux_fout
        st = os.stat(path)
        assert (st.st_size, st.st_mtime_ns) == (size, mtime_ns)
        doel = self.staging / f"interleave-{len(self.remuxen)}" / Path(path).name
        doel.parent.mkdir(parents=True, exist_ok=True)
        doel.write_bytes(HEEL)
        if self.remux_uitkomst != "goedgekeurd":
            return {"uitkomst": "afgekeurd", "toelichting": "pariteit: spoor ontbreekt"}
        return {"uitkomst": "goedgekeurd", "staged_path": str(doel), "staged_size": len(HEEL),
                "max_offset_s": 0.0, "toelichting": "Verliesloos opnieuw gemuxt"}

    async def interleave_discard(self, path: str) -> dict[str, Any]:
        self.weggegooid.append(path)
        Path(path).unlink(missing_ok=True)
        return {"removed": True}


@pytest.fixture
def fx(client, ctx, tmp_path):  # type: ignore[no-untyped-def]
    _op_pg(ctx)  # interleave_checks bestaat alleen op PostgreSQL (201_interleave_hercontrole)
    ctx.settings.staging_dir.mkdir(parents=True, exist_ok=True)
    ctx.settings.quarantine_dir.mkdir(parents=True, exist_ok=True)
    ctx.config.set("global", "", "recovery.min_free_gb", 0, "test")
    recovery.mark_heartbeat(ctx)
    nep = NepEncoder(ctx.settings.staging_dir)
    ctx.services["encoder_client"] = nep
    lib = tmp_path / "library"
    kapot = lib / "Show" / "Season 01" / "Show - S01E01.mkv"
    heel = lib / "Film (2020)" / "Film.mkv"
    h264 = lib / "Oud" / "Oud.mkv"
    for p, data in ((kapot, KAPOT), (heel, b"AV1-OK" * 100), (h264, b"H264" * 100)):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    nep.uitslag[str(kapot)] = {"status": "afwijkend", "max_offset_s": 1412.5,
                               "toelichting": "Geluid loopt 1412,5 s voor op het beeld"}
    # een afgeronde encode van vóór 1.4 (origineel al weg) + AV1 en H.264 in de bibliotheek
    ctx.db.execute(
        "INSERT INTO encoding_jobs(instance_id,media_kind,provider_id,source_path,status,"
        "policy_json,decision_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
        ("sonarr-series", "episode_file", "77", str(kapot), "committed", "{}",
         '{"refresh": {"command": "RescanSeries", "seriesId": 5}}', utcnow(), utcnow()))
    for pid, pad, codec in ((77, kapot, "AV1"), (78, heel, "AV1"), (79, h264, "h264")):
        ctx.db.execute(
            "INSERT INTO lib_files(instance_id,kind,provider_id,owner_provider_id,path,"
            "media_info_json,synced_at) VALUES (?,?,?,?,?,?,?)",
            ("sonarr-series", "episode", pid, 5, str(pad),
             f'{{"videoCodec": "{codec}"}}', utcnow()))
    return nep, kapot, heel, h264


async def _draai(ctx) -> None:  # type: ignore[no-untyped-def]
    await jobs.JobRunner(ctx).run_until_idle(timeout=60)


def _per_pad(ctx) -> dict[str, dict[str, Any]]:  # type: ignore[no-untyped-def]
    return {r["pad"]: r for r in ctx.db.fetch_dicts("SELECT * FROM interleave_checks")}


async def test_scan_ontdubbelt_en_slaat_ongewijzigd_over(client, ctx, fx):
    nep, kapot, heel, h264 = fx
    assert client.get("/api/v1/encoding/interleave").json()["totaal"] == 0
    r = client.post("/api/v1/encoding/interleave/scan").json()
    assert r["al_bezig"] is False
    # dubbel starten: dezelfde job, geen tweede
    assert client.post("/api/v1/encoding/interleave/scan").json() == {
        "job_id": r["job_id"], "al_bezig": True}
    await _draai(ctx)
    rijen = _per_pad(ctx)
    assert set(rijen) == {str(kapot), str(heel)}  # ontdubbeld, H.264 niet
    assert rijen[str(kapot)]["status"] == "afwijkend"
    assert rijen[str(kapot)]["max_offset_s"] == 1412.5
    assert rijen[str(kapot)]["encoding_job_id"] is not None
    assert rijen[str(heel)]["status"] == "ok"
    ov = client.get("/api/v1/encoding/interleave").json()
    assert ov["te_herstellen"] == 1 and ov["gescand"] == 2
    assert [i["pad"] for i in ov["items"]] == [str(kapot)]
    keys = {a["key"] for a in await collect(ctx)}
    assert "encoding.interleave_afwijkend" in keys
    # tweede scan: niets veranderd → niets opnieuw gelezen; gewijzigd bestand wel
    nep.gecontroleerd.clear()
    heel.write_bytes(b"AV1-OK-NIEUW" * 100)
    client.post("/api/v1/encoding/interleave/scan")
    await _draai(ctx)
    assert nep.gecontroleerd == [str(heel)]


async def test_scan_ontbrekend_en_onbeslist(client, ctx, fx):
    nep, kapot, heel, _ = fx

    async def faalt(path: str) -> dict[str, Any]:
        raise EncoderError("ffprobe gaf geen pakketten", 422)

    heel.unlink()
    nep.interleave_check = faalt  # type: ignore[method-assign]
    client.post("/api/v1/encoding/interleave/scan")
    await _draai(ctx)
    rijen = _per_pad(ctx)
    assert rijen[str(heel)]["status"] == "ontbrekend"
    assert rijen[str(kapot)]["status"] == "onbeslist"
    assert "ffprobe" in rijen[str(kapot)]["toelichting"]


async def test_noodstop_pauzeert_scan_en_weigert_herstel(client, ctx, fx):
    ctx.state_set("emergency_stop", {"active": True})
    client.post("/api/v1/encoding/interleave/scan")
    await _draai(ctx)
    job = ctx.db.fetch_one("SELECT status FROM jobs WHERE job_type=?", (il.JOB_SCAN,))
    assert job["status"] in ("queued", "retry_scheduled")
    assert ctx.db.fetch_one("SELECT COUNT(gescand_op) AS n FROM interleave_checks")["n"] == 0
    assert client.post("/api/v1/encoding/interleave/repair-all").status_code == 409


async def _herstel_en_commit(client, ctx, rid, monkeypatch) -> int:  # type: ignore[no-untyped-def]
    """Start het herstel, laat het recovery-proces de transactie uitvoeren; geeft het txn-id."""
    assert client.post(f"/api/v1/encoding/interleave/{rid}/repair").status_code == 200
    monkeypatch.setattr(il, "TRANSACTIE_POLL_S", 0.05)
    taak = asyncio.create_task(_draai(ctx))
    for _ in range(400):
        txn_id = il._rij(ctx, rid)["herstel_transactie_id"]
        if txn_id:
            break
        await asyncio.sleep(0.05)
    assert txn_id, il._rij(ctx, rid)
    assert (await executor.run_transaction(ctx, txn_id))["state"] == "committed"
    await taak
    return int(txn_id)


async def test_herstel_na_terugzetten_origineel_remuxt_opnieuw(client, ctx, fx, monkeypatch):
    """Regressie N5-B1: een oud transactie-id mag een nieuw herstel nooit overslaan."""
    nep, kapot, _, _ = fx
    client.post("/api/v1/encoding/interleave/scan")
    await _draai(ctx)
    rid = _per_pad(ctx)[str(kapot)]["id"]
    eerste = await _herstel_en_commit(client, ctx, rid, monkeypatch)
    rij = il._rij(ctx, rid)
    assert rij["herstel_status"] == "hersteld" and rij["herstel_transactie_id"] is None
    kapot.write_bytes(KAPOT)  # de gebruiker zet het origineel terug uit de quarantaine
    client.post("/api/v1/encoding/interleave/scan")
    await _draai(ctx)
    assert il._rij(ctx, rid)["status"] == "afwijkend" and len(nep.remuxen) == 1
    tweede = await _herstel_en_commit(client, ctx, rid, monkeypatch)
    assert tweede != eerste and len(nep.remuxen) == 2
    assert kapot.read_bytes() == HEEL and il._rij(ctx, rid)["herstel_status"] == "hersteld"


async def test_conflict_bewaart_staging_en_wees_rijen_komen_vrij(client, ctx, fx, monkeypatch):
    """N5-B2/B3 en N4-1/N4-4: conflict gooit de laatste kopie niet weg; geen eeuwige blokkade."""
    nep, kapot, _, _ = fx
    client.post("/api/v1/encoding/interleave/scan")
    await _draai(ctx)
    rid = _per_pad(ctx)[str(kapot)]["id"]
    assert client.post(f"/api/v1/encoding/interleave/{rid}/repair").status_code == 200
    monkeypatch.setattr(il, "TRANSACTIE_POLL_S", 0.05)
    taak = asyncio.create_task(_draai(ctx))
    for _ in range(400):
        txn_id = il._rij(ctx, rid)["herstel_transactie_id"]
        if txn_id:
            break
        await asyncio.sleep(0.05)
    staged = il._rij(ctx, rid)["herstel_staged_pad"]
    ctx.db.execute("UPDATE replacement_transactions SET state='conflict', error='test' "
                   "WHERE id=?", (txn_id,))
    await taak
    rij = il._rij(ctx, rid)
    assert rij["herstel_status"] == "mislukt" and "staging bewaard" in rij["herstel_fout"]
    assert Path(staged).exists() and not nep.weggegooid
    # wees: 'bezig' mét transactie zonder actieve job komt via het overzicht weer vrij
    ctx.db.execute("UPDATE jobs SET status='failed' WHERE job_type=?", (il.JOB_REPAIR,))
    il._zet(ctx, rid, herstel_status="bezig", herstel_transactie_id=txn_id)
    assert client.get("/api/v1/encoding/interleave").json()["te_herstellen"] == 1
    assert il._rij(ctx, rid)["herstel_status"] is None


async def test_volgen_geeft_op_na_tijdgrens(client, ctx, fx, monkeypatch):
    nep, kapot, _, _ = fx
    client.post("/api/v1/encoding/interleave/scan")
    await _draai(ctx)
    rid = _per_pad(ctx)[str(kapot)]["id"]
    monkeypatch.setattr(il, "TRANSACTIE_MAX_S", 0.0)
    monkeypatch.setattr(il, "TRANSACTIE_POLL_S", 0.01)
    assert client.post(f"/api/v1/encoding/interleave/{rid}/repair").status_code == 200
    await _draai(ctx)
    job = ctx.db.fetch_one("SELECT status FROM jobs WHERE job_type=? ORDER BY id DESC",
                           (il.JOB_REPAIR,))
    assert job["status"] == "retry_scheduled"
    assert il._rij(ctx, rid)["herstel_status"] == "bezig"
    assert il._rij(ctx, rid)["herstel_transactie_id"]


async def test_herstel_via_transactie_met_quarantaine(client, ctx, fx, monkeypatch):
    nep, kapot, heel, _ = fx
    client.post("/api/v1/encoding/interleave/scan")
    await _draai(ctx)
    rid = _per_pad(ctx)[str(kapot)]["id"]
    ok_id = _per_pad(ctx)[str(heel)]["id"]
    assert client.post("/api/v1/encoding/interleave/999999/repair").status_code == 404
    assert client.post(f"/api/v1/encoding/interleave/{ok_id}/repair").status_code == 409
    r = client.post(f"/api/v1/encoding/interleave/{rid}/repair")
    assert r.status_code == 200 and r.json()["gemarkeerd"] == 1
    # dubbel starten van hetzelfde bestand
    assert client.post(f"/api/v1/encoding/interleave/{rid}/repair").status_code == 409
    monkeypatch.setattr(il, "TRANSACTIE_POLL_S", 0.05)
    taak = asyncio.create_task(_draai(ctx))
    for _ in range(400):  # de herstel-job maakt de transactie en wacht dan op het proces
        txn_id = il._rij(ctx, rid)["herstel_transactie_id"]
        if txn_id:
            break
        await asyncio.sleep(0.05)
    assert txn_id, il._rij(ctx, rid)
    assert kapot.read_bytes() == KAPOT  # nog niets vervangen vóór de transactie
    # het recovery-proces voert de vervanging uit (quarantaine + size/mtime-controle)
    assert (await executor.run_transaction(ctx, txn_id))["state"] == "committed"
    await taak
    rij = il._rij(ctx, rid)
    assert rij is not None
    assert rij["herstel_status"] == "hersteld" and rij["status"] == "ok", rij
    assert kapot.read_bytes() == HEEL
    assert rij["bestandsgrootte"] == len(HEEL)
    txn = ctx.db.fetch_one("SELECT state FROM replacement_transactions WHERE id=?", (txn_id,))
    assert txn["state"] == "committed" and rij["herstel_transactie_id"] is None
    # het origineel staat in quarantaine
    q = list(Path(ctx.settings.quarantine_dir).rglob("*"))
    assert any(p.is_file() and p.read_bytes() == KAPOT for p in q)
    # staging opgeruimd
    assert nep.weggegooid and not any(Path(p).exists() for p in nep.weggegooid)
    assert client.get("/api/v1/encoding/interleave").json()["te_herstellen"] == 0
    assert "encoding.interleave_afwijkend" not in {a["key"] for a in await collect(ctx)}


async def test_afgekeurde_remux_laat_bibliotheek_onaangeroerd(client, ctx, fx):
    nep, kapot, _, _ = fx
    client.post("/api/v1/encoding/interleave/scan")
    await _draai(ctx)
    nep.remux_uitkomst = "afgekeurd"
    assert client.post("/api/v1/encoding/interleave/repair-all").json()["gemarkeerd"] == 1
    await _draai(ctx)
    rij = _per_pad(ctx)[str(kapot)]
    assert rij["herstel_status"] == "mislukt" and "pariteit" in rij["herstel_fout"]
    assert rij["status"] == "afwijkend" and rij["herstel_transactie_id"] is None
    assert kapot.read_bytes() == KAPOT
    assert ctx.db.fetch_one("SELECT COUNT(*) AS n FROM replacement_transactions")["n"] == 0
    # mislukt mag opnieuw
    nep.remux_uitkomst = "goedgekeurd"
    assert client.post("/api/v1/encoding/interleave/repair-all",
                       json={"ids": [rij["id"]]}).json()["gemarkeerd"] == 1


async def test_gewijzigd_bestand_en_ruimtetekort(client, ctx, fx):
    nep, kapot, _, _ = fx
    client.post("/api/v1/encoding/interleave/scan")
    await _draai(ctx)
    rid = _per_pad(ctx)[str(kapot)]["id"]
    # ruimtetekort in de werkmap: wachten, niet mislukken
    nep.remux_fout = EncoderError("encoder POST /interleave/remux → 507: te weinig ruimte", 507)
    client.post("/api/v1/encoding/interleave/repair-all")
    await _draai(ctx)
    job = ctx.db.fetch_one("SELECT status FROM jobs WHERE job_type=? ORDER BY id DESC",
                           (il.JOB_REPAIR,))
    assert job["status"] == "retry_scheduled"
    assert il._rij(ctx, rid)["herstel_status"] in il.LOPEND_HERSTEL
    assert kapot.read_bytes() == KAPOT
    # bestand intussen gewijzigd: niet herstellen
    ctx.db.execute("UPDATE jobs SET status='cancelled' WHERE job_type=?", (il.JOB_REPAIR,))
    nep.remux_fout = None
    kapot.write_bytes(KAPOT + b"x")
    client.post("/api/v1/encoding/interleave/repair-all")
    await _draai(ctx)
    rij = il._rij(ctx, rid)
    assert rij["herstel_status"] == "mislukt" and "gewijzigd" in rij["herstel_fout"]
    assert kapot.read_bytes() == KAPOT + b"x"

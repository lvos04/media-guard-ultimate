"""MG-143: de spoelpoort vóór de vervanging, end-to-end met de echte core en de echte engine.

Core roept vlak vóór ``create_transaction`` ``POST /jobs/{id}/verify-staged`` aan. Afgekeurd:
geen transactie, origineel onaangeroerd, job geweigerd. Niet vastgesteld (lees-/time-outfout):
geen transactie, staging blijft, job niet geweigerd; zodra de fout weg is, lukt vrijgeven wel.
Daarna bevestigt ``/committed`` altijd. Draait alleen waar ook mediaguard-core is geïnstalleerd.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import MG_TOKEN, mg_fixture
from mg_helpers import FAST, HEADERS, copy_into_media, run_bridge_job

pytest.importorskip("mediaguard.app")
pytestmark = pytest.mark.usefixtures("mg_testdata")


@pytest.fixture
def core(mg_client: Any, tmp_path: Path) -> Iterator[Any]:
    """Core-context waarvan de encoderclient rechtstreeks de echte engine-app aanroept."""
    from mediaguard.app import create_app
    from mediaguard.config import load_settings
    from mediaguard.recovery import service as recovery

    # gedeelde staging zoals in de AIO: core vervangt uit de map van de engine
    settings = load_settings(data_dir=tmp_path / "core",
                             staging_dir=mg_client[2].effective_staging_root,
                             quarantine_dir=tmp_path / "kwar", start_background=False,
                             internal_token=MG_TOKEN)
    app = create_app(settings)
    ctx = app.state.ctx
    ctx.services["encoder_transport"] = httpx.ASGITransport(app=mg_client[0].app)
    ctx.settings.quarantine_dir.mkdir(parents=True, exist_ok=True)
    ctx.config.set("global", "", "recovery.min_free_gb", 0, "test")
    ctx.config.set("global", "", "library.write_enabled", True, "test")
    recovery.mark_heartbeat(ctx)
    yield ctx
    ctx.db.close()


@pytest.fixture(scope="module")
def zonder_keyframes(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Oude GPU-encode nagebootst: 40 s, één keyframe op 0 s."""
    path = tmp_path_factory.mktemp("oud") / "een-keyframe.mkv"
    subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=s=160x96:r=24:d=40", "-c:v", "libsvtav1", "-preset", "12",
                    "-crf", "50", "-g", "9999", str(path)], check=True)
    return path


def _klaar(mg_client: Any, core: Any, naam: str) -> tuple[int, int, Path, bytes, Path]:
    """Echte encode tot wacht_op_commit, plus de core-job die op activatie wacht."""
    client, database, configured = mg_client
    source = copy_into_media(configured, mg_fixture("mg-dual-audio.mkv"), f"anime/{naam}.mkv")
    response = client.post("/api/mediaguard/v1/jobs", headers=HEADERS, json={
        "source_path": str(source), "correlation_id": f"mg143-{naam}",
        "media_ref": {"instance_id": "sonarr-anime", "kind": "episode_file", "provider_id": 9},
        "policy": FAST})
    assert response.status_code == 201, response.text
    eid = int(response.json()["job_id"])
    assert run_bridge_job(database, configured, eid) is True
    view = client.get(f"/api/mediaguard/v1/jobs/{eid}", headers=HEADERS).json()
    now = datetime.now(UTC).isoformat()
    cid = core.db.execute_insert(
        "INSERT INTO encoding_jobs(instance_id,media_kind,provider_id,source_path,trial_only,"
        "status,policy_json,dv_decision_json,decision_json,encoder_job_id,"
        "source_snapshot_json,staged_output_json,core_verification_json,created_at,"
        "created_by,updated_at) VALUES ('sonarr-anime','episode_file','9',?,0,"
        "'awaiting_activation','{}','{}','{}',?,?,?,?,?,'test',?)",
        (str(source), str(eid), json.dumps(view["source_snapshot"]),
         json.dumps(view["staged_output"]), json.dumps({"passed": True}), now, now))
    return cid, eid, source, source.read_bytes(), Path(view["staged_output"]["path"])


def _transacties(core: Any) -> int:
    return int(core.db.fetch_one("SELECT COUNT(*) AS n FROM replacement_transactions")["n"])


def _engine_status(mg_client: Any, eid: int) -> str:
    row = mg_client[1].fetch_one("SELECT status FROM job WHERE id=?", (eid,))
    return str(row["status"])


def test_ongeldig_bestand_wordt_voor_de_transactie_tegengehouden(
    mg_client: Any, core: Any, zonder_keyframes: Path,
) -> None:
    from mediaguard.encoding import service as enc

    cid, eid, source, bron, staged = _klaar(mg_client, core, "oud")
    staged.write_bytes(zonder_keyframes.read_bytes())  # oude encode zonder keyframes
    database = mg_client[1]
    snapshot = json.loads(str(database.fetch_one("SELECT mg_snapshot FROM job WHERE id=?",
                                                 (eid,))["mg_snapshot"]))
    snapshot["probe"]["duration"] = 40.0  # duur van het nagebootste oude bestand
    database.execute("UPDATE job SET mg_snapshot=? WHERE id=?", (json.dumps(snapshot), eid))
    with pytest.raises(enc.GateError) as fout:
        asyncio.run(enc.handoff(core, cid, actor="test"))
    assert fout.value.code == "SEEK_CHECK_FAILED"
    assert _transacties(core) == 0
    assert source.read_bytes() == bron  # origineel onaangeroerd
    assert _engine_status(mg_client, eid) == "geweigerd" and not staged.exists()
    job = enc.get_job(core, cid)
    assert job is not None and job["status"] == "rejected"
    assert "Spoelcontrole bij vrijgeven afgekeurd" in str(job["error"])


def test_leesfout_blokkeert_zonder_weggooien_en_daarna_lukt_vrijgeven(
    mg_client: Any, core: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mediaguard.encoding import service as enc
    from mediaguard.recovery import executor

    from app import verificatie

    cid, eid, source, bron, staged = _klaar(mg_client, core, "nfs")
    klaargezet = staged.read_bytes()
    echt = verificatie._video_pakketten
    monkeypatch.setattr(verificatie, "KORTE_CLIP_S", 0.0)  # fixture is 4 s: wél lezen
    for fout in (OSError("Input/output error"), subprocess.TimeoutExpired("ffprobe", 600)):
        def hapering(*_a: object, exc: Exception = fout) -> list[tuple[float, bool]]:
            raise exc

        monkeypatch.setattr(verificatie, "_video_pakketten", hapering)
        with pytest.raises(enc.GateError) as gate:
            asyncio.run(enc.handoff(core, cid, actor="test"))
        assert gate.value.code == "SEEK_CHECK_PENDING"
        assert _transacties(core) == 0 and source.read_bytes() == bron
        assert _engine_status(mg_client, eid) == "wacht_op_commit"
        assert staged.read_bytes() == klaargezet
        job = enc.get_job(core, cid)
        assert job is not None and job["status"] == "awaiting_activation"
        assert "spoelcontrole niet vastgesteld" in str(job["error"])

    monkeypatch.setattr(verificatie, "_video_pakketten", echt)  # hapering voorbij
    monkeypatch.setattr(verificatie, "KORTE_CLIP_S", 15.0)
    job = asyncio.run(enc.handoff(core, cid, actor="test"))
    assert job["status"] == "handed_off" and _transacties(core) == 1
    txn = asyncio.run(executor.run_transaction(core, job["transaction_id"]))
    assert txn["state"] == "committed", (txn["error"], txn)
    # /committed ná de vervanging: altijd bevestigd, ook nu de controle zelf weer zou falen.
    monkeypatch.setattr(verificatie, "_video_pakketten", hapering)
    assert asyncio.run(enc.sync_job(core, cid))["status"] == "committed"
    assert _engine_status(mg_client, eid) == "gecommit"


def test_startcontrole_weigert_en_core_volgt_zonder_lus(
    mg_client: Any, core: Any, zonder_keyframes: Path,
) -> None:
    """B-N1: een fout 1.4.2-resultaat wacht in de engine op commit en in core op activatie.
    De engine keurt het bij de start af (staging weg); core volgt via de sync én via
    activeren direct naar 'rejected', zonder 409-lus. Origineel byte-gelijk, 0 transacties,
    en een nieuwe encode van dezelfde bron wordt niet meer geblokkeerd."""
    from mediaguard.encoding import service as enc

    from app.mediaguard import handoff

    database, settings = mg_client[1], mg_client[2]
    for route in ("sync", "activeren"):
        cid, eid, source, bron, staged = _klaar(mg_client, core, f"start-{route}")
        staged.write_bytes(zonder_keyframes.read_bytes())  # oude encode zonder keyframes
        snapshot = json.loads(str(database.fetch_one(
            "SELECT mg_snapshot FROM job WHERE id=?", (eid,))["mg_snapshot"]))
        snapshot["probe"]["duration"] = 40.0
        database.execute("UPDATE job SET mg_snapshot=? WHERE id=?", (json.dumps(snapshot), eid))
        uitkomst = asyncio.run(handoff.hercontroleer_wachtende(database, settings))
        assert uitkomst["afgekeurd"] == 1, uitkomst
        assert _engine_status(mg_client, eid) == "geweigerd" and not staged.exists()
        if route == "sync":
            asyncio.run(enc.sync_active(core))
        else:
            with pytest.raises(enc.GateError) as gate:
                asyncio.run(enc.handoff(core, cid, actor="test"))
            assert gate.value.code == "SEEK_CHECK_FAILED"
        job = enc.get_job(core, cid)
        assert job is not None and job["status"] == "rejected", job
        assert "Afgekeurd bij hercontrole" in str(job["error"])
        assert _transacties(core) == 0 and source.read_bytes() == bron
        assert enc.existing_result(core, str(source)) is None
        # volgende pollronde: niets meer te activeren, geen lus
        assert asyncio.run(enc.activate_waiting(core)) == 0
        assert enc.get_job(core, cid)["status"] == "rejected"

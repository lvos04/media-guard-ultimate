"""Gebruikersrapport 1.3.5, bug 2 en 3: "Naar GPU" en "Opnieuw proberen" bepalen route,
encoder en commando opnieuw; "opnieuw plannen" voor geselecteerde of alle afgekeurde jobs.
De bron wordt nooit aangeraakt."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
from conftest import mg_fixture
from fastapi.testclient import TestClient
from mg_helpers import FAST, HEADERS, copy_into_media

from app import afstelling
from app.config import Settings
from app.db import Database
from app.vervanging import file_sha256

pytestmark = pytest.mark.usefixtures("mg_testdata")
MgClient = tuple[TestClient, Database, Settings]


def _create(client: TestClient, source: Path, correlation: str) -> int:
    response = client.post(
        "/api/mediaguard/v1/jobs",
        json={"source_path": str(source), "correlation_id": correlation,
              "media_ref": {"instance_id": "sonarr-anime", "kind": "episode_file",
                            "provider_id": 9},
              "policy": FAST},
        headers=HEADERS)
    assert response.status_code == 201, response.text
    return int(response.json()["job_id"])


def _gpu_on(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Lokaal geen Arc: de capabilities melden de GPU-baan als beschikbaar."""
    service = client.app.state.capabilities  # type: ignore[attr-defined]
    original = service.detect

    async def detect(*args: Any, **kwargs: Any) -> dict[str, Any]:
        caps = copy.deepcopy(await original(*args, **kwargs))
        caps["lanes"]["gpu"] = {**caps["lanes"]["gpu"], "enabled": True, "reason": None}
        return caps

    monkeypatch.setattr(service, "detect", detect)


def _plan(database: Database, job_id: int) -> tuple[Any, ...]:
    row = database.fetch_one(
        "SELECT j.status,j.baan,b.encoder,b.baan,j.commando FROM job j "
        "JOIN besluit b ON b.id=j.besluit_id WHERE j.id=?", (job_id,))
    assert row is not None
    return tuple(row)


@pytest.fixture
def anime_altijd_gpu() -> Any:
    afstelling._CACHE["anime_route"] = "gpu"
    yield
    afstelling._CACHE.pop("anime_route", None)


def test_naar_gpu_met_de_body_van_de_pagina_bouwt_de_route_opnieuw(
    mg_client: MgClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, database, configured = mg_client
    source = copy_into_media(configured, mg_fixture("mg-dual-audio.mkv"), "anime/S01/e1.mkv")
    before = file_sha256(source)
    job_id = _create(client, source, "naar-gpu")
    assert _plan(database, job_id)[:4] == ("wacht", "cpu", "libsvtav1", "cpu")
    database.execute("UPDATE job SET commando='ffmpeg -c:v libsvtav1 oud' WHERE id=?", (job_id,))
    _gpu_on(client, monkeypatch)

    # exact wat apps/web/app/(app)/av1/wachtrij/page.tsx stuurt (via /api/v1/encoder/…)
    response = client.patch(f"/api/jobs/{job_id}", json={"baan": "gpu"}, headers=HEADERS)

    assert response.status_code == 200, response.text
    assert _plan(database, job_id) == ("wacht", "gpu", "av1_qsv", "gpu", None)
    payload = database.fetch_one(
        "SELECT b.payload FROM job j JOIN besluit b ON b.id=j.besluit_id WHERE j.id=?",
        (job_id,))
    assert payload is not None and '"encoder":"av1_qsv"' in payload["payload"]
    # terug naar de CPU kan ook, en een onbekende baan blijft een 422
    assert client.patch(f"/api/jobs/{job_id}", json={"baan": "cpu"},
                        headers=HEADERS).status_code == 200
    assert _plan(database, job_id)[:4] == ("wacht", "cpu", "libsvtav1", "cpu")
    assert client.patch(f"/api/jobs/{job_id}", json={"baan": "tpu"},
                        headers=HEADERS).status_code == 422
    assert file_sha256(source) == before


def test_naar_gpu_zonder_gpu_of_voor_een_niet_wachtende_job_meldt_waarom(
    mg_client: MgClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, database, configured = mg_client
    source = copy_into_media(configured, mg_fixture("mg-dual-audio.mkv"), "anime/S01/e2.mkv")
    job_id = _create(client, source, "geen-gpu")
    refused = client.patch(f"/api/jobs/{job_id}", json={"baan": "gpu"}, headers=HEADERS)
    assert refused.status_code == 409 and "kan niet naar de GPU" in refused.text
    assert _plan(database, job_id)[:3] == ("wacht", "cpu", "libsvtav1")
    _gpu_on(client, monkeypatch)
    database.execute("UPDATE job SET status='mislukt',fout='x' WHERE id=?", (job_id,))
    busy = client.patch(f"/api/jobs/{job_id}", json={"baan": "gpu"}, headers=HEADERS)
    assert busy.status_code == 409 and "wachtende job" in busy.text


@pytest.mark.usefixtures("anime_altijd_gpu")
def test_opnieuw_proberen_volgt_de_huidige_route_niet_het_oude_commando(
    mg_client: MgClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, database, configured = mg_client
    source = copy_into_media(configured, mg_fixture("mg-dual-audio.mkv"), "anime/S01/e3.mkv")
    before = file_sha256(source)
    job_id = _create(client, source, "opnieuw")  # zonder GPU: libsvtav1
    database.execute(
        "UPDATE job SET status='mislukt',fout='Kwaliteit te laag: VMAF 81,2',omgeleid=1,"
        "kwaliteit_herkansd=1,zelfde_fout_pogingen=3,commando='ffmpeg libsvtav1' WHERE id=?",
        (job_id,))
    _gpu_on(client, monkeypatch)

    response = client.post(f"/api/jobs/{job_id}/opnieuw", headers=HEADERS)

    assert response.status_code == 200, response.text
    assert response.json()["encoder"] == "av1_qsv"
    assert response.json()["oude_encoder"] == "libsvtav1"
    assert _plan(database, job_id) == ("wacht", "gpu", "av1_qsv", "gpu", None)
    flags = database.fetch_one(
        "SELECT omgeleid,kwaliteit_herkansd,zelfde_fout_pogingen FROM job WHERE id=?",
        (job_id,))
    assert flags is not None and tuple(flags) == (0, 0, 0)
    assert file_sha256(source) == before


@pytest.mark.usefixtures("anime_altijd_gpu")
def test_alle_afgekeurde_in_een_keer_opnieuw_plannen_naar_de_gpu(
    mg_client: MgClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, database, configured = mg_client
    jobs, sources = [], []
    for nummer in range(3):
        source = copy_into_media(configured, mg_fixture("mg-dual-audio.mkv"),
                                 f"anime/S02/e{nummer}.mkv")
        sources.append((source, file_sha256(source)))
        jobs.append(_create(client, source, f"afgekeurd-{nummer}"))
    database.execute("UPDATE job SET status='mislukt',fout='Kwaliteit te laag: VMAF 80,1' "
                     "WHERE id=?", (jobs[0],))
    database.execute("UPDATE job SET status='overgeslagen',foutsoort='KwaliteitGpu',"
                     "fout='GPU haalt de kwaliteit niet' WHERE id=?", (jobs[1],))
    database.execute("UPDATE job SET status='mislukt',fout='schijf vol' WHERE id=?", (jobs[2],))
    _gpu_on(client, monkeypatch)

    response = client.post("/api/jobs/opnieuw-plannen",
                           json={"alle_afgekeurd": True, "baan": "gpu"}, headers=HEADERS)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["totaal"] == 2 and not body["overgeslagen"]
    assert sorted(item["id"] for item in body["gepland"]) == sorted(jobs[:2])
    for job_id in jobs[:2]:
        assert _plan(database, job_id) == ("wacht", "gpu", "av1_qsv", "gpu", None)
    assert _plan(database, jobs[2])[:3] == ("mislukt", "cpu", "libsvtav1")
    for source, before in sources:
        assert file_sha256(source) == before
    # geselecteerd: een niet-bestaande job staat met reden bij 'overgeslagen'
    picked = client.post("/api/jobs/opnieuw-plannen", json={"ids": [jobs[2], 99999]},
                         headers=HEADERS).json()
    assert [item["id"] for item in picked["gepland"]] == [jobs[2]]
    assert picked["overgeslagen"][0]["id"] == 99999
    assert client.post("/api/jobs/opnieuw-plannen", json={},
                       headers=HEADERS).status_code == 422

"""Gebruikersrapport 1.3.5, bug 2 en 3: "Naar GPU" en "Opnieuw proberen" bepalen route,
encoder en commando opnieuw; "opnieuw plannen" voor geselecteerde of alle afgekeurde jobs.
De bron wordt nooit aangeraakt."""

from __future__ import annotations

import copy
import fcntl
import logging
import os
import time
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


def _snapshot(database: Database) -> list[tuple[Any, ...]]:
    return [tuple(row) for table in ("job", "besluit")
            for row in database.fetch_all(f"SELECT * FROM {table} ORDER BY id")]  # noqa: S608


@pytest.mark.usefixtures("anime_altijd_gpu")
def test_bezet_mapslot_geeft_binnen_5_s_een_503_en_schrijft_niets(
    mg_client: MgClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Review 1.3.6: houdt de kern het mapslot exclusief vast (nachtronde, back-up), dan
    wachten requeue, apply_replan en move_waiting op de event loop hooguit 5 s. Daarna 503
    "bezig met onderhoud" met de houder in het log; database, cache en bron blijven gelijk."""
    client, database, configured = mg_client
    sources, jobs = [], []
    for nummer in range(3):
        source = copy_into_media(configured, mg_fixture("mg-dual-audio.mkv"),
                                 f"anime/S03/e{nummer}.mkv")
        sources.append((source, file_sha256(source)))
        jobs.append(_create(client, source, f"mapslot-{nummer}"))
    waiting, failed, rejected = jobs
    database.execute("UPDATE job SET status='mislukt',fout='schijf vol' WHERE id=?", (failed,))
    database.execute("UPDATE job SET status='mislukt',fout='Kwaliteit te laag: VMAF 80,1' "
                     "WHERE id=?", (rejected,))
    cache = configured.cache_root / str(failed)
    cache.mkdir(parents=True, exist_ok=True)
    (cache / "deel.ivf").write_bytes(b"x")
    _gpu_on(client, monkeypatch)
    calls = [
        ("patch", f"/api/jobs/{waiting}", {"baan": "gpu"}),  # move_waiting
        ("post", f"/api/jobs/{failed}/opnieuw", None),  # requeue + apply_replan
        ("post", "/api/jobs/opnieuw-plannen", {"ids": [rejected], "baan": "gpu"}),
    ]
    before = _snapshot(database)
    if database.dialect == "postgresql":
        # PG (ontwerp §2.8): geen mapslot meer. Houdt een ander proces het bestandswerk-slot
        # vast, dan gaan deze routes (alleen het schrijfslot) gewoon en direct door.
        import psycopg

        from app.db import LOCK_KEY_ENCODE_FILES, LOCK_KEY_ENCODE_WRITE

        # Houdt een ander proces het schrijfslot vast, dan begrensd 503 zoals op SQLite.
        with psycopg.connect(database.dsn, autocommit=True) as pg_holder:
            pg_holder.execute("SELECT pg_advisory_lock(%s)", (LOCK_KEY_ENCODE_WRITE,))
            for method, url, body in calls:
                start = time.monotonic()
                response = client.request(method.upper(), url, json=body, headers=HEADERS)
                elapsed = time.monotonic() - start
                assert response.status_code == 503, (url, response.text)
                assert "bezig met onderhoud" in response.text
                assert elapsed < 9, (url, elapsed)
        assert _snapshot(database) == before
        with psycopg.connect(database.dsn, autocommit=True) as pg_holder:
            pg_holder.execute("SELECT pg_advisory_lock(%s)", (LOCK_KEY_ENCODE_FILES,))
            for method, url, body in calls:
                start = time.monotonic()
                response = client.request(method.upper(), url, json=body, headers=HEADERS)
                assert response.status_code == 200, (url, response.text)
                assert time.monotonic() - start < 2, url
        for job_id in jobs:
            assert _plan(database, job_id) == ("wacht", "gpu", "av1_qsv", "gpu", None)
        return
    holder = os.open(database.path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX)
        with caplog.at_level(logging.ERROR, logger="app.db"):
            for method, url, body in calls:
                start = time.monotonic()
                response = client.request(method.upper(), url, json=body, headers=HEADERS)
                elapsed = time.monotonic() - start
                assert response.status_code == 503, (url, response.text)
                assert "bezig met onderhoud" in response.text
                assert 4.5 <= elapsed < 9, (url, elapsed)
        assert _snapshot(database) == before
        assert (cache / "deel.ivf").exists()
        assert f"houder: pid {os.getpid()} (exclusief" in caplog.text
    finally:
        os.close(holder)

    # slot vrij: alles werkt weer
    for method, url, body in calls:
        response = client.request(method.upper(), url, json=body, headers=HEADERS)
        assert response.status_code == 200, (url, response.text)
    assert not cache.exists()
    for job_id in jobs:
        assert _plan(database, job_id) == ("wacht", "gpu", "av1_qsv", "gpu", None)
    for source, sha in sources:
        assert file_sha256(source) == sha


def _afgekeurd_naast_wachtende_cpu(
    client: TestClient, database: Database, configured: Settings, naam: str,
) -> tuple[int, int, Path]:
    """Afgekeurde GPU-job X en een daarna aangemaakte wachtende CPU-job N voor hetzelfde bestand."""
    source = copy_into_media(configured, mg_fixture("mg-dual-audio.mkv"), f"anime/S04/{naam}.mkv")
    afgekeurd = _create(client, source, f"{naam}-x")
    database.execute("UPDATE job SET status='mislukt',foutsoort='KwaliteitGpu',baan='gpu',"
                     "fout='Kwaliteit te laag: VMAF 80,1' WHERE id=?", (afgekeurd,))
    wachtend = _create(client, source, f"{naam}-n")
    assert _plan(database, wachtend)[:2] == ("wacht", "cpu")
    return afgekeurd, wachtend, source


def test_naar_gpu_vervangt_de_achtergebleven_wachtende_cpu_job_van_hetzelfde_bestand(
    mg_client: MgClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MG-138: de afgekeurde GPU-job liet een wachtende CPU-job achter; "Naar GPU" werd met
    "bewaakt dit bestand al met status wacht" overgeslagen. Nu neemt de afgekeurde job zijn
    plaats in en wordt de lege CPU-job afgebroken: één encode, geen voortgang verloren."""
    client, database, configured = mg_client
    afgekeurd, wachtend, source = _afgekeurd_naast_wachtende_cpu(
        client, database, configured, "vervang")
    before = file_sha256(source)
    _gpu_on(client, monkeypatch)

    response = client.post("/api/jobs/opnieuw-plannen",
                           json={"ids": [afgekeurd], "baan": "gpu"}, headers=HEADERS)

    assert response.status_code == 200, response.text
    body = response.json()
    assert not body["overgeslagen"], body
    assert body["gepland"][0]["vervangen"] == [wachtend]
    assert _plan(database, afgekeurd)[:3] == ("wacht", "gpu", "av1_qsv")
    oud = database.fetch_one("SELECT status,fout FROM job WHERE id=?", (wachtend,))
    assert oud is not None and oud["status"] == "afgebroken" and "Vervangen door" in oud["fout"]
    actief = database.fetch_all(
        "SELECT id FROM job WHERE bestand_id=(SELECT bestand_id FROM job WHERE id=?) "
        "AND status IN ('wacht','bezig','verifieren','wacht_op_commit')", (afgekeurd,))
    assert [int(r["id"]) for r in actief] == [afgekeurd]
    assert file_sha256(source) == before


def test_naar_gpu_schrijft_herplan_en_vervanging_in_een_transactie(
    mg_client: MgClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MG-140 S5: start de te vervangen job vlak vóór het schrijven, dan geeft "Naar GPU" 409
    en blijft ook het herplan van de afgekeurde job weg (voorheen al gecommit)."""
    client, database, configured = mg_client
    afgekeurd, wachtend, _source = _afgekeurd_naast_wachtende_cpu(
        client, database, configured, "eentransactie")
    _gpu_on(client, monkeypatch)
    voor = _plan(database, afgekeurd)
    from app import api as api_module

    def start_intussen(_pid: int | None) -> bool:
        database.execute("UPDATE job SET percent=5 WHERE id=?", (wachtend,))
        return False

    monkeypatch.setattr(api_module, "media_process_alive", start_intussen)
    response = client.post("/api/jobs/opnieuw-plannen",
                           json={"ids": [afgekeurd], "baan": "gpu"}, headers=HEADERS)
    assert response.status_code == 200, response.text
    overgeslagen = response.json()["overgeslagen"]
    assert overgeslagen and "intussen gestart" in str(overgeslagen), response.json()
    assert _plan(database, afgekeurd) == voor  # niets half geschreven
    oud = database.fetch_one("SELECT status,percent FROM job WHERE id=?", (wachtend,))
    assert oud is not None and oud["status"] == "wacht" and oud["percent"] == 5


def test_wachtende_cpu_job_met_voortgang_of_andere_afgekeurde_job_blijft_blokkeren(
    mg_client: MgClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, database, configured = mg_client
    afgekeurd, wachtend, _ = _afgekeurd_naast_wachtende_cpu(client, database, configured, "blok")
    _gpu_on(client, monkeypatch)
    database.execute("UPDATE job SET percent=40 WHERE id=?", (wachtend,))
    skipped = client.post("/api/jobs/opnieuw-plannen", json={"ids": [afgekeurd], "baan": "gpu"},
                          headers=HEADERS).json()["overgeslagen"]
    assert skipped[0]["id"] == afgekeurd
    assert f"Job {wachtend} bewaakt dit bestand al met status wacht" in skipped[0]["reden"]
    assert "voortgang" in skipped[0]["reden"]
    assert _plan(database, wachtend)[0] == "wacht"
    # geen kwaliteitsafkeuring (schijf vol) of geen GPU-keuze: ook geen vervanging
    database.execute("UPDATE job SET percent=0 WHERE id=?", (wachtend,))
    database.execute("UPDATE job SET foutsoort=NULL,fout='schijf vol' WHERE id=?", (afgekeurd,))
    skipped = client.post("/api/jobs/opnieuw-plannen", json={"ids": [afgekeurd], "baan": "gpu"},
                          headers=HEADERS).json()["overgeslagen"]
    assert "een dubbele encode is geblokkeerd" in skipped[0]["reden"]
    assert _plan(database, wachtend)[0] == "wacht"

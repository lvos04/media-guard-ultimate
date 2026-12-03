"""MG-138: een mislukte job die een latere job van hetzelfde bestand heeft opgelost (gecommit of
klaar) staat niet meer onder "Mislukt" (lijst, foutgroepen en teller)."""

from __future__ import annotations

import pytest
from conftest import mg_fixture
from fastapi.testclient import TestClient
from mg_helpers import FAST, HEADERS, copy_into_media

from app.config import Settings
from app.db import Database
from app.live import _queue_counts

pytestmark = pytest.mark.usefixtures("mg_testdata")


def _job(client: TestClient, configured: Settings, naam: str, poging: int = 1) -> int:
    source = copy_into_media(configured, mg_fixture("mg-dual-audio.mkv"), f"anime/S05/{naam}.mkv")
    response = client.post(
        "/api/mediaguard/v1/jobs",
        json={"source_path": str(source), "correlation_id": f"{naam}-{poging}",
              "media_ref": {"instance_id": "sonarr-anime", "kind": "episode_file",
                            "provider_id": 9}, "policy": FAST},
        headers=HEADERS)
    assert response.status_code == 201, response.text
    return int(response.json()["job_id"])


def test_opgeloste_mislukte_poging_staat_niet_meer_onder_mislukt(
    mg_client: tuple[TestClient, Database, Settings],
) -> None:
    client, database, configured = mg_client
    oud = _job(client, configured, "tanya")
    database.execute("UPDATE job SET status='mislukt',fout='Kwaliteit te laag' WHERE id=?", (oud,))
    nieuw = _job(client, configured, "tanya", 2)  # tweede poging, zelfde bestand
    database.execute("UPDATE job SET status='gecommit' WHERE id=?", (nieuw,))
    open_fout = _job(client, configured, "andere")
    database.execute("UPDATE job SET status='mislukt',fout='schijf vol' WHERE id=?", (open_fout,))

    mislukt = client.get("/api/jobs?status=mislukt", headers=HEADERS).json()
    assert [j["id"] for j in mislukt["items"]] == [open_fout] and mislukt["totaal"] == 1
    historie = client.get("/api/jobs?status=mislukt&opgevolgd=true", headers=HEADERS).json()
    assert sorted(j["id"] for j in historie["items"]) == sorted([oud, open_fout])
    assert [g["fout"] for g in client.get("/api/fouten", headers=HEADERS).json()["groepen"]] \
        == ["schijf vol"]
    assert _queue_counts(database)["fouten"] == 1
    # een latere mislukking na een gecommitte job blijft zichtbaar
    database.execute("UPDATE job SET status='mislukt',fout='later' WHERE id=?", (nieuw,))
    database.execute("UPDATE job SET status='gecommit' WHERE id=?", (oud,))
    assert nieuw in [j["id"] for j in
                     client.get("/api/jobs?status=mislukt", headers=HEADERS).json()["items"]]

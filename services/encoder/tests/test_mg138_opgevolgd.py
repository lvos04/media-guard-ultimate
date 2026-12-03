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
    database.execute("UPDATE job SET status='mislukt',fout='Kwaliteit te laag',"
                     "klaar_op='2026-12-01T10:00:00+00:00' WHERE id=?", (oud,))
    nieuw = _job(client, configured, "tanya", 2)  # tweede poging, zelfde bestand
    database.execute("UPDATE job SET status='gecommit',klaar_op='2026-12-01T12:00:00+00:00' "
                     "WHERE id=?", (nieuw,))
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
    database.execute("UPDATE job SET status='mislukt',fout='later',"
                     "klaar_op='2026-12-03T12:00:00+00:00' WHERE id=?", (nieuw,))
    database.execute("UPDATE job SET status='gecommit',klaar_op='2026-12-02T12:00:00+00:00' "
                     "WHERE id=?", (oud,))
    assert nieuw in [j["id"] for j in
                     client.get("/api/jobs?status=mislukt", headers=HEADERS).json()["items"]]


def test_oudere_job_gecommit_na_naar_gpu_verbergt_de_latere_mislukte_job(
    mg_client: tuple[TestClient, Database, Settings],
) -> None:
    """Review: job 10 (oud) wordt na "Naar GPU" gecommit, job 11 (nieuwer) mislukte eerder:
    het bestand is gecommit, dus staat 11 niet meer onder Mislukt (volgorde op tijd, niet id)."""
    client, database, configured = mg_client
    oud = _job(client, configured, "volgorde")
    database.execute("UPDATE job SET status='mislukt',fout='x',"
                     "klaar_op='2026-12-01T10:00:00+00:00' WHERE id=?", (oud,))
    nieuw = _job(client, configured, "volgorde", 2)
    database.execute("UPDATE job SET status='mislukt',fout='y',"
                     "klaar_op='2026-12-01T11:00:00+00:00' WHERE id=?", (nieuw,))
    assert client.get("/api/jobs?status=mislukt", headers=HEADERS).json()["totaal"] == 2
    database.execute("UPDATE job SET status='gecommit',klaar_op='2026-12-02T09:00:00+00:00' "
                     "WHERE id=?", (oud,))
    assert client.get("/api/jobs?status=mislukt", headers=HEADERS).json()["totaal"] == 0
    assert _queue_counts(database)["fouten"] == 0


def test_opgevolgd_telling_blijft_snel_bij_veel_jobs(
    mg_client: tuple[TestClient, Database, Settings],
) -> None:
    """Geen index op job(bestand_id): 20k jobs (1k mislukt) moeten ruim binnen 1 s tellen
    (de gecorreleerde EXISTS deed daar >1 s over, kwadratisch)."""
    import time

    client, database, configured = mg_client
    seed = _job(client, configured, "prestatie")
    row = database.fetch_one("SELECT besluit_id,bestand_id FROM job WHERE id=?", (seed,))
    assert row is not None
    with database.connection() as conn:
        conn.executemany(
            "INSERT INTO job(besluit_id,bestand_id,baan,status,prioriteit,klaar_op) "
            "VALUES (?,?,'cpu',?,0,?)",
            [(row["besluit_id"], row["bestand_id"],
              "mislukt" if n % 20 == 0 else "gecommit", f"2026-12-01T00:{n % 60:02d}:00+00:00")
             for n in range(20000)])
        conn.commit()
    start = time.monotonic()
    _queue_counts(database)
    client.get("/api/jobs?status=mislukt", headers=HEADERS)
    assert time.monotonic() - start < 1.0


def test_klaar_op_met_spatie_en_t_vergelijkt_op_tijd(
    mg_client: tuple[TestClient, Database, Settings],
) -> None:
    """Migraties schrijven 'YYYY-MM-DD HH:MM:SS', de code isoformat met 'T': zelfde dag, ander
    tijdstip moet op tijd vergeleken worden, niet op het scheidingsteken."""
    client, database, configured = mg_client
    oud = _job(client, configured, "spatie")
    database.execute("UPDATE job SET status='mislukt',fout='x',"
                     "klaar_op='2026-12-01T10:00:00+00:00' WHERE id=?", (oud,))
    nieuw = _job(client, configured, "spatie", 2)
    # 09:00 met spatie is eerder dan 10:00 met 'T': de mislukte job is dan niet opgevolgd
    database.execute("UPDATE job SET status='gecommit',klaar_op='2026-12-01 09:00:00' WHERE id=?",
                     (nieuw,))
    assert oud in [j["id"] for j in
                   client.get("/api/jobs?status=mislukt", headers=HEADERS).json()["items"]]
    database.execute("UPDATE job SET klaar_op='2026-12-01 11:00:00' WHERE id=?", (nieuw,))
    assert oud not in [j["id"] for j in
                       client.get("/api/jobs?status=mislukt", headers=HEADERS).json()["items"]]

"""Gebruikersrapport 1.3.5/1.2.2: de knoppen "Naar GPU" en "Naar CPU" van de AV1-wachtrij.

Geen nagebootste engine: de verzoeken van de pagina gaan door de echte core-app (login, CSRF,
gateway ``/api/v1/encoder/*``) naar de echte engine-app met een testdatabase. De bron wordt
nooit aangeraakt. Draait alleen waar ook mediaguard-core is geïnstalleerd."""

from __future__ import annotations

import secrets
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import MG_TOKEN, mg_fixture
from fastapi.testclient import TestClient
from mg_helpers import copy_into_media
from test_herplannen import _create, _gpu_on, _plan

from app.vervanging import file_sha256

pytest.importorskip("mediaguard.app")
pytestmark = pytest.mark.usefixtures("mg_testdata")


@pytest.fixture
def web(mg_client: Any, tmp_path: Path) -> Iterator[TestClient]:
    """Een ingelogde core-client waarvan de gateway rechtstreeks de engine-app aanroept."""
    from mediaguard.app import create_app
    from mediaguard.config import load_settings

    engine = mg_client[0].app
    settings = load_settings(data_dir=tmp_path / "core", staging_dir=tmp_path / "stg",
                             quarantine_dir=tmp_path / "kwar", start_background=False,
                             internal_token=MG_TOKEN)
    core = create_app(settings)
    core.state.ctx.services["encoder_transport"] = httpx.ASGITransport(app=engine)
    with TestClient(core) as client:
        login = client.post("/api/v1/auth/setup",
                            json={"username": "admin", "password": secrets.token_urlsafe(20)})
        assert login.status_code == 200, login.text
        client.headers["X-CSRF-Token"] = login.json()["csrf_token"]
        yield client
    core.state.ctx.db.close()


def _knop(web: TestClient, job_ids: dict[str, int], target: str) -> list[httpx.Response]:
    """Wat de pagina doet: wachtend via PATCH, mislukt via opnieuw plannen met de baan."""
    return [
        web.patch(f"/api/v1/encoder/jobs/{job_ids['wacht']}", json={"baan": target}),
        web.post("/api/v1/encoder/jobs/opnieuw-plannen",
                 json={"ids": [job_ids["mislukt"]], "baan": target}),
    ]


def test_naar_gpu_en_naar_cpu_via_core_gateway_en_engine(
    web: TestClient, mg_client: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, database, configured = mg_client
    jobs: dict[str, int] = {}
    sources = []
    for naam in ("wacht", "mislukt"):
        source = copy_into_media(configured, mg_fixture("mg-dual-audio.mkv"),
                                 f"anime/S01/{naam}.mkv")
        sources.append((source, file_sha256(source)))
        jobs[naam] = _create(client, source, f"knop-{naam}")
    database.execute("UPDATE job SET commando='ffmpeg -c:v libsvtav1 oud'")
    database.execute("UPDATE job SET status='mislukt',fout='Kwaliteit te laag: VMAF 81,2' "
                     "WHERE id=?", (jobs["mislukt"],))
    _gpu_on(client, monkeypatch)

    for response in _knop(web, jobs, "gpu"):
        assert response.status_code == 200, response.text
    for job_id in jobs.values():
        assert _plan(database, job_id) == ("wacht", "gpu", "av1_qsv", "gpu", None)

    # terug naar de CPU: de mislukte job is weer afgekeurd, de andere wacht nog
    database.execute("UPDATE job SET status='mislukt',fout='Kwaliteit te laag: VMAF 80' "
                     "WHERE id=?", (jobs["mislukt"],))
    for response in _knop(web, jobs, "cpu"):
        assert response.status_code == 200, response.text
    for job_id in jobs.values():
        assert _plan(database, job_id) == ("wacht", "cpu", "libsvtav1", "cpu", None)

    # een lopende of klare job kan niet; de reden komt via de gateway terug
    database.execute("UPDATE job SET status='bezig' WHERE id=?", (jobs["wacht"],))
    busy = web.patch(f"/api/v1/encoder/jobs/{jobs['wacht']}", json={"baan": "gpu"})
    assert busy.status_code == 409 and "wachtende job" in busy.text
    for source, before in sources:
        assert file_sha256(source) == before

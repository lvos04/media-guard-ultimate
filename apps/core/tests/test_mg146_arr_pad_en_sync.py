"""MG-146 punt 4: actueel pad bij Sonarr/Radarr tijdens de interleave-scan, automatische
volledige sync na mislukte syncs en de volledige sync per instantie via de API."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from test_mg144_interleave_herstel import _draai, _per_pad, fx  # noqa: F401

from mediaguard.encoding import interleave as il
from mediaguard.library import sync as libsync


def _uur(uren: float) -> str:
    return (datetime.now(UTC) + timedelta(hours=uren)).isoformat(timespec="seconds")


class FakeSonarr:
    """Minimale Sonarr: hoofdmap, bestand per id en aflevering → bestand-id."""

    def __init__(self, lib: Path) -> None:
        self.lib = lib
        self.bestanden: dict[int, dict[str, Any]] = {}
        self.afleveringen: dict[int, int] = {}
        self.stuk = False
        self.aanroepen: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        pad = request.url.path.removeprefix("/api/v3/")
        self.aanroepen.append(pad)
        if self.stuk:
            raise httpx.ConnectError("onbereikbaar")
        if pad == "rootfolder":
            return httpx.Response(200, json=[{"path": str(self.lib), "accessible": True}])
        soort, _, nr = pad.partition("/")
        if soort == "episodefile" and int(nr) in self.bestanden:
            return httpx.Response(200, json=self.bestanden[int(nr)])
        if soort == "episode" and int(nr) in self.afleveringen:
            return httpx.Response(200, json={"id": int(nr),
                                             "episodeFileId": self.afleveringen[int(nr)]})
        return httpx.Response(404, json={"message": "NotFound"})


def _instanties(ctx) -> None:  # type: ignore[no-untyped-def]
    from mediaguard.db import utcnow

    for iid, app in (("sonarr-series", "sonarr"), ("radarr-films", "radarr")):
        ctx.db.execute("INSERT INTO instances(id,app,media_type,name,url,created_at,updated_at) "
                       "VALUES (?,?,'tv',?,'http://x',?,?) ON CONFLICT DO NOTHING",
                       (iid, app, iid, utcnow(), utcnow()))


def _sonarr(ctx, fx) -> FakeSonarr:  # noqa: F811
    _, kapot, _, _ = fx
    _instanties(ctx)
    fake = FakeSonarr(kapot.parent.parent.parent)
    ctx.services.setdefault("arr_transports", {})["sonarr-series"] = httpx.MockTransport(fake)
    ctx.services["arr_client_options"] = {"retries": 0, "backoff": 0.0}
    ctx.db.execute("INSERT INTO lib_episodes(instance_id,provider_id,series_provider_id,"
                   "season_number,episode_number,episode_file_id,synced_at) "
                   "VALUES ('sonarr-series',500,5,1,1,77,'t')")
    return fake


async def _scan(client, ctx) -> None:
    client.post("/api/v1/encoding/interleave/scan")
    await _draai(ctx)


async def test_hernoemd_bestand_wordt_via_bestand_id_gevonden_en_gescand(client, ctx, fx):  # noqa: F811
    nep, kapot, heel, h264 = fx
    fake = _sonarr(ctx, fx)
    nieuw = kapot.with_name("Show - S01E01 [Bluray-1080p][AV1].mkv")
    kapot.rename(nieuw)
    fake.bestanden[77] = {"id": 77, "path": str(nieuw), "mediaInfo": {"videoCodec": "AV1"}}
    nep.uitslag[str(nieuw)] = {"status": "afwijkend", "max_offset_s": 12.0, "toelichting": "x"}
    await _scan(client, ctx)
    rijen = _per_pad(ctx)
    assert str(kapot) not in rijen
    assert (rijen[str(nieuw)]["status"], rijen[str(nieuw)]["max_offset_s"]) == ("afwijkend", 12.0)
    assert str(nieuw) in nep.gecontroleerd
    lib = ctx.db.fetch_one("SELECT path FROM lib_files WHERE provider_id=77")
    assert lib["path"] == str(nieuw)  # bibliotheekcache bijgewerkt
    assert "episode/500" not in fake.aanroepen  # bestand-id volstond


async def test_opnieuw_gedownload_bestand_wordt_via_aflevering_gevonden(client, ctx, fx):  # noqa: F811
    nep, kapot, heel, h264 = fx
    fake = _sonarr(ctx, fx)
    nieuw = kapot.with_name("Show - S01E01 [WEB-1080p][AV1].mkv")
    kapot.rename(nieuw)
    fake.bestanden[88] = {"id": 88, "path": str(nieuw), "mediaInfo": {"videoCodec": "AV1"}}
    fake.afleveringen[500] = 88  # oud bestand-id 77 geeft 404
    await _scan(client, ctx)
    rij = _per_pad(ctx)[str(nieuw)]
    assert (rij["status"], rij["provider_id"]) == ("ok", "88")
    assert str(nieuw) in nep.gecontroleerd
    assert fake.aanroepen.count("rootfolder") == 1


async def test_vervangen_door_niet_av1_wordt_niet_gelezen(client, ctx, fx):  # noqa: F811
    nep, kapot, heel, h264 = fx
    fake = _sonarr(ctx, fx)
    nieuw = kapot.with_name("Show - S01E01 [H264].mkv")
    kapot.rename(nieuw)
    fake.bestanden[88] = {"id": 88, "path": str(nieuw), "mediaInfo": {"videoCodec": "h264"}}
    fake.afleveringen[500] = 88
    await _scan(client, ctx)
    assert _per_pad(ctx)[str(nieuw)]["status"] == "ok"
    assert str(nieuw) not in nep.gecontroleerd


async def test_echt_weg_blijft_ontbrekend_en_scan_gaat_door(client, ctx, fx):  # noqa: F811
    nep, kapot, heel, h264 = fx
    fake = _sonarr(ctx, fx)
    kapot.unlink()
    await _scan(client, ctx)
    rijen = _per_pad(ctx)
    assert rijen[str(kapot)]["status"] == "ontbrekend"
    assert rijen[str(kapot)]["toelichting"] == il.REDEN_WEG
    assert rijen[str(heel)]["status"] == "ok"  # de rest is gewoon gescand
    assert fake.aanroepen.count("rootfolder") == 1


async def test_onbereikbare_instantie_geeft_duidelijke_reden_zonder_te_crashen(client, ctx, fx):  # noqa: F811
    nep, kapot, heel, h264 = fx
    fake = _sonarr(ctx, fx)
    fake.stuk = True
    kapot.unlink()
    heel.unlink()  # twee ontbrekende bestanden: de instantie wordt maar één keer geprobeerd
    await _scan(client, ctx)
    rijen = _per_pad(ctx)
    assert rijen[str(kapot)]["toelichting"] == il.REDEN_ONBEREIKBAAR
    assert rijen[str(heel)]["status"] == "ontbrekend"
    assert len(fake.aanroepen) == 2  # één hoofdmapaanvraag + één bestandsaanvraag, daarna rust


# -- automatische volledige sync -------------------------------------------------------------
async def _sync(ctx, monkeypatch, **kw) -> list[bool]:  # type: ignore[no-untyped-def]
    _instanties(ctx)
    uit: list[bool] = []

    async def nep_sonarr(ctx_, iid, marker, *, full=True):  # type: ignore[no-untyped-def]
        uit.append(full)
        return {"failed_items": []}

    async def nep_meta(ctx_, iid):  # type: ignore[no-untyped-def]
        return {}

    monkeypatch.setattr(libsync, "_sync_sonarr", nep_sonarr)
    monkeypatch.setattr("mediaguard.instances.service.refresh_metadata", nep_meta)
    await libsync.sync_instance(ctx, "sonarr-series", refresh_wanted=False, **kw)
    return uit


async def test_na_mislukte_sync_volgt_eenmalig_een_volledige(ctx, monkeypatch):  # noqa: F811
    ctx.state_set("library_full_sync:sonarr-series", {"at": _uur(-1)})  # recent volledig
    assert await _sync(ctx, monkeypatch, full=False) == [False]
    ctx.db.execute("INSERT INTO library_sync_runs(instance_id,started_at,status) "
                   "VALUES ('sonarr-series',?,'failed')", (_uur(-0.5),))
    assert await _sync(ctx, monkeypatch) == [True]  # automatisch (None)
    assert await _sync(ctx, monkeypatch, full=False) == [False]  # daarna weer incrementeel


async def test_terugwerkend_mislukte_job_zonder_latere_volledige_sync(ctx, monkeypatch):  # noqa: F811
    ctx.state_set("library_full_sync:sonarr-series", {"at": _uur(-10)})
    ctx.db.execute("INSERT INTO jobs(job_type,status,instance_id,created_at,started_at) "
                   "VALUES ('library.sync','failed','sonarr-series',?,?)", (_uur(-5), _uur(-5)))
    assert await _sync(ctx, monkeypatch, full=False) == [True]
    assert await _sync(ctx, monkeypatch, full=False) == [False]


async def test_mislukking_van_voor_de_laatste_volledige_sync_telt_niet(ctx, monkeypatch):  # noqa: F811
    ctx.db.execute("INSERT INTO library_sync_runs(instance_id,started_at,status) "
                   "VALUES ('sonarr-series',?,'failed')", (_uur(-10),))
    ctx.state_set("library_full_sync:sonarr-series", {"at": _uur(-1)})
    assert await _sync(ctx, monkeypatch, full=False) == [False]
    # een andere instantie zonder fouten blijft ongemoeid
    assert libsync._full_gemist(ctx, "radarr-films") is False


# -- API: volledige sync per instantie --------------------------------------------------------
def _payloads(ctx) -> list[dict[str, Any]]:  # type: ignore[no-untyped-def]
    import json

    return [{"i": r["instance_id"], **json.loads(r["payload"])} for r in ctx.db.fetch_dicts(
        "SELECT instance_id,payload FROM jobs WHERE job_type='library.sync' ORDER BY id")]


def test_api_volledige_sync_voor_een_instantie(client, ctx):  # noqa: F811
    _instanties(ctx)
    r = client.post("/api/v1/library/sync?instance_id=sonarr-series&full=true")
    assert r.status_code == 200 and list(r.json()["queued"]) == ["sonarr-series"]
    assert _payloads(ctx)[-1] == {"i": "sonarr-series", "full": True}
    client.post("/api/v1/library/sync?instance_id=radarr-films&full=false")
    assert _payloads(ctx)[-1] == {"i": "radarr-films", "full": False}
    client.post("/api/v1/library/sync?instance_id=radarr-films")  # achterwaarts compatibel
    assert _payloads(ctx)[-1] == {"i": "radarr-films", "full": True}
    assert client.post("/api/v1/library/sync?instance_id=bestaat-niet&full=true"
                       ).status_code == 404


async def test_radarr_film_opnieuw_gedownload_wordt_via_film_gevonden(client, ctx, fx):  # noqa: F811
    nep, kapot, heel, h264 = fx
    _instanties(ctx)
    nieuw = heel.with_name("Film (2020) [WEB-2160p][AV1].mkv")
    heel.rename(nieuw)
    ctx.db.execute("UPDATE lib_files SET kind='movie', instance_id='radarr-films', "
                   "owner_provider_id=900, provider_id=78 WHERE path=?", (str(heel),))
    gezien: list[str] = []

    def radarr(request: httpx.Request) -> httpx.Response:
        pad = request.url.path.removeprefix("/api/v3/")
        gezien.append(pad)
        if pad == "rootfolder":
            return httpx.Response(200, json=[{"path": str(heel.parent.parent), "accessible": True}])
        if pad == "moviefile" and request.url.params.get("movieId") == "900":
            return httpx.Response(200, json=[{"id": 99, "path": str(nieuw),
                                              "mediaInfo": {"videoCodec": "AV1"}}])
        return httpx.Response(404, json={"message": "NotFound"})  # moviefile/78 is weg

    ctx.services.setdefault("arr_transports", {})["radarr-films"] = httpx.MockTransport(radarr)
    ctx.services["arr_client_options"] = {"retries": 0, "backoff": 0.0}
    await _scan(client, ctx)
    rij = _per_pad(ctx)[str(nieuw)]
    assert (rij["status"], rij["provider_id"]) == ("ok", "99")
    assert str(heel) not in _per_pad(ctx) and str(nieuw) in nep.gecontroleerd
    assert gezien == ["rootfolder", "moviefile/78", "moviefile"]


async def test_partial_volledige_sync_zet_de_marker_ook(ctx, monkeypatch):  # noqa: F811
    """I2: een serie die blijft falen (partial) maakt niet elke incrementele sync volledig."""
    _instanties(ctx)
    ctx.state_set("library_full_sync:sonarr-series", {"at": _uur(-30)})

    async def nep_sonarr(ctx_, iid, marker, *, full=True):  # type: ignore[no-untyped-def]
        return {"failed_items": ["serie 1"]}

    async def nep_meta(ctx_, iid):  # type: ignore[no-untyped-def]
        return {}

    monkeypatch.setattr(libsync, "_sync_sonarr", nep_sonarr)
    monkeypatch.setattr("mediaguard.instances.service.refresh_metadata", nep_meta)
    await libsync.sync_instance(ctx, "sonarr-series", refresh_wanted=False, full=True)
    assert ctx.db.fetch_one("SELECT status FROM library_sync_runs ORDER BY id DESC")[0] == "partial"
    assert libsync._full_due(ctx, "sonarr-series") is False
    assert libsync._full_gemist(ctx, "sonarr-series") is False

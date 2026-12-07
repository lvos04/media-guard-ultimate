"""MG-144: Sonarr manualimport gaf DirectoryNotFoundException op /data/media/tv/... terwijl de
echte map /data/Media/TV is. MediaGuard moet het echte, hoofdlettergevoelige pad gebruiken."""

from __future__ import annotations

from test_arr_fakes import FakeArr, b1ctx, make_episode, make_series, wire  # noqa: F401

from mediaguard.arr.client import real_path
from mediaguard.library.sync import sync_instance
from mediaguard.provisioning.engine import set_instance_defaults
from mediaguard.wanted.diagnosis import diagnose

TWEELING = [
    # verouderde map uit het sjabloon: staat nog in Sonarr, bestaat niet op schijf (Linux)
    {"id": 1, "path": "/data/media/tv/", "accessible": False},
    {"id": 2, "path": "/data/Media/TV/", "accessible": True},
]


def test_real_path_kiest_de_echte_map():
    assert real_path(TWEELING, "/data/media/tv") == "/data/Media/TV"
    assert real_path(TWEELING, "/data/media/tv/Severance") == "/data/Media/TV/Severance"
    assert real_path(TWEELING, "/data/Media/TV/Severance/") == "/data/Media/TV/Severance"
    # geen tweeling of onbekende map: ongewijzigd laten
    assert real_path(TWEELING, "/data/media/tvx/Show") == "/data/media/tvx/Show"
    assert real_path([{"path": "/tv/", "accessible": False}], "/tv/A") == "/tv/A"
    # bestaan beide echt, dan blijft het exacte pad staan
    beide = [{"path": "/data/media/tv", "accessible": True}, *TWEELING[1:]]
    assert real_path(beide, "/data/media/tv/A") == "/data/media/tv/A"


def test_serie_toevoegen_gebruikt_echte_map(client, ctx):  # type: ignore[no-untyped-def]
    fake = wire(ctx, "sonarr-series", FakeArr("sonarr"))
    fake.root_folders = [dict(r) for r in TWEELING]
    ctx.db.execute("UPDATE instances SET default_root_folder='/data/media/tv', "
                   "default_quality_profile_id=1 WHERE id='sonarr-series'")
    r = client.post("/api/v1/instances/sonarr-series/series", json={"tvdb_id": 424242})
    assert r.status_code == 201, r.text
    added = fake.calls_to("POST", "/api/v3/series")[-1][3]
    assert added["rootFolderPath"] == "/data/Media/TV"


async def test_standaardmap_wordt_echte_map(client, ctx):  # type: ignore[no-untyped-def]
    fake = wire(ctx, "sonarr-series", FakeArr("sonarr"))
    fake.root_folders = [dict(r) for r in TWEELING]
    ctx.db.execute("UPDATE instances SET default_root_folder='/data/media/tv' "
                   "WHERE id='sonarr-series'")
    await set_instance_defaults(ctx, "sonarr-series")
    row = ctx.db.fetch_one("SELECT default_root_folder FROM instances WHERE id='sonarr-series'")
    assert row["default_root_folder"] == "/data/Media/TV"


async def test_manualimport_krijgt_echte_map(b1ctx):  # type: ignore[no-untyped-def]  # noqa: F811
    fake = FakeArr("sonarr")
    fake.root_folders = [dict(r) for r in TWEELING]
    fake.add_series(make_series(1, "Severance", 371980, root="/data/media/tv/"),
                    [make_episode(11, 1, 1, 2, aired_days=-10)])
    wire(b1ctx, "sonarr-series", fake)
    await sync_instance(b1ctx, "sonarr-series")
    wid = int(b1ctx.db.fetch_one("SELECT id FROM wanted_items WHERE provider_id=11")["id"])
    await diagnose(b1ctx, wid)
    folders = [c[2].get("folder") for c in fake.calls_to("GET", "/api/v3/manualimport")]
    assert folders == ["/data/Media/TV/Severance"]

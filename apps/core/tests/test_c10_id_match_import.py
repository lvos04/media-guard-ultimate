"""Sonarr 'matched to series by ID, automatic import not possible': zelf importeren."""

import contextlib

import pytest

from mediaguard.activity import manual_import as mi
from mediaguard.activity.api import needs_manual_import
from mediaguard.db import utcnow
from mediaguard.downloads.failures import refusal_reason

SONARR_MSG = "Found matching series via grab history, but release was matched to series by " \
             "ID. Automatic import is not possible."
SONARR_MSG2 = "release was matched to series by ID, automatic import not possible"
BENIGN = [{"reason": SONARR_MSG2}]


class Fake:
    app = "sonarr"

    def __init__(self, items, episodes=None):
        self.items, self.episodes, self.posts = items, episodes or [], []

    async def get(self, path, **params):
        if path == "manualimport":
            return self.items
        if path == "episode":
            return self.episodes
        if path.startswith("command/"):
            return {"status": "completed"}
        if path == "history":  # elke verstuurde file is echt geïmporteerd
            return {"records": [{"eventType": "downloadFolderImported",
                                 "downloadId": params["downloadId"], "date": utcnow()}
                                for p in self.posts for _ in p["files"]]}
        raise AssertionError(path)

    async def post(self, path, body):
        self.posts.append(body)
        return {"id": 5}


def _patch(monkeypatch, fake):
    @contextlib.asynccontextmanager
    async def client(_ctx, _iid, **_kw):
        yield fake

    monkeypatch.setattr(mi, "arr_client", client)


def test_detection_variants():
    for m in (SONARR_MSG, SONARR_MSG2,
              "Found matching movie via grab history, but release was matched to movie by "
              "ID. Manual Import required."):
        assert needs_manual_import([m])
        assert refusal_reason([m]) is None
    assert not needs_manual_import(["Not an upgrade for existing episode file(s)"])


def test_absolute_number_parsing():
    assert mi.absolute_number("/dl/[SubsPlease] Dragon Quest Dai - 017 (1080p).mkv") == 17
    assert mi.absolute_number("/dl/Dai [012] [1080p x265].mkv") == 12
    assert mi.absolute_number("/dl/Show.S01E05.1080p.mkv") is None


@pytest.mark.asyncio
async def test_standard_season_episode_match(ctx, monkeypatch):
    fake = Fake([{"path": "/dl/Show.S01E05.mkv", "series": {"id": 3},
                  "episodes": [{"id": 105}], "rejections": BENIGN}])
    _patch(monkeypatch, fake)
    res = await mi.try_import(ctx, "sonarr-series", "abc", series_id=3, episode_ids=[105],
                              actor="t")
    assert res["imported"] and fake.posts[0]["files"][0]["episodeIds"] == [105]


@pytest.mark.asyncio
async def test_anime_absolute_numbering(ctx, monkeypatch):
    eps = [{"id": 900 + n, "absoluteEpisodeNumber": n} for n in range(1, 30)]
    fake = Fake([{"path": "/dl/[Grp] Dragon Quest Dai - 017 [1080p].mkv",
                  "series": {"id": 9}, "episodes": [], "rejections": BENIGN}], eps)
    _patch(monkeypatch, fake)
    res = await mi.try_import(ctx, "sonarr-anime", "dai", series_id=9, actor="t")
    assert res["imported"] and fake.posts[0]["files"][0]["episodeIds"] == [917]


@pytest.mark.asyncio
async def test_season_pack_file_by_file(ctx, monkeypatch):
    items = [{"path": f"/dl/pack/Show.S01E0{n}.mkv", "series": {"id": 3},
              "episodes": [{"id": 100 + n}], "rejections": BENIGN} for n in (1, 2, 3)]
    items.append({"path": "/dl/pack/sample.mkv", "series": {"id": 3}, "episodes": []})
    fake = Fake(items)
    _patch(monkeypatch, fake)
    res = await mi.try_import(ctx, "sonarr-series", "pack", series_id=3,
                              episode_ids=[101, 102, 103], actor="t")
    assert res["imported"] and res["count"] == 3
    assert [f["episodeIds"] for f in fake.posts[0]["files"]] == [[101], [102], [103]]


@pytest.mark.asyncio
async def test_ambiguous_not_imported(ctx, monkeypatch):
    # Sonarr zegt aflevering 105, absoluut nummer zegt 917: zonder AI overslaan
    eps = [{"id": 917, "absoluteEpisodeNumber": 17}]
    fake = Fake([{"path": "/dl/Show - 017.mkv", "series": {"id": 3},
                  "episodes": [{"id": 105}], "rejections": BENIGN}], eps)
    _patch(monkeypatch, fake)
    res = await mi.try_import(ctx, "sonarr-series", "x", series_id=3, actor="t")
    assert not res["imported"] and fake.posts == []
    # bestand zonder enige afleveringskoppeling
    fake = Fake([{"path": "/dl/random.mkv", "series": {"id": 3}, "episodes": []}])
    _patch(monkeypatch, fake)
    assert not (await mi.try_import(ctx, "sonarr-series", "y", series_id=3,
                                    actor="t"))["imported"]


@pytest.mark.asyncio
async def test_real_rejection_blocks(ctx, monkeypatch):
    fake = Fake([{"path": "/dl/Show.S01E05.mkv", "series": {"id": 3},
                  "episodes": [{"id": 105}],
                  "rejections": [{"reason": "Not an upgrade for existing episode file(s)"}]}])
    _patch(monkeypatch, fake)
    res = await mi.try_import(ctx, "sonarr-series", "abc", series_id=3, actor="t")
    assert not res["imported"] and fake.posts == []


@pytest.mark.asyncio
async def test_episode_outside_grab_not_imported(ctx, monkeypatch):
    fake = Fake([{"path": "/dl/Show.S01E06.mkv", "series": {"id": 3},
                  "episodes": [{"id": 106}], "rejections": BENIGN}])
    _patch(monkeypatch, fake)
    res = await mi.try_import(ctx, "sonarr-series", "abc", series_id=3, episode_ids=[105],
                              actor="t")
    assert not res["imported"]


# -- MG-AFL: Black Clover, TVDB-seizoen 1 = afl. 1-170, seizoen 2 (2026) = #171-… ------------
# Oude S02E06 heet nu S01E57; het nieuwe S02E06 is absoluut #176.
BC_EPS = [{"id": 1000 + n, "seasonNumber": 1, "episodeNumber": n, "absoluteEpisodeNumber": n}
          for n in (6, 57)] + [{"id": 2006, "seasonNumber": 2, "episodeNumber": 6,
                                "absoluteEpisodeNumber": 176}]


def _bc(path, parsed=(2006,)):
    return Fake([{"path": path, "series": {"id": 40}, "episodes": [{"id": i} for i in parsed],
                  "rejections": BENIGN}], BC_EPS)


def _ai(monkeypatch, outcome):
    """Nep-provider: AI staat aan en geeft ``outcome`` terug; telt de aanroepen."""
    from mediaguard import automation
    from mediaguard.ai import service as ai

    calls = []

    async def fake_call(_ctx, **kw):
        calls.append(kw)
        return outcome
    monkeypatch.setattr(automation, "ai_ready", lambda _ctx: ("anthropic", "nepmodel"))
    monkeypatch.setattr(ai, "call_structured", fake_call)
    return calls


@pytest.mark.asyncio
async def test_black_clover_absolute_number_of_other_season_not_imported(ctx, monkeypatch):
    # ID-match: Sonarr koppelt de download aan S02E06 (#176), maar het bestand is #57
    from mediaguard.ai import service as ai

    calls = _ai(monkeypatch, ai.CallOutcome(ok=True, data={"choice": "2006", "confidence": 1,
                                                           "reason_nl": "x"}))
    fake = _bc("/dl/[Grp] Black Clover - 57 (1080p).mkv")
    _patch(monkeypatch, fake)
    res = await mi.try_import(ctx, "sonarr-anime", "bc", series_id=40, episode_ids=[2006],
                              actor="t")
    assert not res["imported"] and fake.posts == []
    assert "S01E57" in res["reason_nl"] and "verkeerde aflevering" in res["reason_nl"]
    assert calls == []  # deterministisch duidelijk: geen AI


def _grabbed(ctx, download_id, title, published):
    """Grab + pre-grab-beslissing met vastgelegde publicatiedatum (zoals de hook dat doet)."""
    import json

    ctx.db.execute(
        "INSERT INTO release_provenance(instance_id,event_type,download_id,release_title,"
        "idempotency_key,received_at) VALUES ('sonarr-anime','Grab',?,?,?,?)",
        (download_id, title, f"k-{download_id}", utcnow()))
    ctx.db.execute(
        "INSERT INTO hook_decisions(ts,instance_id,hook,release_title,decision,details_json) "
        "VALUES (?,'sonarr-anime','pre_grab',?,'accept',?)",
        (utcnow(), title, json.dumps({"published": published.isoformat(timespec="seconds")})))


def _aired(eps, when):
    stamp = when.isoformat(timespec="seconds").replace("+00:00", "Z")
    return [{**e, "airDateUtc": stamp} if e["id"] == 2006 else e for e in eps]


@pytest.mark.asyncio
async def test_black_clover_season_relative_number_imported_without_ai(ctx, monkeypatch):
    # 'S2 - 06' telt pas als zeker als de release aantoonbaar na de uitzending verscheen
    from datetime import UTC, datetime, timedelta

    from mediaguard.ai import service as ai

    calls = _ai(monkeypatch, ai.CallOutcome(ok=True, data={"choice": "overslaan",
                                                           "confidence": 1, "reason_nl": "x"}))
    now = datetime.now(UTC)
    title = "[Grp] Black Clover S2 - 06 (1080p)"
    _grabbed(ctx, "bc2", title, now - timedelta(days=1))
    fake = Fake(_bc(f"/dl/{title}.mkv").items, _aired(BC_EPS, now - timedelta(days=2)))
    _patch(monkeypatch, fake)
    res = await mi.try_import(ctx, "sonarr-anime", "bc2", series_id=40, episode_ids=[2006],
                              actor="t")
    assert res["imported"] and fake.posts[0]["files"][0]["episodeIds"] == [2006]
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("published_days", [None, 8 * 365])
async def test_season_mark_without_fresh_date_goes_to_ai(ctx, monkeypatch, published_days):
    # oude fansubnaam 'S2 - 06' (2018-indeling: nu S01E57) zonder of met oude datum: twijfel,
    # nooit deterministisch het nieuwe S02E06 (proef D van de review)
    from datetime import UTC, datetime, timedelta

    calls = _ai(monkeypatch, None)  # AI geeft geen antwoord → overslaan
    now = datetime.now(UTC)
    title = "[Grp] Black Clover S2 - 06 (1080p)"
    if published_days is not None:
        _grabbed(ctx, "d1", title, now - timedelta(days=published_days))
    fake = Fake(_bc(f"/dl/{title}.mkv").items, _aired(BC_EPS, now - timedelta(days=2)))
    _patch(monkeypatch, fake)
    res = await mi.try_import(ctx, "sonarr-anime", "d1", series_id=40, episode_ids=[2006],
                              actor="t")
    assert len(calls) == 1 and not res["imported"] and fake.posts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("data,imported", [
    ({"choice": "2006", "confidence": 0.9, "reason_nl": "seizoen 2"}, True),
    ({"choice": "2006", "confidence": 0.3, "reason_nl": "geen idee"}, False),
    ({"choice": "1057", "confidence": 1.0, "reason_nl": "verzonnen"}, False),
    (None, False),
])
async def test_ambiguous_number_decided_by_ai(ctx, monkeypatch, data, imported):
    # '- 06' zonder seizoen in de grab: S01E06 (#6) of S02E06 (per seizoen) passen allebei
    from mediaguard.ai import service as ai

    outcome = ai.CallOutcome(ok=True, data=data) if data else \
        ai.CallOutcome(ok=False, error_kind="budget_exceeded")
    calls = _ai(monkeypatch, outcome)
    fake = _bc("/dl/[Grp] Black Clover - 06 (1080p).mkv")
    _patch(monkeypatch, fake)
    res = await mi.try_import(ctx, "sonarr-anime", f"bc-{imported}-{bool(data)}",
                              series_id=40, actor="t")
    assert len(calls) == 1
    assert res["imported"] is imported
    if imported:
        assert fake.posts[0]["files"][0]["episodeIds"] == [2006]
    else:
        assert fake.posts == [] and res["reason_nl"]


def test_fits_number():
    by_id = {e["id"]: e for e in BC_EPS}
    assert mi._fits_number([2006], 6, by_id) is True      # per seizoen
    assert mi._fits_number([2006], 176, by_id) is True    # absoluut
    assert mi._fits_number([2006], 57, by_id) is False
    assert mi._fits_number([9999], 6, by_id) is None      # onbekende aflevering
    assert mi._fits_number([2006], None, by_id) is None


# -- MG-AFL ronde 2: scene-nummering, ontbrekend absoluut nummer, twijfel → AI ---------------
CONAN = [{"id": 3001, "seasonNumber": 30, "episodeNumber": 10, "absoluteEpisodeNumber": 1148,
          "sceneAbsoluteEpisodeNumber": 1150},
         {"id": 3003, "seasonNumber": 30, "episodeNumber": 12, "absoluteEpisodeNumber": 1150,
          "sceneAbsoluteEpisodeNumber": 1152}]


def _file(path, eps, parsed):
    return Fake([{"path": path, "series": {"id": 40}, "episodes": [{"id": i} for i in parsed],
                  "rejections": BENIGN}], eps)


@pytest.mark.asyncio
async def test_new_episode_without_tvdb_absolute_number_imported(ctx, monkeypatch):
    # nieuwe S02E06, TVDB heeft (nog) geen absoluut nummer; bestand '- 176': onbekend, geen nee
    eps = [{"id": 2006, "seasonNumber": 2, "episodeNumber": 6, "absoluteEpisodeNumber": None}]
    fake = _file("/dl/[Grp] Black Clover - 176 (1080p).mkv", eps, (2006,))
    _patch(monkeypatch, fake)
    res = await mi.try_import(ctx, "sonarr-anime", "a1", series_id=40, episode_ids=[2006],
                              actor="t")
    assert res["imported"] and fake.posts[0]["files"][0]["episodeIds"] == [2006]


@pytest.mark.asyncio
@pytest.mark.parametrize("episode_ids", [[3001], None])
async def test_xem_scene_numbering_imported_as_sonarr_parse(ctx, monkeypatch, episode_ids):
    # XEM: '- 1150' = scene-absoluut 1150 = 3001 (TVDB #1148); TVDB #1150 is 3003.
    # Met én zonder grab-afleveringen (herstelroute) wordt 3001 geïmporteerd, nooit 3003.
    from mediaguard.ai import service as ai

    calls = _ai(monkeypatch, ai.CallOutcome(ok=True, data={"choice": "3003", "confidence": 1,
                                                           "reason_nl": "x"}))
    fake = _file("/dl/[Grp] Detective Conan - 1150 (1080p).mkv", CONAN, (3001,))
    _patch(monkeypatch, fake)
    res = await mi.try_import(ctx, "sonarr-anime", f"c-{episode_ids}", series_id=40,
                              episode_ids=episode_ids, actor="t")
    assert res["imported"] and fake.posts[0]["files"][0]["episodeIds"] == [3001]
    assert calls == []  # scene-mapping verklaart het verschil: geen twijfel


@pytest.mark.asyncio
async def test_parse_dropped_other_candidate_goes_to_ai_not_deterministic(ctx, monkeypatch):
    # Sonarr-parse past aantoonbaar niet (#57 ≠ S02E06/#176), zonder grab-info blijft #57
    # over: niet zelf kiezen; AI onzeker → veilige stand
    from mediaguard.ai import service as ai

    calls = _ai(monkeypatch, ai.CallOutcome(ok=True, data={"choice": "1057",
                                                           "confidence": 0.2,
                                                           "reason_nl": "x"}))
    fake = _bc("/dl/[Grp] Black Clover - 57 (1080p).mkv")
    _patch(monkeypatch, fake)
    res = await mi.try_import(ctx, "sonarr-anime", "bc57", series_id=40, actor="t")
    assert len(calls) == 1 and not res["imported"] and fake.posts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("confidence,imported", [(0.95, True), (0.3, False)])
async def test_both_numbers_fit_with_grab_filter_still_ai(ctx, monkeypatch, confidence,
                                                          imported):
    # 'Black Clover - 06' gegrabd als S02E06: past per seizoen (S02E06) én absoluut (#6 =
    # S01E06, buiten de grab). Dat is twijfel → AI, ook al filtert de grab #6 weg.
    from mediaguard.ai import service as ai

    calls = _ai(monkeypatch, ai.CallOutcome(ok=True, data={"choice": "2006",
                                                           "confidence": confidence,
                                                           "reason_nl": "x"}))
    fake = _bc("/dl/[Grp] Black Clover - 06 (1080p).mkv")
    _patch(monkeypatch, fake)
    res = await mi.try_import(ctx, "sonarr-anime", f"bc06-{confidence}", series_id=40,
                              episode_ids=[2006], actor="t")
    assert len(calls) == 1 and res["imported"] is imported


@pytest.mark.asyncio
async def test_ai_choice_outside_episode_list_is_refused(ctx, monkeypatch):
    # lijstcontrole na de AI-keuze: Sonarr-id 105 staat niet in de afleveringslijst
    from mediaguard.ai import service as ai

    calls = _ai(monkeypatch, ai.CallOutcome(ok=True, data={"choice": "105", "confidence": 1,
                                                           "reason_nl": "x"}))
    fake = Fake([{"path": "/dl/Show - 017.mkv", "series": {"id": 3},
                  "episodes": [{"id": 105}], "rejections": BENIGN}],
                [{"id": 917, "seasonNumber": 1, "episodeNumber": 17,
                  "absoluteEpisodeNumber": 17}])
    _patch(monkeypatch, fake)
    res = await mi.try_import(ctx, "sonarr-series", "lijst", series_id=3, actor="t")
    assert len(calls) == 1 and not res["imported"] and fake.posts == []
    assert "afleveringslijst" in res["reason_nl"]

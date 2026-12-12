"""MG 1.4.10: downloadherstel en opruimer blokkeren nooit de event loop (incident 12 dec).

Een hangend pad (NFS/SMB in D-state) wordt nagebootst met een draad die op een
``threading.Event`` wacht (tot 60 s); de teardown geeft hem altijd vrij.
"""

from __future__ import annotations

import os
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from fastapi.testclient import TestClient

from mediaguard import taskwatch
from mediaguard.downloads import janitor as J
from mediaguard.downloads import paths as P
from mediaguard.downloads import recovery as R
from mediaguard.downloads.clients import ClientItem, ClientView, Root
from mediaguard.provisioning import store

HANG = "/mnt/hangt"


@pytest.fixture
def hang(monkeypatch):
    """Paden onder ``blocked`` hangen 60 s in de werkdraad; ``denied`` geeft PermissionError."""
    release = threading.Event()
    entered = threading.Event()
    state: dict[str, Any] = {"blocked": {HANG}, "denied": set(), "calls": []}
    real_isdir, real_subdirs, real_exists = P._isdir, P._subdirs, os.path.exists

    def check(path: str) -> None:
        if any(P.under(path, b) for b in state["denied"]):
            raise PermissionError(13, "Permission denied", path)
        if any(P.under(path, b) for b in state["blocked"]):
            state["calls"].append(path)
            entered.set()
            release.wait(60)

    def isdir(path: str) -> bool:
        check(path)
        return real_isdir(path)

    def subdirs(path: str) -> list[str]:
        check(path)
        return real_subdirs(path)

    def exists(path: Any) -> bool:
        if isinstance(path, str):
            check(path)
        return real_exists(path)

    monkeypatch.setattr(P, "_isdir", isdir)
    monkeypatch.setattr(P, "_subdirs", subdirs)
    monkeypatch.setattr(P.os.path, "exists", exists)
    P.reset_cooldown()
    state["entered"] = entered
    try:
        yield state
    finally:
        release.set()
        P.reset_cooldown()


def _sab(name: str, complete: str, slots: list[dict[str, Any]]) -> httpx.MockTransport:
    def respond(request: httpx.Request) -> httpx.Response:
        mode = request.url.params["mode"]
        data = {"get_config": {"config": {"misc": {"complete_dir": complete},
                                          "categories": [{"name": "tv", "dir": "tv"}]}},
                "queue": {"queue": {"slots": []}},
                "history": {"history": {"slots": slots}}}[mode]
        return httpx.Response(200, json=data)
    return httpx.MockTransport(respond)


def _slot(nzo: str, name: str, path: str) -> dict[str, Any]:
    return {"nzo_id": nzo, "name": name, "category": "tv", "storage": path,
            "status": "Completed", "completed": int(time.time()) - 5 * 3600}


def _grab(nzo: str, title: str) -> dict[str, Any]:
    return {"instance_id": "sonarr-anime", "app": "sonarr", "download_id": nzo.upper(),
            "title": title, "series_id": 7, "episode_id": 70, "movie_id": None, "date": None}


def _timed(client: TestClient, path: str) -> float:
    start = time.monotonic()
    r = client.get(path)
    took = time.monotonic() - start
    assert r.status_code == 200, (path, r.status_code, r.text)
    return took


# -- eis 4: 60 s hangend pad, API blijft antwoorden, gezonde download gaat door ------------------
def test_hangend_pad_blokkeert_api_niet_en_gezonde_download_gaat_door(client, ctx, hang,
                                                                       tmp_path, monkeypatch):
    data = tmp_path / "data"
    healthy = data / "dl" / "complete" / "tv" / "Gezond.S01E01"
    healthy.mkdir(parents=True)
    ctx.services.update({
        "download_path_timeout_s": 2.0, "download_path_round_timeout_s": 10.0,
        "download_recovery_round_timeout_s": 20.0,
        "download_janitor_search_bases": [data],
        "download_client_transports": {
            # eerst de hangende client, daarna de gezonde: bewijst dat de ronde doorgaat
            "sab-hangt": _sab("sab-hangt", HANG + "/complete",
                              [_slot("nzo_hangt", "Hangt.S01E01",
                                     HANG + "/complete/tv/Hangt.S01E01")]),
            "sab": _sab("sab", str(data / "dl" / "complete"),
                        [_slot("nzo_gezond", "Gezond.S01E01", str(healthy))])}})
    store.save(ctx, {"download_clients": [
        dict(name="sab-hangt", implementation="Sabnzbd", host="hangt.invalid", port=80),
        dict(name="sab", implementation="Sabnzbd", host="sab.invalid", port=80)]}, "test")
    imports: list[str] = []

    async def grabs(_ctx):
        g = [_grab("nzo_hangt", "Hangt.S01E01"), _grab("nzo_gezond", "Gezond.S01E01")]
        return ({x["download_id"]: x for x in g}, {}, set(), set())

    async def do_import(_ctx, _owner, item):
        imports.append(item.id)
        return 1

    async def no_manual(*_a):
        return None

    async def no_arr(*_a):
        return []

    monkeypatch.setattr(R, "_grabs", grabs)
    monkeypatch.setattr(R, "_import", do_import)
    monkeypatch.setattr(R, "_try_manual", no_manual)
    monkeypatch.setattr(J, "_arr_ids", no_arr)  # geen echte Sonarr/Radarr in deze test
    monkeypatch.setattr(J, "_remote_path_mappings", no_arr)

    started = time.monotonic()
    # zwaarste geval: de ronde draait direct op de event loop van de kern (zoals in 1.4.9)
    future = client.portal.start_task_soon(R.run_once, ctx)
    if not hang["entered"].wait(10):
        raise AssertionError(f"hangend pad niet geraakt: {future.result(timeout=5)!r}")
    for path in ("/healthz", "/readyz", "/api/v1/downloads/recovery"):
        assert _timed(client, path) < 1.0, path
    assert not future.done(), "de ronde moet nog aan het wachten zijn op het hangende pad"
    result = future.result(timeout=30)
    took = time.monotonic() - started

    assert took < 15, f"ronde wachtte {took:.1f} s op een hangend pad"
    assert imports == ["NZO_GEZOND"]  # gezonde download wél aangeboden
    assert R.status_of(ctx, "NZO_GEZOND") == "importing"
    assert R.status_of(ctx, "NZO_HANGT") is None  # hangende: niets vastgelegd
    issues = {i["path"]: i for i in result["path_issues"]}
    hung = issues[HANG + "/complete/tv"]
    assert hung["kind"] == "timeout" and "reageert niet binnen 2 s (time-out)" in hung["reason"]
    assert any("overgeslagen" in e and "time-out" in e for e in result["errors"])
    rows = ctx.db.fetch_all("SELECT count, body FROM notifications WHERE dedupe_key=?",
                            ("download-path-timeout",))
    assert len(rows) == 1 and HANG in rows[0]["body"]

    # tweede ronde binnen de cooldown: direct overgeslagen, één melding (opgehoogd), geen draad
    calls = len(hang["calls"])
    t0 = time.monotonic()
    again = client.portal.call(R.run_once, ctx)
    assert time.monotonic() - t0 < 2.0
    assert len(hang["calls"]) == calls
    assert "tijdelijk overgeslagen" in {i["path"]: i for i in again["path_issues"]}[
        HANG + "/complete/tv"]["reason"]
    rows = ctx.db.fetch_all("SELECT count FROM notifications WHERE dedupe_key=?",
                            ("download-path-timeout",))
    assert len(rows) == 1 and rows[0]["count"] >= 2


def test_achtergrondlus_draait_buiten_de_event_loop(ctx, monkeypatch):
    """``_loop`` geeft de ronde aan ``taskwatch.off_loop`` (eigen rondedraad)."""
    import asyncio

    seen: list[Any] = []

    async def off_loop(fn, *args):
        seen.append(fn)
        raise asyncio.CancelledError

    async def no_sleep(_s):
        return None

    monkeypatch.setattr(R.taskwatch, "off_loop", off_loop)
    monkeypatch.setattr(R.asyncio, "sleep", no_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(R._loop(ctx))
    assert seen == [R.run_once]


# -- hard rondemaximum -----------------------------------------------------------------------
def test_rondemaximum_stopt_de_zoektocht(hang, tmp_path):
    hang["blocked"] |= {f"{HANG}/a", f"{HANG}/b", f"{HANG}/c", f"{HANG}/d"}
    bases = [Path(f"{HANG}/{x}") for x in "abcd"]
    issues: list[dict[str, str]] = []
    start = time.monotonic()
    local, why = P.detect("/downloads/tv", [], bases, timeout_s=1.0,
                          deadline=time.monotonic() + 1.5, issues=issues)
    assert time.monotonic() - start < 2.5
    assert local is None
    reasons = [i["reason"] for i in issues]
    assert any("rondemaximum" in r for r in reasons)


@pytest.mark.asyncio
async def test_recovery_rondemaximum_bewaart_tussenstand(ctx, hang, monkeypatch, tmp_path):
    old = datetime.now(UTC) - timedelta(hours=5)
    items = [ClientItem("SAB", "nzb", f"ID{i}", f"Hangt{i}", "*", f"{HANG}/x{i}",
                        active=False, completed_at=old) for i in range(6)]

    async def gather(_ctx, managed_override=None):
        return J.Snapshot(roots=[], library_roots=[], items=list(items)), {}

    async def grabs(_ctx):
        g = {f"ID{i}": _grab(f"id{i}", f"Hangt{i}") for i in range(6)}
        return g, {}, set(), set()

    monkeypatch.setattr(J, "gather", gather)
    monkeypatch.setattr(R, "_grabs", grabs)
    ctx.services.update({"download_path_timeout_s": 0.4,
                         "download_recovery_round_timeout_s": 1.0})
    start = time.monotonic()
    res = await R.run_once(ctx)
    assert time.monotonic() - start < 3.0
    assert res["round_timed_out"] is True
    assert any("Rondemaximum van 1 s bereikt" in e for e in res["errors"])
    assert ctx.state_get(R.STATE_KEY)["last"]["round_timed_out"] is True
    assert all(R.status_of(ctx, f"ID{i}") is None for i in range(6))


# -- onbereikbaar pad (OSError) ---------------------------------------------------------------
def test_onbereikbaar_pad_overgeslagen_rest_verwerkt(ctx, hang, tmp_path):
    good = tmp_path / "data" / "dl" / "tv"
    for n in ("A", "B", "C"):
        (good / n).mkdir(parents=True)
    hang["denied"] = {"/mnt/geen-toegang"}
    issues: list[dict[str, str]] = []
    rows = [{"host": "sab", "remotePath": "/x/", "localPath": "/mnt/geen-toegang/dl"},
            {"host": "sab", "remotePath": "/downloads/", "localPath": str(good.parent)}]
    assert P.from_remote_path_mappings(rows, "sab", issues=issues) == {
        "/downloads": str(good.parent)}
    assert issues[0]["kind"] == "unreachable" and "onbereikbaar" in issues[0]["reason"]

    # submap onbereikbaar tijdens het zoeken: de rest van de boom wordt wél doorzocht
    (tmp_path / "data" / "dicht").mkdir()
    hang["denied"].add(str(tmp_path / "data" / "dicht"))
    issues = []
    local, _why = P.detect("/elders/dl/tv", ["A", "B", "C"], [tmp_path / "data"], issues=issues)
    assert local == str(good)
    assert issues and issues[0]["path"] == str(tmp_path / "data" / "dicht")

    # in de vertaling: onbereikbare map overgeslagen, gezonde map gewoon gebruikt
    ctx.services["download_janitor_search_bases"] = [tmp_path / "data"]
    view = ClientView("sab", "nzb", roots=[Root("/mnt/geen-toegang/tv", "sab", "complete", "tv"),
                                            Root(str(good), "sab", "complete", "tv")])
    view.items = [ClientItem("sab", "nzb", "X", "A", "tv", str(good / "A"), active=False)]
    snap = J.Snapshot([], [], [])
    J.translate_view(ctx, view, "sab", [], snap)
    assert [r.path for r in view.roots] == [str(good)]
    assert snap.skipped_roots == ["/mnt/geen-toegang/tv"]
    entry = next(u for u in snap.unrecognized if u["path"] == "/mnt/geen-toegang/tv")
    assert entry["kind"] == "unreachable"
    assert any("/mnt/geen-toegang/tv" in e for e in snap.errors)


def test_opruimer_raakt_downloads_onder_overgeslagen_map_niet(ctx):
    it = ClientItem("sab", "nzb", "IMP", "Show", "tv", f"{HANG}/tv/Show", active=False,
                    completed_at=datetime.now(UTC) - timedelta(days=30))
    snap = J.Snapshot([], [], [it], imported_ids={"IMP"}, managed={"tv"},
                      skipped_roots=[f"{HANG}/tv"])
    p = J.plan(ctx, snap)
    assert p.actions == []
    assert p.kept == {"downloadmap reageert niet; deze ronde overgeslagen": 1}


# -- negatieve cooldown ------------------------------------------------------------------------
def test_cooldown_slaat_pad_direct_over_zonder_nieuwe_werkdraad(hang, monkeypatch):
    monkeypatch.setattr(P, "COOLDOWN_S", 0.6)
    with pytest.raises(P.PathTimeout, match="time-out"):
        P.is_dir(HANG, timeout=0.2)
    assert len(hang["calls"]) == 1
    before = threading.active_count()
    start = time.monotonic()
    with pytest.raises(P.PathTimeout, match="tijdelijk overgeslagen"):
        P.is_dir(HANG, timeout=0.2)
    assert time.monotonic() - start < 0.1
    assert len(hang["calls"]) == 1 and threading.active_count() == before
    time.sleep(0.7)  # cooldown voorbij: weer vers proberen
    with pytest.raises(P.PathTimeout):
        P.is_dir(HANG, timeout=0.2)
    assert len(hang["calls"]) == 2


def test_begrensd_aantal_werkdraden(hang, monkeypatch):
    """Hangende shares lekken nooit onbeperkt draden: vol = direct time-out, geen nieuwe draad."""
    monkeypatch.setattr(P, "_slots", threading.BoundedSemaphore(2))
    for i in range(2):
        with pytest.raises(P.PathTimeout):
            P.is_dir(f"{HANG}/{i}", timeout=0.1)
    calls = len(hang["calls"])
    with pytest.raises(P.PathTimeout, match="werkdraden bezet"):
        P.is_dir(f"{HANG}/3", timeout=0.1)
    assert len(hang["calls"]) == calls


# -- /healthz en /readyz los van achtergrondtaken -----------------------------------------------
def test_health_antwoordt_ook_met_volle_threadpool_en_hangende_rondes(app):
    release = threading.Event()
    with TestClient(app) as client:
        async def hog() -> tuple[Any, list[object]]:
            limiter = anyio.to_thread.current_default_thread_limiter()
            held: list[object] = []
            while limiter.available_tokens > 0:
                token = object()
                limiter.acquire_on_behalf_of_nowait(token)
                held.append(token)
            return limiter, held

        async def free(limiter: Any, held: list[object]) -> None:
            for token in held:
                limiter.release_on_behalf_of(token)

        limiter, held = client.portal.call(hog)
        # de rondeloop van de achtergrondtaken hangt ook
        taskwatch._rounds().call_soon_threadsafe(release.wait, 60)
        try:
            assert limiter.available_tokens == 0
            for path in ("/healthz", "/readyz", "/healthz", "/readyz"):
                assert _timed(client, path) < 0.5, path
        finally:
            release.set()
            client.portal.call(free, limiter, held)


def test_readyz_hangende_database_binnen_grens(app, monkeypatch):
    from mediaguard import connector

    ctx = app.state.ctx

    release = threading.Event()
    monkeypatch.setattr(connector, "READYZ_TIMEOUT_S", 0.3)
    try:
        with TestClient(app) as client:
            assert client.get("/readyz").status_code == 200
            monkeypatch.setattr(ctx.db, "fetch_all", lambda *a, **k: release.wait(60))
            start = time.monotonic()
            r = client.get("/readyz")
            assert time.monotonic() - start < 1.0
            assert r.status_code == 503 and r.json() == {"status": "unavailable"}
    finally:
        release.set()


# -- bestaande paddetectie onveranderd ---------------------------------------------------------
@pytest.mark.asyncio
async def test_bestaande_detectie_werkt_identiek(tmp_path):
    P.reset_cooldown()
    local = tmp_path / "data" / "downloads"
    local.mkdir(parents=True)
    rows = [{"host": "sabnzbd", "remotePath": "/downloads/", "localPath": str(local) + "/"},
            {"host": "sabnzbd", "remotePath": "/y/", "localPath": "/bestaat/niet"}]
    assert P.from_remote_path_mappings(rows, "SABnzbd") == {"/downloads": str(local)}

    a = tmp_path / "data" / "downloads" / "complete" / "tv"
    b = tmp_path / "data" / "backup" / "tv"
    for d in (a, b):
        d.mkdir(parents=True)
    for n in ("s1", "s2", "s3"):
        (a / n).mkdir()
    (b / "s1").mkdir()
    assert P.detect("/mnt/pool/dl/tv", ["s1", "s2", "s3", "s4"], [tmp_path / "data"]) == (
        str(a), "3 items gevonden op beide plekken")
    res = await P.detect_async("/mnt/pool/dl/tv", ["s1", "s2", "s3"], [tmp_path / "data"])
    assert res["path"] == str(a) and res["issues"] == [] and res["timed_out"] == []

    c = tmp_path / "suffix" / "downloads" / "complete" / "films"
    (tmp_path / "suffix" / "media" / "films").mkdir(parents=True)
    c.mkdir(parents=True)
    assert P.detect("/downloads/complete/films", [], [tmp_path / "suffix"]) == (
        str(c), "zelfde mappenstructuur")


def test_bibliotheekmappen_niet_doorzocht_en_zoekrem_gemeld(tmp_path):
    P.reset_cooldown()
    data = tmp_path / "data"
    lib = data / "media" / "tv"
    for i in range(20):
        (lib / f"Serie{i}" / "tv").mkdir(parents=True)
    dl = data / "downloads" / "complete" / "tv"
    dl.mkdir(parents=True)
    cands = P._candidates("tv", [data], skip=[str(lib)])
    assert cands == [dl]
    assert P.detect("/downloads/complete/tv", [], [data], skip=[str(lib)]) == (
        str(dl), "zelfde mappenstructuur")
    issues: list[dict[str, str]] = []
    P._candidates("tv", [data], max_dirs=3, issues=issues)
    assert issues[0]["kind"] == "limit" and "na 3 mappen" in issues[0]["reason"]

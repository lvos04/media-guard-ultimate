"""MediaGuard 1.4.11: AV1 stond stil omdat plan en autopilot op elkaar wachtten (NAS 13-12).

Plan 14 zette 714 eerder aangeboden HEVC-bestanden op 'encode_skipped' ("de autopilot bepaalt"),
maar de autopilot sloot diezelfde paden voor altijd uit (``retry_states``: 'blocked'/'final'),
dus vond hij nooit kandidaten. Deze tests dekken de zes eisen: één bron van waarheid, eindige
exponentiële backoff, definitief afgekeurd los van mislukt, opnieuw aanbieden (API), onleesbare
bestanden en de waakhond voor lege rondes.
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from test_encoding_support import install

from mediaguard.db import dumps, utcnow
from mediaguard.encoding import autopilot
from mediaguard.encoding import service as enc
from mediaguard.optimization.planner import CONTINUOUS_ACTOR
from mediaguard.optimization.provider import StaticProvider
from mediaguard.recovery import service as recovery

SRC = b"HEVC-SOURCE" * 2000
OLD = "2026-11-20T10:00:00+00:00"  # ruim voorbij elke backoff


def _ago(hours: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours)).isoformat(timespec="seconds")


@pytest.fixture
def setup(client, ctx, tmp_path, monkeypatch):
    from mediaguard.downloads import paths as P

    # deterministisch, waar tmp_path ook staat: geen echte mounts, de groep van een bestand
    # (autopilot.source_group) is dan de bibliotheekwortel of anders de map zelf
    monkeypatch.setattr(P, "_mountpoints", lambda: [])
    ctx.settings.staging_dir.mkdir(parents=True, exist_ok=True)
    fake = install(ctx, ctx.settings.staging_dir)
    recovery.mark_heartbeat(ctx)
    ctx.config.set("global", "", "library.write_enabled", True, "t")
    ctx.config.set("global", "", "encoding.canary_required", 0, "t")
    ctx.config.set("global", "", "resources.encodes_cpu", 3, "t")
    ctx.config.set("global", "", "resources.encodes_gpu", 6, "t")
    ctx.config.set("global", "", "optimization.staging_reserve_gb", 0, "t")
    # Dolby Vision ('dv' in de naam) kiest de nep-encoder voor de CPU, de rest voor de GPU
    fake.lane_for = lambda body: "cpu" if "-dv" in str(body["source_path"]) else "gpu"
    # de bibliotheekscan levert niets: alles wat wordt ingediend komt uit het plan
    ctx.services["library_provider"] = StaticProvider([])
    return fake, tmp_path


def _file(fake, tmp_path, name, *, readable=True, folder="films"):
    p = tmp_path / folder / f"{name}.mkv"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(SRC)
    if readable:
        fake.add_source(p, codec="hevc", height=2160)
    return str(p)


def _plan(ctx) -> int:
    now = utcnow()
    return ctx.db.execute_insert(
        "INSERT INTO optimization_plans(status,created_at,created_by,updated_at) "
        "VALUES ('running',?,?,?)", (now, CONTINUOUS_ACTOR, now))


def _item(ctx, plan_id, path, status="encode_skipped", reason="Eerder al aangeboden", n=1):
    return ctx.db.execute_insert(
        "INSERT INTO optimization_items(plan_id,priority,instance_id,media_kind,provider_id,"
        "title,path,size,action,bucket,reason_nl,est_bytes,est_saving_bytes,context_json,"
        "status,result_json) VALUES (?,5,'radarr-films','movie_file',?,?,?,?,'av1','AV1',"
        "'HEVC boven drempel',0,?,?,?,?)",
        (plan_id, str(n), path.rsplit("/", 1)[-1], path, len(SRC), 12 * 10**9 - n,
         dumps({"movie_id": n, "media_type": "movie"}), status, dumps({"reason": reason})))


def _job(ctx, path, status, error=None, at=OLD, skip=None):
    return ctx.db.execute_insert(
        "INSERT INTO encoding_jobs(source_path,status,error,skip_reason,trial_only,policy_json,"
        "created_at,updated_at) VALUES (?,?,?,?,0,'{}',?,?)", (path, status, error, skip, at, at))


def _fake_ffprobe(monkeypatch, tmp, code, out=""):
    """Deterministische ffprobe in core (CI heeft er niet altijd een): code 0 + 'video' = gezond."""
    bindir = tmp / "bin"
    bindir.mkdir(exist_ok=True)
    exe = bindir / "ffprobe"
    err = "echo 'Invalid data found when processing input' >&2\n" if code else ""
    exe.write_text(f"#!/bin/sh\nprintf '%s\\n' '{out}'\n{err}exit {code}\n")
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")


def _items_by_status(ctx, plan_id):
    rows = ctx.db.fetch_dicts("SELECT path, status FROM optimization_items WHERE plan_id=?",
                              (plan_id,))
    return {r["path"]: r["status"] for r in rows}


# -- eis 1: plan 14 --------------------------------------------------------------------------
async def test_plan14_skipped_items_start_on_gpu_and_cpu_within_one_round(ctx, setup):
    fake, tmp = setup
    plan = _plan(ctx)
    paths: dict[str, str] = {}
    n = 0
    histories = {
        # 1.4.3: 1.4.2-resultaat na activatie teruggezet (was: voor altijd 'blocked')
        "rolled": [("rejected", "Afgekeurd na activatie, origineel teruggezet: ondertitels weg")],
        # twee inhoudelijke afwijzingen (was: 'final', nooit meer)
        "verif": [("rejected", "Verificatie mislukt, bron behouden. interleave"),
                  ("rejected", "Verificatie mislukt, bron behouden. interleave")],
        # door MediaGuard afgebroken (was: 'blocked')
        "afgebr": [("cancelled", "geannuleerd door MediaGuard")],
        # drie keer 'te traag' (was: 'blocked')
        "traag": [("skipped", "te traag voor de CPU"), ("skipped", "te traag voor de CPU"),
                  ("skipped", "te traag voor de CPU")],
        # oude encoder: job weg na herstart
        "weg": [("failed", "De encoder kent deze job niet meer (database opnieuw opgebouwd?)")],
    }
    for kind, history in histories.items():
        for lane in ("gpu", "dv"):
            n += 1
            name = f"{kind}-{lane}" if lane == "gpu" else f"{kind}-dv"
            path = _file(fake, tmp, name)
            paths[name] = path
            for status, error in history:
                _job(ctx, path, status, error)
            _item(ctx, plan, path, n=n)
    # definitief afgekeurd op kwaliteit: blijft overgeslagen
    q = paths["kwaliteit"] = _file(fake, tmp, "kwaliteit-gpu")
    _job(ctx, q, "failed", "Kwaliteit te laag: VMAF 80,1 (slechtste steekproef 78) onder de "
                          "ondergrens 93 — origineel blijft staan")
    _item(ctx, plan, q, n=90)
    # verse mislukking (1 uur geleden): wacht nog op backoff
    w = paths["vers"] = _file(fake, tmp, "vers-gpu")
    _job(ctx, w, "failed", "Verificatie mislukt", at=_ago(1))
    _item(ctx, plan, w, n=91)
    # oude 1.4.9-skiprij van 30 dagen ('al AV1'), 10 dagen geleden: telt hooguit 7 dagen
    legacy = paths["legacy"] = _file(fake, tmp, "legacy-dv")
    ctx.db.execute("INSERT INTO encoding_autopilot_skips(path,code,reason_nl,retry_after,"
                   "updated_at) VALUES (?,?,?,?,?)",
                   (legacy, "ALREADY_AV1", "Bestand is al AV1", _ago(-20 * 24), _ago(10 * 24)))
    _item(ctx, plan, legacy, n=92)
    # 'blocked' door de oude probe-fout zonder job
    b = paths["blocked"] = _file(fake, tmp, "blocked-gpu")
    _item(ctx, plan, b, status="blocked", reason="ENCODER_UNAVAILABLE: ...", n=93)

    # vóór 1.4.11 zag de autopilot hier niets: alles was 'blocked'/'final' of in de skiptabel
    before = sum(1 for s in _items_by_status(ctx, plan).values() if s == "encode_skipped")
    assert before == 13

    result = await autopilot.run_round(ctx)

    by_lane = {"cpu": 0, "gpu": 0}
    for job in fake.jobs.values():
        by_lane[job["lane"]] += 1
    assert by_lane["gpu"] >= 1 and by_lane["cpu"] >= 1, by_lane
    assert result["submitted"] >= 2
    statuses = _items_by_status(ctx, plan)
    after = sum(1 for s in statuses.values() if s == "encode_skipped")
    assert after < before
    submitted = {p for p, s in statuses.items() if s == "encode_submitted"}
    assert submitted, statuses
    # elk ingediend planitem wijst naar zijn job (sync_items volgt hem verder)
    for row in ctx.db.fetch_dicts("SELECT result_json FROM optimization_items WHERE "
                                  "status='encode_submitted'"):
        assert '"encoding_job_id"' in row["result_json"]
    assert statuses[q] == "encode_skipped"  # kwaliteit: definitief
    assert statuses[w] == "encode_skipped"  # backoff nog niet verstreken
    assert not any(j["request"]["source_path"] in (q, w) for j in fake.jobs.values())
    # de eerste ronde vult de vrije plekken; de volgende ronde neemt de rest mee
    await autopilot.run_round(ctx)
    for name in ("rolled-gpu", "verif-gpu", "afgebr-gpu", "traag-gpu", "weg-gpu", "blocked"):
        assert any(j["request"]["source_path"] == paths[name] for j in fake.jobs.values()), name


async def test_plan_item_follows_job_to_end_state(ctx, setup):
    fake, tmp = setup
    plan = _plan(ctx)
    path = _file(fake, tmp, "volg-gpu")
    _item(ctx, plan, path)
    await autopilot.run_round(ctx)
    assert _items_by_status(ctx, plan)[path] == "encode_submitted"
    # de job loopt (bijv. vanuit een eerdere ronde) of is klaar: het item beweegt mee
    ctx.db.execute("UPDATE encoding_jobs SET status='committed' WHERE source_path=?", (path,))
    autopilot.sync_plan_items(ctx, autopilot.retry_states(ctx))
    from mediaguard.optimization.runner import sync_items

    sync_items(ctx)
    assert _items_by_status(ctx, plan)[path] == "encode_done"
    # een skipped item waarvan het bestand al geplaatst is: ook naar encode_done
    other = _file(fake, tmp, "al-klaar-gpu")
    _job(ctx, other, "committed")
    _item(ctx, plan, other, n=2)
    autopilot.sync_plan_items(ctx, autopilot.retry_states(ctx))
    assert _items_by_status(ctx, plan)[other] == "encode_done"


# -- eis 2: eindige exponentiële backoff -----------------------------------------------------
def test_backoff_is_exponential_and_capped_at_seven_days():
    hours = [autopilot.backoff_wait("deterministic", n).total_seconds() / 3600
             for n in range(1, 8)]
    assert hours == [24, 48, 96, 168, 168, 168, 168]
    short = [autopilot.backoff_wait("transient", n).total_seconds() / 60 for n in (1, 2, 3)]
    assert short == [15, 30, 60]
    assert autopilot.backoff_wait("transient", 4) == timedelta(hours=24)
    assert autopilot.backoff_wait("transient", 99) == timedelta(hours=168)
    assert autopilot.backoff_wait("environment", 10**6) == timedelta(hours=168)


def test_retry_state_exposes_code_reason_attempts_retry_after(ctx):
    path = "/films/backoff.mkv"
    at = datetime.now(UTC) - timedelta(hours=1)
    stamp = at.isoformat(timespec="seconds")
    expected = {1: 24, 2: 48, 3: 96, 4: 168, 5: 168}
    for attempts, hours in expected.items():
        _job(ctx, path, "rejected", "Verificatie mislukt, bron behouden", at=stamp)
        st = autopilot.retry_states(ctx)[path]
        assert st["state"] == "wait" and st["attempts"] == attempts
        assert st["code"] == "ENCODE_FAILED" and st["reason_nl"].startswith("Encode of controle")
        assert st["retry_after"] == (at + timedelta(hours=hours)).isoformat(timespec="seconds")
        assert st["permanent"] is False and st["disposition"] == "backoff"
        assert st["exhausted"] is (hours == 168)
    view = autopilot.overview(ctx)
    row = next(i for i in view["items"] if i["path"] == path)
    assert row["attempts"] == 5 and row["code"] == "ENCODE_FAILED" and not row["permanent"]


def test_gate_skip_doubles_and_legacy_rows_expire(ctx):
    path = "/films/onleesbaar.mkv"
    waits = []
    for _ in range(5):
        autopilot._remember_skip(ctx, path, "UNREADABLE_SOURCE", "niet leesbaar met ffprobe")
        row = ctx.db.fetch_one("SELECT reason_nl, retry_after, updated_at FROM "
                               "encoding_autopilot_skips WHERE path=?", (path,))
        delta = (datetime.fromisoformat(row["retry_after"])
                 - datetime.fromisoformat(row["updated_at"]))
        waits.append(round(delta.total_seconds() / 3600))
        assert len(row["reason_nl"]) <= 500
    assert waits == [24, 48, 96, 168, 168]
    assert autopilot.skip_attempts(row["reason_nl"]) == 5
    # een andere code begint opnieuw
    autopilot._remember_skip(ctx, path, "IDENTITY", "identiteit onzeker")
    assert autopilot.skip_attempts(ctx.db.fetch_one(
        "SELECT reason_nl FROM encoding_autopilot_skips WHERE path=?", (path,))["reason_nl"]) == 1
    # 1.4.9-rij met 30 dagen: na 7 dagen sinds de laatste wijziging geldt hij niet meer
    ctx.db.execute("INSERT INTO encoding_autopilot_skips(path,code,reason_nl,retry_after,"
                   "updated_at) VALUES ('/films/oud.mkv','ALREADY_AV1','al AV1',?,?)",
                   (_ago(-22 * 24), _ago(8 * 24)))
    assert "/films/oud.mkv" not in autopilot._known_paths(ctx)
    assert autopilot.SKIP_HOURS["ALREADY_AV1"] <= autopilot.BACKOFF_MAX_HOURS


# -- eis 3: definitief afgekeurd los van mislukt/bezig ---------------------------------------
@pytest.mark.parametrize(("status", "error", "kind"), [
    ("failed", "Kwaliteit te laag: VMAF 80,1 (slechtste steekproef 78)", "quality"),
    ("skipped", "Videobitrate 1,2 Mbit/s onder de ondergrens", "not_worth"),
    ("skipped", "Geen besparing: origineel blijft", "not_worth"),
    ("skipped", "5000 kbps onder drempel 8000", "not_worth"),
    ("cancelled", autopilot.USER_CANCEL, "declined"),
    # B1: 'Afbreken' in de wachtrij of een gevraagde annulering is een keuze, geen onderbreking
    ("cancelled", None, "declined"),
    ("cancelled", "", "declined"),
    ("cancelled", "door gebruiker afgebroken", "declined"),
    ("cancelled", "Annuleren gevraagd; de encoder stopt de lopende stap", "declined"),
    ("cancelled", "hersteld na backendherstart", "transient"),
    # K3: bron weg is geen afkeuring op winst
    ("skipped", "bron niet meer aanwezig; volgende scan controleert opnieuw: weg", "source_gone"),
    # systeemafkeuringen en fouten: eindige backoff
    ("rejected", "Afgekeurd na activatie, origineel teruggezet: geluid voor beeld", "rolled_back"),
    ("rejected", "Verificatie mislukt, bron behouden. interleave: geluid loopt 40 s voor; "
                 "ondergrens: gemeten aan het begin van het bestand", "deterministic"),
    ("failed", "Kwaliteitsmeting mislukt: geen van de 3 steekproeven", "deterministic"),
    ("failed", "ffmpeg exitcode 255 (SIGTERM)", "transient"),
    ("cancelled", "geannuleerd door MediaGuard", "transient"),
    ("rejected", "De encoder kent deze job niet meer", "deterministic"),
    ("rejected", "PermissionError: [Errno 13] Permission denied", "environment"),
    ("skipped", "te traag voor de CPU: nog 31 uur", "slow"),
])
def test_classification_permanent_only_for_deliberate_rejection(status, error, kind):
    assert autopilot.classify_failure(status, error) == kind
    assert (kind in autopilot.PERMANENT_KINDS) != (kind in autopilot.BACKOFF_KINDS)


def test_permanent_stays_skipped_failures_and_stale_busy_get_backoff(ctx):
    _job(ctx, "/f/kwaliteit.mkv", "failed", "Kwaliteit te laag: VMAF 70")
    _job(ctx, "/f/afgebroken.mkv", "cancelled", "geannuleerd door MediaGuard")
    _job(ctx, "/f/bezig.mkv", "queued")
    states = autopilot.retry_states(ctx)
    assert states["/f/kwaliteit.mkv"]["state"] == "permanent"
    assert states["/f/kwaliteit.mkv"]["permanent"] is True
    assert states["/f/afgebroken.mkv"]["state"] == "retry"  # oud: backoff verstreken
    assert states["/f/bezig.mkv"]["state"] == "busy"
    known = autopilot._known_paths(ctx)
    assert "/f/kwaliteit.mkv" in known and "/f/bezig.mkv" in known
    assert "/f/afgebroken.mkv" not in known
    # 'bezig' loopt niet meer (de job mislukte bij de encoder): eindige backoff, geen blokkade
    ctx.db.execute("UPDATE encoding_jobs SET status='failed', error='onderbroken door "
                   "servicestop', updated_at=? WHERE source_path='/f/bezig.mkv'", (utcnow(),))
    st = autopilot.retry_states(ctx)["/f/bezig.mkv"]
    assert st["state"] == "wait" and st["code"] == "INTERRUPTED" and not st["permanent"]


# -- eis 4: opnieuw aanbieden ----------------------------------------------------------------
async def test_requeue_single_and_bulk_with_rbac_and_audit(client, viewer_client, ctx, setup):
    fake, tmp = setup
    plan = _plan(ctx)
    q = _file(fake, tmp, "afgekeurd-gpu")
    _job(ctx, q, "failed", "Kwaliteit te laag: VMAF 80")
    _item(ctx, plan, q, n=1)
    b = _file(fake, tmp, "backoff-gpu")
    _job(ctx, b, "failed", "Verificatie mislukt", at=_ago(1))
    _item(ctx, plan, b, n=2)
    u = _file(fake, tmp, "onleesbaar-gpu")
    autopilot._remember_skip(ctx, u, "UNREADABLE_SOURCE", "niet leesbaar")
    _item(ctx, plan, u, status="blocked", n=3)

    view = client.get("/api/v1/encoding/autopilot/backoff").json()
    assert view["permanent"] == 1 and view["waiting"] == 2 and view["unreadable"] == 1
    assert view["earliest_retry_after"]
    assert {i["path"]: i["disposition"] for i in view["items"]} == {
        q: "afgekeurd", b: "backoff", u: "onleesbaar"}
    assert viewer_client.get("/api/v1/encoding/autopilot/backoff").status_code == 200
    # RBAC: een kijker mag niet opnieuw aanbieden
    denied = viewer_client.post("/api/v1/encoding/autopilot/requeue", json={"paths": [q]})
    assert denied.status_code == 403
    assert client.post("/api/v1/encoding/autopilot/requeue", json={"paths": []}
                       ).status_code == 422

    one = client.post("/api/v1/encoding/autopilot/requeue", json={"paths": [q]})
    assert one.status_code == 200, one.text
    assert one.json()["requeued"] == 1 and one.json()["items"][0]["previous_code"] == "QUALITY"
    assert q not in autopilot.retry_states(ctx)
    assert _items_by_status(ctx, plan)[q] == "planned"

    bulk = client.post("/api/v1/encoding/autopilot/requeue",
                       json={"paths": [b, u, "relatief/pad.mkv"], "run_now": True}).json()
    assert bulk["requeued"] == 2
    assert bulk["skipped"] == [{"path": "relatief/pad.mkv", "reason_nl": "Ongeldig pad"}]
    assert not ctx.db.fetch_all("SELECT path FROM encoding_autopilot_skips WHERE path=?", (u,))
    # meteen een ronde: de opnieuw aangeboden (leesbare) bestanden gaan naar de encoder
    sent = {j["request"]["source_path"] for j in fake.jobs.values()}
    assert {q, b} <= sent
    assert bulk["round"]["submitted"] >= 2
    audits = ctx.db.fetch_dicts("SELECT actor, target_id FROM audit_events WHERE "
                                "action='encoding.autopilot_requeue'")
    assert {a["target_id"] for a in audits} == {q, b, u}
    assert all(a["actor"] for a in audits)
    # bezig: niet opnieuw aanbieden
    busy = client.post("/api/v1/encoding/autopilot/requeue", json={"paths": [q]}).json()
    assert busy["requeued"] == 0 and busy["skipped"][0]["path"] == q


# -- eis 5: onleesbare bestanden -------------------------------------------------------------
async def test_unreadable_files_never_abort_the_round_and_are_grouped(ctx, setup, monkeypatch):
    fake, tmp = setup
    _fake_ffprobe(monkeypatch, tmp, 1)  # core bevestigt: het bestand zelf is kapot
    plan = _plan(ctx)
    bad = []
    for i in range(20):
        p = _file(fake, tmp, f"kapot{i:02d}-gpu", readable=False)  # encoder: 422 ffprobe
        bad.append(p)
        # plan 14: oude probe-fout uit 1.4.10
        _item(ctx, plan, p, status="blocked", n=i + 1,
              reason="ENCODER_UNAVAILABLE: niet leesbaar met ffprobe")
    good = [_file(fake, tmp, "goed1-gpu"), _file(fake, tmp, "goed2-dv")]
    for i, p in enumerate(good):
        _item(ctx, plan, p, n=100 + i)
    # de onleesbare staan vooraan (grootste besparing)
    ctx.db.execute("UPDATE optimization_items SET est_saving_bytes=est_saving_bytes+10000000000 "
                   "WHERE path LIKE '%kapot%'")

    result = await autopilot.run_round(ctx)

    assert {j["request"]["source_path"] for j in fake.jobs.values()} == set(good)
    assert result["submitted"] == 2
    skips = ctx.db.fetch_dicts("SELECT path, code, reason_nl FROM encoding_autopilot_skips")
    assert {s["path"] for s in skips} == set(bad)
    assert {s["code"] for s in skips} == {"UNREADABLE_SOURCE"}
    diagnosed = [s for s in skips if "diagnose: bestaat" in s["reason_nl"]]
    assert len(diagnosed) == autopilot.DIAG_PER_ROUND  # begrensd per ronde
    assert all("ffprobe" in s["reason_nl"] for s in diagnosed)
    assert all("diagnose" in s["reason_nl"] for s in skips)
    notes = ctx.db.fetch_dicts("SELECT title, body, resolved_at FROM notifications WHERE "
                               "dedupe_key=?", (autopilot.UNREADABLE_KEY,))
    assert len(notes) == 1 and notes[0]["resolved_at"] is None
    assert "20 bestand(en)" in notes[0]["title"]
    for p in bad:
        assert p.rsplit("/", 1)[-1] in notes[0]["body"]
    # niet stil 'blocked': het plan ziet ze als open (backoff) en de UI per bestand
    assert autopilot.overview(ctx)["unreadable"] == 20
    # N3: de planitems krijgen meteen hun actuele status en reden
    for row in ctx.db.fetch_dicts("SELECT status, result_json FROM optimization_items WHERE "
                                  "path LIKE '%kapot%'"):
        assert row["status"] == "encode_skipped"
        assert "Wacht tot" in row["result_json"] and "diagnose" in row["result_json"]
        assert "ENCODER_UNAVAILABLE" not in row["result_json"]
    # zelfde lijst: geen nieuwe melding of ophoging
    await autopilot.run_round(ctx)
    assert ctx.db.fetch_one("SELECT count FROM notifications WHERE dedupe_key=?",
                            (autopilot.UNREADABLE_KEY,))["count"] == 1
    # bestanden hersteld en opnieuw aangeboden: lijst leeg, melding vanzelf opgelost
    for p in bad:
        fake.add_source(__import__("pathlib").Path(p), codec="hevc", height=2160)
    autopilot.requeue_paths(ctx, bad, actor="test")
    await autopilot.run_round(ctx)
    assert ctx.db.fetch_one("SELECT resolved_at FROM notifications WHERE dedupe_key=?",
                            (autopilot.UNREADABLE_KEY,))["resolved_at"]


async def test_probe_unreadable_vs_encoder_unavailable(ctx, setup):
    fake, tmp = setup
    path = _file(fake, tmp, "niet-leesbaar", readable=False)
    with pytest.raises(enc.GateError) as err:
        await enc.submit(ctx, path=path)
    assert err.value.code == "UNREADABLE_SOURCE"
    ctx.services["encoder_transport"] = httpx.MockTransport(
        lambda _r: httpx.Response(503, text="down"))
    with pytest.raises(enc.GateError) as err:
        await enc.submit(ctx, path=path)
    assert err.value.code == "ENCODER_UNAVAILABLE"


async def test_runner_unreadable_is_skipped_not_blocked_and_encoder_down_defers(ctx, setup):
    from mediaguard.optimization import runner

    fake, tmp = setup
    plan = _plan(ctx)
    bad = _file(fake, tmp, "kapot-gpu", readable=False)
    _item(ctx, plan, bad, status="planned", n=1)
    await runner.run_batch(ctx, plan, track="av1")
    assert _items_by_status(ctx, plan)[bad] == "encode_skipped"
    assert ctx.db.fetch_one("SELECT code FROM encoding_autopilot_skips WHERE path=?",
                            (bad,))["code"] == "UNREADABLE_SOURCE"
    # encoder weg: gepland laten
    other = _file(fake, tmp, "later-gpu")
    _item(ctx, plan, other, status="planned", n=2)
    ctx.db.execute("UPDATE optimization_plans SET status='running' WHERE id=?", (plan,))
    fake.unavailable = True
    out = await runner.run_batch(ctx, plan, track="av1")
    assert _items_by_status(ctx, plan)[other] == "planned"
    assert "encoder onbereikbaar" in out["deferred"]


async def test_runner_known_reason_is_specific(ctx, setup):
    from mediaguard.optimization import runner

    fake, tmp = setup
    plan = _plan(ctx)
    path = _file(fake, tmp, "wacht-gpu")
    _job(ctx, path, "failed", "Verificatie mislukt", at=_ago(1))
    _item(ctx, plan, path, status="planned")
    await runner.run_batch(ctx, plan, track="av1")
    row = ctx.db.fetch_one("SELECT status, result_json FROM optimization_items WHERE path=?",
                           (path,))
    assert row["status"] == "encode_skipped"
    assert "Wacht op backoff tot" in row["result_json"] and "poging 1" in row["result_json"]
    assert "vanzelf opnieuw" in row["result_json"]
    # K2: definitief afgekeurd komt niet vanzelf terug; dat staat er dan ook niet
    q = _file(fake, tmp, "kwaliteit-gpu")
    _job(ctx, q, "failed", "Kwaliteit te laag: VMAF 60")
    _item(ctx, plan, q, status="planned", n=2)
    ctx.db.execute("UPDATE optimization_plans SET status='running' WHERE id=?", (plan,))
    await runner.run_batch(ctx, plan, track="av1")
    row = ctx.db.fetch_one("SELECT status, result_json FROM optimization_items WHERE path=?",
                           (q,))
    assert row["status"] == "encode_skipped" and "Definitief" in row["result_json"]
    assert "vanzelf opnieuw" not in row["result_json"]


# -- eis 6: waakhond -------------------------------------------------------------------------
async def test_watchdog_after_empty_rounds_with_open_plan_items(ctx, setup):
    fake, tmp = setup
    ctx.config.set("global", "", "encoding.autopilot_empty_rounds_alert", 2, "t")
    plan = _plan(ctx)
    paths = []
    for i in range(3):
        p = _file(fake, tmp, f"wacht{i}-gpu")
        _job(ctx, p, "failed", "Verificatie mislukt", at=_ago(2 + i))
        _item(ctx, plan, p, n=i + 1)
        paths.append(p)
    q = _file(fake, tmp, "kwaliteit-gpu")
    _job(ctx, q, "failed", "Kwaliteit te laag: VMAF 60")
    _item(ctx, plan, q, n=9)

    def note():
        return ctx.db.fetch_dicts("SELECT body, resolved_at FROM notifications WHERE "
                                  "dedupe_key=?", (autopilot.EMPTY_KEY,))

    first = await autopilot.run_round(ctx)
    assert first["candidates"] == 0 and not note()
    await autopilot.run_round(ctx)
    notes = note()
    assert len(notes) == 1 and notes[0]["resolved_at"] is None
    body = notes[0]["body"]
    assert "2 rondes" in body and "3 open AV1-items" in body
    assert "3 wachten op backoff" in body and "1 definitief afgekeurd" in body
    assert "Vroegste volgende poging" in body
    # zelfde oorzaak: niet opnieuw melden
    await autopilot.run_round(ctx)
    assert ctx.db.fetch_one("SELECT count FROM notifications WHERE dedupe_key=?",
                            (autopilot.EMPTY_KEY,))["count"] == 1
    # weer een kandidaat: melding vanzelf opgelost
    autopilot.requeue_paths(ctx, [paths[0]], actor="test")
    found = await autopilot.run_round(ctx)
    assert found["candidates"] >= 1
    assert note()[0]["resolved_at"]


async def test_watchdog_quiet_when_blocked_or_no_open_items(ctx, setup):
    fake, tmp = setup
    ctx.config.set("global", "", "encoding.autopilot_empty_rounds_alert", 1, "t")
    # geen plan: lege rondes zijn geen probleem
    await autopilot.run_round(ctx)
    assert not ctx.db.fetch_all("SELECT id FROM notifications WHERE dedupe_key=?",
                                (autopilot.EMPTY_KEY,))
    # noodstop-achtige blokkade: geen lege ronde
    plan = _plan(ctx)
    p = _file(fake, tmp, "x-gpu")
    _job(ctx, p, "failed", "Verificatie mislukt", at=_ago(1))
    _item(ctx, plan, p)
    ctx.config.set("global", "", "encoding.autopilot_enabled", False, "t")
    assert autopilot.watch_empty_rounds(ctx, await autopilot.tick(ctx)) is False
    assert not ctx.db.fetch_all("SELECT id FROM notifications WHERE dedupe_key=?",
                                (autopilot.EMPTY_KEY,))


# -- review N4 ronde 1 -----------------------------------------------------------------------
def _cancel_on_request(fake):
    """Encoder die een lopende job pas later stopt (cancel → nog 'running')."""
    def handler(request):
        if request.url.path.endswith("/cancel"):
            return httpx.Response(200, json={"status": "running"})
        return fake.handler(request)
    return httpx.MockTransport(handler)


async def test_b1_user_cancel_is_final_system_cancel_backs_off(ctx, setup):
    fake, tmp = setup
    ctx.services["encoder_transport"] = _cancel_on_request(fake)
    done: dict[str, tuple[str, dict]] = {}
    for name, actor in (("gebruiker-gpu", "admin"), ("systeem-gpu", "svc:av1-autopilot")):
        path = _file(fake, tmp, name)
        job = await enc.submit(ctx, path=path, actor="svc:av1-autopilot")
        await enc.cancel(ctx, job["id"], actor)
        assert enc.get_job(ctx, job["id"])["error"].startswith("Annuleren gevraagd")
        # de engine stopt de job en geeft bij 'afgebroken' geen reden mee
        fake.jobs[int(job["encoder_job_id"])]["status"] = "cancelled"
        synced = await enc.sync_job(ctx, job["id"])
        assert synced["status"] == "cancelled"
        ctx.db.execute("UPDATE encoding_jobs SET updated_at=? WHERE id=?", (_ago(0.5), job["id"]))
        done[name] = (path, synced)
    user, sysp = done["gebruiker-gpu"], done["systeem-gpu"]
    assert user[1]["error"] == autopilot.USER_CANCEL  # lokale reden niet gewist
    assert sysp[1]["error"] == autopilot.SYSTEM_CANCEL
    states = autopilot.retry_states(ctx)
    assert states[user[0]]["state"] == "permanent" and states[user[0]]["code"] == "DECLINED"
    assert states[sysp[0]]["state"] == "retry" and states[sysp[0]]["code"] == "INTERRUPTED"
    before = len(fake.jobs)
    retried, _ = await autopilot._resubmit_due(ctx, 4)
    sent = [j["request"]["source_path"] for j in list(fake.jobs.values())[before:]]
    assert sent == [sysp[0]] and retried == 1  # de gebruikersafbreking nooit automatisch
    # 'Afbreken' in de wachtrij van de encoder (core vroeg niets): NULL-reden, ook definitief
    other = _file(fake, tmp, "engine-afgebroken-gpu")
    job = await enc.submit(ctx, path=other, actor="svc:av1-autopilot")
    fake.jobs[int(job["encoder_job_id"])]["status"] = "cancelled"
    assert (await enc.sync_job(ctx, job["id"]))["error"] is None
    ctx.db.execute("UPDATE encoding_jobs SET updated_at=? WHERE id=?", (OLD, job["id"]))
    assert autopilot.retry_states(ctx)[other]["state"] == "permanent"
    assert other in autopilot._known_paths(ctx)
    # handmatig terug te halen
    autopilot.requeue_paths(ctx, [user[0]], actor="test")
    assert user[0] not in autopilot.retry_states(ctx)


def _hang_stat(monkeypatch, needle):
    """os.stat hangt (Event.wait) voor paden met ``needle``, alleen in de padcontroledraden."""
    from mediaguard.downloads import paths as P

    release = threading.Event()
    real = os.stat

    def stat(path, *args, **kwargs):
        if needle in str(path) and threading.current_thread().name == "mg-padcontrole":
            release.wait(30)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat)
    P.reset_cooldown()
    return release


async def _timed_round(ctx, coro):
    """(resultaat, duur, ticks): ticks bewijst dat de event loop intussen gewoon doorliep."""
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.02)
            ticks += 1

    task = asyncio.create_task(ticker())
    start = time.monotonic()
    try:
        result = await coro
    finally:
        task.cancel()
    return result, time.monotonic() - start, ticks


async def test_b2_hanging_share_diagnosis_has_hard_file_and_round_budget(ctx, setup,
                                                                          monkeypatch):
    from mediaguard.downloads import paths as P

    fake, tmp = setup
    plan = _plan(ctx)
    bad = [_file(fake, tmp, f"hangt{i}-gpu", readable=False) for i in range(6)]
    for i, p in enumerate(bad):
        _item(ctx, plan, p, n=i + 1)
    good = _file(fake, tmp, "goed-gpu")
    _item(ctx, plan, good, n=50)
    ctx.db.execute("UPDATE optimization_items SET est_saving_bytes=est_saving_bytes+10000000000 "
                   "WHERE path LIKE '%hangt%'")
    monkeypatch.setattr(autopilot, "DIAG_FILE_S", 0.4)
    monkeypatch.setattr(autopilot, "DIAG_ROUND_S", 1.0)
    monkeypatch.setattr(autopilot, "UNREADABLE_STREAK", 99)  # hier alleen de tijdgrenzen
    release = _hang_stat(monkeypatch, "hangt")
    try:
        result, took, ticks = await _timed_round(ctx, autopilot.run_round(ctx))
        # binnen het rondebudget terug, de loop liep door en de gedeelde threadpool is vrij
        assert took < autopilot.DIAG_ROUND_S + 1.5, took
        assert ticks >= 10
        assert await asyncio.wait_for(asyncio.to_thread(lambda: 42), 1) == 42
    finally:
        release.set()
        P.reset_cooldown()
    reasons = {r["path"]: r["reason_nl"] for r in ctx.db.fetch_dicts(
        "SELECT path, reason_nl FROM encoding_autopilot_skips")}
    assert set(reasons) == set(bad)
    assert any("geen antwoord binnen 0.4 s (share hangt?)" in r for r in reasons.values())
    assert any("tijdbudget van deze ronde op" in r for r in reasons.values())
    # het gezonde bestand ging gewoon naar de encoder
    assert result["submitted"] == 1
    assert [j["request"]["source_path"] for j in fake.jobs.values()] == [good]


async def test_n2_resubmit_never_stats_on_the_event_loop(ctx, setup, monkeypatch):
    from mediaguard.downloads import paths as P

    fake, tmp = setup
    path = _file(fake, tmp, "share-weg-gpu")
    _job(ctx, path, "failed", "Verificatie mislukt")  # oud: mag opnieuw
    monkeypatch.setattr(autopilot, "EXISTS_TIMEOUT_S", 0.3)
    release = _hang_stat(monkeypatch, "share-weg")
    try:
        (done, _), took, ticks = await _timed_round(ctx, autopilot._resubmit_due(ctx, 4))
        assert took < 2 and ticks >= 5 and done == 0
    finally:
        release.set()
        P.reset_cooldown()
    assert not fake.jobs  # deze ronde niet; geen fout, geen skip


async def test_n1_encoder_only_unreadable_is_not_a_broken_file(ctx, setup, monkeypatch):
    fake, tmp = setup
    _fake_ffprobe(monkeypatch, tmp, 0, "video")  # core leest de bestanden prima
    plan = _plan(ctx)
    paths = [_file(fake, tmp, f"gezond{i}-gpu", readable=False) for i in range(4)]
    for i, p in enumerate(paths):
        _item(ctx, plan, p, n=i + 1)
    result = await autopilot.run_round(ctx)
    rows = ctx.db.fetch_dicts("SELECT path, code, reason_nl, retry_after, updated_at FROM "
                              "encoding_autopilot_skips")
    # twee bestanden gediagnosticeerd (drempel), de rest van die map deze ronde overgeslagen;
    # geen reeks bestanden met 24 u → 7 d backoff en geen stop van de hele ronde
    assert len(rows) == autopilot.ENCODER_GROUP_THRESHOLD == 2
    for row in rows:
        assert row["code"] == autopilot.ENCODER_UNREADABLE
        assert autopilot.ENCODER_SIDE in row["reason_nl"] and "(poging" not in row["reason_nl"]
        wait = (datetime.fromisoformat(row["retry_after"])
                - datetime.fromisoformat(row["updated_at"]))
        assert wait <= timedelta(hours=1)
    assert result["submitted"] == 0 and result["complete"]
    # zichtbaar als onleesbaar (voor de encoder), niet als 'baan vol'
    assert autopilot.overview(ctx)["unreadable"] == 2
    # de 2 gediagnosticeerde bestanden plus de 2 uit dezelfde map die hun uur afwachten (N8)
    assert autopilot.plan_breakdown(ctx)["counts"]["encoder_onleesbaar"] == 4
    # encoder hersteld: na de korte wachttijd gaat alles gewoon door (en de skip verdwijnt, K9)
    for p in paths:
        fake.add_source(Path(p), codec="hevc", height=2160)
    ctx.db.execute("UPDATE encoding_autopilot_skips SET retry_after=?", (_ago(0.01),))
    await autopilot.run_round(ctx)
    assert {j["request"]["source_path"] for j in fake.jobs.values()} == set(paths)
    assert not ctx.db.fetch_all("SELECT path FROM encoding_autopilot_skips")


async def test_n1_streak_of_undiagnosable_unreadables_stops_the_round(ctx, setup, monkeypatch):
    fake, tmp = setup
    plan = _plan(ctx)
    # drie mappen; uit één map telt een reeks niet als encoderbreed (B3)
    bad = [_file(fake, tmp, f"onbekend{i}-gpu", readable=False, folder=f"map{i % 3}")
           for i in range(5)]
    for i, p in enumerate(bad):
        _item(ctx, plan, p, n=i + 1)
    good = _file(fake, tmp, "achteraan-gpu")
    _item(ctx, plan, good, n=60)
    ctx.db.execute("UPDATE optimization_items SET est_saving_bytes=est_saving_bytes+10000000000 "
                   "WHERE path LIKE '%onbekend%'")
    monkeypatch.setattr(autopilot, "diagnose_source",
                        lambda _p: ("bestaat; ffprobe niet beschikbaar in core", "unknown"))
    await autopilot.run_round(ctx)
    rows = ctx.db.fetch_dicts("SELECT path, code, reason_nl FROM encoding_autopilot_skips")
    assert len(rows) == autopilot.UNREADABLE_STREAK
    assert {r["code"] for r in rows} == {"ENCODER_UNAVAILABLE"}
    assert not any("(poging" in r["reason_nl"] for r in rows)
    assert not fake.jobs  # gestopt: niet doorgegaan alsof de encoder werkt


def _shift(ctx, minutes):
    """Tijd laten verstrijken: alle poortweigeringen ``minutes`` naar het verleden."""
    for r in ctx.db.fetch_dicts("SELECT path, retry_after, updated_at FROM "
                                "encoding_autopilot_skips"):
        back = [(datetime.fromisoformat(r[k]) - timedelta(minutes=minutes))
                .isoformat(timespec="seconds") for k in ("retry_after", "updated_at")]
        ctx.db.execute("UPDATE encoding_autopilot_skips SET retry_after=?, updated_at=? "
                       "WHERE path=?", (*back, r["path"]))


def _map_a_first(ctx, fake, tmp, monkeypatch, n_a):
    """Map A vooraan (encoder leest hem niet, core wel), map B gewoon leesbaar."""
    _fake_ffprobe(monkeypatch, tmp, 0, "codec_type=video")
    plan = _plan(ctx)
    a = [_file(fake, tmp, f"a{i}-gpu", readable=False, folder="mapA") for i in range(n_a)]
    b = [_file(fake, tmp, f"b{i}-gpu", folder="mapB") for i in range(3)]
    for i, p in enumerate(a):
        _item(ctx, plan, p, n=i + 1)
    for i, p in enumerate(b):
        _item(ctx, plan, p, n=100 + i)
    ctx.db.execute("UPDATE optimization_items SET est_saving_bytes=est_saving_bytes+10000000000 "
                   "WHERE path LIKE '%mapA%'")
    return a, b


async def test_b3_one_map_unreadable_for_encoder_never_stalls_other_maps(client, ctx, setup,
                                                                          monkeypatch):
    fake, tmp = setup
    a, b = _map_a_first(ctx, fake, tmp, monkeypatch, 3)
    result = await autopilot.run_round(ctx)  # ronde 1 (interval 10 min)
    assert {j["request"]["source_path"] for j in fake.jobs.values()} == set(b)
    assert result["submitted"] == 3 and result["complete"]
    skip = ctx.db.fetch_dicts("SELECT path, code FROM encoding_autopilot_skips")
    assert skip == [{"path": p, "code": autopilot.ENCODER_UNREADABLE} for p in a[:2]]
    # zichtbaar: melding, backofflijst en planitem met de actuele reden
    note = ctx.db.fetch_one("SELECT body, resolved_at FROM notifications WHERE dedupe_key=?",
                            (autopilot.UNREADABLE_KEY,))
    assert note["resolved_at"] is None
    assert "onleesbaar voor de encoder, wel voor MediaGuard (mount, mediaroots of rechten van " \
        "de encoder controleren)" in note["body"] and "a0-gpu.mkv" in note["body"]
    view = client.get("/api/v1/encoding/autopilot/backoff").json()
    assert view["unreadable"] == 2 and view["items"][0]["path"] == a[0]
    assert view["items"][0]["code"] == autopilot.ENCODER_UNREADABLE
    item = ctx.db.fetch_one("SELECT status, result_json FROM optimization_items WHERE path=?",
                            (a[0],))
    assert item["status"] == "encode_skipped"
    assert "Wacht tot" in item["result_json"] and autopilot.ENCODER_SIDE in item["result_json"]
    # volgende rondes: map A wacht het uur van a0/a1 af (N8: geen nieuwe probe, het venster blijft
    # vrij), nooit een stop of baan_vol; de rest van map A telt wel als onleesbaar voor de encoder
    for _ in range(2):
        _shift(ctx, 10)
        result = await autopilot.run_round(ctx)
        assert result["complete"]
    codes = {r["path"]: r["code"] for r in ctx.db.fetch_dicts(
        "SELECT path, code FROM encoding_autopilot_skips")}
    assert codes == {p: autopilot.ENCODER_UNREADABLE for p in a[:2]}
    info = autopilot.plan_breakdown(ctx)
    assert info["counts"]["encoder_onleesbaar"] == 3 and info["counts"]["baan_vol"] == 0
    assert "onleesbaar voor de encoder" in autopilot._cause_nl(info)


async def test_b3_single_file_with_20min_interval_does_not_stall(ctx, setup, monkeypatch):
    fake, tmp = setup
    a, b = _map_a_first(ctx, fake, tmp, monkeypatch, 1)
    for _ in range(5):  # interval 20 min, 100 minuten
        await autopilot.run_round(ctx)
        _shift(ctx, 20)
    assert {j["request"]["source_path"] for j in fake.jobs.values()} == set(b)
    # na de wachttijd (1 u) opnieuw geprobeerd (rij vernieuwd), zonder verdubbeling
    row = ctx.db.fetch_one("SELECT code, reason_nl, updated_at FROM encoding_autopilot_skips "
                           "WHERE path=?", (a[0],))
    assert row["code"] == autopilot.ENCODER_UNREADABLE and "(poging" not in row["reason_nl"]
    assert row["updated_at"] > _ago(0.75)


async def test_b3_encoder_wide_failure_over_three_maps_stops_the_round(ctx, setup, monkeypatch):
    fake, tmp = setup
    _fake_ffprobe(monkeypatch, tmp, 0, "codec_type=video")
    plan = _plan(ctx)
    bad = [_file(fake, tmp, f"x{i}-gpu", readable=False, folder=f"map{i}") for i in range(4)]
    for i, p in enumerate(bad):
        _item(ctx, plan, p, n=i + 1)
    later = _file(fake, tmp, "later-gpu", readable=False, folder="mapZ")
    _item(ctx, plan, later, n=90)
    result = await autopilot.run_round(ctx)
    rows = ctx.db.fetch_dicts("SELECT path, code, reason_nl, retry_after, updated_at FROM "
                              "encoding_autopilot_skips")
    assert {r["path"] for r in rows} == set(bad[:3])  # gestopt na de derde map
    assert {r["code"] for r in rows} == {"ENCODER_UNAVAILABLE"}
    assert not any("(poging" in r["reason_nl"] for r in rows)
    assert all(datetime.fromisoformat(r["retry_after"]) - datetime.fromisoformat(
        r["updated_at"]) <= timedelta(minutes=15) for r in rows)
    assert result["submitted"] == 0 and not result["complete"] and not fake.jobs
    # B4.2: zichtbaar met een eigen melding, niet stil als 'baan vol'
    assert result["encoder_wide"]
    note = _note(ctx, autopilot.WIDE_KEY)
    assert note["resolved_at"] is None
    assert "De encoder leest geen enkel bestand" in note["body"]
    # encoder leest weer: na de korte wachttijd een ingediende encode, de melding is weg
    for p in [*bad, later]:
        fake.add_source(Path(p), codec="hevc", height=2160)
    _shift(ctx, 16)
    result = await autopilot.run_round(ctx)
    assert result["submitted"] and not result["encoder_wide"]
    assert _note(ctx, autopilot.WIDE_KEY)["resolved_at"] is not None


def _note(ctx, key):
    return ctx.db.fetch_one("SELECT body, resolved_at FROM notifications WHERE dedupe_key=? "
                            "ORDER BY id DESC LIMIT 1", (key,))


def _roots(ctx, *roots):
    """Radarr-hoofdmappen zoals de bibliotheeksync ze vastlegt (lib_items.root_folder_path)."""
    now = utcnow()
    ctx.db.execute("INSERT INTO instances(id,app,media_type,name,url,created_at,updated_at) "
                   "VALUES ('radarr-films','radarr','movie','Films','http://x',?,?) "
                   "ON CONFLICT DO NOTHING", (now, now))
    for i, root in enumerate(roots):
        ctx.db.execute("INSERT INTO lib_items(instance_id,kind,provider_id,title,"
                       "root_folder_path,synced_at) VALUES ('radarr-films','movie',?,?,?,?)",
                       (9000 + i, f"Film {i}", f"{root}/", now))


def test_b4_source_group_is_library_root_or_mount_not_title_folder(ctx, monkeypatch):
    from mediaguard.downloads import paths as P

    monkeypatch.setattr(P, "_mountpoints", lambda: ["/", "/tmp", "/data"])
    group = autopilot.source_group
    # één map per film onder een echte mount: mount + eerste map eronder
    assert group("/data/films4k/Film4K 0/a.mkv", []) == "/data/films4k"
    assert group("/data/films4k/Film4K 1/b.mkv", []) == "/data/films4k"
    assert group("/data/films/Film 0/c.mkv", []) == "/data/films"
    assert group("/data/los.mkv", []) == "/data"
    # / en /tmp tellen niet als mount: dan de map zelf
    assert {group(f"/tmp/t/root{i}/x.mkv", []) for i in range(3)} == \
        {"/tmp/t/root0", "/tmp/t/root1", "/tmp/t/root2"}
    # een bekende bibliotheekwortel gaat voor, de langste eerst
    _roots(ctx, "/mnt/uhd", "/mnt/uhd/remux")
    roots = autopilot.library_roots(ctx)
    assert roots == ["/mnt/uhd/remux", "/mnt/uhd"]
    assert group("/mnt/uhd/Film A (2020)/a.mkv", roots) == "/mnt/uhd"
    assert group("/mnt/uhd/remux/Film B/b.mkv", roots) == "/mnt/uhd/remux"


async def test_b4_missing_mount_with_one_folder_per_film_never_stalls(client, ctx, setup,
                                                                      monkeypatch):
    fake, tmp = setup
    _fake_ffprobe(monkeypatch, tmp, 0, "codec_type=video")  # core leest alles
    _roots(ctx, tmp / "films4k", tmp / "films")
    plan = _plan(ctx)
    uhd = [_file(fake, tmp, "movie", readable=False, folder=f"films4k/Film4K {i}")
           for i in range(8)]
    ok = [_file(fake, tmp, "movie", folder=f"films/Film {i}") for i in range(3)]
    for i, p in enumerate(uhd):
        _item(ctx, plan, p, n=i + 1)
    for i, p in enumerate(ok):
        _item(ctx, plan, p, n=100 + i)
    ctx.db.execute("UPDATE optimization_items SET est_saving_bytes=est_saving_bytes+10000000000 "
                   "WHERE path LIKE '%films4k%'")
    result = await autopilot.run_round(ctx)
    # ronde 1: de gezonde films gaan door; films4k is één groep, geen encoderbrede stop
    assert {j["request"]["source_path"] for j in fake.jobs.values()} == set(ok)
    assert result["complete"] and not result["encoder_wide"]
    skips = ctx.db.fetch_dicts("SELECT path, code FROM encoding_autopilot_skips")
    assert skips == [{"path": p, "code": autopilot.ENCODER_UNREADABLE} for p in uhd[:2]]
    note = _note(ctx, autopilot.UNREADABLE_KEY)
    assert note["resolved_at"] is None and "films4k" in note["body"]
    assert _note(ctx, autopilot.WIDE_KEY) is None
    view = client.get("/api/v1/encoding/autopilot/backoff").json()
    assert [i["path"] for i in view["items"]] == uhd[:2]
    item = ctx.db.fetch_one("SELECT status, result_json FROM optimization_items WHERE path=?",
                            (uhd[0],))
    assert item["status"] == "encode_skipped" and autopilot.ENCODER_SIDE in item["result_json"]
    # anderhalf uur rondes van 10 min: nooit ENCODER_UNAVAILABLE, nooit 'baan vol'
    for _ in range(9):
        _shift(ctx, 10)
        result = await autopilot.run_round(ctx)
        assert result["complete"] and not result["encoder_wide"]
    codes = {r["code"] for r in ctx.db.fetch_dicts("SELECT code FROM encoding_autopilot_skips")}
    assert codes == {autopilot.ENCODER_UNREADABLE}
    info = autopilot.plan_breakdown(ctx)
    assert info["counts"]["encoder_onleesbaar"] == 8 and info["counts"]["baan_vol"] == 0


async def test_n8_big_unreadable_folder_first_never_clogs_the_window(ctx, setup, monkeypatch):
    fake, tmp = setup
    _fake_ffprobe(monkeypatch, tmp, 0, "codec_type=video")
    ctx.config.set("global", "", "encoding.autopilot_queue_depth", 1, "t")  # vrij = 1
    plan = _plan(ctx)
    eps = [_file(fake, tmp, f"ep{i}-gpu", readable=False, folder="Serie A") for i in range(40)]
    b = _file(fake, tmp, "b-gpu", folder="mapB")
    for i, p in enumerate(eps):
        _item(ctx, plan, p, n=i + 1)
    _item(ctx, plan, b, n=100)
    ctx.db.execute("UPDATE optimization_items SET est_saving_bytes=est_saving_bytes+10000000000 "
                   "WHERE path LIKE '%Serie A%'")
    for _ in range(2):  # ronde 1 en 2, interval 10 min
        await autopilot.run_round(ctx)
        _shift(ctx, 10)
    assert [j["request"]["source_path"] for j in fake.jobs.values()] == [b]
    # twee probes (drempel) voor de hele map in dat uur
    assert [r["path"] for r in ctx.db.fetch_dicts(
        "SELECT path FROM encoding_autopilot_skips ORDER BY path")] == eps[:2]


async def test_one_odd_file_atop_a_library_root_never_holds_the_root(ctx, setup, monkeypatch):
    fake, tmp = setup
    _fake_ffprobe(monkeypatch, tmp, 0, "codec_type=video")  # core leest alles
    _roots(ctx, tmp / "Movies")
    plan = _plan(ctx)
    # één vreemd bestand bovenaan (bv. attached_pic: core leest het, de encoder niet)
    odd = _file(fake, tmp, "movie", readable=False, folder="Movies/Vreemd")
    ok = [_file(fake, tmp, "movie", folder=f"Movies/Film {i}") for i in range(3)]
    _item(ctx, plan, odd, n=1)
    for i, p in enumerate(ok):
        _item(ctx, plan, p, n=10 + i)
    ctx.db.execute("UPDATE optimization_items SET est_saving_bytes=est_saving_bytes+10000000000 "
                   "WHERE path LIKE '%Vreemd%'")
    result = await autopilot.run_round(ctx)
    # alleen dat bestand wacht 1 u; de rest van de wortel gaat in dezelfde ronde door
    assert ctx.db.fetch_dicts("SELECT path, code FROM encoding_autopilot_skips") == \
        [{"path": odd, "code": autopilot.ENCODER_UNREADABLE}]
    assert {j["request"]["source_path"] for j in fake.jobs.values()} == set(ok)
    assert result["complete"] and not result["encoder_wide"]
    # de wortel telt niet als geblokkeerd: niets anders wacht als 'onleesbaar voor de encoder'
    assert autopilot._unreadable_groups(ctx, autopilot.library_roots(ctx)) == set()
    assert autopilot.plan_breakdown(ctx)["counts"]["encoder_onleesbaar"] == 1


async def test_n4_lane_full_is_not_a_gate_and_disabling_resolves_the_alert(ctx, setup):
    fake, tmp = setup
    ctx.config.set("global", "", "encoding.autopilot_empty_rounds_alert", 1, "t")
    plan = _plan(ctx)
    rest = _file(fake, tmp, "rest-dv")
    _item(ctx, plan, rest)
    autopilot._remember_skip(ctx, rest, "LANE_FULL", "cpu-baan zit vol")
    info = autopilot.plan_breakdown(ctx)
    assert info["open"] == 0 and info["counts"]["baan_vol"] == 1 and info["counts"]["poort"] == 0
    empty = {"submitted": 0, "retried": 0, "candidates": 0}
    assert autopilot.watch_empty_rounds(ctx, empty) is False  # werk loopt gewoon op de CPU

    def notes():
        return ctx.db.fetch_dicts("SELECT body, resolved_at FROM notifications WHERE "
                                  "dedupe_key=?", (autopilot.EMPTY_KEY,))

    assert not notes()
    ident = _file(fake, tmp, "identiteit-gpu")
    _item(ctx, plan, ident, n=2)
    autopilot._remember_skip(ctx, ident, "IDENTITY", "identiteit onzeker")
    assert autopilot.watch_empty_rounds(ctx, empty) is True
    assert "1 tegengehouden door een poort" in notes()[0]["body"]
    assert "1 wachten op een volle baan" in notes()[0]["body"]
    ctx.config.set("global", "", "encoding.autopilot_enabled", False, "t")
    assert (await autopilot.run_round(ctx))["waiting"] == "uitgeschakeld"
    assert notes()[0]["resolved_at"]


async def test_n5_one_round_at_a_time_and_requeue_all_or_nothing(ctx, setup, monkeypatch):
    fake, tmp = setup
    gate = asyncio.Event()
    real_tick = autopilot.tick

    async def slow_tick(c):
        await gate.wait()
        return await real_tick(c)

    monkeypatch.setattr(autopilot, "tick", slow_tick)
    first = asyncio.create_task(autopilot.run_round(ctx))
    await asyncio.sleep(0)
    assert await autopilot.run_round(ctx) == {"submitted": 0, "waiting": autopilot.ROUND_BUSY}
    gate.set()
    assert (await first).get("waiting") != autopilot.ROUND_BUSY
    monkeypatch.setattr(autopilot, "tick", real_tick)
    # 'Opnieuw aanbieden' faalt halverwege (bv. Busy): niets half uitgevoerd
    paths = [_file(fake, tmp, f"terug{i}-gpu") for i in range(2)]
    for p in paths:
        _job(ctx, p, "failed", "Kwaliteit te laag: VMAF 60")
        autopilot._remember_skip(ctx, p, "IDENTITY", "identiteit onzeker")
    calls = []
    real_audit = autopilot.audit

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("database bezet")
        return real_audit(*args, **kwargs)

    monkeypatch.setattr(autopilot, "audit", flaky)
    with pytest.raises(RuntimeError):
        autopilot.requeue_paths(ctx, paths, actor="test")
    assert len(ctx.db.fetch_all("SELECT path FROM encoding_autopilot_skips")) == 2
    assert not ctx.state_get(autopilot.REQUEUE_KEY, {})
    assert all(autopilot.retry_states(ctx)[p]["state"] == "permanent" for p in paths)


def _raw_job(ctx, path, status, error, *, trial=0, dv_test=None, by="admin", at=OLD):
    return ctx.db.execute_insert(
        "INSERT INTO encoding_jobs(source_path,status,error,trial_only,dv_test_id,policy_json,"
        "created_at,created_by,updated_at) VALUES (?,?,?,?,?,'{}',?,?,?)",
        (path, status, error, trial, dv_test, at, by, at))


def test_n6_repeated_rollback_becomes_final_until_requeue(ctx):
    path = "/f/terug.mkv"
    why = "Afgekeurd na activatie, origineel teruggezet: ondertitels weg"
    for _ in range(autopilot.ROLLED_BACK_FINAL - 1):
        _job(ctx, path, "rejected", why)
    st = autopilot.retry_states(ctx)[path]
    assert st["kind"] == "rolled_back" and not st["permanent"]
    _job(ctx, path, "rejected", why)
    st = autopilot.retry_states(ctx)[path]
    assert st["state"] == "permanent" and st["code"] == "ROLLED_BACK_FINAL"
    assert path in autopilot._known_paths(ctx)
    assert autopilot.overview(ctx)["permanent"] == 1  # zichtbaar in 'Wacht op de autopilot'
    # een andere uitkomst ertussen onderbreekt de reeks
    other = "/f/terug2.mkv"
    for status, error in (("rejected", why), ("failed", "Verificatie mislukt"),
                          ("rejected", why), ("rejected", why)):
        _job(ctx, other, status, error)
    assert not autopilot.retry_states(ctx)[other]["permanent"]
    autopilot.requeue_paths(ctx, [path], actor="test")
    assert path not in autopilot.retry_states(ctx)


def test_n7_manual_trial_and_dv_test_are_never_resubmitted(ctx):
    _raw_job(ctx, "/f/proef.mkv", "failed", "Verificatie mislukt", trial=1)
    _raw_job(ctx, "/f/dvtest.mkv", "failed", "Verificatie mislukt", dv_test=5)
    _raw_job(ctx, "/f/auto-proef.mkv", "failed", "Verificatie mislukt", trial=1,
             by="svc:av1-autopilot")
    _raw_job(ctx, "/f/proef-loopt.mkv", "running", None, trial=1)
    states = autopilot.retry_states(ctx)
    assert "/f/proef.mkv" not in states and "/f/dvtest.mkv" not in states
    assert states["/f/auto-proef.mkv"]["state"] == "retry"  # eigen poging van de autopilot
    assert states["/f/proef-loopt.mkv"]["state"] == "busy"  # geen productie ernaast


async def test_k1_conflict_review_does_not_flip_every_round(ctx, setup):
    from mediaguard.optimization.runner import sync_items

    fake, tmp = setup
    plan = _plan(ctx)
    path = _file(fake, tmp, "conflict-gpu")
    _item(ctx, plan, path)
    _job(ctx, path, "conflict_review", "De encoder meldt deze job als vervangen")
    autopilot.sync_plan_items(ctx, autopilot.retry_states(ctx))
    assert _items_by_status(ctx, plan)[path] == "encode_rejected"
    for _ in range(3):
        assert autopilot.sync_plan_items(ctx, autopilot.retry_states(ctx)) == 0
        sync_items(ctx)
    assert _items_by_status(ctx, plan)[path] == "encode_rejected"


def test_k3_source_gone_label(ctx):
    _job(ctx, "/f/weg.mkv", "skipped", None,
         skip="bron niet meer aanwezig; volgende scan controleert opnieuw: weg")
    st = autopilot.retry_states(ctx)["/f/weg.mkv"]
    assert st["code"] == "SOURCE_GONE" and not st["permanent"]
    assert "geen winst" not in st["reason_nl"]
    assert st["kind"] not in autopilot.ERROR_KINDS


def test_k4_requeue_marks_are_pruned(ctx):
    a, b = "/f/a.mkv", "/f/b.mkv"
    _job(ctx, a, "failed", "Kwaliteit te laag")
    _job(ctx, b, "failed", "Kwaliteit te laag")
    autopilot.requeue_paths(ctx, [a], actor="test")
    assert a in ctx.state_get(autopilot.REQUEUE_KEY, {})
    ctx.db.execute("DELETE FROM encoding_jobs WHERE source_path=?", (a,))  # geschiedenis weg
    autopilot.requeue_paths(ctx, [b], actor="test")
    assert set(ctx.state_get(autopilot.REQUEUE_KEY, {})) == {b}


def test_k5_status_hides_legacy_skips(client, ctx):
    ctx.db.execute("INSERT INTO encoding_autopilot_skips(path,code,reason_nl,retry_after,"
                   "updated_at) VALUES ('/f/oud.mkv','ALREADY_AV1','al AV1',?,?)",
                   (_ago(-20 * 24), _ago(10 * 24)))
    autopilot._remember_skip(ctx, "/f/nieuw.mkv", "IDENTITY", "identiteit onzeker")
    skipped = client.get("/api/v1/encoding/autopilot").json()["skipped"]
    assert [s["path"] for s in skipped] == ["/f/nieuw.mkv"]
    assert set(skipped[0]) == {"path", "code", "reason_nl", "retry_after"}


def test_k7_unreadable_alert_stays_until_a_full_round(ctx):
    autopilot._remember_skip(ctx, "/f/kapot.mkv", "UNREADABLE_SOURCE", "niet leesbaar")
    assert autopilot.notify_unreadable(ctx) == 1
    ctx.db.execute("UPDATE encoding_autopilot_skips SET retry_after=?", (_ago(0.1),))

    def resolved():
        return ctx.db.fetch_one("SELECT resolved_at FROM notifications WHERE dedupe_key=?",
                                (autopilot.UNREADABLE_KEY,))["resolved_at"]

    autopilot.notify_unreadable(ctx, {"submitted": 0, "waiting": "encoder heeft genoeg werk"})
    assert not resolved()  # niet opnieuw geprobeerd
    autopilot.notify_unreadable(ctx, {"submitted": 0, "candidates": 0, "complete": True})
    assert resolved()


async def test_k8_resubmit_skips_paths_for_a_full_lane(ctx, setup):
    from mediaguard.encoding import lanes

    fake, tmp = setup
    cpu = [_file(fake, tmp, f"cpu{i}-dv") for i in range(3)]
    gpu = _file(fake, tmp, "werk-gpu")
    for p in cpu:
        ctx.db.execute("UPDATE encoding_jobs SET lane='cpu' WHERE id=?",
                       (_job(ctx, p, "failed", "Verificatie mislukt"),))
    ctx.db.execute("UPDATE encoding_jobs SET lane='gpu' WHERE id=?",
                   (_job(ctx, gpu, "failed", "Verificatie mislukt"),))
    budget = lanes.LaneBudget(caps={"cpu": 1, "gpu": 2}, busy={"cpu": 1, "gpu": 0}, depth=3)
    done, skipped = await autopilot._resubmit_due(ctx, budget)
    assert done == 1 and skipped == 0 and budget.refusals() == 0
    assert [j["request"]["source_path"] for j in fake.jobs.values()] == [gpu]


async def test_k9_successful_submit_resets_the_doubling_counter(ctx, setup):
    fake, tmp = setup
    path = _file(fake, tmp, "teller-gpu")
    for _ in range(3):
        autopilot._remember_skip(ctx, path, "IDENTITY", "identiteit onzeker")
    await enc.submit(ctx, path=path, actor="svc:av1-autopilot")
    assert not ctx.db.fetch_all("SELECT path FROM encoding_autopilot_skips WHERE path=?", (path,))

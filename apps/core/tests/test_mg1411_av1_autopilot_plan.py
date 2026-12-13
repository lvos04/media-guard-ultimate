"""MediaGuard 1.4.11: AV1 stond stil omdat plan en autopilot op elkaar wachtten (NAS 13-12).

Plan 14 zette 714 eerder aangeboden HEVC-bestanden op 'encode_skipped' ("de autopilot bepaalt"),
maar de autopilot sloot diezelfde paden voor altijd uit (``retry_states``: 'blocked'/'final'),
dus vond hij nooit kandidaten. Deze tests dekken de zes eisen: één bron van waarheid, eindige
exponentiële backoff, definitief afgekeurd los van mislukt, opnieuw aanbieden (API), onleesbare
bestanden en de waakhond voor lege rondes.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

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
def setup(client, ctx, tmp_path):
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


def _file(fake, tmp_path, name, *, readable=True):
    p = tmp_path / "films" / f"{name}.mkv"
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
async def test_unreadable_files_never_abort_the_round_and_are_grouped(ctx, setup):
    fake, tmp = setup
    plan = _plan(ctx)
    bad = []
    for i in range(20):
        p = _file(fake, tmp, f"kapot{i:02d}-gpu", readable=False)  # encoder: 422 ffprobe
        bad.append(p)
        _item(ctx, plan, p, status="blocked", n=i + 1)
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

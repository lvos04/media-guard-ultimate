"""Harde eis gegevensbehoud bij de eerste start van een nieuwe versie (rooktest 1.3.3 → 1.3.4):
retentie wist niets vóór de eerste nachtronde na de upgrade, en een open mediaserver-overdracht
blijft open zolang er een ingestelde server is (ook zonder leesbare sleutel)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from mediaguard import __version__
from mediaguard.db import utcnow
from mediaguard.maintenance import api as maint
from mediaguard.maintenance import housekeeping
from mediaguard.mediaserver import servers as M
from mediaguard.mediaserver import service as S

OUD = "2026-11-01T12:00:00+00:00"  # ouder dan elke bewaartermijn (14/30 dagen)


def _upgrade_om(ctx, moment: datetime) -> None:  # type: ignore[no-untyped-def]
    ctx.state_set("app.version", {"version": __version__, "previous": "1.3.3",
                                  "fresh_install": False,
                                  "first_seen": moment.astimezone(UTC).isoformat(
                                      timespec="seconds")})


def test_retentie_wacht_na_een_upgrade_tot_de_eerste_nachtronde(ctx):  # type: ignore[no-untyped-def]
    middag = datetime.now().astimezone().replace(hour=13, minute=0, second=0, microsecond=0)
    _upgrade_om(ctx, middag - timedelta(minutes=5))
    ctx.db.execute("INSERT INTO hook_decisions(ts,instance_id,hook,decision) VALUES (?,?,?,?)",
                   (OUD, "sonarr-series", "pre_grab", "accept"))
    ctx.db.execute("INSERT INTO outbox_events(ts,topic,payload) VALUES (?,?,?)", (OUD, "t", "{}"))
    # eerste start na de upgrade, geen nachtronde van vandaag: toch niets opruimen
    assert not housekeeping.due_now(ctx, middag)
    assert "nightly" not in maint.run_cycle(ctx, middag)
    assert ctx.db.fetch_one("SELECT COUNT(*) AS n FROM hook_decisions")["n"] == 1
    assert ctx.db.fetch_one("SELECT COUNT(*) AS n FROM outbox_events")["n"] == 1
    # de eerstvolgende nachtronde (04:15) ruimt gewoon op
    nacht = (middag + timedelta(days=1)).replace(hour=4, minute=30)
    assert housekeeping.due_now(ctx, nacht)
    # een upgrade vóór 04:15 valt in de nachtronde van dezelfde dag
    _upgrade_om(ctx, middag.replace(hour=3))
    assert housekeeping.due_now(ctx, middag)


def _open_overdracht(ctx) -> int:  # type: ignore[no-untyped-def]
    txn = ctx.db.execute_insert(
        "INSERT INTO replacement_transactions(kind,library_path,final_path,staged_path,"
        "source_snapshot_json,state,encoding_job_id,created_at,updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        ("replace", "/data/f.mkv", "/data/f.mkv", "/work/x", "{}", "committed", 7, utcnow(),
         utcnow()))
    ctx.db.execute("INSERT INTO mediaserver_pending(transaction_id,path,kind,encoding_job_id,"
                   "test_after,created_at) VALUES (?,?,?,?,?,?)",
                   (txn, "/data/f.mkv", "replace", 7, "2099-01-01T00:00:00+00:00", utcnow()))
    return txn


@pytest.mark.parametrize("server", ["extra", "server1"])
def test_open_overdracht_blijft_bij_een_ingestelde_server_zonder_sleutel(ctx, server):  # type: ignore[no-untyped-def]
    if server == "extra":
        M.add(ctx, "jellyfin", "http://jellyleon:8096", "Jelly Leon", "test")
    else:
        ctx.config.set("global", "", "mediaserver.kind", "emby", "test")
        ctx.config.set("global", "", "mediaserver.url", "http://emby:8096", "test")
    txn = _open_overdracht(ctx)
    assert M.followed(ctx) == []  # sleutel ontbreekt of is onleesbaar
    asyncio.run(S.tick(ctx, sessions=False))
    row = ctx.db.fetch_one("SELECT result, done_at FROM mediaserver_pending "
                           "WHERE transaction_id=?", (txn,))
    assert (row["result"], row["done_at"]) == (None, None)


def test_zonder_ingestelde_server_blijft_de_wachtrij_leeg(ctx):  # type: ignore[no-untyped-def]
    txn = _open_overdracht(ctx)
    asyncio.run(S.tick(ctx, sessions=False))
    row = ctx.db.fetch_one("SELECT result, done_at FROM mediaserver_pending "
                           "WHERE transaction_id=?", (txn,))
    assert row["result"] == "skipped" and row["done_at"]


# -- ronde 2 (review 1.3.5) --------------------------------------------------------------------
def test_ontdekte_server_zonder_sleutel_sluit_overdracht(ctx):  # type: ignore[no-untyped-def]
    # server 1 automatisch gevonden (geen adres ingevuld), sleutel ontbreekt of is onleesbaar
    ctx.state_set("mediaserver_discovery",
                  {"servers": [{"kind": "emby", "url": "http://emby:8096"}]})
    txn = _open_overdracht(ctx)
    assert M.followed(ctx) == []
    asyncio.run(S.tick(ctx, sessions=False))
    row = ctx.db.fetch_one("SELECT result, done_at FROM mediaserver_pending "
                           "WHERE transaction_id=?", (txn,))
    assert (row["result"], row["done_at"]) == (None, None), dict(row)


def test_extra_server_sleutel_terug_overdracht_krijgt_een_taak(ctx):  # type: ignore[no-untyped-def]
    sid = M.add(ctx, "jellyfin", "http://127.0.0.1:1", "Jelly", "test")
    txn = _open_overdracht(ctx)  # ontstaan terwijl de sleutel ontbrak: geen taak per server
    asyncio.run(S.tick(ctx, sessions=False))
    ctx.secrets.set(M.secret_name(sid), "abc", "test")  # sleutel terug
    assert [s.id for s in M.followed(ctx)] == [sid]
    for _ in range(3):
        asyncio.run(S.tick(ctx, sessions=False))
    n = ctx.db.fetch_one("SELECT COUNT(*) AS n FROM mediaserver_server_results "
                         "WHERE transaction_id=? AND server_id=?", (txn, sid))["n"]
    assert n == 1


def test_sleutel_terug_overdracht_afgerond(ctx, monkeypatch):  # type: ignore[no-untyped-def]
    sid = M.add(ctx, "jellyfin", "http://127.0.0.1:1", "Jelly", "test")
    txn = _open_overdracht(ctx)
    asyncio.run(S.tick(ctx, sessions=False))
    assert ctx.db.fetch_one("SELECT done_at FROM mediaserver_pending WHERE transaction_id=?",
                            (txn,))["done_at"] is None

    async def ververst(c, _client, srv):  # type: ignore[no-untyped-def]
        c.db.execute("UPDATE mediaserver_server_results SET refreshed_at=? WHERE server_id=?",
                     (utcnow(), srv.id))
        return 1

    async def getest(c, _client, srv):  # type: ignore[no-untyped-def]
        c.db.execute("UPDATE mediaserver_server_results SET result='ok', done_at=? "
                     "WHERE server_id=? AND done_at IS NULL", (utcnow(), srv.id))
        return 1

    monkeypatch.setattr(S, "refresh_pending", ververst)
    monkeypatch.setattr(S, "run_playback_tests", getest)
    ctx.secrets.set(M.secret_name(sid), "abc", "test")
    asyncio.run(S.tick(ctx, sessions=False))
    row = ctx.db.fetch_one("SELECT result, done_at FROM mediaserver_pending "
                           "WHERE transaction_id=?", (txn,))
    assert row["result"] == "ok" and row["done_at"]


def test_verse_installatie_ruimt_direct_op(ctx):  # type: ignore[no-untyped-def]
    middag = datetime.now().astimezone().replace(hour=13, minute=0, second=0, microsecond=0)
    ctx.state_set("app.version", {"version": __version__, "previous": None,
                                  "fresh_install": True,
                                  "first_seen": (middag - timedelta(minutes=5)).astimezone(
                                      UTC).isoformat(timespec="seconds")})
    assert housekeeping.due_now(ctx, middag)


@pytest.mark.parametrize("first_seen", ["x", "toekomst"])
def test_onleesbare_of_toekomstige_first_seen_wacht_een_nacht(ctx, first_seen):  # type: ignore[no-untyped-def]
    middag = datetime.now().astimezone().replace(hour=13, minute=0, second=0, microsecond=0)
    if first_seen == "toekomst":  # klok liep voor bij de eerste start
        _upgrade_om(ctx, middag + timedelta(days=400))
    else:
        ctx.state_set("app.version", {"version": __version__, "previous": "1.3.3",
                                      "fresh_install": False, "first_seen": "x"})
    assert not housekeeping.due_now(ctx, middag)
    seen = datetime.fromisoformat(ctx.state_get("app.version")["first_seen"])
    assert seen == middag  # herschreven naar nu
    assert housekeeping.due_now(ctx, (middag + timedelta(days=1)).replace(hour=4, minute=30))


def test_upgrade_vlak_voor_het_slot_ruimt_om_0415_op(ctx):  # type: ignore[no-untyped-def]
    # gedocumenteerd venster: start tussen 00:00 en 04:15 → ronde om 04:15 dezelfde dag
    now = datetime.now().astimezone().replace(hour=4, minute=14, second=0, microsecond=0)
    _upgrade_om(ctx, now)
    assert housekeeping.due_now(ctx, now + timedelta(minutes=1))


def test_opnieuw_upgraden_na_terugzetten_wacht_weer_een_nacht(ctx, monkeypatch):  # type: ignore[no-untyped-def]
    # upgradebewijs 1.2.2 (schemaproef): 1.2.2 op de geüpgradede database herschrijft
    # app.version naar 1.2.2; de nieuwe upgrade krijgt dan een verse first_seen
    middag = datetime.now().astimezone().replace(hour=13, minute=0, second=0, microsecond=0)
    # klok vast: de nieuwe start valt om 12:55, niet op de echte tijd (tussen 00:00 en 04:15 rood)
    from mediaguard import notices
    monkeypatch.setattr(notices, "utcnow", lambda: (middag - timedelta(minutes=5)).astimezone(
        UTC).isoformat(timespec="seconds"))
    ctx.state_set("app.version", {"version": "1.2.2", "previous": __version__,
                                  "fresh_install": False, "first_seen": OUD})
    ctx.db.execute("INSERT INTO hook_decisions(ts,instance_id,hook,decision) VALUES (?,?,?,?)",
                   (OUD, "sonarr-series", "pre_grab", "accept"))
    assert not housekeeping.due_now(ctx, middag)
    assert "nightly" not in maint.run_cycle(ctx, middag)
    assert ctx.db.fetch_one("SELECT COUNT(*) AS n FROM hook_decisions")["n"] == 1
    assert ctx.state_get("app.version")["previous"] == "1.2.2"

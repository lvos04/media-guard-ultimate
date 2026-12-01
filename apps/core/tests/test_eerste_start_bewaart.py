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

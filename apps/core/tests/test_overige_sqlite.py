"""Tests die ook op PostgreSQL draaien nadat S9 de resterende SQLite-functies opschoonde."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from mediaguard.db import utcnow


def test_housekeeping_prunes_old_rows_only(ctx):
    from mediaguard.maintenance import housekeeping

    old = (datetime.now(UTC) - timedelta(days=60)).isoformat(timespec="seconds")
    new = datetime.now(UTC).isoformat(timespec="seconds")
    db = ctx.db
    for when in (old, new):
        jid = db.execute_insert("INSERT INTO jobs(job_type,status,created_at,finished_at) "
                                "VALUES ('library.sync','succeeded',?,?)", (when, when))
        db.execute("INSERT INTO job_logs(job_id,ts,level,message) VALUES (?,?,?,?)",
                   (jid, when, "info", "x"))
        db.execute("INSERT INTO outbox_events(ts,topic,payload) VALUES (?,?,?)",
                   (when, "t", "{}"))
        db.execute("INSERT INTO hook_decisions(ts,instance_id,hook,decision) VALUES "
                   "(?,?,?,?)", (when, "sonarr-series", "pre_grab", "accept"))
    db.execute("INSERT INTO jobs(job_type,status,created_at,finished_at) VALUES "
               "('backfill.run','failed',?,?)", (old, old))  # onopgelost: blijft
    out = housekeeping.prune(ctx)
    assert out["jobs"] == 1 and out["events"] == 1 and out["hook_decisions"] == 1
    assert db.fetch_one("SELECT COUNT(*) AS n FROM job_logs")["n"] == 1
    assert db.fetch_one("SELECT COUNT(*) AS n FROM jobs WHERE status='failed'")["n"] == 1
    result = housekeeping.run_nightly(ctx)
    assert "pruned" in result and ctx.state_get("maintenance.last_nightly")["at"]
    assert not housekeeping.due_now(ctx)  # vandaag al gedaan


def test_failed_release_check_retried_weekly_after_five_attempts(ctx):
    from mediaguard.recovery.release_check import due_for_check

    now = utcnow()
    txn = ctx.db.execute_insert(
        "INSERT INTO replacement_transactions(kind,library_path,final_path,staged_path,"
        "source_snapshot_json,state,created_at,updated_at) VALUES ('replace','/a','/a','/s',"
        "'{}','committed',?,?)", (now, now))
    item = ctx.db.execute_insert(
        "INSERT INTO quarantine_items(transaction_id,original_path,quarantine_path,method,"
        "status,created_at) VALUES (?,'/o','/q','move','restorable',?)", (txn, now))
    drie_dagen_geleden = (datetime.now(UTC) - timedelta(days=3)).isoformat(timespec="seconds")
    acht_dagen_geleden = (datetime.now(UTC) - timedelta(days=8)).isoformat(timespec="seconds")
    ctx.db.execute("INSERT INTO quarantine_release_checks(item_id,status,checks_json,"
                   "checked_at,attempts) VALUES (?,'failed','[]',?,5)",
                   (item, drie_dagen_geleden))
    assert item not in due_for_check(ctx)
    ctx.db.execute("UPDATE quarantine_release_checks SET checked_at=?", (acht_dagen_geleden,))
    assert item in due_for_check(ctx)

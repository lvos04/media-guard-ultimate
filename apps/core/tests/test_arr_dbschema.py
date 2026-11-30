"""Bugrapport 2026-11-30: gebundelde Sonarr mist QualityDefinitions.MinSize na de migratie.

De fixture is het echte schema van Sonarr 5.0.0.3041 (develop) met testgegevens: zo zag de
database eruit na een native restore van een v5-back-up onder de gebundelde 4.0.20."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import stat
from pathlib import Path

import pytest

from mediaguard.arr import dbschema

V5 = Path(__file__).with_name("data") / "sonarr-v5.0.0.3041-schema.sql"


def _v5_db(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.executescript(V5.read_text(encoding="utf-8"))
    conn.close()
    return path


def _rows(db: Path, table: str, cols: str) -> list[tuple]:
    with sqlite3.connect(db) as conn:
        out = conn.execute(f'SELECT {cols} FROM "{table}" ORDER BY "Id"').fetchall()
    conn.close()
    return out


def _digest(db: Path) -> str:
    """Inhoud van alle tabellen behalve de herstelde kolommen."""
    h = hashlib.sha256()
    with sqlite3.connect(db) as conn:
        for (t,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                 "ORDER BY name"):
            cols = [r[1] for r in conn.execute(f'PRAGMA table_info("{t}")')
                    if (t, r[1]) not in {("QualityDefinitions", c) for c in dbschema.SIZE_COLS}
                    and (t, r[1]) != ("ReleaseProfiles", "IndexerId")]
            sel = ",".join(f'"{c}"' for c in cols)
            for row in conn.execute(f'SELECT {sel} FROM "{t}" ORDER BY rowid'):
                h.update(repr((t, row)).encode())
    conn.close()
    return h.hexdigest()


def test_v5_database_faalt_zonder_herstel(tmp_path):
    db = _v5_db(tmp_path / "sonarr-series" / "sonarr.db")
    with sqlite3.connect(db) as conn, pytest.raises(sqlite3.OperationalError,
                                                    match="no such column: .*MinSize"):
        conn.execute('SELECT "QualityDefinitions"."MinSize" FROM "QualityDefinitions"')
    conn.close()
    plan = dbschema.check(db, "sonarr")
    assert plan is not None and not plan["doubt"]
    assert {(t, c) for t, c, *_ in plan["add"]} == {
        ("QualityDefinitions", "MinSize"), ("QualityDefinitions", "MaxSize"),
        ("QualityDefinitions", "PreferredSize"), ("ReleaseProfiles", "IndexerId")}
    text = dbschema.problem_text("sonarr", plan)
    assert text and "QualityDefinitions.MinSize ontbreekt" in text and "4.0.20.3014" in text


def test_herstel_zonder_verlies_en_idempotent(tmp_path):
    db = _v5_db(tmp_path / "sonarr-series" / "sonarr.db")
    defs = _rows(db, "QualityDefinitions", '"Id","Quality","Title"')
    before = _digest(db)
    lines = dbschema.repair_bundled(tmp_path, (("sonarr-series", "sonarr", 1),
                                               ("sonarr-anime", "sonarr", 2)))
    assert len(lines) == 1 and "databaseschema hersteld" in lines[0], lines
    # back-up eerst, alleen voor de eigenaar
    (bak,) = db.parent.glob("sonarr.db.voor-schemaherstel-*.bak")
    assert stat.S_IMODE(bak.stat().st_mode) == 0o600
    assert dbschema.check(bak, "sonarr")["add"]  # type: ignore[index] # de oude stand
    # definities en alle andere gegevens blijven, kolommen zijn er weer
    assert _rows(db, "QualityDefinitions", '"Id","Quality","Title"') == defs
    assert _digest(db) == before
    sizes = {q: (mn, mx, pf) for q, mn, mx, pf in _rows(
        db, "QualityDefinitions", '"Quality","MinSize","MaxSize","PreferredSize"')}
    assert sizes[3] == (10, 200, 150)      # door de gebruiker in v5 gezet (profielen)
    assert sizes[1] == (2, 100, 95)        # Sonarr-standaard
    assert sizes[21] == (35, None, 95)     # onbeperkt blijft onbeperkt
    assert _rows(db, "ReleaseProfiles", '"Name","IndexerId"') == [("Nederlands", 3)]
    with sqlite3.connect(db) as conn:
        # v4 kent ExcludedTags/IndexerIds niet: een INSERT zonder die kolommen moet lukken
        conn.execute('INSERT INTO "ReleaseProfiles"("Tags","Enabled","IndexerId") '
                     "VALUES ('[]',1,0)")
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    conn.close()
    plan = dbschema.check(db, "sonarr")
    assert plan == {"add": [], "defaults": [], "doubt": []}
    # tweede keer: niets te doen, geen nieuwe back-up
    assert dbschema.repair_bundled(tmp_path, (("sonarr-series", "sonarr", 1),)) == []
    assert len(list(db.parent.glob("*.bak"))) == 1


def test_onbekend_schema_blijft_onaangeroerd(tmp_path):
    db = _v5_db(tmp_path / "sonarr-series" / "sonarr.db")
    with sqlite3.connect(db) as conn:
        conn.execute('DROP TABLE "Tags"')
    conn.close()
    raw = db.read_bytes()
    (line,) = dbschema.repair_bundled(tmp_path, (("sonarr-series", "sonarr", 1),))
    assert line.startswith("LET OP: sonarr-series: niets aangepast.")
    assert "tabel Tags ontbreekt" in line and "Niet automatisch" in line
    assert db.read_bytes() == raw and not list(db.parent.glob("*.bak"))


def test_verwachte_schemas_kloppen_met_zichzelf():
    for app in ("sonarr", "radarr"):
        want = dbschema.expected(app)
        assert dbschema.plan(want["tables"], app) == {"add": [], "defaults": [], "doubt": []}
        assert len(want["quality_sizes"]) >= 20
        for cols in want["tables"].values():
            assert all(len(c) == 3 for c in cols.values())
    assert json.loads((dbschema.SCHEMAS / "sonarr.json").read_text())["migration"] == 217


def test_gezondheid_meldt_schemafout_en_herstartlus(ctx, tmp_path, monkeypatch):
    from mediaguard.instances import service
    from mediaguard.maintenance import status

    monkeypatch.setenv("MG_AIO_CONFIG", str(tmp_path))
    db = _v5_db(tmp_path / "sonarr-series" / "sonarr.db")
    state = {"present": True, "stale": False, "services": {"sonarr-series": {}},
             "warnings": []}
    monkeypatch.setattr(status, "supervisor_state", lambda _ctx: state)
    text = service.bundled_problem(ctx, "sonarr-series", "sonarr")
    assert text and "MinSize ontbreekt" in text
    # niet gebundeld (geen dienst van de supervisor): geen oordeel over andermans database
    assert service.bundled_problem(ctx, "sonarr-extern", "sonarr") is None
    dbschema.repair(db, "sonarr")
    assert service.bundled_problem(ctx, "sonarr-series", "sonarr") is None
    state["warnings"] = [{"service": "sonarr-series", "label_nl": "Sonarr (series)",
                          "restarts_24h": 4, "explanation_nl": "Laatste regel: x"}]
    assert "herstart steeds opnieuw (4× in 24 uur)" in str(
        service.bundled_problem(ctx, "sonarr-series", "sonarr"))


async def test_check_instance_degraded_met_reden(ctx, monkeypatch):
    from test_arr_fakes import FakeArr, seed_instances, wire

    from mediaguard.instances import service

    seed_instances(ctx)
    wire(ctx, "sonarr-series", FakeArr("sonarr"))
    monkeypatch.setattr(service, "bundled_problem", lambda *_: "Databaseschema past niet")
    res = await service.check_instance(ctx, "sonarr-series", notify=False)
    assert res["status"] == "degraded" and res["error"] == "Databaseschema past niet"
    assert res["api_key_valid"] is True
    monkeypatch.setattr(service, "bundled_problem", lambda *_: None)
    assert (await service.check_instance(ctx, "sonarr-series", notify=False))["status"] == \
        "healthy"


def test_native_restore_van_nieuwere_back_up_wordt_geweigerd():
    from mediaguard.migration import wizard

    with pytest.raises(wizard.StepBlocked, match="databaseschema 241"):
        wizard._require_known_schema("4.0.20.3014", "sonarr", 241)
    wizard._require_known_schema("4.0.20.3014", "sonarr", 217)
    wizard._require_known_schema("5.0.0.3041", "sonarr", 241)  # doel is zelf v5

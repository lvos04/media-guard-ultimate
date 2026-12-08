"""SQLite-schema optrekken op de werkkopie van de omzetting (ontwerp MG-140 §3.2 stap 3).

Een bron van 1.2.x of 1.3.0–1.3.2 krijgt eerst de bestaande SQLite-migraties tot ``157``
(kern) en ``027`` (AV1-engine), met dezelfde bijzondere stappen als ``db.Database``
(151: ``mg_legacy_event``; 156: cursorsleutel; 157: ``freeze_existing``). Dit draait alleen op
de werkkopie onder ``/work``; de live SQLite wordt nooit geopend. De cursorsleutel hoort bij de
installatie (``/config/secrets/core``), niet bij de kopie: ``core_dir`` is de live kernmap.

shortcut: de migratiecode blijft in ``db.Database`` staan (de SQLite-weg zonder PostgreSQL leeft
tot S8); deze module hergebruikt haar delen in plaats van ze te verhuizen.
"""
from __future__ import annotations

import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from mediaguard import event_keys, schema
from mediaguard.db import (
    MIGRATIONS_DIR,
    _greatest,
    _legacy_event,
    _owner_of,
    _split_sql,
    utc_measurement,
    utcnow,
)

_ENC_VERSION = re.compile(r"^(\d+)_")


def migreer_kern(conn: sqlite3.Connection, core_dir: Path, *,
                 basis_only: bool = False) -> list[str]:
    """Pas de ontbrekende kernmigraties toe (elk in een eigen transactie)."""
    conn.isolation_level = None
    # zoals db.Database._connect: freeze_existing leest op kolomnaam en gebruikt deze functies
    conn.row_factory = sqlite3.Row
    conn.create_function("mg_utc_measurement", 1, utc_measurement, deterministic=True)
    conn.create_function("greatest", -1, _greatest, deterministic=True)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations("
                 "version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)")
    files = sorted(MIGRATIONS_DIR.glob("*.sql"))
    applied = schema.versions_in(conn, "schema_migrations", "version")
    if applied - {f.stem for f in files}:
        raise schema.SchemaTooNew()
    # basis_only (omzetting SQLite → PG): 158 t/m 160 horen bij 201_hub_pool_en_job_revisie, de
    # werkkopie blijft op het schema van 200_basis. De export (PG → SQLite) wil het volle schema.
    pending = [f for f in files if f.stem not in applied and not (basis_only and f.stem >= "158_")]
    previous = max(applied, default="")
    first_protected = next((f for f in pending if f.stem >= "151_"), None)
    for file in pending:
        if applied and file == first_protected:
            # zoals db.Database: het schema vlak vóór de beschermde migraties
            previous = conn.execute("SELECT max(version) FROM schema_migrations"
                                    ).fetchone()[0] or ""
            if previous.startswith("155_") and any(
                    f.stem == "157_connector_evidence" for f in pending):
                from mediaguard.connector.evidence import check_155_reader

                check_155_reader(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            if file.stem == "151_outbox_event_identity":
                conn.create_function("mg_legacy_event", 5, _legacy_event, deterministic=True)
            if file.stem == "156_outbox_cursor_history":
                event_keys.ensure_key(event_keys.key_path(core_dir), _owner_of(core_dir))
                row = conn.execute("SELECT cursor_key FROM outbox_retention WHERE singleton=1"
                                   ).fetchone()
                if row and isinstance(row[0], str) and row[0].startswith(
                        event_keys.LEGACY_PREFIX):
                    event_keys.load_legacy(core_dir, row[0])
                    conn.execute("UPDATE outbox_retention SET cursor_key=? WHERE singleton=1",
                                 (event_keys.KEY_REF,))
            for statement in _split_sql(file.read_text(encoding="utf-8")):
                conn.execute(statement)
            if file.stem == "157_connector_evidence":
                from mediaguard.connector.evidence import freeze_existing

                freeze_existing(conn, previous=previous)
            conn.execute("INSERT INTO schema_migrations(version, applied_at) VALUES (?,?)",
                         (file.stem, utcnow()))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    conn.row_factory = None
    return [f.stem for f in pending]


def migreer_encoder(conn: sqlite3.Connection, migrations: Path, *,
                    basis_only: bool = False) -> list[int]:
    """AV1-engine: ontbrekende scripts op de eigen versietabel, ook vanaf een lege database
    (de engine maakt een verse database zelf op dezelfde manier)."""
    conn.isolation_level = None
    conn.execute("CREATE TABLE IF NOT EXISTS schema_versie ("  # zoals encoder Database.migrate
                 "versie INTEGER PRIMARY KEY, naam TEXT NOT NULL, toegepast_op TEXT NOT NULL)")
    scripts: dict[int, Path] = {}
    for path in sorted(migrations.glob("*.sql")):
        match = _ENC_VERSION.match(path.name)
        if not match or (version := int(match[1])) in scripts:
            raise ValueError("ongeldige of dubbele AV1-databasemigratie")
        scripts[version] = path
    have = schema.versions_in(conn, "schema_versie", "versie")
    if have - scripts.keys():
        raise schema.SchemaTooNew()
    done = []
    # basis_only: 028 en 029 horen bij 101_veiligheidsmeting_en_poging (zoals bij de kern).
    for version in sorted(v for v in scripts.keys() - have if not (basis_only and v > 27)):
        path = scripts[version]
        conn.executescript(path.read_text(encoding="utf-8"))  # zoals preupdate.migrate_encoders
        conn.execute("INSERT INTO schema_versie(versie, naam, toegepast_op) VALUES (?,?,?)",
                     (version, path.name, datetime.now(UTC).isoformat()))
        done.append(version)
    return done

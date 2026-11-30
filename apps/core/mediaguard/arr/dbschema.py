"""Databaseschema van de gebundelde Sonarr/Radarr controleren en zonder verlies herstellen.

Oorzaak (bugrapport 2026-11-30): een native restore van een back-up uit Sonarr v5 (develop)
zette een v5-database onder de gebundelde Sonarr 4.0.20. v5-migratie 207 haalde ``MinSize``,
``MaxSize`` en ``PreferredSize`` uit ``QualityDefinitions`` (naar de profielen) en 224 verving
``ReleaseProfiles.IndexerId`` door ``IndexerIds``. ``VersionInfo`` meldt die migraties als
gedaan, dus v4 voegt de kolommen nooit terug: "no such column: MinSize" bij elke start.

Het verwachte schema per gebundelde versie staat in ``schemas/<app>.json`` (gemaakt met
``python -m mediaguard.arr.dbschema dump`` op een verse database van de echte binary).
Herstel voegt alleen ontbrekende kolommen toe (met Sonarr's eigen standaardwaarden) en zet
een ontbrekende standaardwaarde op een extra v5-kolom; rijen en tabellen blijven staan.
Alles wat niet in die regels past, is twijfel: dan verandert er niets en volgt een melding.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import sys
import time
from functools import cache
from pathlib import Path
from typing import Any

SCHEMAS = Path(__file__).with_name("schemas")
SIZE_COLS = ("MinSize", "MaxSize", "PreferredSize")
# NOT NULL-kolom zonder standaard in het schema: de waarde die Sonarr's eigen migratie gaf
ADD_DEFAULTS = {("ReleaseProfiles", "IndexerId"): "0"}  # Sonarr-migratie 136
# extra NOT NULL-kolom uit v5 zonder standaard: v4 kent hem niet, dus elke INSERT faalt
EXTRA_DEFAULTS = {("ReleaseProfiles", "ExcludedTags"): "'[]'",  # v5-migratie 221
                  ("ReleaseProfiles", "IndexerIds"): "'[]'"}    # v5-migratie 224


@cache
def expected(app: str) -> dict[str, Any]:
    return json.loads((SCHEMAS / f"{app}.json").read_text(encoding="utf-8"))


def describe(conn: sqlite3.Connection) -> dict[str, dict[str, list[Any]]]:
    names = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    return {t: {r[1]: [r[2], r[3], r[4]] for r in conn.execute(f'PRAGMA table_info("{t}")')}
            for t in names}


def plan(actual: dict[str, dict[str, list[Any]]], app: str) -> dict[str, list]:
    """Verschil met het verwachte schema: wat te herstellen is en wat twijfel is."""
    want = expected(app)["tables"]
    add, defaults, doubt = [], [], []
    for table, cols in want.items():
        if table not in actual:
            doubt.append(f"tabel {table} ontbreekt")
            continue
        for col, (typ, notnull, dflt) in cols.items():
            if col in actual[table]:
                continue
            if notnull and dflt is None:
                dflt = ADD_DEFAULTS.get((table, col))
                if dflt is None:
                    doubt.append(f"verplichte kolom {table}.{col} ontbreekt")
                    continue
            add.append((table, col, typ, notnull, dflt))
    for table, cols in actual.items():
        for col, (_typ, notnull, dflt) in cols.items():
            if table in want and col not in want[table] and notnull and dflt is None:
                if (table, col) in EXTRA_DEFAULTS:
                    defaults.append((table, col, EXTRA_DEFAULTS[(table, col)]))
                else:
                    doubt.append(f"onbekende verplichte kolom {table}.{col}")
    return {"add": add, "defaults": defaults, "doubt": doubt}


def _open_ro(db: Path) -> sqlite3.Connection:
    # alleen-lezen en meteen weer dicht: houdt nooit een slot vast op de database van de fork
    return sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)


def check(db: Path, app: str) -> dict[str, list] | None:
    """``None`` als de database ontbreekt (nog nooit gestart); anders het plan."""
    if not db.is_file():
        return None
    with contextlib.closing(_open_ro(db)) as conn:
        return plan(describe(conn), app)


def problem_text(app: str, p: dict[str, list]) -> str | None:
    """Reden voor de gezondheidsmeting, of ``None`` als het schema klopt."""
    items = p["doubt"] + [f"{t}.{c} ontbreekt" for t, c, *_ in p["add"]] + \
        [f"{t}.{c} mist een standaardwaarde" for t, c, _ in p["defaults"]]
    if not items:
        return None
    version = expected(app)["version"]
    how = ("Niet automatisch te herstellen; zet een back-up van vóór de migratie terug"
           if p["doubt"] else "Herstart de app, dan herstelt MediaGuard dit vóór de start")
    return (f"Databaseschema past niet bij de gebundelde {app.capitalize()} {version}: "
            f"{'; '.join(items[:6])}{' …' if len(items) > 6 else ''}. {how}.")


def _sizes(conn: sqlite3.Connection, app: str) -> dict[int, list[Any]]:
    """Groottes per kwaliteit: uit de profielen (waar v5 ze heen schreef) als alle profielen
    het eens zijn, anders Sonarr's eigen standaard voor die kwaliteit."""
    found: dict[int, set[str]] = {}

    def walk(items: Any) -> None:
        for item in items or []:
            if not isinstance(item, dict):
                continue
            q = item.get("quality")
            if isinstance(q, int) and all(k[0].lower() + k[1:] in item for k in SIZE_COLS):
                found.setdefault(q, set()).add(json.dumps(
                    [item[k[0].lower() + k[1:]] for k in SIZE_COLS]))
            walk(item.get("items"))

    with contextlib.suppress(sqlite3.Error):
        for (raw,) in conn.execute('SELECT "Items" FROM "QualityProfiles"'):
            with contextlib.suppress(ValueError, TypeError):
                walk(json.loads(raw))
    out = {int(q): v for q, v in expected(app)["quality_sizes"].items()}
    out.update({q: json.loads(next(iter(v))) for q, v in found.items() if len(v) == 1})
    return out


def _backup(db: Path) -> Path:
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    dest = db.with_name(f"{db.name}.voor-schemaherstel-{stamp}.bak")
    os.close(os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    try:
        with contextlib.closing(sqlite3.connect(db)) as src, \
                contextlib.closing(sqlite3.connect(dest)) as out:
            src.backup(out)
            out.execute("PRAGMA journal_mode=DELETE")
            if out.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise sqlite3.DatabaseError("back-up faalt integrity_check")
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    return dest


def _set_default(conn: sqlite3.Connection, table: str, col: str, dflt: str) -> None:
    """Standaardwaarde toevoegen zonder tabelherbouw (SQLite-documentatie, 'ALTER TABLE':
    een standaardwaarde verandert niets aan de opgeslagen rijen)."""
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                       (table,)).fetchone()[0]
    new, n = re.subn(rf'("{re.escape(col)}"\s+\w+\s+NOT NULL)(?=\s*[,)])', rf"\1 DEFAULT {dflt}",
                     sql)
    if n != 1:
        raise sqlite3.DatabaseError(f"kolomdefinitie {table}.{col} niet eenduidig")
    version = conn.execute("PRAGMA schema_version").fetchone()[0]
    conn.execute("PRAGMA writable_schema=ON")
    conn.execute("UPDATE sqlite_master SET sql=? WHERE type='table' AND name=?", (new, table))
    conn.execute(f"PRAGMA schema_version={int(version) + 1}")
    conn.execute("PRAGMA writable_schema=OFF")


def repair(db: Path, app: str) -> tuple[str, str]:
    """Alleen aanroepen als de fork gestopt is. Geeft (``ok``|``hersteld``|``twijfel``, tekst)."""
    p = check(db, app)
    if p is None or not (p["add"] or p["defaults"] or p["doubt"]):
        return "ok", ""
    if p["doubt"]:
        return "twijfel", problem_text(app, p) or ""
    backup = _backup(db)
    with contextlib.closing(sqlite3.connect(db, timeout=5, isolation_level=None)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            # opnieuw plannen binnen het slot: niemand kan nu nog iets veranderen
            p = plan(describe(conn), app)
            added = set()
            for table, col, typ, notnull, dflt in p["add"]:
                conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{col}" {typ}'
                             + (" NOT NULL" if notnull else "")
                             + (f" DEFAULT {dflt}" if dflt is not None else ""))
                added.add((table, col))
            if all(("QualityDefinitions", c) in added for c in SIZE_COLS):
                for q, vals in _sizes(conn, app).items():
                    conn.execute('UPDATE "QualityDefinitions" SET "MinSize"=?, "MaxSize"=?, '
                                 '"PreferredSize"=? WHERE "Quality"=?', (*vals, q))
            if ("ReleaseProfiles", "IndexerId") in added and "IndexerIds" in \
                    describe(conn)["ReleaseProfiles"]:
                # v4 kent één indexer (0 = alle); bij meerdere wordt het 'alle'
                conn.execute('UPDATE "ReleaseProfiles" SET "IndexerId"=CAST(json_extract('
                             '"IndexerIds", \'$[0]\') AS INTEGER) WHERE json_valid("IndexerIds")'
                             ' AND json_array_length("IndexerIds")=1')
            for table, col, dflt in p["defaults"]:
                _set_default(conn, table, col, dflt)
            if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise sqlite3.DatabaseError("integrity_check faalt na herstel")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    left = check(db, app)
    assert left is not None
    if left["add"] or left["defaults"] or left["doubt"]:
        raise sqlite3.DatabaseError(problem_text(app, left) or "schema na herstel onjuist")
    what = [f"{t}.{c} toegevoegd" for t, c, *_ in p["add"]] + \
        [f"standaardwaarde {t}.{c}" for t, c, _ in p["defaults"]]
    return "hersteld", f"{', '.join(what)}; back-up: {backup.name}"


def repair_bundled(config: Path, forks: tuple[tuple[str, str, int], ...]) -> list[str]:
    """Startstap vóór de forks: herstel per instantie, met logregels voor de supervisor."""
    lines = []
    for instance, app, _port in forks:
        db = config / instance / f"{app}.db"
        try:
            state, text = repair(db, app)
        except (OSError, sqlite3.Error) as exc:
            lines.append(f"LET OP: {instance}: schemaherstel mislukt, niets aangepast: {exc}")
            continue
        if state == "hersteld":
            lines.append(f"{instance}: databaseschema hersteld voor de gebundelde "
                         f"{app.capitalize()} {expected(app)['version']}: {text}")
        elif state == "twijfel":
            lines.append(f"LET OP: {instance}: niets aangepast. {text}")
    return lines


def _dump(db: str, app: str, version: str) -> None:  # pragma: no cover - hulpmiddel
    with contextlib.closing(sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro",
                                            uri=True)) as conn:
        out = {"app": app, "version": version,
               "migration": conn.execute("SELECT MAX(Version) FROM VersionInfo").fetchone()[0],
               "tables": describe(conn), "quality_sizes": {
                   str(q): [mn, mx, pf] for q, mn, mx, pf in conn.execute(
                       'SELECT "Quality","MinSize","MaxSize","PreferredSize" '
                       'FROM "QualityDefinitions" ORDER BY "Quality"')}}
    print(json.dumps(out, indent=1, sort_keys=True))


if __name__ == "__main__":  # pragma: no cover
    if sys.argv[1:2] == ["dump"] and len(sys.argv) == 5:
        _dump(*sys.argv[2:])
    else:
        sys.exit("gebruik: python -m mediaguard.arr.dbschema dump <db> <app> <versie>")

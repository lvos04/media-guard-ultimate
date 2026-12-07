"""Voorkom dat SQLite-dialect ongemerkt terugkeert in PostgreSQL-runtimecode.

Gescand: core (``apps/core/mediaguard``) en de encoder (``services/encoder/app``; draait als
``mg_encode`` ook op PostgreSQL). Aangrenzende stringliteralen (impliciete samenvoeging, ook
f-strings) worden eerst samengevoegd, zodat SQL over meerdere regels ook gezien wordt.
"""

from __future__ import annotations

import ast
import io
import re
import tokenize
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
ROOTS = (REPO / "apps/core/mediaguard", REPO / "services/encoder/app")

VERBODEN = re.compile(
    r"(?i)\b(?:IFNULL|strftime|julianday|unixepoch|group_concat|last_insert_rowid|datetime"
    r"|instr|total_changes)\s*\(|\bchanges\s*\(\s*\)"
    r"|\bINSERT\s+OR\s+(?:REPLACE|IGNORE)\b|\bAUTOINCREMENT\b|\bGLOB\b"
    r"|\bsqlite_(?:master|schema)\b|\bPRAGMA\b"
)
IS_SQL = re.compile(r"(?i)\b(?:SELECT|INSERT|UPDATE|DELETE|CREATE|ALTER|WITH|PRAGMA)\b")

# Alleen SQLite: hele bestanden (eigen SQLite-bestanden, import, omzetting, export, herstel).
SQLITE_BESTANDEN = (
    "apps/core/mediaguard/arr/",  # databases van Sonarr/Radarr zelf
    "apps/core/mediaguard/migration/",  # import van de oude losse installatie
    "apps/core/mediaguard/pg/omzetting.py", "apps/core/mediaguard/pg/export.py",
    "apps/core/mediaguard/pg/legacy_sqlite.py",
    "apps/core/mediaguard/maintenance/preupdate.py",
    "apps/core/mediaguard/maintenance/restore_trial.py",
    "apps/core/mediaguard/maintenance/sqlite_progress.py",
    "apps/core/mediaguard/maintenance/sqlite_recovery.py",
    "services/encoder/app/backups.py", "services/encoder/app/mediaguard/importer.py",
)
# Bestanden met een SQLite- én PostgreSQL-tak: alleen deze constructies, alleen in de SQLite-tak.
DIALECTTAK = {
    "apps/core/mediaguard/db.py": {"pragma", "sqlite_master"},  # klasse Database (SQLite)
    "apps/core/mediaguard/schema.py": {"sqlite_master"},
    "apps/core/mediaguard/maintenance/housekeeping.py": {"sqlite_master"},
    "apps/core/mediaguard/optimization/provider.py": {"sqlite_master", "pragma"},
    # sqlite3-verbinding op back-upkopieën en ``_pragma_check`` na ``on_pg``
    "apps/core/mediaguard/maintenance/api.py": {"pragma"},
    "services/encoder/app/db.py": {"pragma", "sqlite_master"},
    "services/encoder/app/onderhoud.py": {"pragma"},
}


def twee_args_max_min(sql: str) -> bool:
    """MAX/MIN met twee of meer argumenten (SQLite-scalair; PostgreSQL: GREATEST/LEAST), ook
    met geneste haakjes zoals ``MAX(COALESCE(a, 0), 1)``."""
    for match in re.finditer(r"(?i)\b(?:MAX|MIN)\s*\(", sql):
        diepte, i = 1, match.end()
        while i < len(sql) and diepte:
            teken = sql[i]
            diepte += {"(": 1, ")": -1}.get(teken, 0)
            if teken == "," and diepte == 1:
                return True
            i += 1
    return False


def strings(bron: str) -> list[tuple[int, str]]:
    """(regel, tekst) van elke reeks aaneengesloten stringliteralen; f-string-expressies
    worden een ``?``."""
    uit: list[tuple[int, str]] = []
    delen: list[str] = []
    start, fdiepte = 0, 0
    for token in tokenize.generate_tokens(io.StringIO(bron).readline):
        soort = token.type
        if soort == tokenize.FSTRING_START:
            fdiepte += 1
            start = start or token.start[0]
            continue
        if soort == tokenize.FSTRING_END:
            fdiepte -= 1
            continue
        if fdiepte:
            if soort == tokenize.FSTRING_MIDDLE:
                delen.append(token.string)
            elif token.string == "{":
                delen.append("?")
            continue
        if soort == tokenize.STRING:
            try:
                waarde = ast.literal_eval(token.string)
            except (SyntaxError, ValueError):
                continue
            if isinstance(waarde, str):
                start = start or token.start[0]
                delen.append(waarde)
            continue
        if soort in (tokenize.NL, tokenize.COMMENT):
            continue
        if delen:
            uit.append((start, "".join(delen)))
        delen, start = [], 0
    if delen:
        uit.append((start, "".join(delen)))
    return uit


def bevindingen(rel: str, bron: str) -> list[str]:
    if rel.startswith(SQLITE_BESTANDEN):
        return []
    toegestaan = DIALECTTAK.get(rel, set())
    fouten = []
    for regel, sql in strings(bron):
        if not IS_SQL.search(sql):
            continue
        treffers = {m.group(0).lower().split("(")[0].strip()
                    for m in VERBODEN.finditer(sql)} - toegestaan
        if twee_args_max_min(sql):
            treffers.add("max/min met twee argumenten")
        if treffers:
            fouten.append(f"{rel}:{regel}: {sorted(treffers)} in {sql[:120]!r}")
    return fouten


def test_detectie_ziet_geneste_haakjes_meerdere_regels_en_fstrings() -> None:
    bron = '''
q = ("UPDATE jobs SET attempts=MAX(COALESCE(attempts, 0) - 1, "
     "0) WHERE id=?")
r = f"SELECT instr(naam, 'x') FROM {tabel} WHERE a GLOB ?"
s = "SELECT MAX(id) FROM t WHERE x IN (1, 2)"
t = "SELECT name FROM sqlite_master"
'''
    fouten = bevindingen("apps/core/mediaguard/proef.py", bron)
    assert len(fouten) == 3, fouten
    assert "max/min met twee argumenten" in fouten[0]
    assert "glob" in fouten[1] and "instr" in fouten[1]
    assert "sqlite_master" in fouten[2]
    assert bevindingen("apps/core/mediaguard/db.py", t := 'x = "PRAGMA data_version"') == [], t
    assert bevindingen("services/encoder/app/x.py", 'x = "SELECT changes()"')


def test_postgresql_runtime_sql_bevat_geen_sqlite_dialect() -> None:
    fouten: list[str] = []
    gescand = 0
    for root in ROOTS:
        for path in root.rglob("*.py"):
            gescand += 1
            rel = path.relative_to(REPO).as_posix()
            fouten += bevindingen(rel, path.read_text("utf-8"))
    assert gescand > 100
    assert fouten == []

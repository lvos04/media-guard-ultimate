"""Voorkom dat SQLite-dialect ongemerkt terugkeert in PostgreSQL-runtimecode."""

from __future__ import annotations

import ast
import io
import re
import tokenize
from pathlib import Path

VERBODEN = re.compile(
    r"(?i)\b(?:IFNULL|strftime|julianday|unixepoch|group_concat|last_insert_rowid)\s*\("
    r"|\bINSERT\s+OR\s+(?:REPLACE|IGNORE)\b|\bAUTOINCREMENT\b"
    r"|\b(?:MAX|MIN)\s*\([^()\n]*,[^()\n]*\)"
)


def test_postgresql_runtime_sql_bevat_geen_sqlite_dialect() -> None:
    root = Path(__file__).parents[1] / "mediaguard"
    uitgezonderd = {"migration", "arr", "pg/omzetting.py", "pg/export.py",
                    "maintenance/preupdate.py"}
    fouten: list[str] = []
    for path in root.rglob("*.py"):
        rel = path.relative_to(root).as_posix()
        if any(rel == item or rel.startswith(item + "/") for item in uitgezonderd):
            continue
        tokens = tokenize.generate_tokens(io.StringIO(path.read_text("utf-8")).readline)
        for token in tokens:
            if token.type != tokenize.STRING:
                continue
            try:
                waarde = ast.literal_eval(token.string)
            except (SyntaxError, ValueError):
                continue
            sql = isinstance(waarde, str) and re.search(
                r"(?i)\b(?:SELECT|INSERT|UPDATE|DELETE|CREATE|ALTER|WITH|PRAGMA)\b", waarde)
            if sql and VERBODEN.search(waarde):
                fouten.append(f"{rel}:{token.start[0]}: {waarde[:120]}")
    assert fouten == []

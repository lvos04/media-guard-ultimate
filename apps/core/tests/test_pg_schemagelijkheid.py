"""MG-140 S2b: de PostgreSQL-basisschema's zijn gelijk aan het schema van alle SQLite-migraties.

Vergelijkt tabellen, kolommen (volgorde, type volgens de kolomtypekaart, NOT NULL,
standaardwaarde), primaire en unieke sleutels, indexen met de tekst van hun predicaat, vreemde
sleutels, de tekst van elke CHECK, triggers en de startgegevens. Daarna een gedragstest per
trigger: hetzelfde scenario op SQLite (uit de migraties) en op PostgreSQL geeft dezelfde uitkomst.

PostgreSQL 18 komt uit ``MG_TEST_PG_DSN`` (een server waarop de test databases mag maken en
weggooien) of uit een wegwerpcontainer ``postgres:18`` via docker. Zonder psycopg of zonder
PostgreSQL slaat de test over.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from mediaguard.read_observation import utc_measurement

psycopg = pytest.importorskip(
    "psycopg", reason="psycopg of libpq ontbreekt: PostgreSQL-schemaproef overgeslagen",
    exc_type=ImportError,  # zonder libpq geeft psycopg ImportError, geen ModuleNotFoundError
)

MEDIAGUARD = Path(__file__).resolve().parents[1] / "mediaguard"
CORE_SQLITE = MEDIAGUARD / "migrations"
ENCODE_SQLITE = Path(__file__).resolve().parents[3] / "services" / "encoder" / "app" / "migrations"
PG_MAP = MEDIAGUARD / "migrations_pg"
PG_FILES = {
    "core": PG_MAP / "core" / "200_basis.sql",
    "encode": PG_MAP / "encode" / "100_basis.sql",
}
KAART = (
    json.loads((PG_MAP / "kolomtypekaart.json").read_text(encoding="utf-8"))
    if (PG_MAP / "kolomtypekaart.json").exists()
    else {}
)
PG_IMAGE = "postgres:18"
BOEKHOUDING = {"schema_migrations", "schema_versie"}
# Willekeurige of tijdafhankelijke startwaarden: alleen vorm en type worden vergeleken.
VLUCHTIG = {
    ("core", "offsite_target_generation", "generation"): lambda v: re.fullmatch(r"[0-9a-f]{32}", v),
    ("core", "outbox_generation", "generation"): lambda v: isinstance(v, bytes) and len(v) == 16,
    ("core", "outbox_cursor_history", "witness"): lambda v: isinstance(v, bytes) and len(v) == 16,
    ("core", "hub_pool_revision", "revision"): lambda v: re.fullmatch(r"[0-9a-f]{32}", v),
    ("encode", "functie", "gewijzigd_op"): lambda v: re.fullmatch(
        r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", v
    ),
}
# CHECK's die bewust anders luiden (genormaliseerd): typeof/length van SQLite wordt octet_length.
CHECK_VERTAALD = {
    "typeof ( witness ) = 'blob' and length ( witness ) = 16": "octet_length ( witness ) = 16",
    "length ( generation ) = 16": "octet_length ( generation ) = 16",
}
FK_ACTIE = {"a": "NO ACTION", "r": "RESTRICT", "c": "CASCADE", "n": "SET NULL", "d": "SET DEFAULT"}


# -- SQLite uit de migraties ------------------------------------------------------------
def sqlite_schema(schema: str) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("PRAGMA foreign_keys=ON")
    if schema == "core":
        # Zoals mediaguard.db: de tabel uit code, en de functie die migratie 151 alleen op
        # bestaande rijen nodig heeft.
        conn.create_function("mg_legacy_event", 5, lambda *_: None)
        conn.execute(
            "CREATE TABLE schema_migrations(version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        folder = CORE_SQLITE
    else:
        # Zoals services/encoder/app/db.py._initialize.
        conn.execute(
            "CREATE TABLE schema_versie (versie INTEGER PRIMARY KEY, naam TEXT NOT NULL, "
            "toegepast_op TEXT NOT NULL)"
        )
        folder = ENCODE_SQLITE
    for path in sorted(folder.glob("*.sql")):
        conn.executescript(path.read_text(encoding="utf-8"))
    if schema == "core":  # zoals freeze_existing na 157 bij een verse installatie (MG-140 S3b)
        conn.execute("INSERT INTO connector_evidence_origin(schema_version) VALUES ('')")
    return conn


def sqlite_tables(conn: sqlite3.Connection) -> list[str]:
    return [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name"
        )
    ]


def rowid_alias(conn: sqlite3.Connection, table: str) -> str | None:
    pk = [r for r in conn.execute(f"PRAGMA table_info('{table}')") if r[5]]
    return pk[0][1] if len(pk) == 1 and pk[0][2].upper() == "INTEGER" else None


def norm_default(value: str | None) -> str | None:
    if value is None:
        return None
    value = re.sub(r"::[a-z ]+$", "", value.strip())
    if value == ("to_char((statement_timestamp() AT TIME ZONE 'UTC'::text), "
                 "'YYYY-MM-DD HH24:MI:SS'::text)"):
        return "CURRENT_TIMESTAMP"  # UTC-tekst zoals SQLite (encode kent geen eigen functie)
    if len(value) >= 2 and value[0] == value[-1] == "'":
        value = value[1:-1].replace("''", "'")
    return value


def norm_expr(text: str | None) -> str | None:
    """Een CHECK of indexpredicaat van SQLite of PostgreSQL in één vergelijkbare notatie."""
    if text is None:
        return None
    text = re.sub(r"::(?:text|bigint|integer|numeric|double precision|bytea|boolean)\b", "", text)
    text = re.sub(r"=\s*ANY\s*\(ARRAY\[(.*?)\]\)", r" IN (\1)", text)
    text = re.sub(r"<>\s*ALL\s*\(ARRAY\[(.*?)\]\)", r" NOT IN (\1)", text)
    # shortcut: haakjes voor groepering vallen weg (functie- en IN-haakjes blijven), dus een andere
    # voorrang van AND/OR valt niet op; volstaat zolang geen CHECK AND en OR mengt zonder haakjes.
    out: list[str] = []
    stack: list[bool] = []
    for n, part in enumerate(re.split(r"('(?:[^']|'')*')", text)):
        if n % 2:
            out.append(part)
            continue
        for word in re.findall(r"\w+|\S", part):
            if word == "(":
                prev = out[-1].lower() if out else ""
                stack.append(bool(re.fullmatch(r"\w+", prev)) and prev not in ("and", "or", "not"))
                if stack[-1]:
                    out.append(word)
            elif word == ")":
                if stack.pop():
                    out.append(word)
            else:
                out.append(word.lower())
    return " ".join(out)


def sqlite_checks(sql: str) -> list[str]:
    """De tekst binnen elke CHECK (...) van een CREATE TABLE."""
    sql = re.sub(r"--[^\n]*", "", sql)
    found = []
    for match in re.finditer(r"\bCHECK\s*\(", sql, re.I):
        depth, pos = 1, match.end()
        while depth:
            char = sql[pos]
            if char == "'":
                pos = re.compile(r"'(?:[^']|'')*'").match(sql, pos).end() - 1
            elif char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            pos += 1
        found.append(sql[match.end() : pos - 1])
    return found


# -- PostgreSQL ----------------------------------------------------------------------
def _wait(dsn: str, seconds: float = 60) -> None:
    deadline = time.monotonic() + seconds
    while True:
        try:
            with psycopg.connect(dsn, connect_timeout=2):
                return
        except psycopg.OperationalError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.5)


@pytest.fixture(scope="module")
def pg_server() -> Iterator[str]:
    if dsn := os.environ.get("MG_TEST_PG_DSN"):
        yield dsn
        return
    if shutil.which("docker") is None:
        pytest.skip("geen PostgreSQL: MG_TEST_PG_DSN ontbreekt en docker is niet beschikbaar")
    name = f"mg140-s2b-schema-{uuid.uuid4().hex[:8]}"
    started = subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            name,
            "-e",
            "POSTGRES_HOST_AUTH_METHOD=trust",
            "-p",
            "127.0.0.1::5432",
            PG_IMAGE,
        ],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    if started.returncode != 0:
        pytest.skip(
            f"geen PostgreSQL: docker run {PG_IMAGE} mislukte: {started.stderr.strip()[-300:]}"
        )
    try:
        port = (
            subprocess.run(
                ["docker", "port", name, "5432/tcp"], capture_output=True, text=True, check=True
            )
            .stdout.split(":")[-1]
            .strip()
        )
        dsn = f"host=127.0.0.1 port={port} user=postgres dbname=postgres"
        _wait(dsn)
        yield dsn
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)


@contextlib.contextmanager
def new_database(pg_server: str, sql: dict[str, str]) -> Iterator[Any]:
    """Een nieuwe database (UTF-8, locale C.UTF-8) met de gegeven basisschema's."""
    database = f"mg_s2b_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(pg_server, autocommit=True) as admin:
        admin.execute(
            f"CREATE DATABASE {database} TEMPLATE template0 ENCODING 'UTF8' "
            "LOCALE_PROVIDER builtin BUILTIN_LOCALE 'C.UTF-8' LOCALE 'C'"
        )
    dsn = psycopg.conninfo.make_conninfo(pg_server, dbname=database)
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            for text in sql.values():
                with conn.transaction():
                    conn.execute(text)
            yield conn
    finally:
        with psycopg.connect(pg_server, autocommit=True) as admin:
            admin.execute(f"DROP DATABASE IF EXISTS {database} WITH (FORCE)")


def pg_sql() -> dict[str, str]:
    """Basisschema plus de vervolgbestanden (201_…, 101_…) in volgorde, als een verse start."""
    return {schema: "\n".join(f.read_text(encoding="utf-8")
                              for f in sorted(path.parent.glob("*.sql")))
            for schema, path in PG_FILES.items()}


@pytest.fixture
def pg(pg_server: str) -> Iterator[Any]:
    """Een nieuwe database met beide basisschema's, zoals een verse installatie."""
    with new_database(pg_server, pg_sql()) as conn:
        yield conn


def pg_columns(conn: Any, schema: str) -> dict[str, list[tuple]]:
    out: dict[str, list[tuple]] = {}
    for table, column, kind, nullable, default, identity in conn.execute(
        "SELECT table_name, column_name, data_type, is_nullable, column_default, is_identity "
        "FROM information_schema.columns WHERE table_schema = %s "
        "ORDER BY table_name, ordinal_position",
        (schema,),
    ):
        out.setdefault(table, []).append(
            (column, kind, nullable == "NO", default, identity == "YES")
        )
    return out


PG_INDEXES = """
SELECT c.relname, x.relname, i.indisunique, pg_get_expr(i.indpred, i.indrelid),
       ARRAY(SELECT a.attname FROM unnest(i.indkey::int2[]) WITH ORDINALITY AS k(n, o)
             JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.n 
             ORDER BY k.o)::text[],
       i.indoption::int2[],
       EXISTS (SELECT 1 FROM pg_constraint k WHERE k.conindid = i.indexrelid
               AND k.contype IN ('p', 'u'))
FROM pg_index i
JOIN pg_class c ON c.oid = i.indrelid
JOIN pg_class x ON x.oid = i.indexrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = %s
"""

PG_FKS = """
SELECT c.relname,
       ARRAY(SELECT a.attname FROM unnest(k.conkey) WITH ORDINALITY AS u(n, o)
             JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = u.n 
             ORDER BY u.o)::text[],
       p.relname,
       ARRAY(SELECT a.attname FROM unnest(k.confkey) WITH ORDINALITY AS u(n, o)
             JOIN pg_attribute a ON a.attrelid = k.confrelid AND a.attnum = u.n 
             ORDER BY u.o)::text[],
       k.confdeltype, k.confupdtype
FROM pg_constraint k
JOIN pg_class c ON c.oid = k.conrelid
JOIN pg_class p ON p.oid = k.confrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE k.contype = 'f' AND n.nspname = %s
"""


def extra_columns(schema: str) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for key in KAART.get("extra_kolommen", {}):
        s, table, column = key.split(".")
        if s == schema:
            out.setdefault(table, set()).add(column)
    return out


def extra_tables(schema: str) -> set[str]:
    return {
        key.split(".")[1] for key in KAART.get("extra_tabellen", {}) if key.startswith(schema + ".")
    }


SCHEMAS = pytest.mark.parametrize("schema", ["core", "encode"])


# -- schemagelijkheid ----------------------------------------------------------------------
@SCHEMAS
def test_tabellen_en_kolommen(pg: Any, schema: str) -> None:
    lite = sqlite_schema(schema)
    columns = pg_columns(pg, schema)
    extra = extra_columns(schema)
    assert set(columns) - extra_tables(schema) == set(sqlite_tables(lite))
    if schema == "core":
        assert len(sqlite_tables(lite)) == 123
    else:
        assert len(sqlite_tables(lite)) == 33  # 32 + schema_versie
    for table in sqlite_tables(lite):
        alias = rowid_alias(lite, table)
        want = []
        for _, name, decl, notnull, default, _pk in lite.execute(f"PRAGMA table_info('{table}')"):
            rule = (
                KAART["uitzonderingen"].get(f"{schema}.{table}.{name}")
                or KAART["standaard"][decl.upper()]
            )
            # Alleen de kolommen uit kaart.pk_zonder_null mogen NOT NULL krijgen zonder SQLite.
            pk_nn = f"{schema}.{table}.{name}" in KAART["pk_zonder_null"]["kolommen"]
            want.append(
                (
                    name,
                    rule["pg"] if name != alias else "bigint",
                    bool(notnull) or name == alias or pk_nn,
                    norm_default(default),
                    name == alias,
                )
            )
        got = [
            (c, kind, nn, norm_default(d), ident)
            for c, kind, nn, d, ident in columns[table]
            if c not in extra.get(table, set())
        ]
        assert got == want, table


@SCHEMAS
def test_primaire_en_unieke_sleutels(pg: Any, schema: str) -> None:
    lite = sqlite_schema(schema)
    want: set[tuple] = set()
    for table in sqlite_tables(lite):
        pk = [
            r[1]
            for r in sorted(lite.execute(f"PRAGMA table_info('{table}')"), key=lambda r: r[5])
            if r[5]
        ]
        if pk:
            want.add((table, tuple(pk), False))
        for _, name, unique, _, partial in lite.execute(f"PRAGMA index_list('{table}')"):
            if unique:
                cols = tuple(r[2] for r in lite.execute(f"PRAGMA index_info('{name}')"))
                want.add((table, cols, bool(partial)))
    extra = extra_columns(schema)
    got = {
        (table, tuple(cols), partial is not None)
        for table, _, unique, partial, cols, _, _ in pg.execute(PG_INDEXES, (schema,))
        if unique and table not in extra_tables(schema) and not set(cols) & extra.get(table, set())
    }
    assert got == want


@SCHEMAS
def test_indexen(pg: Any, schema: str) -> None:
    lite = sqlite_schema(schema)
    want = set()
    for name, table, sql in lite.execute(
        "SELECT name, tbl_name, sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL"
    ):
        where = re.search(r"\bWHERE\b(.*)$", sql, re.I | re.S)
        partial = norm_expr(where.group(1)) if where else None
        keys = [(r[2], bool(r[3])) for r in lite.execute(f"PRAGMA index_xinfo('{name}')") if r[5]]
        unique = {r[1]: r[2] for r in lite.execute(f"PRAGMA index_list('{table}')")}[name]
        want.add((name, table, bool(unique), partial, tuple(keys)))
    got = {
        (
            name,
            table,
            unique,
            norm_expr(partial),
            tuple(zip(cols, [bool(o & 1) for o in options], strict=True)),
        )
        for table, name, unique, partial, cols, options, constraint in pg.execute(
            PG_INDEXES, (schema,)
        )
        if not constraint and table not in extra_tables(schema)
    }
    assert got == want
    assert len(want) == (76 if schema == "core" else 22)


@SCHEMAS
def test_vreemde_sleutels(pg: Any, schema: str) -> None:
    lite = sqlite_schema(schema)
    want = set()
    for table in sqlite_tables(lite):
        groups: dict[int, list] = {}
        for row in lite.execute(f"PRAGMA foreign_key_list('{table}')"):
            groups.setdefault(row[0], []).append(row)
        for rows in groups.values():
            rows.sort(key=lambda r: r[1])
            parent = rows[0][2]
            to = [r[4] for r in rows]
            if None in to:
                to = [
                    r[1]
                    for r in sorted(
                        lite.execute(f"PRAGMA table_info('{parent}')"), key=lambda r: r[5]
                    )
                    if r[5]
                ]
            want.add((table, tuple(r[3] for r in rows), parent, tuple(to), rows[0][6], rows[0][5]))
    got = {
        (t, tuple(cols), p, tuple(to), FK_ACTIE[d], FK_ACTIE[u])
        for t, cols, p, to, d, u in pg.execute(PG_FKS, (schema,))
    }
    assert got == want
    assert want


@SCHEMAS
def test_checks_per_tabel(pg: Any, schema: str) -> None:
    lite = sqlite_schema(schema)
    want = []
    for table, sql in lite.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ):
        for check in sqlite_checks(sql):
            text = norm_expr(check)
            want.append((table, CHECK_VERTAALD.get(text, text)))
    got = [
        (table, norm_expr(definition.removeprefix("CHECK ")))
        for table, definition in pg.execute(
            "SELECT c.relname, pg_get_constraintdef(k.oid) FROM pg_constraint k "
            "JOIN pg_class c ON c.oid = k.conrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE k.contype = 'c' AND n.nspname = %s",
            (schema,),
        )
        if table not in extra_tables(schema)
    ]
    assert sorted(got) == sorted(want)
    assert len(want) == (58 if schema == "core" else 14)


@SCHEMAS
def test_triggers_met_dezelfde_namen(pg: Any, schema: str) -> None:
    lite = sqlite_schema(schema)
    want = set(
        lite.execute("SELECT name, tbl_name FROM sqlite_master WHERE type='trigger'").fetchall()
    )
    got = set(
        pg.execute(
            "SELECT t.tgname, c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE NOT t.tgisinternal AND n.nspname = %s",
            (schema,),
        ).fetchall()
    )
    assert got == want
    assert len(want) == (26 if schema == "core" else 0)


@SCHEMAS
def test_startgegevens_gelijk(pg: Any, schema: str) -> None:
    lite = sqlite_schema(schema)
    for table in sqlite_tables(lite):
        if table in BOEKHOUDING:
            continue
        cols = [r[1] for r in lite.execute(f"PRAGMA table_info('{table}')")]
        order = (
            ", ".join(
                r[1]
                for r in sorted(lite.execute(f"PRAGMA table_info('{table}')"), key=lambda r: r[5])
                if r[5]
            )
            or "1"
        )
        select = f"SELECT {', '.join(cols)} FROM {{}} ORDER BY {order}"  # noqa: S608
        want = lite.execute(select.format(table)).fetchall()
        got = pg.execute(select.format(f"{schema}.{table}")).fetchall()
        assert len(got) == len(want), table
        for lite_row, pg_row in zip(want, got, strict=True):
            for col, a, b in zip(cols, lite_row, pg_row, strict=True):
                check = VLUCHTIG.get((schema, table, col))
                if check:
                    assert check(a) and check(b), (table, col)
                else:
                    assert b == a, (table, col)
    assert pg.execute("SELECT count(*) FROM core.pg_meta").fetchone()[0] == 0


def test_kolomtypekaart_klopt_met_het_schema(pg: Any) -> None:
    columns = {s: pg_columns(pg, s) for s in ("core", "encode")}
    for key, rule in {**KAART["uitzonderingen"], **KAART["extra_kolommen"]}.items():
        schema, table, column = key.split(".")
        kind = {c[0]: c[1] for c in columns[schema][table]}[column]
        assert rule["pg"].startswith(kind), key
    pk_zonder_null, autoincrement = [], []
    for schema in ("core", "encode"):
        lite = sqlite_schema(schema)
        for table, sql in lite.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name"
        ):
            alias = rowid_alias(lite, table)
            for row in lite.execute(f"PRAGMA table_info('{table}')"):
                assert row[2].upper() in KAART["standaard"], (schema, table, row[1])
                if row[5] and not row[3] and row[1] != alias:
                    pk_zonder_null.append(f"{schema}.{table}.{row[1]}")
            if re.search(r"\bAUTOINCREMENT\b", sql, re.I):
                autoincrement.append(f"{schema}.{table}.{alias}")
    assert pk_zonder_null == KAART["pk_zonder_null"]["kolommen"]
    assert len(pk_zonder_null) == 28
    assert autoincrement == KAART["autoincrement"]["kolommen"]
    assert autoincrement == ["core.api_keys.id", "core.outbox_events.id", "encode.vastloper.id"]


# De drie mutaties van de tegenspreker (ronde 1): elk moet de schemaproef rood maken.
MUTATIES = [
    (
        "core",
        "'retry_scheduled','cancelled','paused')",
        "'retry_scheduled','cancelled')",
        "test_checks_per_tabel",
    ),
    (
        "encode",
        "per_library ON encode.scan_run (library_id) WHERE status='bezig'",
        "per_library ON encode.scan_run (library_id) WHERE status='klaar'",
        "test_indexen",
    ),
    (
        "core",
        "CHECK (octet_length(witness) = 16)",
        "CHECK (octet_length(witness) >= 0)",
        "test_checks_per_tabel",
    ),
]


@pytest.mark.parametrize(("schema", "old", "new", "proef"), MUTATIES)
def test_mutatie_maakt_de_proef_rood(
    pg_server: str, schema: str, old: str, new: str, proef: str
) -> None:
    sql = pg_sql()
    assert sql[schema].count(old) == 1
    sql[schema] = sql[schema].replace(old, new)
    with new_database(pg_server, sql) as conn, pytest.raises(AssertionError):
        globals()[proef](conn, schema)


# -- gedrag van functies en triggers ---------------------------------------------------------------
class Side:
    """Hetzelfde scenario op SQLite of op PostgreSQL (schema core)."""

    def __init__(self, conn: Any, postgres: bool) -> None:
        self.conn, self.postgres = conn, postgres
        if postgres:
            conn.execute("SET search_path = core")

    def run(self, sql: str, args: tuple = ()) -> list[tuple]:
        cur = self.conn.execute(sql.replace("?", "%s") if self.postgres else sql, args)
        return list(cur.fetchall()) if cur.description else []


def both(pg: Any) -> list[Side]:
    return [Side(sqlite_schema("core"), False), Side(pg, True)]


def test_mg_sqlite_integer_zoals_sqlite_cast(pg: Any) -> None:
    lite = sqlite_schema("core")
    for value in [
        "12",
        "  7",
        "-3",
        "+4",
        "abc",
        "",
        "12abc",
        "1e3",
        "3.9",
        "\t5",
        "007",
        "99999999999999999999",
        "-99999999999999999999",
        None,
    ]:
        want = lite.execute("SELECT CAST(? AS INTEGER)", (value,)).fetchone()[0]
        got = pg.execute("SELECT core.mg_sqlite_integer(%s)", (value,)).fetchone()[0]
        assert got == want, value


# Testtabel: utc.py van de tegenspreker (ronde 1) plus de randen van datetime.fromisoformat.
# Niet erin: '24:00:00' (Python 3.12 None, 3.14 de volgende dag; PostgreSQL NULL) en een lege
# breuk vlak voor de offset ('10:00:00.Z', Python een tijd, PostgreSQL NULL).
UTC_WAARDEN = [
    "2026-12-03T10:00:00+18:00",
    "2026-12-03T10:00:00-16:30",
    "2026-12-03T10:00:00+23:59",
    "2026-12-03T23:59:60",
    "2026-12-03T10:00:00+14:00",
    "2026-12-03T10:00:00+2400",
    "2026-12-03T10:00:00.1234567",
    "2026-12-03T10:00:00.1234565",
    "2026-12-03T10:00:00.9999999",
    "0001-01-01T00:00:00",
    "0001-01-01T00:30:00+01:00",
    "9999-12-31T23:59:59-01:00",
    "9999-12-31T23:59:59+01:00",
    "0001-01-01T00:30:00-01:00",
    "2026-12-03T10:00:00 +01:00",
    "2026-12-03T10:00:00  +01:00",
    "2026-12-03 10:00",
    "2026-12-03T10",
    "2026-12-03T10:00:00z",
    "2026-12-03T10:00:00+01",
    "２026-12-03",
    "2026-12-03T10:00:00.000+00:00",
    "2026-12-03T10:00:00-00:00",
    "2026-12-03T1:00:00",
    "2026-12-03\n",
    "2026-12-03T10:00:00\n",
    "20261203",
    "20261203T100000",
    "2026-12-03t10:00",
    "2026-12-03x10:00",
    "2026-12-03T10:00:00,5",
    "2026-W49-3",
    "2026W493",
    "2026-12-03T10:00:00+00:00:30",
    "2026-12-03T10:00:00+01:00:30.5",
    "2026-12-03T1000",
    "2026-12-03T100000.5",
    "2026-12-03T10:00:00.",
    "2026-12-03T10:00:00+1",
    "2026-12-03T10:00:00+01:0",
    "2026-12-03T10:00:00 Z",
    " 2026-12-03",
    "2026-12-03 ",
    "2026-12-03T10:00:00.5Z",
    "2026-12-03T10:00:00.123+0530",
    "2026-02-29",
    "2024-02-29T10:00",
    "2026-12-03T10:60",
    "2026-12-03T10:00:00.1234567890123",
    "2026-12-03T10:00:00+01:00Z",
    "2026-12-03T10:00:00-23:59:59.999999",
    "2026-12-03T10:00:00+24:00",
    "2026-12-03T10:00:00.12+01:00:00.123456",
    "2026-W53-1",
    "2020-W53-1",
    "2026-W00-1",
    "2026-W49-8",
    "2026-W49-3T10:00",
    "0000-01-01",
    "2026-13-01",
    "9999-12-31T23:59:59.999999",
    "2026-12-03T10:00:00+01:75",
    "2026-12-03T10:00:00+0130",
    "2026-12-03T10:00:00 ",
    "2026-12-03T10:00:00-0000",
    "2026-12-03T10:00Z",
    "2026-12-03T10Z",
    "2026-12-03T10:0000",
    "2026-12-03T1000:00",
    "2026-12-03T10:00:00+01:00:00.5",
    "2026-12",
    "2026-W49",
    "2026-12-03T10:00:00+0100:30",
]


def test_mg_utc_measurement_zoals_python(pg: Any) -> None:
    for value in [
        "2026-12-03T10:00:00",
        "2026-12-03T10:00:00+00:00",
        "2026-12-03 10:00:00",
        "2026-12-03T10:00:00.123456+02:00",
        "2026-12-03T10:00:00Z",
        "2026-12-03",
        "2026-12-03T10:00",
        "2026-12-03T23:30:00-05:30",
        "2026-12-03T10:00:00.5",
        "2026-12-03T10:00:00+0100",
        "geen tijd",
        "",
        "2026-13-01T00:00:00",
        "yesterday",
        "2026-02-30T00:00:00",
        None,
        *UTC_WAARDEN,
    ]:
        got = pg.execute("SELECT core.mg_utc_measurement(%s)", (value,)).fetchone()[0]
        assert got == utc_measurement(value), value


def test_mg_current_timestamp_heeft_de_sqlite_notatie(pg: Any) -> None:
    lite = sqlite_schema("core").execute("SELECT CURRENT_TIMESTAMP").fetchone()[0]
    got = pg.execute("SELECT core.mg_current_timestamp()").fetchone()[0]
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", got)
    assert len(got) == len(lite)


def test_trigger_bewijsvloer_audit_en_jobs(pg: Any) -> None:
    traces = []
    for side in both(pg):
        trace = []
        for _ in range(3):
            side.run("INSERT INTO audit_events(ts, actor, action) VALUES ('t', 'a', 'x')")
            side.run("INSERT INTO jobs(job_type, status, created_at) VALUES ('x', 'queued', 't')")
        state = (
            "SELECT key, value_json FROM system_state "
            "WHERE key IN ('evidence:audit_floor', 'evidence:job_floor') ORDER BY key"
        )
        for sql in (
            "DELETE FROM audit_events WHERE id = 2",
            "DELETE FROM audit_events WHERE id = 1",
            "UPDATE system_state SET value_json = '10abc' WHERE key = 'evidence:audit_floor'",
            "DELETE FROM audit_events WHERE id = 3",
            "DELETE FROM jobs WHERE id IN (3, 1)",
        ):
            side.run(sql)
            trace.append(side.run(state))
        for (stamp,) in side.run("SELECT updated_at FROM system_state"):
            assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", stamp)
        traces.append(trace)
    assert traces[0] == traces[1]
    assert traces[1][-1] == [("evidence:audit_floor", "10abc"), ("evidence:job_floor", "3")]


def test_trigger_offsite_generatie(pg: Any) -> None:
    secret = "INSERT INTO secrets(name, ciphertext, updated_at) VALUES (?, ?, 't')"
    setting = (
        "INSERT INTO settings_values(scope_type, scope_id, key, value_json, updated_at) "
        "VALUES (?, ?, ?, '1', 't')"
    )
    steps = [
        (secret, ("backup.offsite.s3_secret_key", b"x")),
        (secret, ("andere", b"x")),
        ("UPDATE secrets SET updated_at = 'u' WHERE name = ?", ("backup.offsite.s3_secret_key",)),
        ("UPDATE secrets SET updated_at = 'u' WHERE name = ?", ("andere",)),
        ("DELETE FROM secrets WHERE name = ?", ("backup.offsite.s3_secret_key",)),
        (secret, ("backup.offsite.webdav_password", b"y")),
        (setting, ("global", "", "BACKUP.Offsite.url")),
        (setting, ("global", "", "backup.offsite.keep")),
        (setting, ("instance", "x", "backup.offsite.url")),
        (setting, ("global", "", "backupXoffsite.url")),
        ("UPDATE settings_values SET value_json = '2' WHERE key = ?", ("BACKUP.Offsite.url",)),
        ("UPDATE settings_values SET value_json = '2' WHERE key = ?", ("backup.offsite.keep",)),
        ("DELETE FROM settings_values WHERE key = ?", ("BACKUP.Offsite.url",)),
        ("DELETE FROM settings_values WHERE key = ?", ("backup.offsite.keep",)),
    ]
    traces = []
    for side in both(pg):
        generation = "SELECT generation FROM offsite_target_generation WHERE id = 1"
        before = side.run(generation)[0][0]
        trace = []
        for sql, args in steps:
            side.run(sql, args)
            after = side.run(generation)[0][0]
            assert re.fullmatch(r"[0-9a-f]{32}", after)
            trace.append(after != before)
            before = after
        traces.append(trace)
    assert traces[0] == traces[1]
    assert traces[1] == [
        True,
        False,
        True,
        False,
        True,
        True,
        True,
        False,
        False,
        False,
        True,
        False,
        True,
        False,
    ]


def test_trigger_poolbron(pg: Any) -> None:
    setting = (
        "INSERT INTO settings_values(scope_type, scope_id, key, value_json, updated_at) "
        "VALUES (?, ?, ?, ?, 't')"
    )
    steps = [
        (setting, ("global", "", "recovery.truenas_url", '"a"')),
        ("UPDATE settings_values SET value_json = '\"a\"' WHERE key = 'recovery.truenas_url'", ()),
        ("UPDATE settings_values SET updated_at = 'u' WHERE key = 'recovery.truenas_url'", ()),
        ("UPDATE settings_values SET value_json = '\"b\"' WHERE key = 'recovery.truenas_url'", ()),
        (setting, ("global", "x", "recovery.truenas_verify_tls", "true")),
        (setting, ("global", "", "recovery.anders", "true")),
        ("DELETE FROM settings_values WHERE key = 'recovery.truenas_verify_tls'", ()),
        ("DELETE FROM settings_values WHERE key = 'recovery.truenas_url'", ()),
        (
            "INSERT INTO secrets(name, ciphertext, updated_at) VALUES ('truenas:apikey', ?, 't')",
            (b"k1",),
        ),
        ("UPDATE secrets SET ciphertext = ? WHERE name = 'truenas:apikey'", (b"k1",)),
        ("UPDATE secrets SET ciphertext = ? WHERE name = 'truenas:apikey'", (b"k2",)),
        ("UPDATE secrets SET updated_at = 'u' WHERE name = 'truenas:apikey'", ()),
        ("DELETE FROM secrets WHERE name = 'truenas:apikey'", ()),
    ]
    traces = []
    for side in both(pg):
        trace = []
        for sql, args in steps:
            side.run("DELETE FROM system_state WHERE key = 'truenas_pool_request_v1'")
            side.run("INSERT INTO system_state VALUES ('truenas_pool_request_v1', '{}', 't')")
            side.run(sql, args)
            trace.append(
                bool(side.run("SELECT 1 FROM system_state WHERE key = 'truenas_pool_request_v1'"))
            )
        traces.append(trace)
    assert traces[0] == traces[1]
    assert traces[1] == [
        False,
        True,
        True,
        False,
        True,
        True,
        True,
        False,
        False,
        True,
        False,
        True,
        False,
    ]


def test_trigger_outbox_bron_retentie_en_cursor(pg: Any) -> None:
    def snapshot(side: Side) -> tuple:
        witnesses = side.run("SELECT witness FROM outbox_cursor_history")
        assert all(isinstance(w, bytes) and len(w) == 16 for (w,) in witnesses)
        return (
            side.run("SELECT deleted_through, revision FROM outbox_retention"),
            side.run("SELECT revision, event_id FROM outbox_deletions ORDER BY revision"),
            side.run("SELECT revision, last_position FROM outbox_cursor_history ORDER BY revision"),
            side.run("SELECT event_id FROM outbox_source ORDER BY event_id"),
        )

    traces = []
    for side in both(pg):
        for _ in range(5):
            side.run("INSERT INTO outbox_events(ts, topic, payload) VALUES ('t', 'x', '{}')")
        births = side.run("SELECT event_id, birth FROM outbox_source ORDER BY event_id")
        # Zelfde type en lengte als CAST(X'01' || randomblob(16) AS BLOB).
        assert [e for e, _ in births] == [1, 2, 3, 4, 5]
        assert all(isinstance(b, bytes) and len(b) == 17 and b[0] == 1 for _, b in births)
        assert len({b for _, b in births}) == 5
        trace = [snapshot(side)]
        for sql in (
            "DELETE FROM outbox_events WHERE id IN (4, 2)",
            "DELETE FROM outbox_events WHERE id = 5",
            "INSERT INTO outbox_events(ts, topic, payload) VALUES ('t', 'x', '{}')",
            "DELETE FROM outbox_events WHERE id IN (6, 1, 3)",
        ):
            side.run(sql)
            trace.append(snapshot(side))
        traces.append(trace)
    assert traces[0] == traces[1]
    assert traces[1][-1][0] == [(6, 6)]

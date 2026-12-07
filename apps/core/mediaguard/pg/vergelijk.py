"""Inhoudsvergelijking SQLite ↔ PostgreSQL (ontwerp MG-140 §3.4). Gedeeld door de omzetting,
later ook door de export (S6) en het upgradebewijs (S8).

Per tabel: het aantal rijen en een inhoudshash. Een rij wordt genormaliseerd zoals
``sqlite_progress.row_bytes`` (int decimaal, float ``repr``, tekst UTF-8, bytes hex, NULL apart).
De bronwaarden gaan eerst door :func:`naar_doel` (wat PostgreSQL bewaart, bijvoorbeeld een
geheel getal in een tekstkolom als decimale tekst), zodat beide kanten dezelfde waarden hashen.

De hash is volgorde-onafhankelijk (som van de rij-hashes modulo 2**256): SQLite (BINARY) en
PostgreSQL (C.UTF-8) sorteren gemengde typen en tabellen zonder sleutel niet gelijk, en een
som laat dubbele rijen niet tegen elkaar wegvallen (anders dan XOR)."""
from __future__ import annotations

import hashlib
from collections.abc import Iterable, Sequence

from mediaguard.maintenance.sqlite_progress import row_bytes

MODULUS = 1 << 256
# PostgreSQL-kolomtype → wat SQLite ``typeof`` daarvoor oplevert (kolomtypekaart 'standaard')
TYPEOF = {"bigint": "integer", "text": "text", "double precision": "real", "bytea": "blob"}


class TypeFout(ValueError):
    """Een bronwaarde past niet bij de doelkolom. De omzetting stopt; niets gokken."""


def naar_doel(waarde: object, pgtype: str, kolom: str) -> object:
    """De bronwaarde zoals PostgreSQL haar bewaart (tekst als ``str``, of als UTF-8-``bytes``)."""
    if waarde is None:
        return None
    if pgtype == "text":
        if isinstance(waarde, str):
            if "\x00" in waarde:
                raise TypeFout(f"{kolom}: NUL-teken in tekst; PostgreSQL kan dat niet bewaren")
            return waarde
        if isinstance(waarde, int):
            return str(waarde)  # alleen waar de kaart 'integer' in een tekstkolom toestaat
        if not isinstance(waarde, bytes):
            raise TypeFout(f"{kolom}: {type(waarde).__name__} in een tekstkolom")
        if b"\x00" in waarde:
            raise TypeFout(f"{kolom}: NUL-teken in tekst")
        try:
            return waarde.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise TypeFout(f"{kolom}: ongeldige UTF-8 in tekst (byte {exc.start})") from None
    if pgtype == "bigint" and isinstance(waarde, int) and not isinstance(waarde, bool):
        return waarde
    if pgtype == "double precision" and isinstance(waarde, float):
        return waarde
    if pgtype == "bytea" and isinstance(waarde, bytes):
        return waarde
    raise TypeFout(f"{kolom}: {type(waarde).__name__} past niet in {pgtype}")


def _norm(waarde: object) -> object:
    if isinstance(waarde, memoryview):
        return bytes(waarde)
    return waarde


class Teller:
    """Rijtelling en volgorde-onafhankelijke inhoudshash."""

    def __init__(self) -> None:
        self.rijen = 0
        self._som = 0

    def voeg_toe(self, rij: Sequence[object]) -> None:
        digest = hashlib.sha256(row_bytes(map(_norm, rij))).digest()
        self._som = (self._som + int.from_bytes(digest, "big")) % MODULUS
        self.rijen += 1

    @property
    def hash(self) -> str:
        return f"{self._som:064x}"


def tel(rijen: Iterable[Sequence[object]]) -> tuple[int, str]:
    teller = Teller()
    for rij in rijen:
        teller.voeg_toe(rij)
    return teller.rijen, teller.hash


def pg_tabel(conn, tabel: str, kolommen: Sequence[str]) -> tuple[int, str]:  # type: ignore[no-untyped-def]
    """Telling en hash van een PostgreSQL-tabel (psycopg-verbinding), gestreamd."""
    from psycopg import sql

    schema, naam = tabel.split(".")
    query = sql.SQL("SELECT {} FROM {}").format(
        sql.SQL(", ").join(map(sql.Identifier, kolommen)), sql.Identifier(schema, naam))
    with conn.cursor(name="vergelijk") as cur:
        cur.itersize = 2000
        cur.execute(query)
        return tel(cur)

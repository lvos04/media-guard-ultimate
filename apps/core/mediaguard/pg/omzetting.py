"""Eenmalige omzetting SQLite → PostgreSQL (ontwerp MG-140 §3.2–§3.4).

Draait als subproces van de bewaker (``python -m mediaguard.pg.omzetting``, uid 568, ``nice``/
``ionice``), met PostgreSQL in de omzettingsconfiguratie en de diensten gestopt. Stappen:

1. ruimtecontrole (werkdataset ≥ 1,2 × bron, appdata ≥ 3 × bron + max_wal_size + 1 GB, plus
   1 × bron voor de bronset als die er nog niet is);
1b. bronset (§3.1): een ruwe, bytegelijke kopie van de SQLite-bestanden onder
   ``core/backups/voor-omzetting/<tijd>/``, één per bronidentiteit;
2. werkkopie onder ``/work/mediaguard-omzetting/`` via ``sqlite_recovery.checked_database``
   (nooit op de bron) en ``integrity_check``;
3. SQLite-migraties op de kopie (``legacy_sqlite``);
4. doelschema (secties ``@schema``…``@boekhouding``, zonder ``@startgegevens``) en
   ``core.pg_meta`` met een nieuw ``database_id``, ``klaar = false``;
5. typecontrole per waarde tegen de kolomtypekaart (``typeof``, NUL, UTF-8): een afwijking stopt;
6. per tabel één transactie: ``TRUNCATE`` + ``COPY`` + telling/hash + rij in ``pg_omzetting``;
   een tabel met status ``klaar`` en dezelfde bronhash wordt bij hervatten overgeslagen;
7. afronden: ``@sleutels``, ``@indexen``, ``@triggers``, ``setval``, schemaboekhouding,
   ``ANALYZE``;
8. verificatie; 9. token (``pg_meta`` → kopie → hoofdbestand, :mod:`mediaguard.pg.status`).

Bij elke fout: geen token, de bron onaangeroerd; de bewaker toont de reden (exitcode 3).
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import sqlite3
import stat
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from mediaguard.pg import legacy_sqlite, status, vergelijk

MIGRATIES_PG = Path(__file__).resolve().parents[1] / "migrations_pg"
WERKMAP = "mediaguard-omzetting"
EXIT_PROBLEEM = 3
GB = 1024**3
MAX_WAL = 512 * 1024**2  # cluster.config_text: max_wal_size
EXTRA_TABELLEN = ("core.pg_meta", "core.pg_omzetting", "core.interleave_checks")
AFRONDEN = "@afronden"
PY_TYPEOF = {int: "integer", float: "real", str: "text", bytes: "blob", type(None): "null"}

# Testhaak: na elke gekopieerde tabel (kill na N tabellen → hervatten).
na_tabel: Callable[[str], None] = lambda _tabel: None  # noqa: E731


class OmzetFout(RuntimeError):
    """Nette stop: geen token, niets gewist, de bron heel."""


@dataclass
class Kolom:
    naam: str
    pgtype: str
    toegestaan: frozenset[str]
    bron: str  # SQLite-expressie


# -- secties van de basisschema's ---------------------------------------------------------------
def secties(path: Path) -> dict[str, str]:
    """``-- @naam``-secties van een basisbestand."""
    uit: dict[str, list[str]] = {}
    huidig = None
    for regel in path.read_text(encoding="utf-8").splitlines():
        if regel.startswith("-- @"):
            huidig = regel[4:].split()[0]
            uit[huidig] = []
        elif huidig is not None:
            uit[huidig].append(regel)
    return {k: "\n".join(v) for k, v in uit.items()}


def kaart() -> dict:
    return json.loads((MIGRATIES_PG / "kolomtypekaart.json").read_text(encoding="utf-8"))


# -- stap 1 en 2 ------------------------------------------------------------------------------
def bronbestanden(config: Path) -> dict[str, Path]:
    return {"core": config / "core" / "mediaguard.db", "encode": config / "encode" / "app.db"}


def bron_grootte(config: Path) -> int:
    totaal = 0
    for path in bronbestanden(config).values():
        for staart in ("", "-wal"):
            with contextlib.suppress(FileNotFoundError):
                totaal += os.stat(f"{path}{staart}").st_size
    return totaal


def ruimtecontrole(config: Path, werk: Path, *, vrij: Callable[[Path], int] | None = None,
                   bronset_nodig: bool = False) -> None:
    vrij = vrij or (lambda p: shutil.disk_usage(p).free)
    bron = bron_grootte(config)
    nodig_werk = int(1.2 * bron)
    nodig_app = 3 * bron + MAX_WAL + GB + (bron if bronset_nodig else 0)
    tekort = []
    if (v := vrij(werk)) < nodig_werk:
        tekort.append(f"werkdataset ({werk}): {v // 2**20} MB vrij, {nodig_werk // 2**20} MB "
                      "nodig")
    if (v := vrij(config)) < nodig_app:
        tekort.append(f"appdata ({config}): {v // 2**20} MB vrij, {nodig_app // 2**20} MB nodig")
    if tekort:
        raise OmzetFout("te weinig vrije ruimte voor de omzetting naar PostgreSQL: "
                        + "; ".join(tekort) + ". Er is niets gewijzigd.")


BRONSET_MAP = ("core", "backups", "voor-omzetting")


def bestaande_bronset(config: Path, ident: dict) -> Path | None:
    for path in sorted(config.joinpath(*BRONSET_MAP).glob("*/bron.json")):
        if path.parent.name.startswith("."):
            continue  # onvoltooide tijdelijke map
        with contextlib.suppress(OSError, ValueError):
            if status.sqlite_identiteit_gelijk(json.loads(path.read_text(encoding="utf-8")),
                                               ident):
                return path.parent
    return None


def bronset(config: Path, werk: Path, ident: dict) -> Path:
    """§3.1 (vervangt ``_preupdate("upgrade")`` vóór de eerste omzetting): een ruwe kopie van
    de SQLite-bestanden (hoofdbestand, -wal, -shm) zoals de werkkopie ze leest: alleen lezen,
    nooit de live database openen, geen migratie, geen markering of manifest dat 1.3.8 leest.
    De controle (integrity_check) loopt op een tweede kopie, zodat de set bytegelijk blijft.
    Eén set per bronidentiteit; er wordt nooit een set gewist. Eigenaar: die van de kernmap."""
    from mediaguard.maintenance.sqlite_recovery import checked_database, database_files

    if (bestaand := bestaande_bronset(config, ident)) is not None:
        return bestaand
    basis = config.joinpath(*BRONSET_MAP)
    basis.mkdir(parents=True, exist_ok=True, mode=0o700)
    label, n = status.tijdlabel(), 1
    doel = basis / label
    while os.path.lexists(doel) or os.path.lexists(basis / f".{doel.name}.tmp"):
        n += 1  # een andere bron in dezelfde seconde: nooit een bestaande set overschrijven
        doel = basis / f"{label}-{n}"
    tmp = basis / f".{doel.name}.tmp"
    tmp.mkdir(mode=0o700)
    try:
        for map_, naam in (("core", "mediaguard.db"), ("encode", "app.db")):
            for staart in ("", "-wal", "-shm"):
                bron = config / map_ / (naam + staart)
                if not os.path.lexists(bron):
                    continue
                if not stat.S_ISREG(bron.lstat().st_mode):
                    raise OmzetFout(f"{bron.name} is geen regulier bestand; geen bronset gemaakt")
                (tmp / map_).mkdir(mode=0o700, exist_ok=True)
                shutil.copyfile(bron, tmp / map_ / bron.name)
                os.chmod(tmp / map_ / bron.name, 0o600)
        if status.sqlite_identiteit(config) != ident:
            raise OmzetFout("de SQLite-bron veranderde tijdens het maken van de bronset; geen "
                            "omzetting")
        werk.mkdir(parents=True, exist_ok=True)
        for map_, naam in (("core", "mediaguard.db"), ("encode", "app.db")):
            if (hoofd := tmp / map_ / naam).exists():
                with checked_database(werk, database_files(hoofd)):
                    pass  # zelfde controle als de werkkopie, op een kopie van de set
        (tmp / "bron.json").write_text(json.dumps(ident), encoding="utf-8")
        os.chmod(tmp / "bron.json", 0o600)
        if os.geteuid() == 0:  # pragma: no cover - vereist root
            st = os.stat(config / "core")
            for path in (tmp, *tmp.rglob("*")):
                os.chown(path, st.st_uid, st.st_gid)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)  # alleen de eigen, onvoltooide kopieën
        raise
    for path in (tmp, *(p for p in tmp.iterdir() if p.is_dir())):
        status._fsync_map(path)
    os.rename(tmp, doel)
    status._fsync_map(basis)
    return doel


def werkkopie(config: Path, werk: Path, encoder_migraties: Path,
              ident: dict) -> dict[str, Path]:
    """De gemigreerde kopie van beide databases. Een kopie van dezelfde bron (``klaar.json``
    met dezelfde identiteit) wordt hergebruikt, zodat hervatten dezelfde bronhashes ziet."""
    doel = werk / WERKMAP
    paden = {"core": doel / "core.db", "encode": doel / "encode.db"}
    marker = doel / "klaar.json"
    with contextlib.suppress(OSError, ValueError):
        if status.sqlite_identiteit_gelijk(json.loads(marker.read_text(encoding="utf-8")),
                                           ident):  # ook na een herstart (ander st_dev)
            return paden
    shutil.rmtree(doel, ignore_errors=True)
    doel.mkdir(parents=True, mode=0o700)
    from mediaguard.maintenance.sqlite_recovery import checked_database, database_files

    for naam, bron in bronbestanden(config).items():
        with contextlib.closing(sqlite3.connect(paden[naam])) as kopie:
            if bron.exists():
                with checked_database(doel, database_files(bron)) as (snapshot, _):
                    snapshot.backup(kopie)
            if kopie.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise OmzetFout(f"de werkkopie van {bron.name} is beschadigd")
            if naam == "core":
                legacy_sqlite.migreer_kern(kopie, config / "core", basis_only=True)
            else:
                legacy_sqlite.migreer_encoder(kopie, encoder_migraties, basis_only=True)
    marker.write_text(json.dumps(ident), encoding="utf-8")
    return paden


# -- stap 4 -----------------------------------------------------------------------------------
def doelschema(conn, database_id: str) -> None:  # type: ignore[no-untyped-def]
    """Basisschema zonder startgegevens, sleutels, indexen en triggers; in één transactie, met
    mg_core/mg_encode als eigenaar van wat er ontstaat."""
    core = secties(MIGRATIES_PG / "core" / "200_basis.sql")
    enc = secties(MIGRATIES_PG / "encode" / "100_basis.sql")
    with conn.transaction():
        conn.execute("SET LOCAL ROLE mg_core")
        # @schema niet: de schema's (met eigenaar en rechten) maakt Cluster.ensure_roles
        for naam in ("functies", "tabellen", "boekhouding"):
            conn.execute(core[naam])
        conn.execute("INSERT INTO core.pg_meta (database_id, klaar) VALUES (%s, false)",
                     (database_id,))
        conn.execute("SET LOCAL ROLE mg_encode")
        conn.execute(enc["tabellen"])


# -- stap 5 en 6 ------------------------------------------------------------------------------
def doeltabellen(conn) -> dict[str, list[tuple[str, str, bool]]]:  # type: ignore[no-untyped-def]
    """'schema.tabel' → [(kolom, type, nullable)] in kolomvolgorde."""
    uit: dict[str, list[tuple[str, str, bool]]] = {}
    for tabel, kolom, type_, nullable in conn.execute(
            "SELECT c.table_schema || '.' || c.table_name, c.column_name, c.data_type, "
            "c.is_nullable = 'YES' FROM information_schema.columns c "
            "JOIN information_schema.tables t USING (table_schema, table_name) "
            "WHERE c.table_schema IN ('core', 'encode') AND t.table_type = 'BASE TABLE' "
            "ORDER BY c.table_schema, c.table_name, c.ordinal_position"):
        if tabel not in EXTRA_TABELLEN:
            uit.setdefault(tabel, []).append((kolom, type_, nullable))
    return uit


def _sqlite_ident(naam: str) -> str:
    return '"' + naam.replace('"', '""') + '"'


def kolommen(tabel: str, doel: list[tuple[str, str, bool]], bron: sqlite3.Connection,
             k: dict) -> list[Kolom]:
    naam = tabel.split(".", 1)[1]
    bronkolommen = [r[1] for r in bron.execute(f"PRAGMA table_info({_sqlite_ident(naam)})")]
    extra = {key.rsplit(".", 1)[1]: v for key, v in k["extra_kolommen"].items()
             if key.rsplit(".", 1)[0] == tabel}
    verwacht = [kol for kol, _t, _n in doel if kol not in extra]
    if sorted(bronkolommen) != sorted(verwacht):
        raise OmzetFout(f"{tabel}: de kolommen van de bron ({', '.join(bronkolommen)}) wijken af "
                        f"van het doelschema ({', '.join(verwacht)})")
    pk_zonder_null = set(k["pk_zonder_null"]["kolommen"])
    uit = []
    for kol, type_, nullable in doel:
        if type_ not in vergelijk.TYPEOF:
            raise OmzetFout(f"{tabel}.{kol}: onbekend doeltype {type_}")
        sleutel = f"{tabel}.{kol}"
        if sleutel in k["uitzonderingen"]:
            toegestaan = set(k["uitzonderingen"][sleutel]["sqlite"])
        else:
            toegestaan = {vergelijk.TYPEOF[type_], "null"}
        if sleutel in pk_zonder_null or not nullable:
            toegestaan.discard("null")
        bronexpr = extra[kol]["bron"] if kol in extra else _sqlite_ident(kol)
        uit.append(Kolom(kol, type_, frozenset(toegestaan), bronexpr))
    return uit


def bronrijen(bron: sqlite3.Connection, tabel: str, kols: list[Kolom]) -> Iterator[list]:
    naam = tabel.split(".", 1)[1]
    cur = bron.execute(f"SELECT {', '.join(k.bron for k in kols)} "  # noqa: S608
                       f"FROM {_sqlite_ident(naam)}")
    while True:
        try:
            rijen = cur.fetchmany(2000)
        except sqlite3.OperationalError as exc:  # ongeldige UTF-8 in een tekstwaarde
            raise OmzetFout(f"{tabel}: {exc}") from None
        if not rijen:
            return
        for rij in rijen:
            uit = []
            for kol, waarde in zip(kols, rij, strict=True):
                gevonden = PY_TYPEOF.get(type(waarde), type(waarde).__name__)
                if gevonden not in kol.toegestaan:
                    raise OmzetFout(f"{tabel}.{kol.naam}: SQLite-type '{gevonden}' staat de "
                                    f"kolomtypekaart niet toe (toegestaan: "
                                    f"{', '.join(sorted(kol.toegestaan))}); niets gegokt")
                try:
                    uit.append(vergelijk.naar_doel(waarde, kol.pgtype, f"{tabel}.{kol.naam}"))
                except vergelijk.TypeFout as exc:
                    raise OmzetFout(str(exc)) from None
            yield uit


def bronhash(bron: sqlite3.Connection, tabel: str, kols: list[Kolom]) -> tuple[int, str]:
    return vergelijk.tel(bronrijen(bron, tabel, kols))


def kopieer(conn, bron: sqlite3.Connection, tabel: str, kols: list[Kolom],  # type: ignore[no-untyped-def]
            ident: dict) -> tuple[int, str]:
    from psycopg import sql
    from psycopg.types.json import Jsonb

    schema_, naam = tabel.split(".")
    doel = sql.Identifier(schema_, naam)
    namen = [k.naam for k in kols]
    teller = vergelijk.Teller()
    with conn.transaction():
        conn.execute(sql.SQL("TRUNCATE {}").format(doel))
        with conn.cursor() as cur, cur.copy(sql.SQL("COPY {} ({}) FROM STDIN").format(
                doel, sql.SQL(", ").join(map(sql.Identifier, namen)))) as copy:
            for rij in bronrijen(bron, tabel, kols):
                teller.voeg_toe(rij)
                copy.write_row(rij)
        doelrijen, doelhash = vergelijk.pg_tabel(conn, tabel, namen)
        if (doelrijen, doelhash) != (teller.rijen, teller.hash):
            hash_ = "gelijk" if doelhash == teller.hash else "anders"
            raise OmzetFout(f"{tabel}: verificatie mislukt (bron {teller.rijen} rijen, doel "
                            f"{doelrijen} rijen, hash {hash_})")
        conn.execute(
            "INSERT INTO core.pg_omzetting (tabel, bron_rijen, bron_hash, doel_rijen, doel_hash, "
            "status, bron_identiteit) VALUES (%s, %s, %s, %s, %s, 'klaar', %s) "
            "ON CONFLICT (tabel) DO UPDATE SET bron_rijen = EXCLUDED.bron_rijen, "
            "bron_hash = EXCLUDED.bron_hash, doel_rijen = EXCLUDED.doel_rijen, "
            "doel_hash = EXCLUDED.doel_hash, status = 'klaar', "
            "bron_identiteit = EXCLUDED.bron_identiteit",
            (tabel, teller.rijen, teller.hash, doelrijen, doelhash, Jsonb(ident)))
    return teller.rijen, teller.hash


def markeer_mislukt(conn, tabel: str, ident: dict) -> None:  # type: ignore[no-untyped-def]
    from psycopg.types.json import Jsonb

    with contextlib.suppress(Exception), conn.transaction():
        conn.execute(
            "INSERT INTO core.pg_omzetting (tabel, bron_rijen, bron_hash, status, "
            "bron_identiteit) VALUES (%s, 0, '', 'mislukt', %s) ON CONFLICT (tabel) "
            "DO UPDATE SET status = 'mislukt'", (tabel, Jsonb(ident)))


# -- stap 7 en 8 ------------------------------------------------------------------------------
def identiteitskolommen(conn) -> list[tuple[str, str]]:  # type: ignore[no-untyped-def]
    return [(r[0], r[1]) for r in conn.execute(
        "SELECT table_schema || '.' || table_name, column_name FROM information_schema.columns "
        "WHERE table_schema IN ('core', 'encode') AND is_identity = 'YES' ORDER BY 1, 2")]


def zet_reeksen(conn, sqlite_seq: dict[str, int], autoincrement: set[str]) -> None:  # type: ignore[no-untyped-def]
    """setval op max(kolom), voor AUTOINCREMENT-tabellen ook op sqlite_sequence; is_called =
    true, zodat de volgende waarde erboven ligt. Bron < 1 (lege tabel): de reeks blijft."""
    from psycopg import sql

    for tabel, kolom in identiteitskolommen(conn):
        schema_, naam = tabel.split(".")
        hoogste = conn.execute(sql.SQL("SELECT max({}) FROM {}").format(
            sql.Identifier(kolom), sql.Identifier(schema_, naam))).fetchone()[0]
        bron = hoogste or 0
        if f"{tabel}.{kolom}" in autoincrement:
            bron = max(bron, sqlite_seq.get(naam, 0))
        if bron >= 1:
            conn.execute("SELECT setval(pg_get_serial_sequence(%s, %s), %s, true)",
                         (tabel, kolom, bron))


def afronden(conn, paden: dict[str, Path], k: dict) -> None:  # type: ignore[no-untyped-def]
    core = secties(MIGRATIES_PG / "core" / "200_basis.sql")
    enc = secties(MIGRATIES_PG / "encode" / "100_basis.sql")
    with contextlib.closing(sqlite3.connect(paden["core"])) as c, \
            contextlib.closing(sqlite3.connect(paden["encode"])) as e:
        seq: dict[str, int] = {}
        for db in (c, e):
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence'").fetchone():
                seq.update(dict(db.execute("SELECT name, seq FROM sqlite_sequence")))
    with conn.transaction():
        conn.execute("SET LOCAL ROLE mg_core")
        for naam in ("sleutels", "indexen", "triggers"):
            conn.execute(core[naam])
        conn.execute("INSERT INTO core.schema_migrations (version, applied_at) VALUES "
                     "('200_basis', %s) ON CONFLICT DO NOTHING",
                     (datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),))
        conn.execute("SET LOCAL ROLE mg_encode")
        for naam in ("sleutels", "indexen"):
            conn.execute(enc[naam])
        conn.execute("INSERT INTO encode.schema_versie (versie, naam, toegepast_op) "
                     "VALUES (100, '100_basis.sql', %s) "
                     "ON CONFLICT DO NOTHING", (datetime.now(UTC).isoformat(),))
        conn.execute("RESET ROLE")
        zet_reeksen(conn, seq, set(k["autoincrement"]["kolommen"]))
        conn.execute(
            "INSERT INTO core.pg_omzetting (tabel, bron_rijen, bron_hash, status, "
            "bron_identiteit) SELECT %s, 0, '', 'klaar', bron_identiteit FROM core.pg_omzetting "
            "LIMIT 1 ON CONFLICT (tabel) DO UPDATE SET status = 'klaar'", (AFRONDEN,))
    conn.execute("ANALYZE")


def verifieer(conn, tabellen: list[str]) -> None:  # type: ignore[no-untyped-def]
    from psycopg import sql

    fouten = []
    stand = {r[0]: r[1:] for r in conn.execute(
        "SELECT tabel, status, doel_rijen FROM core.pg_omzetting")}
    for tabel in tabellen:
        status_, rijen = stand.get(tabel, (None, None))
        schema_, naam = tabel.split(".")
        geteld = conn.execute(sql.SQL("SELECT count(*) FROM {}").format(
            sql.Identifier(schema_, naam))).fetchone()[0]
        if tabel in ("core.schema_migrations", "encode.schema_versie") and rijen is not None:
            rijen += 1  # + de basismigratie (afronden)
        if status_ != "klaar" or geteld != rijen:
            fouten.append(f"{tabel}: status {status_}, verwacht {rijen} rijen, gevonden {geteld}")
    for tabel, kolom in identiteitskolommen(conn):
        schema_, naam = tabel.split(".")
        hoogste = conn.execute(sql.SQL("SELECT max({}) FROM {}").format(
            sql.Identifier(kolom), sql.Identifier(schema_, naam))).fetchone()[0]
        if hoogste is None:
            continue
        reeks = conn.execute("SELECT pg_get_serial_sequence(%s, %s)", (tabel, kolom)
                             ).fetchone()[0]
        laatste, geroepen = conn.execute(
            sql.SQL("SELECT last_value, is_called FROM {}").format(
                sql.Identifier(*reeks.split(".")))).fetchone()
        if (laatste + 1 if geroepen else laatste) <= hoogste:
            fouten.append(f"{tabel}.{kolom}: volgende waarde niet boven max ({hoogste})")
    if not conn.execute("SELECT 1 FROM core.schema_migrations WHERE version = '200_basis'"
                        ).fetchone():
        fouten.append("core.schema_migrations mist 200_basis")
    if not conn.execute("SELECT 1 FROM encode.schema_versie WHERE versie = 100").fetchone():
        fouten.append("encode.schema_versie mist 100")
    if fouten:
        raise OmzetFout("verificatie van de omzetting mislukt: " + "; ".join(fouten[:10]))


# -- het geheel -------------------------------------------------------------------------------
class _BeginOpnieuw(Exception):
    """De werkkopie wijkt af van een al afgeronde, onvoltooide omzetting."""


def omzetten(config: Path, werk: Path, encoder_migraties: Path, cluster,  # type: ignore[no-untyped-def]
             *, vrij: Callable[[Path], int] | None = None,
             log: Callable[[str], None] = print) -> str:
    """Zet om (of hervat) en legt het token vast. Geeft het ``database_id`` terug.
    Wijkt de (opnieuw gemaakte) werkkopie af van een al afgeronde maar onvoltooide omzetting,
    dan gaat dat half cluster weg (klaar = false: het diende nooit als waarheid, N2) en begint
    de omzetting één keer opnieuw, nu helemaal uit deze werkkopie."""
    try:
        return _omzetten(config, werk, encoder_migraties, cluster, vrij=vrij, log=log)
    except _BeginOpnieuw:
        pass
    with status.verbind(cluster) as conn, conn.transaction():
        if (m := status.lees_meta(conn)) is not None and m["klaar"]:
            raise OmzetFout("pg_meta werd onverwacht klaar; niets opgeruimd")
        conn.execute("DROP SCHEMA IF EXISTS core CASCADE")
        conn.execute("DROP SCHEMA IF EXISTS encode CASCADE")
    log("de werkkopie wijkt af van de half afgeronde omzetting: die is opgeruimd; opnieuw")
    try:
        return _omzetten(config, werk, encoder_migraties, cluster, vrij=vrij, log=log)
    except _BeginOpnieuw as exc:  # pragma: no cover - na het opruimen is er niets afgerond
        raise OmzetFout("de werkkopie wijkt opnieuw af; niets gewist van de bron") from exc


def _omzetten(config: Path, werk: Path, encoder_migraties: Path, cluster,  # type: ignore[no-untyped-def]
              *, vrij: Callable[[Path], int] | None, log: Callable[[str], None]) -> str:
    ident = status.sqlite_identiteit(config)
    k = kaart()
    with status.verbind(cluster) as conn:
        meta = status.lees_meta(conn)
        if meta is not None and meta["klaar"]:
            raise OmzetFout("de database is al omgezet (pg_meta.klaar); niets gedaan")
        stand = {r[0]: (r[1], r[2], r[3]) for r in conn.execute(
            "SELECT tabel, status, bron_hash, bron_identiteit FROM core.pg_omzetting")} \
            if meta is not None else {}
        if any(not status.sqlite_identiteit_gelijk(v[2], ident) for v in stand.values()):
            raise OmzetFout("de half omgezette database hoort bij een andere bron; de bewaker "
                            "ruimt haar eerst op")
        ruimtecontrole(config, werk, vrij=vrij,
                       bronset_nodig=bestaande_bronset(config, ident) is None)
        log(f"bronset: {bronset(config, werk, ident)}")
        paden = werkkopie(config, werk, encoder_migraties, ident)
        log("werkkopie klaar")
        if meta is None:
            cluster.ensure_roles()  # ook na het opruimen van een half cluster (stap B)
            doelschema(conn, status.nieuw_database_id())
            log("doelschema aangemaakt")
        doel = doeltabellen(conn)
        bronnen = {"core": sqlite3.connect(paden["core"]),
                   "encode": sqlite3.connect(paden["encode"])}
        try:
            for schema_, db in bronnen.items():
                tabellen = {r[0] for r in db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' "
                    "AND name NOT LIKE 'sqlite_%'")}
                verwacht = {t.split(".", 1)[1] for t in doel if t.startswith(schema_ + ".")}
                if tabellen != verwacht:
                    raise OmzetFout(f"schema {schema_}: tabellen wijken af van het doelschema "
                                    f"(alleen in SQLite: {sorted(tabellen - verwacht)}, alleen in "
                                    f"PostgreSQL: {sorted(verwacht - tabellen)})")
            klaar_afgerond = stand.get(AFRONDEN, (None,))[0] == "klaar"
            for tabel in sorted(doel):
                bron = bronnen[tabel.split(".", 1)[0]]
                kols = kolommen(tabel, doel[tabel], bron, k)
                vorig = stand.get(tabel)
                if vorig and vorig[0] == "klaar" and vorig[1] == bronhash(bron, tabel, kols)[1]:
                    continue
                if klaar_afgerond:
                    raise _BeginOpnieuw
                try:
                    rijen, _ = kopieer(conn, bron, tabel, kols, ident)
                except Exception:
                    markeer_mislukt(conn, tabel, ident)
                    raise
                log(f"{tabel}: {rijen} rijen")
                na_tabel(tabel)
            if not klaar_afgerond:
                afronden(conn, paden, k)
            verifieer(conn, sorted(doel))
        finally:
            for db in bronnen.values():
                db.close()
        if status.sqlite_identiteit(config) != ident:
            raise OmzetFout("de SQLite-bron is tijdens de omzetting gewijzigd; geen token")
        # stap 9: database → kopie → hoofdbestand
        status.schrijf_meta(conn, klaar=True, omgezet_op=status.nu(), sqlite=ident, export=None)
        status.na_stap("pg_meta")
        meta = status.lees_meta(conn)
    assert meta is not None
    status.schrijf_bestanden_uit_meta(config, meta)
    shutil.rmtree(werk / WERKMAP, ignore_errors=True)
    return meta["database_id"]


def main(argv: list[str] | None = None) -> int:
    from mediaguard.maintenance.preupdate import encoder_migrations
    from mediaguard.pg.cluster import Cluster

    parser = argparse.ArgumentParser(prog="python -m mediaguard.pg.omzetting")
    parser.add_argument("--config", default=os.environ.get("MG_AIO_CONFIG", "/config"))
    parser.add_argument("--work", default=os.environ.get("MG_AIO_WORK", "/work"))
    parser.add_argument("--encoder-migrations", default=None)
    args = parser.parse_args(argv)
    env = {**os.environ, "MG_AIO_CONFIG": args.config}
    try:
        database_id = omzetten(Path(args.config), Path(args.work),
                               Path(args.encoder_migrations or encoder_migrations(env)),
                               Cluster.from_env(env),
                               log=lambda m: print(f"omzetting: {m}", flush=True))
    except (OmzetFout, sqlite3.Error, OSError) as exc:
        print(f"omzetting gestopt: {exc}", file=sys.stderr, flush=True)
        return EXIT_PROBLEEM
    except Exception as exc:  # noqa: BLE001 - psycopg en de rest: nette stop met reden
        print(f"omzetting gestopt: {type(exc).__name__}: {str(exc)[:500]}", file=sys.stderr,
              flush=True)
        return EXIT_PROBLEEM
    print(f"omzetting voltooid (database {database_id})", flush=True)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

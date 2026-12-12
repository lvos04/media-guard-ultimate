"""Export PostgreSQL → SQLite in het 1.3.8-schema: de terugweg naar 1.3.x (ontwerp MG-140 §4.3).

Draait als subproces van de bewaker (``python -m mediaguard.pg.export``, ``mg_admin``) nadat alle
diensten behalve PostgreSQL gestopt zijn, of in herstelmodus via de CLI. Stappen:

1. weigeren zolang er sessies van ``mg_core``/``mg_encode``/``mg_hookguard`` zijn, of als de
   SQLite niet meer de stand van het token heeft (dan is er eerst een conflict op te lossen);
2. een lege SQLite met het 1.3.8-schema via :mod:`legacy_sqlite` (de bestaande migraties), plus
   een tweede, verse database als referentie;
3. alle triggers droppen (SQLite kan ze niet uitschakelen), de startgegevens van de migraties
   wissen, per tabel vullen uit één ``REPEATABLE READ``-transactie (rowid als rowid, typen
   volgens de kolomtypekaart), ``sqlite_sequence`` volgens de PostgreSQL-reeksen, en de
   triggers terugzetten met de exacte ``sql`` van de verse database;
4. controleren: ``sqlite_master`` en ``user_version`` gelijk aan de verse database, per tabel
   telling en hash (:mod:`vergelijk`, met de typecontrole van de omzetting) en
   ``integrity_check``; daarna de token-rij ``system_state.pg_export`` (§3.5);
5. omwisselen: de live SQLite-bestanden naar ``backups/voor-terugzetten/<tijd>/`` (nooit weg),
   de export op hun plaats (rename binnen dezelfde dataset);
6. token: ``pg_meta`` (export, ``sqlite``) → kopie → hoofdbestand.

Een journaal (``core/postgres/export-bezig.json``) staat er vanaf vlak vóór het omwisselen tot
het einde. Ligt het er nog (kill of fout), dan maakt :func:`ruim_op` de export ongedaan: vóór
``pg_meta`` wordt het omwisselen teruggedraaid (rename behoudt inode en mtime, dus de
SQLite-identiteit klopt weer met het token), daarna wordt de export ingetrokken. Het token blijft
zo ``export: null`` en de kern bruikbaar op PostgreSQL.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path

from mediaguard.pg import legacy_sqlite, omzetting, status, vergelijk

EXPORT_MAP = ("core", "postgres", "export")  # werkmap: dezelfde dataset als de live SQLite
JOURNAAL = ("core", "postgres", "export-bezig.json")
VERZOEK = ("core", "pg-export-verzoek.json")
UITKOMST = ("core", "pg-export-uitkomst.json")
DIENSTROLLEN = ("mg_core", "mg_encode", "mg_hookguard")
BESTANDEN = {"core": ("core", "mediaguard.db"), "encode": ("encode", "app.db")}
# PostgreSQL-eigen boekhouding die 1.3.8 niet kent (een onbekende versie maakt 1.3.8
# alleen-lezen). Een latere 1.4.x-migratie levert hier haar terugvertaling (§4.2).
PG_EIGEN: dict[str, tuple[str, set[object]]] = {
    # 201: de enige terugvertaling is het weglaten van core.interleave_checks (EXTRA_TABELLEN);
    # 202: tabellen staan al in het legacy-schema (158 t/m 160), alleen de versie valt weg
    "core.schema_migrations": ("version", {"200_basis", "201_interleave_hercontrole",
                                           "202_hub_pool_en_job_revisie"}),
    "encode.schema_versie": ("versie", {100, 101})}
# PG-versie die in 1.3.8 meerdere migraties is: die rijen komen uit het verse 1.3.8-schema
TERUGVERTALING = {"core.schema_migrations": {"202_hub_pool_en_job_revisie": (
    "158_hub_poolbron", "159_hub_poolrevisie", "160_encoding_job_revision")},
    "encode.schema_versie": {101: (28, 29)}}
EXIT_PROBLEEM = 3


class ExportFout(RuntimeError):
    """Nette stop: het token blijft ``export: null``, de live SQLite is onaangeroerd."""


def _ident(naam: str) -> str:
    return '"' + naam.replace('"', '""') + '"'


# -- verzoek en uitkomst (UI → bewaker) ----------------------------------------------------------
def schrijf_verzoek(core: Path, door: str) -> None:
    status._atomisch(core / VERZOEK[1], json.dumps({"op": status.nu(), "door": door}).encode())


def schrijf_uitkomst(config: Path, toestand: str, melding: str) -> None:
    status._atomisch(config.joinpath(*UITKOMST), json.dumps(
        {"status": toestand, "melding": melding, "op": status.nu()}, ensure_ascii=False).encode())


def lees_uitkomst(core: Path) -> dict | None:
    with contextlib.suppress(OSError, ValueError):
        value = json.loads((core / UITKOMST[1]).read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    return None


# -- stap 2: leeg 1.3.8-schema --------------------------------------------------------------------
def pg_volledig(cluster) -> dict[str, bool]:  # type: ignore[no-untyped-def]
    """Per schema: heeft PostgreSQL de vervolgbestanden (201_, 101_) al? Dan hoort de lege
    SQLite op het volle schema (158 t/m 160, 028/029), anders op dat van het basisschema."""
    import psycopg

    from mediaguard.pg.cluster import ADMIN, DATABASE

    with psycopg.connect(cluster.dsn(ADMIN, DATABASE, connect_timeout=5)) as pg:
        core = {r[0] for r in pg.execute("SELECT version FROM core.schema_migrations")}
        enc = {int(r[0]) for r in pg.execute("SELECT versie FROM encode.schema_versie")}
    return {"core": any(v > "200_basis" for v in core), "encode": any(v > 100 for v in enc)}


def leeg_schema(doel: Path, config: Path, encoder_migraties: Path,
                volledig: dict[str, bool] | None = None) -> dict[str, Path]:
    volledig = volledig or {}
    paden = {schema_: doel / map_ / naam for schema_, (map_, naam) in BESTANDEN.items()}
    for schema_, pad in paden.items():
        pad.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        basis = not volledig.get(schema_, False)
        with contextlib.closing(sqlite3.connect(pad)) as conn:
            if schema_ == "core":
                legacy_sqlite.migreer_kern(conn, config / "core", basis_only=basis)
            else:
                legacy_sqlite.migreer_encoder(conn, encoder_migraties, basis_only=basis)
    return paden


def master(conn: sqlite3.Connection) -> list[tuple]:
    return conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master "
                        "ORDER BY type, name").fetchall()


# -- stap 3 en 4 --------------------------------------------------------------------------------
def _reeks(pg, tabel: str, kolom: str) -> int:  # type: ignore[no-untyped-def]
    """De hoogste uitgegeven waarde van de identity-reeks (0: nog niets uitgegeven)."""
    from psycopg import sql

    reeks = pg.execute("SELECT pg_get_serial_sequence(%s, %s)", (tabel, kolom)).fetchone()[0]
    laatste, geroepen = pg.execute(sql.SQL("SELECT last_value, is_called FROM {}").format(
        sql.Identifier(*reeks.split(".")))).fetchone()
    return int(laatste if geroepen else laatste - 1)


def vul(pg, db: sqlite3.Connection, schema_: str, doel: dict, k: dict) -> dict[str, tuple]:  # type: ignore[no-untyped-def]
    """Vult de SQLite van één schema; geeft per tabel (rijen, hash) van wat uit PG gelezen is."""
    from psycopg import sql

    db.isolation_level = None
    triggers = db.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger' "
                          "ORDER BY name").fetchall()
    db.execute("BEGIN")
    for naam, _sql in triggers:
        db.execute(f"DROP TRIGGER {_ident(naam)}")
    for (naam,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
        db.execute(f"DELETE FROM {_ident(naam)}")  # startgegevens van de migraties (ook seq)
    gelezen: dict[str, tuple] = {}
    for tabel in sorted(t for t in doel if t.startswith(schema_ + ".")):
        kols = omzetting.kolommen(tabel, doel[tabel], db, k)
        namen = [c.naam for c in kols]
        weg_kolom, weg = PG_EIGEN.get(tabel, (None, set()))
        overslaan = namen.index(weg_kolom) if weg_kolom else None
        insert = (f"INSERT INTO {_ident(tabel.split('.', 1)[1])} "  # noqa: S608 - eigen namen
                  f"({', '.join(c.bron for c in kols)}) VALUES ({', '.join('?' * len(kols))})")
        teller = vergelijk.Teller()
        with pg.cursor(name="export") as cur:
            cur.itersize = 2000
            cur.execute(sql.SQL("SELECT {} FROM {}").format(
                sql.SQL(", ").join(map(sql.Identifier, namen)),
                sql.Identifier(*tabel.split("."))))
            while rijen := cur.fetchmany(2000):
                rijen = [[vergelijk._norm(w) for w in r] for r in rijen
                         if overslaan is None or r[overslaan] not in weg]
                for rij in rijen:
                    teller.voeg_toe(rij)
                db.executemany(insert, rijen)
        gelezen[tabel] = (teller.rijen, teller.hash)
    for tabel, kolom in omzetting.identiteitskolommen(pg):
        if not tabel.startswith(schema_ + ".") or \
                f"{tabel}.{kolom}" not in k["autoincrement"]["kolommen"]:
            continue
        naam = tabel.split(".", 1)[1]
        hoogste = db.execute(f"SELECT max(rowid) FROM {_ident(naam)}").fetchone()[0] or 0
        seq = max(_reeks(pg, tabel, kolom), hoogste)
        db.execute("DELETE FROM sqlite_sequence WHERE name = ?", (naam,))
        if seq >= 1:
            db.execute("INSERT INTO sqlite_sequence(name, seq) VALUES (?, ?)", (naam, seq))
    for _naam, sql_ in triggers:
        db.execute(sql_)  # exact de sql van de verse 1.3.8-database
    db.execute("COMMIT")
    return gelezen


def vertaal_versies(pg, db: sqlite3.Connection, vers: sqlite3.Connection,  # type: ignore[no-untyped-def]
                    schema_: str) -> None:
    for tabel, map_ in TERUGVERTALING.items():
        if not tabel.startswith(schema_ + "."):
            continue
        naam, kolom = _ident(tabel.split(".", 1)[1]), PG_EIGEN[tabel][0]
        for pg_versie, oud in map_.items():
            if not pg.execute(f"SELECT 1 FROM {tabel} WHERE {kolom} = %s",  # noqa: S608
                              (pg_versie,)).fetchone():
                continue
            for rij in vers.execute(f"SELECT * FROM {naam} WHERE {kolom} IN "  # noqa: S608
                                    f"({', '.join('?' * len(oud))})", oud).fetchall():
                db.execute(f"INSERT OR IGNORE INTO {naam} "  # noqa: S608
                           f"VALUES ({', '.join('?' * len(rij))})", rij)


def controleer(db: sqlite3.Connection, vers: sqlite3.Connection, schema_: str, doel: dict,
               k: dict, gelezen: dict[str, tuple]) -> None:
    fouten = []
    in_138 = {r[0] for r in vers.execute("SELECT name FROM sqlite_master WHERE type = 'table' "
                                        "AND name NOT LIKE 'sqlite_%'")}
    in_pg = {t.split(".", 1)[1] for t in doel if t.startswith(schema_ + ".")}
    if in_138 != in_pg:  # geen 1.3.8-tabel stil leeg exporteren
        fouten.append(f"{schema_}: tabellen wijken af (alleen in 1.3.8: "
                      f"{sorted(in_138 - in_pg)}, alleen in PostgreSQL: "
                      f"{sorted(in_pg - in_138)})")
    if master(db) != master(vers):
        fouten.append(f"{schema_}: sqlite_master wijkt af van een verse 1.3.8-database")
    if db.execute("PRAGMA user_version").fetchone() != vers.execute(
            "PRAGMA user_version").fetchone():
        fouten.append(f"{schema_}: user_version wijkt af")
    for tabel, verwacht in gelezen.items():
        try:
            gevonden = omzetting.bronhash(db, tabel, omzetting.kolommen(tabel, doel[tabel], db, k))
        except omzetting.OmzetFout as exc:
            fouten.append(str(exc))
            continue
        if gevonden != verwacht:
            fouten.append(f"{tabel}: PostgreSQL {verwacht[0]} rijen, export {gevonden[0]} rijen"
                          f"{'' if gevonden[1] == verwacht[1] else ', hash anders'}")
    for tabel, (kolom, _weg) in PG_EIGEN.items():
        if tabel.startswith(schema_ + "."):
            in_export = {r[0] for r in db.execute(
                f"SELECT {kolom} FROM {_ident(tabel.split('.', 1)[1])}")}  # noqa: S608
            in_vers = {r[0] for r in vers.execute(
                f"SELECT {kolom} FROM {_ident(tabel.split('.', 1)[1])}")}  # noqa: S608
            vertaald = {v for oud in TERUGVERTALING.get(tabel, {}).values() for v in oud}
            if in_export != in_vers - vertaald:  # de teruggevertaalde rijen volgen na de controle
                fouten.append(f"{tabel}: versies zonder terugvertaling naar 1.3.8: "
                              f"{sorted(map(str, in_export ^ in_vers))[:5]}")
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        fouten.append(f"{schema_}: integrity_check mislukt")
    if fouten:
        raise ExportFout("controle van de export mislukt: " + "; ".join(fouten[:10]))


# -- journaal, omwisselen en ongedaan maken --------------------------------------------------------
def lees_journaal(config: Path) -> dict | None:
    path = config.joinpath(*JOURNAAL)
    if not os.path.lexists(path):
        return None
    return json.loads(path.read_text(encoding="utf-8"))  # onleesbaar: luid, niets raden


def _fsync_mappen(config: Path) -> None:
    for map_ in ("core", "encode"):
        if (config / map_).is_dir():
            status._fsync_map(config / map_)


def _vrij_label(config: Path) -> str:
    """Een tijdlabel zonder bestaande map in voor-terugzetten (geen vreemde back-up mengen)."""
    basis, label = config / "core" / "backups" / "voor-terugzetten", status.tijdlabel()
    kandidaat, n = label, 1
    while os.path.lexists(basis / kandidaat) or os.path.lexists(basis / f".{kandidaat}.tmp"):
        n += 1
        kandidaat = f"{label}-{n}"
    return kandidaat


def omwisselen(config: Path, paden: dict[str, Path], journaal: dict) -> None:
    status._atomisch(config.joinpath(*JOURNAAL), json.dumps(journaal).encode())
    status.na_stap("journaal")
    status.verplaats_sqlite(config, journaal["label"])
    status.na_stap("verplaatst")
    for schema_, (map_, naam) in BESTANDEN.items():
        (config / map_).mkdir(exist_ok=True, mode=0o700)
        os.rename(paden[schema_], config / map_ / naam)
    _fsync_mappen(config)
    status.na_stap("omgewisseld")


def _draai_terug(config: Path, journaal: dict) -> None:
    """Het omwisselen ongedaan maken (idempotent): de export terug naar de werkmap, de
    originele bestanden terug op hun plaats."""
    staging = Path(journaal["staging"])
    basis = config / "core" / "backups" / "voor-terugzetten"
    plekken = [basis / journaal["label"], basis / f".{journaal['label']}.tmp"]
    for schema_, (map_, naam) in BESTANDEN.items():
        live = config / map_ / naam
        with contextlib.suppress(FileNotFoundError):
            if os.lstat(live).st_ino == journaal["export_inode"][schema_]:
                (staging / map_).mkdir(parents=True, exist_ok=True)
                os.rename(live, staging / map_ / naam)
        for plek in plekken:
            for staart in ("", "-wal", "-shm", "-journal"):
                bron = plek / map_ / (naam + staart)
                if os.path.lexists(bron) and not os.path.lexists(config / map_ / bron.name):
                    os.rename(bron, config / map_ / bron.name)
    _fsync_mappen(config)
    for plek in plekken:
        for sub in (plek / "core", plek / "encode", plek):
            with contextlib.suppress(OSError):
                sub.rmdir()  # alleen als ze leeg zijn


def ruim_op(config: Path, cluster) -> list[str]:  # type: ignore[no-untyped-def]
    """Resten van een onderbroken of mislukte export (bij de start en na een fout, met de
    diensten gestopt): het token wordt ``export: null`` en de SQLite-identiteit gelijk aan
    ``pg_meta.sqlite``. Er wordt geen origineel bestand gewist."""
    log: list[str] = []
    journaal = lees_journaal(config)
    if journaal is not None:
        with status.verbind(cluster) as conn:
            meta = status.lees_meta(conn)
            if voltooid(config, journaal["export_id"]):
                # het hoofdbestand draagt de export: voltooid, §3.3 beslist (§4.3 punt 8)
                log.append("export was voltooid; alleen het journaal opgeruimd")
            elif meta and (meta.get("export") or {}).get("export_id") == journaal["export_id"]:
                status.trek_export_in(config, conn, meta)  # hoofdbestand → kopie → pg_meta
                log.append("onderbroken export ingetrokken (pg_meta was al bijgewerkt); de "
                           "geëxporteerde SQLite blijft staan, de originelen staan in "
                           f"backups/voor-terugzetten/{journaal['label']}")
            elif meta and meta.get("export") is None and \
                    status.sqlite_identiteit_gelijk(meta.get("sqlite"),
                                                    status.sqlite_identiteit(config)):
                # achterhaald journaal (al teruggedraaid of ingetrokken): alleen weghalen
                log.append("journaal van een onderbroken export opgeruimd; de SQLite-bestanden "
                           "hebben de stand van het token")
            else:
                _draai_terug(config, journaal)
                log.append("onderbroken export teruggedraaid: de originele SQLite-bestanden "
                           "staan weer op hun plaats; het token is ongewijzigd")
        status.verwijder_bestand(config.joinpath(*JOURNAAL))
    shutil.rmtree(config.joinpath(*EXPORT_MAP), ignore_errors=True)  # alleen eigen werkkopieën
    return log


def voltooid(config: Path, export_id: str | None = None) -> bool:
    """Draagt het hoofdbestand een export (met dit ``export_id``)? Dan mag 1.3.8 schrijven."""
    token = status.lees_bestand(status.bestanden(config)[0])
    uit = token.get("export") if isinstance(token, dict) else None
    return isinstance(uit, dict) and (export_id is None or uit.get("export_id") == export_id)


def bij_start(config: Path, cluster) -> list[str]:  # type: ignore[no-untyped-def]
    """Vóór de toestandsmachine (§3.3): resten opruimen en een uitkomst 'bezig' (de bewaker
    stopte midden in de export) als mislukt melden."""
    log = ruim_op(config, cluster)
    uitkomst = lees_uitkomst(config / "core")
    if uitkomst and uitkomst.get("status") == "bezig":
        schrijf_uitkomst(config, "mislukt", "de export is onderbroken (stop of herstart); er is "
                         "niets veranderd, de app draait verder op PostgreSQL")
    return log


# -- het geheel -------------------------------------------------------------------------------
def exporteer(config: Path, encoder_migraties: Path, cluster, *,  # type: ignore[no-untyped-def]
              log: Callable[[str], None] = print) -> dict:
    """Exporteert, wisselt om en legt het token vast. Geeft het export-veld terug."""
    import psycopg

    from mediaguard.pg.cluster import ADMIN, DATABASE

    for regel in ruim_op(config, cluster):
        log(regel)
    with status.verbind(cluster) as conn:
        sessies = conn.execute("SELECT usename, count(*) FROM pg_stat_activity WHERE usename "
                               "= ANY(%s) GROUP BY 1 ORDER BY 1", (list(DIENSTROLLEN),)).fetchall()
        if sessies:
            raise ExportFout("er zijn nog verbindingen van diensten ("
                             + ", ".join(f"{u}: {n}" for u, n in sessies) + "); stop eerst alle "
                             "diensten behalve PostgreSQL")
        meta = status.lees_meta(conn)
    if not meta or not meta["klaar"]:
        raise ExportFout("er is geen voltooide omzetting om te exporteren")
    if not status.sqlite_identiteit_gelijk(status.sqlite_identiteit(config), meta["sqlite"]):
        raise ExportFout("de SQLite-bestanden zijn gewijzigd sinds het token; los eerst het "
                         "conflict op (de bewaker toont het bij de start)")
    export = {"export_id": status.nieuw_database_id(), "geexporteerd_op": status.nu(),
              "door": status.OMGEZET_DOOR}
    staging = config.joinpath(*EXPORT_MAP, export["export_id"])
    try:
        volledig = pg_volledig(cluster)
        paden = leeg_schema(staging, config, encoder_migraties, volledig)
        vers = leeg_schema(staging / "vers", config, encoder_migraties, volledig)
        k = omzetting.kaart()
        with psycopg.connect(cluster.dsn(ADMIN, DATABASE, connect_timeout=5)) as pg:
            pg.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            pg.read_only = True
            pg.execute("SET idle_in_transaction_session_timeout = 0")
            doel = omzetting.doeltabellen(pg)
            for schema_, pad in paden.items():
                with contextlib.closing(sqlite3.connect(pad)) as db, \
                        contextlib.closing(sqlite3.connect(vers[schema_])) as ref:
                    gelezen = vul(pg, db, schema_, doel, k)
                    controleer(db, ref, schema_, doel, k, gelezen)
                    vertaal_versies(pg, db, ref, schema_)
                    if schema_ == "core":  # token-rij (§3.5), pas na de controle
                        db.execute("INSERT OR REPLACE INTO system_state(key, value_json, "
                                   "updated_at) VALUES ('pg_export', ?, ?)", (json.dumps(
                                       {"formaat": status.FORMAAT,
                                        "database_id": meta["database_id"],
                                        "export_id": export["export_id"],
                                        "geexporteerd_op": export["geexporteerd_op"]}),
                                       export["geexporteerd_op"]))
                    db.execute("PRAGMA journal_mode=DELETE")
                log(f"{schema_}: {sum(n for n, _h in gelezen.values())} rijen geëxporteerd en "
                    "gecontroleerd")
            pg.rollback()
        for schema_, pad in paden.items():
            map_, naam = BESTANDEN[schema_]
            with contextlib.suppress(FileNotFoundError):
                os.chmod(pad, os.stat(config / map_ / naam).st_mode & 0o777)
            fd = os.open(pad, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        status.na_stap("geverifieerd")
        omwisselen(config, paden, {"export_id": export["export_id"], "label": _vrij_label(config),
                                   "staging": str(staging),
                                   "export_inode": {s: os.lstat(p).st_ino
                                                    for s, p in paden.items()}})
        nieuw = {**meta, "sqlite": status.sqlite_identiteit(config), "export": export}
        with status.verbind(cluster) as conn:  # database → kopie → hoofdbestand
            status.schrijf_meta(conn, sqlite=nieuw["sqlite"], export=export)
        status.na_stap("pg_meta")
        status.schrijf_bestanden_uit_meta(config, nieuw)
    except Exception:
        for regel in ruim_op(config, cluster):
            log(regel)
        raise
    status.verwijder_bestand(config.joinpath(*JOURNAAL))
    shutil.rmtree(config.joinpath(*EXPORT_MAP), ignore_errors=True)
    return export


def main(argv: list[str] | None = None) -> int:
    from mediaguard.maintenance.preupdate import encoder_migrations
    from mediaguard.pg.cluster import Cluster

    parser = argparse.ArgumentParser(prog="python -m mediaguard.pg.export")
    parser.add_argument("--config", default=os.environ.get("MG_AIO_CONFIG", "/config"))
    parser.add_argument("--encoder-migrations", default=None)
    args = parser.parse_args(argv)
    env = {**os.environ, "MG_AIO_CONFIG": args.config}
    try:
        export = exporteer(Path(args.config),
                           Path(args.encoder_migrations or encoder_migrations(env)),
                           Cluster.from_env(env), log=lambda m: print(f"export: {m}", flush=True))
    except Exception as exc:  # noqa: BLE001 - nette stop met reden; token ongewijzigd
        print(f"export gestopt: {type(exc).__name__}: {str(exc)[:500]}", file=sys.stderr,
              flush=True)
        return EXIT_PROBLEEM
    print(f"export voltooid ({export['export_id']}); zet de image-tag op 1.3.8", flush=True)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

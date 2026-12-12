"""Toestandsmachine en tokencontract van de omzetting (ontwerp MG-140 §3.3, §3.5).

Het token ligt op drie plekken: ``core.pg_meta`` (de waarheid voor 1.4.0), de kopie
``/config/core/postgres/pg-status.json`` en het hoofdbestand ``/config/core/pg-status.json``.
Schrijfrechten geven (voor 1.3.8) gaat database → kopie → hoofdbestand; intrekken gaat
hoofdbestand → kopie → database. Elke tussentoestand na een harde stop is zo voor 1.3.8
alleen-lezen.

:func:`beslis` draait in de bewaker vóór de diensten, als de app-gebruiker, met PostgreSQL
gestart. Grondregel (N2): een cluster met ``klaar = true`` wordt nooit automatisch vervangen of
gewist; de live SQLite wordt alleen ge-``stat`` (behalve bij een export, waar de exportrij uit
een kopie wordt gelezen).

CLI (bijvoorbeeld via ``docker exec``)::

    /opt/venv/bin/python -m mediaguard.pg.status toon
    /opt/venv/bin/python -m mediaguard.pg.status kies \
        pg|sqlite|tokenbestanden-herstellen|cluster-weggooien --bevestig

Dezelfde keuze kan ook op de probleempagina van MediaGuard (``aio._ProblemServer``), met een
beheerder-aanmelding of een eenmalige herstelcode uit het containerlog.

``kies`` legt alleen de keuze vast (``/config/core/pg-keuze.json``), en alleen als de bewaker op
dit moment een conflict of probleem met die keuze toont (``/config/core/pg-wacht.json``). De keuze
draagt het ``database_id`` en de SQLite-identiteit van dat moment en geldt alleen zolang die gelijk
zijn; elk besluit zonder conflict of probleem wist haar. Zo wordt een conflict nooit beslist met
een keuze van vóór dat conflict (§3.3). De bewaker voert haar uit bij de volgende controle
(hooguit 30 s, via de webpagina direct), met de diensten gestopt.

ZFS geeft een dataset na elke herstart of stroomstoring een nieuw ``st_dev``; daarom vergelijkt
:func:`sqlite_identiteit_gelijk` alleen inode, grootte en mtime_ns, en werkt :func:`beslis` een
alleen in ``st_dev`` afwijkend token zelf bij.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import sqlite3
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from mediaguard import schema

FORMAAT = 1
OMGEZET_DOOR = "1.4.0"
KEUZE_BESTAND = "pg-keuze.json"
WACHT_BESTAND = "pg-wacht.json"  # de getoonde toestand waarop een keuze mag
KEUZES = ("pg", "sqlite", "tokenbestanden-herstellen", "cluster-weggooien")
TOKENVELDEN = ("formaat", "database_id", "omgezet_op", "omgezet_door", "sqlite", "export")
CLI = "/opt/venv/bin/python -m mediaguard.pg.status"
SQLITE_BESTANDEN = {"core": ("core", "mediaguard.db"), "core_wal": ("core", "mediaguard.db-wal"),
                    "encode": ("encode", "app.db"), "encode_wal": ("encode", "app.db-wal")}

# Testhaak: wordt na elke schrijfstap van het tokencontract aangeroepen (kill-tests, §3.5).
na_stap: Callable[[str], None] = lambda _stap: None  # noqa: E731


class Onleesbaar(RuntimeError):
    """Het cluster of ``pg_meta`` is niet te lezen (start niet, disk-full, PANIC)."""


@dataclass
class Besluit:
    soort: str  # pg | omzetten | probleem | conflict
    reden: str = ""
    log: list[str] = field(default_factory=list)
    cluster_onleesbaar: bool = False
    keuzes: tuple[str, ...] = ()  # wat de gebruiker hier mag kiezen
    database_id: str | None = None


# -- bestanden -----------------------------------------------------------------------------------
def sqlite_identiteit(config: Path) -> dict[str, list[int] | None]:
    """dev/inode/grootte/mtime_ns per bestand; alleen ``lstat``, nooit openen."""
    uit: dict[str, list[int] | None] = {}
    for sleutel, (map_, naam) in SQLITE_BESTANDEN.items():
        try:
            info = os.lstat(config / map_ / naam)
        except FileNotFoundError:
            uit[sleutel] = None
        else:
            uit[sleutel] = [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]
    return uit


def sqlite_identiteit_gelijk(a: object, b: object) -> bool:
    """Zelfde bestanden, ongeacht ``st_dev`` (dat wisselt op ZFS na elke herstart).
    Per bestand ``[dev, ino, size, mtime_ns]`` of ``[ino, size, mtime_ns]``, of ``None``
    (bestand ontbreekt); alleen ``(ino, size, mtime_ns)`` telt."""
    if not isinstance(a, dict) or not isinstance(b, dict) \
            or set(a) != set(SQLITE_BESTANDEN) or set(b) != set(SQLITE_BESTANDEN):
        return False
    for sleutel in SQLITE_BESTANDEN:
        x, y = a[sleutel], b[sleutel]
        if x is None or y is None:
            if x is not y:
                return False
            continue
        if not isinstance(x, list | tuple) or not isinstance(y, list | tuple) \
                or len(x) not in (3, 4) or len(y) not in (3, 4) \
                or list(x[-3:]) != list(y[-3:]):
            return False
    return True


def sqlite_zonder_dev(ident: object) -> object:
    """De identiteit zoals :func:`sqlite_identiteit_gelijk` haar vergelijkt (zonder ``st_dev``)."""
    if not isinstance(ident, dict):
        return ident
    return {k: list(v[-3:]) if isinstance(v, list | tuple) else v for k, v in ident.items()}


def wacht_sleutel(wacht: dict) -> str:
    """Wat één getoond conflict of probleem bepaalt: soort, keuzes, ``database_id`` en de
    SQLite-identiteit zonder ``st_dev``; niet het tijdstip of de (wisselende) reden."""
    return json.dumps([wacht.get("soort"), list(wacht.get("keuzes") or ()),
                       wacht.get("database_id"), sqlite_zonder_dev(wacht.get("sqlite"))],
                      sort_keys=True, default=str)


def keuze_hint(keuzes: tuple[str, ...] | list[str]) -> str:
    """Waar en hoe de gebruiker kiest: webpagina of het exacte commando in de container.
    Bij 'cluster-weggooien' alleen is de database onleesbaar: dan alleen de herstelcode."""
    commandos = " of ".join(f"{CLI} kies {k} --bevestig" for k in keuzes)
    aanmelden = ("herstelcode uit het containerlog" if tuple(keuzes) == ("cluster-weggooien",)
                 else "beheerder-aanmelding of herstelcode uit het containerlog")
    return f"Kies op de MediaGuard-webpagina ({aanmelden}) of via de container-shell: {commandos}"


def bestanden(config: Path) -> tuple[Path, Path]:
    """(hoofdbestand, kopie)."""
    return schema.pg_status_files(config / "core")


def lees_bestand(path: Path) -> dict | str:
    """De tokeninhoud, of ``"ontbreekt"`` / ``"onleesbaar"``."""
    if not os.path.lexists(path):
        return "ontbreekt"
    try:
        value = json.loads(schema._read_token(path))
    except (OSError, ValueError):
        return "onleesbaar"
    if (not isinstance(value, dict) or type(value.get("formaat")) is not int
            or not isinstance(value.get("database_id"), str) or not value["database_id"]):
        return "onleesbaar"
    return value


def token_tekst(token: dict) -> bytes:
    return (json.dumps({k: token.get(k) for k in TOKENVELDEN}, indent=2, ensure_ascii=False)
            + "\n").encode()


def _fsync_map(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def schrijf_bestand(path: Path, token: dict) -> None:
    """Atomisch: tmp in dezelfde map, fsync, rename, fsync map; mode 0600."""
    _atomisch(path, token_tekst(token))


def _atomisch(path: Path, inhoud: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, inhoud)
        os.fchmod(fd, 0o600)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    _fsync_map(path.parent)


def verwijder_bestand(path: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
        _fsync_map(path.parent)


def _gelijk(a: dict, b: dict) -> bool:
    return all(a.get(k) == b.get(k) for k in TOKENVELDEN)


# -- database ------------------------------------------------------------------------------------
def verbind(cluster, dbname: str | None = None):  # type: ignore[no-untyped-def]
    import psycopg

    from mediaguard.pg.cluster import ADMIN, DATABASE

    return psycopg.connect(cluster.dsn(ADMIN, dbname or DATABASE, connect_timeout=5),
                           autocommit=True)


def lees_meta(conn) -> dict | None:  # type: ignore[no-untyped-def]
    """``None``: geen ``core.pg_meta`` (nog geen omzetting begonnen)."""
    if conn.execute("SELECT to_regclass('core.pg_meta')").fetchone()[0] is None:
        return None
    row = conn.execute("SELECT formaat, database_id::text, klaar, omgezet_op, omgezet_door, "
                       "sqlite, export FROM core.pg_meta").fetchone()
    if row is None:
        return None
    return dict(zip(("formaat", "database_id", "klaar", "omgezet_op", "omgezet_door", "sqlite",
                     "export"), row, strict=True))


def bron_identiteiten(conn) -> list:  # type: ignore[no-untyped-def]
    if conn.execute("SELECT to_regclass('core.pg_omzetting')").fetchone()[0] is None:
        return []
    return [r[0] for r in conn.execute(
        "SELECT DISTINCT bron_identiteit FROM core.pg_omzetting")]


def schrijf_meta(conn, *, sqlite: object = None, export: object = ...,  # type: ignore[no-untyped-def]
                 klaar: bool | None = None, omgezet_op: str | None = None) -> None:
    from psycopg.types.json import Jsonb

    sets, args = [], []
    if klaar is not None:
        sets.append("klaar = %s")
        args.append(klaar)
    if omgezet_op is not None:
        sets += ["omgezet_op = %s", "omgezet_door = %s"]
        args += [omgezet_op, OMGEZET_DOOR]
    if sqlite is not None:
        sets.append("sqlite = %s")
        args.append(Jsonb(sqlite))
    if export is not ...:
        sets.append("export = %s")
        args.append(None if export is None else Jsonb(export))
    conn.execute(f"UPDATE core.pg_meta SET {', '.join(sets)}", args)  # noqa: S608 - vaste delen


def schrijf_bestanden_uit_meta(config: Path, meta: dict, *, intrekken: bool = False) -> None:
    """Geven (standaard): kopie → hoofdbestand. Intrekken: hoofdbestand → kopie."""
    hoofd, kopie = bestanden(config)
    for naam, path in (("hoofdbestand", hoofd), ("kopie", kopie)) if intrekken else \
            (("kopie", kopie), ("hoofdbestand", hoofd)):
        schrijf_bestand(path, meta)
        na_stap(naam)


def nu() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def tijdlabel(t: float | None = None) -> str:
    return time.strftime("%Y%m%d-%H%M%S", time.gmtime(t))


def db_label() -> str:
    """Tijdlabel met microseconden voor databasenamen (``mediaguard_voor_…``, ``…_herstel_…``):
    een herhaalpoging binnen dezelfde seconde na een harde stop botst niet meer
    (DuplicateDatabase, MG-140 S7d). Sorteert oplopend, ook naast oude namen zonder toevoeging;
    herkennen gaat op het voorvoegsel."""
    t = time.time()
    return f"{tijdlabel(t)}_{int(t % 1 * 1_000_000):06d}".replace("-", "_")


# -- export (S6 maakt haar; hier alleen herkennen en intrekken) -----------------------------------
def export_rij(config: Path) -> object:
    """``system_state.pg_export`` uit een kopie van de live SQLite (nooit op de bron)."""
    from mediaguard.maintenance.sqlite_recovery import checked_database, database_files

    core_db = config / "core" / "mediaguard.db"
    if not core_db.exists():
        return None
    werk = config / "core" / "postgres" / "export-controle"
    werk.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        with checked_database(werk, database_files(core_db)) as (conn, _):
            row = conn.execute("SELECT value_json FROM system_state WHERE key='pg_export'"
                               ).fetchone()
            return row[0] if row else None
    except sqlite3.Error:
        return None
    finally:
        shutil.rmtree(werk, ignore_errors=True)


def trek_export_in(config: Path, conn, meta: dict) -> None:  # type: ignore[no-untyped-def]
    """Hoofdbestand → kopie → ``pg_meta`` (§3.5)."""
    nieuw = {**meta, "export": None}
    schrijf_bestanden_uit_meta(config, nieuw, intrekken=True)
    schrijf_meta(conn, sqlite=nieuw["sqlite"], export=None)  # sqlite: na een st_dev-bijwerking
    na_stap("pg_meta")


# -- hernoemen (conflictkeuze 2, export met een overzet) -------------------------------------------
def hernoem_database(cluster, config: Path) -> str:  # type: ignore[no-untyped-def]
    """PG-database → ``mediaguard_voor_<tijd>`` (bewaard), daarna de tokenbestanden weg
    (hoofdbestand → kopie). Een kill daartussen herkent :func:`beslis` aan de bewaarde database
    met hetzelfde ``database_id``."""
    from psycopg import sql

    from mediaguard.pg.cluster import DATABASE

    naam = f"{DATABASE}_voor_{db_label()}"
    with verbind(cluster, "postgres") as conn:
        conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                     "WHERE datname = %s AND pid <> pg_backend_pid()", (DATABASE,))
        conn.execute(sql.SQL("ALTER DATABASE {} RENAME TO {}").format(
            sql.Identifier(DATABASE), sql.Identifier(naam)))
    na_stap("hernoemd")
    hoofd, kopie = bestanden(config)
    verwijder_bestand(hoofd)
    na_stap("hoofdbestand")
    verwijder_bestand(kopie)
    na_stap("kopie")
    return naam


def _bewaarde_met_id(cluster, database_id: str) -> str | None:  # type: ignore[no-untyped-def]
    from mediaguard.pg.cluster import DATABASE

    with verbind(cluster, "postgres") as conn:
        namen = [r[0] for r in conn.execute(
            "SELECT datname FROM pg_database WHERE datname LIKE %s ORDER BY datname DESC",
            (f"{DATABASE}_voor_%",))]
    for naam in namen:
        with contextlib.suppress(Exception), verbind(cluster, naam) as conn:
            meta = lees_meta(conn)
            if meta and meta.get("database_id") == database_id:
                return naam
    return None


def verplaats_sqlite(config: Path, label: str | None = None) -> Path:
    """Conflictkeuze 1 en de export (§4.3): de SQLite-bestanden naar
    ``backups/voor-terugzetten/<label of tijd>/``."""
    doel = config / "core" / "backups" / "voor-terugzetten" / (label or tijdlabel())
    if os.path.lexists(doel):
        raise FileExistsError(doel)
    # eerst in een verborgen tijdelijke map, dan één rename: nooit een halve back-upmap zichtbaar
    tmp = doel.with_name(f".{doel.name}.tmp")
    tmp.mkdir(parents=True, exist_ok=False, mode=0o700)
    for map_, naam in (("core", "mediaguard.db"), ("encode", "app.db")):
        for staart in ("", "-wal", "-shm", "-journal"):
            bron = config / map_ / (naam + staart)
            if os.path.lexists(bron):
                os.makedirs(tmp / map_, mode=0o700, exist_ok=True)
                os.rename(bron, tmp / map_ / bron.name)
    for sub in tmp.iterdir():
        _fsync_map(sub)
        _fsync_map(config / sub.name)
    os.rename(tmp, doel)
    _fsync_map(doel.parent)
    return doel


# -- keuze ----------------------------------------------------------------------------------------
def lees_keuze(config: Path) -> dict | None:
    """De vastgelegde keuze (met ``database_id`` en ``sqlite`` van het moment van kiezen)."""
    path = config / "core" / KEUZE_BESTAND
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict) or value.get("keuze") not in KEUZES \
            or value.get("bevestigd") is not True:
        return None
    return value


def keuze_naam(keuze: object, database_id: str | None, ident: dict) -> str | None:
    """De keuze, alleen als de toestand nog gelijk is aan die waarvoor ze gemaakt is."""
    if isinstance(keuze, dict) and keuze.get("database_id") == database_id \
            and sqlite_identiteit_gelijk(keuze.get("sqlite"), ident):
        return str(keuze["keuze"])
    return None


def wis_keuze(config: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        (config / "core" / KEUZE_BESTAND).unlink()


def lees_wacht(config: Path) -> dict | None:
    try:
        value = json.loads((config / "core" / WACHT_BESTAND).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def schrijf_wacht(config: Path, besluit: Besluit, ident: dict) -> None:
    """De getoonde toestand (conflict of probleem); de CLI accepteert alleen keuzes hiervoor.
    Zolang het hetzelfde conflict is (:func:`wacht_sleutel`) blijft ``op`` staan, en een
    ongewijzigde toestand wordt niet herschreven (de bewaker controleert elke 30 s)."""
    nieuw = {"soort": besluit.soort, "reden": besluit.reden, "keuzes": list(besluit.keuzes),
             "database_id": besluit.database_id, "sqlite": ident, "op": nu()}
    bestaande = lees_wacht(config)
    if bestaande is not None and wacht_sleutel(bestaande) == wacht_sleutel(nieuw):
        nieuw["op"] = bestaande.get("op", nieuw["op"])
        if bestaande == nieuw:
            return
    _atomisch(config / "core" / WACHT_BESTAND, json.dumps(nieuw, ensure_ascii=False).encode())


def wis_wacht(config: Path) -> None:
    verwijder_bestand(config / "core" / WACHT_BESTAND)


# -- de toestandsmachine ---------------------------------------------------------------------------
def beslis(config: Path, cluster, keuze: dict | None = None) -> Besluit:  # type: ignore[no-untyped-def]
    """Stap A en stap B van §3.3. Voert de veilige herstelstappen zelf uit (ontbrekend
    tokenbestand uit ``pg_meta``, export intrekken, half cluster weg, hernoemen bij een
    overzet) en een vastgelegde keuze die bij de huidige toestand hoort; geeft het besluit terug.
    Conflict of probleem: de toestand gaat naar ``pg-wacht.json`` (daarop mag gekozen worden).
    Elk ander besluit wist de keuze en die toestand."""
    from mediaguard.pg import export

    vooraf = export.bij_start(config, cluster)  # een onderbroken export eerst ongedaan maken
    ident = sqlite_identiteit(config)
    besluit = _beslis(config, cluster, keuze, ident)
    besluit.log[:0] = vooraf
    if besluit.keuzes:
        besluit.reden = f"{besluit.reden} {keuze_hint(besluit.keuzes)}"
    if besluit.soort in ("conflict", "probleem"):
        schrijf_wacht(config, besluit, ident)
    elif besluit.soort != "weggooien":  # die keuze voert de bewaker nog uit, met PG gestopt
        wis_keuze(config)
        wis_wacht(config)
    return besluit


def _beslis(config: Path, cluster, keuze: dict | None, ident: dict) -> Besluit:  # type: ignore[no-untyped-def]
    hoofd_p, kopie_p = bestanden(config)
    hoofd, kopie = lees_bestand(hoofd_p), lees_bestand(kopie_p)
    geen_bestanden = hoofd == "ontbreekt" and kopie == "ontbreekt"
    try:
        with verbind(cluster) as conn:
            meta = lees_meta(conn)
            identiteiten = bron_identiteiten(conn) if not (meta and meta["klaar"]) else []
    except Exception as exc:  # noqa: BLE001 - elke leesfout: niets wissen
        if geen_bestanden:
            if keuze_naam(keuze, None, ident) == "cluster-weggooien":
                return Besluit("weggooien", log=["keuze 'cluster-weggooien': het cluster wordt "
                                                 "bewaard onder een andere naam"])
            # Zonder tokenbestanden kan het cluster toch al omgezet zijn (N2: beide bestanden
            # kwijt): niet beweren dat er niets is omgezet.
            return Besluit("probleem", "de PostgreSQL-database is onleesbaar en er liggen geen "
                           f"omzettingstokenbestanden ({type(exc).__name__}: {str(exc)[:200]}). "
                           "Er is niets gewist; de SQLite-bron is onaangeroerd en 1.3.8 blijft "
                           "bruikbaar. Is de schijf vol? Maak ruimte vrij; MediaGuard probeert "
                           "het elke 30 s opnieuw. Alleen als u zeker weet dat er nog geen "
                           "omzetting voltooid was (of de SQLite de stand is die u wilt houden): "
                           "kies 'cluster-weggooien'. Het cluster wordt dan bewaard onder een "
                           "andere naam en de SQLite opnieuw omgezet; wat alleen in PostgreSQL "
                           "stond, staat dan niet in de nieuwe database.",
                           cluster_onleesbaar=True, keuzes=("cluster-weggooien",))
        return Besluit("probleem", "de PostgreSQL-database is onleesbaar terwijl de gegevens al "
                       f"zijn omgezet ({type(exc).__name__}: {str(exc)[:200]}). Er is niets "
                       "gewist en de diensten starten niet. Is de schijf vol? Maak ruimte vrij; "
                       "MediaGuard probeert het elke 30 s opnieuw.")
    klaar = bool(meta and meta["klaar"])
    log: list[str] = []
    naam = keuze_naam(keuze, meta["database_id"] if meta else None, ident)

    # -- stap A ---------------------------------------------------------------------------------
    if not klaar and not geen_bestanden:
        geldige = [t for t in (hoofd, kopie) if isinstance(t, dict)]
        if geldige:
            bewaard = _bewaarde_met_id(cluster, geldige[0]["database_id"])
            if bewaard is not None and all(t["database_id"] == geldige[0]["database_id"]
                                           for t in geldige):
                # kill tussen hernoemen en bestanden weghalen: het hernoemen afmaken
                verwijder_bestand(hoofd_p)
                verwijder_bestand(kopie_p)
                log.append(f"tokenbestanden van de bewaarde database {bewaard} opgeruimd")
                return _stap_b_zonder_token(config, cluster, None, identiteiten, ident, log)
        return Besluit("probleem", "er liggen omzettingstokenbestanden, maar de PostgreSQL-"
                       "database heeft geen voltooide omzetting (ander of ontbrekend "
                       "database_id). Er is niets gewist en de diensten starten niet. Zet het "
                       "cluster of de back-up terug, of vraag om hulp met de supportbundel.")
    if klaar:
        assert meta is not None
        besluit = _stap_a(config, cluster, meta, hoofd, kopie, ident, naam, log)
        if besluit is not None:
            return besluit
        return _stap_b_token(config, cluster, meta, ident, naam, log)
    return _stap_b_zonder_token(config, cluster, meta, identiteiten, ident, log)


def _stap_a(config: Path, cluster, meta: dict, hoofd, kopie, ident, keuze,  # type: ignore[no-untyped-def]
            log: list[str]) -> Besluit | None:
    def zelfde_db(t: object) -> bool:
        return isinstance(t, dict) and t.get("formaat") == meta["formaat"] and \
            t.get("database_id") == meta["database_id"]

    beide = (hoofd, kopie)
    if all(isinstance(t, dict) and _gelijk(t, meta) for t in beide):
        return None
    herstellen = keuze == "tokenbestanden-herstellen"
    vreemd = any(isinstance(t, dict) and not zelfde_db(t) for t in beide)
    if vreemd and not herstellen:
        return Besluit("probleem", "een omzettingstokenbestand hoort bij een andere database "
                       "(ander database_id of formaat). Er is niets gewist en de diensten starten "
                       "niet. Kies 'tokenbestanden-herstellen' om ze uit de database te "
                       "herschrijven (alleen als de SQLite-bestanden ongewijzigd zijn).",
                       keuzes=("tokenbestanden-herstellen",), database_id=meta["database_id"])
    if not vreemd and any(zelfde_db(t) for t in beide):
        # een bestand ontbreekt/is kapot, of een onderbroken export/intrekking: volgens pg_meta
        schrijf_bestanden_uit_meta(config, meta, intrekken=meta.get("export") is None)
        log.append("tokenbestanden hersteld uit de database")
        return None
    beide_weg = hoofd == "ontbreekt" and kopie == "ontbreekt"
    if beide_weg or herstellen:  # ook na de keuze bij een vreemd bestand (review S5 r2)
        if sqlite_identiteit_gelijk(ident, meta["sqlite"]):
            _werk_st_dev_bij(cluster, meta, ident, log)  # bestanden volgen hieronder
            schrijf_bestanden_uit_meta(config, meta)
            log.append("tokenbestanden hersteld uit de database (SQLite ongewijzigd)")
            return None
        return _conflict(config, cluster, meta, ident, keuze, log,
                         "de tokenbestanden zijn weg en de SQLite-bestanden zijn gewijzigd na "
                         "de omzetting")
    return Besluit("probleem", "beide omzettingstokenbestanden zijn onleesbaar. Er is niets "
                   "gewist en de diensten starten niet. Kies 'tokenbestanden-herstellen': ze "
                   "worden dan uit de database herschreven als de SQLite-bestanden ongewijzigd "
                   "zijn.", keuzes=("tokenbestanden-herstellen",), database_id=meta["database_id"])


def _stap_b_token(config: Path, cluster, meta: dict, ident, keuze,  # type: ignore[no-untyped-def]
                  log: list[str]) -> Besluit:
    gelijk = sqlite_identiteit_gelijk(ident, meta["sqlite"])
    if meta.get("export") is None:
        if gelijk:
            if _werk_st_dev_bij(cluster, meta, ident, log):
                schrijf_bestanden_uit_meta(config, meta, intrekken=True)
            return Besluit("pg", log=log)
        return _conflict(config, cluster, meta, ident, keuze, log,
                         "de SQLite-bestanden zijn gewijzigd na de omzetting (een oudere versie "
                         "heeft geschreven of een bestand is teruggezet)")
    if gelijk:
        if ident != meta["sqlite"]:  # alleen st_dev anders: intrekken met de nieuwe identiteit
            log.append(ST_DEV_MELDING)
        with verbind(cluster) as conn:
            trek_export_in(config, conn, {**meta, "sqlite": ident})
        log.append("export ingetrokken: na de export is er niets op SQLite gebeurd")
        return Besluit("pg", log=log)
    rij = export_rij(config)
    verwacht = (meta["database_id"], meta["export"].get("export_id"))
    if schema.pg_token_matches(rij if isinstance(rij, str) else None, verwacht):
        naam = hernoem_database(cluster, config)
        log.append(f"1.3.8 heeft op de export gewerkt: de PostgreSQL-database is bewaard als "
                   f"{naam}; de SQLite wordt opnieuw omgezet")
        return Besluit("omzetten", log=log)
    return _conflict(config, cluster, meta, ident, keuze, log,
                     "de SQLite-bestanden zijn gewijzigd na de export en dragen niet het "
                     "exporttoken van deze database")


ST_DEV_MELDING = "SQLite-apparaatnummer (st_dev) bijgewerkt na herstart; bestanden ongewijzigd"


def _werk_st_dev_bij(cluster, meta: dict, ident: dict, log: list[str]) -> bool:  # type: ignore[no-untyped-def]
    """Alleen ``st_dev`` wijkt af (ZFS na een herstart): ``pg_meta`` en ``meta`` bijwerken;
    de aanroeper schrijft daarna de tokenbestanden. Een kill daartussen herstelt stap A uit
    ``pg_meta``. ``False``: niets te doen."""
    if ident == meta["sqlite"]:
        return False
    with verbind(cluster) as conn:
        schrijf_meta(conn, sqlite=ident)
    na_stap("pg_meta")
    meta["sqlite"] = ident
    log.append(ST_DEV_MELDING)
    return True


def _conflict(config: Path, cluster, meta: dict, ident, keuze,  # type: ignore[no-untyped-def]
              log: list[str], reden: str) -> Besluit:
    if keuze == "pg":
        doel = verplaats_sqlite(config)
        nieuw = {**meta, "sqlite": sqlite_identiteit(config), "export": None}
        # beperkt 1.3.8 alleen verder: intrekvolgorde hoofdbestand → kopie → database
        schrijf_bestanden_uit_meta(config, nieuw, intrekken=True)
        with verbind(cluster) as conn:
            schrijf_meta(conn, sqlite=nieuw["sqlite"], export=None)
        na_stap("pg_meta")
        log.append(f"keuze PostgreSQL: de SQLite-bestanden staan nu in {doel}")
        return Besluit("pg", log=log)
    if keuze == "sqlite":
        naam = hernoem_database(cluster, config)
        log.append(f"keuze SQLite: de PostgreSQL-database is bewaard als {naam}; de SQLite "
                   "wordt opnieuw omgezet")
        return Besluit("omzetten", log=log)
    del ident
    return Besluit("conflict", f"{reden}. MediaGuard kiest niet zelf; PostgreSQL blijft "
                   "onaangeroerd en de diensten starten niet. Kies (1) 'pg': PostgreSQL "
                   "behouden, de SQLite-bestanden gaan naar backups/voor-terugzetten/; of (2) "
                   "'sqlite': SQLite overnemen, PostgreSQL wordt bewaard onder een andere naam en "
                   "opnieuw omgezet. Beide kopieën blijven bewaard.", log=log,
                   keuzes=("pg", "sqlite"), database_id=meta["database_id"])


def _stap_b_zonder_token(config: Path, cluster, meta: dict | None, identiteiten: list,  # type: ignore[no-untyped-def]
                         ident, log: list[str]) -> Besluit:
    if meta is None and not identiteiten:
        return Besluit("omzetten", log=log)
    if identiteiten and any(not sqlite_identiteit_gelijk(i, ident) for i in identiteiten):
        # half cluster van een andere bron: diende nooit als waarheid (klaar = false)
        with verbind(cluster) as conn, conn.transaction():
            if (m := lees_meta(conn)) is not None and m["klaar"]:
                raise RuntimeError("pg_meta werd onverwacht klaar")
            conn.execute("DROP SCHEMA IF EXISTS core CASCADE")
            conn.execute("DROP SCHEMA IF EXISTS encode CASCADE")
        log.append("half omgezette database van een gewijzigde bron opgeruimd; opnieuw omzetten")
    return Besluit("omzetten", log=log)


def nieuw_database_id() -> str:
    return str(uuid.uuid4())


# -- CLI ---------------------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m mediaguard.pg.status")
    parser.add_argument("--config", default=os.environ.get("MG_AIO_CONFIG", "/config"))
    sub = parser.add_subparsers(dest="actie", required=True)
    sub.add_parser("toon")
    kies = sub.add_parser("kies")
    kies.add_argument("keuze", choices=KEUZES)
    kies.add_argument("--bevestig", action="store_true")
    args = parser.parse_args(argv)
    config = Path(args.config)
    if args.actie == "toon":
        hoofd_p, kopie_p = bestanden(config)
        print(json.dumps({"hoofdbestand": lees_bestand(hoofd_p), "kopie": lees_bestand(kopie_p),
                          "sqlite": sqlite_identiteit(config),
                          "keuze": lees_keuze(config), "wacht": lees_wacht(config)},
                         indent=2, ensure_ascii=False))
        return 0
    if not args.bevestig:
        print("Voeg --bevestig toe: deze keuze is bewust en wordt door de bewaker uitgevoerd.",
              file=sys.stderr)
        return 2
    return _kies(config, args.keuze)


def _eigenaar(config: Path) -> tuple[int, int]:
    """Wie de bewaker is: PUID/PGID (zoals de container ze krijgt), anders de eigenaar van
    ``/config/core``."""
    puid, pgid = os.environ.get("PUID"), os.environ.get("PGID")
    if puid and pgid:
        return int(puid), int(pgid)
    st = os.stat(config / "core")
    return st.st_uid, st.st_gid


def _kies(config: Path, keuze: str) -> int:
    wacht = lees_wacht(config)
    if wacht is None or keuze not in (wacht.get("keuzes") or []):
        print(f"Geweigerd: de bewaker toont nu geen conflict of probleem waarbij '{keuze}' gekozen "
              "kan worden. Zie de statuspagina of 'toon'.", file=sys.stderr)
        return 2
    ident = sqlite_identiteit(config)
    if not sqlite_identiteit_gelijk(wacht.get("sqlite"), ident):
        print("Geweigerd: de SQLite-bestanden zijn veranderd sinds de bewaker dit toonde; wacht "
              "tot de statuspagina de nieuwe toestand toont en kies dan opnieuw.", file=sys.stderr)
        return 2
    uid, gid = _eigenaar(config)  # vóór het schrijven: een ongeldige PUID legt niets vast
    path = config / "core" / KEUZE_BESTAND
    _atomisch(path, json.dumps({"keuze": keuze, "bevestigd": True, "op": nu(),
                                "database_id": wacht.get("database_id"), "sqlite": ident}).encode())
    if os.geteuid() == 0:  # docker exec als root: de bewaker moet het kunnen lezen
        os.chown(path, uid, gid)
    if os.stat(path).st_uid != uid:
        verwijder_bestand(path)
        print(f"Fout: {path} is niet van de bewaker (uid {uid}) en dus voor haar onleesbaar; de "
              "keuze is niet vastgelegd. Voer dit uit als root of als die gebruiker.",
              file=sys.stderr)
        return 1
    print(f"keuze '{keuze}' vastgelegd; de bewaker voert haar binnen 30 s uit")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

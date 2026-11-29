#!/usr/bin/env python3
"""Upgradebewijs — HARDE EIS van de gebruiker (contract 1.3 §2.3 regel 7b en §12, C1.3-MGU-03).

Kijkgeschiedenis en MediaGuard-voortgang blijven altijd beschikbaar. Elke MediaGuard-release (ook de
eerste uit de nieuwe publieke repo) bewijst daarom een upgrade op een **gevulde database van de
vorige versie** zonder gegevensverlies (``docs/platform-v2/B03_DELTAVERZOEKEN.md`` §1). Zonder groen
bewijs geen release (``release.yml``: ``publish`` hangt af van de job ``upgradebewijs``) en geen
update op de NAS.

Opdrachten (alleen de standaardbibliotheek; draait ook in het image zelf, Python 3.12–3.14):

``vul --db <pad> --profiel <core|encode>``
    Vult elke tabel van een database met herkenbare, inerte rijen (``fixture-<tabel>-<kolom>-<n>``):
    afgeronde taken, gearchiveerde instanties, uitgeschakelde kanalen. Zo heeft elk domein van de
    voortgang inhoud en kan elk verlies gezien worden. ``scripts/make-aio-fixture.py`` gebruikt dit
    voor de core-fixture; de poort vult er de AV1-database mee (die maakt de vorige release zelf).
``meet --map <config> --uit <json>``
    Meet alle live SQLite-databases onder de map (geen back-ups): per tabel kolommen, sleutel,
    aantal rijen, inhoudshash en de rijen zelf.
``vergelijk --voor <json> --na <json> [--uitzonderingen <json>] [--rapport <md>]``
    Elk verschil in de kolommen van vóór is een fout (rij weg, waarde anders, tabel/kolom/database
    weg), tenzij het in het uitzonderingenbestand staat met een reden; het rapport toont die.
    Nieuwe rijen, kolommen en tabellen mogen.
``poort --vorige <image@digest> --nieuw <image> --versie <x.y.z>``
    De hele poort met Docker: de vorige release starten op de gevulde fixture (+ AV1-database vullen
    en opnieuw starten), meten, de nieuwe release starten op dezelfde mappen (health, versie,
    inloggen met de oude beheerder, readback via de API), meten en vergelijken, en terugzetten
    bewijzen: de vorige image op de snapshot van vóór de upgrade start en geeft alles terug.
    Beide secties tonen de vergelijking per tabel. Open werk (een overdracht naar de mediaserver
    die nog loopt) telt de poort apart: de fixture noemt het aantal (``open_overdrachten``); het
    moet er vóór de upgrade zijn en na de upgrade en na het terugzetten nog open staan.
    Alleen ``docker``; geen root op de host nodig (bestanden van 568 regelt een hulpcontainer).

Uitgang 0 = bewijs groen, 1 = verlies of fout, 2 = verkeerd gebruik.
"""

from __future__ import annotations

import argparse
import contextlib
import fnmatch
import hashlib
import ipaddress
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "aio"
UITZONDERINGEN = FIXTURES / "upgradebewijs-uitzonderingen.json"
APP_UID = 568
NU = "2026-11-08T12:00:00+00:00"  # vaste tijd in de fixture (geen echte tijd: reproduceerbaar)
#: wachttijd van de afspeeltest bij open werk in de fixture: nooit bereikt, zodat geen proef (ook
#: de contracttest met een echte Emby niet) die test uitvoert of iets bij de mediaserver opvraagt
TOEKOMST = "2099-01-01T00:00:00+00:00"

# ------------------------------------------------------------------------------------- vullen
#: tabellen die nooit gevuld worden: geheimen (versleuteld met een sleutel buiten de fixture),
#: sessies en aanmeldcodes (tokens), vergrendelingen (runtime) en de schemaboekhouding zelf
OVERSLAAN = {
    "core": {"schema_migrations", "sessions", "login_challenges", "locks", "secrets",
             "settings_values"},
    "encode": {"schema_versie", "geheim", "instelling", "noodstop", "afstelling"},
}
#: vaste waarden per (profiel, tabel, kolom): afgeronde/inerte toestanden zodat de diensten na de
#: start niets met de fixture gaan doen (geen netwerk, geen encodes, geen zoekopdrachten)
VAST: dict[tuple[str, str], dict[str, Any]] = {
    ("core", "jobs"): {"status": ["succeeded", "cancelled"], "attempts": 1},
    ("core", "instances"): {"archived": 1, "suspended": 1, "status": "offline",
                            "url": "http://fixture.invalid", "public_url": None,
                            "webhook_notification_id": None},
    ("core", "wanted_items"): {"status": ["resolved", "ignored"], "next_search_at": None,
                               "keep_monitoring": 0},
    ("core", "encoding_jobs"): {"status": ["succeeded", "failed"], "encoder_status": "klaar",
                                "progress": 100.0},
    ("core", "optimization_plans"): {"status": ["completed", "cancelled"]},
    ("core", "quarantine_items"): {"status": ["restored", "discarded"], "pinned": 1},
    ("core", "replacement_transactions"): {"state": "committed"},
    # afgerond én open werk (HARDE EIS: ook een overdracht die nog loopt blijft bewaard): de open
    # overdracht is al ververst en wacht op de afspeeltest (TOEKOMST: blijft inert)
    ("core", "mediaserver_pending"): {"result": ["ok", None], "done_at": [NU, None],
                                      "test_after": [None, TOEKOMST]},
    ("core", "notify_channels"): {"enabled": 0, "config_json": "{}"},
    ("core", "notify_outbox"): {"status": ["sent", "dropped"], "next_attempt_at": NU},
    ("core", "notify_digests"): {"kind": ["daily", "weekly"]},
    ("core", "delivery_items"): {"state": ["delivered", "not_found"], "next_action_at": None},
    ("core", "backfill_runs"): {"status": "succeeded", "finished_at": NU},
    ("core", "backfill_attempts"): {"status": ["grabbed", "no_candidate"]},
    ("core", "provisioning_runs"): {"status": ["succeeded", "partial"]},
    ("core", "migration_runs"): {"status": ["completed", "cancelled"]},
    ("core", "migration_steps"): {"status": ["succeeded", "skipped"]},
    ("core", "migration_cutovers"): {"status": ["completed", "rolled_back"]},
    ("core", "source_instances"): {"archived": 1, "url": "http://fixture.invalid"},
    ("core", "outbox_events"): {"delivered": 1},
    ("core", "anime_routing_actions"): {"status": ["reverted", "dismissed"]},
    ("core", "download_janitor_trash"): {"restored_at": NU},
    ("core", "seerr_requests"): {"next_sync_at": None},
    ("core", "users"): {"role": ["viewer", "operator"], "password_hash": "fixture-geen-wachtwoord"},
    ("core", "api_keys"): {"revoked_at": NU},
    ("core", "ai_proposals"): {"status": "afgewezen"},
    ("encode", "job"): {"status": ["klaar", "gecommit"], "automatische_retry_pogingen": 1},
    ("encode", "job_poging"): {"status": "klaar"},
    ("encode", "library"): {"actief": 0,
                            "pad": ["/data/fixture-library-1", "/data/fixture-library-2"]},
    ("encode", "bestand"): {"aanwezig": 0},
    ("encode", "scan_run"): {"status": "klaar"},
    ("encode", "trial_run"): {"status": ["klaar", "mislukt"]},
    ("encode", "besluit"): {"status": "afgehandeld"},
    ("encode", "vervang_transactie"): {"status": "vervangen"},
    ("encode", "ai_analyse"): {"modus": "schaduw", "uitgevoerd": 1},
    ("encode", "worker_config"): {"baan": ["cpu", "gpu"]},
}
#: verwijzingen zonder FOREIGN KEY in het schema, die de code wel volgt: (profiel, tabel) ->
#: {kolom: (oudertabel, ouderkolom)}. Zonder deze lijst krijgt zo'n kolom een losse tekst en
#: verwijst een voltooide overstap naar een bron die niet bestaat (S-P2-610: de nazorg faalde
#: daarop met ``assert row is not None``); in een echte database kan dat niet.
VERWIJST: dict[tuple[str, str], dict[str, tuple[str, str]]] = {
    ("core", "migration_cutovers"): {"source_id": ("source_instances", "id"),
                                     "target_instance_id": ("instances", "id")},
}
#: kolommen zonder "json" in de naam die de code wel als JSON leest
JSON_NAMEN = {"payload", "result", "old_value", "new_value", "details", "data", "context",
              "evidence", "metrics", "params", "args", "changes", "before", "after", "meta",
              "metadata", "response", "request"}
_CHECK_IN = re.compile(r"\b(\w+)\s+IN\s*\(([^()]*)\)", re.I)
_CHECK = re.compile(r"CHECK\s*\(", re.I)


def _checks(sql: str) -> dict[str, list[Any]]:
    """``kolom IN (...)``-lijsten uit de CHECK-beperkingen van een CREATE TABLE."""
    uit: dict[str, list[Any]] = {}
    for m in _CHECK.finditer(sql):
        diepte, j = 1, m.end()
        while diepte and j < len(sql):
            diepte += {"(": 1, ")": -1}.get(sql[j], 0)
            j += 1
        for kol, lijst in _CHECK_IN.findall(sql[m.end():j - 1]):
            waarden: list[Any] = []
            for deel in lijst.split(","):
                deel = deel.strip()
                waarden.append(deel[1:-1] if deel.startswith("'") else int(deel))
            uit[kol] = waarden
    return uit


def _tabellen(conn: sqlite3.Connection) -> list[str]:
    rijen = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE "
                         "'sqlite_%' ORDER BY name").fetchall()
    return [r[0] for r in rijen]


def _volgorde(conn: sqlite3.Connection, tabellen: list[str], profiel: str = "") -> list[str]:
    """Ouders vóór kinderen (vreemde sleutels en de verwijzingen uit ``VERWIJST``)."""
    ouders = {t: ({r[2] for r in conn.execute(f'PRAGMA foreign_key_list("{t}")')}
                  | {o for o, _k in VERWIJST.get((profiel, t), {}).values()}) - {t}
              for t in tabellen}
    uit: list[str] = []
    rest = list(tabellen)
    while rest:
        klaar = [t for t in rest if not (ouders[t] & set(rest))]
        if not klaar:  # kringverwijzing: in naamvolgorde
            klaar = rest[:1]
        for t in klaar:
            uit.append(t)
            rest.remove(t)
    return uit


def _waarde(profiel: str, tabel: str, kol: str, soort: str, i: int, standaard: str | None,
            checks: dict[str, list[Any]]) -> Any:
    vast = VAST.get((profiel, tabel), {})
    if kol in vast:
        v = vast[kol]
        return v[i % len(v)] if isinstance(v, list) else v
    if kol in checks:
        return checks[kol][i % len(checks[kol])]
    naam, t = kol.lower(), soort.upper()
    if "json" in naam or naam in JSON_NAMEN or (standaard or "").strip("'") in ("{}", "[]"):
        return "[]" if (standaard or "").strip("'") == "[]" else "{}"
    if naam.endswith(("_at", "_op", "_utc", "_tijd", "datum")) or naam in ("ts", "tijd", "mtime"):
        return f"2026-11-0{1 + i % 8}T12:00:00+00:00" if "INT" not in t and "REAL" not in t \
            else 1762603200 + i
    if "INT" in t:
        if naam.startswith(("is_", "has_", "heeft_")) or naam in (
                "enabled", "actief", "ingeschakeld", "aanwezig", "suspended", "archived"):
            return 0
        return 1 + i
    if any(x in t for x in ("REAL", "FLOA", "DOUB", "NUM")):
        return 1.5 + i
    if "BLOB" in t:
        return f"fixture-{i}".encode()
    if "pad" in naam or "path" in naam:
        return f"/data/media/fixture/{tabel}/{kol}-{i + 1}.mkv"
    return f"fixture-{tabel}-{kol}-{i + 1}"


def vul(db: Path, profiel: str, rijen: int = 2) -> dict[str, Any]:
    """Vult elke (niet uitgezonderde) tabel aan tot minstens ``rijen`` rijen. Geeft per tabel het
    aantal toegevoegde rijen en wat niet lukte (met reden; nooit stil)."""
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA foreign_keys=ON")
    toegevoegd: dict[str, int] = {}
    mislukt: dict[str, str] = {}
    try:
        for tabel in _volgorde(conn, _tabellen(conn), profiel):
            if tabel in OVERSLAAN.get(profiel, set()):
                continue
            al = conn.execute(f'SELECT COUNT(*) FROM "{tabel}"').fetchone()[0]
            if (profiel, tabel) == ("core", "outbox_retention"):
                # Deze tabel is gevuld door migratie 151 en heeft precies één stand.
                if al != 1:
                    mislukt[tabel] = "de door de migratie gevulde retentiestand ontbreekt"
                continue
            if (profiel, tabel) == ("core", "outbox_generation"):
                geldig = conn.execute(
                    "SELECT COUNT(*) FROM outbox_generation WHERE singleton=1 "
                    "AND typeof(generation)='blob' AND length(generation)=16"
                ).fetchone()[0]
                if al != 1 or geldig != 1:
                    mislukt[tabel] = "de door de migratie vastgelegde generatie ontbreekt of is ongeldig"
                continue
            if (profiel, tabel) == ("core", "offsite_target_generation"):
                geldig = conn.execute(
                    "SELECT COUNT(*) FROM offsite_target_generation WHERE id=1 "
                    "AND typeof(generation)='text' AND length(generation)=32"
                ).fetchone()[0]
                if al != 1 or geldig != 1:
                    mislukt[tabel] = "de door de migratie vastgelegde offsite-doelgeneratie is ongeldig"
                continue
            if (profiel, tabel) == ("core", "hub_pool_revision"):
                geldig = conn.execute(
                    "SELECT COUNT(*) FROM hub_pool_revision WHERE id=1 "
                    "AND typeof(revision)='text' AND length(revision)=32 "
                    "AND revision NOT GLOB '*[^0-9a-f]*'"
                ).fetchone()[0]
                if al != 1 or geldig != 1:
                    mislukt[tabel] = "de door de migratie vastgelegde pooladresrevisie is ongeldig"
                continue
            if (profiel, tabel) == ("core", "outbox_cursor_history"):
                geldig = conn.execute(
                    "SELECT COUNT(*) FROM outbox_cursor_history h JOIN outbox_retention r "
                    "ON h.revision=r.revision WHERE h.last_position IS NULL "
                    "AND typeof(h.witness)='blob' AND length(h.witness)=16"
                ).fetchone()[0]
                if geldig != 1:
                    mislukt[tabel] = "het kenmerk van de actuele retentierevisie ontbreekt"
                continue
            if (profiel, tabel) == ("core", "outbox_deletions"):
                # Laat de echte trigger de grens en bijbehorende revisie samen vastleggen.
                proef = conn.execute("INSERT INTO outbox_events(ts,topic,payload) VALUES (?,?,?)",
                                     (NU, "fixture.retentie", "{}"))
                conn.execute("DELETE FROM outbox_events WHERE id=?", (proef.lastrowid,))
                grens = conn.execute(
                    "SELECT event_id FROM outbox_deletions d JOIN outbox_retention r "
                    "ON r.revision=d.revision AND r.deleted_through=d.event_id WHERE r.singleton=1"
                ).fetchone()
                if not grens or grens[0] != proef.lastrowid:
                    mislukt[tabel] = "retentiegrens van de fixture komt niet overeen"
                conn.commit()
                continue
            if (profiel, tabel) == ("core", "outbox_source"):
                # De inserttrigger vult één herkomst per nieuwe fixture-gebeurtenis.
                geldig = conn.execute(
                    "SELECT COUNT(*) FROM outbox_source s JOIN outbox_events e ON e.id=s.event_id "
                    "WHERE typeof(s.birth)='blob' AND length(s.birth)=17"
                ).fetchone()[0]
                nieuwe = conn.execute(
                    "SELECT COUNT(*) FROM (SELECT id FROM outbox_events ORDER BY id DESC LIMIT ?)"
                    " AS e JOIN outbox_source s ON s.event_id=e.id", (rijen,),
                ).fetchone()[0]
                if geldig != al or nieuwe != rijen:
                    mislukt[tabel] = "nieuwe fixture-events missen een geldige bronidentiteit"
                continue
            sql = conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (tabel,)).fetchone()[0]
            checks = _checks(sql)
            info = conn.execute(f'PRAGMA table_info("{tabel}")').fetchall()
            fks = {r[3]: (r[2], r[4]) for r in conn.execute(f'PRAGMA foreign_key_list("{tabel}")')}
            fks.update(VERWIJST.get((profiel, tabel), {}))
            pk = [r[1] for r in info if r[5]]
            auto = len(pk) == 1 and next(r[2] for r in info if r[1] == pk[0]).upper() == "INTEGER"
            n = 0
            fout = ""
            for i in range(al, al + rijen):
                kolommen: list[str] = []
                waarden: list[Any] = []
                for _cid, kol, soort, _nn, standaard, _pk in info:
                    if auto and kol == pk[0]:
                        continue
                    if kol in fks:
                        ouder, ouderkol = fks[kol]
                        ouderkol = ouderkol or "rowid"
                        refs = [r[0] for r in conn.execute(
                            f'SELECT "{ouderkol}" FROM "{ouder}" ORDER BY rowid')]
                        if not refs:
                            continue  # ouder leeg (uitgezonderd): kolom leeg laten als dat mag
                        waarden.append(refs[i % len(refs)])
                    else:
                        waarden.append(_waarde(profiel, tabel, kol, soort or "", i, standaard,
                                               checks))
                    kolommen.append(kol)
                lijst = ", ".join(f'"{k}"' for k in kolommen)
                vraag = ", ".join("?" for _ in kolommen)
                try:
                    conn.execute(f'INSERT INTO "{tabel}" ({lijst}) VALUES ({vraag})', waarden)
                    n += 1
                except sqlite3.DatabaseError as exc:
                    fout = str(exc)
                    break
            conn.commit()
            if n:
                toegevoegd[tabel] = n
            if fout and not n:
                mislukt[tabel] = fout
    finally:
        conn.close()
    return {"profiel": profiel, "toegevoegd": toegevoegd, "niet_gevuld": mislukt}


# ------------------------------------------------------------------------------------- meten
def _waarde_json(v: Any) -> Any:
    if isinstance(v, bytes):
        return {"blob_sha256": hashlib.sha256(v).hexdigest()}
    if isinstance(v, float) and v != v:  # NaN
        return "NaN"
    return v


def meet_db(pad: Path, *, intern: bool = False) -> dict[str, Any]:
    """Meting van één database (op een kopie, zodat meten nooit iets verandert)."""
    with tempfile.TemporaryDirectory(prefix="mg-meet-") as tmp:
        kopie = Path(tmp) / "db"
        shutil.copy2(pad, kopie)
        for staart in ("-wal", "-shm"):
            if Path(f"{pad}{staart}").exists():
                shutil.copy2(f"{pad}{staart}", f"{kopie}{staart}")
        conn = sqlite3.connect(kopie)
        try:
            integriteit = conn.execute("PRAGMA integrity_check").fetchone()[0]
            tabellen: dict[str, Any] = {}
            namen = _tabellen(conn)
            if intern:
                namen += [r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'sqlite_*'"
                )]
            for tabel in namen:
                info = conn.execute(f'PRAGMA table_info("{tabel}")').fetchall()
                kolommen = [r[1] for r in info]
                sleutel = [r[1] for r in sorted((r for r in info if r[5]), key=lambda r: r[5])]
                lijst = ", ".join(f'"{k}"' for k in kolommen)
                rijen: dict[str, list[Any]] = {}
                zonder: list[list[Any]] = []
                for rij in conn.execute(f'SELECT {lijst} FROM "{tabel}"'):
                    waarden = [_waarde_json(v) for v in rij]
                    if sleutel:
                        k = json.dumps([waarden[kolommen.index(s)] for s in sleutel],
                                       ensure_ascii=False)
                        rijen[k] = waarden
                    else:
                        zonder.append(waarden)
                inhoud = json.dumps([sorted(rijen.items()), sorted(map(json.dumps, zonder))],
                                    ensure_ascii=False, sort_keys=True)
                tabellen[tabel] = {
                    "kolommen": kolommen, "sleutel": sleutel,
                    "rijen": len(rijen) + len(zonder),
                    "inhoud_sha256": hashlib.sha256(inhoud.encode()).hexdigest(),
                    "per_sleutel": rijen, "zonder_sleutel": zonder,
                }
        finally:
            conn.close()
    return {"integriteit": integriteit, "tabellen": tabellen}


def live_databases(map_: Path) -> list[Path]:
    """Alle SQLite-databases onder de map, behalve back-ups (die zijn kopieën)."""
    uit = []
    for p in sorted(map_.rglob("*.db")):
        rel = p.relative_to(map_).as_posix()
        if "/backups/" in f"/{rel}" or "voor-update" in rel:
            continue
        uit.append(p)
    return uit


def meet(map_: Path, *, intern: bool = False) -> dict[str, Any]:
    return {"databases": {
        p.relative_to(map_).as_posix(): meet_db(p, intern=intern) for p in live_databases(map_)
    }}


def mapboom(roots: dict[str, Path]) -> dict[str, list[Any]]:
    """Meet de paden, rechten en bytes op de wegwerpkopie."""
    entries: dict[str, list[Any]] = {}
    for name, root in roots.items():
        for path in [root, *root.rglob("*")]:
            info = path.lstat()
            key = f"{name}/{path.relative_to(root).as_posix()}"
            data = [info.st_mode, info.st_uid, info.st_gid]
            if stat.S_ISREG(info.st_mode):
                with path.open("rb") as handle:
                    data += [info.st_size, hashlib.file_digest(handle, "sha256").hexdigest()]
            elif stat.S_ISLNK(info.st_mode):
                data.append(os.readlink(path))
            entries[key] = data
    return entries


def boomverschillen(voor: dict[str, Any], na: dict[str, Any],
                    databases: set[str]) -> tuple[list[str], list[str]]:
    sidecars = {f"config/{db}{tail}" for db in databases
                if db == "core/mediaguard.db" or db.startswith("encode/")
                for tail in ("-wal", "-shm")}
    changed = {path for path in voor.keys() | na.keys() if voor.get(path) != na.get(path)}
    allowed = {path for path in changed & sidecars
               if all(stat.S_ISREG(tree[path][0]) for tree in (voor, na) if path in tree)}
    return sorted(changed - allowed), sorted(allowed)


def gewijzigde_tabellen(voor: dict[str, Any], na: dict[str, Any]) -> list[str]:
    """Alle wijzigingen in tabelinhoud, inclusief nieuwe en verdwenen tabellen."""
    uit = []
    vb, nb = voor["databases"], na["databases"]
    for db in sorted(vb.keys() | nb.keys()):
        vt = vb.get(db, {}).get("tabellen", {})
        nt = nb.get(db, {}).get("tabellen", {})
        for tabel in sorted(vt.keys() | nt.keys()):
            if vt.get(tabel) != nt.get(tabel):
                uit.append(f"{db} / {tabel}")
    return uit


#: databases die de poort vóór de upgrade altijd moet meten (core: de fixture; encode: de vorige
#: release maakt hem zelf en de poort vult hem)
VERPLICHT_VOOR = ("core/mediaguard.db", "encode/app.db")
#: core-tabellen die scripts/make-aio-fixture.py na het tellen leegmaakt (aanmeldtokens) of die
#: alleen runtime zijn: hun aantal in ``rows_per_table`` zegt niets over de dump
RUNTIME_CORE = frozenset({"sessions", "login_challenges", "locks"})


def encoder_dekking(meting: dict[str, Any], *, kandidaat: bool) -> list[str]:
    """Bewijs met fysieke bibliotheekrijen en de migraties uit de gebouwde bronboom."""
    tables = meting.get("databases", {}).get("encode/app.db", {}).get("tabellen", {})
    library = tables.get("library", {})
    columns = library.get("kolommen", [])
    if "scan_cursor" not in columns or not any(
        row[columns.index("scan_cursor")] for row in library.get("per_sleutel", {}).values()
    ):
        return ["geen gevulde encoder-scanpositie gemeten"]
    if not kandidaat:
        return []
    schema = tables.get("schema_versie", {})
    migrations = ROOT / "services" / "encoder" / "app" / "migrations"
    expected = {(int(p.name.split("_", 1)[0]), p.name) for p in migrations.glob("*.sql")}
    columns = schema.get("kolommen", [])
    actual = {(row[columns.index("versie")], row[columns.index("naam")])
              for row in schema.get("per_sleutel", {}).values()
              if "versie" in columns and "naam" in columns}
    if not expected or actual != expected:
        return ["encodermigraties komen niet overeen met de volledige kandidaatbron"]
    return []


def dekking(voor: dict[str, Any], fixture: dict[str, Any],
            verplicht: tuple[str, ...] = VERPLICHT_VOOR) -> list[str]:
    """Fouten als de meting vóór de upgrade niet bevat wat de fixture gevuld heeft. Zonder deze
    controle vergelijkt de poort een lege of halve meting en meldt hij 'niets verloren' (nooit
    groen bij een fout: een verkeerd pad of een niet-gevulde database is een rode poort)."""
    fouten: list[str] = []
    dbs = voor.get("databases", {})
    for db in verplicht:
        if db not in dbs:
            fouten.append(f"meting vóór: {db} ontbreekt (verkeerde map of de vorige release maakte "
                          "hem niet); zonder meting is er niets te bewijzen")
    core = dbs.get("core/mediaguard.db", {}).get("tabellen", {})
    if "core/mediaguard.db" in dbs:
        for tabel, n in sorted(fixture.get("rows_per_table", {}).items()):
            if not n or tabel in RUNTIME_CORE:
                continue
            gemeten = core.get(tabel, {}).get("rijen", 0)
            if gemeten < n:
                fouten.append(f"meting vóór: core/mediaguard.db {tabel} heeft {gemeten} rij(en), "
                              f"de fixture {n}: de vorige release verloor al gegevens of de "
                              "meting is onvolledig")
    if "encode/app.db" in dbs and not any(
            t.get("rijen", 0) for t in dbs["encode/app.db"].get("tabellen", {}).values()):
        fouten.append("meting vóór: encode/app.db is leeg (niet gevuld)")
    verwacht = int(fixture.get("open_overdrachten") or 0)
    if "core/mediaguard.db" in dbs and open_werk(voor) < verwacht:
        fouten.append(f"meting vóór: {open_werk(voor)} open overdracht(en) in mediaserver_pending, "
                      f"de fixture heeft er {verwacht}: de vorige release sloot ze al of de meting "
                      "is onvolledig; zonder open werk vóór de upgrade is over open werk niets "
                      "bewezen")
    return fouten


#: open werk dat de poort apart telt: (database, tabel, kolom die leeg is zolang het werk loopt)
OPEN_WERK = ("core/mediaguard.db", "mediaserver_pending", "done_at")


def open_werk(meting: dict[str, Any]) -> int:
    """Aantal open overdrachten naar de mediaserver (``done_at`` leeg) in een meting."""
    db, tabel, kolom = OPEN_WERK
    t = meting.get("databases", {}).get(db, {}).get("tabellen", {}).get(tabel)
    if not t or kolom not in t["kolommen"]:
        return 0
    i = t["kolommen"].index(kolom)
    return sum(1 for rij in [*t["per_sleutel"].values(), *t["zonder_sleutel"]] if rij[i] is None)


def open_werk_regel(voor: dict[str, Any], na: dict[str, Any]) -> tuple[str, list[str]]:
    """Regel voor het rapport en de fouten: open werk van vóór moet er na nog open staan (de
    vergelijking per rij ziet elke wijziging ook; dit maakt het open werk zichtbaar)."""
    a, b = open_werk(voor), open_werk(na)
    regel = f"Open overdrachten (mediaserver_pending zonder done_at): vóór {a}, na {b}."
    fout = f"open overdracht(en): vóór {a}, na {b}: open werk is dichtgezet of verdwenen"
    return regel, ([] if b >= a else [fout])


# ------------------------------------------------------------------------------------- vergelijken
def _uitzondering(uitz: dict[str, Any], db: str) -> dict[str, Any]:
    for patroon, regel in uitz.get("databases", {}).items():
        if fnmatch.fnmatch(db, patroon):
            return dict(regel)
    return {}


def versieovergang(oud: dict[str, Any], nieuw: dict[str, Any], van: str, naar: str) -> bool:
    """Controleer precies de twee JSON-records die notices.version_info bijwerkt."""
    def lees(tabel: dict[str, Any], naam: str) -> Any:
        rij = tabel["per_sleutel"][json.dumps([naam])]
        return json.loads(rij[tabel["kolommen"].index("value_json")])

    try:
        eerder = lees(oud, "app.version")
        stap = lees(nieuw, "app.version")
        tijd = stap["first_seen"]
        historie = lees(oud, "app.version_history")
        verwacht = {"version": naar, "previous": van, "fresh_install": False, "first_seen": tijd}
        verwachte_historie = (historie + [{"version": naar, "at": tijd}])[-30:]
        return (eerder["version"] == van and datetime.fromisoformat(tijd).tzinfo is not None
                and stap == verwacht and stap["fresh_install"] is False
                and lees(nieuw, "app.version_history") == verwachte_historie)
    except (KeyError, ValueError, TypeError, IndexError):
        return False


def vergelijk(voor: dict[str, Any], na: dict[str, Any], uitz: dict[str, Any] | None = None,
              *, versies: tuple[str, str] | None = None) -> tuple[list[str], list[str], list[str]]:
    """(fouten, toegepaste uitzonderingen, overzichtsregels). Alleen de kolommen van vóór tellen."""
    uitz = uitz or {}
    fouten: list[str] = []
    toegepast: list[str] = []
    overzicht: list[str] = []
    if not voor.get("databases"):
        # niets gemeten = niets bewezen; nooit 'niets verloren'
        fouten.append("geen enkele database gemeten vóór de upgrade: er is niets bewezen")
    for db, m_voor in sorted(voor.get("databases", {}).items()):
        regel_db = _uitzondering(uitz, db)
        if regel_db.get("hele_database"):
            toegepast.append(f"{db}: hele database vluchtig — {regel_db.get('reden', '?')}")
            continue
        m_na = na["databases"].get(db)
        if m_na is None:
            fouten.append(f"{db}: database is weg na de upgrade")
            continue
        if m_na["integriteit"] != "ok":
            fouten.append(f"{db}: integrity_check = {m_na['integriteit']}")
        for tabel, t_voor in sorted(m_voor["tabellen"].items()):
            regel = regel_db.get("tabellen", {}).get(tabel, {})
            reden = regel.get("reden", "?")
            t_na = m_na["tabellen"].get(tabel)
            if t_na is None:
                if regel.get("tabel_mag_weg"):
                    toegepast.append(f"{db} {tabel}: tabel weg — {reden}")
                else:
                    fouten.append(f"{db} {tabel}: tabel is weg ({t_voor['rijen']} rijen)")
                continue
            weg_kol = [k for k in t_voor["kolommen"] if k not in t_na["kolommen"]]
            vluchtig = set(regel.get("kolommen", []))
            for k in weg_kol:
                if k in vluchtig:
                    toegepast.append(f"{db} {tabel}.{k}: kolom weg — {reden}")
                else:
                    fouten.append(f"{db} {tabel}: kolom {k} is weg")
            idx = [(i, t_na["kolommen"].index(k)) for i, k in enumerate(t_voor["kolommen"])
                   if k in t_na["kolommen"] and k not in vluchtig]
            verloren: list[str] = []
            gewijzigd: list[str] = []
            per_rij = regel.get("rijen", [])
            versievelden = set()
            if (versies and versies[0] != versies[1] and db == "core/mediaguard.db"
                    and tabel == "system_state"):
                if versieovergang(t_voor, t_na, *versies):
                    versievelden = {"app.version", "app.version_history"}
                else:
                    fouten.append("system_state: versiestap of bestaande versiegeschiedenis wijkt af")
            if t_voor["sleutel"] and t_voor["sleutel"] == t_na["sleutel"]:
                for sleutel, rij in t_voor["per_sleutel"].items():
                    rij_na = t_na["per_sleutel"].get(sleutel)
                    if rij_na is None:
                        verloren.append(sleutel)
                        continue
                    kol = [t_voor["kolommen"][i] for i, j in idx if rij[i] != rij_na[j]]
                    eerste = str(json.loads(sleutel)[0])
                    if eerste in versievelden:
                        kol = [k for k in kol if k != "value_json"]
                    vrij = {k for r in per_rij if fnmatch.fnmatch(eerste, r.get("sleutel", ""))
                            for k in r.get("kolommen", [])}
                    if vrij & set(kol):
                        patronen = sorted(r.get("sleutel", "") for r in per_rij
                                          if fnmatch.fnmatch(eerste, r.get("sleutel", "")))
                        toegepast.append(f"{db} {tabel}: {', '.join(sorted(vrij & set(kol)))} "
                                         f"bij sleutel {' / '.join(patronen)} niet vergeleken — "
                                         f"{reden}")
                    kol = [k for k in kol if k not in vrij]
                    if kol:
                        gewijzigd.append(f"{sleutel} ({', '.join(kol)})")
            else:  # zonder (gelijke) sleutel: elke rij van vóór moet er nog zijn (multiset)
                alle_voor = list(t_voor["per_sleutel"].values()) + t_voor["zonder_sleutel"]
                alle_na = list(t_na["per_sleutel"].values()) + t_na["zonder_sleutel"]
                pool: dict[str, int] = {}
                for rij in alle_na:
                    k = json.dumps([rij[j] for _i, j in idx])
                    pool[k] = pool.get(k, 0) + 1
                for rij in alle_voor:
                    k = json.dumps([rij[i] for i, _j in idx])
                    if pool.get(k):
                        pool[k] -= 1
                    else:
                        verloren.append(k[:120])
            nieuw = max(0, t_na["rijen"] - (t_voor["rijen"] - len(verloren)))
            if verloren:
                if regel.get("rijen_vluchtig"):
                    toegepast.append(f"{db} {tabel}: {len(verloren)} rij(en) weg — {reden}")
                else:
                    fouten.append(f"{db} {tabel}: {len(verloren)} rij(en) verloren, bv. "
                                  f"{verloren[0][:120]}")
            if gewijzigd:
                fouten.append(f"{db} {tabel}: {len(gewijzigd)} rij(en) gewijzigd, bv. "
                              f"{gewijzigd[0][:160]}")
            if vluchtig & set(t_voor["kolommen"]):
                toegepast.append(f"{db} {tabel}: kolommen {', '.join(sorted(vluchtig))} niet "
                                 f"vergeleken — {reden}")
            overzicht.append(f"| {db} | {tabel} | {t_voor['rijen']} | {t_na['rijen']} | "
                             f"{len(verloren)} | {len(gewijzigd)} | {nieuw} |")
    return fouten, sorted(set(toegepast)), overzicht


def rapport(titel: str, fouten: list[str], toegepast: list[str], overzicht: list[str],
            extra: list[str] | None = None) -> str:
    regels = [f"## {titel}", "", "**Uitkomst:** " + ("❌ verlies of fout" if fouten else
                                                      "✅ niets verloren"), ""]
    if fouten:
        regels += ["### Fouten", *[f"- {f}" for f in fouten], ""]
    if toegepast:
        regels += ["### Uitzonderingen (met reden, uit het uitzonderingenbestand)",
                   *[f"- {t}" for t in toegepast], ""]
    gevuld = [r for r in overzicht if r.split("|")[3].strip() != "0"]
    regels += ["### Tabellen met inhoud vóór de upgrade", "",
               "| database | tabel | vóór | na | verloren | gewijzigd | nieuw |",
               "|---|---|---|---|---|---|---|", *gevuld, "",
               f"Tabellen zonder inhoud vóór de upgrade: {len(overzicht) - len(gevuld)}.", ""]
    for regel in extra or []:
        regels += [regel, ""]
    return "\n".join(regels)


# ------------------------------------------------------------------------------------- docker-poort
def _docker(*args: str, check: bool = True, timeout: float | None = None) -> str:
    out = subprocess.run(["docker", *args], capture_output=True, text=True, check=False,
                         timeout=timeout)
    if check and out.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args[:3])}…: {out.stderr.strip()[-800:]}")
    return out.stdout.strip()


def testnet_url(container: str, netwerk: str) -> str:
    """Docker publiceert geen hostpoort op een intern brugnetwerk. Lees de eigen webpoort daar."""
    netwerken = json.loads(_docker("inspect", "-f", "{{json .NetworkSettings.Networks}}", container))
    for naam, info in netwerken.items():
        if netwerk in (naam, info["NetworkID"]):
            adres = ipaddress.IPv4Address(info["IPAddress"])
            return f"http://{adres}:30080"
    raise RuntimeError("Eigen container is niet verbonden met het opgegeven proefnetwerk")


def _http(url: str, body: dict[str, Any] | None = None,
          headers: dict[str, str] | None = None) -> tuple[int, Any, list[str]]:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method="POST" if body is not None else "GET",
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=15) as resp:
            raw, status = resp.read(), resp.status
            cookies = resp.headers.get_all("Set-Cookie") or []
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode(errors="replace"), []
    try:
        return status, json.loads(raw), cookies
    except ValueError:
        return status, raw.decode(errors="replace"), cookies


# Alleen synthetische bestanden, aangemaakt vóór de eerste start. Beide origineelpaden
# worden echt in het journaal en de quarantaine van de oude installatie geregistreerd.
ORIGINELEN = ("work/quarantine/bewijs-centraal.mkv", "data/.mediaguard-quarantine/bewijs-lokaal.mkv")
WERKBESTAND = "work/staging/bewijs-fragment"
TITEL = "data/media/bewijs-titel.mkv"
BESTANDEN = (*ORIGINELEN, WERKBESTAND, TITEL)


def maak_bestandsproef(werk: Path, db: Path) -> None:
    for naam in BESTANDEN:
        pad = werk / naam
        pad.parent.mkdir(parents=True, exist_ok=True)
        pad.write_bytes(f"Synthetische inhoud voor {naam}\n".encode())
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        for naam in ORIGINELEN:
            inhoud = (werk / naam).read_bytes()
            pin = hashlib.sha256(inhoud).hexdigest()
            transactie = conn.execute(
                "INSERT INTO replacement_transactions(kind,library_path,final_path,staged_path,"
                "source_snapshot_json,quarantine_path,original_sha256,state,created_at,updated_at) "
                "VALUES ('replace',?,?,?,'{}',?,?,'committed',?,?)",
                ("/" + TITEL, "/" + TITEL, "/" + WERKBESTAND, "/" + naam, pin, NU, NU),
            ).lastrowid
            item = conn.execute(
                "INSERT INTO quarantine_items(transaction_id,original_path,quarantine_path,"
                "size,sha256,method,status,created_at,pinned) VALUES (?,?,?,?,?,'copy','restorable',?,1)",
                (transactie, "/" + TITEL, "/" + naam, len(inhoud), pin, NU),
            ).lastrowid
            conn.execute("UPDATE replacement_transactions SET quarantine_item_id=? WHERE id=?",
                         (item, transactie))
            conn.execute("INSERT INTO replacement_journal(transaction_id,ts,step,phase) "
                         "VALUES (?,?,'quarantaine','done')", (transactie, NU))


def tel_voortgang(voor: dict[str, Any], na: dict[str, Any]) -> list[str]:
    fouten = []
    for db, namen in (("core/mediaguard.db", ("jobs", "encoding_jobs", "replacement_transactions",
                                              "replacement_journal", "quarantine_items")),
                      ("encode/app.db", ("job",))):
        for tabel in namen:
            oud = voor["databases"].get(db, {}).get("tabellen", {}).get(tabel, {}).get("rijen")
            nieuw = na["databases"].get(db, {}).get("tabellen", {}).get(tabel, {}).get("rijen")
            if not oud or oud != nieuw:
                fouten.append(f"{db} {tabel}: verwacht identieke aantallen, vóór {oud}, na {nieuw}")
    return fouten


def controleer_bestanden(werk: Path, suffix: str) -> list[str]:
    fouten = []
    for naam in BESTANDEN:
        root, rest = naam.split("/", 1)
        pad = werk / (root + suffix) / rest
        verwacht = hashlib.sha256(f"Synthetische inhoud voor {naam}\n".encode()).digest()
        if not pad.is_file() or hashlib.sha256(pad.read_bytes()).digest() != verwacht:
            fouten.append(f"bestandsproef: {naam} ontbreekt of heeft een andere SHA-256")
    return fouten


class Poort:
    """De Docker-stappen. Alle bestanden onder ``werk`` zijn van 568 (zoals op TrueNAS); lezen en
    schrijven doet een hulpcontainer van de vorige image, zodat de host geen root nodig heeft."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.a = args
        self.werk = Path(args.werkmap).resolve()
        self.naam = f"mg-upgradebewijs-{uuid4().hex[:12]}"
        self.basis = f"http://127.0.0.1:{args.poort}"
        self.log: list[str] = []

    def stap(self, tekst: str) -> None:
        print(f"[upgradebewijs] {tekst}", flush=True)
        self.log.append(tekst)

    def hulp(self, *cmd: str, als: str = "0") -> str:
        """Python-opdracht in een hulpcontainer (vorige image), met de werkmap en dit script."""
        return _docker("run", "--rm", "--user", als, "--network", "none",
                       "--entrypoint", "/opt/venv/bin/python",
                       "-v", f"{self.werk}:/mnt", "-v", f"{Path(__file__).resolve().parent}:/s:ro",
                       self.a.vorige, *cmd, timeout=600)

    def shell(self, script: str) -> str:
        return _docker("run", "--rm", "--user", "0", "--network", "none", "--entrypoint", "sh",
                       "-v", f"{self.werk}:/mnt", self.a.vorige, "-c", script, timeout=600)

    def lees_radarr_naamgeving(self) -> None:
        """Radarr maakt de standaardrij bij de eerste lezing. Doe dat vóór de snapshot."""
        _docker("exec", "--user", str(APP_UID), self.naam, "/opt/venv/bin/python", "-c", """
import json
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener
from mediaguard.aio import FORKS

opener = build_opener(ProxyHandler({}))
instanties = {naam: poort for naam, soort, poort in FORKS if soort == "radarr"}
if set(instanties) != {"radarr-films", "radarr-animefilms"}:
    raise RuntimeError("De twee lokale Radarr-instanties ontbreken in de testimage")
for naam, poort in instanties.items():
    sleutel = (Path("/config/secrets") / naam / "apikey").read_text().strip()
    verzoek = Request(f"http://localhost:{poort}/api/v3/config/naming",
                      headers={"X-Api-Key": sleutel})
    with opener.open(verzoek, timeout=15) as antwoord:
        if not json.load(antwoord).get("id"):
            raise RuntimeError(f"{naam}: naamgevingsinstellingen zonder opgeslagen rij")
""", timeout=45)
        self.stap("Naamgeving van beide lokale Radarr-instanties vóór de nulmeting gelezen")

    def configureer_proefkoppeling(self) -> None:
        """De achtergrondtaak sluit open overdrachten als er geen koppeling is."""
        # De fixture verwijst uitsluitend naar een onbereikbaar lokaal proefadres.
        self.hulp("-c", """
from pathlib import Path
from secrets import token_urlsafe
from mediaguard.app import build_context
from mediaguard.config import Settings
from mediaguard.mediaserver.api import register_settings
from mediaguard.mediaserver.service import SECRET_KEY

register_settings()
ctx = build_context(Settings(data_dir=Path("/mnt/config/core"), start_background=False))
try:
    ctx.config.set("global", "", "mediaserver.kind", "jellyfin", "upgradebewijs")
    ctx.config.set("global", "", "mediaserver.url", "http://localhost:1", "upgradebewijs")
    ctx.secrets.set(SECRET_KEY, token_urlsafe(24), "upgradebewijs")
finally:
    ctx.db.close()
""", als=str(APP_UID))

    def bestanden(self, suffix: str) -> list[str]:
        resultaat = self.hulp(
            "-c", """import json
import sys
from pathlib import Path
sys.path.insert(0, "/s")
from upgradebewijs import controleer_bestanden
print(json.dumps(controleer_bestanden(Path("/mnt"), sys.argv[1])))
""",
            suffix, als=str(APP_UID),
        )
        return json.loads(resultaat)

    def start(self, image: str, config: str = "config") -> None:
        suffix = config.removeprefix("config")
        testnet = os.environ.get("MG_TEST_NETWORK")
        netwerk = ["--network", testnet] if testnet else ["-p", f"127.0.0.1:{self.a.poort}:30080"]
        _docker("run", "-d", "--name", self.naam, *netwerk,
                "-e", "TZ=UTC", "-e", "MG_HOST=127.0.0.1",
                "-v", f"{self.werk / config}:/config", "-v", f"{self.werk / ('work' + suffix)}:/work",
                "-v", f"{self.werk / ('data' + suffix)}:/data", image)
        if testnet:
            self.basis = testnet_url(self.naam, testnet)
        deadline = time.monotonic() + self.a.timeout
        laatste = ""
        while time.monotonic() < deadline:
            staat = _docker("inspect", "-f", "{{.State.Status}} {{if .State.Health}}"
                            "{{.State.Health.Status}}{{end}}", self.naam)
            if staat.startswith(("exited", "dead")):
                raise RuntimeError(f"container gestopt: {staat}\n{self.logs()}")
            try:
                code, body, _ = _http(f"{self.basis}/api/v1/health")
            except OSError as exc:
                code, body = 0, str(exc)
            laatste = f"docker={staat} health={code} {str(body)[:120]}"
            if staat.endswith(" healthy") and code == 200:
                return
            time.sleep(3)
        raise RuntimeError(f"niet gezond binnen {int(self.a.timeout)} s: {laatste}\n{self.logs()}")

    def logs(self, *, volledig: bool = False) -> str:
        tail = [] if volledig else ["--tail", "120"]
        out = subprocess.run(["docker", "logs", *tail, self.naam], capture_output=True,
                             text=True, check=False, timeout=30)
        if volledig and out.returncode:
            raise RuntimeError("containerlog voor de schemaproef kon niet worden gelezen")
        return out.stdout + out.stderr

    def stop(self) -> None:
        subprocess.run(["docker", "stop", "-t", str(self.a.stop_timeout), self.naam],
                       capture_output=True, check=False)
        code = _docker("inspect", "-f", "{{.State.ExitCode}}", self.naam, check=False)
        _docker("rm", "-f", self.naam, check=False)
        if code != "0":
            raise RuntimeError(f"geen nette stop (exitcode {code})")

    def readback(self, fixture: dict[str, Any], versie: str | None) -> list[str]:
        """Inloggen met de oude beheerder, instellingen en de voortgang terugvinden via de API."""
        problemen: list[str] = []
        code, health, _ = _http(f"{self.basis}/api/v1/health")
        if versie and (code != 200 or health.get("version") != versie):
            problemen.append(f"health: {code} {health}; verwacht versie {versie}")
        _, setup, _ = _http(f"{self.basis}/api/v1/auth/setup-status")
        if not isinstance(setup, dict) or setup.get("needs_setup") is not False:
            problemen.append(f"core vraagt om installatie: oude database niet gebruikt ({setup})")
        code, login, cookies = _http(f"{self.basis}/api/v1/auth/login",
                                     {"username": fixture["user"], "password": fixture["password"]})
        if code != 200:
            return [*problemen, f"inloggen met de oude beheerder mislukt: {code} {login}"]
        kop = {"Cookie": "; ".join(c.split(";", 1)[0] for c in cookies)}
        sleutels = ",".join(fixture.get("settings", {}))
        if sleutels:
            _, eff, _ = _http(f"{self.basis}/api/v1/settings/effective?keys={sleutels}",
                              headers=kop)
            gevonden = {e["key"]: e["value"] for e in eff} if isinstance(eff, list) else {}
            for k, v in fixture["settings"].items():
                if gevonden.get(k) != v:
                    problemen.append(f"instelling {k}: {gevonden.get(k)!r} i.p.v. {v!r}")
        for route, merktekens in fixture.get("readback", {}).items():
            code, body, _ = _http(f"{self.basis}{route}", headers=kop)
            tekst = json.dumps(body, ensure_ascii=False)
            ontbreekt = [m for m in merktekens if m not in tekst]
            if code != 200 or ontbreekt:
                problemen.append(f"readback {route}: {code}, ontbreekt {ontbreekt[:3]}")
        code, transacties, _ = _http(f"{self.basis}/api/v1/recovery/transactions", headers=kop)
        verwacht = {"/" + naam for naam in ORIGINELEN}
        gevonden = set()
        if code == 200 and isinstance(transacties, list):
            for tx in transacties:
                pad = tx.get("quarantine_path")
                if pad not in verwacht:
                    continue
                route = f"{self.basis}/api/v1/recovery/transactions/{tx['id']}"
                code, detail, _ = _http(route, headers=kop)
                if code != 200 or not isinstance(detail, dict):
                    continue
                stappen = [(r["step"], r["phase"]) for r in detail.get("journal", [])]
                if stappen == [("quarantaine", "done")]:
                    gevonden.add(pad)
        if gevonden != verwacht:
            problemen.append("hersteljournaal van de twee proeforiginelen niet volledig teruggelezen")
        return problemen

    def meet(self, config: str, uit: str, *, intern: bool = False) -> dict[str, Any]:
        opties = ("--intern",) if intern else ()
        self.hulp("/s/upgradebewijs.py", "meet", "--map", f"/mnt/{config}", "--uit", f"/mnt/{uit}",
                  *opties)
        meting: dict[str, Any] = json.loads((self.werk / uit).read_text("utf-8"))
        return meting

    def schema_mapboom(self) -> dict[str, Any]:
        data = self.hulp(
            "-c", "import json, sys; from pathlib import Path; sys.path.insert(0, '/s'); "
            "from upgradebewijs import mapboom; "
            "print(json.dumps(mapboom({naam: Path(f'/mnt/{naam}-schemaproef') "
            "for naam in ('config', 'work', 'data')})))",
        )
        return json.loads(data)

    def schema_probe(self, image: str, schema: str) -> tuple[str, dict[str, Any], int]:
        """Start een wegwerpkopie zonder netwerkaansluiting. Meet via de eigen loopback."""
        config = self.werk / "config-schemaproef"
        _docker(
            "run", "-d", "--name", self.naam, "--network", "none", "--restart", "on-failure:3",
            "--health-start-period", "1s", "--health-interval", "2s", "--health-retries", "1",
            "-e", "TZ=UTC", "-e", "MG_HOST=127.0.0.1",
            "-v", f"{config}:/config", "-v", f"{self.werk / 'work-schemaproef'}:/work",
            "-v", f"{self.werk / 'data-schemaproef'}:/data", image,
        )
        verwacht = "healthy" if schema == "vorige" else "unhealthy"
        http_code = 200 if schema == "vorige" else 503
        # De kern heeft 90 s opstarttijd en de bewaker controleert elke 30 s.
        bewaking_s = 90 + 3 * 30 + 5 if schema != "vorige" else 0
        deadline = time.monotonic() + self.a.timeout
        waargenomen = None
        staat = "onbekend"
        ontbrekend = 0
        while time.monotonic() < deadline:
            staat = _docker("inspect", "-f", "{{.State.Status}} {{.State.Health.Status}} "
                            "{{.RestartCount}}", self.naam)
            running, health, restarts = staat.split()
            if running != "running" or int(restarts):
                break
            if health == verwacht:
                try:
                    uit = _docker("exec", self.naam, "/opt/venv/bin/python", "-c",
                                  "import json, urllib.error, urllib.request\n"
                                  "o = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
                                  "try:\n"
                                  "    r = o.open('http://localhost:30080/api/v1/health', timeout=2)\n"
                                  "except urllib.error.HTTPError as exc:\n"
                                  "    r = exc\n"
                                  "print(json.dumps([r.code, json.load(r)]))", check=False,
                                  # Op een drukke CI-buildengine duurt docker exec soms ruim 10 s.
                                  # Met 20 s plus 5 s pauze valt nog elke bewakingsronde (30 s)
                                  # een meting.
                                  timeout=20)
                except subprocess.TimeoutExpired:
                    uit = ""
                if not uit:
                    # Een ontbrekende meting telt niet mee voor de drie bewakingsrondes. Meet
                    # opnieuw en begin de waarneming opnieuw binnen dezelfde totale tijdslimiet.
                    ontbrekend += 1
                    waargenomen = None
                    time.sleep(2)
                    continue
                code, body = json.loads(uit)
                if code == http_code:
                    now = time.monotonic()
                    if waargenomen is None:
                        waargenomen = now
                    if now - waargenomen >= bewaking_s:
                        if bewaking_s and any(
                            "herstart" in line.casefold()
                            for line in self.logs(volledig=True).splitlines()
                        ):
                            raise RuntimeError(f"schemaproef {schema}: herstartregels gevonden")
                        self.stop()
                        return health, body, int(restarts)
                    time.sleep(5)
                    continue
            if waargenomen is not None:
                break
            time.sleep(2)
        raise RuntimeError(f"schemaproef {schema}: verwachte toestand {verwacht} ontbreekt "
                           f"({staat}); {ontbrekend} ontbrekende dockermetingen\n{self.logs()}")

    def schema_proeven(self) -> tuple[list[str], str]:
        fouten: list[str] = []
        regels = ["## Schemaproeven op afzonderlijke kopieën", ""]
        proeven = ["vorige", "core", "encode"] if self.a.vorige_versie == "1.2.2" else [
            "core", "encode",
        ]
        for proef in proeven:
            self.stap(f"schemaproef {proef} op een wegwerpkopie")
            self.shell("rm -rf /mnt/config-schemaproef /mnt/work-schemaproef /mnt/data-schemaproef"
                       " && cp -a /mnt/config /mnt/config-schemaproef"
                       " && cp -a /mnt/work /mnt/work-schemaproef"
                       " && cp -a /mnt/data /mnt/data-schemaproef")
            if proef != "vorige":
                pad, sql = {
                    "core": ("core/mediaguard.db", "INSERT INTO schema_migrations VALUES "
                             "('__upgradebewijs_toekomstig__', 'fixture')"),
                    "encode": ("encode/app.db", "INSERT INTO schema_versie VALUES "
                               "(999999, 'toekomstig', 'fixture')"),
                }[proef]
                self.hulp("-c", "import sqlite3,sys; db=sqlite3.connect(sys.argv[1]); "
                          "db.execute(sys.argv[2]); db.commit(); db.close()",
                          f"/mnt/config-schemaproef/{pad}", sql, als=str(APP_UID))
            voor = self.meet("config-schemaproef", f"meting-schema-{proef}-voor.json", intern=True)
            boom_voor = self.schema_mapboom() if proef != "vorige" else {}
            image = self.a.vorige if proef == "vorige" else self.a.nieuw
            state, body, restarts = self.schema_probe(image, proef)
            na = self.meet("config-schemaproef", f"meting-schema-{proef}-na.json", intern=True)
            wijzigingen = gewijzigde_tabellen(voor, na)
            regels += [f"- {proef}: Docker {state}, herstarts {restarts}, "
                       f"gezondheidsstatus {body.get('status')}. "
                       f"Gewijzigde tabellen: {', '.join(wijzigingen) or 'geen'}."]

            if proef == "vorige":
                core = voor["databases"]["core/mediaguard.db"]["tabellen"]["schema_migrations"]
                if json.dumps(["005_api_key_scopes"]) not in core["per_sleutel"]:
                    fouten.append("1.2.2-proef vereist een geüpgradede kopie met 005_api_key_scopes")
                if body.get("status") != "ok" or not wijzigingen:
                    fouten.append("1.2.2-proef toont geen schrijfactie bij een gezonde start")
                migraties = {"core/mediaguard.db / schema_migrations", "encode/app.db / schema_versie"}
                if migraties.intersection(wijzigingen):
                    fouten.append("1.2.2 veranderde migratieversies op de wegwerpkopie")
                _, open_fouten = open_werk_regel(voor, na)
                fouten += open_fouten
            else:
                veranderd, sqlite = boomverschillen(
                    boom_voor, self.schema_mapboom(), set(voor["databases"]),
                )
                regels.append(f"  SQLite-hulpbestanden gewijzigd: {', '.join(sqlite) or 'geen'}.")
                if veranderd:
                    fouten.append(f"schemabescherming {proef}: gewijzigde paden: "
                                  + ", ".join(veranderd))
                if body.get("reason_code") != "schema_nieuwer" or voor != na:
                    fouten.append(f"schemabescherming {proef}: onjuiste health of tabelinhoud")
        return fouten, "\n".join(regels) + "\n"

    def run(self) -> tuple[list[str], str]:
        fixture_sql, fixture = kies_fixture(Path(self.a.fixtures), self.a.vorige_versie)
        uitz = json.loads(Path(self.a.uitzonderingen).read_text("utf-8"))
        self.stap(f"fixture {fixture_sql.name}: {fixture['version']}, "
                  f"{len(fixture['schema_versions'])} migraties")
        if self.werk.exists() and any(self.werk.iterdir()):
            raise RuntimeError(f"werkmap {self.werk} is niet leeg")
        for d in ("config/core", "work", "data/media", "data/downloads"):
            (self.werk / d).mkdir(parents=True, exist_ok=True)
        kern = self.werk / "config" / "core" / "mediaguard.db"
        herstel(fixture_sql, kern)
        maak_bestandsproef(self.werk, kern)
        self.shell(f"chown -R {APP_UID}:{APP_UID} /mnt/config /mnt/work /mnt/data")
        fouten: list[str] = []
        verwacht_open = fixture.get("open_overdrachten")
        if verwacht_open:
            self.configureer_proefkoppeling()
        # 1. vorige release op de fixture; de AV1-database maakt hij zelf, daarna vullen
        self.stap(f"vorige release starten: {self.a.vorige}")
        self.start(self.a.vorige)
        self.stop()
        if isinstance(verwacht_open, int):
            na_eerste_stop = open_werk(self.meet("config", "na-eerste-stop.json"))
            self.stap(f"open overdrachten na eerste stop: {na_eerste_stop}")
            if na_eerste_stop != verwacht_open:
                fouten.append(f"na eerste stop: {na_eerste_stop} open overdracht(en), "
                              f"fixture verwacht {verwacht_open}")
        uit = self.hulp("/s/upgradebewijs.py", "vul", "--db", "/mnt/config/encode/app.db",
                        "--profiel", "encode", als=str(APP_UID))
        self.stap(f"AV1-database gevuld: {uit}")
        try:
            gevuld = json.loads(uit.splitlines()[-1]).get("toegevoegd", {}) if uit else {}
        except ValueError:
            gevuld = {}
        if not gevuld:
            raise RuntimeError(f"AV1-database niet gevuld (uitkomst: {uit[:300]!r}): zonder "
                               "gevulde database is er niets te bewijzen")
        # 2. vorige release opnieuw: accepteert de gevulde databases en vindt alles terug
        self.start(self.a.vorige)
        self.lees_radarr_naamgeving()
        fouten += [f"vorige release: {p}" for p in self.readback(fixture, self.a.vorige_versie)]
        self.stop()
        voor = self.meet("config", "meting-voor.json")
        # Zonder volledige nulmeting valt er niets te bewijzen.
        fouten += self.bestanden("")
        fouten += dekking(voor, fixture)
        fouten += encoder_dekking(voor, kandidaat=False)
        if fouten:
            return fouten, rapport("Nulmeting upgradebewijs", fouten, [], [])
        # zoals een ZFS-snapshot vóór de update (terugzetten = vorige image + deze snapshot)
        self.shell("mkdir /mnt/herstelpunt && cp -a /mnt/config /mnt/work /mnt/data /mnt/herstelpunt/")
        # 3. nieuwe release op dezelfde mappen
        self.stap(f"nieuwe release starten: {self.a.nieuw}")
        self.start(self.a.nieuw)
        fouten += [f"nieuwe release: {p}" for p in self.readback(fixture, self.a.versie)]
        self.stop()
        na = self.meet("config", "meting-na.json")
        versies = (self.a.vorige_versie, self.a.versie)
        f_upg, toegepast, overzicht = vergelijk(voor, na, uitz, versies=versies)
        f_upg += self.bestanden("") + tel_voortgang(voor, na)
        f_upg += encoder_dekking(na, kandidaat=True)
        regel_upg, open_upg = open_werk_regel(voor, na)
        f_upg += open_upg
        fouten += [f"upgrade: {f}" for f in f_upg]
        tekst = rapport(f"Upgradebewijs {fixture['version']} → {self.a.versie}", f_upg, toegepast,
                        overzicht, [regel_upg])
        # 4. terugzetten = vorige image + snapshot van vóór de update (contract §2.3 regel 7a)
        self.stap("terugzetten: vorige release op de snapshot van vóór de update")
        self.shell("set -e; for d in config work data; do "
                   'cp -a "/mnt/herstelpunt/$d" "/mnt/$d-snapshot"; done')
        self.start(self.a.vorige, config="config-snapshot")
        fouten += [f"terugzetten: {p}" for p in self.readback(fixture, self.a.vorige_versie)]
        self.stop()
        terug = self.meet("config-snapshot", "meting-terug.json")
        # dezelfde vergelijking per tabel als bij de upgrade, en ook zo in het rapport (S-P2-610:
        # het overzicht en de toegepaste uitzonderingen werden hier eerder weggegooid)
        f_terug, t_terug, o_terug = vergelijk(voor, terug, uitz)
        f_terug += self.bestanden("-snapshot") + tel_voortgang(voor, terug)
        regel_terug, open_terug = open_werk_regel(voor, terug)
        f_terug += open_terug
        fouten += [f"terugzetten: {f}" for f in f_terug]
        tekst += "\n" + rapport("Terugzetten (vorige image + snapshot)", f_terug, t_terug, o_terug,
                                [regel_terug])
        backups = self.shell("ls -1 /mnt/config/core/backups/voor-update 2>/dev/null | head -5 "
                             "|| true")
        sets = backups or "geen (niets te migreren)"
        tekst += f"\nBack-upsets van vóór de update in core: {sets}\n"
        if not f_upg and not f_terug:
            tekst += ("\nTwee geregistreerde originelen, werkbestand en mediatitel: "
                      "4/4 SHA-256 gelijk na update en op de drie terugvalklonen.\n")
        if not f_upg:
            tekst += "\nUpgrade: niets verloren\n"
        if not f_terug:
            tekst += "\nterugzetten: niets verloren\n"
        try:
            schema_fouten, schema_tekst = self.schema_proeven()
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            schema_fouten, schema_tekst = [str(exc)], ""
        return fouten + schema_fouten, tekst + "\n" + schema_tekst

    def opruimen(self) -> None:
        _docker("rm", "-f", self.naam, check=False)
        if not self.a.bewaar and self.werk.exists():
            with contextlib.suppress(RuntimeError, subprocess.TimeoutExpired):
                self.shell("rm -rf /mnt/config /mnt/config-snapshot /mnt/work /mnt/data "
                           "/mnt/herstelpunt /mnt/work-snapshot /mnt/data-snapshot /mnt/config-schemaproef "
                           "/mnt/work-schemaproef /mnt/data-schemaproef "
                           "/mnt/meting-*.json")
            shutil.rmtree(self.werk, ignore_errors=True)


# ------------------------------------------------------------------------------- vorige release
_VERSIE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_RELEASE_TAG = re.compile(r"(\d+\.\d+\.\d+)-aio")  # kandidaat-tags (…-aio-kandidaat-…) tellen niet


def _versie(tekst: str) -> tuple[int, int, int]:
    m = _VERSIE.fullmatch(tekst)
    if not m:
        raise ValueError(f"geen versie x.y.z: {tekst!r}")
    return int(m[1]), int(m[2]), int(m[3])


def _tekst(v: tuple[int, int, int]) -> str:
    return ".".join(map(str, v))


def controleer_volgorde(vorige: dict[str, Any], tags: list[str], digest_gemeten: str | None,
                        versie: str | None = None) -> list[str]:
    """Is ``vorige-release.json`` echt de direct vorige gepubliceerde release (HARDE EIS: 'een
    gevulde database van de vorige versie', niet 'een eerdere')?

    - de image-tag is ``<versie>-aio`` en die release-tag staat in de registry;
    - de gepinde digest is de digest van die tag (niet een ander image);
    - met ``versie`` (release): vorige < versie, en er is geen gepubliceerde release tussen vorige
      en versie (vorige = de hoogste gepubliceerde onder versie; ook bij een patch op een oudere
      lijn);
    - zonder ``versie`` (elke push): vorige = de hoogste gepubliceerde release, zodat een
      vergeten bijwerking na een release direct rood is.
    """
    fouten: list[str] = []
    try:
        v_vorige = _versie(str(vorige.get("versie", "")))
    except ValueError as exc:
        return [f"vorige-release.json: {exc}"]
    image = str(vorige.get("image", ""))
    if not image.endswith(f":{vorige['versie']}-aio"):
        fouten.append(f"vorige-release.json: image {image!r} is niet de tag {vorige['versie']}-aio")
    gepubliceerd = sorted({_versie(m[1]) for t in tags if (m := _RELEASE_TAG.fullmatch(t))})
    if v_vorige not in gepubliceerd:
        fouten.append(f"vorige release {vorige['versie']}-aio staat niet in de registry "
                      "(niet gepubliceerd of niet leesbaar)")
    if digest_gemeten is None:
        fouten.append(f"digest van {vorige['versie']}-aio niet te lezen: niet vast te stellen of "
                      "het gepinde image de vorige release is")
    elif digest_gemeten != vorige.get("digest"):
        fouten.append(f"gepinde digest {vorige.get('digest')} is niet de digest van "
                      f"{vorige['versie']}-aio in de registry ({digest_gemeten})")
    if versie is not None:
        try:
            v_nieuw = _versie(versie)
        except ValueError as exc:
            return [*fouten, f"--versie: {exc}"]
        if v_vorige >= v_nieuw:
            fouten.append(f"vorige release {vorige['versie']} is niet ouder dan {versie}")
        lager = [v for v in gepubliceerd if v < v_nieuw]
        if lager and lager[-1] != v_vorige:
            fouten.append(f"vorige-release.json noemt {vorige['versie']}, maar de direct vorige "
                          f"gepubliceerde release vóór {versie} is "
                          f"{_tekst(lager[-1])}: zet die versie, digest en fixture")
    elif gepubliceerd and gepubliceerd[-1] != v_vorige:
        fouten.append(f"vorige-release.json noemt {vorige['versie']}, maar de laatst "
                      f"gepubliceerde release is {_tekst(gepubliceerd[-1])}: zet die "
                      "versie, digest en fixture (scripts/make-aio-fixture.py op de releasecommit)")
    return fouten


def _registry_get(url: str, headers: dict[str, str]) -> tuple[bytes, Any]:
    """GET met herhaling (2/4/8 s); een blijvende fout wordt doorgegeven (dan rood, nooit groen)."""
    laatste: Exception | None = None
    for wacht in (0, 2, 4, 8):
        time.sleep(wacht)
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310 - vaste registry
                return resp.read(), resp.headers
        except urllib.error.HTTPError as exc:
            if exc.code < 500 and exc.code != 429:
                raise
            laatste = exc
        except OSError as exc:
            laatste = exc
    assert laatste is not None
    raise laatste


def registry_meting(image: str) -> tuple[list[str], str | None]:
    """Tags van de image-repository en de digest van de tag uit ``image`` (anoniem lezen; de
    pakketten zijn publiek, contract §2.1). Alleen ghcr.io."""
    m = re.fullmatch(r"ghcr\.io/([a-z0-9._/-]+):([A-Za-z0-9._-]+)", image)
    if not m:
        raise ValueError(f"alleen ghcr.io/<eigenaar>/<naam>:<tag>: {image!r}")
    repo, tag = m[1], m[2]
    body, _h = _registry_get(f"https://ghcr.io/token?scope=repository:{repo}:pull", {})
    token = json.loads(body)["token"]
    kop = {"Authorization": f"Bearer {token}"}
    tags: list[str] = []
    url: str | None = f"https://ghcr.io/v2/{repo}/tags/list?n=1000"
    while url:
        body, h = _registry_get(url, kop)
        tags += json.loads(body).get("tags") or []
        volgende = re.search(r'<([^>]+)>;\s*rel="next"', h.get("Link") or "")
        url = f"https://ghcr.io{volgende[1]}" if volgende else None
    accept = ", ".join(("application/vnd.oci.image.index.v1+json",
                        "application/vnd.docker.distribution.manifest.list.v2+json",
                        "application/vnd.oci.image.manifest.v1+json",
                        "application/vnd.docker.distribution.manifest.v2+json"))
    digest: str | None = None
    if tag in tags:
        body, h = _registry_get(f"https://ghcr.io/v2/{repo}/manifests/{tag}",
                                {**kop, "Accept": accept})
        digest = h.get("Docker-Content-Digest") or f"sha256:{hashlib.sha256(body).hexdigest()}"
    return tags, digest


def kies_fixture(map_: Path, versie: str) -> tuple[Path, dict[str, Any]]:
    """De fixture van precies de vorige release (``core-<versie>.json``): de HARDE EIS vraagt de
    direct vorige uitgebrachte versie, niet 'een eerdere'."""
    meta = map_ / f"core-{versie}.json"
    if not meta.is_file():
        raise SystemExit(f"geen fixture {meta.name} voor de vorige release {versie}: maak hem met "
                         "scripts/make-aio-fixture.py op de releasecommit van die versie")
    return meta.with_suffix(".sql"), json.loads(meta.read_text("utf-8"))


def herstel(sql: Path, db: Path) -> None:
    """Richt een nieuwe proefdataset in uit een SQL-fixture zonder sleutelbestanden."""
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    try:
        conn.executescript(sql.read_text("utf-8"))
        conn.commit()
        if conn.execute("SELECT 1 FROM schema_migrations "
                        "WHERE version='156_outbox_cursor_history'").fetchone():
            # Vanaf deze migratie hoort bij de SQL-dump een afzonderlijke cursorsleutel.
            # Elke proef krijgt die vóór de nulmeting, ook voor de snapshot en de terugweg.
            config = db.parent.parent if db.parent.name == "core" else db.parent
            sleutelmap = config / "secrets" / "core"
            sleutelmap.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(sleutelmap / "outbox.key", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as sleutel:
                sleutel.write(os.urandom(32))
    finally:
        conn.close()


# ------------------------------------------------------------------------------------- main
def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    sub = p.add_subparsers(dest="opdracht", required=True)
    v = sub.add_parser("vul")
    v.add_argument("--db", required=True, type=Path)
    v.add_argument("--profiel", choices=sorted(OVERSLAAN), required=True)
    v.add_argument("--rijen", type=int, default=2)
    m = sub.add_parser("meet")
    m.add_argument("--intern", action="store_true", help="meet ook interne SQLite-tabellen")
    m.add_argument("--map", required=True, type=Path)
    m.add_argument("--uit", required=True, type=Path)
    c = sub.add_parser("vergelijk")
    c.add_argument("--voor", required=True, type=Path)
    c.add_argument("--na", required=True, type=Path)
    c.add_argument("--uitzonderingen", type=Path, default=UITZONDERINGEN)
    c.add_argument("--rapport", type=Path)
    o = sub.add_parser("volgorde", help="is vorige-release.json de direct vorige gepubliceerde "
                       "release (registry: tag en digest)?")
    o.add_argument("--vorige-release", type=Path,
                   default=ROOT / "deploy" / "upgradebewijs" / "vorige-release.json")
    o.add_argument("--versie", help="versie van de kandidaat (release); zonder: elke push")
    g = sub.add_parser("poort")
    g.add_argument("--vorige", required=True, help="image van de vorige release (met @sha256)")
    g.add_argument("--vorige-versie", required=True)
    g.add_argument("--nieuw", required=True, help="kandidaat-image van deze release")
    g.add_argument("--versie", required=True, help="versie van de kandidaat")
    g.add_argument("--fixtures", default=str(FIXTURES))
    g.add_argument("--uitzonderingen", default=str(UITZONDERINGEN))
    g.add_argument("--werkmap", default=str(Path(tempfile.gettempdir()) / f"mg-upg-{os.getpid()}"))
    g.add_argument("--poort", type=int, default=30080)
    g.add_argument("--timeout", type=float, default=600)
    g.add_argument("--stop-timeout", type=int, default=90)
    g.add_argument("--rapport", type=Path)
    g.add_argument("--bewaar", action="store_true", help="werkmap laten staan")
    a = p.parse_args(argv)
    if a.opdracht == "vul":
        print(json.dumps(vul(a.db, a.profiel, a.rijen), ensure_ascii=False))
        return 0
    if a.opdracht == "meet":
        a.uit.write_text(json.dumps(meet(a.map, intern=a.intern), ensure_ascii=False), encoding="utf-8")
        return 0
    if a.opdracht == "volgorde":
        vorige = json.loads(a.vorige_release.read_text("utf-8"))
        try:
            tags, digest = registry_meting(str(vorige.get("image", "")))
        except (OSError, ValueError, KeyError) as exc:
            fouten = [f"registry niet te lezen ({exc}): niet vast te stellen of dit de vorige "
                      "release is; er wordt niets als bewezen gemeld"]
        else:
            fouten = controleer_volgorde(vorige, tags, digest, a.versie)
        if fouten:
            print("\n".join(f"❌ {f}" for f in fouten), flush=True)
            return 1
        print(f"vorige release {vorige['versie']}-aio ({vorige['digest'][:19]}…) is de direct "
              f"vorige gepubliceerde release" + (f" vóór {a.versie}" if a.versie else ""))
        return 0
    if a.opdracht == "vergelijk":
        uitz = json.loads(a.uitzonderingen.read_text("utf-8")) if a.uitzonderingen else {}
        fouten, toegepast, overzicht = vergelijk(json.loads(a.voor.read_text("utf-8")),
                                                 json.loads(a.na.read_text("utf-8")), uitz)
        tekst = rapport("Upgradebewijs", fouten, toegepast, overzicht)
    else:
        if not re.fullmatch(r"\S+@sha256:[0-9a-f]{64}", a.vorige):
            p.error("--vorige moet een image met @sha256-digest zijn (de echte vorige release)")
        poort = Poort(a)
        try:
            fouten, tekst = poort.run()
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            fouten, tekst = [str(exc)], f"## Upgradebewijs\n\n❌ afgebroken: {exc}\n"
        finally:
            poort.opruimen()
        tekst += "\n" + "\n".join(f"- ❌ {f}" for f in fouten) if fouten else ""
    print(tekst, flush=True)
    # Een lokale bijlage beschrijft één uitvoering. Publiceer de nieuwe tekst in
    # één keer, zodat lezers ook tijdens een herhaling een volledige meting zien.
    if a.rapport:
        with tempfile.TemporaryDirectory(dir=a.rapport.parent) as tijdelijk:
            nieuw = Path(tijdelijk) / "rapport.md"
            nieuw.write_text(tekst + "\n", encoding="utf-8")
            nieuw.replace(a.rapport)
    samenvatting = os.environ.get("GITHUB_STEP_SUMMARY")
    if samenvatting and (not a.rapport or Path(samenvatting).resolve() != a.rapport.resolve()):
        with open(samenvatting, "a", encoding="utf-8") as fh:
            fh.write(tekst + "\n")
    return 1 if fouten else 0


if __name__ == "__main__":
    sys.exit(main())

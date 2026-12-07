#!/usr/bin/env python3
"""Rooktest van het alles-in-één-image vóór publicatie (release.yml, job aio-smoke).

Start het nieuwe AIO-image op aparte kopieën van een GEVULDE database van een eerdere
versie, met de standaard rootstart en als vaste app-gebruiker, en controleert:

1. de container wordt *healthy*, alle diensten draaien zonder herstart en de hele
   procesboom en de afzonderlijke healthcheck hebben de verwachte rechten;
2. ``/api/v1/health`` (via de web-UI op poort 30080) geeft status ok en de juiste versie;
3. core gebruikt de oude database: geen installatiescherm, de oude beheerder kan inloggen
   en ``/api/v1/admin/version`` noemt precies de migraties uit het release-manifest;
4. na een nette stop (exitcode 0) is de database intact, zijn alle migraties toegepast,
   staan de oude gegevens er nog en is er een back-up van vóór de migratie (als er iets
   te migreren viel);
6. 1.3.8 (MG-140 §10.1): met een omzettingstoken van 1.4.0 zonder export start het image
   alleen-lezen: health 503 met de PG-melding, de web-UI toont haar, en ``mediaguard.db`` is
   na de stop byte-gelijk. Vanaf 1.4.0: met hetzelfde token (zonder kopie, zonder cluster) weigert
   de schemavoorcontrole ("tokenbestand ontbreekt; alleen-lezen" in het log) en blijft de
   probleempagina van de bewaker staan (503), ook na een bewakingsronde; de forks starten niet,
   en SQLite en tokenbestand blijven byte-gelijk.
7. Vanaf 1.4.0 (PostgreSQL 18, ADR-0026): de eerste start zet de SQLite om; het tokencontract
   (beide bestanden en ``core.pg_meta``) klopt, ``/admin/version`` noemt de SQLite-migraties plus
   ``migrations_pg/core``, na een herstart wordt niet opnieuw omgezet, de meting per tabel komt
   uit de live PostgreSQL (``upgradebewijs.py meet-pg``, ook ``system_state``) en de SQLite-bron
   is na de stop byte-gelijk (vangnet).
5. HARDE EIS (contract 1.3 §2.3 regel 7b): **per tabel** is niets verloren. De fixture vult elk
   domein van de voortgang (encodes, wachtrij, quarantaine, herstel, wanted, geschiedenis,
   instellingen, mediaserver …); de meting van vóór de start wordt met de meting na de stop
   vergeleken met dezelfde regels als het upgradebewijs (``scripts/upgradebewijs.py``: elk
   verschil in een kolom van vóór is een fout, behalve de uitzonderingen met reden).
   Tijdvenster: de eerste start van een nieuwe versie ruimt niets op tot de eerstvolgende
   nachtronde; daarom komt de fixture altijd van een eerdere versie dan de release. Een start
   tussen 00:00 en 04:15 lokale tijd valt in de ronde van 04:15 op dezelfde dag; laat de
   rooktest daarom niet over 04:15 heen lopen.

Alleen standaardbibliotheek; draait op de GitHub-runner als root (``sudo``) omdat de
mappen eigendom van 568 moeten zijn, net als op TrueNAS.

    sudo python3 scripts/aio-smoke.py --image ghcr.io/lvos04/mediaguard-core:1.2.2-aio-… \\
        --version 1.2.2
"""

from __future__ import annotations

import argparse
import contextlib
import html
import importlib.util
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
APP_UID = APP_GID = 568
WEB_ID = 65534
# alle diensten die mediaguard.aio start; elk moet draaien zonder één herstart
# hookguard: wachter tussen de forks en core (houdt de noodstop vast als core herstart)
# postgres: database van core en encoder (MG-140 S1)
#: vanaf deze versie draaien core en encoder op PostgreSQL 18 (MG-140)
PG_VANAF = (1, 4, 0)
PG_MIGRATIONS = ROOT / "apps" / "core" / "mediaguard" / "migrations_pg" / "core"
PG_SOCKET = "/run/mediaguard/pg/.s.PGSQL.5432"
#: privébestanden van PostgreSQL: datamap, beide tokenbestanden en elke passfile (cluster.ROLLEN)
PG_PRIVATE = ("/config/core/postgres/18/data/PG_VERSION",
              "/config/core/postgres/18/data/postgresql.conf",
              "/config/core/pg-status.json", "/config/core/postgres/pg-status.json",
              "/config/secrets/core/pg-admin", "/config/secrets/core/pg-core",
              "/config/secrets/encode/pg", "/config/secrets/hookguard/pg")
SERVICES = ("postgres", "core", "recovery", "encode", "web", "hookguard", "sonarr-series",
            "sonarr-anime", "radarr-films", "radarr-animefilms")


def upgradebewijs() -> Any:
    """Meten en vergelijken van het upgradebewijs (``scripts/upgradebewijs.py``, zelfde map):
    één set regels voor 'niets verloren', in de poort én in deze rooktest."""
    naam = "upgradebewijs"
    if naam in sys.modules:
        return sys.modules[naam]
    spec = importlib.util.spec_from_file_location(naam, Path(__file__).with_name(f"{naam}.py"))
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[naam] = module
    spec.loader.exec_module(module)
    return module


def measure(config: Path, fixture: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Meting per tabel vóór de start, en problemen als de fixture niet gevuld is zoals zijn
    metadata zegt (een lege meting bewijst niets: dan is de rooktest rood)."""
    ub = upgradebewijs()
    voor = ub.meet(config)
    problems = [f"per tabel: {f}" for f in ub.dekking(voor, fixture,
                                                      verplicht=("core/mediaguard.db",))]
    return voor, problems


def compare(config: Path, voor: dict[str, Any], exceptions: Path,
            title: str, versies: tuple[str, str] | None = None,
            pg: dict[str, Any] | None = None) -> tuple[list[str], str]:
    """Meting na de stop tegen de meting van vóór: (problemen, rapport per tabel). ``pg``: de
    meting van PostgreSQL; die vervangt de (bevroren) SQLite van MediaGuard zelf."""
    ub = upgradebewijs()
    uitz = json.loads(exceptions.read_text("utf-8")) if exceptions.is_file() else {}
    na = ub.meet(config) if pg is None else ub.vervang_mg(ub.meet(config), pg)
    fouten, toegepast, overzicht = ub.vergelijk(voor, na, uitz, versies=versies)
    return [f"per tabel: {f}" for f in fouten], ub.rapport(title, fouten, toegepast, overzicht)


def version_tuple(text: str) -> tuple[int, ...]:
    parts = []
    for part in text.split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        parts.append(int(digits or 0))
    return tuple(parts)


def is_pg(version: str) -> bool:
    return version_tuple(version) >= PG_VANAF


def pg_schema_versions() -> list[str]:
    """Kernmigraties die alleen op PostgreSQL bestaan (``200_basis`` …)."""
    return sorted(p.stem for p in PG_MIGRATIONS.glob("*.sql"))


def pick_fixture(folder: Path, release: str) -> tuple[Path, dict[str, Any]]:
    """Nieuwste fixture ``core-<versie>.json`` van een versie vóór de release (strikt eerder).

    Een fixture van dezelfde versie is geen upgrade maar een herstart: dan geldt het bewaren tot
    de eerste nachtronde niet (``housekeeping._upgraded_after_slot``) en ruimt de nachtronde na
    04:15 terecht oude outbox-rijen op, wat hier als verlies per tabel zou tellen."""
    best: tuple[tuple[int, ...], Path] | None = None
    for meta in folder.glob("core-*.json"):
        v = version_tuple(meta.stem.removeprefix("core-"))
        if v < version_tuple(release) and (best is None or v > best[0]):
            best = (v, meta)
    if best is None:
        raise SystemExit(f"geen fixture in {folder} van een versie vóór {release}")
    meta_path = best[1]
    return meta_path.with_name(meta_path.stem + ".sql"), json.loads(meta_path.read_text("utf-8"))


def restore(sql: Path, db: Path) -> None:
    upgradebewijs().herstel(sql, db)


def verify_db(db: Path, fixture: dict[str, Any], expected: list[str]) -> list[str]:
    """Problemen met de database na de run (lege lijst = goed)."""
    problems: list[str] = []
    conn = sqlite3.connect(db)  # tijdelijke kopie; schrijfbaar zodat WAL-bestanden kunnen
    try:
        check = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if check != "ok":
            problems.append(f"integrity_check: {check}")
        applied = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
        missing = [v for v in expected if v not in applied]
        if missing:
            problems.append(f"migraties niet toegepast: {', '.join(missing)}")
        for table, minimum in fixture.get("min_rows", {}).items():
            n = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608
            if n < minimum:
                problems.append(f"tabel {table}: {n} rijen, verwacht minstens {minimum}")
        user = conn.execute("SELECT role FROM users WHERE username=?",
                            (fixture["user"],)).fetchone()
        if user is None or user[0] != "admin":
            problems.append(f"beheerder {fixture['user']} ontbreekt na de migratie")
        for key, value in fixture.get("settings", {}).items():
            row = conn.execute("SELECT value_json FROM settings_values WHERE scope_type='global' "
                               "AND key=?", (key,)).fetchone()
            if row is None or json.loads(row[0]) != value:
                problems.append(f"instelling {key} niet behouden "
                                f"({row[0] if row else 'weg'} i.p.v. {value!r})")
    finally:
        conn.close()
    pending = [v for v in expected if v not in fixture.get("schema_versions", [])]
    # losse kopie (t/m 1.2.1) of een set-map met kopie + meta.json (daarna)
    if pending and not list((db.parent / "backups" / "voor-update").rglob("*.db")):
        problems.append("geen back-up van vóór de migratie in core/backups/voor-update")
    return problems


def verify_pg_db(meting: dict[str, Any], fixture: dict[str, Any], config: Path,
                 sqlite_voor: dict[str, Any]) -> list[str]:
    """``verify_db`` op PostgreSQL (vanaf 1.4.0): dezelfde inhoudscontroles op de meting van de
    live database, en de SQLite-bron van vóór de start byte-gelijk (vangnet)."""
    problems: list[str] = []
    core = meting.get("databases", {}).get("core/mediaguard.db")
    if not core:
        return ["PostgreSQL-meting zonder core"]
    if core.get("integriteit") != "ok":
        problems.append(f"integrity_check (meting): {core.get('integriteit')}")
    tabellen = core.get("tabellen", {})
    for table, minimum in fixture.get("min_rows", {}).items():
        n = tabellen.get(table, {}).get("rijen", 0)
        if n < minimum:
            problems.append(f"tabel {table}: {n} rijen in PostgreSQL, verwacht minstens {minimum}")
    users = tabellen.get("users", {})
    kol = users.get("kolommen", [])
    rows = [*users.get("per_sleutel", {}).values(), *users.get("zonder_sleutel", [])]
    if not any(dict(zip(kol, r, strict=False)).get("username") == fixture["user"]
               and dict(zip(kol, r, strict=False)).get("role") == "admin" for r in rows):
        problems.append(f"beheerder {fixture['user']} ontbreekt in PostgreSQL")
    ub = upgradebewijs()
    for key, value in fixture.get("settings", {}).items():
        if ub.instelling(meting, key) != value:
            problems.append(f"instelling {key} niet behouden in PostgreSQL "
                            f"({ub.instelling(meting, key)!r} i.p.v. {value!r})")
    if ub.sqlite_ident(config) != sqlite_voor:
        problems.append("de SQLite-bron van MediaGuard is veranderd (identiteit of SHA-256)")
    return problems


def verify_services(snapshot: dict[str, Any]) -> list[str]:
    services = snapshot.get("services", {})
    problems = []
    for name in SERVICES:
        s = services.get(name)
        if s is None:
            problems.append(f"dienst {name} ontbreekt in supervisor.json")
        elif s.get("state") != "running":
            problems.append(f"dienst {name}: {s.get('state')} (exit {s.get('last_exit')})")
        elif s.get("restarts") or s.get("hang_restarts"):
            problems.append(f"dienst {name} is herstart ({s.get('restarts')}x, "
                            f"vast {s.get('hang_restarts')}x)")
    return problems


def http(url: str, body: dict[str, Any] | None = None,
         headers: dict[str, str] | None = None) -> tuple[int, Any, list[str]]:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method="POST" if body is not None else "GET",
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=10) as resp:
            raw = resp.read()
            cookies = resp.headers.get_all("Set-Cookie") or []
            status = resp.status
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode(errors="replace"), []
    try:
        return status, json.loads(raw), cookies
    except ValueError:
        return status, raw.decode(errors="replace"), cookies


def docker(*args: str, check: bool = True) -> str:
    out = subprocess.run(["docker", *args], capture_output=True, text=True, check=False)
    if check and out.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args)}: {out.stderr.strip()}")
    return out.stdout.strip()


def invalid_rights(fields: dict[str, str], uid: int, gid: int, root_start: bool) -> list[str]:
    zero = "0000000000000000"
    expected = {"Uid": [str(uid)] * 4, "Gid": [str(gid)] * 4, "NoNewPrivs": ["1"],
                **{field: [zero] for field in ("CapEff", "CapPrm", "CapInh", "CapAmb")}}
    problems = [field for field, value in expected.items() if fields.get(field, "").split() != value]
    bound = fields.get("CapBnd", "").strip()
    if (root_start and bound != zero) or not re.fullmatch(r"[0-9a-f]{16}", bound):
        problems.append("CapBnd")
    return problems


def verify_healthcheck(name: str, root_start: bool) -> list[str]:
    output = docker("exec", name, "/usr/local/bin/mg-aio-healthcheck", "--controle")
    fields = dict(line.split(":", 1) for line in output.splitlines() if ":" in line)
    return [f"healthcheck: ongeldige of ontbrekende {field}"
            for field in invalid_rights(fields, APP_UID, APP_GID, root_start)]


PROC_SNAPSHOT = """\
import json
from pathlib import Path

processes = {}
for path in Path("/proc").iterdir():
    if not path.name.isdecimal():
        continue
    try:
        argv = (path / "cmdline").read_bytes().split(b"\\0")
        fields = dict(line.split(":", 1) for line in (path / "status").read_text().splitlines()
                      if ":" in line)
    except (FileNotFoundError, ProcessLookupError):
        continue
    processes[path.name] = [fields, argv[1:3] == [b"-m", b"mediaguard.aio_web"]]
print(json.dumps(processes))
"""


def verify_process_tree(processes: dict[str, Any], services: dict[str, Any],
                        root_start: bool) -> list[str]:
    if "1" not in processes:
        return ["procesboom: PID 1 ontbreekt"]
    children: dict[str, list[str]] = {}
    for pid, (fields, _web_launcher) in processes.items():
        if not fields.get("PPid", "").strip().isdecimal():
            return [f"procesboom: ongeldige of ontbrekende PPid bij PID {pid}"]
        children.setdefault(fields["PPid"].strip(), []).append(pid)
    web_launchers = [pid for pid in children.get("1", []) if processes[pid][1]]
    if len(web_launchers) != int(root_start):
        return ["procesboom: onverwacht aantal afzonderlijke webbewakers"]

    problems: list[str] = []
    seen: dict[str, bool] = {}
    pending = [("1", False)]
    while pending:
        pid, web = pending.pop()
        if pid in seen:
            return [f"procesboom: dubbele PID {pid}"]
        web = web or pid in web_launchers
        seen[pid] = web
        uid, gid = (WEB_ID, WEB_ID) if web else (APP_UID, APP_GID)
        problems += [f"procesboom PID {pid}: ongeldige of ontbrekende {field}"
                     for field in invalid_rights(processes[pid][0], uid, gid, root_start)]
        if web and processes[pid][0].get("Groups", "?").strip():
            problems.append(f"procesboom PID {pid}: web heeft groepen of de meting ontbreekt")
        pending.extend((child, web) for child in children.get(pid, []))
    for name, service in services.items():
        pid = str(service.get("pid"))
        if pid not in seen or seen[pid] != (root_start and name == "web"):
            problems.append(f"procesboom: dienst {name} ontbreekt of draait onder de verkeerde bewaker")
    return problems


def verify_web_isolation(name: str, pg: bool = False) -> None:
    private = ["/config/core/mediaguard.db", "/config/secrets/internal/token",
               *(PG_PRIVATE if pg else ())]
    docker("exec", "--user", f"{WEB_ID}:{WEB_ID}", name, "/opt/venv/bin/python", "-c", """\
import os, sys
from pathlib import Path

public = Path("/run/mediaguard/core-status.json")
if not os.access(public, os.R_OK) or os.access(public.parent, os.W_OK) or os.access(public, os.W_OK):
    raise SystemExit("web mag de openbare status alleen lezen")
for path in sys.argv[1:]:
    if os.access(path, os.R_OK):
        raise SystemExit(f"web kan private appdata lezen: {path}")
""", *private)


ISOLATION_PROBE = """\
import os, stat, sys
from pathlib import Path

eigen, vreemd = Path(sys.argv[1]), sys.argv[2:]
for pad in vreemd:
    if stat.S_ISSOCK(os.stat(pad).st_mode):
        # de PG-socket is bereikbaar (ontwerp §2.4); afgeschermd is hij door scram-sha-256
        import psycopg
        try:
            psycopg.connect(host=str(Path(pad).parent), dbname="mediaguard", user="mg_admin",
                            passfile="/nonexistent", password="", connect_timeout=5).close()
        except psycopg.OperationalError as exc:
            # alleen een geweigerde aanmelding of toegang bewijst iets (niet: niemand luistert)
            if any(t in str(exc) for t in ("password", "authentication", "Permission denied")):
                continue
            raise SystemExit(f"{pad}: {exc}")
        raise SystemExit(f"{eigen.name} kan PostgreSQL gebruiken zonder wachtwoord")
    try:
        Path(pad).open("rb").close()
    except PermissionError:
        continue
    raise SystemExit(f"{eigen.name} kan {pad} openen")
(eigen / "config.xml").open("rb").close()
proef = eigen / ".afschermproef"
proef.write_text("x")
proef.unlink()
"""

# Buiten de afscherming, als 568: alleen een eigen, niet-functioneel proefbestand in
# /config/encode aanmaken (nooit secrets.key), en de environ van een andere draaiende fork zoeken.
# Een ontbrekend doel gaf ENOENT en zou niets bewijzen: dan faalt de proef.
ISOLATION_RUN = """\
import os, subprocess, sys
from pathlib import Path

fork, ander, vreemd = sys.argv[1], sys.argv[2], sys.argv[3:]
proef = Path("/config/encode/.afschermproef-fork")
with open(proef, "x") as fh:
    fh.write("afschermproef")
try:
    def argumenten(pad):
        try:
            return pad.read_bytes().split(b"\\0")
        except OSError:  # proces net weg
            return []

    zoek = f"-data=/config/{ander}".encode()
    pids = [p.parent.name for p in Path("/proc").glob("[0-9]*/cmdline") if zoek in argumenten(p)]
    if not pids:
        sys.exit(f"geen draaiend proces van {ander} gevonden")
    doelen = [str(proef), *vreemd, f"/proc/{pids[0]}/environ"]
    # optioneel: de encodersleutel, en vanaf 1.4.0 een overgebleven SQLite van de encoder
    for sleutel in (Path("/config/encode/secrets.key"), Path("/config/encode/app.db")):
        if sleutel.exists():
            doelen.append(str(sleutel))
    for pad in doelen:
        if not os.path.exists(pad):
            sys.exit(f"{pad} ontbreekt, de proef bewijst niets")
    afscherm = [sys.executable, "-I", "-m", "mediaguard.aio_access", "/config", "/work", "/data"]
    proc = subprocess.run([*afscherm, fork, sys.executable, "-I", "-c", sys.stdin.read(),
                           f"/config/{fork}", *doelen], check=False)
finally:
    proef.unlink()
sys.exit(proc.returncode)
"""


def verify_fork_isolation(name: str, pg: bool = False) -> list[str]:
    """R2: een fork (zelfde afscherming als de bewaker hem geeft) opent alleen zijn eigen map:
    niet de encoder, de interne token, een andere fork, de logs of de environ van een andere
    fork. Vanaf 1.4.0 (``pg``) bestaat ``encode/app.db`` niet meer; dan ook niet de datamap,
    de tokenbestanden en passfiles van PostgreSQL, en geen verbinding zonder wachtwoord."""
    problems = []
    forks = [s for s in SERVICES if s.startswith(("sonarr-", "radarr-"))]
    for fork in forks:
        other = next(f for f in forks if f != fork)
        eigen = [*PG_PRIVATE, PG_SOCKET] if pg else ["/config/encode/app.db"]
        vreemd = [*eigen, "/config/secrets/internal/token",
                  f"/config/{other}/config.xml", "/config/logs/core.log"]
        out = subprocess.run(["docker", "exec", "-i", "--user", f"{APP_UID}:{APP_GID}", name,
                              "/opt/venv/bin/python", "-I", "-c", ISOLATION_RUN, fork, other,
                              *vreemd],
                             input=ISOLATION_PROBE, capture_output=True, text=True, check=False)
        if out.returncode:
            # laatste regel: de reden, niet een eventuele DeprecationWarning ervoor
            reden = (out.stderr or out.stdout).strip().splitlines() or [f"exit {out.returncode}"]
            problems.append(f"afscherming {fork}: {reden[-1]}")
    return problems


def service_snapshot(name: str) -> dict[str, Any]:
    output = docker("exec", "--user", f"{APP_UID}:{APP_GID}", name,
                    "cat", "/config/core/supervisor.json", check=False)
    return json.loads(output) if output else {}


def wait_until_ready(name: str, base: str, timeout: float) -> tuple[dict[str, Any], dict[str, Any]]:
    """Wacht op Docker-health 'healthy', health-endpoint en alle diensten 'running'."""
    deadline = time.monotonic() + timeout
    last = "nog niets"
    while time.monotonic() < deadline:
        state = docker("inspect", "-f", "{{.State.Status}} {{if .State.Health}}"
                       "{{.State.Health.Status}}{{end}}", name)
        if state.startswith(("exited", "dead")):
            raise RuntimeError(f"container gestopt: {state}")
        try:
            code, health, _ = http(f"{base}/api/v1/health")
        except OSError as exc:
            code, health = 0, str(exc)
        snap = service_snapshot(name) if state.endswith(" healthy") and code == 200 else {}
        services = verify_services(snap)
        last = f"docker={state} health={code} diensten={services or 'ok'}"
        if not services:
            return (health if isinstance(health, dict) else {}), snap
        time.sleep(5)
    raise RuntimeError(f"niet klaar binnen {int(timeout)} s: {last}")


def check_api(base: str, fixture: dict[str, Any], version: str,
              expected: list[str]) -> list[str]:
    """Oude database in gebruik, oude beheerder kan inloggen, versie en migraties kloppen."""
    problems: list[str] = []
    _, setup, _ = http(f"{base}/api/v1/auth/setup-status")
    if not isinstance(setup, dict) or setup.get("needs_setup") is not False:
        problems.append(f"core vraagt om installatie: oude database niet gebruikt ({setup})")
    code, login, cookies = http(f"{base}/api/v1/auth/login",
                                {"username": fixture["user"], "password": fixture["password"]})
    if code != 200:
        problems.append(f"inloggen met de oude beheerder mislukt: {code} {login}")
        return problems
    cookie = "; ".join(c.split(";", 1)[0] for c in cookies)
    code, info, _ = http(f"{base}/api/v1/admin/version", headers={"Cookie": cookie})
    if code != 200 or not isinstance(info, dict):
        problems.append(f"/admin/version: {code} {info}")
        return problems
    if info.get("version") != version:
        problems.append(f"/admin/version meldt {info.get('version')}")
    # als verzameling met aantal: PostgreSQL sorteert met zijn eigen collatie
    if sorted(info.get("schema_versions") or []) != sorted(expected):
        problems.append("schemaversies wijken af van het release-manifest: "
                        f"{info.get('schema_versions')}")
    # het image moet het manifest van deze release meedragen (MG_RELEASE_MANIFEST)
    bundled = info.get("manifest") if isinstance(info.get("manifest"), dict) else {}
    if not info.get("manifest_found") or bundled.get("version") != version:
        problems.append("release-manifest in het image ontbreekt of hoort bij versie "
                        f"{bundled.get('version')}")
    return problems


def container_logs(name: str) -> str:
    out = subprocess.run(["docker", "logs", name], capture_output=True, text=True, check=False)
    return out.stdout + out.stderr


def pg_info(name: str) -> dict[str, Any]:
    """``upgradebewijs.py pg-info`` in de draaiende container (als 568): tokenbestanden,
    SQLite-identiteit en ``core.pg_meta``."""
    info: dict[str, Any] = json.loads(docker(
        "exec", "--user", f"{APP_UID}:{APP_GID}", name, "/opt/venv/bin/python",
        "/s/upgradebewijs.py", "pg-info", "--config", "/config"))
    return info


def verify_pg_start(info: dict[str, Any], logs: str,
                    eerste: dict[str, Any] | None = None) -> list[str]:
    """Vanaf 1.4.0: de app draait op PostgreSQL met een geldig omzettingstoken (ONTWERP-PG
    §3.5: beide bestanden, ``core.pg_meta`` klaar met hetzelfde database_id, geen export), er
    is precies één keer omgezet, en na een herstart (``eerste``) zijn de tokenbestanden gelijk."""
    ub = upgradebewijs()
    f_tok, token = ub.token_controle(info, export=False)
    problems = [f"omzettingstoken: {f}" for f in f_tok]
    meta = info.get("meta") or {}
    if not meta.get("klaar") or meta.get("database_id") != token.get("database_id"):
        problems.append(f"core.pg_meta past niet bij het token ({info.get('fout') or meta})")
    n = logs.count(ub.OMZETTING_BEGINT)
    if n != 1:
        problems.append(f"omzetting naar PostgreSQL {n}x begonnen, verwacht precies 1x")
    if eerste is not None and (info.get("hoofd"), info.get("kopie")) != (eerste.get("hoofd"),
                                                                          eerste.get("kopie")):
        problems.append("tokenbestanden veranderd bij de herstart")
    return problems


def set_fixture_owner(image: str, path: Path, uid: int, gid: int) -> None:
    if os.geteuid() == 0:
        for entry in (path, *path.rglob("*")):
            os.chown(entry, uid, gid, follow_symlinks=False)
    else:
        docker("run", "--rm", "--network", "none", "--user", "0:0", "--entrypoint", "chown",
               "-v", f"{path}:/proef", image, "-hR", f"{uid}:{gid}", "/proef")


def run(args: argparse.Namespace, root_start: bool) -> tuple[list[str], str]:
    label = "rootstart" if root_start else "vaste gebruiker"
    manifest = json.loads(Path(args.manifest).read_text("utf-8"))
    expected = manifest["schema_versions"]["core"]
    pg = is_pg(args.version)
    # op PostgreSQL noemt /admin/version ook de PG-migraties (pg_known_versions)
    api_expected = [*expected, *pg_schema_versions()] if pg else expected
    sql, fixture = pick_fixture(Path(args.fixtures), args.version)
    pending = [v for v in expected if v not in fixture["schema_versions"]]
    print(f"{label}, fixture: {sql.name} (schema {len(fixture['schema_versions'])} migraties, release "
          f"{len(expected)}); te migreren: {', '.join(pending) or 'geen'}", flush=True)
    tmp = Path(tempfile.mkdtemp(prefix="mg-aio-smoke-"))
    testdata = tmp / "testdata"
    config, work, data = testdata / "config", testdata / "work", testdata / "data"
    cidfile = tmp / "container-id"
    for d in (config, work, data / "media", data / "downloads"):
        d.mkdir(parents=True, exist_ok=True)
    restore(sql, config / "core" / "mediaguard.db")
    voor, problems = measure(config, fixture)
    sqlite_voor = upgradebewijs().sqlite_ident(config) if pg else {}
    pg_meting: dict[str, Any] | None = None
    # het upgradebewijs (pg-info, meet-pg) draait in de container zelf, alleen lezend gekoppeld
    scripts = ["-v", f"{ROOT / 'scripts'}:/s:ro"] if pg else []
    name = f"mg-aio-smoke-{os.getpid()}-{'root' if root_start else 'apps'}"
    loopback = socket.inet_ntoa(socket.INADDR_LOOPBACK.to_bytes(4, "big"))
    base = f"http://{loopback}:{args.port}"
    testnet = os.environ.get("MG_TEST_NETWORK")
    netwerk = ["--network", testnet] if testnet else ["-p", f"{loopback}:{args.port}:30080"]
    user = [] if root_start else ["--user", f"{APP_UID}:{APP_GID}"]
    snapshot_text, log_text = "", ""
    container_id = None
    exit_code = None
    try:
        set_fixture_owner(args.image, testdata, APP_UID, APP_GID)
        try:
            docker("run", "-d", "--name", name, "--cidfile", str(cidfile), *user, *netwerk,
                   "-e", "TZ=UTC", "-e", f"MG_HOST={loopback}",
                   "-v", f"{config}:/config", "-v", f"{work}:/work", "-v", f"{data}:/data",
                   *scripts, args.image)
        finally:
            # Docker schrijft de ID bij aanmaak, ook als de daaropvolgende start mislukt.
            with contextlib.suppress(FileNotFoundError):
                created = cidfile.read_text(encoding="ascii").strip()
                if re.fullmatch(r"[0-9a-f]{64}", created):
                    container_id = created
        if container_id is None:
            raise RuntimeError("docker run gaf geen geldige container-ID")
        if testnet:
            base = upgradebewijs().testnet_url(container_id, testnet)
        health, snapshot = wait_until_ready(container_id, base, args.timeout)
        processes = json.loads(docker("exec", container_id, "/opt/venv/bin/python", "-c",
                                      PROC_SNAPSHOT))
        problems += verify_process_tree(processes, snapshot["services"], root_start)
        problems += verify_healthcheck(container_id, root_start)
        problems += verify_fork_isolation(container_id, pg)
        if root_start:
            verify_web_isolation(container_id, pg)
        if health.get("version") != args.version:
            problems.append(f"health meldt versie {health.get('version')}, verwacht "
                            f"{args.version}")
        problems += check_api(base, fixture, args.version, api_expected)
        if pg:
            eerste = pg_info(container_id)
            problems += verify_pg_start(eerste, container_logs(container_id))
            # herstart: geen nieuwe omzetting, zelfde token, en daarna de live stand meten
            docker("stop", "-t", str(args.stop_timeout), container_id)
            code = docker("inspect", "-f", "{{.State.ExitCode}}", container_id)
            if code != "0":
                problems.append(f"geen nette stop vóór de herstart (exitcode {code})")
            docker("start", container_id)
            if testnet:
                base = upgradebewijs().testnet_url(container_id, testnet)
            health, _snap = wait_until_ready(container_id, base, args.timeout)
            if health.get("version") != args.version:
                problems.append(f"na herstart: health meldt versie {health.get('version')}")
            problems += [f"na herstart: {p}"
                         for p in check_api(base, fixture, args.version, api_expected)]
            problems += [f"na herstart: {p}" for p in verify_pg_start(
                pg_info(container_id), container_logs(container_id), eerste)]
            pg_meting = json.loads(docker(
                "exec", "--user", f"{APP_UID}:{APP_GID}", container_id, "/opt/venv/bin/python",
                "/s/upgradebewijs.py", "meet-pg", "--config", "/config"))
    except (RuntimeError, OSError, ValueError, TypeError, KeyError) as exc:
        problems.append(str(exc))
    finally:
        if container_id is not None:
            with contextlib.suppress(RuntimeError, OSError, ValueError):
                snapshot_text = json.dumps(service_snapshot(container_id), indent=2)
            subprocess.run(["docker", "stop", "-t", str(args.stop_timeout), container_id],
                           capture_output=True, check=False)
            exit_code = docker("inspect", "-f", "{{.State.ExitCode}}", container_id, check=False)
            logs = subprocess.run(["docker", "logs", "--tail", "200", container_id],
                                  capture_output=True, text=True, check=False)
            log_text = logs.stdout + logs.stderr
            docker("rm", "-f", container_id, check=False)
        if os.geteuid() != 0:
            set_fixture_owner(args.image, testdata, os.getuid(), os.getgid())
    if exit_code is not None and exit_code != "0":
        problems.append(f"geen nette stop binnen {args.stop_timeout} s (exitcode {exit_code})")
    if not pg:
        problems += verify_db(config / "core" / "mediaguard.db", fixture, expected)
    elif pg_meting is None:
        problems.append("geen meting van PostgreSQL (zie de fout hierboven)")
    else:
        problems += verify_pg_db(pg_meting, fixture, config, sqlite_voor)
    try:
        if pg and pg_meting is None:
            raise RuntimeError("geen meting van PostgreSQL")
        lost, report = compare(config, voor, Path(args.exceptions),
                               f"Per tabel: fixture {fixture['version']} → {args.version}"
                               + (" (PostgreSQL na herstart)" if pg else ""),
                               (fixture["version"], args.version), pg_meting)
    except (OSError, sqlite3.DatabaseError, KeyError, RuntimeError) as exc:
        lost, report = [f"per tabel: meting na de stop mislukt ({exc})"], ""
    problems += lost
    if problems:
        print("---- supervisor.json ----\n" + snapshot_text, flush=True)
        print("---- docker logs (laatste 200 regels) ----", flush=True)
        print(log_text, flush=True)
    if not args.keep:
        shutil.rmtree(tmp, ignore_errors=True)
    return [f"{label}: {problem}" for problem in problems], report


def probleempagina(base: str, message: str) -> bool:
    """De probleempagina van de bewaker (503, HTML met ``message``) op health én de web-UI."""
    for path in ("/api/v1/health", "/login"):
        code, body, _ = http(f"{base}{path}")
        if code != 503 or not isinstance(body, str) or message not in html.unescape(body):
            return False
    return True


def pg_message() -> str:
    spec = importlib.util.spec_from_file_location(
        "mg_schema", ROOT / "apps" / "core" / "mediaguard" / "schema.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.PG_MESSAGE


#: 1.4.x met alleen het hoofdbestand van het token en geen cluster (gemeten op 1.4.1): de
#: schemavoorcontrole weigert vóór PostgreSQL (``preupdate.check_pg``), de bewaker maakt geen
#: cluster en start geen dienst, en toont zijn algemene probleempagina (``aio.problem_page``)
PG_GEEN_OMZETTING = "MediaGuard kan nog niet starten"
PG_GEEN_OMZETTING_LOG = "omzetting naar 1.4.0: tokenbestand ontbreekt; alleen-lezen"

FORKS_RUNNING = """\
import sys
from pathlib import Path

zoek = [f"-data=/config/{f}".encode() for f in sys.argv[1:]]
for p in Path("/proc").glob("[0-9]*/cmdline"):
    try:
        argv = p.read_bytes()
    except OSError:
        continue
    for z in zoek:
        if z in argv:
            print(z.decode())
"""


def forks_running(name: str) -> list[str]:
    forks = [s for s in SERVICES if s.startswith(("sonarr-", "radarr-"))]
    out = docker("exec", name, "/opt/venv/bin/python", "-I", "-c", FORKS_RUNNING, *forks)
    return [f"fork draait ondanks de probleempagina: {r}" for r in sorted(set(out.split()))]


PG_SPOREN = ("core/postgres", "secrets/core/pg-admin", "secrets/core/pg-core",
             "secrets/encode/pg", "secrets/hookguard/pg")


def verify_geen_pg_cluster(config: Path) -> list[str]:
    """Een geweigerde omzetting maakt geen cluster en geen PG-wachtwoordbestand aan."""
    return [f"er is toch PostgreSQL aangemaakt: {spoor}" for spoor in PG_SPOREN
            if (config / spoor).exists()]


def run_pg(args: argparse.Namespace) -> list[str]:
    """Punt 6: rootstart met alleen het hoofdbestand van het omzettingstoken (geen export).
    Tot 1.4.0: 1.3.8 wacht alleen-lezen. Vanaf 1.4.0: de schemavoorcontrole weigert (token
    onvolledig), de probleempagina blijft staan; niets gewist, de forks starten niet."""
    pg = is_pg(args.version)
    sql, _fixture = pick_fixture(Path(args.fixtures), args.version)
    message = PG_GEEN_OMZETTING if pg else pg_message()
    tmp = Path(tempfile.mkdtemp(prefix="mg-aio-smoke-pg-"))
    testdata = tmp / "testdata"
    config, work, data = testdata / "config", testdata / "work", testdata / "data"
    for d in (config, work, data / "media", data / "downloads"):
        d.mkdir(parents=True, exist_ok=True)
    db = config / "core" / "mediaguard.db"
    restore(sql, db)
    with contextlib.closing(sqlite3.connect(db)) as conn:  # zoals op de NAS: WAL
        conn.execute("PRAGMA journal_mode=WAL")
    token = config / "core" / "pg-status.json"
    token.write_text(json.dumps({
        "formaat": 1, "database_id": "00000000-0000-4000-8000-000000000001",
        "omgezet_op": "2026-12-03T00:00:00Z", "omgezet_door": "1.4.0", "sqlite": {},
        "export": None}), encoding="utf-8")
    token_voor = token.read_bytes()
    def identity() -> tuple:
        info = db.stat()  # de identiteit die 1.4.0 vergelijkt (ONTWERP-PG §3.3)
        return (db.read_bytes(), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
                sorted(p.name for p in db.parent.iterdir() if p.name.startswith(db.name)))

    voor = identity()
    name = f"mg-aio-smoke-{os.getpid()}-pg"
    loopback = socket.inet_ntoa(socket.INADDR_LOOPBACK.to_bytes(4, "big"))
    base = f"http://{loopback}:{args.port}"
    testnet = os.environ.get("MG_TEST_NETWORK")
    netwerk = ["--network", testnet] if testnet else ["-p", f"{loopback}:{args.port}:30080"]
    problems: list[str] = []
    container_id, log_text = None, ""
    try:
        set_fixture_owner(args.image, testdata, APP_UID, APP_GID)
        container_id = docker("run", "-d", "--name", name, *netwerk, "-e", "TZ=UTC",
                              "-e", f"MG_HOST={loopback}", "-v", f"{config}:/config",
                              "-v", f"{work}:/work", "-v", f"{data}:/data", args.image)
        if testnet:
            base = upgradebewijs().testnet_url(container_id, testnet)
        deadline, last = time.monotonic() + args.timeout, "nog niets"
        health = page = None
        while time.monotonic() < deadline:
            if docker("inspect", "-f", "{{.State.Status}}", container_id).startswith(
                    ("exited", "dead")):
                raise RuntimeError("container gestopt")
            with contextlib.suppress(OSError):
                if pg and probleempagina(base, message):
                    break
                code, body, _ = http(f"{base}/api/v1/health")
                with contextlib.suppress(ValueError):
                    health = json.loads(body) if code == 503 and isinstance(body, str) else None
                last = f"health={code}"
                if not pg and health and health.get("message") == message:
                    _, page, _ = http(f"{base}/login")
                    if isinstance(page, str) and message in page:
                        break
            time.sleep(5)
        else:
            raise RuntimeError(f"geen PG-melding binnen {int(args.timeout)} s: {last}")
        if pg:
            if PG_GEEN_OMZETTING_LOG not in container_logs(container_id):
                problems.append(f"de reden '{PG_GEEN_OMZETTING_LOG}' staat niet in het log")
            # ook na een volgende bewakingsronde (elke 30 s): nog steeds gestopt, niets gestart
            problems += forks_running(container_id)
            time.sleep(35)
            if not probleempagina(base, message):
                problems.append("de probleempagina verdween na een bewakingsronde")
            problems += forks_running(container_id)
        elif (health or {}).get("reason_code") != "schema_nieuwer":
            problems.append(f"reason_code {(health or {}).get('reason_code')}")
    except (RuntimeError, OSError, ValueError, TypeError, KeyError) as exc:
        problems.append(str(exc))
    finally:
        if container_id is not None:
            subprocess.run(["docker", "stop", "-t", str(args.stop_timeout), container_id],
                           capture_output=True, check=False)
            logs = subprocess.run(["docker", "logs", "--tail", "200", container_id],
                                  capture_output=True, text=True, check=False)
            log_text = logs.stdout + logs.stderr
            docker("rm", "-f", container_id, check=False)
        if os.geteuid() != 0:
            set_fixture_owner(args.image, testdata, os.getuid(), os.getgid())
    if pg:
        problems += verify_geen_pg_cluster(config)
    na = identity()
    if na != voor:
        problems.append("mediaguard.db of haar hulpbestanden zijn veranderd met een "
                        f"omzettingstoken: {voor[5]} -> {na[5]}")
    if token.read_bytes() != token_voor:
        problems.append("het omzettingstoken is veranderd")
    if problems:
        print("---- docker logs pg (laatste 200 regels) ----\n" + log_text, flush=True)
    if not args.keep:
        shutil.rmtree(tmp, ignore_errors=True)
    return [f"omzettingstoken: {problem}" for problem in problems]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    p.add_argument("--image", required=True)
    p.add_argument("--version", required=True)
    p.add_argument("--manifest", default=str(ROOT / "deploy" / "release-manifest.json"))
    p.add_argument("--fixtures", default=str(ROOT / "tests" / "fixtures" / "aio"))
    p.add_argument("--exceptions", help="uitzonderingen voor de vergelijking per tabel",
                   default=str(ROOT / "tests" / "fixtures" / "aio"
                               / "upgradebewijs-uitzonderingen.json"))
    p.add_argument("--port", type=int, default=30080)
    p.add_argument("--timeout", type=float, default=600)
    p.add_argument("--stop-timeout", type=int, default=90)
    p.add_argument("--keep", action="store_true", help="tijdelijke mappen laten staan")
    args = p.parse_args(argv)
    results = [run(args, root_start) for root_start in (True, False)]
    problems = [problem for errors, _report in results for problem in errors]
    problems += run_pg(args)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    lines = [f"## AIO-rooktest {args.version}", ""]
    lines += [f"- ❌ {p}" for p in problems] or [
        ("- ✅ rootstart en vaste gebruiker: diensten, procesrechten, healthcheck, afscherming "
         "van de forks, versie, inloggen, migratie, nette stop en per tabel niets verloren; "
         + ("op PostgreSQL: omzettingstoken, herstart zonder nieuwe omzetting, SQLite-bron "
            "byte-gelijk; onvolledig token zonder cluster: probleempagina, forks gestopt"
            if is_pg(args.version) else "met omzettingstoken alleen-lezen"))
    ]
    for label, (_errors, report) in zip(("Rootstart", "Vaste gebruiker"), results, strict=True):
        lines += ["", f"### {label}", "", report]
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    print("\n".join(lines), flush=True)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())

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
   na de stop byte-gelijk.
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
            title: str, versies: tuple[str, str] | None = None) -> tuple[list[str], str]:
    """Meting na de stop tegen de meting van vóór: (problemen, rapport per tabel)."""
    ub = upgradebewijs()
    uitz = json.loads(exceptions.read_text("utf-8")) if exceptions.is_file() else {}
    fouten, toegepast, overzicht = ub.vergelijk(voor, ub.meet(config), uitz, versies=versies)
    return [f"per tabel: {f}" for f in fouten], ub.rapport(title, fouten, toegepast, overzicht)


def version_tuple(text: str) -> tuple[int, ...]:
    parts = []
    for part in text.split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        parts.append(int(digits or 0))
    return tuple(parts)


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


def verify_web_isolation(name: str) -> None:
    docker("exec", "--user", f"{WEB_ID}:{WEB_ID}", name, "/opt/venv/bin/python", "-c", """\
import os
from pathlib import Path

public = Path("/run/mediaguard/core-status.json")
if not os.access(public, os.R_OK) or os.access(public.parent, os.W_OK) or os.access(public, os.W_OK):
    raise SystemExit("web mag de openbare status alleen lezen")
for path in ("/config/core/mediaguard.db", "/config/secrets/internal/token"):
    if os.access(path, os.R_OK):
        raise SystemExit("web kan private appdata lezen")
""")


ISOLATION_PROBE = """\
import sys
from pathlib import Path

eigen, vreemd = Path(sys.argv[1]), sys.argv[2:]
for pad in vreemd:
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
    sleutel = Path("/config/encode/secrets.key")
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


def verify_fork_isolation(name: str) -> list[str]:
    """R2: een fork (zelfde afscherming als de bewaker hem geeft) opent alleen zijn eigen map:
    niet de encoder, de interne token, een andere fork, de logs of de environ van een andere
    fork."""
    problems = []
    forks = [s for s in SERVICES if s.startswith(("sonarr-", "radarr-"))]
    for fork in forks:
        other = next(f for f in forks if f != fork)
        vreemd = ["/config/encode/app.db", "/config/secrets/internal/token",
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
    if info.get("schema_versions") != expected:
        problems.append("schemaversies wijken af van het release-manifest: "
                        f"{info.get('schema_versions')}")
    # het image moet het manifest van deze release meedragen (MG_RELEASE_MANIFEST)
    bundled = info.get("manifest") if isinstance(info.get("manifest"), dict) else {}
    if not info.get("manifest_found") or bundled.get("version") != version:
        problems.append("release-manifest in het image ontbreekt of hoort bij versie "
                        f"{bundled.get('version')}")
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
                   "-v", f"{config}:/config", "-v", f"{work}:/work", "-v", f"{data}:/data", args.image)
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
        problems += verify_fork_isolation(container_id)
        if root_start:
            verify_web_isolation(container_id)
        if health.get("version") != args.version:
            problems.append(f"health meldt versie {health.get('version')}, verwacht "
                            f"{args.version}")
        problems += check_api(base, fixture, args.version, expected)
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
    problems += verify_db(config / "core" / "mediaguard.db", fixture, expected)
    try:
        lost, report = compare(config, voor, Path(args.exceptions),
                               f"Per tabel: fixture {fixture['version']} → {args.version}",
                               (fixture["version"], args.version))
    except (OSError, sqlite3.DatabaseError, KeyError) as exc:
        lost, report = [f"per tabel: meting na de stop mislukt ({exc})"], ""
    problems += lost
    if problems:
        print("---- supervisor.json ----\n" + snapshot_text, flush=True)
        print("---- docker logs (laatste 200 regels) ----", flush=True)
        print(log_text, flush=True)
    if not args.keep:
        shutil.rmtree(tmp, ignore_errors=True)
    return [f"{label}: {problem}" for problem in problems], report


def pg_message() -> str:
    spec = importlib.util.spec_from_file_location(
        "mg_schema", ROOT / "apps" / "core" / "mediaguard" / "schema.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.PG_MESSAGE


def run_pg(args: argparse.Namespace) -> list[str]:
    """Punt 6: rootstart met alleen het hoofdbestand van het omzettingstoken (geen export)."""
    sql, _fixture = pick_fixture(Path(args.fixtures), args.version)
    message = pg_message()
    tmp = Path(tempfile.mkdtemp(prefix="mg-aio-smoke-pg-"))
    testdata = tmp / "testdata"
    config, work, data = testdata / "config", testdata / "work", testdata / "data"
    for d in (config, work, data / "media", data / "downloads"):
        d.mkdir(parents=True, exist_ok=True)
    db = config / "core" / "mediaguard.db"
    restore(sql, db)
    with contextlib.closing(sqlite3.connect(db)) as conn:  # zoals op de NAS: WAL
        conn.execute("PRAGMA journal_mode=WAL")
    (config / "core" / "pg-status.json").write_text(json.dumps({
        "formaat": 1, "database_id": "00000000-0000-4000-8000-000000000001",
        "omgezet_op": "2026-12-03T00:00:00Z", "omgezet_door": "1.4.0", "sqlite": {},
        "export": None}), encoding="utf-8")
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
                code, body, _ = http(f"{base}/api/v1/health")
                health = json.loads(body) if code == 503 and isinstance(body, str) else None
                last = f"health={code}"
                if health and health.get("message") == message:
                    _, page, _ = http(f"{base}/login")
                    if isinstance(page, str) and message in page:
                        break
            time.sleep(5)
        else:
            raise RuntimeError(f"geen PG-melding binnen {int(args.timeout)} s: {last}")
        if health.get("reason_code") != "schema_nieuwer":
            problems.append(f"reason_code {health.get('reason_code')}")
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
    na = identity()
    if na != voor:
        problems.append("mediaguard.db of haar hulpbestanden zijn veranderd met een "
                        f"omzettingstoken: {voor[5]} -> {na[5]}")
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
         "met omzettingstoken alleen-lezen")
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

"""Alles-in-één-start (image ``ghcr.io/lvos04/mediaguard-core:<versie>-aio``): één container
voor TrueNAS' gewone *Custom App*-formulier, zonder YAML, volumes of init-container.

De bewaker is PID 1 in de container en doet:

1. mappen en sleutels aanmaken (``mediaguard.bootstrap``). Een fout hier is NOOIT fataal:
   de app start toch en de UI meldt wat er aan rechten ontbreekt;
2. als root gestart: rechten afgeven aan de app-gebruiker (standaard 568 ``apps``), plus de
   groepen van ``/dev/dri`` als die er is (GPU);
3. de onderdelen starten en bewaken: core, recovery, AV1-encoder, vier Sonarr/Radarr-forks
   en de web-UI. Valt er één weg (bv. na *Herstarten* in Sonarr), dan start hij opnieuw.

Alleen drie mappen in de container zijn van belang: ``/config`` (appdata), ``/work``
(AV1-werkmap en quarantaine) en ``/data`` (media + downloads).
"""

from __future__ import annotations

import base64
import contextlib
import errno
import json
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from mediaguard import bootstrap, event_keys, schema
from mediaguard.aio_healthcheck import CORE_PORT, HEALTH_FILE, app_identity, restrict_process
from mediaguard.aio_web import WebLauncher, WebProcess

INTERNAL_HOST = "127.0.0.1"
RECOVERY_PORT = 38101
ENCODER_PORT = 38000
# hookwacht tussen de forks en core: houdt de noodstop vast terwijl core herstart
HOOKGUARD_PORT = 38102
# PostgreSQL draait ook in herstelmodus (ontwerp MG-140 §2.3)
RECOVERY_SERVICES = frozenset({"postgres", "core", "web", "hookguard"})
# Diensten waarvan een gemiste levenscontrole niet telt zolang PostgreSQL ongezond is (§2.3);
# alleen als de kern op PostgreSQL draait (core_uses_pg, vanaf S5)
DB_DEPENDENT = frozenset({"core", "recovery", "encode"})
# gezet door pg_fase: de kern draait op PostgreSQL (omzettingstoken in orde)
PG_FLAG = "MG_AIO_PG"
# Marge tussen de time-out van de fork en die van de hookwacht: genoeg voor het tijdbudget van
# de PostgreSQL-controle (hookguard.PG_BUDGET_S = 0,3 s) plus reserve, en voor de drie
# SQLite-leespogingen van 0,15 s.
HOOK_MARGIN_MS = 500
HOOK_PG_RESERVE_MS = 150
# Sonarr/Radarr sluiten bij SIGTERM hun database; daarna pas SIGKILL
FORK_STOP_GRACE = 15.0
# core/recovery: zo lang na de start (tot het eerste goede antwoord) geldt traag opstartwerk
# niet als vastlopen (verslag 2026-12-01: kill -9 tijdens schemaherstel en eerste scans)
STARTUP_LIMIT = 900.0
# de web-server draait als eigen gebruiker zonder toegang tot /config (sleutels, database)
# en zonder de groepen van de app-gebruiker; standaard 'nobody'
WEB_UID = 65534
# beperkte supervisorstatus (alleen core: staat, migratie, uitleg herstartlus) voor de
# web-server, buiten /config in een map van de app-gebruiker die web alleen kan lezen
WEB_STATE = "/run/mediaguard/core-status.json"
WEB_KEY_FILE = Path("secrets/web/server-actions.key")

# (instantie, soort, standaardpoort). Afwijkend van 8989/7878 zodat ze naast een bestaande
# Sonarr/Radarr kunnen draaien, ook met 'Host Network'.
FORKS = (
    ("sonarr-series", "sonarr", 38989),
    ("sonarr-anime", "sonarr", 38990),
    ("radarr-films", "radarr", 37878),
    ("radarr-animefilms", "radarr", 37879),
)


# .NET-geheugen voor de vier Sonarr/Radarr-processen (gemeten: ±25 % minder RSS, minder
# opstart-CPU). Globalization-invariant NIET: Radarr crasht daarop. De harde grens is ruim
# (1 GB) en dient alleen als vangnet tegen een op hol geslagen proces.
DOTNET_ENV = {
    "DOTNET_gcServer": "0",
    "DOTNET_gcConcurrent": "0",
    "DOTNET_GCgen0size": "0x400000",
    "DOTNET_GCConserveMemory": "7",
    "DOTNET_TieredPGO": "0",
    "DOTNET_GCHeapHardLimit": "0x40000000",
    "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
}


@dataclass
class Spec:
    name: str
    argv: list[str]
    env: dict[str, str]
    cwd: str = "/"
    # eigen poort; met ``ready_wait`` > 0 wacht de supervisor daarop voor hij verder gaat
    port: int | None = None
    ready_wait: float = 0.0
    # vóór de start op deze poorten wachten (hooguit ``wait_for_timeout`` s samen)
    wait_for: list[int] = field(default_factory=list)
    wait_for_timeout: float = 0.0
    # levenscontrole: URL die binnen 5 s moet antwoorden (< 500); None = alleen procescheck
    health: str | None = None
    # eerste zoveel seconden na de start niet controleren (migraties, opwarmen)
    grace: float = 120.0
    # stopvolgorde: laag eerst (web → forks → encoder → recovery → core)
    stop_rank: int = 5
    # mag bij het stoppen lang afronden (de encoder zet lopende jobs terug); de andere
    # diensten krijgen per rang hooguit FAST_STOP_WAIT voordat de volgende rang aan de beurt is
    slow_stop: bool = False
    restarts: int = 0
    proc: subprocess.Popen[bytes] | WebProcess | None = field(default=None, repr=False)
    started_at: float = 0.0
    next_start: float = 0.0
    fails: int = 0
    last_exit: int | None = None
    hang_restarts: int = 0
    # levenscontrole per dienst: wachttijd per probe en aantal missers vóór herstart
    probe_timeout: float = 5.0
    max_fails: int | None = None
    # de dienst start zware kindprocessen (ffmpeg): zolang die rekenen is hij niet "vast",
    # ook als zijn HTTP-antwoord onder volle belasting traag is
    busy_aware: bool = False
    child_cpu: int = -1
    busy_skips: int = 0
    # Opstartwerk (schemaherstel, eerste sync, scans): tot het eerste goede antwoord en hooguit
    # zoveel seconden na de start telt een misser niet; status "starting" i.p.v. een kill
    startup_limit: float = 0.0
    ready: bool = False
    starting_misses: int = 0
    # Python-dienst met faulthandler op SIGUSR1: bij elke misser een stackdump in het log
    stack_dump: bool = False
    # core/recovery: nooit herstarten zolang het proces de database migreert
    migration_guard: bool = False
    migrating: dict | None = field(default=None, repr=False)
    # herstarts (wandklok) voor 'herstart steeds opnieuw' + uitleg van een herstartlus
    restart_times: list[float] = field(default_factory=list, repr=False)
    total_restarts: int = 0
    loop_nl: str = ""
    recent: deque = field(default_factory=lambda: deque(maxlen=40), repr=False)
    # eigen (uid, gid) i.p.v. de app-gebruiker, zonder extra groepen (alleen als root gestart)
    user: tuple[int, int] | None = None
    # De AIO geeft alleen kern en recovery toegang tot de eigen geheime opslag.
    restricted_roots: tuple[Path, Path, Path] | None = None
    # bestand dat bij een geplande stop (update/herstart) vóór SIGTERM wordt geschreven: de
    # encoder telt een daardoor afgebroken encode dan niet als herstartlus (verbeterpunt 30)
    planned_stop_marker: str | None = None
    # stopsignaal; PostgreSQL krijgt SIGINT (fast shutdown) in plaats van SIGTERM (smart)
    stop_signal: int = signal.SIGTERM
    # eigen levenscontrole i.p.v. een URL (PostgreSQL: SELECT 1), met de probe-time-out
    check: Callable[[float], bool] | None = field(default=None, repr=False)
    # vóór elke start (rechten, initdb, configuratie); een fout stelt de start 30 s uit.
    # Krijgt het stopsignaal van de bewaker mee; in de hoofdlus draait ze in een eigen draad.
    before_start: Callable[[threading.Event], list[str]] | None = field(default=None, repr=False)
    start_error: str = ""
    preparing: bool = False
    # PostgreSQL ongezond: een gemiste levenscontrole telt niet als vastloper
    waiting_db: bool = False

    def start_command(self) -> list[str]:
        """Hetzelfde afgeschermde commando voor de gewone bewaker en de webbewaker."""
        if self.restricted_roots is None:
            return self.argv
        return [sys.executable, "-I", str(Path(__file__).with_name("aio_access.py")),
                *map(str, self.restricted_roots), self.name, *self.argv]


# Standaardstoptijd van Docker/TrueNAS (10 s; een TrueNAS Custom App heeft geen veld om die te
# verlengen) min een marge, zodat de supervisor zelf klaar is vóór Docker hard stopt. Wie in
# Compose/YAML ``stop_grace_period`` verlengt, zet MG_STOP_TIMEOUT op dezelfde waarde; de
# encoder krijgt dan meer tijd om lopende jobs terug te zetten.
STOP_GRACE_DEFAULT = 10
STOP_MARGIN = 5.0  # bij korte stoptijden kleiner: hooguit 10 % van de stoptijd
DEFAULT_STOP_BUDGET = STOP_GRACE_DEFAULT - min(STOP_MARGIN, STOP_GRACE_DEFAULT / 10)
# Tijdlijn naast de stopvolgorde per rang: snelle diensten wachten per rang hooguit
# FAST_STOP_WAIT; alle app-diensten (ook recovery en core) krijgen hun stopsignaal uiterlijk op
# LATE_SIGTERM_AT, ook als de encoder nog afrondt (hij houdt daarna de rest van het budget).
# PostgreSQL (DB_STOP_RANK) krijgt uiterlijk PG_STOP_RESERVE vóór het einde van het budget
# SIGINT: fast shutdown met schoon checkpoint (nooit -m immediate). Bij 10 s: ±3,5 s.
FAST_STOP_WAIT = 2.0
LATE_SIGTERM_AT = 6.0
PG_STOP_RESERVE = 5.5
DB_STOP_RANK = 10


def stop_budget(env: dict[str, str]) -> float:
    grace = _env_int(env, "MG_STOP_TIMEOUT", STOP_GRACE_DEFAULT)
    return float(max(5.0, min(3600.0, grace - min(STOP_MARGIN, grace / 10))))


def _env_int(env: dict[str, str], name: str, default: int) -> int:
    try:
        return int(env.get(name, "") or default)
    except ValueError:
        return default


def _read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def detect_lan_ip() -> str:
    """LAN-adres van de TrueNAS-host (met 'Host Network'): het adres waarlangs het verkeer
    naar buiten gaat. Er wordt niets verstuurd (UDP-connect zet alleen de route). Docker-
    bridgeadressen (172.16.0.0/12) tellen niet: die zijn van buitenaf onbereikbaar."""
    import ipaddress
    import socket

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
    except OSError:
        return ""
    addr = ipaddress.ip_address(ip)
    if addr.is_loopback or addr in ipaddress.ip_network("172.16.0.0/12"):
        return ""
    return ip if addr.is_private else ""


def fork_port(env: dict[str, str], instance: str, default: int) -> int:
    return _env_int(env, f"MG_PORT_{instance.upper().replace('-', '_')}", default)


def web_identity(env: dict[str, str]) -> tuple[int, int]:
    uid = _env_int(env, "MG_WEB_UID", WEB_UID)
    return uid, _env_int(env, "MG_WEB_GID", uid)


def web_key(config: Path, recovering: bool) -> str:
    path = config / WEB_KEY_FILE
    if recovering:
        # De herstelpagina moet ook bij een ontbrekende of onleesbare sleutel beschikbaar zijn.
        try:
            key = event_keys.read_existing_key(path)
        except (OSError, ValueError):
            key = os.urandom(32)
    else:
        key = event_keys.ensure_key(path)
    return base64.b64encode(key).decode("ascii")


def build_specs(env: dict[str, str]) -> list[Spec]:
    """Alle diensten met hun omgeving. Pure functie (getest zonder processen te starten)."""
    config = Path(env.get("MG_AIO_CONFIG", "/config"))
    work = Path(env.get("MG_AIO_WORK", "/work"))
    data = env.get("MG_AIO_DATA", "/data")
    secrets_dir = config / "secrets"
    tz = env.get("TZ", "Europe/Amsterdam")
    web_port = _env_int(env, "MG_WEB_PORT", 30080)
    core_url = f"http://{INTERNAL_HOST}:{CORE_PORT}"
    encoder_url = f"http://{INTERNAL_HOST}:{ENCODER_PORT}"
    base = {"TZ": tz, "PATH": env.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "LANG": "C.UTF-8",
            "PYTHONUNBUFFERED": "1"}
    if env.get("MG_AIO_ENCODER_DIR"):
        base["MG_AIO_ENCODER_DIR"] = env["MG_AIO_ENCODER_DIR"]
    python = env.get("MG_AIO_CORE_PYTHON", "/opt/venv/bin/python")

    core_env = {
        **base,
        "HOME": str(config / "core"),
        "MG_DATA_DIR": str(config / "core"),
        "MG_SECRETS_DIR": str(secrets_dir),
        "MG_LIBRARY_ROOTS": data,
        "MG_STAGING_DIR": str(work / "encode" / "staging"),
        "MG_QUARANTINE_DIR": str(work / "quarantine"),
        "MG_CORE_URL": core_url,
        "MG_ENCODER_URL": encoder_url,
        "MG_RECOVERY_URL": f"http://{INTERNAL_HOST}:{RECOVERY_PORT}",
        "MG_BIND": INTERNAL_HOST,
        # Seerr moet de instanties via het LAN-adres bereiken, niet via een domein achter
        # een reverse proxy/tunnel (daar staan de Sonarr/Radarr-poorten niet open)
        "MG_PUBLIC_HOST": env.get("MG_HOST") or env.get("MG_AIO_LAN_IP", ""),
        # rapport 16: echte logs onder /config/logs (core.log, recovery.log, encoder.log)
        "MG_LOG_DIR": str(config / "logs"),
        "MG_HOOKGUARD_FLAG": str(config / "core" / "hookguard" / "noodstop.json"),
        # rapport 17: alleen onder de supervisor kan een back-up van vóór een update bij het
        # stoppen worden teruggezet
        "MG_AIO_SUPERVISOR": "1",
    }
    if env.get("MG_RELEASE_MANIFEST"):
        core_env["MG_RELEASE_MANIFEST"] = env["MG_RELEASE_MANIFEST"]
    if env.get("MG_PRE_UPDATE_SET"):
        # de supervisor maakte de set vóór de update al (met de AV1-database erbij)
        core_env["MG_PRE_UPDATE_SET"] = env["MG_PRE_UPDATE_SET"]
    for instance, _kind, default in FORKS:
        key = instance.upper().replace("-", "_")
        port = fork_port(env, instance, default)
        core_env[f"MG_INSTANCE_{key}_URL"] = f"http://{INTERNAL_HOST}:{port}"
        core_env[f"MG_INSTANCE_{key}_PUBLIC_PORT"] = str(port)

    from mediaguard.pg.cluster import Cluster

    cluster = Cluster.from_env(env)
    if core_uses_pg():
        core_env["MG_PG_DSN"] = cluster.dsn("mg_core")
    core_specs = [
        Spec("core", [python, "-m", "mediaguard"],
             {**core_env, "MG_ROLE": "core", "MG_PORT": str(CORE_PORT)}, port=CORE_PORT,
             ready_wait=90,
             # Sonarr/Radarr eerst laten opkomen (warm ±4 s, eerste start ±15 s); niet langer
             # dan dit wachten zodat de UI er snel is
             wait_for=[fork_port(env, i, d) for i, _k, d in FORKS],
             wait_for_timeout=float(_env_int(env, "MG_AIO_FORK_WAIT", 20)),
             health=f"http://{INTERNAL_HOST}:{CORE_PORT}/api/v1/health", grace=90,
             stop_rank=9, migration_guard=True, startup_limit=STARTUP_LIMIT, stack_dump=True),
        Spec("recovery", [python, "-m", "mediaguard"],
             {**core_env, "MG_ROLE": "recovery", "MG_PORT": str(RECOVERY_PORT)},
             health=f"http://{INTERNAL_HOST}:{RECOVERY_PORT}/api/v1/health", grace=90,
             stop_rank=8, migration_guard=True, startup_limit=STARTUP_LIMIT, stack_dump=True),
    ]
    specs = [
        Spec("encode",
             [env.get("MG_AIO_ENCODER_UVICORN", "/opt/venv/bin/uvicorn"), "app.main:app",
              "--host", INTERNAL_HOST, "--port", str(ENCODER_PORT), "--no-server-header"],
             {
                 **base,
                 "HOME": str(config / "encode"),
                 "MG_CONTAINER_MODE": "1",
                 "AV1_REPLACEMENT_MODE": "handoff",
                 "PIPELINE_ROOT": str(work / "encode"),
                 "CONFIG_ROOT": str(config / "encode"),
                 "MG_STAGING_ROOT": str(work / "encode" / "staging"),
                 "LIBRARY_ROOT": "/media",
                 "MG_MEDIA_ROOTS": data,
                 "SECRET_KEY_FILE": str(config / "encode" / "secrets.key"),
                 "MG_INTERNAL_TOKEN_FILE": str(secrets_dir / "internal" / "token"),
                 "MG_PROTECT_LEGACY_API": "1",
                 "MG_BIND_HOST": INTERNAL_HOST,
                 "MG_PORT": str(ENCODER_PORT),
                 "MG_MIN_STABLE_SECONDS": env.get("MG_ENCODE_MIN_STABLE_SECONDS", "60"),
                 "MG_FFMPEG_HDR10PLUS": env.get("MG_FFMPEG_HDR10PLUS",
                                                "/opt/ffmpeg-hdr10plus/bin/ffmpeg"),
                 # info-regels naar /config/logs/encoder.log; niveau volgt core ('niveau')
                 "MG_LOG_DIR": str(config / "logs"),
                 **({"MG_PG_DSN": cluster.dsn("mg_encode")} if core_uses_pg() else {}),
             },
             cwd=env.get("MG_AIO_ENCODER_DIR", "/opt/mediaguard-encode"),
             # /livez doet geen werk (geen ffmpeg/vainfo/DB): onder volle belasting antwoordt
             # hij nog. Zolang ffmpeg-kindprocessen rekenen wordt de engine nooit herstart.
             health=f"http://{INTERNAL_HOST}:{ENCODER_PORT}/livez", grace=180, stop_rank=6,
             slow_stop=True, probe_timeout=20.0, max_fails=6, busy_aware=True,
             planned_stop_marker=str(config / "encode" / "geplande-stop")),
    ]
    hook_timeout = _env_int(env, "MG_HOOK_TIMEOUT_MS", 3000)
    guard_timeout = hookguard_timeout_ms(hook_timeout)
    hookguard_port = _env_int(env, "MG_HOOKGUARD_PORT", HOOKGUARD_PORT)
    for instance, kind, default in FORKS:
        port = fork_port(env, instance, default)
        prefix = kind.upper()
        binary = "Sonarr" if kind == "sonarr" else "Radarr"
        fork_env = {
            **base,
            "HOME": str(config / instance),
            f"{prefix}__AUTH__APIKEY": _read(secrets_dir / instance / "apikey"),
            f"{prefix}__SERVER__PORT": str(port),
            f"{prefix}__SERVER__BINDADDRESS": "*",
            f"{prefix}__APP__INSTANCENAME": f"{binary} {instance}",
            f"{prefix}__UPDATE__MECHANISM": "Docker",
            f"{prefix}__UPDATE__AUTOMATICALLY": "false",
            f"{prefix}__LOG__ANALYTICSENABLED": "false",
            # geen debuglog (tot ~400 MB schrijfwerk per maand op appdata), kleinere rotatie
            f"{prefix}__LOG__LEVEL": env.get("MG_FORK_LOG_LEVEL", "info"),
            f"{prefix}__LOG__ROTATE": "5",
            f"{prefix}__LOG__CONSOLELEVEL": "warn",
            **DOTNET_ENV,
            # via de hookwacht: tijdens een noodstop geen ongecontroleerde grabs als core
            # herstart (zie mediaguard.hookguard); verder gewoon door naar core
            "MEDIAGUARD_URL": f"http://{INTERNAL_HOST}:{hookguard_port}",
            "MEDIAGUARD_INSTANCE_ID": instance,
            "MEDIAGUARD_HOOK_KEY": _read(secrets_dir / instance / "hookkey"),
            "MEDIAGUARD_HOOK_TIMEOUT_MS": str(hook_timeout),
            "MEDIAGUARD_HOOK_CIRCUIT_BREAK_SECONDS": env.get("MG_HOOK_CIRCUIT_BREAK_SECONDS",
                                                             "30"),
            "MEDIAGUARD_HOOK_FAIL_POLICY": "open",
            "MEDIAGUARD_SHADOW_MODE": "0",
        }
        # forks eerst: core vindt ze dan al draaiend (geen verbindingsfouten bij de start)
        specs.insert(0, Spec(instance, [f"/app/{kind}/bin/{binary}", "-nobrowser",
                                        f"-data={config / instance}"], fork_env, port=port,
                             health=f"http://{INTERNAL_HOST}:{port}/ping", grace=600,
                             stop_rank=3))
    guard_env = {**base, "HOME": str(config / "core"),
                 "MG_HOOKGUARD_PORT": str(hookguard_port),
                 "MG_HOOKGUARD_CORE": f"{INTERNAL_HOST}:{CORE_PORT}",
                 "MG_HOOKGUARD_FLAG": core_env["MG_HOOKGUARD_FLAG"],
                 "MG_HOOKGUARD_DB": str(config / "core" / "mediaguard.db"),
                 # iets korter dan de fork wacht, zodat de wachter zelf nog kan antwoorden
                 "MG_HOOKGUARD_TIMEOUT_MS": str(guard_timeout)}
    if hookguard_reads_pg(hook_timeout):
        guard_env["MG_HOOKGUARD_PG_DSN"] = cluster.dsn("mg_hookguard", connect_timeout=1)
    # hookwacht vóór de forks: die vinden hem dan meteen
    specs.insert(0, Spec(
        "hookguard", [python, "-m", "mediaguard.hookguard"], guard_env,
        port=hookguard_port, ready_wait=5,
        health=f"http://{INTERNAL_HOST}:{hookguard_port}/livez", grace=15, stop_rank=4))
    # PostgreSQL als eerste gestart en als laatste gestopt (ontwerp MG-140 §2.3). Gezond =
    # SELECT 1 binnen 2 s; eerst zes missers (crashherstel) vóór een herstart.
    specs.insert(0, Spec(
        "postgres", cluster.argv(), {**base, "HOME": str(cluster.base), "LC_ALL": "C.UTF-8"},
        check=cluster.ping, before_start=cluster.prepare, ready_wait=120, grace=60,
        probe_timeout=2.0, max_fails=6, stop_rank=DB_STOP_RANK, stop_signal=signal.SIGINT))
    specs += core_specs
    specs.append(Spec(
        "web", [env.get("MG_AIO_NODE", "/usr/local/bin/node"), "server.mjs"],
        {**base, "NODE_ENV": "production", "NEXT_TELEMETRY_DISABLED": "1",
         "PORT": str(web_port), "MG_WEB_HOST": "0.0.0.0", "HOSTNAME": "0.0.0.0",
         "MG_CORE_URL": core_url, "HOME": "/tmp",
         # core onbereikbaar: de web-app legt uit waarom (migratie, herstartlus). De web-server
         # (eigen gebruiker) kan niet in /config/core; hij leest een beperkte kopie zonder
         # geheimen die de supervisor in een eigen, alleen-lezen map zet.
         "MG_SUPERVISOR_STATE": env.get("MG_AIO_WEB_STATE", WEB_STATE)},
        cwd=env.get("MG_AIO_WEB_DIR", "/opt/web"),
        health=f"http://{INTERNAL_HOST}:{web_port}/login", grace=60, stop_rank=1,
        user=web_identity(env)))
    for spec in specs:
        if spec.name not in {"core", "recovery"}:
            spec.restricted_roots = (config, work, Path(data))
    if recovery := env.get(schema.AIO_RECOVERY_ENV):
        specs = [spec for spec in specs if spec.name in RECOVERY_SERVICES]
        for spec in specs:
            spec.env[schema.AIO_RECOVERY_ENV] = recovery  # "pg": core toont PG_MESSAGE
        core = core_specs[0]
        core.wait_for = []
    return specs


def hookguard_timeout_ms(hook_timeout: int) -> int:
    """Time-out van de hookwacht naar core: de fork houdt altijd HOOK_MARGIN_MS over, ook bij
    een kleine MG_HOOK_TIMEOUT_MS (vroeger max(500, …): bij 800 ms bleef er 300 ms over)."""
    return max(100, hook_timeout - HOOK_MARGIN_MS)


def hookguard_reads_pg(hook_timeout: int) -> bool:
    """De hookwacht leest de noodstop pas uit PostgreSQL als de kern daar schrijft (vanaf S5)
    en als de PG-controle binnen de marge tot de fork-time-out past."""
    from mediaguard.hookguard import PG_BUDGET_S

    margin = hook_timeout - hookguard_timeout_ms(hook_timeout)
    return core_uses_pg() and margin >= PG_BUDGET_S * 1000 + HOOK_PG_RESERVE_MS


def core_uses_pg() -> bool:
    """Draait de kern op PostgreSQL? Zo ja, dan wachten core/recovery/encode op een gezonde
    database en telt PostgreSQL mee voor de gezondheid. De bewaker zet ``MG_AIO_PG=1`` na een
    geslaagde toestandscontrole (:func:`pg_fase`); de tests vervangen ``db.Database``."""
    from mediaguard import db

    return os.environ.get(PG_FLAG) == "1" or db.Database is getattr(db, "PgDatabase", None)


def prepare(env: dict[str, str]) -> list[str]:
    """Mappen + sleutels. Fouten worden gemeld, nooit fataal."""
    config = Path(env.get("MG_AIO_CONFIG", "/config"))
    work = Path(env.get("MG_AIO_WORK", "/work"))
    data = Path(env.get("MG_AIO_DATA", "/data"))
    warnings: list[str] = []
    for name, path in (("Appdata (/config)", config), ("Werkmap (/work)", work),
                       ("Media (/data)", data)):
        if not path.is_dir() or not os.path.ismount(path):
            warnings.append(f"{name} is niet gekoppeld: voeg in de app een Host Path toe "
                            f"met 'Mount Path' {path}")
    os.environ.update({
        "MG_BOOTSTRAP_SECRETS": str(config / "secrets"),
        "MG_BOOTSTRAP_APPDATA": str(config),
        "MG_BOOTSTRAP_WORK": str(work),
        "MG_BOOTSTRAP_DATA": str(data),
    })
    try:
        if bootstrap.main() == 0:
            # Op oudere appdata kan alleen de opstartgebruiker een nieuwe geheimenmap maken.
            event_keys.ensure_key(config / WEB_KEY_FILE, bootstrap._uid_gid())
    except Exception as exc:  # noqa: BLE001 - nooit de hele app laten vallen
        warnings.append(f"mappen/sleutels aanmaken mislukt: {exc}. Geef gebruiker 'apps' "
                        "(568) schrijfrechten op de appdata- en werkmap.")
    closed = close_private_dirs(config, bootstrap._uid_gid()[0])
    if closed:
        print(f"[mediaguard] alleen nog leesbaar voor de app zelf: {', '.join(closed)}",
              flush=True)
    return warnings


def private_dirs() -> list[str]:
    """Appdata-mappen met databases, sleutels en de config.xml (API-sleutel) van de forks."""
    # logs: logregels kunnen adressen en foutteksten bevatten; alleen voor de app zelf
    return ["core", "secrets", "encode", "logs",
            *(instance for instance, _kind, _port in FORKS)]


def close_private_dirs(config: Path, uid: int) -> list[str]:
    """Haalt de rechten voor 'overige gebruikers' weg van de mappen uit :func:`private_dirs`,
    zodat de web-server (eigen gebruiker, via de tunnel bereikbaar) er niet in kan, ook bij een
    oudere installatie waar zo'n map nog voor iedereen open stond. Alleen bij mappen van de
    app-gebruiker zelf: die gebruikt de eigenaarsrechten en merkt er niets van. Bij een andere
    eigenaar of een ACL die chmod weigert blijft alles zoals het is. Media worden nooit
    aangeraakt."""
    closed: list[str] = []
    for name in private_dirs():
        path = config / name
        try:
            st = path.stat()
        except OSError:
            continue
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid or not st.st_mode & 0o007:
            continue
        try:
            os.chmod(path, stat.S_IMODE(st.st_mode) & ~0o007)
        except OSError:
            continue  # ACL beheert de rechten
        closed.append(name)
    return closed


def _dri_groups(dri: Path = Path("/dev/dri")) -> list[int]:
    """Groepen van de doorgegeven GPU-nodes (render/video), zodat ffmpeg als 568 bij
    /dev/dri mag; root (0) wordt nooit als extra groep meegegeven."""
    gids: set[int] = set()
    if dri.is_dir():
        for dev in dri.iterdir():
            try:
                gids.add(dev.stat().st_gid)
            except OSError:
                continue
    return sorted(g for g in gids if g != 0)


def _demote(uid: int, gid: int, groups: list[int]):  # pragma: no cover - vereist root
    def run() -> None:
        restrict_process(uid, gid, tuple(groups))
        os.umask(0o002)
    return run


def _signal_group(proc: subprocess.Popen[bytes] | WebProcess, sig: signal.Signals) -> None:
    with contextlib.suppress(OSError):
        if isinstance(proc, WebProcess):
            proc.signal_group(sig)
        else:
            os.killpg(proc.pid, sig)


def port_listeners(port: int, proc_root: Path = Path("/proc")) -> dict[int, str]:
    """PID en opdrachtregel van de processen die op deze TCP-poort luisteren."""
    inodes: set[str] = set()
    for table in ("tcp", "tcp6"):
        try:
            lines = (proc_root / "net" / table).read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            parts = line.split()
            # lokaal adres "0100007F:9786", toestand 0A = LISTEN, inode in kolom 10
            if len(parts) > 9 and parts[3] == "0A" and int(parts[1].rsplit(":", 1)[1], 16) == port:
                inodes.add(f"socket:[{parts[9]}]")
    found: dict[int, str] = {}
    if not inodes:
        return found
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        with contextlib.suppress(OSError):
            for fd in (entry / "fd").iterdir():
                with contextlib.suppress(OSError):
                    if os.readlink(fd) in inodes:
                        raw = (entry / "cmdline").read_bytes()
                        found[int(entry.name)] = raw.replace(b"\0", b" ").decode(
                            errors="replace").strip()
                        break
    return found


def _stop_pid(pid: int, grace: float) -> None:
    """SIGTERM, hooguit ``grace`` seconden wachten, dan SIGKILL."""
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        with contextlib.suppress(ChildProcessError, OSError):
            os.waitpid(pid, os.WNOHANG)  # eigen kind: anders blijft er een zombie staan
        if not schema._alive(pid) or _zombie(pid):
            return
        time.sleep(0.1)
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGKILL)


def _zombie(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z"
    except (OSError, IndexError):
        return True


def _reap_adopted_children(managed: set[int]) -> None:
    """Ruim als PID 1 verweesde kinderen op, met behoud van de exitcode van beheerde processen."""
    if os.getpid() != 1:
        return
    while True:
        try:
            child = os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        except ChildProcessError:
            return
        if child is None or child.si_pid in managed:
            return
        with contextlib.suppress(ChildProcessError):
            os.waitpid(child.si_pid, os.WNOHANG)


_QUIET = re.compile(r'"(GET|HEAD) (/api/v1/health|/health|/ping|/login)\S* HTTP/[\d.]+" 2\d\d')


def quiet_line(line: str) -> bool:
    """Geslaagde levenscontroles (van deze supervisor en Docker) niet in het containerlog."""
    return bool(_QUIET.search(line))


LABELS_NL = {"core": "MediaGuard-core", "recovery": "Het herstelproces (recovery)",
             "encode": "De AV1-engine", "web": "De web-app",
             "sonarr-series": "Sonarr (series)", "sonarr-anime": "Sonarr (anime)",
             "radarr-films": "Radarr (films)", "radarr-animefilms": "Radarr (animefilms)"}
LOOP_THRESHOLD = 3          # herstarts binnen 24 uur: 'herstart steeds opnieuw'
LOW_DISK_BYTES = 512 * 1024**2
_SECRETISH = re.compile(r"(?i)(api[_-]?key|token|password|secret)(\S*[=:]\s*)\S+")


def restarts_24h(spec: Spec, now: float | None = None) -> int:
    now = time.time() if now is None else now
    return sum(1 for t in spec.restart_times if now - t < 86400)


def explain_restarts(spec: Spec, config: Path, core_dir: Path,
                     free_bytes: int | None = None) -> str:
    """Nederlandse uitleg van een herstartlus uit wat de supervisor ziet: vrije ruimte op
    /config, een afgebroken migratie, de exitcode en de laatste regels van de dienst."""
    from mediaguard import db as core_db

    label = LABELS_NL.get(spec.name, spec.name)
    lines = [ln.strip() for ln in spec.recent if ln.strip()]
    text = "\n".join(lines)
    if free_bytes is None:
        try:
            free_bytes = shutil.disk_usage(config).free
        except OSError:
            free_bytes = None
    if (free_bytes is not None and free_bytes < LOW_DISK_BYTES) or any(
            m in text for m in ("No space left", "disk is full", "database or disk is full")):
        free = "" if free_bytes is None else f" (nog {free_bytes // 1024**2} MB vrij)"
        return (f"De appdata-map /config is vol{free}. Maak ruimte vrij op die dataset of "
                f"vergroot hem; {label} start daarna vanzelf weer.")
    stale = core_db.stale_migrations(core_dir) if spec.migration_guard else []
    failed = core_db.failed_migration(core_dir) if spec.migration_guard else None
    if failed:
        step = f" ({failed.get('from') or '?'} → {failed.get('to') or '?'})"
        error = _SECRETISH.sub(r"\1\2***", str(failed.get("error") or ""))[:200]
        return (f"Het bijwerken van de database na de update{step} mislukt steeds: {error}. "
                "De mislukte stap is teruggedraaid, je gegevens zijn veilig. Zet de vorige versie "
                "terug (README: Terugdraaien) en stuur de supportbundel mee.")
    if stale or "MigrationError" in text or "Migratie" in text and "mislukt" in text:
        info = stale[0] if stale else {}
        step = (f" ({info.get('from') or '?'} → {info.get('to') or '?'})" if info else "")
        return (f"{label} stopte tijdens het bijwerken van de database na de update{step}. "
                "Een zware migratie kan even duren; MediaGuard probeert het opnieuw. Blijft "
                "het misgaan, zet dan de vorige versie terug (README: Terugdraaien).")
    if "database is locked" in text:
        return (f"{label} vond de database bezet door een ander proces (bijvoorbeeld een "
                "lange migratie). MediaGuard probeert het vanzelf opnieuw.")
    if spec.last_exit in (-9, 137) or "MemoryError" in text:
        return (f"{label} werd hard gestopt, waarschijnlijk door te weinig werkgeheugen "
                f"(code {spec.last_exit}).")
    if "Permission denied" in text or "PermissionError" in text:
        return (f"{label} mag een bestand niet lezen of schrijven. Geef gebruiker apps (568) "
                "lees- en schrijfrechten op /config en /work.")
    last = _SECRETISH.sub(r"\1\2***", lines[-1])[:200] if lines else "geen uitvoer"
    return f"{label} stopt steeds (code {spec.last_exit}). Laatste melding: {last}"


def _marker_is_from(marker: Path, spec: Spec, slack_s: float = 5.0) -> bool:
    """Is de markering geschreven door het huidige proces van deze dienst (niet ouder dan
    zijn start)? Pids worden in een container bij elke start hergebruikt."""
    try:
        written = marker.stat().st_mtime
    except OSError:
        return False
    started_wall = time.time() - (time.monotonic() - spec.started_at)
    return written >= started_wall - slack_s


class Supervisor:
    def __init__(self, specs: list[Spec], uid: int | None, gid: int | None,
                 state_path: Path | None = None, health_path: Path | None = None,
                 check_interval: float = 30.0, max_fails: int = 3,
                 log_path: Path | None = None, config_dir: Path | None = None,
                 web_state_path: Path | None = None,
                 stop_budget: float | None = None, schema_recovery: bool = False,
                 web_launcher: WebLauncher | None = None,
                 shutdown: threading.Event | None = None,
                 exportverzoek: Path | None = None,
                 exporteer: Callable[[], str | None] | None = None,
                 toon: Callable[[str], None] | None = None) -> None:
        self.specs = specs
        # exportmodus (§4.3): verzoekbestand, de export zelf (reden bij een fout) en de
        # probleempagina; na een geslaagde export blijven de diensten gestopt (geparkeerd)
        self.exportverzoek, self.exporteer, self.toon = exportverzoek, exporteer, toon
        self.geparkeerd = False
        self.schema_recovery = schema_recovery
        self.stop_budget = DEFAULT_STOP_BUDGET if stop_budget is None else stop_budget
        self.uid, self.gid = uid, gid
        self.groups = _dri_groups()
        self.stopping = False
        self.state_path = state_path
        self.health_path = health_path
        self.web_state_path = web_state_path
        self.web_launcher = web_launcher
        self.shutdown = shutdown or threading.Event()
        # eigen regels (starts, herstarts, uitleg) ook in /config/logs/supervisor.log
        self.log_path = log_path
        # zonder log_path: regels bewaren tot de beslissing (``schrijf_uitgesteld``), bij None niet
        self.uitgesteld: list[str] | None = None
        self.config_dir = config_dir
        self.core_dir = state_path.parent if state_path is not None else None
        self.check_interval = check_interval
        self.max_fails = max_fails
        # een start uit een voorbereidingsdraad en het afsluiten sluiten elkaar uit
        self._start_lock = threading.Lock()

    def log(self, msg: str) -> None:
        print(f"[mediaguard] {msg}", flush=True)
        regel = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n"
        if self.log_path is not None:
            with contextlib.suppress(OSError):
                if self.log_path.exists() and self.log_path.stat().st_size > 2 * 1024**2:
                    os.replace(self.log_path, self.log_path.with_name(
                        self.log_path.name + ".1"))
                with self.log_path.open("a", encoding="utf-8") as handle:
                    handle.write(regel)
        elif self.uitgesteld is not None:
            self.uitgesteld.append(regel)

    def schrijf_uitgesteld(self, path: Path) -> None:
        regels, self.uitgesteld = self.uitgesteld or [], None
        if regels:
            with contextlib.suppress(OSError), path.open("a", encoding="utf-8") as handle:
                handle.writelines(regels)

    def _pump(self, spec: Spec, stream) -> None:  # pragma: no cover - I/O-draad
        for raw in iter(stream.readline, b""):
            line = raw.decode("utf-8", "replace")
            if quiet_line(line):
                continue
            spec.recent.append(line[:500])
            sys.stdout.write(f"[{spec.name}] {line}")
            sys.stdout.flush()

    def _prepare(self, spec: Spec) -> bool:
        spec.start_error = ""
        if spec.before_start is None:
            return True
        try:
            for line in spec.before_start(self.shutdown):
                self.log(f"{spec.name}: {line}")
        except Exception as exc:  # noqa: BLE001 - nooit de bewaker laten vallen
            rights = "wacht op rechtenherstel: " if _rights_error(exc) else ""
            spec.start_error = f"{rights}{exc}"
            self.log(f"{spec.name} kan niet starten: {exc}; nieuwe poging over 30s")
            spec.next_start = time.monotonic() + 30
            return False
        return True

    def start_in_background(self, spec: Spec) -> None:
        """Herstart vanuit de hoofdlus: de voorbereiding (initdb tot 600 s) draait in een
        eigen draad, zodat de lus de andere diensten blijft bewaken en een stop doorkomt
        (review S1 r2, proef lusblok)."""
        if spec.before_start is None:
            self.start(spec)
            return
        if spec.preparing:
            return
        if spec.port and not self._clear_port(spec):
            spec.next_start = time.monotonic() + 30
            return
        spec.preparing = True
        spec.next_start = float("inf")

        def run() -> None:
            try:
                if self._prepare(spec):
                    with self._start_lock:
                        if not (self.stopping or self.shutdown.is_set()):
                            self._launch(spec)
            finally:
                spec.preparing = False

        threading.Thread(target=run, name=f"voorbereiding-{spec.name}", daemon=True).start()

    def start(self, spec: Spec) -> None:
        if spec.port and not self._clear_port(spec):
            spec.next_start = time.monotonic() + 30
            return
        if self._prepare(spec):
            self._launch(spec)

    def _launch(self, spec: Spec) -> None:
        preexec = None
        if self.uid is not None and self.gid is not None and os.geteuid() == 0:
            preexec = (_demote(spec.user[0], spec.user[1], []) if spec.user is not None
                       else _demote(self.uid, self.gid, self.groups))
        try:
            if spec.name == "web" and self.config_dir is not None:
                spec.env["NEXT_SERVER_ACTIONS_ENCRYPTION_KEY"] = web_key(
                    self.config_dir, self.schema_recovery)
            if spec.name == "web" and self.web_launcher is not None:
                key = spec.env.get("NEXT_SERVER_ACTIONS_ENCRYPTION_KEY", "")
                spec.proc = self.web_launcher.start(key)
            else:
                spec.proc = subprocess.Popen(  # noqa: S603 - vaste argv
                    spec.start_command(), env=spec.env, cwd=spec.cwd, preexec_fn=preexec,
                    umask=0o002, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    start_new_session=True)
                threading.Thread(target=self._pump, args=(spec, spec.proc.stdout),
                                 daemon=True).start()
        except (OSError, ValueError) as exc:
            self.log(f"{spec.name} kan niet starten: {exc}")
            spec.proc = None
            spec.next_start = time.monotonic() + 30
            return
        spec.started_at = time.monotonic()
        spec.fails = 0
        spec.ready = False
        spec.starting_misses = 0
        spec.child_cpu = -1
        self.log(f"{spec.name} gestart (pid {spec.proc.pid})")

    def _clear_port(self, spec: Spec) -> bool:
        """Nooit een tweede exemplaar naast een achtergebleven proces (verslag 2026-12-02:
        dubbele sonarr-anime, 'address already in use'). Een achtergebleven proces van dezelfde
        dienst op zijn poort wordt gestopt; een ander proces op de poort: niet starten."""
        listeners = port_listeners(spec.port or 0)
        if not listeners:
            return True
        ours = {pid: cmd for pid, cmd in listeners.items() if spec.argv and spec.argv[0] in cmd}
        if ours.keys() != listeners.keys():
            other = ", ".join(f"pid {pid} ({cmd[:120]})" for pid, cmd in listeners.items()
                              if pid not in ours)
            self.log(f"{spec.name}: poort {spec.port} is bezet door {other}; "
                     "niet gestart, nieuwe poging over 30s")
            return False
        for pid, cmd in ours.items():
            self.log(f"{spec.name}: achtergebleven proces op poort {spec.port} (pid {pid}, "
                     f"{cmd[:120]}) wordt gestopt vóór de nieuwe start")
            _stop_pid(pid, FORK_STOP_GRACE)
        return not port_listeners(spec.port or 0)

    @staticmethod
    def wait_ports(ports: list[int], timeout: float,
                   shutdown: threading.Event | None = None) -> bool:
        import socket
        deadline = time.monotonic() + timeout
        pending = set(ports)
        while pending and time.monotonic() < deadline and not (shutdown and shutdown.is_set()):
            for port in list(pending):
                with socket.socket() as s:
                    s.settimeout(0.5)
                    if s.connect_ex((INTERNAL_HOST, port)) == 0:
                        pending.discard(port)
            if pending:
                time.sleep(0.5)
        return not pending

    # -- levenscontrole -------------------------------------------------------------------
    @staticmethod
    def descendant_cpu_ticks(pid: int, proc_root: Path = Path("/proc")) -> int:
        """Som van utime+stime (clock ticks) van alle nakomelingen van ``pid``."""
        parents: dict[int, int] = {}
        ticks: dict[int, int] = {}
        try:
            entries = list(proc_root.iterdir())
        except OSError:
            return 0
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                raw = (entry / "stat").read_text()
            except OSError:
                continue
            rest = raw.rsplit(")", 1)[-1].split()
            # na de naam: state ppid ... utime(index 11) stime(12) vanaf 'state' = 0
            if len(rest) < 13:
                continue
            child = int(entry.name)
            parents[child] = int(rest[1])
            ticks[child] = int(rest[11]) + int(rest[12])
        total = 0
        for child in parents:
            seen, cur = 0, parents.get(child)
            while cur and seen < 64:
                if cur == pid:
                    total += ticks[child]
                    break
                cur, seen = parents.get(cur), seen + 1
        return total

    def _busy(self, spec: Spec) -> bool:
        """Rekenen de kindprocessen (encodes) sinds de vorige controle? Dan niet vast."""
        if not spec.busy_aware or spec.proc is None:
            return False
        ticks = self.descendant_cpu_ticks(spec.proc.pid)
        busy = spec.child_cpu >= 0 and ticks > spec.child_cpu
        spec.child_cpu = ticks
        return busy

    @staticmethod
    def probe_status(url: str, timeout: float = 5.0) -> tuple[bool, bool]:
        import urllib.error
        import urllib.request
        try:
            with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310
                return int(response.status) < 500, False
        except urllib.error.HTTPError as exc:
            with exc:
                if exc.code == 503:
                    try:
                        body = json.loads(exc.read(4096))
                    except (OSError, ValueError):
                        return False, False
                    # Dit antwoord is ongezond, maar de webdienst is bereikbaar.
                    recovering = isinstance(body, dict) and body.get("reason_code") == schema.REASON
                    return recovering, recovering
                return exc.code < 500, False  # 401/404 = het proces antwoordt wel
        except (OSError, ValueError):
            return False, False

    @staticmethod
    def probe(url: str, timeout: float = 5.0) -> bool:
        return Supervisor.probe_status(url, timeout)[0]

    def check_schema_recovery(self) -> None:
        if self.schema_recovery:
            return
        for spec in self.specs:
            if (spec.name == "core" and spec.health and spec.proc is not None
                    and spec.proc.poll() is None and self.probe_status(spec.health, 1.0)[1]):
                self.schema_recovery = True
                self.state_path = self.log_path = None
                previous = self.specs
                self.specs = [s for s in previous if s.name in RECOVERY_SERVICES]
                pg = self.config_dir is not None and _converted(self.config_dir / "core")
                for reader in self.specs:
                    reader.env[schema.AIO_RECOVERY_ENV] = "pg" if pg else "1"
                self._stop_writers([w.proc for w in previous
                                    if w.name not in RECOVERY_SERVICES and w.proc is not None
                                    and w.proc.poll() is None])
                self.log(schema.PG_MESSAGE if pg else schema.MESSAGE)
                break

    @staticmethod
    def _stop_writers(procs: list, grace: float = FORK_STOP_GRACE) -> None:
        """Alle schrijvers tegelijk SIGTERM, dan samen wachten en pas daarna SIGKILL. De forks
        sluiten zo hun eigen SQLite-database netjes (SIGKILL liet Sonarr half achter)."""
        for proc in procs:
            _signal_group(proc, signal.SIGCONT)
            _signal_group(proc, signal.SIGTERM)
        deadline = time.monotonic() + grace
        for proc in procs:
            try:
                proc.wait(max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                _signal_group(proc, signal.SIGKILL)

    def check_health(self, now: float | None = None) -> list[str]:
        """Eén controleronde. Een dienst die ``max_fails`` keer achter elkaar niet antwoordt
        (vastgelopen, niet gecrasht) wordt hard herstart. Geeft de herstarte namen terug."""

        now = time.monotonic() if now is None else now
        restarted: list[str] = []
        for spec in self.specs:
            proc = spec.proc
            if spec.name in DB_DEPENDENT and core_uses_pg() and not self._db_healthy():
                if not spec.waiting_db:
                    self.log(f"{spec.name}: wacht op database (PostgreSQL is niet gezond); "
                             "een gemiste levenscontrole telt niet als vastloper")
                spec.waiting_db = True
                spec.fails = 0
                continue
            spec.waiting_db = False
            if (self.stopping or (self.schema_recovery and spec.name not in RECOVERY_SERVICES)
                    or not (spec.health or spec.check) or proc is None
                    or proc.poll() is not None or now - spec.started_at < spec.grace):
                continue
            limit = spec.max_fails or self.max_fails
            if self._migrating(spec):
                # rapport 10: een zware migratie nooit afbreken (anders herstartlus)
                spec.fails = 0
                continue
            ok = (spec.check(spec.probe_timeout) if spec.check is not None
                  else self.probe(spec.health or "", timeout=spec.probe_timeout))
            busy = self._busy(spec)  # altijd meten, zodat de volgende vergelijking klopt
            if ok:
                if not spec.ready and spec.startup_limit:
                    self.log(f"{spec.name} is opgestart")
                spec.fails = 0
                spec.ready = True
                continue
            if self._starting(spec, now):
                self.log(f"{spec.name} is bezig met opstarten (nog geen antwoord); "
                         "geen herstart")
                # 1.3.6: ook dan zien waar hij staat (de eerste keer en daarna elke 10 rondes)
                if spec.stack_dump and spec.starting_misses % 10 == 0:
                    self._dump_stack(spec)
                spec.starting_misses += 1
                continue
            if not spec.ready and spec.startup_limit and not spec.fails:
                self.log(f"{spec.name} is na {spec.startup_limit:.0f} s nog niet opgestart; "
                         "de bewaker grijpt in")
            if busy:
                # traag antwoord, maar de encodes rekenen gewoon door: niet herstarten
                spec.busy_skips += 1
                if spec.fails or spec.busy_skips == 1:
                    self.log(f"{spec.name} antwoordt traag maar is bezig (encodes lopen); "
                             "geen herstart")
                spec.fails = 0
                continue
            spec.fails += 1
            self.log(f"{spec.name} reageert niet ({spec.fails}/{limit})")
            if spec.stack_dump:
                self._dump_stack(spec)  # vóór een herstart: waar hangt het proces?
            if spec.fails >= limit:
                spec.hang_restarts += 1
                self.log(f"{spec.name} hangt: wordt herstart")
                self._terminate(proc, grace=10.0, sig=spec.stop_signal)
                restarted.append(spec.name)
        return restarted

    def _db_healthy(self) -> bool:
        """Draait PostgreSQL en mistte het de laatste levenscontrole niet? Zonder dienst
        ``postgres`` (image zonder PostgreSQL) hangt niets van de database af."""
        pg = next((s for s in self.specs if s.name == "postgres"), None)
        return pg is None or (pg.proc is not None and pg.proc.poll() is None and not pg.fails)

    @staticmethod
    def _starting(spec: Spec, now: float) -> bool:
        return not spec.ready and now - spec.started_at < spec.startup_limit

    def _dump_stack(self, spec: Spec) -> None:
        """faulthandler in het proces (``__main__``) schrijft alle threads naar zijn stderr."""
        if spec.proc is None or isinstance(spec.proc, WebProcess):
            return
        try:
            os.kill(spec.proc.pid, signal.SIGUSR1)
        except OSError as exc:
            self.log(f"stackdump van {spec.name} niet opgevraagd: {exc}")
            return
        self.log(f"stackdump van {spec.name} opgevraagd (regels [{spec.name}] in het log)")

    def _migrating(self, spec: Spec) -> bool:
        """Migreert dit proces de database (markering met zijn eigen pid)?"""
        if not spec.migration_guard or spec.proc is None or self.core_dir is None:
            spec.migrating = None
            return False
        from mediaguard import db as core_db

        info = core_db.migration_of(self.core_dir, spec.proc.pid)
        if info and not _marker_is_from(core_db.migration_marker(self.core_dir,
                                                                 spec.proc.pid), spec):
            info = None  # van een eerder proces met hetzelfde pid (vorige containerstart)
        if info is None:
            # Core en herstel delen het startslot. De wachtende dienst heeft zelf nog
            # geen marker en mag tijdens een geldige migratie ook blijven wachten.
            for other in self.specs:
                if other is spec or not other.migration_guard or other.proc is None:
                    continue
                marker = core_db.migration_marker(self.core_dir, other.proc.pid)
                if other.proc.poll() is None and _marker_is_from(marker, other):
                    info = core_db.migration_of(self.core_dir, other.proc.pid)
                    if info:
                        break
        if info and not spec.migrating:
            self.log(f"{spec.name} werkt de database bij ({info.get('from') or '?'} → "
                     f"{info.get('to') or '?'}); niet herstarten tot dat klaar is")
        elif spec.migrating and not info:
            self.log(f"{spec.name}: database bijgewerkt")
        spec.migrating = info
        return info is not None

    def note_exit(self, spec: Spec, now_wall: float | None = None) -> None:
        """Herstart vastleggen; vanaf 3 binnen 24 uur een uitleg zoeken en loggen."""
        now_wall = time.time() if now_wall is None else now_wall
        spec.restart_times = [t for t in spec.restart_times if now_wall - t < 86400]
        spec.restart_times.append(now_wall)
        spec.total_restarts += 1
        if len(spec.restart_times) < LOOP_THRESHOLD or self.config_dir is None:
            return
        try:
            text = explain_restarts(spec, self.config_dir,
                                    self.core_dir or self.config_dir / "core")
        except Exception as exc:  # noqa: BLE001 - uitleg is een extra, nooit een reden te stoppen
            text = f"{spec.name} stopt steeds (code {spec.last_exit}): {exc}"
        if text != spec.loop_nl:
            self.log(f"LET OP: {spec.name} herstart steeds opnieuw "
                     f"({len(spec.restart_times)}× in 24 uur). {text}")
        spec.loop_nl = text

    def _health_loop(self) -> None:  # pragma: no cover - draad
        while not self.shutdown.wait(self.check_interval):
            try:
                self.check_health()
            except Exception as exc:  # noqa: BLE001 - controle mag nooit de supervisor stoppen
                self.log(f"levenscontrole mislukt: {exc}")

    # -- status voor UI en Docker-healthcheck ------------------------------------------------
    def snapshot(self, now: float | None = None) -> dict[str, object]:
        now = time.monotonic() if now is None else now
        services: dict[str, dict[str, object]] = {}
        for spec in self.specs:
            running = spec.proc is not None and spec.proc.poll() is None
            state = ("migrating" if running and spec.migrating else
                     "waiting_db" if running and spec.waiting_db else
                     "starting" if running and self._starting(spec, now) else
                     "running" if running and spec.fails == 0 else
                     "unresponsive" if running else "restarting")
            services[spec.name] = {
                "state": state, "pid": spec.proc.pid if running and spec.proc else None,
                "uptime_s": int(now - spec.started_at) if running else 0,
                "restarts": spec.restarts, "hang_restarts": spec.hang_restarts,
                "last_exit": spec.last_exit, "fails": spec.fails,
                "restarts_24h": restarts_24h(spec), "total_restarts": spec.total_restarts,
                "last_restart_at": time.strftime(
                    "%Y-%m-%dT%H:%M:%SZ", time.gmtime(spec.restart_times[-1]))
                if spec.restart_times else None,
                "loop_nl": spec.loop_nl if restarts_24h(spec) >= LOOP_THRESHOLD else "",
                "migrating": spec.migrating}
        essential = ("postgres", "core", "web") if core_uses_pg() else ("core", "web")
        healthy = not self.schema_recovery and all(
            services[n]["state"] in ("running", "migrating", "starting")
            for n in essential if n in services
        )
        state = {"updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                 "healthy": healthy, "services": services}
        if self.schema_recovery:
            state["reason_code"] = schema.REASON
        return state

    def write_state(self) -> None:
        self.check_schema_recovery()
        snap = self.snapshot()
        if self.state_path is not None:
            with contextlib.suppress(OSError):
                tmp = self.state_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(snap, indent=1))
                if self.uid is not None and os.geteuid() == 0:
                    with contextlib.suppress(OSError):
                        os.chown(tmp, self.uid, self.gid if self.gid is not None else -1)
                os.replace(tmp, self.state_path)
        if self.web_state_path is not None:
            self._write_web_state(snap)
        if self.health_path is not None:
            bad = [n for n, v in snap["services"].items()  # type: ignore[union-attr]
                   if v["state"] not in ("running", "migrating")]
            reason = snap.get("reason_code") or " ".join(bad)
            text = "ok\n" if snap["healthy"] else f"fail {reason}\n"
            with contextlib.suppress(OSError):
                tmp = self.health_path.with_suffix(".tmp")
                tmp.write_text(text)
                os.replace(tmp, self.health_path)

    def _write_web_state(self, snap: dict) -> None:
        """Alleen wat de web-server nodig heeft om 'core onbereikbaar' uit te leggen. Geen
        pids, exitcodes of logregels; de map is van de app-gebruiker (0755), dus web kan er
        niets in neerzetten of omleggen."""
        path = self.web_state_path
        if path is None:
            return
        core = (snap.get("services") or {}).get("core") or {}
        public = {"updated_at": snap.get("updated_at"),
                  "services": {"core": {k: core.get(k)
                                        for k in ("state", "migrating", "loop_nl")}}}
        with contextlib.suppress(OSError):
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(public))
            os.chmod(tmp, 0o644)
            os.replace(tmp, path)

    def run(self) -> int:
        if self.config_dir is not None:
            # Er draait nog geen dienst: een houder van het startslot is achtergebleven.
            schema.clean_startup_locks([self.config_dir / "core", self.config_dir / "encode"],
                                       log=self.log)
        threading.Thread(target=self._health_loop, daemon=True).start()
        for spec in self.specs:
            if self.stopping or self.shutdown.is_set():
                break
            if spec.wait_for and not self.wait_ports(
                spec.wait_for, spec.wait_for_timeout, self.shutdown
            ):
                self.log(f"nog niet alles van Sonarr/Radarr is op; {spec.name} start toch")
            if self.shutdown.is_set():
                break
            if spec.started_at or spec.next_start:
                continue  # al vooraf gestart of ingepland (PostgreSQL): de lus hieronder
            self.start(spec)
            if spec.check is not None and spec.ready_wait and spec.proc is not None:
                if not self.wait_check(spec, spec.ready_wait):
                    self.log(f"{spec.name} is nog niet gereed; ga toch door")
                continue
            if spec.port and spec.ready_wait and not self.wait_ports(
                [spec.port], spec.ready_wait, self.shutdown
            ):
                self.log(f"{spec.name} reageert nog niet op poort {spec.port}; ga toch door")
        last_write = 0.0
        while not self.stopping and not self.shutdown.is_set():
            if self.web_launcher is not None and self.web_launcher.worker.poll() is not None:
                self.log("webbewaker gestopt; de container sluit af")
                self.stop()
                return 1
            if (self.exportverzoek is not None and not self.geparkeerd
                    and os.path.lexists(self.exportverzoek)):
                self._exportmodus()
            now = time.monotonic()
            for spec in self.specs:
                if spec.proc is None:
                    if self.geparkeerd and spec.name != "postgres":
                        continue
                    if now >= spec.next_start:
                        self.start_in_background(spec)
                    continue
                code = spec.proc.poll()
                if code is None:
                    continue
                spec.proc = None
                spec.last_exit = code
                spec.migrating = None
                self.note_exit(spec)
                # stabiel > 5 min gedraaid: teller terug naar nul
                if now - spec.started_at > 300:
                    spec.restarts = 0
                delay = min(60, 2 ** min(spec.restarts, 6))
                spec.restarts += 1
                spec.next_start = now + delay
                self.log(f"{spec.name} gestopt (code {code}); herstart over {delay}s")
            managed = {s.proc.pid for s in self.specs if isinstance(s.proc, subprocess.Popen)}
            if self.web_launcher is not None:
                managed.add(self.web_launcher.worker.pid)
            _reap_adopted_children(managed)
            if now - last_write >= 5:
                self.write_state()
                last_write = now
            self.shutdown.wait(1)
        self.stop()
        return 0

    def _exportmodus(self) -> None:
        """§4.3: alle diensten behalve PostgreSQL stoppen (dan schrijft niemand meer), dan de
        export. Geslaagd: geparkeerd met de probleempagina, niets herstart. Fout: de diensten
        starten weer op PostgreSQL (het token is dan ``export: null``)."""
        assert self.exportverzoek is not None
        with contextlib.suppress(FileNotFoundError):
            self.exportverzoek.unlink()  # één poging per verzoek, ook na een herstart
        diensten = [s for s in self.specs if s.name != "postgres"]
        self.log("terug naar 1.3.x: alle diensten behalve PostgreSQL stoppen, daarna de export")
        self._stop_rangen(diensten, self.stop_budget)
        for spec in diensten:
            spec.proc, spec.ready, spec.fails = None, False, 0
        try:
            fout = self.exporteer() if self.exporteer is not None else "geen export mogelijk"
        except Exception as exc:  # noqa: BLE001 - niet op te ruimen: niets herstarten
            self.geparkeerd = True
            melding = (f"De export is mislukt en kon niet worden opgeruimd ({exc}). De diensten "
                       "starten niet; herstart de app (nog op 1.4.0).")
        else:
            if fout is None:
                self.geparkeerd = True
                melding = EXPORT_KLAAR
            else:
                now = time.monotonic()
                for spec in diensten:
                    spec.next_start = now
                self.log(f"export mislukt: {fout}; de diensten starten weer op PostgreSQL")
                return
        self.log(melding)
        if self.toon is not None:
            self.toon(melding)

    def wait_check(self, spec: Spec, timeout: float) -> bool:
        """Wacht tot de eigen levenscontrole slaagt (PostgreSQL: socket + SELECT 1)."""
        deadline = time.monotonic() + timeout
        while (time.monotonic() < deadline and not self.shutdown.is_set()
               and spec.proc is not None and spec.proc.poll() is None):
            if spec.check is not None and spec.check(spec.probe_timeout):
                return True
            self.shutdown.wait(0.5)
        return False

    @staticmethod
    def _terminate(proc: subprocess.Popen[bytes] | WebProcess, grace: float,
                   sig: int = signal.SIGTERM) -> None:
        """SIGTERM naar de hele procesgroep (ook ffmpeg); bevroren proces eerst ontdooien."""
        if not grace:
            _signal_group(proc, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(0.5)
            return
        _signal_group(proc, signal.SIGCONT)
        _signal_group(proc, sig)
        try:
            proc.wait(grace)
        except subprocess.TimeoutExpired:
            _signal_group(proc, signal.SIGKILL)

    def announce_planned_stop(self) -> None:
        """Vóór SIGTERM: diensten laten weten dat dit een geplande stop is (update/herstart),
        geen crash. Lukt het schrijven niet, dan stopt alles gewoon (oude gedrag)."""
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
        for spec in self.specs:
            if not spec.planned_stop_marker:
                continue
            path = Path(spec.planned_stop_marker)
            with contextlib.suppress(OSError):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(stamp)
                if self.uid is not None and os.geteuid() == 0:
                    os.chown(path, self.uid, self.gid if self.gid is not None else -1)

    def stop(self, *_args: object, budget: float | None = None) -> None:
        """Afsluiten in afhankelijkheidsvolgorde: eerst web, dan Sonarr/Radarr, dan de
        encoder (met ffmpeg-groepen), dan recovery en core, en als laatste PostgreSQL. Wat na
        het budget nog leeft, wordt gekild.

        Budget: de stoptijd van de container (standaard Docker/TrueNAS 10 s; meer met
        ``stop_grace_period`` + MG_STOP_TIMEOUT) min een marge. Binnen dat budget geldt een
        tijdlijn (zie ``_stop_rangen``): app-diensten uiterlijk op LATE_SIGTERM_AT hun
        SIGTERM, PostgreSQL uiterlijk PG_STOP_RESERVE vóór het einde SIGINT (fast shutdown),
        zodat het ook bij 10 s schoon afsluit vóór Docker SIGKILL stuurt."""
        if self.stopping:
            return
        with self._start_lock:
            self.stopping = True
            self.shutdown.set()
        budget = self.stop_budget if budget is None else budget
        self.check_schema_recovery()
        if not self.schema_recovery:
            self.announce_planned_stop()
        self.log(f"stoppen (hooguit {int(budget)} s)…")
        self._stop_rangen(self.specs, budget)
        self.write_state()

    def _stop_rangen(self, specs: list[Spec], budget: float) -> None:
        start = time.monotonic()
        deadline = start + budget
        pg_at = start + max(0.5, budget - PG_STOP_RESERVE)
        late_at = start + max(0.0, min(LATE_SIGTERM_AT, budget - PG_STOP_RESERVE - 1.5))
        gestuurd: set[int] = set()

        def sein(rij: list[Spec]) -> None:
            for s in rij:
                if id(s) not in gestuurd and s.proc is not None and s.proc.poll() is None:
                    gestuurd.add(id(s))
                    _signal_group(s.proc, s.stop_signal)

        def wacht(proc: subprocess.Popen[bytes] | WebProcess, until: float) -> None:
            """Wacht tot ``until``; onderweg de tijdlijn (late_at, pg_at) uitvoeren."""
            while proc.poll() is None:
                nu = time.monotonic()
                if nu >= late_at:
                    sein([s for s in specs if s.stop_rank < DB_STOP_RANK])
                if nu >= pg_at:
                    sein(specs)
                if nu >= until:
                    return
                volgende = min(t for t in (until, late_at, pg_at) if t > nu)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(max(0.05, volgende - nu))

        for rank in sorted({s.stop_rank for s in specs}):
            in_rang = [s for s in specs
                       if s.stop_rank == rank and s.proc and s.proc.poll() is None]
            sein(in_rang)
            slow = any(s.slow_stop for s in in_rang)
            until = min(deadline, late_at if slow else time.monotonic() + FAST_STOP_WAIT)
            for spec in in_rang:
                wacht(spec.proc, until)  # type: ignore[arg-type]
        # Wie nog afrondt (de encoder zet lopende jobs terug), krijgt de rest van het budget;
        # pas daarna hard stoppen. Vroeger volgde de kill zodra core snel klaar was.
        for spec in specs:
            proc = spec.proc
            if proc is not None and proc.poll() is None:
                wacht(proc, deadline)
        for spec in specs:
            proc = spec.proc
            if proc is not None and proc.poll() is None:
                _signal_group(proc, signal.SIGKILL)


def ready(env: dict[str, str]) -> bool:
    """Kunnen de diensten starten? (sleutels aanwezig en de core-map schrijfbaar)"""
    config = Path(env.get("MG_AIO_CONFIG", "/config"))
    return bool(_read(config / "secrets" / "internal" / "token")) and \
        os.access(config / "core", os.W_OK)


def problem_page(warnings: list[str]) -> bytes:
    import html
    items = "".join(f"<li>{html.escape(w)}</li>" for w in warnings) or \
        "<li>MediaGuard start nog…</li>"
    return (
        "<!doctype html><html lang=nl><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        "<meta http-equiv=refresh content=15><title>MediaGuard start niet</title>"
        "<body style='font-family:system-ui;max-width:42rem;margin:2rem auto;padding:0 1rem;"
        "line-height:1.5'><h1>MediaGuard kan nog niet starten</h1><ul>" + items + "</ul>"
        "<p>Los dit op in TrueNAS: <b>Datasets → je dataset → Edit Permissions → Strip ACL</b> "
        "(recursief), met eigenaar en groep <b>apps</b> (568). MediaGuard probeert het elke 30 "
        "seconden opnieuw en gaat daarna vanzelf verder; deze pagina ververst vanzelf. Je hoeft "
        "de app niet opnieuw te installeren of te starten.</p>"
        "</body></html>").encode()


# -- keuze op de probleempagina (MG-149) ----------------------------------------------------------
KEUZE_UITLEG = {
    "pg": ("PostgreSQL behouden", "Aanbevolen als PostgreSQL de actuele stand is (de normale "
           "situatie na de omzetting). De huidige SQLite-bestanden gaan naar "
           "/config/core/backups/voor-terugzetten/&lt;tijd&gt;/ en blijven daar bewaard."),
    "sqlite": ("SQLite overnemen", "De PostgreSQL-database blijft bewaard onder een andere naam "
               "(mediaguard_voor_&lt;tijd&gt;) en de SQLite wordt opnieuw omgezet. Wat alleen in "
               "PostgreSQL stond, staat dan niet in de nieuwe database."),
    "tokenbestanden-herstellen": ("Tokenbestanden herstellen", "De omzettingstokenbestanden "
                                  "worden uit de database herschreven, alleen als de SQLite-"
                                  "bestanden ongewijzigd zijn. Er wordt niets verplaatst of "
                                  "gewist."),
    "cluster-weggooien": ("Nieuw cluster", "Het PostgreSQL-cluster blijft bewaard als "
                          "data.bewaard-&lt;tijd&gt; naast het cluster en de SQLite wordt opnieuw "
                          "omgezet. Wat alleen in PostgreSQL stond, staat dan niet in de nieuwe "
                          "database."),
}
INGRIJPEND = ("sqlite", "cluster-weggooien")  # vragen om de keuzenaam over te typen
MAX_BODY = 4096
MAX_FOUTEN, FOUT_VENSTER = 5, 60.0
BEHEERDER_CACHE = 5.0  # seconden; een stroom GETs opent geen stroom PostgreSQL-verbindingen
# Herstelkeuzes alleen rechtstreeks vanaf het LAN: achter cloudflared/een proxy is het TCP-adres
# van iedereen hetzelfde (de rem) en is de pagina vanaf internet bereikbaar.
PROXYKOPPEN = ("CF-Connecting-IP", "X-Forwarded-For", "Forwarded", "X-Real-IP")
ALLEEN_LAN = ("Herstelkeuzes kunnen om veiligheidsredenen alleen rechtstreeks vanaf het lokale "
              "netwerk (LAN) worden bevestigd, niet via een tunnel of proxy.")
# Vaste geldige scrypt-hash: een onbekende naam kost even lang als een bekende (lekt geen namen).
_NEPHASH = "scrypt$FK+ZlfI790bhuZCwFf+3IQ==$AkENVcE63GcjhZuy+px4XL5owdzIGgkil8CUy1MKUHg="
VEILIGHEIDSKOPPEN = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
                               "form-action 'self'; frame-ancestors 'none'",
    "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin", "Cache-Control": "no-store",
}
_STIJL = (
    "<style>body{background:#0e1116;color:#e6e8eb}a{color:#7cc4ff}"
    "form{margin-top:1.5rem;padding:1rem 1.25rem;border:1px solid #2a313c;border-radius:10px;"
    "background:#151a21}label.k{display:block;padding:.75rem;margin:.5rem 0;border:1px solid "
    "#2a313c;border-radius:8px;cursor:pointer}label.k:hover{border-color:#4a90d9}"
    "label.k small{display:block;color:#a9b1bc}.tag{font-size:.75rem;background:#1f6f43;"
    "padding:.1rem .4rem;border-radius:4px;margin-left:.4rem}input[type=text],input[type="
    "password]{width:100%;box-sizing:border-box;padding:.5rem;margin:.25rem 0 .75rem;"
    "background:#0e1116;color:#e6e8eb;border:1px solid #2a313c;border-radius:6px}"
    "button{padding:.6rem 1.2rem;background:#2f6fb5;color:#fff;border:0;border-radius:6px;"
    "font-weight:600;cursor:pointer}.fout{background:#4a1d1d;border:1px solid #8a3434;"
    "padding:.75rem;border-radius:8px}.ok{background:#173d2a;border:1px solid #2f7a52;"
    "padding:.75rem;border-radius:8px}</style>")


def _wacht(stop: threading.Event, wakeup: threading.Event | None, seconden: float) -> bool:
    """Pauze tussen pogingen; ``True``: gestopt. Een keuze op de webpagina (``wakeup``) beëindigt
    de pauze direct."""
    if wakeup is None:
        return stop.wait(seconden)
    eind = time.monotonic() + seconden
    while not stop.is_set() and not wakeup.is_set() and (rest := eind - time.monotonic()) > 0:
        stop.wait(min(0.2, rest))
    wakeup.clear()
    return stop.is_set()


def _pg_beheerders(env: dict[str, str]) -> tuple[Callable[[str, str], bool],
                                                  Callable[[], bool]]:
    """(wachtwoordcontrole, is-er-een-beheerder) tegen ``core.users``, via een kortstondige
    alleen-lezen verbinding (3 s). Elke fout telt als 'niet bereikbaar': nooit een wachtwoord
    of hash in een melding. Een beheerder met tweestapsverificatie (``core.user_totp``) telt
    niet mee: de wachtwoordroute zou die omzeilen; hij gebruikt de herstelcode uit het log."""
    def verbind():  # type: ignore[no-untyped-def]
        import psycopg

        from mediaguard.pg.cluster import ADMIN, Cluster

        return psycopg.connect(Cluster.from_env(env).dsn(ADMIN, connect_timeout=3),
                               autocommit=True, options="-c default_transaction_read_only=on "
                               "-c statement_timeout=3000")

    def zonder_2fa(conn) -> str:  # type: ignore[no-untyped-def]
        # enabled is bigint (0/1); elke waarde ≠ 0 telt als aan, zoals bij de gewone aanmelding
        if conn.execute("SELECT to_regclass('core.user_totp')").fetchone()[0] is None:
            return ""
        return (" AND NOT EXISTS (SELECT 1 FROM core.user_totp t WHERE t.user_id = "
                "core.users.id AND t.enabled <> 0)")

    def heeft_beheerder() -> bool:
        try:
            with verbind() as conn:
                return bool(conn.execute(
                    "SELECT EXISTS (SELECT 1 FROM core.users WHERE role = 'admin' AND "  # noqa: S608 - vaste delen
                    f"disabled = 0{zonder_2fa(conn)})").fetchone()[0])
        except Exception:  # noqa: BLE001 - onleesbaar: herstelcode
            return False

    def controleer(naam: str, wachtwoord: str) -> bool:
        from mediaguard.auth import verify_password

        try:
            with verbind() as conn:
                row = conn.execute(
                    "SELECT password_hash FROM core.users WHERE username = %s AND "  # noqa: S608 - vaste delen
                    f"role = 'admin' AND disabled = 0{zonder_2fa(conn)}", (naam,)).fetchone()
        except Exception:  # noqa: BLE001
            return False
        try:
            # onbekend (of met 2FA): toch scrypt, tegen een vaste hash
            juist = verify_password(wachtwoord, row[0] if row is not None else _NEPHASH)
        except ValueError:  # ook binascii.Error: een kapotte hash is geen geldige aanmelding
            return False
        return row is not None and juist

    return controleer, heeft_beheerder


class _ProblemServer:  # netwerk; getest in test_mg149_pg_reboot_ui en de image-test
    """Probleempagina (altijd HTTP 503). Met ``config`` en een getoond conflict/probleem met
    keuzes ook een formulier ``POST /pg-keuze``: beheerder-aanmelding zonder 2FA (anders, of
    zonder leesbare beheerder, een eenmalige herstelcode uit het log), CSRF-token per conflict,
    Origin/Sec-Fetch-controle, alleen rechtstreeks vanaf het LAN (geen tunnel of proxy),
    maximaal 4 KiB, 5 fouten per minuut per IP."""

    def __init__(self, port: int, *, config: Path | None = None,
                 auth_verifier: Callable[[str, str], bool] | None = None,
                 has_admin_fn: Callable[[], bool] | None = None,
                 wakeup: threading.Event | None = None, host: str = "0.0.0.0") -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        outer = self
        self.body = problem_page([])
        self.config, self.wakeup = config, wakeup
        self.auth_verifier, self.has_admin_fn = auth_verifier, has_admin_fn
        self._lock = threading.Lock()  # gedeelde toestand; nooit tijdens PostgreSQL of scrypt
        self._post_lock = threading.Lock()  # één keuze tegelijk: gelijktijdige gokken tellen mee
        self._beheerder_cache: tuple[float, bool] | None = None
        self._sleutel: str | None = None
        self._csrf = ""
        self._code: str | None = None
        self._fouten: dict[str, deque[float]] = {}

        class Handler(BaseHTTPRequestHandler):
            timeout = 10  # een trage client houdt geen draad vast

            def _antwoord(self, code: int, body: bytes = b"",
                          koppen: dict[str, str] | None = None) -> None:
                self.send_response(code)
                for naam, waarde in {**VEILIGHEIDSKOPPEN, **(koppen or {})}.items():
                    self.send_header(naam, waarde)
                if body or code != 303:
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                from urllib.parse import parse_qs, urlsplit
                gekozen = parse_qs(urlsplit(self.path).query).get("keuze", [""])[0]
                self._antwoord(503, outer.pagina(gekozen=gekozen))

            do_HEAD = do_GET  # noqa: N815

            def do_POST(self) -> None:  # noqa: N802
                from urllib.parse import urlsplit
                if urlsplit(self.path).path != "/pg-keuze" or outer.config is None:
                    self._antwoord(404, outer.pagina(fout="Onbekend adres."))
                    return
                try:
                    lengte = int(self.headers.get("Content-Length", ""))
                except ValueError:
                    lengte = -1
                if lengte > MAX_BODY:
                    self.close_connection = True
                    self._antwoord(413, outer.pagina(fout="Het verzoek is te groot."))
                    return
                if lengte < 0:
                    self._antwoord(400, outer.pagina(fout="Ongeldig verzoek."))
                    return
                body = self.rfile.read(lengte)
                code, tekst, kop = outer.verwerk(self.headers, self.client_address[0], body)
                if code == 303:
                    self._antwoord(303, koppen={"Location": kop})
                else:
                    self._antwoord(code, outer.pagina(fout=tekst))

            def __getattr__(self, naam: str):  # type: ignore[no-untyped-def]
                if naam.startswith("do_"):  # elke andere methode: 405
                    return lambda: self._antwoord(405, outer.pagina(fout="Methode niet "
                                                                    "toegestaan."),
                                                  {"Allow": "GET, HEAD, POST"})
                raise AttributeError(naam)

            def log_message(self, *_a: object) -> None:
                return

        self.server = ThreadingHTTPServer((host, port), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    # -- toestand per conflict ----------------------------------------------------------------
    def _wacht_met_keuzes(self) -> dict | None:
        from mediaguard.pg import status

        if self.config is None:
            return None
        wacht = status.lees_wacht(self.config)
        keuzes = wacht.get("keuzes") if wacht else None
        if not isinstance(keuzes, list) or not keuzes \
                or not all(k in status.KEUZES for k in keuzes):
            return None
        return wacht

    def _actueel(self, wacht: dict) -> None:
        """CSRF-token en herstelcode horen bij één conflict (:func:`status.wacht_sleutel`:
        zonder tijdstip, reden en ``st_dev``); een ander conflict: nieuwe."""
        import secrets

        from mediaguard.pg import status
        sleutel = status.wacht_sleutel(wacht)
        if sleutel != self._sleutel:
            self._sleutel, self._csrf, self._code = sleutel, secrets.token_urlsafe(24), None

    def _beheerder(self) -> bool:
        """Is er een beheerder voor de wachtwoordroute? Kort gecachet; aanroepen buiten
        ``_lock`` (de controle opent een PostgreSQL-verbinding)."""
        nu = time.monotonic()
        if (cache := self._beheerder_cache) is not None and nu - cache[0] < BEHEERDER_CACHE:
            return cache[1]
        try:
            uitkomst = self.has_admin_fn is not None and bool(self.has_admin_fn())
        except Exception:  # noqa: BLE001 - onleesbaar: herstelcode
            uitkomst = False
        self._beheerder_cache = (nu, uitkomst)
        return uitkomst

    def bereid_voor(self) -> None:
        """Na elke bewakerronde: toont de bewaker keuzes en is er geen beheerder voor de
        wachtwoordroute, dan staat de herstelcode meteen (één keer per conflict) in het log,
        nog vóór iemand de pagina opent."""
        if self._wacht_met_keuzes() is None or self._beheerder():
            return
        with self._lock:
            if (wacht := self._wacht_met_keuzes()) is not None:
                self._actueel(wacht)
                self._herstelcode()

    def _herstelcode(self) -> str:
        import secrets
        if self._code is None:
            ruw = secrets.token_hex(4).upper()
            self._code = ruw
            print(f"[mediaguard] Herstelcode voor de webpagina: {ruw[:4]}-{ruw[4:]}", flush=True)
        return self._code

    def _te_vaak(self, ip: str, nu: float) -> bool:
        for sleutel in [k for k, v in self._fouten.items() if not v or v[-1] < nu - FOUT_VENSTER]:
            del self._fouten[sleutel]  # begrensd geheugen: alleen IP's met recente fouten
        fouten = self._fouten.get(ip)
        while fouten and fouten[0] < nu - FOUT_VENSTER:
            fouten.popleft()
        return bool(fouten) and len(fouten) >= MAX_FOUTEN

    def _fout(self, ip: str) -> None:
        self._fouten.setdefault(ip, deque(maxlen=MAX_FOUTEN)).append(time.monotonic())

    # -- pagina ---------------------------------------------------------------------------------
    def pagina(self, *, fout: str = "", gekozen: str = "") -> bytes:
        import html

        from mediaguard.pg import status

        esc = lambda t: html.escape(str(t), quote=True)  # noqa: E731
        extra = ""
        if fout:
            extra += f"<p class=fout role=alert>{esc(fout)}</p>"
        if gekozen in status.KEUZES:
            extra += (f"<p class=ok role=status>Keuze '{esc(gekozen)}' vastgelegd — MediaGuard "
                      "verwerkt dit direct en start door; deze pagina ververst vanzelf.</p>")
        # buiten het slot (PostgreSQL), en alleen als er iets te kiezen is
        beheerder = not gekozen and self._wacht_met_keuzes() is not None and self._beheerder()
        with self._lock:
            wacht = self._wacht_met_keuzes()
            if wacht is not None and not gekozen:
                self._actueel(wacht)
                extra += self._formulier(wacht, esc, beheerder)
        page = self.body.replace(b"</body>", (_STIJL + extra).encode() + b"</body>", 1)
        if gekozen in status.KEUZES:  # verversen naar /, niet steeds dezelfde bevestiging
            page = page.replace(b"content=15>", b"content='5;url=/'>", 1)
        elif wacht is not None:  # niet verversen terwijl iemand typt
            page = page.replace(b"<meta http-equiv=refresh content=15>", b"", 1)
        return page

    def _formulier(self, wacht: dict, esc: Callable[[object], str], beheerder: bool) -> str:
        keuzes = [k for k in wacht["keuzes"] if k in KEUZE_UITLEG]
        kaarten = "".join(
            f"<label class=k><input type=radio name=keuze value=\"{esc(k)}\" required> "
            f"<b>{KEUZE_UITLEG[k][0]}</b> <code>{esc(k)}</code>"
            + ("<span class=tag>aanbevolen</span>" if k == "pg" else "")
            + f"<small>{KEUZE_UITLEG[k][1]}</small></label>" for k in keuzes)
        if any(k in INGRIJPEND for k in keuzes):
            kaarten += ("<label>Bevestiging voor " + " of ".join(
                f"'{esc(k)}'" for k in keuzes if k in INGRIJPEND) + ": typ de keuzenaam "
                "letterlijk over<input type=text name=bevestig_naam autocomplete=off></label>")
        if beheerder:
            aanmelden = ("<label>Gebruikersnaam (MediaGuard-beheerder)<input type=text "
                         "name=gebruikersnaam autocomplete=username required></label>"
                         "<label>Wachtwoord<input type=password name=wachtwoord "
                         "autocomplete=current-password required></label>")
        else:
            self._herstelcode()
            aanmelden = ("<label>Herstelcode (uit het containerlog)<input type=text "
                         "name=herstelcode autocomplete=off required></label>")
        return ("<form method=post action=/pg-keuze><h2>Kies hoe MediaGuard verdergaat</h2>"
                + kaarten + aanmelden
                + f"<input type=hidden name=csrf_token value=\"{esc(self._csrf)}\">"
                "<button type=submit>Keuze bevestigen</button></form>")

    # -- POST /pg-keuze -------------------------------------------------------------------------
    def verwerk(self, koppen, ip: str, body: bytes) -> tuple[int, str, str]:  # type: ignore[no-untyped-def]
        import hmac
        from urllib.parse import parse_qs, quote, urlsplit

        from mediaguard.pg import status

        if any(koppen.get(naam) is not None for naam in PROXYKOPPEN):
            return 403, ALLEEN_LAN, ""  # geen fout voor de rem: het TCP-adres is de proxy
        host = koppen.get("Host", "")
        fetch = koppen.get("Sec-Fetch-Site")
        if (fetch or "same-origin") not in ("same-origin", "none"):
            return 403, "Geweigerd: het verzoek komt niet van deze pagina.", ""
        # Met Referrer-Policy: same-origin stuurt een browser bij dit formulier een echte Origin.
        # 'null' (sandbox, data:-URL) alleen als de browser zelf same-origin meldt; dan Referer.
        bron = koppen.get("Origin")
        if bron == "null":
            if fetch != "same-origin":
                return 403, "Geweigerd: het verzoek komt niet van deze pagina.", ""
            bron = koppen.get("Referer")
        elif not bron:
            bron = koppen.get("Referer")
        if bron:
            delen = urlsplit(bron)
            if delen.scheme not in ("http", "https") or not host or delen.netloc != host:
                return 403, "Geweigerd: het verzoek komt niet van deze pagina.", ""
        if (koppen.get("Content-Type") or "").split(";")[0].strip().lower() != \
                "application/x-www-form-urlencoded":
            return 400, "Ongeldig verzoek.", ""
        try:
            velden = {k: v[0] for k, v in parse_qs(body.decode("utf-8"), strict_parsing=False,
                                                     max_num_fields=10).items()}
        except (UnicodeDecodeError, ValueError):
            return 400, "Ongeldig verzoek.", ""
        with self._post_lock:
            beheerder = self._beheerder()  # buiten _lock: PostgreSQL
            with self._lock:
                if self._te_vaak(ip, time.monotonic()):
                    return 429, ("Te veel mislukte pogingen; probeer het over een minuut "
                                 "opnieuw."), ""
                wacht = self._wacht_met_keuzes()
                if wacht is None:
                    return 409, "Er is op dit moment niets te kiezen.", ""
                vorige = self._sleutel
                self._actueel(wacht)
                if vorige != self._sleutel or not hmac.compare_digest(
                        velden.get("csrf_token", "").encode(), self._csrf.encode()):
                    self._fout(ip)
                    return 403, "De pagina is verouderd of ongeldig; laad haar opnieuw.", ""
                keuze = velden.get("keuze", "")
                if keuze not in wacht["keuzes"]:
                    return 400, "Kies een van de getoonde mogelijkheden.", ""
                if keuze in INGRIJPEND and velden.get("bevestig_naam", "").strip() != keuze:
                    return 400, (f"Typ ter bevestiging letterlijk '{keuze}' over; er is niets "
                                 "vastgelegd."), ""
                sleutel = self._sleutel
                if not beheerder:
                    invoer = re.sub(r"[\s-]", "", velden.get("herstelcode", "")).upper()
                    ok = self._code is not None and hmac.compare_digest(invoer.encode(),
                                                                        self._code.encode())
            if beheerder:  # PostgreSQL en scrypt buiten _lock (de pagina blijft bereikbaar)
                try:
                    ok = self.auth_verifier is not None and bool(self.auth_verifier(
                        velden.get("gebruikersnaam", ""), velden.get("wachtwoord", "")))
                except Exception:  # noqa: BLE001 - nooit een afgebroken verbinding
                    ok = False
            with self._lock:
                if not ok:
                    self._fout(ip)
                    return 401, "Onjuiste aanmelding of herstelcode; er is niets vastgelegd.", ""
                if self._sleutel != sleutel:  # intussen een ander conflict getoond
                    return 403, "De pagina is verouderd of ongeldig; laad haar opnieuw.", ""
                try:
                    code = status._kies(self.config, keuze)
                except OSError:
                    code = 1
                except ValueError:  # bv. een ongeldige PUID/PGID: niets vastgelegd
                    return 500, ("De keuze kon niet worden vastgelegd: PUID/PGID van de app is "
                                 "ongeldig. Controleer de instellingen van de app."), ""
                self._sleutel = None  # CSRF-token en herstelcode zijn verbruikt
                self._code = None
                if code != 0:
                    return 409, ("De keuze kon niet worden vastgelegd (de toestand is veranderd "
                                 "of /config is niet schrijfbaar); laad de pagina opnieuw."), ""
        print(f"[mediaguard] keuze '{keuze}' vastgelegd via de webpagina", flush=True)
        if self.wakeup is not None:
            self.wakeup.set()
        return 303, "", f"/?keuze={quote(keuze)}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def main() -> int:  # pragma: no cover - integratie (scripts/aio-smoke.py)
    env = dict(os.environ)
    config = Path(env.get("MG_AIO_CONFIG", "/config"))
    if config.is_dir():
        # Twee bewakers mogen hun diensten nooit tegelijk op dezelfde appdata starten.
        with schema.startup_lock(config):
            return _run(env, config)
    return _run(env, config)


def prepare_runtime(config: Path, web_state: Path, owner: tuple[int, int],
                    *, recovering: bool) -> None:
    """Maak de vluchtige statusmap en bestaande bewakerlog schrijfbaar voor de app."""
    runtime = Path(HEALTH_FILE).parent
    runtime.mkdir(parents=True, exist_ok=True, mode=0o755)
    os.chown(runtime, *owner)
    os.chmod(runtime, 0o755)
    web_state.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    if recovering:
        return
    logs = config / "logs"
    try:
        logs.mkdir(exist_ok=True, mode=0o750)
        directory = os.open(logs, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return  # logging naar stdout blijft beschikbaar, ook op een dataset zonder schrijfrecht
    try:
        if os.fstat(directory).st_uid == 0:
            os.fchown(directory, *owner)
        for name in ("supervisor.log", "supervisor.log.1"):
            with contextlib.suppress(OSError):
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                try:
                    entry = os.fstat(fd)
                    if stat.S_ISREG(entry.st_mode) and entry.st_uid == 0 and entry.st_nlink == 1:
                        os.fchown(fd, *owner)
                finally:
                    os.close(fd)
    except OSError:
        pass  # logging naar stdout blijft beschikbaar
    finally:
        os.close(directory)


def _run(env: dict[str, str], config: Path) -> int:  # pragma: no cover - integratie
    try:
        uid, gid = app_identity(env)
    except ValueError as exc:
        print(f"[mediaguard] Rechtenwissel mislukt: {exc}", flush=True)
        return 1
    if not env.get("MG_HOST"):
        env["MG_AIO_LAN_IP"] = detect_lan_ip()
    os.environ["MG_UID"], os.environ["MG_GID"] = str(uid), str(gid)
    print(f"[mediaguard] MediaGuard Ultimate {__import__('mediaguard').__version__} start",
          flush=True)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    web_state = Path(env.get("MG_AIO_WEB_STATE", WEB_STATE))
    launcher: WebLauncher | None = None
    with contextlib.ExitStack() as cleanup:
        try:
            warnings = None
            if os.geteuid() == 0:
                groups = _dri_groups()
                web_uid, web_gid = web_identity(env)
                if (not all(0 < value < 2**32 - 1 for value in (uid, gid, web_uid, web_gid))
                        or web_uid == uid or web_gid in {gid, *groups}):
                    raise ValueError("ongeldige of overlappende app- en webidentiteit")
                warnings = prepare_start(env, config, (uid, gid))
                prepare_runtime(config, web_state, (uid, gid),
                                recovering=bool(env.get(schema.AIO_RECOVERY_ENV)))
                web = next(spec for spec in build_specs(env) if spec.name == "web")
                launcher = WebLauncher(web.start_command(), web.env, web.cwd,
                                       _demote(web_uid, web_gid, []))
                cleanup.callback(launcher.close)
                restrict_process(uid, gid, tuple(groups))
            else:
                restrict_process(uid, gid)
        except (KeyError, OSError, ValueError, subprocess.SubprocessError) as exc:
            print(f"[mediaguard] Rechtenwissel mislukt: {exc}", flush=True)
            return 1
        return _run_services(env, config, stop, web_state, launcher, warnings)


def _run_services(env: dict[str, str], config: Path, stop: threading.Event,
                  web_state: Path, launcher: WebLauncher | None,
                  warnings: list[str] | None) -> int:
    fallback: _ProblemServer | None = None
    wakeup = threading.Event()  # een keuze op de probleempagina wekt pg_fase direct
    controleer, heeft_beheerder = _pg_beheerders(env)

    def probleemserver() -> _ProblemServer:
        return _ProblemServer(_env_int(env, "MG_WEB_PORT", 30080), config=config,
                              auth_verifier=controleer, has_admin_fn=heeft_beheerder,
                              wakeup=wakeup)

    while True:
        if stop.is_set():
            break
        if warnings is None:
            warnings = prepare_start(env, config, None)
        for warning in warnings:
            print(f"[mediaguard] LET OP: {warning}", flush=True)
        if env.get(schema.AIO_RECOVERY_ENV) or (
            not env.get("MG_AIO_SCHEMA_CHECK_FAILED") and ready(env)
        ):
            break
        if fallback is None:
            try:
                fallback = probleemserver()
            except OSError as exc:
                print(f"[mediaguard] probleempagina niet beschikbaar: {exc}", flush=True)
        if fallback is not None:
            fallback.body = problem_page(warnings or ["De appdata-map (/config) is niet "
                                                      "schrijfbaar voor gebruiker apps (568)."])
        reden = ("een geldige schemavoorcontrole" if env.get("MG_AIO_SCHEMA_CHECK_FAILED")
                 else "schrijfrechten")
        print(f"[mediaguard] wacht op {reden}; nieuwe poging over 30s", flush=True)
        if stop.wait(30):
            break
        warnings = None
    if stop.is_set():
        if fallback is not None:
            fallback.close()
        return 0
    # Ontbrekende kernelondersteuning moet vóór de eerste migratie blijken.
    probe = subprocess.run(
        [sys.executable, "-I", str(Path(__file__).with_name("aio_access.py")), str(config),
         env.get("MG_AIO_WORK", "/work"), env.get("MG_AIO_DATA", "/data")], check=False,
    )
    if probe.returncode:
        print("[mediaguard] Procesafscherming voor de kernsleutels niet beschikbaar.", flush=True)
        return 1

    def show(problem: str) -> None:
        nonlocal fallback
        if fallback is None:
            with contextlib.suppress(OSError):
                fallback = probleemserver()
        if fallback is not None:
            fallback.body = problem_page([problem])
            fallback.bereid_voor()  # herstelcode meteen in het log (MG-149 M2)

    # Op PostgreSQL (token) blijkt een te nieuw schema pas na de start van PostgreSQL; tot dan
    # schrijft de vroege supervisor niets in /config (herstelmodus raakt /config niet aan).
    op_pg = any(map(os.path.lexists, schema.pg_status_files(config / "core")))
    early = Supervisor([], None, None, shutdown=stop, stop_budget=stop_budget(env),
                       log_path=None if env.get(schema.AIO_RECOVERY_ENV) or op_pg
                       else config / "logs" / "supervisor.log")
    if op_pg and not env.get(schema.AIO_RECOVERY_ENV):
        early.uitgesteld = []
    try:
        # S7d: te nieuw SQLite-schema vóór de omzetting (geen token, herstelmodus "1"): PostgreSQL
        # is dan niet nodig en niet voorbereid (geen wachtwoorden). Alleen de schemamelding, nooit
        # een PG-fout met de keuze 'cluster-weggooien'.
        pg = (None if env.get(schema.AIO_RECOVERY_ENV) == "1"
              else postgres_tot_gezond(env, config, stop, show, early, wakeup=wakeup))
        if pg is not None and not stop.is_set():
            pg = pg_fase(env, config, stop, show, early, pg, wakeup=wakeup)
            if pg is not None:
                env[PG_FLAG] = os.environ[PG_FLAG] = "1"
        if stop.is_set():
            if fallback is not None:
                fallback.close()
            return 0
        code = _run_after_postgres(env, config, stop, web_state, launcher, fallback, show, pg,
                                   vroeg=early)
    finally:
        if not env.get(schema.AIO_RECOVERY_ENV):  # bv. PostgreSQL start niet: regels bewaren
            early.schrijf_uitgesteld(config / "logs" / "supervisor.log")
        # Na een vroege terugkeer (fout, stop) draait PostgreSQL nog: netjes stoppen.
        if any(spec.proc is not None and spec.proc.poll() is None for spec in early.specs):
            early.stop()
    return code


def start_postgres(env: dict[str, str], early: Supervisor, *,
                   omzetting: bool = False) -> Spec | None:
    """Start PostgreSQL vóór de kern (ontwerp MG-140 §2.3) en zet rollen en rechten gelijk.
    ``None``: geen PostgreSQL in dit image. Anders de dienst; ``start_error`` is leeg als
    PostgreSQL gezond is en de rollen kloppen, anders de reden (harde fout: de bewaker wacht met
    de probleempagina, :func:`postgres_tot_gezond`)."""
    from mediaguard.pg.cluster import Cluster

    cluster = Cluster.from_env(env)
    if not cluster.available():
        print(f"[mediaguard] PostgreSQL ontbreekt in dit image ({cluster.bin}); niet gestart",
              flush=True)
        return None
    pg = next(spec for spec in build_specs(env) if spec.name == "postgres")
    if omzetting:
        pg.before_start = lambda stop: cluster.prepare(stop, omzetting=True)
    early.specs = [pg]
    early.start(pg)
    problem = pg.start_error
    if pg.proc is not None:
        if early.wait_check(pg, pg.ready_wait):
            try:
                cluster.ensure_roles()
                pg.start_error = ""
                return pg
            except Exception as exc:  # noqa: BLE001 - harde fout met reden
                pg.start_error = f"rollen en rechten in PostgreSQL zetten mislukte: {exc}"
                return pg
        if early.shutdown.is_set():
            return pg
        last = (list(pg.recent) or ["geen uitvoer"])[-1].strip()[:300]
        problem = f"PostgreSQL start niet (laatste melding: {last})"
        stop_postgres(pg)
    pg.start_error = problem or "PostgreSQL start niet"
    early.log(f"LET OP: {pg.start_error}; nieuwe poging over 30s")
    return pg


OMZET_WACHT_MIN, OMZET_WACHT_MAX = 30, 900
EXPORT_KLAAR = ("Export klaar: de gegevens staan nu in de SQLite-database van MediaGuard 1.3.8. "
                "Zet de image-tag op 1.3.8 en start de app opnieuw. De diensten van 1.4.0 starten "
                "niet meer; start u toch weer 1.4.0, dan wordt de export ingetrokken.")


def stop_postgres(pg: Spec) -> None:
    if pg.proc is not None and pg.proc.poll() is None:
        # SIGINT is PostgreSQL 'fast shutdown': verbindingen worden beëindigd en een schoon
        # checkpoint wordt geschreven. Houd dit pad eveneens binnen Docker's standaardstop.
        Supervisor._terminate(pg.proc, grace=8.0, sig=pg.stop_signal)
    pg.proc = None
    pg.next_start = time.monotonic() + 30


def postgres_tot_gezond(env: dict[str, str], config: Path, stop: threading.Event, show,
                        early: Supervisor, *, wakeup: threading.Event | None = None
                        ) -> Spec | None:
    """PostgreSQL gezond, of wachten met de probleempagina (elke 30 s een nieuwe poging).
    Zonder PostgreSQL in het image: ``None`` als er nog niets is omgezet, anders wachten."""
    from mediaguard.pg import status

    while not stop.is_set():
        _cluster_bewaren_op_verzoek(env, config)
        pg = start_postgres(env, early)
        if pg is None:
            if not any(map(os.path.lexists, schema.pg_status_files(config / "core"))):
                # shortcut: het upgradebewijs start de kern van deze commit op de vorige runtime
                # zonder PostgreSQL; de kern blijft dan op SQLite. Hard vanaf S8.
                return None
            problem = ("de gegevens zijn omgezet naar PostgreSQL, maar PostgreSQL ontbreekt in "
                       "dit image. Gebruik het image van MediaGuard 1.4.0 of nieuwer.")
        elif not pg.start_error:
            return pg
        else:
            problem = pg.start_error
            stop_postgres(pg)
            if not any(map(os.path.lexists, schema.pg_status_files(config / "core"))):
                _toon_keuze_cluster_weggooien(config, f"PostgreSQL start niet: {problem}")
                problem += (". Er ligt geen omzettingstoken: alleen als u zeker weet dat de "
                            "SQLite de stand is die u wilt houden, kies 'cluster-weggooien' (het "
                            "cluster wordt bewaard onder een andere naam). "
                            + status.keuze_hint(("cluster-weggooien",)))
        show(f"PostgreSQL: {problem}")
        print(f"[mediaguard] LET OP: {problem}; de diensten starten niet, nieuwe poging over "
              "30s", flush=True)
        if _wacht(stop, wakeup, 30):
            break
    return None


def pg_fase(env: dict[str, str], config: Path, stop: threading.Event, show,
            early: Supervisor, pg: Spec, *, wakeup: threading.Event | None = None
            ) -> Spec | None:
    """De toestandsmachine van §3.3 vóór de diensten. De PostgreSQL-dienst: de kern draait op
    PostgreSQL; ``None``: gestopt.
    Probleem of conflict: probleempagina, diensten starten niet, elke 30 s opnieuw (ook een
    vastgelegde keuze via de webpagina (wekt direct via ``wakeup``) of
    ``/opt/venv/bin/python -m mediaguard.pg.status kies …``). Een mislukte omzetting met
    dezelfde reden en bron: oplopend 30 s → 15 min."""
    from mediaguard.pg import status
    from mediaguard.pg.cluster import Cluster

    cluster = Cluster.from_env(env)
    vorige_fout: tuple[str, object] | None = None
    wacht = OMZET_WACHT_MIN
    while not stop.is_set():
        keuze = status.lees_keuze(config)
        pauze = 30
        try:
            # S7b: een onderbroken terugzetting eerst afmaken of opruimen (nooit omzetten)
            from mediaguard.maintenance.bundle import herstel_afronden

            for line in herstel_afronden(cluster, config):
                print(f"[mediaguard] {line}", flush=True)
            besluit = status.beslis(config, cluster, keuze)
        except Exception as exc:  # noqa: BLE001 - nooit de bewaker laten vallen, niets wissen
            besluit = status.Besluit("probleem", f"de toestand van de omzetting is niet vast te "
                                     f"stellen: {type(exc).__name__}: {str(exc)[:300]}")
        for line in besluit.log:
            print(f"[mediaguard] {line}", flush=True)
        if besluit.soort == "pg":
            return pg
        if besluit.soort == "omzetten":
            problem, pg = omzetten(env, config, stop, early, pg)
            if problem is None:
                vorige_fout, wacht = None, OMZET_WACHT_MIN
                continue  # opnieuw beslissen: nu met token
            # Een vaste fout (NUL, type, FK …) niet elke 30 s herhalen: oplopend tot 15 min,
            # en weer 30 s zodra de reden of de bron verandert.
            fout = (problem, status.sqlite_identiteit(config))
            wacht = min(wacht * 2, OMZET_WACHT_MAX) if fout == vorige_fout else OMZET_WACHT_MIN
            vorige_fout, pauze = fout, wacht
            besluit = status.Besluit("probleem", f"{problem} Volgende poging over "
                                     f"{_duur(wacht)} (oplopend tot 15 min zolang de fout "
                                     "gelijk blijft).")
        elif besluit.soort == "weggooien":
            stop_postgres(pg)  # postgres_tot_gezond bewaart het cluster en start een nieuw
            pauze = 0
        if pauze:
            show(besluit.reden)
            print(f"[mediaguard] LET OP: {besluit.reden}", flush=True)
        if _wacht(stop, wakeup, pauze):
            break
        if pg.proc is None or pg.proc.poll() is not None:
            # na een mislukte omzetting of een gekozen nieuw cluster: eerst weer gezond
            if (nieuw := postgres_tot_gezond(env, config, stop, show, early,
                                             wakeup=wakeup)) is None:
                break
            pg = nieuw
    return None


def _cluster_bewaren_op_verzoek(env: dict[str, str], config: Path) -> None:
    """Keuze 'cluster-weggooien' (§3.3): alleen zonder tokenbestanden en met PostgreSQL
    gestopt. Het cluster wordt niet gewist maar hernoemd naar ``data.bewaard-<tijd>``; daarna
    maakt initdb een nieuw cluster en volgt een nieuwe omzetting van de onaangeroerde bron."""
    from mediaguard.pg import status
    from mediaguard.pg.cluster import Cluster

    keuze = status.keuze_naam(status.lees_keuze(config), None, status.sqlite_identiteit(config))
    wacht = status.lees_wacht(config) or {}
    if keuze != "cluster-weggooien" or keuze not in (wacht.get("keuzes") or []):
        return
    status.wis_keuze(config)
    status.wis_wacht(config)
    if any(map(os.path.lexists, schema.pg_status_files(config / "core"))):
        print("[mediaguard] keuze 'cluster-weggooien' genegeerd: er ligt een omzettingstoken",
              flush=True)
        return
    cluster = Cluster.from_env(env)
    if os.path.lexists(cluster.data):
        bewaard = cluster.base / f"data.bewaard-{status.tijdlabel()}"
        os.rename(cluster.data, bewaard)
        print(f"[mediaguard] het cluster is bewaard als {bewaard}; opnieuw omzetten", flush=True)


def _toon_keuze_cluster_weggooien(config: Path, reden: str) -> None:
    from mediaguard.pg import status

    status.schrijf_wacht(config, status.Besluit("probleem", reden, keuzes=("cluster-weggooien",)),
                         status.sqlite_identiteit(config))


def _duur(seconden: int) -> str:
    return f"{seconden // 60} min" if seconden >= 60 else f"{seconden} s"


def omzetten(env: dict[str, str], config: Path, stop: threading.Event, early: Supervisor,
             pg: Spec) -> tuple[str | None, Spec]:
    """De omzetting als subproces (uid van de bewaker, nice/ionice), met PostgreSQL in de
    omzettingsconfiguratie; daarna weer de normale configuratie en de rollen. Geeft (reden of
    ``None``, de PostgreSQL-dienst) terug. Bij een reden is er niets gewist en de bron heel."""
    print("[mediaguard] omzetting naar PostgreSQL begint (eenmalig); de diensten starten "
          "daarna", flush=True)
    stop_postgres(pg)
    omz = start_postgres(env, early, omzetting=True)
    try:
        if omz is None or omz.start_error:
            problem: str | None = ("PostgreSQL start niet in de omzettingsconfiguratie: "
                                   f"{omz.start_error if omz else 'ontbreekt'}")
        else:
            problem = _omzet_subproces(env, config, stop)
    finally:
        if omz is not None:
            stop_postgres(omz)
    if stop.is_set():
        return problem or "gestopt", pg
    normaal = start_postgres(env, early)
    if normaal is None:
        return "PostgreSQL ontbreekt na de omzetting", pg
    if normaal.start_error and problem is None:
        problem = f"PostgreSQL start niet na de omzetting: {normaal.start_error}"
    return problem, normaal


def _omzet_subproces(env: dict[str, str], config: Path, stop: threading.Event) -> str | None:
    from mediaguard.maintenance.preupdate import encoder_migrations

    code, reden = _pg_subproces(env, stop, "mediaguard.pg.omzetting", [
        "--config", str(config), "--work", env.get("MG_AIO_WORK", "/work"),
        "--encoder-migrations", str(encoder_migrations(env))])
    if code is None:
        return "omzetting onderbroken door een stop"
    if not code:
        return None
    return (f"{(reden or f'code {code}')[:500]}. Er is niets gewist; de SQLite-bron is "
            "onaangeroerd en 1.3.8 blijft bruikbaar. MediaGuard probeert het opnieuw en gaat "
            "verder waar het was.")


def _export_subproces(env: dict[str, str], config: Path, stop: threading.Event) -> str | None:
    """De exportmodus (§4.3) met de diensten gestopt: ``None`` = geslaagd. Na een fout of stop
    maakt de bewaker de export ongedaan (token ``export: null``); lukt dat niet, dan een
    uitzondering (de diensten starten dan niet)."""
    from mediaguard.maintenance.preupdate import encoder_migrations
    from mediaguard.pg import export
    from mediaguard.pg.cluster import Cluster

    try:
        export.schrijf_uitkomst(config, "bezig", "de diensten zijn gestopt; de export loopt")
    except OSError as exc:  # er is nog niets veranderd: gewoon weer starten op PostgreSQL
        return f"export niet begonnen: {exc}"
    code, reden = _pg_subproces(env, stop, "mediaguard.pg.export", [
        "--config", str(config), "--encoder-migrations", str(encoder_migrations(env))])
    if code == 0:
        export.schrijf_uitkomst(config, "klaar", EXPORT_KLAAR)
        return None
    fout = ("export onderbroken door een stop" if code is None
            else (reden or f"code {code}")[:500])
    for regel in export.ruim_op(config, Cluster.from_env(env)):
        print(f"[mediaguard] {regel}", flush=True)
    if export.voltooid(config):  # gestopt na het hoofdbestand: de export staat (§3.5)
        export.schrijf_uitkomst(config, "klaar", EXPORT_KLAAR)
        return None
    export.schrijf_uitkomst(config, "mislukt", f"{fout}. Er is niets veranderd; de app draait "
                            "verder op PostgreSQL.")
    return fout


def _pg_subproces(env: dict[str, str], stop: threading.Event, module: str,
                  args: list[str]) -> tuple[int | None, str]:
    """(exitcode of ``None`` na een stop, laatste regel van stderr)."""
    argv = [sys.executable, "-m", module, *args]
    for prefix in (["ionice", "-c2", "-n7"], ["nice", "-n", "10"]):
        if shutil.which(prefix[0]):
            argv = prefix + argv
    child_env = {**os.environ, **{k: v for k, v in env.items() if k.startswith("MG_")}}
    proc = subprocess.Popen(argv, env=child_env, stderr=subprocess.PIPE, text=True)  # noqa: S603
    err: list[str] = []
    reader = threading.Thread(target=lambda: err.append(proc.stderr.read() if proc.stderr
                                                        else ""), daemon=True)
    reader.start()
    while proc.poll() is None:
        if stop.wait(1):
            proc.terminate()  # hervatbaar: de volgende start gaat verder
            try:
                proc.wait(30)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            return None, ""
    reader.join(5)
    return proc.returncode, ((err[0] if err else "").strip().splitlines() or [""])[-1]


def specs_with_postgres(env: dict[str, str], pg: Spec | None) -> list[Spec]:
    """De diensten, met de vooraf gestarte PostgreSQL-dienst zelf (geen tweede exemplaar), of
    zonder postgres als het image geen PostgreSQL heeft."""
    return [pg if spec.name == "postgres" else spec for spec in build_specs(env)
            if spec.name != "postgres" or pg is not None]


PG_BEWAKER_MODULE = "mediaguard.maintenance.preupdate"


def voor_diensten_pg(env: dict[str, str], config: Path, stop: threading.Event, show) -> bool:
    """S7b, op PostgreSQL vóór de diensten (§5.1): wezen van een gestopte hersteltest weg, een
    in de app klaargezette terugzetting uitvoeren (database met een andere naam) en de dump
    vóór openstaande PG-migraties. Lukt die dump niet, dan geen migratie en geen diensten:
    probleempagina, elke 30 s opnieuw. ``False``: gestopt."""
    from mediaguard.maintenance import restore_trial
    from mediaguard.maintenance.preupdate import encoder_migrations

    werk = Path(env.get("MG_AIO_WORK", "/work"))
    with contextlib.suppress(OSError):
        for line in restore_trial.ruim_op_bij_start(werk / restore_trial.TEST_MAP):
            print(f"[mediaguard] hersteltest: {line}", flush=True)
    args = ["--config", str(config), "--work", str(werk),
            "--encoder-migrations", str(encoder_migrations(env))]
    code, reden = _pg_subproces(env, stop, PG_BEWAKER_MODULE, ["pg-terugzetten", *args])
    if code is None:
        return False
    if code:
        print(f"[mediaguard] LET OP: terugzetten gaf een fout: {reden}", flush=True)
    if not _na_terugzetten_pg(env, config, stop, show):
        return False
    while True:
        code, reden = _pg_subproces(env, stop, PG_BEWAKER_MODULE,
                                    ["pg-dump-voor-migraties", *args])
        if code is None:
            return False
        if code == 0:
            return True
        if code == schema.EXIT_CODE:  # te nieuw schema: herstelmodus zoals op SQLite (S7d)
            env[schema.AIO_RECOVERY_ENV] = "1"
            print(f"[mediaguard] LET OP: {schema.MESSAGE}", flush=True)
            return True
        tekst = (f"De back-up vóór de databasemigratie is mislukt: {reden[:300]}. De migratie "
                 "en de diensten starten niet; de gegevens zijn ongewijzigd. MediaGuard "
                 "probeert het elke 30 s opnieuw (maak zo nodig ruimte vrij in /config).")
        show(tekst)
        print(f"[mediaguard] LET OP: {tekst}", flush=True)
        if stop.wait(30):
            return False


def _na_terugzetten_pg(env: dict[str, str], config: Path, stop: threading.Event,
                       show) -> bool:
    """Na het terugzetten, vóór de diensten: een onderbroken afronding (rechten, token) afmaken
    en opnieuw beslissen. Alleen bij "pg" starten de diensten; anders de probleempagina en elke
    30 s opnieuw (nooit diensten met een verkeerd token of zonder rechten). ``False``: gestopt."""
    from mediaguard.maintenance.bundle import herstel_afronden
    from mediaguard.pg import status
    from mediaguard.pg.cluster import Cluster

    cluster = Cluster.from_env({**env, "MG_AIO_CONFIG": str(config)})
    while True:
        try:
            for line in herstel_afronden(cluster, config):
                print(f"[mediaguard] {line}", flush=True)
            besluit = status.beslis(config, cluster, status.lees_keuze(config))
            if besluit.soort == "pg":
                return True
            tekst = f"Na het terugzetten: {besluit.reden}"
        except Exception as exc:  # noqa: BLE001 - het journaal blijft; opnieuw proberen
            tekst = (f"Het terugzetten is omgewisseld, maar het afronden (rechten en token) "
                     f"mislukt: {type(exc).__name__}: {str(exc)[:300]}. De diensten starten "
                     "niet; MediaGuard probeert het elke 30 s opnieuw (maak zo nodig ruimte "
                     "vrij in /config).")
        show(tekst)
        print(f"[mediaguard] LET OP: {tekst}", flush=True)
        if stop.wait(30):
            return False


def _run_after_postgres(env: dict[str, str], config: Path, stop: threading.Event,
                        web_state: Path, launcher: WebLauncher | None,
                        fallback: _ProblemServer | None, show, pg: Spec | None,
                        vroeg: Supervisor | None = None) -> int:
    on_pg = env.get(PG_FLAG) == "1"
    if on_pg:
        # Na het token opent 1.4.0 de live SQLite nooit meer (§3.1): geen herstelset, geen
        # SQLite-migratie, geen live lezer en geen SQLite-terugzetting. De kern migreert PG zelf.
        from mediaguard.arr import dbschema

        if not env.get(schema.AIO_RECOVERY_ENV) and not voor_diensten_pg(env, config, stop,
                                                                          show):
            if fallback is not None:
                fallback.close()
            return 0  # gestopt tijdens het terugzetten of het wachten op de dump
        if not env.get(schema.AIO_RECOVERY_ENV):  # herstelmodus: de forks starten niet
            for line in dbschema.repair_bundled(config, FORKS):
                print(f"[mediaguard] {line}", flush=True)
    elif not env.get(schema.AIO_RECOVERY_ENV):
        try:
            lines = start_core(env, config, stop, show)
        except RuntimeError as exc:
            print(f"[mediaguard] {exc}", flush=True)
            return 1
        if lines is None:  # gestopt tijdens het wachten op rechtenherstel
            if fallback is not None:
                fallback.close()
            return 0
        for line in lines:
            print(f"[mediaguard] {line}", flush=True)
        # de forks draaien nog niet: alleen nu mag hun database worden hersteld
        from mediaguard.arr import dbschema

        for line in dbschema.repair_bundled(config, FORKS):
            print(f"[mediaguard] {line}", flush=True)
    if fallback is not None:
        fallback.close()
    recovering = bool(env.get(schema.AIO_RECOVERY_ENV))
    logs_dir = config / "logs"
    if not recovering:
        with contextlib.suppress(OSError):
            logs_dir.mkdir(parents=True, exist_ok=True, mode=0o750)  # niet voor de web-gebruiker
        if vroeg is not None:
            vroeg.schrijf_uitgesteld(logs_dir / "supervisor.log")
    specs = specs_with_postgres(env, pg)
    probleem: list[_ProblemServer] = []

    def toon(tekst: str) -> None:  # pragma: no cover - netwerk; de web-dienst is gestopt
        if not probleem:
            with contextlib.suppress(OSError):
                probleem.append(_ProblemServer(_env_int(env, "MG_WEB_PORT", 30080)))
        if probleem:
            probleem[0].body = problem_page([tekst])

    from mediaguard.pg import export

    sup = Supervisor(
        specs, None, None,
        state_path=None if recovering else config / "core" / "supervisor.json",
        health_path=Path(env.get("MG_AIO_HEALTH_FILE") or HEALTH_FILE),
        log_path=None if recovering else logs_dir / "supervisor.log", config_dir=config,
        web_state_path=web_state, web_launcher=launcher, shutdown=stop,
        stop_budget=stop_budget(env), schema_recovery=recovering,
        exportverzoek=config.joinpath(*export.VERZOEK) if on_pg and not recovering else None,
        exporteer=lambda: _export_subproces(env, config, stop), toon=toon,
    )
    if launcher is not None:
        web = next(spec for spec in specs if spec.name == "web")
        threading.Thread(target=sup._pump, args=(web, launcher.worker.stdout), daemon=True).start()
    if not recovering:
        (config / "core" / "hookguard").mkdir(parents=True, exist_ok=True, mode=0o700)
    code = sup.run()
    for server in probleem:  # pragma: no cover - netwerk
        server.close()
    # alle diensten zijn nu gestopt: een in de app klaargezette terugzetting omwisselen
    from mediaguard.maintenance.preupdate import config_locks, encoder_migrations

    if env.get(schema.AIO_RECOVERY_ENV) == "pg" or on_pg:
        # op PG nooit een SQLite-omwisseling; een klaargezette terugzetting volgt bij de start
        # (voor_diensten_pg), met PostgreSQL al gezond en de diensten nog gestopt
        return code
    with config_locks(config):
        for line in apply_staged_restore(config, None, encoder_migrations(env)):
            print(f"[mediaguard] {line}", flush=True)
    return code


def apply_staged_restore(config: Path, owner: tuple[int, int] | None,
                         migrations: Path | None = None, *,
                         before_start: bool = False) -> list[str]:
    """Alleen als geen enkele dienst draait (bij de start of na het stoppen)."""
    from mediaguard.maintenance import preupdate

    try:
        result = preupdate.apply_staged(config / "core", owner, av1_migrations=migrations,
                                        keep_on_error=True)
    except Exception as exc:
        if before_start:
            raise RuntimeError(f"terugzetten mislukt: {exc}") from exc
        return [f"terugzetten mislukt: {exc}"]
    if result is None:
        if before_start and (config / "core" / preupdate.STAGE_MARKER).exists():
            raise RuntimeError("de terugzetmarkering is onleesbaar; diensten zijn niet gestart")
        return []
    if not result.get("ok"):
        if before_start:
            raise RuntimeError(f"terugzetten niet gedaan: {result.get('error')}")
        return [f"terugzetten niet gedaan: {result.get('error')}"]
    return [f"back-up {result.get('set')} teruggezet ({', '.join(result.get('files') or [])}); "
            f"de vorige databases staan in {result.get('previous')}"]


def _converted(core: Path) -> bool:
    """De bewaker draait dan al als app-gebruiker (restrict_process): de SQLite-rij lezen mag."""
    from mediaguard.maintenance import preupdate

    try:
        preupdate.check_pg(core)
    except schema.ConvertedToPg:
        return True
    return False


def _preupdate(command: str, config: Path, encoder_migrations: Path,
               owner: tuple[int, int] | None) -> Path | None:
    from mediaguard import __version__
    from mediaguard.db import MIGRATIONS_DIR
    from mediaguard.maintenance import preupdate

    if owner is not None and os.geteuid() == 0:  # pragma: no cover - vereist root
        if command == "inspect" and not preupdate.requires_inspection(config):
            return None  # lege dataset: bootstrap mag de mappen eerst toegankelijk maken
        # SQLite kan bij lezen WAL-hulpbestanden openen. Die horen van de app-gebruiker te zijn.
        argv = [
            sys.executable, "-m", "mediaguard.maintenance.preupdate", command,
            "--config", str(config), "--core-migrations", str(MIGRATIONS_DIR),
            "--encoder-migrations", str(encoder_migrations),
        ]
        if command not in ("inspect", "pg-guard"):
            argv += ["--version", __version__]
        proc = subprocess.run(  # noqa: S603 - vaste argv
            argv, capture_output=True, text=True, timeout=None if command == "upgrade" else 3600,
            preexec_fn=_demote(owner[0], owner[1], []), check=False,
        )
        if proc.returncode == schema.EXIT_CODE_PG:
            print(f"[mediaguard] {proc.stderr.strip()[-300:]}", flush=True)  # reden uit pg_guard
            raise schema.ConvertedToPg()
        if proc.returncode == schema.EXIT_CODE:
            raise schema.SchemaTooNew()
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip()[-300:] or f"code {proc.returncode}")
        line = proc.stdout.strip()
        return Path(line) if line and command not in ("inspect", "pg-guard") else None
    if command == "pg-guard":
        preupdate.pg_guard(config)
        return None
    if command == "inspect":
        preupdate.inspect_schema(config, encoder_migrations=encoder_migrations)
        return None
    return preupdate.snapshot_before_start(
        config, core_migrations=MIGRATIONS_DIR, encoder_migrations=encoder_migrations,
        app_version=__version__, owner=owner, migrate_core=command == "upgrade",
    )


def prepare_start(env: dict[str, str], config: Path,
                  owner: tuple[int, int] | None) -> list[str]:
    """Controleer beide databases vóór de bootstrap. Alleen klaargezet herstel mag ingrijpen."""
    from mediaguard.maintenance import preupdate

    migrations = preupdate.encoder_migrations(env)
    with preupdate.config_locks(config):
        out: list[str] = []
        try:
            core = config / "core"
            if any(map(os.path.lexists, schema.pg_status_files(core))):
                from mediaguard.pg.cluster import Cluster

                if Cluster.from_env(env).available():
                    # 1.4.0: omgezet. De SQLite wordt niet meer geopend; de toestandsmachine
                    # (pg_fase) beslist na de start van PostgreSQL.
                    env.pop("MG_AIO_SCHEMA_CHECK_FAILED", None)
                    return [*out, *prepare(env)]
                raise RuntimeError("de gegevens zijn omgezet naar PostgreSQL, maar PostgreSQL "
                                   "ontbreekt in dit image")
            if any((core / name).exists() for name in (preupdate.STAGE_MARKER,
                                                       preupdate.COMMIT_ORIGIN)):
                out = apply_staged_restore(config, owner, migrations)
                # Open geen SQLite-lezer op een half verplaatste combinatie van database en WAL.
                if preupdate.swapping(core):
                    if preupdate.manual_choice_pending(core):
                        raise RuntimeError(preupdate.MANUAL_CHOICE)
                    raise RuntimeError("de begonnen omwisseling kon niet worden hervat")
            _preupdate("inspect", config, migrations, owner)
        except schema.ConvertedToPg:
            env[schema.AIO_RECOVERY_ENV] = "pg"
            return [*out, schema.PG_MESSAGE]
        except schema.SchemaTooNew:
            env[schema.AIO_RECOVERY_ENV] = "1"
            return [*out, schema.MESSAGE]
        except (OSError, RuntimeError, subprocess.TimeoutExpired, sqlite3.Error,
                preupdate.SetError) as exc:
            env["MG_AIO_SCHEMA_CHECK_FAILED"] = "1"
            return [*out, f"Schemavoorcontrole mislukt: {exc}"]
        env.pop("MG_AIO_SCHEMA_CHECK_FAILED", None)
        return [*out, *prepare(env)]


class RightsWait(RuntimeError):
    """Rechtenfout (EACCES/EPERM, te ruime ACL): wachten op herstel, niet crashen."""


def _rights_error(exc: BaseException | None) -> bool:
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, PermissionError) or (
                isinstance(exc, OSError) and exc.errno in (errno.EPERM, errno.EACCES)):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def start_core(env: dict[str, str], config: Path, stop: threading.Event,
               show) -> list[str] | None:
    """Back-up vóór de update en migratie. Bij een rechtenfout blijft de app in 'wacht op
    rechtenherstel' (geen gezondheidsbestand = unhealthy) en probeert ze het elke 30 s
    opnieuw, tot de rechten kloppen. ``None``: gestopt tijdens het wachten."""
    while True:
        try:
            return before_services(env, config, None, migrate_core=True)
        except RightsWait as exc:
            show(str(exc))
            print(f"[mediaguard] LET OP: {exc}", flush=True)
            print("[mediaguard] wacht op rechtenherstel; nieuwe poging over 30s", flush=True)
            if stop.wait(30):
                return None


def before_services(env: dict[str, str], config: Path,
                    owner: tuple[int, int] | None, *, migrate_core: bool = False) -> list[str]:
    """Verwerk klaargezet herstel en maak zo nodig een set vlak vóór het starten."""
    from mediaguard.maintenance import preupdate

    migrations = preupdate.encoder_migrations(env)
    env.pop("MG_PRE_UPDATE_SET", None)
    try:
        if any(map(os.path.lexists, schema.pg_status_files(config / "core"))):
            _preupdate("pg-guard", config, migrations, owner)  # vóór elk herstel
    except schema.ConvertedToPg:
        env[schema.AIO_RECOVERY_ENV] = "pg"
        return [schema.PG_MESSAGE]
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("controle van de omzetting naar 1.4.0 mislukt; diensten en migratie "
                           f"zijn niet gestart: {exc}") from exc
    with preupdate.config_locks(config):
        out = apply_staged_restore(config, owner, migrations, before_start=True)
    try:
        made = _preupdate("upgrade" if migrate_core else "snapshot", config, migrations, owner)
    except schema.ConvertedToPg:
        env[schema.AIO_RECOVERY_ENV] = "pg"
        return [*out, schema.PG_MESSAGE]
    except schema.SchemaTooNew:
        env[schema.AIO_RECOVERY_ENV] = "1"
        return [*out, schema.MESSAGE]
    except Exception as exc:
        kind = RightsWait if _rights_error(exc) else RuntimeError
        raise kind("back-up vóór de update mislukt; diensten en migratie zijn "
                   f"niet gestart: {exc}") from exc
    if made is not None:
        env["MG_PRE_UPDATE_SET"] = str(made)
        out.append(f"back-up vóór de update gemaakt: {made.name}")
    return out


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

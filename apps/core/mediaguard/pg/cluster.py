"""PostgreSQL 18 als dienst van de AIO-bewaker (ontwerp MG-140 §2.2-§2.5, stap S1).

Datamap ``/config/core/postgres/18/data``, binnen de privémap van de kern: forks, encoder en
hookwacht kunnen er via Landlock niet bij. Alleen een Unix-socket in ``/run/mediaguard/pg``, geen
TCP. Elke rol heeft een eigen wachtwoord in een libpq-passfile (0600) onder ``/config/secrets``;
een wachtwoord staat nooit in een DSN, een argument of het log.

De bewaker roept :meth:`Cluster.prepare` vóór elke start van ``postgres`` aan: mappen en rechten
controleren, een afgebroken ``initdb`` opruimen, zo nodig ``initdb`` in ``data.tmp`` plus
``rename``, en de configuratie opnieuw schrijven. Na de start zet :meth:`Cluster.ensure_roles`
database, rollen, schema's en leesrechten gelijk.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import shutil
import stat
import struct
import subprocess
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from mediaguard import nfs4_acl, schema

VERSIE = "18"
DATABASE = "mediaguard"
ADMIN = "mg_admin"
PG_BIN = Path("/usr/lib/postgresql/18/bin")
SOCKET_DIR = Path("/run/mediaguard/pg")
#: rol -> (submap, bestand) onder /config/secrets (ontwerp §2.4). Elk bestand is een passfile.
ROLLEN = {
    "mg_admin": ("core", "pg-admin"),
    "mg_core": ("core", "pg-core"),
    "mg_encode": ("encode", "pg"),
    "mg_hookguard": ("hookguard", "pg"),
}
#: Alleen-lezen tabellen per rol (§2.4). Een tabel die nog niet bestaat, krijgt het recht bij een
#: volgende start (de migraties maken de tabellen; tot S5 gebruikt de kern het cluster nog niet).
LEESRECHTEN = {
    "mg_core": ("encode.schema_versie",),
    "mg_encode": ("core.schema_migrations",),
    "mg_hookguard": ("core.system_state", "core.schema_migrations", "encode.schema_versie"),
}
SCHEMA_EIGENAAR = {"core": "mg_core", "encode": "mg_encode"}
SCHEMA_GEBRUIK = {"core": ("mg_encode", "mg_hookguard"), "encode": ("mg_core", "mg_hookguard")}
ZFS_SUPER_MAGIC = 0x2FC12FC2
INITDB_TIMEOUT_S = 600
#: libpq negeert keepalives op een Unix-socket; ze gelden alleen als er ooit een TCP-host komt.
#: De harde tijdsgrens van ping() en ensure_roles() ligt daarom aan de clientkant (_binnen).
KEEPALIVES = {"keepalives": "1", "keepalives_idle": "5", "keepalives_interval": "1",
              "keepalives_count": "3"}


class ClusterError(RuntimeError):
    """Het cluster kan (nog) niet starten; de bewaker toont de reden en probeert het opnieuw."""


class RechtenFout(PermissionError):
    """Eigenaar of rechten van een map of passfile kloppen niet: wacht op rechtenherstel."""


def config_text(socket_dir: Path, *, zfs: bool, omzetting: bool = False) -> str:
    """postgresql.conf volgens §2.5 (NAS met 4 GB gedeeld geheugen, doel < 150 MB RSS)."""
    if "'" in str(socket_dir) or "\\" in str(socket_dir):
        raise ClusterError(f"ongeldig socketpad: {socket_dir!r}")
    regels = {
        "listen_addresses": "''",
        "unix_socket_directories": f"'{socket_dir}'",
        "unix_socket_permissions": "0700",
        "password_encryption": "'scram-sha-256'",
        "shared_buffers": "64MB",
        "effective_cache_size": "256MB",
        "work_mem": "4MB",
        "maintenance_work_mem": "64MB" if omzetting else "32MB",
        "max_connections": "30",
        "superuser_reserved_connections": "3",
        "wal_buffers": "4MB",
        "max_wal_size": "512MB",
        "min_wal_size": "64MB",
        "wal_writer_delay": "50ms",
        "checkpoint_timeout": "15min",
        "checkpoint_completion_target": "0.9",
        # Besluit 2026-12-03: elke bevestigde commit staat op schijf (harde eis voortgang).
        "synchronous_commit": "on",
        "autovacuum_max_workers": "2",
        "autovacuum_work_mem": "16MB",
        "io_method": "worker",
        "io_workers": "2",
        "jit": "off",
        "huge_pages": "off",
        # vangnet; export en dump zetten het per sessie op 0
        "idle_in_transaction_session_timeout": "60s",
        "log_min_duration_statement": "2000",
        "log_lock_waits": "on",
        "deadlock_timeout": "1s",
        "logging_collector": "off",
    }
    if zfs:
        regels["full_page_writes"] = "off"  # ZFS schrijft nooit een halve pagina (copy-on-write)
    if omzetting:  # §3.2: eenmalige omzetting zonder WAL-archief
        regels |= {"wal_level": "minimal", "max_wal_senders": "0", "archive_mode": "off"}
    kop = "# Door de MediaGuard-bewaker geschreven bij elke start; wijzigingen gaan verloren.\n"
    return kop + "".join(f"{naam} = {waarde}\n" for naam, waarde in regels.items())


HBA_TEXT = ("# Door de MediaGuard-bewaker geschreven bij elke start: alleen de Unix-socket, "
            "met wachtwoord.\nlocal all all scram-sha-256\n")


def is_zfs(path: Path) -> bool:
    """``statfs`` meldt ZFS (``f_type`` is op amd64 en arm64 het eerste veld, een long)."""
    buf = ctypes.create_string_buffer(256)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.statfs(os.fsencode(path), buf) != 0:
        return False
    return struct.unpack_from("l", buf)[0] & 0xFFFFFFFF == ZFS_SUPER_MAGIC


def passfile_line(role: str, password: str) -> str:
    return f"*:*:*:{role}:{password}\n"


def read_password(path: Path, role: str) -> str:
    fields = path.read_text(encoding="ascii").strip().split(":", 4)
    if len(fields) != 5 or fields[3] != role or not fields[4].isalnum():
        raise ClusterError(f"passfile {path} is onleesbaar of hoort niet bij {role}")
    return fields[4]


def _quote(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


#: datamap -> draad van de lopende ping (hooguit één hangende draad per cluster)
_PINGS: dict[Path, threading.Thread] = {}


def _binnen(fn, timeout: float, *args, registreer: Path | None = None):
    """``fn(*args)`` in een daemon-draad met een harde grens: psycopg wacht op een Unix-socket
    zonder eigen time-out als de backend na de aanmelding zwijgt (bevroren of nagemaakt)."""
    uitkomst: list = []

    def draad() -> None:
        try:
            uitkomst.append((True, fn(*args)))
        except BaseException as exc:  # noqa: BLE001 - doorgeven aan de aanroeper
            uitkomst.append((False, exc))

    worker = threading.Thread(target=draad, daemon=True, name="mediaguard-pg")
    if registreer is not None:
        _PINGS[registreer] = worker
    worker.start()
    worker.join(timeout)
    if not uitkomst:
        raise TimeoutError(f"PostgreSQL antwoordde niet binnen {timeout:.0f}s")
    ok, waarde = uitkomst[0]
    if not ok:
        raise waarde
    return waarde


def _postgres_alive(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip() == "postgres"
    except OSError:
        return False


@dataclass(frozen=True)
class Cluster:
    config: Path
    bin: Path = PG_BIN
    socket_dir: Path = SOCKET_DIR

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Cluster:
        return cls(Path(env.get("MG_AIO_CONFIG") or "/config"),
                   Path(env.get("MG_PG_BIN") or PG_BIN),
                   Path(env.get("MG_PG_SOCKET_DIR") or SOCKET_DIR))

    @property
    def base(self) -> Path:
        return self.config / "core" / "postgres" / VERSIE

    @property
    def data(self) -> Path:
        return self.base / "data"

    @property
    def tmp(self) -> Path:
        return self.base / "data.tmp"

    def secret(self, role: str) -> Path:
        sub, name = ROLLEN[role]
        return self.config / "secrets" / sub / name

    def available(self) -> bool:
        return all((self.bin / name).is_file() for name in ("postgres", "initdb"))

    def argv(self) -> list[str]:
        return [str(self.bin / "postgres"), "-D", str(self.data)]

    def dsn(self, role: str, dbname: str = DATABASE, *, connect_timeout: int = 2) -> str:
        """Zonder wachtwoord: libpq leest het uit de passfile van de rol."""
        # require_auth: wie het socketpad overneemt (een fork met schrijfrecht op /run), krijgt
        # met cleartext/md5 of 'AuthenticationOk zonder wachtwoord' geen verbinding en geen
        # wachtwoord; libpq stuurt alleen een SCRAM-bewijs, nooit het wachtwoord zelf.
        parts = {"host": str(self.socket_dir), "dbname": dbname, "user": role,
                 "passfile": str(self.secret(role)), "connect_timeout": str(connect_timeout),
                 "require_auth": "scram-sha-256", **KEEPALIVES}
        return " ".join(f"{key}={_quote(value)}" for key, value in parts.items())

    # -- vóór elke start ----------------------------------------------------------------------
    def prepare(self, stop: threading.Event | None = None, *,
                omzetting: bool = False) -> list[str]:
        log: list[str] = []
        self._private_dir(self.base.parent)
        self._private_dir(self.base)
        self._private_dir(self.socket_dir)
        for role in ROLLEN:
            self._check_passfile(self.secret(role))
        if os.path.lexists(self.tmp):
            # Een harde stop tijdens initdb; daar staat nooit data in.
            shutil.rmtree(self.tmp)
            log.append("onvolledige initdb (data.tmp) opgeruimd")
        if os.path.lexists(self.data) and not (self.data / "PG_VERSION").is_file():
            if any(map(os.path.lexists, schema.pg_status_files(self.config / "core"))):
                raise ClusterError(
                    f"De PostgreSQL-datamap {self.data} is onvolledig (PG_VERSION ontbreekt), "
                    "terwijl de gegevens al zijn omgezet. MediaGuard wist niets en start niet; "
                    "zet de back-up terug of vraag om hulp met de supportbundel.")
            shutil.rmtree(self.data)
            log.append("datamap zonder PG_VERSION en zonder omzettingstoken opgeruimd")
        if not os.path.lexists(self.data):
            self._initdb(stop)
            log.append("PostgreSQL-cluster aangemaakt (initdb)")
        self._check_mode()
        self._write(self.data / "postgresql.conf",
                    config_text(self.socket_dir, zfs=is_zfs(self.base), omzetting=omzetting))
        self._write(self.data / "pg_hba.conf", HBA_TEXT)
        if self._stale_pid():
            log.append("verweesd postmaster.pid opgeruimd")
        return log

    def _private_dir(self, path: Path) -> None:
        with contextlib.suppress(FileExistsError):
            path.mkdir(mode=0o700)
        try:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            raise RechtenFout(f"{path} is geen gewone map: {exc}") from exc
        try:
            info = os.fstat(fd)
            if info.st_uid != os.geteuid():
                raise RechtenFout(f"{path} is van uid {info.st_uid}, verwacht {os.geteuid()}. "
                                  f"{nfs4_acl.fix(path)}")
            if stat.S_IMODE(info.st_mode) & 0o077:
                try:
                    os.fchmod(fd, 0o700)
                except OSError as exc:
                    # aclmode=restricted weigert chmod; een afschermende NFSv4-ACL volstaat.
                    if not nfs4_acl.check(fd, info, (os.geteuid(), os.getegid())):
                        raise RechtenFout(f"{path} heeft {stat.S_IMODE(info.st_mode):04o} en chmod "
                                          f"0700 mislukte ({exc.strerror}). "
                                          f"{nfs4_acl.fix(path)}") from exc
        finally:
            os.close(fd)

    def _check_passfile(self, path: Path) -> None:
        try:
            info = path.lstat()
        except FileNotFoundError as exc:
            raise RechtenFout(f"wachtwoordbestand {path} ontbreekt: de installatiestap kon het "
                              "niet aanmaken. Geef gebruiker apps (568) schrijfrechten op "
                              "/config/secrets.") from exc
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise RechtenFout(f"wachtwoordbestand {path} is geen gewoon bestand van uid "
                              f"{os.geteuid()}")
        if stat.S_IMODE(info.st_mode) & 0o077:
            # libpq negeert een passfile met groeps- of wereldrechten
            try:
                os.chmod(path, 0o600)
            except OSError as exc:
                raise RechtenFout(f"wachtwoordbestand {path} heeft "
                                  f"{stat.S_IMODE(info.st_mode):04o}; PostgreSQL eist 0600. "
                                  f"{nfs4_acl.fix(path)}") from exc

    def _initdb(self, stop: threading.Event | None = None) -> None:
        password = read_password(self.secret(ADMIN), ADMIN)
        argv = [str(self.bin / "initdb"), "-D", str(self.tmp), "-U", ADMIN,
                "--auth-local=scram-sha-256", "--auth-host=scram-sha-256",
                "--pwfile=/dev/stdin", "--data-checksums", "-E", "UTF8",
                "--locale-provider=builtin", "--builtin-locale=C.UTF-8", "--no-instructions"]
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C.UTF-8",
               "TZ": os.environ.get("TZ", "UTC")}
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,  # noqa: S603
                                stderr=subprocess.PIPE, text=True, env=env)
        out: list[str] = []
        try:
            # stdin/stderr in een draad: de wachtlus hieronder kijkt elke 0,2 s naar stop
            done = threading.Thread(
                target=lambda: out.append(proc.communicate(password + "\n")[1] or ""),
                daemon=True)
            done.start()
            deadline = time.monotonic() + INITDB_TIMEOUT_S
            while done.is_alive():
                if stop is not None and stop.is_set():
                    raise ClusterError("initdb gestopt: de container sluit af")
                if time.monotonic() > deadline:
                    raise ClusterError(f"initdb mislukt: geen antwoord binnen {INITDB_TIMEOUT_S} s")
                done.join(0.2)
            stderr = out[0] if out else ""
        except BaseException:
            proc.kill()
            proc.wait()
            shutil.rmtree(self.tmp, ignore_errors=True)
            raise
        if proc.returncode:
            shutil.rmtree(self.tmp, ignore_errors=True)
            raise ClusterError(f"initdb mislukt (code {proc.returncode}): "
                               f"{stderr.strip()[-300:]}")
        os.rename(self.tmp, self.data)
        fd = os.open(self.base, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def _check_mode(self) -> None:
        info = self.data.lstat()
        mode = stat.S_IMODE(info.st_mode)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or mode != 0o700:
            raise RechtenFout(f"de PostgreSQL-datamap {self.data} heeft {mode:04o} "
                              f"(uid {info.st_uid}); PostgreSQL eist 0700 van gebruiker "
                              f"{os.geteuid()}. {nfs4_acl.fix(self.data)}")

    @staticmethod
    def _write(path: Path, text: str) -> None:
        tmp = path.with_name(path.name + ".nieuw")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)

    def _stale_pid(self) -> bool:
        """Na een harde stop wijst postmaster.pid in een nieuwe container vaak naar een pid dat
        nu van een ander proces is; PostgreSQL weigert dan te starten."""
        pidfile = self.data / "postmaster.pid"
        try:
            first = pidfile.read_text(errors="replace").split("\n", 1)[0].strip()
        except FileNotFoundError:
            return False
        if first.isdigit() and _postgres_alive(int(first)):
            raise ClusterError(f"er draait nog een PostgreSQL-proces (pid {first}) op "
                               f"{self.data}")
        pidfile.unlink()
        return True

    # -- na de start --------------------------------------------------------------------------
    def ping(self, timeout: float = 2.0) -> bool:
        """``SELECT 1`` als mg_admin binnen ``timeout`` (+1 s); elke fout of time-out is 'niet
        gezond'. Hangt een vorige ping nog (bevroren backend), dan geen tweede draad erbij."""
        vorige = _PINGS.get(self.data)
        if vorige is not None and vorige.is_alive():
            return False
        try:
            return _binnen(self._select1, timeout + 1, timeout, registreer=self.data)
        except Exception:  # noqa: BLE001 - weg, bezig met crashherstel of hangend: ongezond
            return False

    def _select1(self, timeout: float) -> bool:
        import psycopg

        with psycopg.connect(self.dsn(ADMIN, "postgres", connect_timeout=max(1, round(timeout))),
                             autocommit=True,
                             options=f"-c statement_timeout={int(timeout * 1000)}") as conn:
            return conn.execute("SELECT 1").fetchone() == (1,)

    def wait_ready(self, timeout: float, stop: threading.Event | None = None,
                   alive=lambda: True) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and alive() and not (stop and stop.is_set()):
            if self.ping():
                return True
            time.sleep(0.5)
        return False

    def ensure_roles(self, timeout: float = 60.0) -> None:
        """Als :meth:`_ensure_roles`, met een harde tijdsgrens (TimeoutError)."""
        _binnen(self._ensure_roles, timeout)

    def _ensure_roles(self) -> None:
        """Database, rollen (wachtwoord uit de passfile, als SCRAM-verificatie verstuurd),
        schema's met eigenaar en de leesrechten van §2.4. Idempotent, bij elke start."""
        import psycopg
        from psycopg import sql

        with psycopg.connect(self.dsn(ADMIN, "postgres"), autocommit=True) as conn:
            if not conn.execute("SELECT 1 FROM pg_database WHERE datname = %s",
                                (DATABASE,)).fetchone():
                conn.execute(sql.SQL(
                    "CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8' "
                    "LOCALE_PROVIDER builtin BUILTIN_LOCALE 'C.UTF-8'").format(
                        sql.Identifier(DATABASE)))
            for role in ROLLEN:
                password = read_password(self.secret(role), role)
                verifier = conn.pgconn.encrypt_password(
                    password.encode(), role.encode(), b"scram-sha-256").decode()
                exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s",
                                      (role,)).fetchone()
                attrs = "" if role == ADMIN else (
                    " LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS")
                conn.execute(sql.SQL("{} ROLE {}" + attrs + " PASSWORD {}").format(
                    sql.SQL("ALTER" if exists else "CREATE"), sql.Identifier(role),
                    sql.Literal(verifier)))
        gebruikers = [role for role in ROLLEN if role != ADMIN]
        with psycopg.connect(self.dsn(ADMIN, DATABASE), autocommit=True) as conn, \
                conn.transaction():
            ident = sql.Identifier
            conn.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(
                ident(DATABASE)))
            conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                ident(DATABASE), sql.SQL(", ").join(map(ident, gebruikers))))
            # Bibliotheeksync gebruikt een sessielokale tabel voor grote id-lijsten. Dit
            # databankrecht wordt ook bij iedere herstart gezet, zodat clusters van vóór
            # 1.4.3 zonder handmatige ingreep worden hersteld.
            conn.execute(sql.SQL("GRANT TEMP ON DATABASE {} TO {}").format(
                ident(DATABASE), ident("mg_core")))
            conn.execute("REVOKE ALL ON SCHEMA public FROM PUBLIC")
            for naam, eigenaar in SCHEMA_EIGENAAR.items():
                conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {} AUTHORIZATION {}").format(
                    ident(naam), ident(eigenaar)))
                conn.execute(sql.SQL("ALTER SCHEMA {} OWNER TO {}").format(
                    ident(naam), ident(eigenaar)))
                conn.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                    ident(naam), sql.SQL(", ").join(map(ident, SCHEMA_GEBRUIK[naam]))))
            for role, tabellen in LEESRECHTEN.items():
                for tabel in tabellen:
                    if conn.execute("SELECT to_regclass(%s)", (tabel,)).fetchone()[0]:
                        conn.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(
                            ident(*tabel.split(".")), ident(role)))

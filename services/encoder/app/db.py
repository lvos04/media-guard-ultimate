"""Kleine SQLite-laag met genummerde, herhaalbare migraties."""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import re
import sqlite3
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, closing, contextmanager, suppress
from contextvars import ContextVar
from datetime import UTC, datetime
from importlib.util import find_spec
from pathlib import Path
from typing import Any

from app.config import Settings

SCHEMA_REASON = "schema_nieuwer"
SCHEMA_MESSAGE = ("database is van een nieuwere MediaGuard-versie; zet de bijpassende versie "
                  "of de set van vóór de update terug")
SCHEMA_EXIT = 79

LOGGER = logging.getLogger(__name__)
MIGRATION_NAME = re.compile(r"^(?P<version>\d{3})_[a-z0-9_]+\.sql$")
_locked = threading.local()


class MigrationError(RuntimeError):
    """Een migratiebestand is ongeldig of kon niet atomisch worden toegepast."""


class SchemaTooNew(MigrationError):
    def __init__(self) -> None:
        super().__init__(SCHEMA_MESSAGE)


#: Grenzen voor het mapslot (zelfde aanpak als ``mediaguard.schema._acquire`` in de kern; de
#: encoder kan dat pakket niet importeren). Op de event loop hooguit LOOP_LOCK_WAIT_S, daarna
#: FolderLockTimeout (API: 503 "bezig met onderhoud"); elders LOCK_TIMEOUT_S, met elke
#: LOCK_REPORT_S een waarschuwing met de houder. Migratie bij de start: INIT_LOCK_WAIT_S.
LOOP_LOCK_WAIT_S = 5.0
LOCK_TIMEOUT_S = 900.0
LOCK_REPORT_S = 60.0
INIT_LOCK_WAIT_S = 6 * 3600.0
_CORE_NOTE_PREFIX = "mediaguard-startslot-"  # notitie van de kern bij een exclusieve houder
_lock_wait: ContextVar[float | None] = ContextVar("mapslot_wacht", default=None)


class FolderLockTimeout(TimeoutError):
    """Het mapslot kwam niet vrij binnen de termijn; er is nog niets geschreven."""


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


@contextmanager
def _folder_lock(folder: Path, *, blocking: bool, shared: bool = False,
                 timeout: float | None = None) -> Iterator[None]:
    folder = folder.resolve()
    folders: set[Path] = getattr(_locked, "folders", set())
    _locked.folders = folders
    if folder in folders:
        yield
        return
    if timeout is None:
        timeout = _lock_wait.get() or (LOOP_LOCK_WAIT_S if _on_event_loop() else LOCK_TIMEOUT_S)
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        _acquire(fd, folder, fcntl.LOCK_SH if shared else fcntl.LOCK_EX, blocking, timeout)
        folders.add(folder)
        try:
            yield
        finally:
            folders.remove(folder)
    finally:
        os.close(fd)


def _acquire(fd: int, folder: Path, mode: int, blocking: bool, timeout: float) -> None:
    try:
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
        return
    except BlockingIOError:
        if not blocking:
            raise
    start = time.monotonic()
    report, delay = start + LOCK_REPORT_S, 0.005
    while True:
        time.sleep(delay)
        delay = min(2 * delay, 0.1)
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            pass
        now = time.monotonic()
        if now - start >= timeout:
            text = _holder_text(fd)
            LOGGER.error("mapslot %s na %.0f s niet verkregen; houder: %s", folder,
                         now - start, text)
            raise FolderLockTimeout(f"mapslot {folder} na {now - start:.0f} s niet verkregen; "
                                    f"houder: {text}")
        if now >= report:
            LOGGER.warning("wacht al %.0f s op mapslot %s; houder: %s", now - start, folder,
                           _holder_text(fd))
            report = now + LOCK_REPORT_S


def _holder_text(fd: int) -> str:
    """Houders volgens de kernel (/proc/locks), met "sinds" uit de notitie van de kern."""
    info = os.fstat(fd)
    device = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:{info.st_ino}"
    note: dict[str, Any] = {}
    with suppress(OSError, ValueError):
        note = json.loads((Path(tempfile.gettempdir()) / (
            f"{_CORE_NOTE_PREFIX}{info.st_dev}-{info.st_ino}.json")).read_text(encoding="utf-8"))
    try:
        lines = Path("/proc/locks").read_text().splitlines()
    except OSError:
        lines = []
    holders = []
    for line in lines:
        parts = line.split()
        # "1: FLOCK  ADVISORY  WRITE 1234 00:2f:5678 0 EOF"; wachtenden staan achter "->"
        if len(parts) < 6 or parts[1] != "FLOCK" or parts[5] != device:
            continue
        pid, exclusive = int(parts[4]), parts[3] == "WRITE"
        since = note.get("since") if exclusive and note.get("pid") == pid else None
        cmd = ""
        with suppress(OSError):
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(
                errors="replace").strip()[:200]
        holders.append(f"pid {pid} ({'exclusief' if exclusive else 'gedeeld'}, "
                       f"sinds {since or 'onbekend'}" + (f", {cmd}" if cmd else "") + ")")
    return "; ".join(holders) or "onbekend (geen houder zichtbaar in /proc/locks)"


_waiting_for_folder: set[str] = set()


def folder_busy(database: Database, who: str) -> bool:
    """Houdt een ander een mapslot exclusief vast (nachtronde of back-up van de kern)? Dan
    ``True``: de aanroeper stelt zijn ronde uit zonder op de event loop te wachten. Eén logregel
    met de houder per wachtperiode, geen traceback per ronde (MG-138)."""
    holder = database.folder_holder()
    if holder is None:
        if who in _waiting_for_folder:
            _waiting_for_folder.discard(who)
            LOGGER.info("%s: mapslot weer vrij", who)
        return False
    if who not in _waiting_for_folder:
        _waiting_for_folder.add(who)
        LOGGER.warning("%s uitgesteld: mapslot bezet; houder: %s", who, holder)
    return True


def _core_migrations() -> Path:
    if configured := os.environ.get("MG_SCHEMA_CORE_MIGRATIONS"):
        return Path(configured)
    core = find_spec("mediaguard")
    if core is not None and core.origin is not None:
        return Path(core.origin).parent / "migrations"
    return Path(__file__).resolve().parents[3] / "apps" / "core" / "mediaguard" / "migrations"


def _applied_versions(
    path: Path, table: str, column: str, *, timeout: float = 30,
) -> set[int | str]:
    try:
        before = _generation(path)
    except FileNotFoundError:
        return set()
    uri = f"{path.resolve().as_uri()}?mode=ro"
    sidecars = tuple(path.with_name(path.name + tail) for tail in ("-wal", "-shm", "-journal"))
    if not any(p.exists() for p in sidecars):
        # Bij een ongewijzigd hoofdbestand zonder WAL zijn hulpbestanden overbodig.
        with suppress(OSError, sqlite3.DatabaseError):
            with closing(sqlite3.connect(uri + "&immutable=1", uri=True, timeout=timeout)) as db:
                versions = _versions_in(db, table, column)
            if not any(p.exists() for p in sidecars) and _generation(path) == before:
                return versions
    with closing(sqlite3.connect(uri, uri=True, timeout=timeout)) as db:
        return _versions_in(db, table, column)


def _generation(path: Path) -> tuple[int, int, int, int, int]:
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _versions_in(db: sqlite3.Connection, table: str, column: str) -> set[int | str]:
    exists = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,),
    ).fetchone()
    if not exists:
        return set()
    return {row[0] for row in db.execute(f"SELECT {column} FROM {table}")}  # noqa: S608


class Database:
    """Eén SQLite-database; iedere verbinding zet dezelfde veiligheids-PRAGMA's."""

    def __init__(self, settings: Settings, migrations_dir: Path | None = None) -> None:
        self.settings = settings
        self.path = settings.database_path
        self.migrations_dir = migrations_dir or Path(__file__).with_name("migrations")
        self.read_only = False

    def _core_database(self) -> Path:
        return self.settings.config_root.parent / "core" / "mediaguard.db"

    def folder_holder(self) -> str | None:
        """Houder van een exclusief mapslot, of ``None`` als een gedeeld slot nu vrij is.
        Wacht nooit."""
        for folder in (self._core_database().parent, self.path.parent):
            if not folder.is_dir():
                continue
            fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return f"{folder}: {_holder_text(fd)}"
            finally:
                os.close(fd)  # laat ook het zojuist genomen gedeelde slot los
        return None

    def connect(self) -> sqlite3.Connection:
        self.require_writable()
        return self._open_connection(timeout=30)

    def _connect_nowait(self) -> sqlite3.Connection:
        if self.check_schema(timeout=0):
            raise SchemaTooNew()
        return self._open_connection(timeout=0)

    def _open_connection(self, *, timeout: float) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=timeout, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    @contextmanager
    def connection(
        self, *, write: bool = True, blocking: bool = True,
    ) -> Iterator[sqlite3.Connection]:
        """Eén gecontroleerde schrijftransactie, of een alleen-lezende verbinding."""
        if write:
            with self._writer(exclusive=False, blocking=blocking) as conn:
                # executescript mag de getoetste transactie niet impliciet committen.
                conn.autocommit = False
                yield conn
        else:
            with closing(self.connect() if blocking else self._connect_nowait()) as conn:
                conn.execute("PRAGMA query_only=ON")
                yield conn

    @contextmanager
    def exclusive_connection(self, *, blocking: bool = True) -> Iterator[sqlite3.Connection]:
        """Behoud het SQLite-slot bij bewerkingen die buiten een transactie moeten."""
        with self._writer(exclusive=True, blocking=blocking) as conn:
            conn.commit()
            yield conn  # SQLite laat het exclusieve slot pas bij close() los.

    @contextmanager
    def _writer(self, *, exclusive: bool, blocking: bool) -> Iterator[sqlite3.Connection]:
        retry_delay = 0.005
        with ExitStack() as held:
            while True:
                # Open het juiste bestand onder de mapsloten, wacht op SQLite erbuiten.
                # Gewone schrijvers delen de mapsloten (kern en encoder hebben elk een eigen
                # database); alleen migratie, herstel en exclusieve bewerkingen sluiten uit.
                with self.startup_lock(blocking=blocking, shared=not exclusive):
                    conn = held.enter_context(closing(
                        self.connect() if blocking else self._connect_nowait()
                    ))
                    opened = self.path.stat()
                if exclusive:
                    conn.execute("PRAGMA locking_mode=EXCLUSIVE")
                conn.execute("BEGIN EXCLUSIVE" if exclusive else "BEGIN IMMEDIATE")
                try:
                    held.enter_context(self.startup_lock(blocking=False, shared=not exclusive))
                except BlockingIOError:
                    held.close()  # De andere slothouder kan zelf op SQLite wachten.
                    if not blocking:
                        raise
                    # Geef de andere schrijver tijd voor zijn hercontrole. Anders nemen
                    # beide schrijvers telkens elkaars mapslot tijdens het openen.
                    time.sleep(retry_delay)
                    retry_delay = min(2 * retry_delay, 0.05)
                    continue
                if self.path.exists() and os.path.samestat(opened, self.path.stat()):
                    break
                held.close()  # Een herstelactie verving het bestand tijdens het wachten.
                if not blocking:
                    raise BlockingIOError
            if self.check_schema(conn, timeout=30 if blocking else 0):
                raise SchemaTooNew()
            yield conn

    @contextmanager
    def startup_lock(self, *, blocking: bool = True, shared: bool = False,
                     timeout: float | None = None) -> Iterator[None]:
        # Zelfde volgorde en mappen als kern en AIO-bewaker.
        with ExitStack() as locks:
            for folder in (self._core_database().parent, self.path.parent):
                if folder.is_dir():
                    locks.enter_context(_folder_lock(folder, blocking=blocking, shared=shared,
                                                     timeout=timeout))
            yield

    def check_schema(
        self, connection: sqlite3.Connection | None = None, *, timeout: float = 30,
    ) -> bool:
        if self.read_only:
            return True
        have = (_versions_in(connection, "schema_versie", "versie") if connection is not None
                else _applied_versions(self.path, "schema_versie", "versie", timeout=timeout))
        core = _applied_versions(self._core_database(), "schema_migrations", "version",
                                 timeout=timeout)
        if (have - {version for version, _ in self.migration_files()}
                or core - {file.stem for file in _core_migrations().glob("*.sql")}):
            self.read_only = True
        return self.read_only

    def require_writable(self) -> None:
        if self.check_schema():
            raise SchemaTooNew()

    def initialize(self, *, prepare: Callable[[], None] | None = None) -> None:
        # Draait in de lifespan op de loop: bij de start mag een migratie van de kern lang duren.
        token = _lock_wait.set(INIT_LOCK_WAIT_S)
        try:
            self._initialize_waiting(prepare)
        finally:
            _lock_wait.reset(token)

    def _initialize_waiting(self, prepare: Callable[[], None] | None) -> None:
        if not self.path.parent.is_dir():
            with self.startup_lock():
                if self.check_schema():
                    return
                self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.startup_lock():
            if self.check_schema():
                return
            if prepare is not None:
                prepare()
        try:
            self._initialize()
        except SchemaTooNew:
            self.read_only = True

    def _initialize(self) -> None:
        with closing(self.connect()) as connection:
            mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
        if mode != "wal":
            with self.exclusive_connection() as connection:
                connection.execute("PRAGMA journal_mode=WAL")
        with self.connection() as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS schema_versie ("
                "versie INTEGER PRIMARY KEY, naam TEXT NOT NULL, toegepast_op TEXT NOT NULL)"
            )
            connection.commit()
        self.apply_migrations()

    def migration_files(self) -> list[tuple[int, Path]]:
        if not self.migrations_dir.is_dir():
            raise MigrationError("Migratiemap van de AV1-engine ontbreekt")
        migrations: list[tuple[int, Path]] = []
        for path in sorted(self.migrations_dir.glob("*.sql")):
            match = MIGRATION_NAME.match(path.name)
            if match is None:
                raise MigrationError(f"Ongeldige migratienaam: {path.name}")
            migrations.append((int(match.group("version")), path))
        versions = [version for version, _ in migrations]
        if len(versions) != len(set(versions)):
            raise MigrationError("Dubbele migratieversie gevonden")
        return migrations

    def applied_versions(self) -> set[int]:
        with closing(self.connect()) as connection:
            rows = connection.execute("SELECT versie FROM schema_versie").fetchall()
        return {int(row["versie"]) for row in rows}

    def _backup_before_migration(self) -> None:
        if not self.path.exists() or self.path.stat().st_size == 0:
            return
        backup_dir = self.settings.backup_root / "voor-migratie"
        backup_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        target = backup_dir / f"app-{timestamp}.db"
        # SQLite backup voorkomt een inconsistente kopie terwijl WAL actief is.
        with self.connection(write=False) as source, sqlite3.connect(target) as destination:
            source.backup(destination)
        target.chmod(0o640)

    def apply_migrations(self) -> None:
        files = self.migration_files()
        with self.connection(write=False) as connection:
            applied = _versions_in(connection, "schema_versie", "versie")
        backed_up: os.stat_result | None = None
        while True:
            pending = next((item for item in files if item[0] not in applied), None)
            if pending is None:
                return
            version, path = pending
            sql = path.read_text(encoding="utf-8")
            try:
                with self.connection() as connection:
                    # Een andere starter of een terugzetting kan het migratieplan wijzigen.
                    live_versions = _versions_in(connection, "schema_versie", "versie")
                    if live_versions != applied:
                        applied = live_versions
                        continue
                    live = self.path.stat()
                    if backed_up is None or not os.path.samestat(backed_up, live):
                        self._backup_before_migration()
                        backed_up = live
                    connection.executescript(sql)
                    connection.execute(
                        "INSERT INTO schema_versie(versie, naam, toegepast_op) VALUES (?,?,?)",
                        (version, path.name, datetime.now(UTC).isoformat()),
                    )
                    connection.commit()
                    applied.add(version)
            except sqlite3.Error as exc:
                raise MigrationError(f"Migratie {path.name} mislukt: {exc}") from exc
            LOGGER.info("Migratie %s toegepast", path.name)

    def execute(self, sql: str, parameters: Sequence[Any] = ()) -> int:
        if sql.strip().upper() == "VACUUM":
            with self.exclusive_connection() as connection:
                return connection.execute(sql, parameters).rowcount
        with self.connection() as connection:
            cursor = connection.execute(sql, parameters)
            connection.commit()
            return cursor.rowcount

    def execute_insert(self, sql: str, parameters: Sequence[Any] = ()) -> int:
        with self.connection() as connection:
            cursor = connection.execute(sql, parameters)
            connection.commit()
            if cursor.lastrowid is None:
                raise sqlite3.DatabaseError("INSERT leverde geen id op")
            return int(cursor.lastrowid)

    def fetch_one(self, sql: str, parameters: Sequence[Any] = ()) -> sqlite3.Row | None:
        with closing(self.connect()) as connection:
            row: sqlite3.Row | None = connection.execute(sql, parameters).fetchone()
            return row

    def fetch_all(self, sql: str, parameters: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with closing(self.connect()) as connection:
            return list(connection.execute(sql, parameters).fetchall())

    def reachable(self) -> bool:
        try:
            with closing(self.connect()) as connection:
                return int(connection.execute("SELECT 1").fetchone()[0]) == 1
        except sqlite3.Error:
            return False

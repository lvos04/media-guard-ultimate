"""Kleine SQLite-laag met genummerde, herhaalbare migraties, en de PostgreSQL-facade
(:class:`PgDatabase`, MediaGuard 1.4.0, ontwerp MG-140 §2.6–§2.8) met dezelfde publieke vorm."""

from __future__ import annotations

import asyncio
import fcntl
import functools
import json
import logging
import os
import re
import sqlite3
import tempfile
import threading
import time
import traceback
from collections.abc import Callable, Iterator, Sequence
from contextlib import (
    AbstractContextManager,
    ExitStack,
    closing,
    contextmanager,
    nullcontext,
    suppress,
)
from contextvars import ContextVar
from datetime import UTC, datetime
from importlib.util import find_spec
from pathlib import Path
from typing import Any, cast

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


def _migration_files(folder: Path) -> list[tuple[int, Path]]:
    if not folder.is_dir():
        raise MigrationError("Migratiemap van de AV1-engine ontbreekt")
    migrations: list[tuple[int, Path]] = []
    for path in sorted(folder.glob("*.sql")):
        match = MIGRATION_NAME.match(path.name)
        if match is None:
            raise MigrationError(f"Ongeldige migratienaam: {path.name}")
        migrations.append((int(match.group("version")), path))
    versions = [version for version, _ in migrations]
    if len(versions) != len(set(versions)):
        raise MigrationError("Dubbele migratieversie gevonden")
    return migrations


class Database:
    """Eén SQLite-database; iedere verbinding zet dezelfde veiligheids-PRAGMA's."""

    dialect = "sqlite"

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
        return _migration_files(self.migrations_dir)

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


# =========================================================================================
# PostgreSQL-facade van de encoder (MediaGuard 1.4.0, ADR-0026; ontwerp MG-140 §2.6–§2.8, S4)
#
# Zelfde publieke vorm als ``Database``. Het schema ``encode`` staat in dezelfde database als
# ``core``, maar met eigen advisory-sleutels: core en encoder sluiten elkaar nooit uit (het
# gedeelde mapslot op /config/core verviel; oorzaak van het incident van 04:16). De encoder
# draait in productie nog op SQLite tot de omzetting (S5); tot dan bewijzen de tests op
# PostgreSQL (``tests/pg_domeinen.txt``) deze code. De encoder kan ``mediaguard`` niet
# importeren (los image), daarom staan vertaler en rij hier ook.
# =========================================================================================
PG_SCHEMA = "encode"
#: Vaste advisory-sleutels (bigint, < 2**32). Core gebruikt 0x4D47_0001..0003.
LOCK_KEY_ENCODE_WRITE = 0x4D47_0011  # één schrijver op het schema encode
LOCK_KEY_ENCODE_FILES = 0x4D47_0012  # exclusief bestandswerk van de encoder (startup_lock)
LOCK_KEY_ENCODE_MIGRATION = 0x4D47_0013  # migratierunner (sessieslot)
LONG_TRANSACTION_S = 60.0
READ_POOL_MAX = 4
READ_POOL_WAIT_LOOP_S = 2.0
READ_POOL_WAIT_S = 30.0
LOOP_PG_LOCK_TIMEOUT = "2s"
LOOP_PG_STATEMENT_TIMEOUT = "5s"
CONNECT_TIMEOUT_S = 2
SCHEMA_RECHECK_S = 1.0
PG_MIGRATION_NAME = re.compile(r"^(?P<version>\d{3})_[a-z0-9_]+\.sql$")


class Error(sqlite3.DatabaseError):
    """Databasefout van de PG-facade. Erft van de sqlite3-fouten, zodat de bestaande
    ``except sqlite3.…``-plekken van de encoder ook op PostgreSQL vangen."""

    # Bestaande code leest ``exc.sqlite_errorcode`` (onderhoud); de PG-fouten geven de
    # dichtstbijzijnde SQLite-code mee.
    sqlite_errorcode = sqlite3.SQLITE_ERROR


class _Operational(Error, sqlite3.OperationalError):
    pass


class Busy(_Operational):
    """Een slot of de pool was niet binnen de grens vrij; deze ronde mislukt (zoals SQLITE_BUSY)."""

    sqlite_errorcode = sqlite3.SQLITE_BUSY


class Integrity(Error, sqlite3.IntegrityError):
    """Schending van een sleutel- of andere beperking."""

    sqlite_errorcode = sqlite3.SQLITE_CONSTRAINT


def _map_error(exc: Exception) -> Error:
    from psycopg import IntegrityError, errors

    if isinstance(exc, errors.LockNotAvailable | errors.QueryCanceled):
        return Busy(str(exc))
    if isinstance(exc, IntegrityError):
        return Integrity(str(exc))
    return _Operational(str(exc))


_DOLLAR_TAG = re.compile(r"\$[A-Za-z_]*\$")


@functools.lru_cache(maxsize=4096)
def translate_sql(sql: str) -> tuple[str, str | None]:
    """SQLite-parameters naar psycopg (gelijk aan ``mediaguard.db.translate_sql``): ``?`` →
    ``%s``, ``:naam`` → ``%(naam)s``, letterlijke ``%`` → ``%%``; quotes, commentaar en
    ``$$``-blokken blijven ongemoeid, net als ``::type``. Stijl None = geen parameters."""
    out: list[str] = []
    styles: set[str] = set()
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch in "'\"":
            end = i + 1
            while end < n:
                if sql[end] == ch:
                    if end + 1 < n and sql[end + 1] == ch:
                        end += 2
                        continue
                    break
                end += 1
            out.append(sql[i:end + 1].replace("%", "%%"))
            i = end + 1
        elif sql.startswith("--", i):
            end = sql.find("\n", i)
            end = n if end < 0 else end
            out.append(sql[i:end].replace("%", "%%"))
            i = end
        elif sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            end = n if end < 0 else end + 2
            out.append(sql[i:end].replace("%", "%%"))
            i = end
        elif ch == "$" and (tag := _DOLLAR_TAG.match(sql, i)) and (
                i == 0 or not (sql[i - 1].isalnum() or sql[i - 1] == "_")):
            end = sql.find(tag.group(), tag.end())
            end = n if end < 0 else end + len(tag.group())
            out.append(sql[i:end].replace("%", "%%"))
            i = end
        elif ch == "?":
            styles.add("qmark")
            out.append("%s")
            i += 1
        elif ch == "%":
            out.append("%%")
            i += 1
        elif ch == ":" and sql.startswith("::", i):
            out.append("::")
            i += 2
        elif ch == ":" and i + 1 < n and (sql[i + 1].isalpha() or sql[i + 1] == "_"):
            end = i + 1
            while end < n and (sql[end].isalnum() or sql[end] == "_"):
                end += 1
            styles.add("named")
            out.append(f"%({sql[i + 1:end]})s")
            i = end
        else:
            out.append(ch)
            i += 1
    if len(styles) > 1:
        raise ValueError("SQL mengt ?- en :naam-parameters")
    if not styles:
        return sql, None
    return "".join(out), styles.pop()


class Row(tuple[Any, ...]):
    """Rij met toegang per index én per kolomnaam, zoals ``sqlite3.Row``."""

    _index: dict[str, int]
    _lower: dict[str, int]

    def __new__(cls, values: Sequence[Any], index: dict[str, int],
                lower: dict[str, int]) -> Row:
        row = super().__new__(cls, values)
        row._index, row._lower = index, lower
        return row

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, str):
            pos = self._index.get(key)
            if pos is None:
                pos = self._lower.get(key.lower())
            if pos is None:
                raise IndexError(f"No item with that key: {key}")  # zoals sqlite3.Row
            return tuple.__getitem__(self, pos)
        return tuple.__getitem__(self, key)

    def keys(self) -> list[str]:
        return list(self._index)


def _sqlite_types(raw: Any) -> None:
    """``numeric`` (o.a. SUM over bigint) als int of float, zoals SQLite; een Decimal wordt in
    de API-JSON anders een tekst."""
    from decimal import Decimal

    from psycopg.types.numeric import NumericBinaryLoader, NumericLoader

    def plain(value: Decimal) -> int | float:
        return int(value) if value == value.to_integral_value() else float(value)

    class Text(NumericLoader):
        def load(self, data: Any) -> Any:
            return plain(super().load(data))

    class Binary(NumericBinaryLoader):
        def load(self, data: Any) -> Any:
            return plain(super().load(data))

    raw.adapters.register_loader("numeric", Text)
    raw.adapters.register_loader("numeric", Binary)


def _row_factory(cursor: Any) -> Callable[[Sequence[Any]], Row]:
    index: dict[str, int] = {}
    lower: dict[str, int] = {}
    for pos, column in enumerate(cursor.description or ()):
        index.setdefault(column.name, pos)  # dubbele naam: de eerste telt, zoals sqlite3
        lower.setdefault(column.name.lower(), pos)
    return lambda values: Row(values, index, lower)


#: ``json_extract(<kolom>,'$.<sleutel>')`` (JSON1). De encoder gebruikt het alleen voor getallen en
#: booleans uit ``probe``/``bron_probe``; PostgreSQL geeft daar hetzelfde getal (boolean → 0/1).
#: Een tekstwaarde geeft NULL: nieuwe plekken met tekst horen expliciet ``->>`` te gebruiken.
_JSON_EXTRACT = re.compile(
    r"json_extract\(\s*([A-Za-z_][\w.]*)\s*,\s*'\$\.([A-Za-z_]\w*)'\s*\)", re.IGNORECASE)


def _json_number(match: re.Match[str]) -> str:
    value = f"(({match.group(1)})::jsonb -> '{match.group(2)}')"
    return (f"(CASE jsonb_typeof{value} WHEN 'number' THEN ({value} #>> '{{}}')::numeric "
            f"WHEN 'boolean' THEN ({value} #>> '{{}}')::boolean::int END)")


def pg_dialect(sql: str) -> str:
    """De enige SQLite-functie die de encoder in SQL houdt en PostgreSQL niet kent."""
    return _JSON_EXTRACT.sub(_json_number, sql) if "json_extract" in sql.lower() else sql


_OWN_SAVEPOINT = re.compile(r"^\s*(SAVEPOINT|RELEASE|ROLLBACK\s+TO)\b", re.IGNORECASE)


class PgConnection:
    """Verbinding zoals de encoder haar van sqlite3 kent: ``execute`` met ``?``/``:naam``,
    ``commit``/``rollback``, ``with conn:`` en rijen met naamtoegang.

    In een schrijfverbinding van de facade loopt elk statement in een eigen SAVEPOINT (een
    mislukt statement draait alleen zichzelf terug, zoals SQLite) en neemt het eerste
    statement na ``commit()``/``rollback()`` eerst opnieuw het advisory lock: er wordt nooit
    geschreven zonder slot."""

    def __init__(self, raw: Any, begin: Callable[[PgConnection], None] | None = None) -> None:
        self.raw = raw
        self._begin = begin  # None: alleen lezen of autocommit onder een sessieslot
        self.managed = False  # True: BEGIN + advisory lock zijn gedaan

    def _cursor(self) -> Any:
        from psycopg import Error as PgError

        try:
            return self.raw.cursor()
        except PgError as exc:  # verbinding gesloten
            raise _map_error(exc) from exc

    def _ensure(self) -> None:
        if self._begin is not None and not self.managed:
            self._begin(self)

    def _run(self, call: Any, query: str, args: Any, sql: str) -> None:
        from psycopg import Error as PgError

        self._ensure()
        if not self.managed or _OWN_SAVEPOINT.match(sql):
            try:
                call(query, args)
            except PgError as exc:
                raise _map_error(exc) from exc
            return
        try:
            self.raw.execute("SAVEPOINT mg_stmt")
            call(query, args)
            self.raw.execute("RELEASE SAVEPOINT mg_stmt")
        except PgError as exc:
            with suppress(PgError):
                self.raw.execute("ROLLBACK TO SAVEPOINT mg_stmt")
                self.raw.execute("RELEASE SAVEPOINT mg_stmt")
            raise _map_error(exc) from exc

    def execute(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> Any:
        query, style = translate_sql(pg_dialect(sql))
        if style is None and params:
            raise _Operational("parameters meegegeven bij SQL zonder plaatshouders")
        cursor = self._cursor()
        self._run(cursor.execute, query, params if style else None, sql)
        return cursor

    def executemany(self, sql: str, seq: Any) -> Any:
        query, style = translate_sql(pg_dialect(sql))
        rows = list(seq)
        if style is None and any(rows):
            raise _Operational("parameters meegegeven bij SQL zonder plaatshouders")
        cursor = self._cursor()
        self._run(cursor.executemany, query, rows if style else [() for _ in rows], sql)
        return cursor

    def executescript(self, sql: str) -> None:
        """Meerdere statements zonder parameters (migratiebestanden), ongewijzigd."""
        from psycopg import Error as PgError

        self._ensure()
        try:
            self.raw.execute(sql)
        except PgError as exc:
            raise _map_error(exc) from exc

    def _finish(self, statement: str) -> None:
        from psycopg import Error as PgError
        from psycopg.pq import TransactionStatus

        if not self.managed:
            return
        self.managed = False
        status = self.raw.info.transaction_status
        if statement == "COMMIT" and status == TransactionStatus.INERROR:
            with suppress(PgError):
                self.raw.execute("ROLLBACK")
            raise _Operational("transactie afgebroken door een eerdere fout; teruggedraaid")
        try:
            self.raw.execute(statement)
        except PgError as exc:
            raise _map_error(exc) from exc

    def commit(self) -> None:
        self._finish("COMMIT")

    def rollback(self) -> None:
        self._finish("ROLLBACK")

    def __enter__(self) -> PgConnection:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        # Zoals ``with sqlite3.Connection``: commit bij succes, anders terugdraaien.
        if exc_type is None:
            self.commit()
        else:
            self.rollback()

    @property
    def in_transaction(self) -> bool:
        from psycopg.pq import TransactionStatus

        return bool(self.raw.info.transaction_status != TransactionStatus.IDLE)


def _pg_migrations_root() -> Path:
    """``migrations_pg`` van de kern (basisschema's core en encode, S2b)."""
    if configured := os.environ.get("MG_PG_MIGRATIONS"):
        return Path(configured)
    core = find_spec("mediaguard")
    if core is not None and core.origin is not None:
        return Path(core.origin).parent / "migrations_pg"
    return Path(__file__).resolve().parents[3] / "apps" / "core" / "mediaguard" / "migrations_pg"


def _pg_versions(conn: PgConnection, table: str, column: str) -> set[int | str]:
    if conn.execute("SELECT to_regclass(?)", (table,)).fetchone()[0] is None:
        return set()
    return {row[0] for row in conn.execute(f"SELECT {column} FROM {table}")}  # noqa: S608


class PgDatabase:
    """De facade van ``Database`` op PostgreSQL (schema ``encode``).

    - Lezen (``fetch_*``, ``connection(write=False)``): leespool met
      ``default_transaction_read_only=on``; een schrijfactie daar faalt hard.
    - Schrijven (``connection()``, ``execute``, ``execute_insert``, ``exclusive_connection``):
      procesbreed ``RLock`` met time-out → de ene schrijfverbinding → ``BEGIN`` →
      ``pg_advisory_xact_lock(LOCK_KEY_ENCODE_WRITE)`` → schemacontrole → werk.
    - Bestandswerk (``startup_lock``): eigen sleutel ``LOCK_KEY_ENCODE_FILES``; neemt het
      bestandswerk-slot van de kern niet meer. ``shared=True`` (een schrijfactie die vroeger het
      gedeelde mapslot nam) is overbodig: het schrijfslot dekt dat.
    """

    dialect = "postgresql"

    def __init__(self, settings: Settings, migrations_dir: Path | None = None, *,
                 dsn: str | None = None) -> None:
        self.settings = settings
        self.path = settings.database_path  # map voor scanslots; de data staat in PostgreSQL
        self.migrations_dir = migrations_dir or Path(__file__).with_name("migrations")
        self.dsn = dsn if dsn is not None else os.environ.get("MG_PG_DSN", "")
        self.read_only = False
        self._lock = threading.RLock()  # schrijfslot in het proces
        self._files_lock = threading.RLock()  # bestandswerk-slot in het proces
        self._local = threading.local()
        self._pool: Any = None
        self._pool_guard = threading.Lock()
        self._writer: PgConnection | None = None
        self._files: PgConnection | None = None
        self._schema_ok_until = 0.0
        self._known: tuple[set[int | str], set[int | str]] | None = None

    # -- verbindingen ---------------------------------------------------------------------
    def _conninfo(self, **settings: str) -> str:
        from psycopg.conninfo import make_conninfo

        options = " ".join(f"-c {k}={v}" for k, v in
                           {"search_path": f"{PG_SCHEMA},public", **settings}.items())
        return str(make_conninfo(self.dsn, options=options, connect_timeout=CONNECT_TIMEOUT_S,
                                 application_name="mediaguard-encode"))

    def _connect(self, **settings: str) -> PgConnection:
        import psycopg

        try:
            raw = psycopg.connect(self._conninfo(**settings), autocommit=True,
                                  row_factory=_row_factory)
        except psycopg.OperationalError as exc:
            raise Busy(f"PostgreSQL niet bereikbaar: {exc}") from exc
        except psycopg.Error as exc:
            raise _map_error(exc) from exc
        _sqlite_types(raw)
        return PgConnection(raw)

    def _read_pool(self) -> Any:
        with self._pool_guard:
            if self._pool is None:
                from psycopg_pool import ConnectionPool

                self._pool = ConnectionPool(
                    self._conninfo(default_transaction_read_only="on"), min_size=1,
                    max_size=READ_POOL_MAX, open=True, name="mg-lees-encode",
                    check=ConnectionPool.check_connection, configure=_sqlite_types,
                    kwargs={"autocommit": True, "row_factory": _row_factory})
            return self._pool

    @staticmethod
    def _usable(conn: PgConnection | None) -> bool:
        return conn is not None and not conn.raw.closed and not conn.raw.broken

    def _write_conn(self) -> PgConnection:
        if not self._usable(self._writer):
            # Synchroon voor elke encoderschrijfactie (strenger dan ontwerp §2.6 "off behalve
            # statusovergangen"): zie het besluit van 2026-12-03 over verlies na een PG-kill.
            self._writer = self._connect(synchronous_commit="on")
        assert self._writer is not None
        return self._writer

    def close(self) -> None:
        for conn in (self._writer, self._files):
            if conn is not None:
                with suppress(Exception):
                    conn.raw.close()
        self._writer = self._files = None
        with self._pool_guard:
            if self._pool is not None:
                self._pool.close()
                self._pool = None

    # -- schema ---------------------------------------------------------------------------
    def migration_files(self) -> list[tuple[int, Path]]:
        return _migration_files(self.migrations_dir)

    def pg_migration_files(self) -> list[tuple[int, Path]]:
        folder = _pg_migrations_root() / PG_SCHEMA
        if not folder.is_dir():  # los encoder-image: eigen kopie (gelijk aan die van de kern)
            folder = Path(__file__).with_name("migrations_pg") / PG_SCHEMA
        files = []
        for path in sorted(folder.glob("*.sql")):
            match = PG_MIGRATION_NAME.match(path.name)
            if match is None:
                raise MigrationError(f"Ongeldige PG-migratienaam: {path.name}")
            files.append((int(match.group("version")), path))
        if not files:
            raise MigrationError(f"PG-migraties van de AV1-engine ontbreken in {folder}")
        return files

    def _known_versions(self) -> tuple[set[int | str], set[int | str]]:
        """Bekende versies, één keer per proces uit de bestanden gelezen (niet per schrijfactie)."""
        if self._known is None:
            known: set[int | str] = {v for v, _ in self.migration_files()}
            known |= {v for v, _ in self.pg_migration_files()}
            core_known: set[int | str] = {f.stem for f in _core_migrations().glob("*.sql")}
            core_known |= {f.stem for f in (_pg_migrations_root() / "core").glob("*.sql")}
            self._known = (known, core_known)
        return self._known

    def _too_new(self, conn: PgConnection) -> bool:
        known, core_known = self._known_versions()
        if _pg_versions(conn, f"{PG_SCHEMA}.schema_versie", "versie") - known:
            return True
        # Los encoder-image zonder kernmigraties: de kern bewaakt zijn eigen schema (zoals op
        # SQLite, waar de kerndatabase dan niet zichtbaar is).
        return bool(core_known) and bool(
            _pg_versions(conn, "core.schema_migrations", "version") - core_known)

    def check_schema(self, connection: PgConnection | None = None, *,
                     timeout: float = 30) -> bool:
        del timeout
        if self.read_only:
            return True
        if connection is not None:
            self.read_only = self._too_new(connection)
        else:
            with self._reader(check=False) as conn:
                self.read_only = self._too_new(conn)
        return self.read_only

    def require_writable(self) -> None:
        if self.check_schema():
            raise SchemaTooNew()

    def _check_cached(self) -> None:
        now = time.monotonic()
        if self.read_only or now >= self._schema_ok_until:
            self.require_writable()
            self._schema_ok_until = now + SCHEMA_RECHECK_S

    def applied_versions(self) -> set[int]:
        with self._reader() as conn:
            return {int(v) for v in _pg_versions(conn, f"{PG_SCHEMA}.schema_versie", "versie")}

    # -- sloten ---------------------------------------------------------------------------
    @staticmethod
    def _wait_s(timeout: float | None = None) -> float:
        if timeout is not None:
            return timeout
        return _lock_wait.get() or (LOOP_LOCK_WAIT_S if _on_event_loop() else LOCK_TIMEOUT_S)

    @staticmethod
    def _take(lock: Any, timeout: float, what: str, error: type[Exception]) -> None:
        start = time.monotonic()
        while True:
            remaining = timeout - (time.monotonic() - start)
            if remaining <= 0:
                LOGGER.error("%s na %.1f s niet verkregen", what, time.monotonic() - start)
                raise error(f"{what} na {time.monotonic() - start:.1f} s niet verkregen")
            if lock.acquire(timeout=min(remaining, LOCK_REPORT_S)):
                return
            if time.monotonic() - start < timeout:
                LOGGER.warning("wacht al %.0f s op %s", time.monotonic() - start, what)

    def _holder_text(self, conn: PgConnection, key: int) -> str:
        with suppress(Error):
            rows = conn.execute(
                "SELECT a.pid, a.application_name, a.state, "
                "to_char(a.xact_start, 'YYYY-MM-DD\"T\"HH24:MI:SS') AS sinds "
                "FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
                "WHERE l.locktype = 'advisory' AND l.granted AND l.objid = ?",
                (key,)).fetchall()
            if rows:
                return "; ".join(f"pid {r['pid']} ({r['application_name']}, {r['state']}, "
                                 f"sinds {r['sinds'] or 'onbekend'})" for r in rows)
        return "onbekend"

    def _session_lock(self, conn: PgConnection, key: int, blocking: bool, deadline: float,
                      what: str) -> None:
        if not blocking:
            if not conn.execute("SELECT pg_try_advisory_lock(?)", (key,)).fetchone()[0]:
                raise BlockingIOError(f"{what} bezet: {self._holder_text(conn, key)}")
            return
        start = time.monotonic()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                text = self._holder_text(conn, key)
                LOGGER.error("%s na %.0f s niet verkregen; houder: %s", what,
                             time.monotonic() - start, text)
                raise FolderLockTimeout(f"{what} na {time.monotonic() - start:.0f} s niet "
                                        f"verkregen; houder: {text}")
            wait_ms = max(1, int(min(remaining, LOCK_REPORT_S) * 1000))
            try:
                conn.execute(f"SET lock_timeout = {wait_ms}")
                conn.execute("SELECT pg_advisory_lock(?)", (key,))
                return
            except Busy:
                if deadline - time.monotonic() > 0:
                    LOGGER.warning("wacht al %.0f s op %s; houder: %s",
                                   time.monotonic() - start, what, self._holder_text(conn, key))
            finally:
                with suppress(Error):
                    conn.execute("SET lock_timeout = 0")

    # -- schrijven ------------------------------------------------------------------------
    def _begin(self, conn: PgConnection, *, blocking: bool, loop: bool) -> None:
        """BEGIN + time-outs + advisory lock als eerste + exacte schemacontrole."""
        conn.raw.execute("BEGIN")
        conn.managed = True
        try:
            if loop:
                conn.raw.execute(f"SET LOCAL lock_timeout = '{LOOP_PG_LOCK_TIMEOUT}'")
                conn.raw.execute(f"SET LOCAL statement_timeout = '{LOOP_PG_STATEMENT_TIMEOUT}'")
            else:
                conn.raw.execute(f"SET LOCAL lock_timeout = '{int(self._wait_s() * 1000)}ms'")
            if blocking:
                conn.raw.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_KEY_ENCODE_WRITE,))
            elif not conn.raw.execute("SELECT pg_try_advisory_xact_lock(%s)",
                                      (LOCK_KEY_ENCODE_WRITE,)).fetchone()[0]:
                raise BlockingIOError("schrijfslot van de encoder bezet")
            if self._too_new(conn):
                self.read_only = True
                raise SchemaTooNew()
        except BaseException as exc:
            conn.managed = False
            self._rollback(conn)
            from psycopg import Error as PgError

            if isinstance(exc, PgError):
                raise _map_error(exc) from exc
            raise

    def _rollback(self, conn: PgConnection) -> None:
        try:
            if self._usable(conn) and conn.in_transaction:
                conn.raw.execute("ROLLBACK")
        except Exception:  # verbinding stuk: de volgende schrijver maakt een nieuwe
            with suppress(Exception):
                conn.raw.close()

    @contextmanager
    def _process_lock(self, blocking: bool) -> Iterator[None]:
        if blocking:
            self._take(self._lock, self._wait_s(), "schrijfslot", Busy)
        elif not self._lock.acquire(blocking=False):
            raise BlockingIOError("schrijfslot van de encoder bezet")
        try:
            yield
        finally:
            self._lock.release()

    @contextmanager
    def _write(self, *, blocking: bool) -> Iterator[PgConnection]:
        current: PgConnection | None = getattr(self._local, "tx", None)
        if current is not None:  # genest: dezelfde transactie, zoals één sqlite-verbinding
            yield current
            return
        loop = _on_event_loop()
        with self._process_lock(blocking):
            if blocking:
                self._check_cached()
            elif self.read_only:
                raise SchemaTooNew()
            conn = self._write_conn()
            if not self._usable(conn) or conn.in_transaction:
                self._rollback(conn)
                conn = self._write_conn()
            handle = PgConnection(conn.raw, lambda c: self._begin(c, blocking=blocking,
                                                                  loop=loop))
            started = time.monotonic()
            try:
                try:
                    handle._ensure()
                except (Busy, _Operational):
                    if self._usable(conn):
                        raise
                    conn = self._write_conn()  # eenmalig opnieuw verbinden (PG-herstart)
                    handle.raw = conn.raw
                    handle._ensure()
                self._local.tx = handle
                yield handle
            finally:
                self._local.tx = None
                handle.managed = False
                # Zoals sqlite3.Connection.close(): wat niet gecommit is, gaat terug.
                self._rollback(conn)
                took = time.monotonic() - started
                if took > LONG_TRANSACTION_S:
                    LOGGER.warning("schrijftransactie duurde %.1f s (grens %.0f s); aanroeper:\n%s",
                                   took, LONG_TRANSACTION_S,
                                   "".join(traceback.format_stack(limit=8)[:-3]))

    @contextmanager
    def connection(self, *, write: bool = True,
                   blocking: bool = True) -> Iterator[PgConnection]:
        """Schrijvend: één transactie onder het advisory lock (commit door de aanroeper, de rest
        gaat terug). ``write=False``: een alleen-lezende verbinding uit de leespool."""
        if write:
            with self._write(blocking=blocking) as conn:
                yield conn
        else:
            with self._reader(check=True, blocking=blocking) as conn:
                yield conn

    @contextmanager
    def exclusive_connection(self, *, blocking: bool = True) -> Iterator[PgConnection]:
        """Buiten een transactie (VACUUM), onder het schrijfslot als sessieslot."""
        if getattr(self._local, "tx", None) is not None:
            raise RuntimeError("exclusive_connection binnen een schrijftransactie")
        with self._process_lock(blocking):
            if blocking:
                self._check_cached()
            elif self.read_only:
                raise SchemaTooNew()
            conn = self._write_conn()
            self._session_lock(conn, LOCK_KEY_ENCODE_WRITE, blocking,
                               time.monotonic() + self._wait_s(), "schrijfslot")
            try:
                if self._too_new(conn):
                    self.read_only = True
                    raise SchemaTooNew()
                yield PgConnection(conn.raw)
            finally:
                try:
                    conn.execute("SELECT pg_advisory_unlock(?)", (LOCK_KEY_ENCODE_WRITE,))
                except Error:
                    with suppress(Exception):
                        conn.raw.close()

    def execute(self, sql: str, parameters: Sequence[Any] = ()) -> int:
        if sql.strip().upper().startswith("VACUUM"):
            with self.exclusive_connection() as conn:
                return int(conn.execute(sql, parameters).rowcount)
        with self.connection() as conn:
            cursor = conn.execute(sql, parameters)
            conn.commit()
            return int(cursor.rowcount)

    def execute_insert(self, sql: str, parameters: Sequence[Any] = ()) -> int:
        """Geeft de nieuwe sleutel (vervangt ``lastrowid``): de eerste kolom van ``RETURNING``,
        anders wordt ``RETURNING id`` toegevoegd."""
        if not re.search(r"\bRETURNING\b", sql, re.IGNORECASE):
            sql = f"{sql.rstrip().rstrip(';')}\nRETURNING id"
        with self.connection() as conn:
            row = conn.execute(sql, parameters).fetchone()
            conn.commit()
        if row is None or row[0] is None:
            raise Error("INSERT leverde geen id op")
        return int(row[0])

    # -- lezen ----------------------------------------------------------------------------
    @contextmanager
    def _reader(self, *, check: bool = True, blocking: bool = True) -> Iterator[PgConnection]:
        current: PgConnection | None = getattr(self._local, "tx", None)
        if current is not None:
            yield current
            return
        if check:
            self._check_cached()
        from psycopg_pool import PoolTimeout

        loop = _on_event_loop()
        wait = 0.0 if not blocking else READ_POOL_WAIT_LOOP_S if loop else READ_POOL_WAIT_S
        try:
            with self._read_pool().connection(timeout=max(wait, 0.001)) as raw:
                conn = PgConnection(raw)
                conn.execute(f"SET statement_timeout = "
                             f"'{LOOP_PG_STATEMENT_TIMEOUT if loop else 0}'")
                yield conn
        except PoolTimeout as exc:
            raise Busy(f"leespool vol: {exc}") from exc

    def fetch_one(self, sql: str, parameters: Sequence[Any] = ()) -> Row | None:
        with self._reader() as conn:
            row: Row | None = conn.execute(sql, parameters).fetchone()
            return row

    def fetch_all(self, sql: str, parameters: Sequence[Any] = ()) -> list[Row]:
        with self._reader() as conn:
            return list(conn.execute(sql, parameters).fetchall())

    def reachable(self) -> bool:
        try:
            with self._reader(check=False) as conn:
                return int(conn.execute("SELECT 1").fetchone()[0]) == 1
        except Error:
            return False

    # -- bestandswerk-slot ------------------------------------------------------------------
    def folder_holder(self) -> str | None:
        """Houder van het bestandswerk-slot van de encoder, of ``None``. Wacht nooit (MG-138:
        planner, bewaking en scanscheduler stellen hun ronde uit). Het slot van de kern telt
        hier niet: core en encoder sluiten elkaar op PostgreSQL nooit uit (ontwerp §2.8)."""
        rows = self.fetch_all(
            "SELECT a.pid, a.application_name, a.state FROM pg_locks l "
            "JOIN pg_stat_activity a ON a.pid = l.pid WHERE l.locktype = 'advisory' "
            "AND l.granted AND l.objid = (?::bigint & 4294967295)::oid",
            (LOCK_KEY_ENCODE_FILES,))
        if not rows:
            return None
        return "bestandswerk-slot: " + "; ".join(
            f"pid {r['pid']} ({r['application_name']}, {r['state']})" for r in rows)

    def startup_lock(self, *, blocking: bool = True, shared: bool = False,
                     timeout: float | None = None) -> AbstractContextManager[None]:
        if shared or getattr(self._local, "tx", None) is not None:
            # shared: het schrijfslot dekt de schrijfactie al (ontwerp §2.8). In een
            # schrijftransactie: het bestandswerk-slot komt altijd eerst.
            return nullcontext()
        return self._file_lock(blocking, self._wait_s(timeout))

    @contextmanager
    def _file_lock(self, blocking: bool, timeout: float) -> Iterator[None]:
        if getattr(self._local, "files", 0):  # herintredend per draad
            self._local.files += 1
            try:
                yield
            finally:
                self._local.files -= 1
            return
        deadline = time.monotonic() + timeout
        if blocking:
            self._take(self._files_lock, timeout, "bestandswerk-slot", FolderLockTimeout)
        elif not self._files_lock.acquire(blocking=False):
            raise BlockingIOError("bestandswerk-slot van de encoder bezet")
        try:
            if not self._usable(self._files):
                self._files = self._connect()
            conn = self._files
            assert conn is not None
            try:
                self._session_lock(conn, LOCK_KEY_ENCODE_FILES, blocking, deadline,
                                   "bestandswerk-slot")
            except (Busy, _Operational):
                if self._usable(conn):
                    raise
                self._files = conn = self._connect()  # eenmalig opnieuw (PG-herstart)
                self._session_lock(conn, LOCK_KEY_ENCODE_FILES, blocking, deadline,
                                   "bestandswerk-slot")
            self._local.files = 1
            try:
                yield
            finally:
                self._local.files = 0
                try:
                    conn.execute("SELECT pg_advisory_unlock(?)", (LOCK_KEY_ENCODE_FILES,))
                except Error:  # verbinding weg = slot weg
                    with suppress(Exception):
                        conn.raw.close()
        finally:
            self._files_lock.release()

    # -- migraties ------------------------------------------------------------------------
    def initialize(self, *, prepare: Callable[[], None] | None = None) -> None:
        token = _lock_wait.set(INIT_LOCK_WAIT_S)
        try:
            with self.startup_lock():
                if self.check_schema():
                    return
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if prepare is not None:
                    prepare()
            self.apply_migrations()
        except SchemaTooNew:
            self.read_only = True
        finally:
            _lock_wait.reset(token)

    def apply_migrations(self) -> None:
        """PG-migraties van ``migrations_pg/encode``, alle openstaande in één transactie (DDL
        is transactioneel: één mislukte laat het oude schema staan); één runner tegelijk via een
        sessieslot. De dump vóór de migraties maakt de bewaker (S7b)."""
        files = self.pg_migration_files()
        session = self._connect()
        try:
            self._session_lock(session, LOCK_KEY_ENCODE_MIGRATION, True,
                               time.monotonic() + INIT_LOCK_WAIT_S, "migratieslot")
            with self.connection() as conn:  # alle openstaande in één transactie (S7b)
                done = _pg_versions(conn, f"{PG_SCHEMA}.schema_versie", "versie")
                toegepast = []
                for version, path in files:
                    if version in done:
                        continue
                    conn.executescript(path.read_text(encoding="utf-8"))
                    conn.execute(
                        "INSERT INTO schema_versie(versie, naam, toegepast_op) VALUES (?,?,?)",
                        (version, path.name, datetime.now(UTC).isoformat()),
                    )
                    toegepast.append(path.name)
                conn.commit()
            for naam in toegepast:
                LOGGER.info("PG-migratie %s toegepast", naam)
        except Error as exc:
            raise MigrationError(f"PG-migratie mislukt: {exc}") from exc
        finally:
            with suppress(Exception):
                session.raw.close()


def open_database(settings: Settings) -> Database:
    """De database van de engine: PostgreSQL zodra de bewaker ``MG_PG_DSN`` meegeeft (alleen na
    een bevestigde omzetting, MG-140 S5), anders SQLite. PgDatabase is de facade van Database."""
    if os.environ.get("MG_PG_DSN"):
        return cast(Database, PgDatabase(settings))
    return Database(settings)

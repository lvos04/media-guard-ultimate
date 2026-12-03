"""Alleen-lezen voorcontrole voor SQLite-start en onderhoud."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import sqlite3
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager, suppress
from pathlib import Path

EXIT_CODE = 79
REASON = "schema_nieuwer"
MESSAGE = ("database is van een nieuwere MediaGuard-versie; zet de bijpassende versie "
           "of de set van vóór de update terug")
AIO_RECOVERY_ENV = "MG_AIO_SCHEMA_RECOVERY"
#: Hooguit zo lang wachten op het startslot; daarna TimeoutError met de houder in het log.
#: Elke LOCK_REPORT_S tijdens het wachten een waarschuwing met de houder (1.3.6: de core hing
#: zonder enige melding op dit slot).
LOCK_TIMEOUT_S = 900.0
LOCK_REPORT_S = 60.0
_NOTE_PREFIX = "mediaguard-startslot-"
LOGGER = logging.getLogger(__name__)
_locked = threading.local()


class SchemaTooNew(RuntimeError):
    def __init__(self) -> None:
        super().__init__(MESSAGE)


@contextmanager
def startup_lock(folder: Path, *, blocking: bool = True, shared: bool = False,
                 timeout: float | None = None) -> Iterator[None]:
    """Vergrendel de datamap zonder een nieuw bestand bij een geweigerde start.

    Het slot is een ``flock`` op een open descriptor van de map: de kernel geeft het vrij zodra
    het proces stopt, ook bij een harde stop (kill -9). De descriptor is niet erfelijk
    (O_CLOEXEC), dus een kindproces houdt het nooit vast.

    ``shared``: alleen nog de encoder (zie services/encoder/app/db.py). Exclusief: migratie bij
    het opstarten, herstel en omwisseling. Gewone kernschrijvers nemen dit slot niet meer
    (1.3.6); SQLite regelt hen zelf. ``timeout``: zie :data:`LOCK_TIMEOUT_S`."""
    folder = folder.resolve()
    folders: set[Path] = getattr(_locked, "folders", set())
    _locked.folders = folders
    if folder in folders:
        yield
        return
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        _acquire(fd, folder, mode, blocking, LOCK_TIMEOUT_S if timeout is None else timeout)
        note = None if shared else _write_note(fd, folder)
        folders.add(folder)
        try:
            yield
        finally:
            # Nog als houder geregistreerd: wat tijdens het opruimen het slot opnieuw vraagt,
            # krijgt het herintredend in plaats van op de eigen descriptor te wachten. Vóór het
            # sluiten: daarna kan een ander zijn notitie schrijven.
            if note is not None:
                with suppress(OSError):
                    os.remove(note)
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
            text = holder_text(fd)
            LOGGER.error("startslot %s na %.0f s niet verkregen; houder: %s", folder,
                         now - start, text)
            raise TimeoutError(f"startslot {folder} na {now - start:.0f} s niet verkregen; "
                               f"houder: {text}")
        if now >= report:
            LOGGER.warning("wacht al %.0f s op startslot %s; houder: %s", now - start, folder,
                           holder_text(fd))
            report = now + LOCK_REPORT_S


def _note_path(info: os.stat_result) -> Path:
    return Path(tempfile.gettempdir()) / f"{_NOTE_PREFIX}{info.st_dev}-{info.st_ino}.json"


def _write_note(fd: int, folder: Path) -> Path | None:
    """Wie houdt het slot exclusief vast, en sinds wanneer (alleen voor de diagnose)."""
    path = _note_path(os.fstat(fd))
    note = {"pid": os.getpid(), "thread": threading.current_thread().name,
            "since": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "folder": str(folder)}
    try:
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}")
        # gedeelde tijdelijke map: nooit een bestaand bestand of een symlink volgen
        out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        with os.fdopen(out, "w", encoding="utf-8") as f:
            f.write(json.dumps(note))
        os.replace(tmp, path)
    except OSError:
        return None
    return path


def lock_holders(fd: int) -> list[dict[str, object]]:
    """Houders van het flock-slot op deze map volgens de kernel (/proc/locks), met de notitie
    van :func:`_write_note` als die van dezelfde PID is."""
    info = os.fstat(fd)
    device = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:{info.st_ino}"
    try:
        lines = Path("/proc/locks").read_text().splitlines()
    except OSError:
        return []
    note: dict[str, object] = {}
    with suppress(OSError, ValueError):
        note = json.loads(_note_path(info).read_text(encoding="utf-8"))
    holders = []
    for line in lines:
        parts = line.split()
        # "1: FLOCK  ADVISORY  WRITE 1234 00:2f:5678 0 EOF"; wachtenden staan achter "->"
        if len(parts) < 6 or parts[1] != "FLOCK" or parts[5] != device:
            continue
        pid = int(parts[4])
        holder: dict[str, object] = {"pid": pid, "mode": "exclusief" if parts[3] == "WRITE"
                                     else "gedeeld"}
        with suppress(OSError):
            holder["cmd"] = Path(f"/proc/{pid}/cmdline").read_bytes().replace(
                b"\0", b" ").decode(errors="replace").strip()[:200]
        if note.get("pid") == pid and parts[3] == "WRITE":
            holder["since"], holder["thread"] = note.get("since"), note.get("thread")
        holders.append(holder)
    return holders


def holder_text(fd: int) -> str:
    holders = lock_holders(fd)
    if not holders:
        return "onbekend (geen houder zichtbaar in /proc/locks)"
    return "; ".join(
        f"pid {h['pid']} ({h['mode']}, sinds {h.get('since') or 'onbekend'}"
        + (f", draad {h['thread']}" if h.get("thread") else "")
        + (f", {h['cmd']}" if h.get("cmd") else "") + ")" for h in holders)


def clean_startup_locks(folders: list[Path], log=LOGGER.warning) -> list[int]:
    """Bij de start van de supervisor: verouderde notities weg, en een achtergebleven proces dat
    het slot van een datamap nog vasthoudt (er draait nog geen dienst) hard stoppen.
    Geeft de gestopte PID's terug."""
    import signal

    for note in Path(tempfile.gettempdir()).glob(f"{_NOTE_PREFIX}*.json"):
        with suppress(OSError, ValueError):
            if not _alive(int(json.loads(note.read_text(encoding="utf-8")).get("pid") or 0)):
                note.unlink()
    killed: list[int] = []
    for folder in folders:
        try:
            fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        except OSError:
            continue
        try:
            for holder in lock_holders(fd):
                pid = int(holder["pid"])  # type: ignore[call-overload]
                if pid in (0, os.getpid()) or pid in killed:
                    continue
                log(f"achtergebleven proces houdt het startslot van {folder} vast: "
                    f"pid {pid} ({holder.get('cmd') or 'onbekend'}); wordt gestopt")
                with suppress(OSError):
                    os.kill(pid, signal.SIGKILL)
                    killed.append(pid)
        finally:
            os.close(fd)
    return killed


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return pid > 0


@contextmanager
def startup_locks(core: Path, encode: Path, *, blocking: bool = True,
                  shared: bool = False, timeout: float | None = None) -> Iterator[None]:
    """Alle ingangen nemen de bestaande mappen in dezelfde volgorde."""
    with ExitStack() as locks:
        for folder in (core, encode):
            if folder.is_dir():
                locks.enter_context(startup_lock(folder, blocking=blocking, shared=shared,
                                                 timeout=timeout))
        yield


def encoder_dir(core: Path) -> Path:
    if configured := os.environ.get("MG_SCHEMA_ENCODER_DIR"):
        return Path(configured)
    root = core.parent if core.name == "core" else core
    return root / "encode"


def applied_versions(path: Path, table: str, column: str, *,
                     timeout: float = 30) -> set[str | int]:
    """Een verse database of een database zonder migratietabel heeft nul versies."""
    try:
        before = _generation(path)
    except FileNotFoundError:
        return set()

    uri = f"{path.resolve().as_uri()}?mode=ro"
    sidecars = tuple(path.with_name(path.name + tail) for tail in ("-wal", "-shm", "-journal"))
    if not any(p.exists() for p in sidecars):
        # Een schoon hoofdbestand kan zonder SQLite-hulpbestanden gelezen worden.
        # Bij een gelijktijdige wijziging of een aanwezige WAL is SQLite-locking nodig.
        with suppress(OSError, sqlite3.DatabaseError):
            with closing(sqlite3.connect(uri + "&immutable=1", uri=True, timeout=timeout)) as db:
                versions = versions_in(db, table, column)
            if not any(p.exists() for p in sidecars) and _generation(path) == before:
                return versions
    with closing(sqlite3.connect(uri, uri=True, timeout=timeout)) as db:
        return versions_in(db, table, column)


def _generation(path: Path) -> tuple[int, int, int, int, int]:
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def versions_in(db: sqlite3.Connection, table: str, column: str) -> set[str | int]:
    exists = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,),
    ).fetchone()
    if not exists:
        return set()
    return {row[0] for row in db.execute(f"SELECT {column} FROM {table}")}  # noqa: S608


# -- PostgreSQL (1.4.0, ADR-0026) -----------------------------------------------------------
PG_SCHEMA = "core"


def pg_known_versions(pg_dir: Path | None = None) -> set[str]:
    """Alle kernversies die deze code kent: de historische SQLite-migraties (die het
    basisschema samenvat) plus de PostgreSQL-migraties."""
    base = Path(__file__).parent
    pg_dir = base / "migrations_pg" / PG_SCHEMA if pg_dir is None else pg_dir
    return ({f.stem for f in (base / "migrations").glob("*.sql")}
            | {f.stem for f in pg_dir.glob("*.sql")})


def pg_applied_versions(conn) -> set[str]:  # type: ignore[no-untyped-def]
    """Versies in ``core.schema_migrations``; een database zonder die tabel heeft er nul.
    ``conn``: een verbinding van de facade (lezend of schrijvend)."""
    row = conn.execute(f"SELECT to_regclass('{PG_SCHEMA}.schema_migrations')").fetchone()
    if row is None or row[0] is None:
        return set()
    return {r[0] for r in conn.execute(
        f"SELECT version FROM {PG_SCHEMA}.schema_migrations")}  # noqa: S608

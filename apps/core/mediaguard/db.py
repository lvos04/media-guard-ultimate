"""Database-facade: SQLite (1.3.x, ADR-003) en PostgreSQL (1.4.0, ADR-0026).

Vanaf 1.4.0 vervangt PostgreSQL de SQLite-database (docs/adr/ADR-0026). ``PgDatabase`` is
de facade daarvoor; ``Database`` (SQLite) blijft tot de kern overschakelt (MG-140).

Migratiebestanden: ``mediaguard/migrations/NNN_naam.sql``. Nummerreeksen per domein
staan in ``migrations/README.md`` zodat parallel werk niet botst.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import traceback
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mediaguard import event_keys, schema
from mediaguard.read_observation import utc_measurement

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
# Zolang dit bestand bestaat (met een levend pid) werkt het proces de database bij; de
# AIO-supervisor herstart het dan niet, ook als de levenscontrole lang niet antwoordt.
MIGRATION_MARKER_GLOB = "migratie-bezig-*.json"
MIGRATION_LOCK_WAIT_S = 6 * 3600  # een ander proces migreert: zo lang geduld
# Op de event loop nooit langer wachten (1.3.6, duurtest): de poolmeting van de bewaking nam
# het startslot op de loop terwijl het nachtonderhoud het vasthield; core gaf dan geen health.
LOOP_LOCK_WAIT_S = 5.0
MIGRATION_FAILED_FILE = "migratie-mislukt.json"  # laatste mislukte migratie (met de fout)
ANALYSIS_LIMIT = 1000
# De volledige schemacontrole opent de kern- en encoderdatabases opnieuw. Per query (1.3.0 t/m
# 1.3.3) hield dat op trage opslag de event loop vast, en bij elke schrijfactie wachtte ze op de
# schrijvende encoder (verslag 2026-12-01). Het kernschema blijft per schrijftransactie exact
# gecontroleerd (_check_write_schema, onder het schrijfslot); een nieuwer schema elders ziet de
# kern hooguit zo laat, net als de schemawachter in app.py.
SCHEMA_RECHECK_S = 1.0
LOGGER = logging.getLogger(__name__)


def migration_marker(folder: Path, pid: int | None = None) -> Path:
    return folder / f"migratie-bezig-{pid or os.getpid()}.json"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def active_migration(folder: Path, *, exclude_pid: int | None = None) -> dict[str, Any] | None:
    """Loopt er (in een ander proces) een databasemigratie? Markeringen van gestopte
    processen tellen niet (afgebroken migratie: die wordt bij de volgende start herhaald)."""
    exclude_pid = os.getpid() if exclude_pid is None else exclude_pid
    for marker in sorted(folder.glob(MIGRATION_MARKER_GLOB)):
        try:
            info = json.loads(marker.read_text(encoding="utf-8"))
            pid = int(info.get("pid") or 0)
        except (OSError, ValueError, TypeError, AttributeError):
            continue
        if pid and pid != exclude_pid and _pid_alive(pid):
            return {**info, "marker": str(marker)}
    return None


def migration_of(folder: Path, pid: int) -> dict[str, Any] | None:
    """De migratie die proces ``pid`` nu uitvoert (supervisor: niet herstarten)."""
    marker = migration_marker(folder, pid)
    try:
        info = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return info if isinstance(info, dict) and int(info.get("pid") or 0) == pid else None


def failed_migration(folder: Path) -> dict[str, Any] | None:
    """De laatste migratie die met een fout stopte (wordt gewist zodra het wel lukt)."""
    try:
        info = json.loads((folder / MIGRATION_FAILED_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return info if isinstance(info, dict) else None


def stale_migrations(folder: Path) -> list[dict[str, Any]]:
    """Markeringen van processen die midden in een migratie stopten (voor de uitleg van een
    herstartlus)."""
    out = []
    for marker in sorted(folder.glob(MIGRATION_MARKER_GLOB)):
        try:
            info = json.loads(marker.read_text(encoding="utf-8"))
            pid = int(info.get("pid") or 0)
        except (OSError, ValueError, TypeError, AttributeError):
            continue
        if pid and not _pid_alive(pid):
            out.append({**info, "marker": str(marker)})
    return out


def _owner_of(folder: Path) -> tuple[int, int] | None:
    """Als root (losse CLI-aanroep): de sleutel krijgt de eigenaar van de kernmap, niet root."""
    if os.geteuid() != 0:
        return None
    info = folder.stat()
    return info.st_uid, info.st_gid


def utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def loads(value: str | bytes | None, default: Any = None) -> Any:
    if value is None or value == "":
        return default
    return json.loads(value)


def check_schema_versions(path: Path, *, connection: sqlite3.Connection | None = None) -> None:
    have = (schema.versions_in(connection, "schema_migrations", "version")
            if connection is not None else
            schema.applied_versions(path, "schema_migrations", "version"))
    if have - {file.stem for file in MIGRATIONS_DIR.glob("*.sql")}:
        raise schema.SchemaTooNew()


_thread_state = threading.local()


def mark_off_loop() -> None:
    """Deze draad draait wel een event loop, maar niet die van de kern (taskwatch-rondeloop):
    de facade gebruikt hier de gewone wachttijden, niet de korte loopgrenzen."""
    _thread_state.off_loop = True


def _on_event_loop() -> bool:
    if getattr(_thread_state, "off_loop", False):
        return False
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _greatest(*values: Any) -> Any:
    """Zoals PostgreSQL GREATEST: NULL telt niet mee; alleen NULL geeft NULL."""
    return max((v for v in values if v is not None), default=None)


class Database:
    DIALECT = "sqlite"
    #: Subquery met de gehele getallen uit een JSON-lijst (één parameter), per motor.
    JSON_INTS = "SELECT value FROM json_each(?)"

    def __init__(self, path: Path, *, synchronous: str = "NORMAL",
                 offline_guard: bool = False) -> None:
        """``synchronous``: NORMAL is in WAL-modus corruptievrij en ~40× sneller per schrijf-
        actie (alleen de laatste commits kunnen bij stroomuitval verloren gaan). De
        recovery-rol (bibliotheekjournaal) gebruikt FULL."""
        self.path = path
        self.offline_guard = offline_guard
        self.synchronous = "FULL" if synchronous.upper() == "FULL" else "NORMAL"
        self._lock = threading.RLock()
        self._local = threading.local()
        self.read_only = False
        self.read_only_message = schema.MESSAGE
        self._schema_ok_until = 0.0
        self._converted: bool | None = None

    # -- verbinding -----------------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        now = time.monotonic()
        if self.read_only or now >= self._schema_ok_until:
            self.require_writable()
            self._schema_ok_until = now + SCHEMA_RECHECK_S
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.path, timeout=30, isolation_level=None,
                                   check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.create_function("mg_utc_measurement", 1, utc_measurement, deterministic=True)
            # PostgreSQL-namen voor scalaire max/min, zodat één SQL-tekst op beide motoren werkt
            conn.create_function("greatest", -1, _greatest, deterministic=True)
            conn.execute(f"PRAGMA synchronous={self.synchronous}")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA temp_store=MEMORY")
            conn.execute("PRAGMA busy_timeout=30000")
            self._local.conn = conn
        return conn

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    def check_schema(self) -> bool:
        if not self.read_only:
            try:
                from mediaguard.maintenance import preupdate

                recovery = os.environ.get(schema.AIO_RECOVERY_ENV)
                if recovery == "pg" or self._converted_to_pg():
                    raise schema.ConvertedToPg()
                if recovery:
                    raise schema.SchemaTooNew()
                if self.offline_guard:
                    preupdate.check_offline_schema(self.path)
                else:
                    check_schema_versions(self.path)
                    preupdate.check_encoder_schema(schema.encoder_dir(self.path.parent))
            except schema.ConvertedToPg as exc:
                self.read_only_message = schema.PG_MESSAGE
                if not exc.fixed:
                    return True  # SQLite bezet: nu weigeren, bij de volgende controle opnieuw
                self.read_only = True
            except schema.SchemaTooNew:
                self.read_only, self.read_only_message = True, schema.MESSAGE
        return self.read_only

    def _converted_to_pg(self) -> bool:
        """1.4.0: ligt er een omzettingstokenbestand, dan is PostgreSQL de waarheid en blijft
        deze SQLite alleen-lezen. Alleen ``lstat``: de 1.3.8-lezer (``preupdate.check_pg``, die bij
        een export de SQLite opent) draait hier niet (vervolgpunt MG-140 → S5)."""
        if self._converted is None:
            self._converted = any(map(os.path.lexists, schema.pg_status_files(self.path.parent)))
        return self._converted

    def require_writable(self) -> None:
        if self.check_schema():
            raise schema.SchemaTooNew()

    def startup_lock(self, *, blocking: bool = True, shared: bool = False,
                     timeout: float | None = None) -> contextlib.AbstractContextManager[None]:
        conn = getattr(self._local, "conn", None)
        if conn is not None and conn.in_transaction:
            # Deze draad houdt al het SQLite-schrijfslot. Het mapslot nu nog nemen keert de
            # volgorde om (een andere houder wacht op SQLite, deze draad op hem).
            return contextlib.nullcontext()
        if timeout is None and _on_event_loop():
            timeout = LOOP_LOCK_WAIT_S  # deze ronde mislukt (TimeoutError), de loop draait door
        return schema.startup_locks(
            self.path.parent, schema.encoder_dir(self.path.parent), blocking=blocking,
            shared=shared, timeout=timeout,
        )

    def initialize(self, *, pre_update_set: Path | None = None,
                   encoder_migrations: Path | None = None) -> Path | None:
        """Initialiseer de database en geef de werkelijk gebruikte herstelset terug."""
        if os.environ.get(schema.AIO_RECOVERY_ENV):
            self.check_schema()
            return
        folder = self.path.parent
        if not folder.is_dir():
            with self.startup_lock(timeout=MIGRATION_LOCK_WAIT_S):
                if self.check_schema():
                    return
                folder.mkdir(parents=True, exist_ok=True)
        with self.startup_lock(timeout=MIGRATION_LOCK_WAIT_S):
            if not self.offline_guard:
                from mediaguard.maintenance.preupdate import resume_standalone_start

                try:
                    resumed = resume_standalone_start(folder, MIGRATIONS_DIR)
                except schema.ConvertedToPg:
                    # alleen-lezen met PG_MESSAGE, niets hervatten; bij de start ook als de
                    # SQLite alleen tijdelijk bezet was (een herstart kijkt opnieuw)
                    self.read_only, self.read_only_message = True, schema.PG_MESSAGE
                    return None
                if resumed:
                    return resumed
            if not self.check_schema():
                try:
                    return self._initialize(pre_update_set, encoder_migrations)
                except schema.SchemaTooNew:
                    self.read_only = True

    def _initialize(self, pre_update_set: Path | None,
                    encoder_migrations: Path | None) -> Path | None:
        from mediaguard.maintenance import preupdate

        folder = self.path.parent
        conn = self._connect()
        if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
            # De omschakeling mag alleen buiten een transactie. Een exclusief slot
            # op deze korte verbinding blijft na COMMIT staan tot de verbinding sluit.
            with contextlib.closing(sqlite3.connect(self.path, timeout=30)) as setup:
                setup.execute("PRAGMA locking_mode=EXCLUSIVE")
                setup.execute("BEGIN EXCLUSIVE")
                self._check_write_schema(setup)
                setup.commit()
                setup.execute("PRAGMA journal_mode=WAL")

        marker = migration_marker(folder)
        with self._migration_transaction(conn):
            for old in stale_migrations(folder):
                with contextlib.suppress(OSError):
                    Path(old["marker"]).unlink()
            # Na een containerherstart kan de afgebroken poging hetzelfde pid hebben.
            with contextlib.suppress(OSError):
                marker.unlink()
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations("
                "version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
            )
            applied = {r["version"] for r in conn.execute("SELECT version FROM schema_migrations")}
        pending = [f for f in sorted(MIGRATIONS_DIR.glob("*.sql")) if f.stem not in applied]
        if not pending and encoder_migrations is None:
            with contextlib.suppress(OSError):
                (folder / MIGRATION_FAILED_FILE).unlink()
            return
        info = {"pid": os.getpid(), "since": utcnow(), "role": os.environ.get("MG_ROLE", ""),
                "from": max(applied) if applied else None,
                "to": pending[-1].stem if pending else None,
                "pending": len(pending)}
        with contextlib.suppress(OSError):
            marker.write_text(json.dumps(info), encoding="utf-8")
        try:
            # Bij een losse kern blijven de oude migratiestappen afzonderlijk bewaakt.
            # De eventidentiteit en haar opvolgers vormen één transactie vanaf schema 151.
            first_protected = next((f for f in pending if f.stem >= "151_"), None)
            used_set = None
            previous = max(applied, default="")
            with contextlib.ExitStack() as locks:
                supervised = pre_update_set is not None
                if applied:
                    engines = locks.enter_context(
                        preupdate.reserve_encoders(schema.encoder_dir(folder)))
                if supervised:
                    # Dezelfde schrijftransactie omvat de definitieve set en alle migraties,
                    # ook wanneer alleen de encoder achterloopt.
                    locks.enter_context(self._migration_transaction(conn))
                if applied:
                    with self._migration_transaction(conn):
                        data_version = conn.execute("PRAGMA data_version").fetchone()[0]
                        used_set = self._backup_before_migration(
                            previous if pending else None, info["to"],
                            required=True, archive=pre_update_set,
                        )
                if used_set is not None and (supervised or encoder_migrations is not None):
                    engines.origin = preupdate.record_commit(folder, used_set)
                for file in pending:
                    if applied and file == first_protected:
                        locks.enter_context(self._migration_transaction(conn))
                        # Eigen voorafgaande migraties wijzigen data_version op deze verbinding
                        # niet. Een andere SQLite-commit vergt een nieuwe poging met verse set.
                        if conn.execute("PRAGMA data_version").fetchone()[0] != data_version:
                            raise RuntimeError("de kern is na de herstelset gewijzigd")
                        previous = conn.execute(
                            "SELECT max(version) FROM schema_migrations"
                        ).fetchone()[0] or ""
                        if previous.startswith("155_") and any(
                            f.stem == "157_connector_evidence" for f in pending
                        ):
                            from mediaguard.connector.evidence import check_155_reader

                            check_155_reader(conn)
                    if file.stem == "157_connector_evidence":
                        from mediaguard.connector.evidence import freeze_existing

                        with self._migration_transaction(conn):
                            if not conn.execute("SELECT 1 FROM schema_migrations WHERE version=?",
                                                (file.stem,)).fetchone():
                                self._apply_migration(conn, file)
                                freeze_existing(conn, previous=previous)
                    else:
                        self._apply_migration(conn, file)
                if encoder_migrations is not None:
                    if used_set is None:
                        raise RuntimeError("de volledige herstelset voor de AV1-migratie ontbreekt")
                    preupdate.migrate_encoders(list(engines.encoders.values()), encoder_migrations)
                if used_set is not None and (supervised or encoder_migrations is not None):
                    engines.begin(folder, used_set, conn)
            if used_set is not None and (supervised or encoder_migrations is not None):
                preupdate.finish_commit(folder)
        except schema.SchemaTooNew:
            raise  # normale herstelweergave, geen mislukte migratie
        except BaseException as exc:
            # voor de uitleg van een herstartlus (supervisor): welke stap, welke fout
            with contextlib.suppress(OSError):
                (folder / MIGRATION_FAILED_FILE).write_text(json.dumps({
                    **info, "at": utcnow(),
                    "error": f"{type(exc).__name__}: {exc}"[:300]}), encoding="utf-8")
            raise
        else:
            with contextlib.suppress(OSError):
                (folder / MIGRATION_FAILED_FILE).unlink()
        finally:
            with contextlib.suppress(OSError):
                marker.unlink()
        return used_set

    def _check_write_schema(self, conn: sqlite3.Connection) -> None:
        try:
            check_schema_versions(self.path, connection=conn)
        except schema.SchemaTooNew:
            self.read_only = True
            raise

    @contextmanager
    def _migration_transaction(self, conn: sqlite3.Connection) -> Iterator[None]:
        if conn.in_transaction:
            self._check_write_schema(conn)
            yield
            return
        with self._lock, conn:
            _begin_immediate_waiting(conn)
            self._check_write_schema(conn)
            yield

    def _apply_migration(self, conn: sqlite3.Connection, file: Path) -> None:
        version = file.stem
        sql = file.read_text(encoding="utf-8")
        with self._migration_transaction(conn):
            # Core en recovery kunnen dezelfde migratie klaar hebben staan.
            if conn.execute("SELECT 1 FROM schema_migrations WHERE version=?",
                            (version,)).fetchone() is not None:
                return
            if version == "151_outbox_event_identity":
                conn.create_function("mg_legacy_event", 5, _legacy_event, deterministic=True)
            if version == "156_outbox_cursor_history":
                event_keys.ensure_key(event_keys.key_path(self.path.parent))
                row = conn.execute("SELECT cursor_key FROM outbox_retention WHERE singleton=1"
                                   ).fetchone()
                if row and isinstance(row[0], str) and row[0].startswith(event_keys.LEGACY_PREFIX):
                    event_keys.load_legacy(self.path.parent, row[0])
                    conn.execute("UPDATE outbox_retention SET cursor_key=? WHERE singleton=1",
                                 (event_keys.KEY_REF,))
            for statement in _split_sql(sql):
                conn.execute(statement)
            conn.execute(
                "INSERT INTO schema_migrations(version, applied_at) VALUES (?,?)",
                (version, utcnow()),
            )

    def _backup_before_migration(
        self, current: str | None, target: str | None, *, required: bool = False,
        archive: Path | None = None,
    ) -> Path | None:
        """Verifieer bij een beschermde migratie een actuele herstelset."""
        made = archive or os.environ.get("MG_PRE_UPDATE_SET")
        from mediaguard import __version__
        from mediaguard.maintenance import preupdate

        if not required and made and preupdate._read_meta(Path(made)) is not None:
            return Path(made)
        try:
            if required and made:
                path = Path(made)
                current_turn = (archive is not None
                                or preupdate.claim_snapshot(self.path.parent, path))
                if current_turn and preupdate.matches_sources(path, self.path, current, target):
                    return path
            encoder = schema.encoder_dir(self.path.parent)
            return preupdate.make_set(
                self.path.parent / "backups" / preupdate.FOLDER, self.path,
                encode_dir=encoder if required and encoder.is_dir() else None,
                from_schema=current, to_schema=target,
                from_version=preupdate._previous_version(self.path), to_version=__version__,
                reason="update" if required else "migratie", preserve=Path(made) if made else None,
                supervised=archive is not None,
            )
        except preupdate.SetError as exc:
            if exc.disk and not required:
                LOGGER.warning("back-up vóór migratie mislukt: %s", exc)
                return
            raise RuntimeError(f"back-up vóór migratie mislukt: {exc}") from exc
        except (OSError, sqlite3.Error) as exc:
            raise RuntimeError(f"back-up vóór migratie mislukt: {exc}") from exc

    def maintenance(self, *, vacuum: bool = False) -> None:
        """Dagelijks: statistieken bijwerken en de WAL inkorten; wekelijks ook VACUUM.

        Zonder startslot (1.3.6): SQLite houdt andere schrijvers zelf tegen, en het slot liet
        kern en recovery tijdens een lange VACUUM ook op elke gewone schrijfactie wachten."""
        with self._lock:
            conn = self._connect()
            # ANALYZE houdt het schrijfslot vast: per index hooguit ~1000 rijen bekijken, zodat
            # het bij een grote bibliotheek een fractie van een seconde duurt (rapport 31)
            conn.execute(f"PRAGMA analysis_limit={ANALYSIS_LIMIT}")
            conn.execute("PRAGMA optimize")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            if vacuum:
                conn.execute("VACUUM")

    def free_ratio(self) -> float:
        """Aandeel lege pagina's (na opruimen); bepaalt of VACUUM de moeite waard is."""
        row = self._connect().execute(
            "SELECT (SELECT freelist_count FROM pragma_freelist_count()) * 1.0 / "
            "MAX(1, (SELECT page_count FROM pragma_page_count()))").fetchone()
        return float(row[0] or 0) if row else 0.0

    # -- helpers --------------------------------------------------------------------
    @contextmanager
    def _write_transaction(self, *, blocking: bool = True) -> Iterator[sqlite3.Connection]:
        # Geen startslot (1.3.6): het nachtonderhoud hield het exclusief vast en elke
        # schrijfactie van kern (collect_handoffs op de event loop) en recovery wachtte er
        # zonder einde op: herstartlus. Een migratie draait alleen bij het opstarten, vóór de
        # eerste schrijfactie; _check_write_schema onder BEGIN IMMEDIATE vangt een nieuwer schema.
        if not self._lock.acquire(blocking=blocking):
            raise BlockingIOError
        try:
            conn = self._connect()
            if conn.in_transaction:
                yield conn
                return
            if not blocking:
                conn.execute("PRAGMA busy_timeout=0")
            try:
                conn.execute("BEGIN IMMEDIATE")
            finally:
                if not blocking:
                    conn.execute("PRAGMA busy_timeout=30000")
            try:
                # Ook een migratie die alleen het SQLite-slot gebruikt kan tijdens
                # het wachten op BEGIN IMMEDIATE zijn vastgelegd.
                self._check_write_schema(conn)
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            self._lock.release()

    def transaction(self) -> contextlib.AbstractContextManager[sqlite3.Connection]:
        return self._write_transaction()

    @contextmanager
    def durable_transaction(self) -> Iterator[sqlite3.Connection]:
        """Leg het journaal op schijf vast vóór een afzonderlijke bestandsbewerking."""
        with self.startup_lock(), self._lock:
            conn = self._connect()
            if conn.in_transaction:
                raise RuntimeError("Een bestandsbewerking vereist een eigen duurzame boeking")
            previous = conn.execute("PRAGMA synchronous").fetchone()[0]
            if previous < 2:  # SQLite FULL
                conn.execute("PRAGMA synchronous=FULL")
            try:
                with self.transaction() as transaction:
                    yield transaction
            finally:
                if previous < 2:
                    conn.execute(f"PRAGMA synchronous={int(previous)}")

    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        if sql.lstrip().upper().startswith(("PRAGMA", "VACUUM")):
            # SQLite staat sommige instellingen en onderhoud alleen buiten een transactie toe.
            with self.startup_lock(), self._lock:
                return self._connect().execute(sql, params).rowcount
        with self._write_transaction() as conn:
            return conn.execute(sql, params).rowcount

    def try_execute(self, sql: str, params: Sequence[Any] = ()) -> bool:
        """Schrijf alleen als de schrijfvergrendeling nu vrij is (nooit wachten). Voor
        logregels in tijdkritische paden (fork-hooks met 3 s time-out)."""
        try:
            with self._write_transaction(blocking=False) as conn:
                conn.execute(sql, params)
            return True
        except (BlockingIOError, sqlite3.OperationalError):
            return False  # database bezet door een ander proces: later opnieuw

    def execute_insert(self, sql: str, params: Sequence[Any] = ()) -> int:
        with self._write_transaction() as conn:
            cur = conn.execute(sql, params)
            return int(cur.lastrowid or 0)

    def table_exists(self, name: str) -> bool:
        return self.fetch_one("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                              (name,)) is not None

    def fetch_one(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        cur = self._connect().execute(sql, params)
        row: sqlite3.Row | None = cur.fetchone()
        return row

    def fetch_all(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        return list(self._connect().execute(sql, params).fetchall())

    def fetch_dicts(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        return [dict(r) for r in self.fetch_all(sql, params)]

    def iter_dicts(self, sql: str, params: Sequence[Any] = ()) -> Iterator[dict[str, Any]]:
        with contextlib.closing(self._connect().execute(sql, params)) as rows:
            for row in rows:
                yield dict(row)

    def backup_to(self, target: Path) -> None:
        """Consistente online back-up via de SQLite backup-API (WAL-veilig).

        Via een eigen leesverbinding en in één stap (= één leestransactie, dus een
        consistente momentopname). Zonder startslot: dat liet alle schrijvers (ook de web-UI)
        minutenlang wachten. Een kopie met een nieuwer schema wordt achteraf geweigerd."""
        self.require_writable()
        try:
            self._backup_to(target)
            check_schema_versions(target)
        except schema.SchemaTooNew:
            target.unlink(missing_ok=True)
            raise

    def _backup_to(self, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        src = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=30)
        dest = sqlite3.connect(target)
        try:
            src.backup(dest)
        finally:
            dest.close()
            src.close()


def _legacy_event(*fields: str | int | None) -> bytes:
    # Het aflevervlaggetje kan wijzigen en hoort daarom niet bij de identiteit.
    return b"\x00" + hashlib.sha256(dumps(fields).encode("utf-8")).digest()[:16]


def _begin_immediate_waiting(conn: sqlite3.Connection,
                             max_wait_s: float = MIGRATION_LOCK_WAIT_S) -> None:
    """BEGIN IMMEDIATE, ook als een ander proces lang bezig is (bv. een zware migratie in
    core terwijl recovery start). Gewoon geduld, geen fout: een fout gaf een herstartlus."""
    deadline = time.monotonic() + max_wait_s
    while True:
        try:
            conn.execute("BEGIN IMMEDIATE")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or time.monotonic() > deadline:
                raise
            LOGGER.info("database bezet (andere migratie?); wacht")


def _split_sql(sql: str) -> list[str]:
    """Splits op ';' aan regeleinde; triggers met BEGIN..END blijven heel."""
    statements: list[str] = []
    buffer: list[str] = []
    depth = 0
    for line in sql.splitlines():
        stripped = line.strip()
        if stripped.startswith("--") and not buffer:
            continue
        buffer.append(line)
        upper = stripped.upper()
        if upper.endswith("BEGIN") or " BEGIN" in upper and upper.startswith("CREATE TRIGGER"):
            depth += 1
        if upper in ("END;", "END"):
            depth = max(0, depth - 1)
        if stripped.endswith(";") and depth == 0:
            stmt = "\n".join(buffer).strip()
            if stmt.rstrip(";").strip():
                statements.append(stmt)
            buffer = []
    rest = "\n".join(buffer).strip()
    if rest.rstrip(";").strip():
        statements.append(rest)
    return statements


# =========================================================================================
# PostgreSQL-facade (MediaGuard 1.4.0, ADR-0026; ontwerp MG-140 §2.6–§2.8)
#
# Zelfde publieke vorm als ``Database``. De kern schakelt over zodra het basisschema (S2b) en
# het cluster in de AIO (S1) er zijn; tot dan bewijzen alleen de facadetests deze code.
# =========================================================================================
PG_MIGRATIONS_DIR = Path(__file__).parent / "migrations_pg" / schema.PG_SCHEMA
#: Vaste advisory-sleutels (bigint, < 2**32 zodat ze in pg_locks.objid staan).
LOCK_KEY_CORE_WRITE = 0x4D47_0001  # één schrijver per schema (pg_advisory_xact_lock)
LOCK_KEY_CORE_FILES = 0x4D47_0002  # bestandswerk core/recovery (startup_lock, sessieslot)
LOCK_KEY_CORE_MIGRATION = 0x4D47_0003  # migratierunner (sessieslot)
LONG_TRANSACTION_S = 60.0  # langere schrijftransacties komen met de aanroeper in het log
READ_POOL_MAX = 6
READ_POOL_WAIT_LOOP_S = 2.0
READ_POOL_WAIT_S = 30.0
LOOP_PG_LOCK_TIMEOUT = "2s"
LOOP_PG_STATEMENT_TIMEOUT = "5s"
CONNECT_TIMEOUT_S = 2  # PostgreSQL weg (start, herstart): snel falen, nooit hangen


class Error(Exception):
    """Databasefout van de facade (vervangt sqlite3.Error)."""


class Busy(Error):
    """Een slot of de pool was niet binnen de grens vrij; deze ronde mislukt."""


class Integrity(Error):
    """Schending van een sleutel- of andere beperking."""


#: Databasefouten van beide motoren, voor ``except`` buiten de facade (MG-140 S3b).
ERRORS: tuple[type[Exception], ...] = (sqlite3.Error, Error)


def _map_error(exc: Exception) -> Error:
    from psycopg import IntegrityError, errors

    if isinstance(exc, errors.LockNotAvailable | errors.QueryCanceled):
        return Busy(str(exc))
    if isinstance(exc, IntegrityError):
        return Integrity(str(exc))
    return Error(str(exc))


_DOLLAR_TAG = re.compile(r"\$[A-Za-z_]*\$")
_SAVEPOINT_SQL = re.compile(r"\s*(SAVEPOINT|RELEASE|ROLLBACK\s+TO)\b", re.IGNORECASE)


@functools.lru_cache(maxsize=4096)
def translate_sql(sql: str) -> tuple[str, str | None]:
    """SQLite-parameters naar psycopg: ``?`` → ``%s``, ``:naam`` → ``%(naam)s`` en een
    letterlijke ``%`` → ``%%``. Tekst tussen quotes, commentaar en ``$$``-blokken blijft
    ongemoeid, net als ``::type``. Geeft (tekst, stijl); stijl None = geen parameters, en dan
    gaat de oorspronkelijke tekst ongewijzigd naar PostgreSQL."""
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


class Row(tuple):  # noqa: SLOT001 - zoals sqlite3.Row: per rij een verwijzing naar de index
    """Rij met toegang per index én per kolomnaam (naam ook zonder hoofdlettergevoeligheid)."""

    _index: dict[str, int]
    _lower: dict[str, int]

    def __new__(cls, values: Sequence[Any], index: dict[str, int],
                lower: dict[str, int]) -> Row:
        row = super().__new__(cls, values)
        row._index, row._lower = index, lower
        return row

    def __getitem__(self, key):  # type: ignore[no-untyped-def,override]
        if isinstance(key, str):
            pos = self._index.get(key)
            if pos is None:
                pos = self._lower.get(key.lower())
            if pos is None:
                raise KeyError(key)
            return tuple.__getitem__(self, pos)
        return tuple.__getitem__(self, key)

    def keys(self) -> list[str]:
        return list(self._index)


def _row_factory(cursor):  # type: ignore[no-untyped-def]
    index: dict[str, int] = {}
    lower: dict[str, int] = {}
    for pos, column in enumerate(cursor.description or ()):
        index.setdefault(column.name, pos)  # dubbele naam: de eerste telt, zoals sqlite3
        lower.setdefault(column.name.lower(), pos)
    return lambda values: Row(values, index, lower)


class PgConnection:
    """Verbinding zoals de aanroepers haar van sqlite3 kennen: ``execute`` met ``?``/``:naam``
    en rijen met naamtoegang. Fouten komen als :class:`Error` (met de psycopg-fout als oorzaak)."""

    def __init__(self, raw: Any) -> None:
        self.raw = raw
        self.savepoints = False  # aan binnen een schrijftransactie van de facade

    def _cursor(self) -> Any:
        from psycopg import Error as PgError

        try:
            return self.raw.cursor()
        except PgError as exc:  # verbinding gesloten
            raise _map_error(exc) from exc

    def _run(self, call: Any, query: str, args: Any) -> None:
        from psycopg import Error as PgError

        if not self.savepoints or _SAVEPOINT_SQL.match(query):
            # Eigen SAVEPOINT/RELEASE/ROLLBACK TO van de aanroeper niet omhullen: RELEASE van
            # mg_stmt zou zijn savepoint meteen vernietigen (api/settings.py simulate).
            try:
                call(query, args)
            except PgError as exc:
                raise _map_error(exc) from exc
            return
        # Zoals SQLite: een mislukt statement draait alleen zichzelf terug. Een aanroeper die
        # de fout afvangt en doorgaat, verliest dus nooit stil het eerdere werk van de transactie.
        try:
            self.raw.execute("SAVEPOINT mg_stmt")
            call(query, args)
            self.raw.execute("RELEASE SAVEPOINT mg_stmt")
        except PgError as exc:
            with contextlib.suppress(PgError):
                self.raw.execute("ROLLBACK TO SAVEPOINT mg_stmt")
                self.raw.execute("RELEASE SAVEPOINT mg_stmt")
            raise _map_error(exc) from exc

    def execute(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> Any:
        query, style = translate_sql(sql)
        if style is None and params:
            raise Error("parameters meegegeven bij SQL zonder plaatshouders")
        cursor = self._cursor()
        self._run(cursor.execute, query, params if style else None)
        return cursor

    def executemany(self, sql: str, seq: Sequence[Sequence[Any]]) -> Any:
        query, style = translate_sql(sql)
        seq = list(seq)
        if style is None and any(seq):
            raise Error("parameters meegegeven bij SQL zonder plaatshouders")
        cursor = self._cursor()
        self._run(cursor.executemany, query, seq if style else [() for _ in seq])
        return cursor

    def execute_script(self, sql: str) -> None:
        """Meerdere statements zonder parameters (migratiebestanden), ongewijzigd."""
        from psycopg import Error as PgError

        try:
            self.raw.execute(sql)
        except PgError as exc:
            raise _map_error(exc) from exc

    @property
    def in_transaction(self) -> bool:
        from psycopg.pq import TransactionStatus

        return bool(self.raw.info.transaction_status != TransactionStatus.IDLE)


def _role() -> str:
    return os.environ.get("MG_ROLE") or "core"


class PgDatabase:
    """De facade van ``Database`` op PostgreSQL.

    - Lezen: een leespool met ``default_transaction_read_only=on`` (autocommit); een
      schrijfactie via een leesroute faalt hard.
    - Schrijven: procesbreed ``RLock`` met time-out (op de loop ``LOOP_LOCK_WAIT_S``) →
      de ene schrijfverbinding → ``BEGIN`` → ``pg_advisory_xact_lock`` → schemacontrole → werk
      → ``COMMIT``. Per proces wacht dus hooguit één verbinding op het advisory lock.
    - Bestandswerk (``startup_lock``): Python-slot per proces, daarna een sessie-advisory-lock
      op een eigen verbinding (tussen processen).
    """

    DIALECT = "postgres"
    JSON_INTS = "SELECT value::bigint FROM jsonb_array_elements_text(?::jsonb)"

    def __init__(self, path: Path, *, dsn: str | None = None, synchronous: str = "NORMAL",
                 offline_guard: bool = False) -> None:
        self.path = path
        self.dsn = dsn if dsn is not None else os.environ.get("MG_PG_DSN", "")
        self.offline_guard = offline_guard
        self.synchronous = "FULL" if synchronous.upper() == "FULL" else "NORMAL"
        self._lock = threading.RLock()  # schrijfslot in het proces
        self._files_lock = threading.RLock()  # bestandswerk-slot in het proces
        self._local = threading.local()
        self._pool: Any = None
        self._pool_guard = threading.Lock()
        self._writer: PgConnection | None = None
        self._files: PgConnection | None = None
        self.read_only = False
        self._schema_ok_until = 0.0

    # -- verbindingen ---------------------------------------------------------------------
    def _conninfo(self, **settings: str) -> str:
        from psycopg.conninfo import make_conninfo

        options = " ".join(f"-c {k}={v}" for k, v in
                           {"search_path": f"{schema.PG_SCHEMA},public", **settings}.items())
        return make_conninfo(self.dsn, options=options, connect_timeout=CONNECT_TIMEOUT_S,
                             application_name=f"mediaguard-{_role()}")

    def _connect(self, **settings: str) -> PgConnection:
        import psycopg

        try:
            raw = psycopg.connect(self._conninfo(**settings), autocommit=True,
                                  row_factory=_row_factory)
        except psycopg.OperationalError as exc:  # server (nog) niet bereikbaar: deze ronde mislukt
            raise Busy(f"PostgreSQL niet bereikbaar: {exc}") from exc
        except psycopg.Error as exc:
            raise _map_error(exc) from exc
        return PgConnection(raw)

    def _read_pool(self) -> Any:
        with self._pool_guard:
            if self._pool is None:
                from psycopg_pool import ConnectionPool

                self._pool = ConnectionPool(
                    self._conninfo(default_transaction_read_only="on"), min_size=1,
                    max_size=READ_POOL_MAX, open=True, name=f"mg-lees-{_role()}",
                    check=ConnectionPool.check_connection,  # na een PG-herstart: geen dode
                    kwargs={"autocommit": True, "row_factory": _row_factory})
            return self._pool

    @staticmethod
    def _usable(conn: PgConnection | None) -> bool:
        return conn is not None and not conn.raw.closed and not conn.raw.broken

    def _write_conn(self) -> PgConnection:
        if not self._usable(self._writer):
            # Besluit regisseur (harde eis voortgang): ook de kern commit synchroon, zodat een
            # bevestigde commit een procesdood van PostgreSQL overleeft (zoals SQLite NORMAL).
            self._writer = self._connect(synchronous_commit="on")
        assert self._writer is not None
        return self._writer

    def close(self) -> None:
        for conn in (self._writer, self._files):
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.raw.close()
        self._writer = self._files = None
        with self._pool_guard:
            if self._pool is not None:
                self._pool.close()
                self._pool = None

    # -- schema ---------------------------------------------------------------------------
    def check_schema(self) -> bool:
        if not self.read_only:
            try:
                if os.environ.get(schema.AIO_RECOVERY_ENV):
                    raise schema.SchemaTooNew()
                with self._reader(check=False) as conn:
                    self._compare_versions(conn)
            except schema.SchemaTooNew:
                self.read_only = True
        return self.read_only

    def _compare_versions(self, conn: PgConnection) -> None:
        if schema.pg_applied_versions(conn) - schema.pg_known_versions(PG_MIGRATIONS_DIR):
            raise schema.SchemaTooNew()

    def require_writable(self) -> None:
        if self.check_schema():
            raise schema.SchemaTooNew()

    def _check_cached(self) -> None:
        now = time.monotonic()
        if self.read_only or now >= self._schema_ok_until:
            self.require_writable()
            self._schema_ok_until = now + SCHEMA_RECHECK_S

    def _check_write_schema(self, conn: PgConnection) -> None:
        try:
            self._compare_versions(conn)
        except schema.SchemaTooNew:
            self.read_only = True
            raise

    # -- sloten ---------------------------------------------------------------------------
    @staticmethod
    def _take(lock: Any, timeout: float, what: str, error: type[Exception]) -> None:
        start = time.monotonic()
        while True:
            remaining = timeout - (time.monotonic() - start)
            if remaining <= 0:
                LOGGER.error("%s na %.1f s niet verkregen", what, time.monotonic() - start)
                raise error(f"{what} na {time.monotonic() - start:.1f} s niet verkregen")
            if lock.acquire(timeout=min(remaining, schema.LOCK_REPORT_S)):
                return
            if time.monotonic() - start < timeout:
                LOGGER.warning("wacht al %.0f s op %s", time.monotonic() - start, what)

    def _holder_text(self, conn: PgConnection, key: int) -> str:
        with contextlib.suppress(Error):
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

    # -- schrijven ------------------------------------------------------------------------
    @contextmanager
    def _write_transaction(self, *, blocking: bool = True,
                           durable: bool = False) -> Iterator[PgConnection]:
        current: PgConnection | None = getattr(self._local, "tx", None)
        if current is not None:
            if durable:
                raise RuntimeError("Een bestandsbewerking vereist een eigen duurzame boeking")
            yield current
            return
        loop = _on_event_loop()
        if blocking:
            self._take(self._lock, LOOP_LOCK_WAIT_S if loop else schema.LOCK_TIMEOUT_S,
                       "schrijfslot", Busy)
        elif not self._lock.acquire(blocking=False):
            raise BlockingIOError
        try:
            if blocking:
                self._check_cached()
            elif self.read_only:  # nooit wachten: de exacte controle volgt onder het slot
                raise schema.SchemaTooNew()
            conn = self._write_conn()
            started = time.monotonic()
            try:
                try:
                    conn.execute("BEGIN")
                except Error:
                    if self._usable(conn):
                        raise
                    conn = self._write_conn()  # eenmalig opnieuw verbinden (PG-herstart)
                    conn.execute("BEGIN")
                if loop:
                    conn.execute(f"SET LOCAL lock_timeout = '{LOOP_PG_LOCK_TIMEOUT}'")
                    conn.execute(f"SET LOCAL statement_timeout = '{LOOP_PG_STATEMENT_TIMEOUT}'")
                else:
                    conn.execute(f"SET LOCAL lock_timeout = '{int(schema.LOCK_TIMEOUT_S)}s'")
                if durable:
                    conn.execute("SET LOCAL synchronous_commit = on")
                if blocking:
                    conn.execute("SELECT pg_advisory_xact_lock(?)", (LOCK_KEY_CORE_WRITE,))
                elif not conn.execute("SELECT pg_try_advisory_xact_lock(?)",
                                      (LOCK_KEY_CORE_WRITE,)).fetchone()[0]:
                    raise BlockingIOError
                self._check_write_schema(conn)
                self._local.tx = conn
                conn.savepoints = True
                yield conn
                conn.savepoints = False
                from psycopg.pq import TransactionStatus

                if conn.raw.info.transaction_status == TransactionStatus.INERROR:
                    raise Error("transactie afgebroken door een eerdere fout; teruggedraaid")
                conn.execute("COMMIT")
            except BaseException:
                conn.savepoints = False
                self._rollback(conn)
                raise
            finally:
                self._local.tx = None
                took = time.monotonic() - started
                if took > LONG_TRANSACTION_S:
                    LOGGER.warning("schrijftransactie duurde %.1f s (grens %.0f s); aanroeper:\n%s",
                                   took, LONG_TRANSACTION_S,
                                   "".join(traceback.format_stack(limit=8)[:-3]))
        finally:
            self._lock.release()

    def _rollback(self, conn: PgConnection) -> None:
        try:
            if self._usable(conn) and conn.in_transaction:
                conn.execute("ROLLBACK")
        except Exception:  # verbinding stuk: weg ermee, de volgende schrijver maakt een nieuwe
            with contextlib.suppress(Exception):
                conn.raw.close()

    def transaction(self) -> contextlib.AbstractContextManager[PgConnection]:
        return self._write_transaction()

    @contextmanager
    def durable_transaction(self) -> Iterator[PgConnection]:
        """Commit wacht op de WAL-fsync, vóór een afzonderlijke bestandsbewerking."""
        if getattr(self._local, "tx", None) is not None:
            raise RuntimeError("Een bestandsbewerking vereist een eigen duurzame boeking")
        with self.startup_lock(), self._write_transaction(durable=True) as conn:
            yield conn

    def execute(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> int:
        if sql.lstrip().upper().startswith("VACUUM"):
            return self._outside_transaction(sql)
        with self._write_transaction() as conn:
            return int(conn.execute(sql, params).rowcount)

    def _outside_transaction(self, sql: str) -> int:
        """VACUUM mag niet in een transactie; wel onder het schrijfslot van het proces."""
        self._take(self._lock, LOOP_LOCK_WAIT_S if _on_event_loop() else schema.LOCK_TIMEOUT_S,
                   "schrijfslot", Busy)
        try:
            self._check_cached()
            return int(self._write_conn().execute(sql).rowcount)
        finally:
            self._lock.release()

    def try_execute(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> bool:
        """Schrijf alleen als het schrijfslot nu vrij is (nooit wachten)."""
        try:
            with self._write_transaction(blocking=False) as conn:
                conn.execute(sql, params)
            return True
        except (BlockingIOError, Busy):
            return False

    def execute_insert(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> int:
        """Geeft de nieuwe sleutel (vervangt ``lastrowid``): de eerste kolom van ``RETURNING``;
        zonder ``RETURNING`` wordt ``RETURNING id`` toegevoegd. Geen rij (ON CONFLICT DO
        NOTHING) geeft 0."""
        if not re.search(r"\bRETURNING\b", sql, re.IGNORECASE):
            # op een eigen regel: een afsluitend --commentaar slokt het anders op
            sql = f"{sql.rstrip().rstrip(';')}\nRETURNING id"
        from psycopg import Error as PgError

        with self._write_transaction() as conn:
            cursor = conn.execute(sql, params)
            try:
                row = cursor.fetchone()
            except PgError as exc:
                raise _map_error(exc) from exc
            return int(row[0]) if row and row[0] is not None else 0

    # -- lezen ----------------------------------------------------------------------------
    @contextmanager
    def _reader(self, *, check: bool = True) -> Iterator[PgConnection]:
        current: PgConnection | None = getattr(self._local, "tx", None)
        if current is not None:
            yield current
            return
        if check:
            self._check_cached()
        from psycopg_pool import PoolTimeout

        loop = _on_event_loop()
        try:
            with self._read_pool().connection(
                    timeout=READ_POOL_WAIT_LOOP_S if loop else READ_POOL_WAIT_S) as raw:
                conn = PgConnection(raw)
                conn.execute(f"SET statement_timeout = "
                             f"'{LOOP_PG_STATEMENT_TIMEOUT if loop else 0}'")
                yield conn
        except PoolTimeout as exc:
            raise Busy(f"leespool vol: {exc}") from exc

    def table_exists(self, name: str) -> bool:
        return self.fetch_one("SELECT to_regclass(?) IS NOT NULL AS t",
                              (f"{schema.PG_SCHEMA}.{name}",))["t"]  # type: ignore[index]

    def fetch_one(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> Row | None:
        with self._reader() as conn:
            row: Row | None = conn.execute(sql, params).fetchone()
            return row

    def fetch_all(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> list[Row]:
        with self._reader() as conn:
            return list(conn.execute(sql, params).fetchall())

    def fetch_dicts(self, sql: str,
                    params: Sequence[Any] | dict[str, Any] = ()) -> list[dict[str, Any]]:
        return [dict(r) for r in self.fetch_all(sql, params)]

    def iter_dicts(self, sql: str,
                   params: Sequence[Any] | dict[str, Any] = ()) -> Iterator[dict[str, Any]]:
        with self._reader() as conn:
            for row in conn.execute(sql, params):
                yield dict(row)

    # -- bestandswerk-slot ------------------------------------------------------------------
    def startup_lock(self, *, blocking: bool = True, shared: bool = False,
                     timeout: float | None = None) -> contextlib.AbstractContextManager[None]:
        if shared:
            raise ValueError("een gedeeld bestandswerk-slot bestaat niet meer (ontwerp §2.8)")
        if getattr(self._local, "tx", None) is not None:
            # Deze draad houdt al het schrijfslot; het bestandswerk-slot komt altijd eerst.
            return contextlib.nullcontext()
        if timeout is None:
            timeout = LOOP_LOCK_WAIT_S if _on_event_loop() else schema.LOCK_TIMEOUT_S
        return self._file_lock(blocking, timeout)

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
            self._take(self._files_lock, timeout, "bestandswerk-slot", TimeoutError)
        elif not self._files_lock.acquire(blocking=False):
            raise BlockingIOError
        try:
            if not self._usable(self._files):
                self._files = self._connect()
            conn = self._files
            assert conn is not None
            try:
                self._advisory_session_lock(conn, LOCK_KEY_CORE_FILES, blocking, deadline,
                                            "bestandswerk-slot")
            except Error:
                if self._usable(conn):
                    raise
                self._files = conn = self._connect()  # eenmalig opnieuw (PG-herstart)
                self._advisory_session_lock(conn, LOCK_KEY_CORE_FILES, blocking, deadline,
                                            "bestandswerk-slot")
            self._local.files = 1
            try:
                yield
            finally:
                self._local.files = 0
                try:
                    conn.execute("SELECT pg_advisory_unlock(?)", (LOCK_KEY_CORE_FILES,))
                except Error:  # verbinding weg = slot weg
                    with contextlib.suppress(Exception):
                        conn.raw.close()
        finally:
            self._files_lock.release()

    def _advisory_session_lock(self, conn: PgConnection, key: int, blocking: bool,
                               deadline: float, what: str) -> None:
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
                raise TimeoutError(f"{what} na {time.monotonic() - start:.0f} s niet "
                                   f"verkregen; houder: {text}")
            wait_ms = max(1, int(min(remaining, schema.LOCK_REPORT_S) * 1000))
            try:
                conn.execute(f"SET lock_timeout = {wait_ms}")
                conn.execute("SELECT pg_advisory_lock(?)", (key,))
                return
            except Busy:
                if deadline - time.monotonic() > 0:
                    LOGGER.warning("wacht al %.0f s op %s; houder: %s",
                                   time.monotonic() - start, what, self._holder_text(conn, key))
            finally:
                with contextlib.suppress(Error):
                    conn.execute("SET lock_timeout = 0")

    # -- migratierunner -------------------------------------------------------------------
    def initialize(self, *, pre_update_set: Path | None = None,
                   encoder_migrations: Path | None = None) -> None:
        """PG-migraties uit :data:`PG_MIGRATIONS_DIR` toepassen, alle openstaande in één
        transactie onder het schrijfslot (DDL is transactioneel). Eén runner tegelijk via een
        sessie-advisory-lock. De dump vóór de migraties maakt de bewaker (S7b,
        ``preupdate.dump_voor_migraties``); de encoder migreert zelf (S4)."""
        del pre_update_set, encoder_migrations
        if os.environ.get(schema.AIO_RECOVERY_ENV):
            self.check_schema()
            return
        folder = self.path.parent
        folder.mkdir(parents=True, exist_ok=True)
        session = self._connect()
        try:
            self._advisory_session_lock(session, LOCK_KEY_CORE_MIGRATION, True,
                                        time.monotonic() + MIGRATION_LOCK_WAIT_S, "migratieslot")
            self._migrate(folder)
        except schema.SchemaTooNew:
            self.read_only = True
        finally:
            with contextlib.suppress(Exception):
                session.raw.close()

    def _migrate(self, folder: Path) -> None:
        with self._write_transaction() as conn:
            if conn.execute(f"SELECT to_regnamespace('{schema.PG_SCHEMA}')").fetchone()[0] is None:
                conn.execute(f"CREATE SCHEMA {schema.PG_SCHEMA}")
            applied = schema.pg_applied_versions(conn)  # het basisschema (S2b) maakt de tabel zelf
        # Onder het migratieslot: markeringen van gestopte processen weg, zoals bij SQLite.
        for old in stale_migrations(folder):
            with contextlib.suppress(OSError):
                Path(old["marker"]).unlink()
        with contextlib.suppress(OSError):  # na een herstart kan het pid gelijk zijn
            migration_marker(folder).unlink()
        pending = [f for f in sorted(PG_MIGRATIONS_DIR.glob("*.sql")) if f.stem not in applied]
        if not pending:
            with contextlib.suppress(OSError):
                (folder / MIGRATION_FAILED_FILE).unlink()
            return
        marker = migration_marker(folder)
        info = {"pid": os.getpid(), "since": utcnow(), "role": os.environ.get("MG_ROLE", ""),
                "from": max(applied) if applied else None, "to": pending[-1].stem,
                "pending": len(pending)}
        with contextlib.suppress(OSError):
            marker.write_text(json.dumps(info), encoding="utf-8")
        try:
            # Alle openstaande migraties in één transactie (S7b): één mislukte → rollback van
            # allemaal; de database blijft op het oude schema (de vorige versie start erop).
            with self._write_transaction() as conn:
                done = schema.pg_applied_versions(conn)
                for file in pending:
                    info["to"] = file.stem
                    if file.stem in done:
                        continue
                    if file.stem == "200_basis":  # cursor_key 'core/outbox.key', als SQLite 156
                        event_keys.ensure_key(event_keys.key_path(folder), _owner_of(folder))
                    conn.execute_script(file.read_text(encoding="utf-8"))
                    conn.execute(f"CREATE TABLE IF NOT EXISTS {schema.PG_SCHEMA}.schema_migrations("
                                 "version text PRIMARY KEY, applied_at text NOT NULL)")
                    conn.execute("INSERT INTO schema_migrations(version, applied_at) "
                                 "VALUES (?, ?)", (file.stem, utcnow()))
        except schema.SchemaTooNew:
            raise
        except BaseException as exc:
            with contextlib.suppress(OSError):
                (folder / MIGRATION_FAILED_FILE).write_text(json.dumps({
                    **info, "at": utcnow(),
                    "error": f"{type(exc).__name__}: {exc}"[:300]}), encoding="utf-8")
            raise
        else:
            with contextlib.suppress(OSError):
                (folder / MIGRATION_FAILED_FILE).unlink()
        finally:
            with contextlib.suppress(OSError):
                marker.unlink()

    # -- onderhoud --------------------------------------------------------------------------
    def maintenance(self, *, vacuum: bool = False) -> None:
        """Autovacuum doet het gewone werk; dit ververst de statistieken (en op verzoek
        VACUUM). Beide nemen geen slot dat lezers of het advisory-schrijfslot raakt."""
        self._outside_transaction("VACUUM (ANALYZE)" if vacuum else "ANALYZE")

    def free_ratio(self) -> float:
        # shortcut: geen pgstattuple in het image; autovacuum houdt de ruimte bij. S7a/S9 kan
        # dit vervangen door een meting als de onderhoudspagina het nodig heeft.
        return 0.0

    def backup_to(self, target: Path) -> None:
        raise NotImplementedError("back-up van PostgreSQL via pg_dump volgt in S7a")

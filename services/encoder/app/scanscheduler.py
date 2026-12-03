"""Persistente scanschema's zonder root-cron of overlappende bibliotheekscans."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.db import Database, FolderLockTimeout, folder_busy
from app.scanner import ScanBusy, ScanError, ScanInterrupted, ScanSummary, scan_library

LOGGER = logging.getLogger(__name__)
ScanFunction = Callable[[Database, int], ScanSummary]
SCAN_BUSY_RETRY = timedelta(minutes=5)


def _timezone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError as exc:
        raise ScanError(f"Onbekende scantijdzone: {name}") from exc


def next_scan_at(
    now: datetime,
    interval: int,
    scan_time: str,
    timezone_name: str,
) -> datetime | None:
    """Geef uitsluitend een toekomstig moment; gemiste scans worden niet ingehaald."""

    if interval <= 0:
        return None
    zone = _timezone(timezone_name)
    local_now = now.astimezone(zone)
    hour, minute = (int(part) for part in scan_time.split(":"))
    target_time = time(hour=hour, minute=minute)
    if interval == 86400:
        candidate = datetime.combine(local_now.date(), target_time, zone)
        if candidate <= local_now:
            candidate += timedelta(days=1)
    elif interval == 604800:
        days_until_sunday = (6 - local_now.weekday()) % 7
        candidate = datetime.combine(
            local_now.date() + timedelta(days=days_until_sunday), target_time, zone
        )
        if candidate <= local_now:
            candidate += timedelta(days=7)
    else:
        candidate = local_now + timedelta(seconds=interval)
    return candidate.astimezone(UTC)


def record_scan_failure(database: Database, library_id: int, message: str) -> None:
    now = datetime.now(UTC).isoformat()
    with database.connection() as conn, conn:
        changed = conn.execute(
            "UPDATE scan_run SET status='mislukt',fout=?,klaar_op=? "
            "WHERE library_id=? AND status='bezig'", (message, now, library_id),
        ).rowcount
        if not changed:
            conn.execute(
                "INSERT INTO scan_run(library_id,status,fout,gestart_op,klaar_op) "
                "VALUES (?,'mislukt',?,?,?)", (library_id, message, now, now),
            )
        conn.execute(
            "UPDATE library SET laatste_scan_status='mislukt',laatste_scan_fout=?,scan_cursor=NULL "
            "WHERE id=?", (message, library_id),
        )


@contextmanager
def _registreer_scanfout(database: Database, library_id: int, *, dry_run: bool = False,
                         gestart: Callable[[], None] | None = None) -> Iterator[None]:
    if gestart:
        gestart()  # scan_library heeft de voor deze scan vereiste sloten verkregen.
    try:
        yield
    except (ScanBusy, ScanInterrupted):
        raise
    except Exception as exc:
        message = (str(exc) if isinstance(exc, (ScanError, OSError, ValueError))
                   else f"onverwachte scanfout: {type(exc).__name__}")
        if not dry_run:
            record_scan_failure(database, library_id, message)
        raise


def scan_als_dienst(
    database: Database, library_id: int, *, dry_run: bool = False,
    scan_function: ScanFunction = scan_library,
    gestart: Callable[[], None] | None = None,
) -> ScanSummary:
    fouten = _registreer_scanfout(database, library_id, dry_run=dry_run, gestart=gestart)
    if dry_run or scan_function is scan_library:
        return scan_library(database, library_id, dry_run=dry_run, foutafhandeling=fouten)
    with fouten:
        return scan_function(database, library_id)


class LibraryScanScheduler:
    """Plan actieve libraries sequentieel op hun volgende lokale scanmoment."""

    def __init__(self, database: Database, scan_function: ScanFunction | None = None) -> None:
        self.database = database
        self.scan_function = scan_function or scan_library
        self.stopping = False
        self._lock = asyncio.Lock()
        self.current_library_id: int | None = None

    def _timezone_name(self) -> str:
        row = self.database.fetch_one("SELECT tijdzone FROM instelling WHERE id=1")
        return str(row["tijdzone"] if row is not None else "Europe/Amsterdam")

    def initialize_schedule(
        self, now: datetime | None = None, *, keep_existing: bool = True
    ) -> None:
        """Vul ontbrekende scanmomenten aan.

        Bij een herstart blijft een bestaand moment staan: anders schoof iedere
        herstart (bijv. een nachtelijke update vlak voor de scantijd) de scan
        steeds een dag op en kwam hij nooit. Een moment dat tijdens de stilstand
        verstreek, wordt één keer ingehaald. Een tijdzonewijziging herberekent
        alles (``keep_existing=False``).
        """

        current = now or datetime.now(UTC)
        timezone_name = self._timezone_name()
        for row in self.database.fetch_all(
            "SELECT id,scan_interval,scan_tijd,volgende_scan FROM library "
            "WHERE actief=1 ORDER BY id"
        ):
            if keep_existing and row["volgende_scan"] and int(row["scan_interval"] or 0) > 0:
                continue
            next_run = next_scan_at(
                current,
                int(row["scan_interval"] or 0),
                str(row["scan_tijd"] or "03:00"),
                timezone_name,
            )
            self.database.execute(
                "UPDATE library SET volgende_scan=? WHERE id=?",
                (next_run.isoformat() if next_run is not None else None, int(row["id"])),
            )

    def schedule_library(self, library_id: int, now: datetime | None = None) -> None:
        row = self.database.fetch_one(
            "SELECT actief,scan_interval,scan_tijd FROM library WHERE id=?", (library_id,)
        )
        if row is None:
            return
        next_run = (
            next_scan_at(
                now or datetime.now(UTC),
                int(row["scan_interval"] or 0),
                str(row["scan_tijd"] or "03:00"),
                self._timezone_name(),
            )
            if bool(row["actief"])
            else None
        )
        self.database.execute(
            "UPDATE library SET volgende_scan=? WHERE id=?",
            (next_run.isoformat() if next_run is not None else None, library_id),
        )

    async def tick(self, now: datetime | None = None) -> list[int]:
        if self._lock.locked():
            return []
        async with self._lock:
            return await self._tick(now)

    async def _tick(self, now: datetime | None = None) -> list[int]:
        current = now or datetime.now(UTC)
        due = self.database.fetch_all(
            """
            SELECT id FROM library
            WHERE actief=1 AND scan_interval>0 AND volgende_scan IS NOT NULL
              AND volgende_scan<=?
            ORDER BY volgende_scan,id
            """,
            (current.isoformat(),),
        )
        completed: list[int] = []
        for row in due:
            library_id = int(row["id"])
            self.current_library_id = library_id
            retry_later = False
            try:
                try:
                    await asyncio.to_thread(scan_als_dienst, self.database, library_id,
                                            scan_function=self.scan_function)
                except ScanInterrupted:
                    # Servicestop: scan_run en cursor blijven staan; volgende_scan
                    # blijft in het verleden zodat hij na de herstart hervat.
                    retry_later = True
                except ScanBusy:
                    # Een handmatige scan loopt nog: geen mislukking, kort daarna opnieuw.
                    retry_at = datetime.now(UTC) + SCAN_BUSY_RETRY
                    self.database.execute(
                        "UPDATE library SET volgende_scan=? WHERE id=?",
                        (retry_at.isoformat(), library_id),
                    )
                    LOGGER.info(
                        "Scan van library %s wacht op een andere scan; opnieuw om %s",
                        library_id,
                        retry_at.isoformat(),
                    )
                    retry_later = True
                except (ScanError, OSError, ValueError) as exc:
                    LOGGER.error(
                        "Automatische scan van library %s mislukt: %s", library_id, exc
                    )
                except Exception:
                    LOGGER.exception(
                        "Automatische scan van library %s stopte onverwacht", library_id
                    )
                else:
                    completed.append(library_id)
            finally:
                try:
                    if not retry_later:
                        self.schedule_library(library_id)
                finally:
                    self.current_library_id = None
        return completed

    async def run_forever(self, interval: float = 30.0) -> None:
        while not self.stopping:
            try:
                if not folder_busy(self.database, "Scanscheduler"):
                    await self.tick()
            except FolderLockTimeout as exc:
                LOGGER.warning("Scanscheduler uitgesteld: %s", exc)
            except Exception:
                # Ook fouten rond de scanclaim of het opnieuw plannen mogen de
                # dagelijkse scheduler niet permanent uitzetten.
                LOGGER.exception("Scanscheduler-tick stopte onverwacht; schema blijft actief")
            with suppress(TimeoutError):
                await asyncio.wait_for(self._wait_for_stop(), timeout=interval)

    async def _wait_for_stop(self) -> None:
        while not self.stopping:
            await asyncio.sleep(0.25)

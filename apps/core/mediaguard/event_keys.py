"""Privésleutels voor actuele leesposities en terugval naar een eerder SQLite-schema."""

from __future__ import annotations

import fcntl
import hashlib
import os
import re
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from mediaguard import nfs4_acl, schema

KEY_REF = "core/outbox.key"
LEGACY_PREFIX = "outbox-historisch-"


def key_path(core_dir: Path) -> Path:
    appdata = core_dir.parent if core_dir.name == "core" else core_dir
    return Path(os.environ.get("MG_SECRETS_DIR") or appdata / "secrets") / KEY_REF


def _permissions(fd: int, mode: int, owner: tuple[int, int], *, repair: bool) -> None:
    info = os.fstat(fd)
    found = f"{stat.S_IMODE(info.st_mode):04o} {info.st_uid}:{info.st_gid}"
    wanted = f"{mode:04o} {owner[0]}:{owner[1]}"
    if mode == 0o600 and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
        raise PermissionError("de cursorsleutel is geen zelfstandig regulier bestand")
    if info.st_uid != owner[0] and info.st_mode & 0o007:
        # Voor iedereen toegankelijk bij een andere eigenaar: mogelijk uitgelekt, nooit overnemen.
        raise PermissionError(f"de geheime opslag is onveilig ({found}, verwacht {wanted}): "
                              "voor iedereen toegankelijk bij een andere eigenaar")
    if (info.st_uid, info.st_gid) != owner:
        if not repair or os.geteuid() != 0:
            raise PermissionError(f"de eigenaar van de geheime opslag klopt niet ({found}, "
                                  f"verwacht {wanted}). Herstel: chown {owner[0]}:{owner[1]}")
        os.fchown(fd, *owner)
        info = os.fstat(fd)
    # Op een TrueNAS-dataset met NFSv4-ACL beslist de ACL, niet de modusbits.
    acl = nfs4_acl.check(fd, info, owner)
    if stat.S_IMODE(info.st_mode) != mode:
        if not repair:
            if acl:
                return
            raise PermissionError(f"de toegangsrechten van de geheime opslag kloppen niet "
                                  f"({found}, verwacht {wanted}). Herstel: chmod {mode:o}")
        try:
            os.fchmod(fd, mode)
        except OSError as exc:
            if acl:
                return  # aclmode=restricted: de afschermende ACL is al bewezen
            raise PermissionError(f"de toegangsrechten van de geheime opslag konden niet "
                                  f"worden hersteld ({found}, verwacht {wanted}): "
                                  f"{exc.strerror}. Herstel: chmod {mode:o} met eigenaar "
                                  f"{owner[0]}:{owner[1]}, of {nfs4_acl.FIX}") from exc


@contextmanager
def _directory(path: Path, owner: tuple[int, int], *, repair: bool) -> Iterator[int]:
    if repair:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if repair else fcntl.LOCK_SH)
        _permissions(fd, 0o700, owner, repair=repair)
        yield fd
    finally:
        os.close(fd)


def _read(directory: int, name: str, owner: tuple[int, int], *, repair: bool = False) -> bytes:
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    with os.fdopen(fd, "rb") as handle:
        if repair:
            info = os.fstat(fd)
            # De vorige schrijver koppelde een NamedTemporaryFile aan de eindnaam. Bij
            # uitval tussen link en unlink zijn beide namen nog in deze afgesloten map.
            if (info.st_nlink == 2 and stat.S_ISREG(info.st_mode) and info.st_size == 32
                    and stat.S_IMODE(info.st_mode) == 0o600
                    and (info.st_uid, info.st_gid) == owner):
                for entry in os.listdir(directory):
                    if re.fullmatch(r"tmp[a-z0-9_]{8}", entry) and os.path.samestat(
                        info, os.stat(entry, dir_fd=directory, follow_symlinks=False),
                    ):
                        os.unlink(entry, dir_fd=directory)
                        os.fsync(directory)
                        break
        _permissions(fd, 0o600, owner, repair=repair)
        value = handle.read(33)
        if len(value) != 32:
            raise ValueError("de cursorsleutel heeft een ongeldige lengte")
        return value


def _store(path: Path, owner: tuple[int, int], value: bytes | None = None,
           *, create: bool = True) -> bytes:
    with _directory(path.parent, owner, repair=True) as directory:
        try:
            os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            if not create:
                raise PermissionError("de eerder uitgegeven cursorsleutel ontbreekt") from None
            # Het exclusieve mapslot omvat de controle en de publicatie. De eindnaam
            # verwijst daardoor na iedere onderbreking naar hoogstens één volledig bestand.
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as part:
                temporary = Path(part.name)
                try:
                    if os.geteuid() == 0:
                        os.fchown(part.fileno(), *owner)
                    # Een geërfde ACL (ZFS aclinherit=passthrough, TrueNAS-preset Apps)
                    # negeert de aanmaakmodus; zet de rechten daarom altijd expliciet. Bij
                    # aclmode=restricted weigert ZFS dat; dan beslist de ACL. Toets vóór het
                    # schrijven: een geweigerde sleutel komt zo nooit op schijf.
                    with suppress(PermissionError):
                        os.fchmod(part.fileno(), 0o600)
                    _permissions(part.fileno(), 0o600, owner, repair=False)
                    part.write(value if value is not None else os.urandom(32))
                    part.flush()
                    os.fsync(part.fileno())
                    os.replace(temporary.name, path.name,
                               src_dir_fd=directory, dst_dir_fd=directory)
                    os.fsync(directory)
                finally:
                    temporary.unlink(missing_ok=True)
            stored = _read(directory, path.name, owner)
        else:
            stored = _read(directory, path.name, owner, repair=True)
        if value is not None and stored != value:
            raise ValueError("de bewaarde historische cursorsleutel komt niet overeen")
        return stored


def ensure_key(path: Path, owner: tuple[int, int] | None = None) -> bytes:
    return _store(path, owner or (os.geteuid(), os.getegid()))


def read_existing_key(path: Path) -> bytes:
    """Lees een installatiesleutel zonder bij herstel de map of het bestand te wijzigen."""
    owner = (os.geteuid(), os.getegid())
    with _directory(path.parent, owner, repair=False) as directory:
        return _read(directory, path.name, owner)


def prepare_for_start(core_db: Path, path: Path, owner: tuple[int, int] | None = None) -> None:
    create = False
    if not path.exists():
        from mediaguard.maintenance.sqlite_recovery import checked_database, database_files

        versions = set()
        if core_db.exists():
            with checked_database(core_db.parent, database_files(core_db)) as (conn, _):
                versions = schema.versions_in(conn, "schema_migrations", "version")
        create = "156_outbox_cursor_history" not in versions
    _store(path, owner or (os.geteuid(), os.getegid()), create=create)


def read_key(core_dir: Path, reference: object) -> bytes | None:
    if reference != KEY_REF:
        return None
    try:
        return read_existing_key(key_path(core_dir))
    except (OSError, ValueError):
        return None


def store_legacy(core_dir: Path, value: bytes) -> str:
    if len(value) != 32:
        raise ValueError("de historische cursorsleutel heeft een ongeldige lengte")
    name = LEGACY_PREFIX + hashlib.sha256(value).hexdigest()
    _store(key_path(core_dir).with_name(name), (os.geteuid(), os.getegid()), value)
    return name


def load_legacy(core_dir: Path, name: str) -> bytes:
    if not isinstance(name, str):
        raise ValueError("ongeldige verwijzing naar een historische cursorsleutel")
    digest = name.removeprefix(LEGACY_PREFIX)
    if name == digest or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise ValueError("ongeldige verwijzing naar een historische cursorsleutel")
    owner = (os.geteuid(), os.getegid())
    with _directory(key_path(core_dir).parent, owner, repair=False) as directory:
        value = _read(directory, name, owner)
    if hashlib.sha256(value).hexdigest() != digest:
        raise ValueError("de historische cursorsleutel komt niet overeen met de herstelset")
    return value

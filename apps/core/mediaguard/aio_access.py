"""Start een nevendienst met dezelfde media-ACL's en zonder toegang tot de kernsleutels.

Landlock beperkt het kind en zijn nakomelingen, ook wanneer de hele container al als
de appgebruiker draait. Een ontbrekende kernelvoorziening mag het programma niet starten.
Dit bestand wordt als afzonderlijk proces uitgevoerd, vóór de dienstcode wordt geladen.
"""

from __future__ import annotations

import ctypes
import os
import platform
import stat
import sys
from pathlib import Path

# Linux UAPI (linux/landlock.h) op amd64 en arm64.
CREATE_RULESET, ADD_RULE, RESTRICT_SELF = 444, 445, 446
PATH_BENEATH = 1
NO_NEW_PRIVS = 38
READ_WRITE_FILE = (1 << 1) | (1 << 2) | (1 << 14)  # write_file, read_file, truncate
MAKE_ENTRIES = 0x7F << 6  # De zeven opeenvolgende rechten MAKE_CHAR t/m MAKE_SYM.
DIRECTORY_ACCESS = READ_WRITE_FILE | MAKE_ENTRIES | (1 << 4) | (1 << 5) | (1 << 13)


class PathRule(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


def _checked(result: int) -> int:
    if result < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    return result


def config_access(config: Path, service: str) -> list[Path]:
    """Appdatamappen met lees- en schrijfrecht per dienst. Onbekende dienst: niets, zodat een
    fork nooit bij secrets.key, app.db, de interne token of een andere fork kan."""
    # In de functie: aio start dit bestand als los script, dus pas hier is mediaguard nodig.
    # Een ImportError stopt de start met de nette melding onderaan (fail closed).
    from mediaguard.aio import FORKS

    if service in {instance for instance, _kind, _port in FORKS}:
        own = (service,)
    elif service == "encode":
        own = ("encode", "logs")
    else:
        own = ()
    return [config / name for name in own]


def restrict(config: Path, work: Path, data: Path, service: str = "") -> None:
    if platform.machine() not in {"x86_64", "aarch64"}:
        raise OSError("onbekende architectuur voor de procesafscherming")
    libc = ctypes.CDLL(None, use_errno=True)
    # ABI 3 dekt ook truncate. Oudere kernels krijgen geen onbeperkte terugval.
    if _checked(libc.syscall(CREATE_RULESET, None, 0, 1)) < 3:
        raise OSError("Landlock ABI 3 is vereist voor de procesafscherming")
    rights = ctypes.c_uint64(DIRECTORY_ACCESS)
    rules = _checked(libc.syscall(CREATE_RULESET, ctypes.byref(rights), ctypes.sizeof(rights), 0))
    try:
        config = config.resolve()
        core = config / "core"
        private = (core.resolve(), (config / "secrets" / "core").resolve())
        # Andere top-level koppelingen blijven bruikbaar voor de media- en GPU-diensten.
        # Geef nooit een voorouder van de privémap vrij. Binnen appdata alleen de eigen
        # dienstmappen. Forksleutels staan al in hun env.
        paths = [work, data, Path(sys.prefix), Path.cwd(), *config_access(config, service)]
        for root in Path("/").iterdir():
            if root.name == "run" and service != "web":
                # Een Landlock-regel op /run zou ook voor de webmanifesten gelden.
                # Geef de overige runtime-mappen elk hun eigen regel.
                private += ((root / "mediaguard-web").resolve(),)
                paths.extend(root.iterdir())
            else:
                paths.append(root)
        if service == "postgres":
            # PostgreSQL heeft niets te zoeken in media of werkmap (ontwerp MG-140 §2.2).
            shut = {work.resolve(), data.resolve()}
            paths = [p for p in paths if p.resolve() not in shut]
        readable = []
        if service in {"encode", "hookguard"}:
            # Alleen de actieve SQLite-bestanden voor de schemavoorcontrole. De bewaker
            # houdt deze inodes open tot na de stop. Een nieuw terugzetbestand erft niets.
            readable = [core / ("mediaguard.db" + tail) for tail in ("", "-wal", "-shm")]
        if service == "hookguard":
            readable.append(core / "hookguard")
        if service in {"encode", "hookguard"}:
            # Alleen het eigen PostgreSQL-wachtwoord (passfile), alleen lezend (§2.4).
            readable.append(config / "secrets" / service)
        if service == "encode":
            # Alleen de encoder gebruikt de interne token (MG_INTERNAL_TOKEN_FILE), alleen lezend.
            # Regel op de map: een vervangen token (nieuwe inode) blijft leesbaar.
            readable.append(config / "secrets" / "internal")
        for path in paths:
            try:
                if path.is_symlink():
                    continue
                resolved = path.resolve()
                if any(resolved.is_relative_to(p) or p.is_relative_to(resolved) for p in private):
                    continue
                fd = os.open(resolved, os.O_PATH | os.O_NOFOLLOW)
            except (FileNotFoundError, PermissionError):
                continue
            try:
                mode = os.fstat(fd).st_mode
                if stat.S_ISLNK(mode):
                    continue
                access = DIRECTORY_ACCESS if stat.S_ISDIR(mode) else READ_WRITE_FILE
                rule = PathRule(access, fd)
                _checked(libc.syscall(ADD_RULE, rules, PATH_BENEATH, ctypes.byref(rule), 0))
            finally:
                os.close(fd)
        for path in readable:
            if path.resolve() != path:
                raise OSError("ongeldig pad voor de alleen-lezen kerncontrole")
            try:
                fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
            except FileNotFoundError:
                continue
            try:
                mode = os.fstat(fd).st_mode
                expected = (stat.S_ISDIR if path.name in {"hookguard", "internal", "encode"}
                            else stat.S_ISREG)
                if not expected(mode):
                    raise OSError("ongeldig bestand voor de alleen-lezen kerncontrole")
                rule = PathRule(1 << 2, fd)  # LANDLOCK_ACCESS_FS_READ_FILE
                _checked(libc.syscall(ADD_RULE, rules, PATH_BENEATH, ctypes.byref(rule), 0))
            finally:
                os.close(fd)
        if service == "postgres":
            # Uitzondering op de privémap, alleen voor deze dienst: de eigen datamap.
            own = core / "postgres"
            if own.resolve() != own:
                raise OSError("ongeldig pad voor de PostgreSQL-datamap")
            fd = os.open(own, os.O_PATH | os.O_NOFOLLOW | os.O_DIRECTORY)
            try:
                rule = PathRule(DIRECTORY_ACCESS, fd)
                _checked(libc.syscall(ADD_RULE, rules, PATH_BENEATH, ctypes.byref(rule), 0))
            finally:
                os.close(fd)
        _checked(libc.prctl(NO_NEW_PRIVS, 1, 0, 0, 0))
        _checked(libc.syscall(RESTRICT_SELF, rules, 0))
    finally:
        os.close(rules)


if __name__ == "__main__":
    try:
        service = sys.argv[4] if len(sys.argv) > 4 else ""
        restrict(*(Path(p) for p in sys.argv[1:4]), service=service)
        if len(sys.argv) > 5:
            os.execvpe(sys.argv[5], sys.argv[5:], os.environ)
    except (OSError, ImportError) as exc:
        sys.exit(f"De dienst kon niet afgeschermd starten: {exc}")

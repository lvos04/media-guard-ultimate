"""Proefherstel op lege appdata. Alleen de teruggezette inhoud kan bewijs opleveren."""

from __future__ import annotations

import errno
import os
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import threading
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager, suppress
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from mediaguard import event_keys, nfs4_acl, schema
from mediaguard.db import check_schema_versions

# Eén uitpak- en SQLite-proef tegelijk per proces, ook bij gelijktijdige HTTP-verzoeken.
_slot = threading.Lock()


def require_space(folder: Path, size: int) -> None:
    from mediaguard.maintenance.preupdate import SetError

    if shutil.disk_usage(folder).free < size * 1.1 + 256 * 1024**2:
        raise SetError(f"niet genoeg vrije ruimte voor herstel (nodig ±{size // 1024**2} MB)",
                       disk=True)


def copy_cursor_key(core: Path, target: Path) -> None:
    """Een databaseset gebruikt de bestaande geheimenmap van de installatie."""
    source = event_keys.key_path(core)
    if source.is_symlink() or source.parent.is_symlink():
        raise ValueError("de cursorsleutel heeft een ongeldig pad")
    try:
        fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("de cursorsleutel is geen zelfstandig regulier bestand")
            data = handle.read(33)
    except FileNotFoundError:
        return  # De echte startcontrole beslist of deze schemaversie een sleutel mag maken.
    if len(data) != 32:
        raise ValueError("de cursorsleutel heeft een ongeldige lengte")
    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    target.write_bytes(data)
    try:
        target.chmod(0o600)
    except PermissionError as exc:
        # aclmode=restricted: alleen een afschermende NFSv4-ACL maakt de kopie aanvaardbaar.
        if not nfs4_acl.check(target, target.lstat(), (os.geteuid(), os.getegid())):
            raise nfs4_acl.refusal(target, target.lstat(), f"chmod 0600 mislukte "
                                   f"({exc.strerror})", exc.errno or errno.EPERM) from exc


@contextmanager
def core_source(path: Path, *, immutable: bool = False) -> Iterator[sqlite3.Connection]:
    """Houd dezelfde SQLite-leestransactie vast van de schematoets tot het herstel."""
    uri = path.resolve().as_uri() + ("?immutable=1" if immutable else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True)) as reader:
        reader.execute("BEGIN")
        check_schema_versions(path, connection=reader)
        yield reader


def proefherstel(
    restore: Callable[[Path], object], *, primary: str | None, migrations: Path,
    size: int, bundle: bool = False, source_set: Path | None = None,
) -> dict[str, list[str]]:
    """Voer de herstelbewerking uit en start de leescontroles uitsluitend op het resultaat."""
    from mediaguard.maintenance import preupdate

    try:
        with _slot, tempfile.TemporaryDirectory(prefix="mg-proefherstel-") as tmp:
            root = Path(tmp)
            require_space(root, size)
            manifest = preupdate._single_manifest(source_set) if source_set is not None else None
            restore(root)
            core = root / "core/mediaguard.db"
            if not core.is_file():
                raise preupdate.SetError("de herstelde kern ontbreekt")
            event_keys.prepare_for_start(core, root / "secrets" / event_keys.KEY_REF)
            versions = {}
            with closing(sqlite3.connect(core.as_uri() + "?immutable=1", uri=True)) as db:
                check_schema_versions(core, connection=db)
                if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise preupdate.SetError("de herstelde kern is beschadigd")
                versions["core/mediaguard.db"] = sorted(
                    schema.versions_in(db, "schema_migrations", "version"))
                if bundle:
                    key = core.with_name("secret.key")
                    cipher = Fernet(key.read_bytes().strip()) if key.is_file() else None
                    for (token,) in db.execute("SELECT ciphertext FROM secrets"):
                        if cipher is None:
                            raise preupdate.SetError("de bundel mist de sleutel van de koppelingen")
                        cipher.decrypt(token).decode("utf-8")
            for path in sorted((root / "encode").glob("*.db")):
                rel = path.relative_to(root).as_posix()
                with closing(sqlite3.connect(path.as_uri() + "?immutable=1", uri=True)) as db:
                    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                        raise preupdate.SetError("de herstelde AV1-database is beschadigd")
                    have = preupdate.encoder_copy_versions(db, migrations, primary=rel == primary)
                    versions[rel] = [str(v) for v in sorted(have)]
                    if rel == primary:
                        # Ook een lege wachtrij moet de versiegebonden kolommen kunnen lezen.
                        query = migrations / "leesopdrachten/wachtrij.sql"
                        if not query.is_file():
                            query = preupdate.encoder_migrations({}) / query.relative_to(migrations)
                        try:
                            for _row in db.execute(query.read_text(encoding="utf-8")):
                                pass
                        except sqlite3.Error as exc:
                            raise preupdate.SetError(
                                "De taakvoortgang in de primaire AV1-back-up is onleesbaar"
                            ) from exc
            if (primary is not None or bundle) and primary not in versions:
                raise preupdate.SetError("De ingestelde primaire AV1-database ontbreekt")
            if source_set is not None and preupdate._single_manifest(source_set) != manifest:
                raise preupdate.SetError("het bronmanifest is tijdens het proefherstel gewijzigd")
            return versions
    except (OSError, ValueError, TypeError, InvalidToken, sqlite3.Error) as exc:
        disk = isinstance(exc, OSError) and exc.errno == errno.ENOSPC
        raise preupdate.SetError("de herstelde gegevens of startsleutel zijn onleesbaar",
                                 disk=disk) from exc


# -- PostgreSQL (MG-140 S7a, ontwerp §5.1-§5.2) ---------------------------------------------------
# Het proefherstel hierboven blijft voor de SQLite-sets van vóór een update (preupdate, S7b).
# Op PostgreSQL vervangen maak_dump en hersteltest het: een dump uit één momentopname en een
# hersteltest in een wegwerpcluster op /work. Geen van beide schrijft in het live cluster; de
# hersteltest kent de live DSN niet eens.
DUMP_FORMAAT = "pg_dump"
TEST_MAP = "mediaguard-hersteltest"
TEST_PREFIX = "test-"
SOCKET_PREFIX = "mght-"
TEST_ROL = "mg_hersteltest"
DUMP_MARGE = 512 * 1024 * 1024  # bovenop de databasegrootte
PROEF_RIJEN = 100
MB = 1024**2
# Zelfde tekstvorm van elke rij bij het maken en bij de hersteltest (afdruk per tabel).
SESSIE = {"TimeZone": "UTC", "DateStyle": "ISO, YMD", "IntervalStyle": "postgres",
          "extra_float_digits": "1", "bytea_output": "hex"}
STAP_TIMEOUT_S = 6 * 3600


class PgFout(RuntimeError):
    """Dump of hersteltest mislukt; de melding bevat geen geheimen."""


def na_stap(stap: str) -> None:
    """Testhaak (gestart, hersteld)."""


def pg_bin() -> Path:
    from mediaguard.pg import cluster as pgc

    return Path(os.environ.get("MG_PG_BIN") or pgc.PG_BIN)


def werkmap(quarantine_dir: Path) -> Path:
    """``/work/mediaguard-hersteltest`` naast de quarantaine (/work/quarantine)."""
    return Path(quarantine_dir).parent / TEST_MAP


def beheer_dsn(dsn: str) -> str:
    """Dump en tellingen als mg_admin (ontwerp §2.4): de kern-DSN met de beheer-passfile."""
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    from mediaguard.pg import cluster as pgc

    delen = conninfo_to_dict(dsn)
    if delen.get("user") == "mg_core" and delen.get("passfile"):
        sub, naam = pgc.ROLLEN[pgc.ADMIN]
        delen.update(user=pgc.ADMIN,
                     passfile=str(Path(str(delen["passfile"])).parents[1] / sub / naam))
    return make_conninfo("", **delen)


def _laag(argv: list[str]) -> list[str]:
    """Laagste CPU- en I/O-voorrang (nice 19, ionice idle)."""
    pre = ["nice", "-n", "19"] if shutil.which("nice") else []
    return pre + (["ionice", "-c3"] if shutil.which("ionice") else []) + argv


def _draai(argv: list[str], what: str) -> None:
    try:
        res = subprocess.run(argv, capture_output=True, text=True,  # noqa: S603
                             timeout=STAP_TIMEOUT_S, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PgFout(f"{what} mislukt: {type(exc).__name__}") from exc
    if res.returncode:
        raise PgFout(f"{what} mislukt (code {res.returncode}): {res.stderr.strip()[-300:]}")


def _sessie(conn) -> None:  # type: ignore[no-untyped-def]
    for key, value in SESSIE.items():
        conn.execute("SELECT set_config(%s, %s, false)", (key, value))


def _tabellen(conn) -> list[str]:  # type: ignore[no-untyped-def]
    """De tabellen van core en encode, al gequote door format(%I)."""
    return [r[0] for r in conn.execute(
        "SELECT format('%I.%I', n.nspname, c.relname) FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE c.relkind = 'r' AND n.nspname IN ('core', 'encode') ORDER BY 1")]


def _afdruk(conn) -> dict[str, dict[str, object]]:  # type: ignore[no-untyped-def]
    """Per tabel van core en encode: rijen en een proefhash over de eerste rijen (tekstvorm,
    sortering "C"). Binnen de transactie van de aanroeper (dezelfde momentopname)."""
    uit: dict[str, dict[str, object]] = {}
    for tabel in _tabellen(conn):  # namen uit pg_class, al gequote door format(%I)
        rijen = conn.execute(f"SELECT count(*) FROM {tabel}").fetchone()[0]  # noqa: S608
        proef = conn.execute(
            "SELECT md5(coalesce(string_agg(r, E'\\n' ORDER BY r COLLATE \"C\"), '')) FROM "
            f"(SELECT t::text AS r FROM {tabel} t ORDER BY t::text COLLATE \"C\" "  # noqa: S608
            f"LIMIT {PROEF_RIJEN}) s").fetchone()[0]
        uit[tabel] = {"rijen": int(rijen), "proef": proef}
    return uit


def _versies(conn) -> tuple[list[str], list[str]]:  # type: ignore[no-untyped-def]
    uit: list[list[str]] = []
    for tabel, kolom in (("core.schema_migrations", "version"), ("encode.schema_versie", "versie")):
        if conn.execute("SELECT to_regclass(%s)", (tabel,)).fetchone()[0] is None:
            uit.append([])
            continue
        uit.append(sorted(str(r[0]) for r in conn.execute(
            f"SELECT {kolom} FROM {tabel}")))  # noqa: S608 - vaste namen
    return uit[0], uit[1]


def _waarde(conn, sql: str):  # type: ignore[no-untyped-def]
    return conn.execute(sql).fetchone()[0]


def maak_dump(dsn: str, doel: Path) -> dict[str, object]:
    """``pg_dump -Fc`` op een geëxporteerde momentopname; tellingen, proefhashes,
    schemaversies en ``database_size`` uit diezelfde momentopname (§5.1). Alleen lezend."""
    import psycopg

    beheer = beheer_dsn(dsn)
    try:
        with psycopg.connect(beheer, autocommit=True, connect_timeout=10) as conn:
            conn.execute("SET idle_in_transaction_session_timeout = 0")
            _sessie(conn)
            conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
            snapshot = _waarde(conn, "SELECT pg_export_snapshot()")
            tellingen = _afdruk(conn)
            core, encode = _versies(conn)
            grootte = _waarde(conn, "SELECT pg_database_size(current_database())")
            versie = _waarde(conn, "SHOW server_version")
            # de map deelt vaak de dataset met het live cluster: nooit ENOSPC door een dump
            nodig, vrij = int(grootte) + DUMP_MARGE, shutil.disk_usage(doel.parent).free
            if vrij < nodig:
                raise PgFout(f"dump niet gemaakt: te weinig vrije ruimte (nodig ±{nodig // MB} "
                             f"MB, vrij {vrij // MB} MB)")
            _draai(_laag([str(pg_bin() / "pg_dump"), "-Fc", f"--snapshot={snapshot}",
                          "-f", str(doel), "--dbname", beheer]), "pg_dump")
            conn.execute("COMMIT")
    except psycopg.Error as exc:
        raise PgFout(f"dump mislukt: {type(exc).__name__}: {str(exc)[:300]}") from exc
    _draai([str(pg_bin() / "pg_restore"), "--list", "-f", os.devnull, str(doel)],
           "pg_restore --list")
    return {"formaat": DUMP_FORMAAT, "schema_versions": core, "encode_schema_versions": encode,
            "tellingen": tellingen, "database_size": int(grootte), "pg_versie": versie}


def _sha256_bestand(path: Path) -> str:
    import hashlib

    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _vergelijk(meta: dict, tellingen: dict, core: list[str], encode: list[str]) -> list[str]:
    fouten = []
    if core != meta.get("schema_versions"):
        fouten.append("schemaversies van de kern wijken af")
    if encode != meta.get("encode_schema_versions"):
        fouten.append("schemaversies van de AV1-engine wijken af")
    verwacht = meta.get("tellingen")
    if not isinstance(verwacht, dict) or not verwacht:
        return [*fouten, "de metadata heeft geen tellingen"]
    for tabel in sorted(set(verwacht) | set(tellingen)):
        if verwacht.get(tabel) != tellingen.get(tabel):
            fouten.append(f"{tabel}: verwacht {verwacht.get(tabel)}, hersteld "
                          f"{tellingen.get(tabel)}")
    return fouten


def _postmaster_van(data: Path) -> int | None:
    """Het pid uit ``postmaster.pid``, alleen als dat proces aantoonbaar dít cluster draait:
    de postmaster staat met zijn werkmap in de datamap. Een hergebruikt pid (na een harde stop
    en een nieuwe container) of een zombie telt niet."""
    try:
        pid = int((data / "postmaster.pid").read_text(errors="replace").split("\n", 1)[0])
        cwd = os.readlink(f"/proc/{pid}/cwd")
    except (OSError, ValueError):
        return None
    return pid if pid > 0 and os.path.realpath(cwd) == os.path.realpath(data) else None


def _stop(data: Path) -> None:
    """Stop de postmaster van dit testcluster (SIGQUIT = immediate). Geen pg_ctl: dat
    signaleert elk pid uit het pidbestand, ook een vreemd proces."""
    import signal
    import time

    pid = _postmaster_van(data)
    if pid is None:
        return
    with suppress(ProcessLookupError):
        os.kill(pid, signal.SIGQUIT)
    eind = time.monotonic() + 60
    while _postmaster_van(data) == pid and time.monotonic() < eind:
        time.sleep(0.1)


def _socket_van(pidfile: Path) -> Path | None:
    """Regel 5 van postmaster.pid: de socketmap, alleen als het onze tijdelijke map is."""
    try:
        regels = pidfile.read_text(errors="replace").split("\n")
    except OSError:
        return None
    pad = Path(regels[4].strip()) if len(regels) > 4 and regels[4].strip() else None
    if pad is not None and pad.parent == Path(tempfile.gettempdir()) \
            and pad.name.startswith(SOCKET_PREFIX):
        return pad
    return None


def ruim_wezen_op(root: Path) -> list[str]:
    """Achtergebleven testclusters (harde stop): een wees-postmaster van dát testcluster
    (werkmap = datamap, :func:`_postmaster_van`) wordt gestopt; een ander proces met het pid uit
    het pidbestand blijft ongemoeid. Daarna gaat de map weg. Alleen onder het slot aanroepen."""
    weg = []
    for map_ in sorted(root.glob(TEST_PREFIX + "*")):
        if not map_.is_dir() or map_.is_symlink():
            continue
        pidfile = map_ / "data" / "postmaster.pid"
        sock = _socket_van(pidfile)
        _stop(map_ / "data")
        shutil.rmtree(map_, ignore_errors=True)
        if sock is not None:
            shutil.rmtree(sock, ignore_errors=True)
        weg.append(map_.name)
    return weg


@contextmanager
def testslot(root: Path, *, blocking: bool = True) -> Iterator[bool]:
    """Eén hersteltest tegelijk (ook tussen processen): flock op ``<root>/slot``."""
    import fcntl

    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(root / "slot", "a+b") as slot:
        try:
            fcntl.flock(slot, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        yield True


def ruim_op_bij_start(root: Path) -> list[str]:
    """Bij de start van de jobwerker: wezen opruimen, tenzij er net een test loopt."""
    if not root.is_dir():
        return []
    with testslot(root, blocking=False) as vrij:
        return ruim_wezen_op(root) if vrij else []


def hersteltest(dump: Path, meta: dict, root: Path,
                controle: Callable[[object], None] | None = None) -> dict[str, object]:
    """Zet ``dump`` terug in een wegwerpcluster onder ``root`` en vergelijk met ``meta``.
    Geeft ``{ok, op, melding, sha256}``; een mislukte test laat live data en back-ups heel."""
    with testslot(root):
        ruim_wezen_op(root)
        return _hersteltest(dump, meta, root, controle)


def _uitkomst(ok: bool, melding: str, sha: str | None) -> dict[str, object]:
    import time

    return {"ok": ok, "op": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "melding": melding, "sha256": sha}


def _hersteltest(dump: Path, meta: dict, root: Path,
                 controle: Callable[[object], None] | None) -> dict[str, object]:
    import psycopg

    try:
        sha = _sha256_bestand(dump)
    except OSError as exc:
        return _uitkomst(False, f"dump onleesbaar: {exc.strerror}", None)
    if sha != meta.get("sha256"):
        return _uitkomst(False, "checksum klopt niet; de dump is gewijzigd of beschadigd", sha)
    nodig = int(1.3 * int(meta.get("database_size") or 0)) + 256 * MB
    vrij = shutil.disk_usage(root).free
    if vrij < nodig:
        return _uitkomst(False, f"hersteltest niet uitgevoerd: te weinig ruimte (nodig "
                         f"±{nodig // MB} MB, vrij {vrij // MB} MB)", sha)
    werk = Path(tempfile.mkdtemp(prefix=TEST_PREFIX, dir=root))
    sock = Path(tempfile.mkdtemp(prefix=SOCKET_PREFIX))  # kort pad: Unix-socket
    data = werk / "data"
    try:
        _draai([str(pg_bin() / "initdb"), "-D", str(data), "-U", TEST_ROL, "-A", "trust",
                "-E", "UTF8", "--locale-provider=builtin", "--builtin-locale=C.UTF-8",
                "--no-sync", "--no-instructions"], "initdb")
        opties = (f"-k {sock} -c listen_addresses='' -c fsync=off -c full_page_writes=off "
                  "-c synchronous_commit=off -c wal_level=minimal -c max_wal_senders=0 "
                  "-c shared_buffers=16MB -c autovacuum=off")
        _draai(_laag([str(pg_bin() / "pg_ctl"), "-D", str(data), "-w", "-t", "120",
                      "-l", str(werk / "log"), "-o", opties, "start"]), "testcluster starten")
        na_stap("gestart")
        basis = f"host={sock} user={TEST_ROL} connect_timeout=10"
        with psycopg.connect(f"{basis} dbname=postgres", autocommit=True) as conn:
            conn.execute("CREATE DATABASE mediaguard TEMPLATE template0 ENCODING 'UTF8' "
                         "LOCALE_PROVIDER builtin BUILTIN_LOCALE 'C.UTF-8'")
        _draai(_laag([str(pg_bin() / "pg_restore"), "-j", "1", "--no-owner", "--no-privileges",
                      "--exit-on-error", "-d", f"{basis} dbname=mediaguard", str(dump)]),
               "pg_restore")
        na_stap("hersteld")
        with psycopg.connect(f"{basis} dbname=mediaguard", autocommit=True) as conn:
            _sessie(conn)
            conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
            tellingen = _afdruk(conn)
            core, encode = _versies(conn)
            if controle is not None:
                controle(conn)
            conn.execute("COMMIT")
        fouten = _vergelijk(meta, tellingen, core, encode)
    except (PgFout, OSError, psycopg.Error, ValueError, InvalidToken) as exc:
        melding = str(exc) if isinstance(exc, PgFout) else f"{type(exc).__name__}: {exc}"
        return _uitkomst(False, f"hersteltest mislukt: {melding[:300]}", sha)
    finally:
        _stop(data)
        shutil.rmtree(werk, ignore_errors=True)
        shutil.rmtree(sock, ignore_errors=True)
    if fouten:
        return _uitkomst(False, "hersteltest mislukt: " + "; ".join(fouten[:5]), sha)
    return _uitkomst(True, "hersteltest gelukt", sha)

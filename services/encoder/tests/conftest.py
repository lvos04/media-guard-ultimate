from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from fnmatch import fnmatch
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import pytest

# MediaGuard-import: de backend staat in services/encoder; het fixturescript is
# ongewijzigd meegekopieerd naar tests/fixtures/. TESTDATA blijft overschrijfbaar.
ENCODER_ROOT = Path(__file__).resolve().parents[1]
TESTDATA = Path(os.environ.get("TESTDATA", str(ENCODER_ROOT / ".testdata")))
FIXTURE_SCRIPT = ENCODER_ROOT / "tests" / "fixtures" / "maak-testbestanden.sh"

# De scanner geeft pas een besluit voor bestanden die minstens zestig minuten
# stabiel zijn (scanner.FILE_STABILITY_SECONDS). De originele suite ging er
# stilzwijgend van uit dat testdata ouder dan een uur was; een vers gegenereerde
# set liet daardoor ~40 scanner-/planner-/uitvoerdertests falen. We zetten de
# mtime van de fixtures daarom expliciet twee uur terug. De productiecode en
# het stabiliteitsvenster blijven ongewijzigd.
_FIXTURE_AGE_SECONDS = 2 * 3600


# ── PostgreSQL-harnas en CI-poort (MG-140 S4, ontwerp §7) ─────────────────────────────────
# MG_ENCODE_OP_PG=1: de testbestanden uit pg_domeinen.txt draaien op PostgreSQL (elke
# ``Database(...)`` in de test wordt een PgDatabase op een eigen, verse database); de overige
# tests krijgen de marker pg_open en worden overgeslagen, met een teller in de samenvatting.
# Zonder die variabele draait alles op SQLite, zoals de encoder in productie (tot S5).
PG_DOMEINEN = Path(__file__).with_name("pg_domeinen.txt")
PG_OPEN_REDEN = "domein nog niet omgezet"
PG_MODUS = os.environ.get("MG_ENCODE_OP_PG") == "1"
_PG_BIN_KANDIDATEN = ("/usr/lib/postgresql/18/bin",)
_pg_open_teller = 0


def pg_domeinen(path: Path = PG_DOMEINEN) -> dict[str, list[str]]:
    """``domein: glob glob`` per regel; ``#`` is commentaar."""
    domeinen: dict[str, list[str]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        name, _, globs = line.partition(":")
        if not name.strip() or not globs.split():
            raise ValueError(f"ongeldige regel in {path.name}: {line!r}")
        domeinen[name.strip()] = globs.split()
    return domeinen


def _op_pg(item: pytest.Item) -> bool:
    globs = [g for patterns in pg_domeinen().values() for g in patterns]
    return any(fnmatch(item.path.name, g) for g in globs)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    global _pg_open_teller
    if not PG_MODUS:
        return
    skip = pytest.mark.skip(reason=PG_OPEN_REDEN)
    for item in items:
        if not _op_pg(item):
            item.add_marker(pytest.mark.pg_open)
            item.add_marker(skip)
            _pg_open_teller += 1


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "pg_open: domein nog niet op PostgreSQL (MG-140)")
    config.addinivalue_line("markers", "alleen_sqlite: proef van het SQLite-bestand zelf")


def pytest_terminal_summary(terminalreporter: Any) -> None:
    if PG_MODUS:
        terminalreporter.write_line(
            f"pg_open: {_pg_open_teller} tests overgeslagen: {PG_OPEN_REDEN}")


def _pg_bin() -> Path | None:
    for candidate in (os.environ.get("MG_PG_BIN"), *_PG_BIN_KANDIDATEN):
        if candidate and (Path(candidate) / "initdb").is_file():
            return Path(candidate)
    return None


def _geen_pg(reden: str) -> None:
    if os.environ.get("MG_PG_VERPLICHT") == "1":
        pytest.fail(f"PostgreSQL verplicht (MG_PG_VERPLICHT=1): {reden}")
    pytest.skip(f"geen PostgreSQL 18: {reden}")


@pytest.fixture(scope="session")
def pg_server() -> Iterator[str]:
    """Wegwerpcluster (PostgreSQL 18) met alleen een Unix-socket; geeft de beheer-DSN.
    ``MG_TEST_PG_DSN`` gebruikt een bestaande wegwerpserver, anders initdb + pg_ctl."""
    try:
        import psycopg  # noqa: F401
    except ImportError as exc:  # ook: libpq ontbreekt
        _geen_pg(f"psycopg niet bruikbaar: {exc}")
    if dsn := os.environ.get("MG_TEST_PG_DSN"):
        yield dsn
        return
    bindir = _pg_bin()
    if bindir is None:
        _geen_pg("initdb niet gevonden (zet MG_PG_BIN of MG_TEST_PG_DSN)")
        return
    root = Path(tempfile.mkdtemp(prefix="mgpg-"))  # kort pad: Unix-socket max ±100 tekens
    data, sock = root / "data", root / "sock"
    sock.mkdir(mode=0o700)
    subprocess.run([bindir / "initdb", "-D", data, "-U", "mg_test", "-A", "trust", "-E", "UTF8",
                    "--locale=C.UTF-8", "--no-sync"], check=True, capture_output=True)
    options = f"-k {sock} -c listen_addresses='' -F -c max_connections=300"
    subprocess.run([bindir / "pg_ctl", "-D", data, "-w", "-l", root / "log", "-o", options,
                    "start"], check=True, capture_output=True)
    try:
        yield f"host={sock} user=mg_test dbname=postgres"
    finally:
        subprocess.run([bindir / "pg_ctl", "-D", data, "-m", "immediate", "stop"],
                       capture_output=True)
        shutil.rmtree(root, ignore_errors=True)


def _dsn(server: str, name: str) -> str:
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    return str(make_conninfo(**{**conninfo_to_dict(server), "dbname": name}))


def _maak_db(server: str, name: str, template: str = "template0") -> None:
    import psycopg

    with psycopg.connect(server, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}" TEMPLATE "{template}" ENCODING \'UTF8\' '
                      "LOCALE_PROVIDER builtin BUILTIN_LOCALE 'C.UTF-8'")


def _wis_db(server: str, name: str) -> None:
    import psycopg

    with psycopg.connect(server, autocommit=True) as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture(scope="session")
def pg_sjabloon(pg_server: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """Eén database met het encode-basisschema als sjabloon voor elke test."""
    from mg_helpers import container_settings

    from app.db import PgDatabase

    name = f"enc_sjabloon_{uuid.uuid4().hex[:8]}"
    _maak_db(pg_server, name)
    database = PgDatabase(container_settings(tmp_path_factory.mktemp("sjabloon")),
                          dsn=_dsn(pg_server, name))
    try:
        database.initialize()
    finally:
        database.close()
    try:
        yield name
    finally:
        _wis_db(pg_server, name)


@pytest.fixture
def pg_dsn(pg_server: str) -> Iterator[str]:
    """Een eigen, lege database per test."""
    name = f"t_{uuid.uuid4().hex[:12]}"
    _maak_db(pg_server, name)
    try:
        yield _dsn(pg_server, name)
    finally:
        _wis_db(pg_server, name)


@pytest.fixture(autouse=True)
def _encoder_op_pg(request: pytest.FixtureRequest,
                   monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """In PG-modus: elke ``Database(...)`` van deze test wordt een PgDatabase; per databasepad
    een verse database (gekopieerd uit het sjabloon met het basisschema)."""
    if (not PG_MODUS or request.node.get_closest_marker("pg_open")
            or request.node.get_closest_marker("alleen_sqlite")):
        yield
        return
    import app.cli  # noqa: F401 - laden, zodat hun Database-naam mee omgezet wordt
    import app.db
    import app.main  # noqa: F401

    server = request.getfixturevalue("pg_server")
    template = request.getfixturevalue("pg_sjabloon")
    gemaakt: list[Any] = []
    databases: dict[Path, str] = {}  # zoals SQLite: elk databasepad een eigen database
    sqlite_database = app.db.Database

    def dsn_voor(path: Path) -> str:
        if path not in databases:
            databases[path] = f"t_{uuid.uuid4().hex[:12]}"
            _maak_db(server, databases[path], template)
        return _dsn(server, databases[path])

    class TestPgDatabase(app.db.PgDatabase):
        def __init__(self, settings: Any, migrations_dir: Path | None = None) -> None:
            super().__init__(settings, migrations_dir,
                             dsn=dsn_voor(Path(settings.database_path).resolve()))
            gemaakt.append(self)

    for module in list(sys.modules.values()):  # ook testmodules en hulpen met eigen import
        if getattr(module, "Database", None) is sqlite_database:
            monkeypatch.setattr(module, "Database", TestPgDatabase)
    try:
        yield
    finally:
        # Een module die tijdens de test ``from app.db import Database`` deed, kreeg de
        # testklasse zonder dat monkeypatch het weet: terugzetten, anders wijst ze naar
        # een gewiste database in de volgende test.
        for module in list(sys.modules.values()):
            if getattr(module, "Database", None) is TestPgDatabase:
                module.Database = sqlite_database
        for database in gemaakt:
            database.close()
        for name in databases.values():
            _wis_db(server, name)


def _backdate(root: Path) -> None:
    moment = time.time() - _FIXTURE_AGE_SECONDS
    for path in root.rglob("*"):
        if path.is_file() and path.stat().st_mtime > moment:
            os.utime(path, (moment, moment))


@pytest.fixture
def programmamap() -> Iterator[Path]:
    """Tijdelijke uitvoerbare scripts, ook wanneer de testdatabases op een noexec-volume staan."""
    with TemporaryDirectory(prefix="encoderprogramma-") as mapnaam:
        yield Path(mapnaam)


def maak_ffmpeg(programmamap: Path, body: str) -> Path:
    path = programmamap / "ffmpeg"
    path.write_text("#!/usr/bin/env python3\nimport sys, time\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.fixture(scope="session", autouse=True)
def testbestanden() -> str:
    """Genereer uitsluitend de korte representatieve testbestanden."""

    if not TESTDATA.is_dir() or not any(TESTDATA.iterdir()):
        subprocess.run(["bash", str(FIXTURE_SCRIPT), str(TESTDATA)], check=True)
    _backdate(TESTDATA)
    return str(TESTDATA)


def pad(naam: str) -> str:
    return str(TESTDATA / naam)


# ── MediaGuard-brug ─────────────────────────────────────────────────────────
MG_TESTDATA = TESTDATA / "mediaguard"
MG_FIXTURE_SCRIPT = ENCODER_ROOT / "tests" / "fixtures" / "maak-mediaguard-fixtures.sh"
MG_TOKEN = "test-token-met-voldoende-lengte-0123456789"


@pytest.fixture(scope="session")
def mg_testdata(testbestanden: str) -> Path:
    """Genereer de MediaGuard-fixtures eenmalig (DV/HDR10+/dual audio)."""

    if not (MG_TESTDATA / "mg-dual-audio.mkv").is_file():
        subprocess.run(["bash", str(MG_FIXTURE_SCRIPT), str(MG_TESTDATA)], check=True)
    _backdate(MG_TESTDATA)
    return MG_TESTDATA


def mg_fixture(naam: str) -> Path:
    path = MG_TESTDATA / naam
    if not path.is_file():
        pytest.skip(f"{naam} ontbreekt (toolchain zonder dovi_tool/mkvmerge/hdr10plus_tool)")
    return path


@pytest.fixture
def mg_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """TestClient op een app in containermodus (handoff, token verplicht)."""

    from fastapi.testclient import TestClient
    from mg_helpers import container_settings

    from app.db import Database
    from app.main import create_app

    monkeypatch.setenv("MG_INTERNAL_TOKEN", MG_TOKEN)
    configured = container_settings(tmp_path)
    database = Database(configured)
    application = create_app(configured, database, start_planner=False)
    with TestClient(application) as client:
        database.execute("UPDATE instelling SET cache_pauze_gb=0 WHERE id=1")
        yield client, database, configured


# ── Werkgeheugen van de testmachine ────────────────────────────────────────
@pytest.fixture
def ruim_werkgeheugen(monkeypatch: pytest.MonkeyPatch) -> None:
    """Planner-claimtests toetsen wachtrij-, baan- en encodegrenzen, niet het RAM van
    de testmachine. Zonder deze vaste meting weigert memory_block_reason op een kleine
    CI-runner (privé-repo: ±7 GB) of onder een cgroup-limiet terecht ('wacht op
    werkgeheugen'), en faalden die tests dus alleen daar. De geheugenpoort zelf heeft
    eigen tests met een expliciete ``memory=`` (test_planner, test_r8_geheugen)."""

    from app import planner
    from app.hostlimits import Memory

    gib = 1024**3
    monkeypatch.setattr(planner, "effective_memory",
                        lambda *_args, **_kwargs: Memory(total=64 * gib, available=48 * gib))


# ── Vrije ruimte van de testmachine ────────────────────────────────────────
@pytest.fixture
def ruime_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests van de vrije-ruimtebodem toetsen de drempels (1–2 GB tegenover 999 999 GB), niet
    de schijf van de testmachine. Zonder deze vaste meting faalden ze zodra de tmp van de
    machine minder dan 2 GB vrij had (gedeelde tmpfs op de ontwikkelmachine), terwijl ze op een
    CI-runner slaagden. Een pad dat niet bestaat geeft nog steeds FileNotFoundError, zodat
    'werkruimte weg = pauze' echt getest blijft."""

    import collections
    import errno
    import shutil

    gib = 1024**3
    usage = collections.namedtuple("usage", "total used free")

    def disk_usage(path: os.PathLike[str] | str) -> Any:
        if not Path(path).exists():
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", str(path))
        return usage(1024 * gib, 524 * gib, 500 * gib)

    monkeypatch.setattr(shutil, "disk_usage", disk_usage)

"""Gedeelde fixtures: een core-app met tijdelijke datamap en ingelogde admin."""

from __future__ import annotations

import asyncio
import gc
import os
import secrets
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Iterator
from fnmatch import fnmatch
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mediaguard import db as dbmod
from mediaguard import storage_forecast
from mediaguard.app import create_app
from mediaguard.config import load_settings

# -- PostgreSQL-harnas en CI-poort (MG-140 S2a, ontwerp §7) ---------------------------------
PG_DOMEINEN = Path(__file__).with_name("pg_domeinen.txt")
PG_OPEN_REDEN = "domein nog niet omgezet"
#: De poort geldt pas als de kern zelf op PostgreSQL draait (ADR-0026: zolang de code SQLite
#: gebruikt, is er niets over te slaan).
PG_POORT_ACTIEF = dbmod.Database is getattr(dbmod, "PgDatabase", None)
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


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    global _pg_open_teller
    if not PG_POORT_ACTIEF:
        return
    globs = [g for patterns in pg_domeinen().values() for g in patterns]
    skip = pytest.mark.skip(reason=PG_OPEN_REDEN)
    for item in items:
        if not any(fnmatch(item.path.name, g) for g in globs):
            item.add_marker(pytest.mark.pg_open)
            item.add_marker(skip)
            _pg_open_teller += 1


def pytest_terminal_summary(terminalreporter) -> None:  # type: ignore[no-untyped-def]
    if PG_POORT_ACTIEF:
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
    pytest.skip(f"geen PostgreSQL 18 voor de facadetests: {reden}")


@pytest.fixture(scope="session")
def pg_server() -> Iterator[str]:
    """Wegwerpcluster (PostgreSQL 18) met alleen een Unix-socket; geeft de beheer-DSN.

    ``MG_TEST_PG_DSN`` gebruikt een bestaande wegwerpserver (bijvoorbeeld een eigen container).
    Anders initdb + pg_ctl uit ``MG_PG_BIN`` of /usr/lib/postgresql/18/bin."""
    if dsn := os.environ.get("MG_TEST_PG_DSN"):
        yield dsn
        return
    bindir = _pg_bin()
    if bindir is None:
        _geen_pg("initdb niet gevonden (zet MG_PG_BIN of MG_TEST_PG_DSN)")
    versie = subprocess.run([bindir / "postgres", "--version"], capture_output=True, text=True,
                            check=True).stdout
    if " 18." not in versie:
        _geen_pg(f"verkeerde versie: {versie.strip()}")
    root = Path(tempfile.mkdtemp(prefix="mgpg-"))  # kort pad: Unix-socket max ±100 tekens
    data, sock = root / "data", root / "sock"
    sock.mkdir(mode=0o700)
    subprocess.run([bindir / "initdb", "-D", data, "-U", "mg_test", "-A", "trust", "-E", "UTF8",
                    "--locale=C.UTF-8", "--no-sync"], check=True, capture_output=True)
    options = (f"-k {sock} -c listen_addresses='' -F -c max_connections=200 "
               "-c shared_buffers=32MB")
    subprocess.run([bindir / "pg_ctl", "-D", data, "-w", "-l", root / "log", "-o", options,
                    "start"], check=True, capture_output=True)
    try:
        yield f"host={sock} user=mg_test dbname=postgres"
    finally:
        subprocess.run([bindir / "pg_ctl", "-D", data, "-m", "immediate", "stop"],
                       capture_output=True)
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def pg_dsn(pg_server: str) -> Iterator[str]:
    """Een eigen, lege database per test."""
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    name = f"t_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(pg_server, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}" TEMPLATE template0 ENCODING \'UTF8\' '
                      "LOCALE_PROVIDER builtin BUILTIN_LOCALE 'C.UTF-8'")  # ontwerp §2.3
    try:
        yield make_conninfo(**{**conninfo_to_dict(pg_server), "dbname": name})
    finally:
        with psycopg.connect(pg_server, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _pg_mogelijk() -> bool:
    if os.environ.get("MG_TEST_PG_DSN"):
        return True
    bindir = _pg_bin()
    return bindir is not None and " 18." in subprocess.run(
        [bindir / "postgres", "--version"], capture_output=True, text=True).stdout


def _domeintest_op_pg(item: pytest.Item) -> bool:
    """Tests van een omgezet domein (alles op de lijst behalve de facade zelf)."""
    return any(fnmatch(item.path.name, g) for name, globs in pg_domeinen().items()
               if name != "facade" for g in globs)


@pytest.fixture(autouse=True)
def domein_op_postgres(request: pytest.FixtureRequest,
                       monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """MG-140 S3a: de app van een omgezet domein draait in de test op ``PgDatabase``.

    Alleen in de tests: de kern zelf blijft ``Database`` (SQLite) tot de omzetting (S5/S9).
    Zonder PostgreSQL 18 draaien deze tests op SQLite, behalve met MG_PG_VERPLICHT=1 (CI 3.14).
    Per databasepad een eigen PG-database, zodat twee apps in één test elkaar niet raken."""
    if PG_POORT_ACTIEF or not _domeintest_op_pg(request.node):
        yield
        return
    if (marker := request.node.get_closest_marker("sqlite_motor")) is not None:
        # MG-140 S3b: deze proef toetst het SQLite-pad dat tot S5/S9 in productie draait
        # (SQLite-migraties, releasefixture, back-up tot S7a). Hij draait, niet overgeslagen.
        assert marker.args and marker.args[0], "sqlite_motor vraagt een reden"
        yield
        return
    if not _pg_mogelijk():
        if os.environ.get("MG_PG_VERPLICHT") == "1":
            pytest.fail("PostgreSQL verplicht (MG_PG_VERPLICHT=1) voor een omgezet domein")
        yield
        return
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    server = request.getfixturevalue("pg_server")
    namen: dict[Path, str] = {}

    def maak(path: Path, **kwargs):  # type: ignore[no-untyped-def]
        path = Path(path).resolve()
        if path not in namen:
            namen[path] = f"t_{uuid.uuid4().hex[:12]}"
            with psycopg.connect(server, autocommit=True) as admin:
                admin.execute(f'CREATE DATABASE "{namen[path]}" TEMPLATE template0 ENCODING '
                              "'UTF8' LOCALE_PROVIDER builtin BUILTIN_LOCALE 'C.UTF-8'")
        dsn = make_conninfo(**{**conninfo_to_dict(server), "dbname": namen[path]})
        return dbmod.PgDatabase(path, dsn=dsn, **kwargs)

    from mediaguard import app as appmod

    monkeypatch.setattr(appmod, "Database", maak)
    try:
        yield
    finally:
        with psycopg.connect(server, autocommit=True) as admin:
            for naam in namen.values():
                admin.execute(f'DROP DATABASE IF EXISTS "{naam}" WITH (FORCE)')


@pytest.fixture(scope="module", autouse=True)
def ruim_testverbindingen_op() -> Iterator[None]:
    yield
    # SQLite-verbindingen van beëindigde TestClient-threads kunnen in een referentiecyclus
    # zitten. Laat hun bestanden vrij vóór de volgende testmodule begint.
    gc.collect()


@pytest.fixture
def settings(tmp_path: Path):  # type: ignore[no-untyped-def]
    return load_settings(data_dir=tmp_path / "config", staging_dir=tmp_path / "staging",
                         quarantine_dir=tmp_path / "quarantine", start_background=False,
                         internal_token="test-internal-token")


@pytest.fixture
def app(settings):  # type: ignore[no-untyped-def]
    application = create_app(settings)
    yield application
    # Verbinding expliciet sluiten: anders sluit de garbage collector hem later, midden in een
    # andere test (WAL-checkpoint + fsync, ~1 s), wat tijdmetingen zoals
    # test_pre_grab_audio_preference_score_and_speed liet falen na test_coverage_matrix.
    ctx = application.state.ctx
    try:
        # Ook zonder TestClient heeft create_app de meetwerker en zijn sloten aangemeld.
        asyncio.run(storage_forecast.shutdown(ctx))
    finally:
        ctx.db.close()


@pytest.fixture
def ctx(app):  # type: ignore[no-untyped-def]
    c = app.state.ctx
    # in de meeste tests is de overstap al gedaan; de vergrendeling zelf heeft eigen tests
    c.config.set("global", "", "library.write_enabled", True, "test")
    return c


@pytest.fixture
def client(app) -> Iterator[TestClient]:  # type: ignore[no-untyped-def]
    with TestClient(app) as c:
        r = c.post("/api/v1/auth/setup",
                   json={"username": "admin", "password": "geheim-wachtwoord"})
        assert r.status_code == 200, r.text
        c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        yield c


@pytest.fixture
def viewer_client(client) -> Iterator[TestClient]:  # type: ignore[no-untyped-def]
    login = {"username": "kijker", "password": secrets.token_urlsafe(24)}
    client.post("/api/v1/auth/users", json={**login, "role": "viewer"}).raise_for_status()
    with TestClient(client.app) as kijker:
        antwoord = kijker.post("/api/v1/auth/login", json=login)
        antwoord.raise_for_status()
        kijker.headers["X-CSRF-Token"] = antwoord.json()["csrf_token"]
        yield kijker


@pytest.fixture
def plaats_supportsleutel(ctx):  # type: ignore[no-untyped-def]
    """Zet een herkenbaar merkteken in de testkluis voor de supportbundel."""
    def plaats(merkteken: str) -> str:
        sleutel = f"sk-proj-{merkteken}"
        ctx.secrets.set("ai:openai:apikey", sleutel)
        return sleutel

    return plaats


@pytest.fixture
def anon_client(app) -> Iterator[TestClient]:  # type: ignore[no-untyped-def]
    with TestClient(app) as c:
        yield c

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
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mediaguard import db as dbmod
from mediaguard import storage_forecast
from mediaguard.app import create_app
from mediaguard.config import load_settings

# -- PostgreSQL-harnas (MG-140 S9, ontwerp §7) ----------------------------------------------
_PG_BIN_KANDIDATEN = ("/usr/lib/postgresql/18/bin",)
_STANDAARD_PG_MIGRATIES = dbmod.PG_MIGRATIONS_DIR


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


def _maak_core_db(server: str, name: str, template: str = "template0") -> None:
    import psycopg

    with psycopg.connect(server, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}" TEMPLATE "{template}" ENCODING \'UTF8\' '
                      "LOCALE_PROVIDER builtin BUILTIN_LOCALE 'C.UTF-8'")  # ontwerp §2.3


@pytest.fixture(scope="session")
def pg_sjabloon(pg_server: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """Eén kern-database met het basisschema als sjabloon voor testapps."""
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    name = f"core_sjabloon_{uuid.uuid4().hex[:8]}"
    _maak_core_db(pg_server, name)
    dsn = make_conninfo(**{**conninfo_to_dict(pg_server), "dbname": name})
    database = dbmod.PgDatabase(tmp_path_factory.mktemp("sjabloon") / "mediaguard.db", dsn=dsn)
    try:
        database.initialize()
    finally:
        database.close()
    try:
        yield name
    finally:
        with psycopg.connect(pg_server, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture(autouse=True)
def domein_op_postgres(request: pytest.FixtureRequest,
                       monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """MG-140 S9: elke test draait op PostgreSQL (``PgDatabase``), behalve expliciete
    ``sqlite_motor``-proeven. Zonder PostgreSQL 18 draaien tests op SQLite, tenzij
    MG_PG_VERPLICHT=1 staat (CI 3.14). Per databasepad een eigen PG-database."""
    if (marker := request.node.get_closest_marker("sqlite_motor")) is not None:
        assert marker.args and marker.args[0], "sqlite_motor vraagt een reden"
        yield
        return
    if not _pg_mogelijk():
        if os.environ.get("MG_PG_VERPLICHT") == "1":
            pytest.fail("PostgreSQL verplicht (MG_PG_VERPLICHT=1)")
        yield
        return
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    from mediaguard import app as appmod
    from mediaguard import event_keys, schema

    server: str | None = None
    namen: dict[Path, str] = {}

    def maak(path: Path, **kwargs):  # type: ignore[no-untyped-def]
        nonlocal server
        path = Path(path).resolve()
        aangepast = (bool(os.environ.get(schema.AIO_RECOVERY_ENV))
                     or dbmod.PG_MIGRATIONS_DIR != _STANDAARD_PG_MIGRATIES)
        if path not in namen:
            server = request.getfixturevalue("pg_server")
            template = "template0" if aangepast else request.getfixturevalue("pg_sjabloon")
            namen[path] = f"t_{uuid.uuid4().hex[:12]}"
            _maak_core_db(server, namen[path], template)
            if not aangepast:  # de sjabloon is sessiebreed; elke testapp is een verse installatie
                with psycopg.connect(make_conninfo(**{**conninfo_to_dict(server),
                                                      "dbname": namen[path]})) as conn:
                    conn.execute("UPDATE core.schema_migrations SET applied_at = %s",
                                 (dbmod.utcnow(),))
        assert server is not None
        dsn = make_conninfo(**{**conninfo_to_dict(server), "dbname": namen[path]})
        if aangepast:
            return dbmod.PgDatabase(path, dsn=dsn, **kwargs)

        class _SjabloonPgDatabase(dbmod.PgDatabase):
            def initialize(self, *, pre_update_set: Path | None = None,
                           encoder_migrations: Path | None = None) -> None:
                folder = self.path.parent
                folder.mkdir(parents=True, exist_ok=True)
                event_keys.ensure_key(event_keys.key_path(folder), dbmod._owner_of(folder))
                super().initialize(pre_update_set=pre_update_set,
                                   encoder_migrations=encoder_migrations)

        return _SjabloonPgDatabase(path, dsn=dsn, **kwargs)

    monkeypatch.setattr(appmod, "Database", maak)
    try:
        yield
    finally:
        if namen and server is not None:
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


@pytest.fixture
def poolhub(ctx, monkeypatch):
    """Lokale simulator van de dienstprojectie uit contract 1.4, met één bevestigd poolrecht."""
    from datetime import UTC, datetime, timedelta

    import httpx

    from mediaguard import hub_pool

    now = datetime.now(UTC)
    token = secrets.token_urlsafe()
    ctx.config.set("global", "", hub_pool.URL_KEY, "https://hub.example.test", "test")
    ctx.secrets.set(hub_pool.SECRET, token, "test")
    sim = {"code": 200, "calls": 0, "body": {
        "kind": "pools", "status": "ok", "reason_code": None,
        "observed_at": (now - timedelta(seconds=60)).isoformat(),
        "geldig_tot": (now + timedelta(seconds=120)).isoformat(),
        "items": [{"status": "ONLINE", "gezond": True}],
    }}

    async def address(url):
        assert url.host == "hub.example.test"
        return "peer.example.test"

    def answer(request):
        sim["calls"] += 1
        assert request.method == "GET"
        assert str(request.url) == "https://peer.example.test/api/v1/inventory/pools"
        assert request.headers["Host"] == request.extensions["sni_hostname"] == "hub.example.test"
        assert request.headers["Accept"] == "application/json"
        assert not request.content and "Cookie" not in request.headers
        assert "X-CSRF-Token" not in request.headers
        if request.headers.get("Authorization") != f"Bearer {token}":
            return httpx.Response(401)
        if sim["code"] == 302:
            return httpx.Response(302, headers={"Location": "https://andere-hub.example.test"})
        return httpx.Response(sim["code"], json=sim["body"])

    monkeypatch.setattr(hub_pool, "_address", address)
    ctx.services["hub_pool_transport"] = httpx.MockTransport(answer)
    return sim

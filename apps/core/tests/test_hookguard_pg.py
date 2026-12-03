"""MG-140 S3b: de hookwacht leest de noodstop uit PostgreSQL (rol ``mg_hookguard``).

Ontwerp §2.4/§2.6: alleen ``SELECT`` op ``core.system_state``, ``core.schema_migrations`` en
``encode.schema_versie``, één korte verbinding per controle. Elke fout telt als noodstop aan.
"""

from __future__ import annotations

import http.client
import json
import socket
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from mediaguard import hookguard
from mediaguard.db import PgDatabase, utcnow
from mediaguard.hookguard import DEFER_UPGRADE, REJECT, Guard

PRE_GRAB = "/api/v1/hooks/pre-grab"
UPGRADE = "/api/v1/hooks/pre-import"


def _vrije_poort() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
def kern(pg_dsn: str, tmp_path: Path) -> Iterator[PgDatabase]:
    database = PgDatabase(tmp_path / "core" / "mediaguard.db", dsn=pg_dsn)
    database.initialize()
    yield database
    database.close()


@pytest.fixture
def hookguard_dsn(pg_dsn: str, kern: PgDatabase) -> Iterator[str]:
    """Een eigen rol met precies de rechten van ``mg_hookguard`` (ontwerp §2.4)."""
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    rol = f"mg_hookguard_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(pg_dsn, autocommit=True) as admin:
        admin.execute(f"CREATE ROLE {rol} LOGIN")
        admin.execute(f"GRANT USAGE ON SCHEMA core TO {rol}")
        admin.execute(f"GRANT SELECT ON core.system_state, core.schema_migrations TO {rol}")
    try:
        yield make_conninfo(**{**conninfo_to_dict(pg_dsn), "user": rol})
    finally:
        with psycopg.connect(pg_dsn, autocommit=True) as admin:
            admin.execute(f"DROP OWNED BY {rol}")
            admin.execute(f"DROP ROLE {rol}")


def _noodstop(db: PgDatabase, active: bool) -> None:
    db.execute("INSERT INTO system_state(key,value_json,updated_at) VALUES (?,?,?) "
               "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json",
               ("emergency_stop", json.dumps({"active": active}), utcnow()))


def _guard(dsn: str) -> Guard:
    # core antwoordt niet (gesloten poort): de wachter beslist zelf
    return Guard("127.0.0.1", _vrije_poort(), timeout=0.2, flag=None, db=None, pg_dsn=dsn)


def test_noodstop_aan_in_pg_blokkeert_de_fork(kern: PgDatabase, hookguard_dsn: str) -> None:
    _noodstop(kern, True)
    guard = _guard(hookguard_dsn)
    assert guard.forward("POST", PRE_GRAB, {}, b"{}") is None
    assert guard.fallback(PRE_GRAB) == (200, json.dumps(REJECT).encode())
    assert guard.fallback(UPGRADE, b'{"is_upgrade": true}') == (
        200, json.dumps(DEFER_UPGRADE).encode())


def test_noodstop_uit_in_pg_laat_de_fork_vrij(kern: PgDatabase, hookguard_dsn: str) -> None:
    guard = _guard(hookguard_dsn)
    assert guard.fallback(PRE_GRAB)[0] == 503  # geen noodstopregel: de fork beslist zelf
    _noodstop(kern, False)
    assert guard.fallback(PRE_GRAB)[0] == 503
    assert not hookguard.emergency_active(None, None, hookguard_dsn)


def test_pg_weg_blokkeert_de_fork(tmp_path: Path) -> None:
    weg = f"host={tmp_path / 'geen-socket'} user=mg_hookguard dbname=mediaguard"
    assert _guard(weg).fallback(PRE_GRAB) == (200, json.dumps(REJECT).encode())


def test_onbekende_kernversie_of_te_weinig_rechten_blokkeert(
        kern: PgDatabase, hookguard_dsn: str, pg_dsn: str) -> None:
    import psycopg

    with psycopg.connect(pg_dsn, autocommit=True) as admin:  # een nieuwere kern: buiten de facade
        admin.execute("INSERT INTO core.schema_migrations(version, applied_at) "
                      "VALUES ('999_uit_de_toekomst', 'nu')")
    assert hookguard.emergency_active(None, None, hookguard_dsn)
    with psycopg.connect(pg_dsn, autocommit=True) as admin:
        admin.execute("DELETE FROM core.schema_migrations WHERE version='999_uit_de_toekomst'")
    assert not hookguard.emergency_active(None, None, hookguard_dsn)
    rol = psycopg.conninfo.conninfo_to_dict(hookguard_dsn)["user"]
    with psycopg.connect(pg_dsn, autocommit=True) as admin:
        admin.execute("CREATE SCHEMA encode")
        admin.execute("CREATE TABLE encode.schema_versie(versie bigint PRIMARY KEY, "
                      "naam text NOT NULL, toegepast_op text NOT NULL)")
        admin.execute(f"GRANT USAGE ON SCHEMA encode TO {rol}")
        admin.execute(f"GRANT SELECT ON encode.schema_versie TO {rol}")
        admin.execute("INSERT INTO encode.schema_versie VALUES (1, 'basis', 'nu'), "
                      "(100, 'basis', 'nu')")
    assert not hookguard.emergency_active(None, None, hookguard_dsn)
    with psycopg.connect(pg_dsn, autocommit=True) as admin:
        admin.execute("INSERT INTO encode.schema_versie VALUES (999, 'toekomst', 'nu')")
    assert hookguard.emergency_active(None, None, hookguard_dsn)  # encoder te nieuw
    with psycopg.connect(pg_dsn, autocommit=True) as admin:
        admin.execute("DELETE FROM encode.schema_versie WHERE versie=999")
        admin.execute(f"REVOKE SELECT ON core.system_state FROM {rol}")
    assert hookguard.emergency_active(None, None, hookguard_dsn)


def test_hookwacht_schrijft_nooit(kern: PgDatabase, pg_dsn: str, hookguard_dsn: str) -> None:
    """De verbinding van de wachter is alleen-lezen, ook met meer rechten dan nodig."""
    import psycopg
    from psycopg.conninfo import make_conninfo

    rol = psycopg.conninfo.conninfo_to_dict(hookguard_dsn)["user"]
    with psycopg.connect(pg_dsn, autocommit=True) as admin:
        admin.execute(f"GRANT INSERT ON core.system_state TO {rol}")
    seen: list[str] = []
    echt = psycopg.connect

    def connect(conninfo: str, **kwargs):  # type: ignore[no-untyped-def]
        seen.append(conninfo)
        return echt(conninfo, **kwargs)

    _noodstop(kern, True)
    import unittest.mock

    with unittest.mock.patch.object(psycopg, "connect", connect):
        assert hookguard.emergency_active(None, None, hookguard_dsn)
    assert seen and "default_transaction_read_only=on" in seen[0]
    with echt(make_conninfo(seen[0]), autocommit=True) as conn, pytest.raises(
            psycopg.errors.ReadOnlySqlTransaction):
        conn.execute("INSERT INTO core.system_state VALUES ('x', '1', 'nu')")


def test_serve_leest_de_pg_verbinding_uit_de_omgeving(hookguard_dsn: str) -> None:
    server = hookguard.serve({"MG_HOOKGUARD_PORT": "0", "MG_HOOKGUARD_PG_DSN": hookguard_dsn})
    try:
        handler = server.RequestHandlerClass
        guard = next(c.cell_contents for c in handler.do_POST.__closure__  # type: ignore[union-attr]
                     if isinstance(c.cell_contents, Guard))
        assert guard.pg_dsn == hookguard_dsn
    finally:
        server.server_close()


def test_pg_fout_logt_geen_wachtwoord_en_hooguit_eens_per_minuut(
        monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(hookguard, "_pg_warned_at", [-hookguard.PG_WARN_INTERVAL_S])
    misvormd = "postgresql://mg_hookguard:GEHEIMWW@[::bad/mediaguard"
    with caplog.at_level("DEBUG"):
        assert hookguard.emergency_active(None, None, misvormd)
        assert hookguard.emergency_active(None, None, misvormd)
    assert "GEHEIMWW" not in caplog.text
    assert not any(r.exc_info for r in caplog.records)
    assert [r.levelname for r in caplog.records if r.name == hookguard.__name__] == ["WARNING"]


@pytest.fixture
def hangende_pg(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """Een PostgreSQL-socket die verbindingen aanneemt en dan zwijgt (zoals ``docker pause``)."""
    map_ = tmp_path_factory.mktemp("h")  # kort pad: unix-sockets hebben een lengtegrens
    sock = socket.socket(socket.AF_UNIX)
    sock.bind(str(map_ / ".s.PGSQL.5432"))
    sock.listen(16)
    try:
        yield f"host={map_} user=mg_hookguard dbname=mediaguard"
    finally:
        sock.close()


def test_hangende_pg_blokkeert_binnen_het_budget(hangende_pg: str) -> None:
    start = time.monotonic()
    assert hookguard.emergency_active(None, None, hangende_pg)
    assert time.monotonic() - start < hookguard.PG_BUDGET_S + 0.15


def test_hangende_core_en_pg_geeft_de_fork_op_tijd_een_reject(hangende_pg: str) -> None:
    """Eind-tot-eind zoals AIO het instelt: de wachter wacht forktijd - 500 ms op core en
    beslist daarna binnen de marge; de fork krijgt een reject, nooit een time-out."""
    fork_timeout_ms = 1500
    core = socket.socket()  # neemt verbindingen aan, antwoordt nooit
    core.bind(("127.0.0.1", 0))
    core.listen(16)
    server = hookguard.serve({
        "MG_HOOKGUARD_PORT": "0", "MG_HOOKGUARD_PG_DSN": hangende_pg,
        "MG_HOOKGUARD_CORE": f"127.0.0.1:{core.getsockname()[1]}",
        "MG_HOOKGUARD_TIMEOUT_MS": str(fork_timeout_ms - 500)})
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        for _ in range(2):  # ook de eerste aanvraag past in het budget
            fork = http.client.HTTPConnection("127.0.0.1", server.server_address[1],
                                              timeout=fork_timeout_ms / 1000)
            fork.request("POST", PRE_GRAB, body=b"{}",
                         headers={"Content-Type": "application/json"})
            antwoord = fork.getresponse()
            assert (antwoord.status, antwoord.read()) == (200, json.dumps(REJECT).encode())
            fork.close()
    finally:
        server.shutdown()
        server.server_close()
        core.close()


def test_zonder_libpq_start_de_wachter_en_blokkeert(
        hangende_pg: str, monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    monkeypatch.setitem(sys.modules, "psycopg", None)  # import psycopg -> ImportError
    server = hookguard.serve({"MG_HOOKGUARD_PORT": "0", "MG_HOOKGUARD_PG_DSN": hangende_pg})
    server.server_close()
    assert hookguard.emergency_active(None, None, hangende_pg)


def test_late_401_van_core_geeft_een_reject_binnen_de_forktijd(hangende_pg: str) -> None:
    """Core antwoordt net voor de wachter-time-out met 401: de noodstop wordt per aanvraag één
    keer bekeken, zodat de fork (1500 ms) nog een reject krijgt en geen time-out."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class LateCore(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            time.sleep(0.95)
            self.send_response(401)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *_args: object) -> None:
            return

    core = ThreadingHTTPServer(("127.0.0.1", 0), LateCore)
    threading.Thread(target=core.serve_forever, daemon=True).start()
    server = hookguard.serve({
        "MG_HOOKGUARD_PORT": "0", "MG_HOOKGUARD_PG_DSN": hangende_pg,
        "MG_HOOKGUARD_CORE": f"127.0.0.1:{core.server_address[1]}",
        "MG_HOOKGUARD_TIMEOUT_MS": "1000"})
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        fork = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=1.5)
        fork.request("POST", PRE_GRAB, body=b"{}", headers={"Content-Type": "application/json"})
        antwoord = fork.getresponse()
        assert (antwoord.status, antwoord.read()) == (200, json.dumps(REJECT).encode())
        fork.close()
    finally:
        server.shutdown()
        server.server_close()
        core.shutdown()
        core.server_close()

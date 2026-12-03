"""MG-140 S1: PostgreSQL 18 als dienst van de AIO-bewaker (ontwerp §2.2-§2.5, §7 rij S1).

Eenheidsproeven (zonder PostgreSQL): configuratie, specs, stopsignaal, afhankelijkheid, rechten
met een nep-stat, opruimen van ``data.tmp``, passfiles en de hookwacht-DSN. Integratieproeven
(initdb en postgres uit ``MG_PG_BIN`` of /usr/lib/postgresql/18/bin): start, ``SELECT 1``, nette
stop met SIGINT, harde kill tijdens initdb en van de postmaster, daarna weer starten.
"""

from __future__ import annotations

import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from mediaguard import aio, bootstrap, schema
from mediaguard.pg import cluster as pgc


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    return {"MG_AIO_CONFIG": str(tmp_path / "config"), "MG_AIO_WORK": str(tmp_path / "work"),
            "MG_AIO_DATA": str(tmp_path / "data"), "PATH": os.environ["PATH"], **extra}


def _secrets(config: Path) -> None:
    os.environ.setdefault("MG_UID", str(os.getuid()))
    os.environ.setdefault("MG_GID", str(os.getgid()))
    (config / "core").mkdir(parents=True, exist_ok=True)
    bootstrap.run(config / "secrets", [], [])


@pytest.fixture
def cl(tmp_path, monkeypatch):
    monkeypatch.setenv("MG_UID", str(os.getuid()))
    monkeypatch.setenv("MG_GID", str(os.getgid()))
    config = tmp_path / "config"
    _secrets(config)
    sock = Path(tempfile.mkdtemp(prefix="mgs1-"))  # kort pad: Unix-socket max ±100 tekens
    yield pgc.Cluster(config, socket_dir=sock / "pg")
    subprocess.run(["rm", "-rf", str(sock)], check=False)


# -- configuratie --------------------------------------------------------------------------
def _conf(text: str) -> dict[str, str]:
    return dict(line.split(" = ", 1) for line in text.splitlines() if " = " in line)


def test_config_volgt_het_geheugenprofiel_en_alleen_de_socket(tmp_path):
    conf = _conf(pgc.config_text(Path("/run/mediaguard/pg"), zfs=False))
    assert conf["listen_addresses"] == "''"
    assert conf["unix_socket_directories"] == "'/run/mediaguard/pg'"
    assert conf["unix_socket_permissions"] == "0700"
    assert conf["synchronous_commit"] == "on"  # besluit 2026-12-03
    for naam, waarde in {"shared_buffers": "64MB", "effective_cache_size": "256MB",
                         "work_mem": "4MB", "maintenance_work_mem": "32MB",
                         "max_connections": "30", "superuser_reserved_connections": "3",
                         "wal_buffers": "4MB", "max_wal_size": "512MB", "min_wal_size": "64MB",
                         "wal_writer_delay": "50ms", "checkpoint_timeout": "15min",
                         "autovacuum_max_workers": "2", "io_method": "worker", "jit": "off",
                         "huge_pages": "off", "idle_in_transaction_session_timeout": "60s",
                         "log_lock_waits": "on", "deadlock_timeout": "1s"}.items():
        assert conf[naam] == waarde, naam
    assert "full_page_writes" not in conf and "wal_level" not in conf
    zfs = _conf(pgc.config_text(Path("/s"), zfs=True))
    assert zfs["full_page_writes"] == "off"
    omzetting = _conf(pgc.config_text(Path("/s"), zfs=False, omzetting=True))
    assert omzetting["wal_level"] == "minimal" and omzetting["max_wal_senders"] == "0"
    assert omzetting["archive_mode"] == "off" and omzetting["maintenance_work_mem"] == "64MB"
    assert [r for r in pgc.HBA_TEXT.splitlines() if not r.startswith("#")] == [
        "local all all scram-sha-256"]
    with pytest.raises(pgc.ClusterError):
        pgc.config_text(Path("/s'; drop"), zfs=False)
    assert pgc.is_zfs(tmp_path) is False  # tmpfs/ext4 in de proef


def test_dsn_zonder_wachtwoord_met_passfile_en_keepalives(tmp_path):
    cluster = pgc.Cluster(tmp_path / "con fig")
    dsn = cluster.dsn("mg_hookguard", connect_timeout=1)
    assert "password" not in dsn
    assert f"passfile='{tmp_path}/con fig/secrets/hookguard/pg'" in dsn
    assert "host='/run/mediaguard/pg'" in dsn and "user='mg_hookguard'" in dsn
    assert "connect_timeout='1'" in dsn and "keepalives='1'" in dsn


def test_bootstrap_maakt_passfiles_per_rol_0600_en_overschrijft_niets(tmp_path, monkeypatch):
    monkeypatch.setenv("MG_UID", str(os.getuid()))
    monkeypatch.setenv("MG_GID", str(os.getgid()))
    secrets = tmp_path / "secrets"
    log = bootstrap.run(secrets, [], [])
    cluster = pgc.Cluster(tmp_path)
    eerst = {}
    for role in pgc.ROLLEN:
        path = cluster.secret(role)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) & 0o077 == 0
        eerst[role] = pgc.read_password(path, role)
        assert len(eerst[role]) == 64
        assert f"PostgreSQL-wachtwoord gegenereerd voor {role}" in log
    assert len(set(eerst.values())) == 4
    bootstrap.run(secrets, [], [])
    assert {r: pgc.read_password(cluster.secret(r), r) for r in pgc.ROLLEN} == eerst
    with pytest.raises(pgc.ClusterError):
        pgc.read_password(cluster.secret("mg_core"), "mg_encode")


# -- specs, stopsignaal, afhankelijkheid -------------------------------------------------------
def test_postgres_eerst_gestart_laatst_gestopt_met_sigint_ook_in_herstelmodus(tmp_path):
    specs = aio.build_specs(_env(tmp_path))
    by = {s.name: s for s in specs}
    pg = by["postgres"]
    assert specs[0] is pg
    assert pg.stop_rank > max(s.stop_rank for s in specs if s is not pg)
    assert pg.stop_signal == signal.SIGINT and pg.check is not None
    assert pg.before_start is not None and pg.health is None and pg.max_fails == 6
    assert pg.argv[-2:] == ["-D", str(tmp_path / "config/core/postgres/18/data")]
    assert pg.restricted_roots is not None  # Landlock-regel 'postgres'
    herstel = aio.build_specs(_env(tmp_path, **{schema.AIO_RECOVERY_ENV: "1"}))
    assert herstel[0].name == "postgres" and "postgres" in aio.RECOVERY_SERVICES


def test_stop_stuurt_postgres_sigint_na_de_rest(tmp_path):
    seen = tmp_path / "signalen"
    script = (
        "import signal,sys,time,pathlib\n"
        f"p=pathlib.Path({str(seen)!r})\n"
        "def h(n,_):\n"
        "    with p.open('a') as f: f.write(sys.argv[1]+':'+str(n)+'\\n')\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGINT,h); signal.signal(signal.SIGTERM,h)\n"
        "time.sleep(60)\n")
    env = {"PATH": os.environ["PATH"]}
    pg = aio.Spec("postgres", [sys.executable, "-c", script, "postgres"], env, stop_rank=10,
                  stop_signal=signal.SIGINT)
    core = aio.Spec("core", [sys.executable, "-c", script, "core"], env, stop_rank=9)
    sup = aio.Supervisor([pg, core], None, None, stop_budget=5)
    for spec in (pg, core):
        sup.start(spec)
    time.sleep(0.5)
    sup.stop()
    assert seen.read_text().splitlines() == [f"core:{int(signal.SIGTERM)}",
                                            f"postgres:{int(signal.SIGINT)}"]


def test_hangende_postgres_herstart_met_sigint(tmp_path):
    pg = aio.Spec("postgres", [sys.executable, "-c", "import time; time.sleep(60)"],
                  {"PATH": os.environ["PATH"]}, check=lambda _t: False, grace=0, max_fails=2,
                  stop_signal=signal.SIGINT)
    sup = aio.Supervisor([pg], None, None)
    sup.start(pg)
    proc = pg.proc
    assert sup.check_health() == [] and pg.fails == 1
    assert sup.check_health() == ["postgres"]
    assert proc.returncode == -signal.SIGINT


def test_kern_wacht_op_database_zolang_postgres_ongezond_is(tmp_path):
    gezond = [False]
    env = {"PATH": os.environ["PATH"]}
    slaap = [sys.executable, "-c", "import time; time.sleep(60)"]
    pg = aio.Spec("postgres", slaap, env, check=lambda _t: gezond[0], grace=0, max_fails=6)
    core = aio.Spec("core", slaap, env, health="http://127.0.0.1:9/health", grace=0)
    encode = aio.Spec("encode", slaap, env, health="http://127.0.0.1:9/livez", grace=0)
    web = aio.Spec("web", slaap, env, health="http://127.0.0.1:9/login", grace=0)
    sup = aio.Supervisor([pg, core, encode, web], None, None, max_fails=1)
    for spec in sup.specs:
        sup.start(spec)
    try:
        # PG ongezond: core en encoder worden niet herstart, web (geen database) wel
        assert sup.check_health() == ["web"]
        assert core.waiting_db and encode.waiting_db and core.fails == 0 and pg.fails == 1
        snap = sup.snapshot()
        assert snap["services"]["core"]["state"] == "waiting_db" and not snap["healthy"]
        # PG weer gezond: een gemiste levenscontrole telt weer
        gezond[0] = True
        assert set(sup.check_health()) == {"core", "encode"}
        assert not core.waiting_db
    finally:
        sup.stop(budget=2)


def test_zonder_postgres_dienst_hangt_niets_van_de_database_af(tmp_path):
    env = {"PATH": os.environ["PATH"]}
    core = aio.Spec("core", [sys.executable, "-c", "import time; time.sleep(60)"], env,
                    health="http://127.0.0.1:9/health", grace=0)
    sup = aio.Supervisor([core], None, None, max_fails=1)
    sup.start(core)
    assert sup.check_health() == ["core"]
    sup.stop(budget=2)


def test_mislukte_voorbereiding_stelt_de_start_uit_met_reden(tmp_path):
    def weiger():
        raise pgc.RechtenFout("datamap heeft 0755")

    spec = aio.Spec("postgres", [sys.executable, "-c", "pass"], {}, before_start=weiger)
    sup = aio.Supervisor([spec], None, None)
    sup.start(spec)
    assert spec.proc is None and spec.next_start > time.monotonic() + 20
    assert spec.start_error == "wacht op rechtenherstel: datamap heeft 0755"


# -- hookwacht: marge en DSN ----------------------------------------------------------------
@pytest.mark.parametrize("fork_ms", [600, 800, 1000, 3000])
def test_hookwacht_houdt_altijd_de_marge_tot_de_fork(fork_ms):
    assert fork_ms - aio.hookguard_timeout_ms(fork_ms) >= aio.HOOK_MARGIN_MS


def test_hookwacht_leest_pg_pas_als_de_kern_daar_schrijft_en_het_budget_past(
        tmp_path, monkeypatch):
    from mediaguard import db

    def guard(**extra):
        return next(s for s in aio.build_specs(_env(tmp_path, **extra))
                    if s.name == "hookguard").env

    assert "MG_HOOKGUARD_PG_DSN" not in guard()  # kern op SQLite (tot S5)
    monkeypatch.setattr(db, "Database", db.PgDatabase)
    dsn = guard()["MG_HOOKGUARD_PG_DSN"]
    assert "user='mg_hookguard'" in dsn and "password" not in dsn
    assert "connect_timeout='1'" in dsn
    # 550 ms: marge 450 ms = budget 300 ms + reserve 150 ms; 500 ms: te krap
    assert "MG_HOOKGUARD_PG_DSN" in guard(MG_HOOK_TIMEOUT_MS="550")
    assert "MG_HOOKGUARD_PG_DSN" not in guard(MG_HOOK_TIMEOUT_MS="500")


# -- rechten en opruimen (nep-stat, nep-initdb) ------------------------------------------------
@pytest.fixture
def nep_initdb(monkeypatch):
    calls = []

    def initdb(self):
        calls.append(self.tmp)
        self.tmp.mkdir(mode=0o700)
        (self.tmp / "PG_VERSION").write_text("18\n")
        os.rename(self.tmp, self.data)

    monkeypatch.setattr(pgc.Cluster, "_initdb", initdb)
    return calls


def test_voorbereiding_maakt_mappen_privé_en_schrijft_de_config(cl, nep_initdb, monkeypatch):
    monkeypatch.setattr(pgc, "is_zfs", lambda _p: True)
    log = cl.prepare()
    assert log == ["PostgreSQL-cluster aangemaakt (initdb)"] and len(nep_initdb) == 1
    for path in (cl.base.parent, cl.base, cl.socket_dir):
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
    conf = _conf((cl.data / "postgresql.conf").read_text())
    assert conf["full_page_writes"] == "off"
    assert conf["unix_socket_directories"] == f"'{cl.socket_dir}'"
    assert (cl.data / "pg_hba.conf").read_text() == pgc.HBA_TEXT
    # tweede start: geen initdb, config opnieuw geschreven
    (cl.data / "postgresql.conf").write_text("handwerk = 1\n")
    assert cl.prepare() == [] and len(nep_initdb) == 1
    assert "handwerk" not in (cl.data / "postgresql.conf").read_text()


def test_achtergebleven_data_tmp_wordt_opgeruimd(cl, nep_initdb):
    cl.base.mkdir(parents=True, mode=0o700)
    cl.tmp.mkdir()
    (cl.tmp / "base").mkdir()
    (cl.tmp / "base" / "half").write_text("x")
    assert cl.prepare() == ["onvolledige initdb (data.tmp) opgeruimd",
                            "PostgreSQL-cluster aangemaakt (initdb)"]
    assert not cl.tmp.exists() and (cl.data / "PG_VERSION").is_file()


def test_datamap_zonder_pg_version_weg_zonder_token_maar_nooit_met_token(cl, nep_initdb):
    cl.data.mkdir(parents=True, mode=0o700)
    (cl.data / "rest").write_text("x")
    assert "datamap zonder PG_VERSION en zonder omzettingstoken opgeruimd" in cl.prepare()
    assert not (cl.data / "rest").exists()
    # met omzettingstoken (§3.5): niets wissen, probleempagina
    os.rename(cl.data, cl.base / "weg")
    cl.data.mkdir(mode=0o700)
    (cl.data / "rest").write_text("x")
    schema.pg_status_files(cl.config / "core")[0].write_text("{}")
    with pytest.raises(pgc.ClusterError, match="wist niets"):
        cl.prepare()
    assert (cl.data / "rest").read_text() == "x"


def test_datamap_met_verkeerde_modus_geeft_rechtenfout(cl, nep_initdb):
    cl.prepare()
    os.chmod(cl.data, 0o750)
    with pytest.raises(pgc.RechtenFout, match="eist 0700"):
        cl.prepare()
    assert aio._rights_error(pgc.RechtenFout("x"))


def test_map_die_chmod_weigert_alleen_met_afschermende_acl(cl, nep_initdb, monkeypatch):
    cl.base.mkdir(parents=True, mode=0o700)
    os.chmod(cl.base, 0o770)  # zoals ZFS een geërfde ACL in de modusbits toont

    def weigert(_fd, _mode):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(pgc.os, "fchmod", weigert)
    monkeypatch.setattr(pgc.nfs4_acl, "check", Mock(return_value=False))
    with pytest.raises(pgc.RechtenFout, match="chmod"):
        cl.prepare()
    monkeypatch.setattr(pgc.nfs4_acl, "check", Mock(return_value=True))  # privé-ACL
    monkeypatch.setattr(pgc.Cluster, "_check_mode", lambda self: None)
    cl.prepare()


def test_passfile_met_groepsrechten_wordt_0600_en_ontbrekend_is_een_rechtenfout(cl, nep_initdb):
    path = cl.secret("mg_hookguard")
    os.chmod(path, 0o640)
    cl.prepare()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    path.unlink()
    with pytest.raises(pgc.RechtenFout, match="ontbreekt"):
        cl.prepare()


def test_verweesd_postmaster_pid_van_een_ander_proces_wordt_opgeruimd(cl, nep_initdb):
    cl.prepare()
    ander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        (cl.data / "postmaster.pid").write_text(f"{ander.pid}\n{cl.data}\n")
        assert cl.prepare() == ["verweesd postmaster.pid opgeruimd"]
        assert not (cl.data / "postmaster.pid").exists()
    finally:
        ander.kill()


# -- integratie met echte PostgreSQL 18-binaries ----------------------------------------------
def _bin() -> Path:
    for candidate in (os.environ.get("MG_PG_BIN"), "/usr/lib/postgresql/18/bin"):
        if candidate and (Path(candidate) / "initdb").is_file():
            return Path(candidate)
    if os.environ.get("MG_PG_VERPLICHT") == "1":
        pytest.fail("PostgreSQL verplicht (MG_PG_VERPLICHT=1): initdb niet gevonden")
    pytest.skip("geen PostgreSQL 18-binaries (zet MG_PG_BIN)")


@pytest.fixture
def echt(cl):
    return pgc.Cluster(cl.config, bin=_bin(), socket_dir=cl.socket_dir)


def _spec(cluster: pgc.Cluster) -> aio.Spec:
    # Zonder Landlock: de proefpaden liggen onder dezelfde tijdelijke map als de privéappdata.
    # De Landlock-regel 'postgres' zelf staat in test_aio_access.py.
    return aio.Spec("postgres", cluster.argv(), {"PATH": os.environ["PATH"], "LC_ALL": "C.UTF-8"},
                    check=cluster.ping, before_start=cluster.prepare, ready_wait=60,
                    stop_rank=10, stop_signal=signal.SIGINT, probe_timeout=2.0)


def _query(cluster: pgc.Cluster, role: str, sql: str, *params):
    import psycopg

    with psycopg.connect(cluster.dsn(role), autocommit=True) as conn:
        cur = conn.execute(sql, params)
        return cur.fetchall() if cur.description else None


def test_start_select1_rollen_en_nette_stop(echt):
    pytest.importorskip("psycopg", exc_type=ImportError)
    import psycopg

    spec = _spec(echt)
    sup = aio.Supervisor([spec], None, None, stop_budget=20)
    sup.start(spec)
    try:
        assert spec.proc is not None, spec.start_error
        assert sup.wait_check(spec, 60), list(spec.recent)
        echt.ensure_roles()
        echt.ensure_roles()  # idempotent
        assert _query(echt, "mg_hookguard", "SELECT 1") == [(1,)]
        assert _query(echt, "mg_admin", "SHOW synchronous_commit") == [("on",)]
        assert _query(echt, "mg_admin", "SHOW listen_addresses") == [("",)]
        assert _query(echt, "mg_admin", "SHOW data_checksums") == [("on",)]
        assert _query(echt, "mg_admin", "SELECT datlocprovider, datlocale FROM pg_database "
                                        "WHERE datname = 'mediaguard'") == [("b", "C.UTF-8")]
        eigenaren = dict(_query(echt, "mg_admin", "SELECT nspname, nspowner::regrole::text "
                                                  "FROM pg_namespace WHERE nspname IN "
                                                  "('core', 'encode')"))
        assert eigenaren == {"core": "mg_core", "encode": "mg_encode"}
        # leesrechten volgen zodra de tabellen er zijn (§2.4)
        _query(echt, "mg_core", "CREATE TABLE core.system_state (key text, value_json text)")
        _query(echt, "mg_core", "INSERT INTO core.system_state VALUES ('emergency_stop', '{}')")
        echt.ensure_roles()
        assert _query(echt, "mg_hookguard", "SELECT key FROM core.system_state") == [
            ("emergency_stop",)]
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            _query(echt, "mg_hookguard", "INSERT INTO core.system_state VALUES ('x', 'y')")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            _query(echt, "mg_encode", "CREATE TABLE core.vreemd (a int)")
        # zonder (juist) wachtwoord geen toegang, ook niet voor een andere rol
        fout = echt.dsn("mg_core").replace(str(echt.secret("mg_core")),
                                           str(echt.secret("mg_hookguard")))
        with pytest.raises(psycopg.OperationalError):
            psycopg.connect(fout).close()
        proc = spec.proc
        begin = time.monotonic()
    finally:
        sup.stop()
    assert proc.returncode == 0 and time.monotonic() - begin < 10
    assert any("database system is shut down" in line for line in spec.recent)
    assert not (echt.data / "postmaster.pid").exists()


INITDB_KILL = """
import sys
from pathlib import Path
from mediaguard.pg.cluster import Cluster
Cluster(Path(sys.argv[1]), bin=Path(sys.argv[2]), socket_dir=Path(sys.argv[3])).prepare()
"""


def test_harde_kill_tijdens_initdb_en_daarna_start_het_cluster(echt):
    pytest.importorskip("psycopg", exc_type=ImportError)
    proc = subprocess.Popen([sys.executable, "-c", INITDB_KILL, str(echt.config), str(echt.bin),
                             str(echt.socket_dir)], start_new_session=True)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and not (echt.tmp / "global").exists():
        time.sleep(0.01)
    os.killpg(proc.pid, signal.SIGKILL)  # zoals docker kill: ook initdb zelf
    proc.wait()
    assert echt.tmp.exists() and not echt.data.exists()
    spec = _spec(echt)
    sup = aio.Supervisor([spec], None, None, stop_budget=20)
    sup.start(spec)
    try:
        assert spec.proc is not None, spec.start_error
        assert sup.wait_check(spec, 60), list(spec.recent)
        assert not echt.tmp.exists()
        echt.ensure_roles()
        assert _query(echt, "mg_core", "SELECT 1") == [(1,)]
    finally:
        sup.stop()


def test_harde_kill_van_de_postmaster_verliest_geen_bevestigde_commit(echt):
    pytest.importorskip("psycopg", exc_type=ImportError)
    spec = _spec(echt)
    sup = aio.Supervisor([spec], None, None, stop_budget=20)
    sup.start(spec)
    try:
        assert sup.wait_check(spec, 60), list(spec.recent)
        echt.ensure_roles()
        _query(echt, "mg_core", "CREATE TABLE core.voortgang (n int)")
        _query(echt, "mg_core", "INSERT INTO core.voortgang VALUES (1), (2)")
        os.killpg(spec.proc.pid, signal.SIGKILL)  # docker kill: postmaster en backends
        spec.proc.wait()
        assert (echt.data / "postmaster.pid").exists()
        # nieuwe container: het oude pid hoort nu bij een ander proces
        (echt.data / "postmaster.pid").write_text(f"{os.getpid()}\n{echt.data}\n")
        spec.proc = None
        sup.start(spec)
        assert spec.proc is not None, spec.start_error
        assert sup.wait_check(spec, 60), list(spec.recent)
        assert _query(echt, "mg_core", "SELECT n FROM core.voortgang ORDER BY n") == [(1,), (2,)]
    finally:
        sup.stop()


def test_bevroren_postgres_is_binnen_de_probetijd_ongezond(echt):
    pytest.importorskip("psycopg", exc_type=ImportError)
    spec = _spec(echt)
    sup = aio.Supervisor([spec], None, None, stop_budget=20)
    sup.start(spec)
    try:
        assert sup.wait_check(spec, 60), list(spec.recent)
        os.killpg(spec.proc.pid, signal.SIGSTOP)
        begin = time.monotonic()
        uitkomst: list[bool] = []
        t = threading.Thread(target=lambda: uitkomst.append(echt.ping(2.0)))
        t.start()
        t.join(10)
        assert uitkomst == [False] and time.monotonic() - begin < 5
    finally:
        os.killpg(spec.proc.pid, signal.SIGCONT)
        sup.stop()

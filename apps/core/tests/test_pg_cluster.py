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


def test_kern_wacht_op_database_zolang_postgres_ongezond_is(tmp_path, monkeypatch):
    monkeypatch.setattr(aio, "core_uses_pg", lambda: True)  # vanaf S5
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
    def weiger(stop=None):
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

    def initdb(self, stop=None):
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
def _psycopg():
    try:
        import psycopg
    except ImportError:
        if os.environ.get("MG_PG_VERPLICHT") == "1":
            pytest.fail("PostgreSQL verplicht (MG_PG_VERPLICHT=1): psycopg ontbreekt")
        pytest.skip("psycopg ontbreekt")
    return psycopg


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


def _temp_tabel(cluster: pgc.Cluster):
    """Zoals library/sync: CREATE TEMP, vullen en lezen binnen één sessie als mg_core."""
    import psycopg

    with psycopg.connect(cluster.dsn("mg_core"), autocommit=True) as conn:
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS _mg_ids(id bigint PRIMARY KEY)")
        conn.execute("INSERT INTO _mg_ids VALUES (1) ON CONFLICT DO NOTHING")
        return conn.execute("SELECT id FROM _mg_ids").fetchall()


def test_start_select1_rollen_en_nette_stop(echt):
    _psycopg()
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
        # Productierol, geen superuser: bibliotheeksync mag wel zijn sessielokale id-tabel
        # maken (één verbinding: een TEMP-tabel leeft per sessie). De andere app-rollen
        # hebben dit databankrecht niet nodig.
        assert _temp_tabel(echt) == [(1,)]
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            _query(echt, "mg_encode", "CREATE TEMP TABLE _niet_toegestaan(id bigint)")
        # Upgrade vanaf 1.4.2: dat cluster had het TEMP-recht niet. Rood zonder, groen na
        # ensure_roles (draait bij elke PostgreSQL-start in de AIO, ook bij een bestaand cluster).
        _query(echt, "mg_admin", "REVOKE TEMP ON DATABASE mediaguard FROM mg_core")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            _temp_tabel(echt)
        echt.ensure_roles()
        assert _temp_tabel(echt) == [(1,)]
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


def test_containerstop_geeft_postgres_fast_shutdown_binnen_tien_seconden(echt):
    """MG-143: SIGTERM aan de container met de standaardstoptijd van Docker/TrueNAS (10 s).
    Ook als de encoder en core hun SIGTERM negeren (slechtste geval), krijgt PostgreSQL rond
    3,5 s SIGINT (fast shutdown, nooit -m immediate) en sluit het schoon af: exitcode 0, geen
    SIGKILL, en de hele stop blijft binnen 10 s."""
    _psycopg()
    import psycopg

    budget = aio.stop_budget({})
    pg = _spec(echt)
    koppig = "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
    env = {"PATH": os.environ["PATH"]}
    web = aio.Spec("web", [sys.executable, "-c", "import time; time.sleep(60)"], env, stop_rank=1)
    encode = aio.Spec("encode", [sys.executable, "-c", koppig], env, stop_rank=6, slow_stop=True)
    core = aio.Spec("core", [sys.executable, "-c", koppig], env, stop_rank=9)
    sup = aio.Supervisor([web, encode, core, pg], None, None, stop_budget=budget)
    sup.start(pg)
    try:
        assert pg.proc is not None, pg.start_error
        assert sup.wait_check(pg, 60), list(pg.recent)
        echt.ensure_roles()
        for spec in (web, encode, core):
            sup.start(spec)
        verbinding = psycopg.connect(echt.dsn("mg_core"), autocommit=True)  # open sessie
        time.sleep(0.5)
        proc = pg.proc
        stempel: dict[str, float] = {}
        klaar = threading.Event()

        def meet() -> None:
            proc.wait()
            stempel["pg"] = time.monotonic()
            klaar.set()

        threading.Thread(target=meet, daemon=True).start()
        begin = time.monotonic()
    finally:
        sup.stop()
    totaal = time.monotonic() - begin
    assert klaar.wait(5)
    verbinding.close()
    assert budget == 9.0 and totaal < 10, totaal
    assert proc.returncode == 0, proc.returncode  # SIGINT-exit, geen SIGKILL (-9)
    assert 3.0 <= stempel["pg"] - begin < 6.0, stempel["pg"] - begin
    assert any("fast shutdown request" in regel for regel in pg.recent), list(pg.recent)[-10:]
    assert any("database system is shut down" in regel for regel in pg.recent)
    assert encode.proc.wait(5) == -signal.SIGKILL  # de koppige diensten pas aan het eind
    print(f"stop {totaal:.2f} s; PostgreSQL schoon gestopt na {stempel['pg'] - begin:.2f} s")


INITDB_KILL = """
import sys
from pathlib import Path
from mediaguard.pg.cluster import Cluster
Cluster(Path(sys.argv[1]), bin=Path(sys.argv[2]), socket_dir=Path(sys.argv[3])).prepare()
"""


def test_harde_kill_tijdens_initdb_en_daarna_start_het_cluster(echt):
    _psycopg()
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
    _psycopg()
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
    _psycopg()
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


# -- ronde 2: nagemaakte server op het socketpad (require_auth, harde tijdsgrens) -------------
def _msg(kind: bytes, body: bytes) -> bytes:
    import struct

    return kind + struct.pack("!I", len(body) + 4) + body


def _nepserver(sock_dir: Path, gedrag: str) -> list[bytes]:
    """Eén verbinding: vraagt een wachtwoord in leesbare tekst ('cleartext'), meldt meteen
    'aangemeld' zonder wachtwoord ('ok'), of meldt 'aangemeld' en zwijgt daarna ('zwijg').
    Geeft alles terug wat de client na het startpakket stuurde."""
    import socket
    import struct

    sock_dir.mkdir(parents=True, exist_ok=True)
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(str(sock_dir / ".s.PGSQL.5432"))
    srv.listen(4)
    ontvangen: list[bytes] = []

    def serve() -> None:
        conn, _ = srv.accept()
        n = struct.unpack("!I", conn.recv(4))[0]
        conn.recv(n - 4)  # startpakket
        data = b""
        try:
            if gedrag == "cleartext":
                conn.sendall(_msg(b"R", struct.pack("!I", 3)))
            else:
                conn.sendall(_msg(b"R", struct.pack("!I", 0)))
                for key, value in ((b"server_version", b"18.0"), (b"client_encoding", b"UTF8"),
                                   (b"standard_conforming_strings", b"on"),
                                   (b"integer_datetimes", b"on"), (b"DateStyle", b"ISO, MDY")):
                    conn.sendall(_msg(b"S", key + b"\0" + value + b"\0"))
                conn.sendall(_msg(b"K", struct.pack("!II", 1, 2)) + _msg(b"Z", b"I"))
            conn.settimeout(3)
            while chunk := conn.recv(4096):
                data += chunk
                if gedrag == "zwijg" and b"SELECT" in data:
                    time.sleep(30)  # bevroren backend: nooit een antwoord
        except OSError:
            pass
        ontvangen.append(data)

    threading.Thread(target=serve, daemon=True).start()
    return ontvangen


@pytest.mark.parametrize("gedrag", ["cleartext", "ok"])
def test_nagemaakte_server_krijgt_geen_wachtwoord_en_geen_verbinding(tmp_path, gedrag):
    psycopg = _psycopg()
    sock = Path(tempfile.mkdtemp(prefix="mgnep-"))
    try:
        cluster = pgc.Cluster(tmp_path / "config", socket_dir=sock)
        cluster.secret("mg_admin").parent.mkdir(parents=True)
        cluster.secret("mg_admin").write_text(pgc.passfile_line("mg_admin", "geheimABC123"))
        os.chmod(cluster.secret("mg_admin"), 0o600)
        assert "require_auth='scram-sha-256'" in cluster.dsn("mg_hookguard")
        ontvangen = _nepserver(sock, gedrag)
        with pytest.raises(psycopg.OperationalError, match="authentication"):
            psycopg.connect(cluster.dsn("mg_admin", "postgres")).close()
        deadline = time.monotonic() + 5
        while not ontvangen and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ontvangen and b"geheimABC123" not in ontvangen[0]
        assert not ontvangen[0].startswith(b"p")  # geen PasswordMessage, ook geen SCRAM
        assert b"SELECT" not in ontvangen[0]
    finally:
        subprocess.run(["rm", "-rf", str(sock)], check=False)


def test_zwijgende_backend_houdt_ping_en_rollen_binnen_de_tijdsgrens(tmp_path, monkeypatch):
    _psycopg()
    sock = Path(tempfile.mkdtemp(prefix="mgnep-"))
    # zonder require_auth komt de client voorbij de aanmelding: zo is het wachten op het
    # antwoord van een bevroren backend te testen
    echte_dsn = pgc.Cluster.dsn
    monkeypatch.setattr(pgc.Cluster, "dsn", lambda self, *a, **k: echte_dsn(self, *a, **k)
                        .replace("require_auth='scram-sha-256' ", ""))
    try:
        cluster = pgc.Cluster(tmp_path / "config", socket_dir=sock)
        cluster.secret("mg_admin").parent.mkdir(parents=True)
        cluster.secret("mg_admin").write_text(pgc.passfile_line("mg_admin", "x1"))
        os.chmod(cluster.secret("mg_admin"), 0o600)
        _nepserver(sock, "zwijg")
        begin = time.monotonic()
        assert cluster.ping(1.0) is False
        assert time.monotonic() - begin < 3
        # de eerste ping hangt nog: geen tweede draad, meteen 'ongezond'
        begin = time.monotonic()
        assert cluster.ping(1.0) is False and time.monotonic() - begin < 0.5
        monkeypatch.setattr(pgc.Cluster, "_ensure_roles", lambda self: time.sleep(30))
        begin = time.monotonic()
        with pytest.raises(TimeoutError):
            cluster.ensure_roles(timeout=1.0)
        assert time.monotonic() - begin < 3
    finally:
        subprocess.run(["rm", "-rf", str(sock)], check=False)


# -- ronde 2: tot S5 houdt PostgreSQL de kern nooit tegen ---------------------------------------
def _nep_bin(tmp_path: Path, initdb_code: int) -> Path:
    bin_dir = tmp_path / "nepbin"
    bin_dir.mkdir()
    (bin_dir / "initdb").write_text(f"#!/bin/sh\necho proeffout >&2\nexit {initdb_code}\n")
    (bin_dir / "postgres").write_text("#!/bin/sh\nexec sleep 60\n")
    for name in ("initdb", "postgres"):
        os.chmod(bin_dir / name, 0o755)
    return bin_dir


@pytest.fixture
def zonder_landlock(monkeypatch):
    """De proefbinaries en -paden liggen onder dezelfde tijdelijke map als de privéappdata;
    Landlock zou ze weigeren. De regel 'postgres' zelf staat in test_aio_access.py."""
    echt_build = aio.build_specs

    def build(env):
        specs = echt_build(env)
        for spec in specs:
            if spec.name == "postgres":
                spec.restricted_roots = None
        return specs

    monkeypatch.setattr(aio, "build_specs", build)


def _start_env(tmp_path: Path, bin_dir: Path, sock: Path) -> dict[str, str]:
    return {**_env(tmp_path), "MG_PG_BIN": str(bin_dir), "MG_PG_SOCKET_DIR": str(sock)}


def _kern_spec() -> aio.Spec:
    return aio.Spec("core", [sys.executable, "-c", "import time; time.sleep(60)"],
                    {"PATH": os.environ["PATH"]}, health="http://127.0.0.1:9/health", grace=0,
                    stop_rank=9)


@pytest.mark.parametrize("fout", ["rechten", "initdb"])
def test_kern_start_en_is_gezond_terwijl_postgres_faalt(cl, tmp_path, fout, zonder_landlock):
    env = _start_env(tmp_path, _nep_bin(tmp_path, 1), cl.socket_dir)
    if fout == "rechten":
        cl.secret("mg_encode").unlink()
    early = aio.Supervisor([], None, None)
    begin = time.monotonic()
    pg = aio.start_postgres(env, early)
    assert time.monotonic() - begin < 5  # geen wachtlus vóór de kern
    assert pg is not None and pg.proc is None and pg.next_start > time.monotonic() + 20
    assert pg.start_error.startswith("wacht op rechtenherstel: " if fout == "rechten"
                                     else "initdb mislukt")
    pogingen = []
    eerst = pg.before_start

    def tel(stop=None):
        pogingen.append(time.monotonic())
        return eerst(stop)

    pg.before_start = tel
    core = _kern_spec()
    sup = aio.Supervisor([pg, core], None, None, shutdown=threading.Event())
    lus = threading.Thread(target=sup.run, daemon=True)
    lus.start()
    try:
        deadline = time.monotonic() + 5
        while core.proc is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert core.proc is not None and core.proc.poll() is None
        assert pogingen == []  # run() start postgres niet opnieuw vóór de kern
        assert sup.snapshot()["healthy"]  # zonder token draait de kern op SQLite
        pg.next_start = time.monotonic()  # de 30 s zijn om: de bewaker probeert het opnieuw
        # de voorbereiding loopt in een eigen draad (lusblokherstel S5): wacht tot ze klaar is
        while (not pogingen or pg.preparing or pg.next_start < time.monotonic() + 20) \
                and time.monotonic() < deadline + 5:
            time.sleep(0.05)
        assert len(pogingen) == 1 and pg.proc is None and pg.next_start > time.monotonic() + 20
    finally:
        sup.shutdown.set()
        lus.join(15)


def test_stop_tijdens_het_wachten_op_postgres(cl, tmp_path, zonder_landlock):
    env = _start_env(tmp_path, _nep_bin(tmp_path, 0), cl.socket_dir)
    # initdb 'lukt' (nep): zonder PG_VERSION maakt prepare het cluster, de nep-postgres
    # antwoordt nooit
    cl.base.mkdir(parents=True, mode=0o700)
    cl.data.mkdir(mode=0o700)
    (cl.data / "PG_VERSION").write_text("18\n")
    early = aio.Supervisor([], None, None, stop_budget=5)
    threading.Timer(1.0, early.shutdown.set).start()
    begin = time.monotonic()
    pg = aio.start_postgres(env, early)
    assert time.monotonic() - begin < 5 and pg is not None and pg.proc is not None
    early.stop()
    assert pg.proc.poll() is not None


def test_ongezonde_postgres_zet_vastloperdetectie_en_gezondheid_niet_uit(tmp_path, monkeypatch):
    env = {"PATH": os.environ["PATH"]}
    pg = aio.Spec("postgres", [sys.executable, "-c", "import time; time.sleep(60)"], env,
                  check=lambda _t: False, grace=0, max_fails=6)
    core = _kern_spec()
    sup = aio.Supervisor([pg, core], None, None, max_fails=1)
    for spec in sup.specs:
        sup.start(spec)
    try:
        assert sup.snapshot()["healthy"]
        # een hangende kern wordt herstart, ook al is PostgreSQL ongezond (kern op SQLite)
        assert sup.check_health() == ["core"] and not core.waiting_db
        monkeypatch.setattr(aio, "core_uses_pg", lambda: True)  # vanaf S5 telt PG wel mee
        sup.start(core)
        assert not sup.snapshot()["healthy"]
    finally:
        sup.stop(budget=2)


def test_core_uses_pg_volgt_de_database_van_de_kern(monkeypatch):
    from mediaguard import db

    assert aio.core_uses_pg() is False
    monkeypatch.setattr(db, "Database", db.PgDatabase)
    assert aio.core_uses_pg() is True


def test_overdracht_van_de_vroege_postgres_aan_de_bewaker(echt, tmp_path, zonder_landlock):
    _psycopg()
    env = {**_env(tmp_path), "MG_PG_BIN": str(echt.bin), "MG_PG_SOCKET_DIR": str(echt.socket_dir)}
    early = aio.Supervisor([], None, None, stop_budget=20)
    pg = aio.start_postgres(env, early)
    try:
        assert pg is not None and pg.proc is not None, pg and pg.start_error
        assert _query(echt, "mg_hookguard", "SELECT 1") == [(1,)]  # rollen gezet
        specs = aio.specs_with_postgres(env, pg)
        assert specs[0] is pg and sum(s.name == "postgres" for s in specs) == 1
        assert all(s.name != "postgres" for s in aio.specs_with_postgres(env, None))
        pid = pg.proc.pid
        sup = aio.Supervisor([pg], None, None, shutdown=threading.Event(), stop_budget=20)
        lus = threading.Thread(target=sup.run, daemon=True)
        lus.start()
        time.sleep(1.5)
        assert pg.proc is not None and pg.proc.pid == pid  # geen tweede exemplaar
        sup.shutdown.set()
        lus.join(30)
        assert pg.proc is None or pg.proc.poll() is not None
    finally:
        early.stop()


def test_bootstrap_verscherpt_oude_geheimenmap_en_slaat_forksleutels_nooit_over(
        tmp_path, monkeypatch):
    monkeypatch.setenv("MG_UID", str(os.getuid()))
    monkeypatch.setenv("MG_GID", str(os.getgid()))
    secrets = tmp_path / "secrets"
    (secrets / "hookguard").mkdir(parents=True, mode=0o750)  # map uit 1.3.x
    os.chmod(secrets / "hookguard", 0o750)
    (secrets / "encode").write_text("geen map")  # passfile kan hier niet komen
    log = bootstrap.run(secrets, [], [])
    assert stat.S_IMODE((secrets / "hookguard").stat().st_mode) == 0o700
    assert any("PostgreSQL-wachtwoord voor mg_encode niet aangemaakt" in r for r in log)
    for inst in bootstrap.INSTANCES:
        assert (secrets / inst / "apikey").read_text().strip()
        assert (secrets / inst / "hookkey").read_text().strip()


def test_trage_voorbereiding_blokkeert_de_hoofdlus_niet():
    """Review S1 r2 (proef lusblok): een herstart met een trage before_start (initdb tot
    600 s) mag de hoofdlus niet vasthouden; een stop komt meteen door."""
    gestart = threading.Event()

    def traag(stop=None):
        gestart.set()
        (stop or threading.Event()).wait(12)
        raise RuntimeError("initdb mislukt (nep, traag)")

    pg = aio.Spec("postgres", ["true"], {"PATH": os.environ["PATH"]}, before_start=traag)
    pg.next_start = time.monotonic() + 0.2
    core = aio.Spec("core", [sys.executable, "-c", "import time; time.sleep(30)"],
                    {"PATH": os.environ["PATH"]}, grace=0)
    sup = aio.Supervisor([pg, core], None, None, shutdown=threading.Event(), stop_budget=3)
    lus = threading.Thread(target=sup.run, daemon=True)
    lus.start()
    try:
        assert gestart.wait(5)
        time.sleep(0.5)
        # de lus draait door terwijl de voorbereiding loopt: de kern leeft en wordt bewaakt
        assert core.proc is not None and core.proc.poll() is None
        begin = time.monotonic()
        sup.shutdown.set()
        lus.join(10)
        assert not lus.is_alive() and time.monotonic() - begin < 6
        assert pg.proc is None  # na de stop start PostgreSQL niet meer
    finally:
        sup.shutdown.set()
        lus.join(5)


def test_initdb_stopt_bij_een_stopverzoek(cl, tmp_path):
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "initdb").write_text("#!/bin/sh\nexec sleep 30\n")
    (bin_ / "initdb").chmod(0o755)
    traag = pgc.Cluster(cl.config, bin=bin_, socket_dir=cl.socket_dir)
    stop = threading.Event()
    threading.Timer(0.5, stop.set).start()
    begin = time.monotonic()
    with pytest.raises(pgc.ClusterError, match="gestopt"):
        traag.prepare(stop)
    assert time.monotonic() - begin < 5 and not traag.tmp.exists()

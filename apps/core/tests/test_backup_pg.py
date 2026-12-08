"""MG-140 S7a (ontwerp §5): back-up met pg_dump en hersteltest als job in een wegwerpcluster.

Twee soorten proeven:
- de app op de PostgreSQL-testserver (domein ``backup`` in pg_domeinen.txt): lijst, jobs,
  volle /work, wees-postmaster en het bestandswerk-slot;
- een eigen "live" cluster met de rollen van productie (pg/cluster.py) voor de WAL-meting,
  de schrijftijd van core en de bundel-rondreis met token (§3.5, N2).
Zonder PostgreSQL 18 overgeslagen, behalve met MG_PG_VERPLICHT=1 (CI).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import namedtuple
from pathlib import Path

import pytest
from test_bestandswerk_pg import HOUD_S, _houd_bestandswerk, tweede_proces  # noqa: F401
from test_pg_omzetting import _bin, maak_av1, maak_kern, zet_om

from mediaguard import bootstrap, jobs
from mediaguard.db import PgDatabase
from mediaguard.maintenance import api as maint
from mediaguard.maintenance import bundle, restore_trial
from mediaguard.pg import cluster as pgc
from mediaguard.pg import status

JOB = "backup.hersteltest"


def _op_pg(ctx) -> None:  # type: ignore[no-untyped-def]
    if getattr(ctx.db, "DIALECT", "") != "postgres":
        if os.environ.get("MG_PG_VERPLICHT") == "1":
            pytest.fail("PostgreSQL verplicht (MG_PG_VERPLICHT=1)")
        pytest.skip("geen PostgreSQL 18: de app draait op SQLite")


@pytest.fixture
def pg_ctx(ctx):  # type: ignore[no-untyped-def]
    _op_pg(ctx)
    restore_trial.na_stap = lambda _s: None
    yield ctx
    restore_trial.na_stap = lambda _s: None


def _draai_jobs(ctx) -> None:  # type: ignore[no-untyped-def]
    asyncio.run(jobs.JobRunner(ctx).run_until_idle(timeout=300))


def _rij(client, naam: str) -> dict:  # type: ignore[no-untyped-def]
    return next(r for r in client.get("/api/v1/backups").json() if r["name"] == naam)


def _werk(ctx) -> Path:  # type: ignore[no-untyped-def]
    return restore_trial.werkmap(ctx.settings.quarantine_dir)


# -- de app op de testserver ---------------------------------------------------------------------
def test_lijst_openen_start_geen_hersteltest_en_de_job_wel(pg_ctx, client, monkeypatch):
    ctx = pg_ctx
    oud = ctx.settings.backup_dir / "mediaguard-auto-20261101T041500Z.db"  # van vóór 1.4.0
    oud.parent.mkdir(parents=True, exist_ok=True)
    oud.write_bytes(b"SQLite format 3\x00oud")
    oud.with_suffix(".json").write_text(json.dumps({
        "file": oud.name, "kind": "auto", "created_at": "2026-11-01T04:15:00+00:00",
        "sha256": "0" * 64, "size": oud.stat().st_size, "integrity_ok": True}))
    tests, hashes = [], []
    echte_test, echte_hash = restore_trial.hersteltest, maint._sha256
    monkeypatch.setattr(restore_trial, "hersteltest",
                        lambda *a, **k: tests.append(a[0]) or echte_test(*a, **k))

    meta = client.post("/api/v1/backups").json()
    naam = meta["file"]
    assert naam.endswith(".dump") and meta["hersteltest"] is None
    assert meta["formaat"] == "pg_dump" and meta["database_size"] > 0
    assert meta["schema_versions"] and meta["tellingen"]["core.jobs"]["rijen"] >= 0
    assert not list(ctx.settings.backup_dir.glob("*.encode-*"))  # geen AV1-kopieën meer

    monkeypatch.setattr(maint, "_sha256", lambda p: hashes.append(p) or echte_hash(p))
    for _ in range(3):
        rij = _rij(client, naam)
        assert rij["verification"] == "bezig" and "wachtrij" in rij["verified_nl"]
    rij_oud = _rij(client, oud.name)
    assert rij_oud["label_nl"] == "Van vóór 1.4.0" and rij_oud["verification"] == "bezig"
    assert tests == [] and hashes == []  # de lijst leest alleen metadata
    assert not (ctx.services.get("backup_checks") or {}).get("busy")  # geen SQLite-proef
    rijen = ctx.db.fetch_all("SELECT status FROM jobs WHERE job_type=?", (JOB,))
    assert [r["status"] for r in rijen] == ["queued"]

    _draai_jobs(ctx)
    assert tests == [ctx.settings.backup_dir / naam]
    rij = _rij(client, naam)
    assert rij["verification"] == "ok" and rij["verified"] is True
    assert rij["hersteltest"]["sha256"] == meta["sha256"]
    assert oud.exists() and oud.with_suffix(".json").exists()  # oude back-up blijft staan
    assert not list(_werk(ctx).glob(restore_trial.TEST_PREFIX + "*"))

    # opnieuw testen: één knop, alleen een job
    r = client.post(f"/api/v1/backups/{naam}/hersteltest")
    assert r.status_code == 200, r.text
    assert _rij(client, naam)["verification"] == "bezig" and len(tests) == 1
    _draai_jobs(ctx)
    assert len(tests) == 2 and _rij(client, naam)["verification"] == "ok"
    assert client.post(f"/api/v1/backups/{oud.name}/hersteltest").status_code == 409


def test_twee_hersteltests_lopen_na_elkaar(pg_ctx):
    ctx = pg_ctx
    namen = [maint.create_backup(ctx, kind="manual")["file"]]
    time.sleep(1.1)  # andere tijdstempel in de naam
    namen.append(maint.create_backup(ctx, kind="manual")["file"])
    stappen: list[tuple[str, str]] = []

    def haak(stap: str) -> None:
        stappen.append((threading.current_thread().name, stap))
        time.sleep(0.3)
    restore_trial.na_stap = haak

    _draai_jobs(ctx)  # de runner mag er 4 tegelijk; dit type is exclusief
    assert [s for _, s in stappen] == ["gestart", "hersteld"] * 2
    stappen.clear()
    # ook buiten de runner (een tweede proces): het flock-slot houdt ze uit elkaar
    draden = [threading.Thread(target=maint.run_dump_check, args=(ctx, n), name=n)
              for n in namen]
    for d in draden:
        d.start()
    for d in draden:
        d.join(120)
    assert [s for _, s in stappen] == ["gestart", "hersteld"] * 2
    assert stappen[0][0] == stappen[1][0] and stappen[2][0] == stappen[3][0]
    for naam in namen:
        assert maint._meta(ctx.settings.backup_dir / naam)["hersteltest"]["ok"] is True


def test_volle_work_laat_alleen_de_test_mislukken(pg_ctx, client, monkeypatch):
    ctx = pg_ctx
    eerste = maint.create_backup(ctx, kind="auto")
    _draai_jobs(ctx)
    echte = shutil.disk_usage
    werk = _werk(ctx)
    vol = namedtuple("usage", "total used free")(10 << 30, 10 << 30, 1 << 20)
    monkeypatch.setattr(restore_trial.shutil, "disk_usage",
                        lambda p: vol if Path(p) == werk else echte(p))
    tweede = maint.create_backup(ctx, kind="auto")
    _draai_jobs(ctx)
    uitkomst = maint._meta(ctx.settings.backup_dir / tweede["file"])["hersteltest"]
    assert uitkomst["ok"] is False and "te weinig ruimte" in uitkomst["melding"]
    rij = _rij(client, tweede["file"])
    assert rij["verification"] == "mislukt" and "te weinig ruimte" in rij["verified_nl"]
    status_ = ctx.db.fetch_all("SELECT status FROM jobs WHERE job_type=? ORDER BY id", (JOB,))
    assert [r["status"] for r in status_] == ["succeeded", "succeeded"]  # job zelf faalt niet
    for meta in (eerste, tweede):  # back-ups heel, de eerste nog bewezen
        pad = ctx.settings.backup_dir / meta["file"]
        assert maint._sha256(pad) == meta["sha256"]
    assert maint.dump_ok(maint._meta(ctx.settings.backup_dir / eerste["file"])) is True
    ctx.state_set("na.volle.work", 1)  # live database schrijft gewoon door
    assert ctx.state_get("na.volle.work") == 1
    assert not list(werk.glob(restore_trial.TEST_PREFIX + "*"))


def test_twee_dumps_in_dezelfde_seconde_overschrijven_elkaar_niet(pg_ctx, monkeypatch):
    from datetime import UTC, datetime

    class Vast(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[no-untyped-def,override]
            return datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)

    monkeypatch.setattr(maint, "datetime", Vast)
    ctx = pg_ctx
    eerste = maint.create_backup(ctx, kind="auto")
    tweede = maint.create_backup(ctx, kind="auto")
    assert eerste["file"] != tweede["file"]
    for meta in (eerste, tweede):
        pad = ctx.settings.backup_dir / meta["file"]
        assert maint._sha256(pad) == meta["sha256"] == maint._meta(pad)["sha256"]


def test_dump_begint_niet_zonder_ruimte_naast_het_live_cluster(pg_ctx, monkeypatch):
    ctx = pg_ctx
    echte = shutil.disk_usage
    backups = ctx.settings.backup_dir
    backups.mkdir(parents=True, exist_ok=True)
    vol = namedtuple("usage", "total used free")(10 << 30, 10 << 30, 64 << 20)
    monkeypatch.setattr(restore_trial.shutil, "disk_usage",
                        lambda p: vol if Path(p) == backups else echte(p))
    with pytest.raises(maint.BackupError, match="te weinig vrije ruimte"):
        maint.create_backup(ctx, kind="manual")
    assert not list(backups.glob("mediaguard-*"))  # niets begonnen, ook geen .part
    assert not ctx.db.fetch_all("SELECT id FROM jobs WHERE job_type=?", (JOB,))


def test_onvolledige_bundels_drukken_de_laatste_complete_niet_weg(pg_ctx, monkeypatch):
    ctx = pg_ctx
    bundle.setup(ctx, "test")
    ctx.config.set("global", "", "backup.bundle_retention", 2, "t")
    goed = bundle.create(ctx)
    map_ = bundle.bundle_dir(ctx)
    echte = shutil.disk_usage
    werk = _werk(ctx)
    vol = namedtuple("usage", "total used free")(10 << 30, 10 << 30, 1 << 20)
    monkeypatch.setattr(restore_trial.shutil, "disk_usage",
                        lambda p: vol if Path(p) == werk else echte(p))
    for _ in range(3):  # /work blijft vol: elke nieuwe bundel is onvolledig
        time.sleep(1.1)  # bundelnaam op de seconde
        bundle.create(ctx)
    namen = sorted(p.name for p in map_.glob("mediaguard-bundel-*.mgbundle"))
    assert goed["file"] in namen, namen
    assert len(namen) == 3  # de nieuwste 2 plus de laatste complete
    assert [bundle._is_complete(map_ / n) for n in namen] == [True, False, False]


def _levend(pid: int) -> bool:
    """Een gestopte wees blijft in een container zonder init als zombie staan (CI): die telt
    als gestopt."""
    try:
        toestand = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return toestand != "Z" and pgc._postgres_alive(pid)


def test_wees_postmaster_na_harde_stop_wordt_opgeruimd(pg_ctx, tmp_path):
    ctx = pg_ctx
    meta = maint.create_backup(ctx, kind="manual")
    dump = ctx.settings.backup_dir / meta["file"]
    werk = _werk(ctx)
    script = (
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "from mediaguard.maintenance import restore_trial as rt\n"
        "rt.na_stap = lambda s: os.kill(os.getpid(), 9) if s == 'gestart' else None\n"
        "rt.hersteltest(Path(sys.argv[1]), json.loads(Path(sys.argv[2]).read_text()),"
        " Path(sys.argv[3]))\n")
    proc = subprocess.run([sys.executable, "-c", script, str(dump),  # noqa: S603
                           str(dump.with_suffix(".json")), str(werk)],
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == -signal.SIGKILL, proc.stderr
    [wees] = list(werk.glob(restore_trial.TEST_PREFIX + "*"))
    pidfile = wees / "data" / "postmaster.pid"
    pid = int(pidfile.read_text().split("\n", 1)[0])
    sock = restore_trial._socket_van(pidfile)
    assert _levend(pid) and sock is not None and sock.exists()

    assert restore_trial.ruim_op_bij_start(werk) == [wees.name]
    eind = time.monotonic() + 30
    while _levend(pid) and time.monotonic() < eind:
        time.sleep(0.2)
    assert not _levend(pid)
    assert not wees.exists() and not sock.exists()
    # en de volgende hersteltest loopt gewoon
    assert maint.run_dump_check(ctx, meta["file"])["ok"] is True


def test_wees_opruimen_laat_een_vreemd_postgres_proces_met_dat_pid_staan(tmp_path):
    """Pid-hergebruik na een harde stop: het pid uit postmaster.pid is nu een ander
    'postgres'-proces (bijv. een backend van het live cluster). Dat krijgt geen signaal."""
    nep = tmp_path / "bin" / "postgres"
    nep.parent.mkdir()
    nep.symlink_to(sys.executable)
    proc = subprocess.Popen([str(nep), "-c", "import time; time.sleep(120)"],  # noqa: S603
                            cwd=tmp_path)
    try:
        eind = time.monotonic() + 10
        while Path(f"/proc/{proc.pid}/comm").read_text().strip() != "postgres":
            assert time.monotonic() < eind
            time.sleep(0.05)
        root = tmp_path / "werk"
        data = root / (restore_trial.TEST_PREFIX + "oud") / "data"
        data.mkdir(parents=True)
        (data / "PG_VERSION").write_text("18\n")
        (data / "postmaster.pid").write_text(f"{proc.pid}\n{data}\n0\n5432\n\n")
        assert restore_trial.ruim_op_bij_start(root) == [restore_trial.TEST_PREFIX + "oud"]
        time.sleep(0.5)
        assert proc.poll() is None, "een vreemd proces kreeg een signaal"
        assert not data.parent.exists()
    finally:
        proc.kill()
        proc.wait(10)


@pytest.mark.parametrize("ingang", ["setup", "bundel", "opruimen", "terugzetten"])
def test_bestandswerk_wacht_op_het_startslot_van_een_ander_proces(  # type: ignore[no-untyped-def]
        pg_ctx, tweede_proces, client, ingang):  # noqa: F811
    """§2.8: de ingangen van onderhoud en bundel nemen het slot tussen processen (bundel:
    het inpakken en het publiceren, :func:`bundle._create`)."""
    ctx = pg_ctx
    if ingang == "bundel":
        bundle.setup(ctx, "test")
    if ingang == "terugzetten":
        naam = maint.create_backup(ctx, kind="manual")["file"]
    werk = {
        "setup": lambda: bundle.setup(ctx, "test"),
        "bundel": lambda: bundle.create(ctx),
        "opruimen": lambda: maint._prune_dumps(ctx),
        "terugzetten": lambda: client.post(f"/api/v1/backups/{naam}/restore",
                                           json={"confirm": naam}),
    }[ingang]
    log: list[tuple[str, float]] = []
    other = _houd_bestandswerk(tweede_proces, log, lambda: None, klaar=threading.Event())
    uit = werk()
    klaar = time.monotonic()
    other.join(30)
    eind = next(t for s, t in log if s == "eind")
    assert klaar >= eind, f"{ingang} liep tijdens het bestandswerk van een ander proces"
    if ingang == "terugzetten":
        assert uit.status_code == 409 and "alles-in-één" in uit.text  # S7b: geen bewaker


# -- eigen live cluster ---------------------------------------------------------------------------
def _pg_ctl(cl: pgc.Cluster, wat: str) -> None:
    argv = [str(cl.bin / "pg_ctl"), "-D", str(cl.data), "-w", "-t", "60"]
    if wat == "start":
        cl.prepare()
        # geen WAL van de omgeving tijdens de meting: geen autovacuum, geen standby-snapshots
        argv += ["-l", str(cl.config.parent / "log"), "-o",
                 "-c wal_level=minimal -c max_wal_senders=0 -c autovacuum=off", "start"]
    else:
        argv += ["-m", "fast", "stop"]
    subprocess.run(argv, check=True, capture_output=True)  # noqa: S603


def _vervolgmigraties(cl) -> None:  # type: ignore[no-untyped-def]
    """De omzetting zet alleen het basisschema; de vervolgbestanden (201_, 101_) past de dienst
    bij het starten toe, in productie als de eigen rol. Hier hetzelfde, zodat niets openstaat."""
    import psycopg

    from mediaguard.db import PG_MIGRATIONS_DIR

    enc_dir = PG_MIGRATIONS_DIR.parent / "encode"
    for rol, map_, tabel, kolommen in (
            ("mg_core", PG_MIGRATIONS_DIR, "core.schema_migrations", "version, applied_at"),
            ("mg_encode", enc_dir, "encode.schema_versie", "versie, naam, toegepast_op")):
        with psycopg.connect(cl.dsn(rol)) as conn:
            klaar = {str(r[0]) for r in conn.execute(
                f"SELECT {kolommen.split(',')[0]} FROM {tabel}")}  # noqa: S608
            for f in sorted(map_.glob("*.sql")):
                sleutel = f.stem if rol == "mg_core" else str(int(f.name[:3]))
                if sleutel in klaar:
                    continue
                conn.execute(f.read_text(encoding="utf-8"))
                waarden = (f.stem, "t") if rol == "mg_core" else (int(sleutel), f.name, "t")
                conn.execute(f"INSERT INTO {tabel}({kolommen}) VALUES "  # noqa: S608
                             f"({', '.join(['%s'] * len(waarden))})", waarden)


@pytest.fixture(scope="module")
def live():
    pg_bin = _bin()
    basis = Path(tempfile.mkdtemp(prefix="mgs7-"))  # kort pad: Unix-socket
    os.environ.setdefault("MG_UID", str(os.getuid()))
    os.environ.setdefault("MG_GID", str(os.getgid()))
    config = basis / "config"
    (config / "core").mkdir(parents=True)
    bootstrap.run(config / "secrets", [], [])
    cl = pgc.Cluster(config, bin=pg_bin, socket_dir=basis / "pg")
    _pg_ctl(cl, "start")
    try:
        cl.ensure_roles()
        maak_kern(config, "1.3.7")
        maak_av1(config)
        (basis / "omzet").mkdir()
        zet_om(cl, config, basis / "omzet")
        _vervolgmigraties(cl)
        assert status.beslis(config, cl).soort == "pg"
        yield cl
    finally:
        with contextlib.suppress(subprocess.CalledProcessError):
            _pg_ctl(cl, "stop")
        shutil.rmtree(basis, ignore_errors=True)


@pytest.fixture
def live_ctx(live, tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    from mediaguard import app as appmod
    from mediaguard import storage_forecast
    from mediaguard.app import create_app
    from mediaguard.config import load_settings

    monkeypatch.setattr(appmod, "Database", lambda path, **kw: PgDatabase(
        path, dsn=live.dsn("mg_core"), **kw))
    monkeypatch.delenv("MG_AIO_CONFIG", raising=False)
    monkeypatch.delenv("MG_SECRETS_DIR", raising=False)
    settings = load_settings(data_dir=live.config / "core", staging_dir=tmp_path / "staging",
                             quarantine_dir=tmp_path / "work" / "quarantine",
                             start_background=False, internal_token="test-internal-token")
    ctx = create_app(settings).state.ctx
    restore_trial.na_stap = lambda _s: None
    yield ctx
    restore_trial.na_stap = lambda _s: None
    asyncio.run(storage_forecast.shutdown(ctx))
    ctx.db.close()


def _lsn(cl: pgc.Cluster) -> str:
    with status.verbind(cl, "postgres") as conn:
        return conn.execute("SELECT pg_current_wal_lsn()::text").fetchone()[0]


def test_hersteltest_schrijft_niet_in_het_live_cluster_en_core_blijft_snel(live, live_ctx):
    from mediaguard.connector import backups as connector

    ctx = live_ctx
    meta = maint.create_backup(ctx, kind="manual")  # dump als mg_admin, job in de wachtrij
    assert set(meta["encode_schema_versions"]) and meta["tellingen"]["encode.functie"]
    voor = _lsn(live)
    uitkomst = maint.run_dump_check(ctx, meta["file"])
    assert uitkomst["ok"] is True, uitkomst
    assert _lsn(live) == voor  # geen WAL: de hersteltest raakt het live cluster niet

    def schrijf(tijden: list[float], i: int) -> None:
        begin = time.perf_counter()
        ctx.state_set("schrijfproef", i)
        tijden.append(time.perf_counter() - begin)
        time.sleep(0.02)

    basis: list[float] = []  # zelfde schrijfactie zonder hersteltest: de ruis van de machine
    for i in range(50):
        schrijf(basis, i)
    tijden: list[float] = []
    restore_trial.na_stap = lambda _s: time.sleep(1.0)
    draad = threading.Thread(target=maint.run_dump_check, args=(ctx, meta["file"]))
    draad.start()
    i = 0
    while draad.is_alive():
        schrijf(tijden, i)
        i += 1
    draad.join()
    tijden.sort()
    # < 100 ms; één uitschieter telt alleen mee als de machine zonder test niet even traag is
    assert len(tijden) >= 20 and tijden[int(len(tijden) * 0.95)] < 0.1, tijden[-5:]
    assert tijden[-1] < max(0.1, 2 * max(basis)), (tijden[-5:], max(basis))

    from datetime import UTC, datetime

    core, encoder = connector._local_databases(ctx, datetime.now(UTC))
    assert core.verified and core.sha256 == meta["sha256"]
    assert core.schema_versions == meta["schema_versions"]
    assert encoder.verified and encoder.databases[0].schema_versions == \
        meta["encode_schema_versions"]


def test_bundel_rondreis_en_daarna_blijft_het_cluster_bij_een_herstart(live, live_ctx,
                                                                         tmp_path):
    ctx = live_ctx
    code = bundle.setup(ctx, "test")["recovery_code"]
    made = bundle.create(ctx)
    assert made is not None and bundle.PG_DUMP in made["files"]
    pad = bundle.bundle_dir(ctx) / made["file"]
    sleutel = pad.parent / bundle.KEYFILE
    with pad.open("rb") as handle:
        assert bundle._read_header(handle)[0]["complete"] is True
    ctx.state_set("na.de.bundel", 1)
    oud_id = _meta_id(live)
    ctx.db.close()

    # 1. terug in dezelfde installatie: de huidige database blijft bewaard
    _pg_ctl(live, "stop")
    try:
        with pytest.raises(bundle.BundleError):  # verkeerde code: niets gewijzigd
            bundle.restore(pad, "AAAA-AAAA-AAAA-AAAA-AAAA-AAAA", sleutel, live.config)
        namen = bundle.restore(pad, code, sleutel, live.config)
        assert bundle.PG_DUMP in namen and "secrets/core/pg-admin" not in namen
    finally:
        _pg_ctl(live, "start")
    nieuw_id = _meta_id(live)
    assert nieuw_id != oud_id
    besluit = status.beslis(live.config, live)
    assert besluit.soort == "pg", besluit.reden
    hoofd, kopie = status.bestanden(live.config)
    assert status.lees_bestand(hoofd)["database_id"] == nieuw_id == \
        status.lees_bestand(kopie)["database_id"]
    with status.verbind(live, "postgres") as conn:
        assert conn.execute("SELECT count(*) FROM pg_database WHERE datname LIKE "
                            "'mediaguard_voor_%'").fetchone()[0] == 1
    with status.verbind(live) as conn:
        assert conn.execute("SELECT count(*) FROM core.system_state WHERE key = "
                            "'na.de.bundel'").fetchone()[0] == 0
    # herstart en N2 (één tokenbestand weg): het cluster blijft
    _pg_ctl(live, "stop")
    _pg_ctl(live, "start")
    hoofd.unlink()
    assert status.beslis(live.config, live).soort == "pg"
    assert status.lees_bestand(hoofd)["database_id"] == nieuw_id

    # 2. op een lege schijf: de CLI zet eerst een cluster op
    doel = Path(tempfile.mkdtemp(prefix="mgs7n-"))
    try:
        assert bundle.restore(pad, code, sleutel, doel)
        cl2 = pgc.Cluster(doel, bin=live.bin, socket_dir=doel / "pg")
        _pg_ctl(cl2, "start")
        try:
            besluit = status.beslis(doel, cl2)
            assert besluit.soort == "pg", besluit.reden
            assert _meta_id(cl2) not in (oud_id, nieuw_id)
            _pg_ctl(cl2, "stop")
            _pg_ctl(cl2, "start")
            assert status.beslis(doel, cl2).soort == "pg"
        finally:
            _pg_ctl(cl2, "stop")
    finally:
        shutil.rmtree(doel, ignore_errors=True)


def _meta_id(cl: pgc.Cluster) -> str:
    with status.verbind(cl) as conn:
        return status.lees_meta(conn)["database_id"]


KILL_SCRIPT = """
import os, subprocess, sys
from pathlib import Path
from mediaguard.maintenance import bundle
from mediaguard.pg import status
stap = sys.argv[5]
def dood(s):
    if s == stap:
        os.kill(os.getpid(), 9)
bundle.na_stap = dood
status.na_stap = dood
echt = subprocess.run
def run(argv, *a, **k):
    if stap == "pg_restore" and str(argv[0]).endswith("pg_restore") and "--list" not in argv:
        echt([*argv[:-1], "--section=pre-data", argv[-1]], *a, **k)  # half hersteld
        os.kill(os.getpid(), 9)
    return echt(argv, *a, **k)
subprocess.run = run
bundle.restore(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4]))
"""


def test_harde_stop_tijdens_bundelherstel_zet_nooit_opnieuw_om(live, live_ctx):
    """Kill op elke stap van het terugzetten: daarna nooit 'omzetten' uit de oude SQLite,
    nooit beide tokenbestanden weg, en ``mediaguard`` heeft de gegevens (oud of nieuw)."""
    ctx = live_ctx
    code = bundle.setup(ctx, "test")["recovery_code"]
    ctx.state_set("voor.de.kill", 1)
    made = bundle.create(ctx)
    assert made is not None
    pad = bundle.bundle_dir(ctx) / made["file"]
    sleutel = pad.parent / bundle.KEYFILE
    ctx.db.close()
    hoofd, kopie = status.bestanden(live.config)
    for stap in ("aangemaakt", "pg_restore", "hersteld", "pg_meta", "omgewisseld", "kopie"):
        _pg_ctl(live, "stop")
        proc = subprocess.run([sys.executable, "-c", KILL_SCRIPT, str(pad), code,  # noqa: S603
                               str(sleutel), str(live.config), stap],
                              capture_output=True, text=True, timeout=300)
        assert proc.returncode == -signal.SIGKILL, (stap, proc.stderr[-2000:])
        with contextlib.suppress(subprocess.CalledProcessError):
            _pg_ctl(live, "stop")  # de postmaster van de afgebroken CLI
        _pg_ctl(live, "start")
        besluit = status.beslis(live.config, live)
        assert besluit.soort in ("pg", "probleem"), (stap, besluit.soort, besluit.log)
        assert (status.lees_bestand(hoofd), status.lees_bestand(kopie)) != \
            ("ontbreekt", "ontbreekt"), stap
        with status.verbind(live) as conn:
            assert conn.execute("SELECT count(*) FROM core.system_state WHERE key = "
                                "'voor.de.kill'").fetchone()[0] == 1, stap
    # daarna loopt een volledig herstel gewoon door
    _pg_ctl(live, "stop")
    try:
        bundle.restore(pad, code, sleutel, live.config)
    finally:
        _pg_ctl(live, "start")
    assert status.beslis(live.config, live).soort == "pg"
    with status.verbind(live, "postgres") as conn:
        assert conn.execute("SELECT count(*) FROM pg_database WHERE datname LIKE "
                            "'mediaguard_herstel_%'").fetchone()[0] == 0

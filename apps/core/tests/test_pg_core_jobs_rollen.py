"""MG-143: core-jobs en periodieke lussen onder de echte, beperkte PostgreSQL-rol ``mg_core``.

De gewone PG-facadetests verbinden als superuser en zien daardoor geen rechtenfouten. Hier
draait core zoals in de AIO: een echt cluster (``Cluster.ensure_roles``), verbinding als
``mg_core`` (geen superuser). Elke PostgreSQL-fout van klasse 42 (rechten, onbekende functie,
syntaxis: SQLite-dialect) die door de facade gaat, wordt vastgelegd, ook als de aanroeper haar
afvangt; de proef eist dat er geen enkele is.
"""

from __future__ import annotations

import asyncio
import dataclasses
import importlib
import os
import subprocess
import tempfile
from pathlib import Path

import pytest
from test_arr_fakes import (
    FakeArr,
    b1ctx,  # noqa: F401
    make_episode,
    make_episode_file,
    make_movie,
    make_series,
    wire,
)
from test_pg_cluster import _bin, _psycopg, _secrets, _spec

from mediaguard import aio, jobs, taskwatch
from mediaguard import app as appmod
from mediaguard import db as dbmod
from mediaguard.pg import cluster as pgc
from mediaguard.pg.omzetting import secties

#: Alle periodieke lussen van core (inventaris: elke lus die ``taskwatch.ok`` meldt).
LUSSEN = [
    ("mediaguard.activity.manual_import", "_loop"),
    ("mediaguard.automation", "_loop"),
    ("mediaguard.delivery.api", "_loop"),
    ("mediaguard.downloads.failures", "_loop"),
    ("mediaguard.downloads.janitor", "_loop"),
    ("mediaguard.downloads.recovery", "_loop"),
    ("mediaguard.encoding.api", "_poll_loop"),
    ("mediaguard.encoding.autopilot", "_loop"),
    ("mediaguard.instances.service", "health_loop"),
    ("mediaguard.library.api", "_scheduler"),
    ("mediaguard.migration.aftercare", "_loop"),
    ("mediaguard.migration.autopilot", "_stale_loop"),
    ("mediaguard.monitor", "_loop"),
    ("mediaguard.notify.service", "loop"),
    ("mediaguard.optimization.continuous", "_loop"),
    ("mediaguard.provisioning.api", "_loop"),
    ("mediaguard.recovery.api", "_maintenance_loop"),
    ("mediaguard.recovery.api", "_heartbeat_loop"),
    ("mediaguard.routing.api", "_round"),
    ("mediaguard.seerr.api", "_loop"),
    ("mediaguard.storage_ledger", "_loop"),
    ("mediaguard.storage_typos", "_collections_loop"),
    ("mediaguard.updates", "_loop"),
    ("mediaguard.wanted.api", "_round"),
    ("mediaguard.mediaserver.api", "_round"),
]


@pytest.fixture(scope="module")
def productiecluster(tmp_path_factory):  # type: ignore[no-untyped-def]
    _psycopg()
    os.environ.setdefault("MG_UID", str(os.getuid()))
    os.environ.setdefault("MG_GID", str(os.getgid()))
    config = tmp_path_factory.mktemp("rook") / "config"
    _secrets(config)
    sock = Path(tempfile.mkdtemp(prefix="mgrk-"))  # kort pad: Unix-socket max ±100 tekens
    cluster = pgc.Cluster(config, bin=_bin(), socket_dir=sock / "pg")
    spec = _spec(cluster)
    sup = aio.Supervisor([spec], None, None, stop_budget=20)
    sup.start(spec)
    try:
        assert spec.proc is not None, spec.start_error
        assert sup.wait_check(spec, 60), list(spec.recent)
        cluster.ensure_roles()
        yield cluster
    finally:
        sup.stop()
        subprocess.run(["rm", "-rf", str(sock)], check=False)


@pytest.fixture(autouse=True)
def als_mg_core(productiecluster, monkeypatch):  # type: ignore[no-untyped-def]
    """Verse ``core``-schema per test; core verbindt als ``mg_core``. Geeft de lijst met
    vastgelegde PostgreSQL-fouten van klasse 42."""
    import psycopg

    with psycopg.connect(productiecluster.dsn("mg_admin"), autocommit=True) as admin:
        admin.execute("DROP SCHEMA IF EXISTS core CASCADE")
    productiecluster.ensure_roles()  # zet schema en rechten zoals bij elke containerstart
    # Basisschema zoals de omzetting het zet: als beheerder met SET ROLE mg_core (eigenaar
    # mg_core). mg_core zelf heeft geen CREATE op de database; de latere migraties draait
    # core hieronder wél zelf als mg_core.
    basis = secties(dbmod.PG_MIGRATIONS_DIR / "200_basis.sql")
    with psycopg.connect(productiecluster.dsn("mg_admin"), autocommit=True) as admin, \
            admin.transaction():
        admin.execute("SET LOCAL ROLE mg_core")
        for naam, tekst in basis.items():
            if naam != "schema":  # de schema bestaat al (ensure_roles)
                admin.execute(tekst)
        admin.execute("CREATE TABLE IF NOT EXISTS core.schema_migrations(version text PRIMARY "
                      "KEY, applied_at text NOT NULL)")
        admin.execute("INSERT INTO core.schema_migrations VALUES ('200_basis', '2026-01-01')")
    dsn = productiecluster.dsn("mg_core")
    monkeypatch.setattr(appmod, "Database",
                        lambda path, **kw: dbmod.PgDatabase(Path(path), dsn=dsn, **kw))
    fouten: list[str] = []
    echt = dbmod._map_error

    def vastleggen(exc):  # type: ignore[no-untyped-def]
        if str(getattr(exc, "sqlstate", "") or "").startswith("42"):
            fouten.append(f"{type(exc).__name__}: {exc}")
        return echt(exc)

    monkeypatch.setattr(dbmod, "_map_error", vastleggen)
    return fouten


def test_rol_is_geen_superuser(ctx):  # type: ignore[no-untyped-def]
    rij = ctx.db.fetch_one("SELECT current_user AS rol, "
                           "(SELECT rolsuper FROM pg_roles WHERE rolname=current_user) AS su")
    assert rij["rol"] == "mg_core" and not rij["su"]


def test_bibliotheeksync_onder_mg_core(b1ctx, als_mg_core):  # type: ignore[no-untyped-def]  # noqa: F811
    radarr = FakeArr("radarr")
    radarr.movies = {1: make_movie(1, "Proef", 603, has_file=True),
                     2: make_movie(2, "Zonder", 604)}
    wire(b1ctx, "radarr-films", radarr)
    sonarr = FakeArr("sonarr")
    sonarr.add_series(make_series(1, "Reeks", 4242), [make_episode(1, 1, 1, 1, has_file=True,
                                                                   file_id=101)],
                      [make_episode_file(101, 1, 1)])
    wire(b1ctx, "sonarr-series", sonarr)
    ids = [jobs.enqueue(b1ctx.db, "library.sync", {"full": True}, instance_id=iid)
           for iid in ("radarr-films", "sonarr-series")]
    for _ in range(2):  # tweede ronde: de sessietabel bestaat al (idempotent)
        asyncio.run(jobs.JobRunner(b1ctx).run_until_idle(timeout=60))
        rijen = b1ctx.db.fetch_all("SELECT status,error FROM jobs WHERE id IN (?,?)", ids)
        assert [r["status"] for r in rijen] == ["succeeded"] * 2, [r["error"] for r in rijen]
        ids = [jobs.enqueue(b1ctx.db, "library.sync", {"full": True}, instance_id=iid)
               for iid in ("radarr-films", "sonarr-series")]
    assert b1ctx.db.fetch_one("SELECT count(*) AS n FROM lib_files WHERE instance_id="
                              "'radarr-films'")["n"] == 1
    assert als_mg_core == []


def test_wachtende_job_wordt_herpland_met_greatest(ctx, als_mg_core, monkeypatch):  # type: ignore[no-untyped-def]
    async def wacht(_jc):  # type: ignore[no-untyped-def]
        raise jobs.Waiting("bibliotheek bezet", delay_seconds=60)

    monkeypatch.setitem(jobs.HANDLERS, "proef.wacht", wacht)
    job_id = jobs.enqueue(ctx.db, "proef.wacht", max_attempts=3)
    asyncio.run(jobs.JobRunner(ctx).run_until_idle(timeout=30))
    rij = ctx.db.fetch_one("SELECT status,attempts,error FROM jobs WHERE id=?", (job_id,))
    assert (rij["status"], rij["attempts"]) == ("retry_scheduled", 0), dict(rij)
    assert als_mg_core == []


def test_elke_jobhandler_eenmaal_onder_mg_core(b1ctx, als_mg_core, monkeypatch):  # type: ignore[no-untyped-def]  # noqa: F811
    """Inventaris: alle geregistreerde jobtypes, één keer met lege payload, in het proces dat
    ze in de AIO uitvoert (core of recovery; beide verbinden als mg_core). Inhoudelijke fouten
    (ontbrekende payload, geen Arr) mogen; SQL-rechten- of dialectfouten niet."""
    typen = sorted(t for t in jobs.HANDLERS if not t.startswith("proef."))
    assert {"library.sync", "backfill.run", "quarantine.purge"} <= set(typen)
    for job_type in typen:
        rol = "core" if jobs.allowed_for_role(job_type, "core") else "recovery"
        monkeypatch.setattr(b1ctx, "settings", dataclasses.replace(b1ctx.settings, role=rol))
        jobs.enqueue(b1ctx.db, job_type, {}, instance_id="radarr-films", max_attempts=1)
        asyncio.run(jobs.JobRunner(b1ctx).run_until_idle(timeout=60))
    open_ = b1ctx.db.fetch_all("SELECT job_type,status FROM jobs WHERE status IN "
                               "('queued','running')")
    assert [dict(r) for r in open_] == []
    assert als_mg_core == []


class _Klaar(BaseException):
    """Stopt een lus na één volledige ronde (geen Exception: lussen vangen die af)."""


def test_elke_periodieke_lus_een_ronde_onder_mg_core(b1ctx, als_mg_core, monkeypatch):  # type: ignore[no-untyped-def]  # noqa: F811
    echte_sleep = asyncio.sleep
    tel = {"n": 0}

    async def sleep(_s, *a, **k):  # type: ignore[no-untyped-def]
        tel["n"] += 1
        if tel["n"] > 2:  # aanloopwacht + één ronde werk + de wacht erna
            raise _Klaar
        await echte_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    gemeld: list[str] = []
    echt_ok = taskwatch.ok

    def ok(ctx, naam, *a, **k):  # type: ignore[no-untyped-def]
        gemeld.append(naam)
        return echt_ok(ctx, naam, *a, **k)

    monkeypatch.setattr(taskwatch, "ok", ok)
    for module, naam in LUSSEN:
        lus = getattr(importlib.import_module(module), naam)
        tel["n"] = 0
        voor = len(gemeld)
        args = (b1ctx, 0) if naam == "_round" and module.endswith("mediaserver.api") else (b1ctx,)

        async def een(lus=lus, args=args):  # type: ignore[no-untyped-def]
            resultaat = lus(*args)
            if asyncio.iscoroutine(resultaat):
                await asyncio.wait_for(resultaat, 20)

        try:
            asyncio.run(een())
        except _Klaar:
            pass
        except TimeoutError:
            # Lussen die op een event wachten (notify): de ronde moet wel af zijn.
            assert len(gemeld) > voor, f"{module}.{naam} kwam niet rond"
    assert als_mg_core == []


def test_encoder_spoelpoort_sql_onder_mg_encode(productiecluster):  # type: ignore[no-untyped-def]
    """De SQL van de nieuwe encoder-hercontrole (verify-staged / start) als ``mg_encode`` op het
    echte encode-schema (zonder FK's: alleen rechten en dialect worden hier beproefd)."""
    import psycopg

    from mediaguard.pg.omzetting import MIGRATIES_PG

    enc = secties(MIGRATIES_PG / "encode" / "100_basis.sql")
    with psycopg.connect(productiecluster.dsn("mg_admin"), autocommit=True) as admin:
        admin.execute("DROP SCHEMA IF EXISTS encode CASCADE")
    productiecluster.ensure_roles()
    with psycopg.connect(productiecluster.dsn("mg_encode"), autocommit=True) as conn:
        assert conn.execute("SELECT rolsuper FROM pg_roles WHERE rolname=current_user"
                            ).fetchone() == (False,)
        conn.execute("SET search_path TO encode")
        conn.execute(enc["tabellen"])
        conn.execute("INSERT INTO job(besluit_id,bestand_id,baan,status,mg_verificatie) "
                     "VALUES (1,1,'cpu','wacht_op_commit','{}')")
        conn.execute("INSERT INTO verificatie(job_id,geslaagd,toelichting) VALUES (1,1,NULL)")
        assert conn.execute("SELECT * FROM job WHERE id=%s AND status=%s",
                            (1, "wacht_op_commit")).fetchone()
        conn.execute("UPDATE job SET mg_verificatie=%s WHERE id=%s", ('{"passed": false}', 1))
        conn.execute("UPDATE verificatie SET toelichting=COALESCE(toelichting,'') || %s "
                     "WHERE job_id=%s", ("; Spoelcontrole afgekeurd", 1))
        assert conn.execute("UPDATE job SET status=%s,mg_afgehandeld_op=%s,fout=%s WHERE id=%s "
                            "AND status=%s", ("geweigerd", "nu", "x", 1, "wacht_op_commit")
                            ).rowcount == 1
        conn.execute("INSERT INTO auditlog(soort,onderwerp,oud,nieuw,tijd) VALUES "
                     "('mediaguard',%s,%s,%s,%s)", ("job 1", "wacht_op_commit", "geweigerd", "nu"))
        assert conn.execute("SELECT toelichting FROM verificatie").fetchone() == (
            "; Spoelcontrole afgekeurd",)  # K4: NULL-toelichting gaat niet verloren

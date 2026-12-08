"""MG-140 S7b (ontwerp §5.1, §3.5): terugzetten en pre-update op PostgreSQL.

Testbewijs uit de rij S7b:
- terugzetten van een dump → de oude database blijft aanwezig (``mediaguard_voor_<tijd>``);
- mislukte PG-migratie → rollback, de database blijft op het oude schema; daarvoor een dump;
- oude ``.db`` terugzetten (via de omzetter) → de kern gelijk aan de back-up, AV1 die van nu;
- een kill op elke stap → nooit 'omzetten', nooit gewiste tokens, de gegevens heel;
- de restore-CLI weigert naast een draaiende app (nooit postmaster.pid wissen).
Eigen "live" cluster met de rollen van productie; zonder PostgreSQL 18 overgeslagen, behalve
met MG_PG_VERPLICHT=1 (CI).
"""
# ruff: noqa: F811 - de gedeelde fixtures (live, pg_ctx) als parameters

from __future__ import annotations

import contextlib
import errno
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from test_backup_pg import _vervolgmigraties, live, pg_ctx  # noqa: F401 - gedeelde fixtures
from test_pg_omzetting import ENCODER_MIGRATIES

from mediaguard import db as dbmod
from mediaguard import schema
from mediaguard.db import PgDatabase
from mediaguard.maintenance import api as maint
from mediaguard.maintenance import bundle, preupdate, restore_trial
from mediaguard.pg import cluster as pgc
from mediaguard.pg import status


def _q(cl, sql: str, *args, db: str | None = None):  # type: ignore[no-untyped-def]
    with status.verbind(cl, db) as conn:
        cur = conn.execute(sql, args or None)
        return cur.fetchall() if cur.description else None


def _zet(cl, key: str) -> None:  # type: ignore[no-untyped-def]
    _q(cl, "INSERT INTO core.system_state(key, value_json, updated_at) VALUES (%s, '1', 'nu') "
       "ON CONFLICT (key) DO NOTHING", key)


def _heeft(cl, key: str, db: str | None = None) -> bool:  # type: ignore[no-untyped-def]
    return bool(_q(cl, "SELECT count(*) FROM core.system_state WHERE key = %s", key,
                   db=db)[0][0])


@pytest.fixture(autouse=True)
def _vervolg_toegepast(live):  # type: ignore[no-untyped-def]
    """Een terugzetting geeft het basisschema terug; elke proef start met alles toegepast."""
    _vervolgmigraties(live)


def _databases(cl, patroon: str) -> list[str]:  # type: ignore[no-untyped-def]
    return [r[0] for r in _q(cl, "SELECT datname FROM pg_database WHERE datname LIKE %s "
                             "ORDER BY 1", patroon, db="postgres")]


def _dump(cl, config: Path) -> Path:  # type: ignore[no-untyped-def]
    """Een dump zoals de app hem maakt (metadata met tellingen en versies)."""
    folder = config / "core" / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    doel = folder / f"mediaguard-manual-{time.strftime('%Y%m%dT%H%M%SZ')}-{os.getpid()}.dump"
    made = restore_trial.maak_dump(cl.dsn(pgc.ADMIN), doel)
    doel.with_suffix(".json").write_text(json.dumps({
        "file": doel.name, "kind": "manual", "sha256": preupdate._sha256(doel), **made}))
    return doel


def _eerste_start(cl) -> None:  # type: ignore[no-untyped-def]
    """Zoals de eerste start van deze versie na de omzetting (die alleen 200_basis toepast):
    de vervolgmigraties (201_interleave_hercontrole, ...) toegepast, niets meer open."""
    appdb = PgDatabase(cl.config / "core" / "mediaguard.db", dsn=cl.dsn("mg_core"))
    try:
        appdb.initialize()
    finally:
        appdb.close()
    assert preupdate.pg_migraties_open(cl) == []


def _verzoek_ouder(config: Path) -> None:
    pad = config / "core" / preupdate.PG_STAGE
    info = json.loads(pad.read_text())
    info["requested_at"] = "2020-01-01T00:00:00+00:00"
    pad.write_text(json.dumps(info))


# -- dump terugzetten ---------------------------------------------------------------------------
def test_dump_terugzetten_via_andere_database_bewaart_de_oude(live, tmp_path):
    config = live.config
    _zet(live, "voor.de.dump")
    dump = _dump(live, config)
    _zet(live, "na.de.dump")
    id_voor = _q(live, "SELECT database_id::text FROM core.pg_meta")[0][0]

    preupdate.stage_pg(config / "core", dump, actor="test")
    regels = preupdate.apply_staged_pg(config, live, tmp_path, ENCODER_MIGRATIES)
    assert "is teruggezet" in regels[0], regels

    assert _heeft(live, "voor.de.dump") and not _heeft(live, "na.de.dump")
    oud = _databases(live, "mediaguard_voor_%")
    assert oud and _heeft(live, "na.de.dump", db=oud[-1])  # de oude database is aanwezig
    assert _databases(live, "mediaguard_herstel_%") == []
    nieuw_id = _q(live, "SELECT database_id::text FROM core.pg_meta")[0][0]
    assert nieuw_id != id_voor
    assert status.beslis(config, live).soort == "pg"
    assert not (config / "core" / preupdate.PG_STAGE).exists()
    assert not config.joinpath(*bundle.HERSTEL_JOURNAAL).exists()
    uitkomst = preupdate.take_result(config / "core")
    assert uitkomst and uitkomst["ok"] and uitkomst["previous"] == oud[-1]


def test_mislukte_controle_raakt_de_live_database_niet(live, tmp_path):
    config = live.config
    dump = _dump(live, config)
    meta = json.loads(dump.with_suffix(".json").read_text())
    meta["tellingen"]["core.system_state"]["rijen"] += 5  # klopt niet meer
    dump.with_suffix(".json").write_text(json.dumps(meta))
    _zet(live, "blijft.staan")
    id_voor = _q(live, "SELECT database_id::text FROM core.pg_meta")[0][0]
    hoofd, kopie = status.bestanden(config)
    tokens = (hoofd.read_bytes(), kopie.read_bytes())

    preupdate.stage_pg(config / "core", dump, actor="test")
    regels = preupdate.apply_staged_pg(config, live, tmp_path, ENCODER_MIGRATIES)
    assert "mislukt" in regels[0] and "ongewijzigd" in regels[0], regels
    assert _heeft(live, "blijft.staan")
    assert _q(live, "SELECT database_id::text FROM core.pg_meta")[0][0] == id_voor
    assert (hoofd.read_bytes(), kopie.read_bytes()) == tokens
    assert _databases(live, "mediaguard_herstel_%") == []
    assert not (config / "core" / preupdate.PG_STAGE).exists()
    uitkomst = preupdate.take_result(config / "core")
    assert uitkomst and not uitkomst["ok"] and "klopt niet" in uitkomst["error"]
    # te oud of gewijzigd: niets terugzetten
    preupdate.stage_pg(config / "core", dump, actor="test")
    _verzoek_ouder(config)
    assert "24 uur" in preupdate.apply_staged_pg(config, live, tmp_path, ENCODER_MIGRATIES)[0]
    preupdate.stage_pg(config / "core", dump, actor="test")
    with dump.open("ab") as handle:
        handle.write(b"x")
    assert "gewijzigd" in preupdate.apply_staged_pg(config, live, tmp_path, ENCODER_MIGRATIES)[0]
    assert _heeft(live, "blijft.staan")


KILL_SCRIPT = """
import os, subprocess, sys
from pathlib import Path
from mediaguard.maintenance import bundle, preupdate
from mediaguard.pg import cluster as pgc, status
config, pgbin, sock, werk, migr, stap = sys.argv[1:7]
def dood(s):
    if s == stap:
        os.kill(os.getpid(), 9)
bundle.na_stap = dood
if os.environ.get("MG_TEST_TIJDLABEL"):  # S7d: herhaalpoging binnen dezelfde seconde
    status.tijdlabel = lambda *_a: os.environ["MG_TEST_TIJDLABEL"]
if not stap.startswith("omzet-"):
    status.na_stap = dood
echt = subprocess.run
def run(argv, *a, **k):
    if stap == "pg_restore" and str(argv[0]).endswith("pg_restore"):
        echt([*argv[:-1], "--section=pre-data", argv[-1]], *a, **k)  # half hersteld
        os.kill(os.getpid(), 9)
    return echt(argv, *a, **k)
subprocess.run = run
cl = pgc.Cluster(Path(config), Path(pgbin), Path(sock))
print(preupdate.apply_staged_pg(Path(config), cl, Path(werk), Path(migr)))
"""


def _kill_en_controleer(cl, stap: str, werk: Path) -> None:  # type: ignore[no-untyped-def]
    proc = subprocess.run([sys.executable, "-c", KILL_SCRIPT, str(cl.config), str(cl.bin),  # noqa: S603
                           str(cl.socket_dir), str(werk), str(ENCODER_MIGRATIES), stap],
                          capture_output=True, text=True, timeout=600)
    assert proc.returncode == -signal.SIGKILL, (stap, proc.stdout[-2000:], proc.stderr[-2000:])
    hoofd, kopie = status.bestanden(cl.config)
    assert (status.lees_bestand(hoofd), status.lees_bestand(kopie)) != \
        ("ontbreekt", "ontbreekt"), stap
    # het verzoek blijft staan: de volgende start probeert opnieuw
    assert (cl.config / "core" / preupdate.PG_STAGE).exists(), stap
    # wat de bewaker bij de start doet: afronden of opruimen, dan de toestandsmachine
    bundle.herstel_afronden(cl, cl.config)
    besluit = status.beslis(cl.config, cl)
    assert besluit.soort == "pg", (stap, besluit.soort, besluit.reden, besluit.log)
    assert _databases(cl, "mediaguard_herstel_%") == [], stap
    assert not cl.config.joinpath(*bundle.HERSTEL_JOURNAAL).exists(), stap


@pytest.mark.parametrize("stap", ["aangemaakt", "pg_restore", "hersteld", "pg_meta",
                                  "omgewisseld", "kopie", "hoofdbestand"])
def test_kill_op_elke_stap_van_de_dump_terugzetting(live, tmp_path, stap):
    config = live.config
    _zet(live, "voor.de.kill")
    dump = _dump(live, config)
    _zet(live, "na.de.dump")
    id_voor = _q(live, "SELECT database_id::text FROM core.pg_meta")[0][0]
    preupdate.stage_pg(config / "core", dump, actor="test")

    _kill_en_controleer(live, stap, tmp_path)
    assert _heeft(live, "voor.de.kill"), stap  # voortgang in oud en nieuw
    na_omwisselen = stap in ("omgewisseld", "kopie", "hoofdbestand")
    assert _heeft(live, "na.de.dump") is not na_omwisselen, stap
    assert (_q(live, "SELECT database_id::text FROM core.pg_meta")[0][0] == id_voor) \
        is not na_omwisselen, stap
    # de volgende start: het verzoek loopt gewoon (opnieuw) door
    regels = preupdate.apply_staged_pg(config, live, tmp_path, ENCODER_MIGRATIES)
    assert "is teruggezet" in regels[0], regels
    assert not _heeft(live, "na.de.dump") and status.beslis(config, live).soort == "pg"


def test_herhaalpoging_binnen_dezelfde_seconde_na_kill_botst_niet(live, tmp_path, monkeypatch):
    """S7d (blokkerend): een harde stop direct na het omwisselen en de volgende poging binnen
    dezelfde seconde: de bewaarde naam is uniek (geen DuplicateDatabase), beide pogingen
    slagen, en een bewaarde database met een naam in het oude formaat blijft herkend."""
    config = live.config
    seconde = "20000101-000000"  # vóór de echte namen: andere tests nemen de nieuwste ([-1])
    monkeypatch.setattr(status, "tijdlabel", lambda *_a: seconde)
    monkeypatch.setenv("MG_TEST_TIJDLABEL", seconde)
    _zet(live, "voor.de.kill.s7d")
    dump = _dump(live, config)
    _zet(live, "na.de.dump.s7d")
    voor = set(_databases(live, "mediaguard_voor_%"))
    preupdate.stage_pg(config / "core", dump, actor="test")
    _kill_en_controleer(live, "omgewisseld", tmp_path)
    regels = preupdate.apply_staged_pg(config, live, tmp_path, ENCODER_MIGRATIES)
    assert "is teruggezet" in regels[0], regels
    preupdate.stage_pg(config / "core", dump, actor="test")  # en nog eens, zelfde seconde
    regels = preupdate.apply_staged_pg(config, live, tmp_path, ENCODER_MIGRATIES)
    assert "is teruggezet" in regels[0], regels
    nieuw = sorted(set(_databases(live, "mediaguard_voor_%")) - voor)
    # de gekilde poging, de herhaling en de tweede terugzetting: drie unieke namen
    assert len(nieuw) == 3 and all(n.startswith("mediaguard_voor_20000101_000000_")
                                   for n in nieuw), nieuw
    assert any(_heeft(live, "na.de.dump.s7d", db=n) for n in nieuw)  # stand van vóór de kill
    assert _heeft(live, "voor.de.kill.s7d") and not _heeft(live, "na.de.dump.s7d")
    assert status.beslis(config, live).soort == "pg"
    # oude namen (zonder toevoeging) sorteren vóór de nieuwe en blijven herkend
    oud_formaat = "mediaguard_voor_20000101_000000"
    _q(live, f'ALTER DATABASE "{nieuw[0]}" RENAME TO "{oud_formaat}"', db="postgres")
    assert sorted([oud_formaat, nieuw[1]]) == [oud_formaat, nieuw[1]]
    id_oud = _q(live, "SELECT database_id::text FROM core.pg_meta", db=oud_formaat)[0][0]
    assert status._bewaarde_met_id(live, id_oud) == oud_formaat


def test_db_label_uniek_en_oplopend_binnen_een_seconde(monkeypatch):
    monkeypatch.setattr(status, "tijdlabel", lambda *_a: "20261205-101010")
    labels = [status.db_label() for _ in range(3)]
    time.sleep(0.002)
    labels.append(status.db_label())
    assert all(lab.startswith("20261205_101010_") and len(lab) == 22 for lab in labels), labels
    assert labels[-1] != labels[0]  # 2 ms later, zelfde (bevroren) seconde


def test_kill_na_omwisselen_met_gewijzigde_sqlite_wordt_probleem_nooit_omzetten(live, tmp_path):
    config = live.config
    _zet(live, "voor.de.kill")
    preupdate.stage_pg(config / "core", _dump(live, config), actor="test")
    proc = subprocess.run([sys.executable, "-c", KILL_SCRIPT, str(config), str(live.bin),  # noqa: S603
                           str(live.socket_dir), str(tmp_path), str(ENCODER_MIGRATIES),
                           "omgewisseld"], capture_output=True, text=True, timeout=600)
    assert proc.returncode == -signal.SIGKILL, proc.stderr[-2000:]
    with (config / "core" / "mediaguard.db").open("ab") as handle:  # SQLite-bron gewijzigd
        handle.write(b"\0")
    try:
        regels = bundle.herstel_afronden(live, config)
        assert "gewijzigd" in regels[0], regels
        besluit = status.beslis(config, live)
        assert besluit.soort == "probleem", (besluit.soort, besluit.log)
        hoofd, kopie = status.bestanden(config)
        assert (status.lees_bestand(hoofd), status.lees_bestand(kopie)) != \
            ("ontbreekt", "ontbreekt")
        assert _heeft(live, "voor.de.kill")
    finally:
        with (config / "core" / "mediaguard.db").open("r+b") as handle:
            handle.truncate(handle.seek(0, 2) - 1)
    # met de oorspronkelijke bron: de volgende poging herstelt het token
    preupdate.apply_staged_pg(config, live, tmp_path, ENCODER_MIGRATIES)
    assert status.beslis(config, live).soort == "pg"


def _bewaker_env(cl, werk: Path) -> dict[str, str]:  # type: ignore[no-untyped-def]
    return {"MG_AIO_WORK": str(werk), "MG_AIO_CONFIG": str(cl.config),
            "MG_PG_BIN": str(cl.bin), "MG_PG_SOCKET_DIR": str(cl.socket_dir)}


def test_falende_uitkomst_laat_het_verzoek_nooit_staan(live, tmp_path, monkeypatch):
    """R2 (blokkerend): na een omwisseling mag het verzoek nooit blijven staan, ook niet als
    het schrijven van de uitkomst faalt; anders zet de volgende start dezelfde back-up opnieuw
    terug over de nieuwe voortgang."""
    config = live.config
    preupdate.stage_pg(config / "core", _dump(live, config), actor="test")

    def vol(*_a, **_k):  # type: ignore[no-untyped-def]
        raise OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(preupdate, "_write_result", vol)
    regels = preupdate.apply_staged_pg(config, live, tmp_path, ENCODER_MIGRATIES)
    assert "is teruggezet" in regels[0], regels
    assert not (config / "core" / preupdate.PG_STAGE).exists()
    _zet(live, "voortgang.na.terugzetten")
    assert preupdate.apply_staged_pg(config, live, tmp_path, ENCODER_MIGRATIES) == []
    assert _heeft(live, "voortgang.na.terugzetten")


def test_fout_na_omwisselen_is_nooit_ongewijzigd_en_houdt_diensten_tegen(live, tmp_path,
                                                                        monkeypatch):
    """R2: ENOSPC bij het token na het omwisselen: eerlijke melding, verzoek weg, journaal
    blijft; de bewaker start geen diensten tot afronden + beslis 'pg' geven."""
    from mediaguard import aio

    config = live.config
    preupdate.stage_pg(config / "core", _dump(live, config), actor="test")
    _zet(live, "na.de.dump.enospc")
    echt = status.schrijf_bestand

    def vol(*_a, **_k):  # type: ignore[no-untyped-def]
        raise OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(status, "schrijf_bestand", vol)
    regels = preupdate.apply_staged_pg(config, live, tmp_path, ENCODER_MIGRATIES)
    assert "afronden volgt" in regels[0] and "ongewijzigd" not in regels[0], regels
    assert regels[0].count(" maar ") == 1, regels  # S7c: geen dubbel "maar"
    assert not _heeft(live, "na.de.dump.enospc")  # de stand is die van de back-up
    assert not (config / "core" / preupdate.PG_STAGE).exists()
    assert config.joinpath(*bundle.HERSTEL_JOURNAAL).exists()
    assert status.beslis(config, live).soort != "pg"

    getoond: list[str] = []
    stop = threading.Event()
    monkeypatch.setattr(stop, "wait", lambda _t: True)
    env = _bewaker_env(live, tmp_path)
    assert aio._na_terugzetten_pg(env, config, stop, getoond.append) is False
    assert getoond and "diensten starten niet" in getoond[0]
    monkeypatch.setattr(status, "schrijf_bestand", echt)
    assert aio._na_terugzetten_pg(env, config, threading.Event(), getoond.append) is True
    assert status.beslis(config, live).soort == "pg"
    assert not config.joinpath(*bundle.HERSTEL_JOURNAAL).exists()


# -- oude .db via de omzetter ---------------------------------------------------------------------
def _db_backup(config: Path) -> Path:
    """De 1.3-database van de fixture als gewone back-up van vóór 1.4.0."""
    doel = config / "core" / "backups" / f"mediaguard-auto-20261101T0415{os.getpid() % 60:02d}Z.db"
    doel.parent.mkdir(parents=True, exist_ok=True)
    if not doel.exists():
        shutil.copyfile(config / "core" / "mediaguard.db", doel)
    return doel


def _kern_tellingen(cl, db: str | None = None) -> dict[str, int]:  # type: ignore[no-untyped-def]
    uit = {}
    for (tabel,) in _q(cl, "SELECT format('%I.%I', schemaname, tablename) FROM pg_tables "
                       "WHERE schemaname = 'core' AND tablename NOT IN ('pg_meta', "
                       "'pg_omzetting', 'system_state') ORDER BY 1", db=db):
        uit[tabel] = _q(cl, f"SELECT count(*) FROM {tabel}", db=db)[0][0]  # noqa: S608
    return uit


def _encode(cl) -> str:  # type: ignore[no-untyped-def]
    with status.verbind(cl) as conn:
        restore_trial._sessie(conn)
        return json.dumps({k: v for k, v in restore_trial._afdruk(conn).items()
                           if k.startswith("encode.")}, sort_keys=True)


def test_oude_db_terugzetten_via_de_omzetter(live, tmp_path):
    config = live.config
    backup = _db_backup(config)
    kern = _kern_tellingen(live)  # de live kern kwam uit dezelfde .db (fixture)
    _zet(live, "na.de.db-backup")
    _q(live, "INSERT INTO encode.instelling(id, server_naam) VALUES (1, 'live-na-backup') "
       "ON CONFLICT (id) DO UPDATE SET server_naam = 'live-na-backup'")
    encode_nu = _encode(live)

    preupdate.stage_pg(config / "core", backup, actor="test")
    regels = preupdate.apply_staged_pg(config, live, tmp_path, ENCODER_MIGRATIES)
    assert "is teruggezet" in regels[0], regels
    # de omzetting geeft het basisschema; de kern past 201_ bij het starten toe
    with contextlib.closing(PgDatabase(config / "core" / "mediaguard.db",
                                       dsn=live.dsn("mg_core"))) as appdb:
        appdb.initialize()
    assert _kern_tellingen(live) == kern  # de kern is die van de back-up
    assert not _heeft(live, "na.de.db-backup")
    assert _encode(live) == encode_nu  # de AV1-gegevens zijn die van nu
    assert _q(live, "SELECT server_naam FROM encode.instelling")[0][0] == "live-na-backup"
    assert status.beslis(config, live).soort == "pg"
    oud = _databases(live, "mediaguard_voor_%")
    assert oud and _heeft(live, "na.de.db-backup", db=oud[-1])
    assert not (tmp_path / preupdate.PG_DB_WERK).exists()
    # de app kan erop schrijven: eigenaren en rechten kloppen
    with contextlib.closing(PgDatabase(config / "core" / "mediaguard.db",
                                       dsn=live.dsn("mg_core"))) as appdb:
        appdb.initialize()
        appdb.execute("INSERT INTO system_state(key, value_json, updated_at) "
                      "VALUES ('na.terugzetten', '1', 'nu')")
    assert _heeft(live, "na.terugzetten")


@pytest.mark.parametrize("stap", ["aangemaakt", "hersteld", "pg_meta", "omgewisseld"])
def test_kill_op_elke_stap_van_de_db_terugzetting(live, tmp_path, stap):
    config = live.config
    _zet(live, "voor.de.kill")
    backup = _db_backup(config)
    preupdate.stage_pg(config / "core", backup, actor="test")
    # 'pg_meta' valt al in de omzetter (status.na_stap): ook dat raakt alleen de herstel-database
    _kill_en_controleer(live, stap, tmp_path)
    # vóór het omwisselen de live stand; daarna die van de back-up, de vorige bewaard
    db = _databases(live, "mediaguard_voor_%")[-1] if stap == "omgewisseld" else None
    assert _heeft(live, "voor.de.kill", db=db), stap
    regels = preupdate.apply_staged_pg(config, live, tmp_path, ENCODER_MIGRATIES)
    assert "is teruggezet" in regels[0], regels
    assert status.beslis(config, live).soort == "pg"


# -- dump vóór de PG-migraties; mislukte migratie → rollback -----------------------------------
@pytest.fixture
def extra_migraties(tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    root = tmp_path / "migrations_pg"
    shutil.copytree(dbmod.PG_MIGRATIONS_DIR.parent, root)
    monkeypatch.setattr(dbmod, "PG_MIGRATIONS_DIR", root / schema.PG_SCHEMA)
    return root / schema.PG_SCHEMA


def test_dump_voor_migraties_en_mislukte_migratie_rolt_alles_terug(live, extra_migraties,
                                                                    tmp_path):
    config = live.config
    _eerste_start(live)
    assert preupdate.dump_voor_migraties(config, live) is None  # niets open: geen dump
    (extra_migraties / "900_s7b_proef.sql").write_text("CREATE TABLE core.s7b_proef (x int);\n")
    (extra_migraties / "901_s7b_kapot.sql").write_text("SELECT * FROM core.bestaat_niet;\n")
    assert preupdate.pg_migraties_open(live) == ["900_s7b_proef.sql", "901_s7b_kapot.sql"]
    _zet(live, "voor.de.migratie")

    dump = preupdate.dump_voor_migraties(config, live)
    assert dump is not None and dump.is_file()
    meta = json.loads(dump.with_suffix(".json").read_text())
    assert meta["kind"] == "update" and meta["hersteltest"] is None
    assert meta["migraties"] == ["900_s7b_proef.sql", "901_s7b_kapot.sql"]
    assert meta["sha256"] == preupdate._sha256(dump)

    versies = _q(live, "SELECT version FROM core.schema_migrations ORDER BY 1")
    appdb = PgDatabase(config / "core" / "mediaguard.db", dsn=live.dsn("mg_core"))
    try:
        with pytest.raises(Exception, match="bestaat_niet"):
            appdb.initialize()
    finally:
        appdb.close()
    # rollback van alle openstaande migraties: het oude schema
    assert _q(live, "SELECT version FROM core.schema_migrations ORDER BY 1") == versies
    assert _q(live, "SELECT to_regclass('core.s7b_proef')")[0][0] is None
    assert (config / "core" / dbmod.MIGRATION_FAILED_FILE).exists()
    assert _heeft(live, "voor.de.migratie")
    # de hersteltest van de dump (zoals de job hem draait) lukt
    proef = tmp_path / "hersteltest"
    proef.mkdir()
    uitkomst = restore_trial.hersteltest(dump, meta, proef)
    assert uitkomst["ok"] is True, uitkomst
    # zonder de kapotte migratie start de app weer gewoon (en migreert dan wel)
    (extra_migraties / "901_s7b_kapot.sql").unlink()
    appdb = PgDatabase(config / "core" / "mediaguard.db", dsn=live.dsn("mg_core"))
    try:
        appdb.initialize()
    finally:
        appdb.close()
    assert _q(live, "SELECT to_regclass('core.s7b_proef')")[0][0] is not None
    assert preupdate.pg_migraties_open(live) == []
    _q(live, "DROP TABLE core.s7b_proef")
    _q(live, "DELETE FROM core.schema_migrations WHERE version = '900_s7b_proef'")


def test_mislukte_dump_houdt_migratie_en_diensten_tegen(live, extra_migraties, monkeypatch,
                                                      tmp_path):
    from mediaguard import aio

    (extra_migraties / "900_s7b_proef.sql").write_text("CREATE TABLE core.s7b_proef (x int);\n")

    def vol(*_a, **_k):  # type: ignore[no-untyped-def]
        raise restore_trial.PgFout("te weinig ruimte voor de dump")
    monkeypatch.setattr(restore_trial, "maak_dump", vol)
    folder = live.config / "core" / "backups"
    voor = sorted(folder.glob("mediaguard-update-*"))
    with pytest.raises(restore_trial.PgFout):
        preupdate.dump_voor_migraties(live.config, live)
    assert sorted(folder.glob("mediaguard-update-*")) == voor  # geen halve dump

    # de bewaker: probleempagina, geen diensten, opnieuw tot de stop
    getoond: list[str] = []
    aanroepen: list[list[str]] = []

    def subproces(_env, _stop, module, args):  # type: ignore[no-untyped-def]
        aanroepen.append(args)
        return (1, "PgFout: te weinig ruimte") if args[0] == "pg-dump-voor-migraties" \
            else (0, "")
    stop = threading.Event()
    monkeypatch.setattr(aio, "_pg_subproces", subproces)
    monkeypatch.setattr(stop, "wait", lambda _t: len(aanroepen) >= 4)
    env = _bewaker_env(live, tmp_path)
    assert aio.voor_diensten_pg(env, live.config, stop, getoond.append) is False
    assert [a[0] for a in aanroepen] == ["pg-terugzetten", "pg-dump-voor-migraties",
                                         "pg-dump-voor-migraties", "pg-dump-voor-migraties"]
    assert getoond and "databasemigratie is mislukt" in getoond[0]
    assert "diensten starten niet" in getoond[0]
    aanroepen.clear()
    monkeypatch.setattr(aio, "_pg_subproces", lambda *_a: aanroepen.append(_a[3]) or (0, ""))
    assert aio.voor_diensten_pg(env, live.config, threading.Event(), getoond.append) is True


def test_bewaker_cli_maakt_de_dump_en_zet_terug(live, tmp_path):
    """De subprocessen die aio.voor_diensten_pg start (echte CLI, eigen proces)."""
    env = {**os.environ, "MG_AIO_CONFIG": str(live.config), "MG_PG_BIN": str(live.bin),
           "MG_PG_SOCKET_DIR": str(live.socket_dir)}
    _eerste_start(live)
    _zet(live, "cli.voor")
    preupdate.stage_pg(live.config / "core", _dump(live, live.config), actor="test")
    _zet(live, "cli.na")
    args = ["--config", str(live.config), "--work", str(tmp_path),
            "--encoder-migrations", str(ENCODER_MIGRATIES)]
    for cmd, verwacht in (("pg-dump-voor-migraties", "geen openstaande PG-migraties"),
                          ("pg-terugzetten", "is teruggezet")):
        proc = subprocess.run([sys.executable, "-m", "mediaguard.maintenance.preupdate",  # noqa: S603
                               cmd, *args], env=env, capture_output=True, text=True,
                              timeout=300)
        assert proc.returncode == 0, (cmd, proc.stderr[-2000:])
        assert verwacht in proc.stdout, (cmd, proc.stdout)
    assert _heeft(live, "cli.voor") and not _heeft(live, "cli.na")


@pytest.mark.parametrize(("toevoegen", "weghalen"), [
    ("INSERT INTO core.schema_migrations VALUES ('999_toekomstig', 'fixture')",
     "DELETE FROM core.schema_migrations WHERE version = '999_toekomstig'"),
    ("INSERT INTO encode.schema_versie VALUES (999, 'toekomstig', 'fixture')",
     "DELETE FROM encode.schema_versie WHERE versie = 999"),
], ids=["core", "encode"])
def test_bewaker_zet_herstelmodus_bij_te_nieuw_schema(live, tmp_path, toevoegen, weghalen):
    """MG-140 PG → PG: een te nieuw kern- of AV1-schema geeft vóór de diensten de herstelmodus
    (zoals SQLite): geen dump, geen migratie, en de forks starten niet."""
    from mediaguard import aio

    env = {**os.environ, "MG_AIO_CONFIG": str(live.config), "MG_PG_BIN": str(live.bin),
           "MG_PG_SOCKET_DIR": str(live.socket_dir)}
    args = ["--config", str(live.config), "--work", str(tmp_path),
            "--encoder-migrations", str(ENCODER_MIGRATIES)]
    folder = live.config / "core" / "backups"
    voor = sorted(folder.glob("mediaguard-update-*"))
    assert preupdate.pg_schema_te_nieuw(live) is False
    _q(live, toevoegen)
    try:
        assert preupdate.pg_schema_te_nieuw(live) is True
        proc = subprocess.run([sys.executable, "-m", "mediaguard.maintenance.preupdate",  # noqa: S603
                               "pg-dump-voor-migraties", *args], env=env, capture_output=True,
                              text=True, timeout=300)
        assert proc.returncode == schema.EXIT_CODE, proc.stderr[-2000:]
        assert schema.MESSAGE in proc.stderr
        assert sorted(folder.glob("mediaguard-update-*")) == voor  # geen dump

        bewaker = _bewaker_env(live, tmp_path)
        getoond: list[str] = []
        assert aio.voor_diensten_pg(bewaker, live.config, threading.Event(),
                                    getoond.append) is True
        assert bewaker[schema.AIO_RECOVERY_ENV] == "1" and not getoond
        specs = aio.build_specs(bewaker)
        assert {spec.name for spec in specs} <= aio.RECOVERY_SERVICES
        assert all(spec.env[schema.AIO_RECOVERY_ENV] == "1" for spec in specs)
    finally:
        _q(live, weghalen)
    assert preupdate.pg_schema_te_nieuw(live) is False


# -- de restore-CLI naast een draaiende app -------------------------------------------------
HOUDER = """
import sys, time
from pathlib import Path
from mediaguard import schema
with schema.startup_lock(Path(sys.argv[1])):
    print("vast", flush=True)
    time.sleep(120)
"""


def test_restore_cli_weigert_naast_een_draaiende_app(live, tmp_path):
    pid = live.data / "postmaster.pid"
    voor = pid.read_bytes()
    houder = subprocess.Popen([sys.executable, "-c", HOUDER, str(live.config)],  # noqa: S603
                              stdout=subprocess.PIPE, text=True)
    try:
        assert houder.stdout is not None and houder.stdout.readline().strip() == "vast"
        with pytest.raises(bundle.BundleError, match="draait nog"):
            bundle.restore(tmp_path / "bestaat-niet.mgbundle", "CODE", tmp_path / "sleutel",
                           live.config)
        assert pid.read_bytes() == voor  # niets gewist, geen tweede postmaster
        assert _q(live, "SELECT 1")[0][0] == 1
    finally:
        houder.kill()
        houder.wait(10)


# -- de app: klaarzetten op PostgreSQL ------------------------------------------------------------
def test_app_zet_een_dump_klaar_voor_de_volgende_start(pg_ctx, client, monkeypatch):
    ctx = pg_ctx
    naam = maint.create_backup(ctx, kind="manual")["file"]
    r = client.post(f"/api/v1/backups/{naam}/restore", json={"confirm": naam})
    assert r.status_code == 409 and "alles-in-één" in r.text  # zonder bewaker: niets klaar
    monkeypatch.setenv("MG_AIO_SUPERVISOR", "1")
    rij = next(x for x in client.get("/api/v1/backups").json() if x["name"] == naam)
    assert rij["restore_mode"] == "bij-start"
    r = client.post(f"/api/v1/backups/{naam}/restore", json={"confirm": naam})
    assert r.status_code == 409 and "hersteltest" in r.text  # eerst een gelukte hersteltest
    import asyncio

    from mediaguard import jobs
    asyncio.run(jobs.JobRunner(ctx).run_until_idle(timeout=300))
    r = client.post(f"/api/v1/backups/{naam}/restore", json={"confirm": naam})
    assert r.status_code == 200, r.text
    assert r.json()["staged"] == naam and "Herstart" in r.json()["message_nl"]
    info = preupdate.pending_pg(ctx.settings.data_dir)
    assert info and info["file"] == naam
    assert client.get("/api/v1/backups/terugzetten").json()["pending"]["file"] == naam
    assert client.post("/api/v1/backups/terugzetten/annuleren").json() == {"cancelled": True}
    assert preupdate.pending_pg(ctx.settings.data_dir) is None
    rij = ctx.db.fetch_one("SELECT target_id FROM audit_events WHERE action = "
                           "'backup.rollback_cancel' ORDER BY ts DESC LIMIT 1")
    assert rij["target_id"] == naam


def test_update_dump_hergebruikt_en_opgeruimd(live, extra_migraties, monkeypatch):
    """R2: een migratie die steeds faalt maakt niet per herstart een nieuwe volledige dump;
    oude update-dumps worden opgeruimd (de nieuwste geldige blijft altijd)."""
    gemaakt: list[Path] = []

    def snel(_dsn, doel):  # type: ignore[no-untyped-def]
        doel.write_bytes(f"dump {len(gemaakt)}".encode())
        gemaakt.append(doel)
        return {"formaat": "pg_dump"}
    monkeypatch.setattr(restore_trial, "maak_dump", snel)
    folder = live.config / "core" / "backups"
    for oud in folder.glob("mediaguard-update-*"):
        oud.unlink()
    (extra_migraties / "900_s7b_proef.sql").write_text("SELECT 1;\n")
    eerste = preupdate.dump_voor_migraties(live.config, live)
    assert preupdate.dump_voor_migraties(live.config, live) == eerste and len(gemaakt) == 1
    with eerste.open("ab") as handle:  # sha256 klopt niet meer: niet hergebruiken
        handle.write(b"x")
    tweede = preupdate.dump_voor_migraties(live.config, live)
    assert tweede != eerste and len(gemaakt) == 2
    namen = [tweede.name]
    for n in range(901, 905):  # elke keer een andere migratielijst: een nieuwe dump
        time.sleep(1.05)
        (extra_migraties / f"{n}_s7b_proef.sql").write_text("SELECT 1;\n")
        namen.append(preupdate.dump_voor_migraties(live.config, live).name)
    over = sorted(p.name for p in folder.glob("mediaguard-update-*.dump"))
    assert over == sorted([eerste.name, *namen[-preupdate.KEEP_UPDATE_DUMPS:]])  # ongeldige blijft
    assert len(list(folder.glob("mediaguard-update-*.json"))) == len(over)


def _dump_heeft(dump: Path, key: str) -> bool:
    res = subprocess.run([str(restore_trial.pg_bin() / "pg_restore"), "--data-only", "-n", "core",
                          "-t", "system_state", "-f", "-", str(dump)],
                         capture_output=True, text=True, check=True)
    return key in res.stdout


def test_update_dump_alleen_hergebruikt_bij_onveranderde_live_stand(live, extra_migraties):
    """S7c: een bestaande update-dump wordt alleen hergebruikt als live sinds die dump niet is
    veranderd; een mislukte (teruggerolde) migratie telt niet als verandering."""
    config = live.config
    folder = config / "core" / "backups"
    for oud in folder.glob("mediaguard-update-*"):
        oud.unlink()
    (extra_migraties / "900_s7c_kapot.sql").write_text("SELECT * FROM core.bestaat_niet;\n")
    eerste = preupdate.dump_voor_migraties(config, live)
    assert eerste is not None
    appdb = PgDatabase(config / "core" / "mediaguard.db", dsn=live.dsn("mg_core"))
    try:
        with pytest.raises(Exception, match="bestaat_niet"):
            appdb.initialize()
    finally:
        appdb.close()
    assert preupdate.dump_voor_migraties(config, live) == eerste  # niets veranderd: hergebruik

    _zet(live, "s7c.na.eerste.dump")  # nieuwe voortgang na de eerste dump
    tweede = preupdate.dump_voor_migraties(config, live)
    assert tweede not in (None, eerste)
    assert _dump_heeft(tweede, "s7c.na.eerste.dump") and not _dump_heeft(eerste,
                                                                         "s7c.na.eerste.dump")
    assert eerste.is_file()  # de vorige geldige blijft (pruneregel)
    _q(live, "UPDATE core.system_state SET value_json = '2' WHERE key = 's7c.na.eerste.dump'")
    derde = preupdate.dump_voor_migraties(config, live)  # gewijzigde rij, zelfde tellingen
    assert derde not in (None, tweede)
    assert preupdate.dump_voor_migraties(config, live) == derde

    meta_file = derde.with_suffix(".json")  # dump zonder afdruk van de stand: nieuwe dump
    meta = json.loads(meta_file.read_text())
    meta.pop("stand", None)
    meta_file.write_text(json.dumps(meta))
    assert preupdate.dump_voor_migraties(config, live) not in (None, derde)

    (extra_migraties / "900_s7c_kapot.sql").unlink()
    _q(live, "DELETE FROM core.system_state WHERE key = 's7c.na.eerste.dump'")
    appdb = PgDatabase(config / "core" / "mediaguard.db", dsn=live.dsn("mg_core"))
    try:
        appdb.initialize()
    finally:
        appdb.close()

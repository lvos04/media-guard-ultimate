"""MG-140 S5 zonder PostgreSQL: databasekeuze van de kern, sleuteleigenaar, tokenbestanden."""
from __future__ import annotations

import os

import pytest

from mediaguard import app as app_module
from mediaguard import db as db_module
from mediaguard import schema
from mediaguard.config import Settings


def test_kern_kiest_pgdatabase_alleen_met_mg_pg_dsn(tmp_path, monkeypatch):
    gekozen = []

    class Nep:
        def __init__(self, path, synchronous):
            gekozen.append(type(self).__name__)

        def initialize(self):
            raise StopIteration  # verder hoeft build_context niet

    class PgNep(Nep):
        pass

    monkeypatch.setattr(app_module, "Database", Nep)
    monkeypatch.setattr(app_module, "PgDatabase", PgNep)
    settings = Settings(data_dir=tmp_path / "core", start_background=False)
    monkeypatch.delenv("MG_PG_DSN", raising=False)
    with pytest.raises(StopIteration):
        app_module.build_context(settings)
    monkeypatch.setenv("MG_PG_DSN", "postgresql://mg_core@/mediaguard?host=/run/pg")
    with pytest.raises(StopIteration):
        app_module.build_context(settings)
    assert gekozen == ["Nep", "PgNep"]


def test_sleutel_krijgt_als_root_de_eigenaar_van_de_kernmap(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    assert db_module._owner_of(tmp_path) is None  # gewone gebruiker: eigen uid
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    info = tmp_path.stat()
    assert db_module._owner_of(tmp_path) == (info.st_uid, info.st_gid)


@pytest.mark.parametrize("bestand", [0, 1])
def test_sqlite_blijft_alleen_lezen_bij_elk_tokenbestand_zonder_het_te_lezen(tmp_path, bestand):
    """Ook een kapot tokenbestand maakt de SQLite alleen-lezen; check_schema opent geen
    1.3.8-lezer (die bij een export de SQLite zou openen)."""
    core = tmp_path / "core"
    core.mkdir()
    path = schema.pg_status_files(core)[bestand]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{kapot")
    database = db_module.Database(core / "mediaguard.db")
    assert database._converted_to_pg()
    assert not (core / "mediaguard.db").exists()

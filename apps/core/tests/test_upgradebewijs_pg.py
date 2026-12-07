"""MG-140 S8 (ONTWERP-PG §5.3): het upgradebewijs in de nieuwe vorm, zonder Docker.

Een kandidaat op PostgreSQL meet MediaGuard in PostgreSQL (``meet-pg``) en de forks in SQLite;
het tokencontract (§3.5) wordt bij elke stap gecontroleerd; ``release.yml`` draait de poort voor
1.2.2, 1.3.6 en 1.3.8. De deelproeven zelf draaien op echte images (lokaal via stackslot en in
de job ``upgradebewijs``)."""

from __future__ import annotations

import copy
import json
import os
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_upgradebewijs import FIXTURES, ROOT, UITZ, VORIGE, _NepPoort, ub  # noqa: E402

DB_ID = "0b6f3a7e-2c1d-4e5f-8a9b-1c2d3e4f5a6b"


def _info(tmp_path: Path, **token: Any) -> dict[str, Any]:
    config = tmp_path / "config"
    (config / "core" / "postgres").mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(config / "core" / "mediaguard.db")) as conn:
        conn.execute("CREATE TABLE t(x)")
    ident = {k: (v[:4] if v else None) for k, v in ub.sqlite_ident(config).items()}
    inhoud = {"formaat": 1, "database_id": DB_ID, "omgezet_op": "2026-12-04T10:00:00+00:00",
              "omgezet_door": "1.4.0", "sqlite": ident, "export": None, **token}
    tekst = json.dumps(inhoud, indent=2) + "\n"
    for rel in (ub.TOKEN_HOOFD, ub.TOKEN_KOPIE):
        (config / rel).write_text(tekst)
        os.chmod(config / rel, 0o600)
    info = ub.token_info(config)
    for naam in ("hoofd", "kopie"):  # de proef draait niet als 568
        info[naam]["uid"] = ub.APP_UID
    return info


def test_token_volgens_het_contract_is_groen(tmp_path: Path) -> None:
    fouten, token = ub.token_controle(_info(tmp_path), export=False)
    assert fouten == []
    assert token["database_id"] == DB_ID


def test_token_fouten_worden_gezien(tmp_path: Path) -> None:
    info = _info(tmp_path)
    kapot = copy.deepcopy(info)
    kapot["kopie"]["tekst"] += " "
    assert any("byte-gelijk" in f for f in ub.token_controle(kapot)[0])
    kapot = copy.deepcopy(info)
    kapot["hoofd"]["mode"] = 0o644
    assert any("0600" in f for f in ub.token_controle(kapot)[0])
    kapot = copy.deepcopy(info)
    kapot["sqlite"]["core"][3] += 1  # de SQLite is na het token veranderd
    assert any("actuele identiteit" in f for f in ub.token_controle(kapot)[0])
    kapot = copy.deepcopy(info)
    kapot["hoofd"] = None
    assert "ontbreekt" in ub.token_controle(kapot)[0][0]
    kapot = copy.deepcopy(info)
    kapot["hoofd"]["tekst"] = kapot["kopie"]["tekst"] = "{kapot"
    assert any("geen JSON" in f for f in ub.token_controle(kapot)[0])
    assert any("geen export" in f for f in ub.token_controle(info, export=True)[0])


def test_token_met_export(tmp_path: Path) -> None:
    info = _info(tmp_path, export={"export_id": "e1", "geexporteerd_op": "x", "door": "1.4.0"})
    assert ub.token_controle(info, export=True)[0] == []
    assert any("niet ingetrokken" in f for f in ub.token_controle(info, export=False)[0])
    info = _info(tmp_path / "b", export={"geen": "id"})
    assert any("export_id" in f for f in ub.token_controle(info)[0])


def test_sqlite_identiteit_ziet_inhoud_en_inode(tmp_path: Path) -> None:
    config = tmp_path / "config"
    (config / "core").mkdir(parents=True)
    db = config / "core" / "mediaguard.db"
    db.write_bytes(b"a")
    eerst = ub.sqlite_ident(config)
    assert eerst["encode"] is None and len(eerst["core"]) == 5
    nieuw = config / "core" / "kopie"
    nieuw.write_bytes(b"a")
    os.replace(nieuw, db)  # zelfde inhoud, andere inode: telt als veranderd
    assert ub.sqlite_ident(config) != eerst


def test_meting_na_de_upgrade_neemt_mediaguard_uit_postgresql() -> None:
    sqlite = {"databases": {"core/mediaguard.db": "oud", "encode/app.db": "oud",
                            "sonarr-series/sonarr.db": "fork"}}
    pg = {"databases": {"core/mediaguard.db": "pg", "encode/app.db": "pg"}}
    assert ub.vervang_mg(sqlite, pg) == {"databases": {
        "core/mediaguard.db": "pg", "encode/app.db": "pg", "sonarr-series/sonarr.db": "fork"}}
    with pytest.raises(RuntimeError, match="onvolledig"):
        ub.vervang_mg(sqlite, {"databases": {"core/mediaguard.db": "pg"}})
    assert ub.alleen_mg(sqlite) == {"databases": {"core/mediaguard.db": "oud",
                                                  "encode/app.db": "oud"}}


def test_cluster_en_exportwerkmap_zijn_geen_live_database(tmp_path: Path) -> None:
    for rel in ("core/mediaguard.db", "core/postgres/export/x/core/mediaguard.db",
                "core/postgres/18/data/x.db"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(b"")
    assert [p.relative_to(tmp_path).as_posix() for p in ub.live_databases(tmp_path)] == [
        "core/mediaguard.db"]


def _meting_met_instellingen(waarden: dict[str, Any]) -> dict[str, Any]:
    rijen = {json.dumps(["global", "", k]): ["global", "", k, json.dumps(v), "t", "proef"]
             for k, v in waarden.items()}
    return {"databases": {"core/mediaguard.db": {"integriteit": "ok", "tabellen": {
        "settings_values": {"kolommen": ["scope_type", "scope_id", "key", "value_json",
                                         "updated_at", "updated_by"],
                            "sleutel": ["scope_type", "scope_id", "key"], "rijen": len(rijen),
                            "per_sleutel": rijen, "zonder_sleutel": []}}}}}


def test_instelling_leest_de_wijzigingen_van_de_deelproeven() -> None:
    m = _meting_met_instellingen({ub.WIJZIGING_3[0]: ub.WIJZIGING_3[1]})
    assert ub.instelling(m, ub.WIJZIGING_3[0]) == ub.WIJZIGING_3[1]
    assert ub.instelling(m, ub.WIJZIGING_3B[0]) is None
    # nieuwe sleutels: de fixture zet ze niet, dus geen bestaande rij verandert
    fixture = json.loads((FIXTURES / "core-1.3.8.json").read_text("utf-8"))
    for sleutel, _waarde in (ub.WIJZIGING_3, ub.WIJZIGING_3B, ub.WIJZIGING_138, ub.WIJZIGING_136):
        assert sleutel not in fixture.get("settings", {})
        # buiten de trigger van migratie 120: anders verandert offsite_target_generation mee
        assert not sleutel.startswith("backup.offsite.") or sleutel in {
            "backup.offsite.keep", "backup.offsite.email_channel"}


def test_latere_deelproeven_negeren_alleen_de_versiestap() -> None:
    def staat(versie: str, ander: str) -> dict[str, Any]:
        rijen = {json.dumps([k]): [k, v, "t"] for k, v in (
            ("app.version", json.dumps({"version": versie})),
            ("app.version_history", json.dumps([versie])), ("ander", ander))}
        return {"databases": {"core/mediaguard.db": {"integriteit": "ok", "tabellen": {
            "system_state": {"kolommen": ["key", "value_json", "updated_at"], "sleutel": ["key"],
                             "rijen": 3, "per_sleutel": rijen, "zonder_sleutel": []}}}}}

    uitz = ub.later_uitz(UITZ)
    assert ub.vergelijk(staat("1.3.8", "a"), staat("1.3.6", "a"), uitz)[0] == []
    assert ub.vergelijk(staat("1.3.8", "a"), staat("1.3.6", "b"), uitz)[0]
    assert ub.vergelijk(staat("1.3.8", "a"), staat("1.3.6", "a"), UITZ)[0]
    assert json.loads((FIXTURES / "upgradebewijs-uitzonderingen.json").read_text()) == UITZ


class _PgNepPoort(_NepPoort):
    """Een kandidaat op PostgreSQL zonder Docker: de PostgreSQL-meting is de SQLite-meting van
    de werkmap met ``pg_wijzig`` erop toegepast (bv. een verloren rij in PostgreSQL)."""

    def __init__(self, args: Any, pg_wijzig: Any = None) -> None:
        super().__init__(args)
        self.pg_wijzig = pg_wijzig
        self.aanroepen: list[str] = []

    def op_pg(self) -> bool:
        return True

    def pg_upgrade(self, fixture: dict[str, Any], sqlite_voor: dict[str, Any]) -> Any:
        self.aanroepen.append("pg_upgrade")
        assert sqlite_voor["core"]  # gemeten vóór de kandidaat
        m = ub.alleen_mg(self.meet("config", "meting-pg.json"))
        if self.pg_wijzig:
            self.pg_wijzig(m)
        return [], ["PostgreSQL: proefregel"], m

    def pg_proeven(self, fixture: dict[str, Any], voor: dict[str, Any], uitz: dict[str, Any],
                   sqlite_voor: dict[str, Any]) -> tuple[list[str], str]:
        self.aanroepen.append("pg_proeven")
        return [], "## Deelproef 3: wijziging na de upgrade\n"


def _pg_poort(tmp_path: Path, pg_wijzig: Any = None) -> tuple[list[str], str, _PgNepPoort]:
    import argparse

    args = argparse.Namespace(
        vorige="ghcr.io/x/y:1-aio@sha256:" + "a" * 64, vorige_versie="1.3.8",
        nieuw="kandidaat", versie="9.9.9", fixtures=str(FIXTURES),
        uitzonderingen=str(FIXTURES / "upgradebewijs-uitzonderingen.json"),
        werkmap=str(tmp_path / "werk"), poort=1, timeout=1, stop_timeout=1, rapport=None,
        bewaar=False)
    poort = _PgNepPoort(args, pg_wijzig)
    fouten, tekst = poort.run()
    return fouten, tekst, poort


def test_poort_op_postgresql_vergelijkt_de_postgresql_meting(tmp_path: Path) -> None:
    fouten, tekst, poort = _pg_poort(tmp_path)
    assert fouten == [], fouten
    assert poort.aanroepen == ["pg_upgrade", "pg_proeven"]
    assert not poort.vorige_pg  # 1.3.8 laat geen tokenbestanden achter: SQLite → PG
    assert "PostgreSQL: proefregel" in tekst and "## Deelproef 3" in tekst
    assert tekst.splitlines().count("Upgrade: niets verloren") == 1


def test_poort_op_postgresql_ziet_verlies_in_postgresql(tmp_path: Path) -> None:
    def verlies(m: dict[str, Any]) -> None:
        t = m["databases"]["core/mediaguard.db"]["tabellen"]["mediaserver_pending"]
        sleutel = next(iter(t["per_sleutel"]))
        del t["per_sleutel"][sleutel]
        t["rijen"] -= 1

    fouten, tekst, _ = _pg_poort(tmp_path, verlies)
    assert any("mediaserver_pending" in f and "verloren" in f for f in fouten), fouten
    assert "Upgrade: niets verloren" not in tekst


def _schrijf_token(config: Path) -> None:
    """Wat de vorige release (vanaf 1.4.0) bij zijn omzetting schrijft: hoofd en kopie (§3.5)."""
    ident = {k: (v[:4] if v else None) for k, v in ub.sqlite_ident(config).items()}
    tekst = json.dumps({"formaat": 1, "database_id": DB_ID,
                        "omgezet_op": "2026-12-04T10:00:00+00:00", "omgezet_door": "1.4.0",
                        "sqlite": ident, "export": None}, indent=2) + "\n"
    (config / "core" / "postgres").mkdir(parents=True, exist_ok=True)
    for rel in (ub.TOKEN_HOOFD, ub.TOKEN_KOPIE):
        (config / rel).write_text(tekst)
        os.chmod(config / rel, 0o600)


PG_KERN = "core/postgres/kern"


class _Pg2PgNep(_PgNepPoort):
    """PG → PG zonder Docker: de vorige release zet bij zijn eerste start op een map zonder
    token om (tokenbestanden, ``OMZETTING_BEGINT`` in de log) en raakt SQLite daarna niet meer
    aan; de kandidaat ook niet. "PostgreSQL" is een kopie van de kern in het cluster
    (``core/postgres/kern``): daar schrijft de kandidaat zijn versiestap, en die meten
    ``meet_pg``/``meet_pg_los`` (``wijzig`` per uitvoerbestand). De echte ``pg_upgrade`` en
    ``koppel_sqlite`` (met ``sh``) draaien."""

    pg_upgrade = ub.Poort.pg_upgrade

    def __init__(self, args: Any, wijzig: dict[str, Any] | None = None, *,
                 vulling: dict[str, Any] | None = None, omzet: tuple[str, ...] = ()) -> None:
        super().__init__(args)
        self.wijzig = wijzig or {}
        self.vulling = {"job": 2} if vulling is None else vulling
        self.omzet = omzet  # waar een (verboden) tweede omzetting gebeurt: "kandidaat", "snapshot"
        self.encoder_gemigreerd = 0
        self.koppelingen: list[str] = []
        self.laatste_log = ""

    def start(self, image: str, config: str = "config", **_: Any) -> None:
        import shutil

        self.laatste_log = ""
        kern = f"{config}/{PG_KERN}"
        if image == self.a.nieuw:
            self.laatste_log = ub.OMZETTING_BEGINT if "kandidaat" in self.omzet else ""
            with closing(sqlite3.connect(self.werk / kern / "core/mediaguard.db")) as conn:
                (versie,) = conn.execute("SELECT value_json FROM system_state "
                                         "WHERE key='app.version'").fetchone()
            if json.loads(versie)["version"] != self.a.versie:  # versiestap, één keer
                super().start(image, kern)
            return
        if not (self.werk / config / ub.TOKEN_HOOFD).exists():
            _schrijf_token(self.werk / config)
            (self.werk / kern / "core").mkdir(parents=True)
            shutil.copy2(self.werk / config / "core/mediaguard.db", self.werk / kern / "core")
            self.laatste_log = ub.OMZETTING_BEGINT
        elif config == "config-snapshot" and "snapshot" in self.omzet:
            self.laatste_log = ub.OMZETTING_BEGINT

    def logs(self, *, volledig: bool = False) -> str:
        return self.laatste_log

    def token_buiten(self, config: str = "config") -> dict[str, Any]:
        info = ub.token_info(self.werk / config)
        for naam in ("hoofd", "kopie"):  # de proef draait niet als 568
            if info.get(naam):
                info[naam]["uid"] = ub.APP_UID
        return info

    def pg_info(self) -> dict[str, Any]:
        info = self.token_buiten()
        info["meta"] = {"klaar": True, "database_id": DB_ID}
        return info

    def meet_pg(self, uit: str) -> dict[str, Any]:
        return ub.alleen_mg(self.meet(f"config/{PG_KERN}", uit))

    def meet_pg_los(self, config: str, uit: str, *,
                    toekomstig: str | None = None) -> dict[str, Any]:
        return ub.alleen_mg(self.meet(f"{config}/{PG_KERN}", uit))

    def hulp(self, *cmd: str, als: str = "0") -> str:
        if cmd[0] == "-c" and "migreer_encoder" in cmd[1]:
            assert cmd[2] == "/mnt/config/encode/app.db" and als == str(ub.APP_UID)
            self.encoder_gemigreerd += 1
            return ""
        if "vul" in cmd:
            return json.dumps({"profiel": "encode", "toegevoegd": self.vulling,
                               "niet_gevuld": {}})
        return super().hulp(*cmd, als=als)

    def shell(self, script: str) -> str:
        import shutil
        import subprocess

        if script.startswith("rm -rf /mnt/config"):
            for root in ("config", "work", "data"):
                shutil.rmtree(self.werk / root)
            return ""
        if "cmp -s" in script:  # koppel_sqlite: het echte script, op de werkmap
            self.koppelingen.append(script)
            uit = subprocess.run(["sh", "-c", script.replace("/mnt/", f"{self.werk}/")],
                                 capture_output=True, text=True, check=False)
            if uit.returncode:
                raise RuntimeError(f"exitcode {uit.returncode}")
            return ""
        return super().shell(script)


def _pg2pg(tmp_path: Path, **opties: Any) -> tuple[list[str], str, _Pg2PgNep]:
    import argparse

    args = argparse.Namespace(
        vorige="ghcr.io/x/y:1-aio@sha256:" + "a" * 64, vorige_versie="1.3.8",
        nieuw="kandidaat", versie="9.9.9", fixtures=str(FIXTURES),
        uitzonderingen=str(FIXTURES / "upgradebewijs-uitzonderingen.json"),
        werkmap=str(tmp_path / "werk"), poort=1, timeout=1, stop_timeout=1, rapport=None,
        bewaar=False)
    poort = _Pg2PgNep(args, **opties)
    fouten, tekst = poort.run()
    return fouten, tekst, poort


def test_pg_naar_pg_herkend_aan_het_token_en_vergeleken_in_postgresql(tmp_path: Path) -> None:
    fouten, tekst, poort = _pg2pg(tmp_path)
    assert fouten == [], fouten
    assert poort.vorige_pg and poort.vorige_db_id == DB_ID
    # opnieuw ingericht met een gevulde AV1-database (SQLite), die de vorige release omzet
    assert poort.encoder_gemigreerd == 1
    assert poort.aanroepen == ["pg_proeven"]  # pg_upgrade is hier de echte
    cr = _controleer()
    for regel in cr.REGELS_PG2PG:
        assert tekst.count(regel) == 1, regel
    assert "geen nieuwe omzetting bij de eerste start" in tekst
    assert "PostgreSQL: omgezet (database" not in tekst
    assert tekst.splitlines().count("Upgrade: niets verloren") == 1
    # herstelpunt en snapshot: SQLite als harde link (zoals een ZFS-rollback), token past
    assert len(poort.koppelingen) == 2
    kern = ub.SQLITE_LIVE["core"]
    assert ((poort.werk / "config" / kern).stat().st_ino
            == (poort.werk / "config-snapshot" / kern).stat().st_ino)


@pytest.mark.parametrize(("opties", "verwacht"), [
    ({"omzet": ("kandidaat",)}, "opnieuw om (PG → PG)"),
    ({"omzet": ("snapshot",)}, "zette de snapshot opnieuw om"),
    ({"wijzig": {"meting-pg-na.json": "verlies"}}, "verloren"),
    ({"wijzig": {"meting-pg-terug.json": "verlies"}}, "terugzetten: "),
])
def test_pg_naar_pg_ziet_omzetting_en_verlies(tmp_path: Path, opties: dict[str, Any],
                                              verwacht: str) -> None:
    def verlies(m: dict[str, Any]) -> None:
        t = m["databases"]["core/mediaguard.db"]["tabellen"]["mediaserver_pending"]
        del t["per_sleutel"][next(iter(t["per_sleutel"]))]
        t["rijen"] -= 1

    if "wijzig" in opties:
        opties = {"wijzig": {k: verlies for k in opties["wijzig"]}}
    fouten, tekst, _ = _pg2pg(tmp_path, **opties)
    assert any(verwacht in f for f in fouten), fouten
    if "wijzig" in opties:
        assert any("mediaserver_pending" in f and "verloren" in f for f in fouten), fouten


def test_pg_naar_pg_lege_av1_vulling_is_een_fout(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="AV1-database niet gevuld"):
        _pg2pg(tmp_path, vulling={})


def test_pg_naar_pg_weigert_een_ander_database_id(tmp_path: Path) -> None:
    """Een kandidaat die een nieuw cluster (ander database_id) maakt, is rood."""
    import argparse

    args = argparse.Namespace(vorige="v", vorige_versie="1.4.0", nieuw="kandidaat", versie="9.9.9",
                              werkmap=str(tmp_path / "werk"), poort=1, timeout=1, stop_timeout=1)
    poort = _Pg2PgNep(args)
    (poort.werk / "config" / "core").mkdir(parents=True)
    ub.herstel(ub.kies_fixture(FIXTURES, "1.3.8")[0], poort.werk / "config/core/mediaguard.db")
    poort.start("v")  # de vorige release zet om: token en cluster
    poort.vorige_pg, poort.vorige_db_id = True, "ander-id"
    fouten, regels, _ = poort.pg_upgrade({}, poort.token_buiten()["sqlite"])
    assert any("niet dat van de vorige release" in f for f in fouten), fouten
    assert regels[0].startswith("PostgreSQL → PostgreSQL: de vorige release draaide al")


def test_koppel_sqlite_weigert_een_afwijkende_kopie(tmp_path: Path) -> None:
    import argparse

    args = argparse.Namespace(vorige="v", vorige_versie="1.4.0", nieuw="kandidaat", versie="9.9.9",
                              werkmap=str(tmp_path / "werk"), poort=1, timeout=1, stop_timeout=1)
    poort = _Pg2PgNep(args)
    rel = next(iter(ub.SQLITE_LIVE.values()))
    for kant, inhoud in (("a", b"zelfde"), ("b", b"zelfde")):
        (poort.werk / kant / rel).parent.mkdir(parents=True)
        (poort.werk / kant / rel).write_bytes(inhoud)
    poort.koppel_sqlite("a", "b")
    assert (poort.werk / "a" / rel).stat().st_ino == (poort.werk / "b" / rel).stat().st_ino
    (poort.werk / "c" / rel).parent.mkdir(parents=True)
    (poort.werk / "c" / rel).write_bytes(b"anders")
    with pytest.raises(RuntimeError, match="wijken af"):
        poort.koppel_sqlite("a", "c")
    (poort.werk / "c" / rel).unlink()  # ontbreekt in de kopie: ook een fout
    with pytest.raises(RuntimeError, match="wijken af"):
        poort.koppel_sqlite("a", "c")


#: de gepubliceerde digests van de drie SQLite-poorten (anoniem gelezen uit GHCR, MG-140 S8)
POORT_DIGESTS = {
    "1.2.2": "sha256:14e540ba9cad0bb7fbda8295bca89496f58462a201361544916f3b16b3a52dc6",
    "1.3.6": "sha256:9491d0a4ddd77984887c103ad1160da4814adb4662304d757a636a7f0898967e",
    "1.3.8": "sha256:87f2e05bad1c7eb78a0eda6dad04ed6e90625cc612afa61f2a79a41257296e25",
}


def _controleer_vorige(vorige: dict[str, Any], fixtures: Path = FIXTURES) -> None:
    poorten = {p["versie"]: p for p in vorige["poorten"]}
    assert list(poorten) == ["1.2.2", "1.3.6", "1.3.8"]
    for versie, p in poorten.items():
        assert p["image"] == f"ghcr.io/lvos04/mediaguard-core:{versie}-aio"
        assert p["digest"] == POORT_DIGESTS[versie], versie
        ub.kies_fixture(FIXTURES, versie)
    ub.kies_fixture(fixtures, vorige["versie"])
    assert vorige["image"] == f"ghcr.io/lvos04/mediaguard-core:{vorige['versie']}-aio"
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", vorige["digest"])
    if vorige["versie"] in poorten:  # de vorige release is zelf een SQLite-poort (nu: 1.3.8)
        p = poorten[vorige["versie"]]
        assert (p["image"], p["digest"]) == (vorige["image"], vorige["digest"])
    else:  # een nieuwere vorige release (vanaf 1.4.0, PG → PG) naast de vaste poorten
        assert ub._versie(vorige["versie"]) > max(map(ub._versie, poorten))
        assert vorige["digest"] not in POORT_DIGESTS.values()


def test_vorige_release_noemt_de_drie_poorten_met_digest_en_fixture() -> None:
    vorige = json.loads((ROOT / "deploy/upgradebewijs/vorige-release.json").read_text("utf-8"))
    _controleer_vorige(vorige)


def test_vorige_release_140_naast_de_vaste_poorten(tmp_path: Path) -> None:
    vorige = json.loads((ROOT / "deploy/upgradebewijs/vorige-release.json").read_text("utf-8"))
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    (fixtures / "core-1.4.0.json").write_text("{}")
    toekomst = {**vorige, "versie": "1.4.0", "image": "ghcr.io/lvos04/mediaguard-core:1.4.0-aio",
                "digest": "sha256:" + "1" * 64}
    _controleer_vorige(toekomst, fixtures)
    # de gepinde poorten blijven streng bewaakt, ook met een nieuwere vorige release
    for versie in POORT_DIGESTS:
        kapot = copy.deepcopy(toekomst)
        next(p for p in kapot["poorten"] if p["versie"] == versie)["digest"] = "sha256:" + "2" * 64
        with pytest.raises(AssertionError):
            _controleer_vorige(kapot, fixtures)
    for fout in ({"versie": "1.3.7"}, {"digest": POORT_DIGESTS["1.3.8"]}):
        with pytest.raises((AssertionError, SystemExit)):
            _controleer_vorige({**toekomst, **fout}, fixtures)
    with pytest.raises(SystemExit):  # zonder fixture van de vorige release
        _controleer_vorige(toekomst, tmp_path)


@pytest.mark.parametrize("map_", [".github", ".forgejo"])
def test_release_draait_de_drie_poorten_voor_publicatie(map_: str) -> None:
    jobs = yaml.safe_load((ROOT / map_ / "workflows" / "release.yml").read_text("utf-8"))["jobs"]
    job = jobs["upgradebewijs"]
    assert job["strategy"]["matrix"]["vorige"] == ["1.2.2", "1.3.6", "1.3.8"]
    assert job["strategy"]["fail-fast"] is False
    stappen = json.dumps(job["steps"])
    assert ".poorten" in stappen or "['poorten']" in stappen
    assert "matrix.vorige" in stappen
    assert "upgradebewijs.py volgorde" in stappen
    assert "upgradebewijs" in jobs["publish"]["needs"]


def test_kandidaat_draait_op_dezelfde_postgresql_als_de_aio() -> None:
    kandidaat = (ROOT / "deploy/upgradebewijs/Dockerfile.kandidaat").read_text("utf-8")
    aio = (ROOT / "deploy/aio/Dockerfile").read_text("utf-8")
    versie = re.search(r"^ARG POSTGRESQL_VERSION=(\S+)$", aio, re.M)
    assert versie and f"ARG POSTGRESQL_VERSION={versie[1]}" in kandidaat
    assert "create_main_cluster = false" in kandidaat
    for pakket in ("psycopg", "psycopg-pool"):
        pin = re.search(rf"'{pakket}==(\d+)\.\S+ --hash=sha256:[0-9a-f]{{64}}'", kandidaat)
        assert pin and pin[1] == "3", pakket  # binnen pyproject: >=3.2,<4
    assert "--require-hashes" in kandidaat


# --------------------------------------------------------------------- S8 ronde 2 (herstel)
def _args(tmp_path: Path, **extra: Any) -> Any:
    import argparse

    waarden = dict(
        vorige="ghcr.io/x/y:1-aio@sha256:" + "a" * 64, vorige_versie="1.3.8",
        nieuw="kandidaat", versie="1.4.0", fixtures=str(FIXTURES),
        uitzonderingen=str(FIXTURES / "upgradebewijs-uitzonderingen.json"),
        werkmap=str(tmp_path / "werk"), poort=1, timeout=1, stop_timeout=1, rapport=None,
        bewaar=False)
    waarden.update(extra)
    return argparse.Namespace(**waarden)


class _SchemaNep(ub.Poort):
    """De schemaproef op PostgreSQL zonder Docker; ``body`` is wat /api/v1/health antwoordt (JSON,
    of ``{"html": ...}`` voor een probleempagina) en ``nieuw`` de paden die de kandidaat maakt."""

    def __init__(self, args: Any, body: dict[str, Any], nieuw: tuple[str, ...] = ()) -> None:
        super().__init__(args)
        self.pg = True
        self.body = body
        self.nieuw = nieuw
        self.bomen = 0

    def shell(self, script: str) -> str:
        return ""

    def hulp(self, *cmd: str, als: str = "0") -> str:
        return ""

    def meet(self, config: str, uit: str, intern: bool = False) -> dict[str, Any]:
        return {"databases": {"core/mediaguard.db": {"integriteit": "ok", "tabellen": {}}}}

    def schema_mapboom(self) -> dict[str, Any]:
        self.bomen += 1  # vóór (oneven) en na (even) de proef
        return {p: "nieuw" for p in self.nieuw} if self.bomen % 2 == 0 else {}

    def schema_probe(self, image: str, schema: str) -> tuple[str, dict[str, Any], int]:
        return "unhealthy", self.body, 0


_PAGINA = "<h1>MediaGuard kan nog niet starten</h1><ul><li>{}</li></ul>"
#: zo antwoordt de kandidaat in herstelmodus "1" (S7d; gemeten in ronde 2b, s8/tmp/diag)
_SCHEMA_JSON = {"status": "down", "reason_code": "schema_nieuwer",
                "message": ub.SCHEMA_TE_NIEUW + "; zet de bijpassende versie of de set van "
                "vóór de update terug"}


def test_schemaproef_op_postgresql_eist_de_schemamelding(tmp_path: Path) -> None:
    # de gezonde uitkomst: core antwoordt alleen-lezen met de schemamelding (JSON, 503)
    fouten, tekst = _SchemaNep(_args(tmp_path), dict(_SCHEMA_JSON)).schema_proeven()
    assert fouten == [], fouten
    assert tekst.count("schemamelding: ja;") == 2 and "LET OP" not in tekst
    pg_fout = ("PostgreSQL: wacht op rechtenherstel: wachtwoordbestand "
               "/config/secrets/core/pg-admin ontbreekt. Keuze: cluster-weggooien")
    for body in ({"html": _PAGINA.format(pg_fout)},
                 {"html": _PAGINA.format(ub.SCHEMA_TE_NIEUW + " " + pg_fout)},
                 {**_SCHEMA_JSON, "reason_code": "anders"},
                 {**_SCHEMA_JSON, "message": "iets anders"}):
        fouten, tekst = _SchemaNep(_args(tmp_path), body).schema_proeven()
        assert len(fouten) == 2 and all("schemamelding" in f for f in fouten), (body, fouten)
        assert "schemamelding: nee" in tekst
    # een te nieuw schema mag geen cluster of wachtwoorden aanmaken
    fouten, _ = _SchemaNep(_args(tmp_path), dict(_SCHEMA_JSON),
                           ("config/core/postgres/18",)).schema_proeven()
    assert len(fouten) == 2 and all("config/core/postgres/18" in f for f in fouten), fouten


def test_kandidaat_vanaf_140_niet_op_postgresql_is_een_fout(tmp_path: Path) -> None:
    class _Sqlite(_NepPoort):
        def pg_proeven(self, *a: Any) -> Any:
            raise AssertionError("zonder PostgreSQL geen deelproeven")

    fouten, tekst = _Sqlite(_args(tmp_path, vorige_versie=VORIGE["versie"])).run()
    assert any("niet op PostgreSQL" in f for f in fouten), fouten
    # vóór 1.4.0 (historische kandidaten) blijft de SQLite-route geldig
    fouten, _ = _Sqlite(_args(tmp_path / "b", vorige_versie=VORIGE["versie"], versie="1.3.9")).run()
    assert not any("niet op PostgreSQL" in f for f in fouten), fouten


def _controleer() -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "controleer_rapport", ROOT / "tests/upgradehistorie/controleer_rapport.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _pg_rapport(vorige: str, versie: str = "1.4.0", *, weg: str = "", omgezet: bool = True,
                melding: str = "ja", inhoud: str = "ja") -> str:
    cr = _controleer()
    delen = [f"## Upgradebewijs {vorige} → {versie}", ""]
    pg2pg = cr.pg2pg(vorige)
    if pg2pg:
        delen += [r.lstrip("\n") + "x" for r in cr.REGELS_PG2PG if r.strip() != weg]
        delen.append("tokenbestanden volgens het contract: ja; geen nieuwe omzetting bij de eerste "
                     "start; drie herstarts.")
    if omgezet and not pg2pg:
        delen.append("PostgreSQL: omgezet (database x); tokenbestanden volgens het contract: ja.")
    proeven = cr.DEELPROEVEN_PG2PG if pg2pg else (cr.DEELPROEVEN
                                                  + cr.DEELPROEVEN_PER_POORT.get(vorige, []))
    for titel in proeven:
        if titel != weg:
            delen += ["", f"## {titel}", "", "**Uitkomst:** ✅ niets verloren, verwachte toestand",
                      ""]
    delen += ["## Schemaproeven op afzonderlijke kopieën", ""]
    for schema in ("core", "encode"):
        delen.append(f"- {schema}: x\n  Probleempagina: 503, diensten gestart: nee; schemamelding: "
                     f"{melding}; " + (f"inhoud (kern en AV1 uit PostgreSQL) vóór en na gelijk: "
                                       f"{inhoud}; clusterbestanden 3." if pg2pg else
                                       "nieuwe PostgreSQL-paden (cluster, rollen, werkmap): 0."))
    return "\n".join(delen) + "\n"


@pytest.mark.parametrize("eis_pg", [False, True])
def test_controleer_rapport_pg_naar_pg(eis_pg: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    cr = _controleer()
    monkeypatch.delenv("MG_EIS_PG_BEWIJS", raising=False)
    cr.pg_bewijs(_pg_rapport("1.4.0", "1.4.1"), eis_pg=eis_pg)
    assert {"Deelproef 3: wijziging na de upgrade", "Deelproef 7: harde stop tijdens de export",
            "Deelproef 6b: herstelbundel terugzetten"} <= set(cr.DEELPROEVEN_PG2PG)
    for titel in cr.DEELPROEVEN_PG2PG:
        with pytest.raises(AssertionError, match="deelproef"):
            cr.pg_bewijs(_pg_rapport("1.4.0", "1.4.1", weg=titel), eis_pg=eis_pg)
    for regel in cr.REGELS_PG2PG:
        with pytest.raises(AssertionError, match="PG → PG"):
            cr.pg_bewijs(_pg_rapport("1.4.0", "1.4.1", weg=regel.strip()), eis_pg=eis_pg)
    # een tweede omzetting, een rapport zonder PostgreSQL of een ongelijke schemaproef: rood,
    # ook zonder vlag (de vorige release draaide zelf al op PostgreSQL)
    opnieuw = _pg_rapport("1.4.0", "1.4.1").replace(
        "\n## Deelproef 3", "\nPostgreSQL: omgezet (database y)\n\n## Deelproef 3", 1)
    for tekst, fout in ((opnieuw, "opnieuw om"), ("## Upgradebewijs 1.4.0 → 1.4.1\n", "PG → PG"),
                        (_pg_rapport("1.4.0", "1.4.1", inhoud="nee"), "inhoud"),
                        (_pg_rapport("1.4.0", "1.4.1", melding="nee"), "schemamelding"),
                        (_pg_rapport("1.4.0", "1.4.1").replace("geen nieuwe", "een"),
                         "token of omzetting")):
        with pytest.raises(AssertionError, match=fout):
            cr.pg_bewijs(tekst, eis_pg=eis_pg)
    # de SQLite → PG-poorten houden hun eigen, volledige lijst
    with pytest.raises(AssertionError, match="deelproef"):
        cr.pg_bewijs(_pg_rapport("1.3.8").replace("Deelproef 4b", "Deelproef 4x"))


@pytest.mark.parametrize("vorige", ["1.2.2", "1.3.6", "1.3.8"])
def test_controleer_rapport_eist_de_deelproeven_per_poort(vorige: str) -> None:
    cr = _controleer()
    cr.pg_bewijs(_pg_rapport(vorige))
    verplicht = cr.DEELPROEVEN + cr.DEELPROEVEN_PER_POORT.get(vorige, [])
    assert {"Deelproef 3: wijziging na de upgrade", "Deelproef 7: harde stop tijdens initdb",
            "Deelproef 7: harde stop tijdens omzetting",
            "Deelproef 7: harde stop tijdens de export"} <= set(verplicht)
    for titel in verplicht:
        with pytest.raises(AssertionError, match="deelproef"):
            cr.pg_bewijs(_pg_rapport(vorige, weg=titel))
    with pytest.raises(AssertionError, match="PostgreSQL"):
        cr.pg_bewijs(_pg_rapport(vorige, omgezet=False))
    with pytest.raises(AssertionError, match="schemamelding"):
        cr.pg_bewijs(_pg_rapport(vorige, melding="nee"))
    # ook een kandidaat met een lager versienummer die toch omzet, moet alles laten zien
    with pytest.raises(AssertionError, match="deelproef"):
        cr.pg_bewijs(_pg_rapport(vorige, "1.3.8", weg=verplicht[-1]))
    # een historisch rapport (kandidaat < 1.4.0, SQLite) hoeft geen deelproeven te hebben
    cr.pg_bewijs(f"## Upgradebewijs {vorige} → 1.3.8\n")


def test_controleer_rapport_eist_pg_bij_vlag_of_omgevingsvariabele(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    cr = _controleer()
    zonder_pg = "## Upgradebewijs 1.3.8 → 1.3.8\n"
    with pytest.raises(AssertionError, match="PostgreSQL"):
        cr.pg_bewijs(zonder_pg, eis_pg=True)
    cr.pg_bewijs(_pg_rapport("1.3.8", "1.3.8"), eis_pg=True)

    monkeypatch.setenv("MG_EIS_PG_BEWIJS", "1")
    with pytest.raises(AssertionError, match="PostgreSQL"):
        cr.pg_bewijs(zonder_pg)
    cr.pg_bewijs(_pg_rapport("1.3.8", "1.3.8"))

    rapport = tmp_path / "rapport.md"
    rapport.write_text(zonder_pg, encoding="utf-8")
    script = str(ROOT / "tests" / "upgradehistorie" / "controleer_rapport.py")
    zonder_env = {k: v for k, v in os.environ.items() if k != "MG_EIS_PG_BEWIJS"}
    met_vlag = subprocess.run(
        [sys.executable, script, "--eis-pg", str(rapport)],
        capture_output=True, text=True, env=zonder_env, check=False,
    )
    assert met_vlag.returncode != 0 and "PostgreSQL" in met_vlag.stderr

    met_env = subprocess.run(
        [sys.executable, script, str(rapport)],
        capture_output=True, text=True, env={**zonder_env, "MG_EIS_PG_BEWIJS": "1"}, check=False,
    )
    assert met_env.returncode != 0 and "PostgreSQL" in met_env.stderr

    for pad in (".forgejo/workflows/ci.yml", ".forgejo/workflows/release.yml",
                ".github/workflows/ci.yml", ".github/workflows/release.yml"):
        inhoud = (ROOT / pad).read_text("utf-8")
        regels = [r for r in inhoud.splitlines() if "controleer_rapport.py" in r]
        assert regels, pad
        assert all("--eis-pg" in r for r in regels), pad
        assert "MG_EIS_PG_BEWIJS" in inhoud, pad


def test_controleer_rapport_kent_de_deelproeven_van_de_poort() -> None:
    cr = _controleer()
    bron = (ROOT / "scripts" / "upgradebewijs.py").read_text("utf-8")
    for titel in cr.DEELPROEVEN + [t for ts in cr.DEELPROEVEN_PER_POORT.values() for t in ts]:
        # 6b en 7 maken hun titel met f"... {soort}"
        assert titel in bron or titel.rsplit(" ", 1)[0] + " {soort}" in bron, titel
    for titel in cr.DEELPROEVEN_PG2PG + [r.strip() for r in cr.REGELS_PG2PG]:
        assert titel in bron or titel.rsplit(" ", 1)[0] + " {soort}" in bron, titel
    assert set(cr.DEELPROEVEN_PER_POORT) == {"1.3.6", "1.3.8"}
    assert {"Deelproef 3b: verzoek tot export, daarna nog een wijziging",
            "Deelproef 4b: 1.3.8 wacht zonder export",
            "Deelproef 4: terug naar 1.3.8 via de export",
            "Deelproef 5: opnieuw vooruit na een schrijvende 1.3.8",
            "Deelproef 6b: herstelbundel terugzetten"} <= set(cr.DEELPROEVEN_PER_POORT["1.3.8"])
    assert "Deelproef 5b: conflict na een schrijvende 1.3.6" in cr.DEELPROEVEN_PER_POORT["1.3.6"]


class _StilNep(ub.Poort):
    def __init__(self, args: Any, metingen: list[dict[str, Any]]) -> None:
        super().__init__(args)
        self.metingen = metingen
        self.gewacht: list[str] = []

    def wacht(self, verwacht: str = "gezond") -> None:
        self.gewacht.append(verwacht)

    def meet_pg(self, uit: str) -> dict[str, Any]:
        return self.metingen.pop(0)


def test_na_export_klaar_blijft_postgresql_een_bewakingsronde_stil(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import inspect

    slaap: list[float] = []
    monkeypatch.setattr(ub.time, "sleep", slaap.append)
    a = _meting_met_instellingen({"x": 1})
    poort = _StilNep(_args(tmp_path), [a, copy.deepcopy(a)])
    meting, fouten = poort.stil_na(ub.EXPORT_KLAAR, "meting-pg-export")
    assert meting == a and fouten == []
    assert sum(slaap) > 30 and poort.gewacht == ["probleem:" + ub.EXPORT_KLAAR] * 2
    poort = _StilNep(_args(tmp_path), [a, _meting_met_instellingen({"x": 2})])
    assert poort.stil_na(ub.EXPORT_KLAAR, "m")[1]
    # 3b gebruikt dit (§5.3 stap 4: de diensten blijven na de export gestopt)
    bron = inspect.getsource(ub.Poort._proeven_138)
    deel_3b = bron.split("deelproef 3b")[1].split("deelproef 4:")[0]
    assert "self.stil_na(EXPORT_KLAAR" in deel_3b


def test_herstelcode_gaat_niet_over_de_commandoregel(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    aanroepen: list[tuple[tuple[str, ...], dict[str, Any]]] = []
    monkeypatch.setattr(ub, "_docker", lambda *a, **k: aanroepen.append((a, k)) or "")
    ub.Poort(_args(tmp_path)).herstel_bundel("b.mgbundle", "GEHEIM-1234")
    (args, kw), = aanroepen
    assert not any("GEHEIM-1234" in a for a in args) and "--code" not in args
    assert "GEHEIM-1234" in kw.get("invoer", "")


def test_deelproef_7_controleert_de_sqlite_bron_na_de_herstart() -> None:
    import inspect

    bron = inspect.getsource(ub.Poort.pg_proeven)
    deel = bron.split("# -- 7 (initdb, omzetting)")[1]
    assert 'self.token_buiten("config-kill")["sqlite"]' in deel
    assert deel.count('token_buiten("config-kill")') >= 2  # vóór de start en na de herstart


def _vol_rapport(jobs_na: int = 6, *, s7b: int | None = None, nieuw: int = 0, verloren: int = 0,
                 gewijzigd: int = 0, tabel_na: int = 2, vorige: str = "1.3.0") -> str:
    """Volledig synthetisch rapport voor ``vulling``; alleen de upgradekant wijkt af."""
    def deel(afwijkend: bool) -> str:
        rij = "| {} | {} | {} | {} | {} | {} | {} |".format
        rijen = [rij("core/mediaguard.db", f"t{i}", 1, 1, 0, 0, 0) for i in range(149 - 9)]
        for tabel, aantal in (("users", 4), ("mediaserver_pending", 3), ("outbox_events", 2),
                              ("encoding_jobs", 2), ("replacement_transactions", 5),
                              ("replacement_journal", 4), ("quarantine_items", 4)):
            na = tabel_na if afwijkend and tabel == "outbox_events" else aantal
            rijen.append(rij("core/mediaguard.db", tabel, aantal, na, 0, 0, 0))
        rijen.append(rij("core/mediaguard.db", "jobs", 6, jobs_na if afwijkend else 6,
                         verloren if afwijkend else 0, gewijzigd if afwijkend else 0,
                         nieuw if afwijkend else 0))
        rijen.append(rij("encode/app.db", "job", 2, 2, 0, 0, 0))
        for fork in ("sonarr-series", "sonarr-anime", "radarr-films", "radarr-animefilms"):
            db = f"{fork}/{fork.split('-')[0]}.db"
            rijen += [rij(db, t, 1, 1, 0, 0, 0) for t in ("VersionInfo", "DelayProfiles")]
        rijen.append(rij("radarr-films/radarr.db", "NamingConfig", 1, 1, 0, 0, 0))
        rijen.append(rij("radarr-animefilms/radarr.db", "NamingConfig", 1, 1, 0, 0, 0))
        extra = (f"\nEigen S7b-hersteltest van de update-dump: {s7b} nieuwe job(s) (x).\n"
                 if afwijkend and s7b is not None else "")
        return ("\n".join(rijen) + "\nOpen overdrachten (mediaserver_pending zonder done_at): "
                "vóór 1, na 1.\n" + extra)

    schema = "".join(
        f"- {s}: Docker unhealthy, herstarts 0, gezondheidsstatus down. Gewijzigde tabellen: "
        "geen.\n  SQLite-hulpbestanden gewijzigd: geen.\n" for s in ("core", "encode"))
    return (f"## Upgradebewijs {vorige} → {vorige}\n\n" + deel(True)
            + "\n## Terugzetten (vorige image + snapshot)\n\n" + deel(False)
            + "\nUpgrade: niets verloren\n\nterugzetten: niets verloren\n\n"
            "4/4 SHA-256 gelijk na update en op de drie terugvalklonen.\n\n" + schema)


def _vulling(tmp_path: Path, tekst: str) -> dict:
    pad = tmp_path / "r.md"
    pad.write_text(tekst, encoding="utf-8")
    return _controleer().vulling(pad)


def test_controleer_rapport_s7b_hersteltest_vermeld_is_groen(tmp_path: Path) -> None:
    assert _vulling(tmp_path, _vol_rapport())[("core/mediaguard.db", "jobs")] == 6
    _vulling(tmp_path, _vol_rapport(7, s7b=1, nieuw=1))
    _vulling(tmp_path, _vol_rapport(8, s7b=2, nieuw=2))


@pytest.mark.parametrize("kwargs", [
    {"jobs_na": 7, "nieuw": 1},                        # onvermeld 6 → 7
    {"jobs_na": 8, "s7b": 1, "nieuw": 2},              # 6 → 8 bij vermelde 1
    {"jobs_na": 7, "s7b": 2, "nieuw": 1},              # vermeld 2, maar 1 gezien
    {"jobs_na": 6, "s7b": 1},                          # vermeld, maar niet aanwezig
    {"jobs_na": 7, "s7b": 1, "nieuw": 0},              # nieuw-kolom klopt niet
    {"jobs_na": 7, "s7b": 1, "nieuw": 1, "verloren": 1},
    {"jobs_na": 7, "s7b": 1, "nieuw": 1, "gewijzigd": 1},
    {"tabel_na": 3},                                   # andere tabel (outbox_events) wijkt af
    {"jobs_na": 7, "s7b": 0, "nieuw": 1},              # nul-regel is niet toegestaan
])
def test_controleer_rapport_s7b_hersteltest_afwijking_is_rood(tmp_path: Path, kwargs: Any) -> None:
    with pytest.raises(AssertionError):
        _vulling(tmp_path, _vol_rapport(**kwargs))

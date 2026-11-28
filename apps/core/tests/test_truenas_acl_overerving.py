"""Update 1.2.2 → 1.3.x op een TrueNAS-dataset met preset Apps (ZFS, NFSv4-ACL).

De preset zet ``aclinherit=passthrough``: nieuwe mappen en bestanden krijgen de geërfde ACL
(0770) en de aanmaakmodus van ``mkdir``/``open`` telt niet. ``chmod`` werkt wel
(``aclmode=passthrough``). 1.3.0 vertrouwde op de aanmaakmodus en weigerde daardoor zijn
eigen cursorsleutel en herstelset, waarna de back-up vóór de update mislukte.
"""

from __future__ import annotations

import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

import pytest
import test_herstartpunten as punten
from test_herstelfasen import gevulde_installatie, schrijf_en_stop  # noqa: F401
from test_upgradebewijs import ub

from mediaguard import aio, event_keys
from mediaguard.maintenance import preupdate

installatie = gevulde_installatie
VOORTGANG = ("jobs", "replacement_transactions", "replacement_journal", "quarantine_items",
             "audit_events")


@pytest.fixture
def geerfde_acl(monkeypatch):
    """Nieuwe objecten krijgen 0770, ongeacht de gevraagde modus (zoals ZFS passthrough)."""
    mkdir, openen = os.mkdir, os.open

    def nieuwe_map(path, mode=0o777, *, dir_fd=None):
        mkdir(path, mode, dir_fd=dir_fd)
        os.chmod(path, 0o770, dir_fd=dir_fd)

    def open_(path, flags, mode=0o777, *, dir_fd=None):
        nieuw = False
        if flags & os.O_CREAT:
            try:
                os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                nieuw = True
        fd = openen(path, flags, mode, dir_fd=dir_fd)
        if nieuw:
            os.fchmod(fd, 0o770)
        return fd

    monkeypatch.setattr(os, "mkdir", nieuwe_map)
    monkeypatch.setattr(os, "open", open_)


@pytest.fixture
def appdata_122(tmp_path, monkeypatch):
    """Gevulde 1.2.2-appdata zoals de releasefixture, met de 1.2.2-geheimenrechten."""
    monkeypatch.delenv("MG_SECRETS_DIR", raising=False)
    config = tmp_path / "config"
    ub.herstel(ub.FIXTURES / "core-1.2.2.sql", config / "core" / "mediaguard.db")
    geheimen = config / "secrets" / "internal"
    geheimen.mkdir(parents=True)
    (geheimen / "token").write_text("proef\n")  # gitleaks:allow - synthetische testwaarde
    for pad, modus in ((config / "secrets", 0o750), (geheimen, 0o750),
                       (geheimen / "token", 0o640)):
        pad.chmod(modus)
    return config


def _rechten(pad: Path) -> int:
    return stat.S_IMODE(pad.lstat().st_mode)


def _versies(db: Path) -> set[str]:
    with closing(sqlite3.connect(db)) as conn:
        return {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}


def test_cursorsleutel_ontstaat_met_eigen_rechten_bij_geerfde_acl(tmp_path, geerfde_acl):
    sleutel = tmp_path / "secrets" / event_keys.KEY_REF
    waarde = event_keys.ensure_key(sleutel)
    assert len(waarde) == 32
    assert _rechten(sleutel) == 0o600 and _rechten(sleutel.parent) == 0o700
    assert event_keys.read_existing_key(sleutel) == waarde


def test_update_van_122_slaagt_op_geerfde_acl_zonder_verlies(appdata_122, geerfde_acl):
    kern = appdata_122 / "core" / "mediaguard.db"
    voor = ub.meet_db(kern)
    oude_versies = _versies(kern)
    env: dict[str, str] = {}
    regels = aio.before_services(env, appdata_122, None, migrate_core=True)
    archief = Path(env["MG_PRE_UPDATE_SET"])
    assert any("back-up vóór de update gemaakt" in r for r in regels)
    assert not preupdate.verify(archief)
    assert {_rechten(p) for p in (archief, *archief.rglob("*")) if p.is_dir()} == {0o700}
    assert {_rechten(p) for p in archief.rglob("*") if p.is_file()} == {0o600}
    # Alle rijen en waarden van vóór de update zijn er nog (nieuwe kolommen en rijen mogen).
    db = "core/mediaguard.db"
    fouten, _, _ = ub.vergelijk({"databases": {db: voor}}, {"databases": {db: ub.meet_db(kern)}})
    assert fouten == []
    assert all(voor["tabellen"][t]["rijen"] for t in VOORTGANG)
    # De terugweg naar 1.2.2: de set bevat de database van vóór de update, ongewijzigd.
    assert ub.meet_db(archief / "mediaguard.db") == voor
    assert _versies(archief / "mediaguard.db") == oude_versies
    # De 1.2.2-geheimen blijven zoals ze waren; alleen de nieuwe sleutelmap is afgeschermd.
    assert _rechten(appdata_122 / "secrets") == 0o750
    assert _rechten(appdata_122 / "secrets" / "internal" / "token") == 0o640
    assert _rechten(event_keys.key_path(kern.parent)) == 0o600


def test_geweigerde_chmod_laat_122_ongemoeid_met_exacte_oorzaak(appdata_122, monkeypatch):
    """aclmode=restricted: chmod wordt geweigerd. Dan geen update en een precieze melding."""
    kern = appdata_122 / "core" / "mediaguard.db"
    event_keys.ensure_key(event_keys.key_path(kern.parent))
    voor, oude_versies = ub.meet_db(kern), _versies(kern)

    def fchmod_geweigerd(fd, _mode):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(preupdate.os, "fchmod", fchmod_geweigerd)
    env: dict[str, str] = {}
    with pytest.raises(RuntimeError) as fout:
        aio.before_services(env, appdata_122, None, migrate_core=True)
    tekst = str(fout.value)
    assert "diensten en migratie zijn niet gestart" in tekst
    assert "toegangsrechten van de herstelset konden niet worden gezet" in tekst
    assert "verwacht 0700" in tekst and "Operation not permitted" in tekst
    assert "MG_PRE_UPDATE_SET" not in env
    assert ub.meet_db(kern) == voor and _versies(kern) == oude_versies
    assert not [p for p in (kern.parent / "backups" / preupdate.FOLDER).glob("*")
                if p.is_dir()]


@pytest.mark.parametrize("na_terugzetten", ["voortgang", "gecheckpoint", "schema"])
def test_mislukte_130_poging_daarna_122_en_opnieuw_bijwerken(appdata_122, monkeypatch,
                                                            na_terugzetten):
    """Zo staat de NAS nu: 1.3.0 liet een archiveerfase achter en 1.2.2 werkte daarna door."""
    kern = appdata_122 / "core" / "mediaguard.db"
    fase = kern.parent / preupdate.COMMIT_ORIGIN
    with monkeypatch.context() as oud:
        def weiger(*_args, **_kwargs):
            raise preupdate.SetError("de toegangsrechten van de herstelset kloppen niet")

        oud.setattr(preupdate, "_check_archive_access", weiger)
        with pytest.raises(RuntimeError, match="diensten en migratie zijn niet gestart"):
            aio.before_services({}, appdata_122, None, migrate_core=True)
    assert preupdate._read_proof(fase)["fase"] == "archiveren"
    with closing(sqlite3.connect(kern)) as conn, conn:  # 1.2.2 draait weer en schrijft voortgang
        conn.execute("INSERT INTO audit_events(ts, actor, action) "
                     "VALUES ('2026-11-28T12:00:00+00:00', 'proef', 'na-terugzetten')")
        if na_terugzetten == "gecheckpoint":  # 1.2.2 wijzigt een taak en sluit netjes af
            conn.execute("UPDATE jobs SET progress=0.5 WHERE id=(SELECT min(id) FROM jobs)")
        if na_terugzetten == "schema":
            conn.execute("INSERT INTO schema_migrations VALUES ('999_onbekend', 'proef')")
    with closing(sqlite3.connect(kern)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    voor = ub.meet_db(kern)
    env: dict[str, str] = {}
    if na_terugzetten == "schema":
        with pytest.raises(RuntimeError, match="onbewezen oorspronkelijke stand"):
            aio.before_services(env, appdata_122, None, migrate_core=True)
        assert preupdate._read_proof(fase)["fase"] == "archiveren"
        assert ub.meet_db(kern) == voor
        return
    aio.before_services(env, appdata_122, None, migrate_core=True)
    archief = Path(env["MG_PRE_UPDATE_SET"])
    assert ub.meet_db(archief / "mediaguard.db") == voor
    db = "core/mediaguard.db"
    fouten, _, _ = ub.vergelijk({"databases": {db: voor}}, {"databases": {db: ub.meet_db(kern)}})
    assert fouten == []
    assert not fase.exists()


def test_wereldleesbare_sleutel_van_andere_eigenaar_blijft_geweigerd(tmp_path, monkeypatch):
    sleutel = tmp_path / "secrets" / event_keys.KEY_REF
    event_keys.ensure_key(sleutel)
    sleutel.chmod(0o644)
    inhoud = sleutel.read_bytes()
    echt = os.fstat

    def vreemde_eigenaar(fd):
        info = echt(fd)
        if stat.S_ISREG(info.st_mode):
            waarden = list(info)
            waarden[stat.ST_UID] = info.st_uid + 1
            return os.stat_result(waarden)
        return info

    aanpassingen: list[str] = []
    monkeypatch.setattr(event_keys.os, "fstat", vreemde_eigenaar)
    monkeypatch.setattr(event_keys.os, "geteuid", lambda: 0)  # ook root neemt haar niet over
    monkeypatch.setattr(event_keys.os, "fchown", lambda *a: aanpassingen.append("chown"))
    with pytest.raises(PermissionError, match="onveilig .*voor iedereen toegankelijk"):
        event_keys.ensure_key(sleutel, (os.getuid(), os.getgid()))
    assert aanpassingen == []
    assert _rechten(sleutel) == 0o644 and sleutel.read_bytes() == inhoud


def test_herstelset_met_te_ruime_rechten_noemt_bestand_en_rechten(tmp_path):
    kern = tmp_path / "core" / "mediaguard.db"
    ub.herstel(ub.FIXTURES / "core-1.2.2.sql", kern)
    archief = preupdate.make_set(kern.parent / "backups" / preupdate.FOLDER, kern,
                                 encode_dir=None, reason="update")
    (archief / "mediaguard.db").chmod(0o640)
    with pytest.raises(preupdate.SetError, match=r"mediaguard\.db heeft 0640 .*verwacht 0600"):
        preupdate._check_archive_access(archief)


@pytest.mark.parametrize("wissel", ["bestand", "map"])
def test_verwisseling_door_koppeling_laat_bestand_buiten_de_set_ongemoeid(tmp_path, monkeypatch,
                                                                         wissel):
    """TOCTOU: een ingang wordt tussen meting en openen door een koppeling naar buiten vervangen."""
    root = tmp_path / "set"
    (root / "encode").mkdir(parents=True)
    (root / "meta.json").write_text("{}")
    (root / "encode" / "app.db").write_text("x")
    buiten = tmp_path / "buiten"
    buiten.mkdir()
    (buiten / "app.db").write_text("y")
    for pad in (buiten, buiten / "app.db"):
        pad.chmod(0o755 if pad.is_dir() else 0o644)
    naam, doel = ("meta.json", buiten / "app.db") if wissel == "bestand" else ("encode", buiten)
    echt = os.stat

    def meet_dan_wissel(pad, *args, **kwargs):
        info = echt(pad, *args, **kwargs)
        if pad == naam and kwargs.get("dir_fd") is not None:
            ingang = root / naam
            if ingang.is_dir() and not ingang.is_symlink():
                (ingang / "app.db").unlink()
                ingang.rmdir()
            elif not ingang.is_symlink():
                ingang.unlink()
            ingang.symlink_to(doel)
        return info

    monkeypatch.setattr(preupdate.os, "stat", meet_dan_wissel)
    preupdate._secure_tree(root, None, restrict=True)
    monkeypatch.undo()
    assert _rechten(buiten) == 0o755 and _rechten(buiten / "app.db") == 0o644
    assert _rechten(root) == 0o700
    with pytest.raises(preupdate.SetError, match="kloppen niet"):
        preupdate._check_archive_access(root)


@pytest.mark.parametrize("na", ["gecheckpoint", "doorgewerkt"])
def test_verloren_wal_daarna_checkpoint_weigert_bij_lagere_voortgang(tmp_path, installatie, na):
    """Bewezen voortgang 90 staat in de WAL van de onderbroken poging; die WAL raakt weg en een
    latere schrijver checkpoint. Lagere voortgang (80) wordt geweigerd, hogere (95) niet."""
    core, enc = tmp_path / "core", tmp_path / "encode/app.db"
    schrijf_en_stop(enc, "db.execute('UPDATE job SET percent=90')\ndb.commit()")
    punten.onderbreek(tmp_path, "update", "voor-archief")
    enc.with_name("app.db-wal").rename(tmp_path / "wal")
    with closing(sqlite3.connect(enc)) as conn, conn:
        conn.execute("UPDATE job SET percent=?", (80 if na == "gecheckpoint" else 95,))
    with closing(sqlite3.connect(enc)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    if na == "doorgewerkt":
        punten.herstart(tmp_path)
        assert punten.stand(core / "mediaguard.db", enc)[3] == [(95,)]
        return
    voor = punten.bestandsinhoud(tmp_path)
    with pytest.raises(RuntimeError, match="bewezen voortgang ontbreekt.*staat op 80.*was 90"):
        punten.herstart(tmp_path)
    assert punten.bestandsinhoud(tmp_path) == voor
    assert (core / preupdate.COMMIT_ORIGIN).exists()


HERSTART_122 = {  # de resets uit planner.py van 1.2.2 bij de backendstart
    "herstart": "UPDATE job SET status='wacht',worker_id=NULL,proces_pid=NULL,cache_reservering=0,"
                "percent=0,fout='hersteld na backendherstart'",
    "deelbestand": "UPDATE job SET status='wacht'; UPDATE job SET proces_pid=NULL,worker_id=NULL,"
                   "cache_reservering=0,percent=0 WHERE status='wacht'",
}


@pytest.mark.parametrize("wal", ["behouden", "kwijt"])
@pytest.mark.parametrize("reset", sorted(HERSTART_122))
def test_herstart_van_122_na_terugzetten_wordt_aanvaard(tmp_path, installatie, wal, reset):
    """Een job liep (90) tijdens de 1.3.0-poging; 1.2.2 zet hem na het terugzetten op wacht/0."""
    core, enc = tmp_path / "core", tmp_path / "encode/app.db"
    schrijf_en_stop(enc, "db.execute('UPDATE job SET percent=90')\ndb.commit()")
    punten.onderbreek(tmp_path, "update", "voor-archief")
    if wal == "kwijt":
        enc.with_name("app.db-wal").rename(tmp_path / "wal")
    with closing(sqlite3.connect(enc)) as conn, conn:
        conn.executescript(HERSTART_122[reset])
    with closing(sqlite3.connect(enc)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    punten.herstart(tmp_path)
    assert punten.stand(core / "mediaguard.db", enc)[3] == [(0,)]
    assert not (core / preupdate.COMMIT_ORIGIN).exists()

"""TrueNAS-dataset met preset Apps: NFSv4-ACL, ``aclmode=restricted`` (chmod geweigerd).

De ACL is nagebootst zoals ZFS haar als ``system.nfs4_acl_xdr`` toont (truenas/zfs,
zpl_xattr.c): middleware ``pool.dataset.create`` met share_type APPS zet NFS4_RESTRICTED
(``owner@`` Full Control, ``group@`` Modify) plus ``user 568`` Modify, alle drie overerfbaar.
Een nieuw object erft ze met de vlag INHERITED en krijgt 0770, ongeacht de aanmaakmodus.
"""

from __future__ import annotations

import errno
import os
import sqlite3
import stat
import struct
import threading
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import test_herstartpunten as punten
from test_herstelfasen import gevulde_installatie  # noqa: F401
from test_truenas_acl_overerving import appdata_122  # noqa: F401
from test_upgradebewijs import ub

from mediaguard import aio, event_keys, nfs4_acl
from mediaguard.maintenance import preupdate

installatie = gevulde_installatie
FULL, MODIFY, READ = 0x001F01FF, 0x001301BF, 0x00120089
METADATA = 0x00120088
INHERIT, INHERITED, GROUP = 0x03, 0x80, 0x40
UID, GID = os.getuid(), os.getgid()  # de app-gebruiker (568) in deze proef


def ace(who: str | int, mask: int, *, flags: int = 0, deny: bool = False,
        group: bool = False) -> tuple:
    special = {"owner@": 1, "group@": 2, "everyone@": 3}.get(who)
    if who == "group@" or group:
        flags |= GROUP
    return (int(deny), flags, 1 if special else 0, mask, special or who)


def xdr(*entries: tuple) -> bytes:
    return struct.pack(">II", 0, len(entries)) + b"".join(struct.pack(">5I", *e) for e in entries)


BUILTIN_USERS = 545


def apps(isdir: bool) -> bytes:
    """De geërfde ACL van preset Apps op een nieuw object (besluit HERSTEL3 punt 5):
    owner@ Full, group@ Modify, builtin_users (545) Modify, builtin_administrators (544) Full
    en apps (568) Modify. Zo meldde de NAS: groep 545 met masker 0x001301ff."""
    flags = INHERITED | (INHERIT if isdir else 0)
    return xdr(ace("owner@", FULL, flags=flags), ace("group@", MODIFY, flags=flags),
               ace(BUILTIN_USERS, 0x001301FF, flags=flags, group=True),
               ace(nfs4_acl.ADMIN_GID, FULL, flags=flags, group=True),
               ace(UID, MODIFY, flags=flags))


def toegestaan(isdir: bool) -> bytes:
    """Preset met alleen de toegestane regels: owner@, 544 en apps (568)."""
    flags = INHERITED | (INHERIT if isdir else 0)
    return xdr(ace("owner@", FULL, flags=flags),
               ace(nfs4_acl.ADMIN_GID, FULL, flags=flags, group=True),
               ace(UID, MODIFY, flags=flags))


def triviaal(mode: int) -> bytes:
    """Na Strip ACL: de ACL die ZFS uit de modus afleidt (zfs_acl.c, acl_trivial_create)."""
    def rechten(bits: int, eigen: bool) -> int:
        mask = METADATA | (0x1 if bits & 4 else 0) | (0x46 if bits & 2 else 0) | \
            (0x20 if bits & 1 else 0)
        return mask | (0x000C0110 if eigen else 0)
    return xdr(ace("owner@", rechten(mode >> 6 & 7, True)),
               ace("group@", rechten(mode >> 3 & 7, False)),
               ace("everyone@", rechten(mode & 7, False)))


def ingekort(isdir: bool) -> bytes:
    """Zoals de gebruiker het bij de Hub probeerde: alleen owner@ en user apps."""
    flags = INHERITED | (INHERIT if isdir else 0)
    return xdr(ace("owner@", FULL, flags=flags), ace(UID, MODIFY, flags=flags))


@pytest.fixture
def nfs4(tmp_path, monkeypatch):
    """Onder tmp_path: geërfde ACL (0770 bij aanmaken) en chmod geweigerd (restricted).
    ``staat["acl"]`` is een functie isdir -> XDR, ``triviaal`` (Strip ACL op TrueNAS) of None
    (geen ACL)."""
    staat = {"acl": toegestaan, "restricted": True}
    echte_getxattr, echte_fchmod, echte_chmod = os.getxattr, os.fchmod, os.chmod
    echte_mkdir, echte_open = os.mkdir, os.open
    root = str(tmp_path)

    def pad(target, dir_fd=None) -> str:
        if isinstance(target, int):
            return os.readlink(f"/proc/self/fd/{target}")
        if dir_fd is not None:
            return os.path.join(os.readlink(f"/proc/self/fd/{dir_fd}"), os.fspath(target))
        return os.path.abspath(target)

    def erft() -> bool:  # niet-triviale ACL: 0770 bij aanmaken, chmod geweigerd
        return staat["acl"] not in (None, triviaal)

    def binnen(target, dir_fd=None) -> bool:
        return pad(target, dir_fd).startswith(root)

    def getxattr(target, name, *, follow_symlinks=True):
        if name == nfs4_acl.XATTR and binnen(target):
            if staat["acl"] is None:
                raise OSError(errno.ENODATA, "No data available")
            info = os.stat(pad(target), follow_symlinks=False)
            if staat["acl"] is triviaal:
                return triviaal(info.st_mode)
            return staat["acl"](stat.S_ISDIR(info.st_mode))
        if isinstance(target, int):
            return echte_getxattr(target, name)
        return echte_getxattr(target, name, follow_symlinks=follow_symlinks)

    def fchmod(fd, mode):
        if staat["restricted"] and erft() and binnen(fd):
            raise PermissionError(errno.EPERM, "Operation not permitted")
        return echte_fchmod(fd, mode)

    def chmod(target, mode, *, dir_fd=None, follow_symlinks=True):
        if staat["restricted"] and erft() and binnen(target, dir_fd):
            raise PermissionError(errno.EPERM, "Operation not permitted")
        return echte_chmod(target, mode, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

    def mkdir(target, mode=0o777, *, dir_fd=None):
        echte_mkdir(target, mode, dir_fd=dir_fd)
        if erft() and binnen(target, dir_fd):
            echte_chmod(target, 0o770, dir_fd=dir_fd)

    def open_(target, flags, mode=0o777, *, dir_fd=None):
        nieuw = False
        if flags & os.O_CREAT:
            try:
                os.stat(target, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                nieuw = True
        fd = echte_open(target, flags, mode, dir_fd=dir_fd)
        if nieuw and erft() and binnen(fd):
            echte_fchmod(fd, 0o770)
        return fd

    for naam, functie in (("getxattr", getxattr), ("fchmod", fchmod), ("chmod", chmod),
                          ("mkdir", mkdir), ("open", open_)):
        monkeypatch.setattr(os, naam, functie)
    return staat


def _rechten(p: Path) -> int:
    return stat.S_IMODE(p.lstat().st_mode)


def _info(uid: int = UID, gid: int = GID, mode: int = 0o100770) -> os.stat_result:
    waarden = [mode, 0, 0, 1, uid, gid, 32, 0, 0, 0]
    return os.stat_result(waarden)


def _met(data: bytes, info: os.stat_result | None) -> bool:
    echt = nfs4_acl._read
    try:
        nfs4_acl._read = lambda _t, _i=None: data
        return nfs4_acl.check(0, info or _info(), (UID, GID))
    finally:
        nfs4_acl._read = echt


# --- De ACL-regels die worden aanvaard -------------------------------------------------------

@pytest.mark.parametrize("acl", [
    pytest.param(toegestaan(False), id="preset-toegestaan-bestand"),
    pytest.param(toegestaan(True), id="preset-toegestaan-map"),
    pytest.param(ingekort(False), id="ingekort"),
    pytest.param(xdr(ace("owner@", FULL), ace("everyone@", METADATA)), id="triviaal-0600"),
    pytest.param(xdr(ace("owner@", FULL), ace(0, FULL), ace(0, FULL, group=True),
                     ace(nfs4_acl.ADMIN_GID, MODIFY, group=True)), id="root-en-beheerders"),
    pytest.param(xdr(ace("owner@", FULL), ace("everyone@", READ, deny=True)), id="deny"),
])
def test_afschermende_acl_wordt_aanvaard(acl):
    assert _met(acl, None) is True


@pytest.mark.parametrize("regel", [
    ace(4242, READ, flags=INHERIT | 0x08),
    ace("everyone@", READ, flags=0x01 | 0x08),
    ace(4243, FULL, flags=0x08),
], ids=["gebruiker-4242", "everyone-file-inherit", "gebruiker-4243-full"])
def test_alleen_overerven_geldt_op_een_map_niet_op_een_bestand(regel):
    """Review R-VEILIG-2: ZFS slaat INHERIT_ONLY alleen bij mappen over."""
    acl = xdr(ace("owner@", FULL), ace("everyone@", READ, deny=True), regel)
    assert _met(acl, _info(mode=0o40770)) is True
    with pytest.raises(nfs4_acl.AclError, match="moeten weg.*Herstel:"):
        _met(acl, None)


@pytest.mark.parametrize("regel", [
    (2, 0, 0, READ, 1001), (3, 0, 0, READ, 1001), (5, 0, 0, READ, 1001),  # audit, alarm, object
    (0, 0x10, 0, READ, 0), (0, 0x20, 0, READ, 0),  # onbekende vlaggen
    (0, 0, 7, FULL, 0), (0, 0, 2, FULL, 0),  # review R-TECH-2: onbekende partijsoort
], ids=["audit", "alarm", "object", "vlag-10", "vlag-20", "partijsoort-7", "partijsoort-2"])
def test_onbekende_soort_vlag_of_partij_wordt_geweigerd(regel):
    with pytest.raises(nfs4_acl.AclError, match="onbekend of beschadigd.*Herstel:"):
        _met(xdr(ace("owner@", FULL), regel), None)


@pytest.mark.parametrize("gid", [GID, 0, nfs4_acl.ADMIN_GID])
def test_group_at_met_meer_dan_metadata_wordt_geweigerd(gid):
    """Besluit HERSTEL3 punt 2: group@ hoort niet bij de toegestane partijen."""
    acl = xdr(ace("owner@", FULL), ace("group@", MODIFY), ace(UID, MODIFY))
    with pytest.raises(nfs4_acl.AclError, match="group@ 0x001301bf"):
        _met(acl, _info(gid=gid))


@pytest.mark.parametrize("mode", [0o600, 0o700, 0o770, 0o640, 0o777, 0o40770])
def test_triviale_acl_na_strip_acl_laat_de_modusbits_beslissen(mode):
    assert _met(triviaal(mode), _info(mode=0o100000 | mode)) is False


@pytest.mark.parametrize("acl", [
    pytest.param(xdr(ace("owner@", FULL), ace("group@", METADATA), ace("everyone@", METADATA)),
                 id="owner-delete"),
    pytest.param(xdr(ace("owner@", 0x001E019F, flags=INHERIT)), id="overervend"),
    pytest.param(xdr(ace("owner@", 0x001E019F), ace(UID, READ)), id="benoemde-gebruiker"),
])
def test_bijna_triviale_acl_telt_als_acl(acl):
    """Alleen wat ZFS zelf triviaal noemt (ace_trivial_common) laat de modusbits beslissen."""
    assert _met(acl, None) is True


def test_preset_apps_van_de_nas_noemt_alle_regels_en_strip_acl(tmp_path):
    """De melding van de NAS (groep 545, masker 0x001301ff): pad, eigenaar, modus, alle
    regels die weg moeten, de errno en de herstelstap."""
    with pytest.raises(nfs4_acl.AclError) as fout:
        _met(apps(False), None)
    tekst = str(fout.value)
    for deel in ("eigenaar", "modus 0770", "group@ 0x001301bf", "groep 545 0x001301ff",
                 "errno EACCES", "Strip ACL (recursief) op de dataset", "apps:apps (568)"):
        assert deel in tekst, deel
    assert "groep 544" not in tekst and f"gebruiker {UID}" not in tekst
    assert fout.value.errno == errno.EACCES
    assert nfs4_acl.dataset(tmp_path)  # koppelpunt of ZFS-dataset uit mountinfo


def test_dataset_uit_mountinfo(tmp_path, monkeypatch):
    info = tmp_path / "mountinfo"
    info.write_text("22 1 0:21 / / rw - ext4 /dev/sda1 rw\n"
                    "99 22 0:55 / /config rw,relatime - zfs tank/apps/mediaguard rw,xattr\n"
                    "98 22 0:56 / /data rw - nfs nas:/data rw\n")
    echte = open

    def open_(pad, *a, **k):
        return echte(info if pad == "/proc/self/mountinfo" else pad, *a, **k)

    monkeypatch.setattr("builtins.open", open_)
    assert nfs4_acl.dataset("/config/core/mediaguard.db") == "tank/apps/mediaguard"
    assert nfs4_acl.dataset("/data/x") == "/data"
    assert nfs4_acl.dataset("/configx") == "/"


# --- Negatieve gevallen: elke weigering noemt de regel en een herstelstap ---------------------

@pytest.mark.parametrize(("acl", "info", "wie"), [
    pytest.param(xdr(ace("owner@", FULL), ace("everyone@", READ)), None, "everyone@",
                 id="everyone-leest"),
    pytest.param(xdr(ace("owner@", FULL), ace(4242, READ)), None, "gebruiker 4242",
                 id="andere-gebruiker"),
    pytest.param(xdr(ace("owner@", FULL), ace(100, MODIFY, group=True)), None, "groep 100",
                 id="groep-users"),
    pytest.param(apps(False), _info(gid=100), "group@", id="group-at-van-users"),
    pytest.param(xdr(ace("owner@", FULL), ace("everyone@", 0x00040000)), None, "everyone@",
                 id="everyone-schrijft-acl"),
])
def test_te_ruime_acl_wordt_geweigerd(acl, info, wie):
    with pytest.raises(nfs4_acl.AclError) as fout:
        _met(acl, info)
    assert wie in str(fout.value) and "Herstel:" in str(fout.value)


@pytest.mark.parametrize("acl", [
    pytest.param(b"", id="leeg"),
    pytest.param(xdr(ace("owner@", FULL))[:-4], id="afgekapt"),
    pytest.param(struct.pack(">II", 0, 0), id="nul-regels"),
    pytest.param(xdr((2, 0, 0, READ, UID)), id="audit-regel"),
    pytest.param(xdr((0, 0, 1, READ, 9)), id="onbekende-partij"),
    pytest.param(xdr((0, 0x100, 0, READ, UID)), id="onbekende-vlag"),
    pytest.param(xdr(ace(UID, 0x00200000)), id="onbekend-recht"),
])
def test_onbekende_of_beschadigde_acl_wordt_geweigerd(acl):
    with pytest.raises(nfs4_acl.AclError, match="onbekend of beschadigd.*Herstel:"):
        _met(acl, None)


def test_onleesbare_acl_wordt_geweigerd(tmp_path, monkeypatch):
    def geweigerd(*_a, **_k):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(os, "getxattr", geweigerd)
    with pytest.raises(nfs4_acl.AclError, match="niet leesbaar.*Herstel:"):
        nfs4_acl.check(tmp_path, tmp_path.stat(), (UID, GID))


def test_zonder_acl_gelden_de_modusbits(tmp_path):
    assert nfs4_acl.check(tmp_path, tmp_path.stat(), (UID, GID)) is False


# --- Cursorsleutel en herstelset op de dataset ------------------------------------------------

@pytest.mark.parametrize("acl", [toegestaan, ingekort], ids=["preset-toegestaan", "ingekort"])
def test_cursorsleutel_op_restricted_dataset(tmp_path, nfs4, acl):
    nfs4["acl"] = acl
    sleutel = tmp_path / "secrets" / event_keys.KEY_REF
    waarde = event_keys.ensure_key(sleutel)
    assert _rechten(sleutel) == 0o770 and _rechten(sleutel.parent) == 0o770  # chmod geweigerd
    assert event_keys.read_existing_key(sleutel) == waarde == event_keys.ensure_key(sleutel)


@pytest.mark.parametrize("acl", [triviaal, None], ids=["strip-acl", "geen-acl"])
def test_strip_acl_zet_gewone_rechten(tmp_path, nfs4, acl):
    nfs4["acl"] = acl  # Strip ACL: triviale ACL, chmod werkt ook bij aclmode=restricted
    sleutel = tmp_path / "secrets" / event_keys.KEY_REF
    event_keys.ensure_key(sleutel)
    assert _rechten(sleutel) == 0o600 and _rechten(sleutel.parent) == 0o700


def test_cursorsleutel_bij_verse_preset_apps_wordt_geweigerd(tmp_path, nfs4):
    nfs4["acl"] = apps
    sleutel = tmp_path / "secrets" / event_keys.KEY_REF
    with pytest.raises(PermissionError, match="groep 545.*Strip ACL"):
        event_keys.ensure_key(sleutel)
    assert not sleutel.exists()


def test_strip_acl_met_te_ruime_rechten_en_geweigerde_chmod(tmp_path, monkeypatch):
    sleutel = tmp_path / "secrets" / event_keys.KEY_REF
    event_keys.ensure_key(sleutel)
    sleutel.chmod(0o640)

    def geweigerd(*_a):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "fchmod", geweigerd)
    with pytest.raises(PermissionError, match="konden niet worden hersteld.*errno EPERM.*"
                                             "Herstel: Strip ACL"):
        event_keys.ensure_key(sleutel)
    with pytest.raises(PermissionError, match="kloppen niet.*Herstel: chmod 600"):
        event_keys.read_existing_key(sleutel)


def test_te_ruime_acl_op_de_sleutel_wordt_geweigerd(tmp_path, nfs4):
    sleutel = tmp_path / "secrets" / event_keys.KEY_REF
    event_keys.ensure_key(sleutel)
    nfs4["acl"] = lambda isdir: xdr(ace("owner@", FULL), ace("everyone@", READ))
    with pytest.raises(PermissionError, match="everyone@.*Herstel:"):
        event_keys.read_existing_key(sleutel)
    nfs4["restricted"] = False  # ook als chmod wel werkt (aclmode=passthrough)
    with pytest.raises(PermissionError, match="everyone@"):
        event_keys.ensure_key(sleutel)


def test_geweigerde_sleutel_blijft_niet_leesbaar_achter(tmp_path, nfs4):
    """Review R-VEILIG-1: de map erft everyone@ READ alleen naar bestanden (INHERIT_ONLY op
    de map); het nieuwe sleutelbestand krijgt die regel. Weigeren, en geen sleutel op schijf."""
    def acl(isdir):
        if isdir:
            return xdr(ace("owner@", FULL), ace("everyone@", READ, flags=0x01 | 0x08))
        return xdr(ace("owner@", FULL), ace("everyone@", READ, flags=INHERITED))
    nfs4["acl"] = acl
    sleutel = tmp_path / "secrets" / event_keys.KEY_REF
    with pytest.raises(PermissionError, match="everyone@.*Herstel:"):
        event_keys.ensure_key(sleutel)
    assert not sleutel.exists()
    assert [p.name for p in sleutel.parent.iterdir()] == []


def test_bestaande_sleutel_blijft_bij_een_te_ruime_acl(tmp_path, nfs4):
    sleutel = tmp_path / "secrets" / event_keys.KEY_REF
    nfs4["acl"] = toegestaan
    waarde = event_keys.ensure_key(sleutel)
    nfs4["acl"] = lambda isdir: xdr(ace("owner@", FULL), ace("everyone@", READ))
    with pytest.raises(PermissionError, match="everyone@"):
        event_keys.ensure_key(sleutel)
    assert sleutel.read_bytes() == waarde  # weigeren vernietigt niets


def test_herstelset_op_restricted_dataset_en_te_ruime_acl(tmp_path, nfs4):
    kern = tmp_path / "core" / "mediaguard.db"
    ub.herstel(ub.FIXTURES / "core-1.2.2.sql", kern)
    archief = preupdate.make_set(kern.parent / "backups" / preupdate.FOLDER, kern,
                                 encode_dir=None, reason="update")
    assert _rechten(archief) == 0o770
    preupdate._check_archive_access(archief)
    nfs4["acl"] = lambda isdir: xdr(ace("owner@", FULL), ace(4242, READ))
    with pytest.raises(preupdate.SetError, match="niet afgeschermd.*gebruiker 4242.*Herstel:"):
        preupdate._check_archive_access(archief)


# --- Onderbroken 1.3.0-update, daarna 1.2.2 met haar eigen opruiming --------------------------

OUD = "2020-01-01T00:00:00+00:00"
# De oudste rij zoals housekeeping.prune van 1.2.2 haar wist: eerst oud genoeg en afgerond.
OPRUIMING_122 = {
    "jobs": (f"UPDATE jobs SET status='succeeded', finished_at='{OUD}' "
             "WHERE id=(SELECT min(id) FROM jobs)",
             "DELETE FROM jobs WHERE id=(SELECT min(id) FROM jobs)"),
    "outbox_events": (f"UPDATE outbox_events SET ts='{OUD}' "
                      "WHERE id=(SELECT min(id) FROM outbox_events)",
                      "DELETE FROM outbox_events WHERE id=(SELECT min(id) FROM outbox_events)"),
    "audit_events": (f"UPDATE audit_events SET ts='{OUD}' "
                     "WHERE id=(SELECT min(id) FROM audit_events)",
                     "DELETE FROM audit_events WHERE id=(SELECT min(id) FROM audit_events)"),
    "sessions": ("", "DELETE FROM sessions WHERE rowid=(SELECT max(rowid) FROM sessions)"),
}
ALLE_OUDE_EVENTS = (f"UPDATE outbox_events SET ts='{OUD}'",  # ook de nieuwste: 1.2.2-schema
                    f"DELETE FROM outbox_events WHERE ts<='{OUD}'")


def _met_rijen(kern: Path, tabel: str) -> None:
    with closing(sqlite3.connect(kern)) as conn:
        assert conn.execute(f"SELECT count(*) FROM {tabel}").fetchone()[0] >= 2  # noqa: S608


def _sql(kern: Path, sql: str) -> None:
    with closing(sqlite3.connect(kern)) as conn, conn:
        conn.executescript(sql)
    with closing(sqlite3.connect(kern)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def _nachtbackup(kern: Path, dagen: int) -> Path:
    """Een back-up zoals 1.2.2 die 's nachts maakt, ``dagen`` na nu (negatief: ervoor)."""
    stempel = datetime.now(UTC) + timedelta(days=dagen)
    doel = kern.parent / "backups" / f"mediaguard-auto-{stempel:%Y%m%dT%H%M%SZ}.db"
    doel.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(kern)) as bron, closing(sqlite3.connect(doel)) as kopie:
        bron.backup(kopie)
    return doel


@pytest.mark.parametrize("opruiming", sorted(OPRUIMING_122))
def test_onderbroken_130_daarna_opruiming_door_122_wordt_afgemaakt(tmp_path, installatie,
                                                                  opruiming):
    core, enc = tmp_path / "core", tmp_path / "encode/app.db"
    kern = core / "mediaguard.db"
    klaar, wis = OPRUIMING_122[opruiming]
    if opruiming == "sessions":
        _sql(kern, "INSERT INTO sessions(token_hash,user_id,csrf_token,created_at,expires_at) "
                   "SELECT 'proef',min(id),'proef','2026-11-28T10:00:00+00:00',"
                   "'2026-12-28T10:00:00+00:00' FROM users")
    else:
        _met_rijen(kern, opruiming)
        _sql(kern, klaar)
    punten.onderbreek(tmp_path, "update", "voor-archief")
    _nachtbackup(kern, 1)  # 1.2.2: eerst de nachtelijke back-up, dan opruimen
    _sql(kern, wis + "; INSERT INTO audit_events(ts, actor, action) "
               "VALUES ('2026-11-28T12:00:00+00:00', 'proef', 'na-terugzetten')")
    voor = punten.stand(kern, enc)
    gemeten = ub.meet_db(kern)
    punten.herstart(tmp_path)
    assert not (core / preupdate.COMMIT_ORIGIN).exists()
    assert punten.stand(kern, enc) == voor
    archieven = sorted((core / "backups" / preupdate.FOLDER).glob(preupdate.SET_PREFIX + "*"))
    assert ub.meet_db(archieven[-1] / "mediaguard.db") == gemeten  # de terugweg naar 1.2.2
    fouten, _, _ = ub.vergelijk({"databases": {"k": gemeten}},
                                {"databases": {"k": ub.meet_db(kern)}})
    assert fouten == []


def test_opgeruimde_taak_bewezen_met_back_up_van_voor_de_poging(tmp_path, installatie):
    """Taken en events hebben een kenmerk per rij: ook een oudere back-up bewijst de rij."""
    core = tmp_path / "core"
    kern = core / "mediaguard.db"
    _sql(kern, OPRUIMING_122["jobs"][0])
    _nachtbackup(kern, -1)
    punten.onderbreek(tmp_path, "update", "voor-archief")
    _sql(kern, OPRUIMING_122["jobs"][1])
    punten.herstart(tmp_path)
    assert not (core / preupdate.COMMIT_ORIGIN).exists()


EXTRA = ("INSERT INTO jobs(job_type,status,progress,created_at) "
         "VALUES ('proef','running',60,'2026-11-28');"
         "INSERT INTO jobs(job_type,status,progress,created_at) "
         "VALUES ('proef','running',10,'2026-11-28');")


@pytest.mark.parametrize("verlies", [
    "lopende-taak-midden",  # voortgang 60% van een lopende taak verdwijnt
    "gebruiker-oudste",
    "alles-behalve-nieuwste",
    "jonge-afgeronde-taak",  # afgerond, maar jonger dan de bewaartermijn
    "oude-audit-zonder-back-up",  # wel onder de regel, maar niet bewezen
    "nieuwste-gebruiker",  # review R-TECH-1: weigeren met een uitweg
    "bibliotheekrij-zonder-back-up",  # wel onder de syncregel, maar niet bewezen
    "lopend-optimalisatieplan",  # housekeeping laat lopende plannen staan
])
def test_verdwenen_rij_buiten_de_opschoonregels_van_122_wordt_geweigerd(tmp_path, installatie,
                                                                      verlies):
    """Review R-HARDE-EIS-1: op b376417 gingen deze verliezen als 'in orde' door."""
    core = tmp_path / "core"
    kern = core / "mediaguard.db"
    _sql(kern, EXTRA + "INSERT INTO users(username,password_hash,role,created_at) SELECT "
               "'proef2',password_hash,role,created_at FROM users LIMIT 1;"
               + OPRUIMING_122["audit_events"][0]
               + "; UPDATE optimization_plans SET status='running' WHERE id=1"
               "; INSERT INTO lib_files(instance_id,kind,provider_id,owner_provider_id,"
               "synced_at) VALUES ('proef','movie',900,9,'2026-11-28')")  # in geen back-up
    punten.onderbreek(tmp_path, "update", "voor-archief")
    if verlies not in ("oude-audit-zonder-back-up", "bibliotheekrij-zonder-back-up"):
        _nachtbackup(kern, 1)
    _sql(kern, {
        "lopende-taak-midden": "DELETE FROM jobs WHERE progress=60 AND status='running'",
        "gebruiker-oudste": "PRAGMA foreign_keys=OFF; "
                            "DELETE FROM users WHERE id=(SELECT min(id) FROM users)",
        "alles-behalve-nieuwste": "DELETE FROM jobs WHERE id<(SELECT max(id) FROM jobs)",
        "jonge-afgeronde-taak": "UPDATE jobs SET status='succeeded', finished_at=created_at "
                                "WHERE progress=60; DELETE FROM jobs WHERE progress=60",
        "oude-audit-zonder-back-up": OPRUIMING_122["audit_events"][1],
        "nieuwste-gebruiker": "PRAGMA foreign_keys=OFF; "
                              "DELETE FROM users WHERE username='proef2'",
        "bibliotheekrij-zonder-back-up": "DELETE FROM lib_files WHERE provider_id=900",
        "lopend-optimalisatieplan": "PRAGMA foreign_keys=OFF; "
                                    "DELETE FROM optimization_items WHERE plan_id=1; "
                                    "DELETE FROM optimization_plans WHERE id=1",
    }[verlies])
    voor = punten.bestandsinhoud(tmp_path)
    with pytest.raises(RuntimeError, match="onbewezen oorspronkelijke stand.*Herstel:.*"
                                           "verwijder dan alleen core/update-oorsprong.json"):
        punten.herstart(tmp_path)
    assert punten.bestandsinhoud(tmp_path) == voor
    assert (core / preupdate.COMMIT_ORIGIN).exists()
    if verlies == "nieuwste-gebruiker":  # de uitweg: na controle alleen het bewijs weg
        (core / preupdate.COMMIT_ORIGIN).unlink()
        punten.herstart(tmp_path)
        assert not (core / preupdate.COMMIT_ORIGIN).exists()


def _bestanden(map_: Path) -> dict[str, bytes]:
    return {p.relative_to(map_).as_posix(): p.read_bytes() for p in map_.rglob("*")
            if p.is_file()}


@pytest.mark.parametrize("geval", ["bibliotheek-sync-vervangt-bestand", "oud-optimalisatieplan",
                                   "sync-voor-de-nachtback-up", "sync-werkte-ook-andere-rijen-bij"])
def test_automatische_opruiming_door_122_na_de_poging_wordt_afgemaakt(tmp_path, installatie,
                                                                     geval):
    """Review R-TECH-3 (proef van de reviewer): 1.2.2 doet dit zonder handeling van de
    gebruiker (library.sync elk uur, housekeeping.prune). De afronding mag niet hangen."""
    core = tmp_path / "core"
    kern = core / "mediaguard.db"
    if geval == "oud-optimalisatieplan":  # 2 fixtureplannen -> 6, waarvan 3 te oud
        with closing(sqlite3.connect(kern)) as c:
            rest = ",".join(f'"{r[1]}"' for r in c.execute(
                "PRAGMA table_info(optimization_plans)").fetchall()[1:])
        _sql(kern, f"INSERT INTO optimization_plans SELECT id+10,{rest} FROM optimization_plans;"
                   f"INSERT INTO optimization_plans SELECT id+20,{rest} FROM optimization_plans "
                   "WHERE id<10")
    if geval == "sync-werkte-ook-andere-rijen-bij":  # geen back-up met de tabelhash van de poging
        _sql(kern, "UPDATE lib_files SET size=size+1")
    punten.onderbreek(tmp_path, "update", "voor-archief")
    if geval == "sync-werkte-ook-andere-rijen-bij":
        _sql(kern, "UPDATE lib_files SET size=size+1 WHERE id=2")
    elif geval != "sync-voor-de-nachtback-up":  # anders bewijst een set met dezelfde tabelhash
        _nachtbackup(kern, 1)
    if geval != "oud-optimalisatieplan":
        # library/sync.py: nieuw bestands-id in Radarr -> oude rij weg, nieuwe rij erbij
        _sql(kern, "PRAGMA foreign_keys=OFF; INSERT INTO lib_files SELECT 100,instance_id,kind,"
                   "provider_id+100,owner_provider_id,path,relative_path,size,quality,"
                   "quality_cutoff_not_met,languages_json,release_group,media_info_json,"
                   "date_added,synced_at FROM lib_files WHERE id=1; "
                   "DELETE FROM lib_files WHERE id=1")
    else:
        # housekeeping.prune: alles behalve de laatste 3 en lopende plannen
        _sql(kern, "PRAGMA foreign_keys=OFF; DELETE FROM optimization_items WHERE plan_id IN "
                   "(SELECT id FROM optimization_plans WHERE status NOT IN ('running','paused') "
                   "AND id NOT IN (SELECT id FROM optimization_plans ORDER BY id DESC LIMIT 3)); "
                   "DELETE FROM optimization_plans WHERE status NOT IN ('running','paused') AND "
                   "id NOT IN (SELECT id FROM optimization_plans ORDER BY id DESC LIMIT 3)")
    back_ups = _bestanden(core / "backups")
    voor = punten.stand(kern, tmp_path / "encode/app.db")
    punten.herstart(tmp_path)
    assert not (core / preupdate.COMMIT_ORIGIN).exists()
    na = _bestanden(core / "backups")
    assert {k: v for k, v in na.items() if k in back_ups} == back_ups  # niets weg of anders
    assert punten.stand(kern, tmp_path / "encode/app.db") == voor


@pytest.mark.parametrize("verlies", ["nieuwste-taak", "alle-events", "volgnummer"])
def test_onderbroken_130_met_verloren_nieuwste_rij_blijft_geweigerd(tmp_path, installatie,
                                                                   verlies):
    """Een verloren WAL of teruggezette snapshot kost juist de nieuwste rijen: weigeren."""
    core = tmp_path / "core"
    kern = core / "mediaguard.db"
    with closing(sqlite3.connect(kern)) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS proef_volgnummer "
                     "(id INTEGER PRIMARY KEY AUTOINCREMENT)")
        conn.execute("INSERT INTO proef_volgnummer DEFAULT VALUES")
    punten.onderbreek(tmp_path, "update", "voor-archief")
    sql = {"nieuwste-taak": "DELETE FROM jobs WHERE id=(SELECT max(id) FROM jobs)",
           "alle-events": "DELETE FROM outbox_events",
           "volgnummer": "DELETE FROM proef_volgnummer; DELETE FROM sqlite_sequence "
                         "WHERE name='proef_volgnummer'"}[verlies]
    with closing(sqlite3.connect(kern)) as conn, conn:
        conn.executescript(sql)
    with closing(sqlite3.connect(kern)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    voor = punten.bestandsinhoud(tmp_path)
    with pytest.raises(RuntimeError, match="onbewezen oorspronkelijke stand.*ontbreekt.*Herstel:"):
        punten.herstart(tmp_path)
    assert punten.bestandsinhoud(tmp_path) == voor
    assert (core / preupdate.COMMIT_ORIGIN).exists()


# library/sync.py van 1.2.2: nieuw bestands-id -> nieuwe rij erbij, oude rij weg
_LIB_NIEUW = ("PRAGMA foreign_keys=OFF; INSERT INTO lib_files SELECT NULL,instance_id,kind,"
              "provider_id+{n},owner_provider_id,path,relative_path,size,quality,"
              "quality_cutoff_not_met,languages_json,release_group,media_info_json,date_added,"
              "synced_at FROM lib_files WHERE id=1;")
_LIB_SYNC = _LIB_NIEUW + ("DELETE FROM lib_files WHERE id=(SELECT max(id) FROM lib_files "
                          "WHERE provider_id<1000);")
_SYNC_RUN = ("INSERT INTO library_sync_runs(instance_id,started_at,status) "
             "VALUES ('radarr','{t}','ok');")
# library/sync.py van 1.2.2 bewaart per instantie de nieuwste 50 runs
_SYNC_PRUNE = ("DELETE FROM library_sync_runs WHERE id NOT IN (SELECT id FROM library_sync_runs"
               " r WHERE r.instance_id=library_sync_runs.instance_id ORDER BY id DESC LIMIT 50);")
_NA_POGING = {
    "bibliotheek-ook-voor-de-poging": _LIB_SYNC.format(n=70),
    "sync-runs": _SYNC_RUN.format(t="2026-11-30T01:00") + _SYNC_PRUNE,
    "vastgelopen-import": "DELETE FROM stuck_import_actions WHERE action IS NULL;",
    "downloadopruimer": "DELETE FROM download_janitor_seen WHERE path='/d/b';",
}
_GEWEIGERD = {
    "vastgelopen-import-met-actie": "UPDATE stuck_import_actions SET action='verwijderd' "
                                    "WHERE queue_id=1; DELETE FROM stuck_import_actions;",
    # alleen in de poging, in geen enkele back-up
    "downloadopruimer-zonder-back-up": "DELETE FROM download_janitor_seen WHERE path='/d/c';",
    "sync-run-binnen-de-nieuwste-50": "DELETE FROM library_sync_runs WHERE "
                                      "id=(SELECT max(id) FROM library_sync_runs);",
}


def _poging_na_drukte(tmp_path: Path) -> Path:
    """Nachtback-up, daarna nog activiteit van 1.2.2, dan een poging die afbreekt vóór de
    set (zoals bij een rechtenfout: de halve set verdwijnt)."""
    kern = tmp_path / "core" / "mediaguard.db"
    _sql(kern, "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<50) "
               "INSERT INTO library_sync_runs(instance_id,started_at,status) "
               f"SELECT 'radarr','{OUD}','ok' FROM n;"
               + _LIB_NIEUW.format(n=50) +
               "INSERT INTO stuck_import_actions(instance_id,queue_id,download_id,title,"
               "first_seen_at) VALUES ('sonarr',1,'a','x','2026-11-27'),"
               "('sonarr',2,'b','y','2026-11-27');"
               "INSERT INTO download_janitor_seen(path,first_seen) VALUES "
               "('/d/a','2026-11-20'),('/d/b','2026-11-21')")
    _nachtbackup(kern, -1)
    _sql(kern, _SYNC_RUN.format(t="2026-11-29T01:00") + _SYNC_PRUNE + _LIB_SYNC.format(n=60)
         + "INSERT INTO download_janitor_seen(path,first_seen) VALUES ('/d/c','2026-11-29')")
    punten.onderbreek(tmp_path, "update", "voor-archief")
    return kern


@pytest.mark.parametrize("geval", sorted(_NA_POGING))
def test_automatische_opruiming_na_drukte_voor_de_poging_wordt_afgemaakt(tmp_path, installatie,
                                                                        geval):
    """HERSTEL3: achtergebleven update-oorsprong.json na een afgebroken update. De rijen
    die 1.2.2 zelf wist, staan in een back-up van vóór of na de poging."""
    kern = _poging_na_drukte(tmp_path)
    _sql(kern, _NA_POGING[geval])
    if geval.startswith(("bibliotheek", "sync")):
        _nachtbackup(kern, 1)
    voor = punten.stand(kern, tmp_path / "encode/app.db")
    punten.herstart(tmp_path)
    assert not (kern.parent / preupdate.COMMIT_ORIGIN).exists()
    assert punten.stand(kern, tmp_path / "encode/app.db") == voor


@pytest.mark.parametrize("verlies", sorted(_GEWEIGERD))
def test_verlies_na_drukte_voor_de_poging_blijft_geweigerd(tmp_path, installatie, verlies):
    kern = _poging_na_drukte(tmp_path)
    _sql(kern, _GEWEIGERD[verlies])
    voor = punten.bestandsinhoud(tmp_path)
    with pytest.raises(RuntimeError, match="onbewezen oorspronkelijke stand"):
        punten.herstart(tmp_path)
    assert punten.bestandsinhoud(tmp_path) == voor
    assert (kern.parent / preupdate.COMMIT_ORIGIN).exists()


def test_volledige_route_restricted_mislukte_130_opruiming_en_terugweg(appdata_122, nfs4,  # noqa: F811
                                                                      monkeypatch):
    """1.2.2 → mislukte 1.3.0 (cursorsleutel en set onbruikbaar door de rechten) → 1.2.2
    ruimt op → 1.3.x op dezelfde dataset, zonder handmatige rechtenwijziging."""
    kern = appdata_122 / "core" / "mediaguard.db"
    fase = kern.parent / preupdate.COMMIT_ORIGIN
    _met_rijen(kern, "outbox_events")
    _sql(kern, OPRUIMING_122["jobs"][0] + ";" + ALLE_OUDE_EVENTS[0])
    with monkeypatch.context() as oud:  # 1.3.0 eiste 0600/0700 en weigerde de geërfde ACL
        def weiger(*_args, **_kwargs):
            raise preupdate.SetError("de toegangsrechten van de herstelset kloppen niet")

        oud.setattr(preupdate, "_check_archive_access", weiger)
        with pytest.raises(RuntimeError, match="diensten en migratie zijn niet gestart"):
            aio.before_services({}, appdata_122, None, migrate_core=True)
    assert preupdate._read_proof(fase)["fase"] == "archiveren"
    _nachtbackup(kern, 1)
    with closing(sqlite3.connect(kern)) as conn, conn:  # 1.2.2 draait weer en ruimt op
        conn.execute(OPRUIMING_122["jobs"][1])
        conn.execute(ALLE_OUDE_EVENTS[1])
        conn.execute("INSERT INTO audit_events(ts, actor, action) "
                     "VALUES ('2026-11-28T12:00:00+00:00', 'proef', 'na-terugzetten')")
    with closing(sqlite3.connect(kern)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    with closing(sqlite3.connect(kern)) as conn:
        assert conn.execute("SELECT count(*) FROM outbox_events").fetchone() == (0,)
    voor = ub.meet_db(kern)
    env: dict[str, str] = {}
    regels = aio.before_services(env, appdata_122, None, migrate_core=True)
    assert any("back-up vóór de update gemaakt" in r for r in regels)
    assert not fase.exists()
    archief = Path(env["MG_PRE_UPDATE_SET"])
    assert ub.meet_db(archief / "mediaguard.db") == voor  # 1.2.2 kan hierheen terug
    fouten, _, _ = ub.vergelijk({"databases": {"k": voor}}, {"databases": {"k": ub.meet_db(kern)}})
    assert fouten == []
    assert _rechten(event_keys.key_path(kern.parent)) == 0o770  # de ACL schermt af


@pytest.mark.parametrize("herstel", ["strip-acl", "alleen-toegestane-regels"])
def test_verse_preset_apps_wacht_op_rechtenherstel_en_gaat_vanzelf_verder(
        appdata_122, nfs4, capsys, herstel):  # noqa: F811
    """HERSTEL3 punt 1: de back-up vóór de update stuit op de preset Apps (545, group@). De
    app crasht niet, wacht (elke 30 s) en gaat na Strip ACL vanzelf verder; de voortgang van
    1.2.2 blijft bytegelijk."""
    kern = appdata_122 / "core" / "mediaguard.db"
    voor = ub.meet_db(kern)
    nfs4["acl"] = apps
    getoond: list[str] = []
    pogingen = []
    stop = threading.Event()

    def wacht(seconden: float) -> bool:
        assert seconden == 30
        pogingen.append(seconden)
        if len(pogingen) == 2:  # de gebruiker past de dataset aan in TrueNAS
            nfs4["acl"] = triviaal if herstel == "strip-acl" else toegestaan
        return False

    stop.wait = wacht
    env: dict[str, str] = {}
    regels = aio.start_core(env, appdata_122, stop, getoond.append)
    assert len(pogingen) == 2
    for deel in ("groep 545 0x001301ff", "group@", "eigenaar", "modus", "errno",
                 "Strip ACL (recursief) op de dataset"):
        assert deel in getoond[0], deel
    uit = capsys.readouterr().out
    assert uit.count("wacht op rechtenherstel; nieuwe poging over 30s") == 2
    assert any("back-up vóór de update gemaakt" in r for r in regels)
    assert not (kern.parent / preupdate.COMMIT_ORIGIN).exists()
    archief = Path(env["MG_PRE_UPDATE_SET"])
    assert ub.meet_db(archief / "mediaguard.db") == voor  # 1.2.2 kan hierheen terug
    fouten, _, _ = ub.vergelijk({"databases": {"k": voor}}, {"databases": {"k": ub.meet_db(kern)}})
    assert fouten == []


def test_gestopt_tijdens_wachten_op_rechtenherstel(appdata_122, nfs4):  # noqa: F811
    nfs4["acl"] = apps
    stop = threading.Event()
    stop.set()
    assert aio.start_core({}, appdata_122, stop, lambda _m: None) is None


def test_andere_fout_vóór_de_update_blijft_een_fout(tmp_path, monkeypatch):
    from mediaguard import aio as a

    def kapot(*_a, **_k):
        raise RuntimeError("iets anders")

    monkeypatch.setattr(a, "_preupdate", kapot)
    monkeypatch.setattr(a, "apply_staged_restore", lambda *_a, **_k: [])
    with pytest.raises(RuntimeError) as fout:
        a.start_core({}, tmp_path, threading.Event(), lambda _m: pytest.fail("gewacht"))
    assert not isinstance(fout.value, a.RightsWait)

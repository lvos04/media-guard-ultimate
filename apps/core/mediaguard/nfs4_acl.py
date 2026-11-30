"""Toets of een NFSv4-ACL van TrueNAS (ZFS) een geheim afschermt.

Een dataset met preset Apps krijgt de ACL ``owner@`` Full Control, ``group@`` Modify en
``user 568 (apps)`` Modify, alle drie overerfbaar. ZFS negeert dan de aanmaakmodus van nieuwe
bestanden (0770 in ``stat``) en weigert ``chmod`` bij ``aclmode=restricted``. De modusbits
bewijzen daar niets; de ACL zelf wel. ZFS toont haar als ``system.nfs4_acl_xdr``: een kop van
twee woorden (vlaggen, aantal) en per regel vijf woorden (soort, vlaggen, speciale partij,
rechtenmasker, id), big-endian (truenas/zfs, zpl_xattr.c, ``acep_to_nfsace4i``).

Aanvaard wordt (besluit HERSTEL3, punt 2):

- een triviale ACL (alleen ``owner@``/``group@``/``everyone@`` zoals ZFS haar uit de modus
  afleidt, ``ace_trivial_common`` in zfs_acl.c; dit is de stand na Strip ACL): dan gelden de
  modusbits en werkt ``chmod`` ook bij ``aclmode=restricted``;
- een NFSv4-ACL waarin alleen ``owner@`` (de eigenaar is de app-gebruiker of root), de
  app-gebruiker of -groep (568), root en de TrueNAS-beheerdersgroep ``builtin_administrators``
  (544) meer dan metadata mogen.

``group@``, ``everyone@``, ``builtin_users`` (545) en iedere andere partij mogen alleen
metadata lezen. DENY-regels geven geen rechten. Een regel die alleen overerft
(``INHERIT_ONLY``) slaat ZFS alleen op een map over (zfs_acl.c, ``zfs_zaccess_aces_check``); op
een bestand telt hij gewoon mee. Een onbekende soort, vlag of partij wordt geweigerd. Elke
weigering noemt pad, eigenaar, modus, alle regels die weg moeten, de errno en de herstelstap
Strip ACL op de dataset.
"""

from __future__ import annotations

import errno
import os
import stat
import struct

XATTR = "system.nfs4_acl_xdr"
ADMIN_GID = 544  # builtin_administrators op TrueNAS
_ALLOW, _DENY = 0, 1
_INHERIT_ONLY, _IDENTIFIER_GROUP = 0x08, 0x40
_KNOWN_FLAGS = 0x01 | 0x02 | 0x04 | 0x08 | 0x40 | 0x80
_NAMED_WHO, _SPECIAL_WHO = 0, 1
_OWNER, _GROUP, _EVERYONE = 1, 2, 3
# READ_NAMED_ATTRS, READ_ATTRIBUTES, READ_ACL, SYNCHRONIZE: ook de triviale everyone@ van ZFS.
_METADATA = 0x00000008 | 0x00000080 | 0x00020000 | 0x00100000
_KNOWN_RIGHTS = 0x001F01FF
_NO_ACL = (errno.ENODATA, errno.EOPNOTSUPP, errno.ENOTSUP)

# Inhoud van een triviale ACL (zfs_acl.c, ace_trivial_common)
_FILE_INHERIT, _DIR_INHERIT, _NO_PROPAGATE = 0x01, 0x02, 0x04
_WRITE_DATA, _DELETE_CHILD, _WRITE_ATTRIBUTES, _WRITE_NAMED_ATTRS = 0x02, 0x40, 0x100, 0x10
_READ_ATTRIBUTES, _DELETE, _READ_ACL, _WRITE_ACL, _WRITE_OWNER = (
    0x80, 0x10000, 0x20000, 0x40000, 0x80000)


def dataset(path: str | os.PathLike) -> str:
    """De ZFS-dataset van ``path`` (bron in mountinfo), anders het koppelpunt."""
    path = os.path.realpath(path)
    best = ("", "/")
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                fields = line.split()
                if "-" not in fields:
                    continue
                mount = fields[4].replace("\\040", " ")
                rest = fields[fields.index("-") + 1:]
                inside = path == mount or path.startswith(mount.rstrip("/") + "/")
                if inside and len(mount) >= len(best[1]) and len(rest) >= 2:
                    best = (rest[1] if rest[0] == "zfs" else "", mount)
    except OSError:
        pass
    return best[0] or best[1]


def fix(path: str | os.PathLike) -> str:
    return (f"Strip ACL (recursief) op de dataset {dataset(path)} in TrueNAS, met eigenaar "
            "apps:apps (568). De app probeert het elke 30 seconden opnieuw en gaat daarna "
            "vanzelf verder")


def _path(target: int | str | os.PathLike) -> str:
    if isinstance(target, int):
        try:
            return os.readlink(f"/proc/self/fd/{target}")
        except OSError:
            return f"fd {target}"
    return os.fspath(target)


def refusal(target: int | str | os.PathLike, info: os.stat_result | None, reason: str,
            code: int = errno.EACCES) -> AclError:
    """Weigering met pad, eigenaar, modus, errno en de herstelstap (besluit punt 3)."""
    path = _path(target)
    found = (f"eigenaar {info.st_uid}:{info.st_gid}, modus {stat.S_IMODE(info.st_mode):04o}"
             if info is not None else "eigenaar en modus onbekend")
    exc = AclError(f"{path} ({found}): {reason} (errno {errno.errorcode.get(code, code)}). "
                   f"Herstel: {fix(path)}")
    exc.errno = code
    return exc


class AclError(PermissionError):
    pass


def _read(target: int | str | os.PathLike, info: os.stat_result | None = None) -> bytes | None:
    try:
        if isinstance(target, int):
            return os.getxattr(target, XATTR)
        return os.getxattr(target, XATTR, follow_symlinks=False)
    except OSError as exc:
        if exc.errno in _NO_ACL:
            return None
        raise refusal(target, info, f"de NFSv4-ACL is niet leesbaar ({exc.strerror})",
                      exc.errno or errno.EACCES) from exc


def _entries(data: bytes):
    if len(data) < 8:
        raise ValueError("te korte ACL")
    _, count = struct.unpack_from(">II", data)
    if not count or len(data) != 8 + 20 * count:
        raise ValueError("onvolledige of te lange ACL")
    return struct.iter_unpack(">5I", data[8:])


def _who(flags: int, special: int, ident: int) -> str:
    if special == _SPECIAL_WHO:
        return {_OWNER: "owner@", _GROUP: "group@", _EVERYONE: "everyone@"}.get(ident, "?")
    if special != _NAMED_WHO:
        return "?"
    return f"{'groep' if flags & _IDENTIFIER_GROUP else 'gebruiker'} {ident}"


def _trivial(entries: list[tuple[int, int, int, int, int]]) -> bool:
    for kind, flags, special, mask, ident in entries:
        if special != _SPECIAL_WHO or ident not in (_OWNER, _GROUP, _EVERYONE):
            return False
        if flags & (_FILE_INHERIT | _DIR_INHERIT | _NO_PROPAGATE | _INHERIT_ONLY):
            return False
        if kind == _DENY and mask & (_READ_ACL | _READ_ATTRIBUTES):
            return False
        if mask & _DELETE or mask & _DELETE_CHILD and not mask & _WRITE_DATA:
            return False
        if kind == _ALLOW and ident != _OWNER and mask & (
                _WRITE_OWNER | _WRITE_ACL | _WRITE_ATTRIBUTES | _WRITE_NAMED_ATTRS):
            return False
    return True


def check(target: int | str | os.PathLike, info: os.stat_result,
          owner: tuple[int, int]) -> bool:
    """False: geen of een triviale NFSv4-ACL (dan gelden de modusbits). True: de ACL schermt
    af. Anders ``AclError`` met alle te ruime regels en de herstelstap."""
    data = _read(target, info)
    if data is None:
        return False
    users, groups = {owner[0], 0}, {owner[1], 0, ADMIN_GID}
    bad = []
    try:
        entries = list(_entries(data))
        if _trivial(entries):
            return False
        for kind, flags, special, mask, ident in entries:
            who = _who(flags, special, ident)
            if kind not in (_ALLOW, _DENY) or flags & ~_KNOWN_FLAGS or who == "?":
                raise ValueError(f"onbekende regel voor {who}")
            if (kind == _DENY or not mask & ~_METADATA
                    or flags & _INHERIT_ONLY and stat.S_ISDIR(info.st_mode)):
                continue
            if mask & ~_KNOWN_RIGHTS:
                raise ValueError(f"onbekende rechten voor {who}")
            trusted = (
                (who == "owner@" and info.st_uid in users)
                or (special != _SPECIAL_WHO and (
                    ident in groups if flags & _IDENTIFIER_GROUP else ident in users))
            )
            if not trusted:
                bad.append(f"{who} {mask:#010x}")
    except (struct.error, ValueError) as exc:
        raise refusal(target, info, f"de NFSv4-ACL is onbekend of beschadigd: {exc}") from exc
    if bad:
        raise refusal(target, info, "deze NFSv4-ACL-regels geven meer dan metadata en moeten "
                                    f"weg: {', '.join(bad)}")
    return True

"""Toets of een NFSv4-ACL van TrueNAS (ZFS) een geheim afschermt.

Een dataset met preset Apps krijgt de ACL ``owner@`` Full Control, ``group@`` Modify en
``user 568 (apps)`` Modify, alle drie overerfbaar. ZFS negeert dan de aanmaakmodus van nieuwe
bestanden (0770 in ``stat``) en weigert ``chmod`` bij ``aclmode=restricted``. De modusbits
bewijzen daar niets; de ACL zelf wel. ZFS toont haar als ``system.nfs4_acl_xdr``: een kop van
twee woorden (vlaggen, aantal) en per regel vijf woorden (soort, vlaggen, speciale partij,
rechtenmasker, id), big-endian (truenas/zfs, zpl_xattr.c, ``acep_to_nfsace4i``).

Aanvaard wordt alleen een ACL waarin elke ALLOW-regel die meer dan metadata toestaat, geldt
voor de app-gebruiker, root of de TrueNAS-beheerdersgroep ``builtin_administrators`` (544):

- ``owner@`` (de eigenaar moet al de app-gebruiker zijn);
- ``group@`` als de groep van het bestand de app-groep, root (0) of 544 is;
- een benoemde gebruiker: de app-gebruiker of root;
- een benoemde groep: de app-groep, root of 544.

``everyone@`` en iedere andere partij mogen alleen metadata lezen. DENY-regels geven geen
rechten. Een regel die alleen overerft (``INHERIT_ONLY``) slaat ZFS alleen op een map over
(zfs_acl.c, ``zfs_zaccess_aces_check``); op een bestand telt hij gewoon mee. Een onbekende
soort, vlag of partij wordt geweigerd.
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

FIX = ("zet in TrueNAS onder Datasets → Permissions → Edit ACL op deze map en alles "
       "eronder alleen owner@, group@, gebruiker of groep apps (568), root of "
       "builtin_administrators met meer dan leesrechten op metadata, of kies Strip ACL en zet "
       "daarna eigenaar 568:568")


class AclError(PermissionError):
    pass


def _read(target: int | str | os.PathLike) -> bytes | None:
    try:
        if isinstance(target, int):
            return os.getxattr(target, XATTR)
        return os.getxattr(target, XATTR, follow_symlinks=False)
    except OSError as exc:
        if exc.errno in _NO_ACL:
            return None
        raise AclError(f"de NFSv4-ACL is niet leesbaar ({exc.strerror}). Herstel: {FIX}") from exc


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


def check(target: int | str | os.PathLike, info: os.stat_result,
          owner: tuple[int, int]) -> bool:
    """False: geen NFSv4-ACL (dan gelden de modusbits). True: de ACL schermt af. Anders
    ``AclError`` met de te ruime regel en de herstelstap."""
    data = _read(target)
    if data is None:
        return False
    users, groups = {owner[0], 0}, {owner[1], 0, ADMIN_GID}
    try:
        for kind, flags, special, mask, ident in _entries(data):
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
                or (who == "group@" and info.st_gid in groups)
                or (special != _SPECIAL_WHO and (
                    ident in groups if flags & _IDENTIFIER_GROUP else ident in users))
            )
            if not trusted:
                raise AclError(f"de NFSv4-ACL geeft {who} toegang (masker {mask:#010x}). "
                               f"Herstel: {FIX}")
    except (struct.error, ValueError) as exc:
        raise AclError(f"de NFSv4-ACL is onbekend of beschadigd: {exc}. Herstel: {FIX}") from exc
    return True

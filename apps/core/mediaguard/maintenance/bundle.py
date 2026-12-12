"""Versleutelde herstelbundel: alles wat nodig is om MediaGuard op een nieuwe schijf terug
te zetten, ook de sleutels.

Wat erin zit:
- een consistente kopie van de core-database (SQLite backup-API), of op PostgreSQL (MG-140
  S7a) ``core/mediaguard.dump`` (pg_dump van kern én AV1-engine) met zijn metadata;
- de database(s) van de AV1-engine (``/config/encode/*.db``, alleen op SQLite);
- ``secret.key`` (ontsleutelt de opgeslagen wachtwoorden/API-sleutels);
- de map met gegenereerde sleutels (``/config/secrets``).

Ontwerp (veilig én zonder dat iemand 's nachts een wachtwoord hoeft in te typen):
- Bij het aanzetten maakt MediaGuard een **herstelcode** (eenmalig getoond, nergens
  bewaard) en een X25519-sleutelpaar. De **publieke** sleutel blijft in MediaGuard; de
  **privésleutel** wordt met de herstelcode versleuteld (scrypt + AES-GCM) en naast de
  bundels bewaard.
- Elke bundel krijgt een eigen willekeurige sleutel (AES-256-GCM); die sleutel wordt voor
  de publieke sleutel ingepakt (X25519 + HKDF). Nachtelijk versleutelen kan dus altijd;
  **openen kan alleen met de herstelcode**, ook als iemand de hele back-upmap heeft.
- Herstellen: ``python -m mediaguard.maintenance.bundle restore`` (zie
  docs/DATA_RECOVERY.md); werkt zonder draaiende MediaGuard.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import io
import json
import os
import secrets
import shutil
import sqlite3
import sys
import tarfile
import tempfile
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from mediaguard import event_keys, schema
from mediaguard.maintenance import preupdate, restore_trial
from mediaguard.schema import SchemaTooNew

if TYPE_CHECKING:
    from mediaguard.context import AppContext

MAGIC = b"MGBUNDLE1\n"
MAX_HEADER = 1024 * 1024
STATE_KEY = "backup.bundle"
KEYFILE = "herstelsleutel.json"
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # geen 0/O/1/I
PG_DUMP = "core/mediaguard.dump"
PG_META = "core/mediaguard.dump.json"
na_stap: Callable[[str], None] = lambda _stap: None  # noqa: E731 - testhaak (kill-proef)


# -- sleutels -------------------------------------------------------------------------------
def new_recovery_code() -> str:
    raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(24))
    return "-".join(raw[i:i + 4] for i in range(0, 24, 4))


def _norm_code(code: str) -> bytes:
    return "".join(c for c in code.upper() if c.isalnum()).encode()


def _code_key(code: str, salt: bytes) -> bytes:
    return Scrypt(salt=salt, length=32, n=2 ** 15, r=8, p=1).derive(_norm_code(code))


def setup(ctx: AppContext, actor: str) -> dict[str, Any]:
    """Nieuwe herstelcode + sleutelpaar. De code wordt alleen nu teruggegeven."""
    with ctx.db.startup_lock():
        ctx.db.require_writable()
        return _setup(ctx, actor)


def _setup(ctx: AppContext, actor: str) -> dict[str, Any]:
    code = new_recovery_code()
    priv = X25519PrivateKey.generate()
    pub = priv.public_key().public_bytes(serialization.Encoding.Raw,
                                         serialization.PublicFormat.Raw)
    salt, nonce = os.urandom(16), os.urandom(12)
    priv_raw = priv.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                  serialization.NoEncryption())
    wrapped = AESGCM(_code_key(code, salt)).encrypt(nonce, priv_raw, b"mediaguard-bundle-key")
    keyfile = {"v": 1, "salt": _b64(salt), "nonce": _b64(nonce), "wrapped": _b64(wrapped),
               "public": _b64(pub), "created_at": _now()}
    folder = bundle_dir(ctx)
    folder.mkdir(parents=True, exist_ok=True)
    raw_key = json.dumps(keyfile, indent=2).encode()
    _publish(folder / KEYFILE, raw_key)
    ctx.state_set(STATE_KEY, {"public": _b64(pub), "enabled": True, "created_at": _now(),
                              "key_sha256": _digest(raw_key),
                              "fingerprint": hashlib.sha256(pub).hexdigest()[:16]})
    from mediaguard.audit import audit

    audit(ctx.db, actor=actor, action="backup.bundle.setup", target_type="backup",
          target_id="bundle", new_value={"fingerprint": hashlib.sha256(pub).hexdigest()[:16]})
    return {"recovery_code": code, "fingerprint": hashlib.sha256(pub).hexdigest()[:16]}


def status(ctx: AppContext) -> dict[str, Any]:
    st = ctx.state_get(STATE_KEY, {}) or {}
    files = sorted(bundle_dir(ctx).glob("mediaguard-bundel-*.mgbundle"), reverse=True)
    return {"enabled": bool(st.get("enabled") and st.get("public")),
            "fingerprint": st.get("fingerprint"), "created_at": st.get("created_at"),
            "bundles": [{"file": f.name, "size": f.stat().st_size} for f in files[:10]]}


# -- maken ------------------------------------------------------------------------------------
def bundle_dir(ctx: AppContext) -> Path:
    return ctx.settings.backup_dir / "herstelbundel"


def _publish(path: Path, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as handle:
        tmp = Path(handle.name)
    try:
        if tmp.write_bytes(data) != len(data):
            raise OSError("Herstelbestand onvolledig weggeschreven")
        with tmp.open("rb") as handle:
            os.fsync(handle.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _config_root(ctx: AppContext) -> Path:
    return Path(os.environ.get("MG_AIO_CONFIG") or ctx.settings.data_dir.parent)


def _sqlite_copy(src: Path) -> bytes:
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "copy.db"
        with closing(sqlite3.connect(src.resolve().as_uri() + "?mode=ro", uri=True)) as s, \
                closing(sqlite3.connect(dest)) as d:
            s.backup(d)
        return dest.read_bytes()


def _add(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size, info.mtime, info.mode = len(data), int(datetime.now(UTC).timestamp()), 0o600
    tar.addfile(info, io.BytesIO(data))


def _secrets_check(key: bytes | None) -> Any:
    """Bundelbewijs op PostgreSQL: elke opgeslagen koppeling ontsleutelt met ``secret.key``."""
    def check(conn: Any) -> None:
        cipher = Fernet(key.strip()) if key else None
        for (token,) in conn.execute("SELECT ciphertext FROM core.secrets"):
            if cipher is None:
                raise ValueError("de bundel mist de sleutel van de koppelingen")
            cipher.decrypt(bytes(token)).decode("utf-8")
    return check


def _payload(ctx: AppContext) -> tuple[bytes, list[str], int, bool | None]:
    """Inhoud, namen, grootte en (alleen PostgreSQL) de uitkomst van de hersteltest."""
    buf, names = io.BytesIO(), []
    key_path = ctx.settings.secret_key_path
    key = key_path.read_bytes() if key_path.exists() else None
    pg_ok = None
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        with tempfile.TemporaryDirectory() as tmp:
            if getattr(ctx.db, "DIALECT", "sqlite") == "postgres":
                dump = Path(tmp) / "mediaguard.dump"
                meta = restore_trial.maak_dump(ctx.db.dsn, dump)  # type: ignore[attr-defined]
                meta["sha256"] = hashlib.sha256(dump.read_bytes()).hexdigest()
                test = restore_trial.hersteltest(
                    dump, meta, restore_trial.werkmap(ctx.settings.quarantine_dir),
                    _secrets_check(key))
                pg_ok = test["ok"] is True
                _add(tar, PG_DUMP, dump.read_bytes())
                _add(tar, PG_META, json.dumps({**meta, "hersteltest": test}).encode())
                names += [PG_DUMP, PG_META]
            else:
                core = Path(tmp) / "core.db"
                ctx.db.backup_to(core)
                _add(tar, "core/mediaguard.db", core.read_bytes())
                names.append("core/mediaguard.db")
        root = _config_root(ctx)
        encoder = preupdate.encoder_backup_dir(ctx.settings.data_dir)
        with ctx.db.startup_lock():  # bewaakt de schemaversie van de AV1-database
            ctx.db.require_writable()
            for db in sorted(encoder.glob("*.db")) if pg_ok is None else ():
                _add(tar, f"encode/{db.name}", _sqlite_copy(db))
                names.append(f"encode/{db.name}")
        if key is not None:
            _add(tar, "core/secret.key", key)
            names.append("core/secret.key")
        index = ctx.settings.download_index_path
        if index.is_symlink():
            raise BundleError("Ongeldig bestand voor download-ID's")
        if index.is_file():
            _add(tar, f"core/{index.name}", index.read_bytes())
            names.append(f"core/{index.name}")
        sec = Path(os.environ.get("MG_SECRETS_DIR") or root / "secrets")
        cursor = event_keys.key_path(ctx.settings.data_dir)
        for f in sorted(p for p in sec.rglob("*") if p.is_file()):
            rel = f"secrets/{f.relative_to(sec)}"
            if rel != f"secrets/{event_keys.KEY_REF}":
                _add(tar, rel, f.read_bytes())
                names.append(rel)
        # Ook de zelfstandige kern heeft een eigen geheimenmap. Gebruik de sleutel
        # van de gekopieerde kern, op de plaats waar de supervisor hem terugleest.
        if cursor.is_file() and not cursor.is_symlink():
            rel = f"secrets/{event_keys.KEY_REF}"
            _add(tar, rel, cursor.read_bytes())
            names.append(rel)
        size = tar.offset
    return buf.getvalue(), names, size, pg_ok


def create(ctx: AppContext, *, actor: str = "system") -> dict[str, Any] | None:
    """Maakt een versleutelde bundel als de herstelcode is ingesteld; anders None.

    Het startslot geldt alleen voor de kopie van de AV1-database en het publiceren: het
    inpakken en de proefherstel duren minuten en hielden zo alle schrijvers vast."""
    ctx.db.require_writable()
    return _create(ctx, actor)


def _create(ctx: AppContext, actor: str) -> dict[str, Any] | None:
    st = ctx.state_get(STATE_KEY, {}) or {}
    if not st.get("public"):
        return None
    payload, names, size, pg_ok = _payload(ctx)
    complete = bool(pg_ok)
    if pg_ok is None:
        primary = preupdate.primary_encoder_db(
            preupdate.encoder_backup_dir(ctx.settings.data_dir))
        try:
            restore_trial.proefherstel(
                lambda target: _extract_payload(payload, target),
                primary=f"encode/{primary.name}" if primary else None,
                migrations=preupdate.encoder_migrations(os.environ), size=size, bundle=True,
            )
            complete = True
        except (preupdate.SetError, SchemaTooNew):
            complete = False
    pub = X25519PublicKey.from_public_bytes(base64.b64decode(st["public"]))
    eph = X25519PrivateKey.generate()
    eph_pub = eph.public_key().public_bytes(serialization.Encoding.Raw,
                                            serialization.PublicFormat.Raw)
    shared = eph.exchange(pub)
    kek = HKDF(hashes.SHA256(), 32, salt=eph_pub, info=b"mediaguard-bundle").derive(shared)
    data_key, n1, n2 = AESGCM.generate_key(bit_length=256), os.urandom(12), os.urandom(12)
    header = {"v": 1, "created_at": _now(), "files": names, "complete": complete,
              "proefherstel": 1,
              "eph": _b64(eph_pub),
              "n1": _b64(n1), "n2": _b64(n2),
              "wrapped": _b64(AESGCM(kek).encrypt(n1, data_key, b"key")),
              "fingerprint": st.get("fingerprint")}
    hdr = json.dumps(header).encode()
    body = AESGCM(data_key).encrypt(n2, payload, hdr)
    folder = bundle_dir(ctx)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target = folder / f"mediaguard-bundel-{stamp}.mgbundle"
    blob = MAGIC + len(hdr).to_bytes(4, "big") + hdr + body
    with ctx.db.startup_lock():
        if (ctx.state_get(STATE_KEY, {}) or {}).get("public") != st["public"]:
            raise BundleError("De herstelcode is tijdens het maken gewijzigd; de volgende "
                              "ronde maakt een nieuwe bundel")
        return {**_finish(ctx, folder, target, blob, st), "files": names}


def _finish(ctx: AppContext, folder: Path, target: Path, blob: bytes,
            st: dict[str, Any]) -> dict[str, Any]:
    proof = _proof_path(target)
    proof.unlink(missing_ok=True)
    _publish(target, blob)
    # Een bestaand sleutelbestand zonder aanmaakbewijs kan nog worden gebruikt
    # met de herstelcode. Het levert geen passieve verificatie op.
    if key_digest := st.get("key_sha256"):
        _publish(proof, json.dumps({"bundle": _digest(blob), "key": key_digest}).encode())
    _sweep_partials(folder)
    keep = int(ctx.config.value("backup.bundle_retention"))
    # De nieuwste ``keep`` bundels blijven. Van de oudere gaat een complete (met
    # proefherstel, wat offsite eist) alleen weg als er daarna nog ``keep`` complete
    # overblijven; een onvolledige oudere bundel telt niet mee en gaat weg.
    bundels = sorted(folder.glob("mediaguard-bundel-*.mgbundle"))
    complete = {b for b in bundels if _is_complete(b)}
    for old in bundels[:-keep]:
        if old in complete:
            if len(complete) <= keep:
                continue
            complete.discard(old)
        old.unlink(missing_ok=True)
        _proof_path(old).unlink(missing_ok=True)
    return {"file": target.name, "size": target.stat().st_size}


def _sweep_partials(folder: Path, grace_s: float = 3600) -> int:
    """Halve ``.tmp``-bestanden van een eerder afgebroken bundel (ouder dan een uur)."""
    import time

    removed = 0
    for tmp in folder.glob("mediaguard-bundel-*.tmp"):
        try:
            if time.time() - tmp.stat().st_mtime > grace_s:
                tmp.unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    return removed


# -- openen / herstellen ------------------------------------------------------------------
class BundleError(Exception):
    pass


def _digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _proof_path(path: Path) -> Path:
    return path.with_suffix(".sha256.json")


def _read_header(handle: io.BufferedIOBase) -> tuple[dict[str, Any], bytes]:
    if handle.read(len(MAGIC)) != MAGIC:
        raise BundleError("Geen MediaGuard-herstelbundel")
    size = int.from_bytes(handle.read(4), "big")
    if not 0 < size <= MAX_HEADER:
        raise BundleError("Ongeldige kop van de herstelbundel")
    raw = handle.read(size)
    header = _read_fields(raw, {"eph": 32, "n1": 12, "n2": 12, "wrapped": 48})
    return header, raw


def _has_restore_proof(header: dict) -> bool:
    return header.get("complete") is True and header.get("proefherstel") == 1


def _is_complete(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return _has_restore_proof(_read_header(handle)[0])
    except (OSError, BundleError):
        return False


def require_complete(handle: io.BufferedIOBase) -> None:
    header, _ = _read_header(handle)
    if not _has_restore_proof(header):
        raise BundleError("De herstelinhoud van deze bundel is niet geverifieerd")


def _read_fields(raw: bytes, fields: dict[str, int]) -> dict[str, Any]:
    try:
        value = json.loads(raw)
        if (not isinstance(value, dict) or value.get("v") != 1
                or any(len(base64.b64decode(value[name], validate=True)) != size
                       for name, size in fields.items())):
            raise ValueError()
        return value
    except (KeyError, TypeError, ValueError) as exc:
        raise BundleError("Ongeldig formaat van bundel of herstelsleutel") from exc


def _read_key(raw: bytes) -> dict[str, Any]:
    return _read_fields(raw, {"salt": 16, "nonce": 12, "wrapped": 48, "public": 32})


def _key_matches(header: dict[str, Any], key: dict[str, Any]) -> bool:
    return header.get("fingerprint") == _digest(base64.b64decode(key["public"]))[:16]


def _check_pair_proof(path: Path, digests: dict[str, str]) -> bool:
    try:
        proof = json.loads(_proof_path(path).read_bytes())
    except FileNotFoundError:
        return False
    except ValueError as exc:
        raise BundleError("Ongeldig aanmaakbewijs van de herstelbundel") from exc
    if proof != digests:
        raise BundleError("Aanmaakbewijs van bundel en herstelsleutel klopt niet")
    return True


def verify_pair(
    path: Path, keyfile: Path, *, require_content: bool = True,
) -> tuple[bool | None, dict[str, str] | None]:
    """Een inhoudsbewijs vereist ook de controle van koppelingen en AV1 bij het maken."""
    try:
        if any(p.is_symlink() or not p.is_file() for p in (path, keyfile)):
            return None, None
        raw_key = keyfile.read_bytes()
        with path.open("rb") as handle:
            header, _ = _read_header(handle)
            if len(handle.read(17)) < 17:
                return None, None
            matches = _key_matches(header, _read_key(raw_key))
            if (not matches or not has_pair_proof(path)
                    or (require_content and not _has_restore_proof(header))):
                return matches, None
            proof = {"bundle": "", "key": _digest(raw_key)}
            handle.seek(0)
            proof["bundle"] = hashlib.file_digest(handle, "sha256").hexdigest()
            try:
                if _check_pair_proof(path, proof):
                    return matches, {**proof, "fingerprint": header["fingerprint"]}
            except BundleError:
                pass
            return matches, None
    except (BundleError, OSError, ValueError):
        return None, None


def has_pair_proof(path: Path) -> bool:
    return _proof_path(path).exists()


def open_bundle(path: Path, code: str, keyfile: Path) -> tuple[dict[str, Any], bytes]:
    with path.open("rb") as handle:
        header, hdr = _read_header(handle)
        body = handle.read()
    raw_key = keyfile.read_bytes()
    k = _read_key(raw_key)
    if not _key_matches(header, k):
        raise BundleError("Bundel hoort niet bij deze herstelsleutel")
    if has_pair_proof(path):
        digest = hashlib.sha256(MAGIC + len(hdr).to_bytes(4, "big") + hdr)
        digest.update(body)
        _check_pair_proof(path, {"bundle": digest.hexdigest(), "key": _digest(raw_key)})
    try:
        priv_raw = AESGCM(_code_key(code, base64.b64decode(k["salt"]))).decrypt(
            base64.b64decode(k["nonce"]), base64.b64decode(k["wrapped"]),
            b"mediaguard-bundle-key")
    except Exception as exc:  # noqa: BLE001 - InvalidTag: verkeerde code
        raise BundleError("Herstelcode klopt niet bij deze herstelsleutel") from exc
    priv = X25519PrivateKey.from_private_bytes(priv_raw)
    eph = base64.b64decode(header["eph"])
    shared = priv.exchange(X25519PublicKey.from_public_bytes(eph))
    kek = HKDF(hashes.SHA256(), 32, salt=eph, info=b"mediaguard-bundle").derive(shared)
    try:
        data_key = AESGCM(kek).decrypt(base64.b64decode(header["n1"]),
                                       base64.b64decode(header["wrapped"]), b"key")
        payload = AESGCM(data_key).decrypt(base64.b64decode(header["n2"]),
                                           body, hdr)
    except Exception as exc:  # noqa: BLE001
        raise BundleError("Bundel hoort niet bij deze herstelsleutel of is beschadigd") from exc
    return header, payload


def restore(path: Path, code: str, keyfile: Path, target: Path) -> list[str]:
    """Pakt de bundel uit in ``target`` (bv. een lege /config). Bestaande bestanden worden
    niet overschreven maar als ``.voor-herstel`` bewaard. Een bundel met een PostgreSQL-dump
    gaat naar het cluster van ``target`` (:func:`_restore_pg`). Weigert zolang de bewaker van
    MediaGuard deze map vasthoudt (de app draait, ook in een andere container): nooit een
    tweede postmaster en nooit een gewist postmaster.pid naast een draaiende app."""
    with contextlib.ExitStack() as sloten:
        if target.is_dir():
            try:  # hetzelfde slot als aio.main: de kernel geeft het vrij bij elke stop
                sloten.enter_context(schema.startup_lock(target, blocking=False))
            except BlockingIOError as exc:
                raise BundleError("MediaGuard draait nog op deze map. Stop de app in TrueNAS "
                                  "en start het herstel daarna opnieuw.") from exc
        sloten.enter_context(preupdate.config_locks(target))
        try:
            with path.open("rb") as handle:
                header, _ = _read_header(handle)
        except (OSError, BundleError):
            header = {}  # de gewone weg meldt het (eerst de schemacontrole, zoals voorheen)
        if PG_DUMP in (header.get("files") or []):
            _header, payload = open_bundle(path, code, keyfile)
            return _restore_pg(payload, target)
        preupdate.inspect_schema(
            target, encoder_migrations=preupdate.encoder_migrations(os.environ),
        )
        _header, payload = open_bundle(path, code, keyfile)
        return _extract_payload(payload, target)


def _restore_pg(payload: bytes, target: Path) -> list[str]:
    """§5.1 en §3.5 (N2): zo nodig eerst een cluster (initdb), dan de dump in een nieuwe
    database ``mediaguard``, controle tegen de metadata en daarna het token met een nieuw
    database_id (pg_meta → kopie → hoofdbestand). Een bestaande database blijft bewaard als
    ``mediaguard_voor_<tijd>`` (bij een mislukking terug onder haar naam). Bestaande
    wachtwoordbestanden blijven staan: het cluster kent alleen die. Weigert bij een draaiend
    cluster (stop MediaGuard eerst)."""
    from mediaguard.pg import cluster as pgc

    staging = Path(tempfile.mkdtemp(prefix=".mg-bundel-", dir=target))
    sock = Path(tempfile.mkdtemp(prefix="mgbh-"))  # kort pad: Unix-socket
    cl = pgc.Cluster(target, restore_trial.pg_bin(), sock)
    try:
        _extract_payload(payload, staging)
        meta = json.loads((staging / PG_META).read_text(encoding="utf-8"))
        if not isinstance(meta, dict) or meta.get("formaat") != restore_trial.DUMP_FORMAAT:
            raise BundleError("De metadata van de dump in de bundel is onleesbaar")
        bewaard = {f"secrets/{sub}/{naam}" for sub, naam in pgc.ROLLEN.values()
                   if (target / "secrets" / sub / naam).exists()}
        for sub, naam in pgc.ROLLEN.values():
            rel = f"secrets/{sub}/{naam}"
            if rel not in bewaard and (staging / rel).is_file():
                (target / "secrets" / sub).mkdir(parents=True, exist_ok=True, mode=0o700)
                shutil.copyfile(staging / rel, target / rel)
                os.chmod(target / rel, 0o600)
        (target / "core").mkdir(parents=True, exist_ok=True)
        try:
            cl.prepare()
        except (pgc.ClusterError, OSError) as exc:
            raise BundleError(f"Cluster niet klaar voor herstel (stop MediaGuard eerst): "
                              f"{exc}") from exc
        _pg_ctl(cl, "start")
        try:
            _restore_dump(cl, staging / PG_DUMP, meta, target)
        finally:
            _pg_ctl(cl, "stop")
        return [*_place(staging, target, skip={PG_DUMP, PG_META, *bewaard}), PG_DUMP]
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        shutil.rmtree(sock, ignore_errors=True)


def _pg_ctl(cl: Any, what: str) -> None:
    import subprocess

    argv = [str(cl.bin / "pg_ctl"), "-D", str(cl.data), "-w", "-t", "300"]
    argv += ["-l", str(cl.base / "herstel.log"), "start"] if what == "start" else \
        ["-m", "fast", "stop"]
    res = subprocess.run(argv, capture_output=True, text=True, check=False)  # noqa: S603
    if res.returncode:
        raise BundleError(f"PostgreSQL {what} mislukt: {res.stderr.strip()[-300:]}")


def _restore_dump(cl: Any, dump: Path, meta: dict[str, Any], target: Path) -> str:
    """De dump via :func:`herstel_database`: pg_restore in de herstel-database en daar de
    controle van tellingen en versies tegen de metadata."""
    import subprocess

    from mediaguard.pg import cluster as pgc

    def vul(herstel: str) -> None:
        res = subprocess.run([str(cl.bin / "pg_restore"), "-j", "1", "--exit-on-error",  # noqa: S603
                              "-d", cl.dsn(pgc.ADMIN, herstel, connect_timeout=10),
                              str(dump)], capture_output=True, text=True, check=False)
        if res.returncode:
            raise BundleError(f"pg_restore mislukt: {res.stderr.strip()[-300:]}")

    def controle(conn: Any) -> list[str]:
        restore_trial._sessie(conn)
        conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        fouten = restore_trial._vergelijk(meta, restore_trial._afdruk(conn),
                                          *restore_trial._versies(conn))
        conn.execute("COMMIT")
        return fouten

    return herstel_database(cl, target, vul, controle)


#: Journaal van een lopende terugzetting (MG-140 S7b): welke herstel-database, welk nieuw
#: database_id. Na een harde stop maakt :func:`herstel_afronden` het werk af of ruimt het op.
HERSTEL_JOURNAAL = ("core", "postgres", "herstel.json")


def herstel_database(cl: Any, target: Path, vul: Callable[[str], None],
                     controle: Callable[[Any], list[str]]) -> str:
    """Terugzetten via een database met een andere naam (§5.1, §3.5 N2): ``vul`` zet de
    gegevens in ``mediaguard_herstel_<tijd>``, ``controle`` (in die database) geeft de fouten.
    Pas daarna pg_meta (nieuw database_id), in één transactie omwisselen (de huidige database
    blijft als ``mediaguard_voor_<tijd>``) en het token (kopie → hoofdbestand). Een harde
    stop laat ``mediaguard`` en de tokens tot het omwisselen ongemoeid; daarna maakt
    :func:`herstel_afronden` het token af. Nooit een nieuwe omzetting, nooit gewiste tokens.
    Geeft de naam van de bewaarde database ('' als die leeg was)."""
    from psycopg import sql
    from psycopg.types.json import Jsonb

    from mediaguard.pg import cluster as pgc
    from mediaguard.pg import status

    cl.ensure_roles()  # rollen eerst: de dump zet de eigenaren terug
    herstel_afronden(cl, target)  # een eerder onderbroken terugzetting eerst
    with status.verbind(cl, "postgres") as conn:  # resten zonder journaal (kill vóór het journaal)
        for (naam,) in conn.execute("SELECT datname FROM pg_database WHERE datname LIKE %s",
                                    (f"{pgc.DATABASE}_herstel_%",)).fetchall():
            conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(naam)))
    label = status.db_label()
    db = sql.Identifier(pgc.DATABASE)
    herstel = f"{pgc.DATABASE}_herstel_{label}"
    oud = f"{pgc.DATABASE}_voor_{label}"
    nieuw_id = status.nieuw_database_id()
    status._atomisch(target.joinpath(*HERSTEL_JOURNAAL), json.dumps(
        {"herstel": herstel, "oud": oud, "database_id": nieuw_id}).encode())
    try:
        with status.verbind(cl, "postgres") as conn:
            conn.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8' "
                                 "LOCALE_PROVIDER builtin BUILTIN_LOCALE 'C.UTF-8'").format(
                                     sql.Identifier(herstel)))
        na_stap("aangemaakt")
        vul(herstel)
        na_stap("hersteld")
        with status.verbind(cl, herstel) as conn:
            fouten = controle(conn)
            if fouten:
                raise BundleError("Teruggezette database klopt niet: " + "; ".join(fouten[:5]))
            vorige = status.lees_meta(conn)
            conn.execute(
                "INSERT INTO core.pg_meta (database_id, klaar, omgezet_op, omgezet_door, sqlite, "
                "export) VALUES (%s, true, %s, %s, %s, NULL) ON CONFLICT (singleton) DO UPDATE "
                "SET database_id = EXCLUDED.database_id, klaar = true, omgezet_op = "
                "EXCLUDED.omgezet_op, omgezet_door = EXCLUDED.omgezet_door, sqlite = "
                "EXCLUDED.sqlite, export = NULL",
                (nieuw_id, (vorige or {}).get("omgezet_op") or status.nu(),
                 status.OMGEZET_DOOR, Jsonb(status.sqlite_identiteit(target))))
        na_stap("pg_meta")
        with status.verbind(cl, "postgres") as conn:
            with status.verbind(cl) as live:
                leeg = live.execute(
                    "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = "
                    "c.relnamespace WHERE n.nspname IN ('core', 'encode')").fetchone()[0] == 0
            with conn.transaction():  # beide namen tegelijk: nooit een halve 'mediaguard'
                conn.execute(sql.SQL("ALTER DATABASE {} RENAME TO {}").format(
                    db, sql.Identifier(oud)))
                conn.execute(sql.SQL("ALTER DATABASE {} RENAME TO {}").format(
                    sql.Identifier(herstel), db))
    except BaseException as exc:  # ook een onverwachte fout: herstel-database en journaal weg
        with contextlib.suppress(Exception):
            herstel_afronden(cl, target)
        if isinstance(exc, BundleError) or not isinstance(exc, Exception):
            raise
        raise BundleError(f"Herstel in PostgreSQL mislukt: {type(exc).__name__}: "
                          f"{str(exc)[:300]}") from exc
    na_stap("omgewisseld")
    try:
        if leeg:  # net door ensure_roles gemaakt: niets te bewaren
            with status.verbind(cl, "postgres") as conn:
                conn.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(oud)))
        herstel_afronden(cl, target)
    except Exception as exc:  # het journaal blijft: de volgende start of poging rondt af
        raise NaOmwisselen("" if leeg else oud, exc) from exc
    return "" if leeg else oud


class NaOmwisselen(BundleError):
    """De database is al omgewisseld; alleen het afronden (rechten, token) faalde. Het
    journaal blijft staan: :func:`herstel_afronden` maakt het later af."""

    def __init__(self, oud: str, exc: BaseException) -> None:
        super().__init__(f"de database is omgewisseld, maar het afronden (rechten en token) "
                         f"mislukte: {type(exc).__name__}: {str(exc)[:300]}; afronden volgt")
        self.oud = oud


def herstel_afronden(cl: Any, target: Path) -> list[str]:
    """Na een (onderbroken) terugzetting, vóór de toestandsmachine: is ``mediaguard`` al
    omgewisseld (pg_meta draagt het nieuwe database_id), dan rechten en token (kopie →
    hoofdbestand) afmaken, maar alleen bij een ongewijzigde SQLite-identiteit (anders beslist
    de probleempagina, §3.3). Anders de herstel-database weg; ``mediaguard`` en de tokens zijn
    dan nooit aangeraakt. Daarna het journaal weg."""
    from psycopg import sql

    from mediaguard.pg import cluster as pgc
    from mediaguard.pg import status

    pad = target.joinpath(*HERSTEL_JOURNAAL)
    try:
        journaal = json.loads(pad.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        journaal = {}  # onleesbaar: niets aannemen, niets afmaken
    if not isinstance(journaal, dict):
        journaal = {}
    with status.verbind(cl, "postgres") as conn:
        bestaat = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s",
                               (pgc.DATABASE,)).fetchone() is not None
    meta = None
    if bestaat:  # na 'cluster-weggooien' is er nog geen database: alleen opruimen
        with status.verbind(cl) as conn:
            meta = status.lees_meta(conn)
    if meta and journaal.get("database_id") and meta["database_id"] == journaal["database_id"]:
        if not status.sqlite_identiteit_gelijk(status.sqlite_identiteit(target),
                                               meta.get("sqlite")):
            uit = ["terugzetten: de SQLite-bestanden zijn na het omwisselen gewijzigd; het token "
                   "is niet bijgewerkt (zie de probleempagina)"]
        else:
            cl.ensure_roles()  # rechten op de teruggezette database
            status.schrijf_bestanden_uit_meta(target, meta)
            uit = [f"terugzetten afgerond: database {meta['database_id']} is nu de stand"]
    else:
        herstel = journaal.get("herstel")
        if isinstance(herstel, str) and herstel.startswith(f"{pgc.DATABASE}_herstel_"):
            with status.verbind(cl, "postgres") as conn:
                conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                    sql.Identifier(herstel)))
        uit = ["een onderbroken terugzetting is opgeruimd; de database is ongewijzigd"]
    status.verwijder_bestand(pad)
    return uit


def _place(staging: Path, target: Path, *, skip: set[str]) -> list[str]:
    written = []
    for src in sorted(p for p in staging.rglob("*") if p.is_file()):
        rel = src.relative_to(staging).as_posix()
        if rel in skip:
            continue
        dest = target / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            dest.rename(dest.with_name(dest.name + ".voor-herstel"))
        os.replace(src, dest)
        written.append(rel)
    return written


def _extract_payload(payload: bytes, target: Path) -> list[str]:
    written = []
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as tar:
        for m in tar.getmembers():
            if not m.isfile() or m.name.startswith("/") or ".." in Path(m.name).parts:
                continue
            dest = target / m.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                dest.rename(dest.with_name(dest.name + ".voor-herstel"))
            f = tar.extractfile(m)
            assert f is not None
            with f, dest.open("wb") as output:
                shutil.copyfileobj(f, output)
            os.chmod(dest, 0o600)
            written.append(m.name)
    return written


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - CLI
    p = argparse.ArgumentParser(prog="python -m mediaguard.maintenance.bundle")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("restore", help="herstelbundel uitpakken")
    r.add_argument("--bundel", required=True, type=Path)
    r.add_argument("--sleutel", required=True, type=Path, help="herstelsleutel.json")
    r.add_argument("--naar", required=True, type=Path, help="doelmap, bv. /config")
    r.add_argument("--code", help="herstelcode (anders gevraagd)")
    c = sub.add_parser("check", help="alleen controleren of code en bundel kloppen")
    c.add_argument("--bundel", required=True, type=Path)
    c.add_argument("--sleutel", required=True, type=Path)
    c.add_argument("--code")
    a = p.parse_args(argv)
    code = a.code or input("Herstelcode: ")
    try:
        if a.cmd == "check":
            header, _ = open_bundle(a.bundel, code, a.sleutel)
            print(f"In orde: bundel van {header['created_at']}, {len(header['files'])} bestanden")
        else:
            for name in restore(a.bundel, code, a.sleutel, a.naar):
                print(f"hersteld: {name}")
    except (BundleError, SchemaTooNew) as exc:
        print(f"FOUT: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

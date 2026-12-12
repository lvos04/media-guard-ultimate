"""Paden van de downloadclients vertalen naar wat MediaGuard ziet — zonder vragen.

SABnzbd en qBittorrent draaien meestal als aparte TrueNAS-app met hun eigen mounts: ze melden
bijvoorbeeld ``/downloads/complete/tv`` terwijl MediaGuard dezelfde map als
``/data/downloads/complete/tv`` ziet. Zonder vertaling zou de opruimer niets vinden.

Volgorde:

1. **Remote path mappings** uit Sonarr/Radarr (``/api/v3/remotepathmapping``) — die heeft de
   gebruiker of de inrichting al vastgelegd. Alleen gebruikt als de lokale kant bij MediaGuard
   echt bestaat.
2. **Automatisch herkennen**: per gemelde map zoeken we onder MediaGuard's ``/data`` (en de
   ouders van de bibliotheekmappen) een map met dezelfde naam. Een kandidaat telt als
   ≥ 3 items die de client in die map meldt er ook staan, of als hij de enige is met het
   langste gelijke staartstuk van het pad (minstens twee mapnamen, bv. ``complete/tv``).
3. Lukt dat niet eenduidig, dan wordt die map overgeslagen ("pad niet herkend"); er wordt
   niets geraden en niets gevraagd.

Gevonden vertalingen worden onthouden en bij gebruik opnieuw gecontroleerd.

Nooit vastlopen (1.4.10): elke blik op het bestandssysteem (map bestaat?, maplijst, items
tellen) draait in een eigen daemon-werkdraad met een harde wachttijd per pad
(:data:`DEFAULT_PATH_TIMEOUT_S`). Een NFS/SMB-share die in de kernel blijft hangen houdt
zo hooguit die ene draad vast; de aanroeper gaat na de wachttijd door. Hooguit
:data:`MAX_WORKERS` draden tegelijk, zodat hangende shares nooit onbeperkt draden lekken.
Een pad dat net een time-out gaf, wordt :data:`COOLDOWN_S` lang direct overgeslagen. Elk
overgeslagen of onbereikbaar pad komt in ``issues`` (pad + reden) voor de melding.
"""

from __future__ import annotations

import asyncio
import logging
import os
import stat
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path, PurePosixPath
from typing import Any

LOGGER = logging.getLogger(__name__)
STATE_KEY = "download_janitor_path_map"
MIN_ITEM_MATCHES = 3
MAX_DEPTH = 5
DEFAULT_PATH_TIMEOUT_S = 5.0     # per pad (één stat of maplijst)
DEFAULT_ROUND_TIMEOUT_S = 30.0   # hele vertaling van één ronde
MAX_WALK_DIRS = 5000             # extra rem op gigantische mappenbomen onder /data
MAX_WORKERS = 8                  # hooguit zoveel (mogelijk hangende) werkdraden tegelijk
COOLDOWN_S = 300.0               # pad met time-out zo lang direct overslaan

_slots = threading.BoundedSemaphore(MAX_WORKERS)
_cooldown: dict[str, tuple[float, str]] = {}
_cooldown_lock = threading.Lock()


class PathTimeout(TimeoutError):
    """Pad reageerde niet op tijd (of het rondemaximum is op). Is een ``OSError``."""


def reset_cooldown() -> None:
    with _cooldown_lock:
        _cooldown.clear()


def cooling(path: str) -> str | None:
    """Reden als dit pad nog in de cooldown zit, anders None."""
    with _cooldown_lock:
        hit = _cooldown.get(path)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        _cooldown.pop(path, None)
        return None


def run(fn: Callable[..., Any], *args: Any, timeout: float | None = None,
        deadline: float | None = None, key: str | None = None) -> Any:
    """``fn(*args)`` in een eigen daemon-werkdraad; hooguit ``timeout`` s (en nooit voorbij
    ``deadline``, ``time.monotonic()``) wachten, anders :class:`PathTimeout`. Een fout van
    ``fn`` komt hier terug. ``key``: pad voor de negatieve cooldown."""
    per = DEFAULT_PATH_TIMEOUT_S if timeout is None else float(timeout)
    if key is not None and (why := cooling(key)):
        raise PathTimeout(f"{why}; tijdelijk overgeslagen")
    wait = per if deadline is None else min(per, deadline - time.monotonic())
    if wait <= 0:
        raise PathTimeout("rondemaximum bereikt; pad overgeslagen")
    started = time.monotonic()
    slots = _slots
    if not slots.acquire(timeout=wait):
        raise PathTimeout(f"pad reageert niet binnen {per:g} s (alle werkdraden bezet)")
    done = threading.Event()
    out: dict[str, Any] = {}

    def work() -> None:
        try:
            out["value"] = fn(*args)
        except BaseException as exc:  # noqa: BLE001 - naar de aanroeper
            out["error"] = exc
        finally:
            slots.release()
            done.set()

    threading.Thread(target=work, name="mg-padcontrole", daemon=True).start()
    if not done.wait(max(0.0, wait - (time.monotonic() - started))):
        if wait < per:  # afgekapt door het rondemaximum: geen oordeel over het pad zelf
            raise PathTimeout("rondemaximum bereikt; pad overgeslagen")
        reason = f"pad reageert niet binnen {per:g} s (time-out)"
        if key is not None:
            with _cooldown_lock:
                _cooldown[key] = (time.monotonic() + COOLDOWN_S, reason)
        raise PathTimeout(reason)
    if "error" in out:
        raise out["error"]
    return out["value"]


async def run_async(fn: Callable[..., Any], *args: Any, **kw: Any) -> Any:
    """:func:`run` zonder de aanroepende event loop te blokkeren."""
    return await asyncio.to_thread(run, fn, *args, **kw)


def _isdir(path: str) -> bool:
    try:
        return stat.S_ISDIR(os.stat(path).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False  # bestaat niet: geen storing


def is_dir(path: str | Path, *, timeout: float | None = None,
           deadline: float | None = None) -> bool:
    """Bestaat als map? ``PathTimeout``/``OSError`` als het pad hangt of onbereikbaar is."""
    return bool(run(_isdir, str(path), timeout=timeout, deadline=deadline, key=str(path)))


def exists(path: str | Path, *, timeout: float | None = None,
           deadline: float | None = None) -> bool:
    return bool(run(os.path.exists, str(path), timeout=timeout, deadline=deadline,
                    key=str(path)))


class SearchLimit(OSError):
    """Zoeken gestopt op :data:`MAX_WALK_DIRS` (geen storing, wel onvolledig)."""


def note(issues: list[dict[str, str]] | None, path: str | Path, exc: OSError) -> None:
    """Overgeslagen pad loggen en (eenmalig per pad) in ``issues`` zetten."""
    if isinstance(exc, SearchLimit):
        kind, reason = "limit", str(exc)
    elif isinstance(exc, TimeoutError):
        kind, reason = "timeout", str(exc) or "time-out"
    else:
        kind, reason = "unreachable", f"onbereikbaar: {exc.strerror or exc}"
    LOGGER.warning("downloadpad %s overgeslagen: %s", path, reason)
    if issues is not None and all(i["path"] != str(path) for i in issues):
        issues.append({"path": str(path), "reason": reason, "kind": kind})


def _norm(p: str) -> str:
    return str(PurePosixPath(p)).rstrip("/") or "/"


def apply(path: str | None, mapping: dict[str, str]) -> str | None:
    """Langste passende voorvoegsel vervangen; onbekend = ongewijzigd."""
    if not path:
        return path
    p = _norm(path)
    best = ""
    for remote in mapping:
        r = _norm(remote)
        if (p == r or p.startswith(r + "/")) and len(r) > len(best):
            best = r
    if not best:
        return path
    local = _norm(mapping[best])
    return local + p[len(best):]


def under(path: str | None, root: str) -> bool:
    if not path:
        return False
    p, r = _norm(path), _norm(root)
    return p == r or p.startswith(r.rstrip("/") + "/")


def from_remote_path_mappings(rows: Iterable[dict[str, Any]], host: str, *,
                              timeout_s: float | None = None, deadline: float | None = None,
                              issues: list[dict[str, str]] | None = None) -> dict[str, str]:
    """Sonarr/Radarr-mappings voor deze client, alleen als de lokale kant bestaat."""
    out: dict[str, str] = {}
    for r in rows:
        if str(r.get("host") or "").lower() != host.lower():
            continue
        remote, local = str(r.get("remotePath") or ""), str(r.get("localPath") or "")
        if not (remote and local):
            continue
        try:
            if is_dir(local, timeout=timeout_s, deadline=deadline):
                out[_norm(remote)] = _norm(local)
        except OSError as exc:
            note(issues, _norm(local), exc)
    return out


def _subdirs(path: str) -> list[str]:
    with os.scandir(path) as entries:
        return [e.name for e in entries
                if not e.name.startswith(".") and e.is_dir(follow_symlinks=False)]


def _candidates(name: str, bases: Iterable[Path], *, timeout_s: float | None = None,
                deadline: float | None = None, issues: list[dict[str, str]] | None = None,
                max_dirs: int = MAX_WALK_DIRS, skip: Iterable[str] = ()) -> list[Path]:
    """Mappen met deze naam onder de basismappen (diepte ≤ MAX_DEPTH, geen verborgen mappen,
    symlinks niet volgen). Elke maplijst met eigen time-out; een hangende of onbereikbare
    submap wordt overgeslagen, de rest gaat door. Stopt bij het rondemaximum of max_dirs.
    ``skip``: mappen die nooit het doel zijn (bibliotheekmappen; een downloadmap die een
    bibliotheek raakt wordt toch geweigerd) en dus niet doorzocht worden."""
    found: list[Path] = []
    seen: set[str] = set()
    skipped = {_norm(p) for p in skip if p}
    budget = max_dirs
    for base in bases:
        try:
            if not is_dir(base, timeout=timeout_s, deadline=deadline):
                continue
        except OSError as exc:
            note(issues, base, exc)
            continue
        stack = [(str(base), 0)]
        while stack:
            if budget <= 0:
                note(issues, base, SearchLimit(f"zoeken gestopt na {max_dirs} mappen"))
                return found
            if deadline is not None and time.monotonic() >= deadline:
                note(issues, base, PathTimeout("rondemaximum bereikt; zoeken gestopt"))
                return found
            root, depth = stack.pop()
            if _norm(root) in skipped:
                continue
            budget -= 1
            if Path(root).name == name and root not in seen:
                seen.add(root)
                found.append(Path(root))
            if depth >= MAX_DEPTH:
                continue
            try:
                subs = run(_subdirs, root, timeout=timeout_s, deadline=deadline, key=root)
            except OSError as exc:
                note(issues, root, exc)
                continue
            stack.extend((os.path.join(root, d), depth + 1) for d in reversed(subs))
    return found


def _count(folder: str, names: list[str]) -> int:
    return sum(os.path.exists(os.path.join(folder, n)) for n in names)


def _suffix_len(remote: str, local: Path) -> int:
    a, b = PurePosixPath(remote).parts[::-1], local.parts[::-1]
    n = 0
    for x, y in zip(a, b, strict=False):
        if x != y or x == "/":
            break
        n += 1
    return n


def detect(remote_dir: str, item_names: Iterable[str], bases: Iterable[Path], *,
           timeout_s: float | None = None, deadline: float | None = None,
           issues: list[dict[str, str]] | None = None,
           skip: Iterable[str] = ()) -> tuple[str | None, str]:
    """Zoek de lokale map voor een door de client gemelde map. (pad of None, uitleg).
    Hangt of faalt een pad, dan wordt het overgeslagen en in ``issues`` gemeld."""
    remote = _norm(remote_dir)
    try:
        if is_dir(remote, timeout=timeout_s, deadline=deadline):
            return remote, "zelfde pad"
    except OSError as exc:
        note(issues, remote, exc)
        return None, (str(exc) if isinstance(exc, TimeoutError)
                      else f"onbereikbaar: {exc.strerror or exc}")
    name = PurePosixPath(remote).name
    if not name:
        return None, "pad niet herkend"
    cands = _candidates(name, bases, timeout_s=timeout_s, deadline=deadline, issues=issues,
                        skip=skip)
    if not cands:
        return None, "pad niet herkend: geen map met deze naam bij MediaGuard"
    names = [n for n in item_names if n]
    counts: list[tuple[int, Path]] = []
    for c in cands:
        try:
            n = run(_count, str(c), names, timeout=timeout_s, deadline=deadline,
                    key=str(c)) if names else 0
        except OSError as exc:
            note(issues, c, exc)
            n = 0
        counts.append((n, c))
    scored = sorted(counts, key=lambda x: -x[0])
    if scored[0][0] >= MIN_ITEM_MATCHES and (len(scored) == 1 or scored[1][0] < scored[0][0]):
        return str(scored[0][1]), f"{scored[0][0]} items gevonden op beide plekken"
    by_suffix = sorted(((_suffix_len(remote, c), c) for c in cands), key=lambda x: -x[0])
    top = by_suffix[0][0]
    if top >= 2 and (len(by_suffix) == 1 or by_suffix[1][0] < top):
        return str(by_suffix[0][1]), "zelfde mappenstructuur"
    return None, "pad niet herkend: meerdere mogelijke mappen"


async def detect_async(remote_dir: str, item_names: Iterable[str], bases: Iterable[Path], *,
                       timeout_s: float | None = None, round_timeout_s: float | None = None
                       ) -> dict[str, Any]:
    """:func:`detect` buiten de event loop met rondemaximum: ``{"path", "reason", "issues",
    "timed_out", "unreachable"}``."""
    issues: list[dict[str, str]] = []
    deadline = time.monotonic() + (DEFAULT_ROUND_TIMEOUT_S if round_timeout_s is None
                                   else round_timeout_s)
    path, reason = await asyncio.to_thread(detect, remote_dir, list(item_names), list(bases),
                                           timeout_s=timeout_s, deadline=deadline,
                                           issues=issues)
    return {"path": path, "reason": reason, "issues": issues,
            "timed_out": [i["path"] for i in issues if i["kind"] == "timeout"],
            "unreachable": [i["path"] for i in issues if i["kind"] == "unreachable"]}

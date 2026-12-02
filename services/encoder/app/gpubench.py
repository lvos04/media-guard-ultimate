"""GPU-plekken optimaliseren (rapport 7 §4.5).

Hoeveel encodes tegelijk haalt de Arc de hoogste totale snelheid? Dat hangt af van de kaart,
de driver, lookahead (videogeheugen) en de variant. In plaats van te gokken meet de engine het
zelf: 1, 2 en 4 korte proefencodes tegelijk op hetzelfde synthetische 1080p-beeld, met exact
de echte encodeopbouw (commandos.encode_gpu), en kiest het kleinste aantal dat (vrijwel) de
hoogste totale fps haalt. Alleen een volledig gelukte meting telt. Het resultaat is een bovengrens
voor de planner; het in MediaGuard ingestelde aantal blijft het maximum.

Zonder interactie: de meting draait één keer na het vinden van de GPU, en opnieuw als de
'vingerafdruk' verandert (andere kaart/variant/driverversie of lookahead aan/uit), alleen als
de GPU-baan op dat moment niets doet.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.media import gpuvarianten

LOGGER = logging.getLogger(__name__)

STATE_KEY = "gpu_plekken"
CANDIDATES = (1, 2, 4)
CLIP_SECONDS = 8
CLIP_FPS = 24
CLIP_SIZE = "1920x1080"
GOOD_ENOUGH = 0.95  # het kleinste aantal plekken met ≥ 95 % van de hoogste totale fps
RUN_TIMEOUT = 180.0
_RUNNING = {"busy": False}


def _now() -> str:
    return datetime.now(UTC).isoformat()


# Hoort bij de opbouw van de proef: een nieuwe opbouw meet na de update één keer opnieuw.
BENCH_BUILD = "1.3.6-encode_gpu"
RETRY_FAILED_SECONDS = 24 * 3600


def make_clip(target: Path) -> str | None:
    """Synthetisch 1080p-proefbestand (h264, ± 8 s). Geeft een foutregel of None."""
    import subprocess

    command = ["ffmpeg", "-hide_banner", "-nostats", "-loglevel", "error", "-y", "-f", "lavfi",
               "-i", f"testsrc2=size={CLIP_SIZE}:rate={CLIP_FPS}:duration={CLIP_SECONDS}",
               "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(target)]
    try:
        done = subprocess.run(command, capture_output=True, timeout=RUN_TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"proefbeeld maken mislukte: {exc}"[:200]
    if done.returncode != 0 or not target.is_file():
        tail = done.stderr.decode(errors="replace").strip().splitlines()[-1:] or [""]
        return f"proefbeeld maken mislukte: {tail[0]}"[:200]
    return None


def bench_commands(clip: Path, out_dir: Path, variant: dict[str, Any], render_node: str, *,
                   lookahead: bool) -> Any:
    """Bouwer per proefproces met exact de echte encodeopbouw (commandos.encode_gpu, zoals de
    uitvoerder hem gebruikt): zelfde variant, lookahead, ratemodus en hardwaredecode.
    Gebruikersrapport 1.3.5 (bug 7): de oude, eigen proefregel schreef naar '-f null' en
    faalde met 'Nothing was written into output file' terwijl echte encodes liepen."""
    from app.media import commandos
    from app.media.beslissen import STANDAARD, Besluit
    from app.media.probe import probe

    info = probe(str(clip))
    if info is None:
        raise ValueError("proefbeeld is niet leesbaar met ffprobe")
    decision = Besluit(actie="hercoderen", baan="gpu", encoder="av1_qsv")

    def make(index: int) -> tuple[list[str], Path]:
        target = out_dir / f"proef-{index}.mkv"
        built = commandos.encode_gpu(
            info, decision, dict(STANDAARD), str(clip), str(target), render_node=render_node,
            variant=variant, hw_decode=commandos.hw_decode_supported(info), lookahead=lookahead)
        return [*built[:-1], "-f", "matroska", str(target)], target

    return make


def _vram_bytes(pids: list[int]) -> int | None:
    """Videogeheugen van de proefprocessen uit /proc/<pid>/fdinfo (i915/xe, best effort)."""
    total = 0
    seen = False
    for pid in pids:
        directory = Path(f"/proc/{pid}/fdinfo")
        try:
            entries = list(directory.iterdir())
        except OSError:
            continue
        for entry in entries:
            try:
                text = entry.read_text(errors="replace")
            except OSError:
                continue
            if "drm-driver" not in text:
                continue
            for match in re.finditer(
                    r"^drm-(?:resident|total)-(?:local0|vram\d*):\s*(\d+)\s*(KiB|MiB)?",
                    text, re.M):
                value = int(match.group(1)) * (1024 if match.group(2) == "KiB" else
                                               1024 * 1024 if match.group(2) == "MiB" else 1)
                total += value
                seen = True
                break
    return total if seen else None


async def _run_parallel(make: Any, count: int) -> dict[str, Any]:
    started = time.monotonic()
    planned = [make(index) for index in range(count)]
    processes = [await asyncio.create_subprocess_exec(
        *command, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        for command, _target in planned]
    peak_vram: int | None = None

    async def sample_vram() -> None:
        nonlocal peak_vram
        while any(p.returncode is None for p in processes):
            value = _vram_bytes([p.pid for p in processes if p.returncode is None])
            if value is not None:
                peak_vram = max(peak_vram or 0, value)
            await asyncio.sleep(0.5)

    sampler = asyncio.create_task(sample_vram())
    try:
        results = await asyncio.wait_for(
            asyncio.gather(*(p.communicate() for p in processes)), timeout=RUN_TIMEOUT)
    except TimeoutError:
        for process in processes:
            if process.returncode is None:
                process.kill()
        return {"plekken": count, "ok": False, "fout": "duurde te lang"}
    finally:
        sampler.cancel()
    elapsed = max(0.001, time.monotonic() - started)
    for process, (_out, err), (_command, target) in zip(processes, results, planned,
                                                        strict=True):
        if process.returncode != 0 or not target.is_file() or target.stat().st_size <= 0:
            lines = (err or b"").decode(errors="replace").strip().splitlines()
            # de eerste foutregel zegt meer dan de slotregel ("Conversion failed!")
            wanted = [ln for ln in lines if re.search(r"error|fail|invalid|unsupported", ln,
                                                     re.I)] or lines or ["geen uitvoer"]
            reason = wanted[0] if process.returncode != 0 else "leeg resultaat"
            return {"plekken": count, "ok": False, "fout": reason.strip()[:200]}
    frames = count * CLIP_SECONDS * CLIP_FPS
    return {"plekken": count, "ok": True, "fps": round(frames / elapsed, 1),
            "seconden": round(elapsed, 1),
            "vram_mb": round(peak_vram / 1024 / 1024) if peak_vram else None}


def choose(results: list[dict[str, Any]]) -> int | None:
    good = [r for r in results if r.get("ok")]
    if not good:
        return None
    best = max(float(r["fps"]) for r in good)
    return min(int(r["plekken"]) for r in good if float(r["fps"]) >= best * GOOD_ENOUGH)


def fingerprint(settings: Any, ffmpeg_version: str | None, lookahead: bool) -> str:
    variant = settings.gpu_variant or gpuvarianten.STANDAARD
    return json.dumps({"node": str(settings.render_node), "variant": variant.get("id"),
                       "ffmpeg": ffmpeg_version, "lookahead": lookahead, "opbouw": BENCH_BUILD,
                       "driver": _driver_version()}, sort_keys=True)


def _driver_version() -> str | None:
    for path in ("/usr/lib/x86_64-linux-gnu/dri/iHD_drv_video.so",):
        try:
            return str(int(os.stat(path).st_mtime))
        except OSError:
            continue
    return None


def load(database: Any) -> dict[str, Any] | None:
    try:
        row = database.fetch_one("SELECT waarde FROM staat WHERE sleutel=?", (STATE_KEY,))
    except Exception:  # noqa: BLE001 - tabel nog niet aangemaakt
        return None
    if row is None:
        return None
    try:
        value = json.loads(str(row["waarde"]))
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _save(database: Any, value: dict[str, Any]) -> None:
    database.execute(
        "INSERT INTO staat(sleutel,waarde,tijd) VALUES (?,?,?) ON CONFLICT(sleutel) DO "
        "UPDATE SET waarde=excluded.waarde,tijd=excluded.tijd",
        (STATE_KEY, json.dumps(value, ensure_ascii=False), _now()))


def lane_cap(database: Any, desired: int) -> int:
    """Bovengrens voor de GPU-baan uit de laatste meting (nooit boven het ingestelde aantal)."""
    from app import afstelling

    if desired <= 1 or not afstelling.get("gpu_plekken_auto"):
        return desired
    state = load(database) or {}
    best = state.get("beste")
    return min(desired, int(best)) if isinstance(best, int) and best >= 1 else desired


async def run(database: Any, settings: Any, *, configured: int,
              ffmpeg_version: str | None = None) -> dict[str, Any]:
    """Meet 1/2/4 plekken (≤ ingesteld aantal) en sla de keuze op."""
    from app.media import commandos

    if _RUNNING["busy"]:
        return {"bezig": True}
    _RUNNING["busy"] = True
    try:
        import tempfile

        variant = settings.gpu_variant or gpuvarianten.STANDAARD
        lookahead = commandos.lookahead_enabled() and not gpuvarianten.is_vaapi(variant)
        counts = [c for c in CANDIDATES if c <= max(1, configured)] or [1]
        results: list[dict[str, Any]] = []
        base = Path(settings.cache_root) if Path(settings.cache_root).is_dir() else None
        with tempfile.TemporaryDirectory(prefix="gpuplekken-", dir=base) as raw:
            folder = Path(raw)
            problem = await asyncio.to_thread(make_clip, folder / "bron.mkv")
            if problem is None:
                try:
                    make = bench_commands(folder / "bron.mkv", folder, variant,
                                          str(settings.render_node), lookahead=lookahead)
                except ValueError as exc:
                    problem = str(exc)
            if problem is not None:
                results.append({"plekken": 1, "ok": False, "fout": problem})
            else:
                for count in counts:
                    result = await _run_parallel(make, count)
                    results.append(result)
                    if not result.get("ok"):
                        break
        # Alleen een volledig gelukte meting telt (rapport 1.3.5, bug 7): bij een fout
        # verandert er niets en blijft het ingestelde aantal gelden.
        complete = all(r.get("ok") for r in results) and len(results) == len(counts)
        best = choose(results) if complete else None
        value = {"gemeten_op": _now(), "vingerafdruk": fingerprint(
            settings, ffmpeg_version, lookahead), "resultaten": results, "beste": best,
            "ingesteld": configured, "opbouw": BENCH_BUILD,
            "uitleg_nl": (f"Gemeten: {', '.join(_describe(r) for r in results)}. "
                          + (f"MediaGuard gebruikt {best} GPU-plek(ken)." if best else
                             "Meting mislukt; het ingestelde aantal blijft gelden."))}
        _save(database, value)
        LOGGER.info("GPU-plekken gemeten: %s", value["uitleg_nl"])
        return value
    finally:
        _RUNNING["busy"] = False


def _describe(result: dict[str, Any]) -> str:
    if not result.get("ok"):
        reason = f" ({result['fout']})" if result.get("fout") else ""
        return f"{result['plekken']} tegelijk mislukt{reason}"
    vram = f", {result['vram_mb']} MB videogeheugen" if result.get("vram_mb") else ""
    return f"{result['plekken']} tegelijk {str(result['fps']).replace('.', ',')} fps{vram}"


def due(database: Any, settings: Any, gpu_enabled: bool, gpu_busy: bool,
        ffmpeg_version: str | None) -> bool:
    """Moet er (opnieuw) gemeten worden? Alleen met een werkende, stille GPU-baan."""
    from app import afstelling
    from app.media import commandos

    if not gpu_enabled or gpu_busy or not afstelling.get("gpu_plekken_auto"):
        return False
    variant = settings.gpu_variant or gpuvarianten.STANDAARD
    lookahead = commandos.lookahead_enabled() and not gpuvarianten.is_vaapi(variant)
    state = load(database)
    if state is None or state.get("vingerafdruk") != fingerprint(
            settings, ffmpeg_version, lookahead):
        return True
    if state.get("beste") is None:
        # mislukte meting: na een dag opnieuw proberen in plaats van nooit meer
        try:
            age = (datetime.now(UTC) - datetime.fromisoformat(str(state.get("gemeten_op"))))
        except (TypeError, ValueError):
            return True
        return age.total_seconds() >= RETRY_FAILED_SECONDS
    return False

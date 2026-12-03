"""Afscherming van appdata per nevendienst (Landlock-allowlist in aio_access)."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from mediaguard import aio, aio_access

FORK_NAMES = [instance for instance, _kind, _port in aio.FORKS]


def _config_paths(spec: aio.Spec, config: Path) -> list[Path]:
    """Alle paden onder /config uit de omgeving en de argumenten van een dienst."""
    found = []
    for value in [*spec.env.values(), *spec.argv]:
        text = value.removeprefix("-data=")
        if text == str(config) or text.startswith(f"{config}/"):
            found.append(Path(text))
    return found


def test_forknamen_gelijk_aan_de_bewaker():
    assert tuple(FORK_NAMES) == aio_access.FORKS


def test_allowlist_per_dienst(tmp_path):
    config = tmp_path / "config"
    toegang = {name: aio_access.config_access(config, name)
               for name in [*FORK_NAMES, "encode", "hookguard", "web", "", "onbekend"]}
    intern = config / "secrets" / "internal"
    for fork in FORK_NAMES:
        assert toegang[fork] == [intern, config / fork]
    assert toegang["encode"] == [intern, config / "encode", config / "logs"]
    for name in ("hookguard", "web", "", "onbekend"):
        assert toegang[name] == [intern]


def test_alle_envpaden_vallen_binnen_de_allowlist(tmp_path):
    config = tmp_path / "config"
    env = {"MG_AIO_CONFIG": str(config), "MG_AIO_WORK": str(tmp_path / "werk"),
           "MG_AIO_DATA": str(tmp_path / "data")}
    diensten = [s for s in aio.build_specs(env) if s.restricted_roots]
    assert {s.name for s in diensten} == {*FORK_NAMES, "encode", "hookguard", "web"}
    for spec in diensten:
        allowed = aio_access.config_access(config, spec.name)
        for path in _config_paths(spec, config):
            if path.is_relative_to(config / "core"):
                continue  # privé: alleen de bestaande alleen-lezen kernregels gelden daar
            assert any(path.is_relative_to(a) for a in allowed), (spec.name, str(path))


PROBE = """
import json, sys
from pathlib import Path
uitkomst = {}
for pad in json.loads(sys.argv[1]):
    try:
        Path(pad).open('rb').close()
        uitkomst[pad] = 'open'
    except PermissionError:
        uitkomst[pad] = 'geweigerd'
eigen = sys.argv[2]
if eigen:
    nieuw = Path(eigen) / 'schrijfproef'
    nieuw.write_text('x')
    nieuw.unlink()
print(json.dumps(uitkomst))
"""


@pytest.fixture
def appdata(tmp_path):
    config = tmp_path / "config"
    files = {
        "secrets.key": config / "encode" / "secrets.key",
        "app.db": config / "encode" / "app.db",
        "log": config / "logs" / "core.log",
        "token": config / "secrets" / "internal" / "token",
        "kern": config / "core" / "mediaguard.db",
        **{fork: config / fork / "config.xml" for fork in FORK_NAMES},
    }
    for path in files.values():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("proef")
    env = {"MG_AIO_CONFIG": str(config), "MG_AIO_WORK": str(tmp_path / "werk"),
           "MG_AIO_DATA": str(tmp_path / "data")}
    return config, files, env


@pytest.mark.parametrize("dienst", [*FORK_NAMES, "encode", "hookguard", "web"])
def test_dienst_opent_alleen_eigen_appdata(appdata, dienst):
    config, files, env = appdata
    spec = next(s for s in aio.build_specs(env) if s.name == dienst)
    if dienst in FORK_NAMES:
        allowed, eigen = {"token", dienst}, config / dienst
    elif dienst == "encode":
        allowed, eigen = {"token", "secrets.key", "app.db", "log", "kern"}, config / "encode"
    elif dienst == "hookguard":
        allowed, eigen = {"token", "kern"}, None  # bestaande alleen-lezen schemavoorcontrole
    else:
        allowed, eigen = {"token"}, None
    paden = [str(p) for p in files.values()]
    spec.argv = [sys.executable, "-I", "-c", PROBE, json.dumps(paden), str(eigen or "")]
    proc = subprocess.run(spec.start_command(), capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    uitkomst = json.loads(proc.stdout)
    verwacht = {str(p): "open" if key in allowed else "geweigerd" for key, p in files.items()}
    assert uitkomst == verwacht

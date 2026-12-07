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


def test_allowlist_per_dienst(tmp_path):
    config = tmp_path / "config"
    toegang = {name: aio_access.config_access(config, name)
               for name in [*FORK_NAMES, "encode", "hookguard", "web", "", "onbekend"]}
    for fork in FORK_NAMES:
        assert toegang[fork] == [config / fork]
    assert toegang["encode"] == [config / "encode", config / "logs"]
    for name in ("hookguard", "web", "", "onbekend"):
        assert toegang[name] == []


def test_alle_envpaden_vallen_binnen_de_allowlist(tmp_path):
    config = tmp_path / "config"
    env = {"MG_AIO_CONFIG": str(config), "MG_AIO_WORK": str(tmp_path / "werk"),
           "MG_AIO_DATA": str(tmp_path / "data")}
    diensten = [s for s in aio.build_specs(env) if s.restricted_roots]
    assert {s.name for s in diensten} == {*FORK_NAMES, "encode", "hookguard", "web", "postgres"}
    for spec in diensten:
        allowed = aio_access.config_access(config, spec.name)
        if spec.name == "encode":
            allowed.append(config / "secrets" / "internal")  # alleen-lezen regel
        if spec.name in {"encode", "hookguard"}:
            allowed.append(config / "secrets" / spec.name)  # alleen-lezen passfile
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
        "pgdata": config / "core" / "postgres" / "18" / "data" / "PG_VERSION",
        "pg-admin": config / "secrets" / "core" / "pg-admin",
        "pg-encode": config / "secrets" / "encode" / "pg",
        "pg-hookguard": config / "secrets" / "hookguard" / "pg",
        **{fork: config / fork / "config.xml" for fork in FORK_NAMES},
    }
    for path in files.values():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("proef")
    env = {"MG_AIO_CONFIG": str(config), "MG_AIO_WORK": str(tmp_path / "werk"),
           "MG_AIO_DATA": str(tmp_path / "data")}
    return config, files, env


@pytest.mark.parametrize("dienst", [*FORK_NAMES, "encode", "hookguard", "web", "postgres"])
def test_dienst_opent_alleen_eigen_appdata(appdata, dienst):
    config, files, env = appdata
    spec = next(s for s in aio.build_specs(env) if s.name == dienst)
    if dienst in FORK_NAMES:
        allowed, eigen = {dienst}, config / dienst
    elif dienst == "encode":
        allowed = {"token", "secrets.key", "app.db", "log", "kern", "pg-encode"}
        eigen = config / "encode"
    elif dienst == "hookguard":
        allowed, eigen = {"kern", "pg-hookguard"}, None  # kern: bestaande schemavoorcontrole
    elif dienst == "postgres":
        # alleen de eigen datamap: niet de kerndatabase, niet de geheimen (MG-140 §2.3)
        allowed, eigen = {"pgdata"}, config / "core" / "postgres" / "18" / "data"
    else:
        allowed, eigen = set(), None
    paden = [str(p) for p in files.values()]
    spec.argv = [sys.executable, "-I", "-c", PROBE, json.dumps(paden), str(eigen or "")]
    proc = subprocess.run(spec.start_command(), capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    uitkomst = json.loads(proc.stdout)
    verwacht = {str(p): "open" if key in allowed else "geweigerd" for key, p in files.items()}
    assert uitkomst == verwacht


SCHRIJF = """
import sys
from pathlib import Path
token = Path(sys.argv[1])
assert token.read_text() == 'proef'
for actie in (lambda: token.open('ab'), lambda: (token.parent / 'nieuw').write_text('x')):
    try:
        actie()
    except PermissionError:
        continue
    sys.exit(17)
"""


def test_encoder_leest_token_alleen_ook_na_vervangen(appdata):
    config, files, env = appdata
    spec = next(s for s in aio.build_specs(env) if s.name == "encode")
    token = files["token"]
    nieuw = token.with_name("token.nieuw")
    nieuw.write_text("proef")
    nieuw.replace(token)  # nieuwe inode, zoals bij het opnieuw aanmaken
    spec.argv = [sys.executable, "-I", "-c", SCHRIJF, str(token)]
    proc = subprocess.run(spec.start_command(), capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


ENVIRON = """
import sys
try:
    open(sys.argv[1], 'rb').read()
except PermissionError:
    sys.exit(0)
sys.exit(17)
"""


def test_fork_leest_geen_environ_van_een_andere_dienst(appdata):
    _config, _files, env = appdata
    specs = {s.name: s for s in aio.build_specs(env)}
    ander = specs[FORK_NAMES[1]]
    ander.argv = [sys.executable, "-I", "-c", "import sys; sys.stdin.read()"]
    with subprocess.Popen(ander.start_command(), stdin=subprocess.PIPE) as doel:
        try:
            fork = specs[FORK_NAMES[0]]
            fork.argv = [sys.executable, "-I", "-c", ENVIRON, f"/proc/{doel.pid}/environ"]
            proc = subprocess.run(fork.start_command(), capture_output=True, text=True,
                                  check=False)
        finally:
            doel.communicate(b"", timeout=10)
    assert proc.returncode == 0, proc.stderr


def test_importfout_geeft_nette_melding(tmp_path):
    lege = tmp_path / "leeg"
    lege.mkdir()
    script = Path(aio_access.__file__)
    # -I zonder site-packages-pad naar mediaguard: de import in config_access faalt.
    proc = subprocess.run([sys.executable, "-I", "-S", str(script), str(tmp_path), str(tmp_path),
                           str(tmp_path), "sonarr-series", "true"],
                          capture_output=True, text=True, check=False, cwd=lege)
    assert proc.returncode == 1
    assert "kon niet afgeschermd starten" in proc.stderr
    assert "Traceback" not in proc.stderr

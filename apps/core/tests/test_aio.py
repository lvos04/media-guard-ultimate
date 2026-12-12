"""Alles-in-één-image: diensten, poorten, sleutels en dat opstarten nooit hard faalt."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mediaguard import aio, aio_healthcheck, aio_web, bootstrap


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    return {"MG_AIO_CONFIG": str(tmp_path / "config"), "MG_AIO_WORK": str(tmp_path / "work"),
            "MG_AIO_DATA": str(tmp_path / "data"), "PATH": os.environ["PATH"], **extra}


@pytest.mark.parametrize("type_logmap", ["map", "symlink"])
@pytest.mark.parametrize("type_oud_log", ["bestand", "symlink", "hardlink", "fifo"])
def test_prepare_runtime_wijzigt_alleen_eigenaars_van_eigen_logs(
    tmp_path, monkeypatch, type_logmap, type_oud_log,
):
    config = tmp_path / "config"
    config.mkdir()
    buiten = tmp_path / "buiten"
    buiten.mkdir()
    doel = buiten / "proef"
    doel.touch()
    logs = config / "logs"
    if type_logmap == "symlink":
        logs.symlink_to(buiten, target_is_directory=True)
    else:
        logs.mkdir()
    huidig = logs / "supervisor.log"
    huidig.touch()
    oud = logs / "supervisor.log.1"
    if type_oud_log == "bestand":
        oud.touch()
    elif type_oud_log == "symlink":
        oud.symlink_to(doel)
    elif type_oud_log == "hardlink":
        oud.hardlink_to(doel)
    else:
        os.mkfifo(oud)

    runtime = tmp_path / "status"
    monkeypatch.setattr(aio, "HEALTH_FILE", str(runtime / "health"))
    fstat, lstat = os.fstat, Path.lstat
    wijzigingen = []

    def root_eigenaar(info):
        return SimpleNamespace(st_mode=info.st_mode, st_uid=0, st_nlink=info.st_nlink)

    with monkeypatch.context() as proef:
        proef.setattr(os, "fstat", lambda fd: root_eigenaar(fstat(fd)))
        proef.setattr(Path, "lstat", lambda pad: root_eigenaar(lstat(pad)))
        proef.setattr(os, "chown", lambda pad, *_a, **_kw: wijzigingen.append(lstat(pad).st_ino))
        proef.setattr(os, "fchown", lambda fd, *_a: wijzigingen.append(fstat(fd).st_ino))
        aio.prepare_runtime(config, runtime / "web", (568, 568), recovering=False)

    verwacht = [runtime.stat().st_ino]
    if type_logmap == "map":
        verwacht += [logs.stat().st_ino, huidig.stat().st_ino]
        if type_oud_log == "bestand":
            verwacht.append(oud.stat().st_ino)
    assert wijzigingen == verwacht


@pytest.mark.parametrize("veld", ["PUID", "PGID"])
@pytest.mark.parametrize("uid", [0, 568])
def test_aio_en_healthcheck_weigeren_ongeldige_identiteit(tmp_path, monkeypatch, veld, uid):
    env = _env(tmp_path, MG_HOST="localhost", PUID="568", PGID="568")
    env[veld] = "ongeldig"
    monkeypatch.setenv(veld, "ongeldig")
    monkeypatch.setattr(os, "geteuid", lambda: uid)
    monkeypatch.setattr(signal, "signal", lambda *_: None)
    voorbereiding = Mock(side_effect=ValueError("voorbereiding is al bereikt"))
    diensten = Mock(return_value=0)
    monkeypatch.setattr(aio, "prepare_start", voorbereiding)
    monkeypatch.setattr(aio, "restrict_process", Mock())
    monkeypatch.setattr(aio, "_run_services", diensten)
    restrict_health = Mock()
    monkeypatch.setattr(aio_healthcheck, "restrict_process", restrict_health)

    assert (aio._run(env, Path(env["MG_AIO_CONFIG"])), aio_healthcheck.main([])) == (1, 1)
    voorbereiding.assert_not_called()
    diensten.assert_not_called()
    restrict_health.assert_not_called()


def test_webbewaker_weigert_ongeldige_berichten_en_leest_verder(monkeypatch):
    kanaal = Mock()
    kanaal.recv.side_effect = [b"start", b"onbekend", b"  ", b"poll \xff", b"signal 41 ongeldig",
                               b"poll 41" + b" " * 64, b"poll 41", b""]
    proces = Mock(pid=41)
    proces.poll.return_value = 0
    starten = Mock(return_value=proces)
    monkeypatch.setattr(aio_web.subprocess, "Popen", starten)

    aio_web.run(kanaal, ["proef"])

    starten.assert_called_once()
    assert [aanroep.args[0] for aanroep in kanaal.sendall.call_args_list] == [
        b"41", *[b"error"] * 5, b"0",
    ]


def test_specs_cover_all_services_with_generated_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("MG_UID", str(os.getuid()))
    monkeypatch.setenv("MG_GID", str(os.getgid()))
    env = _env(tmp_path)
    (tmp_path / "data").mkdir()
    (tmp_path / "work").mkdir()
    warnings = aio.prepare(env)
    # niet als mount gekoppeld in de test: alleen meldingen, geen exceptie
    assert any("/config" in w for w in warnings)
    specs = {s.name: s for s in aio.build_specs(env)}
    assert set(specs) == {"core", "recovery", "encode", "web", "sonarr-series", "sonarr-anime",
                          "radarr-films", "radarr-animefilms", "hookguard", "postgres"}
    secrets = tmp_path / "config" / "secrets"
    sonarr = specs["sonarr-series"].env
    keys = secrets / "sonarr-series"
    assert sonarr["SONARR__AUTH__APIKEY"] == (keys / "apikey").read_text().strip()
    assert sonarr["MEDIAGUARD_HOOK_KEY"] == (keys / "hookkey").read_text().strip()
    assert sonarr["SONARR__SERVER__PORT"] == "38989"
    assert specs["radarr-animefilms"].env["RADARR__SERVER__PORT"] == "37879"
    assert specs["radarr-films"].argv[0] == "/app/radarr/bin/Radarr"
    # core kent alle instanties op het interne adres en dezelfde publieke poort (Seerr)
    core = specs["core"].env
    assert core["MG_INSTANCE_SONARR_ANIME_URL"] == "http://127.0.0.1:38990"
    assert core["MG_INSTANCE_SONARR_ANIME_PUBLIC_PORT"] == "38990"
    assert core["MG_BIND"] == "127.0.0.1" and specs["recovery"].env["MG_ROLE"] == "recovery"
    assert core["MG_LIBRARY_ROOTS"] == str(tmp_path / "data")
    # geheimen zijn door de core-loader te lezen
    loaded = dict(core)
    bootstrap.load_secret_files(loaded)
    assert loaded["MG_INSTANCE_RADARR_FILMS_APIKEY"] == \
        specs["radarr-films"].env["RADARR__AUTH__APIKEY"]
    assert specs["web"].env["PORT"] == "30080"
    assert specs["encode"].env["MG_INTERNAL_TOKEN_FILE"].endswith("secrets/internal/token")
    # werkmappen bestaan
    assert (tmp_path / "work" / "encode" / "staging").is_dir()
    assert (tmp_path / "work" / "quarantine").is_dir()


def test_ports_are_configurable(tmp_path):
    env = _env(tmp_path, MG_WEB_PORT="31000", MG_PORT_SONARR_SERIES="40000")
    specs = {s.name: s for s in aio.build_specs(env)}
    assert specs["web"].env["PORT"] == "31000"
    assert specs["sonarr-series"].env["SONARR__SERVER__PORT"] == "40000"
    assert specs["core"].env["MG_INSTANCE_SONARR_SERIES_PUBLIC_PORT"] == "40000"


def test_prepare_never_raises_when_appdata_unwritable(tmp_path, monkeypatch):
    def boom():
        raise PermissionError(13, "Permission denied", "/config/secrets")

    monkeypatch.setattr(aio.bootstrap, "main", boom)
    warnings = aio.prepare(_env(tmp_path))
    assert any("schrijfrechten" in w for w in warnings)


def test_supervisor_restarts_crashed_service_and_stops_cleanly(tmp_path):
    marker = tmp_path / "starts"
    script = (f"import pathlib,sys; p=pathlib.Path({str(marker)!r}); "
              "p.write_text(p.read_text()+'x' if p.exists() else 'x'); sys.exit(3)")
    spec = aio.Spec("crash", [sys.executable, "-c", script], {"PATH": os.environ["PATH"]})
    sleeper = aio.Spec("sleep", [sys.executable, "-c", "import time; time.sleep(60)"],
                       {"PATH": os.environ["PATH"]})
    sup = aio.Supervisor([spec, sleeper], None, None)
    import threading
    t = threading.Thread(target=sup.run, daemon=True)
    t.start()
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and len(marker.read_text() if marker.exists() else "") < 2:
        time.sleep(0.2)
    assert len(marker.read_text()) >= 2  # opnieuw gestart na crash
    proc = sleeper.proc
    sup.stop()
    t.join(30)
    assert proc is not None and proc.poll() is not None


def test_missing_binary_does_not_crash_supervisor(tmp_path):
    spec = aio.Spec("missing", [str(tmp_path / "nope")], {})
    sup = aio.Supervisor([spec], None, None)
    sup.start(spec)
    assert spec.proc is None and spec.next_start > 0
    subprocess.run([sys.executable, "-c", "pass"], check=True)


def test_ready_and_problem_page(tmp_path, monkeypatch):
    monkeypatch.setenv("MG_UID", str(os.getuid()))
    monkeypatch.setenv("MG_GID", str(os.getgid()))
    env = _env(tmp_path)
    assert not aio.ready(env)
    aio.prepare(env)
    assert aio.ready(env)
    page = aio.problem_page(["Appdata <b>niet</b> schrijfbaar"]).decode()
    assert "&lt;b&gt;niet&lt;/b&gt;" in page and "apps" in page


def test_start_order_fork_settings_and_health_urls(tmp_path):
    specs = aio.build_specs(_env(tmp_path))
    names = [s.name for s in specs]
    # PostgreSQL, hookwacht, dan Sonarr/Radarr, dan encoder, core (wacht op de forks), recovery,
    # web
    assert names[:2] == ["postgres", "hookguard"]
    assert set(names[2:6]) == {"sonarr-series", "sonarr-anime", "radarr-films",
                               "radarr-animefilms"}
    assert names[6:] == ["encode", "core", "recovery", "web"]
    by = {s.name: s for s in specs}
    assert sorted(by["core"].wait_for) == [37878, 37879, 38989, 38990]
    assert by["core"].ready_wait == 90 and by["sonarr-anime"].ready_wait == 0
    fork = by["radarr-films"].env
    assert fork["RADARR__LOG__LEVEL"] == "info" and fork["RADARR__LOG__ROTATE"] == "5"
    assert fork["DOTNET_gcServer"] == "0" and fork["DOTNET_GCgen0size"] == "0x400000"
    assert "DOTNET_SYSTEM_GLOBALIZATION_INVARIANT" not in fork  # Radarr crasht daarop
    assert by["sonarr-series"].health == "http://127.0.0.1:38989/ping"
    assert by["web"].health.endswith("/login") and by["encode"].health.endswith("/livez")
    assert by["encode"].busy_aware and by["encode"].probe_timeout >= 15
    # stopvolgorde: web → forks → encoder → recovery → core → PostgreSQL (fast shutdown)
    assert by["web"].stop_rank < by["sonarr-series"].stop_rank < by["encode"].stop_rank \
        < by["recovery"].stop_rank < by["core"].stop_rank < by["postgres"].stop_rank
    assert by["postgres"].stop_signal == signal.SIGINT
    assert {s.stop_signal for s in specs if s.name != "postgres"} == {signal.SIGTERM}


def test_hung_service_is_restarted_and_state_written(tmp_path):
    hung = aio.Spec("encode", [sys.executable, "-c", "import time; time.sleep(60)"],
                    {"PATH": os.environ["PATH"]}, health="http://127.0.0.1:9/health",
                    grace=0)
    ok = aio.Spec("web", [sys.executable, "-c", "import time; time.sleep(60)"],
                  {"PATH": os.environ["PATH"]})
    state = tmp_path / "supervisor.json"
    health = tmp_path / "health"
    sup = aio.Supervisor([hung, ok], None, None, state_path=state, health_path=health,
                         max_fails=2)
    sup.start(hung)
    sup.start(ok)
    proc = hung.proc
    assert sup.check_health() == [] and hung.fails == 1
    sup.write_state()
    import json as _json
    snap = _json.loads(state.read_text())
    assert snap["services"]["encode"]["state"] == "unresponsive"
    assert health.read_text().startswith("ok")  # core/web gezond
    assert sup.check_health() == ["encode"]
    assert proc.poll() is not None and hung.hang_restarts == 1
    sup.stop(budget=2)
    assert ok.proc.poll() is not None


def test_core_krijgt_geduld_bij_het_opstarten_maar_niet_daarna(tmp_path, monkeypatch):
    """Verslag 2026-12-01: kill -9 tijdens opstartwerk. Tot het eerste goede antwoord (hooguit
    STARTUP_LIMIT) is de core 'starting'; daarna herstart een echte hang hem wel, met stackdump."""
    by = {s.name: s for s in aio.build_specs({"PATH": os.environ["PATH"]})}
    for name in ("core", "recovery"):
        assert by[name].startup_limit == aio.STARTUP_LIMIT >= 600 and by[name].stack_dump
    script = ("import faulthandler, signal, sys, time\n"
              "faulthandler.register(signal.SIGUSR1, all_threads=True)\n"
              "print('klaar', flush=True)\n"
              "def vastgelopen_in_de_lus():\n"
              "    time.sleep(60)\n"
              "vastgelopen_in_de_lus()\n")
    core = aio.Spec("core", [sys.executable, "-c", script], {"PATH": os.environ["PATH"]},
                    health="http://127.0.0.1:9/api/v1/health", grace=0, startup_limit=60,
                    stack_dump=True)
    sup = aio.Supervisor([core], None, None, max_fails=2)
    antwoord = [False]
    monkeypatch.setattr(sup, "probe", lambda url, timeout=5.0: antwoord[0])
    sup.start(core)
    try:
        deadline = time.monotonic() + 10
        while "klaar\n" not in core.recent:  # faulthandler staat (in de AIO: grace 90 s)
            assert time.monotonic() < deadline
            time.sleep(0.02)
        start = core.started_at
        for _ in range(5):  # traag opstartwerk: geen misser, geen kill
            assert sup.check_health(now=start + 30) == [] and core.fails == 0
        assert sup.snapshot(now=start + 30)["services"]["core"]["state"] == "starting"
        assert sup.snapshot(now=start + 30)["healthy"]
        antwoord[0] = True
        assert sup.check_health(now=start + 40) == [] and core.ready
        antwoord[0] = False  # daarna echt vast: wel herstarten, eerst een stackdump
        proc = core.proc
        assert sup.check_health(now=start + 70) == [] and core.fails == 1
        deadline = time.monotonic() + 10
        while not any("vastgelopen_in_de_lus" in r for r in core.recent):
            assert time.monotonic() < deadline, list(core.recent)
            time.sleep(0.05)
        assert sup.check_health(now=start + 100) == ["core"]
        assert proc.poll() is not None
    finally:
        sup.stop(budget=2)


def test_opstartgeduld_houdt_op_na_de_limiet(tmp_path, monkeypatch):
    core = aio.Spec("core", [sys.executable, "-c", "import time; time.sleep(60)"],
                    {"PATH": os.environ["PATH"]}, health="http://127.0.0.1:9/api/v1/health",
                    grace=0, startup_limit=60)
    sup = aio.Supervisor([core], None, None, max_fails=2)
    monkeypatch.setattr(sup, "probe", lambda url, timeout=5.0: False)
    sup.start(core)
    try:
        start = core.started_at
        assert sup.check_health(now=start + 59) == []
        assert sup.check_health(now=start + 61) == [] and core.fails == 1
        assert sup.check_health(now=start + 91) == ["core"]
    finally:
        sup.stop(budget=2)


def test_successful_health_probes_are_not_logged():
    assert aio.quiet_line('INFO:     127.0.0.1:5 - "GET /api/v1/health HTTP/1.1" 200 OK')
    assert aio.quiet_line('127.0.0.1 - "GET /ping HTTP/1.1" 200')
    assert not aio.quiet_line('INFO: 127.0.0.1:5 - "GET /api/v1/health HTTP/1.1" 503 Error')
    assert not aio.quiet_line('INFO: 127.0.0.1:5 - "POST /api/v1/jobs HTTP/1.1" 200 OK')


def test_bewaker_wordt_ongezond_bij_schemawijziging_tijdens_bedrijf(tmp_path):
    import json
    import urllib.error
    from io import BytesIO
    from unittest.mock import Mock, patch

    specs = aio.build_specs(_env(tmp_path))
    for spec in specs:
        spec.proc = Mock()
        spec.proc.poll.return_value = None
        spec.proc.pid = 123
    state = tmp_path / "supervisor.json"
    state.write_text("voor de schemaverandering")
    health = tmp_path / "health"
    sup = aio.Supervisor(specs, None, None, state_path=state, health_path=health)
    body = json.dumps({"reason_code": "schema_nieuwer"}).encode()
    with patch("urllib.request.urlopen", side_effect=urllib.error.HTTPError(
        specs[-1].health, 503, "herstelweergave", {}, BytesIO(body),
    )), patch.object(sup, "_stop_writers") as stop:
        sup.write_state()
    assert sup.schema_recovery
    assert {s.name for s in sup.specs} == {"postgres", "core", "web", "hookguard"}
    assert stop.call_count == 1 and len(stop.call_args.args[0]) == len(specs) - 4
    assert state.read_text() == "voor de schemaverandering"
    assert health.read_text() == "fail schema_nieuwer\n"


def test_dri_groepen_van_gpu_nodes(tmp_path):
    """/dev/dri-groepen (render/video) gaan mee naar de encoder; root nooit; geen GPU = leeg."""
    import os

    from mediaguard.aio import _dri_groups

    assert _dri_groups(tmp_path / "geen-dri") == []
    dri = tmp_path / "dri"
    dri.mkdir()
    (dri / "card0").write_bytes(b"")
    (dri / "renderD128").write_bytes(b"")
    if os.geteuid() == 0:
        os.chown(dri / "card0", 0, 44)
        os.chown(dri / "renderD128", 0, 105)
        assert _dri_groups(dri) == [44, 105]
        os.chown(dri / "card0", 0, 0)
        assert _dri_groups(dri) == [105]
    else:
        assert _dri_groups(dri) == sorted({os.getgid()} - {0})


def test_busy_encoder_is_not_restarted_while_children_compute(tmp_path):
    """N1: traag HTTP-antwoord onder volle belasting is geen hang zolang ffmpeg rekent."""
    busy = aio.Spec(
        "encode",
        [sys.executable, "-c",
         "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',"
         "'while True: pass']); time.sleep(60)"],
        {"PATH": os.environ["PATH"]}, health="http://127.0.0.1:9/livez", grace=0,
        busy_aware=True, max_fails=1, probe_timeout=0.2)
    sup = aio.Supervisor([busy], None, None, max_fails=1)
    sup.start(busy)
    import time as _t
    _t.sleep(0.5)
    sup._busy(busy)  # eerste meting = nulpunt
    _t.sleep(0.5)
    assert sup.check_health() == [] and busy.fails == 0 and busy.busy_skips == 1
    sup.stop(budget=2)


def test_descendant_cpu_ticks_reads_proc(tmp_path):
    root = tmp_path / "proc"
    for pid, ppid, ut, st in [(10, 1, 5, 5), (11, 10, 100, 20), (12, 11, 7, 3), (13, 1, 999, 0)]:
        (root / str(pid)).mkdir(parents=True)
        (root / str(pid) / "stat").write_text(
            f"{pid} (ffm peg) S {ppid} 0 0 0 0 0 0 0 0 0 {ut} {st} 0 0")
    assert aio.Supervisor.descendant_cpu_ticks(10, root) == 130


def test_forks_reach_core_through_the_hook_guard(tmp_path):
    """Item 32: de forks praten met de hookwacht, die de noodstop vasthoudt als core
    herstart; de wachter krijgt het noodstopbestand en de database van core."""
    by = {s.name: s for s in aio.build_specs(_env(tmp_path, MG_HOOK_TIMEOUT_MS="4000"))}
    guard = by["hookguard"]
    assert guard.argv[-2:] == ["-m", "mediaguard.hookguard"]
    assert guard.env["MG_HOOKGUARD_CORE"] == "127.0.0.1:38100"
    assert guard.env["MG_HOOKGUARD_FLAG"] == str(tmp_path / "config/core/hookguard/noodstop.json")
    assert guard.env["MG_HOOKGUARD_FLAG"] == by["core"].env["MG_HOOKGUARD_FLAG"]
    assert guard.env["MG_HOOKGUARD_DB"] == str(tmp_path / "config" / "core" / "mediaguard.db")
    assert guard.env["MG_HOOKGUARD_TIMEOUT_MS"] == "3500"  # korter dan de fork wacht
    assert guard.health == "http://127.0.0.1:38102/livez"
    for name in ("sonarr-series", "sonarr-anime", "radarr-films", "radarr-animefilms"):
        env = by[name].env
        assert env["MEDIAGUARD_URL"] == "http://127.0.0.1:38102"
        assert env["MEDIAGUARD_HOOK_TIMEOUT_MS"] == "4000"
        assert env["MEDIAGUARD_HOOK_FAIL_POLICY"] == "open"  # trage core blokkeert niets
        # forks stoppen vóór de wachter
        assert by[name].stop_rank < guard.stop_rank


def test_web_runs_as_own_user_without_secrets(tmp_path):
    """Item 33: de web-server (via de tunnel bereikbaar) draait als eigen gebruiker zonder
    de groepen van de app, en krijgt geen sleutels of het encoder-adres mee."""
    by = {s.name: s for s in aio.build_specs(_env(tmp_path))}
    web = by["web"]
    assert web.user == (65534, 65534)
    assert by["core"].user is None and by["sonarr-series"].user is None
    assert not any(k in web.env for k in ("MG_INTERNAL_TOKEN", "MG_INTERNAL_TOKEN_FILE",
                                          "MG_SECRETS_DIR", "MG_ENCODER_URL"))
    custom = {s.name: s for s in aio.build_specs(_env(tmp_path, MG_WEB_UID="1234"))}
    assert custom["web"].user == (1234, 1234)


def test_private_appdata_dirs_closed_for_other_users(tmp_path):
    """Item 33: een oudere installatie kan /config/core of een fork-map nog voor iedereen open
    hebben staan; de web-server (eigen gebruiker) mag daar niet in. Alleen de 'overige'
    rechten verdwijnen, alleen bij mappen van de app-gebruiker; media blijven ongemoeid."""
    import os
    import stat

    config = tmp_path / "config"
    for name in ("core", "secrets", "sonarr-series", "logs", "andere-app"):
        (config / name).mkdir(parents=True)
        (config / name).chmod(0o777)
    (config / "encode").mkdir()
    (config / "encode").chmod(0o750)
    me = os.getuid()
    # andere eigenaar (bv. root-map die de app via 'overige' rechten gebruikt): niets wijzigen
    assert aio.close_private_dirs(config, me + 1) == []
    assert stat.S_IMODE((config / "core").stat().st_mode) == 0o777
    closed = aio.close_private_dirs(config, me)
    assert sorted(closed) == ["core", "logs", "secrets", "sonarr-series"]
    for name in closed:
        assert stat.S_IMODE((config / name).stat().st_mode) == 0o770
    assert stat.S_IMODE((config / "encode").stat().st_mode) == 0o750
    assert stat.S_IMODE((config / "andere-app").stat().st_mode) == 0o777
    assert aio.close_private_dirs(config, me) == []  # idempotent


def test_stop_budget_follows_documented_grace_period(tmp_path):
    """MG-143: standaard de Docker/TrueNAS-stoptijd van 10 s (een Custom App kan die niet
    verlengen); met stop_grace_period + MG_STOP_TIMEOUT meer tijd (verbeterpunt 30)."""
    assert aio.stop_budget({}) == 9.0
    assert aio.stop_budget({"MG_STOP_TIMEOUT": "60"}) == 55.0
    assert aio.stop_budget({"MG_STOP_TIMEOUT": "120"}) == 115.0
    assert aio.stop_budget({"MG_STOP_TIMEOUT": "3"}) == 5.0  # nooit nul
    assert aio.Supervisor([], None, None).stop_budget == 9.0
    specs = {s.name: s for s in aio.build_specs(_env(tmp_path))}
    # zelfde map als CONFIG_ROOT van de encoder: daar zoekt hij het bestand
    assert specs["encode"].planned_stop_marker == str(
        Path(specs["encode"].env["CONFIG_ROOT"]) / "geplande-stop")
    assert specs["core"].planned_stop_marker is None


def test_planned_stop_is_announced_before_sigterm_and_gets_time(tmp_path):
    """De encoder ziet bij SIGTERM al dat het een geplande stop is (geen herstartlus) en
    krijgt de tijd om af te ronden in plaats van na ±2 s gekild te worden."""
    marker = tmp_path / "encode" / "geplande-stop"
    seen = tmp_path / "seen"
    script = (
        "import pathlib,signal,sys,time\n"
        f"m=pathlib.Path({str(marker)!r}); s=pathlib.Path({str(seen)!r})\n"
        "def h(*_):\n"
        "    s.write_text('ja' if m.exists() else 'nee')\n"
        "    time.sleep(2.5)\n"  # netjes afronden kost even tijd
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, h)\n"
        "time.sleep(60)\n")
    spec = aio.Spec("encode", [sys.executable, "-c", script], {"PATH": os.environ["PATH"]},
                    planned_stop_marker=str(marker))
    sup = aio.Supervisor([spec], None, None, stop_budget=10)
    sup.start(spec)
    time.sleep(0.5)
    proc = spec.proc
    sup.stop()
    assert seen.read_text() == "ja"
    assert proc is not None and proc.returncode == 0  # zelf gestopt, niet gekild


def test_hang_restart_is_not_announced_as_planned(tmp_path):
    marker = tmp_path / "encode" / "geplande-stop"
    hung = aio.Spec("encode", [sys.executable, "-c", "import time; time.sleep(60)"],
                    {"PATH": os.environ["PATH"]}, health="http://127.0.0.1:9/livez", grace=0,
                    planned_stop_marker=str(marker))
    sup = aio.Supervisor([hung], None, None, max_fails=1)
    sup.start(hung)
    assert sup.check_health() == ["encode"]
    assert not marker.exists()  # vastgelopen ≠ gepland: telt wel voor de herstartlus
    sup.stop(budget=2)


def test_encoder_keeps_the_whole_budget_when_core_stops_fast(tmp_path):
    """Core (laatste in de stopvolgorde) is meteen weg; de encoder die nog jobs terugzet,
    mag tot het einde van het budget doorgaan en wordt niet direct daarna gekild."""
    done = tmp_path / "klaar"
    slow = (
        "import pathlib,signal,sys,time\n"
        f"d=pathlib.Path({str(done)!r})\n"
        "def h(*_):\n"
        "    time.sleep(4.5)\n"  # langer dan zijn 'beurt' (budget/2 = 3 s)
        "    d.write_text('ja')\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, h)\n"
        "time.sleep(60)\n")
    env = {"PATH": os.environ["PATH"]}
    encode = aio.Spec("encode", [sys.executable, "-c", slow], env, stop_rank=6)
    core = aio.Spec("core", [sys.executable, "-c", "import time; time.sleep(60)"], env,
                    stop_rank=9)
    web = aio.Spec("web", [sys.executable, "-c", "import time; time.sleep(60)"], env,
                   stop_rank=1)
    sup = aio.Supervisor([web, encode, core], None, None, stop_budget=6)
    for spec in (web, encode, core):
        sup.start(spec)
    time.sleep(0.5)
    proc = encode.proc
    sup.stop()
    assert done.read_text() == "ja"
    assert proc is not None and proc.returncode == 0


def test_core_and_recovery_get_sigterm_early_even_while_encoder_finishes(tmp_path,
                                                                        monkeypatch):
    """Zonder ingestelde Stop Grace Period killt Docker na 10 s. Core en recovery moeten dan
    al SIGTERM hebben gehad (netjes afsluiten), ook als de encoder nog afrondt; de encoder
    houdt daarna de rest van het budget (hier verkleind: 1 s i.p.v. 6 s)."""
    monkeypatch.setattr(aio, "LATE_SIGTERM_AT", 1.0)
    monkeypatch.setattr(aio, "FAST_STOP_WAIT", 0.5)
    stamp = tmp_path / "core-sigterm"
    done = tmp_path / "encoder-klaar"
    core_script = (
        "import pathlib,signal,sys,time\n"
        f"p=pathlib.Path({str(stamp)!r})\n"
        "def h(*_):\n"
        "    p.write_text(repr(time.monotonic()))\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, h)\n"
        "time.sleep(60)\n")
    enc_script = (
        "import pathlib,signal,sys,time\n"
        f"d=pathlib.Path({str(done)!r})\n"
        "def h(*_):\n"
        "    time.sleep(3)\n"
        "    d.write_text('ja')\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, h)\n"
        "time.sleep(60)\n")
    env = {"PATH": os.environ["PATH"]}
    web = aio.Spec("web", [sys.executable, "-c", "import time; time.sleep(60)"], env,
                   stop_rank=1)
    encode = aio.Spec("encode", [sys.executable, "-c", enc_script], env, stop_rank=6,
                      slow_stop=True)
    recovery = aio.Spec("recovery", [sys.executable, "-c", "import time; time.sleep(60)"],
                        env, stop_rank=8)
    core = aio.Spec("core", [sys.executable, "-c", core_script], env, stop_rank=9)
    sup = aio.Supervisor([web, encode, recovery, core], None, None, stop_budget=20)
    for spec in (web, encode, recovery, core):
        sup.start(spec)
    time.sleep(0.5)
    enc_proc = encode.proc
    began = time.monotonic()
    sup.stop()
    assert float(stamp.read_text()) - began < 1.0 + 0.5 + 0.5  # niet pas na de encoder
    assert done.read_text() == "ja"  # de encoder rondde daarna nog netjes af
    assert enc_proc is not None and enc_proc.returncode == 0
    specs = {s.name: s for s in aio.build_specs(_env(tmp_path))}
    assert [n for n, s in specs.items() if s.slow_stop] == ["encode"]


def test_web_launcher_controls_only_its_own_service_and_can_restart(tmp_path):
    folder = str(Path(aio.__file__).resolve().parents[1])
    launcher = aio.WebLauncher([sys.executable, "-c", "import time; time.sleep(60)"],
                               {"PYTHONPATH": folder, "PYTHONDONTWRITEBYTECODE": "1"},
                               str(tmp_path), lambda: None)
    try:
        first = launcher.start()
        assert first.poll() is None
        with pytest.raises(OSError):
            launcher.request("signal 1 15")
        with pytest.raises(OSError):
            launcher.start()
        first.signal_group(signal.SIGTERM)
        assert first.wait(3) == -signal.SIGTERM
        second = launcher.start()
        assert second.pid != first.pid
        with pytest.raises(OSError):
            first.signal_group(signal.SIGTERM)
        assert second.poll() is None
    finally:
        launcher.close()
    assert launcher.worker.returncode == 0


def test_healthcheck_combines_recent_status_and_readiness(tmp_path, monkeypatch):
    from mediaguard import aio_healthcheck

    status = tmp_path / "health"
    monkeypatch.setenv("MG_AIO_HEALTH_FILE", str(status))
    monkeypatch.setattr(aio_healthcheck, "lower_privileges", lambda: None)
    probes = []
    monkeypatch.setattr(aio_healthcheck, "ready", lambda: probes.append(True) or True)

    assert aio_healthcheck.main([]) == 1
    status.write_text("fail web\n")
    assert aio_healthcheck.main([]) == 1
    status.write_text("ok\n")
    old = time.time() - 90
    os.utime(status, (old, old))
    assert aio_healthcheck.main([]) == 1
    assert probes == []

    status.write_text("ok\n")
    assert aio_healthcheck.main([]) == 0
    assert probes == [True]
    monkeypatch.setattr(aio_healthcheck, "ready", lambda: False)
    assert aio_healthcheck.main([]) == 1


def test_healthcheck_refuses_to_check_if_privilege_drop_fails(monkeypatch, capsys):
    from mediaguard import aio_healthcheck

    def fail():
        raise PermissionError("rechtenwissel geweigerd")

    def unexpected():
        pytest.fail("healthcheck controleerde de status vóór de rechtenwissel")

    monkeypatch.setattr(aio_healthcheck, "lower_privileges", fail)
    monkeypatch.setattr(aio_healthcheck, "recent_ok", unexpected)
    assert aio_healthcheck.main([]) == aio_healthcheck.main(["--controle"]) == 1
    assert "rechtenwissel geweigerd" in capsys.readouterr().err


def test_dienstprocessen_krijgen_geen_toegang_tot_kerngeheimen(tmp_path):
    env = _env(tmp_path)
    config = Path(env["MG_AIO_CONFIG"])
    private = config / "secrets" / "core"
    private.mkdir(parents=True)
    # Een leesbare proeftekst maakt de procesgrens onafhankelijk van uid en bestandsmodus.
    marker = private / "toegangsproef"
    marker.write_text("proef")
    shared = config / "secrets" / "internal"
    shared.mkdir()
    (shared / "toegangsproef").write_text("proef")
    script = """
from pathlib import Path
import sys

marker, gedeeld, proefmap = map(Path, sys.argv[1:4])
if sys.argv[4] == "encode":  # alleen de encoder gebruikt de interne token
    assert gedeeld.read_text() == "proef"
else:
    try:
        gedeeld.open().close()
    except PermissionError:
        pass
    else:
        sys.exit(19)
try:
    marker.open().close()
except PermissionError:
    pass
else:
    sys.exit(17)
try:
    proefmap.mkdir()
except PermissionError:
    sys.exit(0)
sys.exit(18)
"""
    specs = aio.build_specs(env)
    supervisor = aio.Supervisor(specs, None, None, config_dir=config)
    codes = {}
    for spec in specs:
        if spec.name in {"core", "recovery"}:
            continue
        spec.argv = [sys.executable, "-I", "-c", script, str(marker), str(shared / marker.name),
                     str(private / spec.name), spec.name]
        spec.cwd = str(config)
        spec.before_start = None  # PostgreSQL: geen initdb in deze proef, alleen de afscherming
        (config / "core" / "postgres").mkdir(parents=True, exist_ok=True)
        supervisor.start(spec)
        assert spec.proc is not None
        codes[spec.name] = spec.proc.wait(timeout=10)
    assert codes and all(code == 0 for code in codes.values()), codes


def test_webbewaker_weigert_de_kerngeheimen_bij_rootstart(tmp_path, monkeypatch):
    web = tmp_path / "web"
    web.mkdir()
    env = _env(tmp_path, MG_HOST="localhost", MG_AIO_NODE=sys.executable,
               MG_AIO_WEB_DIR=str(web))
    config = Path(env["MG_AIO_CONFIG"])
    private = config / "secrets" / "core"
    private.mkdir(parents=True)
    (private / "toegangsproef").write_text("proef")
    (web / "server.mjs").write_text(
        "from pathlib import Path\n"
        "try: Path('../config/secrets/core/toegangsproef').open().close()\n"
        "except PermissionError: raise SystemExit(0)\n"
        "raise SystemExit(17)\n"
    )
    # Doorloop de rootstart tot de bewaker zijn vaste webcommando ontvangt. De
    # proef draait dat commando als de testgebruiker, met een gewoon leesbaar bestand.
    monkeypatch.setenv("MG_UID", str(os.getuid()))
    monkeypatch.setenv("MG_GID", str(os.getgid()))
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(signal, "signal", lambda *_: None)
    monkeypatch.setattr(aio, "_dri_groups", lambda: [])
    monkeypatch.setattr(aio, "prepare_start", lambda *_: [])
    monkeypatch.setattr(aio, "prepare_runtime", lambda *args, **kwargs: None)
    codes = []

    def probeer_web(argv, env, cwd, _demote):
        codes.append(subprocess.run(argv, env=env, cwd=cwd, timeout=10, check=False).returncode)
        raise OSError("einde van de lokale startproef")

    monkeypatch.setattr(aio, "WebLauncher", probeer_web)
    assert aio._run(env, config) == 1
    assert codes == [0]


def test_forks_stoppen_bij_schemaherstel_netjes_en_pas_daarna_hard(tmp_path):
    """Onderzoek Sonarr (HERSTEL3): SIGKILL zonder wachttijd liet de fork-database half
    achter. Eerst SIGTERM (de fork sluit zijn database), pas na de wachttijd SIGKILL."""
    netjes = tmp_path / "netjes"
    code = ("import signal,sys,time\n"
            "def stop(*_):\n    open(sys.argv[1], 'w').write('dicht'); sys.exit(0)\n"
            "signal.signal(signal.SIGTERM, stop)\nprint('ok', flush=True)\ntime.sleep(60)\n")
    koppig = "import signal,time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n" \
             "print('ok', flush=True)\ntime.sleep(60)\n"
    procs = [subprocess.Popen([sys.executable, "-c", c, str(netjes)], stdout=subprocess.PIPE,
                      start_new_session=True) for c in (code, koppig)]
    for proc in procs:
        assert proc.stdout.readline() == b"ok\n"
    started = time.monotonic()
    aio.Supervisor._stop_writers(procs, grace=1.0)
    for proc in procs:
        proc.wait(5)
        proc.stdout.close()
    assert netjes.read_text() == "dicht" and procs[0].returncode == 0
    assert procs[1].returncode == -signal.SIGKILL
    assert time.monotonic() - started < 5


@pytest.mark.parametrize("herstel", [False, True])
def test_vroege_supervisor_op_pg_schrijft_pas_na_de_schemabeslissing(
        tmp_path, monkeypatch, herstel):
    """MG-140 PG → PG: een te nieuw schema blijkt pas na de start van PostgreSQL. In
    herstelmodus blijft /config/logs/supervisor.log onaangeroerd; anders volgen de regels."""
    from mediaguard import schema

    env = _env(tmp_path)
    config = Path(env["MG_AIO_CONFIG"])
    (config / "core").mkdir(parents=True)
    (config / "logs").mkdir()
    schema.pg_status_files(config / "core")[0].write_text("{}")
    log = config / "logs" / "supervisor.log"

    def tot_gezond(_env, _config, _stop, _show, early, **_k):  # type: ignore[no-untyped-def]
        early.log("PostgreSQL gestart")
        assert not log.exists()
        return SimpleNamespace()

    def na(env_, *_a, **_k):  # type: ignore[no-untyped-def]
        if herstel:
            env_[schema.AIO_RECOVERY_ENV] = "1"
        return 0
    monkeypatch.setattr(aio, "postgres_tot_gezond", tot_gezond)
    monkeypatch.setattr(aio, "pg_fase", lambda *_a, **_k: None)
    monkeypatch.setattr(aio, "_run_after_postgres", na)
    monkeypatch.setattr(aio, "ready", lambda _env: True)
    monkeypatch.setattr(aio.subprocess, "run", Mock(return_value=SimpleNamespace(returncode=0)))
    assert aio._run_services(env, config, aio.threading.Event(), tmp_path / "web.json", None,
                             []) == 0
    assert log.exists() is not herstel
    if not herstel:
        assert "PostgreSQL gestart" in log.read_text()


@pytest.mark.parametrize("herstel", ["1", "pg"])
def test_te_nieuw_sqlite_schema_start_geen_postgresql_en_biedt_geen_weggooien(
        tmp_path, monkeypatch, herstel):
    """S7d: herstelmodus "1" (te nieuw SQLite-schema vóór de omzetting): geen PostgreSQL-start,
    dus geen 'wachtwoordbestand … ontbreekt' en geen keuze 'cluster-weggooien' op de
    probleempagina; de diensten starten met de schemamelding. "pg" start PostgreSQL wel."""
    from mediaguard import schema

    env = _env(tmp_path, **{schema.AIO_RECOVERY_ENV: herstel})
    config = Path(env["MG_AIO_CONFIG"])
    getoond: list[str] = []
    tot_gezond = Mock(side_effect=lambda *_a, **_k: _a[3](
        "PostgreSQL: wachtwoordbestand ontbreekt; kies 'cluster-weggooien'"))
    na = Mock(return_value=0)
    monkeypatch.setattr(aio, "postgres_tot_gezond", tot_gezond)
    monkeypatch.setattr(aio, "_run_after_postgres", na)
    monkeypatch.setattr(aio, "problem_page", lambda regels: getoond.extend(regels) or b"")
    monkeypatch.setattr(aio, "_ProblemServer",
                        lambda _port, **_k: SimpleNamespace(close=Mock(), bereid_voor=Mock()))
    monkeypatch.setattr(aio.subprocess, "run", Mock(return_value=SimpleNamespace(returncode=0)))

    code = aio._run_services(env, config, aio.threading.Event(), tmp_path / "web.json", None,
                             [schema.MESSAGE])
    assert code == 0
    if herstel == "1":
        tot_gezond.assert_not_called()
        assert na.call_args.args[-1] is None  # geen PostgreSQL-dienst
        assert not any("cluster-weggooien" in r or "wachtwoordbestand" in r for r in getoond)
    else:
        tot_gezond.assert_called_once()

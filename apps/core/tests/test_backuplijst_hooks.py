"""Hotfix 1.3.3: de back-uplijst wacht nooit op een hersteltest, en een pre-import-hook met
een trage of afgebroken verbinding blokkeert niets (verslag 2026-11-30)."""

from __future__ import annotations

import asyncio
import json
import threading
import time

import httpx
import pytest

from mediaguard import hookguard
from mediaguard.maintenance import api as maint
from mediaguard.maintenance import preupdate

GIB = 1 << 30


def _wacht_op(client, naam: str, seconden: float = 120) -> dict:
    eind = time.monotonic() + seconden
    while True:
        rij = next(r for r in client.get("/api/v1/backups").json() if r["name"] == naam)
        if rij["verification"] != "bezig" or time.monotonic() > eind:
            return rij
        time.sleep(0.2)


@pytest.mark.sqlite_motor("back-up met backup_to (PG: S7a)")
def test_lijst_van_1gb_backup_antwoordt_direct_en_controleert_op_de_achtergrond(client, ctx):
    """Een echte back-up krijgt op de achtergrond status ok. Daarna groeit hij tot 1 GiB (ijl
    bestand, schrijft niets naar schijf): de lijst antwoordt binnen 1 s met metadata zonder het
    bestand te lezen, en de nieuwe controle loopt apart (en faalt hier: andere sha256)."""
    meta = client.post("/api/v1/backups").json()
    assert _wacht_op(client, meta["file"])["verification"] == "ok"

    db = ctx.settings.backup_dir / meta["file"]
    with db.open("r+b") as f:
        f.truncate(GIB + (1 << 20))
    poort = threading.Event()
    gelezen = []
    echte = maint.verified

    def trage_controle(pad, row=None):  # de hersteltest wacht tot de poort opengaat
        gelezen.append(threading.current_thread().name)
        poort.wait(60)
        return echte(pad, row)

    maint.verified, oud = trage_controle, maint.verified
    try:
        start = time.monotonic()
        rij = next(r for r in client.get("/api/v1/backups").json() if r["name"] == meta["file"])
        assert time.monotonic() - start < 1.0
        assert rij["verification"] == "bezig" and rij["verified"] is None
        assert "achtergrond" in rij["verified_nl"]
        start = time.monotonic()
        client.get("/api/v1/backups")  # tweede opvraag start geen tweede controle
        assert time.monotonic() - start < 1.0
        eind = time.monotonic() + 10
        while not gelezen and time.monotonic() < eind:  # de achtergrondthread is begonnen
            time.sleep(0.05)
    finally:
        poort.set()
        maint.verified = oud
    rij = _wacht_op(client, meta["file"])
    assert rij["verification"] == "mislukt" and rij["verified"] is False
    assert gelezen == ["backup-hersteltest"]
    assert db.stat().st_blocks * 512 < 64 << 20  # echt ijl gebleven


@pytest.mark.sqlite_motor("herstelset kopieert het SQLite-bestand (PG: S7a/S7b)")
def test_lijst_met_1gb_herstelset_hasht_niet_in_het_verzoek(client, ctx, monkeypatch):
    """Herstelset van vóór een update (1 GiB, ijl bestand): geen proefherstel in de lijst."""
    made = preupdate.make_set(ctx.settings.backup_dir / preupdate.FOLDER, ctx.db.path,
                              encode_dir=None, to_version="9.9.9")
    with (made / "mediaguard.db").open("r+b") as f:
        f.truncate(GIB)  # kapot gemaakt: de controle moet dit straks melden
    aanroepen = []
    echte = preupdate.trial_set

    def tel(core, path):
        aanroepen.append(threading.current_thread().name)
        return echte(core, path)

    monkeypatch.setattr(preupdate, "trial_set", tel)
    start = time.monotonic()
    rij = next(r for r in client.get("/api/v1/backups").json() if r["name"] == made.name)
    assert time.monotonic() - start < 1.0
    assert rij["verification"] in {"bezig", "mislukt"}
    rij = _wacht_op(client, made.name)
    assert rij["verification"] == "mislukt" and rij["verified"] is False
    assert aanroepen == ["backup-hersteltest"]


def _scope(path: str = "/api/v1/hooks/pre-import") -> dict:
    return {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "method": "POST", "scheme": "http", "path": path, "raw_path": path.encode(),
            "query_string": b"", "root_path": "", "server": ("127.0.0.1", 38100),
            "client": ("127.0.0.1", 50000),
            "headers": [(b"content-type", b"application/json"),
                        (b"x-mediaguard-token", b"test-internal-token")]}


def test_pre_import_met_afgebroken_verbinding_wordt_netjes_afgehandeld(app, caplog):
    """ClientDisconnect bij request.body(): geen traceback, geen beslissing, een korte regel."""
    verzonden = []

    async def receive():
        return {"type": "http.disconnect"}

    async def send(bericht):
        verzonden.append(bericht)

    async def run():
        async with app.router.lifespan_context(app):
            await app(_scope(), receive, send)

    asyncio.run(run())
    start = next(b for b in verzonden if b["type"] == "http.response.start")
    assert start["status"] == 400
    assert "verbrak de verbinding" in caplog.text
    assert "Traceback" not in caplog.text
    assert app.state.ctx.db.fetch_one("SELECT COUNT(*) AS n FROM hook_decisions")["n"] == 0


@pytest.mark.parametrize(("pauze", "uitstel"), [(0.05, False), (0.3, False), (0.8, True)])
def test_pre_import_met_trage_body(app, pauze, uitstel):
    """De body komt in 3 brokken met pauzes binnen. Binnen de termijn beslist de hook; een
    body die langer duurt dan de termijn geeft op tijd een uitstel (1.3.6: pre-import nooit
    503, verslag 2026-12-02; de import wacht een ronde, niets gaat zonder beslissing door)."""
    body = json.dumps({"instance_id": "sonarr-series", "event_type": "pre_import",
                       "release_title": "Serie.S01E01.1080p.WEB-DL-GRP"}).encode()
    brokken = [body[:10], body[10:30], body[30:]]
    verzonden = []

    async def receive():
        if not brokken:
            await asyncio.sleep(60)
            return {"type": "http.disconnect"}
        await asyncio.sleep(pauze)
        deel = brokken.pop(0)
        return {"type": "http.request", "body": deel, "more_body": bool(brokken)}

    async def send(bericht):
        verzonden.append(bericht)

    async def run():
        async with app.router.lifespan_context(app):
            await asyncio.wait_for(app(_scope(), receive, send), 30)

    begin = time.monotonic()
    asyncio.run(run())
    start = next(b for b in verzonden if b["type"] == "http.response.start")
    assert start["status"] == 200
    antwoord = json.loads(b"".join(b.get("body", b"") for b in verzonden
                                   if b["type"] == "http.response.body"))
    assert antwoord["decision"] in {"accept", "reject", "defer"}
    if uitstel:
        assert antwoord["reason_code"] == "MEDIAGUARD_BUSY"
        assert time.monotonic() - begin < 2.5 + 1


def test_hookwacht_overleeft_een_fork_die_niet_wacht(capsys):
    """Core te traag → de fork (timeout) is weg vóór het antwoord: geen BrokenPipe-traceback,
    en de wachter blijft daarna gewoon antwoorden."""
    import http.server

    class TrageCore(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers["Content-Length"]))
            time.sleep(1.0)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *_a):
            return

    core = http.server.ThreadingHTTPServer(("127.0.0.1", 0), TrageCore)
    threading.Thread(target=core.serve_forever, daemon=True).start()
    guard = hookguard.serve({"MG_HOOKGUARD_PORT": "0",
                             "MG_HOOKGUARD_CORE": f"127.0.0.1:{core.server_address[1]}",
                             "MG_HOOKGUARD_TIMEOUT_MS": "3000"})
    threading.Thread(target=guard.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{guard.server_address[1]}/api/v1/hooks/pre-import"
    try:
        with pytest.raises(httpx.TimeoutException):
            httpx.post(url, json={"instance_id": "x"}, timeout=0.2)
        time.sleep(1.5)  # de wachter schrijft nu naar een gesloten verbinding
        assert httpx.get(url.replace("/api/v1/hooks/pre-import", "/livez")).status_code == 200
    finally:
        guard.shutdown()
        core.shutdown()
    fouten = capsys.readouterr().err
    assert "Traceback" not in fouten and "BrokenPipeError" not in fouten


# ── timing: de hook antwoordt binnen de hookwacht, ook als core bezet is ──────────────────
def test_hooktermijnen_passen_binnen_hookwacht_en_fork():
    """Fork 3000 ms → wachter 2500 ms (aio: MG_HOOK_TIMEOUT_MS − 500) → core ≤ 2000 ms."""
    from mediaguard.hooks import api as hooks_api

    wachter_ms = 3000 - 500
    assert wachter_ms - 500 >= (hooks_api.SCHEMA_BUDGET_S + hooks_api.HOOK_BUDGET_S) * 1000
    assert hookguard.DB_TIMEOUT * 3 * 1000 < 500  # terugval van de wachter binnen de marge


def _hook(app, *, voor=None) -> tuple[int, dict, float]:
    """Eén pre-import via ASGI; ``voor`` draait binnen de lifespan vóór het verzoek."""
    body = json.dumps({"instance_id": "sonarr-series", "event_type": "pre_import",
                       "release_title": "Serie.S01E01.1080p.WEB-DL-GRP"}).encode()
    berichten = [{"type": "http.request", "body": body, "more_body": False}]
    verzonden = []

    async def receive():
        if berichten:
            return berichten.pop(0)
        await asyncio.sleep(60)
        return {"type": "http.disconnect"}

    async def send(bericht):
        verzonden.append(bericht)

    async def run():
        async with app.router.lifespan_context(app):
            opruimen = await voor() if voor else None
            try:
                start = time.monotonic()
                await asyncio.wait_for(app(_scope(), receive, send), 30)
                return time.monotonic() - start
            finally:
                if opruimen:
                    await opruimen()

    duur = asyncio.run(run())
    status = next(b for b in verzonden if b["type"] == "http.response.start")["status"]
    inhoud = json.loads(b"".join(b.get("body", b"") for b in verzonden
                                 if b["type"] == "http.response.body"))
    return status, inhoud, duur


def test_pre_import_antwoordt_ook_als_de_api_threadpool_vol_zit(app):
    """Alle plaatsen van de gewone threadpool bezet (zoals door hangende /backups in 1.3.2):
    de hook beslist toch, ruim binnen de 2,5 s van de hookwacht."""
    import anyio.to_thread

    async def vul():
        limiter = anyio.to_thread.current_default_thread_limiter()
        oud, limiter.total_tokens = limiter.total_tokens, 1
        bezet = threading.Event()
        taak = asyncio.ensure_future(anyio.to_thread.run_sync(bezet.wait, 60))
        await asyncio.sleep(0.1)

        async def opruimen():
            bezet.set()
            await taak
            limiter.total_tokens = oud
        return opruimen

    status, inhoud, duur = _hook(app, voor=vul)
    assert status == 200 and inhoud["decision"] in {"accept", "reject", "defer"}
    assert duur < 2.0


def test_trage_beslissing_geeft_op_tijd_uitstel(app, monkeypatch):
    """Vlak na de start of bij een bezette database: binnen de termijn een uitstel (200,
    defer) in plaats van 503 (1.3.6, verslag 2026-12-02: pre-import nooit 503)."""
    from mediaguard.hooks import service

    monkeypatch.setattr(service, "pre_import", lambda *_a: time.sleep(4) or {})
    status, inhoud, duur = _hook(app)
    assert status == 200 and inhoud["decision"] == "defer"
    assert inhoud["reason_code"] == "MEDIAGUARD_BUSY"
    assert duur < 2.0


def test_trage_schemacontrole_geeft_op_tijd_uitstel(app, monkeypatch):
    db = app.state.ctx.db
    echte = db.check_schema
    traag = {"aan": False}

    def check():
        if traag["aan"]:
            time.sleep(3)
        return echte()

    async def zet_aan():
        traag["aan"] = True

        async def uit():
            traag["aan"] = False
        return uit

    monkeypatch.setattr(db, "check_schema", check)
    status, inhoud, duur = _hook(app, voor=zet_aan)
    assert status == 200 and inhoud["decision"] == "defer"
    assert duur < 2.0

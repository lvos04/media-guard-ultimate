"""Hotfix 1.3.3: de back-uplijst wacht nooit op een hersteltest, en een pre-import-hook met
een trage of afgebroken verbinding blokkeert niets (verslag 2026-11-30)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from contextlib import closing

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


def test_lijst_van_1gb_backup_antwoordt_direct_en_controleert_op_de_achtergrond(client, ctx):
    """Een echte back-up van ruim 1 GiB: de lijst antwoordt binnen 1 s met metadata; de
    hersteltest loopt apart en zijn uitkomst komt daarna in de lijst."""
    with closing(sqlite3.connect(ctx.db.path)) as live:
        live.execute("CREATE TABLE IF NOT EXISTS ballast(b BLOB)")
        live.executemany("INSERT INTO ballast VALUES (zeroblob(?))", [(GIB // 8,)] * 9)
        live.commit()
    meta = client.post("/api/v1/backups").json()
    assert meta["size"] > GIB

    poort = threading.Event()
    echte = maint.verified

    def trage_controle(db, row=None):  # de hersteltest duurt hier tot de poort opengaat
        poort.wait(60)
        return echte(db, row)

    maint.verified, oud = trage_controle, maint.verified
    try:
        start = time.monotonic()
        rij = next(r for r in client.get("/api/v1/backups").json() if r["name"] == meta["file"])
        assert time.monotonic() - start < 1.0
        assert rij["verification"] == "bezig" and rij["verified"] is None
        assert "achtergrond" in rij["verified_nl"] and rij["size"] == meta["size"]
        start = time.monotonic()
        client.get("/api/v1/backups")  # tweede opvraag start geen tweede controle
        assert time.monotonic() - start < 1.0
    finally:
        poort.set()
        maint.verified = oud
    rij = _wacht_op(client, meta["file"])
    assert rij["verification"] == "ok" and rij["verified"] is True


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
    with closing(sqlite3.connect(app.state.ctx.db.path)) as db:
        assert db.execute("SELECT COUNT(*) FROM hook_decisions").fetchone()[0] == 0


@pytest.mark.parametrize("pauze", [0.05, 0.5])
def test_pre_import_met_trage_body_beslist_gewoon(app, pauze):
    """De body komt in brokken met pauzes binnen; de hook wacht en beslist daarna."""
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

    asyncio.run(run())
    start = next(b for b in verzonden if b["type"] == "http.response.start")
    assert start["status"] == 200
    antwoord = json.loads(b"".join(b.get("body", b"") for b in verzonden
                                   if b["type"] == "http.response.body"))
    assert antwoord["decision"] in {"accept", "reject", "defer"}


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

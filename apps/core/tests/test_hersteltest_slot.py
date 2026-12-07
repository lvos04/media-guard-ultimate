"""MG-138: hersteltests, mapslot en Emby-overdracht (gebruikersrapport 2-3 december 2026).

A. Het openen van de back-uplijst startte na elke herstart opnieuw een proefherstel voor alle
   back-ups; die hielden schijf en database minutenlang bezig.
B. collect_handoffs schreef op de event loop van de kern (busy_timeout 30 s).
C. De nachtelijke back-up draaide de hersteltests van alle back-ups onder het exclusieve
   startslot: de AV1-engine kon /config/core 20 minuten niet openen.
"""

from __future__ import annotations

import asyncio
import ctypes
import fcntl
import json
import os
import platform
import sqlite3
import threading
import time
from contextlib import closing

import pytest

from mediaguard.db import utcnow
from mediaguard.maintenance import api as maint
from mediaguard.mediaserver import service as S

pytestmark = pytest.mark.sqlite_motor(
    "SQLite .db-hersteltestworker en BEGIN IMMEDIATE; PG in test_backup_pg/test_looplag_pg")

_IOPRIO_GET = {"x86_64": 252, "aarch64": 31}


def _wacht_op(client, naam: str, seconden: float = 120) -> dict:
    eind = time.monotonic() + seconden
    while True:
        rij = next(r for r in client.get("/api/v1/backups").json() if r["name"] == naam)
        if rij["verification"] != "bezig" or time.monotonic() > eind:
            return rij
        time.sleep(0.1)


def _tel_controles(monkeypatch, ctx) -> list[dict]:
    """Vervang ``verified`` door de echte controle met een meting per aanroep."""
    echte = maint.verified
    aanroepen: list[dict] = []

    def meet(pad, row=None):
        tid = threading.get_native_id()
        rij = {"naam": pad.name, "draad": threading.current_thread().name,
               "nice": os.getpriority(os.PRIO_PROCESS, tid)}
        nr = _IOPRIO_GET.get(platform.machine())
        if nr is not None:
            rij["ioprio"] = ctypes.CDLL(None, use_errno=True).syscall(nr, 1, tid)
        # het mapslot van de kern moet tijdens de hersteltest vrij zijn (C)
        fd = os.open(ctx.db.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            rij["mapslot_vrij"] = True
        except BlockingIOError:
            rij["mapslot_vrij"] = False
        finally:
            os.close(fd)
        aanroepen.append(rij)
        return echte(pad, row)

    monkeypatch.setattr(maint, "verified", meet)
    return aanroepen


def test_lijst_toont_bewaarde_uitkomst_na_herstart_zonder_nieuwe_hersteltest(
        client, ctx, monkeypatch):
    meta = client.post("/api/v1/backups").json()
    assert _wacht_op(client, meta["file"])["verification"] == "ok"
    ctx.services.pop(maint._CHECKS)  # herstart: het geheugen is leeg
    aanroepen = _tel_controles(monkeypatch, ctx)
    rij = next(r for r in client.get("/api/v1/backups").json() if r["name"] == meta["file"])
    assert rij["verification"] == "ok" and rij["verified"] is True
    time.sleep(0.3)
    assert aanroepen == []
    bewaard = json.loads((ctx.settings.backup_dir / maint.CHECKS_FILE).read_text())
    assert bewaard[meta["file"]]["ok"] is True


def test_hersteltest_een_per_keer_met_lage_voorrang_en_zonder_slot(client, ctx, monkeypatch):
    aanroepen = _tel_controles(monkeypatch, ctx)
    namen = []
    for _ in range(2):
        namen.append(client.post("/api/v1/backups").json()["file"])
        time.sleep(1.05)  # unieke tijdstempel
    for naam in namen:
        assert _wacht_op(client, naam)["verification"] == "ok"
    assert sorted(a["naam"] for a in aanroepen) == sorted(namen)
    for a in aanroepen:
        assert a["draad"] == "backup-hersteltest"
        assert a["nice"] == 19
        assert a.get("ioprio", (2 << 13) | 7) == (2 << 13) | 7
        assert a["mapslot_vrij"] is True
    # tweede opvraag: laatst bekende uitkomst, geen nieuwe test
    client.get("/api/v1/backups")
    time.sleep(0.3)
    assert len(aanroepen) == 2


def test_nieuwe_hersteltest_op_verzoek(client, ctx, monkeypatch):
    naam = client.post("/api/v1/backups").json()["file"]
    assert _wacht_op(client, naam)["verification"] == "ok"
    aanroepen = _tel_controles(monkeypatch, ctx)
    r = client.post(f"/api/v1/backups/{naam}/hersteltest")
    assert r.status_code == 200, r.text
    assert _wacht_op(client, naam)["verification"] == "ok"
    assert [a["naam"] for a in aanroepen] == [naam]
    assert ctx.db.fetch_dicts("SELECT target_id FROM audit_events WHERE action='backup.retest'"
                              ) == [{"target_id": naam}]
    assert client.post("/api/v1/backups/onzin.db/hersteltest").status_code == 422


def test_nachtelijke_backup_test_buiten_het_startslot_en_alleen_nieuwe(ctx, monkeypatch):
    folder = ctx.settings.backup_dir
    for stamp in ("20261101T041500Z", "20261102T041500Z"):
        meta = maint.create_backup(ctx, kind="manual")
        src = folder / meta["file"]
        dest = folder / f"mediaguard-auto-{stamp}.db"
        src.rename(dest)
        meta["file"] = dest.name
        dest.with_suffix(".json").write_text(json.dumps(meta))
        src.with_suffix(".json").unlink()
    aanroepen = _tel_controles(monkeypatch, ctx)
    eerste = maint.create_backup(ctx, kind="auto")["file"]
    assert len(aanroepen) == 3 and all(a["mapslot_vrij"] for a in aanroepen)
    assert all(a["draad"] == "backup-hersteltest" for a in aanroepen)
    time.sleep(1.05)  # unieke tijdstempel
    tweede = maint.create_backup(ctx, kind="auto")["file"]
    # de oudere back-ups hebben een bewaarde uitkomst: alleen de nieuwe wordt getest
    assert [a["naam"] for a in aanroepen[3:]] == [tweede]
    assert aanroepen[3]["mapslot_vrij"] is True
    # dezelfde dag: alleen de nieuwste blijft (bestaande regel), de oudere dagen ook
    assert (folder / tweede).exists() and not (folder / eerste).exists()
    assert len(list(folder.glob("mediaguard-auto-*.db"))) == 3


async def test_overdracht_met_vastgehouden_slot_houdt_de_loop_vrij(ctx):
    S.collect_handoffs(ctx, [])  # cursor op 0: nog geen overdrachten
    txn = ctx.db.execute_insert(
        "INSERT INTO replacement_transactions(kind,library_path,final_path,staged_path,"
        "source_snapshot_json,state,encoding_job_id,created_at,updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        ("replace", "/m/film.mkv", "/m/film.mkv", "/work/x", "{}", "committed", 7,
         utcnow(), utcnow()))
    houder = sqlite3.connect(ctx.db.path, timeout=1, isolation_level=None)
    houder.execute("BEGIN IMMEDIATE")  # een ander (recovery, trage schijf) houdt het slot
    try:
        ronde = asyncio.ensure_future(S.tick(ctx, sessions=False))
        grootste, vorige, eind = 0.0, time.monotonic(), time.monotonic() + 1.5
        while time.monotonic() < eind:
            await asyncio.sleep(0.05)
            nu = time.monotonic()
            grootste, vorige = max(grootste, nu - vorige), nu
        assert not ronde.done()
        assert grootste < 0.5, grootste
    finally:
        houder.execute("ROLLBACK")
        houder.close()
    uit = await asyncio.wait_for(ronde, 30)
    assert uit["queued"] == 1
    assert (await S.tick(ctx, sessions=False))["queued"] == 0  # niets dubbel
    with closing(sqlite3.connect(ctx.db.path)) as db:
        assert db.execute("SELECT COUNT(*) FROM mediaserver_pending WHERE transaction_id=?",
                          (txn,)).fetchone()[0] == 1


def test_lopende_hersteltest_wordt_niet_nog_eens_achteraan_gezet(client, ctx, monkeypatch):
    """CI-run 327: een lijst die opent terwijl de test van een back-up loopt (niet meer in de
    wachtrij, nog geen uitkomst) zette dezelfde back-up opnieuw in de wachtrij."""
    naam = client.post("/api/v1/backups").json()["file"]
    poort, bezig, aanroepen = threading.Event(), threading.Event(), []
    echte = maint.verified

    def traag(pad, row=None):
        aanroepen.append(pad.name)
        bezig.set()
        poort.wait(30)
        return echte(pad, row)

    monkeypatch.setattr(maint, "verified", traag)
    client.get("/api/v1/backups")
    assert bezig.wait(30)
    for _ in range(3):  # de test loopt: geen tweede aanvraag
        rij = next(r for r in client.get("/api/v1/backups").json() if r["name"] == naam)
        assert rij["verification"] == "bezig"
    poort.set()
    assert _wacht_op(client, naam)["verification"] == "ok"
    time.sleep(0.3)
    assert aanroepen == [naam]


def _auto(ctx, stamps: list[str]) -> list:
    folder, out = ctx.settings.backup_dir, []
    for stamp in stamps:
        meta = maint.create_backup(ctx, kind="manual")
        src = folder / meta["file"]
        dest = folder / f"mediaguard-auto-{stamp}.db"
        src.rename(dest)
        meta["file"] = dest.name
        dest.with_suffix(".json").write_text(json.dumps(meta))
        src.with_suffix(".json").unlink()
        out.append(dest)
    return out


def test_hersteltest_op_verzoek_vlak_voor_opruimen_geen_proef_onder_het_slot(ctx, monkeypatch):
    """Review ronde 1: een aanvraag (forget_check) tussen de testronde en het opruimen liet
    _prune de proef alsnog onder het exclusieve startslot draaien (fout C opnieuw)."""
    oud = _auto(ctx, ["20261101T041500Z", "20261102T041500Z"])
    aanroepen = _tel_controles(monkeypatch, ctx)
    echte = maint._prune

    def eerst_vergeten(c, *args, **kw):
        for db in oud:
            maint.forget_check(c, db.name)
        return echte(c, *args, **kw)

    monkeypatch.setattr(maint, "_prune", eerst_vergeten)
    maint.create_backup(ctx, kind="auto")
    time.sleep(0.5)  # een eventueel ingeplande test zou nu lopen
    assert len(aanroepen) == 3 and all(a["mapslot_vrij"] for a in aanroepen), aanroepen
    assert all(p.exists() for p in oud)


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_wachtrij_blijft_niet_bezet_als_de_werkdraad_stopt(ctx, monkeypatch):
    db = ctx.settings.backup_dir / maint.create_backup(ctx, kind="manual")["file"]
    echte = maint._save_checks

    def stuk(state):
        raise RuntimeError("geen OSError")

    monkeypatch.setattr(maint, "_save_checks", stuk)
    uit: list = []
    t = threading.Thread(target=lambda: uit.append(maint._backup_ok(ctx, db, wait=True)),
                         daemon=True)
    t.start()
    t.join(60)
    assert not t.is_alive() and len(uit) == 1, "wachten zonder einde"
    state = ctx.services[maint._CHECKS]
    assert state["busy"] is False and state["running"] is None
    monkeypatch.setattr(maint, "_save_checks", echte)

    class GeenDraad(threading.Thread):
        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(maint.threading, "Thread", GeenDraad)
    maint.forget_check(ctx, db.name)
    assert maint._backup_ok(ctx, db, wait=True) is None
    assert state["busy"] is False
    monkeypatch.undo()
    maint.forget_check(ctx, db.name)
    assert maint._backup_ok(ctx, db, wait=True) is True


def test_na_de_test_beschadigde_backup_drukt_geen_goede_weg(ctx):
    """Review ronde 1: de bewaarde uitkomst geldt voor de bytes van toen. Beschadigt een back-up
    daarna (zelfde grootte en wijzigtijd), dan telt hij niet als goed bij het opruimen."""
    ctx.config.set("global", "", "backup.retention_count", 2, "t")
    oudste, kapot = _auto(ctx, ["20261101T041500Z", "20261102T041500Z"])
    for db in (oudste, kapot):
        assert maint._backup_ok(ctx, db, wait=True) is True
    st = kapot.stat()
    with kapot.open("r+b") as fh:
        fh.seek(st.st_size // 2)
        byte = fh.read(1)
        fh.seek(st.st_size // 2)
        fh.write(bytes([byte[0] ^ 0xFF]))
    os.utime(kapot, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert maint._backup_ok(ctx, kapot) is True  # bewaarde uitkomst: nog steeds 'gelukt'
    maint.create_backup(ctx, kind="auto")
    assert oudste.exists(), "goede back-up gewist omdat een beschadigde meetelde"
    assert kapot.exists()  # niet bevestigd: blijft staan (bestaande regel)

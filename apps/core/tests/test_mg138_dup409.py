"""MG-138 ronde 2b: een engine-409 "bewaakt dit bestand al" bij opnieuw indienen is een dubbel
verzoek (geen valse mislukte rij), zodat het bestand niet onder Problemen belandt."""

from __future__ import annotations

import pytest

from mediaguard.encoding import autopilot
from mediaguard.encoding import service as enc
from mediaguard.encoding.client import EncoderError

OLD = "2026-11-01T10:00:00+00:00"


async def test_engine_409_bewaakt_al_maakt_geen_mislukte_rij(ctx, monkeypatch, tmp_path):
    p = tmp_path / "film.mkv"
    p.write_bytes(b"x")
    path = str(p)
    ins = ("INSERT INTO encoding_jobs(source_path,status,error,trial_only,policy_json,"
           "created_at,updated_at) VALUES (?,?,?,0,'{}',?,?)")
    # A: inhoudelijk afgekeurd, > 24 u oud (1.4.11: een kwaliteitsafkeuring is definitief, dus
    # hier een controlefout); B: vervangen CPU-herkansing (gemarkeerd, telt niet)
    ctx.db.execute_insert(ins, (path, "rejected", "Verificatie mislukt, bron behouden", OLD,
                                OLD))
    ctx.db.execute_insert(ins, (path, "cancelled", "Geannuleerd: vervangen door job 7", OLD, OLD))
    assert autopilot.retry_states(ctx)[path]["state"] == "retry"

    class Client:
        async def probe(self, _p):
            return {"codec": "h264"}

        async def create_job(self, _body):
            raise EncoderError("job 7 bewaakt dit bestand al (wacht)", status=409)

    monkeypatch.setattr(enc, "get_encoder_client", lambda _c: Client())

    async def caps(_c):
        return {}

    monkeypatch.setattr(enc, "capabilities", caps)
    monkeypatch.setattr(enc, "dv_decision", lambda *_a, **_k: type(
        "D", (), {"executable": True, "separate_output": False, "replace_source_allowed": True,
                  "to_dict": lambda s: {}, "reason_nl": ""})())
    monkeypatch.setattr(enc, "encoder_policy", lambda *_a, **_k: {})
    with pytest.raises(enc.GateError) as err:
        await enc.submit(ctx, path=path)
    assert err.value.code == "DUPLICATE"
    assert not ctx.db.fetch_all("SELECT id FROM encoding_jobs WHERE status='failed'")
    # via de autopilot: geen valse fout, dus nooit 'final' (Problemen) door de engine-job
    await autopilot._resubmit_due(ctx, 4)
    assert not ctx.db.fetch_all("SELECT id FROM encoding_jobs WHERE status='failed'")
    assert autopilot.retry_states(ctx)[path]["state"] == "retry"

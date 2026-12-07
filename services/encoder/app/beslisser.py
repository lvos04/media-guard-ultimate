"""Zet een opgeslagen scanresultaat om in een zichtbaar, nog niet uitvoerbaar besluit."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from app.media.beslissen import Besluit, beslis
from app.media.bestandsfilter import veilig_om_op_te_ruimen


def decide_catalog_item(
    path: str,
    category: str,
    probe_data: dict[str, Any] | None,
    profile: dict[str, Any],
    nlink: int,
    library_root: str | None = None,
) -> Besluit:
    """Beslis conservatief; deze functie wijzigt geen bestand en plant niets in."""

    if nlink > 1:
        return Besluit(
            actie="overslaan",
            reden=f"hardlink gedetecteerd ({nlink} koppelingen); standaard overslaan",
            waarschuwingen=["HARDLINK GEDETECTEERD"],
        )
    if category == "extra":
        allowed, reason = veilig_om_op_te_ruimen(
            path, float(profile.get("extra_max_mb", 500)), library_root
        )
        if allowed:
            return Besluit(
                actie="opruimen",
                reden=f"extra-bestand; tweede veiligheidscontrole: {reason}",
            )
        return Besluit(
            actie="overslaan",
            reden=f"leek een extra, maar blijft staan: {reason}",
            waarschuwingen=["leek een extra, maar blijft staan"],
        )
    if category == "kort":
        return Besluit(actie="overslaan", reden="kort bestand wordt nooit opgeruimd")
    if probe_data is None:
        return Besluit(actie="overslaan", reden="media-analyse mislukt; bij twijfel overslaan")
    return beslis(probe_data, profile)


def store_decision(
    connection: Any,
    bestand_id: int,
    decision: Besluit,
    changed: bool,
    *,
    replay_since: str | None = None,
) -> int | None:
    """Vervang alleen nog niet uitgevoerde besluiten wanneer een bestand veranderde."""

    existing = connection.execute(
        "SELECT id,gemaakt_op,payload FROM besluit WHERE bestand_id=? ORDER BY id DESC LIMIT 1",
        (bestand_id,),
    ).fetchone()
    # Een scan van een onveranderd bestand mag ook na goedkeuring of planning
    # geen tweede uitvoerbaar besluit maken. Dat veroorzaakte dubbele encodes
    # zodra een gebruiker opnieuw scande terwijl de eerste job nog liep.
    if existing is not None and not changed:
        return int(existing["id"])
    payload = decision.model_dump_json()
    # Een herbeoordeling binnen dezelfde scan behoudt een al vastgelegd gelijk besluit.
    if (existing is not None and replay_since is not None
            and existing["gemaakt_op"] >= replay_since and existing["payload"] == payload):
        return int(existing["id"])
    if changed:
        connection.execute(
            """
            UPDATE besluit
            SET status='afgewezen',reden=reden || '; vervangen door nieuw scannerbesluit'
            WHERE bestand_id=? AND status='nieuw'
            """,
            (bestand_id,),
        )
    cursor = connection.execute(
        """
        INSERT INTO besluit(
            bestand_id, actie, baan, encoder, reden, payload, status, gemaakt_op
        ) VALUES (?, ?, ?, ?, ?, ?, 'nieuw', ?)
        RETURNING id
        """,
        (
            bestand_id,
            decision.actie,
            decision.baan or None,
            decision.encoder or None,
            decision.reden,
            payload,
            datetime.now(UTC).isoformat(),
        ),
    )
    return int(cursor.fetchone()[0])

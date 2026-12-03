"""Gedeelde jobstatussen, zodat legacy-code en de MediaGuard-brug hetzelfde tellen.

In handoff-modus eindigt een geslaagde job niet op ``klaar`` maar wacht hij in
staging op core (``wacht_op_commit``) en eindigt hij op ``gecommit`` of
``geweigerd``. Een gestaged resultaat bewaakt het bestand nog (actief); een
gecommit resultaat telt als voltooid, net als ``klaar`` in direct-modus.
"""

from __future__ import annotations

STATUS_WACHT_OP_COMMIT = "wacht_op_commit"
STATUS_GECOMMIT = "gecommit"
STATUS_GEWEIGERD = "geweigerd"

# Bewaakt het bestand: er mag geen tweede job voor starten.
ACTIVE_STATUSES: tuple[str, ...] = ("wacht", "bezig", "verifieren", STATUS_WACHT_OP_COMMIT)
# Er loopt (nog) een mediaproces of verificatie.
RUNNING_STATUSES: tuple[str, ...] = ("bezig", "verifieren")
# Bron is (door de encoder of door core) vervangen.
DONE_STATUSES: tuple[str, ...] = ("klaar", STATUS_GECOMMIT)


def sql_in(statuses: tuple[str, ...]) -> str:
    """Constante SQL-lijst ``('a','b')`` voor vaste, interne statuswaarden."""

    return "(" + ",".join(f"'{status}'" for status in statuses) + ")"


ACTIVE_SQL = sql_in(ACTIVE_STATUSES)
DONE_SQL = sql_in(DONE_STATUSES)


# Een mislukte (of geweigerde) job is opgevolgd als een job van hetzelfde bestand later klaar of
# gecommit is (op tijd, niet op id: ook een oudere job kan opnieuw zijn gepland): de fout is dan
# opgelost en hoort niet meer onder "Mislukt". Gebruik OPGEVOLGD_JOIN direct na ``FROM job j``
# en OPGEVOLGD_SQL als voorwaarde. Eén groepering i.p.v. een gecorreleerde EXISTS: zonder index
# op job(bestand_id) werd dat kwadratisch traag.
# klaar_op heeft twee formaten (migraties: spatie, code: 'T'): beide naar 'T' genormaliseerd.
OPGEVOLGD_JOIN = (
    " LEFT JOIN (SELECT bestand_id,MAX(COALESCE(replace(klaar_op,' ','T'),'')) AS m FROM job "
    f"WHERE status IN {DONE_SQL} GROUP BY bestand_id) d ON d.bestand_id=j.bestand_id "
)
OPGEVOLGD_SQL = "(d.m IS NOT NULL AND d.m>COALESCE(replace(j.klaar_op,' ','T'),''))"

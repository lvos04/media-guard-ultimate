"""Controleer beide richtingen van één upgradebewijs of vergelijk het met het CI-artefact."""

import argparse
import os
import re
from pathlib import Path

#: MG-140 (ONTWERP-PG §5.3): de deelproeven die elke poort op PostgreSQL draait, en per vorige
#: versie de extra deelproeven (1.3.8 kent het token; 1.3.6 niet en geeft het conflict).
DEELPROEVEN = [
    "Deelproef 3: wijziging na de upgrade",
    "Deelproef 7: harde stop tijdens de export",
    "Deelproef 7: harde stop tijdens initdb",
    "Deelproef 7: harde stop tijdens omzetting",
]
DEELPROEVEN_PER_POORT = {
    "1.3.8": [
        "Deelproef 4b: 1.3.8 wacht zonder export",
        "Deelproef 3b: verzoek tot export, daarna nog een wijziging",
        "Deelproef 4: terug naar 1.3.8 via de export",
        "Deelproef 5: opnieuw vooruit na een schrijvende 1.3.8",
        "Deelproef 5 en 4b: export ingetrokken, 1.3.8 weer alleen-lezen",
        "Deelproef 6b: hoofdbestand weg",
        "Deelproef 6b: hoofdbestand beschadigd",
        "Deelproef 6b: herstelbundel terugzetten",
    ],
    "1.3.6": [
        "Deelproef 5b: conflict na een schrijvende 1.3.6",
        "Deelproef 5b: keuze pg",
        "Deelproef 5b: keuze sqlite",
    ],
}
#: PG → PG (vorige release vanaf 1.4.0 draait zelf al op PostgreSQL): geen omzetting, dus geen
#: harde stop tijdens initdb of omzetting en geen 1.3.x-terugwegen; wel de herstelproeven (6b).
DEELPROEVEN_PG2PG = [
    "Deelproef 3: wijziging na de upgrade",
    "Deelproef 7: harde stop tijdens de export",
    "Deelproef 6b: hoofdbestand weg",
    "Deelproef 6b: hoofdbestand beschadigd",
    "Deelproef 6b: herstelbundel terugzetten",
]
#: regels die een PG → PG-rapport precies één keer heeft (nulmeting, upgrade, terugzetten)
REGELS_PG2PG = [
    "\nNulmeting PostgreSQL → PostgreSQL: de vorige release ",
    "\nPostgreSQL → PostgreSQL: de vorige release draaide al op PostgreSQL (database ",
    "\nTerugzetten op PostgreSQL: de vorige release start op de snapshot ",
]


def pg2pg(vorige: str) -> bool:
    """Een vorige release vanaf 1.4.0 draait zelf op PostgreSQL: de poort is PG → PG."""
    return tuple(map(int, vorige.split("."))) >= (1, 4, 0)


def pg_bewijs(tekst: str, *, eis_pg: bool = False) -> None:
    """Een kandidaat vanaf 1.4.0, een expliciete PG-eis, of een die omzet, moet op
    PostgreSQL draaien en elke deelproef van zijn poort groen tonen, met de
    schemamelding in beide schemaproeven."""
    (vorige, versie), = re.findall(r"^## Upgradebewijs (\S+) → (\S+)$", tekst, re.MULTILINE)
    omgezet = tekst.count("\nPostgreSQL: omgezet (database ")
    if pg2pg(vorige):
        # altijd PostgreSQL (ook zonder vlag): de vorige release draaide er zelf al op
        assert not omgezet, f"kandidaat {versie} zette opnieuw om (PG → PG)"
        for regel in REGELS_PG2PG:
            assert tekst.count(regel) == 1, f"PG → PG zonder (één) regel: {regel.strip()}"
        assert ("tokenbestanden volgens het contract: ja; geen nieuwe omzetting bij de eerste "
                "start;") in tekst, "PG → PG: token of omzetting bij de upgrade niet groen"
        assert tekst.count("; inhoud (kern en AV1 uit PostgreSQL) vóór en na gelijk: ja;") == 2, (
            "schemaproef PG → PG zonder gelijke PostgreSQL-inhoud")
        proeven = DEELPROEVEN_PG2PG
    else:
        verplicht = eis_pg or os.environ.get("MG_EIS_PG_BEWIJS") == "1"
        if not omgezet and not verplicht and tuple(map(int, versie.split("."))) < (1, 4, 0):
            return
        assert omgezet == 1, f"kandidaat {versie} zette niet (één keer) om naar PostgreSQL"
        proeven = DEELPROEVEN + DEELPROEVEN_PER_POORT.get(vorige, [])
    for titel in proeven:
        kop = f"\n## {titel}\n\n**Uitkomst:** ✅ niets verloren, verwachte toestand\n"
        assert tekst.count(kop) == 1, f"deelproef ontbreekt of is niet groen: {titel}"
    assert tekst.count("; schemamelding: ja;") == 2 and "schemamelding: nee" not in tekst, (
        "schemaproef op PostgreSQL zonder de schemamelding")


def vulling(pad: Path, *, eis_pg: bool = False) -> dict:
    tekst = pad.read_text()
    assert "❌" not in tekst, "het upgradebewijs bevat een fout of een afgebroken proef"
    (vorige,) = re.findall(r"^## Upgradebewijs (\S+) → \S+$", tekst, re.MULTILINE)
    pg_bewijs(tekst, eis_pg=eis_pg)
    # Exact geteld: de MediaGuard-databases (kern en AV1). De 1.3.0-fixture vult veertien extra
    # kerntabellen en de scanbijdragen van de encoder.
    aantal_tabellen = {"1.2.2": 134, "1.3.0": 149, "1.3.1": 149, "1.3.2": 149, "1.3.3": 149,
                       "1.3.5": 149, "1.3.6": 149, "1.3.7": 149, "1.3.8": 149, "1.4.0": 149,
                       "1.4.1": 149, "1.4.2": 149, "1.4.3": 149, "1.4.5": 149, "1.4.6": 149, "1.4.7": 149,
                       "1.4.8": 149, "1.4.9": 149, "1.4.10": 149, "1.4.11": 149}[vorige]
    for uitkomst in ("Upgrade: niets verloren", "terugzetten: niets verloren"):
        assert tekst.splitlines().count(uitkomst) == 1
    bestandsproef = "4/4 SHA-256 gelijk na update en op de drie terugvalklonen." in tekst
    if not bestandsproef:
        # Het bestaande historische rapport van 1.2.2 gebruikte alleen de vier fixturetaken.
        assert "## Upgradebewijs 1.2.2 → 1.2.2" in tekst
    if vorige in ("1.3.0", "1.3.1", "1.3.2", "1.3.3", "1.3.5", "1.3.6", "1.3.7", "1.3.8",
                  "1.4.0", "1.4.1", "1.4.2", "1.4.3", "1.4.5", "1.4.6", "1.4.7", "1.4.8", "1.4.9", "1.4.10", "1.4.11"):
        for schema in ("core", "encode"):
            regel = (f"- {schema}: Docker unhealthy, herstarts 0, gezondheidsstatus down. "
                     "Gewijzigde tabellen: geen.\n  SQLite-hulpbestanden gewijzigd: geen.")
            assert tekst.count(regel) == 1, f"onvolledige schemaproef voor {schema}"
    delen = tekst.split("## Terugzetten (vorige image + snapshot)")
    assert len(delen) == 2
    standen = []
    for deel in delen:
        gevuld = {}
        # Vermelde eigen S7b-hersteltest(s) van de update-dump: precies dat aantal extra jobs.
        vermeld = re.findall(r"^Eigen S7b-hersteltest van de update-dump: (\d+) nieuwe job\(s\)",
                             deel, re.MULTILINE)
        assert len(vermeld) <= 1 and vermeld != ["0"], f"S7b-regel dubbel of nul: {vermeld}"
        s7b = int(vermeld[0]) if vermeld else 0
        for regel in deel.splitlines():
            velden = [s.strip() for s in regel.strip("|").split("|")]
            if len(velden) == 7 and velden[2].isdigit():
                voor, na, verloren, gewijzigd, nieuw = map(int, velden[2:])
                assert 0 < voor <= na and verloren == gewijzigd == 0 and nieuw >= 0
                if tuple(velden[:2]) == ("core/mediaguard.db", "jobs"):
                    assert na - voor == s7b and (nieuw == s7b if s7b else True), (
                        "jobs", voor, na, s7b)
                naam = tuple(velden[:2])
                assert naam not in gevuld
                gevuld[naam] = (voor, na)
        eigen = [naam for naam in gevuld if naam[0] in ("core/mediaguard.db", "encode/app.db")]
        assert len(eigen) == aantal_tabellen, (vorige, len(eigen), aantal_tabellen)
        # De Sonarr/Radarr-forks vullen hun standaardtabellen (Metadata, QualityProfiles, ...)
        # zelf tijdens het opstarten; op een drukke runner is dat bij de nulmeting soms nog niet
        # klaar (run 271: 169 of 181 in plaats van 177). Verlies telt wel: elke regel hierboven
        # eist verloren == gewijzigd == 0. Hier alleen de basistabellen die er altijd zijn.
        for fork in ("sonarr-series", "sonarr-anime", "radarr-films", "radarr-animefilms"):
            db = f"{fork}/{fork.split('-')[0]}.db"
            for tabel in ("VersionInfo", "DelayProfiles"):
                assert (db, tabel) in gevuld, f"{db} {tabel} ontbreekt in de nulmeting"
        for instantie in ("radarr-films", "radarr-animefilms"):
            assert gevuld[f"{instantie}/radarr.db", "NamingConfig"] == (1, 1)
        assert (
            "Open overdrachten (mediaserver_pending zonder done_at): vóór 1, na 1."
            in deel
        )
        for tabel, aantal in (("users", 4), ("mediaserver_pending", 3)):
            assert gevuld["core/mediaguard.db", tabel] == (aantal, aantal)
        # Taken en events plant de oude release ook zelf terwijl hij draait (met twee
        # geregistreerde originelen minstens twee vrijgavecontroles); op een trage runner worden
        # het er meer (run 271: 14 en 5). Minimum, en vóór == na (niets verloren).
        for tabel, minimum in (("jobs", 6 if bestandsproef else 4), ("outbox_events", 2)):
            voor, na = gevuld["core/mediaguard.db", tabel]
            assert na - voor == (s7b if tabel == "jobs" else 0) and voor >= minimum, (
                tabel, voor, na, minimum)
        if bestandsproef:
            for tabel, aantal in (("encoding_jobs", 2), ("replacement_transactions", 5),
                                 ("replacement_journal", 4), ("quarantine_items", 4)):
                assert gevuld["core/mediaguard.db", tabel] == (aantal, aantal)
        assert gevuld["encode/app.db", "job"] == (2, 2)
        standen.append({naam: aantal[0] for naam, aantal in gevuld.items()})
    assert standen[0] == standen[1]
    return standen[0]


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--eis-pg", action="store_true")
    parser.add_argument("rapporten", nargs="+", type=Path)
    opties = parser.parse_args()
    lokaal, *andere = (vulling(pad, eis_pg=opties.eis_pg) for pad in opties.rapporten)
    assert all(stand == lokaal for stand in andere)
    print(
        f"{len(lokaal)} gevulde tabellen per richting, 0 verloren of gewijzigd buiten de "
        "bestaande uitzonderingen, 1/1 open overdracht."
    )

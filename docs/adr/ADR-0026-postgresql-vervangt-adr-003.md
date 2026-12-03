# ADR-0026 — PostgreSQL vervangt ADR-003 vanaf MediaGuard 1.4.0

**Besluit voor MG-140** · 2026-12-03 · vervangt [ADR-003](../DECISIONS.md) vanaf 1.4.0

## Aanleiding

ADR-003 noemde zelf het moment om te herzien: meerdere schrijvende processen op dezelfde database en meetbare
lock-contentie. Beide treden op. Core, recovery en de encoder delen schrijfsloten en een mapslot op `/config/core`;
een hersteltest bij het openen van de back-uplijst hield het schrijfslot minuten vast; een COMMIT op de event loop
wachtte op een trage schijf; de encoder liep ±190 keer vast op `FolderLockTimeout` terwijl core de kernmap
exclusief vasthield.

## Besluit

1. **MediaGuard 1.4.0 gebruikt PostgreSQL 18** (Ubuntu 26.04-archief, gepinde pakketversie) als enige database
   voor de domeindata. PostgreSQL draait in de AIO-container als dienst van de bewaker (`mediaguard.aio`): als
   eerste gestart, als laatste gestopt. Eén cluster, één database `mediaguard`, de schema's `core` (nu
   `mediaguard.db`) en `encode` (nu `app.db`). Datamap `/config/core/postgres/18/data`, alleen een Unix-socket,
   geen TCP.
2. **Alleen PostgreSQL.** 1.4.0 kent geen SQLite-modus en geen keuze per installatie. Dat geldt ook voor de
   AV1-engine binnen MediaGuard. SQLite blijft alleen waar het niet onze database is of een eenmalige invoer:
   de fork-databases van Sonarr/Radarr, de *arr-back-upzips en de import van een oude losse AV1-database. De
   SQLite-code voor 1.3.x leeft alleen nog in de omzetter (`mediaguard/pg/legacy_sqlite.py`) en de export.
3. **1.4.0 is een aparte release.** 1.3.8 (SQLite-herstel) loopt los door op `hotfix-1.3.8`. De eisen aan 1.3.8
   voor de terugweg (wacht op het omzettingstoken, allowlist per dienst) gaan via de hotfixflow, niet via
   `pg-1.4.0`.
4. **Integratiebranch `pg-1.4.0`** op `origin`, vertakt van `hotfix-1.3.8`. Alle 1.4.0-stappen landen daar. De
   1.3.8-herstellen komen via een merge van `hotfix-1.3.8` in `pg-1.4.0`. Aan het eind volgt één PR
   `pg-1.4.0` → `main`, die de volledige testset zonder overslaan vereist.
5. **De bestaande `Database`-facade blijft de enige ingang** (psycopg 3, synchroon). Elke schrijfroute neemt per
   schema een advisory lock (`pg_advisory_xact_lock`) als eerste statement: dezelfde één-schrijver-semantiek als
   `BEGIN IMMEDIATE`. Leesroutes zijn `read only`, zodat een vergeten schrijfroute hard faalt.
6. **Omzetting 1.3.x → 1.4.0** gebeurt eenmalig bij de eerste start, door de bewaker, vóór enige dienst, op een
   werkkopie. De live SQLite wordt nooit geschreven en na de omzetting nooit meer geopend (alleen `stat`).

## Tokencontract (omzetting en export)

Dit contract is vast. 1.3.8 leest het; 1.4.0 schrijft het. Een wijziging vraagt een nieuwe `formaat` en een nieuwe
1.3.x-hotfix die het leest.

**Drie plekken, dezelfde inhoud:**
1. `core.pg_meta` (één rij) in PostgreSQL: de waarheid voor 1.4.0;
2. de kopie `/config/core/postgres/pg-status.json`;
3. het hoofdbestand `/config/core/pg-status.json`.

1.3.8 leest alleen de twee bestanden. Beide worden atomisch geschreven (tijdelijk bestand in dezelfde map, fsync,
rename, fsync van de map), mode 0600, eigenaar 568, en zijn byte-gelijk. De kopie verdwijnt alleen samen met een
cluster dat volgens de toestandsregels weg mag.

**Inhoud:**
```json
{
  "formaat": 1,
  "database_id": "<uuid4, gelijk aan core.pg_meta.database_id>",
  "omgezet_op": "<ISO-8601 UTC>",
  "omgezet_door": "1.4.0",
  "sqlite": {"core": [dev, inode, grootte, mtime_ns], "core_wal": null, "encode": [dev, inode, grootte, mtime_ns], "encode_wal": null},
  "export": null
}
```
`sqlite` is de bestandsidentiteit (alleen `stat`; een ontbrekend bestand is `null`) van de SQLite-bestanden die
1.4.0 verwacht zolang PostgreSQL de waarheid is: na de omzetting die van de bron, na een export die van de
geëxporteerde bestanden. Het veld blijft staan bij het intrekken van een export.

Na een export:
```json
  "export": {"export_id": "<uuid4>", "geexporteerd_op": "<ISO-8601 UTC>", "door": "1.4.0"}
```

**Exporttoken in de geëxporteerde SQLite** (bestaande tabel, geen schemawijziging): rij in `system_state` met
`key = 'pg_export'` en `value_json` =
`{"formaat": 1, "database_id": "<zelfde>", "export_id": "<zelfde>", "geexporteerd_op": "<zelfde>"}`. De export
sluit af met `PRAGMA journal_mode=DELETE`, zodat er geen `-wal` naast staat.

**Regel voor 1.3.x.** De SQLite is alleen schrijfbaar als:
- **beide** bestanden ontbreken, of
- beide leesbaar en geldig zijn (`formaat` == 1, niet-lege tekst `database_id`, `export` is `null` of een object
  met niet-lege tekst `export_id`), gelijk in `database_id` en `export`, `export` niet `null` is, en de SQLite-rij
  `pg_export` hetzelfde `database_id` én `export_id` draagt.

In alle andere gevallen start 1.3.x alleen-lezen: ook bij precies één bestand, een onleesbaar bestand of een
onbekend `formaat`. 1.3.x repareert nooit zelf; herstel gebeurt alleen door 1.4.0.

**Schrijfvolgorde.** Schrijfrechten geven: database → kopie → hoofdbestand. Intrekken: hoofdbestand → kopie →
database. Elke tussentoestand na een harde stop is daardoor voor 1.3.8 alleen-lezen.
- Omzetting: `pg_meta` (`klaar = true`) → kopie → hoofdbestand.
- Export: SQLite met de token-rij, geverifieerd en omgewisseld → `pg_meta` (`export`, `sqlite`) → kopie →
  hoofdbestand.
- Intrekken: hoofdbestand (`export: null`) → kopie → `pg_meta`.
- Herstelbundel/restore-CLI: na `pg_restore` een nieuw `database_id`, `pg_meta.klaar = true` en `sqlite` = de
  huidige identiteit; daarna kopie en hoofdbestand.

**Grondregel voor opruimen.** Een cluster mag alleen weg als de database zelf zegt dat de omzetting niet klaar is
(geen `pg_meta` of `klaar = false`) of als de datamap geen `PG_VERSION` heeft, en beide tokenbestanden ontbreken.
Een cluster met `klaar = true` wordt nooit automatisch vervangen of gewist. Opruimen doet alleen de bewaker.

## Terugweg en terugvertaalregel

- **Terug kan alleen naar 1.3.8**, de eerste versie die het tokencontract leest. Hoofdroute: export PostgreSQL →
  SQLite in het 1.3.8-schema, door de bewaker, nadat alle diensten behalve PostgreSQL gestopt zijn. Noodroute: de
  snapshot of SQLite-set van vóór de upgrade, met verlies van alles sinds de upgrade. 1.2.2 heeft alleen de
  noodroute.
- **Terugvertaalregel.** 1.4.0 wijzigt het schema niet: het basisschema is gelijk aan 1.3.8, behalve de eigen
  boekhouding van PostgreSQL (`pg_meta`, `pg_omzetting*`), die de export overslaat. **Elke latere 1.4.x-migratie
  levert in dezelfde PR een terugvertaling naar het 1.3.8-schema in de export, plus een verlieslijst** (welke
  gegevens bij de terugweg wegvallen of vereenvoudigd worden, en waarom dat de MediaGuard-voortgang en de
  kijkgeschiedenis niet raakt). Een migratie zonder terugvertaling is een blokkerende bevinding. Lukt een
  terugvertaling niet zonder verlies van voortgang, dan is dat een gebruikersbesluit (harde stop), geen
  implementatiekeuze.
- Kijkgeschiedenis staat in Emby en wordt door geen van beide routes geraakt.

## CI-poort tijdens de bouw

Tot de opruimstap staat per testdeel een lijst omgezette domeinen (`apps/core/tests/pg_domeinen.txt`,
`services/encoder/tests/pg_domeinen.txt`). Tests van een domein dat nog niet op de lijst staat, krijgen de marker
`pg_open` en worden overgeslagen met een teller in de slotregel. Elke stap die een domein omzet, zet het op de lijst;
het aantal overgeslagen tests mag nooit stijgen. De opruimstap verwijdert de lijsten. De lijsten en de marker komen
met het PostgreSQL-testharnas (stap S2a), niet eerder: zolang de code SQLite gebruikt, is er niets over te slaan.

## Gevolgen

- Eén `pg_dump` geeft één consistente momentopname van beide schema's; het koppelwerk tussen twee SQLite-bestanden
  (herstelset-paren, WAL-bewijs, omwisselplan) vervalt.
- Extra proces in de container (±32 MB leeg, doel onder ±150 MB RSS) en extra ruimte op appdata en `/work` tijdens
  de omzetting.
- Het upgradebewijs meet beide motoren in één genormaliseerde vorm en bewijst 1.2.2 / 1.3.6 / 1.3.8 → 1.4.0 →
  export → 1.3.8 → 1.4.0.
- NIET GEVALIDEERD zonder de echte NAS: ACL-gedrag van de appdata-dataset voor de datamap, duur van omzetting en
  dump op de echte pool, geheugendruk naast de andere diensten.

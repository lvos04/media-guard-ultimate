# Installatie op TrueNAS SCALE — technische referentie

> Gebruik voor TrueNAS **altijd** het [standaard Custom App-formulier](../deploy/truenas/CUSTOM_APP.md)
> met het alles-in-één-image `ghcr.io/lvos04/mediaguard-core:1.4.10-aio@sha256:96ea19563afd5e92ed489accba213fd3809888b1499cb13141c483cda1fa234e`
> (gelijk aan `digests.json` van release `v1.4.10`). De losse containers uit `deploy/truenas/compose.yaml` zijn
> uitsluitend de referentie- en ontwikkelroute, geen TrueNAS-installatieweg.
> De gids bevat de stappen voor installatie, upgrade en terugzetten via de TrueNAS-webinterface.

Deze pagina beschrijft de indeling en onderdelen van de afzonderlijke containers voor
ontwikkeling en tests. In die opstelling maakt `mediaguard-init` ontbrekende mappen en
geheimen aan in de appdata-map.

## 1. Images (eenmalig, door de ontwikkelaar)

De bouw- en publicatiestappen hieronder zijn voor releasebeheerders. TrueNAS haalt voor de standaard Custom App uitsluitend de AIO-image op.

De releasebeheerder zet op GitHub de tag `v<VERSION>` op de getoetste broncommit. De
workflow `release` bouwt voor Linux/amd64 de webinterface, encoder en beide forks als
tijdelijke bouwonderdelen. De laatste bouwstap voegt de kern toe en bundelt de vier
onderdelen met `deploy/aio/Dockerfile`. De rooktest, de migratie vanaf de gepinde
vorige release en de terugweg toetsen dezelfde AIO-digest. Na deze controles krijgt
alleen `ghcr.io/lvos04/mediaguard-core:<VERSION>-aio` een installatietag. De vorige
tag blijft beschikbaar. Onder de GitHub-release staan `digests.json`, `aio.spdx.json`
en `upgradebewijs.md`. Controleer dat de image publiek op digest leesbaar is en
vul de gemeten digest in het installatiemanifest in.

## 2. Datasets en rechten

Drie datasets (namen vrij; de compose heeft **geen standaardpad**, de drie variabelen zijn verplicht):

| Compose-volume | Variabele | Voorbeeldpad (`<pool>` = jouw pool) | Inhoud | Snapshots/back-up |
|---|---|---|---|---|
| `mg_appdata` | `MG_APPDATA` | `/mnt/<pool>/apps/mediaguard` | configuratie, databases, **gegenereerde sleutels** | **ja, altijd** (klein) |
| `mg_work` | `MG_WORK` | `/mnt/<pool>/mediaguard-work` | AV1-cache/staging en quarantaine | altijd bij een update, inclusief quarantaine |
| `mg_data` | `MG_DATA_ROOT` | `/mnt/<pool>/data` | `media/` en `downloads/` (TRaSH-indeling) | altijd bij een update, inclusief onderliggende datasets |

Indeling die de containers gebruiken (ontbrekende mappen maakt `mediaguard-init` aan;
bestaande mappen en bestanden raakt hij niet aan):

```
${MG_APPDATA}/
  core/                     core + recovery: secret.key, backups/, pg-status.json (vanaf 1.4.0)
    postgres/18/data/       PostgreSQL 18-datamap (0700, 568:568, alleen Unix-socket in /run/mediaguard/pg/)
    postgres/pg-status.json kopie van het omzettingstoken
    mediaguard.db           SQLite-bron (blijft na omzetting naar 1.4.0 onaangeroerd bewaard)
    backups/                PG-dumps (*.dump + .json), voor-omzetting/, voor-terugzetten/, herstelbundel/
  encode/                   encoder: logs, eigen sleutelbestand, app.db (blijft na omzetting bewaard)
  sonarr-series/  sonarr-anime/  radarr-films/  radarr-animefilms/   /config per fork
  secrets/
    internal/token          interne token (core, recovery, encoder)
    core/pg-admin           libpq-passfile (0600) voor beheerder mg_admin
    core/pg-core            libpq-passfile (0600) voor core en recovery (mg_core)
    encode/pg               libpq-passfile (0600) voor encoder (mg_encode)
    hookguard/pg            libpq-passfile (0600) voor hookwacht (mg_hookguard)
    <instantie>/apikey      Sonarr/Radarr-API-sleutel (ook nodig voor Seerr)
    <instantie>/hookkey     hook-sleutel fork → core
${MG_WORK}/
  encode/                   encoder /work: cache/, work/, staging/ (één filesystem)
  encode/staging/           geverifieerde AV1-uitvoer (recovery rw, core ro)
  quarantine/               originelen na vervanging (recovery rw, core ro)
  mediaguard-omzetting/     tijdelijke SQLite-werkkopie tijdens eenmalige omzetting 1.3.x → 1.4.0
  mediaguard-hersteltest/   tijdelijk wegwerpcluster + slot-lockbestand voor back-uphersteltests
${MG_DATA_ROOT}/
  media/tv  media/anime  media/movies  media/animefilms           rootmappen van de 4 forks
  downloads/tv  downloads/tv-anime  downloads/movies  downloads/movies-anime   categorieën
```

Welke container wat ziet:

| Container | appdata | work | data |
|---|---|---|---|
| mediaguard-init (eenmalig, root zonder netwerk) | alles | alles | alles (alleen ontbrekende mappen) |
| mediaguard-web | — | — | — |
| mediaguard-core | `core` → `/config`, `secrets` → `/run/mediaguard` (ro) | `encode/staging` (ro), `quarantine` (ro) | `media` → `/data/media` (ro) |
| mediaguard-recovery | `core` → `/config`, `secrets/internal` (ro) | `encode/staging`, `quarantine` | `media` → `/data/media` (rw, softwarevergrendeld) |
| mediaguard-encode | `encode` → `/config`, `secrets/internal` (ro) | `encode` → `/work` | `media` → `/data/media` (ro) |
| 4 forks | eigen `<instantie>` → `/config`, eigen `secrets/<instantie>` (ro) | — | hele dataset → `/data` (downloads + media: hardlinks) |

**Rechten (ACL).** Alle appdiensten (inclusief PostgreSQL 18 in de AIO) draaien als uid/gid **568** (`apps`).

1. Storage → Datasets → *Add Dataset*, kies preset **Apps** voor `mg_appdata` (`/config`) en
   `mg_work` (`/work`); voor een bestaande mediadataset de bestaande indeling behouden.
2. Open per nieuwe dataset **Edit Permissions** en voer **Strip ACL** uit (recursief aan) met
   eigenaar en groep **apps** (`568:568`). PostgreSQL 18 eist exact mode `0700` op
   `/config/core/postgres/18/data` en `0600` op de wachtwoordbestanden onder `/config/secrets/`.
   Met een geërfde ACL weigert `chmod` of blijven groeps-/wereldrechten staan; dan houdt de
   bewaker de start tegen (`RightsWait`), toont op poort 30080 de probleempagina met de
   instructie voor **Strip ACL** en probeert het elke 30 seconden opnieuw zonder bestaande data
   te wijzigen.
3. **Nooit** een recursieve `chown`/ACL-wijziging over een bestaande mediabibliotheek forceren
   als je die rechten al via een groep geregeld hebt; voeg dan `apps` toe aan die groep of geef
   de ACL-entry alleen op `media/` en `downloads/`.
4. Je downloadclient moet dezelfde map als `/data/downloads` zien (zelfde dataset koppelen);
   anders per instantie een remote path mapping (UI → Instellingen › Downloadclients).
5. Cache en staging horen op hetzelfde filesystem (één `mg_work`-dataset); dan verplaatst de
   encoder met `rename`. Liggen ze toch op verschillende mounts, dan valt hij terug op kopie +
   fsync + sha256-controle (langzamer, maar veilig).

**Schrijfvergrendeling van de bibliotheek (ADR-011).** Er zijn geen mount-schakelaars meer
(`MG_LIBRARY_MODE`/`MG_FORK_MEDIA_MODE` bestaan niet in deze compose). Forks en recovery
krijgen de bibliotheek schrijfbaar gekoppeld, maar schrijven wordt in software tegengehouden:

- **recovery** vervangt niets zolang `library.write_enabled` uit staat (standaard **uit**).
  Hij gaat automatisch aan na een geslaagde overstap (cutover), of handmatig via
  UI → Overzicht → **Bibliotheek vrijgeven** (met bevestiging, geaudit). Daarvóór weigert recovery elke
  activatie en blijft het bibliotheekbestand onaangeroerd (getest in core-unittests en de
  stacktest).
- **forks** importeren tijdens een migratie niet: schaduwmodus (core weigert grabs/imports;
  bij native restore worden RSS en downloadclients uitgeschakeld). Bij een verse installatie
  zonder migratie werken ze direct.
- core, web en encoder zien `media/` altijd read-only.

**Vrije ruimte (appdata `/config` én `/work`).**

- **Appdata (`/config`):** in 1.4.0 staan het PostgreSQL 18-cluster (`/config/core/postgres/18/data`),
  de onaangeroerde SQLite-bron (`core/mediaguard.db` en `encode/app.db`) en alle PG-dumps
  (`core/backups/*.dump`, pre-update-dumps en eventuele herstelbundels) op `/config`. Bij de
  eenmalige omzetting van 1.3.x naar 1.4.0 controleert de bewaker vooraf of `/config` minimaal
  `3 × (bron + WAL) + 512 MB (max_wal_size) + 1 GB` vrij heeft, plus `1 × (bron + WAL)` extra
  zolang er voor die bron nog geen ruwe bronset in `core/backups/voor-omzetting/` ligt. Reken bij
  een bestaande database van ~630 MB op minstens 4 GB vrije ruimte op `/config`, plus ruimte voor
  dagelijkse dumps (standaard 14) en maximaal 3 `mediaguard-update-*.dump`-bestanden.
- **Werkdataset (`/work`):** tijdens de eenmalige omzetting staat een tijdelijke werkkopie onder
  `/work/mediaguard-omzetting/` (vereist vrij ≥ `1,2 × (bron + WAL)`; wordt direct na een gelukte
  omzetting opgeruimd). Daarnaast draait de hersteltest van elke PG-back-up in een geïsoleerd
  wegwerpcluster onder `/work/mediaguard-hersteltest/` (vereist vrij ≥ `1,3 × database_size + 256 MB`).
  De encoder pauzeert zijn banen bovendien als `/work` minder dan de *pauzebodem* vrij heeft
  (standaard **150 GB**; UI: Instellingen › AV1 & ruimte besparen → *Pauzebodem encodercache*,
  sleutel `encoding.cache_min_free_gb`). Plan `/work` dus ruim boven 150 GB + de grootste bron
  plus de benodigde ruimte voor het wegwerpcluster.

**Geheugenbudget en stoppen (1.4.3).**
- **Geheugenbudget:** PostgreSQL 18 draait in de AIO met vaste, compacte limieten voor een
  4 GB-omgeving naast Emby, de vier forks en GPU-encodes (`shared_buffers = 64MB`,
  `effective_cache_size = 256MB`, `work_mem = 4MB`, `maintenance_work_mem = 32MB` / `64MB` tijdens
  de eenmalige omzetting, `max_connections = 30`, `wal_buffers = 4MB`, `max_wal_size = 512MB`,
  `autovacuum_max_workers = 2`, `jit = off`, `huge_pages = off`). Lokale meting: leeg ~32 MB,
  onder belasting ~38 MB gedeeld; doel in productie is onder ~150 MB RSS. Houd naast Emby en GPU-taken
  rekening met dit extra geheugengebruik en zet bij de eerste installatie geen te krappe containerlimiet.
- **Stoppen/bijwerken:** het TrueNAS Custom App-formulier biedt geen instelbare stoptermijn.
  Pauzeer daarom lopende encodes in de MediaGuard-UI voordat je stopt of bijwerkt. Vanaf 1.4.3
  werkt de bewaker binnen de standaard stoptijd van 10 s (budget 9 s): de app-diensten krijgen
  `SIGTERM`, PostgreSQL krijgt na ongeveer 3,5 s `SIGINT` (*fast shutdown*) en sluit schoon af;
  wat daarna nog loopt, krijgt aan het einde `SIGKILL`. Alleen bij Docker Compose/YAML kun je
  meer tijd geven: zet dan `stop_grace_period` (bijvoorbeeld `60s`) én `MG_STOP_TIMEOUT` op
  dezelfde waarde.

## 3. Poorten

| Poort (host) | Variabele | Container | Doel |
|---|---|---|---|
| 30080 | `MG_WEB_PORT` | mediaguard-web:3000 | de UI (de enige die je normaal opent) |
| 38989 | `MG_PORT_SONARR_SERIES` | sonarr-series:8989 | Sonarr-API voor Seerr |
| 38990 | `MG_PORT_SONARR_ANIME` | sonarr-anime:8989 | idem |
| 37878 | `MG_PORT_RADARR_FILMS` | radarr-films:7878 | Radarr-API voor Seerr |
| 37879 | `MG_PORT_RADARR_ANIMEFILMS` | radarr-animefilms:7878 | idem |

Core (8100), recovery (8100) en encoder (8000) hebben in de ontwikkelstack geen hostpoort.
Zie het [Custom App-formulier](../deploy/truenas/CUSTOM_APP.md#formulier) voor de AIO-poorten.

## 4. GPU in de lokale ontwikkelstack (Intel iGPU/Arc, QSV)

De encoder krijgt alleen het device `/dev/dri` en de groepen van de rendernodes; nooit
`privileged`.

1. Op de lokale ontwikkelhost:
   ```sh
   ls -ln /dev/dri                    # kolom 4 = numerieke groep van card* en renderD*
   stat -c '%g %G %n' /dev/dri/*      # zelfde, met groepsnaam
   getent group render video          # ter controle
   ```
   Typisch: `renderD128` → groep `render` (bijv. 107), `card0` → `video` (44).
2. Zet die getallen in de YAML: `group_add: ["${MG_RENDER_GID:-107}", "${MG_VIDEO_GID:-44}"]`
   → vervang de standaardwaarden 107/44 door jouw GID's.
3. Geen `/dev/dri` op de host (of geen GPU gewenst): verwijder de regel
   `devices: ["/dev/dri:/dev/dri"]`. De CPU-baan (SVT-AV1) werkt dan gewoon.
4. Controle na start: UI → Ruimte → kaart *Hardware*, Instellingen › Systeem & back-ups →
   *Technische details tonen* → Componenten → *encoder* → **Diagnose**, of
   `GET /api/v1/encoding/capabilities`: `lanes.gpu.enabled` is pas `true` na een geslaagde
   echte QSV-proefencode; anders staat de reden erbij (bijv. "renderD128 niet lees-/schrijfbaar
   (group_add render/video ontbreekt?)"). AV1-encode in hardware vraagt Intel Arc of nieuwer;
   UHD 770 kan geen AV1 encoderen.

## 5. Losse containers starten (referentie- en ontwikkelroute)

> **Alleen voor ontwikkeling en CI; op TrueNAS is de standaard Custom App altijd leidend.**
>
> **Waarschuwing:** de losse compose-route voert **geen automatische SQLite→PostgreSQL-omzetting en geen tokenpoort** uit (die zitten alleen in de AIO). Gebruik haar uitsluitend op **lege** test- of ontwikkelappdata; op bestaande appdata met `core/mediaguard.db` of `encode/app.db` starten core, recovery en encoder op een lege PostgreSQL-database. `mg_pgdata` is een apart Docker-volume buiten `MG_APPDATA` (valt dus buiten een snapshot of back-up van appdata), en compose gebruikt één dev-rol in plaats van de drie gescheiden AIO-rollen.

Gebruik de [ontwikkelinstellingen](../.env.example) met lokale testmappen voor `MG_APPDATA`,
`MG_WORK` en `MG_DATA_ROOT`. Aanvullende instellingen — waaronder de variabelen voor de
losse `postgres:18`-dienst (`MG_PG_IMAGE`, `MG_PG_DB`, `MG_PG_USER`, `MG_PG_PASSWORD`,
`MG_PG_DSN`) — staan in [`deploy/truenas/env.example`](../deploy/truenas/env.example). De
compose-definitie koppelt `mediaguard-core`, `mediaguard-recovery` en `mediaguard-encode` via
`MG_PG_DSN` aan de dienst `postgres` (eigen named volume `mg_pgdata`, healthcheck via `pg_isready`,
`stop_grace_period: 60s` en `stop_signal: SIGINT`). Zie
[README §9](../README.md#9-lokaal-starten-ontwikkeling) voor de lokale opdrachten. Lokaal kun je
de ontwikkelconfiguratie met
`docker compose --env-file .env -f deploy/truenas/compose.yaml config -q` controleren.

## 6. Upgraden

### 6.1 Alles-in-één (Custom App)

Volg [Back-up en upgrade](../deploy/truenas/CUSTOM_APP.md#back-up-en-upgrade).
Voor elke release vereist de publicatiepipeline een geslaagde rooktest op een gevulde
database en upgradebewijs vanaf de direct vorige release, inclusief terugzetten.
Zie `scripts/aio-smoke.py` en `scripts/upgradebewijs.py`.

## 7. Back-up en herstel

| Wat | Hoe | Herstel |
|---|---|---|
| Gehele appdata | periodieke ZFS-snapshots en replicatie van de appdata-dataset (Data Protection → Periodic Snapshot Tasks) | Stop MediaGuard en herstel de bijpassende snapshot én image volgens §8.1 |
| Core- en Encoder-DB (consistent, online) | automatisch dagelijks (`backup.daily_enabled`, `backup.retention_count` = 14) en handmatig in de UI als één `pg_dump -Fc`-momentopname (`mediaguard-<soort>-<tijd>.dump` + `.json`) in `${MG_APPDATA}/core/backups/`, met hersteltest in een geïsoleerd wegwerpcluster op `/work` | UI → Instellingen › Systeem & back-ups → Back-ups → ⋮ → *Herstellen* (zet de dump of een oude `.db`-back-up klaar voor de volgende start; zie [Dataherstel](DATA_RECOVERY.md)) |
| Vooraf bij PG-migraties | verplichte pre-update-dump (`mediaguard-update-<tijd>.dump`, laatste 3 bewaard) vóór openstaande PG-migraties; bij fout starten geen migraties | via dezelfde terugzetactie in de UI of `mediaguard.pg.status` |
| Forks | native Sonarr/Radarr-back-ups in `${MG_APPDATA}/<instantie>/Backups/` | Sonarr/Radarr → System → Backup → Restore |
| Sleutels | `${MG_APPDATA}/secrets/` en `core/secret.key` | zitten in de snapshot; zonder `secret.key` zijn de in de UI ingevoerde geheimen niet te ontsleutelen |
| Originelen na AV1-vervanging | Standaard onder `/data/.mediaguard-quarantine` per bibliotheekroot (`library_root`), of in `/work/quarantine` (`central`). Het journaal staat in appdata. | Neem de gebruikte datasets mee in dezelfde [herstelset](../deploy/truenas/CUSTOM_APP.md#back-up-en-upgrade). Herstel een origineel via **Ruimte → Terugzetten**. Zie [Dataherstel](DATA_RECOVERY.md). |

De appdata-dataset bevat sleutels: bewaar replica's en exports net zo zorgvuldig als
wachtwoorden.

## 8. Rollback van de app-versie

### 8.1 Alles-in-één (Custom App)

Volg [Terugzetten na een mislukte upgrade](../deploy/truenas/CUSTOM_APP.md#terugzetten-na-een-mislukte-upgrade)
en [BIJWERKEN.md](../deploy/truenas/BIJWERKEN.md):
- Vanuit **1.4.x** (1.4.3) met behoud van in 1.4.x opgebouwde voortgang kan je uitsluitend terug naar **1.3.8** (AIO) via **Instellingen › Systeem & back-ups → Terug naar 1.3.x voorbereiden**. Zonder die export start 1.3.8 veilig alleen-lezen vanwege het omzettingstoken.
- Naar **1.2.2** (en oudere `1.3.x` zonder tokenwacht) geldt uitsluitend route (a): zet de snapshotklonen van vóór de upgrade terug op de oude image + digest (alle voortgang sinds de upgrade vervalt dan; Emby blijft op zijn actuele bibliotheek).

Als de kern of de AV1-engine in de huidige bronstand een onbekende schemaversie vindt,
meldt de web-URL dat een bijpassende versie of herstelset nodig is. MediaGuard
pauzeert de automatische acties en weigert nieuwe downloads. De database-inhoud
blijft bewaard. Bij een teruggezette of onbekende SQLite-stand (vóór omzetting) kunnen bij het
lezen van een actief SQLite-journaal de hulpbestanden `-wal` en `-shm` naast de database
ontstaan of wijzigen; ná omzetting naar 1.4.0 opent 1.4.0 de live SQLite nooit meer.

## 9. Verwijderen zonder media te raken

Bewaar de datasets en herstelpunten bij het verwijderen van de app. Behoud beide
gebruikte quarantainelocaties, de mediabibliotheek, downloads en de bestaande mediaserver.

## 10. Echte NAS

Formulier, ACL-editor, GPU-doorgifte, snapshot-terugzetting en registry-login zijn
**NIET GEVALIDEERD (echte NAS)**. Zie de [Custom App-gids](../deploy/truenas/CUSTOM_APP.md).

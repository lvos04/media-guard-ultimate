# MediaGuard installeren als standaard Custom App

**NIET GEVALIDEERD (echte NAS).** De gebruiker controleert het formulier en de installatie in
STAPPEN_P6.md, onderdeel N-P6-05.

## Vooraf

- Een TrueNAS-installatie gebruikt **altijd** deze standaard **Custom App** (het alles-in-één-image
  met webinterface, core, recovery, PostgreSQL 18, AV1-encoder en de vier forks samen). De
  losse `compose.yaml` is uitsluitend bedoeld voor ontwikkeling en CI.
- Bevestig de TrueNAS- en ix-app-versie (D01). Het hieronder beschreven formulier hoort
  bij ix-app 1.4.8, waarvan de [app-metadata een minimum van TrueNAS SCALE 24.10.2.2 opgeeft](https://github.com/truenas/apps/blob/f142a16a1e15da5f8517658f5a9ad34400972fc4/ix-dev/stable/ix-app/app.yaml).
- Bevestig de drie mounts (`/config`, `/work`, `/data`) en de datasets die er werkelijk onder liggen (D02), plus
  de vrije hostpoorten (D03):
  - **Rechten (preset *Apps* + *Strip ACL*):** gebruik voor nieuwe configuratie- en werkdatasets
    **Datasets → Add Dataset** met de preset **Apps**. Open daarna **Edit Permissions**, kies
    **Strip ACL** (recursief) en zet eigenaar én groep op **apps (568)**. PostgreSQL 18 eist
    privé-rechten (`0700`) op `/config/core/postgres/18/data` en `0600` op de wachtwoordbestanden
    onder `/config/secrets/`. Met een geërfde ACL weigert `chmod` en wacht de bewaker
    (`RightsWait`) op de probleempagina met een Strip ACL-instructie.
  - **Vrije ruimte op `/config` én `/work`:** reken op appdata (`/config`) op ruimte voor het
    PostgreSQL 18-cluster, de onaangeroerde SQLite-bron (`core/mediaguard.db` en `encode/app.db`),
    de ruwe bronset vóór omzetting (`core/backups/voor-omzetting/`) en de PG-dumps
    (`core/backups/*.dump`, pre-update-dumps en herstelbundels). Bij een eenmalige omzetting vanaf
    1.3.x eist de bewaker op `/config` minimaal `3 × (bron + WAL) + 512 MB + 1 GB` vrij (plus
    `1 × (bron + WAL)` zolang nog geen bronset gemaakt is; bij ~630 MB database dus minstens ~4 GB
    vrij). Op `/work` eist de omzetting minimaal `1,2 × (bron + WAL)` voor de tijdelijke
    werkkopie (`/work/mediaguard-omzetting/`) en gebruikt de hersteltest van back-ups een
    wegwerpcluster onder `/work/mediaguard-hersteltest/` (minimaal `1,3 × database_size + 256 MB`
    vrij), naast de encoder-pauzebodem (standaard 150 GB) en de grootste te hercoderen bron.
  - **Geheugenbudget:** PostgreSQL 18 draait in de AIO met krappe geheugeninstellingen
    (`shared_buffers = 64MB`, `effective_cache_size = 256MB`, `work_mem = 4MB`,
    `max_connections = 30`, `jit = off`; ~32 MB leeg, ~38 MB gedeeld onder belasting, doel
    `< ~150 MB` RSS), zodat de hele app binnen de 4 GB-omgeving naast Emby en GPU-encodes blijft
    passen. Houd bij resourcelimieten rekening met deze ~40–150 MB extra t.o.v. 1.3.x.
  - **Bestaande media:** pas rechten nooit blind recursief toe op bestaande media; behoud de
    bestaande groepstoegang of geef `apps` toegang op `media/` en `downloads/`. Koppel de
    bestaande mediadataset aan `/data` en behoud de mappen, namen, shares en mounts van
    de mediaserver. Stel in MediaGuard en de forks de bijbehorende paden onder `/data`
    in. Controleer vóór en na de koppeling dat Emby een bestaande titel via hetzelfde
    pad afspeelt. Hardlinks vereisen media en downloads op hetzelfde bestandssysteem.
    Laat de bestaande indeling intact als dat anders is en controleer de padkoppelingen
    voordat je overgaat. Houd cache en staging op dezelfde werkdataset.
- Voor een draaiende installatie volg je eerst [Een bestaande MediaGuard bijwerken](BIJWERKEN.md).
  Dat draaiboek bevat de inventaris, nulmeting, de eenmalige omzetting naar PostgreSQL 18 en de terugweg.
- Gebruik de gepubliceerde AIO van MediaGuard 1.4.2 (`1.4.2-aio@sha256:f810bb513107014757d566c306b204be6134a7658e2048a467cb2cd5284f839d`,
  gelijk aan `digests.json` van release `v1.4.2`) en lees `upgradebewijs.md` voor de overgang vanaf 1.2.2, 1.3.6 en 1.3.8.
  Laat RPO en RTO (D16) open tot de beheerder de hersteldoelen heeft vastgesteld.
  [Release v1.4.2](https://github.com/lvos04/media-guard-ultimate/releases/tag/v1.4.2) · [Installatiemanifest](../manifest/mediaguard.manifest.yaml)

## Formulier

Open **Apps → Discover Apps → Custom App**. Bij een upgrade van een bestaande standaard
Custom App open je die met **Edit** en behoud je de naam, mounts en eerder bevestigde
instellingen. Als die app **Host Network** gebruikt, behoud je die keuze en laat je de
poortkoppelingen leeg. Een netwerkwijziging vraagt een aparte controle van alle koppelingen.

Draait MediaGuard nog als losse containers, oefen de overstap en terugval eerst op
[afgeschermde datasetkopieën](#afgeschermde-proefkopie). Gebruik voor de proef eigen klonen. Volg bij de echte overstap het
[pad voor een bestaande installatie](BIJWERKEN.md#3-kies-het-pad-voor-de-gevonden-installatie).
De oude app blijft als terugval gestopt zodra de vervangende app de datasets gebruikt.

| Sectie | Veld | Waarde |
|---|---|---|
| Application Name | | `mediaguard` bij een eerste installatie. |
| General | Notes | Optioneel. Leg hier geen aanmeldgegevens vast. |
| Image Configuration | Repository | `ghcr.io/lvos04/mediaguard-core` |
| | Tag | `1.4.2-aio@sha256:f810bb513107014757d566c306b204be6134a7658e2048a467cb2cd5284f839d`. Weigert het formulier het digestdeel, vul dan `1.4.2-aio` in. Controleer in beide gevallen de opgehaalde digest bij **Na het opslaan**. |
| | Pull Policy | *Pull the image if it is not already present on host*. |
| Container Configuration | Hostname / Entrypoint / Command | Leeg bij een eerste installatie. |
| | Timezone | De bevestigde tijdzone. |
| | Environment Variables | Leeg bij een eerste installatie, tenzij je bij automatische Seerr-inrichting over bridge `MG_HOST` nodig hebt. Vul dan het bevestigde adres in waarop Seerr de fork-API's bereikt. Voer koppelingen en inloggegevens later in MediaGuard zelf in. |
| | Restart Policy | *Unless Stopped*. |
| | Stop Grace Period | **60** seconden (zodat de bewaker eerst de diensten stopt en PostgreSQL daarna via `SIGINT` netjes kan checkpointen en afsluiten vóór een harde kill; pas bij een afwijkende waarde eventueel ook `MG_STOP_TIMEOUT` aan). |
| | Disable Builtin Healthcheck / TTY / Stdin | Uit. |
| | Devices | Leeg. Gebruik de GPU-keuze onder **Resources Configuration**. |
| Security Context Configuration | Privileged | Uit. |
| | Capabilities | Voeg niets toe. |
| | Custom User | Uit. De appdiensten (inclusief PostgreSQL 18) gebruiken 568:568. De bewaker geeft na de opslagvoorbereiding zijn rootrechten op en draait web met een aparte UID (65534) met beperkte rechten. |
| Network Configuration | Host Network | Uit bij een eerste installatie. |
| | Ports → Add | TCP, containerpoort → hostpoort: `30080 → 30080` (web en API), `38989 → 38989` (Sonarr Series), `38990 → 38990` (Sonarr Anime), `37878 → 37878` (Radarr Films), `37879 → 37879` (Radarr Animefilms). Bevestig dat de poorten vrij zijn vóór het opslaan. |
| Portal Configuration | Add | Naam **MediaGuard**, HTTP, hostpoort van web en pad `/`. Gebruik de host van de app. |
| Storage Configuration | Add → Type | Maak drie **Host Path**-koppelingen. Laat **Read Only** uit. Regel de dataset-ACL vooraf via **Datasets** (*Apps*-preset + **Strip ACL**, eigenaar `apps:apps` / `568`). |
| | Mount Path / Host Path | `/config` → kies de appdata-dataset, bijvoorbeeld `/mnt/<POOL>/apps/mediaguard` (bevat vanaf 1.4.0 ook het PostgreSQL-cluster, SQLite-bron en dumps; zorg voor voldoende vrije ruimte). |
| | Mount Path / Host Path | `/work` → kies de werkdataset, bijvoorbeeld `/mnt/<POOL>/mediaguard-work` (nodig voor encoderstaging, de eenmalige omzettingskopie én het wegwerpcluster van back-uphersteltests). |
| | Mount Path / Host Path | `/data` → kies de bestaande dataset met media en downloads, bijvoorbeeld `/mnt/<POOL>/data`. Behoud alle bestaande mediapaden aan de hostkant. |
| Resources Configuration | Enable Resource Limits | Uit bij een eerste installatie (of houd bij handmatige limieten rekening met PostgreSQL 18 binnen het 4 GB-budget naast GPU-taken). Behoud eerder vastgelegde limieten bij een upgrade als die ruim genoeg zijn. |
| | GPU Configuration | Standaard uit. Gebruik Intel-render uitsluitend na bevestiging van D08. Met **Passthrough available (non-NVIDIA) GPUs** geeft het beschreven formulier alle beschikbare niet-NVIDIA-GPU's door. MediaGuard neemt de rendergroepen over bij de standaardstart. Controleer de toegang via *Ruimte → Hardware*. |

Gebruik een vertrouwd lokaal netwerk. Is aanmelding bij het register vereist, stel die
uitsluitend in bij **Apps → Configuration → Manage Container Image Registries** met
alleen leesrechten voor pakketten. Registry-login en GPU-doorgifte zijn **NIET GEVALIDEERD (echte NAS)**.

### Bezette forkpoort

Volg bij een bestaande installatie eerst de back-upstappen hieronder.
Kies een vrije, unieke poort en stel die voor dezelfde fork in als luisterpoort,
containerpoort én hostpoort. Voor Sonarr Series doe je dat via `MG_PORT_SONARR_SERIES`
in **Environment Variables** en het bijbehorende poortpaar onder **Network
Configuration**. Voor de overige forks gebruiken dezelfde stappen
`MG_PORT_SONARR_ANIME`, `MG_PORT_RADARR_FILMS` of `MG_PORT_RADARR_ANIMEFILMS`.
Bij **Host Network** stel je alleen de luisterpoort in en laat je de poortkoppelingen
leeg. `MG_HOST` bevat de hostnaam waarop Seerr de fork bereikt.
Sla het formulier op en start de app als die gestopt is.

Bij een bestaande installatie pas je onder **Instellingen → Instanties → Beheren**
de **Interne URL** van die fork aan naar dezelfde poort op de interne host en de
**URL voor Seerr** naar dezelfde poort op de voor Seerr bereikbare host. Controleer
de verbinding met de fork. Als Seerr die instantie al gebruikt, wijzig je onder
**Instellingen → Services** in Seerr de bestaande serververmelding. Behoud de
standaardrol, profielen en rootmap. Test de nieuwe verbinding daar vóór het
opslaan. Controleer daarna in MediaGuard **Seerr-routetest → Test alle routes**.

Bij alleen een bezette webpoort volstaat in bridge-modus een vrije hostpoort met
dezelfde containerpoort voor web en de aangepaste portal.

## Na het opslaan

1. Controleer de opgehaalde registerdigest tegen het releasebewijs. Lees voor de gekozen
   repository en tag `repo_digests` uit de alleen-lezen methode `app.image.query`
   met de [TrueNAS WebSocket Client](https://github.com/truenas/api_client), passend
   bij de TrueNAS-versie. Stop bij een afwijking of ontbrekende teruglezing.
2. Controleer de ingebouwde healthcheck en het opstartlog. De healthcheck
   verlaagt eerst haar rechten naar 568:568, zet zij
   `no_new_privs` en controleert zij het verse bewakerstatusbestand én de interne
   readiness van de kern. Er is bij een rootstart een kort venster vóór de rechtenwissel.
   Blijft poort 30080 een probleempagina tonen over rechten op `/config/core/postgres`,
   controleer dan of **Strip ACL** met eigenaar `apps (568)` is uitgevoerd; de bewaker herhaalt
   de controle elke 30 seconden vanzelf.
   De externe monitor gebruikt op de webpoort
   `GET /readyz`, verwacht HTTP 200 en hanteert 10 seconden time-out en 30 seconden
   interval. Controleer na terugval naar `1.3.8-aio` (met export) of `1.2.2-aio` (snapshotklonen) de appstatus, de portal en
   **Instellingen › Systeem & back-ups → Componenten**.
3. Maak bij een eerste installatie direct in MediaGuard de beheerder aan. Controleer
   dat het installatiescherm sluit en dat opnieuw inloggen werkt. Configureer de
   koppelingen daarna in MediaGuard en begin met controleren en vergelijken.

## Afgeschermde proefkopie

1. Bereid een aparte TrueNAS-proef-VM voor met de benodigde formuliercatalogus en
   beide gecontroleerde images in de lokale image-opslag. Plaats de VM **vóór het
   importeren van de datasetkopieën en vóór de eerste start** op een intern virtueel
   netwerk zonder uplink, router, productienetwerk, productie-DNS of toegang tot het
   internet. Gebruik geen bridged of NAT-adapter naar buiten en koppel uitsluitend
   proefdatasets. Beheer de VM vanaf de console of een proefbrowser op dat interne
   netwerk. Controleer de isolatie in de hypervisor en toets vanaf het proefnetwerk
   met een lokale testdienst aan de afgesloten kant dat die onbereikbaar is. Bij
   een bereikbare dienst of twijfel blijft de proefapp gestopt.
2. Kies voor de proefapp bij **Pull Policy** de optie **Never pull an image** en
   start de proefkopie binnen die afscherming. De gekopieerde appdata kan nog
   bestemmingen en sleutels bevatten van MediaGuard, de forks en de encoder.
   Vervang via de betreffende instellingen de koppelingen, inclusief webhooks,
   indexers, downloadclients en mediaservers, door lokale testdiensten met
   testgegevens of schakel de koppeling uit. Controleer de ingestelde adressen
   en bereikbaarheid vanuit de proefomgeving. Houd het netwerk gedurende de hele
   proef afgeschermd, ook bij het terugzetten van een snapshot met oude koppelingen.
3. Vergelijk op de kopie de MediaGuard-voortgang en het hersteljournaal met het
   herstelpunt. Controleer per herstelbaar origineel dat het geregistreerde
   quarantainebestand op het verwachte pad staat en overeenkomt met de vastgelegde
   grootte en, indien vastgelegd, SHA-256. Leg bij originelen zonder geregistreerde
   SHA-256 vóór migratie de checksum vast en vergelijk die met de snapshotkopie.
   Oefen gericht herstel op de kopie en controleer ook de bijpassende
   vorige image, inloggen en de koppelingen naar de testdiensten.

## Back-up en upgrade

Volg voor een bestaande installatie de [nulmeting en herstelset](BIJWERKEN.md#2-leg-de-nulmeting-en-de-herstelset-vast) en kies daarna het updatepad voor het bestaande app-type. De vorige repository, tag en opslagindeling bepalen welke wijziging veilig is.

## Terugzetten na een mislukte upgrade

Bewaar het nieuwere werk en selecteer de vorige repository én tag. **Vanuit een draaiende 1.4.x naar 1.3.8 gebruik je eerst route (b) via de export** ([Terug naar 1.3.x voorbereiden](BIJWERKEN.md#3-kies-het-pad-voor-de-gevonden-installatie)), zodat de in 1.4.x opgebouwde voortgang behouden blijft; snapshotklonen (route a) zijn alleen bedoeld voor terug naar 1.2.2 of 1.3.0–1.3.7, of wanneer PostgreSQL niet bruikbaar is. Gebruik na een migratie de bijpassende snapshotklonen voor de oude app en houd Emby op de actuele bibliotheek. [Terugweg met controle van voortgang en originelen](BIJWERKEN.md#5-terug-via-de-vorige-image-en-snapshotklonen)

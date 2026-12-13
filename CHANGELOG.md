# Changelog

## 1.4.11 — 2026-12-13

- **AV1-autopilot en lopend plan weer één bron van waarheid.** Op 13 december stond plan 14
  stil: 714 van de 735 AV1-items op `encode_skipped` ("Eerder al aangeboden…"), terwijl de
  autopilot elke ronde 0 kandidaten vond met lege banen. Het plan liet deze bestanden aan de
  autopilot over, maar de autopilot sloot ze voor altijd uit: elke afgekeurde, teruggezette,
  afgebroken of te trage encode, elk ooit geplaatst of lopend resultaat in de geschiedenis en
  elke opgebruikte reeks herkansingen gaf de status 'blocked' of 'final', die nooit verliep.
  Nu leest de autopilot eerst de open AV1-items van lopende plannen (ook `encode_skipped`,
  `blocked`, `encode_failed`) en biedt elk bestand aan dat niet bezig is, niet in backoff zit
  en niet definitief is afgekeurd. Het planitem gaat mee naar `encode_submitted` en volgt de
  job daarna tot `encode_done` of een eindstatus; het aantal `encode_skipped` daalt dus.
- **Eindige exponentiële backoff.** Mislukt, onderbroken of door MediaGuard zelf afgebroken,
  door MediaGuard afgekeurd (ook de oude `rejected`-jobs uit 1.4.3), teruggezet na activatie of
  te traag: opnieuw na 24 u, 48 u, 96 u en daarna elke 7 dagen. Drie keer achter elkaar
  teruggezet na activatie is definitief (`ROLLED_BACK_FINAL`), zodat dezelfde afkeuring zich
  niet elke week stil herhaalt. Een bron die bij de encoder niet meer bestond krijgt backoff
  met de reden "Bron was niet meer aanwezig". Een onderbroken encode krijgt eerst 15, 30 en 60 minuten, ook
  begrensd op 7 dagen; een lock of een tijdelijk onbereikbare encoder houdt een bestand kort
  tegen (1 uur, 15 minuten). Herhaalde poortweigeringen in `encoding_autopilot_skips`
  (identiteit, encoderfout, onleesbaar) verdubbelen tot 7 dagen; oude rijen (bijvoorbeeld de 30
  dagen voor "al AV1") gelden hooguit 7 dagen na hun laatste wijziging. Er is geen
  schemawijziging: de PostgreSQL-export naar 1.3.8 blijft ongewijzigd werken.
- **Definitief afgekeurd los van mislukt en bezig.** Alleen een bewuste afkeuring is
  definitief: kwaliteit onder de grens (VMAF/SSIM, videobitrate onder de ondergrens), te
  weinig besparing, door de gebruiker afgewezen ("Origineel houden") of afgebroken
  ("Afbreken" in de wachtrij, ook als de encoder daarbij geen reden meegeeft). Een mislukte
  kwaliteitsmeting is geen oordeel en krijgt backoff. Een mislukte handmatige proefkopie of
  DV-test wordt nooit automatisch een gewone encode met vervanging. Per bestand tonen API en webinterface `code`, `reason_nl`,
  `attempts`, `retry_after`, `permanent` en `disposition`.
- **Opnieuw aanbieden.** De AV1-wachtrij heeft een inklapbare kaart "Wacht op de autopilot"
  met het aantal in backoff en het vroegste tijdstip, en per bestand pad, reden, pogingen,
  volgende poging en of het backoff of definitief is. "Opnieuw aanbieden" werkt per bestand
  en in bulk (selectie). Nieuw: `GET /api/v1/encoding/autopilot/backoff` (kijker) en
  `POST /api/v1/encoding/autopilot/requeue` (operator, auditregel
  `encoding.autopilot_requeue`, wist backoff, definitieve afkeuring, poortweigering en zet
  open planitems terug op `planned`; met `run_now` meteen een ronde). Opnieuw aanbieden gebeurt
  in één transactie buiten de event loop (alles of niets), er loopt nooit meer dan één
  autopilotronde tegelijk, en de kaart vergrendelt alle knoppen zolang een actie loopt.
- **Onleesbare bestanden.** Een ffprobe-fout van de encoder op één bestand (404, 422, buiten
  de mediaroots) heet nu `UNREADABLE_SOURCE` in plaats van `ENCODER_UNAVAILABLE`. De ronde gaat
  door met de overige bestanden, het planitem gaat meteen naar `encode_skipped` met de actuele
  reden en backoff in plaats van stil op `blocked`, en per ronde krijgen hooguit 10 bestanden
  een diagnose (bestaat het, grootte, ffprobe-uitvoer). Elke diagnose draait in een eigen
  werkdraad met een harde wachttijd van 25 s per bestand en 60 s voor de hele ronde; een
  hangende share geeft "geen antwoord binnen 25 s (share hangt?)" en bevriest niets. Leest
  MediaGuard het bestand zelf wél (ontbrekende mount, pad buiten de mediaroots of rechten van
  de encoder), dan krijgt alleen dat bestand code `ENCODER_UNREADABLE`: een wachttijd van 1 uur
  zonder verdubbeling. Bestanden worden daarvoor gegroepeerd per bibliotheekwortel (hoofdmap
  uit Sonarr/Radarr of `MG_LIBRARY_ROOTS`), anders per mount met de eerste map eronder, anders
  per map. Eén map per film (Radarr) op een mount die de encoder mist, is zo één groep. Eén
  vreemd bestand legt zijn groep niet stil; vanaf twee zulke bestanden in dezelfde groep slaat
  de ronde de rest van die groep over, en zolang die rijen gelden, biedt de autopilot geen
  bestanden uit die groep aan: hooguit twee pogingen per groep per uur, en een grote map
  vooraan vult nooit het kandidatenvenster. Bestanden uit andere groepen gaan gewoon door, ook
  met één vrije plek. Zo legt één map of mount nooit de hele AV1-autopilot stil. Het geval is
  zichtbaar in de melding ("onleesbaar voor de encoder, wel voor MediaGuard"), in de
  backofflijst, in het open planitem van dat bestand en in de oorzaak van de waakhond, die ook
  de wachtende bestanden van die groep als "onleesbaar voor de encoder" telt. Het telt niet als
  "baan vol". Pas als bestanden uit drie verschillende groepen achter elkaar onleesbaar zijn
  zonder dat MediaGuard een defect ziet, ligt het aan de encoder zelf (kapotte ffprobe,
  ontbrekende encoder-mounts). Dan krijgen ze een wachttijd van 15 minuten zonder
  verdubbeling, stopt de ronde, en volgt een eigen melding ("De encoder leest geen enkel
  bestand, terwijl MediaGuard ze wel kan lezen of er geen defect in ziet"). Die verdwijnt
  vanzelf zodra er weer een encode is ingediend of een ronde zonder die stop volledig doorloopt.
  Voor de onleesbare bestanden komt één gegroepeerde melding, bijgewerkt als de lijst verandert
  en pas opgelost na een volledige ronde. Is de encoder echt weg, dan blijft het planitem gepland
  en stopt de ronde zoals voorheen. Een gelukte indiening wist de poortweigering van dat
  bestand, zodat een latere weigering weer bij de eerste wachttijd begint.
- **Waakhond voor lege rondes.** Instelling `encoding.autopilot_empty_rounds_alert`
  (standaard 3, minimaal 1): na zoveel rondes zonder kandidaten terwijl een lopend plan open
  AV1-items heeft en de autopilot aan staat zonder blokkade, volgt één melding met de oorzaak
  (aantal in backoff met het vroegste tijdstip, definitief afgekeurd, onleesbaar). Opgelost
  zodra er weer kandidaten zijn, het plan geen open AV1-items meer heeft of de autopilot wordt
  uitgezet. Werk dat alleen op een volle baan of de encoder wacht, telt niet als lege ronde.

## 1.4.10 — 2026-12-12

- **Een hangende downloadmap bevriest MediaGuard niet meer.** Op 12 december hing de kern ruim
  40 s: het downloadherstel doorzocht `/data` synchroon op de event loop terwijl een share niet
  reageerde, waardoor alle `/api/v1/*`-verzoeken 502 gaven en de webinterface overal "Onbekend"
  toonde. Elke blik op het bestandssysteem bij het vertalen van downloadpaden (map bestaat?,
  maplijst, items tellen, download aanwezig?, prullenbak aanwezig?) draait nu in een eigen
  werkdraad met een harde wachttijd van 5 s per pad (gemeten vanaf het moment dat de draad
  start) en 30 s per vertaalronde. Het terugzetten uit de prullenbak zelf draait daarna in een
  werkdraad waarop de ronde wacht, zodat een verplaatsing nooit half wordt losgelaten. De
  downloads van één herstelronde worden hooguit 120 s verwerkt (gerekend vanaf na het ophalen van
  de Sonarr/Radarr-historie); de tussenstand blijft bewaard. Hooguit 8 werkdraden tegelijk, en
  per hangende mount (NFS/SMB-share uit `/proc/self/mountinfo`) hooguit één: zolang die draad
  niet terug is, worden alle paden op die share direct overgeslagen, zodat gezonde shares en
  downloads gewoon doorgaan. Het zoeken onder `/data` slaat de bibliotheekmappen over (een
  downloadmap daarin wordt toch geweigerd; een basismap zelf wordt nooit overgeslagen, en vindt
  het zoeken niets, dan volgt één poging zonder overslaan) en stopt na 5000 mappen; dat staat dan
  ook in de melding. Een losse submap zonder leesrecht wordt tijdens het zoeken stil
  overgeslagen.
- **Overslaan en melden in plaats van wachten.** Een pad dat niet op tijd antwoordt of
  onbereikbaar is (gestopte app, hangende NFS/SMB-share, rechtenfout `EACCES`, verlopen
  NFS-handle `ESTALE`, `EIO`) wordt overgeslagen; de overige downloads gaan gewoon door. Alleen
  een pad dat echt niet bestaat telt als "bestaat niet". Een share met een time-out wordt
  5 minuten direct overgeslagen. Het pad en de reden staan in het logboek, bij het downloadherstel
  (`path_issues`, `errors`) en in het opruimrapport, en er komt één samengevoegde melding
  "Downloadmap reageert niet". Paden die alleen door het rondemaximum niet meer aan de beurt
  kwamen, krijgen de soort `round_limit` en geven die melding niet. Downloads onder een
  overgeslagen map (zowel het pad van de downloadclient als het vertaalde lokale pad) worden die
  ronde niet aangeraakt: niet weggegooid en niet als "niet te herstellen" vastgelegd.
- **Herstelronde buiten de event loop.** De achtergrondlus en de handmatige start
  (`POST /api/v1/downloads/recovery/run`) draaien de ronde via de vaste rondedraad
  (`taskwatch.off_loop`). Opruimer en herstel sluiten elk hun eigen qBittorrent-verbindingen op
  hun eigen event loop. Het plannen van de opruimer wacht hooguit 10 minuten op de downloadmappen
  en haalt dan niets weg.
- **Gezondheidscontrole los van achtergrondtaken.** `/healthz` doet geen I/O: het leest alleen de
  bekende alleen-lezen-stand en antwoordt direct op de event loop. `/readyz` leest de
  meegeleverde migraties één keer en doet de schemacontrole en de migratiecontrole samen op een
  eigen minipool van twee draden binnen één grens van 2 s, los van de gewone threadpool.

## 1.4.9 — 2026-12-12

- **Geen vals conflict meer na een herstart of stroomstoring.** ZFS geeft een dataset na elke
  herstart een nieuw apparaatnummer (`st_dev`). De SQLite-identiteit telt dat nummer niet meer
  mee: alleen inode, grootte en wijzigingstijd (`sqlite_identiteit_gelijk`). Wijkt alleen het
  apparaatnummer af, dan werkt MediaGuard het token in `core.pg_meta` en de twee tokenbestanden
  zelf bij (logregel "SQLite-apparaatnummer (st_dev) bijgewerkt na herstart; bestanden
  ongewijzigd") en start op PostgreSQL; een openstaande export wordt met de nieuwe identiteit
  ingetrokken. Een echte wijziging (inode, grootte, wijzigingstijd, bestand weg of nieuw) blijft
  een conflict. Het tokenformaat blijft gelijk; een keuze van vóór de herstart blijft geldig.
- **Kiezen op de probleempagina.** Bij een conflict of probleem met keuzes toont de probleempagina
  per keuze wat er bewaard blijft en waar kopieën heen gaan, met een formulier. Aanmelden gaat met
  een actieve MediaGuard-beheerder uit `core.users` zonder tweestapsverificatie (2FA wordt nooit
  omzeild). Heeft elke beheerder 2FA aan, is PostgreSQL onleesbaar of is er nog geen beheerder, dan
  met een eenmalige herstelcode: die staat één keer per conflict in het containerlog zodra de
  bewaker de keuzes toont, en blijft geldig zolang het conflict hetzelfde is. Bevestigen kan alleen
  rechtstreeks vanaf het lokale netwerk: een verzoek via de Cloudflare-tunnel of een proxy
  (`CF-Connecting-IP`, `X-Forwarded-For`, `Forwarded`, `X-Real-IP`) krijgt HTTP 403. `sqlite` en
  `cluster-weggooien` vragen om de keuzenaam over te typen. Beveiligd met een CSRF-token per
  conflict (zelfde soort, keuzes, database en SQLite-bestanden), Origin/Referer- en
  Sec-Fetch-Site-controle (`Referrer-Policy: same-origin`), maximaal 4 KiB per verzoek, hooguit 5
  mislukte pogingen per minuut per adres en strikte beveiligingskoppen. De pagina blijft HTTP 503
  geven. Na een keuze beslist de bewaker direct, zonder de pauze van 30 s af te wachten.
- **Melding met het exacte commando.** Elke melding met keuzes noemt de webpagina en het commando
  in de container-shell, bijvoorbeeld
  `/opt/venv/bin/python -m mediaguard.pg.status kies pg --bevestig`.

## 1.4.8 — 2026-12-12

- **AV1 wacht nooit meer op downloads.** Elk optimalisatieplan heeft twee eigen banen: de
  AV1-omzetting (job "Optimalisatieplan: AV1-omzetting") kijkt alleen naar de encodergrenzen, het
  zoekwerk naar de downloadgrens. Een plan van vóór deze versie krijgt de AV1-baan vanzelf, zonder
  herstart. De oude instelling `optimization.max_concurrent_encodes` remt niets meer af.
- **Downloadgrens instelbaar, ook continu.** Continu optimaliseren volgt
  `optimization.max_active_downloads` (minstens 1) in plaats van een vaste grens van 10. De
  planpagina toont de echte grens, de encoderbanen (GPU/CPU) en per baan de wachtreden.
- **Downloadteller volgt de echte wachtrij.** Het aantal lopende downloads komt nu uit de live
  wachtrijen van Sonarr/Radarr en SABnzbd/qBittorrent, niet meer uit de eigen grab-administratie
  van de laatste 24 uur. Handmatig geïmporteerde of verwijderde downloads tellen dus direct niet
  meer mee ("er lopen al 10 downloads" terwijl er 8 liepen), ook niet voor de schijfruimte: die
  rekent met de echte openstaande bytes. Een net verstuurde zoekopdracht telt alleen de eerste 10
  minuten mee zolang zijn download nog niet in de wachtrij staat, zodat een ronde niet in één keer
  tientallen zoekopdrachten verstuurt. Pas als geen enkele Sonarr/Radarr-instantie en geen
  downloadclient antwoordt, valt MediaGuard terug op de eigen administratie.
- **Vastgelopen imports houden geen plek bezet** en worden slim afgehandeld: een als verkeerde
  aflevering geweigerde download wordt eerst via Sonarr's scene-/absolute nummering of TheXEM aan
  de juiste aflevering gekoppeld (alleen bij zekerheid); anders gaat de release op de blocklist
  van MediaGuard én Sonarr/Radarr, wordt de download verwijderd en zoekt MediaGuard één keer
  opnieuw (zonder dat Sonarr/Radarr daarnaast zelf zoeken). De opruimer mag blijvend geweigerde
  downloads na de ingestelde termijn weggooien; het herstelvangnet importeert ze nooit alsnog.
- **Twee wachttijden.** Nieuwe instelling "Wachttijd geblokkeerde import (uur)"
  (`imports.blocked_after_hours`, standaard 2 uur) voor geblokkeerde imports zoals een verkeerde
  aflevering. "Wachttijd vastgelopen download" (`imports.stuck_after_hours`) staat weer op
  standaard 6 uur en geldt voor andere vastgelopen downloads en voor dode torrents.
- **Dode torrents zonder seeders worden vervangen.** Een torrent die op 0% staat zonder seeders
  en zonder bronnen telt na `imports.stuck_after_hours` niet meer als lopende download. Daarna
  zet MediaGuard de release op de blocklist, haalt hem weg (uit Sonarr/Radarr, of rechtstreeks uit
  qBittorrent als alleen de client hem nog kent, zonder bestanden te wissen), geeft 48 uur
  voorrang aan Usenet voor dat item (torrents zonder seeders worden dan geweigerd) en zoekt één
  keer opnieuw, met één melding. Nooit bij de eerste waarneming: MediaGuard moet de torrent zelf
  over minstens twee controles, minstens een uur (of de wachttijd als die korter is) achter
  elkaar dood hebben gezien, en de totale leeftijd (uit qBittorrent, anders de eerste waarneming)
  moet de wachttijd halen. Komen er tussendoor bronnen terug, dan begint de klok opnieuw. Een
  torrent die al uren vastzit wordt zo binnen ongeveer een uur na de update vervangen; een
  herstart, wachtrij of tijdelijk weggevallen tracker leidt nooit tot verwijderen.
- **Identiteitscontrole kent afleveringstitels.** Is het titelsegment van de bestands- of
  releasenaam (na `SxxEyy`/`1x02`/`- 403`, vóór kwaliteits- en brontags) exact gelijk aan de
  onderscheidende afleveringstitel en klopt het nummer strikt (zelfde seizoen en aflevering,
  scene- of absolute nummer, of bij anime-nummering met een titel van minstens twee woorden
  hetzelfde afleveringsnummer in een andere seizoensordening), dan telt dat als sterk bewijs (85).
  Een grab voor een anders genummerde aflevering geeft dan geen "verkeerde aflevering" meer,
  bijvoorbeeld `BLEACH.Thousand.Year.Blood.War.S01E37.SHADOWS.GONE` voor S17E37 (#403). Noemt de
  naam een andere of langere titel ("Halloween II" tegenover "Halloween"), of wijst de
  downloadhistorie naar een andere aflevering met die titel, dan blijft de weigering streng. Een
  handmatige afwijzing of een bekende hash van een andere aflevering wint altijd: dat wordt nooit
  "onzeker" (en dus nooit zomaar geïmporteerd). Titels en nummering komen zo nodig uit de
  bibliotheek-cache; ook de controle vóór het downloaden gebruikt dit. Oude twijfelgevallen worden
  automatisch opnieuw beoordeeld.
- **Her-koppelde import toetst ook het audiobeleid.** Bij het alsnog importeren op de juiste
  aflevering geeft MediaGuard de echte download-ID en de mediainfo (van Sonarr, of via ffprobe als
  MediaGuard het bestand ziet) mee aan de importcontrole. Is Nederlandse audio verplicht en
  afgedwongen en ontbreekt die of is die niet te bepalen, dan wordt er niet her-koppeld.
- **De AV1-baan sterft niet meer uit.** Zitten alle encoderbanen vol, dan wacht de AV1-job (telt
  niet als poging) en kijkt hij elke minuut opnieuw. Ontbreekt de AV1-job van een lopend plan
  toch, dan plant MediaGuard hem vanzelf opnieuw in.
- **Melding bij een stilstaand plan** ("Melding bij stilstaand optimalisatieplan na (uur)",
  standaard 2 uur): één melding met de oorzaak als een plan niets verwerkt terwijl de
  AV1-wachtrij leeg is.

## 1.4.7

- **Inklapbare lijsten voor een overzichtelijke web-UI, in Peil-stijl.** Lange lijsten staan in een
  kaart met de knop "Inklappen"/"Uitklappen" (met `aria-expanded` en `aria-controls`) en het aantal
  items in de kop, ook als de lijst is ingeklapt. Toegepast op de AV1-wachtrij, foutgroepen,
  interleave, de secties van Activiteit, Quarantaine, wezen en Taken/Gebeurtenissen; AV1-wachtrij en
  Activiteit hebben ook "Alles inklappen"/"Alles uitklappen". Een ingeklapte kaart verbergt ook haar
  acties en filters. Standaard is alles uitgeklapt; de stand blijft per browser bewaard
  (`localStorage`, alleen een UI-voorkeur) en volgt een ander tabblad. NL en EN.
- Geen wijzigingen aan core, encoder, database of API; alle herstelwerk uit 1.4.6 blijft ongewijzigd.

## 1.4.6

- **Plannen houden geen plekken meer vast.** Een planitem op "naar AV1" volgt nu zijn encodejob:
  bij geplaatst, afgekeurd, mislukt, overgeslagen, geannuleerd of verdwenen krijgt het zijn
  eindstatus ("AV1 geplaatst", "AV1 afgekeurd", …) en komt de plek direct vrij. Dit gebeurt bij elke
  batch en elke minuut op de achtergrond, dus ook voor al vastgelopen oude plannen (zoals plan #9)
  direct na de update, zonder handwerk. Een encodejob die de encoder al had geplaatst bleef in
  MediaGuard op "In wachtrij" staan en bezette een baanplek; een job die nooit bij de encoder aankwam
  (langer dan 30 minuten "ingediend") wordt mislukt gemeld.
- **Baanverdeling:** de in-vluchtplekken zijn per baan (CPU en GPU apart, `Instellingen › Systeem &
  prestaties`); CPU-only 4K/DV-werk vult nooit de GPU-plekken. Zit een baan vol, dan kijkt het plan
  tot 8 keer verder dan de eerste batch, zodat GPU-werk achter CPU-werk aan de beurt komt.
- **Plan afsluiten** (`POST /api/v1/optimization/plans/{id}/close`, knop "Plan afsluiten" met
  bevestiging, NL en EN): nog niet verstuurde items worden "afgesloten"; verstuurde zoekopdrachten,
  lopende en afgeronde encodes en alle media blijven ongemoeid. De knop staat ook per lopend of
  gepauzeerd plan in de plannentabel (dus ook voor een ouder plan).
- **Encoder meldt "geplaatst" zonder vervanging door MediaGuard:** zo'n job gaat naar "Ter
  beoordeling" en telt niet mee als vervangen (canary, AV1-lijsten); de baanplek komt wel vrij.
- **Hervatten gepauzeerd: "De laatste beeldtijden konden niet worden gecontroleerd".** De controle
  las de bron met een strenge stderr-eis: elke decodeermelding van de bron (anime- en BD-rips
  geven er onschuldige, zoals ontbrekende POC's of ongeldige NAL-groottes) telde als fout, ook bij
  exitcode 0 en bruikbare tijden. Bronmetingen eisen nu alleen exitcode 0 met
  oplopende tijden; eigen uitvoer blijft streng. Gaat de beeldtijdcontrole toch mis, dan valt de
  encoder eenmalig terug op één gewone encode zonder hervatpunten (met logregel); VMAF-,
  keyframe- en interleavecontrole gelden daarna ongewijzigd en de GPU-baan blijft niet gepauzeerd.
  Niet op echte Arc-hardware getoetst; de oorzaak is afgeleid uit de code en met echte ffmpeg
  nagebootst, zie het bouwrapport.
- **Interleave-hercontrole veel sneller:** de bibliotheekscan leest alleen het begin van het
  bestand (32 MiB; zolang beeld en geluid dan meer dan 5 s uit elkaar lopen door tot het gat is
  ingelopen, hooguit 256 MiB, dan afgekeurd met het open gat als ondergrens) in plaats van
  alle pakketkoppen van een 4K-bestand. Volgorde: eerst eigen encodes (nieuwste eerst), dan de
  overige AV1-bestanden van klein naar groot.
- **Herstel tijdens de scan:** de knoppen "Herstel" en "Herstel alles" blijven aan terwijl de scan
  loopt. De scan overschrijft een vers herstelde of gewijzigde rij nooit met verouderde gegevens.
  Afwijkend staat gesorteerd op ernst (grootste voorsprong eerst, ook in de bulkvolgorde), met label
  "Ernstig" (≥ 30 s) of "Licht" (5–30 s).
- **Actuele paden bij de interleave-scan.** Ontbreekt een bestand op schijf (bijvoorbeeld
  hernoemd, of verwijderd en opnieuw gedownload terwijl de synchronisatie faalde), dan vraagt de scan
  eerst Sonarr/Radarr om het actuele pad: via het bekende bestand-id (hernoemd) en anders via de
  aflevering of film (opnieuw gedownload = nieuw bestand-id). Het pad volgt de hoofdlettergevoelige
  hoofdmappen van de instantie; bibliotheekcache en scanrij worden bijgewerkt en het actuele bestand
  wordt direct gecontroleerd (is het geen AV1 meer, dan telt het als in orde). Bestaat het bestand
  echt niet meer, dan blijft het "ontbrekend" met de reden "ook niet bij Sonarr/Radarr", of "instantie
  niet bereikbaar"; de scan gaat altijd door. Hoofdmappen worden per scan eenmalig per instantie
  opgehaald en een onbereikbare instantie wordt in die scan met rust gelaten.
- **Na een mislukte bibliotheeksynchronisatie volgt automatisch één volledige.** Sinds 1.4.3
  werkte de synchronisatie incrementeel en bleven gemiste hernoemingen of vervangingen staan.
  Is er sinds de laatste volledige synchronisatie zonder fout van een instantie een run of job
  mislukt, dan draait de volgende synchronisatie eenmalig volledig en daarna weer incrementeel. Dit
  geldt ook direct na de update op een NAS met eerdere mislukte synchronisaties (bijvoorbeeld onder
  1.4.2): de mislukte runs en jobs staan al in de database.
- **Knop "Volledige synchronisatie" per instantie** (Instellingen › Instanties; EN "Full sync"):
  plant een volledige synchronisatie voor die ene instantie in. `POST /api/v1/library/sync` kreeg
  de optionele queryparameter `full` (standaard `true`, dus ongewijzigd voor bestaande aanroepers)
  naast `instance_id`; alleen voor operators.

## 1.4.5

- **Bevat alle wijzigingen van 1.4.4**, dat nooit is gepubliceerd: de release-run van 1.4.4 faalde bij
  het bouwen van de Custom App omdat de gepinde PostgreSQL-versie niet meer in de pakketbron stond.
  De git-tag v1.4.4 blijft ongewijzigd staan; er is geen 1.4.4-image of -release.
- **PostgreSQL-pin bijgewerkt** naar `18.7-0ubuntu0.26.04.1` (alles-in-één-image en upgradebewijs-kandidaat).

## 1.4.4 (niet gepubliceerd; zie 1.4.5)

- **AV1-hercontrole van de bibliotheek op interleaving.** Nieuwe achtergrondtaak (`interleave.scan`,
  AV1-pagina › "Controleer AV1-bestanden" of `POST /api/v1/encoding/interleave/scan`) loopt alle
  afgeronde encodes én alle AV1-bestanden uit Sonarr/Radarr langs (ontdubbeld op pad), één voor één
  via de streamende interleavecontrole van de encoder. Uitkomst per bestand: in orde (≤ 5 s),
  afwijkend (> 5 s, met grootste voorsprong en reden), onbeslist of ontbrekend; opgeslagen in de
  nieuwe PostgreSQL-tabel `core.interleave_checks` (additieve migratie 201). Ongewijzigde bestanden
  met een vaste uitkomst worden niet opnieuw gelezen. De noodstop pauzeert de controle; dubbel
  starten geeft dezelfde taak terug.
- **Verliesloos remuxherstel, per bestand en in bulk** (`POST …/interleave/{id}/repair`,
  `POST …/interleave/repair-all` met optioneel `ids`). De encoder muxt het bestand in zijn
  stagingmap opnieuw met `ffmpeg -copyts -c copy` (één invoer per geluidsspoor, Cues voorin;
  empirisch vergeleken met mkvmerge, dat taalcodes omschreef en de duur inkortte) na een
  schijfruimtecheck, en keurt pas goed bij: interleaving in orde, gelijke sporen, hoofdstukken,
  duur en HDR-/DV-/kleurmetadata, een gelijke pakketvingerafdruk per spoor (data, dts, pts, duur)
  en spoelbaarheid in orde. Had de bron zelf al te weinig keyframes, dan wordt dat eerlijk gemeld
  en alleen vervangen als het resultaat niet slechter is. Daarna vervangt core het bestand
  uitsluitend met een gewone vervangingstransactie (quarantaine, size/mtime-controle); bij elke
  afkeuring blijft het bibliotheekbestand onaangeroerd en wordt de staging opgeruimd. Bulk draait
  één bestand tegelijk op de achtergrond, stopt bij noodstop, ruimtetekort of containerstop en
  volgt na een herstart een lopende transactie in plaats van opnieuw te vervangen.
- **UI:** kaart "AV1-bestanden: geluid en beeld afgewisseld" op de AV1-pagina (`/av1#interleave`)
  met controleknop en voortgang, per bestand pad, voorsprong, status en toelichting, knoppen
  "Herstel" en "Herstel alles" (met bevestiging) en alle toestanden; aandachtspunt
  `encoding.interleave_afwijkend` zodra er een afwijkend bestand is. NL en EN.
- **Sonarr `manualimport` met `DirectoryNotFoundException` op `/data/media/tv/…`.** Stond het
  sjabloonpad `/data/media/tv` nog als (ontoegankelijke) hoofdmap in Sonarr naast de echte
  `/data/Media/TV`, dan nam MediaGuard het sjabloonpad als standaardmap; series die via MediaGuard
  werden toegevoegd kregen zo een pad dat op Linux niet bestaat, en de diagnose vroeg
  `manualimport` voor die map op. Nu kiezen standaardmap, inrichting, "serie/film toevoegen" en de
  manualimport-diagnose altijd de echte, toegankelijke map met dezelfde letters
  (`arr.client.real_path`).

## 1.4.3

- **Kritiek herstel: AV1-resultaten van 1.4.2 hadden beeld en geluid niet afgewisseld** (GPU én CPU:
  elke hercodering loopt via de hervatbare eindmux). De eindmux nam geluid, ondertitels en bijlagen
  uit één tweede invoer. In FFmpeg 8 (gemeten met 8.0.1 en 8.1.3) leest de planner steeds de invoer van het spoor dat het
  verst achterligt; een bijlage (geen pakketten) of ijle ondertitel ligt altijd achter, dus las
  FFmpeg die invoer door en kwam het geluid van de hele aflevering vóór het beeld te staan. Een
  HLS-transcode maakte dan een eerste segment met al het geluid (tientallen MB; getoetst met een
  FFmpeg-HLS-rooktest, niet met Emby zelf). Nu krijgt elk geluidsspoor een eigen invoer en delen
  alle overige sporen één eigen invoer; Cues voorin, keyframes en hoofdstukken blijven gelijk.
  `-cues_to_front` was niet de oorzaak. **Let op:** AV1-bestanden die 1.4.2 al in de bibliotheek
  heeft geplaatst, worden door 1.4.3 niet automatisch herschreven; zo nodig zijn ze te herstellen
  met een eenmalige verliesloze remux (bijvoorbeeld `mkvmerge`).
- Nieuwe verplichte **interleavecontrole** in de eindcontrole en in de hercontrole van wachtende
  resultaten (`wacht_op_commit`, ook vlak vóór vrijgeven): per geluidspakket in bestandsvolgorde
  mag beeld hooguit 5 s voor- of achterlopen. Afgekeurd: de encode wordt geweigerd en het origineel
  blijft staan (een 1.4.2-resultaat dat nog wacht, wordt zo bij de start afgekeurd). Lees- of
  time-outfout: niet vastgesteld, er wordt niets weggegooid. Log en verificatietoelichting tonen
  de uitkomst (INFO/WARNING). Een eerdere hercontrole zonder interleavecontrole telt niet mee.
  De controle leest de pakketlijst als stroom in één doorgang met vast geheugen (ook bij uren
  UHD met TrueHD); pakketten zonder tijd of buiten bestandsvolgorde geven niet vastgesteld.
- Nieuwe HLS-rooktest: echte hervatbare encode met twee geluidssporen, twee ondertitels en een
  bijlage (ook met begintijd 1 s), muxopdracht uit CPU- én GPU-parameters, controles en een echte
  H.264-HLS-transcode van 3 s-segmenten; de muxindeling van 1.4.2 wordt aantoonbaar afgekeurd.
- PostgreSQL kent `mg_core` bij iedere clusterstart het tijdelijke-tabellenrecht toe; bestaande
  1.4.2-clusters herstellen daardoor zonder handwerk en bibliotheeksync werkt onder de beperkte rol.
- Retryverwerking gebruikt PostgreSQL `GREATEST`; een statische audit bewaakt de runtime-SQL tegen
  SQLite-only scalaire functies en overige SQLite-dialectconstructies.
- De spoelcontrole heeft drie uitkomsten: goedgekeurd, afgekeurd en niet vastgesteld (lees- of
  time-outfout). Log (INFO bij goedkeuring, WARNING anders) en verificatietoelichting tonen
  keyframeaantal, grootste interval en Cues-positie. Die positie komt uit een EBML-scan en is geen
  afkeurreden meer (Cues achteraan, zoals na mkvmerge, is geldig). Korte clips (< 15 s) tonen
  "Spoelcontrole overgeslagen"; mist de snapshot bij een hercontrole de duur, dan leest de
  controle die uit het bestand.
- Core vraagt vlak vóór het aanmaken van de vervangingstransactie `POST /jobs/{id}/verify-staged`.
  Afgekeurd: geen transactie, job geweigerd, staging opgeruimd, origineel onaangeroerd. Niet
  vastgesteld: geen transactie, niets weggegooid, later opnieuw. De terugmelding `/committed` na de
  vervanging controleert niet meer en weigert dus nooit achteraf.
- Core volgt een wachtende job die de encoder zelf heeft afgesloten (bijvoorbeeld afgekeurd bij de
  start): de job gaat direct naar geweigerd met de reden van de encoder, ook via de periodieke
  sync, zodat de bron weer vrij is voor een nieuwe encode. Annuleren van zo'n job lukt ook als de
  encoder hem al had afgesloten. De encoder geeft bij een geweigerde job nu ook de reden mee.
- Wordt core gestopt tijdens de controle vlak vóór het vrijgeven, dan blijft de job niet op
  "wordt overgedragen" staan: hij gaat terug naar wachten op activatie, en bij de start van core
  ook na een harde stop. Er is dan niets vervangen.
- Bij encoderstart draait de hercontrole van wachtende resultaten op de achtergrond (start niet
  geblokkeerd); een ongewijzigd, eerder goedgekeurd bestand wordt via een vingerafdruk overgeslagen.
- De AIO-stop volgt een tijdlijn binnen het standaardbudget van 9 s: PostgreSQL krijgt na ongeveer
  3,5 s fast shutdown en is ruim vóór de 10 s van Docker schoon gestopt (getest met tijdmeting).
  Meer tijd alleen met `stop_grace_period` én `MG_STOP_TIMEOUT` op dezelfde waarde (Compose/YAML).
- Nieuwe PostgreSQL-tests: elke geregistreerde core-jobhandler en elke periodieke lus onder
  `mg_core`, de retry met `GREATEST`, de TEMP-tabel binnen één sessie plus herstel van een cluster
  zonder TEMP-recht, en de encoder-SQL van de hercontrole onder `mg_encode`. De dialectaudit scant
  nu ook de encoder, ziet SQL over meerdere regels en geneste `MAX`/`MIN`.

## 1.4.2

Eerste gepubliceerde PostgreSQL-18-release, met de AV1 GPU/CPU keyframe- en spoelbaarheidsfix van 1.4.1.
`v1.4.0` en `v1.4.1` zijn **niet gepubliceerd** (geen image op GHCR, geen GitHub-release): de poortcontroles
vóór publicatie hielden ze tegen. Alles onder 1.4.1 en 1.4.0 geldt voor 1.4.2; daarnaast:

- **AIO-rooktest voor PostgreSQL 18** (`scripts/aio-smoke.py`, vanaf 1.4.0): de afscherming van de forks
  controleert de PostgreSQL-datamap, beide tokenbestanden, alle passfiles en een verbinding zonder wachtwoord
  (in plaats van de niet meer bestaande `encode/app.db`); `/admin/version` moet de SQLite-migraties plus
  `200_basis` noemen; het omzettingstoken (`core.pg_meta` en beide bestanden) wordt gecontroleerd, na een
  herstart wordt niet opnieuw omgezet, de vergelijking per tabel (ook `system_state`) leest de live
  PostgreSQL en de SQLite-bron blijft byte-gelijk. Punt 6 toetst het 1.4.x-gedrag: een los tokenbestand zonder
  cluster laat de schemavoorcontrole weigeren, de probleempagina blijft staan, de forks starten niet en SQLite
  en token blijven ongewijzigd.
- Versienummers staan op 1.4.2; het upgradebewijs blijft de poorten 1.2.2, 1.3.6 en 1.3.8 → 1.4.2 gebruiken.

## 1.4.1

**Voor het updaten:** laat lopende of half-afgemaakte **GPU**-AV1-jobs (`av1_qsv`/`av1_vaapi`) eerst afronden, want door de nieuwe keyframevlaggen passen oude GPU-hervatpunten niet meer en een halve GPU-job start dan opnieuw; er gaat geen bron- of kijkgegeven verloren. Lopende CPU-jobs (`libsvtav1`) worden wél hervat.

Eerste uitgebrachte PostgreSQL-18-release. `v1.4.0` is **niet gepubliceerd** (geen image op GHCR, geen
GitHub-release): de releasepijplijn stopte op Python 3.14.10, waar `json.loads` te diep geneste JSON niet meer
met een `RecursionError` afwijst. Alle wijzigingen van 1.4.0 hieronder gelden daarom voor 1.4.1; voor wie van
1.2.2, 1.3.6 of 1.3.8 komt is niets anders, behalve:

- **Dieptegrens voor JSON in de connector-events:** `correlation_id` uit een refresh-payload wordt bepaald met
  een iteratieve dieptecontrole (maximaal 1000 niveaus, gelijk aan SQLite `json_valid`) vóór `json.loads`, zodat
  het gedrag op elke Python-versie gelijk is. Haken in strings en `\"`/`\\`-escapes tellen niet mee.
- Versienummers in `VERSION`, manifesten, web, OpenAPI en de installatiedocumentatie staan op 1.4.1. Het
  upgradebewijs blijft de drie poorten 1.2.2, 1.3.6 en 1.3.8 → 1.4.1 gebruiken.
- **AV1 weer doorspoelbaar (GPU en CPU):** GPU-encodes (`av1_qsv`) kregen geen `-g` en hadden op de NAS
  geen tussentijdse keyframes, waardoor Emby niet kon doorspoelen. Elke AV1-encode krijgt nu altijd `-g`:
  automatisch elke ~5 s een keyframe op basis van de framerate (begrensd op 48–300 beelden, 120 als de
  framerate onbekend is), bij `av1_qsv` met `-forced_idr 1` en `-force_key_frames`. De knop *GOP-lengte op de GPU* blijft
  0–600; 0 betekent nu "automatisch" in plaats van "de driver beslist".
- **Matroska-zoekindex vooraan:** het eindbestand (ook de samenvoeging van de hervatfragmenten) krijgt
  `-reserve_index_space 500k -cues_to_front 1`; de segmentmuxer krijgt die opties niet. Na het
  terugzetten van HDR10-metadata met mkvmerge staat de index achteraan, met een verwijzing vooraan.
- **Verplichte spoelbaarheidscontrole:** de eindcontrole en de lookahead-poort lezen de videopakketten
  (zonder decoderen) en keuren een resultaat langer dan 15 s af bij minder dan twee keyframes, een eerste
  keyframe na 10 s, een gat groter dan max(15 s, 2,5 × de GOP-lengte) of een mislukte spoelproef naar het
  midden. Het origineel wordt dan niet vervangen; na lookahead volgt automatisch VBR zonder lookahead.
  Opschonen (alleen remuxen) valt erbuiten.
- NIET GEVALIDEERD (hardware): Intel Arc A310 GPU-encode op de echte NAS; lokaal bewezen op FFmpeg
  8.1.3-encodervlaggen, libsvtav1 + hervatpunten (-f segment / -f concat) + mkvmerge en de
  spoelbaarheidscontrole in verificatie.py.

## 1.4.0

Voor wie van 1.2.2, 1.3.6 of 1.3.8 komt. MediaGuard 1.4.0 vervangt SQLite voor de kern en de
AV1-engine door **PostgreSQL 18** binnen de alles-in-één-container (AIO). Wijzigingen sinds `1.3.8`:

- **PostgreSQL 18 in de AIO-container:** één PostgreSQL 18-cluster onder `/config/core/postgres/18/data`
  (eigenaar `568:568`, privé-rechten `0700`, alleen bereikbaar via een Unix-socket in
  `/run/mediaguard/pg/`, geen TCP) met twee schema's in één database `mediaguard`: `core` en
  `encode`. Elke dienst heeft een eigen `scram-sha-256`-rol (`mg_admin`, `mg_core`, `mg_encode`,
  `mg_hookguard`) waarvan het wachtwoordbestand (`0600`) per Landlock-allowlist afgeschermd is.
  Serialisatie van schrijvers verloopt via gescheiden lees-/schrijfpools, begrensde processloten en
  `pg_advisory_xact_lock`; het bestandswerk-slot (`startup_lock`) is een sessie-advisory-lock
  zonder gedeeld mapslot met de encoder, en `collect_handoffs` / DB-ticks draaien in `to_thread`
  zodat de event loop niet blokkeert.
- **Eenmalige automatische omzetting met behoud van de SQLite-bron:** bij de eerste start maakt de
  bewaker eerst een ruwe, bytegelijke kopie onder `core/backups/voor-omzetting/<tijd>/` en zet
  daarna via een werkkopie op `/work/mediaguard-omzetting/` beide SQLite-databases (`mediaguard.db`
  en `app.db`) om naar PostgreSQL, inclusief typecontrole (afwijkende typen, NUL-bytes en
  ongeldige UTF-8 stoppen veilig), `COPY` en rijtelling-/inhoudshashverificatie. **De originele
  SQLite-bestanden blijven onaangeroerd bewaard** en worden na het vastleggen van het
  omzettingstoken (`core.pg_meta`, `core/postgres/pg-status.json` en `core/pg-status.json`) door
  1.4.0 nooit meer geopend. Onderbroken omzettingen hervatten automatisch; bij een conflict tussen
  PostgreSQL en achteraf gewijzigde SQLite kiest MediaGuard nooit zelf, maar toont de
  conflictpagina met expliciete keuze (`pg` of `sqlite`).
- **Terugweg via export naar 1.3.8 (route b) of snapshot (route a):** via **Instellingen → Systeem &
  back-ups → Terug naar 1.3.x voorbereiden** (`POST /api/v1/backups/terug-naar-1-3`) stopt de
  bewaker alle diensten behalve PostgreSQL, exporteert PostgreSQL naar SQLite in het 1.3.8-schema
  (met controle van `sqlite_master`, rijtellingen, inhoudshashes en `pg_export`-token) en parkeert
  de diensten zodat je de tag veilig op `1.3.8-aio` kunt zetten met behoud van alle in 1.4.0
  opgebouwde voortgang. Zonder export start `1.3.8` veilig alleen-lezen. Terug naar `1.3.8` kan
  alleen in de AIO-app; vanaf of terug naar `1.2.2` (en oudere `1.3.x` zonder tokenwacht) geldt
  uitsluitend route (a): terugzetten van de snapshotklonen / back-up van vóór de upgrade.
- **PostgreSQL-back-ups (`pg_dump`) en hersteltest op `/work`:** dagelijkse en handmatige back-ups
  maken één consistente `pg_dump -Fc --snapshot=…` (`mediaguard-<soort>-<tijd>.dump` + `.json`)
  van `core` en `encode` samen (losse `.encode-*.db`-kopieën vervallen). De hersteltest
  (`backup.hersteltest`) draait buiten het live cluster in een geïsoleerd wegwerpcluster onder
  `/work/mediaguard-hersteltest/` (één tegelijk via `flock`, `fsync=off`, laagste prioriteit),
  zonder WAL of locks op het live cluster; het openen van de back-uplijst start geen tests meer.
  Versleutelde herstelbundels bevatten `core/mediaguard.dump` (met ontsleutelproef op
  `core.secrets`) en `bundle restore` richt zo nodig zelf het PostgreSQL-cluster in met nieuw
  `database_id`.
- **Pre-update-dump en terugzetten:** vóór elke openstaande PostgreSQL-migratie van `core` of
  `encode` maakt de bewaker eerst verplicht een `mediaguard-update-<tijd>.dump`; mislukt de dump,
  dan starten migratie en diensten niet. Een PG-migratiefout rolt de hele migratietransactie
  terug. Klaargezette `.dump`-back-ups (met gelukte hersteltest) en oude `.db`-back-ups (via
  de omzetter, met behoud van live `encode`) worden bij de volgende start door de bewaker
  teruggezet in een aparte database en atomair omgewisseld (`mediaguard_voor_<tijd>` blijft bewaard).
- **Seizoens- en afleveringsherkenning (`MG-AFL`):** bij hernummerde series (zoals TVDB-splitsingen)
  weigeren pre-grab (`IDENTITY_MISMATCH`) en pre-import releases die aantoonbaar ouder zijn dan de
  uitzending van de gezochte aflevering (nieuwe instelling `hooks.airdate_margin_hours`, standaard
  48 uur, alleen bij bewijs van hernummering via lopend eerder seizoen of scene-/absolute
  nummering). Bij ID-match-import filtert bestandsnaam-/scene-nummering vóór de grab-filter en
  beslist bij twijfel de AI tegen de afleveringslijst.
- **Installatie-eisen en losse compose-referentie:** vereist voldoende vrije ruimte op zowel
  appdata (`/config`) als `/work`, preset **Apps** gevolgd door **Strip ACL** (eigenaar `apps:apps`
  / `568`) zodat `RightsWait` niet blokkeert, een **Stop Grace Period van 60 seconden** (zodat
  PostgreSQL netjes via `SIGINT` afsluit), en houdt rekening met PostgreSQL 18 binnen het
  4 GB-geheugenbudget naast GPU-taken. Voor ontwikkeling en CI is een `postgres:18`-dienst
  toegevoegd aan `deploy/truenas/compose.yaml` (gekoppeld via `MG_PG_DSN`); op TrueNAS blijft de
  alles-in-één Custom App altijd leidend.

- **Dubbel omzettingstoken en wacht in 1.3.8:** het token staat zowel in PostgreSQL (`core.pg_meta`)
  als in twee bestanden; 1.3.8 leest het en start na een omzetting alleen-lezen.
- **Bouw:** `opentelemetry-api` is begrensd op lager dan 1.46 (1.46 wijzigde `get_logger`, waardoor de
  fastapi-telemetrie elk verzoek liet mislukken).

**Verplichte voorbereiding op TrueNAS** (bevestigd in de schaal- en ACL-proef S10):
- Maak eerst een recursieve ZFS-snapshot van appdata en `/work` (zie §2 van BIJWERKEN). Dat is
  route (a) voor elke terugweg.
- **Strip ACL** (recursief, eigenaar `apps:apps` / `568:568`) op de appdata-dataset is
  **verplicht**, ook als daar nu een privé-ACL op staat. Onder `aclmode=restricted` weigert de
  kernel `fchmod` op het PostgreSQL-token en de gegevensmap (`EPERM`); dan start 1.4.0 niet door.
- **Vrije ruimte:** reken op `/work` op minstens ~2,5–3× de grootte van de huidige SQLite-databases
  (in de proef was de piek tijdens de omzetting ~2,4×; na afloop is `/work` weer leeg). Op
  `/config` was de piek ~4,1× de brongrootte: de originele SQLite blijft bewaard naast de nieuwe
  PostgreSQL-gegevens.
- **Stop Grace Period:** minstens **60 seconden**, zodat PostgreSQL netjes kan afsluiten.

**Terugzetten (harde eis):**
- **Van 1.4.0 terug naar 1.3.8:** via route (b), **export terug naar SQLite** vanuit MediaGuard
  1.4.0 (beide databases en het `pg_export`-token), of via route (a), de ZFS-snapshot van vóór de
  update. Zonder export start 1.3.8 bewust alleen-lezen.
- **Van 1.4.0 terug naar 1.2.2, 1.3.6 of 1.3.7:** uitsluitend via route (a), de **ZFS-snapshot van
  vóór de update**. Versies vóór 1.3.8 kennen het omzettingstoken niet.
- **Volgorde:** laat eerst **1.3.8** stabiel draaien en werk daarna bij naar 1.4.0. 1.3.8 blijft het
  terugvalpunt; anders 1.3.7, 1.3.6 of 1.2.2 via de snapshot.

**Bewezen in simulatie:**
- Omzetting van een synthetische bron van 669,8 MiB (797.474 rijen) in 86,6 s, met een
  geheugenpiek onder 4 GB, en herstel na SIGINT en SIGKILL zonder verlies (S10).
- Upgradebewijs met drie poorten, 1.2.2, 1.3.6 en 1.3.8 → 1.4.0, gecontroleerd met
  `controleer_rapport --eis-pg`.

NIET GEVALIDEERD zonder de echte NAS (preset Apps, ACL en het formulier op echte TrueNAS):
- ACL-gedrag op de echte appdata-dataset bij `/config/core/postgres` en de modecontrole van
  PostgreSQL (de VM benadert de preset, niet de geschiedenis van de echte dataset).
- Duur van omzetting, `pg_dump` en hersteltest op de echte pool (~630 MB) en vrije ruimte op
  `/config` en `/work`.
- Geheugendruk naast echte Emby, de forks en GPU-encodes op de A310/Arc, echte Arr/Prowlarr/
  downloadclients, stoptijd/crashherstel op echte schijf en het langeduureffect op nachtelijke
  vertragingen.
- Een echte nachtronde.

Installatie en bijwerken: [CUSTOM_APP.md](deploy/truenas/CUSTOM_APP.md),
[BIJWERKEN.md](deploy/truenas/BIJWERKEN.md), [INSTALL_TRUENAS.md](docs/INSTALL_TRUENAS.md) en
[DATA_RECOVERY.md](docs/DATA_RECOVERY.md).

## 1.3.8 (hotfix)

Voor wie van 1.2.2, 1.3.6 of 1.3.7 komt. Het schema is gelijk aan dat van 1.3.7; er zijn geen
nieuwe migraties en 1.3.8 schrijft niets nieuws in `system_state`. Er zijn geen nieuwe mappen of
rechten nodig: de afscherming per dienst regelt de kernel binnen de container (Landlock ABI 3,
dezelfde kernelvereiste als 1.3.7). Wijzigingen sinds 1.3.7:
- **Afscherming per dienst:** Sonarr, Radarr en de andere meegeleverde diensten kunnen alleen nog hun
  eigen map onder `/config` lezen en schrijven, niet die van elkaar, de logs of de sleutels. Alleen de
  encoder leest de interne sleutel, en dan alleen lezend.
- **Wacht op de omzetting naar 1.4.0:** heeft MediaGuard 1.4.0 de gegevens naar PostgreSQL omgezet
  (`core/pg-status.json`), dan start 1.3.8 alleen-lezen met een duidelijke melding, tot 1.4.0 een
  passende export naar SQLite heeft gemaakt. Bij elke twijfel alleen-lezen; geen schemawijziging.
- **AV1-wachtrij:** na Naar GPU/CPU ziet u hoeveel jobs gepland en overgeslagen zijn, met de reden per
  job. Een al eerder mislukte poging verdwijnt uit Mislukt zodra hetzelfde bestand later wel klaar is,
  en een dubbel verzoek („bewaakt dit bestand al”) geeft geen valse fout meer onder Problemen.
- **Proefstuk-VMAF:** de meting van het proefstuk op de GPU en bij mp4-bronnen gaf onterecht zeer lage
  scores (2–58). Die meting klopt nu; een onmogelijk lage score wordt genegeerd en de eindmeting beslist.
- **Haperingen 's nachts:** de nachtelijke back-up test de back-ups niet meer onder het slot van de
  kern, de uitkomst van een hersteltest blijft na een herstart bewaard, en de encoder wacht niet meer
  op een bezet mapslot. Kern en encoder blijven zo bereikbaar tijdens het onderhoud.
- **Intern (bouw):** fastapi is begrensd op lager dan 0.165.1, zodat de bouw en de controles dezelfde
  versie gebruiken; 0.165.1 veranderde de geëxporteerde API-beschrijving. Sinds 2026-12-04 is
  opentelemetry-api begrensd op lager dan 1.46: die versie wijzigde get_logger, waarna de telemetrie van fastapi
  bij elk verzoek een TypeError gaf.

Terugzetten naar 1.3.7 (of 1.3.6):
- Vooraf: pauzeer de aanvoer, laat lopend werk (AV1-jobs, een hersteltest) afronden, stop alleen
  MediaGuard en maak een recursieve snapshot. Zet daarna de Tag op de pin van 1.3.7 en start.
- 1.3.7 en 1.3.6 lezen hetzelfde schema; er is niets om terug te draaien. Het nieuwe bestand
  `hersteltests.json` in de back-upmap negeren zij; daar draaien de hersteltests na een herstart
  opnieuw, zoals voorheen. De afscherming per dienst en de baanmeldingen vervallen.
- Heeft 1.4.0 de gegevens al omgezet (`core/pg-status.json`), dan kan alleen terug naar 1.3.8 (zie
  BIJWERKEN); 1.3.7 en 1.3.6 kennen die omzetting niet.
- Naar 1.3.6: volg daarnaast „Terugzetten naar 1.3.6” bij 1.3.7 (eerst **Continu optimaliseren**
  uit).

NIET GEVALIDEERD: de echte NAS, de A310/Arc, echte Arr, Prowlarr en downloadclients, en een echte
nachtronde.

Voor de gebruiker:
- Laat eerst 1.3.7 stabiel draaien. Werk pas daarna bij naar 1.3.8.
- Het terugvalpunt is 1.3.7, en anders 1.3.6.
Bijwerken: [updatedraaiboek](deploy/truenas/BIJWERKEN.md).

## 1.3.7 (hotfix)

Voor wie van 1.2.2 of 1.3.6 komt. Het schema is gelijk aan dat van 1.3.6; er zijn geen nieuwe
migraties. Beide nieuwe functies staan standaard uit. Wijzigingen sinds 1.3.6:
- **GPU-lookahead (AEnc), nieuw:** de instelling „GPU-lookahead (AEnc)”, sleutel
  `gpu_lookahead_aenc`, staat standaard uit en werkt alleen bij VBR. Het image bevat een eigen
  Intel-runtime (vpl-gpu-rt 26.4.3 met AEnc). Na elke encode met lookahead draait met lage voorrang
  een corruptiepoort (aantal beelden en een volledige decode). Keurt die af, dan draait dezelfde job
  één keer opnieuw als VBR zonder lookahead; het origineel blijft staan. Bij een GPU- of opslagfout
  blijft de hervatvoortgang staan. Lokale meting: 2–11% kleiner bij 0,1–0,4 VMAF minder, met 1,8 tot
  6,5 keer zoveel encodetijd; bij animatie is de winst 2–5%. Advies: probeer het eerst op een paar
  titels. Op de A310 NIET GEVALIDEERD.
- **Continu optimaliseren, nieuw:** de instelling `optimization.continuous` (Optimalisatie) staat
  standaard uit. MediaGuard maakt dan zelf steeds een nieuw plan en voert het uit, binnen vaste
  grenzen: de schijfreserve op de schijf waar de downloads landen (de bibliotheekschijf), met de
  lopende downloads meegeteld; hooguit 10 lopende downloads; hooguit 6 zoekopdrachten per minuut. De
  noodstop en de vrijgave van de bibliotheek (`library.write_enabled`) blijven gelden, en er loopt
  nooit meer dan één plan tegelijk (`/run` geeft 409). Wat net bekeken is, gaat niet meteen naar
  AV1, ook niet in handmatige plannen. Eerder afgekeurd of mislukt AV1-werk volgt de regels van de
  autopilot (eerder resultaat, pogingen op, wachttijd, overslaanlijst) en komt niet elke ronde terug.
  De laatste 3 continue plannen blijven bewaard; verstuurde zoekopdrachten en encodes (de voortgang)
  worden nooit verwijderd. Handmatige plannen houden hun quota. Uitzetten stopt een lopend continu
  plan niet.

Terugzetten naar 1.3.6:
- Een GPU-job die met lookahead (AEnc) liep en onderbroken is, krijgt na terugzetten naar 1.3.6
  de status „Hervatten gepauzeerd”: 1.3.6 kent de lookahead-opdracht van het hervatpunt niet.
  De voortgang (hervatpunten) blijft staan en het origineel blijft onaangeroerd. Na terug
  naar 1.3.7 gaat de job verder; wie op 1.3.6 blijft, plant hem opnieuw in via **AV1 Studio →
  Wachtrij → Opnieuw proberen** (hij start dan zonder lookahead).
- 1.3.6 negeert de nieuwe instelling `gpu_lookahead_aenc`; de oude rij `gpu_lookahead` blijft
  ongewijzigd.
- Continu optimaliseren: 1.3.6 kent `optimization.continuous` niet en maakt dus geen nieuwe rondes
  meer. Een lopend continu plan (aangemaakt door `svc:optimize-continu`) loopt daar als gewoon plan
  verder, maar dan mét de gewone grenzen (tijdvenster, actieve downloads, GB per dag, zoekopdrachten
  per uur) en, als die staat aan staat, het akkoord voor downloaden; verstuurde zoekopdrachten en
  encodes blijven staan. Items met status „kort geleden al gezocht” worden in 1.3.6 met de ruwe
  statuscode getoond. De opruiming van 1.3.6 bewaart maar de laatste 3 plannen, dus oudere
  continue plannen en hun zoekhistorie verdwijnen daar; schakel vóór het terugzetten **Continu
  optimaliseren** uit en laat een lopend plan eerst afronden of pauzeer het. Bij terug naar 1.3.7
  gaat de lus vanzelf verder met een nieuw plan.

Bekend en NIET GEVALIDEERD:
- De VMAF van het proefstuk is onbetrouwbaar bij mp4-bronnen. Dat geldt ook voor 1.3.6; het herstel
  komt in 1.3.8.
- NIET GEVALIDEERD: de echte NAS, de A310/Arc, echte Arr, Prowlarr en downloadclients, en een
  echte nachtronde.

Voor de gebruiker:
- Laat eerst 1.3.6 stabiel draaien. Werk pas daarna bij naar 1.3.7.
- Het terugvalpunt is 1.3.6, en anders 1.2.2.
Bijwerken: [updatedraaiboek](deploy/truenas/BIJWERKEN.md).

## 1.3.6 (hotfix)

Voor wie van 1.2.2 of 1.3.5 komt. Het schema is gelijk aan dat van 1.3.5 (en 1.3.3); de VMAF-fix
uit 1.3.5 blijft behouden. Wijzigingen sinds 1.3.5:
- **Opstartslot (bug 1):** de core en de recovery blijven niet meer hangen. Het slot geldt alleen
  bij migraties tijdens het opstarten en komt vanzelf vrij bij een harde stop. Wachten is begrensd
  (op de event loop hooguit 5 s) en het log noemt de houder; de watchdog maakt een stackdump. In de
  encoder geldt hetzelfde: tijdens onderhoud antwoordt hij met een 503 en „probeer zo opnieuw” in
  plaats van te hangen.
- **Naar GPU, Naar CPU en Opnieuw proberen (bug 2 en 3):** Naar GPU en Naar CPU werken, ook voor
  afgekeurde, mislukte en afgebroken jobs. Opnieuw proberen bepaalt de route en het commando
  opnieuw met de huidige afstelling. Nieuw zijn de knoppen **Opnieuw plannen**, **Alle afgekeurde
  opnieuw plannen** en **Alle afgekeurde naar GPU**. De bron wordt niet aangeraakt.
- **Geen dubbele sonarr-anime (bug 4):** de poort en het proces worden eerst gecontroleerd.
- **/health/summary (bug 5)** komt uit een cache; de pre-import-hook geeft bij traagheid „uitstel”
  in plaats van een 503.
- **Noodstop (bug 6):** de PUT gaat alleen nog bij een wijziging, met een vangnet elke 10 minuten.
- **GPU-plekkenmeting (bug 7):** de meting gebruikt de echte GPU-encode (dezelfde opbouw als een
  echte job, naar een eigen bestand per proces) en controleert returncode en uitvoer. Het aantal
  plekken gaat alleen omhoog als alle parallelle processen een niet-leeg bestand opleveren; een
  gedeeltelijk mislukte meting verandert niets. Na de update meet de engine opnieuw; een mislukte
  meting wordt na 24 uur herhaald.
- **VMAF-ondergrens:** er is één keuring, `vmaf_minimum` (standaard 93). `vmaf_doel` (95) stuurt
  alleen de GPU-bitrate en keurt niets af. Stond de ondergrens via Afstelling of `MG_VMAF_MIN`
  lager (bijvoorbeeld 80), dan gold die waarde; zo werd een VMAF van 87,6 goedgekeurd. De meldingen
  noemen nu de geldende ondergrens en waar die vandaan komt („ondergrens 80,0 (ingesteld; standaard
  93,0)”), en de afstellingpagina toont „nu geldt …”. Een strengere ondergrens (bijvoorbeeld 95)
  stel je zelf in onder Afstelling.
- **GPU-kwaliteit:** lookahead wordt in 1.3.6 **niet** ondersteund: de huidige Intel-runtime weigert
  VBR met lookahead. MediaGuard stuurt hem niet meer mee; de instelling heeft geen effect. Lookahead
  komt in 1.3.7, met een eigen Intel-runtime. Instelbaar zijn variant B (adaptieve I/B-frames,
  `gpu_adaptief_ib`), C (vaste GOP, `gpu_gop`, bijvoorbeeld 240) en D (ICQ, `gpu_ratemodus` icq met
  `gpu_global_quality`; zonder bitrateplafond). VBR blijft de standaard.

Voor de gebruiker:
- Op kwaliteit afgekeurde AV1-taken (bij een bestaande installatie ongeveer 690 anime-taken) plan je
  in één keer opnieuw in: open **AV1 Studio → Wachtrij**, kies het filter **Mislukt** en klik in
  het blok **Afgekeurd op kwaliteit** op **Alle afgekeurde opnieuw plannen** (huidige route) of
  **Alle afgekeurde naar GPU**. Begin bij twijfel met een selectie en **Opnieuw plannen**, en
  controleer de nieuwe VMAF in het joblog.
- Meetplan GPU-kwaliteit op de A310: meet B, C en D elk afzonderlijk (D met global_quality 21, 22
  en 23) op dezelfde afleveringen tegen de standaard VBR, en noteer per variant het VMAF-gemiddelde,
  het 5e percentiel (p5) en de uitvoergrootte. Zet na elke variant de knop terug.
- Zet de AV1-banen pas weer aan als 1.3.6 30 minuten stabiel draait.
- Het terugvalpunt blijft 1.2.2.

Sim-getest (duurtest met simulators: 6,4 uur, 24 harde kills, geen hang). NIET GEVALIDEERD: echte
NAS, een echte nachtronde met echte AV1-encodes, Intel Arc/QSV en de gemeten VMAF per GPU-variant.
Bijwerken: [updatedraaiboek](deploy/truenas/BIJWERKEN.md).

## 1.3.5 (hotfix)

Versie 1.3.4 is overgeslagen: die is nooit uitgebracht, omdat de rooktest vóór publicatie
gegevensverlies bij de eerste start vond. 1.3.5 herstelt dat en bevat alles wat voor 1.3.4
bedoeld was. Wijzigingen sinds 1.3.3:
- De kern loopt niet meer vast: geen schemacontrole meer per query en geen exclusief mapslot
  per schrijfactie (een gewone schrijfactie neemt het slot gedeeld). Een webhook en zijn
  analysejob worden in één transactie vastgelegd; de webhook antwoordt direct.
- VMAF-meting: bron en resultaat vergelijken hetzelfde beeld (startoffset gelijkgetrokken) en
  het proefstuk is exact. Een proefstuk met een negatieve voorspelde besparing stopt de encode.
- De eerste start van een nieuwe versie wist niets: het nachtonderhoud (bewaartermijnen voor
  grab/import-beslissingen, gebeurtenissen en verstuurde meldingen) loopt pas in de eerste
  nachtronde (04:15) ná de update.
- Een open mediaserver-overdracht (verversen, afspeeltest) blijft open zolang een
  ingeschakelde mediaserver is ingesteld, gevonden of een opgeslagen sleutel heeft. Alleen
  zonder zo'n server blijft de wachtrij leeg zoals voorheen.

Voor de gebruiker:
- AV1-taken die eerder mislukten op „Kwaliteit te laag” (bij een bestaande installatie kunnen
  dat er honderden zijn), starten niet vanzelf opnieuw. Plan ze opnieuw in via **AV1 Studio →
  Wachtrij**: selecteer de mislukte taken en kies **Opnieuw proberen** (ook in het taakdetail;
  `POST /jobs/{id}/opnieuw`). Begin met een paar afleveringen uit één reeks en controleer de
  nieuwe VMAF in het joblog.
- Zet de AV1-engine en de CPU-baan pas weer aan als 1.3.5 30 minuten stabiel draait.

Het schema is gelijk aan dat van 1.3.3. Sim-getest; NIET GEVALIDEERD: echte NAS, echte
anime-bestanden, Intel Arc/QSV. Bijwerken: [updatedraaiboek](deploy/truenas/BIJWERKEN.md).

## 1.3.3 (hotfix)

Herstelt vier problemen na de update van 1.2.2 en het eerste gebruik van 1.3.x.
- De back-uplijst en de pre-import-hook wachten niet meer op de hersteltest per back-up;
  die loopt op de achtergrond met een status per back-up. De hooks antwoorden binnen de
  termijn van de hookwacht (anders 503, zodat de fail policy van de fork geldt).
- De web-UI wacht na de start niet meer op het nachtonderhoud (back-up, hersteltest, bundel).
- Bij een rechtenfout op een dataset met de preset **Apps** blijft de app unhealthy met een
  melding die pad, eigenaar, modus, errno en de stap "Strip ACL (recursief)" noemt. Ze probeert
  het elke 30 s opnieuw en gaat na Strip ACL zelf verder. Opruiming door 1.2.2 na de onderbroken
  1.3.0-poging wordt herkend, echt verlies blijft geweigerd.
- Een native restore van een Sonarr v5-back-up laat de gebundelde Sonarr niet meer falen op
  "no such column: MinSize": ontbrekende kolommen worden vóór de start bijgevuld, nooit rijen
  of tabellen verwijderd. Een restore met een nieuwer schema dan de gebundelde versie wordt geweigerd.

Het schema is gelijk aan dat van 1.3.2. Sim-getest; NIET GEVALIDEERD op een echte NAS.
Bijwerken: [updatedraaiboek](deploy/truenas/BIJWERKEN.md).

## 1.3.2 (hotfix)

Rondt de onderbroken update van 1.3.0 ook af als 1.2.2 daarna zelf rijen heeft opgeruimd.
1.3.1 bleef in dat geval elke 30 s hangen op "Schemavoorcontrole mislukt: … onbewezen
oorspronkelijke stand". 1.3.2 aanvaardt alleen verdwenen rijen die onder een
opschoonregel van 1.2.2 vallen (huishouding, bibliotheeksync, oude optimalisatieplannen)
en in een back-up of herstelset staan. Lopende taken, voortgang, kijkgeschiedenis en
gebruikers vallen daar nooit onder. Elke andere verdwenen rij weigert de update met de
tabel, de oorzaak en een herstelstap; de gegevens blijven dan ongewijzigd.

Op datasets met de preset **Apps** leest 1.3.2 de NFSv4-ACL als chmod niet lukt, en
aanvaardt die alleen als ze niemand anders dan de app-gebruiker, root of
builtin_administrators toegang geeft. Een geweigerde sleutel wordt niet meer geschreven.
Het schema is gelijk aan dat van 1.3.1. Bijwerken: [updatedraaiboek](deploy/truenas/BIJWERKEN.md).

## 1.3.1 (hotfix)

Herstelt de update vanaf 1.2.2 op TrueNAS-datasets met de preset **Apps**. Daar gaf
1.3.0 nieuwe mappen en bestanden de geërfde ACL en weigerde het daarna zijn eigen nieuwe
sleutel en herstelset ("Cursorsleutel onbruikbaar", "de eigenaar of toegangsrechten van
de herstelset kloppen niet"). 1.3.1 zet de rechten van zijn eigen sleutel- en
herstelmappen zelf goed, via geopende bestandsdescriptors zonder koppelingen te volgen.
Rechten op de datasets zelf wijzigt het niet.

Een onderbroken poging van 1.3.0 ruimt 1.3.1 zelf op, zolang 1.2.2 daarna alleen
voortgang heeft toegevoegd. De herstart van taken door 1.2.2 telt daarbij niet als
verlies. Ontbreekt eerder bewezen voortgang wel, dan weigert 1.3.1 de update en blijven
alle bestanden ongewijzigd. De eventsleutel wordt bij het lezen niet meer aangemaakt.
Het upgradebewijs begint nu bij de gepubliceerde 1.3.0-aio op registerdigest. Het
schema is gelijk aan dat van 1.3.0. Bijwerken: [updatedraaiboek](deploy/truenas/BIJWERKEN.md).

## 1.3.0

De standaard Custom App bundelt de kern, webinterface, encoder en beide forks in
`ghcr.io/lvos04/mediaguard-core:1.3.0-aio`. De releasebijlage `digests.json` koppelt
de installatietag aan de geteste digest. Voor de bestaande installatie beschrijft
het [updatedraaiboek](deploy/truenas/BIJWERKEN.md) hoe je taken, journaal, werkbestanden
en originelen controleert en bij een migratie terugkeert via snapshotklonen.

De MediaGuard-connector leest met viewer-rechten open ontbrekende media, status,
downloads, AV1-banen en incidenten (S-P3-615). De pagina's bieden een cursor,
ETag, UTC-meettijd en links naar MediaGuard. Incidenten vermelden de
verantwoordelijke app, de bronoorzaak en waar mogelijk de instantie.
`/connector/v1/evidence/{id}` toont geredigeerde audit- en jobgegevens. Migratie
152 legt bij nieuwe bewijsstukken de appversie vast. Voor historisch bewijs
zonder vastgelegde versie meldt de connector `onbekend`.
Migratie 155 bewaart de bestaande jobbewijzen bij hervatting. Elke nieuwe
uitvoeringspoging krijgt een eigen auditbewijs met de gebruikte appversie.
Migratie 157 bewaart geredigeerde bewijzen bij retentie. Een afgeronde poging
krijgt een afzonderlijk bewijs met eindtijd en resultaat. De bewijsmigraties
vereisen een geverifieerde herstelset. Bij een dubbelzinnige overgang vanaf
schema 155 stopt de upgrade vóór de schemawijziging. Zie `docs/CONNECTOR.md`.
Een download houdt zijn ID bij dezelfde client wanneer een andere client dezelfde
torrent meldt. Een planpauze bewaart ook voor een wachtende job de annulering
met eindtijd. Het oorspronkelijke jobbewijs en het eindbewijs blijven afzonderlijk
opvraagbaar na onderhoud en herstart.
Zolang een overdracht zichtbaar blijft, houdt zij haar uitgegeven ID bij een
gewijzigde clientinrichting, een lege clientwachtrij en het verschijnen of
verdwijnen van de bijbehorende Arr-rij. Dit blijft gelden na een kernherstart.
Bij geweigerde opslag van de inrichting blijven de vorige sleutels en de
downloadvoortgang na herstart beschikbaar.

Rechten (scopes) op API-sleutels (S-P3-600; contract 1.3 §2.3 regels 2 en 3, C1.3-MGU-05). Eén migratie
(`005_api_key_scopes`, voegt alleen een kolom toe); sleutels zonder rechten (MSO, de Android-app) werken precies als
voorheen.
- **Kijker-sleutel met het recht `emergency_stop:on`** (bedoeld voor de Hub): mag lezen zoals een kijker en de
  noodstop aanzetten, nooit opheffen (403, ook via de app-bediening `POST /api/v1/app/control`). Staat de noodstop al
  aan, dan wijzigt zo'n sleutel niets (200 met de bestaande toestand; reden, door en sinds blijven staan; alleen de
  poging staat in de audit als `system.emergency_stop_repeated`). Elke andere route met
  een andere methode dan GET/HEAD geeft 403, ook de schrijfroutes die een gewone kijker wel mag. De controle zit
  centraal bij het aanmelden met de sleutel.
- **Alleen op rol kijker:** een onbekend recht (ook `wanted:search`, dat pas na besluit BG-05 kan komen) of rechten op
  een operator-sleutel geven 422 met een Nederlandse tekst; een lege lijst = geen rechten. Een recht dat deze versie
  niet kent (of een onleesbare waarde), opent niets; een operator-sleutel met rechten in de database wordt geweigerd.
- **API:** `POST /api/v1/auth/api-keys` neemt optioneel `scopes`; `GET /api/v1/auth/api-keys` en `GET /api/v1/auth/me`
  tonen `scopes` (nooit de sleutel). OpenAPI-export bijgewerkt. Zie `docs/SECURITY.md` §2a.
- **Web-UI (Peil, nl en en-US):** *Instellingen → API-sleutels* krijgt bij rol Kijker het veld *Rechten (scopes)* met
  de schakelaar *Noodstop activeren*; de lijst en de intrekdialoog tonen de rechten (een onbekend recht als
  *Onbekend* met reden). Terug naar Operator maakt de rechten leeg.
- **Niet gevalideerd:** een echte Hub-sleutel tegen de echte MediaGuard op de NAS.

Meerdere mediaservers tegelijk en aanmelden per server (Δ-MG-DUAL, Δ-MG-AUTH; contract 1.3 §2.3 regel 2,
C1.3-MGU-04). Besluiten: ADR-0022 en ADR-0023. Eén migratie (`150_mediaserver_servers`, voegt alleen toe); de
status-API krijgt er velden bij, geen veld verdwijnt.
- **Emby én Jelly Leon/Jellyfin tegelijk:** MediaGuard volgt elke gekoppelde mediaserver. De koppeling van 1.2.2
  (bijvoorbeeld Emby) is na het bijwerken zonder één handeling server 1: adres, sleutel en gekoppelde mappen blijven
  waar ze stonden ("nul-migratie"), dus de Emby-koppeling valt op geen moment weg. Extra servers (hoogstens 8) staan
  in eigen opslag met een eigen geheim.
- **Kijkpauze over alle servers:** nieuwe encodes wachten zodra iemand op één van de servers kijkt. Een fout of
  storing bij de ene server raakt de andere niet; een server zonder contact telt nog hoogstens 10 minuten mee.
- **Per server:** verversen na een vervanging, afspeeltest en controle op Nederlandse ondertitels, met de uitkomst
  per server; de samenvatting per overdracht is de slechtste uitkomst.
- **Aanmelden per server:** Emby houdt `X-Emby-Token`; Jellyfin en Jelly Leon 12.x krijgen
  `Authorization: MediaBrowser … Token="…"` (core en encoder). Een sleutel staat nooit in een adres of logregel; de
  logfilter maskeert nu ook `Token="…"` en `X-Emby-Token`. Een server wordt herkend aan zijn openbare info; alleen een
  server die zich als Jellyfin meldt, krijgt de nieuwe kop.
- **Status-API:** `GET /api/v1/mediaserver/status` houdt alle velden van 1.2.2 en krijgt `servers[]` erbij (soort,
  naam, adres, aan/uit, verbonden, laatste contact, aantallen; nooit sessies, titels of gebruikers). `POST /config` en
  `POST /test` nemen een optioneel `server_id`; zonder werken ze als voorheen. OpenAPI-export bijgewerkt.
- **Losmaken:** een server losmaken stopt het volgen zonder storing of incident; adres en sleutel blijven bewaard en
  weer koppelen is één handeling. Server 1 kan los, niet weg; een extra server kan ook verwijderd worden.
- **Web-UI (Peil, nl en en-US):** *Instellingen → Koppelingen → Mediaserver & ondertitels* toont een lijst
  mediaservers met per server *Gekoppeld*/*Ontkoppeld* en daarnaast de gemeten stand (*Gezond* alleen na een gelukt
  contact, anders *Storing* of *Onbekend* met de reden), toevoegen, wijzigen, losmaken, weer koppelen en verwijderen.
- **Upgradebewijs — HARDE EIS:** de alles-in-één-rooktest (`scripts/aio-smoke.py`, ook in `release.yml`) vergelijkt nu
  per tabel rijen en inhoud vóór en na de upgrade van de gevulde 1.2.2-database en is rood bij elk verlies.
- **Contracttest met echte servers** (`tests/contract/mediaserver/`): Emby 4.10.2.0 en Jellyfin 12.4 op digest, de
  echte vorige release (1.2.2) en daarna de kandidaat op dezelfde datamap; al het verkeer van MediaGuard loopt via een
  loggend doorgeefluik. 24 tests, 113 controles; in CI in de zware run (job `mediaservers`). Uitkomst: `RESULTS.md`.
- **OpenSubtitles-aanmelding:** kaatst `/login` bij een fout het wachtwoord of de gebruikersnaam terug, dan staan die
  in geen enkele vorm (letterlijk, JSON-, URL- of HTML-gecodeerd) in de foutmelding; net als de sleutels uit de koppen.
- **Encoder-koppelingen:** `PATCH /api/integraties/<soort>` weigert een nieuwe sleutel met onverwachte tekens (422, zoals de testknop); een adres met stuurtekens of witruimte aan de rand geeft 422 in plaats van 500.
- **Ondertitelkaart op een smal scherm:** uitslag en melding onder "Opslaan en testen" schuiven bij verschijnen helemaal in beeld, niet meer half achter de ondernavigatie (390 px).
- **Android-app ook in en-US** (ADR-0023): de taal volgt Android (systeemtaal, of vanaf Android 13 de taal per app);
  Nederlands blijft de standaard. Getallen, datums en tijden volgen de taal. Teksten die MediaGuard zelf aanlevert,
  blijven Nederlands. De Nederlandse app is ongewijzigd (78 referentiebeelden gelijk); 6 Engelse beelden erbij.
- **Niet gevalideerd:** de echte NAS met de eigen Emby en kijkgeschiedenis, een echte Jelly Leon-image, echte spelers,
  een echte telefoon. Sessies in de contracttest zijn nagebootst met de sessie-API van de servers.

Contract 1.3 en Peil 1.1.1 toegepast (alleen de NU-punten van `CONTRACT_1.3_CONFORMITEIT.md` §6; geen migratie, geen
nieuwe of gewijzigde route, OpenAPI byte-gelijk). Besluiten: ADR-0021.
- **Kopieën met gepinde bron-commit** (C1.3-MGU-01): `PLATFORM_CONTRACTEN.md` 1.3 en `CONTRACT_1.3_CONFORMITEIT.md`
  byte-gelijk aan `lvos04/ai-server-manager@0a7143b`; Peil-kopieën naar 1.1.1 op dezelfde commit.
  `scripts/kopie-herkomst.py` controleert ze offline (core-tests) en tegen GitHub (CI-job `kopieen`): fout bij drift
  op de pin, waarschuwing bij een nieuwere bron (Peil: pinregel E08).
- **Upgradebewijs — HARDE EIS** (C1.3-MGU-03): kijkgeschiedenis en MediaGuard-voortgang blijven bij elke upgrade
  beschikbaar. `scripts/upgradebewijs.py` start de echte vorige release (1.2.2-aio op digest) op een fixture waarin elke
  tabel gevuld is, daarna de nieuwe versie, vergelijkt per tabel vóór/na, leest de voortgang terug via de API en bewijst
  terugzetten (vorige image + snapshot). Draait op elke push (core-kandidaat) en in `release.yml` vóór `publish`.
- **"Terug naar de Hub"** (C1.3-MGU-08): alleen adressen volgens contract 1.3 §3.2 (canonieke IPv4, IPv6 tussen `[]`,
  geen `%`-codering of IDN); ongeldig → 422 bij opslaan en geen link in de UI.
- **Peil 1.1.1:** nieuwe aliaslaag zet focusring en scroll-padding zelf terug; de eigen kopie in `peil-mg.css` is weg.
  Android-tokens opnieuw gegenereerd. Volledige Peil-matrix (axe, contrast, focus, 44 px) groen.
- **Contractkopie aanvulling C-12:** `PLATFORM_CONTRACTEN.md` en `CONTRACT_1.3_CONFORMITEIT.md` overgenomen van
  `lvos04/ai-server-manager@e88a290` (blijft 1.3); Peil blijft op `0a7143b`, elke set heeft nu een eigen pin.
- **EVIDENCE-test volgens §11 van 1.3** (`apps/core/tests/test_evidence_contract.py`).
- **Installatiedocs:** *Install via YAML* en losse containers staan expliciet als ontwikkeling/CI, geen
  installatiemethode.

QA-review contract 1.3 (onafhankelijke controle; geen nieuwe functies, geen migratie, OpenAPI ongewijzigd). Besluiten:
ADR-0021 punt 6.
- **Upgradebewijs nooit leeg groen:** een lege of halve meting vóór de upgrade gaf "niets verloren". Nu rood als
  `core/mediaguard.db` of `encode/app.db` ontbreekt, een tabel minder rijen heeft dan de fixture of de AV1-database niet
  gevuld is.
- **Upgradebewijs tegen de echte vorige release:** nieuwe stap `upgradebewijs.py volgorde` (CI en `release.yml`) leest
  tags en digest uit GHCR en weigert een `vorige-release.json` die niet de direct vorige gepubliceerde release is.
- **"Terug naar de Hub":** web weigerde `[fe8::1]` (geen link-local); core en web nu gelijk (differentiële test op 5545
  adressen).
- **Encoder-tests** van de vrije-ruimtebodem hangen niet meer af van de schijf van de testmachine.
- **Docs:** geen voorbeeldpool `tank` meer als waarde; de dev-compose heeft geen standaardpad meer (de drie paden zijn
  verplicht); README §3.3 geeft geen *Install via YAML*-stap meer.

QA na de Peil-ronde (onafhankelijke controle van stap 1–5; geen nieuwe functies, geen versie-ophoging). Besluiten:
ADR-0020.
- **Hub-adres alleen voor een beheerder:** `system.hub_url` (link "Terug naar de Hub") kon door elke operator en de
  app-sleutel worden gewijzigd. Nu alleen een beheerder, net als `app.public_url`; lezen blijft voor iedereen.
- **OpenAPI-export in de repo** (`docs/openapi/mediaguard.openapi.json`, `scripts/export-openapi.py`) met een
  drift-test in de core-job van CI; de inhoud is byte-gelijk aan die van vóór de ronde (383 paden).
- **Peil-e2e volgens de volledige matrix van ONTWERPTAAL §12:** 320/360/390/768/1024/1440 × licht én donker, plus
  tekst ≥ 14 px, geen ellips, geen kopsprongen, doelen ≥ 44 × 44 px op de hele pagina, `prefers-reduced-motion` en
  forced colors.
- **Geen stille overslag meer in de e2e:** `design-shots` valt buiten een gewone run; de N13-tellertest zet zelf een
  aandachtspunt klaar in plaats van zichzelf over te slaan.
- **Hooktests met een tijdgrens zonder koude start** (warme aanroep + `gc.collect()` vóór de meting; grenzen
  ongewijzigd). Deze tests faalden af en toe op de GitHub-runner.

Ontwerpronde Peil 1.1.0, stap 5 — onafhankelijke ontwerpreview van de omgezette app (alleen uiterlijk, teksten en
toegankelijkheid; routes, API, foutformaat, datamodel, poorten en installatie ongewijzigd; OpenAPI byte-gelijk; geen
nieuwe versie). Verslag: `docs/ontwerp/PEIL_REVIEW.md`, besluiten: ADR-0019.
- **Tabellen en kalender op 1024–1279 px:** werden tot één letter breed geknepen; nu kaartenlijst/omlopende dagen
  zodra de inhoud smaller is dan 60 rem; de koppelingsmatrix wordt onder 90 rem een kaart per instantie (geen
  afgekapte kolomkoppen meer).
- **Links weer als link te zien** (onderstreept, linkkleur) en **44 px** voor losse links, categoriechips, vaktermen
  en selectievakjes in tabellen.
- **Status eerlijker:** elke statuspil met icoon; open instellingen en planwijzigingen niet meer rood/groen; Nog niet
  gecontroleerd = Onbekend; koppelingsmatrix met een teken per cel; als de core of AV1-engine niet antwoordt staat er
  Onbekend met de reden (geen "—", eindeloos laden of "Nog geen metingen"); de lijngrafiek tekent geen vlak meer over
  een meetgat maar een gearceerd vak "Geen meting".
- **StatKaarten met Bron en Bijgewerkt** op Overzicht, Ruimte en Ontbrekend.
- **Teksten (NL + en-US):** geen "Doorgaan", "In orde" of "Beperkt automatisch" meer; kortere melding als de
  AV1-engine niet antwoordt; laatste foutpagina in Peil (licht/donker).
- **Tests:** de Peil-e2e telt nu elke axe-overtreding en controleert links, selectievakjes en Onbekend-kaarten; nieuwe
  unit-tests. Schermafdrukken en metingen in `docs/screenshots/peil/review/`. NIET GEVALIDEERD: schermlezer, echte
  telefoon, echte NAS.

Ontwerpronde Peil 1.1.0, stap 4 — de Android-app in de ontwerptaal Peil (alleen uiterlijk; functies, API-aanroepen,
rechten, ondertekening en installatie ongewijzigd; geen nieuwe versie):
- **Peil-stijl** in alle schermen van `apps/android`: kleuren gegenereerd uit `design/ontwerptaal/tokens.json`
  (licht/donker volgt het systeem; `tools/peil_tokens.py`, drifttest), systeemfont (Inter is weg), geen tekst onder
  14 sp, kaarten met een rand, hoeken 8 dp, knoppen/tabs/schakelaars van minstens 48 dp, dezelfde lucide-iconen als de
  web (vector drawables; `material-icons-extended` is weg).
- **Status eerlijker:** icoon + woord + vorm (nooit alleen kleur); groen alleen voor gemeten gezondheid ("Alles
  gezond"); Compleet, Geleverd en noodstop "Uit" zijn neutraal; noodstop aan is **Noodstop actief** (Gepauzeerd);
  verouderde gegevens gestippeld met "Laatst bekend · …", ook op de tegels; **Wat actie nodig heeft** met een icoon
  per soort en een slot voor een voorwaarde ("Dit is geen storing; er wacht een voorwaarde."); GPU/CPU met
  `microchip`/`cpu` in de baankleur; "Waar ging de ruimte heen" in grafiekkleuren (niet verklaard gearceerd).
- **Leesbaar op 360 dp en met grote letter:** tabs lopen om in plaats van buiten beeld te vallen, titels en uitleg
  zonder ellips, bovenbalk en ondernavigatie breken nooit midden in een woord.
- **Tests:** schermafdrukken in de repo (Paparazzi, 18 schermen × licht/donker × 360/393 dp + grote letter) die CI
  vergelijkt (`verifyPaparazziDebug`), plus tests voor de tokens, het contrast van alle gebruikte kleurparen en de
  Peil-woorden. `android.yml` draait nu op elke branch die de app raakt. Niet-ondertekende release-build met
  `MG_ANDROID_UNSIGNED=1`. Afdrukken "na" in `docs/screenshots/peil/android/`. Besluiten: ADR-0018.
  NIET GEVALIDEERD: echte telefoon, emulator, TalkBack.

Ontwerpronde Peil 1.1.0, stap 3 — de web-UI in de ontwerptaal Peil (alleen uiterlijk + de twee toegestane
toevoegingen; routes, API, foutformaat, datamodel, poorten en installatie ongewijzigd; OpenAPI byte-gelijk):
- **Peil-stijl** in de hele web-UI: tokens uit `ontwerptaal.css` (versie-gepinde kopie, `npm run check:peil`), de
  gedeelde aliaslaag en `styles/peil-mg.css`; Tailwind 4 + shadcn/ui (Button, Badge, Dialog) met de Peil-codemod;
  systeemfont (Inter en JetBrains Mono zijn weg), body 16 px en geen tekst onder 14 px; bedienbare elementen 44 px;
  tweekleurige focusring die nooit achter kop- of ondernavigatie valt; standaardthema **Systeem**.
- **Status eerlijker:** groen alleen voor gemeten gezondheid; beschikbaarheid (Binnen, Ontbreekt, Verwacht, …) is
  neutraal met een eigen icoon; Onbekend gestippeld, nooit met een pauze-icoon; noodstop actief als Gepauzeerd;
  bibliotheek vergrendeld als voorwaarde ("Dit is geen storing"); Overzicht met een totaalstatus los van **Wat actie
  nodig heeft**; een onbereikbare AV1-engine is **Onbekend — AV1-engine reageert niet**; foutmeldingen met code en
  een kopieerbare **Trace-ID**; verouderde gegevens gestippeld en gearceerd. Woorden in NL en en-US.
- **Nieuw: "Terug naar de Hub"** in de zijbalk (en bovenaan het profielmenu op telefoon/tablet), alleen als de
  nieuwe, optionele instelling **Hub-adres** (`system.hub_url`, Instellingen › Systeem) een geldig adres heeft.
- **Nieuw: tabelweergave en toetsenbord bij elke grafiek** (Belasting + Geheugen, Besparing per dag, Opslagtrend,
  Verdeling, Episodekaart): "Toon als tabel", pijltjestoetsen lezen per punt voor, een dag zonder meting is een gat
  ("Geen meting"), nooit 0. Belasting toont hooguit drie lijnen; cache staat in een eigen grafiek.
- **Toegankelijkheid:** axe (WCAG 2.2 AA-set) zonder ernstige fouten op de hoofdschermen en in de dialogen; de
  profielknop draagt de zichtbare initialen in zijn naam; de noodstopknop heeft op de telefoon een naam; geen
  interactief element meer in een uitklapkop; scrollende tabellen zijn met het toetsenbord bereikbaar.
- **Tests:** vitest-unit-tests voor de web-UI en een Peil-e2e (320–1440 px, axe, toetsenbord, grafieken, Hub-link);
  CI draait beide. Schermafdrukken "na" in `docs/screenshots/peil/na/`. Besluiten: ADR-0017.

Ontwerpronde Peil 1.1.0, stap 2 (alleen documentatie; aan de app is niets gewijzigd):
- **Versie-gepinde kopie van de ontwerptaal Peil 1.1.0** in `design/ontwerptaal/` (O-14): herkomstkop met bron,
  versie en sha256; `HERKOMST.md` met het controlecommando.
- **Nulmeting "voor"** in `docs/screenshots/peil/voor/`: web-afdrukken van de echte app met testgegevens (30 schermen ×
  360/390/768/1440 × licht/donker, plus tabs en toestanden), metingen per afdruk (overloop, doelen, tekstmaten, axe) en
  een Tab-doorloop; Android-afdrukken met Paparazzi (16 schermen × 360/393 dp × licht/donker).
- **Omzettingsontwerp** `docs/ontwerp/PEIL_MIGRATIE.md` en **ADR-0016** (interpretaties): per scherm en component de
  vertaling naar Peil, de twee webfasen, "Terug naar de Hub", tabelweergave en toetsenbord bij de grafieken, het
  Android-thema uit `tokens.json`, en welke tests geraakt worden.

Testfouten gerepareerd vóór de ontwerpronde (ADR-0015):
- **Web: Inter wordt nu echt gebruikt.** De font-variabelen stonden op `<body>`, terwijl `--mg-font` ze op `:root`
  zocht. Daardoor viel de hele app terug op het systeemfont (met Noto Sans 3 px zijwaarts scrollen op 390 px).
- **Web: statuschips lopen om** in plaats van buiten hun pil te steken (`max-width: 100%`, tekst mag omlopen).
  Op één regel zien ze er hetzelfde uit.
- **Web: geen 'CSRF-controle mislukt' meer** bij een wijziging of upload direct na het openen van een pagina. Een
  wijziging wacht nu (hooguit 10 s) tot de sessie het CSRF-token heeft. Lezen loopt nog steeds parallel.
- **Web: Activiteit → Problemen crasht niet meer** voor een beheerder zonder tweestapsverificatie. Core stuurt die
  rijen zonder knoppen (zonder `actions`), en de lijst ging daar onderuit.
- **Encodertests in het toolchain-image** halen de echte VMAF-poort (93, ongewijzigd). De snelle testencodes
  gebruiken CRF 22/28 in plaats van 50/45, die terecht werden afgekeurd (VMAF ≈ 82–89). Verder: de nep-vainfo
  in de GPU-proefladdertest, beide vloeren in de proeftest, en een vaste geheugenmeting in de planner-claimtests.
  Die faalden alleen op runners met weinig RAM.

## 1.2.2

Verbeterronde (40 punten uit de verbeterlijst van 8 november; die staat niet in deze repo):
- **Bewaking zonder dat de app open is**: een achtergrondcontrole (elke 5 min) pusht problemen
  direct en ruimt de melding zelf op als het weer loopt: AV1-baan of GPU staat stil met werk,
  aanvraag zonder voortgang, noodstop > 2 uur, Seerr-sync faalt, achtergrondtaak doet niets,
  TrueNAS-pool gedegradeerd (opruimen van originelen pauzeert dan).
- **Geen vals alarm**: kijken via Emby, handmatige pauze en stille uren maken Overzicht niet meer
  rood; bewuste keuzes kun je wegzetten met 'Bewust zo gekozen'.
- **Achtergrondtaken herstarten zichzelf** na een fout, met laatste geslaagde ronde per taak
  (Systeem → Achtergrondtaken); één kapotte aanvraag stopt de leveringen niet meer.
- **Back-ups**: back-up, herstelbundel en nachtonderhoud los van elkaar; alleen gecontroleerde
  back-ups tellen mee; melding bij een mislukking. Back-ups van vóór een update staan in de app
  en zijn terug te zetten (met de encoder-database).
- **Leveringen**: downloads worden niet meer na 2 uur weggegooid (de vastloper-controle met jouw
  6 uur beslist); verwijderde titels komen niet terug via Seerr; per aanvraag 'Stop', 'Nu
  opnieuw' en 'Nu zoeken'; verkeerde afleveringen én films gaan via de quarantaine en zijn terug
  te zetten; het MediaGuard-profiel geldt alleen voor nieuwe Seerr-aanvragen, nooit voor een
  profiel dat je zelf koos of gemigreerde titels.
- **Noodstop overal**: ook downloadbewaking, auto-import, opruimen, blokkeren en profielen
  wachten; Sonarr/Radarr-hooks blijven de noodstop volgen als core herstart.
- **AV1**: wachtrij per baan, zodat de GPU niet stilstaat achter CPU-werk; VMAF met time-out en
  zonder stil doorlaten als meten mislukt; duidelijke foutmeldingen; een update breekt lopende
  encodes netjes af.
- **Beveiliging**: gevaarlijke instellingen alleen voor beheerders (app-sleutel en operator niet);
  inlogrem met vertraging; echt IP achter Cloudflare; https in de koppel-QR; encoder-brug en
  API-documentatie dicht vanaf internet; wachtwoordwijziging logt andere apparaten uit.
- **Android-app**: pushmeldingen staan na het koppelen aan, met 'Testmelding' en waarschuwing bij
  ontbrekende rechten; 'Wacht op jou' met uitleg en knoppen; 'Niet bijgewerkt sinds …';
  echte 'Laatste 24 uur'; dagoverzicht op een vast tijdstip; opnieuw koppelen zonder herstart;
  geen crash bij beschadigde sleutelopslag.
- **Web op de telefoon**: Opslaan niet meer onder de navigatie, waarschuwing bij niet-opgeslagen
  wijzigingen, 'Instellingen voor deze titel' op de detailpagina, Aanvragen met leverstatus
  bovenaan, 'gepauzeerd (noodstop)' in plaats van 'bezig'.
- **Updates**: melding als er een nieuwe versie is (server en app); 'Nieuw in deze versie' bij
  gewijzigde standaarden; echte logbestanden (logniveau werkt, ook in de supportbundel).
- **Releases**: worden pas gepubliceerd na groene tests en een rooktest van het alles-in-één-image
  op een database van een eerdere versie; versietags worden nooit overschreven.

## 1.2.1

- **Seerr ↔ Sonarr/Radarr**: MediaGuard geeft Seerr voortaan het LAN-adres van de NAS in plaats
  van het interne 127.0.0.1 van de alles-in-één-container (ook bij automatisch inrichten en de
  afwijkingscontrole), zodat de koppelingen in Seerr werken en niet meer worden teruggezet.
- Android-CI bouwt weer (setup-android zonder het verdwenen pakket 'tools'); handmatig starten
  hangt de APK aan de release.

## 1.2.0

- **Nieuw ontwerp**: vijf onderdelen (Overzicht · Activiteit · Bibliotheek · Ruimte · Aanvragen) plus
  Instellingen; hooguit één rij tabs per pagina; Instellingen op één pagina met zoeken en
  inhoudsopgave; alle oude adressen sturen door (inventaris: docs/design/2026-11-feature-inventory.md,
  afgedwongen door tests voor routes en instellingen).
- **Seizoenen en afleveringen** aan/uit in de bibliotheek, met 'meteen zoeken'.
- **Kwaliteit en upgrades** per bestand: custom formats met scores, doel gehaald?, en per upgrade
  de reden (oud → nieuw, welke formats, bron, AV1).
- **Aanvragen (Seerr)** in de web-app: zoeken, trending, aanvragen per seizoen, leverstatus.
- **Android-app** (APK bij de GitHub-release): dagoverzicht met dagelijkse melding, Seerr-aanvragen,
  status en bediening, bibliotheek; koppelen via QR (Instellingen → API-sleutels).
- **Anime op de GPU**: haalt het proefstuk het VMAF-doel niet, dan direct via de CPU ('omgeleid',
  geen fout); na 2 afkeuringen gaat de rest van de serie via de CPU.
- **Trage CPU-jobs**: na een vastloper een snelle route; jobs die > 12 uur zouden duren worden
  overgeslagen (instelbaar); lange jobs wijken overdag voor korte.
- **Dolby Vision-voorbewerking** toont voortgang; vastloper-controle kijkt naar verwerkte bytes.
- **'Geen winst — origineel blijft'** telt niet meer als fout.
- **Sonarr 'matched by ID'**: zulke downloads (ook anime met absolute nummering) importeert
  MediaGuard zelf via ManualImport.
- Thema-keuze op het apparaat wint van de serverinstelling.

## 1.1.2

Rapport 8 (veldtest op een echte installatie; het rapport staat niet in deze repo) en de anime-upgradegolf:
- **AV1 staat niet meer stil op 'werkgeheugen'**: de ZFS-cache telt als beschikbaar geheugen en
  er is één zichtbare, instelbare reserve (standaard 4 GB) i.p.v. een verborgen 5 %; de melding
  toont de echte rekensom; na 30 min stilstand volgt een melding.
- **GPU krijgt weer werk**: het optimalisatieplan laat AV1-items altijd doorstromen; alleen
  zoek-items wachten op de downloadlimiet (gemeten uit de clients zelf).
- **Geslaagde herkansingen** worden overgenomen en overgedragen in plaats van 'mislukt' te blijven.
- **VMAF**: proefstuk uit het drukste deel van de video; na een afkeuring één herkansing met
  hogere bitrate (of via de CPU).
- **Upgradegolf**: kwaliteitsdoel van de MediaGuard-profielen haalbaar gemaakt (anime 2200);
  minimale scorewinst voor een upgrade; items die 2× in 7 dagen upgraden worden 14 dagen
  afgeremd; 'Engelse dub' herkent ook de eigen bestandsnaam na AV1; diagnose 'Waarom N upgrades?'.
- **Opslagoverzicht**: geen dubbele tellingen meer (negatief 'onverklaard'), uurlijkse metingen.
- Downloadteller klopt, geen dubbele grab binnen 2 uur, geen dubbele regels in Recent.

## 1.1.1

- **SABnzbd-categorieën automatisch**: ontbrekende categorieën die Sonarr/Radarr gebruiken
  (bv. tv-anime, movies-anime) worden zelf aangemaakt; bestaande blijven onaangeroerd. Dit was
  waarschijnlijk de oorzaak van verdwijnende anime-downloads.
- **Vangnet voor niet-geïmporteerde downloads** (elke 30 min, alle clients en categorieën):
  eenduidige gevallen worden alsnog geïmporteerd, twijfel gaat naar de AI binnen de eisen, items
  uit de prullenbak worden eerst teruggezet en onterecht geblokkeerde releases weer vrijgegeven.
  De opruimer wacht tot dit vangnet het geprobeerd heeft. Zichtbaar onder Activiteit → Downloads.

## 1.1.0

Rapport 7 (veldtest op een echte installatie; het rapport staat niet in deze repo): meer werk naar de GPU en een rustigere wachtrij.
- **HDR10+ via de GPU** (als HDR10, zoals al ingesteld); wachtende HDR10+-jobs verhuizen vanzelf.
- **HDR10-metadata uit de GPU-encoder** wanneer de runtime dat doet; mkvmerge alleen nog als terugval.
- **Betere GPU-kwaliteit per MB**: lookahead en adaptieve B-frames (met automatische terugval),
  bitrate bijgestuurd op de VMAF van het proefstuk (doel 95, instelbaar).
- **GPU-plekken automatisch gemeten** (1/2/4 tegelijk) en het snelste aantal gekozen.
- **Dolby Vision 8.1**: nieuwe keuze 'behouden (CPU)' of 'omzetten naar HDR10 (GPU)'; standaard behouden.
- **Vangnet** ruimt op tot 85 % en maakt vooraf ruimte: geen pauzes meer op 'quarantaine vol';
  één getal voor de quarantaine.
- **Downloads weer zichtbaar**: direct uit SABnzbd/qBittorrent (ook de oude installaties tijdens de
  migratie); 'downloadclient niet bereikbaar' in plaats van 0.
- Voortgang tijdens proefstuk en meten; geen dubbele regels in Recent; één eenheid (GiB) voor
  besparingen; tweede CPU-plek alleen na een geslaagde proefperiode.

## 1.0.0

Eerste stabiele versie. Getest in zes rondes op een echte TrueNAS met Intel Arc A310 en Emby.
Testrapport 6 (veldtest op een echte installatie; het rapport staat niet in deze repo) en nieuw:
- **Opslag: wat kwam erbij** (Activiteit → Opslag & downloads): per 24 u / 7 d / 30 d wat er is
  gedownload of geüpgraded (per titel, bron en grootte), AV1-besparing, quarantaine/vangnet,
  downloadmappen en 'onverklaard'; dagelijks en wekelijks als melding, plus een melding bij
  sterke groei (standaard 200 GB per dag).
- **Noodstop** pauzeert ook AV1-encodes (zonder werkverlies) en hervat ze na opheffen.
- **Vastlopers**: elke CPU-plek eigen kernen; trage maar rekenende encodes worden niet meer
  gestopt; diagnose in het joblog; na 2× vastlopen een andere route; baan schaalt zelf terug.
- **Quarantaine**: weesbestanden (o.a. 252 GB uit de herstartlus) veilig opgeruimd; geen
  dubbele opruimronde meer; vangnet duidelijk zichtbaar; melding bij gewijzigde standaarden.
- Grabgolf na noodstop afgeremd; onbetrouwbare releasegroepen (<10 % import) tegengehouden.
- 'Activatie uitgesteld' noemt wat blokkeert en wanneer het opnieuw wordt geprobeerd.
- Noodstop-venster sluit niet meer bij typen; ZFS-cache apart in de geheugengrafiek.

## 0.3.8

Testrapport 5 (veldtest op een echte installatie; het rapport staat niet in deze repo) en de ontbrekende functies:
- **Harde CPU-grens**: encodes draaien op vaste kernen (75 % → 21 van 28); de GPU-baan wordt niet
  meer stilgezet door eigen CPU-encodes; de app blijft snel.
- **Kwaliteitsmeting**: VMAF (zelf meegebouwd) op 3 steekproeven per encode, onder 93 blijft het
  origineel; 3 vergelijkingsbeelden per omzetting.
- **HDR10+** standaard als HDR10 via SVT (libaom alleen bewust); duur vooraf geschat, jobs > 6 uur
  's nachts.
- **Verdwijnende downloads**: oorzaak gevonden (historie op serie- i.p.v. aflevering-ID); na 3×
  verdwenen 24 uur pauze met de SAB-reden; geweigerde releases geblokkeerd voor alle indexers.
- **Meldingen** via ntfy (QR, zonder account), Pushover, Telegram, Discord, Slack, e-mail, webhook;
  dagelijks en wekelijks overzicht ('Wat is er gebeurd').
- **Emby-koppeling** (ook Jellyfin/Plex): verversen na overdracht, afspeeltest, AV1 pauzeren tijdens
  kijken, recent bekeken niet omzetten; **NL-ondertitels** via Bazarr of OpenSubtitles.
- **Beveiliging**: tweestapsverificatie, ingelogde apparaten, herstelbundel automatisch buiten de NAS.
- Vangnet ook bij 'Direct verwijderen' (48 uur / 500 GB), opslagprognose, downloadbronnen-pagina,
  uitlegpagina 'Hoe werkt MediaGuard', elke instelling in de app met Nederlandse uitleg.

- **Meldingen buiten de browser** (Instellingen → Meldingen): ntfy (kant-en-klaar privé-onderwerp
  met QR-code), Pushover, Telegram, Discord, Slack, webhook en e-mail, elk met testknop. Per soort
  melding (fouten, wacht op jou, AV1 klaar, downloads, opslag, beveiliging): direct,
  dagoverzicht of nooit. Herhalen bij storing, uurmaximum per kanaal.
- **Dag- en weekoverzicht** (08:00, instelbaar) en Activiteit → Wat is er gebeurd.
- **Herstelbundel buiten de NAS**: automatisch naar een andere map, WebDAV, S3 of e-mail, met
  controle (Systeem → Back-ups).
- **Tweestapsverificatie** met QR en herstelcodes, optioneel verplicht voor beheerders;
  ingelogde apparaten met op afstand uitloggen; aanmeldgeschiedenis (Instellingen → Beveiliging).

## 0.3.7

Testrapport 4 (veldtest op een echte installatie; het rapport staat niet in deze repo):
- **Kwaliteitsondergrens CPU-encodes**: CRF per resolutie en HDR/DV (4K HDR/DV 21), plus een
  minimale bitrate (4K HDR/DV 8 Mbit/s, 1080p SDR 1,5); te laag → één herkansing, anders blijft
  het origineel. Dolby Vision-RPU per frame wordt gecontroleerd.
- **Banen vallen niet meer stil**: geheugencontrole gebruikt MemAvailable (ZFS-cache telde als
  bezet); herstelde jobs direct terug; reden zichtbaar als een baan niet start.
- 4K-CPU-terugval na GPU met snellere preset, bij voorkeur 's nachts; vastgelopen encode na 15 min
  gestopt met oorzaak.
- Meting na omzetting klopt (was een weergavefout), tijden in Nederlandse tijd, filmpagina's met
  Video en audio en Conversies, AV1-grootte in de bibliotheek.
- Downloadlus gestopt (geen voorkeur meer voor PROPER/REPACK), 'niet meer in de client' alleen
  als dat echt zo is, slechte releasegroepen worden vermeden.
- Oude PermissionError-jobs vanzelf opnieuw; teruggezette bestanden tellen niet als fout.
- Seerr-afwijking herstelt zichzelf; tellers, audit en meldingen kloppen en zijn Nederlands.
- Betere versies downloaden gaat automatisch binnen de quota.

## 0.3.6

Testrapport 3 (veldtest op een echte installatie; het rapport staat niet in deze repo) en 'set it and forget it':
- **Leveringsgarantie**: elke Seerr-aanvraag wordt zonder interactie gevolgd tot hij volgens de
  eisen geleverd is (Activiteit → Aanvragen); bij twijfel beslist de AI binnen de eisen.
- **AI zonder goedkeuring**: voorstellen worden automatisch uitgevoerd of met de veilige
  standaard afgehandeld; niets wacht meer op de gebruiker.
- **Downloads opruimen**: geïmporteerde, mislukte, verweesde en uitgeseede downloads gaan
  automatisch naar een prullenbak (7 dagen), met automatische padherkenning.
- **Encoder**: geen pogingenlus meer (grens geldt overal), engine blijft bereikbaar onder last,
  max. 2 4K-encodes per baan, GPU-preset medium/slow, hardware-decode op de Arc, eerlijk
  CPU-budget, bitrate-ondergrens voor GPU-encodes, voortgang in het logboek.
- **Autopilot** blijft indienen (niet-geplaatste films blokkeren de wachtrij niet meer).
- **Importfouten**: echte reden uit SABnzbd/qBittorrent, automatisch blokkeren en opnieuw zoeken;
  door Radarr geweigerde downloads automatisch weg.
- Custom format 'DV5 groot' geldig; herstellus stopt na 3 weigeringen met de echte fout.
- Fouten verdwijnen na een geslaagde herkansing, links naar jobs werken, prognose in weken,
  eigen mediainfo na overdracht, nette teksten (geen ruwe dicts), audit-tabel leesbaar.


- **Leveringsgarantie** (Activiteit → Aanvragen, docs/DELIVERY.md): elke Seerr-aanvraag wordt
  zonder interactie gevolgd tot hij volgens de eisen geleverd is. MediaGuard keurt wachtende
  aanvragen goed, zet anime in de anime-instantie, dwingt het MediaGuard-profiel en de
  aangevraagde seizoenen af, zoekt met terugvaltijd, vervangt mislukte downloads en
  vastzittende imports en werkt Seerr bij na levering. Keuzes ('anime of niet?') neemt de AI
  binnen de eisen; alleen wat niemand kan oplossen komt als informatieve melding.

## 0.3.5

Alle punten uit testrapport 2 (veldtest op een echte installatie; het rapport staat niet in deze repo):
- **Geen herstartlus meer**: de levenscontrole doet geen zwaar werk, is geduldiger en herstart
  nooit zolang ffmpeg rekent; na 3 onderbrekingen 'Mislukt' met oorzaak; joblog per fase.
- **Werkgeheugen en CPU**: geen nieuwe encode boven 80 % RAM; OOM duidelijk gemeld; decode-
  threads tellen mee in de CPU-limiet; encodes met lagere prioriteit; GPU-bezetting gemeten.
- **Eerst controleren, dan vervangen**: ontbrekende sporen = origineel blijft; mislukte
  vrijgave na vervangen = origineel automatisch terug; standaard alle ondertitels/audio.
- Geen dubbele of zinloze encodes (al AV1, bestaand resultaat, proefstuk van 60 s).
- Eén telling voor fouten/aandacht met doorklik; importmeldingen per item, automatische
  handmatige import bij een eenduidige ID-match; collecties naar de nieuwe map; tweelingmappen.
- Migratie: vinkje pas na echte overstap, verouderde scan opnieuw, >50 % ontbrekend = NO-GO.
- Optimalisatieplan: 'Bespaart ±', downloaden vraagt een eigen akkoord, echte prognose.
- Snellere meldingen (paginering, samenvatting), gedeelde live-verbindingen, Nederlandse teksten.

## 0.3.4

- **HDR10 via de GPU**: statisch HDR10 gaat standaard naar de Arc. De AV1-bitstream krijgt
  PQ/BT.2020-signalering, mastering display en content light worden daarna met mkvmerge
  teruggezet en gecontroleerd. Klopt de metadata niet (of faalt terugzetten of de GPU-encode),
  dan gaat dezelfde job één keer opnieuw via de CPU. Dolby Vision en HDR10+ blijven op de CPU.
  Wachtende HDR10-encodes verhuizen mee naar de GPU.

## 0.3.3

- **GPU**: wachtende encodes verhuizen vanzelf naar de Arc zodra de GPU-baan werkt (en terug
  als hij wegvalt); alle SDR, ook 4K, gaat naar de GPU; HDR10/DV/HDR10+ blijven op de CPU.
- **Canary-rem** van de oude AV1-app geldt niet meer: MediaGuard beslist zelf.
- **Optimalisatieplan** weer te vinden vanaf AV1 (kaart + juiste link), met status per AV1-item.

- **API-sleutels** voor koppelingen zoals Media Source Optimizer: header `X-Api-Key`, rol
  viewer of operator (nooit admin), aan te maken en in te trekken onder Instellingen →
  Gevorderd → API-sleutels. Alleen een hash wordt opgeslagen; de sleutel wordt één keer
  getoond. Ongeldige, ingetrokken of verlopen sleutels geven 401 zonder terugval op de cookie;
  rate limit op mislukte pogingen per IP; audit `apikey.created/revoked/rejected`; `mgk_…`
  wordt in logs gemaskeerd. OpenAPI documenteert `securitySchemes.apiKey`.
  Zie `docs/INTEGRATIONS.md` en `docs/SECURITY.md` §2a.

// Onderhoud: back-ups van vóór een update terugzetten (rapport 17).
export const nl = {
  "system.backupPreUpdate": "vóór update",
  "system.backupStaged": "Staat klaar om terug te zetten",
  "system.restorePreUpdateBody": "Deze back-up is van vóór een update en bevat ook de database van de AV1-engine (als die erbij staat). Hij wordt niet meteen teruggezet: MediaGuard zet hem klaar en wisselt de databases om zodra de app stopt. Stop daarna de app in TrueNAS, kies zo nodig de vorige versie en start hem weer. De huidige databases blijven bewaard. Typ de back-upnaam ter bevestiging.",
  "system.restorePreUpdate": "Klaarzetten",
  "system.staged": "Klaargezet: stop de app in TrueNAS om terug te zetten",
  "system.restoreAtStartBody": "MediaGuard zet deze back-up niet meteen terug maar bij de volgende start: eerst in een aparte database, met controle, en pas daarna wisselt hij om. De huidige database blijft bewaard. Herstart daarna de app in TrueNAS. Typ de back-upnaam ter bevestiging.",
  "system.stagedAtStart": "Klaargezet: herstart de app in TrueNAS om terug te zetten",
  "jobs.logsTruncated": "Je ziet alleen de laatste 2.000 regels.",
};

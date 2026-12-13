# ChatGPT-Zugriff auf Studienunterlagen

Im privaten Unterlagen-Repository zuerst `AI_INDEX.md` abrufen. Dann nur den
passenden Semesterindex und die Veranstaltungsindizes unter `ai_indexes/` lesen.
Die nummerierten Links jeder Zeile führen zu allen aktiven Markdown-Teilen eines
Dokuments in `extracted/`. Die Originalstruktur bleibt unter `materials/` erhalten.

Für Änderungen `AI_CHANGES.md` und bei Bedarf den Commitvergleich verwenden.
`AI_CHANGES.md` zeigt nur den letzten inhaltlichen Exportwechsel. Für zuverlässige
Vergleiche immer die Originalpfade und SHA-256-Werte vergleichen, keine Dateinamen
allein. Frühere Dateiversionen bleiben erhalten und können ebenfalls indexiert sein.

`SYNC_INDEX.json` behält Schema 1 und `documents[].path/sha256/bytes/sources`.
Hinzu kommen `ai_schema`, Original-/Markdownpfade, Semester, Veranstaltung,
heuristischer Dokumententyp, GitHub-Links, Zeitpunkte, Status, Seiten-/Folienanzahl,
Fristenbelege und Warnungen. Ohne lokalen Kursstatus wird die Veranstaltung aus
dem Ordner abgeleitet. Unbekannte Quellen werden nicht erfunden.

Status `completed` bzw. `completed_with_warnings` bedeutet technisch extrahiert,
keine fachliche Bestätigung. `partial`, `failed`, `pending` immer ausdrücklich
nennen. Kein aktuelles Markdown bedeutet nicht, dass die Originaldatei fehlt.
PDF-Formeln und Matrizen können ihre räumliche Struktur verlieren. Keine fehlenden
Formeln, Messwerte, Diagrammbeschreibungen, Jahreszahlen oder Fristen ergänzen.
Jeder Teil nennt seine Fundstellen; unsichere Grafiken verweisen auf die Originalseite.

Fristenfelder enthalten Originaltext, Fundstelle und ggf. Datumszeichenfolgen.
Relative Daten und fehlende Jahre bleiben unaufgelöst. Nicht jede Datumsangabe
ist eine Abgabefrist; die Hinweise sind unbestätigt und können historische Daten
oder Verneinungen enthalten. Labortermine zusätzlich im Original und in
`materials/AGENDA_INDEX.md` bzw. den vorhandenen Modulübersichten prüfen.

Die GitHub-Verbindung muss für das private Repository freigeschaltet bleiben.
Markdown-Dateien sind normale UTF-8-Git-Blobs, keine binären PDFs/LFS-Objekte.
Dateinamen/Links sind URL-kodiert; über die GitHub-Dateischnittstelle den dekodierten
Repositorypfad verwenden. Große Dokumente sind in begrenzte Teile aufgeteilt.
Die vorhandenen Automationen werden nicht automatisch verändert.

## Windows installieren

Das aktuelle Programm-Repository als ZIP herunterladen und separat entpacken.
Einen manuell gestarteten Sync mit Strg+C beenden und Chromium schließen.
In PowerShell im entpackten Ordner ausführen:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\Update-AIExtraction.ps1
```

Das Skript sichert installierte Programmdateien vor Änderungen, erhält eigene
`sources.json`-Einstellungen, installiert lokale Parser, führt die Tests aus und
arbeitet die vorhandenen Dokumente in begrenzten Durchläufen ab. Eine bereits
laufende Aufgabe `StudIP-Sync` wird für das Update angehalten und wieder gestartet.
Der Anmelde-/Browsercode wird nicht ersetzt. Bestehende Uploadkonfiguration bleibt
erhalten. Falls Upload noch nicht eingerichtet/aktiviert ist:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\Update-AIExtraction.ps1 -EnablePublishing -Repository 'https://github.com/cbass123220/studium-unterlagen.git'
```

Andere Installationspfade mit `-Target`, `-Python`, `-StudyRoot`, `-State` angeben.
Ein fremder Git-Stand wird nie durch Force-Push überschrieben. Ein sauberer, nur zurückliegender Exportklon wird automatisch per Fast-Forward
aktualisiert. Bei lokalen Änderungen oder auseinanderlaufender Historie stoppt
der Upload weiterhin zur manuellen Prüfung.

OCR benötigt lokale Tesseract-Sprachdaten `deu.traineddata` und `eng.traineddata`.
Falls vorhanden, unter `extraction.tessdata` deren Verzeichnis eintragen (oder
`TESSDATA_PREFIX` setzen). Das Programm lädt keine Sprach-/KI-Modelle automatisch
herunter und nutzt keine kostenpflichtige API. Ohne Sprachdaten werden Scanseiten
markiert und später erneut versucht. `extraction.ocr=false` schaltet OCR aus.

Standard: je Datei höchstens 45 Sekunden, 768 MiB Speicher, ein Worker und
insgesamt höchstens 120 Sekunden/30 Versuche je Verarbeitung. Anpassen in
`sources.json` unter `extraction`. Der separate Extraktionsordner liegt standardmäßig
neben der Statusdatei, also `C:\StudIP-Sync\extracted`. Unveränderte Dokumente werden
per SHA-256 übersprungen; fehlende oder veränderte Ausgaben werden repariert.
Fehler/Teilergebnisse werden frühestens nach einer Stunde erneut versucht.
Große PDFs setzen nach Abbruch an der letzten vollständig gespeicherten Seite fort. Andere Formate werden dokumentweise wiederholt. Alte erzeugte
Generationen bleiben erhalten; ausschließlich aktuell indexierte Teile verwenden.

TXT-Dateien nur im Studienordner ablegen, wenn sie für den Export bestimmt sind.
Versteckte Pfade, erkennbare Anmeldedateien, Literatur und Verlauf sind ausgeschlossen.
Es werden keine Browserprofile oder vollständigen Statusdateien exportiert.

Die öffentliche Quellenprüfung kann die Extraktion auch während einer Stud.IP-
Anmeldepause anstoßen. Ein Durchlauf kann Downloads um maximal das konfigurierte
Konvertierungsbudget verzögern. Der Prozessschutz und die bestehende Aufgabenplanung
bleiben zuständig; Suspendieren/Herunterfahren des Laptops pausiert weiterhin alles.

Originale über dem Exportlimit (maximal 90 MiB) bleiben lokal und erscheinen als
ausgelassen. Ihre konvertierten Texte können weiterhin exportiert werden. Bestehende
Git-LFS-Regeln werden geprüft: Markdown und Indizes müssen normale Git-Dateien
bleiben. Es werden keine neuen LFS-Regeln oder kostenpflichtigen Dienste aktiviert.

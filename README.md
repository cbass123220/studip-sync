# Stud.IP-Sync

Python-Programm zur stündlichen Synchronisation von Studienunterlagen aus Stud.IP und öffentlichen Dozentenwebseiten. Neue und geänderte Dateien werden erkannt, identische PDFs gemeinsam genutzt und Termine mit Quellenangaben in Markdown zusammengefasst.

## Funktionen

- Alle eingeschriebenen Stud.IP-Veranstaltungen einschließlich Unterordnern durchsuchen.
- Öffentlich verlinkte Vorlesungsskripte, Übungsblätter und Lösungen herunterladen.
- Öffentliche Quellen auch ohne gültige Stud.IP-Anmeldung prüfen.
- Änderungen per HTTP-Validatoren und SHA-256 erkennen, auch bei gleichem Dateinamen.
- Identische PDFs aus verschiedenen Quellen ohne zusätzliche lokale Kopie verwenden.
- Frühere Dateiversionen und eigene Bearbeitungen erhalten.
- Ankündigungen, Abgabefristen sowie Vorlesungs- und Klausurtermine mit Originalangaben erfassen.
- Widersprüchliche Jahreszahlen und möglicherweise veraltete Termine kennzeichnen.
- Weitere Webseiten über eine zentrale JSON-Konfiguration ergänzen.

## Voraussetzungen

- Python 3.10 oder neuer
- Internetverbindung
- Für Stud.IP: Playwright mit Chromium und eine manuelle Anmeldung
- Für den Windows-Autostart: Windows PowerShell und die Aufgabenplanung

Die Beispielsinstallation verwendet folgende Pfade:

| Zweck | Pfad |
| --- | --- |
| Programm | `C:\StudIP-Sync\Vollsync` |
| Python-Umgebung | `C:\StudIP-Sync\venv` |
| Studienunterlagen | `C:\Studium` |
| Browserprofil | `C:\StudIP-Sync\Browser-Profil` |

## Installation unter Windows

Repository herunterladen oder klonen. Im Projektordner ausführen:

```powershell
py -m venv C:\StudIP-Sync\venv
& 'C:\StudIP-Sync\venv\Scripts\python.exe' -m pip install -r requirements.txt
& 'C:\StudIP-Sync\venv\Scripts\python.exe' -m playwright install chromium
& 'C:\StudIP-Sync\venv\Scripts\python.exe' .\install_update.py
```

Bei einer bereits eingerichteten Python-Umgebung entfällt der erste Befehl. Vor einem Update den laufenden Prozess mit Strg+C beenden und seinen Chromium-Browser schließen. Das Installationsskript sichert bisherige Programmdateien unter `Programm-Sicherungen` und behält eigene Quellenkonfigurationen bei.

## Starten

Stud.IP und öffentliche Webseiten gemeinsam prüfen und anschließend stündlich synchronisieren:

```powershell
& 'C:\StudIP-Sync\venv\Scripts\python.exe' -u 'C:\StudIP-Sync\Vollsync\studip_sync.py' --watch
```

Bei Bedarf im geöffneten Chromium-Fenster bei Stud.IP anmelden. Das Programm und den Rechner für regelmäßige Abrufe laufen lassen. Strg+C beendet den Prozess. Der Ordner `Literatur` wird standardmäßig ausgelassen.

Nur öffentliche Quellen einmalig prüfen, ohne einen Browser zu öffnen:

```powershell
& 'C:\StudIP-Sync\venv\Scripts\python.exe' 'C:\StudIP-Sync\Vollsync\studip_sync.py' --once --public-only
```

Weitere Optionen sind über `--help` verfügbar, unter anderem `--dest`, `--state`, `--profile`, `--config`, `--interval` und `--exclude-folder`.

## Weitere Quellen konfigurieren

Die Datei `sources.json` ordnet Webseiten einem Modul zu. Die enthaltene Beispielquelle ist die öffentliche Lehrveranstaltungsseite für Lineare Algebra für Elektrotechnik der TU Braunschweig.

Ein zusätzlicher Eintrag im Array `sources` kann so aussehen:

```json
{
  "id": "weitere-la-seite",
  "enabled": true,
  "module": "la-et-2026-27",
  "url": "https://dozent.example/lehre/la/index.html",
  "allowed_prefixes": ["https://dozent.example/lehre/la/"],
  "max_depth": 2,
  "max_pages": 30,
  "pdf_metadata_pages": 6,
  "full_verify_hours": 24
}
```

Die Beispieladresse durch die tatsächliche Kursadresse ersetzen. Für ein anderes Fach zusätzlich unter `modules` Titel, Semester und einen relativen `fallback_path` anlegen. Eine optionale `studip_course_id` ordnet die Webseite einem bereits vorhandenen Kursordner zu.

Die Konfiguration wird vor jedem öffentlichen Durchlauf neu eingelesen. Abrufe bleiben auf `allowed_prefixes` beschränkt. Es werden tatsächlich verlinkte PDFs und HTML-Unterseiten durchsucht; nicht verlinkte Dateien und Zugriffsbeschränkungen werden nicht umgangen.

## Dateien und Terminübersichten

Neue Web-Dokumente werden im jeweiligen Modul unter `Dozentenwebseite` nach Skripten, Aufgabenblättern und Lösungen geordnet. Bereits vorhandene identische PDFs bleiben an ihrem bisherigen Ort und werden aus der Übersicht verlinkt. Geänderte Inhalte erhalten eine zusätzliche Datei mit Zeitstempel und Prüfsumme. Bestehende Unterlagen werden nicht gelöscht.

- `AGENDA_INDEX.md` verlinkt die Übersichten aller konfigurierten Module.
- `STUDIENAGENDA.md` enthält Dokumente, Ankündigungen, Termine und Quellen des Moduls.
- `_Sync-Verlauf` bewahrt vorherige automatisch erzeugte Übersichten auf.

Originaldaten bleiben unverändert. Bei widersprüchlichen Angaben werden die Quellen nebeneinander aufgeführt. Eine bereits selbst bearbeitete Markdown-Datei wird erhalten; eine neue generierte Fassung wird daneben abgelegt. Die Übersichten können für die wöchentliche Lernplanung bereitgestellt werden.

## Abgleich und Grenzen

Bedingte HTTP-Anfragen vermeiden erneute Übertragungen, wenn der Server passende Validatoren liefert. Ein erstmaliger Inhaltsvergleich unbekannter Quellen kann einen zusätzlichen Download benötigen. Ohne Validatoren wird der Inhalt erneut geladen und per SHA-256 verglichen, ohne eine zusätzliche gespeicherte Kopie anzulegen. Spätestens nach `full_verify_hours` erfolgt eine vollständige Nachprüfung, auch bei unverändertem ETag.

Die PDF-Terminsuche ist standardmäßig auf die ersten sechs Seiten begrenzt. Es erfolgt keine OCR für gescannte Dokumente. Die Erkennung erfasst ausdrücklich genannte Daten in unterstützten Formaten und ersetzt keine Prüfung widersprüchlicher Originalquellen.

Öffentliche Abrufe verwenden eine eigene HTTP-Sitzung. Stud.IP-Passwörter werden nicht abgefragt oder im Programm gespeichert. Das lokale Browserprofil kann Sitzungscookies enthalten. Browserprofile, heruntergeladene Dokumente, Protokolle und Statusdateien gehören nicht ins Repository und sind in `.gitignore` ausgeschlossen.

## Windows-Autostart

```powershell
Get-ChildItem 'C:\StudIP-Sync\Vollsync' -Filter '*.ps1' | Unblock-File
& 'C:\StudIP-Sync\Vollsync\Register-StudIPSync.ps1'
```

Die Aufgabe startet das Programm bei der Windows-Anmeldung mit normalen Benutzerrechten. Der interne Zeitgeber übernimmt die stündlichen Abrufe. Eine bestehende gleichnamige Aufgabe wird nicht überschrieben.

## Tests

```powershell
python -m unittest discover -v
```

Die Tests prüfen den Stud.IP-Parser, Unterordner, Dateiversionen, den Erhalt lokaler Bearbeitungen, HTTP 304, öffentliche Quellen, Duplikatvermeidung in beiden Richtungen, Datumswidersprüche und das Programmupdate. Öffentliche HTTP-Abläufe werden mit einem lokalen Testserver geprüft; ein Hochschulkonto ist dafür nicht erforderlich.

## Projektstruktur

| Datei | Aufgabe |
| --- | --- |
| `studip_sync.py` | Stud.IP-Abgleich und gemeinsamer Stundenbetrieb |
| `sync_core.py` | Status, Inhaltsindex und sichere Dateiablage |
| `public_sources.py` | Öffentliche Webseiten und PDF-Abrufe |
| `agenda_reports.py` | Termin- und Ankündigungserkennung, Markdown-Ausgabe |
| `sources.json` | Module und Quellen |
| `install_update.py` | Update einer vorhandenen Installation |
| `test_studip_sync.py` | Stud.IP-Regressionstests |
| `test_public_sources.py` | HTTP-, Konfigurations- und Update-Tests |

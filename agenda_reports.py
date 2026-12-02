"""Deterministic source extraction: keep source dates; never silently repair years."""
from __future__ import annotations
import hashlib
import re
from datetime import date
from pathlib import Path
from urllib.parse import quote
from bs4 import BeautifulSoup

DATE = re.compile(r'(?<!\d)([0-3]?\d)\.\s*([01]?\d)\.\s*(20\d{2})(?!\d)')
RELEVANT = re.compile(r'ankünd|termin|abgabe|ausgabe|klausur|einsicht|vorlesung|übung|uebung|anmeld|zertifikat|hochladen|bevollm', re.I)


def compact(text):
    return re.sub(r'\s+', ' ', text).strip()


def html_entries(html, url):
    soup = BeautifulSoup(html, 'html.parser')
    for tag in soup.select('script, style, nav, footer'):
        tag.decompose()
    entries, seen, heading = [], set(), ''
    for element in soup.find_all(['h1', 'h2', 'h3', 'h4', 'h5', 'li', 'p']):
        if element.name.startswith('h'):
            heading = compact(element.get_text(' ', strip=True))
            continue
        # A parent li must not repeat all nested list items.
        copy = BeautifulSoup(str(element), 'html.parser')
        for nested in copy.select('ul, ol'):
            nested.decompose()
        text = compact(copy.get_text(' ', strip=True))
        if not text or not RELEVANT.search(text + ' ' + heading) or text in seen:
            continue
        if len(text) > 2500:
            text = text[:2500] + ' [Auszug; vollständiger Text in der Quelle]'
        seen.add(text)
        entries.append({'text': text, 'heading': heading, 'source': url, 'location': 'Webseite'})
    return entries


def pdf_entries(path, url, max_pages=6):
    from pypdf import PdfReader
    reader = PdfReader(str(path), strict=False)
    entries, warnings = [], []
    if reader.is_encrypted and not reader.decrypt(''):
        return [], ['PDF ist verschlüsselt; Termine nicht automatisch auslesbar.']
    for number, page in enumerate(reader.pages[:max_pages], 1):
        text = page.extract_text() or ''
        # Dates and the surrounding original lines provide auditable evidence.
        lines = [compact(line) for line in text.splitlines() if compact(line)]
        for index, line in enumerate(lines):
            if DATE.search(line):
                snippet = compact(' '.join(lines[max(0, index-1):min(len(lines), index+2)]))
                if RELEVANT.search(snippet):
                    entries.append({'text': snippet, 'heading': Path(path).name, 'source': url,
                                    'location': f'PDF Seite {number}'})
    if not any((page.extract_text() or '').strip() for page in reader.pages[:1]):
        warnings.append('PDF enthält keinen auslesbaren Text; keine OCR durchgeführt.')
    if len(reader.pages) > max_pages:
        warnings.append(f'Terminsuche auf die ersten {max_pages} PDF-Seiten begrenzt; kein vollständiger Terminbeweis.')
    return entries, warnings


def assignment_number(text, filename=''):
    match = re.search(r'(?:uebungsblatt|übungsblatt|aufgabenblatt)[_\s-]*(\d+)', filename + ' ' + text, re.I)
    if not match:
        match = re.search(r'(\d+)\.\s*(?:Übungsblatt|Ubungsblatt|Uebungsblatt)', text, re.I)
    return int(match.group(1)) if match else None


def extract_findings(entries, filename=''):
    findings, seen = [], set()
    for entry in entries:
        text, heading = entry['text'], entry.get('heading', '')
        matches = list(DATE.finditer(text))
        if not matches:
            continue
        number = assignment_number(text, filename)
        lower = text.lower()
        # The first date in "Einsichtnahme zur Klausur vom ... findet am ..."
        # is a referenced exam date, not the date of the inspection itself.
        if 'einsicht' in lower and len(matches) > 1 and 'findet' in lower:
            matches = matches[-1:]
        for match in matches:
            try:
                value = date(int(match[3]), int(match[2]), int(match[1]))
            except ValueError:
                continue
            before = text[:match.start()].lower()
            if number is not None and ('abgabe' in lower or 'ausgabe' in lower or 'hochladen' in lower):
                latest = max([(before.rfind(word), label) for word, label in (
                    ('abgabe', 'Abgabe'), ('ausgabe', 'Ausgabe'), ('hochladen', 'Ausgabe'))])
                label = latest[1] if latest[0] >= 0 else 'Angabe'
                key = f'assignment:{number}:{label}'
                topic = f'Übungsblatt {number}: {label}'
            elif 'bevollm' in lower and ('bis' in before):
                key, topic = 'proxy_deadline', 'Frist für Bevollmächtigung zur Einsicht'
            elif 'einsicht' in lower:
                key, topic = 'exam_review', 'Klausureinsicht'
            elif 'klausur' in lower and ('findet' in lower or 'termin' in heading.lower()):
                key, topic = 'exam', 'Klausur'
            elif ('zertifikat' in lower or 'brückenkurs' in lower) and 'bis' in before:
                key, topic = 'omb_certificate', 'Frist für Brückenkurs-Zertifikat'
            elif 'große übung' in lower and 'erste' in lower:
                key, topic = 'first_large_exercise', 'Erste große Übung'
            else:
                topic = 'Ankündigung / Termin'
                key = 'notice:' + hashlib.sha256((heading + text).encode()).hexdigest()[:16]
            identity = (key, value.isoformat(), entry['source'], entry['location'])
            if identity in seen:
                continue
            seen.add(identity)
            until = next((m.start() for m in matches if m.start() > match.start()), len(text))
            times = re.findall(r'(?<!\d)\d{1,2}[.:]\d{2}(?!\d)', text[match.end():min(until, match.end()+100)])
            findings.append({'key': key, 'topic': topic, 'original_date': match[0], 'times': times,
                             'date': value.isoformat(), 'source': entry['source'],
                             'location': entry['location'], 'text': text, 'flags': []})
    return findings


def annotate(findings, academic_years, today=None):
    today = today or date.today()
    groups = {}
    for finding in findings:
        finding['flags'] = []
        if finding.get('source_stale'):
            finding['flags'].append('Nicht aktuell bestätigt: Quellenabruf fehlgeschlagen; letzter gespeicherter Stand')
        value = date.fromisoformat(finding['date'])
        if academic_years and value.year not in academic_years:
            finding['flags'].append('Möglicherweise veraltet: Jahr außerhalb des angegebenen Semesters')
        elif value < today:
            finding['flags'].append('Termin liegt in der Vergangenheit')
        groups.setdefault(finding['key'], set()).add(finding['date'])
    exams = [date.fromisoformat(f['date']) for f in findings if f['key'] == 'exam']
    for finding in findings:
        if len(groups[finding['key']]) > 1 and not finding['key'].startswith('notice:'):
            finding['flags'].append('WIDERSPRUCH: verschiedene Originaldaten zum selben Thema; nicht automatisch aufgelöst')
        if finding['key'] == 'exam_review' and exams and date.fromisoformat(finding['date']) < min(exams):
            finding['flags'].append('Unplausibel: Einsicht liegt vor dem genannten Klausurtermin')
    return findings


def cell(text):
    return compact(str(text)).replace('|', '\\|').replace('<', '&lt;').replace('>', '&gt;')


def local_link(path, report_directory):
    import os
    relative = os.path.relpath(path, report_directory).replace('\\', '/')
    return quote(relative, safe='/.:_-')


def render_report(module, sources, root, module_rel, today=None):
    """All dates are source assertions. No guessed correction becomes a deadline."""
    today = today or date.today()
    all_findings, recurring, notices = [], [], []
    lines = [f'# {module["title"]} – Studienagenda', '', f'Semester: **{module["semester"]}**.', '',
             'Datumsangaben sind Originalangaben der Quellen (Ortszeit der Hochschule). '
             'Widersprüche bleiben offen; Jahreszahlen werden nicht stillschweigend korrigiert.', '',
             '## Quellen und Abrufstatus', '', '| Quelle | Inhalt zuletzt geändert | Letzter Abrufstatus |',
             '| --- | --- | --- |']
    for source in sources:
        lines.append(f'| [{cell(source["id"])}]({source["url"]}) | {cell(source.get("content_changed_at", "unbekannt"))} | {cell(source.get("status", "unbekannt"))} |')
        for finding in source.get('findings', []):
            all_findings.append({**finding, 'source_stale': source.get('stale', False)})
        for entry in source.get('entries', []):
            text = entry['text']
            if not DATE.search(text) and RELEVANT.search(text):
                if re.search(r'montag|dienstag|mittwoch|donnerstag|freitag|samstag|sonntag', text, re.I):
                    recurring.append(entry)
                elif 'ankünd' in entry.get('heading', '').lower():
                    notices.append(entry)
    findings = annotate(all_findings, module.get('academic_years', []), today)
    conflicts = [f for f in findings if any('WIDERSPRUCH' in x or 'veraltet' in x or 'Unplausibel' in x for x in f['flags'])]
    lines += ['', '## Widersprüche und Prüfbedarf', '']
    if conflicts:
        lines += ['| Thema | Originaldatum | Quelle / Fundstelle | Hinweis |', '| --- | --- | --- | --- |']
        for f in conflicts:
            flags = '; '.join(x for x in f['flags'] if 'Vergangenheit' not in x)
            lines.append(f'| {cell(f["topic"])} | **{cell(f["original_date"])}** | [{cell(f["location"])}]({f["source"]}) | {cell(flags)} |')
    else:
        lines.append('In den auslesbaren Angaben wurden keine Datumswidersprüche erkannt. Das ist keine Vollständigkeitsgarantie.')
    lines += ['', '## Termine und Abgaben – Originalangaben', '', '| Thema | Datum / Uhrzeit laut Quelle | Status | Quelle |', '| --- | --- | --- | --- |']
    for f in sorted(findings, key=lambda x: (x['date'], x['key'], x['source'])):
        status = '; '.join(f['flags']) or 'Im angegebenen Semester; noch nicht vergangen'
        date_time = f['original_date'] + ('; ' + ' / '.join(f.get('times', [])) + ' Uhr' if f.get('times') else '')
        lines.append(f'| {cell(f["topic"])} | {cell(date_time)} | {cell(status)} | [{cell(f["location"])}]({f["source"]}) |')
    lines += ['', '## Originalkontext zu Terminen und Ankündigungen', '']
    seen = set()
    for f in findings:
        key = (f['text'], f['source'], f['location'])
        if key in seen:
            continue
        seen.add(key)
        lines.append(f'- **{cell(f["topic"])}**: {cell(f["text"])} ([{cell(f["location"])}]({f["source"]})).')
    for entry in notices:
        lines.append(f'- {cell(entry["text"])} ([Quelle]({entry["source"]})).')
    lines += ['', '## Regelmäßige Lehrveranstaltungen und Abgaben', '',
              'Wöchentliche Regeln sind keine bestätigten Einzeltermine; Feiertage und Ausnahmen werden nicht ergänzt.', '']
    seen = set()
    for entry in recurring:
        if entry['text'] in seen:
            continue
        seen.add(entry['text'])
        lines.append(f'- {cell(entry["text"])} ([Quelle]({entry["source"]})).')
    lines += ['', '## Dokumente – gemeinsame Dateien aus Webseite und Stud.IP', '',
              'Identische PDF-Inhalte werden einmal gespeichert. Mehrere Quellen können auf dieselbe lokale Datei zeigen.', '',
              '| Dokument | Kategorie | Lokale Datei | Quelle | Stand |', '| --- | --- | --- | --- | --- |']
    for source in sources:
        for url, doc in sorted(source.get('files', {}).items()):
            path = root / doc['path'] if doc.get('path') else None
            label = doc.get('name', Path(url).name)
            local = f'[{cell(path.name)}]({local_link(path, root / module_rel)})' if path and path.is_file() else 'Kein lokaler Download'
            status = doc.get('status', 'gespeichert')
            if doc.get('linked') is False:
                status += '; aktuell nicht mehr verlinkt, lokale Kopie behalten'
            provenance = list(dict.fromkeys([url] + doc.get('sources', [])))
            links = '; '.join(f'[Quelle {i+1}]({u})' for i, u in enumerate(provenance))
            lines.append(f'| {cell(label)} | {cell(doc.get("category", "PDF"))} | {local} | {links} | {cell(status)} |')
            if doc.get('version_warning'):
                lines.append(f'| ↳ Versionsunterschied | | | | {cell(doc["version_warning"])} |')
            for warning in doc.get('extraction_warnings', []):
                lines.append(f'| ↳ Prüfhinweis | | | | {cell(warning)} |')
    for source in sources:
        for warning in source.get('warnings', []):
            lines += ['', f'- **Abruf-/Erkennungshinweis ({cell(source["id"])}):** {cell(warning)}']
    lines += ['', '## Nutzung für die wöchentliche ChatGPT-Agenda', '',
              'Diese Datei und gegebenenfalls die verlinkten Aufgabenblätter in ChatGPT bereitstellen. '
              'Ein lokaler Windows-Ordner wird durch dieses Programm nicht automatisch zu ChatGPT hochgeladen.', '']
    return '\n'.join(lines)

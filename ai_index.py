"""Deterministic, linked AI indexes. Retain the schema-1 export contract."""
from __future__ import annotations
import hashlib
from email.utils import parsedate_to_datetime
import json
import posixpath
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote
from document_extract import discover, source_records, settings_for, atomic_text
from sync_core import guarded_path, sha256_file, public_url, now


def cell(value):
    return str(value or '').replace('|', '\\|').replace('\n', ' ')


def link(path, origin=''):
    return quote(posixpath.relpath(path, posixpath.dirname(origin) or '.'), safe='/.-_')


def category(name):
    for pattern, kind in [(r'lösung|loesung|solution', 'Musterlösung'), (r'klausur|prüfung|exam', 'Klausur'),
                           (r'übungs|uebungs|aufgabe|blatt', 'Übungsblatt'), (r'labor|versuch|praktikum', 'Labor'),
                           (r'skript|vorlesung|kapitel', 'Vorlesung')]:
        if re.search(pattern, name, re.I):
            return kind
    return 'Unterlage'


def metadata(relative, source, digest, state, old=None):
    parts = Path(relative).parts
    semester, course = (parts[0] if len(parts) > 1 else 'Unbekannt'), (parts[1] if len(parts) > 2 else 'Unbekannt')
    for info in state.data.get('courses', {}).values():
        prefix = Path(info.get('path', '')).as_posix().rstrip('/')
        if prefix and (relative == prefix or relative.startswith(prefix + '/')):
            semester, course = info.get('semester', semester), info.get('name', course)
            break
    matched = [r for r in source_records(state) if Path(r.get('path', '')).as_posix() == relative]
    urls = [u for r in matched for u in r.get('sources', [])]
    urls += [r['source'] for r in matched if r.get('source')]
    urls += state.data.get('documents', {}).get(digest, {}).get('sources', [])
    old = old or {}
    urls += old.get('sources', [])
    extraction = state.data.get('extractions', {}).get(relative, {})
    # Never advertise text from an earlier original version as current.
    if extraction.get('sha256') != digest:
        extraction = {}
    outputs = ['extracted/' + p for p in extraction.get('outputs', {})]
    modified = datetime.fromtimestamp(source.stat().st_mtime, timezone.utc).isoformat(timespec='seconds')
    basis = 'local_mtime'
    for record in matched:
        if record.get('last_modified'):
            try:
                modified = parsedate_to_datetime(record['last_modified']).isoformat(timespec='seconds')
                basis = 'source_http_last_modified'
                break
            except (ValueError, TypeError):
                pass
    return {'filename': Path(relative).name, 'course': course, 'semester': semester,
            'document_type': category(relative), 'original_path': 'materials/' + relative,
            'markdown_path': outputs[0] if outputs else None, 'markdown_parts': outputs,
            'sources': sorted({public_url(u) for u in urls}), 'last_modified': modified, 'last_modified_basis': basis,
            'last_sync': old.get('last_sync', now()) if old.get('sha256') == digest else now(),
            'conversion_status': extraction.get('status', 'pending' if source.suffix.lower() != '.md' else 'native_markdown'),
            'page_count': extraction.get('page_count'), 'deadlines': extraction.get('deadlines', []),
            'extraction_warnings': extraction.get('warnings', []), 'converted_at': extraction.get('converted_at')}


def enrich_export(publisher, items, skipped):
    """Only register explicit files; never stage an entire directory or state file."""
    config, options = settings_for(publisher.args)
    extracted_root = Path(options['directory'])
    old_path = publisher.root / 'SYNC_INDEX.json'
    old = json.loads(old_path.read_text(encoding='utf-8')) if old_path.exists() else {}
    if old and old.get('producer') != 'study-sync-export':
        raise ValueError('Unbekannter Exportindex')
    previous = {r['path']: r for r in old.get('documents', [])}
    # Backfill includes every existing supported document in C:\Studium, subject
    # to the same explicit exclusions as extraction.
    for relative, source in discover(publisher.args.dest, publisher.settings.get('exclude_folders', ['Literatur', '_Sync-Verlauf'])):
        path = (Path('materials') / relative).as_posix()
        if path in items:
            continue
        size = source.stat().st_size
        if size > publisher.settings.get('max_file_mb', 90) * 1024 * 1024:
            if not any(s['path'] in (relative.as_posix(), path) for s in skipped):
                skipped.append({'path': relative.as_posix(), 'reason': 'Dateigröße überschreitet Uploadlimit; Original bleibt lokal'})
            # Still publish the extracted text below, with the original explicitly unavailable.
        digest = sha256_file(source)
        items[path] = {'path': path, 'local': source, 'sha256': digest, 'bytes': size,
                       'sources': [], 'locally_modified': False, 'original_upload': size <= publisher.settings.get('max_file_mb', 90)*1024*1024}
    documents = []
    for path, entry in sorted(list(items.items())):
        relative = Path(path).relative_to('materials').as_posix()
        doc = {k: v for k, v in entry.items() if k != 'local'}
        doc.update(metadata(relative, entry['local'], entry['sha256'], publisher.state, previous.get(path)))
        doc['github_url'] = 'https://github.com/' + publisher.repository + '/blob/main/' + quote(path)
        doc['markdown_github_urls'] = ['https://github.com/' + publisher.repository + '/blob/main/' + quote(p) for p in doc['markdown_parts']]
        if not entry.get('original_upload', True):
            doc['extraction_warnings'] = doc['extraction_warnings'] + ['Original überschreitet das Uploadlimit; GitHub-Original-Link möglicherweise nicht verfügbar.']
            items.pop(path)
        documents.append(doc)
        extraction = publisher.state.data.get('extractions', {}).get(relative, {})
        if extraction.get('sha256') == entry['sha256']:
            for rel, digest in extraction.get('outputs', {}).items():
                local = guarded_path(extracted_root, rel)
                if not local.is_file() or sha256_file(local) != digest:
                    # No stale/broken links are advertised, even after manual output removal.
                    doc['conversion_status'] = 'pending'
                    doc['markdown_parts'], doc['markdown_path'], doc['markdown_github_urls'] = [], None, []
                    break
            else:
                for rel, digest in extraction.get('outputs', {}).items():
                    local = guarded_path(extracted_root, rel)
                    target = 'extracted/' + rel
                    items[target] = {'path': target, 'local': local, 'sha256': digest, 'bytes': local.stat().st_size}
    return documents, old


def index_artifacts(root, documents):
    artifacts = {}
    groups = {}
    for document in documents:
        groups.setdefault(document['semester'], {}).setdefault(document['course'], []).append(document)
    top = ['# Studienunterlagen für ChatGPT', '',
           '1. Diesen Index lesen, dann den passenden Semester- und Veranstaltungsindex.',
           '2. Verlinkte Markdown-Teile vollständig lesen; Seiten-/Folienhinweise beachten.',
           '3. Formeln, Schaltbilder, Messwerte und unbestätigte Fristen am Original prüfen.',
           '', 'Dateipfade und Prüfsummen: [SYNC_INDEX.json](SYNC_INDEX.json).',
           'Neue/aktualisierte Inhalte: [AI_CHANGES.md](AI_CHANGES.md).',
           'Quellentermine: [AGENDA_INDEX.md](materials/AGENDA_INDEX.md), sofern vorhanden.', '',
           'Status `partial`, `failed`, `pending`: Inhalt unvollständig oder noch nicht konvertiert. '
           'Alte Generationen können erhalten sein; ausschließlich aktuell verlinkte Teile verwenden.', '']
    for semester, courses in sorted(groups.items()):
        semester_id = hashlib.sha256(semester.encode()).hexdigest()[:16]
        sem_path = f'ai_indexes/{semester_id}/INDEX.md'
        top.append(f'- [{cell(semester)}]({quote(sem_path)}): {sum(map(len, courses.values()))} Dokumente')
        sem = [f'# {semester}', '', '[Gesamtindex](' + link('AI_INDEX.md', sem_path) + ')', '']
        for course, docs in sorted(courses.items()):
            course_id = hashlib.sha256(course.encode()).hexdigest()[:16]
            # Bound index pages even for the large shared exam archive.
            for offset in range(0, len(docs), 75):
                course_path = f'ai_indexes/{semester_id}/{course_id}-{offset//75+1:03d}.md'
                sem.append(f'- [{cell(course)} – Teil {offset//75+1}]({link(course_path, sem_path)})')
                rows = [f'# {course}', '', f'Semester: {semester}', '',
                        '[Semesterindex](' + link(sem_path, course_path) + ')', '',
                        '| Dokument | Typ | Status | Text | Original | Änderung | Fristenhinweise |',
                        '| --- | --- | --- | --- | --- | --- | --- |']
                for doc in docs[offset:offset+75]:
                    text_links = ' '.join(f'[{i}]({link(p, course_path)})' for i, p in enumerate(doc['markdown_parts'], 1)) or '–'
                    dates = '; '.join(', '.join(d['dates_as_printed']) or 'relative/unbestätigte Frist' for d in doc['deadlines'])
                    original = f'[Original]({link(doc["path"], course_path)})' if doc.get('original_upload', True) else 'nur lokal (Größenlimit)'
                    rows.append('| ' + ' | '.join([cell(doc['filename']), cell(doc['document_type']), cell(doc['conversion_status']), text_links,
                                                 original, cell(doc['last_modified']), cell(dates)]) + ' |')
                artifacts[course_path] = '\n'.join(rows) + '\n'
        artifacts[sem_path] = '\n'.join(sem) + '\n'
    artifacts['AI_INDEX.md'] = '\n'.join(top) + '\n'
    for relative, text in artifacts.items():
        atomic_text(guarded_path(root, relative), text)
    return list(artifacts)


README_SECTION = '''<!-- study-sync-ai:start -->
## Lesen mit ChatGPT

Beginne mit [AI_INDEX.md](AI_INDEX.md), wähle Semester/Veranstaltung und lies die
verlinkten Markdown-Teile unter `extracted/`. [AI_CHANGES.md](AI_CHANGES.md) zeigt den
letzten inhaltlichen Exportwechsel. [SYNC_INDEX.json](SYNC_INDEX.json) enthält
Prüfsummen, Quellen, Konvertierungsstatus und unbestätigte Fristen mit Belegtext.
Die bestehende Liste `documents` und ihre Felder `path`, `sha256`, `bytes`, `sources`
bleiben erhalten (schema 1). `ai_schema: 1` kennzeichnet die Ergänzungen.

Originale bleiben unter `materials/`. Extraktionen sind Lesefassungen; Formeln,
Matrizen, Schaltungen, Diagramme und OCR-Zahlen erfordern ggf. die Originalseite.
`pending`/`failed`/`partial` bedeutet nicht vollständig lesbar. Nicht verlinkte alte
Extraktionsgenerationen sind kein aktueller Stand. Fristen ohne Jahr werden nicht
ergänzt. Keine Frist gilt allein durch automatische Erkennung als bestätigt.

Stundenweise Kontrollen ohne Inhaltsänderung erzeugen keinen Commit; `last_sync`
bezeichnet den letzten exportierten Inhaltsstand, keine stündliche Lebensmeldung.
Aktuelle Betriebszeiten stehen ausschließlich im lokalen Protokoll.

Die bestehenden ChatGPT-Automationen werden durch dieses Update nicht verändert.
<!-- study-sync-ai:end -->'''


def readme(root):
    path = guarded_path(root, 'README.md')
    text = path.read_text(encoding='utf-8') if path.exists() else '# Private Studienunterlagen\n'
    pattern = r'<!-- study-sync-ai:start -->.*?<!-- study-sync-ai:end -->'
    if re.search(pattern, text, re.S):
        text = re.sub(pattern, lambda _: README_SECTION, text, flags=re.S)
    else:
        text = text.rstrip() + '\n\n' + README_SECTION + '\n'
    atomic_text(path, text)


def changes(root, docs, previous):
    before = {d['path']: d for d in previous.get('documents', [])}
    changed = [d for d in docs if before.get(d['path']) != d]
    if changed or not (root / 'AI_CHANGES.md').exists():
        rows = ['# Letzte inhaltliche Aktualisierung', '',
                'Keine vollständige Historie: frühere Stände stehen in Git. Zeiten/Fristen in Originalen prüfen.', '']
        for d in changed:
            target = d['markdown_path'] or d['path']
            label = 'Neu' if d['path'] not in before else 'Aktualisiert'
            rows.append(f'- {label}: [{cell(d["filename"])}]({quote(target)}) – {d["conversion_status"]}')
        atomic_text(root / 'AI_CHANGES.md', '\n'.join(rows) + '\n')

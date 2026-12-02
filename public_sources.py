"""Public lecturer websites: no browser or Stud.IP credentials needed."""
from __future__ import annotations
import hashlib
import json
import logging
import re
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit, unquote
from zoneinfo import ZoneInfo
import requests
from requests.auth import AuthBase
from bs4 import BeautifulSoup
from sync_core import now, guarded_path, safe_name, sha256_file, public_url
from agenda_reports import html_entries, pdf_entries, extract_findings, render_report, local_link, cell

LOG = logging.getLogger('studip_sync')


class NoAccountAuth(AuthBase):
    def __call__(self, request):
        # Suppress requests' implicit .netrc authentication on public sources.
        request.headers.pop('Authorization', None)
        return request


def canonical(url):
    p = urlsplit(url)
    if p.scheme not in ('http', 'https') or not p.hostname or p.username or p.password:
        raise ValueError('Quelle muss eine öffentliche HTTP(S)-URL ohne Zugangsdaten sein')
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path or '/', p.query, ''))


def load_config(path):
    data = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    if data.get('schema') != 1 or not isinstance(data.get('modules'), dict) or not isinstance(data.get('sources'), list):
        raise ValueError('sources.json: schema/modules/sources ungültig')
    if not isinstance(data.get('interval_seconds', 3600), int) or data.get('interval_seconds', 3600) < 3600:
        raise ValueError('sources.json: Intervall mindestens 3600 Sekunden')
    ZoneInfo(data.get('timezone', 'Europe/Berlin'))
    seen = set()
    for module in data['modules'].values():
        if not all(module.get(k) for k in ('title', 'semester', 'fallback_path')):
            raise ValueError('Modul benötigt title, semester und fallback_path')
        rel = Path(module['fallback_path'])
        if rel.is_absolute() or '..' in rel.parts or re.match(r'^[A-Za-z]:', str(rel)):
            raise ValueError('Modulpfad muss relativ zum Studienordner sein')
    for source in data['sources']:
        if not source.get('id') or source['id'] in seen or source.get('module') not in data['modules']:
            raise ValueError('Quellen benötigen eindeutige id und bekanntes module')
        seen.add(source['id'])
        source['url'] = canonical(source['url'])
        prefixes = source.get('allowed_prefixes') or [urljoin(source['url'], './')]
        source['allowed_prefixes'] = [canonical(p) for p in prefixes]
        if not within_scope(source['url'], source):
            raise ValueError('Startseite liegt außerhalb von allowed_prefixes')
        for field, low, high, default in [('max_depth', 0, 10, 2), ('max_pages', 1, 200, 30),
                                          ('max_pdf_mb', 1, 1024, 128), ('pdf_metadata_pages', 1, 100, 6),
                                          ('full_verify_hours', 1, 168, 24)]:
            value = source.get(field, default)
            if not isinstance(value, int) or not low <= value <= high:
                raise ValueError(f'Quelle {source["id"]}: {field} ungültig')
        for pattern in source.get('exclude_patterns', []):
            re.compile(pattern)
        for category in source.get('categories', []):
            re.compile(category['pattern'])
            if safe_name(category['folder']) != category['folder']:
                raise ValueError('Kategorie benötigt einfachen Ordnernamen')
    return data


def within_scope(url, source):
    try:
        url = canonical(url)
    except ValueError:
        return False
    p = urlsplit(url)
    # Decode traversal before checking the configured path scope.
    from posixpath import normpath
    path = normpath(unquote(p.path))
    for prefix in source['allowed_prefixes']:
        q = urlsplit(prefix)
        start = normpath(unquote(q.path))
        if (p.scheme, p.netloc) == (q.scheme, q.netloc) and (path == start or path.startswith(start.rstrip('/') + '/')):
            return True
    return False


def discover_links(html, page_url, source):
    soup = BeautifulSoup(html, 'html.parser')
    base_tag = soup.find('base', href=True)
    base = urljoin(page_url, base_tag['href']) if base_tag else page_url
    pdfs, pages = {}, set()
    for a in soup.select('a[href]'):
        try:
            url = canonical(urljoin(base, a['href']))
        except ValueError:
            continue
        label = re.sub(r'\s+', ' ', a.get_text(' ', strip=True))
        if not within_scope(url, source) or any(re.search(p, label + ' ' + unquote(url)) for p in source.get('exclude_patterns', [])):
            continue
        suffix = Path(unquote(urlsplit(url).path)).suffix.lower()
        if suffix == '.pdf':
            category = 'Weitere_PDFs'
            for choice in source.get('categories', []):
                if re.search(choice['pattern'], label + ' ' + unquote(url)):
                    category = choice['folder']
                    break
            pdfs[url] = {'name': safe_name(Path(unquote(urlsplit(url).path)).name), 'label': label, 'category': category}
        elif suffix in ('', '.htm', '.html') and url != page_url:
            pages.add(url)
    return pdfs, pages


class PublicSync:
    def __init__(self, config, args, state, store, session=None):
        self.config, self.args, self.state, self.store = config, args, state, store
        self.http = session or requests.Session()
        self.http.auth = NoAccountAuth()
        self.http.headers.update({'User-Agent': 'StudIP-Study-Sync/2.0 (personal study material sync)'})
        self.counts = dict.fromkeys(('neu', 'aktualisiert', 'unverändert', 'gemeinsam genutzt', 'fehler'), 0)

    def get(self, url, source, headers=None, stream=False):
        current = url
        for _ in range(8):
            if not within_scope(current, source):
                raise RuntimeError('Weiterleitung verlässt den konfigurierten öffentlichen Kursbereich')
            response = self.http.get(current, headers=headers or {}, stream=stream, allow_redirects=False, timeout=(15, 30))
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get('Location')
                response.close()
                if not location:
                    raise RuntimeError('Öffentliche Weiterleitung ohne Ziel')
                current = canonical(urljoin(current, location))
                continue
            return response
        raise RuntimeError('Zu viele öffentliche Weiterleitungen')

    def module_path(self, module):
        course = self.state.data['courses'].get(module.get('studip_course_id'), {})
        rel = Path(course.get('path') or module['fallback_path'])
        guarded_path(self.args.dest, rel).mkdir(parents=True, exist_ok=True)
        return rel

    def page(self, url, source, record):
        previous = record.setdefault('pages', {}).get(url, {})
        headers = {}
        if previous.get('html'):
            for key, header in [('etag', 'If-None-Match'), ('last_modified', 'If-Modified-Since')]:
                if previous.get(key):
                    headers[header] = previous[key]
        response = self.get(url, source, headers)
        try:
            if response.status_code == 304 and previous.get('html'):
                return previous['html']
            if response.status_code != 200:
                raise RuntimeError(f'Öffentliche Seite meldet HTTP {response.status_code}')
            if len(response.content) > 8 * 1024 * 1024:
                raise RuntimeError('HTML-Seite ungewöhnlich groß')
            soup = BeautifulSoup(response.content, 'html.parser')
            html = str(soup)
            digest = hashlib.sha256(response.content).hexdigest()
            if digest != previous.get('sha256'):
                record['content_changed_at'] = now()
            record['pages'][url] = {'html': html, 'sha256': digest, 'etag': response.headers.get('ETag'),
                                    'last_modified': response.headers.get('Last-Modified')}
            return html
        finally:
            response.close()

    def pdf(self, url, info, source, record, module_rel):
        previous = record.setdefault('files', {}).get(url, {})
        local = guarded_path(self.args.dest, previous['path']) if previous.get('path') else None
        local_ok = bool(local and local.is_file() and sha256_file(local) == previous.get('sha256'))
        headers = {}
        try:
            last_full = datetime.fromisoformat(previous.get('last_full_check', ''))
            force_full = (datetime.now(timezone.utc) - last_full).total_seconds() >= source.get('full_verify_hours', 24) * 3600
        except (ValueError, TypeError):
            force_full = True
        if local_ok and not force_full:
            for key, header in [('etag', 'If-None-Match'), ('last_modified', 'If-Modified-Since')]:
                if previous.get(key):
                    headers[header] = previous[key]
        response = self.get(url, source, headers, stream=True)
        directory = guarded_path(self.args.dest, module_rel / 'Dozentenwebseite' / info['category'])
        directory.mkdir(parents=True, exist_ok=True)
        temp = directory / ('.studip-part-' + uuid.uuid4().hex)
        try:
            if response.status_code == 304:
                if not local_ok:
                    raise RuntimeError('HTTP 304 ohne unveränderte lokale PDF')
                if previous.get('metadata_pages') != source.get('pdf_metadata_pages', 6):
                    try:
                        previous['entries'], previous['extraction_warnings'] = pdf_entries(
                            local, public_url(url), source.get('pdf_metadata_pages', 6))
                        previous['metadata_pages'] = source.get('pdf_metadata_pages', 6)
                    except Exception as exc:
                        previous['extraction_warnings'] = ['PDF-Texterkennung fehlgeschlagen: ' + type(exc).__name__]
                previous.update({'linked': True, 'status': 'unverändert', 'last_checked': now()})
                self.counts['unverändert'] += 1
                self.store.register(local, previous['sha256'], url)
                return
            if response.status_code != 200:
                raise RuntimeError(f'PDF meldet HTTP {response.status_code}')
            h, size, first = hashlib.sha256(), 0, True
            with temp.open('xb') as f:
                for chunk in response.iter_content(1024 * 1024):
                    if not chunk:
                        continue
                    if first:
                        if b'%PDF-' not in chunk[:1024]:
                            raise RuntimeError('Antwort ist keine PDF (möglicherweise Login-/Fehlerseite)')
                        first = False
                    size += len(chunk)
                    if size > source.get('max_pdf_mb', 128) * 1024 * 1024:
                        raise RuntimeError('PDF überschreitet die konfigurierte Größenbegrenzung')
                    h.update(chunk)
                    f.write(chunk)
            if first:
                raise RuntimeError('Leerer PDF-Download')
            length = response.headers.get('Content-Length')
            if length and not response.headers.get('Content-Encoding') and size != int(length):
                raise RuntimeError('Öffentlicher PDF-Download unvollständig')
            digest = h.hexdigest()
            target, created, shared = self.store.place_pdf(temp, directory, info['name'], digest, url)
            changed = previous.get('sha256') != digest
            action = 'aktualisiert' if previous and changed else 'neu' if not previous else 'unverändert'
            if shared and not previous:
                action = 'gemeinsam genutzt'
            self.counts[action] += 1
            extraction_warnings = previous.get('extraction_warnings', [])
            entries = previous.get('entries', [])
            if changed or not previous.get('metadata_extracted') or previous.get('metadata_pages') != source.get('pdf_metadata_pages', 6):
                try:
                    entries, extraction_warnings = pdf_entries(target, public_url(url), source.get('pdf_metadata_pages', 6))
                except Exception as exc:
                    entries, extraction_warnings = [], ['PDF-Texterkennung fehlgeschlagen: ' + type(exc).__name__]
            record['files'][url] = {**info, 'path': str(target.relative_to(self.args.dest)), 'sha256': digest,
                                    'bytes': size, 'etag': response.headers.get('ETag'),
                                    'last_modified': response.headers.get('Last-Modified'), 'last_full_check': now(),
                                    'last_checked': now(), 'changed_at': now() if changed else previous.get('changed_at', now()),
                                    'linked': True, 'status': 'gespeichert', 'entries': entries,
                                    'extraction_warnings': extraction_warnings, 'metadata_extracted': True,
                                    'metadata_pages': source.get('pdf_metadata_pages', 6)}
            if changed:
                record['content_changed_at'] = now()
            if changed or created or shared and not previous:
                LOG.info('WEB %s: %s | Quelle: %s', action.upper(), target.relative_to(self.args.dest), public_url(url))
            self.state.save()
        finally:
            response.close()
            temp.unlink(missing_ok=True)

    def source(self, source):
        module = self.config['modules'][source['module']]
        module_rel = self.module_path(module)
        record = self.state.data.setdefault('public_sources', {}).setdefault(source['id'], {})
        record.update({'id': source['id'], 'url': public_url(source['url']), 'module': source['module'], 'warnings': []})
        queue, visited, pdfs, entries = deque([(source['url'], 0)]), set(), {}, []
        successful_pages, page_errors = 0, 0
        for old in record.setdefault('files', {}).values():
            old['linked'] = False
        while queue:
            url, depth = queue.popleft()
            if url in visited:
                continue
            if len(visited) >= source.get('max_pages', 30):
                record['warnings'].append('Seitenlimit erreicht; weitere Links wurden nicht durchsucht.')
                break
            visited.add(url)
            try:
                html = self.page(url, source, record)
                successful_pages += 1
                entries.extend(html_entries(html, public_url(url)))
                documents, pages = discover_links(html, url, source)
                pdfs.update(documents)
                if depth < source.get('max_depth', 2):
                    queue.extend((u, depth + 1) for u in sorted(pages) if u not in visited)
            except Exception as exc:
                page_errors += 1
                self.counts['fehler'] += 1
                reason = str(exc) if type(exc) in (RuntimeError, ValueError) else type(exc).__name__
                record['warnings'].append('Seitenabruf fehlgeschlagen: ' + reason)
                LOG.error('WEB Seitenabruf fehlgeschlagen | Quelle: %s | %s', public_url(url), reason)
        LOG.info('WEB Quelle %s: %d Seiten, %d PDF-Links erkannt', source['id'], len(visited), len(pdfs))
        for url, info in sorted(pdfs.items()):
            for attempt in range(3):
                try:
                    self.pdf(url, info, source, record, module_rel)
                    break
                except Exception as exc:
                    if attempt < 2 and isinstance(exc, (requests.RequestException, OSError)):
                        time.sleep(2 ** attempt)
                        continue
                    self.counts['fehler'] += 1
                    reason = str(exc) if type(exc) in (RuntimeError, ValueError) else type(exc).__name__
                    record['warnings'].append(info['name'] + ': ' + reason)
                    if url in record['files']:
                        record['files'][url].update({'linked': True, 'status': 'Abruf fehlgeschlagen; letzter gespeicherter Stand'})
                    LOG.error('WEB PDF fehlgeschlagen: %s | Quelle: %s | %s', info['name'], public_url(url), reason)
                    break
        if successful_pages:
            record['entries'] = entries
        if page_errors:
            for url, doc in record['files'].items():
                if url not in pdfs:
                    doc.update({'linked': None, 'status': 'Aktuelle Verlinkung unbekannt; Seitenabruf fehlgeschlagen'})
        findings = extract_findings(record.get('entries', []))
        for url, doc in record['files'].items():
            if doc.get('linked') is not False:
                findings.extend(extract_findings(doc.get('entries', []), doc['name']))
        record['findings'] = findings
        record['stale'] = bool(page_errors)
        record['last_checked'] = now()
        record['status'] = 'Abruf mit Prüfhinweisen/Fehlern' if record['warnings'] else 'erfolgreich geprüft'
        self.state.save()

    def reports(self):
        index = ['# Studienagenda – Modulübersicht', '',
                 'Automatisch erzeugte Übersichten mit Originalterminen, Quellen und Konfliktmarkierungen.', '',
                 '| Modul | Semester | Übersicht |', '| --- | --- | --- |']
        today = datetime.now(ZoneInfo(self.config.get('timezone', 'Europe/Berlin'))).date()
        for module_id, module in self.config['modules'].items():
            sources = [self.state.data.get('public_sources', {}).get(s['id']) for s in self.config['sources']
                       if s.get('enabled', True) and s['module'] == module_id]
            sources = [s for s in sources if s]
            if not sources:
                continue
            cid = module.get('studip_course_id', '')
            private_files = [v for k, v in self.state.data['files'].items() if k.startswith(cid + ':')]
            for source in sources:
                for doc in source.get('files', {}).values():
                    doc['sources'] = self.store.documents.get(doc.get('sha256'), {}).get('sources', [])
                    differing = any(v.get('remote_name', '').casefold() == doc.get('name', '').casefold()
                                    and v.get('sha256') and v['sha256'] != doc.get('sha256') for v in private_files)
                    doc['version_warning'] = ('Webseite und zuletzt geprüfter Stud.IP-Stand enthalten verschiedene Inhalte '
                                              'zum selben Dateinamen; beide Versionen bleiben erhalten.') if differing else ''
            rel = self.module_path(module)
            report = render_report(module, sources, self.args.dest, rel, today)
            target = self.store.write_markdown(rel, report, 'module:' + module_id)
            index.append(f'| {cell(module["title"])} | {cell(module["semester"])} | [STUDIENAGENDA.md]({local_link(target, self.args.dest)}) |')
            LOG.info('WEB Terminübersicht: %s', target.relative_to(self.args.dest))
        index += ['', 'Für ChatGPT diese Modulübersichten und die benötigten Aufgabenblätter bereitstellen. '
                  'Die lokalen Dateien werden nicht automatisch hochgeladen.', '']
        self.store.write_markdown(Path('.'), '\n'.join(index), 'agenda-index', 'AGENDA_INDEX.md')
        self.state.save()

    def run(self):
        self.store.index_existing()
        try:
            for source in self.config['sources']:
                if source.get('enabled', True):
                    try:
                        self.source(source)
                    except Exception as exc:
                        self.counts['fehler'] += 1
                        LOG.error('WEB Quelle %s abgebrochen (%s); andere Quellen laufen weiter', source['id'], type(exc).__name__)
            self.reports()
        finally:
            self.http.close()
        self.state.data['last_public_counts'] = self.counts
        self.state.data['last_public_run'] = now()
        self.state.save()
        LOG.info('WEB Fertig: %s', ', '.join(f'{v} {k}' for k, v in self.counts.items()))
        return 2 if self.counts['fehler'] else 0


class PublicScheduler:
    """Cooperative timer, also serviced during browser-login waits/private work.

    No shared-state threads: every state change is serialized in this process.
    Public requests use a separate HTTP session and do not depend on Playwright.
    """
    def __init__(self, args, state, store, clock=time.monotonic, after_sync=None):
        self.args, self.state, self.store, self.clock = args, state, store, clock
        self.after_sync = after_sync
        self.next_due, self.busy, self.last_code = 0, False, 0

    def tick(self, force=False):
        if self.busy or not force and self.clock() < self.next_due:
            return self.last_code
        self.busy = True
        self.next_due = self.clock() + self.args.interval
        try:
            config = load_config(self.args.config)
            if not getattr(self.args, 'interval_explicit', False):
                self.args.interval = config.get('interval_seconds', 3600)
                self.next_due = self.clock() + self.args.interval
            self.last_code = PublicSync(config, self.args, self.state, self.store).run()
            if self.after_sync:
                try:
                    self.after_sync()
                except Exception as exc:
                    LOG.warning('UPLOAD fehlgeschlagen (%s); öffentlicher Abgleich bleibt aktiv.', type(exc).__name__)
        except Exception as exc:
            self.last_code = 2
            LOG.error('WEB Abgleich fehlgeschlagen (%s); Stud.IP läuft unabhängig weiter.', type(exc).__name__)
        finally:
            self.busy = False
        return self.last_code

"""Bounded, offline document conversion. No accounts, network or remote models."""
from __future__ import annotations
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote
from sync_core import guarded_path, sha256_file, now, public_url

LOG = logging.getLogger('studip_sync')
VERSION = '1'
FORMATS = {'.pdf', '.docx', '.pptx', '.xlsx', '.txt', '.html', '.htm'}
SECRET_NAME = re.compile(r'cookie|credential|password|token|session|storage.state|^\.env|sync.state|sources\.local', re.I)
DEFAULTS = {'enabled': True, 'max_seconds': 120, 'file_timeout_seconds': 45,
            'max_files': 30, 'max_file_mb': 128, 'memory_mb': 768,
            'chunk_chars': 24000, 'ocr': True, 'ocr_language': 'deu+eng', 'tessdata': ''}



def normalized_path(path):
    value = str(Path(path).resolve())
    if os.name == 'nt':
        prefix = chr(92) * 2 + '?' + chr(92)
        if value.startswith(prefix + 'UNC' + chr(92)):
            value = chr(92) * 2 + value[len(prefix)+4:]
        elif value.startswith(prefix):
            value = value[len(prefix):]
    return Path(value)


def settings_for(args):
    config = json.loads(Path(args.config).read_text(encoding='utf-8-sig'))
    options = dict(DEFAULTS, **config.get('extraction', {}))
    for key, low, high in [('max_seconds', 1, 1800), ('file_timeout_seconds', 1, 600),
                            ('max_files', 1, 10000), ('max_file_mb', 1, 1024),
                            ('memory_mb', 256, 4096), ('chunk_chars', 1000, 100000)]:
        if type(options[key]) is not int or not low <= options[key] <= high:
            raise ValueError('extraction.' + key + ' ungültig')
    if type(options['enabled']) is not bool or type(options['ocr']) is not bool:
        raise ValueError('extraction.enabled/ocr muss boolesch sein')
    options['directory'] = str(Path(options.get('directory') or getattr(args, 'state', args.dest.parent / 'sync-state.json').parent / 'extracted').absolute())
    if os.name == 'nt' and not options['directory'].startswith('\\\\?\\'):
        options['directory'] = '\\\\?\\' + options['directory']
    root = normalized_path(options['directory'])
    destination = normalized_path(args.dest)
    if root == destination or root.is_relative_to(destination):
        raise ValueError('Extraktion benötigt einen separaten Ordner außerhalb der Originale')
    return config, options


def atomic_text(path, text):
    """Generated artifacts only; avoid touching unchanged files."""
    if path.exists() and path.read_text(encoding='utf-8') == text:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name('.extract-part-' + uuid.uuid4().hex)
    try:
        with temp.open('x', encoding='utf-8', newline='\n') as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def source_records(state):
    records = list(state.data.get('files', {}).values())
    for source in state.data.get('public_sources', {}).values():
        records.extend(source.get('files', {}).values())
    return records


def discover(root, excludes=()):
    """Backfill existing documents; don't traverse profiles, history or junctions."""
    excluded = {str(x).casefold() for x in excludes} | {'_sync-verlauf', 'browser-profil', 'venv', 'extracted'}
    for directory, dirs, names in os.walk(root, followlinks=False):
        base = Path(directory)
        dirs[:] = sorted(d for d in dirs if not d.startswith('.') and not SECRET_NAME.search(d)
                         and d.casefold() not in excluded
                         and re.sub(r'^ordner (.*) öffnen$', r'\1', d.casefold().split('__')[0]) not in excluded
                         and not (base / d).is_symlink()
                         and not getattr(base / d, 'is_junction', lambda: False)())
        for name in sorted(names):
            if name.startswith('.') or SECRET_NAME.search(name) or Path(name).suffix.lower() not in FORMATS:
                continue
            relative = (base / name).relative_to(root)
            try:
                path = guarded_path(root, relative)
                if path.is_file():
                    yield relative, path
            except (OSError, ValueError):
                LOG.warning('EXTRAKTION unsicherer Pfad ausgelassen: %s', relative)


def table_md(rows):
    rows = list(rows)
    if not rows:
        return ''
    width = max(map(len, rows))
    def cell(value):
        return str('' if value is None else value).replace('|', '\\|').replace('\n', '<br>')
    lines = ['| ' + ' | '.join(cell(v) for v in list(row) + [''] * (width-len(row))) + ' |' for row in rows]
    lines.insert(1, '| ' + ' | '.join(['---'] * width) + ' |')
    return '\n'.join(lines)


def fence(text):
    mark = '`' * max(3, max((len(x) + 1 for x in re.findall(r'`+', text)), default=3))
    return mark + 'text\n' + text.rstrip() + '\n' + mark


def deadlines(text, location):
    """Evidence only: never infer a missing year or resolve relative dates."""
    result = []
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if re.search(r'abgabe|einreich|deadline|spätestens|hochladen.*bis', line, re.I):
            evidence = ' '.join(lines[max(0, i-1):i+3]).strip()
            dates = re.findall(r'\b(?:[0-3]?\d\.\s*[01]?\d\.(?:\s*20\d{2})?|20\d{2}-\d{2}-\d{2})\b', evidence)
            result.append({'evidence': evidence, 'dates_as_printed': dates, 'location': location,
                           'verified': False, 'note': 'Original prüfen; fehlende Jahre werden nicht ergänzt.'})
    return result


def pdf_sections(path, options):
    import pymupdf
    with pymupdf.open(path) as doc:
        if doc.needs_pass and not doc.authenticate(''):
            raise ValueError('Verschlüsselte PDF')
        for page_index in range(options.get('_start_page', 0), len(doc)):
            page = doc[page_index]
            number = page.number + 1
            location = f'Seite {number}'
            warnings, incomplete = [], False
            text = page.get_text('text', sort=True)
            usable = len(re.sub(r'\s', '', text)) >= 25 and text.count('\ufffd') <= max(2, len(text)//100)
            # Sparse title pages without imagery are not scans.
            has_images = bool(page.get_images())
            drawings = page.get_drawings()
            needs_ocr = not usable and (has_images or len(drawings) > 500 or '\ufffd' in text or not text.strip())
            ocr_used = False
            if needs_ocr:
                if options['ocr']:
                    try:
                        tp = page.get_textpage_ocr(language=options['ocr_language'], dpi=150, full=True,
                                                   tessdata=options.get('tessdata') or None)
                        text = page.get_text('text', textpage=tp, sort=True)
                        ocr_used = True
                        warnings.append(location + ': OCR-Text unbestätigt; Formeln, Zeichen und Zahlen am Original prüfen.')
                        if not text.strip():
                            incomplete = True
                            warnings.append(location + ': Auch OCR liefert keinen Text (evtl. leere Seite).')
                    except Exception:
                        incomplete = True
                        warnings.append(location + ': OCR erforderlich/versucht, aber nicht verfügbar oder fehlgeschlagen; Textebene unvollständig.')
                else:
                    incomplete = True
                    warnings.append(location + ': Keine brauchbare Textebene; OCR deaktiviert.')
            content = []
            if not ocr_used:
                # Preserve all original text, with headings derived only from font sizes.
                blocks = page.get_text('dict', sort=True, flags=pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES)['blocks']
                sizes = [span['size'] for block in blocks if block['type'] == 0 for line in block['lines'] for span in line['spans']]
                normal = sorted(sizes)[len(sizes)//2] if sizes else 12
                for block in blocks:
                    if block['type'] != 0:
                        continue
                    for line in block['lines']:
                        value = ''.join(span['text'] for span in line['spans'])
                        if value.strip():
                            size = max((s['size'] for s in line['spans']), default=normal)
                            content.append(('### ' + value) if size >= normal * 1.3 and len(value) < 160 else value)
                # Plain text kept in an additional layout view only when math-like content occurs.
                if re.search(r'[∫∑∂√∈∀∃λωΩ≤≥≠]|\b(?:Matrix|Vektor|Differential|Widerstand)\b', text, re.I):
                    content += ['\n#### Lesereihenfolge (unveränderte Textzeichen; keine LaTeX-Rekonstruktion)', fence(text)]
            else:
                content.append(text)
            if has_images or drawings:
                warnings.append(location + ': Abbildung/Schaltbild/Vektorgrafik erkannt. Inhalt nicht semantisch interpretiert; Original auf dieser Seite prüfen.')
            try:
                tables = page.find_tables().tables if drawings and text.strip() and len(drawings) < 2000 else []
                for table in tables:
                    content += ['\n#### Erkannte Tabelle (Zellzuordnung am Original prüfen)', table_md(table.extract())]
            except Exception:
                warnings.append(location + ': Tabellenerkennung fehlgeschlagen; Text bleibt erhalten.')
            if '\ufffd' in text:
                incomplete = True
                warnings.append(location + ': Unlesbare Zeichen in der Textebene.')
            yield {'location': location, 'text': '\n\n'.join(content), 'warnings': warnings,
                   'incomplete': incomplete, 'deadlines': deadlines(text, location), 'page': number, 'total_pages': len(doc)}


def office_sections(path, options):
    suffix = path.suffix.lower()
    if suffix == '.docx':
        from docx import Document
        from docx.table import Table
        from docx.text.paragraph import Paragraph
        doc = Document(path)
        content, warnings = [], ['DOCX: Keine verlässlichen Seitenzahlen ohne Layout-Engine; Kopf-/Fußzeilen separat.']
        for node in doc.element.body.iterchildren():
            if node.tag.endswith('}p'):
                paragraph = Paragraph(node, doc)
                style = paragraph.style.name if paragraph.style else ''
                prefix = '#' * min(6, int(style.split()[-1]) + 2) + ' ' if re.match(r'Heading [1-9]$', style) else ''
                content.append(prefix + paragraph.text)
            elif node.tag.endswith('}tbl'):
                content.append(table_md([[c.text for c in r.cells] for r in Table(node, doc).rows]))
        for section in doc.sections:
            for region in (section.header, section.footer):
                content.extend(p.text for p in region.paragraphs)
                content.extend(table_md([[c.text for c in r.cells] for r in t.rows]) for t in region.tables)
        # OMML text is retained verbatim; structured equations must be checked.
        from lxml import etree
        math = doc.element.xpath('//*[local-name()="oMath"]')
        for element in math:
            content += ['#### Office-Formel (Struktur unbestätigt)', fence(etree.tostring(element, encoding='unicode'))]
        if math or doc.inline_shapes:
            warnings.append('DOCX: Office-Formeln/Abbildungen vorhanden; keine erfundene LaTeX- oder Bildbeschreibung.')
        text = '\n\n'.join(content)
        yield {'location': 'Dokument', 'text': text, 'warnings': warnings, 'incomplete': False, 'deadlines': deadlines(text, 'Dokument'), 'page': None}
    elif suffix == '.pptx':
        from pptx import Presentation
        from pptx.enum.shapes import MSO_SHAPE_TYPE
        presentation = Presentation(path)
        for number, slide in enumerate(presentation.slides, 1):
            content, warnings = [], []
            def visit(shapes):
                for shape in shapes:
                    if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
                        visit(shape.shapes)
                    elif shape.has_text_frame:
                        content.append(shape.text)
                    elif shape.has_table:
                        content.append(table_md([[c.text for c in r.cells] for r in shape.table.rows]))
                    else:
                        warnings.append(f'Folie {number}: Grafik/Diagramm/Objekt nicht interpretiert; Original prüfen.')
            visit(slide.shapes)
            if slide.has_notes_slide:
                content.append(slide.notes_slide.notes_text_frame.text)
            text = '\n\n'.join(content)
            yield {'location': f'Folie {number}', 'text': text, 'warnings': warnings, 'incomplete': False,
                   'deadlines': deadlines(text, f'Folie {number}'), 'page': number}
    elif suffix == '.xlsx':
        from openpyxl import load_workbook
        book = load_workbook(path, read_only=True, data_only=False, keep_links=False)
        try:
            for sheet in book:
                # Prevent a malformed used range exhausting RAM; report rather than silently truncate.
                if sheet.max_row * sheet.max_column > 500000:
                    raise ValueError('Tabellenblatt überschreitet 500000 Zellen')
                text = table_md(list(sheet.values))
                yield {'location': 'Tabellenblatt ' + sheet.title, 'text': text,
                       'warnings': ['XLSX: Zellformeln unverändert, nicht neu berechnet. Diagramme/Bilder, Formatierung und Kommentare im Original prüfen.'],
                       'incomplete': False, 'deadlines': deadlines(text, sheet.title), 'page': None}
        finally:
            book.close()
    else:
        data = path.read_bytes()
        try:
            text = data.decode('utf-8-sig')
            warnings = []
        except UnicodeDecodeError:
            text = data.decode('cp1252', errors='replace')
            warnings = ['Textkodierung als Windows-1252 angenommen; Sonderzeichen prüfen.']
        if suffix in ('.html', '.htm'):
            from bs4 import BeautifulSoup
            from markdownify import markdownify
            soup = BeautifulSoup(text, 'html.parser')
            for tag in soup(['script', 'style']):
                tag.decompose()
            for image in soup.find_all('img'):
                image.replace_with('[Abbildung: ' + image.get('alt', 'keine verlässliche Beschreibung') + '; Original prüfen]')
            text = markdownify(str(soup), heading_style='ATX')
            warnings.append('HTML: Nur lokale Datei gelesen; verlinkte Ressourcen nicht abgerufen.')
        yield {'location': 'Dokument', 'text': text, 'warnings': warnings, 'incomplete': '\ufffd' in text,
               'deadlines': deadlines(text, 'Dokument'), 'page': None}


def limit_worker(memory_mb):
    """Limit one worker's memory; kernel releases limits/resources on process exit."""
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        class Basic(ctypes.Structure):
            _fields_ = [('PerProcessUserTimeLimit', ctypes.c_int64), ('PerJobUserTimeLimit', ctypes.c_int64),
                        ('LimitFlags', wintypes.DWORD), ('MinimumWorkingSetSize', ctypes.c_size_t),
                        ('MaximumWorkingSetSize', ctypes.c_size_t), ('ActiveProcessLimit', wintypes.DWORD),
                        ('Affinity', ctypes.c_size_t), ('PriorityClass', wintypes.DWORD), ('SchedulingClass', wintypes.DWORD)]
        class IO(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in ('ReadOperationCount','WriteOperationCount','OtherOperationCount','ReadTransferCount','WriteTransferCount','OtherTransferCount')]
        class Extended(ctypes.Structure):
            _fields_ = [('BasicLimitInformation', Basic), ('IoInfo', IO), ('ProcessMemoryLimit', ctypes.c_size_t),
                        ('JobMemoryLimit', ctypes.c_size_t), ('PeakProcessMemoryUsed', ctypes.c_size_t), ('PeakJobMemoryUsed', ctypes.c_size_t)]
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        job = kernel.CreateJobObjectW(None, None)
        info = Extended()
        info.BasicLimitInformation.LimitFlags = 0x100  # JOB_OBJECT_LIMIT_PROCESS_MEMORY
        info.ProcessMemoryLimit = memory_mb * 1024 * 1024
        if not job or not kernel.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)) or not kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess()):
            raise RuntimeError('Windows-Speicherlimit konnte nicht gesetzt werden')
        # Keep job handle open for the entire worker lifetime.
        return job
    import resource
    resource.setrlimit(resource.RLIMIT_AS, (memory_mb * 1024 * 1024,) * 2)
    os.nice(10)


def worker(job_path):
    job = json.loads(Path(job_path).read_text(encoding='utf-8'))
    options, path, output = job['options'], Path(job['path']), Path(job['output'])
    handle = limit_worker(options['memory_mb'])
    parts, pending, warnings, found, pages = [], '', [], [], 0
    incomplete = False
    locations = []
    cursor = options.get('_start_page', 0)
    total_pages = None
    def flush():
        nonlocal pending
        filename = f'part{len(parts)+1:04d}.md'
        (output / filename).write_text('Fundstellen: ' + ', '.join(dict.fromkeys(locations)) + '\n\n' + pending, encoding='utf-8')
        parts.append(filename)
        pending = ''
        locations.clear()
    def checkpoint(finished=False):
        active = list(parts)
        if pending or not active:
            snapshot = f'snapshot-{cursor:06d}.md'
            atomic_text(output / snapshot, 'Fundstellen: ' + ', '.join(dict.fromkeys(locations)) + '\n\n' + pending)
            active.append(snapshot)
        result = {'parts': active, 'warnings': warnings, 'deadlines': found, 'page_count': total_pages or pages or None,
                  'resume_page': 0 if finished else cursor, 'finished': finished,
                  'status': 'partial' if incomplete else 'completed_with_warnings' if warnings else 'completed'}
        atomic_text(output / 'result.json', json.dumps(result, ensure_ascii=False))
    sections = pdf_sections(path, options) if path.suffix.lower() == '.pdf' else office_sections(path, options)
    for section in sections:
        pages += int(section['page'] is not None)
        warnings.extend(section['warnings'])
        found.extend(section['deadlines'])
        incomplete |= section['incomplete']
        body = '## ' + section['location'] + '\n\n' + section['text'] + '\n\n'
        body += ''.join('> Hinweis: ' + w + '\n\n' for w in section['warnings'])
        # Hard bound even for a single huge page/sheet; no text is discarded.
        while body:
            locations.append(section['location'])
            available = options['chunk_chars'] - len(pending)
            pending += body[:available]
            body = body[available:]
            if len(pending) >= options['chunk_chars']:
                flush()
        cursor = section.get('page') or 0
        total_pages = section.get('total_pages')
        if path.suffix.lower() == '.pdf':
            checkpoint()
    checkpoint(finished=True)


class Extractor:
    def __init__(self, args, state):
        self.args, self.state = args, state
        self.config, self.options = settings_for(args)
        self.root = Path(self.options['directory'])

    def process(self):
        if not self.options['enabled']:
            return {}
        records = self.state.data.setdefault('extractions', {})
        started = time.monotonic()
        report = {'converted': 0, 'skipped': 0, 'failed': 0, 'partial': 0, 'pending': 0}
        options_key = hashlib.sha256(json.dumps(dict(self.options, version=VERSION), sort_keys=True).encode()).hexdigest()
        candidates = list(discover(self.args.dest, self.config.get('publish', {}).get('exclude_folders', ['Literatur', '_Sync-Verlauf'])))
        # Fresh/missing documents before retry work, with deterministic order.
        candidates.sort(key=lambda pair: (records.get(pair[0].as_posix(), {}).get('status') in ('failed', 'partial'), pair[0].as_posix()))
        for relative, path in candidates:
            digest = ''
            key = relative.as_posix()
            old = records.get(key, {})
            try:
                digest = sha256_file(path)
                outputs_ok = bool(old.get('outputs')) and all(guarded_path(self.root, p).is_file() and sha256_file(guarded_path(self.root, p)) == h for p, h in old['outputs'].items())
                current = old.get('sha256') == digest and old.get('engine') == options_key
                if current and outputs_ok and old.get('status') in ('completed', 'completed_with_warnings'):
                    report['skipped'] += 1
                    continue
                if current and old.get('retry_after', 0) > time.time() and (outputs_ok or old.get('status') == 'failed'):
                    report['pending'] += 1
                    continue
                if time.monotonic() - started >= self.options['max_seconds'] or report['converted'] + report['failed'] >= self.options['max_files']:
                    report['pending'] += 1
                    continue
                base = {'path': key, 'sha256': digest, 'engine': options_key, 'last_attempt': now(), 'outputs': {},
                        'status': 'failed', 'warnings': [], 'page_count': None, 'deadlines': []}
                if path.stat().st_size > self.options['max_file_mb'] * 1024 * 1024:
                    raise ValueError('Datei überschreitet Konvertierungslimit')
                with tempfile.TemporaryDirectory(prefix='studip-extract-') as tmp:
                    output = Path(tmp)
                    job = output / 'job.json'
                    worker_options = dict(self.options)
                    resume = old.get('resume_page', 0) if current and outputs_ok else 0
                    worker_options['_start_page'] = resume
                    job.write_text(json.dumps({'path': str(path), 'output': str(output), 'options': worker_options}), encoding='utf-8')
                    env = dict(os.environ, OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1', MKL_NUM_THREADS='1')
                    flags = subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS if os.name == 'nt' else 0
                    remaining = max(1, self.options['max_seconds'] - (time.monotonic()-started))
                    try:
                        subprocess.run([sys.executable, str(Path(__file__).absolute()), '--worker', str(job)],
                                       check=True, timeout=min(self.options['file_timeout_seconds'], remaining),
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, creationflags=flags)
                    except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
                        if path.suffix.lower() != '.pdf' or not (output / 'result.json').exists():
                            raise
                    result = json.loads((output / 'result.json').read_text(encoding='utf-8'))
                    if resume:
                        result['warnings'] = old.get('warnings', []) + result['warnings']
                        result['deadlines'] = old.get('deadlines', []) + result['deadlines']
                        if old.get('had_incomplete_pages'):
                            result['status'] = 'partial'
                    had_incomplete = result['status'] == 'partial'
                    finished = result.pop('finished')
                    if not finished:
                        result['status'] = 'pending'
                    result['had_incomplete_pages'] = had_incomplete
                    if sha256_file(path) != digest:
                        raise ValueError('Original während der Konvertierung geändert')
                    # Immutable generation paths: a crash can never pair an old index with new text.
                    result_hash = hashlib.sha256(json.dumps(result, sort_keys=True, ensure_ascii=False).encode())
                    for part in result['parts']:
                        result_hash.update((output / part).read_bytes())
                    generation = Path(key + '.ai') / (digest[:16] + '-' + options_key[:8] + '-' + result_hash.hexdigest()[:12])
                    header = f'# {path.name}\n\nSHA-256: `{digest}`\n\n'
                    urls = [u for record in source_records(self.state) if Path(record.get('path', '')).as_posix() == key for u in record.get('sources', []) + ([record['source']] if record.get('source') else [])]
                    urls += self.state.data.get('documents', {}).get(digest, {}).get('sources', [])
                    header += 'Quelle(n): ' + (', '.join(sorted({public_url(u) for u in urls})) or 'lokal vorhanden; externe Quelle unbekannt') + '\n\n'
                    header += '> Automatische Extraktion. Formeln/Matrizen, Lesereihenfolge und Tabellen am Original prüfen. Keine verlässliche automatische LaTeX-Rekonstruktion. Hinweise unten beachten.\n\n'
                    outputs = dict(old.get('outputs', {})) if resume else {}
                    previous_count = len(outputs)
                    for i, name in enumerate(result.pop('parts'), 1):
                        rel = generation / f'part{previous_count+i:04d}.md'
                        original = quote(os.path.relpath(Path('materials') / relative, Path('extracted') / rel.parent).replace(os.sep, '/'), safe='/.-_')
                        text = header + f'Original: [{path.name}]({original})\n\nTeil {previous_count+i:04d}\n\n' + (output / name).read_text(encoding='utf-8')
                        target = guarded_path(self.root, rel)
                        atomic_text(target, text)
                        outputs[rel.as_posix()] = sha256_file(target)
                    base.update(result, outputs=outputs, converted_at=now())
                    if base['status'] == 'completed' and base['warnings']:
                        base['status'] = 'completed_with_warnings'
                    if base['status'] == 'partial':
                        base['retry_after'] = time.time() + 3600
                        report['partial'] += 1
                    records[key] = base
                    report['converted'] += 1
            except Exception as exc:
                # Don't log parser diagnostics which may include document text or credentials.
                records[key] = {'path': key, 'sha256': digest, 'engine': options_key,
                                'status': 'failed', 'outputs': {}, 'warnings': ['Konvertierung fehlgeschlagen: ' + type(exc).__name__],
                                'page_count': None, 'deadlines': [], 'last_attempt': now(), 'retry_after': time.time()+3600}
                report['failed'] += 1
                LOG.warning('EXTRAKTION fehlgeschlagen: %s (%s); erneuter Versuch später', key, type(exc).__name__)
            self.state.save()  # Checkpoint after every file, including failures.
        self.state.data['last_extraction'] = dict(report, at=now())
        self.state.save()
        LOG.info('EXTRAKTION: %s', report)
        return report


def extract(args, state):
    try:
        return Extractor(args, state).process()
    except Exception as exc:
        LOG.warning('EXTRAKTION unvollständig (%s); Downloads und Upload bleiben aktiv', type(exc).__name__)
        return {'failed': 1}


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--worker':
        worker(sys.argv[2])
    else:
        raise SystemExit('Dieses Modul wird über studip_sync.py --extract-only gestartet.')

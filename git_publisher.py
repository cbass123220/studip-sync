"""Publish managed study files to a dedicated private GitHub repository."""
from __future__ import annotations
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path
from urllib.parse import urlsplit
import requests
from requests.auth import AuthBase
from document_extract import SECRET_NAME, normalized_path
from sync_core import guarded_path, sha256_file, now, public_url

LOG = logging.getLogger('studip_sync')


class PublishError(RuntimeError):
    pass


class NoAccountAuth(AuthBase):
    def __call__(self, request):
        request.headers.pop('Authorization', None)
        return request


def repository_name(url):
    p = urlsplit(url)
    if p.scheme != 'https' or p.netloc.lower() != 'github.com' or p.username or p.password or p.query or p.fragment:
        raise PublishError('Uploadziel muss eine GitHub-HTTPS-Adresse ohne Zugangsdaten sein')
    name = p.path.strip('/').removesuffix('.git')
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', name):
        raise PublishError('Ungültiger GitHub-Repositoryname')
    return name


def windows_path(path):
    value = str(Path(path).absolute())
    return Path('\\\\?\\' + value) if os.name == 'nt' and not value.startswith('\\\\?\\') else Path(value)


class GitPublisher:
    def __init__(self, args, state):
        self.args, self.state = args, state
        self.last_code = 0
        self.settings = {}
        self.root = None

    def git(self, *arguments, data=None, allowed=(0,)):
        env = os.environ.copy()
        env.update({'GIT_TERMINAL_PROMPT': '0', 'GCM_INTERACTIVE': 'never', 'GIT_LITERAL_PATHSPECS': '1'})
        timeout = self.settings.get('push_timeout_seconds', 900) if arguments[0] == 'push' else 120
        try:
            result = subprocess.run(['git', '-c', 'core.longpaths=true', '-c', 'core.autocrlf=false', '-c', 'credential.helper=',
                                     '-c', 'credential.helper=manager', '-C', str(self.root), *arguments],
                                    input=data, capture_output=True, timeout=timeout, env=env)
        except FileNotFoundError as exc:
            raise PublishError('Git fehlt. Git für Windows installieren und die einmalige Einrichtung ausführen.') from exc
        except subprocess.TimeoutExpired as exc:
            raise PublishError('Git-Zeitlimit erreicht; Anmeldung oder Netzwerk prüfen.') from exc
        if result.returncode not in allowed:
            # Credential helpers may emit sensitive diagnostics: never log raw
            # stdout/stderr. Authentication remains in Git Credential Manager.
            raise PublishError('Git-Schritt ' + arguments[0] + ' fehlgeschlagen; Anmeldung, Netzwerk und Repository prüfen.')
        return result.stdout.decode('utf-8', errors='replace').strip()

    def check_private(self, name):
        with requests.Session() as session:
            session.auth = NoAccountAuth()
            try:
                response = session.get('https://api.github.com/repos/' + name,
                                       headers={'Accept': 'application/vnd.github+json'}, timeout=(10, 20))
            except requests.RequestException as exc:
                raise PublishError('Privatstatus nicht prüfbar; Upload wird ausgelassen.') from exc
            try:
                if response.status_code == 404:
                    # Combined with a successful authenticated git fetch below,
                    # this proves a repository inaccessible without credentials.
                    return
                if response.status_code == 200 and response.json().get('private') is True:
                    return
                if response.status_code == 200:
                    raise PublishError('Upload gestoppt: Das Material-Repository ist öffentlich.')
                raise PublishError('Privatstatus unklar (HTTP ' + str(response.status_code) + '); kein Upload.')
            finally:
                response.close()

    def collect(self):
        items = {}
        records = list(self.state.data.get('files', {}).values())
        for source in self.state.data.get('public_sources', {}).values():
            records.extend(source.get('files', {}).values())
        records.extend(self.state.data.get('generated_reports', {}).values())
        for rel in self.settings.get('extra_files', []):
            records.append({'path': rel})
        excluded = {str(n).casefold() for n in self.settings.get('exclude_folders', ['Literatur', '_Sync-Verlauf'])}
        skipped = []
        for record in records:
            if not record.get('path'):
                continue
            rel = Path(record['path'])
            source = guarded_path(self.args.dest, rel)
            if any(part.startswith('.') or SECRET_NAME.search(part) for part in rel.parts):
                continue
            if any(part.casefold() in excluded or re.sub(r'^ordner (.*) öffnen$', r'\1', part.casefold().split('__')[0]) in excluded for part in rel.parts):
                continue
            if rel.suffix.lower() not in ('.pdf', '.md', '.docx', '.pptx', '.xlsx', '.txt', '.html', '.htm'):
                continue
            if not source.is_file():
                skipped.append({'path': rel.as_posix(), 'reason': 'lokale Datei fehlt'})
                continue
            if source.stat().st_size > self.settings.get('max_file_mb', 90) * 1024 * 1024:
                skipped.append({'path': rel.as_posix(), 'reason': 'Dateigröße überschreitet Uploadlimit'})
                continue
            digest = sha256_file(source)
            target = (Path('materials') / rel).as_posix()
            entry = items.setdefault(target, {'path': target, 'local': source, 'sha256': digest,
                                              'bytes': source.stat().st_size, 'sources': [],
                                              'locally_modified': bool(record.get('sha256') and record['sha256'] != digest)})
            urls = list(record.get('sources', []))
            if record.get('source'):
                urls.append(record['source'])
            urls += self.state.data.get('documents', {}).get(digest, {}).get('sources', [])
            entry['sources'] = sorted(set(entry['sources'] + [public_url(u) for u in urls]))
        return items, skipped

    def copy_file(self, source, relative, digest):
        root = windows_path(self.root)
        target = guarded_path(root, relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_file() and sha256_file(target) == digest:
            return
        temp = target.parent / ('.upload-part-' + uuid.uuid4().hex)
        try:
            shutil.copyfile(source, temp)
            if sha256_file(temp) != digest:
                raise PublishError('Quelldatei wurde während des Kopierens verändert; nächster Durchlauf versucht es erneut.')
            os.replace(temp, target)  # Only the export copy, never C:\Studium.
        finally:
            temp.unlink(missing_ok=True)

    def execute(self):
        config = json.loads(Path(self.args.config).read_text(encoding='utf-8-sig'))
        self.settings = config.get('publish', {})
        if not self.settings.get('enabled', False):
            return 0
        limit = self.settings.get('max_file_mb', 90)
        if not isinstance(limit, int) or not 1 <= limit <= 90:
            raise PublishError('Uploadlimit muss zwischen 1 und 90 MiB liegen.')
        push_timeout = self.settings.get('push_timeout_seconds', 900)
        if not isinstance(push_timeout, int) or not 60 <= push_timeout <= 3600:
            raise PublishError('Upload-Zeitlimit muss zwischen 60 und 3600 Sekunden liegen.')
        name = repository_name(self.settings['repository'])
        self.repository = name
        self.root = Path(self.settings['directory']).expanduser().absolute()
        if normalized_path(self.root) == normalized_path(self.args.dest) or normalized_path(self.root).is_relative_to(normalized_path(self.args.dest)):
            raise PublishError('Export-Repository muss außerhalb des Studienordners liegen.')
        if not (self.root / '.git').is_dir() or (self.root / '.git').is_symlink():
            raise PublishError('Material-Repository noch nicht eingerichtet. Einmal Setup-MaterialSync.ps1 ausführen.')
        if repository_name(self.git('remote', 'get-url', 'origin')) != name:
            raise PublishError('Origin stimmt nicht mit dem freigegebenen Uploadziel überein.')
        if self.git('branch', '--show-current') != 'main':
            raise PublishError('Material-Repository muss auf Branch main stehen.')
        if self.git('diff', '--cached', '--name-only'):
            raise PublishError('Bereits vorgemerkte Änderungen im Material-Repository; kein automatischer Commit.')
        self.check_private(name)
        self.git('fetch', 'origin', 'main')
        local, remote = self.git('rev-parse', 'HEAD'), self.git('rev-parse', 'origin/main')
        tracking = self.state.data.setdefault('git_publish', {})
        pending = set(tracking.get('pending_commits', []))
        if local != remote:
            ahead = self.git('rev-list', 'origin/main..HEAD').splitlines()
            behind = self.git('rev-list', 'HEAD..origin/main').splitlines()
            if behind and not ahead and not self.git('status', '--porcelain'):
                self.git('merge', '--ff-only', 'origin/main')
                local = remote
                behind = []
            elif behind or not ahead or not set(ahead).issubset(pending):
                raise PublishError('Repository enthält andere oder auseinanderlaufende Commits. Kein Überschreiben/Force-Push.')
        items, skipped = self.collect()
        from ai_index import enrich_export, index_artifacts, readme, changes
        documents, old_index = enrich_export(self, items, skipped)
        if not items:
            raise PublishError('Noch keine verwalteten PDFs oder Markdown-Berichte vorhanden; zunächst synchronisieren.')
        LOG.info('UPLOAD vorbereitet: %d Dateien, %d ausgelassen. Der erste Upload kann einige Minuten dauern.', len(items), len(skipped))
        for relative, item in items.items():
            self.copy_file(item['local'], relative, item['sha256'])
        ai_paths = index_artifacts(self.root, documents)
        readme(self.root)
        changes(self.root, documents, old_index)
        manifest = {'schema': 1, 'producer': 'study-sync-export',
                    'source_runs': {'studip': self.state.data.get('last_run'), 'public': self.state.data.get('last_public_run')},
                    'source_counts': {'studip': self.state.data.get('last_counts'), 'public': self.state.data.get('last_public_counts')},
                    'documents': documents, 'skipped': sorted(skipped, key=lambda x: x['path']), 'ai_schema': 1}
        if old_index.get('documents') == documents and old_index.get('skipped') == manifest['skipped']:
            manifest['source_runs'] = old_index.get('source_runs', manifest['source_runs'])
            manifest['source_counts'] = old_index.get('source_counts', manifest['source_counts'])
        index_path = self.root / 'SYNC_INDEX.json'
        if index_path.exists():
            try:
                old = json.loads(index_path.read_text(encoding='utf-8'))
            except (ValueError, OSError) as exc:
                raise PublishError('Vorhandener SYNC_INDEX.json ist keine verwaltete Exportdatei.') from exc
            if old.get('producer') != 'study-sync-export':
                raise PublishError('Vorhandener SYNC_INDEX.json gehört nicht zur automatischen Übertragung.')
        index_text = json.dumps(manifest, ensure_ascii=False, indent=2) + '\n'
        temp = self.root / ('.upload-part-' + uuid.uuid4().hex)
        try:
            temp.write_text(index_text, encoding='utf-8')
            os.replace(temp, index_path)
        finally:
            temp.unlink(missing_ok=True)
        paths = sorted(items) + ['SYNC_INDEX.json', 'README.md', 'AI_CHANGES.md'] + ai_paths
        attributes = self.git('check-attr', '--cached', 'filter', '--stdin', data=('\n'.join(p for p in paths if p.endswith('.md') or p == 'SYNC_INDEX.json') + '\n').encode())
        if ': filter: lfs' in attributes:
            raise PublishError('Markdown/Indizes dürfen keine Git-LFS-Zeiger sein; .gitattributes prüfen.')
        self.git('add', '--pathspec-from-file=-', '--pathspec-file-nul', data=('\0'.join(paths) + '\0').encode())
        staged = self.git('diff', '--cached', '--name-only', '-z').split('\0')
        if not set(p for p in staged if p).issubset(set(paths)):
            raise PublishError('Unerwartete Dateien im Git-Index; Commit abgebrochen.')
        if self.git('diff', '--cached', '--diff-filter=D', '--name-only'):
            raise PublishError('Löschungen werden nicht automatisch veröffentlicht.')
        if any(staged):
            self.git('-c', 'user.name=' + self.settings.get('author_name', name.split('/')[0]),
                     '-c', 'user.email=' + self.settings.get('author_email', name.split('/')[0] + '@users.noreply.github.com'),
                     'commit', '-m', 'Synchronize study materials')
            local = self.git('rev-parse', 'HEAD')
            pending.add(local)
            tracking['pending_commits'] = sorted(pending)
            self.state.save()
        if local != remote:
            self.git('push', 'origin', 'HEAD:refs/heads/main')
        confirmed = self.git('ls-remote', '--heads', 'origin', 'refs/heads/main').split()
        if not confirmed or confirmed[0] != local:
            raise PublishError('Serverstand konnte nach dem Upload nicht bestätigt werden.')
        tracking.update({'pending_commits': [], 'last_success': now(), 'commit': local,
                         'repository': name, 'files': len(documents), 'skipped': skipped})
        self.state.save()
        LOG.info('UPLOAD bestätigt: %d Dateien, %d ausgelassen | Repository: %s | Commit: %s',
                 len(documents), len(skipped), name, local[:12])
        for item in skipped:
            LOG.warning('UPLOAD ausgelassen: %s (%s)', item['path'], item['reason'])
        return 0

    def publish(self):
        try:
            self.last_code = self.execute()
        except Exception as exc:
            self.last_code = 2
            reason = str(exc) if isinstance(exc, PublishError) else type(exc).__name__
            LOG.warning('UPLOAD nicht abgeschlossen: %s Der lokale Abgleich läuft weiter.', reason)
        return self.last_code

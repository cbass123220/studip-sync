"""Shared, credential-free state and file storage for Stud.IP and public sources."""
from __future__ import annotations
import hashlib
import json
import os
import re
import unicodedata
import uuid
import logging
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode


def public_url(url):
    """Keep useful source links, omitting credentials and common secret params."""
    p = urlsplit(url)
    host = p.hostname or ""
    if p.port:
        host += ":" + str(p.port)
    query = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
             if not re.search(r"token|password|secret|session|signature|credential|saml|sid$|auth", k, re.I)]
    return urlunsplit((p.scheme, host, p.path, urlencode(query), ""))

def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def safe_name(name, limit=90):
    name = unicodedata.normalize("NFC", name)
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    name = re.sub(r"\s+", " ", name) or "Unbenannt"
    if re.match(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", name, re.I):
        name = "_" + name
    if len(name) > limit:
        suffix = Path(name).suffix[:15]
        name = name[:limit - len(suffix) - 11] + "__" + hashlib.sha256(name.encode()).hexdigest()[:9] + suffix
    return name.rstrip(" .")


def identified_dir(name, identity):
    # Full stable identifier prevents equal course/folder names from colliding.
    return safe_name(name, 55) + "__" + identity


def sha256_file(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def guarded_path(root, relative):
    rel = Path(relative)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError("Unsicherer relativer Dateipfad")
    candidate = root / rel
    current = root
    # Also reject junctions on Python versions that expose is_junction().
    for component in rel.parts:
        current = current / component
        if current.is_symlink() or getattr(current, "is_junction", lambda: False)():
            raise ValueError("Symlink/Junction im Zielpfad")
    candidate.resolve().relative_to(root.resolve())
    return candidate


def publish_new(temp, directory, name, digest):
    """Never overwrite, rename, or delete an existing study file.

    Use a hard link to publish the complete file exclusively. If unavailable,
    exclusive creation and copy are used. Only our own partial file is removed.
    """
    directory.mkdir(parents=True, exist_ok=True)
    name = safe_name(name)
    base = directory / name
    if base.is_file() and not base.is_symlink() and sha256_file(base) == digest:
        return base, False
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    for attempt in range(1000):
        if attempt == 0:
            target = base
        else:
            p = Path(name)
            target = directory / f"{p.stem}__Stand_{stamp}__{digest[:12]}_{attempt}{p.suffix}"
        if target.exists() or target.is_symlink():
            continue
        try:
            os.link(temp, target)  # Atomic, fails if destination already exists.
            return target, True
        except FileExistsError:
            continue
        except OSError:
            try:
                import shutil
                with target.open("xb") as out, temp.open("rb") as src:
                    try:
                        shutil.copyfileobj(src, out, 1024 * 1024)
                        out.flush()
                        os.fsync(out.fileno())
                    except BaseException:
                        out.close()
                        target.unlink(missing_ok=True)  # Only the file WE just created.
                        raise
                return target, True
            except FileExistsError:
                continue
    raise RuntimeError("Kein freier Dateiname gefunden")


class State:
    def __init__(self, path):
        self.path = path
        if path.is_symlink():
            raise ValueError("Statusdatei darf kein Symlink sein")
        self.data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {
            "schema": 1, "courses": {}, "folders": {}, "files": {}
        }
        if self.data.get("schema") != 1 or any(not isinstance(self.data.get(k), dict) for k in ("courses", "folders", "files")):
            raise ValueError("Statusdatei ungültig; bleibt unverändert. Bitte prüfen.")

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(self.path.name + "." + uuid.uuid4().hex + ".tmp")
        try:
            with temp.open("x", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp, self.path)  # Own metadata only; never study files.
        finally:
            temp.unlink(missing_ok=True)


@contextmanager
def single_instance(path):
    """OS releases this lock after a crash; no stale PID lock to delete."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as f:
        f.seek(0, 2)
        if f.tell() == 0:
            f.write(b"0")
            f.flush()
        f.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("Stud.IP-Sync läuft bereits. Keine zweite Instanz gestartet.") from exc
        try:
            yield
        finally:
            f.seek(0)
            if os.name == "nt":
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)


class ContentStore:
    """One content index for both downloaders; existing duplicates are retained.

    Index all PDFs by content, not filename. Stat caching avoids rehashing a whole
    course archive hourly. A candidate is always rehashed before being reused.
    """
    def __init__(self, root, state, logger=None):
        self.root, self.state = Path(root), state
        self.log = logger or logging.getLogger('studip_sync')
        self.cache = state.data.setdefault('content_index', {})
        self.documents = state.data.setdefault('documents', {})
        self.by_hash = {}

    def index_existing(self):
        self.by_hash = {}
        present = set()
        for directory, dirs, names in os.walk(self.root, followlinks=False):
            base = Path(directory)
            dirs[:] = [d for d in dirs if not (base / d).is_symlink()
                       and not getattr(base / d, 'is_junction', lambda: False)()]
            for name in names:
                if not name.lower().endswith('.pdf') or name.startswith('.studip-part-'):
                    continue
                path = base / name
                try:
                    rel = str(path.relative_to(self.root))
                    guarded_path(self.root, rel)
                    stat = path.stat()
                    signature = [stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]
                    record = self.cache.get(rel, {})
                    digest = record.get('sha256') if record.get('stat') == signature else None
                    if not digest:
                        digest = sha256_file(path)
                    self.cache[rel] = {'sha256': digest, 'stat': signature}
                    self.by_hash.setdefault(digest, []).append(rel)
                    present.add(rel)
                except (OSError, ValueError):
                    self.log.warning('PDF beim Indexieren nicht lesbar: %s', name)
        # Removing stale index records never removes actual local files.
        for key in list(self.cache):
            if key not in present:
                self.cache.pop(key)
        self.log.info('Inhaltsindex: %d vorhandene PDFs geprüft', len(present))

    def find(self, digest):
        for rel in self.by_hash.get(digest, []):
            try:
                path = guarded_path(self.root, rel)
                if path.is_file() and sha256_file(path) == digest:
                    return path
            except (OSError, ValueError):
                continue
        return None

    def register(self, path, digest, source_url=None):
        rel = str(path.relative_to(self.root))
        stat = path.stat()
        self.cache[rel] = {'sha256': digest, 'stat': [stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]}
        paths = self.by_hash.setdefault(digest, [])
        if rel not in paths:
            paths.append(rel)
        doc = self.documents.setdefault(digest, {'paths': [], 'sources': []})
        if rel not in doc['paths']:
            doc['paths'].append(rel)
        if source_url:
            source_url = public_url(source_url)
            if source_url not in doc['sources']:
                doc['sources'].append(source_url)

    def place_pdf(self, temp, directory, name, digest, source_url):
        existing = self.find(digest)
        if existing:
            self.register(existing, digest, source_url)
            return existing, False, True
        target, created = publish_new(temp, directory, name, digest)
        self.register(target, digest, source_url)
        return target, created, False

    def write_markdown(self, module_rel, text, key, filename='STUDIENAGENDA.md'):
        """Update only our own unchanged report; preserve manual edits/history."""
        reports = self.state.data.setdefault('generated_reports', {})
        record = reports.get(key, {})
        directory = guarded_path(self.root, module_rel)
        directory.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
        target = guarded_path(self.root, record['path']) if record.get('path') else directory / filename
        if target.is_file() and sha256_file(target) == digest:
            reports[key] = {'path': str(target.relative_to(self.root)), 'sha256': digest}
            return target
        owned = bool(record and target.is_file() and sha256_file(target) == record.get('sha256'))
        if target.exists() and not owned:
            # User's existing report/annotations are never overwritten.
            target = directory / (Path(filename).stem + '__Sync_' + uuid.uuid4().hex[:12] + '.md')
        temp = directory / ('.studip-part-' + uuid.uuid4().hex)
        try:
            with temp.open('xb') as f:
                f.write(text.encode('utf-8'))
                f.flush()
                os.fsync(f.fileno())
            if owned:
                history = guarded_path(self.root, Path(module_rel) / '_Sync-Verlauf')
                publish_new(target, history, target.stem + '__' + record['sha256'][:16] + '.md', record['sha256'])
                os.replace(temp, target)  # Previous generated version retained above.
            else:
                target, _ = publish_new(temp, directory, target.name, digest)
            reports[key] = {'path': str(target.relative_to(self.root)), 'sha256': digest}
            return target
        finally:
            temp.unlink(missing_ok=True)

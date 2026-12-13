"""Install the program update; preserve study data, profile and custom sources."""
from __future__ import annotations
import argparse
import ast
import copy
import json
import shutil
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime
from pathlib import Path

FILES = ['studip_sync.py', 'sync_core.py', 'public_sources.py', 'agenda_reports.py', 'git_publisher.py',
         'document_extract.py', 'ai_index.py', 'Update-AIExtraction.ps1', 'AI_ACCESS.md', 'test_document_extract.py', 'requirements.txt', 'Start-StudIPSync.ps1', 'Register-StudIPSync.ps1',
         'test_studip_sync.py', 'test_public_sources.py', 'test_git_publisher.py', 'README.md', 'Setup-MaterialSync.ps1']


def merge_config(existing, defaults):
    merged = copy.deepcopy(existing)
    for key, value in defaults.items():
        merged.setdefault(key, copy.deepcopy(value))
    for key, value in defaults.get('extraction', {}).items():
        merged.setdefault('extraction', {}).setdefault(key, copy.deepcopy(value))
    for key, value in defaults['modules'].items():
        merged['modules'].setdefault(key, copy.deepcopy(value))
    identifiers = {s['id'] for s in merged['sources']}
    for source in defaults['sources']:
        if source['id'] not in identifiers:
            merged['sources'].append(copy.deepcopy(source))
    return merged


def install(source, target, with_dependencies=False):
    from public_sources import load_config
    # Fail before touching an installed program when required libraries/code
    # are missing, malformed, or incompatible with this Python interpreter.
    source, target = Path(source).resolve(), Path(target).absolute()
    if source == target.resolve():
        raise ValueError('Update zuerst in einen separaten Ordner entpacken')
    for name in FILES:
        path = source / name
        if not path.is_file():
            raise FileNotFoundError('Update-Datei fehlt: ' + name)
        if path.suffix == '.py':
            ast.parse(path.read_text(encoding='utf-8'), filename=name)
    defaults = load_config(source / 'sources.json')
    config_path = target / 'sources.json'
    existing = load_config(config_path) if config_path.exists() else None
    merged = merge_config(existing, defaults) if existing else defaults
    # Validate the resulting merge, rather than only the input files.
    with tempfile.TemporaryDirectory(prefix='studip-update-') as scratch:
        check = Path(scratch) / 'sources.json'
        check.write_text(json.dumps(merged), encoding='utf-8')
        load_config(check)
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S') + '_' + uuid.uuid4().hex[:8]
    backup = target.parent / 'Programm-Sicherungen' / stamp
    backup.mkdir(parents=True, exist_ok=False)
    target.mkdir(parents=True, exist_ok=True)
    for name in FILES + ['sources.json']:
        old = target / name
        if old.exists():
            if old.is_symlink() or not old.is_file():
                raise ValueError('Ziel ist keine normale Programmdatei: ' + name)
            shutil.copy2(old, backup / name)
    # Back up before changing dependencies or installed code.
    if with_dependencies:
        subprocess.run([sys.executable, '-m', 'pip', 'install', '-r', str(source / 'requirements.txt')], check=True)
    import requests, bs4, pypdf, tzdata, pymupdf, docx, pptx, openpyxl, markdownify
    for name in FILES:
        shutil.copy2(source / name, target / name)
    temp = target / ('sources.' + uuid.uuid4().hex + '.tmp')
    try:
        temp.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        temp.replace(config_path)
    finally:
        temp.unlink(missing_ok=True)
    print('Version 2.2 installiert:', target)
    print('Vorherige Programmdateien gesichert:', backup)
    print('Eigene Quellenkonfigurationen beibehalten; neue Standardquelle bei Bedarf ergänzt.')
    print('Studienunterlagen, Sync-Status und Browserprofil bleiben erhalten.')
    return backup


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', type=Path, default=Path(r'C:\StudIP-Sync\Vollsync'))
    parser.add_argument('--state', type=Path, default=Path(r'C:\StudIP-Sync\sync-state.json'))
    parser.add_argument('--with-dependencies', action='store_true')
    args = parser.parse_args()
    try:
        from sync_core import single_instance
        with single_instance(args.state.parent / 'studip-sync.lock'):
            install(Path(__file__).parent, args.target, args.with_dependencies)
    except Exception as exc:
        print('Update fehlgeschlagen:', type(exc).__name__, str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

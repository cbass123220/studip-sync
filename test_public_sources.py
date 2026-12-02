"""Real local HTTP integration tests; no university account required."""
import io
import json
import logging
import tempfile
import threading
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta, date
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from pypdf import PdfWriter
import requests
import studip_sync as m
from sync_core import ContentStore, State, sha256_file
from public_sources import PublicSync, PublicScheduler, discover_links, load_config, NoAccountAuth
from agenda_reports import extract_findings, annotate, html_entries

CID = '7d64471d136143672cc70279a4608309'


def pdf(version=1):
    writer = PdfWriter()
    writer.add_blank_page(200, 200)
    writer.add_metadata({'/Revision': str(version)})
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


class Site:
    def __init__(self):
        self.resources = {}
        self.requests = []
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                site.requests.append((self.path, dict(self.headers)))
                item = site.resources.get(self.path)
                if item is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                if item.get('redirect'):
                    self.send_response(302)
                    self.send_header('Location', item['redirect'])
                    self.end_headers()
                    return
                etag = item.get('etag')
                status = 304 if etag and self.headers.get('If-None-Match') == etag else item.get('status', 200)
                self.send_response(status)
                if etag:
                    self.send_header('ETag', etag)
                self.send_header('Content-Type', item.get('type', 'application/pdf'))
                self.send_header('Content-Length', str(len(item['body'])) if status != 304 else '0')
                self.end_headers()
                if status != 304:
                    self.wfile.write(item['body'])

            def log_message(self, *args):
                pass
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.base = f'http://127.0.0.1:{self.server.server_port}/course/'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.add_page('<h2>Termine</h2><ul><li>Klausur findet am 12.02.2027 von 08.00 bis 10.30 Uhr statt.</li></ul>'
                      '<a href="Uebungsblatt_05.pdf">5. Übungsblatt</a>')
        self.resources['/course/Uebungsblatt_05.pdf'] = {'body': pdf(), 'etag': '"v1"'}

    def add_page(self, html, path='/course/index.html'):
        self.resources[path] = {'body': ('<html><meta charset="utf-8"><body>' + html + '</body></html>').encode(),
                                'type': 'text/html; charset=utf-8'}

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


class PublicTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.dest = self.root / 'Studium'
        self.dest.mkdir()
        self.state = State(self.root / 'state.json')
        self.store = ContentStore(self.dest, self.state)
        self.site = Site()
        self.config = {'schema': 1, 'timezone': 'Europe/Berlin', 'interval_seconds': 3600,
                       'modules': {'la': {'title': 'Lineare Algebra für Elektrotechnik', 'semester': 'WiSe 2026/27',
                                          'academic_years': [2026, 2027], 'studip_course_id': CID, 'fallback_path': 'LA'}},
                       'sources': [{'id': 'la-site', 'module': 'la', 'url': self.site.base + 'index.html',
                                    'allowed_prefixes': [self.site.base], 'max_depth': 2,
                                    'categories': [{'folder': 'Uebungen', 'pattern': '(?i)uebungsblatt'}]}]}
        self.config_path = self.root / 'sources.json'
        self.save_config()
        self.args = SimpleNamespace(dest=self.dest, state=self.root / 'state.json', config=self.config_path,
                                    interval=3600, interval_explicit=False)

    def tearDown(self):
        self.site.close()
        self.temp.cleanup()

    def save_config(self):
        self.config_path.write_text(json.dumps(self.config), encoding='utf-8')

    def run_sync(self):
        sync = PublicSync(load_config(self.config_path), self.args, self.state, self.store)
        code = sync.run()
        self.assertEqual(code, 0)
        return sync

    def record(self):
        return self.state.data['public_sources']['la-site']

    def test_new_and_304_no_duplicate_or_repeated_pdf_body(self):
        self.run_sync()
        path = self.dest / next(iter(self.record()['files'].values()))['path']
        self.assertTrue(path.is_file())
        self.site.requests.clear()
        again = self.run_sync()
        self.assertEqual(again.counts['unverändert'], 1)
        self.assertEqual(len(list(self.dest.rglob('*.pdf'))), 1)
        pdf_calls = [h for p, h in self.site.requests if p.endswith('.pdf')]
        self.assertEqual(pdf_calls[0].get('If-None-Match'), '"v1"')

    def test_metadata_limit_change_applies_without_pdf_redownload(self):
        self.run_sync()
        self.config['sources'][0]['pdf_metadata_pages'] = 10
        self.save_config()
        with mock.patch('public_sources.pdf_entries', return_value=([], [])) as extract:
            self.run_sync()
            self.assertEqual(extract.call_args.args[2], 10)
        self.assertEqual(next(iter(self.record()['files'].values()))['metadata_pages'], 10)
        self.assertEqual(len(list(self.dest.rglob('*.pdf'))), 1)

    def test_changed_same_filename_preserves_both_versions(self):
        self.run_sync()
        before = next(iter(self.record()['files'].values())).copy()
        self.site.resources['/course/Uebungsblatt_05.pdf'] = {'body': pdf(2), 'etag': '"v2"'}
        sync = self.run_sync()
        after = next(iter(self.record()['files'].values()))
        self.assertNotEqual(before['sha256'], after['sha256'])
        self.assertNotEqual(before['path'], after['path'])
        self.assertEqual((self.dest / before['path']).read_bytes(), pdf())
        self.assertEqual(len(list(self.dest.rglob('*.pdf'))), 2)
        self.assertEqual(sync.counts['aktualisiert'], 1)

    def test_daily_full_verification_detects_broken_unchanged_etag(self):
        self.run_sync()
        record = next(iter(self.record()['files'].values()))
        record['last_full_check'] = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        self.site.resources['/course/Uebungsblatt_05.pdf']['body'] = pdf(3)
        self.run_sync()
        self.assertEqual(len(list(self.dest.rglob('*.pdf'))), 2)
        self.assertNotEqual(record['sha256'], next(iter(self.record()['files'].values()))['sha256'])

    def test_new_link_is_discovered_next_run(self):
        self.run_sync()
        self.site.add_page('<a href="Uebungsblatt_05.pdf">5</a><a href="Loesung_05.pdf">Lösung</a>')
        self.site.resources['/course/Loesung_05.pdf'] = {'body': pdf(9), 'etag': '"solution"'}
        self.run_sync()
        self.assertEqual(len(self.record()['files']), 2)
        self.assertEqual(len(list(self.dest.rglob('*.pdf'))), 2)

    def test_nested_pages_scoped_and_cycles_deduplicated(self):
        self.site.add_page('<a href="more.html">Material</a><a href="../other.html">Outside</a>')
        self.site.add_page('<a href="index.html">Back</a><a href="Uebungsblatt_05.pdf">PDF</a>', '/course/more.html')
        self.run_sync()
        paths = [p for p, _ in self.site.requests]
        self.assertEqual(paths.count('/course/index.html'), 1)
        self.assertEqual(paths.count('/course/more.html'), 1)
        self.assertNotIn('/other.html', paths)

    def test_existing_studip_copy_reused(self):
        original = self.dest / 'Existing-LA' / 'Uebungsblatt_05.pdf'
        original.parent.mkdir()
        original.write_bytes(pdf())
        self.state.data['courses'][CID] = {'path': 'Existing-LA'}
        sync = self.run_sync()
        doc = next(iter(self.record()['files'].values()))
        self.assertEqual(self.dest / doc['path'], original)
        self.assertEqual(sync.counts['gemeinsam genutzt'], 1)
        self.assertEqual(len(list(self.dest.rglob('*.pdf'))), 1)
        self.assertTrue((original.parent / 'STUDIENAGENDA.md').exists())

    def test_reverse_studip_download_reuses_public_copy(self):
        self.run_sync()
        canonical = self.dest / next(iter(self.record()['files'].values()))['path']
        private = m.Sync.__new__(m.Sync)
        private.args, private.state, private.content_store = self.args, self.state, self.store
        private.counts = dict.fromkeys(('neu', 'aktualisiert', 'unverändert', 'fehler'), 0)
        private.resolve_download = lambda remote: self.site.base + 'Uebungsblatt_05.pdf'
        session = requests.Session()
        private.request = lambda url, headers: session.get(url, headers=headers, stream=True)
        remote = m.RemoteFile('d' * 32, 'Uebungsblatt_05.pdf', None, None)
        try:
            private.download(CID, Path('Existing-LA/Uebungen'), remote)
            private.download(CID, Path('Existing-LA/Uebungen'), remote)
        finally:
            session.close()
        self.assertEqual(len(list(self.dest.rglob('*.pdf'))), 1)
        self.assertEqual(self.state.data['files'][CID + ':' + 'd' * 32]['path'], str(canonical.relative_to(self.dest)))
        self.assertTrue(any('studip.tu-braunschweig.de' in s for s in self.store.documents[sha256_file(canonical)]['sources']))

    def test_user_annotations_are_preserved(self):
        self.run_sync()
        old = self.dest / next(iter(self.record()['files'].values()))['path']
        old.write_bytes(b'my local notes')
        self.run_sync()
        self.assertEqual(old.read_bytes(), b'my local notes')
        self.assertEqual(len(list(self.dest.rglob('*.pdf'))), 2)

    def test_user_markdown_not_overwritten(self):
        self.run_sync()
        before = self.dest / 'LA/STUDIENAGENDA.md'
        before.write_text('My personal notes', encoding='utf-8')
        self.run_sync()
        self.assertEqual(before.read_text(), 'My personal notes')
        report = self.dest / self.state.data['generated_reports']['module:la']['path']
        self.assertNotEqual(before, report)
        self.assertIn('Studienagenda', report.read_text())

    def test_generated_report_previous_version_retained(self):
        self.run_sync()
        before = (self.dest / 'LA/STUDIENAGENDA.md').read_bytes()
        self.site.add_page('<li>Die Klausur findet am 19.02.2027 statt.</li><a href="Uebungsblatt_05.pdf">PDF</a>')
        self.run_sync()
        snapshots = list((self.dest / 'LA/_Sync-Verlauf').glob('*.md'))
        self.assertTrue(any(p.read_bytes() == before for p in snapshots))

    def test_report_contains_unresolved_year_conflict(self):
        self.site.add_page('<h3>Übungsblätter</h3><li>5. Übungsblatt: Abgabe bis zum 03.12.2025 um 13.15 Uhr.</li>'
                           '<h3>Ankündigungen</h3><li>5. Übungsblatt: Abgabe bis zum 03.12.2026 um 13.15 Uhr.</li>'
                           '<a href="Uebungsblatt_05.pdf">PDF</a>')
        self.run_sync()
        report = (self.dest / 'LA/STUDIENAGENDA.md').read_text()
        self.assertIn('03.12.2025', report)
        self.assertIn('03.12.2026', report)
        self.assertIn('WIDERSPRUCH', report)
        self.assertIn('veraltet', report)
        self.assertIn('13.15 Uhr', report)

    def test_source_error_does_not_prevent_other_sources(self):
        bad = {**self.config['sources'][0], 'id': 'bad', 'url': self.site.base + 'missing.html'}
        self.config['sources'].insert(0, bad)
        sync = PublicSync(self.config, self.args, self.state, self.store)
        self.assertEqual(sync.run(), 2)
        self.assertEqual(len(self.record()['files']), 1)

    def test_html_returned_instead_of_pdf_not_saved(self):
        self.site.resources['/course/Uebungsblatt_05.pdf'] = {'body': b'<html>Login</html>', 'type': 'text/html'}
        sync = PublicSync(self.config, self.args, self.state, self.store)
        self.assertEqual(sync.run(), 2)
        self.assertEqual(len(list(self.dest.rglob('*.pdf'))), 0)

    def test_removed_source_link_keeps_local_copy(self):
        self.run_sync()
        path = self.dest / next(iter(self.record()['files'].values()))['path']
        self.site.add_page('<h2>Termine</h2><p>Vorlesung am Montag</p>')
        self.run_sync()
        self.assertTrue(path.exists())
        self.assertFalse(next(iter(self.record()['files'].values()))['linked'])

    def test_failed_page_marks_cached_dates_unconfirmed(self):
        self.run_sync()
        path = self.dest / next(iter(self.record()['files'].values()))['path']
        self.site.resources.pop('/course/index.html')
        sync = PublicSync(self.config, self.args, self.state, self.store)
        self.assertEqual(sync.run(), 2)
        self.assertTrue(path.exists())
        self.assertIsNone(next(iter(self.record()['files'].values()))['linked'])
        report = (self.dest / 'LA/STUDIENAGENDA.md').read_text()
        self.assertIn('Nicht aktuell bestätigt', report)
        self.assertNotIn('aktuell nicht mehr verlinkt, lokale Kopie behalten', report)

    def test_missing_local_file_refetched(self):
        self.run_sync()
        path = self.dest / next(iter(self.record()['files'].values()))['path']
        path.unlink()
        self.run_sync()
        self.assertEqual(path.read_bytes(), pdf())

    def test_public_only_cli_never_imports_playwright(self):
        argv = ['studip_sync.py', '--once', '--public-only', '--config', str(self.config_path),
                '--dest', str(self.dest), '--state', str(self.args.state)]
        with mock.patch('sys.argv', argv), mock.patch.dict('sys.modules', {'playwright': None, 'playwright.sync_api': None}):
            self.assertEqual(m.main(), 0)
        self.assertEqual(len(list(self.dest.rglob('*.pdf'))), 1)

    def test_private_expired_login_does_not_stop_public_cli(self):
        fake_pw = mock.MagicMock()
        fake_context = mock.MagicMock()
        fake_pw.chromium.launch_persistent_context.return_value = fake_context
        manager = mock.MagicMock()
        manager.__enter__.return_value = fake_pw
        private = mock.MagicMock()
        private.run.side_effect = m.LoginRequired('expired')
        argv = ['studip_sync.py', '--once', '--config', str(self.config_path), '--dest', str(self.dest),
                '--profile', str(self.root / 'profile'), '--state', str(self.args.state), '--login-timeout', '0']
        with mock.patch('sys.argv', argv), mock.patch('playwright.sync_api.sync_playwright', return_value=manager), mock.patch.object(m, 'Sync', return_value=private):
            self.assertEqual(m.main(), 3)
        self.assertEqual(len(list(self.dest.rglob('*.pdf'))), 1)
        self.assertIn('module:la', State(self.args.state).data['generated_reports'])

    def test_public_timer_runs_hourly_without_private_login(self):
        current = [100.0]
        scheduler = PublicScheduler(self.args, self.state, self.store, clock=lambda: current[0])
        with mock.patch('public_sources.PublicSync') as sync_type:
            sync_type.return_value.run.return_value = 0
            scheduler.tick()
            scheduler.tick()
            self.assertEqual(sync_type.return_value.run.call_count, 1)
            current[0] += 3600
            scheduler.tick()
            self.assertEqual(sync_type.return_value.run.call_count, 2)

    def test_private_wait_services_public_timer(self):
        private = m.Sync.__new__(m.Sync)
        private.page = mock.MagicMock()
        private.public_tick = mock.Mock()
        private.pause(0.001)
        private.public_tick.assert_called()

    def test_source_changes_reloaded_without_editing_program(self):
        self.config['sources'][0]['enabled'] = False
        self.save_config()
        self.run_sync()
        self.assertEqual(len(self.site.requests), 0)
        self.config['sources'][0]['enabled'] = True
        self.save_config()
        self.run_sync()
        self.assertGreater(len(self.site.requests), 0)

    def test_outside_redirect_not_followed(self):
        self.site.resources['/course/Uebungsblatt_05.pdf'] = {'redirect': 'http://127.0.0.1:1/private'}
        sync = PublicSync(self.config, self.args, self.state, self.store)
        self.assertEqual(sync.run(), 2)
        self.assertEqual(len(list(self.dest.rglob('*.pdf'))), 0)

    def test_public_session_has_no_netrc_or_studip_authorization(self):
        session = requests.Session()
        session.auth = NoAccountAuth()
        with mock.patch('requests.sessions.get_netrc_auth', return_value=('secret-user', 'secret-password')):
            prepared = session.prepare_request(requests.Request('GET', self.site.base))
        self.assertNotIn('Authorization', prepared.headers)
        self.assertEqual(len(session.cookies), 0)
        session.close()

    def test_config_rejects_escape_path(self):
        self.config['modules']['la']['fallback_path'] = '../outside'
        self.save_config()
        with self.assertRaises(ValueError):
            load_config(self.config_path)

    def test_inspection_before_exam_flagged_without_repair(self):
        entries = [dict(text='Die Klausur findet am 12.02.2027 statt.', heading='Termine', source='https://example.test/a', location='Webseite'),
                   dict(text='Die Einsichtnahme findet am 15.02.2026 statt.', heading='Termine', source='https://example.test/a', location='Webseite')]
        findings = annotate(extract_findings(entries), [2026, 2027], date(2026, 12, 2))
        review = next(f for f in findings if f['key'] == 'exam_review')
        self.assertEqual(review['original_date'], '15.02.2026')
        self.assertTrue(any('Unplausibel' in x for x in review['flags']))


class InstallerTests(unittest.TestCase):
    def test_config_merge_preserves_user_settings_and_adds_defaults(self):
        from install_update import merge_config
        existing = {'schema': 1, 'interval_seconds': 7200,
                    'modules': {'la': {'title': 'Custom'}}, 'sources': [{'id': 'mine', 'enabled': False}]}
        defaults = {'schema': 1, 'interval_seconds': 3600,
                    'modules': {'la': {'title': 'Default'}, 'new': {'title': 'New'}},
                    'sources': [{'id': 'mine', 'enabled': True}, {'id': 'new'}]}
        result = merge_config(existing, defaults)
        self.assertEqual(result['interval_seconds'], 7200)
        self.assertEqual(result['modules']['la']['title'], 'Custom')
        self.assertFalse(result['sources'][0]['enabled'])
        self.assertEqual(len(result['sources']), 2)
        self.assertIn('new', result['modules'])

    def test_install_backs_up_program_and_preserves_user_data(self):
        from install_update import install
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / 'Vollsync'
            target.mkdir()
            (target / 'studip_sync.py').write_text('# previous program', encoding='utf-8')
            (root / 'sync-state.json').write_text('existing-state', encoding='utf-8')
            studies = root / 'Studium'
            studies.mkdir()
            (studies / 'notes.pdf').write_bytes(b'existing studies')
            defaults = json.loads(Path(__file__).with_name('sources.json').read_text())
            defaults['modules']['la-et-2026-27']['fallback_path'] = 'My existing LA'
            (target / 'sources.json').write_text(json.dumps(defaults), encoding='utf-8')
            backup = install(Path(__file__).parent, target)
            self.assertEqual((backup / 'studip_sync.py').read_text(), '# previous program')
            self.assertEqual((root / 'sync-state.json').read_text(), 'existing-state')
            self.assertEqual((studies / 'notes.pdf').read_bytes(), b'existing studies')
            result = json.loads((target / 'sources.json').read_text())
            self.assertEqual(result['modules']['la-et-2026-27']['fallback_path'], 'My existing LA')
            self.assertTrue((target / 'public_sources.py').is_file())


if __name__ == '__main__':
    logging.disable(logging.CRITICAL)
    unittest.main(verbosity=2)

"""Private export tests with local bare Git remotes; no real uploads."""
import json
import logging
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from git_publisher import GitPublisher, PublishError, repository_name
from sync_core import State


def git(directory, *args):
    p = subprocess.run(['git', '-C', str(directory), *args], capture_output=True, check=True)
    return p.stdout.decode().strip()


class LocalPublisher(GitPublisher):
    """Only substitute remote identity/privacy; transport remains real local Git."""
    def git(self, *args, **kwargs):
        if args == ('remote', 'get-url', 'origin'):
            return 'https://github.com/example/materials.git'
        return super().git(*args, **kwargs)

    def check_private(self, name):
        if getattr(self, 'privacy_error', False):
            raise PublishError('Repository öffentlich')


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.dest = self.root / 'studies'
        self.dest.mkdir()
        self.remote, self.clone = self.root / 'remote.git', self.root / 'clone'
        subprocess.run(['git', 'init', '--bare', '-b', 'main', str(self.remote)], check=True, capture_output=True)
        subprocess.run(['git', 'clone', str(self.remote), str(self.clone)], check=True, capture_output=True)
        git(self.clone, 'config', 'user.name', 'test')
        git(self.clone, 'config', 'user.email', 'test@example.invalid')
        (self.clone / 'README.md').write_text('Private material repository')
        git(self.clone, 'add', 'README.md')
        git(self.clone, 'commit', '-m', 'Initial repository')
        git(self.clone, 'push', 'origin', 'main')
        self.state = State(self.root / 'state.json')
        (self.dest / 'LA').mkdir()
        (self.dest / 'LA/Blatt.pdf').write_bytes(b'%PDF-1.7\nfirst')
        (self.dest / 'LA/STUDIENAGENDA.md').write_text('# Study agenda')
        (self.dest / 'Cookies.json').write_text('private cookie; must never upload')
        self.state.data['files']['file'] = {'path': 'LA/Blatt.pdf', 'source': 'https://example.test/Blatt.pdf'}
        self.state.data.setdefault('generated_reports', {})['module:la'] = {'path': 'LA/STUDIENAGENDA.md'}
        self.state.data['last_run'] = '2026-12-02T20:00:00+00:00'
        self.config = self.root / 'sources.json'
        self.settings = {'enabled': True, 'repository': 'https://github.com/example/materials.git',
                         'directory': str(self.clone), 'max_file_mb': 90,
                         'author_name': 'test', 'author_email': 'test@example.invalid'}
        self.save_config()
        self.args = SimpleNamespace(dest=self.dest, config=self.config)
        self.publisher = LocalPublisher(self.args, self.state)

    def tearDown(self):
        self.temp.cleanup()

    def save_config(self):
        self.config.write_text(json.dumps({'publish': self.settings}), encoding='utf-8')

    def remote_files(self):
        return git(self.remote, 'ls-tree', '-r', '--name-only', 'main').splitlines()

    def test_upload_managed_files_and_manifest_only(self):
        self.assertEqual(self.publisher.publish(), 0)
        self.assertTrue({'README.md', 'SYNC_INDEX.json', 'AI_INDEX.md', 'AI_CHANGES.md',
                         'materials/LA/Blatt.pdf', 'materials/LA/STUDIENAGENDA.md'}.issubset(set(self.remote_files())))
        data = json.loads(git(self.remote, 'show', 'main:SYNC_INDEX.json'))
        self.assertEqual(len(data['documents']), 2)
        self.assertEqual(data['source_runs']['studip'], '2026-12-02T20:00:00+00:00')
        self.assertNotIn('private cookie', json.dumps(data))
        self.assertIn('last_success', self.state.data['git_publish'])

    def test_unchanged_files_no_new_commit(self):
        self.publisher.publish()
        first = git(self.clone, 'rev-parse', 'HEAD')
        self.state.data['last_run'] = '2026-12-13T23:00:00+00:00'
        self.assertEqual(self.publisher.publish(), 0)
        self.assertEqual(git(self.clone, 'rev-parse', 'HEAD'), first)

    def test_change_uploaded_and_old_git_version_retained(self):
        self.publisher.publish()
        old = git(self.clone, 'rev-parse', 'HEAD')
        (self.dest / 'LA/Blatt.pdf').write_bytes(b'%PDF-1.7\nchanged')
        self.assertEqual(self.publisher.publish(), 0)
        self.assertIn('first', git(self.remote, 'show', old + ':materials/LA/Blatt.pdf'))
        self.assertIn('changed', git(self.remote, 'show', 'main:materials/LA/Blatt.pdf'))

    def test_removed_local_file_never_deletes_remote_file(self):
        self.publisher.publish()
        (self.dest / 'LA/Blatt.pdf').unlink()
        self.assertEqual(self.publisher.publish(), 0)
        self.assertIn('materials/LA/Blatt.pdf', self.remote_files())
        self.assertEqual(self.state.data['git_publish']['skipped'][0]['reason'], 'lokale Datei fehlt')

    def test_preexisting_staged_secret_aborts(self):
        (self.clone / '.env').write_text('must not upload')
        git(self.clone, 'add', '.env')
        self.assertEqual(self.publisher.publish(), 2)
        self.assertNotIn('.env', self.remote_files())

    def test_unknown_local_commit_never_pushed(self):
        (self.clone / 'local.md').write_text('manual change')
        git(self.clone, 'add', 'local.md')
        git(self.clone, 'commit', '-m', 'Manual local change')
        self.assertEqual(self.publisher.publish(), 2)
        self.assertNotIn('local.md', self.remote_files())

    def test_public_repo_blocks_upload(self):
        self.publisher.privacy_error = True
        self.assertEqual(self.publisher.publish(), 2)
        self.assertEqual(self.remote_files(), ['README.md'])

    def test_pending_own_commit_retried_after_failed_push(self):
        original = self.publisher.git
        fail = [True]
        def execute(*args, **kwargs):
            if args[0] == 'push' and fail[0]:
                fail[0] = False
                raise PublishError('Network unavailable')
            return original(*args, **kwargs)
        self.publisher.git = execute
        self.assertEqual(self.publisher.publish(), 2)
        pending = self.state.data['git_publish']['pending_commits'][:]
        self.assertEqual(len(pending), 1)
        self.assertEqual(self.publisher.publish(), 0)
        self.assertEqual(self.state.data['git_publish']['pending_commits'], [])
        self.assertEqual(git(self.remote, 'rev-parse', 'main'), pending[0])

    def test_literature_and_history_excluded(self):
        folder = self.dest / 'Ordner Literatur öffnen__abc'
        folder.mkdir()
        (folder / 'Book.pdf').write_bytes(b'%PDF\nbook')
        self.state.data['files']['lit'] = {'path': str((folder / 'Book.pdf').relative_to(self.dest))}
        self.assertEqual(self.publisher.publish(), 0)
        self.assertFalse(any('Book.pdf' in p for p in self.remote_files()))

    def test_large_file_skipped_but_others_upload(self):
        self.settings['max_file_mb'] = 1
        self.save_config()
        (self.dest / 'LA/Huge.pdf').write_bytes(b'%PDF\n' + b'x' * (1024*1024))
        self.state.data['files']['huge'] = {'path': 'LA/Huge.pdf'}
        self.assertEqual(self.publisher.publish(), 0)
        self.assertNotIn('materials/LA/Huge.pdf', self.remote_files())
        self.assertTrue(self.state.data['git_publish']['skipped'])

    def test_unknown_manifest_preserved(self):
        (self.clone / 'SYNC_INDEX.json').write_text('{"personal":true}')
        self.assertEqual(self.publisher.publish(), 2)
        self.assertEqual(json.loads((self.clone / 'SYNC_INDEX.json').read_text()), {'personal': True})

    def test_disabled_means_no_git_or_network(self):
        self.settings['enabled'] = False
        self.save_config()
        with mock.patch.object(self.publisher, 'git', side_effect=AssertionError('unexpected Git')):
            self.assertEqual(self.publisher.publish(), 0)

    def test_real_private_check_rejects_public_or_unknown(self):
        for status in (200, 403, 429):
            response = mock.MagicMock(status_code=status)
            response.json.return_value = {'private': False}
            manager = mock.MagicMock()
            manager.__enter__.return_value.get.return_value = response
            with mock.patch('git_publisher.requests.Session', return_value=manager):
                with self.assertRaises(PublishError):
                    GitPublisher(self.args, self.state).check_private('example/materials')

    def test_command_does_not_prompt_or_expose_error_text(self):
        self.publisher.root = self.clone
        result = SimpleNamespace(returncode=1, stdout=b'', stderr=b'secret-test-token')
        with mock.patch('git_publisher.subprocess.run', return_value=result) as run:
            with self.assertRaises(PublishError) as caught:
                self.publisher.git('fetch', 'origin')
            self.assertNotIn('secret-test-token', str(caught.exception))
            self.assertEqual(run.call_args.kwargs['env']['GCM_INTERACTIVE'], 'never')
            self.assertEqual(run.call_args.kwargs['env']['GIT_TERMINAL_PROMPT'], '0')

    def test_escape_and_invalid_repository_rejected(self):
        for url in ('https://user:password@github.com/a/b.git','file:///tmp/repo','https://other.example/a/b.git'):
            with self.assertRaises(PublishError):
                repository_name(url)
        self.state.data['files']['escape'] = {'path': '../private.pdf'}
        self.assertEqual(self.publisher.publish(), 2)
        self.assertEqual(self.remote_files(), ['README.md'])

    def test_real_extraction_export_links_and_no_churn(self):
        from document_extract import Extractor
        import pymupdf
        self.args.state = self.state.path
        doc=pymupdf.open();page=doc.new_page();page.insert_text((40,60),'Aufgabe: I = U / R. Abgabe 18.12.2026.');doc.save(self.dest/'LA/Echt.pdf');doc.close()
        (self.dest/'LA/Notizen.txt').write_text('Frequenz f=1/T')
        Extractor(self.args,self.state).process()
        self.assertEqual(self.publisher.publish(),0)
        manifest=json.loads(git(self.remote,'show','main:SYNC_INDEX.json'))
        actual=next(d for d in manifest['documents'] if d['filename']=='Echt.pdf')
        self.assertEqual(actual['page_count'],1)
        self.assertTrue(actual['markdown_parts'])
        text=git(self.remote,'show','main:'+actual['markdown_path'])
        self.assertIn('I = U / R',text)
        self.assertIn('Seite 1',text)
        self.assertIn('AI_INDEX.md',self.remote_files())
        self.assertFalse(any('Cookies' in p for p in self.remote_files()))
        first=git(self.clone,'rev-parse','HEAD')
        self.state.data['last_run']='2030-01-01T12:00:00Z'
        self.assertEqual(self.publisher.publish(),0)
        self.assertEqual(first,git(self.clone,'rev-parse','HEAD'))

    def test_lfs_markdown_rejected(self):
        (self.clone/'.gitattributes').write_text('*.md filter=lfs\n')
        git(self.clone,'add','.gitattributes')
        git(self.clone,'commit','-m','LFS rules')
        git(self.clone,'push','origin','main')
        self.assertEqual(self.publisher.publish(),2)
        self.assertNotIn('AI_INDEX.md',self.remote_files())

    def test_clean_remote_advance_fast_forwards_without_overwrite(self):
        other=self.root/'other'
        subprocess.run(['git','clone',str(self.remote),str(other)],check=True,capture_output=True)
        git(other,'config','user.name','test');git(other,'config','user.email','test@example.invalid')
        (other/'Hinweise.md').write_text('Existing external addition')
        git(other,'add','Hinweise.md');git(other,'commit','-m','External update');git(other,'push','origin','main')
        self.assertEqual(self.publisher.publish(),0)
        self.assertIn('Hinweise.md',self.remote_files())

    def test_explicit_secret_text_name_never_published(self):
        self.settings['extra_files']=['Cookies.txt']
        (self.dest/'Cookies.txt').write_text('credentials')
        self.save_config()
        self.assertEqual(self.publisher.publish(),0)
        self.assertFalse(any('Cookies' in p for p in self.remote_files()))


if __name__ == '__main__':
    logging.disable(logging.CRITICAL)
    unittest.main(verbosity=2)

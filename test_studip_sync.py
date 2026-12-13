"""Offline regression tests. No account, password or live university requests."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import studip_sync as m

CID = "a" * 32
FID = "b" * 32
SUB = "c" * 32
FILE = "d" * 32
ROOT_URL = m.BASE + "dispatch.php/course/files/index/" + FID
SUB_URL = m.BASE + "dispatch.php/course/files/index/" + SUB
DOWNLOAD_URL = m.BASE + "sendfile.php?file_id=" + FILE
PDF1 = b"%PDF-1.7\nfirst version\n%%EOF"
PDF2 = b"%PDF-1.7\nupdated version\n%%EOF"


def listing(body):
    return '<main><table><tbody>' + body + '</tbody></table></main>'


class Response:
    def __init__(self, content=PDF1, status=200, headers=None):
        self.content, self.status_code = content, status
        self.headers = {"Content-Type": "application/pdf", "ETag": '"v1"', **(headers or {})}
        self.closed = False

    def iter_content(self, size):
        yield self.content

    def close(self):
        self.closed = True


class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.dest = self.root / "studies"
        self.dest.mkdir()
        self.state = m.State(self.root / "state.json")
        self.sync = m.Sync.__new__(m.Sync)
        self.sync.args = SimpleNamespace(dest=self.dest)
        self.sync.state = self.state
        self.sync.counts = dict.fromkeys(("neu", "aktualisiert", "unverändert", "fehler"), 0)
        self.sync.resolve_download = lambda remote: DOWNLOAD_URL
        self.sync.pause = lambda seconds: None
        self.response = Response()
        self.headers_seen = []

        def request(url, headers):
            self.headers_seen.append(headers)
            return self.response

        self.sync.request = request
        self.remote = m.RemoteFile(FILE, "Blatt.pdf", DOWNLOAD_URL, None)

    def tearDown(self):
        self.tmp.cleanup()

    def sync_file(self):
        self.sync.download(CID, Path("course"), self.remote)

    def test_new_and_identical(self):
        self.sync_file()
        self.sync_file()
        self.assertEqual(len(list((self.dest / "course").glob("*.pdf"))), 1)
        self.assertEqual(self.sync.counts["neu"], 1)
        self.assertEqual(self.sync.counts["unverändert"], 1)

    def test_update_preserves_original(self):
        self.sync_file()
        self.response = Response(PDF2, headers={"ETag": '"v2"'})
        self.sync_file()
        files = list((self.dest / "course").glob("*.pdf"))
        self.assertEqual(len(files), 2)
        self.assertEqual((self.dest / "course" / "Blatt.pdf").read_bytes(), PDF1)
        self.assertEqual({f.read_bytes() for f in files}, {PDF1, PDF2})
        latest = self.state.data["files"][CID + ":" + FILE]
        self.assertEqual((self.dest / latest["path"]).read_bytes(), PDF2)

    def test_user_modified_file_preserved(self):
        self.sync_file()
        original = self.dest / "course" / "Blatt.pdf"
        original.write_bytes(b"my handwritten annotations")
        self.sync_file()
        self.assertEqual(original.read_bytes(), b"my handwritten annotations")
        self.assertNotIn("If-None-Match", self.headers_seen[-1])
        self.assertEqual(len(list((self.dest / "course").glob("*.pdf"))), 2)

    def test_untracked_existing_file_preserved(self):
        folder = self.dest / "course"
        folder.mkdir()
        (folder / "Blatt.pdf").write_bytes(b"private notes")
        self.sync_file()
        self.assertEqual((folder / "Blatt.pdf").read_bytes(), b"private notes")
        self.assertEqual(len(list(folder.glob("*.pdf"))), 2)

    def test_conditional_download(self):
        self.sync_file()
        self.response = Response(b"", status=304)
        self.sync_file()
        self.assertEqual(self.headers_seen[-1]["If-None-Match"], '"v1"')
        self.assertEqual(self.sync.counts["unverändert"], 1)

    def test_missing_local_file_refetched(self):
        self.sync_file()
        (self.dest / "course" / "Blatt.pdf").unlink()
        self.sync_file()
        self.assertNotIn("If-None-Match", self.headers_seen[-1])
        self.assertEqual((self.dest / "course" / "Blatt.pdf").read_bytes(), PDF1)

    def test_moved_remote_file_keeps_old_path(self):
        self.sync_file()
        self.sync.download(CID, Path("other_course_folder"), self.remote)
        self.assertTrue((self.dest / "course" / "Blatt.pdf").exists())
        self.assertEqual((self.dest / "other_course_folder" / "Blatt.pdf").read_bytes(), PDF1)

    def test_remote_rename_keeps_old_filename(self):
        self.sync_file()
        self.remote.name = "Neuer_Name.pdf"
        self.sync_file()
        self.assertTrue((self.dest / "course" / "Blatt.pdf").exists())
        self.assertTrue((self.dest / "course" / "Neuer_Name.pdf").exists())

    def test_login_html_rejected(self):
        self.response = Response(b'<html><input type="password"></html>', headers={"Content-Type": "text/html"})
        with self.assertRaises(m.LoginRequired):
            self.sync_file()
        self.assertEqual(list((self.dest / "course").iterdir()), [])
        self.assertEqual(self.state.data["files"], {})

    def test_invalid_pdf_rejected(self):
        self.response = Response(b"not a PDF")
        with self.assertRaises(RuntimeError):
            self.sync_file()
        self.assertEqual(list((self.dest / "course").iterdir()), [])

    def test_partial_download_preserves_previous(self):
        self.sync_file()
        self.response = Response(PDF2, headers={"Content-Length": "10000000"})
        with self.assertRaises(RuntimeError):
            self.sync_file()
        self.assertEqual((self.dest / "course" / "Blatt.pdf").read_bytes(), PDF1)
        self.assertEqual(len(list((self.dest / "course").iterdir())), 1)

    def test_hash_without_remote_validators(self):
        self.response.headers = {"Content-Type": "application/pdf"}
        self.sync_file()
        self.sync_file()
        self.assertNotIn("If-None-Match", self.headers_seen[-1])
        self.assertEqual(self.sync.counts["unverändert"], 1)

    def test_parse_folder_file_and_breadcrumb(self):
        html = '<main><nav><a href="' + ROOT_URL + '">Root breadcrumb</a></nav><table><tbody>'
        html += '<tr><td><a href="' + SUB_URL + '">Übungen</a></td></tr>'
        html += '<tr><td><a href="' + m.BASE + 'dispatch.php/file/details/' + FILE + '">Blatt.pdf</a></td>'
        html += '<td><a href="' + DOWNLOAD_URL + '">Download</a></td></tr></tbody></table></main>'
        files, folders, pages = m.parse_listing(html, ROOT_URL)
        self.assertEqual(list(folders), [SUB])
        self.assertEqual(files[0].identity, FILE)
        self.assertEqual(files[0].name, "Blatt.pdf")
        self.assertEqual(files[0].download, DOWNLOAD_URL)
        self.assertEqual(pages, [])

    def test_folder_info_action_is_not_a_file(self):
        # Stud.IP uses file/details for BOTH files and folders. Every normal
        # folder row can therefore have the same 'Info' action as a file row.
        html = listing('<tr><td><a href="' + SUB_URL + '">Übungsblätter</a></td>'
                       '<td class="actions"><a href="' + m.BASE + 'dispatch.php/file/details/' + SUB + '">Info</a>'
                       '<a href="' + m.BASE + 'dispatch.php/file/download_folder/' + SUB + '">Ordner herunterladen</a></td></tr>')
        files, folders, _ = m.parse_listing(html, ROOT_URL)
        self.assertEqual(files, [])
        self.assertEqual(folders[SUB][0], 'Übungsblätter')

    def test_file_download_name_preferred_over_info_action(self):
        html = listing('<tr><td><a href="' + DOWNLOAD_URL + '">Schaltungen.pdf</a></td>'
                       '<td class="actions"><a href="' + m.BASE + 'dispatch.php/file/details/' + FILE + '">Info</a></td></tr>')
        files, folders, _ = m.parse_listing(html, ROOT_URL)
        self.assertEqual(files[0].name, 'Schaltungen.pdf')
        self.assertEqual(folders, {})

    def test_courses_include_study_groups_and_normalize_new_files_badges(self):
        url = m.BASE + 'dispatch.php/course/go?to=' + CID
        new_files = url + '&amp;redirect_to=https%3A%2F%2Fstudip.tu-braunschweig.de%2Fdispatch.php%2Fcourse%2Ffiles%2Fflat%3Fselect%3Dnew'
        html = '<main><table><caption>WiSe 2026/27</caption><tbody><tr><td><a href="' + url + '">Lineare Algebra</a></td><td><a href="' + new_files + '">Neue Dateien</a></td></tr></tbody></table></main>'
        courses = m.parse_courses(html, m.COURSES_URL)
        self.assertEqual(len(courses), 1)
        self.assertEqual(courses[CID]['name'], 'Lineare Algebra')
        parsed = m.parse_qs(m.urlsplit(courses[CID]['files_url']).query)
        self.assertEqual(parsed['to'], [CID])
        self.assertEqual(parsed['redirect_to'], ['dispatch.php/course/files'])

    def test_recursive_course_and_cycle(self):
        html_root = listing('<tr><td><a href="' + SUB_URL + '">Unterordner</a></td>'
                            '<td class="actions"><a href="' + m.BASE + 'dispatch.php/file/details/' + SUB + '">Info</a></td></tr>')
        html_child = listing('<tr><td><a href="' + ROOT_URL + '">Zurück</a></td></tr><tr><td><a href="' + DOWNLOAD_URL + '">Blatt.pdf</a></td></tr>')
        calls = []

        def navigate(url):
            calls.append(url)
            return (html_child if SUB in url else html_root), url

        self.sync.navigate = navigate
        self.sync.refresh_cookies = lambda: None
        self.sync.sync_course(CID, {"name": "LA", "semester": "WiSe 2026/27", "files_url": ROOT_URL})
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(list(self.dest.rglob("*.pdf"))), 1)
        self.assertEqual(self.sync.counts["fehler"], 0)

    def test_empty_course_keeps_old_downloads(self):
        self.sync_file()
        self.sync.navigate = lambda url: (listing(""), url)
        self.sync.refresh_cookies = lambda: None
        self.sync.sync_course(CID, {"name": "LA", "semester": "WiSe 2026/27", "files_url": ROOT_URL})
        self.assertEqual((self.dest / "course" / "Blatt.pdf").read_bytes(), PDF1)
        self.assertIn(CID + ":" + FILE, self.state.data["files"])

    def test_safe_paths_and_windows_names(self):
        for value in ("../escape", "/etc/passwd"):
            with self.assertRaises(ValueError):
                m.guarded_path(self.dest, value)
        self.assertEqual(m.safe_name("CON.pdf"), "_CON.pdf")
        self.assertNotIn("/", m.safe_name("../../a:b.pdf"))
        self.assertTrue(m.safe_name("a" * 150 + ".pdf").endswith(".pdf"))

    def test_symlink_rejected(self):
        link = self.dest / "linked"
        try:
            link.symlink_to(self.root, target_is_directory=True)
        except OSError:
            self.skipTest("Symlinks not available")
        with self.assertRaises(ValueError):
            m.guarded_path(self.dest, "linked/file.pdf")

    def test_atomic_state_and_corrupt_state(self):
        self.state.save()
        self.assertEqual(m.State(self.state.path).data, self.state.data)
        self.state.path.write_text("corrupt", encoding="utf-8")
        with self.assertRaises(json.JSONDecodeError):
            m.State(self.state.path)
        self.assertEqual(self.state.path.read_text(), "corrupt")

    def test_single_process_lock(self):
        path = self.root / "sync.lock"
        with m.single_instance(path):
            with self.assertRaises(RuntimeError):
                with m.single_instance(path):
                    self.fail("second process accepted")
        with m.single_instance(path):
            pass

    def test_request_rejects_external_redirect(self):
        self.sync.args.delay = 0.1
        response = Response(status=302, headers={"Location": "https://idp.example/login"})
        self.sync.http = SimpleNamespace(get=lambda *a, **k: response)
        # Use the real method (the normal download test stubs it).
        with self.assertRaises(m.LoginRequired):
            m.Sync.request(self.sync, DOWNLOAD_URL, {})
        self.assertTrue(response.closed)

    def test_external_pdf_is_not_misreported_as_expired_login(self):
        self.sync.args.delay = 0.1
        calls = []
        response = Response(status=302, headers={"Location": "https://publisher.example/book.pdf?token=secret"})

        def get(*args, **kwargs):
            calls.append(args[0])
            return response

        self.sync.http = SimpleNamespace(get=get)
        with self.assertRaises(m.ExternalDownload) as caught:
            m.Sync.request(self.sync, DOWNLOAD_URL, {})
        self.assertNotIsInstance(caught.exception, m.LoginRequired)
        self.assertNotIn("token", str(caught.exception))
        self.assertNotIn("secret", str(caught.exception))
        self.assertEqual(len(calls), 1)  # No request or cookies sent to publisher.
        self.assertTrue(response.closed)

    def test_literature_excluded_with_title_and_case_variants(self):
        for label in ('Literatur', 'literatur', 'Ordner Literatur öffnen', 'Ordner LITERATUR öffnen'):
            self.assertTrue(m.excluded_folder(label, ['Literatur']))
        self.assertFalse(m.excluded_folder('Literaturhinweise', ['Literatur']))
        self.assertFalse(m.excluded_folder('Übungsblätter', ['Literatur']))

    def test_literature_skips_subtree_and_other_downloads_continue(self):
        html = listing('<tr><td><a href="' + SUB_URL + '">Ordner Literatur öffnen</a></td></tr>'
                       '<tr><td><a href="' + DOWNLOAD_URL + '">Blatt.pdf</a></td></tr>')
        visited = []

        def navigate(url):
            visited.append(url)
            self.assertNotIn(SUB, url)
            return html, url

        self.sync.navigate = navigate
        self.sync.refresh_cookies = lambda: None
        self.sync.sync_course(CID, {"name": "Physik", "semester": "WiSe 2026/27", "files_url": ROOT_URL})
        self.assertEqual(len(visited), 1)
        self.assertEqual(self.sync.counts['Ordner ausgelassen'], 1)
        self.assertEqual(self.sync.counts['neu'], 1)
        self.assertEqual(self.sync.counts['fehler'], 0)
        self.assertEqual(len(list(self.dest.rglob('*.pdf'))), 1)

    def test_external_file_does_not_stop_next_file(self):
        second = m.BASE + 'sendfile.php?file_id=' + 'e' * 32
        html = listing('<tr><td><a href="' + DOWNLOAD_URL + '">Extern.pdf</a></td></tr>'
                       '<tr><td><a href="' + second + '">Blatt.pdf</a></td></tr>')
        completed = []

        def download(cid, rel, remote):
            if remote.name == 'Extern.pdf':
                raise m.ExternalDownload('Externer Link')
            completed.append(remote.name)

        self.sync.download = download
        self.sync.navigate = lambda url: (html, url)
        self.sync.refresh_cookies = lambda: None
        self.sync.sync_course(CID, {"name": "Physik", "semester": "WiSe 2026/27", "files_url": ROOT_URL})
        self.assertEqual(completed, ['Blatt.pdf'])
        self.assertEqual(self.sync.counts['externe Links ausgelassen'], 1)
        self.assertEqual(self.sync.counts['fehler'], 0)

    def test_reauthentication_retries_file_immediately(self):
        html = listing('<tr><td><a href="' + DOWNLOAD_URL + '">Blatt.pdf</a></td></tr>')
        attempts, logins = [], []

        def download(cid, rel, remote):
            attempts.append(remote.name)
            if len(attempts) == 1:
                raise m.LoginRequired('Login')

        self.sync.download = download
        self.sync.login = lambda: logins.append(True)
        self.sync.navigate = lambda url: (html, url)
        self.sync.refresh_cookies = lambda: None
        self.sync.sync_course(CID, {"name": "Physik", "semester": "WiSe 2026/27", "files_url": ROOT_URL})
        self.assertEqual(len(attempts), 2)
        self.assertEqual(len(logins), 1)
        self.assertEqual(self.sync.counts['fehler'], 0)

    def test_file_specific_login_failure_does_not_stop_rest(self):
        second = m.BASE + 'sendfile.php?file_id=' + 'e' * 32
        html = listing('<tr><td><a href="' + DOWNLOAD_URL + '">Gesperrt.pdf</a></td></tr>'
                       '<tr><td><a href="' + second + '">Offen.pdf</a></td></tr>')
        completed = []

        def download(cid, rel, remote):
            if remote.name == 'Gesperrt.pdf':
                raise m.LoginRequired('Login')
            completed.append(remote.name)

        self.sync.download = download
        self.sync.login = lambda: None
        self.sync.navigate = lambda url: (html, url)
        self.sync.refresh_cookies = lambda: None
        self.sync.sync_course(CID, {"name": "Physik", "semester": "WiSe 2026/27", "files_url": ROOT_URL})
        self.assertEqual(completed, ['Offen.pdf'])
        self.assertEqual(self.sync.counts['fehler'], 1)

    def test_daily_studip_verification_detects_content_change_despite_stale_etag(self):
        self.sync_file()
        record=self.state.data['files'][CID+':'+FILE]
        record['content_verified_at']='2000-01-01T00:00:00+00:00'
        self.response=Response(content=PDF2,headers={'ETag':record['etag']})
        seen=[]
        self.sync.request=lambda url,headers=None:(seen.append(headers) or self.response)
        self.sync_file()
        self.assertNotIn('If-None-Match',seen[0])
        self.assertEqual(len(list(self.dest.rglob('*.pdf'))),2)


if __name__ == "__main__":
    unittest.main(verbosity=2)

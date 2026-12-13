"""Local conversion, failure recovery and private-export integration tests."""
import json
import logging
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
import pymupdf
from document_extract import Extractor, discover, pdf_sections, DEFAULTS, settings_for
from sync_core import State, sha256_file


class ExtractionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.dest = self.root / 'studies'
        self.course = self.dest / 'WiSe 2026_27/Grundlagen ET'
        self.course.mkdir(parents=True)
        self.state = State(self.root / 'state.json')
        self.config = self.root / 'sources.json'
        self.config.write_text(json.dumps({'extraction': {'ocr': False, 'max_seconds': 30, 'chunk_chars': 1000}}))
        self.args = SimpleNamespace(dest=self.dest, state=self.state.path, config=self.config)

    def tearDown(self):
        self.temp.cleanup()

    def run_extract(self):
        return Extractor(self.args, self.state).process()

    def make_pdf(self, filename='Schaltungen.pdf'):
        path = self.course / filename
        doc = pymupdf.open()
        page = doc.new_page()
        page.insert_text((50, 50), 'Grundlagen der Elektrotechnik', fontsize=18)
        page.insert_text((50, 80), 'Aufgabe: I = U / R. Abgabe bis 18.12.2026.')
        page.draw_rect((50,100,150,180))
        for y in (130,150):
            page.draw_line((50,y),(150,y))
        page.draw_line((100,100),(100,180))
        page.insert_text((55,120),'U/V'); page.insert_text((105,120),'I/A')
        page.insert_text((55,145),'10'); page.insert_text((105,145),'0.5')
        page.insert_text((55,170),'20'); page.insert_text((105,170),'1.0')
        doc.save(path)
        doc.close()
        return path

    def test_formats_real_workers_and_original_hashes(self):
        from docx import Document
        from pptx import Presentation
        from openpyxl import Workbook
        pdf = self.make_pdf()
        (self.course/'Notizen.txt').write_text('Abgabe 19.12.2026\nVektor v=(1,2).\n' + 'Text '*600, encoding='utf-8')
        (self.course/'Seite.html').write_text('<h1>Aufgaben</h1><p>Abgabe bis 20.12.2026</p><table><tr><th>R</th><th>U</th></tr><tr><td>10</td><td>20</td></tr></table><img src="https://invalid.test/image" alt="Schaltbild">')
        doc = Document();doc.add_heading('Labor',level=1);doc.add_paragraph('Abgabe 21.12.2026')
        table=doc.add_table(rows=2, cols=2);table.cell(0,0).text='Messwert';table.cell(1,0).text='0,248'
        doc.save(self.course/'Versuch.docx')
        slides=Presentation();slide=slides.slides.add_slide(slides.slide_layouts[1]);slide.shapes.title.text='Physik';slide.placeholders[1].text='Amplitude A und Frequenz f';slides.save(self.course/'Vorlesung.pptx')
        book=Workbook();book.active.append(['x','f(x)']);book.active.append([2,'=A2*3']);book.save(self.course/'Messwerte.xlsx')
        original={p.name:sha256_file(p) for p in self.course.iterdir()}
        result=self.run_extract()
        self.assertEqual(result['converted'],6)
        self.assertEqual(result['failed'],0)
        self.assertEqual(original,{p.name:sha256_file(p) for p in self.course.iterdir()})
        records=self.state.data['extractions']
        self.assertEqual(len(records),6)
        for record in records.values():
            self.assertTrue(record['status'].startswith('completed'))
            for relative,digest in record['outputs'].items():
                path=self.root/'extracted'/relative
                self.assertEqual(sha256_file(path),digest)
                self.assertIn('Original: [',path.read_text())
                self.assertIn('Fundstellen:',path.read_text())
                self.assertLess(path.stat().st_size,7000)
        pdf_record=records[pdf.relative_to(self.dest).as_posix()]
        self.assertEqual(pdf_record['page_count'],1)
        self.assertTrue(pdf_record['deadlines'])
        self.assertTrue(any('Schaltbild' in w for w in pdf_record['warnings']))
        xlsx=records[(self.course/'Messwerte.xlsx').relative_to(self.dest).as_posix()]
        text=''.join((self.root/'extracted'/p).read_text() for p in xlsx['outputs'])
        self.assertIn('=A2*3',text)
        with mock.patch('document_extract.subprocess.run',side_effect=AssertionError('No worker for unchanged input')):
            again=self.run_extract()
        self.assertEqual(again['skipped'],6)

    def test_missing_corrupt_output_and_same_name_changed_content(self):
        path=self.course/'Blatt.txt';path.write_text('Vektor A = 123')
        self.assertEqual(self.run_extract()['converted'],1)
        key=path.relative_to(self.dest).as_posix()
        old=dict(self.state.data['extractions'][key])
        output=self.root/'extracted'/next(iter(old['outputs']))
        output.unlink()
        self.assertEqual(self.run_extract()['converted'],1)
        output.write_text('broken')
        self.assertEqual(self.run_extract()['converted'],1)
        stat=path.stat();path.write_text('Vektor A = 456');os.utime(path,ns=(stat.st_atime_ns,stat.st_mtime_ns))
        self.assertEqual(self.run_extract()['converted'],1)
        record=self.state.data['extractions'][key]
        self.assertNotEqual(record['sha256'],old['sha256'])
        self.assertNotEqual(set(old['outputs']),set(record['outputs']))
        self.assertTrue(output.exists()) # historical extraction retained

    def test_failed_worker_checkpoint_retry_and_new_file_progress(self):
        path=self.course/'Fehler.txt';path.write_text('old text')
        with mock.patch('document_extract.subprocess.run',side_effect=subprocess.TimeoutExpired('worker',1)):
            self.assertEqual(self.run_extract()['failed'],1)
        disk=State(self.state.path).data
        key=path.relative_to(self.dest).as_posix()
        self.assertEqual(disk['extractions'][key]['status'],'failed')
        (self.course/'Neu.txt').write_text('new content')
        result=self.run_extract();self.assertEqual(result['converted'],1);self.assertEqual(result['pending'],1)
        path.write_text('changed content')
        self.assertEqual(self.run_extract()['converted'],1)
        self.assertEqual(path.read_text(),'changed content')

    def test_ocr_only_for_scan_page_and_explicit_partial(self):
        path=self.make_pdf()
        doc=pymupdf.open(path);image=doc[0].get_pixmap().tobytes('png')
        scan=doc.new_page();scan.insert_image(scan.rect,stream=image)
        hybrid=self.course/'Hybrid.pdf';doc.save(hybrid);doc.close()
        with mock.patch.object(pymupdf.Page,'get_textpage_ocr',side_effect=RuntimeError('No local language data')) as ocr:
            sections=list(pdf_sections(hybrid,dict(DEFAULTS)))
        self.assertEqual(ocr.call_count,1)
        self.assertFalse(sections[0]['incomplete'])
        self.assertTrue(sections[1]['incomplete'])
        self.assertTrue(any('Seite 2' in w for w in sections[1]['warnings']))

    def test_exclusions_and_nested_output_rejected(self):
        for name in ('Cookies.txt','.hidden.txt','session.txt','credentials.docx'):
            (self.course/name).write_text('secret')
        for folder in ('Literatur','_Sync-Verlauf','Browser-Profil'):
            p=self.course/folder;p.mkdir();(p/'x.pdf').write_bytes(b'%PDF')
        self.make_pdf()
        self.assertEqual(len(list(discover(self.dest,['Literatur']))),1)
        self.config.write_text(json.dumps({'extraction':{'directory':str(self.dest/'extracted')}}))
        with self.assertRaises(ValueError):settings_for(self.args)

    def test_budget_defers_and_fails_resume_without_original_changes(self):
        self.config.write_text(json.dumps({'extraction': {'max_files':1,'ocr':False}}))
        (self.course/'A.txt').write_text('a');(self.course/'B.txt').write_text('b')
        first=self.run_extract();self.assertEqual(first['converted'],1);self.assertEqual(first['pending'],1)
        second=self.run_extract();self.assertEqual(second['converted'],1);self.assertEqual(second['skipped'],1)

    def test_interrupted_pdf_resumes_from_last_complete_page(self):
        import document_extract as module
        path=self.course/'LangesSkript.pdf'
        doc=pymupdf.open()
        for number in range(3):
            doc.new_page().insert_text((50,80),f'Kapitel Seite {number+1}: Vollstaendiger Originaltext fuer den Wiederanlauf.')
        doc.save(path);doc.close()
        original_sections=module.pdf_sections
        def interrupted_sections(p,options):
            yield next(original_sections(p,options))
            raise RuntimeError('Simulated worker crash after first page checkpoint')
        def crash_run(arguments,**kwargs):
            with mock.patch.object(module,'limit_worker'), mock.patch.object(module,'pdf_sections',side_effect=interrupted_sections):
                try:module.worker(arguments[-1])
                except RuntimeError:pass
            raise subprocess.CalledProcessError(1,arguments)
        with mock.patch('document_extract.subprocess.run',side_effect=crash_run):
            self.assertEqual(self.run_extract()['converted'],1)
        key=path.relative_to(self.dest).as_posix()
        first=self.state.data['extractions'][key]
        self.assertEqual(first['status'],'pending')
        self.assertEqual(first['resume_page'],1)
        self.assertEqual(self.run_extract()['converted'],1)
        final=self.state.data['extractions'][key]
        self.assertTrue(final['status'].startswith('completed'))
        self.assertEqual(final['page_count'],3)
        text=''.join((self.root/'extracted'/p).read_text() for p in final['outputs'])
        for number in range(1,4):
            self.assertEqual(text.count(f'Kapitel Seite {number}:'),1)
        self.assertEqual(final['resume_page'],0)


if __name__=='__main__':
    unittest.main(verbosity=2)

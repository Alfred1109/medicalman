import importlib.util
import io
import tempfile
import unittest
import zipfile
from pathlib import Path

from werkzeug.datastructures import FileStorage


SPEC = importlib.util.spec_from_file_location(
    'analysis_sources_under_test', Path(__file__).parents[1] / 'app/services/analysis_sources.py'
)
sources = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sources)


class AnalysisSourcesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def upload(self, name, content, user=10):
        return sources.save_upload(self.root, user, FileStorage(stream=io.BytesIO(content), filename=name))

    def test_user_isolation_and_deletion(self):
        uploaded = self.upload('规章.txt', '收入按执行科室统计。\n应核对结算时间。'.encode())
        found = sources.read_sources(self.root, 10, [uploaded['id']], '收入统计', {})
        self.assertIn('收入按执行科室统计', found['answer'])
        self.assertIn('规章.txt，第 1 行', found['citations'])
        with self.assertRaises(ValueError):
            sources.read_sources(self.root, 11, [uploaded['id']], '收入', {})
        with self.assertRaises(ValueError):
            sources.delete_upload(self.root, 11, uploaded['id'])
        sources.delete_upload(self.root, 10, uploaded['id'])
        with self.assertRaises(ValueError):
            sources.read_sources(self.root, 10, [uploaded['id']], '收入', {})

    def test_csv_statistic_and_preview(self):
        uploaded = self.upload('收入.csv', '月份,收入\n10月,100\n11月,300\n'.encode())
        result = sources.read_sources(self.root, 10, [uploaded['id']], '统计收入总和', {})
        self.assertIn('合计 400.00', result['answer'])
        self.assertEqual(result['tables'][0]['headers'], ['月份', '收入'])
        self.assertEqual(len(result['tables'][0]['rows']), 2)
        self.assertIn('收入.csv，CSV', result['citations'])

    def test_xlsx_multiple_sheets_and_formula_note(self):
        import openpyxl
        book = openpyxl.Workbook()
        book.active.title = '科室收入'
        book.active.append(['科室', '收入'])
        book.active.append(['内科', 300])
        stream = io.BytesIO()
        book.save(stream)
        uploaded = self.upload('分析.xlsx', stream.getvalue())
        result = sources.read_sources(self.root, 10, [uploaded['id']], '统计收入', {})
        self.assertIn('合计 300.00', result['answer'])
        self.assertTrue(any('公式' in warning for warning in result['warnings']))

    def test_word_and_knowledge_are_source_anchored(self):
        from docx import Document
        doc = Document()
        doc.add_paragraph('科室利润需要扣除直接成本。')
        stream = io.BytesIO()
        doc.save(stream)
        uploaded = self.upload('规则.docx', stream.getvalue())
        folder = self.root / 'knowledge'
        folder.mkdir()
        (folder / '运营制度.txt').write_text('月末结算后核对财务数据。', encoding='utf-8')
        result = sources.read_sources(self.root, 10, [uploaded['id']], '科室利润和月末结算', {'enabled': True})
        self.assertIn('科室利润', result['answer'])
        self.assertIn('月末结算', result['answer'])
        self.assertTrue(any('运营制度.txt' in x for x in result['citations']))

    def test_missing_and_invalid_sources_fail_closed(self):
        for name, content in [('空.txt', b''), ('fake.pdf', b'not a pdf'), ('fake.xlsx', b'bad')]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.upload(name, content)
        with self.assertRaises(ValueError):
            self.upload('script.js', b'alert(1)')
        with self.assertRaises(ValueError):
            sources.read_sources(self.root, 10, ['../other'], '查询', {})
        self.assertIn('未提供', sources.read_sources(self.root, 10, [], '查询', {})['answer'])

    def test_no_matching_text_is_not_fabricated(self):
        uploaded = self.upload('制度.txt', '药品费用包含实际采购成本。'.encode())
        result = sources.read_sources(self.root, 10, [uploaded['id']], '床位数量', {})
        self.assertIn('未找到', result['answer'])
        self.assertEqual([], result['citations'])

    def test_scanned_pdf_is_identified_as_needing_ocr(self):
        from PyPDF2 import PdfWriter
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        stream = io.BytesIO()
        writer.write(stream)
        uploaded = self.upload('扫描.pdf', stream.getvalue())
        result = sources.read_sources(self.root, 10, [uploaded['id']], '收入', {})
        self.assertTrue(any('OCR' in warning for warning in result['warnings']))
        self.assertIn('未找到', result['answer'])

    def test_large_or_expanded_files_are_rejected(self):
        with self.assertRaises(ValueError):
            self.upload('过大.txt', b'a' * (sources.MAX_FILE_BYTES + 1))
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('oversized.xml', 'a' * 2_000_000)
        with self.assertRaises(ValueError):
            self.upload('压缩.xlsx', stream.getvalue())

    def test_summary_does_not_add_identifier(self):
        uploaded = self.upload('数据.csv', '患者编号,金额\n001,100\n002,200'.encode())
        result = sources.read_sources(self.root, 10, [uploaded['id']], '统计金额', {})
        self.assertNotIn('患者编号：', result['answer'])
        self.assertEqual(result['tables'][0]['rows'][0][0], '001')

    def test_validate_uploads_checks_ownership_and_limit(self):
        uploaded = self.upload('规则.txt', '收入按时间统计'.encode())
        file_id = uploaded['id']
        self.assertEqual([file_id], sources.validate_uploads(self.root, 10, [file_id, file_id]))
        with self.assertRaises(ValueError):
            sources.validate_uploads(self.root, 11, [file_id])
        with self.assertRaises(ValueError):
            sources.validate_uploads(self.root, 10, [file_id] * 11)
        with self.assertRaises(ValueError):
            sources.validate_uploads(self.root, 10, [{'id': file_id}])

    def test_checkpoint_runs_before_each_extract_and_preserves_interrupt(self):
        uploaded = self.upload('规则.txt', '收入按时间统计'.encode())
        folder = self.root / 'knowledge'
        folder.mkdir()
        (folder / '制度.txt').write_text('收入按月份统计', encoding='utf-8')
        checkpoints = []

        def checkpoint():
            checkpoints.append(len(checkpoints) + 1)
            if len(checkpoints) == 2:
                raise ValueError('中断测试')

        with self.assertRaisesRegex(ValueError, '中断测试'):
            sources.read_sources(self.root, 10, [uploaded['id']], '收入', {'enabled': True}, checkpoint)
        self.assertEqual([1, 2], checkpoints)


if __name__ == '__main__':
    unittest.main()

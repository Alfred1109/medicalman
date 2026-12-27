import datetime
import importlib.util
import io
from pathlib import Path
import unittest

import openpyxl

spec = importlib.util.spec_from_file_location('intake_file', Path(__file__).resolve().parents[1] / 'app/services/intake_file.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
read_sheet = module.read_sheet


def workbook(rows, second=False):
    book = openpyxl.Workbook()
    for row in rows:
        book.active.append(row)
    if second:
        book.create_sheet()
    stream = io.BytesIO()
    book.save(stream)
    return stream.getvalue()


class IntakeFileTest(unittest.TestCase):
    def test_csv_encodings_leading_zeros_and_physical_lines(self):
        for encoding in ('utf-8-sig', 'gb18030'):
            text = '编号,名称\n\n001,"第一行\n第二行"\n002,项目\n'
            self.assertEqual(read_sheet(text.encode(encoding), 'DATA.CSV'), [
                (1, ['编号', '名称']), (3, ['001', '第一行\n第二行']), (5, ['002', '项目'])])

    def test_xlsx_dates_and_skipped_blank_rows(self):
        raw = workbook([['日期', '编号'], [], [datetime.date(2025, 1, 2), '0001']])
        self.assertEqual(read_sheet(raw, 'a.xlsx'), [(1, ['日期', '编号']), (3, ['2025-01-02', '0001'])])

    def test_xlsx_rejects_formulas_errors_and_multiple_sheets(self):
        for raw in (workbook([['h'], ['=1+1']]), workbook([['h'], ['#DIV/0!']]), workbook([['h']], True)):
            with self.assertRaises(ValueError):
                read_sheet(raw, 'a.xlsx')

    def test_limits_and_invalid_data_are_sanitized(self):
        for raw, name in ((b'x' * (module.MAX_FILE + 1), 'secret.csv'),
                          ((','.join(['x'] * 51)).encode(), 'secret.csv'),
                          (('h\n' + 'x\n' * 5001).encode(), 'secret.csv'),
                          (b'secret-not-xlsx', 'secret.xlsx'),
                          (b'"secret', 'secret.csv'),
                          (b'x', 'secret.txt')):
            with self.assertRaises(ValueError) as caught:
                read_sheet(raw, name)
            self.assertNotIn('secret', str(caught.exception))

    def test_exact_5000_data_rows(self):
        self.assertEqual(len(read_sheet(('h\n' + 'x\n' * 5000).encode(), 'x.csv')), 5001)

    def test_xlsx_column_limit(self):
        with self.assertRaises(ValueError):
            read_sheet(workbook([['x'] * 51]), 'x.xlsx')

    def test_xlsx_identifier_and_formula_error_locations(self):
        for raw in (workbook([['日期', '编号'], [], ['2026-01-02', 123]]),
                    workbook([['日期', '编号'], [], ['2026-01-02', '=123']])):
            with self.assertRaisesRegex(ValueError, '第 3 行 · 第 2 列') as error:
                read_sheet(raw, 'a.xlsx', text_headers=['编号'])
            self.assertNotIn('123', str(error.exception))


if __name__ == '__main__':
    unittest.main()

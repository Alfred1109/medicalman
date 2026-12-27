"""导入白名单来源后，用可手算的合成数据核对实际指标。"""
from contextlib import closing
from hashlib import sha256
from pathlib import Path
import sqlite3
import tempfile
import unittest

from app.services.intake import commit_batch
from app.services.intake_schema import SOURCES, parse_rows
from app.services.metrics import METRICS, query_metric


class IntakeMetricsTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = str(Path(self.directory.name) / 'business.sqlite3')
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute('CREATE TABLE users (id INTEGER PRIMARY KEY, role TEXT)')
            conn.execute("INSERT INTO users VALUES (1, 'admin')")

    def import_rows(self, source, rows):
        # 使用实际模板的表头解析，所有数据都按上传文件中的字符串处理。
        sheet = [(1, SOURCES[source].headers)]
        sheet += [(number, row) for number, row in enumerate(rows, start=2)]
        records, issues = parse_rows(source, sheet)
        self.assertEqual(issues, [], source)
        self.assertEqual(len(records), len(rows), source)
        fingerprint = sha256(repr(sheet).encode('utf-8')).hexdigest()
        batch = commit_batch(self.path, source, 1, fingerprint, records, None)
        self.assertIsInstance(batch, int)
        return batch

    def test_all_sources_create_missing_tables_and_feed_all_metrics(self):
        datasets = {
            'revenue': [
                ['收入1', '2026-10-01', '内科', '门诊', '120'],
                ['退款1', '2026-10-02', '内科', '门诊', '-20'],
            ],
            'finance_summary': [
                ['财务1', '2026-10-01', '收入', '1000'],
                ['财务2', '2026-10-02', '收入', '-100'],
                ['财务3', '2026-10-03', '支出', '250'],
            ],
            'visits': [
                ['就诊1', '2026-10-01', '内科', '普通门诊', '甲'],
                ['就诊2', '2026-10-02', '内科', '专家门诊', '甲'],
                ['就诊3', '2026-10-03', '外科', '急诊', '乙'],
                ['就诊4', '2026-10-04', '外科', '门诊', '丙'],
            ],
            'admissions': [
                ['入院1', '2026-10-01', '内科', '甲', '2'],
                ['入院2', '2026-10-02', '外科', '乙', '8'],
            ],
            'surgeries': [
                ['手术1', '2026-10-01', '内科', '甲', '医生甲', '手术甲'],
                ['手术2', '2026-10-02', '外科', '乙', '医生乙', '手术乙'],
            ],
            'drg_records': [
                ['病组1', '2026-10-01', '内科', '组甲', '100', '1'],
                ['病组2', '2026-10-02', '外科', '组乙', '300', '3'],
            ],
            '门诊量': [
                ['工作量1', '2026-10-01', '内科', '', '4'],
                ['工作量2', '2026-10-02', '内科', '', '6'],
                ['工作量3', '2026-10-03', '外科', '普通', '45'],
            ],
            '目标值': [
                ['目标1', '2026', '10', '内科', '', '10'],
                ['目标2', '2026', '10', '外科', '普通', '90'],
            ],
        }
        self.assertEqual(set(datasets), set(SOURCES))
        for source, rows in datasets.items():
            with self.subTest(source=source):
                self.import_rows(source, rows)

        # 甲有两次门诊，乙只去急诊，丙去门诊。收入及财务退款为负值。
        expected = {
            'visits': 4,
            'outpatient': 3,
            'patients': 3,
            'outpatient_patients': 2,
            'revenue': 100,
            'admissions': 2,
            'surgeries': 2,
            'los': 5,
            'expenses': 250,
            'profit': 650,
            'drg_cases': 2,
            'drg_cost': 400,
            'cmi': 2,
            # 按实际人次与目标合计相除，并非平均 100% 和 50%。
            'performance': 55,
        }
        self.assertEqual(set(expected), set(METRICS))
        with closing(sqlite3.connect(self.path)) as conn:
            for source in SOURCES:
                with self.subTest(created_table=source):
                    self.assertTrue(conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (source,)
                    ).fetchone())
            for metric, value in expected.items():
                with self.subTest(metric=metric):
                    result = query_metric(conn, metric, '2026-10-01', '2026-10-31', grain='total')
                    self.assertAlmostEqual(result['total'], value)
                    self.assertFalse(result.get('incomplete', False))

            performance = query_metric(conn, 'performance', '2026-10-01', '2026-10-31', grain='total')
            self.assertEqual((performance['actual'], performance['target']), (55, 100))
            self.assertEqual(
                {(item['department'], item['specialty'], item['actual'], item['target'])
                 for item in performance['matched_details']},
                {('内科', None, 10, 10), ('外科', '普通', 45, 90)},
            )


if __name__ == '__main__':
    unittest.main()

"""指标核查的隔离样本，所有查询均使用内存数据库。"""
import json
import sqlite3
import unittest

from app.services.metric_quality import inspect_metric
from app.services.metrics import METRICS, MetricError


class MetricQualityTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.addCleanup(self.conn.close)
        self.conn.executescript('''
            CREATE TABLE visits (visit_date TEXT, department TEXT, patient_id TEXT, visit_type TEXT);
            CREATE TABLE revenue (date TEXT, department TEXT, amount REAL);
            CREATE TABLE admissions (admission_date TEXT, department TEXT, length_of_stay REAL);
            CREATE TABLE surgeries (surgery_date TEXT, department TEXT);
            CREATE TABLE drg_records (record_date TEXT, department TEXT, weight_score REAL, total_cost REAL);
            CREATE TABLE finance_summary (date TEXT, type TEXT, amount REAL);
            CREATE TABLE 门诊量 (日期 TEXT, 科室 TEXT, 专科 TEXT, 数量 REAL);
            CREATE TABLE 目标值 (年 TEXT, 月 TEXT, 科室 TEXT, 专科 TEXT, 目标值 REAL);
            INSERT INTO visits VALUES ('2026-01-10', '内科', 'private-patient-id', '门诊');
            INSERT INTO visits VALUES ('2026-03-10', '外科', 'patient-2', '门诊');
            INSERT INTO revenue VALUES ('2026-01-10', '内科', 100),
                ('2026-03-10', '外科', 0), ('2026-04-10', '外科', 300);
            INSERT INTO admissions VALUES ('2026-01-10', '内科', 2);
            INSERT INTO surgeries VALUES ('2026-01-10', '内科');
            INSERT INTO drg_records VALUES ('2026-01-10', '内科', 1.2, 250);
            INSERT INTO finance_summary VALUES ('2026-01-10', 'income', 200),
                ('2026-01-10', 'expense', 30);
            INSERT INTO 门诊量 VALUES ('2026-01-10', '内科', '普通', 10);
            INSERT INTO 目标值 VALUES ('2026', '01', '内科', '普通', 20);
        ''')

    def inspect(self, metric, start='2026-01-01', end='2026-03-31', today='2026-12-26'):
        return inspect_metric(self.conn, metric, start, end, today)

    def test_all_catalog_metrics_use_service_without_raw_data(self):
        for key in METRICS:
            with self.subTest(metric=key):
                result = self.inspect(key, end='2026-01-31')
                self.assertIn(result['state'], {'observed', 'attention'})
                self.assertIsNotNone(result['total'])
                self.assertEqual(result['expected_months'], 1)
                self.assertEqual(result['observed_months'], 1)
                self.assertNotIn('private-patient-id', json.dumps(result, ensure_ascii=False))
                self.assertNotIn('scope_members', result)

    def test_missing_month_zero_and_scope_are_distinct(self):
        result = self.inspect('revenue')
        self.assertEqual(result['total'], 100)
        self.assertEqual(result['state'], 'attention')
        self.assertEqual([(x['period'], x['value'], x['state']) for x in result['months']],
                         [('2026-01', 100, 'observed'), ('2026-02', None, 'empty'),
                          ('2026-03', 0, 'observed')])
        self.assertEqual((result['observed_months'], result['expected_months']), (2, 3))
        self.assertEqual(result['latest_date'], '2026-04-10')
        self.assertEqual(result['range_latest_date'], '2026-03-10')
        checks = {item['label']: item for item in result['checks']}
        self.assertEqual(checks['科室覆盖']['state'], 'attention')
        self.assertIn('不能据此推断', checks['科室覆盖']['detail'])
        self.assertEqual(checks['重复检查']['state'], 'unknown')
        self.assertEqual(checks['数据时效']['state'], 'unknown')

    def test_source_without_dept_does_not_claim_coverage_was_checked(self):
        result = self.inspect('expenses', end='2026-01-31')
        coverage = next(item for item in result['checks'] if item['label'] == '科室覆盖')
        self.assertEqual(coverage['state'], 'unknown')

    def test_unidentified_departments_are_not_evidence_of_stable_scope(self):
        for value in (None, '   '):
            self.conn.execute('UPDATE revenue SET department=?', (value,))
            result = self.inspect('revenue', start='2026-03-01', end='2026-04-30')
            self.assertEqual(result['state'], 'attention')
            self.assertIn('无法比较科室覆盖', str(result['checks']))
            self.assertNotIn('未见变化', str(result))

    def test_only_undated_records_differ_from_an_empty_table(self):
        self.conn.execute("UPDATE admissions SET admission_date='2026-02-30'")
        result = self.inspect('admissions')
        self.assertEqual(result['state'], 'attention')
        self.assertIsNone(result['latest_date'])
        self.assertIn('日期无效', str(result['warnings']))
        self.conn.execute('DELETE FROM admissions')
        self.assertEqual(self.inspect('admissions')['state'], 'empty')

    def test_invalid_dates_and_null_average_are_disclosed(self):
        self.conn.execute("INSERT INTO admissions VALUES ('bad-date', '内科', 3)")
        result = self.inspect('los', end='2026-01-31')
        self.assertEqual(result['state'], 'attention')
        self.assertIn('日期无效', str(result['warnings']))
        self.conn.execute('UPDATE admissions SET length_of_stay = NULL')
        empty = self.inspect('los', end='2026-01-31')
        self.assertEqual(empty['state'], 'attention')
        self.assertIsNone(empty['months'][0]['value'])
        self.assertEqual(empty['months'][0]['state'], 'attention')
        self.assertEqual(empty['months'][0]['records'], 1)
        self.assertIn('有记录但无可用数值', str(empty['checks']))

    def test_amount_anomaly_cannot_be_returned_as_a_valid_total(self):
        self.conn.execute("INSERT INTO revenue VALUES ('2026-02-10', '内科', 'bad')")
        result = self.inspect('revenue')
        self.assertEqual(result['state'], 'unavailable')
        self.assertIsNone(result['total'])
        self.assertIn('无效数值', str(result['warnings']))
        self.assertEqual([month['state'] for month in result['months']],
                         ['observed', 'unavailable', 'observed'])
        self.assertIsNone(result['months'][1]['records'])

    def test_profit_missing_expense_is_located_without_fabricating_zero(self):
        self.conn.execute("INSERT INTO finance_summary VALUES ('2026-02-10', 'income', 200)")
        result = self.inspect('profit', end='2026-02-28')
        self.assertEqual(result['state'], 'unavailable')
        self.assertIsNone(result['total'])
        self.assertEqual(result['months'][0]['value'], 170)
        self.assertEqual(result['months'][1]['state'], 'unavailable')
        self.assertIsNone(result['months'][1]['value'])

    def test_performance_target_duplicate_is_detected(self):
        self.conn.execute("INSERT INTO 目标值 VALUES ('2026','01','内科','普通', 20)")
        result = self.inspect('performance', end='2026-01-31')
        check = next(item for item in result['checks'] if item['label'] == '重复检查')
        self.assertEqual(result['state'], 'unavailable')
        self.assertEqual(check['state'], 'attention')
        self.assertIn('重复目标', check['detail'])

    def test_performance_requires_completed_whole_months(self):
        for start, end in [('2026-01-02', '2026-01-31'), ('2026-01-01', '2026-01-15'),
                           ('2026-12-01', '2026-12-31')]:
            with self.subTest(start=start, end=end):
                result = self.inspect('performance', start, end)
                self.assertEqual(result['state'], 'unavailable')
                self.assertIn('完整且已结束', str(result['warnings']))
        result = self.inspect('revenue', start='2026-12-01', end='2026-12-26')
        self.assertTrue(any(item['label'] == '期间状态' for item in result['checks']))

    def test_duplicate_candidate_checks_business_ids_without_exposing_them(self):
        self.conn.execute('ALTER TABLE visits ADD COLUMN visit_id TEXT')
        self.conn.execute("UPDATE visits SET visit_id='secret-duplicate' WHERE visit_date='2026-01-10'")
        self.conn.execute("INSERT INTO visits VALUES ('2026-01-11','内科','patient-3','门诊','secret-duplicate')")
        self.conn.execute("INSERT INTO visits VALUES ('2026-01-12','内科','patient-4','门诊',NULL)")
        self.conn.execute("INSERT INTO visits VALUES ('2026-01-13','内科','patient-5','急诊','secret-duplicate')")
        result = self.inspect('outpatient', end='2026-01-31')
        check = next(item for item in result['checks'] if item['label'] == '重复检查')
        self.assertEqual(check['state'], 'attention')
        self.assertIn('1 组业务标识', check['detail'])
        self.assertIn('1 条记录未提供标识', check['detail'])
        self.assertNotIn('secret-duplicate', json.dumps(result, ensure_ascii=False))
        self.assertNotIn('patient-3', json.dumps(result, ensure_ascii=False))
        self.assertEqual(result['total'], 3)

    def test_single_month_scope_has_no_unsupported_comparison(self):
        result = self.inspect('revenue', end='2026-01-31')
        check = next(item for item in result['checks'] if item['label'] == '科室覆盖')
        self.assertIn('少于两个月', check['detail'])
        self.assertNotIn('未见变化', check['detail'])
        empty = self.inspect('revenue', start='2025-01-01', end='2025-01-31')
        check = next(item for item in empty['checks'] if item['label'] == '科室覆盖')
        self.assertEqual(empty['state'], 'empty')
        self.assertNotIn('未见变化', check['detail'])

    def test_unique_candidate_check_with_missing_identifier_is_unknown(self):
        self.conn.execute('ALTER TABLE revenue ADD COLUMN revenue_id TEXT')
        self.conn.execute("UPDATE revenue SET revenue_id='A' WHERE date='2026-01-10'")
        self.conn.execute("INSERT INTO revenue VALUES ('2026-01-11','内科', 1, NULL)")
        result = self.inspect('revenue', end='2026-01-31')
        check = next(item for item in result['checks'] if item['label'] == '重复检查')
        self.assertEqual(check['state'], 'unknown')
        self.assertIn('1 条记录未提供标识', check['detail'])

    def test_missing_table_and_bad_dates_are_not_claimed_as_zero(self):
        self.conn.execute('DROP TABLE revenue')
        result = self.inspect('revenue')
        self.assertEqual(result['state'], 'unavailable')
        self.assertIsNone(result['total'])
        self.assertIn('不存在', str(result['warnings']))
        with self.assertRaises(MetricError):
            self.inspect('revenue', '2026-02-30', '2026-03-31')

    def test_inspection_is_read_only(self):
        self.conn.execute('PRAGMA query_only=ON')
        result = self.inspect('revenue')
        self.assertEqual(result['total'], 100)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM revenue').fetchone()[0], 3)


if __name__ == '__main__':
    unittest.main()

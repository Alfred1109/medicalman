"""以独立、可手算的合成数据库检查指标口径。"""
import importlib.util
from pathlib import Path
import sqlite3
import unittest


spec = importlib.util.spec_from_file_location("medical_metrics", Path(__file__).resolve().parents[1] / "app/services/metrics.py")
metrics = importlib.util.module_from_spec(spec)
spec.loader.exec_module(metrics)


class MetricsTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.executescript("""
            CREATE TABLE visits (visit_date TEXT, department TEXT, patient_id TEXT);
            CREATE TABLE revenue (date TEXT, department TEXT, amount REAL);
            CREATE TABLE admissions (admission_date TEXT, department TEXT, length_of_stay REAL);
            CREATE TABLE surgeries (surgery_date TEXT, department TEXT);
            CREATE TABLE finance_summary (date TEXT, type TEXT, amount REAL);
            INSERT INTO visits VALUES
                ('2025-12-01','儿科','old'),
                ('2026-10-03','内科','a'), ('2026-10-03','内科','b'), ('2026-10-03','内科','a'),
                ('2026-10-03','外科','c'), ('2026-10-03','外科','d'),
                ('2026-11-03','内科','a'), ('2026-11-03','外科','e'),
                ('2026-12-03','内科','f'), ('2026-12-03','外科','g'),
                ('2026-12-03','儿科','x');
            INSERT INTO revenue VALUES ('2026-10-02','内科',100),('2026-10-02','内科',200),
                ('2026-11-02','内科',600),('2026-11-05','儿科',700),('2025-10-01','内科',2000);
            INSERT INTO admissions VALUES ('2026-10-02','内科',2),('2026-10-03','内科',8),
                ('2026-11-04','内科',NULL),('2026-11-05','内科',5);
            INSERT INTO surgeries VALUES ('2026-10-30','内科'),('2026-11-30','外科');
            INSERT INTO finance_summary VALUES ('2026-10-01','income',1000),('2026-10-01','expense',600),
                ('2026-11-01','income',1200),('2026-11-01','expense',900);
        """)
        self.db.execute("ALTER TABLE visits ADD COLUMN visit_type TEXT DEFAULT '普通门诊'")
        self.db.executescript("""
            CREATE TABLE drg_records (record_date TEXT, department TEXT, weight_score REAL, total_cost REAL);
            INSERT INTO drg_records VALUES ('2026-10-10','内科',1.0,100),('2026-10-11','内科',3.0,200),
                ('2026-11-10','外科',NULL,500);
            CREATE TABLE 门诊量 (日期 TEXT, 科室 TEXT, 专科 TEXT, 数量 REAL);
            CREATE TABLE 目标值 (年 TEXT, 月 TEXT, 科室 TEXT, 专科 TEXT, 目标值 REAL);
            INSERT INTO 门诊量 VALUES ('2026-10-01','内科','普通',1),('2026-10-02','内科','普通',0),
                ('2026-10-01','外科','普通',0),('2026-11-01','内科','普通',20);
            INSERT INTO 目标值 VALUES ('2026','10','内科','普通',1),('2026','10','外科','普通',99),
                ('2026','11','内科','普通',40);
        """)

    def tearDown(self):
        self.db.close()

    def query(self, metric, start="2026-10-01", end="2026-12-31", **kwargs):
        return metrics.query_metric(self.db, metric, start, end, **kwargs)

    def test_two_department_three_month_comparison(self):
        result = self.query('visits', departments=['内科', '外科'], by_department=True)
        actual = {(row['period'], row['department']): row['value'] for row in result['rows']}
        self.assertEqual(actual, {('2026-10', '内科'): 3, ('2026-10', '外科'): 2,
                                  ('2026-11', '内科'): 1, ('2026-11', '外科'): 1,
                                  ('2026-12', '内科'): 1, ('2026-12', '外科'): 1})
        self.assertEqual(result['total'], 9)
        self.assertEqual(result['reconciliation']['status'], 'passed')
        self.assertEqual(result['record_count'], sum(row['value'] for row in result['rows']))
        self.assertEqual(result['unit'], '人次')
        self.assertIn('所有就诊类型', result['definition'])

    def test_revenue_is_amount_and_changes_when_counts_do_not(self):
        result = self.query('revenue', departments=['内科'])
        self.assertEqual([row['value'] for row in result['rows']], [300, 600])
        self.assertEqual(result['total'], 900)
        self.assertTrue(any('无记录' in warning for warning in result['warnings']))
        self.db.execute("UPDATE revenue SET amount=150 WHERE date='2026-11-02'")
        second = self.query('revenue', departments=['内科'])
        self.assertEqual([row['value'] for row in second['rows']], [300, 150])
        self.assertEqual([row['records'] for row in result['rows']], [row['records'] for row in second['rows']])

    def test_no_records_is_unknown_not_zero(self):
        result = self.query('revenue', departments=['无此科室'])
        self.assertIsNone(result['total'])
        self.assertEqual(result['rows'], [])
        self.assertEqual(result['reconciliation']['status'], 'not_applicable')
        self.assertIn('无记录', result['warnings'][0])

    def test_dashboard_total_grouping_and_daily_series(self):
        group = self.query('visits', grain='total', by_department=True)
        self.assertEqual({r['department']: r['value'] for r in group['rows']},
                         {'内科': 5, '外科': 4, '儿科': 1})
        self.assertEqual(group['total'], 10)
        day = self.query('visits', grain='day', end='2026-10-03')
        self.assertEqual([(r['period'], r['value']) for r in day['rows']], [('2026-10-03', 5)])
        self.assertTrue(any('2 个统计周期无记录' in w for w in day['warnings']))

    def test_unique_patients_and_missing_identifiers(self):
        self.db.execute("INSERT INTO visits (visit_date, department, patient_id) VALUES ('2026-10-03','内科',NULL)")
        result = self.query('patients', departments=['内科'])
        self.assertEqual([row['value'] for row in result['rows']], [2, 1, 1])
        self.assertEqual(result['total'], 3)
        self.assertEqual(result['reconciliation']['status'], 'not_applicable')
        self.assertTrue(any('缺少患者标识' in w for w in result['warnings']))
        self.db.execute("INSERT INTO visits (visit_date, department, patient_id) VALUES ('2026-10-03','空值科',NULL)")
        no_ids = self.query('patients', departments=['空值科'])
        self.assertIsNone(no_ids['total'])
        self.assertIsNone(no_ids['rows'][0]['value'])

    def test_los_uses_weighted_average_and_discloses_null(self):
        result = self.query('los')
        self.assertEqual([row['value'] for row in result['rows']], [5, 5])
        self.assertEqual(result['total'], 5)
        self.assertTrue(any('缺少住院日' in w for w in result['warnings']))
        self.assertIn('入院日期', result['definition'])

    def test_profit_checks_each_period_and_does_not_mix_revenue_sources(self):
        result = self.query('profit', end='2026-11-30')
        self.assertEqual([row['value'] for row in result['rows']], [400, 300])
        self.assertEqual(result['total'], 700)
        self.assertEqual(result['source'], 'finance_summary')
        self.assertIn('不等同于核定利润', result['definition'])
        with self.assertRaises(metrics.MetricError):
            self.query('profit', departments=['内科'])
        self.db.execute("DELETE FROM finance_summary WHERE date='2026-11-01' AND type='expense'")
        with self.assertRaises(metrics.MetricError):
            self.query('profit', end='2026-11-30')

    def test_drg_summary_discloses_weight_coverage_and_unverified_unit(self):
        cases = self.query('drg_cases')
        cost = self.query('drg_cost')
        cmi = self.query('cmi')
        self.assertEqual(cases['total'], 3)
        self.assertEqual(cost['total'], 800)
        self.assertEqual(cost['unit'], '数据源原单位')
        self.assertTrue(any('未确认' in w for w in cost['warnings']))
        self.assertEqual(cmi['total'], 2)
        self.assertEqual([r['value'] for r in cmi['rows']], [2, None])
        self.assertTrue(any('1 条 DRG 记录缺少权重' in w for w in cmi['warnings']))
        self.db.execute("UPDATE drg_records SET total_cost=NULL WHERE department='内科'")
        with self.assertRaises(metrics.MetricError):
            self.query('drg_cost')

    def test_performance_weighted_and_matched_without_duplicate_denominator(self):
        result = self.query('performance', end='2026-11-30', by_department=True)
        self.assertEqual(result['actual'], 21)
        self.assertEqual(result['target'], 140)
        self.assertEqual(result['total'], 15)
        october = self.query('performance', end='2026-10-31')
        self.assertEqual(october['total'], 1)
        self.assertEqual(len(october['matched_details']), 2)
        self.assertEqual({(r['department'], r['specialty'], r['actual'], r['target']) for r in october['matched_details']},
                         {('内科', '普通', 1, 1), ('外科', '普通', 0, 99)})
        self.assertTrue(any('不能与 visits' in w for w in result['warnings']))

    def test_performance_rejects_ambiguous_data_and_incomplete_months(self):
        with self.assertRaises(metrics.MetricError):
            self.query('performance', start='2026-10-02', end='2026-10-31')
        with self.assertRaises(metrics.MetricError):
            self.query('performance', end='2026-10-31', grain='day')
        self.db.execute("INSERT INTO 目标值 VALUES ('2026','10','内科','普通',1)")
        with self.assertRaises(metrics.MetricError):
            self.query('performance', end='2026-10-31')
        self.db.execute("DELETE FROM 目标值 WHERE rowid = (SELECT max(rowid) FROM 目标值)")
        self.db.execute("DELETE FROM 门诊量 WHERE 科室='外科'")
        with self.assertRaises(metrics.MetricError):
            self.query('performance', end='2026-10-31')

    def test_outpatient_explicit_types_and_unknown_do_not_include_emergency(self):
        self.db.execute("INSERT INTO visits VALUES ('2026-10-03','内科','emergency','急诊')")
        self.db.execute("INSERT INTO visits VALUES ('2026-10-03','内科','unknown','复诊')")
        visits = self.query('visits', departments=['内科'])
        outpatient = self.query('outpatient', departments=['内科'])
        persons = self.query('outpatient_patients', departments=['内科'])
        self.assertEqual(visits['total'], 7)
        self.assertEqual(outpatient['total'], 5)
        self.assertEqual(persons['total'], 3)
        self.assertTrue(any('1 条就诊类型' in warning for warning in outpatient['warnings']))
        self.assertIn('口径待医院确认', outpatient['definition'])

    def test_missing_table_bad_input_and_invalid_values_fail(self):
        with self.assertRaises(metrics.MetricError):
            self.query('unknown')
        with self.assertRaises(metrics.MetricError):
            self.query('visits', start='2026-99-01')
        with self.assertRaises(metrics.MetricError):
            self.query('visits', start='2026-12-31', end='2026-10-01')
        with self.assertRaises(metrics.MetricError):
            self.query('visits', grain='month); DROP TABLE visits; --')
        self.db.execute("INSERT INTO revenue VALUES ('2026-10-02','内科',NULL)")
        with self.assertRaises(metrics.MetricError):
            self.query('revenue')
        self.db.execute("INSERT INTO admissions VALUES ('2026-10-02','内科',-1)")
        with self.assertRaises(metrics.MetricError):
            self.query('los')
        self.db.execute('DROP TABLE surgeries')
        with self.assertRaises(metrics.MetricError):
            self.query('surgeries')
        self.assertIsNotNone(self.db.execute('SELECT count(*) FROM visits').fetchone())

    def test_missing_month_per_department_is_not_filled(self):
        self.db.execute("DELETE FROM visits WHERE visit_date LIKE '2026-11%' AND department='外科'")
        result = self.query('visits', departments=['内科', '外科'], by_department=True)
        self.assertEqual(len(result['rows']), 5)
        self.assertTrue(any('外科' in warning and '无记录' in warning for warning in result['warnings']))

    def test_invalid_dates_are_disclosed_without_guessing_their_period(self):
        self.db.execute("INSERT INTO visits VALUES ('2026/10/16','内科','bad-1','普通门诊')")
        self.db.execute("INSERT INTO visits VALUES ('2026-02-30','内科','bad-2','普通门诊')")
        self.db.execute("INSERT INTO visits VALUES (NULL,'外科','bad-3','普通门诊')")
        result = self.query('outpatient', end='2026-10-31', departments=['内科'], grain='total')
        self.assertEqual(result['total'], 3)
        self.assertTrue(any('2 条日期无效记录' in w and '无法按期间归属' in w and '无记录' in w for w in result['warnings']))
        self.assertEqual(result['reconciliation']['status'], 'partial')
        result = self.query('outpatient', end='2026-10-31', departments=['外科'], grain='total')
        self.assertTrue(any('1 条日期无效记录' in w for w in result['warnings']))

    def test_total_metric_warns_about_missing_intermediate_months(self):
        self.db.execute("INSERT INTO revenue VALUES ('2026-12-10','内科',800)")
        self.db.execute("DELETE FROM revenue WHERE date='2026-11-02'")
        result = self.query('revenue', departments=['内科'], grain='total')
        self.assertEqual(result['total'], 1100)
        self.assertTrue(any('1 个月无记录' in w for w in result['warnings']))
        by_department = self.query('revenue', departments=['内科'], by_department=True, grain='total')
        self.assertTrue(any('内科的1 个月无记录' in w for w in by_department['warnings']))

    def test_monthly_coverage_uses_usable_measurements_not_just_row_counts(self):
        result = self.query('cmi', end='2026-11-30', grain='year')
        self.assertEqual(result['total'], 2)
        self.assertTrue(result['incomplete'])
        self.assertTrue(result['rows'][0]['incomplete'])
        self.assertIn('2026-11', str(result['warnings']))
        self.db.execute("UPDATE drg_records SET weight_score=0 WHERE department='外科'")
        result = self.query('cmi', end='2026-11-30', grain='year')
        self.assertFalse(result.get('incomplete'))
        self.assertAlmostEqual(result['total'], 4 / 3)

    def test_scope_check_is_optional_and_finance_does_not_require_departments(self):
        self.assertNotIn('scope_members', self.query('revenue'))
        self.assertNotIn('scope_members', self.query('profit', end='2026-11-30', check_scope=True))
        observed = self.query('revenue', end='2026-11-30', check_scope=True)
        self.assertTrue(metrics.scope_changed(observed))
        self.db.execute('CREATE TABLE revenue_backup AS SELECT date, amount FROM revenue')
        self.db.execute('DROP TABLE revenue')
        self.db.execute('ALTER TABLE revenue_backup RENAME TO revenue')
        summary = self.query('revenue', end='2026-11-30', check_scope=True)
        self.assertEqual(summary['total'], 1600)
        self.assertNotIn('scope_members', summary)

    def test_performance_discloses_unknown_actual_and_target_periods(self):
        self.db.execute("INSERT INTO 门诊量 VALUES ('2026/10/03','内科','普通',4)")
        self.db.execute("INSERT INTO 目标值 VALUES ('2026','bad','内科','普通',5)")
        result = self.query('performance', end='2026-10-31', departments=['内科'])
        self.assertEqual(result['total'], 100)
        self.assertTrue(any('1 条实际量日期和 1 条目标年月无效' in w and '无记录' in w for w in result['warnings']))
        self.assertEqual(result['reconciliation']['status'], 'partial')

    def test_monthly_department_change_is_not_hidden_by_yearly_union(self):
        for key in ('revenue', 'performance'):
            for grain, name in [('total', '合计'), ('year', '2026')]:
                result = self.query(key, end='2026-11-30', grain=grain, check_scope=True)
                self.assertEqual(result['scope_varies'], [name])
                self.assertTrue(metrics.scope_changed(result))
        self.db.execute("INSERT INTO revenue VALUES ('2026-10-10','儿科',0)")
        self.assertFalse(metrics.scope_changed(self.query('revenue', end='2026-11-30', grain='year', check_scope=True)))


if __name__ == '__main__':
    unittest.main()

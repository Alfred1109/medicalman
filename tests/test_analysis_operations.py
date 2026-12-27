"""专业操作基于隔离内存库复核，验证范围、数值、缺失和追问。"""
from datetime import date
import sqlite3
import unittest

from app.services.analysis_operations import operation_plan, quality_observation, run_operation
from app.services.metrics import MetricError


class OperationTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.addCleanup(self.conn.close)
        self.conn.executescript("""
            CREATE TABLE revenue (date TEXT, department TEXT, amount REAL);
            CREATE TABLE visits (visit_date TEXT, department TEXT, patient_id TEXT, visit_type TEXT);
            INSERT INTO revenue VALUES
                ('2026-11-01','内科',400),('2026-11-01','外科',200),
                ('2026-11-01','妇科',200),('2026-10-01','内科',100),
                ('2026-10-01','外科',300),('2026-10-01','妇科',200);
            INSERT INTO visits VALUES ('2026-11-01','内科','secret-id','普通门诊'),
                ('2026-11-01','外科','other-id','普通门诊');
        """)
        self.today = date(2026, 12, 26)
        self.departments = ['内科', '外科', '妇科']

    def plan(self, text, previous=None):
        return operation_plan(text, self.today, previous, self.departments)

    def run_plan(self, plan):
        answer = dict(values={}, missing=[], lines=[], tables=[], charts=[], warnings=[], citations=[])
        run_operation(self.conn, plan, answer, lambda _: None, self.today)
        return answer

    def test_catalog_and_definition_without_dates(self):
        result = self.run_plan(self.plan('有哪些指标'))
        self.assertGreater(result['values']['metric_catalog_count'], 5)
        self.assertIn('门诊人次', str(result['tables']))
        result = self.run_plan(self.plan('门诊量的统计口径'))
        self.assertIn('visits', str(result['tables']))
        self.assertEqual(result['values']['metric_definition'], 'outpatient')

    def test_rank_top_tie_and_followup(self):
        plan = self.plan('2026年11月科室收入排名前2名')
        self.assertFalse(plan['clarification'])
        result = self.run_plan(plan)
        self.assertEqual(result['tables'][0]['rows'], [[1, '内科', 400], [2, '外科', 200], [2, '妇科', 200]])
        self.assertIn('并列', str(result['warnings']))
        follow = self.plan('那2026年10月呢', plan)
        self.assertFalse(follow['clarification'])
        self.assertEqual(follow['operation']['kind'], 'rank')
        self.assertEqual(follow['start'], '2026-10-01')
        self.assertEqual(self.run_plan(follow)['tables'][0]['rows'], [[1, '外科', 300], [2, '妇科', 200]])

    def test_rank_bottom_selected_and_restrictions(self):
        plan = self.plan('2026年11月内科和外科收入后1名')
        self.assertFalse(plan['clarification'])
        result = self.run_plan(plan)
        self.assertEqual(result['tables'][0]['rows'], [[1, '外科', 200]])
        self.assertTrue(self.plan('2026年11月只查全院收入排名前3名')['clarification'])
        self.assertTrue(self.plan('2026年11月女性科室收入排名前3名')['clarification'])
        self.assertTrue(self.plan('2026年11月收入同比变化排名前3名')['clarification'])
        self.assertTrue(self.plan('2026年11月收入前200名')['clarification'])
        self.assertTrue(self.plan('2026年11月呼吸内科收入排名前3名')['clarification'])

    def test_rank_missing_does_not_treat_missing_as_zero(self):
        self.conn.execute("DELETE FROM revenue WHERE date >= '2026-11-01' AND department='外科'")
        plan = self.plan('2026年11月内科和外科收入前2名')
        result = self.run_plan(plan)
        self.assertTrue(result['missing'])
        self.assertFalse(result['values'])
        self.assertIn('缺失', str(result['warnings']))
        self.conn.execute("INSERT INTO revenue VALUES ('2026-11-05',NULL,200)")
        plan = self.plan('2026年11月科室收入排名前2名')
        self.assertTrue(self.run_plan(plan)['missing'])

    def test_share_discloses_numerator_and_denominator(self):
        plan = self.plan('2026年11月内科收入占全院收入的比例是多少')
        self.assertFalse(plan['clarification'])
        result = self.run_plan(plan)
        self.assertEqual(result['values']['share_revenue'], 50)
        self.assertEqual(result['tables'][0]['rows'], [['内科', 400, 800, 50]])
        self.assertIn('内科', result['citations'][0])
        self.assertIn('全院', result['citations'][1])
        self.assertIn('口径 v', result['citations'][1])
        follow = self.plan('那2026年10月呢', plan)
        self.assertFalse(follow['clarification'])
        self.assertEqual(follow['departments'], ['内科'])
        self.assertAlmostEqual(self.run_plan(follow)['values']['share_revenue'], 100/600*100)

    def test_share_rejects_different_denominator_scope_or_metric(self):
        for text in [
            '2026年11月内科收入占全院门诊量的比例是多少',
            '2026年11月内科收入占全院门诊收入的比例是多少',
            '2026年11月内科患者数占全院患者数的比例是多少',
            '2026年11月内科和外科收入占全院收入的比例是多少',
            '2026年11月收入占全院收入的比例是多少',
            '2026年11月女性内科收入占全院收入的比例是多少',
        ]:
            with self.subTest(text=text):
                self.assertTrue(self.plan(text)['clarification'])

    def test_share_zero_and_missing_never_become_a_percentage(self):
        self.conn.execute('UPDATE revenue SET amount=0')
        plan = self.plan('2026年11月内科收入占全院收入的比例是多少')
        result = self.run_plan(plan)
        self.assertTrue(result['missing'])
        self.assertNotIn('share_revenue', result['values'])
        self.assertNotIn('占全院的', str(result['lines']))
        self.conn.execute("DELETE FROM revenue WHERE department='内科'")
        result = self.run_plan(plan)
        self.assertTrue(result['missing'])

    def test_quality_and_scope_guard(self):
        plan = self.plan('检查2026年11月收入数据质量')
        self.assertFalse(plan['clarification'])
        result = self.run_plan(plan)
        self.assertIn(result['values']['quality_revenue'], ('attention', 'observed'))
        self.assertIn('覆盖', str(result['tables']))
        self.assertNotIn('secret-id', str(result))
        restricted = self.plan('检查2026年11月内科收入数据质量')
        self.assertTrue(restricted['clarification'])
        answer = dict(values={}, missing=[], lines=[], tables=[], charts=[], warnings=[], citations=[])
        with self.assertRaises(MetricError):
            quality_observation(self.conn, restricted, 'revenue', answer, self.today)

    def test_unrelated_queries_are_not_captured(self):
        for text in ['2026年11月收入', '2026年11月科室收入排名',
                     '为什么2026年11月收入下降', '2026年11月内科收入是多少']:
            with self.subTest(text=text):
                self.assertIsNone(self.plan(text))
        rank = self.plan('2026年11月科室收入前2名')
        self.assertIsNone(self.plan('2026年10月内科收入是多少', rank))


if __name__ == '__main__':
    unittest.main()

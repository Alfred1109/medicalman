"""下降额排名的口径与两期数据完整性。"""
from datetime import date
import sqlite3
import unittest

from app.services.analysis_operations import operation_plan, run_operation
from app.services.metrics import MetricError


class ChangeRankTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.addCleanup(self.conn.close)
        self.conn.executescript("""
            CREATE TABLE revenue (date TEXT, department TEXT, amount REAL);
            CREATE TABLE visits (visit_date TEXT, department TEXT, patient_id TEXT, visit_type TEXT);
            INSERT INTO revenue VALUES
                ('2026-10-01','内科',500), ('2026-10-01','外科',300), ('2026-10-01','妇科',300),
                ('2026-11-01','内科',300), ('2026-11-01','外科',200), ('2026-11-01','妇科',200),
                ('2025-11-01','内科',400), ('2025-11-01','外科',400), ('2025-11-01','妇科',200);
        """)
        self.today = date(2026, 12, 26)
        self.names = ['内科', '外科', '妇科']

    def plan(self, text, previous=None):
        return operation_plan(text, self.today, previous, self.names)

    def run_plan(self, plan):
        answer = dict(values={}, missing=[], lines=[], tables=[], charts=[], warnings=[], citations=[])
        run_operation(self.conn, plan, answer, lambda _: None, self.today)
        return answer

    def test_mom_amount_rank_ties_and_sources(self):
        plan = self.plan('2026年11月收入环比下降最多的两个科室')
        self.assertFalse(plan['clarification'], plan)
        self.assertEqual(plan['operation']['kind'], 'change_rank')
        answer = self.run_plan(plan)
        self.assertEqual(answer['values']['change_rank_revenue'], [
            {'department': '内科', 'prior': 500, 'current': 300, 'delta': -200},
            {'department': '外科', 'prior': 300, 'current': 200, 'delta': -100},
            {'department': '妇科', 'prior': 300, 'current': 200, 'delta': -100},
        ])
        self.assertEqual([row[0] for row in answer['tables'][0]['rows']], [1, 2, 2])
        self.assertIn('2026-10-01 至 2026-10-31', answer['citations'][1])
        self.assertIn('2026-11-01 至 2026-11-30', answer['citations'][0])
        self.assertIn('内科下降 200元', answer['lines'][0])
        self.assertNotIn('revenue', answer['values'])
        self.assertIn('变化原因', str(answer['warnings']))

    def test_yoy_amount(self):
        plan = self.plan('2026年11月收入同比下降最多的三个科室')
        self.assertFalse(plan['clarification'], plan)
        self.assertEqual(plan['comparison'], 'yoy')
        rows = self.run_plan(plan)['values']['change_rank_revenue']
        self.assertEqual([(x['department'], x['delta']) for x in rows], [('外科', -200), ('内科', -100)])
        self.assertIn('2025-11-01 至 2025-11-30', self.run_plan(plan)['citations'][1])

    def test_fewer_declines_than_requested_and_missing_coverage(self):
        self.conn.execute("UPDATE revenue SET amount=300 WHERE date='2026-11-01' AND department IN ('外科','妇科')")
        plan = self.plan('2026年11月收入环比下降最多的三个科室')
        answer = self.run_plan(plan)
        self.assertEqual(len(answer['values']['change_rank_revenue']), 1)
        self.assertIn('仅有 1 个科室下降', answer['lines'][0])
        self.assertIn('内科下降 200元', answer['lines'][0])
        self.conn.execute("DELETE FROM revenue WHERE date='2026-10-01' AND department='外科'")
        missing = self.run_plan(plan)
        self.assertTrue(missing['missing'])
        self.assertNotIn('change_rank_revenue', missing['values'])
        self.assertIn('覆盖不一致', str(missing['warnings']))
        self.assertNotIn('仅有 1 个科室下降', str(missing['lines']))

    def test_negation_never_runs_change_ranking(self):
        for text in (
            '2026年11月不要看收入环比下降最多的三个科室',
            '2026年11月不查收入环比下降最多的三个科室',
            '2026年11月不想看收入环比下降最多的三个科室',
            '2026年11月无需看收入环比下降最多的三个科室',
            '2026年11月并非看收入环比下降最多的三个科室',
            '2026年11月收入环比下降最多的三个科室，不要进行分析',
        ):
            with self.subTest(text=text):
                plan = self.plan(text)
                self.assertIsNotNone(plan)
                self.assertTrue(plan.get('clarification'), plan)
                with self.assertRaises(MetricError):
                    self.run_plan(plan)

    def test_no_decline_is_not_a_ranked_decrease(self):
        self.conn.execute("UPDATE revenue SET amount=600 WHERE date='2026-11-01'")
        answer = self.run_plan(self.plan('2026年11月收入环比下降最多的三个科室'))
        self.assertEqual(answer['values']['change_rank_revenue'], [])
        self.assertIn('未发现', answer['lines'][0])
        self.assertFalse(answer['tables'])

    def test_missing_scope_undated_or_non_numeric_blocks(self):
        plan = self.plan('2026年11月收入环比下降最多的三个科室')
        for mutation in [
            "DELETE FROM revenue WHERE date='2026-10-01' AND department='内科'",
            "INSERT INTO revenue VALUES ('2026-11-01',NULL,10)",
            "INSERT INTO revenue VALUES ('invalid','外科',10)",
        ]:
            with self.subTest(mutation=mutation):
                self.conn.execute('SAVEPOINT probe')
                self.conn.execute(mutation)
                answer = self.run_plan(plan)
                self.assertTrue(answer['missing'])
                self.assertNotIn('change_rank_revenue', answer['values'])
                self.conn.execute('ROLLBACK TO probe')
                self.conn.execute('RELEASE probe')
        self.conn.execute("INSERT INTO revenue VALUES ('2026-11-01','内科','bad')")
        with self.assertRaises(MetricError):
            self.run_plan(plan)

    def test_ambiguous_nonadditive_incomplete_and_negation_rejected(self):
        for query in [
            '2026年11月收入下降最多的三个科室',
            '2026年11月收入环比下降最明显的三个科室',
            '2026年11月收入环比下降幅度最多的三个科室',
            '2026年11月门诊患者数环比下降最多的三个科室',
            '2026年11月1日至11月20日收入环比下降最多的三个科室',
            '2026年11月内科收入环比下降最多的三个科室',
            '2026年11月女性收入环比下降最多的三个科室',
            '2026年11月不要看收入环比下降最多的三个科室',
            '2026年11月只查全院收入环比下降最多的三个科室',
        ]:
            with self.subTest(query=query):
                plan = self.plan(query)
                self.assertIsNotNone(plan)
                self.assertTrue(plan['clarification'], plan)

    def test_unclassified_visit_type_blocks_outpatient_comparison(self):
        self.conn.executescript("""
            INSERT INTO visits VALUES ('2026-10-01','内科','a','门诊'),
                ('2026-10-01','外科','b','门诊'), ('2026-11-01','内科','c','未知'),
                ('2026-11-01','外科','d','门诊');
        """)
        plan = self.plan('2026年11月门诊量环比下降最多的两个科室')
        answer = self.run_plan(plan)
        self.assertTrue(answer['missing'])
        self.assertNotIn('change_rank_outpatient', answer['values'])

    def test_period_grouping_never_silently_becomes_total(self):
        for query in (
            '2026年1月至11月内科收入占全院收入的比例，按月看',
            '2026年11月收入最高的3个科室，按日看',
            '2026年11月收入环比下降最多的三个科室，按日看',
            '2026年11月收入最高的3个科室，每天看',
            '2026年11月收入最高的3个科室，逐月看',
        ):
            with self.subTest(query=query):
                plan = self.plan(query)
                self.assertIsNotNone(plan)
                self.assertTrue(plan['clarification'], plan)
                self.assertIn('分期', plan['clarification'])
                with self.assertRaises(MetricError):
                    self.run_plan(plan)
        previous = self.plan('2026年11月收入最高的3个科室')
        follow = self.plan('按月看', previous)
        self.assertIsNotNone(follow)
        self.assertTrue(follow['clarification'])
        self.assertIn('分期', follow['clarification'])

    def test_short_followup_inherits_comparison_and_recalculates(self):
        plan = self.plan('2026年11月收入环比下降最多的三个科室')
        later = self.plan('那2026年10月呢', plan)
        self.assertFalse(later['clarification'], later)
        self.assertEqual(later['comparison'], 'mom')
        self.assertEqual(later['start'], '2026-10-01')
        answer = self.run_plan(later)
        self.assertTrue(answer['missing'])


if __name__ == '__main__':
    unittest.main()

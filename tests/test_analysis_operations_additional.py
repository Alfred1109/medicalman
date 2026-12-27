"""专业操作的自然表述及结果边界。使用独立合成数据库。"""
from datetime import date
import sqlite3
import unittest

from app.services.analysis_operations import operation_plan, run_operation


class OperationsAdditionalTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE revenue (date TEXT, department TEXT, amount REAL);
            INSERT INTO revenue VALUES
                ('2026-10-01','内科',100), ('2026-10-01','外科',100),
                ('2026-11-01','内科',300), ('2026-11-01','外科',100);
        """)
        self.today = date(2026, 12, 26)
        self.departments = ['内科', '外科']

    def plan(self, question, previous=None):
        return operation_plan(question, self.today, previous, self.departments)

    def run_plan(self, plan):
        result = dict(values={}, missing=[], lines=[], tables=[], charts=[], warnings=[], citations=[])
        run_operation(self.db, plan, result, lambda _: None, self.today)
        return result

    def test_not_hijack_previous_useful_scope_or_new_question(self):
        self.assertIsNone(self.plan('按上次有帮助的口径'))
        previous = self.plan('2026年11月科室收入排名前2名')
        for question in ['上月收入是多少', '本月门诊量是多少', '那上月收入是多少']:
            with self.subTest(question=question):
                self.assertIsNone(self.plan(question, previous))
        self.assertEqual(self.plan('那上月呢', previous)['operation']['kind'], 'rank')

    def test_natural_rank_forms_and_values_in_text(self):
        for question in ['2026年11月收入前2的科室', '2026年11月科室收入前二',
                         '2026年11月收入最高的两个科室', '2026年11月收入前2名']:
            with self.subTest(question=question):
                plan = self.plan(question)
                self.assertIsNotNone(plan)
                self.assertFalse(plan['clarification'], plan)
                result = self.run_plan(plan)
                self.assertEqual(result['tables'][0]['rows'], [[1, '内科', 300], [2, '外科', 100]])
                self.assertIn('内科 300元', result['lines'][0])
        plan = self.plan('2026年11月收入最低的一个科室')
        self.assertEqual(self.run_plan(plan)['tables'][0]['rows'], [[1, '外科', 100]])

    def test_change_rank_does_not_rank_current_values(self):
        for question in ['近两个月收入下降最明显的三个科室', '2026年11月收入环比下降排名前2名',
                         '2026年11月收入下降最多的两个科室']:
            with self.subTest(question=question):
                plan = self.plan(question)
                self.assertIsNotNone(plan)
                self.assertTrue(plan['clarification'])
                self.assertIn('变化', plan['clarification'])

    def test_share_missing_word_and_unspecified_denominator(self):
        plan = self.plan('2026年11月内科收入占全院收入')
        self.assertFalse(plan['clarification'], plan)
        self.assertEqual(self.run_plan(plan)['values']['share_revenue'], 75)
        plan = self.plan('2026年11月内科收入占比')
        self.assertIsNotNone(plan)
        self.assertTrue(plan['clarification'])

    def test_rank_incomplete_or_unidentified_scope(self):
        plan = self.plan('2026年10月至11月科室收入前2名')
        self.assertFalse(plan['clarification'])
        self.db.execute("DELETE FROM revenue WHERE date='2026-10-01' AND department='外科'")
        result = self.run_plan(plan)
        self.assertTrue(result['missing'])
        self.assertNotIn('rank_revenue', result['values'])
        self.db.execute("INSERT INTO revenue VALUES ('2026-10-01',NULL,5)")
        result = self.run_plan(self.plan('2026年10月科室收入前2名'))
        self.assertTrue(result['missing'])

    def test_share_denominator_scope_changes(self):
        self.db.execute("DELETE FROM revenue WHERE date='2026-10-01' AND department='外科'")
        plan = self.plan('2026年10月至11月内科收入占全院收入')
        self.assertFalse(plan['clarification'])
        result = self.run_plan(plan)
        self.assertTrue(result['missing'])
        self.assertNotIn('share_revenue', result['values'])

    def test_unavailable_and_empty_quality_are_distinct(self):
        plan = self.plan('检查2026年11月收入数据质量')
        self.db.execute('DELETE FROM revenue')
        empty = self.run_plan(plan)
        self.assertEqual(empty['values']['quality_revenue'], 'empty')
        self.assertIn('无记录', empty['lines'][0])
        self.db.execute('DROP TABLE revenue')
        unavailable = self.run_plan(plan)
        self.assertEqual(unavailable['values']['quality_revenue'], 'unavailable')
        self.assertTrue(unavailable['missing'])
        self.assertIn('无法核查', unavailable['lines'][0])
        self.assertNotIn('0 个月中', unavailable['lines'][0])


if __name__ == '__main__':
    unittest.main()

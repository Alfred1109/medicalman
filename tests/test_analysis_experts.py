"""隔离样例验证期间比较、排名与归因边界。"""

import importlib.util
import sqlite3
import sys
import types
import unittest
from pathlib import Path


SERVICES = Path(__file__).resolve().parents[1] / 'app' / 'services'
package = types.ModuleType('isolated_analysis_experts')
package.__path__ = [str(SERVICES)]
sys.modules[package.__name__] = package
for name in ('metrics', 'analysis_experts'):
    spec = importlib.util.spec_from_file_location(package.__name__ + '.' + name, SERVICES / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
experts = sys.modules[package.__name__ + '.analysis_experts']


class AnalysisExpertsTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.conn.execute('CREATE TABLE revenue (date TEXT, department TEXT, amount REAL)')
        self.answer = {'lines': [], 'warnings': [], 'citations': [], 'tables': [],
                       'charts': [], 'values': {}, 'missing': []}

    def tearDown(self):
        self.conn.close()

    def data(self, *rows):
        self.conn.executemany('INSERT INTO revenue VALUES (?, ?, ?)', rows)

    def run_analysis(self, **kwargs):
        plan = {'start': '2026-10-01', 'end': '2026-12-26', 'grain': 'month',
                'departments': [], 'by_department': False, 'comparison': None,
                'investigate': False, 'ranking': False}
        plan.update(kwargs)
        experts.AGENTS['revenue'].run(self.conn, 'revenue', plan, self.answer, lambda _: None)
        return self.answer

    def paired(self):
        return next(table['rows'] for table in self.answer['tables'] if table['title'] == '收入逐期对照')

    def test_net_decline_does_not_focus_on_offsetting_increase(self):
        self.data(('2026-10-01', '内科', 800), ('2026-10-01', '外科', 500), ('2026-10-01', '眼科', 100),
                  ('2026-11-01', '内科', 400), ('2026-11-01', '外科', 200), ('2026-11-01', '眼科', 600))
        result = self.run_analysis(start='2026-11-01', end='2026-11-30', grain='total',
                                   investigate=True, comparison='mom')
        rows = next(t['rows'] for t in result['tables'] if '变动分解' in t['title'])
        self.assertEqual(rows[0], ['内科', 800, 400, -400])
        self.assertEqual(sum(row[-1] for row in rows), -200)
        self.assertIn('同向的科室中，内科', ''.join(result['lines']))

    def test_multi_month_mom_pairs_each_month_and_same_elapsed_partial_month(self):
        self.data(('2026-09-10', '内科', 100), ('2026-10-10', '内科', 150),
                  ('2026-11-10', '内科', 200), ('2026-11-30', '内科', 800),
                  ('2026-12-10', '内科', 400))
        self.run_analysis(comparison='mom')
        rows = self.paired()
        self.assertEqual([(r[0], r[1]) for r in rows],
                         [('2026-10', '2026-09'), ('2026-11', '2026-10'), ('2026-12', '2026-11')])
        self.assertEqual([r[3:5] for r in rows], [[150, 100], [1000, 150], [400, 200]])
        self.assertIn('增加 100.00%', rows[-1][-1])
        self.assertTrue(any('起止日期不一致' in w for w in self.answer['warnings']))

    def test_yoy_months_are_paired_and_partial_months_are_both_clipped(self):
        self.data(('2025-10-10', '内科', 80), ('2025-11-10', '内科', 100),
                  ('2025-12-10', '内科', 120), ('2025-12-30', '内科', 500),
                  ('2026-10-10', '内科', 100), ('2026-11-10', '内科', 150), ('2026-12-10', '内科', 180))
        self.run_analysis(comparison='yoy')
        rows = self.paired()
        self.assertEqual([r[1] for r in rows], ['2025-10', '2025-11', '2025-12'])
        self.assertEqual([r[4] for r in rows], [80, 100, 120])
        self.assertIn('增加 50.00%', rows[-1][-1])

    def test_multi_month_mom_does_not_compare_overlapping_totals_or_investigate(self):
        self.data(('2026-09-10', '内科', 100), ('2026-10-10', '内科', 150),
                  ('2026-11-10', '内科', 200), ('2026-12-10', '内科', 400))
        self.run_analysis(comparison='mom', investigate=True)
        self.assertEqual(len(self.paired()), 3)
        self.assertFalse(any('相比' in line for line in self.answer['lines']))
        self.assertFalse(any('变动分解' in table['title'] for table in self.answer['tables']))
        self.assertTrue(any('重叠周期' in warning for warning in self.answer['warnings']))

    def test_complete_windows_must_contain_same_number_of_months(self):
        from datetime import date
        self.assertFalse(experts._comparable_bounds(
            (date(2026, 1, 1), date(2026, 2, 28)),
            (date(2025, 1, 1), date(2025, 3, 31)), 'total', 'yoy'))

    def test_missing_month_not_zero_and_no_aggregate_comparison(self):
        self.data(('2025-10-10', '内科', 80), ('2025-11-10', '内科', 100), ('2025-12-10', '内科', 120),
                  ('2026-10-10', '内科', 100), ('2026-12-10', '内科', 180))
        self.run_analysis(comparison='yoy', investigate=True)
        row = self.paired()[1]
        self.assertIsNone(row[3])
        self.assertEqual(row[-1], '缺少可比数据')
        self.assertTrue(any('未计算总体变化' in w for w in self.answer['warnings']))
        self.assertFalse(any('变动分解' in t['title'] for t in self.answer['tables']))

    def test_partial_current_month_not_compared_with_full_previous_month(self):
        self.data(('2026-11-10', '内科', 100), ('2026-12-10', '内科', 180))
        self.run_analysis(start='2026-11-01', end='2026-12-26')
        self.assertFalse(any('2026-11 至 2026-12' in line for line in self.answer['lines']))
        self.assertTrue(any('起止日期不一致' in w for w in self.answer['warnings']))

    def test_total_comparison_checks_for_hidden_missing_month(self):
        self.data(('2025-10-10', '内科', 80), ('2025-11-10', '内科', 100), ('2025-12-10', '内科', 120),
                  ('2026-10-10', '内科', 100), ('2026-12-10', '内科', 180))
        self.run_analysis(grain='total', comparison='yoy')
        self.assertFalse(any('相比' in line for line in self.answer['lines']))
        self.assertTrue(any('未计算总体变化' in warning for warning in self.answer['warnings']))

    def test_ranking_uses_latest_period_and_reports_ties(self):
        self.data(('2026-10-10', '内科', 999), ('2026-10-10', '外科', 1), ('2026-10-10', '儿科', 1),
                  ('2026-11-10', '内科', 100), ('2026-11-10', '外科', 200), ('2026-11-10', '儿科', 200))
        self.run_analysis(start='2026-10-01', end='2026-11-30', by_department=True, ranking=True)
        text = ' '.join(self.answer['lines'])
        self.assertIn('2026-11排在首位', text)
        self.assertIn('外科', text)
        self.assertIn('儿科', text)
        self.assertNotIn('2026-10排在首位', text)

    def test_leap_day_missing_prior_does_not_count_feb_28(self):
        self.data(('2023-02-28', '内科', 100), ('2024-02-29', '内科', 200))
        self.run_analysis(start='2024-02-29', end='2024-02-29', grain='day', comparison='yoy')
        self.assertEqual(self.paired()[0][-1], '缺少可比数据')
        self.assertTrue(any('未计算总体变化' in w for w in self.answer['warnings']))

    def test_zero_baseline_does_not_report_a_growth_rate(self):
        self.data(('2025-10-10', '内科', 0), ('2026-10-10', '内科', 20))
        self.run_analysis(start='2026-10-01', end='2026-10-31', comparison='yoy')
        self.assertIn('基期非正', self.paired()[0][-1])
        self.assertNotIn('%', self.paired()[0][-1])

    def test_investigation_does_not_attribute_when_department_missing(self):
        self.data(('2025-10-10', '内科', 100), ('2025-10-10', '外科', 100),
                  ('2026-10-10', '内科', 200))
        self.run_analysis(start='2026-10-01', end='2026-10-31', comparison='yoy', investigate=True)
        self.assertFalse(any('变动分解' in table['title'] for table in self.answer['tables']))
        self.assertTrue(any('科室覆盖不一致' in warning for warning in self.answer['warnings']))

    def test_incomplete_periods_never_produce_rate(self):
        self.data(('2026-02-20', '内科', 100), ('2026-03-20', '内科', 200), ('2026-04-05', '内科', 100))
        self.run_analysis(start='2026-03-15', end='2026-04-10', grain='total', comparison='mom')
        self.assertTrue(any('未计算总体变化' in warning for warning in self.answer['warnings']))
        self.assertFalse(any('相比' in line for line in self.answer['lines']))

    def test_completion_rate_difference_has_percentage_points(self):
        self.assertIn('20 个百分点', experts._change(100, 80, 'performance'))
        self.assertIn('增加 25.00%', experts._change(100, 80, 'performance'))


if __name__ == '__main__':
    unittest.main()

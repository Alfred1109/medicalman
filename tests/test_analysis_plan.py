"""对问题解析与追问范围的独立验收。"""

import importlib.util
from datetime import date
from pathlib import Path
import unittest


MODULE = Path(__file__).resolve().parents[1] / "app/services/analysis_plan.py"
spec = importlib.util.spec_from_file_location("analysis_plan_under_test", MODULE)
analysis_plan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(analysis_plan)
make_plan = analysis_plan.make_plan


class AnalysisPlanTests(unittest.TestCase):
    today = date(2026, 12, 26)
    departments = ("内科", "外科", "儿科", "康复医学科", "康复内科")

    def plan(self, question, previous=None, departments=None):
        return make_plan(question, self.today, previous,
                         self.departments if departments is None else departments)

    def test_project_example_preserves_scope(self):
        plan = self.plan("请分析内科和外科近三个月的门诊量对比及变化趋势")
        self.assertEqual(plan["metrics"], ["outpatient"])
        self.assertEqual((plan["start"], plan["end"]), ("2026-10-01", "2026-12-26"))
        self.assertEqual(plan["departments"], ["内科", "外科"])
        self.assertEqual(plan["grain"], "month")
        self.assertTrue(plan["by_department"])
        self.assertEqual(plan["clarification"], "")

    def test_followup_does_not_lose_previous_scope(self):
        first = self.plan("分析内科和外科近三个月的门诊量变化")
        follow = self.plan("刚才的只看外科", first)
        self.assertEqual(follow["metrics"], ["outpatient"])
        self.assertEqual(follow["departments"], ["外科"])
        self.assertEqual((follow["start"], follow["end"]), ("2026-10-01", "2026-12-26"))
        self.assertEqual(follow["grain"], "month")
        self.assertEqual(follow["clarification"], "")

    def test_previous_department_no_longer_accessible_never_becomes_all(self):
        previous = self.plan("分析儿科近三个月的门诊量")
        plan = self.plan("只看上个月", previous, ("内科",))
        self.assertIn("科室", plan["clarification"])

    def test_known_department_name_is_not_fuzzy_matched_to_another(self):
        plan = self.plan("分析康复内科近三个月门诊量", departments=("内科", "外科"))
        self.assertTrue(plan["clarification"])

    def test_time_change_with_context_and_leap_year(self):
        plan = make_plan("2024年2月的门诊量", date(2024, 3, 20), None, self.departments)
        self.assertEqual((plan["start"], plan["end"]), ("2024-02-01", "2024-02-29"))
        follow = make_plan("改为上个月", date(2024, 3, 20), plan, self.departments)
        self.assertEqual((follow["start"], follow["end"]), ("2024-02-01", "2024-02-29"))
        self.assertEqual(follow["metrics"], ["outpatient"])

    def test_explicit_month_range_and_two_metrics(self):
        plan = self.plan("请按月比较内科2026年10月至12月的收入和支出")
        self.assertEqual(plan["metrics"], ["revenue", "expenses"])
        self.assertEqual((plan["start"], plan["end"]), ("2026-10-01", "2026-12-31"))
        self.assertEqual(plan["grain"], "month")
        self.assertEqual(plan["departments"], ["内科"])

    def test_iso_range_and_ranking(self):
        plan = self.plan("统计2026-10-01至2026-11-30各科室门诊量排名")
        self.assertEqual((plan["start"], plan["end"]), ("2026-10-01", "2026-11-30"))
        self.assertTrue(plan["ranking"])
        self.assertTrue(plan["by_department"])

    def test_missing_invalid_and_reversed_dates_ask(self):
        for text in ("门诊量", "2026年13月门诊量", "2026-12-10至2026-10-01门诊量", "10月门诊量"):
            with self.subTest(text=text):
                self.assertTrue(self.plan(text)["clarification"])

    def test_unsupported_conditions_never_silently_disappear(self):
        for text in ("近三个月医保患者门诊量", "分析儿科近三个月患者年龄分布", "近三个月各医生收入", "这个月人均收入"):
            with self.subTest(text=text):
                self.assertTrue(self.plan(text)["clarification"])

    def test_count_and_people_are_distinct(self):
        self.assertEqual(self.plan("近三个月门诊人数")["metrics"], ["outpatient_patients"])
        self.assertEqual(self.plan("近三个月门诊人次")["metrics"], ["outpatient"])
        self.assertEqual(self.plan("近三个月就诊人次")["metrics"], ["visits"])

    def test_comparison_and_cause_are_preserved(self):
        plan = self.plan("为什么今年内科的收入和利润同比下降")
        self.assertEqual(plan["metrics"], ["revenue", "profit"])
        self.assertEqual(plan["comparison"], "yoy")
        self.assertTrue(plan["investigate"])
        self.assertEqual((plan["start"], plan["end"]), ("2026-01-01", "2026-12-26"))

    def test_unknown_metric_asks_for_clarification(self):
        self.assertTrue(self.plan("近三个月的平均住院费用")["clarification"])
        self.assertTrue(self.plan("近三个月的数据")["clarification"])

    def test_ranges_are_not_confused_with_other_conjunctions(self):
        plan = self.plan("比较内科和外科2026年10月至12月的门诊量")
        self.assertFalse(plan["clarification"])
        self.assertEqual((plan["start"], plan["end"]), ("2026-10-01", "2026-12-31"))
        self.assertTrue(self.plan("比较2026年10月和12月的门诊量")["clarification"])
        plan = self.plan("2026年10月3日至10月6日门诊量")
        self.assertEqual((plan["start"], plan["end"]), ("2026-10-03", "2026-10-06"))
        self.assertTrue(self.plan("2026-10-01至11-01的门诊量")["clarification"])

    def test_scope_exclusion_or_unknown_metric_requires_clarification(self):
        for text in ("近三个月不包括外科的门诊量", "近三个月各科室收入前3名", "近三个月门诊量和住院量",
                     "第一季度门诊量", "近三个月的手术收入", "2026年上半年收入"):
            with self.subTest(text=text):
                self.assertTrue(self.plan(text)["clarification"])

    def test_new_drg_metrics_and_unconfirmed_meanings(self):
        for text, key in (("2026年10月DRG病例数", "drg_cases"),
                          ("2026年10月drg记录数", "drg_cases"),
                          ("2026年10月DRG总成本", "drg_cost"),
                          ("2026年10月CMI病例组合指数", "cmi"),
                          ("2026年10月DRG的CMI", "cmi")):
            with self.subTest(text=text):
                plan = self.plan(text)
                self.assertEqual(plan["metrics"], [key])
                self.assertEqual((plan["start"], plan["end"]), ("2026-10-01", "2026-10-31"))
                self.assertFalse(plan["clarification"])
        for text in ("2026年10月DRG总费用", "2026年10月医保结算盈亏", "2026年10月DRG盈亏", "2026年10月科室绩效"):
            with self.subTest(text=text):
                self.assertTrue(self.plan(text)["clarification"])

    def test_performance_requires_complete_calendar_month(self):
        for text in ("2026年10月门诊目标完成率", "2026年10月至11月门诊绩效完成率"):
            with self.subTest(text=text):
                plan = self.plan(text)
                self.assertEqual(plan["metrics"], ["performance"])
                self.assertFalse(plan["clarification"])
                self.assertEqual(plan["start"], "2026-10-01")
                self.assertEqual(plan["end"], "2026-11-30" if "11月" in text else "2026-10-31")
        for text in ("本月门诊目标完成率", "2026年10月3日至10月31日门诊目标完成率"):
            with self.subTest(text=text):
                self.assertIn("完整", self.plan(text)["clarification"])

    def test_question_does_not_inherit_an_unrelated_prior_question(self):
        previous = self.plan("分析内科2026年10月门诊量")
        for text in ("这是什么", "如何看病", "那是什么"):
            with self.subTest(text=text):
                plan = self.plan(text, previous)
                self.assertTrue(plan["clarification"])
                self.assertEqual(plan["metrics"], [])
                self.assertIsNone(plan["start"])
                self.assertEqual(plan["departments"], [])
        self.assertEqual(self.plan("2026年11月", previous)["metrics"], ["outpatient"])
        self.assertEqual(self.plan("那外科呢", previous)["departments"], ["外科"])

    def test_pending_question_accepts_date_only_as_followup(self):
        pending = self.plan("内科门诊量")
        self.assertTrue(pending["clarification"])
        plan = self.plan("2026年10月", pending)
        self.assertEqual(plan["metrics"], ["outpatient"])
        self.assertEqual(plan["departments"], ["内科"])
        self.assertEqual((plan["start"], plan["end"]), ("2026-10-01", "2026-10-31"))
        self.assertFalse(plan["clarification"])

    def test_month_comparison_has_month_grain(self):
        plan = self.plan("2026年10月和11月的收入")
        self.assertEqual((plan["start"], plan["end"], plan["grain"]), ("2026-10-01", "2026-11-30", "month"))
        self.assertFalse(plan["clarification"])
        plan = self.plan("按月对比今年和去年每月收入")
        self.assertEqual((plan["start"], plan["end"], plan["grain"], plan["comparison"]),
                         ("2026-01-01", "2026-12-26", "month", "yoy"))
        self.assertFalse(plan["clarification"])

    def test_natural_quarter_and_comparison_rates(self):
        for text, start, end in (("2026年第一季度门诊量", "2026-01-01", "2026-03-31"),
                                 ("今年第四季度收入", "2026-10-01", "2026-12-31"),
                                 ("上季度收入", "2026-07-01", "2026-09-30"),
                                 ("本季度收入", "2026-10-01", "2026-12-26")):
            with self.subTest(text=text):
                plan = self.plan(text)
                self.assertEqual((plan["start"], plan["end"]), (start, end))
                self.assertFalse(plan["clarification"])
        for text, comparison in (("上月收入同比增长率", "yoy"), ("2026年10月收入环比增长率", "mom")):
            plan = self.plan(text)
            self.assertEqual(plan["comparison"], comparison)
            self.assertFalse(plan["clarification"])
        self.assertTrue(self.plan("上月收入增长率")["clarification"])
        ranking = self.plan("2026年10月收入排名")
        self.assertTrue(ranking["ranking"])
        self.assertTrue(ranking["by_department"])

    def test_natural_followups_preserve_scope(self):
        original = self.plan("内科2026年10月收入同比")
        for text in ("为什么？", "那为什么下降了？", "同比呢？", "按科室看", "按月看", "外科呢？", "上个月呢？"):
            with self.subTest(text=text):
                plan = self.plan(text, original)
                self.assertEqual(plan['metrics'], ['revenue'])
                self.assertFalse(plan['clarification'])
                self.assertEqual(plan['departments'], ['外科'] if '外科' in text else ['内科'])
                self.assertEqual((plan['start'], plan['end']), ('2026-11-01', '2026-11-30') if '上个月' in text else ('2026-10-01', '2026-10-31'))
                if '为什么' in text:
                    self.assertTrue(plan['investigate'])
                if '按科室' in text:
                    self.assertTrue(plan['by_department'])
                if '按月' in text:
                    self.assertEqual(plan['grain'], 'month')

    def test_month_spellings_and_recent_months(self):
        for text, start, end in (("今年11月收入", '2026-11-01', '2026-11-30'),
                                 ("2026-10收入", '2026-10-01', '2026-10-31'),
                                 ("最近3个月收入", '2026-10-01', '2026-12-26')):
            with self.subTest(text=text):
                plan = self.plan(text)
                self.assertEqual((plan['start'], plan['end']), (start, end))
                self.assertFalse(plan['clarification'])

    def test_clarification_supplements_preserve_available_scope(self):
        pending = self.plan('内科2026年10月数据')
        plan = self.plan('收入', pending)
        self.assertEqual((plan['metrics'], plan['departments'], plan['start'], plan['end']),
                         (['revenue'], ['内科'], '2026-10-01', '2026-10-31'))
        self.assertFalse(plan['clarification'])
        pending = self.plan('2026年10月未知科收入')
        plan = self.plan('外科', pending)
        self.assertEqual((plan['metrics'], plan['departments'], plan['start']), (['revenue'], ['外科'], '2026-10-01'))
        self.assertFalse(plan['clarification'])

    def test_unresolved_conditions_are_not_lost_when_date_is_added(self):
        for text in ('医保收入', '未知科收入'):
            with self.subTest(text=text):
                pending = self.plan(text)
                self.assertTrue(pending['clarification'])
                self.assertTrue(self.plan('2026年10月', pending)['clarification'])

    def test_ambiguous_multiple_periods_ask(self):
        for text in ('今年和上个月收入', '本月和上月收入', '2026年10月和上月收入', '2026年10月和12月收入', '2026-10和2026-12收入'):
            with self.subTest(text=text):
                self.assertTrue(self.plan(text)['clarification'])


if __name__ == "__main__":
    unittest.main()

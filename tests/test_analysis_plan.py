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
        for text in ("分析2026年11月神经外科收入", "调查本月神经外科的门诊量"):
            with self.subTest(text=text):
                self.assertTrue(self.plan(text, departments=("内科", "外科"))["clarification"])
        for text in ("分析2026年11月外科收入", "今年内科门诊量"):
            with self.subTest(text=text):
                self.assertFalse(self.plan(text, departments=("内科", "外科"))["clarification"])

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

    def test_investigation_questions_keep_the_requested_scope_and_comparison(self):
        cases = (
            ('为什么本月医院收入下降了', '2026-12-01', '2026-12-26', None),
            ('2026年11月全院收入环比下降的原因', '2026-11-01', '2026-11-30', 'mom'),
            ('深入调查上个月收入变化', '2026-11-01', '2026-11-30', None),
        )
        for question, start, end, comparison in cases:
            with self.subTest(question=question):
                plan = self.plan(question)
                self.assertEqual(plan['metrics'], ['revenue'])
                self.assertEqual((plan['start'], plan['end']), (start, end))
                self.assertEqual(plan['comparison'], comparison)
                self.assertEqual(plan['departments'], [])
                self.assertTrue(plan['investigate'])
                self.assertFalse(plan['clarification'])

    def test_investigation_followups_inherit_prior_metric_dates_and_department(self):
        previous = self.plan('内科2026年10月收入同比')
        for question in ('追查一下', '再深入分析一下', '为什么呢', '继续调查', '查一下原因'):
            with self.subTest(question=question):
                plan = self.plan(question, previous)
                self.assertEqual(plan['metrics'], ['revenue'])
                self.assertEqual(plan['departments'], ['内科'])
                self.assertEqual((plan['start'], plan['end']), ('2026-10-01', '2026-10-31'))
                self.assertEqual(plan['comparison'], 'yoy')
                self.assertTrue(plan['investigate'])
                self.assertFalse(plan['clarification'])
        for question in ('追查一下', '再深入分析一下', '为什么呢'):
            with self.subTest(without_previous=question):
                self.assertTrue(self.plan(question)['clarification'])

    def test_investigation_does_not_drop_unsupported_conditions(self):
        for question in ('调查2026年11月医保收入下降的原因',
                         '深入分析2026年11月神经外科收入变化',
                         '调查2026年11月收入下降，不包括外科'):
            with self.subTest(question=question):
                self.assertTrue(self.plan(question)['clarification'])
        previous = self.plan('内科2026年10月收入')
        narrowed = self.plan('只看外科为什么下降', previous)
        self.assertEqual(narrowed['metrics'], ['revenue'])
        self.assertEqual(narrowed['departments'], ['外科'])
        self.assertTrue(narrowed['investigate'])
        self.assertFalse(narrowed['clarification'])

    def test_investigation_scope_constraints_persist_into_followup(self):
        for suffix in ('不要查各科室', '不按科室', '不要分科室', '禁止查看科室',
                       '不拆分到科室', '只看全院', '仅看全院', '不需要分析科室', '不要涉及科室', '不要做科室分析'):
            with self.subTest(suffix=suffix):
                first = self.plan('为什么2026年11月收入下降，' + suffix)
                self.assertFalse(first['allow_breakdown'])
                self.assertFalse(first['by_department'])
                self.assertFalse(first['ranking'])
                self.assertFalse(first['clarification'])
                follow = self.plan('为什么呢', first)
                self.assertFalse(follow['allow_breakdown'])
                self.assertFalse(follow['by_department'])
                self.assertEqual(follow['metrics'], ['revenue'])
                self.assertEqual((follow['start'], follow['end']), ('2026-11-01', '2026-11-30'))
        for suffix in ('只查收入', '仅核对收入', '不看其他指标', '不要关联其他指标'):
            with self.subTest(suffix=suffix):
                first = self.plan('为什么2026年11月收入下降，' + suffix)
                self.assertFalse(first['allow_related'])
                self.assertFalse(first['clarification'])
                follow = self.plan('再深入分析一下', first)
                self.assertFalse(follow['allow_related'])
                self.assertEqual(follow['metrics'], ['revenue'])
        unrestricted = self.plan('2026年10月各科室门诊量', first)
        self.assertTrue(unrestricted['allow_related'])
        self.assertTrue(unrestricted['allow_breakdown'])
        self.assertTrue(unrestricted['by_department'])
        for question in ('为什么下降？', '那为什么下降？', '再查上个月', '再分析一下'):
            follow = self.plan(question, first)
            self.assertFalse(follow['allow_related'])
            self.assertFalse(follow['clarification'])
            self.assertEqual(follow['metrics'], ['revenue'])
            if question != '再查上个月':
                self.assertTrue(follow['investigate'])
        check_only = self.plan('仅核对', unrestricted)
        self.assertFalse(check_only['allow_related'])
        self.assertEqual(check_only['metrics'], ['outpatient'])
        self.assertEqual(check_only['start'], '2026-10-01')
        for question in ('只查这个指标', '仅核对该指标'):
            with self.subTest(question=question):
                plan = self.plan(question, unrestricted)
                self.assertEqual(plan['metrics'], ['outpatient'])
                self.assertEqual(plan['start'], '2026-10-01')
                self.assertFalse(plan['allow_related'])

    def test_restrictions_survive_missing_date_clarification(self):
        first = self.plan('只查收入，不要查各科室')
        self.assertTrue(first['clarification'])
        self.assertFalse(first['allow_related'])
        self.assertFalse(first['allow_breakdown'])
        follow = self.plan('2026年11月', first)
        self.assertFalse(follow['clarification'])
        self.assertEqual(follow['metrics'], ['revenue'])
        self.assertFalse(follow['allow_related'])
        self.assertFalse(follow['allow_breakdown'])

    def test_named_negated_metric_is_not_silently_executed(self):
        for question in ('2026年11月收入不要查门诊量', '2026年11月收入不要门诊量',
                         '2026年11月不要查门诊量和收入'):
            with self.subTest(question=question):
                plan = self.plan(question)
                self.assertTrue(plan['clarification'])
                self.assertEqual(plan['metrics'], [])
                self.assertFalse(plan['allow_related'])
                self.assertNotIn('outpatient', self.plan('2026年10月', plan)['metrics'])
        previous = self.plan('2026年11月收入')
        forbidden = self.plan('不要查门诊量', previous)
        self.assertTrue(forbidden['clarification'])
        self.assertNotIn('outpatient', forbidden['metrics'])
        self.assertFalse(forbidden['allow_related'])
        forbidden_department = self.plan('不要查外科', previous)
        self.assertTrue(forbidden_department['clarification'])
        self.assertTrue(self.plan('2026年11月只看全院内科收入')['clarification'])

    def test_interrogative_after_date_keeps_exact_department(self):
        text = '2026年11月为什么内科收入下降'
        plan = self.plan(text, departments=('内科', '外科'))
        self.assertFalse(plan['clarification'])
        self.assertEqual(plan['departments'], ['内科'])
        self.assertTrue(self.plan(text.replace('内科', '神经外科'), departments=('内科', '外科'))['clarification'])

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

    def test_specific_date_ranges_and_ambiguous_subperiods(self):
        for text in ('2026年11月1-15日收入', '2026年11月1日至15日收入', '2026年11月1日到15日收入',
                     '今年11月1-15日收入', '上个月1日至15日收入'):
            with self.subTest(text=text):
                plan = self.plan(text)
                self.assertEqual((plan['start'], plan['end']), ('2026-11-01', '2026-11-15'))
                self.assertFalse(plan['clarification'])
        for text in ('2026年11月第一周收入', '2026年11月前半月收入', '2026年11月下半个月收入',
                     '2026年11月10日之前收入', '2026年11月10日之后收入',
                     '2026年11月1日至12月收入', '2026-11-01至2026年12月收入',
                     '2026-11至2026年12月收入', '2026年11月至2027年收入',
                     '2026年11月1-35日收入', '2026年11月1日和15日收入', '2026年11月10日前收入',
                     '2026年11月1日到15收入', '2026年11月前10天收入', '2026年11月前两周收入',
                     '2026年11月第2个星期收入', '2026年10月头10天收入', '2026年11月15号起收入',
                     '2026年11月1日及11月3日收入', '2026-11-01、2026-11-03收入'):
            with self.subTest(text=text):
                self.assertTrue(self.plan(text)['clarification'])
        pending = self.plan('2026年11月第一周内科收入')
        corrected = self.plan('2026年11月1日至7日', pending)
        self.assertFalse(corrected['clarification'])
        self.assertEqual((corrected['start'], corrected['end'], corrected['departments'], corrected['metrics']),
                         ('2026-11-01', '2026-11-07', ['内科'], ['revenue']))
        pending = self.plan('2026年11月前10天收入')
        corrected = self.plan('2026年11月1-10日', pending)
        self.assertFalse(corrected['clarification'])
        self.assertFalse(corrected['ranking'])
        self.assertEqual(corrected['end'], '2026-11-10')

    def test_discrete_years_do_not_become_a_continuous_total(self):
        for text in ('2024年和2026年收入分别是多少', '2024年与2026年收入对比', '2024年和2025年收入'):
            with self.subTest(text=text):
                self.assertTrue(self.plan(text)['clarification'])
        for text in ('2024年至2026年收入', '2024到2026年收入'):
            plan = self.plan(text)
            self.assertEqual((plan['start'], plan['end']), ('2024-01-01', '2026-12-31'))
            self.assertFalse(plan['clarification'])
        self.assertTrue(self.plan('2024和2026年收入')['clarification'])
        self.assertTrue(self.plan('2026年1及3月收入')['clarification'])
        self.assertEqual(self.plan('2026年1-3月收入')['start'], '2026-01-01')

    def test_department_exclusions_are_never_reversed(self):
        for text in ('2026年11月内科以外的收入', '2026年11月除内科以外的收入',
                     '2026年11月不包括内科的收入', '2026年11月内科除外的收入',
                     '2026年11月内科外的收入', '2026年11月除神经外科外的收入',
                     '2026年11月不算内科收入', '2026年11月非内科收入'):
            with self.subTest(text=text):
                pending = self.plan(text)
                self.assertTrue(pending['clarification'])
                self.assertEqual(pending['departments'], [])
                corrected = self.plan('外科', pending)
                self.assertFalse(corrected['clarification'])
                self.assertEqual(corrected['departments'], ['外科'])
                self.assertEqual(corrected['metrics'], ['revenue'])
                self.assertEqual(corrected['start'], '2026-11-01')

    def test_brief_followups_preserve_scope_and_constraints(self):
        previous = self.plan('2026年11月内科收入，只查收入')
        for text, metric, department, comparison in (
            ('门诊量呢', 'outpatient', ['内科'], None),
            ('收入同比呢', 'revenue', ['内科'], 'yoy'),
            ('全院呢', 'revenue', [], None),
            ('改看外科', 'revenue', ['外科'], None),
        ):
            with self.subTest(text=text):
                plan = self.plan(text, previous)
                self.assertEqual((plan['metrics'], plan['departments'], plan['comparison']),
                                 ([metric], department, comparison))
                self.assertEqual((plan['start'], plan['end']), ('2026-11-01', '2026-11-30'))
                self.assertFalse(plan['allow_related'])
                self.assertFalse(plan['clarification'])
        unrelated = self.plan('门诊量是什么意思呢', previous)
        self.assertTrue(unrelated['clarification'])
        self.assertIsNone(unrelated['start'])


if __name__ == "__main__":
    unittest.main()

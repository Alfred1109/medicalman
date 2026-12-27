import copy
import unittest

from app.services.analysis_evidence import attach_evidence
from app.services.analysis_report import render_html


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.plan = dict(metrics=['revenue'], start='2026-11-01', end='2026-11-30',
                         departments=['内科'], investigate=True, comparison='mom')
        self.citation = ('收入 · revenue · 口径 v1 · 内科 · 2026-11-01 至 2026-11-30 · '
                         '1 条记录。按收入日期汇总 revenue 表的 amount 字段。')
        self.result = dict(status='completed', plan=self.plan, values={'revenue': 400},
                           answer='收入为 400元。', citations=[self.citation],
                           warnings=['仅反映入库记录。'])

    def test_result_value_and_scope_are_linked_to_the_actual_source(self):
        initial = copy.deepcopy(self.result)
        out = attach_evidence(self.result)
        self.assertIs(out, self.result)
        self.assertEqual(out['values'], initial['values'])
        self.assertEqual(out['answer'], initial['answer'])
        item = out['evidence']['items'][0]
        self.assertEqual((item['value'], item['unit'], item['metric_version']), (400, '元', '1'))
        self.assertEqual(item['departments'], ['内科'])
        self.assertEqual(item['citations'], [self.citation])
        self.assertIn('尚未独立复算', item['verification'])
        self.assertEqual(out['synthesis']['findings'][0]['evidence_ids'], ['E1'])
        self.assertIn('分析过程存在提示', str(out['synthesis']['limitations']))

    def test_unmatched_or_historical_source_is_not_fabricated(self):
        self.result['citations'] = [self.citation.replace('内科', '外科')]
        item = attach_evidence(self.result)['evidence']['items'][0]
        self.assertEqual(item['citations'], [])
        self.assertIsNone(item['metric_version'])
        self.assertIsNone(item['definition'])
        self.assertIsNone(item['unit'])
        self.assertIn('未提供', item['verification'])

    def test_multi_plan_keeps_the_metric_department_pair(self):
        other = dict(status='completed', values={'outpatient': 1}, answer='门诊人次为 1人次。',
                     plan=dict(self.plan, metrics=['outpatient'], departments=['外科']),
                     citations=['门诊人次 · visits · 口径 v1 · 外科 · 2026-11-01 至 2026-11-30 · 1 条记录。'],
                     warnings=[])
        combined = dict(status='completed', plan=dict(self.plan, tasks=[self.plan, other['plan']]),
                        values={'revenue': 999}, subresults=[self.result, other], citations=[], warnings=[])
        result = attach_evidence(combined)
        self.assertEqual([(v['metric'], v['value'], v['departments']) for v in result['evidence']['items']],
                         [('revenue', 400, ['内科']), ('outpatient', 1, ['外科'])])

    def test_select_receives_only_non_sensitive_state_and_cannot_change_evidence(self):
        captured = []
        def choose(state, options):
            captured.append((state, options))
            return list(reversed(options))
        out = attach_evidence(self.result, choose)
        self.assertNotIn('内科', str(captured))
        self.assertNotIn('400', str(captured))
        self.assertNotIn(self.citation, str(captured))
        self.assertEqual(out['synthesis']['recommendations'][0]['text'], '结合业务过程和补充数据进一步核查变化原因。')
        default = attach_evidence(copy.deepcopy(self.result), lambda *_: ['伪造文本'])
        self.assertEqual(default['synthesis']['recommendations'][0]['text'], '核对指标口径、来源和所选时间范围。')
        with self.assertRaises(TimeoutError):
            attach_evidence(copy.deepcopy(self.result), lambda *_: (_ for _ in ()).throw(TimeoutError()))
        subset = attach_evidence(copy.deepcopy(self.result), lambda *_: ['review_quality'])
        self.assertEqual(len(subset['synthesis']['recommendations']), 1)
        self.assertTrue(subset['synthesis']['limitations'])

    def test_share_checks_arithmetic_and_preserves_both_sources(self):
        plan = dict(self.plan, operation={'kind': 'share', 'denominator': 'hospital'})
        denominator = self.citation.replace('内科', '全院').replace('1 条', '2 条')
        share = dict(status='completed', plan=plan, values={'share_revenue': 40.0},
                     citations=[self.citation, denominator], warnings=[], answer='占比为 40%。',
                     tables=[{'title': '收入占比', 'headers': ['科室', '科室值', '全院值', '占比'],
                              'rows': [['内科', 400, 1000, 40.0]]}])
        item = attach_evidence(share)['evidence']['items'][0]
        self.assertEqual(item['value'], 40)
        self.assertEqual(item['unit'], '%')
        self.assertEqual(item['components'][0]['citations'], [self.citation])
        self.assertEqual(item['components'][1]['citations'], [denominator])
        self.assertIn('算术关系', item['verification'])
        altered = copy.deepcopy(share)
        altered['values']['share_revenue'] = 42
        altered.pop('evidence')
        altered.pop('synthesis')
        self.assertNotIn('evidence', attach_evidence(altered))

    def test_rank_entries_point_to_actual_range_and_per_department(self):
        citation = self.citation.replace('内科', '全院')
        plan = dict(self.plan, departments=[], operation={'kind': 'rank'})
        rank = dict(status='completed', plan=plan, values={'rank_revenue': [
            {'department': '内科', 'value': 400}, {'department': '外科', 'value': 200}]},
            citations=[citation], warnings=[], answer='', tables=[])
        items = attach_evidence(rank)['evidence']['items']
        self.assertEqual([(v['departments'], v['value']) for v in items], [(['内科'], 400), (['外科'], 200)])
        self.assertTrue(all(v['citations'] == [citation] for v in items))
        self.assertTrue(all('排名所用范围' in v['verification'] for v in items))

    def test_large_rank_summary_and_report_keep_all_rows_without_repeated_sources(self):
        citation = self.citation.replace('内科', '全院')
        rank = dict(status='completed', plan=dict(self.plan, departments=[], operation={'kind': 'rank'}),
                    values={'rank_revenue': [{'department': f'科室{i}', 'value': i} for i in range(100)]},
                    citations=[citation], warnings=[], answer='', tables=[])
        out = attach_evidence(rank)
        self.assertEqual(len(out['evidence']['items']), 100)
        self.assertEqual(len(out['synthesis']['findings']), 6)
        self.assertIn('其余 95 项', out['synthesis']['findings'][-1]['text'])
        html = render_html([out])
        self.assertIn('科室99', html)
        self.assertEqual(html.count(citation), 1)
        self.assertIn('E1 等 100 项', html)

    def test_change_rank_records_both_periods_and_checks_each_delta(self):
        current = self.citation.replace('内科', '全院')
        prior = current.replace('2026-11-01 至 2026-11-30', '2026-10-01 至 2026-10-31')
        rank = dict(status='completed', plan=dict(self.plan, departments=[], operation={'kind': 'change_rank'}),
                    values={'change_rank_revenue': [
                        {'department': '内科', 'prior': 800, 'current': 400, 'delta': -400},
                        {'department': '外科', 'prior': 100, 'current': 90, 'delta': -9}]},
                    citations=[current, prior], warnings=[], answer='', tables=[])
        out = attach_evidence(rank)
        self.assertEqual(len(out['evidence']['items']), 1)
        item = out['evidence']['items'][0]
        self.assertEqual((item['metric'], item['value'], item['departments']), ('change_rank_revenue', -400, ['内科']))
        self.assertEqual(item['citations'], [current])
        self.assertEqual(item['comparison']['citations'], [prior])
        self.assertEqual((item['comparison']['prior'], item['comparison']['current']), (800, 400))
        self.assertIn('变化额为 -400元', out['synthesis']['findings'][0]['text'])
        report = render_html([out])
        self.assertIn('本期数值 400元', report)
        self.assertIn('对照期来源', report)

    def test_change_rank_does_not_fabricate_missing_prior_source(self):
        current = self.citation.replace('内科', '全院')
        rank = dict(status='completed', plan=dict(self.plan, departments=[], operation={'kind': 'change_rank'}),
                    values={'change_rank_revenue': [{'department': '内科', 'prior': 800, 'current': 400, 'delta': -400}]},
                    citations=[current], warnings=[], answer='', tables=[])
        item = attach_evidence(rank)['evidence']['items'][0]
        self.assertEqual(item['comparison']['citations'], [])
        self.assertIsNone(item['metric_version'])
        self.assertIn('未完整关联', item['verification'])
        self.assertIn('未取得对应的来源引用', str(rank['synthesis']['limitations']))

    def test_large_change_rank_groups_citations_but_keeps_individual_values(self):
        current = self.citation.replace('内科', '全院')
        prior = current.replace('2026-11-01 至 2026-11-30', '2026-10-01 至 2026-10-31')
        rank = dict(status='completed', plan=dict(self.plan, departments=[], operation={'kind': 'change_rank'}),
                    values={'change_rank_revenue': [{'department': f'科室{i}', 'prior': 1000, 'current': 900-i, 'delta': -100-i}
                                                    for i in range(100)]},
                    citations=[current, prior], warnings=[], answer='', tables=[])
        out = attach_evidence(rank)
        html = render_html([out])
        self.assertEqual(len(out['evidence']['items']), 100)
        self.assertIn('E1 等 100 项', html)
        self.assertIn('科室99', html)
        self.assertIn('本期 801元', html)
        self.assertEqual(html.count(current), 1)
        self.assertEqual(html.count(prior), 1)

    def test_change_rank_with_no_declines_preserves_both_sources(self):
        current = self.citation.replace('内科', '全院')
        prior = current.replace('2026-11-01 至 2026-11-30', '2026-10-01 至 2026-10-31')
        rank = dict(status='completed', plan=dict(self.plan, departments=[], operation={'kind': 'change_rank'}),
                    values={'change_rank_revenue': []}, citations=[current, prior], warnings=[], answer='', tables=[])
        result = attach_evidence(rank)
        item = result['evidence']['items'][0]
        self.assertEqual(item['value'], '已入库科室未发现下降')
        self.assertEqual(item['citations'], [current, prior])
        self.assertNotIn('comparison', item)
        self.assertNotIn('缺少可比', str(result['synthesis']))

    def test_tiny_percentage_is_not_rounded_to_zero(self):
        plan = dict(self.plan, operation={'kind': 'share', 'denominator': 'hospital'})
        denominator = self.citation.replace('内科', '全院')
        share = dict(status='completed', plan=plan, values={'share_revenue': 0.0001},
                     citations=[self.citation, denominator], warnings=[], answer='',
                     tables=[{'title': '收入占比', 'rows': [['内科', 1, 1000000, 0.0001]]}])
        out = attach_evidence(share)
        self.assertIn('0.0001%', out['synthesis']['findings'][0]['text'])
        self.assertIn('0.0001%', render_html([out]))

    def test_counterevidence_stops_recommendation_to_investigate_a_false_decrease(self):
        self.result['premise_conflict'] = '核算结果不支持收入下降的前提，不能按该假设归因。'
        summary = attach_evidence(self.result)['synthesis']
        self.assertEqual(len(summary['counterevidence']), 1)
        self.assertIn('题设变化尚未得到支持', summary['hypotheses'][0]['text'])
        self.assertNotIn('核查变化原因', str(summary['recommendations']))

    def test_attachment_text_cannot_invent_counterevidence(self):
        self.result['answer'] = '核算结果不支持收入下降的前提，不能按该假设归因。'
        self.assertEqual(attach_evidence(self.result)['synthesis']['counterevidence'], [])

    def test_multi_plan_counterevidence_is_bound_to_its_own_subresult(self):
        first = copy.deepcopy(self.result)
        first['premise_conflict'] = '核算结果不支持收入下降的前提。'
        second = dict(status='completed', values={'outpatient': 1},
                      plan=dict(self.plan, metrics=['outpatient'], departments=['外科']),
                      citations=[], answer='门诊人次为 1人次。')
        combined = dict(status='completed', plan={'tasks': [first['plan'], second['plan']]},
                        subresults=[first, second], warnings=[])
        out = attach_evidence(combined)
        conflict = out['synthesis']['counterevidence'][0]
        self.assertEqual(conflict['text'], first['premise_conflict'])
        self.assertEqual(conflict['evidence_ids'], ['E1'])
        self.assertEqual(conflict['analysis_group'], 0)
        premise = out['synthesis']['hypotheses'][0]
        self.assertEqual(premise['evidence_ids'], ['E1'])
        self.assertNotIn('E2', premise['evidence_ids'])
        self.assertIn('核算结果不支持收入下降', render_html([out]))

    def test_multi_plan_conflict_without_primary_value_still_identifies_group(self):
        missing = dict(status='no_data', plan=self.plan, values={},
                       premise_conflict='期间结果与题设不一致。')
        combined = dict(status='completed', plan={'tasks': [self.plan]}, subresults=[missing])
        conflict = attach_evidence(combined)['synthesis']['counterevidence'][0]
        self.assertEqual(conflict['analysis_group'], 0)
        self.assertEqual(conflict['evidence_ids'], [])

    def test_comparison_and_checks_give_direction_and_missing_data(self):
        self.result['observations'] = {'revenue': {'current': 400, 'prior': 800, 'comparable': True}}
        self.result['citations'].append('对照期 · 收入 · 2026-10-01 至 2026-10-31 · 1 条记录。')
        self.result['checks'] = [
            {'metric': 'outpatient', 'departments': ['内科'],
             'observation': {'current': 3, 'prior': 2, 'comparable': True},
             'citations': ['门诊人次 · visits · 口径 v1 · 内科 · 2026-11-01 至 2026-11-30 · 3 条记录。',
                           '对照期 · 门诊人次 · 2026-10-01 至 2026-10-31 · 2 条记录。']},
            {'metric': 'admissions', 'departments': ['内科'], 'observation': None, 'citations': []},
        ]
        result = attach_evidence(self.result)
        self.assertEqual(len(result['evidence']['items']), 2)
        self.assertEqual(result['evidence']['items'][0]['comparison']['prior'], 800)
        self.assertEqual(result['evidence']['items'][1]['role'], 'check')
        self.assertIn('反向变化', str(result['synthesis']['hypotheses']))
        self.assertIn('不能据此判断原因', str(result['synthesis']['hypotheses']))
        self.assertIn('部分补查缺少', str(result['synthesis']['limitations']))
        self.assertIn('反向变化指标', str(result['synthesis']['recommendations']))
        self.assertIn('补齐未能核算的补查数据', str(result['synthesis']['recommendations']))

    def test_incomparable_data_never_leads_to_a_directional_inference(self):
        self.result['observations'] = {'revenue': {'current': 400, 'prior': 800, 'comparable': False}}
        result = attach_evidence(self.result)
        self.assertIn('缺少可比', str(result['synthesis']['limitations']))
        self.assertNotIn('下降', str(result['synthesis']['findings']))
        self.assertIn('补齐对照期', str(result['synthesis']['recommendations']))

    def test_plain_query_with_prior_placeholder_does_not_report_missing_comparison(self):
        plan = dict(self.plan, comparison=None, investigate=False)
        plain = dict(self.result, plan=plan,
                     observations={'revenue': {'current': 400, 'prior': None, 'comparable': False}})
        out = attach_evidence(plain)
        self.assertNotIn('comparison', out['evidence']['items'][0])
        self.assertNotIn('synthesis', out)
        # 多项查数会有摘要，但同样没有对照需求。
        multi = dict(status='completed', plan=dict(plan, tasks=[plan]), subresults=[plain], warnings=[])
        out = attach_evidence(multi)
        self.assertNotIn('缺少可比', str(out['synthesis']))
        self.assertNotIn('补齐对照期', str(out['synthesis']))

    def test_quality_is_a_state_not_a_numeric_metric(self):
        result = dict(status='completed', plan=dict(self.plan, departments=[], operation={'kind': 'quality'}),
                      values={'quality_revenue': 'attention'},
                      citations=[self.citation.replace('内科', '全院')], warnings=[], answer='需关注')
        item = attach_evidence(result)['evidence']['items'][0]
        self.assertEqual(item['label'], '收入数据质量')
        self.assertEqual(item['value'], '需关注')
        self.assertIsNone(item['unit'])

    def test_cancelled_or_missing_result_does_not_claim_evidence(self):
        for status in ('failed', 'cancelled', 'needs_input'):
            result = dict(self.result, status=status)
            self.assertNotIn('evidence', attach_evidence(result))
        for value in (None, float('inf'), float('nan'), True, '400'):
            result = dict(self.result, values={'revenue': value})
            self.assertNotIn('evidence', attach_evidence(result))

    def test_synthesis_and_sources_render_escaped_in_report(self):
        out = attach_evidence(self.result)
        out['evidence']['items'][0]['citations'].append('<script>bad</script>')
        html = render_html([out])
        for word in ('综合分析', '核心发现', '证据索引', '收入', '400元', '口径版本', '尚未独立复算'):
            self.assertIn(word, html)
        self.assertIn('&lt;script&gt;', html)
        self.assertNotIn('<script>', html)
        self.assertIn('已完成', render_html([{'status': 'completed', 'answer': '原有历史记录'}]))


if __name__ == '__main__':
    unittest.main()

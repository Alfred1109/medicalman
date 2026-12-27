"""复合计划的范围和追问均在无业务数据库环境下复核。"""
from datetime import date
import unittest

from app.services.analysis_composite import should_split, split_plan, validated_tasks
from app.services.analysis_plan import make_plan
from app.services.analysis_react import check_premise


class CompositePlanTests(unittest.TestCase):
    today = date(2026, 12, 26)
    departments = ['内科', '外科']

    def split(self, text, previous=None, departments=None):
        return split_plan(text, self.today, previous,
                          self.departments if departments is None else departments)

    def test_distinct_metric_department_pairs_keep_their_scope(self):
        query = '2026年11月内科收入和外科门诊量分别是多少'
        self.assertTrue(should_split(query))
        plan = self.split(query)
        self.assertEqual(plan['clarification'], '')
        self.assertEqual([(x['metrics'], x['departments'], x['start'], x['end'])
                          for x in plan['tasks']],
                         [(['revenue'], ['内科'], '2026-11-01', '2026-11-30'),
                          (['outpatient'], ['外科'], '2026-11-01', '2026-11-30')])
        self.assertTrue(all('tasks' not in x for x in plan['tasks']))

    def test_composite_investigation_is_scoped_to_its_own_task(self):
        query = '2026年11月内科收入为什么环比下降，外科门诊量是多少'
        self.assertTrue(should_split(query))
        plan = self.split(query)
        self.assertFalse(plan['clarification'])
        first, second = plan['tasks']
        self.assertEqual((first['metrics'], first['departments'], first['start'], first['end']),
                         (['revenue'], ['内科'], '2026-11-01', '2026-11-30'))
        self.assertEqual((first['investigate'], first['direction'], first['comparison']),
                         (True, 'down', 'mom'))
        self.assertEqual((second['metrics'], second['departments'], second['start'], second['end']),
                         (['outpatient'], ['外科'], '2026-11-01', '2026-11-30'))
        self.assertEqual((second['investigate'], second['direction'], second['comparison']),
                         (False, None, None))
        # 同一规划面对上升的合成数据时，保留并反证用户的下降假设。
        answer = {'lines': []}
        notice = check_premise(first, {'revenue': {'current': 1200, 'prior': 800, 'comparable': True}}, answer)
        self.assertIn('不支持收入下降', notice)
        self.assertIn(notice, answer['lines'])
        answer = {'lines': []}
        self.assertEqual(check_premise(first, {'revenue': {'current': 400, 'prior': 800,
                                                          'comparable': True}}, answer), '')

    def test_model_cannot_omit_individual_investigation_conditions(self):
        query = '2026年11月内科收入为什么环比下降，外科门诊量是多少'
        result = validated_tasks(query, self.today, None, self.departments,
                                 ['2026年11月内科收入为什么环比下降', '外科门诊量'])
        self.assertFalse(result['clarification'])
        self.assertEqual((result['tasks'][0]['investigate'], result['tasks'][0]['direction'],
                          result['tasks'][0]['comparison']), (True, 'down', 'mom'))
        self.assertFalse(result['tasks'][1]['investigate'])
        for parts in (['内科收入', '外科门诊量'],
                      ['内科收入为什么下降', '外科门诊量'],
                      ['内科收入为什么环比下降', '门诊量']):
            with self.subTest(parts=parts):
                rejected = validated_tasks(query, self.today, None, self.departments, parts)
                self.assertTrue(rejected['clarification'])
                self.assertNotIn('tasks', rejected)
        changed = validated_tasks('2026年11月内科收入为什么环比下降，外科男性门诊量是多少',
                                  self.today, None, self.departments,
                                  ['内科收入为什么环比下降', '外科门诊量'])
        self.assertTrue(changed['clarification'])
        self.assertNotIn('tasks', changed)

    def test_two_independent_months_keep_requested_order_and_never_sum(self):
        for query in ('2026年11月和2026年10月分别的收入是多少',
                      '2026年11月和2026年10月收入分别是多少'):
            with self.subTest(query=query):
                plan = self.split(query)
                self.assertEqual(plan['clarification'], '')
                self.assertEqual([x['start'] for x in plan['tasks']],
                                 ['2026-11-01', '2026-10-01'])
                self.assertEqual([x['metrics'] for x in plan['tasks']],
                                 [['revenue'], ['revenue']])

    def test_ordinary_or_joint_query_is_left_to_original_planner(self):
        for query in ('2026年11月内科收入', '2026年11月内科和外科收入分别是多少',
                      '2026年11月内科和外科收入和门诊量分别是多少',
                      '近三个月内科收入和支出', '2024年和2026年收入分别是多少'):
            with self.subTest(query=query):
                self.assertIsNone(self.split(query))

    def test_existing_unsupported_and_ambiguous_conditions_never_disappear(self):
        for query in ('2026年11月内科收入和神经外科门诊量分别是多少',
                      '2026年11月内科收入和外科门诊量，不要查外科',
                      '2026年11月内科收入和外科门诊量分别是多少，不需要看性别',
                      '2026年11月内科收入和外科门诊量前3名',
                      '2026年11月男性内科收入和外科门诊量分别是多少'):
            with self.subTest(query=query):
                plan = self.split(query)
                self.assertTrue(plan and plan['clarification'])
                self.assertNotIn('tasks', plan)

    def test_scope_revocation_and_unknown_department_do_not_broaden(self):
        p = self.split('2026年11月内科收入和外科门诊量分别是多少',
                       departments=['内科'])
        self.assertTrue(p['clarification'])
        self.assertNotIn('tasks', p)

    def test_followups_keep_task_pairings_and_filter_only_existing_tasks(self):
        p = self.split('2026年11月内科收入和外科门诊量分别是多少')
        scoped = self.split('只看外科', p)
        self.assertEqual([(x['metrics'], x['departments']) for x in scoped['tasks']],
                         [(['outpatient'], ['外科'])])
        moved = self.split('改为2026年10月', p)
        self.assertEqual([(x['metrics'], x['departments'], x['start']) for x in moved['tasks']],
                         [(['revenue'], ['内科'], '2026-10-01'),
                          (['outpatient'], ['外科'], '2026-10-01')])
        previous_month = self.split('那上月呢', p)
        self.assertEqual([x['start'] for x in previous_month['tasks']],
                         ['2026-11-01', '2026-11-01'])
        self.assertTrue(self.split('换成10月', p)['clarification'])
        self.assertTrue(self.split('为什么下降', p)['clarification'])

    def test_model_candidate_must_match_original_and_all_conditions(self):
        query = '2026年11月内科收入和外科门诊量分别是多少'
        result = validated_tasks(query, self.today, None, self.departments,
                                 ['内科收入', '外科门诊量'])
        self.assertEqual(len(result['tasks']), 2)
        for parts in (['内科收入', '内科门诊量'], ['内科收入', '门诊量'],
                      ['外科门诊量', '内科收入'], ['内科收入'],
                      ['内科收入', '外科门诊量', '其他'], [None, '外科门诊量']):
            with self.subTest(parts=parts):
                result = validated_tasks(query, self.today, None, self.departments, parts)
                self.assertTrue(result['clarification'])
                self.assertNotIn('tasks', result)
        rejected = validated_tasks(query + '，不查外科', self.today, None,
                                   self.departments, ['内科收入', '外科门诊量'])
        self.assertTrue(rejected['clarification'])

    def test_model_can_split_precise_clauses_beyond_deterministic_grammar(self):
        examples = (
            ('请帮我查一下2026年11月内科收入，同时看看外科门诊量',
             ['2026年11月内科收入', '外科门诊量'],
             ['2026-11-01', '2026-11-01']),
            ('2026年10月内科收入，同时看看2026年11月外科门诊量',
             ['2026年10月内科收入', '2026年11月外科门诊量'],
             ['2026-10-01', '2026-11-01']),
        )
        for query, parts, starts in examples:
            with self.subTest(query=query):
                self.assertTrue(should_split(query))
                self.assertTrue(self.split(query)['clarification'])
                result = validated_tasks(query, self.today, None, self.departments, parts)
                self.assertEqual(result['clarification'], '')
                self.assertEqual([x['start'] for x in result['tasks']], starts)
                self.assertEqual([x['departments'] for x in result['tasks']], [['内科'], ['外科']])
        query = '2026年11月康复中心收入和心脏中心门诊量'
        result = validated_tasks(query, self.today, None, ['康复中心', '心脏中心'],
                                 ['康复中心收入', '心脏中心门诊量'])
        self.assertTrue(should_split(query))
        self.assertEqual([x['departments'] for x in result['tasks']], [['康复中心'], ['心脏中心']])
        invalid = validated_tasks(query, self.today, None, ['康复中心'],
                                  ['康复中心收入', '心脏中心门诊量'])
        self.assertTrue(invalid['clarification'])
        self.assertNotIn('tasks', invalid)

    def test_model_cannot_drop_independent_constraints_or_cross_years(self):
        for query, parts in (
            ('请帮我查一下2026年11月内科收入，同时不要查外科门诊量',
             ['2026年11月内科收入', '外科门诊量']),
            ('2026年11月内科收入，同时看看外科男性门诊量',
             ['内科收入', '外科门诊量']),
            ('2024年10月内科收入，同时看看2026年11月外科门诊量',
             ['2024年10月内科收入', '2026年11月外科门诊量']),
        ):
            with self.subTest(query=query):
                result = validated_tasks(query, self.today, None, self.departments, parts)
                self.assertTrue(result['clarification'])
                self.assertNotIn('tasks', result)

    def test_fenbie_is_not_a_negative_command(self):
        result = make_plan('2026年11月的收入分别是多少', self.today, None, self.departments)
        self.assertEqual(result['metrics'], ['revenue'])
        self.assertNotIn('排除', result['clarification'])
        self.assertTrue(make_plan('2026年11月别查收入', self.today, None,
                                  self.departments)['clarification'])

    def test_date_clarification_retains_original_investigation_for_same_metric(self):
        pending = make_plan('为什么收入下降？', self.today, None, self.departments)
        self.assertTrue(pending['clarification'])
        self.assertTrue(pending['investigate'])
        completed = make_plan('2026年11月全院收入', self.today, pending, self.departments)
        self.assertEqual(completed['clarification'], '')
        self.assertTrue(completed['investigate'])
        self.assertEqual(completed['direction'], 'down')
        self.assertEqual(completed['departments'], [])
        self.assertEqual(completed['start'], '2026-11-01')
        same_department = make_plan('2026年11月内科收入', self.today, pending, self.departments)
        self.assertTrue(same_department['investigate'])
        self.assertEqual(same_department['direction'], 'down')
        self.assertEqual(same_department['departments'], ['内科'])
        different = make_plan('2026年11月全院门诊量', self.today, pending, self.departments)
        self.assertFalse(different['investigate'])
        self.assertIsNone(different['direction'])
        self.assertEqual(different['metrics'], ['outpatient'])
        explicit = make_plan('2026年11月全院收入，不要分析原因', self.today, pending, self.departments)
        self.assertFalse(explicit['investigate'])
        self.assertIsNone(explicit['direction'])


if __name__ == '__main__':
    unittest.main()

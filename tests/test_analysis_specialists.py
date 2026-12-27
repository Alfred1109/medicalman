"""深入调查的权限、隔离、预算和真实入口回归。所有数据库和模型响应均为临时样本。"""
import json
import threading
import unittest
from unittest.mock import patch

import test_analysis_react as fixture
from app.services import analysis_agent, react_gateway


class SpecialistsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.InvestigationTests.setUpClass()

    @classmethod
    def tearDownClass(cls):
        fixture.InvestigationTests.tearDownClass()

    def setUp(self):
        self.case = fixture.InvestigationTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.enterContext(patch.dict(self.case.app.config, ANALYSIS_ASSIST_ENABLED=True))
        self.prioritize = self.enterContext(patch.object(react_gateway, 'prioritize',
                                          side_effect=lambda model, state, options, *_: options))

    def test_scoped_roles_and_context_are_verified_through_chat(self):
        def decide(model, state, menu, deadline, cancelled):
            self.assertNotIn('SENSITIVE-ID', json.dumps(state))
            if state.get('role'):
                self.assertNotIn(self.case.question, str(state))
                self.assertNotIn('finish', menu)
                self.assertNotIn('knowledge:revenue', menu)
            if state.get('role') == '财务分析':
                self.assertNotIn('quality:revenue', menu)
                return 'focus:outpatient' if 'focus:outpatient' in menu else 'breakdown:revenue'
            if state.get('role') == '数据复核':
                self.assertEqual(set(menu), {'coverage:revenue', 'quality:revenue', 'return'})
                self.assertEqual(len(state['observations']), 1)
                return 'coverage:revenue'
            self.assertEqual(state['question'], self.case.question)
            self.assertEqual(len(state['observations']), 4)
            return 'finish'

        self.case.choose.side_effect = decide
        item = self.case.ask(react_mode='deep')
        self.assertEqual(item['status'], 'completed', item)
        self.assertEqual(item['values'], {'revenue':600})
        self.assertEqual(item['react']['rounds'], 4)
        self.assertEqual([role['actions'] for role in item['delegations']],
                         [['breakdown:revenue', 'focus:outpatient'], ['coverage:revenue']])
        self.assertEqual(item['runtime']['model_calls'], 5)
        self.assertEqual(item['checks'][0]['departments'], ['内科'])
        self.assertEqual(item['checks'][0]['observation']['current'], 1)
        self.assertIn('财务分析', item['react']['trace'][1]['label'])
        self.assertNotIn('内科', str(self.prioritize.call_args))
        report = self.case.client.get('/chat/export_chat_report?format=html&chat_id='+item['chat_id'])
        self.assertIn('数据复核', report.get_data(as_text=True))

    def test_quick_return_and_no_recursion_or_unauthorized_tools(self):
        self.case.choose.side_effect = ['return', 'return', 'finish']
        item = self.case.ask(react_mode='deep')
        self.assertEqual(item['react']['rounds'], 3)
        self.assertEqual([role['actions'] for role in item['delegations']], [[], []])
        self.case.choose.side_effect = ['knowledge:revenue', 'delegate:more']
        item = self.case.ask(react_mode='deep')
        self.assertEqual(item['react']['mode'], 'fallback')
        self.assertNotIn('delegations', item)
        self.assertEqual(item['values'], {'revenue':600})

    def test_deny_extra_domains_and_budget_overrun(self):
        self.case.app.config['ANALYSIS_REACT_ROUNDS'] = 2
        self.case.choose.side_effect = ['coverage:revenue', 'finish']
        item = self.case.ask('2026年11月只查收入，不需要做科室分析', react_mode='deep')
        self.assertEqual(item['react']['rounds'], 1)
        self.assertIn('已无其他可用', item['react']['reason'])
        self.assertEqual(set(self.case.choose.call_args_list[0].args[2]), {'coverage:revenue', 'return'})
        self.assertNotIn('内科', str(item['tables']))
        self.assertNotIn('财务分析', str(item['delegations']))

    def test_small_budget_reserves_last_step_for_parent(self):
        self.case.app.config['ANALYSIS_REACT_ROUNDS'] = 2
        self.case.choose.side_effect = ['breakdown:revenue', 'focus:outpatient']
        item = self.case.ask(react_mode='deep')
        self.assertEqual(item['react']['rounds'], 2)
        self.assertIn('上限', item['react']['reason'])
        self.assertNotIn('role', self.case.choose.call_args.args[1])
        self.assertEqual([d['role'] for d in item['delegations']], ['财务分析'])
        self.assertEqual(self.case.choose.call_count, 2)

    def test_contradiction_prevents_any_attribution(self):
        self.case.amount(1200)
        item = self.case.ask(react_mode='deep')
        self.assertEqual(item['values']['revenue'], 1400)
        self.assertNotIn('delegations', item)
        self.assertEqual(list(self.case.choose.call_args.args[2]), ['finish'])
        self.assertIn('不支持收入下降', item['synthesis']['counterevidence'][0]['text'])

    def test_only_investigated_child_owns_the_counterevidence(self):
        self.case.amount(1200)
        with patch.object(react_gateway, 'split_question') as split:
            item = self.case.ask('2026年11月内科收入为什么环比下降，外科门诊量是多少')
        split.assert_not_called()
        self.assertEqual(item['values'], {'revenue':1200, 'outpatient':1})
        self.assertNotIn('react', item['subresults'][1])
        conflict, = item['synthesis']['counterevidence']
        self.assertEqual(conflict['analysis_group'], 0)
        self.assertEqual(conflict['evidence_ids'], ['E1'])
        self.assertEqual(item['evidence']['items'][0]['departments'], ['内科'])

    def test_assist_disable_leaves_original_cycle_available(self):
        self.case.app.config['ANALYSIS_ASSIST_ENABLED'] = False
        item = self.case.ask(react_mode='deep')
        self.assertNotIn('delegations', item)
        self.assertEqual(item['runtime']['model_calls'], 1)
        self.assertIn('breakdown:revenue', self.case.choose.call_args.args[2])
        self.prioritize.assert_not_called()

    def test_model_can_ask_for_focus_after_measuring_but_cannot_choose_for_user(self):
        self.case.choose.side_effect = ['ask_metric', 'finish']
        item = self.case.ask('为什么2026年11月内科收入和门诊量环比下降了？')
        self.assertEqual(item['status'], 'needs_input', item)
        self.assertEqual(item['values'], {'revenue':400, 'outpatient':1})
        self.assertCountEqual(item['clarification_options'], ['继续调查收入', '继续调查门诊人次'])
        self.assertFalse(item['can_watch'])
        self.prioritize.assert_not_called()
        self.case.amount(1100)
        done = self.case.ask('继续调查收入', chat_id=item['chat_id'])
        self.assertEqual(done['values'], {'revenue':1100})
        self.assertEqual(done['plan']['departments'], ['内科'])
        self.assertEqual(done['plan']['comparison'], 'mom')
        self.assertIn('不支持收入下降', done['answer'])

    def test_parallel_reads_ordered_and_use_distinct_connections(self):
        barrier = threading.Barrier(2, timeout=4)
        connections = set()
        measure = analysis_agent._measure

        def together(conn, *args):
            connections.add(id(conn))
            barrier.wait()
            return measure(conn, *args)

        with patch.object(analysis_agent, '_measure', side_effect=together), patch.object(
                react_gateway, 'split_question', return_value=['内科收入', '外科门诊量']):
            item = self.case.ask('请帮我查一下2026年11月内科收入，同时看看外科门诊量')
        self.assertEqual(item['status'], 'completed', item)
        self.assertEqual(item['planning'], 'model')
        self.assertEqual(len(connections), 2)
        self.assertEqual([c['values'] for c in item['subresults']], [{'revenue':400}, {'outpatient':1}])

    def test_import_between_independent_queries_does_not_publish_mixed_data(self):
        one = analysis_agent._one

        def change(*args):
            item = one(*args)
            if item['plan']['metrics'] == ['revenue']:
                self.case.amount(1100)
            return item

        with patch.object(analysis_agent, '_one', side_effect=change):
            item = self.case.ask('2026年11月内科收入和外科门诊量分别是多少', react_mode='off')
        self.assertEqual(item['status'], 'failed', item)
        self.assertIn('数据已变更', item['answer'])
        self.assertNotIn('values', item)

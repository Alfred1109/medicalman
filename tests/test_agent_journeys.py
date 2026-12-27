"""从问答入口验证组合范围、专业操作和调查的完整用户旅程。

复用现有 ReAct 测试的临时合成库和模型替身。此模块只引用 fixture 模块，
不继承或重新导入其中的 TestCase，避免测试发现重复执行原测试。
"""
import unittest
from unittest.mock import patch

import test_analysis_react as fixture_module


class AgentJourneyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture_type = fixture_module.InvestigationTests
        cls.fixture_type.setUpClass()

    @classmethod
    def tearDownClass(cls):
        cls.fixture_type.tearDownClass()

    def setUp(self):
        self.fixture = self.fixture_type('runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        # 测试模型调查用原 fixture 的 choose_action 替身，其他模型辅助关闭。
        # 在无网络、无模型的环境中稳定覆盖规则拆分与领域执行。
        assistant = patch.dict(self.fixture.app.config, ANALYSIS_ASSIST_ENABLED=False)
        assistant.start()
        self.addCleanup(assistant.stop)
        self.client = self.fixture.client
        self.choose = self.fixture.choose

    def ask(self, message, **data):
        return self.fixture.ask(message, **data)

    def test_composite_scopes_evidence_history_and_report(self):
        result = self.ask('2026年11月内科收入和外科门诊量分别是多少')
        self.assertEqual(result['status'], 'completed', result)
        self.assertEqual(result['values'], {'revenue': 400, 'outpatient': 1})
        children = result['subresults']
        self.assertEqual(len(children), 2)
        self.assertEqual([(child['plan']['metrics'], child['plan']['departments'], child['values'])
                          for child in children],
                         [(['revenue'], ['内科'], {'revenue': 400}),
                          (['outpatient'], ['外科'], {'outpatient': 1})])
        items = result['evidence']['items']
        self.assertEqual([(item['metric'], item['departments'], item['value']) for item in items],
                         [('revenue', ['内科'], 400), ('outpatient', ['外科'], 1)])
        self.assertEqual(len({item['id'] for item in items}), 2)
        self.assertTrue(all(item['citations'] for item in items), items)
        self.assertNotEqual(items[0]['citations'], items[1]['citations'])
        self.choose.assert_not_called()

        chat = result['chat_id']
        history = self.client.get('/chat/history/' + chat)
        self.assertEqual(history.status_code, 200)
        saved = history.json['runs'][0]
        self.assertEqual(saved['subresults'], children)
        self.assertEqual(saved['evidence'], result['evidence'])
        report = self.client.get('/chat/export_chat_report', query_string={'format': 'html', 'chat_id': chat})
        self.assertEqual(report.status_code, 200)
        page = report.get_data(as_text=True)
        for text in ('内科', '外科', '收入', '门诊人次', '400', 'E1', 'E2'):
            self.assertIn(text, page)
        other = self.fixture.login(2)
        self.assertEqual(other.get('/chat/history/' + chat).status_code, 404)
        self.assertEqual(other.get('/chat/export_chat_report',
                                   query_string={'format': 'html', 'chat_id': chat}).status_code, 404)

    def test_composite_followups_preserve_pairs(self):
        query = '2026年11月内科收入和外科门诊量分别是多少'
        first = self.ask(query)
        scoped = self.ask('只看外科', chat_id=first['chat_id'])
        self.assertEqual(scoped['status'], 'completed', scoped)
        self.assertEqual(scoped['values'], {'outpatient': 1})
        self.assertEqual(len(scoped['subresults']), 1)
        self.assertEqual(scoped['subresults'][0]['plan']['departments'], ['外科'])

        first = self.ask(query)
        moved = self.ask('改为2026年10月', chat_id=first['chat_id'])
        children = moved['subresults']
        self.assertEqual([(x['plan']['metrics'], x['plan']['departments'], x['plan']['start'])
                          for x in children],
                         [(['revenue'], ['内科'], '2026-10-01'),
                          (['outpatient'], ['外科'], '2026-10-01')])
        self.assertEqual(children[0]['values']['revenue'], 800)
        self.assertNotEqual(children[1]['plan']['departments'], ['内科'])
        self.choose.assert_not_called()

    def test_multiple_months_show_each_value_and_period(self):
        result = self.ask('2026年11月和2026年10月分别的收入是多少')
        self.assertEqual(result['status'], 'completed', result)
        children = result['subresults']
        self.assertEqual([(x['plan']['start'], x['values']['revenue']) for x in children],
                         [('2026-11-01', 600), ('2026-10-01', 1000)])
        items = result['evidence']['items']
        self.assertEqual([(x['period']['start'], x['value']) for x in items],
                         [('2026-11-01', 600), ('2026-10-01', 1000)])
        self.assertEqual(len({x['id'] for x in items}), 2)
        self.assertTrue(all(x['citations'] for x in items))
        self.choose.assert_not_called()

    def test_rank_share_and_quality_have_supported_values(self):
        rank = self.ask('2026年11月科室收入排名前2名')
        self.assertEqual(rank['status'], 'completed', rank)
        self.assertEqual(rank['values']['rank_revenue'],
                         [{'department': '内科', 'value': 400}, {'department': '外科', 'value': 200}])
        self.assertEqual(rank['tables'][0]['rows'], [[1, '内科', 400], [2, '外科', 200]])
        share = self.ask('2026年11月内科收入占全院收入的比例是多少')
        self.assertEqual(share['status'], 'completed', share)
        self.assertAlmostEqual(share['values']['share_revenue'], 400 / 600 * 100)
        self.assertEqual(share['tables'][0]['rows'][0][:3], ['内科', 400, 600])
        quality = self.ask('检查2026年11月收入数据质量')
        self.assertEqual(quality['status'], 'completed', quality)
        self.assertIn(quality['values']['quality_revenue'], ('attention', 'observed'))
        for result in (rank, share, quality):
            self.assertTrue(result['evidence']['items'], result)
        self.choose.assert_not_called()

    def test_clarification_preserves_question_and_contradictory_premise(self):
        self.fixture.amount(1200)
        pending = self.ask('为什么收入下降？')
        self.assertEqual(pending['status'], 'needs_input', pending)
        self.choose.assert_not_called()
        result = self.ask('2026年11月全院收入', chat_id=pending['chat_id'])
        self.assertEqual(result['status'], 'completed', result)
        self.assertEqual(result['values']['revenue'], 1400)
        self.assertTrue(result['plan']['investigate'])
        self.assertEqual(result['plan']['direction'], 'down')
        self.assertIn('不支持收入下降', result['answer'])
        self.assertEqual(result['react']['mode'], 'model')
        self.assertIn('不支持收入下降', self.choose.call_args.args[1]['premise'])
        self.assertNotIn('收入下降是由于', result['answer'])

    def test_modes_and_negative_constraints_are_respected(self):
        simple = self.ask('2026年11月收入')
        self.assertEqual(simple['values'], {'revenue': 600})
        self.assertNotIn('react', simple)
        direct = self.ask('为什么2026年11月全院收入环比下降了？', react_mode='off')
        self.assertEqual(direct['values'], {'revenue': 600})
        self.assertNotIn('react', direct)
        self.choose.assert_not_called()
        deep = self.ask('2026年11月收入', react_mode='deep')
        self.assertEqual(deep['react']['mode'], 'model')
        self.choose.assert_called_once()
        self.choose.reset_mock()
        rejected = self.ask('2026年11月别查收入')
        self.assertEqual(rejected['status'], 'needs_input', rejected)
        self.assertFalse(rejected.get('values'))
        restricted = self.ask('2026年11月内科收入和外科门诊量分别是多少，不要查外科')
        self.assertEqual(restricted['status'], 'needs_input', restricted)
        self.assertFalse(restricted.get('values'))
        self.choose.assert_not_called()


if __name__ == '__main__':
    unittest.main()

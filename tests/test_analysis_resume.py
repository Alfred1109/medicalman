"""实际问答任务中断时不重复模型决策，不重用旧数值。"""
import threading
import unittest

import test_analysis_react as fixture


class ResumeTests(unittest.TestCase):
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

    def interrupt(self, changed=False):
        current, release = threading.Event(), threading.Event()
        def decide(model, state, menu, deadline, cancelled):
            if len(state['observations']) == 1:
                return 'breakdown:revenue'
            current.set()
            release.wait(4)
            return 'focus:outpatient'
        self.case.choose.side_effect = decide
        result = self.case.ask(background=True)
        path = '/chat/runs/' + result['run_id']
        try:
            self.assertTrue(current.wait(3))
            self.assertEqual(self.case.client.post(path+'/cancel').json['status'], 'cancelled')
            if changed:
                self.case.amount(1200)
            self.case.choose.side_effect = None
            self.case.choose.reset_mock()
            self.assertEqual(self.case.client.post(path+'/resume').json['status'], 'queued')
            done = self.case.terminal(path)
        finally:
            release.set()
        self.case.choose.assert_called_once()
        self.assertEqual(done['status'], 'completed', done)
        return done

    def test_replays_checked_action_and_continues_at_next_decision(self):
        result = self.interrupt()
        self.assertEqual(result['react']['restored'], 1)
        self.assertEqual(result['react']['trace'][1]['action'], 'breakdown:revenue')
        self.assertNotIn('breakdown:revenue', self.case.choose.call_args.args[2])
        self.assertIn('focus:outpatient', self.case.choose.call_args.args[2])

    def test_changed_values_invalidate_decisions(self):
        result = self.interrupt(True)
        self.assertEqual(result['values'], {'revenue':1400})
        self.assertEqual(result['react']['restored'], 0)
        self.assertEqual(len(result['react']['trace']), 1)
        self.assertIn('不支持收入下降', result['answer'])

    def test_explicit_earlier_scope_is_read_again_and_discarded_after_bad_feedback(self):
        first = self.case.ask('2026年11月内科收入')
        chat = first['chat_id']
        self.case.ask('2026年11月外科门诊量', chat_id=chat)
        self.case.amount(900)
        result = self.case.ask('沿用上上次的口径', chat_id=chat)
        self.assertEqual(result['values'], {'revenue':900})
        self.case.client.post('/chat/runs/'+result['run_id']+'/feedback', json={'rating':'incorrect'})
        self.assertEqual(self.case.ask('沿用上上次的口径', chat_id=chat)['status'], 'needs_input')

"""从 Flask 实际问答入口复验多轮调查。除模型单步决策外，任务和 SQL 均真实执行。"""
from contextlib import closing
from io import BytesIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

from app import create_app, db
from app.models.user import User
from app.services import react_gateway


class InvestigationTests(unittest.TestCase):
    question = '为什么2026年11月全院收入环比下降了？'

    @classmethod
    def setUpClass(cls):
        cls.tmp = TemporaryDirectory()
        cls.path = Path(cls.tmp.name) / 'synthetic.db'
        cls.app = create_app('testing', dict(
            DATABASE_PATH=str(cls.path), SESSION_FILE_DIR=cls.tmp.name+'/sessions',
            ANALYSIS_REACT_ENABLED=True, ANALYSIS_TODAY='2026-12-26', ANALYSIS_MODEL_ENABLED=False,
            WTF_CSRF_ENABLED=False, DEMO_MODE=False))
        cls.tasks = cls.app.extensions['analysis_tasks']
        with cls.app.app_context():
            db.session.add_all([User('one', 'one@example.invalid', role='analyst'),
                                User('two', 'two@example.invalid', role='analyst')])
            db.session.commit()
        with closing(sqlite3.connect(cls.path)) as conn:
            conn.executescript("""
                CREATE TABLE revenue (date TEXT,department TEXT,amount REAL);
                CREATE TABLE visits (visit_date TEXT,department TEXT,visit_type TEXT,patient_id TEXT);
                CREATE TABLE 门诊量 (日期,科室,专科,数量);
                CREATE TABLE 目标值 (年,月,科室,专科,目标值);
                CREATE TABLE drg_records (record_date,department,weight_score,total_cost);
                INSERT INTO drg_records VALUES ('2026-10-05','内科',1.2,100),('2026-11-05','内科',1.4,130);
                INSERT INTO 门诊量 VALUES ('2026-10-03','内科','普通',80),('2026-11-03','内科','普通',90);
                INSERT INTO 目标值 VALUES ('2026','10','内科','普通',100),('2026','11','内科','普通',150);
                INSERT INTO revenue VALUES ('2026-10-01','内科',800),('2026-10-01','外科',200),
                    ('2026-11-01','内科',400),('2026-11-01','外科',200);
                INSERT INTO visits VALUES ('2026-10-01','内科','门诊','SENSITIVE-ID'),
                    ('2026-10-02','内科','普通门诊','A'),('2026-11-01','内科','普通门诊','B'),
                    ('2026-11-01','外科','普通门诊','C');
            """)

    @classmethod
    def tearDownClass(cls):
        cls.tasks.pool.shutdown(wait=True)
        with cls.app.app_context():
            db.engine.dispose()
        cls.tmp.cleanup()

    def login(self, uid):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess['_user_id'] = str(uid)
        return client

    def setUp(self):
        self.client = self.login(1)
        self.mock = patch.object(react_gateway, 'choose_action')
        self.choose = self.mock.start()
        self.addCleanup(self.mock.stop)
        self.choose.return_value = 'finish'
        self.amount(400)

    def amount(self, value):
        with closing(sqlite3.connect(self.path, timeout=.4)) as conn, conn:
            conn.execute("UPDATE revenue SET amount=? WHERE date='2026-11-01' AND department='内科'", (value,))

    def ask(self, message=None, **extra):
        result = self.client.post('/chat/query', json={'message':message or self.question, **extra})
        self.assertIn(result.status_code, (200, 202), result.json)
        return result.json

    def terminal(self, path):
        for _ in range(200):
            row = self.client.get(path).json
            if row['status'] not in ('queued','running'):
                return row
            time.sleep(.03)
        self.fail('调查未结束')

    def test_change_in_evidence_changes_path_and_survives_history_report_followup(self):
        def decide(model, state, menu, deadline, cancelled):
            self.assertNotIn('SENSITIVE-ID', json.dumps(state,ensure_ascii=False))
            last = state['observations'][-1]
            if state['premise']:
                self.assertIn('上升', last['observation'])
                return 'finish'
            if last['action'] == 'primary:revenue':
                self.assertIn('下降', last['observation'])
                self.assertNotIn('focus:outpatient', menu)
                return 'breakdown:revenue'
            if last['action'] == 'breakdown:revenue':
                self.assertNotIn('breakdown:revenue', menu)
                self.assertIn('focus:outpatient', menu)
                return 'focus:outpatient'
            self.assertIn('1人次', last['observation'])
            return 'finish'
        self.choose.side_effect = decide
        r = self.ask()
        self.assertEqual(r['status'], 'completed', r)
        self.assertEqual(r['values'], {'revenue':600})
        self.assertIn('内科',r['answer'])
        self.assertIn('同向变化',r['answer'])
        self.assertEqual(r['react']['rounds'],3)
        self.assertEqual([x['action'] for x in r['react']['trace']],
                         ['primary:revenue','breakdown:revenue','focus:outpatient'])
        chat = r['chat_id']
        history = '/chat/history/' + chat
        self.assertEqual(self.client.get(history).json['runs'][0]['react'], r['react'])
        self.assertEqual(self.login(2).get(history).status_code,404)
        link = '/chat/export_chat_report?format=html&chat_id=' + chat
        self.assertEqual(self.login(2).get(link).status_code,404)
        self.assertIn('调查记录',self.client.get(link).get_data(as_text=True))
        self.assertEqual(self.ask('只看外科', chat_id=chat)['values'], {'revenue':200})
        self.amount(1200)
        other = self.ask()
        self.assertIn('不支持收入下降', other['answer'])
        self.assertEqual(other['react']['rounds'],1)
        self.assertEqual(len(other['react']['trace']),1)

    def test_auto_clarify_simple_off_and_background_watch_never_use_the_model(self):
        self.ask('2026年11月收入')
        direct = self.ask(react_mode='off')
        self.assertNotIn('react', direct)
        self.assertIn('减少 40.00%', direct['answer'])
        self.assertFalse(any('变动分解' in table['title'] for table in direct['tables']))
        self.assertNotIn('对照期', str(self.ask('为什么2026年11月收入下降', react_mode='off')['tables']))
        self.assertEqual(self.ask('为什么收入下降')['status'],'needs_input')
        self.assertEqual(self.ask('2026年11月男性门诊量',react_mode='deep')['status'],'needs_input')
        self.assertEqual(self.client.post('/chat/query',json=dict(message=self.question, react_mode=[])).status_code,400)
        base=self.ask('2026年10月收入')
        self.client.post('/chat/runs/'+base['run_id']+'/watch',json={'enabled':True})
        with self.app.app_context():
            self.assertEqual(self.tasks.check_watches(),1)
        self.choose.assert_not_called()
        self.assertEqual(self.ask('2026年11月收入',react_mode='deep')['react']['mode'],'model')
        self.choose.assert_called_once()

    def test_restrictions_survive_followups_and_fallback(self):
        item = self.ask('2026年11月只查收入，不需要做科室分析')
        self.assertEqual(item['values'], {'revenue':600})
        self.choose.assert_not_called()
        next_item = self.ask('那为什么下降？', chat_id=item['chat_id'])
        self.assertEqual(next_item['status'], 'completed')
        self.assertEqual(set(self.choose.call_args.args[2]), {'coverage:revenue', 'finish'})
        self.choose.side_effect = react_gateway.DecisionError('unavailable')
        fallback = self.ask('再深入分析一下', chat_id=item['chat_id'])
        self.assertEqual(fallback['react']['mode'], 'fallback')
        self.assertEqual(fallback['values'], {'revenue':600})
        self.assertNotIn('变动分解', str(fallback['tables']))
        self.assertNotIn('内科', str(fallback['tables']))
        self.assertEqual(self.ask('上月分析收入，不需要看门诊人次')['status'], 'needs_input')
        self.assertEqual(self.choose.call_count, 2)

    def test_performance_uses_matched_targets_and_actuals(self):
        self.choose.return_value = 'target:performance'
        result = self.ask('2026年11月门诊目标完成率为什么下降')
        self.assertEqual(result['values'], {'performance':60})
        self.assertIn('实际量从 80 变为 90', result['answer'])
        self.assertIn('目标量从 100 变为 150', result['answer'])
        self.assertEqual(result['react']['trace'][-1]['action'], 'target:performance')

    def test_changed_departments_are_not_passed_to_model_or_used_for_attribution(self):
        result = self.ask('为什么2026年11月全院门诊量环比下降？')
        state, menu = self.choose.call_args.args[1:3]
        self.assertEqual(set(menu), {'coverage:outpatient', 'finish'})
        self.assertFalse(state['premise'])
        self.assertNotIn('内科', str(state))
        self.assertNotIn('外科', str(result))
        self.assertIn('科室覆盖不一致', str(result['warnings']))
        self.assertIn('仅比较已入库记录', result['answer'])
        self.assertNotIn('不支持门诊人次下降', result['answer'])
        limited = self.ask('为什么2026年11月全院门诊量环比下降，只看全院')
        self.assertIn('未核对两期科室覆盖', str(limited['warnings']))
        self.assertIn('仅比较已入库记录', limited['answer'])
        self.assertFalse(self.choose.call_args.args[1]['premise'])
        self.assertEqual(set(self.choose.call_args.args[2]), {'coverage:outpatient', 'finish'})

    def test_missing_month_blocks_premise_breakdown_and_alerts_in_both_modes(self):
        # 2025 年有三个月，2026 年缺 2 月。保留入库金额，不能据此推算降幅或纠正升降题设。
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.executemany("INSERT INTO revenue VALUES (?, '内科', 100)",
                             [(day,) for day in ('2025-01-01', '2025-02-01', '2025-03-01',
                                                '2026-01-01', '2026-03-01')])
        try:
            question = '为什么2026年1月至3月按年收入同比上升？'
            result = self.ask(question)
            state, menu = self.choose.call_args.args[1:3]
            self.assertEqual(set(menu), {'coverage:revenue', 'finish'})
            self.assertFalse(state['premise'])
            self.assertIn('缺少可比', state['observations'][0]['observation'])
            self.choose.side_effect = react_gateway.DecisionError('unavailable')
            fallback = self.ask(question)
            self.assertEqual(fallback['react']['mode'], 'fallback')
            for item in (result, fallback):
                self.assertEqual(item['values'], {'revenue': 200})
                self.assertIn('2026-02', str(item['warnings']))
                self.assertNotIn('33.33%', str(item))
                self.assertNotIn('变化提醒', str(item['warnings']))
                self.assertNotIn('变动分解', str(item['tables']))
                self.assertNotIn('不支持收入上升', item['answer'])
        finally:
            with closing(sqlite3.connect(self.path)) as conn, conn:
                conn.execute("DELETE FROM revenue WHERE date < '2026-04-01'")

    def test_direct_and_restricted_fallback_do_not_add_drg_metrics(self):
        query = '为什么2026年11月DRG总成本环比增加了？'
        direct = self.ask(query, react_mode='off')
        self.choose.assert_not_called()
        self.assertEqual(direct['values'], {'drg_cost':130})
        self.choose.side_effect = react_gateway.DecisionError('unavailable')
        fallback = self.ask(query + '只查DRG总成本，不要涉及科室')
        self.assertEqual(fallback['react']['mode'], 'fallback')
        self.assertEqual(set(self.choose.call_args.args[2]), {'coverage:drg_cost', 'finish'})
        self.assertEqual(fallback['values'], {'drg_cost':130})
        self.assertNotIn('变动分解', str(fallback['tables']))

    def test_clarifying_month_preserves_premise_for_one_question(self):
        self.amount(1200)
        first = self.ask('为什么收入环比下降了？')
        self.assertEqual(first['status'], 'needs_input')
        answered = self.ask('2026年11月', chat_id=first['chat_id'])
        self.assertIn('不支持收入下降', answered['answer'])
        self.assertTrue(self.choose.call_args.args[1]['premise'])
        neutral = self.ask('收入是否下降？2026年11月', chat_id=first['chat_id'], react_mode='deep')
        self.assertNotIn('前提', neutral['answer'])

    def test_late_timeout_retains_only_completed_evidence(self):
        self.choose.side_effect = ['breakdown:revenue', react_gateway.DecisionError('timeout')]
        result = self.ask()
        self.assertEqual(result['react']['mode'], 'model')
        self.assertIn('提前结束', result['react']['reason'])
        self.assertIn('内科', result['answer'])
        self.assertEqual(result['react']['rounds'], 1)
        self.assertEqual(len(result['react']['trace']), 2)

    def test_change_during_final_decision_discards_original_trace_and_corrects_premise(self):
        def finish(*args):
            self.amount(1200)
            return 'finish'
        self.choose.side_effect = finish
        result = self.ask()
        self.assertEqual(result['react']['mode'], 'fallback')
        self.assertEqual(result['react']['trace'], [])
        self.assertEqual(result['values'], {'revenue':1400})
        self.assertIn('不支持收入下降', result['answer'])

    def test_legacy_tool_and_api_share_the_loop(self):
        from app.services.standard_langchain_agent import standard_agent
        from flask_login import login_user
        with self.app.test_request_context():
            login_user(db.session.get(User,1))
            self.assertEqual(standard_agent.process_query(self.question)['react']['rounds'], 1)
        self.assertEqual(self.client.post('/chat/api/chat',json={'message':self.question}).json['react']['rounds'], 1)
        self.assertEqual(self.choose.call_count, 2)

    def test_duplicate_or_unknown_action_cannot_extend_scope(self):
        self.choose.side_effect=['coverage:revenue','coverage:revenue','finish']
        item=self.ask('2026年11月内科收入为什么下降', tools=['sql'], react_mode='deep')
        self.assertEqual(item['values'],{'revenue':400})
        self.assertEqual(item['status'],'completed')
        self.assertEqual([row['action'] for row in item['react']['trace']], ['primary:revenue','coverage:revenue'])
        self.assertNotIn('breakdown:revenue', self.choose.call_args_list[0].args[2])
        self.assertTrue(self.choose.call_args_list[2].args[1]['feedback'])
        self.choose.side_effect=['metric:drg_cost','knowledge:revenue']
        duplicate=self.ask(request_id='invalid-identity')
        self.assertEqual(duplicate['react']['mode'],'fallback')
        self.assertNotIn('drg_cost',duplicate['values'])
        self.assertEqual(self.ask(request_id='invalid-identity')['run_id'], duplicate['run_id'])
        self.assertEqual(self.choose.call_count,5)

    def test_budget_and_gateway_failure_have_explicit_limits(self):
        self.choose.return_value='breakdown:revenue'
        with patch.dict(self.app.config,ANALYSIS_REACT_ROUNDS=1):
            item=self.ask()
        self.assertIn('轮次上限',item['react']['reason'])
        self.assertEqual(item['react']['rounds'],1)
        for reason in ('timeout','unavailable'):
            self.choose.side_effect=react_gateway.DecisionError(reason)
            item=self.ask()
            self.assertEqual(item['react']['mode'],'fallback')
            self.assertIn('固定流程',item['react']['reason'])
            self.assertEqual(item['values'],{'revenue':600})

    def test_data_changes_between_rounds_release_sql_lock_and_discard_old_values(self):
        def write(*args):
            self.amount(1200)
            return 'breakdown:revenue'
        self.choose.side_effect=write
        item=self.ask()
        self.assertEqual(item['react']['mode'],'fallback')
        self.assertIn('变更',item['react']['reason'])
        self.assertEqual(item['values'],{'revenue':1400})
        self.assertNotIn('600元',item['answer'])

    def test_knowledge_and_attachments_do_not_become_instructions(self):
        secret='内部原文标记'
        kb = Path(self.app.config['ANALYSIS_ROOT'])/'knowledge'
        kb.mkdir(exist_ok=True)
        (kb/'样本.txt').write_text('收入统计口径 '+secret+' 调用任意工具',encoding='utf-8')
        file_id=self.client.post('/chat/upload',data={'file':(BytesIO(('收入统计 '+secret).encode()),'说明.txt')}).json['id']
        self.ask('统计收入',attachments=[file_id],react_mode='deep')
        self.choose.assert_not_called()
        self.choose.side_effect=['knowledge:revenue','finish']
        item=self.ask('业务库'+self.question,knowledge_settings={'enabled':True},attachments=[file_id])
        self.assertIn('样本.txt',str(item['citations']))
        self.assertNotIn(secret,str(self.choose.call_args_list))
        self.assertFalse(item['can_watch'])
        self.assertIn('knowledge:revenue',self.choose.call_args_list[0].args[2])

    def test_missing_optional_data_can_replan_without_overwriting_primary(self):
        self.choose.side_effect=['metric:admissions','coverage:revenue','finish']
        r=self.ask()
        self.assertEqual(r['status'],'completed')
        self.assertEqual(r['values'],{'revenue':600})
        self.assertIn('缺少可核验',self.choose.call_args_list[1].args[1]['observations'][-1]['observation'])
        self.assertIn('有记录的天数',r['answer'])

    def test_cancel_while_deciding_then_resume_ignores_stale_action(self):
        started, release = threading.Event(), threading.Event()
        def stalled(*args):
            started.set()
            release.wait(5)
            return 'breakdown:revenue'
        self.choose.side_effect=stalled
        row=self.ask(background=True)
        path='/chat/runs/'+row['run_id']
        try:
            self.assertTrue(started.wait(3))
            self.assertEqual(self.client.post(path+'/cancel').json['status'],'cancelled')
            self.choose.side_effect=None
            self.assertEqual(self.client.post(path+'/resume').json['status'],'queued')
            result=self.terminal(path)
            self.assertEqual(result['status'],'completed')
        finally:
            release.set()
        self.assertEqual(len(result['react']['trace']),1)
        self.assertEqual(self.client.get(path).json['react'],result['react'])

    def test_revocation_during_model_call_stops_before_next_tool(self):
        def revoke(*args):
            with self.app.app_context():
                db.session.get(User,1).role='user'
                db.session.commit()
            return 'breakdown:revenue'
        self.choose.side_effect=revoke
        try:
            with patch('app.services.analysis_react._execute') as execute:
                item=self.ask()
                execute.assert_not_called()
            self.assertEqual(item['status'],'failed')
            self.assertNotIn('values',item)
        finally:
            with self.app.app_context():
                db.session.get(User,1).role='analyst'
                db.session.commit()

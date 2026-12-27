"""通过 Flask 入口校验业务数据、异步任务和授权。只使用临时合成数据库。"""
from contextlib import closing
from io import BytesIO
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

from app import create_app, db
from app.models.user import User
from app.services import analysis_tasks
from app.services.metrics import METRICS, METRIC_VERSION, metric_catalog


class Integration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = TemporaryDirectory()
        cls.path = Path(cls.temp.name) / 'medical.db'
        with closing(sqlite3.connect(cls.path)) as conn:
            conn.executescript("""
                CREATE TABLE visits(visit_date TEXT, department TEXT, patient_id TEXT, visit_type TEXT);
                CREATE TABLE revenue(date TEXT, department TEXT, amount REAL, revenue_type TEXT);
                INSERT INTO revenue VALUES ('2026-10-01','内科',100,'药品'),('2026-10-02','外科',200,'检查'),
                    ('2026-11-03','外科',600,'检查');
            """)
        cls.app = create_app('testing', dict(DATABASE_PATH=str(cls.path),
            SESSION_FILE_DIR=str(cls.path.parent / 'sessions'), ANALYSIS_TODAY='2026-12-26',
            ANALYSIS_MODEL_ENABLED=False, WTF_CSRF_ENABLED=False, DEMO_MODE=False))
        cls.tasks = cls.app.extensions['analysis_tasks']
        with closing(sqlite3.connect(cls.path)) as conn:
            cls.startup = (conn.execute('SELECT COUNT(*) FROM visits').fetchone()[0],
                           conn.execute('SELECT SUM(amount) FROM revenue').fetchone()[0])
            conn.executescript("""
                INSERT INTO visits VALUES ('2026-10-01','内科','p1','普通门诊'),
                    ('2026-10-02','内科','p1','门诊'),('2026-10-02','外科','p2','急诊');
                CREATE TABLE drg_records(record_date TEXT, department TEXT, weight_score REAL, total_cost REAL);
                INSERT INTO drg_records VALUES ('2026-10-01','内科',1.2,300);
                CREATE TABLE 门诊量(日期 TEXT,科室 TEXT,专科 TEXT,数量 REAL);
                CREATE TABLE 目标值(年 TEXT,月 TEXT,科室 TEXT,专科 TEXT,目标值 REAL);
                INSERT INTO 门诊量 VALUES ('2026-10-01','内科','普通',1),('2026-10-02','外科','普通',19);
                INSERT INTO 目标值 VALUES ('2026','10','内科','普通',1),('2026','10','外科','普通',99);
            """)
        with cls.app.app_context():
            for name in ('admin', 'analyst', 'user'):
                db.session.add(User(name, name + '@example.invalid', role=name))
            db.session.commit()

    @classmethod
    def tearDownClass(cls):
        cls.tasks.pool.shutdown(wait=True)
        with cls.app.app_context():
            db.engine.dispose()
        cls.temp.cleanup()

    def setUp(self):
        self.client = self.auth(1)

    def auth(self, uid):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess['_user_id'] = str(uid)
            sess['user_id'] = uid
            sess['_fresh'] = True
        return client

    def ask(self, message, **data):
        res = self.client.post('/chat/query', json=dict(message=message, **data))
        self.assertIn(res.status_code, (200, 202), res.data[:500])
        return res.get_json()

    def terminal(self, path):
        for _ in range(200):
            run = self.client.get(path).get_json()
            if run['status'] not in ('running', 'queued'):
                return run
            time.sleep(.025)
        self.fail('异步任务未结束')

    def test_metric_directory_uses_live_catalog_and_only_queries_on_request(self):
        catalog = metric_catalog()
        self.assertEqual(set(catalog), set(METRICS))
        with patch('app.routes.analytics_routes.get_db_connection') as source:
            for key, item in catalog.items():
                response = self.client.get('/analytics/metrics', query_string={'metric': key})
                self.assertEqual(response.status_code, 200)
                page = response.get_data(as_text=True)
                self.assertIn(METRICS[key]['definition'], page)
                self.assertIn(item['formula'], page)
                self.assertIn(item['denominator'] or '不适用', page)
                self.assertIn('口径 v' + METRIC_VERSION, page)
                self.assertIn('尚未核查', page)
            source.assert_not_called()

    def test_metric_inspection_access_scope_and_failed_input(self):
        path = '/analytics/metrics'
        params = dict(metric='revenue', start_date='2026-10-01', end_date='2026-11-30', inspect=1)
        self.assertEqual(self.app.test_client().get(path, query_string=params).status_code, 302)
        self.assertEqual(self.auth(3).get(path, query_string=params).status_code, 403)
        for uid in [1, 2]:
            response = self.auth(uid).get(path, query_string=params)
            page = response.get_data(as_text=True)
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.cache_control.no_store)
            self.assertIn('900 元', page)
            self.assertIn('各月有记录的科室范围不同', page)
            self.assertNotIn('scope_members', page)
            self.assertNotIn('外科', page)
        with patch('app.routes.analytics_routes.get_db_connection') as source:
            for change in [dict(start_date='2026-12-01'), dict(end_date='2026-02-30'),
                           dict(end_date='2026-12-27'), dict(metric='unknown')]:
                res = self.client.get(path, query_string={**params, **change})
                self.assertEqual(res.status_code, 400)
                self.assertIn('id="quality-error"', res.get_data(as_text=True))
            source.assert_not_called()

    def test_startup_safeguards_and_absent_finance(self):
        self.assertEqual(self.startup, (0, 900))
        res = self.client.post('/analytics/api/finance/summary',
                               json=dict(start_date='2026-10-01', end_date='2026-10-31'))
        self.assertEqual(res.status_code, 404)
        self.assertFalse(res.json['success'])
        self.assertEqual(self.ask('2026年10月利润')['status'], 'no_data')
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertFalse(conn.execute("SELECT 1 FROM sqlite_master WHERE name='finance_summary'").fetchone())
        self.assertNotEqual(self.app.test_cli_runner().invoke(args=['seed-demo']).exit_code, 0)

    def test_access_and_sql(self):
        guest = self.app.test_client()
        for path in ['/chat/history', '/api/dashboard/metrics', '/api/data', '/analytics/api/financial/analysis']:
            self.assertEqual(guest.get(path).status_code, 401, path)
            self.assertEqual(self.auth(3).get(path).status_code, 403, path)
        self.assertEqual(self.auth(3).get('/chat/').status_code, 403)
        self.assertEqual(guest.post('/chat/query', json={}).status_code, 401)
        for query in ['DELETE FROM revenue', 'SELECT * FROM users', 'SELECT patient_id FROM visits', 'PRAGMA table_info(users)']:
            self.assertEqual(self.client.post('/api/execute-sql', json={'sql':query}).status_code, 400)
        for query in ['SELECT COUNT(*) FROM revenue','SELECT SUM(amount) FROM revenue','SELECT 年,月 FROM 目标值']:
            self.assertTrue(self.client.post('/api/execute-sql', json={'sql':query}).json.get('success'), query)

    def test_role_grant_revoke_and_csrf(self):
        runner = self.app.test_cli_runner()
        client = self.auth(3)
        try:
            self.assertEqual(runner.invoke(args=['analysis-role','user','analyst']).exit_code, 0)
            self.assertEqual(client.get('/chat/history').status_code, 200)
            with patch.dict(self.app.config, WTF_CSRF_ENABLED=True):
                self.assertEqual(client.post('/chat/query', json={'message':'上月收入'}).status_code, 400)
        finally:
            self.assertEqual(runner.invoke(args=['analysis-role','user','user']).exit_code, 0)
        self.assertEqual(client.get('/chat/history').status_code, 403)

    def test_gold_opposite_amounts_same_counts(self):
        for amount, expected in [(600, '增加 100.00%'), (150, '减少 50.00%')]:
            try:
                with closing(sqlite3.connect(self.path)) as conn, conn:
                    conn.execute("UPDATE revenue SET amount=? WHERE date='2026-11-03'", (amount,))
                result = self.ask('2026年10月至11月每月收入')
                self.assertTrue(result['success'], result)
                self.assertIn(expected, result['answer'])
                self.assertEqual(result['values']['revenue'], 300 + amount)
                self.assertEqual([p['value'] for p in result['charts'][0]['points']], [300,amount])
                self.assertIn('revenue', result['citations'][0])
            finally:
                with closing(sqlite3.connect(self.path)) as conn, conn:
                    conn.execute("UPDATE revenue SET amount=600 WHERE date='2026-11-03'")

    def test_shared_entrances_and_plans(self):
        for path in ['/api/analyze', '/chat/api/chat', '/analytics/api/test-langchain', '/test_chat/query']:
            res = self.client.post(path, json={'query':'2026年10月门诊量和门诊人数和总就诊量'})
            self.assertEqual(res.json['values'], dict(outpatient=2, outpatient_patients=1, visits=3))
        result = self.ask('2026年10月收入、DRG总成本和门诊目标完成率')
        self.assertEqual(result['values'], dict(revenue=300, drg_cost=300, performance=20))
        self.assertEqual(len(result['citations']), 3)
        self.assertTrue(result['success'])
        self.assertEqual(self.ask('2026年10月男性门诊量')['status'], 'needs_input')
        self.assertEqual(self.ask('2026年10月手术量和收入')['status'], 'no_data')
        self.assertEqual(self.ask('2025年10月门诊量')['status'], 'no_data')
        self.assertEqual(self.ask('2026年10月收入', _plan={'metrics':['profit']})['values'], {'revenue':300})

    def test_history_feedback_idempotence_and_evidence(self):
        result = self.ask('收入', request_id='ask-once')
        self.assertEqual(result['status'], 'needs_input')
        self.assertEqual(self.ask('收入', request_id='ask-once')['run_id'], result['run_id'])
        self.assertEqual(self.client.post('/chat/query', json=dict(message='门诊量', request_id='ask-once')).status_code,409)
        chat = result['chat_id']
        self.assertEqual(self.ask('2026年10月', chat_id=chat)['values'], {'revenue':300})
        item = self.ask('只看外科', chat_id=chat)
        self.assertEqual(item['values'], {'revenue':200})
        path = '/chat/runs/' + item['run_id']
        history = '/chat/history/' + chat
        export = '/chat/export_chat_report?format=html&chat_id=' + chat
        other = self.auth(2)
        for endpoint in (history, export, path):
            self.assertEqual(other.get(endpoint).status_code,404)
        self.assertEqual(other.delete(history).status_code, 404)
        self.assertEqual(other.post(path+'/feedback',json={'rating':'useful'}).status_code,404)
        self.assertEqual(other.post('/chat/query',json={'chat_id':chat,'message':'收入'}).status_code,404)
        self.assertEqual(len(self.client.get(history).json['runs']),3)
        report = self.client.get(export)
        self.assertEqual(report.content_type, 'text/html; charset=utf-8')
        self.assertIn('revenue', report.get_data(as_text=True))
        self.client.post(path+'/feedback',json={'rating':'useful'})
        self.assertEqual(self.ask('按上次有帮助的口径')['values'], {'revenue':200})
        self.client.post(path+'/feedback',json={'rating':'incorrect'})
        self.assertEqual(self.ask('按上次有帮助的口径')['status'], 'needs_input')
        self.assertEqual(self.ask('只看内科', chat_id=chat)['status'], 'needs_input')
        self.assertEqual(self.client.delete(history).status_code,200)
        self.assertEqual(self.client.get(path).status_code,404)

    def test_stop_restart_and_stale_attempt(self):
        entered, release = threading.Event(), threading.Event()
        original = analysis_tasks.analyze
        def blocked(*args):
            entered.set()
            release.wait(6)
            return original(*args)
        try:
            with patch.object(analysis_tasks, 'analyze', blocked):
                item = self.ask('2026年10月收入', background=True)
                path = '/chat/runs/' + item['run_id']
                self.assertTrue(entered.wait(4))
                self.assertEqual(self.client.delete('/chat/history/'+item['chat_id']).status_code,409)
                self.assertEqual(self.client.post('/chat/query', json={'chat_id':item['chat_id'],'message':'收入'}).status_code,409)
                self.assertEqual(self.client.post(path+'/cancel').json['status'], 'cancelled')
            self.assertEqual(self.client.post(path+'/resume').json['status'],'queued')
            self.assertEqual(self.terminal(path)['values'], {'revenue':300})
        finally:
            release.set()
        self.assertEqual(self.client.post(path+'/resume').status_code,409)
        self.assertTrue(self.client.get(path).json['success'])

    def test_expired_worker(self):
        row, _ = self.tasks.store.create(1, 'expired', dict(message='2026年10月收入'))
        with self.tasks.store.connection(True) as conn:
            conn.execute('UPDATE runs SET lease=0 WHERE id=?',(row['id'],))
        self.assertEqual(self.tasks.store.get(1, row['id'])['status'], 'queued')
        self.assertTrue(self.tasks.store.advance(row, 'running', []))
        with self.tasks.store.connection(True) as conn:
            conn.execute('UPDATE runs SET lease=0 WHERE id=?',(row['id'],))
        path = '/chat/runs/'+row['id']
        self.assertEqual(self.client.get(path).json['status'], 'failed')
        self.client.post(path+'/resume')
        self.assertEqual(self.terminal(path)['status'], 'completed')

    def test_opt_in_monthly_review(self):
        result = self.ask('2026年10月收入')
        path = '/chat/runs/' + result['run_id']
        self.assertFalse(result['watching'])
        with self.app.app_context():
            self.assertEqual(self.tasks.check_watches(),0)
        self.assertTrue(self.client.post(path+'/watch',json={'enabled':True}).json['watching'])
        with self.app.app_context():
            self.assertEqual(self.tasks.check_watches(),1)
            self.assertEqual(self.tasks.check_watches(),0)
        runs = self.client.get('/chat/history/'+result['chat_id']).json['runs']
        self.assertEqual(len(runs),2)
        self.assertIn('变化提醒',str(runs[-1]['warnings']))
        self.assertFalse(runs[-1]['can_watch'])
        self.assertEqual(runs[-1]['values']['revenue'], 600)
        try:
            with closing(sqlite3.connect(self.path)) as conn, conn:
                conn.execute("INSERT INTO revenue VALUES ('2026-11-30','内科',50,'检查')")
            with self.app.app_context():
                self.assertEqual(self.tasks.check_watches(),1)
                self.assertEqual(self.tasks.check_watches(),0)
            runs = self.client.get('/chat/history/'+result['chat_id']).json['runs']
            self.assertEqual(runs[-1]['values']['revenue'], 650)
            self.assertIn('修订',runs[-1]['query'])
        finally:
            with closing(sqlite3.connect(self.path)) as conn, conn:
                conn.execute("DELETE FROM revenue WHERE date='2026-11-30'")
        res = self.client.post(path+'/feedback', json={'rating':'incorrect'})
        self.assertFalse(res.json['watching'])

    def test_upload_knowledge_and_report(self):
        res = self.client.post('/chat/upload',data={'file':(BytesIO('金额\n100\n20\n'.encode()),'费用.csv')})
        self.assertEqual(res.status_code,201,res.data)
        file_id = res.json['id']
        other = self.auth(2)
        self.assertEqual(other.post('/chat/query',json=dict(message='汇总',attachments=[file_id])).status_code,400)
        item = self.ask('汇总金额',attachments=[file_id])
        self.assertIn('120.00',item['answer'])
        self.assertTrue(item['citations'])
        self.assertFalse(item['can_watch'])
        self.client.delete('/chat/history/'+item['chat_id'])
        self.assertEqual(self.client.delete('/chat/uploads/'+file_id).status_code,400)
        kb = Path(self.app.config['ANALYSIS_ROOT'])/'knowledge'
        kb.mkdir(exist_ok=True)
        (kb/'试验.txt').write_text('本院月报每月第五个工作日归档。', encoding='utf-8')
        item = self.ask('月报归档',knowledge_settings={'enabled':True})
        self.assertIn('第五个工作日', item['answer'])
        self.assertIn('试验.txt',item['citations'][0])
        item = self.ask('海洋生物',knowledge_settings={'enabled':True})
        self.assertEqual(item['status'], 'no_data')

    def test_model_suggestion_not_execution(self):
        with patch('app.services.analysis_agent.requests.post') as post:
            query = '2026年10月赚了多少'
            self.assertEqual(self.ask(query)['status'],'needs_input')
            post.assert_not_called()
            with patch.dict(self.app.config, ANALYSIS_MODEL_ENABLED=True), patch.dict(os.environ,
                    VOLCENGINE_API_URL='http://127.0.0.1:1/mock', VOLCENGINE_MODEL='fixture'):
                post.return_value.json.return_value={'choices':[{'message':{'content':'{"metric":"revenue"}'}}]}
                item = self.ask(query)
                self.assertEqual(item['status'],'needs_input')
                self.assertEqual(item['values'],{})
                self.assertEqual(self.ask('确认指标',chat_id=item['chat_id'])['values'],{'revenue':300})
                post.return_value.json.return_value={'choices':[{'message':{'content':'{"sql":"SELECT 1"}'}}]}
                self.assertEqual(self.ask(query)['status'],'needs_input')
                post.return_value.json.return_value={}
                self.assertEqual(self.ask(query)['status'],'failed')

    def test_register_login_via_csrf_and_explicit_role(self):
        import re
        client = self.app.test_client()
        def headers(path):
            page = client.get(path).data
            token = re.search(b'name="csrf-token" content="([^"]+)"', page)
            self.assertIsNotNone(token)
            return {'X-CSRFToken': token.group(1).decode()}

        # 固定测试验证码，仅用于隔离的 Flask 测试实例。
        with patch.dict(self.app.config, WTF_CSRF_ENABLED=True), patch(
                'app.routes.auth_routes.generate_captcha',return_value=('AB12',b'fixture')):
            form = dict(username='fixture',email='fixture@example.invalid',password='LocalTest!123',
                        role='admin',captcha='AB12')
            auth_headers = headers('/auth/register')
            self.assertEqual(client.post('/auth/register',json=form,headers=auth_headers).status_code,400)
            client.get('/auth/captcha')
            res = client.post('/auth/register', json=form, headers=auth_headers)
            self.assertTrue(res.json['success'], res.data)
            headers2 = headers('/auth/login')
            client.get('/auth/captcha')
            self.assertTrue(client.post('/auth/login', json=form, headers=headers2).json['success'])
            self.assertEqual(client.get('/chat/').status_code,403)
            runner = self.app.test_cli_runner()
            self.assertEqual(runner.invoke(args=['analysis-role','fixture','analyst']).exit_code,0)
            res = client.post('/chat/query',json={'message':'2026年10月收入'},headers=headers('/chat/'))
            self.assertEqual(res.json['values'],{'revenue':300})

    def test_topic_summaries_and_export(self):
        for topic, expected in [('patient','1 人'),('drg','300 数据源原单位'),('doctor','100 %')]:
            url = f'/analytics/analysis/{topic}?start=2026-10-01&end=2026-10-31&department=内科'
            page = self.client.get(url)
            self.assertEqual(page.status_code,200)
            self.assertIn(expected,page.get_data(as_text=True))
            report = self.client.get(url+'&export=html')
            self.assertIn('attachment',report.headers['Content-Disposition'])
            self.assertIn(expected,report.get_data(as_text=True))
            self.assertNotIn('98.5%',page.get_data(as_text=True))

    def test_explicit_partial_month_and_followup(self):
        result = self.ask('2026年10月至12月各科室每月收入')
        self.assertEqual(result['plan']['end'],'2026-12-26')
        self.assertIn('统计截止到今天',str(result['warnings']))
        self.assertNotIn('同比增加',result['answer'])
        self.assertEqual(self.ask('2027年1月收入')['status'],'needs_input')
        result = self.ask('2026年10月收入')
        self.assertEqual(self.ask('外科呢？',chat_id=result['chat_id'])['values']['revenue'],200)

    def test_short_date_interval_and_ambiguous_dates_from_chat(self):
        result = self.ask('2026年10月1-1日收入')
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['values']['revenue'], 100)
        self.assertEqual((result['plan']['start'], result['plan']['end']),
                         ('2026-10-01', '2026-10-01'))
        for question in ('2024年和2026年收入分别是多少', '2026年10月第一周收入',
                         '2026年10月1日之前收入'):
            with self.subTest(question=question):
                answer = self.ask(question)
                self.assertEqual(answer['status'], 'needs_input')
                self.assertFalse(answer.get('values'))

    def test_excluded_department_can_be_corrected_in_same_chat(self):
        first = self.ask('2026年10月内科以外的收入')
        self.assertEqual(first['status'], 'needs_input')
        self.assertFalse(first.get('values'))
        corrected = self.ask('外科', chat_id=first['chat_id'])
        self.assertEqual(corrected['status'], 'completed')
        self.assertEqual(corrected['plan']['departments'], ['外科'])
        self.assertEqual(corrected['values'], {'revenue': 200})

    def test_brief_metric_and_hospital_followups_keep_the_period(self):
        original = self.ask('2026年10月内科收入')
        metric = self.ask('门诊量呢', chat_id=original['chat_id'])
        self.assertEqual(metric['values'], {'outpatient': 2})
        self.assertEqual(metric['plan']['departments'], ['内科'])
        self.assertEqual((metric['plan']['start'], metric['plan']['end']),
                         ('2026-10-01', '2026-10-31'))
        hospital = self.ask('全院呢', chat_id=original['chat_id'])
        self.assertEqual(hospital['values'], {'outpatient': 2})
        self.assertEqual(hospital['plan']['departments'], [])
        self.assertEqual((hospital['plan']['start'], hospital['plan']['end']),
                         ('2026-10-01', '2026-10-31'))

    def test_missing_month_survives_chat_history_and_html_report(self):
        result = self.ask('2026年10月至12月每月收入')
        self.assertEqual(result['status'], 'completed')
        self.assertNotIn('增加 100.00%', result['answer'])
        points = result['charts'][0]['points']
        self.assertEqual([(point['period'], point['value']) for point in points],
                         [('2026-10', 300), ('2026-11', 600), ('2026-12', None)])
        history = self.client.get('/chat/history/' + result['chat_id'])
        self.assertEqual(history.status_code, 200)
        self.assertEqual(history.json['runs'][0]['charts'][0]['points'], points)
        report = self.client.get('/chat/export_chat_report',
                                 query_string={'format': 'html', 'chat_id': result['chat_id']})
        self.assertEqual(report.status_code, 200)
        html = report.get_data(as_text=True)
        self.assertIn('2026-12', html)
        self.assertIn('缺失', html)

    def test_unfinished_target_month_cannot_extend_other_metrics_into_the_future(self):
        pending = self.ask('2026年12月收入和门诊目标完成率')
        self.assertEqual(pending['status'], 'needs_input')
        self.assertIn('完整月份', pending['answer'])
        self.assertFalse(pending['values'])
        resolved = self.ask('2026年10月', chat_id=pending['chat_id'])
        self.assertEqual(resolved['values'], {'revenue': 300, 'performance': 20})

    def test_monthly_check_skips_revoked_and_opt_out(self):
        item = self.auth(2).post('/chat/query', json={'message':'2026年10月收入'}).json
        path = '/chat/runs/'+item['run_id']+'/watch'
        self.assertTrue(self.auth(2).post(path, json={'enabled':True}).json['watching'])
        runner = self.app.test_cli_runner()
        try:
            self.assertEqual(runner.invoke(args=['analysis-role','analyst','user']).exit_code,0)
            self.assertIn('已创建 0 条',runner.invoke(args=['check-watches']).output)
        finally:
            runner.invoke(args=['analysis-role','analyst','analyst'])
        self.assertFalse(self.auth(2).post(path, json={'enabled':False}).json['watching'])
        self.assertIn('已创建 0 条',runner.invoke(args=['check-watches']).output)

    def test_watch_revises_when_only_department_coverage_is_corrected(self):
        run = self.ask('2026年10月收入')
        watch = '/chat/runs/' + run['run_id'] + '/watch'
        history = '/chat/history/' + run['chat_id']
        self.client.post(watch, json={'enabled': True})
        try:
            with self.app.app_context():
                self.assertEqual(self.tasks.check_watches(), 1)
                self.assertEqual(self.tasks.check_watches(), 0)
            original = self.client.get(history).json['runs'][-1]
            self.assertIn('科室覆盖不一致', str(original['warnings']))
            # 修正科室归属，金额、行数、日期不变。
            with closing(sqlite3.connect(self.path)) as conn, conn:
                conn.execute("UPDATE revenue SET department='外科' WHERE date='2026-10-01'")
            with self.app.app_context():
                self.assertEqual(self.tasks.check_watches(), 1)
                self.assertEqual(self.tasks.check_watches(), 0)
            previous, revised = self.client.get(history).json['runs'][-2:]
            self.assertEqual(previous, original)
            self.assertEqual(revised['values'], original['values'])
            self.assertIn('修订', revised['query'])
            self.assertNotIn('科室覆盖不一致', str(revised['warnings']))
            self.assertIn('增加 100.00%', revised['answer'])
        finally:
            self.client.post(watch, json={'enabled': False})
            with closing(sqlite3.connect(self.path)) as conn, conn:
                conn.execute("UPDATE revenue SET department='内科' WHERE date='2026-10-01'")

    def test_metric_selection_and_pending_comparison(self):
        first = self.ask('为什么收入环比下降')
        self.assertEqual(first['status'], 'needs_input')
        followup = self.ask('2026年11月', chat_id=first['chat_id'])
        self.assertTrue(followup['plan']['investigate'])
        self.assertEqual(followup['plan']['comparison'], 'mom')
        self.assertIn('增加 100.00%', followup['answer'])
        self.assertEqual(self.ask('2026年10月门诊患者去重')['values'], {'outpatient_patients':1})
        self.assertEqual(self.ask('2026年10月急诊量和门诊量')['status'],'needs_input')
        self.assertEqual(self.ask('近三个月收入环比')['plan']['grain'],'month')

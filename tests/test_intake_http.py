"""收入导入的真实 HTTP 路径，业务数据均为临时合成记录。"""
from contextlib import closing
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import parse_qs, urlsplit

from app import create_app, db
from app.models.user import User


HEADER = '业务编号,日期,科室,收入类别,金额\n'
FIRST = (HEADER + 'A001,2026-10-01,内科,检查,100.50\n'
         'A002,2026-10-02,外科,治疗,29.50\n').encode('utf-8')
SECOND = (HEADER + 'A002,2026-10-02,外科,治疗,29.50\n'
          'A003,2026-10-03,内科,检查,75.00\n').encode('utf-8')
CHANGED = (HEADER + 'A001,2026-10-01,内科,检查,101.50\n'
           'A002,2026-10-02,外科,治疗,29.50\n').encode('utf-8')
PAGE = '/analytics/intake/revenue'
PREVIEW = PAGE + '/preview'
COMMIT = PAGE + '/commit'
EDIT = PAGE + '/record/1'


class FormFields(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.tokens = []
        self.tickets = []
        self.text = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'meta' and attrs.get('name') == 'csrf-token':
            self.tokens.append(attrs.get('content'))
        if tag == 'input' and attrs.get('name') == 'ticket':
            self.tickets.append(attrs.get('value'))

    def handle_data(self, data):
        self.text.append(data)


class RevenueIntakeHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'synthetic.sqlite3'
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute('CREATE TABLE revenue (id INTEGER PRIMARY KEY, date TEXT NOT NULL, '
                         'department TEXT, revenue_type TEXT NOT NULL, amount REAL NOT NULL)')
            conn.commit()
        self.app = create_app('testing', dict(
            DATABASE_PATH=str(self.path), SESSION_FILE_DIR=str(self.path.parent / 'sessions'),
            ANALYSIS_TODAY='2026-12-26', ANALYSIS_MODEL_ENABLED=False,
            ANALYSIS_REACT_ENABLED=False, WTF_CSRF_ENABLED=True, DEMO_MODE=False))
        self.tasks = self.app.extensions['analysis_tasks']
        with self.app.app_context():
            db.session.add_all([User('admin', 'admin@example.invalid', role='admin'),
                                User('admin2', 'admin2@example.invalid', role='admin'),
                                User('ordinary', 'ordinary@example.invalid', role='user'),
                                User('analyst', 'analyst@example.invalid', role='analyst')])
            db.session.commit()

    def tearDown(self):
        self.tasks.pool.shutdown(wait=True)
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()

    def client(self, uid):
        client = self.app.test_client()
        # 获取并保留当前会话的真实 CSRF token，再建立测试登录身份。
        login = client.get('/auth/login')
        fields = FormFields(login.get_data(as_text=True))
        self.assertTrue(fields.tokens and fields.tokens[0])
        with client.session_transaction() as session:
            session['_user_id'] = str(uid)
            session['user_id'] = uid
            session['_fresh'] = True
        if uid in (1, 2, 4):
            intake = client.get(PAGE)
            self.assertEqual(intake.status_code, 200)
            fields = FormFields(intake.get_data(as_text=True))
            self.assertTrue(fields.tokens and fields.tokens[0])
        return client, fields.tokens[0]

    def send_file(self, client, path, raw, token=None, ticket=None):
        data = {'file': (BytesIO(raw), 'synthetic.csv')}
        if ticket is not None:
            data['ticket'] = ticket
        headers = {'X-CSRFToken': token} if token else {}
        return client.post(path, data=data, headers=headers, content_type='multipart/form-data')

    def preview(self, client, token, raw=FIRST):
        response = self.send_file(client, PREVIEW, raw, token)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        fields = FormFields(response.get_data(as_text=True))
        self.assertEqual(len(fields.tickets), 1)
        self.assertTrue(fields.tickets[0])
        return fields.tickets[0]

    def rows(self):
        with closing(sqlite3.connect(self.path)) as conn:
            return conn.execute('SELECT date, department, revenue_type, amount FROM revenue ORDER BY id').fetchall()

    def test_permissions_and_csrf(self):
        for uid in (1, 2):
            with self.subTest(uid=uid):
                client, token = self.client(uid)
                self.assertEqual(client.get(PAGE).status_code, 200)
                self.assertEqual(self.send_file(client, PREVIEW, FIRST).status_code, 400)
                self.assertEqual(self.send_file(client, COMMIT, FIRST, ticket='fake').status_code, 400)
                self.assertEqual(self.send_file(client, PREVIEW, FIRST, token).status_code, 200)
        ordinary, token = self.client(3)
        self.assertEqual(ordinary.get(PAGE).status_code, 403)
        self.assertEqual(self.send_file(ordinary, PREVIEW, FIRST, token).status_code, 403)
        self.assertEqual(self.send_file(ordinary, COMMIT, FIRST, token, 'fake').status_code, 403)
        self.assertEqual(ordinary.get(EDIT).status_code, 403)
        self.assertEqual(ordinary.get(PAGE, query_string={'batch': '1'}).status_code, 403)
        analyst, token = self.client(4)
        self.assertEqual(analyst.get(PAGE).status_code, 200)
        self.assertEqual(self.send_file(analyst, PREVIEW, FIRST, token).status_code, 403)
        self.assertEqual(self.send_file(analyst, COMMIT, FIRST, token, 'fake').status_code, 403)
        self.assertEqual(analyst.get(PAGE, query_string={'batch': '1'}).status_code, 403)
        self.assertEqual(analyst.get(EDIT).status_code, 403)
        correction = dict(date='2026-10-01', department='内科', revenue_type='检查',
                          amount='125.75', reason='核对原始凭证', revision='1')
        self.assertEqual(analyst.post(EDIT, data=correction, headers={'X-CSRFToken': token}).status_code, 403)
        self.assertEqual(self.rows(), [])

    def test_preview_reports_physical_row_and_never_writes(self):
        client, token = self.client(1)
        invalid = (HEADER + 'A001,2026-10-01,内科,检查,100\n\n'
                   'A002,2026-02-30,外科,治疗,invalid\n').encode('utf-8')
        response = self.send_file(client, PREVIEW, invalid, token)
        self.assertEqual(response.status_code, 422)
        fields = FormFields(response.get_data(as_text=True))
        self.assertFalse(fields.tickets)
        self.assertRegex(' '.join(fields.text), r'(?:第\s*4\s*行|行\s*4)')
        self.assertEqual(self.rows(), [])
        self.preview(client, token)
        self.assertEqual(self.rows(), [])

    def test_ticket_binds_file_and_user(self):
        owner, token = self.client(1)
        other, other_token = self.client(2)
        ticket = self.preview(owner, token)
        changed = self.send_file(owner, COMMIT, CHANGED, token, ticket)
        self.assertIn(changed.status_code, (400, 403, 409, 422))
        self.assertEqual(self.rows(), [])
        foreign = self.send_file(other, COMMIT, FIRST, other_token, ticket)
        self.assertIn(foreign.status_code, (400, 403, 409, 422))
        self.assertEqual(self.rows(), [])
        valid = self.send_file(owner, COMMIT, FIRST, token, ticket)
        self.assertEqual(valid.status_code, 303)
        self.assertEqual(len(self.rows()), 2)

    def test_duplicate_submission_and_metric_center(self):
        client, token = self.client(2)
        ticket = self.preview(client, token)
        first = self.send_file(client, COMMIT, FIRST, token, ticket)
        self.assertEqual(first.status_code, 303)
        self.assertTrue(first.headers.get('Location'))
        replay = self.send_file(client, COMMIT, FIRST, token, ticket)
        self.assertEqual(replay.status_code, 303)
        self.assertEqual(replay.headers.get('Location'), first.headers.get('Location'))
        self.assertEqual(self.rows(), [('2026-10-01', '内科', '检查', 100.5),
                                       ('2026-10-02', '外科', '治疗', 29.5)])
        response = client.get('/analytics/metrics', query_string={
            'metric': 'revenue', 'start_date': '2026-10-01', 'end_date': '2026-10-31', 'inspect': '1'})
        self.assertEqual(response.status_code, 200)
        self.assertIn('130 元', response.get_data(as_text=True))

    def test_overlapping_rows_reject_the_entire_later_batch(self):
        client, token = self.client(1)
        first_ticket = self.preview(client, token, FIRST)
        overlap_ticket = self.preview(client, token, SECOND)
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.send_file(client, COMMIT, FIRST, token, first_ticket).status_code, 303)
        rejected = self.send_file(client, COMMIT, SECOND, token, overlap_ticket)
        self.assertIn(rejected.status_code, (409, 422))
        self.assertEqual(self.rows(), [('2026-10-01', '内科', '检查', 100.5),
                                       ('2026-10-02', '外科', '治疗', 29.5)])

    def test_repeated_row_links_to_original_page_and_line_ignoring_blank_rows(self):
        client, token = self.client(1)
        raw = (HEADER + ''.join(f'编号{i},2026-10-01,内科,检查,1\n\n' for i in range(31))).encode()
        ticket = self.preview(client, token, raw)
        self.assertEqual(self.send_file(client, COMMIT, raw, token, ticket).status_code, 303)
        res = self.send_file(client, PREVIEW, (HEADER + '编号30,2026-10-01,内科,检查,2').encode(), token)
        self.assertEqual(res.status_code, 422)
        html = res.get_data(as_text=True)
        self.assertIn('查看原批次第 62 行', html)
        self.assertIn('page=2#row-31', html)
        self.assertNotIn('编号30', html)
        for query, line in [('?batch=1', 2), ('?batch=1&page=2', 62)]:
            self.assertIn(f'更正第 {line} 行', client.get(PAGE + query).get_data(as_text=True))

    def test_visit_identifiers_never_render_and_cannot_be_changed(self):
        client, token = self.client(1)
        base = '/analytics/intake/visits'
        raw = ('业务编号,就诊日期,科室,就诊类型,患者代号\n'
               'V-SECRET,2026-10-03,内科,门诊,P-SECRET\n').encode()
        response = self.send_file(client, base + '/preview', raw, token)
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('将创建', html)
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertFalse(conn.execute("SELECT name FROM sqlite_schema WHERE name='visits' "
                                          "OR name GLOB '_intake_*'").fetchall())
        ticket = FormFields(html).tickets[0]
        self.assertEqual(self.send_file(client, base + '/commit', raw, token, ticket).status_code, 303)
        edit = base + '/record/1'
        for text in [html, *[client.get(url).get_data(as_text=True) for url in
                     (edit, base + '?batch=1', base + '?tab=history', base + '?tab=scan')]]:
            self.assertNotIn('P-SECRET', text)
            self.assertNotIn('V-SECRET', text)
        change = dict(visit_date='2026-10-04', department='内科', visit_type='门诊', revision='1', reason='核对日期')
        headers = {'X-CSRFToken': token}
        self.assertEqual(client.post(edit, data=dict(**change, patient_id='B'), headers=headers).status_code, 422)
        self.assertEqual(client.post(edit, data=change, headers=headers).status_code, 303)
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute('SELECT visit_date,date,patient_id FROM visits').fetchone(),
                             ('2026-10-04','2026-10-04','P-SECRET'))
            self.assertNotIn('SECRET', conn.execute('SELECT diff FROM _intake_changes').fetchone()[0])

    def test_template_expired_ticket_and_schema_change(self):
        from unittest.mock import patch
        from app.routes.intake_routes import _signer
        client, token = self.client(1)
        response = client.get(PAGE + '/template')
        self.assertEqual(response.data.decode('utf-8-sig').splitlines(), [HEADER.strip()])
        self.assertTrue(response.cache_control.no_store)
        ticket = self.preview(client, token)
        with self.app.app_context(), patch('itsdangerous.timed.TimestampSigner.get_timestamp', return_value=1):
            expired = _signer().dumps(_signer().loads(ticket))
        self.assertEqual(self.send_file(client, COMMIT, FIRST, token, expired).status_code, 409)
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute('ALTER TABLE revenue ADD COLUMN memo TEXT')
        self.assertEqual(self.send_file(client, COMMIT, FIRST, token, ticket).status_code, 409)
        self.assertEqual(self.rows(), [])

    def test_correction_preserves_history_and_rejects_stale_or_empty_reason(self):
        client, token = self.client(1)
        ticket = self.preview(client, token)
        committed = self.send_file(client, COMMIT, FIRST, token, ticket)
        self.assertEqual(committed.status_code, 303)
        location = urlsplit(committed.headers['Location'])
        self.assertEqual(location.path, PAGE)
        self.assertEqual(parse_qs(location.query).get('batch'), ['1'])

        edit = client.get(EDIT)
        self.assertEqual(edit.status_code, 200)
        paged = client.get(EDIT, query_string={'page': '1', 'metric': 'revenue',
                           'start_date': '2026-10-01', 'end_date': '2026-10-31'})
        self.assertEqual(paged.status_code, 200)
        self.assertIn('取消并返回批次', paged.get_data(as_text=True))
        self.assertIn('按原范围复查指标', paged.get_data(as_text=True))
        correction = dict(date='2026-10-01', department='内科', revenue_type='检查',
                          amount='125.75', reason='核对原始凭证', revision='1')
        self.assertEqual(client.post(EDIT, data=correction).status_code, 400)
        response = client.post(EDIT, data=correction, headers={'X-CSRFToken': token})
        self.assertEqual(response.status_code, 303)
        location = urlsplit(response.headers['Location'])
        self.assertEqual(location.path, PAGE)
        self.assertEqual(parse_qs(location.query).get('batch'), ['1'])
        self.assertEqual(self.rows(), [('2026-10-01', '内科', '检查', 125.75),
                                       ('2026-10-02', '外科', '治疗', 29.5)])
        batch = client.get(PAGE, query_string={'batch': '1'})
        self.assertEqual(batch.status_code, 200)
        text = ' '.join(FormFields(batch.get_data(as_text=True)).text)
        self.assertIn('100.5', text)
        self.assertIn('125.75', text)
        self.assertIn('核对原始凭证', text)
        self.assertRegex(text, r'(?:第\s*2\s*行|行\s*2)')

        stale = client.post(EDIT, data={**correction, 'amount': '150'},
                            headers={'X-CSRFToken': token})
        self.assertEqual(stale.status_code, 409)
        no_reason = client.post(EDIT, data={**correction, 'amount': '150', 'reason': '', 'revision': '2'},
                                headers={'X-CSRFToken': token})
        self.assertEqual(no_reason.status_code, 422)
        self.assertEqual(self.rows(), [('2026-10-01', '内科', '检查', 125.75),
                                       ('2026-10-02', '外科', '治疗', 29.5)])


if __name__ == '__main__':
    unittest.main()

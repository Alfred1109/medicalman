"""财务跨入口回归，全部数据为内存中的合成记录。"""
import contextlib
import sqlite3
import unittest
from unittest.mock import patch

from flask import Flask
from flask_login import LoginManager, UserMixin

from app.routes import analytics_routes as finance
from app.routes import dashboard_routes as dashboard
from app.services.metrics import query_metric


class FinanceQuality(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE revenue(date TEXT, department TEXT, revenue_type TEXT, amount REAL);
            INSERT INTO revenue VALUES ('2026-11-01','内科','门诊',100),
              ('2026-11-30 15:30:00','外科','住院',200),
              ('2026-12-01','外科','住院',900),
              ('invalid','内科','门诊',50);
            CREATE TABLE finance_summary(date TEXT,type TEXT,amount REAL);
            INSERT INTO finance_summary VALUES ('2026-11-01','income',350),
              ('2026-11-30 15:30:00','expense',40);
            CREATE TABLE department_revenue(date TEXT,department TEXT,total_income REAL,
              personnel_expense REAL,material_expense REAL,equipment_expense REAL,
              maintenance_expense REAL,other_expense REAL);
            INSERT INTO department_revenue VALUES
              ('2026-11-30 15:30:00','内科',300,10,20,30,40,50),
              ('invalid','内科',99,0,0,0,0,0);
        """)
        app = Flask(__name__)
        app.config.update(SECRET_KEY='test', TESTING=True, WTF_CSRF_ENABLED=False)
        login = LoginManager(app)
        class User(UserMixin):
            id = '1'
        login.user_loader(lambda identifier: User())
        app.register_blueprint(finance.analytics_bp)
        self.app, self.client = app, app.test_client()
        with self.client.session_transaction() as session:
            session['_user_id'] = '1'
            session['_fresh'] = True
        self.connection_count = 0
        @contextlib.contextmanager
        def connection():
            self.connection_count += 1
            yield self.conn
        self.patches = [patch.object(finance, 'get_db_connection', connection),
                        patch.object(dashboard, 'get_db_connection', connection)]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in self.patches:
            item.stop()
        self.conn.close()

    def test_time_of_day_invalid_dates_and_snapshot_are_consistent(self):
        period = '?start_date=2026-11-01&end_date=2026-11-30'
        result = self.client.get('/analytics/api/financial/analysis' + period)
        self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(self.connection_count, 1)
        data = result.json['data']
        self.assertEqual(data['composition'], {'门诊': 100, '住院': 200})
        self.assertEqual(data['totals']['income'], 350)
        self.assertEqual(data['totals']['expense'], 40)
        self.assertEqual(data['department']['income'], [300])
        self.assertEqual(data['department']['expense'], [150])
        self.assertIn('日期无效', str(data['warnings']))
        self.assertIn('350.00', str(data['warnings']))
        self.assertIn('300.00', str(data['warnings']))
        self.assertIn('日期无效', str(data['department']['warnings']))
        with self.app.app_context():
            evidence = query_metric(self.conn, 'revenue', '2026-11-01', '2026-11-30', grain='total')
            page = dashboard.get_dashboard_data('2026-11-01', '2026-11-30', 'custom')
        self.assertEqual(evidence['total'], 300)
        self.assertEqual({r['name']: r['value'] for r in page['charts']['revenueComposition']['data']}, data['composition'])
        self.connection_count = 0
        exported = self.client.get('/analytics/api/financial/export' + period)
        self.assertEqual(exported.status_code, 200)
        self.assertEqual(self.connection_count, 1)
        content = exported.data.decode('utf-8-sig')
        self.assertIn('350.00', content)
        self.assertIn('300.00', content)
        self.assertIn('finance_summary', content)
        self.assertIn('department_revenue', content)

    def test_finance_section_apis_keep_source_date_warnings_and_data_shape(self):
        self.conn.execute("INSERT INTO finance_summary VALUES ('invalid','expense',60)")
        dates = dict(start_date='2026-11-01', end_date='2026-11-30')
        for section, source in [('composition', 'revenue.revenue_type'), ('summary', 'finance_summary')]:
            url = '/analytics/api/finance/' + section
            self.connection_count = 0
            response = self.client.post(url, json=dates)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.connection_count, 1)
            self.assertEqual(response.json['meta']['source'], source)
            self.assertIn('日期无效', str(response.json['meta']['warnings']))
            if section == 'summary':
                self.assertEqual([row['amount'] for row in response.json['data']], [350, 40])
            else:
                self.assertEqual(response.json['data'], {'住院': 200, '门诊': 100})
            for end in ('2026-02-30', '2026-10-31', 123):
                self.assertEqual(self.client.post(url, json={**dates, 'end_date': end}).status_code, 400)

    def test_finance_trend_includes_missing_edges(self):
        data = self.client.get('/analytics/api/financial/analysis?start_date=2026-10-01&end_date=2026-12-31').json['data']
        self.assertEqual(data['periods'], ['2026-10', '2026-11', '2026-12'])
        self.assertIsNone(data['totals']['balance'])

    def test_incomplete_cost_never_silently_sums_other_rows(self):
        self.conn.execute("INSERT INTO department_revenue VALUES ('2026-11-10','内科',50,NULL,1,2,3,4)")
        with self.app.app_context():
            result = finance.get_department_finance_data('2026-11-01', '2026-11-30')
        self.assertEqual(result['income'], [350])
        self.assertEqual(result['expense'], [None])
        self.assertIn('支出不可用', str(result['warnings']))

    def test_negative_income_category_is_reported(self):
        self.conn.execute("INSERT INTO revenue VALUES ('2026-11-15','内科','退款',-20)")
        period = '?start_date=2026-11-01&end_date=2026-11-30'
        data = self.client.get('/analytics/api/financial/analysis' + period).json['data']
        self.assertEqual(data['composition']['退款'], -20)
        self.assertIn('不能作为占比饼图', str(data['warnings']))
        exported = self.client.get('/analytics/api/financial/export' + period).data.decode('utf-8-sig')
        self.assertIn('不能作为占比饼图', exported)

    def test_all_zero_categories_do_not_imply_an_equal_share(self):
        self.conn.execute("UPDATE revenue SET amount=0")
        period = '?start_date=2026-11-01&end_date=2026-11-30'
        data = self.client.get('/analytics/api/financial/analysis' + period).json['data']
        self.assertEqual(data['composition'], {'门诊': 0, '住院': 0})
        self.assertIn('均为零', str(data['warnings']))


if __name__ == '__main__':
    unittest.main()

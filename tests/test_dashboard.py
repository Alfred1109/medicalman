"""Dashboard regression tests with synthetic data, without starting the application."""
import sqlite3
import unittest
from contextlib import contextmanager
from datetime import date
from unittest.mock import patch

from flask import Flask

from app.routes import dashboard_routes as dashboard
from app.utils.utils import date_range_to_dates


class DashboardTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.executescript('''
            CREATE TABLE visits (visit_date TEXT, department TEXT, visit_type TEXT);
            CREATE TABLE admissions (admission_date TEXT, department TEXT, diagnosis_group TEXT, length_of_stay REAL);
            CREATE TABLE surgeries (surgery_date TEXT, department TEXT);
            CREATE TABLE revenue (date TEXT, department TEXT, revenue_type TEXT, amount REAL);
            CREATE TABLE alerts (alert_time TEXT, alert_type TEXT, description TEXT, status TEXT, id INTEGER);
            INSERT INTO visits VALUES ('2026-10-01', '内科', '门诊');
            INSERT INTO visits VALUES ('2026-10-03', '内科', '门诊');
            INSERT INTO visits VALUES ('2026-10-04', '内科', '急诊');
            INSERT INTO visits VALUES ('2026-11-01', '外科', '门诊');
            INSERT INTO admissions VALUES ('2026-10-01', '外科', '呼吸', 3);
            INSERT INTO surgeries VALUES ('2026-10-01', '外科');
            INSERT INTO revenue VALUES ('2026-10-01', '内科', '门诊收入', 100);
            INSERT INTO revenue VALUES ('2026-10-01', '内科', '门诊收入', 200);
            INSERT INTO revenue VALUES ('2026-11-01', '外科', '住院收入', 600);
        ''')
        self.app = Flask(__name__)
        self.context = self.app.app_context()
        self.context.push()
        @contextmanager
        def isolated_connection():
            yield self.db
        self.patcher = patch.object(dashboard, 'get_db_connection', isolated_connection)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self.context.pop()
        self.db.close()

    def test_unified_values_and_missing_periods(self):
        data = dashboard.get_dashboard_data('2026-10-01', '2026-11-30', 'custom')
        self.assertEqual(data['stats']['outpatient']['value'], '3人次')
        self.assertEqual(data['stats']['inpatient']['value'], '1人次')
        self.assertEqual(data['stats']['revenue']['value'], '900.00元')
        self.assertEqual(data['stats']['averageLos']['value'], '3.0天')
        self.assertEqual(data['stats']['bedUsage']['value'], '暂无数据')
        trend = data['charts']['outpatientTrend']
        self.assertEqual(trend['xAxis']['data'][:3], ['2026-10-01', '2026-10-02', '2026-10-03'])
        self.assertEqual(trend['series'][0]['data'][:3], [1, None, 1])
        workload = data['charts']['departmentWorkload']
        self.assertEqual(workload['yAxis']['data'], ['内科', '外科'])
        self.assertEqual(workload['series'][1]['data'], [None, 1])
        self.assertTrue(any('床位使用率' in warning for warning in data['warnings']))

    def test_no_records_and_missing_table_are_not_reported_as_zero(self):
        data = dashboard.get_dashboard_data('2025-01-01', '2025-01-31', 'custom')
        self.assertEqual(data['stats']['revenue']['value'], '暂无数据')
        self.db.execute('DROP TABLE revenue')
        data = dashboard.get_dashboard_data('2026-10-01', '2026-10-31', 'custom')
        self.assertEqual(data['stats']['revenue']['value'], '暂无数据')
        self.assertTrue(any('收入' in warning for warning in data['warnings']))

    def test_dates_are_checked_and_use_current_calendar(self):
        start, end = dashboard.dashboard_dates('month')
        self.assertEqual(start, date.today().replace(day=1).isoformat())
        self.assertEqual(end, date.today().isoformat())
        self.assertEqual(date_range_to_dates('today')[0], date.today().isoformat())
        with self.assertRaises(ValueError):
            dashboard.dashboard_dates('custom', "2026-01-01' OR 1=1", '2026-01-31')
        with self.assertRaises(ValueError):
            dashboard.dashboard_dates('custom', '2026-02-01', '2026-01-31')

    def test_report_export_retains_metrics_and_format_choice(self):
        url = '/api/dashboard/export_report?format=html&date_range=custom&start_date=2026-10-01&end_date=2026-11-30'
        with self.app.test_request_context(url):
            response = dashboard.export_dashboard_report.__wrapped__.__wrapped__()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.content_type.startswith('text/html'))
        text = response.get_data(as_text=True)
        self.assertIn('门诊量', text)
        self.assertIn('900.00元', text)
        self.assertIn('床位使用率', text)
        self.assertIn('门诊量趋势', text)
        with self.app.test_request_context(url.replace('format=html', 'format=pdf')):
            with patch.object(dashboard, 'render_report', return_value=(b'%PDF-test', 'application/pdf', 'report.pdf')) as renderer:
                response = dashboard.export_dashboard_report.__wrapped__.__wrapped__()
        self.assertEqual(response.get_data(), b'%PDF-test')
        self.assertEqual(renderer.call_args.kwargs['format_type'], 'pdf')

    def test_demo_initialization_cannot_force_rebuild(self):
        self.app.config['DEMO_MODE'] = False
        with self.assertRaises(RuntimeError):
            dashboard.initialize_demo_data()
        self.app.config['DEMO_MODE'] = True
        with self.assertRaises(ValueError):
            dashboard.initialize_demo_data(force=True)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM revenue').fetchone()[0], 3)


if __name__ == '__main__':
    unittest.main()

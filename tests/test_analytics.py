"""Analysis safeguards exercised with a disposable in-memory database."""
import contextlib
import sqlite3
import subprocess
import unittest
from unittest.mock import patch
from pathlib import Path

import pandas as pd
from flask import Flask
from flask_login import LoginManager, UserMixin

from app.routes import analytics_routes as routes
from app.utils.data_analysis import DataAnalyzer


class AnalyticsTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.conn.row_factory = sqlite3.Row
        self.app = Flask(__name__)
        self.app.config.update(SECRET_KEY='only-for-test', TESTING=True, WTF_CSRF_ENABLED=False)
        manager = LoginManager(self.app)
        class TestUser(UserMixin):
            id = '1'
        manager.user_loader(lambda user_id: TestUser() if user_id == '1' else None)
        self.app.register_blueprint(routes.analytics_bp)
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session['user_id'] = 1
            session['_user_id'] = '1'
            session['_fresh'] = True

        @contextlib.contextmanager
        def connection():
            yield self.conn

        self.conn_patcher = patch.object(routes, 'get_db_connection', connection)
        self.conn_patcher.start()
        self.addCleanup(self.conn_patcher.stop)
        self.addCleanup(self.conn.close)

    def test_missing_finance_table_does_not_create_anything(self):
        response = self.client.post('/analytics/api/finance/summary', json={'start_date': '2026-01-01', 'end_date': '2026-12-31'})
        self.assertEqual(response.status_code, 404)
        self.assertFalse(response.json['success'])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM sqlite_master WHERE name='finance_summary'").fetchone()[0], 0)

    def test_empty_composition_has_no_synthetic_data(self):
        self.conn.execute('CREATE TABLE revenue(date TEXT, revenue_type TEXT, amount REAL)')
        response = self.client.post('/analytics/api/finance/composition', json={'start_date': '2026-01-01', 'end_date': '2026-12-31'})
        self.assertEqual(response.status_code, 404)
        self.assertFalse(response.json['success'])

    def test_completion_uses_sum_of_targets_without_join_multiplication(self):
        self.conn.executescript('''
            CREATE TABLE 目标值 (年, 月, 科室, 专科, 目标值);
            CREATE TABLE 门诊量 (日期, 科室, 专科, 数量);
            INSERT INTO 目标值 VALUES ('2026', '10', '内科', 'A', 1), ('2026', '10', '外科', 'B', 99);
            INSERT INTO 门诊量 VALUES ('2026-10-01', '内科', 'A', 1), ('2026-10-02', '内科', 'A', 0), ('2026-10-01', '外科', 'B', 0);
        ''')
        with patch.object(routes.DataVisualizer, 'create_completion_rate_chart', return_value=None):
            response = self.client.post('/analytics/api/outpatient/completion-rate', json={'year': 2026, 'month': 10})
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.json['analysis']['整体完成率'], 1)
        self.assertEqual(response.json['analysis']['平均完成率'], 50)

    def test_completion_rejects_duplicate_targets_and_unmatched_groups(self):
        self.conn.executescript('''
            CREATE TABLE 目标值 (年, 月, 科室, 专科, 目标值);
            CREATE TABLE 门诊量 (日期, 科室, 专科, 数量);
            INSERT INTO 目标值 VALUES ('2026', '10', '内科', 'A', 100), ('2026', '10', '内科', 'A', 100);
            INSERT INTO 门诊量 VALUES ('2026-10-01', '内科', 'A', 30);
        ''')
        response = self.client.post('/analytics/api/outpatient/completion-rate', json={'year': 2026, 'month': 10})
        self.assertEqual(response.status_code, 409)
        self.conn.execute('DELETE FROM 目标值 WHERE rowid = 1')
        self.conn.execute("INSERT INTO 门诊量 VALUES ('2026-10-01', '外科', 'B', 20)")
        response = self.client.post('/analytics/api/outpatient/completion-rate', json={'year': 2026, 'month': 10})
        self.assertEqual(response.status_code, 409)

    def test_completion_bar_recomputes_department_rate_across_specialties(self):
        self.conn.executescript('''
            CREATE TABLE 目标值 (年, 月, 科室, 专科, 目标值);
            CREATE TABLE 门诊量 (日期, 科室, 专科, 数量);
            INSERT INTO 目标值 VALUES ('2026', '10', '内科', 'A', 10), ('2026', '10', '内科', 'B', 90);
            INSERT INTO 门诊量 VALUES ('2026-10-01', '内科', 'A', 10), ('2026-10-01', '内科', 'B', 45);
        ''')
        response = self.client.post('/analytics/api/outpatient/completion-rate', json={'year': 2026, 'month': 10})
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.json['analysis']['整体完成率'], 55)
        self.assertEqual(response.json['chart_data']['data'][0]['x'], ['内科'])
        self.assertEqual(response.json['chart_data']['data'][0]['y'], [55])

    def test_outpatient_monthly_plot_leaves_gaps_and_partial_month_uncompared(self):
        self.conn.executescript('''
            CREATE TABLE visits (visit_date TEXT, visit_type TEXT, department TEXT);
            INSERT INTO visits VALUES ('2026-08-01', '普通门诊', '内科'), ('2026-10-01', '普通门诊', '内科'),
              ('2026-11-02', '普通门诊', '内科'), ('2026-11-03', '普通门诊', '内科');
        ''')
        self.app.config['ANALYSIS_TODAY'] = '2026-12-26'
        def ask(end):
            result = self.client.post('/analytics/api/outpatient/trends', json={'start_date': '2026-08-01', 'end_date': end})
            self.assertEqual(result.status_code, 200, result.json)
            return result.json
        partial = ask('2026-11-03')
        trace = partial['chart_data']['data'][0]
        self.assertEqual(trace['x'], ['2026-08', '2026-09', '2026-10', '2026-11'])
        self.assertEqual(trace['y'], [1, None, 1, 2])
        self.assertFalse(trace['connectgaps'])
        self.assertIsNone(partial['analysis']['最近环比增长率'])
        self.assertEqual(ask('2026-11-30')['analysis']['最近环比增长率'], 100)
        self.assertIsNone(ask('2026-12-26')['analysis']['最近环比增长率'])

    def test_department_coverage_is_checked_for_each_pair_and_overall_even_when_grouped(self):
        self.app.config['ANALYSIS_TODAY'] = '2026-12-26'
        self.conn.executescript("""
            CREATE TABLE visits (visit_date TEXT, visit_type TEXT, department TEXT);
            INSERT INTO visits VALUES ('2026-09-01','门诊',NULL),
              ('2026-10-01','门诊','内科'),('2026-10-01','门诊','外科'),('2026-11-02','门诊','内科');
        """)
        def data(group=None, start='2026-10-01'):
            res = self.client.post('/analytics/api/outpatient/trends',
                                   json=dict(start_date=start, end_date='2026-11-30', group_by=group))
            self.assertEqual(res.status_code, 200, res.json)
            self.assertNotIn('scope_members', res.json['evidence'])
            return res.json
        for group in (None, '科室'):
            body = data(group)
            self.assertEqual([r['数量'] for r in body['analysis']['月度数据']], [2, 1])
            self.assertIsNone(body['analysis']['最近环比增长率'])
            self.assertIn('科室覆盖不一致', str(body['evidence']['warnings']))
            if group:
                self.assertEqual(body['analysis']['分组分析']['内科']['最近环比增长率'], 0)
        self.conn.execute("INSERT INTO visits VALUES ('2026-11-03','门诊','外科')")
        self.assertEqual(data(start='2026-09-01')['analysis']['最近环比增长率'], 0)
        self.conn.execute('UPDATE visits SET department=NULL')
        self.assertIsNone(data()['analysis']['最近环比增长率'])

    def test_partial_or_unnamed_departments_are_shown_outside_ranking(self):
        self.conn.executescript("""
            CREATE TABLE visits (visit_date TEXT, visit_type TEXT, department TEXT);
            INSERT INTO visits VALUES ('2026-01-01','门诊','内科'), ('2026-02-01','门诊','内科'),
              ('2026-03-01','门诊','内科'), ('2026-01-01','门诊','外科'), ('2026-01-02','门诊','外科'),
              ('2026-03-01','门诊','外科'), ('2026-03-02','门诊','外科'), ('2026-03-03','门诊','   ');
        """)
        res = self.client.post('/analytics/api/outpatient/department-comparison',
                               json=dict(start_date='2026-01-01', end_date='2026-03-31'))
        self.assertEqual(res.status_code, 200, res.json)
        self.assertEqual(res.json['summary_data'], [{'科室': '内科', '数量': 3}])
        self.assertCountEqual(res.json['partial_data'], [{'科室': '外科', '数量': 4}, {'科室': '未标注', '数量': 1}])
        self.assertNotIn('外科', str(res.json['chart_data']['data']))
        self.assertIn('内科', str(res.json['chart_data']['data']))

    def test_completion_rejects_current_month_with_records_including_last_day(self):
        self.app.config['ANALYSIS_TODAY'] = '2026-12-31'
        self.conn.executescript("""
            CREATE TABLE 目标值 (年, 月, 科室, 专科, 目标值);
            CREATE TABLE 门诊量 (日期, 科室, 专科, 数量);
            INSERT INTO 目标值 VALUES ('2026','11','内科','A',100), ('2026','12','内科','A',100);
            INSERT INTO 门诊量 VALUES ('2026-11-01','内科','A',60), ('2026-12-01','内科','A',30);
        """)
        path = '/analytics/api/outpatient/completion-rate'
        response = self.client.post(path, json=dict(year=2026, month=12))
        self.assertEqual(response.status_code, 409)
        self.assertIn('已结束', response.json['error'])
        self.assertEqual(self.client.post(path, json=dict(year=2026, month=11)).json['analysis']['整体完成率'], 60)

    def test_missing_month_does_not_get_called_month_on_month_growth(self):
        frame = pd.DataFrame({'日期': ['2026-01-01', '2026-03-01'], '数量': [10, 20]})
        result = DataAnalyzer.analyze_outpatient_trends(frame, '日期', '数量')
        self.assertIsNone(result['最近环比增长率'])
        self.assertIsNone(result['月度数据'][-1]['增长率'])

    def test_actual_adjacent_month_growth_is_calculated(self):
        frame = pd.DataFrame({'日期': ['2026-01-01', '2026-02-01'], '数量': [10, 20]})
        result = DataAnalyzer.analyze_outpatient_trends(frame, '日期', '数量')
        self.assertEqual(result['最近环比增长率'], 100)

    def test_outpatient_chart_reader_matches_backend_array_encoding(self):
        # 旧版 Plotly.js 会把后端的二进制数组当成序号，三个月各 3 人次显示成 0、1、2。
        import hashlib
        import json
        from plotly.offline import get_plotlyjs

        root = Path(__file__).resolve().parents[1]
        manifest = json.loads((root / 'tools/analysis-assets.json').read_text(encoding='utf-8'))
        bundle, = (key for key in manifest if key.endswith('/plotly.min.js'))
        page = (root / 'templates/analysis/outpatient-analysis.html').read_text(encoding='utf-8')
        self.assertIn('{{ ui_assets }}/' + bundle, page)
        self.assertEqual(manifest[bundle], hashlib.sha256(get_plotlyjs().encode('utf-8')).hexdigest())

    def test_outpatient_excludes_emergency_and_warns_about_unknown_types(self):
        self.conn.executescript('''
            CREATE TABLE visits (visit_date TEXT, visit_type TEXT, department TEXT);
            INSERT INTO visits VALUES ('2026-10-01', '普通门诊', '内科'),
              ('2026-10-02', '专家门诊', '内科'), ('2026-10-03', '急诊', '内科'),
              ('2026-10-04', '复诊', '内科');
        ''')
        with patch.object(routes.DataVisualizer, 'create_outpatient_trend_chart', return_value=None):
            response = self.client.post('/analytics/api/outpatient/trends', json={'start_date': '2026-10-01', 'end_date': '2026-10-31'})
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.json['analysis']['总量'], 2)
        self.assertTrue(response.json['evidence']['warnings'])

    def test_anonymous_request_is_rejected(self):
        with self.client.session_transaction() as session:
            session.clear()
        response = self.client.post('/analytics/api/finance/summary', json={})
        self.assertEqual(response.status_code, 401)

    def test_expense_absence_is_unknown(self):
        self.conn.executescript('''
            CREATE TABLE department_revenue (date TEXT, department TEXT, total_income REAL);
            INSERT INTO department_revenue VALUES ('2026-10-01', '内科', 300);
        ''')
        result = routes.get_department_finance_data('2026-10-01', '2026-10-31')
        self.assertEqual(result['income'], [300])
        self.assertEqual(result['expense'], [None])
        self.assertTrue(result['warnings'])

    def test_finance_totals_and_real_csv_export(self):
        self.conn.executescript('''
            CREATE TABLE finance_summary (date TEXT, type TEXT, amount REAL);
            INSERT INTO finance_summary VALUES ('2026-10-01', 'income', 100),
                ('2026-10-02', 'expense', 40), ('2026-11-01', 'income', 200),
                ('2026-11-02', 'expense', 80), ('2026-12-01', 'income', 900);
        ''')
        url = '?start_date=2026-10-01&end_date=2026-11-30'
        response = self.client.get('/analytics/api/financial/analysis' + url)
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.json['data']['totals'], {'income': 300, 'expense': 120, 'balance': 180, 'balance_rate': 60})
        exported = self.client.get('/analytics/api/financial/export' + url)
        self.assertEqual(exported.status_code, 200)
        self.assertEqual(exported.mimetype, 'text/csv')
        content = exported.data.decode('utf-8-sig')
        self.assertIn('2026-10-01', content)
        self.assertNotIn('2026-12-01', content)
        missing_expense = self.client.get('/analytics/api/financial/analysis?start_date=2026-12-01&end_date=2026-12-31')
        self.assertEqual(missing_expense.json['data']['totals']['income'], 900)
        self.assertIsNone(missing_expense.json['data']['totals']['expense'])
        self.assertIsNone(missing_expense.json['data']['totals']['balance'])
        for path in ('/analytics/api/financial/analysis', '/analytics/api/financial/export'):
            self.assertEqual(self.client.get(path + '?start_date=2026-02-30&end_date=2026-03-31').status_code, 400)
            self.assertEqual(self.client.get(path + '?start_date=2026-12-01&end_date=2026-10-01').status_code, 400)
            self.assertEqual(self.client.get(path + '?start_date=2026-10-01').status_code, 400)

    def test_finance_invalid_or_missing_month_never_produces_difference(self):
        self.conn.executescript('''
            CREATE TABLE finance_summary (date TEXT, type TEXT, amount REAL);
            INSERT INTO finance_summary VALUES ('2026-10-01', 'income', 100),
                ('2026-10-02', 'expense', 40), ('2026-12-01', 'income', 100),
                ('2026-12-02', 'expense', 40);
        ''')
        url = '/analytics/api/financial/analysis?start_date=2026-10-01&end_date=2026-12-31'
        self.assertIsNone(self.client.get(url).json['data']['totals']['balance'])
        self.conn.execute("INSERT INTO finance_summary VALUES ('2026-11-01','income', 100)")
        self.conn.execute("INSERT INTO finance_summary VALUES ('2026-11-02','expense', 40)")
        self.conn.execute("INSERT INTO finance_summary VALUES ('invalid','income', 10)")
        self.assertIsNone(self.client.get(url).json['data']['totals']['balance'])

    def test_finance_invalid_range_clears_old_values(self):
        script = Path(__file__).resolve().parents[1] / 'static/js/financial-analysis.js'
        node = r'''
        const fs = require('fs'), vm = require('vm'), assert = require('assert');
        const elements = {};
        function element(id) { return elements[id] ||= {value:'', textContent:'', addEventListener(name, fn) {this[name] = fn;}}; }
        const rows = [];
        element('finance-trend-details').querySelector = () => ({
            replaceChildren() {rows.length=0;},
            insertRow() {
                const cells = []; rows.push(cells);
                return {append(n) {cells.push(n);}, insertCell() {const cell={}; cells.push(cell); return cell;}};
            }
        });
        global.document = {getElementById: element, createElement() {return {};},
            addEventListener(name, fn) {if (name === 'DOMContentLoaded') fn();}};
        global.window = {addEventListener() {}};
        global.fetch = async () => ({ok:true, json: async () => ({success:true, data:{
            periods:['2026-09','2026-10','2026-11'],
            summary:[{date:'2026-09-10',type:'income',amount:9000},{date:'2026-11-01',type:'income',amount:0}],
            totals:{income:9000,expense:2000,balance:7000,balance_rate:77.78},composition:{},department:{}}})});
        vm.runInThisContext(fs.readFileSync(process.argv[1], 'utf8'));
        setImmediate(() => {
            assert(element('metric-totalRevenue').textContent.includes('9,000'));
            assert.strictEqual(rows.length,3);
            assert.strictEqual(rows[1][1].textContent,'缺失');
            assert.strictEqual(rows[2][1].textContent,'¥0.00');
            element('finance-start').value = '2026-12-01'; element('finance-end').value = '2026-10-01';
            element('finance-filter').submit({preventDefault() {}});
            assert.strictEqual(element('metric-totalRevenue').textContent, '—');
            assert.strictEqual(element('metric-balance').textContent, '—');
            assert(element('finance-trend-details').hidden);
            assert(element('finance-status').textContent.includes('有效'));
        });
        '''
        subprocess.run(['node', '-e', node, str(script)], check=True, capture_output=True, text=True)


if __name__ == '__main__':
    unittest.main()

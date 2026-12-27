"""专题页和报告在合成数据下保留期间缺口。"""
from contextlib import contextmanager
from datetime import date
import re
import sqlite3
import unittest
from unittest.mock import patch

from flask import Flask

from app.services import topic_summary


class TopicConsistency(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.conn.executescript("""
            CREATE TABLE visits (visit_date TEXT, visit_type TEXT, department TEXT, patient_id TEXT);
            INSERT INTO visits VALUES
              ('2026-01-02','门诊','内科','A'), ('2026-03-02','门诊','内科','B');
            CREATE TABLE drg_records (record_date TEXT, department TEXT, total_cost REAL, weight_score REAL);
            INSERT INTO drg_records VALUES
              ('2026-01-02','内科',100,1), ('2026-03-02','内科',0,1);
            CREATE TABLE 门诊量 (日期 TEXT, 科室 TEXT, 专科 TEXT, 数量 REAL);
            CREATE TABLE 目标值 (年 TEXT, 月 TEXT, 科室 TEXT, 专科 TEXT, 目标值 REAL);
            INSERT INTO 门诊量 VALUES ('2026-11-02','内科','A',50), ('2026-12-02','内科','A',30);
            INSERT INTO 目标值 VALUES ('2026','11','内科','A',100), ('2026','12','内科','A',100);
        """)
        self.app = Flask(__name__)
        self.app.config.update(DATABASE_PATH='synthetic', DEMO_MODE=False)
        @contextmanager
        def read_snapshot(*args, **kwargs):
            yield self.conn
        self.patches = [
            patch.object(topic_summary, 'snapshot', read_snapshot),
            patch.object(topic_summary, 'today', return_value=date(2026, 12, 26)),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.conn.close()

    def render_context(self, topic, query):
        with self.app.test_request_context('/?' + query):
            with patch.object(topic_summary, 'render_template', side_effect=lambda name, **kwargs: kwargs):
                return topic_summary.topic_page(topic, 'unused')

    def test_patient_and_drg_months_show_missing_and_preserve_zero(self):
        query = 'start=2026-01-01&end=2026-03-31'
        for topic in ('patient', 'drg'):
            with self.subTest(topic=topic):
                context = self.render_context(topic, query)
                item = context['items'][0]
                self.assertEqual([row['period'] for row in item['rows']], ['2026-01', '2026-02', '2026-03'])
                self.assertIsNone(item['rows'][1]['value'])
                self.assertEqual(item['rows'][1]['records'], 0)
                self.assertIn('仅含可用记录', item['text'])
        drg = self.render_context('drg', query)
        cost = next(item for item in drg['items'] if item['label'] == 'DRG总成本')
        self.assertEqual(cost['rows'][2]['value'], 0)
        self.assertEqual(cost['rows'][2]['records'], 1)

    def test_report_keeps_gap_and_does_not_draw_across_it(self):
        with self.app.test_request_context('/?start=2026-01-01&end=2026-03-31&export=html'):
            response = topic_summary.topic_page('drg', 'unused')
            response.direct_passthrough = False
            body = response.get_data(as_text=True)
        self.assertIn('2026-02', body)
        self.assertIn('缺失', body)
        self.assertIn('仅含可用记录', body)
        figures = re.findall(r'<svg\b.*?</svg>', body, re.DOTALL)
        self.assertTrue(figures)
        self.assertTrue(all('<polyline' not in figure for figure in figures))
        self.assertIn('>0.0<', body)

    def test_doctor_target_requires_finished_full_month_and_can_be_corrected(self):
        current = self.render_context('doctor', 'start=2026-12-01&end=2026-12-31')
        performance = next(item for item in current['items'] if item['label'] == '门诊目标完成率')
        self.assertEqual(performance['text'], '暂无数据')
        self.assertTrue(performance['warnings'])
        previous = self.render_context('doctor', 'start=2026-11-01&end=2026-11-30')
        performance = next(item for item in previous['items'] if item['label'] == '门诊目标完成率')
        self.assertEqual(performance['text'], '50 %')

    def test_very_long_period_never_draws_a_line_across_unobserved_months(self):
        query = 'start=1850-01-01&end=2026-03-31'
        context = self.render_context('drg', query)
        item = context['items'][0]
        self.assertEqual([row['period'] for row in item['rows']], ['2026-01', '2026-03'])
        self.assertIn('不绘制趋势图', str(item['warnings']))
        with self.app.test_request_context('/?' + query + '&export=html'):
            response = topic_summary.topic_page('drg', 'unused')
            response.direct_passthrough = False
            body = response.get_data(as_text=True)
        self.assertNotIn('<svg', body)


if __name__ == '__main__':
    unittest.main()

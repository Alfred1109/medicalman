import importlib.util
import pathlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch

MODULE = pathlib.Path(__file__).resolve().parents[1] / 'app/services/analysis_report.py'
spec = importlib.util.spec_from_file_location('medical_analysis_report', MODULE)
report = importlib.util.module_from_spec(spec)
spec.loader.exec_module(report)


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.runs = [{
            'status': 'completed', 'created_at': '2026-12-26 10:00',
            'query': '比较各科室收入 <script>alert(1)</script>',
            'answer': '收入增长，可能与业务量有关。', 'warnings': ['缺少成本数据'],
            'citations': ['收入表，按月求和'], 'steps': ['检查数据完整性'],
            'tables': [{'headers': ['科室', '1月', '2月', '3月', '4月', '5月', '6月', '7月'],
                        'rows': [['康复科', 1, 2, None, 4, 5, 6, 7]]}],
            'charts': [{'title': '收入变化', 'unit': '元', 'points': [
                {'period': '2026-01', 'department': '康复科', 'value': 300},
                {'period': '2026-02', 'department': '康复科', 'value': None},
                {'period': '2026-03', 'department': '康复科', 'value': 600}]}],
        }]

    def test_html_escapes_content_and_keeps_full_wide_table(self):
        content, mime, name = report.render_report(self.runs, 'html')
        html = content.decode('utf-8')
        self.assertEqual(mime, 'text/html; charset=utf-8')
        self.assertEqual(name, 'medical-analysis.html')
        self.assertIn('&lt;script&gt;', html)
        self.assertNotIn('<script>', html)
        self.assertIn('7月', html)
        self.assertIn('缺失', html)
        self.assertIn('第 2/2 组字段', html)
        self.assertIn('缺少成本数据', html)
        self.assertIn('收入表，按月求和', html)
        self.assertNotIn('<polyline', html)
        self.assertIn('role="img"', html)

    def test_status_and_empty_states_are_truthful(self):
        html = report.render_html([{'status': 'failed', 'query': '查询', 'message': '数据库不可用'}])
        self.assertIn('分析失败', html)
        self.assertIn('数据库不可用', html)
        self.assertNotIn('已完成', html)
        self.assertIn('没有可导出的分析记录', report.render_html([]))

    def test_partial_aggregate_is_visible_and_does_not_connect_complete_periods(self):
        self.runs[0]['charts'][0]['points'][1].update(value=120, incomplete=True)
        html = report.render_html(self.runs)
        self.assertIn('120（部分）', html)
        self.assertIn('空心点', html)
        self.assertEqual(html.count('<circle '), 3)
        self.assertNotIn('<polyline', html)

    def test_dashboard_titles_and_alert_statuses_are_readable_and_escaped(self):
        run = {
            'status': 'pending', 'query': '仪表盘指标与图表',
            'tables': [
                {'title': '核心指标', 'headers': ['指标', '数值'], 'rows': [('门诊量', '12人次')]},
                {'title': '收入构成', 'headers': ['收入类别', '金额（元）'], 'rows': [['检查', 300]]},
                {'title': '科室工作量', 'headers': ['科室', '门诊量'], 'rows': [['内科', 12]]},
                {'title': '入院诊断分布', 'headers': ['诊断组', '入院量（人次）'], 'rows': [['呼吸', 3]]},
                {'title': '警报 <script>', 'headers': ['时间', '类型', '描述', '状态'],
                 'rows': [['今天', '提醒', '复核', status] for status in
                          ['pending', 'new', 'processing', 'resolved', 'ignored', '<script>']]},
            ],
            'charts': [{'title': '门诊量趋势', 'unit': '人次', 'points': [
                {'period': '2026-12', 'department': None, 'value': 12}]}],
        }
        html = report.render_html([run])
        for title in ['核心指标', '收入构成', '科室工作量', '入院诊断分布', '门诊量趋势']:
            self.assertIn(title, html)
        for status in ['等待处理', '新建', '处理中', '已解决', '已忽略']:
            self.assertIn(status, html)
        self.assertIn('警报 &lt;script&gt;', html)
        self.assertNotIn('<script>', html)
        self.assertIn('&lt;script&gt;', html)

    def test_every_run_status_has_a_chinese_label(self):
        for status in ['pending', 'queued', 'running', 'completed', 'failed',
                       'cancelled', 'needs_input', 'no_data']:
            with self.subTest(status=status):
                html = report.render_html([{'status': status}])
                self.assertIn(report._STATUS[status], html)
                self.assertNotIn('状态未知', html)

    def test_actual_pdf_chinese_text_and_multi_page_table(self):
        self.runs[0]['tables'][0]['rows'] = [[f'第{i}科', 1, 2, 3, 4, 5, 6, 7] for i in range(85)]
        data, mime, name = report.render_report(self.runs)
        self.assertEqual(mime, 'application/pdf')
        self.assertEqual(name, 'medical-analysis.pdf')
        self.assertTrue(data.startswith(b'%PDF-'))
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / 'report.pdf'
            path.write_bytes(data)
            text = subprocess.check_output(['pdftotext', '-layout', str(path), '-'], text=True)
            self.assertIn('医疗运营分析报告', text)
            self.assertIn('第84科', text)
            self.assertIn('缺少成本数据', text)
            self.assertGreaterEqual(text.count('科室'), 2)

    def test_pdf_warning_block_stays_together_when_it_fits_a_page(self):
        run = {'status': 'completed', 'query': '核查指标',
               'answer': '\n'.join(f'分析结果第 {i} 行' for i in range(23)),
               'warnings': [f'注意事项第 {i} 条，请核对数据完整性。' for i in range(1, 5)]}
        data, _, _ = report.render_report([run])
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / 'report.pdf'
            path.write_bytes(data)
            pages = subprocess.check_output(['pdftotext', '-layout', str(path), '-'], text=True).split('\f')
        warning_page = next(page for page in pages if '注意事项第 1 条' in page)
        for warning in run['warnings']:
            self.assertIn(warning, warning_page)

    def test_pdf_warning_block_can_span_pages_when_taller_than_a_page(self):
        warnings = [f'核查标记{i:03d}：请核对数据完整性。' for i in range(100)]
        data, _, _ = report.render_report([{'status': 'completed', 'warnings': warnings}])
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / 'report.pdf'
            path.write_bytes(data)
            pages = subprocess.check_output(['pdftotext', '-layout', str(path), '-'], text=True).split('\f')
        self.assertGreater(sum('核查标记' in page for page in pages), 1)
        for i in range(100):
            self.assertEqual(sum(page.count(f'核查标记{i:03d}') for page in pages), 1)

    def test_invalid_format(self):
        with self.assertRaises(ValueError):
            report.render_report([], 'docx')

    def test_pdf_render_errors_are_not_html_success(self):
        with patch.object(report.shutil, 'which', return_value=None):
            with self.assertRaisesRegex(RuntimeError, 'PDF'):
                report._pdf_with_browser('<p>test</p>')


if __name__ == '__main__':
    unittest.main()

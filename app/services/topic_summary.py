"""旧版专题页的演示图表仅在独立演示环境显示。"""
from datetime import date, timedelta
from io import BytesIO

from flask import current_app, render_template, request, send_file

from .analysis_agent import departments, today
from .analysis_experts import amount
from .analysis_report import render_report
from .metrics import METRICS, MetricError, periods_in_range, query_metric, require_closed_months
from .safe_query import snapshot

TOPICS = {
    'patient': ('患者分析', '患者标识仅用于库内去重。当前未提供年龄、来源和满意度的核定口径。',
                ('patients', 'outpatient_patients', 'visits')),
    'drg': ('DRG 分析', '按记录日期统计。尚未核定病组分组及结算口径，不能据此推算医保支付金额。',
            ('drg_cases', 'drg_cost', 'cmi')),
    'doctor': ('医生绩效', '尚未接入医生个人的绩效核算规则。下方只展示门诊工作量与目标，不作个人排名。',
               ('outpatient', 'performance')),
}


def topic_page(topic, demo_template):
    if current_app.config.get('DEMO_MODE'):
        return render_template(demo_template)
    title, note, keys = TOPICS[topic]
    last_day = today().replace(day=1) - timedelta(days=1)
    start = request.args.get('start', last_day.replace(day=1).isoformat())
    end = request.args.get('end', last_day.isoformat())
    department = request.args.get('department', '').strip()
    scope = department or '全院'
    items, tables, charts = [], [], []
    with snapshot(current_app.config['DATABASE_PATH']) as conn:
        directory = departments(conn)
        for key in keys:
            item = dict(METRICS[key], text='暂无数据', warnings=[], rows=[])
            try:
                if department and department not in directory:
                    raise MetricError('未找到所选科室，请确认科室名称。')
                if key == 'performance':
                    require_closed_months(start, end, today())
                metric = query_metric(conn, key, start, end, [department] if department else [], 'month')
                item['warnings'] = metric['warnings']
                if metric['total'] is not None:
                    qualifier = '（仅含可用记录）' if metric.get('incomplete') else ''
                    item['text'] = f"{amount(metric['total'])} {metric['unit']}{qualifier}"
                    periods = periods_in_range(date.fromisoformat(metric['start']),
                                               date.fromisoformat(metric['end']), 'month')
                    dense = len(periods) <= 2000
                    if dense:
                        observed = {row['period']: row for row in metric['rows']}
                        item['rows'] = [observed.get(period, dict(period=period, department=None,
                                                                 value=None, records=0))
                                        for period in periods]
                    else:
                        item['rows'] = metric['rows']
                        item['warnings'].append('补齐缺期后超过 2000 个月，仅列出已有记录，不绘制趋势图。')
                    item['maximum'] = max((row['value'] or 0 for row in item['rows']), default=0)
                    tables.append(dict(title=item['label'], headers=['月份', item['unit'], '记录数'],
                                       rows=[[r['period'], r['value'], r['records']] for r in item['rows']]))
                    if dense:
                        charts.append(dict(title=item['label'], unit=item['unit'], points=item['rows']))
            except MetricError as exc:
                item['warnings'] = [str(exc)]
            items.append(item)
    if request.args.get('export') == 'html':
        run = dict(query=f'{title} · {scope} · {start} 至 {end}', status='completed' if tables else 'no_data',
                   answer='\n'.join(f"{i['label']} {i['text']}" for i in items),
                   warnings=[note] + [f"{i['label']} · {w}" for i in items for w in i['warnings']],
                   citations=[i['definition'] for i in items], charts=charts, tables=tables)
        data, mime, name = render_report([run], 'html')
        return send_file(BytesIO(data), mimetype=mime, download_name=name, as_attachment=True)
    return render_template('analysis/verified-summary.html', title=title, note=note, items=items,
                           topic=topic, start=start, end=end, directory=directory, department=department)

"""Render an authorised analysis conversation as a self-contained report.

This module never reads a database or makes a network request. The caller owns
access control and supplies the authorised runs in chronological order.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from html import escape
import math
from pathlib import Path
import shutil
import subprocess
import tempfile


_STATUS = {
    'pending': '等待处理', 'queued': '等待处理', 'running': '分析中', 'completed': '已完成',
    'failed': '分析失败', 'cancelled': '已停止', 'needs_input': '需要补充信息',
    'no_data': '没有符合条件的数据',
}
# Business-table statuses are translated only in status columns, so values in
# other columns retain their original business meaning.
_TABLE_STATUS = {
    **_STATUS,
    'new': '新建', 'processing': '处理中', 'resolved': '已解决',
    'ignored': '已忽略', 'scheduled': '已安排', 'in_progress': '进行中',
    'active': '进行中', 'discharged': '已出院', 'acknowledged': '已确认',
    'closed': '已关闭', 'paused': '已暂停', 'interrupted': '已中断',
}
_STYLE = '''
@page { size: A4; margin: 18mm 17mm 19mm; }
* { box-sizing: border-box; }
html { color: #263632; font-family: "Noto Sans CJK SC", "Microsoft YaHei", sans-serif; font-size: 10pt; }
body { margin: 0; line-height: 1.55; overflow-wrap: anywhere; }
h1 { font-size: 23pt; line-height: 1.3; margin: 0 0 5mm; color: #193e35; }
h2 { font-size: 15pt; color: #193e35; margin: 0 0 3mm; }
h3 { font-size: 11pt; color: #284f46; margin: 5mm 0 2mm; break-after: avoid; }
p { margin: 2mm 0; white-space: pre-wrap; }
.cover { border-bottom: 2px solid #376f60; padding-bottom: 5mm; margin-bottom: 8mm; }
.meta, .note { color: #586d66; font-size: 9pt; }
.run { margin: 0 0 9mm; padding: 0 0 7mm; border-bottom: 1px solid #d6e1dd; }
.run-head { break-after: avoid; }
.investigation, .sources { break-inside: avoid; }
.status { display: inline-block; color: #355c50; padding: 1mm 2mm; background: #e8f1ed; border-radius: 2mm; font-size: 9pt; }
.question { font-weight: 600; padding: 3mm 4mm; border-left: 2px solid #4e8a78; background: #f1f6f3; }
.warning { border-left: 2px solid #bb8745; padding: 2mm 4mm; background: #fdf7ed; margin: 3mm 0; break-inside: avoid; }
ul { padding-left: 5mm; margin: 2mm 0; }
li { margin: 1mm 0; }
table { border-collapse: collapse; width: 100%; table-layout: fixed; margin: 2mm 0 4mm; font-size: 8.5pt; }
thead { display: table-header-group; }
tr { break-inside: avoid; }
th, td { border: 1px solid #d7e1dd; padding: 2mm; text-align: left; vertical-align: top; overflow-wrap: anywhere; word-break: break-all; }
th { background: #edf4f0; font-weight: 600; }
.chart { margin: 2mm 0 4mm; break-inside: avoid; }
.chart svg { display: block; width: 100%; height: auto; max-height: 75mm; }
.chart-caption { color: #586d66; font-size: 8.5pt; }
@media screen { body { max-width: 210mm; margin: 12mm auto; padding: 12mm; box-shadow: 0 1mm 5mm #c8d2ce; } }
'''


def _e(value):
    if value is None:
        return '缺失'
    if isinstance(value, float) and not math.isfinite(value):
        return '缺失'
    return escape(str(value), quote=True)


def _text(value):
    return _e(value).replace('\n', '<br>')


def _items(items):
    return '<ul>' + ''.join('<li>' + _text(item) + '</li>' for item in items) + '</ul>' if items else ''


def _table(table, number):
    headers = table.get('headers') or []
    rows = table.get('rows') or []
    title = table.get('title') or f'数据表 {number}'
    if not headers:
        return '<p class="note">表格未提供字段名称，无法展示。</p>'
    # Split wide tables into consecutive column groups, repeating the first
    # column as a reference. Every source field is retained in the output.
    groups = [list(range(len(headers)))] if len(headers) <= 6 else [
        [0] + list(range(i, min(i + 5, len(headers))))
        for i in range(1, len(headers), 5)
    ]
    parts = []
    for index, columns in enumerate(groups):
        label = f'（第 {index + 1}/{len(groups)} 组字段）' if len(groups) > 1 else ''
        parts.append(f'<h3>{_text(title)}{label}</h3>')
        parts.append('<table><thead><tr>' + ''.join(f'<th scope="col">{_text(headers[i])}</th>' for i in columns) + '</tr></thead><tbody>')
        if not rows:
            parts.append(f'<tr><td colspan="{len(columns)}">没有符合条件的数据</td></tr>')
        for row in rows:
            values = row if isinstance(row, (list, tuple)) else []
            cells = []
            for i in columns:
                value = values[i] if i < len(values) else None
                if str(headers[i]).strip().lower() in {'状态', 'status'} and isinstance(value, str):
                    value = _TABLE_STATUS.get(value.lower(), value)
                cells.append(f'<td>{_text(value)}</td>')
            parts.append('<tr>' + ''.join(cells) + '</tr>')
        parts.append('</tbody></table>')
    return ''.join(parts)


def _chart(chart):
    title = chart.get('title') or '数据图'
    unit = chart.get('unit') or ''
    points = chart.get('points') or []
    # Preserve missing observations as gaps. No interpolation or zero filling.
    periods = sorted({str(p.get('period')) for p in points if isinstance(p, dict) and p.get('period') is not None})
    grouped = defaultdict(dict)
    partial = set()
    for p in points:
        if not isinstance(p, dict) or p.get('period') is None:
            continue
        value = p.get('value')
        try:
            number = float(value) if value is not None and not isinstance(value, bool) else None
            if number is not None and not math.isfinite(number):
                number = None
        except (ValueError, TypeError):
            number = None
        name, period = str(p.get('department') or '全部'), str(p['period'])
        grouped[name][period] = number
        if p.get('incomplete') and number is not None:
            partial.add((name, period))
    valid = [v for group in grouped.values() for v in group.values() if v is not None]
    heading = f'<h3>{_text(title)}</h3>'
    if not valid or not periods:
        return heading + '<p class="note">没有可绘制的数据。</p>'
    # Fixed view box makes the same SVG suitable for browser and PDF rendering.
    width, height = 720, 250
    left, right, top, bottom = 80, 25, 25, 65
    ymin, ymax = min(0, min(valid)), max(0, max(valid))
    if ymin == ymax:
        ymin, ymax = (0, 1) if ymin == 0 else (min(0, ymin * .9), ymax * 1.1)
    def x(i):
        return left + ((width-left-right)/2 if len(periods) == 1 else i*(width-left-right)/(len(periods)-1))
    def y(v):
        return top + (ymax-v)*(height-top-bottom)/(ymax-ymin)
    colors = ['#246751', '#aa6737', '#5476a6', '#8e5792', '#957c2b', '#516c75']
    svg = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" role="img" aria-label="{_e(title)}">',
           f'<line x1="{left}" y1="{top}" x2="{left}" y2="{height-bottom}" stroke="#a4b9b0"/>',
           f'<line x1="{left}" y1="{height-bottom}" x2="{width-right}" y2="{height-bottom}" stroke="#a4b9b0"/>']
    for n in range(4):
        v = ymin+(ymax-ymin)*n/3
        svg.append(f'<text x="{left-6}" y="{y(v)+4:.1f}" text-anchor="end" font-size="12" fill="#586d66">{_e(format(v, ".4g"))}</text>')
    # Too many labels overlap, while the underlying values remain in the table.
    stride = max(1, math.ceil(len(periods)/6))
    for i, period in enumerate(periods):
        if i % stride == 0 or i == len(periods)-1:
            svg.append(f'<text x="{x(i):.1f}" y="{height-bottom+18}" text-anchor="middle" font-size="11" fill="#586d66">{_e(period)}</text>')
    for idx, (name, values) in enumerate(sorted(grouped.items())):
        color = colors[idx % len(colors)]
        segment = []
        for i, period in enumerate(periods):
            value = values.get(period)
            # 覆盖不完整的合计仍可查阅，但不与前后完整期间相连。
            if value is None or (name, period) in partial:
                if len(segment) > 1:
                    svg.append(f'<polyline fill="none" stroke="{color}" stroke-width="2" points="{" ".join(segment)}"/>')
                segment = []
                if value is not None:
                    svg.append(f'<circle cx="{x(i):.1f}" cy="{y(value):.1f}" r="3.5" fill="white" stroke="{color}" stroke-width="2"/>')
                continue
            xp, yp = x(i), y(value)
            segment.append(f'{xp:.1f},{yp:.1f}')
            svg.append(f'<circle cx="{xp:.1f}" cy="{yp:.1f}" r="3.5" fill="{color}"/>')
        if len(segment) > 1:
            svg.append(f'<polyline fill="none" stroke="{color}" stroke-width="2" points="{" ".join(segment)}"/>')
    svg.append('</svg>')
    legend = '　'.join(
        f'<span><span aria-hidden="true" style="display:inline-block;width:10px;height:10px;'
        f'background:{colors[index % len(colors)]};margin-right:3px"></span>{_text(name)}</span>'
        for index, name in enumerate(sorted(grouped))
    )
    # Chart data remain readable even when SVG is inaccessible or colors repeat.
    note = '缺失数据不连线。' + ('空心点仅含部分记录，不参与连线。' if partial else '')
    values_table = {'headers': ['时间', '科室', f'数值（{unit}）' if unit else '数值'],
                    'rows': [[p.get('period'), p.get('department') or '全部',
                              f"{p['value']}（部分）" if p.get('incomplete') and p.get('value') is not None else p.get('value')]
                             for p in points if isinstance(p, dict)]}
    return heading + '<div class="chart">' + ''.join(svg) + f'<p class="chart-caption">{legend}　单位：{_text(unit) if unit else "未提供"}。{note}</p></div>' + _table(values_table, '（图表明细）')


def _evidence(result):
    """展示会话保存的证据，兼容旧记录。"""
    mapping = result.get('evidence')
    if not isinstance(mapping, dict) or not isinstance(mapping.get('items'), list):
        return ''
    items = [item for item in mapping['items'] if isinstance(item, dict)]
    if not items:
        return ''
    rows, groups = [], {}
    for item in items:
        period = item.get('period') if isinstance(item.get('period'), dict) else {}
        departments = item.get('departments') if isinstance(item.get('departments'), list) else []
        scope = '、'.join(str(value) for value in departments) if departments else '全院'
        span = f"{period.get('start') or '未提供'}\n至 {period.get('end') or '未提供'}"
        identifier = item.get('id') or '未编号'
        value, unit = item.get('value'), item.get('unit') or ''
        if unit == '%' and isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
            formatted = format(value, '.6g')
        else:
            formatted = str(value) if value is not None else '缺失'
        comparison = item.get('comparison')
        if item.get('role') == 'change_rank' and isinstance(comparison, dict):
            formatted = (f"{formatted}{unit}\n本期 {comparison.get('current')}{unit}"
                         f"\n对照 {comparison.get('prior')}")
        rows.append([identifier, item.get('label') or '未提供', scope, span,
                     formatted + unit, item.get('metric_version') or '未记录'])
        citations = item.get('citations') if isinstance(item.get('citations'), list) else []
        components = item.get('components')
        # 排名中各科室通常共享同一来源，将详情归组保留逐行映射。
        comparison_group = comparison
        if item.get('role') == 'change_rank' and isinstance(comparison, dict):
            comparison_group = {'period': comparison.get('period'), 'citations': comparison.get('citations'),
                                'comparable': comparison.get('comparable')}
        group_key = (str(item.get('label')), str(item.get('definition')), str(item.get('verification')),
                     tuple(str(c) for c in citations), str(components),
                     str(comparison_group))
        if group_key not in groups:
            groups[group_key] = {'item': item, 'identifiers': []}
        groups[group_key]['identifiers'].append(identifier)
    details = []
    for group in groups.values():
        item, identifiers = group['item'], group['identifiers']
        title = str(identifiers[0]) if len(identifiers) == 1 else f'{identifiers[0]} 等 {len(identifiers)} 项'
        details.append(f'<h3>证据 {_text(title)} · {_text(item.get("label") or "未提供")}</h3>')
        if item.get('definition'):
            details.append('<p>' + _text(item['definition']) + '</p>')
        if item.get('verification'):
            details.append('<p class="note">' + _text(item['verification']) + '</p>')
        citations = item.get('citations')
        if isinstance(citations, list) and citations:
            details.append('<p>来源引用</p>' + _items(citations))
        else:
            details.append('<p class="note">未取得对应来源引用。</p>')
        comparison = item.get('comparison')
        if isinstance(comparison, dict) and comparison.get('comparable'):
            prior = comparison.get('period') if isinstance(comparison.get('period'), dict) else {}
            if item.get('role') == 'change_rank' and len(identifiers) > 1:
                details.append('<p>对照期 ' + _text(prior.get('start')) + ' 至 ' + _text(prior.get('end'))
                               + '，各科室两期数值和变化额见上表。</p>')
            else:
                details.append('<p>对照期 ' + _text(prior.get('start')) + ' 至 ' + _text(prior.get('end'))
                               + '，数值 ' + _text(comparison.get('prior')) + _text(item.get('unit') or '') + '。</p>')
            if item.get('role') == 'change_rank' and len(identifiers) == 1:
                details.append('<p>本期数值 ' + _text(comparison.get('current'))
                               + _text(item.get('unit') or '') + '。</p>')
            baseline_sources = comparison.get('citations')
            if isinstance(baseline_sources, list) and baseline_sources:
                details.append('<p>对照期来源</p>' + _items(baseline_sources))
            else:
                details.append('<p class="note">未取得对照期来源引用。</p>')
        components = item.get('components')
        if isinstance(components, list) and components:
            component_rows = []
            for component in components:
                if not isinstance(component, dict):
                    continue
                sources = component.get('citations')
                component_rows.append([component.get('label'), component.get('value'),
                                       component.get('unit'),
                                       '；'.join(str(x) for x in sources) if isinstance(sources, list) and sources else '未取得'])
            if component_rows:
                details.append(_table({'title': '分子与分母', 'headers': ['项目', '数值', '单位', '来源引用'],
                                       'rows': component_rows}, ''))
    table = {'title': '数值与来源索引', 'headers': ['编号', '指标', '范围', '期间', '数值', '口径版本'], 'rows': rows}
    return '<div class="sources"><h3>证据索引</h3>' + _table(table, '') + ''.join(details) + '</div>'


def _synthesis(result):
    synthesis = result.get('synthesis')
    if not isinstance(synthesis, dict):
        return ''
    sections = (
        ('findings', '核心发现'), ('evidence', '依据'), ('hypotheses', '待验证解释'),
        ('counterevidence', '反向证据'), ('limitations', '局限'), ('recommendations', '建议'),
    )
    output = []
    for key, label in sections:
        entries = synthesis.get(key)
        if not isinstance(entries, list):
            continue
        lines = []
        for item in entries:
            if not isinstance(item, dict) or not isinstance(item.get('text'), str):
                continue
            identifiers = item.get('evidence_ids')
            suffix = '（' + '、'.join(str(x) for x in identifiers) + '）' if isinstance(identifiers, list) and identifiers else ''
            lines.append(item['text'] + suffix)
        if lines:
            output.append('<h3>' + _text(label) + '</h3>' + _items(lines))
    return '<div class="investigation"><h3>综合分析</h3>' + ''.join(output) + '</div>' if output else ''


def render_html(runs):
    if not isinstance(runs, list):
        raise ValueError('报告内容格式错误')
    generated = datetime.now().astimezone().strftime('%Y-%m-%d %H:%M %Z')
    parts = ['<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">',
             '<meta name="viewport" content="width=device-width,initial-scale=1">',
             '<title>医疗运营分析报告</title><style>', _STYLE,
             '</style></head><body><header class="cover"><h1>医疗运营分析报告</h1>',
             f'<p class="meta">生成时间 {escape(generated)}　共 {len(runs)} 次分析</p>',
             '<p class="note">请结合指标口径、来源及缺失情况复核结论。</p></header>']
    if not runs:
        parts.append('<p>当前会话没有可导出的分析记录。</p>')
    for index, run in enumerate(runs, 1):
        if not isinstance(run, dict):
            raise ValueError('分析记录格式错误')
        status = _STATUS.get(run.get('status'), '状态未知')
        if run.get('feedback') == 'incorrect':
            status = '已标记有误'
        if run.get('status') == 'no_data' and run.get('values'):
            status = '部分结果'
        time = run.get('created_at') or '时间未提供'
        answer = run.get('answer') or run.get('message') or '暂无分析结果。'
        parts.append('<section class="run"><div class="run-head">')
        parts.append(f'<h2>分析 {index}</h2><p class="meta">{_text(time)}　<span class="status">{_text(status)}</span></p>')
        if run.get('run_id'):
            parts.append(f'<p class="meta">分析记录 {_text(run["run_id"])}</p>')
        parts.append(f'<p class="question">{_text(run.get("query") or "未提供问题")}</p></div>')
        parts.append('<h3>分析结果</h3><p>' + _text(answer) + '</p>')
        if run.get('warnings'):
            parts.append('<div class="warning"><strong>注意事项</strong>' + _items(run['warnings']) + '</div>')
        parts.append(_synthesis(run))
        parts.append(_evidence(run))
        investigation = run.get('react') or {}
        if investigation.get('trace'):
            parts.append('<div class="investigation"><h3>调查记录</h3>')
            parts.append(_items([f"{item['label']} · {item['observation']}" for item in investigation['trace']]))
            parts.append('<p class="note">' + _text(investigation.get('reason')) + '</p></div>')
        elif run.get('steps'):
            parts.append('<h3>分析过程</h3>' + _items(run['steps']))
        if run.get('citations'):
            mapping = run.get('evidence')
            mapped = set()
            if isinstance(mapping, dict) and isinstance(mapping.get('items'), list):
                for item in mapping['items']:
                    if isinstance(item, dict) and isinstance(item.get('citations'), list):
                        mapped.update(value for value in item['citations'] if isinstance(value, str))
                    if isinstance(item, dict) and isinstance(item.get('comparison'), dict):
                        baseline = item['comparison'].get('citations')
                        if isinstance(baseline, list):
                            mapped.update(value for value in baseline if isinstance(value, str))
            other_citations = [value for value in run['citations'] if not isinstance(value, str) or value not in mapped]
            if other_citations:
                parts.append('<div class="sources"><h3>其他数据来源与依据</h3>' + _items(other_citations) + '</div>')
        for i, table in enumerate(run.get('tables') or [], 1):
            if isinstance(table, dict):
                parts.append(_table(table, i))
        for chart in run.get('charts') or []:
            if isinstance(chart, dict):
                parts.append(_chart(chart))
        parts.append('</section>')
    parts.append('</body></html>')
    return ''.join(parts)


def _pdf_with_browser(html):
    browser = next((shutil.which(name) for name in ('google-chrome', 'chromium', 'chromium-browser') if shutil.which(name)), None)
    if not browser:
        raise RuntimeError('PDF 导出需要可用的 Chromium 或兼容的 WeasyPrint 环境')
    with tempfile.TemporaryDirectory(prefix='medical-report-') as folder:
        root = Path(folder)
        source = root / 'report.html'
        dest = root / 'report.pdf'
        source.write_text(html, encoding='utf-8')
        command = [browser, '--headless', '--disable-gpu', '--disable-dev-shm-usage',
                   '--disable-background-networking', '--disable-extensions', '--disable-sync',
                   '--no-first-run', '--no-default-browser-check', '--disable-breakpad',
                   '--host-resolver-rules=MAP * ~NOTFOUND', '--no-pdf-header-footer',
                   f'--user-data-dir={root / "profile"}', f'--print-to-pdf={dest}', source.as_uri()]
        try:
            result = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=60, check=False)
            if result.returncode or not dest.is_file():
                raise RuntimeError('PDF 渲染失败，请检查浏览器运行环境')
            data = dest.read_bytes()
            if not data.startswith(b'%PDF-'):
                raise RuntimeError('PDF 渲染未生成有效文件')
            return data
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError('PDF 渲染失败或超时，请检查浏览器运行环境') from exc


def render_report(runs, format_type='pdf'):
    """Return bytes, MIME type and a safe filename for an authorised session."""
    fmt = str(format_type).lower()
    if fmt not in {'pdf', 'html'}:
        raise ValueError('仅支持 PDF 和 HTML 格式')
    html = render_html(runs)
    if fmt == 'html':
        return html.encode('utf-8'), 'text/html; charset=utf-8', 'medical-analysis.html'
    # A custom URL fetcher forbids remote content even if a future template adds it.
    try:
        from weasyprint import HTML
        def no_fetch(_url, *args, **kwargs):
            raise ValueError('报告不允许加载外部资源')
        result = HTML(string=html, url_fetcher=no_fetch).write_pdf()
        if result.startswith(b'%PDF-'):
            return result, 'application/pdf', 'medical-analysis.pdf'
    except Exception:
        pass
    return _pdf_with_browser(html), 'application/pdf', 'medical-analysis.pdf'

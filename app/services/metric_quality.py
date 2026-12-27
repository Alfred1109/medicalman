"""只读的指标期间核查。

核查结果来自调用者的只读快照。观察到记录不代表业务上报、结算或来源同步完整。
"""
from datetime import date
import calendar
import math
import sqlite3

from .metrics import (METRICS, _FIELDS, _date, _valid_date, MetricError, has_unidentified_scope, metric_filter,
                      periods_in_range, query_metric, require_closed_months, scope_changed)


def _latest_dates(conn, metric, start, end):
    """读取指标来源中的业务日期，不将它解释为数据库更新时间。"""
    if metric == 'performance':
        table, column, predicate = '门诊量', '日期', '1'
    else:
        table = METRICS[metric]['source']
        column = _FIELDS[metric][0]
        predicate = metric_filter(metric)
    columns = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
    if column not in columns:
        return None, None
    # 表名、列名和过滤条件均来自内部指标白名单。
    valid = _valid_date(column)
    sql = (f'SELECT MAX(date("{column}")), '
           f'MAX(CASE WHEN date("{column}") BETWEEN ? AND ? THEN date("{column}") END) '
           f'FROM "{table}" WHERE {valid} AND {predicate}')
    try:
        return tuple(conn.execute(sql, (start, end)).fetchone())
    except sqlite3.Error:
        return None, None


def _check(label, state, detail):
    return {'label': label, 'state': state, 'detail': detail}


def _duplicates(conn, metric, start, end):
    """只核对已知业务标识的重复候选，不读取或返回标识本身。"""
    table = METRICS[metric]['source']
    identifier = {'visits': 'visit_id', 'revenue': 'revenue_id'}.get(table)
    if not identifier or metric == 'performance':
        return _check('重复检查', 'unknown', '缺少已核定的业务记录唯一标识，无法判断重复，未自动去重。')
    columns = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
    if identifier not in columns:
        return _check('重复检查', 'unknown', '数据源未提供可检查的业务记录标识，无法判断重复，未自动去重。')
    column = _FIELDS[metric][0]
    if column not in columns:
        return _check('重复检查', 'unknown', '数据源缺少日期，无法检查所选期间的重复候选。')
    where = f'date("{column}") BETWEEN ? AND ? AND {_valid_date(column)} AND {metric_filter(metric)}'
    populated = f'NULLIF(TRIM(CAST("{identifier}" AS TEXT)), \'\') IS NOT NULL'
    try:
        counts = conn.execute(
            f'SELECT COUNT(*), SUM(CASE WHEN {populated} THEN 1 ELSE 0 END) '
            f'FROM "{table}" WHERE {where}', (start, end)).fetchone()
        count, present = counts[0], counts[1] or 0
        groups = conn.execute(
            f'SELECT COUNT(*) FROM (SELECT 1 FROM "{table}" WHERE {where} AND {populated} '
            f'GROUP BY "{identifier}" HAVING COUNT(*) > 1)', (start, end)).fetchone()[0]
    except sqlite3.Error:
        return _check('重复检查', 'unknown', '业务记录标识暂不可核查，请检查数据源。')
    if not count:
        return _check('重复检查', 'unknown', '所选期间无记录，无法核查重复候选。')
    missing = count - present
    if groups:
        return _check('重复检查', 'attention',
                      f'有 {groups} 组业务标识在期间内出现多次，请核对是否重复。'
                      + (f'另有 {missing} 条记录未提供标识，无法核查。' if missing else ''))
    if missing:
        return _check('重复检查', 'unknown',
                      f'已检查有标识的记录，未见重复候选。另有 {missing} 条记录未提供标识，无法核查。')
    return _check('重复检查', 'observed', '所选期间的业务标识未见重复候选，仍需核实该标识的业务含义。')


def _public_error(exc):
    message = str(exc)
    return '数据源读取失败，请核对来源及字段。' if message.startswith('指标查询失败') else message


def _query(conn, metric, start, end, **kwargs):
    result = query_metric(conn, metric, start, end, grain='month', **kwargs)
    for value in (result['total'], *(row['value'] for row in result['rows'])):
        if isinstance(value, (int, float)) and not math.isfinite(value):
            raise MetricError('指标结果超出有效数值范围，无法可靠计算。')
    return result


def _failed_months(conn, metric, periods, first, last):
    """总体不可算时尝试定位月份，保留每个月各自的计算边界。"""
    if len(periods) > 24:
        return []
    rows = []
    for period in periods:
        month_start = date.fromisoformat(period + '-01')
        month_end = month_start.replace(day=calendar.monthrange(month_start.year, month_start.month)[1])
        start, end = max(first, month_start).isoformat(), min(last, month_end).isoformat()
        try:
            result = _query(conn, metric, start, end)
        except MetricError as exc:
            rows.append({'period': period, 'value': None, 'records': None,
                         'state': 'unavailable', 'detail': _public_error(exc)})
        else:
            value = result['total']
            rows.append({'period': period, 'value': value, 'records': result['record_count'],
                         'state': 'empty' if not result['record_count'] else
                                  'attention' if value is None or result.get('incomplete') else 'observed'})
    return rows


def inspect_metric(conn, metric, start, end, today):
    """核对一个指标在所选日期内的汇总及数据覆盖，不返回业务明细。"""
    if not isinstance(metric, str) or metric not in METRICS:
        raise MetricError('不支持该指标。')
    first, last, now = _date(start), _date(end), _date(today)
    if first > last:
        raise MetricError('开始日期不能晚于结束日期。')
    periods = periods_in_range(first, last, 'month')
    if len(periods) > 2000:
        raise MetricError('统计周期超过 2000 个月，请缩短时间范围。')

    summary = {
        'state': 'unavailable', 'total': None, 'record_count': None,
        'latest_date': None, 'range_latest_date': None,
        'observed_months': 0, 'expected_months': len(periods),
        'warnings': [], 'checks': [], 'months': [],
    }
    try:
        if metric == 'performance':
            require_closed_months(start, end, now)
    except MetricError as exc:
        summary['warnings'].append(str(exc))
        summary['checks'] = [
            _check('时间范围', 'attention', '当前选择包含不完整或尚未结束的月份，无法计算目标完成率。'),
            _check('重复检查', 'unknown', '目标重复与实际量匹配尚未核查。'),
            _check('数据时效', 'unknown', '未核查最近业务日期，不能判断数据同步时间。'),
        ]
        return summary

    # 日期来自源表，不能代表该期间的数据已上报或结算。
    source_latest, selected_latest = _latest_dates(conn, metric, start, end)
    summary['latest_date'] = source_latest
    summary['range_latest_date'] = selected_latest
    try:
        result = _query(conn, metric, start, end, check_scope=True)
    except MetricError as exc:
        message = _public_error(exc)
        summary['warnings'].append(message)
        if '不存在' not in message and '缺少计算所需字段' not in message:
            summary['months'] = _failed_months(conn, metric, periods, first, last)
            summary['observed_months'] = sum(item['value'] is not None for item in summary['months'])
            if not summary['months']:
                summary['warnings'].append('逐月核查超过 24 个月，请缩短范围以定位异常月份。')
        duplicate = metric == 'performance' and '存在重复目标' in message
        duplicate_check = (_check('重复检查', 'attention', message) if duplicate else
                           _duplicates(conn, metric, start, end) if metric != 'performance' else
                           _check('重复检查', 'unknown', '目标重复与实际量匹配尚未完成核查。'))
        summary['checks'] = [
            _check('计算结果', 'attention', message),
            duplicate_check,
            _check('数据时效', 'unknown',
                   '最近业务日期来自门诊量表，不能代表目标表更新或同步时间。'
                   if metric == 'performance' else '最近业务日期不能代表数据更新时间或同步完成。'),
        ]
        return summary

    rows = {row['period']: row for row in result['rows']}
    for period in periods:
        row = rows.get(period)
        value = row['value'] if row else None
        summary['months'].append({
            'period': period, 'value': value,
            'records': row['records'] if row else 0,
            'state': 'empty' if row is None else 'attention' if value is None or row.get('incomplete') else 'observed',
        })
    observed = sum(item['value'] is not None for item in summary['months'])
    no_rows = sum(item['records'] == 0 for item in summary['months'])
    no_value = sum(item['records'] and item['value'] is None for item in summary['months'])
    missing = len(periods) - observed
    summary.update(total=result['total'], record_count=result['record_count'],
                   observed_months=observed, warnings=list(result['warnings']))

    missing_parts = []
    if no_rows:
        missing_parts.append(f'{no_rows} 个所选月份在查询范围内无记录')
    if no_value:
        missing_parts.append(f'{no_value} 个月有记录但无可用数值')
    missing_text = ('，'.join(missing_parts) + '，不能视为零。' if missing
                    else '所选日期范围内各月均有可用记录。记录存在不能证明上报完整。')
    checks = [_check('月份覆盖', 'attention' if missing else 'observed', missing_text)]
    changed = scope_changed(result)
    unidentified = has_unidentified_scope(result)
    if unidentified:
        checks.append(_check('科室覆盖', 'attention', '部分记录未标注科室，无法比较科室覆盖。'))
    elif 'scope_members' in result:
        observed_periods = len(result['scope_members'])
        detail = ('各月有记录的科室范围不同，不能据此推断具体缺报原因。' if changed else
                  '有记录月份的科室范围未见变化，仍不能证明应报科室已报齐。' if observed_periods >= 2 else
                  '可用于检查的有记录月份少于两个月，无法比较科室覆盖变化。')
        checks.append(_check('科室覆盖', 'attention' if changed else 'unknown', detail))
    else:
        checks.append(_check('科室覆盖', 'unknown', '数据源缺少可核验的科室维度，无法判断科室覆盖。'))

    if metric == 'performance':
        duplicate_check = _check('重复检查', 'observed', '已按科室、专科和月份检查目标重复并核对实际量与目标组合。')
    else:
        duplicate_check = _duplicates(conn, metric, start, end)
    checks.append(duplicate_check)
    checks.append(_check('数据时效', 'unknown',
                         '最近业务日期来自门诊量表，不能代表目标表更新或同步时间。'
                         if metric == 'performance' else '最近业务日期不能代表数据更新时间或同步完成。'))
    if first.day != 1 or last.day != calendar.monthrange(last.year, last.month)[1]:
        checks.append(_check('时间范围', 'unknown', '所选范围包含非完整自然月，月份结果仅覆盖所选日期。'))
    unfinished = last >= now.replace(day=1)
    if unfinished:
        checks.append(_check('期间状态', 'attention', '所选范围包含当前或未来月份，记录可能尚未完整。'))
    summary['checks'] = checks
    has_issue = (bool(result.get('incomplete')) or changed or unidentified or unfinished or duplicate_check['state'] == 'attention' or
                 any(any(word in warning for word in ('无效', '未确定', '缺少', '未纳入', '未匹配'))
                     for warning in result['warnings']))
    summary['state'] = ('empty' if not result['record_count'] and not result.get('invalid_dates') else
                        'attention' if not observed or has_issue else 'observed')
    return summary

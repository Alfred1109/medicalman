"""执行范围受限的领域分析，先核对统计口径，再根据观测决定是否下钻。"""
from collections import defaultdict
from datetime import date, timedelta
import calendar
import math

from dateutil.relativedelta import relativedelta

from .metrics import METRICS, MetricError, query_metric


def amount(value):
    if value is None:
        return '无记录'
    return f'{value:,.2f}'.rstrip('0').rstrip('.')


def difference(now, before):
    if now is None or before is None:
        return '缺少可比数据'
    if before <= 0:
        return f'相差 {amount(now - before)}，基期非正，不计算增长率'
    delta = (now - before) / before
    return f'{"增加" if delta > 0 else "减少"} {abs(delta):.2%}' if delta else '持平'


def comparison_window(plan):
    """完整自然月对整月，当月未结束则仅比较同期，明确展示实际窗口。"""
    start, end = date.fromisoformat(plan['start']), date.fromisoformat(plan['end'])
    if plan['comparison'] == 'yoy':
        shift = relativedelta(years=1)
    elif plan['comparison'] == 'mom':
        shift = relativedelta(months=1)
    elif start == end:
        shift = timedelta(days=1)
    elif start.day == 1:
        shift = relativedelta(months=(end.year - start.year) * 12 + end.month - start.month + 1)
    else:
        shift = timedelta(days=(end - start).days + 1)
    before_end = end - shift
    if isinstance(shift, relativedelta) and start.day == 1 and end.day == calendar.monthrange(end.year, end.month)[1]:
        before_end = before_end.replace(day=calendar.monthrange(before_end.year, before_end.month)[1])
    return (start - shift).isoformat(), before_end.isoformat()


def _month_end(day):
    return day.replace(day=calendar.monthrange(day.year, day.month)[1])


def _period_bounds(period, grain, window):
    """返回某个统计点在实际查询窗口中的起止日期。"""
    if grain == 'day':
        start = end = date.fromisoformat(period)
    elif grain == 'month':
        start = date.fromisoformat(period + '-01')
        end = _month_end(start)
    elif grain == 'year':
        start, end = date(int(period), 1, 1), date(int(period), 12, 31)
    else:
        return tuple(date.fromisoformat(item) for item in window)
    return max(start, date.fromisoformat(window[0])), min(end, date.fromisoformat(window[1]))


def _full_months(a, b):
    return a.day == 1 and b == _month_end(b)


def _comparable_bounds(current, prior, grain, comparison):
    """完整自然月允许月天数不同，部分月份必须按相同日界比较。"""
    a, b = current
    c, d = prior
    if a > b or c > d:
        return False
    if grain == 'day':
        return a.day == c.day if comparison in ('mom', 'yoy') else True
    if _full_months(a, b) and _full_months(c, d):
        return (b.year - a.year) * 12 + b.month - a.month == (d.year - c.year) * 12 + d.month - c.month
    if comparison in ('mom', 'yoy'):
        return a.day == c.day and b.day == d.day and (b - a).days == (d - c).days
    return (b - a).days == (d - c).days


def comparable_months(previous, current, window):
    """按实际查询边界判定两个相邻自然月能否比较。"""
    return _comparable_bounds(_period_bounds(current, 'month', window),
                              _period_bounds(previous, 'month', window), 'month', 'mom')


def _baseline_period(period, grain, comparison):
    if grain == 'month':
        shifted = date.fromisoformat(period + '-01') - (relativedelta(years=1) if comparison == 'yoy' else relativedelta(months=1))
        return shifted.isoformat()[:7]
    if grain == 'year':
        return str(int(period) - 1) if comparison == 'yoy' else None
    if grain == 'day':
        current = date.fromisoformat(period)
        shifted = current - (relativedelta(years=1) if comparison == 'yoy' else relativedelta(months=1))
        return shifted.isoformat() if shifted.day == current.day else None
    return None


def _expected_periods(window, grain):
    start, end = map(date.fromisoformat, window)
    if grain == 'total':
        return ['合计']
    current = start if grain == 'day' else start.replace(day=1, month=1 if grain == 'year' else start.month)
    out = []
    while current <= end:
        out.append(current.isoformat() if grain == 'day' else current.isoformat()[:7 if grain == 'month' else 4])
        if len(out) > 2000:
            raise MetricError('统计周期超过 2000 个，请缩短时间范围。')
        if current == date.max or (grain == 'month' and current.year == 9999 and current.month == 12) or (grain == 'year' and current.year == 9999):
            break
        if grain == 'day':
            current += timedelta(days=1)
        elif grain == 'month':
            current += relativedelta(months=1)
        else:
            current += relativedelta(years=1)
    return out


def _change(now, before, key):
    if now is None or before is None:
        return '缺少可比数据'
    if key == 'performance':
        delta = now - before
        sign = '增加' if delta > 0 else '减少' if delta < 0 else '持平'
        points = f'{sign} {amount(abs(delta))} 个百分点' if delta else sign
        return points + '；相对变化' + difference(now, before)
    return difference(now, before)


def _has_missing_periods(metric):
    return any('无记录' in message or '无匹配记录' in message for message in metric['warnings'])


def _points(metric, plan):
    points = [dict(period=r['period'], department=r['department'] or
                   ('未标注' if metric['by_department'] else '、'.join(plan['departments']) or '全院'),
                   value=r['value']) for r in metric['rows']]
    if plan['ranking']:
        points.sort(key=lambda p: (p['period'], p['value'] is None,
                                   (p['value'] or 0) * (1 if plan.get('ascending') else -1)))
    return points


def _adjacent(a, b, grain):
    if grain == 'month':
        return date.fromisoformat(a + '-01') + relativedelta(months=1) == date.fromisoformat(b + '-01')
    if grain == 'day':
        return date.fromisoformat(a) + timedelta(days=1) == date.fromisoformat(b)
    return grain == 'year' and int(a) + 1 == int(b)


def _describe(points, result, plan):
    lines, warnings = [], []
    series = defaultdict(list)
    for point in points:
        series[point['department']].append(point)
    if plan['ranking'] and points:
        latest = max(point['period'] for point in points)
        rows = [point for point in points if point['period'] == latest and point['value'] is not None]
        if rows:
            best = min(point['value'] for point in rows) if plan.get('ascending') else max(point['value'] for point in rows)
            names = [point['department'] for point in rows if point['value'] == best]
            lines.append(f"{latest}排在首位的是{'、'.join(names)}，"
                         f"{amount(best)}{result['unit']}。")
        if _has_missing_periods(result):
            warnings.append('存在科室或期间无记录，排名仅包括有记录的科室。')
    for department, rows in series.items():
        if len(rows) < 2:
            continue
        a, b = rows[-2:]
        if not _adjacent(a['period'], b['period'], result['grain']) or None in (a['value'], b['value']):
            warnings.append(f"{department}最近两个统计点不完整，不计算连续变化。")
            continue
        current_window = (plan['start'], plan['end'])
        bounds_a = _period_bounds(a['period'], result['grain'], current_window)
        bounds_b = _period_bounds(b['period'], result['grain'], current_window)
        if not _comparable_bounds(bounds_b, bounds_a, result['grain'], 'mom' if result['grain'] != 'day' else None):
            warnings.append(f"{department}最近两个统计期起止日期不一致，不计算连续变化。")
            continue
        text = (f"{department} {a['period']} 至 {b['period']}，{amount(a['value'])} → "
                f"{amount(b['value'])}{result['unit']}，{_change(b['value'], a['value'], result['metric'])}。")
        lines.append(text)
        if a['value'] > 0 and abs(b['value'] / a['value'] - 1) >= .2 - 1e-12:
            warnings.append(f"变化提醒 · {text}绝对变化幅度达到 20%，请先核对数据完整性。")
    return lines[:4], warnings[:8]


def _comparison_rows(target, prior, plan, baseline):
    """逐期、逐科室配对。缺失项保留，避免把缺数据当零。"""
    grain = plan['grain']
    comparison = plan['comparison']
    if grain == 'total' or comparison not in ('mom', 'yoy'):
        return [], []
    if grain == 'year' and comparison == 'mom':
        return [], ['按年汇总不能计算逐月环比，请选择按月统计。']
    now = {(r['period'], r['department']): r['value'] for r in target['rows']}
    before = {(r['period'], r['department']): r['value'] for r in prior['rows']}
    if plan['by_department']:
        departments = set(plan['departments']) or {dept for _, dept in (*now.keys(), *before.keys())}
        departments = sorted(departments, key=lambda value: value or '')
    else:
        departments = [None]
    periods = _expected_periods((plan['start'], plan['end']), grain)
    if len(periods) * len(departments) > 2000:
        raise MetricError('对照统计点超过 2000 个，请缩短时间或缩小科室范围。')
    rows, warnings = [], []
    for period in periods:
        previous_period = _baseline_period(period, grain, comparison)
        for department in departments:
            current = now.get((period, department))
            previous = before.get((previous_period, department)) if previous_period else None
            status = '缺少可比数据'
            if previous_period and current is not None and previous is not None:
                current_bounds = _period_bounds(period, grain, (plan['start'], plan['end']))
                prior_bounds = _period_bounds(previous_period, grain, baseline)
                if _comparable_bounds(current_bounds, prior_bounds, grain, comparison):
                    status = _change(current, previous, target['metric'])
                else:
                    status = '日期范围不等，无法比较'
            rows.append([period, previous_period or '无对应日期', department or ('未标注' if plan['by_department'] else '、'.join(plan['departments']) or '全院'), current, previous, status])
    if any(row[-1] == '缺少可比数据' for row in rows):
        warnings.append('部分科室或期间缺少可比数据，未补零或计算增长率。')
    if any(row[-1] == '日期范围不等，无法比较' for row in rows):
        warnings.append('部分统计期的日期范围不等，未计算增长率。')
    return rows, warnings


class DomainAgent:
    name = '运营量分析'
    keys = {'visits', 'outpatient', 'patients', 'outpatient_patients', 'admissions', 'surgeries', 'los'}

    def investigate(self, conn, key, plan, baseline, answer, step):
        # 按科室复算变化额，只有两期都存在的同口径科室可以比较。
        if not plan.get('allow_breakdown', True):
            return
        if key in ('los', 'patients', 'outpatient_patients', 'performance', 'cmi'):
            answer['warnings'].append('该指标不能直接相加分解贡献，请核对各组样本量和分母。')
            return
        if len(plan['departments']) == 1:
            answer['warnings'].append('仅选中一个科室，现有汇总不能证明变化原因。')
            return
        step('复核两期的科室变动额')
        current_months = query_metric(conn, key, plan['start'], plan['end'], plan['departments'], 'month', True)
        prior_months = query_metric(conn, key, *baseline, plan['departments'], 'month', True)
        if _has_missing_periods(current_months) or _has_missing_periods(prior_months):
            answer['warnings'].append('科室数据存在缺月，无法可靠分解期间变动。')
            return
        current_departments = {row['department'] for row in current_months['rows']}
        prior_departments = {row['department'] for row in prior_months['rows']}
        if current_departments != prior_departments or None in current_departments:
            answer['warnings'].append('两期科室覆盖不一致或科室未标注，无法可靠分解期间变动。')
            return
        def group(a, b):
            result = query_metric(conn, key, a, b, plan['departments'], 'total', True)
            return {row['department']: row['value'] for row in result['rows'] if row['department']}
        current, prior = group(plan['start'], plan['end']), group(*baseline)
        if current.keys() != prior.keys():
            answer['warnings'].append('两期科室覆盖不一致，无法可靠分解期间变动。')
            return
        rows = [[d, prior[d], current[d], round(current[d] - prior[d], 4)] for d in sorted(current.keys() & prior.keys())]
        if rows:
            # 存在相反方向的抵消时，优先定位与净变化同向的科室。
            net = round(math.fsum(row[-1] for row in rows), 4)
            rows.sort(key=lambda r: (r[-1] * net > 0, abs(r[-1])), reverse=True)
            meta = METRICS[key]
            answer['tables'].append(dict(title=meta['label'] + '变动分解（' + meta['unit'] + '）',
                                         headers=['科室', '基期', '本期', '变动额'], rows=rows))
            if rows[0][-1]:
                group = '与合计变化同向的科室' if net else '可比科室'
                answer['lines'].append(f"{group}中，{rows[0][0]}变动额绝对值最大，"
                                       f"变动 {amount(rows[0][-1])}{meta['unit']}。")
        answer['warnings'].append('科室差异是核查线索，不能据此确定原因。')
        return rows

    def run(self, conn, key, plan, answer, step):
        label = METRICS[key]['label']
        step(f'{self.name} · 核算{label}')
        def compute(start, end):
            result = query_metric(conn, key, start, end, plan['departments'], plan['grain'], plan['by_department'])
            if len(result['rows']) > 2000:
                raise MetricError('统计点超过 2000 个，请缩短周期或缩小科室范围。')
            if any(v is not None and not math.isfinite(v) for v in [result['total'], *(r['value'] for r in result['rows'])]):
                raise MetricError('指标数值异常，请核对源数据。')
            return result

        target = compute(plan['start'], plan['end'])
        unit = target['unit']
        scope = '、'.join(plan['departments']) or '全院'
        window = f"{plan['start']} 至 {plan['end']}"
        answer['warnings'].extend(target['warnings'])
        answer['citations'].append(f"{label} · {target['source']} · 口径 v{target['version']} · {scope} · {window} · "
                                   f"{target['record_count']} 条记录。{target['definition']} {target['reconciliation']['method']}")
        if target['total'] is None:
            answer['missing'].append(label)
            return
        points = _points(target, plan)
        answer['values'][key] = target['total']
        answer['lines'].append(f"{label}为 {amount(target['total'])}{unit}。")
        if len(points) > 1:
            answer['charts'].append(dict(title=label, unit=unit, points=points))
        rows = [[p['period'], p['department'], p['value']] for p in points]
        answer['tables'].append(dict(title=label, headers=['期间', '科室', f'{label}（{unit}）'], rows=rows))
        details, flags = _describe(points, target, plan)
        answer['lines'].extend(details)
        answer['warnings'].extend(flags)
        if key == 'profit':
            answer['warnings'].append('此处使用收支差额，不能代替会计核定利润。')
        observation = {'current': target['total'], 'prior': None, 'comparable': False}
        if plan['comparison'] or plan['investigate']:
            step('检查对照期数据与可比性')
            baseline = comparison_window(plan)
            other = compute(*baseline)
            answer['citations'].append(f"对照期 · {label} · {baseline[0]} 至 {baseline[1]} · {other['record_count']} 条记录。")
            answer['warnings'].extend('对照期 · ' + w for w in other['warnings'])
            if other['total'] is None:
                answer['missing'].append(label + '对照期')
                return observation
            reference = _points(other, plan)
            answer['tables'].append(dict(title=f'{label}对照期', headers=['期间', '科室', f'{label}（{unit}）'],
                                         rows=[[p['period'], p['department'], p['value']] for p in reference]))
            paired, pair_warnings = _comparison_rows(target, other, plan, baseline)
            answer['warnings'].extend(pair_warnings)
            if paired:
                answer['tables'].append(dict(title=f'{label}逐期对照',
                    headers=['本期', '对照期', '科室', f'本期（{unit}）', f'对照（{unit}）', '变化'], rows=paired))
            safe = _comparable_bounds(tuple(map(date.fromisoformat, (plan['start'], plan['end']))),
                                      tuple(map(date.fromisoformat, baseline)), plan['grain'], plan['comparison'])
            # 同期范围内缺失月份或部分组缺失时，不把不完整的合计当作可比值。
            if _has_missing_periods(target) or _has_missing_periods(other) or pair_warnings:
                safe = False
            if plan['grain'] == 'total' and len(_expected_periods((plan['start'], plan['end']), 'month')) > 1:
                coverage_by_department = plan['by_department'] or len(plan['departments']) > 1
                now_monthly = query_metric(conn, key, plan['start'], plan['end'], plan['departments'], 'month', coverage_by_department)
                prior_monthly = query_metric(conn, key, *baseline, plan['departments'], 'month', coverage_by_department)
                if _has_missing_periods(now_monthly) or _has_missing_periods(prior_monthly):
                    safe = False
                if coverage_by_department and {r['department'] for r in now_monthly['rows']} != {r['department'] for r in prior_monthly['rows']}:
                    safe = False
            multi_month_mom = (plan['comparison'] == 'mom' and
                               len(_expected_periods((plan['start'], plan['end']), 'month')) > 1)
            if multi_month_mom:
                answer['warnings'].append('多月环比应逐月配对；重叠周期的合计不作为月环比或原因分析依据。')
            if not safe:
                answer['warnings'].append('本期与对照期日期或数据覆盖不可比，未计算总体变化。')
            elif not multi_month_mom:
                answer['lines'].append(f"{label}与 {baseline[0]} 至 {baseline[1]} 的 "
                                       f"{amount(other['total'])}{unit} 相比，{_change(target['total'], other['total'], key)}。")
                if other['total'] > 0 and abs(target['total'] / other['total'] - 1) >= .2 - 1e-12:
                    answer['warnings'].append(f'变化提醒 · {label}相对变化幅度达到 20%，请核对数据完整性。')
            observation.update(prior=other['total'], comparable=safe and not multi_month_mom)
            if plan['investigate'] and observation['comparable'] and not plan.get('_defer'):
                self.investigate(conn, key, plan, baseline, answer, step)
        return observation


class FinanceAgent(DomainAgent):
    name = '财务分析'
    keys = {'revenue', 'expenses', 'profit'}

    def investigate(self, conn, key, plan, baseline, answer, step):
        if key == 'revenue':
            return super().investigate(conn, key, plan, baseline, answer, step)
        if key == 'profit':
            if not plan.get('allow_related', True):
                return
            step('从同一财务汇总表拆分收入与支出')
            rows = []
            for start, end in (baseline, (plan['start'], plan['end'])):
                spend_result = query_metric(conn, 'expenses', start, end, grain='month')
                net_result = query_metric(conn, 'profit', start, end, grain='month')
                spend, net = spend_result['total'], net_result['total']
                if spend is None or net is None or _has_missing_periods(spend_result) or _has_missing_periods(net_result):
                    answer['warnings'].append('财务数据缺月，无法可靠分解期间变动。')
                    return
                rows.append([start + ' 至 ' + end, round(net + spend, 2), spend, net])
            answer['tables'].append(dict(title='财务收支分解（元）', headers=['期间', '收入', '支出', '差额'], rows=rows))
            answer['lines'].append(f"财务汇总表收入变动 {amount(rows[1][1] - rows[0][1])} 元，"
                                   f"支出变动 {amount(rows[1][2] - rows[0][2])} 元。")
        answer['warnings'].append('财务表未提供费用明细，需进一步核对成本项目和结算进度。')
        return rows if key == 'profit' else None


class InsuranceAgent(DomainAgent):
    name = '医保与病组分析'
    keys = {'drg_cases', 'drg_cost', 'cmi'}

    def run(self, conn, key, plan, answer, step):
        observation = super().run(conn, key, plan, answer, step)
        answer['warnings'].append('病组记录不代表已结算，未据此推算医保支付额或盈亏。')
        if (key == 'drg_cost' and plan['investigate'] and not plan.get('_defer')
                and plan.get('allow_related', True) and key in answer['values']):
            for other in ('drg_cases', 'cmi'):
                if other not in plan['metrics']:
                    super().run(conn, other, plan, answer, step)
        return observation


class PerformanceAgent(DomainAgent):
    name = '绩效分析'
    keys = {'performance'}

    def run(self, conn, key, plan, answer, step):
        observation = super().run(conn, key, plan, answer, step)
        if key in answer['values']:
            answer['warnings'].append('工作量目标达成情况不等同于综合绩效。')
        return observation


AGENTS = {key: expert for expert in (DomainAgent(), FinanceAgent(), InsuranceAgent(), PerformanceAgent())
          for key in expert.keys}

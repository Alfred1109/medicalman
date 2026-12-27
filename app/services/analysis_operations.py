"""参数化的只读运营分析操作。数值计算和数据质量检查沿用领域服务。"""
import calendar
import math
import re
from datetime import date

from .analysis_experts import AGENTS, amount, comparison_window
from .analysis_plan import _METRIC_WORDS, _find_metrics, _number, make_plan
from .metric_quality import inspect_metric
from .metrics import (METRICS, METRIC_VERSION, MetricError, complete_value, has_unidentified_scope,
                      metric_catalog, query_metric, scope_changed)


ADDITIVE = frozenset(('revenue', 'outpatient', 'visits', 'admissions', 'surgeries', 'drg_cases', 'drg_cost'))
_NUMBER = r'(?:\d+|[一二两三四五六七八九十]+)'
_LIMIT = re.compile(r'(前|后)(' + _NUMBER + r')(?:(?:个)?名|(?=的?科室)|(?=$|[？?。！!]))')
_EXTREME = re.compile(r'(最高|最多|最低|最少)(?:的)?(' + _NUMBER + r')(?:个)?科室')
_CHANGE_EXPLICIT = re.compile(r'(环比|同比)(?:下降|减少)(?:的)?(?:金额|数值|变动额|下降额)?(?:最多|最大)(?:的)?(' + _NUMBER + r')(?:个)?科室')
_CHANGE_RANK = re.compile(r'(?:下降|降低|下跌|减少|增长|上升|增加|变化)(?:最)?(?:明显|最多|最少|最大|最小)?(?:的)?(' + _NUMBER + r')(?:个)?科室')
_FOLLOW = re.compile(r'^(?:那|再|换成|改成|改为|只看|仅看|上月|本月|同期|这个月|上个月|去年同期|按|每|逐|各)')
_PERIOD_GRAIN = re.compile(r'(?:按|每|逐|各)(?:个|自然)?(?:天|日|周|星期|月|季度|年)(?:度|份)?|趋势|走势')
_CATALOG = re.compile(r'^(?:请问|目前|现在|平台|系统|这里|支持|可以查|能查|可查|的|有|哪些|什么|指标|项目|目录|？|\?|。|！|!|\s)+$')


def _base():
    return dict(metrics=[], start=None, end=None, grain='total', departments=[],
                by_department=False, comparison=None, investigate=False, direction=None,
                allow_breakdown=True, allow_related=True, ranking=False, clarification='')


def _clarify(plan, message):
    plan['clarification'] = message
    return plan


def operation_plan(query, today, previous=None, departments=()):
    """解析特殊操作，普通问题返回 None。范围和限制由 make_plan 校验。"""
    text = re.sub(r'\s+', '', query or '')
    previous = previous if isinstance(previous, dict) else {}
    old = previous.get('operation')
    old = old if isinstance(old, dict) else {}
    if '按上次有帮助的口径' in text:
        return None
    if _CATALOG.fullmatch(text) and '指标' in text and re.search(r'哪些|什么|目录', text):
        return dict(_base(), operation={'kind': 'catalog'})
    if _CHANGE_EXPLICIT.search(text):
        kind = 'change_rank'
    elif re.search(r'(?:统计|计算|指标)?口径|如何计算|怎么计算', text):
        kind = 'definition'
    elif re.search(r'数据质量|质量核查|质量检查|质量如何', text):
        kind = 'quality'
    elif re.search(r'占(?:全院|全医院)|占比|比重|占.*(?:比例|百分之几)', text) or ('占' in text and _find_metrics(text)):
        kind = 'share'
    elif _LIMIT.search(text) or _EXTREME.search(text) or _CHANGE_RANK.search(text):
        kind = 'rank'
    elif (old.get('kind') in ('rank', 'share', 'quality', 'change_rank') and _FOLLOW.match(text)
          and not _find_metrics(text)):
        # 只有明确承接上一轮的追问才继承操作，防止普通新问题继承排名或占比。
        kind = old['kind']
    else:
        return None

    if kind == 'change_rank':
        changed = _CHANGE_EXPLICIT.search(text)
        cleaned = _CHANGE_EXPLICIT.sub(lambda m: m.group(1), text)
    elif kind == 'definition':
        cleaned = re.sub(r'(?:统计|计算|指标)?口径|如何计算|怎么计算', '', text)
    elif kind == 'quality':
        cleaned = re.sub(r'数据质量|质量核查|质量检查|质量如何', '', text)
    elif kind == 'rank':
        cleaned = _CHANGE_RANK.sub('', _EXTREME.sub('', _LIMIT.sub('', text)))
    else:
        # 只接受明确“某科室某指标占全院同指标”的分子/分母关系。
        match = re.search(r'占(?:全院|全医院)(?:的)?(.+?)(?:的)?(?:比例|占比|比重|百分之几|[？?。！!]*$)', text)
        if match:
            denominator_text = match.group(1).rstrip('的')
            cleaned = text[:match.start()] + text[match.end():]
        else:
            denominator_text = None
            cleaned = text

    # 去掉自身明确支持的操作词后，让原解析器继续拒绝其他未支持维度。
    plan = make_plan(cleaned, today, previous, departments)
    plan['operation'] = {'kind': kind}
    if kind in ('rank', 'share', 'change_rank') and _PERIOD_GRAIN.search(text):
        return _clarify(plan, '暂不支持对该操作按日、月或年分期，请明确单个期间后再查询。')
    if kind == 'change_rank':
        limit = _number(changed.group(2)) if changed else old.get('limit')
        basis = ('mom' if changed.group(1) == '环比' else 'yoy') if changed else old.get('comparison')
        plan['operation'].update(limit=limit, comparison=basis)
        if (type(limit) is not int or not 1 <= limit <= 100 or basis not in ('mom', 'yoy')):
            return _clarify(plan, '请明确环比或同比，以及 1 至 100 名的排名范围。')
        if re.search(r'百分|比率|占比|幅度|趋势|逐月|按月|每月|最明显|没有|未|没|并非|不是|不要|不需要|不用|无需|无须|不想|不必|不再|禁止|不得|别|不(?=查|看|分析|统计|核对|比较|调查|涉及|按|分|拆)', text):
            return _clarify(plan, '请明确是否按下降额排名及允许查询的范围。')
        if '同比' in text and '环比' in text:
            return _clarify(plan, '请分别选择环比或同比，便于核对比较周期。')
        if plan.get('clarification'):
            return plan
        if plan.get('investigate'):
            return _clarify(plan, '请先单独核对下降额排名，变化原因可在结果后继续调查。')
        if len(plan['metrics']) != 1 or plan['metrics'][0] not in ADDITIVE:
            return _clarify(plan, '请选择一个可按科室相加的指标。')
        if not plan.get('allow_breakdown', True) or len(plan['departments']) == 1:
            return _clarify(plan, '请明确允许按科室拆分的比较范围，至少选择两个科室或全院。')
        start, end = date.fromisoformat(plan['start']), date.fromisoformat(plan['end'])
        if (start.day != 1 or (start.year, start.month) != (end.year, end.month)
                or end.day != calendar.monthrange(end.year, end.month)[1]
                or end >= today.replace(day=1) or start.year <= 1):
            return _clarify(plan, '请选择一个已结束的完整自然月，再按环比或同比比较。')
        plan.update(comparison=basis, grain='total', by_department=True, ranking=True)
        return plan
    if kind == 'definition':
        if plan.get('clarification', '').startswith('请说明分析的起止日期'):
            plan['clarification'] = ''
        if len(plan['metrics']) != 1 and not plan['clarification']:
            _clarify(plan, '请说明需要核对口径的单个指标。')
        return plan
    if kind == 'rank':
        found = _LIMIT.search(text) or _EXTREME.search(text)
        changed = _CHANGE_RANK.search(text)
        limit = _number(found.group(2)) if found else _number(changed.group(1)) if changed else old.get('limit')
        if not isinstance(limit, int) or not 1 <= limit <= 100:
            return _clarify(plan, '请指定 1 至 100 名的排名范围。')
        plan['operation'].update(limit=limit, ascending=found.group(1) in ('后', '最低', '最少') if found else bool(old.get('ascending')))
        if changed or re.search(r'同比|环比|增长|下降|上升|变化|趋势', text):
            return _clarify(plan, '暂不支持按变化量或变化率取前几名，请说明是否按本期数值排名。')
        if plan.get('clarification'):
            return plan
        if len(plan['metrics']) != 1:
            return _clarify(plan, '排名请指定一个指标。')
        if not plan.get('allow_breakdown', True):
            return _clarify(plan, '当前限制不允许按科室拆分，请重新确认排名范围。')
        if plan['metrics'][0] in ('expenses', 'profit'):
            return _clarify(plan, '财务汇总数据没有科室维度，无法按科室排名。')
        plan['ranking'] = True
        plan['by_department'] = True
        plan['grain'] = 'total'
        return plan
    if kind == 'quality':
        if not plan.get('clarification') and len(plan['metrics']) != 1:
            return _clarify(plan, '数据质量核查请指定一个指标。')
        if not plan.get('clarification') and (plan['departments'] or not plan.get('allow_breakdown', True)):
            return _clarify(plan, '当前数据质量核查仅支持全院范围，请明确是否核查全院数据。')
        return plan

    # 占比仅针对明确的单科室与全院，复用同一指标口径，避免把不同指标直接相除。
    if not match and old.get('kind') == 'share' and _FOLLOW.match(text):
        numerator = previous.get('departments', [])
        if (re.search(r'全院|全部科室|所有科室', text) or len(numerator) != 1
                or (plan.get('departments') and plan['departments'] != numerator)):
            return _clarify(plan, '请重新明确占比的单个科室及全院分母。')
        plan['departments'] = list(numerator)
        plan['operation']['denominator'] = 'hospital'
    elif not match:
        return _clarify(plan, '请明确一个科室指标占全院同一指标的比例。')
    else:
        denominator_plan = make_plan(denominator_text, today, None, departments)
        denominator_metrics = denominator_plan['metrics']
        denominator_known = any(denominator_text in phrases for _, phrases in _METRIC_WORDS)
        if (not denominator_known or len(plan['metrics']) != 1 or denominator_metrics != plan['metrics']
                or len(plan['departments']) != 1):
            return _clarify(plan, '请明确单个科室和全院的同一指标，例如内科收入占全院收入的比例。')
        plan['operation']['denominator'] = 'hospital'
    if plan.get('clarification'):
        return plan
    if plan['metrics'][0] not in ADDITIVE:
        return _clarify(plan, '该指标不能直接用科室值除以全院值计算占比，请确认统计口径。')
    if re.search(r'同比|环比|变化|增长|下降|上升|趋势', text):
        return _clarify(plan, '暂不支持计算占比变化，请先明确单个期间。')
    plan['grain'] = 'total'
    plan['by_department'] = False
    plan['comparison'] = None
    return plan


def _citation(key, plan, scope, count=None):
    meta = METRICS[key]
    count_text = f' · {count} 条记录' if count is not None else ''
    return (f"{meta['label']} · {meta['source']} · 口径 v{METRIC_VERSION} · {scope} · {plan['start']} 至 {plan['end']}"
            f"{count_text}。{meta['definition']}")


def _run_quality(conn, plan, key, answer, today):
    """只在全院范围核查质量，反馈不含原始文本或科室名称。"""
    if plan.get('departments') or not plan.get('allow_breakdown', True):
        raise MetricError('当前范围不能执行全院数据质量核查。')
    day = today.isoformat() if isinstance(today, date) else today
    result = inspect_metric(conn, key, plan['start'], plan['end'], day)
    states = {'observed': '已核查', 'attention': '需关注', 'empty': '无记录', 'unavailable': '无法核查'}
    label = METRICS[key]['label']
    answer['tables'].append(dict(title=label + '数据质量核查', headers=['核查项', '状态', '说明'],
                                 rows=[[row['label'], states.get(row['state'], '待确认'), row['detail']]
                                       for row in result['checks']]))
    answer['warnings'].extend(result['warnings'])
    answer['citations'].append(_citation(key, plan, '全院', result['record_count']))
    if result['state'] == 'unavailable':
        summary = f'{label}数据质量无法核查，尚不能判断月份覆盖情况。'
    elif result['state'] == 'empty':
        summary = f'{label}在所选期间无记录，不能将无记录视为实际业务量为零。'
    else:
        summary = (f"{label}数据质量：{states.get(result['state'], '待确认')}，"
                   f"所选 {result['expected_months']} 个月中 {result['observed_months']} 个月有可用记录。")
    answer['lines'].append(summary)
    for check in (item for item in result['checks'] if item['state'] == 'attention'):
        answer['lines'].append(f"{check['label']}：{check['detail']}")
    return summary, result['state']


def quality_observation(conn, plan, key, answer, today):
    """调查阶段的质量摘要不改写主指标 values。"""
    summary, _ = _run_quality(conn, plan, key, answer, today)
    return summary


def run_operation(conn, plan, answer, step, today):
    """执行经 operation_plan 检查的操作，结果写入标准 answer。调用方提供只读快照。"""
    operation = plan.get('operation') or {}
    kind = operation.get('kind')
    if plan.get('clarification'):
        raise MetricError('分析条件尚未明确。')
    if kind == 'catalog':
        catalog = metric_catalog()
        answer['tables'].append(dict(title='可用指标', headers=['类别', '指标', '单位', '说明'],
                                     rows=[[item['group'], item['label'], item['unit'], item['definition']]
                                           for item in catalog.values()]))
        answer['values']['metric_catalog_count'] = len(catalog)
        answer['lines'].append(f'目前可查询 {len(catalog)} 项指标，统计口径和来源见下表。')
        answer['citations'].append('指标目录 · 与运营指标计算服务共用。')
        return
    metrics = plan.get('metrics') or []
    if len(metrics) != 1 or metrics[0] not in METRICS:
        raise MetricError('请指定一个有效指标。')
    key = metrics[0]
    meta = METRICS[key]
    if kind == 'definition':
        item = metric_catalog()[key]
        answer['values']['metric_definition'] = key
        answer['lines'].append(f"{meta['label']}：{meta['definition']}")
        answer['tables'].append(dict(title=meta['label'] + '统计口径', headers=['来源', '公式', '分母', '单位'],
                                     rows=[[meta['source'], item['formula'], item['denominator'] or '不适用', meta['unit']]]))
        answer['citations'].append(f"{meta['label']} · 指标目录 · 口径 v{item['version']}。")
        return
    if kind == 'quality':
        step('核对数据覆盖、重复与时效')
        _, state = _run_quality(conn, plan, key, answer, today)
        answer['values']['quality_' + key] = state
        if state == 'unavailable':
            answer['missing'].append(meta['label'] + '数据质量')
        return
    if kind == 'change_rank':
        if (key not in ADDITIVE or not plan.get('allow_breakdown', True)
                or len(plan.get('departments', [])) == 1):
            raise MetricError('当前指标或范围不能按科室比较下降额。')
        limit, basis = operation.get('limit'), operation.get('comparison')
        if (type(limit) is not int or not 1 <= limit <= 100
                or basis not in ('mom', 'yoy') or plan.get('comparison') != basis):
            raise MetricError('比较基期或排名数量无效。')
        now = today if isinstance(today, date) else date.fromisoformat(today)
        start, end = date.fromisoformat(plan['start']), date.fromisoformat(plan['end'])
        if (start.day != 1 or (start.year, start.month) != (end.year, end.month)
                or end.day != calendar.monthrange(end.year, end.month)[1]
                or end >= now.replace(day=1) or start.year <= 1):
            raise MetricError('比较需要一个已结束的完整自然月。')
        step('核对两期科室覆盖及同口径变动额')
        prior_start, prior_end = comparison_window(plan)
        current = query_metric(conn, key, plan['start'], plan['end'], plan['departments'], 'month', True)
        prior = query_metric(conn, key, prior_start, prior_end, plan['departments'], 'month', True)
        scope = '、'.join(plan['departments']) or '全院'
        answer['citations'].append(_citation(key, plan, scope, current['record_count']))
        previous_plan = dict(plan, start=prior_start, end=prior_end)
        answer['citations'].append(_citation(key, previous_plan, scope, prior['record_count']))
        answer['warnings'].extend(current['warnings'] + ['对照期 · ' + w for w in prior['warnings']])
        current_rows, prior_rows = current['rows'], prior['rows']
        bad = lambda result: (result.get('incomplete') or result.get('invalid_dates')
                               or any('未确定是否属于门诊' in warning for warning in result['warnings'])
                               or any(not complete_value(row)
                                      or not isinstance(row['department'], str)
                                      or not row['department'].strip() for row in result['rows']))
        current_names = {row['department'] for row in current_rows}
        prior_names = {row['department'] for row in prior_rows}
        if (bad(current) or bad(prior) or not current_names or current_names != prior_names):
            answer['missing'].append(meta['label'] + '下降额排名')
            answer['warnings'].append('两期科室覆盖不一致、缺失或存在无效记录，无法可靠比较。')
            return
        if len(current_rows) > 2000 or len(prior_rows) > 2000:
            raise MetricError('排名科室超过 2000 个，请缩小查询范围。')
        current_by = {row['department']: row['value'] for row in current_rows}
        prior_by = {row['department']: row['value'] for row in prior_rows}
        deltas = [current_by[name] - prior_by[name] for name in current_names]
        try:
            safe_delta = all(math.isfinite(value) for value in deltas) and math.isfinite(math.fsum(deltas))
        except OverflowError:
            safe_delta = False
        if not safe_delta:
            answer['missing'].append(meta['label'] + '下降额排名')
            answer['warnings'].append('科室变化额超出有效数值范围，无法可靠比较。')
            return
        # 复用领域专家的科室分解判定。临时结果不进入用户答案，避免把净变化当成下降排名。
        checked = dict(values={}, missing=[], lines=[], tables=[], charts=[], warnings=[], citations=[])
        reference = AGENTS[key].investigate(conn, key, plan, (prior_start, prior_end), checked, step)
        if not reference:
            answer['missing'].append(meta['label'] + '下降额排名')
            answer['warnings'].extend(checked['warnings'])
            answer['warnings'].append('科室分解核对未完成，无法可靠比较。')
            return
        checked_by = {row[0]: row for row in reference}
        if (set(checked_by) != current_names
                or any(not math.isclose(checked_by[department][1], prior_by[department], rel_tol=1e-10, abs_tol=1e-8)
                       or not math.isclose(checked_by[department][2], current_by[department], rel_tol=1e-10, abs_tol=1e-8)
                       for department in current_names)):
            answer['missing'].append(meta['label'] + '下降额排名')
            answer['warnings'].append('科室分解复核不一致，未输出排名。')
            return
        declines = sorted((dict(department=name, prior=prior_by[name], current=current_by[name],
                                delta=current_by[name] - prior_by[name])
                           for name in current_names if current_by[name] < prior_by[name]),
                          key=lambda item: (item['delta'], item['department']))
        answer['values']['change_rank_' + key] = []
        label = '环比' if basis == 'mom' else '同比'
        if not declines:
            answer['lines'].append(f"两期可比较的已入库科室中，未发现{meta['label']}{label}下降。")
            answer['warnings'].append('记录存在及两期科室一致不能证明上报完整。')
            return
        boundary = declines[min(limit, len(declines)) - 1]['delta']
        chosen = [row for row in declines if row['delta'] <= boundary]
        answer['values']['change_rank_' + key] = chosen
        ranked, last, rank = [], None, 0
        for index, row in enumerate(chosen, 1):
            if index == 1 or row['delta'] != last:
                rank, last = index, row['delta']
            ranked.append([rank, row['department'], row['prior'], row['current'], row['delta']])
        answer['tables'].append(dict(title=meta['label'] + label + '下降额排名',
                                     headers=['名次', '科室', '对照期（' + meta['unit'] + '）',
                                              '本期（' + meta['unit'] + '）', '变动额（' + meta['unit'] + '）'],
                                     rows=ranked))
        first = '、'.join(f"第{row[0]}名{row[1]}下降 {amount(-row[4])}{meta['unit']}" for row in ranked[:5])
        extra = f"，其余 {len(ranked) - 5} 个科室见排名表" if len(ranked) > 5 else ''
        extent = (f"在两期可比较的已入库范围内，仅有 {len(declines)} 个科室下降。"
                  if len(declines) < limit else f"{meta['label']}{label}下降额前 {limit} 名。")
        answer['lines'].append(f"{prior_start} 至 {prior_end} 对比 {plan['start']} 至 {plan['end']}，"
                               f"{extent}{first}{extra}。")
        answer['warnings'].append('按下降额排序，末位同额并列；只反映已入库的同口径记录，不代表变化原因。')
        return
    if kind == 'rank':
        if not plan.get('allow_breakdown', True):
            raise MetricError('当前范围不允许按科室排名。')
        limit = operation.get('limit')
        if type(limit) is not int or not 1 <= limit <= 100:
            raise MetricError('排名数量无效。')
        step('核对科室排名和数据覆盖')
        result = query_metric(conn, key, plan['start'], plan['end'], plan['departments'], 'total', True)
        answer['warnings'].extend(result['warnings'])
        answer['citations'].append(_citation(key, plan, '、'.join(plan['departments']) or '全院', result['record_count']))
        if result.get('incomplete') or result.get('invalid_dates') or any(not complete_value(row) for row in result['rows']):
            answer['missing'].append(meta['label'] + '排名')
            answer['warnings'].append('所选范围存在缺失或无效数据，无法可靠排名。')
            return
        rows = result['rows']
        if len(rows) > 2000:
            raise MetricError('排名科室超过 2000 个，请缩小查询范围。')
        if not rows or any(not isinstance(row['department'], str) or not row['department'].strip() for row in rows):
            answer['missing'].append(meta['label'] + '排名')
            answer['warnings'].append('无可排名记录，或存在未标注科室的记录。')
            return
        ordered = sorted(rows, key=lambda row: (row['value'] if operation.get('ascending') else -row['value'], row['department']))
        boundary = ordered[min(limit, len(ordered))-1]['value']
        selected = [row for row in ordered if row['value'] <= boundary] if operation.get('ascending') else [
            row for row in ordered if row['value'] >= boundary]
        ranked = []
        last_value, rank = None, 0
        for index, row in enumerate(selected, 1):
            if index == 1 or row['value'] != last_value:
                rank = index
                last_value = row['value']
            ranked.append([rank, row['department'], row['value']])
        answer['tables'].append(dict(title=meta['label'] + '科室排名',
                                     headers=['名次', '科室', meta['label'] + '（' + meta['unit'] + '）'],
                                     rows=ranked))
        answer['values']['rank_' + key] = [{'department': row['department'], 'value': row['value']} for row in selected]
        first = '、'.join(f"第{item[0]}名{item[1]} {amount(item[2])}{meta['unit']}" for item in ranked[:5])
        extra = f"，其余 {len(ranked) - 5} 个科室见排名表" if len(ranked) > 5 else ''
        answer['lines'].append(f"按{'低到高' if operation.get('ascending') else '高到低'}列出{meta['label']}前 {limit} 名。{first}{extra}。")
        answer['warnings'].append('同值按并列名次显示，末位并列时一并列出。排名只反映已入库且可核算的科室。')
        return
    if kind == 'share':
        if key not in ADDITIVE or len(plan.get('departments', [])) != 1 or operation.get('denominator') != 'hospital':
            raise MetricError('无法确认占比的分子、分母及统计口径。')
        step('核对科室及全院的同口径数据')
        numerator = query_metric(conn, key, plan['start'], plan['end'], plan['departments'], 'total', False)
        denominator = query_metric(conn, key, plan['start'], plan['end'], [], 'total', False, check_scope=True)
        answer['warnings'].extend(numerator['warnings'] + denominator['warnings'])
        answer['citations'].extend([_citation(key, plan, plan['departments'][0], numerator['record_count']),
                                    _citation(key, plan, '全院', denominator['record_count'])])
        a, b = numerator['total'], denominator['total']
        if (a is None or b is None or numerator.get('incomplete') or denominator.get('incomplete')
                or scope_changed(denominator) or has_unidentified_scope(denominator)
                or not math.isfinite(a) or not math.isfinite(b) or b <= 0 or a < 0 or a > b):
            answer['missing'].append(meta['label'] + '占比')
            answer['warnings'].append('分子或分母缺失、不完整、非正或超出合理范围，无法可靠计算占比。')
            return
        ratio = a / b * 100
        answer['values']['share_' + key] = ratio
        answer['lines'].append(f"{plan['departments'][0]}{meta['label']}占全院的 {amount(ratio)}%。")
        answer['tables'].append(dict(title=meta['label'] + '占比',
                                     headers=['科室', '科室值（' + meta['unit'] + '）',
                                              '全院值（' + meta['unit'] + '）', '占比（%）'],
                                     rows=[[plan['departments'][0], a, b, ratio]]))
        answer['warnings'].append('占比基于已入库记录，尚不能据此确认数据上报完整。')
        return
    raise MetricError('不支持该操作。')

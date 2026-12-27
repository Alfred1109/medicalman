"""把可确定的多对象问题拆成独立的、受既有规则约束的分析计划。

模型提供的分句仅作为候选，不能改变原文、遗漏条件或绕过指标与科室校验。
"""
from copy import deepcopy
import re

from .analysis_plan import (_METRIC_WORDS, _find_departments, _find_metrics,
                            _is_followup, _dates, make_plan)

_MAX_TASKS = 6
_JOIN = r'(?:以及|和|与|及|、|，|,)'
_MONTH = r'(?:\d{4}年\d{1,2}月|\d{4}-\d{1,2}|(?:今年|去年)\d{1,2}月|上个月|上月|本月|这个月|今年|去年)'
_FULL_MONTH = r'(?:\d{4}年\d{1,2}月|\d{4}-\d{1,2})'
_SUFFIX = r'(?:分别|各自|各)?(?:的)?(?:数据)?(?:是多少|多少|有多少|怎样|怎么样|是什么|查询一下|查询|统计一下|统计)?[？?。！!]*'
_DIRECTION = r'(?:下降|下滑|降低|下跌|减少|上升|增长|增加|上涨|提高)'
# 分句中的调查意图和比较方向必须与该指标一起执行。
_INVESTIGATION = rf'(?:(?:为什么|为何)(?:会)?(?:同比|环比)?{_DIRECTION}(?:了)?|(?:同比|环比)(?:为什么|为何)(?:会)?{_DIRECTION}(?:了)?)'
_TIME_FOLLOWUP = re.compile(
    r'(?:(?:那|再|请|改为|改成|换成|调整为|只看|仅看|查看|看看))*'
    r'(?:\d{4}年\d{1,2}月|\d{4}-\d{1,2}|\d{1,2}月|上个月|上月|本月|这个月|今年|去年)'
    r'(?:的|数据|呢|吗|呀|啊|多少|怎么样|是多少|[？?。！!])*')
_DEPT_FOLLOWUP = re.compile(r'(?:那|请)?(?:只看|仅看|只查|仅查|改看|换看)(.+?)(?:的|数据|呢|吗|呀|啊|[？?。！!])*$')


def _metric_pattern():
    words = sorted({word for _, phrases in _METRIC_WORDS for word in phrases}, key=len, reverse=True)
    return '|'.join(re.escape(word) for word in words)


def should_split(query):
    """是否值得尝试复合规划，普通问题沿原入口处理。"""
    if not isinstance(query, str):
        return False
    text = re.sub(r'\s+', '', query)
    departments = list(re.finditer(r'科(?!室)', text))
    metrics = list(re.finditer(_metric_pattern(), text, flags=re.I))
    # 部门名称不一定以“科”结尾。指标后带有连接词和另一个名称时，
    # 交给模型给出原文分句，再由 validated_tasks 检查。
    for first, second in zip(metrics, metrics[1:]):
        gap = text[first.end():second.start()]
        if re.fullmatch(r'(?:[，,]?同时(?:看看|查看|查询|统计|看|查)?|以及|和|与|、|及|，|,)'
                        r'[\u4e00-\u9fff]{2,30}', gap) and not re.fullmatch(
                            r'(?:和|与|、|，|,|及|以及)?(?:不要|不用|不查|不需要|不想|不含|不看|'
                            r'不再|无需|禁止|不必|排除|请|查看|查询|统计|分析|比较|核对|看|查)+', gap):
            return True
    # “内科和外科的收入和门诊量”是共同范围，由原计划按科室分别呈现。
    # 若有科室位于第一个指标之后，可能存在一一对应，必须检查。
    if (len(departments) >= 2 and len(metrics) >= 2
            and departments[-1].start() > metrics[0].start()):
        return True
    if len(re.findall(_FULL_MONTH, text)) >= 2 and re.search(r'分别|各自|各(?:是|有|为)', text):
        return True
    return False


def _clarify(plan, message='请分别说明每个指标对应的科室和时间范围。'):
    result = deepcopy(plan)
    result.pop('tasks', None)
    result['clarification'] = message
    return result


def _top(plans):
    """顶层字段只用于会话兼容，不代表可再次合并核算的计划。"""
    plans = [deepcopy(p) for p in plans]
    result = deepcopy(plans[0])
    result['tasks'] = plans
    result['metrics'] = list(dict.fromkeys(k for p in plans for k in p['metrics']))
    result['departments'] = list(dict.fromkeys(d for p in plans for d in p['departments']))
    starts = [p['start'] for p in plans if p.get('start')]
    ends = [p['end'] for p in plans if p.get('end')]
    result['start'] = min(starts) if starts else None
    result['end'] = max(ends) if ends else None
    result['clarification'] = next((p['clarification'] for p in plans if p['clarification']), '')
    return result


def _paired(text, today, previous, departments):
    """只接受每个分句明确提供科室及指标的形式。"""
    original = make_plan(text, today, previous, departments)
    # 只共享明确写在开头的时间，不把任何其他自然语言自动传播到各分句。
    common = re.match(rf'^({_MONTH})(?:的)?', text, re.I)
    prefix = common.group(1) if common else ''
    body = text[common.end():] if common else text
    body = re.sub(_SUFFIX + '$', '', body, flags=re.I)
    clauses = re.split(_JOIN, body)
    if not 2 <= len(clauses) <= _MAX_TASKS:
        return _clarify(original)
    available = sorted({x for x in departments if isinstance(x, str) and x}, key=len, reverse=True)
    if not available:
        return _clarify(original, '未找到或无权访问所提科室，请确认科室名称。')
    dept_pattern = '|'.join(re.escape(x) for x in available)
    clause_pattern = re.compile(
        rf'^(?:(?P<date>{_MONTH})(?:的)?)?(?P<dept>{dept_pattern})(?:的)?'
        rf'(?P<metric>{_metric_pattern()})(?P<intent>{_INVESTIGATION})?$', re.I)
    matches = [clause_pattern.fullmatch(c) for c in clauses]
    if not all(matches):
        return _clarify(original, original.get('clarification') or
                        '请分别说明每个指标对应的科室和时间范围。')
    if original.get('clarification'):
        # 原计划识别的所有不支持条件均保持有效。
        return original
    plans = []
    for m in matches:
        period = m.group('date') or prefix
        part = period + m.group('dept') + m.group('metric') + (m.group('intent') or '')
        plan = make_plan(part, today, previous, departments)
        if plan['clarification']:
            return _clarify(original, plan['clarification'])
        plans.append(plan)
    return _top(plans)


def _months(text, today, previous, departments):
    """明确使用“分别”时可逐月查，同一指标每个子计划独立。"""
    original = make_plan(text, today, previous, departments)
    # 对年份不同的离散期间保留原有要求，避免绕过年份语义。
    months = list(re.finditer(_FULL_MONTH, text))
    years = {m.group(0)[:4] for m in months}
    if len(years) != 1:
        return _clarify(original, original['clarification'] or '请分别确认各年份的分析范围。')
    first, last = months[0], months[-1]
    dates_part = text[first.start():last.end()]
    pieces = re.split(_JOIN, dates_part)
    if not 2 <= len(pieces) <= _MAX_TASKS or not all(re.fullmatch(_FULL_MONTH, x) for x in pieces):
        return _clarify(original)
    before, after = text[:first.start()], text[last.end():]
    if not re.search(r'分别|各自|各(?:是|有|为)', after):
        return _clarify(original)
    after = re.sub(r'分别|各自|各(?=是|有|为)', '', after)
    # 必须只包含一个指标和至多一个已授权科室，避免遗漏原始条件。
    dep_pattern = '|'.join(re.escape(x) for x in sorted(departments, key=len, reverse=True) if x)
    if dep_pattern:
        scope = rf'(?:(?:{dep_pattern})(?:的)?)?'
    else:
        scope = ''
    grammar = re.compile(rf'^(?:请|查询|统计|分析)?{scope}(?:的)?'
                         rf'(?:{_metric_pattern()}){_SUFFIX}$', re.I)
    if not grammar.fullmatch(before + after):
        return _clarify(original, original['clarification'] or '请分别说明各月份和指标。')
    plans = [make_plan(before + period + after, today, previous, departments) for period in pieces]
    failure = next((p['clarification'] for p in plans if p['clarification']), '')
    if failure:
        return _clarify(original, failure)
    return _top(plans)


def _followup(text, today, previous, departments):
    tasks = previous.get('tasks') if isinstance(previous, dict) else None
    if not isinstance(tasks, list) or not 1 <= len(tasks) <= _MAX_TASKS:
        return None
    if any(not isinstance(p, dict) or 'tasks' in p for p in tasks):
        return _clarify(make_plan(text, today, None, departments), '上一轮计划无法继续，请重新描述问题。')
    # 明确筛选原有任务，不把其他科室任务改写为同一科室。
    dept = _DEPT_FOLLOWUP.fullmatch(text)
    if dept and dept.group(1) in departments:
        name = dept.group(1)
        chosen = [p for p in tasks if p.get('departments') == [name]]
        if not chosen:
            return _clarify(make_plan(text, today, None, departments),
                            '上一轮没有该科室的单独任务，请说明需要查询的指标。')
        plans = [make_plan(text, today, p, departments) for p in chosen]
        return _top(plans)
    if _TIME_FOLLOWUP.fullmatch(text):
        plans = [make_plan(text, today, p, departments) for p in tasks]
        return _top(plans)
    # 模糊的追问不能静默使用顶层字段扁平化原来的多个任务。
    dates = _dates(text, today)[2]
    selected = _find_departments(text, departments)[0]
    if _is_followup(text, dates, _find_metrics(text), selected):
        return _clarify(make_plan(text, today, None, departments),
                        '上一轮包含多个分析对象，请说明要继续哪一项或提供新的完整问题。')
    return None


def split_plan(query, today, previous=None, departments=()):
    """返回复合计划或澄清，普通查询返回 None 交给原规划器。"""
    if not isinstance(query, str) or not query.strip():
        raise ValueError('问题不能为空')
    text = re.sub(r'\s+', '', query)
    followup = _followup(text, today, previous, departments)
    if followup is not None:
        return followup
    if not should_split(text):
        return None
    if len(re.findall(_FULL_MONTH, text)) >= 2 and re.search(r'分别|各自|各(?:是|有|为)', text):
        # 先尝试每个分句各有科室的配对；失败则检查同指标的独立月份。
        if len(re.findall(r'科(?!室)', text)) >= 2:
            return _paired(text, today, previous, departments)
        return _months(text, today, previous, departments)
    return _paired(text, today, previous, departments)


def validated_tasks(query, today, previous, departments, parts):
    """验证模型候选片段，失败时返回澄清，成功时返回同一受限复合计划。"""
    base = make_plan(query, today, previous, departments)
    if (not isinstance(parts, list) or not 2 <= len(parts) <= _MAX_TASKS
            or not all(isinstance(p, str) and p.strip() for p in parts)):
        return _clarify(base, '无法确认分析任务的对应范围，请分别说明各项。')
    normalized = re.sub(r'\s+', '', query)
    # 按原次序匹配，未覆盖字符只能是无业务语义的礼貌用语、连接词、
    # 共用时间和询问结尾。任何筛选条件或否定都不能被模型丢弃。
    cursor, gaps = 0, []
    for part in parts:
        part = re.sub(r'\s+', '', part)
        at = normalized.find(part, cursor)
        if at < 0:
            return _clarify(base, '无法确认分析任务的对应范围，请分别说明各项。')
        gaps.append(normalized[cursor:at])
        cursor = at + len(part)
    gaps.append(normalized[cursor:])
    courtesy = r'(?:(?:请|帮我|帮忙|麻烦|给我|查一下|查询一下|查询|查看|看看|统计|分析|查|看))*'
    joined = rf'(?:{_JOIN}|(?:，|,)?同时(?:看看|查看|查询|统计|看|查)?)'
    if (not re.fullmatch(rf'{courtesy}(?:{_MONTH}(?:的)?)?', gaps[0])
            or not all(re.fullmatch(joined, g) for g in gaps[1:-1])
            or not re.fullmatch(_SUFFIX, gaps[-1])):
        return _clarify(base, '无法确认分析任务的对应范围，请分别说明各项。')
    available = sorted({x for x in departments if isinstance(x, str) and x}, key=len, reverse=True)
    if not available:
        return _clarify(base, '未找到或无权访问所提科室，请确认科室名称。')
    dept_pattern = '|'.join(re.escape(x) for x in available)
    clause_pattern = re.compile(
        rf'^(?:(?P<date>{_MONTH})(?:的)?)?(?P<dept>{dept_pattern})(?:的)?'
        rf'(?P<metric>{_metric_pattern()})(?P<intent>{_INVESTIGATION})?$', re.I)
    matches = [clause_pattern.fullmatch(re.sub(r'\s+', '', part)) for part in parts]
    if not all(matches):
        return _clarify(base, '无法确认分析任务的对应范围，请分别说明各项。')
    years = {m.group(0)[:4] for m in re.finditer(_FULL_MONTH, normalized)}
    if len(years) > 1:
        return _clarify(base, base['clarification'] or '请分别确认各年份的分析范围。')
    # 多个独立日期可能让原计划要求区分多个期间，只忽略这一条澄清。
    # 其他风险条件、未授权科室和不支持的统计口径照常拒绝。
    date_error = _dates(normalized, today)[3]
    if base['clarification'] and base['clarification'] != date_error:
        return base
    prefix_date = re.search(rf'({_MONTH})(?:的)?$', gaps[0], re.I)
    prefix_date = prefix_date.group(1) if prefix_date else ''
    explicit = [m.group('date') for m in matches]
    if prefix_date and any(explicit):
        return _clarify(base, '请分别明确各项指标的时间范围。')
    if explicit[0] and not any(explicit[1:]):
        # 语句开头的日期可供后续分句共用。
        shared = explicit[0]
    elif all(explicit) or not any(explicit):
        shared = prefix_date
    else:
        return _clarify(base, '请分别明确各项指标的时间范围。')
    plans = []
    for match in matches:
        period = match.group('date') or shared
        part = period + match.group('dept') + match.group('metric') + (match.group('intent') or '')
        plan = make_plan(part, today, previous, departments)
        if plan['clarification']:
            return _clarify(base, plan['clarification'])
        plans.append(plan)
    return _top(plans)

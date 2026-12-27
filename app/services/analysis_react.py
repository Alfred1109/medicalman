"""受限的多轮调查。工具名称、输入范围和输出文字均由服务端维护。"""
from copy import deepcopy
from datetime import date
import time

from flask import current_app

from . import react_gateway
from .analysis_experts import AGENTS, amount, comparison_window
from .analysis_operations import ADDITIVE, quality_observation
from .analysis_sources import read_sources
from .analysis_specialists import Specialists
from .metrics import METRICS, MetricError, query_metric
from .safe_query import SourceChanged, investigation_reads


# 只在原指标的业务范围中提供可选的交叉核对。对照期、科室、知识权限不能由模型传入。
_RELATED = {
    'revenue': ('outpatient', 'admissions', 'surgeries'),
    'outpatient': ('outpatient_patients',), 'outpatient_patients': ('outpatient',),
    'visits': ('patients',), 'patients': ('visits',),
    'admissions': ('los', 'surgeries'), 'surgeries': ('admissions',), 'los': ('admissions',),
    'profit': ('expenses',), 'expenses': ('profit',),
    'drg_cost': ('drg_cases', 'cmi'), 'drg_cases': ('drg_cost', 'cmi'), 'cmi': ('drg_cases',),
}
_FAILURES = {'unavailable': '本机模型不可用', 'invalid': '模型未返回有效的新动作',
             'timeout': '调查时间已用完', 'changed': '调查期间数据源发生变更'}


def _summary(key, observation):
    meta = METRICS[key]
    if not observation:
        return meta['label'] + '缺少可核算记录。'
    now, prior = observation['current'], observation['prior']
    message = f"{meta['label']}本期 {amount(now)}{meta['unit']}"
    if not observation['comparable']:
        return message + '，缺少可比的对照数据。'
    change = '下降' if now < prior else '上升' if now > prior else '持平'
    return f"{message}，对照期 {amount(prior)}{meta['unit']}，{change}。"


def check_premise(plan, facts, answer):
    if len(facts) != 1 or plan.get('direction') not in ('down', 'up'):
        return ''
    key, fact = next(iter(facts.items()))
    if not fact or not fact['comparable']:
        return ''
    down = plan['direction'] == 'down'
    if (down and fact['current'] >= fact['prior']) or (not down and fact['current'] <= fact['prior']):
        notice = f"核算结果不支持{METRICS[key]['label']}{'下降' if down else '上升'}的前提，不能按该假设归因。"
        answer['premise_conflict'] = notice
        answer['lines'].append(notice)
        return notice
    return ''


def _tool_menu(plan, facts, scope, knowledge, used):
    actions = {}
    related = []
    for key, fact in facts.items():
        label = METRICS[key]['label']
        if knowledge:
            actions['knowledge:' + key] = '在已启用的院内资料中复查' + label + '的口径'
        if key != 'performance' and (date.fromisoformat(plan['end']) - date.fromisoformat(plan['start'])).days <= 365:
            actions['coverage:' + key] = '核对' + label + '两期有记录的天数，检查数据覆盖'
        if not fact or not fact['comparable']:
            continue
        if key != 'performance' and not plan['departments'] and plan.get('allow_breakdown', True) and plan.get('allow_related', True):
            actions['quality:' + key] = '核对' + label + '源表的月份覆盖、重复与时效'
        if plan.get('allow_breakdown', True) and key in ADDITIVE and len(plan['departments']) != 1:
            actions['breakdown:' + key] = '分科室核对' + label + '的变化额'
        if key == 'performance':
            actions['target:performance'] = '核对门诊实际量与月目标各自的变化'
        if plan.get('allow_related', True):
            if key == 'profit':
                actions['breakdown:profit'] = '在同一财务汇总表拆分收支变化'
            related.extend(_RELATED.get(key, ()))
    for key in dict.fromkeys(related):
        if key not in facts:
            actions['metric:' + key] = '在原范围对比' + METRICS[key]['label']
        if scope and key in _RELATED.get(scope['parent'], ()) and key not in ('expenses', 'profit'):
            actions['focus:' + key] = '仅在已定位的变动科室对比' + METRICS[key]['label']
    actions['finish'] = '结束调查，报告已核实的结果和局限'
    return {k: v for k, v in actions.items() if k not in used}


def _coverage(conn, plan, key, answer):
    rows = []
    for start, end in (comparison_window(plan), (plan['start'], plan['end'])):
        result = query_metric(conn, key, start, end, plan['departments'], 'day', False)
        days = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
        rows.append([start, end, len(result['rows']), days])
    label = METRICS[key]['label']
    answer['tables'].append(dict(title=label + '记录覆盖', headers=['开始', '结束', '有记录天数', '日历天数'], rows=rows))
    answer['citations'].append(f"{label}记录覆盖 · {METRICS[key]['source']} · 按原科室范围逐日核对。")
    message = (f"{label}有记录的天数为本期 {rows[1][2]}/{rows[1][3]} 天、对照期 {rows[0][2]}/{rows[0][3]} 天。"
               '仅反映入库日期分布，不能判断无记录的日期是业务量为零还是缺报。')
    answer['lines'].append(message)
    return message


def _target(conn, plan, answer):
    rows = []
    for start, end in (comparison_window(plan), (plan['start'], plan['end'])):
        result = query_metric(conn, 'performance', start, end, plan['departments'], 'total', False)
        rows.append([start, end, result['actual'], result['target']])
    answer['tables'].append(dict(title='门诊目标与实际量', headers=['开始', '结束', '实际量', '目标量'], rows=rows))
    message = (f'门诊实际量从 {amount(rows[0][2])} 变为 {amount(rows[1][2])} 人次，'
               f'目标量从 {amount(rows[0][3])} 变为 {amount(rows[1][3])} 人次。')
    answer['lines'].append(message)
    return message


def _breakdown(conn, key, plan, answer, step, scope):
    rows = AGENTS[key].investigate(conn, key, plan, comparison_window(plan), answer, step)
    if not rows:
        return '缺少完整且可比的分解数据。'
    if key == 'profit':
        return answer['lines'][-1]
    scope.clear()
    department, before, now, delta = rows[0]
    if not delta:
        return '可比科室均没有变化。'
    # 用别名给决策器定位科室，科室名只用于本地筛选和用户报告。
    scope.update(parent=key, department=department, delta=delta)
    return (f"{len(rows)} 个可比科室，优先核查的科室从 {amount(before)} 变为 {amount(now)}"
            f"{METRICS[key]['unit']}，{'上升' if delta > 0 else '下降'}。")


def _cross_check(conn, key, plan, answer, step, focus):
    # 相关指标单独核算，不能改写主问题的结果、缺失状态、后续追问或月度跟踪范围。
    sub = dict(values={}, missing=[], lines=[], tables=[], charts=[], warnings=[], citations=[])
    narrowed = dict(plan, metrics=[key], by_department=False, ranking=False, grain='total')
    if focus:
        narrowed['departments'] = [focus['department']]
    evidence = AGENTS[key].run(conn, key, narrowed, sub, step)
    answer.setdefault('checks', []).append(dict(metric=key, departments=narrowed['departments'],
                                               observation=evidence, citations=sub['citations']))
    label = METRICS[key]['label']
    prefix = ('补查' + focus['department'] if focus else '原范围补查') + ' · '
    for table in sub['tables'] + sub['charts']:
        table['title'] = prefix + table['title']
    for field in ('tables', 'charts', 'citations'):
        answer[field].extend(sub[field])
    answer['warnings'].extend(prefix + warning for warning in sub['warnings'])
    summary = _summary(key, evidence)
    answer['lines'].append(prefix + summary)
    if evidence and evidence['comparable']:
        answer['warnings'].append('补查的指标只提供同期核查线索，不能单凭同步变化确定原因。')
        if focus:
            change = evidence['current'] - evidence['prior']
            relation = '持平' if change == 0 else '同向变化' if change * focus['delta'] > 0 else '反向变化'
            answer['lines'].append(f"{focus['department']}的{label}与该科室的{METRICS[focus['parent']]['label']}相比，"
                                   + (f'{label}持平。' if not change else relation + '。'))
    return summary


def _knowledge(owner, key, answer, guard):
    label = METRICS[key]['label']
    reference = read_sources(current_app.config['ANALYSIS_ROOT'], owner, [], label + ' 统计口径',
                             {'enabled': True}, checkpoint=guard)
    answer['warnings'].extend(reference['warnings'])
    # 资料内容不进入模型上下文。用户可按来源定位阅读，不把检索文字当作核算结果。
    if reference['citations']:
        answer['lines'].append(f'院内资料复查 · {label}\n' + reference['answer'])
        answer['citations'].extend('院内资料复查 · ' + value for value in reference['citations'])
    return f"复查找到 {len(reference['citations'])} 处资料引用。"


def _execute(action, read, plan, owner, answer, step, guard, scope):
    tool, key = action.split(':')
    if tool == 'knowledge':
        return _knowledge(owner, key, answer, guard)
    with read() as conn:
        if tool == 'quality':
            return quality_observation(conn, plan, key, answer, current_app.config['ANALYSIS_TODAY'] or date.today())
        if tool == 'coverage':
            return _coverage(conn, plan, key, answer)
        if tool == 'target':
            return _target(conn, plan, answer)
        if tool == 'breakdown':
            return _breakdown(conn, key, plan, answer, step, scope)
        if tool in ('metric', 'focus'):
            return _cross_check(conn, key, plan, answer, step, scope if tool == 'focus' else None)
    raise react_gateway.DecisionError('invalid')


def investigate(payload, owner, plan, initial, step, cancelled, guard, measure, runtime):
    """先核算必答项目，再由模型根据观察选下一步。失败时丢弃未验证的临时结果。"""
    config = current_app.config
    deadline = runtime.deadline
    question = payload['message']
    use_knowledge = payload.get('knowledge_settings', {}).get('enabled') is True
    plan = dict(plan, investigate=True, _defer=True)
    work = deepcopy(initial)
    trace, used, scope = [], set(), {}
    limits = runtime.remaining
    rounds = invalid = 0
    timed_out = False
    reason = '已到调查轮次上限，以下仅列出已取得的证据。'
    feedback = ''
    try:
        with investigation_reads(config['DATABASE_PATH'], cancelled, deadline) as read:
            guard()
            with read() as conn:
                facts = measure(conn, plan, work, step)
            for key, fact in facts.items():
                trace.append(dict(action='primary:' + key, label='核对' + METRICS[key]['label'],
                                  observation=_summary(key, fact)))
            mismatch = check_premise(plan, facts, work)
            specialists = Specialists(facts, runtime.assist and payload.get('react_mode') == 'deep'
                                       and not mismatch)
            replay, stale = runtime.progress.begin(plan, work)
            replayed = 0
            if stale:
                step('数据或证据发生变化，重新调查')
            while rounds < limits:
                guard()
                menu = _tool_menu(plan, facts, scope, use_knowledge, used)
                if mismatch:
                    menu = {'finish': menu['finish']}
                elif runtime.assist and 2 <= len(facts) <= 4 and all(facts.values()):
                    menu['ask_metric'] = '各指标的变化或证据不同且主次不明时，询问用户要继续调查哪一项'
                elif len(menu) == 1:
                    reason = '当前范围内已无其他可用的核查工具。'
                    break
                rounds += 1
                runtime.remaining -= 1
                state = dict(question=question[:1000],
                             start=plan['start'], end=plan['end'], baseline=comparison_window(plan),
                             observations=[dict(action=item['action'], observation=item['observation'])
                                           for item in trace], premise=mismatch,
                             remaining=limits - rounds)
                skill, menu = specialists.assign(state, menu, trace)
                prefix = skill.name + ' · ' if skill else ''
                saved = replay.pop(0) if replay else None
                if (not isinstance(saved, list) or len(saved) != 2 or
                        not isinstance(saved[0], str) or saved[0] in ('finish', 'ask_metric') or saved[0] not in menu):
                    saved = None
                    replay.clear()
                step(f'第 {rounds} 轮 · ' + prefix + ('重新核验上次调查动作' if saved else '根据已核算结果选择下一步'))
                if feedback:
                    state['feedback'] = feedback
                try:
                    action = saved[0] if saved else runtime.call(prefix + '选择调查动作',
                                                                react_gateway.choose_action, state, menu)
                    if time.monotonic() >= deadline:
                        raise react_gateway.DecisionError('timeout')
                    if not isinstance(action, str) or action not in menu:
                        raise react_gateway.DecisionError('invalid')
                except react_gateway.DecisionError as exc:
                    if exc.code == 'timeout' and used:
                        # 只保留上一个已完成工具的结果，不接受迟到的决策。
                        rounds -= 1
                        timed_out = True
                        reason = '等待下一步决策超时，调查提前结束。仅展示已完成的核查。'
                        work['warnings'].append(reason)
                        break
                    if exc.code != 'invalid' or invalid:
                        raise
                    invalid += 1
                    feedback = '上一步不是允许的新动作，未执行。仅选择当前可用的一个动作。'
                    step('动作校验未通过，重新选择')
                    if rounds == limits:
                        raise
                    continue
                guard()
                if time.monotonic() >= deadline:
                    raise react_gateway.DecisionError('timeout')
                if action == 'finish':
                    reason = '模型根据当前证据结束调查。' if used else '模型选择结束，未追加核查。'
                    break
                if action == 'ask_metric':
                    reason = '已分别核算各项指标，请选择要继续调查的指标，或重新说明问题。'
                    work['clarification_options'] = ['继续调查' + METRICS[key]['label'] for key in facts]
                    work['lines'].append(reason)
                    trace.append(dict(action=action, label='确认调查重点', observation=reason))
                    break
                feedback = ''
                if skill:
                    specialists.record(skill, action)
                    work['delegations'] = specialists.completed
                step(f'第 {rounds} 轮 · {prefix}{menu[action]}')
                try:
                    if action == 'return':
                        observation = '子任务已交回主调查，本轮没有追加核查。'
                    else:
                        used.add(action)
                        observation = _execute(action, read, plan, owner, work, step, guard, scope)
                except MetricError:
                    tool, key = action.split(':')
                    if tool in ('focus', 'metric'):
                        work.setdefault('checks', []).append(dict(metric=key, observation=None, citations=[],
                            departments=[scope['department']] if tool == 'focus' else plan['departments']))
                    observation = '缺少可核验的补充数据，可以改用其他工具。'
                    work['warnings'].append(menu[action] + '未能完成，未据此作出判断。')
                if time.monotonic() >= deadline:
                    raise react_gateway.DecisionError('timeout')
                trace.append(dict(action=action, label=prefix + menu[action], observation=observation,
                                  role=skill.name if skill else '主调查'))
                stamped = runtime.progress.remember(action, work)
                if saved:
                    if stamped == saved:
                        replayed += 1
                    else:
                        replay.clear()
                        stale = True
            else:
                work['warnings'].append(reason)
            guard()
            if not timed_out and time.monotonic() >= deadline:
                raise react_gateway.DecisionError('timeout')
            # 最后一轮可能只选择结束，仍需核对等待模型期间是否有其他连接提交。
            with read():
                pass
            if rounds == 0:
                work['warnings'].append(reason)
            if stale:
                work['warnings'].append('恢复时数据或证据已变化，已重新核算并放弃原有后续动作。')
            if replayed:
                work['warnings'].append(f'已重新核验并恢复 {replayed} 项调查动作。')
            work['react'] = dict(restored=replayed, mode='model' if rounds else 'fallback', rounds=rounds,
                                 reason=reason, trace=trace)
            return work
    except (SourceChanged, react_gateway.DecisionError) as error:
        guard()
        code = 'changed' if isinstance(error, SourceChanged) else error.code
        if code == 'cancelled':
            raise ValueError('调查已停止。') from None
        reason = _FAILURES[code] + '，已改用固定流程重新核算，未使用中途的调查结论。'
        step(reason)
        initial['warnings'].append(reason)
        initial['react'] = dict(mode='fallback', rounds=rounds, reason=reason, trace=[])
        return None

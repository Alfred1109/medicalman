"""医院运营分析。范围由用户确认，模型只选择受限工具，所有数值由本地服务核算。"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
from datetime import date
from urllib.parse import urlsplit

import requests
from flask import current_app, g

from . import react_gateway
from .analysis_composite import should_split, split_plan, validated_tasks
from .analysis_evidence import attach_evidence
from .analysis_experts import AGENTS
from .analysis_runtime import AnalysisRuntime, InvestigationProgress
from .analysis_operations import operation_plan, run_operation
from .analysis_plan import make_plan
from .analysis_react import check_premise, investigate
from .analysis_sources import read_sources
from .metrics import METRICS, MetricError, require_closed_months
from .safe_query import SourceChanged, investigation_reads, snapshot


def today():
    fixed = current_app.config.get('ANALYSIS_TODAY')
    return date.fromisoformat(fixed) if fixed else date.today()


def departments(conn):
    names = set()
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table in ('visits', 'admissions', 'surgeries', 'revenue', 'drg_records', '门诊量', '目标值'):
        if table not in tables:
            continue
        field = '科室' if table in ('门诊量', '目标值') else 'department'
        if field not in {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}:
            continue
        names.update(row[0] for row in conn.execute(f'SELECT DISTINCT "{field}" FROM "{table}"')
                     if isinstance(row[0], str) and row[0].strip())
    return sorted(names)


def propose_metric(query):
    """只在明确启用且无法识别指标时发送问题。模型的自然语言和 SQL 均不能执行。"""
    config = current_app.config
    local = config.get('ANALYSIS_OLLAMA_MODEL')
    url = 'http://127.0.0.1:11434/api/chat' if local else os.getenv('VOLCENGINE_API_URL')
    model = local or os.getenv('VOLCENGINE_MODEL')
    if not url or not model:
        raise ValueError('分析模型尚未配置。请指定指标名称或联系管理员。')
    catalog = {key: meta['label'] for key, meta in METRICS.items()}
    prompt = ('请将用户的医院运营问题匹配到最接近的单个指标。只返回 JSON 对象 '
              '{"metric":"指标键"}。含义不明确、需要额外筛选或不能回答时返回 {"metric":null}。'
              + json.dumps(catalog, ensure_ascii=False))
    messages = [{'role': 'system', 'content': prompt}, {'role': 'user', 'content': query}]
    try:
        if local:
            # 本机模型不继承云端凭据和系统代理。约束返回字段及长度。
            with requests.Session() as client:
                client.trust_env = False
                response = client.post(url, timeout=(3, 90), allow_redirects=False, json={
                    'model': model, 'messages': messages, 'stream': False, 'think': False,
                    'format': 'json', 'options': {'temperature': 0, 'num_predict': 80}})
            response.raise_for_status()
            content = response.json()['message']['content']
        else:
            endpoint = urlsplit(url)
            if endpoint.scheme != 'https' and endpoint.hostname not in ('127.0.0.1', 'localhost', '::1'):
                raise ValueError
            token = os.getenv('VOLCENGINE_API_KEY')
            headers = {'Authorization': f'Bearer {token}'} if token else {}
            response = requests.post(url, headers=headers, timeout=(3, 30), allow_redirects=False,
                                     json={'model': model, 'temperature': 0, 'messages': messages})
            response.raise_for_status()
            content = response.json()['choices'][0]['message']['content']
        proposal = json.loads(content)
    except requests.Timeout:
        raise ValueError('模型响应超时，可重试或直接指定指标名称。') from None
    except (requests.RequestException, KeyError, TypeError, ValueError, IndexError):
        raise ValueError('模型暂时无法给出可验证的指标建议，可重试或直接指定指标名称。') from None
    if isinstance(proposal, dict) and set(proposal) == {'metric'}:
        key = proposal['metric']
        if isinstance(key, str) and key in METRICS:
            return key


def _finish(answer, status, plan=None, watch=False):
    answer['answer'] = '\n'.join(answer.pop('lines'))
    answer['warnings'] = list(dict.fromkeys(answer['warnings']))
    return dict(answer, status=status, plan=plan, can_watch=watch)


def _measure(conn, plan, answer, step):
    facts = {}
    for key in plan['metrics']:
        try:
            facts[key] = AGENTS[key].run(conn, key, plan, answer, step)
        except MetricError as exc:
            facts[key] = None
            answer['missing'].append(METRICS[key]['label'])
            answer['warnings'].append(str(exc))
    answer['observations'] = facts
    return facts


def _empty():
    return dict(values={}, missing=[], lines=[], tables=[], charts=[], warnings=[], citations=[])


def _plan_question(query, previous, directory, runtime, answer, step):
    now = runtime.progress.day
    if previous and previous.get('awaiting_metric'):
        for key in previous['metrics']:
            if key in METRICS and query == '继续调查' + METRICS[key]['label']:
                chosen = dict(previous, metrics=[key], investigate=True, clarification='')
                del chosen['awaiting_metric']
                return chosen
    composite = split_plan(query, now, previous, directory)
    if composite is not None and composite.get('tasks') and not composite.get('clarification'):
        answer['planning'] = 'rules'
        return composite
    if should_split(query):
        if runtime.assist and len(query) <= 1000:
            step('按原问题拆分科室、指标与日期')
            try:
                parts = runtime.call('拆分分析任务', react_gateway.split_question, query)
                candidate = validated_tasks(query, now, previous, directory, parts)
                if candidate.get('tasks') and not candidate['clarification']:
                    answer['planning'] = 'model'
                    return candidate
                answer['warnings'].append('未能核实模型的分句，已按原文重新匹配。')
            except react_gateway.DecisionError as exc:
                if exc.code == 'cancelled':
                    raise ValueError('分析已停止。') from None
                answer['warnings'].append('本机模型未完成分句，已按原文重新匹配。')
    if composite is not None:
        answer['planning'] = 'rules'
        return composite
    return operation_plan(query, now, previous, directory) or make_plan(query, now, previous, directory)


def analyze(payload, owner, previous, memory, step, cancelled, guard=None):
    config = current_app.config
    mode = 'off' if payload.get('_plan') else payload.get('react_mode', 'auto')
    runtime = AnalysisRuntime(config, mode, cancelled, guard)
    runtime.progress = InvestigationProgress(config, today(), getattr(g, 'analysis_checkpoint', None),
                                             getattr(g, 'save_analysis_checkpoint', None))
    result = _analyze(payload, owner, previous, memory, step, runtime)
    runtime.guard()
    def select(state, options):
        step('根据已核验的证据整理核查建议')
        try:
            return runtime.call('整理核查建议', react_gateway.prioritize, state, options)
        except react_gateway.DecisionError as exc:
            if exc.code == 'cancelled':
                raise ValueError('分析已停止。') from None
            result['warnings'].append('本机建议排序不可用，已保留按规则生成的核查建议。')
            return options

    # 简单查数、定期跟踪和降级核算均不再次请求模型。
    use_model = (runtime.assist and runtime.available and
                 (result.get('react') or {}).get('mode') == 'model')
    attach_evidence(result, select if use_model else None)
    runtime.guard()
    result['runtime'] = runtime.summary()
    return result


def _analyze(payload, owner, previous, memory, step, runtime):
    query = payload['message']
    cancelled = runtime.cancelled
    files = payload.get('attachments', [])
    knowledge = payload.get('knowledge_settings', {})
    answer = _empty()
    config = current_app.config
    mode = payload.get('react_mode', 'auto')
    if runtime.progress.day != today():
        answer['warnings'].append(f'已按首次调查日期 {runtime.progress.day} 确定相对时间范围。')
    if config['DEMO_MODE']:
        answer['warnings'].append('演示环境。以下结果不可用作医院业务数据。')
    if files or knowledge.get('enabled'):
        step('检索所选资料，核对引用位置')
        sources = read_sources(config['ANALYSIS_ROOT'], owner, files, query, knowledge,
                               checkpoint=lambda: step('读取下一份资料'))
        answer['lines'].append(sources['answer'])
        for field in ('tables', 'citations', 'warnings'):
            answer[field].extend(sources[field])
        if files and not re.search('业务库|院内数据|数据库', query):
            if mode == 'deep':
                answer['warnings'].append('仅处理所选资料。若要同时调查运营指标，请在问题中明确写出“业务库”。')
            return _finish(answer, 'completed' if sources['citations'] else 'no_data')

    step('核对指标、时间和科室范围')
    with snapshot(config['DATABASE_PATH'], cancelled) as conn:
        directory = departments(conn)
    # 显式指代才跨越上一轮。只承接同一用户在当前会话核实过的分析计划。
    anchor = re.fullmatch(r'(?:沿用|按|回到|继续)?(上上次|上上轮|上次|上轮)(?:的)?(?:分析|口径|范围|问题)?[，,、 ]*(.*)', query)
    if anchor and '按上次有帮助的口径' not in query and not payload.get('_plan'):
        history = getattr(g, 'analysis_history', [])
        offset = 2 if anchor[1].startswith('上上') else 1
        if len(history) < offset:
            answer['lines'].append('当前对话中没有可沿用的对应结果，请重新指定指标和时间。')
            return _finish(answer, 'needs_input')
        previous = history[-offset]
        query = anchor[2] or '继续'
        answer['warnings'].append('已沿用当前对话中' + anchor[1] + '的分析范围，数据已重新读取。')
    plan = payload.get('_plan')
    if plan:
        answer['warnings'].append('月度跟踪按已入库记录计算。结算完整性待确认，最近一个完整月补录后可产生修订。')
    if not plan:
        if re.fullmatch(r'确认(使用)?(该)?(指标|口径)[。！]?', query) and (previous or {}).get('proposal'):
            plan = dict(previous, metrics=[previous['proposal']], clarification='')
            del plan['proposal']
            if not plan.get('start') or not plan.get('end'):
                plan['clarification'] = '请补充分析的起止日期。'
        elif '按上次有帮助的口径' in query:
            if not memory:
                answer['lines'].append('尚无可复用的口径。请先为一条指标分析标记“有帮助”。')
                return _finish(answer, 'needs_input')
            plan = make_plan(query.replace('按上次有帮助的口径', '继续'), today(), memory, directory)
            answer['warnings'].append('沿用你最近标为有帮助的指标范围，已重新读取业务数据。')
        else:
            if anchor and query == '继续' and previous:
                plan = dict(previous)
            else:
                plan = _plan_question(query, previous, directory, runtime, answer, step)
        plan['ascending'] = (bool(re.search('最低|最少|从低到高|升序', query))
                             or bool(plan['ranking'] and (previous or {}).get('ascending')
                                     and not re.search('最高|最多|从高到低|降序', query)))
    if plan['clarification']:
        if knowledge.get('enabled') and not plan['metrics'] and not files:
            return _finish(answer, 'completed' if answer['citations'] else 'no_data')
        if (mode == 'auto' and not files and not knowledge.get('enabled') and config['ANALYSIS_MODEL_ENABLED'] is True
                and plan['clarification'].startswith('请说明要分析的指标')):
            step('请求模型建议标准指标，等待确认')
            proposal = propose_metric(query)
            if proposal:
                plan['proposal'] = proposal
                label = METRICS[proposal]['label']
                plan['clarification'] = (f'你指的是“{label}”吗？{METRICS[proposal]["definition"]}'
                                         '如合适，请回复“确认指标”，或重新说明指标和日期。')
        if plan.get('proposal'):
            answer['clarification_options'] = ['确认指标']
        elif '日期' in plan['clarification'] and plan.get('metrics'):
            answer['clarification_options'] = ['上个月', '本月']
        answer['lines'].append(plan['clarification'])
        return _finish(answer, 'needs_input', plan)

    if any(name not in directory for name in plan.get('departments', [])):
        answer['lines'].append('原科室范围已不可用，请重新确认科室。')
        return _finish(answer, 'needs_input')
    if plan.get('tasks'):
        return _combined(payload, owner, plan, answer, step, runtime)
    return _one(payload, owner, plan, answer, step, runtime)


def _children(payload, owner, tasks, step, runtime):
    # 只有相互独立的固定查数可以并行。模型调查和进度保存始终由主线程顺序执行。
    app = current_app._get_current_object()
    parallel = (len(tasks) > 1 and app.config['ANALYSIS_WORKERS'] >= 2
                and payload.get('react_mode') != 'deep'
                and all(not (t.get('investigate') or t.get('operation')) for t in tasks))
    if parallel:
        step(f'并行核算 {len(tasks)} 项独立查询')

        def compute(task):
            with app.app_context():
                runtime.guard()
                # 每个线程有自己的只读连接。不可从工作线程写会话进度。
                return _one(payload, owner, task, _empty(), lambda _: None, runtime)

        with ThreadPoolExecutor(max_workers=2, thread_name_prefix='metric') as pool:
            yield from pool.map(compute, tasks)
    else:
        for index, task in enumerate(tasks, 1):
            runtime.guard()
            step(f"核算第 {index} 项，共 {len(tasks)} 项")
            yield _one(payload, owner, task, _empty(), step, runtime)


def _combined(payload, owner, plan, answer, step, runtime):
    # 跨任务期间不长持读锁。首末核对同一个数据库版本，防止拼接两次导入。
    children = []
    try:
        with investigation_reads(current_app.config['DATABASE_PATH'], runtime.cancelled, runtime.deadline) as read:
            with read():
                pass
            runtime.guard()
            for index, child in enumerate(_children(payload, owner, plan['tasks'], step, runtime), 1):
                runtime.guard()
                if child['status'] == 'needs_input':
                    answer['lines'].append(f"第 {index} 项需补充信息。{child['answer']}")
                    return _finish(answer, 'needs_input', plan)
                children.append(child)
                with read():
                    pass
    except SourceChanged:
        raise ValueError('分项核算期间数据已变更，请重新分析。') from None
    answer['subresults'] = children
    for index, child in enumerate(children, 1):
        prefix = f'第 {index} 项'
        answer['lines'].append(prefix + ' · ' + child['answer'])
        if child.get('delegations'):
            answer.setdefault('delegations', []).extend(
                dict(item, task=index) for item in child['delegations'])
        for key, value in child['values'].items():
            # 同指标跨期或跨科室不能求和，逐项保留在 subresults 与证据索引中。
            if sum(key in item['values'] for item in children) == 1:
                answer['values'][key] = value
        for field in ('charts', 'tables'):
            answer[field].extend(dict(item, title=prefix + ' · ' + item['title']) for item in child[field])
        for field in ('warnings', 'missing'):
            answer[field].extend(prefix + ' · ' + item for item in child[field])
        answer['citations'].extend(child['citations'])
    investigated = [item['react'] for item in children if item.get('react')]
    if investigated:
        answer['react'] = dict(mode='model' if all(r['mode']=='model' for r in investigated) else 'fallback',
                               rounds=sum(r['rounds'] for r in investigated),
                               trace=[dict(t, label=f"第 {i} 项 · " + t['label'])
                                      for i, item in enumerate(children, 1)
                                      for t in item.get('react', {}).get('trace', [])],
                               reason=' '.join(dict.fromkeys(r['reason'] for r in investigated)))
    return _finish(answer, 'no_data' if answer['missing'] else 'completed', plan)


def _one(payload, owner, plan, answer, step, runtime):
    config = current_app.config
    mode = payload.get('react_mode', 'auto')
    cancelled = runtime.cancelled
    if (plan.get('operation') or {}).get('kind') in ('definition', 'catalog'):
        run_operation(None, plan, answer, step, today())
        return _finish(answer, 'completed', plan)
    if not plan.get('start') or not plan.get('end'):
        answer['lines'].append('请补充分析的起止日期。')
        return _finish(answer, 'needs_input', plan)
    if plan['start'] > today().isoformat():
        answer['lines'].append('所选期间尚未开始，请选择已发生的日期。')
        return _finish(answer, 'needs_input', plan)
    if 'performance' in plan['metrics']:
        try:
            require_closed_months(plan['start'], plan['end'], today())
        except MetricError as exc:
            plan['clarification'] = str(exc)
            answer['lines'].append(plan['clarification'])
            return _finish(answer, 'needs_input', plan)
    if plan['end'] > runtime.progress.day.isoformat():
        plan['end'] = runtime.progress.day.isoformat()
        answer['warnings'].append('所选期间尚未结束，统计截止到今天。')
    scope = '、'.join(plan['departments']) or '全院'
    answer['lines'].append(f"{scope} · {plan['start']} 至 {plan['end']}")
    if plan['end'] >= today().isoformat():
        answer['warnings'].append('查询包含今天或尚未结束的日期，已入库记录可能不完整。')
    if plan.get('operation'):
        runtime.guard()
        with snapshot(config['DATABASE_PATH'], cancelled) as conn:
            try:
                run_operation(conn, plan, answer, step, today())
            except MetricError as exc:
                answer['missing'].append('操作所需数据')
                answer['warnings'].append(str(exc))
        if answer['missing']:
            answer['lines'].append('缺少可核算的数据，请先核对范围和来源。')
        return _finish(answer, 'no_data' if answer['missing'] else 'completed', plan)
    if 'revenue' in plan['metrics'] and set(plan['metrics']) & {'profit', 'expenses'}:
        answer['warnings'].append('收入明细与财务汇总来自不同表，请分别核对，不能直接相减。')
    explore = not payload.get('_plan') and (mode == 'deep' or (mode == 'auto' and plan['investigate']))
    if mode == 'off':
        plan = dict(plan, investigate=False)
    elif explore:
        plan = dict(plan, investigate=True)
    result = None
    if explore and config['ANALYSIS_REACT_ENABLED']:
        result = investigate(payload, owner, plan, answer, step, cancelled, runtime.guard, _measure, runtime)
    elif explore and mode == 'deep':
        answer['warnings'].append('本机模型调查未启用，已按固定流程核算。')
    if result is None:
        with snapshot(config['DATABASE_PATH'], cancelled) as conn:
            facts = _measure(conn, plan, answer, step)
        if explore:
            check_premise(plan, facts, answer)
    else:
        answer = result
    if answer.get('clarification_options'):
        plan = dict(plan, awaiting_metric=True, clarification=answer['react']['reason'])
        return _finish(answer, 'needs_input', plan)
    step('复核结果、来源和缺失项')
    if answer['missing']:
        answer['lines'].append('以下项目无法完整核算，请检查数据和范围。' + '、'.join(answer['missing']))
        return _finish(answer, 'no_data', plan)
    if not answer['values'] or not answer['citations']:
        raise ValueError('没有可验证的计算结果。')
    return _finish(answer, 'completed', plan, not (
        payload.get('attachments') or payload.get('knowledge_settings', {}).get('enabled') or payload.get('_plan')))

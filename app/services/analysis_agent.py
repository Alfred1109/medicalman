"""医院运营分析。范围由用户确认，模型只选择受限工具，所有数值由本地服务核算。"""
import json
import os
import re
from datetime import date
from urllib.parse import urlsplit

import requests
from flask import current_app

from .analysis_experts import AGENTS
from .analysis_plan import make_plan
from .analysis_react import check_premise, investigate
from .analysis_sources import read_sources
from .metrics import METRICS, MetricError, require_closed_months
from .safe_query import snapshot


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
    return facts


def analyze(payload, owner, previous, memory, step, cancelled, guard=None):
    query = payload['message']
    files = payload.get('attachments', [])
    knowledge = payload.get('knowledge_settings', {})
    answer = dict(values={}, missing=[], lines=[], tables=[], charts=[], warnings=[], citations=[])
    config = current_app.config
    mode = payload.get('react_mode', 'auto')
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
            plan = make_plan(query, today(), previous, directory)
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
        answer['lines'].append(plan['clarification'])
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
    if plan['end'] > today().isoformat():
        plan['end'] = today().isoformat()
        answer['warnings'].append('所选期间尚未结束，统计截止到今天。')
    scope = '、'.join(plan['departments']) or '全院'
    answer['lines'].append(f"{scope} · {plan['start']} 至 {plan['end']}")
    if plan['end'] >= today().isoformat():
        answer['warnings'].append('查询包含今天或尚未结束的日期，已入库记录可能不完整。')
    if 'revenue' in plan['metrics'] and set(plan['metrics']) & {'profit', 'expenses'}:
        answer['warnings'].append('收入明细与财务汇总来自不同表，请分别核对，不能直接相减。')
    explore = not payload.get('_plan') and (mode == 'deep' or (mode == 'auto' and plan['investigate']))
    if mode == 'off':
        plan = dict(plan, investigate=False)
    elif explore:
        plan = dict(plan, investigate=True)
    result = None
    if explore and config['ANALYSIS_REACT_ENABLED']:
        result = investigate(payload, owner, plan, answer, step, cancelled or (lambda: False),
                             guard or (lambda: None), _measure)
    elif explore and mode == 'deep':
        answer['warnings'].append('本机模型调查未启用，已按固定流程核算。')
    if result is None:
        with snapshot(config['DATABASE_PATH'], cancelled) as conn:
            facts = _measure(conn, plan, answer, step)
        if explore:
            check_premise(plan, facts, answer)
    else:
        answer = result
    step('复核结果、来源和缺失项')
    if answer['missing']:
        answer['lines'].append('以下项目无法完整核算，请检查数据和范围。' + '、'.join(answer['missing']))
        return _finish(answer, 'no_data', plan)
    if not answer['values'] or not answer['citations']:
        raise ValueError('没有可验证的计算结果。')
    return _finish(answer, 'completed', plan, not (files or knowledge.get('enabled') or payload.get('_plan')))

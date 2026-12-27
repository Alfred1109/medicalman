"""为分析结果建立可追溯的证据索引和受约束的调查摘要。

索引记录实际返回的数值和引用，不执行新的数据库查询，也不声称独立复算。
"""
from __future__ import annotations

import math
import re

from .metrics import METRICS


def _finite(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def _strings(value):
    return [x for x in value if isinstance(x, str)] if isinstance(value, list) else []


def _primary_sources(citations, label):
    # 指标计算服务的主来源以指标名开头；对照期及知识正文不能冒充主结果来源。
    return [c for c in _strings(citations) if c.startswith(label + ' · ')]


def _version(citations):
    versions = set()
    for citation in citations:
        found = re.search(r'(?:^| · )口径 v([^ ·。]+)', citation)
        if found:
            versions.add(found.group(1))
    return next(iter(versions)) if len(versions) == 1 else None


def _item(metric, value, plan, citations, identifier):
    metadata = METRICS[metric]
    period = f"{plan.get('start')} 至 {plan.get('end')}"
    scope = '、'.join(plan.get('departments') or []) or '全院'
    sources = [c for c in _primary_sources(citations, metadata['label'])
               if f' · {scope} · {period}' in c]
    # 单位及定义只在来源明确绑定了当前目录的版本时提供。
    # 历史数据可能由另一版口径计算，不能用当前目录伪造其定义。
    from .metrics import METRIC_VERSION
    version = _version(sources)
    known_definition = version == METRIC_VERSION
    return {
        'id': identifier, 'metric': metric, 'label': metadata['label'],
        'value': value, 'unit': metadata['unit'] if known_definition else None,
        'period': {'start': plan.get('start'), 'end': plan.get('end')},
        'departments': list(plan.get('departments') or []),
        'definition': metadata['definition'] if known_definition else None,
        'metric_version': version,
        'citations': sources,
        'verification': ('已关联计算结果的来源，尚未独立复算。' if sources
                         else '当前结果未提供对应的指标来源引用，尚未独立复算。'),
    }


def _complex(result):
    plan = result.get('plan') or {}
    return bool(plan.get('investigate') or plan.get('tasks') or
                plan.get('operation') or result.get('subresults'))


def _entry(text, identifiers=()):
    return {'text': text, 'evidence_ids': list(identifiers)}


def _display(value):
    """面向读者显示数字，证据索引本身保留原始数值。"""
    if _finite(value):
        return format(value, '.6g') if isinstance(value, float) else str(value)
    return str(value)


def _add_comparison(item, plan, observation, citations):
    # 普通查数也返回 prior=None 的占位 observation，不应被解释为对照数据缺失。
    if not plan.get('comparison') and not plan.get('investigate'):
        return
    if not isinstance(observation, dict) or type(observation.get('comparable')) is not bool:
        return
    current, prior = observation.get('current'), observation.get('prior')
    if not _finite(current) or current != item['value']:
        return
    try:
        from .analysis_experts import comparison_window
        start, end = comparison_window(plan)
    except (KeyError, TypeError, ValueError, OverflowError):
        return
    label = METRICS[item['metric']]['label']
    expected = f"对照期 · {label} · {start} 至 {end} · "
    baseline_sources = [value for value in _strings(citations) if value.startswith(expected)]
    item['comparison'] = {
        'current': current, 'prior': prior if _finite(prior) else None,
        'comparable': observation['comparable'] and _finite(prior),
        'period': {'start': start, 'end': end}, 'citations': baseline_sources,
    }


def _direction(item):
    comparison = item.get('comparison')
    if not isinstance(comparison, dict) or not comparison.get('comparable'):
        return None
    delta = comparison['current'] - comparison['prior']
    return 1 if delta > 0 else -1 if delta < 0 else 0


def _synthesize(items, result, select, missing_checks, sources):
    ids = [item['id'] for item in items]
    references = ids[:5]
    findings = []
    # 排名表和证据索引保留所有名次，摘要只显示前 5 条。
    shown = items[:5]
    for item in shown:
        unit = item['unit'] or ''
        period = item['period']
        scope = '、'.join(item['departments']) or '全院'
        comparison = item.get('comparison')
        value = _display(item['value'])
        label = '补查' if item.get('role') == 'check' else '核算'
        if item.get('role') == 'change_rank' and comparison and comparison.get('comparable'):
            baseline = comparison['period']
            text = (f"{scope} · {item['label']}为 {value}{unit}，"
                    f"{baseline['start']} 至 {baseline['end']} 为 {_display(comparison['prior'])}{unit}，"
                    f"{period['start']} 至 {period['end']} 为 {_display(comparison['current'])}{unit}。")
        elif comparison and comparison.get('comparable'):
            baseline = comparison['period']
            text = (f"{scope} · {item['label']}，{baseline['start']} 至 {baseline['end']} 为 "
                    f"{_display(comparison['prior'])}{unit}，{period['start']} 至 {period['end']} "
                    f"为 {value}{unit}。")
        else:
            text = (f"{label} · {scope} · {period['start']} 至 {period['end']} "
                    f"· {item['label']}为 {value}{unit}。")
        findings.append(_entry(text, [item['id']]))
    if len(items) > len(shown):
        findings.append(_entry(f'其余 {len(items) - len(shown)} 项结果见证据索引。'))
    evidence = [_entry('各项数字的来源及口径见证据索引。')]
    limitations = []
    if _strings(result.get('warnings')):
        limitations.append(_entry('分析过程存在提示，请结合结果中的注意事项复核。'))
    if any(not item['citations'] for item in items):
        limitations.append(_entry('部分数值未取得对应的指标来源引用，请核查。'))
    if any(not item['metric_version'] for item in items):
        limitations.append(_entry('部分数值未记录可核实的指标口径版本。'))
    incomplete = [item['id'] for item in items
                  if item.get('comparison') and not item['comparison']['comparable']]
    missing_prior_sources = [item['id'] for item in items if item.get('comparison')
                             and item['comparison']['comparable'] and not item['comparison']['citations']]
    if incomplete:
        limitations.append(_entry('部分指标缺少可比的对照数据，未据此判断变化。', incomplete[:5]))
    if missing_prior_sources:
        limitations.append(_entry('部分对照期未取得对应的来源引用，请核查。', missing_prior_sources[:5]))
    if missing_checks:
        limitations.append(_entry('部分补查缺少可核算数据，不能据此判断其变化。'))
    if result.get('missing'):
        limitations.append(_entry('部分主指标或对照期无法完整核算，详见结果中的缺项。'))
    limitations.append(_entry('本摘要未对源数据进行独立复算。'))
    plan = result.get('plan') or {}
    investigation = bool(plan.get('investigate') or any(
        isinstance(source, dict) and (source.get('plan') or {}).get('investigate')
        for source in sources if isinstance(source, dict) and isinstance(source.get('plan'), dict)))
    hypotheses, counterevidence = [], []
    # 仅使用各子项由服务端 check_premise 设置的提示，并绑定该项的主指标。
    for group_index, source in enumerate(sources):
        if not isinstance(source, dict) or source.get('status') not in ('completed', 'no_data'):
            continue
        conflict = source.get('premise_conflict')
        if isinstance(conflict, str) and conflict:
            group_ids = [item['id'] for item in items
                         if item.get('analysis_group') == group_index and item.get('role') != 'check']
            entry = _entry(conflict, group_ids[:5])
            entry['analysis_group'] = group_index
            counterevidence.append(entry)
    main = [item for item in items if item.get('role') != 'check' and _direction(item) is not None]
    checks = [item for item in items if item.get('role') == 'check' and _direction(item) is not None]
    relations = set()
    for check in checks:
        for primary in main:
            if primary.get('analysis_group') != check.get('analysis_group'):
                continue
            first, second = _direction(primary), _direction(check)
            if first == 0 or second == 0:
                continue
            relation = '同向' if first == second else '反向'
            relations.add(relation)
            hypotheses.append(_entry(
                f"{primary['label']}与补查的{check['label']}在各自范围内{relation}变化，"
                '可作为进一步核查的线索，不能据此判断原因。',
                [primary['id'], check['id']]))
            break
    if investigation:
        if counterevidence:
            for conflict in reversed(counterevidence):
                entry = _entry('题设变化尚未得到支持，请先核对期间和口径。', conflict['evidence_ids'])
                entry['analysis_group'] = conflict['analysis_group']
                hypotheses.insert(0, entry)
        elif not hypotheses:
            hypotheses.append(_entry('变化原因仍需结合业务过程和补充数据核查。', references))
        limitations.append(_entry('同期变化提供核查线索，不能单凭相关性确定原因。'))
    candidates = {
        'review_sources': _entry('核对指标口径、来源和所选时间范围。'),
        'review_quality': _entry('结合缺失与覆盖情况核查数据完整性。'),
        'review_cause': _entry('结合业务过程和补充数据进一步核查变化原因。'),
        'review_premise': _entry('先核对用户提出的变化方向、统计期间和指标口径。'),
        'review_prior': _entry('补齐对照期记录和来源后再比较变化。', (incomplete + missing_prior_sources)[:5]),
        'review_missing_checks': _entry('补齐未能核算的补查数据，再评估相关线索。'),
        'review_missing_primary': _entry('先补齐无法核算的主指标或对照期数据，再继续调查。'),
        'review_disagreement': _entry('核对反向变化指标的范围和业务口径，进一步调查差异。'),
    }
    options = ['review_sources', 'review_quality']
    if incomplete or missing_prior_sources:
        options.append('review_prior')
    if missing_checks:
        options.append('review_missing_checks')
    if result.get('missing'):
        options.append('review_missing_primary')
    if '反向' in relations:
        options.append('review_disagreement')
    if investigation:
        options.append('review_premise' if counterevidence else 'review_cause')
    order = options
    if callable(select):
        # 仅暴露是否有不同类型的现象，不发送问题、科室、原文或数值。
        state = {
            'kind': 'investigation' if investigation else 'analysis',
            'has_warnings': bool(_strings(result.get('warnings'))),
            'has_missing_sources': any(not item['citations'] for item in items),
            'has_counterevidence': bool(counterevidence),
            'has_uncomparable': bool(incomplete),
            'has_missing_checks': bool(missing_checks),
            'has_opposite_changes': '反向' in relations,
        }
        picked = select(state, options[:])
        if (isinstance(picked, list) and picked and len(picked) <= len(options)
                and all(isinstance(x, str) for x in picked)
                and len(set(picked)) == len(picked) and set(picked) <= set(options)):
            order = picked
    return {
        'findings': findings, 'evidence': evidence, 'hypotheses': hypotheses,
        'counterevidence': counterevidence, 'limitations': limitations,
        'recommendations': [candidates[key] for key in order],
    }


def attach_evidence(result, select=None):
    """为结果原位添加来源映射。可重复调用且不改变原有数值与答案。

    select 只收到非敏感的分类状态和固定候选建议标识，返回相同标识的排列。
    可返回候选的非空子集；返回非法列表时维持默认次序。
    回调异常由调用方处理，停止或权限撤回不会被吞掉。
    """
    if not isinstance(result, dict):
        raise TypeError('分析结果必须为对象。')
    if result.get('status') not in ('completed', 'no_data'):
        return result
    children = result.get('subresults')
    sources = children if isinstance(children, list) and children else [result]
    items = []
    missing_checks = False
    for group_index, source in enumerate(sources):
        if not isinstance(source, dict) or source.get('status') not in ('completed', 'no_data'):
            continue
        plan = source.get('plan')
        values = source.get('values')
        if not isinstance(plan, dict) or not isinstance(values, dict):
            continue
        for metric, value in values.items():
            if metric in METRICS and _finite(value):
                item = _item(metric, value, plan, source.get('citations'), f'E{len(items)+1}')
                item['role'] = 'primary'
                item['analysis_group'] = group_index
                observations = source.get('observations')
                observation = observations.get(metric) if isinstance(observations, dict) else None
                _add_comparison(item, plan, observation, source.get('citations'))
                items.append(item)
        checks = source.get('checks')
        if isinstance(checks, list):
            for check in checks:
                if not isinstance(check, dict) or check.get('metric') not in METRICS:
                    continue
                observation = check.get('observation')
                if not isinstance(observation, dict) or not _finite(observation.get('current')):
                    missing_checks = True
                    continue
                departments = check.get('departments')
                if not isinstance(departments, list) or not all(isinstance(d, str) for d in departments):
                    continue
                subplan = dict(plan, departments=departments)
                item = _item(check['metric'], observation['current'], subplan, check.get('citations'), f'E{len(items)+1}')
                item['role'] = 'check'
                item['analysis_group'] = group_index
                _add_comparison(item, subplan, observation, check.get('citations'))
                items.append(item)
        operation = plan.get('operation') if isinstance(plan.get('operation'), dict) else {}
        kind = operation.get('kind')
        metric_keys = plan.get('metrics') if isinstance(plan.get('metrics'), list) else []
        if len(metric_keys) != 1 or metric_keys[0] not in METRICS:
            continue
        metric = metric_keys[0]
        meta = METRICS[metric]
        citations = source.get('citations')
        if kind == 'rank':
            rows = values.get('rank_' + metric)
            if isinstance(rows, list):
                for row in rows:
                    if (isinstance(row, dict) and isinstance(row.get('department'), str)
                            and _finite(row.get('value'))):
                        item = _item(metric, row['value'], plan, citations, f'E{len(items)+1}')
                        item['departments'] = [row['department']]
                        item['verification'] = ('已关联该排名所用范围的来源，尚未独立复算。'
                                                if item['citations'] else item['verification'])
                        items.append(item)
        elif kind == 'change_rank':
            rows = values.get('change_rank_' + metric)
            try:
                from .analysis_experts import comparison_window
                baseline_start, baseline_end = comparison_window(plan)
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if isinstance(rows, list) and not rows and source.get('status') == 'completed':
                item = _item(metric, '已入库科室未发现下降', plan, citations, f'E{len(items)+1}')
                prior_item = _item(metric, '已入库科室未发现下降', dict(plan, start=baseline_start, end=baseline_end),
                                   citations, item['id'])
                versions = (item['metric_version'], prior_item['metric_version'])
                item.update(metric='change_rank_' + metric, label=meta['label'] + '下降额排名',
                            unit=None, role='change_rank_empty', analysis_group=group_index,
                            metric_version=versions[0] if versions[0] and versions[0] == versions[1] else None,
                            citations=item['citations'] + prior_item['citations'],
                            verification=('已关联本期和对照期来源，未独立复算。'
                                          if item['citations'] and prior_item['citations'] else
                                          '两期来源未完整关联，未独立复算。'))
                items.append(item)
            if isinstance(rows, list):
                for row in rows:
                    if not (isinstance(row, dict) and isinstance(row.get('department'), str)
                            and all(_finite(row.get(name)) for name in ('current', 'prior', 'delta'))
                            and math.isclose(row['delta'], row['current'] - row['prior'], rel_tol=1e-9, abs_tol=1e-8)):
                        continue
                    item = _item(metric, row['delta'], plan, citations, f'E{len(items)+1}')
                    baseline_plan = dict(plan, start=baseline_start, end=baseline_end)
                    prior_item = _item(metric, row['prior'], baseline_plan, citations, item['id'])
                    versions = (item['metric_version'], prior_item['metric_version'])
                    item.update(metric='change_rank_' + metric, label=meta['label'] + '变化额',
                                departments=[row['department']], role='change_rank',
                                analysis_group=group_index,
                                metric_version=versions[0] if versions[0] and versions[0] == versions[1] else None,
                                comparison={'current': row['current'], 'prior': row['prior'], 'comparable': True,
                                            'period': {'start': baseline_start, 'end': baseline_end},
                                            'citations': prior_item['citations']},
                                verification=('已复核本期减对照期的变化额，源数据尚未独立复算。'
                                              if item['citations'] and prior_item['citations'] else
                                              '已复核变化额算术关系，两期来源引用未完整关联。'))
                    items.append(item)
        elif kind == 'share':
            value = values.get('share_' + metric)
            departments = plan.get('departments') or []
            tables = source.get('tables') or []
            rows = [row for table in tables if isinstance(table, dict)
                    and table.get('title') == meta['label'] + '占比'
                    for row in (table.get('rows') or [])
                    if isinstance(row, (list, tuple)) and len(row) == 4]
            if _finite(value) and len(departments) == 1 and len(rows) == 1:
                row = rows[0]
                if (row[0] == departments[0] and all(_finite(v) for v in row[1:])
                        and row[2] > 0 and 0 <= row[1] <= row[2]
                        and math.isclose(value, row[1] / row[2] * 100, rel_tol=1e-10, abs_tol=1e-10)
                        and math.isclose(value, row[3], rel_tol=1e-10, abs_tol=1e-10)):
                    item = _item(metric, value, plan, citations, f'E{len(items)+1}')
                    all_sources = _primary_sources(citations, meta['label'])
                    period = f"{plan.get('start')} 至 {plan.get('end')}"
                    numerator = [c for c in all_sources if f" · {departments[0]} · {period}" in c]
                    denominator = [c for c in all_sources if f" · 全院 · {period}" in c]
                    item.update(metric='share_' + metric, label=meta['label'] + '占比', unit='%',
                                definition='科室值除以同期全院值，乘以 100%。',
                                metric_version=_version(numerator + denominator) if numerator and denominator else None,
                                citations=numerator + denominator,
                                components=[
                                    {'label': '科室值', 'value': row[1], 'unit': meta['unit'],
                                     'departments': [departments[0]], 'citations': numerator},
                                    {'label': '全院值', 'value': row[2], 'unit': meta['unit'],
                                     'departments': [], 'citations': denominator},
                                ],
                                verification=('已复核占比与分子、分母的算术关系，源数据尚未独立复算。'
                                              if numerator and denominator else
                                              '已复核占比算术关系，分子或分母来源未完整关联。'))
                    items.append(item)
        elif kind == 'quality':
            value = values.get('quality_' + metric)
            labels = {'observed': '已核查', 'attention': '需关注', 'empty': '无记录', 'unavailable': '无法核查'}
            if isinstance(value, str) and value in labels:
                item = _item(metric, labels[value], plan, citations, f'E{len(items)+1}')
                item.update(metric='quality_' + metric, label=meta['label'] + '数据质量',
                            unit=None, definition='所选范围的数据质量检查结果。')
                items.append(item)
    has_conflict = any(isinstance(source, dict) and source.get('status') in ('completed', 'no_data')
                       and isinstance(source.get('premise_conflict'), str) and source['premise_conflict']
                       for source in sources)
    if not items and not (_complex(result) and (result.get('missing') or missing_checks or has_conflict)):
        return result
    result['evidence'] = {'version': 1, 'items': items}
    if _complex(result):
        result['synthesis'] = _synthesize(items, result, select, missing_checks, sources)
    return result

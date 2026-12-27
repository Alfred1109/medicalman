"""有明确来源和口径的医院运营指标查询。

本模块只读调用方提供的连接。口径是当前项目的数据实现约定，须由业务方确认。
"""

from datetime import date, timedelta
import calendar
import json
import math
import sqlite3


class MetricError(ValueError):
    """指标无法可靠计算时返回可展示的错误。"""


METRIC_VERSION = "1"
METRICS = {
    "visits": {"label": "就诊人次", "unit": "人次", "source": "visits",
               "definition": "按就诊日期统计 visits 表记录数，包含表内所有就诊类型。"},
    "outpatient": {"label": "门诊人次", "unit": "人次", "source": "visits",
                   "definition": "按就诊日期统计就诊类型为门诊、普通门诊、专家门诊的记录，其他类型不纳入，分类口径待医院确认。"},
    "patients": {"label": "就诊患者数", "unit": "人", "source": "visits",
                 "definition": "按就诊日期统计非空患者标识去重人数，跨期汇总再次去重。"},
    "outpatient_patients": {"label": "门诊患者数", "unit": "人", "source": "visits",
                            "definition": "按就诊日期统计就诊类型为门诊、普通门诊、专家门诊的非空患者标识去重人数，跨期汇总再次去重，分类口径待医院确认。"},
    "revenue": {"label": "收入", "unit": "元", "source": "revenue",
                "definition": "按收入日期汇总 revenue 表的 amount 字段。"},
    "admissions": {"label": "入院人次", "unit": "人次", "source": "admissions",
                   "definition": "按入院日期统计 admissions 表记录数。"},
    "surgeries": {"label": "手术记录数", "unit": "条", "source": "surgeries",
                  "definition": "按手术日期统计 surgeries 表记录数，包含所有状态。"},
    "los": {"label": "平均住院日", "unit": "天", "source": "admissions",
            "definition": "按入院日期筛选，对非空 length_of_stay 求平均，不等同于出院患者平均住院日。"},
    "expenses": {"label": "支出", "unit": "元", "source": "finance_summary",
                 "definition": "按日期汇总 finance_summary 中 type 为 expense 的 amount。"},
    "profit": {"label": "收支差额", "unit": "元", "source": "finance_summary",
               "definition": "按日期计算 finance_summary 中 income 金额减 expense 金额，不等同于核定利润。"},
    "drg_cases": {"label": "DRG记录数", "unit": "条", "source": "drg_records",
                  "definition": "按记录日期统计 drg_records 表记录数，记录数是否等同病例数需核验。"},
    "drg_cost": {"label": "DRG总成本", "unit": "数据源原单位", "source": "drg_records",
                 "definition": "按记录日期合计 drg_records.total_cost，字段单位和成本口径需确认。"},
    "cmi": {"label": "DRG平均权重", "unit": "无量纲", "source": "drg_records",
            "definition": "按记录日期对非空 weight_score 计算算术平均，不能未经核验等同于正式CMI。"},
    "performance": {"label": "门诊目标完成率", "unit": "%", "source": "门诊量、目标值",
                    "definition": "按科室、专科、年、月一对一匹配月目标和门诊量表汇总实际量，再以实际量合计除以目标量合计。数据来源不同于 visits。"},
}

_FIELDS = {
    "visits": ("visit_date", "COUNT(*)", ()),
    "outpatient": ("visit_date", "COUNT(*)", ("visit_type",)),
    "patients": ("visit_date", "COUNT(DISTINCT NULLIF(TRIM(patient_id), ''))", ("patient_id",)),
    "outpatient_patients": ("visit_date", "COUNT(DISTINCT NULLIF(TRIM(patient_id), ''))", ("patient_id", "visit_type")),
    "revenue": ("date", "SUM(amount)", ("amount",)),
    "admissions": ("admission_date", "COUNT(*)", ()),
    "surgeries": ("surgery_date", "COUNT(*)", ()),
    "los": ("admission_date", "AVG(length_of_stay)", ("length_of_stay",)),
    "expenses": ("date", "SUM(amount)", ("amount", "type")),
    "profit": ("date", "SUM(CASE type WHEN 'income' THEN amount WHEN 'expense' THEN -amount END)", ("amount", "type")),
    "drg_cases": ("record_date", "COUNT(*)", ()),
    "drg_cost": ("record_date", "SUM(total_cost)", ("total_cost",)),
    "cmi": ("record_date", "AVG(weight_score)", ("weight_score",)),
}


def metric_catalog():
    """展示与计算同源的口径和字段，保留查询结果的既有结构。"""
    groups = {
        '门诊与就诊': ('outpatient', 'outpatient_patients', 'visits', 'patients', 'performance'),
        '住院与手术': ('admissions', 'los', 'surgeries'),
        '收入与支出': ('revenue', 'expenses', 'profit'),
        'DRG 病组': ('drg_cases', 'drg_cost', 'cmi'),
    }
    formulas = {
        'visits': '就诊记录条数',
        'outpatient': '符合门诊类型的就诊记录条数',
        'patients': '期间内不同患者标识的个数',
        'outpatient_patients': '期间内符合门诊类型的不同患者标识个数',
        'performance': '匹配的实际量合计 ÷ 目标量合计 × 100%',
        'admissions': '入院记录条数',
        'surgeries': '手术记录条数',
        'los': '有效住院日合计 ÷ 有效住院日记录数',
        'revenue': '收入明细金额合计',
        'expenses': '财务汇总中支出金额合计',
        'profit': '财务汇总收入合计 − 同表支出合计',
        'drg_cases': '病组记录条数',
        'drg_cost': '病组总成本字段合计',
        'cmi': '非空权重合计 ÷ 非空权重记录数',
    }
    denominators = {
        'performance': '匹配的各科室、专科、月份的目标量之和，不能直接平均各项百分比。',
        'los': '所选入院记录中住院日非空的记录数。',
        'cmi': '所选病组记录中权重非空的记录数。',
    }
    catalog = {}
    for group, keys in groups.items():
        for metric in keys:
            field = _FIELDS[metric][0] if metric != 'performance' else '日期、年与月'
            catalog[metric] = dict(METRICS[metric], group=group, version=METRIC_VERSION,
                                   date_field=field, formula=formulas[metric],
                                   denominator=denominators.get(metric))
    return catalog


def metric_filter(metric):
    """业务记录的纳入条件。汇总、来源时效及重复核查使用相同范围。"""
    if metric in ('outpatient', 'outpatient_patients'):
        return "visit_type IN ('门诊', '普通门诊', '专家门诊')"
    if metric == 'expenses':
        return "type = 'expense'"
    if metric == 'profit':
        return "type IN ('income', 'expense')"
    return '1'


def complete_value(row):
    """是否有可纳入该期间排名或比较的数值，显式零值有效。"""
    return row.get('value') is not None and not row.get('incomplete')


def _date(value):
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() != value:
            raise ValueError
        return parsed
    except (TypeError, ValueError):
        raise MetricError("日期必须为 YYYY-MM-DD 格式。") from None


def require_closed_months(start, end, today):
    """月度目标仅能与已结束月份的实际量比较。"""
    first, last = _date(start), _date(end)
    if (first > last or first.day != 1 or last.day != calendar.monthrange(last.year, last.month)[1]
            or last >= today.replace(day=1)):
        raise MetricError("门诊目标完成率需要完整月份，请选择完整且已结束的自然月。")


def periods_in_range(start, end, grain):
    """按顺序列出起止日期覆盖的日、月或年，包括没有记录的期间。"""
    if grain == "total":
        return []
    current = start if grain == "day" else start.replace(day=1, month=1 if grain == "year" else start.month)
    periods = []
    while current <= end:
        periods.append(current.isoformat() if grain == "day" else current.isoformat()[:7 if grain == "month" else 4])
        if len(periods) > 10000:
            raise MetricError("查询时间跨度过大。")
        if current == date.max or (grain == "month" and current.year == 9999 and current.month == 12) or (grain == "year" and current.year == 9999):
            break
        if grain == "day":
            current += timedelta(days=1)
        elif grain == "month":
            current = current.replace(year=current.year + (current.month == 12), month=1 if current.month == 12 else current.month + 1)
        else:
            current = current.replace(year=current.year + 1)
    return periods


def _valid_date(column):
    """接受真实 ISO 日期及带时间的 ISO 表达，拒绝 SQLite 自动归一化的无效日期。"""
    return (f"COALESCE(typeof(\"{column}\") = 'text' AND "
            f"date(\"{column}\") = substr(\"{column}\", 1, 10) AND "
            f"date(\"{column}\") = date(\"{column}\", '+0 days'), 0)")


def _coverage(rows, observed, expected, grain, departments, by_department, warnings, *, invalid_dates=False):
    """按日或月检查可用值。只标记受影响的汇总行，保留原始统计值和稀疏行数。"""
    seen = {}
    for period, department in observed:
        seen.setdefault(department, set()).add(period)
    # 明确指定的一组科室必须全部有记录。全院合计不要求每个科室每天都有业务。
    if not rows:
        return {'incomplete': True, **({'invalid_dates': True} if invalid_dates else {})}
    groups = [None]
    if by_department or len(departments) > 1:
        groups = departments or sorted({row['department'] for row in rows}, key=lambda name: name or '')
    affected = set()
    incomplete = bool(invalid_dates)
    for department in groups:
        present = seen.get(department, set())
        missing = [p for p in expected if p not in present]
        if not missing:
            continue
        incomplete = True
        prefix = f"{department}的" if department else ""
        unit = "个月" if grain in ("year", "total") else "个统计周期"
        example = "、".join(missing[:3]) + ("等" if len(missing) > 3 else "")
        warnings.append(f"{prefix}{len(missing)} {unit}无记录或无可用数值（{example}），不能视为零。")
        if grain in ('total', 'year') or (len(departments) > 1 and not by_department):
            for p in missing:
                period = '合计' if grain == 'total' else p[:4] if grain == 'year' else p
                affected.add((period, department if by_department else None))
    for row in rows:
        if invalid_dates or row['value'] is None or (row['period'], row['department']) in affected:
            row['incomplete'] = True
    if invalid_dates:
        return {'incomplete': True, 'invalid_dates': True}
    return {'incomplete': True} if incomplete else {}


def _performance(conn, start, end, start_date, end_date, departments, grain, by_department):
    """使用完整月的已匹配实际量和目标计算加权完成率。"""
    if start_date.day != 1 or end_date.day != calendar.monthrange(end_date.year, end_date.month)[1]:
        raise MetricError("门诊目标是月目标，请选择完整月份。")
    if grain == "day":
        raise MetricError("月目标不能按日计算完成率。")
    for table, required in (("门诊量", {"科室", "专科", "日期", "数量"}),
                            ("目标值", {"科室", "专科", "年", "月", "目标值"})):
        columns = {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}
        if not columns:
            raise MetricError(f"数据表 {table} 不存在。")
        if required - columns:
            raise MetricError(f"数据表 {table} 缺少计算所需字段：{', '.join(sorted(required - columns))}。")
    dept_filter = ''
    if departments:
        dept_filter = ' AND 科室 IN (' + ','.join('?' for _ in departments) + ')'
    invalid_actual_dates = conn.execute(
        f'SELECT COUNT(*) FROM 门诊量 WHERE NOT {_valid_date("日期")}' + dept_filter,
        list(departments)).fetchone()[0]
    target_dates = conn.execute('SELECT 年, 月 FROM 目标值 WHERE 1=1' + dept_filter, list(departments)).fetchall()
    invalid_target_dates = sum(
        1 for y, m in target_dates
        if not (str(y).isascii() and str(y).isdigit() and len(str(y)) == 4 and 1 <= int(y) <= 9999
                and str(m).isascii() and str(m).isdigit() and 1 <= int(m) <= 12)
    )
    params = [start, end, *departments]
    actual_rows = conn.execute(
        'SELECT substr(date(日期),1,7), 科室, 专科, 数量 FROM 门诊量 '
        'WHERE date(日期) BETWEEN ? AND ? AND ' + _valid_date('日期') + dept_filter, params).fetchall()
    target_rows = conn.execute(
        "SELECT printf('%04d-%02d', CAST(年 AS INTEGER), CAST(月 AS INTEGER)), 科室, 专科, 目标值, 年, 月 FROM 目标值 "
        "WHERE printf('%04d-%02d', CAST(年 AS INTEGER), CAST(月 AS INTEGER)) BETWEEN ? AND ?" + dept_filter,
        [start[:7], end[:7], *departments]).fetchall()
    actual = {}
    for period, department, specialty, value in actual_rows:
        if not isinstance(department, str) or not department.strip():
            raise MetricError("门诊量记录缺少科室，无法匹配月目标。")
        if not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise MetricError("门诊实际量存在缺失、无效或负数，无法计算完成率。")
        key = (period, department, specialty)
        actual[key] = actual.get(key, 0) + value
        if not math.isfinite(actual[key]):
            raise MetricError("门诊实际量超出有效数值范围。")
    targets = {}
    for period, department, specialty, value, raw_year, raw_month in target_rows:
        if not str(raw_year).isdigit() or not str(raw_month).isdigit() or len(str(raw_year)) != 4 or not 1 <= int(raw_month) <= 12:
            raise MetricError("月目标的年份或月份无效，无法计算完成率。")
        if not isinstance(department, str) or not department.strip():
            raise MetricError("月目标缺少科室，无法计算完成率。")
        if not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise MetricError("门诊月目标存在缺失、无效或非正数，无法计算完成率。")
        key = (period, department, specialty)
        if key in targets:
            raise MetricError("同一科室、专科和月份存在重复目标，无法计算完成率。")
        targets[key] = value
    if set(actual) != set(targets):
        raise MetricError(f"实际量与目标的科室、专科或月份不完全匹配，未匹配实际组合 {len(set(actual)-set(targets))} 个、目标组合 {len(set(targets)-set(actual))} 个。")
    details = []
    grouped = {}
    for (period, department, specialty), value in actual.items():
        target = targets[(period, department, specialty)]
        details.append({"period": period, "department": department, "specialty": specialty,
                        "actual": value, "target": target, "value": value / target * 100})
        interval = period if grain == "month" else period[:4] if grain == "year" else "合计"
        group = (interval, department if by_department else None)
        bucket = grouped.setdefault(group, {"actual": 0, "target": 0, "records": 0})
        bucket["actual"] += value
        bucket["target"] += target
        bucket["records"] += 1
    rows = []
    for (period, department), item in sorted(grouped.items(), key=lambda pair: (pair[0][0], pair[0][1] or '')):
        rows.append({"period": period, "department": department, **item,
                     "value": item["actual"] / item["target"] * 100})
    total_actual = sum(item["actual"] for item in details)
    total_target = sum(item["target"] for item in details)
    if not math.isfinite(total_actual) or not math.isfinite(total_target):
        raise MetricError("门诊目标或实际量合计超出有效数值范围。")
    warnings = ["该完成率使用门诊量表的实际量，不能与 visits 记录数混用。"]
    if invalid_actual_dates or invalid_target_dates:
        warnings.append(f"所选科室范围内有 {invalid_actual_dates} 条实际量日期和 {invalid_target_dates} 条目标年月无效，无法按期间归属，统计期间可能无记录或不完整，未纳入统计。")
    if not details:
        warnings.append("所选范围没有可匹配的实际量和目标，无法计算完成率。")
    per_dept = by_department or len(departments) > 1
    coverage = _coverage(rows, ((d['period'], d['department'] if per_dept else None) for d in details),
                         periods_in_range(start_date, end_date, 'month'), grain, departments, by_department,
                         warnings, invalid_dates=invalid_actual_dates or invalid_target_dates)
    return {"metric": "performance", **METRICS['performance'], "version": METRIC_VERSION, "start": start, "end": end,
            "grain": grain, "departments": list(departments), "by_department": by_department,
            "rows": rows, "matched_details": details, **coverage,
            "total": total_actual / total_target * 100 if total_target else None,
            "actual": total_actual if details else None, "target": total_target if details else None,
            "record_count": len(details), "warnings": warnings,
            "reconciliation": {"status": "partial" if details and (invalid_actual_dates or invalid_target_dates) else "passed" if details else "not_applicable", "method": "逐月按科室和专科匹配，分别合计实际量和目标量。"}}


def scope_changed(*results):
    """比较各个统计期有记录的科室，返回覆盖变化，不推断是否漏报。"""
    return (any(result.get('scope_varies') for result in results) or
            len({tuple(names) for result in results for names in result.get('scope_members', {}).values()}) > 1)


def has_unidentified_scope(result, *periods):
    """缺少科室名称的记录不能证明两期来自相同科室。"""
    members = result.get('scope_members', {})
    return any(not isinstance(name, str) or not name.strip()
               for period in (periods or members) for name in members.get(period, ()))


def _scope_coverage(pairs, grain):
    """合计或年报也要检查各月的科室集合，避免并集掩盖期间内的变化。"""
    groups, varying = {}, set()
    for month, names in pairs:
        period = '合计' if grain == 'total' else month[:4] if grain == 'year' else month
        members = groups.setdefault(period, set(names))
        if members != names:
            varying.add(period)
            members.update(names)
    result = {'scope_members': {p: sorted(names, key=str) for p, names in groups.items()}}
    if varying:
        result['scope_varies'] = sorted(varying)
    return result


def query_metric(conn, metric, start, end, departments=(), grain="month", by_department=False, *,
                 check_scope=False):
    """在时间窗内按固定口径计算指标，日期边界均包含。"""
    if not isinstance(metric, str) or metric not in METRICS:
        raise MetricError("不支持该指标。")
    start_date, end_date = _date(start), _date(end)
    if start_date > end_date:
        raise MetricError("开始日期不能晚于结束日期。")
    if not isinstance(grain, str) or grain not in ("day", "month", "year", "total"):
        raise MetricError("不支持该时间分组。")
    if not isinstance(by_department, bool):
        raise MetricError("科室分组参数无效。")
    if isinstance(departments, (str, bytes)) or not isinstance(departments, (tuple, list)):
        raise MetricError("科室必须是列表。")
    if any(not isinstance(item, str) or not item.strip() for item in departments):
        raise MetricError("科室名称不能为空。")
    departments = tuple(dict.fromkeys(item.strip() for item in departments))
    if len(departments) > 100:
        raise MetricError("一次最多查询 100 个科室。")
    if metric in ("expenses", "profit") and (departments or by_department):
        raise MetricError("财务汇总表没有科室维度，无法按科室计算。")
    # 仅在核对全院合计时随同聚合读取覆盖集合。该集合不进入答复、报告或模型输入。
    check_scope = check_scope and not departments and not by_department and metric not in ('expenses', 'profit')
    if metric == "performance":
        try:
            result = _performance(conn, start, end, start_date, end_date, departments, grain, by_department)
            if check_scope:
                groups = {}
                for detail in result['matched_details']:
                    month = detail['period']
                    groups.setdefault(month, set()).add(detail['department'])
                result.update(_scope_coverage(groups.items(), grain))
            return result
        except sqlite3.Error as exc:
            raise MetricError(f"指标查询失败：{exc}") from exc
    coverage_grain = 'day' if grain == 'day' else 'month'
    expected_periods = periods_in_range(start_date, end_date, coverage_grain)
    meta = METRICS[metric]
    table = meta["source"]
    date_col, aggregate, extra_cols = _FIELDS[metric]
    try:
        existing = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
        required = {date_col, *extra_cols} | ({"department"} if departments or by_department else set())
        if not existing:
            raise MetricError(f"数据表 {table} 不存在。")
        if required - existing:
            raise MetricError(f"数据表 {table} 缺少计算所需字段：{', '.join(sorted(required - existing))}。")
        where = [f'date("{date_col}") BETWEEN ? AND ?', _valid_date(date_col)]
        params = [start, end]
        if departments:
            where.append('department IN (' + ','.join('?' for _ in departments) + ')')
            params.extend(departments)
        # Retain the population filter to report unclassified visit types separately.
        population_where = ' AND '.join(where)
        where.append(metric_filter(metric))
        where_sql = ' AND '.join(where)
        scope_filters = where[2:]
        undated_where = ' AND '.join([f'NOT {_valid_date(date_col)}', *scope_filters])
        invalid_dates = conn.execute(f'SELECT COUNT(*) FROM "{table}" WHERE {undated_where}', params[2:]).fetchone()[0]
        if metric in ("revenue", "expenses", "profit", "los", "drg_cost", "cmi"):
            field = {"los": "length_of_stay", "drg_cost": "total_cost", "cmi": "weight_score"}.get(metric, "amount")
            invalid_sql = f'("{field}" IS NULL OR typeof("{field}") NOT IN (\'integer\',\'real\') OR ABS("{field}") > 1e308)'
            if metric in ("los", "cmi"):
                invalid_sql = f'("{field}" IS NOT NULL AND (typeof("{field}") NOT IN (\'integer\',\'real\') OR "{field}" < 0 OR ABS("{field}") > 1e308))'
            elif metric == "drg_cost":
                invalid_sql = f'("{field}" IS NULL OR typeof("{field}") NOT IN (\'integer\',\'real\') OR "{field}" < 0 OR ABS("{field}") > 1e308)'
            invalid = conn.execute(f'SELECT COUNT(*) FROM "{table}" WHERE {where_sql} AND {invalid_sql}', params).fetchone()[0]
            if invalid:
                raise MetricError(f"{meta['label']}存在 {invalid} 条无效数值，无法可靠计算。")
        if metric == "profit":
            # Both types must be present in each period. Missing values are not zero.
            types = conn.execute(f'SELECT DISTINCT type FROM "{table}" WHERE {where_sql}', params).fetchall()
            if types and invalid_dates:
                raise MetricError("收支存在日期无效记录，无法可靠计算差额。")
            if types and {r[0] for r in types} != {"income", "expense"}:
                raise MetricError("同期收入或支出缺失，无法计算收支差额。")
            if types:
                months = conn.execute(f'SELECT substr(date("{date_col}"),1,7), COUNT(DISTINCT type) '
                                      f'FROM "{table}" WHERE {where_sql} GROUP BY 1', params).fetchall()
                if len(months) != len(periods_in_range(start_date, end_date, 'month')) or any(r[1] != 2 for r in months):
                    raise MetricError("存在月份无记录或仅有收入或支出，无法计算收支差额。")
        period_sql = {"day": f'date("{date_col}")', "month": f'substr(date("{date_col}"),1,7)',
                      "year": f'substr(date("{date_col}"),1,4)', "total": "'合计'"}[grain]
        department_sql = 'department' if by_department else 'NULL'
        group_sql = f'{period_sql}, {department_sql}' if by_department else period_sql
        suffix = ", SUM(CASE WHEN type = 'income' THEN 1 ELSE 0 END), SUM(CASE WHEN type = 'expense' THEN 1 ELSE 0 END)" if metric == "profit" else ""
        check_scope = check_scope and "department" in existing
        monthly_scope = check_scope and grain in ('year', 'total') and len(expected_periods) > 1
        if check_scope and not monthly_scope:
            suffix = ', json_group_array(DISTINCT department)'
        rows = conn.execute(f'SELECT {period_sql}, {department_sql}, {aggregate}, COUNT(*){suffix} FROM "{table}" WHERE {where_sql} GROUP BY {group_sql} ORDER BY 1, 2', params).fetchall()
        if metric == "profit" and any(not row[4] or not row[5] for row in rows):
            raise MetricError("存在仅有收入或支出的统计周期，无法计算收支差额。")
        whole = conn.execute(f'SELECT {aggregate}, COUNT(*) FROM "{table}" WHERE {where_sql}', params).fetchone()
        if any(value is not None and not math.isfinite(value) for value in [whole[0], *(row[2] for row in rows)]):
            raise MetricError("指标结果超出有效数值范围，无法可靠计算。")
        warnings = []
        if invalid_dates:
            warnings.append(f"所选科室及指标类型范围内有 {invalid_dates} 条日期无效记录，无法按期间归属，统计期间可能无记录或不完整，未纳入统计。")
        if metric in ("outpatient", "outpatient_patients"):
            excluded = conn.execute(
                f'SELECT COUNT(*) FROM "{table}" WHERE {population_where} AND '
                "(visit_type IS NULL OR visit_type NOT IN ('门诊', '普通门诊', '专家门诊', '急诊'))", params
            ).fetchone()[0]
            if excluded:
                warnings.append(f"有 {excluded} 条就诊类型未确定是否属于门诊，未计入，需核对分类口径。")
        if metric in ("patients", "outpatient_patients"):
            missing = conn.execute(f'SELECT COUNT(*) FROM "{table}" WHERE {where_sql} AND (patient_id IS NULL OR TRIM(patient_id) = \'\')', params).fetchone()[0]
            if missing:
                warnings.append(f"有 {missing} 条就诊记录缺少患者标识，未纳入去重人数。")
        if metric == "los":
            missing = conn.execute(f'SELECT COUNT(*) FROM "{table}" WHERE {where_sql} AND length_of_stay IS NULL', params).fetchone()[0]
            if missing:
                warnings.append(f"有 {missing} 条入院记录缺少住院日，未纳入平均值。")
        if metric == "cmi":
            missing = conn.execute(f'SELECT COUNT(*) FROM "{table}" WHERE {where_sql} AND weight_score IS NULL', params).fetchone()[0]
            if missing:
                warnings.append(f"有 {missing} 条 DRG 记录缺少权重，未纳入平均值。")
        if metric == "drg_cost":
            warnings.append("总成本字段单位及成本口径未确认，当前按数据源原单位汇总。")
        if metric in ("expenses", "profit"):
            warnings.append("财务汇总数据的完整性及业务口径尚需核验。")
        result_rows = [{"period": row[0], "department": row[1],
                        "value": None if metric in ("patients", "outpatient_patients") and row[2] == 0 else row[2],
                        "records": row[3]} for row in rows]
        reconciliation = {"status": "not_applicable", "method": "患者去重或平均值不能简单按分组合计。"}
        if metric not in ("patients", "outpatient_patients", "los", "cmi") and rows:
            if not math.isclose(sum(row[2] for row in rows), whole[0], rel_tol=1e-10, abs_tol=1e-8):
                raise MetricError("分组结果与总计不一致，无法可靠计算。")
            reconciliation = {"status": "passed", "method": "分组求和与整体聚合结果核对一致，仅核对计算完整性。"}
            if invalid_dates:
                reconciliation = {"status": "partial", "method": "已归属日期的分组与总计一致，日期无效记录无法归属，未纳入对账。"}
        elif not rows:
            reconciliation = {"status": "not_applicable", "method": "无记录，无法对账。"}
        if not rows:
            warnings.append("所选范围无记录，无法判断实际值是否为零。")
        split_selected = len(departments) > 1 and not by_department
        if rows and (split_selected or (grain != coverage_grain and len(expected_periods) > 1)):
            # 年和合计可能掩盖缺月。只核对覆盖，不对去重人数或均值做二次求和。
            period = period_sql if coverage_grain == 'day' else f'substr(date("{date_col}"),1,7)'
            department = 'department' if split_selected else department_sql
            usable = {'patients': "NULLIF(TRIM(patient_id), '') IS NOT NULL",
                      'outpatient_patients': "NULLIF(TRIM(patient_id), '') IS NOT NULL",
                      'los': 'length_of_stay IS NOT NULL', 'cmi': 'weight_score IS NOT NULL'}.get(metric, '1')
            observed = conn.execute(f'SELECT DISTINCT {period}, {department} FROM "{table}" '
                                    f'WHERE {where_sql} AND {usable}', params)
        else:
            observed = ((r['period'] if grain == coverage_grain else expected_periods[0], r['department'])
                        for r in result_rows if r['value'] is not None)
        coverage = _coverage(result_rows, observed, expected_periods, grain, departments,
                             by_department, warnings, invalid_dates=invalid_dates)
        if monthly_scope:
            monthly = conn.execute(f'SELECT substr(date("{date_col}"),1,7), json_group_array(DISTINCT department) '
                                   f'FROM "{table}" WHERE {where_sql} GROUP BY 1', params)
            coverage.update(_scope_coverage(((month, set(json.loads(names))) for month, names in monthly), grain))
        elif check_scope:
            coverage['scope_members'] = {row[0]: sorted(json.loads(row[4]), key=str) for row in rows}
        return {"metric": metric, **meta, "version": METRIC_VERSION, "start": start, "end": end,
                "grain": grain, "departments": list(departments), "by_department": by_department, **coverage,
                "rows": result_rows, "total": None if not whole[1] or (metric in ("patients", "outpatient_patients") and whole[0] == 0) else whole[0],
                "record_count": whole[1], "warnings": warnings, "reconciliation": reconciliation}
    except sqlite3.Error as exc:
        raise MetricError(f"指标查询失败：{exc}") from exc

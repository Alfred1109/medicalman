"""财务分析的只读数据查询，调用方负责提供同一读取快照。"""
import math

from .metrics import MetricError, _valid_date, query_metric


def revenue_composition(conn, start, end, *, evidence=None):
    """收入构成沿用收入指标的日期和金额校验。"""
    if evidence is None:
        evidence = query_metric(conn, 'revenue', start, end, grain='total')
    elif evidence.get('metric') != 'revenue' or (evidence['start'], evidence['end']) != (start, end):
        raise MetricError('收入明细不可用或日期不一致。')
    columns = {row[1] for row in conn.execute('PRAGMA table_info(revenue)')}
    if 'revenue_type' not in columns:
        return {}, [*evidence['warnings'], '收入明细缺少收入类别，无法计算收入构成。']
    rows = conn.execute(
        f"""SELECT COALESCE(NULLIF(TRIM(revenue_type), ''), '未分类'), SUM(amount)
            FROM revenue WHERE date(date) BETWEEN ? AND ? AND {_valid_date('date')}
            GROUP BY 1 ORDER BY 1""", (start, end)).fetchall()
    composition = {row[0]: row[1] for row in rows if row[1] is not None}
    if any(not math.isfinite(value) for value in composition.values()):
        raise MetricError('收入分类金额超出有效范围。')
    if evidence['total'] is not None and not math.isclose(sum(composition.values()), evidence['total'], rel_tol=1e-10, abs_tol=1e-8):
        raise MetricError('收入构成与收入明细合计不一致。')
    warnings = list(evidence['warnings'])
    if any(value < 0 for value in composition.values()):
        warnings.append('收入分类包含负值，不能作为占比饼图展示，请查看分类金额。')
    elif composition and not any(value > 0 for value in composition.values()):
        warnings.append('收入分类均为零，不能作为占比饼图展示，请查看分类金额。')
    return composition, warnings


def department_finance(conn, start, end):
    """科室汇总不与收入明细或财务汇总自动视为同口径。"""
    columns = {row[1] for row in conn.execute('PRAGMA table_info(department_revenue)')}
    empty = {'departments': [], 'income': [], 'expense': [], 'warnings': []}
    if not columns:
        return {**empty, 'warnings': ['未找到科室收入数据']}
    if not {'date', 'department', 'total_income'}.issubset(columns):
        return {**empty, 'warnings': ['科室收入字段不完整']}
    expense_columns = ('personnel_expense', 'material_expense', 'equipment_expense', 'maintenance_expense', 'other_expense')
    has_expense = set(expense_columns).issubset(columns)
    # 有任意空值或非数值的分组不求和，避免 SUM 忽略缺失或把文本当作零。
    def aggregate(fields):
        valid = ' AND '.join(f'typeof("{name}") IN (\'integer\',\'real\') AND ABS("{name}") <= 1e308' for name in fields)
        value = ' + '.join(f'"{name}"' for name in fields)
        return f'CASE WHEN MIN(CASE WHEN {valid} THEN 1 ELSE 0 END) = 1 THEN SUM({value}) ELSE NULL END'
    income = aggregate(('total_income',))
    expense = aggregate(expense_columns) if has_expense else 'NULL'
    rows = conn.execute(
        f"""SELECT department, {income}, {expense} FROM department_revenue
            WHERE date(date) BETWEEN ? AND ? AND {_valid_date('date')}
            GROUP BY department ORDER BY 2 DESC LIMIT 10""", (start, end)).fetchall()
    invalid_dates = conn.execute(f"SELECT COUNT(*) FROM department_revenue WHERE NOT {_valid_date('date')}").fetchone()[0]
    warnings = []
    if invalid_dates:
        warnings.append(f'科室收入有 {invalid_dates} 条日期无效记录，无法归属期间。')
    if any(row[1] is None or not math.isfinite(row[1]) for row in rows):
        warnings.append('部分科室收入存在缺失或无效金额，对应科室收入不可用。')
    if rows and (not has_expense or any(row[2] is None or not math.isfinite(row[2]) for row in rows)):
        warnings.append('部分科室成本数据缺失或无效，对应科室支出不可用。')
    return {'departments': [row[0] for row in rows],
            'income': [row[1] if row[1] is not None and math.isfinite(row[1]) else None for row in rows],
            'expense': [row[2] if row[2] is not None and math.isfinite(row[2]) else None for row in rows],
            'warnings': warnings}

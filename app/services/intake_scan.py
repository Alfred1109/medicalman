"""对已有业务表进行只读异常定位，不返回原始业务值。"""
import sqlite3

from .metrics import _valid_date


# 日期、金额等含义与指标查询一致。所有标识符都来自此白名单。
_SOURCES = {
    'visits': {'date': 'visit_date', 'department': 'department',
               'required': ('visit_date', 'visit_type', 'department'), 'id': 'visit_id'},
    'revenue': {'date': 'date', 'department': 'department',
                'required': ('date', 'amount', 'department'), 'id': 'revenue_id'},
    'finance_summary': {'date': 'date', 'required': ('date', 'type', 'amount')},
    'admissions': {'date': 'admission_date', 'department': 'department',
                   'required': ('admission_date', 'department')},
    'surgeries': {'date': 'surgery_date', 'department': 'department',
                  'required': ('surgery_date', 'department')},
    'drg_records': {'date': 'record_date', 'department': 'department',
                    'required': ('record_date', 'department')},
    '门诊量': {'date': '日期', 'department': '科室', 'required': ('日期', '科室', '数量')},
    '目标值': {'department': '科室', 'required': ('年', '月', '科室', '目标值')},
}
_LABELS = {
    'visit_date': '就诊日期', 'visit_type': '就诊类型', 'department': '科室',
    'date': '日期', 'amount': '金额', 'type': '收支类型', 'admission_date': '入院日期',
    'surgery_date': '手术日期', 'record_date': '病组记录日期',
    'length_of_stay': '住院日', 'total_cost': '病组总成本', 'weight_score': '病组权重',
    'visit_id': '就诊记录标识', 'revenue_id': '收入记录标识',
    '日期': '日期', '科室': '科室', '专科': '专科', '数量': '门诊实际量',
    '年': '年份', '月': '月份', '目标值': '门诊月目标',
}


def _empty(column):
    return f'(typeof("{column}") != \'text\' OR TRIM("{column}") = \'\')'


def _number_invalid(column, *, nonnegative=False, positive=False, null_ok=False):
    value = f'"{column}"'
    invalid = f"(typeof({value}) NOT IN ('integer','real') OR ABS({value}) > 1e308"
    if nonnegative:
        invalid += f' OR {value} < 0'
    if positive:
        invalid += f' OR {value} <= 0'
    invalid += ')'
    return f'({value} IS NOT NULL AND {invalid})' if null_ok else invalid


def _target_date_valid():
    year, month = 'CAST("年" AS TEXT)', 'CAST("月" AS TEXT)'
    return (f'(length({year}) = 4 AND {year} NOT GLOB \'*[^0-9]*\' '
            f'AND CAST("年" AS INTEGER) BETWEEN 1 AND 9999 '
            f'AND length({month}) > 0 AND {month} NOT GLOB \'*[^0-9]*\' '
            f'AND CAST("月" AS INTEGER) BETWEEN 1 AND 12)')


def scan_source(conn, source: str, *, offset=0, limit=40):
    """定位异常记录行。conn 由调用方提供并负责保持只读快照。"""
    if not isinstance(source, str) or source not in _SOURCES:
        raise ValueError('不支持的数据来源。')
    if (isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 10_000_000
            or isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200):
        raise ValueError('分页参数无效。')
    result = {'total': 0, 'rows': [], 'notes': [], 'checked': False}
    table = conn.execute("SELECT type, sql FROM sqlite_master WHERE name = ?", (source,)).fetchone()
    if not table:
        result['notes'].append('未找到该数据表，无法检查。')
        return result
    if table[0] != 'table' or not table[1] or 'WITHOUT ROWID' in table[1].upper() or table[1].upper().startswith('CREATE VIRTUAL TABLE'):
        result['notes'].append('该来源没有可安全定位的普通表行号，无法逐行检查。')
        return result
    columns = {row[1] for row in conn.execute(f'PRAGMA table_info("{source}")')}
    # 任一别名被真实列覆盖时改用其他 SQLite 隐藏行号别名。
    rowid = next((name for name in ('rowid', '_rowid_', 'oid')
                  if name.lower() not in {column.lower() for column in columns}), None)
    if rowid is None:
        result['notes'].append('表中的列覆盖了全部行号名称，无法安全定位记录。')
        return result
    definition = _SOURCES[source]
    missing = [name for name in definition['required'] if name not in columns]
    if missing:
        result['notes'].append('缺少字段，相关项目无法检查：' + '、'.join(_LABELS[name] for name in missing) + '。')
    rules = []
    def add(field, condition, problem):
        rules.append((field, condition, problem))
    date_field = definition.get('date')
    if date_field in columns:
        add(_LABELS[date_field], f'NOT {_valid_date(date_field)}', '日期缺失或无效。')
    department = definition.get('department')
    if department in columns:
        add('科室', _empty(department), '未标注科室，无法核对科室覆盖。')
    if source == 'visits' and 'visit_type' in columns:
        add('就诊类型', _empty('visit_type'), '未标注就诊类型，无法判断门诊分类。')
        add('就诊类型', f"""NOT {_empty('visit_type')} AND "visit_type" NOT IN ('门诊','普通门诊','专家门诊','急诊')""",
            '未识别的就诊类型，未计入门诊人次。')
    if source == 'finance_summary' and 'type' in columns:
        add('收支类型', _empty('type'), '未标注收支类型，无法计入收支差额。')
        add('收支类型', f"""NOT {_empty('type')} AND "type" NOT IN ('income','expense')""",
            '未识别的收支类型，未计入收支差额。')
    if source in ('revenue', 'finance_summary') and 'amount' in columns:
        add('金额', _number_invalid('amount'), '金额缺失或无效。')
    if source == 'admissions' and 'length_of_stay' in columns:
        add('住院日', _number_invalid('length_of_stay', nonnegative=True, null_ok=True), '住院日无效或为负。')
        add('住院日', '"length_of_stay" IS NULL', '住院日缺失，未计入平均住院日。')
    if source == 'drg_records':
        if 'total_cost' in columns:
            add('病组总成本', _number_invalid('total_cost', nonnegative=True), '病组总成本缺失、无效或为负。')
        else:
            result['notes'].append('缺少病组总成本字段，无法检查成本。')
        if 'weight_score' in columns:
            add('病组权重', _number_invalid('weight_score', nonnegative=True, null_ok=True), '病组权重无效或为负。')
            add('病组权重', '"weight_score" IS NULL', '病组权重缺失，未计入平均权重。')
        else:
            result['notes'].append('缺少病组权重字段，无法检查权重。')
    if source == '门诊量' and '数量' in columns:
        add('门诊实际量', _number_invalid('数量', nonnegative=True), '门诊实际量缺失、无效或为负。')
    if source == '目标值':
        if {'年', '月'}.issubset(columns):
            valid = _target_date_valid()
            add('年份、月份', f'NOT COALESCE({valid}, 0)', '目标年份或月份缺失或无效。')
        if '目标值' in columns:
            add('门诊月目标', _number_invalid('目标值', positive=True), '门诊月目标缺失、无效或非正数。')
        if {'年', '月', '科室', '专科'}.issubset(columns):
            # COUNT 的窗口结果只用于标记，原始科室和专科不离开数据库。
            add('年份、月份、科室、专科',
                f'COALESCE({_target_date_valid()}, 0) AND NOT {_empty("科室")} AND '
                'COUNT(*) OVER (PARTITION BY CAST("年" AS INTEGER), CAST("月" AS INTEGER), "科室", "专科") > 1',
                '同一月份、科室和专科存在重复目标候选，请核对。')
        else:
            result['notes'].append('目标组合字段不齐，无法检查重复目标。')
    identifier = definition.get('id')
    if identifier:
        if identifier in columns:
            present = f'NULLIF(TRIM(CAST("{identifier}" AS TEXT)), \'\') IS NOT NULL'
            add(_LABELS[identifier], f'NOT ({present})',
                '业务记录标识缺失，无法检查该记录是否重复。')
            add(_LABELS[identifier], f'{present} AND COUNT(*) OVER (PARTITION BY "{identifier}") > 1',
                '业务记录标识存在重复候选，请核对。')
        else:
            result['notes'].append('未提供业务记录标识，无法检查重复候选。')
    result['notes'].append('仅显示记录行号和问题，不包含字段值。重复候选需核实，不自动去重。')
    if not rules:
        return result
    flags = ', '.join(f'CASE WHEN {condition} THEN 1 ELSE 0 END AS f{index}'
                      for index, (_, condition, _) in enumerate(rules))
    flagged = ' OR '.join(f'f{index} = 1' for index in range(len(rules)))
    cte = f'WITH checked AS (SELECT "{rowid}" AS record_rowid, {flags} FROM "{source}") '
    try:
        result['total'] = conn.execute(cte + f'SELECT COUNT(*) FROM checked WHERE {flagged}').fetchone()[0]
        rows = conn.execute(cte + f'SELECT * FROM checked WHERE {flagged} ORDER BY record_rowid LIMIT ? OFFSET ?',
                            (limit, offset)).fetchall()
    except sqlite3.Error:
        return {'total': 0, 'rows': [], 'notes': ['数据源无法安全读取或定位，请核对表结构。']}
    result['checked'] = True
    for row in rows:
        fields, problems = [], []
        for index, (field, _, problem) in enumerate(rules, 1):
            if row[index]:
                if field not in fields:
                    fields.append(field)
                if problem not in problems:
                    problems.append(problem)
        result['rows'].append({'rowid': row[0], 'fields': '、'.join(fields), 'problem': ''.join(problems)})
    return result

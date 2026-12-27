"""业务接入白名单。表头、字段校验、可更正字段和最小新表结构共用一份定义。"""
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
import re

from .metrics import METRICS


@dataclass(frozen=True)
class Source:
    label: str
    metric: str
    grain: str
    fields: dict  # 目标列 -> (中文表头, 校验类型)
    native_id: str | None = None
    extra: str = ''

    @property
    def headers(self):
        return ['业务编号', *(label for label, _ in self.fields.values())]

    @property
    def editable(self):
        return {k: v for k, v in self.fields.items() if v[1] != 'identifier'}

    @property
    def guidance(self):
        return '、'.join(label for label, kind in self.fields.values() if kind == 'identifier')

    @property
    def text_headers(self):
        headers = ['业务编号', 'business_id']
        if self.native_id:
            headers.append(self.native_id)
        for name, (label, kind) in self.fields.items():
            if kind == 'identifier':
                headers.extend([name, label])
        return headers


DEPT = ('科室', 'text')
PATIENT = ('患者代号', 'identifier')
AMOUNT = ('金额', 'money')
SOURCES = {
    'revenue': Source('收入明细', 'revenue', '每行一笔收入，金额单位为元，退款用负数。', {
        'date': ('日期', 'date'), 'department': DEPT, 'revenue_type': ('收入类别', 'text'),
        'amount': AMOUNT}, 'revenue_id'),
    'finance_summary': Source('财务收支', 'profit', '每行一笔收入或支出，金额单位为元，类型填收入或支出。', {
        'date': ('日期', 'date'), 'type': ('类型', 'flow'), 'amount': AMOUNT}),
    'visits': Source('就诊记录', 'outpatient', '每行一次就诊。同一患者多次就诊须分别编号，患者代号保持一致。', {
        'visit_date': ('就诊日期', 'date'), 'department': DEPT, 'visit_type': ('就诊类型', 'text'),
        'patient_id': PATIENT}, 'visit_id', 'date TEXT NOT NULL'),
    'admissions': Source('入院记录', 'admissions', '每行一次入院，住院日填非负整数天数。', {
        'admission_date': ('入院日期', 'date'), 'department': DEPT, 'patient_id': PATIENT,
        'length_of_stay': ('住院日', 'integer')}, extra='diagnosis_group TEXT'),
    'surgeries': Source('手术记录', 'surgeries', '每行一次手术，医生和患者均使用去标识化代号。', {
        'surgery_date': ('手术日期', 'date'), 'department': DEPT, 'patient_id': PATIENT,
        'doctor_id': ('医生代号', 'identifier'), 'surgery_type': ('手术类型', 'text')}),
    'drg_records': Source('DRG 记录', 'drg_cases', '每行一条病组记录，成本使用来源原单位，权重和成本不能为负。', {
        'record_date': ('记录日期', 'date'), 'department': DEPT, 'drg_group': ('病组', 'text'),
        'total_cost': ('总成本', 'measure'), 'weight_score': ('权重', 'measure')}),
    '门诊量': Source('门诊实际量', 'performance', '按日期、科室和专科填入实际人次，与就诊明细分开核算。', {
        '日期': ('日期', 'date'), '科室': DEPT, '专科': ('专科', 'specialty'), '数量': ('数量', 'integer')}),
    '目标值': Source('门诊月目标', 'performance', '每个科室和专科每月只能有一条目标，目标值为正整数。', {
        '年': ('年', 'year'), '月': ('月', 'month'), '科室': DEPT, '专科': ('专科', 'specialty'),
        '目标值': ('目标值', 'positive')}),
}


def metric_sources(metric):
    return ('门诊量', '目标值') if metric == 'performance' else (METRICS[metric]['source'],)


def business_date(key, values):
    if key == '目标值':
        return f"{values['年']}-{values['月']}"
    return str(values[next(iter(SOURCES[key].fields))])[:10]


def field_value(value, kind):
    if not isinstance(value, str):
        raise ValueError('请按模板提供文本或数值。')
    value = value.strip()
    if not value:
        if kind == 'specialty':
            return None
        raise ValueError('不能为空。')
    if len(value) > 100 or any(not ch.isprintable() for ch in value):
        raise ValueError('请使用 100 字以内的单行内容。')
    if kind == 'date':
        try:
            if re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
                return date.fromisoformat(value).isoformat()
            if re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}(:[0-9]{2}(\.[0-9]{1,6})?)?', value):
                return datetime.fromisoformat(value).isoformat(' ')
        except ValueError:
            pass
        raise ValueError('请填写有效的 YYYY-MM-DD 日期，可含本地时分秒。')
    if kind == 'flow':
        flow = {'收入': 'income', '支出': 'expense', 'income': 'income', 'expense': 'expense'}
        if value not in flow:
            raise ValueError('请填写收入或支出。')
        return flow[value]
    if kind in ('year', 'month', 'integer', 'positive'):
        if not re.fullmatch('[0-9]{1,10}', value):
            raise ValueError('请填写非负整数。')
        n = int(value)
        if kind == 'year':
            if len(value) != 4 or not 1 <= n <= 9999:
                raise ValueError('请填写四位有效年份。')
            return value
        if kind == 'month':
            if not 1 <= n <= 12:
                raise ValueError('月份应为 1 至 12。')
            return f'{n:02d}'
        if kind == 'positive' and n <= 0:
            raise ValueError('必须大于零。')
        return n
    if kind in ('money', 'measure'):
        if not re.fullmatch(r'[+-]?[0-9]+(\.[0-9]+)?', value):
            raise ValueError('请填写数值，不含货币符号、单位或千分位。')
        number = Decimal(value)
        if kind == 'money' and number.as_tuple().exponent < -2:
            raise ValueError('金额最多保留两位小数。')
        if kind == 'measure' and number < 0:
            raise ValueError('不能为负数。')
        if abs(number) >= 10**13 or Decimal(str(float(number))) != number:
            raise ValueError('数值过大或精度超出范围。')
        return float(number)
    if value.startswith(('=', '+', '-', '@')):
        raise ValueError('请使用普通文本，不能以公式符号开头。')
    return value


def row_key(key, ident):
    return sha256((key + '\0' + ident).encode()).hexdigest()


def parse_rows(key, sheet):
    """只返回可入库行与可公开的错误位置。禁止字段缺失时按列位置猜测。"""
    source = SOURCES[key]
    if len(sheet) < 2:
        raise ValueError('至少需要一行表头和一行数据。')
    headers = [v.strip() for v in sheet[0][1]]
    columns = {'业务编号': ('业务编号', 'identifier'), **source.fields}
    aliases = {label: field for field, (label, _) in columns.items()}
    aliases.update({name: name for name in columns})
    aliases['business_id'] = '业务编号'
    if source.native_id:
        aliases[source.native_id] = '业务编号'
    names = [aliases.get(h) for h in headers]
    if None in names or len(names) != len(set(names)) or set(names) != set(columns):
        raise ValueError(f'第 {sheet[0][0]} 行表头缺失、重复或含多余字段。请使用模板，勿附带个人资料。')
    records, issues, seen = [], [], {}
    for line, cells in sheet[1:]:
        if len(cells) != len(names):
            issues.append((line, '整行', f'应有 {len(names)} 列，请核对空列或分隔符。'))
            continue
        values = {}
        for field, raw in zip(names, cells):
            label, kind = columns[field]
            try:
                values[field] = field_value(raw, kind)
            except ValueError as exc:
                issues.append((line, label, str(exc)))
        ident = values.pop('业务编号', None)
        if ident is not None:
            digest = row_key(key, ident)
            if digest in seen:
                issues.append((line, '业务编号', f'与第 {seen[digest]} 行重复，请核对原始编号。'))
            seen.setdefault(digest, line)
            if len(values) == len(source.fields):
                records.append((line, digest, ident, values))
    return records, issues

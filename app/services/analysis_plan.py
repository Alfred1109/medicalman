"""将常见的医院运营问题转换为可检查的分析计划。

解析器不执行查询。无法确定的数据范围、口径或筛选条件交由调用方询问用户。
"""

import calendar
import re
from copy import deepcopy
from datetime import date, timedelta


_METRIC_WORDS = (
    ("drg_cases", ("DRG病例数", "DRG病例量", "DRG记录数", "DRG记录量")),
    ("drg_cost", ("DRG总成本", "DRG成本总额")),
    ("cmi", ("DRG的CMI", "DRGCMI", "CMI病例组合指数", "CMI", "病例组合指数")),
    ("performance", ("门诊目标完成率", "门诊绩效完成率")),
    ("outpatient_patients", ("门诊患者人数", "门诊就诊人数", "门诊人数", "门诊患者数", "门诊患者去重", "门诊去重人数")),
    ("patients", ("患者人数", "就诊人数", "患者数", "独立患者", "患者去重")),
    ("outpatient", ("门诊人次", "门诊量", "门诊就诊量", "门诊次数", "门诊工作量")),
    ("visits", ("总就诊人次", "就诊人次", "就诊量", "总就诊量")),
    ("revenue", ("收入", "营收", "营业额")),
    ("expenses", ("支出", "费用支出")),
    ("profit", ("利润", "盈亏", "收支差额", "收支结余")),
    ("admissions", ("入院人次", "入院量", "入院人数", "入院数")),
    ("surgeries", ("手术台次", "手术量", "手术数", "手术次数")),
    ("los", ("平均住院日", "平均住院天数")),
)

_RANK_LIMIT = r"(?:前|后)(?:\d+|[一二三四五六七八九十]+)(?![\d一二三四五六七八九十天日周]|个?星期)"
_UNSUPPORTED = (
    (r"医保|自费|商保|险种|支付方式", "医保或支付方式筛选"),
    (r"性别|男性|女性|男患者|女患者|年龄|岁以上|岁以下", "患者性别或年龄筛选"),
    (r"病种|诊断|疾病|患者来源|患者去向", "病种、诊断或患者来源筛选"),
    (r"入院人数|住院人数|手术人数", "入院或手术患者去重人数"),
    (r"医生|医师|大夫|主任医师", "医生维度"),
    (r"治疗项目|诊疗项目|项目收入|药品|药耗|耗材|药占比", "治疗项目或药耗维度"),
    (r"门诊收入|住院收入|手术收入|治疗收入|检查收入|门诊费用|住院费用|手术费用|收入构成|收入结构", "收入类型或费用构成"),
    (r"急诊|病区|院区|门诊类型|就诊类型|新患者|复诊|初诊", "院区、病区或就诊类型筛选"),
    (r"折旧|床位|满意度|质量|死亡率|治愈率", "所询问的指标或维度"),
    (r"预测|预计|预估|未来|下个月|明年", "未来指标预测"),
    (r"人均|例均|中位数|众数|标准差|百分位|占比|比率|比例|增长百分比|下降百分比", "所询问的统计口径"),
    (r"不包括|不含|排除|除外|剔除|大于|小于|超过|低于|高于|不少于|不超过|[<>≤≥]", "排除或阈值筛选"),
    (_RANK_LIMIT, "指定数量的排名筛选"),
)

_CHINESE_NUMBERS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
                    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10, "十二": 12}
_SUBPERIOD = (r"[前后头第末][一二两三四五六七八九十\d]+个?(?:天|日|周|星期)|"
              r"[前后上下]半个?月|[上中下]旬|按周|每周|周末|工作日|节假日")
_RANGE = r"(?:至|到|[-–—~～])"
_LIST = r"(?:和|与|以及|及|、|，|,)"


def _number(value):
    if value.isdigit():
        return int(value)
    return _CHINESE_NUMBERS.get(value)


def _month_start(year, month):
    return date(year, month, 1)


def _month_end(year, month):
    return date(year, month, calendar.monthrange(year, month)[1])


def _shift_month(day, months):
    index = day.year * 12 + day.month - 1 + months
    year, month = divmod(index, 12)
    return date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))


def _expand_dates(text, today):
    """只展开起点与终点都有明确单位的简写，随后统一校验日期和连接词。"""
    def month_prefix(match):
        day = _shift_month(today, -1) if match[0] in ('上月', '上个月') else today
        return f"{day.year}年{day.month}月"

    text = re.sub(r"(今年|去年)(?=\d{1,2}月)", lambda m: f"{today.year - int(m[1] == '去年')}年", text)
    text = re.sub(r"(?:本月|这个月|当月|上个月|上月)(?=\d)", month_prefix, text)
    text = re.sub(rf"(?<!\d)(\d{{4}})({_RANGE}|{_LIST})(?=\d{{4}}年)", r"\1年\2", text)
    text = re.sub(rf"(\d{{4}}年)(\d{{1,2}})({_RANGE}|{_LIST})(?=\d{{1,2}}月)", r"\1\2月\3", text)
    return re.sub(rf"(?<!\d)(\d{{4}}年)(\d{{1,2}}月)(\d{{1,2}})[日号]?({_RANGE})(\d{{1,2}})[日号]",
                  r"\1\2\3日\4\2\5日", text)


def _month_interval(text, matches, values):
    if len(values) == 2:
        joiner = text[matches[0].end():matches[1].start()]
        distance = (values[1][0] - values[0][0]) * 12 + values[1][1] - values[0][1]
        if not re.fullmatch(_RANGE, joiner) and not (distance == 1 and re.fullmatch(_LIST, joiner)):
            return None, None, True, "请说明是连续月份范围还是指定的多个月份。"
    return _month_start(*values[0]), _month_end(*values[-1]), True, ""


def _dates(text, today):
    """返回 (开始, 结束, 是否指定, 错误)，区间首尾包含。"""
    try:
        # 单侧日期、模糊子周期和其他未支持的细分不能退化成整月或单日。
        if (re.search(_SUBPERIOD, text) or re.search(r"之前|以前|以往|之后|以后|以来|截至|截止", text)
                or re.search(r"(?:\d[日号]|\d{4}-\d{1,2}-\d{1,2})(?:[前后起止]|开始)|\d[年月](?:起|开始)", text)):
            return None, None, True, "请提供该周期的具体起止日期。"
        text = _expand_dates(text, today)
        relative_periods = re.findall(r"今年|去年|本月|这个月|上个月|上月|本季度|上季度|本周|上周|今天|昨天|(?:最近|近|过去)[\d一二两三四五六七八九十]+(?:个?月|天|日|年)", text)
        if len(relative_periods) > 1 and not (set(relative_periods) == {"今年", "去年"} and re.search(r"同比|对比|比较", text)):
            return None, None, True, "请明确各时间段的比较方式或提供一个连续范围。"
        if relative_periods and re.search(r"(?<!\d)\d{4}(?:年|[-/])", text):
            return None, None, True, "请明确各时间段的比较方式或提供一个连续范围。"
        # 不允许识别到年份后丢失更窄的周或半年范围。
        if re.search(r"[上下一前后]半年|本周|这周|上周", text):
            return None, None, True, "请提供该周期的具体起止日期。"
        quarters = list(re.finditer(r"(?:第)?([一二三四1-4])季度?", text))
        if quarters:
            if len(quarters) != 1 or re.search(r"(?:\d{1,2}月|\d{4}-\d)", text):
                return None, None, True, "请提供单个季度的完整年份。"
            year_match = re.search(r"(?<!\d)(\d{4})年", text)
            year = int(year_match.group(1)) if year_match else today.year if "今年" in text else today.year - 1 if "去年" in text else None
            if year is None:
                return None, None, True, "请补充季度所属的年份。"
            quarter = _number(quarters[0].group(1))
            first_month = (quarter - 1) * 3 + 1
            return _month_start(year, first_month), _month_end(year, first_month + 2), True, ""
        if "本季度" in text or "这季度" in text or "本季" in text:
            first_month = ((today.month - 1) // 3) * 3 + 1
            return _month_start(today.year, first_month), today, True, ""
        if "上季度" in text or "上个季度" in text or "上季" in text:
            first_month = ((today.month - 1) // 3) * 3 + 1
            previous_quarter = _shift_month(_month_start(today.year, first_month), -3)
            return previous_quarter, _month_end(previous_quarter.year, previous_quarter.month + 2), True, ""
        if "季度" in text:
            return None, None, True, "请说明季度和年份。"
        iso = list(re.finditer(r"(?<!\d)(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)", text))
        if iso:
            rest = re.sub(r"(?<!\d)\d{4}-\d{1,2}-\d{1,2}(?!\d)", "", text)
            if re.search(r"(?<!\d)\d{1,2}-\d{1,2}(?!\d)|\d{1,2}[月日号]|\d{4}年|\d{4}-\d{1,2}|(?:至|到|[-–—~～])\d", rest):
                return None, None, True, "请为起止日期分别提供完整年份。"
            values = [date(*map(int, item.groups())) for item in iso]
            if len(values) > 2:
                return None, None, True, "请提供一个连续的日期范围。"
            if len(values) == 2 and not re.fullmatch(_RANGE, text[iso[0].end():iso[1].start()]):
                return None, None, True, "请说明是连续日期范围还是指定的多个日期。"
            return values[0], values[-1], True, ""

        full_days = list(re.finditer(r"(?:(\d{4})年)?(\d{1,2})月(\d{1,2})[日号]", text))
        if full_days:
            if len(full_days) > 2:
                return None, None, True, "请提供一个连续的日期范围。"
            rest = re.sub(r"(?:(\d{4})年)?\d{1,2}月\d{1,2}[日号]", "", text)
            if re.search(r"\d{4}年|\d{1,2}[月日号]|\d{4}-\d{1,2}|(?:至|到|[-–—~～])\d", rest):
                return None, None, True, "请提供完整且连续的起止日期。"
            current_year = None
            values = []
            for match in full_days:
                year, month, day = match.groups()
                if year:
                    current_year = int(year)
                if current_year is None:
                    return None, None, True, "请补充日期所属的年份。"
                values.append(date(current_year, int(month), int(day)))
            if len(values) == 2 and not re.fullmatch(_RANGE, text[full_days[0].end():full_days[1].start()]):
                return None, None, True, "请说明是连续日期范围还是指定的多个日期。"
            return values[0], values[-1], True, ""

        # ISO 年月按完整自然月处理，多个离散月份不能扩成连续区间。
        iso_months = list(re.finditer(r"(?<!\d)(\d{4})-(\d{1,2})(?![-\d])", text))
        if iso_months:
            rest = re.sub(r"(?<!\d)\d{4}-\d{1,2}(?![-\d])", "", text)
            if re.search(r"\d{4}年|\d{1,2}月|\d{1,2}[日号]", rest):
                return None, None, True, "请提供完整且连续的年月范围。"
            if len(iso_months) > 2:
                return None, None, True, "请提供一个连续的月份范围。"
            values = [(int(m.group(1)), int(m.group(2))) for m in iso_months]
            return _month_interval(text, iso_months, values)

        # 支持 2026 年 10 月至 12 月，以及 2026 年 10 月和 11 月。
        months = list(re.finditer(r"(?:(\d{4})年)?(\d{1,2})月(?![\d日号])", text))
        if months:
            if re.search(r"\d{1,2}月\d|\d{1,2}[日号]", text):
                return None, None, True, "请提供完整且连续的起止日期。"
            rest = re.sub(r"(?:(?:\d{4})年)?\d{1,2}月(?![\d日号])", "", text)
            if re.search(r"\d{4}年|\d{4}-\d{1,2}", rest):
                return None, None, True, "请提供完整且连续的年月范围。"
            if len(months) > 2:
                return None, None, True, "请提供一个连续的月份范围。"
            years = [int(m.group(1)) for m in months if m.group(1)]
            if not years and "今年" not in text and "去年" not in text:
                return None, None, True, "请补充月份所属的年份。"
            current_year = years[0] if years else today.year if "今年" in text else today.year - 1
            values = []
            for match in months:
                if match.group(1):
                    current_year = int(match.group(1))
                values.append((current_year, int(match.group(2))))
            return _month_interval(text, months, values)

        years = re.findall(r"(?<!\d)(\d{4})年", text)
        if years:
            if len(years) > 2:
                return None, None, True, "请提供一个连续的年份范围。"
            if len(years) == 2 and not re.search(r"\d{4}年" + _RANGE + r"\d{4}年", text):
                return None, None, True, "请说明是连续年份范围还是指定的多个年份。"
            if re.search(r"\d{1,2}月|\d{1,2}[日号]", text):
                return None, None, True, "请提供完整且连续的起止日期。"
            return date(int(years[0]), 1, 1), date(int(years[-1]), 12, 31), True, ""

        if "今年" in text:
            return date(today.year, 1, 1), today, True, ""
        if "去年" in text:
            return date(today.year - 1, 1, 1), date(today.year - 1, 12, 31), True, ""
        if "本月" in text or "这个月" in text or "当月" in text:
            return today.replace(day=1), today, True, ""
        if "上个月" in text or "上月" in text:
            previous = _shift_month(today.replace(day=1), -1)
            return previous, _month_end(previous.year, previous.month), True, ""
        if "今天" in text or "今日" in text:
            return today, today, True, ""
        if "昨天" in text or "昨日" in text:
            yesterday = today - timedelta(days=1)
            return yesterday, yesterday, True, ""

        relative = re.search(r"(?:近|最近|过去)([\d一二两三四五六七八九十]+)(个?月|天|日|年)", text)
        if relative:
            count = _number(relative.group(1))
            if not count or count > 120:
                return None, None, True, "请提供有效且不超过 120 的时间范围。"
            unit = relative.group(2)
            if "月" in unit:
                return _shift_month(today.replace(day=1), 1 - count), today, True, ""
            if unit == "年":
                return date(today.year - count + 1, 1, 1), today, True, ""
            return today - timedelta(days=count - 1), today, True, ""

        if re.search(r"(?:\d{1,2}月|\d{4}[-/]|近(?:期|来)|最近|本周|这周|上周|季度|半年|明天|明日)", text):
            return None, None, True, "请明确具体的起止日期或年月。"
        return None, None, False, ""
    except (ValueError, OverflowError):
        return None, None, True, "日期无效，请核对起止日期。"


def _find_metrics(text):
    # 先匹配更具体的短语，防止“门诊就诊量”同时命中普通就诊量。
    hits = []
    occupied = set()
    phrases = sorted(((phrase, key) for key, words in _METRIC_WORDS for phrase in words),
                     key=lambda item: len(item[0]), reverse=True)
    for phrase, key in phrases:
        for match in re.finditer(re.escape(phrase), text, flags=re.IGNORECASE):
            positions = set(range(match.start(), match.end()))
            if not positions & occupied:
                occupied.update(positions)
                hits.append((match.start(), key))
    return list(dict.fromkeys(key for _, key in sorted(hits)))


def _direction(text, pending=None):
    """仅保留用户明确提出的升降假设，开放式问题不预设方向。"""
    if re.search(r"是否|有没有|升降|(?:不|未|没|没有)(?:下滑|下跌|下降|减少|降|上涨|上升|增|涨)", text):
        return None
    down = bool(re.search(r"下滑|下降|减少|降低|下跌", text))
    up = bool(re.search(r"上涨|上升|增加|增长|提高", text))
    if not down and not up:
        return pending
    return None if down == up else 'down' if down else 'up'


def _is_followup(text, date_specified, explicit_metrics, selected):
    """只对明确的追问或纯粹补充日期保留上一轮条件。"""
    if re.search(r"^(?:刚才|上次|上一|前面|上述|继续|仅看|只看|仅查|只查|仅核对|只核对|改为|改成|换成|调整为|再看|再查|接着|同样|同期)", text):
        return True
    if not date_specified and re.match(r"^(?:不要|不用|无需|不必|不再|不|禁止|不得|别)", text):
        return True
    if re.fullmatch(r"(?:请)?(?:只|仅)(?:进行)?(?:核对|检查|复核)(?:一下|数据)?[呢吗呀啊？?。！!]*", text):
        return True
    if re.fullmatch(r"(?:那|再|请)?(?:再|继续)?(?:深入)?(?:调查|分析|追查|查证|查一查|查下|查一下)(?:一下|下|看看|原因)?[呢吗呀啊？?。！!]*", text):
        return True
    if re.fullmatch(r"(?:那)?(?:(?:为什么|为何)(?:会)?(?:下降|降低|增长|上涨|上升|下跌|减少|增加|下滑)?(?:了)?|原因|同比|环比|按科室看|按月看|按日看)[呢吗呀啊？?。！!]*", text):
        return True
    if selected and re.fullmatch(r"(?:那|改看|换看)?(?:" + "|".join(re.escape(s) for s in selected) + r")[呢吗呀啊？?。！!]*", text):
        return True
    if re.fullmatch(r"全院(?:的)?[呢吗呀啊？?。！!]+", text):
        return True
    if explicit_metrics and not date_specified and re.search(r"[呢吗？?]$", text):
        remainder = text
        for _, phrases in _METRIC_WORDS:
            for phrase in sorted(phrases, key=len, reverse=True):
                remainder = re.sub(re.escape(phrase), "", remainder, flags=re.IGNORECASE)
        if re.fullmatch(r"(?:同比|环比)?[呢吗呀啊？?。！!]+", remainder):
            return True
    if text.startswith("那") and (selected or explicit_metrics or date_specified or re.search(r"同比|环比|按月|排名|趋势", text)):
        return True
    if date_specified and not explicit_metrics and not selected:
        remainder = re.sub(r"\d{4}-\d{1,2}(?:-\d{1,2})?|\d{4}年|\d{1,2}月(?:\d{1,2}[日号]?)?|\d{1,2}[日号]|"
                           r"(?:近|最近|过去)[\d一二两三四五六七八九十]+(?:个?月|天|日|年)|"
                           r"(?:第)?[一二三四1-4]季度?|今年|去年|本月|这个月|当月|上个月|上月|"
                           r"本季度|这季度|本季|上季度|上个季度|上季|今天|今日|昨天|昨日|"
                           r"至|到|[-–—~～]|和|与|及|、|的|数据|呢|吗|？|\?|。|!|！", "", text)
        return not remainder
    return False


def _find_departments(text, departments):
    available = sorted({name.strip() for name in departments if isinstance(name, str) and name.strip()},
                       key=len, reverse=True)
    found, occupied = [], set()
    for name in available:
        for match in re.finditer(re.escape(name), text):
            positions = set(range(match.start(), match.end()))
            if not positions & occupied:
                found.append((match.start(), name))
                occupied.update(positions)
    # 名称必须出现在已授权目录中。无法识别的科室名称必须澄清。
    unknown = False
    for match in re.finditer(r"[\u4e00-\u9fff]{1,12}科(?!室)", text):
        if match.end() - 1 not in occupied:
            unknown = True
    for match in re.finditer(
        r"(?:只看|对比|比较|分析|看看|统计|查询|查看|换成|改成|以及|和|与|及|、)"
        r"([\u4e00-\u9fff]{1,12}?科)(?=和|与|及|、|的|在|近|今年|去年|本月|上月|[0-9]|$)", text
    ):
        if match.group(1) not in available:
            unknown = True
    # 时间放在科室之前时不能将“神经外科”误认为已知的“外科”。
    for match in re.finditer(
        r"(?:年\d{1,2}月|\d{4}-\d{1,2}(?:-\d{1,2})?|本月|上月|上个月|今年|去年)"
        r"(?:的|全院|医院|为什么|为何|调查|分析)*([\u4e00-\u9fff]{1,12}?科)(?=的|收入|营收|门诊|患者|就诊|手术|和|与|、|$)", text
    ):
        candidate = re.sub(r"^(?:" + _SUBPERIOD + r")(?:的)?", "", match.group(1))
        if candidate not in available:
            unknown = True
    return list(dict.fromkeys(name for _, name in sorted(found))), unknown


def make_plan(query, today, previous=None, departments=()):
    """解析问题和追问。返回的所有对象均可 JSON 序列化。

    近 N 个月包含本月截至 today，年度及单独指定的月份采用完整自然区间。
    明确时间条件或科室条件时覆盖历史条件，其余条件可从上一计划继承。
    """
    if not isinstance(today, date):
        raise TypeError("today 必须是 datetime.date")
    if not isinstance(query, str) or not query.strip():
        raise ValueError("问题不能为空")
    text = re.sub(r"\s+", "", query.strip())
    previous = deepcopy(previous) if isinstance(previous, dict) else {}
    available = tuple(departments or ())
    metrics = _find_metrics(text)
    selected, unknown_department = _find_departments(text, available)
    # 先识别否定范围，避免“不要查门诊量”让门诊量进入主查询。
    # 只在本分句识别限制，不把后面明确提出的需求误判为否定。
    excluded = re.findall(
        r"(?:不需要|不要|不用|不想|无需|不必|不再|禁止|不得|(?<!分)别|不(?=查|看|分析|统计|核对|比较|调查|涉及|关联|按|分|拆|细分))"
        r"([^，,。；;！？?!]*)", text)
    negated_department = (any(name in clause for clause in excluded for name in selected)
                          or bool(re.search(r"科(?:以外|之外|除外|外(?!科))", text))
                          or any(re.search(r"(?:除了?|排除|剔除|不包括|不含|不算|非)" + re.escape(name)
                                           + r"|" + re.escape(name) + r"(?:以外|之外|除外)", text)
                                 for name in selected))
    negated_metric = any(_find_metrics(clause) for clause in excluded)
    if negated_metric:
        metrics = []
    if negated_department:
        selected = []
    explicit_metrics = list(metrics)
    start, end, date_specified, date_error = _dates(text, today)
    followup = _is_followup(text, date_specified, explicit_metrics, selected)
    no_investigation = r'(?:不需要|不要|不用|不再|不必|无需|不)(?:再)?(?:调查|分析|追查|解释|归因|看原因|查原因)(?:原因)?'
    denies_investigation = bool(re.search(no_investigation, text))
    # 补日期时，用户常重复同一个指标并明确指定全院或科室。
    # 仍应完成等待日期的原问题，保留原先的调查意图和升降假设。
    # 对不同指标不做此继承，避免把旧问题的方向带入新问题。
    if (previous.get('clarification', '').startswith('请说明分析的起止日期')
            and date_specified and not date_error and explicit_metrics
            and set(explicit_metrics) == set(previous.get('metrics', []))
            and not denies_investigation):
        followup = True
    if previous.get("clarification") and explicit_metrics and not date_specified:
        remainder = text
        for _, phrases in _METRIC_WORDS:
            for phrase in sorted(phrases, key=len, reverse=True):
                remainder = re.sub(re.escape(phrase), "", remainder, flags=re.IGNORECASE)
        if not re.sub(r"(?:的|是|看|呢|吗|？|\?|。|！|!|和|与|、)", "", remainder):
            followup = True
    if previous.get("clarification") and selected and not date_specified:
        remainder = text
        for name in selected:
            remainder = remainder.replace(name, "")
        if not re.sub(r"(?:的|是|看|呢|吗|？|\?|。|！|!|和|与|、)", "", remainder):
            followup = True
    if not followup:
        previous = {}
    # 同一限制用于必答项目、固定流程和模型可选动作。追问继续遵守原范围。
    only = re.findall(r"(?:只|仅)(?:限)?(?:查询|查看|查|看|核对|分析|统计|调查|复核|检查)?([^，,。；;！？?!]*)", text)
    only_hospital = any(clause.startswith("全院") for clause in only)
    allow_breakdown = previous.get('allow_breakdown', True) and not (
        only_hospital or negated_department or any("科室" in clause or "分科" in clause for clause in excluded))
    allow_related = previous.get('allow_related', True) and not (
        negated_metric or any(re.search(r"指标|数据|关联|补查|其他|其它|其余|别的", clause) for clause in excluded)
        or any(not clause or _find_metrics(clause) or re.search(r"指标|数据", clause) for clause in only))
    unsupported = [label for pattern, label in _UNSUPPORTED if re.search(pattern, text)]
    remaining = text
    for key, phrases in _METRIC_WORDS:
        if key in ("drg_cases", "drg_cost", "cmi", "performance"):
            for phrase in sorted(phrases, key=len, reverse=True):
                remaining = re.sub(re.escape(phrase), "", remaining, flags=re.IGNORECASE)
    if re.search(r"DRG|成本|绩效|完成率", remaining, re.IGNORECASE):
        unsupported.append("所询问的 DRG、成本或绩效口径")
    compare_yoy = bool(re.search(r"同比|去年同期|今年.*去年|去年.*今年", text))
    compare_mom = bool(re.search(r"环比|上月同期", text))
    if "增长率" in text and not (compare_yoy or compare_mom):
        unsupported.append("增长率的比较周期，请指定同比或环比")
    if re.search(r"住院", text) and not re.search(r"平均住院(?:日|天数)", text):
        unsupported.append("住院统计口径，请明确入院人次或平均住院日")
    clarification = ""

    if negated_metric:
        clarification = "请重新说明需要查询的指标，当前问题包含被排除的指标。"
    elif negated_department:
        clarification = "暂不支持以排除科室指定范围，请直接说明需要查询的科室。"
    elif unsupported:
        clarification = "暂不支持" + "、".join(dict.fromkeys(unsupported)) + "，请调整分析范围。"
    elif unknown_department:
        clarification = "未找到或无权访问所提科室，请确认科室名称。"
    elif date_error:
        clarification = date_error
    elif previous.get("clarification", "").startswith("暂不支持以排除科室"):
        if not selected and "全院" not in text:
            clarification = previous["clarification"]
    elif previous.get("clarification", "").startswith("暂不支持"):
        clarification = previous["clarification"]
    elif previous.get("clarification", "").startswith("未找到或无权访问") and not selected:
        clarification = previous["clarification"]

    if not metrics and not negated_metric:
        metrics = [item for item in previous.get("metrics", []) if item in dict(_METRIC_WORDS)]
    if not metrics and not clarification:
        clarification = "请说明要分析的指标，例如门诊人次、收入或手术台次。"

    if not date_specified:
        try:
            start = date.fromisoformat(previous["start"])
            end = date.fromisoformat(previous["end"])
        except (KeyError, ValueError, TypeError):
            if not clarification:
                clarification = "请说明分析的起止日期，例如近三个月。"
    if start and end and start > end and not clarification:
        clarification = "开始日期晚于结束日期，请重新确认时间范围。"
    if "performance" in metrics and start and end and not clarification:
        if start.day != 1 or end.day != calendar.monthrange(end.year, end.month)[1]:
            clarification = "门诊目标完成率按完整自然月计算，请选择完整月份。"

    if not selected and not unknown_department and not negated_department:
        if re.search(r"全院|全部科室|所有科室", text):
            selected = []
        else:
            previous_departments = previous.get("departments", [])
            selected = [item for item in previous_departments if item in available]
            if len(selected) != len(previous_departments) and not clarification:
                clarification = "上一轮的科室已不可用或无权访问，请重新选择科室。"

    if compare_yoy and compare_mom and not clarification:
        clarification = "请分别选择同比或环比，便于核对比较周期。"
    comparison = "yoy" if compare_yoy else "mom" if compare_mom else None
    pending = bool(previous.get("clarification"))
    if not comparison and (not date_specified or pending):
        comparison = previous.get("comparison") if previous.get("comparison") in ("yoy", "mom") else None

    if re.search(r"按天|按日|每天|每日|日趋势", text):
        grain = "day"
    elif re.search(r"按年|每年|年度趋势", text):
        grain = "year"
    elif re.search(r"按月|每月|各月|月度|趋势|走势|变化", text):
        grain = "month"
    elif (re.search(r"\d{1,2}月?" + _LIST + r"(?:\d{4}年)?\d{1,2}月", text)
          or re.search(r"\d{4}-\d{1,2}" + _LIST + r"\d{4}-\d{1,2}", text)):
        grain = "month"
    elif previous and (pending or not date_specified):
        grain = previous.get("grain") if previous.get("grain") in ("day", "month", "year", "total") else "total"
    else:
        grain = "total"

    if comparison == 'mom' and grain == 'total' and start and end and (start.year, start.month) != (end.year, end.month):
        grain = 'month'
    ranking = bool(re.search(r"排名|排行|最高|最低|" + _RANK_LIMIT, text))
    if pending and previous.get('ranking'):
        ranking = True
    by_department = bool(re.search(r"各科室|每个科室|按科室|分科室|科室对比|科室排名", text)) or len(selected) > 1 or ranking
    if previous and not selected and not ranking and not re.search(r"全院|全部科室|所有科室|各科室|每个科室|按科室|分科室|科室对比", text) and not _find_metrics(text):
        by_department = bool(previous.get("by_department"))
    if not allow_breakdown:
        by_department = False
        ranking = False
        if (len(selected) > 1 or (selected and only_hospital)) and not clarification:
            clarification = "所选多个科室与不拆分科室的要求冲突，请明确范围。"
    investigation_text = re.sub(no_investigation, '', text)
    investigate = bool(re.search(r"为什么|为何|原因|驱动|归因|解释|影响因素|深入(?:分析|调查|追查|研究)|再分析一下|追查|查证|调查", investigation_text))
    prior_direction = None
    if pending and previous.get('investigate') and not denies_investigation:
        investigate = True
        if not previous.get('metrics') or previous['metrics'] == metrics:
            prior_direction = previous.get('direction')
    return {
        "metrics": metrics,
        "start": start.isoformat() if start else None,
        "end": end.isoformat() if end else None,
        "grain": grain,
        "departments": selected,
        "by_department": by_department,
        "comparison": comparison,
        "investigate": investigate,
        "direction": _direction(text, prior_direction),
        "allow_breakdown": allow_breakdown,
        "allow_related": allow_related,
        "ranking": ranking,
        "clarification": clarification,
    }

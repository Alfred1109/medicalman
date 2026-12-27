"""医院运营仪表盘。数据由统一指标服务计算，缺失和失败不使用模拟值。"""
from datetime import date, datetime, timedelta
import random
import sqlite3
import traceback

from flask import Blueprint, current_app, jsonify, make_response, request
from app import csrf
from app.routes.auth_routes import api_login_required
from app.services.metrics import METRICS, MetricError, _valid_date, query_metric
from app.services.finance_data import revenue_composition
from app.services.safe_query import analysis_connection as get_db_connection
from app.utils.error_handler import api_error_handler
from app.services.analysis_report import render_report

dashboard_api_bp = Blueprint('dashboard_api', __name__)


def dashboard_dates(date_range, start_date=None, end_date=None):
    """页面标签使用自然周、自然月、自然季度和自然年。"""
    today = date.today()
    if date_range == 'custom':
        try:
            start, end = date.fromisoformat(start_date or ''), date.fromisoformat(end_date or '')
        except (TypeError, ValueError):
            raise ValueError('请选择有效的开始和结束日期')
    elif date_range == 'today':
        start = end = today
    elif date_range == 'yesterday':
        start = end = today - timedelta(days=1)
    elif date_range == 'week':
        start, end = today - timedelta(days=today.weekday()), today
    elif date_range == 'month':
        start, end = today.replace(day=1), today
    elif date_range == 'quarter':
        start, end = today.replace(month=((today.month - 1) // 3) * 3 + 1, day=1), today
    elif date_range == 'year':
        start, end = today.replace(month=1, day=1), today
    else:
        raise ValueError('不支持的时间范围')
    if start > end:
        raise ValueError('开始日期不能晚于结束日期')
    return start.isoformat(), end.isoformat()


def _rows(conn, sql, params):
    """只使用内部固定 SQL，业务筛选通过参数传递。"""
    return conn.execute(sql, params).fetchall()


def get_dashboard_data(start_date=None, end_date=None, date_range='week'):
    if not start_date or not end_date:
        start_date, end_date = dashboard_dates(date_range, start_date, end_date)
    else:
        start_date, end_date = dashboard_dates('custom', start_date, end_date)

    warnings = ['演示环境，以下数据不可作为业务记录。'] if current_app.config.get('DEMO_MODE') else []
    with get_db_connection() as conn:
        def metric(key, grain='total', by_department=False):
            try:
                result = query_metric(conn, key, start_date, end_date,
                                      grain=grain, by_department=by_department)
                label = METRICS[key]['label'] + ('分科' if by_department else '日趋势' if grain == 'day' else '')
                if not by_department or result['rows']:
                    warnings.extend(f'{label} · {note}' for note in result['warnings'])
                return result
            except (MetricError, sqlite3.Error) as exc:
                current_app.logger.warning('仪表盘指标 %s 暂不可用: %s', key, exc)
                warnings.append(f'{METRICS[key]["label"]}暂不可用，请核对数据表及口径。')
                return {'total': None, 'rows': []}

        visits = metric('outpatient')
        admissions = metric('admissions')
        revenue = metric('revenue')
        surgeries = metric('surgeries')
        los = metric('los')
        trend = metric('outpatient', grain='day')
        by_dept = {key: metric(key, by_department=True) for key in ('outpatient', 'admissions', 'surgeries')}
        dept_values = {}
        for key, data in by_dept.items():
            dept_values[key] = {row['department']: row['value'] for row in data['rows']
                                if row.get('department') is not None}
        depts = sorted(set().union(*(set(values) for values in dept_values.values())))

        try:
            revenue_rows, revenue_warnings = revenue_composition(conn, start_date, end_date, evidence=revenue)
            composition = [{'name': name, 'value': value} for name, value in revenue_rows.items()]
            warnings.extend(f'收入 · {note}' for note in revenue_warnings)
        except (sqlite3.Error, MetricError):
            composition = []
            warnings.append('收入构成暂不可用，请核对数据表及口径。')

        try:
            diagnosis_rows = _rows(conn, f'''SELECT diagnosis_group, COUNT(*) FROM admissions
                WHERE date(admission_date) BETWEEN ? AND ? AND {_valid_date('admission_date')} GROUP BY diagnosis_group
                ORDER BY COUNT(*) DESC''', (start_date, end_date))
            diagnosis = [{'name': row[0] or '未分类', 'value': row[1]} for row in diagnosis_rows]
        except sqlite3.Error:
            diagnosis = []
            warnings.append('入院诊断分布暂不可用，请核对数据表及口径。')

        try:
            alert_rows = _rows(conn, '''SELECT alert_time, alert_type, description, status, id
                FROM alerts ORDER BY alert_time DESC LIMIT ?''', (5,))
            alerts = [{'time': row[0], 'type': row[1], 'description': row[2],
                       'status': row[3], 'id': row[4]} for row in alert_rows]
        except sqlite3.Error:
            alerts = None
            warnings.append('警报数据暂不可用。')

    def display(result, unit=''):
        value = result.get('total')
        if value is None:
            return '暂无数据'
        return f'{value:,.2f}{unit}' if unit == '元' else f'{value:,}{unit}'

    # Keep the raw metrics for report exports and compatibility with existing callers.
    metrics = {'门诊量': display(visits, '人次'), '入院量': display(admissions, '人次'),
               '收入': display(revenue, '元'), '手术记录': display(surgeries, '条'),
               '平均住院日（按入院日期）': display(los, '天')}
    stats = {
        'outpatient': {'value': metrics['门诊量']},
        'inpatient': {'value': metrics['入院量']},
        'revenue': {'value': metrics['收入']},
        'bedUsage': {'value': '暂无数据'},
        'averageLos': {'value': metrics['平均住院日（按入院日期）']},
    }
    # Insert a null at each observed gap so that an unobserved day is never drawn
    # as a zero or connected across as if the series were complete.
    trend_points = []
    previous = None
    for row in trend['rows']:
        current = date.fromisoformat(row['period'])
        if previous is not None and (current - previous).days > 1:
            trend_points.append({'period': (previous + timedelta(days=1)).isoformat(), 'value': None})
        trend_points.append(row)
        previous = current
    chart_data = {
        'outpatientTrend': {'xAxis': {'data': [row['period'] for row in trend_points]},
            'series': [{'name': '门诊量', 'type': 'line',
                        'data': [row['value'] for row in trend_points]}]},
        'revenueComposition': {'data': composition},
        'departmentWorkload': {'yAxis': {'data': depts}, 'series': [
            {'name': name, 'type': 'bar', 'data': [dept_values[key].get(dept) for dept in depts]}
            for key, name in (('outpatient', '门诊量'), ('admissions', '入院量'), ('surgeries', '手术记录'))]},
        'inpatientDistribution': {'legend': [row['name'] for row in diagnosis], 'data': diagnosis},
    }
    return {'metrics': metrics, 'stats': stats, 'charts': chart_data, 'alerts': alerts,
            'warnings': list(dict.fromkeys(warnings + ['床位使用率缺少开放床日数据，暂不能计算。'])),
            'date_range': {'start': start_date, 'end': end_date, 'type': date_range}}


def get_core_metrics(start_date, end_date):
    return get_dashboard_data(start_date, end_date, 'custom')['metrics']


def format_dashboard_data(dashboard_data):
    return {key: dashboard_data[key] for key in ('stats', 'charts', 'alerts', 'warnings')}


@dashboard_api_bp.route('/metrics', methods=['GET', 'POST'])
@api_login_required
@api_error_handler
def get_dashboard_metrics():
    data = request.get_json(silent=True) or {} if request.method == 'POST' else request.args
    date_range = data.get('date_range', 'week')
    start, end = dashboard_dates(date_range, data.get('start_date'), data.get('end_date'))
    result = get_dashboard_data(start, end, date_range)
    return jsonify({'success': True, 'data': format_dashboard_data(result), 'date_range': result['date_range']})


@dashboard_api_bp.route('/metrics_get', methods=['GET'])
@api_login_required
@api_error_handler
def get_dashboard_metrics_get():
    return get_dashboard_metrics()


@dashboard_api_bp.route('/export_report', methods=['GET'])
@api_login_required
@api_error_handler
def export_dashboard_report():
    report_format = request.args.get('format', 'pdf')
    if report_format not in {'pdf', 'html'}:
        return jsonify({'success': False, 'error': '仅支持 PDF 和 HTML 格式'}), 400
    date_range = request.args.get('date_range', 'week')
    start, end = dashboard_dates(date_range, request.args.get('start_date'), request.args.get('end_date'))
    data = get_dashboard_data(start, end, date_range)
    charts = data['charts']
    trend = charts['outpatientTrend']
    periods = trend['xAxis']['data']
    values = trend['series'][0]['data']
    work = charts['departmentWorkload']
    work_rows = [[name, *[series['data'][i] for series in work['series']]]
                 for i, name in enumerate(work['yAxis']['data'])]
    alerts = data['alerts']
    run = {
        'query': f'仪表盘指标与图表，统计范围 {start} 至 {end}',
        'answer': '所选时间范围内的指标和原始分组数据如下，具体口径及缺失情况请见下方说明。',
        'status': 'completed' if any(v != '暂无数据' for v in data['metrics'].values()) else 'no_data',
        'warnings': data['warnings'],
        'citations': [METRICS[key]['definition'] for key in ('outpatient', 'admissions', 'revenue', 'surgeries', 'los')],
        'tables': [
            {'title': '核心指标', 'headers': ['指标', '数值'], 'rows': list(data['metrics'].items())},
            {'title': '收入构成', 'headers': ['收入类别', '金额（元）'],
             'rows': [[row['name'], row['value']] for row in charts['revenueComposition']['data']]},
            {'title': '科室工作量', 'headers': ['科室'] + [series['name'] for series in work['series']], 'rows': work_rows},
            {'title': '入院诊断分布', 'headers': ['诊断组', '入院量（人次）'],
             'rows': [[row['name'], row['value']] for row in charts['inpatientDistribution']['data']]},
            {'title': '警报', 'headers': ['时间', '类型', '描述', '状态'],
             'rows': ([[row['time'], row['type'], row['description'], row['status']] for row in alerts]
                      if alerts is not None else [['暂不可用', None, None, None]])},
        ],
        'charts': [{'title': '门诊量趋势', 'unit': '人次',
                    'points': [{'period': period, 'department': None, 'value': value}
                               for period, value in zip(periods, values)]}],
    }
    document, mime, filename = render_report([run], format_type=report_format)
    response = make_response(document)
    response.headers['Content-Type'] = mime
    response.headers['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


def initialize_demo_data(force=False):
    """仅允许明确启用演示模式，禁止覆盖已有表。"""
    if current_app.config.get('DEMO_MODE', False) is not True:
        raise RuntimeError('未启用演示模式')
    if force:
        raise ValueError('演示数据禁止强制重建已有表')
    try:
        from app.utils.database import get_db_connection as demo_connection
        print("初始化仪表盘演示数据...")
        
        with demo_connection() as conn:
            cursor = conn.cursor()
            
            # 创建必要的表
            tables = {
                'visits': '''
                    CREATE TABLE IF NOT EXISTS visits (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        date TEXT NOT NULL,
                        visit_date TEXT NOT NULL,
                        visit_type TEXT NOT NULL,
                        department TEXT NOT NULL,
                        patient_id TEXT,
                        doctor_id TEXT,
                        visit_reason TEXT,
                        diagnosis TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                ''',
                'admissions': '''
                    CREATE TABLE IF NOT EXISTS admissions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        patient_id TEXT NOT NULL,
                        admission_date TEXT NOT NULL,
                        discharge_date TEXT,
                        length_of_stay INTEGER,
                        department TEXT NOT NULL,
                        diagnosis_group TEXT,
                        doctor_id TEXT,
                        status TEXT DEFAULT 'active',
                        notes TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                ''',
                'revenue': '''
                    CREATE TABLE IF NOT EXISTS revenue (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        date TEXT NOT NULL,
                        revenue_type TEXT NOT NULL,
                        amount REAL NOT NULL,
                        department TEXT,
                        description TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                ''',
                'surgeries': '''
                    CREATE TABLE IF NOT EXISTS surgeries (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        surgery_date TEXT NOT NULL,
                        patient_id TEXT NOT NULL,
                        doctor_id TEXT NOT NULL,
                        department TEXT NOT NULL,
                        surgery_type TEXT NOT NULL,
                        duration INTEGER,
                        status TEXT DEFAULT 'completed',
                        complications TEXT,
                        notes TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                ''',
                'alerts': '''
                    CREATE TABLE IF NOT EXISTS alerts (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        alert_time TEXT NOT NULL,
                        alert_type TEXT NOT NULL,
                        description TEXT NOT NULL,
                        status TEXT DEFAULT 'new',
                        related_entity TEXT,
                        related_id INTEGER,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                '''
            }
            
            for table_name, schema in tables.items():
                # 仅创建缺失的演示表，绝不删除现有表。
                # 创建表
                cursor.execute(schema)
            
            # 检查是否需要生成数据（如果表为空或强制重建）
            for table_name in tables.keys():
                cursor.execute(f"SELECT COUNT(*) FROM {table_name}")
                count = cursor.fetchone()[0]
                
                if count == 0:
                    print(f"生成{table_name}演示数据...")
                    # 生成日期范围（过去3个月的数据）
                    current_date = datetime.now()
                    start_date = datetime(current_date.year, 1, 1).strftime('%Y-%m-%d')  # 当年1月1日开始
                    end_date = current_date.strftime('%Y-%m-%d')
                    
                    # 根据表名生成不同的数据
                    if table_name == 'visits':
                        generate_visit_data(cursor, start_date, end_date)
                    elif table_name == 'admissions':
                        generate_admission_data(cursor, start_date, end_date)
                    elif table_name == 'revenue':
                        generate_revenue_data(cursor, start_date, end_date)
                    elif table_name == 'surgeries':
                        generate_surgery_data(cursor, start_date, end_date)
                    elif table_name == 'alerts':
                        generate_alert_data(cursor)
                    
                    print(f"{table_name}演示数据生成完成")
                else:
                    print(f"{table_name}表已有{count}条记录，跳过生成")
        
        print("仪表盘演示数据初始化完成！")
        return True
    
    except Exception as e:
        print(f"初始化仪表盘演示数据出错: {str(e)}")
        traceback.print_exc()
        return False

def _require_demo_mode():
    if current_app.config.get('DEMO_MODE', False) is not True:
        raise RuntimeError('未启用演示模式')


def generate_visit_data(cursor, start_date, end_date):
    """生成门诊就诊数据"""
    _require_demo_mode()
    departments = ['内科', '外科', '妇产科', '儿科', '骨科', '眼科', '耳鼻喉科', '神经科', '口腔科', '皮肤科']
    visit_types = ['普通门诊', '专家门诊', '急诊', '复诊', '转诊']
    
    # 将日期字符串转换为datetime对象
    start = datetime.strptime(start_date, '%Y-%m-%d')
    end = datetime.strptime(end_date, '%Y-%m-%d')
    days = (end - start).days + 1
    
    # 为每个科室每天生成数据
    for dept in departments:
        # 每个科室的基准日均就诊量，随机生成，范围20-100
        base_daily_visits = random.randint(20, 100)
        
        for i in range(days):
            # 当前日期
            current_date = (start + timedelta(days=i)).strftime('%Y-%m-%d')
            
            # 根据星期几调整就诊量（周末减少）
            weekday = (start + timedelta(days=i)).weekday()
            multiplier = 0.7 if weekday >= 5 else 1.0  # 周末减少30%
            
            # 添加随机波动 (±20%)
            daily_fluctuation = random.uniform(0.8, 1.2)
            
            # 计算当天就诊量
            daily_visits = int(base_daily_visits * multiplier * daily_fluctuation)
            
            # 为每次就诊生成记录
            for _ in range(daily_visits):
                # 随机选择就诊类型
                visit_type = random.choice(visit_types)
                
                # 随机生成患者ID和医生ID
                patient_id = f'P{random.randint(10000, 99999)}'
                doctor_id = f'D{random.randint(100, 999)}'
                
                # 插入数据
                cursor.execute(
                    'INSERT INTO visits (date, visit_date, visit_type, department, patient_id, doctor_id) VALUES (?, ?, ?, ?, ?, ?)',
                    (current_date, current_date, visit_type, dept, patient_id, doctor_id)
                )

def generate_admission_data(cursor, start_date, end_date):
    """生成住院数据"""
    _require_demo_mode()
    departments = ['内科', '外科', '妇产科', '儿科', '骨科', '神经科']
    diagnosis_groups = ['心血管疾病', '呼吸系统疾病', '消化系统疾病', '神经系统疾病', '骨科疾病', 
                        '内分泌疾病', '感染性疾病', '肿瘤', '妇产科疾病', '儿科疾病']
    
    # 将日期字符串转换为datetime对象
    start = datetime.strptime(start_date, '%Y-%m-%d')
    end = datetime.strptime(end_date, '%Y-%m-%d')
    days = (end - start).days + 1
    
    # 为每个科室每天生成数据
    for dept in departments:
        # 每个科室的基准日均住院量，随机生成，范围2-10
        base_daily_admissions = random.randint(2, 10)
        
        for i in range(days):
            # 当前日期
            admission_date = (start + timedelta(days=i)).strftime('%Y-%m-%d')
            
            # 添加随机波动 (±30%)
            daily_fluctuation = random.uniform(0.7, 1.3)
            
            # 计算当天住院量
            daily_admissions = int(base_daily_admissions * daily_fluctuation)
            
            # 为每次住院生成记录
            for _ in range(daily_admissions):
                # 随机生成患者ID和医生ID
                patient_id = f'P{random.randint(10000, 99999)}'
                doctor_id = f'D{random.randint(100, 999)}'
                
                # 随机选择诊断组
                diagnosis_group = random.choice(diagnosis_groups)
                
                # 随机住院天数（1-30天）
                length_of_stay = random.randint(1, 30)
                
                # 计算出院日期（如果已出院）
                admission_date_obj = datetime.strptime(admission_date, '%Y-%m-%d')
                discharge_date_obj = admission_date_obj + timedelta(days=length_of_stay)
                
                # 如果出院日期在当前日期之前，则已出院，否则仍在住院
                if discharge_date_obj <= end:
                    discharge_date = discharge_date_obj.strftime('%Y-%m-%d')
                    status = 'discharged'
                else:
                    discharge_date = None
                    status = 'active'
                    # 调整住院天数为当前已住天数
                    length_of_stay = (end - admission_date_obj).days
                
                # 插入数据
                cursor.execute(
                    'INSERT INTO admissions (patient_id, admission_date, discharge_date, length_of_stay, department, diagnosis_group, doctor_id, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                    (patient_id, admission_date, discharge_date, length_of_stay, dept, diagnosis_group, doctor_id, status)
                )

def generate_revenue_data(cursor, start_date, end_date):
    """生成收入数据"""
    _require_demo_mode()
    departments = ['内科', '外科', '妇产科', '儿科', '骨科', '眼科', '耳鼻喉科', '神经科', '口腔科', '皮肤科']
    revenue_types = ['门诊', '住院', '药房', '检查', '手术', '其他']
    
    # 将日期字符串转换为datetime对象
    start = datetime.strptime(start_date, '%Y-%m-%d')
    end = datetime.strptime(end_date, '%Y-%m-%d')
    days = (end - start).days + 1
    
    # 每个科室的基准日收入（元）
    department_base_daily_revenues = {
        '内科': random.randint(20000, 50000),
        '外科': random.randint(30000, 70000),
        '妇产科': random.randint(25000, 60000),
        '儿科': random.randint(15000, 40000),
        '骨科': random.randint(30000, 65000),
        '眼科': random.randint(20000, 45000),
        '耳鼻喉科': random.randint(15000, 35000),
        '神经科': random.randint(25000, 55000),
        '口腔科': random.randint(18000, 40000),
        '皮肤科': random.randint(12000, 30000)
    }
    
    # 每种收入类型的比例
    revenue_type_proportions = {
        '门诊': 0.25,
        '住院': 0.35,
        '药房': 0.15,
        '检查': 0.12,
        '手术': 0.10,
        '其他': 0.03
    }
    
    # 为每个科室每天生成数据
    for dept in departments:
        base_daily_revenue = department_base_daily_revenues[dept]
        
        for i in range(days):
            # 当前日期
            revenue_date = (start + timedelta(days=i)).strftime('%Y-%m-%d')
            
            # 根据星期几调整收入（周末减少）
            weekday = (start + timedelta(days=i)).weekday()
            multiplier = 0.8 if weekday >= 5 else 1.0  # 周末减少20%
            
            # 添加随机波动 (±20%)
            daily_fluctuation = random.uniform(0.8, 1.2)
            
            # 计算当天总收入
            daily_total_revenue = base_daily_revenue * multiplier * daily_fluctuation
            
            # 为每种收入类型生成记录
            for revenue_type, proportion in revenue_type_proportions.items():
                # 计算该类型的收入
                type_revenue = daily_total_revenue * proportion
                
                # 添加随机波动 (±10%)
                type_revenue *= random.uniform(0.9, 1.1)
                
                # 描述
                description = f"{dept}{revenue_type}收入"
                
                # 插入数据
                cursor.execute(
                    'INSERT INTO revenue (date, revenue_type, amount, department, description) VALUES (?, ?, ?, ?, ?)',
                    (revenue_date, revenue_type, round(type_revenue, 2), dept, description)
                )

def generate_surgery_data(cursor, start_date, end_date):
    """生成手术数据"""
    _require_demo_mode()
    departments = ['外科', '骨科', '神经科', '妇产科', '眼科', '耳鼻喉科', '口腔科']
    surgery_types = ['普通外科手术', '骨科手术', '心脏手术', '神经外科手术', '眼科手术', 
                    '耳鼻喉科手术', '妇产科手术', '泌尿外科手术', '整形外科手术', '微创手术']
    complications = [None, None, None, None, '出血', '感染', '过敏反应', '麻醉并发症', '心律失常', '伤口裂开']
    statuses = ['scheduled', 'in_progress', 'completed', 'cancelled']
    
    # 将日期字符串转换为datetime对象
    start = datetime.strptime(start_date, '%Y-%m-%d')
    end = datetime.strptime(end_date, '%Y-%m-%d')
    days = (end - start).days + 1
    
    # 为每个科室每天生成数据
    for dept in departments:
        # 每个科室的基准日均手术量，随机生成，范围1-8
        base_daily_surgeries = random.randint(1, 8)
        
        for i in range(days):
            # 当前日期
            surgery_date = (start + timedelta(days=i)).strftime('%Y-%m-%d')
            
            # 根据星期几调整手术量（周末减少）
            weekday = (start + timedelta(days=i)).weekday()
            multiplier = 0.5 if weekday >= 5 else 1.0  # 周末减少50%
            
            # 添加随机波动 (±30%)
            daily_fluctuation = random.uniform(0.7, 1.3)
            
            # 计算当天手术量
            daily_surgeries = int(base_daily_surgeries * multiplier * daily_fluctuation)
            
            # 为每台手术生成记录
            for _ in range(daily_surgeries):
                # 随机生成患者ID和医生ID
                patient_id = f'P{random.randint(10000, 99999)}'
                doctor_id = f'D{random.randint(100, 999)}'
                
                # 随机选择手术类型
                surgery_type = random.choice(surgery_types)
                
                # 随机手术时长（30分钟到5小时）
                duration = random.randint(30, 300)
                
                # 随机状态
                status = random.choice(statuses)
                
                # 随机并发症
                complication = random.choice(complications)
                
                # 随机备注
                notes = f'患者{patient_id}的{surgery_type}' if random.random() < 0.3 else None
                
                # 插入数据
                cursor.execute(
                    'INSERT INTO surgeries (surgery_date, patient_id, doctor_id, department, surgery_type, duration, status, complications, notes) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (surgery_date, patient_id, doctor_id, dept, surgery_type, duration, status, complication, notes)
                )

def generate_alert_data(cursor):
    """生成警报数据"""
    _require_demo_mode()
    alert_types = ['critical', 'warning', 'info']
    alert_statuses = ['new', 'processing', 'resolved', 'ignored']
    alert_descriptions = [
        'ICU床位使用率超过95%',
        '心内科门诊量异常增加',
        '系统维护通知',
        '药品库存不足警告',
        '设备维护提醒',
        '人员配置警告',
        '门诊等待时间过长',
        '收入异常波动',
        '患者满意度降低',
        '急诊科负荷过高'
    ]
    
    # 获取当前日期
    current_date = datetime.now()
    
    # 生成50个警报
    for i in range(50):
        # 随机日期（过去7天内）
        days_ago = random.randint(0, 7)
        hours_ago = random.randint(0, 23)
        minutes_ago = random.randint(0, 59)
        alert_time = (current_date - timedelta(days=days_ago, hours=hours_ago, minutes=minutes_ago)).strftime('%Y-%m-%d %H:%M:%S')
        
        # 随机警报类型和状态
        alert_type = random.choice(alert_types)
        status = random.choice(alert_statuses)
        
        # 随机描述
        description = random.choice(alert_descriptions)
        
        # 随机关联实体
        related_entity = random.choice(['department', 'patient', 'system', None])
        related_id = random.randint(1, 100) if related_entity else None
        
        # 插入数据
        cursor.execute(
            'INSERT INTO alerts (alert_time, alert_type, description, status, related_entity, related_id) VALUES (?, ?, ?, ?, ?, ?)',
            (alert_time, alert_type, description, status, related_entity, related_id)
        )

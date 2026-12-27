"""
数据分析路由模块
提供数据分析和可视化API
"""
from contextlib import nullcontext
from flask import Blueprint, request, jsonify, render_template, current_app, Response, make_response, send_file
import json
import pandas as pd
import traceback
import time
import numpy as np
from datetime import date, datetime, timedelta
from dateutil.relativedelta import relativedelta
import math
import logging
import io
import os
import sqlite3
import tempfile
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from flask_login import current_user
from werkzeug.utils import secure_filename
from werkzeug.exceptions import BadRequest, InternalServerError

from app.utils.data_analysis import DataAnalyzer, DataVisualizer, generate_plotly_chart_for_sql
from app.routes.auth_routes import login_required, api_login_required
from app.services.safe_query import analysis_connection as get_db_connection
from app.services.safe_query import read_query
from app.services.metrics import (MetricError, _date, _valid_date, complete_value, metric_catalog,
                                  periods_in_range, query_metric, require_closed_months)
from app.services.finance_data import revenue_composition, department_finance
from app.services.metric_quality import inspect_metric
from app.services.analysis_agent import today
from app.services.intake_schema import SOURCES, metric_sources
from app.services.intake import latest
from app.services.analysis_experts import amount, comparable_months, scope_warning
from app.services.topic_summary import topic_page
# 导入API错误处理装饰器
from app.utils.error_handler import api_error_handler, ApiError, ErrorCode
from app.utils.utils import date_range_to_dates


# 所有分析接口使用统一登录校验和应用的 CSRF 保护。
analytics_bp = Blueprint('analytics', __name__, url_prefix='/analytics')

@analytics_bp.route('/')
@login_required
def analytics_home():
    """数据分析首页"""
    return render_template('analytics/index.html')

@analytics_bp.route('/profile-report', methods=['POST'])
@api_login_required
def generate_profile_report():
    """生成数据概览报告"""
    try:
        data = request.get_json()
        
        if not data:
            return jsonify({'error': '请求数据为空'}), 400
            
        query = data.get('query')
        title = data.get('title', '数据分析报告')
        minimal = data.get('minimal', False)
        
        if not query:
            return jsonify({'error': '查询语句为空'}), 400
            
        df = pd.DataFrame(read_query(query))
        if df.empty:
            return jsonify({'success': False, 'error': '查询结果为空'}), 404
        report_html = DataAnalyzer.generate_profile_report(df, title=title, minimal=minimal)
        
        return jsonify({
            'success': True,
            'report_html': report_html
        })
    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': f'生成报告出错: {str(e)}'}), 500

@analytics_bp.route('/chart', methods=['POST'])
@api_login_required
def generate_chart():
    """生成图表"""
    try:
        data = request.get_json()
        
        if not data:
            return jsonify({'error': '请求数据为空'}), 400
            
        query = data.get('query')
        chart_type = data.get('chart_type', 'line')
        x = data.get('x')
        y = data.get('y')
        title = data.get('title')
        color = data.get('color')
        additional_params = data.get('params', {})
        
        if not query:
            return jsonify({'error': '查询语句为空'}), 400
            
        # 生成图表
        chart_json = generate_plotly_chart_for_sql(
            query=query,
            chart_type=chart_type,
            x=x,
            y=y,
            title=title,
            color=color,
            **additional_params
        )
        
        if not chart_json:
            return jsonify({'error': '生成图表失败'}), 500
            
        return jsonify({
            'success': True,
            'chart_data': json.loads(chart_json)
        })
    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': f'生成图表出错: {str(e)}'}), 500

@analytics_bp.route('/pivot-table', methods=['POST'])
@api_login_required
def create_pivot_table():
    """创建数据透视表"""
    try:
        data = request.get_json()
        
        if not data:
            return jsonify({'error': '请求数据为空'}), 400
            
        query = data.get('query')
        index = data.get('index')
        columns = data.get('columns')
        values = data.get('values')
        aggfunc = data.get('aggfunc', 'mean')
        
        if not query or not index or not values:
            return jsonify({'error': '参数不完整'}), 400
            
        # 执行查询
        df = pd.DataFrame(read_query(query))
        
        if df.empty:
            return jsonify({'error': '查询结果为空'}), 400
            
        # 创建透视表
        pivot_df = DataAnalyzer.create_pivot_table(
            df=df,
            index=index,
            columns=columns,
            values=values,
            aggfunc=aggfunc
        )
        
        # 转换为JSON
        pivot_data = pivot_df.reset_index().to_dict(orient='records')
        columns = pivot_df.reset_index().columns.tolist()
        
        return jsonify({
            'success': True,
            'pivot_data': pivot_data,
            'columns': columns
        })
    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': f'创建数据透视表出错: {str(e)}'}), 500

@analytics_bp.route('/correlation', methods=['POST'])
@api_login_required
def generate_correlation():
    """生成相关性矩阵"""
    try:
        data = request.get_json()
        
        if not data:
            return jsonify({'error': '请求数据为空'}), 400
            
        query = data.get('query')
        method = data.get('method', 'pearson')
        
        if not query:
            return jsonify({'error': '查询语句为空'}), 400
            
        # 执行查询
        df = pd.DataFrame(read_query(query))
        
        if df.empty:
            return jsonify({'error': '查询结果为空'}), 400
            
        # 计算相关性
        fig = DataAnalyzer.create_correlation_heatmap(df, method=method)
        
        if fig is None:
            return jsonify({'error': '生成相关性热图失败'}), 500
            
        return jsonify({
            'success': True,
            'correlation_data': json.loads(fig.to_json())
        })
    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': f'生成相关性矩阵出错: {str(e)}'}), 500

@analytics_bp.route('/dashboard', methods=['POST'])
@api_login_required
def generate_dashboard():
    """生成仪表板"""
    try:
        data = request.get_json()
        
        if not data:
            return jsonify({'error': '请求数据为空'}), 400
            
        query = data.get('query')
        title = data.get('title', '数据分析仪表板')
        
        if not query:
            return jsonify({'error': '查询语句为空'}), 400
            
        # 执行查询
        df = pd.DataFrame(read_query(query))
        
        if df.empty:
            return jsonify({'error': '查询结果为空'}), 400
            
        # 生成仪表板
        fig = DataVisualizer.create_dashboard(df, title=title)
        
        if fig is None:
            return jsonify({'error': '生成仪表板失败'}), 500
            
        return jsonify({
            'success': True,
            'dashboard_data': json.loads(fig.to_json())
        })
    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': f'生成仪表板出错: {str(e)}'}), 500

@analytics_bp.route('/analytics')
@login_required
def analytics_index():
    return render_template('analysis/analytics-dashboard.html')

@analytics_bp.get('/metrics')
@login_required
def metric_center():
    """单项、只读、按需核查。打开目录不扫描业务表。"""
    catalog = metric_catalog()
    current = today()
    first = current.replace(day=1)
    form = request.args
    key = form.get('metric', 'outpatient')
    start = form.get('start_date', (first - relativedelta(months=3)).isoformat())
    end = form.get('end_date', (first - timedelta(days=1)).isoformat())
    error, result, status = None, None, 200
    updates = {}
    if key not in catalog:
        key, error, status = 'outpatient', '未找到该指标。请从目录重新选择，已停止核查。', 400
    elif form.get('inspect') == '1':
        try:
            if _date(start) > _date(end):
                raise MetricError('开始日期不能晚于结束日期，请修改后重新核查。')
            if _date(end) > current:
                raise MetricError('结束日期不能晚于今天，请调整核查范围。')
            with get_db_connection() as conn:
                result = inspect_metric(conn, key, start, end, current.isoformat())
                updates = {source: latest(conn, source) for source in metric_sources(key)}
        except MetricError as exc:
            error, status = str(exc), 400
        except (OSError, sqlite3.Error):
            error, status = '暂时无法读取业务数据。请核对来源后重新核查。', 503
    response = make_response(render_template(
        'analysis/metric-center.html', catalog=catalog, selected=key, metric=catalog[key],
        sources={s: SOURCES[s] for s in metric_sources(key)}, updates=updates,
        start=start, end=end, current=current.isoformat(), result=result, error=error, amount=amount,
    ), status)
    response.cache_control.no_store = True
    return response


@analytics_bp.route('/outpatient')
@login_required
def outpatient_analysis():
    return render_template('analysis/outpatient-analysis.html')

@analytics_bp.route('/api/outpatient/trends', methods=['POST'])
@api_login_required
def get_outpatient_trends():
    """获取门诊量趋势分析"""
    try:
        data = request.get_json(silent=True) or {}
        if data.get('specialty'):
            return jsonify({'success': False, 'error': '当前就诊记录未提供可核验的专科维度'}), 400
        department = data.get('department')
        group = data.get('group_by')
        if group not in (None, '', '科室'):
            return jsonify({'success': False, 'error': '目前只支持按科室分组'}), 400
        with get_db_connection() as conn:
            result = query_metric(conn, 'outpatient', data.get('start_date'), data.get('end_date'),
                                  departments=[department] if department else (), grain='month',
                                  by_department=group == '科室', check_scope=True)
        rows = result['rows']
        if not rows:
            return jsonify({'success': False, 'error': '所选范围没有门诊记录', 'warnings': result['warnings']}), 404
        df = pd.DataFrame([{'日期': item['period'] + '-01', '数量': item['value'], '科室': item['department']} for item in rows])
        window = (result['start'], result['end'])
        as_of = today().isoformat()
        # 分组查询的全院小计也必须检查科室覆盖，单个科室仍可比较其相邻完整月份。
        aggregate = result
        if group and not department:
            members = {}
            for row in rows:
                members.setdefault(row['period'], []).append(row['department'])
            aggregate = dict(result, by_department=False, scope_members=members)
        invalid_months = {r['period'] for r in rows if not complete_value(r)}

        def comparable(previous, current):
            return (current < as_of[:7] and previous not in invalid_months and current not in invalid_months
                    and comparable_months(previous, current, window))

        def comparable_overall(previous, current):
            if (not comparable(previous, current) or
                    date.fromisoformat(previous + '-01') + relativedelta(months=1) != date.fromisoformat(current + '-01')):
                return False
            warning = scope_warning(aggregate, previous, current)
            if warning:
                result['warnings'].append(f'{previous} 至 {current} 不计算全院环比。{warning}')
            return not warning

        analysis_result = DataAnalyzer.analyze_outpatient_trends(
            df, '日期', '数量', '科室' if group == '科室' else None,
            comparable=comparable_overall, group_comparable=comparable, last_month=window[1][:7])
        result.pop('scope_members', None)
        if (window[1] >= as_of or window[0][-2:] != '01'
                or not pd.Timestamp(window[1]).is_month_end):
            result['warnings'].append('选取范围包含未结束或不足整月的期间，起止日期不可比时不计算环比。')
        periods = periods_in_range(date.fromisoformat(window[0]), date.fromisoformat(window[1]), 'month')
        indexed = {row['年月']: row for row in analysis_result['月度数据']}
        analysis_result['月度数据'] = [indexed.get(p, {'年月': p, '数量': None, '增长率': None}) for p in periods]
        fig = DataVisualizer.create_outpatient_trend_chart(
            df, x='日期', y='数量', color='科室' if group == '科室' else None,
            title='门诊量趋势分析', periods=periods)
        return jsonify({'success': True, 'analysis': analysis_result, 'chart_data': json.loads(fig.to_json()) if fig else None, 'evidence': result})
    except MetricError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400
    except Exception:
        current_app.logger.exception('门诊趋势分析失败')
        return jsonify({'success': False, 'error': '门诊趋势分析失败'}), 500

@analytics_bp.route('/api/outpatient/completion-rate', methods=['POST'])
@api_login_required
def get_completion_rate():
    """获取目标完成率分析"""
    try:
        data = request.get_json(silent=True) or {}
        year, month = int(data.get('year', 0)), int(data.get('month', 0))
        if not 1000 <= year <= 9999 or not 1 <= month <= 12:
            return jsonify({'success': False, 'error': '请提供有效年份和月份，以核对目标口径'}), 400
        group = data.get('group_by')
        if group not in (None, '', '科室', '专科'):
            return jsonify({'success': False, 'error': '不支持该分组'}), 400
        import calendar
        start = f'{year:04d}-{month:02d}-01'
        end = f'{year:04d}-{month:02d}-{calendar.monthrange(year, month)[1]:02d}'
        require_closed_months(start, end, today())
        with get_db_connection() as conn:
            evidence = query_metric(conn, 'performance', start, end, grain='month')
        df = pd.DataFrame([{'科室': row['department'], '专科': row['specialty'],
                            '实际量': row['actual'], '目标值': row['target']}
                           for row in evidence['matched_details']])
        if df.empty:
            return jsonify({'success': False, 'error': '该月没有可匹配的目标和实际数据'}), 404
        analysis_result = DataAnalyzer.analyze_completion_rate(df, '实际量', '目标值', '完成率', group or None)
        if 'error' in analysis_result:
            return jsonify({'success': False, 'error': analysis_result['error']}), 422
        # 同一科室有多个专科时，按分母加权汇总后再画一个柱，避免叠加百分比。
        dimension = group or '科室'
        bars = df.groupby(dimension, as_index=False, dropna=False)[['实际量', '目标值']].sum()
        fig = DataVisualizer.create_completion_rate_chart(bars, x=dimension, y='完成率',
                     target_column='目标值', actual_column='实际量', title='目标完成率分析')
        return jsonify({'success': True, 'analysis': analysis_result, 'chart_data': json.loads(fig.to_json()) if fig else None, 'evidence': evidence})
    except MetricError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 409
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': '请输入有效年份和月份'}), 400
    except Exception:
        current_app.logger.exception('目标完成率分析失败')
        return jsonify({'success': False, 'error': '目标数据不可用，请核对数据来源'}), 500

@analytics_bp.route('/api/outpatient/department-comparison', methods=['POST'])
@api_login_required
def get_department_comparison():
    """获取科室对比分析"""
    try:
        data = request.get_json(silent=True) or {}
        with get_db_connection() as conn:
            result = query_metric(conn, 'outpatient', data.get('start_date'), data.get('end_date'), grain='total', by_department=True)
        if not result['rows']:
            return jsonify({'success': False, 'error': '所选范围没有门诊记录', 'warnings': result['warnings']}), 404
        summary, partial = [], []
        for row in result['rows']:
            name = row['department']
            identified = isinstance(name, str) and name.strip()
            target = summary if complete_value(row) and identified else partial
            target.append({'科室': name if identified else '未标注', '数量': row['value']})
        if partial:
            result['warnings'].append('月份覆盖不完整或科室未标注的记录单列，不参与排序。')
        summary.sort(key=lambda item: item['数量'], reverse=True)
        fig = DataVisualizer.create_department_comparison_chart(pd.DataFrame(summary)) if summary else None
        return jsonify({'success': True, 'summary_data': summary, 'partial_data': partial,
                        'chart_data': json.loads(fig.to_json()) if fig else None, 'evidence': result})
    except MetricError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400
    except Exception:
        current_app.logger.exception('科室对比分析失败')
        return jsonify({'success': False, 'error': '科室对比分析失败'}), 500

@analytics_bp.route('/api/test-langchain', methods=['POST'])
@api_login_required
def test_langchain():
    from app.routes.ai_chat_routes import process_query
    return process_query()


@analytics_bp.route('/test/langchain')
@login_required
def test_langchain_page():
    return render_template('test/langchain.html')

# 多维度分析相关路由 (整合自analysis_routes.py)
@analytics_bp.route('/analysis')
@login_required
def analysis():
    return render_template('analysis/index.html')

@analytics_bp.route('/analysis/department')
@login_required
def department_analysis():
    """科室分析页面"""
    return render_template('analysis/department-analysis.html')

@analytics_bp.route('/analysis/doctor')
@login_required
def doctor_performance():
    """医生绩效页面"""
    return topic_page('doctor', 'analysis/doctor-performance.html')

@analytics_bp.route('/analysis/patient')
@login_required
def patient_analysis():
    """患者分析页面"""
    return topic_page('patient', 'analysis/patient-analysis.html')

@analytics_bp.route('/analysis/financial')
@login_required
def financial_analysis():
    """财务分析页面"""
    return render_template('analysis/financial-analysis.html')

@analytics_bp.route('/analysis/drg')
@login_required
def drg_analysis():
    """DRG分析页面"""
    return topic_page('drg', 'analysis/drg-analysis.html')

# 科室分析API路由
@analytics_bp.route('/api/department/workload', methods=['POST'])
@api_login_required
def get_department_workload():
    """获取科室工作量数据"""
    try:
        data = request.get_json() or {}
        start_date = data.get('start_date')
        end_date = data.get('end_date')
        departments = data.get('departments', [])  # 可选择特定科室
        
        current_app.logger.info(f"请求科室工作量数据 - 开始: {start_date}, 结束: {end_date}, 科室: {departments}")
        
        # 构建查询
        query = """
        SELECT date, department, outpatient_count, inpatient_count, 
               surgery_count, emergency_count, consultation_count, total_count
        FROM department_workload
        WHERE date(date) BETWEEN ? AND ? AND """ + _valid_date('date') + """
        """
        
        params = [start_date, end_date]
        
        # 如果指定了科室，添加科室过滤条件
        if departments:
            placeholders = ','.join(['?'] * len(departments))
            query += f" AND department IN ({placeholders})"
            params.extend(departments)
            
        query += " ORDER BY date, department"

        current_app.logger.info(f"执行SQL查询: {query} 参数: {params}")
        
        # 执行查询
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query, params)
            rows = cursor.fetchall()
            
        # 格式化数据
        result = []
        for row in rows:
            result.append({
                'date': row[0],
                'department': row[1],
                'outpatient_count': row[2],
                'inpatient_count': row[3],
                'surgery_count': row[4],
                'emergency_count': row[5],
                'consultation_count': row[6],
                'total_count': row[7]
            })
            
        current_app.logger.info(f"科室工作量数据查询成功，返回 {len(result)} 条记录")
        return jsonify({'success': True, 'data': result})
    
    except Exception as e:
        current_app.logger.error(f"获取科室工作量数据时出错: {str(e)}")
        traceback.print_exc()
        return jsonify({'success': False, 'message': f'获取科室工作量数据时出错: {str(e)}'}), 500

@analytics_bp.route('/api/department/efficiency', methods=['POST'])
@api_login_required
def get_department_efficiency():
    """获取科室效率数据"""
    try:
        data = request.get_json() or {}
        start_date = data.get('start_date')
        end_date = data.get('end_date')
        departments = data.get('departments', [])  # 可选择特定科室
        
        # 构建查询
        query = """
        SELECT date, department, avg_treatment_time, avg_waiting_time, 
               bed_turnover_rate, bed_occupancy_rate, avg_los, readmission_rate
        FROM department_efficiency
        WHERE date(date) BETWEEN ? AND ? AND """ + _valid_date('date') + """
        """
        
        params = [start_date, end_date]
        
        # 如果指定了科室，添加科室过滤条件
        if departments:
            placeholders = ','.join(['?'] * len(departments))
            query += f" AND department IN ({placeholders})"
            params.extend(departments)
            
        query += " ORDER BY date, department"
        
        # 执行查询
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query, params)
            rows = cursor.fetchall()
            
        # 格式化数据
        result = []
        for row in rows:
            result.append({
                'date': row[0],
                'department': row[1],
                'avg_treatment_time': row[2],
                'avg_waiting_time': row[3],
                'bed_turnover_rate': row[4],
                'bed_occupancy_rate': row[5],
                'avg_los': row[6],
                'readmission_rate': row[7]
            })
            
        return jsonify({'success': True, 'data': result})
    
    except Exception as e:
        current_app.logger.error(f"获取科室效率数据时出错: {str(e)}")
        traceback.print_exc()
        return jsonify({'success': False, 'message': f'获取科室效率数据时出错: {str(e)}'}), 500

@analytics_bp.route('/api/department/resources', methods=['POST'])
@api_login_required
def get_department_resources():
    """获取科室资源数据"""
    try:
        data = request.get_json() or {}
        date = data.get('date')  # 特定日期（如 '2025Q1'）
        departments = data.get('departments', [])  # 可选择特定科室
        
        # 构建查询
        query = """
        SELECT date, department, doctor_count, nurse_count, 
               bed_count, equipment_count, room_count, space_square_meters
        FROM department_resources
        """
        
        params = []
        conditions = []
        
        # 添加日期过滤
        if date:
            conditions.append("date = ?")
            params.append(date)
        
        # 添加科室过滤
        if departments:
            placeholders = ','.join(['?'] * len(departments))
            conditions.append(f"department IN ({placeholders})")
            params.extend(departments)
        
        # 组合条件
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
            
        query += " ORDER BY date, department"
        
        # 执行查询
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query, params)
            rows = cursor.fetchall()
            
        # 格式化数据
        result = []
        for row in rows:
            result.append({
                'date': row[0],
                'department': row[1],
                'doctor_count': row[2],
                'nurse_count': row[3],
                'bed_count': row[4],
                'equipment_count': row[5],
                'room_count': row[6],
                'space_square_meters': row[7]
            })
            
        return jsonify({'success': True, 'data': result})
    
    except Exception as e:
        current_app.logger.error(f"获取科室资源数据时出错: {str(e)}")
        traceback.print_exc()
        return jsonify({'success': False, 'message': f'获取科室资源数据时出错: {str(e)}'}), 500

@analytics_bp.route('/api/department/revenue', methods=['POST'])
@api_login_required
def get_department_revenue():
    """获取科室收入数据"""
    try:
        data = request.get_json() or {}
        start_date = data.get('start_date')
        end_date = data.get('end_date')
        departments = data.get('departments', [])  # 可选择特定科室
        
        # 构建查询
        query = """
        SELECT date, department, outpatient_income, inpatient_income, 
               drug_income, material_income, examination_income, 
               surgery_income, other_income, total_income
        FROM department_revenue
        WHERE date(date) BETWEEN ? AND ? AND """ + _valid_date('date') + """
        """
        
        params = [start_date, end_date]
        
        # 如果指定了科室，添加科室过滤条件
        if departments:
            placeholders = ','.join(['?'] * len(departments))
            query += f" AND department IN ({placeholders})"
            params.extend(departments)
            
        query += " ORDER BY date, department"
        
        # 执行查询
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query, params)
            rows = cursor.fetchall()
            
        # 格式化数据
        result = []
        for row in rows:
            result.append({
                'date': row[0],
                'department': row[1],
                'outpatient_income': row[2],
                'inpatient_income': row[3],
                'drug_income': row[4],
                'material_income': row[5],
                'examination_income': row[6],
                'surgery_income': row[7],
                'other_income': row[8],
                'total_income': row[9]
            })
            
        return jsonify({'success': True, 'data': result})
    
    except Exception as e:
        current_app.logger.error(f"获取科室收入数据时出错: {str(e)}")
        traceback.print_exc()
        return jsonify({'success': False, 'message': f'获取科室收入数据时出错: {str(e)}'}), 500

@analytics_bp.route('/api/department/list', methods=['GET'])
@api_login_required
def get_department_list():
    """获取科室列表"""
    try:
        # 构建查询
        query = """
        SELECT DISTINCT department
        FROM department_workload
        ORDER BY department
        """
        
        # 执行查询
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query)
            rows = cursor.fetchall()
            
        # 格式化数据
        departments = [row[0] for row in rows]
            
        return jsonify({'success': True, 'data': departments})
    
    except Exception as e:
        current_app.logger.error(f"获取科室列表时出错: {str(e)}")
        traceback.print_exc()
        return jsonify({'success': False, 'message': f'获取科室列表时出错: {str(e)}'}), 500

# 财务分析API路由
@analytics_bp.route('/api/finance/summary', methods=['POST'])
@api_login_required
@api_error_handler
def get_finance_summary():
    """获取财务汇总数据"""
    return _finance_section('summary')


@analytics_bp.route('/api/finance/composition', methods=['POST'])
@api_login_required
@api_error_handler
def get_finance_composition():
    """获取收入构成数据"""
    return _finance_section('composition')


def _finance_section(section):
    """保留旧接口的数据结构，附带与完整财务分析相同的来源与限制。"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data.get('start_date') or not data.get('end_date'):
        return jsonify(success=False, error='必须提供开始和结束日期'), 400
    start, end = data['start_date'], data['end_date']
    try:
        _validate_finance_dates(start, end)
    except ValueError as exc:
        return jsonify(success=False, error=str(exc)), 400
    summary = section == 'summary'
    source = 'finance_summary' if summary else 'revenue.revenue_type'
    label = '财务汇总' if summary else '收入分类'
    try:
        with get_db_connection() as conn:
            if summary:
                result = get_financial_summary_data(start, end, conn)
                _, warnings = _finance_totals(start, end, result, conn)
            elif not conn.execute('PRAGMA table_info(revenue)').fetchone():
                result, warnings = {}, ['收入明细数据表不存在。']
            else:
                result, warnings = revenue_composition(conn, start, end)
    except (ValueError, sqlite3.Error, OSError):
        return jsonify(success=False, error=f'{label}数据不可用，请核对来源、字段与金额。'), 422
    meta = dict(start_date=start, end_date=end, source=source, warnings=warnings)
    if not result:
        return jsonify(success=False, error=f'所选时间范围没有{label}数据', meta=meta), 404
    return jsonify(success=True, data=result, meta=meta)


def _finance_dates():
    """Resolve both endpoints' date range, rejecting partial and invalid input."""
    start, end = request.args.get('start_date'), request.args.get('end_date')
    if bool(start) != bool(end):
        raise ValueError('请同时提供开始日期和结束日期')
    if not start:
        date_range = request.args.get('date_range', 'month')
        if date_range not in {'today', 'yesterday', 'week', 'month', 'quarter', 'year'}:
            raise ValueError('不支持该日期范围')
        start, end = date_range_to_dates(date_range)
    _validate_finance_dates(start, end)
    return start, end


def _validate_finance_dates(start, end):
    try:
        if _date(start) > _date(end):
            raise ValueError
    except ValueError:
        raise ValueError('日期无效或开始日期晚于结束日期') from None


def _finance_totals(start, end, summary, conn=None):
    """Difference is available only when monthly profit data is comparable."""
    totals = {'income': None, 'expense': None, 'balance': None, 'balance_rate': None}
    for field in ('income', 'expense'):
        values = [row['amount'] for row in summary if row['type'] == field]
        if values and all(math.isfinite(v) for v in values) and math.isfinite(sum(values)):
            totals[field] = sum(values)
    try:
        with (nullcontext(conn) if conn is not None else get_db_connection()) as conn:
            evidence = query_metric(conn, 'profit', start, end, grain='month')
        warnings = list(evidence['warnings'])
        start_month = datetime.strptime(start, '%Y-%m-%d').year * 12 + datetime.strptime(start, '%Y-%m-%d').month
        end_month = datetime.strptime(end, '%Y-%m-%d').year * 12 + datetime.strptime(end, '%Y-%m-%d').month
        if evidence['total'] is None or len(evidence['rows']) != end_month - start_month + 1 or evidence['reconciliation']['status'] != 'passed':
            warnings.append('收支月份缺失或存在无效日期，无法计算差额及比例。')
            return totals, warnings
        income, expense = totals['income'], totals['expense']
        if income is None or expense is None:
            return totals, warnings + ['收入或支出不可用，无法计算差额。']
        if not math.isfinite(income) or not math.isfinite(expense) or not math.isclose(income - expense, evidence['total'], rel_tol=1e-9, abs_tol=1e-6):
            return totals, warnings + ['收支汇总和指标结果未能核对一致。']
        totals.update(income=income, expense=expense, balance=evidence['total'],
                      balance_rate=evidence['total'] / income * 100 if income > 0 else None)
        if income <= 0:
            warnings.append('收入合计不为正，无法计算差额占收入比例。')
        return totals, warnings
    except MetricError as exc:
        return totals, [str(exc)]


@analytics_bp.route('/api/financial/analysis', methods=['GET'])
@api_login_required
@api_error_handler
def get_financial_analysis():
    """
    统一的财务分析API端点，提供所有财务分析相关的数据
    支持GET方法并使用查询参数
    """
    try:
        start_date, end_date = _finance_dates()
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400
    date_range = request.args.get('date_range', 'month')

    current_app.logger.info(f"获取财务分析数据: {date_range}, {start_date} 至 {end_date}")
    
    try:
        with get_db_connection() as conn:
            summary_data, composition_data, department_data, totals, warnings = _financial_snapshot(conn, start_date, end_date)
        # 构建响应
        return jsonify({
            'success': True,
            'data': {
                'summary': summary_data,
                'periods': periods_in_range(date.fromisoformat(start_date), date.fromisoformat(end_date), 'month'),
                'totals': totals,
                'warnings': warnings,
                'composition': composition_data,
                'department': department_data
            },
            'meta': {
                'date_range': date_range,
                'start_date': start_date,
                'end_date': end_date
            }
        })
    
    except Exception:
        current_app.logger.exception('获取财务分析数据失败')
        raise ApiError('财务数据读取失败，请核对数据来源', error_code=ErrorCode.INTERNAL_SERVER, http_status=500)

# 财务数据导出API
@analytics_bp.route('/api/financial/export', methods=['GET'])
@api_login_required
@api_error_handler
def export_financial_data():
    """导出所选时间范围的财务分析数据为 CSV。"""
    try:
        start_date, end_date = _finance_dates()
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400
    try:
        with get_db_connection() as conn:
            summary, composition, department, totals, warnings = _financial_snapshot(conn, start_date, end_date)
        if not summary and not composition and not department['departments']:
            return jsonify({'success': False, 'error': '所选期间没有可导出的财务数据'}), 404
        import csv
        output = io.StringIO(newline='')
        writer = csv.writer(output)
        def cell(value):
            value = str(value)
            return "'" + value if value.lstrip().startswith(('=', '+', '-', '@')) else value
        writer.writerow(['财务分析数据', f'{start_date} 至 {end_date}'])
        writer.writerow(['收支差额（非会计利润）', totals['balance'] if totals['balance'] is not None else '不可用'])
        for warning in warnings:
            writer.writerow(['提示', cell(warning)])
        writer.writerow(['财务汇总数据（来源 finance_summary）'])
        writer.writerow(['日期', '类型', '金额'])
        for row in summary:
            writer.writerow([cell(row['date']), cell(row['type']), row['amount']])
        writer.writerow(['收入构成数据（来源 revenue）'])
        for name, value in composition.items():
            writer.writerow([cell(name), value])
        writer.writerow(['科室财务数据（来源 department_revenue）'])
        writer.writerow(['科室', '收入', '支出'])
        for name, income, expense in zip(department['departments'], department['income'], department['expense']):
            writer.writerow([cell(name), income, expense if expense is not None else ''])
        for warning in department.get('warnings', []):
            writer.writerow(['提示', cell(warning)])
        content = io.BytesIO(output.getvalue().encode('utf-8-sig'))
        return send_file(content, mimetype='text/csv', as_attachment=True,
                         download_name=f'财务分析报告_{start_date}_至_{end_date}.csv')
    except Exception:
        current_app.logger.exception('导出财务分析数据失败')
        return jsonify({'success': False, 'error': '导出失败，请核对财务数据'}), 500

# 财务数据使用真实记录。不存在、为空或不完整均不生成数值。
def get_financial_summary_data(start_date, end_date, conn=None):
    with (nullcontext(conn) if conn is not None else get_db_connection()) as conn:
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ?", ('finance_summary',)).fetchone()
        if not exists:
            return []
        rows = conn.execute(f"""SELECT date, type, amount FROM finance_summary
            WHERE date(date) BETWEEN ? AND ? AND {_valid_date('date')} ORDER BY date""", (start_date, end_date)).fetchall()
    if any(not isinstance(row[2], (int, float)) or not math.isfinite(row[2]) for row in rows):
        raise ValueError('财务汇总存在缺失或非数值金额，无法计算')
    return [{'date': row[0], 'type': row[1], 'amount': row[2]} for row in rows]


def get_department_finance_data(start_date, end_date, conn=None):
    with (nullcontext(conn) if conn is not None else get_db_connection()) as conn:
        return department_finance(conn, start_date, end_date)


def _financial_snapshot(conn, start, end):
    summary = get_financial_summary_data(start, end, conn)
    totals, warnings = _finance_totals(start, end, summary, conn)
    try:
        composition, composition_warnings = revenue_composition(conn, start, end)
        warnings.extend(composition_warnings)
    except (MetricError, sqlite3.Error):
        composition = {}
        warnings.append('收入明细或分类不可用，请核对数据来源。')
    department = department_finance(conn, start, end)
    if composition and totals['income'] is not None:
        revenue = sum(composition.values())
        if not math.isclose(revenue, totals['income'], rel_tol=1e-9, abs_tol=1e-6):
            warnings.append(f"财务汇总收入为 {totals['income']:,.2f} 元，收入明细为 {revenue:,.2f} 元。两表来源和口径可能不同，请核对。")
    warnings.insert(0, '收支汇总来自 finance_summary，收入构成来自 revenue，科室财务来自 department_revenue，口径及完整性需核对。')
    return summary, composition, department, totals, list(dict.fromkeys(warnings))

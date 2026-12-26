"""
API路由模块 - 处理API请求
"""
from flask import Blueprint, request, jsonify
import json
from app.services.chart_service import ChartService
from app.routes.auth_routes import api_login_required
from app.utils.database import connect_db
from app.services.safe_query import read_query

# 创建蓝图
api_bp = Blueprint('api', __name__, url_prefix='/api')

@api_bp.route('/analyze', methods=['POST'])
@api_login_required
def analyze():
    """分析用户查询"""
    from app.routes.ai_chat_routes import process_query
    return process_query()

@api_bp.route('/generate_chart', methods=['POST'])
@api_login_required
def generate_chart():
    """根据用户查询和数据生成图表配置"""
    try:
        data = request.get_json()
        
        if not data:
            return jsonify({'error': '请求数据为空'}), 400
            
        user_query = data.get('query')
        data = data.get('data')
        
        if not user_query or not data:
            return jsonify({'error': '查询内容或数据为空'}), 400
        
        # 使用图表服务生成图表配置
        chart_service = ChartService()
        charts = chart_service._generate_smart_vega_charts(json.dumps(data, ensure_ascii=False), user_query)
        if not charts:
            return jsonify(success=False, error='当前数据缺少可绘制的维度或数值。'), 400
        result = {'charts': charts}
        
        return jsonify({
            'success': True,
            'chart_config': result
        })
    except Exception as e:
        return jsonify({'error': f'生成图表配置出错: {str(e)}'}), 500

@api_bp.route('/departments', methods=['GET'])
@api_login_required
def get_departments():
    """获取所有科室"""
    try:
        # 引入db工具函数
        conn = connect_db()
        cursor = conn.cursor()
        
        # 查询门诊量表中的所有科室
        cursor.execute("SELECT DISTINCT 科室 FROM 门诊量 ORDER BY 科室")
        departments = [row[0] for row in cursor.fetchall()]
        
        conn.close()
        
        return jsonify(departments)
    except Exception as e:
        return jsonify({'error': f'获取科室列表失败: {str(e)}'}), 500

@api_bp.route('/specialties', methods=['GET'])
@api_login_required
def get_specialties():
    """获取所有专科"""
    try:
        # 引入db工具函数
        conn = connect_db()
        cursor = conn.cursor()
        
        # 查询门诊量表中的所有专科
        cursor.execute("SELECT DISTINCT 专科 FROM 门诊量 ORDER BY 专科")
        specialties = [row[0] for row in cursor.fetchall()]
        
        conn.close()
        
        return jsonify(specialties)
    except Exception as e:
        return jsonify({'error': f'获取专科列表失败: {str(e)}'}), 500

@api_bp.route('/specialties-by-department', methods=['GET'])
@api_login_required
def get_specialties_by_department():
    """获取指定科室下的专科"""
    try:
        department = request.args.get('department')
        
        if not department:
            return jsonify({'error': '科室参数为空'}), 400
            
        # 引入db工具函数
        conn = connect_db()
        cursor = conn.cursor()
        
        # 查询指定科室下的所有专科
        cursor.execute("SELECT DISTINCT 专科 FROM 门诊量 WHERE 科室=? ORDER BY 专科", (department,))
        specialties = [row[0] for row in cursor.fetchall()]
        
        conn.close()
        
        return jsonify(specialties)
    except Exception as e:
        return jsonify({'error': f'获取科室专科列表失败: {str(e)}'}), 500

@api_bp.route('/execute-sql', methods=['POST'])
@api_login_required
def execute_sql():
    """执行SQL查询接口"""
    # 获取SQL语句
    data = request.get_json(silent=True)
    sql_query = data.get('sql') if isinstance(data, dict) else None
    
    if not sql_query:
        return jsonify({'error': 'SQL查询不能为空', 'code': 400}), 400
    
    try:
        # 执行SQL查询
        # from app.models.database import Database
        results = read_query(sql_query)
        
        # 返回结果
        return jsonify({
            'success': True,
            'data': results
        })
    except Exception as e:
        return jsonify({'error': str(e), 'code': 400}), 400

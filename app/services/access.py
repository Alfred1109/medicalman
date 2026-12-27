"""一个入口决定谁可分析全院数据。自助注册和可自行编辑的科室字段不授予权限。"""
from flask import current_app, jsonify, request, redirect, url_for, render_template
from flask_login import current_user


def can_analyze(user):
    return bool(user and user.is_authenticated and user.role in current_app.config['ANALYSIS_ROLES'])


def protect_analysis():
    bp = request.blueprint
    if bp not in {'dashboard_api', 'analytics', 'intake', 'api', 'ai_chat', 'dashboard'} and not (
        bp == 'main' and request.path.startswith(('/api/', '/test'))
    ):
        return
    is_page = request.method == 'GET' and (
        bp in {'dashboard', 'intake'} or (bp == 'analytics' and '/api/' not in request.path)
        or request.endpoint in ('ai_chat.index', 'ai_chat.debug_charts'))
    if not current_user.is_authenticated:
        if is_page:
            return redirect(url_for('auth.login', next=request.path))
        return jsonify(success=False, message='请先登录。', error='未授权访问'), 401
    if not can_analyze(current_user):
        message = '此账号暂无全院运营分析权限，请联系管理员。'
        if is_page:
            return render_template('errors/analysis_access.html', message=message), 403
        return jsonify(success=False, message=message, error=message), 403

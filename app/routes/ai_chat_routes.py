"""智能问答、任务历史和报告使用相同的登录主体与持久化结果。"""
from io import BytesIO
import re
import uuid

from flask import Blueprint, current_app, jsonify, render_template, request, send_file
from flask_login import current_user

from app.services.analysis_agent import analyze
from app.services.analysis_report import render_report
from app.services.analysis_sources import delete_upload, save_upload, validate_uploads
from app.services.analysis_store import ACTIVE, Conflict, public

ai_chat_bp = Blueprint('ai_chat', __name__)


def tasks():
    return current_app.extensions['analysis_tasks']


def root():
    return current_app.config['ANALYSIS_ROOT']


@ai_chat_bp.after_request
def private(response):
    response.headers['Cache-Control'] = 'no-store, private'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


def invalid(exc):
    status = 409 if isinstance(exc, Conflict) else 404 if isinstance(exc, LookupError) else 400
    return jsonify(success=False, message=str(exc), error=str(exc)), status


ai_chat_bp.register_error_handler(ValueError, invalid)
ai_chat_bp.register_error_handler(LookupError, invalid)


def body():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ValueError('请输入有效的分析请求。')
    return data


@ai_chat_bp.get('/')
def index():
    return render_template('ai_chat/index.html')


@ai_chat_bp.post('/query')
@ai_chat_bp.post('/api/chat', endpoint='chat')
def process_query():
    # 旧版分析入口也复用此函数，故前置校验不依赖某个蓝图的错误处理器。
    try:
        data = body()
        query = data.get('message') or data.get('query')
        if not isinstance(query, str) or not query.strip() or len(query) > 8000:
            raise ValueError('请输入 1 至 8000 字的分析问题。')
        key = data.get('request_id', uuid.uuid4().hex)
        if not isinstance(key, str) or not re.fullmatch(r'[\w-]{1,100}', key):
            raise ValueError('提交标识无效。')
        chat = data.get('chat_id')
        if chat is not None and (not isinstance(chat, str) or not re.fullmatch('[a-f0-9]{32}', chat)):
            raise ValueError('对话标识无效。')
        settings = data.get('knowledge_settings', {})
        if not isinstance(settings, dict) or type(settings.get('enabled', False)) is not bool:
            raise ValueError('知识库设置无效。')
        attachments = validate_uploads(root(), current_user.id, data.get('attachments', []))
        payload = dict(message=query.strip(), chat_id=chat, attachments=attachments,
                       knowledge_settings={'enabled': settings.get('enabled', False)})
        mode = data.get('react_mode', 'auto')
        if mode not in ('auto', 'deep', 'off'):
            raise ValueError('请选择自动判断、深入调查或仅查数。')
        if mode != 'auto':
            payload['react_mode'] = mode
        result = tasks().submit(current_user.id, key, payload, data.get('background') is True)
        return jsonify(result), 202 if result['status'] in ACTIVE else 200
    except (ValueError, LookupError) as exc:
        return invalid(exc)


@ai_chat_bp.get('/runs/<key>')
def get_run(key):
    return jsonify(public(tasks().store.get(current_user.id, key)))


@ai_chat_bp.post('/runs/<key>/<action>')
def change_run(key, action):
    if action not in ('feedback', 'cancel', 'resume', 'watch'):
        raise LookupError('未知操作。')
    field = {'feedback': 'rating', 'watch': 'enabled'}.get(action)
    if field and field not in body():
        raise ValueError('缺少操作参数。')
    return jsonify(tasks().change(current_user.id, key, action, body()[field] if field else None))


@ai_chat_bp.get('/history')
def history():
    return jsonify(chats=tasks().store.history(current_user.id))


@ai_chat_bp.get('/history/<chat>')
def conversation(chat):
    return jsonify(runs=tasks().store.history(current_user.id, chat))


@ai_chat_bp.delete('/history/<chat>')
def remove_history(chat):
    unused = tasks().store.remove_chat(current_user.id, chat)
    for file_id in unused:
        try:
            delete_upload(root(), current_user.id, file_id)
        except ValueError:
            continue  # 原文件可能已由用户单独移除。
    return jsonify(success=True)


@ai_chat_bp.post('/upload')
def upload():
    return jsonify(save_upload(root(), current_user.id, request.files.get('file'))), 201


@ai_chat_bp.delete('/uploads/<file_id>')
def remove_upload(file_id):
    delete_upload(root(), current_user.id, file_id)
    return jsonify(success=True)


@ai_chat_bp.get('/export_chat_report')
def export_chat_report():
    chat = request.args.get('chat_id')
    if not chat:
        raise ValueError('请选择要导出的对话。')
    runs = tasks().store.history(current_user.id, chat)
    if any(run['status'] in ACTIVE for run in runs):
        raise Conflict('请在分析结束或停止后再导出。')
    fmt = request.args.get('format', 'pdf')
    if fmt not in ('pdf', 'html'):
        raise ValueError('仅支持 PDF 或 HTML 格式。')
    try:
        data, mime, name = render_report(runs, fmt)
    except RuntimeError:
        return jsonify(success=False, message='无法生成 PDF，请使用打印报告。'), 503
    return send_file(BytesIO(data), mimetype=mime.partition(';')[0], download_name=name,
                     as_attachment=fmt == 'pdf')


@ai_chat_bp.post('/render-chart')
def render_chart():
    config = body().get('chart_config')
    if not isinstance(config, dict) or not config or not ('mark' in config or 'series' in config or 'charts' in config):
        raise ValueError('请提供有效的图表配置。')
    return jsonify(success=True, chart_config=config)


def preview():
    return analyze({'message': '最近七天每天门诊量'}, current_user.id, None, None, lambda _: None, None)


@ai_chat_bp.get('/debug-charts')
def debug_charts():
    result = preview()
    charts = [dict(title=c['title'], data={'values': c['points']}, mark='bar',
                   encoding={'x': {'field': 'period', 'type': 'ordinal'},
                             'y': {'field': 'value', 'type': 'quantitative'}})
              for c in result['charts']]
    return render_template('ai_chat/debug_charts.html', charts=charts, error=None if charts else result['answer'])


@ai_chat_bp.get('/api/chat/test')
def test_chat():
    result = preview()
    return jsonify(result, success=result['status'] == 'completed', message=result['answer'])

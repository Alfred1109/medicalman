"""管理员分批接入，分析师只读核查。"""
import csv
from datetime import date
from decimal import Decimal
from hashlib import sha256
from io import StringIO
from pathlib import Path
import sqlite3

from flask import (Blueprint, Response, abort, current_app, g, make_response, redirect,
                   render_template, request, url_for)
from flask_login import current_user
from flask_wtf.csrf import CSRFError, validate_csrf
from itsdangerous import BadData, URLSafeTimedSerializer
from wtforms.validators import ValidationError

from app.services.intake import (Conflict, batch_page, check_rows, commit_batch, correct_record,
                                 history, latest, layout, period, record_data)
from app.services.intake_file import MAX_FILE, read_sheet
from app.services.intake_scan import scan_source
from app.services.intake_schema import SOURCES, metric_sources, parse_rows
from app.services.metrics import METRICS
from app.services.safe_query import analysis_connection

intake_bp = Blueprint('intake', __name__)
LIMIT = 30


@intake_bp.before_request
def _guard():
    if request.view_args['source'] not in SOURCES:
        abort(404)
    if (request.method == 'POST' or request.endpoint == 'intake.record' or 'batch' in request.args
            or request.endpoint == 'intake.template') and not current_user.is_admin:
        abort(403)
    if request.method == 'POST' and not g.get('csrf_valid'):
        # 兼容关闭了全局默认检查的环境，写入入口不可免校验。
        try:
            validate_csrf(request.headers.get('X-CSRFToken') or request.form.get('csrf_token'))
        except ValidationError as exc:
            raise CSRFError('会话校验失败，请刷新后重试。') from exc


@intake_bp.after_request
def _private(response):
    response.cache_control.no_store = True
    return response


def _scope(source):
    query = request.args
    metric = query.get('metric')
    if metric in METRICS and source in metric_sources(metric):
        try:
            return dict(metric=metric, start_date=date.fromisoformat(query.get('start_date', '')).isoformat(),
                        end_date=date.fromisoformat(query.get('end_date', '')).isoformat())
        except ValueError:
            pass
    return {}


def _back(source, **kwargs):
    return url_for('intake.index', source=source, **_scope(source), **kwargs)


def _display(value):
    if value is None:
        return '未分专科'
    if isinstance(value, float):
        return format(Decimal(str(value)), 'f')
    return value


def _page(source, tab='upload', status=200, **context):
    definition = SOURCES[source]
    scope = _scope(source)
    report = url_for('analytics.metric_center', **scope, inspect='1') if scope else url_for(
        'analytics.metric_center', metric=definition.metric)
    return render_template('analysis/intake.html', source=source, item=definition, sources=SOURCES,
                           scope=scope, report=report, back=_back, display=_display, tab=tab, limit=LIMIT,
                           admin=current_user.is_admin, **context), status


def _preview(status=200, **context):
    response = make_response(render_template('analysis/intake-preview.html', **context), status)
    response.headers['X-Intake-Preview'] = '1'
    return response


def _failure(message, status):
    if request.endpoint == 'intake.preview':
        return _preview(status, error=message)
    return _page(request.view_args['source'], 'error', status, error=message)


@intake_bp.errorhandler(PermissionError)
def _denied(exc):
    return _failure('管理员权限已变化，请重新登录核对。', 403)


@intake_bp.errorhandler(Conflict)
@intake_bp.errorhandler(sqlite3.IntegrityError)
def _conflict(exc):
    return _failure(str(exc) if isinstance(exc, Conflict) else '记录与数据库约束冲突，请核对原批次。', 409)


@intake_bp.errorhandler(sqlite3.Error)
@intake_bp.errorhandler(OSError)
def _busy(exc):
    return _failure('数据库繁忙或来源结构异常。请先查看更新记录，再重试。', 503)


@intake_bp.get('/<source>')
def index(source):
    tab = request.args.get('tab', 'upload' if current_user.is_admin else 'history')
    if 'batch' in request.args:
        tab = 'batch'
    if tab not in ('history', 'upload', 'scan', 'batch'):
        abort(404)
    page = request.args.get('page', 1, type=int)
    if not 1 <= page <= 333334:
        abort(400)
    offset = (page - 1) * LIMIT
    data = {'page': page, 'total': 0}
    with analysis_connection() as conn:
        data['stamp'] = latest(conn, source)
        if tab == 'scan':
            data['scan'] = scan_source(conn, source, offset=offset, limit=LIMIT)
            data['total'] = data['scan']['total']
        elif tab == 'batch':
            batch = request.args.get('batch', type=int)
            if not batch or not 0 < batch < 2**63:
                abort(404)
            try:
                data['batch'], data['records'] = batch_page(conn, source, batch, offset, LIMIT)
            except LookupError:
                abort(404)
            data['total'] = data['batch']['count']
        elif tab == 'history':
            data['batches'], data['total'] = history(conn, source, offset, LIMIT)
    return _page(source, tab, **data)


@intake_bp.get('/<source>/template')
def template(source):
    output = StringIO()
    csv.writer(output).writerow(SOURCES[source].headers)
    return Response(output.getvalue().encode('utf-8-sig'), mimetype='text/csv',
                    headers={'Content-Disposition': f'attachment; filename="intake-{SOURCES[source].metric}-'
                             f'{list(SOURCES).index(source) + 1}.csv"'})


def _file(source):
    files = request.files.getlist('file')
    if len(files) != 1 or not files[0].filename:
        raise ValueError('请选择一个 CSV 或 XLSX 文件。')
    raw = files[0].read(MAX_FILE + 1)
    extension = Path(files[0].filename).suffix.lower()
    proof = [source, current_user.id, sha256(raw).hexdigest(), extension]
    sheet = read_sheet(raw, files[0].filename, text_headers=SOURCES[source].text_headers)
    records, issues = parse_rows(source, sheet)
    return proof, records, issues


def _signer():
    return URLSafeTimedSerializer(current_app.secret_key, salt='intake-preview-v1')


@intake_bp.post('/<source>/preview')
def preview(source):
    try:
        proof, records, issues = _file(source)
    except ValueError as exc:
        return _preview(422, error=str(exc))
    originals = {}
    with analysis_connection() as conn:
        signature, columns = layout(conn, source)
        issues.extend(check_rows(conn, source, records, columns, originals=originals))
    if issues:
        links = {line: (_back(source, batch=batch, page=index // LIMIT + 1, _anchor=f'row-{rid}'), previous)
                 for line, (batch, rid, previous, index) in originals.items()}
        return _preview(422, issues=sorted(issues), links=links)
    start, end = period(source, records)
    warnings = []
    if source == 'visits':
        unfamiliar = sum(row[3]['visit_type'] not in ('门诊', '普通门诊', '专家门诊', '急诊') for row in records)
        if unfamiliar:
            warnings.append(f'{unfamiliar} 行就诊类型未被识别，仅计入全部就诊，未计入门诊。')
    if source == 'revenue':
        total = sum(Decimal(str(row[3]['amount'])) for row in records)
        warnings.append(f'本批收入净额 {total:,.2f} 元（含退款）。')
    if signature and SOURCES[source].native_id not in columns:
        warnings.append('历史记录没有统一业务编号，无法自动排除与旧数据的重复，请核对原始台账。')
    return _preview(source=source, item=SOURCES[source], start=start, end=end, warnings=warnings,
                    count=len(records), sample=records[:3], display=_display, create=not signature,
                    ticket=_signer().dumps([proof, signature]))


@intake_bp.post('/<source>/commit')
def commit(source):
    try:
        proof, signature = _signer().loads(request.form.get('ticket', ''), max_age=900)
    except (BadData, ValueError, TypeError):
        return _failure('校验凭证已失效，请重新选择文件并校验。', 409)
    try:
        actual, records, issues = _file(source)
    except ValueError as exc:
        return _failure(str(exc), 422)
    if actual != proof or issues:
        return _failure('账号、来源或文件与本次校验不符，请重新校验。', 409)
    batch = commit_batch(current_app.config['DATABASE_PATH'], source, current_user.id,
                         actual[2], records, signature)
    return redirect(_back(source, batch=batch), 303)


@intake_bp.route('/<source>/record/<int:rid>', methods=['GET', 'POST'])
def record(source, rid):
    if not 0 < rid < 2**63:
        abort(404)
    error = None
    try:
        if request.method == 'POST':
            try:
                batch, index = correct_record(current_app.config['DATABASE_PATH'], source, current_user.id,
                                              rid, request.form)
                return redirect(_back(source, batch=batch, page=index // LIMIT + 1, _anchor=f'row-{rid}'), 303)
            except Conflict:
                raise
            except ValueError as exc:
                error = str(exc)
        with analysis_connection() as conn:
            rec, data = record_data(conn, source, rid)
            if error and str(rec['revision']) != request.form.get('revision'):
                raise Conflict('已有新的更正，请重读本条记录后再操作。')
            stamp = latest(conn, source)
    except LookupError:
        abort(404)
    return _page(source, 'edit', 422 if error else 200, rec=rec, data=data, stamp=stamp, error=error,
                 page=max(1, request.args.get('page', 1, type=int)))

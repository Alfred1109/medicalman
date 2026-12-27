"""接入与更正。文件解析在事务之外，业务写入和变更记录共用一个 SQLite 事务。"""
from contextlib import closing, contextmanager
from datetime import datetime, timezone, timedelta
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import time

from .intake_schema import SOURCES, business_date, field_value


class Conflict(ValueError):
    """预览或更正所依据的数据已变化。"""


def _now():
    return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec='microseconds')


def _digest(values):
    return sha256(json.dumps(values, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


@contextmanager
def _writer(path, actor):
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=rw', uri=True, timeout=4)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA trusted_schema=OFF')
        conn.execute('PRAGMA foreign_keys=ON')
        deadline = time.monotonic() + 20
        conn.set_progress_handler(lambda: time.monotonic() > deadline, 20000)
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            if not conn.execute("SELECT 1 FROM users WHERE id=? AND role='admin'", (actor,)).fetchone():
                raise PermissionError
            yield conn


def _init_log(conn):
    # executescript 会隐式提交。所有 DDL 必须与首次导入一起成功或回滚。
    conn.execute("""CREATE TABLE IF NOT EXISTS _intake_batches (
        id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, actor INTEGER NOT NULL,
        fingerprint TEXT NOT NULL, created TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL,
        count INTEGER NOT NULL, UNIQUE(source,fingerprint))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS _intake_records (
        id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, business_key TEXT NOT NULL,
        batch_id INTEGER NOT NULL REFERENCES _intake_batches, line INTEGER NOT NULL,
        target_rowid INTEGER NOT NULL, digest TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
        UNIQUE(source,business_key), UNIQUE(source,target_rowid))""")
    conn.execute('CREATE INDEX IF NOT EXISTS _intake_lines ON _intake_records(batch_id,line)')
    conn.execute("""CREATE TABLE IF NOT EXISTS _intake_changes (
        id INTEGER PRIMARY KEY AUTOINCREMENT, record_id INTEGER NOT NULL REFERENCES _intake_records,
        revision INTEGER NOT NULL, actor INTEGER NOT NULL, created TEXT NOT NULL,
        reason TEXT NOT NULL, diff TEXT NOT NULL, UNIQUE(record_id,revision))""")


def _tracked(conn):
    return bool(conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='_intake_batches'").fetchone())


def latest(conn, key):
    """只报告本入口成功提交的更新，不用业务日期推断同步时间。"""
    if not _tracked(conn):
        return None
    batch = conn.execute('SELECT id,created FROM _intake_batches WHERE source=? ORDER BY id DESC LIMIT 1',
                         (key,)).fetchone()
    if not batch:
        return None
    change = conn.execute('''SELECT c.created,r.batch_id FROM _intake_changes c
        JOIN _intake_records r ON r.id=c.record_id WHERE r.source=? ORDER BY c.id DESC LIMIT 1''',
                          (key,)).fetchone()
    return {'imported': batch['created'], 'batch': batch['id'], 'corrected': change and change['created']}


def _create_table(conn, key):
    source = SOURCES[key]
    parts = ['id INTEGER PRIMARY KEY AUTOINCREMENT']
    if source.native_id:
        parts.append(f'{source.native_id} TEXT NOT NULL UNIQUE')
    if source.extra:
        parts.append(source.extra)
    for col, (_, kind) in source.fields.items():
        storage = {'integer': 'INTEGER', 'positive': 'INTEGER', 'money': 'REAL', 'measure': 'REAL'}.get(kind, 'TEXT')
        parts.append(f'"{col}" {storage}' + ('' if kind == 'specialty' else ' NOT NULL'))
    conn.execute(f'CREATE TABLE "{key}" ({",".join(parts)})')


def layout(conn, key):
    """仅支持可无损写入的普通表。返回结构指纹和实际需要写入的白名单列。"""
    source = SOURCES[key]
    table = conn.execute("SELECT type,sql FROM sqlite_schema WHERE name=? COLLATE NOCASE", (key,)).fetchone()
    if not table:
        return None, ()
    if (table[0] != 'table' or not table[1] or 'WITHOUT ROWID' in table[1].upper()
            or 'VIRTUAL TABLE' in table[1].upper() or
            conn.execute("SELECT 1 FROM sqlite_schema WHERE type='trigger' AND tbl_name=? COLLATE NOCASE",
                         (key,)).fetchone()):
        raise Conflict('此表不支持安全追加，请联系数据管理员核对结构。')
    info = {row[1]: row for row in conn.execute(f'PRAGMA table_info("{key}")')}
    # VACUUM 会重排行号。仅允许有真正的 INTEGER PRIMARY KEY 别名的表，
    # 排除复合键及 INTEGER PRIMARY KEY DESC 等仍使用单独主键索引的情况。
    primary = [row for row in info.values() if row[5]]
    if (len(primary) != 1 or primary[0][2].upper() != 'INTEGER' or
            any(row[3] == 'pk' for row in conn.execute(f'PRAGMA index_list("{key}")'))):
        raise Conflict('来源表缺少稳定的整数主键，仅支持只读核查。请联系管理员核对表结构。')
    if '_rowid_' in {col.lower() for col in info}:
        raise Conflict('无法安全定位此表的行号。')
    columns = list(source.fields)
    if source.native_id in info:
        columns.append(source.native_id)
    if key == 'visits' and 'date' in info:
        columns.append('date')
    if set(columns) - info.keys():
        raise Conflict('现有表缺少模板所需字段，请先核对表结构。不会自动改表。')
    for col, row in info.items():
        if col not in columns and (row[3] or row[5]) and row[4] is None and not (
                row[5] and row[2].upper() == 'INTEGER'):
            raise Conflict('现有表还要求其他字段，请核对表结构。不会自动改表。')
    return _digest(table[1]), tuple(columns)


def _target_key(data):
    return int(data['年']), int(data['月']), data['科室'], data['专科']


def _target_conflicts(conn, entries, exists, skip=None):
    wanted = {}
    for line, values in entries:
        target = _target_key(values)
        if target in wanted:
            yield line, '月目标', f'与第 {wanted[target]} 行的月份、科室和专科重复。'
        else:
            wanted[target] = line
    if exists:
        rows = conn.execute('SELECT _rowid_,CAST(年 AS INTEGER),CAST(月 AS INTEGER),科室,专科 FROM 目标值')
        for rid, *parts in rows:
            line = wanted.pop(tuple(parts), None) if rid != skip else None
            if line is not None:
                yield line, '月目标', '该月份、科室和专科已有目标，请核对原记录。'


def check_rows(conn, key, records, columns, *, originals=None):
    """分块查询已接入业务编号，保留原文件行号。"""
    tracked = _tracked(conn)
    native = SOURCES[key].native_id
    issues = []
    for i in range(0, len(records), 400):
        group = records[i:i + 400]
        placeholders = ','.join('?' for _ in group)
        known = {}
        if tracked:
            known = {row[0]: row[1:] for row in conn.execute(
                f'''SELECT business_key,batch_id,id,line FROM _intake_records
                WHERE source=? AND business_key IN ({placeholders})''', [key, *(r[1] for r in group)])}
        other = set()
        if native in columns:
            other = {str(row[0]) for row in conn.execute(
                f'SELECT "{native}" FROM "{key}" WHERE "{native}" IN ({placeholders})',
                [r[2] for r in group])}
        for line, digest, ident, _ in group:
            if digest in known:
                batch, rid, previous = known[digest]
                issues.append((line, '业务编号', f'批次 #{batch} 已接入，请在原批次核对或更正。'))
                if originals is not None and len(originals) < 50:
                    originals[line] = (batch, rid, previous, _row_index(conn, batch, previous))
            elif ident in other:
                issues.append((line, '业务编号', '已在来源表中存在，请核对原记录。'))
    if key == '目标值':
        issues.extend(_target_conflicts(conn, [(line, v) for line, _, _, v in records], bool(columns)))
    return issues


def _row_index(conn, batch_id, line):
    # 空白行不占用批次页的位置。
    return conn.execute('SELECT count(*) FROM _intake_records WHERE batch_id=? AND line<?',
                        (batch_id, line)).fetchone()[0]


def period(key, records):
    dates = [business_date(key, values) for _, _, _, values in records]
    return min(dates), max(dates)


def _stored(conn, key, columns, rowid):
    names = ','.join(f'"{name}"' for name in columns)
    row = conn.execute(f'SELECT {names} FROM "{key}" WHERE _rowid_=?', (rowid,)).fetchone()
    return dict(row) if row else None


def _verify(conn, key, columns, rowid, values):
    # SQLite 的类型亲和性可能改变患者代号、前导零或数字类型，写后回读再提交。
    actual = _stored(conn, key, columns, rowid)
    if actual and key == '目标值':
        for field in ('年', '月'):
            if type(actual[field]) is int and str(actual[field]) == str(int(values[field])):
                values = {**values, field: actual[field]}
    if actual != values:
        raise Conflict('表字段类型或约束改变了写入值，请核对来源表结构。')
    return _digest(actual)


def commit_batch(path, key, actor, fingerprint, records, expected_layout):
    source = SOURCES[key]
    with _writer(path, actor) as conn:
        _init_log(conn)
        previous = conn.execute('SELECT id FROM _intake_batches WHERE source=? AND fingerprint=?',
                                (key, fingerprint)).fetchone()
        if previous:
            return previous[0]
        signature, columns = layout(conn, key)
        if signature != expected_layout:
            raise Conflict('来源表结构已变化，请重新校验。')
        if not signature:
            _create_table(conn, key)
            _, columns = layout(conn, key)
        issues = check_rows(conn, key, records, columns)
        if issues:
            line, field, message = issues[0]
            raise Conflict(f'第 {line} 行 · {field} · {message}')
        batch = conn.execute('''INSERT INTO _intake_batches(source,actor,fingerprint,created,start,end,count)
            VALUES (?,?,?,?,?,?,?)''', (key, actor, fingerprint, _now(), *period(key, records), len(records))).lastrowid
        names = ','.join(f'"{name}"' for name in columns)
        sql = f'INSERT OR ABORT INTO "{key}" ({names}) VALUES ({",".join("?" for _ in columns)})'
        for line, digest, ident, data in records:
            values = dict(data)
            if source.native_id in columns:
                values[source.native_id] = ident
            if key == 'visits' and 'date' in columns:
                values['date'] = values['visit_date']
            try:
                cursor = conn.execute(sql, [values[name] for name in columns])
                if cursor.rowcount != 1:
                    raise Conflict('数据库未写入此行。')
                rowid = cursor.lastrowid
                saved = _verify(conn, key, columns, rowid, values)
                conn.execute('''INSERT INTO _intake_records(source,business_key,batch_id,line,target_rowid,digest)
                    VALUES (?,?,?,?,?,?)''', (key, digest, batch, line, rowid, saved))
            except (sqlite3.IntegrityError, Conflict) as exc:
                raise Conflict(f'第 {line} 行与表约束或字段类型冲突，请核对编号、内容及表结构。') from exc
        return batch


def history(conn, key, offset, limit):
    if not _tracked(conn):
        return [], 0
    total = conn.execute('SELECT count(*) FROM _intake_batches WHERE source=?', (key,)).fetchone()[0]
    batches = conn.execute('''SELECT b.id,b.created,b.actor,b.start,b.end,b.count,
        (SELECT sum(revision-1) FROM _intake_records WHERE batch_id=b.id) AS changes
        FROM _intake_batches b WHERE source=? ORDER BY id DESC LIMIT ? OFFSET ?''', (key, limit, offset))
    return batches.fetchall(), total


def _verified_record(conn, key, record, columns):
    data = _stored(conn, key, columns, record['target_rowid']) if columns else None
    if not data or _digest(data) != record['digest']:
        raise Conflict('原记录已被外部修改、移动或删除，请联系数据管理员核对。')
    return {field: data[field] for field in SOURCES[key].editable}


def batch_page(conn, key, batch_id, offset, limit):
    if not _tracked(conn):
        raise LookupError
    batch = conn.execute('SELECT id,created,start,end,count,actor FROM _intake_batches WHERE source=? AND id=?',
                         (key, batch_id)).fetchone()
    if not batch:
        raise LookupError
    _, columns = layout(conn, key)
    records = []
    for rec in conn.execute('''SELECT * FROM _intake_records WHERE source=? AND batch_id=?
                               ORDER BY line LIMIT ? OFFSET ?''', (key, batch_id, limit, offset)):
        try:
            data = _verified_record(conn, key, rec, columns)
        except Conflict:
            data = None
        changes = [{**row, 'diff': json.loads(row['diff'])} for row in conn.execute(
            'SELECT * FROM _intake_changes WHERE record_id=? ORDER BY revision DESC', (rec['id'],))]
        records.append(dict(line=rec['line'], id=rec['id'], revision=rec['revision'], data=data, changes=changes))
    return batch, records


def record_data(conn, key, record_id):
    if not _tracked(conn):
        raise LookupError
    record = conn.execute('SELECT * FROM _intake_records WHERE id=? AND source=?', (record_id, key)).fetchone()
    if not record:
        raise LookupError
    _, columns = layout(conn, key)
    return record, _verified_record(conn, key, record, columns)


def correct_record(path, key, actor, record_id, form):
    source = SOURCES[key]
    reason = form.get('reason', '').strip()
    if not reason or len(reason) > 200 or not reason.isprintable():
        raise ValueError('请填写 200 字以内的单行更正原因。')
    updated = {}
    for field, (label, kind) in source.editable.items():
        try:
            updated[field] = field_value(form.get(field), kind)
        except ValueError as exc:
            raise ValueError(label + ' · ' + str(exc)) from exc
    if set(form) - set(updated) - {'csrf_token', 'revision', 'reason'}:
        raise ValueError('包含不可更正的字段，请重新打开记录。')
    with _writer(path, actor) as conn:
        record, old = record_data(conn, key, record_id)
        if str(record['revision']) != form.get('revision'):
            raise Conflict('已有新的更正，请重读本条记录后再操作。')
        rowid = record['target_rowid']
        if key == '目标值':
            if next(_target_conflicts(conn, [(record['line'], updated)], True, rowid), None):
                raise Conflict('该月份、科室和专科已有目标，请核对原记录。')
            for field in ('年', '月'):
                if type(old[field]) is int:
                    updated[field] = int(updated[field])
        diff = {source.fields[field][0]: [old[field], value]
                for field, value in updated.items() if value != old[field]}
        if not diff:
            raise ValueError('内容未变化，请修改后保存，或返回批次。')
        _, columns = layout(conn, key)
        original = _stored(conn, key, columns, rowid)
        if key == 'visits' and 'date' in columns:
            updated['date'] = updated['visit_date']
        assignments = ','.join(f'"{field}"=?' for field in updated)
        changed = conn.execute(f'UPDATE OR ABORT "{key}" SET {assignments} WHERE _rowid_=?',
                               [*updated.values(), rowid])
        if changed.rowcount != 1:
            raise Conflict('原记录已变化，请重新核对。')
        digest = _verify(conn, key, columns, rowid, {**original, **updated})
        conn.execute('UPDATE _intake_records SET revision=revision+1,digest=? WHERE id=?', (digest, record_id))
        conn.execute('''INSERT INTO _intake_changes(record_id,revision,actor,created,reason,diff)
                        VALUES (?,?,?,?,?,?)''',
                     (record_id, record['revision'] + 1, actor, _now(), reason, json.dumps(diff, ensure_ascii=False)))
        return record['batch_id'], _row_index(conn, record['batch_id'], record['line'])

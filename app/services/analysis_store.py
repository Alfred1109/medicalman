"""以用户为边界的分析会话。与只读业务快照分库存放，所有状态转换均为短事务。"""
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import json
import sqlite3
import time
import uuid

ACTIVE = ('queued', 'running')
LEASE = 180


class Conflict(ValueError):
    pass


def encode(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(',', ':'))


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def public(row):
    result = json.loads(row['result'])
    if row['feedback'] == 'incorrect':
        result['can_watch'] = False
        result.setdefault('warnings', []).insert(0, '此结果已标记为有误，不再用于后续追问和跟踪。')
    status = row['status']
    return {**result, 'status': status, 'run_id': row['id'], 'chat_id': row['chat'],
            'query': json.loads(row['payload'])['message'], 'created_at': row['created'],
            'updated_at': row['updated'], 'feedback': row['feedback'], 'watching': bool(row['watching']),
            'success': status == 'completed', 'steps': json.loads(row['steps']),
            'message': result.get('answer', '')}


class AnalysisStore:
    def __init__(self, root):
        root = Path(root)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = root / 'sessions.sqlite3'
        with self.connection() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS runs(
                    id TEXT PRIMARY KEY, owner INTEGER NOT NULL, chat TEXT NOT NULL,
                    request_id TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL,
                    created TEXT NOT NULL, updated TEXT NOT NULL, lease REAL, attempt INTEGER DEFAULT 1,
                    steps TEXT DEFAULT '[]', result TEXT DEFAULT '{}', feedback TEXT,
                    watching INTEGER DEFAULT 0, parent TEXT, UNIQUE(owner,request_id));
                CREATE INDEX IF NOT EXISTS history ON runs(owner,chat);
                CREATE UNIQUE INDEX IF NOT EXISTS one_active ON runs(owner,chat)
                    WHERE status IN ('queued','running');
            """)

    @contextmanager
    def connection(self, write=False):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                if write:
                    db.execute('BEGIN IMMEDIATE')
                yield db
        finally:
            db.close()

    @staticmethod
    def _row(db, owner, key):
        row = db.execute('SELECT * FROM runs WHERE owner=? AND id=?', (owner, key)).fetchone()
        if not row:
            raise LookupError('未找到分析任务。')
        return row

    def expire(self):
        with self.connection(True) as db:
            db.execute("""UPDATE runs SET status='failed', result=?, updated=?
                WHERE status='running' AND lease<?""",
                (encode({'answer': '任务中断，可继续分析。'}), timestamp(), time.time()))

    def create(self, owner, request_id, payload, parent=None):
        self.expire()
        body = encode(payload)
        with self.connection(True) as db:
            old = db.execute('SELECT * FROM runs WHERE owner=? AND request_id=?', (owner, request_id)).fetchone()
            if old:
                if old['payload'] != body:
                    raise Conflict('提交标识已用于其他问题。')
                return old, False
            chat = payload.get('chat_id')
            if chat and not db.execute('SELECT 1 FROM runs WHERE owner=? AND chat=?', (owner, chat)).fetchone():
                raise LookupError('未找到对话。')
            if parent:
                watch = self._row(db, owner, parent)
                if not watch['watching'] or watch['chat'] != chat:
                    raise Conflict('跟踪已关闭。')
            key, now = uuid.uuid4().hex, timestamp()
            try:
                db.execute("""INSERT INTO runs(id,owner,chat,request_id,payload,status,created,updated,lease,parent)
                    VALUES(?,?,?,?,?,'queued',?,?,?,?)""",
                    (key, owner, chat or uuid.uuid4().hex, request_id, body, now, now, time.time()+LEASE, parent))
            except sqlite3.IntegrityError as exc:
                raise Conflict('该对话还有分析进行中，请等待或先停止。') from exc
            return self._row(db, owner, key), True

    def get(self, owner, key):
        with self.connection() as db:
            row = self._row(db, owner, key)
        if row['status'] == 'running' and row['lease'] < time.time():
            self.expire()
            with self.connection() as db:
                row = self._row(db, owner, key)
        return row

    def change(self, owner, key, action, value=None):
        with self.connection(True) as db:
            row = self._row(db, owner, key)
            status = row['status']
            if action == 'cancel' and status in ACTIVE:
                db.execute("UPDATE runs SET status='cancelled',updated=?,result=? WHERE id=?",
                           (timestamp(), encode({'answer': '已停止。继续时将重新读取数据并核算。'}), key))
            elif action == 'resume':
                if row['parent'] and not self._row(db, owner, row['parent'])['watching']:
                    raise Conflict('跟踪已关闭。')
                if status not in ('failed', 'cancelled'):
                    raise Conflict('仅能继续已停止或失败的任务。')
                try:
                    db.execute("""UPDATE runs SET attempt=attempt+1,status='queued',steps='[]',result='{}',
                                  updated=?,lease=? WHERE id=?""", (timestamp(), time.time()+LEASE, key))
                except sqlite3.IntegrityError as exc:
                    raise Conflict('请先完成当前分析。') from exc
            elif action == 'feedback':
                if status != 'completed' or value not in ('useful', 'incorrect', None):
                    raise ValueError('反馈无效。')
                db.execute('UPDATE runs SET feedback=?,watching=? WHERE id=?',
                           (value, 0 if value == 'incorrect' else row['watching'], key))
            elif action == 'watch':
                if (type(value) is not bool or status != 'completed' or row['feedback'] == 'incorrect'
                        or not json.loads(row['result']).get('can_watch')):
                    raise ValueError('此结果不可跟踪。')
                db.execute('UPDATE runs SET watching=? WHERE id=?', (int(value), key))
            if (action == 'watch' and value is False) or (action == 'feedback' and value == 'incorrect'):
                db.execute("""UPDATE runs SET status='cancelled', updated=?, result=?
                              WHERE owner=? AND parent=? AND status IN ('queued','running')""",
                           (timestamp(), encode({'answer': '跟踪已关闭。'}), owner, key))
            return self._row(db, owner, key)

    def advance(self, row, status, steps, result=None):
        # 比较 attempt 避免已停止的旧执行覆盖重新提交后的状态。
        with self.connection(True) as db:
            return bool(db.execute("""UPDATE runs SET status=?,updated=?,lease=?,steps=?,result=?
                WHERE id=? AND owner=? AND attempt=? AND status=?""",
                (status, timestamp(), time.time()+LEASE, encode(steps), encode(result or {}),
                 row['id'], row['owner'], row['attempt'], 'queued' if not steps and status=='running' else 'running')).rowcount)

    def context(self, owner, key):
        with self.connection() as db:
            row = self._row(db, owner, key)
            previous = db.execute("""SELECT result,feedback FROM runs WHERE owner=? AND chat=? AND parent IS NULL
                AND rowid < (SELECT rowid FROM runs WHERE id=?) AND status IN ('completed','needs_input','no_data')
                ORDER BY rowid DESC LIMIT 1""", (owner, row['chat'], key)).fetchone()
            if previous and previous['feedback'] == 'incorrect':
                previous = None
            memory = db.execute("""SELECT result FROM runs WHERE owner=? AND feedback='useful'
                AND parent IS NULL AND status='completed' AND json_extract(result,'$.can_watch')=1
                ORDER BY rowid DESC LIMIT 1""", (owner,)).fetchone()
            return tuple(json.loads(r[0]).get('plan') if r else None for r in (previous, memory))

    def history(self, owner, chat=None):
        self.expire()
        with self.connection() as db:
            if not chat:
                rows = db.execute("""SELECT chat,MAX(updated),MIN(rowid) AS first FROM runs WHERE owner=?
                                   GROUP BY chat ORDER BY MAX(updated) DESC,MAX(rowid) DESC""", (owner,))
                return [{'chat_id': c, 'updated_at': t, 'title': json.loads(db.execute(
                    'SELECT payload FROM runs WHERE rowid=?', (first,)).fetchone()[0])['message'][:70]} for c,t,first in rows]
            rows = db.execute('SELECT * FROM runs WHERE owner=? AND chat=? ORDER BY rowid', (owner,chat)).fetchall()
            if not rows:
                raise LookupError('未找到对话。')
            return [public(row) for row in rows]

    def remove_chat(self, owner, chat):
        with self.connection(True) as db:
            rows = db.execute('SELECT status,payload FROM runs WHERE owner=? AND chat=?',(owner,chat)).fetchall()
            if not rows:
                raise LookupError('未找到对话。')
            if any(row['status'] in ACTIVE for row in rows):
                raise Conflict('请先停止正在运行的任务。')
            db.execute('DELETE FROM runs WHERE owner=? AND chat=?', (owner,chat))
            files = {f for row in rows for f in json.loads(row['payload']).get('attachments', [])}
            return files - {f for r, in db.execute('SELECT payload FROM runs WHERE owner=?',(owner,))
                            for f in json.loads(r).get('attachments', [])}

    def queued(self):
        with self.connection() as db:
            return db.execute("SELECT * FROM runs WHERE status='queued' ORDER BY rowid").fetchall()

    def last_check(self, owner, parent, month):
        with self.connection() as db:
            return db.execute("""SELECT * FROM runs WHERE owner=? AND parent=?
                AND json_extract(payload,'$._plan.start')=? ORDER BY rowid DESC LIMIT 1""",
                (owner, parent, month)).fetchone()

    def watches(self):
        with self.connection() as db:
            return db.execute("SELECT * FROM runs WHERE watching=1 AND status='completed'").fetchall()

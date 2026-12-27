"""以用户为边界的分析会话。与只读业务快照分库存放，所有状态转换均为短事务。"""
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from hashlib import sha256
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
                CREATE TABLE IF NOT EXISTS investigation_checkpoints(
                    run_id TEXT PRIMARY KEY, owner INTEGER NOT NULL,
                    payload_digest TEXT NOT NULL, checkpoint TEXT NOT NULL,
                    updated TEXT NOT NULL);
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
            changed = bool(db.execute("""UPDATE runs SET status=?,updated=?,lease=?,steps=?,result=?
                WHERE id=? AND owner=? AND attempt=? AND status=?
                AND (status='queued' OR lease>=?)""",
                (status, timestamp(), time.time()+LEASE, encode(steps), encode(result or {}),
                 row['id'], row['owner'], row['attempt'], 'queued' if not steps and status=='running' else 'running',
                 time.time())).rowcount)
            if changed and status in ('completed', 'no_data', 'needs_input'):
                db.execute('DELETE FROM investigation_checkpoints WHERE run_id=? AND owner=?',
                           (row['id'], row['owner']))
            return changed

    def checkpoint(self, row):
        """Only a claimed execution can read its own checkpoint for validation and replay."""
        with self.connection() as db:
            saved = db.execute("""SELECT c.checkpoint,c.payload_digest,r.payload
                FROM investigation_checkpoints AS c JOIN runs AS r
                ON r.id=c.run_id AND r.owner=c.owner
                WHERE r.id=? AND r.owner=? AND r.attempt=? AND r.status='running' AND r.lease>=?""",
                (row['id'], row['owner'], row['attempt'], time.time())).fetchone()
        if not saved or saved['payload_digest'] != sha256(saved['payload'].encode()).hexdigest():
            return None
        try:
            value = json.loads(saved['checkpoint'])
        except (ValueError, TypeError):
            return None
        return value if isinstance(value, dict) else None

    def save_checkpoint(self, row, data):
        """Persist a bounded internal checkpoint if this attempt is still running."""
        if not isinstance(data, dict):
            raise ValueError('调查进度格式无效。')
        try:
            payload = encode(data)
        except (TypeError, ValueError, OverflowError):
            raise ValueError('调查进度格式无效。') from None
        if len(payload.encode('utf-8')) > 65536:
            raise ValueError('调查进度超过大小限制。')
        with self.connection(True) as db:
            current = db.execute("""SELECT payload FROM runs WHERE id=? AND owner=?
                AND attempt=? AND status='running' AND lease>=?""",
                (row['id'], row['owner'], row['attempt'], time.time())).fetchone()
            if not current:
                return False
            digest = sha256(current['payload'].encode()).hexdigest()
            db.execute("""INSERT INTO investigation_checkpoints(run_id,owner,payload_digest,checkpoint,updated)
                VALUES(?,?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET
                owner=excluded.owner,payload_digest=excluded.payload_digest,
                checkpoint=excluded.checkpoint,updated=excluded.updated""",
                (row['id'], row['owner'], digest, payload, timestamp()))
            db.execute('UPDATE runs SET lease=? WHERE id=? AND owner=? AND attempt=?',
                       (time.time()+LEASE, row['id'], row['owner'], row['attempt']))
            return True

    def clear_checkpoint(self, row):
        """Clear only for the active attempt, so a stale worker cannot erase newer progress."""
        with self.connection(True) as db:
            db.execute("""DELETE FROM investigation_checkpoints WHERE run_id=? AND owner=?
                AND EXISTS (SELECT 1 FROM runs WHERE id=? AND owner=? AND attempt=? AND status='running')""",
                (row['id'], row['owner'], row['id'], row['owner'], row['attempt']))

    def context_history(self, owner, key):
        """Return verified plans after the most recent negative feedback in this conversation."""
        with self.connection() as db:
            row = self._row(db, owner, key)
            rows = db.execute("""SELECT result,feedback,status FROM runs WHERE owner=? AND chat=?
                AND parent IS NULL AND rowid < (SELECT rowid FROM runs WHERE id=?)
                ORDER BY rowid DESC""", (owner, row['chat'], key))
            plans = []
            for prior in rows:
                if prior['feedback'] == 'incorrect':
                    break
                if prior['status'] != 'completed':
                    continue
                try:
                    plan = json.loads(prior['result']).get('plan')
                except (ValueError, TypeError, AttributeError):
                    continue
                if isinstance(plan, dict) and not plan.get('clarification'):
                    plans.append(plan)
                if len(plans) == 6:
                    break
        return list(reversed(plans))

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
            db.execute('DELETE FROM investigation_checkpoints WHERE owner=? AND run_id IN '
                       '(SELECT id FROM runs WHERE owner=? AND chat=?)', (owner,owner,chat))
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

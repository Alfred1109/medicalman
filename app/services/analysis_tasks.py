"""本地分析队列。持久状态归 AnalysisStore，线程只持有当前执行的租约。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
from hashlib import sha256
import threading
import time

from flask import g

from app import db
from app.models.user import User
from .access import can_analyze
from .analysis_agent import analyze, today
from .analysis_store import AnalysisStore, Conflict, public, encode
from .metrics import query_metric, MetricError, scope_changed, has_unidentified_scope
from .safe_query import snapshot


class Stopped(Exception):
    pass


def _authorized(owner):
    try:
        return can_analyze(db.session.get(User, owner))
    finally:
        db.session.remove()


class AnalysisTasks:
    def __init__(self, app):
        self.app = app
        self.store = AnalysisStore(app.config['ANALYSIS_ROOT'])
        self.pool = ThreadPoolExecutor(max_workers=app.config['ANALYSIS_WORKERS'], thread_name_prefix='analysis')
        self.clock = None
        self.lock = threading.Lock()

    def submit(self, owner, request_id, payload, background=False, parent=None):
        row, fresh = self.store.create(owner, request_id, payload, parent)
        if fresh:
            if background:
                self.pool.submit(self.run, row)
            else:
                self.run(row)
        return public(self.store.get(owner, row['id']))

    def change(self, owner, key, action, value=None):
        row = self.store.change(owner, key, action, value)
        if action == 'resume':
            self.pool.submit(self.run, row)
        if action == 'watch' and value:
            self.start_clock()
        return public(row)

    def run(self, row):
        with self.app.app_context():
            if not self.store.advance(row, 'running', []):
                return
            owner, key = row['owner'], row['id']
            steps = []
            last_check = 0

            def step(label):
                if not steps or steps[-1] != label:
                    steps.append(label)
                if not self.store.advance(row, 'running', steps):
                    raise Stopped

            def cancelled():
                nonlocal last_check
                if time.monotonic() - last_check < .2:
                    return False
                last_check = time.monotonic()
                current = self.store.get(owner, key)
                return current['status'] != 'running' or current['attempt'] != row['attempt']

            def guard():
                # 在每次模型调用及每个工具前重新授权。停止或重试后旧执行不得再发起新动作。
                if not _authorized(owner):
                    self.store.clear_checkpoint(row)
                    raise ValueError('分析权限已变更，调查已终止。')
                current = self.store.get(owner, key)
                if current['status'] != 'running' or current['attempt'] != row['attempt']:
                    raise Stopped

            try:
                if not _authorized(owner):
                    self.store.clear_checkpoint(row)
                    raise ValueError('分析权限已变更，任务已终止。')
                previous, memory = self.store.context(owner, key)
                g.analysis_history = self.store.context_history(owner, key)
                g.analysis_checkpoint = self.store.checkpoint(row)

                def save_analysis_checkpoint(data):
                    guard()
                    if not self.store.save_checkpoint(row, data):
                        raise Stopped

                g.save_analysis_checkpoint = save_analysis_checkpoint
                result = analyze(json.loads(row['payload']), owner, previous, memory, step, cancelled, guard)
                if not _authorized(owner):
                    self.store.clear_checkpoint(row)
                    raise ValueError('分析权限已变更，结果未保存。')
                self.store.advance(row, result['status'], steps, result)
            except Stopped:
                return
            except ValueError as exc:
                self.store.advance(row, 'failed', steps, {'answer': str(exc)})
            except Exception as exc:
                self.app.logger.error('分析未完成 %s (%s)', key, type(exc).__name__)
                self.store.advance(row, 'failed', steps, {'answer': '本次分析未完成，请核对数据源或稍后继续。'})

    def check_watches(self):
        """只检查最新已结束自然月。数据尚未到达时保留订阅，下一次检查再尝试。"""
        end = today().replace(day=1) - timedelta(days=1)
        month = end.replace(day=1)
        start = (month - timedelta(days=1)).replace(day=1)
        self.store.expire()
        count = 0
        for row in self.store.watches():
            try:
                owner = row['owner']
                if not _authorized(owner):
                    continue
                plan = json.loads(row['result'])['plan']
                if plan['end'] >= end.isoformat():
                    continue
                last = self.store.last_check(owner, row['id'], month.isoformat())
                if last and last['status'] in ('queued', 'running'):
                    continue
                # 同一月份允许迟到记录产生修订，保持旧报告可复核。只对可见汇总取指纹。
                with snapshot(self.app.config['DATABASE_PATH']) as conn:
                    observations = [query_metric(conn, key, start.isoformat(), end.isoformat(),
                                                 plan['departments'], 'month', plan['by_department'],
                                                 check_scope=plan.get('allow_breakdown', True))
                                    for key in plan['metrics']]
                if any(not any(r['period'] == month.strftime('%Y-%m') and r['value'] is not None
                               for r in result['rows']) for result in observations):
                    continue
                for result in observations:
                    # 只在可比性改变时引发修订，不因集合顺序或新增内部字段重发完整月份。
                    if scope_changed(result):
                        result['scope_changed'] = True
                    if has_unidentified_scope(result):
                        result['scope_unidentified'] = True
                    result.pop('scope_members', None)
                version = sha256(encode(observations).encode()).hexdigest()
                if last and json.loads(last['payload']).get('_version') == version:
                    if last['status'] == 'failed' and last['attempt'] < 2:
                        self.run(self.store.change(owner, last['id'], 'resume'))
                    continue
                plan.update(start=month.isoformat(), end=end.isoformat(), grain='month',
                            comparison='mom', investigate=False, ranking=False)
                kind = '月度跟踪修订' if last else '月度跟踪'
                payload = dict(message=f"{kind} · {month:%Y-%m} 与上月对比", chat_id=row['chat'],
                               _plan=plan, _version=version)
                key = f"watch:{row['id']}:{month:%Y-%m}:" + (last['id'] if last else 'initial')
                task, fresh = self.store.create(owner, key, payload, row['id'])
                if fresh:
                    self.run(task)
                    count += 1
            except (Conflict, LookupError, MetricError):
                continue
            except Exception as exc:
                self.app.logger.warning('跟踪检查失败 %s (%s)', row['id'], type(exc).__name__)
        return count

    def start_clock(self):
        interval = self.app.config['ANALYSIS_WATCH_INTERVAL']
        if not interval or self.app.testing:
            return

        def periodic():
            while True:
                time.sleep(max(60, interval))
                with self.app.app_context():
                    try:
                        self.check_watches()
                    except Exception as exc:
                        self.app.logger.warning('月度检查未完成 (%s)', type(exc).__name__)

        with self.lock:
            if self.clock is None:
                self.clock = threading.Thread(target=periodic, daemon=True, name='analysis-watch')
                self.clock.start()


def install_tasks(app):
    tasks = app.extensions['analysis_tasks'] = AnalysisTasks(app)

    # 多个工作进程启动时通过数据库条件更新领取，已由其他进程领取的任务不可重复执行。
    if not app.testing:
        for row in tasks.store.queued():
            tasks.pool.submit(tasks.run, row)
        if tasks.store.watches():
            tasks.start_clock()

    @app.cli.command('check-watches')
    def check_watches():
        """执行一次本地月度跟踪检查。"""
        import click
        click.echo(f'已创建 {tasks.check_watches()} 条月度跟踪任务，结果见原对话。')

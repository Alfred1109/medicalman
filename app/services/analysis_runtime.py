"""每条分析请求共享的运行预算。保留阶段、用时和用量，不保存模型原文。"""
import time

from . import react_gateway


class AnalysisRuntime:
    def __init__(self, config, mode, cancelled, guard):
        self.started = time.monotonic()
        self.deadline = self.started + config['ANALYSIS_REACT_SECONDS']
        self.model = react_gateway.model_name(config)
        self.enabled = mode != 'off' and config['ANALYSIS_REACT_ENABLED']
        self.assist = self.enabled and config['ANALYSIS_ASSIST_ENABLED']
        self.cancelled = cancelled or (lambda: False)
        self.guard = guard or (lambda: None)
        self.events = []
        self.remaining = config['ANALYSIS_REACT_ROUNDS']
        self.available = True

    def call(self, label, fn, *args):
        self.guard()
        if not self.enabled or not self.available:
            raise react_gateway.DecisionError('unavailable')
        if time.monotonic() >= self.deadline:
            raise react_gateway.DecisionError('timeout')
        event = dict(label=label, status='ok')
        self.events.append(event)
        token = react_gateway.usage.set(event)
        started = time.monotonic()
        try:
            value = fn(self.model, *args, self.deadline, self.cancelled)
            self.guard()
            if time.monotonic() >= self.deadline:
                raise react_gateway.DecisionError('timeout')
            return value
        except react_gateway.DecisionError as exc:
            event['status'] = exc.code
            if exc.code == 'unavailable':
                self.available = False
            raise
        finally:
            event['elapsed_ms'] = round((time.monotonic() - started) * 1000)
            react_gateway.usage.reset(token)

    def summary(self):
        summary = dict(events=self.events, model_calls=len(self.events),
                       elapsed_ms=round((time.monotonic() - self.started) * 1000))
        for key in ('input_tokens', 'output_tokens'):
            if self.events and all(key in e for e in self.events):
                summary[key] = sum(e[key] for e in self.events)
        return summary


def _fingerprint(value):
    import hashlib
    import json
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False, ensure_ascii=False,
                                     separators=(',', ':')).encode()).hexdigest()


class InvestigationProgress:
    """只续用已完成的动作选择。数据、权限、当前菜单与每一步的证据都重新核对。"""
    def __init__(self, config, clock, checkpoint, save):
        self.save = save
        self.path = config['DATABASE_PATH']
        self.day = clock
        self.groups = {}
        if isinstance(checkpoint, dict) and checkpoint.get('version') == 1:
            try:
                old_day = clock.fromisoformat(checkpoint['day'])
                if old_day <= clock and isinstance(checkpoint['groups'], dict):
                    self.day = old_day
                    self.groups = checkpoint['groups']
            except (KeyError, TypeError, ValueError):
                pass

    def _version(self):
        from pathlib import Path
        # data_version 只在同一连接内有意义。恢复跨连接时还需核对文件及 WAL。
        files = []
        for path in (Path(self.path), Path(str(self.path) + '-wal')):
            try:
                info = path.stat()
                files.append([info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns])
            except FileNotFoundError:
                files.append(None)
        return files

    def begin(self, plan, work):
        self.key = _fingerprint(plan)
        old = self.groups.get(self.key)
        token = _fingerprint([self._version(), work])
        self.group = self.groups[self.key] = dict(token=token, decisions=[])
        if isinstance(old, dict) and old.get('token') == token and isinstance(old.get('decisions'), list):
            return list(old['decisions'][:10]), False
        self.flush()
        return [], bool(old)

    def remember(self, action, work):
        stamped = [action, _fingerprint(work)]
        self.group['decisions'].append(stamped)
        self.flush()
        return stamped

    def flush(self):
        if self.save:
            self.save(dict(version=1, day=self.day.isoformat(), groups=self.groups))

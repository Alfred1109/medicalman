"""数据库读边界。只读连接、已知业务列和有限的分析操作。"""
from contextlib import contextmanager
from pathlib import Path
import sqlite3
import time

from flask import current_app


@contextmanager
def snapshot(path, cancelled=None, timeout=15):
    """同一次调查及其对照查询使用同一个 SQLite 读快照。"""
    uri = Path(path).resolve().as_uri() + '?mode=ro'
    conn = sqlite3.connect(uri, uri=True, timeout=3)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only = ON')
        conn.execute('PRAGMA trusted_schema = OFF')
        conn.execute('BEGIN')
        deadline = time.monotonic() + timeout
        conn.set_progress_handler(lambda: time.monotonic() > deadline or
                                  bool(cancelled and cancelled()), 20000)
        yield conn
    finally:
        conn.close()


def analysis_connection():
    return snapshot(current_app.config['DATABASE_PATH'])


# 只给旧版自由查询入口开放汇总所需字段，排除个人标识、诊断、备注和系统表。
_COLUMNS = {
    "visits": "date visit_date visit_type department",
    "admissions": "admission_date discharge_date length_of_stay department status",
    "surgeries": "surgery_date department status duration surgery_type",
    "revenue": "date revenue_type amount department",
    "finance_summary": "date type amount",
    "department_revenue": "date department outpatient_income inpatient_income drug_income material_income examination_income surgery_income other_income total_income",
    "department_workload": "date department outpatient_count inpatient_count surgery_count emergency_count consultation_count total_count",
    "门诊量": "科室 专科 日期 数量",
    "目标值": "科室 专科 年 月 目标值",
}
_ALLOWED = {table: set(names.split()) | {''} for table, names in _COLUMNS.items()}
_FUNCTIONS = set("count sum max min avg round coalesce nullif ifnull cast abs date datetime strftime substr trim lower upper length total rank dense_rank row_number lag lead".split())


def _authorize(action, table, column, db, cause):
    if action == sqlite3.SQLITE_SELECT:
        return sqlite3.SQLITE_OK
    # COUNT(*) 不读取具体列，SQLite 回调会传 (table, '', None)。
    if action == sqlite3.SQLITE_READ and db is None and column == '' and table in _ALLOWED:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ and db == "main" and column in _ALLOWED.get(table, ()):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION and (column or '').lower() in _FUNCTIONS:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def read_query(sql, params=()):
    if not isinstance(sql, str) or len(sql) > 12000 or not sql.strip():
        raise ValueError('请输入有效的查询。')
    try:
        with snapshot(current_app.config['DATABASE_PATH'], timeout=4) as conn:
            conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 100000)
            conn.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 64)
            conn.set_authorizer(_authorize)
            rows = conn.execute(sql, params).fetchmany(2001)
            if len(rows) > 2000:
                raise ValueError('结果超过 2000 行，请缩小范围或先汇总。')
            return [dict(row) for row in rows]
    except sqlite3.Error as exc:
        raise ValueError('查询未完成，请核对授权字段、语法和分析范围。') from exc

"""演示生成器只操作隔离临时库，所有数据均为合成数据。"""
import importlib.util
from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from flask import Flask, current_app
import numpy  # 预先加载扩展模块，避免临时 sys.modules 补丁卸载它们。
import pandas


@contextmanager
def temporary_connection():
    conn = sqlite3.connect(current_app.config['DATABASE_PATH'])
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def load_generator():
    database = types.ModuleType('app.utils.database')
    database.get_db_connection = temporary_connection
    config = types.ModuleType('app.config')
    config.config = object()
    spec = importlib.util.spec_from_file_location(
        'isolated_demo_generator', Path(__file__).resolve().parents[1] / 'app/utils/demo_data_generator.py')
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {'app': types.ModuleType('app'),
                                  'app.utils': types.ModuleType('app.utils'),
                                  'app.utils.database': database, 'app.config': config}):
        spec.loader.exec_module(module)
    return module.DemoDataGenerator


class DemoGenerationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        instance = Path(self.temp.name)
        (instance / 'demo').mkdir()
        self.path = instance / 'demo' / 'demonstration.sqlite3'
        self.app = Flask(__name__, instance_path=str(instance))
        self.app.config.update(DEMO_MODE=True, DATABASE_PATH=str(self.path))
        self.context = self.app.app_context()
        self.context.push()
        self.addCleanup(self.context.pop)
        self.generator = load_generator()

    def test_individual_generators_reject_non_demo_or_unrelated_database(self):
        self.app.config['DEMO_MODE'] = False
        with self.assertRaises(RuntimeError):
            self.generator.create_department_workload_table()
        self.app.config.update(DEMO_MODE=True, DATABASE_PATH=str(self.path.parent / 'other.sqlite3'))
        with self.assertRaises(RuntimeError):
            self.generator.initialize_department_analysis_data()
        self.assertFalse(self.path.exists())

    def test_repeat_preserves_existing_partial_table(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute('CREATE TABLE department_workload (marker TEXT)')
            conn.execute("INSERT INTO department_workload VALUES ('保留')")
        self.generator.create_department_workload_table()
        self.generator.create_department_workload_table()
        with closing(sqlite3.connect(self.path)) as conn, conn:
            self.assertEqual(conn.execute('SELECT marker FROM department_workload').fetchall(), [('保留',)])

    def test_insert_failure_propagates_and_does_not_report_success(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute('CREATE TABLE department_workload (marker TEXT)')
        with self.assertRaises(sqlite3.OperationalError):
            self.generator.initialize_department_analysis_data()
        with closing(sqlite3.connect(self.path)) as conn, conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM department_workload').fetchone()[0], 0)

    def test_dashboard_failure_propagates(self):
        dashboard = types.ModuleType('app.routes.dashboard_routes')
        dashboard.initialize_demo_data = lambda: False
        with patch.dict(sys.modules, {'app.routes': types.ModuleType('app.routes'),
                                      'app.routes.dashboard_routes': dashboard}):
            with self.assertRaisesRegex(RuntimeError, '仪表盘'):
                self.generator.initialize_all_demo_data()

    def test_first_and_second_run_keep_rows(self):
        self.generator.initialize_department_analysis_data()
        with closing(sqlite3.connect(self.path)) as conn, conn:
            before = {table: conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
                      for table in ('department_workload', 'department_efficiency',
                                    'department_resources', 'department_revenue')}
        self.assertTrue(all(before.values()))
        self.generator.initialize_department_analysis_data()
        with closing(sqlite3.connect(self.path)) as conn, conn:
            after = {table: conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] for table in before}
        self.assertEqual(before, after)


if __name__ == '__main__':
    unittest.main()

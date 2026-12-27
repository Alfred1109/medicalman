"""Transaction tests using synthetic data and a disposable SQLite file only."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import sqlite3
import tempfile
from threading import Barrier
import unittest
from pathlib import Path

from app.services import intake
from app.services.intake_schema import SOURCES, parse_rows


class IntakeTransactionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'test.sqlite'
        with sqlite3.connect(self.path) as conn:
            conn.execute('CREATE TABLE users (id INTEGER PRIMARY KEY, role TEXT NOT NULL)')
            conn.executemany('INSERT INTO users VALUES (?, ?)', [(1, 'admin'), (2, 'admin'), (3, 'analyst')])

    def query(self, sql, args=()):
        with sqlite3.connect(self.path) as conn:
            return conn.execute(sql, args).fetchall()

    def signature(self, key):
        with sqlite3.connect(self.path) as conn:
            return intake.layout(conn, key)[0]

    def parse(self, key, rows):
        sheet = [(1, SOURCES[key].headers)] + [(i + 2, row) for i, row in enumerate(rows)]
        records, issues = parse_rows(key, sheet)
        self.assertEqual(issues, [])
        return records

    def revenue(self, *rows):
        return self.parse('revenue', list(rows))

    def commit(self, key, records, tag, expected, actor=1):
        fingerprint = sha256(tag.encode()).hexdigest()
        return intake.commit_batch(self.path, key, actor, fingerprint, records, expected)

    def correction(self, amount, revision='1'):
        return {'revision': revision, 'reason': '核对后更正', 'date': '2026-01-01',
                'department': '内科', 'revenue_type': '门诊', 'amount': str(amount)}

    def test_unstable_rowid_never_used_for_corrections(self):
        for prefix in ('', 'id INTEGER PRIMARY KEY DESC,', 'id TEXT PRIMARY KEY,'):
            with self.subTest(prefix=prefix), sqlite3.connect(':memory:') as conn:
                conn.execute(f'CREATE TABLE revenue ({prefix} date TEXT, department TEXT, '
                             'revenue_type TEXT, amount REAL)')
                with self.assertRaisesRegex(intake.Conflict, '稳定'):
                    intake.layout(conn, 'revenue')

    def test_mid_batch_check_failure_rolls_back_rows_and_created_logs(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute('''CREATE TABLE revenue (id INTEGER PRIMARY KEY, revenue_id TEXT UNIQUE,
                date TEXT NOT NULL, department TEXT NOT NULL, revenue_type TEXT NOT NULL,
                amount REAL NOT NULL CHECK (amount < 100))''')
        signature = self.signature('revenue')
        records = self.revenue(['a', '2026-01-01', '内科', '门诊', '10'],
                               ['b', '2026-01-01', '内科', '门诊', '100'])
        with self.assertRaises(intake.Conflict):
            self.commit('revenue', records, 'check', signature)
        self.assertEqual(self.query('SELECT count(*) FROM revenue'), [(0,)])
        self.assertEqual(self.query("SELECT name FROM sqlite_schema WHERE name LIKE '_intake_%'"), [])

    def test_replace_conflict_policy_does_not_replace_existing_row(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute('''CREATE TABLE revenue (id INTEGER PRIMARY KEY, revenue_id TEXT,
                date TEXT NOT NULL, department TEXT NOT NULL, revenue_type TEXT NOT NULL,
                amount REAL NOT NULL, UNIQUE(date, department) ON CONFLICT REPLACE)''')
            conn.execute("INSERT INTO revenue VALUES (1,'old','2026-01-01','内科','原记录',10)")
        records = self.revenue(['new', '2026-01-01', '内科', '门诊', '20'])
        with self.assertRaises(intake.Conflict):
            self.commit('revenue', records, 'replace', self.signature('revenue'))
        self.assertEqual(self.query('SELECT id,revenue_id,revenue_type,amount FROM revenue'), [(1, 'old', '原记录', 10.0)])
        self.assertEqual(self.query("SELECT name FROM sqlite_schema WHERE name LIKE '_intake_%'"), [])

    def test_concurrent_identical_commit_is_idempotent(self):
        records = self.revenue(['a', '2026-01-01', '内科', '门诊', '10'])
        gate = Barrier(2)
        def write():
            gate.wait(timeout=5)
            return self.commit('revenue', records, 'same file', None)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: write(), range(2)))
        self.assertEqual(results, [1, 1])
        self.assertEqual(self.query('SELECT count(*) FROM revenue'), [(1,)])
        self.assertEqual(self.query('SELECT count(*) FROM _intake_batches'), [(1,)])
        self.assertEqual(self.query('SELECT count(*) FROM _intake_records'), [(1,)])

    def test_different_files_partially_overlapping_are_atomic(self):
        first = self.revenue(['a', '2026-01-01', '内科', '门诊', '10'])
        self.assertEqual(self.commit('revenue', first, 'file one', None), 1)
        second = self.revenue(['b', '2026-01-01', '内科', '门诊', '20'],
                              ['a', '2026-01-01', '内科', '门诊', '10'])
        with self.assertRaises(intake.Conflict):
            self.commit('revenue', second, 'file two', self.signature('revenue'))
        self.assertEqual(self.query('SELECT revenue_id FROM revenue'), [('a',)])
        self.assertEqual(self.query('SELECT count(*) FROM _intake_batches'), [(1,)])

    def test_two_admins_cannot_correct_same_old_revision(self):
        records = self.revenue(['a', '2026-01-01', '内科', '门诊', '10'])
        self.commit('revenue', records, 'file', None)
        gate = Barrier(2)
        def correct(pair):
            actor, amount = pair
            gate.wait(timeout=5)
            try:
                intake.correct_record(self.path, 'revenue', actor, 1, self.correction(amount))
                return 'ok'
            except intake.Conflict:
                return 'conflict'
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(correct, [(1, 20), (2, 30)]))
        self.assertCountEqual(results, ['ok', 'conflict'])
        self.assertIn(self.query('SELECT amount FROM revenue')[0][0], (20, 30))
        self.assertEqual(self.query('SELECT revision FROM _intake_records'), [(2,)])
        self.assertEqual(self.query('SELECT count(*) FROM _intake_changes'), [(1,)])

    def test_external_change_and_role_revocation_block_correction(self):
        records = self.revenue(['a', '2026-01-01', '内科', '门诊', '10'])
        self.commit('revenue', records, 'file', None)
        with sqlite3.connect(self.path) as conn:
            conn.execute('UPDATE revenue SET amount=99 WHERE id=1')
        with self.assertRaises(intake.Conflict):
            intake.correct_record(self.path, 'revenue', 1, 1, self.correction(20))
        with sqlite3.connect(self.path) as conn:
            conn.execute('UPDATE revenue SET amount=10 WHERE id=1')
            conn.execute("UPDATE users SET role='analyst' WHERE id=1")
        with self.assertRaises(PermissionError):
            intake.correct_record(self.path, 'revenue', 1, 1, self.correction(20))
        with self.assertRaises(PermissionError):
            self.commit('revenue', records, 'file', self.signature('revenue'), actor=1)
        self.assertEqual(self.query('SELECT revision FROM _intake_records'), [(1,)])
        self.assertEqual(self.query('SELECT count(*) FROM _intake_changes'), [(0,)])

    def test_target_duplicate_within_batch_existing_and_correction(self):
        duplicate = self.parse('目标值', [['a', '2026', '1', '内科', '普通', '10'],
                                      ['b', '2026', '01', '内科', '普通', '20']])
        with self.assertRaises(intake.Conflict):
            self.commit('目标值', duplicate, 'duplicate', None)
        self.assertEqual(self.query("SELECT name FROM sqlite_schema WHERE name IN ('目标值','_intake_batches')"), [])
        initial = self.parse('目标值', [['a', '2026', '1', '内科', '普通', '10'],
                                    ['b', '2026', '1', '外科', '普通', '20']])
        self.commit('目标值', initial, 'initial', None)
        with self.assertRaises(intake.Conflict):
            self.commit('目标值', self.parse('目标值', [['c', '2026', '01', '内科', '普通', '30']]),
                        'existing target', self.signature('目标值'))
        form = {'revision': '1', 'reason': '核对后更正', '年': '2026', '月': '1',
                '科室': '内科', '专科': '普通', '目标值': '30'}
        with self.assertRaises(intake.Conflict):
            intake.correct_record(self.path, '目标值', 2, 2, form)
        self.assertEqual(self.query('SELECT count(*) FROM 目标值'), [(2,)])
        self.assertEqual(self.query('SELECT revision FROM _intake_records ORDER BY id'), [(1,), (1,)])
        self.assertEqual(self.query('SELECT count(*) FROM _intake_changes'), [(0,)])


if __name__ == '__main__':
    unittest.main()

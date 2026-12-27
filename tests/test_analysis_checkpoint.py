"""Progress checkpoints use isolated databases and cannot revive stale attempts."""
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from flask import g

from app import create_app, db
from app.models.user import User
from app.services.analysis_store import AnalysisStore, Conflict


class CheckpointStoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = AnalysisStore(self.directory.name)

    def create(self, number, chat=None, owner=1):
        payload = {'message': f'question {number}', 'chat_id': chat}
        return self.store.create(owner, f'request-{number}', payload)[0]

    def test_restart_cancel_resume_stale_worker_and_completion(self):
        row = self.create(1)
        self.assertTrue(self.store.advance(row, 'running', []))
        data = {'plan': {'start': '2026-11-01'}, 'actions': ['coverage:revenue'], 'digest': 'abc'}
        self.assertTrue(self.store.save_checkpoint(row, data))
        self.store.change(1, row['id'], 'cancel')
        self.assertFalse(self.store.save_checkpoint(row, {'stale': True}))
        resumed = self.store.change(1, row['id'], 'resume')
        self.assertTrue(self.store.advance(resumed, 'running', []))
        reopened = AnalysisStore(self.directory.name)
        self.assertEqual(reopened.checkpoint(resumed), data)
        self.assertFalse(reopened.save_checkpoint(row, {'stale': True}))
        reopened.clear_checkpoint(row)
        self.assertEqual(reopened.checkpoint(resumed), data)
        self.assertTrue(reopened.advance(resumed, 'completed', ['done'], {'answer': 'done'}))
        with reopened.connection() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM investigation_checkpoints').fetchone()[0], 0)

    def test_duplicate_requests_owner_expiry_and_deletion(self):
        row = self.create(1)
        self.assertTrue(self.store.advance(row, 'running', []))
        self.assertTrue(self.store.save_checkpoint(row, {'digest': 'a'}))
        duplicate, fresh = self.store.create(1, 'request-1', {'message': 'question 1', 'chat_id': None})
        self.assertFalse(fresh)
        self.assertEqual(duplicate['id'], row['id'])
        with self.assertRaises(Conflict):
            self.store.create(1, 'request-1', {'message': 'different'})
        with self.assertRaises(LookupError):
            self.store.get(2, row['id'])
        with self.store.connection(True) as conn:
            conn.execute('UPDATE runs SET lease=? WHERE id=?', (time.time()-1, row['id']))
        self.assertFalse(self.store.save_checkpoint(row, {'digest': 'late'}))
        self.assertFalse(self.store.advance(row, 'completed', ['late'], {'answer': 'late'}))
        self.assertEqual(self.store.get(1, row['id'])['status'], 'failed')
        next_attempt = self.store.change(1, row['id'], 'resume')
        self.assertTrue(self.store.advance(next_attempt, 'running', []))
        self.assertEqual(self.store.checkpoint(next_attempt), {'digest': 'a'})
        self.store.change(1, row['id'], 'cancel')
        self.store.remove_chat(1, row['chat'])
        with self.store.connection() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM investigation_checkpoints').fetchone()[0], 0)

    def test_checkpoint_binds_payload_and_enforces_format(self):
        row = self.create(1)
        self.assertTrue(self.store.advance(row, 'running', []))
        for data in ([], {'value': float('nan')}, {'value': 'x'*65537}):
            with self.subTest(data=type(data).__name__), self.assertRaises(ValueError):
                self.store.save_checkpoint(row, data)
        self.assertTrue(self.store.save_checkpoint(row, {'digest': 'a'}))
        with self.store.connection(True) as conn:
            conn.execute('UPDATE runs SET payload=? WHERE id=?', ('{"message":"altered"}', row['id']))
        self.assertIsNone(self.store.checkpoint(row))

    def test_history_excludes_bad_plans_and_stops_at_incorrect_feedback(self):
        chat = None
        rows = []
        for i in range(9):
            row = self.create(i, chat)
            chat = row['chat']
            rows.append(row)
            self.assertTrue(self.store.advance(row, 'running', []))
            result = {'answer': 'done', 'plan': {'number': i, 'clarification': ''}}
            self.assertTrue(self.store.advance(row, 'completed', ['done'], result))
        row = self.create(10, chat)
        self.assertEqual([p['number'] for p in self.store.context_history(1, row['id'])], list(range(3, 9)))
        self.store.change(1, rows[5]['id'], 'feedback', 'incorrect')
        self.assertEqual([p['number'] for p in self.store.context_history(1, row['id'])], [6, 7, 8])
        with self.assertRaises(LookupError):
            self.store.context_history(2, row['id'])


class CheckpointTaskTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        root = Path(self.directory.name)
        self.app = create_app('testing', {'DATABASE_PATH': str(root/'synthetic.db'),
            'SESSION_FILE_DIR': str(root/'sessions'), 'WTF_CSRF_ENABLED': False})
        self.tasks = self.app.extensions['analysis_tasks']
        with self.app.app_context():
            db.session.add(User('analyst', 'test@example.invalid', role='analyst'))
            db.session.commit()

    def tearDown(self):
        self.tasks.pool.shutdown(wait=True)
        with self.app.app_context():
            db.engine.dispose()
        self.directory.cleanup()

    def test_callbacks_restore_checkpoint_and_clear_on_success(self):
        seen = []
        def analyze(payload, owner, previous, memory, step, cancelled, guard):
            seen.append((g.analysis_checkpoint, g.analysis_history))
            if len(seen) == 1:
                g.save_analysis_checkpoint({'actions': ['coverage:revenue'], 'digest': '123'})
                raise ValueError('可恢复的失败')
            self.assertEqual(g.analysis_checkpoint, {'actions': ['coverage:revenue'], 'digest': '123'})
            return {'status': 'completed', 'answer': 'done', 'plan': {'clarification': ''}}
        with patch('app.services.analysis_tasks.analyze', side_effect=analyze):
            first = self.tasks.submit(1, 'request', {'message': '收入'}, False)
            self.assertEqual(first['status'], 'failed')
            self.tasks.change(1, first['run_id'], 'resume')
            for _ in range(100):
                row = self.tasks.store.get(1, first['run_id'])
                if row['status'] not in ('queued', 'running'):
                    break
                time.sleep(.02)
            self.assertEqual(row['status'], 'completed')
        self.assertEqual(seen[0], (None, []))
        with self.tasks.store.connection() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM investigation_checkpoints').fetchone()[0], 0)

    def test_revocation_clears_unfinished_checkpoint(self):
        def analyze(payload, owner, previous, memory, step, cancelled, guard):
            g.save_analysis_checkpoint({'actions': ['coverage:revenue'], 'digest': '123'})
            user = db.session.get(User, owner)
            user.role = 'user'
            db.session.commit()
            guard()
        with patch('app.services.analysis_tasks.analyze', side_effect=analyze):
            result = self.tasks.submit(1, 'revoked', {'message': '收入'}, False)
        self.assertEqual(result['status'], 'failed')
        with self.tasks.store.connection() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM investigation_checkpoints').fetchone()[0], 0)


if __name__ == '__main__':
    unittest.main()

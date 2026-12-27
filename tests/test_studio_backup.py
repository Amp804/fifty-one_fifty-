"""Exercise backup automation against disposable organization stores only."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from dataclasses import asdict, replace
from pathlib import Path
import hashlib
import sqlite3
import threading
import unittest
from unittest.mock import patch

from library_manager import studio_backup as backup, studio_organization as org, studio_people
from tests import test_studio_organization as fixture


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture.WorkspaceTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.ws = self.fixture.ws
        self.root = org.ROOT.parent / 'disposable-archive'
        patcher = patch.object(backup, 'ARCHIVE', self.root)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.call = self.fixture.call

    def test_manual_dedup_review_restore_and_corruption(self):
        first = self.call('backup/now', 'POST')
        key = first['outcome']['primary']
        self.assertTrue(first['outcome']['created'])
        self.assertFalse(self.call('backup/now', 'POST')['outcome']['created'])
        self.assertEqual(self.call('backup/review/' + key, 'POST')['id'], key)
        self.call('people-edit', 'POST', dict(display_name='Later'))
        newer = self.call('backup/now', 'POST')
        self.assertNotEqual(newer['outcome']['primary'], key)
        with self.assertRaisesRegex(RuntimeError, 'confirm'):
            backup.restore(key, '')
        self.assertEqual(org.selected_workspace().database, self.ws.database)
        backup.restore(key, key)
        self.assertNotEqual(org.selected_workspace().database, self.ws.database)
        self.assertTrue(self.ws.database.exists())
        org.activate(self.fixture.config)
        self.assertEqual(self.call('people-edit')['items'], [])
        self.assertFalse(backup.run_backup()['outcome']['created'])
        path = backup.namespace(self.root, self.ws) / key / 'organization.sqlite'
        with path.open('ab') as file:
            file.write(b'corrupt')
        with self.assertRaisesRegex(RuntimeError, 'checksum'):
            backup.restore(key, key)
        self.assertEqual(self.fixture.original, hashlib.sha256(self.fixture.catalog.read_bytes()).digest())

    def test_interruption_unavailable_archive_and_failed_verification(self):
        first = backup.run_backup()
        self.call('people-edit', 'POST', dict(display_name='Changed'))
        def interrupted(source, path):
            path.write_bytes(b'partial')
            raise InterruptedError('interrupted')
        with patch.object(org, 'copy_to', side_effect=interrupted):
            self.assertIn('interrupted', backup.run_backup()['error'])
        self.assertEqual(len(backup.records(self.root, self.ws)), 1)
        self.assertEqual(backup.review_restore(first['outcome']['primary'])[2]['id'], first['outcome']['primary'])
        with patch.object(org, 'verify', side_effect=sqlite3.DatabaseError('integrity check failed')):
            self.assertIn('integrity check failed', backup.run_backup()['error'])
        unavailable = self.root.parent / 'not-a-directory'
        unavailable.touch()
        with patch.object(backup, 'ARCHIVE', unavailable):
            fail = backup.run_backup()
            self.assertIn('Primary backup failed', fail['error'])
            self.assertEqual(fail['last_success'], first['last_success'])

    def test_concurrent_snapshot_and_write(self):
        real_copy = org.copy_to
        finished = threading.Event()
        errors = []
        def edit():
            try:
                studio_people.create('organization', dict(display_name='Concurrent'))
            except Exception as exc:
                errors.append(exc)
            finally:
                finished.set()
        writer = threading.Thread(target=edit)
        def copy(source, path):
            writer.start()
            real_copy(source, path)
        with patch.object(org, 'copy_to', side_effect=copy):
            result = backup.run_backup()
        self.assertTrue(finished.wait(10))
        writer.join()
        self.assertEqual(errors, [])
        self.assertIsNone(result['error'])
        _, snap, _ = backup.review_restore(result['outcome']['primary'])
        with closing(org.open_archive(snap)) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM identities').fetchone()[0], 0)
        self.assertTrue(backup.run_backup()['outcome']['created'])

    def test_scheduler_retention_and_disposable_deletion(self):
        stop = threading.Event()
        attempts = []
        tick = [0]
        real_run = backup.run_backup
        def attempt():
            attempts.append(real_run()['outcome']['created'])
            if len(attempts) == 1:
                studio_people.create('organization', dict(display_name='Changed'))
            if len(attempts) == 3:
                stop.set()
        def clock():
            tick[0] += 3601
            return tick[0]
        # Patch only the scheduler's clock to leave SQLite's deadline independent.
        with patch.object(backup, 'time', type('Clock', (), {'monotonic': staticmethod(clock)})), patch.object(backup, 'run_backup', attempt):
            backup.scheduler(stop, poll_seconds=0)
        self.assertEqual(attempts, [True, True, False])
        settings = backup.Policy(recent=1, daily=0, weekly=0, monthly=0)
        backup.save_policy(asdict(settings))
        self.call('backup/now', 'POST')
        self.assertEqual(len(backup.records(self.root, self.ws)), 2)
        self.assertEqual(self.call('backup')['retention_candidates'], 1)
        unrelated = self.root / 'legacy.sqlite'
        unrelated.touch()
        (self.root / '.disposable-retention-test').write_text(self.ws.workspace_id)
        backup.prune_disposable(self.root, self.ws, settings)
        self.assertTrue(unrelated.exists())
        self.assertEqual(len(backup.records(self.root, self.ws)), 1)
        # Recent, daily, weekly and monthly representatives are selected as a union.
        base = datetime(2026, 12, 27, 14, tzinfo=timezone.utc)
        items = [dict(id=str(i), created_at=(base - timedelta(hours=h)).isoformat())
                 for i, h in enumerate((0, 1, 2, 24, 25, 168, 169, 744, 745))]
        candidates = backup.retention(items, backup.Policy(recent=2, daily=2, weekly=2, monthly=2))
        self.assertEqual([i['id'] for i in candidates], ['2', '4', '6', '8'])

    def test_secondary_requires_independent_disk_and_can_restore(self):
        secondary = self.root.parent / 'secondary'
        settings = backup.Policy(secondary=str(Path(r'K:\OrganizationArchive')))
        with patch.object(backup, 'disk_identity', return_value=(1, 'same')):
            with self.assertRaisesRegex(ValueError, 'separate physical disk'):
                backup.secondary_root(settings)
        with patch.object(backup, 'disk_identity', side_effect=[(2, 'other'), (1, 'source'), (1, 'source')]):
            self.assertEqual(backup.secondary_root(settings), Path(settings.secondary))
        with patch.object(backup, 'secondary_root', return_value=secondary):
            backup.save_policy(asdict(settings))
            result = backup.run_backup()
            self.assertIsNone(result['error'])
            key = result['outcome']['secondary']
            self.assertEqual(backup.review_restore(key, secondary=True)[2]['id'], key)
            backup.restore(key, key, secondary=True)
            self.assertFalse(backup.run_backup()['outcome']['secondary_created'])

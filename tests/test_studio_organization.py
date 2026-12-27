"""Real Studio services, disposable catalog and organization. Never use the configured library."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from library_manager import studio_organization as org, studio_people as people
from library_manager.api.studio import repository
from library_manager.config import load_config
from tools.create_studio_move_fixture import create_move_fixture
from tools.launch_studio_workspace import app_for


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        config = create_move_fixture(root / 'fixture', 6, checkpoint_version=2)
        data = json.loads(config.read_text())
        self.catalog = Path(data['database']['fixture_path'])
        self.assertTrue(self.catalog.resolve().is_relative_to(root.resolve()))
        data['database']['production_path'] = str(self.catalog)
        config.write_text(json.dumps(data))
        for guard in (patch.dict(os.environ, LIBRARY_MANAGER_CONFIG=str(config),
                                 LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE='1'),
                      patch.object(org, 'ROOT', root / 'organization'), patch.object(org, '_active', None)):
            guard.start()
            self.addCleanup(guard.stop)
        self.config = load_config()
        self.assertEqual(Path(self.config.database.production_path), self.catalog)
        self.original = hashlib.sha256(self.catalog.read_bytes()).digest()
        self.ws = org.activate(self.config)
        self.client = TestClient(app_for('organization')[0])
        self.addCleanup(self.client.close)
        self.uid = self.call('files')['items'][0]['asset_id']
        self.assertIsNotNone(self.uid)

    def call(self, path, method='GET', body=None, status=200, **params):
        response = self.client.request(method, '/studio/' + path, json=body,
                                       params={'profile': 'organization', **params})
        self.assertEqual(response.status_code, status, response.text[:400])
        if status == 200:
            return response.json()['data']

    def assign(self):
        person = self.call('people-edit', 'POST', dict(display_name='Example', favorite=True))
        key = person['person_uuid']
        self.call('people-edit/' + key + '/aliases', 'POST', dict(alias_text='Synthetic'))
        selection = dict(action='assign', status='confirmed', image_uuids=[self.uid], person_uuids=[key])
        digest = self.call('people-associations/preview', 'POST', selection)['preview_digest']
        payload = dict(selection=selection, preview_digest=digest)
        self.call('people-associations/apply', 'POST', payload)
        self.call('people-associations/apply', 'POST', payload, 409)
        self.call('image-classification', 'POST', dict(image_uuids=[self.uid], classification='sfw'))
        return key

    def test_real_routes_sparse_uuid_storage_and_live_collections(self):
        self.assertEqual(self.call('people')['items'], [])
        key = self.assign()
        self.assertEqual(self.call('people-edit', q='Synthetic')['items'][0]['aliases'][0]['alias_text'], 'Synthetic')
        self.assertEqual(self.call('people')['items'][0]['photo_count'], 1)
        self.assertEqual(self.call(f'people-associations/images/{self.uid}/people')['items'][0]['person_uuid'], key)
        self.assertEqual(self.call(f'people-associations/people/{key}/images')['confirmed_count'], 1)
        self.assertEqual(self.call('files', person_id=1)['items'][0]['people'][0]['canonical_label'], 'Example')
        self.assertEqual(self.call('files', classification='sfw')['items'][0]['asset_id'], self.uid)
        self.assertEqual(self.call('image-classification/' + self.uid)['classification'], 'sfw')
        def height(value):
            self.call('person-attributes/people/' + key, 'PUT',
                      dict(changes=[dict(key='height', state='known', value=value, unit='in')]))
        height(70)
        for target, kind in [('people', 'saved'), ('gallery', 'smart')]:
            attr = dict(target=target, person=dict(type='attribute', field='height', op='range', values=[175,185], unit='cm'))
            self.assertEqual(len(self.call('search/attributes', 'POST', attr)['items']), 1)
            body = dict(name='Example', kind=kind, definition=dict(target=target, attributes=attr), cover_uuid=self.uid)
            saved = self.call('saved-searches', 'POST', body)
            item = 'saved-searches/' + saved['search_uuid']
            self.assertEqual(len(self.call(item + '/run')['items']), 1)
        org.activate(self.config)
        self.assertEqual(self.call('saved-searches', kind='smart')['items'][0]['cover_file_id'], 1)
        height(60)
        self.assertEqual(self.call(item + '/run')['items'], [])
        self.call(item, 'DELETE', revision=1, confirm=True)
        self.assertEqual(len(self.call('files')['items']), 6)
        with closing(org.reader()) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM main.files').fetchone()[0], 1)
        self.assertEqual(self.original, hashlib.sha256(self.catalog.read_bytes()).digest())

    def test_profile_and_connection_boundaries(self):
        for route in ('people-edit/migrate', 'file-operations/apply', 'library-scans', 'search/analyze'):
            self.call(route, 'POST', {}, 403)
        self.call('people-edit', 'POST', {}, 403, profile='production')
        self.call('people-edit', 'POST', {}, 403, profile='fixture')
        with TestClient(app_for('production')[0]) as client:
            self.assertEqual(client.post('/studio/people-edit?profile=production', json={}).status_code, 403)
            self.assertEqual(client.get('/studio/files?profile=production').status_code, 200)
        with org.transaction() as conn:
            for sql in ('DELETE FROM catalog.files', 'PRAGMA catalog.user_version=2', "ATTACH ':memory:' AS extra"):
                with self.assertRaises(sqlite3.DatabaseError):
                    conn.execute(sql)
            conn.set_authorizer(None)
            self.assertNotIn('catalog', [row[1] for row in conn.execute('PRAGMA database_list')])
        with closing(org.reader()) as conn:
            self.assertEqual(conn.execute('PRAGMA query_only').fetchone()[0], 1)
            # Exercise the independent URI protection against the disposable catalog.
            conn.execute('PRAGMA query_only=OFF')
            with self.assertRaisesRegex(sqlite3.OperationalError, 'readonly'):
                conn.execute('UPDATE catalog.identities SET canonical_label=NULL')
        self.assertTrue(org.catalog_view().is_query_only())
        with closing(org.reader()) as conn:
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute('DELETE FROM identities')
        self.assertEqual(self.original, hashlib.sha256(self.catalog.read_bytes()).digest())
        with patch.object(org, '_active', None):
            with self.assertRaises(RuntimeError):
                people.create('organization', {})
        with patch.object(org, 'ROOT', self.catalog.parent):
            with self.assertRaises(RuntimeError):
                org.activate(self.config)

    def test_changed_location_missing_retired_and_conflicting_keys(self):
        key = self.assign()
        with closing(sqlite3.connect(self.catalog)) as conn:
            # Simulate a changed upstream snapshot in this disposable database only.
            triggers = conn.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' AND tbl_name IN ('files','asset_identities','asset_identity_retirements')").fetchall()
            for name, _ in triggers:
                conn.execute('DROP TRIGGER "' + name.replace('"', '""') + '"')
            conn.execute("UPDATE files SET relative_path='changed/example.jpg' WHERE file_id=1")
            for _, ddl in triggers:
                conn.execute(ddl)
            conn.commit()
            self.assertEqual(self.call('files', person_id=1)['items'][0]['asset_id'], self.uid)
            for name, _ in triggers:
                conn.execute('DROP TRIGGER "' + name.replace('"', '""') + '"')
            conn.execute('UPDATE files SET missing=1 WHERE file_id=1')
            conn.commit()
            self.assertEqual(org.reconcile()[0]['status'], 'unavailable')
            self.assertEqual(self.call('people')['items'][0]['photo_count'], 0)
            self.assertEqual(self.call('files', classification='sfw')['items'], [])
            conn.execute('UPDATE files SET missing=0 WHERE file_id=1')
            identity = conn.execute('SELECT * FROM asset_identities WHERE file_id=1').fetchone()
            conn.execute('DELETE FROM asset_identities WHERE file_id=1')
            conn.commit()
            self.assertEqual(org.reconcile()[0]['status'], 'missing UUID')
            conn.execute('INSERT INTO asset_identities VALUES (?,?,?,?,?)', identity)
            conn.execute('UPDATE asset_identities SET asset_id=? WHERE file_id=1', (str(uuid4()),))
            conn.commit()
            self.assertEqual(org.reconcile()[0]['status'], 'identity conflict')
            self.assertEqual(self.call('files', person_id=1)['items'], [])
            conn.execute('UPDATE asset_identities SET asset_id=? WHERE file_id=2', (self.uid,))
            conn.commit()
            self.assertEqual(org.reconcile()[0]['status'], 'identity conflict')
            self.call('image-classification', 'POST', dict(image_uuids=[self.uid], classification='nsfw'), 422)
            conn.execute('UPDATE asset_identities SET asset_id=? WHERE file_id=2', (str(uuid4()),))
            conn.execute('UPDATE asset_identities SET asset_id=? WHERE file_id=1', (self.uid,))
            conn.commit()
            self.assertEqual(self.call(f'people-associations/people/{key}/images')['confirmed_count'], 1)
            conn.execute('ALTER TABLE asset_identity_retirements RENAME TO old_retirements')
            conn.execute('CREATE TABLE asset_identity_retirements(asset_id TEXT PRIMARY KEY)')
            conn.execute('INSERT INTO asset_identity_retirements VALUES (?)', (self.uid,))
            conn.commit()
            self.assertEqual(org.reconcile()[0]['status'], 'retired')
            self.assertEqual(self.call('people')['items'][0]['photo_count'], 0)
        with closing(org.reader()) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM main.file_identity_links').fetchone()[0], 1)

    def test_concurrency_interruption_recovery_and_tamper(self):
        self.assign()
        with ThreadPoolExecutor(4) as pool:
            ids = list(pool.map(lambda i: people.create('organization', dict(display_name=str(i)))['person_uuid'], range(12)))
        self.assertEqual(len(set(ids)), 12)
        key = org.backup()
        org.recovery(key)
        child = """import os,sqlite3,sys
db=sqlite3.connect(sys.argv[1])
db.execute('PRAGMA cache_size=2')
db.execute('BEGIN IMMEDIATE')
db.execute("UPDATE identities SET canonical_label='interrupted',notes=zeroblob(32768)")
os._exit(7)"""
        self.assertEqual(subprocess.run([sys.executable, '-B', '-c', child, str(self.ws.database)]).returncode, 7)
        self.assertTrue(Path(str(self.ws.database) + '-journal').exists())
        org.activate(self.config)
        self.assertEqual(len(self.call('people-edit')['items']), 13)
        self.assertEqual(self.call('people-edit', q='interrupted')['items'], [])
        people.create('organization', dict(display_name='Later'))
        org.recovery(key, True)
        restored = org.activate(self.config)
        self.assertNotEqual(restored.database, self.ws.database)
        self.assertTrue(self.ws.database.exists())
        self.assertEqual(len(self.call('people-edit')['items']), 13)
        self.assertEqual(self.call('files', classification='sfw')['items'][0]['asset_id'], self.uid)
        with org.local('backup-' + key + '.sqlite').open('ab') as out:
            out.write(b'corrupt')
        with self.assertRaisesRegex(RuntimeError, 'checksum'):
            org.recovery(key, True)
        self.assertEqual(org.current(), restored)

    def test_unavailable_database_identity_and_redirection(self):
        self.assign()
        backup = org.backup()
        self.ws.database.rename(self.ws.database.with_suffix('.offline'))
        with self.assertRaises(RuntimeError):
            org.activate(self.config)
        self.assertFalse(self.ws.database.exists())
        os.link(self.catalog, self.ws.database)
        with self.assertRaises(RuntimeError):
            org.activate(self.config)
        self.ws.database.unlink()
        org.recovery(backup, True)
        org.activate(self.config)
        self.assertEqual(self.call('people')['items'][0]['photo_count'], 1)
        with closing(sqlite3.connect(self.catalog)) as conn:
            conn.execute('ALTER TABLE guarded_operation_checkpoint_installation RENAME TO prior_installation')
            conn.execute('CREATE TABLE guarded_operation_checkpoint_installation(database_instance_id TEXT)')
            conn.execute('INSERT INTO guarded_operation_checkpoint_installation VALUES (?)', (str(uuid4()),))
            conn.commit()
        with self.assertRaises(RuntimeError):
            people.create('organization', {})
        with self.assertRaises(RuntimeError):
            org.activate(self.config)

    def test_offline_backup_and_reviewed_reversal(self):
        key = self.assign()
        request = dict(action='remove', image_uuids=[self.uid], person_uuids=[key])
        digest = self.call('people-associations/preview', 'POST', request)['preview_digest']
        operation = self.call('people-associations/apply', 'POST', dict(selection=request, preview_digest=digest))
        self.assertEqual(self.call('people')['items'][0]['photo_count'], 0)
        self.call('people-associations/operations/' + operation['operation_id'] + '/reverse', 'POST')
        self.assertEqual(self.call('people')['items'][0]['photo_count'], 1)
        self.catalog.rename(self.catalog.with_suffix('.offline'))
        with self.assertRaises(OSError):
            people.create('organization', {})
        org._active = None
        backup = org.backup()
        org.recovery(backup, True)
        with closing(org.open_local(org.selected_workspace())) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM file_identity_links').fetchone()[0], 1)

    def test_sparse_gallery_plan(self):
        from library_manager.structured_attribute_search import Search, gallery_predicate
        self.assign()
        db = org.catalog_view()
        search = Search(target='gallery', person=dict(type='attribute', field='height', op='min', values=[150], unit='cm'))
        clause, args = gallery_predicate(db, search)
        with closing(sqlite3.connect(db.uri, uri=True)) as conn:
            db._prepare_connection(conn)
            for condition, params in [(clause, args), (
                    'f.file_id IN (SELECT file_id FROM studio_image_classifications WHERE classification=?)', ['sfw'])]:
                plan = [r[3] for r in conn.execute('EXPLAIN QUERY PLAN SELECT f.file_id FROM files f WHERE ' + condition, params)]
                self.assertFalse(any(row.startswith('SCAN f') for row in plan), plan)
                self.assertTrue(any('SEARCH f USING INTEGER PRIMARY KEY' in row for row in plan), plan)

    def test_batched_edit_list(self):
        for i in range(60):
            people.create('organization', dict(display_name=f'Example {i}'))
        statements = []
        reader = org.reader
        def traced():
            conn = reader()
            conn.set_trace_callback(statements.append)
            return conn
        with patch.object(org, 'reader', traced):
            for n in (1, 60):
                statements.clear()
                self.assertEqual(len(people.read('organization', 'list', limit=n)['items']), n)
                self.assertEqual(sum('FROM identity_aliases WHERE' in sql for sql in statements), 1)
        self.assertEqual(len(repository('organization').people(limit=60)['items']), 60)

from __future__ import annotations

from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID

from fastapi.testclient import TestClient
from library_manager.api.app import create_app
from tools.create_studio_move_fixture import create_move_fixture

from tests.studio_fixture_paths import PEOPLE_FIXTURE_AREA as AREA, people_fixture_environment

class FixturePeopleTests(unittest.TestCase):
    def setUp(self):
        AREA.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=AREA)
        self.root = Path(self.temp.name) / 'fixture'
        self.config = create_move_fixture(self.root, 6)
        self.db = self.root / 'studio_demo.sqlite'
        # Exercise the richer existing catalog shape as well as the demo's
        # minimal aliases table, without changing existing links or IDs.
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute('ALTER TABLE identities ADD COLUMN notes TEXT')
            conn.execute('ALTER TABLE identities ADD COLUMN created_at TEXT')
            conn.execute('ALTER TABLE identities ADD COLUMN updated_at TEXT')
            conn.execute('ALTER TABLE identity_aliases ADD COLUMN source_root TEXT')
            conn.execute("UPDATE identities SET notes='existing note' WHERE identity_id=1")
            conn.execute("UPDATE identity_aliases SET source_root='original' WHERE identity_id=1")
            self.links = conn.execute('SELECT * FROM file_identity_links ORDER BY rowid').fetchall()
            conn.commit()
        self.env = ExitStack()
        self.env.enter_context(people_fixture_environment({'LIBRARY_MANAGER_CONFIG':str(self.config),
            'LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE':'1', 'STUDIO_FIXTURE_OPERATIONS_ROOT':str(self.root),
            'STUDIO_ENABLE_FIXTURE_PEOPLE':'1', 'STUDIO_ENABLE_FIXTURE_FILE_OPERATIONS':'0'}))
        self.client = TestClient(create_app(studio_fixture=True))
        self.base = '/studio/people-edit'

    def tearDown(self):
        self.client.close()
        self.env.close()
        self.temp.cleanup()

    def call(self, method, path='', **kwargs):
        response = self.client.request(method, self.base + path + ('&' if '?' in path else '?') + 'profile=fixture', **kwargs)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()['data']

    def test_migration_identity_and_existing_reads(self):
        self.assertEqual(self.call('POST','/migrate')['migrated'],2)
        people = self.call('GET')['items']
        ids = [p['person_uuid'] for p in people]
        self.assertEqual(len(set(ids)),2)
        self.assertTrue(all(str(UUID(value)) == value for value in ids))
        self.assertEqual([p['identity_id'] for p in people], [1,2])
        self.assertEqual(people[0]['notes'],'existing note')
        self.assertEqual(self.call('POST','/migrate')['migrated'],0)
        self.assertEqual(ids, [p['person_uuid'] for p in self.call('GET')['items']])
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(self.links, conn.execute('SELECT * FROM file_identity_links ORDER BY rowid').fetchall())
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute('UPDATE identities SET person_uuid=NULL WHERE identity_id=1')
        old = self.client.get('/studio/people', params={'profile':'fixture'}).json()['data']['items']
        self.assertEqual([p['identity_id'] for p in old],[1,2])
        self.assertEqual(len(self.call('GET', '?q=shared%20alias')['items']),2)
        self.assertEqual(self.call('GET', '?q='+ids[0])['items'][0]['identity_id'],1)

    def test_edits_aliases_reverse_and_restart(self):
        self.call('POST','/migrate')
        person = self.call('POST', json={'display_name':None,'notes':'first','favorite':True})
        key = person['person_uuid']
        self.assertIsNone(person['display_name'])
        self.assertTrue(person['favorite'])
        self.call('POST', json={'display_name':'Same'})
        self.call('POST', json={'display_name':'Same'})
        self.assertEqual(len(self.call('GET','?q=Same')['items']),2)
        person = self.call('PATCH','/'+key, json={'display_name':'Same','pinned':True})
        self.assertTrue(person['pinned'])
        person = self.call('POST','/'+key+'/aliases',json={'alias_text':'Before'})
        alias_id = person['aliases'][0]['alias_id']
        person = self.call('PATCH',f'/{key}/aliases/{alias_id}',json={'alias_text':'After'})
        self.assertEqual(self.call('GET','?q=After')['items'][0]['person_uuid'],key)
        event = self.call('GET',f'/{key}/history')[0]['event_id']
        person = self.call('POST',f'/{key}/history/{event}/reverse')
        self.assertEqual(person['aliases'][0]['alias_text'],'Before')
        self.assertEqual(self.client.post(self.base+f'/{key}/history/{event}/reverse?profile=fixture').status_code,409)
        self.call('DELETE',f'/{key}/aliases/{alias_id}')
        self.assertEqual(self.call('GET','?q=Before')['items'],[])
        self.client.close()
        self.client = TestClient(create_app(studio_fixture=True))
        person = self.call('GET','/'+key)
        self.assertEqual(person['display_name'],'Same')
        self.assertEqual(person['aliases'],[])
        self.assertTrue(person['created_at'] and person['updated_at'])

    def test_reverse_existing_alias_preserves_source_and_detects_drift(self):
        self.call('POST','/migrate')
        person = self.call('GET','?q=alex_demo')['items'][0]
        key = person['person_uuid']
        alias_id = next(a['alias_id'] for a in person['aliases'] if a['alias_text'] == 'alex_demo')
        self.call('DELETE',f'/{key}/aliases/{alias_id}')
        event = self.call('GET',f'/{key}/history')[0]
        self.assertEqual(event['action'],'alias_remove')
        self.assertTrue(event['before']['aliases'])
        self.call('POST',f'/{key}/history/{event["event_id"]}/reverse')
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute('SELECT source_root FROM identity_aliases WHERE rowid=?', (alias_id,)).fetchone()[0], 'original')
        self.call('PATCH',f'/{key}',json={'notes':'new'})
        event = self.call('GET',f'/{key}/history')[0]['event_id']
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("UPDATE identities SET canonical_label='external change' WHERE identity_id=1")
            conn.commit()
        response = self.client.post(self.base+f'/{key}/history/{event}/reverse?profile=fixture')
        self.assertEqual(response.status_code,409)
    def test_existing_alias_primary_key_is_restored_on_reverse(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute('ALTER TABLE identity_aliases RENAME TO aliases_old')
            conn.execute('CREATE TABLE identity_aliases(alias_id INTEGER PRIMARY KEY, identity_id INTEGER, alias_text TEXT, source_root TEXT)')
            conn.execute('INSERT INTO identity_aliases SELECT rowid, identity_id, alias_text, source_root FROM aliases_old')
            conn.execute('DROP TABLE aliases_old')
            conn.commit()
        self.call('POST','/migrate')
        person = self.call('GET','?q=alex_demo')['items'][0]
        alias_id = next(a['alias_id'] for a in person['aliases'] if a['alias_text'] == 'alex_demo')
        key = person['person_uuid']
        self.call('DELETE',f'/{key}/aliases/{alias_id}')
        event = self.call('GET',f'/{key}/history')[0]['event_id']
        self.call('POST',f'/{key}/history/{event}/reverse')
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute('SELECT alias_text,source_root FROM identity_aliases WHERE alias_id=?', (alias_id,)).fetchone(), ('alex_demo','original'))
    def test_incompatible_schema_rolls_back_migration(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute('CREATE INDEX studio_person_uuid_unique ON identities(identity_type)')
            conn.commit()
        self.assertEqual(self.client.post(self.base+'/migrate?profile=fixture').status_code,422)
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertNotIn('person_uuid', [r[1] for r in conn.execute('PRAGMA table_info(identities)')])
    def test_refuses_production_and_wrong_or_disabled_fixture(self):
        for method, suffix in [('POST','/migrate'), ('POST','')]:
            result = self.client.request(method,self.base+suffix,params={'profile':'production'},json={} if suffix == '' else None)
            self.assertEqual(result.status_code,403, result.text)
        self.assertEqual(self.client.post('/studio/file-operations/preview?profile=fixture',json={'file_ids':[1],'action':'move'}).status_code,403)
        with patch.dict(os.environ, {'STUDIO_FIXTURE_OPERATIONS_ROOT': str(Path(__file__).resolve().parents[1])}):
            self.assertEqual(self.client.post(self.base+'/migrate?profile=fixture').status_code,403)
        with patch.dict(os.environ, {'STUDIO_ENABLE_FIXTURE_PEOPLE':'0'}):
            self.assertEqual(self.client.post(self.base+'/migrate?profile=fixture').status_code,403)
        payload = json.loads(self.config.read_text(encoding='utf-8'))
        payload['database']['production_path'] = str(self.db)
        self.config.write_text(json.dumps(payload), encoding='utf-8')
        self.assertEqual(self.client.post(self.base+'/migrate?profile=fixture').status_code,403)
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertNotIn('person_uuid', [r[1] for r in conn.execute('PRAGMA table_info(identities)')])

if __name__ == '__main__': unittest.main()

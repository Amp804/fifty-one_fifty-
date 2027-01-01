from __future__ import annotations

from dataclasses import replace
from io import BytesIO
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image

from library_manager.api.app import create_app
from library_manager.config import load_config
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.studio import StudioRepository, StudioUnavailable
from tests.studio_fixture_paths import STUDIO_TEMP_ROOT
from tools.create_studio_demo import create_demo


class StudioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp=tempfile.TemporaryDirectory(dir=STUDIO_TEMP_ROOT)
        cls.output=Path(cls.temp.name)/'demo'
        cls.config_path=create_demo(cls.output,58)
        cls.config=load_config(cls.config_path)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def setUp(self):
        self.repo=StudioRepository(ReadOnlySQLite(self.config.database.fixture_path),self.config)
        self.env=patch.dict(os.environ,{'LIBRARY_MANAGER_CONFIG':str(self.config_path),'LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE':'1'})
        self.env.start()
        self.client=TestClient(create_app())

    def tearDown(self):
        self.client.close(); self.env.stop()

    def test_combined_filters_and_literal_folder(self):
        rows=self.repo.browse(root='demo',folder='set_1',q='landscape',extension='jpg',person='alex_demo',assignment='assigned',include=('landscape','warm'),exclude=('cool',))['items']
        self.assertTrue(rows)
        self.assertTrue(all(r['file_id']%2 and r['file_id']%3 for r in rows))
        self.assertTrue(all(r['relative_path'].startswith('set_1') for r in rows))

    def test_any_all_and_exclusions(self):
        self.assertFalse(self.repo.browse(include=('warm','cool'))['items'])
        self.assertEqual(len(self.repo.browse(include=('warm','cool'),tag_mode='any',limit=60)['items']),58)
        rows=self.repo.browse(include=('warm','cool'),tag_mode='any',exclude=('warm',))['items']
        self.assertTrue(all(not r['file_id']%2 for r in rows))

    def test_draft_member_window_and_logical_folder(self):
        url='/studio/files?profile=fixture'
        result=self.client.get(url+'&member_id=58&member_id=3&member_id=999')
        self.assertEqual([r['file_id'] for r in result.json()['data']['items']],[3,58])
        for query in ['&member_id=1'*49,'&member_id=-1','&same_name_as=9223372036854775808']:
            self.assertEqual(self.client.get(url+query).status_code,422)
        self.assertEqual(self.repo.detail(1)['logical_root_id'],'demo')

    def test_filename_evidence_and_group_portrait(self):
        with tempfile.TemporaryDirectory() as temporary:
            path=Path(temporary)/'profiles.sqlite'
            path.write_bytes(self.config.database.fixture_path.read_bytes())
            with closing(sqlite3.connect(path)) as conn:
                conn.execute("UPDATE files SET filename='same_%.jpg' WHERE file_id IN (1,2)")
                conn.execute("UPDATE files SET filename='same_X.jpg' WHERE file_id=3")
                conn.execute("UPDATE files SET face_count=1 WHERE file_id IN (1,5)")
                conn.executemany('INSERT INTO face_embeddings VALUES (?, ?, ?)',
                                 [(1,'[1,1,10,10]','face_found'),(5,'[1,1,10,10]','face_found')])
                conn.commit()
            repo=StudioRepository(ReadOnlySQLite(path),self.config)
            matches=repo.browse(same_name_as=1)['items']
            self.assertEqual([r['file_id'] for r in matches],[2])
            alex,sam=repo.people()['items']
            self.assertEqual(alex['representative_file_id'],5)
            self.assertTrue(alex['use_face_crop'])
            self.assertFalse(sam['use_face_crop'])

    def test_people_alias_collision_and_multiple_people(self):
        data=self.repo.browse(person='shared alias')
        self.assertEqual(len(data['alias_matches']),2)
        self.assertEqual(len(data['items'][0]['people']),2)
        people=self.repo.people()['items']
        self.assertEqual([p['canonical_label'] for p in people],['Demo Alex','Demo Sam'])
        self.assertTrue(all(p['photo_count']>0 for p in people))
        self.assertEqual(self.repo.browse(person='alex_demo',person_id=2)['items'],[])

    def test_unnamed_person_is_visible_without_a_search(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'profiles.sqlite'
            path.write_bytes(self.config.database.fixture_path.read_bytes())
            with closing(sqlite3.connect(path)) as conn:
                conn.execute("INSERT INTO identities(identity_id, identity_type, canonical_label) VALUES (4, 'person', NULL)")
                conn.commit()
            repo = StudioRepository(ReadOnlySQLite(path), self.config)
            self.assertIn(4, [row['identity_id'] for row in repo.people()['items']])
            self.assertNotIn(4, [row['identity_id'] for row in repo.people(q='Demo')['items']])

    def test_people_filters_use_existing_identity_and_confirmed_counts(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'people.sqlite'
            path.write_bytes(self.config.database.fixture_path.read_bytes())
            with closing(sqlite3.connect(path)) as conn:
                conn.execute('ALTER TABLE identities ADD COLUMN person_favorite INTEGER DEFAULT 0')
                conn.execute('ALTER TABLE identities ADD COLUMN person_pinned INTEGER DEFAULT 0')
                conn.execute('UPDATE identities SET person_favorite=1 WHERE identity_id=1')
                conn.execute('UPDATE identities SET person_pinned=1 WHERE identity_id=2')
                conn.commit()
            repo = StudioRepository(ReadOnlySQLite(path), self.config)
            self.assertEqual([x['identity_id'] for x in repo.people(name='Alex')['items']], [1])
            self.assertEqual([x['identity_id'] for x in repo.people(alias='alex_demo')['items']], [1])
            self.assertEqual([x['identity_id'] for x in repo.people(favorite=True)['items']], [1])
            self.assertEqual([x['identity_id'] for x in repo.people(pinned=True)['items']], [2])
            counts = {x['identity_id']: x['photo_count'] for x in repo.people()['items']}
            self.assertEqual([x['identity_id'] for x in repo.people(min_photos=counts[1],max_photos=counts[1])['items']],
                             [key for key, value in counts.items() if value == counts[1]])
            self.assertRaises(StudioUnavailable, repo.people, min_photos=10, max_photos=1)
        self.assertRaises(StudioUnavailable, self.repo.people, favorite=True)

    def test_unassigned_does_not_promote_folder_evidence(self):
        rows=self.repo.browse(assignment='unassigned')['items']
        self.assertTrue(all(r['file_id']%3==0 for r in rows))
        detail=self.repo.detail(3)
        self.assertEqual(detail['people'],[])
        self.assertEqual(detail['identity_evidence'][0]['identity_type'],'ig_folder')

    def test_stable_pagination_and_all_sorts(self):
        first=self.repo.browse(limit=5)
        second=self.repo.browse(limit=5,offset=5)
        self.assertTrue(first['has_more'])
        self.assertEqual([r['file_id'] for r in second['items']],[6,7,8,9,10])
        self.assertFalse({r['file_id'] for r in first['items']} & {r['file_id'] for r in second['items']})
        for sort in self.repo.capabilities()['sorts']:
            self.assertEqual(len(self.repo.browse(sort=sort,direction='desc',limit=2)['items']),2)

    def test_every_file_accessible_and_search_not_limited_to_page(self):
        first=self.repo.browse(limit=48)
        last=self.repo.browse(limit=48,offset=48)
        self.assertEqual(len(first['items']),48)
        self.assertEqual(len(last['items']),10)
        self.assertFalse(last['has_more'])
        self.assertEqual({r['file_id'] for r in first['items']+last['items']},set(range(1,59)))
        self.assertEqual([r['file_id'] for r in self.repo.browse(q='058')['items']],[58])
        response=self.client.get('/studio/files?profile=fixture&offset=1000001')
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.json()['data']['items'],[])

    def test_aliases_on_cards_and_bounded_embedding_metadata(self):
        row=self.repo.browse(limit=1)['items'][0]
        self.assertEqual({a['alias_text'] for a in row['aliases']},{'alex_demo','shared alias'})
        self.assertIsNone(row['primary_alias'])
        self.assertEqual(row['embedding_info'],[])
        self.assertFalse(any('SELECT embedding ' in entry.sql for entry in self.repo.db.query_log))

    def test_real_thumbnail_and_no_catalog_or_source_write(self):
        source=self.output/'synthetic_media'/'set_1'/'demo_landscape_001.jpg'
        before=(source.read_bytes(),self.config.database.fixture_path.read_bytes())
        response=self.client.get('/studio/files/1/thumbnail?profile=fixture&size=256')
        self.assertEqual(response.status_code,200)
        with Image.open(BytesIO(response.content)) as image:
            self.assertEqual(image.size,(256,192))
        self.assertEqual(before,(source.read_bytes(),self.config.database.fixture_path.read_bytes()))
        self.assertEqual(response.headers['cache-control'],'no-store')

    def test_uuid_current_root_and_unsafe_relative_path(self):
        row=self.repo.detail(1)
        self.assertRegex(row['asset_id'],r'^[0-9a-f-]{36}$')
        self.assertTrue(row['available'])
        self.assertIn(self.output.as_uri(),row['location_uri'])
        with self.assertRaises(StudioUnavailable):
            self.repo.resolve_path({'root_name':'demo','relative_path':'../outside.jpg'})
        with self.assertRaises(StudioUnavailable):
            self.repo.resolve_path({'root_name':'demo','relative_path':'C:\\outside.jpg'})

    def test_relocation_uses_config_not_stored_absolute_path(self):
        # A new root configuration points to a different current copy. No catalog
        # rewrite or competing ID is needed to resolve its media.
        with tempfile.TemporaryDirectory(dir=STUDIO_TEMP_ROOT) as relocated:
            root=Path(relocated); (root/'set_1').mkdir()
            source=self.output/'synthetic_media'/'set_1'/'demo_landscape_001.jpg'
            (root/'set_1'/source.name).write_bytes(source.read_bytes())
            configured=replace(self.config.library_roots[0],path=root)
            config=replace(self.config,library_roots=(configured,))
            repo=StudioRepository(self.repo.db,config)
            current=repo.detail(1)
            self.assertTrue(current['location_uri'].startswith(root.as_uri()))
            self.assertEqual(current['asset_id'],self.repo.detail(1)['asset_id'])

    def test_missing_media_and_uuid_unavailable_are_truthful(self):
        with patch('library_manager.studio.read_asset_identities',return_value={}):
            rows=self.repo.browse(limit=1)['items']
            self.assertIsNone(rows[0]['asset_id'])
        missing=self.repo.file(1); missing['relative_path']='missing.jpg'
        self.assertRaises(FileNotFoundError,self.repo.resolve_path,missing)

    def test_bounds_and_local_only_route(self):
        for path in ['/studio/files?limit=61','/studio/files?offset=-1','/studio/files?sort=downloaded','/studio/files/1/thumbnail?size=4096']:
            self.assertEqual(self.client.get(path).status_code,422,path)
        self.assertEqual(self.client.get('/studio',headers={'Host':'remote.example'}).status_code,403)
        self.assertEqual(self.client.get('/studio/files',headers={'Origin':'https://remote.example'}).status_code,403)
        self.assertEqual(self.client.post('/studio/files').status_code,405)
        self.assertRaises(StudioUnavailable,self.repo.browse,limit=1000)
        self.assertRaises(StudioUnavailable,self.repo.people,limit=1000)

    def test_html_and_packaged_assets(self):
        response=self.client.get('/studio')
        self.assertEqual(response.status_code,200)
        self.assertIn('frame-ancestors',response.headers['content-security-policy'])
        self.assertEqual(self.client.get('/studio/assets/studio.js').status_code,200)
        self.assertEqual(self.client.get('/studio/assets/studio.css').status_code,200)
        self.assertEqual(self.client.get('/studio/assets/config.json').status_code,422)

    def test_no_demographic_inference(self):
        caps=self.repo.capabilities()
        self.assertFalse(caps['sex']); self.assertFalse(caps['race']); self.assertFalse(caps['editing'])
        self.assertNotIn('mtime_ns',self.repo.detail(1))


if __name__=='__main__':
    unittest.main()

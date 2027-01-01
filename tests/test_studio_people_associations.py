from __future__ import annotations
from contextlib import ExitStack, closing
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4
from fastapi.testclient import TestClient
from library_manager.api.app import create_app
from library_manager.asset_identity import insert_asset_identity
from library_manager.studio_people_associations import inspect
from tools.create_studio_move_fixture import create_move_fixture

from tests.studio_fixture_paths import PEOPLE_FIXTURE_AREA as AREA, people_fixture_environment
class AssociationTests(unittest.TestCase):
    def setUp(self):
        AREA.mkdir(exist_ok=True)
        self.temp=tempfile.TemporaryDirectory(dir=AREA)
        self.root=Path(self.temp.name)/'fixture'
        config=create_move_fixture(self.root,6)
        self.db=self.root/'studio_demo.sqlite'
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute('CREATE TABLE image_regions(region_id INTEGER PRIMARY KEY, file_id INTEGER, region_type TEXT)')
            conn.executemany('INSERT INTO image_regions VALUES (?,?,?)',[(20,3,'face_primary'),(21,6,'body')])
            conn.commit()
        self.env = ExitStack()
        self.env.enter_context(people_fixture_environment({'LIBRARY_MANAGER_CONFIG':str(config),'LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE':'1',
            'STUDIO_FIXTURE_OPERATIONS_ROOT':str(self.root),'STUDIO_ENABLE_FIXTURE_PEOPLE':'1','STUDIO_ENABLE_FIXTURE_FILE_OPERATIONS':'0'}))
        self.client=TestClient(create_app(studio_fixture=True))
        self.base='/studio/people-associations'
        self.call('POST','/studio/people-edit/migrate')
        self.call('POST',self.base+'/migrate')
        self.people=[p['person_uuid'] for p in self.call('GET','/studio/people-edit')['items']]
        with closing(sqlite3.connect(self.db)) as conn:
            self.images=dict(conn.execute('SELECT file_id,asset_id FROM asset_identities'))

    def tearDown(self):
        self.client.close(); self.env.close(); self.temp.cleanup()

    def call(self,method,path,**kwargs):
        response=self.client.request(method,path+('&' if '?' in path else '?')+'profile=fixture',**kwargs)
        self.assertEqual(response.status_code,200,response.text)
        return response.json()['data']

    def selection(self, ids=(3,), people=None, status='confirmed', action='assign', **kw):
        return dict(image_uuids=[self.images[i] for i in ids],person_uuids=people or self.people[:1],action=action,status=status,**kw)

    def preview(self, selection): return self.call('POST',self.base+'/preview',json=selection)
    def apply(self, selection):
        preview=self.preview(selection)
        return self.call('POST',self.base+'/apply',json={'selection':selection,'preview_digest':preview['preview_digest']})

    def test_apply_rechecks_fixture_authorization_after_preview(self):
        selection = self.selection()
        body = {'selection': selection, 'preview_digest': self.preview(selection)['preview_digest']}
        route = self.base + '/apply'
        before = self.db.read_bytes()
        with patch.dict(os.environ, {'STUDIO_ENABLE_FIXTURE_PEOPLE': '0'}):
            response = self.client.post(route, params={'profile': 'fixture'}, json=body)
            self.assertEqual(response.status_code, 403, response.text)
        for profile in ('production', 'organization'):
            with self.subTest(profile=profile):
                response = self.client.post(route, params={'profile': profile}, json=body)
                self.assertEqual(response.status_code, 403, response.text)
        response = self.client.post(route, params={'profile': 'fixture'}, json=body,
                                    headers={'Origin': 'https://example.com'})
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(self.db.read_bytes(), before)

    def test_bulk_duplicate_removal_reversal_and_restart(self):
        paths=list((self.root/'synthetic_media').rglob('*.jpg'))
        original={p:p.read_bytes() for p in paths}
        selection=self.selection(ids=(3,6),people=self.people)
        preview=self.preview(selection)
        self.assertEqual((preview['selected_image_count'],preview['new_associations'],preview['existing_associations']),(2,4,0))
        first=self.apply(selection)
        self.assertEqual(first['changed_pairs'],4)
        self.assertEqual(self.apply(selection)['changed_pairs'],0)
        rows=self.call('GET',self.base+f'/images/{self.images[3]}/people')['items']
        self.assertEqual(len(rows),2)
        data=self.call('GET',self.base+f'/people/{self.people[0]}/images?limit=1')
        self.assertTrue(data['has_more']); self.assertGreaterEqual(data['confirmed_count'],2)
        # A no-op operation still records review and prevents unsafe old undo.
        self.assertEqual(self.client.post(self.base+f'/operations/{first["operation_id"]}/reverse?profile=fixture').status_code,409)
        removal=self.selection(ids=(3,6),people=self.people,action='remove',status=None)
        removed=self.apply(removal)
        self.assertEqual(removed['changed_pairs'],4)
        self.assertEqual(self.call('GET',self.base+f'/images/{self.images[3]}/people')['items'],[])
        self.call('POST',self.base+f'/operations/{removed["operation_id"]}/reverse')
        self.client.close(); self.client=TestClient(create_app(studio_fixture=True))
        self.assertEqual(len(self.call('GET',self.base+f'/images/{self.images[3]}/people')['items']),2)
        self.assertEqual(original,{p:p.read_bytes() for p in paths})
        legacy=self.call('GET','/studio/files?person_id=1')
        self.assertIn(3,[item['file_id'] for item in legacy['items']])

    def test_existing_links_and_duplicate_conflicts(self):
        self.assertTrue(self.call('POST',self.base+'/migrate')['ready'])
        selection=self.selection(ids=(1,),action='remove',status=None)
        self.assertEqual(self.preview(selection)['existing_associations'],1)
        operation=self.apply(selection)
        self.call('POST',self.base+f'/operations/{operation["operation_id"]}/reverse')
        rows=self.call('GET',self.base+f'/images/{self.images[1]}/people')['items']
        self.assertEqual(len(rows),2)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("INSERT INTO file_identity_links(file_id,identity_id,source,link_type) VALUES (1,1,'manual','manual_confirmed')")
            conn.commit()
        preview=self.preview(selection)
        self.assertTrue(preview['conflicts'])
        response=self.client.post(self.base+'/apply?profile=fixture',json={'selection':selection,'preview_digest':preview['preview_digest']})
        self.assertEqual(response.status_code,409)

    def test_status_review_faces_and_name_changes(self):
        person=self.people[0]; image=self.images[3]
        suggested=self.selection(status='suggested',faces=[{'image_uuid':image,'person_uuid':person,'region_id':20}])
        op=self.apply(suggested)
        row=self.call('GET',self.base+f'/images/{image}/people')['items'][0]
        self.assertEqual((row['status'],row['provenance'],row['studio_face_region_id']),('suggested','manual',20))
        self.assertTrue(row['studio_created_at'] and row['studio_updated_at'])
        confirmed=self.selection(status='confirmed')
        self.assertTrue(self.preview(confirmed)['conflicts'])
        confirmed['replace']=True
        self.apply(confirmed)
        rejected=self.selection(status='rejected',replace=True)
        op=self.apply(rejected)
        self.assertEqual(len(self.call('GET',self.base+f'/people/{person}/images?status=rejected')['items']),1)
        self.assertEqual(self.call('GET',self.base+f'/operations/{op["operation_id"]}')['request']['status'],'rejected')
        self.call('PATCH','/studio/people-edit/'+person,json={'display_name':'renamed'})
        self.call('POST','/studio/people-edit/'+person+'/aliases',json={'alias_text':'alias'})
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("UPDATE files SET path='synthetic/moved.jpg', relative_path='moved.jpg', filename='moved.jpg' WHERE file_id=3")
            conn.commit()
        self.assertEqual(len(self.call('GET',self.base+f'/people/{person}/images?status=rejected')['items']),1)
        invalid=self.selection(ids=(6,),faces=[{'image_uuid':self.images[6],'person_uuid':person,'region_id':21}])
        self.assertTrue(self.preview(invalid)['conflicts'])

    def test_stale_missing_and_failed_transaction(self):
        selection=self.selection(ids=(3,6))
        preview=self.preview(selection)
        self.call('PATCH','/studio/people-edit/'+self.people[0],json={'display_name':'Changed'})
        result=self.client.post(self.base+'/apply?profile=fixture',json={'selection':selection,'preview_digest':preview['preview_digest']})
        self.assertEqual(result.status_code,409)
        fresh=self.preview(selection)
        self.apply(self.selection(ids=(3,), action='remove', status=None))
        result=self.client.post(self.base+'/apply?profile=fixture',json={'selection':selection,'preview_digest':fresh['preview_digest']})
        self.assertEqual(result.status_code,409)
        selection['image_uuids'].append(str(uuid4()))
        self.assertEqual(len(self.preview(selection)['missing_images']),1)
        selection['image_uuids'][-1]='not-a-uuid'
        invalid=self.preview(selection)
        self.assertEqual(invalid['invalid_images'],['not-a-uuid'])
        self.assertEqual(self.client.post(self.base+'/apply?profile=fixture',json={'selection':selection,'preview_digest':invalid['preview_digest']}).status_code,409)
        selection=self.selection(ids=(3,6))
        preview=self.preview(selection)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE TRIGGER fail_six BEFORE INSERT ON file_identity_links WHEN NEW.file_id=6 BEGIN SELECT RAISE(ABORT,'test'); END")
            conn.commit()
        result=self.client.post(self.base+'/apply?profile=fixture',json={'selection':selection,'preview_digest':preview['preview_digest']})
        self.assertEqual(result.status_code,503)
        self.assertEqual(self.call('GET',self.base+f'/images/{self.images[3]}/people')['items'],[])
        self.assertEqual(self.client.post(self.base+'/migrate?profile=production').status_code,403)
        self.assertEqual(self.client.post(self.base+'/operations/'+str(uuid4())+'/reverse?profile=production').status_code,403)
        self.assertEqual(self.client.post(self.base+'/preview?profile=production',json=selection).status_code,403)
        self.assertEqual(self.client.post(self.base+'/apply?profile=production',json={'selection':selection,'preview_digest':'0'*64}).status_code,403)

    def test_hundred_images_bounded_query_count(self):
        with closing(sqlite3.connect(self.db)) as conn:
            names=[r[1] for r in conn.execute('PRAGMA table_info(files)')]
            base=dict(zip(names,conn.execute('SELECT * FROM files WHERE file_id=1').fetchone()))
            for fid in range(1001,1101):
                item={**base,'file_id':fid,'path':f'synthetic/{fid}.jpg','relative_path':f'{fid}.jpg','filename':f'{fid}.jpg'}
                conn.execute('INSERT INTO files ('+','.join(names)+') VALUES ('+','.join('?' for _ in names)+')',[item[n] for n in names])
            conn.commit()
            conn.execute('PRAGMA foreign_keys=ON')
            conn.execute('BEGIN IMMEDIATE')
            for fid in range(1001,1101): insert_asset_identity(conn,fid,assignment_source='synthetic_fixture')
            conn.commit()
            self.images.update(dict(conn.execute('SELECT file_id,asset_id FROM asset_identities WHERE file_id>=1001')))
            conn.row_factory=sqlite3.Row
            queries=[]; conn.set_trace_callback(queries.append)
            inspect(conn,self.selection(ids=tuple(range(1001,1101))))
            selects=[q for q in queries if q.lstrip().upper().startswith('SELECT')]
            self.assertLessEqual(len(selects),5)
        result=self.apply(self.selection(ids=tuple(range(1001,1101))))
        self.assertEqual(result['changed_pairs'],100)
        self.assertEqual(self.call('GET',self.base+f'/people/{self.people[0]}/images?limit=3')['has_more'],True)

if __name__=='__main__': unittest.main()

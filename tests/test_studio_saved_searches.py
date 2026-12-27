import json
import os
import subprocess
import sys
import unittest
from contextlib import closing
import sqlite3
from fastapi.testclient import TestClient
from library_manager.api.app import create_app
from library_manager.studio_person_attributes import update
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.config import load_config
from library_manager.studio import StudioRepository
from tests import test_structured_attribute_search as fixtures


class SavedSearchTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.StructuredSearchTests('test_logic_and_multivalues');self.fixture.setUp()
        self.client=self.fixture.client;self.base='/studio/saved-searches'
        self.assertEqual(self.client.post(self.base+'/migrate?profile=fixture').status_code,200)

    def tearDown(self):self.fixture.tearDown()

    def create(self,target='gallery',kind='saved'):
        person=fixtures.group('and',fixtures.predicate('race','any','example a','example b'),fixtures.group('or',fixtures.predicate('height','range',65,75,unit='in'),fixtures.group('not',fixtures.predicate('complexion','missing'))))
        body=dict(name='Synthetic search',kind=kind,definition=dict(target=target,attributes=dict(target=target,person=person)))
        response=self.client.post(self.base+'?profile=fixture',json=body)
        self.assertEqual(response.status_code,200,response.text)
        return response.json()['data']

    def test_crud_persistence_and_stale_revisions(self):
        item=self.create();key=item['search_uuid']
        restart=subprocess.run([sys.executable,'-c',f"from library_manager.studio_saved_searches import read; import json; print(json.dumps(read('fixture','{key}')))"],capture_output=True,text=True,check=True,env=os.environ.copy())
        self.assertEqual(json.loads(restart.stdout)['definition'],item['definition'])
        body={k:item[k] for k in ['name','description','kind','favorite','pinned','cover_uuid','definition','revision']};body.update(name='Renamed',favorite=True,pinned=True)
        r=self.client.put(self.base+'/'+key+'?profile=fixture',json=body);self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(self.client.put(self.base+'/'+key+'?profile=fixture',json=body).status_code,409)
        body.pop('revision');body['name']='Duplicate';r=self.client.post(self.base+'?profile=fixture',json=body)
        self.assertEqual(r.status_code,200,r.text);self.assertNotEqual(r.json()['data']['search_uuid'],key)
        self.assertEqual(self.client.delete(self.base+'/'+key+'?profile=fixture&revision=2').status_code,422)
        self.assertEqual(self.client.delete(self.base+'/'+key+'?profile=fixture&revision=1&confirm=true').status_code,409)
        self.assertEqual(self.client.delete(self.base+'/'+key+'?profile=fixture&revision=2&confirm=true').status_code,200)
        with closing(sqlite3.connect(self.fixture.path)) as conn:self.assertEqual(conn.execute('SELECT COUNT(*) FROM files').fetchone()[0],6)

    def test_dynamic_collections_and_targets(self):
        for target,expected in [('gallery',[1,2,6]),('people',[1])]:
            item=self.create(target,'smart');route=self.base+'/'+item['search_uuid']+'/run?profile=fixture&limit=2'
            result=self.client.get(route);self.assertEqual(result.status_code,200,result.text)
            rows=result.json()['data']['items'];self.assertEqual([r['file_id' if target=='gallery' else 'identity_id'] for r in rows],expected[:2])
        update('fixture',self.fixture.people[1],[dict(key='race',state='known',value=['Other'],source='manual')])
        result=self.client.get(route);self.assertEqual(result.json()['data']['items'],[])
        self.assertEqual(self.client.get(self.base+'?profile=fixture&kind=smart&limit=1').json()['data']['has_more'],True)

    def test_invalid_and_production_boundaries(self):
        self.assertEqual(self.client.post(self.base+'?profile=fixture',json=dict(name='Bad',definition=dict(version='future',target='people'))).status_code,422)
        self.assertEqual(self.client.post(self.base+'?profile=fixture',json=dict(name='Bad',definition=dict(target='people',attributes=dict(target='people',person=fixtures.predicate('nonexistent','exact','x'))))).status_code,422)
        item=self.create();key=item['search_uuid']
        with closing(sqlite3.connect(self.fixture.path)) as conn:
            conn.execute('UPDATE studio_saved_searches SET definition_json=? WHERE search_uuid=?',(json.dumps(dict(version='future',target='gallery')),key));conn.commit()
        self.assertEqual(self.client.get(self.base+'/'+key+'/run?profile=fixture').status_code,422)
        self.assertEqual(self.client.post(self.base+'/migrate?profile=production').status_code,403)
        self.assertEqual(self.client.get(self.base+'?profile=production').status_code,403)

    def test_people_enrichment_query_count(self):
        counts=[]
        for limit in (1,60):
            db=ReadOnlySQLite(self.fixture.path);repo=StudioRepository(db,load_config());repo.people(limit=limit)
            counts.append(len(db.query_log))
        self.assertEqual(counts[0],counts[1])

    def test_cover_sort_and_classification(self):
        with closing(sqlite3.connect(self.fixture.path)) as conn:
            cover=conn.execute('SELECT asset_id FROM asset_identities WHERE file_id=2').fetchone()[0]
        item=self.create();body={k:item[k] for k in ['name','description','kind','favorite','pinned','cover_uuid','definition','revision']}
        body['kind']='smart';body['cover_uuid']=cover;body['definition']['filters']['sort']='filename';body['definition']['direction']='desc';body['definition']['attributes']['classifications']=['sfw','nsfw']
        r=self.client.put(self.base+'/'+item['search_uuid']+'?profile=fixture',json=body);self.assertEqual(r.status_code,200,r.text)
        results=self.client.get(self.base+'/'+item['search_uuid']+'/run?profile=fixture').json()['data']['items']
        self.assertEqual([r['file_id'] for r in results],[2,1])
        rows=self.client.get(self.base+'?profile=fixture&kind=smart').json()['data']['items'];self.assertEqual(rows[0]['cover_file_id'],2);self.assertNotIn('definition',rows[0])


if __name__=='__main__':unittest.main()

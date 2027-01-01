from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4
from fastapi.testclient import TestClient
from library_manager.api.app import create_app
from library_manager.studio_people import migrate
from library_manager.studio_image_classification import migrate as migrate_classification
from tools.create_studio_move_fixture import create_move_fixture
AREA = Path(tempfile.gettempdir()).resolve(strict=True) / 'studio_people_phase1'
class ClassificationTests(unittest.TestCase):
    def setUp(self):
        AREA.mkdir(exist_ok=True)
        self.temp=tempfile.TemporaryDirectory(dir=AREA);self.root=Path(self.temp.name)/'fixture';config=create_move_fixture(self.root,6)
        self.db=self.root/'studio_demo.sqlite';self.env=patch.dict(os.environ,{'LIBRARY_MANAGER_CONFIG':str(config),'LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE':'1','STUDIO_FIXTURE_OPERATIONS_ROOT':str(self.root),'STUDIO_ENABLE_FIXTURE_PEOPLE':'1','STUDIO_ENABLE_FIXTURE_FILE_OPERATIONS':'0'});self.env.start()
        migrate('fixture');migrate_classification('fixture');self.client=TestClient(create_app())
        with closing(sqlite3.connect(self.db)) as conn:self.ids=dict(conn.execute('SELECT file_id,asset_id FROM asset_identities'));self.links=conn.execute('SELECT * FROM file_identity_links').fetchall()
    def tearDown(self):self.client.close();self.env.stop();self.temp.cleanup()
    def post(self,ids,kind,profile='fixture'):
        return self.client.post('/studio/image-classification?profile='+profile,json={'image_uuids':ids,'classification':kind})
    def test_classification_independent_persistent_and_filtered(self):
        self.assertEqual(self.post([self.ids[1],self.ids[2]],'nsfw').status_code,200)
        self.assertEqual(self.post([self.ids[3]],'sfw').status_code,200)
        self.assertEqual(self.post([self.ids[4],str(uuid4())],'sfw').status_code,422)
        body={'mode':'catalog','rules':[],'branches':[],'parents':[]}
        result=self.client.post('/studio/search/query?profile=fixture&classification=nsfw',json=body)
        self.assertEqual(result.status_code,200,result.text);self.assertEqual([x['file_id'] for x in result.json()['data']['items']],[1,2])
        narrowed={**body,'parents':[{'classification':'nsfw'}]}
        contradictory=self.client.post('/studio/search/query?profile=fixture&classification=sfw',json=narrowed)
        self.assertEqual(contradictory.status_code,200,contradictory.text)
        self.assertEqual(contradictory.json()['data']['items'],[])
        result=self.client.post('/studio/search/query?profile=fixture&classification=unclassified',json=body)
        self.assertEqual([x['file_id'] for x in result.json()['data']['items']],[4,5,6])
        people=self.client.get('/studio/people?profile=fixture&image_class=nsfw')
        self.assertEqual(people.status_code,200,people.text)
        self.assertEqual({p['identity_id'] for p in people.json()['data']['items']},{1,2})
        self.assertEqual(self.post([self.ids[1]],'sfw','production').status_code,403)
        self.assertEqual(self.client.post('/studio/image-classification/migrate?profile=production').status_code,403)
        self.client.close();self.client=TestClient(create_app())
        row=self.client.get('/studio/image-classification/'+self.ids[1]+'?profile=fixture').json()['data']
        self.assertEqual(row['classification'],'nsfw');self.assertEqual(row['provenance'],'manual')
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(self.links,conn.execute('SELECT * FROM file_identity_links').fetchall())
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM studio_image_classification_history').fetchone()[0],3)
if __name__=='__main__': unittest.main()

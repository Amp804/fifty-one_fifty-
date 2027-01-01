from contextlib import ExitStack, closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from uuid import uuid4
from fastapi.testclient import TestClient
from library_manager.api.app import create_app
from library_manager.studio_people import migrate
from library_manager.studio_image_classification import migrate as migrate_classification
from tools.create_studio_move_fixture import create_move_fixture
from tests.studio_fixture_paths import PEOPLE_FIXTURE_AREA as AREA, people_fixture_environment
class ClassificationTests(unittest.TestCase):
    def setUp(self):
        AREA.mkdir(exist_ok=True)
        self.temp=tempfile.TemporaryDirectory(dir=AREA);self.root=Path(self.temp.name)/'fixture';config=create_move_fixture(self.root,6)
        self.db=self.root/'studio_demo.sqlite'
        self.env = ExitStack()
        self.env.enter_context(people_fixture_environment({'LIBRARY_MANAGER_CONFIG':str(config),'LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE':'1','STUDIO_FIXTURE_OPERATIONS_ROOT':str(self.root),'STUDIO_ENABLE_FIXTURE_PEOPLE':'1','STUDIO_ENABLE_FIXTURE_FILE_OPERATIONS':'0'}))
        migrate('fixture');migrate_classification('fixture');self.client=TestClient(create_app(studio_fixture=True))
        with closing(sqlite3.connect(self.db)) as conn:self.ids=dict(conn.execute('SELECT file_id,asset_id FROM asset_identities'));self.links=conn.execute('SELECT * FROM file_identity_links').fetchall()
    def tearDown(self):self.client.close();self.env.close();self.temp.cleanup()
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
        self.client.close();self.client=TestClient(create_app(studio_fixture=True))
        row=self.client.get('/studio/image-classification/'+self.ids[1]+'?profile=fixture').json()['data']
        self.assertEqual(row['classification'],'nsfw');self.assertEqual(row['provenance'],'manual')
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(self.links,conn.execute('SELECT * FROM file_identity_links').fetchall())
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM studio_image_classification_history').fetchone()[0],3)
if __name__=='__main__': unittest.main()

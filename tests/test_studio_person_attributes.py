from contextlib import ExitStack, closing
import os
from pathlib import Path
import sqlite3
import json
import subprocess
import sys
import tempfile
import unittest
from uuid import uuid4
from fastapi.testclient import TestClient
from library_manager.api.app import create_app
from library_manager.studio_people import migrate as migrate_people
from library_manager.studio_image_classification import migrate as migrate_classification
from library_manager.studio_saved_searches import migrate as migrate_saved_searches
from tools.create_studio_move_fixture import create_move_fixture

from tests.studio_fixture_paths import PEOPLE_FIXTURE_AREA as AREA, people_fixture_environment
class PersonAttributeTests(unittest.TestCase):
    def setUp(self):
        AREA.mkdir(exist_ok=True)
        self.temp=tempfile.TemporaryDirectory(dir=AREA);self.root=Path(self.temp.name)/'fixture'
        config=create_move_fixture(self.root,6);self.db=self.root/'studio_demo.sqlite'
        self.env = ExitStack()
        self.env.enter_context(people_fixture_environment({'LIBRARY_MANAGER_CONFIG':str(config),'LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE':'1',
            'STUDIO_FIXTURE_OPERATIONS_ROOT':str(self.root),'STUDIO_ENABLE_FIXTURE_PEOPLE':'1','STUDIO_ENABLE_FIXTURE_FILE_OPERATIONS':'0'}))
        migrate_people('fixture');migrate_classification('fixture');self.client=TestClient(create_app(studio_fixture=True))
        self.base='/studio/person-attributes';self.people=self.client.get('/studio/people-edit?profile=fixture').json()['data']['items']
        self.person=self.people[0]['person_uuid']
        with closing(sqlite3.connect(self.db)) as conn:
            image_uuid=conn.execute('SELECT asset_id FROM asset_identities WHERE file_id=1').fetchone()[0]
        classified=self.client.post('/studio/image-classification?profile=fixture',json={'image_uuids':[image_uuid],'classification':'nsfw'})
        self.assertEqual(classified.status_code,200,classified.text)
        with closing(sqlite3.connect(self.db)) as conn:
            self.ids=conn.execute('SELECT identity_id,country_of_origin_code FROM identities ORDER BY identity_id').fetchall()
            self.links=conn.execute('SELECT * FROM file_identity_links ORDER BY rowid').fetchall()
            self.classifications=conn.execute('SELECT * FROM studio_image_classifications ORDER BY file_id').fetchall()
        self.assertEqual(self.client.post(self.base+'/migrate?profile=fixture').status_code,200)
        migrate_saved_searches('fixture')
    def tearDown(self):self.client.close();self.env.close();self.temp.cleanup()
    def update(self,changes,profile='fixture',person=None):
        return self.client.put(self.base+'/people/'+(person or self.person)+'?profile='+profile,json={'changes':changes})
    def values(self):return {r['key']:r for r in self.client.get(self.base+'/people/'+self.person+'?profile=fixture').json()['data']['items']}
    def define(self,key,kind,**kw):
        body={'key':key,'label':key.title(),'kind':kind,**kw}
        return self.client.put(self.base+'/definitions/'+key+'?profile=fixture',json=body)
    def test_builtins_manual_reviewed_history_and_restart(self):
        definitions=self.client.get(self.base+'/definitions?profile=fixture').json()['data']['items']
        self.assertEqual(len(definitions),13);self.assertEqual(self.client.post(self.base+'/migrate?profile=fixture').status_code,200)
        response=self.update([{'key':'race','state':'known','value':['  Example A ','Example B']},
            {'key':'height','state':'known','value':70,'unit':'in'},
            {'key':'country_of_origin','state':'known','value':['Example Country'],'source':'reviewed','evidence':'Reviewed fixture record'},
            {'key':'sex','state':'unknown'}])
        self.assertEqual(response.status_code,200,response.text)
        values=self.values();self.assertEqual(values['race']['value'],['  Example A ','Example B']);self.assertEqual(values['race']['normalized'],['example a','example b'])
        self.assertAlmostEqual(values['height']['normalized'],177.8);self.assertEqual(values['height']['unit'],'in')
        self.assertEqual(values['sex']['state'],'unknown');self.assertEqual(values['country_of_origin']['source'],'reviewed')
        before_migration=self.values();self.assertEqual(self.client.post(self.base+'/migrate?profile=fixture').status_code,200);self.assertEqual(self.values(),before_migration)
        self.assertEqual(self.update([{'key':'height','state':'known','value':1.8,'unit':'m'},{'key':'sex','state':'missing'}]).status_code,200)
        self.assertNotIn('sex',self.values());history=self.client.get(self.base+'/people/'+self.person+'/history?profile=fixture').json()['data']['items']
        self.assertEqual(len(history),6);self.assertTrue(any(h['key']=='height' and h['before']['normalized']==177.8 for h in history))
        self.client.close();self.client=TestClient(create_app(studio_fixture=True));self.assertAlmostEqual(self.values()['height']['normalized'],180)
        code=('from fastapi.testclient import TestClient; from library_manager.api.app import create_app; '
              'import json,sys; c=TestClient(create_app(studio_fixture=True)); '
              'print(json.dumps(c.get("/studio/person-attributes/people/"+sys.argv[1]+"?profile=fixture").json()["data"]))')
        reopened=json.loads(subprocess.check_output([sys.executable,'-c',code,self.person],text=True,env=os.environ.copy()))
        self.assertAlmostEqual(next(x['normalized'] for x in reopened['items'] if x['key']=='height'),180)
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(self.ids,conn.execute('SELECT identity_id,country_of_origin_code FROM identities ORDER BY identity_id').fetchall())
            self.assertEqual(self.links,conn.execute('SELECT * FROM file_identity_links ORDER BY rowid').fetchall())
            self.assertEqual(self.classifications,conn.execute('SELECT * FROM studio_image_classifications ORDER BY file_id').fetchall())
            terms=conn.execute("SELECT text_value FROM studio_person_attribute_terms WHERE attribute_key='race' ORDER BY ordinal").fetchall()
            self.assertEqual(terms,[('example a',),('example b',)])
    def test_custom_definitions_and_atomic_validation(self):
        for key,kind,kw in [('fixture_note','text',{}),('fixture_score','number',{}),('fixture_flag','boolean',{}),('fixture_color','single',{'choices':['Red','Blue']}),('fixture_tags','multi',{'choices':['A','B']}),('fixture_range','range',{'units':['cm']})]:
            r=self.define(key,kind,**kw);self.assertEqual(r.status_code,200,r.text)
        changes=[{'key':'fixture_note','state':'known','value':' Original '}, {'key':'fixture_score','state':'known','value':2.5},
                 {'key':'fixture_flag','state':'known','value':False}, {'key':'fixture_color','state':'known','value':'red'},
                 {'key':'fixture_tags','state':'known','value':['A','b']}, {'key':'fixture_range','state':'known','value':{'min':1,'max':3},'unit':'cm'}]
        result=self.update(changes);self.assertEqual(result.status_code,200,result.text)
        before=self.values();self.assertEqual(before['fixture_flag']['normalized'],False)
        self.assertEqual(self.update([{'key':'fixture_note','state':'known','value':'changed'},{'key':'height','state':'known','value':-1,'unit':'cm'}]).status_code,422)
        self.assertEqual(self.values(),before)
        self.assertEqual(self.update([{'key':'race','state':'known','value':['x','X']}]).status_code,422)
        self.assertEqual(self.update([{'key':'sex','state':'known','value':['x'],'source':'reviewed'}]).status_code,422)
        self.assertEqual(self.update([{'key':'height','state':'known','value':12,'unit':'yards'}]).status_code,422)
        self.assertEqual(self.update([{'key':'fixture_flag','state':'known','value':'false'}]).status_code,422)
        self.assertEqual(self.update([{'key':'fixture_note','state':'unknown','value':'x'}]).status_code,422)
        self.assertEqual(self.define('fixture_color','number').status_code,422)
        self.assertEqual(self.update([{'key':'fixture_color','state':'missing'}]).status_code,200)
        self.assertEqual(self.define('fixture_color','number').status_code,422)
        self.assertEqual(self.define('sex','text').status_code,422)
    def test_production_and_bad_identifiers_rejected(self):
        change=[{'key':'race','state':'known','value':['Example']}]
        self.assertEqual(self.update(change,'production').status_code,403)
        self.assertEqual(self.client.post(self.base+'/migrate?profile=production').status_code,403)
        self.assertEqual(self.client.put(self.base+'/definitions/new?profile=production',json={'key':'new','label':'New','kind':'text'}).status_code,403)
        self.assertEqual(self.update(change,person='invalid').status_code,422)
        self.assertEqual(self.update(change,person=str(uuid4())).status_code,404)
        self.assertEqual(self.client.get(self.base+'/people/'+self.person+'?profile=production').status_code,403)
        self.assertEqual(self.values(),{})

if __name__=='__main__':unittest.main()

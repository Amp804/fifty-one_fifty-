from __future__ import annotations

from contextlib import closing
import hashlib
import os
from pathlib import Path
import sqlite3
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from library_manager.api.app import create_app
from library_manager.studio_search import SPACES
from tools.create_studio_demo import create_demo


class StudioSearchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp=tempfile.TemporaryDirectory()
        dest=Path(cls.temp.name)/'demo'
        cls.config=create_demo(dest,12)
        keys=SPACES['dino'].keys
        with closing(sqlite3.connect(dest/'studio_demo.sqlite')) as conn:
            conn.execute("""CREATE TRIGGER guard_identity_insert BEFORE INSERT ON asset_identities
                            BEGIN SELECT RAISE(ABORT, 'identity allocation requires authorization'); END""")
            conn.execute('CREATE TABLE file_visual_embeddings(file_id INTEGER,embedding BLOB,'+
                         ','.join(k+(' INTEGER' if isinstance(v,int) else ' TEXT') for k,v in keys.items())+')')
            for fid in range(1,13):
                metadata={**keys}
                if fid==7: metadata['model_revision']='incompatible'
                vector=[0.0]*1024;vector[0]=1;vector[1]=fid/12
                vals=[fid,struct.pack('<1024f',*vector),*metadata.values()]
                conn.execute('INSERT INTO file_visual_embeddings VALUES ('+','.join('?' for _ in vals)+')',vals)
            conn.commit()

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def setUp(self):
        self.env=patch.dict(os.environ,{'LIBRARY_MANAGER_CONFIG':str(self.config)})
        self.env.start()
        self.client=TestClient(create_app())
        self.addCleanup(self.env.stop);self.addCleanup(self.client.close)

    def query(self,body,params=None):
        return self.client.post('/studio/search/query',params={'profile':'fixture',**(params or {})},json=body)

    def test_scope_and_tag_predicates_before_ranking(self):
        body={'mode':'dino','anchor':1,'branches':[{'root':'demo','path':'set_1'},
              {'root':'demo','path':'set_1/child','exclude':True}],'rules':[{'field':'tag','value':'warm'}]}
        data=self.query(body).json()['data']
        self.assertEqual(data['ranked_ids'],[3,5,11])
        self.assertEqual(data['coverage'],'full eligible scope')
        self.assertEqual(data['invalid'],0)
        data=self.query({**body,'candidates':1}).json()['data']
        self.assertEqual(data['coverage'],'bounded sample')
        self.assertEqual(data['ranked_ids'],[3])

    def test_existing_uuid_visible_with_extra_write_guard(self):
        item = self.query({'within': [3]}).json()['data']['items'][0]
        uid = item['asset_id']
        self.assertIsNotNone(uid)
        params = {'profile': 'fixture', 'value': uid}
        result = self.client.get('/studio/search/reference', params=params).json()['data']
        self.assertEqual([row['file_id'] for row in result], [3])
        result = self.query({'rules': [{'field': 'uuid', 'value': uid}]}).json()['data']
        self.assertEqual([row['file_id'] for row in result['items']], [3])

    def test_reference_lookup_preserves_catalog_and_media(self):
        root = self.config.parent

        def snapshot():
            return {
                path.relative_to(root): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in root.rglob('*') if path.is_file()
            }

        before = snapshot()
        known = self.query({'within': [3]}).json()['data']['items'][0]['asset_id']
        for value, expected in (
            (known.upper(), [3]),
            ('00000000-0000-0000-0000-000000000000', []),
            ('malformed-uuid', []),
            ('demo_landscape_003.jpg', [3]),
        ):
            with self.subTest(value=value):
                response = self.client.get('/studio/search/reference',
                                           params={'profile': 'fixture', 'value': value})
                self.assertEqual(response.status_code, 200)
                self.assertEqual([row['file_id'] for row in response.json()['data']], expected)
        self.assertEqual(snapshot(), before)

    def test_refinement_country_aliases_and_empty_sets(self):
        parent={'rules':[{'field':'country','value':'CO'}]}
        group=self.query({'parents':[parent],'rules':[{'field':'country','value':'US'}]}).json()['data']
        self.assertEqual([r['file_id'] for r in group['items']],[1])
        body={'within':[1,2,3],'rules':[{'field':'tag','value':'wamr','alternatives':['warm']},
              {'field':'width','op':'min','value':'800'}],'duplicates':True}
        items=self.query(body).json()['data']['items']
        self.assertEqual([r['file_id'] for r in items],[1,3])
        self.assertEqual(items[0]['exact_hash'],items[1]['exact_hash'])
        self.assertEqual(self.query({'within':[]}).json()['data']['items'],[])

    def test_packet_round_trip_rejects_other_spaces_and_bad_vectors(self):
        packet=self.client.get('/studio/search/embedding?profile=fixture&mode=dino&file_id=1').json()['data']
        result=self.query({'mode':'dino','packet':packet,'min_score':0.99999}).json()['data']
        self.assertEqual(result['ranked_ids'],[1]);self.assertGreater(result['below'],0)
        for bad in [{**packet,'contract':'different'}, {**packet,'vector':[1]}]:
            self.assertEqual(self.query({'mode':'dino','packet':bad}).status_code,422)
        self.assertEqual(self.query({'mode':'dino','anchor':7}).status_code,422)

    def test_tree_and_country_unrelated_to_location(self):
        data=self.client.get('/studio/search/folders?profile=fixture&root=demo&path=set_1').json()['data']
        self.assertEqual(data['items'],['child'])
        rows=self.query({'branches':[{'root':'demo','path':'set_1','recursive':False}]}).json()['data']['items']
        self.assertNotIn(9,[r['file_id'] for r in rows])
        self.assertEqual(self.query({'rules':[{'field':'path;select','value':'x'}]}).status_code,422)
        ref=self.client.get('/studio/search/reference?profile=fixture&value=demo_landscape_012.jpg').json()['data']
        self.assertEqual(ref[0]['file_id'],12)
        self.assertEqual(self.client.post('/studio/search/query',headers={'Origin':'https://example.org'},json={}).status_code,403)

    def test_unavailable_device_fails_without_loading_worker(self):
        with patch('library_manager.studio_inference.devices',return_value=[]):
            r=self.client.post('/studio/search/analyze?preferred=GPU-absent&mode=siglip&description=landscape')
        self.assertEqual(r.status_code,422)
        self.assertIn('Fallback is off',r.json()['detail'])

    def test_origin_download_retains_both_people(self):
        response=self.client.get('/studio/files/1/origin.xmp?profile=fixture')
        self.assertEqual(response.status_code,200)
        self.assertIn('attachment',response.headers['content-disposition'])
        self.assertIn('>CO<',response.text)
        self.assertIn('>US<',response.text)
        self.assertNotIn('Location',response.text)

    @unittest.skipUnless(sys.platform=='win32','Uses the Windows desktop spelling engine')
    def test_windows_proofing_and_project_vocabulary(self):
        with tempfile.TemporaryDirectory() as directory:
            dictionary=Path(directory)/'dictionary.txt'
            dictionary.write_text('qwertycustomterm',encoding='utf-8')
            with patch.dict(os.environ,{'STUDIO_TAG_DICTIONARY':str(dictionary)}):
                response=self.client.post('/studio/search/proofread?profile=fixture',
                    json={'text':'qwertycustomterm moutnain landscape'})
            self.assertEqual(response.status_code,200)
            issues=response.json()['data']
            self.assertEqual([i['word'] for i in issues],['moutnain'])
            self.assertIn('mountain',issues[0]['suggestions'])

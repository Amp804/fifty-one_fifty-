from contextlib import ExitStack, closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from library_manager.api.app import create_app
from library_manager.studio_people import migrate
from library_manager.studio_people_associations import migrate as associations
from library_manager.studio_person_attributes import migrate as attributes, update, save_definition
from library_manager.studio_image_classification import migrate as classification
from library_manager.structured_attribute_search import Search, compile_person, gallery_predicate
from library_manager.db.readonly import ReadOnlySQLite
from tools.create_studio_move_fixture import create_move_fixture

from tests.studio_fixture_paths import PEOPLE_FIXTURE_AREA as AREA, people_fixture_environment


def predicate(field, op, *values, unit=None):
    return dict(type='attribute', field=field, op=op, values=list(values), unit=unit)


def group(op, *children):
    return dict(type='group', op=op, children=list(children))


class StructuredSearchTests(unittest.TestCase):
    def setUp(self):
        AREA.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=AREA)
        self.root = Path(self.temp.name) / 'fixture'
        config = create_move_fixture(self.root, 120 if self._testMethodName == 'test_scalable_indexed_predicates' else 6)
        self.path = self.root / 'studio_demo.sqlite'
        self.env = ExitStack()
        self.env.enter_context(people_fixture_environment(dict(LIBRARY_MANAGER_CONFIG=str(config),
            LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE='1', STUDIO_FIXTURE_OPERATIONS_ROOT=str(self.root),
            STUDIO_ENABLE_FIXTURE_PEOPLE='1', STUDIO_ENABLE_FIXTURE_FILE_OPERATIONS='0')))
        migrate('fixture'); attributes('fixture'); classification('fixture'); associations('fixture')
        with closing(sqlite3.connect(self.path)) as conn:
            self.people = dict(conn.execute('SELECT identity_id,person_uuid FROM identities'))
            conn.execute('DELETE FROM file_identity_links')
            conn.executemany('INSERT INTO file_identity_links(file_id,identity_id,source,link_type) VALUES (?,?,?,?)',
                [(1,1,'manual','manual_confirmed'), (1,2,'manual','manual_confirmed'),
                 (2,1,'manual','manual_confirmed'), (3,2,'manual','manual_confirmed'),
                 (4,1,'manual','manual_suggested'), (5,1,'manual','manual_rejected'),
                 (6,1,'manual','manual_confirmed')])
            conn.execute("INSERT INTO studio_image_classifications VALUES (1,'nsfw','manual','now','now')")
            conn.execute("INSERT INTO studio_image_classifications VALUES (2,'sfw','manual','now','now')")
            conn.commit()
        update('fixture', self.people[1], [
            dict(key='race', state='known', value=['Example A', 'Example B'], source='manual'),
            dict(key='sex', state='known', value=['Example X'], source='manual'),
            dict(key='height', state='known', value=70, unit='in', source='manual'),
            dict(key='complexion', state='unknown', source='manual')])
        update('fixture', self.people[2], [
            dict(key='race', state='known', value=['Example C'], source='manual'),
            dict(key='sex', state='known', value=['Example Y'], source='manual'),
            dict(key='height', state='known', value=1.9, unit='m', source='manual')])
        self.client = TestClient(create_app(studio_fixture=True))

    def tearDown(self):
        self.client.close(); self.env.close(); self.temp.cleanup()

    def search(self, person=None, target='people', **kwargs):
        body = dict(target=target, person=person, **kwargs)
        response = self.client.post('/studio/search/attributes?profile=fixture', json=body)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()['data']

    def ids(self, person=None, target='people', **kwargs):
        key = 'identity_id' if target == 'people' else 'file_id'
        return [r[key] for r in self.search(person, target, **kwargs)['items']]

    def test_logic_and_multivalues(self):
        self.assertEqual(self.ids(predicate('race','all','example a','EXAMPLE B')), [1])
        self.assertEqual(self.ids(predicate('race','any','example a','example c')), [1,2])
        self.assertEqual(self.ids(predicate('race','exclude','example b')), [2])
        combined = group('and', predicate('race','contains','ample a'),
                         group('not', predicate('sex','exact','example y')))
        self.assertEqual(self.ids(combined), [1])
        self.assertEqual(self.ids(group('or', predicate('race','exact','example a'),
                                        predicate('race','exact','example c'))), [1,2])
        self.assertEqual(self.ids(predicate('race','contains','%')), [])
        self.assertEqual(self.ids(predicate('race','exact',"x' OR 1=1 --")), [])

    def test_units_unknown_missing(self):
        self.assertEqual(self.ids(predicate('height','range',69,71,unit='in')), [1])
        self.assertEqual(self.ids(predicate('height','range',1.77,1.79,unit='m')), [1])
        self.assertEqual(self.ids(predicate('height','min',6,unit='ft')), [2])
        self.assertEqual(self.ids(predicate('height','max',177.8,unit='cm')), [1])
        self.assertEqual(self.ids(predicate('complexion','unknown')), [1])
        self.assertEqual(self.ids(predicate('complexion','missing')), [2])
        self.assertEqual(self.ids(predicate('ethnicity','missing')), [1,2])

    def test_same_person_gallery_classes_and_pagination(self):
        split = group('and', predicate('race','exact','example a'), predicate('sex','exact','example y'))
        self.assertEqual(self.ids(split, 'gallery'), [])
        matched = group('and', predicate('race','exact','example a'), predicate('sex','exact','example x'))
        self.assertEqual(self.ids(matched, 'gallery'), [1,2,6])
        self.assertEqual(self.ids(None, 'gallery', classifications=['unclassified']), [3,4,5,6])
        self.assertEqual(self.ids(matched, 'gallery', classifications=['sfw','nsfw']), [1,2])
        self.assertEqual(self.ids(matched, classifications=['sfw']), [1])
        first = self.search(matched,'gallery',limit=1)
        self.assertTrue(first['has_more'])
        self.assertEqual(self.ids(matched,'gallery',offset=1,limit=1), [2])
        self.assertEqual(self.ids(matched,'gallery',offset=2,limit=1), [6])
        self.assertFalse(self.search(matched,'gallery',offset=2,limit=1)['has_more'])
        any_person = predicate('race','any','example a','example c')
        self.assertEqual(self.ids(any_person,'gallery'), [1,2,3,6])

    def test_custom_types_serialization_and_no_mutation(self):
        for key,kind,units in [('score','number',['points']),('interval','range',[]),('active','boolean',[])]:
            save_definition('fixture',dict(key=key,label=key,kind=kind,choices=[],units=units))
        update('fixture', self.people[1], [dict(key='score',state='known',value=12,unit='points',source='manual'),
            dict(key='interval',state='known',value={'min':10,'max':20},source='manual'),
            dict(key='active',state='known',value=True,source='manual')])
        expr = group('and',predicate('score','min',12,unit='points'),
                     predicate('interval','range',10,20),predicate('active','exact',True))
        before = self.path.read_bytes()
        result = self.search(expr)
        restored = Search.model_validate_json(json.dumps(result['search']))
        self.assertEqual(Search.model_validate(restored.model_dump()), restored)
        self.assertEqual(self.ids(expr), [1])
        # New client restores the serialized contract without an in-memory session.
        with TestClient(create_app(studio_fixture=True)) as client:
            response = client.post('/studio/search/attributes?profile=fixture',json=restored.model_dump())
            self.assertEqual(response.json()['data']['items'], result['items'])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.ids(predicate('interval','min',15)), [])

    def test_invalid_contract_and_production_rejection(self):
        cases = [dict(target='people', person=predicate('bogus','exact','x')),
                 dict(target='people', person=predicate('race','min',2)),
                 dict(target='people', person=predicate('height','min','2',unit='cm')),
                 dict(target='people', person=predicate('height','min',2,unit='bogus')),
                 dict(target='people', person=predicate('height','range',20,10,unit='cm')),
                 dict(target='people', person=predicate('race','unknown','x')),
                 dict(target='people', person=predicate('race','exact','x','y')),
                 dict(target='people', person=predicate('race','sql','x')),
                 dict(target='people', version='future'),dict(target='people',sql='SELECT 1'),
                 dict(target='people', person_match='different_people'),dict(target='people',limit=1000)]
        nested = predicate('race','missing')
        for _ in range(7): nested=group('and',nested)
        cases.append(dict(target='people',person=nested))
        cases.append(dict(target='people',person=group('and',*[group('or',*[predicate('race','missing') for _ in range(32)]) for _ in range(3)])))
        for body in cases:
            with self.subTest(body=body):
                response=self.client.post('/studio/search/attributes?profile=fixture',json=body)
                self.assertEqual(response.status_code,422,response.text)
                self.assertIn('detail',response.json())
        # Enabling fixture features cannot redirect this API to production.
        response=self.client.post('/studio/search/attributes?profile=production',json={'target':'people'})
        self.assertEqual(response.status_code,403)

    def test_existing_gallery_and_people_adapters(self):
        attributes=dict(target='gallery',person=predicate('race','exact','example a'))
        response=self.client.post('/studio/search/query?profile=fixture&q=002',json={'attributes':attributes})
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual([r['file_id'] for r in response.json()['data']['items']],[2])
        response=self.client.post('/studio/search/query?profile=fixture',json={'parents':[{'attributes':attributes}],'attributes':dict(target='gallery',classifications=['sfw'])})
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual([r['file_id'] for r in response.json()['data']['items']],[2])
        response=self.client.post('/studio/search/attributes?profile=fixture&cards=true&alias=alex_demo',json=dict(target='people',person=predicate('race','exact','example a')))
        self.assertEqual(response.status_code,200,response.text)
        row=response.json()['data']['items'][0]
        self.assertEqual(row['identity_id'],1)
        self.assertIn('photo_count',row)
        for body in [{'attributes':attributes},{'parents':[{'attributes':attributes}]}]:
            with patch('library_manager.api.studio.repository',side_effect=AssertionError('Must guard before accessing production')):
                response=self.client.post('/studio/search/query?profile=production',json=body)
                self.assertEqual(response.status_code,403,response.text)

    def test_scalable_indexed_predicates(self):
        with closing(sqlite3.connect(self.path)) as conn:
            conn.executemany("INSERT INTO file_identity_links(file_id,identity_id,source,link_type) VALUES (?,1,'manual','manual_confirmed')",[(fid,) for fid in range(7,121)])
            for pid in range(10,2010):
                conn.execute("INSERT INTO identities(identity_id,identity_type,canonical_label,person_uuid) VALUES (?,'person',?,?)",(pid,f'Synthetic {pid}',str(uuid4())))
                conn.execute("INSERT INTO studio_person_attribute_values VALUES (?,'race','known','[]','[]',NULL,'manual',NULL,'now','now')",(pid,))
                conn.execute("INSERT INTO studio_person_attribute_terms VALUES (?,'race',0,?,NULL)",(pid,'example a' if pid%2 else 'example c'))
            conn.commit()
            db=ReadOnlySQLite(self.path)
            expr=Search(target='people',person=predicate('race','exact','example a')).person
            clause,args=compile_person(db,expr)
            plan=[r[3] for r in conn.execute('EXPLAIN QUERY PLAN SELECT i.identity_id FROM identities i WHERE '+clause,args)]
            self.assertTrue(any('studio_person_attr_text' in row for row in plan),plan)
            self.assertFalse(any('SCAN studio_person_attribute_terms' in row for row in plan),plan)
            numeric,args2=compile_person(db,Search(target='people',person=predicate('height','min',170,unit='cm')).person)
            number_plan=[r[3] for r in conn.execute('EXPLAIN QUERY PLAN SELECT i.identity_id FROM identities i WHERE '+numeric,args2)]
            self.assertTrue(any('studio_person_attr_number' in row for row in number_plan),number_plan)
            gallery=Search(target='gallery',person=predicate('race','exact','example a'))
            gallery_sql,gallery_args=gallery_predicate(db,gallery)
            gallery_plan=[r[3] for r in conn.execute('EXPLAIN QUERY PLAN SELECT f.file_id FROM files f WHERE '+gallery_sql,gallery_args)]
            self.assertTrue(any('studio_people_links_person' in row for row in gallery_plan),gallery_plan)
            self.assertFalse(any('SCAN f ' in row for row in gallery_plan),gallery_plan)
            self.assertTrue(any('studio_person_attr_text' in row for row in gallery_plan),gallery_plan)
        self.assertEqual(len(self.search(expr.model_dump(),limit=60)['items']),60)
        self.assertTrue(self.search(expr.model_dump(),limit=60)['has_more'])
        counts={}
        original=ReadOnlySQLite.fetch_all
        for target in ('people','gallery'):
            for limit in (1,60):
                calls=[]
                def counted(db,sql,*args,**kwargs):
                    calls.append(sql)
                    return original(db,sql,*args,**kwargs)
                with patch.object(ReadOnlySQLite,'fetch_all',counted):
                    result=self.search(expr.model_dump(),target,limit=limit)
                    self.assertEqual(len(result['items']),limit)
                counts[f'{target}_{limit}']=len(calls)
            self.assertLessEqual(counts[f'{target}_60']-counts[f'{target}_1'],5,counts)
        (Path(self.temp.name)/'structured-search-query-plan.json').write_text(json.dumps({'people':plan,'numeric':number_plan,'gallery':gallery_plan,'query_counts':counts},indent=2))


if __name__ == '__main__':
    unittest.main()

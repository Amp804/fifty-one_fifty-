"""Custom definitions stay inside the marked disposable Studio fixture."""
from contextlib import closing
import sqlite3
import unittest

class PortableFixtureAttributes(unittest.TestCase):
    def test_custom_definition_and_production_rejection(self):
        from tests.test_studio_people import FixturePeopleTests
        fixture = FixturePeopleTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        fixture.call('POST', '/migrate')
        client = fixture.client
        base = '/studio/person-attributes'
        migrated = client.post(base + '/migrate?profile=fixture')
        self.assertEqual(migrated.status_code, 200, migrated.text)
        with closing(sqlite3.connect(fixture.db)) as conn:
            self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 1)
        created = client.post(base + '/definitions?profile=fixture', json={
            'key': 'portable_score', 'label': 'Portable score', 'kind': 'number',
            'minimum': 0, 'maximum': 10,
        })
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json()['data']['label'], 'Portable score')
        person = fixture.call('GET')['items'][0]['person_uuid']
        saved = client.put(base + '/people/' + person + '?profile=fixture', json={
            'changes': [{'key': 'portable_score', 'state': 'known', 'value': 7}]
        })
        self.assertEqual(saved.status_code, 200, saved.text)
        values = client.get(base + '/people/' + person + '?profile=fixture').json()['data']['items']
        self.assertEqual(next(item['value'] for item in values if item['key'] == 'portable_score'), 7)
        rejected = client.post(base + '/definitions?profile=production', json={
            'key': 'blocked', 'label': 'Blocked', 'kind': 'text'
        })
        self.assertNotEqual(rejected.status_code, 200)
        fixture.call('POST', '/migrate')
        self.assertEqual(client.post(base + '/migrate?profile=fixture').status_code, 200)


if __name__ == '__main__':
    unittest.main()

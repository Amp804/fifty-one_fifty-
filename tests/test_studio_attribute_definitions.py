"""Phase A verification with a disposable organizational workspace and catalog."""
from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from library_manager import studio_backup as backup, studio_organization as org
from tests import test_studio_organization as fixture


DEFS = 'person-attributes/definitions'


class DefinitionTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture.WorkspaceTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.call = self.fixture.call
        self.config = self.fixture.config
        self.db = self.fixture.ws.database
        archive = patch.object(backup, 'ARCHIVE', self.db.parent.parent / 'archive')
        archive.start()
        self.addCleanup(archive.stop)

    def tearDown(self):
        self.assertEqual(hashlib.sha256(self.fixture.catalog.read_bytes()).digest(), self.fixture.original)

    def migrate(self):
        org.migrate_attributes(self.config)

    def create(self, **body):
        return self.call(DEFS, 'POST', dict(key='score', label='Score', kind='number', **body))

    def set_value(self, person, value, status=200, **extras):
        change = dict(key='score', state='known', value=value, **extras)
        return self.call('person-attributes/people/' + person, 'PUT', dict(changes=[change]), status)

    def review(self, **body):
        return self.call(DEFS + '/score/preview', 'POST', body)

    def apply(self, **body):
        review = self.review(**body)
        self.assertEqual(review['blockers'], [])
        return self.call(DEFS + '/score', 'PATCH', dict(body, preview_token=review['preview_token']))

    def test_empty_workspace_repeatable_migration_and_retrieval(self):
        self.migrate()
        self.migrate()
        self.create(description='An example', category='Review', subcategory='Ratings', display_order=3)
        result = self.call(DEFS + '/score')
        self.assertEqual((result['key'], result['description'], result['subcategory'], result['display_order']),
                         ('score', 'An example', 'Ratings', 3))
        self.assertTrue(result['enabled'])
        self.assertFalse(result['archived'])
        self.call(DEFS, 'POST', dict(key='score', label='Duplicate key', kind='number'), 409)
        self.call(DEFS + '/height', 'PATCH', dict(archived=True), 422)
        self.call(DEFS + '/absent', 'PATCH', dict(label='Missing'), 404)
        org.activate(self.config)
        self.assertEqual(self.call(DEFS + '/score'), result)

    def test_upgrade_preserves_values_history_searches_and_backups(self):
        self.call(DEFS + '/score', 'PUT', dict(key='score', label='Legacy score', kind='number'))
        person = self.fixture.assign()
        self.set_value(person, 3, source='reviewed', evidence='Synthetic review')
        route = 'person-attributes/people/' + person
        before = self.call(route), self.call(route + '/history')
        saved = []
        for target, kind in [('people', 'saved'), ('gallery', 'smart')]:
            attr = dict(target=target, person=dict(type='attribute', field='score', op='exact', values=[3]))
            item = self.call('saved-searches', 'POST', dict(name=target, kind=kind,
                             definition=dict(target=target, attributes=attr)))
            saved.append('saved-searches/' + item['search_uuid'] + '/run')
        original = backup.run_backup()['outcome']['primary']
        self.migrate()
        self.assertEqual((self.call(route), self.call(route + '/history')), before)
        impact = self.review(archived=True)
        self.assertEqual((impact['saved_searches'], impact['smart_collections']), (1, 1))
        self.assertEqual(self.apply(label='New display name', archived=True)['key'], 'score')
        self.assertEqual([len(self.call(path)['items']) for path in saved], [1, 1])
        self.set_value(person, 4, 422)
        self.assertFalse(self.apply(archived=False, enabled=False)['archived'])
        self.set_value(person, 4, 422)
        self.apply(enabled=True)
        current = backup.run_backup()['outcome']['primary']
        for snapshot, label in [(original, 'Legacy score'), (current, 'New display name')]:
            backup.restore(snapshot, snapshot)
            org.activate(self.config)
            self.assertEqual(self.call(DEFS + '/score')['label'], label)
            self.assertEqual((self.call(route), self.call(route + '/history')), before)
            self.assertEqual([len(self.call(path)['items']) for path in saved], [1, 1])
        self.assertTrue(Path(self.db).is_file())

    def test_numeric_validation_preview_conflicts_and_atomic_edits(self):
        self.migrate()
        self.call(DEFS, 'POST', dict(key='score', label='Distance', kind='measurement', units=['m','km'],
                                     default_unit='m', minimum=0, maximum=10, precision=2))
        person = self.fixture.assign()
        self.set_value(person, 7.25)
        route = 'person-attributes/people/' + person
        self.assertEqual(self.call(route)['items'][0]['unit'], 'm')
        self.set_value(person, 7.251, 422)
        self.set_value(person, 11, 422)
        impact = self.review(maximum=7)
        self.assertEqual(impact['incompatible_values'], 1)
        self.call(DEFS + '/score', 'PATCH', dict(maximum=7, label='Cannot save', preview_token=impact['preview_token']), 422)
        self.assertEqual(self.call(DEFS + '/score')['label'], 'Distance')
        self.assertTrue(self.review(kind='number')['blockers'])
        self.assertTrue(self.review(units=['km'], default_unit='km')['blockers'])
        token = self.review(archived=True)['preview_token']
        self.call(DEFS + '/score', 'PATCH', dict(label='Renamed'))
        self.call(DEFS + '/score', 'PATCH', dict(archived=True, preview_token=token), 409)
        self.call(DEFS + '/score', 'PATCH', dict(archived=True), 409)
        self.apply(maximum=8, default_unit='km')
        self.set_value(person, 5)
        self.assertEqual(self.call(route)['items'][0]['unit'], 'km')

    def test_migration_rolls_back_partial_schema(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute('ALTER TABLE studio_person_attribute_definitions ADD COLUMN category TEXT')
        with self.assertRaises(sqlite3.OperationalError):
            self.migrate()
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 0)
            columns = {row[1] for row in conn.execute('PRAGMA table_info(studio_person_attribute_definitions)')}
            self.assertNotIn('description', columns)
            self.assertIn('category', columns)

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import struct
import tempfile
import unittest

from library_manager.asset_identity import read_asset_identities
from library_manager.config import load_config
from library_manager.db.readonly import QueryTimeoutError, ReadOnlySQLite
from library_manager.studio import StudioRepository
from library_manager.studio_search import SPACES, Search
from tools.create_studio_demo import create_demo


class LegacyEnrichmentRepository(StudioRepository):
    """Independent copy of the per-file metadata queries before page batching."""

    def enrich(self, rows, caps):
        if not rows:
            return
        uuids = read_asset_identities(self.db, [r['file_id'] for r in rows], lookup_only=True)
        for row in rows:
            fid = row['file_id']
            row['asset_id'] = uuids.get(fid)
            row['tags'] = self.db.fetch_all('''SELECT tag, tag_norm, source FROM image_tags
                WHERE file_id=? ORDER BY tag_norm LIMIT 51''', [fid]) if caps['tags'] else []
            row['people'] = self.db.fetch_all('''SELECT DISTINCT i.identity_id, i.canonical_label
                FROM file_identity_links l JOIN identities i ON i.identity_id=l.identity_id
                WHERE l.file_id=? AND LOWER(TRIM(i.identity_type))='person'
                  AND LOWER(TRIM(l.source))='manual' AND LOWER(TRIM(l.link_type))='manual_confirmed'
                ORDER BY i.identity_id LIMIT 21''', [fid]) if caps['people'] else []
            row['aliases'] = self.db.fetch_all('''SELECT DISTINCT i.identity_id, a.alias_text
                FROM file_identity_links l JOIN identities i ON i.identity_id=l.identity_id
                JOIN identity_aliases a ON a.identity_id=i.identity_id
                WHERE l.file_id=? AND LOWER(TRIM(i.identity_type))='person'
                  AND LOWER(TRIM(l.source))='manual' AND LOWER(TRIM(l.link_type))='manual_confirmed'
                ORDER BY i.identity_id, a.alias_text LIMIT 51''', [fid]) if caps['aliases'] else []
            for key, limit in (('tags', 50), ('people', 20), ('aliases', 50)):
                row[key + '_truncated'] = len(row[key]) > limit
                row[key] = row[key][:limit]
            row['primary_alias'] = None
            row['embedding_info'] = []
            for table, model in (('face_embeddings', 'model'), ('image_embeddings', 'model'),
                                 ('file_visual_embeddings', 'model_name')):
                columns = self.columns(table)
                fields = [c for c in (model, 'model_version', 'embedding_dim', 'status',
                                      'preprocess_policy') if c in columns]
                if {'file_id', model} <= columns:
                    records = self.db.fetch_all(f'SELECT {",".join(fields)} FROM {table} WHERE file_id=? LIMIT 6', [fid])
                    row['embedding_info'].extend(dict(kind=table, **record) for record in records)
            try:
                path = self.resolve_path(row)
                row.update(available=True, location_uri=path.as_uri(), folder_uri=path.parent.as_uri(),
                           availability_reason=None)
            except QueryTimeoutError:
                raise
            except (OSError, ValueError) as exc:
                row.update(available=False, location_uri=None, folder_uri=None, availability_reason=str(exc))


class StudioEnrichmentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cls.config = load_config(create_demo(Path(cls.temp.name) / 'demo', 59))
        cls.path = cls.config.database.fixture_path
        with closing(sqlite3.connect(cls.path)) as conn:
            # A new file record has no UUID, metadata or physical media yet.
            conn.execute('''INSERT INTO files(file_id,path,root_name,relative_path,filename)
                VALUES (60,'unused','demo','missing.jpg','missing.jpg')''')
            conn.execute('DELETE FROM image_tags WHERE file_id=3')
            conn.execute('DELETE FROM file_identity_links WHERE file_id=3')
            conn.execute("UPDATE files SET filename='collision.jpg' WHERE file_id IN (4,5)")
            conn.execute("UPDATE identities SET canonical_label='Duplicate name' WHERE identity_id IN (1,2)")
            conn.executemany('INSERT INTO image_tags VALUES (1,?,?,?)',
                             [(f'Tag {i:02}', f'tag_{i:02}', 'manual') for i in range(55, 0, -1)])
            conn.executemany('INSERT INTO image_tags VALUES (1,?,?,?)',
                             [('Duplicate tag', 'tag_01', 'source_a'), ('Duplicate tag', 'tag_01', 'source_a')])
            conn.executemany('INSERT INTO identity_aliases VALUES (1,?)',
                             [(f'alias_{i:02}',) for i in range(55, 0, -1)])
            conn.executemany('INSERT INTO identity_aliases VALUES (?,?)',
                             [(1, 'alias_01'), (3, 'unconfirmed folder alias')])
            conn.execute("INSERT INTO file_identity_links VALUES (1,1,'manual','manual_confirmed')")
            conn.executemany('INSERT INTO identities(identity_id,identity_type,canonical_label) VALUES (?,?,?)',
                             [(i, ' PERSON ', 'Duplicate name') for i in range(10, 31)])
            conn.executemany('INSERT INTO file_identity_links VALUES (2,?,?,?)',
                             [(i, ' MANUAL ', ' MANUAL_CONFIRMED ') for i in range(10, 31)])
            conn.execute("INSERT INTO identity_aliases VALUES (30,'last person outside people cap')")
            conn.execute("INSERT INTO file_identity_links VALUES (1,30,'model','suggestion')")
            conn.execute("INSERT INTO file_identity_links VALUES (1,2,'manual','manual_confirmed')")
            conn.execute('ALTER TABLE face_embeddings ADD COLUMN model TEXT')
            conn.execute('ALTER TABLE face_embeddings ADD COLUMN embedding BLOB')
            conn.execute('CREATE INDEX face_card_order ON face_embeddings(file_id,status)')
            conn.execute('CREATE TABLE image_embeddings(file_id INTEGER, model TEXT, model_version TEXT, embedding_dim INTEGER, embedding BLOB, preprocess_policy TEXT)')
            conn.execute('CREATE INDEX image_card_lookup ON image_embeddings(file_id)')
            keys = SPACES['dino'].keys
            columns = ','.join(k + (' INTEGER' if isinstance(v, int) else ' TEXT') for k,v in keys.items())
            conn.execute(f'CREATE TABLE file_visual_embeddings(file_id INTEGER,embedding BLOB,{columns})')
            conn.execute('CREATE INDEX visual_card_lookup ON file_visual_embeddings(file_id)')
            for fid in (2, 1):
                for i in range(8, 0, -1):
                    conn.execute('INSERT INTO face_embeddings(file_id,model,status,embedding) VALUES (?,?,?,?)',
                                 (fid, f'face-{i}', f'status-{i}', b'blob must not be returned'))
                    conn.execute('INSERT INTO image_embeddings VALUES (?,?,?,?,?,?)',
                                 (fid, f'image-{i}', None, 256, b'blob', 'synthetic'))
            for fid in range(1, 60):
                vector = struct.pack('<1024f', 1.0, fid / 60, *([0.0] * 1022))
                values = [fid, vector, *keys.values()]
                conn.execute('INSERT INTO file_visual_embeddings VALUES (' + ','.join('?' for _ in values) + ')', values)
                if fid in (1, 2):
                    for i in range(7):
                        alternate = keys | {'model_revision': 'untrusted', 'model_version': f'alternate-{i}'}
                        values = [fid, b'blob', *alternate.values()]
                        conn.execute('INSERT INTO file_visual_embeddings VALUES (' + ','.join('?' for _ in values) + ')', values)
            conn.commit()

    def repository(self, cls=StudioRepository, path=None):
        return cls(ReadOnlySQLite(path or self.path), self.config)

    def test_legacy_payload_equivalence_and_independent_limits(self):
        actual = self.repository().browse(limit=60)
        expected = self.repository(LegacyEnrichmentRepository).browse(limit=60)
        self.assertEqual(actual, expected)
        by_id = {r['file_id']: r for r in actual['items']}
        self.assertEqual(list(by_id), list(range(1, 61)))
        first, second, third, missing = (by_id[n] for n in (1, 2, 3, 60))
        self.assertEqual([p['identity_id'] for p in first['people']], [1, 2])
        self.assertEqual([p['canonical_label'] for p in first['people']], ['Duplicate name'] * 2)
        self.assertEqual(len(first['tags']), 50)
        self.assertTrue(first['tags_truncated'])
        self.assertEqual(sum(t['tag'] == 'Duplicate tag' for t in first['tags']), 2)
        self.assertEqual(len(first['aliases']), 50)
        self.assertTrue(first['aliases_truncated'])
        self.assertEqual(sum(a['alias_text'] == 'alias_01' for a in first['aliases']), 1)
        self.assertIsNone(first['primary_alias'])
        self.assertEqual(len(second['people']), 20)
        self.assertTrue(second['people_truncated'])
        self.assertNotIn(30, [p['identity_id'] for p in second['people']])
        self.assertIn({'identity_id': 30, 'alias_text': 'last person outside people cap'}, second['aliases'])
        self.assertEqual(len(first['embedding_info']), 18)
        self.assertEqual(len(second['embedding_info']), 18)
        self.assertEqual([r['kind'] for r in first['embedding_info']],
                         ['face_embeddings'] * 6 + ['image_embeddings'] * 6 + ['file_visual_embeddings'] * 6)
        self.assertTrue(all('embedding' not in r for r in first['embedding_info']))
        for row in (third, missing):
            for field in ('tags', 'people', 'aliases'):
                self.assertEqual(row[field], [])
                self.assertFalse(row[field + '_truncated'])
        self.assertIsNone(missing['asset_id'])
        self.assertEqual(missing['embedding_info'], [])
        self.assertFalse(missing['available'])
        self.assertIsNone(missing['location_uri'])
        self.assertIsNotNone(missing['availability_reason'])
        self.assertEqual(by_id[4]['filename'], by_id[5]['filename'])
        self.assertNotEqual(by_id[4]['asset_id'], by_id[5]['asset_id'])
        self.assertNotEqual(by_id[4]['location_uri'], by_id[5]['location_uri'])
        for fid in (1, 2, 60):
            with self.subTest(file_id=fid):
                self.assertEqual(self.repository().detail(fid), self.repository(LegacyEnrichmentRepository).detail(fid))

    def test_missing_optional_metadata_contract(self):
        path = Path(self.temp.name) / 'sparse.sqlite'
        with closing(sqlite3.connect(self.path)) as source, closing(sqlite3.connect(path)) as target:
            source.backup(target)
            for table in ('identity_aliases', 'file_identity_links', 'identities', 'image_tags',
                          'face_embeddings', 'image_embeddings', 'file_visual_embeddings'):
                target.execute(f'DROP TABLE {table}')
            target.commit()
        actual = self.repository(path=path).browse(limit=2)
        expected = self.repository(LegacyEnrichmentRepository, path=path).browse(limit=2)
        self.assertEqual(actual, expected)
        for row in actual['items']:
            self.assertEqual([row[k] for k in ('tags', 'people', 'aliases', 'embedding_info')], [[], [], [], []])

    def test_ranked_page_keeps_scores_order_and_metadata(self):
        query = Search(mode='dino', anchor=3, result_limit=60)
        actual = self.repository().browse(advanced=query, offset=1, limit=48)
        expected = self.repository(LegacyEnrichmentRepository).browse(advanced=query, offset=1, limit=48)
        for result in (actual, expected):
            result.pop('catalog_ms')
        self.assertEqual(actual, expected)
        self.assertEqual([row['file_id'] for row in actual['items']], actual['ranked_ids'][1:49])
        self.assertNotEqual(actual['ranked_ids'], sorted(actual['ranked_ids']))

    def test_metadata_query_count_bounded_by_page_not_by_file(self):
        counts = {}
        for limit in (1, 48, 60):
            repo = self.repository()
            self.assertEqual(len(repo.browse(limit=limit)['items']), limit)
            counts[limit] = len(repo.db.query_log)
        self.assertLessEqual(max(counts.values()) - min(counts.values()), 5, counts)


if __name__ == '__main__':
    unittest.main()

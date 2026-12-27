"""Manual image classifications for explicitly marked Studio fixtures."""
from __future__ import annotations
from contextlib import closing
import sqlite3
from uuid import UUID, uuid4
from library_manager.studio_people import checked_context, columns, transaction, now


def migrate(profile):
    with transaction(profile) as conn:
        conn.execute('''CREATE TABLE IF NOT EXISTS studio_image_classifications (
            file_id INTEGER PRIMARY KEY REFERENCES files(file_id),
            classification TEXT NOT NULL CHECK(classification IN ('sfw','nsfw','unclassified')),
            provenance TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)''')
        conn.execute('''CREATE TABLE IF NOT EXISTS studio_image_classification_history (
            event_id TEXT PRIMARY KEY, operation_id TEXT NOT NULL, file_id INTEGER NOT NULL,
            previous TEXT, classification TEXT NOT NULL, provenance TEXT NOT NULL, created_at TEXT NOT NULL)''')
        if not {'file_id','classification','provenance','created_at','updated_at'} <= columns(conn,'studio_image_classifications'):
            raise ValueError('Conflicting image-classification schema.')
        if not {'event_id','operation_id','file_id','previous','classification','provenance','created_at'} <= columns(conn,'studio_image_classification_history'):
            raise ValueError('Conflicting image-classification history schema.')
        conn.execute('CREATE INDEX IF NOT EXISTS studio_image_classification_kind ON studio_image_classifications(classification,file_id)')
        conn.execute('CREATE INDEX IF NOT EXISTS studio_image_classification_history_file ON studio_image_classification_history(file_id,created_at)')
        return {'ready':True}


def read(profile, image_uuid):
    try: key=str(UUID(image_uuid))
    except (ValueError,TypeError,AttributeError) as exc: raise ValueError('Invalid image UUID.') from exc
    from library_manager.studio_people import read_database
    with closing(read_database(profile)) as conn:
        row=conn.execute('''SELECT c.classification,c.provenance,c.created_at,c.updated_at FROM asset_identities a
            LEFT JOIN studio_image_classifications c ON c.file_id=a.file_id WHERE a.asset_id=?''',(key,)).fetchone()
        if row is None: raise KeyError('Image not found.')
        return {'image_uuid':key,'classification':row[0] or 'unclassified','provenance':row[1], 'created_at':row[2], 'updated_at':row[3]}


def set_classification(profile, image_uuids, classification):
    if classification not in {'sfw','nsfw','unclassified'}: raise ValueError('Unsupported classification.')
    if not 1<=len(image_uuids)<=200: raise ValueError('Select between 1 and 200 photos.')
    try: keys=[str(UUID(x)) for x in image_uuids]
    except (ValueError,TypeError,AttributeError) as exc: raise ValueError('Invalid image UUID.') from exc
    if len(set(keys))!=len(keys): raise ValueError('Duplicate image UUIDs.')
    with transaction(profile, image_uuids=keys) as conn:
        placeholders=','.join('?' for _ in keys)
        rows=conn.execute(f'''SELECT a.asset_id, f.file_id,c.classification FROM asset_identities a
            JOIN files f ON f.file_id=a.file_id LEFT JOIN studio_image_classifications c ON c.file_id=f.file_id
            WHERE a.asset_id IN ({placeholders})''',keys).fetchall()
        if len(rows)!=len(keys): raise ValueError('One or more registered images were not found; no changes made.')
        if profile == 'organization':
            from library_manager.studio_organization import bind_images
            bind_images(conn, {r['asset_id']: r['file_id'] for r in rows})
        stamp=now();operation=str(uuid4())
        for row in rows:
            previous=row['classification']
            if previous==classification: continue
            conn.execute('''INSERT INTO studio_image_classifications VALUES (?,?,?,?,?)
                ON CONFLICT(file_id) DO UPDATE SET classification=excluded.classification,
                provenance=excluded.provenance, updated_at=excluded.updated_at''',
                (row['file_id'],classification,'manual',stamp,stamp))
            conn.execute('INSERT INTO studio_image_classification_history VALUES (?,?,?,?,?,?,?)',
                (str(uuid4()),operation,row['file_id'],previous,classification,'manual',stamp))
        return {'operation_id':operation,'selected':len(rows),'changed':sum(r['classification']!=classification for r in rows)}

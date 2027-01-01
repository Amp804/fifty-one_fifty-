"""Editable identities in a guarded fixture or isolated organizational store.

The pilot initializes a new organizational schema without migrating the catalog.
This is not a production migration or a production write authorization.
"""
from __future__ import annotations

from contextlib import contextmanager, closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from uuid import UUID, uuid4

from library_manager.studio_file_operations import fixture_context, FixtureOperationsUnavailable
from library_manager.path_identity import path_is_equal_or_beneath
from library_manager.managed_file_move import _safe_root

ENABLE = 'STUDIO_ENABLE_FIXTURE_PEOPLE'
# The portable launcher designates its own disposable area; the owner default remains supported.
FIXTURE_AREA = Path(os.environ.get('STUDIO_PEOPLE_FIXTURE_AREA') or
                    (Path(tempfile.gettempdir()) / 'studio_people_phase1'))


def checked_context(profile, **kwargs):
    if profile == 'organization':
        from library_manager.studio_organization import current
        return current()
    if profile != 'fixture' or os.environ.get(ENABLE) != '1':
        raise FixtureOperationsUnavailable('People edits require an enabled disposable fixture.')
    try:
        area, _ = _safe_root(FIXTURE_AREA)
        root, _ = _safe_root(Path(os.environ.get('STUDIO_FIXTURE_OPERATIONS_ROOT', '')))
        if root == area or not path_is_equal_or_beneath(root, area):
            raise ValueError('Fixture must be inside the designated disposable run area.')
    except (ValueError, OSError) as exc:
        raise FixtureOperationsUnavailable(str(exc)) from exc
    return fixture_context(profile, enable_variable=ENABLE, **kwargs)
PERSON = "lower(trim(identity_type))='person'"
FIELDS = ('canonical_label', 'notes', 'person_favorite', 'person_pinned', 'created_at', 'updated_at')


def now():
    return datetime.now(timezone.utc).isoformat(timespec='microseconds')


@contextmanager
def transaction(profile, *, image_uuids=(), reverse_id=None):
    if profile == 'organization':
        from library_manager.studio_organization import transaction as isolated
        with isolated(image_uuids, reverse_id) as conn:
            yield conn
        return
    context = checked_context(profile)
    # mode=rw refuses to create a database. Recheck the marker and file identity
    # after taking the writer lock and before changing any database content.
    with closing(sqlite3.connect(context.database.as_uri() + '?mode=rw', uri=True, timeout=5)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        try:
            conn.execute('BEGIN IMMEDIATE')
            checked_context(profile, known=context)
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def read_database(profile):
    if profile == 'organization':
        from library_manager.studio_organization import reader
        return reader()
    context = checked_context(profile)
    return sqlite3.connect(context.database.as_uri() + '?mode=ro', uri=True)


def columns(conn, table):
    return {r['name'] for r in conn.execute(f'PRAGMA table_info("{table}")')}


def migrate(profile):
    """Add UUIDs and editing fields to person identities in a disposable catalog."""
    with transaction(profile) as conn:
        if not {'identity_id', 'identity_type', 'canonical_label'} <= columns(conn, 'identities'):
            raise ValueError('Unsupported identities schema.')
        if not {'identity_id', 'alias_text'} <= columns(conn, 'identity_aliases'):
            raise ValueError('Unsupported aliases schema.')
        additions = {'person_uuid': 'TEXT', 'notes': 'TEXT', 'person_favorite': 'INTEGER NOT NULL DEFAULT 0',
                     'person_pinned': 'INTEGER NOT NULL DEFAULT 0', 'created_at': 'TEXT', 'updated_at': 'TEXT'}
        existing = columns(conn, 'identities')
        for name, definition in additions.items():
            if name not in existing:
                conn.execute(f'ALTER TABLE identities ADD COLUMN {name} {definition}')
        conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS studio_person_uuid_unique ON identities(person_uuid) WHERE person_uuid IS NOT NULL')
        index = next((r for r in conn.execute('PRAGMA index_list(identities)') if r['name'] == 'studio_person_uuid_unique'), None)
        index_columns = [r['name'] for r in conn.execute('PRAGMA index_info(studio_person_uuid_unique)')]
        if index is None or not index['unique'] or index_columns != ['person_uuid']:
            raise ValueError('Conflicting person UUID index.')
        conn.execute('''CREATE TRIGGER IF NOT EXISTS studio_person_uuid_immutable
            BEFORE UPDATE OF person_uuid ON identities
            WHEN OLD.person_uuid IS NOT NULL AND NEW.person_uuid IS NOT OLD.person_uuid
            BEGIN SELECT RAISE(ABORT, 'person UUID is immutable'); END''')
        conn.execute('''CREATE TABLE IF NOT EXISTS studio_person_history (
            event_id TEXT PRIMARY KEY, person_uuid TEXT NOT NULL, action TEXT NOT NULL,
            before_json TEXT, after_json TEXT NOT NULL, created_at TEXT NOT NULL)''')
        conn.execute('CREATE INDEX IF NOT EXISTS studio_person_history_person ON studio_person_history(person_uuid, created_at, event_id)')
        count = 0
        for row in conn.execute(f'SELECT identity_id, person_uuid FROM identities WHERE {PERSON}').fetchall():
            if row['person_uuid']:
                if str(UUID(row['person_uuid'])) != row['person_uuid']:
                    raise ValueError('Existing person UUID is not canonical.')
            else:
                stamp = now()
                conn.execute('UPDATE identities SET person_uuid=?, created_at=COALESCE(created_at,?), updated_at=COALESCE(updated_at,created_at,?) WHERE identity_id=?',
                             (str(uuid4()), stamp, stamp, row['identity_id']))
                count += 1
        return {'migrated': count}


def require_schema(conn):
    if not {'person_uuid', *FIELDS} <= columns(conn, 'identities') or not columns(conn, 'studio_person_history'):
        raise ValueError('Run the fixture People migration first.')


def get_row(conn, person_uuid):
    try:
        key = str(UUID(person_uuid))
    except (ValueError, AttributeError):
        raise ValueError('Invalid person UUID.')
    row = conn.execute(f'SELECT * FROM identities WHERE person_uuid=? AND {PERSON}', (key,)).fetchone()
    if row is None:
        raise KeyError('Person not found.')
    return row


def snapshot(conn, row):
    aliases = [dict(x) for x in conn.execute('SELECT rowid AS _rowid_, * FROM identity_aliases WHERE identity_id=? ORDER BY rowid', (row['identity_id'],))]
    return {'fields': {key: row[key] for key in FIELDS}, 'aliases': aliases}


def public(conn, row, aliases=None):
    if aliases is None:
        aliases = conn.execute('SELECT rowid AS alias_id, alias_text FROM identity_aliases WHERE identity_id=? ORDER BY rowid', (row['identity_id'],)).fetchall()
    return {'identity_id': row['identity_id'], 'person_uuid': row['person_uuid'],
            'display_name': row['canonical_label'], 'notes': row['notes'],
            'favorite': bool(row['person_favorite']), 'pinned': bool(row['person_pinned']),
            'created_at': row['created_at'], 'updated_at': row['updated_at'],
            'aliases': [dict(a) for a in aliases]}


def record(conn, person_uuid, action, before, after):
    event_id = str(uuid4())
    conn.execute('INSERT INTO studio_person_history VALUES (?,?,?,?,?,?)',
                 (event_id, person_uuid, action, json.dumps(before, sort_keys=True) if before is not None else None,
                  json.dumps(after, sort_keys=True), now()))
    return event_id


def create(profile, data):
    with transaction(profile) as conn:
        require_schema(conn)
        stamp, key = now(), str(uuid4())
        cursor = conn.execute('''INSERT INTO identities(identity_type, canonical_label, person_uuid, notes,
            person_favorite, person_pinned, created_at, updated_at) VALUES ('person',?,?,?,?,?,?,?)''',
            (data.get('display_name'), key, data.get('notes'), int(data.get('favorite', False)), int(data.get('pinned', False)), stamp, stamp))
        row = get_row(conn, key)
        record(conn, key, 'create', None, snapshot(conn, row))
        return public(conn, row)


def mutate(profile, person_uuid, action, data=None, alias_id=None):
    with transaction(profile) as conn:
        require_schema(conn)
        row = get_row(conn, person_uuid)
        key, identity_id = row['person_uuid'], row['identity_id']
        before = snapshot(conn, row)
        if action == 'edit':
            mapping = {'display_name': 'canonical_label', 'notes': 'notes', 'favorite': 'person_favorite', 'pinned': 'person_pinned'}
            for name, value in data.items():
                if name not in mapping:
                    raise ValueError('Unknown person field.')
                if name in ('favorite', 'pinned'):
                    if value is None: raise ValueError('Favorite and pinned must be true or false.')
                    value = int(value)
                conn.execute(f'UPDATE identities SET {mapping[name]}=? WHERE identity_id=?', (value, identity_id))
        elif action == 'alias_add':
            conn.execute('INSERT INTO identity_aliases(identity_id,alias_text) VALUES (?,?)', (identity_id, data['alias_text']))
        elif action in ('alias_edit', 'alias_remove'):
            if action == 'alias_edit':
                result = conn.execute('UPDATE identity_aliases SET alias_text=? WHERE rowid=? AND identity_id=?', (data['alias_text'], alias_id, identity_id))
            else:
                result = conn.execute('DELETE FROM identity_aliases WHERE rowid=? AND identity_id=?', (alias_id, identity_id))
            if result.rowcount != 1: raise KeyError('Alias not found.')
        else:
            raise ValueError('Unknown edit.')
        conn.execute('UPDATE identities SET updated_at=? WHERE identity_id=?', (now(), identity_id))
        row = get_row(conn, key)
        record(conn, key, action, before, snapshot(conn, row))
        return public(conn, row)


def reverse(profile, person_uuid, event_id):
    with transaction(profile) as conn:
        require_schema(conn)
        row = get_row(conn, person_uuid)
        latest = conn.execute('SELECT * FROM studio_person_history WHERE person_uuid=? ORDER BY rowid DESC LIMIT 1', (row['person_uuid'],)).fetchone()
        if latest is None or latest['event_id'] != event_id or latest['before_json'] is None:
            raise RuntimeError('Only the most recent edit can be reversed.')
        before, after = json.loads(latest['before_json']), json.loads(latest['after_json'])
        current = snapshot(conn, row)
        if current != after:
            raise RuntimeError('Person changed since this edit; reversal blocked.')
        identity_id = row['identity_id']
        values = before['fields']
        conn.execute('UPDATE identities SET ' + ','.join(f'{k}=?' for k in FIELDS) + ' WHERE identity_id=?',
                     [*(values[k] for k in FIELDS), identity_id])
        old_aliases = {a['_rowid_']: a for a in before['aliases']}
        current_aliases = {a['_rowid_']: a for a in current['aliases']}
        for rowid in current_aliases.keys() - old_aliases.keys():
            conn.execute('DELETE FROM identity_aliases WHERE rowid=? AND identity_id=?', (rowid, identity_id))
        for rowid, alias in old_aliases.items():
            if rowid in current_aliases:
                if alias != current_aliases[rowid]:
                    keys = [k for k in alias if k != '_rowid_']
                    quoted = ['"' + k.replace('"','""') + '"' for k in keys]
                    conn.execute('UPDATE identity_aliases SET ' + ','.join(k+'=?' for k in quoted) + ' WHERE rowid=? AND identity_id=?', [*(alias[k] for k in keys), rowid, identity_id])
            else:
                keys = list(alias)
                quoted = ['"' + k.replace('"','""') + '"' for k in keys]
                conn.execute('INSERT INTO identity_aliases (' + ','.join(quoted) + ') VALUES (' + ','.join('?' for _ in keys) + ')', [alias[k] for k in keys])
        conn.execute('UPDATE identities SET updated_at=? WHERE identity_id=?', (now(), identity_id))
        updated = get_row(conn, row['person_uuid'])
        record(conn, row['person_uuid'], 'reverse:' + event_id, current, snapshot(conn, updated))
        return public(conn, updated)


def read(profile, kind, person_uuid=None, query='', offset=0, limit=50):
    with closing(read_database(profile)) as conn:
        conn.row_factory = sqlite3.Row
        require_schema(conn)
        if kind == 'person': return public(conn, get_row(conn, person_uuid))
        if kind == 'history':
            row = get_row(conn, person_uuid)
            rows = conn.execute('SELECT event_id,action,before_json,after_json,created_at FROM studio_person_history WHERE person_uuid=? ORDER BY rowid DESC LIMIT ? OFFSET ?', (row['person_uuid'], limit, offset)).fetchall()
            return [dict(event_id=r['event_id'], action=r['action'], created_at=r['created_at'],
                         before=json.loads(r['before_json']) if r['before_json'] else None,
                         after=json.loads(r['after_json'])) for r in rows]
        pattern = '%' + query.replace('!', '!!').replace('%', '!%').replace('_', '!_') + '%'
        rows = conn.execute(f'''SELECT i.* FROM identities i WHERE lower(trim(i.identity_type))='person'
            AND (coalesce(i.canonical_label,'') LIKE ? ESCAPE '!' COLLATE NOCASE OR i.person_uuid=? OR EXISTS
              (SELECT 1 FROM identity_aliases a WHERE a.identity_id=i.identity_id AND a.alias_text LIKE ? ESCAPE '!' COLLATE NOCASE))
            ORDER BY i.canonical_label COLLATE NOCASE, i.identity_id LIMIT ? OFFSET ?''', (pattern, query, pattern, limit + 1, offset)).fetchall()
        ids = [r['identity_id'] for r in rows[:limit]]
        aliases = {key: [] for key in ids}
        if ids:
            marks = ','.join('?' for _ in ids)
            for alias in conn.execute(f'SELECT identity_id,rowid AS alias_id,alias_text FROM identity_aliases WHERE identity_id IN ({marks}) ORDER BY rowid', ids):
                aliases[alias['identity_id']].append(dict(alias_id=alias['alias_id'], alias_text=alias['alias_text']))
        return {'items': [public(conn, row, aliases[row['identity_id']]) for row in rows[:limit]],
                'has_more': len(rows) > limit, 'offset': offset, 'limit': limit}

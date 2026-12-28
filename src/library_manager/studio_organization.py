"""Isolated Studio storage. Only the local pilot launcher activates this profile."""
from __future__ import annotations

from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import time
from uuid import UUID, uuid4

from library_manager.asset_identity import inspect_asset_identity_schema
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.studio_file_operations import FixtureOperationsUnavailable

ROOT = Path(os.environ.get('STUDIO_ORGANIZATION_ROOT') or
            r'G:\Programs\fifty_one_fifty\organization\studio')
PROFILE = 'organization'
APP_ID = 0x51504F31
_bootstrap = ContextVar('studio_schema_connection', default=None)


@dataclass(frozen=True)
class Workspace:
    catalog: Path | None
    database: Path
    instance: str
    workspace_id: str


_active: Workspace | None = None


def require(condition, message):
    if not condition:
        raise FixtureOperationsUnavailable(message)


def safe_path(path: Path):
    """Reject junctions, symbolic links, shared files and redirected SQLite sidecars."""
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        require(not getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                and not stat.S_ISLNK(info.st_mode), 'Redirected workspace path refused.')
        if not stat.S_ISDIR(info.st_mode):
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, 'Shared workspace file refused.')
    return path


def local(name):
    require(Path(name).name == name and name not in ('', '.', '..'), 'Invalid workspace filename.')
    path = safe_path(ROOT / name)
    if path.suffix == '.sqlite':
        for suffix in ('-wal', '-shm', '-journal'):
            side = Path(str(path) + suffix)
            if side.exists() or side.is_symlink():
                safe_path(side)
    return path


def catalog_id(conn, schema):
    rows = conn.execute(f'SELECT database_instance_id FROM {schema}.guarded_operation_checkpoint_installation LIMIT 2').fetchall()
    require(len(rows) == 1 and str(UUID(rows[0][0])) == rows[0][0]
            and UUID(rows[0][0]).int != 0, 'Invalid catalog installation identity.')
    return rows[0][0]


def validated_catalog(config):
    path = Path(config.database.production_path).resolve(strict=True)
    require(not path.is_relative_to(ROOT.resolve()) and path.is_file(), 'Invalid catalog location.')
    db = ReadOnlySQLite(path, query_timeout_ms=5000)
    require(db.is_query_only() and inspect_asset_identity_schema(db)['lookup_ready'],
            'Catalog UUID lookup is unavailable. No migration was attempted.')
    with closing(db.connect()) as conn:
        instance = catalog_id(conn, 'main')
        conn.execute('SELECT file_id,missing FROM files LIMIT 0')
        conn.execute('SELECT asset_id FROM asset_identity_retirements LIMIT 0')
    return path, instance


def current():
    ws = _active
    require(ws is not None, 'Start the isolated Studio workspace to use this profile.')
    require(local(ws.database.name) == ws.database and ws.database.is_file()
            and not ws.database.samefile(ws.catalog), 'Workspace unavailable or redirected.')
    return ws


def check_binding(conn, ws, schema='main'):
    require(conn.execute(f'PRAGMA {schema}.application_id').fetchone()[0] == APP_ID,
            'Not a Studio organizational database.')
    rows = conn.execute(f'SELECT version,workspace_id,catalog_id FROM {schema}.studio_workspace LIMIT 2').fetchall()
    require(len(rows) == 1 and tuple(rows[0]) == (1, ws.workspace_id, ws.instance),
            'Workspace or catalog identity changed. Reconciliation required.')


def open_local(ws, mode='ro'):
    path = local(ws.database.name)
    require(path == ws.database and path.is_file() and (ws.catalog is None or not path.samefile(ws.catalog)),
            'Unexpected organizational database path.')
    if mode == 'rw':
        # Refuse a foreign file before SQLite can attempt hot-journal recovery.
        require(ws.catalog is not None and path.name == f'{UUID(path.stem)}.sqlite',
                'Only a local workspace generation may be writable.')
        with path.open('rb') as stream:
            header = stream.read(72)
        require(header[:16] == b'SQLite format 3\0' and header[68:72] == APP_ID.to_bytes(4, 'big'),
                'Foreign database header. No recovery or edits attempted.')
    conn = sqlite3.connect(path.as_uri() + '?mode=' + mode, uri=True, timeout=5)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA trusted_schema=OFF')
        check_binding(conn, ws)
        return conn
    except BaseException:
        conn.close()
        raise


# The integer key is only a verified join accelerator. A missing, retired or
# reassigned UUID never inherits the old file's annotations.
def available(catalog, organization):
    return f"""SELECT a.file_id,a.asset_id FROM {catalog}.asset_identities a
        JOIN {catalog}.files f ON f.file_id=a.file_id AND f.missing=0
        WHERE NOT EXISTS (SELECT 1 FROM {catalog}.asset_identity_retirements r WHERE r.asset_id=a.asset_id)
          AND NOT EXISTS (SELECT 1 FROM {organization}.files k WHERE k.file_id=a.file_id AND k.asset_id<>a.asset_id)
          AND NOT EXISTS (SELECT 1 FROM {organization}.files k WHERE k.asset_id=a.asset_id AND k.file_id<>a.file_id)"""


def attach_catalog(conn, ws):
    conn.execute('ATTACH DATABASE ? AS catalog', (ws.catalog.as_uri() + '?mode=ro',))
    conn.execute('CREATE TEMP VIEW asset_identities AS ' + available('catalog', 'main'))
    conn.execute('CREATE TEMP VIEW files AS SELECT file_id FROM temp.asset_identities')


def authorize(action, arg, value, schema, source):
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_TRANSACTION,
                  sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_PRAGMA and arg == 'table_info':
        return sqlite3.SQLITE_OK
    if schema == 'main' and action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_DELETE, sqlite3.SQLITE_UPDATE):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


@contextmanager
def transaction(image_uuids=(), reverse_id=None):
    installing = _bootstrap.get()
    if installing is not None:
        yield installing
        return
    ws = current()
    with closing(open_local(ws, 'rw')) as conn:
        conn.execute('PRAGMA foreign_keys=ON')
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            require(ws == current(), 'Workspace changed. Restart before editing.')
            if reverse_id:
                row = conn.execute('SELECT request_json FROM studio_people_association_operations WHERE operation_id=?',
                                   (reverse_id,)).fetchone()
                if row:
                    image_uuids = json.loads(row[0]).get('image_uuids', [])
            # Never attach a production file to a writable connection. Resolve only
            # this bounded selection on a separate query-only snapshot.
            with closing(reader()) as source:
                if image_uuids:
                    if len(image_uuids) > 200:
                        raise ValueError('Select at most 200 images.')
                    marks = ','.join('?' for _ in image_uuids)
                    keys = source.execute(f'SELECT file_id,asset_id FROM asset_identities WHERE asset_id IN ({marks})',
                                          image_uuids).fetchall()
                    conn.execute('CREATE TEMP TABLE asset_identities(file_id INTEGER PRIMARY KEY,asset_id TEXT UNIQUE)')
                    conn.executemany('INSERT INTO temp.asset_identities VALUES (?,?)', keys)
                    conn.execute('CREATE TEMP VIEW files AS SELECT file_id FROM temp.asset_identities')
            conn.set_authorizer(authorize)
            yield conn


def reader():
    ws = current()
    conn = open_local(ws)
    try:
        attach_catalog(conn, ws)
        conn.execute('PRAGMA query_only=ON')
        require(catalog_id(conn, 'catalog') == ws.instance, 'Catalog changed. Reconciliation required.')
        return conn
    except BaseException:
        conn.close()
        raise


def bind_images(conn, images):
    conn.executemany('INSERT INTO main.files(file_id,asset_id) VALUES (?,?) ON CONFLICT(file_id) DO NOTHING',
                     [(fid, uid) for uid, fid in images.items()])


class CatalogView(ReadOnlySQLite):
    """Read-only catalog with connection-local views for Studio's existing SQL."""
    def _prepare_connection(self, conn):
        ws = current()
        require(ws.catalog == self.db_path, 'Catalog location changed.')
        conn.execute('ATTACH DATABASE ? AS org', (ws.database.as_uri() + '?mode=ro',))
        for table in ('identities', 'identity_aliases', 'studio_person_attribute_definitions',
                      'studio_person_attribute_terms', 'studio_person_attribute_values'):
            conn.execute(f'CREATE TEMP VIEW {table} AS SELECT * FROM org.{table}')
        conn.execute('CREATE TEMP VIEW studio_available AS ' + available('main', 'org'))
        for table in ('file_identity_links', 'studio_image_classifications'):
            conn.execute(f'''CREATE TEMP VIEW {table} AS SELECT t.* FROM org.{table} t
                JOIN org.files k ON k.file_id=t.file_id
                JOIN studio_available a ON a.file_id=k.file_id AND a.asset_id=k.asset_id''')
        conn.execute('PRAGMA query_only=ON')
        require(catalog_id(conn, 'main') == ws.instance, 'Catalog changed. Reconciliation required.')
        check_binding(conn, ws, 'org')


def catalog_view():
    return CatalogView(current().catalog, query_timeout_ms=5000)


def create(ws):
    from library_manager import (studio_people, studio_people_associations, studio_person_attributes,
                                 studio_image_classification, studio_saved_searches)
    path = local(ws.database.name)
    path.touch(exist_ok=False)
    with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.executescript(f'''
            PRAGMA foreign_keys=ON;
            BEGIN IMMEDIATE;
            PRAGMA application_id={APP_ID};
            CREATE TABLE studio_workspace(version INTEGER,workspace_id TEXT PRIMARY KEY,catalog_id TEXT NOT NULL);
            CREATE TABLE files(file_id INTEGER PRIMARY KEY,asset_id TEXT UNIQUE NOT NULL);
            CREATE TABLE identities(identity_id INTEGER PRIMARY KEY,identity_type TEXT NOT NULL,canonical_label TEXT);
            CREATE INDEX studio_names ON identities(canonical_label COLLATE NOCASE,identity_id);
            CREATE TABLE identity_aliases(identity_id INTEGER NOT NULL REFERENCES identities,alias_text TEXT NOT NULL);
            CREATE INDEX studio_aliases ON identity_aliases(identity_id,alias_text);
            CREATE TABLE file_identity_links(file_id INTEGER NOT NULL REFERENCES files,
                identity_id INTEGER NOT NULL REFERENCES identities,source TEXT NOT NULL,link_type TEXT NOT NULL,
                UNIQUE(file_id,identity_id));
            CREATE TEMP VIEW asset_identities AS SELECT file_id,asset_id FROM main.files;
        ''')
        conn.execute('INSERT INTO studio_workspace VALUES (1,?,?)', (ws.workspace_id, ws.instance))
        token = _bootstrap.set(conn)
        try:
            for service in (studio_people, studio_people_associations, studio_person_attributes,
                            studio_image_classification, studio_saved_searches):
                service.migrate(PROFILE)
        finally:
            _bootstrap.reset(token)


def open_archive(ws):
    path = safe_path(ws.database)
    conn = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)
    try:
        conn.execute('PRAGMA trusted_schema=OFF')
        conn.execute('PRAGMA query_only=ON')
        check_binding(conn, ws)
        return conn
    except BaseException:
        conn.close()
        raise


def verify(ws, *, archive=False):
    with closing(open_archive(ws) if archive else open_local(ws)) as conn:
        require(conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
                and conn.execute('PRAGMA foreign_key_check').fetchone() is None,
                'Workspace integrity verification failed.')
        for table in ('identities', 'identity_aliases', 'files', 'file_identity_links',
                      'studio_person_attribute_values', 'studio_person_attribute_definitions',
                      'studio_person_attribute_terms', 'studio_image_classifications', 'studio_saved_searches',
                      'studio_people_association_operations', 'studio_people_association_events',
                      'studio_person_history', 'studio_person_attribute_history',
                      'studio_saved_search_history', 'studio_image_classification_history'):
            conn.execute(f'SELECT 1 FROM main.{table} LIMIT 0')


def select_generation(ws):
    verify(ws)
    pointer = local('active.txt')
    pending = local(str(uuid4()) + '.pending')
    with pending.open('x', encoding='ascii') as out:
        out.write(ws.workspace_id + '\n' + ws.instance + '\n' + ws.database.name)
        out.flush()
        os.fsync(out.fileno())
    pending.replace(pointer)


def selected_workspace(catalog=None):
    key, instance, name = local('active.txt').read_text(encoding='ascii').splitlines()
    require(str(UUID(key)) == key and str(UUID(instance)) == instance and name == f'{UUID(Path(name).stem)}.sqlite',
            'Invalid workspace pointer. Existing records were preserved.')
    return Workspace(catalog, local(name), instance, key)


def activate(config):
    global _active
    _active = None
    catalog, instance = validated_catalog(config)
    pointer = local('active.txt')
    ROOT.mkdir(parents=True, exist_ok=True)
    if pointer.exists():
        ws = selected_workspace(catalog)
        require(ws.instance == instance, 'Catalog identity mismatch. Existing records were preserved.')
        if Path(str(ws.database) + '-journal').exists():
            # Only SQLite rolls back an interrupted local transaction.
            with closing(open_local(ws, 'rw')):
                pass
        verify(ws)
    else:
        require(not any(ROOT.glob('*.sqlite*')), 'Missing workspace pointer. Recover the existing data first.')
        ws = Workspace(catalog, local(f'{uuid4()}.sqlite'), instance, str(uuid4()))
        create(ws)
        select_generation(ws)
    _active = ws
    return ws


def migrate_attributes(config):
    """Explicit offline migration. The launcher holds the workspace lock."""
    from library_manager.studio_person_attributes import migrate_organization
    catalog, instance = validated_catalog(config)
    ws = selected_workspace(catalog)
    require(ws.instance == instance, 'Catalog identity mismatch.')
    verify(ws)
    with closing(open_local(ws, 'rw')) as conn, conn:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('BEGIN IMMEDIATE')
        check_binding(conn, ws)
        migrate_organization(conn)


def reconcile(limit=100, offset=0):
    """Bounded, read-only reconciliation. Never delete or rebind a missing key."""
    with closing(reader()) as conn:
        return [dict(r) for r in conn.execute('''SELECT k.file_id,k.asset_id,
            CASE WHEN r.asset_id IS NOT NULL THEN 'retired'
                 WHEN a.asset_id IS NULL AND EXISTS (SELECT 1 FROM catalog.asset_identities other
                     WHERE other.file_id=k.file_id) THEN 'identity conflict'
                 WHEN a.asset_id IS NULL THEN 'missing UUID'
                 WHEN a.file_id<>k.file_id THEN 'identity conflict'
                 WHEN f.file_id IS NULL OR f.missing<>0 THEN 'unavailable'
                 ELSE 'available' END AS status
            FROM main.files k LEFT JOIN catalog.asset_identities a ON a.asset_id=k.asset_id
            LEFT JOIN catalog.files f ON f.file_id=a.file_id
            LEFT JOIN catalog.asset_identity_retirements r ON r.asset_id=k.asset_id
            ORDER BY k.file_id LIMIT ? OFFSET ?''', (min(200, max(1, limit)), max(0, offset)))]


def checksum(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def copy_to(source, destination):
    deadline = time.monotonic() + 120

    def check_progress(status, remaining, total):
        if time.monotonic() >= deadline:
            raise TimeoutError('SQLite snapshot exceeded two minutes.')

    destination.touch(exist_ok=False)
    with closing(sqlite3.connect(destination.as_uri() + '?mode=rw', uri=True)) as out:
        source.backup(out, pages=256, progress=check_progress, sleep=.1)


def copy_database(ws, destination):
    target = Workspace(ws.catalog, destination, ws.instance, ws.workspace_id)
    with closing(open_local(ws)) as source:
        copy_to(source, destination)
    verify(target)
    return target


def backup():
    key = str(uuid4())
    snapshot = copy_database(selected_workspace(), local(f'backup-{key}.sqlite'))
    with local(f'backup-{key}.sha256').open('x', encoding='ascii') as out:
        out.write(checksum(snapshot.database))
    return key


def recovery(key, restore=False):
    """Offline verification and restore work even if the active DB or catalog is unavailable."""
    global _active
    key = str(UUID(key))
    path = local(f'backup-{key}.sqlite')
    require(not any(Path(str(path) + s).exists() for s in ('-wal','-journal','-shm')),
            'Unexpected backup sidecar.')
    require(checksum(path) == local(f'backup-{key}.sha256').read_text(encoding='ascii'),
            'Backup checksum mismatch.')
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
        workspace_id, instance = conn.execute('SELECT workspace_id,catalog_id FROM studio_workspace').fetchone()
    ws = Workspace(None, path, instance, workspace_id)
    verify(ws)
    if restore:
        pointer = local('active.txt')
        if pointer.exists():
            require(pointer.read_text(encoding='ascii').splitlines()[:2] == [workspace_id, instance],
                    'Backup belongs to a different workspace.')
        restored = copy_database(ws, local(f'{uuid4()}.sqlite'))
        select_generation(restored)
        _active = None

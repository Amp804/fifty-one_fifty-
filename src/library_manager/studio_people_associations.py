"""Reviewed, fixture-only People associations over existing identity links."""
from __future__ import annotations
from contextlib import closing, contextmanager
import hashlib
import json
import sqlite3
from uuid import UUID, uuid4

from library_manager.studio_people import checked_context, columns, now, require_schema, transaction

STATUSES = {'confirmed': 'manual_confirmed', 'suggested': 'manual_suggested', 'rejected': 'manual_rejected'}
REVERSE_STATUSES = {v: k for k, v in STATUSES.items()}
FIELDS = {'studio_association_uuid': 'TEXT', 'studio_created_at': 'TEXT',
          'studio_updated_at': 'TEXT', 'studio_face_region_id': 'INTEGER'}


def dump(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def migrate(profile):
    with transaction(profile) as conn:
        require_schema(conn)
        if not {'file_id','identity_id','source','link_type'} <= columns(conn, 'file_identity_links'):
            raise ValueError('Unsupported identity link schema.')
        if not {'file_id','asset_id'} <= columns(conn, 'asset_identities'):
            raise ValueError('Registered image UUIDs are unavailable.')
        existing = columns(conn, 'file_identity_links')
        for name, definition in FIELDS.items():
            if name not in existing:
                conn.execute(f'ALTER TABLE file_identity_links ADD COLUMN {name} {definition}')
        conn.execute('CREATE INDEX IF NOT EXISTS studio_people_links_pair ON file_identity_links(file_id,identity_id,source,link_type)')
        conn.execute('CREATE INDEX IF NOT EXISTS studio_people_links_person ON file_identity_links(identity_id,source,link_type,file_id)')
        conn.execute('''CREATE TABLE IF NOT EXISTS studio_people_association_operations (
            operation_id TEXT PRIMARY KEY, request_json TEXT NOT NULL, before_json TEXT NOT NULL,
            after_json TEXT NOT NULL, created_at TEXT NOT NULL, reverse_of TEXT)''')
        needed = {'operation_id','request_json','before_json','after_json','created_at','reverse_of'}
        if not needed <= columns(conn, 'studio_people_association_operations'):
            raise ValueError('Conflicting association history schema.')
        conn.execute('''CREATE TABLE IF NOT EXISTS studio_people_association_events (
            event_seq INTEGER PRIMARY KEY AUTOINCREMENT, operation_id TEXT NOT NULL,
            file_id INTEGER NOT NULL, identity_id INTEGER NOT NULL)''')
        conn.execute('CREATE INDEX IF NOT EXISTS studio_people_association_event_pair ON studio_people_association_events(file_id,identity_id,event_seq)')
        return {'ready': True}


def ready(conn):
    require_schema(conn)
    if not set(FIELDS) <= columns(conn, 'file_identity_links') or not columns(conn, 'studio_people_association_operations') or not columns(conn, 'studio_people_association_events'):
        raise ValueError('Run the fixture association migration first.')


def canonical(value):
    try:
        result = str(UUID(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError('Invalid UUID.') from exc
    if result != value:
        raise ValueError('Use canonical UUIDs.')
    return result


def normalize(request):
    invalid_images, invalid_people = [], []
    def parse(values, invalid):
        result = []
        for value in values:
            try:
                result.append(canonical(value))
            except ValueError:
                invalid.append(value)
                result.append(value)
        return result
    images = parse(request['image_uuids'], invalid_images)
    people = parse(request['person_uuids'], invalid_people)
    if not images or not people or len(images)>200 or len(people)>20 or len(images)*len(people)>1000:
        raise ValueError('Select at most 200 images, 20 people and 1000 pairs.')
    if len(set(images)) != len(images) or len(set(people)) != len(people):
        raise ValueError('Duplicate selected UUIDs.')
    action = request['action']
    status = request.get('status')
    if action not in ('assign','remove') or (action == 'assign' and status not in STATUSES):
        raise ValueError('Invalid association action or status.')
    if action == 'remove' and status is not None:
        raise ValueError('Removal does not take a status.')
    faces = []
    for item in request.get('faces', []):
        face = {'image_uuid':canonical(item['image_uuid']), 'person_uuid':canonical(item['person_uuid']), 'region_id':item['region_id']}
        if face['image_uuid'] not in images or face['person_uuid'] not in people or not isinstance(face['region_id'], int) or face['region_id'] <= 0:
            raise ValueError('A face region must belong to a selected image and person.')
        faces.append(face)
    if action == 'remove' and faces:
        raise ValueError('Removal does not take face regions.')
    if len({(f['image_uuid'],f['person_uuid']) for f in faces}) != len(faces):
        raise ValueError('Select at most one face region per person and image.')
    return {'action':action, 'status':status, 'replace':bool(request.get('replace',False)),
            'image_uuids':sorted(images), 'person_uuids':sorted(people),
            'invalid_images':sorted(invalid_images), 'invalid_people':sorted(invalid_people),
            'faces':sorted(faces, key=lambda x:(x['image_uuid'],x['person_uuid']))}


def marks(values):
    return ','.join('?' for _ in values)


def inspect(conn, request):
    ready(conn)
    req = normalize(request)
    imgs = conn.execute(f'SELECT a.asset_id, f.file_id FROM asset_identities a JOIN files f ON f.file_id=a.file_id WHERE a.asset_id IN ({marks(req["image_uuids"])})',req['image_uuids']).fetchall()
    persons = conn.execute(f"SELECT person_uuid,identity_id,canonical_label FROM identities WHERE lower(trim(identity_type))='person' AND person_uuid IN ({marks(req['person_uuids'])})", req['person_uuids']).fetchall()
    images = {r['asset_id']:r['file_id'] for r in imgs}
    people = {r['person_uuid']:{'identity_id':r['identity_id'], 'display_name':r['canonical_label']} for r in persons}
    missing_images = sorted(set(req['image_uuids']) - images.keys() - set(req['invalid_images']))
    missing_people = sorted(set(req['person_uuids']) - people.keys() - set(req['invalid_people']))
    links = []
    if images and people:
        links = [dict(r) for r in conn.execute(f'''SELECT rowid AS _rowid_, * FROM file_identity_links
            WHERE file_id IN ({marks(images)}) AND identity_id IN ({marks(people)})
              AND lower(trim(source))='manual' AND lower(trim(link_type)) IN ('manual_confirmed','manual_suggested','manual_rejected') ORDER BY rowid''',
            [*images.values(), *(p['identity_id'] for p in people.values())])]
    revisions = {}
    if images and people:
        for row in conn.execute(f'''SELECT file_id,identity_id,MAX(event_seq) AS seq FROM studio_people_association_events
            WHERE file_id IN ({marks(images)}) AND identity_id IN ({marks(people)}) GROUP BY file_id,identity_id''',
            [*images.values(), *(p['identity_id'] for p in people.values())]):
            revisions[(row['file_id'],row['identity_id'])] = row['seq']
    grouped = {}
    for row in links: grouped.setdefault((row['file_id'],row['identity_id']),[]).append(row)
    faces = {(x['image_uuid'],x['person_uuid']):x['region_id'] for x in req['faces']}
    valid_faces = {}
    if faces:
        if {'region_id','file_id','region_type'} <= columns(conn, 'image_regions'):
            face_ids = sorted(set(faces.values()))
            valid_faces = {r['region_id']:r['file_id'] for r in conn.execute(f"SELECT region_id,file_id FROM image_regions WHERE region_id IN ({marks(face_ids)}) AND lower(region_type) LIKE 'face%'", face_ids)}
    pairs, conflicts, new, existing = [], [], 0, 0
    for image_uuid in req['image_uuids']:
        for person_uuid in req['person_uuids']:
            if image_uuid not in images or person_uuid not in people: continue
            file_id, identity_id = images[image_uuid], people[person_uuid]['identity_id']
            rows = grouped.get((file_id,identity_id),[])
            face = faces.get((image_uuid,person_uuid))
            reason = None
            if face is not None and valid_faces.get(face) != file_id: reason = 'face region missing, not a face, or belongs to another image'
            elif len(rows)>1: reason = 'multiple existing manual links require review'
            elif rows and req['action']=='assign':
                old_status = REVERSE_STATUSES[rows[0]['link_type'].strip().lower()]
                old_face = rows[0]['studio_face_region_id']
                if (old_status != req['status'] or (face is not None and face != old_face)) and not req['replace']:
                    reason = 'existing status or face differs; explicit replacement required'
            if reason: conflicts.append({'image_uuid':image_uuid,'person_uuid':person_uuid,'reason':reason})
            if rows: existing += 1
            elif req['action']=='assign': new += 1
            pairs.append({'image_uuid':image_uuid,'person_uuid':person_uuid,'file_id':file_id,
                          'identity_id':identity_id,'face_region_id':face,'revision':revisions.get((file_id,identity_id)), 'rows':rows})
    state = {'request':req, 'people':people, 'images':images, 'pairs':pairs,
             'missing_images':missing_images, 'missing_people':missing_people, 'conflicts':conflicts}
    digest = hashlib.sha256(dump(state).encode('utf-8')).hexdigest()
    return state, {'selected_image_count':len(req['image_uuids']), 'selected_people':people,
                   'new_associations':new, 'existing_associations':existing, 'conflicts':conflicts,
                   'missing_images':missing_images, 'missing_people':missing_people,
                   'invalid_images':req['invalid_images'], 'invalid_people':req['invalid_people'], 'preview_digest':digest}


@contextmanager
def read_connection(profile):
    from library_manager.studio_people import read_database
    with closing(read_database(profile)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('BEGIN')
        yield conn


def preview(profile, request):
    with read_connection(profile) as conn: return inspect(conn, request)[1]


def apply(profile, request, digest):
    with transaction(profile, image_uuids=request['image_uuids']) as conn:
        state, report = inspect(conn, request)
        if digest != report['preview_digest']:
            raise RuntimeError('Preview is stale; preview again.')
        if report['conflicts'] or report['missing_images'] or report['missing_people'] or report['invalid_images'] or report['invalid_people']:
            raise RuntimeError('Resolve preview conflicts and missing records before applying.')
        if profile == 'organization':
            from library_manager.studio_organization import bind_images
            bind_images(conn, state['images'])
        before, after = [], []
        for pair in state['pairs']:
            rows = pair['rows']
            before.append({'file_id':pair['file_id'], 'identity_id':pair['identity_id'], 'rows':rows})
            if state['request']['action']=='remove':
                if rows: conn.execute('DELETE FROM file_identity_links WHERE rowid=?', (rows[0]['_rowid_'],))
            elif not rows:
                stamp = now()
                conn.execute('''INSERT INTO file_identity_links(file_id,identity_id,source,link_type,studio_association_uuid,
                    studio_created_at,studio_updated_at,studio_face_region_id) VALUES (?,?,'manual',?,?,?,?,?)''',
                    (pair['file_id'],pair['identity_id'],STATUSES[state['request']['status']],str(uuid4()),stamp,stamp,pair['face_region_id']))
            else:
                row = rows[0]
                new_type = STATUSES[state['request']['status']]
                face = pair['face_region_id'] if pair['face_region_id'] is not None else row['studio_face_region_id']
                if row['link_type'] != new_type or face != row['studio_face_region_id']:
                    conn.execute('''UPDATE file_identity_links SET link_type=?, studio_association_uuid=COALESCE(studio_association_uuid,?),
                        studio_created_at=COALESCE(studio_created_at,?), studio_updated_at=?,studio_face_region_id=? WHERE rowid=?''',
                        (new_type,str(uuid4()),now(),now(),face,row['_rowid_']))
        updated, _ = inspect(conn, state['request'])
        after = [{'file_id':p['file_id'], 'identity_id':p['identity_id'], 'rows':p['rows']} for p in updated['pairs']]
        operation_id = str(uuid4())
        conn.execute('INSERT INTO studio_people_association_operations VALUES (?,?,?,?,?,NULL)',
                     (operation_id,dump(state['request']),dump(before),dump(after),now()))
        conn.executemany('INSERT INTO studio_people_association_events(operation_id,file_id,identity_id) VALUES (?,?,?)',
                         [(operation_id, item['file_id'], item['identity_id']) for item in after])
        return {'operation_id':operation_id, 'pairs':len(after), 'changed_pairs':sum(a['rows']!=b['rows'] for a,b in zip(before,after))}


def reverse(profile, operation_id):
    canonical(operation_id)
    with transaction(profile, reverse_id=operation_id) as conn:
        ready(conn)
        operation = conn.execute('SELECT * FROM studio_people_association_operations WHERE operation_id=?', (operation_id,)).fetchone()
        if operation is None: raise KeyError('Operation not found.')
        if conn.execute('SELECT 1 FROM studio_people_association_operations WHERE reverse_of=?', (operation_id,)).fetchone():
            raise RuntimeError('Operation already reversed.')
        before, after = json.loads(operation['before_json']), json.loads(operation['after_json'])
        request = json.loads(operation['request_json'])
        if request.get('action') == 'reverse':
            raise RuntimeError('A reversal cannot itself be reversed.')
        state, _ = inspect(conn, request)
        current = {(p['file_id'],p['identity_id']):p for p in state['pairs']}
        for item in after:
            pair = current.get((item['file_id'],item['identity_id']))
            if pair is None or pair['rows'] != item['rows']:
                raise RuntimeError('Associations changed since this operation; reversal blocked.')
        seqs = [p['revision'] for p in state['pairs'] if p['revision'] is not None]
        if len(seqs) != len(after):
            raise RuntimeError('Association history changed; reversal blocked.')
        if seqs:
            owners = conn.execute(f'SELECT DISTINCT operation_id FROM studio_people_association_events WHERE event_seq IN ({marks(seqs)})',seqs).fetchall()
            if len(owners) != 1 or owners[0]['operation_id'] != operation_id:
                raise RuntimeError('A later association operation exists; reversal blocked.')
        for old, new in zip(before, after):
            if old['rows'] == new['rows']: continue
            for row in new['rows']:
                conn.execute('DELETE FROM file_identity_links WHERE rowid=?', (row['_rowid_'],))
            for row in old['rows']:
                keys = list(row)
                quoted = ['"'+k.replace('"','""')+'"' for k in keys]
                conn.execute('INSERT INTO file_identity_links ('+','.join(quoted)+') VALUES ('+marks(keys)+')',[row[k] for k in keys])
        reverse_id = str(uuid4())
        conn.execute('INSERT INTO studio_people_association_operations VALUES (?,?,?,?,?,?)',
                     (reverse_id,dump({'action':'reverse'}),dump(after),dump(before),now(),operation_id))
        conn.executemany('INSERT INTO studio_people_association_events(operation_id,file_id,identity_id) VALUES (?,?,?)',
                         [(reverse_id, item['file_id'], item['identity_id']) for item in before])
        return {'operation_id':reverse_id,'reverse_of':operation_id}


def people_for_image(profile, image_uuid, offset, limit):
    canonical(image_uuid)
    with read_connection(profile) as conn:
        ready(conn)
        found = conn.execute('SELECT file_id FROM asset_identities WHERE asset_id=?', (image_uuid,)).fetchone()
        if not found: raise KeyError('Image not found.')
        rows = conn.execute('''SELECT i.person_uuid,i.identity_id,i.canonical_label,l.link_type,l.source,
            l.studio_association_uuid,l.studio_created_at,l.studio_updated_at,l.studio_face_region_id,
            (SELECT MIN(p.file_id) FROM file_identity_links p JOIN files pf ON pf.file_id=p.file_id
             WHERE p.identity_id=i.identity_id AND lower(trim(p.source))='manual'
               AND lower(trim(p.link_type))='manual_confirmed') AS representative_file_id
            FROM file_identity_links l JOIN identities i ON i.identity_id=l.identity_id
            WHERE l.file_id=? AND lower(trim(i.identity_type))='person' AND lower(trim(l.source))='manual'
              AND lower(trim(l.link_type)) IN ('manual_confirmed','manual_suggested','manual_rejected')
            ORDER BY i.identity_id,l.rowid LIMIT ? OFFSET ?''',(found['file_id'],limit+1,offset)).fetchall()
        return {'items':[project(r) for r in rows[:limit]],'has_more':len(rows)>limit,'offset':offset}


def images_for_person(profile, person_uuid, status, offset, limit):
    canonical(person_uuid)
    with read_connection(profile) as conn:
        ready(conn)
        person=conn.execute("SELECT identity_id FROM identities WHERE person_uuid=? AND lower(trim(identity_type))='person'",(person_uuid,)).fetchone()
        if not person: raise KeyError('Person not found.')
        count=conn.execute("SELECT COUNT(DISTINCT l.file_id) FROM file_identity_links l JOIN files f ON f.file_id=l.file_id JOIN asset_identities a ON a.file_id=l.file_id WHERE l.identity_id=? AND lower(trim(l.source))='manual' AND lower(trim(l.link_type))='manual_confirmed'",(person['identity_id'],)).fetchone()[0]
        rows=conn.execute('''SELECT a.asset_id AS image_uuid,l.file_id,l.link_type,l.source,
            l.studio_association_uuid,l.studio_created_at,l.studio_updated_at,l.studio_face_region_id
            FROM file_identity_links l JOIN asset_identities a ON a.file_id=l.file_id JOIN files f ON f.file_id=l.file_id
            WHERE l.identity_id=? AND lower(trim(l.source))='manual' AND lower(trim(l.link_type))=?
            ORDER BY l.file_id,l.rowid LIMIT ? OFFSET ?''',(person['identity_id'],STATUSES[status],limit+1,offset)).fetchall()
        return {'items':[project(r) for r in rows[:limit]],'has_more':len(rows)>limit,'offset':offset,'confirmed_count':count}


def operation(profile, operation_id):
    canonical(operation_id)
    with read_connection(profile) as conn:
        ready(conn)
        row = conn.execute('SELECT * FROM studio_people_association_operations WHERE operation_id=?',(operation_id,)).fetchone()
        if row is None: raise KeyError('Operation not found.')
        return {'operation_id':row['operation_id'], 'request':json.loads(row['request_json']),
                'before':json.loads(row['before_json']), 'after':json.loads(row['after_json']),
                'created_at':row['created_at'], 'reverse_of':row['reverse_of']}

def project(row):
    result = dict(row)
    result['status'] = REVERSE_STATUSES[result['link_type'].strip().lower()]
    result['provenance'] = result['source']
    return result

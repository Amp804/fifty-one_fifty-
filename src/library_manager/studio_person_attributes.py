"""Manual, person-level attributes for explicitly marked Studio fixtures.

The identity integer remains the internal key. Existing legacy observations,
including identities.country_of_origin_code, are not promoted or overwritten.
"""
from __future__ import annotations
from contextlib import closing
from decimal import Decimal
import hashlib
import json
import math
import re
import sqlite3
from uuid import uuid4
from library_manager.studio_people import columns, get_row, now, read_database, require_schema, transaction

BUILTINS = (
    ('sex','Sex','multi'), ('race','Race','multi'), ('ethnicity','Ethnicity','multi'),
    ('country_of_origin','Country of origin','multi'), ('height','Height','measurement'),
    ('build','Build','multi'), ('complexion','Complexion','multi'),
    ('natural_hair_color','Natural hair color','multi'), ('natural_hair_texture','Natural hair texture','multi'),
    ('head_shape','Head shape','multi'), ('eye_shape','Eye shape','multi'),
    ('nose_shape','Nose shape','multi'), ('lip_shape','Lip shape','multi'),
)
KINDS={'text','number','boolean','single','multi','range','measurement'}
KEY=re.compile(r'^[a-z][a-z0-9_]{0,63}$')


DEFINITION_COLUMNS = 'attribute_key,label,kind,choices_json,units_json,builtin,created_at,updated_at'


def encode(value): return json.dumps(value,ensure_ascii=False,sort_keys=True,allow_nan=False,separators=(',',':'))


def migrate(profile):
    with transaction(profile) as conn:
        require_schema(conn)
        conn.execute('''CREATE TABLE IF NOT EXISTS studio_person_attribute_definitions (
            attribute_key TEXT PRIMARY KEY, label TEXT NOT NULL, kind TEXT NOT NULL,
            choices_json TEXT NOT NULL, units_json TEXT NOT NULL, builtin INTEGER NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL)''')
        conn.execute('''CREATE TABLE IF NOT EXISTS studio_person_attribute_values (
            identity_id INTEGER NOT NULL REFERENCES identities(identity_id), attribute_key TEXT NOT NULL REFERENCES studio_person_attribute_definitions(attribute_key),
            state TEXT NOT NULL CHECK(state IN ('known','unknown')), raw_json TEXT, normalized_json TEXT, unit TEXT,
            source TEXT NOT NULL CHECK(source IN ('manual','reviewed')), evidence TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            CHECK(source='manual' OR COALESCE(length(trim(evidence)),0)>0), PRIMARY KEY(identity_id,attribute_key))''')
        conn.execute('''CREATE TABLE IF NOT EXISTS studio_person_attribute_terms (
            identity_id INTEGER NOT NULL, attribute_key TEXT NOT NULL, ordinal INTEGER NOT NULL,
            text_value TEXT, number_value REAL, PRIMARY KEY(identity_id,attribute_key,ordinal),
            FOREIGN KEY(identity_id,attribute_key) REFERENCES studio_person_attribute_values(identity_id,attribute_key))''')
        conn.execute('''CREATE TABLE IF NOT EXISTS studio_person_attribute_history (
            event_id TEXT PRIMARY KEY, operation_id TEXT NOT NULL, identity_id INTEGER NOT NULL,
            person_uuid TEXT NOT NULL, attribute_key TEXT NOT NULL, before_json TEXT, after_json TEXT,
            source TEXT NOT NULL CHECK(source IN ('manual','reviewed')), evidence TEXT, created_at TEXT NOT NULL,
            CHECK(source='manual' OR COALESCE(length(trim(evidence)),0)>0))''')
        expected={
            'studio_person_attribute_definitions':{'attribute_key','label','kind','choices_json','units_json','builtin','created_at','updated_at'},
            'studio_person_attribute_values':{'identity_id','attribute_key','state','raw_json','normalized_json','unit','source','evidence','created_at','updated_at'},
            'studio_person_attribute_terms':{'identity_id','attribute_key','ordinal','text_value','number_value'},
            'studio_person_attribute_history':{'event_id','operation_id','identity_id','person_uuid','attribute_key','before_json','after_json','source','evidence','created_at'},
        }
        for table,names in expected.items():
            if not names <= columns(conn,table): raise ValueError('Conflicting person attribute schema.')
        expected_keys={'studio_person_attribute_definitions':['attribute_key'], 'studio_person_attribute_values':['identity_id','attribute_key'], 'studio_person_attribute_terms':['identity_id','attribute_key','ordinal'], 'studio_person_attribute_history':['event_id']}
        for table, keys in expected_keys.items():
            actual=[r['name'] for r in sorted(conn.execute(f'PRAGMA table_info({table})').fetchall(),key=lambda r:r['pk']) if r['pk']]
            if actual!=keys: raise ValueError('Conflicting person attribute primary key.')
        conn.execute('CREATE INDEX IF NOT EXISTS studio_person_attr_text ON studio_person_attribute_terms(attribute_key,text_value,identity_id)')
        conn.execute('CREATE INDEX IF NOT EXISTS studio_person_attr_number ON studio_person_attribute_terms(attribute_key,number_value,identity_id)')
        conn.execute('CREATE INDEX IF NOT EXISTS studio_person_attr_history ON studio_person_attribute_history(identity_id,attribute_key,created_at)')
        stamp=now()
        for key,label,kind in BUILTINS:
            units=['cm','m','in','ft'] if key=='height' else []
            conn.execute(f'INSERT OR IGNORE INTO studio_person_attribute_definitions ({DEFINITION_COLUMNS}) VALUES (?,?,?,?,?,?,?,?)',
                         (key,label,kind,'[]',encode(units),1,stamp,stamp))
            row=conn.execute('SELECT kind,builtin,units_json,choices_json FROM studio_person_attribute_definitions WHERE attribute_key=?',(key,)).fetchone()
            if row['kind']!=kind or row['builtin']!=1 or json.loads(row['units_json'])!=units or json.loads(row['choices_json'])!=[]:
                raise ValueError('Conflicting built-in attribute definition.')
        if profile == 'fixture':
            migrate_organization(conn)
        return {'ready':True}


def ready(conn):
    if not {'attribute_key','kind','choices_json','units_json'} <= columns(conn,'studio_person_attribute_definitions') or not {'identity_id','attribute_key','raw_json','normalized_json'} <= columns(conn,'studio_person_attribute_values') or not columns(conn,'studio_person_attribute_history') or not columns(conn,'studio_person_attribute_terms'):
        raise ValueError('Run the fixture person attribute migration first.')


def validate_definition(data):
    key=data['key']; label=data['label'].strip(); kind=data['kind']
    choices=data.get('choices',[]);units=data.get('units',[])
    if not isinstance(choices, list) or not isinstance(units, list): raise ValueError('Choices and units must be lists.')
    if not KEY.fullmatch(key) or not label or len(label)>120 or kind not in KINDS: raise ValueError('Invalid attribute definition.')
    if len(choices)>100 or len(units)>20: raise ValueError('Too many choices or units.')
    for values in (choices,units):
        if any(not isinstance(x,str) or not x.strip() or len(x)>120 for x in values): raise ValueError('Invalid choice or unit.')
        if len({x.strip().casefold() for x in values})!=len(values): raise ValueError('Choices and units must be distinct.')
    if kind not in {'single','multi'} and choices: raise ValueError('Choices apply only to selections.')
    if kind not in {'number','range','measurement'} and units: raise ValueError('Units require numeric values.')
    if kind=='single' and not choices: raise ValueError('Single selection requires choices.')
    if kind=='measurement' and not units: raise ValueError('Measurement requires units.')
    return key,label,kind,choices,units


def save_definition(profile, data):
    with transaction(profile) as conn:
        if profile in ('organization', 'fixture') and 'enabled' in columns(conn, 'studio_person_attribute_definitions'):
            return save_organization_definition(conn, data)
        if set(data) - {'key', 'label', 'kind', 'choices', 'units'}:
            raise ValueError('Extended definitions require the migrated organizational workspace.')
        key,label,kind,choices,units=validate_definition(data)
        ready(conn);old=conn.execute('SELECT * FROM studio_person_attribute_definitions WHERE attribute_key=?',(key,)).fetchone()
        stamp=now()
        if old:
            if old['builtin']: raise ValueError('Built-in definitions cannot be edited.')
            used=conn.execute('SELECT 1 FROM studio_person_attribute_history WHERE attribute_key=? LIMIT 1',(key,)).fetchone()
            if used and (old['kind']!=kind or json.loads(old['choices_json'])!=choices or json.loads(old['units_json'])!=units):
                raise ValueError('A definition in use cannot change type, choices or units.')
            conn.execute('UPDATE studio_person_attribute_definitions SET label=?,kind=?,choices_json=?,units_json=?,updated_at=? WHERE attribute_key=?',
                         (label,kind,encode(choices),encode(units),stamp,key))
        else:
            conn.execute(f'INSERT INTO studio_person_attribute_definitions ({DEFINITION_COLUMNS}) VALUES (?,?,?,?,?,?,?,?)',(key,label,kind,encode(choices),encode(units),0,stamp,stamp))
        return definition(conn.execute('SELECT * FROM studio_person_attribute_definitions WHERE attribute_key=?',(key,)).fetchone())


def definition(row):
    result = {'key':row['attribute_key'],'label':row['label'],'kind':row['kind'],'choices':json.loads(row['choices_json']),
            'units':json.loads(row['units_json']),'normalized_unit':'cm' if row['attribute_key']=='height' else None,'builtin':bool(row['builtin']),'created_at':row['created_at'],'updated_at':row['updated_at']}

    if 'enabled' in row.keys():
        result.update({name: row[name] for name in MANAGEMENT})
        result.update(enabled=bool(row['enabled']), archived=bool(row['archived']))
    return result


def number(value):
    if isinstance(value,bool) or not isinstance(value,(int,float)) or isinstance(value,float) and not math.isfinite(value): raise ValueError('A finite number is required.')
    if abs(value)>1e9: raise ValueError('Number outside supported range.')
    return value


def normalize(row, value, unit):
    kind=row['kind'];choices=json.loads(row['choices_json']);units=json.loads(row['units_json'])
    if units:
        if unit not in units: raise ValueError('Choose a supported unit.')
    elif unit is not None: raise ValueError('This attribute does not accept units.')
    if kind in ('text','single','multi'):
        values=value if kind=='multi' else [value]
        if not isinstance(values,list) or not 1<=len(values)<=32: raise ValueError('Supply one or more text values.')
        if any(not isinstance(x,str) or not x.strip() or len(x)>500 for x in values): raise ValueError('Invalid text value.')
        normalized=[x.strip().casefold() for x in values]
        if len(set(normalized))!=len(normalized): raise ValueError('Duplicate values are not allowed.')
        if choices and any(x not in {c.strip().casefold() for c in choices} for x in normalized): raise ValueError('Value is not an allowed choice.')
        return (normalized if kind=='multi' else normalized[0]),[(x,None) for x in normalized]
    if kind=='boolean':
        if type(value) is not bool: raise ValueError('A boolean is required.')
        return value,[(str(value).lower(),None)]
    if kind in ('number','measurement'):
        n=numeric_value(row,value)
        if row['attribute_key']=='height':
            n=n*{'cm':1,'m':100,'in':2.54,'ft':30.48}[unit]
            if not 0<n<=1000: raise ValueError('Height must be positive and no more than 1000 cm.')
        return n,[(None,n)]
    if kind=='range':
        if not isinstance(value,dict) or set(value)!={'min','max'}: raise ValueError('A range requires min and max.')
        low,high=numeric_value(row,value['min']),numeric_value(row,value['max'])
        if low>high: raise ValueError('Range minimum exceeds maximum.')
        return {'min':low,'max':high},[(None,low),(None,high)]
    raise ValueError('Unsupported attribute type.')


def snapshot(row):
    if row is None:return None
    return {'state':row['state'],'value':json.loads(row['raw_json']) if row['raw_json'] is not None else None,
            'normalized':json.loads(row['normalized_json']) if row['normalized_json'] is not None else None,
            'unit':row['unit'],'source':row['source'],'evidence':row['evidence'],'created_at':row['created_at'],'updated_at':row['updated_at']}


def update(profile, person_uuid, changes):
    if not 1<=len(changes)<=32: raise ValueError('Supply between 1 and 32 attribute changes.')
    if len({x['key'] for x in changes})!=len(changes): raise ValueError('Each attribute may appear once per update.')
    with transaction(profile) as conn:
        ready(conn);person=get_row(conn,person_uuid);pid=person['identity_id'];prepared=[]
        for change in changes:
            row=conn.execute('SELECT * FROM studio_person_attribute_definitions WHERE attribute_key=?',(change['key'],)).fetchone()
            if row is None: raise ValueError('Unknown attribute definition.')
            state=change['state'];source=change['source'];evidence=change.get('evidence')
            if source not in ('manual','reviewed'): raise ValueError('Only manual or reviewed information is allowed.')
            if source=='reviewed' and (not evidence or not evidence.strip()): raise ValueError('Reviewed information requires evidence.')
            if state not in ('known','unknown','missing'): raise ValueError('Unsupported attribute state.')
            value=change.get('value');unit=change.get('unit')
            if 'enabled' in row.keys() and (not row['enabled'] or row['archived']):
                raise ValueError('This attribute is disabled or archived.')
            if state=='known':
                if unit is None and 'default_unit' in row.keys():
                    unit = row['default_unit']
                normalized,terms=normalize(row,value,unit)
            else:
                if value is not None or unit is not None: raise ValueError('Unknown or missing attributes cannot have a value or unit.')
                normalized,terms=None,[]
            prepared.append((change,state,source,evidence,value,unit,normalized,terms))
        operation=str(uuid4());stamp=now()
        for change,state,source,evidence,value,unit,normalized,terms in prepared:
            key=change['key'];before=snapshot(conn.execute('SELECT * FROM studio_person_attribute_values WHERE identity_id=? AND attribute_key=?',(pid,key)).fetchone())
            conn.execute('DELETE FROM studio_person_attribute_terms WHERE identity_id=? AND attribute_key=?',(pid,key))
            if state=='missing':conn.execute('DELETE FROM studio_person_attribute_values WHERE identity_id=? AND attribute_key=?',(pid,key))
            else:
                conn.execute('''INSERT INTO studio_person_attribute_values VALUES (?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(identity_id,attribute_key) DO UPDATE SET state=excluded.state,raw_json=excluded.raw_json,
                    normalized_json=excluded.normalized_json,unit=excluded.unit,source=excluded.source,evidence=excluded.evidence,updated_at=excluded.updated_at''',
                    (pid,key,state,encode(value) if state=='known' else None,encode(normalized) if state=='known' else None,unit,source,evidence,stamp,stamp))
                conn.executemany('INSERT INTO studio_person_attribute_terms VALUES (?,?,?,?,?)',[(pid,key,i,t,n) for i,(t,n) in enumerate(terms)])
            after=snapshot(conn.execute('SELECT * FROM studio_person_attribute_values WHERE identity_id=? AND attribute_key=?',(pid,key)).fetchone())
            conn.execute('INSERT INTO studio_person_attribute_history VALUES (?,?,?,?,?,?,?,?,?,?)',
                         (str(uuid4()),operation,pid,person['person_uuid'],key,encode(before) if before else None,encode(after) if after else None,source,evidence,stamp))
        return {'operation_id':operation,'person_uuid':person['person_uuid'],'updated':len(prepared)}


def read(profile, kind, person_uuid=None, offset=0, limit=50, *, attribute_key=None):
    with closing(read_database(profile)) as conn:
        conn.row_factory=sqlite3.Row;ready(conn)
        if kind=='definition':
            row = conn.execute('SELECT * FROM studio_person_attribute_definitions WHERE attribute_key=?',
                               (attribute_key,)).fetchone()
            if row is None:
                raise KeyError('Attribute definition not found.')
            return definition(row)
        if kind=='definitions':
            order = 'display_order, ' if 'display_order' in columns(conn, 'studio_person_attribute_definitions') else ''
            rows=conn.execute(f'SELECT * FROM studio_person_attribute_definitions ORDER BY builtin DESC,{order}label COLLATE NOCASE,attribute_key LIMIT ? OFFSET ?',(limit+1,offset)).fetchall()
            return {'items':[definition(r) for r in rows[:limit]],'has_more':len(rows)>limit,'offset':offset}
        person=get_row(conn,person_uuid)
        if kind=='values':
            rows=conn.execute('SELECT * FROM studio_person_attribute_values WHERE identity_id=? ORDER BY attribute_key LIMIT ? OFFSET ?',
                              (person['identity_id'],limit+1,offset)).fetchall()
            return {'person_uuid':person['person_uuid'],'items':[{'key':r['attribute_key'],**snapshot(r)} for r in rows[:limit]],
                    'has_more':len(rows)>limit,'offset':offset}
        rows=conn.execute('SELECT * FROM studio_person_attribute_history WHERE identity_id=? ORDER BY rowid DESC LIMIT ? OFFSET ?',(person['identity_id'],limit+1,offset)).fetchall()
        return {'items':[{'event_id':r['event_id'],'operation_id':r['operation_id'],'key':r['attribute_key'],
                'before':json.loads(r['before_json']) if r['before_json'] else None,'after':json.loads(r['after_json']) if r['after_json'] else None,
                'source':r['source'],'evidence':r['evidence'],'created_at':r['created_at']} for r in rows[:limit]],'has_more':len(rows)>limit,'offset':offset}

MANAGEMENT = {
    'description': ("TEXT NOT NULL DEFAULT ''", ''),
    'category': ("TEXT NOT NULL DEFAULT ''", ''),
    'subcategory': ("TEXT NOT NULL DEFAULT ''", ''),
    'display_order': ('INTEGER NOT NULL DEFAULT 0', 0),
    'enabled': ('INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1))', True),
    'archived': ('INTEGER NOT NULL DEFAULT 0 CHECK(archived IN (0,1))', False),
    'minimum': ('REAL', None),
    'maximum': ('REAL', None),
    'precision': ('INTEGER CHECK(precision BETWEEN 0 AND 9)', None),
    'default_unit': ('TEXT', None),
}


def migrate_organization(conn):
    """Apply v1 to a verified, offline organizational workspace transaction."""
    ready(conn)
    version = conn.execute('PRAGMA main.user_version').fetchone()[0]
    if version == 0:
        for name, (sql, _) in MANAGEMENT.items():
            conn.execute(f'ALTER TABLE main.studio_person_attribute_definitions ADD COLUMN {name} {sql}')
        conn.execute('CREATE INDEX studio_person_attr_values_key ON studio_person_attribute_values(attribute_key,state)')
        conn.execute('PRAGMA main.user_version=1')
    elif version != 1:
        raise ValueError('Unsupported organizational database version.')
    if not MANAGEMENT.keys() <= columns(conn, 'studio_person_attribute_definitions'):
        raise ValueError('Incomplete organizational attribute definition schema.')


def preview_definition(profile, data):
    if profile not in ('organization', 'fixture'):
        raise ValueError('Definition previews require an editable Studio workspace.')
    with closing(read_database(profile)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('BEGIN')
        return plan_definition(conn, data)[1]


def plan_definition(conn, data):
    if not MANAGEMENT.keys() <= columns(conn, 'studio_person_attribute_definitions'):
        raise RuntimeError('Close Studio and apply the organizational attribute migration.')
    old = conn.execute('SELECT * FROM studio_person_attribute_definitions WHERE attribute_key=?',
                       (data['key'],)).fetchone()
    before = definition(old) if old else None
    if before and before['builtin']:
        raise ValueError('Built-in definitions cannot be edited.')
    if not before and data.get('update_only'):
        raise KeyError('Attribute definition not found.')
    if before and data.get('create_only'):
        raise RuntimeError('This identifier is already in use.')
    fields = ('label', 'kind', 'choices', 'units', *MANAGEMENT)
    proposed = {name: default for name, (_, default) in MANAGEMENT.items()}
    proposed.update(choices=[], units=[])
    if before:
        proposed.update({name: before[name] for name in fields})
    proposed.update({name: data[name] for name in fields if name in data})
    if not isinstance(proposed.get('label'), str) or not isinstance(proposed.get('kind'), str):
        raise ValueError('Display name and type are required.')
    key, label, kind, choices, units = validate_definition(dict(proposed, key=data['key']))
    proposed.update(key=key, label=label, kind=kind, choices=choices, units=units)

    for field, limit in [('description', 4000), ('category', 120), ('subcategory', 120)]:
        value = proposed[field]
        if not isinstance(value, str) or len(value) > limit:
            raise ValueError(f'Invalid {field}.')
        proposed[field] = value.strip()
    if type(proposed['display_order']) is not int or abs(proposed['display_order']) > 1000000:
        raise ValueError('Invalid display order.')
    if any(type(proposed[name]) is not bool for name in ('enabled', 'archived')):
        raise ValueError('Enabled and archived must be boolean.')
    low, high, precision = (proposed[k] for k in ('minimum', 'maximum', 'precision'))
    if any(value is not None for value in (low, high, precision)) and kind not in {'number', 'measurement', 'range'}:
        raise ValueError('Numeric constraints require a numeric attribute.')
    for value in (low, high):
        if value is not None:
            number(value)
    if low is not None and high is not None and low > high:
        raise ValueError('Minimum exceeds maximum.')
    if precision is not None and (type(precision) is not int or not 0 <= precision <= 9):
        raise ValueError('Decimal precision must be between 0 and 9.')
    if proposed['default_unit'] is not None and proposed['default_unit'] not in units:
        raise ValueError('Default unit must be one of the supported units.')

    changes = [name for name in fields if before and before[name] != proposed[name]]
    consequential = set(changes) - {'label', 'description', 'category', 'subcategory', 'display_order'}
    blockers = []
    if before:
        if before['kind'] != kind:
            blockers.append('Type is permanent because saved searches may depend on it.')
        if set(before['units']) - set(units) or bool(before['units']) != bool(units):
            blockers.append('Keep existing units and the original unit requirement for saved searches.')
    known, invalid = 0, 0
    candidate = dict(proposed, attribute_key=key, choices_json=encode(choices), units_json=encode(units))
    for row in conn.execute('SELECT raw_json,unit FROM studio_person_attribute_values WHERE attribute_key=? AND state=?',
                            (key, 'known')):
        known += 1
        if consequential & {'minimum', 'maximum', 'precision', 'choices', 'units'} and not blockers:
            try:
                normalize(candidate, json.loads(row['raw_json']), row['unit'])
            except ValueError:
                invalid += 1
    if invalid:
        blockers.append(f'This change would make {invalid} recorded value(s) invalid.')
    references = {'saved': 0, 'smart': 0}
    if consequential:
        for row in conn.execute("""
            SELECT s.kind, count(*) AS total FROM studio_saved_searches s
            WHERE EXISTS (SELECT 1 FROM json_tree(s.definition_json) j
                          WHERE j.key='field' AND j.type='text' AND j.value=?)
            GROUP BY s.kind
        """, (key,)):
            references[row['kind']] = row['total']
    impact = dict(changed_fields=changes, requires_review=bool(consequential), known_values=known,
                  incompatible_values=invalid, saved_searches=references['saved'],
                  smart_collections=references['smart'], blockers=blockers)
    impact['preview_token'] = hashlib.sha256(encode([before, proposed, impact]).encode()).hexdigest()
    return proposed, impact


def save_organization_definition(conn, data):
    proposed, impact = plan_definition(conn, data)
    if impact['blockers']:
        raise ValueError(' '.join(impact['blockers']))
    token = data.get('preview_token')
    if (token is not None or impact['requires_review']) and token != impact['preview_token']:
        raise RuntimeError('Preview the current change before saving.')
    key = proposed['key']
    stamp = now()
    cols = ','.join(MANAGEMENT)
    placeholders = ','.join('?' for _ in MANAGEMENT)
    assignments = ','.join(f'{column}=excluded.{column}' for column in MANAGEMENT)
    conn.execute(f'''INSERT INTO studio_person_attribute_definitions ({DEFINITION_COLUMNS},{cols})
        VALUES (?,?,?,?,?,?,?,?,{placeholders})
        ON CONFLICT(attribute_key) DO UPDATE SET label=excluded.label,choices_json=excluded.choices_json,
            units_json=excluded.units_json,updated_at=excluded.updated_at,{assignments}''',
        (key, proposed['label'], proposed['kind'], encode(proposed['choices']), encode(proposed['units']),
         0, stamp, stamp, *(proposed[name] for name in MANAGEMENT)))
    return definition(conn.execute('SELECT * FROM studio_person_attribute_definitions WHERE attribute_key=?',
                                   (key,)).fetchone())


def numeric_value(row, value):
    n = number(value)
    fields = row.keys()
    if 'precision' in fields and row['precision'] is not None:
        if Decimal(str(n)).normalize().as_tuple().exponent < -row['precision']:
            raise ValueError(f"Use at most {row['precision']} decimal places.")
    if ('minimum' in fields and row['minimum'] is not None and n < row['minimum']
            or 'maximum' in fields and row['maximum'] is not None and n > row['maximum']):
        raise ValueError('Number outside the configured bounds.')
    return n

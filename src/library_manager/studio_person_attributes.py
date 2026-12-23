"""Manual, person-level attributes for explicitly marked Studio fixtures.

The identity integer remains the internal key. Existing legacy observations,
including identities.country_of_origin_code, are not promoted or overwritten.
"""
from __future__ import annotations
from contextlib import closing
import json
import math
import re
import sqlite3
from uuid import uuid4
from library_manager.studio_people import checked_context, columns, get_row, now, require_schema, transaction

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
            conn.execute('INSERT OR IGNORE INTO studio_person_attribute_definitions VALUES (?,?,?,?,?,?,?,?)',
                         (key,label,kind,'[]',encode(units),1,stamp,stamp))
            row=conn.execute('SELECT kind,builtin,units_json,choices_json FROM studio_person_attribute_definitions WHERE attribute_key=?',(key,)).fetchone()
            if row['kind']!=kind or row['builtin']!=1 or json.loads(row['units_json'])!=units or json.loads(row['choices_json'])!=[]:
                raise ValueError('Conflicting built-in attribute definition.')
        return {'ready':True}


def ready(conn):
    if not {'attribute_key','kind','choices_json','units_json'} <= columns(conn,'studio_person_attribute_definitions') or not {'identity_id','attribute_key','raw_json','normalized_json'} <= columns(conn,'studio_person_attribute_values') or not columns(conn,'studio_person_attribute_history') or not columns(conn,'studio_person_attribute_terms'):
        raise ValueError('Run the fixture person attribute migration first.')


def validate_definition(data):
    key=data['key']; label=data['label'].strip(); kind=data['kind']
    choices=data.get('choices',[]);units=data.get('units',[])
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
    key,label,kind,choices,units=validate_definition(data)
    with transaction(profile) as conn:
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
            conn.execute('INSERT INTO studio_person_attribute_definitions VALUES (?,?,?,?,?,?,?,?)',(key,label,kind,encode(choices),encode(units),0,stamp,stamp))
        return definition(conn.execute('SELECT * FROM studio_person_attribute_definitions WHERE attribute_key=?',(key,)).fetchone())


def definition(row):
    return {'key':row['attribute_key'],'label':row['label'],'kind':row['kind'],'choices':json.loads(row['choices_json']),
            'units':json.loads(row['units_json']),'normalized_unit':'cm' if row['attribute_key']=='height' else None,'builtin':bool(row['builtin']),'created_at':row['created_at'],'updated_at':row['updated_at']}


def number(value):
    if isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value): raise ValueError('A finite number is required.')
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
        n=number(value)
        if row['attribute_key']=='height':
            n=n*{'cm':1,'m':100,'in':2.54,'ft':30.48}[unit]
            if not 0<n<=1000: raise ValueError('Height must be positive and no more than 1000 cm.')
        return n,[(None,n)]
    if kind=='range':
        if not isinstance(value,dict) or set(value)!={'min','max'}: raise ValueError('A range requires min and max.')
        low,high=number(value['min']),number(value['max'])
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
            if state=='known': normalized,terms=normalize(row,value,unit)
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


def read(profile, kind, person_uuid=None, offset=0, limit=50):
    context=checked_context(profile)
    with closing(sqlite3.connect(context.database.as_uri()+'?mode=ro',uri=True)) as conn:
        conn.row_factory=sqlite3.Row;ready(conn)
        if kind=='definitions':
            rows=conn.execute('SELECT * FROM studio_person_attribute_definitions ORDER BY builtin DESC,label COLLATE NOCASE,attribute_key LIMIT ? OFFSET ?',(limit+1,offset)).fetchall()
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

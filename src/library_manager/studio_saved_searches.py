"""Persistent, versioned virtual queries in marked disposable Studio catalogs."""
from contextlib import closing
import json
import sqlite3
import time
from typing import Literal
from uuid import UUID, uuid4
from pydantic import Field, model_validator
from library_manager.studio_search import Contract, Search as GallerySearch, Parent
from library_manager.structured_attribute_search import Search as Attributes, compile_person
from library_manager.studio_people import checked_context, transaction, now, columns
from library_manager.db.readonly import ReadOnlySQLite
from library_manager.config import load_config
from library_manager.studio import StudioRepository


class GalleryFilters(Parent):
    sort: Literal['file_id','filename','tags','person','date_added'] = 'file_id'


class PeopleFilters(Contract):
    q: str = Field('', max_length=200)
    name: str = Field('', max_length=200)
    alias: str = Field('', max_length=200)
    favorite: bool = False
    pinned: bool = False
    min_photos: int | None = Field(None, ge=0, le=1000000)
    max_photos: int | None = Field(None, ge=0, le=1000000)
    image_class: Literal['all','sfw','nsfw','unclassified'] = 'all'


class Definition(Contract):
    version: Literal['studio.saved.v1'] = 'studio.saved.v1'
    target: Literal['gallery','people']
    gallery: GallerySearch = Field(default_factory=GallerySearch)
    filters: GalleryFilters = Field(default_factory=GalleryFilters)
    people: PeopleFilters = Field(default_factory=PeopleFilters)
    attributes: Attributes | None = None
    direction: Literal['asc','desc'] = 'asc'

    @model_validator(mode='after')
    def targets(self):
        if self.attributes is not None and self.gallery.attributes is not None and self.attributes != self.gallery.attributes:
            raise ValueError('Use one current attribute scope; inherited scopes belong in gallery parents.')
        scopes=[self.attributes,self.gallery.attributes,*(p.attributes for p in self.gallery.parents)]
        if any(s is not None and s.target != self.target for s in scopes):
            raise ValueError('Attribute scopes must match the saved search target.')
        if self.filters.rules or self.filters.branches or self.filters.within or self.filters.attributes:
            raise ValueError('Advanced criteria belong in gallery, not filters.')
        if self.people.min_photos is not None and self.people.max_photos is not None and self.people.min_photos>self.people.max_photos:
            raise ValueError('Minimum photo count exceeds maximum.')
        return self


class Record(Contract):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field('', max_length=4000)
    kind: Literal['saved','smart'] = 'saved'
    favorite: bool = False
    pinned: bool = False
    cover_uuid: UUID | None = None
    definition: Definition
    revision: int | None = Field(None, ge=1)


def migrate(profile):
    with transaction(profile) as conn:
        conn.execute('''CREATE TABLE IF NOT EXISTS studio_saved_searches (
            search_uuid TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('saved','smart')), favorite INTEGER NOT NULL,
            pinned INTEGER NOT NULL, cover_uuid TEXT, definition_json TEXT NOT NULL,
            revision INTEGER NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)''')
        conn.execute('CREATE INDEX IF NOT EXISTS studio_saved_search_order ON studio_saved_searches(kind,pinned DESC,favorite DESC,name,search_uuid)')
        conn.execute('''CREATE TABLE IF NOT EXISTS studio_saved_search_history (
            event_uuid TEXT PRIMARY KEY,search_uuid TEXT NOT NULL,before_json TEXT,after_json TEXT,created_at TEXT NOT NULL)''')
        if not {'search_uuid','name','description','kind','favorite','pinned','cover_uuid','definition_json','revision','created_at','updated_at'} <= columns(conn,'studio_saved_searches'):
            raise ValueError('Conflicting saved-search schema; no reset was attempted.')
        return {'ready':True}


def repository(profile):
    if profile == 'organization':
        from library_manager.studio_organization import catalog_view
        db = catalog_view()
        db.operation_deadline = time.monotonic() + 5
        return StudioRepository(db, load_config())
    context=checked_context(profile)
    return StudioRepository(ReadOnlySQLite(context.database,query_timeout_ms=5000,operation_deadline=time.monotonic()+5),load_config())


def validate(repo, definition):
    for scope in [definition.attributes,definition.gallery.attributes,*(p.attributes for p in definition.gallery.parents)]:
        if scope and scope.person:
            compile_person(repo.db,scope.person)
    return definition


def decode(row):
    result=dict(row)
    if 'definition_json' in result:result['definition']=json.loads(result.pop('definition_json'))
    result['favorite']=bool(result['favorite']);result['pinned']=bool(result['pinned'])
    return result


def read(profile, key=None, kind=None, offset=0, limit=48):
    from library_manager.studio_people import read_database
    with closing(read_database(profile)) as conn:
        conn.row_factory=sqlite3.Row;conn.execute('PRAGMA query_only=ON')
        if key:
            row=conn.execute('SELECT * FROM studio_saved_searches WHERE search_uuid=?',(str(UUID(key)),)).fetchone()
            if row is None:raise KeyError('Saved search or collection not found.')
            return decode(row)
        rows=conn.execute('SELECT s.search_uuid,s.name,s.description,s.kind,s.favorite,s.pinned,s.cover_uuid,s.revision,s.created_at,s.updated_at,a.file_id AS cover_file_id FROM studio_saved_searches s LEFT JOIN asset_identities a ON a.asset_id=s.cover_uuid WHERE s.kind=? ORDER BY s.pinned DESC,s.favorite DESC,s.name COLLATE NOCASE,s.search_uuid LIMIT ? OFFSET ?',
                          (kind or 'saved',limit+1,offset)).fetchall()
        return dict(items=[decode(r) for r in rows[:limit]],has_more=len(rows)>limit,offset=offset,limit=limit)


def save(profile, body, key=None):
    repo=repository(profile); validate(repo,body.definition)
    if profile == 'organization':
        gallery = body.definition.gallery
        if (gallery.anchor or gallery.packet or gallery.within or body.definition.filters.same_name_as
                or any(p.within or p.same_name_as for p in gallery.parents)):
            raise ValueError('Save catalog filters without temporary image IDs or reference vectors.')
    if len(body.definition.model_dump_json().encode('utf-8'))>256000:raise ValueError('Saved definitions are limited to 256 KB.')
    if not body.name.strip():raise ValueError('Enter a search or collection name.')
    if body.cover_uuid and not repo.db.fetch_one('SELECT 1 FROM asset_identities WHERE asset_id=?',[str(body.cover_uuid)]):
        raise ValueError('Cover photograph is not registered.')
    key=str(UUID(key)) if key else str(uuid4());stamp=now()
    with transaction(profile, image_uuids=[str(body.cover_uuid)] if body.cover_uuid else []) as conn:
        if profile == 'organization' and body.cover_uuid and not conn.execute(
                'SELECT 1 FROM asset_identities WHERE asset_id=?', (str(body.cover_uuid),)).fetchone():
            raise ValueError('Cover photograph is unavailable.')
        row=conn.execute('SELECT * FROM studio_saved_searches WHERE search_uuid=?',(key,)).fetchone()
        if body.revision is not None and (row is None or row['revision']!=body.revision):
            raise RuntimeError('This item changed. Reopen it before saving.')
        if row is not None and body.revision is None:raise RuntimeError('A revision is required to edit an existing item.')
        revision=row['revision']+1 if row else 1
        conn.execute('''INSERT INTO studio_saved_searches VALUES (?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(search_uuid) DO UPDATE SET name=excluded.name,description=excluded.description,
            kind=excluded.kind,favorite=excluded.favorite,pinned=excluded.pinned,cover_uuid=excluded.cover_uuid,
            definition_json=excluded.definition_json,revision=excluded.revision,updated_at=excluded.updated_at''',
            (key,body.name.strip(),body.description,body.kind,int(body.favorite),int(body.pinned),str(body.cover_uuid) if body.cover_uuid else None,
             body.definition.model_dump_json(),revision,row['created_at'] if row else stamp,stamp))
        after=decode(conn.execute('SELECT * FROM studio_saved_searches WHERE search_uuid=?',(key,)).fetchone())
        conn.execute('INSERT INTO studio_saved_search_history VALUES (?,?,?,?,?)',(str(uuid4()),key,json.dumps(decode(row)) if row else None,json.dumps(after),stamp))
    return after


def remove(profile,key,revision):
    key=str(UUID(key))
    with transaction(profile) as conn:
        row=conn.execute('SELECT * FROM studio_saved_searches WHERE search_uuid=?',(key,)).fetchone()
        if row is None:raise KeyError('Saved item not found.')
        if row['revision']!=revision:raise RuntimeError('This item changed. Reopen it before deleting.')
        conn.execute('DELETE FROM studio_saved_searches WHERE search_uuid=?',(key,))
        conn.execute('INSERT INTO studio_saved_search_history VALUES (?,?,?,?,?)',(str(uuid4()),key,json.dumps(decode(row)),None,now()))
    return {'deleted':key}


def evaluate(profile,key,offset=0,limit=48):
    saved=read(profile,key); definition=Definition.model_validate(saved['definition'])
    repo=repository(profile);validate(repo,definition)
    if definition.target=='people':
        result=repo.people(offset=offset,limit=limit,structured=definition.attributes,**definition.people.model_dump())
    else:
        filters=definition.filters.model_dump(exclude={'rules','branches','within','attributes'})
        result=repo.browse(**filters,direction=definition.direction,advanced=definition.gallery,
                          structured=definition.attributes or definition.gallery.attributes,offset=offset,limit=limit)
    result['saved_item']={k:saved[k] for k in ('search_uuid','name','kind','revision')}
    return result

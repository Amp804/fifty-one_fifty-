"""Fixture-only manual person attribute endpoints."""
from typing import Any, Literal
from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt
from library_manager import studio_person_attributes as service
from .studio_people import run
router=APIRouter(prefix='/person-attributes',tags=['fixture person attributes'])
Profile=Literal['production', 'fixture', 'organization']
class Definition(BaseModel):
    key:str=Field(min_length=1,max_length=64)
    label:str=Field(min_length=1,max_length=120)
    kind:Literal['text','number','boolean','single','multi','range','measurement']
    choices:list[str]=Field(default_factory=list,max_length=100)
    units:list[str]=Field(default_factory=list,max_length=20)
class DefinitionPatch(BaseModel):
    model_config = ConfigDict(extra='forbid')

    label: str | None = Field(None, min_length=1, max_length=120)
    kind: Literal['text','number','boolean','single','multi','range','measurement'] | None = None
    choices: list[str] | None = Field(None, max_length=100)
    units: list[str] | None = Field(None, max_length=20)
    description: str | None = Field(None, max_length=4000)
    category: str | None = Field(None, max_length=120)
    subcategory: str | None = Field(None, max_length=120)
    display_order: StrictInt | None = None
    enabled: StrictBool | None = None
    archived: StrictBool | None = None
    minimum: StrictInt | StrictFloat | None = None
    maximum: StrictInt | StrictFloat | None = None
    precision: StrictInt | None = None
    default_unit: str | None = Field(None, max_length=120)
    preview_token: str | None = Field(None, pattern=r'^[0-9a-f]{64}$')

class NewDefinition(DefinitionPatch):
    key: str = Field(pattern=r'^[a-z][a-z0-9_]{0,63}$')

class Change(BaseModel):
    key:str=Field(min_length=1,max_length=64)
    state:Literal['known','unknown','missing']
    value:Any=None
    unit:str|None=Field(default=None,max_length=120)
    source:Literal['manual','reviewed']='manual'
    evidence:str|None=Field(default=None,max_length=2000)
class Changes(BaseModel):
    changes:list[Change]=Field(min_length=1,max_length=32)
@router.post('/migrate')
def migrate(profile:Profile='production'): return run(lambda:service.migrate(profile))
@router.get('/definitions')
def definitions(profile:Profile='production',offset:int=Query(0,ge=0,le=1000000),limit:int=Query(50,ge=1,le=100)):
    return run(lambda:service.read(profile,'definitions',offset=offset,limit=limit))
@router.get('/definitions/{attribute_key}')
def get_definition(attribute_key: str, profile: Profile = 'production'):
    return run(lambda: service.read(profile, 'definition', attribute_key=attribute_key))

@router.post('/definitions')
def create_definition(body: NewDefinition, profile: Literal['organization', 'fixture']):
    return run(lambda: service.save_definition(profile, dict(body.model_dump(exclude_unset=True), create_only=True)))

@router.post('/definitions/{attribute_key}/preview')
def preview_definition(attribute_key: str, body: DefinitionPatch, profile: Literal['organization', 'fixture']):
    data = dict(body.model_dump(exclude_unset=True, exclude={'preview_token'}), key=attribute_key, update_only=True)
    return run(lambda: service.preview_definition(profile, data))

@router.patch('/definitions/{attribute_key}')
def patch_definition(attribute_key: str, body: DefinitionPatch, profile: Literal['organization', 'fixture']):
    data = dict(body.model_dump(exclude_unset=True), key=attribute_key, update_only=True)
    return run(lambda: service.save_definition(profile, data))

@router.put('/definitions/{attribute_key}')
def define(attribute_key:str,body:Definition,profile:Profile='production'):
    def save():
        if attribute_key!=body.key: raise ValueError('Attribute key must match the URL.')
        return service.save_definition(profile,body.model_dump())
    return run(save)
@router.get('/people/{person_uuid}')
def values(person_uuid:str,profile:Profile='production',offset:int=Query(0,ge=0,le=1000000),limit:int=Query(50,ge=1,le=100)):
    return run(lambda:service.read(profile,'values',person_uuid=person_uuid,offset=offset,limit=limit))
@router.put('/people/{person_uuid}')
def update(person_uuid:str,body:Changes,profile:Profile='production'):
    return run(lambda:service.update(profile,person_uuid,[x.model_dump() for x in body.changes]))
@router.get('/people/{person_uuid}/history')
def history(person_uuid:str,profile:Profile='production',offset:int=Query(0,ge=0,le=1000000),limit:int=Query(50,ge=1,le=100)):
    return run(lambda:service.read(profile,'history',person_uuid=person_uuid,offset=offset,limit=limit))

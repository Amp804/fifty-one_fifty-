"""Fixture-only manual person attribute endpoints."""
from typing import Any, Literal
from fastapi import APIRouter, Query
from pydantic import BaseModel, Field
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

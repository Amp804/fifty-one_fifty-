from typing import Literal
from fastapi import APIRouter, Query
from library_manager import studio_saved_searches as service
from .studio_people import run

router=APIRouter(prefix='/saved-searches',tags=['fixture saved searches'])
Profile=Literal['production', 'fixture', 'organization']

@router.post('/migrate')
def migrate(profile:Profile='production'):return run(lambda:service.migrate(profile))

@router.get('')
def listing(profile:Profile='production',kind:Literal['saved','smart']='saved',offset:int=Query(0,ge=0,le=100000),limit:int=Query(48,ge=1,le=60)):
    return run(lambda:service.read(profile,kind=kind,offset=offset,limit=limit))

@router.post('')
def create(body:service.Record,profile:Profile='production'):return run(lambda:service.save(profile,body))

@router.get('/{key}')
def item(key:str,profile:Profile='production'):return run(lambda:service.read(profile,key))

@router.put('/{key}')
def update(key:str,body:service.Record,profile:Profile='production'):
    if body.revision is None:
        from fastapi import HTTPException
        raise HTTPException(422,'A revision is required.')
    return run(lambda:service.save(profile,body,key))

@router.delete('/{key}')
def delete(key:str,profile:Profile='production',revision:int=Query(...,ge=1),confirm:bool=False):
    if not confirm:
        from fastapi import HTTPException
        raise HTTPException(422,'Confirm deletion explicitly.')
    return run(lambda:service.remove(profile,key,revision))

@router.get('/{key}/run')
def execute(key:str,profile:Profile='production',offset:int=Query(0,ge=0,le=100000),limit:int=Query(48,ge=1,le=60)):
    def action():
        from library_manager.api.studio import execute as checked_execute
        return checked_execute(lambda:service.evaluate(profile,key,offset,limit))
    return run(action)

"""Fixture-only manual image classification endpoints."""
from typing import Literal
from fastapi import APIRouter
from pydantic import BaseModel, Field
from library_manager import studio_image_classification as service
from .studio_people import run
router=APIRouter(prefix='/image-classification',tags=['fixture image classification'])
Profile=Literal['production', 'fixture', 'organization']
class Classification(BaseModel):
    image_uuids:list[str]=Field(min_length=1,max_length=200)
    classification:Literal['sfw','nsfw','unclassified']
@router.post('/migrate')
def migrate(profile:Profile='production'):return run(lambda:service.migrate(profile))
@router.get('/{image_uuid}')
def read(image_uuid:str,profile:Profile='production'):return run(lambda:service.read(profile,image_uuid))
@router.post('')
def update(body:Classification,profile:Profile='production'):return run(lambda:service.set_classification(profile,body.image_uuids,body.classification))

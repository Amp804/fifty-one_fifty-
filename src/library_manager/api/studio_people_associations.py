"""Reviewed fixture-only People association endpoints."""
from typing import Literal
from fastapi import APIRouter, Query
from pydantic import BaseModel, Field
from library_manager import studio_people_associations as service
from .studio_people import run

router = APIRouter(prefix='/people-associations', tags=['fixture People associations'])
Profile = Literal['production', 'fixture', 'organization']

class Face(BaseModel):
    image_uuid: str
    person_uuid: str
    region_id: int = Field(gt=0)

class Selection(BaseModel):
    image_uuids: list[str] = Field(min_length=1, max_length=200)
    person_uuids: list[str] = Field(min_length=1, max_length=20)
    action: Literal['assign','remove']
    status: Literal['confirmed','suggested','rejected'] | None = None
    replace: bool = False
    faces: list[Face] = Field(default_factory=list, max_length=200)

class Apply(BaseModel):
    selection: Selection
    preview_digest: str = Field(min_length=64, max_length=64)

@router.post('/migrate')
def migrate(profile: Profile = 'production'):
    return run(lambda: service.migrate(profile))

@router.post('/preview')
def preview(body: Selection, profile: Profile = 'production'):
    return run(lambda: service.preview(profile, body.model_dump()))

@router.post('/apply')
def apply(body: Apply, profile: Profile = 'production'):
    return run(lambda: service.apply(profile, body.selection.model_dump(), body.preview_digest))

@router.get('/operations/{operation_id}')
def operation(operation_id: str, profile: Profile = 'production'):
    return run(lambda: service.operation(profile, operation_id))

@router.post('/operations/{operation_id}/reverse')
def reverse(operation_id: str, profile: Profile = 'production'):
    return run(lambda: service.reverse(profile, operation_id))

@router.get('/images/{image_uuid}/people')
def image_people(image_uuid: str, profile: Profile = 'production', offset: int = Query(0,ge=0,le=1000000), limit: int = Query(50,ge=1,le=100)):
    return run(lambda: service.people_for_image(profile,image_uuid,offset,limit))

@router.get('/people/{person_uuid}/images')
def person_images(person_uuid: str, profile: Profile = 'production', status: Literal['confirmed','suggested','rejected'] = 'confirmed', offset: int = Query(0,ge=0,le=1000000), limit: int = Query(50,ge=1,le=100)):
    return run(lambda: service.images_for_person(profile,person_uuid,status,offset,limit))

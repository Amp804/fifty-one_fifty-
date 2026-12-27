"""Loopback-only fixture People identity endpoints."""
from __future__ import annotations

import sqlite3
from typing import Literal
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from library_manager import studio_people
from library_manager.studio_file_operations import FixtureOperationsUnavailable
from .envelope import envelope

router = APIRouter(prefix='/people-edit', tags=['fixture people'])
Profile = Literal['production', 'fixture', 'organization']

class PersonCreate(BaseModel):
    display_name: str | None = Field(default=None, max_length=500)
    notes: str | None = Field(default=None, max_length=10000)
    favorite: bool = False
    pinned: bool = False

class PersonEdit(BaseModel):
    display_name: str | None = Field(default=None, max_length=500)
    notes: str | None = Field(default=None, max_length=10000)
    favorite: bool | None = None
    pinned: bool | None = None

class Alias(BaseModel):
    alias_text: str = Field(min_length=1, max_length=500)


def run(fn):
    try:
        return envelope(fn())
    except FixtureOperationsUnavailable as exc:
        raise HTTPException(403, str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(503, 'Studio storage unavailable. Check the catalog and workspace, then restart.') from exc

@router.post('/migrate')
def migrate(profile: Profile = 'production'):
    return run(lambda: studio_people.migrate(profile))

@router.post('')
def create(body: PersonCreate, profile: Profile = 'production'):
    return run(lambda: studio_people.create(profile, body.model_dump()))

@router.get('')
def search(profile: Profile = 'production', q: str = Query('', max_length=500),
           offset: int = Query(0, ge=0, le=1000000), limit: int = Query(50, ge=1, le=60)):
    return run(lambda: studio_people.read(profile, 'search', query=q, offset=offset, limit=limit))

@router.get('/{person_uuid}')
def person(person_uuid: str, profile: Profile = 'production'):
    return run(lambda: studio_people.read(profile, 'person', person_uuid=person_uuid))

@router.patch('/{person_uuid}')
def edit(person_uuid: str, body: PersonEdit, profile: Profile = 'production'):
    return run(lambda: studio_people.mutate(profile, person_uuid, 'edit', body.model_dump(exclude_unset=True)))

@router.post('/{person_uuid}/aliases')
def add_alias(person_uuid: str, body: Alias, profile: Profile = 'production'):
    return run(lambda: studio_people.mutate(profile, person_uuid, 'alias_add', body.model_dump()))

@router.patch('/{person_uuid}/aliases/{alias_id}')
def edit_alias(person_uuid: str, alias_id: int, body: Alias, profile: Profile = 'production'):
    return run(lambda: studio_people.mutate(profile, person_uuid, 'alias_edit', body.model_dump(), alias_id))

@router.delete('/{person_uuid}/aliases/{alias_id}')
def remove_alias(person_uuid: str, alias_id: int, profile: Profile = 'production'):
    return run(lambda: studio_people.mutate(profile, person_uuid, 'alias_remove', alias_id=alias_id))

@router.get('/{person_uuid}/history')
def history(person_uuid: str, profile: Profile = 'production', offset: int = Query(0, ge=0, le=1000000), limit: int = Query(50, ge=1, le=60)):
    return run(lambda: studio_people.read(profile, 'history', person_uuid=person_uuid, offset=offset, limit=limit))

@router.post('/{person_uuid}/history/{event_id}/reverse')
def reverse(person_uuid: str, event_id: str, profile: Profile = 'production'):
    return run(lambda: studio_people.reverse(profile, person_uuid, event_id))

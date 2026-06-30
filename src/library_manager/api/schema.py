from __future__ import annotations

from fastapi import APIRouter, Query

from library_manager.db.schema_catalog import describe_object, find_columns, schema_summary

from .deps import get_db
from .envelope import envelope


router = APIRouter(prefix="/schema", tags=["schema"])


@router.get("/summary")
def summary(profile: str = Query("production", pattern="^(production|fixture)$")):
    return envelope(schema_summary(get_db(profile)))


@router.get("/objects/{name}")
def describe(name: str, profile: str = Query("production", pattern="^(production|fixture)$")):
    return envelope(describe_object(get_db(profile), name))


@router.get("/columns")
def columns(pattern: str, profile: str = Query("production", pattern="^(production|fixture)$")):
    return envelope(find_columns(get_db(profile), pattern))


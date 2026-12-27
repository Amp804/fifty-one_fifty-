"""Read-only structured search over explicitly designated disposable catalogs."""
from typing import Literal
from fastapi import APIRouter, Query
from library_manager.structured_attribute_search import Search, compile_person, image_classes
from library_manager.studio import PERSON, CONFIRMED
from library_manager.studio_people import checked_context
from .studio_people import run

router = APIRouter(prefix='/search/attributes', tags=['fixture structured search'])


@router.post('')
def search(body: Search, profile: Literal['production', 'fixture'] = 'production',
           cards: bool = False, name: str = Query('', max_length=200), alias: str = Query('', max_length=200),
           favorite: bool = False, pinned: bool = False,
           min_photos: int | None = Query(None, ge=0, le=1000000), max_photos: int | None = Query(None, ge=0, le=1000000),
           image_class: Literal['all','sfw','nsfw','unclassified'] = 'all'):
    def action():
        # Resolve the guarded target before constructing any repository.
        context = checked_context(profile)
        from library_manager.api.studio import execute
        from library_manager.config import load_config
        from library_manager.db.readonly import ReadOnlySQLite
        from library_manager.studio import StudioRepository
        import time
        db = ReadOnlySQLite(context.database)
        db.query_timeout_ms = 5000
        db.operation_deadline = time.monotonic() + 5
        repo = StudioRepository(db, load_config())

        def query():
            if body.target == 'gallery':
                result = repo.browse(q=body.q, root=body.root, offset=body.offset,
                                     limit=body.limit, structured=body)
            elif cards:
                result = repo.people(body.q, body.offset, body.limit, name=name, alias=alias,
                    favorite=favorite, pinned=pinned, min_photos=min_photos, max_photos=max_photos,
                    image_class=image_class, structured=body)
            else:
                caps = repo.capabilities()
                name_clause, args = repo._person_filter(body.q, None, caps)
                conditions = [PERSON, '(' + name_clause + ')']
                if body.person is not None:
                    sql, params = compile_person(db, body.person)
                    conditions.append(sql); args.extend(params)
                if body.classifications:
                    sql, params = image_classes('f', body.classifications)
                    conditions.append(f'EXISTS (SELECT 1 FROM file_identity_links l JOIN files f ON f.file_id=l.file_id WHERE l.identity_id=i.identity_id AND {CONFIRMED} AND {sql})')
                    args.extend(params)
                rows = db.fetch_all(f'''SELECT i.identity_id,i.person_uuid,i.canonical_label
                    FROM identities i WHERE {' AND '.join(conditions)}
                    ORDER BY i.canonical_label COLLATE NOCASE,i.identity_id LIMIT ? OFFSET ?''',
                    [*args, body.limit + 1, body.offset])
                result = dict(items=rows[:body.limit], has_more=len(rows) > body.limit,
                              offset=body.offset, limit=body.limit, read_only=True, database_written=False)
            result['search'] = body.model_dump(mode='json')
            return result
        return execute(query)
    return run(action)

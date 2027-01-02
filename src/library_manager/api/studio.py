"""Local-only Studio UI, read-only catalog queries and transient reference inference."""
from __future__ import annotations

from pathlib import Path
import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
import sqlite3
import time
import base64
from typing import Annotated, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from PIL import UnidentifiedImageError, Image

from library_manager.config import load_config
from library_manager.db.readonly import QueryTimeoutError
from library_manager.file_location import filesystem_io_path
from library_manager.studio import StudioRepository, StudioUnavailable
from library_manager.studio_source_history import source_history
from .deps import get_db
from .envelope import envelope
from .studio_image_classification import router as image_classification_router
from .studio_person_attributes import router as person_attributes_router
from .studio_attribute_search import router as attribute_search_router
from .studio_saved_searches import router as saved_search_router
from .studio_people import router as people_edit_router
from .studio_people_associations import router as people_association_router
from .studio_scans import router as library_scan_router
from .studio_person_preview import prepare_router as person_prepare_router, router as person_preview_router
from .studio_file_operations import router as file_operations_router
from library_manager import studio_search as search, studio_inference as inference
from starlette.concurrency import run_in_threadpool


def local_request(request: Request) -> None:
    if request.url.hostname not in {'127.0.0.1', 'localhost', '::1', 'testserver'}:
        raise HTTPException(403, 'Studio is available only on loopback.')
    if request.client and request.client.host not in {'127.0.0.1', '::1', 'testclient'}:
        raise HTTPException(403, 'Studio is available only on loopback.')
    origin = request.headers.get('origin')
    if origin and origin != str(request.base_url).rstrip('/'):
        raise HTTPException(403, 'Cross-origin studio requests are unavailable.')


router = APIRouter(prefix='/studio', tags=['studio'], dependencies=[Depends(local_request)])
router.include_router(library_scan_router)
router.include_router(person_preview_router)

editing_router = APIRouter(prefix='/studio', dependencies=[Depends(local_request)])
editing_router.include_router(image_classification_router)
editing_router.include_router(person_attributes_router)
editing_router.include_router(attribute_search_router)
editing_router.include_router(saved_search_router)
editing_router.include_router(people_edit_router)
editing_router.include_router(people_association_router)

fixture_router = APIRouter(prefix='/studio', dependencies=[Depends(local_request)])
fixture_router.include_router(file_operations_router)


def require_fixture_profile(request: Request) -> None:
    if request.query_params.getlist('profile') != ['fixture']:
        raise HTTPException(403, 'This Studio service requires the fixture profile.')


fixture_router.include_router(person_prepare_router, dependencies=[Depends(require_fixture_profile)])


STATIC = Path(__file__).resolve().parents[1] / 'studio_web'
Profile = Literal['production', 'fixture', 'organization']
FileID = Annotated[int, Query(ge=1, le=9_223_372_036_854_775_807)]
HEADERS = {'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer'}


def repository(profile: str) -> StudioRepository:
    if profile == 'organization':
        from library_manager.studio_organization import catalog_view
        from library_manager.studio_file_operations import FixtureOperationsUnavailable
        try:
            db = catalog_view()
        except FixtureOperationsUnavailable as exc:
            raise HTTPException(403, str(exc)) from exc
    else:
        db = get_db(profile)
    db.query_timeout_ms = 5000
    db.operation_deadline = time.monotonic() + 5
    return StudioRepository(db, load_config())


def execute(action):
    try:
        return action()
    except QueryTimeoutError as exc:
        raise HTTPException(503, 'Query exceeded the five-second budget. Narrow the root or filters and retry.') from exc
    except FileNotFoundError as exc:
        raise HTTPException(404, 'Catalog or current file location is unavailable.') from exc
    except (StudioUnavailable, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc
    except (sqlite3.Error, OSError) as exc:
        raise HTTPException(503, 'Catalog or media unavailable. Check local configuration and retry.') from exc


@router.get('', include_in_schema=False)
@router.get('/', include_in_schema=False)
def index():
    return FileResponse(STATIC / 'index.html', headers={**HEADERS,
        'Content-Security-Policy': "default-src 'self'; img-src 'self' blob:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'self' http://localhost:* http://127.0.0.1:*"})


@router.get('/assets/{name}', include_in_schema=False)
def asset(name: Literal['studio.css', 'studio.js', 'studio_drafts.js','studio_search.js','countries.js','studio_scans.js','studio_person_preview.js','studio_moves.js','studio_people_editor.js','studio_people_assign.js','studio_people_attributes.js','studio_attribute_filters.js','studio_saved_searches.js','studio_backup.js','studio_attribute_manager.js']):
    return FileResponse(STATIC / name, headers=HEADERS)


@fixture_router.get('/fixture-ready', include_in_schema=False)
def fixture_ready():
    # Only launchers that explicitly enabled the marked disposable fixture can
    # answer this probe. Do not touch any configured production catalog.
    launch_id = os.environ.get('STUDIO_FIXTURE_LAUNCH_ID')
    if not launch_id:
        raise HTTPException(404, 'Fixture launcher not active.')
    from library_manager.studio_people import checked_context
    from library_manager.studio_file_operations import FixtureOperationsUnavailable
    try:
        checked_context('fixture')
    except FixtureOperationsUnavailable as exc:
        raise HTTPException(503, 'Synthetic fixture is not ready.') from exc
    return {'fixture': True, 'launch_id': launch_id}


@router.get('/capabilities')
def capabilities(profile: Profile = 'production'):
    def read():
        repo = repository(profile)
        return envelope(dict(**repo.capabilities(), roots=repo.roots(), profile=profile, read_only=True))
    return execute(read)


def terms(value: str) -> tuple[str, ...]:
    result = tuple(dict.fromkeys(v.strip().lower() for v in value.split(',') if v.strip()))
    if len(result) > 20:
        raise HTTPException(422, 'Use at most 20 tags per field.')
    return result


@router.get('/files')
def files(profile: Profile = 'production', q: str = Query('', max_length=200),
          root: str = Query('', max_length=200), folder: str = Query('', max_length=1000),
          extension: str = Query('', max_length=20), person: str = Query('', max_length=200),
          person_id: int | None = Query(None, ge=1), assignment: Literal['all','assigned','unassigned'] = 'all', classification: Literal['all','sfw','nsfw','unclassified'] = 'all',
          include: str = Query('', max_length=1000), exclude: str = Query('', max_length=1000),
          tag_mode: Literal['all','any'] = 'all', sort: Literal['file_id','filename','tags','person','date_added'] = 'file_id',
          direction: Literal['asc','desc'] = 'asc', offset: int = Query(0, ge=0, le=9_007_199_254_740_000),
          limit: int = Query(48, ge=1, le=60), same_name_as: FileID | None = None,
          member_id: list[FileID] | None = Query(None, max_length=48)):
    return execute(lambda: envelope(repository(profile).browse(q=q,root=root,folder=folder,extension=extension,
        person=person,person_id=person_id,assignment=assignment,classification=classification,include=terms(include),exclude=terms(exclude),
        tag_mode=tag_mode,sort=sort,direction=direction,offset=offset,limit=limit,
        same_name_as=same_name_as,member_ids=tuple(member_id or ()))))


@router.get('/people')
def people(profile: Profile = 'production', q: str = Query('', max_length=200),
           offset: int = Query(0, ge=0, le=9_007_199_254_740_000), limit: int = Query(48, ge=1, le=60),
           name: str = Query('', max_length=200), alias: str = Query('', max_length=200),
           favorite: bool = False, pinned: bool = False,
           min_photos: int | None = Query(None, ge=0, le=1000000), max_photos: int | None = Query(None, ge=0, le=1000000),
           image_class: Literal['all','sfw','nsfw','unclassified'] = 'all'):
    return execute(lambda: envelope(repository(profile).people(q,offset,limit,name=name,alias=alias,
        favorite=favorite,pinned=pinned,min_photos=min_photos,max_photos=max_photos,image_class=image_class)))


@router.get('/files/{file_id}')
def detail(file_id: int, profile: Profile = 'production'):
    return execute(lambda: envelope(repository(profile).detail(file_id)))


@router.get('/files/{file_id}/source-history')
def history(file_id: int, profile: Profile = 'production', offset: int = Query(0, ge=0),
            limit: int = Query(12, ge=1, le=48)):
    return execute(lambda: envelope(source_history(repository(profile), file_id, offset, limit)))


@router.get('/files/{file_id}/thumbnail')
def thumbnail(file_id: int, profile: Profile = 'production',
              size: int = Query(512, ge=256, le=1024), face: bool = False):
    if size not in {256, 512, 1024}:
        raise HTTPException(422, 'Choose a 256, 512 or 1024 pixel preview.')
    def read():
        try:
            payload = repository(profile).thumbnail(file_id,size,face)
        except (UnidentifiedImageError, Image.DecompressionBombError) as exc:
            raise HTTPException(422, 'Preview format or image dimensions are unsupported.') from exc
        return Response(payload, media_type='image/jpeg', headers=HEADERS)
    return execute(read)

@router.get('/search/inventory')
def inventory(profile: Profile='production'):
    return execute(lambda: envelope(search.inventory(repository(profile))))


@router.get('/search/folders')
def folders(root: str, path: str='', offset: int=Query(0,ge=0), profile: Profile='production'):
    rows=execute(lambda: search.folder_children(repository(profile),root,path,offset))
    return envelope(dict(items=[r['child'] for r in rows[:100]],counts={r['child']:r['n'] for r in rows[:100]},has_more=len(rows)>100))


@router.get('/search/suggestions')
def suggestions(field: Literal['tag','person'], term: str=Query(min_length=1,max_length=120), profile: Profile='production'):
    return execute(lambda: envelope(search.suggestions(repository(profile),field,term)))


@router.get('/search/reference')
def reference(value: str=Query(min_length=1,max_length=500), profile: Profile='production'):
    def find():
        from uuid import UUID
        repo=repository(profile)
        if value.isascii() and value.isdigit():
            if len(value)>16 or int(value)>2**53-1: raise StudioUnavailable('File ID out of range.')
            return [repo.file(int(value))]
        try: uid=str(UUID(value))
        except ValueError: uid=None
        if uid:
            if not search.inspect_asset_identity_schema(repo.db).get('lookup_ready', False): raise StudioUnavailable('Verified UUID lookup unavailable.')
            rows=repo.db.fetch_all('SELECT file_id FROM main.asset_identities WHERE asset_id=?',[uid])
            return [repo.file(r['file_id']) for r in rows]
        return repo.db.fetch_all('SELECT file_id,filename,relative_path FROM files WHERE filename=? COLLATE NOCASE ORDER BY file_id LIMIT 51',[value])
    return execute(lambda: envelope(find()))


@router.post('/search/proofread')
def proofread(text: str=Body(embed=True,min_length=1,max_length=4000),profile: Profile='production'):
    if sys.platform!='win32': raise HTTPException(422,'Windows spellcheck is unavailable on this host.')
    def check():
        script=STATIC.parent/'studio_proofread.ps1'
        try:
            result=subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-STA','-File',str(script)],
                input=json.dumps({'text':text}),capture_output=True,text=True,encoding='utf-8',timeout=15,check=True,
                creationflags=inference.CREATE_FLAGS)
        except subprocess.SubprocessError as exc: raise StudioUnavailable('Windows spellcheck is unavailable.') from exc
        issues=json.loads(result.stdout)['issues']
        known={w.casefold() for w in search.vocabulary()}
        if issues:
            repo=repository(profile)
            if 'tag_norm' in repo.columns('image_tags'):
                words=[i['word'].casefold() for i in issues]
                rows=repo.db.fetch_all(f'SELECT DISTINCT tag_norm FROM image_tags WHERE tag_norm IN ({",".join("?" for _ in words)})',words)
                known.update(r['tag_norm'] for r in rows)
        return envelope([i for i in issues if i['word'].casefold() not in known])
    return execute(check)


@router.get('/files/{file_id}/origin.xmp')
def origin_export(file_id: int,profile: Profile='production'):
    def export():
        row=repository(profile).detail(file_id)
        people=[p for p in row['people'] if p.get('country_of_origin_code')]
        if not people or row['people_truncated']: raise StudioUnavailable('A complete linked person-origin list is unavailable.')
        rdf='{http://www.w3.org/1999/02/22-rdf-syntax-ns#}'
        studio='{urn:fifty-one-fifty:person-origin:1.0:}'
        root=ET.Element('{adobe:ns:meta/}xmpmeta')
        description=ET.SubElement(ET.SubElement(root,rdf+'RDF'),rdf+'Description',{rdf+'about':''})
        bag=ET.SubElement(ET.SubElement(description,studio+'People'),rdf+'Bag')
        for p in people:
            entry=ET.SubElement(bag,rdf+'li',{rdf+'parseType':'Resource'})
            for key,col in [('PersonID','identity_id'),('Name','canonical_label'),('CountryOfOrigin','country_of_origin_code')]:
                ET.SubElement(entry,studio+key).text=str(p[col])
        return Response(ET.tostring(root,encoding='utf-8',xml_declaration=True),media_type='application/rdf+xml',
                        headers={**HEADERS,'Content-Disposition':f'attachment; filename="person-origin-{file_id}.xmp"'})
    return execute(export)


@router.get('/search/embedding')
def stored_embedding(file_id: FileID,mode: Literal['face','dino','crop','siglip'],profile: Profile='production'):
    return execute(lambda: envelope(search.embedding(repository(profile),mode,file_id).model_dump()))


@router.post('/search/query')
def query(body: search.Search, profile: Profile='production', q: str='',root: str='',folder: str='',person: str='',
          person_id: FileID | None=None,assignment: Literal['all','assigned','unassigned']='all',classification: Literal['all','sfw','nsfw','unclassified']='all',extension: str='',
          include: str='',exclude: str='',tag_mode: Literal['all','any']='all', sort: str='file_id',
          direction: Literal['asc','desc']='asc',offset: int=Query(0,ge=0,le=9_007_199_254_740_000),limit: int=Query(48,ge=1,le=60),
          same_name_as: FileID | None=None):
    def run():
        if body.attributes is not None or any(parent.attributes is not None for parent in body.parents):
            from library_manager.studio_people import checked_context
            from library_manager.studio_file_operations import FixtureOperationsUnavailable
            try:
                checked_context(profile)
            except FixtureOperationsUnavailable as exc:
                raise HTTPException(403, str(exc)) from exc
            for spec in [body.attributes, *(parent.attributes for parent in body.parents)]:
                if spec is not None and spec.target != 'gallery':
                    raise StudioUnavailable('Photo filters require a gallery attribute search.')
        repo=repository(profile)
        data=repo.browse(q=q,root=root,folder=folder,person=person,person_id=person_id,assignment=assignment,classification=classification,
                         extension=extension,include=terms(include),exclude=terms(exclude),tag_mode=tag_mode,
                         sort=sort,direction=direction,offset=offset,limit=limit,same_name_as=same_name_as,advanced=body,structured=body.attributes)
        if body.duplicates: search.duplicate_evidence(repo,data['items'])
        return envelope(data)
    return execute(run)


@router.get('/search/devices')
def devices():
    return envelope(inference.devices())


@router.get('/search/progress')
def progress():
    return envelope({'stage':inference.stage()})


@router.post('/search/release')
def release():
    return envelope(inference.release())


@router.post('/search/analyze')
async def analyze(request: Request,mode: Literal['face','dino','crop','siglip'],preferred: str=Query('cpu',max_length=80),
                  fallback: bool=False,warm: bool=False,face_index: int | None=Query(None,ge=0,lt=100),
                  description: str=Query('',max_length=1000), file_id: FileID | None=None, profile: Profile='production'):
    maximum=12*1024*1024
    data=bytearray()
    async for part in request.stream():
        if len(data)+len(part)>maximum: raise HTTPException(413,'Reference exceeds 12 MiB.')
        data.extend(part)
    def analyze_reference():
        raw=data
        if file_id is not None:
            repo=repository(profile)
            with filesystem_io_path(repo.resolve_path(repo.file(file_id))).open('rb') as stream: raw=stream.read(maximum+1)
            if len(raw)>maximum: raise StudioUnavailable('Reference exceeds 12 MiB.')
        if description and mode!='siglip': raise StudioUnavailable('Description search uses the SigLIP text model.')
        if bool(description)==bool(raw): raise StudioUnavailable('Choose one image or one description.')
        payload=dict(mode=mode,image=base64.b64encode(raw).decode('ascii'),text=description,face_index=face_index)
        result=inference.infer(payload,preferred,warm,fallback)
        if 'vector' in result:
            origin='text' if description else ('indexed_image' if file_id else 'external_image')
            policy=('SigLIP2 paired text encoder '+search.SREV+' · max_length 64' if description else
                    search.SPACES[mode].keys.get('preprocess_policy') or search.SPACES[mode].keys.get('preprocessing_identity') or 'Buffalo-L 640px detection and aligned recognition')
            result['packet']=search.Packet(contract=search.SPACES[mode].contract,source=origin,
                                          source_policy=policy,vector=result.pop('vector')).model_dump()
        return envelope(result)
    return await run_in_threadpool(execute,analyze_reference)

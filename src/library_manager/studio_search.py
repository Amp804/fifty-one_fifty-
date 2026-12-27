"""Read-only Studio field discovery, predicate compilation and compatible vector search."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from difflib import SequenceMatcher
import json
import math
import os
from pathlib import Path
from time import perf_counter
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from library_manager.asset_identity import inspect_asset_identity_schema
from library_manager.face_search.similarity import cosine_similarity, decode_float32_vector, normalize
from library_manager.studio import CONFIRMED, PEOPLE_FROM, PERSON, StudioUnavailable, literal_like
from library_manager.structured_attribute_search import Search as AttributeSearch
from library_manager.search_execution import BODY_CROP_REGION_TYPES


class Contract(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)


class Branch(Contract):
    root: str = Field(min_length=1, max_length=200)
    path: str = Field('', max_length=1000)
    recursive: bool = True
    exclude: bool = False


class Rule(Contract):
    field: str = Field(max_length=120)
    op: Literal['is','contains','min','max','missing','present'] = 'is'
    value: str = Field('', max_length=1000)
    group: Literal['all','any','exclude'] = 'all'
    alternatives: list[str] = Field(default_factory=list,max_length=20)


class Packet(Contract):
    contract: str = Field(max_length=600)
    vector: list[float] = Field(min_length=1, max_length=2048)
    source: Literal['stored','external_image','indexed_image','text']='stored'
    source_policy: str = Field('',max_length=300)


class Layer(Contract):
    attributes: AttributeSearch | None = None
    branches: list[Branch] = Field(default_factory=list,max_length=64)
    rules: list[Rule] = Field(default_factory=list,max_length=64)
    within: list[int] | None = Field(None,max_length=500)


class Parent(Layer):
    q: str=''
    person: str=''
    person_id: int | None=None
    root: str=''
    folder: str=''
    extension: str=''
    assignment: Literal['all','assigned','unassigned']='all'
    classification: Literal['all','sfw','nsfw','unclassified']='all'
    include: tuple[str,...]=()
    exclude: tuple[str,...]=()
    tag_mode: Literal['all','any']='all'
    same_name_as: int | None=None


class Search(Layer):
    parents: list[Parent] = Field(default_factory=list,max_length=32)
    mode: Literal['catalog','face','dino','crop','siglip'] = 'catalog'
    anchor: int | None = Field(None,gt=0,le=2**53-1)
    packet: Packet | None = None
    min_score: float | None = Field(None,ge=-1,le=1)
    result_limit: int = Field(48,ge=1,le=500)
    candidates: int = Field(500,ge=1,le=10000)
    duplicates: bool = False


# Each source contract describes one vector space. Rows from other revisions,
# targets, preprocessing policies and raw legacy SigLIP tables stay separate.
DINO='facebook/dinov3-vitl16-pretrain-lvd1689m'
DREV='ea8dc2863c51be0a264bab82070e3e8836b02d51'
SIG='google/siglip2-so400m-patch14-384'
SREV='e8e487298228002f3d8a82e0cd5c8ea9c567f57f'
DVERSION='dinov3_vitl16_lvd1689m_pooler_l2_bf16_ea8dc286_v1'
DINO_KEYS=dict(model_name=DINO,model_version=DVERSION,model_revision=DREV,pooling_policy='pooler_output',
               normalization_policy='explicit_l2_float32',inference_dtype='bfloat16',embedding_dim=1024,status='embedded')


@dataclass(frozen=True)
class Space:
    title: str
    table: str
    keys: dict
    join: str = ''
    file_id: str = 'e.file_id'

    @property
    def contract(self):
        return self.table+'|'+'|'.join(str(v) for v in self.keys.values())


SPACES={
    'face': Space('Same person · InsightFace', 'face_embeddings',dict(model='buffalo_l',embedding_dim=512,status='face_found')),
    'dino': Space('Similar whole photo · DINOv3','file_visual_embeddings',
                  dict(**DINO_KEYS,target_type='full_image',preprocess_policy='full_image_exif_upright_rgb_dinov3_imageprocessor_224_v1')),
    'crop': Space('Similar-looking face · DINOv3','region_embeddings',
                  dict(**DINO_KEYS,preprocess_policy='face_primary_primary_face_square_margin025_upright_v2_rgb_dinov3_imageprocessor_224_v1'),
                  ' JOIN image_regions ir ON ir.region_id=e.region_id','ir.file_id'),
    'siglip': Space('Describe a photo · SigLIP2','siglip2_current_embedding_receipts',
                    dict(model_identity=SIG,model_revision=SREV,preprocessing_identity='siglip2_whole_image_pil_exif_transpose_rgb_v1',
                         processor_config_identity='sha256:ac1cac67b74fbf6f5ab460e45b3cd27bc7b1d6211ae3db41a3b3180016dd065c',
                         output_encoding='float32_le_v1',normalization_policy='none_v1',embedding_dim=1152))
}

# Only known file-linked scalar fields become search expressions. Other tables
# are still listed as inventory, with an explicit adapter status.
TABLES=['files','file_captions','image_tags','asset_hashes','perceptual_hashes','face_embeddings','image_embeddings',
        'file_visual_embeddings','image_regions','person_instances','person_pose_results',
        'pose_derived_regions','pose_derived_labels','pose_derived_file_summaries','pose_derived_person_metrics',
        'person_label_assertions','file_container_roles','watermark_annotations','siglip2_current_embedding_receipts',
        'face_identity_matches','candidate_identity_evidence','file_identity_links','asset_family_members',
        'person_pose_file_runs','region_embeddings','asset_families','perceptual_duplicate_candidates']
RELATED={
    'region_embeddings': ('image_regions','region_id','image_regions link',
        'region_embeddings v JOIN image_regions rel ON rel.region_id=v.region_id WHERE rel.file_id=f.file_id'),
    'asset_families': ('asset_family_members','asset_family_id','asset family membership',
        'asset_families v JOIN asset_family_members rel ON rel.asset_family_id=v.asset_family_id WHERE rel.file_id=f.file_id'),
}
OMIT={'path','bbox_json','embedding','error','error_message','processor_config_json'}
def field_map(repo):
    result={}
    for table in TABLES:
        cols=repo.db.fetch_all(f'PRAGMA table_info("{table}")')
        names={c['name'] for c in cols}
        if table in RELATED:
            link,join_key,_,_=RELATED[table]
            if join_key not in names or not {join_key,'file_id'}<=repo.columns(link):continue
        elif table=='perceptual_duplicate_candidates':
            if not {'file_id_a','file_id_b'}<=names:continue
        elif 'file_id' not in names: continue
        for col in cols:
            name=col['name']
            if (name in OMIT or name.endswith('_json') or not name.isidentifier() or
                'BLOB' in col['type'].upper() or (table!='files' and name=='file_id')): continue
            key=name if table=='files' else table+'.'+name
            numeric=any(t in col['type'].upper() for t in ['INT','REAL','FLOAT','DOUBLE','NUMERIC'])
            date=name.endswith('_at') or name in ('first_seen','last_seen','last_changed')
            result[key]=(table,name,'number' if numeric else ('date' if date else 'text'))
    return result


def source(repo,mode):
    sp=SPACES[mode]
    required={'embedding',*sp.keys,('region_id' if sp.join else 'file_id')}
    if not required<=repo.columns(sp.table) or (sp.join and not {'region_id','file_id'}<=repo.columns('image_regions')):
        raise StudioUnavailable(sp.title+' storage is unavailable in this catalog.')
    checks=['e.'+key+'=?' for key in sp.keys]
    if sp.join: checks.append("ir.region_type='face_primary' AND ir.region_index=0")
    return sp, f'{sp.table} e'+sp.join, checks, list(sp.keys.values())


def inventory(repo):
    modes={}
    sample=[r['file_id'] for r in repo.db.fetch_all('SELECT file_id FROM files ORDER BY file_id LIMIT 64')]
    for mode in SPACES:
        covered=0
        try:
            sp,joins,where,args=source(repo,mode)
            row=repo.db.fetch_one(f'SELECT 1 FROM {joins} WHERE {" AND ".join(where)} LIMIT 1',args)
            status='Compatible rows present' if row else 'No compatible rows'
            if row and sample:
                measured=region_lookup(repo) if sp.join else joins
                # Correlate each sampled ID before evaluating model metadata.
                probe=f'SELECT 1 FROM {measured} WHERE {sp.file_id}=f.file_id AND {" AND ".join(where)}'
                covered=repo.db.fetch_one(f'SELECT COUNT(*) n FROM files f WHERE f.file_id IN ({",".join("?" for _ in sample)}) AND EXISTS ({probe})',[*sample,*args])['n']
        except StudioUnavailable as exc: status=str(exc)
        modes[mode]={'status':status,'title':SPACES[mode].title,'contract':SPACES[mode].contract,
                     'sample_covered':covered,'sample_files':len(sample)}
    fields={key:spec[2] for key,spec in field_map(repo).items()}
    fields.update(uuid='text',person='text',tag='text')
    if 'country_of_origin_code' in repo.columns('identities'): fields['country']='text'
    return dict(fields=fields,modes=modes,region_types=BODY_CROP_REGION_TYPES,uuid_ready=inspect_asset_identity_schema(repo.db).get('lookup_ready', False),tables=[r['name'] for r in repo.db.fetch_all(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")])


def clean_path(path):
    path=path.replace('\\','/').strip('/')
    if ':' in path or any(part in ('.','..') for part in path.split('/')):
        raise StudioUnavailable('Use a folder relative to its logical root.')
    return path


def folder_children(repo,root,path,offset):
    prefix=clean_path(path)
    prefix=prefix+'/' if prefix else ''
    rel="REPLACE(relative_path,char(92),'/')"
    tail=f'substr({rel},?)'
    return repo.db.fetch_all(f"""SELECT child,COUNT(*) n FROM (SELECT substr(tail,1,instr(tail,'/')-1) child
        FROM (SELECT {tail} tail FROM files WHERE root_name=? AND {rel} LIKE ? ESCAPE '!'))
        WHERE child<>'' GROUP BY child ORDER BY child COLLATE NOCASE,child LIMIT 101 OFFSET ?""",
        [len(prefix)+1,repo.resolver.resolve(root).database_root_name,literal_like(prefix)+'%',offset])


def predicate(repo,fields,rule):
    key,op,value=rule.field,rule.op,rule.value.strip()
    if rule.alternatives:
        if key not in ('tag','person') or op!='is': raise StudioUnavailable('Aliases apply to exact tags and people.')
        parts=[predicate(repo,fields,rule.model_copy(update={'value':v,'alternatives':[]}))
               for v in dict.fromkeys([value,*rule.alternatives])]
        return '('+' OR '.join(p for p,_ in parts)+')',[v for _,args in parts for v in args]
    if key=='uuid':
        if not inspect_asset_identity_schema(repo.db).get('lookup_ready', False): raise StudioUnavailable('Verified UUID lookup unavailable.')
        expr='a.asset_id'; sub='asset_identities a WHERE a.file_id=f.file_id'
        kind='text'
    elif key in ('person','country'):
        if not repo.capabilities()['people']: raise StudioUnavailable('Person assignments unavailable.')
        sub=f'{PEOPLE_FROM} WHERE l.file_id=f.file_id AND {PERSON} AND {CONFIRMED}'
        if key=='person' and op in ('is','contains'):
            clause,args=repo._person_filter(value,None,repo.capabilities())
            if op=='is':
                clause='i.canonical_label=? COLLATE NOCASE'
                args=[value]
                if repo.capabilities()['aliases']:
                    clause+=' OR EXISTS(SELECT 1 FROM identity_aliases a WHERE a.identity_id=i.identity_id AND a.alias_text=? COLLATE NOCASE)'
                    args.append(value)
            return f'EXISTS(SELECT 1 FROM {sub} AND ({clause}))',args
        if key=='country' and 'country_of_origin_code' not in repo.columns('identities'): raise StudioUnavailable('Person country of origin is unavailable.')
        expr='i.country_of_origin_code' if key=='country' else 'i.canonical_label';kind='text'
    else:
        if key=='tag': key='image_tags.tag_norm'
        if key not in fields: raise StudioUnavailable('Unavailable field: '+key)
        table,col,kind=fields[key]
        sub='' if table=='files' else f'{table} v WHERE v.file_id=f.file_id'
        if table in RELATED: sub=RELATED[table][-1]
        if table=='perceptual_duplicate_candidates':
            sub='perceptual_duplicate_candidates v WHERE (v.file_id_a=f.file_id OR v.file_id_b=f.file_id)'
        expr=('v.' if sub else 'f.')+'"'+col+'"'
    args=[]
    if op in ('missing','present'): test=expr+' IS NOT NULL'
    else:
        if not value: raise StudioUnavailable('Enter a value for '+key)
        if op in ('min','max') and kind not in ('date','number'): raise StudioUnavailable('Ranges need a date or numeric field.')
        if op=='contains' and kind=='number': raise StudioUnavailable('Text matching needs a text field.')
        if kind=='number':
            try: number=int(value) if value.lstrip('-').isdigit() else float(value)
            except ValueError: raise StudioUnavailable('Invalid number for '+key)
            if abs(number)>2**63-1 or not math.isfinite(number): raise StudioUnavailable('Number out of range.')
            args=[number]
        else: args=[value]
        if op=='contains': test=expr+" LIKE ? ESCAPE '!'";args=['%'+literal_like(value)+'%']
        elif kind=='date' and op in ('min','max'):
            try: datetime.fromisoformat(value)
            except ValueError: raise StudioUnavailable('Use an ISO date or timestamp.')
            test='julianday('+expr+')'+(' >= ' if op=='min' else ' <= ')+'julianday(?)'
        else: test=expr+{'is':' = ? COLLATE NOCASE','min':' >= ?','max':' <= ?'}[op]
    if sub: test=f'EXISTS(SELECT 1 FROM {sub} AND {test})'
    return ('NOT ('+test+')' if op=='missing' else test),args


def extend_filters(repo,where,args,query):
    for parent in getattr(query,'parents',[]):
        values=parent.model_dump(exclude={'rules','within','branches','attributes'})
        values['structured']=parent.attributes
        sub,params=repo.browse(**values,advanced=parent,where_only=True)
        where.extend(sub);args.extend(params)
    for exc in (False,True):
        group=[]
        for b in query.branches:
            if b.exclude!=exc: continue
            path=clean_path(b.path)
            prefix=path+'/' if path else ''
            rel="REPLACE(f.relative_path,char(92),'/')"
            test='f.root_name=?'
            args.append(repo.resolver.resolve(b.root).database_root_name)
            if prefix:
                test+=f" AND {rel} LIKE ? ESCAPE '!'";args.append(literal_like(prefix)+'%')
            if not b.recursive:
                test+=f" AND instr(substr({rel},?),'/')=0";args.append(len(prefix)+1)
            group.append('('+test+')')
        if group: where.append(('NOT ' if exc else '')+'('+' OR '.join(group)+')')
    fields=field_map(repo) if query.rules else {}
    for group in ('all','any','exclude'):
        clauses=[]
        for rule in query.rules:
            if rule.group==group:
                test,values=predicate(repo,fields,rule)
                clauses.append(test);args.extend(values)
        if clauses: where.append(('NOT ' if group=='exclude' else '')+'('+(' AND ' if group=='all' else ' OR ').join(clauses)+')')
    if query.within is not None:
        where.append('f.file_id IN ('+','.join('?' for _ in query.within)+')' if query.within else '0')
        args.extend(query.within)


def embedding(repo,mode,fid):
    sp,joins,where,args=source(repo,mode)
    if sp.join:
        joins=region_lookup(repo)
    rows=repo.db.fetch_all(f'SELECT e.embedding FROM {joins} WHERE {sp.file_id}=? AND {" AND ".join(where)} LIMIT 2',[fid,*args])
    if not rows:
        detail=repo.db.fetch_one('SELECT face_status FROM files WHERE file_id=?',[fid]) if 'face_status' in repo.columns('files') else {}
        if mode in ('crop','face') and (detail or {}).get('face_status')=='no_face': raise StudioUnavailable('No face detected.')
        other=repo.db.fetch_one(f'SELECT 1 FROM {joins} WHERE {sp.file_id}=? AND e.embedding IS NOT NULL LIMIT 1',[fid])
        if other: raise StudioUnavailable('Incompatible stored embedding: model, target, dimensions or preprocessing differs.')
        raise StudioUnavailable('Analysis pending or unavailable: no stored embedding for this reference.')
    if len(rows)!=1: raise StudioUnavailable('Reference has multiple stored vectors and needs a region selection.')
    vec=decode_float32_vector(rows[0]['embedding'],sp.keys['embedding_dim'])
    return Packet(contract=sp.contract,vector=list(vec))


def rank(repo,where,args,query,offset,limit):
    start=perf_counter()
    sp,joins,checks,values=source(repo,query.mode)
    packet=query.packet or (embedding(repo,query.mode,query.anchor) if query.anchor else None)
    if not packet or packet.contract!=sp.contract or len(packet.vector)!=sp.keys['embedding_dim']:
        raise StudioUnavailable('Choose a reference with a compatible model, target, revision and preprocessing policy.')
    if packet.source=='text' and query.mode!='siglip': raise StudioUnavailable('Text references require the paired SigLIP image space.')
    anchor=normalize(packet.vector)
    if query.anchor:
        where.append('f.file_id<>?');args.append(query.anchor)
    if sp.join:
        joins=region_lookup(repo)
    rows=repo.db.fetch_all(f"""SELECT f.file_id,e.embedding FROM {joins} JOIN files f ON f.file_id={sp.file_id}
        WHERE {" AND ".join([*checks,*where])} AND e.embedding IS NOT NULL
        ORDER BY {sp.file_id} LIMIT ?""",[*values,*args,query.candidates+1])
    sampled=len(rows)>query.candidates
    scores={};invalid=below=0
    for row in rows[:query.candidates]:
        try:
            v=normalize(decode_float32_vector(row['embedding'],len(anchor)))
            score=cosine_similarity(anchor,v)
            if not math.isfinite(score): raise ValueError()
        except ValueError: invalid+=1;continue
        if query.min_score is not None and score<query.min_score: below+=1;continue
        scores[row['file_id']]=max(score,scores.get(row['file_id'],-math.inf))
    ranked=sorted(scores,key=lambda fid:(-scores[fid],fid))[:query.result_limit]
    ids=ranked[offset:offset+limit]
    found={}
    for start_id in range(0,len(ids),48):
        found.update({r['file_id']:r for r in repo.browse(member_ids=tuple(ids[start_id:start_id+48]))['items']})
    items=[dict(found[fid],score=scores[fid],score_model=sp.keys.get('model_name') or sp.keys.get('model') or SIG)
           for fid in ids if fid in found]
    return dict(items=items,has_more=offset+limit<len(ranked),ranked_ids=ranked,coverage='bounded sample' if sampled else 'full eligible scope',
                scanned=min(len(rows),query.candidates),invalid=invalid,below=below,metric='cosine',catalog_ms=round((perf_counter()-start)*1000))


def region_lookup(repo):
    # Walk the file's regions before touching BLOBs. The model/status index
    # otherwise makes a single anchor lookup scan the entire model cohort.
    for idx in repo.db.fetch_all('PRAGMA index_list(region_embeddings)'):
        name=idx['name'].replace('"','""')
        cols=repo.db.fetch_all(f'PRAGMA index_info("{name}")')
        if cols and cols[0]['name']=='region_id' and not idx['partial']:
            return f'image_regions ir CROSS JOIN region_embeddings e INDEXED BY "{name}" ON e.region_id=ir.region_id'
    return 'image_regions ir CROSS JOIN region_embeddings e ON e.region_id=ir.region_id'


def vocabulary():
    dictionary=os.getenv('STUDIO_TAG_DICTIONARY')
    if not dictionary: return []
    path=Path(dictionary)
    if path.stat().st_size>4_000_000: raise StudioUnavailable('Configured vocabulary exceeds 4 MB.')
    content=path.read_text(encoding='utf-8-sig')
    values=json.loads(content) if path.suffix.lower()=='.json' else content.splitlines()
    if not isinstance(values,list): raise StudioUnavailable('Use a JSON list or one dictionary term per line.')
    return [v.strip() for v in values if isinstance(v,str) and 0<len(v.strip())<=120]


def suggestions(repo,field,term):
    if field=='tag': sources=[('image_tags','tag_norm','file_id')]
    elif field=='person': sources=[('identities','canonical_label','identity_id'),('identity_aliases','alias_text','identity_id')]
    else: return []
    found={}
    if field=='tag':
        found.update({v:0 for v in vocabulary() if v[:1].casefold()==term[:1].casefold()})
    original=0
    for table,col,ident in sources:
        if not {col,ident}<=repo.columns(table): continue
        condition=f"WHERE {col} IS NOT NULL"
        if table=='identities': condition+=" AND LOWER(identity_type)='person'"
        if table=='identity_aliases': condition+=" AND identity_id IN (SELECT identity_id FROM identities WHERE LOWER(identity_type)='person')"
        exact=repo.db.fetch_one(f'SELECT COUNT(DISTINCT {ident}) n FROM {table} {condition} AND {col}=?',[term])
        original+=exact['n']
        for pattern in (literal_like(term)+'%',literal_like(term[:1])+'%'):
            rows=repo.db.fetch_all(f"SELECT {col} value,COUNT(DISTINCT {ident}) n FROM {table} {condition} AND {col} LIKE ? ESCAPE '!' GROUP BY {col} ORDER BY {col} LIMIT 128",[pattern])
            for row in rows: found[row['value']]=row['n']
    ordered=sorted(found,key=lambda v:(v.casefold()!=term.casefold(),not v.casefold().startswith(term.casefold()),-SequenceMatcher(None,v.casefold(),term.casefold()).ratio(),v))
    return [dict(value=v,count=found[v],original_count=original) for v in ordered[:12]]



def duplicate_evidence(repo,items):
    if not items: return
    ids=[r['file_id'] for r in items]
    by_id={r['file_id']:r for r in items}
    marks=','.join('?' for _ in ids)
    if {'file_id','hash_algorithm','content_hash'}<=repo.columns('asset_hashes'):
        valid=" AND status='ok'" if 'status' in repo.columns('asset_hashes') else ''
        for r in repo.db.fetch_all(f"SELECT file_id,content_hash FROM asset_hashes WHERE file_id IN ({marks}) AND lower(hash_algorithm)='sha256' AND length(content_hash)=64"+valid,ids):
            by_id[r['file_id']]['exact_hash']=r['content_hash'].lower()
    if {'file_id_a','file_id_b','relationship_tier'}<=repo.columns('perceptual_duplicate_candidates'):
        pairs=repo.db.fetch_all(f"""SELECT file_id_a,file_id_b,relationship_tier FROM perceptual_duplicate_candidates
            WHERE file_id_a IN ({marks}) AND file_id_b IN ({marks}) ORDER BY file_id_a,file_id_b LIMIT 2000""",ids+ids)
        for r in pairs:
            by_id[r['file_id_a']].setdefault('variant_candidates',[]).append([r['file_id_b'],r['relationship_tier']])

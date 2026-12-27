"""Bounded, read-only queries and local media for the FiftyOne studio panel.

This module owns no catalog or decisions. All IDs and evidence come from SQLite;
physical locations are resolved anew through the canonical root resolver.
"""
from __future__ import annotations

from collections import OrderedDict, defaultdict
from io import BytesIO
from pathlib import Path, PureWindowsPath
import json
import os
import stat
from threading import RLock, BoundedSemaphore
from typing import Any

from PIL import Image, ImageOps

from library_manager.asset_identity import read_asset_identities
from library_manager.config import AppConfig
from library_manager.db.readonly import ReadOnlySQLite, QueryTimeoutError
from library_manager.file_location import filesystem_io_path, _resolve_io_path
from library_manager.root_resolution import LibraryRootResolver, ResolvedLibraryRoot
from library_manager.search_execution import SearchExecutionOptions, _append_tag_filters


class StudioUnavailable(ValueError):
    pass


# Only an explicit manual link to a person is called an assignment. Folder links,
# face instances and model proposals are deliberately not included here.
PERSON = "LOWER(TRIM(i.identity_type)) = 'person'"
CONFIRMED = "LOWER(TRIM(l.source)) = 'manual' AND LOWER(TRIM(l.link_type)) = 'manual_confirmed'"
PEOPLE_FROM = "file_identity_links l JOIN identities i ON i.identity_id=l.identity_id"


def literal_like(value: str) -> str:
    return value.replace("!", "!!").replace("%", "!%").replace("_", "!_")


class StudioRepository:
    def __init__(self, db: ReadOnlySQLite, config: AppConfig):
        self.db, self.config = db, config
        self.resolver = LibraryRootResolver(db, config)
        self._columns: dict[str, set[str]] = {}

    def columns(self, table: str) -> set[str]:
        if table not in self._columns:
            # Table names are internal constants, never request input.
            self._columns[table] = {r['name'] for r in self.db.fetch_all(f'PRAGMA table_info("{table}")')}
        return self._columns[table]

    def capabilities(self) -> dict[str, Any]:
        files = self.columns('files')
        tags = {'file_id', 'tag', 'tag_norm', 'source'} <= self.columns('image_tags')
        people = ({'identity_id', 'identity_type', 'canonical_label'} <= self.columns('identities')
                  and {'file_id', 'identity_id', 'link_type', 'source'} <= self.columns('file_identity_links'))
        aliases = people and {'identity_id', 'alias_text'} <= self.columns('identity_aliases')
        return dict(tags=tags, people=people, aliases=aliases, image_classification={'file_id','classification'} <= self.columns('studio_image_classifications'), people_preferences={'person_favorite', 'person_pinned'} <= self.columns('identities'), date_added='first_seen' in files,
                    sex=False, race=False, caption=False, editing=False, suggestions=False,
                    sorts=['file_id', 'filename'] + (['tags'] if tags else []) +
                          (['person'] if people else []) + (['date_added'] if 'first_seen' in files else []))

    def roots(self) -> list[dict[str, Any]]:
        result = []
        for root in self.config.library_roots:
            item = self.resolver.inspect_configured(root)
            result.append(dict(root_id=item.logical_root_id, name=item.display_name,
                               available=item.database_mapping_proven, warnings=list(item.warnings)))
        return result

    def browse(self, *, q: str = '', root: str = '', folder: str = '', extension: str = '',
               person: str = '', person_id: int | None = None, assignment: str = 'all', classification: str = 'all',
               include: tuple[str, ...] = (), exclude: tuple[str, ...] = (), tag_mode: str = 'all',
               sort: str = 'file_id', direction: str = 'asc', offset: int = 0, limit: int = 48,
               member_ids: tuple[int, ...] = (), same_name_as: int | None = None, advanced=None, where_only=False, structured=None):
        if not 1 <= limit <= 60 or not 0 <= offset <= 9_007_199_254_740_000:
            raise StudioUnavailable('Browse windows are limited to 60 files and a safely representable offset.')
        if tag_mode not in {'all', 'any'} or assignment not in {'all', 'assigned', 'unassigned'} or direction not in {'asc', 'desc'}:
            raise StudioUnavailable('Unsupported filter mode.')
        if classification not in {'all','sfw','nsfw','unclassified'}: raise StudioUnavailable('Unsupported image classification.')
        if len(include) > 20 or len(exclude) > 20:
            raise StudioUnavailable('Use at most 20 tags per field.')
        caps = self.capabilities()
        if not {'file_id', 'filename', 'relative_path', 'root_name'} <= self.columns('files'):
            raise StudioUnavailable('This catalog has no supported file browsing contract.')
        if sort not in caps['sorts']:
            raise StudioUnavailable('The selected sort is unavailable in this catalog.')
        if (include or exclude) and not caps['tags']:
            raise StudioUnavailable('Stored tag filtering is unavailable in this catalog.')
        if (person or person_id is not None or assignment != 'all') and not caps['people']:
            raise StudioUnavailable('Person assignment filtering is unavailable in this catalog.')
        where, args = ['1=1'], []
        if structured is not None:
            from library_manager.structured_attribute_search import gallery_predicate
            clause, parameters = gallery_predicate(self.db, structured)
            where.append(clause)
            args.extend(parameters)
        if classification != 'all':
            if not caps['image_classification']: raise StudioUnavailable('Image classification is unavailable in this catalog.')
            if classification == 'unclassified':
                where.append("NOT EXISTS (SELECT 1 FROM studio_image_classifications c WHERE c.file_id=f.file_id AND c.classification IN ('sfw','nsfw'))")
            else:
                where.append('f.file_id IN (SELECT c.file_id FROM studio_image_classifications c WHERE c.classification=?)')
                args.append(classification)
        if member_ids:
            if len(member_ids) > 48:
                raise StudioUnavailable('Request up to 48 draft members per page.')
            where.append('f.file_id IN (' + ','.join('?' for _ in member_ids) + ')')
            args.extend(member_ids)
        if same_name_as is not None:
            anchor = self.file(same_name_as)
            where.append('f.filename = ? COLLATE NOCASE AND f.file_id <> ?')
            args.extend([anchor['filename'], same_name_as])
        if q:
            where.append("f.filename LIKE ? ESCAPE '!' COLLATE NOCASE")
            args.append('%' + literal_like(q) + '%')
        if root:
            where.append('f.root_name=?')
            args.append(self.resolver.resolve(root).database_root_name)
        if folder:
            if not root:
                raise StudioUnavailable('Choose a logical root before filtering a folder.')
            normalized = folder.replace('\\', '/').strip('/')
            if PureWindowsPath(folder).drive or '..' in normalized.split('/'):
                raise StudioUnavailable('Use a root-relative folder without parent traversal.')
            where.append("(REPLACE(f.relative_path, char(92), '/') = ? OR REPLACE(f.relative_path, char(92), '/') LIKE ? ESCAPE '!')")
            args.extend([normalized, literal_like(normalized) + '/%'])
        if extension:
            if 'extension' not in self.columns('files'):
                raise StudioUnavailable('File type filtering is unavailable.')
            # A suffix keeps TRIM (allowed by the read-only authorizer) from
            # stripping trailing dots. Only leading dots are interchangeable.
            where.append("LOWER(TRIM(f.extension || '/', '.'))=?")
            args.append(extension.lower().lstrip('.') + '/')
        opts = SearchExecutionOptions(search_id='global_image_similarity_search',
            include_all_tags=include if tag_mode == 'all' else (),
            include_any_tags=include if tag_mode == 'any' else (), exclude_tags=exclude)
        _append_tag_filters(where, args, opts, 'f')
        base = f'SELECT l.file_id FROM {PEOPLE_FROM} WHERE {PERSON} AND {CONFIRMED}'
        if assignment != 'all':
            if assignment == 'unassigned':
                where.append(f'NOT EXISTS ({base} AND l.file_id=f.file_id)')
            else:
                where.append(f'f.file_id IN ({base})')
        # Multiple IDs with the same alias remain independent records; no merge,
        # arbitrary winner, or single-person assumption is made.
        if person or person_id is not None:
            clause, values = self._person_filter(person, person_id, caps)
            where.append(f'f.file_id IN ({base} AND ({clause}))')
            args.extend(values)
        if advanced is not None:
            from library_manager.studio_search import extend_filters, rank
            extend_filters(self, where, args, advanced)
            if where_only:
                return where, args
            if advanced.mode != 'catalog':
                return rank(self, where, args, advanced, offset, limit)
        sorts = {'file_id': 'f.file_id', 'filename': 'f.filename COLLATE NOCASE',
                 'date_added': 'f.first_seen',
                 'tags': '(SELECT MIN(LOWER(COALESCE(t.tag_norm,t.tag))) FROM image_tags t WHERE t.file_id=f.file_id)',
                 'person': f'(SELECT MIN(i.canonical_label) FROM {PEOPLE_FROM} WHERE l.file_id=f.file_id AND {PERSON} AND {CONFIRMED})'}
        order = 'DESC' if direction == 'desc' else 'ASC'
        optional = [c for c in ('extension', 'width', 'height', 'size_bytes', 'first_seen', 'face_count') if c in self.columns('files')]
        fields = ','.join('f.' + c for c in ['file_id', 'filename', 'relative_path', 'root_name', *optional])
        rows = self.db.fetch_all(f'SELECT {fields} FROM files f WHERE {" AND ".join(where)} ORDER BY {sorts[sort]} {order}, f.file_id {order} LIMIT ? OFFSET ?', [*args, limit+1, offset])
        more = len(rows) > limit
        rows = rows[:limit]
        self.enrich(rows, caps)
        return dict(items=rows, has_more=more, offset=offset, limit=limit, read_only=True,
                    database_written=False, assignment_semantics='manual/manual_confirmed links to person profiles',
                    alias_matches=self.person_matches(person, caps) if person and person_id is None else [])

    def _person_filter(self, query: str, person_id: int | None, caps: dict) -> tuple[str, list]:
        if person_id is not None and not query:
            return 'i.identity_id=?', [person_id]
        pattern = '%' + literal_like(query) + '%'
        clause = "COALESCE(i.canonical_label, '') LIKE ? ESCAPE '!' COLLATE NOCASE"
        values = [pattern]
        if caps['aliases']:
            clause += " OR EXISTS (SELECT 1 FROM identity_aliases a WHERE a.identity_id=i.identity_id AND a.alias_text LIKE ? ESCAPE '!' COLLATE NOCASE)"
            values.append(pattern)
        if person_id is not None:
            clause = f'({clause}) AND i.identity_id=?'
            values.append(person_id)
        return clause, values

    def person_matches(self, query: str, caps: dict) -> list[dict]:
        clause, values = self._person_filter(query, None, caps)
        return self.db.fetch_all(f'SELECT i.identity_id, i.canonical_label FROM identities i WHERE {PERSON} AND ({clause}) ORDER BY i.identity_id LIMIT 21', values)

    def people(self, q: str = '', offset: int = 0, limit: int = 48, *, name: str = '', alias: str = '', favorite: bool = False, pinned: bool = False, min_photos: int | None = None, max_photos: int | None = None, image_class: str = 'all', structured=None) -> dict:
        if not 1 <= limit <= 60 or not 0 <= offset <= 9_007_199_254_740_000:
            raise StudioUnavailable('People windows are limited to 60 profiles and a safely representable offset.')
        caps = self.capabilities()
        if not caps['people']:
            raise StudioUnavailable('Person profiles are unavailable in this catalog.')
        clause, args = self._person_filter(q, None, caps)
        conditions = [PERSON, f'({clause})']
        if structured is not None:
            from library_manager.structured_attribute_search import compile_person, image_classes
            if structured.person is not None:
                sql, parameters = compile_person(self.db, structured.person)
                conditions.append(sql); args.extend(parameters)
            if structured.classifications:
                sql, parameters = image_classes('f', structured.classifications)
                conditions.append(f'EXISTS (SELECT 1 FROM file_identity_links l JOIN files f ON f.file_id=l.file_id WHERE l.identity_id=i.identity_id AND {CONFIRMED} AND {sql})')
                args.extend(parameters)
        if name:
            conditions.append("COALESCE(i.canonical_label, '') LIKE ? ESCAPE '!' COLLATE NOCASE")
            args.append('%' + literal_like(name) + '%')
        if alias:
            if not caps['aliases']: raise StudioUnavailable('Person aliases are unavailable in this catalog.')
            conditions.append("EXISTS (SELECT 1 FROM identity_aliases a WHERE a.identity_id=i.identity_id AND a.alias_text LIKE ? ESCAPE '!' COLLATE NOCASE)")
            args.append('%' + literal_like(alias) + '%')
        if favorite or pinned:
            if not caps['people_preferences']: raise StudioUnavailable('Favorite and pinned profiles are unavailable in this catalog.')
            if favorite: conditions.append('i.person_favorite=1')
            if pinned: conditions.append('i.person_pinned=1')
        if image_class not in {'all','sfw','nsfw','unclassified'}: raise StudioUnavailable('Unsupported image classification.')
        if image_class != 'all':
            if not caps['image_classification']: raise StudioUnavailable('Image classification is unavailable in this catalog.')
            condition = ("NOT EXISTS (SELECT 1 FROM studio_image_classifications c WHERE c.file_id=l.file_id AND c.classification IN ('sfw','nsfw'))"
                         if image_class == 'unclassified' else
                         'EXISTS (SELECT 1 FROM studio_image_classifications c WHERE c.file_id=l.file_id AND c.classification=?)')
            conditions.append(f'EXISTS (SELECT 1 FROM file_identity_links l JOIN files f ON f.file_id=l.file_id WHERE l.identity_id=i.identity_id AND {CONFIRMED} AND {condition})')
            if image_class != 'unclassified': args.append(image_class)
        if min_photos is not None and max_photos is not None and min_photos > max_photos:
            raise StudioUnavailable('Minimum photo count cannot exceed maximum.')
        count_sql = f"(SELECT COUNT(DISTINCT l.file_id) FROM file_identity_links l JOIN files f ON f.file_id=l.file_id WHERE l.identity_id=i.identity_id AND {CONFIRMED})"
        if min_photos is not None: conditions.append(count_sql+' >= ?'); args.append(min_photos)
        if max_photos is not None: conditions.append(count_sql+' <= ?'); args.append(max_photos)
        uuid_field = ', i.person_uuid' if 'person_uuid' in self.columns('identities') else ''
        preference_fields = ', i.person_favorite, i.person_pinned' if caps['people_preferences'] else ''
        rows = self.db.fetch_all(f'''SELECT i.identity_id, i.canonical_label{uuid_field}{preference_fields} FROM identities i
            WHERE {' AND '.join(conditions)} ORDER BY i.canonical_label COLLATE NOCASE, i.identity_id LIMIT ? OFFSET ?''', [*args, limit+1, offset])
        more, rows = len(rows) > limit, rows[:limit]
        ids = [r['identity_id'] for r in rows]
        aliases = self._page_metadata(ids, 'SELECT alias_text FROM identity_aliases WHERE identity_id=? ORDER BY alias_text LIMIT 51') if caps['aliases'] else {}
        summaries = self._page_metadata(ids, f"""SELECT COUNT(DISTINCT l.file_id) AS photo_count,
            MIN(l.file_id) AS representative_file_id FROM {PEOPLE_FROM}
            JOIN files f ON f.file_id=l.file_id WHERE i.identity_id=? AND {PERSON} AND {CONFIRMED}""")
        portraits = {}
        if ('face_count' in self.columns('files') and {'file_id','status','bbox_json'} <= self.columns('face_embeddings')):
            portraits = self._page_metadata(ids, f"""SELECT MIN(f.file_id) AS file_id
                FROM {PEOPLE_FROM} JOIN identities person ON person.identity_id=i.identity_id
                JOIN files f ON f.file_id=l.file_id WHERE person.identity_id=? AND {PERSON} AND {CONFIRMED}
                AND f.face_count=1 AND EXISTS (SELECT 1 FROM face_embeddings e WHERE e.file_id=f.file_id
                    AND e.status='face_found' AND e.bbox_json IS NOT NULL)
                AND NOT EXISTS (SELECT 1 FROM {PEOPLE_FROM} WHERE l.file_id=f.file_id
                    AND {PERSON} AND {CONFIRMED} AND i.identity_id<>person.identity_id)""")
        for row in rows:
            pid = row['identity_id']
            row['aliases_truncated'] = len(aliases.get(pid, [])) > 50
            row['aliases'] = aliases.get(pid, [])[:50]
            row.update(summaries.get(pid, [{}])[0])
            portrait = portraits.get(pid, [{}])[0].get('file_id')
            row['use_face_crop'] = portrait is not None
            if portrait is not None: row['representative_file_id'] = portrait
            row['representative_kind'] = ('single-person image with stored face box' if portrait is not None else 'representative confirmed image')
        return dict(items=rows, has_more=more, offset=offset, limit=limit)

    def _page_metadata(self, ids: list[int], sql: str) -> dict[int, list[dict]]:
        """Fetch limited per-file metadata in a bounded number of SQL reads.

        Each subquery retains the original ordering and limit, including a
        lookahead where the caller needs to signal truncation. A compound
        SELECT avoids one connection per photo without scanning metadata for
        other files or relying on unbounded aggregation.
        """
        grouped: dict[int, list[dict]] = defaultdict(list)
        # Normal gallery pages have at most 60 rows. Chunk internal callers as
        # well to stay comfortably within SQLite's compound SELECT limit.
        unique_ids = list(dict.fromkeys(ids))
        for start in range(0, len(unique_ids), 60):
            batch = unique_ids[start:start + 60]
            branch = f'SELECT ? AS _studio_file_id, item.* FROM ({sql}) AS item'
            params = [value for fid in batch for value in (fid, fid)]
            records = self.db.fetch_all(' UNION ALL '.join([branch] * len(batch)), params)
            for record in records:
                grouped[record.pop('_studio_file_id')].append(record)
        return grouped

    def enrich(self, rows: list[dict], caps: dict) -> None:
        if not rows:
            return
        ids = [r['file_id'] for r in rows]
        uuids = read_asset_identities(self.db, ids, lookup_only=True)
        tags = self._page_metadata(ids, 'SELECT tag, tag_norm, source FROM image_tags WHERE file_id=? ORDER BY tag_norm LIMIT 51') if caps['tags'] else {}
        people = self._page_metadata(ids, f"""SELECT DISTINCT i.identity_id, i.canonical_label
            FROM {PEOPLE_FROM} WHERE l.file_id=? AND {PERSON} AND {CONFIRMED}
            ORDER BY i.identity_id LIMIT 21""") if caps['people'] else {}
        aliases = self._page_metadata(ids, f"""SELECT DISTINCT i.identity_id, a.alias_text
            FROM {PEOPLE_FROM} JOIN identity_aliases a ON a.identity_id=i.identity_id
            WHERE l.file_id=? AND {PERSON} AND {CONFIRMED}
            ORDER BY i.identity_id, a.alias_text LIMIT 51""") if caps['aliases'] else {}
        embeddings: dict[int, list[dict]] = defaultdict(list)
        for table, model in [('face_embeddings', 'model'), ('image_embeddings', 'model'), ('file_visual_embeddings', 'model_name')]:
            columns = self.columns(table)
            fields = [c for c in (model, 'model_version', 'embedding_dim', 'status', 'preprocess_policy') if c in columns]
            if {'file_id', model} <= columns:
                records = self._page_metadata(ids, f'SELECT {",".join(fields)} FROM {table} WHERE file_id=? LIMIT 6')
                for fid, items in records.items():
                    embeddings[fid].extend(dict(kind=table, **item) for item in items)

        # Resolve configured root mappings once for this page, using the same
        # resolver and its existing SQLite evidence. Each file still receives
        # fresh filesystem checks, including every ancestor and the target.
        mappings = None
        for row in rows:
            fid = row['file_id']
            row['asset_id'] = uuids.get(fid)
            row['tags_truncated'] = len(tags.get(fid, [])) > 50
            row['tags'] = tags.get(fid, [])[:50]
            row['people_truncated'] = len(people.get(fid, [])) > 20
            row['people'] = people.get(fid, [])[:20]
            row['aliases_truncated'] = len(aliases.get(fid, [])) > 50
            row['aliases'] = aliases.get(fid, [])[:50]
            row['primary_alias'] = None  # No verified primary-alias designation in the legacy contract.
            row['embedding_info'] = list(embeddings.get(fid, []))
            try:
                if mappings is None:
                    mappings = [self.resolver.inspect_configured(root) for root in self.config.library_roots]
                path = self.resolve_path(row, mappings=mappings)
                row.update(available=True, location_uri=path.as_uri(), folder_uri=path.parent.as_uri(), availability_reason=None)
            except QueryTimeoutError:
                raise
            except (OSError, ValueError) as exc:
                row.update(available=False, location_uri=None, folder_uri=None, availability_reason=str(exc))

    def file(self, file_id: int) -> dict:
        row = self.db.fetch_one('SELECT file_id, filename, relative_path, root_name FROM files WHERE file_id=?', [file_id])
        if not row:
            raise FileNotFoundError('File ID is not in this catalog.')
        return row

    def detail(self, file_id: int) -> dict:
        row = self.file(file_id)
        mappings = [self.resolver.inspect_configured(root) for root in self.config.library_roots]
        matches = [m.logical_root_id for m in mappings if m.database_mapping_proven and m.database_root_name == row['root_name']]
        row['logical_root_id'] = matches[0] if len(matches) == 1 else None
        caps = self.capabilities()
        optional = [c for c in ('extension','width','height','size_bytes','first_seen','face_count','face_status') if c in self.columns('files')]
        if optional:
            row.update(self.db.fetch_one(f'SELECT {",".join(optional)} FROM files WHERE file_id=?', [file_id]) or {})
        self.enrich([row], caps)
        if caps['people'] and 'country_of_origin_code' in self.columns('identities'):
            ids = [p['identity_id'] for p in row['people']]
            if ids:
                marks = ','.join('?' for _ in ids)
                origins = self.db.fetch_all(f'SELECT identity_id,country_of_origin_code FROM identities WHERE identity_id IN ({marks})', ids)
                by_person = {p['identity_id']: p['country_of_origin_code'] for p in origins}
                for person in row['people']:
                    person['country_of_origin_code'] = by_person.get(person['identity_id'])
        if {'file_id','caption_text','source'} <= self.columns('file_captions'):
            row['captions']=self.db.fetch_all('SELECT caption_text,source FROM file_captions WHERE file_id=? LIMIT 10',[file_id])
        # Raw evidence stays separate from the confirmed assignment list.
        row['identity_evidence'] = self.db.fetch_all(f'''SELECT i.identity_id, i.canonical_label,
            i.identity_type, l.source, l.link_type FROM {PEOPLE_FROM}
            WHERE l.file_id=? ORDER BY l.identity_id LIMIT 51''', [file_id]) if caps['people'] else []
        row['evidence_truncated'] = len(row['identity_evidence']) > 50
        row['identity_evidence'] = row['identity_evidence'][:50]
        return row

    def resolve_path(self, row: dict, *, mappings: list[ResolvedLibraryRoot] | None = None) -> Path:
        if mappings is None:
            mappings = [self.resolver.inspect_configured(root) for root in self.config.library_roots]
        candidates = [resolved for resolved in mappings
                      if resolved.database_mapping_proven and resolved.database_root_name == row['root_name']]
        if len(candidates) != 1:
            raise StudioUnavailable('Current logical-root mapping is unavailable or ambiguous.')
        relative = PureWindowsPath(row['relative_path'])
        if relative.is_absolute() or relative.drive or '..' in relative.parts or any(':' in p for p in relative.parts):
            raise StudioUnavailable('Stored relative path is unsafe.')
        root = candidates[0].filesystem_root.absolute()
        target = root.joinpath(*relative.parts)
        # Reject symlinks/junctions, including root ancestors. Never fall back to
        # the obsolete files.path column or mark a missing location deleted.
        for part in [*reversed(target.parents), target]:
            details = filesystem_io_path(part).lstat()
            if stat.S_ISLNK(details.st_mode) or getattr(details, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0):
                raise StudioUnavailable('Current path traverses a link or reparse point.')
        if not filesystem_io_path(target).is_file():
            raise StudioUnavailable('Current file is missing or outside its logical root.')
        resolved = _resolve_io_path(target)
        if not resolved.is_relative_to(_resolve_io_path(root)):
            raise StudioUnavailable('Current file is missing or outside its logical root.')
        return resolved

    def thumbnail(self, file_id: int, size: int, face: bool = False) -> bytes:
        row = self.file(file_id)
        path = self.resolve_path(row)
        bbox = None
        if face and {'file_id','bbox_json','status'} <= self.columns('face_embeddings'):
            record = self.db.fetch_one("SELECT bbox_json FROM face_embeddings WHERE file_id=? AND status='face_found' LIMIT 1", [file_id])
            try:
                bbox = json.loads(record['bbox_json']) if record else None
            except (ValueError, TypeError):
                bbox = None
        return thumbnail_bytes(path, size, bbox)


_CACHE: OrderedDict[tuple, bytes] = OrderedDict()
_CACHE_BYTES = 0
_LOCK = RLock()
_DECODERS = BoundedSemaphore(2)
MAX_CACHE_BYTES = 64 * 1024 * 1024


def thumbnail_bytes(path: Path, size: int, bbox: Any = None) -> bytes:
    global _CACHE_BYTES
    io_path = filesystem_io_path(path)
    before = io_path.stat()
    fingerprint = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
    key = (str(path), fingerprint, size, json.dumps(bbox))
    with _LOCK:
        if key in _CACHE:
            _CACHE.move_to_end(key)
            return _CACHE[key]
    if not _DECODERS.acquire(timeout=2):
        raise StudioUnavailable('Thumbnail decoder is busy. Try again shortly.')
    try:
        with io_path.open('rb') as stream:
            current = os.fstat(stream.fileno())
            if fingerprint != (current.st_dev,current.st_ino,current.st_size,current.st_mtime_ns,current.st_ctime_ns):
                raise StudioUnavailable('File changed while opening the preview.')
            with Image.open(stream) as image:
                if image.width * image.height > 40_000_000:
                    raise StudioUnavailable('Preview exceeds the 40 megapixel decode budget.')
                # Bounding boxes are in the stored detector image coordinate space;
                # do not claim a crop if orientation/coordinates are uncertain.
                if isinstance(bbox, list) and len(bbox) == 4 and image.getexif().get(274, 1) == 1:
                    try:
                        x1,y1,x2,y2 = map(float, bbox)
                        if 0 <= x1 < x2 <= image.width and 0 <= y1 < y2 <= image.height:
                            image = image.crop((int(x1),int(y1),int(x2),int(y2)))
                    except (ValueError, TypeError, OverflowError):
                        pass
                image = ImageOps.exif_transpose(image)
                image.thumbnail((size, size))
                output = BytesIO()
                image.convert('RGB').save(output, format='JPEG', quality=82)
                payload = output.getvalue()
            after = os.fstat(stream.fileno())
            if fingerprint != (after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns):
                raise StudioUnavailable('File changed during preview decoding.')
        with _LOCK:
            if key not in _CACHE:
                _CACHE[key] = payload
                _CACHE_BYTES += len(payload)
            while _CACHE_BYTES > MAX_CACHE_BYTES or len(_CACHE) > 512:
                _, removed = _CACHE.popitem(last=False)
                _CACHE_BYTES -= len(removed)
        return payload
    finally:
        _DECODERS.release()

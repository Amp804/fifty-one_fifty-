"""Read-only Studio projection of source membership and committed moves."""
from __future__ import annotations

from library_manager.file_location import filesystem_io_path
from library_manager.managed_file_move import MOVE_OPERATION_KIND, parse_prepared_move
from library_manager.path_identity import canonicalize_relative_path


def _moves(conn, file_id, asset_id):
    rows = conn.execute("""
        SELECT p.prepared_payload, c.recorded_at
        FROM guarded_operation_checkpoints p
        JOIN guarded_operations o ON o.operation_id=p.operation_id
        JOIN guarded_operation_checkpoints c ON c.operation_id=p.operation_id
            AND c.batch_number=p.batch_number AND c.checkpoint_type='committed'
        WHERE p.checkpoint_type='prepared' AND o.operation_kind=?
            AND p.range_start_file_id=? AND p.range_end_file_id=?
        ORDER BY c.recorded_at,p.sequence_number LIMIT 101
        """, (MOVE_OPERATION_KIND, file_id, file_id)).fetchall()
    history, earliest = [], None
    for row in rows:
        move = parse_prepared_move(row["prepared_payload"])
        if move["file_id"] != file_id or move["asset_id"] != asset_id:
            continue
        src, dst = move["source"], move["destination"]
        for location in (src, dst):
            canonicalize_relative_path(location["relative_path"])
        if earliest is None:
            earliest = dict(root_id=src["logical_root_id"], relative_path=src["relative_path"],
                            recorded_at=row["recorded_at"], source="checkpoint",
                            sequence=None, download_event=None, downloaded_at=None)
        history.append(dict(from_path=f'{src["logical_root_id"]} / {src["relative_path"]}',
                            to_path=f'{dst["logical_root_id"]} / {dst["relative_path"]}',
                            recorded_at=row["recorded_at"]))
    return earliest, history[:100], len(rows) > 100


def _group(conn, file_id, asset_id, offset, limit):
    origin = conn.execute("""
        SELECT i.id,i.job_id,i.root_id,i.parent,i.relative_path,i.sequence,
               i.download_event,i.downloaded_at,h.recorded_at
        FROM source_links l JOIN source_items i ON i.id=l.item_id
        JOIN source_inventories h ON h.job_id=i.job_id
        WHERE l.asset_id=? AND l.file_id=? ORDER BY l.item_id LIMIT 1
        """, (asset_id, file_id)).fetchone()
    if not origin:
        return None, []
    source = dict(origin)
    job, selected, parent = source.pop("job_id"), source.pop("id"), source.pop("parent")
    source["source"] = "capture"
    # A root with loose files is not itself a source group. Only explicit
    # event identifiers can relate downloads across different folders.
    rows = conn.execute("""
        SELECT i.root_id,i.relative_path,l.file_id,f.root_name,f.relative_path AS current_relative_path,
               f.size_bytes,f.mtime_ns,f.missing,
               CASE WHEN i.download_event=? THEN 1 ELSE 0 END AS same_download
        FROM source_items i LEFT JOIN source_links l ON l.item_id=i.id
        LEFT JOIN asset_identities a ON a.file_id=l.file_id AND a.asset_id=l.asset_id
        LEFT JOIN files f ON f.file_id=a.file_id
        WHERE i.job_id=? AND i.id<>? AND ((i.root_id=? AND i.parent=?) OR i.download_event=?)
        ORDER BY same_download DESC,i.item_key LIMIT ? OFFSET ?
        """, (source["download_event"], job, selected, source["root_id"], parent,
              source["download_event"], limit + 1, offset)).fetchall()
    return source, rows


def _neighbor(repo, mappings, row):
    result = dict(root_id=row["root_id"], relative_path=row["relative_path"],
                  same_download=bool(row["same_download"]), file_id=None,
                  current_relative_path=None, current_root_id=None,
                  status="unregistered" if row["file_id"] is None else "unverified")
    if not row["current_relative_path"] or row["missing"]:
        return result
    try:
        current = dict(row, relative_path=row["current_relative_path"])
        path = repo.resolve_path(current, mappings=mappings)
        details = filesystem_io_path(path).stat()
        if (details.st_size, details.st_mtime_ns) != (row["size_bytes"], row["mtime_ns"]):
            return result
        root_id = next(m.logical_root_id for m in mappings
                       if m.database_mapping_proven and m.database_root_name == row["root_name"])
        result.update(status="available", file_id=row["file_id"],
                      current_root_id=root_id, current_relative_path=row["current_relative_path"])
    except (ValueError, OSError):
        pass
    return result


def source_history(repo, file_id: int, offset: int, limit: int):
    result = dict(origin=None, items=[], has_more=False, moves=[], moves_truncated=False)
    tables = ("source_items", "source_links", "source_inventories")
    with repo.db.read_snapshot() as conn:
        if not conn.execute("SELECT 1 FROM files WHERE file_id=?", (file_id,)).fetchone():
            raise FileNotFoundError
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "asset_identities" not in names:
            return result
        identity = conn.execute("SELECT asset_id FROM asset_identities WHERE file_id=?", (file_id,)).fetchone()
        if not identity:
            return result
        if {"guarded_operations", "guarded_operation_checkpoints"} <= names:
            result["origin"], result["moves"], result["moves_truncated"] = _moves(conn, file_id, identity[0])
        if not set(tables) <= names:
            return result
        origin, rows = _group(conn, file_id, identity[0], offset, limit)
        if origin:
            result["origin"] = origin
    if rows:
        mappings = [repo.resolver.inspect_configured(root) for root in repo.config.library_roots if root.enabled]
        result.update(has_more=len(rows) > limit,
                      items=[_neighbor(repo, mappings, row) for row in rows[:limit]])
    return result

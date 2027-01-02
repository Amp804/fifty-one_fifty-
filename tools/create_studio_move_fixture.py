"""Create an isolated, marked Studio managed-file fixture (generated media only)."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
from pathlib import Path, PureWindowsPath
import sqlite3
import struct

from library_manager.file_location_generation import install_file_location_namespace_generation_in_transaction
from library_manager.guarded_operation_checkpoint import install_guarded_operation_checkpoint_schema
from library_manager.source_history import SourceItem, capture, install_fixture_schema
from library_manager.studio_search import SPACES
from tools.create_studio_demo import create_demo


def create_move_fixture(output: Path, count: int = 24, *, checkpoint_version: int = 1) -> Path:
    if checkpoint_version not in (1, 2):
        raise ValueError("Checkpoint version must be 1 or 2.")
    if count < 6:
        raise ValueError("Use at least six synthetic images.")
    output = output.absolute()
    config_path = create_demo(output, count=count)
    payload = json.loads(config_path.read_text(encoding="utf-8"))
    database = output / "studio_demo.sqlite"
    if checkpoint_version == 2:
        catalog = output / "catalog"
        catalog.mkdir()
        database = database.rename(catalog / database.name)
        payload["database"]["fixture_path"] = str(database)
        (output / "studio_move_backups").mkdir()
    destination = output / "destination_media"
    (destination / "people" / "example").mkdir(parents=True)
    operations = output / "studio_operations"
    operations.mkdir()
    (operations / "writer.lock").write_bytes(b"fixture-lock\n")
    (output / "studio_move_receipts").mkdir()
    payload["library_roots"].append({"root_id": "demo_destination", "name": "Synthetic destination",
                                    "path": str(destination), "database_root_name": "demo_destination"})
    config_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    with closing(sqlite3.connect(database)) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        for name, kind in (("parent_folder", "TEXT"), ("top_folder", "TEXT"), ("stem", "TEXT"),
                           ("original_filename", "TEXT"), ("mtime_ns", "INTEGER"),
                           ("missing", "INTEGER NOT NULL DEFAULT 0"), ("primary_face_score", "REAL")):
            conn.execute(f"ALTER TABLE files ADD COLUMN {name} {kind}")
        conn.execute("ALTER TABLE asset_hashes ADD COLUMN size_bytes INTEGER")
        conn.execute("ALTER TABLE asset_hashes ADD COLUMN source_mtime_ns INTEGER")
        for fid, relative, path in conn.execute("SELECT file_id,relative_path,path FROM files").fetchall():
            rel = PureWindowsPath(relative)
            details = Path(path).stat()
            conn.execute("UPDATE files SET parent_folder=?,top_folder=?,stem=?,original_filename=?,mtime_ns=?,size_bytes=?,primary_face_score=? WHERE file_id=?",
                         (str(rel.parent), rel.parts[0] if len(rel.parts) > 1 else "", rel.stem,
                          rel.name, details.st_mtime_ns, details.st_size, .7, fid))
            conn.execute("UPDATE asset_hashes SET size_bytes=?,source_mtime_ns=? WHERE file_id=?", (details.st_size, details.st_mtime_ns, fid))
        conn.execute("INSERT INTO roots VALUES (?,?,?,?)", ("demo_destination", str(destination), "library", 1))
        conn.execute("ALTER TABLE face_embeddings ADD COLUMN model TEXT")
        conn.execute("ALTER TABLE face_embeddings ADD COLUMN embedding_dim INTEGER")
        conn.execute("ALTER TABLE face_embeddings ADD COLUMN embedding BLOB")
        conn.execute("INSERT INTO face_embeddings(file_id,bbox_json,status,model,embedding_dim,embedding) VALUES (?,?,?,?,?,?)",
                     (5, "[1,2,30,40]", "face_found", "buffalo_l", 512, struct.pack("<512f", 1.0, *([0.0]*511))))
        keys = SPACES["dino"].keys
        columns = ", ".join(f"{name} {'INTEGER' if isinstance(value, int) else 'TEXT'}" for name, value in keys.items())
        dimension = keys["embedding_dim"]
        conn.execute(f"CREATE TABLE file_visual_embeddings(file_id INTEGER PRIMARY KEY, embedding BLOB, {columns})")
        marks = ", ".join("?" for _ in range(2+len(keys)))
        conn.executemany(f"INSERT INTO file_visual_embeddings VALUES ({marks})",
                         [(fid, struct.pack(f"<{dimension}f", 1.0, fid/100, *([0.0]*(dimension-2))), *keys.values())
                          for fid in (1, 2, 5, 6)])
        conn.executescript("""
            CREATE TABLE image_embeddings(file_id INTEGER, model TEXT, embedding BLOB, status TEXT);
            CREATE TABLE pose_derived_regions(derived_region_id INTEGER PRIMARY KEY,file_id INTEGER,
              person_instance_id INTEGER,candidate_id INTEGER,region_type TEXT,x1 REAL,y1 REAL,x2 REAL,y2 REAL,
              crop_width INTEGER,crop_height INTEGER,source_width INTEGER,source_height INTEGER,
              anchor_confidence REAL,region_visible INTEGER,region_truncated INTEGER,region_usable INTEGER,usable_for_embedding INTEGER);
            INSERT INTO pose_derived_regions VALUES(1,5,1,1,'body',0.1,0.1,0.9,0.9,640,480,800,600,0.9,1,0,1,1);
        """)
        conn.execute("INSERT INTO image_embeddings VALUES (?,?,?,?)", (5, "synthetic", b"fixture-vector", "ready"))
        # Record the entire synthetic import before any managed move can run.
        install_fixture_schema(conn)
        items = [SourceItem(*row) for row in conn.execute("""
            SELECT root_name,relative_path,f.size_bytes,f.mtime_ns,h.content_hash,f.file_id,a.asset_id
            FROM files f JOIN asset_identities a USING(file_id) JOIN asset_hashes h USING(file_id)
            ORDER BY f.file_id""")]
        capture(conn, "synthetic-import", items, root_names={"demo": "demo"})
        conn.commit()
        if checkpoint_version == 2:
            from library_manager.guarded_operation_checkpoint_v2 import install_guarded_operation_checkpoint_schema as install_v2
            install_v2(conn)
        else:
            install_guarded_operation_checkpoint_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        install_file_location_namespace_generation_in_transaction(conn, installed_at="2026-12-19T00:00:00.000Z", checkpoint_version=checkpoint_version)
        conn.commit()
    marker = {"schema": "studio.fixture-file-operations.v1", "config": config_path.name,
              "database": str(database.relative_to(output)),
              "roots": {"demo": "synthetic_media", "demo_destination": "destination_media"}}
    (output / "studio_fixture_operations.json").write_text(json.dumps(marker, indent=2), encoding="utf-8")
    return config_path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--count", type=int, default=24)
    parser.add_argument("--checkpoint-version", type=int, choices=(1, 2), default=1)
    args = parser.parse_args()
    print(create_move_fixture(args.output, args.count, checkpoint_version=args.checkpoint_version))

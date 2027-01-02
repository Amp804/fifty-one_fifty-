"""Build an isolated, registration-compatible checkpoint-v2 Studio demo."""
import argparse
from contextlib import closing
from pathlib import Path
import sqlite3

from PIL import Image

from library_manager.config import load_config
from library_manager.db.controlled_writer import FILE_INSERT_COLUMNS, FILE_REQUIRED_DEFAULTS
from tools.create_studio_move_fixture import create_move_fixture


def create_person_fixture(output: Path) -> Path:
    config = create_move_fixture(output, count=12, checkpoint_version=2)
    with closing(sqlite3.connect(load_config(config).database.fixture_path)) as conn:
        existing = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
        text = {"role", "phase", "last_seen", "last_changed", "read_error", "face_status", "face_processed_at"}
        for name in FILE_INSERT_COLUMNS:
            if name not in existing:
                kind = "TEXT" if name in text else "REAL" if "score" in name or "ratio" in name else "INTEGER"
                if name in FILE_REQUIRED_DEFAULTS:
                    kind += " NOT NULL DEFAULT " + FILE_REQUIRED_DEFAULTS[name]
                conn.execute(f"ALTER TABLE files ADD COLUMN {name} {kind}")
        conn.execute("UPDATE files SET role='library',phase='unknown',priority=0")
        conn.commit()
    folder = output / "synthetic_media" / "set_1"
    Image.new("RGB", (128, 96), "#458975").save(folder / "new.jpg")
    (folder / "hold.mp4").write_bytes(b"deferred synthetic file")
    return config


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    print(create_person_fixture(parser.parse_args().output))

"""Create a new Studio reference-search fixture with deterministic stored vectors."""

from __future__ import annotations

import argparse
from contextlib import closing
from pathlib import Path
import sqlite3
import struct

from library_manager.studio_search import SPACES
from tools.create_studio_demo import create_demo


def create_reference_fixture(output: Path) -> Path:
    config = create_demo(output)
    keys = SPACES["dino"].keys
    dimension = keys["embedding_dim"]
    columns = ", ".join(
        f"{name} {'INTEGER' if isinstance(value, int) else 'TEXT'}"
        for name, value in keys.items()
    )
    # With warm tags, five candidates and a .8 cutoff, #3 falls below
    # threshold, #13 is beyond the scan, and #7 and #5 rank highest.
    # The strongest in-window match (#2) would win without the tag filter.
    vectors = {
        1: (1.0, 0.0),
        2: (1.0, 0.01),
        3: (1.0, 0.9),
        5: (1.0, 0.3),
        7: (1.0, 0.1),
        9: (1.0, 0.5),
        11: (1.0, 0.6),
        13: (1.0, 0.05),
    }
    with closing(sqlite3.connect(output / "studio_demo.sqlite")) as conn, conn:
        conn.execute(
            f"CREATE TABLE file_visual_embeddings(file_id INTEGER PRIMARY KEY, embedding BLOB, {columns})"
        )
        placeholders = ", ".join("?" for _ in range(2 + len(keys)))
        conn.executemany(
            f"INSERT INTO file_visual_embeddings VALUES ({placeholders})",
            (
                (
                    file_id,
                    struct.pack(f"<{dimension}f", *values, *([0.0] * (dimension - len(values)))),
                    *keys.values(),
                )
                for file_id, values in vectors.items()
            ),
        )
    return config


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    print(create_reference_fixture(parser.parse_args().output))

from __future__ import annotations

import sqlite3
import struct
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_PATH = REPO_ROOT / "tests" / "fixtures" / "synthetic_library_fixture.sqlite"


def f32_blob(values: list[float]) -> bytes:
    return struct.pack("<" + "f" * len(values), *values)


def main() -> None:
    FIXTURE_PATH.parent.mkdir(parents=True, exist_ok=True)
    if FIXTURE_PATH.exists():
        FIXTURE_PATH.unlink()

    conn = sqlite3.connect(FIXTURE_PATH)
    conn.execute("PRAGMA foreign_keys=ON")
    create_schema(conn)
    insert_data(conn)
    conn.commit()
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    foreign_keys = conn.execute("PRAGMA foreign_key_check").fetchall()
    conn.close()
    if integrity != "ok" or foreign_keys:
        raise SystemExit(f"Fixture integrity failed: integrity={integrity!r} foreign_keys={foreign_keys!r}")
    print(f"wrote {FIXTURE_PATH}")


def create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE fixture_scenarios (
            scenario_name TEXT PRIMARY KEY,
            notes TEXT NOT NULL
        );

        CREATE TABLE logical_roots (
            root_id TEXT PRIMARY KEY,
            current_path TEXT NOT NULL,
            role TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );

        CREATE TABLE root_locations (
            root_location_id INTEGER PRIMARY KEY,
            root_id TEXT NOT NULL,
            path TEXT NOT NULL,
            location_status TEXT NOT NULL,
            first_seen TEXT NOT NULL,
            last_seen TEXT,
            notes TEXT,
            FOREIGN KEY(root_id) REFERENCES logical_roots(root_id)
        );

        CREATE TABLE assets (
            asset_id TEXT PRIMARY KEY,
            pixel_identity_id TEXT,
            duplicate_family_id TEXT,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE asset_versions (
            version_id TEXT PRIMARY KEY,
            asset_id TEXT NOT NULL,
            exact_hash TEXT,
            pixel_hash TEXT,
            metadata_hash TEXT,
            width INTEGER,
            height INTEGER,
            exif_observed_at TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(asset_id) REFERENCES assets(asset_id)
        );

        CREATE TABLE asset_locations (
            location_id INTEGER PRIMARY KEY,
            asset_id TEXT NOT NULL,
            version_id TEXT NOT NULL,
            root_id TEXT NOT NULL,
            relative_path TEXT NOT NULL,
            is_current INTEGER NOT NULL,
            missing_status TEXT,
            first_seen TEXT NOT NULL,
            last_seen TEXT NOT NULL,
            FOREIGN KEY(asset_id) REFERENCES assets(asset_id),
            FOREIGN KEY(version_id) REFERENCES asset_versions(version_id),
            FOREIGN KEY(root_id) REFERENCES logical_roots(root_id)
        );

        CREATE TABLE asset_location_events (
            event_id INTEGER PRIMARY KEY,
            asset_id TEXT NOT NULL,
            from_root_id TEXT,
            from_relative_path TEXT,
            to_root_id TEXT,
            to_relative_path TEXT,
            event_type TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(asset_id) REFERENCES assets(asset_id)
        );

        CREATE TABLE relocation_operations (
            relocation_operation_id TEXT PRIMARY KEY,
            root_id TEXT NOT NULL,
            old_base_path TEXT NOT NULL,
            new_base_path TEXT NOT NULL,
            dry_run INTEGER NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(root_id) REFERENCES logical_roots(root_id)
        );

        CREATE TABLE relocation_conflicts (
            conflict_id INTEGER PRIMARY KEY,
            relocation_operation_id TEXT NOT NULL,
            relative_path TEXT NOT NULL,
            conflict_type TEXT NOT NULL,
            notes TEXT,
            FOREIGN KEY(relocation_operation_id) REFERENCES relocation_operations(relocation_operation_id)
        );

        CREATE TABLE duplicate_families (
            duplicate_family_id TEXT PRIMARY KEY,
            family_type TEXT NOT NULL,
            preservation_policy TEXT,
            notes TEXT
        );

        CREATE TABLE duplicate_family_members (
            duplicate_family_id TEXT NOT NULL,
            asset_id TEXT NOT NULL,
            relationship_type TEXT NOT NULL,
            PRIMARY KEY (duplicate_family_id, asset_id),
            FOREIGN KEY(duplicate_family_id) REFERENCES duplicate_families(duplicate_family_id),
            FOREIGN KEY(asset_id) REFERENCES assets(asset_id)
        );

        CREATE TABLE people (
            person_id TEXT PRIMARY KEY,
            primary_display_name TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE person_aliases (
            alias_id INTEGER PRIMARY KEY,
            person_id TEXT NOT NULL,
            alias_text TEXT NOT NULL,
            alias_type TEXT NOT NULL,
            source TEXT NOT NULL,
            status TEXT NOT NULL,
            FOREIGN KEY(person_id) REFERENCES people(person_id)
        );

        CREATE TABLE identity_assertions (
            assertion_id INTEGER PRIMARY KEY,
            asset_id TEXT NOT NULL,
            person_id TEXT NOT NULL,
            assertion_type TEXT NOT NULL,
            source TEXT NOT NULL,
            confidence REAL,
            status TEXT NOT NULL,
            FOREIGN KEY(asset_id) REFERENCES assets(asset_id),
            FOREIGN KEY(person_id) REFERENCES people(person_id)
        );

        CREATE TABLE identity_exclusions (
            exclusion_id INTEGER PRIMARY KEY,
            asset_id TEXT NOT NULL,
            person_id TEXT NOT NULL,
            source TEXT NOT NULL,
            reason TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(asset_id) REFERENCES assets(asset_id),
            FOREIGN KEY(person_id) REFERENCES people(person_id)
        );

        CREATE TABLE canonical_tags (
            tag_id TEXT PRIMARY KEY,
            tag_norm TEXT NOT NULL,
            tag_type TEXT NOT NULL,
            status TEXT NOT NULL
        );

        CREATE TABLE tag_aliases (
            alias_id INTEGER PRIMARY KEY,
            tag_id TEXT NOT NULL,
            alias_text TEXT NOT NULL,
            source TEXT NOT NULL,
            status TEXT NOT NULL,
            FOREIGN KEY(tag_id) REFERENCES canonical_tags(tag_id)
        );

        CREATE TABLE tag_assertions (
            assertion_id INTEGER PRIMARY KEY,
            asset_id TEXT NOT NULL,
            tag_id TEXT NOT NULL,
            source TEXT NOT NULL,
            confidence REAL,
            status TEXT NOT NULL,
            FOREIGN KEY(asset_id) REFERENCES assets(asset_id),
            FOREIGN KEY(tag_id) REFERENCES canonical_tags(tag_id)
        );

        CREATE TABLE metadata_observations (
            observation_id INTEGER PRIMARY KEY,
            asset_id TEXT NOT NULL,
            observation_type TEXT NOT NULL,
            raw_value TEXT NOT NULL,
            observed_at TEXT NOT NULL,
            FOREIGN KEY(asset_id) REFERENCES assets(asset_id)
        );

        CREATE TABLE datasets (
            dataset_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            purpose TEXT,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE dataset_versions (
            dataset_version_id TEXT PRIMARY KEY,
            dataset_id TEXT NOT NULL,
            version_label TEXT NOT NULL,
            manifest_path TEXT,
            summary_path TEXT,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(dataset_id) REFERENCES datasets(dataset_id)
        );

        CREATE TABLE dataset_renditions (
            rendition_id TEXT PRIMARY KEY,
            asset_id TEXT NOT NULL,
            crop_json TEXT,
            caption_text TEXT,
            caption_source TEXT,
            archive_path TEXT,
            FOREIGN KEY(asset_id) REFERENCES assets(asset_id)
        );

        CREATE TABLE dataset_memberships (
            dataset_version_id TEXT NOT NULL,
            rendition_id TEXT NOT NULL,
            selection_reason TEXT NOT NULL,
            inclusion_status TEXT NOT NULL,
            PRIMARY KEY (dataset_version_id, rendition_id),
            FOREIGN KEY(dataset_version_id) REFERENCES dataset_versions(dataset_version_id),
            FOREIGN KEY(rendition_id) REFERENCES dataset_renditions(rendition_id)
        );

        CREATE TABLE caption_versions (
            caption_version_id TEXT PRIMARY KEY,
            asset_id TEXT NOT NULL,
            caption_text TEXT NOT NULL,
            caption_format TEXT NOT NULL,
            source TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(asset_id) REFERENCES assets(asset_id)
        );

        CREATE TABLE training_runs (
            training_run_id TEXT PRIMARY KEY,
            dataset_version_id TEXT NOT NULL,
            model_name TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(dataset_version_id) REFERENCES dataset_versions(dataset_version_id)
        );

        CREATE TABLE asset_events (
            event_id INTEGER PRIMARY KEY,
            asset_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            source TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(asset_id) REFERENCES assets(asset_id)
        );

        CREATE TABLE api_operations (
            operation_id TEXT PRIMARY KEY,
            operation_type TEXT NOT NULL,
            dry_run INTEGER NOT NULL,
            requested_by TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE operation_previews (
            preview_id INTEGER PRIMARY KEY,
            operation_id TEXT NOT NULL,
            affected_asset_id TEXT,
            preview_json TEXT NOT NULL,
            FOREIGN KEY(operation_id) REFERENCES api_operations(operation_id)
        );

        CREATE TABLE roots (
            root_name TEXT PRIMARY KEY,
            path TEXT NOT NULL,
            role TEXT,
            priority INTEGER,
            enabled INTEGER,
            face_default INTEGER,
            build_identity_centroids INTEGER,
            read_exif_tags INTEGER,
            last_config_seen TEXT
        );

        CREATE TABLE files (
            file_id INTEGER PRIMARY KEY,
            path TEXT NOT NULL,
            root_name TEXT NOT NULL,
            role TEXT,
            priority INTEGER,
            phase TEXT,
            relative_path TEXT NOT NULL,
            parent_folder TEXT,
            top_folder TEXT,
            filename TEXT NOT NULL,
            stem TEXT,
            extension TEXT,
            size_bytes INTEGER,
            mtime_ns INTEGER,
            width INTEGER,
            height INTEGER,
            image_pixels INTEGER,
            ig_timestamp_ms INTEGER,
            first_seen TEXT,
            last_seen TEXT,
            last_changed TEXT,
            missing INTEGER NOT NULL DEFAULT 0,
            needs_metadata INTEGER DEFAULT 0,
            needs_face_embedding INTEGER DEFAULT 0,
            needs_image_embedding INTEGER DEFAULT 0,
            needs_tag_normalization INTEGER DEFAULT 0,
            read_error TEXT,
            face_status TEXT,
            face_count INTEGER,
            primary_face_score REAL,
            primary_face_area_ratio REAL,
            primary_face_center_score REAL,
            extra_face_count INTEGER,
            face_processed_at TEXT
        );

        CREATE TABLE face_embeddings (
            file_id INTEGER PRIMARY KEY,
            model TEXT,
            embedding BLOB,
            embedding_dim INTEGER,
            bbox_json TEXT,
            face_count INTEGER,
            primary_face_score REAL,
            primary_face_area_ratio REAL,
            primary_face_center_score REAL,
            extra_face_count INTEGER,
            processed_at TEXT,
            status TEXT,
            error TEXT
        );

        CREATE TABLE identity_centroids (
            centroid_id INTEGER PRIMARY KEY,
            identity_id INTEGER,
            identity_label TEXT,
            centroid_model TEXT,
            source_embedding_model TEXT,
            embedding_dim INTEGER,
            centroid BLOB,
            source_face_count INTEGER,
            created_at TEXT
        );

        CREATE TABLE identities (
            identity_id INTEGER PRIMARY KEY,
            identity_type TEXT,
            identity_source TEXT,
            canonical_label TEXT,
            home_root TEXT,
            home_folder TEXT,
            status TEXT,
            source_face_count INTEGER,
            notes TEXT,
            created_at TEXT,
            updated_at TEXT
        );

        CREATE TABLE identity_aliases (
            alias_id INTEGER PRIMARY KEY,
            identity_id INTEGER,
            alias_text TEXT,
            alias_type TEXT,
            source_root TEXT,
            source_path TEXT,
            confidence REAL,
            first_seen TEXT,
            last_seen TEXT,
            created_at TEXT,
            updated_at TEXT
        );

        CREATE TABLE file_identity_links (
            link_id INTEGER PRIMARY KEY,
            file_id INTEGER,
            identity_id INTEGER,
            link_type TEXT,
            source TEXT,
            confidence REAL,
            face_similarity REAL,
            notes TEXT,
            created_at TEXT,
            updated_at TEXT
        );

        CREATE TABLE face_identity_matches (
            match_id INTEGER PRIMARY KEY,
            file_id INTEGER,
            candidate_root TEXT,
            candidate_path TEXT,
            candidate_parent_folder TEXT,
            candidate_face_model TEXT,
            centroid_model TEXT,
            match_run_at TEXT,
            identity_id INTEGER,
            centroid_id INTEGER,
            identity_label TEXT,
            identity_home_folder TEXT,
            similarity REAL,
            match_rank INTEGER,
            margin_from_top1 REAL,
            top1_similarity REAL,
            top2_similarity REAL,
            candidate_face_score REAL,
            candidate_face_area_ratio REAL,
            candidate_extra_face_count INTEGER,
            match_tier TEXT,
            review_status TEXT,
            created_at TEXT,
            updated_at TEXT,
            candidate_group_key TEXT
        );

        CREATE TABLE image_embeddings (
            file_id INTEGER,
            model TEXT,
            model_kind TEXT,
            embedding BLOB,
            embedding_dim INTEGER,
            status TEXT,
            error TEXT,
            root_name TEXT,
            path TEXT,
            width INTEGER,
            height INTEGER,
            image_pixels INTEGER,
            processed_at TEXT
        );

        CREATE TABLE file_visual_embeddings (
            file_id INTEGER,
            target_type TEXT,
            model_name TEXT,
            model_version TEXT,
            model_repository TEXT,
            model_revision TEXT,
            processor_class TEXT,
            processor_config_json TEXT,
            preprocess_policy TEXT,
            input_size_policy TEXT,
            pooling_policy TEXT,
            normalization_policy TEXT,
            inference_dtype TEXT,
            embedding_dim INTEGER,
            embedding_dtype TEXT,
            embedding BLOB,
            l2_normalized INTEGER,
            source_size_bytes INTEGER,
            source_mtime_ns INTEGER,
            status TEXT,
            error_message TEXT,
            created_at TEXT,
            processed_at TEXT,
            updated_at TEXT
        );

        CREATE TABLE person_pose_file_runs (
            file_id INTEGER,
            candidate_id TEXT,
            detector_model TEXT,
            detector_version TEXT,
            detector_repository TEXT,
            pose_model_name TEXT,
            pose_model_version TEXT,
            pose_model_repository TEXT,
            preprocess_policy TEXT,
            source_width INTEGER,
            source_height INTEGER,
            source_size_bytes INTEGER,
            source_mtime_ns INTEGER,
            original_exif_orientation TEXT,
            orientation_transform TEXT,
            person_count INTEGER,
            primary_region_id INTEGER,
            primary_person_instance_id INTEGER,
            status TEXT,
            error_message TEXT,
            created_at TEXT,
            processed_at TEXT,
            updated_at TEXT
        );

        CREATE TABLE perceptual_hashes (
            perceptual_hash_id INTEGER PRIMARY KEY,
            file_id INTEGER,
            algorithm TEXT,
            hash_hex TEXT,
            hash_bits INTEGER,
            width INTEGER,
            height INTEGER,
            aspect_ratio REAL,
            source_size_bytes INTEGER,
            source_mtime_ns INTEGER,
            processed_at TEXT,
            status TEXT,
            error TEXT,
            model_version TEXT
        );

        CREATE TABLE asset_families (
            asset_family_id INTEGER PRIMARY KEY,
            family_type TEXT,
            family_key TEXT,
            representative_file_id INTEGER,
            member_count INTEGER,
            total_bytes INTEGER,
            created_at TEXT,
            updated_at TEXT
        );

        CREATE TABLE asset_family_members (
            asset_family_member_id INTEGER PRIMARY KEY,
            asset_family_id INTEGER,
            file_id INTEGER,
            member_role TEXT,
            created_at TEXT
        );

        CREATE TABLE perceptual_duplicate_candidates (
            perceptual_duplicate_candidate_id INTEGER PRIMARY KEY,
            file_id_a INTEGER,
            file_id_b INTEGER,
            phash_distance INTEGER,
            dhash_distance INTEGER,
            aspect_ratio_delta REAL,
            dimension_ratio REAL,
            relationship_tier TEXT,
            confidence REAL,
            review_status TEXT,
            created_at TEXT,
            updated_at TEXT
        );

        CREATE TABLE image_tags (
            image_tag_id INTEGER PRIMARY KEY,
            file_id INTEGER,
            tag TEXT,
            tag_norm TEXT,
            tag_type TEXT,
            source TEXT,
            confidence REAL,
            is_manual INTEGER,
            created_at TEXT,
            updated_at TEXT
        );

        CREATE TABLE path_role_rules (
            rule_id INTEGER PRIMARY KEY,
            root_name TEXT,
            path_prefix TEXT,
            container_role TEXT,
            project_name TEXT,
            identity_id INTEGER,
            exclude_from_unique_counts INTEGER,
            exclude_from_centroid_weighting INTEGER,
            notes TEXT,
            active INTEGER,
            created_at TEXT,
            updated_at TEXT
        );

        CREATE TABLE tombstones (
            tombstone_id INTEGER PRIMARY KEY,
            root_name TEXT,
            relative_path TEXT,
            exact_hash TEXT,
            perceptual_hash TEXT,
            source_account TEXT,
            source_media_id TEXT,
            removal_reason TEXT,
            removed_at TEXT,
            status TEXT
        );

        CREATE TABLE aliases (
            alias_id INTEGER PRIMARY KEY,
            alias_text TEXT,
            alias_type TEXT,
            source_root TEXT,
            source_path TEXT
        );

        CREATE TABLE scan_runs (
            scan_run_id INTEGER PRIMARY KEY,
            root_name TEXT,
            started_at TEXT,
            ended_at TEXT,
            status TEXT,
            notes TEXT
        );

        CREATE VIEW v_current_locations AS
        SELECT al.location_id, al.asset_id, al.version_id, al.root_id, al.relative_path,
               lr.current_path || '\\' || al.relative_path AS absolute_path
        FROM asset_locations al
        JOIN logical_roots lr ON lr.root_id = al.root_id
        WHERE al.is_current = 1;

        CREATE VIEW v_dataset_asset_usage AS
        SELECT dm.dataset_version_id, dr.asset_id, dm.selection_reason, dm.inclusion_status
        FROM dataset_memberships dm
        JOIN dataset_renditions dr ON dr.rendition_id = dm.rendition_id;

        CREATE VIEW v_search_processing_gaps AS
        SELECT file_id, path, root_name, relative_path, missing, needs_face_embedding,
               needs_image_embedding, read_error, face_status
        FROM files
        WHERE missing = 1 OR read_error IS NOT NULL OR needs_face_embedding = 1 OR needs_image_embedding = 1;
        """
    )


def insert_data(conn: sqlite3.Connection) -> None:
    now = "2026-06-29T12:00:00Z"
    scenarios = [
        ("rename_within_one_root", "asset keeps identity while root-relative path changes"),
        ("move_erome1_to_erome2", "promotion between logical roots is a location event"),
        ("root_relocation", "logical root can move from G: to another drive"),
        ("exif_only_change", "metadata changed while pixels remain unchanged"),
        ("exact_duplicates", "exact duplicate family has multiple file locations"),
        ("watermark_edited_near_duplicates", "near duplicate relationship is preserved"),
        ("manual_identity_exclusion", "manual exclusion outranks folder priors"),
        ("faceless_context_association", "context evidence without face confirmation"),
        ("tag_ambiguity", "tag alias requires approval"),
        ("dataset_reuse", "dataset member reuses prior asset/rendition"),
        ("archived_missing_members", "dataset archive can reference missing source location"),
        ("interrupted_scan_resumption", "scan run can be resumed idempotently"),
    ]
    conn.executemany("INSERT INTO fixture_scenarios VALUES (?, ?)", scenarios)

    logical_roots = [
        ("ig", r"G:\photo_data\working_sets\ig", "identity_registry", 1, now),
        ("erome_new", r"G:\photo_data\working_sets\new_set\1 erome new", "raw_incoming", 1, now),
        ("erome2", r"G:\photo_data\working_sets\new_set\2 erome 2", "active_candidate_mine", 1, now),
        ("decided", r"G:\photo_data\working_sets\new_set\decided", "curated", 1, now),
        ("big_dataset_good_Copy", r"G:\photo_data\working_sets\big_dataset_good_Copy", "captioned_unembedded", 1, now),
    ]
    conn.executemany("INSERT INTO logical_roots VALUES (?, ?, ?, ?, ?)", logical_roots)
    conn.executemany(
        "INSERT INTO root_locations VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (1, "ig", r"G:\photo_data\working_sets\ig", "current", now, None, "fixture current location"),
            (2, "ig", r"H:\image_library\ig", "candidate", now, None, "fixture relocation candidate"),
            (3, "erome2", r"G:\photo_data\working_sets\new_set\2 erome 2", "current", now, None, "fixture current location"),
        ],
    )
    conn.executemany(
        "INSERT INTO roots VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("ig", logical_roots[0][1], "identity_registry", 10, 1, 1, 1, 1, now),
            ("erome_new", logical_roots[1][1], "raw_incoming", 20, 1, 0, 0, 1, now),
            ("erome2", logical_roots[2][1], "active_candidate_mine", 30, 1, 1, 0, 1, now),
            ("decided", logical_roots[3][1], "curated", 40, 1, 1, 0, 1, now),
            ("big_dataset_good_Copy", logical_roots[4][1], "captioned_unembedded", 50, 1, 0, 0, 0, now),
        ],
    )

    assets = [
        ("asset-a", "pixel-a", "dup-exact-a", "current", now),
        ("asset-b", "pixel-a", "dup-exact-a", "current", now),
        ("asset-c", "pixel-c", None, "current", now),
        ("asset-d", "pixel-d", None, "current", now),
        ("asset-e", "pixel-e", None, "current", now),
        ("asset-f", "pixel-f", None, "decode_error", now),
        ("asset-g", "pixel-g", None, "no_face", now),
        ("asset-h", "pixel-h", None, "captioned", now),
        ("asset-i", "pixel-i", None, "current", now),
        ("asset-j", "pixel-j", "dup-near-watermark", "current", now),
        ("asset-k", "pixel-k", None, "decode_error", now),
    ]
    conn.executemany("INSERT INTO assets VALUES (?, ?, ?, ?, ?)", assets)
    versions = [
        ("ver-a1", "asset-a", "sha-a", "px-a", "meta-a1", 1200, 900, now, now),
        ("ver-a2", "asset-a", "sha-a2", "px-a", "meta-a2", 1200, 900, now, now),
        ("ver-b1", "asset-b", "sha-a", "px-a", "meta-b1", 1200, 900, now, now),
        ("ver-c1", "asset-c", "sha-c", "px-c", "meta-c", 900, 900, now, now),
        ("ver-d1", "asset-d", "sha-d", "px-d", "meta-d", 640, 640, now, now),
        ("ver-e1", "asset-e", "sha-e", "px-e", "meta-e", 800, 1200, now, now),
        ("ver-f1", "asset-f", "sha-f", "px-f", "meta-f", None, None, now, now),
        ("ver-g1", "asset-g", "sha-g", "px-g", "meta-g", 700, 700, now, now),
        ("ver-h1", "asset-h", "sha-h", "px-h", "meta-h", 1024, 1024, now, now),
        ("ver-i1", "asset-i", "sha-i", "px-i", "meta-i", 1200, 900, now, now),
        ("ver-j1", "asset-j", "sha-j", "px-j", "meta-j", 1200, 900, now, now),
        ("ver-k1", "asset-k", "sha-k", "px-k", "meta-k", None, None, now, now),
    ]
    conn.executemany("INSERT INTO asset_versions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", versions)
    locations = [
        (1, "asset-a", "ver-a1", "ig", r"joialexandri\img_001.jpg", 1, None, now, now),
        (2, "asset-b", "ver-b1", "ig", r"joialexandri\img_001_copy.jpg", 1, None, now, now),
        (3, "asset-c", "ver-c1", "ig", r"othermodel\portrait.jpg", 1, None, now, now),
        (4, "asset-d", "ver-d1", "erome2", r"promoted\candidate.jpg", 1, None, now, now),
        (5, "asset-e", "ver-e1", "ig", r"unicode\naive_ñ_face.jpg", 1, None, now, now),
        (6, "asset-f", "ver-f1", "ig", r"bad\broken.jpg", 1, None, now, now),
        (7, "asset-g", "ver-g1", "ig", r"noface\landscape.jpg", 1, None, now, now),
        (8, "asset-h", "ver-h1", "big_dataset_good_Copy", r"captioned\image_001.jpg", 1, None, now, now),
        (9, "asset-i", "ver-i1", "ig", r"joialexandri\manual_same_identity.jpg", 1, None, now, now),
        (10, "asset-j", "ver-j1", "decided", r"wm\watermark_candidate.jpg", 1, None, now, now),
        (11, "asset-k", "ver-k1", "ig", r"bad\phone_photo.heic", 1, None, now, now),
    ]
    conn.executemany("INSERT INTO asset_locations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", locations)
    conn.executemany(
        "INSERT INTO asset_location_events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (1, "asset-a", "ig", r"joialexandri\old_name.jpg", "ig", r"joialexandri\img_001.jpg", "rename_within_root", now),
            (2, "asset-d", "erome_new", r"raw\candidate.jpg", "erome2", r"promoted\candidate.jpg", "move_between_roots", now),
        ],
    )
    conn.execute(
        "INSERT INTO relocation_operations VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("reloc-preview-ig", "ig", r"G:\photo_data\working_sets\ig", r"H:\image_library\ig", 1, "preview", now),
    )
    conn.executemany(
        "INSERT INTO relocation_conflicts VALUES (?, ?, ?, ?, ?)",
        [
            (1, "reloc-preview-ig", r"joialexandri\img_001_copy.jpg", "destination_collision", "fixture collision"),
            (2, "reloc-preview-ig", r"bad\broken.jpg", "missing_destination", "fixture missing destination"),
        ],
    )

    conn.executemany(
        "INSERT INTO duplicate_families VALUES (?, ?, ?, ?)",
        [
            ("dup-exact-a", "exact_copy", "preserve_all", "exact duplicate fixture"),
            ("dup-near-watermark", "watermark_removed_candidate", None, "near duplicate fixture"),
        ],
    )
    conn.executemany(
        "INSERT INTO duplicate_family_members VALUES (?, ?, ?)",
        [
            ("dup-exact-a", "asset-a", "representative"),
            ("dup-exact-a", "asset-b", "duplicate"),
            ("dup-near-watermark", "asset-a", "source"),
            ("dup-near-watermark", "asset-j", "edited_candidate"),
        ],
    )

    conn.executemany(
        "INSERT INTO people VALUES (?, ?, ?, ?)",
        [
            ("person-joia", "Joia Alexandri", "active", now),
            ("person-other", "Other Model", "active", now),
        ],
    )
    conn.executemany(
        "INSERT INTO person_aliases VALUES (?, ?, ?, ?, ?, ?)",
        [(1, "person-joia", "joialexandri", "handle", "ig_folder", "approved")],
    )
    conn.executemany(
        "INSERT INTO identity_assertions VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (1, "asset-a", "person-joia", "face_candidate", "model", 0.91, "suggested"),
            (2, "asset-g", "person-joia", "context_only", "folder_prior", 0.4, "suggested"),
        ],
    )
    conn.executemany(
        "INSERT INTO identity_exclusions VALUES (?, ?, ?, ?, ?, ?)",
        [(1, "asset-c", "person-joia", "manual", "not same person despite folder prior", now)],
    )
    conn.executemany(
        "INSERT INTO canonical_tags VALUES (?, ?, ?, ?)",
        [("tag-watermark", "watermark_present_candidate", "quality", "active")],
    )
    conn.executemany(
        "INSERT INTO tag_aliases VALUES (?, ?, ?, ?, ?)",
        [(1, "tag-watermark", "wm", "folder", "pending")],
    )
    conn.executemany(
        "INSERT INTO tag_assertions VALUES (?, ?, ?, ?, ?, ?)",
        [(1, "asset-j", "tag-watermark", "folder", 0.3, "suggested")],
    )
    conn.execute(
        "INSERT INTO metadata_observations VALUES (?, ?, ?, ?, ?)",
        (1, "asset-a", "windows_property_tag", "portrait; social", now),
    )
    conn.execute(
        "INSERT INTO datasets VALUES (?, ?, ?, ?, ?)",
        ("dataset-training", "fixture_training", "test dataset reuse", "active", now),
    )
    conn.execute(
        "INSERT INTO dataset_versions VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("dataset-training-v1", "dataset-training", "v1", "dataset_manifest.jsonl", "dataset_summary.json", "archived", now),
    )
    conn.execute(
        "INSERT INTO dataset_renditions VALUES (?, ?, ?, ?, ?, ?)",
        ("rendition-a-crop", "asset-a", '{"x":0,"y":0,"w":512,"h":512}', "fixture caption", "manual_fixture", "archive/a.jpg"),
    )
    conn.execute(
        "INSERT INTO dataset_memberships VALUES (?, ?, ?, ?)",
        ("dataset-training-v1", "rendition-a-crop", "identity coverage", "included"),
    )
    conn.execute(
        "INSERT INTO caption_versions VALUES (?, ?, ?, ?, ?, ?)",
        ("caption-h-old", "asset-h", "GPT: a studio portrait, detailed", "old_gpt_prefix", "sidecar_txt", now),
    )
    conn.execute(
        "INSERT INTO training_runs VALUES (?, ?, ?, ?, ?)",
        ("train-1", "dataset-training-v1", "fixture-lora", "complete", now),
    )
    conn.execute(
        "INSERT INTO api_operations VALUES (?, ?, ?, ?, ?, ?)",
        ("op-dry-run", "bulk_tag_preview", 1, "fixture", "previewed", now),
    )
    conn.execute(
        "INSERT INTO operation_previews VALUES (?, ?, ?, ?)",
        (1, "op-dry-run", "asset-a", '{"would_change": false}'),
    )
    conn.executemany(
        "INSERT INTO asset_events VALUES (?, ?, ?, ?, ?)",
        [
            (1, "asset-a", "rename_within_root", "fixture", now),
            (2, "asset-d", "move_erome1_to_erome2", "fixture", now),
            (3, "asset-h", "archived_member_missing_source", "fixture", now),
        ],
    )

    file_rows = [
        (101, r"G:\photo_data\working_sets\ig\joialexandri\img_001.jpg", "ig", "identity_registry", 10, "IG", r"joialexandri\img_001.jpg", "joialexandri", "joialexandri", "img_001.jpg", "img_001", ".jpg", 120000, 1, 1200, 900, 1080000, 1710000000000, now, now, now, 0, 0, 0, 0, 0, None, "face_found", 1, 0.98, 0.22, 0.94, 0, now),
        (102, r"G:\photo_data\working_sets\ig\joialexandri\img_001_copy.jpg", "ig", "identity_registry", 10, "IG", r"joialexandri\img_001_copy.jpg", "joialexandri", "joialexandri", "img_001_copy.jpg", "img_001_copy", ".jpg", 120000, 1, 1200, 900, 1080000, 1710000001000, now, now, now, 0, 0, 0, 0, 0, None, "face_found", 1, 0.97, 0.21, 0.93, 0, now),
        (103, r"G:\photo_data\working_sets\ig\othermodel\portrait.jpg", "ig", "identity_registry", 10, "IG", r"othermodel\portrait.jpg", "othermodel", "othermodel", "portrait.jpg", "portrait", ".jpg", 98000, 1, 900, 900, 810000, 1710000002000, now, now, now, 0, 0, 0, 0, 0, None, "face_found", 1, 0.95, 0.18, 0.91, 0, now),
        (104, r"G:\photo_data\working_sets\new_set\2 erome 2\promoted\candidate.jpg", "erome2", "active_candidate_mine", 30, "EroMe 2", r"promoted\candidate.jpg", "promoted", "promoted", "candidate.jpg", "candidate", ".jpg", 88000, 1, 640, 640, 409600, None, now, now, now, 0, 0, 0, 0, 0, None, "face_found", 1, 0.93, 0.2, 0.9, 0, now),
        (105, r"G:\photo_data\working_sets\ig\unicode\naive_ñ_face.jpg", "ig", "identity_registry", 10, "IG", r"unicode\naive_ñ_face.jpg", "unicode", "unicode", "naive_ñ_face.jpg", "naive_ñ_face", ".jpg", 111000, 1, 800, 1200, 960000, 1710000003000, now, now, now, 0, 0, 0, 0, 0, None, "face_found", 1, 0.96, 0.19, 0.9, 0, now),
        (106, r"G:\photo_data\working_sets\ig\bad\broken.jpg", "ig", "identity_registry", 10, "IG", r"bad\broken.jpg", "bad", "bad", "broken.jpg", "broken", ".jpg", 4, 1, None, None, None, None, now, now, now, 0, 1, 0, 0, 0, "UnidentifiedImageError: cannot identify image file", "read_error", 0, None, None, None, 0, now),
        (107, r"G:\photo_data\working_sets\ig\noface\landscape.jpg", "ig", "identity_registry", 10, "IG", r"noface\landscape.jpg", "noface", "noface", "landscape.jpg", "landscape", ".jpg", 90000, 1, 700, 700, 490000, None, now, now, now, 0, 0, 0, 0, 0, None, "no_face", 0, None, None, None, 0, now),
        (108, r"G:\photo_data\working_sets\big_dataset_good_Copy\captioned\image_001.jpg", "big_dataset_good_Copy", "captioned_unembedded", 50, "dataset", r"captioned\image_001.jpg", "captioned", "captioned", "image_001.jpg", "image_001", ".jpg", 130000, 1, 1024, 1024, 1048576, None, now, now, now, 0, 0, 0, 1, 0, None, None, None, None, None, None, None, None),
        (109, r"G:\photo_data\working_sets\ig\joialexandri\manual_same_identity.jpg", "ig", "identity_registry", 10, "IG", r"joialexandri\manual_same_identity.jpg", "joialexandri", "joialexandri", "manual_same_identity.jpg", "manual_same_identity", ".jpg", 122000, 1, 1200, 900, 1080000, 1710000004000, now, now, now, 0, 0, 0, 0, 0, None, "face_found", 1, 0.99, 0.23, 0.95, 0, now),
        (110, r"G:\photo_data\working_sets\new_set\decided\wm\watermark_candidate.jpg", "decided", "curated", 40, "decided", r"wm\watermark_candidate.jpg", "wm", "wm", "watermark_candidate.jpg", "watermark_candidate", ".jpg", 124000, 1, 1200, 900, 1080000, None, now, now, now, 0, 0, 0, 0, 0, None, "face_found", 1, 0.9, 0.2, 0.88, 0, now),
        (111, r"G:\photo_data\working_sets\ig\bad\phone_photo.heic", "ig", "identity_registry", 10, "IG", r"bad\phone_photo.heic", "bad", "bad", "phone_photo.heic", "phone_photo", ".heic", 8, 1, None, None, None, None, now, now, now, 0, 1, 0, 0, 0, "HEIC decoder not available", "read_error", 0, None, None, None, 0, now),
        (112, r"G:\photo_data\working_sets\ig\othermodel\malformed_embedding.jpg", "ig", "identity_registry", 10, "IG", r"othermodel\malformed_embedding.jpg", "othermodel", "othermodel", "malformed_embedding.jpg", "malformed_embedding", ".jpg", 98000, 1, 900, 900, 810000, 1710000005000, now, now, now, 0, 0, 0, 0, 0, None, "face_found", 1, 0.8, 0.1, 0.8, 0, now),
        (113, r"G:\photo_data\working_sets\ig\othermodel\other_model.jpg", "ig", "identity_registry", 10, "IG", r"othermodel\other_model.jpg", "othermodel", "othermodel", "other_model.jpg", "other_model", ".jpg", 98000, 1, 900, 900, 810000, 1710000006000, now, now, now, 0, 0, 0, 0, 0, None, "face_found", 1, 0.8, 0.1, 0.8, 0, now),
        (114, r"G:\photo_data\working_sets\new_set\2 erome 2\promoted\img_001_duplicate.jpg", "erome2", "active_candidate_mine", 30, "EroMe 2", r"promoted\img_001_duplicate.jpg", "promoted", "promoted", "img_001_duplicate.jpg", "img_001_duplicate", ".jpg", 122000, 1, 1200, 900, 1080000, None, now, now, now, 0, 0, 0, 0, 0, None, "face_found", 1, 0.96, 0.2, 0.91, 0, now),
    ]
    conn.executemany("INSERT INTO files VALUES (" + ",".join("?" for _ in range(34)) + ")", file_rows)

    face_rows = [
        (101, "buffalo_l", f32_blob([1.0, 0.0, 0.0, 0.0]), 4, "[10,20,210,320]", 1, 0.98, 0.22, 0.94, 0, now, "face_found", None),
        (102, "buffalo_l", f32_blob([1.0, 0.0, 0.0, 0.0]), 4, "[11,20,211,320]", 1, 0.97, 0.21, 0.93, 0, now, "face_found", None),
        (103, "buffalo_l", f32_blob([0.8, 0.6, 0.0, 0.0]), 4, "[20,20,200,300]", 1, 0.95, 0.18, 0.91, 0, now, "face_found", None),
        (104, "buffalo_l", f32_blob([0.0, 1.0, 0.0, 0.0]), 4, "[15,18,180,260]", 1, 0.93, 0.2, 0.9, 0, now, "face_found", None),
        (105, "buffalo_l", f32_blob([0.99, 0.05, 0.0, 0.0]), 4, "[30,30,230,330]", 1, 0.96, 0.19, 0.9, 0, now, "face_found", None),
        (106, "buffalo_l", None, 4, None, 0, None, None, None, 0, now, "read_error", "Could not read/decode image"),
        (107, "buffalo_l", None, 4, None, 0, None, None, None, 0, now, "no_face", None),
        (109, "buffalo_l", f32_blob([0.98, 0.02, 0.0, 0.0]), 4, "[12,20,212,320]", 1, 0.99, 0.23, 0.95, 0, now, "face_found", None),
        (110, "buffalo_l", f32_blob([0.7, 0.7, 0.0, 0.0]), 4, "[12,20,212,320]", 1, 0.9, 0.2, 0.88, 0, now, "face_found", None),
        (111, "buffalo_l", None, 4, None, 0, None, None, None, 0, now, "read_error", "HEIC decoder not available"),
        (112, "buffalo_l", f32_blob([1.0, 0.0]), 4, "[12,20,212,320]", 1, 0.8, 0.1, 0.8, 0, now, "face_found", None),
        (113, "buffalo_l_alt", f32_blob([1.0, 0.0, 0.0, 0.0]), 4, "[12,20,212,320]", 1, 0.8, 0.1, 0.8, 0, now, "face_found", None),
        (114, "buffalo_l", f32_blob([0.97, 0.03, 0.0, 0.0]), 4, "[14,22,214,322]", 1, 0.96, 0.2, 0.91, 0, now, "face_found", None),
    ]
    conn.executemany("INSERT INTO face_embeddings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", face_rows)
    conn.executemany(
        "INSERT INTO identity_centroids VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(1, 1, "joialexandri", "mean_unit_norm_v1", "buffalo_l", 4, f32_blob([1.0, 0.0, 0.0, 0.0]), 2, now)],
    )
    conn.executemany(
        "INSERT INTO identities VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (1, "person", "ig_folder", "joialexandri", "ig", "joialexandri", "active", 2, "fixture identity", now, now),
            (2, "person", "ig_folder", "othermodel", "ig", "othermodel", "active", 1, "fixture identity", now, now),
        ],
    )
    conn.executemany(
        "INSERT INTO identity_aliases VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(1, 1, "joialexandri", "handle", "ig", "joialexandri", 1.0, now, now, now, now)],
    )
    conn.executemany(
        "INSERT INTO file_identity_links VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (1, 101, 1, "manual_confirmed", "manual", 1.0, 0.99, "fixture confirmed", now, now),
            (2, 109, 1, "manual_confirmed", "manual", 1.0, 0.98, "fixture confirmed", now, now),
            (3, 103, 2, "model_candidate", "face_match", 0.76, 0.76, "fixture suggested", now, now),
        ],
    )
    conn.executemany(
        "INSERT INTO face_identity_matches VALUES (" + ",".join("?" for _ in range(25)) + ")",
        [
            (1, 103, "ig", r"othermodel\portrait.jpg", "othermodel", "buffalo_l", "mean_unit_norm_v1", now, 2, 1, "othermodel", "othermodel", 0.76, 1, 0.2, 0.76, 0.56, 0.95, 0.18, 0, "possible", "unreviewed", now, now, "ig:othermodel"),
        ],
    )
    conn.execute(
        "INSERT INTO asset_families VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (1, "exact_copy", "sha256:sha-a", 101, 3, 362000, now, now),
    )
    conn.executemany(
        "INSERT INTO asset_family_members VALUES (?, ?, ?, ?, ?)",
        [(1, 1, 101, "representative", now), (2, 1, 102, "duplicate", now), (3, 1, 114, "duplicate_cross_root", now)],
    )
    conn.execute(
        "INSERT INTO perceptual_duplicate_candidates VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (1, 101, 110, 4, 6, 0.01, 1.0, "watermark_removed_candidate", 0.71, "unreviewed", now, now),
    )
    conn.executemany(
        "INSERT INTO image_embeddings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (106, "google/siglip2-so400m-patch14-384", "full_image", None, 1152, "read_error", "UnidentifiedImageError", "ig", file_rows[5][1], None, None, None, now),
            (111, "google/siglip2-so400m-patch14-384", "full_image", None, 1152, "read_error", "HEIC decoder not available", "ig", file_rows[10][1], None, None, None, now),
        ],
    )
    conn.executemany(
        "INSERT INTO file_visual_embeddings VALUES (" + ",".join("?" for _ in range(24)) + ")",
        [
            (106, "full_image", "facebook/dinov3-vitl16-pretrain-lvd1689m", "fixture_dino_v1", "facebook/dinov3", "fixture", "AutoImageProcessor", "{}", "pil_exif_transpose", "384_square", "pooler", "l2", "float32", 1024, "float32", None, 1, 4, 1, "read_error", "UnidentifiedImageError", now, now, now),
            (111, "full_image", "facebook/dinov3-vitl16-pretrain-lvd1689m", "fixture_dino_v1", "facebook/dinov3", "fixture", "AutoImageProcessor", "{}", "pil_exif_transpose", "384_square", "pooler", "l2", "float32", 1024, "float32", None, 1, 8, 1, "read_error", "HEIC decoder not available", now, now, now),
        ],
    )
    conn.executemany(
        "INSERT INTO person_pose_file_runs VALUES (" + ",".join("?" for _ in range(23)) + ")",
        [
            (106, "fixture", "yolo", "v1", "repo", "dwpose", "v1", "repo", "pil", None, None, 4, 1, None, None, 0, None, None, "read_error", "UnidentifiedImageError", now, now, now),
            (111, "fixture", "yolo", "v1", "repo", "dwpose", "v1", "repo", "pil", None, None, 8, 1, None, None, 0, None, None, "read_error", "HEIC decoder not available", now, now, now),
        ],
    )
    conn.executemany(
        "INSERT INTO perceptual_hashes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (1, 106, "phash64", None, 64, None, None, None, 4, 1, now, "decode_error", "UnidentifiedImageError", "fixture"),
            (2, 106, "dhash64", None, 64, None, None, None, 4, 1, now, "decode_error", "UnidentifiedImageError", "fixture"),
            (3, 111, "phash64", None, 64, None, None, None, 8, 1, now, "decode_error", "HEIC decoder not available", "fixture"),
            (4, 111, "dhash64", None, 64, None, None, None, 8, 1, now, "decode_error", "HEIC decoder not available", "fixture"),
        ],
    )
    conn.executemany(
        "INSERT INTO image_tags VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (1, 110, "wm", "watermark_present_candidate", "watermark", "folder", 0.3, 0, now, now),
            (2, 101, "portrait", "portrait", "content", "folder", 0.4, 0, now, now),
            (3, 101, "manual favorite", "favorite", "curation", "manual", 1.0, 1, now, now),
        ],
    )
    conn.execute(
        "INSERT INTO path_role_rules VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (1, "big_dataset_good_Copy", "", "training_dataset_candidate", "fixture_training", None, 0, 0, "fixture hint only", 1, now, now),
    )
    conn.execute(
        "INSERT INTO aliases VALUES (?, ?, ?, ?, ?)",
        (1, "joialexandri", "folder", "ig", "joialexandri"),
    )
    conn.execute(
        "INSERT INTO tombstones VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (1, "ig", r"removed\old_post.jpg", "sha-tombstone", "phash-tombstone", "joialexandri", "media123", "manual prune", now, "active"),
    )
    conn.execute(
        "INSERT INTO scan_runs VALUES (?, ?, ?, ?, ?, ?)",
        (1, "ig", now, None, "interrupted", "fixture interrupted scan"),
    )


if __name__ == "__main__":
    main()

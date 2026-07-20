from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from library_manager.db.readonly import ReadOnlySQLite


AUTHORITATIVE_PERSON_LINK_COMBINATIONS: tuple[tuple[str, str], ...] = (
    ("manual", "manual_confirmed"),
    ("ig_parent_folder", "home_folder_member"),
)


@dataclass(frozen=True)
class PersonEvidenceAvailability:
    available: bool
    reason: str | None = None


def normalize_identity_evidence_value(value: object) -> str:
    return str(value or "").strip().lower()


def is_authoritative_person_link(source: object, link_type: object) -> bool:
    return (
        normalize_identity_evidence_value(source),
        normalize_identity_evidence_value(link_type),
    ) in AUTHORITATIVE_PERSON_LINK_COMBINATIONS


def authoritative_person_link_sql(alias: str = "fil") -> tuple[str, tuple[str, ...]]:
    clauses: list[str] = []
    params: list[str] = []
    for source, link_type in AUTHORITATIVE_PERSON_LINK_COMBINATIONS:
        clauses.append(
            f"(LOWER(TRIM(COALESCE({alias}.source, ''))) = ? "
            f"AND LOWER(TRIM(COALESCE({alias}.link_type, ''))) = ?)"
        )
        params.extend((source, link_type))
    return f"({' OR '.join(clauses)})", tuple(params)


def authoritative_person_evidence_availability(db: ReadOnlySQLite) -> PersonEvidenceAvailability:
    policy_sql, policy_params = authoritative_person_link_sql("fil")
    try:
        row = db.fetch_one(
            f"""
            SELECT 1 AS present
            FROM file_identity_links fil
            JOIN identities i ON i.identity_id = fil.identity_id
            WHERE LOWER(TRIM(COALESCE(i.identity_type, ''))) = 'person'
              AND TRIM(COALESCE(i.canonical_label, '')) <> ''
              AND {policy_sql}
            LIMIT 1
            """,
            policy_params,
        )
    except Exception:
        return PersonEvidenceAvailability(
            available=False,
            reason="Authoritative canonical person identity evidence could not be read safely.",
        )
    if row is None:
        return PersonEvidenceAvailability(
            available=False,
            reason="No recognized authoritative canonical person identity links are available in this profile.",
        )
    return PersonEvidenceAvailability(available=True)


def authoritative_person_evidence_for_files(
    db: ReadOnlySQLite,
    file_ids: Sequence[int],
    *,
    chunk_size: int = 400,
) -> dict[int, dict[int, str]]:
    normalized_file_ids = sorted({int(file_id) for file_id in file_ids})
    evidence: dict[int, dict[int, str]] = {}
    policy_sql, policy_params = authoritative_person_link_sql("fil")
    for start in range(0, len(normalized_file_ids), max(1, int(chunk_size))):
        chunk = normalized_file_ids[start : start + max(1, int(chunk_size))]
        placeholders = ",".join("?" for _ in chunk)
        rows = db.fetch_all(
            f"""
            SELECT fil.file_id, fil.identity_id, i.canonical_label
            FROM file_identity_links fil
            JOIN identities i ON i.identity_id = fil.identity_id
            WHERE fil.file_id IN ({placeholders})
              AND LOWER(TRIM(COALESCE(i.identity_type, ''))) = 'person'
              AND TRIM(COALESCE(i.canonical_label, '')) <> ''
              AND {policy_sql}
            ORDER BY fil.file_id, fil.identity_id
            """,
            [*chunk, *policy_params],
        )
        for row in rows:
            evidence.setdefault(int(row["file_id"]), {})[int(row["identity_id"])] = str(row["canonical_label"])
    return evidence

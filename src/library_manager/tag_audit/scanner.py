from __future__ import annotations

from dataclasses import asdict, dataclass, field
import fnmatch
import json
from pathlib import Path
import sqlite3
from typing import Any, Iterable, Iterator, Sequence

from library_manager.db.query_limits import clamp_limit, clamp_offset
from library_manager.db.readonly import ReadOnlySQLite

from .proposals import CandidateItem, EvidenceItem, ProposalItem, build_candidate, run_key_for_profile
from .reports import write_run_reports
from .rules import AuditProfile, get_profile, match_patterns
from .schema import (
    execute_audit_write,
    json_dumps,
    quarantine_legacy_tag_audit_production_write,
    require_legacy_tag_audit_write_acknowledgement,
    tag_audit_tables_exist,
    utc_now,
)


@dataclass(frozen=True)
class AuditRunOptions:
    db_path: str | Path
    profile: str
    dry_run: bool = True
    write_proposals: bool = False
    limit: int | None = None
    resume_run_key: str | None = None
    include_roots: tuple[str, ...] = ()
    exclude_roots: tuple[str, ...] = ()
    include_folder_patterns: tuple[str, ...] = ()
    exclude_folder_patterns: tuple[str, ...] = ()
    review_weak_folders: bool = False
    export_html: bool = False
    export_csv: bool = False
    export_json: bool = False
    output_root: str | Path = Path("reports") / "tag_audit"

    def resolved_filters(self, profile: AuditProfile) -> dict[str, tuple[str, ...]]:
        include_roots = self.include_roots or profile.default_include_roots
        exclude_roots = tuple(dict.fromkeys([*profile.default_exclude_roots, *self.exclude_roots]))
        return {
            "include_roots": tuple(include_roots),
            "exclude_roots": exclude_roots,
            "include_folder_patterns": self.include_folder_patterns,
            "exclude_folder_patterns": self.exclude_folder_patterns,
        }

    def to_config(self, profile: AuditProfile) -> dict[str, Any]:
        filters = self.resolved_filters(profile)
        return {
            "db_path": str(self.db_path),
            "profile": self.profile,
            "dry_run": self.dry_run,
            "write_proposals": self.write_proposals,
            "limit": self.limit,
            "resume_run_key": self.resume_run_key,
            "review_weak_folders": self.review_weak_folders,
            "exports": {
                "html": self.export_html,
                "csv": self.export_csv,
                "json": self.export_json,
            },
            **filters,
        }


@dataclass(frozen=True)
class AuditRunResult:
    run_key: str
    profile: str
    mode: str
    dry_run: bool
    database_written: bool
    candidate_count: int
    proposal_count: int
    error_count: int
    report_paths: dict[str, str] = field(default_factory=dict)
    candidates: tuple[CandidateItem, ...] = ()

    def to_dict(self, include_candidates: bool = False) -> dict[str, Any]:
        payload = asdict(self)
        if include_candidates:
            payload["candidates"] = [candidate.to_dict() for candidate in self.candidates]
        else:
            payload.pop("candidates", None)
        return payload


class TagAuditStore:
    def __init__(self, db_path: str | Path):
        quarantine_legacy_tag_audit_production_write(db_path)
        require_legacy_tag_audit_write_acknowledgement()
        self.db_path = Path(db_path)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        if not tag_audit_tables_exist(self.conn):
            self.conn.close()
            raise RuntimeError("tag_audit_* tables are not installed. Run tools/setup_tag_audit_tables.py --apply first.")

    def close(self) -> None:
        self.conn.close()

    def seed_rules(self, profile: AuditProfile) -> None:
        now = utc_now()
        for rule in profile.rules:
            record = rule.to_record()
            execute_audit_write(
                self.conn,
                """
                INSERT OR IGNORE INTO tag_audit_rules (
                    rule_key, rule_version, enabled, priority, rule_type,
                    include_roots_json, exclude_roots_json,
                    include_path_patterns_json, exclude_path_patterns_json,
                    imply_tags_json, exclude_tags_json, weak_patterns_json,
                    description, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["rule_key"],
                    record["rule_version"],
                    record["enabled"],
                    record["priority"],
                    record["rule_type"],
                    json_dumps(record["include_roots_json"]),
                    json_dumps(record["exclude_roots_json"]),
                    json_dumps(record["include_path_patterns_json"]),
                    json_dumps(record["exclude_path_patterns_json"]),
                    json_dumps(record["imply_tags_json"]),
                    json_dumps(record["exclude_tags_json"]),
                    json_dumps(record["weak_patterns_json"]),
                    record["description"],
                    now,
                    None,
                ),
            )

    def start_run(self, run_key: str, profile: AuditProfile, options: AuditRunOptions) -> int:
        existing = self.conn.execute(
            "SELECT tag_audit_run_id FROM tag_audit_runs WHERE run_key = ?",
            (run_key,),
        ).fetchone()
        filters = options.resolved_filters(profile)
        config_json = json_dumps({"profile": profile.to_config(), "options": options.to_config(profile)})
        root_filter_json = json_dumps({"include": filters["include_roots"], "exclude": filters["exclude_roots"]})
        mode = "write_proposals"
        if existing:
            run_id = int(existing["tag_audit_run_id"])
            execute_audit_write(
                self.conn,
                "UPDATE tag_audit_runs SET status=?, mode=?, config_json=?, notes=? WHERE tag_audit_run_id=?",
                ("running", mode, config_json, "resumed proposal run", run_id),
            )
            self.conn.commit()
            return run_id
        execute_audit_write(
            self.conn,
            """
            INSERT INTO tag_audit_runs (
                run_key, started_at, status, mode, db_path, config_json, root_filter_json,
                include_roots_json, exclude_roots_json, include_folder_patterns_json,
                exclude_folder_patterns_json, notes
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_key,
                utc_now(),
                "running",
                mode,
                str(options.db_path),
                config_json,
                root_filter_json,
                json_dumps(filters["include_roots"]),
                json_dumps(filters["exclude_roots"]),
                json_dumps(filters["include_folder_patterns"]),
                json_dumps(filters["exclude_folder_patterns"]),
                "metadata-only Tag Gap Auditor run",
            ),
        )
        self.conn.commit()
        return int(self.conn.execute("SELECT last_insert_rowid()").fetchone()[0])

    def insert_candidate(self, run_id: int, candidate: CandidateItem) -> bool:
        existing = self.conn.execute(
            """
            SELECT tag_audit_candidate_id
            FROM tag_audit_candidates
            WHERE tag_audit_run_id = ?
              AND COALESCE(file_id, -1) = COALESCE(?, -1)
              AND candidate_type = ?
              AND COALESCE(reason, '') = COALESCE(?, '')
            """,
            (run_id, candidate.file_id, candidate.candidate_type, candidate.reason),
        ).fetchone()
        if existing:
            return False
        execute_audit_write(
            self.conn,
            """
            INSERT INTO tag_audit_candidates (
                tag_audit_run_id, file_id, logical_root, relative_path, absolute_path,
                folder_path, filename, existing_tags_json, existing_aliases_json,
                existing_caption_summary, candidate_type, confidence_hint, status, reason, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                candidate.file_id,
                candidate.logical_root,
                candidate.relative_path,
                candidate.absolute_path,
                candidate.folder_path,
                candidate.filename,
                json_dumps(list(candidate.existing_tags)),
                json_dumps(list(candidate.existing_aliases)),
                candidate.existing_caption_summary,
                candidate.candidate_type,
                candidate.confidence_hint,
                candidate.status,
                candidate.reason,
                utc_now(),
            ),
        )
        candidate_id = int(self.conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        for evidence in candidate.evidence:
            execute_audit_write(
                self.conn,
                """
                INSERT INTO tag_audit_evidence (
                    tag_audit_run_id, tag_audit_candidate_id, file_id, evidence_type,
                    evidence_key, evidence_value, source_table, source_column, source_path,
                    strength, notes, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    candidate_id,
                    candidate.file_id,
                    evidence.evidence_type,
                    evidence.evidence_key,
                    evidence.evidence_value,
                    evidence.source_table,
                    evidence.source_column,
                    evidence.source_path,
                    evidence.strength,
                    evidence.notes,
                    utc_now(),
                ),
            )
        for proposal in candidate.proposals:
            execute_audit_write(
                self.conn,
                """
                INSERT INTO tag_audit_proposals (
                    tag_audit_run_id, tag_audit_candidate_id, file_id, operation,
                    tag_namespace, tag_value, normalized_tag_value, confidence,
                    confidence_label, review_status, auto_apply_allowed, reason,
                    evidence_json, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    candidate_id,
                    candidate.file_id,
                    proposal.operation,
                    proposal.tag_namespace,
                    proposal.tag_value,
                    proposal.normalized_tag_value,
                    proposal.confidence,
                    proposal.confidence_label,
                    "pending",
                    proposal.auto_apply_allowed,
                    proposal.reason,
                    json_dumps([item.to_dict() for item in proposal.evidence]),
                    utc_now(),
                ),
            )
        self.conn.commit()
        return True

    def insert_export(self, run_id: int, export_type: str, export_path: str, row_count: int, notes: str | None = None) -> None:
        execute_audit_write(
            self.conn,
            """
            INSERT INTO tag_audit_exports (tag_audit_run_id, export_type, export_path, row_count, created_at, notes)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (run_id, export_type, export_path, row_count, utc_now(), notes),
        )
        self.conn.commit()

    def finish_run(self, run_id: int, *, error_count: int = 0) -> tuple[int, int]:
        candidate_count = int(
            self.conn.execute(
                "SELECT COUNT(*) FROM tag_audit_candidates WHERE tag_audit_run_id = ?",
                (run_id,),
            ).fetchone()[0]
        )
        proposal_count = int(
            self.conn.execute(
                "SELECT COUNT(*) FROM tag_audit_proposals WHERE tag_audit_run_id = ?",
                (run_id,),
            ).fetchone()[0]
        )
        execute_audit_write(
            self.conn,
            """
            UPDATE tag_audit_runs
            SET finished_at=?, status=?, candidate_count=?, proposal_count=?, error_count=?
            WHERE tag_audit_run_id=?
            """,
            (utc_now(), "finished", candidate_count, proposal_count, error_count, run_id),
        )
        self.conn.commit()
        return candidate_count, proposal_count


def run_tag_gap_audit(options: AuditRunOptions) -> AuditRunResult:
    if options.dry_run and options.write_proposals:
        raise ValueError("--dry-run and --write-proposals are mutually exclusive")
    if options.write_proposals:
        quarantine_legacy_tag_audit_production_write(options.db_path)
        require_legacy_tag_audit_write_acknowledgement()
    profile = get_profile(options.profile)
    run_key = options.resume_run_key or run_key_for_profile(profile.profile_key)
    dry_run = not options.write_proposals
    db = ReadOnlySQLite(options.db_path, query_timeout_ms=120_000)
    candidates: list[CandidateItem] = []
    error_count = 0
    store: TagAuditStore | None = None
    run_id: int | None = None

    if options.write_proposals:
        store = TagAuditStore(options.db_path)
        store.seed_rules(profile)
        run_id = store.start_run(run_key, profile, options)

    try:
        for row in iter_metadata_rows(db, options, profile):
            try:
                candidate = build_candidate(row, profile)
            except Exception:
                error_count += 1
                continue
            if candidate is None:
                continue
            if _is_weak_only(candidate) and not options.review_weak_folders:
                continue
            candidates.append(candidate)
            if store and run_id is not None:
                store.insert_candidate(run_id, candidate)
    finally:
        if store:
            store.conn.commit()

    output_dir = Path(options.output_root) / run_key
    report_paths: dict[str, Path] = {}
    if options.export_html or options.export_csv or options.export_json:
        report_paths = write_run_reports(
            candidates,
            output_dir,
            run_key=run_key,
            export_html=options.export_html,
            export_csv=options.export_csv,
            export_json=options.export_json,
        )
    elif candidates:
        report_paths = write_run_reports(candidates, output_dir, run_key=run_key)

    if store and run_id is not None:
        for export_type, path in report_paths.items():
            store.insert_export(run_id, export_type, str(path), _row_count_for_export(export_type, candidates))
        candidate_count, proposal_count = store.finish_run(run_id, error_count=error_count)
        store.close()
    else:
        candidate_count = len(candidates)
        proposal_count = sum(len(candidate.proposals) for candidate in candidates)

    return AuditRunResult(
        run_key=run_key,
        profile=profile.profile_key,
        mode="write_proposals" if options.write_proposals else "dry_run",
        dry_run=dry_run,
        database_written=bool(options.write_proposals),
        candidate_count=candidate_count,
        proposal_count=proposal_count,
        error_count=error_count,
        report_paths={key: str(value) for key, value in report_paths.items()},
        candidates=tuple(candidates),
    )


def iter_metadata_rows(db: ReadOnlySQLite, options: AuditRunOptions, profile: AuditProfile) -> Iterator[dict[str, Any]]:
    if not db.table_exists("files"):
        return
    filters = options.resolved_filters(profile)
    params: list[Any] = []
    where: list[str] = []
    if filters["include_roots"]:
        placeholders = ",".join("?" for _ in filters["include_roots"])
        where.append(f"root_name IN ({placeholders})")
        params.extend(filters["include_roots"])
    if filters["exclude_roots"]:
        placeholders = ",".join("?" for _ in filters["exclude_roots"])
        where.append(f"root_name NOT IN ({placeholders})")
        params.extend(filters["exclude_roots"])
    where_sql = "WHERE " + " AND ".join(where) if where else ""
    limit_sql = "LIMIT ?" if options.limit is not None else ""
    if options.limit is not None:
        params.append(max(1, int(options.limit)))
    sql = f"""
        SELECT file_id, root_name AS logical_root, relative_path, path AS absolute_path,
               parent_folder AS folder_path, filename
        FROM files
        {where_sql}
        ORDER BY file_id
        {limit_sql}
    """
    batch: list[dict[str, Any]] = []
    for row in db.iter_all(sql, params, batch_size=1000):
        if not _folder_pattern_allowed(row, filters["include_folder_patterns"], filters["exclude_folder_patterns"]):
            continue
        batch.append(row)
        if len(batch) >= 500:
            yield from _enrich_rows(db, batch)
            batch = []
    if batch:
        yield from _enrich_rows(db, batch)


def load_run_candidates(db: ReadOnlySQLite, run_key: str) -> list[CandidateItem]:
    run = get_tag_audit_run(db, run_key)
    if not run:
        return []
    run_id = int(run["tag_audit_run_id"])
    candidate_rows = db.fetch_all(
        """
        SELECT *
        FROM tag_audit_candidates
        WHERE tag_audit_run_id = ?
        ORDER BY tag_audit_candidate_id
        """,
        (run_id,),
    )
    evidence_rows = _group_by_candidate(
        db.fetch_all(
            """
            SELECT *
            FROM tag_audit_evidence
            WHERE tag_audit_run_id = ?
            ORDER BY tag_audit_evidence_id
            """,
            (run_id,),
        )
    )
    proposal_rows = _group_by_candidate(
        db.fetch_all(
            """
            SELECT *
            FROM tag_audit_proposals
            WHERE tag_audit_run_id = ?
            ORDER BY tag_audit_proposal_id
            """,
            (run_id,),
        )
    )
    candidates: list[CandidateItem] = []
    for row in candidate_rows:
        candidate_id = int(row["tag_audit_candidate_id"])
        evidence = tuple(_evidence_from_row(item) for item in evidence_rows.get(candidate_id, []))
        proposals = tuple(_proposal_from_row(item) for item in proposal_rows.get(candidate_id, []))
        candidates.append(
            CandidateItem(
                file_id=row.get("file_id"),
                logical_root=row.get("logical_root"),
                relative_path=row.get("relative_path"),
                absolute_path=row.get("absolute_path"),
                folder_path=row.get("folder_path"),
                filename=row.get("filename"),
                existing_tags=tuple(json.loads(row.get("existing_tags_json") or "[]")),
                existing_aliases=tuple(json.loads(row.get("existing_aliases_json") or "[]")),
                existing_caption_summary=row.get("existing_caption_summary"),
                candidate_type=row.get("candidate_type") or "metadata_tag_gap",
                confidence_hint=row.get("confidence_hint"),
                status=row.get("status") or "pending",
                reason=row.get("reason") or "",
                evidence=evidence,
                proposals=proposals,
            )
        )
    return candidates


def list_tag_audit_runs(db: ReadOnlySQLite, limit: int | None = None, offset: int | None = None) -> dict[str, Any]:
    limit_value = clamp_limit(limit)
    offset_value = clamp_offset(offset)
    if not db.table_exists("tag_audit_runs"):
        return {"table_exists": False, "limit": limit_value, "offset": offset_value, "items": []}
    rows = db.fetch_all(
        """
        SELECT *
        FROM tag_audit_runs
        ORDER BY started_at DESC, tag_audit_run_id DESC
        LIMIT ? OFFSET ?
        """,
        (limit_value, offset_value),
    )
    return {"table_exists": True, "limit": limit_value, "offset": offset_value, "items": rows}


def get_tag_audit_run(db: ReadOnlySQLite, run_key: str) -> dict[str, Any] | None:
    if not db.table_exists("tag_audit_runs"):
        return None
    return db.fetch_one("SELECT * FROM tag_audit_runs WHERE run_key = ?", (run_key,))


def list_tag_audit_candidates(db: ReadOnlySQLite, run_key: str, limit: int | None = None, offset: int | None = None) -> dict[str, Any]:
    return _list_run_rows(db, run_key, "tag_audit_candidates", "tag_audit_candidate_id", limit, offset)


def list_tag_audit_proposals(db: ReadOnlySQLite, run_key: str, limit: int | None = None, offset: int | None = None) -> dict[str, Any]:
    return _list_run_rows(db, run_key, "tag_audit_proposals", "tag_audit_proposal_id", limit, offset)


def list_tag_audit_evidence(db: ReadOnlySQLite, run_key: str, limit: int | None = None, offset: int | None = None) -> dict[str, Any]:
    return _list_run_rows(db, run_key, "tag_audit_evidence", "tag_audit_evidence_id", limit, offset)


def _list_run_rows(
    db: ReadOnlySQLite,
    run_key: str,
    table: str,
    order_column: str,
    limit: int | None,
    offset: int | None,
) -> dict[str, Any]:
    limit_value = clamp_limit(limit)
    offset_value = clamp_offset(offset)
    run = get_tag_audit_run(db, run_key)
    if not run:
        return {"run_exists": False, "limit": limit_value, "offset": offset_value, "items": []}
    rows = db.fetch_all(
        f"""
        SELECT *
        FROM {table}
        WHERE tag_audit_run_id = ?
        ORDER BY {order_column}
        LIMIT ? OFFSET ?
        """,
        (run["tag_audit_run_id"], limit_value, offset_value),
    )
    return {"run_exists": True, "limit": limit_value, "offset": offset_value, "items": rows}


def _enrich_rows(db: ReadOnlySQLite, rows: Sequence[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    ids = [int(row["file_id"]) for row in rows if row.get("file_id") is not None]
    tags = _load_image_tags(db, ids)
    aliases = _load_aliases(db, ids)
    captions = _load_captions(db, ids)
    for row in rows:
        file_id = int(row["file_id"])
        enriched = dict(row)
        enriched["existing_tags"] = tags.get(file_id, [])
        enriched["existing_aliases"] = aliases.get(file_id, [])
        enriched["existing_caption_summary"] = captions.get(file_id)
        yield enriched


def _load_image_tags(db: ReadOnlySQLite, file_ids: Sequence[int]) -> dict[int, list[str]]:
    if not file_ids or not db.table_exists("image_tags"):
        return {}
    placeholders = ",".join("?" for _ in file_ids)
    rows = db.fetch_all(
        f"""
        SELECT file_id, COALESCE(tag_norm, tag) AS tag_value
        FROM image_tags
        WHERE file_id IN ({placeholders})
        """,
        tuple(file_ids),
    )
    grouped: dict[int, list[str]] = {}
    for row in rows:
        grouped.setdefault(int(row["file_id"]), []).append(str(row["tag_value"]))
    return grouped


def _load_aliases(db: ReadOnlySQLite, file_ids: Sequence[int]) -> dict[int, list[str]]:
    if not file_ids or not db.table_exists("aliases"):
        return {}
    columns = _table_columns(db, "aliases")
    if "file_id" not in columns:
        return {}
    alias_column = "alias" if "alias" in columns else "alias_text" if "alias_text" in columns else None
    if alias_column is None:
        return {}
    placeholders = ",".join("?" for _ in file_ids)
    rows = db.fetch_all(
        f"""
        SELECT file_id, {alias_column} AS alias_value
        FROM aliases
        WHERE file_id IN ({placeholders})
        """,
        tuple(file_ids),
    )
    grouped: dict[int, list[str]] = {}
    for row in rows:
        value = row.get("alias_value")
        if value:
            grouped.setdefault(int(row["file_id"]), []).append(str(value))
    return grouped


def _load_captions(db: ReadOnlySQLite, file_ids: Sequence[int]) -> dict[int, str]:
    if not file_ids or not db.table_exists("caption_versions"):
        return {}
    columns = _table_columns(db, "caption_versions")
    if "file_id" not in columns or "caption_text" not in columns:
        return {}
    placeholders = ",".join("?" for _ in file_ids)
    rows = db.fetch_all(
        f"""
        SELECT file_id, caption_text
        FROM caption_versions
        WHERE file_id IN ({placeholders})
        """,
        tuple(file_ids),
    )
    grouped: dict[int, str] = {}
    for row in rows:
        value = str(row.get("caption_text") or "").strip()
        if value:
            grouped[int(row["file_id"])] = value[:500]
    return grouped


def _table_columns(db: ReadOnlySQLite, table: str) -> set[str]:
    return {str(row["name"]) for row in db.fetch_all(f"PRAGMA table_info({table})")}


def _folder_pattern_allowed(
    row: dict[str, Any],
    include_patterns: tuple[str, ...],
    exclude_patterns: tuple[str, ...],
) -> bool:
    text = " ".join(str(row.get(key) or "") for key in ("relative_path", "folder_path", "filename"))
    if include_patterns and not _matches_cli_patterns(text, include_patterns):
        return False
    if exclude_patterns and _matches_cli_patterns(text, exclude_patterns):
        return False
    return True


def _matches_cli_patterns(text: str, patterns: tuple[str, ...]) -> bool:
    lower = text.lower()
    for pattern in patterns:
        pattern_lower = pattern.lower()
        if "*" in pattern_lower or "?" in pattern_lower:
            if fnmatch.fnmatch(lower, pattern_lower):
                return True
        elif match_patterns(text, (pattern,)):
            return True
    return False


def _is_weak_only(candidate: CandidateItem) -> bool:
    return bool(candidate.evidence) and all(item.strength == "weak" for item in candidate.evidence)


def _row_count_for_export(export_type: str, candidates: Sequence[CandidateItem]) -> int:
    if export_type == "proposals_csv":
        return sum(len(candidate.proposals) for candidate in candidates)
    if export_type == "evidence_json":
        return sum(len(candidate.evidence) for candidate in candidates)
    return len(candidates)


def _group_by_candidate(rows: list[dict[str, Any]]) -> dict[int, list[dict[str, Any]]]:
    grouped: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        candidate_id = row.get("tag_audit_candidate_id")
        if candidate_id is not None:
            grouped.setdefault(int(candidate_id), []).append(row)
    return grouped


def _evidence_from_row(row: dict[str, Any]) -> EvidenceItem:
    return EvidenceItem(
        evidence_type=row["evidence_type"],
        evidence_key=row.get("evidence_key"),
        evidence_value=row.get("evidence_value"),
        source_table=row.get("source_table"),
        source_column=row.get("source_column"),
        source_path=row.get("source_path"),
        strength=row["strength"],
        notes=row.get("notes"),
    )


def _proposal_from_row(row: dict[str, Any]) -> ProposalItem:
    evidence_payload = json.loads(row.get("evidence_json") or "[]")
    evidence = tuple(
        EvidenceItem(
            evidence_type=item.get("evidence_type"),
            evidence_key=item.get("evidence_key"),
            evidence_value=item.get("evidence_value"),
            source_table=item.get("source_table"),
            source_column=item.get("source_column"),
            source_path=item.get("source_path"),
            strength=item.get("strength") or "medium",
            notes=item.get("notes"),
        )
        for item in evidence_payload
    )
    return ProposalItem(
        operation=row["operation"],
        tag_namespace=row.get("tag_namespace"),
        tag_value=row["tag_value"],
        normalized_tag_value=row.get("normalized_tag_value") or row["tag_value"],
        confidence=float(row.get("confidence") or 0.0),
        confidence_label=row.get("confidence_label") or "review",
        auto_apply_allowed=int(row.get("auto_apply_allowed") or 0),
        reason=row.get("reason") or "",
        evidence=evidence,
    )

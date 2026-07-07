from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

from .rules import (
    ASIAN_EVIDENCE_PATTERNS,
    BLACK_EVIDENCE_PATTERNS,
    BLASIAN_EVIDENCE_PATTERNS,
    MIXED_EVIDENCE_PATTERNS,
    WEAK_FOLDER_PATTERNS,
    AuditProfile,
    has_asian_tag,
    has_black_tag,
    match_patterns,
    normalize_tag,
)


ALLOWED_OPERATIONS = frozenset(
    {
        "suggest_add_tag",
        "suggest_remove_tag",
        "suggest_review",
        "suggest_contradiction_review",
    }
)


@dataclass(frozen=True)
class EvidenceItem:
    evidence_type: str
    evidence_key: str | None
    evidence_value: str | None
    source_table: str | None
    source_column: str | None
    source_path: str | None
    strength: str
    notes: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ProposalItem:
    operation: str
    tag_namespace: str | None
    tag_value: str
    normalized_tag_value: str
    confidence: float
    confidence_label: str
    auto_apply_allowed: int
    reason: str
    evidence: tuple[EvidenceItem, ...]

    def __post_init__(self) -> None:
        if self.operation not in ALLOWED_OPERATIONS:
            raise ValueError(f"Unsupported tag audit operation: {self.operation}")

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["evidence"] = [item.to_dict() for item in self.evidence]
        return payload


@dataclass(frozen=True)
class CandidateItem:
    file_id: int | None
    logical_root: str | None
    relative_path: str | None
    absolute_path: str | None
    folder_path: str | None
    filename: str | None
    existing_tags: tuple[str, ...]
    existing_aliases: tuple[str, ...] = ()
    existing_caption_summary: str | None = None
    candidate_type: str = "metadata_tag_gap"
    confidence_hint: float | None = None
    status: str = "pending"
    reason: str = ""
    evidence: tuple[EvidenceItem, ...] = ()
    proposals: tuple[ProposalItem, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["evidence"] = [item.to_dict() for item in self.evidence]
        payload["proposals"] = [item.to_dict() for item in self.proposals]
        return payload


def build_candidate(row: dict[str, Any], profile: AuditProfile) -> CandidateItem | None:
    profile_key = profile.profile_key
    existing_tags = _normalized_tags(row.get("existing_tags") or ())
    weak_matches = _weak_matches(row)

    if profile_key == "non_ig_black_metadata_gap":
        return _build_non_ig_black_candidate(row, existing_tags, weak_matches)
    if profile_key == "blasian_metadata_gap":
        return _build_blasian_candidate(row, existing_tags, weak_matches)
    if profile_key == "contradiction_review":
        return _build_contradiction_candidate(row, existing_tags, weak_matches)
    raise ValueError(f"Unsupported profile: {profile_key}")


def run_key_for_profile(profile_key: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    return f"taggap_{profile_key}_{stamp}"


def _build_non_ig_black_candidate(row: dict[str, Any], existing_tags: set[str], weak_matches: list[str]) -> CandidateItem | None:
    black_matches = _matches(row, BLACK_EVIDENCE_PATTERNS)
    blasian_matches = _matches(row, BLASIAN_EVIDENCE_PATTERNS)
    mixed_matches = _matches(row, MIXED_EVIDENCE_PATTERNS)
    caribbean_matches = _matches(row, ("caribbean",))
    all_matches = [*black_matches, *blasian_matches, *mixed_matches, *caribbean_matches]
    if not all_matches:
        return None

    evidence = _evidence_for_matches(row, black_matches + blasian_matches, "black_metadata", "strong")
    evidence += _evidence_for_matches(row, mixed_matches, "mixed_metadata", "medium")
    evidence += _evidence_for_matches(row, caribbean_matches, "caribbean_metadata", "medium")
    evidence += _weak_evidence(row, weak_matches)
    weak_only = bool(weak_matches)
    proposals: list[ProposalItem] = []

    if black_matches or blasian_matches:
        if not has_black_tag(existing_tags):
            proposals.append(
                _proposal(
                    operation="suggest_review" if weak_only else "suggest_add_tag",
                    tag_value="black",
                    confidence=0.35 if weak_only else 0.78,
                    reason=(
                        "Weak folder metadata suggests Black-related review; folder names like idk/various are not strong evidence."
                        if weak_only
                        else "Metadata token suggests a missing normalized Black-related tag."
                    ),
                    evidence=evidence,
                )
            )
        if blasian_matches and "blasian" not in existing_tags:
            proposals.append(
                _proposal(
                    operation="suggest_review" if weak_only else "suggest_add_tag",
                    tag_value="blasian",
                    confidence=0.35 if weak_only else 0.74,
                    reason=(
                        "Blasian metadata appears under a weak review folder; keep as pending review."
                        if weak_only
                        else "Blasian metadata token is present but the normalized tag is missing."
                    ),
                    evidence=evidence,
                )
            )

    if "afro_latina" not in existing_tags and _matches(row, ("afro_latina", "afro latina")):
        proposals.append(
            _proposal(
                operation="suggest_review" if weak_only else "suggest_add_tag",
                tag_value="afro_latina",
                confidence=0.35 if weak_only else 0.76,
                reason="Afro-Latina metadata token is present and should be reviewed as a distinct normalized tag.",
                evidence=evidence,
            )
        )

    if not proposals and (mixed_matches or caribbean_matches):
        tag_value = "mixed" if mixed_matches else "caribbean"
        if tag_value not in existing_tags:
            proposals.append(
                _proposal(
                    operation="suggest_review",
                    tag_value=tag_value,
                    confidence=0.42,
                    reason="Metadata is suggestive but not specific enough for a direct Black-related tag proposal.",
                    evidence=evidence,
                )
            )

    return _candidate(row, "weak_folder_review" if weak_only else "metadata_tag_gap", evidence, proposals)


def _build_blasian_candidate(row: dict[str, Any], existing_tags: set[str], weak_matches: list[str]) -> CandidateItem | None:
    black_matches = _matches(row, BLACK_EVIDENCE_PATTERNS)
    asian_matches = _matches(row, ASIAN_EVIDENCE_PATTERNS)
    blasian_matches = _matches(row, BLASIAN_EVIDENCE_PATTERNS)
    if not (blasian_matches or (black_matches and asian_matches) or (has_black_tag(existing_tags) and asian_matches) or (has_asian_tag(existing_tags) and black_matches)):
        return None

    evidence = _evidence_for_matches(row, black_matches + blasian_matches, "black_metadata", "strong")
    evidence += _evidence_for_matches(row, asian_matches + blasian_matches, "asian_metadata", "strong")
    evidence += _weak_evidence(row, weak_matches)
    weak_only = bool(weak_matches)
    operation = "suggest_review" if weak_only else "suggest_add_tag"
    confidence = 0.35 if weak_only else 0.76
    proposals: list[ProposalItem] = []

    if not has_black_tag(existing_tags):
        proposals.append(
            _proposal(
                operation=operation,
                tag_value="black",
                confidence=confidence,
                reason="Mixed Black plus Asian metadata appears, but the Black evidence tag is missing.",
                evidence=evidence,
            )
        )
    if not has_asian_tag(existing_tags):
        proposals.append(
            _proposal(
                operation=operation,
                tag_value="asian",
                confidence=confidence,
                reason="Mixed Black plus Asian metadata appears, but the Asian evidence tag is missing.",
                evidence=evidence,
            )
        )
    if blasian_matches and "blasian" not in existing_tags:
        proposals.append(
            _proposal(
                operation=operation,
                tag_value="blasian",
                confidence=confidence,
                reason="Blasian metadata token is present and the normalized Blasian tag is missing.",
                evidence=evidence,
            )
        )

    return _candidate(row, "weak_folder_review" if weak_only else "paired_metadata_gap", evidence, proposals)


def _build_contradiction_candidate(row: dict[str, Any], existing_tags: set[str], weak_matches: list[str]) -> CandidateItem | None:
    black_matches = _matches(row, BLACK_EVIDENCE_PATTERNS + BLASIAN_EVIDENCE_PATTERNS)
    asian_matches = _matches(row, ASIAN_EVIDENCE_PATTERNS + BLASIAN_EVIDENCE_PATTERNS)
    evidence = _evidence_for_matches(row, black_matches, "black_metadata", "strong")
    evidence += _evidence_for_matches(row, asian_matches, "asian_metadata", "strong")
    evidence += _weak_evidence(row, weak_matches)
    proposals: list[ProposalItem] = []

    if weak_matches:
        proposals.append(
            _proposal(
                operation="suggest_review",
                tag_value="metadata_review",
                confidence=0.25,
                reason="Folder path uses weak bucket language such as idk/various/misc/unknown; keep this review-only.",
                evidence=evidence,
            )
        )
    if black_matches and not has_black_tag(existing_tags):
        proposals.append(
            _proposal(
                operation="suggest_contradiction_review",
                tag_value="black",
                confidence=0.52,
                reason="Path/category metadata suggests Black-related evidence, but existing tags do not contain a Black-related tag.",
                evidence=evidence,
            )
        )
    if asian_matches and not has_asian_tag(existing_tags):
        proposals.append(
            _proposal(
                operation="suggest_contradiction_review",
                tag_value="asian",
                confidence=0.52,
                reason="Path/category metadata suggests Asian-related evidence, but existing tags do not contain an Asian-related tag.",
                evidence=evidence,
            )
        )
    if not proposals:
        return None
    contradiction = EvidenceItem(
        evidence_type="contradiction",
        evidence_key="metadata_existing_tag_gap",
        evidence_value="existing tags do not cover matched metadata token",
        source_table="image_tags",
        source_column="tag_norm",
        source_path=row.get("relative_path"),
        strength="medium",
        notes="Review-only contradiction proposal; no existing tag is changed.",
    )
    evidence = (*evidence, contradiction)
    proposals = [
        ProposalItem(
            operation=item.operation,
            tag_namespace=item.tag_namespace,
            tag_value=item.tag_value,
            normalized_tag_value=item.normalized_tag_value,
            confidence=item.confidence,
            confidence_label=item.confidence_label,
            auto_apply_allowed=item.auto_apply_allowed,
            reason=item.reason,
            evidence=(*item.evidence, contradiction),
        )
        for item in proposals
    ]
    return _candidate(row, "contradiction_review", evidence, proposals)


def _candidate(
    row: dict[str, Any],
    candidate_type: str,
    evidence: tuple[EvidenceItem, ...],
    proposals: list[ProposalItem],
) -> CandidateItem | None:
    unique: dict[tuple[str, str], ProposalItem] = {}
    for proposal in proposals:
        unique[(proposal.operation, proposal.normalized_tag_value)] = proposal
    final_proposals = tuple(unique.values())
    if not final_proposals:
        return None
    confidence_hint = max((item.confidence for item in final_proposals), default=None)
    return CandidateItem(
        file_id=_maybe_int(row.get("file_id")),
        logical_root=_text_or_none(row.get("logical_root") or row.get("root_name")),
        relative_path=_text_or_none(row.get("relative_path")),
        absolute_path=_text_or_none(row.get("absolute_path") or row.get("path")),
        folder_path=_text_or_none(row.get("folder_path") or row.get("parent_folder")),
        filename=_text_or_none(row.get("filename")),
        existing_tags=tuple(sorted(_normalized_tags(row.get("existing_tags") or ()))),
        existing_aliases=tuple(sorted(str(item) for item in row.get("existing_aliases") or ())),
        existing_caption_summary=_text_or_none(row.get("existing_caption_summary")),
        candidate_type=candidate_type,
        confidence_hint=confidence_hint,
        reason=final_proposals[0].reason,
        evidence=evidence,
        proposals=final_proposals,
    )


def _proposal(
    *,
    operation: str,
    tag_value: str,
    confidence: float,
    reason: str,
    evidence: tuple[EvidenceItem, ...],
) -> ProposalItem:
    return ProposalItem(
        operation=operation,
        tag_namespace="metadata",
        tag_value=tag_value,
        normalized_tag_value=normalize_tag(tag_value),
        confidence=confidence,
        confidence_label=_confidence_label(confidence),
        auto_apply_allowed=0,
        reason=reason,
        evidence=evidence,
    )


def _matches(row: dict[str, Any], patterns: tuple[str, ...]) -> list[str]:
    text = _metadata_text(row)
    return match_patterns(text, patterns)


def _weak_matches(row: dict[str, Any]) -> list[str]:
    text = " ".join(str(row.get(key) or "") for key in ("folder_path", "relative_path", "filename"))
    return match_patterns(text, WEAK_FOLDER_PATTERNS)


def _metadata_text(row: dict[str, Any]) -> str:
    values: list[str] = []
    for key in ("logical_root", "root_name", "relative_path", "folder_path", "filename", "existing_caption_summary"):
        value = row.get(key)
        if value:
            values.append(str(value))
    values.extend(str(item) for item in row.get("existing_tags") or ())
    values.extend(str(item) for item in row.get("existing_aliases") or ())
    return " ".join(values)


def _evidence_for_matches(row: dict[str, Any], matches: list[str], key: str, strength: str) -> tuple[EvidenceItem, ...]:
    evidence: list[EvidenceItem] = []
    seen: set[tuple[str, str, str | None]] = set()
    for match in sorted(set(matches)):
        sources = [
            ("folder_path", row.get("folder_path"), "files", "parent_folder", "folder_path"),
            ("filename_token", row.get("filename"), "files", "filename", "filename"),
            ("root_name", row.get("logical_root") or row.get("root_name"), "files", "root_name", "root_name"),
            ("existing_tag", " ".join(str(item) for item in row.get("existing_tags") or ()), "image_tags", "tag_norm", "existing_tags"),
            ("alias_token", " ".join(str(item) for item in row.get("existing_aliases") or ()), "aliases", "alias", "existing_aliases"),
            ("caption_token", row.get("existing_caption_summary"), "caption_versions", "caption_text", "existing_caption_summary"),
        ]
        added = False
        for evidence_type, value, table, column, source_key in sources:
            if value and match_patterns(str(value), (match,)):
                dedupe = (evidence_type, match, source_key)
                if dedupe not in seen:
                    evidence.append(
                        EvidenceItem(
                            evidence_type=evidence_type,
                            evidence_key=key,
                            evidence_value=match,
                            source_table=table,
                            source_column=column,
                            source_path=row.get("relative_path"),
                            strength=strength,
                            notes="Metadata-only evidence; no pixel inference.",
                        )
                    )
                    seen.add(dedupe)
                added = True
        if not added:
            evidence.append(
                EvidenceItem(
                    evidence_type="folder_path",
                    evidence_key=key,
                    evidence_value=match,
                    source_table="files",
                    source_column="relative_path",
                    source_path=row.get("relative_path"),
                    strength=strength,
                    notes="Metadata-only token match.",
                )
            )
    return tuple(evidence)


def _weak_evidence(row: dict[str, Any], weak_matches: list[str]) -> tuple[EvidenceItem, ...]:
    return tuple(
        EvidenceItem(
            evidence_type="weak_folder_name",
            evidence_key="weak_folder_review_only",
            evidence_value=match,
            source_table="files",
            source_column="relative_path",
            source_path=row.get("relative_path"),
            strength="weak",
            notes="Weak bucket folder; proposals must remain review-only.",
        )
        for match in sorted(set(weak_matches))
    )


def _normalized_tags(values: Any) -> set[str]:
    if isinstance(values, str):
        values = [values]
    return {normalize_tag(str(value)) for value in values if str(value).strip()}


def _confidence_label(confidence: float) -> str:
    if confidence >= 0.7:
        return "high"
    if confidence >= 0.45:
        return "medium"
    return "review"


def _maybe_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    return int(value)


def _text_or_none(value: Any) -> str | None:
    if value in (None, ""):
        return None
    return str(value)

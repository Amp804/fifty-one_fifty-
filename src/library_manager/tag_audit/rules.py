from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any


RULE_VERSION = "tag_gap_auditor.v1"

WEAK_FOLDER_PATTERNS = (
    "idk",
    "i_dont_know",
    "dont_know",
    "unknown",
    "various",
    "misc",
    "mixed_misc",
    "unsorted",
    "sort_later",
    "to_sort",
)

BLACK_EVIDENCE_PATTERNS = (
    "black",
    "ebony",
    "african_american",
    "african american",
    "afro_latina",
    "afro latina",
    "afro_caribbean",
    "afro caribbean",
)

ASIAN_EVIDENCE_PATTERNS = (
    "asian",
    "east_asian",
    "east asian",
    "south_asian",
    "south asian",
    "southeast_asian",
    "southeast asian",
    "japanese",
    "korean",
    "chinese",
    "taiwanese",
    "filipina",
    "filipino",
    "thai",
    "vietnamese",
    "indonesian",
    "malaysian",
    "singaporean",
    "cambodian",
    "laotian",
    "hapa",
)

BLASIAN_EVIDENCE_PATTERNS = (
    "blasian",
    "black_asian",
    "black asian",
    "afro_asian",
    "afro asian",
)

MIXED_EVIDENCE_PATTERNS = (
    "mixed",
    "biracial",
    "multiracial",
)

BLACK_EXISTING_TAGS = frozenset(
    {
        "black",
        "ebony",
        "african_american",
        "afro_latina",
        "afro_caribbean",
        "blasian",
    }
)

ASIAN_EXISTING_TAGS = frozenset(
    {
        "asian",
        "east_asian",
        "south_asian",
        "southeast_asian",
        "japanese",
        "korean",
        "chinese",
        "taiwanese",
        "filipina",
        "filipino",
        "thai",
        "vietnamese",
        "indonesian",
        "malaysian",
        "singaporean",
        "cambodian",
        "laotian",
        "hapa",
        "blasian",
    }
)


@dataclass(frozen=True)
class TagAuditRule:
    rule_key: str
    rule_version: str
    rule_type: str
    priority: int
    imply_tags: tuple[str, ...]
    include_roots: tuple[str, ...] = ()
    exclude_roots: tuple[str, ...] = ()
    include_path_patterns: tuple[str, ...] = ()
    exclude_path_patterns: tuple[str, ...] = ()
    exclude_tags: tuple[str, ...] = ()
    weak_patterns: tuple[str, ...] = WEAK_FOLDER_PATTERNS
    description: str = ""

    def to_record(self) -> dict[str, Any]:
        return {
            "rule_key": self.rule_key,
            "rule_version": self.rule_version,
            "enabled": 1,
            "priority": self.priority,
            "rule_type": self.rule_type,
            "include_roots_json": list(self.include_roots),
            "exclude_roots_json": list(self.exclude_roots),
            "include_path_patterns_json": list(self.include_path_patterns),
            "exclude_path_patterns_json": list(self.exclude_path_patterns),
            "imply_tags_json": list(self.imply_tags),
            "exclude_tags_json": list(self.exclude_tags),
            "weak_patterns_json": list(self.weak_patterns),
            "description": self.description,
        }


@dataclass(frozen=True)
class AuditProfile:
    profile_key: str
    description: str
    default_include_roots: tuple[str, ...]
    default_exclude_roots: tuple[str, ...]
    rules: tuple[TagAuditRule, ...]

    def to_config(self) -> dict[str, Any]:
        return {
            "profile_key": self.profile_key,
            "description": self.description,
            "default_include_roots": list(self.default_include_roots),
            "default_exclude_roots": list(self.default_exclude_roots),
            "rules": [rule.to_record() for rule in self.rules],
            "safety": {
                "metadata_only": True,
                "pixel_inference": False,
                "cloud_vision": False,
                "auto_apply": False,
            },
        }


NON_IG_ROOTS = (
    "erome1",
    "erome_new",
    "erome2",
    "decided",
    "decided_good",
    "decided_people",
    "big_dataset_good_Copy",
)


PROFILES: dict[str, AuditProfile] = {
    "non_ig_black_metadata_gap": AuditProfile(
        profile_key="non_ig_black_metadata_gap",
        description=(
            "Find non-IG files where root, folder, filename, alias, caption, or current tag metadata "
            "suggests a Black-women category and the normalized metadata tag is missing."
        ),
        default_include_roots=NON_IG_ROOTS,
        default_exclude_roots=("ig",),
        rules=(
            TagAuditRule(
                rule_key="non_ig_black_metadata_gap.black_path_token",
                rule_version=RULE_VERSION,
                rule_type="metadata_tag_gap",
                priority=10,
                include_roots=NON_IG_ROOTS,
                exclude_roots=("ig",),
                include_path_patterns=BLACK_EVIDENCE_PATTERNS + BLASIAN_EVIDENCE_PATTERNS + MIXED_EVIDENCE_PATTERNS + ("caribbean",),
                imply_tags=("black",),
                description="Strong Black-related metadata tokens imply a pending black tag proposal when missing.",
            ),
            TagAuditRule(
                rule_key="non_ig_black_metadata_gap.afro_latina",
                rule_version=RULE_VERSION,
                rule_type="metadata_tag_gap",
                priority=20,
                include_roots=NON_IG_ROOTS,
                exclude_roots=("ig",),
                include_path_patterns=("afro_latina", "afro latina"),
                imply_tags=("afro_latina", "black"),
                description="Afro-Latina metadata token implies a specific Afro-Latina proposal plus Black evidence.",
            ),
        ),
    ),
    "blasian_metadata_gap": AuditProfile(
        profile_key="blasian_metadata_gap",
        description=(
            "Find files where path, alias, caption, or existing metadata suggests mixed Black and Asian evidence "
            "while one side of that metadata is missing."
        ),
        default_include_roots=(),
        default_exclude_roots=(),
        rules=(
            TagAuditRule(
                rule_key="blasian_metadata_gap.paired_metadata",
                rule_version=RULE_VERSION,
                rule_type="paired_metadata_gap",
                priority=10,
                include_path_patterns=BLASIAN_EVIDENCE_PATTERNS + BLACK_EVIDENCE_PATTERNS + ASIAN_EVIDENCE_PATTERNS,
                imply_tags=("black", "asian"),
                description="Blasian or paired Black plus Asian metadata should expose both metadata sides for review.",
            ),
        ),
    ),
    "contradiction_review": AuditProfile(
        profile_key="contradiction_review",
        description="Find files where path/category evidence appears inconsistent with existing tags.",
        default_include_roots=(),
        default_exclude_roots=(),
        rules=(
            TagAuditRule(
                rule_key="contradiction_review.folder_tag_mismatch",
                rule_version=RULE_VERSION,
                rule_type="contradiction_review",
                priority=10,
                include_path_patterns=BLACK_EVIDENCE_PATTERNS + BLASIAN_EVIDENCE_PATTERNS + ASIAN_EVIDENCE_PATTERNS + WEAK_FOLDER_PATTERNS,
                imply_tags=("review",),
                description="Metadata evidence and existing tags disagree or are too weak for a direct tag suggestion.",
            ),
        ),
    ),
}


def list_profiles() -> list[str]:
    return sorted(PROFILES)


def get_profile(profile_key: str) -> AuditProfile:
    try:
        return PROFILES[profile_key]
    except KeyError as exc:
        choices = ", ".join(list_profiles())
        raise ValueError(f"Unknown tag audit profile: {profile_key}. Choices: {choices}") from exc


def normalize_tag(value: str | None) -> str:
    text = (value or "").strip().lower()
    text = re.sub(r"[^a-z0-9]+", "_", text)
    text = re.sub(r"_+", "_", text).strip("_")
    return text


def normalize_text(value: str | None) -> str:
    text = (value or "").lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def compact_text(value: str | None) -> str:
    return normalize_tag(value).replace("_", "")


def match_patterns(text: str | None, patterns: tuple[str, ...] | list[str]) -> list[str]:
    normalized = normalize_text(text)
    normalized_tag = normalize_tag(text)
    compact = compact_text(text)
    matches: list[str] = []
    for pattern in patterns:
        normalized_pattern = normalize_text(pattern)
        pattern_tag = normalize_tag(pattern)
        pattern_compact = compact_text(pattern)
        if not normalized_pattern:
            continue
        token_match = re.search(rf"(^|\s){re.escape(normalized_pattern)}($|\s)", normalized) is not None
        if token_match or pattern_tag in normalized_tag or pattern_compact in compact:
            matches.append(pattern)
    return matches


def has_black_tag(tags: set[str]) -> bool:
    return bool(tags & BLACK_EXISTING_TAGS)


def has_asian_tag(tags: set[str]) -> bool:
    return bool(tags & ASIAN_EXISTING_TAGS)

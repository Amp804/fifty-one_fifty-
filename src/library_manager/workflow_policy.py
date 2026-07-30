from __future__ import annotations

from dataclasses import dataclass
from pathlib import PureWindowsPath
import re
from typing import Any

from library_manager.config import AppConfig, WorkflowStageConfig, WorkflowStageOwnershipConfig
from library_manager.path_identity import PathIdentityError, canonicalize_relative_path


MANAGEMENT_POLICIES = frozenset({"managed", "unmanaged", "excluded"})
REGISTRATION_POLICIES = frozenset({"never", "explicit_promotion", "discovery"})
_STAGE_KEY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


class WorkflowPolicyError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code

    def operator_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": str(self)}


@dataclass(frozen=True)
class WorkflowStageResolution:
    status: str
    root_id: str
    relative_path: str
    stage_key: str | None = None
    label: str | None = None
    matched_path_prefix: str | None = None
    precedence: int | None = None
    management_policy: str | None = None
    registration_policy: str | None = None
    human_review_required: bool | None = None
    processing_profile: str | None = None
    allowed_destination_stages: tuple[str, ...] = ()
    candidate_stage_keys: tuple[str, ...] = ()
    automatic_registration_allowed: bool = False
    explicit_promotion_allowed: bool = False

    @property
    def matched(self) -> bool:
        return self.status == "matched" and self.stage_key is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "root_id": self.root_id,
            "relative_path": self.relative_path,
            "stage_key": self.stage_key,
            "label": self.label,
            "matched_path_prefix": self.matched_path_prefix,
            "precedence": self.precedence,
            "management_policy": self.management_policy,
            "registration_policy": self.registration_policy,
            "human_review_required": self.human_review_required,
            "processing_profile": self.processing_profile,
            "allowed_destination_stages": list(self.allowed_destination_stages),
            "candidate_stage_keys": list(self.candidate_stage_keys),
            "automatic_registration_allowed": self.automatic_registration_allowed,
            "explicit_promotion_allowed": self.explicit_promotion_allowed,
        }


@dataclass(frozen=True)
class WorkflowTransitionDecision:
    status: str
    source_stage_key: str
    destination_stage_key: str
    classification: str
    allowed: bool
    source_management_policy: str | None
    destination_management_policy: str | None
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "source_stage_key": self.source_stage_key,
            "destination_stage_key": self.destination_stage_key,
            "classification": self.classification,
            "allowed": self.allowed,
            "source_management_policy": self.source_management_policy,
            "destination_management_policy": self.destination_management_policy,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class _NormalizedOwnership:
    stage: WorkflowStageConfig
    root_id: str
    path_prefix: str
    path_parts: tuple[str, ...]
    comparison_parts: tuple[str, ...]
    precedence: int


@dataclass(frozen=True)
class _ValidatedWorkflow:
    stages: dict[str, WorkflowStageConfig]
    ownership: tuple[_NormalizedOwnership, ...]


class WorkflowPolicyResolver:
    """Resolves configured workflow policy without reading SQLite or the filesystem."""

    def __init__(self, config: AppConfig):
        self.config = config
        validated = _validate_and_normalize(config)
        self._stages = validated.stages
        self._ownership = validated.ownership

    @property
    def configured(self) -> bool:
        return bool(self._stages)

    def resolve(self, root_id: str, relative_path: str | None) -> WorkflowStageResolution:
        requested_root = str(root_id or "").strip()
        normalized_path, path_parts, comparison_parts = _normalize_relative_path(
            relative_path,
            field_name="relative_path",
        )
        if not self.config.workflow_stages:
            return WorkflowStageResolution(
                status="unconfigured",
                root_id=requested_root,
                relative_path=normalized_path,
            )

        candidates = [
            owner
            for owner in self._ownership
            if owner.root_id == requested_root and _parts_are_prefix(owner.comparison_parts, comparison_parts)
        ]
        if not candidates:
            return WorkflowStageResolution(
                status="unowned",
                root_id=requested_root,
                relative_path=normalized_path,
            )

        candidates.sort(
            key=lambda owner: (
                -owner.precedence,
                -len(owner.path_parts),
                owner.stage.stage_key.casefold(),
                owner.path_prefix,
            )
        )
        winner = candidates[0]
        candidate_stage_keys = tuple(dict.fromkeys(owner.stage.stage_key for owner in candidates))
        stage = winner.stage
        automatic_registration_allowed = (
            stage.management_policy == "managed" and stage.registration_policy == "discovery"
        )
        explicit_promotion_allowed = (
            stage.management_policy != "excluded"
            and stage.registration_policy in {"explicit_promotion", "discovery"}
        )
        return WorkflowStageResolution(
            status="matched",
            root_id=requested_root,
            relative_path=normalized_path,
            stage_key=stage.stage_key,
            label=stage.label,
            matched_path_prefix=winner.path_prefix,
            precedence=winner.precedence,
            management_policy=stage.management_policy,
            registration_policy=stage.registration_policy,
            human_review_required=stage.human_review_required,
            processing_profile=stage.processing_profile,
            allowed_destination_stages=tuple(stage.allowed_destination_stages),
            candidate_stage_keys=candidate_stage_keys,
            automatic_registration_allowed=automatic_registration_allowed,
            explicit_promotion_allowed=explicit_promotion_allowed,
        )

    def transition(self, source_stage_key: str, destination_stage_key: str) -> WorkflowTransitionDecision:
        source_key = str(source_stage_key or "").strip()
        destination_key = str(destination_stage_key or "").strip()
        source = self._stages.get(source_key)
        destination = self._stages.get(destination_key)
        if source is None or destination is None:
            missing = source_key if source is None else destination_key
            return WorkflowTransitionDecision(
                status="unknown_stage",
                source_stage_key=source_key,
                destination_stage_key=destination_key,
                classification="workflow_stage_unknown",
                allowed=False,
                source_management_policy=source.management_policy if source else None,
                destination_management_policy=destination.management_policy if destination else None,
                reason=f"Workflow stage is not configured: {missing}",
            )

        classification = classify_management_transition(source.management_policy, destination.management_policy)
        if source_key == destination_key:
            return WorkflowTransitionDecision(
                status="same_stage",
                source_stage_key=source_key,
                destination_stage_key=destination_key,
                classification="same_stage",
                allowed=True,
                source_management_policy=source.management_policy,
                destination_management_policy=destination.management_policy,
                reason="Source and destination use the same workflow stage.",
            )

        allowed = destination_key in source.allowed_destination_stages
        return WorkflowTransitionDecision(
            status="allowed" if allowed else "blocked",
            source_stage_key=source_key,
            destination_stage_key=destination_key,
            classification=classification,
            allowed=allowed,
            source_management_policy=source.management_policy,
            destination_management_policy=destination.management_policy,
            reason=(
                "The destination is explicitly allowed by the source stage."
                if allowed
                else "The destination is not listed by the source stage."
            ),
        )


def validate_workflow_config(config: AppConfig) -> None:
    _validate_and_normalize(config)


def classify_management_transition(source_policy: str, destination_policy: str) -> str:
    if destination_policy == "excluded":
        return "excluded_material"
    if source_policy == "excluded" and destination_policy == "managed":
        return "excluded_to_managed_review"
    if source_policy == "managed" and destination_policy == "managed":
        return "managed_to_managed_transition"
    if source_policy != "managed" and destination_policy == "managed":
        return "unmanaged_to_managed_promotion"
    if source_policy == "managed" and destination_policy != "managed":
        return "managed_to_unmanaged_removal"
    return "unmanaged_to_unmanaged_transition"


def normalize_workflow_path_prefix(value: str | None) -> str:
    normalized, _parts, _comparison_parts = _normalize_relative_path(
        value,
        field_name="workflow ownership path_prefix",
    )
    return normalized


def _validate_and_normalize(config: AppConfig) -> _ValidatedWorkflow:
    configured_root_ids = {root.root_id for root in config.library_roots}
    stages: dict[str, WorkflowStageConfig] = {}
    stage_keys_by_comparison: dict[str, str] = {}

    for index, stage in enumerate(config.workflow_stages):
        if not isinstance(stage, WorkflowStageConfig):
            raise WorkflowPolicyError(
                "invalid_workflow_stage",
                f"workflow_stages[{index}] must be a WorkflowStageConfig",
            )
        stage_key = str(stage.stage_key or "").strip()
        if stage_key != stage.stage_key or not _STAGE_KEY_PATTERN.fullmatch(stage_key):
            raise WorkflowPolicyError(
                "invalid_stage_key",
                f"Workflow stage key must be a stable identifier using letters, numbers, '.', '_' or '-': {stage.stage_key!r}",
            )
        comparison_key = stage_key.casefold()
        if comparison_key in stage_keys_by_comparison:
            raise WorkflowPolicyError(
                "duplicate_stage_key",
                f"Workflow stage keys differ only by case: {stage_keys_by_comparison[comparison_key]!r} and {stage_key!r}",
            )
        if not str(stage.label or "").strip():
            raise WorkflowPolicyError("invalid_stage_label", f"Workflow stage {stage_key!r} requires a label")
        if stage.management_policy not in MANAGEMENT_POLICIES:
            raise WorkflowPolicyError(
                "invalid_management_policy",
                f"Workflow stage {stage_key!r} has unsupported management_policy {stage.management_policy!r}",
            )
        if stage.registration_policy not in REGISTRATION_POLICIES:
            raise WorkflowPolicyError(
                "invalid_registration_policy",
                f"Workflow stage {stage_key!r} has unsupported registration_policy {stage.registration_policy!r}",
            )
        if stage.management_policy == "excluded" and stage.registration_policy != "never":
            raise WorkflowPolicyError(
                "unsafe_excluded_registration",
                f"Excluded workflow stage {stage_key!r} must use registration_policy='never'",
            )
        if stage.management_policy == "unmanaged" and stage.registration_policy == "discovery":
            raise WorkflowPolicyError(
                "unsafe_unmanaged_discovery",
                f"Unmanaged workflow stage {stage_key!r} cannot use discovery registration",
            )
        if not isinstance(stage.human_review_required, bool):
            raise WorkflowPolicyError(
                "invalid_review_policy",
                f"Workflow stage {stage_key!r} human_review_required must be a boolean",
            )
        if stage.processing_profile is not None and not str(stage.processing_profile).strip():
            raise WorkflowPolicyError(
                "invalid_processing_profile",
                f"Workflow stage {stage_key!r} processing_profile must be nonblank when supplied",
            )
        if not stage.ownership:
            raise WorkflowPolicyError(
                "missing_stage_ownership",
                f"Workflow stage {stage_key!r} requires at least one ownership rule",
            )
        stages[stage_key] = stage
        stage_keys_by_comparison[comparison_key] = stage_key

    for stage in stages.values():
        seen_destinations: set[str] = set()
        for destination in stage.allowed_destination_stages:
            cleaned_destination = str(destination or "").strip()
            comparison_destination = cleaned_destination.casefold()
            if cleaned_destination != destination or not cleaned_destination:
                raise WorkflowPolicyError(
                    "invalid_destination_stage",
                    f"Workflow stage {stage.stage_key!r} has a blank or noncanonical destination stage",
                )
            if comparison_destination in seen_destinations:
                raise WorkflowPolicyError(
                    "duplicate_destination_stage",
                    f"Workflow stage {stage.stage_key!r} lists destination {destination!r} more than once",
                )
            if cleaned_destination not in stages:
                raise WorkflowPolicyError(
                    "unknown_destination_stage",
                    f"Workflow stage {stage.stage_key!r} references unknown destination {destination!r}",
                )
            seen_destinations.add(comparison_destination)

    ownership: list[_NormalizedOwnership] = []
    exact_owners: dict[tuple[str, tuple[str, ...]], _NormalizedOwnership] = {}
    for stage in stages.values():
        for index, owner in enumerate(stage.ownership):
            if not isinstance(owner, WorkflowStageOwnershipConfig):
                raise WorkflowPolicyError(
                    "invalid_stage_ownership",
                    f"Workflow stage {stage.stage_key!r} ownership[{index}] must be a WorkflowStageOwnershipConfig",
                )
            root_id = str(owner.root_id or "").strip()
            if root_id != owner.root_id or root_id not in configured_root_ids:
                raise WorkflowPolicyError(
                    "unknown_ownership_root",
                    f"Workflow stage {stage.stage_key!r} references unconfigured logical root {owner.root_id!r}",
                )
            if isinstance(owner.precedence, bool) or not isinstance(owner.precedence, int) or owner.precedence < 0:
                raise WorkflowPolicyError(
                    "invalid_ownership_precedence",
                    f"Workflow stage {stage.stage_key!r} ownership precedence must be a nonnegative integer",
                )
            path_prefix, path_parts, comparison_parts = _normalize_relative_path(
                owner.path_prefix,
                field_name=f"Workflow stage {stage.stage_key!r} ownership path_prefix",
            )
            normalized_owner = _NormalizedOwnership(
                stage=stage,
                root_id=root_id,
                path_prefix=path_prefix,
                path_parts=path_parts,
                comparison_parts=comparison_parts,
                precedence=owner.precedence,
            )
            exact_key = (root_id, comparison_parts)
            existing = exact_owners.get(exact_key)
            if existing is not None:
                raise WorkflowPolicyError(
                    "duplicate_stage_ownership",
                    f"Workflow ownership scope {root_id!r}/{path_prefix!r} is duplicated by "
                    f"{existing.stage.stage_key!r} and {stage.stage_key!r}",
                )
            exact_owners[exact_key] = normalized_owner
            ownership.append(normalized_owner)

    for left_index, left in enumerate(ownership):
        for right in ownership[left_index + 1 :]:
            if left.root_id != right.root_id or left.stage.stage_key == right.stage.stage_key:
                continue
            overlaps = _parts_are_prefix(left.comparison_parts, right.comparison_parts) or _parts_are_prefix(
                right.comparison_parts,
                left.comparison_parts,
            )
            if overlaps and left.precedence == right.precedence:
                raise WorkflowPolicyError(
                    "ambiguous_stage_ownership",
                    f"Overlapping workflow stages {left.stage.stage_key!r} and {right.stage.stage_key!r} "
                    f"under root {left.root_id!r} require different precedence values",
                )

    return _ValidatedWorkflow(stages=stages, ownership=tuple(ownership))


def _normalize_relative_path(
    value: str | None,
    *,
    field_name: str,
) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    if value in (None, ""):
        return "", (), ()
    try:
        identity = canonicalize_relative_path(value)
    except PathIdentityError as exc:
        raise WorkflowPolicyError(
            "unsafe_workflow_path",
            f"{field_name} is unsafe: {exc}",
        ) from exc
    normalized = identity.canonical_path
    parts = tuple(PureWindowsPath(normalized).parts)
    comparison_parts = tuple(part.casefold() for part in parts)
    return normalized, parts, comparison_parts


def _parts_are_prefix(prefix: tuple[str, ...], value: tuple[str, ...]) -> bool:
    return len(prefix) <= len(value) and value[: len(prefix)] == prefix

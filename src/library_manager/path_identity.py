from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path, PureWindowsPath
import re
import unicodedata
from typing import Any


_INVALID_WINDOWS_CHARACTERS = frozenset('<>:"|?*')
_RESERVED_WINDOWS_NAMES = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{index}" for index in range(1, 10)),
        *(f"lpt{index}" for index in range(1, 10)),
    }
)


class PathIdentityError(ValueError):
    """Raised when a path cannot have one safe portable Windows identity."""


@dataclass(frozen=True)
class RelativePathIdentity:
    supplied_path: str
    canonical_path: str
    identity_key: str

    @property
    def filesystem_path(self) -> str:
        """Use Windows separators while retaining the validated Unicode spelling."""
        return str(PureWindowsPath(self.supplied_path))

    def to_dict(self) -> dict[str, str]:
        return {
            "supplied_path": self.supplied_path,
            "canonical_path": self.canonical_path,
            "identity_key": self.identity_key,
        }


def canonicalize_relative_path(value: Any) -> RelativePathIdentity:
    """Return one NFC, separator-normalized, case-folded Windows path identity.

    The display spelling remains case-preserving, while ``identity_key`` is used
    only for collision and equality decisions. Traversal, namespace aliases,
    alternate data streams, trailing-dot/space aliases, and reserved device
    names fail closed.
    """

    supplied = str(value or "")
    if not supplied:
        raise PathIdentityError("A nonempty root-relative path is required.")
    if "\x00" in supplied:
        raise PathIdentityError("NUL characters are not allowed in a root-relative path.")
    if supplied.startswith(("\\", "/")):
        raise PathIdentityError("A root-relative path may not be absolute or UNC rooted.")
    if re.match(r"^[A-Za-z]:", supplied):
        raise PathIdentityError("A root-relative path may not contain a drive designator.")

    raw_parts = re.split(r"[\\/]+", supplied)
    canonical_parts: list[str] = []
    for raw_part in raw_parts:
        if raw_part in {"", "."}:
            continue
        if raw_part == "..":
            raise PathIdentityError("Root-relative path traversal is not allowed.")
        if any(ord(character) < 32 for character in raw_part):
            raise PathIdentityError("Control characters are not allowed in a root-relative path.")
        if any(character in _INVALID_WINDOWS_CHARACTERS for character in raw_part):
            raise PathIdentityError("The root-relative path contains a Windows-invalid character.")
        if raw_part.endswith((" ", ".")):
            raise PathIdentityError(
                "Trailing spaces and periods are rejected because they alias other Windows paths."
            )
        canonical_part = unicodedata.normalize("NFC", raw_part)
        basename = canonical_part.split(".", 1)[0].casefold()
        if basename in _RESERVED_WINDOWS_NAMES:
            raise PathIdentityError(
                f"Windows reserved device name is not a portable path component: {raw_part!r}."
            )
        canonical_parts.append(canonical_part)

    if not canonical_parts:
        raise PathIdentityError("A nonempty root-relative file path is required.")
    canonical = str(PureWindowsPath(*canonical_parts))
    return RelativePathIdentity(
        supplied_path=supplied,
        canonical_path=canonical,
        identity_key=canonical.casefold(),
    )


def relative_path_query_variants(value: Any) -> tuple[str, ...]:
    """Return bounded spellings useful for an indexed SQLite candidate lookup."""

    identity = canonicalize_relative_path(value)
    base_values = {
        identity.supplied_path,
        identity.canonical_path,
        unicodedata.normalize("NFD", identity.canonical_path),
    }
    variants: list[str] = []
    for base in sorted(base_values):
        for casing in (base, base.lower(), base.upper(), base.casefold()):
            variants.extend(
                (
                    casing.replace("/", "\\"),
                    casing.replace("\\", "/"),
                )
            )
    return tuple(dict.fromkeys(variants))


def canonical_absolute_path_key(value: str | os.PathLike[str]) -> str:
    """Return a comparison-only key for an absolute physical path."""

    rendered = unicodedata.normalize("NFC", os.fspath(value))
    absolute = os.path.normpath(os.path.abspath(rendered))
    return os.path.normcase(absolute).casefold()


def filesystem_absolute_path_key(value: str | os.PathLike[str]) -> str:
    """Compare physical paths without substituting canonically equivalent Unicode."""
    return os.path.normcase(os.path.abspath(os.fspath(value)))


def join_root_relative(root: str | os.PathLike[str], relative_path: Any) -> Path:
    identity = canonicalize_relative_path(relative_path)
    relative_parts = PureWindowsPath(identity.canonical_path).parts
    return Path(root).joinpath(*relative_parts)


def join_root_relative_exact(root: str | os.PathLike[str], relative_path: Any) -> Path:
    identity = canonicalize_relative_path(relative_path)
    return Path(root).joinpath(*PureWindowsPath(identity.filesystem_path).parts)


def path_is_equal_or_beneath(
    candidate: str | os.PathLike[str],
    root: str | os.PathLike[str],
) -> bool:
    candidate_key = canonical_absolute_path_key(candidate)
    root_key = canonical_absolute_path_key(root)
    try:
        return os.path.commonpath((candidate_key, root_key)) == root_key
    except ValueError:
        return False

from __future__ import annotations


def same_folder(left_root: str | None, left_parent: str | None, right_root: str | None, right_parent: str | None) -> bool:
    return bool(left_root and right_root and left_parent and right_parent and left_root == right_root and left_parent == right_parent)


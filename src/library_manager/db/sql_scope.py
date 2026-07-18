from __future__ import annotations


SQLITE_LIKE_ESCAPE = "!"


def escape_sqlite_like_literal(value: str) -> str:
    return (
        value.replace(SQLITE_LIKE_ESCAPE, SQLITE_LIKE_ESCAPE * 2)
        .replace("%", f"{SQLITE_LIKE_ESCAPE}%")
        .replace("_", f"{SQLITE_LIKE_ESCAPE}_")
    )


def literal_relative_scope_query_values(scope: str) -> tuple[str, str, str, str]:
    backslash_scope = scope.replace("/", "\\")
    slash_scope = backslash_scope.replace("\\", "/")
    return (
        backslash_scope,
        slash_scope,
        f"{escape_sqlite_like_literal(backslash_scope)}\\%",
        f"{escape_sqlite_like_literal(slash_scope)}/%",
    )

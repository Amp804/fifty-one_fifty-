from __future__ import annotations

from typing import Any


TOOL_CONTRACTS: dict[str, dict[str, Any]] = {
    "list_database_objects": {
        "description": "List SQLite tables and views from the read-only schema catalog.",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        "permission": "read",
    },
    "describe_table": {
        "description": "Describe one table by name.",
        "parameters": {"type": "object", "properties": {"table": {"type": "string"}}, "required": ["table"]},
        "permission": "read",
    },
    "describe_view": {
        "description": "Describe one view by name.",
        "parameters": {"type": "object", "properties": {"view": {"type": "string"}}, "required": ["view"]},
        "permission": "read",
    },
    "find_columns": {
        "description": "Find columns whose names contain a string.",
        "parameters": {"type": "object", "properties": {"pattern": {"type": "string"}}, "required": ["pattern"]},
        "permission": "read",
    },
    "get_model_inventory": {"description": "Return model/status counts.", "parameters": {"type": "object"}, "permission": "read"},
    "get_processing_gaps": {
        "description": "Return bounded processing gap rows.",
        "parameters": {"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 1000}}},
        "permission": "read",
    },
    "get_decode_failure_summary": {
        "description": "Return decode-failure grouping summary.",
        "parameters": {"type": "object", "properties": {}},
        "permission": "read",
    },
    "resolve_file": {
        "description": "Resolve a file ID.",
        "parameters": {"type": "object", "properties": {"file_id": {"type": "integer"}}, "required": ["file_id"]},
        "permission": "read",
    },
    "list_faces_for_file": {
        "description": "List primary face evidence for one file.",
        "parameters": {"type": "object", "properties": {"file_id": {"type": "integer"}}, "required": ["file_id"]},
        "permission": "read",
    },
    "find_similar_faces": {
        "description": "Run deterministic existing-embedding face search.",
        "parameters": {
            "type": "object",
            "properties": {
                "anchor_file_id": {"type": "integer"},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 100},
                "minimum_similarity": {"type": "number"},
                "root_filters": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["anchor_file_id"],
        },
        "permission": "read",
    },
    "get_identity_evidence": {
        "description": "Return current identity evidence for one file.",
        "parameters": {"type": "object", "properties": {"file_id": {"type": "integer"}}, "required": ["file_id"]},
        "permission": "read",
    },
}


def list_tool_contracts() -> dict[str, dict[str, Any]]:
    return TOOL_CONTRACTS


from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any


def face_search_result_to_html(result: dict[str, Any]) -> str:
    anchor = result.get("anchor") or {}
    candidates = result.get("candidates") or []
    rows = "\n".join(_candidate_row(candidate) for candidate in candidates)
    anchor_media = _media_block(anchor)
    status = str(result.get("status") or "ok")
    title = "Face search review"
    if status == "estimated":
        title = "Face search estimate"
    elif status == "blocked":
        title = "Face search blocked"
    preflight = _preflight_summary(result)
    result_table = ""
    if status in {"ok", "partial"}:
        result_table = (
            "<table><thead><tr>"
            "<th>Score</th><th>Candidate</th><th>Visual Evidence</th><th>Face</th><th>Identity Evidence</th><th>Duplicate Evidence</th><th>Review</th>"
            "</tr></thead><tbody>"
            f"{rows}"
            "</tbody></table>"
        )
    return (
        f"<!doctype html><html><head><meta charset='utf-8'><title>{_esc(title)}</title>"
        "<style>"
        "body{font-family:Segoe UI,Arial,sans-serif;margin:24px;color:#222}"
        "table{border-collapse:collapse;width:100%;font-size:13px}"
        "td,th{border:1px solid #ddd;padding:6px;vertical-align:top}"
        "th{background:#f5f5f5;text-align:left}"
        ".muted{color:#666}.actions button{margin-right:4px}.actions button{opacity:.55}"
        ".media{display:flex;gap:8px;align-items:flex-start}.media img{max-width:160px;max-height:160px;border:1px solid #ccc}"
        ".error{color:#8a1f11}"
        "code{white-space:pre-wrap}"
        "</style></head><body>"
        f"<h1>{_esc(title)}</h1>"
        "<p class='muted'>Read-only review output. Buttons are disabled placeholders and do not persist decisions.</p>"
        f"<h2>Anchor</h2><p><strong>{_esc(anchor.get('display_path'))}</strong></p>{anchor_media}"
        f"{preflight}{result_table}</body></html>"
    )


def _preflight_summary(result: dict[str, Any]) -> str:
    reasons = result.get("blocked_reasons") or []
    warnings = result.get("warnings") or []
    suggestions = result.get("suggestions") or []
    return (
        f"<p>Status: {_esc(result.get('status'))}; method: {_esc(result.get('method'))}; "
        f"eligible candidates: {_esc(result.get('candidate_count'))}; "
        f"candidate cap: {_esc(result.get('effective_candidate_cap'))}; "
        f"scanned: {_esc(result.get('candidates_scanned'))}; returned: {_esc(result.get('candidates_returned'))}</p>"
        f"{_message_list('Blocked reasons', reasons)}"
        f"{_message_list('Warnings', warnings)}"
        f"{_message_list('Suggestions', suggestions)}"
    )


def _message_list(label: str, values: list[Any]) -> str:
    if not values:
        return ""
    items = "".join(f"<li>{_esc(value)}</li>" for value in values)
    return f"<h2>{_esc(label)}</h2><ul>{items}</ul>"


def _candidate_row(candidate: dict[str, Any]) -> str:
    return (
        "<tr>"
        f"<td>{_esc(round(float(candidate.get('similarity') or 0.0), 6))}</td>"
        f"<td><strong>{_esc(candidate.get('display_path'))}</strong><br><span class='muted'>{_esc(candidate.get('absolute_path'))}</span></td>"
        f"<td>{_media_block(candidate)}</td>"
        f"<td>{_face_summary(candidate)}</td>"
        f"<td><code>{_json(candidate.get('current_identity_evidence'))}</code></td>"
        f"<td><code>{_json(candidate.get('duplicate_family_evidence'))}</code></td>"
        "<td class='actions'>"
        "<button disabled>Confirm same person</button>"
        "<button disabled>Probably same person</button>"
        "<button disabled>Different person</button>"
        "<button disabled>Exclude from identity</button>"
        "<button disabled>Find more like this face</button>"
        "</td>"
        "</tr>"
    )


def _face_summary(candidate: dict[str, Any]) -> str:
    metrics = candidate.get("face_quality_metrics") or {}
    bbox = candidate.get("face_bounding_box")
    return (
        f"confidence: {_esc(candidate.get('face_detection_confidence'))}<br>"
        f"bbox: {_esc(bbox)}<br>"
        f"model: {_esc(candidate.get('embedding_model'))}<br>"
        f"metrics: <code>{_json(metrics)}</code>"
    )


def _json(value: Any) -> str:
    return html.escape(json.dumps(value or [], ensure_ascii=False, sort_keys=True, default=str))


def _media_block(item: dict[str, Any]) -> str:
    artifacts = item.get("review_artifacts") or {}
    pieces = []
    for key, label in [("thumbnail_path", "image"), ("face_crop_path", "face")]:
        path = artifacts.get(key)
        if path:
            pieces.append(f"<figure><img src='{_esc(_image_uri(path))}' alt='{label}'><figcaption>{label}</figcaption></figure>")
    if artifacts.get("error"):
        pieces.append(f"<span class='error'>{_esc(artifacts['error'])}</span>")
    if not pieces:
        pieces.append("<span class='muted'>No generated image artifact</span>")
    return "<div class='media'>" + "".join(pieces) + "</div>"


def _esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""))


def _image_uri(path: str) -> str:
    try:
        return Path(path).resolve().as_uri()
    except Exception:
        return path

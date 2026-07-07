from __future__ import annotations

import csv
import html
import json
from pathlib import Path
from typing import Any, Iterable

from .proposals import CandidateItem
from .schema import utc_now


def write_run_reports(
    candidates: Iterable[CandidateItem],
    output_dir: str | Path,
    *,
    run_key: str,
    export_html: bool = False,
    export_csv: bool = False,
    export_json: bool = False,
) -> dict[str, Path]:
    candidate_list = list(candidates)
    directory = Path(output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}
    paths["summary"] = _write_summary(candidate_list, directory / "tag_audit_summary.md", run_key)
    if export_csv:
        paths["candidates_csv"] = _write_candidates_csv(candidate_list, directory / "tag_audit_candidates.csv")
        paths["proposals_csv"] = _write_proposals_csv(candidate_list, directory / "tag_audit_proposals.csv")
    if export_json:
        paths["evidence_json"] = _write_evidence_json(candidate_list, directory / "tag_audit_evidence.json")
    if export_html:
        paths["review_html"] = _write_review_html(candidate_list, directory / "tag_audit_review.html", run_key)
    return paths


def _write_summary(candidates: list[CandidateItem], path: Path, run_key: str) -> Path:
    proposals = [proposal for candidate in candidates for proposal in candidate.proposals]
    weak_count = sum(1 for candidate in candidates if candidate.candidate_type == "weak_folder_review")
    lines = [
        "# Tag Gap Audit Summary",
        "",
        f"- run_key: `{run_key}`",
        f"- generated_at: `{utc_now()}`",
        f"- candidate_count: `{len(candidates)}`",
        f"- proposal_count: `{len(proposals)}`",
        f"- weak_review_candidate_count: `{weak_count}`",
        f"- auto_apply_allowed_count: `{sum(1 for proposal in proposals if proposal.auto_apply_allowed)}`",
        "",
        "All proposals are review queue items. No source files, EXIF metadata, captions, sidecars, or existing tag tables were modified.",
        "",
        "## Proposals By Tag",
        "",
    ]
    by_tag: dict[str, int] = {}
    for proposal in proposals:
        by_tag[proposal.normalized_tag_value] = by_tag.get(proposal.normalized_tag_value, 0) + 1
    if not by_tag:
        lines.append("No proposals generated.")
    else:
        for tag, count in sorted(by_tag.items()):
            lines.append(f"- `{tag}`: {count}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _write_candidates_csv(candidates: list[CandidateItem], path: Path) -> Path:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "file_id",
                "logical_root",
                "relative_path",
                "folder_path",
                "filename",
                "candidate_type",
                "confidence_hint",
                "status",
                "reason",
                "existing_tags",
            ],
        )
        writer.writeheader()
        for candidate in candidates:
            writer.writerow(
                {
                    "file_id": candidate.file_id,
                    "logical_root": candidate.logical_root,
                    "relative_path": candidate.relative_path,
                    "folder_path": candidate.folder_path,
                    "filename": candidate.filename,
                    "candidate_type": candidate.candidate_type,
                    "confidence_hint": candidate.confidence_hint,
                    "status": candidate.status,
                    "reason": candidate.reason,
                    "existing_tags": ";".join(candidate.existing_tags),
                }
            )
    return path


def _write_proposals_csv(candidates: list[CandidateItem], path: Path) -> Path:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "file_id",
                "logical_root",
                "relative_path",
                "operation",
                "tag_namespace",
                "tag_value",
                "normalized_tag_value",
                "confidence",
                "confidence_label",
                "review_status",
                "auto_apply_allowed",
                "reason",
            ],
        )
        writer.writeheader()
        for candidate in candidates:
            for proposal in candidate.proposals:
                writer.writerow(
                    {
                        "file_id": candidate.file_id,
                        "logical_root": candidate.logical_root,
                        "relative_path": candidate.relative_path,
                        "operation": proposal.operation,
                        "tag_namespace": proposal.tag_namespace,
                        "tag_value": proposal.tag_value,
                        "normalized_tag_value": proposal.normalized_tag_value,
                        "confidence": proposal.confidence,
                        "confidence_label": proposal.confidence_label,
                        "review_status": "pending",
                        "auto_apply_allowed": proposal.auto_apply_allowed,
                        "reason": proposal.reason,
                    }
                )
    return path


def _write_evidence_json(candidates: list[CandidateItem], path: Path) -> Path:
    rows: list[dict[str, Any]] = []
    for candidate in candidates:
        for evidence in candidate.evidence:
            payload = evidence.to_dict()
            payload["file_id"] = candidate.file_id
            payload["logical_root"] = candidate.logical_root
            payload["relative_path"] = candidate.relative_path
            rows.append(payload)
    path.write_text(json.dumps(rows, ensure_ascii=True, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _write_review_html(candidates: list[CandidateItem], path: Path, run_key: str) -> Path:
    rows: list[tuple[str, str, CandidateItem, Any]] = []
    for candidate in candidates:
        for proposal in candidate.proposals:
            rows.append((proposal.normalized_tag_value, proposal.confidence_label, candidate, proposal))
    rows.sort(key=lambda item: (item[0], item[1], item[2].logical_root or "", item[2].relative_path or ""))

    body = [
        "<!doctype html>",
        "<html>",
        "<head>",
        '<meta charset="utf-8">',
        "<title>Tag Gap Audit Review</title>",
        "<style>",
        "body{font-family:Segoe UI,Arial,sans-serif;margin:24px;color:#1f2933;background:#f7f7f5}",
        "table{border-collapse:collapse;width:100%;background:white}",
        "th,td{border:1px solid #d9d9d2;padding:6px 8px;vertical-align:top;font-size:13px}",
        "th{background:#ecece5;text-align:left}",
        ".weak{color:#8a4b00;font-weight:600}",
        ".path{font-family:Consolas,monospace;font-size:12px;word-break:break-all}",
        ".group{margin-top:24px}",
        "</style>",
        "</head>",
        "<body>",
        f"<h1>Tag Gap Audit Review: {html.escape(run_key)}</h1>",
        f"<p>Generated {html.escape(utc_now())}. Review only. No images are embedded and no tag changes were applied.</p>",
    ]

    current_group: tuple[str, str] | None = None
    for tag, label, candidate, proposal in rows:
        group = (tag, label)
        if group != current_group:
            if current_group is not None:
                body.append("</tbody></table>")
            body.append(f'<h2 class="group">{html.escape(tag)} / {html.escape(label)}</h2>')
            body.append(
                "<table><thead><tr>"
                "<th>file_id</th><th>root</th><th>relative path</th><th>existing tags</th>"
                "<th>operation</th><th>proposed tag</th><th>reason</th><th>evidence</th>"
                "</tr></thead><tbody>"
            )
            current_group = group
        evidence_text = "; ".join(
            f"{item.evidence_type}:{item.evidence_value} ({item.strength})" for item in proposal.evidence
        )
        weak_class = ' class="weak"' if any(item.evidence_type == "weak_folder_name" for item in proposal.evidence) else ""
        body.append(
            "<tr>"
            f"<td>{candidate.file_id or ''}</td>"
            f"<td>{html.escape(candidate.logical_root or '')}</td>"
            f'<td class="path">{html.escape(candidate.relative_path or "")}</td>'
            f"<td>{html.escape('; '.join(candidate.existing_tags))}</td>"
            f"<td>{html.escape(proposal.operation)}</td>"
            f"<td>{html.escape(proposal.normalized_tag_value)}</td>"
            f"<td>{html.escape(proposal.reason)}</td>"
            f"<td{weak_class}>{html.escape(evidence_text)}</td>"
            "</tr>"
        )
    if current_group is not None:
        body.append("</tbody></table>")
    if not rows:
        body.append("<p>No proposals generated.</p>")
    body.extend(["</body>", "</html>"])
    path.write_text("\n".join(body) + "\n", encoding="utf-8")
    return path

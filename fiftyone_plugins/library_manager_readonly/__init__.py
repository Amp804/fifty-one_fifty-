from __future__ import annotations

import json

import fiftyone.operators as foo
import fiftyone.operators.types as types

from .api_client import safe_get


class LibraryManagerReadOnlyPanel(foo.Panel):
    @property
    def config(self):
        return foo.PanelConfig(
            name="library_manager_readonly_panel",
            label="Library Manager",
            help_markdown="Read-only panel backed by the local Library Manager API.",
            surfaces="grid modal",
        )

    def render(self, ctx):
        panel = types.Object()
        health = safe_get("/health", {"profile": "production"})
        roots = safe_get("/roots", {"profile": "production"})
        people = safe_get("/people", {"profile": "production", "limit": 10})
        gaps = safe_get("/processing/gaps", {"profile": "production", "limit": 10})
        decode = safe_get("/processing/decode-failures/summary", {"profile": "production"})
        providers = safe_get("/providers")

        panel.str(
            "overview",
            label="Overview",
            view=types.MarkdownView(),
            default=_overview_markdown(health, roots, people, gaps, decode, providers),
        )
        panel.str(
            "raw_status",
            label="Raw API Status",
            view=types.CodeView(language="json"),
            default=json.dumps(
                {
                    "health": health,
                    "roots": _trim(roots),
                    "people": _trim(people),
                    "processing_gaps": _trim(gaps),
                    "decode_summary": decode,
                    "providers": providers,
                },
                indent=2,
                default=str,
            ),
        )
        return types.Property(panel)


def _overview_markdown(health, roots, people, gaps, decode, providers) -> str:
    if not health.get("ok"):
        return "# Library Manager\n\nAPI unavailable. Start the local FastAPI service on `127.0.0.1`."
    root_items = roots.get("data") or []
    people_items = (people.get("data") or {}).get("items") or []
    gap_items = gaps.get("data") or []
    decode_data = decode.get("data") or {}
    provider_items = providers.get("data") or []
    configured_roots = [item for item in root_items if item.get("configured")]
    unavailable_roots = [item for item in configured_roots if item.get("path_status") != "available"]
    sqlite_only_roots = [item for item in root_items if item.get("source") == "sqlite_only"]
    return "\n".join(
        [
            "# Library Manager",
            "",
            "Read-only API client. SQLite remains authoritative; this panel does not write decisions.",
            "",
            f"- Roots: `{len(root_items)}`",
            f"- Configured roots: `{len(configured_roots)}`",
            f"- Unavailable configured roots: `{len(unavailable_roots)}`",
            f"- SQLite-only roots: `{len(sqlite_only_roots)}`",
            f"- People preview rows: `{len(people_items)}`",
            f"- Processing gap preview rows: `{len(gap_items)}`",
            f"- Decode failures: `{decode_data.get('total_failure_rows', 'unknown')}`",
            f"- Providers configured: `{len(provider_items)}`",
            "",
            "Root locations are managed by the local configuration utility included with the portable app.",
            "",
            "## Safety",
            "",
            "- No direct SQLite access from the plugin.",
            "- No source image modification.",
            "- No identity or tag write controls.",
        ]
    )


def _trim(payload):
    data = payload.get("data") if isinstance(payload, dict) else payload
    if isinstance(data, list):
        return data[:10]
    if isinstance(data, dict) and "items" in data and isinstance(data["items"], list):
        clone = dict(data)
        clone["items"] = clone["items"][:10]
        return clone
    return data


def register(plugin_context):
    plugin_context.register(LibraryManagerReadOnlyPanel)

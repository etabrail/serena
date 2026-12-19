"""Helpers for inspecting compact and shared field-usage JSON answers in tests."""

import json
from typing import Any

from serena.repl.api.lsp_api import LspFieldPathUsagesRenderer


def expand_field_usage_payload(answer: str) -> dict[str, Any]:
    """Decode one rendered field-usage body and inline any shared contexts or source lines."""
    body = answer.split("\n", 1)[1] if answer.startswith("WARNING: ") and "\n" in answer else answer
    for prefix in (LspFieldPathUsagesRenderer.COMPACT_PREFIX, LspFieldPathUsagesRenderer.COUNTS_PREFIX):
        if body.startswith(prefix):
            body = body.removeprefix(prefix)
            break
    payload: dict[str, Any] = json.loads(body)
    contexts: list[dict[str, Any]] = payload.pop("site_contexts", [])
    source_lines: list[dict[str, Any]] = payload.pop("source_lines", [])
    for category in ("producers", "readers", "existence_checks"):
        by_file = payload[category].get("by_file")
        if by_file is None:
            continue
        for relative_path, occurrences in by_file.items():
            for occurrence in occurrences:
                if "context_id" in occurrence:
                    context_id = occurrence.pop("context_id")
                    assert type(context_id) is int and 0 <= context_id < len(contexts)
                    shared = contexts[context_id]
                    assert shared["relative_path"] == relative_path
                    occurrence.update(
                        expression=shared["expression"],
                        scope=shared["enclosing_scope"],
                        syntax_kind=shared["syntax_kind"],
                        conditional=shared["conditional"],
                    )
                    if "via_helper" in shared:
                        occurrence["via_helper"] = shared["via_helper"]
                if "source_line" in occurrence:
                    source_line_id = occurrence.pop("source_line")
                    assert type(source_line_id) is int and 0 <= source_line_id < len(source_lines)
                    shared_line = source_lines[source_line_id]
                    assert shared_line["relative_path"] == relative_path
                    assert shared_line["line"] == occurrence["line"]
                    occurrence["snippet"] = shared_line["snippet"]
    return payload

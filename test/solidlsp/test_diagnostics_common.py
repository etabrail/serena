"""Unit tests for base ``SolidLanguageServer`` diagnostics handling.

No language markers: these use a local test double and run in catch-all CI
without requiring any external language server process.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock

from solidlsp import SolidLanguageServer
from solidlsp.ls_types import DiagnosticSeverity


class _DummySolidLanguageServer(SolidLanguageServer):
    """Minimal concrete subclass of ``SolidLanguageServer`` for unit tests."""

    def _create_base_initialize_params(self) -> dict:
        return {}

    def _start_server(self) -> None:
        pass


def _make_base_diagnostics_server(repo_root: Path) -> tuple[_DummySolidLanguageServer, Mock]:
    language_server = object.__new__(_DummySolidLanguageServer)
    language_server.repository_root_path = str(repo_root)
    language_server.server_started = True
    language_server._published_diagnostics = {}
    language_server._published_diagnostics_generation_by_uri = {}
    language_server._published_diagnostics_generation = 0
    language_server._published_diagnostics_condition = threading.Condition()

    server_mock = Mock()
    language_server.server = server_mock

    @contextmanager
    def open_file(_relative_path: str):
        yield Mock()

    language_server.open_file = open_file
    return language_server, server_mock


def test_empty_pull_on_default_non_authoritative_server_waits_for_published(tmp_path: Path, monkeypatch) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    target_file = repo_root / "sample.py"
    target_uri = target_file.as_uri()

    language_server, server_mock = _make_base_diagnostics_server(repo_root)
    assert language_server._supports_pull_diagnostics() is True
    assert language_server._is_pull_diagnostics_authoritative() is False

    wait_calls = 0
    orig_wait = language_server._wait_for_relevant_published_diagnostics

    def spy_wait(*args, **kwargs):
        nonlocal wait_calls
        wait_calls += 1
        return orig_wait(*args, **kwargs)

    monkeypatch.setattr(language_server, "_wait_for_relevant_published_diagnostics", spy_wait)

    def handle_pull(_params):
        language_server._observe_server_notification(
            "textDocument/publishDiagnostics",
            {
                "uri": target_uri,
                "diagnostics": [
                    {
                        "range": {"start": {"line": 2, "character": 0}, "end": {"line": 2, "character": 4}},
                        "severity": DiagnosticSeverity.Error,
                        "code": "E001",
                        "message": "Published error",
                    }
                ],
            },
        )
        return {"kind": "full", "items": []}

    server_mock.send.text_document_diagnostic.side_effect = handle_pull

    diagnostics = language_server.request_text_document_diagnostics("sample.py", min_severity=1)

    assert wait_calls == 1
    assert len(diagnostics) == 1
    assert diagnostics[0]["uri"] == target_uri
    assert diagnostics[0]["message"] == "Published error"
    assert diagnostics[0]["code"] == "E001"
    assert diagnostics[0]["severity"] == DiagnosticSeverity.Error


def test_diagnostic_report_filters_multiple_ranges_with_shared_severity_selection() -> None:
    diagnostics = [
        {
            "range": {"start": {"line": 1, "character": 0}, "end": {"line": 1, "character": 4}},
            "severity": 1,
            "message": "first",
        },
        {
            "range": {"start": {"line": 5, "character": 0}, "end": {"line": 5, "character": 4}},
            "severity": 2,
            "message": "shared",
        },
        {
            "range": {"start": {"line": 6, "character": 0}, "end": {"line": 4, "character": 4}},
            "severity": 1,
            "message": "inverted",
        },
        {
            "range": {"start": {"line": 5, "character": 0}, "end": {"line": 5, "character": 4}},
            "severity": 4,
            "message": "below threshold",
        },
        {
            "range": {"start": {"line": 10, "character": 0}, "end": {"line": 10, "character": 4}},
            "message": "implicit severity",
        },
    ]

    filtered = SolidLanguageServer.filter_diagnostic_report_for_ranges(
        diagnostics,
        [(0, 2), (4, 6), (1, 5), None, (10, -1)],
        min_severity=2,
    )

    assert [[item["message"] for item in group] for group in filtered] == [
        ["first"],
        ["shared", "inverted"],
        ["first", "shared", "inverted"],
        [],
        ["implicit severity"],
    ]


def test_pull_diagnostics_handles_omitted_severity_and_invalid_code(tmp_path: Path, monkeypatch) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    target_uri = (repo_root / "sample.py").as_uri()

    language_server, server_mock = _make_base_diagnostics_server(repo_root)
    assert language_server._is_pull_diagnostics_authoritative() is False

    wait_calls = 0
    orig_wait = language_server._wait_for_relevant_published_diagnostics

    def spy_wait(*args, **kwargs):
        nonlocal wait_calls
        wait_calls += 1
        return orig_wait(*args, **kwargs)

    monkeypatch.setattr(language_server, "_wait_for_relevant_published_diagnostics", spy_wait)

    item_range = {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}}
    server_mock.send.text_document_diagnostic.return_value = {
        "kind": "full",
        "items": [
            {"range": item_range, "message": "Omitted optional fields"},
            {"range": item_range, "message": "Bool code ignored", "code": True},
            {"range": item_range, "message": "Dict code ignored", "severity": None, "code": {"value": "X"}},
            {"range": item_range, "message": "Valid warning", "severity": 2, "code": "W001", "source": "lint"},
            {"range": item_range, "message": "Valid int code", "severity": 1, "code": 42},
        ],
    }

    strict_diagnostics = language_server.request_text_document_diagnostics("sample.py", min_severity=1)
    assert wait_calls == 0
    assert [d["message"] for d in strict_diagnostics] == [
        "Omitted optional fields",
        "Bool code ignored",
        "Dict code ignored",
        "Valid int code",
    ]
    for diag in strict_diagnostics[:3]:
        assert diag["uri"] == target_uri
        assert "severity" not in diag
        assert "code" not in diag
        assert "source" not in diag
    assert strict_diagnostics[3]["severity"] == 1
    assert strict_diagnostics[3]["code"] == 42

    all_diagnostics = language_server.request_text_document_diagnostics("sample.py", min_severity=2)
    assert len(all_diagnostics) == 5
    warning_diag = next(d for d in all_diagnostics if d["message"] == "Valid warning")
    assert warning_diag["severity"] == 2
    assert warning_diag["code"] == "W001"
    assert warning_diag["source"] == "lint"

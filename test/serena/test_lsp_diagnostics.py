# SPDX-License-Identifier: GPL-3.0-or-later

from unittest.mock import MagicMock

from serena.lsp.lsp_diagnostics import DiagnosticsDiff, EditedFilePath, PublishedDiagnosticsSnapshot
from solidlsp import ls_types


def _make_diag(message: str, line: int = 0, severity: int = 2) -> ls_types.Diagnostic:
    return {
        "uri": "file:///repo/demo.m",
        "range": {"start": {"line": line, "character": 0}, "end": {"line": line, "character": 5}},
        "severity": severity,
        "message": message,
    }


def test_diagnostics_diff_uses_pull_diagnostics_directly_when_authoritative() -> None:
    before_diag = _make_diag("existing warning", line=1)
    after_diag = _make_diag("new warning", line=3)

    ls = MagicMock()
    ls.is_pull_diagnostics_authoritative.return_value = True
    ls.get_published_diagnostics_generation.return_value = 0
    ls.request_text_document_diagnostics.side_effect = [[before_diag], [before_diag, after_diag]]

    retriever = MagicMock()
    retriever.get_language_server.return_value = ls
    owner = MagicMock()
    owner.get_name_path.return_value = "demoFn"
    retriever.find_diagnostic_owner_symbol.return_value = owner

    edited = [EditedFilePath("demo.m", "demo.m")]
    before = PublishedDiagnosticsSnapshot(edited, retriever)
    diff = DiagnosticsDiff(before, edited, retriever)

    # Pull-authoritative servers (e.g. MATLAB) must never stall waiting on publishDiagnostics
    ls.get_cached_published_text_document_diagnostics.assert_not_called()
    ls.request_published_text_document_diagnostics.assert_not_called()
    assert ls.request_text_document_diagnostics.call_count == 2

    grouped = diff.get_grouped_diagnostics().get_dict()
    assert list(grouped.keys()) == ["demo.m"]
    assert list(grouped["demo.m"]["Warning"].keys()) == ["demoFn"]
    assert [d["message"] for d in grouped["demo.m"]["Warning"]["demoFn"]] == ["new warning"]


def test_diagnostics_diff_uses_published_diagnostics_first_when_pull_not_authoritative() -> None:
    after_diag = _make_diag("pushed error", line=2, severity=1)

    ls = MagicMock()
    ls.is_pull_diagnostics_authoritative.return_value = False
    ls.get_published_diagnostics_generation.return_value = 4
    ls.get_cached_published_text_document_diagnostics.return_value = []
    ls.request_published_text_document_diagnostics.return_value = [after_diag]

    retriever = MagicMock()
    retriever.get_language_server.return_value = ls
    retriever.find_diagnostic_owner_symbol.return_value = None

    edited = [EditedFilePath("demo.py", "demo.py")]
    before = PublishedDiagnosticsSnapshot(edited, retriever)
    diff = DiagnosticsDiff(before, edited, retriever)

    ls.get_cached_published_text_document_diagnostics.assert_called_once()
    ls.request_published_text_document_diagnostics.assert_called_once()
    ls.request_text_document_diagnostics.assert_not_called()

    grouped = diff.get_grouped_diagnostics().get_dict()
    assert [d["message"] for d in grouped["demo.py"]["Error"]["<file>"]] == ["pushed error"]

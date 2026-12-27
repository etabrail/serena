# SPDX-License-Identifier: MIT
"""Unit tests for ``SolidLanguageServer.request_referencing_symbols`` driven by scripted LSP responses.

No language markers: the language server process is replaced by a test double, so these run in catch-all.
"""

import os
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

from solidlsp import ls_types
from solidlsp.language_servers.angular_language_server import AngularLanguageServer
from solidlsp.language_servers.astro_language_server import AstroLanguageServer
from solidlsp.language_servers.svelte_language_server import SvelteLanguageServer
from solidlsp.language_servers.vue_language_server import VueLanguageServer
from solidlsp.ls import ReferenceLocationsResult, SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.ls_process import LanguageServerInterface
from solidlsp.lsp_protocol_handler.server import StringDict
from solidlsp.navigation import ReferenceCoverage
from solidlsp.settings import SolidLSPSettings

_TARGET_SOURCE = "def run():\n    return 1\n"
_CALLER_SOURCE = "import target\n\n\ndef run():\n    return target.run()\n"


class _ScriptedLanguageServer(SolidLanguageServer):
    """Language server whose LSP requests are answered from scripted responses instead of a real server process."""

    def __init__(self, repository_root_path: Path, references: list[dict], document_symbols: dict[str, list[dict]]) -> None:
        """
        :param repository_root_path: the root of the repository containing the referenced files.
        :param references: the ``textDocument/references`` response (in the order given).
        :param document_symbols: the ``textDocument/documentSymbol`` responses, keyed by file URI.
        """
        self._references = references
        self._document_symbols = document_symbols
        settings = SolidLSPSettings(solidlsp_dir=str(repository_root_path / ".solidlsp"), project_data_path=str(repository_root_path))
        super().__init__(LanguageServerConfig(LanguageServerId.PYTHON), str(repository_root_path), "python", settings)
        self.server_started = True

    def _create_language_server_interface(self, logging_fn: Callable[[str, str, StringDict | str], None] | None) -> LanguageServerInterface:
        server = MagicMock()
        server.send.references.side_effect = lambda _params: self._references
        server.send.document_symbol.side_effect = lambda params: self._document_symbols[params["textDocument"]["uri"]]
        return server

    def _start_server(self) -> None:
        raise AssertionError("Not used in this test")

    def _create_base_initialize_params(self) -> dict:
        return {}

    def _get_wait_time_for_cross_file_referencing(self) -> float:
        return 0


def _range(start_line: int, start_col: int, end_line: int, end_col: int) -> dict:
    return {"start": {"line": start_line, "character": start_col}, "end": {"line": end_line, "character": end_col}}


def _function_symbol(name: str, range_d: dict, selection_range: dict) -> dict:
    return {"name": name, "kind": ls_types.SymbolKind.Function, "range": range_d, "selectionRange": selection_range, "children": []}


def test_referencing_symbols_with_same_name_as_target_listed_after_its_declaration(tmp_path: Path) -> None:
    """Callers named like the target (``first.run`` and ``second.run`` calling ``target.run``) are all returned
    when the language server lists them after the target's declaration (as e.g. the Gleam LS does).
    """
    for name, source in (("target", _TARGET_SOURCE), ("first", _CALLER_SOURCE), ("second", _CALLER_SOURCE)):
        (tmp_path / f"{name}.py").write_text(source, encoding="utf-8")
    uri = {name: (tmp_path / f"{name}.py").as_uri() for name in ("target", "first", "second")}

    # the declaration `run` (line 0, col 4) comes first, followed by the calls `target.run()` (line 4, col 18)
    references = [
        {"uri": uri["target"], "range": _range(0, 4, 0, 7)},
        {"uri": uri["first"], "range": _range(4, 18, 4, 21)},
        {"uri": uri["second"], "range": _range(4, 18, 4, 21)},
    ]
    document_symbols = {
        uri["target"]: [_function_symbol("run", _range(0, 0, 1, 12), _range(0, 4, 0, 7))],
        uri["first"]: [_function_symbol("run", _range(3, 0, 4, 23), _range(3, 4, 3, 7))],
        uri["second"]: [_function_symbol("run", _range(3, 0, 4, 23), _range(3, 4, 3, 7))],
    }
    language_server = _ScriptedLanguageServer(tmp_path, references, document_symbols)

    refs = language_server.request_referencing_symbols("target.py", 0, 4, include_imports=False)

    callers = {(ref.symbol["location"]["relativePath"], ref.symbol["name"]) for ref in refs}
    assert callers == {("first.py", "run"), ("second.py", "run")}, f"Expected both same-named callers, got {callers}"


def _create_server_not_reporting_declarations(repository_root_path: Path) -> _ScriptedLanguageServer:
    """
    :param repository_root_path: the root of the repository, in which the files are created
    :return: a server which reports only the implementation of ``target.run`` in ``first`` as a reference to it
        (as the TypeScript servers do for interface members)
    """
    for name in ("target", "first"):
        (repository_root_path / f"{name}.py").write_text(_TARGET_SOURCE, encoding="utf-8")
    uri = {name: (repository_root_path / f"{name}.py").as_uri() for name in ("target", "first")}
    symbol = _function_symbol("run", _range(0, 0, 1, 12), _range(0, 4, 0, 7))
    return _ScriptedLanguageServer(
        repository_root_path,
        references=[{"uri": uri["first"], "range": _range(0, 4, 0, 7)}],
        document_symbols={uri["target"]: [symbol], uri["first"]: [symbol]},
    )


def test_implementation_with_same_name_as_target_is_returned(tmp_path: Path) -> None:
    """An implementation, which has the name and the kind of the target, must not be taken for an import of it."""
    language_server = _create_server_not_reporting_declarations(tmp_path)

    refs = language_server.request_referencing_symbols("target.py", 0, 4, include_imports=False)

    assert [(ref.symbol["location"]["relativePath"], ref.symbol["name"]) for ref in refs] == [("first.py", "run")]


def test_target_is_included_if_declarations_are_not_reported(tmp_path: Path) -> None:
    language_server = _create_server_not_reporting_declarations(tmp_path)

    refs = language_server.request_referencing_symbols("target.py", 0, 4, include_imports=False, include_self=True)

    assert [ref.symbol["location"]["relativePath"] for ref in refs] == ["target.py", "first.py"]


def test_referencing_symbols_with_status_preserves_dropped_locations_when_empty(tmp_path: Path) -> None:
    """Dropped locations downgrade complete -> partial and remain preserved even when no valid locations survive."""
    (tmp_path / "target.py").write_text(_TARGET_SOURCE, encoding="utf-8")
    missing_uri = (tmp_path / "deleted_caller.py").as_uri()
    references = [
        {"uri": missing_uri, "range": _range(1, 0, 1, 3)},
        {"uri": "untitled:scratch.py", "range": _range(0, 0, 0, 3)},
    ]
    document_symbols = {
        (tmp_path / "target.py").as_uri(): [_function_symbol("run", _range(0, 0, 1, 12), _range(0, 4, 0, 7))],
    }
    language_server = _ScriptedLanguageServer(tmp_path, references, document_symbols)

    result = language_server.request_referencing_symbols_with_status("target.py", 0, 4, include_imports=False)

    assert result.references == []
    assert result.coverage.status == "partial"
    assert {d.reason for d in result.coverage.dropped_locations} == {"nonexistent_path", "invalid_item"}
    assert "Dropped 2 reference location(s)" in (result.coverage.reason or "")


def test_subclass_overriding_only_request_references_reports_partial_status(tmp_path: Path) -> None:
    class _LegacyOverrideServer(_ScriptedLanguageServer):
        def request_references(self, relative_file_path: str, line: int, column: int) -> list[ls_types.Location]:
            return super().request_references(relative_file_path, line, column)

    (tmp_path / "target.py").write_text(_TARGET_SOURCE, encoding="utf-8")
    ls = _LegacyOverrideServer(tmp_path, [], {})

    result = ls.request_references_with_status("target.py", 0, 4)

    assert result.locations == []
    assert result.coverage.status == "partial"
    assert "without implementing request_references_with_status" in (result.coverage.reason or "")


def test_angular_references_with_status_propagates_primary_drops_and_companion_failure(tmp_path: Path) -> None:
    (tmp_path / "comp.ts").write_text("export class Comp {}\n", encoding="utf-8")
    missing_uri = (tmp_path / "gone.ts").as_uri()

    ng = object.__new__(AngularLanguageServer)
    ng.repository_root_path = str(tmp_path)
    ng._abs_workspace_folders_all = [str(tmp_path.resolve())]
    ng.server_started = True
    ng._has_waited_for_cross_file_references = True
    ng.ls_id = LanguageServerId.ANGULAR
    ng.open_file_buffers = {}
    ng._encoding = "utf-8"

    server = MagicMock()
    server.send.references.return_value = [{"uri": missing_uri, "range": _range(0, 0, 0, 4)}]
    ng.server = server

    @contextmanager
    def open_file(_rel: str):
        yield MagicMock()

    ts_companion = MagicMock()
    ts_companion.open_file.side_effect = open_file
    ts_companion.request_references_with_status.side_effect = RuntimeError("companion crashed")
    ng._ts_server = ts_companion

    ng_any = cast(Any, ng)
    ng_any.open_file = open_file
    ng_any.is_ignored_path = lambda _rel, **_kw: False

    result = ng.request_references_with_status("comp.ts", 0, 13)

    assert result.coverage.status == "partial"
    assert result.locations == []
    assert len(result.coverage.dropped_locations) == 1
    assert result.coverage.dropped_locations[0].reason == "nonexistent_path"
    assert "Companion TS server failed" in (result.coverage.reason or "")

    # preserve both sources of missing coverage through the symbol projection
    ts_companion.request_references_with_status.side_effect = None
    ts_companion.request_references_with_status.return_value = ReferenceLocationsResult(
        locations=[],
        coverage=ReferenceCoverage(
            failed_files=((tmp_path.parent / "outside.ts").as_uri(),),
            coverage_causes=("failed_files", "workspace_discovery"),
        ),
    )
    symbols = ng.request_referencing_symbols_with_status("comp.ts", 0, 13)
    assert symbols.coverage.status == "partial"
    assert symbols.coverage.coverage_causes == ("failed_files", "workspace_discovery")
    assert [d.reason for d in symbols.coverage.dropped_locations] == ["nonexistent_path"]
    assert [(d.kind, d.reason) for d in symbols.coverage.dropped_diagnostics] == [("failed_files", "outside_repository")]


def test_vue_references_combine_drops_from_symbol_and_file_lookups(tmp_path: Path) -> None:
    vue = object.__new__(VueLanguageServer)
    vue.repository_root_path = str(tmp_path)
    vue._ls_operational_ready_event = MagicMock()
    vue._ts_server = ts = MagicMock()
    vue.server = volar = MagicMock()
    cast(Any, vue).open_file = MagicMock()
    ts.handler.send.references.return_value = [{"uri": (tmp_path.parent / "outside.ts").as_uri(), "range": _range(1, 0, 1, 3)}]
    volar.send_request.return_value = [{"uri": (tmp_path.parent / "outside.vue").as_uri(), "range": _range(3, 1, 3, 4)}]

    result = vue.request_references_with_status("App.vue", 0, 1)

    assert result.coverage.status == "partial"
    assert [d.reason for d in result.coverage.dropped_locations] == ["outside_repository", "outside_repository"]


def test_open_file_buffer_resyncs_on_reverted_mtime_and_same_mtime_size_change(tmp_path: Path) -> None:
    caller = tmp_path / "caller.py"
    caller.write_text("def a():\n    return 1\n", encoding="utf-8")
    ls = _ScriptedLanguageServer(tmp_path, [], {})
    notify = cast(Any, ls.server.notify)

    with ls.open_file("caller.py") as fb:
        assert fb.version == 0
        notify.did_open_text_document.assert_called_once()
        notify.did_change_text_document.assert_not_called()

        # 1. Reverted mtime edit while buffer remains open
        orig_stat = caller.stat()
        caller.write_text("def a():\n    return 2\n", encoding="utf-8")
        os.utime(caller, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns - 60_000_000_000))

        assert ls.resync_open_buffer_for_path(caller) is True
        assert fb.version == 1
        assert "return 2" in fb.contents
        assert notify.did_change_text_document.call_count == 1

        # 2. Same mtime_ns with different file size while buffer remains open
        prev_stat = caller.stat()
        caller.write_text("def a():\n    return 2 + 3\n", encoding="utf-8")
        os.utime(caller, ns=(prev_stat.st_atime_ns, prev_stat.st_mtime_ns))

        assert ls.resync_open_buffer_for_path(caller) is True
        assert fb.version == 2
        assert "return 2 + 3" in fb.contents
        assert notify.did_change_text_document.call_count == 2


def test_instance_mock_request_references_keeps_complete_status(tmp_path: Path) -> None:
    (tmp_path / "target.py").write_text(_TARGET_SOURCE, encoding="utf-8")
    ls = _ScriptedLanguageServer(tmp_path, [], {})
    ls_any = cast(Any, ls)
    ls_any.request_references = MagicMock(return_value=[])

    result = ls.request_references_with_status("target.py", 0, 4)

    assert result.locations == []
    assert result.coverage.status == "complete"
    assert result.coverage.symbol_scope == "workspace"
    ls_any.request_references.assert_called_once_with("target.py", 0, 4)


def test_astro_references_with_status_marks_partial_when_companion_unavailable(tmp_path: Path) -> None:
    (tmp_path / "util.ts").write_text("export const x = 1;\n", encoding="utf-8")
    (tmp_path / "Card.astro").write_text("---\nconst x = 1;\n---\n", encoding="utf-8")

    astro = object.__new__(AstroLanguageServer)
    astro.repository_root_path = str(tmp_path)
    astro._abs_workspace_folders_all = [str(tmp_path.resolve())]
    astro.server_started = True
    astro._has_waited_for_cross_file_references = True
    astro.ls_id = LanguageServerId.ASTRO
    astro.open_file_buffers = {}
    astro._encoding = "utf-8"
    astro._ts_server = None

    server = MagicMock()
    server.send.references.return_value = []
    astro.server = server

    @contextmanager
    def open_file(_rel: str):
        yield MagicMock()

    astro_any = cast(Any, astro)
    astro_any.open_file = open_file
    astro_any.is_ignored_path = lambda _rel, **_kw: False

    ts_res = astro.request_references_with_status("util.ts", 0, 13)
    assert ts_res.coverage.status == "partial"
    assert "Companion TypeScript server is unavailable" in (ts_res.coverage.reason or "")

    astro_res = astro.request_references_with_status("Card.astro", 1, 6)
    assert astro_res.coverage.status == "partial"
    assert "Companion TypeScript server is unavailable" in (astro_res.coverage.reason or "")


def test_svelte_references_with_status_companion_unavailable_and_malformed_aux_responses(tmp_path: Path) -> None:
    (tmp_path / "util.ts").write_text("export const x = 1;\n", encoding="utf-8")
    (tmp_path / "App.svelte").write_text("<script>export let x = 1;</script>\n", encoding="utf-8")

    svelte = object.__new__(SvelteLanguageServer)
    svelte.repository_root_path = str(tmp_path)
    svelte._abs_workspace_folders_all = [str(tmp_path.resolve())]
    svelte.server_started = True
    svelte._has_waited_for_cross_file_references = True
    svelte.ls_id = LanguageServerId.SVELTE
    svelte.open_file_buffers = {}
    svelte._encoding = "utf-8"
    svelte._ts_server = None

    server = MagicMock()
    server.send.references.return_value = []
    svelte.server = server

    @contextmanager
    def open_file(_rel: str):
        yield MagicMock()

    svelte_any = cast(Any, svelte)
    svelte_any.open_file = open_file
    svelte_any.is_ignored_path = lambda _rel, **_kw: False

    # 1. TS file with unavailable companion + valid empty $/getFileReferences -> partial (and svelteserver never queried directly)
    server.send_request.return_value = []
    ts_unavail = svelte.request_references_with_status("util.ts", 0, 13)
    assert ts_unavail.coverage.status == "partial"
    assert "Companion TypeScript server is unavailable" in (ts_unavail.coverage.reason or "")
    server.send.references.assert_not_called()

    # 2. TS file with malformed $/getFileReferences (non-list dict) -> partial mentioning $/getFileReferences
    server.send_request.return_value = {"unexpected": True}
    ts_bad_aux = svelte.request_references_with_status("util.ts", 0, 13)
    assert ts_bad_aux.coverage.status == "partial"
    assert "$/getFileReferences" in (ts_bad_aux.coverage.reason or "")
    server.send.references.assert_not_called()

    # 3. .svelte file with malformed $/getComponentReferences (non-list string) -> partial mentioning $/getComponentReferences
    server.send_request.return_value = "not-a-list"
    svelte_bad_aux = svelte.request_references_with_status("App.svelte", 0, 19)
    assert svelte_bad_aux.coverage.status == "partial"
    assert "$/getComponentReferences" in (svelte_bad_aux.coverage.reason or "")

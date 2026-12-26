"""Behavior-anchored regression tests for SolidLSP composite lifecycle, buffer sync, and encoding integrity."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from solidlsp import ls_types
from solidlsp.language_servers.angular_language_server import AngularLanguageServer
from solidlsp.language_servers.astro_language_server import AstroLanguageServer
from solidlsp.language_servers.godot_language_server import GodotLanguageServer
from solidlsp.language_servers.matlab_refusal import MatlabMutationRefusal
from solidlsp.language_servers.svelte_language_server import SvelteLanguageServer
from solidlsp.language_servers.typescript_language_server import TypeScriptLanguageServer
from solidlsp.language_servers.vue_language_server import VueLanguageServer
from solidlsp.ls import LSPFileBuffer, RenameRefusal, SolidLanguageServer, SymbolBody, SymbolBodyFactory
from solidlsp.ls_utils import TextUtils
from solidlsp.lsp_protocol_handler.lsp_types import FileChangeType


class _FakeCompositeLS(SolidLanguageServer):
    """Minimal concrete SolidLanguageServer with configurable companion servers for lifecycle tests."""

    def __init__(self, repo_root: Path, companions: tuple[SolidLanguageServer, ...] = ()) -> None:
        self.ls_id = "fake-composite"
        self.repository_root_path = str(repo_root)
        self._encoding = "utf-8"
        self.server_started = True
        self.open_file_buffers: dict[str, LSPFileBuffer] = {}
        self._companions = companions
        self.server_mock = MagicMock()
        self.server_mock.is_running.return_value = True
        self.server_mock.notify = MagicMock()
        self.server = self.server_mock
        self._published_diagnostics = {}
        self._raw_published_diagnostics = {}
        self._published_diagnostics_generation = 0
        self._published_diagnostics_generation_by_uri = {}
        self._published_diagnostics_condition = MagicMock()
        self._published_diagnostics_condition.__enter__ = MagicMock(return_value=None)
        self._published_diagnostics_condition.__exit__ = MagicMock(return_value=False)
        self._has_waited_for_cross_file_references = False
        self._abs_workspace_folders_all = [repo_root.resolve()]
        self._start_hook: Callable[[], None] | None = None
        self.stop_called = False
        self.created_notifications: list[list[str]] = []

    def _iter_companion_servers(self) -> tuple[SolidLanguageServer, ...]:
        return self._companions

    def _create_base_initialize_params(self) -> dict:
        return {}

    def _start_server(self) -> None:
        if self._start_hook is not None:
            self._start_hook()

    def stop(self, shutdown_timeout: float = 2.0) -> None:
        self.stop_called = True
        for companion in self._companions:
            companion.stop(shutdown_timeout)
        super().stop(shutdown_timeout)

    def _get_language_id_for_file(self, relative_file_path: str) -> str:
        return "typescript"

    def notify_files_created(self, relative_file_paths) -> None:
        self.created_notifications.append(list(relative_file_paths))
        super().notify_files_created(relative_file_paths)


def test_start_stops_partially_started_composite_server_on_failure(tmp_path: Path) -> None:
    companion = _FakeCompositeLS(tmp_path)
    companion.server_mock.is_running.return_value = False  # companion not running -> composite is_running() is False
    primary = _FakeCompositeLS(tmp_path, companions=(companion,))
    primary.server_mock.is_running.return_value = True  # primary already spawned!

    def _fail_after_spawn() -> None:
        raise RuntimeError("companion init failed")

    primary._start_hook = _fail_after_spawn
    with pytest.raises(RuntimeError, match="companion init failed"):
        primary.start()

    assert primary.stop_called is True
    assert companion.stop_called is True
    primary.server_mock.stop.assert_called_once()


def test_companion_reservation_and_watched_file_propagation(tmp_path: Path) -> None:
    target = tmp_path / "src" / "app.ts"
    target.parent.mkdir(parents=True)
    target.write_text("export const x = 1;\n", encoding="utf-8")

    companion = _FakeCompositeLS(tmp_path)
    primary = _FakeCompositeLS(tmp_path, companions=(companion,))

    # Companion holds a workspace activation buffer; primary reserve_paths must close it and reserve on companion too.
    with companion.open_file("src/app.ts") as c_fb:
        c_fb._is_workspace_activation_buffer = True
        assert len(primary.get_open_buffers_affecting_paths([target])) == 1

        with primary.reserve_paths([target], require_no_open_buffers=True) as token:
            assert primary.is_path_reserved(target, ignore_owner=True) is True
            assert companion.is_path_reserved(target, ignore_owner=True) is True
            assert len(companion.open_file_buffers) == 0

            prefix_key = primary.add_reserved_prefix(token, tmp_path / "staging")
            assert companion.is_path_reserved(tmp_path / "staging" / "a.ts", ignore_owner=True) is True
            primary.remove_reserved_prefix(token, prefix_key)
            assert companion.is_path_reserved(tmp_path / "staging" / "a.ts", ignore_owner=True) is False

        assert companion.is_path_reserved(target, ignore_owner=True) is False

    primary.notify_watched_files_changed({"changes": [{"uri": target.as_uri(), "type": FileChangeType.Changed}]})
    primary.server_mock.notify.did_change_watched_files.assert_called_once()
    companion.server_mock.notify.did_change_watched_files.assert_called_once()

    primary.notify_files_created(["src/new.ts"])
    assert companion.created_notifications == [["src/new.ts"]]


def test_companion_buffer_mutation_forwarding_matches_path_identity_without_crashing(tmp_path: Path) -> None:
    target = tmp_path / "Foo.ts"
    target.write_text("const a = 1;\n", encoding="utf-8")

    companion = _FakeCompositeLS(tmp_path)
    primary = _FakeCompositeLS(tmp_path, companions=(companion,))

    # Open on companion with different case on Windows (or same file on POSIX)
    companion_rel = "foo.ts" if sys.platform == "win32" else "Foo.ts"
    with primary.open_file("Foo.ts") as p_fb, companion.open_file(companion_rel) as c_fb:
        primary.set_file_buffer_contents("Foo.ts", "const a = 2;\n")
        assert p_fb.contents == "const a = 2;\n"
        assert c_fb.contents == "const a = 2;\n"

        primary.insert_text_at_position("Foo.ts", 0, 0, "// header\n")
        assert c_fb.contents == "// header\nconst a = 2;\n"

        primary.delete_text_between_positions("Foo.ts", {"line": 0, "character": 0}, {"line": 1, "character": 0})
        assert c_fb.contents == "const a = 2;\n"

        primary.mark_file_buffer_saved("Foo.ts")
        assert c_fb._is_dirty_in_memory is False


def test_mark_saved_to_disk_normalizes_crlf_and_cr_and_resyncs_open_ls(tmp_path: Path) -> None:
    target = tmp_path / "sample.py"
    target.write_text("a = 1\nb = 2\n", encoding="utf-8")

    ls = _FakeCompositeLS(tmp_path)
    with ls.open_file("sample.py") as fb:
        ls.set_file_buffer_contents("sample.py", "a = 1\r\nb = 2\rc = 3\n")
        ls.server_mock.notify.did_change_text_document.reset_mock()

        # Persist LF text to disk and mark saved while buffer remains open in LS
        target.write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
        fb.mark_saved_to_disk()

        assert fb.contents == "a = 1\nb = 2\nc = 3\n"
        assert fb._is_dirty_in_memory is False
        assert ls.server_mock.notify.did_change_text_document.call_count == 1
        sent_text = ls.server_mock.notify.did_change_text_document.call_args.args[0]["contentChanges"][0]["text"]
        assert sent_text == "a = 1\nb = 2\nc = 3\n"


def test_typescript_trailing_semicolon_extension_handles_non_bmp_utf16_columns() -> None:
    line = 'const s = "😀";'
    # UTF-16 offset right before ';' is 14 (emoji takes 2 UTF-16 code units, 1 code point)
    end_utf16 = TextUtils.codepoint_col_to_utf16_col(line, len(line) - 1)
    assert end_utf16 == 14

    symbol = cast(
        ls_types.UnifiedSymbolInformation,
        {
            "name": "s",
            "kind": ls_types.SymbolKind.Variable,
            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": end_utf16}},
            "selectionRange": {"start": {"line": 0, "character": 6}, "end": {"line": 0, "character": 7}},
            "location": {"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": end_utf16}}},
        },
    )
    fake_fb = cast(LSPFileBuffer, SimpleNamespace(split_lines=lambda: [line]))
    body_factory = SymbolBodyFactory(fake_fb)

    ts_ls = TypeScriptLanguageServer.__new__(TypeScriptLanguageServer)
    extended = ts_ls._extend_ts_symbol_range_to_include_trailing_semicolon(symbol, [line], body_factory)
    assert extended["range"]["end"]["character"] == end_utf16 + 1
    body = extended["body"]
    assert isinstance(body, SymbolBody)
    assert body.get_text() == line


def test_godot_fix_symbol_ranges_uses_utf16_and_preserves_shared_range_dicts() -> None:
    line = 'var s = "😀"'
    utf16_len = TextUtils.codepoint_col_to_utf16_col(line, len(line))
    assert utf16_len == len(line) + 1

    raw_range = {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": utf16_len + 1}}
    symbol: dict[str, Any] = {
        "name": "s",
        "kind": ls_types.SymbolKind.Variable,
        "range": raw_range,
        "selectionRange": raw_range,
        "location": {"range": raw_range},
    }
    fake_fb = cast(LSPFileBuffer, SimpleNamespace(split_lines=lambda: [line]))
    body_factory = SymbolBodyFactory(fake_fb)
    symbol["body"] = body_factory.create_symbol_body(cast(ls_types.UnifiedSymbolInformation, symbol))

    GodotLanguageServer._fix_symbol_ranges(symbol, [line], body_factory)

    # Shared raw dict was not mutated in place
    assert raw_range["end"]["character"] == utf16_len + 1
    # Symbol ranges were corrected to exact UTF-16 line length and body updated
    assert symbol["range"]["end"]["character"] == utf16_len
    assert symbol["location"]["range"]["end"]["character"] == utf16_len
    body = symbol["body"]
    assert isinstance(body, SymbolBody)
    assert body.get_text() == line


def test_angular_request_raw_document_symbols_uses_dirty_in_memory_contents(tmp_path: Path) -> None:
    ts_file = tmp_path / "comp.ts"
    ts_file.write_text("export class OldName {}\n", encoding="utf-8")

    observed_contents: list[str] = []

    class _RecordingCompanion(_FakeCompositeLS):
        def _request_raw_document_symbols(self, relative_file_path: str, file_data: LSPFileBuffer | None):
            assert file_data is not None
            observed_contents.append(file_data.contents)
            return []

    ts_companion = _RecordingCompanion(tmp_path)
    primary = _FakeCompositeLS(tmp_path, companions=(ts_companion,))

    with primary.open_file("comp.ts") as dirty_fb:
        primary.set_file_buffer_contents("comp.ts", "export class NewName {}\n")
        AngularLanguageServer._request_companion_raw_document_symbols(ts_companion, "comp.ts", dirty_fb)

    assert observed_contents == ["export class NewName {}\n"]


def test_vue_astro_svelte_reference_deduplication_folds_case_on_windows() -> None:
    path_a = "C:\\repo\\src\\App.vue" if os.name == "nt" else "/repo/src/App.vue"
    path_b = "c:\\repo\\src\\app.vue" if os.name == "nt" else "/repo/src/App.vue"
    loc_a = cast(
        ls_types.Location,
        {
            "uri": "file:///C:/repo/src/App.vue",
            "absolutePath": path_a,
            "range": {"start": {"line": 2, "character": 4}, "end": {"line": 2, "character": 8}},
        },
    )
    loc_b = cast(
        ls_types.Location,
        {
            "uri": "file:///c%3A/repo/src/app.vue",
            "absolutePath": path_b,
            "range": {"start": {"line": 2, "character": 4}, "end": {"line": 2, "character": 8}},
        },
    )
    assert len(AstroLanguageServer._deduplicate_reference_locations([loc_a], [loc_b])) == 1
    assert len(SvelteLanguageServer._deduplicate_reference_locations([loc_a], [loc_b])) == 1


def test_vue_astro_svelte_delegate_published_diagnostics_to_ts_companion() -> None:
    for cls in (VueLanguageServer, AstroLanguageServer, SvelteLanguageServer):
        ls = cls.__new__(cls)
        ts_companion = MagicMock()
        ts_companion.get_published_diagnostics_generation.return_value = 7
        ts_companion.get_cached_published_text_document_diagnostics.return_value = []
        ls._ts_server = ts_companion
        assert ls.get_published_diagnostics_generation("src/app.ts") == 7
        assert ls.get_cached_published_text_document_diagnostics("src/app.ts") == []
        ts_companion.get_published_diagnostics_generation.assert_called_once_with("src/app.ts")
        ts_companion.get_cached_published_text_document_diagnostics.assert_called_once_with("src/app.ts", 0, -1, 4)


def test_matlab_refusal_accepts_external_restricts_subclassing() -> None:
    ls_mock = MagicMock()
    decoder = MatlabMutationRefusal(ls_mock, "matlab/planMutation")
    refusal = decoder.decode(
        {
            "outcome": "refused",
            "code": "unsupported",
            "reasonCode": "external_restricts_subclassing",
            "scan": "complete",
            "failedFiles": [],
            "skippedFiles": [],
            "unresolvedCandidates": [],
            "blockingSites": [],
            "collisions": [],
        },
        operation="rename",
    )
    assert isinstance(refusal, RenameRefusal)
    assert refusal.reason_code == "external_restricts_subclassing"

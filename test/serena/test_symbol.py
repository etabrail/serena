from contextlib import nullcontext
from unittest.mock import MagicMock

import pytest

from serena.jetbrains.jetbrains_types import SymbolDTO, SymbolDTOKey
from serena.project import Project
from serena.symbol import (
    LanguageServerSymbol,
    LanguageServerSymbolLocation,
    LanguageServerSymbolRetriever,
    NamePathComponent,
    NamePathMatcher,
    ReferencingLanguageServerSymbolsResult,
)
from solidlsp import ls_types
from solidlsp.ls import DroppedReferenceLocation, ReferencingSymbolsResult
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.lsp_protocol_handler.lsp_types import ErrorCodes, SymbolKind
from solidlsp.lsp_protocol_handler.server import LSPError
from test.solidlsp.conftest import PYTHON_BACKEND_LANGUAGES


class TestSymbolNameMatching:
    def _create_assertion_error_message(
        self,
        name_path_pattern: str,
        name_path_components: list[NamePathComponent],
        is_substring_match: bool,
        expected_result: bool,
        actual_result: bool,
    ) -> str:
        """Helper to create a detailed error message for assertions."""
        qnp_repr = "/".join(map(str, name_path_components))

        return (
            f"Pattern '{name_path_pattern}' (substring: {is_substring_match}) vs "
            f"Name path components {name_path_components} (as '{qnp_repr}'). "
            f"Expected: {expected_result}, Got: {actual_result}"
        )

    @pytest.mark.parametrize(
        "name_path_pattern, symbol_name_path_parts, is_substring_match, expected",
        [
            # Exact matches, anywhere in the name (is_substring_match=False)
            pytest.param("foo", ["foo"], False, True, id="'foo' matches 'foo' exactly (simple)"),
            pytest.param("foo/", ["foo"], False, True, id="'foo/' matches 'foo' exactly (simple)"),
            pytest.param("foo", ["bar", "foo"], False, True, id="'foo' matches ['bar', 'foo'] exactly (simple, last element)"),
            pytest.param("foo", ["foobar"], False, False, id="'foo' does not match 'foobar' exactly (simple)"),
            pytest.param(
                "foo", ["bar", "foobar"], False, False, id="'foo' does not match ['bar', 'foobar'] exactly (simple, last element)"
            ),
            pytest.param(
                "foo", ["path", "to", "foo"], False, True, id="'foo' matches ['path', 'to', 'foo'] exactly (simple, last element)"
            ),
            # Exact matches, absolute patterns (is_substring_match=False)
            pytest.param("/foo", ["foo"], False, True, id="'/foo' matches ['foo'] exactly (absolute simple)"),
            pytest.param("/foo", ["foo", "bar"], False, False, id="'/foo' does not match ['foo', 'bar'] (absolute simple, len mismatch)"),
            pytest.param("/foo", ["bar"], False, False, id="'/foo' does not match ['bar'] (absolute simple, name mismatch)"),
            pytest.param(
                "/foo", ["bar", "foo"], False, False, id="'/foo' does not match ['bar', 'foo'] (absolute simple, position mismatch)"
            ),
            # Substring matches, anywhere in the name (is_substring_match=True)
            pytest.param("foo", ["foobar"], True, True, id="'foo' matches 'foobar' as substring (simple)"),
            pytest.param("foo", ["bar", "foobar"], True, True, id="'foo' matches ['bar', 'foobar'] as substring (simple, last element)"),
            pytest.param(
                "foo", ["barfoo"], True, True, id="'foo' matches 'barfoo' as substring (simple)"
            ),  # This was potentially ambiguous before
            pytest.param("foo", ["baz"], True, False, id="'foo' does not match 'baz' as substring (simple)"),
            pytest.param("foo", ["bar", "baz"], True, False, id="'foo' does not match ['bar', 'baz'] as substring (simple, last element)"),
            pytest.param("foo", ["my_foobar_func"], True, True, id="'foo' matches 'my_foobar_func' as substring (simple)"),
            pytest.param(
                "foo",
                ["ClassA", "my_foobar_method"],
                True,
                True,
                id="'foo' matches ['ClassA', 'my_foobar_method'] as substring (simple, last element)",
            ),
            pytest.param("foo", ["my_bar_func"], True, False, id="'foo' does not match 'my_bar_func' as substring (simple)"),
            # Substring matches, absolute patterns (is_substring_match=True)
            pytest.param("/foo", ["foobar"], True, True, id="'/foo' matches ['foobar'] as substring (absolute simple)"),
            pytest.param("/foo/", ["foobar"], True, True, id="'/foo/' matches ['foobar'] as substring (absolute simple, last element)"),
            pytest.param("/foo", ["barfoobaz"], True, True, id="'/foo' matches ['barfoobaz'] as substring (absolute simple)"),
            pytest.param(
                "/foo", ["foo", "bar"], True, False, id="'/foo' does not match ['foo', 'bar'] as substring (absolute simple, len mismatch)"
            ),
            pytest.param("/foo", ["bar"], True, False, id="'/foo' does not match ['bar'] (absolute simple, no substr)"),
            pytest.param(
                "/foo", ["bar", "foo"], True, False, id="'/foo' does not match ['bar', 'foo'] (absolute simple, position mismatch)"
            ),
            pytest.param(
                "/foo/", ["bar", "foo"], True, False, id="'/foo/' does not match ['bar', 'foo'] (absolute simple, position mismatch)"
            ),
        ],
    )
    def test_match_simple_name(self, name_path_pattern, symbol_name_path_parts, is_substring_match, expected):
        """Tests matching for simple names (no '/' in pattern)."""
        symbol_name_path_components = [NamePathComponent(part) for part in symbol_name_path_parts]
        result = NamePathMatcher(name_path_pattern, is_substring_match).matches_reversed_components(reversed(symbol_name_path_components))
        error_msg = self._create_assertion_error_message(name_path_pattern, symbol_name_path_parts, is_substring_match, expected, result)
        assert result == expected, error_msg

    @pytest.mark.parametrize(
        "name_path_pattern, symbol_name_path_parts, is_substring_match, expected",
        [
            # --- Relative patterns (suffix matching) ---
            # Exact matches, relative patterns (is_substring_match=False)
            pytest.param("bar/foo", ["bar", "foo"], False, True, id="R: 'bar/foo' matches ['bar', 'foo'] exactly"),
            pytest.param("bar/foo", ["mod", "bar", "foo"], False, True, id="R: 'bar/foo' matches ['mod', 'bar', 'foo'] exactly (suffix)"),
            pytest.param(
                "bar/foo", ["bar", "foo", "baz"], False, False, id="R: 'bar/foo' does not match ['bar', 'foo', 'baz'] (pattern shorter)"
            ),
            pytest.param("bar/foo", ["bar"], False, False, id="R: 'bar/foo' does not match ['bar'] (pattern longer)"),
            pytest.param("bar/foo", ["baz", "foo"], False, False, id="R: 'bar/foo' does not match ['baz', 'foo'] (first part mismatch)"),
            pytest.param("bar/foo", ["bar", "baz"], False, False, id="R: 'bar/foo' does not match ['bar', 'baz'] (last part mismatch)"),
            pytest.param("bar/foo", ["foo"], False, False, id="R: 'bar/foo' does not match ['foo'] (pattern longer)"),
            pytest.param(
                "bar/foo", ["other", "foo"], False, False, id="R: 'bar/foo' does not match ['other', 'foo'] (first part mismatch)"
            ),
            pytest.param(
                "bar/foo", ["bar", "otherfoo"], False, False, id="R: 'bar/foo' does not match ['bar', 'otherfoo'] (last part mismatch)"
            ),
            # Substring matches, relative patterns (is_substring_match=True)
            pytest.param("bar/foo", ["bar", "foobar"], True, True, id="R: 'bar/foo' matches ['bar', 'foobar'] as substring"),
            pytest.param(
                "bar/foo", ["mod", "bar", "foobar"], True, True, id="R: 'bar/foo' matches ['mod', 'bar', 'foobar'] as substring (suffix)"
            ),
            pytest.param("bar/foo", ["bar", "bazfoo"], True, True, id="R: 'bar/foo' matches ['bar', 'bazfoo'] as substring"),
            pytest.param("bar/fo", ["bar", "foo"], True, True, id="R: 'bar/fo' matches ['bar', 'foo'] as substring"),  # codespell:ignore
            pytest.param("bar/foo", ["bar", "baz"], True, False, id="R: 'bar/foo' does not match ['bar', 'baz'] (last no substr)"),
            pytest.param(
                "bar/foo", ["baz", "foobar"], True, False, id="R: 'bar/foo' does not match ['baz', 'foobar'] (first part mismatch)"
            ),
            pytest.param(
                "bar/foo", ["bar", "my_foobar_method"], True, True, id="R: 'bar/foo' matches ['bar', 'my_foobar_method'] as substring"
            ),
            pytest.param(
                "bar/foo",
                ["mod", "bar", "my_foobar_method"],
                True,
                True,
                id="R: 'bar/foo' matches ['mod', 'bar', 'my_foobar_method'] as substring (suffix)",
            ),
            pytest.param(
                "bar/foo",
                ["bar", "another_method"],
                True,
                False,
                id="R: 'bar/foo' does not match ['bar', 'another_method'] (last no substr)",
            ),
            pytest.param(
                "bar/foo",
                ["other", "my_foobar_method"],
                True,
                False,
                id="R: 'bar/foo' does not match ['other', 'my_foobar_method'] (first part mismatch)",
            ),
            pytest.param("bar/f", ["bar", "foo"], True, True, id="R: 'bar/f' matches ['bar', 'foo'] as substring"),
            # Exact matches, absolute patterns (is_substring_match=False)
            pytest.param("/bar/foo", ["bar", "foo"], False, True, id="A: '/bar/foo' matches ['bar', 'foo'] exactly"),
            pytest.param(
                "/bar/foo", ["bar", "foo", "baz"], False, False, id="A: '/bar/foo' does not match ['bar', 'foo', 'baz'] (pattern shorter)"
            ),
            pytest.param("/bar/foo", ["bar"], False, False, id="A: '/bar/foo' does not match ['bar'] (pattern longer)"),
            pytest.param("/bar/foo", ["baz", "foo"], False, False, id="A: '/bar/foo' does not match ['baz', 'foo'] (first part mismatch)"),
            pytest.param(
                "/bar/foo",
                ["baz", "bar", "foo"],
                False,
                False,
                id="A: '/bar/foo' does not match ['baz', 'bar', 'foo'] (only suffix match for abs pattern)",
            ),
            pytest.param("/bar/foo", ["bar", "baz"], False, False, id="A: '/bar/foo' does not match ['bar', 'baz'] (last part mismatch)"),
            # Substring matches (is_substring_match=True)
            pytest.param("/bar/foo", ["bar", "foobar"], True, True, id="A: '/bar/foo' matches ['bar', 'foobar'] as substring"),
            pytest.param("/bar/foo", ["bar", "bazfoo"], True, True, id="A: '/bar/foo' matches ['bar', 'bazfoo'] as substring"),
            pytest.param("/bar/fo", ["bar", "foo"], True, True, id="A: '/bar/fo' matches ['bar', 'foo'] as substring"),  # codespell:ignore
            pytest.param("/bar/foo", ["bar", "baz"], True, False, id="A: '/bar/foo' does not match ['bar', 'baz'] (last no substr)"),
            pytest.param(
                "/bar/foo", ["baz", "foobar"], True, False, id="A: '/bar/foo' does not match ['baz', 'foobar'] (first part mismatch)"
            ),
        ],
    )
    def test_match_name_path_pattern_path_len_2(self, name_path_pattern, symbol_name_path_parts, is_substring_match, expected):
        """Tests matching for qualified names (e.g. 'module/class/func')."""
        symbol_name_path_components = [NamePathComponent(part) for part in symbol_name_path_parts]
        result = NamePathMatcher(name_path_pattern, is_substring_match).matches_reversed_components(reversed(symbol_name_path_components))
        error_msg = self._create_assertion_error_message(name_path_pattern, symbol_name_path_parts, is_substring_match, expected, result)
        assert result == expected, error_msg

    @pytest.mark.parametrize(
        "name_path_pattern, symbol_name_path_components, expected",
        [
            pytest.param(
                "bar/foo",
                [NamePathComponent("bar"), NamePathComponent("foo", 0)],
                True,
                id="R: 'bar/foo' matches ['bar', 'foo'] with overload_index=0",
            ),
            pytest.param(
                "bar/foo",
                [NamePathComponent("bar"), NamePathComponent("foo", 1)],
                True,
                id="R: 'bar/foo' matches ['bar', 'foo'] with overload_index=1",
            ),
            pytest.param(
                "bar/foo[0]",
                [NamePathComponent("bar"), NamePathComponent("foo", 0)],
                True,
                id="R: 'bar/foo[0]' matches ['bar', 'foo'] with overload_index=0",
            ),
            pytest.param(
                "bar/foo[1]",
                [NamePathComponent("bar"), NamePathComponent("foo", 0)],
                False,
                id="R: 'bar/foo[1]' does not match ['bar', 'foo'] with overload_index=0",
            ),
            pytest.param(
                "bar/foo", [NamePathComponent("bar", 0), NamePathComponent("foo")], True, id="R: 'bar/foo' matches ['bar[0]', 'foo']"
            ),
            pytest.param(
                "bar/foo", [NamePathComponent("bar", 0), NamePathComponent("foo", 1)], True, id="R: 'bar/foo' matches ['bar[0]', 'foo[1]']"
            ),
            pytest.param(
                "bar[0]/foo", [NamePathComponent("bar", 0), NamePathComponent("foo")], True, id="R: 'bar[0]/foo' matches ['bar[0]', 'foo']"
            ),
            pytest.param(
                "bar[0]/foo[1]",
                [NamePathComponent("bar", 0), NamePathComponent("foo", 1)],
                True,
                id="R: 'bar[0]/foo[1]' matches ['bar[0]', 'foo[1]']",
            ),
            pytest.param(
                "bar[0]/foo[1]",
                [NamePathComponent("bar", 1), NamePathComponent("foo", 0)],
                False,
                id="R: 'bar[0]/foo[1]' does not match ['bar[1]', 'foo[0]']",
            ),
        ],
    )
    def test_match_name_path_pattern_with_overload_idx(self, name_path_pattern, symbol_name_path_components, expected):
        """Tests matching for qualified names (e.g. 'module/class/func')."""
        matcher = NamePathMatcher(name_path_pattern, False)
        result = matcher.matches_reversed_components(reversed(symbol_name_path_components))
        error_msg = self._create_assertion_error_message(name_path_pattern, symbol_name_path_components, False, expected, result)
        assert result == expected, error_msg


@pytest.mark.python
class TestLanguageServerSymbolRetriever:
    @pytest.mark.parametrize("project_with_ls", PYTHON_BACKEND_LANGUAGES, indirect=True)
    def test_request_info(self, project_with_ls: Project):
        symbol_retriever = LanguageServerSymbolRetriever(project_with_ls)
        create_user_method_symbol = symbol_retriever.find("UserService/create_user", within_relative_path="test_repo/services.py")[0]
        create_user_method_symbol_info = symbol_retriever.request_info_for_symbol(create_user_method_symbol)
        assert "Create a new user and store it" in create_user_method_symbol_info


class TestSymbolDictTypes:
    @staticmethod
    def check_key_type(dict_type: type, key_type: type):
        """
        :param dict_type: a TypedDict type
        :param key_type: the corresponding key type (Literal[...]) that the dict should have for keys
        """
        dict_type_keys = dict_type.__annotations__.keys()
        assert len(dict_type_keys) == len(key_type.__args__), (  # type: ignore
            f"Expected {len(key_type.__args__)} keys in {dict_type}, but got {len(dict_type_keys)}"  # type: ignore
        )
        for expected_key in key_type.__args__:  # type: ignore
            assert expected_key in dict_type_keys, f"Expected key '{expected_key}' not found in {dict_type}"

    def test_ls_symbol_dict_type(self):
        self.check_key_type(LanguageServerSymbol.OutputDict, LanguageServerSymbol.OutputDictKey)

    def test_jb_symbol_dict_type(self):
        self.check_key_type(SymbolDTO, SymbolDTOKey)


def _make_mock_symbols(count: int, *, relative_path: str = "test_repo/services.py") -> list[MagicMock]:
    symbols: list[MagicMock] = []
    for i in range(count):
        sym = MagicMock()
        sym.relative_path = relative_path
        sym.line = i + 1
        sym.column = 0
        sym.symbol_root = {}
        symbols.append(sym)
    return symbols


class TestUnsupportedLanguageServerRequests:
    @pytest.fixture
    def retriever_and_language_server(self, monkeypatch: pytest.MonkeyPatch) -> tuple[LanguageServerSymbolRetriever, MagicMock]:
        project = MagicMock()
        project.serena_config.symbol_info_budget = 0.0
        project.project_config.symbol_info_budget = None
        retriever = LanguageServerSymbolRetriever(project)
        language_server = MagicMock()
        language_server.open_file.return_value = nullcontext()
        monkeypatch.setattr(retriever, "get_language_server", lambda _: language_server)
        return retriever, language_server

    def test_find_implementations_returns_empty_without_issuing_unsupported_request(
        self, retriever_and_language_server: tuple[LanguageServerSymbolRetriever, MagicMock], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        retriever, language_server = retriever_and_language_server
        language_server.supports_implementation_request_for_server.return_value = False
        language_server.get_unsupported_implementation_reason.return_value = "Implementations unsupported."
        symbol = MagicMock()
        symbol.location = LanguageServerSymbolLocation("test_repo/services.py", 1, 0)
        monkeypatch.setattr(retriever, "find_unique", lambda *args, **kwargs: symbol)

        result = retriever.find_implementing_symbols("Service", "test_repo/services.py")
        status_result = retriever.find_implementing_symbols_with_status("Service", "test_repo/services.py")

        assert result == []
        assert status_result.symbols == []
        assert status_result.status == "unsupported"
        assert status_result.reason == "Implementations unsupported."
        language_server.request_implementing_symbols.assert_not_called()
        language_server.request_implementing_symbols_with_status.assert_not_called()

    def test_hover_method_not_found_leaves_symbol_info_empty(
        self, retriever_and_language_server: tuple[LanguageServerSymbolRetriever, MagicMock]
    ) -> None:
        retriever, language_server = retriever_and_language_server
        language_server.request_hover.side_effect = SolidLSPException(
            "hover unsupported", cause=LSPError(ErrorCodes.MethodNotFound, "method not found")
        )
        symbol = _make_mock_symbols(1)[0]

        result = retriever.request_info_for_symbol_batch([symbol])

        assert result == {symbol: None}

    def test_other_hover_errors_propagate(self, retriever_and_language_server: tuple[LanguageServerSymbolRetriever, MagicMock]) -> None:
        retriever, language_server = retriever_and_language_server
        failure = SolidLSPException("hover failed", cause=LSPError(ErrorCodes.InternalError, "internal error"))
        language_server.request_hover.side_effect = failure
        symbol = _make_mock_symbols(1)[0]

        with pytest.raises(SolidLSPException) as exc_info:
            retriever.request_info_for_symbol_batch([symbol])

        assert exc_info.value is failure

    def test_get_symbol_diagnostics_rejects_check_symbol_references_when_unsupported(
        self, retriever_and_language_server: tuple[LanguageServerSymbolRetriever, MagicMock], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        retriever, language_server = retriever_and_language_server
        language_server.supports_reference_diagnostics.return_value = False
        language_server.language_id = "matlab"
        symbol = MagicMock()
        symbol.location = LanguageServerSymbolLocation("test_repo/fn.m", 1, 0)
        monkeypatch.setattr(retriever, "find_by_location", lambda _loc: symbol)
        find_refs = MagicMock()
        monkeypatch.setattr(retriever, "find_referencing_symbols_by_location", find_refs)
        monkeypatch.setattr(retriever, "_get_diagnostics_for_symbol", lambda *_args, **_kwargs: [])

        assert retriever.get_symbol_diagnostics_by_location(symbol.location, check_symbol_references=False) == {}

        with pytest.raises(ValueError, match="check_symbol_references=True"):
            retriever.get_symbol_diagnostics_by_location(symbol.location, check_symbol_references=True)

        find_refs.assert_not_called()

    @pytest.mark.parametrize(
        ("status", "reason"),
        [
            ("partial", "Dropped 1 reference location(s) during SolidLSP normalization (ignored_path=1)."),
            ("unsupported", "Untyped instance member reference resolution is unsupported."),
        ],
    )
    def test_get_symbol_diagnostics_rejects_incomplete_or_unsupported_reference_status(
        self,
        retriever_and_language_server: tuple[LanguageServerSymbolRetriever, MagicMock],
        monkeypatch: pytest.MonkeyPatch,
        status: str,
        reason: str,
    ) -> None:
        from typing import Literal, cast

        retriever, language_server = retriever_and_language_server
        language_server.supports_reference_diagnostics.return_value = True
        language_server.include_file_and_section_reference_diagnostics.return_value = True
        symbol = MagicMock()
        symbol.location = LanguageServerSymbolLocation("src/fn.m", 0, 9)
        monkeypatch.setattr(retriever, "find_by_location", lambda _loc: symbol)
        typed_status = cast(Literal["complete", "partial", "unsupported"], status)
        monkeypatch.setattr(
            retriever,
            "find_referencing_symbols_with_status_by_location",
            lambda *_args, **_kwargs: ReferencingLanguageServerSymbolsResult(
                references=[],
                status=typed_status,
                reason=reason,
                dropped_locations=[DroppedReferenceLocation(uri="file:///repo/ignored/a.m", reason="ignored_path")]
                if status == "partial"
                else [],
            ),
        )

        with pytest.raises(ValueError, match=f"status '{status}'"):
            retriever.get_symbol_diagnostics_by_location(symbol.location, check_symbol_references=True)

    @pytest.mark.parametrize("include_file_and_section", [True, False])
    def test_get_symbol_diagnostics_respects_file_and_section_reference_hook(
        self,
        retriever_and_language_server: tuple[LanguageServerSymbolRetriever, MagicMock],
        monkeypatch: pytest.MonkeyPatch,
        include_file_and_section: bool,
    ) -> None:
        retriever, language_server = retriever_and_language_server
        language_server.supports_reference_diagnostics.return_value = True
        language_server.include_file_and_section_reference_diagnostics.return_value = include_file_and_section

        def _make_symbol(name: str, kind: SymbolKind, rel_path: str, start_line: int, end_line: int) -> ls_types.UnifiedSymbolInformation:
            rng: ls_types.Range = {
                "start": {"line": start_line, "character": 0},
                "end": {"line": end_line, "character": 10},
            }
            return {
                "name": name,
                "kind": kind,
                "range": rng,
                "selectionRange": rng,
                "location": {
                    "uri": f"file:///repo/{rel_path}",
                    "range": rng,
                    "absolutePath": f"/repo/{rel_path}",
                    "relativePath": rel_path,
                },
                "children": [],
            }

        target_sym = LanguageServerSymbol(_make_symbol("targetFn", SymbolKind.Function, "src/targetFn.m", 0, 3))
        file_caller_raw = _make_symbol("plainScript", SymbolKind.File, "plainScript.m", 0, 4)
        section_caller_raw = _make_symbol("Section 2", SymbolKind.Module, "main.m", 5, 10)

        from solidlsp.ls import ReferenceInSymbol

        language_server.request_referencing_symbols_with_status.return_value = ReferencingSymbolsResult(
            references=[
                ReferenceInSymbol(symbol=file_caller_raw, line=1, character=0),
                ReferenceInSymbol(symbol=section_caller_raw, line=6, character=0),
            ],
            status="complete",
        )
        language_server.request_symbol_at_location.side_effect = lambda relative_file_path, line, column: (
            section_caller_raw if relative_file_path == "main.m" else None
        )
        monkeypatch.setattr(retriever, "find_by_location", lambda _loc: target_sym)

        checked_paths: list[tuple[str, SymbolKind]] = []

        def fake_get_diags(sym: LanguageServerSymbol, min_severity: int) -> list[ls_types.Diagnostic]:
            assert sym.relative_path is not None
            checked_paths.append((sym.relative_path, sym.symbol_kind))
            if sym.relative_path in {"plainScript.m", "main.m"}:
                return [
                    {
                        "uri": f"file:///repo/{sym.relative_path}",
                        "message": f"Warning in {sym.name}",
                        "range": {"start": {"line": 1, "character": 0}, "end": {"line": 1, "character": 5}},
                    }
                ]
            return []

        monkeypatch.setattr(retriever, "_get_diagnostics_for_symbol", fake_get_diags)

        diags = retriever.get_symbol_diagnostics_by_location(target_sym.location, check_symbol_references=True)

        if include_file_and_section:
            assert set(checked_paths) == {
                ("src/targetFn.m", SymbolKind.Function),
                ("plainScript.m", SymbolKind.File),
                ("main.m", SymbolKind.Module),
            }
            assert {s.relative_path for s in diags} == {"plainScript.m", "main.m"}
        else:
            assert checked_paths == [("src/targetFn.m", SymbolKind.Function)]
            assert diags == {}


@pytest.mark.python
class TestHoverBudget:
    """Tests for symbol_info_budget time budget behavior."""

    @pytest.mark.parametrize("project_with_ls", PYTHON_BACKEND_LANGUAGES, indirect=True)
    def test_budget_not_exceeded_all_lookups_performed(self, project_with_ls: Project, monkeypatch: pytest.MonkeyPatch):
        """With a large budget, all hover lookups are performed."""
        # Create symbol retriever with a mock agent that has large budget
        project_with_ls.serena_config.symbol_info_budget = 10.0
        project_with_ls.project_config.symbol_info_budget = 10.0

        symbol_retriever = LanguageServerSymbolRetriever(project_with_ls)

        # Track _request_info calls
        call_count = 0

        def counting_request_info(file_path, line, column, **kwargs):
            nonlocal call_count
            call_count += 1
            return f"info:{line}:{column}"

        monkeypatch.setattr(symbol_retriever, "_request_info", counting_request_info)

        # Create mock symbols with unique (line, col) pairs
        symbols = _make_mock_symbols(3)

        result = symbol_retriever.request_info_for_symbol_batch(symbols)

        # All 3 symbols should have info (no budget exceeded)
        assert call_count == 3
        assert all(info is not None for info in result.values())
        assert len(result) == 3

    @pytest.mark.parametrize("project_with_ls", PYTHON_BACKEND_LANGUAGES, indirect=True)
    def test_budget_exceeded_partial_info(self, project_with_ls: Project, monkeypatch: pytest.MonkeyPatch):
        """With a small budget, hover lookups stop and remaining symbols get None info."""
        project_with_ls.serena_config.symbol_info_budget = 0.1
        project_with_ls.project_config.symbol_info_budget = 0.1

        symbol_retriever = LanguageServerSymbolRetriever(project_with_ls)

        # Track _request_info calls and simulate 0.05s per call
        call_count = 0
        simulated_time = [0.0]

        def slow_request_info(file_path, line, column, **kwargs):
            nonlocal call_count
            call_count += 1
            # Simulate each hover taking 0.05s
            simulated_time[0] += 0.05
            return f"info:{line}:{column}"

        # Mock perf_counter to return simulated time for hover duration
        def mock_perf_counter():
            return simulated_time[0]

        monkeypatch.setattr(symbol_retriever, "_request_info", slow_request_info)
        monkeypatch.setattr("serena.symbol.perf_counter", mock_perf_counter)

        # Create 5 mock symbols with unique (line, col) pairs
        symbols = _make_mock_symbols(5)

        result = symbol_retriever.request_info_for_symbol_batch(symbols)

        # Budget is 0.1s, each call takes 0.05s, so only 2 calls should succeed
        # After 2 calls: 0.1s >= 0.1s budget, remaining 3 should be skipped
        assert call_count == 2
        assert len(result) == 5

        # First 2 symbols should have info, last 3 should be None
        result_list = list(result.values())
        assert result_list[0] is not None
        assert result_list[1] is not None
        assert result_list[2] is None
        assert result_list[3] is None
        assert result_list[4] is None

    @pytest.mark.parametrize("project_with_ls", PYTHON_BACKEND_LANGUAGES, indirect=True)
    def test_budget_zero_means_unlimited(self, project_with_ls: Project, monkeypatch: pytest.MonkeyPatch):
        """With budget=0, all hover lookups proceed (no early stopping)."""
        project_with_ls.serena_config.symbol_info_budget = 0.0
        project_with_ls.project_config.symbol_info_budget = 0.0

        symbol_retriever = LanguageServerSymbolRetriever(project_with_ls)

        # Track _request_info calls
        call_count = 0

        def counting_request_info(file_path, line, column, **kwargs):
            nonlocal call_count
            call_count += 1
            return f"info:{line}:{column}"

        monkeypatch.setattr(symbol_retriever, "_request_info", counting_request_info)

        # Create mock symbols
        symbols = _make_mock_symbols(5)

        result = symbol_retriever.request_info_for_symbol_batch(symbols)

        # All 5 symbols should be looked up (no budget limit)
        assert call_count == 5
        assert all(info is not None for info in result.values())

    @pytest.mark.parametrize("project_with_ls", PYTHON_BACKEND_LANGUAGES, indirect=True)
    def test_project_budget_overrides_global(self, project_with_ls: Project, monkeypatch: pytest.MonkeyPatch):
        """Project-level budget overrides global budget."""
        # Create symbol retriever with global budget 10.0 but project budget 0.05
        project_with_ls.project_config.symbol_info_budget = 0.05
        project_with_ls.serena_config.symbol_info_budget = 10.0

        symbol_retriever = LanguageServerSymbolRetriever(project_with_ls)

        # Track _request_info calls and simulate time
        call_count = 0
        simulated_time = [0.0]

        def slow_request_info(file_path, line, column, **kwargs):
            nonlocal call_count
            call_count += 1
            simulated_time[0] += 0.03
            return f"info:{line}:{column}"

        def mock_perf_counter():
            return simulated_time[0]

        monkeypatch.setattr(symbol_retriever, "_request_info", slow_request_info)
        monkeypatch.setattr("serena.symbol.perf_counter", mock_perf_counter)

        # Create 5 mock symbols
        symbols = _make_mock_symbols(5)

        symbol_retriever.request_info_for_symbol_batch(symbols)

        # Project budget is 0.05s, each call takes 0.03s
        # Budget check happens BEFORE starting a new call:
        # - Before call 1: spent=0 < 0.05, proceed, spent becomes 0.03
        # - Before call 2: spent=0.03 < 0.05, proceed, spent becomes 0.06
        # - Before call 3: spent=0.06 >= 0.05, skip
        # So 2 calls succeed (proving project budget 0.05 overrode global 10.0)
        assert call_count == 2

    @pytest.mark.parametrize("project_with_ls", PYTHON_BACKEND_LANGUAGES, indirect=True)
    def test_project_null_inherits_global(self, project_with_ls: Project, monkeypatch: pytest.MonkeyPatch):
        """When project budget is None, global budget is used."""
        # Create symbol retriever with project budget=None (inherit global)
        project_with_ls.project_config.symbol_info_budget = None
        project_with_ls.serena_config.symbol_info_budget = 10.0

        symbol_retriever = LanguageServerSymbolRetriever(project_with_ls)

        # Track _request_info calls
        call_count = 0

        def counting_request_info(file_path, line, column, **kwargs):
            nonlocal call_count
            call_count += 1
            return f"info:{line}:{column}"

        monkeypatch.setattr(symbol_retriever, "_request_info", counting_request_info)

        # Create 3 mock symbols
        symbols = _make_mock_symbols(3)

        result = symbol_retriever.request_info_for_symbol_batch(symbols)

        # Global budget is 10s, all 3 should succeed
        assert call_count == 3
        assert all(info is not None for info in result.values())


class TestImplementationCompletenessRendering:
    @staticmethod
    def _make_real_symbol(name: str = "SubA", rel_path: str = "SubA.m") -> LanguageServerSymbol:
        rng: ls_types.Range = {
            "start": {"line": 0, "character": 9},
            "end": {"line": 0, "character": 9 + len(name)},
        }
        return LanguageServerSymbol(
            {
                "name": name,
                "kind": SymbolKind.Class,
                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 2, "character": 3}},
                "selectionRange": rng,
                "location": {
                    "uri": f"file:///repo/{rel_path}",
                    "range": rng,
                    "absolutePath": f"/repo/{rel_path}",
                    "relativePath": rel_path,
                },
            }
        )

    def test_lsp_symbol_collection_renderer_renders_warning_on_empty_and_non_empty_collections(self) -> None:
        from serena.repl.api.lsp_api import LspSymbolCollection, LspSymbolCollectionRenderer, SymbolOutputParams

        agent = MagicMock()
        agent.serena_config.default_max_tool_answer_chars = 10_000
        output_params = SymbolOutputParams(kind=True, relative_path=True)
        renderer = LspSymbolCollectionRenderer(agent, -1, output_params)

        # Complete (no warning) stays pure JSON
        clean_empty = LspSymbolCollection([], renderer)
        assert clean_empty.represent() == "[]"

        # Empty collection with unsupported warning renders warning + []
        warn_msg = "WARNING: Implementation results are unsupported: stock MATLAB LS does not advertise implementation support."
        empty_warn = LspSymbolCollection([], renderer, completeness_warning=warn_msg)
        rendered_empty = empty_warn.represent()
        assert rendered_empty.startswith(f"{warn_msg}\n")
        assert rendered_empty.endswith("[]")

        # Non-empty collection with partial warning renders warning + JSON
        sym = self._make_real_symbol()
        partial_msg = "WARNING: Implementation results are partial (cycles=1): 1 inheritance cycle detected."
        non_empty_warn = LspSymbolCollection([sym], renderer, completeness_warning=partial_msg)
        rendered_non_empty = non_empty_warn.represent()
        assert rendered_non_empty.startswith(f"{partial_msg}\n")
        assert '"SubA"' in rendered_non_empty

        # Shortened fallback under tight max_answer_chars still preserves warning
        tight_renderer = LspSymbolCollectionRenderer(agent, len(partial_msg) + 5, output_params)
        tight_warn = LspSymbolCollection([sym], tight_renderer, completeness_warning=partial_msg)
        assert partial_msg in tight_warn.represent()

    def test_lsp_api_and_mcp_find_implementations_surface_tri_state_warnings(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from serena.repl.api.lsp_api import LspApi
        from serena.symbol import ImplementingLanguageServerSymbolsResult
        from serena.tools.symbol_tools import FindImplementationsTool
        from solidlsp.ls import HierarchyCycleInfo, UnresolvedSuperclassInfo

        agent = MagicMock()
        agent.serena_config.default_max_tool_answer_chars = 10_000
        agent.get_language_backend.return_value.is_lsp.return_value = True
        project = MagicMock()
        agent.get_active_project_or_raise.return_value = project

        api = LspApi(agent)
        retriever = MagicMock()
        monkeypatch.setattr(api, "_create_symbol_retriever", lambda: retriever)

        tool = object.__new__(FindImplementationsTool)
        tool.agent = agent
        monkeypatch.setattr(tool, "_api", lambda: api)

        # 1. Unsupported result (e.g., stock MATLAB LS) -> identical warning across REPL and MCP
        retriever.find_implementing_symbols_with_status.return_value = ImplementingLanguageServerSymbolsResult(
            symbols=[],
            status="unsupported",
            reason="Connected MATLAB language server does not advertise implementation support.",
        )
        repl_unsupported = api.find_implementations("Base", "Base.m")
        mcp_unsupported = tool.apply("Base", "Base.m")
        assert repl_unsupported.completeness_warning is not None
        assert "WARNING: Implementation results are unsupported" in repl_unsupported.completeness_warning
        assert repl_unsupported.represent() == mcp_unsupported
        assert mcp_unsupported.startswith("WARNING: Implementation results are unsupported")

        # 2. Partial result with cycles + unresolved superclasses + dropped symbols
        sym = self._make_real_symbol()
        retriever.find_implementing_symbols_with_status.return_value = ImplementingLanguageServerSymbolsResult(
            symbols=[sym],
            status="partial",
            reason="1 inheritance cycle detected",
            unresolved_superclasses=[
                UnresolvedSuperclassInfo(
                    subclass_uri="file:///repo/Sub.m",
                    subclass_name="Sub",
                    superclass_name="MissingBase",
                    reason="not found",
                )
            ],
            cycles=[HierarchyCycleInfo(classes=("A", "B", "A"))],
            dropped_symbol_locations=["Broken.m:1"],
        )
        repl_partial = api.find_implementations("Base", "Base.m")
        mcp_partial = tool.apply("Base", "Base.m")
        assert repl_partial.completeness_warning is not None
        assert "unresolved_superclasses=1" in repl_partial.completeness_warning
        assert "cycles=1" in repl_partial.completeness_warning
        assert "dropped_symbols=1" in repl_partial.completeness_warning
        assert repl_partial.represent() == mcp_partial

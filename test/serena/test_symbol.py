from contextlib import nullcontext
from pathlib import Path
from typing import Any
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
from solidlsp.ls import DocumentDiagnosticsResult, ImplementingSymbolsResult, ReferencingSymbolsResult
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.lsp_protocol_handler.lsp_types import ErrorCodes, SymbolKind
from solidlsp.lsp_protocol_handler.server import LSPError
from solidlsp.navigation import (
    AuthoritativeNavigation,
    DroppedReferenceLocation,
    ImplementationCoverage,
    ReferenceCoverage,
    SymbolQueryCoverage,
)
from test.solidlsp.conftest import PYTHON_BACKEND_LANGUAGES
from test.solidlsp.matlab.field_display_helpers import expand_field_usage_payload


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
        assert status_result.coverage.status == "unsupported"
        assert status_result.coverage.reason == "Implementations unsupported."
        language_server.request_implementing_symbols.assert_not_called()
        language_server.request_implementing_symbols_with_status.assert_not_called()

    def test_find_implementations_does_not_fall_back_to_type_hierarchy_for_authoritative_server(
        self, retriever_and_language_server: tuple[LanguageServerSymbolRetriever, MagicMock]
    ) -> None:
        retriever, language_server = retriever_and_language_server
        nav = MagicMock(spec=AuthoritativeNavigation)
        nav.bind_name_target.return_value = MagicMock()
        nav.resolve_implementations.return_value = MagicMock()
        language_server.get_authoritative_navigation.return_value = nav
        language_server.supports_implementation_request_for_server.return_value = True
        language_server._project_authoritative_implementations_result.return_value = ImplementingSymbolsResult(
            symbols=[],
            coverage=ImplementationCoverage(coverage_causes=("workspace_discovery",)),
        )

        status_result = retriever.find_implementing_symbols_with_status("BaseClass", "BaseClass.m")

        assert status_result.symbols == []
        assert status_result.coverage.status == "partial"
        language_server.request_type_hierarchy_subtypes.assert_not_called()

    def test_find_implementations_falls_back_to_subtypes_when_only_type_hierarchy_is_supported(
        self, retriever_and_language_server: tuple[LanguageServerSymbolRetriever, MagicMock], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        retriever, language_server = retriever_and_language_server
        language_server.get_authoritative_navigation.return_value = None
        language_server.supports_implementation_request_for_server.return_value = False
        language_server.supports_type_hierarchy_request_for_server.return_value = True
        symbol = MagicMock()
        symbol.location = LanguageServerSymbolLocation("test_repo/services.py", 1, 0)
        symbol.symbol_kind = SymbolKind.Class
        monkeypatch.setattr(retriever, "find_unique", lambda *args, **kwargs: symbol)
        subtype_dict = _make_mock_symbols(1)[0].symbol_root
        language_server.request_type_hierarchy_subtypes_with_coverage.return_value = ImplementingSymbolsResult(
            symbols=[subtype_dict],
            coverage=ImplementationCoverage(),
        )

        status_result = retriever.find_implementing_symbols_with_status("BaseService", "test_repo/services.py")

        assert len(status_result.symbols) == 1
        assert status_result.coverage.status == "complete"
        language_server.request_implementing_symbols.assert_not_called()
        language_server.request_implementing_symbols_with_status.assert_not_called()
        language_server.request_type_hierarchy_subtypes_with_coverage.assert_called_once()

    def test_find_implementations_leaf_class_on_type_hierarchy_only_server_is_complete(
        self, retriever_and_language_server: tuple[LanguageServerSymbolRetriever, MagicMock], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        retriever, language_server = retriever_and_language_server
        language_server.get_authoritative_navigation.return_value = None
        language_server.supports_implementation_request_for_server.return_value = False
        language_server.supports_type_hierarchy_request_for_server.return_value = True
        symbol = MagicMock()
        symbol.location = LanguageServerSymbolLocation("test_repo/services.py", 1, 0)
        symbol.symbol_kind = SymbolKind.Class
        monkeypatch.setattr(retriever, "find_unique", lambda *args, **kwargs: symbol)
        language_server.request_type_hierarchy_subtypes_with_coverage.return_value = ImplementingSymbolsResult(
            symbols=[],
            coverage=ImplementationCoverage(),
        )

        status_result = retriever.find_implementing_symbols_with_status("LeafService", "test_repo/services.py")

        assert status_result.symbols == []
        assert status_result.coverage.status == "complete"
        language_server.request_type_hierarchy_subtypes_with_coverage.assert_called_once()

    def test_find_implementations_type_hierarchy_method_not_found_reports_unsupported(
        self, retriever_and_language_server: tuple[LanguageServerSymbolRetriever, MagicMock], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        retriever, language_server = retriever_and_language_server
        language_server.get_authoritative_navigation.return_value = None
        language_server.supports_implementation_request_for_server.return_value = False
        language_server.supports_type_hierarchy_request_for_server.return_value = True
        language_server.get_unsupported_implementation_reason.return_value = "Type hierarchy unavailable"
        symbol = MagicMock()
        symbol.location = LanguageServerSymbolLocation("test_repo/services.py", 1, 0)
        symbol.symbol_kind = SymbolKind.Class
        monkeypatch.setattr(retriever, "find_unique", lambda *args, **kwargs: symbol)
        language_server.request_type_hierarchy_subtypes_with_coverage.return_value = ImplementingSymbolsResult(
            symbols=[],
            coverage=ImplementationCoverage(unsupported_reason="Type hierarchy unavailable"),
        )

        status_result = retriever.find_implementing_symbols_with_status("LeafService", "test_repo/services.py")

        assert status_result.symbols == []
        assert status_result.coverage.status == "unsupported"

    def test_find_implementations_type_hierarchy_preserves_partial_dropped_locations(
        self, retriever_and_language_server: tuple[LanguageServerSymbolRetriever, MagicMock], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        retriever, language_server = retriever_and_language_server
        language_server.get_authoritative_navigation.return_value = None
        language_server.supports_implementation_request_for_server.return_value = False
        language_server.supports_type_hierarchy_request_for_server.return_value = True
        symbol = MagicMock()
        symbol.location = LanguageServerSymbolLocation("test_repo/services.py", 1, 0)
        symbol.symbol_kind = SymbolKind.Class
        monkeypatch.setattr(retriever, "find_unique", lambda *args, **kwargs: symbol)
        language_server.request_type_hierarchy_subtypes_with_coverage.return_value = ImplementingSymbolsResult(
            symbols=[],
            coverage=ImplementationCoverage(
                dropped_locations=(DroppedReferenceLocation(uri="file:///outside/Sub.py", reason="outside_repository"),),
            ),
        )

        status_result = retriever.find_implementing_symbols_with_status("BaseService", "test_repo/services.py")

        assert status_result.symbols == []
        assert status_result.coverage.status == "partial"
        assert len(status_result.coverage.dropped_locations) == 1

    def test_find_implementations_respects_dynamic_type_hierarchy_disable(
        self, retriever_and_language_server: tuple[LanguageServerSymbolRetriever, MagicMock], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        retriever, language_server = retriever_and_language_server
        language_server.get_authoritative_navigation.return_value = None
        language_server.supports_implementation_request_for_server.return_value = False
        language_server.supports_type_hierarchy_request.return_value = True
        language_server.supports_type_hierarchy_request_for_server.return_value = False
        language_server.get_unsupported_implementation_reason.return_value = "Disabled for session"

        status_result = retriever.find_implementing_symbols_with_status("BaseService", "test_repo/services.py")

        assert status_result.symbols == []
        assert status_result.coverage.status == "unsupported"
        language_server.request_type_hierarchy_subtypes_with_coverage.assert_not_called()

    def test_ty_language_server_implementation_support_checks_runtime_capability(self) -> None:
        from types import SimpleNamespace

        from solidlsp.language_servers.ty_server import TyLanguageServer

        assert TyLanguageServer.supports_implementation_request() is True
        assert TyLanguageServer.supports_type_hierarchy_request() is True

        ls = object.__new__(TyLanguageServer)
        ls.server_started = True
        ls.server = SimpleNamespace(get_server_capabilities=lambda: {"definitionProvider": True}, has_dynamic_registration=lambda _m: False)
        assert ls.supports_implementation_request_for_server() is False

        ls.server = SimpleNamespace(
            get_server_capabilities=lambda: {"definitionProvider": True, "implementationProvider": {}},
            has_dynamic_registration=lambda _m: False,
        )
        assert ls.supports_implementation_request_for_server() is True

    def test_find_implementations_skips_redundant_type_hierarchy_when_class_impl_is_native(
        self, retriever_and_language_server: tuple[LanguageServerSymbolRetriever, MagicMock], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        retriever, language_server = retriever_and_language_server
        language_server.get_authoritative_navigation.return_value = None
        language_server.supports_implementation_request_for_server.return_value = True
        language_server.supports_class_implementation_request.return_value = True
        language_server.supports_type_hierarchy_request.return_value = True
        symbol = MagicMock()
        symbol.location = LanguageServerSymbolLocation("Leaf.m", 0, 9)
        symbol.symbol_kind = SymbolKind.Class
        monkeypatch.setattr(retriever, "find_unique", lambda *args, **kwargs: symbol)
        language_server.request_implementing_symbols_with_status.return_value = ImplementingSymbolsResult(
            symbols=[],
            coverage=ImplementationCoverage(),
        )

        status_result = retriever.find_implementing_symbols_with_status("Leaf", "Leaf.m")

        assert status_result.symbols == []
        assert status_result.coverage.status == "complete"
        language_server.request_type_hierarchy_subtypes.assert_not_called()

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

    def test_get_symbol_diagnostics_names_files_without_report(
        self, retriever_and_language_server: tuple[LanguageServerSymbolRetriever, MagicMock], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        retriever, language_server = retriever_and_language_server
        symbol = MagicMock()
        symbol.relative_path = "test_repo/services.py"
        symbol.get_body_line_numbers.return_value = (1, 5)
        monkeypatch.setattr(retriever, "find_unique", lambda *_args, **_kwargs: symbol)
        language_server.request_text_document_diagnostics_with_status.return_value = DocumentDiagnosticsResult(
            diagnostics=[], is_reported=False
        )

        result = retriever.get_symbol_diagnostics_with_status("Service")

        assert (result.diagnostics_by_symbol, result.unreported_files) == ({}, ["test_repo/services.py"])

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
        monkeypatch.setattr(retriever, "_get_diagnostics_for_symbol", lambda *_args, **_kwargs: DocumentDiagnosticsResult(diagnostics=[]))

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
                coverage=ReferenceCoverage(
                    status=typed_status,
                    reason=reason,
                    dropped_locations=(DroppedReferenceLocation(uri="file:///repo/ignored/a.m", reason="ignored_path"),)
                    if status == "partial"
                    else (),
                ),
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
        )
        language_server.request_symbol_at_location.side_effect = lambda relative_file_path, line, column: (
            section_caller_raw if relative_file_path == "main.m" else None
        )
        monkeypatch.setattr(retriever, "find_by_location", lambda _loc: target_sym)

        checked_paths: list[tuple[str, SymbolKind]] = []

        def fake_get_diags(sym: LanguageServerSymbol, min_severity: int) -> DocumentDiagnosticsResult:
            assert sym.relative_path is not None
            checked_paths.append((sym.relative_path, sym.symbol_kind))
            if sym.relative_path in {"plainScript.m", "main.m"}:
                diagnostic: ls_types.Diagnostic = {
                    "uri": f"file:///repo/{sym.relative_path}",
                    "message": f"Warning in {sym.name}",
                    "range": {"start": {"line": 1, "character": 0}, "end": {"line": 1, "character": 5}},
                }
                return DocumentDiagnosticsResult(diagnostics=[diagnostic])
            return DocumentDiagnosticsResult(diagnostics=[])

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
                "children": [],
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
        from solidlsp.navigation import ImplementationCoverage, NavigationHierarchyCycle, NavigationUnresolvedSuperclass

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
            coverage=ImplementationCoverage(
                unsupported_reason="Connected MATLAB language server does not advertise implementation support."
            ),
        )
        repl_unsupported = api.find_implementations("Base", "Base.m")
        mcp_unsupported = tool.apply("Base", "Base.m")
        assert repl_unsupported.completeness_warning is not None
        assert "WARNING: Implementation results are unsupported" in repl_unsupported.completeness_warning
        assert repl_unsupported.represent() == mcp_unsupported
        assert mcp_unsupported.startswith("WARNING: Implementation results are unsupported")
        with pytest.raises(ValueError, match="find_implementations coverage is unsupported"):
            tool.apply("Base", "Base.m", require_complete=True)

        # 2. Partial result with cycles + unresolved superclasses + dropped symbols
        sym = self._make_real_symbol()
        retriever.find_implementing_symbols_with_status.return_value = ImplementingLanguageServerSymbolsResult(
            symbols=[sym],
            coverage=ImplementationCoverage(
                unresolved_superclasses=(
                    NavigationUnresolvedSuperclass(
                        subclass_uri="file:///repo/Sub.m",
                        subclass_name="Sub",
                        superclass_name="MissingBase",
                        reason="not found",
                    ),
                ),
                cycles=(NavigationHierarchyCycle(classes=("A", "B", "A")),),
                dropped_symbol_locations=("Broken.m:1",),
            ),
        )
        repl_partial = api.find_implementations("Base", "Base.m")
        mcp_partial = tool.apply("Base", "Base.m")
        assert repl_partial.completeness_warning is not None
        assert "unresolved_superclasses=1" in repl_partial.completeness_warning
        assert "cycles=1" in repl_partial.completeness_warning
        assert "dropped_symbols=1" in repl_partial.completeness_warning
        assert repl_partial.represent() == mcp_partial
        with pytest.raises(ValueError, match="find_implementations coverage is partial"):
            api.find_implementations("Base", "Base.m", require_complete=True)


class TestWave8HoverCacheOverviewAndExternalDeclaration:
    @staticmethod
    def _make_coord_symbol(name: str, rel_path: str, line: int, col: int, kind: SymbolKind = SymbolKind.Function) -> LanguageServerSymbol:
        rng: ls_types.Range = {
            "start": {"line": line, "character": col},
            "end": {"line": line, "character": col + len(name)},
        }
        return LanguageServerSymbol(
            {
                "name": name,
                "kind": kind,
                "children": [],
                "range": rng,
                "selectionRange": rng,
                "location": {
                    "uri": f"file:///repo/{rel_path}",
                    "range": rng,
                    "absolutePath": f"/repo/{rel_path}",
                    "relativePath": rel_path,
                },
            }
        )

    def test_per_file_hover_cache_handles_duplicates_none_budget_cross_file_and_exceptions(self, monkeypatch: pytest.MonkeyPatch) -> None:
        project = MagicMock(spec=Project)
        project.serena_config = MagicMock()
        project.serena_config.symbol_info_budget = 0.05
        project.project_config = MagicMock()
        project.project_config.symbol_info_budget = 0.05

        fake_ls = MagicMock()
        fake_ls.open_file.side_effect = lambda _path: nullcontext(MagicMock())
        ls_manager = MagicMock()
        ls_manager.get_language_server.return_value = fake_ls
        project.get_language_server_manager_or_raise.return_value = ls_manager

        retriever = LanguageServerSymbolRetriever(project)

        # 1. Duplicate (line, col) in same file, cached None, hit AFTER budget exhaustion, and cross-file isolation
        simulated_time = [0.0]
        monkeypatch.setattr("serena.symbol.perf_counter", lambda: simulated_time[0])

        calls: list[tuple[str, int, int]] = []

        def fake_request_info(file_path: str, line: int, column: int, **_kwargs: object) -> str | None:
            calls.append((file_path, line, column))
            simulated_time[0] += 0.03
            if (file_path, line, column) == ("a.m", 10, 4):
                return None
            return f"{file_path}:{line}:{column}"

        monkeypatch.setattr(retriever, "_request_info", fake_request_info)

        sym_a1 = self._make_coord_symbol("fn1", "a.m", 1, 2)
        sym_a1_dup_before_budget = self._make_coord_symbol("fn1_alias", "a.m", 1, 2)
        sym_a_none = self._make_coord_symbol("noDoc", "a.m", 10, 4)
        sym_a_none_dup_after_budget = self._make_coord_symbol("noDoc2", "a.m", 10, 4)
        sym_a1_dup_after_budget = self._make_coord_symbol("fn1_late", "a.m", 1, 2)
        sym_a_budget_skipped = self._make_coord_symbol("skippedFn", "a.m", 20, 0)
        sym_b_same_coords = self._make_coord_symbol("otherFileFn", "b.m", 1, 2)

        # Ordering inside a.m:
        # - sym_a1: miss -> RPC #1 (spent = 0.03 < 0.05) -> caches "a.m:1:2"
        # - sym_a1_dup_before_budget: cache hit -> "a.m:1:2" (no RPC, spent stays 0.03)
        # - sym_a_none: miss -> RPC #2 (spent = 0.06 >= 0.05) -> caches None
        # - sym_a_none_dup_after_budget: cache hit AFTER budget exceeded -> None (no RPC!)
        # - sym_a1_dup_after_budget: cache hit AFTER budget exceeded -> "a.m:1:2" (no RPC!)
        # - sym_a_budget_skipped: miss AFTER budget exceeded -> budget-skipped None (no RPC, NOT cached!)
        # And in b.m:
        # - sym_b_same_coords: different file (spent = 0.06 >= 0.05) -> does NOT collide with a.m's (1, 2) cache!
        batch_result = retriever.request_info_for_symbol_batch(
            [
                sym_a1,
                sym_a1_dup_before_budget,
                sym_a_none,
                sym_a_none_dup_after_budget,
                sym_a1_dup_after_budget,
                sym_a_budget_skipped,
                sym_b_same_coords,
            ]
        )

        assert calls == [("a.m", 1, 2), ("a.m", 10, 4)]
        assert batch_result[sym_a1] == "a.m:1:2"
        assert batch_result[sym_a1_dup_before_budget] == "a.m:1:2"
        assert batch_result[sym_a1_dup_after_budget] == "a.m:1:2"
        assert batch_result[sym_a_none] is None
        assert batch_result[sym_a_none_dup_after_budget] is None
        assert batch_result[sym_a_budget_skipped] is None
        assert batch_result[sym_b_same_coords] is None

        # Cross-file isolation with ample budget: (1, 2) in a.m and b.m each trigger their own lookup
        project.serena_config.symbol_info_budget = 10.0
        project.project_config.symbol_info_budget = 10.0
        calls.clear()
        cross_res = retriever.request_info_for_symbol_batch([sym_a1, sym_b_same_coords])
        assert calls == [("a.m", 1, 2), ("b.m", 1, 2)]
        assert cross_res[sym_a1] == "a.m:1:2"
        assert cross_res[sym_b_same_coords] == "b.m:1:2"

        # Exceptions propagate and never poison subsequent lookups
        err_calls = 0

        def flaky_info(_fp: str, _l: int, _c: int, **_kw: object) -> str | None:
            nonlocal err_calls
            err_calls += 1
            if err_calls == 1:
                raise RuntimeError("transient hover error")
            return "recovered"

        monkeypatch.setattr(retriever, "_request_info", flaky_info)
        with pytest.raises(RuntimeError, match="transient hover error"):
            retriever.request_info_for_symbol_batch([sym_a1, sym_a1_dup_before_budget])
        recovered = retriever.request_info_for_symbol_batch([sym_a1])
        assert recovered[sym_a1] == "recovered"

    @pytest.mark.parametrize(
        ("rel_path", "requested_depth", "expected_depth"),
        [
            ("Widget.m", -1, 1),
            ("UPPER.M", -1, 1),
            ("Widget.m", 0, 0),
            ("Main.java", -1, 1),
            ("Main.kt", -1, 1),
            ("Main.JAVA", -1, 0),
            ("module.py", -1, 0),
            ("index.ts", -1, 0),
        ],
    )
    def test_get_symbols_overview_default_depth_and_matlab_class_children_filtering(
        self,
        tmp_path,
        monkeypatch: pytest.MonkeyPatch,
        rel_path: str,
        requested_depth: int,
        expected_depth: int,
    ) -> None:
        import json

        from serena.repl.api.lsp_api import LspApi

        target_file = tmp_path / rel_path
        target_file.write_text("% stub\n", encoding="utf-8")

        agent = MagicMock()
        agent.serena_config.default_max_tool_answer_chars = 10_000
        agent.get_language_backend.return_value.is_lsp.return_value = True
        project = MagicMock()
        project.project_root = str(tmp_path)
        agent.get_active_project_or_raise.return_value = project

        # Build a classdef hierarchy with Method, Constructor, Property, Event, EnumMember, and nested fn inside Method
        nested_fn_raw: ls_types.UnifiedSymbolInformation = {
            "name": "nestedClosure",
            "kind": SymbolKind.Function,
            "children": [],
        }
        method_raw: ls_types.UnifiedSymbolInformation = {
            "name": "doWork",
            "kind": SymbolKind.Method,
            "children": [nested_fn_raw],
        }
        nested_fn_raw["parent"] = method_raw
        ctor_raw: ls_types.UnifiedSymbolInformation = {"name": "Widget", "kind": SymbolKind.Constructor, "children": []}
        prop_raw: ls_types.UnifiedSymbolInformation = {"name": "Gain", "kind": SymbolKind.Property, "children": []}
        ev_raw: ls_types.UnifiedSymbolInformation = {"name": "Updated", "kind": SymbolKind.Event, "children": []}
        enum_raw: ls_types.UnifiedSymbolInformation = {"name": "Idle", "kind": SymbolKind.EnumMember, "children": []}
        cls_raw: ls_types.UnifiedSymbolInformation = {
            "name": "Widget",
            "kind": SymbolKind.Class,
            "children": [method_raw, ctor_raw, prop_raw, ev_raw, enum_raw],
        }
        for child in cls_raw["children"]:
            child["parent"] = cls_raw
        local_fn_raw: ls_types.UnifiedSymbolInformation = {
            "name": "fileLocalHelper",
            "kind": SymbolKind.Function,
            "children": [],
            "parent": None,
        }

        from serena.symbol import LanguageServerSymbolQueryResult

        retriever = MagicMock()
        retriever.can_analyze_file.return_value = True
        retriever.get_symbol_overview_with_status.return_value = LanguageServerSymbolQueryResult(
            symbols=[LanguageServerSymbol(cls_raw), LanguageServerSymbol(local_fn_raw)],
            scope_kind="file",
        )

        api = LspApi(agent)
        monkeypatch.setattr(api, "_create_symbol_retriever", lambda: retriever)

        overview = api.get_symbols_overview(rel_path, depth=requested_depth)
        rendered = json.loads(overview.represent())
        assert "Function" in rendered and "fileLocalHelper" in rendered["Function"]
        if expected_depth == 1:
            # At depth=1, Class list item is {"Widget": {"Method": [...], "Constructor": [...]}},
            # excluding Property/Event/EnumMember and depth-2 nestedClosure
            assert isinstance(rendered["Class"], list) and len(rendered["Class"]) == 1
            cls_children = rendered["Class"][0]["Widget"]
            assert "Method" in cls_children and "doWork" in cls_children["Method"]
            assert "Constructor" in cls_children and "Widget" in cls_children["Constructor"]
            assert "Property" not in cls_children
            assert "Event" not in cls_children
            assert "EnumMember" not in cls_children
            assert "nestedClosure" not in json.dumps(cls_children)
        else:
            assert rendered["Class"] == ["Widget"]

    def test_external_find_declaration_appends_bounded_info_preserving_base_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from serena.repl.api.lsp_api import LspApi
        from serena.symbol import DefiningLanguageServerSymbolResult
        from serena.tools.symbol_tools import FindDeclarationTool
        from solidlsp.ls import ExternalDefinitionTarget

        agent = MagicMock()
        agent.serena_config.default_max_tool_answer_chars = 2_000  # max_info_chars = max(512, 1000) = 1000
        agent.get_language_backend.return_value.is_lsp.return_value = True
        project = MagicMock()
        agent.get_active_project_or_raise.return_value = project

        api = LspApi(agent)
        retriever = MagicMock()
        editor = MagicMock()
        monkeypatch.setattr(api, "_create_symbol_retriever", lambda: retriever)
        monkeypatch.setattr(api, "_create_ls_code_editor", lambda _r: editor)

        tool = object.__new__(FindDeclarationTool)
        tool.agent = agent
        monkeypatch.setattr(tool, "_api", lambda: api)

        # Containing symbol starts at 0-based line 10, and line has a non-BMP emoji '😀' (2 UTF-16 code units!)
        containing_sym = MagicMock()
        containing_sym.get_body_line_numbers_or_raise.return_value = (10, 15)
        retriever.find_unique.return_value = containing_sym
        editor.read_file.return_value = 'function demo()\n    % 😀\n    y = "😀" + rcosdesign(0.25, 6, 4);\nend\n'

        long_fs_path = ("C:/Program_Files/MATLAB/" * 15) + "rcosdesign.m"
        retriever.find_declaration_with_status.return_value = DefiningLanguageServerSymbolResult(
            symbol=None,
            status="external",
            reason=f"Symbol 'rcosdesign' is declared outside the repository ({long_fs_path}).",
            external_target=ExternalDefinitionTarget(
                qualified_name="rcosdesign",
                fs_path=long_fs_path,
                kind="function",
            ),
        )

        # Oversized external hover with open ```matlab fence and astral emojis
        oversized_hover = "```matlab\n% external function — rcosdesign\n" + ("% 😀 raised cosine line\n" * 80) + "```"
        hover_pos_calls: list[tuple[str, int, int]] = []

        def fake_info_at_pos(rel_path: str, line: int, col: int) -> str | None:
            hover_pos_calls.append((rel_path, line, col))
            return oversized_hover

        retriever.request_info_at_position.side_effect = fake_info_at_pos

        # 1. include_info=True (with include_body=False) queries exact offset-adjusted line (10 + 2 = 12)
        #    and UTF-16 column ('    y = "😀" + ' is 14 code points = 15 UTF-16 code units!)
        with pytest.raises(ValueError) as exc_info:
            tool.apply(
                relative_path="iqRrcChain.m",
                regex=r'"😀" \+ (rcosdesign)\(',
                containing_symbol_name_path="demo",
                include_info=True,
                include_body=False,
            )

        msg = str(exc_info.value)
        assert hover_pos_calls == [("iqRrcChain.m", 12, 15)]
        # Full base error message MUST be preserved verbatim at the start
        assert msg.startswith("Symbol 'rcosdesign' is declared outside the repository")
        assert long_fs_path in msg
        assert "Location: iqRrcChain.m:12:15." in msg
        assert "\n\nInfo:\n```matlab\n% external function — rcosdesign" in msg
        info_tail = msg.split("\n\nInfo:\n", 1)[1]
        assert sum(2 if ord(ch) > 0xFFFF else 1 for ch in info_tail) <= 1000
        # Open ```matlab fence must be closed cleanly and no lone surrogates may exist
        fence_lines = [ln for ln in info_tail.splitlines() if ln.lstrip().startswith("```")]
        assert len(fence_lines) % 2 == 0
        assert not any(0xD800 <= ord(ch) <= 0xDFFF for ch in msg)

        # 2. Zero hover calls when include_info=False or include_body=True
        hover_pos_calls.clear()
        with pytest.raises(ValueError) as exc_no_info:
            api.find_declaration("iqRrcChain.m", r'"😀" \+ (rcosdesign)\(', containing_symbol_name_path="demo", include_info=False)
        assert "\n\nInfo:\n" not in str(exc_no_info.value)
        assert hover_pos_calls == []

        with pytest.raises(ValueError) as exc_with_body:
            api.find_declaration(
                "iqRrcChain.m",
                r'"😀" \+ (rcosdesign)\(',
                containing_symbol_name_path="demo",
                include_body=True,
                include_info=True,
            )
        assert "\n\nInfo:\n" not in str(exc_with_body.value)
        assert hover_pos_calls == []

        # 3. Enrichment exception never masks the base ValueError
        retriever.request_info_at_position.side_effect = RuntimeError("hover broken")
        with pytest.raises(ValueError) as exc_err:
            api.find_declaration("iqRrcChain.m", r'"😀" \+ (rcosdesign)\(', containing_symbol_name_path="demo", include_info=True)
        assert str(exc_err.value).startswith("Symbol 'rcosdesign' is declared outside the repository")
        assert "\n\nInfo:\n" not in str(exc_err.value)

        # 4. Short and boundary-sized external Markdown with an unclosed fence is repaired within UTF-16 budget (Low #10)
        from serena.repl.api.lsp_api import _bound_external_declaration_info

        short_unclosed = "```matlab\nfunction y = f(x)"
        repaired_short = _bound_external_declaration_info(short_unclosed, 512)
        assert repaired_short == "```matlab\nfunction y = f(x)\n```"
        assert sum(1 for ln in repaired_short.splitlines() if ln.lstrip().startswith("```")) % 2 == 0

        # Boundary case: len(content) == 510 <= 512, but adding "\n```" (4 chars) would exceed 512 -> truncates & closes within 512!
        near_cap_unclosed = "```matlab\n" + ("a" * 500)
        assert len(near_cap_unclosed) == 510
        repaired_near_cap = _bound_external_declaration_info(near_cap_unclosed, 512)
        assert sum(2 if ord(ch) > 0xFFFF else 1 for ch in repaired_near_cap) <= 512
        assert sum(1 for ln in repaired_near_cap.splitlines() if ln.lstrip().startswith("```")) % 2 == 0

        # Valid 4-backtick outer fence containing a 3-backtick inner line is ALREADY balanced and left untouched (Re-audit Low #5)
        four_tick_balanced = "````markdown\n```matlab\nfunction f()\n````"
        assert _bound_external_declaration_info(four_tick_balanced, 512) == four_tick_balanced

        # Unclosed 4-backtick outer fence containing a 3-backtick inner line repairs with ```` (4 backticks), NOT ```!
        four_tick_unclosed = "````markdown\n```matlab\nfunction f()"
        assert _bound_external_declaration_info(four_tick_unclosed, 512) == f"{four_tick_unclosed}\n````"

        # Delimiter-like line with info string inside an already-open 3-backtick fence does NOT close the fence!
        inner_info_fence = "```matlab\n```not_a_closing_fence\nx = 1;"
        assert _bound_external_declaration_info(inner_info_fence, 512) == f"{inner_info_fence}\n```"

        # CommonMark 0-3 leading spaces rule: 4-space-indented ``` inside open fence is code content (does NOT close it),
        # and 4-space-indented ``` outside any fence is an indented code block (does NOT open a fence!)
        open_with_4space_inner = "```matlab\n    ```"
        assert _bound_external_declaration_info(open_with_4space_inner, 512) == "```matlab\n    ```\n```"
        indented_4space_outside = "Summary:\n    ```matlab\n    code"
        assert _bound_external_declaration_info(indented_4space_outside, 512) == indented_4space_outside


def test_find_field_path_usages_default_tool_registration_and_jetbrains_exclusion() -> None:
    from serena.config.context_mode import SerenaAgentMode
    from serena.tools import FindFieldPathUsagesTool, ToolRegistry
    from serena.tools.tools_base import ToolMarkerOptional

    registry = ToolRegistry()
    assert registry.get_tool_class_by_name("find_field_path_usages") is FindFieldPathUsagesTool
    assert not issubclass(FindFieldPathUsagesTool, ToolMarkerOptional)
    assert FindFieldPathUsagesTool.get_name_from_cls() == "find_field_path_usages"
    assert FindFieldPathUsagesTool not in registry.get_tool_classes_optional()
    assert FindFieldPathUsagesTool in registry.get_tool_classes_default_enabled()

    jetbrains_mode = SerenaAgentMode.from_name_internal("jetbrains")
    assert "find_field_path_usages" in jetbrains_mode.excluded_tools


@pytest.mark.parametrize("method", ["find_field_path_usages", "get_struct_shape"])
def test_field_analysis_reports_why_workspace_indexing_is_required(method: str) -> None:
    from unittest.mock import MagicMock

    from serena.repl.api.lsp_api import LspFieldPathUsages, LspFieldPathUsagesRenderer, LspStructShape, LspStructShapeRenderer
    from solidlsp.field_analysis import FieldPathUsagesResult, StructShapeResult

    reason = f"MATLAB workspace indexing (index_workspace) is disabled; {method} is unavailable."
    budget = 200
    if method == "find_field_path_usages":
        usages = FieldPathUsagesResult.unsupported(reason)
        answer = LspFieldPathUsages(usages, LspFieldPathUsagesRenderer(MagicMock(), budget)).represent()
    else:
        shape = StructShapeResult.unsupported(reason, site_mode="counts")
        answer = LspStructShape(shape, LspStructShapeRenderer(MagicMock(), budget)).represent()
    assert len(answer) <= budget
    assert answer.startswith("WARNING:") and "unsupported" in answer and reason in answer


def test_lsp_field_path_usages_renderer_utf16_and_warning_preservation(tmp_path: Path) -> None:
    import json
    from unittest.mock import MagicMock, patch

    from serena.repl.api.lsp_api import LspApi, LspFieldPathUsages, LspFieldPathUsagesRenderer
    from solidlsp.field_analysis import (
        FieldAnalysisCoverage,
        FieldCoverageCause,
        FieldPathUnresolvedCandidate,
        FieldPathUsagesResult,
        FieldSelection,
        FieldSiteContext,
        FieldUsageSite,
    )
    from solidlsp.ls import SolidLanguageServer
    from solidlsp.navigation import BoundPositionTarget, NavigationPosition
    from solidlsp.symbol_source import SymbolSourceVerifier

    file = tmp_path / "run.m"
    text = "\n" * 10 + 'function demo(cfg)\n\n    "\U0001f600"; v = cfg.channel.cfoMax;\nend\n'
    file.write_bytes(text.replace("\n", "\r\n").encode("utf-8-sig"))
    source, _ = SymbolSourceVerifier.capture_current_source(
        uri=file.as_uri(), abs_path=str(file), relative_path=file.name, open_buffer=None
    )
    target = BoundPositionTarget(source=source, position=NavigationPosition(line=12, character=26))

    # 1. Default SolidLanguageServer returns unsupported for non-MATLAB language servers
    class _DummyLS(SolidLanguageServer):
        def _create_base_initialize_params(self) -> dict:
            return {}

        def _start_server(self) -> None:
            pass

    dummy_ls = object.__new__(_DummyLS)
    default_res = dummy_ls.request_field_path_usages_with_status(target)
    assert default_res.status == "unsupported"
    assert default_res.producer_status == "unsupported"
    assert default_res.reader_status == "unsupported"
    assert default_res.existence_check_status == "unsupported"

    # 2. LspFieldPathUsagesRenderer groups occurrences by file (0-based line) and preserves WARNING even under tiny budget
    mock_agent = MagicMock()
    mock_agent.serena_config.default_max_tool_answer_chars = 10000

    partial_res = FieldPathUsagesResult(
        coverage=FieldAnalysisCoverage(causes=(FieldCoverageCause(kind="unresolved_candidates", affects=("reader",)),)),
        unresolved_candidate_count=1,
        unresolved_candidates_received=1,
        query=FieldSelection(
            uri="file:///repo/run.m",
            relative_path="run.m",
            range={"start": {"line": 4, "character": 10}, "end": {"line": 4, "character": 16}},
            root_variable="cfg",
            segments=("channel", "cfoMax"),
            enclosing_scope="run",
            origins=("defaultConfig:cfg",),
        ),
        producers=[
            FieldUsageSite(
                context=FieldSiteContext(
                    uri="file:///repo/defaultConfig.m",
                    relative_path="defaultConfig.m",
                    expression="cfg.channel.cfoMax = 100",
                    enclosing_scope="defaultConfig",
                    syntax_kind="dotted_write",
                ),
                range={"start": {"line": 2, "character": 4}, "end": {"line": 2, "character": 22}},
                snippet="cfg.channel.cfoMax = 100;",
                match_role="exact",
                origin_label="defaultConfig:cfg",
            )
        ],
        readers=[
            FieldUsageSite(
                context=FieldSiteContext(
                    uri="file:///repo/run.m",
                    relative_path="run.m",
                    expression="cfg.channel.cfoMax",
                    enclosing_scope="run",
                    syntax_kind="dotted_read",
                    via_helper="getField",
                ),
                range={"start": {"line": 4, "character": 4}, "end": {"line": 4, "character": 22}},
                match_role="exact",
            )
        ],
        unresolved_candidates=[
            FieldPathUnresolvedCandidate(
                uri="file:///repo/inspect.m",
                relative_path="inspect.m",
                range={"start": {"line": 2, "character": 0}, "end": {"line": 2, "character": 15}},
                expression="cfg.channel.(k)",
                category="reader",
                kind="dynamic_field_access",
                reason="Dynamic field name",
            )
        ],
    )
    renderer = LspFieldPathUsagesRenderer(mock_agent, max_answer_chars=-1)
    rendered_full = LspFieldPathUsages(partial_res, renderer).represent()
    warning = rendered_full.split("\n", 1)[0]
    assert warning.startswith("WARNING: Field-path results are partial")
    assert "producers=complete[1]" in warning
    assert "readers=partial[1]" in warning

    parsed = json.loads(rendered_full.split("\n", 1)[1])
    assert parsed["query"]["line"] == 4
    assert parsed["query"]["character"] == 10
    assert parsed["query"]["segments"] == ["channel", "cfoMax"]
    assert parsed["query"]["root_variable"] == "cfg"
    assert parsed["producers"]["by_file"]["defaultConfig.m"][0]["origin_label"] == "defaultConfig:cfg"
    assert parsed["producers"]["by_file"]["defaultConfig.m"][0]["line"] == 2
    assert parsed["producers"]["by_file"]["defaultConfig.m"][0]["character"] == 4
    assert parsed["producers"]["by_file"]["defaultConfig.m"][0]["snippet"] == "cfg.channel.cfoMax = 100;"
    assert parsed["readers"]["by_file"]["run.m"][0]["line"] == 4
    assert parsed["readers"]["by_file"]["run.m"][0]["character"] == 4
    assert parsed["readers"]["by_file"]["run.m"][0]["via_helper"] == "getField"
    assert len(parsed["unresolved_candidates"]) == 1
    assert parsed["unresolved_candidates"][0]["line"] == 2
    assert parsed["unresolved_candidates"][0]["character"] == 0

    # same-line reads, astral UTF-16 start columns, and snippet-free / compact answers stay distinct
    same_line_ctx = FieldSiteContext(
        uri="file:///repo/run.m",
        relative_path="run.m",
        expression="s.x",
        enclosing_scope="demo",
        syntax_kind="dotted_read",
    )
    astral_line = '    "\U0001f600"; v = s.x + s.x;'
    first_x_col = len(astral_line[: astral_line.index("x")].encode("utf-16-le")) // 2
    second_x_col = len(astral_line[: astral_line.rindex("x")].encode("utf-16-le")) // 2
    assert second_x_col > first_x_col
    same_line_res = FieldPathUsagesResult(
        coverage=FieldAnalysisCoverage(causes=(FieldCoverageCause(kind="unresolved_candidates", affects=("reader",)),)),
        unresolved_candidate_count=1,
        unresolved_candidates_received=1,
        query=partial_res.query,
        producers=partial_res.producers,
        readers=[
            FieldUsageSite(
                context=same_line_ctx,
                range={"start": {"line": 12, "character": first_x_col}, "end": {"line": 12, "character": first_x_col + 1}},
                match_role="exact",
            ),
            FieldUsageSite(
                context=same_line_ctx,
                range={"start": {"line": 12, "character": second_x_col}, "end": {"line": 12, "character": second_x_col + 1}},
                match_role="exact",
            ),
        ],
        unresolved_candidates=partial_res.unresolved_candidates,
    )
    with patch("pathlib.Path.read_bytes", side_effect=AssertionError("Renderer must not read source files")):
        same_line_full = LspFieldPathUsages(same_line_res, LspFieldPathUsagesRenderer(mock_agent, -1)).represent()
    same_line_parsed = json.loads(same_line_full.split("\n", 1)[1])
    same_line_readers = same_line_parsed["readers"]["by_file"]["run.m"]
    assert [(r["line"], r["character"]) for r in same_line_readers] == [(12, first_x_col), (12, second_x_col)]
    assert all("snippet" not in r for r in same_line_readers)

    compact_budget = len(same_line_full) - 10
    same_line_compact = LspFieldPathUsages(same_line_res, LspFieldPathUsagesRenderer(mock_agent, compact_budget)).represent()
    assert same_line_compact.startswith("WARNING:")
    assert LspFieldPathUsagesRenderer.COMPACT_PREFIX in same_line_compact
    compact_parsed = json.loads(same_line_compact.split(LspFieldPathUsagesRenderer.COMPACT_PREFIX, 1)[1])
    compact_readers = compact_parsed["readers"]["by_file"]["run.m"]
    assert [(r["line"], r["character"]) for r in compact_readers] == [(12, first_x_col), (12, second_x_col)]
    assert all("expression" not in r and "snippet" not in r for r in compact_readers)

    assert parsed["coverage_causes"] == [{"kind": "unresolved_candidates", "affects": ["reader"]}]
    assert parsed["unresolved_candidate_count"] == parsed["unresolved_candidates_retained"] == 1

    # a short warning leaves room for complete per-file counts
    counts_answer = LspFieldPathUsages(partial_res, LspFieldPathUsagesRenderer(mock_agent, 650)).represent()
    assert len(counts_answer) <= 650 and counts_answer.startswith("WARNING:")
    counts = json.loads(counts_answer.split("\n")[-1])
    assert counts["target"] == "cfg.channel.cfoMax"
    assert counts["readers"]["per_file"] == {"run.m": 1}
    assert counts["coverage_causes"] == parsed["coverage_causes"]
    assert counts["unresolved_candidate_count"] == 1

    # reserve room for both the warning and the server total
    for budget in (8, 60, 150, 500, 600, len(rendered_full) - 1, len(rendered_full)):
        renderer = LspFieldPathUsagesRenderer(mock_agent, max_answer_chars=budget)
        answer = LspFieldPathUsages(partial_res, renderer).represent()
        assert len(answer) <= budget
        assert answer.startswith("WARNING:")
        if budget >= 60:
            assert "partial" in answer
            assert "unresolved=1" in answer or '"unresolved_candidate_count":1' in answer

    # check the unsupported result through the same answer limits
    for budget in (60, 10_000):
        unavailable = LspFieldPathUsages(
            default_res,
            LspFieldPathUsagesRenderer(mock_agent, budget),
        ).represent()
        assert len(unavailable) <= budget
        assert unavailable.startswith("WARNING:") and "unsupported" in unavailable
    assert json.loads(unavailable.split("\n", 1)[1])["unsupported_reason"] == default_res.coverage.unsupported_reason

    # 3. LspApi.find_field_path_usages converts emoji UTF-16 columns and applies containing_symbol_name_path offset
    mock_project = MagicMock()
    mock_agent.get_active_project_or_raise.return_value = mock_project
    mock_agent.get_language_backend.return_value.is_lsp.return_value = True

    retriever = MagicMock()
    retriever.find_field_path_usages.return_value = partial_res
    retriever.get_language_server.return_value.find_open_buffer_for_path.return_value = None
    fake_symbol = retriever.find_unique.return_value
    fake_symbol.get_body_start_position_or_raise.return_value = MagicMock(line=10, col=0)
    fake_symbol.get_body_end_position_or_raise.return_value = MagicMock(line=14, col=0)
    fake_symbol.source_snapshot = source

    api = LspApi(mock_agent)
    with patch.object(api, "_create_symbol_retriever", return_value=retriever):
        res_obj = api.find_field_path_usages(
            relative_path="run.m",
            regex=r"cfg\.channel\.(cfoMax)",
            containing_symbol_name_path="demo",
            include_snippets=False,
        )
    retriever.find_field_path_usages.assert_called_once_with(target, include_snippets=False)
    assert res_obj.result is partial_res


@pytest.mark.parametrize("opened", [False, True], ids=["closed", "open"])
def test_named_matlab_references_bind_selected_revision(tmp_path: Path, opened: bool) -> None:
    """Send the selected buffer or raw file revision in the only reference request."""
    import hashlib

    from solidlsp.language_servers.matlab_navigation import MatlabAuthoritativeNavigation
    from solidlsp.ls import SymbolQueryNamePathSelector, SymbolQueryPathSegment

    path = tmp_path / "mainFn.m"
    disk = b"\xef\xbb\xbffunction mainFn()\r\nend\r\n"
    path.write_bytes(disk)
    buffer = MagicMock()
    text = "function mainFn()\n% changed in editor\nend\n"
    buffer.capture_state.return_value = MagicMock(version=4, contents=text)

    ls = MagicMock()
    ls.repository_root_path = str(tmp_path)
    ls._abs_workspace_folders_all = [str(tmp_path.resolve())]
    ls.is_ignored_path.return_value = False
    ls.find_open_buffer_for_path.return_value = buffer if opened else None
    ls.parse_symbol_query_selector.return_value = SymbolQueryNamePathSelector(
        segments=(SymbolQueryPathSegment(name="mainFn"),), match_mode="exact"
    )
    ls.get_authoritative_navigation.return_value = MatlabAuthoritativeNavigation(ls)
    ls.server.send_request.side_effect = SolidLSPException("reference analysis failed")
    project = MagicMock()
    project.get_language_server_manager_or_raise.return_value.get_language_server.return_value = ls

    with pytest.raises(SolidLSPException, match="reference analysis failed"):
        LanguageServerSymbolRetriever(project).find_referencing_symbols_with_status("/mainFn", path.name)
    source = (
        {"uri": path.as_uri(), "lifecycleState": "open", "openVersion": 4, "textUtf8Sha256": hashlib.sha256(text.encode()).hexdigest()}
        if opened
        else {"uri": path.as_uri(), "lifecycleState": "closed", "rawByteSha256": hashlib.sha256(disk).hexdigest()}
    )
    ls.server.send_request.assert_called_once_with(
        "matlab/referencesWithStatus",
        {
            "target": {
                "kind": "name",
                "source": source,
                "selector": {"kind": "namePath", "segments": [{"name": "mainFn"}], "matchMode": "exact"},
            },
            "includeDeclaration": False,
            "includeImports": False,
        },
    )


def test_find_outgoing_calls_renderer_api_and_jetbrains_exclusion() -> None:
    import json
    from typing import cast
    from unittest.mock import MagicMock, patch

    from serena.config.context_mode import SerenaAgentMode
    from serena.repl.api.lsp_api import LspApi, LspOutgoingCalls, LspOutgoingCallsRenderer
    from serena.tools import FindOutgoingCallsTool, ToolRegistry
    from serena.tools.tools_base import ToolMarkerOptional
    from solidlsp.ls_types import SymbolKind
    from solidlsp.navigation import (
        AuthoritativeOutgoingResult,
        BuiltinExternalTarget,
        CallEdge,
        FileExternalTarget,
        MetadataExternalTarget,
        NavigationDroppedLocation,
        NavigationEntity,
        NavigationPosition,
        NavigationRange,
        ResolvedCallSite,
        UnresolvedCallSite,
        WorkspaceCallee,
    )
    from solidlsp.symbol_source import DiskSourceEvidence, SymbolSourceSnapshot

    # 1. Default tool registration (non-optional) and JetBrains mode exclusion
    registry = ToolRegistry()
    assert registry.get_tool_class_by_name("find_outgoing_calls") is FindOutgoingCallsTool
    assert not issubclass(FindOutgoingCallsTool, ToolMarkerOptional)
    assert FindOutgoingCallsTool not in registry.get_tool_classes_optional()
    assert FindOutgoingCallsTool in registry.get_tool_classes_default_enabled()
    assert FindOutgoingCallsTool.get_name_from_cls() == "find_outgoing_calls"
    jb_mode = SerenaAgentMode.from_name_internal("jetbrains")
    assert "find_outgoing_calls" in jb_mode.excluded_tools

    mock_agent = MagicMock()
    mock_agent.serena_config.default_max_tool_answer_chars = 100_000

    def mk_range(sl: int, sc: int, el: int, ec: int) -> NavigationRange:
        return NavigationRange(start=NavigationPosition(line=sl, character=sc), end=NavigationPosition(line=el, character=ec))

    snap_main = SymbolSourceSnapshot(
        uri="file:///repo/mainFn.m",
        absolute_path="/repo/mainFn.m",
        relative_path="mainFn.m",
        evidence=DiskSourceEvidence(raw_byte_sha256="a" * 64),
    )
    caller_ent = NavigationEntity(
        id="e_main",
        entity_kind="symbol",
        uri=snap_main.uri,
        relative_path="mainFn.m",
        absolute_path="/repo/mainFn.m",
        name="mainFn",
        name_path="mainFn",
        container_name="",
        symbol_kind=SymbolKind.Function,
        range=mk_range(0, 0, 10, 3),
        selection_range=mk_range(0, 13, 0, 19),
        source_snapshot=snap_main,
        qualified_name="mainFn",
    )
    helper_ent = NavigationEntity(
        id="e_helper",
        entity_kind="symbol",
        uri=snap_main.uri,
        relative_path="mainFn.m",
        absolute_path="/repo/mainFn.m",
        name="localHelper",
        name_path="localHelper",
        container_name="mainFn",
        symbol_kind=SymbolKind.Function,
        range=mk_range(11, 0, 13, 3),
        selection_range=mk_range(11, 15, 11, 26),
        source_snapshot=snap_main,
        qualified_name="mainFn/localHelper",
    )
    ext_isfield = BuiltinExternalTarget(qualified_name="isfield")
    ext_meta_dup = MetadataExternalTarget(qualified_name="Dup", kind="class")
    ext_file_dup = FileExternalTarget(qualified_name="Dup", kind="function", uri="file:///C:/toolbox/Dup.m")

    # Three-site oracle for mainFn/localHelper + two sites on the same line (line 3) + three distinct external identities
    helper_callee = WorkspaceCallee(entity=helper_ent, kind="local_function")
    complete_res = AuthoritativeOutgoingResult(
        caller=caller_ent,
        caller_kind="function",
        sites=(
            ResolvedCallSite(
                range=mk_range(3, 8, 3, 19),
                expression="localHelper",
                edges=(CallEdge(callee=helper_callee, edge_kind="direct_call", is_virtual_dispatch=False),),
            ),
            ResolvedCallSite(
                range=mk_range(3, 25, 3, 32),
                expression="isfield",
                edges=(CallEdge(callee=ext_isfield, edge_kind="direct_call", is_virtual_dispatch=False),),
            ),
            ResolvedCallSite(
                range=mk_range(4, 10, 4, 21),
                expression="@localHelper",
                edges=(CallEdge(callee=helper_callee, edge_kind="function_handle", is_virtual_dispatch=False),),
            ),
            ResolvedCallSite(
                range=mk_range(5, 4, 5, 7),
                expression="Dup",
                edges=(
                    CallEdge(callee=ext_meta_dup, edge_kind="constructor", is_virtual_dispatch=False),
                    CallEdge(callee=ext_file_dup, edge_kind="direct_call", is_virtual_dispatch=False),
                ),
            ),
            ResolvedCallSite(
                range=mk_range(6, 13, 6, 24),
                expression="localHelper",
                edges=(CallEdge(callee=helper_callee, edge_kind="direct_call", is_virtual_dispatch=False),),
            ),
        ),
    )

    # 2. Hiding external callees counts distinct externals without downgrading status and renders paired per-site objects
    assert complete_res.status == "complete"
    renderer = LspOutgoingCallsRenderer(mock_agent, max_answer_chars=-1)
    rendered_no_ext = LspOutgoingCalls(complete_res, renderer, include_external=False).represent()
    assert not rendered_no_ext.startswith("WARNING:")
    parsed_no_ext = json.loads(rendered_no_ext)
    assert parsed_no_ext["status"] == "complete"
    assert parsed_no_ext["external_callees_count"] == 3
    assert "external_callees" not in parsed_no_ext
    assert len(parsed_no_ext["workspace_callees"]) == 1
    helper_group = parsed_no_ext["workspace_callees"][0]
    assert "from_ranges" not in helper_group and "edge_kinds" not in helper_group
    assert [(s["range"]["start"]["line"], s["edge_kind"], s["is_virtual_dispatch"]) for s in helper_group["sites"]] == [
        (3, "direct_call", False),
        (4, "function_handle", False),
        (6, "direct_call", False),
    ]

    rendered_with_ext = LspOutgoingCalls(complete_res, renderer, include_external=True).represent()
    parsed_with_ext = json.loads(rendered_with_ext)
    assert len(parsed_with_ext["external_callees"]) == 3
    ext_builtin, ext_meta, ext_file = parsed_with_ext["external_callees"]
    assert ext_builtin["origin"] == "builtin"
    assert ext_builtin["qualified_name"] == "isfield"
    assert ext_builtin["kind"] == "builtin"
    assert "uri" not in ext_builtin and "fs_path" not in ext_builtin
    assert ext_builtin["sites"] == [
        {
            "range": {"start": {"line": 3, "character": 25}, "end": {"line": 3, "character": 32}},
            "expression": "isfield",
            "edge_kind": "direct_call",
            "is_virtual_dispatch": False,
        }
    ]
    assert ext_meta["origin"] == "metadata"
    assert ext_meta["qualified_name"] == "Dup"
    assert ext_meta["kind"] == "class"
    assert "uri" not in ext_meta and "fs_path" not in ext_meta
    assert ext_meta["sites"] == [
        {
            "range": {"start": {"line": 5, "character": 4}, "end": {"line": 5, "character": 7}},
            "expression": "Dup",
            "edge_kind": "constructor",
            "is_virtual_dispatch": False,
        }
    ]
    assert ext_file["origin"] == "file"
    assert ext_file["qualified_name"] == "Dup"
    assert ext_file["kind"] == "function"
    assert ext_file["uri"] == "file:///C:/toolbox/Dup.m"
    assert "fs_path" not in ext_file
    assert ext_file["sites"] == [
        {
            "range": {"start": {"line": 5, "character": 4}, "end": {"line": 5, "character": 7}},
            "expression": "Dup",
            "edge_kind": "direct_call",
            "is_virtual_dispatch": False,
        }
    ]

    # report the final issue counts once and fit the entire warning within the answer limit
    partial_res = AuthoritativeOutgoingResult(
        caller=caller_ent,
        caller_kind="function",
        sites=(
            *complete_res.sites,
            UnresolvedCallSite(
                range=mk_range(7, 4, 7, 13),
                expression="u.compute",
                issue="untyped_receiver",
                reason='Receiver "u" has no statically known class type.',
            ),
            UnresolvedCallSite(
                range=mk_range(8, 4, 8, 10),
                expression="secret",
                issue="filtered_target",
                reason="Call target was omitted by project access policy.",
            ),
        ),
        dropped_locations=(NavigationDroppedLocation(uri="", path=None, reason="ignored_path"),),
    )
    answer = LspOutgoingCalls(partial_res, renderer)
    warning = answer.completeness_warning
    assert warning is not None and warning.startswith("WARNING: Outgoing-calls results are partial")
    assert "unresolved_sites=2" in warning and "dropped_locations=1" in warning
    assert "untyped_receiver=1" in warning and "filtered_target=1" in warning and "ignored_path=1" in warning
    rendered_partial = answer.represent()
    assert rendered_partial.startswith(warning + "\n")
    parsed_partial = json.loads(rendered_partial.split("\n", 1)[1])
    assert [u["issue"] for u in parsed_partial["unresolved_sites"]] == ["untyped_receiver", "filtered_target"]

    # Reduced direct and unresolved sites on one line retain distinct UTF-16 columns.
    reduced_res = AuthoritativeOutgoingResult(
        caller=caller_ent,
        caller_kind="function",
        sites=(
            ResolvedCallSite(
                range=mk_range(3, 4, 3, 15),
                expression="localHelper",
                edges=(CallEdge(callee=helper_callee, edge_kind="direct_call", is_virtual_dispatch=False),),
            ),
            ResolvedCallSite(
                range=mk_range(3, 20, 3, 31),
                expression="localHelper",
                edges=(CallEdge(callee=helper_callee, edge_kind="direct_call", is_virtual_dispatch=False),),
            ),
            UnresolvedCallSite(
                range=mk_range(4, 4, 4, 12),
                expression="u.first",
                issue="untyped_receiver",
                reason="Unknown receiver.",
            ),
            UnresolvedCallSite(
                range=mk_range(4, 16, 4, 24),
                expression="u.second",
                issue="untyped_receiver",
                reason="Unknown receiver.",
            ),
        ),
    )
    reduced_full = LspOutgoingCalls(reduced_res, renderer).represent()
    for budget in (len(reduced_full), len(reduced_full) - 1, 500):
        reduced_answer = LspOutgoingCalls(reduced_res, LspOutgoingCallsRenderer(mock_agent, budget)).represent()
        assert len(reduced_answer) <= budget
        reduced_json = json.loads(reduced_answer.split("\n")[-1])
        if "sites" in reduced_json["workspace_callees"][0]:
            direct_sites = reduced_json["workspace_callees"][0]["sites"]
            direct_starts = [site["range"]["start"] if "range" in site else site for site in direct_sites]
            assert [(site["line"], site["character"]) for site in direct_starts] == [(3, 4), (3, 20)]
        assert [(site["line"], site["character"]) for site in reduced_json["unresolved_sites"]] == [(4, 4), (4, 16)]

    # keep status and whole counts when site details do not fit
    for limit in (8, 15, 16, 40, 60, len(warning), 256, 800, len(rendered_partial) - 1, len(rendered_partial)):
        rendered = LspOutgoingCalls(partial_res, LspOutgoingCallsRenderer(mock_agent, limit)).represent()
        assert len(rendered) <= limit
        assert rendered.startswith("WARNING:")
        if limit >= 60:
            assert "partial" in rendered and "unresolved_sites=2" in rendered and "dropped_locations=1" in rendered
    counts = LspOutgoingCalls(partial_res, LspOutgoingCallsRenderer(mock_agent, 256)).represent()
    assert "workspace_callees=1" in counts and "external_callees=3" in counts
    with pytest.raises(ValueError, match="max_answer_chars"):
        LspOutgoingCalls(partial_res, LspOutgoingCallsRenderer(mock_agent, 7)).represent()

    # 4. Both public entry points (LspApi + FindOutgoingCallsTool) enforce explicit caller_kind and reject legacy/invalid calls
    mock_project = MagicMock()
    mock_agent.get_active_project_or_raise.return_value = mock_project
    mock_agent.get_language_backend.return_value.is_lsp.return_value = True
    retriever = MagicMock()
    retriever.find_outgoing_calls.return_value = complete_res
    api = LspApi(mock_agent)
    tool = FindOutgoingCallsTool(mock_agent)

    with patch.object(api, "_create_symbol_retriever", return_value=retriever), patch.object(tool, "_api", return_value=api):
        out_script = api.find_outgoing_calls(relative_path="caller.m", caller_kind="script")
        assert out_script.result is complete_res
        retriever.find_outgoing_calls.assert_called_with(relative_file_path="caller.m", caller_kind="script", name_path=None)

        out_name_json = tool.apply(relative_path="mainFn.m", caller_kind="name", name_path="/mainFn", include_external=True)
        assert json.loads(out_name_json)["status"] == "complete"
        retriever.find_outgoing_calls.assert_called_with(relative_file_path="mainFn.m", caller_kind="name", name_path="/mainFn")
        assert api.find_outgoing_calls(relative_path="caller.m", caller_kind="script", require_complete=True).result is complete_res
        retriever.find_outgoing_calls.return_value = partial_res
        with pytest.raises(ValueError, match="find_outgoing_calls coverage is partial"):
            tool.apply(relative_path="caller.m", caller_kind="script", require_complete=True)
        retriever.find_outgoing_calls.return_value = complete_res

        # Reject missing/blank name_path for name, supplied name_path for script, <file> sentinel, and invalid caller_kind
        for bad_call in (
            lambda: api.find_outgoing_calls(relative_path="mainFn.m", caller_kind="name"),
            lambda: api.find_outgoing_calls(relative_path="mainFn.m", caller_kind="name", name_path="   "),
            lambda: api.find_outgoing_calls(relative_path="mainFn.m", caller_kind="name", name_path="<file>"),
            lambda: api.find_outgoing_calls(relative_path="caller.m", caller_kind="script", name_path="/mainFn"),
            lambda: api.find_outgoing_calls(relative_path="caller.m", caller_kind="script", name_path="<file>"),
            lambda: tool.apply(relative_path="mainFn.m", caller_kind="name", name_path=None),
            lambda: tool.apply(relative_path="caller.m", caller_kind="script", name_path="foo"),
            lambda: api.find_outgoing_calls("<file>", cast(Any, "caller.m")),
        ):
            with pytest.raises(ValueError):
                bad_call()

    # 5. LanguageServerSymbolRetriever.find_outgoing_calls dispatches via AuthoritativeNavigation without find_unique or opening files
    from serena.symbol import LanguageServerSymbolRetriever
    from solidlsp.navigation import (
        AuthoritativeNavigation,
        BoundNameTarget,
        NavigationNamePathSelector,
        NavigationPathSegment,
        ScriptTarget,
    )

    ls_manager = MagicMock()
    retriever_project = MagicMock()
    retriever_project.get_language_server_manager_or_raise.return_value = ls_manager
    auth_ls = MagicMock()
    auth_ls.language_id = "matlab"
    nav = MagicMock(spec=AuthoritativeNavigation)
    selector = NavigationNamePathSelector(
        match_mode="exact",
        segments=(NavigationPathSegment(name="mainFn"),),
    )
    named_target = BoundNameTarget(source=snap_main, selector=selector)
    nav.bind_name_target.return_value = named_target
    nav.capture_source_view.return_value = (snap_main, MagicMock())
    nav.resolve_outgoing_calls.return_value = complete_res
    auth_ls.get_authoritative_navigation.return_value = nav
    ls_manager.get_language_server.return_value = auth_ls

    retriever_inst = LanguageServerSymbolRetriever(retriever_project)
    with patch.object(retriever_inst, "find_unique", side_effect=AssertionError("must not call find_unique")):
        named_res = retriever_inst.find_outgoing_calls(
            relative_file_path="mainFn.m",
            caller_kind="name",
            name_path="/mainFn",
        )
        assert named_res is complete_res
        nav.resolve_outgoing_calls.assert_called_once_with(named_target)

        nav.resolve_outgoing_calls.reset_mock()
        script_res = retriever_inst.find_outgoing_calls(
            relative_file_path="mainFn.m",
            caller_kind="script",
        )
        assert script_res is complete_res
        nav.capture_source_view.assert_called_once_with("mainFn.m")
        nav.resolve_outgoing_calls.assert_called_once_with(ScriptTarget(source=snap_main))
        auth_ls.open_file.assert_not_called()

    # Non-authoritative server returns a typed unsupported result without calling find_unique or opening files
    plain_ls = MagicMock()
    plain_ls.language_id = "python"
    plain_ls.get_authoritative_navigation.return_value = None
    ls_manager.get_language_server.return_value = plain_ls
    with patch.object(retriever_inst, "find_unique", side_effect=AssertionError("must not call find_unique")):
        unsup_res = retriever_inst.find_outgoing_calls(relative_file_path="mod.py", caller_kind="script")
        assert unsup_res.status == "unsupported"
        assert unsup_res.unsupported_reason and "python" in unsup_res.unsupported_reason
        unsupported = LspOutgoingCalls(unsup_res, renderer).represent()
        banner, body = unsupported.split("\n", 1)
        assert banner == "WARNING: unsupported"
        assert json.loads(body)["unsupported_reason"] == unsup_res.unsupported_reason
        explanation = f"WARNING: unsupported {unsup_res.unsupported_reason}"
        assert LspOutgoingCalls(unsup_res, LspOutgoingCallsRenderer(mock_agent, len(explanation))).represent() == explanation
        short = LspOutgoingCalls(unsup_res, LspOutgoingCallsRenderer(mock_agent, 32)).represent()
        assert short.startswith("WARNING: unsupported") and len(short) <= 32
        plain_ls.open_file.assert_not_called()


class TestAuthoritativeSymbolQueryAndCompleteness:
    """Authoritative server-owned symbol queries, completeness propagation through renderers
    and find_unique, logical-vs-physical separation, and stale-source edit guards.
    """

    @staticmethod
    def _make_sym(
        name: str,
        kind: SymbolKind,
        rel_path: str,
        *,
        line: int = 0,
        end_line: int = 5,
        name_path: str | None = None,
        qualified_name: str | None = None,
        source_snapshot=None,
        children: list[ls_types.UnifiedSymbolInformation] | None = None,
        attach_same_file_parent: bool = True,
        overload_idx: int | None = None,
    ) -> ls_types.UnifiedSymbolInformation:
        import os

        raw: ls_types.UnifiedSymbolInformation = {
            "name": name,
            "kind": kind,
            "location": {
                "uri": f"file:///repo/{rel_path.replace(os.sep, '/')}",
                "relativePath": rel_path,
                "absolutePath": f"/repo/{rel_path.replace(os.sep, '/')}",
                "range": {
                    "start": {"line": line, "character": 0},
                    "end": {"line": end_line, "character": 3},
                },
            },
            "selectionRange": {
                "start": {"line": line, "character": 9},
                "end": {"line": line, "character": 9 + len(name)},
            },
            "children": list(children or []),
        }
        if name_path is not None:
            raw["name_path"] = name_path
        if qualified_name is not None:
            raw["qualified_name"] = qualified_name
        if source_snapshot is not None:
            raw["source_snapshot"] = source_snapshot
        if overload_idx is not None:
            raw["overload_idx"] = overload_idx
        if attach_same_file_parent:
            for child in raw["children"]:
                child_rel = child.get("location", {}).get("relativePath")
                if child_rel == rel_path:
                    child["parent"] = raw
        return raw

    def test_authoritative_retriever_find_and_overview_preserve_physical_identity_and_never_fallback(self, tmp_path) -> None:
        import json
        import os

        from serena.repl.api.lsp_api import LspApi
        from solidlsp.ls import SymbolQueryAllSelector, SymbolQueryNamePathSelector, SymbolQueryPathSegment, SymbolQueryResult

        at_widget_dir = tmp_path / "src" / "+pkg" / "@Widget"
        at_widget_dir.mkdir(parents=True)
        class_file = at_widget_dir / "Widget.m"
        helper_file = at_widget_dir / "helper.m"
        unproto_file = at_widget_dir / "unprototyped.m"
        for f in (class_file, helper_file, unproto_file):
            f.write_text("% stub\n", encoding="utf-8")

        class_rel = os.path.relpath(class_file, tmp_path)
        helper_rel = os.path.relpath(helper_file, tmp_path)
        unproto_rel = os.path.relpath(unproto_file, tmp_path)

        inline_raw = self._make_sym(
            "inlineMethod",
            SymbolKind.Method,
            class_rel,
            line=2,
            end_line=4,
            name_path="Widget/inlineMethod",
            qualified_name="pkg.Widget.inlineMethod",
        )
        helper_raw = self._make_sym(
            "helper",
            SymbolKind.Method,
            helper_rel,
            line=0,
            end_line=6,
            name_path="helper",
            qualified_name="pkg.Widget.helper",
        )
        unproto_raw = self._make_sym(
            "unprototyped",
            SymbolKind.Method,
            unproto_rel,
            line=0,
            end_line=4,
            name_path="unprototyped",
            qualified_name="pkg.Widget.unprototyped",
        )
        cls_logical_raw = self._make_sym(
            "Widget",
            SymbolKind.Class,
            class_rel,
            line=0,
            end_line=7,
            name_path="Widget",
            qualified_name="pkg.Widget",
            children=[inline_raw, helper_raw, unproto_raw],
        )
        cls_depth0_raw = self._make_sym(
            "Widget",
            SymbolKind.Class,
            class_rel,
            line=0,
            end_line=7,
            name_path="Widget",
            qualified_name="pkg.Widget",
            children=[],
        )

        mock_ls = MagicMock()
        mock_ls.supports_authoritative_symbol_query.return_value = True
        mock_ls.parse_symbol_query_selector.return_value = SymbolQueryNamePathSelector(
            segments=(SymbolQueryPathSegment(name="Widget"),),
            match_mode="suffix",
        )

        captured_queries: list[Any] = []
        captured_materialize_body: list[bool] = []

        def fake_request_query(query):
            captured_queries.append(query)
            return SymbolQueryResult(scope_kind=query.scope_kind, view=query.view)

        def fake_materialize(res, *, include_body: bool = False):
            captured_materialize_body.append(include_body)
            last_query = captured_queries[-1]
            return [cls_depth0_raw] if (include_body or last_query.depth == 0) else [cls_logical_raw]

        mock_ls.request_symbol_query.side_effect = fake_request_query
        mock_ls.materialize_symbol_query_result.side_effect = fake_materialize

        project = MagicMock()
        project.project_root = str(tmp_path)
        ls_mgr = MagicMock()
        ls_mgr.get_language_server.return_value = mock_ls
        ls_mgr.iter_language_servers.return_value = [mock_ls]
        ls_mgr.has_suitable_ls_for_file.return_value = True
        project.get_language_server_manager_or_raise.return_value = ls_mgr

        agent = MagicMock()
        agent.serena_config.default_max_tool_answer_chars = 10_000
        agent.get_language_backend.return_value.is_lsp.return_value = True
        agent.get_active_project_or_raise.return_value = project
        api = LspApi(agent)

        # 1. Overview renders cross-file logical children with relative_path without reparenting
        overview_col = api.get_symbols_overview(class_rel)
        assert overview_col.completeness_warning is None
        assert overview_col.query_result is not None and overview_col.query_result.coverage.status == "complete"
        overview = json.loads(overview_col.represent())
        widget_methods = overview["Class"][0]["Widget"]["Method"]
        assert "inlineMethod" in widget_methods
        external_entries = [m for m in widget_methods if isinstance(m, dict)]
        assert {e["name"] for e in external_entries} == {"helper", "unprototyped"}
        assert all("relative_path" in e for e in external_entries)
        assert all("qualified_name" not in e for e in external_entries)
        assert "parent" not in helper_raw
        assert "parent" not in unproto_raw
        assert LanguageServerSymbol(helper_raw).get_name_path() == "helper"
        assert captured_queries[-1].selector == SymbolQueryAllSelector(top_level_only=True)
        assert captured_queries[-1].view == "logical"
        assert captured_queries[-1].depth == 1

        # 2. find_symbol(depth=1, max_matches=1) emits stored qualified_name and keeps external child physical paths
        found_col = api.find_symbol("pkg.Widget", depth=1, max_matches=1)
        assert found_col.completeness_warning is None
        found = json.loads(found_col.represent())
        assert len(found) == 1
        assert found[0]["name_path"] == "Widget"
        assert found[0]["qualified_name"] == "pkg.Widget"
        found_by_name = {m["name"]: m for m in found[0]["children"]["Method"]}
        assert set(found_by_name.keys()) == {"inlineMethod", "helper", "unprototyped"}
        assert "relative_path" not in found_by_name["inlineMethod"]
        assert found_by_name["helper"]["relative_path"] == helper_rel
        assert found_by_name["unprototyped"]["relative_path"] == unproto_rel

        # 3. include_body=True forces depth=0
        found_body = json.loads(api.find_symbol("pkg.Widget", depth=1, include_body=True).represent())
        assert "children" not in found_body[0]
        assert captured_queries[-1].depth == 0
        assert captured_materialize_body[-1] is True

        # Authoritative LS never falls back to request_full_symbol_tree or request_overview
        mock_ls.request_full_symbol_tree.assert_not_called()
        mock_ls.request_overview.assert_not_called()

    def test_symbol_query_combines_independent_workspace_results(self, tmp_path: Path) -> None:
        """A complete search in one server cannot resolve a gap in another."""
        from solidlsp.ls import SymbolQueryResult

        generic = MagicMock()
        generic.supports_authoritative_symbol_query.return_value = False
        generic.request_full_symbol_tree.return_value = []
        matlab = MagicMock()
        matlab.supports_authoritative_symbol_query.return_value = True
        matlab.materialize_symbol_query_result.return_value = []
        matlab.request_symbol_query.return_value = SymbolQueryResult(
            coverage=SymbolQueryCoverage(unsupported_codes=("indexing_disabled",)),
        )
        project = MagicMock()
        project.project_root = str(tmp_path)
        manager = project.get_language_server_manager_or_raise.return_value
        retriever = LanguageServerSymbolRetriever(project)

        manager.iter_language_servers.return_value = [matlab]
        assert retriever.find_with_status("helper").coverage.status == "unsupported"

        manager.iter_language_servers.return_value = [generic, matlab]
        mixed = retriever.find_with_status("helper")
        assert mixed.coverage.status == "partial"
        assert mixed.coverage.unsupported_codes == ("indexing_disabled",)

        matlab.request_symbol_query.return_value = SymbolQueryResult(
            coverage=SymbolQueryCoverage(limitations=("workspace_discovery",)),
        )
        limited = retriever.find_with_status("helper")
        assert limited.coverage.status == "partial"
        assert limited.coverage.limitations == ("workspace_discovery",)

    def test_find_unique_refuses_incomplete_scopes_and_tiebreaks_on_stored_qualified_name(self) -> None:
        from unittest.mock import patch

        from serena.symbol import LanguageServerSymbolQueryResult

        concrete_a = LanguageServerSymbol(
            self._make_sym(
                "helper",
                SymbolKind.Method,
                "src/+pkg/@Widget/helper.m",
                name_path="helper",
                qualified_name="pkg.Widget.helper",
            )
        )
        concrete_b = LanguageServerSymbol(
            self._make_sym(
                "helper",
                SymbolKind.Method,
                "other/@Widget/helper.m",
                name_path="helper",
                qualified_name="Widget.helper",
            )
        )

        project = MagicMock()
        project.project_root = "/repo"
        project.get_language_server_manager_or_raise.return_value = MagicMock()
        retriever = LanguageServerSymbolRetriever(project)

        # Partial or unsupported query with a single match MUST still refuse uniqueness
        with patch.object(
            retriever,
            "find_with_status",
            return_value=LanguageServerSymbolQueryResult(
                symbols=[concrete_a],
                coverage=SymbolQueryCoverage(failed_files=("src/broken.m",)),
                scope_kind="workspace",
            ),
        ):
            with pytest.raises(ValueError, match="returned 'partial'"):
                retriever.find_unique("pkg.Widget.helper")

        with patch.object(
            retriever,
            "find_with_status",
            return_value=LanguageServerSymbolQueryResult(
                symbols=[],
                coverage=SymbolQueryCoverage(unsupported_codes=("indexing_disabled",)),
                scope_kind="workspace",
            ),
        ):
            with pytest.raises(ValueError, match="returned 'unsupported'"):
                retriever.find_unique("pkg.Widget.helper")

        # Complete query tie-breaks on stored qualified_name and surfaces qualified_name + relative_path on ambiguity
        with patch.object(
            retriever,
            "find_with_status",
            return_value=LanguageServerSymbolQueryResult(
                symbols=[concrete_a, concrete_b],
                scope_kind="workspace",
            ),
        ):
            unique = retriever.find_unique("pkg.Widget.helper")
            assert unique is concrete_a
            with pytest.raises(ValueError) as exc_info:
                retriever.find_unique("helper")
            err_msg = str(exc_info.value)
            assert "pkg.Widget.helper" in err_msg
            assert "relative_path" in err_msg

    def test_completeness_warning_preserved_across_full_and_shortened_overview_and_collection_renders(self, tmp_path) -> None:
        from serena.repl.api.lsp_api import (
            LspApi,
            LspSymbolCollection,
            LspSymbolCollectionRenderer,
            LspSymbolsOverviewRenderer,
            SymbolOutputParams,
        )
        from serena.symbol import LanguageServerSymbolQueryResult

        m1 = self._make_sym("alpha", SymbolKind.Method, "src/Foo.m", line=1, end_line=3, name_path="Foo/alpha")
        m2 = self._make_sym("beta", SymbolKind.Method, "src/Foo.m", line=4, end_line=6, name_path="Foo/beta")
        cls_raw = self._make_sym("Foo", SymbolKind.Class, "src/Foo.m", line=0, end_line=8, name_path="Foo", children=[m1, m2])
        fn_raw = self._make_sym("helper", SymbolKind.Function, "src/Foo.m", line=10, end_line=15, name_path="helper")
        symbols = [LanguageServerSymbol(cls_raw), LanguageServerSymbol(fn_raw)]

        qres = LanguageServerSymbolQueryResult(
            symbols=symbols,
            coverage=SymbolQueryCoverage(failed_files=("src/broken.m",)),
            scope_kind="file",
        )
        warning = LspApi._format_symbol_query_completeness_warning(qres)
        assert warning is not None
        assert "WARNING: Symbol results are partial" in warning
        assert "failed_files=1" in warning

        agent = MagicMock()
        agent.serena_config.default_max_tool_answer_chars = 10_000

        overview_params = SymbolOutputParams(name_path=False, name=True, depth=1, kind=True)
        for budget in (10_000, 140, 95, 20):
            ov_renderer = LspSymbolsOverviewRenderer(agent, budget, overview_params, grouper=LspApi.overview_grouper_)
            rendered_ov = ov_renderer.render(LspSymbolCollection(symbols, ov_renderer, completeness_warning=warning, query_result=qres))
            assert warning in rendered_ov, f"Expected warning preserved for overview budget={budget}: {rendered_ov!r}"

        find_params = SymbolOutputParams(name_path=True, qualified_name=True, relative_path=True, kind=True, depth=0)
        for budget in (10_000, 130, 20):
            col_renderer = LspSymbolCollectionRenderer(agent, budget, find_params, grouper=LspApi.find_symbol_dict_grouper_)
            rendered_col = col_renderer.render(LspSymbolCollection(symbols, col_renderer, completeness_warning=warning, query_result=qres))
            assert warning in rendered_col, f"Expected warning preserved for collection budget={budget}: {rendered_col!r}"

        # max_matches error on partial query also includes completeness_warning
        project = MagicMock()
        project.project_root = str(tmp_path)
        agent.get_active_project_or_raise.return_value = project
        agent.get_language_backend.return_value.is_lsp.return_value = True
        api = LspApi(agent)
        retriever = MagicMock()
        retriever.find_with_status.return_value = qres
        with pytest.raises(ValueError) as exc_info:
            from unittest.mock import patch

            with patch.object(api, "_create_symbol_retriever", return_value=retriever):
                api.find_symbol("Foo", max_matches=1)
        assert warning in str(exc_info.value)

        # LspSymbolCollection carrying query_result and completeness_warning must survive pickle round-trip
        import pickle

        pickled_col = LspSymbolCollection(
            symbols, LspSymbolCollectionRenderer(agent, 10_000, find_params), completeness_warning=warning, query_result=qres
        )
        # Renderer holds agent (transient in REPL); test query_result + symbols pickleability directly
        restored_qres = pickle.loads(pickle.dumps(pickled_col.query_result))
        assert restored_qres.coverage == qres.coverage
        assert [s.get_name_path() for s in restored_qres.symbols] == ["Foo", "helper"]

    def test_code_editor_rejects_cross_file_and_stale_source_before_local_edits(self, tmp_path) -> None:
        import hashlib
        from contextlib import contextmanager
        from unittest.mock import patch

        from serena.code_editor import LanguageServerCodeEditor
        from serena.repl.api.lsp_api import LspApi
        from solidlsp.ls import LSPFileBuffer
        from solidlsp.ls_exceptions import StaleSymbolSourceError
        from solidlsp.symbol_source import DiskSourceEvidence, OpenSourceEvidence, SymbolSourceSnapshot

        # 1. Cross-file guard remains enforced
        other_sym = LanguageServerSymbol(self._make_sym("helper", SymbolKind.Method, "src/@Widget/helper.m"))
        retriever = MagicMock()
        retriever.project = MagicMock(project_root=str(tmp_path))
        retriever.find_unique.return_value = other_sym
        retriever.get_language_server.return_value.get_authoritative_mutations.return_value = None

        editor = LanguageServerCodeEditor(retriever)
        with pytest.raises(ValueError, match="belongs to"):
            editor._find_unique_symbol("helper", "src/@Widget/Widget.m")
        with pytest.raises(ValueError, match="belongs to"):
            editor.safe_delete_symbol("helper", "src/@Widget/Widget.m")

        agent = MagicMock()
        agent.get_active_project_or_raise.return_value = MagicMock()
        api = LspApi(agent)
        with patch.object(api, "_create_symbol_retriever", return_value=retriever):
            with pytest.raises(ValueError, match="belongs to"):
                api.safe_delete_symbol("helper", "src/@Widget/Widget.m")

        # 2. Stale on-disk digest (closed snapshot) refuses edit without mutating the file
        target_file = tmp_path / "demo.m"
        original_disk = "function demo()\n    x = 1;\nend\n"
        target_file.write_bytes(original_disk.encode("utf-8"))
        stale_sha = hashlib.sha256(b"function demo()\n    x = 0;\nend\n").hexdigest()

        stale_closed_sym = LanguageServerSymbol(
            self._make_sym(
                "demo",
                SymbolKind.Function,
                "demo.m",
                line=0,
                end_line=2,
                name_path="demo",
                source_snapshot=SymbolSourceSnapshot(
                    uri=target_file.as_uri(),
                    absolute_path=str(target_file),
                    relative_path="demo.m",
                    evidence=DiskSourceEvidence(raw_byte_sha256=stale_sha),
                ),
            )
        )
        fake_ls = MagicMock()
        fb = LSPFileBuffer(
            abs_path=target_file,
            uri=target_file.as_uri(),
            encoding="utf-8",
            version=0,
            language_id="matlab",
            ref_count=1,
            language_server=fake_ls,
            open_in_ls=False,
        )

        @contextmanager
        def fake_open_file(_rel: str, **_kwargs):
            yield fb

        fake_ls.open_file.side_effect = fake_open_file
        retriever2 = MagicMock()
        retriever2.project = MagicMock(project_root=str(tmp_path))
        retriever2.project.project_config.encoding = "utf-8"
        retriever2.project.language_backend.is_external_path.return_value = False
        retriever2.get_language_server.return_value = fake_ls
        retriever2.find_unique.return_value = stale_closed_sym

        editor2 = LanguageServerCodeEditor(retriever2)
        with pytest.raises(StaleSymbolSourceError, match="digest mismatch"):
            editor2.replace_body("demo", "demo.m", "function demo()\n    x = 99;\nend")
        assert target_file.read_text(encoding="utf-8") == original_disk
        fake_ls.delete_text_between_positions.assert_not_called()

        # 3. Stale open buffer version refuses edit without mutating the file
        fb_open = LSPFileBuffer(
            abs_path=target_file,
            uri=target_file.as_uri(),
            encoding="utf-8",
            version=3,
            language_id="matlab",
            ref_count=1,
            language_server=fake_ls,
            open_in_ls=False,
        )

        @contextmanager
        def fake_open_file_v3(_rel: str, **_kwargs):
            yield fb_open

        fake_ls.open_file.side_effect = fake_open_file_v3
        fake_ls.find_open_buffer_for_path.return_value = fb_open
        stale_open_sym = LanguageServerSymbol(
            self._make_sym(
                "demo",
                SymbolKind.Function,
                "demo.m",
                line=0,
                end_line=2,
                name_path="demo",
                source_snapshot=SymbolSourceSnapshot(
                    uri=target_file.as_uri(),
                    absolute_path=str(target_file),
                    relative_path="demo.m",
                    evidence=OpenSourceEvidence(
                        open_version=2,
                        text_utf8_sha256=hashlib.sha256(original_disk.encode("utf-8")).hexdigest(),
                    ),
                ),
            )
        )
        retriever2.find_unique.return_value = stale_open_sym
        with pytest.raises(StaleSymbolSourceError, match="expected 2, got 3"):
            editor2.delete_symbol("demo", "demo.m")
        assert target_file.read_text(encoding="utf-8") == original_disk
        fake_ls.delete_text_between_positions.assert_not_called()


class TestMatlabSourceRevisionEdits:
    """Public-path verification for MATLAB symbol source revision checks and coordinate-mapped edits."""

    @staticmethod
    def _build_matlab_edit_harness(
        tmp_path,
        *,
        encoding: str = "utf-8",
        line_ending_mode: str = "native",
    ):
        import threading

        from serena.code_editor import LanguageServerCodeEditor
        from serena.config.serena_config import LineEnding
        from solidlsp.language_servers.matlab_language_server import MATLAB_ANALYSIS_PROTOCOL_VERSION, MatlabLanguageServer
        from solidlsp.ls_config import LanguageServerConfig, LanguageServerId

        ls = MatlabLanguageServer.__new__(MatlabLanguageServer)
        ls.repository_root_path = str(tmp_path)
        ls.server_started = True
        ls.open_file_buffers = {}
        ls._file_buffers_lock = threading.Lock()
        ls._encoding = encoding
        ls.language_id = "matlab"
        ls.config = LanguageServerConfig(
            ls_id=LanguageServerId.MATLAB,
            encoding=encoding,
            ignored_paths=[],
            is_project_trusted=False,
        )
        ls._abs_workspace_folders_indexed = [str(tmp_path)]
        ls._abs_workspace_folders_additional = []
        ls._abs_workspace_folders_all = [str(tmp_path)]
        ls._protocol_session = MatlabLanguageServer._MatlabAnalysisProtocolSession(
            version=MATLAB_ANALYSIS_PROTOCOL_VERSION,
            index_workspace=True,
        )
        ls.is_ignored_path = lambda _rel, **_kwargs: False
        fake_transport = MagicMock()
        ls.server = fake_transport

        project = MagicMock()
        project.project_root = str(tmp_path)
        project.project_config.encoding = encoding
        project.line_ending = LineEnding.from_str(line_ending_mode)
        project.language_backend.is_external_path.return_value = False
        ls_mgr = MagicMock()
        ls_mgr.get_language_server.return_value = ls
        ls_mgr.iter_language_servers.return_value = [ls]
        ls_mgr.has_suitable_ls_for_file.return_value = True
        project.get_language_server_manager_or_raise.return_value = ls_mgr

        retriever = LanguageServerSymbolRetriever(project)
        editor = LanguageServerCodeEditor(retriever)
        return ls, fake_transport, retriever, editor

    @staticmethod
    def _single_function_response(
        file_path,
        *,
        name: str = "demo",
        start_line: int = 0,
        start_col: int = 0,
        end_line: int = 2,
        end_col: int = 3,
        sel_start_col: int = 9,
        source_record: dict,
    ) -> dict:
        return {
            "outcome": "analyzed",
            "limitations": [],
            "scopeKind": "file",
            "view": "physical",
            "matchedRootIds": ["s1"],
            "files": [
                {
                    "revision": source_record,
                    "symbols": [
                        {
                            "id": "s1",
                            "name": name,
                            "kind": int(SymbolKind.Function),
                            "namePath": name,
                            "containerName": "",
                            "range": {
                                "start": {"line": start_line, "character": start_col},
                                "end": {"line": end_line, "character": end_col},
                            },
                            "selectionRange": {
                                "start": {"line": start_line, "character": sel_start_col},
                                "end": {"line": start_line, "character": sel_start_col + len(name)},
                            },
                        }
                    ],
                }
            ],
            "failedFiles": [],
            "skippedFiles": [],
        }

    def test_replace_body_preserves_intervening_version_zero_buffer_edit(self, tmp_path) -> None:
        import hashlib

        from solidlsp.ls_exceptions import StaleSymbolSourceError

        target_file = tmp_path / "demo.m"
        original_text = "function demo()\n    x = 1;\nend\n"
        original_bytes = original_text.encode("utf-8")
        target_file.write_bytes(original_bytes)
        disk_sha = hashlib.sha256(original_bytes).hexdigest()

        ls, fake_transport, retriever, editor = self._build_matlab_edit_harness(tmp_path)
        fake_transport.send_request.return_value = self._single_function_response(
            target_file,
            source_record={
                "uri": target_file.as_uri(),
                "lifecycleState": "closed",
                "rawByteSha256": disk_sha,
            },
        )

        unsaved_text = "% concurrent unsaved edit\n" + original_text
        orig_find_unique = retriever.find_unique

        with ls.open_file("demo.m", open_in_ls=False) as fb:
            assert fb.version == 0
            assert fb.contents == original_text

            def find_unique_then_edit_buffer(*args, **kwargs):
                sym = orig_find_unique(*args, **kwargs)
                assert sym.body == "function demo()\n    x = 1;\nend"
                fb.contents = unsaved_text
                return sym

            retriever.find_unique = find_unique_then_edit_buffer

            with pytest.raises(StaleSymbolSourceError):
                editor.replace_body("demo", "demo.m", "function demo()\n    x = 99;\nend")

            assert target_file.read_bytes() == original_bytes
            assert fb.version == 0
            assert fb.contents == unsaved_text

    def test_replace_body_accepts_unchanged_version_zero_buffer_control(self, tmp_path) -> None:
        import hashlib

        target_file = tmp_path / "demo.m"
        original_text = "function demo()\n    x = 1;\nend\n"
        original_bytes = original_text.encode("utf-8")
        target_file.write_bytes(original_bytes)
        disk_sha = hashlib.sha256(original_bytes).hexdigest()

        ls, fake_transport, _retriever, editor = self._build_matlab_edit_harness(tmp_path)
        fake_transport.send_request.return_value = self._single_function_response(
            target_file,
            source_record={
                "uri": target_file.as_uri(),
                "lifecycleState": "closed",
                "rawByteSha256": disk_sha,
            },
        )

        with ls.open_file("demo.m", open_in_ls=False) as fb:
            assert fb.version == 0
            assert fb.contents == original_text

            editor.replace_body("demo", "demo.m", "function demo()\n    x = 99;\nend")

            expected = "function demo()\n    x = 99;\nend\n"
            assert target_file.read_bytes() == expected.encode("utf-8")
            assert fb.contents == expected

    def test_replace_body_rejects_disk_drift_without_refreshing_unsaved_buffer(self, tmp_path) -> None:
        import hashlib

        from solidlsp.ls_exceptions import StaleSymbolSourceError

        target_file = tmp_path / "demo.m"
        original_text = "function demo()\n    x = 1;\nend\n"
        original_bytes = original_text.encode("utf-8")
        target_file.write_bytes(original_bytes)
        disk_sha = hashlib.sha256(original_bytes).hexdigest()

        ls, fake_transport, retriever, editor = self._build_matlab_edit_harness(tmp_path)
        fake_transport.send_request.return_value = self._single_function_response(
            target_file,
            source_record={
                "uri": target_file.as_uri(),
                "lifecycleState": "closed",
                "rawByteSha256": disk_sha,
            },
        )

        unsaved_text = "% unsaved local buffer text\n" + original_text
        external_disk_bytes = b"% external write with longer length\nfunction demo()\n    x = 555;\nend\n"
        assert len(external_disk_bytes) != len(original_bytes)

        orig_find_unique = retriever.find_unique
        captured_before = None

        with ls.open_file("demo.m", open_in_ls=False) as fb:
            assert fb.contents == original_text

            def find_unique_then_unsaved_and_disk_drift(*args, **kwargs):
                nonlocal captured_before
                sym = orig_find_unique(*args, **kwargs)
                assert sym.body == "function demo()\n    x = 1;\nend"
                fb.contents = unsaved_text
                captured_before = fb.capture_state()
                target_file.write_bytes(external_disk_bytes)
                return sym

            retriever.find_unique = find_unique_then_unsaved_and_disk_drift

            with pytest.raises(StaleSymbolSourceError):
                editor.replace_body("demo", "demo.m", "function demo()\n    x = 99;\nend")

            assert captured_before is not None
            captured_after = fb.capture_state()
            assert captured_after.contents == captured_before.contents == unsaved_text
            assert captured_after.version == captured_before.version == 0
            assert target_file.read_bytes() == external_disk_bytes

    def test_replace_body_preserves_utf8_bom_on_line_zero(self, tmp_path) -> None:
        import hashlib

        target_file = tmp_path / "demo.m"
        original_bytes = b"\xef\xbb\xbf" + b"function demo()\n    x = 1;\nend\n\n% trailing comment\n"
        target_file.write_bytes(original_bytes)
        disk_sha = hashlib.sha256(original_bytes).hexdigest()

        _ls, fake_transport, _retriever, editor = self._build_matlab_edit_harness(tmp_path)
        fake_transport.send_request.return_value = self._single_function_response(
            target_file,
            source_record={
                "uri": target_file.as_uri(),
                "lifecycleState": "closed",
                "rawByteSha256": disk_sha,
            },
        )

        editor.replace_body("demo", "demo.m", "function demo()\n    x = 99;\nend")

        expected_bytes = b"\xef\xbb\xbf" + b"function demo()\n    x = 99;\nend\n\n% trailing comment\n"
        assert target_file.read_bytes() == expected_bytes

    def test_insert_before_symbol_keeps_utf8_bom_before_inserted_text(self, tmp_path) -> None:
        import hashlib

        target_file = tmp_path / "demo.m"
        original_bytes = b"\xef\xbb\xbf" + b"function demo()\n    x = 1;\nend\n"
        target_file.write_bytes(original_bytes)
        disk_sha = hashlib.sha256(original_bytes).hexdigest()

        _ls, fake_transport, _retriever, editor = self._build_matlab_edit_harness(tmp_path)
        fake_transport.send_request.return_value = self._single_function_response(
            target_file,
            source_record={
                "uri": target_file.as_uri(),
                "lifecycleState": "closed",
                "rawByteSha256": disk_sha,
            },
        )

        editor.insert_before_symbol("demo", "demo.m", "% header comment")

        expected_bytes = b"\xef\xbb\xbf" + b"% header comment\n\nfunction demo()\n    x = 1;\nend\n"
        assert target_file.read_bytes() == expected_bytes

    def test_delete_symbol_preserves_utf8_bom_and_surrounding_code(self, tmp_path) -> None:
        import hashlib

        target_file = tmp_path / "demo.m"
        original_bytes = b"\xef\xbb\xbf" + b"function demo()\n    x = 1;\nend\n\nfunction keep()\n    y = 2;\nend\n"
        target_file.write_bytes(original_bytes)
        disk_sha = hashlib.sha256(original_bytes).hexdigest()

        _ls, fake_transport, _retriever, editor = self._build_matlab_edit_harness(tmp_path)
        fake_transport.send_request.return_value = self._single_function_response(
            target_file,
            source_record={
                "uri": target_file.as_uri(),
                "lifecycleState": "closed",
                "rawByteSha256": disk_sha,
            },
        )

        editor.delete_symbol("demo", "demo.m")

        expected_bytes = b"\xef\xbb\xbf" + b"function keep()\n    y = 2;\nend\n"
        assert target_file.read_bytes() == expected_bytes

    def test_replace_body_maps_utf16_columns_past_non_bmp_character(self, tmp_path) -> None:
        import hashlib

        target_file = tmp_path / "demo.m"
        # "function demo(), % \U0001f680 body end" is 29 code points and 30 UTF-16 code units.
        original_text = "function demo(), % \U0001f680 body end; % keep suffix\n"
        original_bytes = original_text.encode("utf-8")
        target_file.write_bytes(original_bytes)
        disk_sha = hashlib.sha256(original_bytes).hexdigest()

        _ls, fake_transport, _retriever, editor = self._build_matlab_edit_harness(tmp_path)
        fake_transport.send_request.return_value = self._single_function_response(
            target_file,
            start_line=0,
            start_col=0,
            end_line=0,
            end_col=30,
            source_record={
                "uri": target_file.as_uri(),
                "lifecycleState": "closed",
                "rawByteSha256": disk_sha,
            },
        )

        editor.replace_body("demo", "demo.m", "function demo(), % replaced end")

        expected_bytes = b"function demo(), % replaced end; % keep suffix\n"
        assert target_file.read_bytes() == expected_bytes

    def test_replace_body_handles_crlf_and_bare_cr_under_existing_write_policy(self, tmp_path) -> None:
        import hashlib

        # 1. BOM + CRLF under native line-ending policy preserves BOM and CRLF bytes
        crlf_file = tmp_path / "crlf_demo.m"
        crlf_bytes = b"\xef\xbb\xbf" + b"function demo()\r\n    x = 1;\r\nend\r\n% keep\r\n"
        crlf_file.write_bytes(crlf_bytes)
        crlf_sha = hashlib.sha256(crlf_bytes).hexdigest()

        _ls_crlf, transport_crlf, _ret_crlf, editor_crlf = self._build_matlab_edit_harness(tmp_path, line_ending_mode="native")
        transport_crlf.send_request.return_value = self._single_function_response(
            crlf_file,
            source_record={
                "uri": crlf_file.as_uri(),
                "lifecycleState": "closed",
                "rawByteSha256": crlf_sha,
            },
        )
        editor_crlf.replace_body("demo", "crlf_demo.m", "function demo()\n    x = 2;\nend")
        assert crlf_file.read_bytes() == b"\xef\xbb\xbf" + b"function demo()\r\n    x = 2;\r\nend\r\n% keep\r\n"

        # 2. Bare CR disk file under explicit LF and CRLF write policies
        cr_bytes = b"function demo()\r    x = 1;\rend\r% keep\r"
        cr_sha = hashlib.sha256(cr_bytes).hexdigest()
        for mode, expected_sep in (("lf", b"\n"), ("crlf", b"\r\n")):
            cr_file = tmp_path / f"cr_{mode}.m"
            cr_file.write_bytes(cr_bytes)
            _ls_cr, transport_cr, _ret_cr, editor_cr = self._build_matlab_edit_harness(tmp_path, line_ending_mode=mode)
            transport_cr.send_request.return_value = self._single_function_response(
                cr_file,
                source_record={
                    "uri": cr_file.as_uri(),
                    "lifecycleState": "closed",
                    "rawByteSha256": cr_sha,
                },
            )
            editor_cr.replace_body("demo", f"cr_{mode}.m", "function demo()\n    x = 2;\nend")
            expected = b"function demo()" + expected_sep + b"    x = 2;" + expected_sep + b"end" + expected_sep + b"% keep" + expected_sep
            assert cr_file.read_bytes() == expected

    def test_body_read_succeeds_then_disk_drift_rejects_edit(self, tmp_path) -> None:
        from solidlsp.ls_exceptions import StaleSymbolSourceError

        target_file = tmp_path / "demo.m"
        original_bytes = b"function demo()\n    x = 1;\nend\n"
        original_sha = "7972ec2a3b9e018414a8efbe97bf37611b9c27fc1f12a79d434203552c7cff63"
        target_file.write_bytes(original_bytes)

        _ls, fake_transport, retriever, editor = self._build_matlab_edit_harness(tmp_path)
        fake_transport.send_request.return_value = self._single_function_response(
            target_file,
            source_record={"uri": target_file.as_uri(), "lifecycleState": "closed", "rawByteSha256": original_sha},
        )

        # 1. Verified body read succeeds while disk matches
        hydrated = retriever.find_unique("demo", within_relative_path="demo.m", include_body=True)
        assert hydrated.body == "function demo()\n    x = 1;\nend"

        # 2. Disk drifts after hydration -> edit rejects without overwriting drifted disk
        drifted_bytes = b"function demo()\n    x = 404;\nend\n"
        orig_find_unique = retriever.find_unique

        def find_unique_then_mutate_disk(*args, **kwargs):
            sym = orig_find_unique(*args, **kwargs)
            target_file.write_bytes(drifted_bytes)
            return sym

        retriever.find_unique = find_unique_then_mutate_disk
        with pytest.raises(StaleSymbolSourceError, match="digest mismatch"):
            editor.replace_body("demo", "demo.m", "function demo()\n    x = 99;\nend")
        assert target_file.read_bytes() == drifted_bytes

    def test_open_source_lifecycle_version_digest_missing_and_close_reopen(self, tmp_path) -> None:
        import hashlib

        from solidlsp.ls_exceptions import StaleSymbolSourceError

        target_file = tmp_path / "liveBuf.m"
        disk_bytes = b"function liveBuf()\n    v = 0;\nend\n"
        target_file.write_bytes(disk_bytes)

        open_text = "\ufefffunction liveBuf()\r\n    v = 42;\r\nend\r\n"
        open_sha = "e99513a5e843df0a264765d34b3e463cb27c018d9c7dff0517440e5114e3516f"

        ls, fake_transport, retriever, editor = self._build_matlab_edit_harness(tmp_path, line_ending_mode="lf")

        def set_open_reply(ver: int, sha: str) -> None:
            fake_transport.send_request.return_value = self._single_function_response(
                target_file,
                name="liveBuf",
                source_record={
                    "uri": target_file.as_uri(),
                    "lifecycleState": "open",
                    "openVersion": ver,
                    "textUtf8Sha256": sha,
                },
            )

        # (a) Same version, different text -> rejects via digest without mutating buffer or disk
        set_open_reply(4, open_sha)
        orig_find_unique = retriever.find_unique
        with ls.open_file("liveBuf.m", open_in_ls=False) as fb:
            fb.version = 4
            fb.contents = open_text
            fb.ensure_open_in_ls()
            altered_same_ver = "\ufefffunction liveBuf()\r\n    v = 43;\r\nend\r\n"

            def hydrate_then_change_text(*args, **kwargs):
                sym = orig_find_unique(*args, **kwargs)
                assert sym.body == "function liveBuf()\n    v = 42;\nend"
                fb.contents = altered_same_ver
                return sym

            retriever.find_unique = hydrate_then_change_text
            with pytest.raises(StaleSymbolSourceError, match="digest mismatch"):
                editor.replace_body("liveBuf", "liveBuf.m", "function liveBuf()\n    v = 99;\nend")
            assert fb.capture_state().contents == altered_same_ver
            assert fb.capture_state().version == 4
            assert target_file.read_bytes() == disk_bytes

            # (b) Changed version, identical text -> rejects via version rule
            fb.contents = open_text

            def hydrate_then_bump_version(*args, **kwargs):
                sym = orig_find_unique(*args, **kwargs)
                fb.version = 5
                return sym

            retriever.find_unique = hydrate_then_bump_version
            with pytest.raises(StaleSymbolSourceError, match="version mismatch"):
                editor.replace_body("liveBuf", "liveBuf.m", "function liveBuf()\n    v = 99;\nend")
            assert fb.capture_state().contents == open_text
            assert fb.capture_state().version == 5
            assert target_file.read_bytes() == disk_bytes

        # (c) Open snapshot without a current open buffer -> rejects (even when openVersion == 0 and disk text matches)
        disk_text = "function liveBuf()\n    v = 0;\nend\n"
        disk_text_sha = hashlib.sha256(disk_text.encode("utf-8")).hexdigest()
        set_open_reply(0, disk_text_sha)
        retriever.find_unique = orig_find_unique
        with ls.open_file("liveBuf.m", open_in_ls=False) as fb_temp:
            fb_temp.contents = disk_text
            fb_temp.ensure_open_in_ls()
            sym_open_v0 = orig_find_unique("liveBuf", within_relative_path="liveBuf.m", include_body=True)
        # Buffer is now closed; editing the saved open symbol must reject rather than silently opening from disk
        retriever.find_unique = lambda *_a, **_kw: sym_open_v0
        with pytest.raises(StaleSymbolSourceError, match="no longer open"):
            editor.replace_body("liveBuf", "liveBuf.m", "function liveBuf()\n    v = 99;\nend")
        assert target_file.read_bytes() == disk_bytes

        # (d) Close/reopen with equal version and different text -> rejects via digest
        with ls.open_file("liveBuf.m", open_in_ls=False) as fb_reopen_diff:
            fb_reopen_diff.version = 0
            fb_reopen_diff.contents = "function liveBuf()\n    v = 123;\nend\n"
            with pytest.raises(StaleSymbolSourceError, match="digest mismatch"):
                editor.replace_body("liveBuf", "liveBuf.m", "function liveBuf()\n    v = 99;\nend")
            assert target_file.read_bytes() == disk_bytes

        # (e) Close/reopen with equal version and identical text -> permits content-based edit
        with ls.open_file("liveBuf.m", open_in_ls=False) as fb_reopen_same:
            fb_reopen_same.version = 0
            fb_reopen_same.contents = disk_text
            editor.replace_body("liveBuf", "liveBuf.m", "function liveBuf()\n    v = 99;\nend")
            assert target_file.read_bytes() == b"function liveBuf()\n    v = 99;\nend\n"

    def test_closed_source_rejects_incompatible_buffer_decoding_view_before_mutation(self, tmp_path) -> None:
        from solidlsp.ls_exceptions import StaleSymbolSourceError

        target_file = tmp_path / "demo.m"
        raw_bytes = "function demo()\n    % caf\u00e9\nend\n".encode()
        fixed_sha = "6d3905b602d1b1e1a1cf0f62ea248db51c4351119934866fcd3bfdb6af300a8f"
        target_file.write_bytes(raw_bytes)

        # Project/buffer configured with latin-1 decodes UTF-8 multibyte sequence differently from MATLAB UTF-8 view
        _ls, fake_transport, retriever, editor = self._build_matlab_edit_harness(tmp_path, encoding="latin-1")
        fake_transport.send_request.return_value = self._single_function_response(
            target_file,
            source_record={"uri": target_file.as_uri(), "lifecycleState": "closed", "rawByteSha256": fixed_sha},
        )

        # Verified closed body read uses strict UTF-8 bytes
        sym = retriever.find_unique("demo", within_relative_path="demo.m", include_body=True)
        assert sym.body == "function demo()\n    % caf\u00e9\nend"

        # Editing through a latin-1 buffer rejects before mutation because decoded analysis views disagree
        with pytest.raises(StaleSymbolSourceError, match="do not match the verified analyzed source view"):
            editor.replace_body("demo", "demo.m", "function demo()\n    x = 2;\nend")
        assert target_file.read_bytes() == raw_bytes

    def test_closed_source_rejects_invalid_utf8_bytes_during_materialization(self, tmp_path) -> None:
        from solidlsp.ls_exceptions import StaleSymbolSourceError

        target_file = tmp_path / "demo.m"
        invalid_bytes = b"function demo()\n    % \xff\xfe\nend\n"
        fixed_sha = "71c3040eea0db668680a0bd338d6ea83ba80b6e2939e03542c2dccd3bd608056"
        target_file.write_bytes(invalid_bytes)

        _ls, fake_transport, retriever, _editor = self._build_matlab_edit_harness(tmp_path)
        fake_transport.send_request.return_value = self._single_function_response(
            target_file,
            source_record={"uri": target_file.as_uri(), "lifecycleState": "closed", "rawByteSha256": fixed_sha},
        )

        with pytest.raises(StaleSymbolSourceError, match="invalid UTF-8"):
            retriever.find_unique("demo", within_relative_path="demo.m", include_body=True)

    def test_symbol_query_result_with_source_snapshot_survives_pickle_boundary(self, tmp_path) -> None:
        import pickle

        from solidlsp.symbol_source import DiskSourceEvidence, OpenSourceEvidence, SymbolSourceSnapshot, SymbolSourceVerifier

        closed_file = tmp_path / "demo.m"
        closed_bytes = b"function demo()\n    x = 1;\nend\n"
        closed_sha = "7972ec2a3b9e018414a8efbe97bf37611b9c27fc1f12a79d434203552c7cff63"
        closed_file.write_bytes(closed_bytes)

        ls, fake_transport, retriever, _editor = self._build_matlab_edit_harness(tmp_path)
        fake_transport.send_request.return_value = self._single_function_response(
            closed_file,
            source_record={"uri": closed_file.as_uri(), "lifecycleState": "closed", "rawByteSha256": closed_sha},
        )
        closed_qres = retriever.find_with_status("demo", within_relative_path="demo.m", include_body=True)
        restored_closed = pickle.loads(pickle.dumps(closed_qres))
        assert len(restored_closed.symbols) == 1
        restored_sym = restored_closed.symbols[0]
        assert isinstance(restored_sym.source_snapshot, SymbolSourceSnapshot)
        assert restored_sym.source_snapshot.evidence == DiskSourceEvidence(raw_byte_sha256=closed_sha)
        assert restored_sym.body == "function demo()\n    x = 1;\nend"
        verified_closed = SymbolSourceVerifier.read_verified_source(restored_sym.source_snapshot, None)
        assert verified_closed.analysis_text == "function demo()\n    x = 1;\nend\n"

        open_file = tmp_path / "liveBuf.m"
        open_file.write_bytes(b"function liveBuf()\n    v = 0;\nend\n")
        open_text = "\ufefffunction liveBuf()\r\n    v = 42;\r\nend\r\n"
        open_sha = "e99513a5e843df0a264765d34b3e463cb27c018d9c7dff0517440e5114e3516f"
        fake_transport.send_request.return_value = self._single_function_response(
            open_file,
            name="liveBuf",
            source_record={
                "uri": open_file.as_uri(),
                "lifecycleState": "open",
                "openVersion": 3,
                "textUtf8Sha256": open_sha,
            },
        )
        with ls.open_file("liveBuf.m", open_in_ls=False) as fb:
            fb.version = 3
            fb.contents = open_text
            fb.ensure_open_in_ls()
            open_qres = retriever.find_with_status("liveBuf", within_relative_path="liveBuf.m", include_body=True)
            restored_open = pickle.loads(pickle.dumps(open_qres))
            assert len(restored_open.symbols) == 1
            open_snap = restored_open.symbols[0].source_snapshot
            assert isinstance(open_snap, SymbolSourceSnapshot)
            assert open_snap.evidence == OpenSourceEvidence(open_version=3, text_utf8_sha256=open_sha)
            verified_open = SymbolSourceVerifier.read_verified_source(open_snap, fb)
            assert verified_open.analysis_text == "function liveBuf()\n    v = 42;\nend\n"

    @pytest.mark.parametrize("operation", ["insert_before", "insert_after", "delete"])
    def test_buffer_drift_rejected_across_all_local_symbol_edit_entry_points(self, tmp_path, operation: str) -> None:
        from solidlsp.ls_exceptions import StaleSymbolSourceError

        target_file = tmp_path / "demo.m"
        original_text = "function demo()\n    x = 1;\nend\n"
        original_bytes = original_text.encode("utf-8")
        disk_sha = "7972ec2a3b9e018414a8efbe97bf37611b9c27fc1f12a79d434203552c7cff63"
        target_file.write_bytes(original_bytes)

        ls, fake_transport, retriever, editor = self._build_matlab_edit_harness(tmp_path)
        fake_transport.send_request.return_value = self._single_function_response(
            target_file,
            source_record={"uri": target_file.as_uri(), "lifecycleState": "closed", "rawByteSha256": disk_sha},
        )

        unsaved_text = "% unsaved edit before " + operation + "\n" + original_text
        orig_find_unique = retriever.find_unique

        with ls.open_file("demo.m", open_in_ls=False) as fb:
            assert fb.contents == original_text

            def find_unique_then_drift(*args, **kwargs):
                sym = orig_find_unique(*args, **kwargs)
                fb.contents = unsaved_text
                return sym

            retriever.find_unique = find_unique_then_drift
            with pytest.raises(StaleSymbolSourceError):
                if operation == "insert_before":
                    editor.insert_before_symbol("demo", "demo.m", "% header")
                elif operation == "insert_after":
                    editor.insert_after_symbol("demo", "demo.m", "function extra()\nend")
                else:
                    editor.delete_symbol("demo", "demo.m")

            assert target_file.read_bytes() == original_bytes
            assert fb.capture_state().contents == unsaved_text
            assert fb.capture_state().version == 0

    def test_insert_after_symbol_appends_cleanly_at_eof_without_trailing_newline_and_preserves_bom(self, tmp_path) -> None:
        import hashlib

        target_file = tmp_path / "demo.m"
        original_bytes = b"\xef\xbb\xbf" + b"function demo()\n    x = 1;\nend"
        target_file.write_bytes(original_bytes)
        disk_sha = hashlib.sha256(original_bytes).hexdigest()

        _ls, fake_transport, _retriever, editor = self._build_matlab_edit_harness(tmp_path, line_ending_mode="lf")
        fake_transport.send_request.return_value = self._single_function_response(
            target_file,
            source_record={"uri": target_file.as_uri(), "lifecycleState": "closed", "rawByteSha256": disk_sha},
        )

        editor.insert_after_symbol("demo", "demo.m", "function second()\n    y = 2;\nend")

        expected_bytes = b"\xef\xbb\xbf" + b"function demo()\n    x = 1;\nend\n\nfunction second()\n    y = 2;\nend\n"
        assert target_file.read_bytes() == expected_bytes

    def test_authoritative_symbol_missing_source_snapshot_fails_closed(self, tmp_path) -> None:
        from solidlsp.ls import SymbolQueryResult
        from solidlsp.ls_exceptions import StaleSymbolSourceError

        target_file = tmp_path / "demo.m"
        original_bytes = b"function demo()\n    x = 1;\nend\n"
        target_file.write_bytes(original_bytes)

        ls, _fake_transport, retriever, editor = self._build_matlab_edit_harness(tmp_path)

        # 1. Materialization refuses a SymbolQueryResult whose matched root has no admitted file group
        incomplete_result = SymbolQueryResult(
            scope_kind="file",
            view="physical",
            depth=0,
            matched_root_ids=["s1"],
            files=(),
        )
        with pytest.raises(StaleSymbolSourceError, match="Missing admitted source snapshot"):
            ls.materialize_symbol_query_result(incomplete_result, include_body=False)

        # 2. Local edit against an authoritative server refuses a symbol lacking source_snapshot
        unverified_sym = LanguageServerSymbol(
            TestAuthoritativeSymbolQueryAndCompleteness._make_sym(
                "demo",
                SymbolKind.Function,
                "demo.m",
                line=0,
                end_line=2,
                name_path="demo",
            )
        )
        retriever.find_unique = lambda *_a, **_kw: unverified_sym
        with pytest.raises(StaleSymbolSourceError, match="Missing verified source snapshot"):
            editor.replace_body("demo", "demo.m", "function demo()\n    x = 99;\nend")
        assert target_file.read_bytes() == original_bytes


def test_field_usage_renderer_bounds_and_shares_repeated_snippets() -> None:
    import json
    from dataclasses import replace

    from serena.repl.api.lsp_api import LspFieldPathUsages, LspFieldPathUsagesRenderer
    from solidlsp.field_analysis import (
        FieldAnalysisCoverage,
        FieldCoverageCause,
        FieldPathUsagesResult,
        FieldSelection,
        FieldSiteContext,
        FieldUsageSite,
    )

    snippet = 'v = s.x; % "quoted" 😀 \\'
    context = FieldSiteContext(
        uri="file:///repo/run.m",
        relative_path="run.m",
        expression="s.x",
        enclosing_scope="run",
        syntax_kind="dotted_read",
        conditional=True,
        via_helper="excludedHelper",
    )
    result = FieldPathUsagesResult(
        coverage=FieldAnalysisCoverage(causes=(FieldCoverageCause(kind="workspace_discovery", affects=("reader",)),)),
        unresolved_candidate_count=0,
        unresolved_candidates_received=0,
        snippets_included=True,
        query=FieldSelection(
            uri="file:///repo/run.m",
            relative_path="run.m",
            range={"start": {"line": 0, "character": 6}, "end": {"line": 0, "character": 7}},
            root_variable="s",
            segments=("x",),
            enclosing_scope="run",
            origins=(),
        ),
        readers=[
            FieldUsageSite(
                context=context,
                range={"start": {"line": 0, "character": index * 10}, "end": {"line": 0, "character": index * 10 + 1}},
                match_role="exact",
                snippet=snippet,
            )
            for index in range(80)
        ],
    )
    agent = MagicMock()
    control = replace(result, snippets_included=False)

    def render(value: FieldPathUsagesResult, budget: int) -> str:
        return LspFieldPathUsages(value, LspFieldPathUsagesRenderer(agent, budget)).represent()

    full = render(control, 100_000)
    for budget in (8, 60, 600, 1_200, len(full), 10_000):
        assert render(result, budget) == render(control, budget)

    shared_answer = render(result, len(full) - 1)
    assert len(shared_answer) <= len(full) - 1
    assert shared_answer != render(control, len(full) - 1)
    shared_json = json.loads(shared_answer.split("\n", 1)[-1])
    assert len(shared_json["source_lines"]) == 1
    assert expand_field_usage_payload(shared_answer) == json.loads(full.split("\n", 1)[-1])

    unique_readers = [
        replace(
            site,
            range={
                "start": {"line": index, "character": 0},
                "end": {"line": index, "character": 1},
            },
        )
        for index, site in enumerate(result.readers)
    ]
    unique_result = replace(result, readers=unique_readers)
    unique_control = replace(unique_result, snippets_included=False)
    unique_full = render(unique_control, 100_000)
    assert render(unique_result, len(unique_full) - 1) == render(unique_control, len(unique_full) - 1)

    snippet_total = len(snippet) * len(result.readers)
    for budget in (snippet_total, snippet_total - 1):
        rendered = render(result, budget)
        assert len(rendered) <= budget
        assert rendered == render(control, budget)
        assert rendered.startswith("WARNING: Field-path results are partial")

    large_readers = [
        replace(
            result.readers[0],
            range={
                "start": {"line": 0, "character": index * 2},
                "end": {"line": 0, "character": index * 2 + 1},
            },
        )
        for index in range(500)
    ]
    large_result = replace(result, readers=large_readers)
    large_answer = render(large_result, 10_000)
    assert len(large_answer) <= 10_000
    assert large_answer.startswith("WARNING: Field-path results are partial")
    assert LspFieldPathUsagesRenderer.COUNTS_PREFIX in large_answer
    large_payload = expand_field_usage_payload(large_answer)
    assert large_payload["readers"]["count"] == 500
    assert large_payload["readers"]["per_file"] == {"run.m": 500}
    assert large_answer == render(replace(large_result, snippets_included=False), 10_000)


def test_field_usage_renderer_shares_repeated_contexts_without_losing_evidence() -> None:
    from dataclasses import replace

    from serena.repl.api.lsp_api import LspFieldPathUsages, LspFieldPathUsagesRenderer
    from solidlsp.field_analysis import FieldAnalysisCoverage, FieldPathUsagesResult, FieldSelection, FieldSiteContext, FieldUsageSite

    snippet = 'v = s.x; % "quoted" 😀 \\'
    context = FieldSiteContext(
        uri="file:///repo/run.m",
        relative_path="run.m",
        expression="s.x",
        enclosing_scope="run",
        syntax_kind="dotted_read",
        conditional=True,
        via_helper="excludedHelper",
    )
    query = FieldSelection(
        uri="file:///repo/run.m",
        relative_path="run.m",
        range={"start": {"line": 0, "character": 6}, "end": {"line": 0, "character": 7}},
        root_variable="s",
        segments=("x",),
        enclosing_scope="run",
        origins=(),
    )
    agent = MagicMock()

    def make_result(locations: list[tuple[int, int]], *, snippets: bool = True) -> FieldPathUsagesResult:
        return FieldPathUsagesResult(
            coverage=FieldAnalysisCoverage(),
            unresolved_candidate_count=0,
            unresolved_candidates_received=0,
            snippets_included=snippets,
            query=query,
            readers=[
                FieldUsageSite(
                    context=context,
                    range={"start": {"line": line, "character": character}, "end": {"line": line, "character": character + 1}},
                    match_role="exact",
                    snippet=snippet if snippets else None,
                )
                for line, character in locations
            ],
        )

    def render(result: FieldPathUsagesResult, budget: int) -> str:
        return LspFieldPathUsages(result, LspFieldPathUsagesRenderer(agent, budget)).represent()

    expand = expand_field_usage_payload

    patterns = {
        "same24": ([(0, index * 2) for index in range(24)], 3_500),
        "each24": ([(index, 6) for index in range(24)], 3_500),
        "mixed": ([(line, column * 2) for line in range(6) for column in range(4)], 3_500),
        "same50": ([(0, index * 2) for index in range(50)], 5_500),
    }
    for name, (locations, budget) in patterns.items():
        result = make_result(locations)
        full = expand(render(result, 100_000))
        detailed_answer = render(result, budget)
        assert len(detailed_answer) <= budget, name
        detailed = expand(detailed_answer)
        assert detailed == full, name
        assert len(detailed_answer) < len(render(result, 100_000)), name
        positions = [(site["line"], site["character"]) for site in detailed["readers"]["by_file"]["run.m"]]
        assert positions == locations, name
        assert all(site["snippet"] == snippet for site in detailed["readers"]["by_file"]["run.m"]), name

        assert render(result, len(detailed_answer)) == detailed_answer, name
        below = render(result, len(detailed_answer) - 1)
        assert len(below) < len(detailed_answer), name
        if below.startswith("{"):
            assert expand(below) == full, name
        else:
            assert below.startswith((LspFieldPathUsagesRenderer.COMPACT_PREFIX, LspFieldPathUsagesRenderer.COUNTS_PREFIX)), name

    small = make_result([(0, 6), (0, 12)])
    small_answer = render(small, 3_500)
    assert "site_contexts" not in small_answer and "source_lines" not in small_answer
    assert expand(small_answer) == expand(render(small, 100_000))
    # distinct lines and expressions prevent sharing so compact output is selected below full length
    distinct_small = replace(
        small,
        readers=[
            replace(
                site,
                context=replace(context, expression=f"s.x{index}"),
                range={"start": {"line": index, "character": 6}, "end": {"line": index, "character": 7}},
            )
            for index, site in enumerate(small.readers)
        ],
    )
    compact_budget = len(render(distinct_small, 100_000)) - 10
    compact_answer = render(distinct_small, compact_budget)
    assert len(compact_answer) <= compact_budget
    assert compact_answer.startswith(LspFieldPathUsagesRenderer.COMPACT_PREFIX)
    compact_payload = expand(compact_answer)
    assert [(site["line"], site["character"]) for site in compact_payload["readers"]["by_file"]["run.m"]] == [(0, 6), (1, 6)]
    assert all(
        site["match_role"] == "exact" and site["conditional"] is True and "expression" not in site and "snippet" not in site
        for site in compact_payload["readers"]["by_file"]["run.m"]
    )

    without_snippets = make_result(patterns["same24"][0], snippets=False)
    no_snippet_full = expand(render(without_snippets, 100_000))
    no_snippet_answer = render(without_snippets, len(render(without_snippets, 100_000)) - 1)
    assert "site_contexts" in no_snippet_answer
    assert expand(no_snippet_answer) == no_snippet_full
    assert all("snippet" not in site for site in expand(no_snippet_answer)["readers"]["by_file"]["run.m"])

    unique_contexts = replace(
        without_snippets,
        readers=[replace(site, context=replace(context, expression=f"s.x{index}")) for index, site in enumerate(without_snippets.readers)],
    )
    unique_answer = render(unique_contexts, 3_500)
    assert "site_contexts" not in unique_answer


def test_get_struct_shape_tool_renderer_api_and_jetbrains_exclusion(tmp_path: Path) -> None:
    import json
    from dataclasses import replace
    from unittest.mock import MagicMock, patch

    from serena.config.context_mode import SerenaAgentMode
    from serena.repl.api.lsp_api import LspApi, LspStructShape, LspStructShapeRenderer
    from serena.tools import GetStructShapeTool, ToolRegistry
    from serena.tools.tools_base import ToolMarkerOptional
    from solidlsp.field_analysis import (
        FieldAnalysisCoverage,
        FieldCoverageCause,
        FieldExclusionCount,
        FieldPathUnresolvedCandidate,
        FieldSelection,
        FieldSite,
        FieldSiteContext,
        StructShapeFieldNode,
        StructShapeResult,
    )
    from solidlsp.ls import SolidLanguageServer
    from solidlsp.navigation import BoundPositionTarget, NavigationPosition
    from solidlsp.symbol_source import SymbolSourceVerifier

    file = tmp_path / "run.m"
    text = "\n" * 10 + 'function demo(cfg)\n\n    "\U0001f600"; s = cfg.channel;\nend\n'
    file.write_bytes(text.replace("\n", "\r\n").encode("utf-8-sig"))
    source, _ = SymbolSourceVerifier.capture_current_source(
        uri=file.as_uri(), abs_path=str(file), relative_path=file.name, open_buffer=None
    )
    target = BoundPositionTarget(source=source, position=NavigationPosition(line=12, character=18))

    # 1. Default tool registration (non-optional) and JetBrains exclusion
    registry = ToolRegistry()
    assert registry.get_tool_class_by_name("get_struct_shape") is GetStructShapeTool
    assert not issubclass(GetStructShapeTool, ToolMarkerOptional)
    assert GetStructShapeTool not in registry.get_tool_classes_optional()
    assert GetStructShapeTool in registry.get_tool_classes_default_enabled()
    assert GetStructShapeTool.get_name_from_cls() == "get_struct_shape"
    schema = GetStructShapeTool.get_apply_fn_metadata_from_cls().arg_model.model_json_schema()
    assert "site_mode" in schema["required"]
    assert set(schema["properties"]["site_mode"]["enum"]) == {"counts", "sampled"}

    jb_mode = SerenaAgentMode.from_name_internal("jetbrains")
    assert "get_struct_shape" in jb_mode.excluded_tools

    # 2. Default SolidLanguageServer returns unsupported for non-MATLAB language servers
    class _DummyLS(SolidLanguageServer):
        def _create_base_initialize_params(self) -> dict:
            return {}

        def _start_server(self) -> None:
            pass

    dummy_ls = object.__new__(_DummyLS)
    assert dummy_ls.supports_struct_shape_for_server() is False
    default_res = dummy_ls.request_struct_shape_with_status(target, max_depth=3, site_mode="sampled")
    assert default_res.site_mode == "sampled"
    assert default_res.status == "unsupported"
    assert default_res.produced_status == "unsupported"
    assert default_res.consumed_status == "unsupported"
    assert default_res.max_depth == 3
    assert default_res.fields == {}

    # 3. Build a rich partial StructShapeResult for renderer tests
    r_q = {"start": {"line": 2, "character": 10}, "end": {"line": 2, "character": 13}}
    r_p = {"start": {"line": 5, "character": 4}, "end": {"line": 5, "character": 32}}
    r_r = {"start": {"line": 12, "character": 8}, "end": {"line": 12, "character": 30}}
    r_c = {"start": {"line": 11, "character": 7}, "end": {"line": 11, "character": 31}}

    writer = FieldSiteContext(
        uri="file:///repo/config.m",
        relative_path="config.m",
        expression="cfg.channel.cfoMax = 100",
        enclosing_scope="config",
        syntax_kind="dotted_write",
        conditional=False,
    )
    reader = FieldSiteContext(
        uri="file:///repo/run.m",
        relative_path="run.m",
        expression="cfg.channel.cfoMax",
        enclosing_scope="run",
        syntax_kind="helper_read",
        conditional=True,
        via_helper="getField",
    )
    check = FieldSiteContext(
        uri="file:///repo/run.m",
        relative_path="run.m",
        expression="isfield(cfg.channel, 'cfoMax')",
        enclosing_scope="run",
        syntax_kind="isfield_literal",
        conditional=False,
    )
    leaf_node = StructShapeFieldNode(
        name="cfoMax",
        path="channel.cfoMax",
        produced="always",
        consumed="optional",
        has_existence_check=True,
        status="complete",
        producer_count=2,
        reader_count=1,
        existence_check_count=1,
        producers=[
            FieldSite(context=writer, range=r_p),
            FieldSite(context=writer, range={"start": {"line": 7, "character": 4}, "end": {"line": 7, "character": 32}}),
        ],
        readers=[FieldSite(context=reader, range=r_r)],
        existence_checks=[FieldSite(context=check, range=r_c)],
    )
    container_node = StructShapeFieldNode(
        name="channel",
        path="channel",
        produced="always",
        consumed="required",
        has_existence_check=False,
        status="complete",
        producer_count=0,
        reader_count=0,
        existence_check_count=0,
        children={"cfoMax": leaf_node},
    )
    partial_res = StructShapeResult(
        site_mode="sampled",
        coverage=FieldAnalysisCoverage(causes=(FieldCoverageCause(kind="unresolved_candidates", affects=("consumed",)),)),
        unresolved_candidate_count=1,
        unresolved_candidates_received=1,
        query=FieldSelection(
            uri="file:///repo/config.m",
            relative_path="config.m",
            range=r_q,
            root_variable="cfg",
            segments=(),
            enclosing_scope="config",
            origins=("config:cfg",),
        ),
        max_depth=4,
        truncated_by_depth=False,
        field_count=2,
        fields={"channel": container_node},
        unresolved_candidates=[
            FieldPathUnresolvedCandidate(
                uri="file:///repo/inspect.m",
                relative_path="inspect.m",
                range=r_r,
                expression="cfg.channel.(k)",
                category="reader",
                kind="dynamic_field_access",
                reason="Dynamic key",
            )
        ],
    )

    mock_agent = MagicMock()
    mock_agent.serena_config.default_max_tool_answer_chars = 100_000

    # Complete status emits no WARNING
    complete_res = StructShapeResult(
        site_mode="sampled",
        coverage=FieldAnalysisCoverage(),
        unresolved_candidate_count=0,
        unresolved_candidates_received=0,
        query=partial_res.query,
        max_depth=4,
        truncated_by_depth=False,
        field_count=2,
        fields={"channel": container_node},
    )
    complete_rendered = LspStructShape(complete_res, LspStructShapeRenderer(mock_agent, -1)).represent()
    assert not complete_rendered.startswith("WARNING:")
    complete_data = json.loads(complete_rendered)
    assert complete_data["status"] == "complete"
    assert complete_data["query"]["segments"] == []
    assert complete_data["query"]["character"] == 10
    assert complete_data["truncated_by_field_limit"] is False
    assert complete_data["unresolved_candidate_count"] == 0

    # show representative sites for partial sampled results
    full_rendered = LspStructShape(partial_res, LspStructShapeRenderer(mock_agent, -1)).represent()
    warning = full_rendered.split("\n", 1)[0]
    assert warning.startswith("WARNING: Struct-shape results are partial")
    assert "produced=complete" in warning and "consumed=partial" in warning
    full_parsed = json.loads(full_rendered.split("\n", 1)[1])
    assert full_parsed["query"]["character"] == 10
    assert full_parsed["unresolved_candidates"][0]["character"] == 8
    leaf_json = full_parsed["fields"]["channel"]["children"]["cfoMax"]
    assert leaf_json["producers"] == [{"context_id": 0, "line": 5, "character": 4}, {"context_id": 0, "line": 7, "character": 4}]
    assert leaf_json["readers"] == [{"context_id": 1, "line": 12, "character": 8}]
    assert leaf_json["existence_checks"] == [{"context_id": 2, "line": 11, "character": 7}]

    # same-line reads sharing one context keep distinct UTF-16 start columns (including after an astral character)
    astral_line = '    "\U0001f600"; v = cfg.channel.cfoMax + cfg.channel.cfoMax;'
    col1 = len(astral_line[: astral_line.index("cfoMax")].encode("utf-16-le")) // 2
    col2 = len(astral_line[: astral_line.rindex("cfoMax")].encode("utf-16-le")) // 2
    same_line_leaf = replace(
        leaf_node,
        reader_count=2,
        readers=[
            FieldSite(context=reader, range={"start": {"line": 12, "character": col1}, "end": {"line": 12, "character": col1 + 6}}),
            FieldSite(context=reader, range={"start": {"line": 12, "character": col2}, "end": {"line": 12, "character": col2 + 6}}),
        ],
    )
    same_line_shape = replace(partial_res, fields={"channel": replace(container_node, children={"cfoMax": same_line_leaf})})
    with patch("pathlib.Path.read_bytes", side_effect=AssertionError("Renderer must not read source files")):
        same_line_rendered = LspStructShape(same_line_shape, LspStructShapeRenderer(mock_agent, -1)).represent()
    same_line_shape_data = json.loads(same_line_rendered.split("\n", 1)[1])
    assert same_line_shape_data["fields"]["channel"]["children"]["cfoMax"]["readers"] == [
        {"context_id": 1, "line": 12, "character": col1},
        {"context_id": 1, "line": 12, "character": col2},
    ]
    producer_context, reader_context, check_context = full_parsed["site_contexts"]
    assert producer_context == {
        "relative_path": "config.m",
        "expression": "cfg.channel.cfoMax = 100",
        "enclosing_scope": "config",
        "syntax_kind": "dotted_write",
        "conditional": False,
    }
    assert reader_context["relative_path"] == "run.m"
    assert reader_context["via_helper"] == "getField"
    assert reader_context["conditional"] is True
    assert check_context["syntax_kind"] == "isfield_literal"

    # counts retain totals and coverage without a sample
    counts_leaf = replace(leaf_node, producers=[], readers=[], existence_checks=[])
    counts_res = replace(
        partial_res,
        site_mode="counts",
        fields={"channel": replace(container_node, children={"cfoMax": counts_leaf})},
    )
    no_sites_rendered = LspStructShape(counts_res, LspStructShapeRenderer(mock_agent, -1)).represent()
    assert no_sites_rendered.startswith(warning + "\n")
    no_sites_parsed = json.loads(no_sites_rendered.split("\n", 1)[1])
    assert no_sites_parsed["query"]["character"] == 10
    assert no_sites_parsed["unresolved_candidates"][0]["character"] == 8
    leaf_no_sites = no_sites_parsed["fields"]["channel"]["children"]["cfoMax"]
    assert "producers" not in leaf_no_sites
    assert "readers" not in leaf_no_sites
    assert "existence_checks" not in leaf_no_sites
    assert (leaf_no_sites["producer_count"], leaf_no_sites["reader_count"], leaf_no_sites["existence_check_count"]) == (2, 1, 1)
    assert "site_contexts" not in no_sites_parsed
    assert len(no_sites_rendered) < len(full_rendered)

    # 4. Progressive tier truncation & budget-aware WARNING reservation (NEVER exceeds max_answer_chars)
    tier2_budget = len(no_sites_rendered) + 60
    assert tier2_budget < len(full_rendered)
    rendered_t2 = LspStructShape(partial_res, LspStructShapeRenderer(mock_agent, tier2_budget)).represent()
    assert rendered_t2.startswith("WARNING:")
    assert LspStructShapeRenderer.COMPACT_PREFIX in rendered_t2
    assert len(rendered_t2) <= tier2_budget

    # Flat path map tier
    flat_budget = len(no_sites_rendered) - 10
    rendered_t3 = LspStructShape(partial_res, LspStructShapeRenderer(mock_agent, flat_budget)).represent()
    assert rendered_t3.startswith("WARNING:")
    assert LspStructShapeRenderer.FLAT_PREFIX in rendered_t3
    assert "channel.cfoMax" in rendered_t3
    flat_parsed = json.loads(rendered_t3.split(LspStructShapeRenderer.FLAT_PREFIX, 1)[1])
    for data in (full_parsed, no_sites_parsed, flat_parsed):
        assert data["coverage_causes"] == [{"kind": "unresolved_candidates", "affects": ["consumed"]}]
        assert data["unresolved_candidate_count"] == 1
        assert data["truncated_by_field_limit"] is False
    assert len(rendered_t3) <= flat_budget

    # the same map fits with a shorter warning
    map_budget = len(rendered_t3) - 1
    short_map = LspStructShape(partial_res, LspStructShapeRenderer(mock_agent, map_budget)).represent()
    assert len(short_map) <= map_budget and short_map.startswith("WARNING:")
    assert json.loads(short_map.split("\n")[-1]) == flat_parsed

    # Tight / tiny budgets must ALWAYS preserve WARNING: AND satisfy len(rendered) <= budget
    for small_budget in (600, 260, 180, 120, 80, 60, 40, 20, 8, len(full_rendered) - 1, len(full_rendered)):
        rendered_small = LspStructShape(
            partial_res,
            LspStructShapeRenderer(mock_agent, small_budget),
        ).represent()
        assert rendered_small.startswith("WARNING:"), f"budget={small_budget}: {rendered_small!r}"
        assert len(rendered_small) <= small_budget, f"budget={small_budget}, len={len(rendered_small)}: {rendered_small!r}"
    assert (
        LspStructShape(
            partial_res,
            LspStructShapeRenderer(mock_agent, 8),
        ).represent()
        == "WARNING:"
    )

    # L1: budgets <= 0 (other than -1 default) and 1..7 for warning-bearing results raise ValueError
    for invalid_budget in (-2, 0, 1, 7):
        with pytest.raises(ValueError, match="max_answer_chars"):
            LspStructShape(
                partial_res,
                LspStructShapeRenderer(mock_agent, invalid_budget),
            ).represent()

    # retain coverage when the target and the full status description cannot both fit
    assert complete_res.query is not None
    trunc_complete = replace(
        complete_res,
        query=replace(complete_res.query, root_variable="flightControllerAccelerationAndThrottleCalibrationConfig"),
        max_depth=1,
        truncated_by_depth=True,
        field_count=1,
        fields={"channel": replace(container_node, children={}, truncated_by_depth=True)},
    )
    for budget in (80, 150, 160, 200):
        summary = LspStructShape(trunc_complete, LspStructShapeRenderer(mock_agent, budget)).represent()
        assert len(summary) <= budget
        assert "complete" in summary and "fields=1" in summary
        assert "truncated_by_depth=true" in summary and "unresolved=0" in summary

    # R1: tight budgets preserve exact warning/status/summary outputs across nested, filtered, and truncated shapes
    nested_fields: dict[str, StructShapeFieldNode] = {}
    for idx in range(40):
        leaf = StructShapeFieldNode(
            name=f"leaf{idx}",
            path=f"g{idx}.leaf{idx}",
            produced="always",
            consumed="never",
            has_existence_check=False,
            status="complete",
            producer_count=1,
            reader_count=0,
            existence_check_count=0,
        )
        nested_fields[f"g{idx}"] = StructShapeFieldNode(
            name=f"g{idx}",
            path=f"g{idx}",
            produced="always",
            consumed="never",
            has_existence_check=False,
            status="complete",
            producer_count=1,
            reader_count=0,
            existence_check_count=0,
            children={f"leaf{idx}": leaf},
        )
    for mode in ("counts", "sampled"):
        nested_shape = StructShapeResult(
            site_mode=mode,
            coverage=FieldAnalysisCoverage(
                causes=(FieldCoverageCause(kind="unresolved_candidates", affects=("consumed",)),),
                filtered=(FieldExclusionCount(dimension="consumed", count=2),),
            ),
            unresolved_candidate_count=1,
            unresolved_candidates_received=1,
            workspace_scope="closed_world_indexed_workspace",
            query=partial_res.query,
            max_depth=2,
            truncated_by_depth=True,
            field_count=80,
            fields=nested_fields,
        )
        tight = LspStructShape(nested_shape, LspStructShapeRenderer(mock_agent, 120)).represent()
        assert tight.startswith("WARNING:")
        assert len(tight) <= 120
        assert "fields=80" in tight and "unresolved=1" in tight and "filtered_sites=2" in tight and "truncated_by_depth=true" in tight

        # find the exact flat-body threshold via public rendering only
        full_output = LspStructShape(nested_shape, LspStructShapeRenderer(mock_agent, -1)).represent()
        header_line, body_json = full_output.split("\n", 1)
        body_data = json.loads(body_json)
        flat_fields: dict[str, str] = {}
        for group_name, group_node in nested_fields.items():
            flat_fields[group_name] = "p=always,c=never"
            for child_node in group_node.children.values():
                flat_fields[child_node.path] = "p=always,c=never"
        expected_flat_payload = {
            "status": body_data["status"],
            "coverage_causes": body_data["coverage_causes"],
            "unresolved_candidate_count": body_data["unresolved_candidate_count"],
            "unresolved_candidates_omitted": body_data["unresolved_candidates_omitted"],
            "unresolved_candidates_filtered": body_data["unresolved_candidates_filtered"],
            "unresolved_candidates_retained": body_data["unresolved_candidates_retained"],
            "filtered_occurrence_count": body_data["filtered_occurrence_count"],
            "field_count": body_data["field_count"],
            "truncated_by_depth": body_data["truncated_by_depth"],
            "truncated_by_field_limit": body_data["truncated_by_field_limit"],
            "target": "cfg",
            "produced_status": body_data["produced_status"],
            "consumed_status": body_data["consumed_status"],
            "fields": flat_fields,
        }
        expected_flat_output = (
            f"{header_line}\n{LspStructShapeRenderer.FLAT_PREFIX}{json.dumps(expected_flat_payload, separators=(',', ':'))}"
        )
        flat_len = len(expected_flat_output)
        assert LspStructShape(nested_shape, LspStructShapeRenderer(mock_agent, flat_len)).represent() == expected_flat_output
        below_flat = LspStructShape(nested_shape, LspStructShapeRenderer(mock_agent, flat_len - 1)).represent()
        assert below_flat.startswith("WARNING:")
        assert len(below_flat) <= flat_len - 1
        assert json.loads(below_flat.split("\n")[-1]) == expected_flat_payload
        assert LspStructShape(nested_shape, LspStructShapeRenderer(mock_agent, 8)).represent() == "WARNING:"

    # empty synthetic path does not overestimate the flat-map lower bound
    empty_path_shape = StructShapeResult(
        site_mode="counts",
        coverage=FieldAnalysisCoverage(),
        unresolved_candidate_count=0,
        unresolved_candidates_received=0,
        workspace_scope="closed_world_indexed_workspace",
        query=partial_res.query,
        max_depth=1,
        truncated_by_depth=False,
        field_count=1,
        fields={
            "": StructShapeFieldNode(
                name="",
                path="",
                produced="never",
                consumed="never",
                has_existence_check=False,
                status="complete",
                producer_count=0,
                reader_count=0,
                existence_check_count=0,
            )
        },
    )
    empty_path_full = LspStructShape(empty_path_shape, LspStructShapeRenderer(mock_agent, -1)).represent()
    empty_path_bound = len(LspStructShapeRenderer.FLAT_PREFIX) + len('"":"p=never,c=never"')
    empty_path_summary = LspStructShape(empty_path_shape, LspStructShapeRenderer(mock_agent, empty_path_bound)).represent()
    assert len(empty_path_summary) <= empty_path_bound and "complete" in empty_path_summary and "fields=1" in empty_path_summary
    assert len(empty_path_full) > empty_path_bound

    # depth truncation must not hide whether a helper read was resolved
    limited = replace(
        partial_res,
        max_depth=1,
        truncated_by_depth=True,
        field_count=1,
        fields=trunc_complete.fields,
    )
    summary = LspStructShape(limited, LspStructShapeRenderer(mock_agent, 60)).represent()
    assert len(summary) <= 60 and "fields=1" in summary and "unresolved=1" in summary

    # M9: rendered dropped_locations omits raw outside/symlinked filesystem paths
    dropped_res = StructShapeResult(
        site_mode="sampled",
        coverage=FieldAnalysisCoverage(filtered=(FieldExclusionCount(dimension="produced", count=1),)),
        unresolved_candidate_count=0,
        unresolved_candidates_received=0,
        workspace_scope="closed_world_indexed_workspace",
        query=partial_res.query,
        max_depth=4,
        truncated_by_depth=False,
        field_count=0,
        fields={},
        dropped_locations=[DroppedReferenceLocation(uri="file:///secret/outside.m", path="/secret/outside.m", reason="outside_repository")],
    )
    dropped_rendered = LspStructShape(
        dropped_res,
        LspStructShapeRenderer(mock_agent, -1),
    ).represent()
    assert "/secret/outside.m" not in dropped_rendered
    dropped_json = json.loads(dropped_rendered.split("\n", 1)[1])
    assert dropped_json["site_contexts"] == []
    assert dropped_json["dropped_locations_count"] == 1
    assert dropped_json["dropped_locations"] == [{"reason": "outside_repository"}]
    assert dropped_json["unresolved_candidates_filtered"] == 0
    assert dropped_json["filtered_occurrence_count"] == 1

    # preserve the total before sampling and distinguish filtered examples from dropped field sites
    sampled = replace(
        partial_res,
        unresolved_candidate_count=41,
        unresolved_candidates_received=40,
        unresolved_candidates=[],
        dropped_locations=dropped_res.dropped_locations * 40,
    )
    for budget in (150, 200, 100_000):
        answer = LspStructShape(sampled, LspStructShapeRenderer(mock_agent, budget)).represent()
        assert len(answer) <= budget
        assert "unresolved=41" in answer and "omitted=1" in answer and "filtered=40" in answer
    sampled_json = json.loads(answer.split("\n", 1)[1])
    assert sampled_json["unresolved_candidate_count"] == 41
    assert sampled_json["unresolved_candidates_omitted"] == 1
    assert sampled_json["unresolved_candidates_filtered"] == 40

    # 5. LspApi.get_struct_shape: UTF-16 emoji offset + containing_symbol_name_path + strict max_depth validation
    mock_project = MagicMock()
    mock_agent.get_active_project_or_raise.return_value = mock_project
    mock_agent.get_language_backend.return_value.is_lsp.return_value = True

    retriever = MagicMock()
    retriever.get_language_server.return_value.find_open_buffer_for_path.return_value = None
    fake_symbol = retriever.find_unique.return_value
    fake_symbol.get_body_start_position_or_raise.return_value = MagicMock(line=10, col=0)
    fake_symbol.get_body_end_position_or_raise.return_value = MagicMock(line=14, col=0)
    fake_symbol.source_snapshot = source

    api = LspApi(mock_agent)
    bad_depths: tuple[Any, ...] = (1.5, True, False, 0, -1, 9, "4")
    for bad_depth in bad_depths:
        with pytest.raises(ValueError, match="max_depth"):
            api.get_struct_shape(relative_path="run.m", regex=r"(cfg)", max_depth=bad_depth, site_mode="counts")

    bad_modes: tuple[Any, ...] = (True, False, None, "all")
    for mode in bad_modes:
        with pytest.raises(ValueError, match="site_mode"):
            api.get_struct_shape(relative_path="run.m", regex=r"(cfg)", site_mode=mode)

    # a small display budget keeps the requested data available to Python
    with patch.object(api, "_create_symbol_retriever", return_value=retriever):
        for expected in (counts_res, partial_res):
            retriever.get_struct_shape.reset_mock()
            retriever.get_struct_shape.return_value = expected
            shape_obj = api.get_struct_shape(
                relative_path="run.m",
                regex=r"s = cfg\.(channel);",
                containing_symbol_name_path="demo",
                max_depth=3,
                site_mode=expected.site_mode,
                max_answer_chars=80,
            )
            answer = shape_obj.represent()
            assert answer.startswith("WARNING:") and len(answer) <= 80
            assert shape_obj.result.site_mode == expected.site_mode
            result_leaf = shape_obj.result.fields["channel"].children["cfoMax"]
            assert result_leaf.producer_count == 2
            if expected.site_mode == "sampled":
                assert [site.range["start"]["line"] for site in result_leaf.producers] == [5, 7]
            else:
                assert result_leaf.producers == result_leaf.readers == result_leaf.existence_checks == []
            retriever.get_struct_shape.assert_called_once_with(target, max_depth=3, site_mode=expected.site_mode)
        field_limit = FieldCoverageCause(kind="field_limit", affects=("produced", "consumed"))
        for limited in (trunc_complete, replace(complete_res, coverage=FieldAnalysisCoverage(causes=(field_limit,))), partial_res):
            retriever.get_struct_shape.return_value = limited
            with pytest.raises(ValueError, match="get_struct_shape (was truncated|coverage is partial)"):
                api.get_struct_shape(
                    relative_path="run.m",
                    regex=r"s = cfg\.(channel);",
                    site_mode=limited.site_mode,
                    containing_symbol_name_path="demo",
                    require_complete=True,
                )
        retriever.get_struct_shape.return_value = complete_res
        assert (
            api.get_struct_shape(
                relative_path="run.m",
                regex=r"s = cfg\.(channel);",
                site_mode=complete_res.site_mode,
                containing_symbol_name_path="demo",
                require_complete=True,
                max_answer_chars=80,
            ).result
            is complete_res
        )
    mock_project.validate_relative_path.assert_called_with("run.m", require_not_ignored=True)


@pytest.mark.parametrize(
    ("prefix", "body", "suffix", "line", "column"),
    [
        ('"\U0001f600"; cfg.value; ', "cfg.value", "; cfg.value", 1, 21),
        ("cfg.value; ", 'x = 0;\n"\U0001f600"; cfg.value', "; cfg.value", 2, 10),
        ("", "cfg.value;\n", "cfg.value;", 1, 4),
    ],
)
def test_field_regex_uses_exact_symbol_range(tmp_path: Path, prefix: str, body: str, suffix: str, line: int, column: int) -> None:
    """Exclude adjacent fields and map a scoped match to its absolute UTF-16 position."""
    from unittest.mock import patch

    from serena.repl.api.lsp_api import LspApi
    from solidlsp.field_analysis import FieldPathUsagesResult
    from solidlsp.navigation import BoundPositionTarget, NavigationPosition
    from solidlsp.symbol_source import SymbolSourceVerifier

    path = tmp_path / "run.m"
    path.write_bytes(("% header\n" + prefix + body + suffix).replace("\n", "\r\n").encode("utf-8-sig"))
    source, _ = SymbolSourceVerifier.capture_current_source(
        uri=path.as_uri(), abs_path=str(path), relative_path=path.name, open_buffer=None
    )
    start: ls_types.Position = {"line": 1, "character": len(prefix.encode("utf-16-le")) // 2}
    last_line = (prefix + body).split("\n")[-1]
    end: ls_types.Position = {"line": 1 + body.count("\n"), "character": len(last_line.encode("utf-16-le")) // 2}
    retriever = MagicMock()
    ls = retriever.get_language_server.return_value
    ls.find_open_buffer_for_path.return_value = None
    retriever.find_unique.return_value = LanguageServerSymbol(
        ls_types.UnifiedSymbolInformation(
            name="run",
            kind=SymbolKind.Function,
            children=[],
            location={"uri": source.uri, "range": {"start": start, "end": end}},
            source_snapshot=source,
        )
    )
    retriever.find_field_path_usages.return_value = FieldPathUsagesResult.unsupported("Workspace indexing disabled.")
    api = LspApi(MagicMock())
    with patch.object(api, "_create_symbol_retriever", return_value=retriever):
        api.find_field_path_usages(path.name, r"cfg\.(value)", containing_symbol_name_path="run")
    retriever.find_field_path_usages.assert_called_once_with(
        BoundPositionTarget(source=source, position=NavigationPosition(line=line, character=column)), include_snippets=False
    )


def test_field_regex_checks_workspace_before_using_scope(tmp_path: Path) -> None:
    """Reject an excluded source or a mismatched file before reading the symbol body."""
    from unittest.mock import patch

    from serena.repl.api.lsp_api import LspApi
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
    from solidlsp.language_servers.matlab_navigation import MatlabAuthoritativeNavigation
    from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
    from solidlsp.symbol_source import DiskSourceEvidence, SymbolSourceSnapshot

    src = tmp_path / "src"
    src.mkdir()
    api = LspApi(MagicMock())
    retriever = MagicMock()
    ls = retriever.get_language_server.return_value
    ls.config = LanguageServerConfig(ls_id=LanguageServerId.MATLAB, workspace_folders=["src"])
    ls.repository_root_path = str(tmp_path)
    ls._abs_workspace_folders_all = [str(src.resolve())]
    ls._is_path_within_folder = MatlabLanguageServer._is_path_within_folder
    ls._norm_platform_path = MatlabLanguageServer._norm_platform_path
    ls.find_open_buffer_for_path.return_value = None
    ls.is_ignored_path.return_value = False
    ls.get_authoritative_navigation.return_value = MatlabAuthoritativeNavigation(ls)
    other = src / "other.m"
    retriever.find_unique.return_value.source_snapshot = SymbolSourceSnapshot(
        uri=other.as_uri(),
        absolute_path=str(other),
        relative_path="src/other.m",
        evidence=DiskSourceEvidence(raw_byte_sha256="0" * 64),
    )
    with patch.object(api, "_create_symbol_retriever", return_value=retriever):
        with pytest.raises(ValueError, match="configured workspaces"):
            api.find_field_path_usages("main.m", r"cfg\.(value)", containing_symbol_name_path="run")
        with pytest.raises(ValueError, match="does not match"):
            api.find_field_path_usages("src/main.m", r"cfg\.(value)", containing_symbol_name_path="run")


@pytest.mark.parametrize("method", ["find_field_path_usages", "get_struct_shape"])
def test_field_queries_reject_replaced_scope(tmp_path: Path, method: str) -> None:
    """A containing symbol cannot supply bounds for a different source revision."""
    from unittest.mock import patch

    from serena.repl.api.lsp_api import LspApi
    from solidlsp.ls_exceptions import StaleSymbolSourceError
    from solidlsp.symbol_source import SymbolSourceVerifier

    path = tmp_path / "run.m"
    path.write_bytes(b"function run()\ncfg.value = 1;\nend\n")
    source, _ = SymbolSourceVerifier.capture_current_source(
        uri=path.as_uri(), abs_path=str(path), relative_path=path.name, open_buffer=None
    )
    retriever = MagicMock()
    retriever.find_unique.return_value.source_snapshot = source

    api = LspApi(MagicMock())
    path.write_bytes(b"function run()\ncfg.value = 2;\nend\n")
    retriever.get_language_server.return_value.find_open_buffer_for_path.return_value = None
    with patch.object(api, "_create_symbol_retriever", return_value=retriever), pytest.raises(StaleSymbolSourceError):
        options = {"site_mode": "counts"} if method == "get_struct_shape" else {}
        getattr(api, method)(path.name, r"cfg\.(value)", containing_symbol_name_path="run", **options)


def _untrusted_struct_api(root: Path):
    """Create a real project, MATLAB navigation and struct decoder with a simulated transport."""
    from serena.config.serena_config import ProjectConfig, SerenaConfig
    from serena.repl.api.lsp_api import LspApi
    from solidlsp.ls_config import LanguageServerId

    project = Project(
        project_root=str(root),
        project_config=ProjectConfig(
            project_name="structs",
            language_servers=[LanguageServerId.MATLAB],
            ignored_paths=["ignored/"],
            ignore_all_files_in_gitignore=False,
        ),
        serena_config=SerenaConfig(trusted_project_path_patterns=[]).with_headless_mode_overrides(),
    )
    ls, transport, _, _ = TestMatlabSourceRevisionEdits._build_matlab_edit_harness(root)
    manager = MagicMock()
    manager.get_language_server.return_value = ls
    project.language_server_manager = manager
    agent = MagicMock()
    agent.get_active_project_or_raise.return_value = project
    return LspApi(agent), transport


def test_struct_shape_in_dot_prefixed_directory(tmp_path: Path) -> None:
    """A directory named ..data is an ordinary source directory in an untrusted project."""
    import hashlib

    path = tmp_path / "..data" / "run.m"
    path.parent.mkdir()
    source = b"function s = run()\ns = struct();\nend\n"
    path.write_bytes(source)
    api, transport = _untrusted_struct_api(tmp_path)
    transport.send_request.return_value = {
        "outcome": "analyzed",
        "workspaceScope": "closed_world_indexed_workspace",
        "sources": [{"uri": path.as_uri(), "lifecycleState": "closed", "rawByteSha256": hashlib.sha256(source).hexdigest()}],
        "query": {
            "sourceId": 0,
            "range": {"start": {"line": 1, "character": 0}, "end": {"line": 1, "character": 1}},
            "rootVariable": "s",
            "segments": [],
            "enclosingScope": "run",
            "origins": [],
        },
        "maxDepth": 4,
        "truncatedByDepth": False,
        "unresolvedCandidateCount": 0,
        "coverageCauses": [],
        "fields": {},
        "unresolvedCandidates": [],
        "failedFiles": [],
        "skippedFiles": [],
    }
    result = api.get_struct_shape("..data/run.m", r"(s) = struct", site_mode="counts").result
    assert result.status == "complete"
    assert result.query is not None and Path(result.query.relative_path) == Path("..data/run.m")
    transport.send_request.assert_called_once()


def test_struct_shape_rejects_disallowed_paths_before_read(tmp_path: Path) -> None:
    """Check real path admission before reading a source or asking for a symbol."""
    from unittest.mock import patch

    root = tmp_path / "repo"
    (root / "ignored").mkdir(parents=True)
    (root / "sub").mkdir()
    source = b"function s = run()\ns = struct();\nend\n"
    for directory in (tmp_path, root, root / "ignored"):
        (directory / "run.m").write_bytes(source)
    api, transport = _untrusted_struct_api(root)
    with patch("builtins.open", side_effect=AssertionError("Read a rejected source")):
        for path in ("../run.m", "sub/../run.m", str(root / "run.m")):
            with pytest.raises(ValueError):
                api.get_struct_shape(path, r"(s) = struct", site_mode="counts")
        with pytest.raises(ValueError, match="ignored"):
            api.get_struct_shape("ignored/run.m", r"(s) = struct", site_mode="counts")
    transport.send_request.assert_not_called()


@pytest.mark.parametrize("scope", [None, "ok"])
def test_lsp_api_get_struct_shape_rejects_untrusted_symlink_before_read(tmp_path: Path, scope: str | None) -> None:
    """Reject an untrusted link before reading the source or selecting a scope."""
    import os
    import subprocess
    import sys
    from unittest.mock import patch

    repo_root = tmp_path / "repo"
    real_dir = repo_root / "real_dir"
    real_dir.mkdir(parents=True)
    (real_dir / "ok.m").write_text("function s = ok()\ns = struct('a', 1);\nend\n", encoding="utf-8")

    link_dir = repo_root / "linked_dir"
    created_link = False
    try:
        if sys.platform == "win32":
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link_dir), str(real_dir)],
                capture_output=True,
                text=True,
                check=False,
            )
            created_link = proc.returncode == 0 and link_dir.exists()
        else:
            os.symlink(str(real_dir), str(link_dir), target_is_directory=True)
            created_link = link_dir.exists()
    except OSError:
        created_link = False

    if not created_link:
        pytest.skip("Unable to create directory symlink or junction on this host")

    api, transport = _untrusted_struct_api(repo_root)
    with (
        patch("builtins.open", side_effect=AssertionError("Read a linked source")),
        pytest.raises(ValueError, match="symlink/junction"),
    ):
        api.get_struct_shape("linked_dir/ok.m", r"(s) = struct", containing_symbol_name_path=scope, site_mode="counts")
    transport.send_request.assert_not_called()


def test_find_referencing_symbols_with_status_preserves_uncertainty_when_kind_filter_empties_references() -> None:
    from solidlsp.ls import ReferenceInSymbol as LSPReferenceInSymbol
    from solidlsp.navigation import NavigationPosition, NavigationRange, NavigationUnresolvedCandidate

    project = MagicMock()
    ls_manager = MagicMock()
    lang_server = MagicMock()
    ls_manager.get_language_server.return_value = lang_server
    project.get_language_server_manager_or_raise.return_value = ls_manager
    retriever = LanguageServerSymbolRetriever(project)

    rng: ls_types.Range = {"start": {"line": 4, "character": 8}, "end": {"line": 4, "character": 16}}
    fn_symbol: ls_types.UnifiedSymbolInformation = {
        "name": "callerFn",
        "kind": SymbolKind.Function,
        "range": rng,
        "selectionRange": rng,
        "location": {
            "uri": "file:///repo/caller.m",
            "range": rng,
            "absolutePath": "/repo/caller.m",
            "relativePath": "caller.m",
        },
        "children": [],
    }
    cand = NavigationUnresolvedCandidate(
        uri="file:///repo/condCaller.m",
        relative_path="condCaller.m",
        range=NavigationRange(start=NavigationPosition(line=4, character=8), end=NavigationPosition(line=4, character=16)),
        expression="sharedFn",
        cause_code="conditional_import",
        reason="Unresolved conditional import",
    )
    coverage = ReferenceCoverage(
        reason="1 candidate reference unresolved",
        failed_files=("broken.m",),
        skipped_files=("huge.m",),
        unresolved_candidates=(cand,),
        dropped_locations=(DroppedReferenceLocation(uri="", reason="ignored_path"),),
    )
    lang_server.request_referencing_symbols_with_status.return_value = ReferencingSymbolsResult(
        references=[LSPReferenceInSymbol(symbol=fn_symbol, line=4, character=8)],
        coverage=coverage,
    )

    target_loc = LanguageServerSymbolLocation("src/sharedFn.m", 0, 9)

    filtered_include = retriever.find_referencing_symbols_with_status_by_location(target_loc, include_kinds=[SymbolKind.Class])
    assert filtered_include.references == []
    assert filtered_include.coverage is coverage

    filtered_exclude = retriever.find_referencing_symbols_with_status_by_location(target_loc, exclude_kinds=[SymbolKind.Function])
    assert filtered_exclude.references == []
    assert filtered_exclude.coverage is coverage

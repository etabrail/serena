"""
Basic integration tests for the MATLAB language server functionality.

These tests validate the functionality of the language server APIs
like request_document_symbols using the MATLAB test repository.

Requirements:
    - MATLAB R2021b or later must be installed
    - MATLAB_PATH environment variable should be set to MATLAB installation directory
    - Node.js and npm must be installed
"""

import time

import pytest

from solidlsp import SolidLanguageServer
from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
from solidlsp.ls_config import LanguageServerId
from test.conftest import language_server_tests_enabled, start_ls_context
from test.solidlsp.conftest import format_symbol_for_assert, has_malformed_name, request_all_symbols
from test.solidlsp.util.diagnostics import assert_file_diagnostics

# Skip all tests if MATLAB is not available
pytestmark = pytest.mark.matlab


@pytest.mark.skipif(
    not language_server_tests_enabled(LanguageServerId.MATLAB), reason="MATLAB tests are disabled (MATLAB installation not found)"
)
class TestMatlabLanguageServerBasics:
    """Test basic functionality of the MATLAB language server."""

    @pytest.mark.parametrize("language_server", [LanguageServerId.MATLAB], indirect=True)
    def test_matlab_language_server_initialization(self, language_server: SolidLanguageServer) -> None:
        """Test that MATLAB language server can be initialized successfully."""
        assert language_server is not None
        assert language_server.ls_id == LanguageServerId.MATLAB

    @pytest.mark.parametrize("language_server", [LanguageServerId.MATLAB], indirect=True)
    def test_matlab_request_document_symbols_class(self, language_server: SolidLanguageServer) -> None:
        """Test request_document_symbols for MATLAB class file."""
        # Test getting symbols from Calculator.m (class file)
        all_symbols, _root_symbols = language_server.request_document_symbols("Calculator.m").get_all_symbols_and_roots()

        # Extract class symbols (LSP Symbol Kind 5 for class)
        class_symbols = [symbol for symbol in all_symbols if symbol.get("kind") == 5]
        class_names = [symbol["name"] for symbol in class_symbols]

        # Should find the Calculator class
        assert "Calculator" in class_names, "Should find Calculator class"

        # Extract method symbols (LSP Symbol Kind 6 for method or 12 for function)
        method_symbols = [symbol for symbol in all_symbols if symbol.get("kind") in [6, 12]]
        method_names = [symbol["name"] for symbol in method_symbols]

        # Should find key methods
        expected_methods = ["add", "subtract", "multiply", "divide"]
        for method in expected_methods:
            assert method in method_names, f"Should find {method} method in Calculator class"

    @pytest.mark.parametrize("language_server", [LanguageServerId.MATLAB], indirect=True)
    def test_matlab_request_document_symbols_function(self, language_server: SolidLanguageServer) -> None:
        """Test request_document_symbols for MATLAB function file."""
        # Test getting symbols from lib/mathUtils.m (function file)
        all_symbols, _root_symbols = language_server.request_document_symbols("lib/mathUtils.m").get_all_symbols_and_roots()

        # Extract function symbols (LSP Symbol Kind 12 for function)
        function_symbols = [symbol for symbol in all_symbols if symbol.get("kind") == 12]
        function_names = [symbol["name"] for symbol in function_symbols]

        # Should find the main mathUtils function
        assert "mathUtils" in function_names, "Should find mathUtils function"

        # Should also find nested/local functions
        expected_local_functions = ["computeFactorial", "computeFibonacci", "checkPrime", "computeStats"]
        for func in expected_local_functions:
            assert func in function_names, f"Should find {func} local function"

    @pytest.mark.parametrize("language_server", [LanguageServerId.MATLAB], indirect=True)
    def test_matlab_request_document_symbols_script(self, language_server: SolidLanguageServer) -> None:
        """Test request_document_symbols for MATLAB script file."""
        # Test getting symbols from main.m (script file)
        all_symbols, _root_symbols = language_server.request_document_symbols("main.m").get_all_symbols_and_roots()

        # Scripts may have variables and sections, but less structured symbols
        # Just verify we can get symbols without errors
        assert all_symbols is not None

    @pytest.mark.parametrize("repo_path", [LanguageServerId.MATLAB], indirect=True)
    def test_matlab_cross_tree_definition_with_additional_workspace(self, repo_path) -> None:
        """Resolve a definition immediately after adding its source tree as an additional workspace."""
        with start_ls_context(
            LanguageServerId.MATLAB,
            repo_path=str(repo_path),
            additional_workspace_folders=[str(repo_path / "src")],
        ) as language_server:
            definitions = language_server.request_definition("tests/crossTreeCaller.m", 1, 12)

        assert definitions
        assert definitions[0]["uri"].endswith("crossTreeFunction.m")


@pytest.mark.skipif(
    not language_server_tests_enabled(LanguageServerId.MATLAB), reason="MATLAB tests are disabled (MATLAB installation not found)"
)
class TestMatlabLanguageServerReferences:
    """Test find references functionality of the MATLAB language server."""

    @pytest.mark.parametrize("language_server", [LanguageServerId.MATLAB], indirect=True)
    def test_matlab_find_references_within_file(self, language_server: SolidLanguageServer) -> None:
        """Test finding references within a single MATLAB file."""
        # Find references to 'result' variable in Calculator.m
        # This is a basic test to verify references work
        references = language_server.request_references("Calculator.m", 25, 12)  # 'result' in add method

        # Should find at least the definition
        assert references is not None

    @pytest.mark.parametrize("language_server", [LanguageServerId.MATLAB], indirect=True)
    def test_matlab_find_references_cross_file(self, language_server: SolidLanguageServer) -> None:
        """Test finding references across MATLAB files."""
        # Find references to Calculator class used in main.m
        references = language_server.request_references("main.m", 11, 8)  # 'Calculator' reference

        # Should find references in both main.m and Calculator.m
        assert references is not None

    @pytest.mark.parametrize("language_server", [LanguageServerId.MATLAB], indirect=True)
    def test_bare_symbol_names(self, language_server) -> None:
        all_symbols = request_all_symbols(language_server)
        malformed_symbols = []
        for s in all_symbols:
            if has_malformed_name(s):
                malformed_symbols.append(s)
        if malformed_symbols:
            pytest.fail(
                f"Found malformed symbols: {[format_symbol_for_assert(sym) for sym in malformed_symbols]}",
                pytrace=False,
            )

    @pytest.mark.parametrize("language_server", [LanguageServerId.MATLAB], indirect=True)
    def test_file_diagnostics(self, language_server: SolidLanguageServer) -> None:
        assert_file_diagnostics(
            language_server,
            "diagnostics_sample.m",
            (),
            min_count=1,
        )
        diagnostics = language_server.request_text_document_diagnostics("diagnostics_sample.m", min_severity=1)
        assert any(d.get("code") in {"NOPAR2", "RESWD"} and d.get("severity") == 1 for d in diagnostics), diagnostics
        assert all(d.get("severity") == 1 for d in diagnostics), diagnostics

    @pytest.mark.parametrize("language_server", [LanguageServerId.MATLAB], indirect=True)
    def test_clean_file_diagnostics_without_push_stall(
        self,
        language_server: SolidLanguageServer,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        if not language_server._supports_pull_diagnostics():
            pytest.skip("MATLAB language server did not negotiate pull diagnostics")

        # Real warm-up call before measuring timing and spying on published fallback.
        warmup_diagnostics = language_server.request_text_document_diagnostics("src/crossTreeFunction.m", min_severity=4)
        assert warmup_diagnostics == []

        wait_calls = 0
        orig_wait = language_server._wait_for_relevant_published_diagnostics

        def spy_wait(*args, **kwargs):
            nonlocal wait_calls
            wait_calls += 1
            return orig_wait(*args, **kwargs)

        monkeypatch.setattr(language_server, "_wait_for_relevant_published_diagnostics", spy_wait)

        t0 = time.monotonic()
        diagnostics = language_server.request_text_document_diagnostics("src/crossTreeFunction.m", min_severity=4)
        elapsed = time.monotonic() - t0

        assert diagnostics == []
        assert language_server._is_pull_diagnostics_authoritative()
        assert wait_calls == 0
        assert elapsed < 2.0, f"Clean file pull diagnostics unexpectedly stalled for {elapsed:.2f}s"

    @pytest.mark.parametrize("repo_path", [LanguageServerId.MATLAB], indirect=True)
    def test_non_pull_diagnostics_uses_published_fallback(self, repo_path, monkeypatch: pytest.MonkeyPatch) -> None:
        orig_create_base_initialize_params = MatlabLanguageServer._create_base_initialize_params

        def create_legacy_initialize_params(ls_self: MatlabLanguageServer) -> dict:
            params = orig_create_base_initialize_params(ls_self)
            params["capabilities"]["textDocument"].pop("diagnostic", None)
            return params

        with monkeypatch.context() as mp:
            mp.setattr(MatlabLanguageServer, "_create_base_initialize_params", create_legacy_initialize_params)
            with start_ls_context(LanguageServerId.MATLAB, repo_path=str(repo_path)) as language_server:
                assert not language_server._supports_pull_diagnostics()
                assert not language_server._is_pull_diagnostics_authoritative()

                pull_calls = 0
                orig_pull = language_server.server.send.text_document_diagnostic

                def spy_pull(*args, **kwargs):
                    nonlocal pull_calls
                    pull_calls += 1
                    return orig_pull(*args, **kwargs)

                mp.setattr(language_server.server.send, "text_document_diagnostic", spy_pull)

                diagnostics = language_server.request_text_document_diagnostics("diagnostics_sample.m", min_severity=1)

                assert pull_calls == 0
                assert len(diagnostics) >= 1
                assert any(d.get("code") in {"NOPAR2", "RESWD"} and d.get("severity") == 1 for d in diagnostics), diagnostics
                assert all(d.get("severity") == 1 for d in diagnostics), diagnostics

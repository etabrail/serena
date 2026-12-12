"""
Basic integration tests for the MATLAB language server functionality.

These tests validate the functionality of the language server APIs
like request_document_symbols using the MATLAB test repository.

Requirements:
    - MATLAB R2021b or later must be installed
    - MATLAB_PATH environment variable should be set to MATLAB installation directory
    - Node.js and npm must be installed
"""

import os
import shutil
import time
from pathlib import Path

import pytest

from serena.project import Project
from serena.symbol import LanguageServerSymbolLocation, LanguageServerSymbolRetriever
from solidlsp import SolidLanguageServer
from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
from solidlsp.ls_config import LanguageServerId
from solidlsp.lsp_protocol_handler.lsp_types import SymbolKind
from test.conftest import create_default_serena_config, language_server_tests_enabled, start_ls_context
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


REFS_TEST_REPO = Path(__file__).parent.parent.parent / "resources" / "repos" / "matlab" / "refs_test_repo"


def _location_tuples(locations: list[dict]) -> set[tuple[str, int, int, int, int]]:
    return {
        (
            str(loc["relativePath"]).replace("\\", "/"),
            loc["range"]["start"]["line"],
            loc["range"]["start"]["character"],
            loc["range"]["end"]["line"],
            loc["range"]["end"]["character"],
        )
        for loc in locations
    }


def _create_matlab_refs_project(repo_root: Path) -> Project:
    serena_dir = repo_root / ".serena"
    serena_dir.mkdir(exist_ok=True)
    (serena_dir / "project.yml").write_text(
        "project_name: matlab-refs-test\n"
        "language_servers:\n"
        "  - matlab\n"
        "ls_workspace_folders:\n"
        '  - "."\n'
        "ls_additional_workspace_folders:\n"
        '  - "src"\n',
        encoding="utf-8",
    )
    config = create_default_serena_config()
    config.trusted_project_path_patterns = [str(repo_root)]
    project = Project.load(str(repo_root), serena_config=config)
    project.create_language_server_manager()
    return project


@pytest.mark.skipif(
    not language_server_tests_enabled(LanguageServerId.MATLAB), reason="MATLAB tests are disabled (MATLAB installation not found)"
)
class TestMatlabCrossFileReferencesAndDiagnostics:
    """Isolated clean live MATLAB R2026b acceptance tests for cross-file references and symbol diagnostics."""

    def test_cross_file_references_diagnostics_and_live_sync(self, tmp_path: Path) -> None:
        repo_root = tmp_path / "refs_repo"
        shutil.copytree(REFS_TEST_REPO, repo_root)

        project = _create_matlab_refs_project(repo_root)
        try:
            ls = project.get_language_server_manager_or_raise().get_language_server("Calculator.m")
            assert isinstance(ls, MatlabLanguageServer)
            if os.environ.get("MATLAB_EXTENSION_PATH"):
                assert ls._supports_cross_file_references(), (
                    "Configured MATLAB_EXTENSION_PATH must negotiate experimental.matlabCrossFileReferences v1"
                )
            elif not ls._supports_cross_file_references():
                pytest.skip("Default upstream MATLAB language server does not advertise experimental.matlabCrossFileReferences v1")

            assert ls._is_index_workspace_enabled() is True
            assert ls.supports_reference_diagnostics() is True
            retriever = LanguageServerSymbolRetriever(project)

            # 1. Cross-tree function (includeDeclaration=False excludes src/crossTreeFunction.m:0:18-35)
            fn_res = ls.request_references_with_status("src/crossTreeFunction.m", 0, 18)
            assert fn_res.status == "complete", fn_res
            assert fn_res.symbol_scope == "workspace"
            assert _location_tuples(fn_res.locations) == {
                ("tests/crossTreeCaller.m", 1, 9, 1, 26),
                ("plainScriptCaller.m", 0, 12, 0, 29),
            }

            # 2. Class/constructor references (Calculator.m <-> main.m + Calculator.m static self-call)
            class_res = ls.request_references_with_status("Calculator.m", 0, 9)
            assert class_res.status == "complete", class_res
            assert class_res.symbol_scope == "workspace"
            assert _location_tuples(class_res.locations) == {
                ("Calculator.m", 16, 21, 16, 31),
                ("main.m", 1, 7, 1, 17),
                ("main.m", 6, 15, 6, 25),
                ("main.m", 7, 16, 7, 26),
            }

            # 3. Static method references (self-call, external call, @Calculator.power handle)
            static_res = ls.request_references_with_status("Calculator.m", 28, 26)
            assert static_res.status == "complete", static_res
            assert static_res.symbol_scope == "workspace"
            assert _location_tuples(static_res.locations) == {
                ("Calculator.m", 16, 32, 16, 37),
                ("main.m", 6, 26, 6, 31),
                ("main.m", 7, 27, 7, 32),
            }

            # 4. Class-private method references (complete, class-scoped)
            private_res = ls.request_references_with_status("Calculator.m", 22, 17)
            assert private_res.status == "complete", private_res
            assert private_res.symbol_scope == "class"
            assert _location_tuples(private_res.locations) == {
                ("Calculator.m", 12, 16, 12, 27),
                ("Calculator.m", 17, 16, 17, 27),
            }

            # 5. Unsupported untyped instance method (Calculator.add -> unsupported, rejected by check_symbol_references)
            add_res = ls.request_references_with_status("Calculator.m", 10, 26)
            assert add_res.status == "unsupported", add_res
            with pytest.raises(ValueError, match="unsupported"):
                retriever.get_symbol_diagnostics_by_location(
                    LanguageServerSymbolLocation("Calculator.m", 10, 26),
                    check_symbol_references=True,
                )

            # 6. Script (SymbolKind.File) & %% section (SymbolKind.Module) caller diagnostics are included
            fn_diags = retriever.get_symbol_diagnostics_by_location(
                LanguageServerSymbolLocation("src/crossTreeFunction.m", 0, 18),
                check_symbol_references=True,
                min_severity=4,
            )
            script_diag_entries = [(sym, diags) for sym, diags in fn_diags.items() if sym.relative_path == "plainScriptCaller.m"]
            assert len(script_diag_entries) == 1, fn_diags
            assert script_diag_entries[0][0].symbol_kind == SymbolKind.File
            assert any(d.get("code") == "NBRAK2" for d in script_diag_entries[0][1]), script_diag_entries

            static_diags = retriever.get_symbol_diagnostics_by_location(
                LanguageServerSymbolLocation("Calculator.m", 28, 26),
                check_symbol_references=True,
                min_severity=4,
            )
            section_diag_entries = [(sym, diags) for sym, diags in static_diags.items() if sym.relative_path == "main.m"]
            assert len(section_diag_entries) == 1, static_diags
            assert section_diag_entries[0][0].symbol_kind == SymbolKind.Module
            assert any(d.get("code") == "NBRAK2" for d in section_diag_entries[0][1]), section_diag_entries

            # 7. Immediate query-after-mutation via poll_and_notify (no sleeps!)
            project.ls_sync_file_system_changes()
            dynamic_caller = repo_root / "tests" / "newDynamicCaller.m"
            dynamic_caller.write_text(
                "function out = newDynamicCaller(v)\nout = crossTreeFunction(v);\nend\n",
                encoding="utf-8",
            )
            assert project.ls_sync_file_system_changes() >= 1
            after_create = ls.request_references_with_status("src/crossTreeFunction.m", 0, 18)
            assert after_create.status == "complete", after_create
            assert ("tests/newDynamicCaller.m", 1, 6, 1, 23) in _location_tuples(after_create.locations)

            # Reverted-mtime edit on disk (no sleeps!)
            prev_stat = dynamic_caller.stat()
            dynamic_caller.write_text(
                "function out = newDynamicCaller(v)\nout = crossTreeFunction(v) + crossTreeFunction(v + 1);\nend\n",
                encoding="utf-8",
            )
            os.utime(dynamic_caller, ns=(prev_stat.st_atime_ns, prev_stat.st_mtime_ns - 60_000_000_000))
            assert project.ls_sync_file_system_changes() >= 1
            after_edit = ls.request_references_with_status("src/crossTreeFunction.m", 0, 18)
            assert after_edit.status == "complete", after_edit
            assert {
                ("tests/newDynamicCaller.m", 1, 6, 1, 23),
                ("tests/newDynamicCaller.m", 1, 29, 1, 46),
            }.issubset(_location_tuples(after_edit.locations))

            # 7b. Reverted-mtime edit on disk while the caller buffer remains OPEN in the LS (no sleeps!)
            with ls.open_file("tests/newDynamicCaller.m"):
                open_stat = dynamic_caller.stat()
                dynamic_caller.write_text(
                    "function out = newDynamicCaller(v)\n"
                    "out = crossTreeFunction(v) + crossTreeFunction(v + 1) + crossTreeFunction(v + 2);\n"
                    "end\n",
                    encoding="utf-8",
                )
                os.utime(dynamic_caller, ns=(open_stat.st_atime_ns, open_stat.st_mtime_ns - 120_000_000_000))
                assert project.ls_sync_file_system_changes() >= 1
                after_open_edit = ls.request_references_with_status("src/crossTreeFunction.m", 0, 18)
                assert after_open_edit.status == "complete", after_open_edit
                assert {
                    ("tests/newDynamicCaller.m", 1, 6, 1, 23),
                    ("tests/newDynamicCaller.m", 1, 29, 1, 46),
                    ("tests/newDynamicCaller.m", 1, 56, 1, 73),
                }.issubset(_location_tuples(after_open_edit.locations))

            # 8. Partial-index case: adding a syntax-broken .m file downgrades status to partial & blocks diagnostics
            broken_file = repo_root / "broken_sibling.m"
            broken_file.write_text("function bad(\n", encoding="utf-8")
            assert project.ls_sync_file_system_changes() >= 1
            partial_res = ls.request_references_with_status("src/crossTreeFunction.m", 0, 18)
            assert partial_res.status == "partial", partial_res
            assert any(uri.endswith("broken_sibling.m") for uri in partial_res.failed_files), partial_res.failed_files
            with pytest.raises(ValueError, match="partial"):
                retriever.get_symbol_diagnostics_by_location(
                    LanguageServerSymbolLocation("src/crossTreeFunction.m", 0, 18),
                    check_symbol_references=True,
                )
        finally:
            project.get_language_server_manager_or_raise().stop_all()

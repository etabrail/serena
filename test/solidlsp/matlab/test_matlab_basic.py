"""
Basic integration tests for the MATLAB language server functionality.

These tests validate the functionality of the language server APIs
like request_document_symbols using the MATLAB test repository.

Requirements:
    - MATLAB R2026a or later must be installed
    - MATLAB_PATH environment variable should be set to MATLAB installation directory
    - SERENA_TEST_MATLAB_SERVER_SCRIPT must point to the built maintained server script (out/index.js)
    - Node.js must be installed
"""

import os
import re
import shutil
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import Any
from unittest.mock import MagicMock

import pytest

from serena.project import Project
from serena.symbol import LanguageServerSymbolLocation, LanguageServerSymbolRetriever
from solidlsp import SolidLanguageServer
from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
from solidlsp.ls_config import LanguageServerId
from solidlsp.lsp_protocol_handler.lsp_types import FileChangeType, SymbolKind
from solidlsp.mutations import MutationPlan, SealedPlan, StalePlan
from solidlsp.navigation import BoundPositionTarget, NavigationPosition
from test.conftest import create_default_serena_config, language_server_tests_enabled, start_ls_context
from test.solidlsp.conftest import format_symbol_for_assert, has_malformed_name, request_all_symbols
from test.solidlsp.util.diagnostics import assert_file_diagnostics

# Skip all tests if MATLAB or SERENA_TEST_MATLAB_SERVER_SCRIPT is not configured
pytestmark = pytest.mark.matlab

_MATLAB_SKIP_REASON = "MATLAB tests are disabled (MATLAB installation or SERENA_TEST_MATLAB_SERVER_SCRIPT not configured)"


def _matlab_test_ls_settings(**overrides: Any) -> dict[LanguageServerId, dict[str, Any]]:
    server_script = os.environ.get("SERENA_TEST_MATLAB_SERVER_SCRIPT")
    assert server_script is not None and server_script.strip(), (
        "SERENA_TEST_MATLAB_SERVER_SCRIPT must be set to run live MATLAB integration tests"
    )
    settings: dict[str, Any] = {"server_script": server_script}
    settings.update(overrides)
    return {LanguageServerId.MATLAB: settings}


@pytest.mark.skipif(not language_server_tests_enabled(LanguageServerId.MATLAB), reason=_MATLAB_SKIP_REASON)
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


@pytest.mark.skipif(not language_server_tests_enabled(LanguageServerId.MATLAB), reason=_MATLAB_SKIP_REASON)
class TestMatlabLanguageServerReferences:
    """Test find references functionality of the MATLAB language server."""

    def test_matlab_nested_capture(self, tmp_path: Path) -> None:
        """Resolve retained expressions across introduction and removal of a parent binding."""
        path = "trial.m"
        template = "function y = trial(x)\n    y = inner(1);\n    function z = inner(v)\n        z = {};\n    end\nend\n"
        (tmp_path / path).write_text(template.format("gain(v)"), encoding="utf-8")
        (tmp_path / "gain.m").write_text("function z = gain(x)\n    z = 2*x;\nend\n", encoding="utf-8")

        # specify additional read positions relative to the first assignment
        cases = {
            "gain(v)": [],
            "gain(v).field": [],
            "gain.v": [],
            "gain(v); z = gain(v)": [(0, 25)],
            "gain(v) % gain": [],
            "gain([1 v])": [],
            "gain(1:2)": [],
            "gain(v)\n        z = z + gain(1)": [(1, 16)],
        }
        with start_ls_context(LanguageServerId.MATLAB, repo_path=str(tmp_path)) as ls, ls.open_file(path):
            for expression, extra in cases.items():
                # follow the same token to the function, the captured variable and the function again
                call = template.format(expression)
                index = call.replace("    y = inner", "    gain = x;\n    y = inner")
                reads_by_version = []
                for text, row, target, line, column in (
                    (call, 3, "gain.m", 0, 13),
                    (index, 4, path, 1, 4),
                    (call, 3, "gain.m", 0, 13),
                ):
                    ls.set_file_buffer_contents(path, text)
                    declaration = ls.request_definition(path, row, 12)
                    assert [loc["relativePath"] for loc in declaration] == [target], expression
                    assert declaration[0]["range"]["start"] == {"line": line, "character": column}

                    # collect exact reference locations from each resolved declaration
                    refs = ls.request_references_with_status(target, line, column)
                    assert refs.coverage.status == "complete"
                    reads_by_version.append(
                        [(r["relativePath"], r["range"]["start"]["line"], r["range"]["start"]["character"]) for r in refs.locations]
                    )

                # check both sets of direct reads and restoration of the original workspace result
                before, captured, restored = reads_by_version
                assert captured == [(path, 4, 12), *((path, 4 + offset, col) for offset, col in extra)], expression
                assert restored == before, expression
                if expression != "gain.v":
                    assert before == [(path, 3, 12), *((path, 3 + offset, col) for offset, col in extra)], expression

    def test_matlab_first_lookups(self, tmp_path: Path) -> None:
        """Follow both calls when an unsaved rename changes the second column."""
        caller = "trial.m"
        names = ("scaleIt", "adjustSignal", "step9")
        for name in names:
            (tmp_path / f"{name}.m").write_text(f"function z = {name}(x)\n    z = 2*x;\nend\n", encoding="utf-8")
        source = "function y = trial(x)\n    y = inner(x);\n    function z = inner(v)\n        z = scaleIt(v) + scaleIt(1);\n    end\nend\n"
        (tmp_path / caller).write_text(source, encoding="utf-8")

        with start_ls_context(LanguageServerId.MATLAB, repo_path=str(tmp_path)) as ls, ls.open_file(caller):
            # resolve a sibling before a new local function shadows another file
            assert ls.request_definition(caller, 3, 12)[0]["relativePath"] == "scaleIt.m"
            shadow = source.replace("scaleIt", "step9") + "function z = step9(x)\n    z = x;\nend\n"
            ls.set_file_buffer_contents(caller, shadow)
            definition = ls.request_definition(caller, 3, 12)
            assert [(loc["relativePath"], loc["range"]["start"]) for loc in definition] == [(caller, {"line": 6, "character": 13})]

            # remove the shadow and follow both external calls through each rename
            for name in (names[2], *names):
                text = source.replace("scaleIt", name)
                ls.set_file_buffer_contents(caller, text)
                line = text.splitlines()[3]
                starts = [line.index(name), line.rindex(name)]
                refs = ls.request_references_with_status(caller, 3, starts[0])
                assert refs.coverage.status == "complete"
                assert refs.coverage.symbol_scope == "workspace"
                assert [(loc["relativePath"], loc["range"]) for loc in refs.locations] == [
                    (caller, {"start": {"line": 3, "character": col}, "end": {"line": 3, "character": col + len(name)}}) for col in starts
                ]
                definition = ls.request_definition(caller, 3, starts[1])
                assert [(loc["relativePath"], loc["range"]["start"]) for loc in definition] == [(f"{name}.m", {"line": 0, "character": 13})]

    def test_matlab_path_across_edits(self, tmp_path: Path) -> None:
        """Follow a shared function across a local shadow and a watched declaration change."""
        caller = "trial.m"
        target = tmp_path / "scaleSignal.m"
        definition = "function y = scaleSignal(x)\n    y = 2*x;\nend\n"
        target.write_text(definition, encoding="utf-8")
        source = (
            "function y = trial(x)\n    y = scaleSignal(x);\nend\n"
            "function z = other(x)\n    scaleSignal = x;\n    z = scaleSignal(x);\nend\n"
        )
        (tmp_path / caller).write_text(source, encoding="utf-8")

        with start_ls_context(LanguageServerId.MATLAB, repo_path=str(tmp_path)) as ls, ls.open_file(caller):
            # distinguish a local variable from a file with the same name
            for binding, rows in (("scaleSignal", [1]), ("z", [1, 5]), ("scaleSignal", [1])):
                ls.set_file_buffer_contents(caller, source.replace("scaleSignal = x", f"{binding} = x"))
                refs = ls.request_references_with_status(caller, 1, 8)
                assert refs.coverage.status == "complete"
                assert [(r["relativePath"], r["range"]["start"]["line"]) for r in refs.locations] == [(caller, row) for row in rows]
                other = ls.request_definition(caller, 5, 8)
                expected = (caller, 4) if binding == "scaleSignal" else (target.name, 0)
                assert [(loc["relativePath"], loc["range"]["start"]["line"]) for loc in other] == [expected]

            # follow the moved declaration after a disk edit
            target.write_text("% Scale the input.\n\n" + definition, encoding="utf-8")
            ls.notify_watched_files_changed({"changes": [{"uri": target.as_uri(), "type": FileChangeType.Changed}]})
            moved = ls.request_definition(caller, 1, 8)
            assert [(loc["relativePath"], loc["range"]["start"]) for loc in moved] == [(target.name, {"line": 2, "character": 13})]

    def test_matlab_extract_and_inline_local(self, tmp_path: Path) -> None:
        """Find the current definition and reads across unsaved extraction and inlining."""
        path = "scaleValue.m"
        inline = "function y = scaleValue(x)\n    y = abs(x);\nend\n"
        extracted = inline.replace("y = abs(x);", "offset = abs(x);\n    y = offset + offset;")
        (tmp_path / path).write_text(inline, encoding="utf-8")

        with start_ls_context(LanguageServerId.MATLAB, repo_path=str(tmp_path)) as ls, ls.open_file(path):
            # locate the original input and both reads of the extracted value
            assert ls.request_definition(path, 1, 12)[0]["range"]["start"] == {"line": 0, "character": 24}
            ls.set_file_buffer_contents(path, extracted)
            reads = ls.request_references(path, 1, 4)
            assert [loc["range"]["start"] for loc in reads] == [{"line": 2, "character": 8}, {"line": 2, "character": 17}]
            assert ls.request_definition(path, 2, 17)[0]["range"]["start"] == {"line": 1, "character": 4}

            # inline the value and check that the input read moves back to the original column
            ls.set_file_buffer_contents(path, inline)
            reads = ls.request_references(path, 0, 24)
            assert [loc["range"]["start"] for loc in reads] == [{"line": 1, "character": 12}]

    @pytest.mark.parametrize("language_server", [LanguageServerId.MATLAB], indirect=True)
    def test_matlab_find_references_within_file(self, language_server: SolidLanguageServer) -> None:
        """Test finding references within a single MATLAB file."""
        # select the assignment and check the read in the same method
        lines = (Path(language_server.repository_root_path) / "Calculator.m").read_text(encoding="utf-8").splitlines()
        assignment = next(i for i, line in enumerate(lines) if line.strip() == "result = a + b;")
        read = next(i for i, line in enumerate(lines) if line.strip() == "obj.updateState(result, 'add');")
        references = language_server.request_references("Calculator.m", assignment, lines[assignment].index("result"))
        assert any(
            loc["relativePath"] == "Calculator.m" and loc["range"]["start"] == {"line": read, "character": lines[read].index("result")}
            for loc in references
        )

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
            # MATLAB cell-mode script sections (`%% Section 1: ...`) are emitted as SymbolKind.Module
            # with free-form prose titles; all code symbols (Class, Method, Function, Property, Event,
            # EnumMember) must have strict bare identifier names without block-header pollution.
            is_script_section = s.get("kind") == SymbolKind.Module
            if has_malformed_name(
                s,
                whitespace_allowed=is_script_section,
                period_allowed=is_script_section,
                colon_allowed=is_script_section,
                brace_allowed=is_script_section,
                parenthesis_allowed=is_script_section,
                comma_allowed=is_script_section,
            ):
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


def _create_matlab_refs_project(repo_root: Path, *, additional: bool = True) -> Project:
    serena_dir = repo_root / ".serena"
    serena_dir.mkdir(exist_ok=True)
    (serena_dir / "project.yml").write_text(
        "project_name: matlab-refs-test\n"
        "language_servers:\n"
        "  - matlab\n"
        "ls_workspace_folders:\n"
        '  - "."\n' + ('ls_additional_workspace_folders:\n  - "src"\n' if additional else ""),
        encoding="utf-8",
    )
    config = create_default_serena_config()
    config.ls_specific_settings = _matlab_test_ls_settings()
    config.trusted_project_path_patterns = [str(repo_root)]
    project = Project.load(str(repo_root), serena_config=config)
    project.create_language_server_manager()
    return project


@pytest.mark.skipif(not language_server_tests_enabled(LanguageServerId.MATLAB), reason=_MATLAB_SKIP_REASON)
class TestMatlabCrossFileReferencesAndDiagnostics:
    """Isolated clean live MATLAB R2026b acceptance tests for cross-file references and symbol diagnostics."""

    @pytest.mark.skipif(os.name != "nt", reason="Windows mapped-file synchronization")
    def test_repeated_tool_queries_follow_closed_and_unsaved_edits(self, tmp_path: Path) -> None:
        """A source omitted from a complete answer can become a caller without a journal write."""
        import mmap

        from serena.ntfs import NtfsJournal
        from serena.tools import FindReferencingSymbolsTool, GetSymbolsOverviewTool

        journal = NtfsJournal.open(tmp_path)
        if journal is None:
            pytest.skip("Needs a readable NTFS journal")
        journal.close()
        root = tmp_path / "project"
        root.mkdir()
        (root / "probeTwice.m").write_text("function y = probeTwice(x)\ny = 2*x;\nend\n")
        source = root / "sample.m"
        caller = b"function y = sample(x)\n    y = probeTwice(x);\nend\n"
        other = caller.replace(b"probeTwice(x)", b"x + 123456789")
        source.write_bytes(other)
        project = _create_matlab_refs_project(root, additional=False)
        manager = project.get_language_server_manager_or_raise()
        agent = MagicMock(serena_config=project.serena_config)
        agent.get_active_project_or_raise.return_value = project
        agent.get_language_backend.return_value = project.language_backend
        refs = FindReferencingSymbolsTool(agent)
        overview = GetSymbolsOverviewTool(agent)

        def has_caller() -> bool:
            return source.name in refs.apply("probeTwice", "probeTwice.m", require_complete=True)

        try:
            ls = manager.get_language_server(source.name)
            assert not has_caller()
            assert not has_caller()
            with source.open("r+b") as writer:
                mapping = mmap.mmap(writer.fileno(), 0)
            with mapping:
                for content in (caller, other, caller):
                    mapping[:] = content
                    assert has_caller() == (content == caller)
            assert has_caller()
            assert has_caller()
            with ls.open_file(source.name):
                ls.set_file_buffer_contents(source.name, other.decode())
                assert not has_caller()
                ls.set_file_buffer_contents(source.name, caller.decode())
            assert has_caller()
            original = overview.apply(source.name, depth=2)
            assert overview.apply(source.name, depth=2) == original
            saved = source.stat()
            source.write_bytes(caller.replace(b"sample", b"edited"))
            os.utime(source, ns=(saved.st_atime_ns, saved.st_mtime_ns))
            manager.sync_file_system_changes()
            assert "edited" in overview.apply(source.name, depth=2)
        finally:
            manager.shutdown()

    def test_reference_groups_after_edits(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Keep the current target, caller order and snippets across edits and overlapping reads."""
        import json

        from serena.tools import FindReferencingSymbolsTool, GetSymbolsOverviewTool

        root = tmp_path / "project"
        root.mkdir()
        target = root / "scaleValue.m"
        definition = "function y = scaleValue(x)\n    y = x;\nend\n"
        target.write_text(definition)
        first = root / "alpha.m"
        last = root / "omega.m"
        source = "function y = omega(x)\n    y = scaleValue(x) + 11;\nend\n"
        last.write_text(source)
        project = _create_matlab_refs_project(root, additional=False)
        manager = project.get_language_server_manager_or_raise()
        agent = MagicMock(serena_config=project.serena_config)
        agent.get_active_project_or_raise.return_value = project
        agent.get_language_backend.return_value = project.language_backend
        refs = FindReferencingSymbolsTool(agent)

        def callers(**options: Any) -> str:
            return refs.apply("scaleValue", target.name, require_complete=True, **options)

        try:
            initial = callers()
            assert list(json.loads(initial)) == [last.name]

            # the same query can request a flat list or a grouped result
            assert callers() == initial
            with refs.symbol_dict_grouper.disabled_context():
                assert json.loads(callers())[0]["relative_path"] == last.name
            assert callers() == initial

            overview = GetSymbolsOverviewTool(agent)
            grouped = overview.apply(target.name)
            assert isinstance(json.loads(grouped), dict)
            with overview.symbol_dict_grouper.disabled_context():
                assert isinstance(json.loads(overview.apply(target.name)), list)
            assert overview.apply(target.name) == grouped

            first.write_text(source.replace("omega", "alpha").replace("11", "12"))
            both = callers()
            assert list(json.loads(both)) == [first.name, last.name]
            assert "+ 12" in both and "+ 11" in both
            assert json.loads(callers(exclude_kinds=[SymbolKind.Function])) == {}
            short = callers(max_answer_chars=200)
            assert len(short) <= 200 and "Reference counts per file" in short and first.name in short and last.name in short
            assert callers() == both
            first.unlink()
            assert callers() == initial
            assert json.loads(refs.apply("omega", last.name, require_complete=True)) == {}
            assert callers() == initial

            for directory, value in [(tmp_path, 21), (root, 22)]:
                replacement = directory / "save.tmp"
                replacement.write_text(definition.replace("y = x", "y = scaleValue(x-1)"))
                replacement.replace(target)
                last.write_text("\n" + source.replace("11", str(value)))
                current = callers()
                assert set(json.loads(current)) == {target.name, last.name}
                assert "scaleValue(x-1)" in current and f"+ {value}" in current
            target.write_text(definition)
            assert list(json.loads(callers())) == [last.name]

            # Revoke the earlier answer before its consumer can open the grant.
            server = manager.get_language_server(last.name)
            pending, resume = Event(), Event()
            send = server.server.send_request

            def delayed(method: str, *args: Any, **kwargs: Any) -> Any:
                result = send(method, *args, **kwargs)
                if method == "matlab/referencesWithStatus" and not pending.is_set():
                    pending.set()
                    assert resume.wait(30)
                return result

            with monkeypatch.context() as scope, ThreadPoolExecutor(max_workers=1) as pool:
                scope.setattr(server.server, "send_request", delayed)
                target.write_text("% saved\n" + definition)
                old = pool.submit(callers)
                try:
                    assert pending.wait(30)
                    first.write_text(source.replace("omega", "alpha").replace("11", "31"))
                    latest = callers()
                    assert "+ 31" in latest
                finally:
                    resume.set()
                assert "+ 22" in old.result()
                assert callers() == latest

            # Alternate between disjoint sets of small callers, then edit an early member.
            for i in range(130):
                name = f"trial{i:03}"
                callee = "scaleValue" if i < 65 else "omega"
                (root / f"{name}.m").write_text(f"function y = {name}(x)\ny = {callee}(x);\nend\n")
            original = callers(max_answer_chars=100000)
            assert len(json.loads(original)) == 67
            other = refs.apply("omega", last.name, require_complete=True, max_answer_chars=100000)
            assert len(json.loads(other)) == 65
            assert callers(max_answer_chars=100000) == original
            (root / "trial000.m").write_text("function y = trial000(x)\ny = scaleValue(x) + 42;\nend\n")
            assert "+ 42" in callers(max_answer_chars=100000)
        finally:
            manager.shutdown()

    def test_synchronized_tool_answers(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Observe edits after a different poll consumes them and after a delayed response."""
        from serena.tools import FindReferencingSymbolsTool, GetSymbolsOverviewTool

        (tmp_path / "src").mkdir()
        (tmp_path / "computeValue.m").write_bytes(b"function y = computeValue(x)\n    y = x;\nend\n")
        project = _create_matlab_refs_project(tmp_path)
        manager = project.get_language_server_manager_or_raise()
        try:
            agent = MagicMock(serena_config=project.serena_config)
            agent.get_active_project_or_raise.return_value = project
            agent.get_language_backend.return_value = project.language_backend
            overview = GetSymbolsOverviewTool(agent)
            references = FindReferencingSymbolsTool(agent)

            def callers() -> str:
                return references.apply("computeValue", "computeValue.m", require_complete=True)

            assert "runProbe.m" not in callers()
            caller = tmp_path / "runProbe.m"
            source = b"function y = runProbe(x)\n    y = computeValue(x) + 17;\nend\n"
            caller.write_bytes(source)
            assert "runProbe" in overview.apply(caller.name, depth=2)
            first = callers()
            assert "runProbe.m" in first and "+ 17" in first
            assert callers() == first
            assert "runProbe.m" not in references.apply("computeValue", "computeValue.m", include_kinds=[SymbolKind.Class])

            # an independent synchronization consumes the edit
            caller.write_bytes(source.replace(b"17", b"24"))
            assert project.ls_sync_file_system_changes() >= 1
            assert "+ 24" in callers()
            server = manager.get_language_server(caller.name)
            with server.open_file(caller.name):
                server.set_file_buffer_contents(caller.name, source.replace(b"17", b"31").decode())
                assert "+ 31" in callers()
            assert "+ 24" in callers()

            # pause an old reply until a later query has observed the replacement
            pending, resume = Event(), Event()
            request = server.server.send_request

            def delayed(method: str, *args: Any, **kwargs: Any) -> Any:
                result = request(method, *args, **kwargs)
                if method == "matlab/querySymbols" and not pending.is_set():
                    pending.set()
                    assert resume.wait(30)
                return result

            with monkeypatch.context() as scope, ThreadPoolExecutor(max_workers=1) as pool:
                scope.setattr(server.server, "send_request", delayed)
                old = pool.submit(overview.apply, caller.name, depth=2)
                try:
                    assert pending.wait(30)
                    caller.write_bytes(source + b"\nfunction y = extraValue(x)\n    y = x;\nend\n")
                    assert "extraValue" in overview.apply(caller.name, depth=2)
                finally:
                    resume.set()
                assert "extraValue" not in old.result()
            assert "extraValue" in overview.apply(caller.name, depth=2)
            assert "runProbe" in overview.apply(caller.name, depth=0)
            caller.unlink()
            assert "runProbe.m" not in callers()
        finally:
            manager.shutdown()

    def test_cross_file_references_diagnostics_and_live_sync(self, tmp_path: Path) -> None:
        repo_root = tmp_path / "refs_repo"
        shutil.copytree(REFS_TEST_REPO, repo_root)

        project = _create_matlab_refs_project(repo_root)
        try:
            ls = project.get_language_server_manager_or_raise().get_language_server("Calculator.m")
            assert isinstance(ls, MatlabLanguageServer)

            assert ls._is_index_workspace_enabled() is True
            assert ls.supports_reference_diagnostics() is True
            retriever = LanguageServerSymbolRetriever(project)

            # 1. Cross-tree function (includeDeclaration=False excludes src/crossTreeFunction.m:0:18-35)
            fn_res = ls.request_references_with_status("src/crossTreeFunction.m", 0, 18)
            assert fn_res.coverage.status == "complete", fn_res
            assert fn_res.coverage.symbol_scope == "workspace"
            assert _location_tuples(fn_res.locations) == {
                ("tests/crossTreeCaller.m", 1, 9, 1, 26),
                ("plainScriptCaller.m", 0, 12, 0, 29),
            }

            # 2. Class/constructor references (Calculator.m <-> main.m + Calculator.m static self-call)
            class_res = ls.request_references_with_status("Calculator.m", 0, 9)
            assert class_res.coverage.status == "complete", class_res
            assert class_res.coverage.symbol_scope == "workspace"
            assert _location_tuples(class_res.locations) == {
                ("Calculator.m", 16, 21, 16, 31),
                ("main.m", 1, 7, 1, 17),
                ("main.m", 6, 15, 6, 25),
                ("main.m", 7, 16, 7, 26),
            }

            # 3. Static method references (self-call, external call, @Calculator.power handle)
            static_res = ls.request_references_with_status("Calculator.m", 28, 26)
            assert static_res.coverage.status == "complete", static_res
            assert static_res.coverage.symbol_scope == "workspace"
            assert _location_tuples(static_res.locations) == {
                ("Calculator.m", 16, 32, 16, 37),
                ("main.m", 6, 26, 6, 31),
                ("main.m", 7, 27, 7, 32),
            }

            # 4. Class-private method references (complete, class-scoped)
            private_res = ls.request_references_with_status("Calculator.m", 22, 17)
            assert private_res.coverage.status == "complete", private_res
            assert private_res.coverage.symbol_scope == "class"
            assert _location_tuples(private_res.locations) == {
                ("Calculator.m", 12, 16, 12, 27),
                ("Calculator.m", 17, 16, 17, 27),
            }

            # 5. Unsupported untyped instance method (Calculator.add -> unsupported, rejected by check_symbol_references)
            add_res = ls.request_references_with_status("Calculator.m", 10, 26)
            assert add_res.coverage.status == "unsupported", add_res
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
            assert after_create.coverage.status == "complete", after_create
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
            assert after_edit.coverage.status == "complete", after_edit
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
                assert after_open_edit.coverage.status == "complete", after_open_edit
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
            assert partial_res.coverage.status == "partial", partial_res
            assert any(uri.endswith("broken_sibling.m") for uri in partial_res.coverage.failed_files), partial_res.coverage.failed_files
            with pytest.raises(ValueError, match="partial"):
                retriever.get_symbol_diagnostics_by_location(
                    LanguageServerSymbolLocation("src/crossTreeFunction.m", 0, 18),
                    check_symbol_references=True,
                )
        finally:
            project.get_language_server_manager_or_raise().shutdown()

    def test_script_variable_conflict_cause_and_refusal(self, tmp_path: Path) -> None:
        """Live MATLAB check that a script-injected variable reports script_variable_conflict in search, rename and delete."""
        from serena.agent import SerenaAgent
        from serena.config.serena_config import ProjectConfig, RegisteredProject
        from serena.repl.api.lsp_api import LspApi

        repo_root = tmp_path / "matlab_script_cause_repo"
        repo_root.mkdir()
        (repo_root / "foo.m").write_text("function y = foo(x)\ny = x;\nend\n", encoding="utf-8")
        (repo_root / "setup.m").write_text("foo = [10 20];\n", encoding="utf-8")
        (repo_root / "useSetup.m").write_text("function useSetup()\n    run('setup.m');\n    y = foo(1);\nend\n", encoding="utf-8")

        serena_config = create_default_serena_config()
        serena_config.ls_specific_settings = _matlab_test_ls_settings()
        project = Project(
            project_root=str(repo_root),
            project_config=ProjectConfig(project_name="matlab_script_cause_test", language_servers=[LanguageServerId.MATLAB]),
            serena_config=serena_config,
        )
        serena_config.projects = [RegisteredProject.from_project_instance(project)]
        agent = SerenaAgent(project="matlab_script_cause_test", serena_config=serena_config)
        try:
            agent.execute_task(lambda: None)
            ls = project.get_language_server_manager_or_raise().get_language_server("foo.m")
            assert isinstance(ls, MatlabLanguageServer)
            refs = ls.request_references_with_status("foo.m", 0, 14)
            assert refs.coverage.status == "partial", refs
            assert len(refs.locations) == 0
            assert len(refs.coverage.unresolved_candidates) == 1
            cand = refs.coverage.unresolved_candidates[0]
            assert cand.relative_path == "useSetup.m"
            assert cand.expression == "run('setup.m')"
            assert cand.cause_code == "script_variable_conflict"

            api = LspApi(agent)
            expected = (
                "Unresolved candidates (1) including run('setup.m'). The script defines a variable that conflicts with the selected name."
            )
            assert expected in api.rename_symbol("foo", "foo.m", "renamedFoo")
            assert expected in api.safe_delete_symbol("foo", "foo.m")
            assert (repo_root / "foo.m").exists()
        finally:
            agent.on_shutdown()

    def test_mutation_blockers_render_role_and_column(self, tmp_path: Path) -> None:
        """Live MATLAB check that literal dispatch blocks rename while direct calls block only delete."""
        from serena.agent import SerenaAgent
        from serena.config.serena_config import ProjectConfig, RegisteredProject
        from serena.repl.api.lsp_api import LspApi

        repo_root = tmp_path / "matlab_mutation_blockers_repo"
        repo_root.mkdir()
        (repo_root / "foo.m").write_text("function foo()\nend\n", encoding="utf-8")
        (repo_root / "caller.m").write_text("function caller()\n    foo(); feval('foo');\nend\n", encoding="utf-8")

        serena_config = create_default_serena_config()
        serena_config.ls_specific_settings = _matlab_test_ls_settings()
        project = Project(
            project_root=str(repo_root),
            project_config=ProjectConfig(project_name="matlab_mutation_blockers_test", language_servers=[LanguageServerId.MATLAB]),
            serena_config=serena_config,
        )
        serena_config.projects = [RegisteredProject.from_project_instance(project)]
        agent = SerenaAgent(project="matlab_mutation_blockers_test", serena_config=serena_config)
        try:
            agent.execute_task(lambda: None)
            api = LspApi(agent)
            delete_message = api.safe_delete_symbol("foo", "foo.m")
            assert "Active references remain." in delete_message
            assert "Blocking references (2) by zero-based line and UTF-16 column" in delete_message
            assert "[identifier] caller.m:1:4" in delete_message
            assert "[string_dispatch] caller.m:1:18 feval('foo')" in delete_message

            rename_message = api.rename_symbol("foo", "foo.m", "freshName")
            assert "Some references cannot be updated automatically." in rename_message
            assert "Blocking references (1) by zero-based line and UTF-16 column" in rename_message
            assert "[string_dispatch] caller.m:1:18 feval('foo')" in rename_message
            assert "[identifier]" not in rename_message
            assert (repo_root / "foo.m").exists()
        finally:
            agent.on_shutdown()

    def test_mutation_resource_conflicts_ignore_package_live(self, tmp_path: Path) -> None:
        """Live MATLAB check that a hidden package counts once while a competing class folder remains visible."""
        from serena.agent import SerenaAgent
        from serena.config.serena_config import ProjectConfig, RegisteredProject
        from serena.repl.api.lsp_api import LspApi

        repo_root = tmp_path / "matlab_resource_conflicts_repo"
        repo_root.mkdir()
        (repo_root / "foo.m").write_text("function foo()\nend\n", encoding="utf-8")
        (repo_root / "caller.m").write_text("function caller()\n    foo();\nend\n", encoding="utf-8")
        pkg_dir = repo_root / "+freshName"
        pkg_dir.mkdir()
        (pkg_dir / "helper.m").write_text("function helper()\nend\n", encoding="utf-8")
        class_dir = repo_root / "@freshName"
        class_dir.mkdir()
        (class_dir / "freshName.m").write_text("classdef freshName\nend\n", encoding="utf-8")

        serena_config = create_default_serena_config()
        serena_config.ls_specific_settings = _matlab_test_ls_settings()
        project = Project(
            project_root=str(repo_root),
            project_config=ProjectConfig(
                project_name="matlab_resource_conflicts_test",
                language_servers=[LanguageServerId.MATLAB],
                ignored_paths=["+freshName/**"],
            ),
            serena_config=serena_config,
        )
        serena_config.projects = [RegisteredProject.from_project_instance(project)]
        agent = SerenaAgent(project="matlab_resource_conflicts_test", serena_config=serena_config)
        try:
            agent.execute_task(lambda: None)
            api = LspApi(agent)
            message = api.rename_symbol("foo", "foo.m", "freshName")
            assert "Collisions (2) hidden=1" in message, message
            assert "[filesystem_shadowing] @freshName The destination conflicts with an existing file or folder." in message
            assert "+freshName" not in message and "helper" not in message and "file://" not in message
            assert (repo_root / "foo.m").read_text(encoding="utf-8") == "function foo()\nend\n"
        finally:
            agent.on_shutdown()

    def test_rename_function_conflicts_mixed_live(self, tmp_path: Path) -> None:
        """Live MATLAB check that a conflicting local function is reported once alongside each shadowed bare call."""
        from serena.agent import SerenaAgent
        from serena.config.serena_config import ProjectConfig, RegisteredProject
        from serena.repl.api.lsp_api import LspApi

        repo_root = tmp_path / "matlab_function_conflicts_repo"
        repo_root.mkdir()
        source = (
            "function demo()\n"
            "    helper();\n"
            "end\n"
            "function helper()\n"
            "end\n"
            "function taken()\n"
            "end\n"
            "function extra()\n"
            "end\n"
            "function other()\n"
            "    taken(); taken();\n"
            "end\n"
        )
        (repo_root / "demo.m").write_text(source, encoding="utf-8")

        serena_config = create_default_serena_config()
        serena_config.ls_specific_settings = _matlab_test_ls_settings()
        project = Project(
            project_root=str(repo_root),
            project_config=ProjectConfig(project_name="matlab_function_conflicts_test", language_servers=[LanguageServerId.MATLAB]),
            serena_config=serena_config,
        )
        serena_config.projects = [RegisteredProject.from_project_instance(project)]
        agent = SerenaAgent(project="matlab_function_conflicts_test", serena_config=serena_config)
        try:
            agent.execute_task(lambda: None)
            api = LspApi(agent)
            message = api.rename_symbol("helper", "demo.m", "taken")
            assert message == (
                "Cannot safely rename helper (rejected). The proposed name conflicts with existing code.\n"
                "Collisions (3) by zero-based line and UTF-16 column\n"
                "[local_function] demo.m:5:9 A local function uses this name.\n"
                "[shadows_bare_reference] demo.m:10:4 The rename would change an existing unqualified reference.\n"
                "[shadows_bare_reference] demo.m:10:13 The rename would change an existing unqualified reference."
            ), message
            assert (repo_root / "demo.m").read_text(encoding="utf-8") == source
        finally:
            agent.on_shutdown()

    def test_rename_import_conflicts_mixed_live(self, tmp_path: Path) -> None:
        """Live MATLAB check (case 213): one explicit import plus each shadowed bare call."""
        from serena.agent import SerenaAgent
        from serena.config.serena_config import ProjectConfig, RegisteredProject
        from serena.repl.api.lsp_api import LspApi

        repo_root = tmp_path / "matlab_import_conflicts_repo"
        pkg_dir = repo_root / "+pkg"
        pkg_dir.mkdir(parents=True)
        (pkg_dir / "taken.m").write_text("function taken()\nend\n", encoding="utf-8")
        source = (
            "function demo()\n"
            "    import pkg.taken\n"
            "    helper();\n"
            "    function child1()\n"
            "    end\n"
            "    function child2()\n"
            "    end\n"
            "    function child3()\n"
            "    end\n"
            "    function child4()\n"
            "        taken(); taken();\n"
            "    end\n"
            "end\n"
            "function helper()\n"
            "end\n"
        )
        (repo_root / "demo.m").write_text(source, encoding="utf-8")

        serena_config = create_default_serena_config()
        serena_config.ls_specific_settings = _matlab_test_ls_settings()
        project = Project(
            project_root=str(repo_root),
            project_config=ProjectConfig(project_name="matlab_import_conflicts_test", language_servers=[LanguageServerId.MATLAB]),
            serena_config=serena_config,
        )
        serena_config.projects = [RegisteredProject.from_project_instance(project)]
        agent = SerenaAgent(project="matlab_import_conflicts_test", serena_config=serena_config)
        try:
            agent.execute_task(lambda: None)
            api = LspApi(agent)
            message = api.rename_symbol("helper", "demo.m", "taken")
            assert message == (
                "Cannot safely rename helper (rejected). The proposed name conflicts with existing code.\n"
                "Collisions (3) by zero-based line and UTF-16 column\n"
                "[explicit_import] demo.m:1:15 An explicit import uses this name.\n"
                "[shadows_bare_reference] demo.m:10:8 The rename would change an existing unqualified reference.\n"
                "[shadows_bare_reference] demo.m:10:17 The rename would change an existing unqualified reference."
            ), message
            assert (repo_root / "demo.m").read_text(encoding="utf-8") == source
        finally:
            agent.on_shutdown()

    def test_rename_variable_conflicts_mixed_live(self, tmp_path: Path) -> None:
        """Live MATLAB check (case 226): one variable parameter binding plus each shadowed bare call."""
        from serena.agent import SerenaAgent
        from serena.config.serena_config import ProjectConfig, RegisteredProject
        from serena.repl.api.lsp_api import LspApi

        repo_root = tmp_path / "matlab_variable_conflicts_repo"
        repo_root.mkdir()
        source = (
            "function demo(size)\n"
            "    helper();\n"
            "    function child1()\n"
            "    end\n"
            "    function child2()\n"
            "    end\n"
            "    function child3()\n"
            "    end\n"
            "    function child4()\n"
            "    end\n"
            "end\n"
            "function helper()\n"
            "end\n"
            "function other()\n"
            "    size(1); size(2);\n"
            "end\n"
        )
        (repo_root / "demo.m").write_text(source, encoding="utf-8")

        serena_config = create_default_serena_config()
        serena_config.ls_specific_settings = _matlab_test_ls_settings()
        project = Project(
            project_root=str(repo_root),
            project_config=ProjectConfig(project_name="matlab_variable_conflicts_test", language_servers=[LanguageServerId.MATLAB]),
            serena_config=serena_config,
        )
        serena_config.projects = [RegisteredProject.from_project_instance(project)]
        agent = SerenaAgent(project="matlab_variable_conflicts_test", serena_config=serena_config)
        try:
            agent.execute_task(lambda: None)
            api = LspApi(agent)
            message = api.rename_symbol("helper", "demo.m", "size")
            assert message == (
                "Cannot safely rename helper (rejected). The proposed name conflicts with existing code.\n"
                "Collisions (3) by zero-based line and UTF-16 column\n"
                "[variable] demo.m:0:14 A variable or parameter uses this name.\n"
                "[shadows_bare_reference] demo.m:14:4 The rename would change an existing unqualified reference.\n"
                "[shadows_bare_reference] demo.m:14:13 The rename would change an existing unqualified reference."
            ), message
            assert (repo_root / "demo.m").read_text(encoding="utf-8") == source
        finally:
            agent.on_shutdown()

    def test_rename_exact_import_conflicts_mixed_live(self, tmp_path: Path) -> None:
        """Live MATLAB check (case 241): import-order-independent refusal, then six freshFn replacements and one move."""
        from serena.agent import SerenaAgent
        from serena.config.serena_config import ProjectConfig, RegisteredProject
        from serena.repl.api.lsp_api import LspApi
        from solidlsp.ls_utils import PathUtils

        repo_root = tmp_path / "matlab_exact_import_conflicts_repo"
        (repo_root / "+pkg").mkdir(parents=True)
        (repo_root / "+other").mkdir()
        (repo_root / "+pkg" / "oldFn.m").write_text("function oldFn()\nend\n", encoding="utf-8")
        (repo_root / "+other" / "taken.m").write_text("function taken()\nend\n", encoding="utf-8")
        demo_source = "function demo()\n    import other.taken\n    import pkg.oldFn\n    oldFn(); taken(); taken();\nend\n"
        side_source = "function side(taken)\n    import pkg.oldFn\n    oldFn(); oldFn();\nend\n"
        (repo_root / "demo.m").write_text(demo_source, encoding="utf-8")
        (repo_root / "side.m").write_text(side_source, encoding="utf-8")

        serena_config = create_default_serena_config()
        serena_config.ls_specific_settings = _matlab_test_ls_settings()
        project = Project(
            project_root=str(repo_root),
            project_config=ProjectConfig(project_name="matlab_exact_import_conflicts_test", language_servers=[LanguageServerId.MATLAB]),
            serena_config=serena_config,
        )
        serena_config.projects = [RegisteredProject.from_project_instance(project)]
        agent = SerenaAgent(project="matlab_exact_import_conflicts_test", serena_config=serena_config)
        try:
            agent.execute_task(lambda: None)
            api = LspApi(agent)
            message = api.rename_symbol("oldFn", "+pkg/oldFn.m", "taken")
            assert message == (
                "Cannot safely rename oldFn (rejected). The proposed name conflicts with existing code.\n"
                "Collisions (4) by zero-based line and UTF-16 column\n"
                "[explicit_import] demo.m:1:17 An explicit import uses this name.\n"
                "[variable] side.m:0:14 A variable or parameter uses this name.\n"
                "[step1_variable_capture] side.m:2:4 A variable would take precedence.\n"
                "[step1_variable_capture] side.m:2:13 A variable would take precedence."
            ), message
            assert (repo_root / "+pkg" / "oldFn.m").read_text(encoding="utf-8") == "function oldFn()\nend\n"
            assert (repo_root / "demo.m").read_text(encoding="utf-8") == demo_source
            assert (repo_root / "side.m").read_text(encoding="utf-8") == side_source

            ls = project.get_language_server_manager_or_raise().get_language_server("+pkg/oldFn.m")
            assert isinstance(ls, MatlabLanguageServer)
            nav = ls.get_authoritative_navigation()
            plan = ls.get_authoritative_mutations().plan_rename(nav.bind_name_target("+pkg/oldFn.m", "oldFn"), "freshFn")
            assert isinstance(plan, MutationPlan), plan
            changes = plan.workspace_edit["documentChanges"]
            assert changes is not None
            text_edit_counts = sorted(
                (Path(PathUtils.uri_to_path(ch["textDocument"]["uri"])).name, len(ch["edits"])) for ch in changes if "edits" in ch
            )
            assert text_edit_counts == [("demo.m", 2), ("oldFn.m", 1), ("side.m", 3)]
            moves = [ch for ch in changes if ch.get("kind") == "rename"]
            assert len(moves) == 1
            old_move = Path(PathUtils.uri_to_path(moves[0]["oldUri"]))
            new_move = Path(PathUtils.uri_to_path(moves[0]["newUri"]))
            assert (old_move.parent.name, old_move.name) == ("+pkg", "oldFn.m")
            assert (new_move.parent.name, new_move.name) == ("+pkg", "freshFn.m")

            api._create_ls_code_editor()._apply_workspace_edit_plan(ls, plan)
            assert not (repo_root / "+pkg" / "oldFn.m").exists()
            assert (repo_root / "+pkg" / "freshFn.m").read_text(encoding="utf-8") == "function freshFn()\nend\n"
            assert (repo_root / "demo.m").read_text(encoding="utf-8") == (
                "function demo()\n    import other.taken\n    import pkg.freshFn\n    freshFn(); taken(); taken();\nend\n"
            )
            assert (repo_root / "side.m").read_text(encoding="utf-8") == (
                "function side(taken)\n    import pkg.freshFn\n    freshFn(); freshFn();\nend\n"
            )
        finally:
            agent.on_shutdown()

    def test_rename_counted_conflicts_live(self, tmp_path: Path) -> None:
        """Live MATLAB check (v50): built-in in both contexts and mixed exact+wildcard imports each report one conflict."""
        from serena.agent import SerenaAgent
        from serena.config.serena_config import ProjectConfig, RegisteredProject
        from serena.repl.api.lsp_api import LspApi

        repo_root = tmp_path / "matlab_counted_conflicts_repo"
        (repo_root / "+package").mkdir(parents=True)
        (repo_root / "+package" / "sampleFunction.m").write_text("function sampleFunction()\nend\n", encoding="utf-8")
        (repo_root / "myHelperFunction.m").write_text("function myHelperFunction()\nend\n", encoding="utf-8")
        (repo_root / "taken.m").write_text("function taken()\nend\n", encoding="utf-8")
        demo_source = (
            "function demo()\n    import package.sampleFunction\n    import package.*\n    sampleFunction(1,2,3);\n    taken();\nend\n"
        )
        (repo_root / "demo.m").write_text(demo_source, encoding="utf-8")

        serena_config = create_default_serena_config()
        serena_config.ls_specific_settings = _matlab_test_ls_settings()
        project = Project(
            project_root=str(repo_root),
            project_config=ProjectConfig(project_name="matlab_counted_conflicts_test", language_servers=[LanguageServerId.MATLAB]),
            serena_config=serena_config,
        )
        serena_config.projects = [RegisteredProject.from_project_instance(project)]
        agent = SerenaAgent(project="matlab_counted_conflicts_test", serena_config=serena_config)
        try:
            agent.execute_task(lambda: None)
            api = LspApi(agent)
            assert api.rename_symbol("myHelperFunction", "myHelperFunction.m", "disp") == (
                "Cannot safely rename myHelperFunction (rejected). The proposed name conflicts with existing code.\n"
                "Collisions (1)\n"
                "[builtin_shadowing] myHelperFunction.m The name conflicts with a MATLAB built-in."
            )
            assert api.rename_symbol("sampleFunction", "+package/sampleFunction.m", "taken") == (
                "Cannot safely rename sampleFunction (rejected). The proposed name conflicts with existing code.\n"
                "Collisions (1) by zero-based line and UTF-16 column\n"
                "[step2_import_hijack] demo.m:4:4 The import would change an existing unqualified reference."
            )
            assert (repo_root / "myHelperFunction.m").read_text(encoding="utf-8") == "function myHelperFunction()\nend\n"
            assert (repo_root / "+package" / "sampleFunction.m").read_text(encoding="utf-8") == "function sampleFunction()\nend\n"
            assert (repo_root / "demo.m").read_text(encoding="utf-8") == demo_source
        finally:
            agent.on_shutdown()

    def test_rename_class_members_visible_and_late_file_live(self, tmp_path: Path) -> None:
        """Live MATLAB check (v48): indexed external method refuses with its implementation range; late visible sibling goes stale."""
        from serena.agent import SerenaAgent
        from serena.config.serena_config import ProjectConfig, RegisteredProject
        from serena.repl.api.lsp_api import LspApi

        repo_root = tmp_path / "matlab_class_members_visible_repo"
        (repo_root / "@Tray").mkdir(parents=True)
        tray_source = "classdef Tray\n    methods (Static)\n        function work()\n        end\n    end\nend\n"
        (repo_root / "@Tray" / "Tray.m").write_text(tray_source, encoding="utf-8")
        (repo_root / "@Tray" / "holdItem.m").write_text("function holdItem(obj)\nend\n", encoding="utf-8")

        serena_config = create_default_serena_config()
        serena_config.ls_specific_settings = _matlab_test_ls_settings()
        project = Project(
            project_root=str(repo_root),
            project_config=ProjectConfig(project_name="matlab_class_members_visible_test", language_servers=[LanguageServerId.MATLAB]),
            serena_config=serena_config,
        )
        serena_config.projects = [RegisteredProject.from_project_instance(project)]
        agent = SerenaAgent(project="matlab_class_members_visible_test", serena_config=serena_config)
        try:
            agent.execute_task(lambda: None)
            api = LspApi(agent)
            hold_disp = str(Path("@Tray/holdItem.m"))
            message = api.rename_symbol("Tray/work", "@Tray/Tray.m", "holdItem")
            assert message == (
                "Cannot safely rename Tray/work (rejected). The proposed name conflicts with existing code.\n"
                "Collisions (1) by zero-based line and UTF-16 column\n"
                f"[method] {hold_disp}:0:9 A method uses this name."
            ), message

            ls = project.get_language_server_manager_or_raise().get_language_server("@Tray/Tray.m")
            assert isinstance(ls, MatlabLanguageServer)
            nav = ls.get_authoritative_navigation()
            mutations = ls.get_authoritative_mutations()
            plan = mutations.plan_rename(nav.bind_name_target("@Tray/Tray.m", "Tray/work"), "laterOp")
            assert isinstance(plan, MutationPlan), plan
            later_path = repo_root / "@Tray" / "laterOp.m"
            later_path.write_text("function laterOp(obj)\nend\n", encoding="utf-8")
            stale = ls.validate_plan_freshness(plan)
            assert isinstance(stale, StalePlan), stale
            assert stale.hidden == 0
            assert [Path(p).name for p in stale.affected_paths] == ["laterOp.m"]
            assert (repo_root / "@Tray" / "Tray.m").read_text(encoding="utf-8") == tray_source
        finally:
            agent.on_shutdown()

    def test_rename_class_members_excluded_and_late_file_live(self, tmp_path: Path) -> None:
        """Live MATLAB check (v48): excluded external method hides one conflict; late excluded sibling goes stale with hidden=1."""
        from serena.agent import SerenaAgent
        from serena.config.serena_config import ProjectConfig, RegisteredProject
        from serena.repl.api.lsp_api import LspApi

        repo_root = tmp_path / "matlab_class_members_hidden_repo"
        (repo_root / "@Tray").mkdir(parents=True)
        tray_source = "classdef Tray\n    methods (Static)\n        function work()\n        end\n    end\nend\n"
        (repo_root / "@Tray" / "Tray.m").write_text(tray_source, encoding="utf-8")
        (repo_root / "@Tray" / "holdItem.m").write_text("function holdItem(obj)\nend\n", encoding="utf-8")

        serena_config = create_default_serena_config()
        serena_config.ls_specific_settings = _matlab_test_ls_settings()
        project = Project(
            project_root=str(repo_root),
            project_config=ProjectConfig(
                project_name="matlab_class_members_hidden_test",
                language_servers=[LanguageServerId.MATLAB],
                ignored_paths=["@Tray/holdItem.m", "@Tray/laterOp.m"],
            ),
            serena_config=serena_config,
        )
        serena_config.projects = [RegisteredProject.from_project_instance(project)]
        agent = SerenaAgent(project="matlab_class_members_hidden_test", serena_config=serena_config)
        try:
            agent.execute_task(lambda: None)
            api = LspApi(agent)
            message = api.rename_symbol("Tray/work", "@Tray/Tray.m", "holdItem")
            assert message == (
                "Cannot safely rename Tray/work (rejected). The proposed name conflicts with existing code.\nCollisions (1) hidden=1"
            ), message
            assert "holdItem.m" not in message

            ls = project.get_language_server_manager_or_raise().get_language_server("@Tray/Tray.m")
            assert isinstance(ls, MatlabLanguageServer)
            nav = ls.get_authoritative_navigation()
            mutations = ls.get_authoritative_mutations()
            free_plan = mutations.plan_rename(nav.bind_name_target("@Tray/Tray.m", "Tray/work"), "freshOp")
            assert isinstance(free_plan, MutationPlan), free_plan
            assert isinstance(ls.validate_plan_freshness(free_plan), SealedPlan)

            late_plan = mutations.plan_rename(nav.bind_name_target("@Tray/Tray.m", "Tray/work"), "laterOp")
            assert isinstance(late_plan, MutationPlan), late_plan
            (repo_root / "@Tray" / "laterOp.m").write_text("function laterOp(obj)\nend\n", encoding="utf-8")
            stale = ls.validate_plan_freshness(late_plan)
            assert isinstance(stale, StalePlan), stale
            assert stale.affected_paths == ()
            assert stale.hidden == 1
            assert "laterOp.m" not in stale.describe()
            assert (repo_root / "@Tray" / "Tray.m").read_text(encoding="utf-8") == tray_source
        finally:
            agent.on_shutdown()


@pytest.mark.skipif(not language_server_tests_enabled(LanguageServerId.MATLAB), reason=_MATLAB_SKIP_REASON)
class TestMatlabLanguageServerImplementations:
    """Live end-to-end Wave 4 tests for MATLAB find_implementations across SolidLSP, REPL, and MCP."""

    def test_matlab_implementations_end_to_end_hierarchy_and_tri_state(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        import json

        from serena.agent import SerenaAgent
        from serena.config.serena_config import ProjectConfig, RegisteredProject
        from serena.repl.api.lsp_api import LspApi
        from serena.tools.symbol_tools import FindImplementationsTool

        # External library folder outside the repo, placed on MATLABPATH to verify MVM external metadata
        ext_lib = tmp_path / "external_lib"
        ext_lib.mkdir()
        (ext_lib / "CustomTestBase.m").write_text(
            "classdef (Abstract) CustomTestBase < matlab.unittest.TestCase\n"
            "    methods (Abstract)\n"
            "        runCheck(testCase)\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )
        existing_matlabpath = os.environ.get("MATLABPATH", "")
        new_matlabpath = f"{ext_lib}{os.pathsep}{existing_matlabpath}" if existing_matlabpath else str(ext_lib)
        monkeypatch.setenv("MATLABPATH", new_matlabpath)

        repo_root = tmp_path / "matlab_impl_repo"
        repo_root.mkdir()

        # 1. Core OOP hierarchy: Abstract Base -> Mid (re-declares Abstract) -> FriendSub -> GrandFriend,
        #    Diamond (Left & Right), OutsiderSub (not in Access={?FriendSub}), SealedCls, EmptyAllowedCls,
        #    AllowedSubclasses={?AllowedSub} -> AllowedSub -> AllowedGrandSub vs ForbiddenSub,
        #    @ProtoBase/ProtoBase.m + @ProtoBase/compute.m + ProtoSub,
        #    private/HiddenClass.m, standaloneFn.m, and CustomTestSub < CustomTestBase
        (repo_root / "Base.m").write_text(
            "classdef (Abstract) Base\n"
            "    properties (Abstract)\n"
            "        Label\n"
            "    end\n"
            "    properties\n"
            "        ConcreteVal = 1\n"
            "    end\n"
            "    methods\n"
            "        function obj = Base()\n"
            "        end\n"
            "    end\n"
            "    methods (Abstract)\n"
            "        y = run(obj, x)\n"
            "    end\n"
            "    methods (Access = {?FriendSub})\n"
            "        function secretHook(obj)\n"
            "        end\n"
            "    end\n"
            "    methods (Sealed)\n"
            "        function finalOp(obj)\n"
            "        end\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )
        (repo_root / "Mid.m").write_text(
            "classdef (Abstract) Mid < Base\n"
            "    properties (Abstract)\n"
            "        Label\n"
            "    end\n"
            "    methods (Abstract)\n"
            "        y = run(obj, x)\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )
        (repo_root / "FriendSub.m").write_text(
            "classdef FriendSub < Mid\n"
            "    properties\n"
            "        Label = 'friend'\n"
            "    end\n"
            "    methods\n"
            "        function y = run(~, x)\n"
            "            y = x + 1;\n"
            "        end\n"
            "        function secretHook(~)\n"
            "        end\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )
        (repo_root / "GrandFriend.m").write_text(
            "classdef GrandFriend < FriendSub\n    methods\n        function secretHook(~)\n        end\n    end\nend\n",
            encoding="utf-8",
        )
        (repo_root / "LeftBranch.m").write_text(
            "classdef LeftBranch < Base\n"
            "    properties\n"
            "        Label = 'left'\n"
            "    end\n"
            "    methods\n"
            "        function y = run(~, x)\n"
            "            y = x + 2;\n"
            "        end\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )
        (repo_root / "RightBranch.m").write_text(
            "classdef RightBranch < Base\n"
            "    properties\n"
            "        Label = 'right'\n"
            "    end\n"
            "    methods\n"
            "        function y = run(~, x)\n"
            "            y = x + 3;\n"
            "        end\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )
        (repo_root / "DiamondLeaf.m").write_text(
            "classdef DiamondLeaf < LeftBranch & RightBranch\nend\n",
            encoding="utf-8",
        )
        (repo_root / "OutsiderSub.m").write_text(
            "classdef OutsiderSub < Base\n"
            "    properties\n"
            "        Label = 'outsider'\n"
            "    end\n"
            "    methods\n"
            "        function y = run(~, x)\n"
            "            y = x + 4;\n"
            "        end\n"
            "        function secretHook(~)\n"
            "        end\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )
        (repo_root / "SealedCls.m").write_text("classdef (Sealed) SealedCls\nend\n", encoding="utf-8")
        (repo_root / "EmptyAllowedCls.m").write_text("classdef (AllowedSubclasses = {}) EmptyAllowedCls\nend\n", encoding="utf-8")
        (repo_root / "RestrictedBase.m").write_text(
            "classdef (AllowedSubclasses = {?AllowedSub}) RestrictedBase\nend\n",
            encoding="utf-8",
        )
        (repo_root / "AllowedSub.m").write_text("classdef AllowedSub < RestrictedBase\nend\n", encoding="utf-8")
        (repo_root / "AllowedGrandSub.m").write_text("classdef AllowedGrandSub < AllowedSub\nend\n", encoding="utf-8")
        (repo_root / "ForbiddenSub.m").write_text("classdef ForbiddenSub < RestrictedBase\nend\n", encoding="utf-8")

        proto_dir = repo_root / "@ProtoBase"
        proto_dir.mkdir()
        (proto_dir / "ProtoBase.m").write_text(
            "classdef ProtoBase\n    methods\n        y = compute(obj, x)\n    end\nend\n",
            encoding="utf-8",
        )
        (proto_dir / "compute.m").write_text("function y = compute(~, x)\n    y = x;\nend\n", encoding="utf-8")
        (repo_root / "ProtoSub.m").write_text(
            "classdef ProtoSub < ProtoBase\n"
            "    methods\n"
            "        function y = compute(~, x)\n"
            "            y = 2 * x;\n"
            "        end\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )

        priv_dir = repo_root / "private"
        priv_dir.mkdir()
        (priv_dir / "HiddenClass.m").write_text("classdef HiddenClass\nend\n", encoding="utf-8")
        (repo_root / "standaloneFn.m").write_text("function y = standaloneFn(x)\n    y = x;\nend\n", encoding="utf-8")
        (repo_root / "tCustomCheck.m").write_text(
            "classdef tCustomCheck < CustomTestBase\n    methods\n        function runCheck(~)\n        end\n    end\nend\n",
            encoding="utf-8",
        )

        serena_config = create_default_serena_config()
        serena_config.ls_specific_settings = _matlab_test_ls_settings()
        project = Project(
            project_root=str(repo_root),
            project_config=ProjectConfig(
                project_name="matlab_wave4_impl_test",
                language_servers=[LanguageServerId.MATLAB],
            ),
            serena_config=serena_config,
        )
        serena_config.projects = [RegisteredProject.from_project_instance(project)]
        agent = SerenaAgent(project="matlab_wave4_impl_test", serena_config=serena_config)
        try:
            agent.execute_task(lambda: None)
            ls = project.get_language_server_manager_or_raise().get_language_server("Base.m")
            assert isinstance(ls, MatlabLanguageServer)
            assert ls.supports_implementation_request_for_server() is True

            api = LspApi(agent)
            tool = agent.get_tool(FindImplementationsTool)

            # A. Classdef transitive subclasses including diamond (NO false cycle!)
            base_coll = api.find_implementations("Base", "Base.m")
            assert base_coll.completeness_warning is None
            assert {s.name for s in base_coll.symbols} == {
                "Mid",
                "FriendSub",
                "GrandFriend",
                "LeftBranch",
                "RightBranch",
                "DiamondLeaf",
                "OutsiderSub",
            }
            mcp_base = json.loads(tool.apply("Base", "Base.m"))
            assert {item["name_path"] for item in mcp_base} == {s.name for s in base_coll.symbols}

            # B. Abstract method `run`: concrete overrides only (Mid's Abstract re-declaration excluded)
            run_coll = api.find_implementations("Base/run", "Base.m")
            assert run_coll.completeness_warning is None
            assert {Path(s.relative_path or "").name for s in run_coll.symbols} == {
                "FriendSub.m",
                "LeftBranch.m",
                "RightBranch.m",
                "OutsiderSub.m",
            }

            # C. Abstract property `Label`: concrete property declarations only (Mid excluded)
            label_coll = api.find_implementations("Base/Label", "Base.m")
            assert label_coll.completeness_warning is None
            assert {Path(s.relative_path or "").name for s in label_coll.symbols} == {
                "FriendSub.m",
                "LeftBranch.m",
                "RightBranch.m",
                "OutsiderSub.m",
            }

            # D. Access = {?FriendSub} override legality: FriendSub & GrandFriend included, OutsiderSub excluded
            secret_coll = api.find_implementations("Base/secretHook", "Base.m")
            assert secret_coll.completeness_warning is None
            assert {Path(s.relative_path or "").name for s in secret_coll.symbols} == {
                "FriendSub.m",
                "GrandFriend.m",
            }

            # E. Sealed method, Sealed class, AllowedSubclasses={}, Constructor -> complete []
            for sym_name, file_name in [
                ("Base/finalOp", "Base.m"),
                ("Base/Base", "Base.m"),
                ("SealedCls", "SealedCls.m"),
                ("EmptyAllowedCls", "EmptyAllowedCls.m"),
            ]:
                empty_coll = api.find_implementations(sym_name, file_name)
                assert empty_coll.completeness_warning is None, (sym_name, empty_coll.completeness_warning)
                assert empty_coll.symbols == [], sym_name
                assert json.loads(tool.apply(sym_name, file_name)) == []

            # F. AllowedSubclasses = {?AllowedSub}: AllowedSub & AllowedGrandSub included, ForbiddenSub excluded
            restricted_coll = api.find_implementations("RestrictedBase", "RestrictedBase.m")
            assert restricted_coll.completeness_warning is None
            assert {s.name for s in restricted_coll.symbols} == {"AllowedSub", "AllowedGrandSub"}

            # G. @Class prototype -> external @ProtoBase/compute.m + ProtoSub override
            proto_coll = api.find_implementations("ProtoBase/compute", "@ProtoBase/ProtoBase.m")
            assert proto_coll.completeness_warning is None
            assert {Path(s.relative_path or "").as_posix() for s in proto_coll.symbols} == {
                "@ProtoBase/compute.m",
                "ProtoSub.m",
            }

            # H. External intermediary metadata (cursor on `CustomTestBase` in `classdef tCustomCheck < CustomTestBase`)
            ext_impl = ls.request_implementation_with_status("tCustomCheck.m", 0, 26)
            assert ext_impl.coverage.status == "complete", ext_impl
            assert {Path(loc["relativePath"] or "").name for loc in ext_impl.locations} == {"tCustomCheck.m"}

            # I. Unsupported targets -> explicit warning on BOTH REPL & MCP
            for sym_name, file_name in [
                ("Base/ConcreteVal", "Base.m"),
                ("standaloneFn", "standaloneFn.m"),
                ("HiddenClass", "private/HiddenClass.m"),
            ]:
                unsup_coll = api.find_implementations(sym_name, file_name)
                unsup_mcp = tool.apply(sym_name, file_name)
                assert unsup_coll.completeness_warning is not None, sym_name
                assert "WARNING: Implementation results are unsupported" in unsup_coll.completeness_warning
                assert unsup_mcp == unsup_coll.represent()

            # J. Reachable cycle -> status == 'partial' with cycles warning on both REPL & MCP
            (repo_root / "CycleA.m").write_text("classdef CycleA < CycleB\nend\n", encoding="utf-8")
            (repo_root / "CycleB.m").write_text("classdef CycleB < CycleA\nend\n", encoding="utf-8")
            project.ls_sync_file_system_changes()
            cycle_coll = api.find_implementations("CycleA", "CycleA.m")
            cycle_mcp = tool.apply("CycleA", "CycleA.m")
            assert cycle_coll.completeness_warning is not None
            assert "WARNING: Implementation results are partial" in cycle_coll.completeness_warning
            assert "cycles=" in cycle_coll.completeness_warning
            assert cycle_mcp == cycle_coll.represent()
        finally:
            agent.on_shutdown()

        # K. index_workspace=False fails closed with explicit unsupported warning on both REPL & MCP
        disabled_config = create_default_serena_config()
        disabled_config.ls_specific_settings = _matlab_test_ls_settings(index_workspace=False)
        disabled_project = Project(
            project_root=str(repo_root),
            project_config=ProjectConfig(
                project_name="matlab_wave4_disabled_test",
                language_servers=[LanguageServerId.MATLAB],
            ),
            serena_config=disabled_config,
        )
        disabled_config.projects = [RegisteredProject.from_project_instance(disabled_project)]
        disabled_agent = SerenaAgent(project="matlab_wave4_disabled_test", serena_config=disabled_config)
        try:
            disabled_agent.execute_task(lambda: None)
            disabled_api = LspApi(disabled_agent)
            disabled_tool = disabled_agent.get_tool(FindImplementationsTool)

            dis_coll = disabled_api.find_implementations("Base", "Base.m")
            dis_mcp = disabled_tool.apply("Base", "Base.m")
            assert dis_coll.symbols == []
            assert dis_coll.completeness_warning is not None
            assert "WARNING: Implementation results are unsupported" in dis_coll.completeness_warning
            assert "index_workspace" in dis_coll.completeness_warning
            assert dis_mcp == dis_coll.represent()
        finally:
            disabled_agent.on_shutdown()


@pytest.mark.skipif(not language_server_tests_enabled(LanguageServerId.MATLAB), reason=_MATLAB_SKIP_REASON)
class TestMatlabLanguageServerSafeDelete:
    @pytest.mark.matlab
    def test_wave5_safe_delete_end_to_end_repl_and_mcp(self, tmp_path: Path) -> None:
        """
        End-to-end live MATLAB R2026b verification of Wave 5 `safe_delete_symbol`:
        - Clean deletions: sole primary function (with CRLF), unreferenced local helper,
          `@Class/Class.m` with empty `@Class/private/`, prototyped static external `@Class/method.m`,
          strictly-private inline property with `get.`/`set.` accessors, astral UTF-16 line edit.
        - Refusals: referenced `+pkg` function, `TestCase` subclass, indirect `functiontests(localfunctions)`,
          unprototyped external `@Class/pub.m`, primary fn with local helpers, `Base.staticFn` called via
          `Sub.staticFn()` and untyped `obj.staticFn()`, `import pkg.fn`-only ref, `?MetaCls` meta-class ref,
          unobserved external caller created after poll (watcher suppressed), active open buffer (`ref_count > 0`),
          and `index_workspace=False` via both REPL (`lsp.safe_delete_symbol`) and MCP (`SafeDeleteSymbol`).
        """
        from serena.agent import SerenaAgent
        from serena.config.serena_config import ProjectConfig, RegisteredProject
        from serena.project import Project
        from serena.repl.api.lsp_api import LspApi
        from serena.tools import SafeDeleteSymbol

        repo_root = tmp_path / "matlab_wave5_repo"
        repo_root.mkdir()
        (repo_root / "+pkg").mkdir()
        (repo_root / "@SoloCls" / "private").mkdir(parents=True)
        (repo_root / "@ExtCls").mkdir()

        # 1. Clean sole primary function (CRLF)
        dead_fn = repo_root / "+pkg" / "deadFn.m"
        dead_fn.write_bytes(b"function y = deadFn(x)\r\n    y = x + 1;\r\nend\r\n")

        # 2. Referenced +pkg function (via import-only statement!)
        imp_only_target = repo_root / "+pkg" / "importedOnly.m"
        imp_only_target.write_text("function importedOnly()\nend\n", encoding="utf-8")
        (repo_root / "impHolder.m").write_text("function impHolder()\n    import pkg.importedOnly\nend\n", encoding="utf-8")

        # 3. Meta-class `?MetaCls` referenced class
        meta_cls = repo_root / "MetaCls.m"
        meta_cls.write_text("classdef MetaCls\nend\n", encoding="utf-8")
        (repo_root / "metaReader.m").write_text("function mc = metaReader()\n    mc = ?MetaCls;\nend\n", encoding="utf-8")

        # 4. Primary function WITH local helper (primary refused, dead local helper deleted!) + astral emoji comment
        with_helper = repo_root / "withHelper.m"
        with_helper.write_text(
            "function y = withHelper(x)\n"
            "    % 😀 astral prefix before code\n"
            "    y = x * 2;\n"
            "end\n"
            "\n"
            "function z = unusedLocal(w)\n"
            "    z = w + 1;\n"
            "end\n",
            encoding="utf-8",
        )

        # 5. @SoloCls/SoloCls.m with empty @SoloCls/private/ subdir (constructor refused, classdef deleted bottom-up!)
        solo_cls = repo_root / "@SoloCls" / "SoloCls.m"
        solo_cls.write_text(
            "classdef SoloCls\n    methods\n        function obj = SoloCls()\n        end\n    end\nend\n",
            encoding="utf-8",
        )

        # 6. @ExtCls with prototyped Static external method (deletable!) + unprototyped external instance method (REFUSED!)
        ext_cls = repo_root / "@ExtCls" / "ExtCls.m"
        ext_cls.write_text(
            "classdef ExtCls\n    methods (Static)\n        y = deadStaticExt(x)\n    end\nend\n",
            encoding="utf-8",
        )
        dead_static_ext = repo_root / "@ExtCls" / "deadStaticExt.m"
        dead_static_ext.write_text("function y = deadStaticExt(x)\n    y = x;\nend\n", encoding="utf-8")
        unproto_ext = repo_root / "@ExtCls" / "unprotoPub.m"
        unproto_ext.write_text("function y = unprotoPub(obj)\n    y = obj;\nend\n", encoding="utf-8")

        # 7. Strictly-private inline property WITH get.Secret & set.Secret accessors (atomic co-deletion!)
        prop_cls = repo_root / "PropHost.m"
        prop_cls.write_text(
            "classdef PropHost\n"
            "    properties (Access = private)\n"
            "        Secret (1,1) double = 0\n"
            "    end\n"
            "    methods\n"
            "        function v = get.Secret(obj)\n"
            "            v = obj.Secret;\n"
            "        end\n"
            "        function obj = set.Secret(obj, v)\n"
            "            obj.Secret = v;\n"
            "        end\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )

        # 8. Unit tests: matlab.unittest.TestCase subclass + indirect functiontests(localfunctions)
        unit_test_cls = repo_root / "SampleUnitTest.m"
        unit_test_cls.write_text(
            "classdef SampleUnitTest < matlab.unittest.TestCase\n"
            "    methods (Test)\n"
            "        function checkOne(tc)\n"
            "            tc.verifyTrue(true);\n"
            "        end\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )
        fn_test_file = repo_root / "indirectFnTest.m"
        fn_test_file.write_text(
            "function tests = indirectFnTest\n"
            "    handles = localfunctions;\n"
            "    tests = functiontests(handles);\n"
            "end\n"
            "\n"
            "function testCaseA(tc)\n"
            "    verifyEqual(tc, 1, 1);\n"
            "end\n",
            encoding="utf-8",
        )

        # 9. Inherited static method called via Sub.baseStatic() AND via untyped obj.otherStatic()
        base_static = repo_root / "BaseStatic.m"
        base_static.write_text(
            "classdef BaseStatic\n"
            "    methods (Static)\n"
            "        function y = viaSub(x)\n"
            "            y = x;\n"
            "        end\n"
            "        function y = viaObj(x)\n"
            "            y = x;\n"
            "        end\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )
        (repo_root / "SubStatic.m").write_text("classdef SubStatic < BaseStatic\nend\n", encoding="utf-8")
        (repo_root / "callStatic.m").write_text(
            "function y = callStatic(obj)\n    y = SubStatic.viaSub(1) + obj.viaObj(2);\nend\n",
            encoding="utf-8",
        )

        # 10. Clean TOCTOU target for unobserved disk file creation test
        toctou_fn = repo_root / "toctouFn.m"
        toctou_fn.write_text("function toctouFn()\nend\n", encoding="utf-8")

        serena_config = create_default_serena_config()
        serena_config.ls_specific_settings = _matlab_test_ls_settings()
        project = Project(
            project_root=str(repo_root),
            project_config=ProjectConfig(
                project_name="matlab_wave5_test",
                language_servers=[LanguageServerId.MATLAB],
            ),
            serena_config=serena_config,
        )
        serena_config.projects = [RegisteredProject.from_project_instance(project)]
        agent = SerenaAgent(project="matlab_wave5_test", serena_config=serena_config)
        try:
            agent.execute_task(lambda: None)
            ls = project.get_language_server_manager_or_raise().get_language_server("+pkg/deadFn.m")
            assert isinstance(ls, MatlabLanguageServer)
            assert ls._is_index_workspace_enabled() is True

            api = LspApi(agent)
            tool = agent.get_tool(SafeDeleteSymbol)

            # A. Refusals (REPL & MCP parity)
            imp_refusal = api.safe_delete_symbol("importedOnly", "+pkg/importedOnly.m")
            assert "Cannot safely delete" in imp_refusal and "impHolder.m" in imp_refusal
            assert imp_only_target.exists()

            meta_refusal = tool.apply("MetaCls", "MetaCls.m")
            assert "Cannot safely delete" in meta_refusal and "metaReader.m" in meta_refusal
            assert meta_cls.exists()

            helper_primary_refusal = api.safe_delete_symbol("withHelper", "withHelper.m")
            assert "Cannot safely delete" in helper_primary_refusal
            assert with_helper.exists()

            ctor_refusal = api.safe_delete_symbol("SoloCls/SoloCls", "@SoloCls/SoloCls.m")
            assert "Cannot safely delete" in ctor_refusal and "constructor" in ctor_refusal.lower()
            assert solo_cls.exists()

            unproto_refusal = api.safe_delete_symbol("unprotoPub", "@ExtCls/unprotoPub.m")
            assert "Cannot safely delete" in unproto_refusal
            assert unproto_ext.exists()

            test_cls_refusal = tool.apply("SampleUnitTest", "SampleUnitTest.m")
            assert "Cannot safely delete" in test_cls_refusal
            assert unit_test_cls.exists()

            fn_test_refusal = api.safe_delete_symbol("testCaseA", "indirectFnTest.m")
            assert "Cannot safely delete" in fn_test_refusal
            assert fn_test_file.exists()

            via_sub_refusal = api.safe_delete_symbol("BaseStatic/viaSub", "BaseStatic.m")
            assert "Cannot safely delete" in via_sub_refusal and "callStatic.m" in via_sub_refusal

            via_obj_refusal = api.safe_delete_symbol("BaseStatic/viaObj", "BaseStatic.m")
            assert "Cannot safely delete" in via_obj_refusal and "partial" in via_obj_refusal

            # B. Clean deletions (REPL & MCP)
            # B1. Sole primary function (CRLF) via MCP
            mcp_del = tool.apply("deadFn", "+pkg/deadFn.m")
            assert mcp_del.startswith("OK"), mcp_del
            assert not dead_fn.exists()

            # B2. Unreferenced local helper inside file with astral emoji comment
            local_del = api.safe_delete_symbol("unusedLocal", "withHelper.m")
            assert local_del.startswith("OK"), local_del
            remaining_helper_src = with_helper.read_text(encoding="utf-8")
            assert "unusedLocal" not in remaining_helper_src
            assert "😀" in remaining_helper_src and "function y = withHelper" in remaining_helper_src

            # B3. @SoloCls/SoloCls.m + empty @SoloCls/private/ -> bottom-up folder removal!
            solo_del = api.safe_delete_symbol("SoloCls", "@SoloCls/SoloCls.m")
            assert solo_del.startswith("OK"), solo_del
            assert not (repo_root / "@SoloCls").exists()

            # B4. Prototyped static external @ExtCls/deadStaticExt.m -> removes prototype in ExtCls.m + deletes file!
            ext_del = api.safe_delete_symbol("deadStaticExt", "@ExtCls/deadStaticExt.m")
            assert ext_del.startswith("OK"), ext_del
            assert not dead_static_ext.exists()
            assert "deadStaticExt" not in ext_cls.read_text(encoding="utf-8")

            # B5. Strictly-private inline property WITH get.Secret & set.Secret -> atomic co-deletion!
            prop_del = api.safe_delete_symbol("PropHost/Secret", "PropHost.m")
            assert prop_del.startswith("OK"), prop_del
            prop_after = prop_cls.read_text(encoding="utf-8")
            assert "Secret" not in prop_after
            assert "get.Secret" not in prop_after
            assert "set.Secret" not in prop_after

            # C. Unobserved external caller created AFTER planning (watcher suppressed) -> caught by validatePlanFreshness!
            planner = ls.get_authoritative_mutations()
            snapshot, _ = ls.get_authoritative_navigation().capture_source_view("toctouFn.m")
            target = BoundPositionTarget(source=snapshot, position=NavigationPosition(line=0, character=10))
            plan_res = planner.plan_safe_delete(target)
            assert isinstance(plan_res, MutationPlan)
            sneaky_caller = repo_root / "sneakyCaller.m"
            sneaky_caller.write_text("function sneakyCaller()\n    toctouFn();\nend\n", encoding="utf-8")
            editor = api._create_ls_code_editor()
            with pytest.raises(ValueError, match="Mutation plan is stale"):
                editor._apply_workspace_edit_plan(ls, plan_res)
            assert toctou_fn.exists()
            sneaky_caller.unlink()
            project.ls_sync_file_system_changes()

            # D. Active concurrent buffer (ref_count > 0) refuses cleanly before writing any byte
            plan_res_2 = planner.plan_safe_delete(target)
            assert isinstance(plan_res_2, MutationPlan)
            with ls.open_file("toctouFn.m"):
                with pytest.raises(ValueError, match="still open"):
                    editor._apply_workspace_edit_plan(ls, plan_res_2)
            assert toctou_fn.exists()
        finally:
            agent.on_shutdown()

        # E. index_workspace=False fails closed via both REPL & MCP (never falls back to text-only delete!)
        disabled_config = create_default_serena_config()
        disabled_config.ls_specific_settings = _matlab_test_ls_settings(index_workspace=False)
        disabled_project = Project(
            project_root=str(repo_root),
            project_config=ProjectConfig(
                project_name="matlab_wave5_disabled_test",
                language_servers=[LanguageServerId.MATLAB],
            ),
            serena_config=disabled_config,
        )
        disabled_config.projects = [RegisteredProject.from_project_instance(disabled_project)]
        disabled_agent = SerenaAgent(project="matlab_wave5_disabled_test", serena_config=disabled_config)
        try:
            disabled_agent.execute_task(lambda: None)
            disabled_api = LspApi(disabled_agent)
            disabled_tool = disabled_agent.get_tool(SafeDeleteSymbol)

            dis_repl = disabled_api.safe_delete_symbol("toctouFn", "toctouFn.m")
            dis_mcp = disabled_tool.apply("toctouFn", "toctouFn.m")
            assert "Cannot safely delete" in dis_repl and "index_workspace" in dis_repl
            assert dis_mcp == dis_repl
            assert toctou_fn.exists()
        finally:
            disabled_agent.on_shutdown()


@pytest.mark.skipif(not language_server_tests_enabled(LanguageServerId.MATLAB), reason=_MATLAB_SKIP_REASON)
class TestMatlabLanguageServerRename:
    """Live end-to-end Wave 6 tests for MATLAB rename_symbol, @Class folder rename, & MathWorks 10-step validator."""

    def test_matlab_rename_end_to_end_and_10_step_validation(self, tmp_path: Path) -> None:
        from serena.agent import SerenaAgent
        from serena.config.serena_config import ProjectConfig, RegisteredProject
        from serena.repl.api.lsp_api import LspApi
        from serena.tools.symbol_tools import RenameSymbolTool

        repo_root = tmp_path / "matlab_wave6_repo"
        repo_root.mkdir()

        # 1. Public package function `+pkg/oldFn.m` + callers with qualified call, `import pkg.oldFn`,
        #    `import('pkg.oldFn')`, `import pkg.*`, AND `private/newFn.m` (proving Step 2/5 legal outranking!)
        pkg_dir = repo_root / "+pkg"
        pkg_dir.mkdir()
        old_fn = pkg_dir / "oldFn.m"
        old_fn.write_text(
            "function y = oldFn(x)\n    % 😀 astral emoji comment before body\n    y = x + 1;\nend\n",
            encoding="utf-8",
        )
        caller_exact_dir = repo_root / "exactCaller"
        (caller_exact_dir / "private").mkdir(parents=True)
        (caller_exact_dir / "private" / "newFn.m").write_text("function y = newFn(x)\n    y = -x;\nend\n", encoding="utf-8")
        exact_caller = caller_exact_dir / "useExact.m"
        exact_caller.write_text(
            "function y = useExact(a)\n    import pkg.oldFn\n    y = oldFn(a) + pkg.oldFn(a);\nend\n",
            encoding="utf-8",
        )
        fn_import_caller = repo_root / "useFnImport.m"
        fn_import_caller.write_text(
            "function y = useFnImport(a)\n    import('pkg.oldFn');\n    h = @pkg.oldFn;\n    y = oldFn(a) + h(a); % 😀\nend\n",
            encoding="utf-8",
        )
        wc_dir = repo_root / "wcCaller"
        (wc_dir / "private").mkdir(parents=True)
        (wc_dir / "private" / "newFn.m").write_text("function y = newFn(x)\n    y = -x;\nend\n", encoding="utf-8")
        wc_caller = wc_dir / "useWildcard.m"
        wc_caller.write_text(
            "function y = useWildcard(a)\n    import pkg.*\n    y = oldFn(a);\nend\n",
            encoding="utf-8",
        )

        # 2. Root function `rootTarget.m` + bare caller in `privCallerDir/` that has `private/shadowedName.m` (Step 6 capture!)
        root_target = repo_root / "rootTarget.m"
        root_target.write_text("function y = rootTarget(x)\n    y = x * 2;\nend\n", encoding="utf-8")
        priv_caller_dir = repo_root / "privCallerDir"
        (priv_caller_dir / "private").mkdir(parents=True)
        (priv_caller_dir / "private" / "shadowedName.m").write_text("function y = shadowedName(x)\n    y = x;\nend\n", encoding="utf-8")
        (priv_caller_dir / "callRoot.m").write_text("function y = callRoot(x)\n    y = rootTarget(x);\nend\n", encoding="utf-8")

        # 3. `@MyClass` folder (in-classdef constructor, prototyped external static method, subclass, ?MyClass & fromName)
        at_dir = repo_root / "@MyClass"
        at_dir.mkdir()
        at_cls = at_dir / "MyClass.m"
        at_cls.write_text(
            "classdef MyClass\n"
            "    methods\n"
            "        function obj = MyClass()\n"
            "        end\n"
            "    end\n"
            "    methods (Static)\n"
            "        y = extHelper(x)\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )
        (at_dir / "extHelper.m").write_text("function y = extHelper(x)\n    y = x + 10;\nend\n", encoding="utf-8")
        sub_cls = repo_root / "SubOfMyClass.m"
        sub_cls.write_text("classdef SubOfMyClass < MyClass\nend\n", encoding="utf-8")
        meta_user = repo_root / "useMyClass.m"
        meta_user.write_text(
            "function out = useMyClass()\n"
            "    obj = MyClass();\n"
            "    mc1 = ?MyClass;\n"
            "    mc2 = meta.class.fromName('MyClass');\n"
            "    v = SubOfMyClass.extHelper(5);\n"
            "    out = {obj, mc1, mc2, v};\n"
            "end\n",
            encoding="utf-8",
        )

        # 4. Windows case-only `@CaseBox` -> `@caseBox`
        case_dir = repo_root / "@CaseBox"
        case_dir.mkdir()
        (case_dir / "CaseBox.m").write_text(
            "classdef CaseBox\n    methods\n        function obj = CaseBox()\n        end\n    end\nend\n",
            encoding="utf-8",
        )
        case_caller = repo_root / "useCaseBox.m"
        case_caller.write_text("function o = useCaseBox()\n    o = CaseBox();\nend\n", encoding="utf-8")

        # 5. Strictly-private property + get./set. accessors, static loadobj, and `+NsCls/clashStatic.m` namespace precedence
        prop_cls = repo_root / "PropBox.m"
        prop_cls.write_text(
            "classdef PropBox\n"
            "    properties (Access = private)\n"
            "        Secret = 1\n"
            "    end\n"
            "    methods\n"
            "        function v = get.Secret(obj)\n"
            "            v = obj.Secret;\n"
            "        end\n"
            "        function obj = set.Secret(obj, v)\n"
            "            obj.Secret = v;\n"
            "        end\n"
            "    end\n"
            "    methods (Static)\n"
            "        function obj = loadobj(s)\n"
            "            obj = s;\n"
            "        end\n"
            "        function y = safeStatic(x)\n"
            "            y = x;\n"
            "        end\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )
        ns_cls_dir = repo_root / "+PropBox"
        ns_cls_dir.mkdir()
        (ns_cls_dir / "nsClash.m").write_text("function y = nsClash(x)\n    y = x;\nend\n", encoding="utf-8")

        # 6. Persistent variable file
        persist_file = repo_root / "persistCache.m"
        persist_file.write_text(
            "function y = persistCache(v)\n    persistent store\n    if isempty(store)\n        store = v;\n    end\n    y = store;\nend\n",
            encoding="utf-8",
        )

        # 7. TOCTOU rename target
        toctou_rename = repo_root / "toctouRename.m"
        toctou_rename.write_text("function y = toctouRename(x)\n    y = x;\nend\n", encoding="utf-8")

        serena_config = create_default_serena_config()
        serena_config.ls_specific_settings = _matlab_test_ls_settings()
        project = Project(
            project_root=str(repo_root),
            project_config=ProjectConfig(
                project_name="matlab_wave6_test",
                language_servers=[LanguageServerId.MATLAB],
            ),
            serena_config=serena_config,
        )
        serena_config.projects = [RegisteredProject.from_project_instance(project)]
        agent = SerenaAgent(project="matlab_wave6_test", serena_config=serena_config)
        try:
            agent.execute_task(lambda: None)
            ls = project.get_language_server_manager_or_raise().get_language_server("+pkg/oldFn.m")
            assert isinstance(ls, MatlabLanguageServer)
            assert ls._is_index_workspace_enabled() is True

            api = LspApi(agent)
            tool = agent.get_tool(RenameSymbolTool)
            editor = api._create_ls_code_editor()

            # surface conflicts with built-ins, private functions and class members
            for symbol, path, new_name, reason in (
                ("rootTarget", "rootTarget.m", "disp", "built-in|builtin"),
                ("rootTarget", "rootTarget.m", "shadowedName", "private|Step 6"),
                ("PropBox/loadobj", "PropBox.m", "customLoad", "lifecycle|loadobj|contract"),
                ("PropBox/safeStatic", "PropBox.m", "nsClash", "nsClash|namespace|shadow"),
            ):
                refusal = api.rename_symbol(symbol, path, new_name)
                assert "Cannot safely rename" in refusal and re.search(reason, refusal), refusal
            assert root_target.exists()

            # B. Legal Step 2 exact & Step 5 wildcard outranking `private/newFn.m` + `import('pkg.oldFn')` + astral UTF-16!
            pkg_res = tool.apply("oldFn", "+pkg/oldFn.m", "newFn")
            assert "Successfully renamed" in pkg_res, pkg_res
            assert not old_fn.exists()
            new_fn = pkg_dir / "newFn.m"
            assert new_fn.exists()
            assert "function y = newFn(x)" in new_fn.read_text(encoding="utf-8")
            assert "😀" in new_fn.read_text(encoding="utf-8")
            assert "import pkg.newFn" in exact_caller.read_text(encoding="utf-8")
            assert "y = newFn(a) + pkg.newFn(a);" in exact_caller.read_text(encoding="utf-8")
            assert "import('pkg.newFn');" in fn_import_caller.read_text(encoding="utf-8")
            assert "h = @pkg.newFn;" in fn_import_caller.read_text(encoding="utf-8")
            assert "y = newFn(a);" in wc_caller.read_text(encoding="utf-8")

            # C. `@MyClass` folder rename (in-classdef ctor, baseClasses, ?MyClass, fromName, external extHelper preserved)
            cls_res = api.rename_symbol("MyClass", "@MyClass/MyClass.m", "RenamedClass")
            assert "Successfully renamed" in cls_res, cls_res
            assert not at_dir.exists()
            renamed_dir = repo_root / "@RenamedClass"
            assert (renamed_dir / "RenamedClass.m").exists()
            assert (renamed_dir / "extHelper.m").exists()
            assert "function obj = RenamedClass()" in (renamed_dir / "RenamedClass.m").read_text(encoding="utf-8")
            assert "classdef SubOfMyClass < RenamedClass" in sub_cls.read_text(encoding="utf-8")
            meta_after = meta_user.read_text(encoding="utf-8")
            assert "obj = RenamedClass();" in meta_after
            assert "mc1 = ?RenamedClass;" in meta_after
            assert "meta.class.fromName('RenamedClass')" in meta_after

            # D. Inherited static external method `@RenamedClass/extHelper.m` -> `extHelperV2.m` (updates prototype + SubOfMyClass.extHelper!)
            ext_res = api.rename_symbol("extHelper", "@RenamedClass/extHelper.m", "extHelperV2")
            assert "Successfully renamed" in ext_res, ext_res
            assert not (renamed_dir / "extHelper.m").exists()
            assert (renamed_dir / "extHelperV2.m").exists()
            assert "y = extHelperV2(x)" in (renamed_dir / "RenamedClass.m").read_text(encoding="utf-8")
            assert "SubOfMyClass.extHelperV2(5)" in meta_user.read_text(encoding="utf-8")

            # E. Windows case-only `@CaseBox` -> `@caseBox`
            case_res = api.rename_symbol("CaseBox", "@CaseBox/CaseBox.m", "caseBox")
            assert "Successfully renamed" in case_res, case_res
            assert "@caseBox" in os.listdir(repo_root)
            assert "caseBox.m" in os.listdir(repo_root / "@caseBox")
            assert "o = caseBox();" in case_caller.read_text(encoding="utf-8")

            # F. Strictly-private property + atomic `get.Secret`/`set.Secret` suffix rename
            prop_res = api.rename_symbol("PropBox/Secret", "PropBox.m", "Hidden")
            assert "Successfully renamed" in prop_res, prop_res
            prop_after = prop_cls.read_text(encoding="utf-8")
            assert "Hidden = 1" in prop_after
            assert "function v = get.Hidden(obj)" in prop_after
            assert "function obj = set.Hidden(obj, v)" in prop_after
            assert "Secret" not in prop_after

            # G. Persistent variable rename (`persistent store` -> `persistent cachedVal`)
            planner = ls.get_authoritative_mutations()
            nav = ls.get_authoritative_navigation()
            snapshot, _ = nav.capture_source_view("persistCache.m")
            p_plan = planner.plan_rename(
                BoundPositionTarget(source=snapshot, position=NavigationPosition(line=1, character=16)), "cachedVal"
            )
            assert isinstance(p_plan, MutationPlan)
            editor._apply_workspace_edit_plan(ls, p_plan)
            p_after = persist_file.read_text(encoding="utf-8")
            assert "persistent cachedVal" in p_after
            assert "store" not in p_after

            # H. Unobserved external file TOCTOU caught by validatePlanFreshness
            snapshot, _ = nav.capture_source_view("toctouRename.m")
            t_plan = planner.plan_rename(
                BoundPositionTarget(source=snapshot, position=NavigationPosition(line=0, character=14)), "toctouRenameV2"
            )
            assert isinstance(t_plan, MutationPlan)
            sneaky = repo_root / "sneakyRenameCaller.m"
            sneaky.write_text("function sneakyRenameCaller()\n    toctouRename(1);\nend\n", encoding="utf-8")
            with pytest.raises(ValueError, match="Mutation plan is stale"):
                editor._apply_workspace_edit_plan(ls, t_plan)
            assert toctou_rename.exists()
            assert not (repo_root / "toctouRenameV2.m").exists()
            sneaky.unlink()
            project.ls_sync_file_system_changes()
        finally:
            agent.on_shutdown()

        # I. index_workspace=False fails closed via BOTH REPL and MCP (never falls back to stock textDocument/rename!)
        disabled_config = create_default_serena_config()
        disabled_config.ls_specific_settings = _matlab_test_ls_settings(index_workspace=False)
        disabled_project = Project(
            project_root=str(repo_root),
            project_config=ProjectConfig(
                project_name="matlab_wave6_disabled_test",
                language_servers=[LanguageServerId.MATLAB],
            ),
            serena_config=disabled_config,
        )
        disabled_config.projects = [RegisteredProject.from_project_instance(disabled_project)]
        disabled_agent = SerenaAgent(project="matlab_wave6_disabled_test", serena_config=disabled_config)
        try:
            disabled_agent.execute_task(lambda: None)
            disabled_api = LspApi(disabled_agent)
            disabled_tool = disabled_agent.get_tool(RenameSymbolTool)

            for rename in (disabled_api.rename_symbol, disabled_tool.apply):
                refusal = rename("toctouRename", "toctouRename.m", "toctouRenameV2")
                assert "Cannot safely rename" in refusal and "index_workspace" in refusal
            assert toctou_rename.exists()
        finally:
            disabled_agent.on_shutdown()


@pytest.mark.skipif(not language_server_tests_enabled(LanguageServerId.MATLAB), reason=_MATLAB_SKIP_REASON)
class TestMatlabLanguageServerDefinitionWave7:
    """Live end-to-end Wave 7 tests for semantic MATLAB find_declaration / matlab/definitionWithStatus."""

    def test_matlab_find_declaration_semantic_parity_and_no_workspace_index_mode(self, tmp_path: Path) -> None:
        import json

        from serena.agent import SerenaAgent
        from serena.config.serena_config import ProjectConfig, RegisteredProject
        from serena.repl.api.lsp_api import LspApi
        from serena.tools.symbol_tools import FindDeclarationTool

        repo_root = tmp_path / "matlab_wave7_def_repo"
        repo_root.mkdir()

        # 1. Static method class in nested package `+aa/+internal/validate.m`
        aa_internal = repo_root / "+aa" / "+internal"
        aa_internal.mkdir(parents=True)
        (aa_internal / "validate.m").write_text(
            "classdef validate\n"
            "    methods (Static)\n"
            "        function finiteRealScalar(v)\n"
            "            assert(isfinite(v));\n"
            "        end\n"
            "        function checkRange(v)\n"
            "            aa.internal.validate.finiteRealScalar(v);\n"
            "        end\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )

        # 2. `@AtWidget` folder with prototype + concrete external method + constructor + private helper
        at_dir = repo_root / "@AtWidget"
        (at_dir / "private").mkdir(parents=True)
        (at_dir / "AtWidget.m").write_text(
            "classdef AtWidget\n"
            "    properties\n"
            "        Value double = 0\n"
            "    end\n"
            "    methods\n"
            "        function obj = AtWidget(v)\n"
            "            if nargin > 0\n"
            "                obj.Value = atPrivateHelper(v);\n"
            "            end\n"
            "        end\n"
            "    end\n"
            "    methods (Static)\n"
            "        y = extHelper(x)\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )
        (at_dir / "extHelper.m").write_text(
            "function y = extHelper(x)\n    y = x + 1;\nend\n",
            encoding="utf-8",
        )
        (at_dir / "private" / "atPrivateHelper.m").write_text(
            "function y = atPrivateHelper(x)\n    y = x * 2;\nend\n",
            encoding="utf-8",
        )

        # 3. Inheritance + events + typed properties + Constant + enum + obj.step@Base()
        (repo_root / "BaseNode.m").write_text(
            "classdef BaseNode < handle\n"
            "    properties (Constant)\n"
            "        DefaultScale = 10\n"
            "    end\n"
            "    events\n"
            "        StateChanged\n"
            "    end\n"
            "    methods\n"
            "        function y = step(obj, x)\n"
            "            y = x + obj.DefaultScale;\n"
            "        end\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )
        (repo_root / "SubNode.m").write_text(
            "classdef SubNode < BaseNode\n"
            "    methods\n"
            "        function y = step(obj, x)\n"
            "            y = obj.step@BaseNode(x);\n"
            "        end\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )
        (repo_root / "HolderNode.m").write_text(
            "classdef HolderNode\n    properties\n        child (1,1) SubNode = SubNode()\n    end\nend\n",
            encoding="utf-8",
        )
        (repo_root / "SignalMode.m").write_text(
            "classdef SignalMode\n    enumeration\n        Clean, Jammed\n    end\nend\n",
            encoding="utf-8",
        )

        # 4. Packages for exact/wildcard/ambiguous import tests
        (repo_root / "+pkgA").mkdir()
        (repo_root / "+pkgB").mkdir()
        (repo_root / "+pkgA" / "compute.m").write_text("function y = compute(x)\n    y = x + 1;\nend\n", encoding="utf-8")
        (repo_root / "+pkgB" / "compute.m").write_text("function y = compute(x)\n    y = x + 2;\nend\n", encoding="utf-8")

        # 5. Symbol-less plain script
        (repo_root / "initScript.m").write_text("xInit = 42;\n", encoding="utf-8")

        # 6. Main caller exercising every Wave 7 target
        (repo_root / "runNavigation.m").write_text(
            "function runNavigation(h, u)\n"
            "    arguments\n"
            "        h (1,1) HolderNode\n"
            "        u\n"
            "    end\n"
            "    import pkgA.compute\n"
            "    aa.internal.validate.finiteRealScalar(1);\n"
            "    w = AtWidget(3);\n"
            "    y1 = AtWidget.extHelper(w.Value);\n"
            "    y2 = compute(y1);\n"
            "    y3 = h.child.step(y2);\n"
            "    s = SubNode();\n"
            "    ev = s.StateChanged;\n"
            "    c = BaseNode.DefaultScale;\n"
            "    m = SignalMode.Jammed;\n"
            "    mc = ?SubNode;\n"
            "    fh = @aa.internal.validate.finiteRealScalar;\n"
            "    initScript;\n"
            "    scriptWithLocal;\n"
            "    scriptWithLeadingSection;\n"
            '    emojiPrefix = "😀"; aa.internal.validate.finiteRealScalar(2);\n'
            "    r = SubNode();\n"
            "    r = BaseNode();\n"
            "    r.step(1);\n"
            "    u.step(1);\n"
            "    disp(ev); disp(c); disp(m); disp(mc); disp(fh); disp(y3);\n"
            "end\n"
            "function ambImportCaller()\n"
            "    import pkgA.*\n"
            "    import pkgB.*\n"
            "    compute(1);\n"
            "end\n",
            encoding="utf-8",
        )

        # 7. Script with local helper function (must ALSO support file-level SymbolKind.File fallback!)
        (repo_root / "scriptWithLocal.m").write_text(
            "xLocal = localHelper(2);\ndisp(xLocal);\nfunction y = localHelper(x)\n    y = x + 1;\nend\n",
            encoding="utf-8",
        )

        # 7b. Script beginning with a leading `%%` section (must return SymbolKind.File, NOT Module!)
        (repo_root / "scriptWithLeadingSection.m").write_text(
            "%% Leading Section\nxSec = 7;\ndisp(xSec);\n",
            encoding="utf-8",
        )

        # 8. External MATLAB superclass test file
        (repo_root / "TestExternalBase.m").write_text(
            "classdef TestExternalBase < matlab.unittest.TestCase\n"
            "    methods (Test)\n"
            "        function checkExternal(testCase)\n"
            "            testCase.verifyEqual(1, 1);\n"
            "        end\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )

        def _assert_wave7_on_agent(agent: SerenaAgent) -> None:
            api = LspApi(agent)
            tool = agent.get_tool(FindDeclarationTool)

            ls = agent.get_active_project_or_raise().get_language_server_manager_or_raise().get_language_server("runNavigation.m")
            assert isinstance(ls, MatlabLanguageServer)

            # A. Static method call -> exact Method symbol (NOT enclosing Class!)
            static_sym = api.find_declaration("runNavigation.m", r"aa\.internal\.validate\.(finiteRealScalar)\(1\)").symbol
            assert static_sym.get_name_path() == "validate/finiteRealScalar"
            assert static_sym.symbol_kind == SymbolKind.Method

            # B. `@AtWidget.extHelper` -> concrete `@AtWidget/extHelper.m` (NOT prototype in AtWidget.m)
            at_method = api.find_declaration("runNavigation.m", r"AtWidget\.(extHelper)\(w\.Value\)").symbol
            assert at_method.get_name_path() == "extHelper"
            assert at_method.relative_path is not None and at_method.relative_path.replace("\\", "/") == "@AtWidget/extHelper.m"

            # C. Cursor on prototype in `@AtWidget/AtWidget.m` -> concrete `@AtWidget/extHelper.m`
            proto_jump = api.find_declaration("@AtWidget/AtWidget.m", r"y = (extHelper)\(x\)").symbol
            assert proto_jump.relative_path is not None and proto_jump.relative_path.replace("\\", "/") == "@AtWidget/extHelper.m"

            # D. Constructor usage `w = AtWidget(3)` -> `classdef AtWidget`; constructor declaration -> constructor itself
            cls_sym = api.find_declaration("runNavigation.m", r"w = (AtWidget)\(3\)").symbol
            assert cls_sym.get_name_path() == "AtWidget"
            assert cls_sym.symbol_kind == SymbolKind.Class
            ctor_self = api.find_declaration("@AtWidget/AtWidget.m", r"function obj = (AtWidget)\(v\)").symbol
            assert ctor_self.get_name_path() == "AtWidget/AtWidget"

            # E. `@AtWidget/private/atPrivateHelper.m` resolved from `@AtWidget/AtWidget.m`
            priv_sym = api.find_declaration("@AtWidget/AtWidget.m", r"obj\.Value = (atPrivateHelper)\(v\)").symbol
            assert priv_sym.get_name_path() == "atPrivateHelper"
            assert priv_sym.relative_path is not None and priv_sym.relative_path.replace("\\", "/") == "@AtWidget/private/atPrivateHelper.m"

            # F. Exact import (`compute(y1)`) AND cursor on `import pkgA.compute` line
            imp_call = api.find_declaration("runNavigation.m", r"y2 = (compute)\(y1\)").symbol
            assert imp_call.relative_path is not None and imp_call.relative_path.replace("\\", "/") == "+pkgA/compute.m"
            imp_line = api.find_declaration("runNavigation.m", r"import pkgA\.(compute)").symbol
            assert imp_line.relative_path is not None and imp_line.relative_path.replace("\\", "/") == "+pkgA/compute.m"

            # G. Chained arguments type + typed property `h.child.step(y2)` -> `SubNode/step`
            chained = api.find_declaration("runNavigation.m", r"h\.child\.(step)\(y2\)").symbol
            assert chained.get_name_path() == "SubNode/step"

            # H. Explicit superclass dispatch `obj.step@BaseNode(x)` -> `BaseNode/step` and `classdef BaseNode`
            super_m = api.find_declaration("SubNode.m", r"obj\.(step)@BaseNode\(x\)").symbol
            assert super_m.get_name_path() == "BaseNode/step"
            super_c = api.find_declaration("SubNode.m", r"obj\.step@(BaseNode)\(x\)").symbol
            assert super_c.get_name_path() == "BaseNode"
            assert super_c.symbol_kind == SymbolKind.Class

            # I. Single-assignment constructor + inherited event `s.StateChanged` -> `BaseNode/StateChanged` (Event)
            ev_sym = api.find_declaration("runNavigation.m", r"ev = s\.(StateChanged);").symbol
            assert ev_sym.get_name_path() == "BaseNode/StateChanged"
            assert ev_sym.symbol_kind == SymbolKind.Event

            # J. Constant property, enum member, meta-class `?SubNode`, named handle `@aa.internal.validate.finiteRealScalar`
            const_sym = api.find_declaration("runNavigation.m", r"BaseNode\.(DefaultScale)").symbol
            assert const_sym.get_name_path() == "BaseNode/DefaultScale"
            enum_sym = api.find_declaration("runNavigation.m", r"SignalMode\.(Jammed)").symbol
            assert enum_sym.get_name_path() == "SignalMode/Jammed"
            meta_sym = api.find_declaration("runNavigation.m", r"mc = \?(SubNode);").symbol
            assert meta_sym.get_name_path() == "SubNode"
            handle_sym = api.find_declaration("runNavigation.m", r"@aa\.internal\.validate\.(finiteRealScalar);").symbol
            assert handle_sym.get_name_path() == "validate/finiteRealScalar"

            # K. Plain scripts (`initScript` symbol-less AND `scriptWithLocal` with local fn) -> SymbolKind.File;
            #    in-script variable `xLocal` MUST NOT be turned into a File symbol; non-BMP emoji col converts to UTF-16!
            script_json = json.loads(tool.apply(relative_path="runNavigation.m", regex=r"    (initScript);", include_body=True))
            assert script_json["name_path"] == "initScript"
            assert script_json["kind"] == "File"
            assert "xInit = 42;" in script_json["body"]

            script_local_sym = api.find_declaration("runNavigation.m", r"    (scriptWithLocal);", include_body=True).symbol
            assert script_local_sym.get_name_path() == "scriptWithLocal"
            assert script_local_sym.symbol_kind == SymbolKind.File

            script_sec_sym = api.find_declaration("runNavigation.m", r"    (scriptWithLeadingSection);", include_body=True).symbol
            assert script_sec_sym.get_name_path() == "scriptWithLeadingSection"
            assert script_sec_sym.symbol_kind == SymbolKind.File
            assert "%% Leading Section" in (script_sec_sym.body or "")

            xlocal_sym = api.find_declaration("scriptWithLocal.m", r"disp\((xLocal)\)").symbol
            assert xlocal_sym.name == "xLocal"
            assert xlocal_sym.symbol_kind == SymbolKind.Variable
            assert xlocal_sym.location.line == 0

            emoji_sym = api.find_declaration("runNavigation.m", r'"😀"; aa\.internal\.validate\.(finiteRealScalar)\(2\)').symbol
            assert emoji_sym.get_name_path() == "validate/finiteRealScalar"
            assert emoji_sym.symbol_kind == SymbolKind.Method

            # L. Categorized ValueError on untyped receiver, reassigned receiver, ambiguous wildcard, and external MATLAB targets
            with pytest.raises(ValueError, match=r"\(unsupported\)"):
                api.find_declaration("runNavigation.m", r"u\.(step)\(1\)")
            with pytest.raises(ValueError, match=r"\(unsupported\)"):
                api.find_declaration("runNavigation.m", r"r\.(step)\(1\)")
            with pytest.raises(ValueError, match=r"\(ambiguous\)"):
                api.find_declaration("runNavigation.m", r"    (compute)\(1\);")
            with pytest.raises(ValueError, match=r"TestCase.*outside the repository"):
                api.find_declaration("TestExternalBase.m", r"matlab\.unittest\.(TestCase)")
            with pytest.raises(ValueError, match=r"verifyEqual.*outside the repository"):
                api.find_declaration("TestExternalBase.m", r"testCase\.(verifyEqual)\(1, 1\)")

        # Run BOTH with index_workspace=True AND index_workspace=False (verifying targeted on-demand mode!)
        for idx_enabled, proj_name in [(True, "matlab_wave7_def_on"), (False, "matlab_wave7_def_off")]:
            cfg = create_default_serena_config()
            cfg.ls_specific_settings = _matlab_test_ls_settings(index_workspace=idx_enabled)
            proj = Project(
                project_root=str(repo_root),
                project_config=ProjectConfig(
                    project_name=proj_name,
                    language_servers=[LanguageServerId.MATLAB],
                ),
                serena_config=cfg,
            )
            cfg.projects = [RegisteredProject.from_project_instance(proj)]
            agent = SerenaAgent(project=proj_name, serena_config=cfg)
            try:
                agent.execute_task(lambda: None)
                _assert_wave7_on_agent(agent)
            finally:
                agent.on_shutdown()


@pytest.mark.skipif(not language_server_tests_enabled(LanguageServerId.MATLAB), reason=_MATLAB_SKIP_REASON)
class TestMatlabLanguageServerWave8:
    @pytest.mark.matlab
    def test_wave8_hierarchy_diagnostics_overview_and_hover_end_to_end(self, tmp_path: Path) -> None:
        """
        End-to-end live MATLAB R2026b verification of Wave 8a, 8b, and 8c:
        - Wave 8a: hierarchical `classdef` excludes synthetic `methods (...)`, `properties (...)`, and
          `enumeration` pseudo-symbols; diagnostics inside a `classdef` method body attribute to
          `ClassName/methodName` (never `ClassName/methods (...)`) across `get_diagnostics_for_file`
          and `get_diagnostics_for_symbol(..., check_symbol_references=True)`; default `depth=-1`
          `get_symbols_overview` on `.m` expands immediate `Method`/`Constructor` children while
          excluding low-level properties/events/enums and deeper nested functions.
        - Wave 8b: `find_symbol(..., include_info=True)`, `find_implementations(..., include_info=True)`,
          and in-repo `find_declaration(..., include_info=True)` return rich MATLAB hover Markdown
          (headers, `~` placeholders, `arguments` blocks, attributes, `%` help).
        - Wave 8c: external `find_declaration(..., include_info=True)` on `matlab.unittest.TestCase` and
          `testCase.verifyEqual(...)` preserves the base `ValueError` message and appends real MATLAB help.
        """
        import json

        from serena.agent import SerenaAgent
        from serena.config.serena_config import ProjectConfig, RegisteredProject
        from serena.project import Project
        from serena.repl.api.lsp_api import LspApi
        from serena.tools import (
            FindDeclarationTool,
            FindImplementationsTool,
            FindSymbolTool,
            GetDiagnosticsForFileTool,
            GetDiagnosticsForSymbolTool,
            GetSymbolsOverviewTool,
        )

        repo_root = tmp_path / "matlab_wave8_repo"
        repo_root.mkdir()
        (repo_root / "+pkg").mkdir()

        # 1. Package function with duplicate ~ input placeholders, arguments block, and % help
        (repo_root / "+pkg" / "scaleSignal.m").write_text(
            "function [scaled, gainUsed] = scaleSignal(~, x, ~, gain)\n"
            "%SCALESIGNAL Scale input signal vector by gain.\n"
            "    arguments\n"
            "        ~\n"
            "        x (1, :) double\n"
            "        ~\n"
            "        gain (1, 1) double = 2.0\n"
            "    end\n"
            "    scaled = x .* gain;\n"
            "    gainUsed = gain;\n"
            "end\n",
            encoding="utf-8",
        )

        # 2. Abstract base + concrete subclass with properties, enumeration, events, nested helper,
        #    and an intentional mlint diagnostic inside `SubProcessor.process` referencing `pkg.scaleSignal`!
        (repo_root / "BaseProcessor.m").write_text(
            "classdef (Abstract) BaseProcessor < handle\n"
            "%BASEPROCESSOR Abstract signal processor interface.\n"
            "    methods (Abstract)\n"
            "        y = process(obj, x)\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )

        (repo_root / "SubProcessor.m").write_text(
            "classdef SubProcessor < BaseProcessor\n"
            "%SUBPROCESSOR Concrete processor implementation.\n"
            "    properties (Constant)\n"
            "        DefaultGain (1, 1) double = 3.0\n"
            "    end\n"
            "    events\n"
            "        Processed\n"
            "    end\n"
            "    methods\n"
            "        function obj = SubProcessor()\n"
            "        %SUBPROCESSOR Construct processor.\n"
            "        end\n"
            "        function y = process(obj, x)\n"
            "        %PROCESS Apply calibrated scaling.\n"
            "            unusedInMethod = 123;\n"
            "            [y, ~] = pkg.scaleSignal(0, x, 0, obj.DefaultGain);\n"
            "            y = innerClamp(y);\n"
            "            function out = innerClamp(v)\n"
            "                out = v;\n"
            "            end\n"
            "        end\n"
            "    end\n"
            "end\n"
            "\n"
            "function z = fileLocalUtil(a)\n"
            "%FILELOCALUTIL Local helper in SubProcessor.m.\n"
            "    z = a;\n"
            "end\n",
            encoding="utf-8",
        )

        # 3. External matlab.unittest.TestCase usage file
        (repo_root / "TestProcessor.m").write_text(
            "classdef TestProcessor < matlab.unittest.TestCase\n"
            "    methods (Test)\n"
            "        function testScale(testCase)\n"
            "            p = SubProcessor();\n"
            "            y = p.process([1, 2]);\n"
            "            testCase.verifyEqual(y, [3, 6]);\n"
            "        end\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )

        cfg = create_default_serena_config()
        cfg.symbol_info_budget = 10.0
        cfg.ls_specific_settings = _matlab_test_ls_settings(index_workspace=True)
        proj = Project(
            project_root=str(repo_root),
            project_config=ProjectConfig(
                project_name="matlab_wave8_live",
                language_servers=[LanguageServerId.MATLAB],
                included_optional_tools=["get_diagnostics_for_symbol"],
            ),
            serena_config=cfg,
        )
        cfg.projects = [RegisteredProject.from_project_instance(proj)]
        agent = SerenaAgent(project="matlab_wave8_live", serena_config=cfg)
        try:
            agent.execute_task(lambda: None)
            api = LspApi(agent)
            overview_tool = agent.get_tool(GetSymbolsOverviewTool)
            find_sym_tool = agent.get_tool(FindSymbolTool)
            find_impl_tool = agent.get_tool(FindImplementationsTool)
            find_decl_tool = agent.get_tool(FindDeclarationTool)
            diag_file_tool = agent.get_tool(GetDiagnosticsForFileTool)
            diag_sym_tool = agent.get_tool(GetDiagnosticsForSymbolTool)

            # --- Wave 8a: Overview default depth=1 on .m & zero synthetic block pseudo-symbols ---
            overview_json = json.loads(overview_tool.apply("SubProcessor.m"))
            assert "Class" in overview_json and isinstance(overview_json["Class"], list) and len(overview_json["Class"]) == 1
            assert "SubProcessor" in overview_json["Class"][0]
            sub_children = overview_json["Class"][0]["SubProcessor"]
            assert "Method" in sub_children and "process" in sub_children["Method"]
            assert "Function" in overview_json and "fileLocalUtil" in overview_json["Function"]
            raw_overview_str = json.dumps(overview_json)
            for forbidden in ("methods", "properties", "enumeration", "DefaultGain", "Processed", "innerClamp"):
                assert forbidden not in raw_overview_str, f"Unexpected {forbidden!r} in depth=1 overview: {raw_overview_str}"

            # --- Wave 8a: Method-body diagnostic maps to SubProcessor/process (NEVER SubProcessor/methods*) ---
            file_diags = json.loads(diag_file_tool.apply("SubProcessor.m"))
            assert "SubProcessor.m" in file_diags
            all_owner_paths = {owner_path for sev_group in file_diags["SubProcessor.m"].values() for owner_path in sev_group}
            assert "SubProcessor/process" in all_owner_paths, all_owner_paths
            assert not any("methods" in p.lower() for p in all_owner_paths), all_owner_paths

            # Cross-file reference diagnostics on `scaleSignal` rolls up caller diagnostic under `SubProcessor/process`!
            ref_diags = json.loads(
                diag_sym_tool.apply(
                    name_path="scaleSignal",
                    reference_file="+pkg/scaleSignal.m",
                    check_symbol_references=True,
                )
            )
            assert "SubProcessor.m" in ref_diags, ref_diags
            ref_owner_paths = {owner_path for sev_group in ref_diags["SubProcessor.m"].values() for owner_path in sev_group}
            assert "SubProcessor/process" in ref_owner_paths, ref_owner_paths
            assert not any("methods" in p.lower() for p in ref_owner_paths), ref_owner_paths

            # --- Wave 8b: Live include_info=True across find_symbol, find_implementations, and in-repo find_declaration ---
            sym_res = json.loads(
                find_sym_tool.apply(name_path_pattern="scaleSignal", relative_path="+pkg/scaleSignal.m", include_info=True)
            )
            assert len(sym_res) == 1
            scale_info = sym_res[0].get("info", "")
            assert "function [scaled, gainUsed] = scaleSignal(~, x, ~, gain)" in scale_info
            assert "arguments" in scale_info
            assert "SCALESIGNAL Scale input signal vector by gain." in scale_info

            impl_res = json.loads(
                find_impl_tool.apply(name_path="BaseProcessor/process", relative_path="BaseProcessor.m", include_info=True)
            )
            assert len(impl_res) == 1
            assert impl_res[0]["name_path"] == "SubProcessor/process"
            assert "PROCESS Apply calibrated scaling." in impl_res[0].get("info", "")

            decl_res = json.loads(
                find_decl_tool.apply(
                    relative_path="SubProcessor.m",
                    regex=r"pkg\.(scaleSignal)\(0, x",
                    include_info=True,
                )
            )
            assert decl_res["name_path"] == "scaleSignal"
            assert "SCALESIGNAL Scale input signal vector by gain." in decl_res.get("info", "")

            # --- Wave 8c: External find_declaration(..., include_info=True) preserves ValueError + appends MATLAB help ---
            with pytest.raises(ValueError) as exc_tc:
                api.find_declaration("TestProcessor.m", r"matlab\.unittest\.(TestCase)", include_info=True)
            tc_msg = str(exc_tc.value)
            assert "outside the repository" in tc_msg
            assert "\n\nInfo:\n" in tc_msg
            assert "TestCase" in tc_msg.split("\n\nInfo:\n", 1)[1]

            with pytest.raises(ValueError) as exc_ve:
                api.find_declaration("TestProcessor.m", r"testCase\.(verifyEqual)\(y", include_info=True)
            ve_msg = str(exc_ve.value)
            assert "outside the repository" in ve_msg
            assert "\n\nInfo:\n" in ve_msg
            assert "verifyEqual" in ve_msg.split("\n\nInfo:\n", 1)[1]
        finally:
            agent.on_shutdown()


@pytest.mark.skipif(not language_server_tests_enabled(LanguageServerId.MATLAB), reason=_MATLAB_SKIP_REASON)
class TestMatlabLanguageServerWave9a:
    @pytest.mark.matlab
    def test_matlab_wave9a_field_path_usages_live(self, tmp_path: Path) -> None:
        """
        Live end-to-end Wave 9a test against MATLAB LS + local MATLAB:
          1. Clean cross-file struct flow (defaultConfig -> pipeline -> estimateCfo + local literal-key helper `getField` + `isfield`)
             returns `complete` across producers, readers, and existence_checks.
          2. Value-version isolation: copy + overwrite (`alt = cfg; alt.channel.cfoMax = 999`) and disjoint struct (`other.channel.cfoMax`)
             do not pollute `cfg.channel.cfoMax`, while `validateCfg` return replacement is tracked.
          3. Dynamic introspection (`fieldnames` / `.()`) downgrades `readers` and `existence_checks` to `partial`
             while keeping `producers` `complete`.
          4. Class instance property (`obj.cfoMax`) returns `unsupported`.
        """
        import json

        from serena.agent import SerenaAgent
        from serena.config.serena_config import ProjectConfig, RegisteredProject
        from serena.project import Project
        from serena.repl.api.lsp_api import LspApi
        from serena.tools import FindFieldPathUsagesTool
        from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
        from solidlsp.ls_config import LanguageServerId
        from test.conftest import create_default_serena_config

        repo_root = tmp_path / "matlab_wave9a_live"
        (repo_root / "+cfg").mkdir(parents=True)
        (repo_root / "+proc").mkdir(parents=True)

        (repo_root / "+cfg" / "defaultConfig.m").write_text(
            "function c = defaultConfig()\n    c = struct();\n    c.channel.cfoMax = 100;\n    c.channel.snrDb = 15;\nend\n",
            encoding="utf-8",
        )
        (repo_root / "+proc" / "estimateCfo.m").write_text(
            "function y = estimateCfo(c)\n"
            "    if isfield(c.channel, 'cfoMax')\n"
            "        lim = c.channel.cfoMax;\n"
            "    else\n"
            "        lim = getField(c.channel, 'cfoMax', 50);\n"
            "    end\n"
            "    snr = c.channel.snrDb;\n"
            "    y = lim + snr;\n"
            "end\n"
            "\n"
            "function v = getField(s, key, defaultVal)\n"
            "    if isfield(s, key)\n"
            "        v = s.(key);\n"
            "    else\n"
            "        v = defaultVal;\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )
        (repo_root / "+proc" / "validateCfg.m").write_text(
            "function out = validateCfg(in)\n"
            "    out = in;\n"
            "    if ~isfield(out.channel, 'cfoMax')\n"
            "        out.channel.cfoMax = 0;\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )
        (repo_root / "+proc" / "inspectDynamic.m").write_text(
            "function vals = inspectDynamic(d)\n    names = fieldnames(d.channel);\n    vals = d.channel.(names{1});\nend\n",
            encoding="utf-8",
        )
        (repo_root / "+proc" / "runPipeline.m").write_text(
            "function [y1, y2, yAlt, yOther, yDyn] = runPipeline()\n"
            "    c = cfg.defaultConfig();\n"
            "    y1 = proc.estimateCfo(c);\n"
            "    alt = c;\n"
            "    alt.channel.cfoMax = 999;\n"
            "    yAlt = alt.channel.cfoMax;\n"
            "    other.channel.cfoMax = -5;\n"
            "    yOther = other.channel.cfoMax;\n"
            "    c2 = proc.validateCfg(c);\n"
            "    y2 = c2.channel.cfoMax;\n"
            "    dyn = struct();\n"
            "    dyn.channel.gain = 2;\n"
            "    yDyn = proc.inspectDynamic(dyn);\n"
            "end\n",
            encoding="utf-8",
        )
        (repo_root / "SensorNode.m").write_text(
            "classdef SensorNode\n"
            "    properties\n"
            "        cfoMax (1, 1) double = 10\n"
            "    end\n"
            "    methods\n"
            "        function v = readMax(obj)\n"
            "            v = obj.cfoMax;\n"
            "        end\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )

        cfg_serena = create_default_serena_config()
        cfg_serena.ls_specific_settings = _matlab_test_ls_settings(index_workspace=True)
        proj = Project(
            project_root=str(repo_root),
            project_config=ProjectConfig(
                project_name="matlab_wave9a_live",
                language_servers=[LanguageServerId.MATLAB],
            ),
            serena_config=cfg_serena,
        )
        cfg_serena.projects = [RegisteredProject.from_project_instance(proj)]
        agent = SerenaAgent(project="matlab_wave9a_live", serena_config=cfg_serena)
        try:
            agent.execute_task(lambda: None)
            ls = agent.get_active_project_or_raise().get_language_server_manager_or_raise().get_language_server("+cfg/defaultConfig.m")
            assert isinstance(ls, MatlabLanguageServer)
            assert ls._is_index_workspace_enabled() is True

            api = LspApi(agent)
            assert "find_field_path_usages" in {t.get_name() for t in agent.get_exposed_tool_instances()}
            tool = agent.get_tool(FindFieldPathUsagesTool)

            # 1. Clean cross-file flow on `c.channel.cfoMax` with `getField` helper, `isfield`, copy isolation, and disjoint exclusion
            cfo_tool_out = tool.apply(
                relative_path="+proc/estimateCfo.m",
                regex=r"lim = c\.channel\.(cfoMax);",
                include_snippets=True,
            )
            assert not cfo_tool_out.startswith("WARNING:"), cfo_tool_out
            cfo_json = json.loads(cfo_tool_out)
            assert cfo_json["status"] == "complete", cfo_json
            assert cfo_json["producers"]["status"] == "complete"
            assert cfo_json["readers"]["status"] == "complete"
            assert cfo_json["existence_checks"]["status"] == "complete"

            prod_files = {p.replace("\\", "/") for p in cfo_json["producers"]["by_file"]}
            assert "+cfg/defaultConfig.m" in prod_files
            assert "+proc/runPipeline.m" not in prod_files, f"alt/other writes leaked into c.channel.cfoMax producers: {cfo_json}"

            reader_entries = [
                (path.replace("\\", "/"), entry) for path, entries in cfo_json["readers"]["by_file"].items() for entry in entries
            ]
            assert any(p == "+proc/estimateCfo.m" and e["syntax_kind"] == "dotted_read" for p, e in reader_entries)
            assert any(
                p == "+proc/estimateCfo.m" and e["syntax_kind"] == "helper_read" and (e.get("via_helper") or "").endswith("getField")
                for p, e in reader_entries
            )
            assert not any("yAlt" in (e.get("snippet") or "") or "yOther" in (e.get("snippet") or "") for _, e in reader_entries)

            check_entries = [
                (path.replace("\\", "/"), entry) for path, entries in cfo_json["existence_checks"]["by_file"].items() for entry in entries
            ]
            assert any(p == "+proc/estimateCfo.m" and e["syntax_kind"] == "isfield_literal" for p, e in check_entries)
            assert any(
                p == "+proc/estimateCfo.m"
                and e["syntax_kind"] == "helper_existence_check"
                and (e.get("via_helper") or "").endswith("getField")
                for p, e in check_entries
            )

            # select the same field through the literal key of a helper
            helper = api.find_field_path_usages("+proc/estimateCfo.m", r"getField\(c\.channel, '(cfoMax)', 50\)").result
            assert helper.query is not None
            assert helper.query.root_variable == "c"
            assert helper.query.segments == ("channel", "cfoMax")
            assert {site.context.relative_path.replace("\\", "/") for site in helper.producers} == prod_files

            # 2. Querying `c2.channel.cfoMax` after `validateCfg(c)` sees both defaultConfig AND validateCfg producers
            c2_res = api.find_field_path_usages("+proc/runPipeline.m", r"y2 = c2\.channel\.(cfoMax);").result
            assert c2_res.status == "complete"
            c2_prod_files = {o.context.relative_path.replace("\\", "/") for o in c2_res.producers}
            assert "+cfg/defaultConfig.m" in c2_prod_files
            assert "+proc/validateCfg.m" in c2_prod_files

            # 3. Dynamic introspection on `dyn.channel.gain` keeps producers complete while downgrading readers & existence_checks
            dyn_out = tool.apply("+proc/runPipeline.m", r"dyn\.channel\.(gain) = 2;")
            assert dyn_out.startswith("WARNING: Field-path results are partial"), dyn_out
            dyn_json = json.loads(dyn_out.split("\n", 1)[1])
            assert dyn_json["status"] == "partial"
            assert dyn_json["producers"]["status"] == "complete"
            assert dyn_json["readers"]["status"] == "partial"
            assert dyn_json["existence_checks"]["status"] == "partial"
            assert dyn_json["unresolved_candidates"], dyn_json

            # 4. Class instance property (`obj.cfoMax`) returns unsupported
            cls_res = api.find_field_path_usages("SensorNode.m", r"v = obj\.(cfoMax);").result
            assert cls_res.status == "unsupported"
        finally:
            agent.on_shutdown()


@pytest.mark.skipif(not language_server_tests_enabled(LanguageServerId.MATLAB), reason=_MATLAB_SKIP_REASON)
class TestMatlabLanguageServerWave10:
    @pytest.mark.matlab
    def test_matlab_wave10_outgoing_calls_live(self, tmp_path: Path) -> None:
        """
        Live end-to-end Wave 10 test against MATLAB LS + local MATLAB (including index_workspace=False):
          1. Clean depth-1 outgoing calls from a package function calling another package function,
             a static class method, local helpers, nested helpers (excluding nested body calls),
             an arguments-block validator + default-value call, and a named function handle.
          2. Hiding external callees (include_external=False) preserves status="complete" and reports
             external_callees_count; include_external=True surfaces MATLAB builtins/validators.
          3. Dynamic dispatch (eval / dynamic feval / indirect handle invocation / untyped receiver)
             downgrades status to "partial" with WARNING banner and unresolved_sites.
          4. Plain scripts work via caller_kind="script"; classdef headers return status="unsupported".
        """
        import json

        from serena.agent import SerenaAgent
        from serena.config.serena_config import ProjectConfig, RegisteredProject
        from serena.project import Project
        from serena.repl.api.lsp_api import LspApi
        from serena.tools import FindOutgoingCallsTool
        from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
        from solidlsp.ls_config import LanguageServerId
        from solidlsp.navigation import ResolvedCallSite, WorkspaceCallee
        from test.conftest import create_default_serena_config

        repo_root = tmp_path / "matlab_wave10_live"
        (repo_root / "+pkg").mkdir(parents=True)

        (repo_root / "+pkg" / "defaultGain.m").write_text(
            "function g = defaultGain()\n    g = 2.0;\nend\n",
            encoding="utf-8",
        )
        (repo_root / "+pkg" / "mathOps.m").write_text(
            "classdef mathOps\n"
            "    methods (Static)\n"
            "        function y = scale(x, g)\n"
            "            y = x .* g;\n"
            "        end\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )
        (repo_root / "+pkg" / "orchestrate.m").write_text(
            "function [y, fn] = orchestrate(x, gain)\n"
            "    arguments\n"
            "        x (1,:) double {mustBeFinite}\n"
            "        gain (1,1) double = pkg.defaultGain()\n"
            "    end\n"
            "    s1 = pkg.mathOps.scale(x, gain);\n"
            "    s2 = pkg.mathOps.scale(s1, 1.5);\n"
            "    y = localAdjust(s2);\n"
            "    y = nestedStep(y);\n"
            "    fn = @localAdjust;\n"
            "    function r = nestedStep(v)\n"
            "        r = zeros(size(v)) + v;\n"
            "    end\n"
            "end\n"
            "\n"
            "function out = localAdjust(v)\n"
            "    out = v + 1;\n"
            "end\n",
            encoding="utf-8",
        )
        (repo_root / "+pkg" / "dynamicCaller.m").write_text(
            "function y = dynamicCaller(u, dynName)\n"
            "    h = @pkg.defaultGain;\n"
            "    a = h();\n"
            "    cb = @(x) x + 1;\n"
            "    d = cb(a);\n"
            "    b = u.compute(d);\n"
            "    c = feval(dynName, b);\n"
            "    y = c;\n"
            "end\n",
            encoding="utf-8",
        )
        (repo_root / "runScript.m").write_text(
            "val = pkg.defaultGain();\n",
            encoding="utf-8",
        )

        serena_cfg = create_default_serena_config()
        serena_cfg.ls_specific_settings = _matlab_test_ls_settings(index_workspace=False)
        project = Project(
            project_root=str(repo_root),
            project_config=ProjectConfig(
                project_name="matlab_wave10_live",
                language_servers=[LanguageServerId.MATLAB],
            ),
            serena_config=serena_cfg,
        )
        serena_cfg.projects = [RegisteredProject.from_project_instance(project)]

        agent = SerenaAgent(project="matlab_wave10_live", serena_config=serena_cfg)
        try:
            agent.execute_task(lambda: None)
            ls = agent.get_active_project_or_raise().get_language_server_manager_or_raise().get_language_server("+pkg/orchestrate.m")
            assert isinstance(ls, MatlabLanguageServer)
            assert ls._is_index_workspace_enabled() is False

            api = LspApi(agent)
            assert "find_outgoing_calls" in {t.get_name() for t in agent.get_exposed_tool_instances()}
            tool = agent.get_tool(FindOutgoingCallsTool)

            # 1. Clean depth-1 outgoing calls on `pkg.orchestrate` with include_external=False
            out_no_ext = tool.apply(
                relative_path="+pkg/orchestrate.m",
                caller_kind="name",
                name_path="orchestrate",
                include_external=False,
            )
            assert not out_no_ext.startswith("WARNING:"), out_no_ext
            data = json.loads(out_no_ext)
            assert data["status"] == "complete", data
            assert data["caller"]["qualified_name"] == "pkg.orchestrate"
            assert data["external_callees_count"] >= 1
            assert "external_callees" not in data

            ws_by_qname = {c["qualified_name"]: c for c in data["workspace_callees"]}
            assert "pkg.defaultGain" in ws_by_qname, ws_by_qname
            assert "pkg.mathOps.scale" in ws_by_qname, ws_by_qname
            assert len(ws_by_qname["pkg.mathOps.scale"]["sites"]) == 2
            assert "pkg.orchestrate/localAdjust" in ws_by_qname, ws_by_qname
            assert {s["edge_kind"] for s in ws_by_qname["pkg.orchestrate/localAdjust"]["sites"]} == {
                "direct_call",
                "function_handle",
            }
            assert "pkg.orchestrate/nestedStep" in ws_by_qname, ws_by_qname

            # 2. include_external=True surfaces `mustBeFinite` (arguments_validator) and does NOT include nestedStep's `zeros`
            out_ext = json.loads(
                tool.apply(
                    relative_path="+pkg/orchestrate.m",
                    caller_kind="name",
                    name_path="orchestrate",
                    include_external=True,
                )
            )
            ext_by_name = {c["qualified_name"]: c for c in out_ext["external_callees"]}
            assert "mustBeFinite" in ext_by_name, ext_by_name
            assert any(s["edge_kind"] == "arguments_validator" for s in ext_by_name["mustBeFinite"]["sites"])
            assert "zeros" not in ext_by_name, f"Nested function callee leaked to outer caller: {ext_by_name}"

            # 3. Dynamic caller resolves captured named handle `h()` and reports partial with all 3 unresolved issues
            dyn_out = tool.apply(
                relative_path="+pkg/dynamicCaller.m",
                caller_kind="name",
                name_path="dynamicCaller",
                include_external=False,
            )
            assert dyn_out.startswith("WARNING: Outgoing-calls results are partial"), dyn_out
            dyn_data = json.loads(dyn_out.split("\n", 1)[1])
            dyn_ws = {c["qualified_name"]: c for c in dyn_data["workspace_callees"]}
            assert "pkg.defaultGain" in dyn_ws, dyn_ws
            assert {s["edge_kind"] for s in dyn_ws["pkg.defaultGain"]["sites"]} == {"direct_call", "function_handle"}
            unresolved_issues = {u["issue"] for u in dyn_data["unresolved_sites"]}
            assert {"indirect_handle_call", "untyped_receiver", "dynamic_dispatch"}.issubset(unresolved_issues), dyn_data

            # 4. Script via caller_kind="script" works; classdef header returns unsupported
            script_res = api.find_outgoing_calls(relative_path="runScript.m", caller_kind="script").result
            assert script_res.status == "complete"
            assert script_res.caller is not None and script_res.caller_kind == "script"
            assert any(
                isinstance(edge.callee, WorkspaceCallee) and edge.callee.entity.qualified_name == "pkg.defaultGain"
                for site in script_res.sites
                if isinstance(site, ResolvedCallSite)
                for edge in site.edges
            )

            cls_res = api.find_outgoing_calls(relative_path="+pkg/mathOps.m", caller_kind="name", name_path="mathOps").result
            assert cls_res.status == "unsupported"
        finally:
            agent.on_shutdown()


@pytest.mark.matlab
@pytest.mark.skipif(not language_server_tests_enabled(LanguageServerId.MATLAB), reason=_MATLAB_SKIP_REASON)
class TestMatlabLanguageServerWave11:
    """Live end-to-end Wave 11 tests: MATLAB package-qualified & @Class-unified find_symbol,
    forced fast-path vs. forced fallback equivalence, and zero unrelated documentSymbol hydration.
    """

    def test_matlab_authoritative_symbol_query_end_to_end(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import json

        from serena.agent import SerenaAgent
        from serena.config.serena_config import ProjectConfig, RegisteredProject
        from serena.project import Project
        from serena.repl.api.lsp_api import LspApi
        from serena.tools.symbol_tools import FindSymbolTool, GetSymbolsOverviewTool
        from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
        from solidlsp.ls_config import LanguageServerId
        from solidlsp.ls_types import SymbolKind
        from test.conftest import create_default_serena_config

        repo_root = tmp_path / "wave11_repo"
        (repo_root / "matlab" / "src" / "+aa" / "+scenario").mkdir(parents=True)
        (repo_root / "matlab" / "src" / "+aa" / "+internal").mkdir(parents=True)
        (repo_root / "matlab" / "tests" / "+testutil").mkdir(parents=True)
        (repo_root / "matlab" / "src" / "+pkg" / "@Widget").mkdir(parents=True)
        (repo_root / "matlab" / "src" / "+pkg" / "private").mkdir(parents=True)

        (repo_root / "matlab" / "src" / "+aa" / "+scenario" / "compile.m").write_text(
            "function out = compile(x)\n"
            "    out = buildResult(inner(x));\n"
            "    function v = inner(a)\n"
            "        v = a + 1;\n"
            "    end\n"
            "end\n"
            "\n"
            "function r = buildResult(val)\n"
            "    r = struct('value', val);\n"
            "end\n",
            encoding="utf-8",
        )
        (repo_root / "matlab" / "src" / "+aa" / "+internal" / "validate.m").write_text(
            "classdef validate\n"
            "    methods (Static)\n"
            "        function finiteRealScalar(x)\n"
            "            assert(isscalar(x) && isfinite(x));\n"
            "        end\n"
            "        function finiteRealVector(x)\n"
            "            assert(isvector(x) && all(isfinite(x)));\n"
            "        end\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )
        (repo_root / "matlab" / "tests" / "+testutil" / "typedJsonCodec.m").write_text(
            "classdef typedJsonCodec\n"
            "    methods (Static)\n"
            "        function txt = encode(s)\n"
            "            txt = encodeStruct(s);\n"
            "        end\n"
            "    end\n"
            "end\n"
            "\n"
            "function txt = encodeStruct(s)\n"
            "    txt = jsonencode(s);\n"
            "end\n",
            encoding="utf-8",
        )
        (repo_root / "matlab" / "src" / "+pkg" / "@Widget" / "Widget.m").write_text(
            "classdef Widget\n"
            "    properties\n"
            "        Prop = 1\n"
            "    end\n"
            "    methods\n"
            "        function v = get.Prop(obj)\n"
            "            v = obj.Prop;\n"
            "        end\n"
            "        function y = inlineOp(obj, x)\n"
            "            y = obj.Prop + x;\n"
            "        end\n"
            "        out = helper(obj, x)\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )
        (repo_root / "matlab" / "src" / "+pkg" / "@Widget" / "helper.m").write_text(
            "function out = helper(obj, x)\n"
            "    out = localHelper(obj.Prop + x);\n"
            "end\n"
            "\n"
            "function y = localHelper(v)\n"
            "    y = v * 2;\n"
            "end\n",
            encoding="utf-8",
        )
        (repo_root / "matlab" / "src" / "+pkg" / "@Widget" / "unprototyped.m").write_text(
            "function out = unprototyped(obj, x)\n    out = obj.Prop - x;\nend\n",
            encoding="utf-8",
        )
        (repo_root / "matlab" / "src" / "+pkg" / "private" / "secret.m").write_text(
            "function y = secret(x)\n    y = x + 42;\nend\n",
            encoding="utf-8",
        )
        (repo_root / "matlab" / "startup.m").write_text(
            "% symbol-less startup script\ndisp('ready');\n",
            encoding="utf-8",
        )

        serena_cfg = create_default_serena_config()
        serena_cfg.ls_specific_settings = _matlab_test_ls_settings(index_workspace=True)
        project = Project(
            project_root=str(repo_root),
            project_config=ProjectConfig(
                project_name="matlab_wave11_live",
                language_servers=[LanguageServerId.MATLAB],
            ),
            serena_config=serena_cfg,
        )
        serena_cfg.projects = [RegisteredProject.from_project_instance(project)]

        agent = SerenaAgent(project="matlab_wave11_live", serena_config=serena_cfg)
        try:
            agent.execute_task(lambda: None)
            ls = (
                agent.get_active_project_or_raise()
                .get_language_server_manager_or_raise()
                .get_language_server("matlab/src/+aa/+scenario/compile.m")
            )
            assert isinstance(ls, MatlabLanguageServer)
            assert ls.supports_authoritative_symbol_query() is True

            api = LspApi(agent)
            find_tool = agent.get_tool(FindSymbolTool)
            overview_tool = agent.get_tool(GetSymbolsOverviewTool)

            # 1. Authoritative matlab/querySymbols performs ZERO documentSymbol reloads for find_symbol or overview
            hydrated_files: list[str] = []
            orig_req_doc = ls.request_document_symbols

            def spy_request_document_symbols(rel_path: str, file_buffer=None):
                hydrated_files.append(rel_path.replace("\\", "/"))
                return orig_req_doc(rel_path, file_buffer)

            monkeypatch.setattr(ls, "request_document_symbols", spy_request_document_symbols)

            compile_res = json.loads(find_tool.apply("aa.scenario.compile"))
            assert len(compile_res) == 1
            assert compile_res[0]["name_path"] == "compile"
            assert compile_res[0]["qualified_name"] == "aa.scenario.compile"

            unproto_res = json.loads(find_tool.apply("pkg.Widget.unprototyped"))
            assert len(unproto_res) == 1
            assert unproto_res[0]["name_path"] == "unprototyped"
            assert unproto_res[0]["qualified_name"] == "pkg.Widget.unprototyped"

            widget_overview = json.loads(overview_tool.apply("matlab/src/+pkg/@Widget/Widget.m"))
            assert hydrated_files == [], f"Expected zero documentSymbol reloads, got {hydrated_files}"

            # 2. Canonical positive semantics: qualified names, opaque get.Prop, local `/` boundary, substring, body
            assert json.loads(find_tool.apply("aa.internal.validate.finiteRealScalar"))[0]["name_path"] == "validate/finiteRealScalar"
            assert json.loads(find_tool.apply("aa.scenario.compile/buildResult"))[0]["qualified_name"] == "aa.scenario.compile/buildResult"
            assert json.loads(find_tool.apply("testutil.typedJsonCodec.encode"))[0]["name_path"] == "typedJsonCodec/encode"
            assert json.loads(find_tool.apply("testutil.typedJsonCodec/encodeStruct"))[0]["name_path"] == "encodeStruct"
            assert json.loads(find_tool.apply("pkg.Widget.get.Prop"))[0]["name_path"] == "Widget/get.Prop"
            assert json.loads(find_tool.apply("pkg.Widget.helper/localHelper"))[0]["name_path"] == "localHelper"
            assert len(json.loads(find_tool.apply("aa.internal.validate.finite", substring_matching=True))) == 2
            assert len(json.loads(find_tool.apply("compile", include_kinds=[int(SymbolKind.Function)]))) == 1
            widget_with_body = json.loads(find_tool.apply("pkg.Widget", depth=1, include_body=True))
            assert "classdef Widget" in widget_with_body[0]["body"]
            assert "children" not in widget_with_body[0]

            # 3. Strict negative semantics: no `/` <-> `.` confusion, no private/ qualification,
            #    no legacy mixed dot/slash aliases, no synthetic File match for symbol-less startup.m
            for empty_q in (
                "aa.scenario.buildResult",
                "testutil.typedJsonCodec.encodeStruct",
                "pkg.secret",
                "aa/scenario/compile",
                "aa.internal.validate/finiteRealScalar",
                "Widget/unprototyped",
                "startup",
            ):
                assert json.loads(find_tool.apply(empty_q)) == [], f"Expected empty result for {empty_q!r}"

            # 4. Logical vs physical prototype handling
            helper_unscoped = json.loads(find_tool.apply("pkg.Widget.helper"))
            assert len(helper_unscoped) == 1
            assert helper_unscoped[0]["relative_path"].replace("\\", "/") == "matlab/src/+pkg/@Widget/helper.m"

            helper_in_classdef = json.loads(find_tool.apply("helper", relative_path="matlab/src/+pkg/@Widget/Widget.m"))
            assert len(helper_in_classdef) == 1
            assert helper_in_classdef[0]["relative_path"].replace("\\", "/") == "matlab/src/+pkg/@Widget/Widget.m"

            # 5. Unified @Widget overview includes inline, prototyped concrete helper, and unprototyped sibling
            methods = widget_overview["Class"][0]["Widget"]["Method"]
            assert "inlineOp" in methods
            assert "get.Prop" in methods
            ext_methods = {m["name"]: m["relative_path"].replace("\\", "/") for m in methods if isinstance(m, dict)}
            assert ext_methods["helper"] == "matlab/src/+pkg/@Widget/helper.m"
            assert ext_methods["unprototyped"] == "matlab/src/+pkg/@Widget/unprototyped.m"
            assert api.find_symbol("pkg.Widget", depth=1, max_matches=1).symbols[0].name == "Widget"
        finally:
            agent.on_shutdown()


@pytest.mark.skipif(not language_server_tests_enabled(LanguageServerId.MATLAB), reason=_MATLAB_SKIP_REASON)
class TestMatlabLanguageServerWave9b:
    @pytest.mark.matlab
    def test_matlab_wave9b_struct_shape_live(self, tmp_path: Path) -> None:
        """
        Live end-to-end Wave 9b test against MATLAB LS + local MATLAB:
          1. Default exposure of get_struct_shape without included_optional_tools.
          2. Complete multi-file produced/consumed shape with always vs conditional (absent branch),
             required vs optional (early return vs alwaysThrows vs &&), call-site conditionality
             across functions (optional on outer cfg vs required on inner callee param),
             shallow copyKnobs merge + consumption, row-string-array for-loop unrolling, and rmfield kill.
          3. Dynamic taint isolation (unrelated dynamic struct does not taint cfg; dynamic read on dyn
             keeps produced_status='complete' while downgrading consumed_status='partial').
          4. Class instance and projected scalar leaf both return status='unsupported'.
        """
        import json

        from serena.agent import SerenaAgent
        from serena.config.serena_config import ProjectConfig, RegisteredProject
        from serena.project import Project
        from serena.repl.api.lsp_api import LspApi
        from serena.tools import GetStructShapeTool
        from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
        from solidlsp.ls_config import LanguageServerId
        from test.conftest import create_default_serena_config

        repo_root = tmp_path / "matlab_wave9b_live"
        (repo_root / "+cfg").mkdir(parents=True)
        (repo_root / "+proc").mkdir(parents=True)

        (repo_root / "+cfg" / "makeConfig.m").write_text(
            "function c = makeConfig(mode)\n"
            "    c = struct();\n"
            "    c.waveform.sps = 4;\n"
            "    c.waveform.rrcBeta = 0.25;\n"
            "    c.channel.cfoMax = 100;\n"
            "    c.channel.tempDrop = 999;\n"
            "    c.channel = rmfield(c.channel, 'tempDrop');\n"
            "    c.jammer.tone = struct('freq', 0.1);\n"
            "    if strcmp(mode, 'targeted')\n"
            "        c.jammer.tone.jitter = 0.02;\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )
        (repo_root / "+proc" / "shapePulse.m").write_text(
            "function y = shapePulse(wf)\n    y = wf.rrcBeta * 2;\nend\n",
            encoding="utf-8",
        )
        (repo_root / "+proc" / "copyKnobs.m").write_text(
            "function dst = copyKnobs(dst, src)\n"
            "    fn = fieldnames(src);\n"
            "    for fi = 1:numel(fn)\n"
            "        if ~isfield(dst, fn{fi})\n"
            "            dst.(fn{fi}) = src.(fn{fi});\n"
            "        end\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )
        (repo_root / "+proc" / "copySelected.m").write_text(
            "function dst = copySelected(dst, src, keys)\n"
            "    for k = keys\n"
            "        key = char(k);\n"
            "        if isfield(src, key)\n"
            "            dst.(key) = src.(key);\n"
            "        end\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )
        (repo_root / "+proc" / "validateSpec.m").write_text(
            "function out = validateSpec(spec)\n"
            "    if ~isfield(spec, 'mustExist') || isempty(spec.mustExist)\n"
            "        error('Missing mustExist');\n"
            "    end\n"
            "    out = spec.mustExist;\n"
            "    if isfield(spec, 'optFlag') && spec.optFlag\n"
            "        out = out + 1;\n"
            "    end\n"
            '    for k = ["snr", "snrDb"]\n'
            "        key = char(k);\n"
            "        if isfield(spec, key)\n"
            "            out = out + spec.(key);\n"
            "        end\n"
            "    end\n"
            "    if ~isfield(spec, 'afterEarly')\n"
            "        return;\n"
            "    end\n"
            "    out = out + spec.afterEarly;\n"
            "end\n",
            encoding="utf-8",
        )
        (repo_root / "+proc" / "runPipeline.m").write_text(
            "function out = runPipeline(mode)\n"
            "    c = cfg.makeConfig(mode);\n"
            "    x = c.channel.cfoMax;\n"
            "    if c.waveform.sps ~= 1\n"
            "        x = x + proc.shapePulse(c.waveform);\n"
            "    end\n"
            "    toneCopy = struct();\n"
            "    toneCopy = proc.copyKnobs(toneCopy, c.jammer.tone);\n"
            '    toneSel = proc.copySelected(struct(), c.jammer.tone, ["freq", "jitter"]);\n'
            "    out = x + toneCopy.freq + toneSel.freq;\n"
            "    if isfield(toneCopy, 'jitter')\n"
            "        out = out + toneCopy.jitter;\n"
            "    end\n"
            "\n"
            "    spec = struct('mustExist', 1, 'snr', 5);\n"
            "    out = out + proc.validateSpec(spec);\n"
            "\n"
            "    dyn = struct('gain', 2);\n"
            "    kDyn = mode;\n"
            "    out = out + dyn.(kDyn);\n"
            "end\n",
            encoding="utf-8",
        )
        (repo_root / "SensorNode.m").write_text(
            "classdef SensorNode\n"
            "    properties\n"
            "        cfoMax (1, 1) double = 10\n"
            "    end\n"
            "    methods\n"
            "        function v = readMax(obj)\n"
            "            v = obj.cfoMax;\n"
            "        end\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )

        cfg_serena = create_default_serena_config()
        cfg_serena.ls_specific_settings = _matlab_test_ls_settings(index_workspace=True)
        proj = Project(
            project_root=str(repo_root),
            project_config=ProjectConfig(
                project_name="matlab_wave9b_live",
                language_servers=[LanguageServerId.MATLAB],
            ),
            serena_config=cfg_serena,
        )
        cfg_serena.projects = [RegisteredProject.from_project_instance(proj)]
        agent = SerenaAgent(project="matlab_wave9b_live", serena_config=cfg_serena)
        try:
            agent.execute_task(lambda: None)
            ls = agent.get_active_project_or_raise().get_language_server_manager_or_raise().get_language_server("+cfg/makeConfig.m")
            assert isinstance(ls, MatlabLanguageServer)
            assert ls.supports_struct_shape_for_server() is True

            assert "get_struct_shape" in {t.get_name() for t in agent.get_exposed_tool_instances()}
            api = LspApi(agent)
            tool = agent.get_tool(GetStructShapeTool)

            # 1. Clean complete shape on `c` in makeConfig.m (isolated from `dyn`)
            cfg_out = tool.apply(relative_path="+cfg/makeConfig.m", regex=r"function (c) = makeConfig", site_mode="sampled")
            assert not cfg_out.startswith("WARNING:"), cfg_out
            cfg_json = json.loads(cfg_out)
            assert cfg_json["status"] == "complete", cfg_json
            assert cfg_json["produced_status"] == "complete"
            assert cfg_json["consumed_status"] == "complete"

            ch_children = cfg_json["fields"]["channel"]["children"]
            assert ch_children["cfoMax"]["produced"] == "always"
            assert ch_children["cfoMax"]["consumed"] == "required"
            assert "tempDrop" not in ch_children, f"rmfield-killed field leaked into shape: {ch_children}"

            wf_children = cfg_json["fields"]["waveform"]["children"]
            assert wf_children["sps"]["produced"] == "always"
            assert wf_children["sps"]["consumed"] == "required"
            # Called under `if c.waveform.sps ~= 1`, so rrcBeta is optional on outer `c`
            assert wf_children["rrcBeta"]["produced"] == "always"
            assert wf_children["rrcBeta"]["consumed"] == "optional"

            tone_children = cfg_json["fields"]["jammer"]["children"]["tone"]["children"]
            assert tone_children["freq"]["produced"] == "always"
            assert tone_children["freq"]["consumed"] == "required"
            assert tone_children["jitter"]["produced"] == "conditional"
            assert tone_children["jitter"]["consumed"] == "optional"
            assert tone_children["jitter"]["has_existence_check"] is True

            # 2. Inner callee param `wf` in shapePulse.m sees `rrcBeta` as `required`
            wf_res = api.get_struct_shape("+proc/shapePulse.m", r"function y = shapePulse\((wf)\)", site_mode="counts").result
            assert wf_res.status == "complete"
            assert wf_res.fields["rrcBeta"].consumed == "required"

            # 3. validateSpec `spec` tests alwaysThrows enforcement (required), && guard (optional),
            #    row-string-array loop unrolling (snr/snrDb optional+checked), and early return (optional)
            spec_res = api.get_struct_shape("+proc/validateSpec.m", r"function out = validateSpec\((spec)\)", site_mode="counts").result
            assert spec_res.status == "complete", spec_res
            assert spec_res.fields["mustExist"].consumed == "required"
            assert spec_res.fields["mustExist"].has_existence_check is True
            assert spec_res.fields["optFlag"].consumed == "optional"
            assert spec_res.fields["optFlag"].has_existence_check is True
            assert spec_res.fields["snr"].consumed == "optional"
            assert spec_res.fields["snr"].has_existence_check is True
            assert spec_res.fields["snrDb"].consumed == "optional"
            assert spec_res.fields["snrDb"].has_existence_check is True
            assert spec_res.fields["afterEarly"].consumed == "optional"

            # 4. Dynamic read on `dyn` keeps produced_status='complete' while downgrading consumed_status='partial'
            dyn_out = tool.apply("+proc/runPipeline.m", r"(dyn) = struct\('gain', 2\);", site_mode="counts")
            assert dyn_out.startswith("WARNING: Struct-shape results are partial"), dyn_out
            dyn_json = json.loads(dyn_out.split("\n", 1)[1])
            assert dyn_json["produced_status"] == "complete"
            assert dyn_json["consumed_status"] == "partial"
            assert dyn_json["fields"]["gain"]["produced"] == "always"

            # 5. Class instance (`obj` in SensorNode.m) and projected scalar leaf (`c.channel.cfoMax`) return unsupported
            cls_res = api.get_struct_shape("SensorNode.m", r"function v = readMax\((obj)\)", site_mode="counts").result
            assert cls_res.status == "unsupported"
            leaf_res = api.get_struct_shape("+proc/runPipeline.m", r"x = c\.channel\.(cfoMax);", site_mode="counts").result
            assert leaf_res.status == "unsupported"
        finally:
            agent.on_shutdown()

    def test_phase2_type_hierarchy_arguments_audit_formatting_and_code_actions(self, tmp_path: Path) -> None:
        """
        Live MATLAB R2026b acceptance test for Phase 2 capabilities:
          1. LSP 3.17 type hierarchy (supertypes/subtypes + Sealed enforcement).
          2. Modern MATLAB `arguments (Output)` return-type inference for outgoing calls
             and `arguments` Name-Value struct (`Name=Value` + `struct(a=1)`) field-path / shape analysis.
          3. Opt-in `get_struct_shape(..., audit_contract=True, include_dead_writes=True)` contract audit.
          4. Transactional `format_file` (dry-run, canonical indentation, uniform CRLF preservation, no-op second pass)
             and `get_code_actions` / `apply_code_action` on live MLINT `(CAN FIX)` diagnostics.
        """
        import json

        from serena.agent import SerenaAgent
        from serena.config.serena_config import ProjectConfig, RegisteredProject
        from serena.project import Project
        from serena.repl.api.lsp_api import LspApi
        from serena.tools import GetStructShapeTool
        from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
        from solidlsp.ls_config import LanguageServerId
        from test.conftest import create_default_serena_config

        repo_root = tmp_path / "matlab_phase2_live"
        repo_root.mkdir(parents=True)

        # 1. Type hierarchy fixtures (including Sealed enforcement)
        (repo_root / "BaseModel.m").write_text(
            "classdef BaseModel < handle\n    methods\n        function y = compute(~, x)\n            y = x;\n        end\n    end\nend\n",
            encoding="utf-8",
        )
        (repo_root / "DerivedModel.m").write_text(
            "classdef DerivedModel < BaseModel\n"
            "    methods\n"
            "        function y = compute(~, x)\n"
            "            y = x * 2;\n"
            "        end\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )
        (repo_root / "SealedModel.m").write_text(
            "classdef (Sealed) SealedModel < DerivedModel\nend\n",
            encoding="utf-8",
        )
        (repo_root / "IllegalSub.m").write_text(
            "classdef IllegalSub < SealedModel\nend\n",
            encoding="utf-8",
        )

        # 2. arguments (Output) + Name-Value struct + struct(a=1) + dead-write audit fixtures
        (repo_root / "makeModel.m").write_text(
            "function m = makeModel()\n    arguments (Output)\n        m (1,1) DerivedModel\n    end\n    m = DerivedModel();\nend\n",
            encoding="utf-8",
        )
        (repo_root / "runWorkflow.m").write_text(
            "function y = runWorkflow(x)\n    m = makeModel();\n    y = m.compute(x);\nend\n",
            encoding="utf-8",
        )
        (repo_root / "runSolver.m").write_text(
            "function out = runSolver(x, opts)\n"
            "    arguments\n"
            "        x double\n"
            "        opts.Tol (1,1) double = 1e-6\n"
            "        opts.MaxIter (1,1) double = 100\n"
            "    end\n"
            "    out = x * opts.Tol + opts.MaxIter;\n"
            "end\n",
            encoding="utf-8",
        )
        (repo_root / "callSolver.m").write_text(
            "function out = callSolver(x)\n"
            "    s = struct(Tol=1e-4, UnusedKnob=99);\n"
            "    out = runSolver(x, s) + runSolver(x, Tol=1e-5);\n"
            "end\n",
            encoding="utf-8",
        )

        # 3. Formatting fixture (CRLF + broken indentation)
        messy_path = repo_root / "messy.m"
        messy_orig = b"function y = messy(x)\r\nif x > 0\r\ny = x + 1;\r\nelse\r\ny = 0;\r\nend\r\nend\r\n"
        messy_path.write_bytes(messy_orig)

        # 4. MLINT (CAN FIX) quick-fix fixture (missing semicolon NOPRT)
        lint_path = repo_root / "lintFix.m"
        lint_orig = "function y = lintFix(x)\n    y = x + 1\nend\n"
        lint_path.write_text(lint_orig, encoding="utf-8")

        cfg_serena = create_default_serena_config()
        cfg_serena.ls_specific_settings = _matlab_test_ls_settings(index_workspace=True)
        proj = Project(
            project_root=str(repo_root),
            project_config=ProjectConfig(
                project_name="matlab_phase2_live",
                language_servers=[LanguageServerId.MATLAB],
            ),
            serena_config=cfg_serena,
        )
        cfg_serena.projects = [RegisteredProject.from_project_instance(proj)]
        agent = SerenaAgent(project="matlab_phase2_live", serena_config=cfg_serena)
        try:
            agent.execute_task(lambda: None)
            ls = agent.get_active_project_or_raise().get_language_server_manager_or_raise().get_language_server("DerivedModel.m")
            assert isinstance(ls, MatlabLanguageServer)
            assert ls.supports_type_hierarchy_request_for_server() is True
            assert ls.supports_document_formatting() is True
            assert ls.supports_code_actions() is True

            # Phase 2 semantic & editing tools are exposed by default
            exposed_names = {t.get_name() for t in agent.get_exposed_tool_instances()}
            assert "find_type_hierarchy" in exposed_names
            assert "format_file" in exposed_names
            assert "get_code_actions" in exposed_names
            assert "apply_code_action" in exposed_names

            api = LspApi(agent)
            shape_tool = agent.get_tool(GetStructShapeTool)

            # 1. Type hierarchy: supertypes, subtypes, and Sealed exclusion
            supers = api.find_type_hierarchy("DerivedModel", "DerivedModel.m", direction="supertypes").symbols
            assert [s.name for s in supers] == ["BaseModel"], [s.name for s in supers]

            subs = api.find_type_hierarchy("DerivedModel", "DerivedModel.m", direction="subtypes").symbols
            assert [s.name for s in subs] == ["SealedModel"], [s.name for s in subs]

            sealed_subs = api.find_type_hierarchy("SealedModel", "SealedModel.m", direction="subtypes").symbols
            assert sealed_subs == [], [s.name for s in sealed_subs]

            # 2. arguments (Output) return-type inference for outgoing calls
            from solidlsp.navigation import ResolvedCallSite, WorkspaceCallee

            outgoing = api.find_outgoing_calls(relative_path="runWorkflow.m", caller_kind="name", name_path="runWorkflow").result
            callee_names = {
                edge.callee.entity.name_path
                for site in outgoing.sites
                if isinstance(site, ResolvedCallSite)
                for edge in site.edges
                if isinstance(edge.callee, WorkspaceCallee)
            }
            assert "makeModel" in callee_names, callee_names
            assert "DerivedModel/compute" in callee_names, callee_names

            # 3. arguments Name-Value struct + struct(a=1) + opt-in contract audit
            opts_out_default = shape_tool.apply("runSolver.m", r"function out = runSolver\(x, (opts)\)", site_mode="counts")
            opts_json_default = json.loads(opts_out_default)
            assert opts_json_default["status"] == "complete", opts_json_default
            assert "Tol" in opts_json_default["fields"]
            assert "MaxIter" in opts_json_default["fields"]
            assert "contract_audit" not in opts_json_default

            caller_out_audit = shape_tool.apply(
                "callSolver.m",
                r"(s) = struct\(",
                site_mode="counts",
                audit_contract=True,
                include_dead_writes=True,
            )
            caller_json_audit = json.loads(caller_out_audit)
            assert caller_json_audit["status"] == "complete", caller_json_audit
            audit = caller_json_audit["contract_audit"]
            assert any(f["kind"] == "dead_write" and f["path"] == "UnusedKnob" for f in audit["findings"]), audit

            # 4. Canonical MATLAB formatting: dry-run, apply with CRLF preservation, zero-write no-op
            fmt_dry = api.format_file("messy.m", dry_run=True).result
            assert fmt_dry.changed is True
            assert fmt_dry.dry_run is True
            assert fmt_dry.diff
            assert messy_path.read_bytes() == messy_orig

            fmt_applied = api.format_file("messy.m", dry_run=False).result
            assert fmt_applied.changed is True
            assert fmt_applied.dry_run is False
            formatted_bytes = messy_path.read_bytes()
            assert b"\r\n" in formatted_bytes
            assert b"\n" not in formatted_bytes.replace(b"\r\n", b""), f"Mixed line endings after format: {formatted_bytes!r}"
            assert b"    y = x + 1;\r\n" in formatted_bytes, formatted_bytes
            assert b"    y = 0;\r\n" in formatted_bytes, formatted_bytes

            fmt_noop = api.format_file("messy.m", dry_run=False).result
            assert fmt_noop.changed is False
            assert fmt_noop.num_edits == 0

            # 5. Live MLINT pull-diagnostics quick-fix via get_code_actions + apply_code_action
            actions = api.get_code_actions("lintFix.m", start_line=1, end_line=1).actions
            applicable = [a for a in actions if a.is_applicable_edit]
            assert applicable, f"Expected an applicable MLINT quick-fix for missing semicolon, got: {actions}"
            chosen = applicable[0]

            ca_dry = api.apply_code_action("lintFix.m", action_id=chosen.action_id, start_line=1, end_line=1, dry_run=True).result
            assert ca_dry.changed is True
            assert ca_dry.dry_run is True
            assert lint_path.read_text(encoding="utf-8") == lint_orig

            ca_applied = api.apply_code_action("lintFix.m", action_id=chosen.action_id, start_line=1, end_line=1, dry_run=False).result
            assert ca_applied.changed is True
            assert ca_applied.dry_run is False
            fixed_text = lint_path.read_text(encoding="utf-8")
            assert "y = x + 1;" in fixed_text, fixed_text
        finally:
            agent.on_shutdown()

    def test_matlab_find_impacted_tests_live(self, tmp_path: Path) -> None:
        from serena.agent import SerenaAgent
        from serena.config.serena_config import ProjectConfig, RegisteredProject
        from serena.repl.api.lsp_api import IncompleteCoverageError, LspApi

        repo_root = tmp_path / "matlab_phase3_impact_live"
        repo_root.mkdir()

        # 1. Clean multi-hop call chain -> WrapperTest.m (complete) + unrelated OtherTest.m
        (repo_root / "helper.m").write_text("function y = helper(x)\n    y = x + 1;\nend\n", encoding="utf-8")
        (repo_root / "wrapper.m").write_text("function y = wrapper(x)\n    y = helper(x) * 2;\nend\n", encoding="utf-8")
        (repo_root / "WrapperTest.m").write_text(
            "classdef WrapperTest < matlab.unittest.TestCase\n"
            "    methods (Test)\n"
            "        function testWrapper(testCase)\n"
            "            testCase.verifyEqual(wrapper(2), 6);\n"
            "        end\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )
        (repo_root / "OtherTest.m").write_text(
            "classdef OtherTest < matlab.unittest.TestCase\n"
            "    methods (Test)\n"
            "        function testUnrelated(testCase)\n"
            "            testCase.verifyEqual(1 + 1, 2);\n"
            "        end\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )

        # 2. Untyped instance method call chain -> must report partial + refuse require_complete=True
        (repo_root / "Worker.m").write_text(
            "classdef Worker\n    methods\n        function y = compute(obj, x)\n            y = x + 1;\n        end\n    end\nend\n",
            encoding="utf-8",
        )
        (repo_root / "untypedRunner.m").write_text(
            "function y = untypedRunner(w, x)\n    y = w.compute(x);\nend\n",
            encoding="utf-8",
        )
        (repo_root / "RunnerTest.m").write_text(
            "classdef RunnerTest < matlab.unittest.TestCase\n"
            "    methods (Test)\n"
            "        function testRunner(testCase)\n"
            "            testCase.verifyEqual(untypedRunner(Worker(), 2), 3);\n"
            "        end\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )

        cfg_serena = create_default_serena_config()
        cfg_serena.ls_specific_settings = _matlab_test_ls_settings(index_workspace=True)
        proj = Project(
            project_root=str(repo_root),
            project_config=ProjectConfig(
                project_name="matlab_phase3_impact_live",
                language_servers=[LanguageServerId.MATLAB],
            ),
            serena_config=cfg_serena,
        )
        cfg_serena.projects = [RegisteredProject.from_project_instance(proj)]
        agent = SerenaAgent(project="matlab_phase3_impact_live", serena_config=cfg_serena)
        try:
            agent.execute_task(lambda: None)
            exposed_names = {t.get_name() for t in agent.get_exposed_tool_instances()}
            assert "find_impacted_tests" in exposed_names

            api = LspApi(agent)

            # Complete multi-hop selection
            complete = api.find_impacted_tests(relative_paths=["helper.m"], require_complete=True).result
            assert complete.status == "complete", complete
            assert [(t.relative_path, t.test_symbol, t.test_kind, t.distance) for t in complete.impacted_tests] == [
                ("WrapperTest.m", "WrapperTest/testWrapper", "unittest_method", 2)
            ], complete
            assert (
                complete.suggested_command == "matlab -batch \"assertSuccess(runtests('WrapperTest.m', 'ProcedureName', 'testWrapper'))\""
            )

            # Sole public MATLAB instance method seed -> unsupported (dynamic receivers) + require_complete refusal
            unsup = api.find_impacted_tests(relative_paths=["Worker.m"], name_paths=["Worker/compute"]).result
            assert unsup.status == "unsupported", unsup
            assert any(g.kind == "unsupported_symbol" for g in unsup.frontier_gaps), unsup
            with pytest.raises(IncompleteCoverageError):
                api.find_impacted_tests(relative_paths=["Worker.m"], name_paths=["Worker/compute"], require_complete=True)

            # Whole class file Worker.m -> partial (finds RunnerTest via Worker() while flagging Worker/compute gap)
            partial = api.find_impacted_tests(relative_paths=["Worker.m"]).result
            assert partial.status == "partial", partial
            assert any(t.relative_path == "RunnerTest.m" and t.test_symbol == "RunnerTest/testRunner" for t in partial.impacted_tests), (
                partial
            )
            assert any(g.kind == "unsupported_symbol" and "Worker/compute" in g.symbol for g in partial.frontier_gaps), partial
            with pytest.raises(IncompleteCoverageError):
                api.find_impacted_tests(relative_paths=["Worker.m"], require_complete=True)
        finally:
            agent.on_shutdown()

    def test_matlab_builtin_find_declaration_and_hover_live(self, tmp_path: Path) -> None:
        """Live MATLAB check that built-in declarations report external built-ins with MATLAB help info."""
        from serena.agent import SerenaAgent
        from serena.config.serena_config import ProjectConfig, RegisteredProject
        from serena.repl.api.lsp_api import LspApi

        repo_root = tmp_path / "matlab_builtin_decl_live"
        repo_root.mkdir()
        (repo_root / "demo.m").write_text(
            "function y = demo(x, obj)\n"
            "    arguments\n"
            "        x (1,1) double\n"
            "        obj (1,1) sin\n"
            "    end\n"
            "    y = sin(x);\n"
            "    f = @cos;\n"
            "    s = sin.foo(x);\n"
            "end\n"
            "function y = shadowParam(sin)\n"
            "    y = sin(1);\n"
            "end\n",
            encoding="utf-8",
        )

        cfg_serena = create_default_serena_config()
        cfg_serena.ls_specific_settings = _matlab_test_ls_settings(index_workspace=True)
        proj = Project(
            project_root=str(repo_root),
            project_config=ProjectConfig(
                project_name="matlab_builtin_decl_live",
                language_servers=[LanguageServerId.MATLAB],
            ),
            serena_config=cfg_serena,
        )
        cfg_serena.projects = [RegisteredProject.from_project_instance(proj)]
        agent = SerenaAgent(project="matlab_builtin_decl_live", serena_config=cfg_serena)
        try:
            agent.execute_task(lambda: None)
            api = LspApi(agent)

            with pytest.raises(ValueError) as sin_exc:
                api.find_declaration("demo.m", r"y = (sin)\(x\);", include_info=True)
            sin_msg = str(sin_exc.value)
            assert "Symbol 'sin' is declared outside the repository (external MATLAB built-in)." in sin_msg, sin_msg
            assert "\n\nInfo:\n" in sin_msg, sin_msg
            assert "external builtin — sin" in sin_msg, sin_msg
            assert "sine" in sin_msg.lower(), sin_msg

            with pytest.raises(ValueError) as cos_exc:
                api.find_declaration("demo.m", r"f = @(cos);", include_info=True)
            cos_msg = str(cos_exc.value)
            assert "Symbol 'cos' is declared outside the repository (external MATLAB built-in)." in cos_msg, cos_msg
            assert "\n\nInfo:\n" in cos_msg, cos_msg
            assert "cosine" in cos_msg.lower(), cos_msg

            # Built-in class metadata in arguments type annotation stays metadata class, while built-in function stays not_found
            with pytest.raises(ValueError) as double_exc:
                api.find_declaration("demo.m", r"x \(1,1\) (double)", include_info=True)
            assert "external MATLAB metadata class" in str(double_exc.value), str(double_exc.value)

            with pytest.raises(ValueError) as type_sin_exc:
                api.find_declaration("demo.m", r"obj \(1,1\) (sin)", include_info=True)
            assert "No symbol declaration found" in str(type_sin_exc.value), str(type_sin_exc.value)

            # Dotted prefix `sin` in `sin.foo(x)` must not falsely resolve to bare built-in `sin`
            with pytest.raises(ValueError) as dotted_sin_exc:
                api.find_declaration("demo.m", r"s = (sin)\.foo\(x\);", include_info=True)
            assert "No symbol declaration found" in str(dotted_sin_exc.value), str(dotted_sin_exc.value)

            # Local parameter named `sin` shadows built-in `sin`
            shadow_decl = api.find_declaration("demo.m", r"y = (sin)\(1\);", include_info=False)
            assert shadow_decl.symbol.name == "sin"
            assert shadow_decl.symbol.relative_path == "demo.m"
            assert shadow_decl.symbol.line == 9
        finally:
            agent.on_shutdown()

    @staticmethod
    def _write_packaged_code(path: Path, code: str) -> None:
        """Write a minimal app or live script which MATLAB can read."""
        with zipfile.ZipFile(path, "w") as package:
            package.writestr(
                "[Content_Types].xml",
                '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                '<Default ContentType="application/vnd.openxmlformats-package.relationships+xml" Extension="rels"/>'
                '<Default ContentType="application/vnd.mathworks.matlab.code.document+xml" Extension="xml"/></Types>',
            )
            package.writestr(
                "_rels/.rels",
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Target="matlab/document.xml"'
                ' Type="http://schemas.mathworks.com/matlab/code/2013/relationships/document"/></Relationships>',
            )
            package.writestr(
                "matlab/document.xml",
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p>'
                f'<w:pPr><w:pStyle w:val="code"/></w:pPr><w:r><w:t><![CDATA[{code}]]></w:t></w:r></w:p></w:body></w:document>',
            )

    def test_matlab_apps_and_live_scripts_block_only_mutations_of_used_functions_live(self, tmp_path: Path) -> None:
        """Live MATLAB check that .mlx/.mlapp files protect the functions they use and leave other mutations possible."""
        from serena.agent import SerenaAgent
        from serena.config.serena_config import ProjectConfig, RegisteredProject
        from serena.repl.api.lsp_api import LspApi

        repo_root = tmp_path / "matlab_non_m_mutation_live"
        repo_root.mkdir()
        (repo_root / "demo.m").write_text(
            "function y = demo(x)\n    y = helper(x);\nend\n\nfunction y = helper(x)\n    y = x + 1;\nend\n",
            encoding="utf-8",
        )
        (repo_root / "unused.m").write_text(
            "function y = unused(x)\n    y = x * 2;\nend\n",
            encoding="utf-8",
        )
        for used in ("inLiveScript", "inApp"):
            (repo_root / f"{used}.m").write_text(f"function y = {used}(x)\n    y = x;\nend\n", encoding="utf-8")
        (repo_root / "notebook.mlx").write_bytes(b"PK\x03\x04fake-mlx-binary")
        (repo_root / "designer.mlapp").write_bytes(b"PK\x03\x04fake-mlapp-binary")

        cfg_serena = create_default_serena_config()
        cfg_serena.ls_specific_settings = _matlab_test_ls_settings(index_workspace=True)
        proj = Project(
            project_root=str(repo_root),
            project_config=ProjectConfig(
                project_name="matlab_non_m_mutation_live",
                language_servers=[LanguageServerId.MATLAB],
            ),
            serena_config=cfg_serena,
        )
        cfg_serena.projects = [RegisteredProject.from_project_instance(proj)]
        agent = SerenaAgent(project="matlab_non_m_mutation_live", serena_config=cfg_serena)
        try:
            agent.execute_task(lambda: None)
            api = LspApi(agent)

            for non_m_path in ("notebook.mlx", "designer.mlapp"):
                overview = api.get_symbols_overview(non_m_path)
                assert overview.symbols == []
                assert overview.query_result is not None
                assert overview.query_result.coverage.status == "unsupported"
                assert overview.query_result.coverage.unsupported_codes == ("not_indexed",)
                assert "The requested file is not in the index." in overview.represent()

            # Even opening and closing a .mlx file via diagnostics must not poison subsequent mutations
            api.get_diagnostics_for_file("notebook.mlx")

            # functions which readable packages use are protected
            self._write_packaged_code(repo_root / "notebook.mlx", "unused = 1;\ny = inLiveScript(unused);")
            self._write_packaged_code(
                repo_root / "designer.mlapp",
                "classdef designer < matlab.apps.AppBase\n    methods\n        function run(app)\n"
                "            disp(inApp(1));\n        end\n    end\nend",
            )
            rename_refusal = api.rename_symbol("inApp", "inApp.m", "renamedInApp")
            assert "[identifier] designer.mlapp:3:17" in rename_refusal, rename_refusal
            delete_refusal = api.safe_delete_symbol("inLiveScript", "inLiveScript.m")
            assert "[identifier] notebook.mlx:1:4" in delete_refusal, delete_refusal

            rename_msg = api.rename_symbol("helper", "demo.m", "renamedHelper")
            assert "Successfully renamed" in rename_msg, rename_msg
            demo_text = (repo_root / "demo.m").read_text(encoding="utf-8")
            assert "renamedHelper" in demo_text and "helper" not in demo_text, demo_text

            delete_msg = api.safe_delete_symbol("unused", "unused.m")
            assert delete_msg == "OK (1 operation(s) applied: delete:unused.m)", delete_msg
            assert not (repo_root / "unused.m").exists()
        finally:
            agent.on_shutdown()

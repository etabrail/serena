"""Compare MATLAB symbol queries across checkout pairs in alternating order."""

# SPDX-License-Identifier: MIT

import argparse
import csv
import json
import os
import random
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from time import perf_counter_ns
from typing import TYPE_CHECKING, TextIO

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer

STRUCTURAL_EDITS = ("structure", "grow", "shrink", "grow-large", "block", "new-block", "undo", "nested-body", "loop")
BINDING_EDITS = ("binding-exact", "binding-fresh", "binding-large", "binding-definitions")
BINDING_EXPRESSIONS = {
    "result_field": "abs(v).field",
    "dotted": "abs.v",
    "same_line": "abs(v); z = abs(v)",
    "comment": "abs(v) % abs",
    "vector": "abs([1 v])",
    "range": "abs(1:2)",
    "two_lines": "abs(v)\n        z = z + abs(1)",
}
CAPTURE_TARGET = ("capture-target", "capture-full-target")
PATH_EDITS = ("path-cycle", "path-stream", "path-static", "path-shuffle")
CAPTURE_NAVIGATION = ("capture-navigation", "capture-full-navigation", *PATH_EDITS, *CAPTURE_TARGET)
CAPTURE_EDITS = ("capture-fresh", "capture-many", "capture-argument", "capture-deep", "capture-large", "capture-full")
LOCAL_EDITS = (
    "replace-local",
    "local-references",
    "local-followup",
    "local-comment",
    "local-large",
    "local-input",
    "local-chain",
    "local-insert",
    "local-capture",
)
REPLACEMENTS = ("replace", "replace-large", "replace-span", *LOCAL_EDITS, *CAPTURE_EDITS, *CAPTURE_NAVIGATION)
NESTED_EDITS = (*BINDING_EDITS, *REPLACEMENTS, "format", "fresh", "rename", "literal", "fresh-large", *STRUCTURAL_EDITS)
DISK_LAYOUT_EDITS = ("disk-indent", "disk-format", "disk-format-large")
DISK_EDITS = ("disk-capture", "disk-local", "disk-replace", "disk", "disk-large", "disk-rename", *DISK_LAYOUT_EDITS)
VISIT_EDITS = ("visit", "visit-body", "visit-large")
EDIT_METRICS = ("commit", "reindexed", "reindexed_rpc", "warm", "warm_rpc")
LIVE_METRICS = ("warm", "suffix", "miss", "all")
METRICS = ("reindexed", "warm", "all", "client", "catalog")


def run_worker(root: Path, server: Path, count: int, layout: str, edits: str) -> None:
    """Run the selected client and its persistent server against a shared fixture tree."""
    from benchmark_matlab_symbols import SymbolBenchmark

    import solidlsp

    assert Path(solidlsp.__file__).resolve().is_relative_to(Path(os.environ["PYTHONPATH"]))

    command = ["node", "--import", "tsx", "tests/helpers/querySymbolsHarness.ts"]
    with subprocess.Popen(command, cwd=server, stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8") as node:
        benchmark = SymbolBenchmark(server, root, node, count, nested=layout == "nested", open_edits=edits == "open")
        run_round = benchmark.run_lookups if edits else benchmark.run_round
        print("ready", flush=True)
        for line in sys.stdin:
            results = run_round(int(line))
            print(json.dumps({key: values[-1] for key, values in benchmark.samples.items()}))
            print(repr(results), flush=True)


def live_names(count: int, folders: int) -> list[str]:
    """Give each function a unique name under two package levels."""
    return [f"model.part{i % folders}.calc{i}" for i in range(count)]


def structural_source(name: str, local: str, value: int, version: int, edits: str, step: int) -> str:
    """Build a new version of a function with a changing statement count."""
    extra = 500 if edits == "grow-large" else 0
    source = nested_source(name, local, value, assignments=extra)
    if edits == "nested-body":
        lines = "".join(f"        z = z + {i};\n" for i in range(version - 2))
        return source.replace("    end\nend\n", lines + "    end\nend\n")
    if edits in ("grow", "grow-large", "shrink"):
        count = step if edits == "shrink" else version - 2
        body = "".join(f"    y = y + {i};\n" for i in range(count))
    elif edits == "new-block":
        body = "".join(f"    if y > {i}\n        y = abs(y);\n    end\n" for i in range(version - 2))
    elif edits == "loop":
        body = "    for k = 1:3\n        y = y + k;\n    end\n" if version % 2 else ""
    elif edits == "block":
        body = "    if y > 0\n        y = abs(y);\n    end\n" if version % 2 else ""
    else:
        body = "    y = abs(y);\n" if version % 2 else ""
    return source.replace("    function z", body + "    function z")


def replacement_source(name: str, edits: str, revision: int) -> str:
    """Replace assignments between a stable call and its nested declaration."""
    statements = (f"y = y + {revision};", "y = abs(x);", "y = y - x;", "y = sin(y);")
    body = statements[revision % len(statements)]
    if edits == "replace-span" and revision % 2 == 0:
        body += "\n    y = abs(y);\n    y = y + x;"

    # alternate between a local binding and a direct expression
    if edits in LOCAL_EDITS or edits == "disk-local":
        if revision % 2 == 0:
            body = f"offset = x + {revision};\n    y = y - offset;"
            if edits == "local-chain":
                body = f"offset = x + {revision};\n    adjusted = abs(offset);\n    y = y - adjusted;"
        if edits == "local-input":
            body = "scale = x + 1;\n    " + body.replace("offset = x", "offset = scale")
        if edits == "local-insert":
            body = (body + "\n    " if revision % 2 == 0 else "") + "y = y + x;"
        if edits == "local-comment":
            body = "% Compute the offset.\n    " + body

    large = edits in ("replace-large", "local-large", "capture-large")
    source = nested_source(name, "advanceState", 1, assignments=500 if large else 0)
    if edits in CAPTURE_EDITS or edits == "disk-capture":
        # change both revisions on every round while retaining the nested expression
        body = f"abs = x + {revision};" if revision % 2 == 0 else f"y = x + {revision};"
        body += "\n    y = advanceState(1);"
        expression = "abs(v)"
        if edits == "capture-argument":
            expression = "sin(abs)"
        elif edits == "capture-full":
            expression = "abs([v])"
        elif edits == "capture-deep":
            expression = "child(v)"
            source = source.replace("    end\nend\n", "        function a = child(w)\n            a = abs(w);\n        end\n    end\nend\n")
        elif edits == "capture-many":
            expression = " + ".join(["abs(v)"] * 32)
        source = source.replace("y = advanceState(x);", "y = x;").replace("z = v + 1;", f"z = {expression};")
    if edits == "local-capture":
        # the same nested expression alternates between a function call and indexing
        source = source.replace("y = advanceState(x);", "y = x;").replace("z = v + 1;", "z = abs(v);")
        body = body.replace("offset", "abs") + "\n    y = advanceState(1);"
    return source.replace("    function z", f"    {body}\n    function z")


def binding_source(name: str, expression: str, revision: int, edits: str) -> str:
    """Change a parent binding and retain the complete child expression."""
    prefix = "    y = x + 1;\n" * 500 if edits == "binding-large" else ""
    if edits in ("binding-exact", "binding-definitions"):
        variable = "gain" if edits == "binding-definitions" else "abs"
        expression = expression.replace("abs", variable)
        assignment = f"    {variable} = x;\n" if revision % 2 == 0 else ""
    else:
        target = "abs" if revision % 2 == 0 else "y"
        assignment = f"    {target} = x + {revision};\n"
    return (
        f"function y = {name}(x)\n{prefix}{assignment}    y = inner(x);\n"
        f"    function z = inner(v)\n        z = {expression};\n    end\nend\n"
    )


def run_binding_edits(ls: "MatlabLanguageServer", names: list[str], edits: str) -> None:
    """Time the first nested symbol or definition on one open file per expression."""
    from solidlsp.ls import SymbolQuery
    from solidlsp.symbol_source import OpenSourceEvidence

    with ExitStack() as stack:
        # open each expression once and retain the same qualified query
        workloads = []
        for label, qualified in zip(BINDING_EXPRESSIONS, names, strict=False):
            package, part, name = qualified.split(".")
            relative = str(Path(f"+{package}") / f"+{part}" / f"{name}.m")
            buffer = stack.enter_context(ls.open_file(relative))
            target = f"{qualified}/inner"
            query = SymbolQuery(scope_kind="workspace", selector=ls.parse_symbol_query_selector("/" + target))
            workloads.append((label, relative, name, buffer, target, query))
        print("ready", flush=True)

        # rotate the first file and alternate removal with introduction
        for revision, _ in enumerate(sys.stdin, start=1):
            samples = {}
            results = []
            for label, relative, name, buffer, target, query in workloads:
                text = binding_source(name, BINDING_EXPRESSIONS[label], revision, edits)
                start = perf_counter_ns()
                ls.set_file_buffer_contents(relative, text)
                if edits == "binding-definitions":
                    bound = revision % 2 == 0
                    definition = ls.request_definition_with_status(relative, 4 if bound else 3, 12)
                    samples[label] = (perf_counter_ns() - start) / 1e6

                    # follow the first read to the parent assignment or to the external function
                    assert definition.status == "resolved" and len(definition.locations) == 1, definition
                    loc = definition.locations[0]
                    pos = loc["range"]["start"]
                    expected = (relative, 1, 4) if bound else ("gain.m", 0, 13)
                    assert (loc["relativePath"], pos["line"], pos["character"]) == expected, definition
                    results.append(definition)
                    continue

                reply = ls.request_symbol_query(query)
                samples[label] = (perf_counter_ns() - start) / 1e6

                # check the revision and the exact nested declaration in the edited buffer
                assert reply.coverage.status == "complete" and len(reply.matched_root_ids) == 1
                assert len(reply.files) == 1
                file = reply.files[0]
                evidence = file.snapshot.evidence
                assert isinstance(evidence, OpenSourceEvidence) and evidence.open_version == buffer.version
                assert [s.qualified_name for s in file.symbols] == [target]
                selection = file.symbols[0].selection_range
                row = text.splitlines().index("    function z = inner(v)")
                assert selection == {"start": {"line": row, "character": 17}, "end": {"line": row, "character": 22}}
                results.append(reply)
            workloads.append(workloads.pop(0))
            print(json.dumps(samples))
            print(repr(results), flush=True)


def capture_source(revision: int, edits: str, callee: str = "gain") -> str:
    """A nested read that resolves to a file or the enclosing assignment."""
    target = callee if edits not in PATH_EDITS and revision % 2 == 0 else "y"
    argument = "[v]" if edits in ("capture-full-navigation", "capture-full-target") else "v"
    return (
        f"function y = trial(x)\n    {target} = x + {revision};\n    y = inner(1);\n"
        f"    function z = inner(v)\n        z = {callee}({argument});\n    end\nend\n"
    )


def run_capture_target(ls: "MatlabLanguageServer", edits: str) -> None:
    """Compare the reference target with a separate definition lookup on both revisions."""
    from solidlsp.navigation import BoundPositionTarget, NavigationPosition

    path = "trial.m"
    nav = ls.get_authoritative_navigation()
    position = NavigationPosition(line=4, character=12)
    with ls.open_file(path):
        print("ready", flush=True)
        for step, _ in enumerate(sys.stdin):
            # replay both transitions for each method, alternating which method runs first
            methods = ("separate", "target") if step % 2 == 0 else ("target", "separate")
            times = {}
            results = []
            for method in methods:
                for revision in (2 * step + 1, 2 * step + 2):
                    text = capture_source(revision, edits)
                    bound = revision % 2 == 0
                    direction = "add" if bound else "remove"
                    start = perf_counter_ns()
                    ls.set_file_buffer_contents(path, text)
                    source, _view = nav.capture_source_view(path)
                    request = BoundPositionTarget(source=source, position=position)
                    definition = nav.resolve_definition(request) if method == "separate" else None
                    refs = nav.resolve_references(request, include_imports=True)
                    times[f"{method}_{direction}"] = (perf_counter_ns() - start) / 1e6

                    # compare the physical selection and occurrence, excluding changing version evidence
                    assert refs.coverage.status == "complete" and len(refs.occurrences) == 1, refs
                    use = refs.occurrences[0]
                    assert use.relative_path == path and use.range.start == position, refs
                    entity = refs.target
                    assert entity is not None, refs
                    selection = (entity.relative_path, entity.selection_range)
                    expected = (path, 1, 4) if bound else ("gain.m", 0, 13)
                    assert (entity.relative_path, entity.selection_range.start.line, entity.selection_range.start.character) == expected
                    if definition is not None:
                        assert definition.status == "resolved" and len(definition.declarations) == 1
                        declaration = definition.declarations[0]
                        assert (declaration.relative_path, declaration.selection_range) == selection
                    results.append((selection, use.relative_path, use.range, refs.coverage))
            assert results[:2] == results[2:]
            print(json.dumps(times))
            print(repr(results[:2]), flush=True)


def run_capture_navigation(ls: "MatlabLanguageServer", edits: str, count: int) -> None:
    """Time both request orders on a nested read in an edited or unchanged buffer."""
    path = "trial.m"
    order = list(range(count - 1))
    if edits == "path-shuffle":
        random.Random(42).shuffle(order)

    with ls.open_file(path):
        print("ready", flush=True)
        for revision, _ in enumerate(sys.stdin, start=1):
            # repeat each name twice in the cycle and visit each name once in the other path workloads
            visits = 2 if edits == "path-cycle" else 1
            index = order[(revision - 1) // visits % len(order)]
            callee = f"gain{index}" if edits in PATH_EDITS else "gain"
            row = 4 + index if edits == "path-static" else 4
            text = None if edits == "path-static" else capture_source(revision, edits, callee)
            definition_first = revision % 4 in (1, 2)
            start = perf_counter_ns()
            if text is not None:
                ls.set_file_buffer_contents(path, text)
            if definition_first:
                definition = ls.request_definition_with_status(path, row, 12)
                middle = perf_counter_ns()
                refs = ls.request_references_with_status(path, row, 12)
            else:
                refs = ls.request_references_with_status(path, row, 12)
                middle = perf_counter_ns()
                definition = ls.request_definition_with_status(path, row, 12)
            end = perf_counter_ns()

            # check the destination, scope and exact range independently of the other worker
            bound = edits not in PATH_EDITS and revision % 2 == 0
            expected = (path, 1, 4) if bound else (f"{callee}.m", 0, 13)
            assert definition.status == "resolved" and len(definition.locations) == 1, definition
            location = definition.locations[0]
            pos = location["range"]["start"]
            assert (location["relativePath"], pos["line"], pos["character"]) == expected, definition
            assert refs.coverage.status == "complete" and refs.coverage.symbol_scope == ("file" if bound else "workspace"), refs
            assert len(refs.locations) == 1 and refs.locations[0]["relativePath"] == path, refs
            assert refs.locations[0]["range"] == {
                "start": {"line": row, "character": 12},
                "end": {"line": row, "character": 12 + len(callee)},
            }
            print(json.dumps({"first": (middle - start) / 1e6, "follow": (end - middle) / 1e6}))
            print(repr([definition, refs]), flush=True)


def run_local_references(ls: "MatlabLanguageServer", target: str) -> None:
    """Time a buffer edit through the first reference result and follow a read back to its definition."""
    package, part, name = target.split(".")
    relative = str(Path(f"+{package}") / f"+{part}" / f"{name}.m")

    with ls.open_file(relative):
        print("ready", flush=True)
        for revision, _ in enumerate(sys.stdin, start=1):
            # select the local after extraction and the input after inlining
            text = replacement_source(name, "local-references", revision)
            lines = text.splitlines()
            variable = "offset" if revision % 2 == 0 else "x"
            row = 2 if variable == "offset" else 0
            column = lines[row].index(variable)
            read = row + 1
            use = lines[read].index(variable)

            start = perf_counter_ns()
            ls.set_file_buffer_contents(relative, text)
            refs = ls.request_references_with_status(relative, row, column)
            elapsed = perf_counter_ns() - start

            start = perf_counter_ns()
            definition = ls.request_definition_with_status(relative, read, use)
            follow = perf_counter_ns() - start

            # check the actual read and definition in the changed buffer
            assert refs.coverage.status == "complete", refs
            assert any(loc["range"]["start"] == {"line": read, "character": use} for loc in refs.locations), refs
            assert [loc["range"]["start"] for loc in definition.locations] == [{"line": row, "character": column}], definition
            print(json.dumps({"references": elapsed / 1e6, "definition": follow / 1e6}))
            print(repr([refs, definition]), flush=True)


def run_local_followup(ls: "MatlabLanguageServer", target: str) -> None:
    """Compare two definition requests on the same revision after a reference search."""
    from solidlsp.navigation import BoundPositionTarget, NavigationPosition

    package, part, name = target.split(".")
    relative = str(Path(f"+{package}") / f"+{part}" / f"{name}.m")
    nav = ls.get_authoritative_navigation()
    with ls.open_file(relative):
        print("ready", flush=True)
        for revision, _ in enumerate(sys.stdin, start=1):
            # bind the declaration and locate its first read in the edited text
            text = replacement_source(name, "local-followup", revision)
            ls.set_file_buffer_contents(relative, text)
            lines = text.splitlines()
            variable = "offset" if revision % 2 == 0 else "x"
            row = 2 if variable == "offset" else 0
            declaration = NavigationPosition(line=row, character=lines[row].index(variable))
            read = NavigationPosition(line=row + 1, character=lines[row + 1].index(variable))
            source, _view = nav.capture_source_view(relative)
            refs = nav.resolve_references(BoundPositionTarget(source=source, position=declaration), include_imports=True)
            assert refs.coverage.status == "complete"
            assert any(ref.range.to_lsp_range()["start"] == read.to_lsp_position() for ref in refs.occurrences)

            # alternate the first method independently for each edit direction
            order = ("recapture", "reuse") if revision % 4 in (1, 2) else ("reuse", "recapture")
            samples = {}
            results = []
            for method in order:
                start = perf_counter_ns()
                snapshot = nav.capture_source_view(relative)[0] if method == "recapture" else source
                result = nav.resolve_definition(BoundPositionTarget(source=snapshot, position=read))
                samples[method] = (perf_counter_ns() - start) / 1e6
                assert [d.selection_range.to_lsp_range()["start"] for d in result.declarations] == [declaration.to_lsp_position()]
                results.append(result)
            assert results[0] == results[1]
            print(json.dumps(samples))
            print(repr(results[0]), flush=True)


def run_live_edits(ls: "MatlabLanguageServer", root: Path, names: list[str], edits: str) -> None:
    """Time an editor change through the first result with the submitted document version."""
    from solidlsp.ls import SymbolQuery
    from solidlsp.symbol_source import OpenSourceEvidence

    package, part, name = names[0].split(".")
    path = root / f"+{package}" / f"+{part}" / f"{name}.m"
    uri = path.as_uri()
    source = path.read_text(encoding="utf-8")
    ls.server.notify.did_open_text_document({"textDocument": {"uri": uri, "languageId": "matlab", "version": 1, "text": source}})
    targets = [names[0], names[1 % len(names)]]
    queries = [SymbolQuery(scope_kind="workspace", selector=ls.parse_symbol_query_selector("/" + target)) for target in targets]
    ls.request_symbol_query(queries[0])
    print("ready", flush=True)
    for version, step in enumerate(sys.stdin, start=2):
        if edits in NESTED_EDITS:
            # separate name changes, literal changes and structural edits
            local = f"step{version}"
            value = version
            if edits == "rename":
                local = f"advanceState{version}" if version % 2 else f"f{version}"
                value = 1
            elif edits == "literal":
                local = "advanceState"
            elif edits == "undo":
                local, value = "advanceState", 1
            if edits in REPLACEMENTS:
                local = "advanceState"
                text = replacement_source(name, edits, version - 1)
            elif edits == "format":
                local = "advanceState"
                text = formatted_source(name, edits, version - 2)
            elif edits in STRUCTURAL_EDITS:
                text = structural_source(name, local, value, version, edits, int(step))
            else:
                text = nested_source(name, local, value, assignments=500 if edits == "fresh-large" else 0)
            targets[0] = f"{names[0]}/{local}"
            queries[0] = SymbolQuery(scope_kind="workspace", selector=ls.parse_symbol_query_selector("/" + targets[0]))
        else:
            text = source.replace("x + 1", "x + 2") if edits == "open" and version % 2 == 0 else source

        start = perf_counter_ns()
        ls.server.notify.did_change_text_document({"textDocument": {"uri": uri, "version": version}, "contentChanges": [{"text": text}]})
        first = ls.request_symbol_query(queries[0])
        elapsed = perf_counter_ns() - start

        start = perf_counter_ns()
        warm = ls.request_symbol_query(queries[1])
        warm_elapsed = perf_counter_ns() - start

        # verify the changed buffer and both qualified results outside the timed intervals
        evidence = first.files[0].snapshot.evidence
        assert isinstance(evidence, OpenSourceEvidence) and evidence.open_version == version
        for result, target in zip((first, warm), targets, strict=True):
            assert result.coverage.status == "complete" and len(result.matched_root_ids) == 1
            assert [s.qualified_name for f in result.files for s in f.symbols] == [target]
        if edits in NESTED_EDITS:
            selection = first.files[0].symbols[0].selection_range
            start_pos, end_pos = selection["start"], selection["end"]
            assert start_pos["line"] == end_pos["line"]
            assert text.splitlines()[start_pos["line"]][start_pos["character"] : end_pos["character"]] == targets[0].split("/")[-1]
        print(json.dumps({"change_to_result": elapsed / 1e6, "warm": warm_elapsed / 1e6}))
        print(repr([first, warm]), flush=True)


def nested_source(name: str, local: str, step: int, assignments: int = 0) -> str:
    """Return a function with a new nested declaration for this step."""
    lines = "    y = y + x;\n" * assignments
    return f"function y = {name}(x)\n    y = {local}(x);\n{lines}    function z = {local}(v)\n        z = v + {step};\n    end\nend\n"


def formatted_source(name: str, edits: str, revision: int) -> str:
    """Alternate indentation and move the nested function across ordinary comment lines."""
    source = nested_source(name, "advanceState", 1, assignments=500 if edits == "disk-format-large" else 0)
    if revision % 2:
        return source
    if edits != "disk-indent":
        source = source.replace("    y = advanceState", "    % Apply the update.\n    y = advanceState")
        source = source.replace("    function z", "\n    % Local calculation.\n    function z")
    return source.replace("    ", "  ")


def run_disk_changes(ls: "MatlabLanguageServer", root: Path, names: list[str], edits: str) -> None:
    """Time a watched file change and a subsequent line ending conversion."""
    from solidlsp.ls import SymbolQuery
    from solidlsp.lsp_protocol_handler.lsp_types import FileChangeType
    from solidlsp.symbol_source import DiskSourceEvidence

    print("ready", flush=True)
    for step, line in enumerate(sys.stdin):
        target = names[int(line) % len(names)]
        package, part, name = target.split(".")
        path = root / f"+{package}" / f"+{part}" / f"{name}.m"
        uri = path.as_uri()
        local = f"step{step}"
        if edits in ("disk-replace", "disk-local", "disk-capture"):
            local = "advanceState"
            text = replacement_source(name, edits, 1 + step // len(names))
        elif edits in DISK_LAYOUT_EDITS:
            local = "advanceState"
            text = formatted_source(name, edits, step // len(names))
        else:
            text = nested_source(name, local, step, assignments=500 if edits == "disk-large" else 0)
        query = SymbolQuery(scope_kind="workspace", selector=ls.parse_symbol_query_selector("/" + target), depth=1)
        samples = {}
        results = []
        for label, newline in (("changed", "\n"), ("crlf", "\r\n")):
            # start with the notification after the new bytes are on disk
            path.write_text(text, encoding="utf-8", newline=newline)
            start = perf_counter_ns()
            ls.notify_watched_files_changed({"changes": [{"uri": uri, "type": FileChangeType.Changed}]})
            result = ls.request_symbol_query(query)
            samples[label] = (perf_counter_ns() - start) / 1e6

            # verify both the new declaration and the disk revision
            assert result.coverage.status == "complete" and len(result.matched_root_ids) == 1
            assert len(result.files) == 1 and isinstance(result.files[0].snapshot.evidence, DiskSourceEvidence)
            assert [s.qualified_name for s in result.files[0].symbols] == [target, f"{target}/{local}"]
            selection = result.files[0].symbols[1].selection_range
            start_pos, end_pos = selection["start"], selection["end"]
            assert start_pos["line"] == end_pos["line"]
            assert text.splitlines()[start_pos["line"]][start_pos["character"] : end_pos["character"]] == local
            results.append(result)
        assert results[0].files[0].snapshot.evidence != results[1].files[0].snapshot.evidence
        print(json.dumps(samples))
        print(repr(results), flush=True)


def disk_function(name: str, edits: str, value: int = 1) -> str:
    """Build the indexed function for a visit or a change to its literal."""
    if edits in REPLACEMENTS or edits in ("disk-replace", "disk-local", "disk-capture"):
        return replacement_source(name, edits, 0)
    if edits == "disk-rename" or edits in DISK_LAYOUT_EDITS:
        return formatted_source(name, edits, 1)
    lines = "    y = y + x;\n" * (500 if edits == "visit-large" else 0)
    return f"function y = {name}(x)\n    y = x + {value};\n{lines}end\n"


def run_live_visits(ls: "MatlabLanguageServer", names: list[str], edits: str) -> None:
    """Measure opening and closing indexed files with and without unsaved changes."""
    from solidlsp.ls import SymbolQuery
    from solidlsp.symbol_source import DiskSourceEvidence, OpenSourceEvidence

    print("ready", flush=True)
    for step, line in enumerate(sys.stdin):
        samples = {}
        results = []
        for offset, (start_key, end_key) in enumerate((("open", "close"), ("edit", "discard"))):
            target = names[(2 * int(line) + offset) % len(names)]
            package, part, name = target.split(".")
            path = f"+{package}/+{part}/{name}.m"
            query = SymbolQuery(scope_kind="workspace", selector=ls.parse_symbol_query_selector("/" + target), depth=1)
            local = f"step{step}"
            if edits == "visit-body":
                text = disk_function(name, edits, step + 2)
            else:
                text = nested_source(name, local, step, assignments=500 if edits == "visit-large" else 0)

            # include the buffer operations and the first query at each boundary
            start = perf_counter_ns()
            with ls.open_file(path) as buffer:
                if offset:
                    ls.set_file_buffer_contents(path, text)
                opened = ls.request_symbol_query(query)
                split = perf_counter_ns()
            closed = ls.request_symbol_query(query)
            stop = perf_counter_ns()
            samples[start_key] = (split - start) / 1e6
            samples[end_key] = (stop - split) / 1e6

            # check the open version and the declarations restored from disk
            for result in (opened, closed):
                assert result.coverage.status == "complete" and len(result.matched_root_ids) == 1
                assert len(result.files) == 1
            evidence = opened.files[0].snapshot.evidence
            assert isinstance(evidence, OpenSourceEvidence) and evidence.open_version == buffer.version
            assert isinstance(closed.files[0].snapshot.evidence, DiskSourceEvidence)
            expected = [target, f"{target}/{local}"] if offset and edits != "visit-body" else [target]
            assert [s.qualified_name for s in opened.files[0].symbols] == expected
            assert [s.qualified_name for s in closed.files[0].symbols] == [target]
            results.extend((opened, closed))
        print(json.dumps(samples))
        print(repr(results), flush=True)


def run_live_worker(root: Path, server: Path, count: int, matlab: Path, folders: int, edits: str) -> None:
    """Measure requests after the first complete index in a persistent MATLAB session."""
    from tempfile import TemporaryDirectory

    import solidlsp
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
    from solidlsp.ls import SymbolQuery, SymbolQueryAllSelector, SymbolQueryQualifiedNameSelector
    from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
    from solidlsp.settings import SolidLSPSettings

    assert Path(solidlsp.__file__).resolve().is_relative_to(Path(os.environ["PYTHONPATH"]))
    names = live_names(count, folders)
    all_names = sorted(names)
    catalog = SymbolQuery(scope_kind="workspace", selector=SymbolQueryAllSelector())

    with TemporaryDirectory(dir=root.parent) as data:
        settings = SolidLSPSettings(
            solidlsp_dir=str(Path(data) / "ls"),
            project_data_path=str(Path(data) / "data"),
            ls_specific_settings={LanguageServerId.MATLAB: {"server_script": str(server / "out/index.js"), "matlab_path": str(matlab)}},
        )
        ls = MatlabLanguageServer(LanguageServerConfig(ls_id=LanguageServerId.MATLAB), str(root), settings)
        try:
            ls.start()
            first = ls.request_symbol_query(catalog)
            assert first.coverage.status == "complete" and len(first.files) == count
            if edits in BINDING_EDITS:
                run_binding_edits(ls, names, edits)
                return
            if edits in CAPTURE_TARGET:
                run_capture_target(ls, edits)
                return
            if edits in CAPTURE_NAVIGATION:
                run_capture_navigation(ls, edits, count)
                return
            if edits == "local-followup":
                run_local_followup(ls, names[0])
                return
            if edits == "local-references":
                run_local_references(ls, names[0])
                return
            if edits in DISK_EDITS:
                run_disk_changes(ls, root, names, edits)
                return
            if edits in VISIT_EDITS:
                run_live_visits(ls, names, edits)
                return
            if edits:
                run_live_edits(ls, root, names, edits)
                return
            print("ready", flush=True)
            for line in sys.stdin:
                name = names[int(line) % count]
                suffix = name.split(".", 1)[1]
                queries = [
                    ("warm", SymbolQuery(scope_kind="workspace", selector=ls.parse_symbol_query_selector("/" + name)), [name]),
                    (
                        "suffix",
                        SymbolQuery(
                            scope_kind="workspace", selector=SymbolQueryQualifiedNameSelector(qualified_path=suffix, match_mode="suffix")
                        ),
                        [name],
                    ),
                    ("miss", SymbolQuery(scope_kind="workspace", selector=ls.parse_symbol_query_selector("/" + name + "Missing")), []),
                    ("all", catalog, all_names),
                ]
                samples = {}
                results = []
                for label, query, expected in queries:
                    start = perf_counter_ns()
                    result = ls.request_symbol_query(query)
                    samples[label] = (perf_counter_ns() - start) / 1e6
                    assert result.coverage.status == "complete", result.coverage
                    assert len(result.matched_root_ids) == len(expected)
                    assert sorted(s.qualified_name or "" for f in result.files for s in f.symbols) == expected
                    results.append(result)
                print(json.dumps(samples))
                print(repr(results), flush=True)
        finally:
            ls.stop(shutdown_timeout=12)


def measurement_columns(matlab: Path | None, edits: str) -> tuple[str, ...]:
    """Select timings for the live or pre-indexed workload."""
    if matlab:
        if edits in BINDING_EDITS:
            return tuple(BINDING_EXPRESSIONS)
        if edits in CAPTURE_TARGET:
            return ("separate_remove", "separate_add", "target_remove", "target_add")
        if edits in CAPTURE_NAVIGATION:
            return ("first", "follow")
        if edits == "local-followup":
            return ("recapture", "reuse")
        if edits == "local-references":
            return ("references", "definition")
        if edits in DISK_EDITS:
            return ("changed", "crlf")
        if edits in VISIT_EDITS:
            return ("open", "close", "edit", "discard")
        return ("change_to_result", "warm") if edits else LIVE_METRICS
    return EDIT_METRICS if edits else METRICS


def compare(
    pairs: list[list[str]],
    count: int,
    layout: str,
    rounds: int,
    output: TextIO,
    matlab: Path | None = None,
    folders: int = 1,
    edits: str = "",
    record_warmups: bool = False,
) -> None:
    """Rotate the first worker and compare all result fields outside the timers."""
    from compare_matlab_references import temporary_project

    metrics = measurement_columns(matlab, edits)
    writer = csv.writer(output, lineterminator="\n")
    with temporary_project() as root, ExitStack() as stack:
        root.mkdir()
        if matlab:
            reserved = 0
            if edits in CAPTURE_NAVIGATION or edits == "binding-definitions":
                callees = [f"gain{i}" for i in range(count - 1)] if edits in PATH_EDITS else ["gain"]
                for callee in callees:
                    (root / f"{callee}.m").write_text(f"function z = {callee}(x)\n    z = 2*x;\nend\n", encoding="utf-8")
                reserved = len(callees)
                if edits in CAPTURE_NAVIGATION:
                    caller = capture_source(0, edits, callees[0])
                    if edits == "path-static":
                        reads = "\n".join(f"        z = {name}(v);" for name in callees)
                        caller = caller.replace("        z = gain0(v);", reads)
                    (root / "trial.m").write_text(caller, encoding="utf-8")
                    reserved += 1
            expressions = tuple(BINDING_EXPRESSIONS.values())
            for index, qualified in enumerate(live_names(count - reserved, folders)):
                package, part, name = qualified.split(".")
                folder = root / f"+{package}" / f"+{part}"
                folder.mkdir(parents=True, exist_ok=True)
                if edits in BINDING_EDITS and index < len(expressions):
                    content = binding_source(name, expressions[index], 0, edits)
                else:
                    content = disk_function(name, edits)
                (folder / f"{name}.m").write_text(content, encoding="utf-8")
        workers = []
        for label, client, server in pairs:
            # load each checkout in a separate interpreter using the same dependencies
            env = dict(os.environ, PYTHONPATH=str(Path(client).resolve() / "src"), PYTHONUTF8="1")
            mode = "--live-worker" if matlab else "--worker"
            command = [sys.executable, __file__, mode, str(root), str(Path(server).resolve()), str(count)]
            command.extend([str(matlab.resolve()), str(folders)] if matlab else [layout])
            command.append(edits)
            process = stack.enter_context(
                subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8")
            )
            assert process.stdout and process.stdin
            assert process.stdout.readline().strip() == "ready", label
            workers.append((label, process.stdin, process.stdout))

        for i in range(-4, rounds):
            reference = None
            for position, (label, request, reply) in enumerate(workers, start=1):
                print(rounds - 1 - i if edits == "shrink" else i, file=request, flush=True)
                sample = json.loads(reply.readline())
                result = reply.readline()
                assert result and (reference is None or reference == result), (label, i)
                reference = result
                if record_warmups or i >= 0:
                    writer.writerow([count, layout, i + 1, position, label, *[f"{sample[k]:.6f}" for k in metrics]])
            output.flush()
            workers.append(workers.pop(0))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pair", action="append", nargs=3, metavar=("LABEL", "CLIENT", "SERVER"), required=True)
    parser.add_argument("--files", nargs="+", type=int, default=[32, 512])
    parser.add_argument("--layout", choices=("simple", "nested"), default="simple")
    parser.add_argument(
        "--edits",
        choices=("reparse", "open", *NESTED_EDITS, *VISIT_EDITS, *DISK_EDITS),
        default="",
        help=(
            "Reparse, alternate open buffers, visit files, or change watched files on disk. "
            "Change a nested name and value (fresh), only the name (rename), only the value (literal), "
            "or alternate statement counts (structure). Undo holds name and value constant. "
            "Grow and shrink add or remove one assignment per round. Nested-body grows the inner function. "
            "Block and loop toggle control flow. New-block adds a fresh conditional each round. "
            "Replace and disk-replace cycle arithmetic and calls. Replace-span alternates one and three assignments. "
            "Replace-local and disk-local add and remove a local variable. Local-chain binds two variables. "
            "Local-references measures references and definitions through the editor API. "
            "Local-followup compares fresh and bound definition requests on the same revision. "
            "Local-input reads a previously defined local. "
            "Local-comment mentions the name in a comment. Local-insert keeps the next assignment. "
            "Local-capture retains a nested use of the name. Capture-fresh and disk-capture change each revision. "
            "Capture-many uses 32 calls. Capture-argument passes the name to a call. Capture-deep uses a grandchild. "
            "Capture-large adds 500 assignments. Capture-full uses a vector subscript. "
            "Capture-navigation and capture-full-navigation alternate definition and reference order. "
            "Path-cycle rotates through external functions, with two edits per name and four warmup edits. "
            "Path-stream changes the callee every round. Path-static visits the same names without editing the caller. "
            "Path-shuffle visits each external function once per pass in a fixed random order. "
            "Capture-target and capture-full-target compare the reference target with a separate definition lookup. "
            "Binding-exact inserts or removes a parent assignment in seven files. Binding-fresh changes each revision. "
            "Binding-large puts 500 assignments before the change. Binding-definitions follows the first read in each file. "
            "Disk-rename starts with an indexed nested function. Disk-indent changes only indentation. "
            "Format also changes blank lines and comments in an open file. Disk-format does the same on disk. "
            "Visit adds a nested function before discard. Visit-body changes only a literal. "
            "Visit-large includes 500 assignments on disk and in the open buffer. Other large modes add 500 assignments."
        ),
    )
    parser.add_argument("--matlab", type=Path, help="Run built servers with a local MATLAB installation instead of the source harness")
    parser.add_argument("--folders", type=int, default=1, help="Number of packages in each live workspace")
    parser.add_argument("--rounds", type=int, default=32)
    parser.add_argument("--record-warmups", action="store_true", help="Include the four warmups as rounds -3 through 0 in the CSV.")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.edits in BINDING_EDITS and min(args.files) < len(BINDING_EXPRESSIONS) + int(args.edits == "binding-definitions"):
        parser.error("Binding edits use seven callers. Binding-definitions also needs an external function file.")
    if args.edits in CAPTURE_NAVIGATION and min(args.files) < 2:
        parser.error("Capture navigation needs a caller and a separate function file.")
    if args.edits in (*NESTED_EDITS, *VISIT_EDITS, *DISK_EDITS) and not args.matlab:
        parser.error(f"--edits {args.edits} requires --matlab")
    with args.output.open("w", encoding="utf-8", newline="") as output:
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(["files", "layout", "round", "position", "variant", *measurement_columns(args.matlab, args.edits)])
        layout = f"live-{args.folders}" if args.matlab else args.layout
        for count in args.files:
            compare(args.pair, count, layout, args.rounds, output, args.matlab, args.folders, args.edits, args.record_warmups)
            print(f"Compared {args.rounds} rounds on {count} files ({layout})", flush=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--live-worker"]:
        run_live_worker(Path(sys.argv[2]), Path(sys.argv[3]), int(sys.argv[4]), Path(sys.argv[5]), int(sys.argv[6]), sys.argv[7])
    elif sys.argv[1:2] == ["--worker"]:
        run_worker(Path(sys.argv[2]), Path(sys.argv[3]), int(sys.argv[4]), sys.argv[5], sys.argv[6])
    else:
        main()

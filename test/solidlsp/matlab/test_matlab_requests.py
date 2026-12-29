"""MATLAB selector and revision checks at the public request boundary."""

# SPDX-License-Identifier: MIT

import os
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock

import pytest

from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
from solidlsp.ls import (
    SymbolQuery,
    SymbolQueryAllSelector,
    SymbolQueryNamePathSelector,
    SymbolQueryPathSegment,
    SymbolQueryQualifiedNameSelector,
    SymbolQuerySelector,
)
from solidlsp.ls_exceptions import SolidLSPException, StaleSymbolSourceError
from solidlsp.navigation import BoundNameTarget, NamedNavigationSelector
from test.solidlsp.matlab.test_matlab_adapter import (
    _make_closed_source_record,
    _setup_refs_with_status_server,
    _setup_sibling_references,
    _v6_symbol_entity,
)


@pytest.mark.parametrize(
    "selector",
    [
        SymbolQueryNamePathSelector(segments=(SymbolQueryPathSegment(name="f", overload_index=True),)),
        SymbolQueryQualifiedNameSelector(qualified_path="pkg.f", overload_index=-1),
        SymbolQueryQualifiedNameSelector(qualified_path="pkg.f", local_segments=(SymbolQueryPathSegment(name=""),)),
        SymbolQueryQualifiedNameSelector(qualified_path="pkg.f", match_mode=cast(Any, "anchoredSubstring")),
        SymbolQueryAllSelector(top_level_only=cast(Any, 1)),
    ],
)
def test_invalid_query_selector_fails_before_rpc(tmp_path: Path, selector: SymbolQuerySelector) -> None:
    ls, server, _ = _setup_refs_with_status_server(tmp_path)
    server.send_request.side_effect = AssertionError("Sent an invalid selector")
    with pytest.raises(ValueError):
        ls.request_symbol_query(SymbolQuery(scope_kind="workspace", selector=selector))


@pytest.mark.parametrize(
    "selector, expected",
    [
        (SymbolQueryAllSelector(top_level_only=True), {"kind": "all", "topLevelOnly": True}),
        (
            SymbolQueryQualifiedNameSelector(qualified_path="pkg.f", match_mode="anchored_substring"),
            {"kind": "qualifiedName", "qualifiedPath": "pkg.f", "matchMode": "anchoredSubstring"},
        ),
        (
            SymbolQueryNamePathSelector(segments=(SymbolQueryPathSegment(name="f"),), match_mode="substring"),
            {"kind": "namePath", "segments": [{"name": "f"}], "matchMode": "substring"},
        ),
    ],
)
def test_search_only_selector_cannot_select_an_action_target(
    tmp_path: Path, selector: SymbolQuerySelector, expected: dict[str, Any]
) -> None:
    ls, server, root = _setup_refs_with_status_server(tmp_path)
    (root / "f.m").write_bytes(b"function f()\nend\n")
    nav = ls.get_authoritative_navigation()
    source, _ = nav.capture_source_view("f.m")
    _check_query_selector(ls, server, selector, expected)
    server.send_request.side_effect = AssertionError("Sent a search-only selector for a rename")
    target = BoundNameTarget(source=source, selector=cast(NamedNavigationSelector, selector))
    with pytest.raises(ValueError):
        ls.get_authoritative_mutations().plan_rename(target, "newName")


@pytest.mark.parametrize(
    "pattern, expected",
    [
        ("/Widget/f[0]", {"kind": "namePath", "segments": [{"name": "Widget"}, {"name": "f", "overloadIndex": 0}], "matchMode": "exact"}),
        (
            "pkg.Widget.get.Prop[1]/local[2]",
            {
                "kind": "qualifiedName",
                "qualifiedPath": "pkg.Widget.get.Prop",
                "overloadIndex": 1,
                "localSegments": [{"name": "local", "overloadIndex": 2}],
                "matchMode": "suffix",
            },
        ),
    ],
)
def test_query_and_named_action_encode_the_same_selection(tmp_path: Path, pattern: str, expected: dict[str, Any]) -> None:
    ls, server, root = _setup_refs_with_status_server(tmp_path)
    (root / "Widget.m").write_bytes(b"classdef Widget\nend\n")
    _check_query_selector(ls, server, ls.parse_symbol_query_selector(pattern), expected)

    nav = ls.get_authoritative_navigation()
    target = nav.bind_name_target("Widget.m", pattern)
    server.send_request.return_value = {
        "outcome": "refused",
        "code": "unsupported",
        "reasonCode": "unsupported_target",
        "scan": "not_run",
        "failedFiles": [],
        "skippedFiles": [],
        "unresolvedCandidates": [],
        "blockingSites": [],
    }
    ls.get_authoritative_mutations().plan_safe_delete(target)
    assert server.send_request.call_args.args[1]["target"]["selector"] == expected


def _empty_symbol_query() -> dict[str, Any]:
    return {
        "outcome": "analyzed",
        "limitations": [],
        "scopeKind": "workspace",
        "view": "logical",
        "matchedRootIds": [],
        "files": [],
        "failedFiles": [],
        "skippedFiles": [],
    }


def _check_query_selector(ls: MatlabLanguageServer, server: Mock, selector: SymbolQuerySelector, expected: dict[str, Any]) -> None:
    server.send_request.return_value = _empty_symbol_query()
    ls.request_symbol_query(SymbolQuery(scope_kind="workspace", selector=selector))
    assert server.send_request.call_args.args[1]["selector"] == expected


@pytest.mark.parametrize("limitation", ["workspace_discovery", "indexing_failed", "indexing_timeout"])
def test_symbol_query_preserves_one_independent_limitation(tmp_path: Path, limitation: str) -> None:
    """An incomplete search can have no matches and no file diagnostics."""
    ls, server, _ = _setup_refs_with_status_server(tmp_path)
    server.send_request.return_value = {**_empty_symbol_query(), "limitations": [limitation]}
    result = ls.request_symbol_query(SymbolQuery(scope_kind="workspace", selector=SymbolQueryAllSelector()))
    assert result.coverage.status == "partial"
    assert result.coverage.limitations == (limitation,)
    assert result.coverage.failed_count == result.coverage.skipped_count == 0


@pytest.mark.parametrize(
    "overrides",
    [
        {"reason": "Workspace discovery failed"},
        {"status": "complete"},
        {"limitations": ["workspace_discovery", "workspace_discovery"]},
        {"limitations": ["content_modified"]},
        {"limitations": ["unknown"]},
        {"failedFiles": ["../other.m"]},
        {"skippedFiles": ["untitled:scratch"]},
        {"skippedFiles": ["file:///workspace/main.m", "file:///workspace/%6Dain.m"]},
        {"failedFiles": ["file:///workspace/main.m"], "skippedFiles": ["file:///workspace/%6Dain.m"]},
        {"outcome": "unsupported", "code": "not_indexed"},
        # v37 flat payloads, hybrid v37/v38 payloads and URI-bearing v38 symbols are rejected before admission
        {"symbols": [], "sources": []},
        {"files": [], "sources": []},
        {
            "files": [
                {"revision": {"uri": "file:///workspace/main.m", "lifecycleState": "closed", "rawByteSha256": "0" * 64}, "symbols": []}
            ]
        },
        {
            "matchedRootIds": ["s1"],
            "files": [
                {
                    "revision": {"uri": "file:///workspace/main.m", "lifecycleState": "closed", "rawByteSha256": "0" * 64},
                    "symbols": [
                        {
                            "id": "s1",
                            "name": "main",
                            "kind": 12,
                            "uri": "file:///workspace/main.m",
                            "namePath": "main",
                            "containerName": "",
                            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 9}},
                            "selectionRange": {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 13}},
                        }
                    ],
                }
            ],
        },
    ],
)
def test_symbol_query_rejects_inconsistent_coverage(tmp_path: Path, overrides: dict[str, Any]) -> None:
    """Reject unrecognized or conflicting server evidence before reporting coverage."""
    ls, server, _ = _setup_refs_with_status_server(tmp_path)
    (tmp_path / "main.m").write_bytes(b"function main()\nend\n")
    if "symbols" in overrides and "files" not in overrides:
        # a flat v37 response has neither top-level field in v38
        payload = {k: v for k, v in _empty_symbol_query().items() if k != "files"} | overrides
    else:
        payload = {**_empty_symbol_query(), **overrides}
    server.send_request.return_value = payload
    with pytest.raises(SolidLSPException):
        ls.request_symbol_query(SymbolQuery(scope_kind="workspace", selector=SymbolQueryAllSelector()))


def test_symbol_query_counts_diagnostics_outside_the_requested_view(tmp_path: Path) -> None:
    """Report each diagnostic, exposing only paths in the selected view."""
    ls, server, root = _setup_refs_with_status_server(tmp_path)
    folder = root / "@Widget"
    folder.mkdir()
    declaration = folder / "Widget.m"
    declaration.write_bytes(b"classdef Widget\nend\n")
    method = folder / "helper.m"
    nested = folder / "private" / "detail.m"
    diagnostics = [path.as_uri() for path in (declaration, method, nested)]
    physical = SymbolQuery(scope_kind="file", scope_relative_path="@Widget/Widget.m", view="physical", selector=SymbolQueryAllSelector())
    logical = replace(physical, view="logical", depth=1)
    directory = replace(logical, scope_kind="directory", scope_relative_path="@Widget")

    for query, admitted in ((physical, [declaration]), (logical, [declaration, method]), (directory, [declaration, method, nested])):
        server.send_request.return_value = {
            **_empty_symbol_query(),
            "scopeKind": query.scope_kind,
            "view": query.view,
            "failedFiles": diagnostics,
        }
        coverage = ls.request_symbol_query(query).coverage
        assert coverage.status == "partial"
        assert coverage.failed_count == 3
        assert coverage.failed_files == tuple(str(path.relative_to(root)) for path in admitted)
        assert len(coverage.dropped_diagnostics) == 3 - len(admitted)


def _link_directory(alias: Path, root: Path) -> None:
    try:
        alias.symlink_to(root, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            pytest.skip("Cannot create a workspace alias")
        subprocess.run(["cmd", "/c", "mklink", "/J", str(alias), str(root)], check=True, capture_output=True)


@pytest.mark.parametrize("redirect", ["file", "directory"])
@pytest.mark.parametrize("restore_callers", [False, True])
def test_untrusted_references_recheck_links_inside_the_workspace(tmp_path: Path, redirect: str, restore_callers: bool) -> None:
    """Reject a caller reached through a new link even when its target stays in the workspace."""
    ls, server, root = _setup_refs_with_status_server(tmp_path)
    ls.config = replace(ls.config, is_project_trusted=False)
    callers = _setup_sibling_references(root, server, 8)

    # restore a sparse set of callers before replacing a file or its parent
    if restore_callers:
        for path in callers[:6]:
            path.unlink()
        partial = ls.request_references_with_status("foo.m", 0, 9)
        assert [drop.reason for drop in partial.coverage.dropped_locations] == ["nonexistent_path"] * 6
        for path in callers[:6]:
            path.write_bytes(b"foo();\n")

    first = ls.request_references_with_status("foo.m", 0, 9)
    assert [loc["relativePath"] for loc in first.locations] == [str(path.relative_to(root)) for path in callers]

    # keep the same lexical paths and file contents
    if redirect == "directory":
        group = callers[0].parent
        original = group.rename(root / "original")
        _link_directory(group, original)
        expected = []
    else:
        original = callers[0].rename(root / callers[0].name)
        try:
            callers[0].symlink_to(original)
        except OSError:
            pytest.skip("Cannot create a file symlink")
        expected = callers[1:]

    second = ls.request_references_with_status("foo.m", 0, 9)
    assert [loc["relativePath"] for loc in second.locations] == [str(path.relative_to(root)) for path in expected]
    assert [drop.reason for drop in second.coverage.dropped_locations] == ["outside_repository"] * (len(callers) - len(expected))


@pytest.mark.parametrize("count", [4, 20])
def test_workspace_symbols_recheck_sibling_targets_and_preserve_wire_order(tmp_path: Path, count: int) -> None:
    """Apply ignores in a package and recheck its location on the next request."""
    import pathspec

    ls, server, root = _setup_refs_with_status_server(tmp_path, ignored_paths=["+pkg/calc3.m"])
    ls._ignore_spec = pathspec.PathSpec.from_lines(pathspec.patterns.GitWildMatchPattern, ls.config.ignored_paths)
    del cast(Any, ls).is_ignored_path
    package = root / "+pkg"
    package.mkdir()
    names = [f"calc{i}" for i in reversed(range(count))]
    groups = []
    for name in names:
        path = package / f"{name}.m"
        path.write_text(f"function {name}()\nend\n", encoding="utf-8")
        span = {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 9 + len(name)}}
        symbol = {"id": name, "kind": 12, "name": name, "namePath": name, "containerName": "pkg", "range": span, "selectionRange": span}
        groups.append({"revision": _make_closed_source_record(path), "symbols": [symbol]})

    server.send_request.return_value = {**_empty_symbol_query(), "matchedRootIds": names, "files": groups}
    query = SymbolQuery(scope_kind="workspace", selector=SymbolQueryAllSelector())
    first = ls.request_symbol_query(query)
    expected = [name for name in names if name != "calc3"]
    assert list(first.matched_root_ids) == expected
    assert [file.snapshot.relative_path for file in first.files] == [str(Path("+pkg") / f"{name}.m") for name in expected]
    assert [item.reason for item in first.coverage.dropped_locations] == ["ignored_path"]

    # redirect the same package to a folder outside the configured workspace
    external = package.rename(tmp_path / "external")
    _link_directory(package, external)
    second = ls.request_symbol_query(query)
    assert [item.reason for item in second.coverage.dropped_locations] == ["outside_repository"] * len(names)


def test_symbol_query_rejects_two_paths_to_one_admitted_file(tmp_path: Path) -> None:
    """A trusted directory link cannot give a file two revisions in the same query."""
    ls, server, root = _setup_refs_with_status_server(tmp_path)
    src = root / "src"
    src.mkdir()
    file = src / "demo.m"
    file.write_bytes(b"function demo()\nend\n")
    alias = root / "other"
    _link_directory(alias, src)
    records = [_make_closed_source_record(file), _make_closed_source_record(alias / "demo.m")]
    location = {"start": {"line": 0, "character": 9}, "end": {"line": 0, "character": 13}}
    groups = [
        {
            "revision": record,
            "symbols": [
                {
                    "id": str(index),
                    "kind": 12,
                    "name": "demo",
                    "namePath": "demo",
                    "containerName": "",
                    "range": location,
                    "selectionRange": location,
                }
            ],
        }
        for index, record in enumerate(records)
    ]
    response: dict[str, Any] = {
        "outcome": "analyzed",
        "limitations": [],
        "scopeKind": "workspace",
        "view": "physical",
        "matchedRootIds": ["0", "1"],
        "files": groups,
        "failedFiles": [],
        "skippedFiles": [],
    }
    server.send_request.return_value = response
    query = SymbolQuery(scope_kind="workspace", selector=SymbolQueryAllSelector(), view="physical")
    with pytest.raises(SolidLSPException, match="duplicate source"):
        ls.request_symbol_query(query)

    # Each file is admissible on its own. Combining the two results must still reject the alias.
    results = []
    for group in groups:
        server.send_request.return_value = {**response, "matchedRootIds": [group["symbols"][0]["id"]], "files": [group]}
        results.append(ls.request_symbol_query(query))
    first, second = results
    combined = replace(
        first,
        matched_root_ids=first.matched_root_ids + second.matched_root_ids,
        files=first.files + second.files,
    )
    with pytest.raises(StaleSymbolSourceError):
        ls.materialize_symbol_query_result(combined, include_body=False)


@pytest.mark.parametrize("case", ["duplicate", "stale"])
def test_definition_rejects_conflicting_revisions_after_workspace_admission(tmp_path: Path, case: str) -> None:
    ls, server, root = _setup_refs_with_status_server(tmp_path)
    path = root / "foo.m"
    path.write_bytes(b"function foo()\nend\n")
    alias = tmp_path / "alias"
    _link_directory(alias, root)
    other = alias / "foo.m"
    entities = [_v6_symbol_entity("alias", other, "foo")]
    records = [_make_closed_source_record(other)]
    if case == "duplicate":
        entities.append(_v6_symbol_entity("original", path, "foo"))
        records.append(_make_closed_source_record(path))
    else:
        records[0]["rawByteSha256"] = "0" * 64
    server.send_request.return_value = {
        "status": "resolved",
        "declarationIds": [item["id"] for item in entities],
        "files": [
            {
                "revision": record,
                "entities": [{k: v for k, v in item.items() if k != "uri"}],
            }
            for item, record in zip(entities, records, strict=True)
        ],
    }

    with pytest.raises(SolidLSPException, match="Invalid matlab/definitionWithStatus response"):
        ls.request_definition_with_status("foo.m", 0, 0)

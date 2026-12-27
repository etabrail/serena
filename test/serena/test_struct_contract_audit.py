# SPDX-License-Identifier: GPL-3.0-or-later

from solidlsp.field_analysis import FieldAnalysisCoverage, FieldCoverageCause, StructShapeFieldNode, StructShapeResult


def _complete_shape(fields: dict[str, StructShapeFieldNode], *, truncated_by_depth: bool = False) -> StructShapeResult:
    return StructShapeResult(
        coverage=FieldAnalysisCoverage(),
        unresolved_candidate_count=0,
        unresolved_candidates_received=0,
        site_mode="counts",
        max_depth=4,
        truncated_by_depth=truncated_by_depth,
        field_count=len(fields),
        fields=fields,
    )


def test_audit_contract_detects_missing_required_and_unchecked_conditional_reads() -> None:
    shape = _complete_shape(
        {
            "okField": StructShapeFieldNode(
                name="okField",
                path="okField",
                produced="always",
                consumed="required",
                has_existence_check=False,
                status="complete",
            ),
            "missingReq": StructShapeFieldNode(
                name="missingReq",
                path="missingReq",
                produced="never",
                consumed="required",
                has_existence_check=False,
                status="complete",
            ),
            "condUnchecked": StructShapeFieldNode(
                name="condUnchecked",
                path="condUnchecked",
                produced="conditional",
                consumed="required",
                has_existence_check=False,
                status="complete",
            ),
            "condChecked": StructShapeFieldNode(
                name="condChecked",
                path="condChecked",
                produced="conditional",
                consumed="required",
                has_existence_check=True,
                status="complete",
            ),
        }
    )

    audit = shape.audit_contract()
    assert audit.status == "complete"
    assert audit.skipped_partial_paths == ()
    assert [(f.kind, f.path) for f in audit.findings] == [
        ("unchecked_conditional_read", "condUnchecked"),
        ("missing_required_field", "missingReq"),
    ]


def test_audit_contract_keeps_read_and_write_coverage_independent() -> None:
    shape = _complete_shape(
        {
            "options": StructShapeFieldNode(
                name="options",
                path="options",
                produced="conditional",
                consumed="required",
                has_existence_check=False,
                status="complete",
                children={
                    "mode": StructShapeFieldNode(
                        name="mode",
                        path="options.mode",
                        produced="never",
                        consumed="required",
                        has_existence_check=False,
                        status="complete",
                    )
                },
            ),
            "unused": StructShapeFieldNode(
                name="unused",
                path="unused",
                produced="always",
                consumed="never",
                has_existence_check=False,
                status="complete",
            ),
        }
    )

    # incomplete reader coverage still permits both required-read findings
    shape.coverage = FieldAnalysisCoverage(causes=(FieldCoverageCause(kind="unresolved_candidates", affects=("consumed",)),))
    reads = shape.audit_contract(include_dead_writes=True)
    assert reads.status == "partial"
    assert [(finding.kind, finding.path) for finding in reads.findings] == [
        ("unchecked_conditional_read", "options"),
        ("missing_required_field", "options.mode"),
    ]
    assert reads.skipped_partial_paths == ("unused",)

    # incomplete producer coverage still permits the independent dead write
    shape.coverage = FieldAnalysisCoverage(causes=(FieldCoverageCause(kind="unresolved_candidates", affects=("produced",)),))
    writes = shape.audit_contract(include_dead_writes=True)
    assert writes.status == "partial"
    assert [(finding.kind, finding.path) for finding in writes.findings] == [("dead_write", "unused")]
    assert writes.skipped_partial_paths == ("options", "options.mode")


def test_audit_contract_dead_writes_skips_parent_containers_with_consumed_children() -> None:
    shape = _complete_shape(
        {
            "nested": StructShapeFieldNode(
                name="nested",
                path="nested",
                produced="always",
                consumed="never",  # MATLAB FieldPathEngine leaves parent container at consumed="never" when only child is read
                has_existence_check=False,
                status="complete",
                children={
                    "usedLeaf": StructShapeFieldNode(
                        name="usedLeaf",
                        path="nested.usedLeaf",
                        produced="always",
                        consumed="required",
                        has_existence_check=False,
                        status="complete",
                    ),
                    "unusedLeaf": StructShapeFieldNode(
                        name="unusedLeaf",
                        path="nested.unusedLeaf",
                        produced="always",
                        consumed="never",
                        has_existence_check=False,
                        status="complete",
                    ),
                },
            ),
            "checkedOnly": StructShapeFieldNode(
                name="checkedOnly",
                path="checkedOnly",
                produced="conditional",
                consumed="never",
                has_existence_check=True,
                status="complete",
            ),
        }
    )

    # Dead writes off by default
    default_audit = shape.audit_contract()
    assert default_audit.findings == ()

    # With include_dead_writes=True, `nested.unusedLeaf` is flagged while parent `nested` and `checkedOnly` are NOT!
    dead_audit = shape.audit_contract(include_dead_writes=True)
    assert dead_audit.status == "complete"
    assert [(f.kind, f.path) for f in dead_audit.findings] == [("dead_write", "nested.unusedLeaf")]


def test_audit_contract_abstains_on_partial_or_truncated_nodes() -> None:
    partial_shape = StructShapeResult(
        coverage=FieldAnalysisCoverage(
            causes=(FieldCoverageCause(kind="analysis_incomplete", affects=("produced",)),),
        ),
        unresolved_candidate_count=1,
        unresolved_candidates_received=0,
        site_mode="counts",
        max_depth=4,
        field_count=2,
        fields={
            "maybeMissing": StructShapeFieldNode(
                name="maybeMissing",
                path="maybeMissing",
                produced="never",
                consumed="required",
                has_existence_check=False,
                status="complete",
            ),
            "truncSub": StructShapeFieldNode(
                name="truncSub",
                path="truncSub",
                produced="always",
                consumed="never",
                has_existence_check=False,
                status="complete",
                truncated_by_depth=True,
            ),
        },
    )

    audit = partial_shape.audit_contract(include_dead_writes=True)
    assert audit.status == "partial"
    assert audit.findings == ()
    assert set(audit.skipped_partial_paths) == {"maybeMissing", "truncSub"}


def test_audit_contract_dead_write_abstains_on_truncated_descendant_and_propagates_consumed_ancestor() -> None:
    shape = _complete_shape(
        {
            "outerTrunc": StructShapeFieldNode(
                name="outerTrunc",
                path="outerTrunc",
                produced="always",
                consumed="never",
                has_existence_check=False,
                status="complete",
                children={
                    "deep": StructShapeFieldNode(
                        name="deep",
                        path="outerTrunc.deep",
                        produced="always",
                        consumed="never",
                        has_existence_check=False,
                        status="complete",
                        truncated_by_depth=True,
                    ),
                },
            ),
            "consumedContainer": StructShapeFieldNode(
                name="consumedContainer",
                path="consumedContainer",
                produced="always",
                consumed="required",
                has_existence_check=False,
                status="partial",  # skipped incomplete parent must still propagate consumption!
                children={
                    "childLeaf": StructShapeFieldNode(
                        name="childLeaf",
                        path="consumedContainer.childLeaf",
                        produced="always",
                        consumed="never",
                        has_existence_check=False,
                        status="complete",
                    ),
                },
            ),
            "deadContainer": StructShapeFieldNode(
                name="deadContainer",
                path="deadContainer",
                produced="always",
                consumed="never",
                has_existence_check=False,
                status="complete",
                children={
                    "redundantChild": StructShapeFieldNode(
                        name="redundantChild",
                        path="deadContainer.redundantChild",
                        produced="always",
                        consumed="never",
                        has_existence_check=False,
                        status="complete",
                    ),
                },
            ),
        }
    )

    audit = shape.audit_contract(include_dead_writes=True)
    assert audit.status == "partial"
    # No false dead_write on outerTrunc, no false dead_write on consumedContainer.childLeaf,
    # and no redundant cascading dead_write on deadContainer.redundantChild!
    assert [(f.kind, f.path) for f in audit.findings] == [("dead_write", "deadContainer")]
    assert "outerTrunc" in audit.skipped_partial_paths
    assert "outerTrunc.deep" in audit.skipped_partial_paths
    assert "consumedContainer" in audit.skipped_partial_paths


def test_audit_contract_root_truncation_no_cascading_missing_and_guard_site_fallback() -> None:
    from solidlsp.field_analysis import FieldSite, FieldSiteContext

    guard_site = FieldSite(
        context=FieldSiteContext(
            uri="file:///check.m",
            relative_path="check.m",
            expression="isfield(s, 'guardedReq')",
            enclosing_scope="check",
            syntax_kind="isfield",
            conditional=False,
        ),
        range={"start": {"line": 2, "character": 4}, "end": {"line": 2, "character": 27}},
    )
    shape = _complete_shape(
        {
            "missingParent": StructShapeFieldNode(
                name="missingParent",
                path="missingParent",
                produced="never",
                consumed="required",
                has_existence_check=False,
                status="complete",
                children={
                    "missingChild": StructShapeFieldNode(
                        name="missingChild",
                        path="missingParent.missingChild",
                        produced="never",
                        consumed="required",
                        has_existence_check=False,
                        status="complete",
                    ),
                },
            ),
            "guardedReq": StructShapeFieldNode(
                name="guardedReq",
                path="guardedReq",
                produced="never",
                consumed="required",
                has_existence_check=True,
                status="complete",
                readers=(),
                existence_checks=(guard_site,),
            ),
        },
        truncated_by_depth=True,
    )

    audit = shape.audit_contract()
    assert audit.status == "partial"
    # No redundant cascading missing_required_field for missingParent.missingChild
    assert [(f.kind, f.path) for f in audit.findings] == [
        ("missing_required_field", "guardedReq"),
        ("missing_required_field", "missingParent"),
    ]
    assert audit.findings[0].sites == (guard_site,)


def test_audit_contract_renderer_preserves_audit_on_flat_fallback() -> None:
    import json
    from types import SimpleNamespace

    from serena.repl.api.lsp_api import LspStructShape, LspStructShapeRenderer

    fields = {
        f"field_{i:02d}": StructShapeFieldNode(
            name=f"field_{i:02d}",
            path=f"field_{i:02d}",
            produced="always" if i > 0 else "never",
            consumed="required",
            has_existence_check=False,
            status="complete",
        )
        for i in range(12)
    }
    shape = _complete_shape(fields)
    fake_agent = SimpleNamespace(serena_config=SimpleNamespace(default_max_tool_answer_chars=20000))
    # Full tree is >2000 chars; budget 1100 triggers FLAT_PREFIX fallback while preserving contract_audit
    flat_renderer = LspStructShapeRenderer(fake_agent, max_answer_chars=1100)
    rendered = LspStructShape(shape, flat_renderer, audit_contract=True).represent()
    assert rendered.startswith(LspStructShapeRenderer.FLAT_PREFIX)
    payload = json.loads(rendered[len(LspStructShapeRenderer.FLAT_PREFIX) :])
    assert payload["contract_audit"]["status"] == "complete"
    assert payload["contract_audit"]["findings"] == [{"kind": "missing_required_field", "path": "field_00"}]

    # Ultra-tight budget triggers summary fallback while still preserving audit status/count
    summary_renderer = LspStructShapeRenderer(fake_agent, max_answer_chars=200)
    summary = LspStructShape(shape, summary_renderer, audit_contract=True).represent()
    assert "audit=complete[1]" in summary

    # M6: partial StructShapeResult tight budget fallback also preserves audit=partial[N]
    partial_shape = StructShapeResult(
        coverage=FieldAnalysisCoverage(causes=(FieldCoverageCause(kind="analysis_incomplete", affects=("consumed",)),)),
        unresolved_candidate_count=1,
        unresolved_candidates_received=0,
        site_mode="counts",
        max_depth=4,
        field_count=len(fields),
        fields=fields,
    )
    partial_summary = LspStructShape(
        partial_shape, LspStructShapeRenderer(fake_agent, max_answer_chars=240), audit_contract=True
    ).represent()
    assert "audit=partial[" in partial_summary

# SPDX-License-Identifier: GPL-3.0-or-later

from solidlsp.ls import (
    FieldAnalysisCoverage,
    FieldCoverageCause,
    StructShapeFieldNode,
    StructShapeResult,
)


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

"""MATLAB test-impact response records and cross-reference checks."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, cast, get_args

from solidlsp.language_servers.matlab_impact_request import MatlabImpactRequest
from solidlsp.language_servers.matlab_navigation_files import MatlabNavigationFiles, parse_string_list, proto_err
from solidlsp.language_servers.matlab_sources import MatlabSourceTable
from solidlsp.test_impact import (
    AuthoritativeTestImpactGapCode,
    AuthoritativeTestImpactGapStage,
    AuthoritativeTestImpactLimitation,
    AuthoritativeTestImpactUnsupportedCode,
    AuthoritativeTestSelectionKind,
)

_VALID_UNSUPPORTED_CODES = frozenset(get_args(AuthoritativeTestImpactUnsupportedCode))
_VALID_SELECTION_KINDS = frozenset(get_args(AuthoritativeTestSelectionKind))
_VALID_GAP_STAGES = frozenset(get_args(AuthoritativeTestImpactGapStage))
_VALID_GAP_CODES = frozenset(get_args(AuthoritativeTestImpactGapCode))
_VALID_LIMITATIONS = frozenset(get_args(AuthoritativeTestImpactLimitation))

_UNSUPPORTED_KEYS = frozenset({"outcome", "code"})
_ANALYZED_KEYS = frozenset(
    {
        "outcome",
        "files",
        "seedResults",
        "selections",
        "visitedSymbolCount",
        "analyzedNonTestCount",
        "gaps",
        "limitations",
        "failedFiles",
        "skippedFiles",
    }
)
_SEED_RESULT_KEYS = frozenset({"seedIndex", "rootIds"})
_BASE_SELECTION_KEYS = frozenset({"suiteId", "kind", "runnable", "chainIds"})
_METHOD_SELECTION_KEYS = _BASE_SELECTION_KEYS | {"procedure"}
_REQUIRED_GAP_KEYS = frozenset({"stage", "code"})
_GAP_ANCHOR_KEYS = frozenset({"seedIndex", "entityId", "uri"})
_ALLOWED_GAP_KEYS = _REQUIRED_GAP_KEYS | _GAP_ANCHOR_KEYS


@dataclass(frozen=True, kw_only=True)
class MatlabImpactRoots:
    seed_index: int
    root_ids: tuple[str, ...]


@dataclass(frozen=True, kw_only=True)
class MatlabImpactSelection:
    suite_id: str
    kind: AuthoritativeTestSelectionKind
    runnable: bool
    chain_ids: tuple[str, ...]
    procedure: str | None


@dataclass(frozen=True, kw_only=True)
class MatlabImpactGap:
    stage: AuthoritativeTestImpactGapStage
    code: AuthoritativeTestImpactGapCode
    seed_index: int | None
    entity_id: str | None
    uri: str | None


@dataclass(frozen=True, kw_only=True)
class MatlabImpactResponse:
    """Test-impact evidence with verified file references and seed origins."""

    request: MatlabImpactRequest
    files: MatlabNavigationFiles
    seed_results: tuple[MatlabImpactRoots, ...]
    selections: tuple[MatlabImpactSelection, ...]
    gaps: tuple[MatlabImpactGap, ...]
    visited_symbol_count: int
    analyzed_non_test_count: int
    limitations: tuple[AuthoritativeTestImpactLimitation, ...]
    failed_files: tuple[str, ...]
    skipped_files: tuple[str, ...]

    @classmethod
    def decode(cls, raw_response: object, request: MatlabImpactRequest) -> MatlabImpactResponse | AuthoritativeTestImpactUnsupportedCode:
        """Decode a complete analysis or the reason the server could not run it."""
        method = request.METHOD
        if not isinstance(raw_response, dict):
            raise proto_err(method, f"expected object, got {type(raw_response).__name__}.")
        payload = cast(dict[str, Any], raw_response)
        if any(value is None for value in payload.values()):
            raise proto_err(method, "top-level fields must not be null.")

        outcome = payload.get("outcome")
        if outcome == "unsupported":
            if payload.keys() != _UNSUPPORTED_KEYS:
                raise proto_err(method, f"unsupported outcome requires exact keys {sorted(_UNSUPPORTED_KEYS)}.")
            code = payload["code"]
            if not isinstance(code, str) or code not in _VALID_UNSUPPORTED_CODES:
                raise proto_err(method, f"invalid unsupported code {code!r}.")
            return cast(AuthoritativeTestImpactUnsupportedCode, code)

        if outcome != "analyzed":
            raise proto_err(method, f"invalid outcome {outcome!r}.")
        if payload.keys() != _ANALYZED_KEYS:
            raise proto_err(method, f"analyzed outcome requires exact keys {sorted(_ANALYZED_KEYS)}.")

        # check the response against the submitted sources and traversal budget
        files = MatlabNavigationFiles(payload["files"], method, sources=request.sources)
        roots = cls._parse_seed_results(payload["seedResults"], files, request.seed_count, method)
        selections = cls._parse_selections(payload["selections"], files, method)
        max_nodes = request.max_nodes
        visited_symbol_count = payload["visitedSymbolCount"]
        if type(visited_symbol_count) is not int or visited_symbol_count < 0 or visited_symbol_count > max_nodes:
            raise proto_err(method, f"visitedSymbolCount must be an integer in 0..{max_nodes}, got {visited_symbol_count!r}.")

        analyzed_non_test_count = payload["analyzedNonTestCount"]
        if type(analyzed_non_test_count) is not int or analyzed_non_test_count < 0 or analyzed_non_test_count > visited_symbol_count:
            raise proto_err(
                method,
                f"analyzedNonTestCount must be an integer in 0..{visited_symbol_count}, got {analyzed_non_test_count!r}.",
            )

        # validate all cross-references before applying project rules
        gaps = cls._parse_gaps(payload["gaps"], files, request.seed_count, method)
        limitations = cls._parse_limitations(payload["limitations"], method)
        failed, skipped = cls._parse_file_diagnostics(payload["failedFiles"], payload["skippedFiles"], method)
        response = cls(
            request=request,
            files=files,
            seed_results=tuple(roots),
            selections=tuple(selections),
            gaps=tuple(gaps),
            visited_symbol_count=visited_symbol_count,
            analyzed_non_test_count=analyzed_non_test_count,
            limitations=limitations,
            failed_files=failed,
            skipped_files=skipped,
        )
        response._check_links()
        return response

    def _check_links(self) -> None:
        """Require every chain to start at a seed and every entity to have a use."""
        method = self.request.METHOD
        visited_symbol_count = self.visited_symbol_count
        all_seed_root_ids = {root for seed in self.seed_results for root in seed.root_ids}
        referenced_ids = set(all_seed_root_ids)
        if visited_symbol_count < len(all_seed_root_ids):
            raise proto_err(
                method,
                f"visitedSymbolCount ({visited_symbol_count}) cannot be less than distinct seed root count ({len(all_seed_root_ids)}).",
            )
        for idx, sel in enumerate(self.selections):
            if sel.chain_ids[0] not in all_seed_root_ids:
                raise proto_err(method, f"selections[{idx}].chainIds[0] {sel.chain_ids[0]!r} does not identify any seed root.")
            referenced_ids.add(sel.suite_id)
            referenced_ids.update(sel.chain_ids)
        for gap in self.gaps:
            if gap.entity_id is not None:
                referenced_ids.add(gap.entity_id)
        self.files.require_exact_coverage(referenced_ids)

    @staticmethod
    def _parse_seed_results(
        raw: object,
        files: MatlabNavigationFiles,
        expected_seed_count: int,
        method: str,
    ) -> list[MatlabImpactRoots]:
        if not isinstance(raw, list):
            raise proto_err(method, "'seedResults' must be a list.")
        if len(raw) != expected_seed_count:
            raise proto_err(method, f"seedResults length {len(raw)} does not match submitted seed count {expected_seed_count}.")
        out: list[MatlabImpactRoots] = []
        for idx, raw_item in enumerate(raw):
            ctx = f"seedResults[{idx}]"
            if not isinstance(raw_item, dict):
                raise proto_err(method, f"{ctx} must be an object.")
            item = cast(dict[str, Any], raw_item)
            if item.keys() != _SEED_RESULT_KEYS or any(v is None for v in item.values()):
                raise proto_err(method, f"{ctx} must contain exact non-null keys {sorted(_SEED_RESULT_KEYS)}.")
            seed_index = item["seedIndex"]
            if type(seed_index) is not int or seed_index != idx:
                raise proto_err(method, f"{ctx}.seedIndex must equal {idx}, got {seed_index!r}.")
            root_ids = parse_string_list(item["rootIds"], method, f"{ctx}.rootIds")
            seen_roots: set[str] = set()
            for ridx, rid in enumerate(root_ids):
                if not rid or rid not in files:
                    raise proto_err(method, f"{ctx}.rootIds[{ridx}] {rid!r} not found in files.")
                if rid in seen_roots:
                    raise proto_err(method, f"{ctx}.rootIds contains duplicate id {rid!r}.")
                seen_roots.add(rid)
            out.append(MatlabImpactRoots(seed_index=seed_index, root_ids=tuple(root_ids)))
        return out

    @staticmethod
    def _parse_selections(raw: object, files: MatlabNavigationFiles, method: str) -> list[MatlabImpactSelection]:
        if not isinstance(raw, list):
            raise proto_err(method, "'selections' must be a list.")
        out: list[MatlabImpactSelection] = []
        for idx, raw_item in enumerate(raw):
            ctx = f"selections[{idx}]"
            if not isinstance(raw_item, dict):
                raise proto_err(method, f"{ctx} must be an object.")
            item = cast(dict[str, Any], raw_item)
            if any(v is None for v in item.values()):
                raise proto_err(method, f"{ctx} fields must not be null.")
            kind = item.get("kind")
            if not isinstance(kind, str) or kind not in _VALID_SELECTION_KINDS:
                raise proto_err(method, f"{ctx}.kind invalid: {kind!r}.")
            expected_keys = _METHOD_SELECTION_KEYS if kind == "unittest_method" else _BASE_SELECTION_KEYS
            if item.keys() != expected_keys:
                raise proto_err(method, f"{ctx} ({kind}) must contain exact keys {sorted(expected_keys)}.")
            suite_id = item["suiteId"]
            if not isinstance(suite_id, str) or not suite_id or suite_id not in files:
                raise proto_err(method, f"{ctx}.suiteId {suite_id!r} not found in files.")
            runnable = item["runnable"]
            if type(runnable) is not bool:
                raise proto_err(method, f"{ctx}.runnable must be a boolean.")
            chain_ids = parse_string_list(item["chainIds"], method, f"{ctx}.chainIds")
            if not chain_ids:
                raise proto_err(method, f"{ctx}.chainIds must be non-empty.")
            seen_chain_ids: set[str] = set()
            for cidx, cid in enumerate(chain_ids):
                if not cid or cid not in files:
                    raise proto_err(method, f"{ctx}.chainIds[{cidx}] {cid!r} not found in files.")
                if cid in seen_chain_ids:
                    raise proto_err(method, f"{ctx}.chainIds contains duplicate id {cid!r}.")
                seen_chain_ids.add(cid)
            procedure: str | None = None
            if kind == "unittest_method":
                raw_proc = item["procedure"]
                if not isinstance(raw_proc, str) or not raw_proc.strip():
                    raise proto_err(method, f"{ctx}.procedure must be a non-blank string.")
                procedure = raw_proc
            out.append(
                MatlabImpactSelection(
                    suite_id=suite_id,
                    kind=cast(AuthoritativeTestSelectionKind, kind),
                    runnable=runnable,
                    chain_ids=tuple(chain_ids),
                    procedure=procedure,
                )
            )
        return out

    @staticmethod
    def _parse_gaps(
        raw: object,
        files: MatlabNavigationFiles,
        seed_count: int,
        method: str,
    ) -> list[MatlabImpactGap]:
        if not isinstance(raw, list):
            raise proto_err(method, "'gaps' must be a list.")
        out: list[MatlabImpactGap] = []
        seen_gaps: set[tuple[str, str, int | None, str | None, str | None]] = set()
        for idx, raw_item in enumerate(raw):
            ctx = f"gaps[{idx}]"
            if not isinstance(raw_item, dict):
                raise proto_err(method, f"{ctx} must be an object.")
            item = cast(dict[str, Any], raw_item)
            keys = item.keys()
            if not keys >= _REQUIRED_GAP_KEYS or not keys <= _ALLOWED_GAP_KEYS:
                raise proto_err(method, f"{ctx} has invalid keys {sorted(keys)}.")
            if any(v is None for v in item.values()):
                raise proto_err(method, f"{ctx} fields must not be null.")

            anchors = keys & _GAP_ANCHOR_KEYS
            if len(anchors) > 1:
                raise proto_err(method, f"{ctx} cannot carry multiple anchors {sorted(anchors)}.")

            stage = item["stage"]
            if not isinstance(stage, str) or stage not in _VALID_GAP_STAGES:
                raise proto_err(method, f"{ctx}.stage invalid: {stage!r}.")
            code = item["code"]
            if not isinstance(code, str) or code not in _VALID_GAP_CODES:
                raise proto_err(method, f"{ctx}.code invalid: {code!r}.")

            seed_index: int | None = None
            entity_id: str | None = None
            uri: str | None = None
            uri_key: str | None = None

            if "seedIndex" in item:
                si = item["seedIndex"]
                if type(si) is not int or si < 0 or si >= seed_count:
                    raise proto_err(method, f"{ctx}.seedIndex must be in 0..{seed_count - 1}, got {si!r}.")
                seed_index = si
            elif stage == "seed":
                raise proto_err(method, f"{ctx} with stage='seed' requires seedIndex.")

            if "entityId" in item:
                eid = item["entityId"]
                if not isinstance(eid, str) or not eid or eid not in files:
                    raise proto_err(method, f"{ctx}.entityId {eid!r} not found in files.")
                entity_id = eid

            if "uri" in item:
                raw_uri = item["uri"]
                if not isinstance(raw_uri, str):
                    raise proto_err(method, f"{ctx}.uri must be a file:// URI string.")
                try:
                    uri_key = MatlabSourceTable.checked_file_key(raw_uri)
                except (ValueError, OSError) as exc:
                    raise proto_err(method, f"{ctx}.uri invalid: {exc}") from exc
                uri = raw_uri

            dedup_key = (stage, code, seed_index, entity_id, uri_key)
            if dedup_key in seen_gaps:
                raise proto_err(method, f"duplicate gap at {ctx}.")
            seen_gaps.add(dedup_key)

            out.append(
                MatlabImpactGap(
                    stage=cast(AuthoritativeTestImpactGapStage, stage),
                    code=cast(AuthoritativeTestImpactGapCode, code),
                    seed_index=seed_index,
                    entity_id=entity_id,
                    uri=uri,
                )
            )
        return out

    @staticmethod
    def _parse_limitations(raw: object, method: str) -> tuple[AuthoritativeTestImpactLimitation, ...]:
        items = parse_string_list(raw, method, "limitations")
        if len(set(items)) != len(items) or items != sorted(items) or not set(items).issubset(_VALID_LIMITATIONS):
            raise proto_err(method, "limitations must be a distinct lexically sorted list of supported limitation codes.")
        return tuple(cast(AuthoritativeTestImpactLimitation, item) for item in items)

    @staticmethod
    def _parse_file_diagnostics(
        raw_failed: object,
        raw_skipped: object,
        method: str,
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        failed = parse_string_list(raw_failed, method, "failedFiles")
        skipped = parse_string_list(raw_skipped, method, "skippedFiles")
        if failed != sorted(failed) or skipped != sorted(skipped):
            raise proto_err(method, "failedFiles and skippedFiles must be lexically sorted.")
        failed_keys: set[str] = set()
        for idx, uri in enumerate(failed):
            try:
                key = MatlabSourceTable.checked_file_key(uri)
            except (ValueError, OSError) as exc:
                raise proto_err(method, f"failedFiles[{idx}] invalid URI: {exc}") from exc
            if key in failed_keys:
                raise proto_err(method, f"failedFiles contains duplicate file {uri!r}.")
            failed_keys.add(key)
        skipped_keys: set[str] = set()
        for idx, uri in enumerate(skipped):
            try:
                key = MatlabSourceTable.checked_file_key(uri)
            except (ValueError, OSError) as exc:
                raise proto_err(method, f"skippedFiles[{idx}] invalid URI: {exc}") from exc
            if key in skipped_keys:
                raise proto_err(method, f"skippedFiles contains duplicate file {uri!r}.")
            if key in failed_keys:
                raise proto_err(method, f"skippedFiles overlaps with failedFiles on {uri!r}.")
            skipped_keys.add(key)
        return tuple(failed), tuple(skipped)

# SPDX-License-Identifier: GPL-3.0-or-later
"""
The implementation of language server (LSP)-backed operations.
"""

import json
import logging
import os
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal

from serena.code_editor import LanguageServerCodeEditor
from serena.lsp.lsp_diagnostics import GroupedDiagnostics
from serena.symbol import (
    DefiningLanguageServerSymbolResult,
    ImplementingLanguageServerSymbolsResult,
    LanguageServerSymbol,
    LanguageServerSymbolDictGrouper,
    LanguageServerSymbolQueryResult,
    LanguageServerSymbolRetriever,
    ReferenceInLanguageServerSymbol,
    ReferencingLanguageServerSymbolsResult,
    SymbolDictGrouper,
    format_navigation_coverage,
)
from serena.test_impact import ImpactedTestsResult, TestImpactAnalyzer
from serena.tools import (
    ApplyCodeActionTool,
    FindDeclarationTool,
    FindFieldPathUsagesTool,
    FindImpactedTestsTool,
    FindImplementationsTool,
    FindOutgoingCallsTool,
    FindReferencingSymbolsTool,
    FindSymbolTool,
    FindTypeHierarchyTool,
    FormatFileTool,
    GetCodeActionsTool,
    GetDiagnosticsForFileTool,
    GetDiagnosticsForSymbolTool,
    GetStructShapeTool,
    GetSymbolsOverviewTool,
    RenameSymbolTool,
    RestartLanguageServerTool,
    SafeDeleteSymbol,
)
from serena.util.text_utils import LineType, MatchedConsecutiveLines, TextLine, TextOutputUtils, find_text_coordinates
from serena.workspace_read import ReferenceDisplay, WorkspaceRead
from solidlsp.field_analysis import (
    FieldPathCompletenessStatus,
    FieldPathUsagesResult,
    FieldSite,
    FieldSiteContext,
    FieldUsageSite,
    StructContractAudit,
    StructShapeFieldNode,
    StructShapeResult,
    StructShapeSiteMode,
)
from solidlsp.ls import CodeActionItem
from solidlsp.ls_utils import PathUtils, TextUtils
from solidlsp.lsp_protocol_handler.lsp_types import Range, SymbolKind
from solidlsp.navigation import (
    AuthoritativeNavigation,
    AuthoritativeOutgoingResult,
    BoundPositionTarget,
    CallEdge,
    ExternalNavigationTarget,
    FileExternalTarget,
    NavigationEntity,
    NavigationPosition,
    NavigationRange,
    ReferenceCoverage,
    ResolvedCallSite,
    WorkspaceCallee,
)
from solidlsp.symbol_source import StaleSymbolSourceError, SymbolSourceSnapshot, SymbolSourceVerifier, VerifiedSourceView

from ..facade import SUCCESS_RESULT, FacadeApi, ReferencedType, facade_method
from ..representable import Renderer, RepresentableViaRenderer

if TYPE_CHECKING:
    from serena.agent import SerenaAgent

log = logging.getLogger(__name__)


def _match_commonmark_backtick_fence(line: str) -> tuple[int, str] | None:
    """
    Matches a CommonMark backtick fence candidate line (0-3 leading ASCII spaces followed
    by >= 3 backticks), returning `(run_len, rest_after_backticks)` or `None`.
    """
    raw = line.rstrip("\r")
    indent = 0
    while indent < len(raw) and raw[indent] == " ":
        indent += 1
    if indent > 3:
        return None
    after_indent = raw[indent:]
    if not after_indent.startswith("```"):
        return None
    run_len = len(after_indent) - len(after_indent.lstrip("`"))
    return run_len, after_indent[run_len:]


def _find_unclosed_backtick_fence(markdown: str) -> str | None:
    """
    Returns the closing backtick delimiter required to balance an unclosed CommonMark
    backtick code fence in `markdown`, or `None` if all fences are closed.
    """
    open_len: int | None = None
    for line in markdown.splitlines():
        candidate = _match_commonmark_backtick_fence(line)
        if candidate is None:
            continue
        run_len, rest = candidate
        if open_len is None:
            # Per CommonMark, backtick fence info strings cannot contain backticks
            if "`" not in rest:
                open_len = run_len
        elif run_len >= open_len and rest.strip() == "":
            open_len = None
    return ("`" * open_len) if open_len is not None else None


def _bound_external_declaration_info(info: str, max_chars: int) -> str:
    """
    Bounds appended external declaration hover info to at most `max_chars` UTF-16 code units
    without splitting surrogate pairs or leaving unclosed Markdown code fences.
    """
    # Strip any lone UTF-16 surrogate code points so output is always valid UTF-8/UTF-16
    sanitized_chars = [ch for ch in info.strip() if not (0xD800 <= ord(ch) <= 0xDFFF)]
    cleaned = "".join(sanitized_chars)
    if not cleaned:
        return ""

    total_utf16_units = sum(2 if ord(ch) > 0xFFFF else 1 for ch in cleaned)
    unclosed_delim = _find_unclosed_backtick_fence(cleaned)
    fence_repair_suffix = f"\n{unclosed_delim}" if unclosed_delim is not None else ""
    if total_utf16_units + len(fence_repair_suffix) <= max_chars:
        return f"{cleaned}{fence_repair_suffix}"

    suffix = "\n\n...(truncated)"
    max_fence_run = max(
        (cand[0] for ln in cleaned.splitlines() if (cand := _match_commonmark_backtick_fence(ln)) is not None),
        default=3,
    )
    worst_case_close_len = 1 + max_fence_run + len(suffix)
    budget = max(0, max_chars - worst_case_close_len)

    kept: list[str] = []
    used_units = 0
    for ch in cleaned:
        ch_units = 2 if ord(ch) > 0xFFFF else 1
        if used_units + ch_units > budget:
            break
        kept.append(ch)
        used_units += ch_units

    prefix = "".join(kept).rstrip()
    nl_idx = prefix.rfind("\n")
    if nl_idx >= int(len(prefix) * 0.65):
        prefix = prefix[:nl_idx].rstrip()

    open_after = _find_unclosed_backtick_fence(prefix)
    final_suffix = f"\n{open_after}{suffix}" if open_after is not None else suffix
    return f"{prefix}{final_suffix}"


class LspSymbolCollection(RepresentableViaRenderer):
    """
    A collection of symbols (`LanguageServerSymbol`) retrieved via the language server.
    """

    symbols: list[LanguageServerSymbol]
    completeness_warning: str | None
    query_result: LanguageServerSymbolQueryResult | None

    def __init__(
        self,
        symbols: list[LanguageServerSymbol],
        renderer: "LspSymbolCollectionRenderer",
        info_by_symbol: dict[LanguageServerSymbol, str] | None = None,
        completeness_warning: str | None = None,
        query_result: LanguageServerSymbolQueryResult | None = None,
    ):
        """
        :param symbols: the list of symbols
        :param renderer: the renderer to use for representing the collection
        :param info_by_symbol: additional (hover-like) info per symbol, if requested
        :param completeness_warning: optional warning surfaced when symbol results are partial or unsupported
        :param query_result: optional typed symbol query result carrying completeness metadata
        """
        super().__init__(renderer)
        self.symbols = symbols
        self.info_by_symbol_ = info_by_symbol or {}
        self.completeness_warning = completeness_warning
        self.query_result = query_result

    def __len__(self) -> int:
        return len(self.symbols)

    def relative_path_to_name_paths_(self) -> dict[str, list[str]]:
        result: defaultdict[str, list[str]] = defaultdict(list)
        for s in self.symbols:
            result[s.location.relative_path or "unknown"].append(s.get_name_path())
        return result


class LspSymbol(RepresentableViaRenderer):
    """
    A single symbol retrieved via the language server (see `LspSymbolCollection` for the symbol's interface).
    """

    symbol: LanguageServerSymbol

    def __init__(self, symbol: LanguageServerSymbol, renderer: "LspSymbolRenderer", info: str | None = None):
        """
        :param symbol: the symbol
        :param renderer: the renderer to use for representing the symbol
        :param info: additional (hover-like) info on the symbol, if requested
        """
        super().__init__(renderer)
        self.symbol = symbol
        self.info_ = info


@dataclass(kw_only=True)
class SymbolOutputParams:
    name_path: bool = True
    qualified_name: bool = False
    name: bool = False
    kind: bool = False
    location: bool = False
    depth: int = 0
    body_location: bool = False
    children_body: bool = False
    children_name: bool | None = None
    children_name_path: bool | None = None
    relative_path: bool = False
    include_body: bool = False
    include_info: bool = False
    child_inclusion_predicate: Callable[[LanguageServerSymbol], bool] | None = None


class LspSymbolCollectionRenderer(Renderer[LspSymbolCollection]):
    """
    Renders a symbol collection as (optionally grouped) JSON according to the output parameters, falling back
    to a mapping from files to name paths if the length limit is exceeded.
    """

    def __init__(
        self,
        agent: "SerenaAgent",
        max_answer_chars: int,
        output_params: SymbolOutputParams,
        grouper: SymbolDictGrouper | None = None,
    ):
        super().__init__(agent, max_answer_chars)
        self._output_params = output_params
        self._grouper = grouper

    def symbol_dicts_(
        self, symbols: list[LanguageServerSymbol], info_by_symbol: dict[LanguageServerSymbol, str]
    ) -> list[LanguageServerSymbol.OutputDict]:
        """
        :param symbols: the symbols to convert
        :param info_by_symbol: additional info to include per symbol, if any
        :return: the dict representations of the symbols according to the output parameters (including the info)
        """
        p = self._output_params
        symbol_dicts = [
            s.to_dict(
                kind=p.kind,
                name_path=p.name_path,
                qualified_name=p.qualified_name,
                name=p.name,
                location=p.location,
                relative_path=p.relative_path,
                body_location=p.body_location,
                depth=p.depth,
                body=p.include_body,
                children_body=p.children_body,
                children_name=p.children_name,
                children_name_path=p.children_name_path,
                child_inclusion_predicate=p.child_inclusion_predicate,
            )
            for s in symbols
        ]
        for s, s_dict in zip(symbols, symbol_dicts, strict=True):
            if symbol_info := info_by_symbol.get(s):
                # In python 3.15 we could specify extra_items=True in the TypedDict definition,
                # https://peps.python.org/pep-0728/
                # If we ever upgrade to 3.15, we can remove the type: ignore[typeddict-unknown-key]
                s_dict["info"] = symbol_info
        return symbol_dicts

    def _group(self, symbol_dicts: list[LanguageServerSymbol.OutputDict]) -> Any:
        return self._grouper.group(symbol_dicts) if self._grouper is not None else symbol_dicts

    def render(self, obj: LspSymbolCollection) -> str:
        warning = obj.completeness_warning
        warning_prefix = f"{warning}\n" if warning else ""

        def create_short_result_relative_path_to_name_paths() -> str:
            return f"{warning_prefix}Shortened result:\n{TextOutputUtils.to_json(obj.relative_path_to_name_paths_())}"

        result = f"{warning_prefix}{self._to_json(self._group(self.symbol_dicts_(obj.symbols, obj.info_by_symbol_)))}"
        rendered = self._limit_length(result, shortened_result_factories=[create_short_result_relative_path_to_name_paths])
        if warning and warning not in rendered:
            return f"{warning}\n{rendered}"
        return rendered


class LspSymbolRenderer(Renderer[LspSymbol]):
    """
    Renders a single symbol as JSON, using a collection renderer for the conversion.
    """

    def __init__(self, agent: "SerenaAgent", max_answer_chars: int, collection_renderer: LspSymbolCollectionRenderer):
        super().__init__(agent, max_answer_chars)
        self._collection_renderer = collection_renderer

    def render(self, obj: LspSymbol) -> str:
        info_by_symbol = {obj.symbol: obj.info_} if obj.info_ else {}
        symbol_dict = self._collection_renderer.symbol_dicts_([obj.symbol], info_by_symbol)[0]
        return self._limit_length(self._to_json(symbol_dict))


class LspSymbolsOverviewRenderer(LspSymbolCollectionRenderer):
    """
    Renders a file's symbol overview, falling back to a depth-0 overview and finally symbol counts by kind
    if the length limit is exceeded.
    """

    def render(self, obj: LspSymbolCollection) -> str:
        warning = obj.completeness_warning
        warning_prefix = f"{warning}\n" if warning else ""
        symbol_dicts = self.symbol_dicts_(obj.symbols, obj.info_by_symbol_)
        result = f"{warning_prefix}{self._to_json(self._group(symbol_dicts))}"

        def make_kind_counts() -> str:
            kind_names = [d.get("kind", "unknown") for d in symbol_dicts]
            return f"{warning_prefix}Symbol counts by kind:\n{self._to_json(Counter(kind_names))}"

        shortened_results: list[Callable[[], str]] = [make_kind_counts]
        if self._output_params.depth > 0:

            def make_depth_0_result() -> str:
                depth_0_dicts = [d.copy() for d in symbol_dicts]
                for d in depth_0_dicts:
                    d.pop("children", None)
                return f"{warning_prefix}Depth 0 overview:\n{self._to_json(self._group(depth_0_dicts))}"

            shortened_results.insert(0, make_depth_0_result)

        rendered = self._limit_length(result, shortened_result_factories=shortened_results)
        if warning and warning not in rendered:
            return f"{warning}\n{rendered}"
        return rendered


class LspReferenceCollection(RepresentableViaRenderer):
    """
    Confirmed references with known owners and the full search coverage in ``result.coverage``.
    """

    references: list[ReferenceInLanguageServerSymbol]
    result: ReferencingLanguageServerSymbolsResult
    completeness_warning: str | None

    def __init__(
        self,
        references: list[ReferenceInLanguageServerSymbol],
        contents_around_references: list[str],
        renderer: "LspReferenceCollectionRenderer",
        completeness_warning: str | None = None,
        result: ReferencingLanguageServerSymbolsResult | None = None,
    ):
        """
        :param references: the confirmed references
        :param contents_around_references: for each reference, the code around it (for display)
        :param renderer: the renderer to use for representing the collection
        :param completeness_warning: optional warning surfaced when reference results are partial or unsupported
        :param result: confirmed references and their search coverage
        """
        if len(references) != len(contents_around_references):
            raise ValueError(
                f"Expected contents_around_references length ({len(contents_around_references)}) "
                f"to match references length ({len(references)})."
            )
        super().__init__(renderer)
        synced_refs = list(references)
        self.references = synced_refs
        self.result = (
            replace(result, references=list(synced_refs))
            if result is not None
            else ReferencingLanguageServerSymbolsResult(references=list(synced_refs))
        )
        self.contents_around_references_ = list(contents_around_references)
        self.completeness_warning = completeness_warning

    def __len__(self) -> int:
        return len(self.references)


class LspReferenceCollectionRenderer(Renderer[LspReferenceCollection]):
    """
    Renders references as grouped JSON including the code around each reference, falling back to
    references without code, per-file counts and finally the total count if the length limit is exceeded.
    A bounded evidence section reports possible matches, confirmed references with unknown owners,
    failed or skipped files, and dropped evidence.
    """

    DEFAULT_MAX_UNRESOLVED_SITES = 25
    DEFAULT_MAX_FAILED_FILES = 20
    DEFAULT_MAX_SKIPPED_FILES = 20
    MAX_EXPRESSION_CHARS = 160
    MAX_REASON_CHARS = 240
    RANGE_CONVENTION = "0-based line and UTF-16 character offsets"

    def __init__(self, agent: "SerenaAgent", max_answer_chars: int, grouper: SymbolDictGrouper, display: ReferenceDisplay | None = None):
        super().__init__(agent, max_answer_chars)
        self._grouper = grouper
        self._display = display

    @staticmethod
    def _truncate_text(text: str, max_chars: int) -> str:
        compact = " ".join(text.split())
        if len(compact) <= max_chars:
            return compact
        return f"{compact[: max_chars - 3]}..."

    @staticmethod
    def _format_evidence_path(path: str | None) -> str:
        """Display repository-relative paths without disclosing raw URIs."""
        if not path or path.lower().startswith("file:") or "://" in path:
            return "<unresolved_path>"
        return path

    @staticmethod
    def _has_incomplete_evidence(coverage: ReferenceCoverage) -> bool:
        return bool(
            coverage.unresolved_candidates
            or coverage.unresolved_owners
            or coverage.failed_files
            or coverage.skipped_files
            or coverage.dropped_locations
            or coverage.dropped_diagnostics
        )

    def _build_evidence_payload(
        self,
        coverage: ReferenceCoverage,
        *,
        max_sites: int,
        max_failed_files: int,
        max_skipped_files: int,
        include_expression: bool = True,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": coverage.status,
            "symbol_scope": coverage.symbol_scope,
            "non_exhaustive": True,
        }

        # give possible matches priority within the shared display limit
        candidates = coverage.unresolved_candidates[:max_sites]
        owners = coverage.unresolved_owners[: max_sites - len(candidates)]
        if candidates or owners:
            payload["range_coordinates"] = self.RANGE_CONVENTION

        # keep separate totals for possible matches and confirmed sites with unknown owners
        shown: dict[str, list[dict[str, Any]]] = {"unresolved_candidates": [], "unresolved_owners": []}
        for candidate in candidates:
            item: dict[str, Any] = {
                "relative_path": self._format_evidence_path(candidate.relative_path),
                "range": candidate.range.to_lsp_range(),
            }
            if include_expression:
                item["expression"] = self._truncate_text(candidate.expression, self.MAX_EXPRESSION_CHARS)
            item["reason"] = self._truncate_text(candidate.reason, self.MAX_REASON_CHARS)
            shown["unresolved_candidates"].append(item)
        for occurrence in owners:
            reason = occurrence.unresolved_owner_reason or "Physical owner symbol could not be determined."
            shown["unresolved_owners"].append(
                {
                    "relative_path": self._format_evidence_path(occurrence.relative_path),
                    "range": occurrence.range.to_lsp_range(),
                    "reason": self._truncate_text(reason, self.MAX_REASON_CHARS),
                }
            )
        for key, total in coverage.unresolved_counts.items():
            if total:
                payload[f"{key}_total"] = total
                if total > len(shown[key]):
                    payload[f"{key}_omitted"] = total - len(shown[key])
                if shown[key]:
                    payload[key] = shown[key]

        if coverage.failed_files:
            total_failed = len(coverage.failed_files)
            shown_failed = coverage.failed_files[:max_failed_files] if max_failed_files > 0 else []
            omitted_failed = total_failed - len(shown_failed)
            payload["failed_files_total"] = total_failed
            if omitted_failed > 0:
                payload["failed_files_omitted"] = omitted_failed
            if shown_failed:
                payload["failed_files"] = [self._format_evidence_path(f) for f in shown_failed]

        if coverage.skipped_files:
            total_skipped = len(coverage.skipped_files)
            shown_skipped = coverage.skipped_files[:max_skipped_files] if max_skipped_files > 0 else []
            omitted_skipped = total_skipped - len(shown_skipped)
            payload["skipped_files_total"] = total_skipped
            if omitted_skipped > 0:
                payload["skipped_files_omitted"] = omitted_skipped
            if shown_skipped:
                payload["skipped_files"] = [self._format_evidence_path(f) for f in shown_skipped]

        if coverage.dropped_locations:
            # Never disclose raw outside/symlinked/ignored paths or URIs in rendered output
            payload["dropped_locations_count"] = len(coverage.dropped_locations)
            payload["dropped_location_reasons"] = dict(sorted(Counter(d.reason for d in coverage.dropped_locations).items()))
        if coverage.dropped_diagnostics:
            payload["dropped_diagnostic_reasons"] = dict(sorted(Counter(d.reason for d in coverage.dropped_diagnostics).items()))

        return payload

    def _format_evidence_section(self, payload: dict[str, Any]) -> str:
        if "range_coordinates" in payload:
            header = "Incomplete reference evidence (0-based line/character; non-exhaustive — additional unresolved references may exist):"
        else:
            header = "Incomplete reference evidence (non-exhaustive — additional unresolved references may exist):"
        return f"\n\n{header}\n{self._to_json(payload)}"

    def _fit_evidence_section(
        self,
        coverage: ReferenceCoverage,
        budget: int,
        *,
        allow_counts_only: bool = True,
    ) -> str | None:
        if budget <= 0:
            return None

        def _render_counts(n_sites: int, n_failed: int, n_skipped: int, *, include_expr: bool) -> str:
            return self._format_evidence_section(
                self._build_evidence_payload(
                    coverage,
                    max_sites=n_sites,
                    max_failed_files=n_failed,
                    max_skipped_files=n_skipped,
                    include_expression=include_expr,
                )
            )

        cap_sites = min(sum(coverage.unresolved_counts.values()), self.DEFAULT_MAX_UNRESOLVED_SITES)
        cap_failed = min(len(coverage.failed_files), self.DEFAULT_MAX_FAILED_FILES)
        cap_skipped = min(len(coverage.skipped_files), self.DEFAULT_MAX_SKIPPED_FILES)
        has_list_items = (cap_sites + cap_failed + cap_skipped) > 0

        full_section = _render_counts(cap_sites, cap_failed, cap_skipped, include_expr=True)
        if len(full_section) <= budget:
            return full_section

        counts_only = _render_counts(0, 0, 0, include_expr=True)
        if len(counts_only) > budget:
            return None

        def _fit_sites_given(n_failed: int, n_skipped: int) -> tuple[int, bool, str | None]:
            if cap_sites == 0:
                return 0, True, None
            for try_expr in (True, False):
                lo, hi = 1, cap_sites
                fit = 0
                fit_sec: str | None = None
                while lo <= hi:
                    mid = (lo + hi) // 2
                    sec = _render_counts(mid, n_failed, n_skipped, include_expr=try_expr)
                    if len(sec) <= budget:
                        fit = mid
                        fit_sec = sec
                        lo = mid + 1
                    else:
                        hi = mid - 1
                if fit > 0:
                    return fit, try_expr, fit_sec
            return 0, True, None

        # Reserve up to 2 slots each for failed_files and skipped_files so unresolved sites do not starve file gaps
        best_section = counts_only
        n_failed = 0
        n_skipped = 0
        for target in range(1, min(cap_failed, 2) + 1):
            trial_sec = _render_counts(0, target, n_skipped, include_expr=True)
            if len(trial_sec) <= budget:
                n_failed = target
                best_section = trial_sec
            else:
                break
        for target in range(1, min(cap_skipped, 2) + 1):
            trial_sec = _render_counts(0, n_failed, target, include_expr=True)
            if len(trial_sec) <= budget:
                n_skipped = target
                best_section = trial_sec
            else:
                break

        n_sites, include_expr, trial_sec_opt = _fit_sites_given(n_failed, n_skipped)
        if trial_sec_opt is not None:
            best_section = trial_sec_opt
        elif cap_sites > 0 and (n_failed > 1 or n_skipped > 1):
            # If reserving 2 file slots prevented even 1 site from fitting, trim reservation to 1 each
            reduced_failed = min(n_failed, 1)
            reduced_skipped = min(n_skipped, 1)
            alt_sites, alt_expr, alt_sec = _fit_sites_given(reduced_failed, reduced_skipped)
            if alt_sec is not None:
                n_failed = reduced_failed
                n_skipped = reduced_skipped
                n_sites = alt_sites
                include_expr = alt_expr
                best_section = alt_sec

        # Expand failed_files and skipped_files up to their caps with any leftover budget
        if n_failed < cap_failed:
            lo, hi = n_failed + 1, cap_failed
            while lo <= hi:
                mid = (lo + hi) // 2
                sec = _render_counts(n_sites, mid, n_skipped, include_expr=include_expr)
                if len(sec) <= budget:
                    n_failed = mid
                    best_section = sec
                    lo = mid + 1
                else:
                    hi = mid - 1

        if n_skipped < cap_skipped:
            lo, hi = n_skipped + 1, cap_skipped
            while lo <= hi:
                mid = (lo + hi) // 2
                sec = _render_counts(n_sites, n_failed, mid, include_expr=include_expr)
                if len(sec) <= budget:
                    n_skipped = mid
                    best_section = sec
                    lo = mid + 1
                else:
                    hi = mid - 1

        if has_list_items and (n_sites + n_failed + n_skipped) == 0 and not allow_counts_only:
            return None
        return best_section

    @staticmethod
    def _reference_dict(ref: ReferenceInLanguageServerSymbol, context: str) -> dict[str, Any]:
        item: dict[str, Any] = {**ref.symbol.to_dict(kind=True, relative_path=True, depth=0, body=False, body_location=True)}
        item["content_around_reference"] = context
        return item

    def _render_files(self, obj: LspReferenceCollection, display: ReferenceDisplay) -> str:
        # Group only fresh files. Keep file order from the complete, admitted response.
        fresh = []
        for ref, context in zip(obj.references, obj.contents_around_references_, strict=True):
            if ref.get_relative_path() not in display.members:
                fresh.append(self._reference_dict(ref, context))
        grouped = self._grouper.group(fresh)
        assert isinstance(grouped, dict)
        for path, values in grouped.items():
            display.members[path] = self._to_json({path: values})[1:-1]
        return "{" + ", ".join(display.members[path] for path in display.contexts) + "}"

    def render(self, obj: LspReferenceCollection) -> str:
        budget = self._get_max_answer_chars()
        if budget <= 0:
            raise ValueError(f"max_answer_chars must be positive; got: max_answer_chars={budget}")

        if self._display is not None and self._grouper.groups_by_file and not obj.completeness_warning:
            text = self._render_files(obj, self._display)
            if len(text) <= budget:
                return text
            # Shortening needs the complete set of summaries. Do not retain an oversized display.
            self._display.members.clear()
            self._display.contexts.clear()

        reference_dicts = []
        ref_summaries = []
        for ref, content_around_ref in zip(obj.references, obj.contents_around_references_, strict=True):
            ref_dict = self._reference_dict(ref, content_around_ref)
            reference_dicts.append(ref_dict)
            ref_summaries.append(
                {
                    "name_path": ref_dict.get("name_path"),
                    "kind": ref_dict.get("kind"),
                    "relative_path": ref_dict.get("relative_path"),
                    "reference_line": ref.line,
                }
            )

        warning = obj.completeness_warning
        warning_prefix = f"{warning}\n" if warning else ""
        grouped_refs_json = self._to_json(self._grouper.group(reference_dicts))

        coverage = obj.result.coverage
        if not self._has_incomplete_evidence(coverage):
            result = f"{warning_prefix}{grouped_refs_json}"

            # shortened result closures, from least to most aggressive shortening
            def make_refs_without_context() -> str:
                return (
                    f"{warning_prefix}References without surrounding lines:\n"
                    f"{self._to_json(self._grouper.group([dict(s) for s in ref_summaries]))}"
                )

            def make_per_file_counts() -> str:
                counts = Counter(str(r["relative_path"]) for r in ref_summaries)
                return f"{warning_prefix}Reference counts per file:\n{self._to_json(counts)}"

            def make_summary() -> str:
                return f"{warning_prefix}Found {len(ref_summaries)} references."

            rendered = self._limit_length(
                result,
                shortened_result_factories=[make_refs_without_context, make_per_file_counts, make_summary],
            )
            if warning and warning not in rendered:
                return f"{warning}\n{rendered}"
            return rendered

        full_evidence = self._format_evidence_section(
            self._build_evidence_payload(
                coverage,
                max_sites=self.DEFAULT_MAX_UNRESOLVED_SITES,
                max_failed_files=self.DEFAULT_MAX_FAILED_FILES,
                max_skipped_files=self.DEFAULT_MAX_SKIPPED_FILES,
                include_expression=True,
            )
        )
        full_result = f"{warning_prefix}{grouped_refs_json}{full_evidence}"
        if len(full_result) <= budget:
            return full_result

        too_long_msg = TextOutputUtils.format_too_long_message(len(full_result))
        fixed_overhead = len(too_long_msg) + 1  # "{too_long_msg}\n"

        def _try_tier(prefix: str, *, allow_fit: bool, allow_counts_only: bool = True) -> str | None:
            if not allow_fit:
                candidate = f"{too_long_msg}\n{prefix}{full_evidence}"
                return candidate if len(candidate) <= budget else None
            remaining = budget - fixed_overhead - len(prefix)
            fitted = self._fit_evidence_section(coverage, remaining, allow_counts_only=allow_counts_only)
            if fitted is None:
                return None
            candidate = f"{too_long_msg}\n{prefix}{fitted}"
            return candidate if len(candidate) <= budget else None

        if obj.references:
            no_ctx_prefix = (
                f"{warning_prefix}References without surrounding lines:\n"
                f"{self._to_json(self._grouper.group([dict(s) for s in ref_summaries]))}"
            )
            counts = Counter(str(r["relative_path"]) for r in ref_summaries)
            per_file_prefix = f"{warning_prefix}Reference counts per file:\n{self._to_json(counts)}"
            summary_prefix = f"{warning_prefix}Found {len(ref_summaries)} references."

            for prefix, allow_fit, allow_counts_only in (
                (no_ctx_prefix, False, False),
                (no_ctx_prefix, True, False),
                (per_file_prefix, True, False),
                (summary_prefix, True, True),
            ):
                if (rendered_tier := _try_tier(prefix, allow_fit=allow_fit, allow_counts_only=allow_counts_only)) is not None:
                    return rendered_tier
        else:
            empty_prefix = f"{warning_prefix}{grouped_refs_json}"
            if (rendered_tier := _try_tier(empty_prefix, allow_fit=True, allow_counts_only=True)) is not None:
                return rendered_tier

        # retain the counts in the warning when the evidence section cannot fit
        if warning:
            return f"{warning_prefix}{too_long_msg}\nDetailed evidence omitted."
        omitted_parts = [f"{key}={count}" for key, count in coverage.unresolved_counts.items() if count]
        if coverage.failed_files:
            omitted_parts.append(f"failed_files={len(coverage.failed_files)}")
        if coverage.skipped_files:
            omitted_parts.append(f"skipped_files={len(coverage.skipped_files)}")
        if coverage.dropped_locations:
            omitted_parts.append(f"dropped_locations={len(coverage.dropped_locations)}")
        if coverage.dropped_diagnostics:
            omitted_parts.append(f"dropped_diagnostics={len(coverage.dropped_diagnostics)}")
        omitted_note = f"\nOmitted evidence: {', '.join(omitted_parts)}." if omitted_parts else ""
        return f"{warning_prefix}{too_long_msg}{omitted_note}"


class LspDiagnostics(RepresentableViaRenderer):
    """
    Diagnostics grouped as `relative_path -> severity -> name_path -> diagnostics`; see `grouped.get_dict()`.

    `completeness_warning` is set if the language server has not reported on all inspected files, in which case
    the absence of diagnostics does not imply the absence of problems.
    """

    grouped: GroupedDiagnostics
    completeness_warning: str | None

    def __init__(self, grouped: GroupedDiagnostics, renderer: "LspDiagnosticsRenderer", completeness_warning: str | None = None):
        """
        :param grouped: the grouped diagnostics
        :param renderer: the renderer to use for representing the diagnostics
        :param completeness_warning: optional warning surfaced when the language server has not reported on all inspected files
        """
        super().__init__(renderer)
        self.grouped = grouped
        self.completeness_warning = completeness_warning


class LspDiagnosticsRenderer(Renderer[LspDiagnostics]):
    def render(self, obj: LspDiagnostics) -> str:
        rendered = self._limit_length(self._to_json(obj.grouped.get_dict()))
        return f"{obj.completeness_warning}\n{rendered}" if obj.completeness_warning else rendered


@dataclass(frozen=True)
class _AnalysisAnswer:
    """Fit the warning and evidence together, with whole facts for short answers."""

    status: str
    warning: str | None
    facts: tuple[str, ...]
    standalone: str | None = None

    @classmethod
    def unsupported(cls, reason: str, dropped_diagnostics: int = 0) -> "_AnalysisAnswer":
        """Show the explanation once, in the JSON body or in a standalone warning."""
        facts = (f"dropped_diagnostics={dropped_diagnostics}",) if dropped_diagnostics else ()
        warning = " ".join(("WARNING: unsupported", *facts))
        return cls("unsupported", warning, facts, f"{warning} {' '.join(reason.split())}")

    def fit(self, budget: int, bodies: Iterator[str]) -> str:
        """Preserve the warning and the most detailed result that fits the answer limit."""
        if budget <= 0:
            raise ValueError(f"max_answer_chars must be positive, got {budget}")
        if self.status != "complete" and budget < len("WARNING:"):
            raise ValueError("max_answer_chars must be at least 8 for analysis warnings.")

        warning = self.warning
        prefix = f"{warning}\n" if warning else ""
        text = f"WARNING: {self.status}" if warning else self.status
        # each JSON body already contains all coverage facts
        compact_answer = None
        for body in bodies:
            if len(prefix) + len(body) <= budget:
                return prefix + body
            if warning and compact_answer is None and len(text) + 1 + len(body) <= budget:
                compact_answer = f"{text}\n{body}"
        if compact_answer is not None:
            return compact_answer
        if self.standalone and len(self.standalone) <= budget:
            return self.standalone

        # retain the status and as many whole coverage facts as fit
        if len(text) > budget:
            return "WARNING:" if warning else self.status[:budget]
        for part in self.facts:
            if len(text) + 1 + len(part) <= budget:
                text += " " + part
        return text


def _site_start(line: int, character: int) -> dict[str, int]:
    """Format one zero-based line and UTF-16 start column."""
    return {"line": line, "character": character}


@dataclass(frozen=True)
class _FieldAnswer:
    """Coverage, admitted examples and final answer length for a field analysis."""

    result: FieldPathUsagesResult | StructShapeResult

    @staticmethod
    def to_json(payload: dict[str, Any]) -> str:
        """Omit JSON padding so more field data fits within the answer limit."""
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    @staticmethod
    def site_start(site_range: Range) -> dict[str, int]:
        """Format zero-based line and UTF-16 start column for one rendered site."""
        start = site_range["start"]
        return _site_start(start["line"], start["character"])

    def header(self, *, summary: bool = False) -> dict[str, Any]:
        """Include coverage and either the full selection or its compact target label."""
        res = self.result
        data: dict[str, Any] = {
            "status": res.status,
            "coverage_causes": [{"kind": cause.kind, "affects": list(cause.affects)} for cause in res.coverage.causes],
            "unresolved_candidate_count": res.unresolved_candidate_count,
            "unresolved_candidates_omitted": res.unresolved_candidates_omitted,
            "unresolved_candidates_filtered": res.unresolved_candidates_filtered,
            "unresolved_candidates_retained": len(res.unresolved_candidates),
            "filtered_occurrence_count": res.coverage.filtered_occurrence_count,
        }
        if res.dropped_diagnostics:
            data["dropped_diagnostics_count"] = len(res.dropped_diagnostics)
        if res.coverage.unsupported_reason:
            data["unsupported_reason"] = res.coverage.unsupported_reason
        if isinstance(res, StructShapeResult):
            data.update(
                field_count=res.field_count,
                truncated_by_depth=res.truncated_by_depth,
                truncated_by_field_limit=res.truncated_by_field_limit,
            )

        query = res.query
        if summary:
            data["target"] = None
            if query is not None:
                data["target"] = f"{query.root_variable}.{query.display_path}" if query.segments else query.root_variable
            return data

        data["workspace_scope"] = res.workspace_scope
        if query is not None:
            data["query"] = {
                "relative_path": query.relative_path,
                **_FieldAnswer.site_start(query.range),
                "root_variable": query.root_variable,
                "segments": query.segments,
                "enclosing_scope": query.enclosing_scope,
                "origins": query.origins,
            }
        return data

    def details(self, *, include_expression: bool) -> dict[str, Any]:
        """Display source details only for admitted examples."""
        res = self.result
        data: dict[str, Any] = {}
        if res.unresolved_candidates:
            data["unresolved_candidates"] = [
                {
                    "relative_path": cand.relative_path or cand.uri,
                    **_FieldAnswer.site_start(cand.range),
                    "category": cand.category,
                    "kind": cand.kind,
                    "reason": cand.reason,
                    **({"expression": cand.expression} if include_expression else {}),
                }
                for cand in res.unresolved_candidates
            ]
        if res.failed_files:
            data["failed_files"] = list(res.failed_files)
        if res.skipped_files:
            data["skipped_files"] = list(res.skipped_files)
        if res.dropped_diagnostics:
            counts = Counter((d.kind, d.reason) for d in res.dropped_diagnostics)
            data["dropped_diagnostics"] = [
                {"kind": kind, "reason": reason, "count": count} for (kind, reason), count in sorted(counts.items())
            ]
        if res.dropped_locations:
            data["dropped_locations_count"] = len(res.dropped_locations)
            data["dropped_locations"] = [{"reason": d.reason} for d in res.dropped_locations]
        return data

    def _summary(self) -> Iterator[str]:
        """Yield counts first, then independent causes with no source text."""
        res = self.result
        if isinstance(res, StructShapeResult):
            yield f"fields={res.field_count}"
        yield f"unresolved={res.unresolved_candidate_count}"
        if res.unresolved_candidates_omitted:
            yield f"omitted={res.unresolved_candidates_omitted}"
        if res.unresolved_candidates_filtered:
            yield f"filtered={res.unresolved_candidates_filtered}"
        if res.coverage.filtered_occurrence_count:
            yield f"filtered_sites={res.coverage.filtered_occurrence_count}"
        if isinstance(res, StructShapeResult):
            if res.truncated_by_field_limit:
                yield "field_limit=true"
            if res.truncated_by_depth:
                yield "truncated_by_depth=true"
        if res.failed_files:
            yield f"failed_files={len(res.failed_files)}"
        if res.skipped_files:
            yield f"skipped_files={len(res.skipped_files)}"
        if res.dropped_diagnostics:
            yield f"dropped_diagnostics={len(res.dropped_diagnostics)}"
        for cause in res.coverage.causes:
            if cause.kind not in {"unresolved_candidates", "field_limit", "failed_files", "skipped_files"}:
                yield cause.kind

    def _warning(self) -> str | None:
        """Describe the coverage of an analyzed result."""
        res = self.result
        if res.status == "complete":
            return None
        if isinstance(res, FieldPathUsagesResult):
            label = "Field-path"
            categories = [
                f"producers={res.producer_status}[{len(res.producers)}]",
                f"readers={res.reader_status}[{len(res.readers)}]",
                f"existence_checks={res.existence_check_status}[{len(res.existence_checks)}]",
            ]
        else:
            label = "Struct-shape"
            categories = [f"produced={res.produced_status}", f"consumed={res.consumed_status}"]
        details = ", ".join([*categories, *self._summary()])
        return f"WARNING: {label} results are {res.status} ({details})"

    def fit(self, budget: int, bodies: Iterator[str], *, extra_summary_parts: Sequence[str] = ()) -> str:
        """Give coverage facts priority over known occurrence counts."""
        res = self.result
        if res.coverage.unsupported_reason is not None:
            return _AnalysisAnswer.unsupported(res.coverage.unsupported_reason, len(res.dropped_diagnostics)).fit(budget, bodies)

        parts = list(self._summary())
        if isinstance(res, FieldPathUsagesResult):
            parts.extend(
                [
                    f"producers={len(res.producers)}",
                    f"readers={len(res.readers)}",
                    f"existence_checks={len(res.existence_checks)}",
                ]
            )
        if extra_summary_parts:
            parts.extend(extra_summary_parts)
        warning = self._warning()
        standalone = warning
        if warning is not None and extra_summary_parts:
            extra_str = ", ".join(extra_summary_parts)
            standalone = f"{warning[:-1]}, {extra_str})" if warning.endswith(")") else f"{warning} ({extra_str})"
        return _AnalysisAnswer(res.status, warning, tuple(parts), standalone=standalone).fit(budget, bodies)


class _FieldSiteContexts:
    """Index admitted display contexts in first-use order for one detailed answer."""

    def __init__(self) -> None:
        self._ids: dict[FieldSiteContext, int] = {}

    def reference(self, site: FieldSite) -> dict[str, int]:
        context_id = self._ids.setdefault(site.context, len(self._ids))
        return {"context_id": context_id, **_FieldAnswer.site_start(site.range)}

    def serialize(self) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        for context in self._ids:
            entry: dict[str, Any] = {
                "relative_path": context.relative_path,
                "expression": context.expression,
                "enclosing_scope": context.enclosing_scope,
                "syntax_kind": context.syntax_kind,
                "conditional": context.conditional,
            }
            if context.via_helper is not None:
                entry["via_helper"] = context.via_helper
            entries.append(entry)
        return entries


class LspFieldPathUsages(RepresentableViaRenderer):
    """
    Cross-file struct field-path producers, readers, and existence checks with per-category completeness metadata.
    """

    result: FieldPathUsagesResult

    def __init__(
        self,
        result: FieldPathUsagesResult,
        renderer: "LspFieldPathUsagesRenderer",
    ):
        super().__init__(renderer)
        self.result = result


class LspFieldPathUsagesRenderer(Renderer[LspFieldPathUsages]):
    """
    Renders struct field-path usages as compact grouped JSON (0-based line and UTF-16 start character columns)
    with explicit completeness banners and progressive length-limiting fallbacks that always preserve warnings.
    """

    COMPACT_PREFIX = "Compact field-path usages:\n"
    COUNTS_PREFIX = "Field-path usage counts per file:\n"
    _MIN_OCCURRENCE_CHARS = len('{"line":0,"character":0,"match_role":"exact"}')

    def __init__(self, agent: "SerenaAgent", max_answer_chars: int):
        super().__init__(agent, max_answer_chars)

    class _SourceLines:
        """Index repeated admitted source text in first-use order."""

        def __init__(self) -> None:
            self._ids: dict[tuple[str, int, str], int] = {}

        def reference(self, occurrence: FieldUsageSite) -> int:
            assert occurrence.snippet is not None
            key = (occurrence.context.relative_path, occurrence.range["start"]["line"], occurrence.snippet)
            return self._ids.setdefault(key, len(self._ids))

        def serialize(self) -> list[dict[str, Any]]:
            return [{"relative_path": relative_path, "line": line, "snippet": snippet} for relative_path, line, snippet in self._ids]

    @staticmethod
    def _serialize_occurrence(
        occ: FieldUsageSite,
        *,
        include_expression: bool,
        include_snippets: bool,
        source_lines: _SourceLines | None = None,
        site_contexts: _FieldSiteContexts | None = None,
    ) -> dict[str, Any]:
        context = occ.context
        if site_contexts is None:
            entry: dict[str, Any] = {
                **_FieldAnswer.site_start(occ.range),
                "scope": context.enclosing_scope,
                "syntax_kind": context.syntax_kind,
                "match_role": occ.match_role,
                "conditional": context.conditional,
            }
            if include_expression:
                entry["expression"] = context.expression
        else:
            entry = {**site_contexts.reference(occ), "match_role": occ.match_role}
        if occ.origin_label is not None:
            entry["origin_label"] = occ.origin_label
        if site_contexts is None and context.via_helper is not None:
            entry["via_helper"] = context.via_helper
        if include_snippets and occ.snippet is not None:
            if source_lines is None:
                entry["snippet"] = occ.snippet
            else:
                entry["source_line"] = source_lines.reference(occ)
        return entry

    def _serialize_category(
        self,
        occurrences: list[FieldUsageSite],
        status: FieldPathCompletenessStatus,
        *,
        include_expression: bool,
        include_snippets: bool,
        source_lines: _SourceLines | None = None,
        site_contexts: _FieldSiteContexts | None = None,
    ) -> dict[str, Any]:
        by_file: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for occ in occurrences:
            by_file[occ.context.relative_path].append(
                self._serialize_occurrence(
                    occ,
                    include_expression=include_expression,
                    include_snippets=include_snippets,
                    source_lines=source_lines,
                    site_contexts=site_contexts,
                )
            )
        return {
            "status": status,
            "count": len(occurrences),
            "by_file": dict(by_file),
        }

    def _build_payload(
        self,
        obj: LspFieldPathUsages,
        *,
        include_expression: bool,
        include_snippets: bool,
        source_lines: _SourceLines | None = None,
        site_contexts: _FieldSiteContexts | None = None,
    ) -> dict[str, Any]:
        res = obj.result
        answer = _FieldAnswer(res)
        payload = answer.header()
        payload["producers"] = self._serialize_category(
            res.producers,
            res.producer_status,
            include_expression=include_expression,
            include_snippets=include_snippets,
            source_lines=source_lines,
            site_contexts=site_contexts,
        )
        payload["readers"] = self._serialize_category(
            res.readers,
            res.reader_status,
            include_expression=include_expression,
            include_snippets=include_snippets,
            source_lines=source_lines,
            site_contexts=site_contexts,
        )
        payload["existence_checks"] = self._serialize_category(
            res.existence_checks,
            res.existence_check_status,
            include_expression=include_expression,
            include_snippets=include_snippets,
            source_lines=source_lines,
            site_contexts=site_contexts,
        )
        payload.update(answer.details(include_expression=include_expression))
        if site_contexts is not None:
            payload["site_contexts"] = site_contexts.serialize()
        if source_lines is not None:
            payload["source_lines"] = source_lines.serialize()
        return payload

    def _bodies(self, obj: LspFieldPathUsages, budget: int) -> Iterator[str]:
        """Group usage sites by file and omit detail progressively."""
        res = obj.result
        # skip all site-listing forms when even minimal occurrence objects exceed the budget
        occurrence_count = len(res.producers) + len(res.readers) + len(res.existence_checks)
        if occurrence_count * self._MIN_OCCURRENCE_CHARS <= budget:
            snippet_lower_bound = 0
            snippet_keys: set[tuple[str, int, str]] = set()
            snippet_count = 0
            context_keys: set[FieldSiteContext] = set()
            for occurrences in (res.producers, res.readers, res.existence_checks):
                for site in occurrences:
                    context_keys.add(site.context)
                    if res.snippets_included and site.snippet is not None:
                        snippet_lower_bound += len(site.snippet)
                        snippet_count += 1
                        snippet_keys.add((site.context.relative_path, site.range["start"]["line"], site.snippet))
            if snippet_lower_bound <= budget:
                yield _FieldAnswer.to_json(self._build_payload(obj, include_expression=True, include_snippets=True))
            share_snippets = snippet_count > len(snippet_keys)
            share_contexts = len(context_keys) < occurrence_count
            if share_snippets:
                source_lines = self._SourceLines()
                shared = self._build_payload(obj, include_expression=True, include_snippets=True, source_lines=source_lines)
                yield _FieldAnswer.to_json(shared)
            if share_contexts:
                shared_contexts = self._build_payload(
                    obj, include_expression=True, include_snippets=True, site_contexts=_FieldSiteContexts()
                )
                yield _FieldAnswer.to_json(shared_contexts)
            if share_snippets and share_contexts:
                combined = self._build_payload(
                    obj,
                    include_expression=True,
                    include_snippets=True,
                    source_lines=self._SourceLines(),
                    site_contexts=_FieldSiteContexts(),
                )
                yield _FieldAnswer.to_json(combined)
            compact = self._build_payload(obj, include_expression=False, include_snippets=False)
            yield f"{self.COMPACT_PREFIX}{_FieldAnswer.to_json(compact)}"

        def counts(occurrences: list[FieldUsageSite], status: FieldPathCompletenessStatus) -> dict[str, Any]:
            return {
                "status": status,
                "count": len(occurrences),
                "per_file": dict(Counter(occ.context.relative_path for occ in occurrences)),
            }

        summary = {
            **_FieldAnswer(res).header(summary=True),
            "producers": counts(res.producers, res.producer_status),
            "readers": counts(res.readers, res.reader_status),
            "existence_checks": counts(res.existence_checks, res.existence_check_status),
        }
        yield f"{self.COUNTS_PREFIX}{_FieldAnswer.to_json(summary)}"

    def render(self, obj: LspFieldPathUsages) -> str:
        budget = self._get_max_answer_chars()
        return _FieldAnswer(obj.result).fit(budget, self._bodies(obj, budget))


class LspCodeActions(RepresentableViaRenderer):
    """Available LSP code actions for a file or line range."""

    actions: list[CodeActionItem]

    def __init__(self, actions: list[CodeActionItem], renderer: "LspCodeActionsRenderer"):
        super().__init__(renderer)
        self.actions = actions


class LspCodeActionsRenderer(Renderer[LspCodeActions]):
    """Renders available LSP code actions as compact JSON with progressive length reduction."""

    @staticmethod
    def _serialize_action(action: CodeActionItem, *, include_diagnostics: bool = True, minimal: bool = False) -> dict[str, Any]:
        if minimal:
            return {
                "action_id": action.action_id,
                "title": action.title,
                "is_applicable_edit": action.is_applicable_edit,
            }
        entry: dict[str, Any] = {
            "action_id": action.action_id,
            "title": action.title,
        }
        if action.kind is not None:
            entry["kind"] = action.kind
        if action.is_preferred:
            entry["is_preferred"] = True
        entry["is_applicable_edit"] = action.is_applicable_edit
        if action.is_resolvable:
            entry["is_resolvable"] = True
        if action.disabled_reason is not None:
            entry["disabled_reason"] = action.disabled_reason
        if action.requires_confirmation:
            entry["requires_confirmation"] = True
            if action.confirmation_descriptions:
                entry["confirmation_descriptions"] = list(action.confirmation_descriptions)
        if include_diagnostics and action.diagnostic_messages:
            entry["diagnostics"] = list(action.diagnostic_messages)
        if action.command_id is not None:
            entry["command_id"] = action.command_id
        return entry

    def render(self, obj: LspCodeActions) -> str:
        full_payload = [self._serialize_action(a, include_diagnostics=True) for a in obj.actions]
        return self._limit_length(
            self._to_json(full_payload),
            shortened_result_factories=[
                lambda: self._to_json([self._serialize_action(a, include_diagnostics=False) for a in obj.actions]),
                lambda: self._to_json([self._serialize_action(a, minimal=True) for a in obj.actions]),
                lambda: f"{len(obj.actions)} code action(s) available; pass start_line/end_line or only_kinds to narrow.",
            ],
        )


class LspFormatFileResult(RepresentableViaRenderer):
    """Outcome of an LSP document/range formatting operation."""

    result: LanguageServerCodeEditor.FormatFileResult

    def __init__(self, result: LanguageServerCodeEditor.FormatFileResult, renderer: "LspFormatFileRenderer"):
        super().__init__(renderer)
        self.result = result


class LspFormatFileRenderer(Renderer[LspFormatFileResult]):
    """Renders formatting summary or dry-run diff while preserving the summary header under truncation."""

    def render(self, obj: LspFormatFileResult) -> str:
        res = obj.result
        if not res.changed:
            return f"No formatting changes needed for '{res.relative_path}'."
        header = (
            f"Dry-run formatting preview for '{res.relative_path}' ({res.num_edits} edit(s)):"
            if res.dry_run
            else f"Formatted '{res.relative_path}' ({res.num_edits} edit(s) applied)."
        )
        if res.dry_run and res.diff:
            return self._limit_length(
                f"{header}\n{res.diff}",
                shortened_result_factories=[
                    lambda: f"{header}\n(diff omitted due to max_answer_chars; pass a larger max_answer_chars to view the full diff)",
                    lambda: header,
                ],
            )
        return header


class LspApplyCodeActionResult(RepresentableViaRenderer):
    """Outcome of applying an LSP code action."""

    result: LanguageServerCodeEditor.ApplyCodeActionResult

    def __init__(self, result: LanguageServerCodeEditor.ApplyCodeActionResult, renderer: "LspApplyCodeActionRenderer"):
        super().__init__(renderer)
        self.result = result


class LspApplyCodeActionRenderer(Renderer[LspApplyCodeActionResult]):
    """Renders applied code-action summary or dry-run diff while preserving the summary header under truncation."""

    def render(self, obj: LspApplyCodeActionResult) -> str:
        res = obj.result
        if not res.changed:
            return f"Code action {res.title!r} ({res.action_id}) resulted in no file changes."
        affected_display = ", ".join(res.affected_files) or res.relative_path
        header = (
            (
                f"Dry-run preview for code action {res.title!r} ({res.action_id}) affecting {affected_display}:"
                if res.diff
                else f"Dry-run preview for code action {res.title!r} ({res.action_id}) affecting {affected_display} (non-text file operation; no textual diff)."
            )
            if res.dry_run
            else f"Applied code action {res.title!r} ({res.action_id}) to {affected_display}."
        )
        if res.dry_run and res.diff:
            return self._limit_length(
                f"{header}\n{res.diff}",
                shortened_result_factories=[
                    lambda: f"{header}\n(diff omitted due to max_answer_chars; pass a larger max_answer_chars to view the full diff)",
                    lambda: header,
                ],
            )
        return header


class LspStructShape(RepresentableViaRenderer):
    """Structured cross-file struct contract (produced & consumed field tree) with completeness metadata."""

    result: StructShapeResult
    audit_contract: bool
    include_dead_writes: bool

    def __init__(
        self,
        result: StructShapeResult,
        renderer: "LspStructShapeRenderer",
        *,
        audit_contract: bool = False,
        include_dead_writes: bool = False,
    ):
        super().__init__(renderer)
        self.result = result
        self.audit_contract = audit_contract
        self.include_dead_writes = include_dead_writes


class LspStructShapeRenderer(Renderer[LspStructShape]):
    """
    Render cross-file struct shape trees as compact JSON with zero-based line and UTF-16 start character columns.
    """

    COMPACT_PREFIX = "Compact struct shape (sites omitted):\n"
    FLAT_PREFIX = "Flat struct shape map:\n"
    _MIN_FLAT_ENTRY_BASE_CHARS = len('"":"p=never,c=never"')

    def __init__(self, agent: "SerenaAgent", max_answer_chars: int):
        super().__init__(agent, max_answer_chars)

    def _serialize_field_node(self, node: StructShapeFieldNode, contexts: _FieldSiteContexts | None) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "produced": node.produced,
            "consumed": node.consumed,
            "has_existence_check": node.has_existence_check,
            "status": node.status,
            "producer_count": node.producer_count,
            "reader_count": node.reader_count,
            "existence_check_count": node.existence_check_count,
        }
        if node.truncated_by_depth:
            entry["truncated_by_depth"] = True
        if contexts is not None:
            if node.producers:
                entry["producers"] = [contexts.reference(s) for s in node.producers]
            if node.readers:
                entry["readers"] = [contexts.reference(s) for s in node.readers]
            if node.existence_checks:
                entry["existence_checks"] = [contexts.reference(s) for s in node.existence_checks]
        if node.children:
            entry["children"] = {k: self._serialize_field_node(child, contexts) for k, child in node.children.items()}
        return entry

    @staticmethod
    def _serialize_contract_audit(
        audit: StructContractAudit,
        *,
        contexts: _FieldSiteContexts | None,
        compact: bool = False,
    ) -> dict[str, Any]:
        if compact:
            payload: dict[str, Any] = {
                "status": audit.status,
                "include_dead_writes": audit.include_dead_writes,
                "findings": [{"kind": f.kind, "path": f.path} for f in audit.findings],
            }
            if audit.skipped_partial_paths:
                payload["skipped_partial_paths"] = list(audit.skipped_partial_paths)
            return payload
        audit_payload: dict[str, Any] = {
            "status": audit.status,
            "include_dead_writes": audit.include_dead_writes,
            "findings": [
                {
                    "kind": f.kind,
                    "path": f.path,
                    "produced": f.produced,
                    "consumed": f.consumed,
                    "has_existence_check": f.has_existence_check,
                    "reason": f.reason,
                    **({"sites": [contexts.reference(s) for s in f.sites]} if contexts is not None and f.sites else {}),
                }
                for f in audit.findings
            ],
        }
        if audit.skipped_partial_paths:
            audit_payload["skipped_partial_paths"] = list(audit.skipped_partial_paths)
        return audit_payload

    def _build_payload(
        self,
        obj: LspStructShape,
        *,
        contexts: _FieldSiteContexts | None,
        audit: StructContractAudit | None,
    ) -> dict[str, Any]:
        res = obj.result
        answer = _FieldAnswer(res)
        payload: dict[str, Any] = {
            **answer.header(),
            "produced_status": res.produced_status,
            "consumed_status": res.consumed_status,
            "max_depth": res.max_depth,
        }

        # index only the sites retained in this rendering
        payload["fields"] = {k: self._serialize_field_node(v, contexts) for k, v in res.fields.items()}
        if audit is not None:
            payload["contract_audit"] = self._serialize_contract_audit(audit, contexts=contexts)
        if contexts is not None:
            payload["site_contexts"] = contexts.serialize()

        payload.update(answer.details(include_expression=True))
        return payload

    @classmethod
    def _flatten_fields(cls, fields: dict[str, StructShapeFieldNode], out: dict[str, str]) -> None:
        for node in fields.values():
            parts = [f"p={node.produced}", f"c={node.consumed}"]
            if node.has_existence_check:
                parts.append("chk")
            if node.status != "complete":
                parts.append(node.status)
            if node.truncated_by_depth:
                parts.append("trunc")
            out[node.path] = ",".join(parts)
            if node.children:
                cls._flatten_fields(node.children, out)

    @classmethod
    def _min_flat_body_chars(cls, fields: dict[str, StructShapeFieldNode]) -> int:
        # bound the smallest body form from the flat entry template; every tree form is larger
        total = 0
        count = 0
        stack = list(fields.values())
        while stack:
            node = stack.pop()
            count += 1
            total += len(node.path) + cls._MIN_FLAT_ENTRY_BASE_CHARS
            if node.children:
                stack.extend(node.children.values())
        if count == 0:
            return 0
        return len(cls.FLAT_PREFIX) + total + (count - 1)

    def _bodies(self, obj: LspStructShape, budget: int, audit: StructContractAudit | None) -> Iterator[str]:
        """Prefer the requested tree, then omit sites and flatten field paths."""
        res = obj.result
        # skip all body forms when even minimal flat entries exceed the budget
        if self._min_flat_body_chars(res.fields) > budget:
            return
        if res.site_mode == "sampled":
            yield _FieldAnswer.to_json(self._build_payload(obj, contexts=_FieldSiteContexts(), audit=audit))
            compact = _FieldAnswer.to_json(self._build_payload(obj, contexts=None, audit=audit))
            yield f"{self.COMPACT_PREFIX}{compact}"
        else:
            yield _FieldAnswer.to_json(self._build_payload(obj, contexts=None, audit=audit))

        flat_fields: dict[str, str] = {}
        self._flatten_fields(res.fields, flat_fields)
        flat: dict[str, Any] = {
            **_FieldAnswer(res).header(summary=True),
            "produced_status": res.produced_status,
            "consumed_status": res.consumed_status,
            "fields": flat_fields,
        }
        if audit is not None:
            flat["contract_audit"] = self._serialize_contract_audit(audit, contexts=None, compact=True)
        yield f"{self.FLAT_PREFIX}{_FieldAnswer.to_json(flat)}"

    def render(self, obj: LspStructShape) -> str:
        budget = self._get_max_answer_chars()
        audit = obj.result.audit_contract(include_dead_writes=obj.include_dead_writes) if obj.audit_contract else None
        extra_summary_parts = (f"audit={audit.status}[{len(audit.findings)}]",) if audit is not None else ()
        return _FieldAnswer(obj.result).fit(budget, self._bodies(obj, budget, audit), extra_summary_parts=extra_summary_parts)


class LspOutgoingCalls(RepresentableViaRenderer):
    """Structured depth-1 outgoing calls result with site-preserving verified evidence and completeness metadata."""

    result: AuthoritativeOutgoingResult
    include_external: bool

    def __init__(
        self,
        result: AuthoritativeOutgoingResult,
        renderer: "LspOutgoingCallsRenderer",
        *,
        include_external: bool = False,
    ):
        super().__init__(renderer)
        self.result = result
        self.include_external = include_external
        self.coverage_facts_ = tuple(self._coverage_facts())

    @property
    def completeness_warning(self) -> str | None:
        """Coverage of the complete result before shortening the displayed answer."""
        res = self.result
        if res.status == "complete":
            return None
        if res.unsupported_reason is not None:
            return _AnalysisAnswer.unsupported(res.unsupported_reason).standalone
        return f"WARNING: Outgoing-calls results are partial ({', '.join(self.coverage_facts_)})"

    def _coverage_facts(self) -> Iterator[str]:
        """Report unresolved sites separately from excluded edges and candidates."""
        res = self.result
        if res.best_effort_note is not None:
            yield "best_effort_lsp_call_hierarchy"
        if res.unresolved_sites:
            yield f"unresolved_sites={len(res.unresolved_sites)}"
        if res.dropped_locations:
            yield f"dropped_locations={len(res.dropped_locations)}"
        for issue, count in sorted(Counter(s.issue for s in res.unresolved_sites).items()):
            yield f"{issue}={count}"
        for reason, count in sorted(Counter(d.reason for d in res.dropped_locations).items()):
            yield f"{reason}={count}"


class LspOutgoingCallsRenderer(Renderer[LspOutgoingCalls]):
    """
    Renders depth-1 outgoing calls as compact JSON (0-based UTF-16 ranges), grouping verified sites by
    callee identity only for display while preserving paired per-site ``range``, ``expression``,
    ``edge_kind``, and ``is_virtual_dispatch``, plus unresolved sites, status, counts, and redacted warnings.
    """

    def __init__(self, agent: "SerenaAgent", max_answer_chars: int):
        super().__init__(agent, max_answer_chars)

    @staticmethod
    def _serialize_range(r: NavigationRange) -> dict[str, Any]:
        return {
            "start": {"line": r.start.line, "character": r.start.character},
            "end": {"line": r.end.line, "character": r.end.character},
        }

    @dataclass
    class _Groups:
        """Callee identities in first occurrence order for one rendering."""

        workspace: dict[str, tuple[WorkspaceCallee, list[tuple[ResolvedCallSite, CallEdge]]]]
        external: dict[ExternalNavigationTarget, tuple[ExternalNavigationTarget, list[tuple[ResolvedCallSite, CallEdge]]]]

    @classmethod
    def _group_sites(cls, res: AuthoritativeOutgoingResult) -> _Groups:
        groups = cls._Groups(workspace={}, external={})
        for site in res.sites:
            if not isinstance(site, ResolvedCallSite):
                continue
            for edge in site.edges:
                if isinstance(edge.callee, WorkspaceCallee):
                    entries = groups.workspace.setdefault(edge.callee.entity.id, (edge.callee, []))[1]
                else:
                    entries = groups.external.setdefault(edge.callee, (edge.callee, []))[1]
                entries.append((site, edge))
        return groups

    def _serialize_site_entry(
        self,
        site: ResolvedCallSite,
        edge: CallEdge,
        *,
        detailed: bool,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {}
        if detailed:
            entry["range"] = self._serialize_range(site.range)
            entry["expression"] = site.expression
        else:
            entry.update(_site_start(site.range.start.line, site.range.start.character))
        entry["edge_kind"] = edge.edge_kind
        entry["is_virtual_dispatch"] = edge.is_virtual_dispatch
        return entry

    def _serialize_workspace_group(
        self,
        callee: WorkspaceCallee,
        entries: list[tuple[ResolvedCallSite, CallEdge]],
        *,
        detailed: bool,
    ) -> dict[str, Any]:
        entity = callee.entity
        return {
            "entity_id": entity.id,
            "relative_path": entity.relative_path,
            "name": entity.name,
            "qualified_name": entity.qualified_name or entity.name_path,
            "kind": callee.kind,
            "line": entity.selection_range.start.line,
            "body_lines": [entity.range.start.line, entity.range.end.line],
            "sites": [self._serialize_site_entry(site, edge, detailed=detailed) for site, edge in entries],
        }

    def _serialize_external_group(
        self,
        target: ExternalNavigationTarget,
        entries: list[tuple[ResolvedCallSite, CallEdge]],
        *,
        detailed: bool,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "origin": target.origin,
            "qualified_name": target.qualified_name,
            "kind": target.kind,
            "sites": [self._serialize_site_entry(site, edge, detailed=detailed) for site, edge in entries],
        }
        if isinstance(target, FileExternalTarget):
            entry["uri"] = target.uri
        return entry

    def _build_payload(
        self,
        obj: LspOutgoingCalls,
        groups: _Groups,
        *,
        detailed: bool,
    ) -> dict[str, Any]:
        res = obj.result
        payload: dict[str, Any] = {"status": res.status}
        if res.unsupported_reason is not None:
            return {**payload, "unsupported_reason": res.unsupported_reason}
        if res.best_effort_note is not None:
            payload["best_effort_note"] = res.best_effort_note
        if res.caller is not None:
            caller_dict: dict[str, Any] = {
                "entity_id": res.caller.id,
                "relative_path": res.caller.relative_path,
                "name": res.caller.name,
                "qualified_name": res.caller.qualified_name or res.caller.name_path,
                "kind": res.caller_kind,
                "line": res.caller.selection_range.start.line,
                "body_lines": [res.caller.range.start.line, res.caller.range.end.line],
            }
            if res.prototype is not None:
                caller_dict["prototype_relative_path"] = res.prototype.relative_path
                caller_dict["prototype_line"] = res.prototype.selection_range.start.line
            payload["caller"] = caller_dict
        payload["workspace_callees"] = [
            self._serialize_workspace_group(
                callee,
                entries,
                detailed=detailed,
            )
            for callee, entries in groups.workspace.values()
        ]
        payload["external_callees_count"] = len(groups.external)
        if obj.include_external:
            payload["external_callees"] = [
                self._serialize_external_group(
                    target,
                    entries,
                    detailed=detailed,
                )
                for target, entries in groups.external.values()
            ]
        if res.unresolved_sites:
            unresolved_list: list[dict[str, Any]] = []
            for u in res.unresolved_sites:
                u_dict: dict[str, Any] = {
                    **_site_start(u.range.start.line, u.range.start.character),
                    "issue": u.issue,
                    "reason": u.reason,
                }
                if detailed:
                    u_dict["range"] = self._serialize_range(u.range)
                    u_dict["expression"] = u.expression
                if u.candidates:
                    u_dict["candidates"] = [c.label for c in u.candidates]
                unresolved_list.append(u_dict)
            payload["unresolved_sites"] = unresolved_list
        if res.dropped_locations:
            # Never disclose raw outside/symlinked/ignored filesystem paths or URIs in rendered output
            payload["dropped_locations_count"] = len(res.dropped_locations)
            payload["dropped_locations"] = [{"reason": d.reason} for d in res.dropped_locations]
        return payload

    def _bodies(self, obj: LspOutgoingCalls, groups: _Groups) -> Iterator[str]:
        """Reduce the site detail without changing which callees contribute to the result."""
        res = obj.result
        yield self._to_json(self._build_payload(obj, groups, detailed=True))
        if res.caller is None:
            return
        yield self._to_json(self._build_payload(obj, groups, detailed=False))

        # retain callee counts and per-site issues when full evidence does not fit
        summary: dict[str, Any] = {
            "status": res.status,
            **({"best_effort_note": res.best_effort_note} if res.best_effort_note is not None else {}),
            "caller": res.caller.qualified_name or res.caller.name_path,
            "workspace_callees": [
                {
                    "entity_id": callee.entity.id,
                    "qualified_name": callee.entity.qualified_name or callee.entity.name_path,
                    "relative_path": callee.entity.relative_path,
                    "call_sites": len(entries),
                }
                for callee, entries in groups.workspace.values()
            ],
            "external_callees_count": len(groups.external),
            "unresolved_sites_count": len(res.unresolved_sites),
            "dropped_locations_count": len(res.dropped_locations),
            "unresolved_sites": [
                {**_site_start(site.range.start.line, site.range.start.character), "issue": site.issue} for site in res.unresolved_sites
            ],
        }
        yield self._to_json(summary)

    def render(self, obj: LspOutgoingCalls) -> str:
        groups = self._group_sites(obj.result)
        if obj.result.unsupported_reason is not None:
            answer = _AnalysisAnswer.unsupported(obj.result.unsupported_reason)
        else:
            facts = (*obj.coverage_facts_, f"workspace_callees={len(groups.workspace)}", f"external_callees={len(groups.external)}")
            answer = _AnalysisAnswer(obj.result.status, obj.completeness_warning, facts)
        return answer.fit(self._get_max_answer_chars(), self._bodies(obj, groups))


class LspImpactedTests(RepresentableViaRenderer):
    """Structured static test-impact analysis result with tri-state completeness metadata."""

    result: ImpactedTestsResult

    def __init__(self, result: ImpactedTestsResult, renderer: "LspImpactedTestsRenderer") -> None:
        super().__init__(renderer)
        self.result = result
        self.coverage_facts_ = tuple(self._coverage_facts())

    @property
    def completeness_warning(self) -> str | None:
        res = self.result
        if res.status == "complete":
            return None
        if res.status == "unsupported" and res.unsupported_reason is not None:
            return _AnalysisAnswer.unsupported(res.unsupported_reason).standalone
        return f"WARNING: Impacted-test selection is partial ({', '.join(self.coverage_facts_)})"

    def _coverage_facts(self) -> Iterator[str]:
        res = self.result
        if res.frontier_gaps:
            yield f"frontier_gaps={len(res.frontier_gaps)}"
            for kind, count in sorted(Counter(g.kind for g in res.frontier_gaps).items()):
                yield f"{kind}={count}"


class LspImpactedTestsRenderer(Renderer[LspImpactedTests]):
    """Renders static test-impact results with explicit completeness banners and progressive budget shortening."""

    def __init__(self, agent: "SerenaAgent", max_answer_chars: int) -> None:
        super().__init__(agent, max_answer_chars)

    @staticmethod
    def _build_payload(obj: LspImpactedTests, *, include_chains: bool, include_gap_reasons: bool) -> dict[str, Any]:
        res = obj.result
        payload: dict[str, Any] = {
            "status": res.status,
            "seed_symbols": list(res.seed_symbols),
            "visited_symbol_count": res.visited_symbol_count,
            "impacted_tests": [
                {
                    "relative_path": t.relative_path,
                    **({"test_symbol": t.test_symbol} if t.test_symbol is not None else {}),
                    "test_kind": t.test_kind,
                    "distance": t.distance,
                    **({"runnable": False} if not t.runnable else {}),
                    **({"call_chain": list(t.call_chain)} if include_chains else {}),
                }
                for t in res.impacted_tests
            ],
        }
        if res.suggested_command is not None:
            payload["suggested_command"] = res.suggested_command
        if res.unsupported_reason is not None:
            payload["unsupported_reason"] = res.unsupported_reason
        if res.frontier_gaps:
            payload["frontier_gaps"] = [
                {
                    "kind": g.kind,
                    "symbol": g.symbol,
                    "relative_path": g.relative_path,
                    **({"reason": g.reason} if include_gap_reasons else {}),
                }
                for g in res.frontier_gaps
            ]
        return payload

    def _bodies(self, obj: LspImpactedTests) -> Iterator[str]:
        res = obj.result
        yield self._to_json(self._build_payload(obj, include_chains=True, include_gap_reasons=True))
        yield self._to_json(self._build_payload(obj, include_chains=False, include_gap_reasons=False))
        summary: dict[str, Any] = {
            "status": res.status,
            "impacted_test_files": list(dict.fromkeys(t.relative_path for t in res.impacted_tests if t.runnable)),
            "impacted_tests_count": len(res.impacted_tests),
            "frontier_gaps_count": len(res.frontier_gaps),
            **({"gap_kinds": dict(sorted(Counter(g.kind for g in res.frontier_gaps).items()))} if res.frontier_gaps else {}),
            **({"unsupported_reason": res.unsupported_reason} if res.unsupported_reason is not None else {}),
            **({"suggested_command": res.suggested_command} if res.suggested_command is not None else {}),
        }
        yield self._to_json(summary)

    def render(self, obj: LspImpactedTests) -> str:
        res = obj.result
        if res.status == "unsupported" and res.unsupported_reason is not None:
            answer = _AnalysisAnswer.unsupported(res.unsupported_reason)
        else:
            facts = (*obj.coverage_facts_, f"impacted_tests={len(res.impacted_tests)}", f"visited={res.visited_symbol_count}")
            answer = _AnalysisAnswer(res.status, obj.completeness_warning, facts)
        return answer.fit(self._get_max_answer_chars(), self._bodies(obj))


def _is_not_low_level(symbol: LanguageServerSymbol) -> bool:
    return not symbol.is_low_level()


class IncompleteCoverageError(ValueError):
    """Prevent a dependent operation from using incomplete evidence as a successful lookup."""

    @classmethod
    def check(cls, operation: str, status: str, *, truncated: bool = False) -> None:
        if status != "complete":
            raise cls(f"{operation} coverage is {status}. Inspect the evidence without require_complete before retrying.")
        if truncated:
            raise cls(f"{operation} was truncated by an analysis limit. Inspect the full result before editing.")


class LspApi(FacadeApi):
    FILE_LEVEL_DIAGNOSTIC_BUCKET = "<file>"
    """the name path under which diagnostics that cannot be mapped to a symbol are grouped"""

    # groupers for the various symbol collections; top-level symbols are grouped by the first key list,
    # children by the second.
    # For find_symbol, we group children by kind, keeping just the name (the parent's name_path makes it unambiguous);
    # we don't group the top-level result list because many tests rely on it being a flat list of symbol dicts
    find_symbol_dict_grouper_ = LanguageServerSymbolDictGrouper([], ["kind"], collapse_singleton=True)
    references_grouper_ = LanguageServerSymbolDictGrouper(["relative_path", "kind"], ["kind"], collapse_singleton=True)
    overview_grouper_ = LanguageServerSymbolDictGrouper(["kind"], ["kind"], collapse_singleton=True)

    def __init__(self, agent: "SerenaAgent") -> None:
        super().__init__(
            agent,
            name="lsp",
            description="symbol-level operations on the codebase backed by language servers",
            types=[
                ReferencedType(
                    LanguageServerSymbol,
                    members=[
                        "name",
                        "get_name_path",
                        "qualified_name",
                        "relative_path",
                        "symbol_kind_name",
                        "line",
                        "column",
                        "body",
                        "get_body_line_numbers",
                        "iter_children",
                        "iter_ancestors",
                        "get_parent",
                    ],
                ),
                ReferencedType(
                    NavigationEntity,
                    members=[
                        "id",
                        "entity_kind",
                        "uri",
                        "relative_path",
                        "name",
                        "name_path",
                        "container_name",
                        "qualified_name",
                        "symbol_kind",
                        "range",
                        "selection_range",
                        "overload_index",
                        "declaration_role",
                    ],
                ),
            ],
        )

    def _create_symbol_retriever(self) -> LanguageServerSymbolRetriever:
        assert self._agent.get_language_backend().is_lsp(), "Language server operations require the language server backend"
        return LanguageServerSymbolRetriever(self._get_project())

    def _create_ls_code_editor(self, symbol_retriever: LanguageServerSymbolRetriever | None = None) -> LanguageServerCodeEditor:
        return LanguageServerCodeEditor(symbol_retriever or self._create_symbol_retriever())

    @staticmethod
    def _request_info(
        symbol_retriever: LanguageServerSymbolRetriever, symbols: list[LanguageServerSymbol], output_params: SymbolOutputParams
    ) -> dict[LanguageServerSymbol, str]:
        """
        :return: additional (hover-like) info per symbol, if the output parameters request it (and not the body, which
            supersedes it); requested eagerly, such that results are self-contained
        """
        if output_params.include_info and not output_params.include_body:
            return {s: info for s, info in symbol_retriever.request_info_for_symbol_batch(symbols).items() if info}
        return {}

    @staticmethod
    def _format_reference_context(view: VerifiedSourceView, line: int, relative_path: str) -> str:
        """Format a verified reference and its neighbouring lines."""
        start_line, window = view.extract_line_window(line, context_lines_before=1, context_lines_after=1)
        lines: list[TextLine] = []
        for number, content in enumerate(window, start=start_line):
            if number < line:
                match_type = LineType.BEFORE_MATCH
            elif number == line:
                match_type = LineType.MATCH
            else:
                match_type = LineType.AFTER_MATCH
            lines.append(TextLine(line_number=number, line_content=content, match_type=match_type))
        return MatchedConsecutiveLines(lines=lines, source_file_path=relative_path).to_display_string()

    def _retrieve_reference_contexts(
        self, references: Sequence[ReferenceInLanguageServerSymbol], display: ReferenceDisplay | None = None
    ) -> list[str]:
        """Extract snippets in result order using one verified view per source snapshot."""
        project = self._get_project()
        contexts = [""] * len(references)
        by_snapshot: defaultdict[SymbolSourceSnapshot, list[int]] = defaultdict(list)

        # group verified references by revision and read unbound references directly
        for index, reference in enumerate(references):
            snapshot = reference.source_snapshot or reference.symbol.source_snapshot
            if isinstance(snapshot, SymbolSourceSnapshot):
                by_snapshot[snapshot].append(index)
                continue
            relative_path = reference.get_relative_path()
            assert relative_path is not None, f"Referencing symbol {reference.symbol.name} has no relative path."
            content = project.retrieve_content_around_line(
                relative_file_path=relative_path, line=reference.line, context_lines_before=1, context_lines_after=1
            )
            contexts[index] = content.to_display_string()

        # keep only the formatted snippets when moving to the next file
        read = WorkspaceRead.current(project)
        retained = display.contexts if display else {}
        if display is not None:
            display.contexts = {}
        for snapshot, indices in by_snapshot.items():
            if display is not None and snapshot.relative_path in retained:
                snippets = retained[snapshot.relative_path]
                display.contexts[snapshot.relative_path] = snippets
                for index, snippet in zip(indices, snippets, strict=True):
                    contexts[index] = snippet
                continue
            lang_server = project.get_language_server_manager_or_raise().get_language_server(snapshot.relative_path)
            open_buf = lang_server.find_open_buffer_for_path(snapshot.absolute_path)
            view = read.source(lang_server, snapshot) if read is not None and open_buf is None else None
            if view is None:
                view = SymbolSourceVerifier.read_verified_source(snapshot, open_buffer=open_buf)
                if read is not None and open_buf is None:
                    read.source(lang_server, snapshot, view)
            for index in indices:
                contexts[index] = self._format_reference_context(view, references[index].line, snapshot.relative_path)
            if display is not None:
                display.contexts[snapshot.relative_path] = tuple(contexts[index] for index in indices)
            del view
        return contexts

    @staticmethod
    def _parse_kinds(kinds: Sequence[int]) -> Sequence[SymbolKind] | None:
        return [SymbolKind(k) for k in kinds] if kinds else None

    def _create_diagnostics(self, grouped: GroupedDiagnostics, unreported_files: Sequence[str], max_answer_chars: int) -> LspDiagnostics:
        """
        :param grouped: the grouped diagnostics
        :param unreported_files: the relative paths of the inspected files on which the language server has not reported
        :param max_answer_chars: the maximum length of the representation; -1 for the default
        """
        return LspDiagnostics(
            grouped,
            LspDiagnosticsRenderer(self._agent, max_answer_chars),
            completeness_warning=self._format_unreported_files_warning(unreported_files),
        )

    @staticmethod
    def _format_unreported_files_warning(unreported_files: Sequence[str], max_listed_files: int = 10) -> str | None:
        if not unreported_files:
            return None
        listed_files = ", ".join(unreported_files[:max_listed_files])
        num_omitted = len(unreported_files) - max_listed_files
        if num_omitted > 0:
            listed_files += f" and {num_omitted} more"
        return (
            f"WARNING: The language server did not report diagnostics in time for: {listed_files}. "
            "It may still be analyzing, so missing diagnostics do not mean that there are no problems; try again."
        )

    # language server management

    @facade_method(uses_project_server=True, optional=True, corresponding_tool=RestartLanguageServerTool)
    def restart_language_server(self) -> str:
        """
        Restarts the language server(s).

        Use this only on explicit user request or after confirmation; it may be necessary if a language server hangs.

        :return: a success message
        """
        self._agent.reset_language_server_manager()
        return SUCCESS_RESULT

    # read operations

    @staticmethod
    def _format_symbol_query_completeness_warning(query_result: LanguageServerSymbolQueryResult) -> str | None:
        status = query_result.coverage.status
        if status == "complete":
            return None
        return f"WARNING: Symbol results are {status} {query_result.coverage_details()}"

    @facade_method(uses_project_server=True, corresponding_tool=GetSymbolsOverviewTool)
    def get_symbols_overview(self, relative_path: str, depth: int = -1, max_answer_chars: int = -1) -> LspSymbolCollection:
        """
        Gets an overview of the symbols defined in the given file (classes, methods, fields, functions, etc.)

        Returns STRUCTURE only, without bodies. This is the cheap, structure-first way to learn what a file
        contains: it costs far less context than reading the whole file.

        :param relative_path: the relative path to the file to get the overview of
        :param depth: depth up to which descendants shall be retrieved.
            Default (-1) results in a language specific choice: 1 for java, kotlin, and matlab and 0 for other languages
        :return: the top-level symbols of the file
        """
        WorkspaceRead.synchronize(self._get_project(), relative_path)

        if depth == -1:
            depth = 1 if relative_path.endswith((".java", ".kt", ".m", ".M")) else 0

        symbol_retriever = self._create_symbol_retriever()

        # the symbol overview is capable of working with both files and directories, but we require a file
        file_path = os.path.join(self._get_project().project_root, relative_path)
        if not os.path.exists(file_path):
            raise FileNotFoundError(f"File or directory {relative_path} does not exist in the project.")
        if os.path.isdir(file_path):
            raise ValueError(f"Expected a file path, but got a directory path: {relative_path}. ")
        if not symbol_retriever.can_analyze_file(relative_path):
            raise ValueError(
                f"Cannot extract symbols from file {relative_path}. "
                f"Active language servers: {[l.get_key() for l in self._agent.get_active_language_server_ids()]}"
            )

        query_result = symbol_retriever.get_symbol_overview_with_status(relative_path, depth=depth)
        warning = self._format_symbol_query_completeness_warning(query_result)
        output_params = SymbolOutputParams(
            name_path=False,
            name=True,
            depth=depth,
            kind=True,
            relative_path=False,
            location=False,
            child_inclusion_predicate=_is_not_low_level,
        )
        renderer = LspSymbolsOverviewRenderer(self._agent, max_answer_chars, output_params, grouper=self.overview_grouper_)
        return LspSymbolCollection(
            query_result.symbols,
            renderer,
            completeness_warning=warning,
            query_result=query_result,
        )

    @facade_method(uses_project_server=True, corresponding_tool=FindSymbolTool)
    def find_symbol(
        self,
        name_path_pattern: str,
        depth: int = 0,
        relative_path: str | None = "",
        include_body: bool = False,
        include_info: bool = False,
        include_kinds: Sequence[int] = (),
        exclude_kinds: Sequence[int] = (),
        substring_matching: bool = False,
        max_matches: int = -1,
        max_answer_chars: int = -1,
        require_complete: bool = False,
    ) -> LspSymbolCollection:
        """
        Finds symbols and code entities (classes, methods, etc.) based on the given name path pattern.

        The returned symbol information can be used for edits or further queries.
        Specify `depth > 0` to also retrieve children/descendants (e.g., methods of a class).

        A name path is a path in the symbol tree *within a source file*.
        For example, the method `my_method` defined in class `MyClass` would have the name path `MyClass/my_method`.
        If a symbol is overloaded (e.g., in Java), a 0-based index is appended (e.g. "MyClass/my_method[0]") to
        uniquely identify it.

        To search for a symbol, you provide a name path pattern that is used to match against name paths.
        It can be
         * a simple name (e.g. "method"), which will match any symbol with that name
         * a relative path like "class/method", which will match any symbol with that name path suffix
         * an absolute name path "/class/method" (absolute name path), which requires an exact match of the full name path within the source file.
        Append an index `[i]` to match a specific overload only, e.g. "MyClass/my_method[1]".
        For MATLAB files in `+package` / `@Class` folders, dotted MATLAB-qualified selectors are supported
        using `.` for package/class/member qualification and `/` strictly for file-local or nested helper
        boundaries (e.g. "aa.scenario.compile", "aa.scenario.compile/buildResult", "pkg.Widget.helper",
        "pkg.Widget.get.Prop"); returned results retain their physical file-local `name_path` alongside
        an optional `qualified_name`.

        :param require_complete: Raise on partial or unsupported analysis within the requested scope.
        :param name_path_pattern: the name path matching pattern (see above)
        :param depth: depth up to which descendants shall be retrieved (e.g. use 1 to also retrieve immediate children;
            for the case where the symbol is a class, this will return its methods).
            Ignored if `include_body=True`. Default 0.
        :param relative_path: (optional) restrict search to this file or directory. If None, searches entire codebase.
            If a directory is passed, the search will be restricted to the files in that directory.
            If a file is passed, the search will be restricted to that file.
            If you have some knowledge about the codebase, you should use this parameter, as it will significantly
            speed up the search as well as reduce the number of results.
        :param include_body: If True, include the symbol's source code. Use judiciously.
        :param include_info: whether to include additional info (hover-like, typically including docstring and signature),
            about the symbol (ignored if include_body is True). Info is never included for child symbols.
            Note: Depending on the language, this can be slow (e.g., C/C++).
        :param include_kinds: (optional) limits results to the given LSP symbol kinds (integers, i.e. values of `SymbolKind`)
        :param exclude_kinds: (optional) list of LSP symbol kinds (integers, i.e. values of `SymbolKind`) to exclude.
        :param substring_matching: If True, use substring matching for the last segment of `name_path_pattern`
            (i.e. the name of the symbol, e.g. "foo" in "Class/foo" or "my_method" in "my_method").
        :param max_matches: Maximum number of permitted matches. If exceeded, an error containing a shortened result is raised,
             which allows refining the search. -1 (default) means no limit. Set to 1 to search for a unique symbol.
        :return: the symbols (with locations) matching the name path pattern
        """
        relative_path = relative_path or ""
        if relative_path:
            self._get_project().validate_relative_path(relative_path)

        # Synchronize external filesystem edits once before workspace/file symbol lookup.
        self._get_project().ls_sync_file_system_changes()

        if include_body:
            depth = 0  # ignore user-specified depth if include_body is True
        if max_matches == 0:
            raise ValueError("max_matches must be > 0 or equal to -1.")
        symbol_retriever = self._create_symbol_retriever()
        query_result = symbol_retriever.find_with_status(
            name_path_pattern,
            include_kinds=self._parse_kinds(include_kinds),
            exclude_kinds=self._parse_kinds(exclude_kinds),
            substring_matching=substring_matching,
            within_relative_path=relative_path,
            depth=depth,
            include_body=include_body,
        )
        if require_complete:
            IncompleteCoverageError.check("find_symbol", query_result.coverage.status)
        symbols = query_result.symbols
        warning = self._format_symbol_query_completeness_warning(query_result)

        output_params = SymbolOutputParams(
            kind=True,
            name_path=True,
            qualified_name=True,
            name=False,
            relative_path=True,
            body_location=True,
            depth=depth,
            include_body=include_body,
            children_name=True,
            children_name_path=False,
            include_info=include_info,
        )
        renderer = LspSymbolCollectionRenderer(self._agent, max_answer_chars, output_params, grouper=self.find_symbol_dict_grouper_)

        # Check max_matches on top-level matched symbols before fetching hover info
        n_matches = len(symbols)
        if 0 < max_matches < n_matches:
            shortened_collection = LspSymbolCollection(
                symbols,
                renderer,
                completeness_warning=warning,
                query_result=query_result,
            )
            warning_prefix = f"{warning}\n" if warning else ""
            raise ValueError(
                f"{warning_prefix}Matched {n_matches}>{max_matches=} symbols.\n"
                + TextOutputUtils.to_json(shortened_collection.relative_path_to_name_paths_())
            )

        return LspSymbolCollection(
            symbols,
            renderer,
            self._request_info(symbol_retriever, symbols, output_params),
            completeness_warning=warning,
            query_result=query_result,
        )

    @staticmethod
    def _format_navigation_completeness_warning(
        result: ReferencingLanguageServerSymbolsResult | ImplementingLanguageServerSymbolsResult,
    ) -> str | None:
        """Describe retained evidence and independent analysis limits once per search."""
        label = "Reference" if isinstance(result, ReferencingLanguageServerSymbolsResult) else "Implementation"
        coverage = result.coverage
        if coverage.status == "complete":
            return None
        return f"WARNING: {label} results are {coverage.status}{format_navigation_coverage(coverage)}"

    @facade_method(uses_project_server=True, corresponding_tool=FindReferencingSymbolsTool)
    def find_referencing_symbols(
        self,
        name_path: str,
        relative_path: str,
        include_kinds: Sequence[int] = (),
        exclude_kinds: Sequence[int] = (),
        max_answer_chars: int = -1,
        require_complete: bool = False,
    ) -> LspReferenceCollection:
        """
        Finds references to the symbol at the given `name_path`.

        The result includes a short code snippet around each confirmed reference with a known owner.
        ``result.coverage`` reports search completeness, scope, and evidence. Its ``unresolved_candidates``
        are possible matches. Its ``unresolved_owners`` are confirmed references with no unique enclosing
        symbol. The display gives separate counts, repository-relative paths, and 0-based UTF-16 ranges.
        ``include_kinds`` and ``exclude_kinds`` filter only ``references``. Search coverage stays unchanged.

        :param require_complete: Raise on partial or unsupported analysis within the requested scope.
        :param name_path: name path of the symbol
        :param relative_path: the relative path to the file containing the symbol for which to find references.
        :param include_kinds: (optional) limits confirmed results to the given LSP symbol kinds (integers, i.e. values of `SymbolKind`)
        :param exclude_kinds: optional list of LSP symbol kinds (integers, i.e. values of `SymbolKind`) to exclude from confirmed results.
        :return: the references to the symbol together with completeness metadata
        """
        WorkspaceRead.synchronize(self._get_project(), relative_path)

        symbol_retriever = self._create_symbol_retriever()
        ref_result = symbol_retriever.find_referencing_symbols_with_status(
            name_path,
            relative_file_path=relative_path,
            include_body=False,  # it is probably never a good idea to include the body of the referencing symbols
            include_kinds=self._parse_kinds(include_kinds),
            exclude_kinds=self._parse_kinds(exclude_kinds),
        )

        if require_complete:
            IncompleteCoverageError.check("find_referencing_symbols", ref_result.coverage.status)
        references = ref_result.references
        read = WorkspaceRead.current(self._get_project())
        display = read.reference_display() if read and not include_kinds and not exclude_kinds else None
        contents_around_references = self._retrieve_reference_contexts(references, display)
        renderer = LspReferenceCollectionRenderer(self._agent, max_answer_chars, self.references_grouper_, display)
        completeness_warning = self._format_navigation_completeness_warning(ref_result)
        return LspReferenceCollection(
            references,
            contents_around_references,
            renderer,
            completeness_warning=completeness_warning,
            result=ref_result,
        )

    @facade_method(uses_project_server=True, corresponding_tool=FindImplementationsTool)
    def find_implementations(
        self,
        name_path: str,
        relative_path: str,
        include_info: bool = False,
        include_kinds: Sequence[int] = (),
        exclude_kinds: Sequence[int] = (),
        max_answer_chars: int = -1,
        require_complete: bool = False,
    ) -> LspSymbolCollection:
        """
        Finds implementations of the symbol at the given `name_path`.

        :param require_complete: Raise on partial or unsupported analysis within the requested scope.
        :param name_path: the symbol's name path
        :param relative_path: the relative path to the file containing the symbol for which to find implementations.
            Note that here you can't pass a directory but must pass a file.
        :param include_info: whether to include additional info (hover-like, typically including docstring and signature),
            about the implementing symbols.
        :param include_kinds: (optional) limits results to the given LSP symbol kinds (integers, i.e. values of `SymbolKind`)
        :param exclude_kinds: (optional) list of LSP symbol kinds (integers, i.e. values of `SymbolKind`) to exclude.
        :return: the symbols implementing the given symbol
        """
        self._get_project().validate_relative_path(relative_path)
        self._get_project().ls_sync_file_system_changes()

        symbol_retriever = self._create_symbol_retriever()
        impl_result = symbol_retriever.find_implementing_symbols_with_status(
            name_path,
            relative_file_path=relative_path,
            include_body=False,
            include_kinds=self._parse_kinds(include_kinds),
            exclude_kinds=self._parse_kinds(exclude_kinds),
        )
        if require_complete:
            IncompleteCoverageError.check("find_implementations", impl_result.coverage.status)
        symbols = impl_result.symbols
        output_params = SymbolOutputParams(kind=True, relative_path=True, body_location=True, include_info=include_info)
        renderer = LspSymbolCollectionRenderer(self._agent, max_answer_chars, output_params)
        completeness_warning = self._format_navigation_completeness_warning(impl_result)
        return LspSymbolCollection(
            symbols,
            renderer,
            self._request_info(symbol_retriever, symbols, output_params),
            completeness_warning=completeness_warning,
        )

    @staticmethod
    def _format_unresolved_declaration_error(
        result: DefiningLanguageServerSymbolResult,
        relative_path: str,
        line: int,
        column: int,
    ) -> str:
        loc = f"{relative_path}:{line}:{column}"
        if result.status == "external":
            ext = result.external_target
            if ext is not None:
                if ext.origin == "metadata":
                    kind_str = f"external MATLAB metadata {ext.kind}" if ext.kind else "external MATLAB metadata target"
                    path_detail = ""
                elif ext.origin == "builtin":
                    kind_str = "external MATLAB built-in"
                    path_detail = ""
                else:
                    kind_str = f"external {ext.kind}" if ext.kind else "external target"
                    path_detail = f", {ext.fs_path}" if ext.fs_path else (f", {ext.uri}" if ext.uri else "")
                return f"Symbol '{ext.qualified_name}' is declared outside the repository ({kind_str}{path_detail}). Location: {loc}."
            reason = result.reason or "Symbol is declared outside the repository."
            return f"Symbol is declared outside the repository: {reason} Location: {loc}."
        if result.status == "unsupported":
            reason = result.reason or "Declaration lookup is not supported for this target."
            return f"Cannot resolve declaration at {loc} (unsupported): {reason}"
        if result.status == "ambiguous":
            reason = result.reason or "Multiple conflicting declarations match this target."
            parts = [f"Cannot uniquely resolve declaration at {loc} (ambiguous): {reason}"]
            visible = result.candidates[:5]
            if len(visible) == 1:
                parts.append(f"The visible candidate is `{visible[0].label}`.")
            elif visible:
                labels = ", ".join(f"`{candidate.label}`" for candidate in visible)
                parts.append(f"Visible candidates: {labels}.")
            hidden_count = len(result.dropped_locations)
            if hidden_count == 1:
                parts.append("Project rules hide one other candidate.")
            elif hidden_count > 1:
                parts.append(f"Project rules hide {hidden_count} other candidates.")
            return " ".join(parts)
        reason_suffix = f" ({result.reason})" if result.reason else ""
        return f"No symbol declaration found at the location of the regex match. Location: {loc}.{reason_suffix}"

    def _resolve_regex_to_bound_target(
        self,
        symbol_retriever: LanguageServerSymbolRetriever,
        nav: AuthoritativeNavigation,
        relative_path: str,
        regex: str,
        containing_symbol_name_path: str | None = None,
    ) -> BoundPositionTarget:
        """
        Resolves a single-group regex match in ``relative_path`` to a :class:`BoundPositionTarget`
        carrying the exact source snapshot used to select the position.
        """
        # restrict scoped searches to the exact revision selected by the symbol query
        if containing_symbol_name_path:
            nav.validate_source_path(relative_path)
            symbol = symbol_retriever.find_unique(name_path_pattern=containing_symbol_name_path, within_relative_path=relative_path)
            snapshot = symbol.source_snapshot
            if not isinstance(snapshot, SymbolSourceSnapshot):
                raise StaleSymbolSourceError(f"Missing verified source snapshot for containing symbol in '{relative_path}'.")
            nav.validate_source_path(relative_path, snapshot)
            lang_server = symbol_retriever.get_language_server(relative_path)
            open_buf = lang_server.find_open_buffer_for_path(snapshot.absolute_path)
            view = SymbolSourceVerifier.read_verified_source(snapshot, open_buf)
            lines = view.analysis_lines

            # clip the end first so a single-line range retains its original start offset
            start = symbol.get_body_start_position_or_raise()
            end = symbol.get_body_end_position_or_raise()
            start_line, start_col, end_line, end_col = view.resolve_analysis_range(start.line, start.col, end.line, end.col)
            if (start_line, start_col) >= (end_line, end_col):
                raise StaleSymbolSourceError(f"Invalid containing symbol range in '{relative_path}'.")
            scoped_lines = list(lines[start_line : end_line + 1])
            if end_line < len(lines):
                scoped_lines[-1] = scoped_lines[-1][:end_col]
            scoped_lines[0] = scoped_lines[0][start_col:]
            text = "\n".join(scoped_lines)
        else:
            snapshot, view = nav.capture_source_view(relative_path)
            lines = view.analysis_lines
            text = view.analysis_text
            start_line = start_col = 0

        # convert the group position back to absolute UTF-16 coordinates
        coords = find_text_coordinates(text, regex, require_unique=True)
        assert coords is not None
        line = start_line + coords.line
        column = coords.col + (start_col if coords.line == 0 else 0)
        return BoundPositionTarget(
            source=snapshot,
            position=NavigationPosition(line=line, character=TextUtils.codepoint_col_to_utf16_col(lines[line], column)),
        )

    def _resolve_regex_to_lsp_position(
        self,
        symbol_retriever: LanguageServerSymbolRetriever,
        relative_path: str,
        regex: str,
        containing_symbol_name_path: str | None = None,
    ) -> tuple[int, int]:
        """Resolve a single-group regex match in `relative_path` to a 0-based `(line, utf16_col)` LSP position."""
        editor = self._create_ls_code_editor(symbol_retriever)
        if not containing_symbol_name_path:
            content = editor.read_file(relative_path)
            coords = find_text_coordinates(content, regex, require_unique=True)
            assert coords is not None
            line_text = TextUtils.get_line_text_at_line(content, coords.line) or ""
            lsp_col = TextUtils.codepoint_col_to_utf16_col(line_text, coords.col)
            return coords.line, lsp_col

        symbol = symbol_retriever.find_unique(name_path_pattern=containing_symbol_name_path, within_relative_path=relative_path)
        body_line_numbers = symbol.get_body_line_numbers_or_raise()
        content = editor.read_file(relative_path, lines=body_line_numbers)
        coords = find_text_coordinates(content, regex, require_unique=True)
        assert coords is not None
        line_text = TextUtils.get_line_text_at_line(content, coords.line) or ""
        lsp_col = TextUtils.codepoint_col_to_utf16_col(line_text, coords.col)
        return coords.line + body_line_numbers[0], lsp_col

    @facade_method(uses_project_server=True, corresponding_tool=FindFieldPathUsagesTool)
    def find_field_path_usages(
        self,
        relative_path: str,
        regex: str,
        containing_symbol_name_path: str | None = None,
        include_snippets: bool = False,
        max_answer_chars: int = -1,
        require_complete: bool = False,
    ) -> LspFieldPathUsages:
        r"""
        Finds cross-file struct field-path producers, readers, and existence checks for the field access matched by `regex`.

        The selection in ``query.segments`` is relative to ``query.root_variable``.
        Each rendered occurrence, the detailed query, and each unresolved example give a zero-based ``line`` and
        UTF-16 ``character`` start column. Occurrences also carry their match role and shared source context.
        The server returns up to 40 unresolved examples. The total includes omitted and filtered candidates.
        Coverage causes identify affected categories separately from filtered occurrences.
        When a large detailed answer contains repeated snippets, it may instead store each distinct source line once in
        ``source_lines``; occurrences then reference that table with a zero-based ``source_line`` index instead of
        repeating ``snippet``. Repeated expression, scope, syntax, conditionality and helper details may similarly move
        to ``site_contexts``; occurrences reference that table with ``context_id``. Expanding both display-only tables
        reproduces the ordinary detailed occurrence data without changing the Python result or transport.

        :param require_complete: Raise on partial or unsupported analysis within the requested scope.
        :param relative_path: the relative path to the source file containing the struct field access to trace.
        :param regex: a regular expression with one capturing group matching the target field segment (or literal key).
            Uses Python syntax with MULTILINE and DOTALL flags enabled.
        :param containing_symbol_name_path: optional name path of a containing symbol whose body shall be searched
            instead of the full file.
        :param include_snippets: whether to include a 1-line source snippet for each reported occurrence, directly or through ``source_lines``. Default False.
        :param max_answer_chars: max result length; -1 for default.
        :return: structured field-path usages grouped by category and file with completeness metadata
        """
        self._get_project().validate_relative_path(relative_path, require_not_ignored=True)
        self._get_project().ls_sync_file_system_changes()
        symbol_retriever = self._create_symbol_retriever()

        lang_server = symbol_retriever.get_language_server(relative_path)
        nav = lang_server.get_authoritative_navigation()
        if nav is None:
            result = FieldPathUsagesResult.unsupported("Field analysis requires source-bound MATLAB navigation.")
        else:
            target = self._resolve_regex_to_bound_target(
                symbol_retriever,
                nav,
                relative_path,
                regex,
                containing_symbol_name_path=containing_symbol_name_path,
            )
            result = symbol_retriever.find_field_path_usages(target, include_snippets=include_snippets)

        if require_complete:
            IncompleteCoverageError.check("find_field_path_usages", result.status)
        renderer = LspFieldPathUsagesRenderer(self._agent, max_answer_chars)
        return LspFieldPathUsages(result, renderer)

    @facade_method(uses_project_server=True, corresponding_tool=GetStructShapeTool)
    def get_struct_shape(
        self,
        relative_path: str,
        regex: str,
        containing_symbol_name_path: str | None = None,
        max_depth: int = 4,
        *,
        site_mode: StructShapeSiteMode,
        max_answer_chars: int = -1,
        require_complete: bool = False,
        audit_contract: bool = False,
        include_dead_writes: bool = False,
    ) -> LspStructShape:
        r"""
        Returns the cross-file produced and consumed struct field shape (nested field tree) for the
        struct variable or struct prefix expression matched by `regex`.

        An empty ``query.segments`` selects the root variable. Field paths are relative to the selection.
        Detailed queries and unresolved examples include their zero-based line and UTF-16 start column.
        The server returns up to 40 unresolved examples. The total includes omitted and filtered candidates.
        Field count describes the returned tree. Field and depth limits are reported separately.
        Coverage causes identify production or consumption limits separately from filtered sites.

        :param require_complete: Raise on partial, unsupported or truncated analysis within the requested scope.
        :param relative_path: the relative path to the source file containing the struct reference.
        :param regex: a regular expression with one capturing group matching the target struct variable
            or prefix field segment. Uses Python syntax with MULTILINE and DOTALL flags enabled.
        :param containing_symbol_name_path: optional name path of a containing symbol whose body shall
            be searched instead of the full file.
        :param max_depth: maximum nested field depth to expand (1..8, default 4).
        :param site_mode: ``counts`` returns totals only for confirmed occurrences.
            ``sampled`` also retrieves up to three producers, three readers and two existence checks per field.
            Each displayed site gives a zero-based ``line``, a zero-based UTF-16 ``character`` start column,
            and a ``context_id`` that indexes ``site_contexts``.
            The sampled result keeps the full ranges even when the answer limit hides them.
        :param max_answer_chars: max result length; -1 for default.
        :param audit_contract: if True, attach a strictly sound closed-world contract audit identifying
            ``missing_required_field`` and ``unchecked_conditional_read`` anomalies on complete subtrees.
        :param include_dead_writes: if True (requires ``audit_contract=True``), also report ``dead_write``
            fields written without any consumption or existence check anywhere in their complete subtree.
        :return: structured produced/consumed struct field tree with tri-state completeness metadata.
        """
        if include_dead_writes and not audit_contract:
            raise ValueError("include_dead_writes=True requires audit_contract=True.")
        StructShapeResult.validate_options(max_depth, site_mode)
        project = self._get_project()
        if not PathUtils.is_clean_relative_path(relative_path):
            raise ValueError(f"{relative_path=} must be a clean repository-relative path without '..' segments")
        project.validate_relative_path(relative_path, require_not_ignored=True)
        project.ls_sync_file_system_changes()
        symbol_retriever = self._create_symbol_retriever()

        lang_server = symbol_retriever.get_language_server(relative_path)
        nav = lang_server.get_authoritative_navigation()
        if nav is None:
            result = StructShapeResult.unsupported(
                "Field analysis requires source-bound MATLAB navigation.", max_depth=max_depth, site_mode=site_mode
            )
        else:
            target = self._resolve_regex_to_bound_target(
                symbol_retriever,
                nav,
                relative_path,
                regex,
                containing_symbol_name_path=containing_symbol_name_path,
            )
            result = symbol_retriever.get_struct_shape(target, max_depth=max_depth, site_mode=site_mode)
        if require_complete:
            IncompleteCoverageError.check(
                "get_struct_shape", result.status, truncated=result.truncated_by_depth or result.truncated_by_field_limit
            )
        renderer = LspStructShapeRenderer(self._agent, max_answer_chars)
        return LspStructShape(
            result,
            renderer,
            audit_contract=audit_contract,
            include_dead_writes=include_dead_writes,
        )

    @facade_method(uses_project_server=True, corresponding_tool=FindOutgoingCallsTool)
    def find_outgoing_calls(
        self,
        relative_path: str,
        caller_kind: Literal["name", "script"],
        name_path: str | None = None,
        include_external: bool = False,
        max_answer_chars: int = -1,
        require_complete: bool = False,
    ) -> LspOutgoingCalls:
        """
        Finds depth-1 outgoing calls made by an explicit named callable (``caller_kind="name"``)
        or script file (``caller_kind="script"``) in ``relative_path``.

        Authoritative servers (such as MATLAB) return closed-world verified edges and explicit
        unresolved sites. Other LSP 3.17 servers that implement ``textDocument/prepareCallHierarchy``
        and ``callHierarchy/outgoingCalls`` return best-effort edges with ``status="partial"`` and a
        ``best_effort_note`` (failing closed when ``require_complete=True``).

        :param require_complete: Raise on partial or unsupported analysis within the requested scope.
        :param relative_path: the relative path to the file containing the caller.
        :param caller_kind: explicit caller kind, either ``"name"`` or ``"script"``.
        :param name_path: required non-blank name path when ``caller_kind="name"``; must be ``None``
            when ``caller_kind="script"``. The legacy ``"<file>"`` sentinel is rejected.
        :param include_external: whether to include external/toolbox/builtin callees in the output. Default False.
        :param max_answer_chars: maximum answer length including the warning. Use -1 for the default.
            A partial or unsupported result needs at least eight characters.
        :return: outgoing calls with completeness computed after project filtering. Full ranges become zero-based
            line and UTF-16 start columns in reduced per-site output. Shortening preserves all admitted sites.

        """
        if caller_kind == "name":
            if not isinstance(name_path, str) or not name_path.strip():
                raise ValueError("name_path must be a non-empty string when caller_kind='name'.")
            if name_path.strip() == "<file>":
                raise ValueError("Legacy '<file>' sentinel is unsupported; pass caller_kind='script' with name_path=None.")
        elif caller_kind == "script":
            if name_path is not None:
                raise ValueError("name_path must be None when caller_kind='script'.")
        else:
            raise ValueError(f"caller_kind must be 'name' or 'script', got {caller_kind!r}.")

        self._get_project().validate_relative_path(relative_path, require_not_ignored=True)
        self._get_project().ls_sync_file_system_changes()
        symbol_retriever = self._create_symbol_retriever()
        result = symbol_retriever.find_outgoing_calls(
            relative_file_path=relative_path,
            caller_kind=caller_kind,
            name_path=name_path,
        )
        if require_complete:
            IncompleteCoverageError.check("find_outgoing_calls", result.status)
        renderer = LspOutgoingCallsRenderer(self._agent, max_answer_chars)
        return LspOutgoingCalls(result, renderer, include_external=include_external)

    @facade_method(uses_project_server=True, corresponding_tool=FindTypeHierarchyTool)
    def find_type_hierarchy(
        self,
        name_path: str,
        relative_path: str,
        direction: Literal["subtypes", "supertypes"] = "subtypes",
        include_info: bool = False,
        include_kinds: Sequence[int] = (),
        exclude_kinds: Sequence[int] = (),
        max_answer_chars: int = -1,
    ) -> LspSymbolCollection:
        """
        Finds the subtypes or the supertypes of the type at the given `name_path` over the language server's
        type hierarchy.

        The direct ones per the LSP specification, though some servers (pyrefly) include the indirect ones too.
        Types defined outside the project are not included. When the server provides no type hierarchy, the result
        is empty and its ``completeness_warning`` says so.

        :param name_path: the type's name path
        :param relative_path: the relative path to the file containing the type.
            Note that here you can't pass a directory but must pass a file.
        :param direction: "subtypes" (the classes extending it, the types implementing it) or "supertypes"
            (the bases it extends, the interfaces it implements)
        :param include_info: whether to include additional info (hover-like, typically including docstring and
            signature), about the related types.
        :param include_kinds: (optional) limits results to the given LSP symbol kinds (integers, i.e. values of `SymbolKind`)
        :param exclude_kinds: (optional) list of LSP symbol kinds (integers, i.e. values of `SymbolKind`) to exclude.
        :return: the types related to the given type in the requested direction
        """
        self._validate_lsp_file_target(relative_path)
        self._get_project().ls_sync_file_system_changes()

        symbol_retriever = self._create_symbol_retriever()
        result = symbol_retriever.find_type_hierarchy_symbols_with_status(
            name_path,
            relative_file_path=relative_path,
            subtypes=direction == "subtypes",
            include_body=False,
            include_kinds=self._parse_kinds(include_kinds),
            exclude_kinds=self._parse_kinds(exclude_kinds),
        )
        completeness_warning = None
        if result.coverage.status == "unsupported":
            completeness_warning = f"WARNING: Type hierarchy results are unsupported{format_navigation_coverage(result.coverage)}"
        output_params = SymbolOutputParams(kind=True, relative_path=True, body_location=True, include_info=include_info)
        renderer = LspSymbolCollectionRenderer(self._agent, max_answer_chars, output_params)
        return LspSymbolCollection(
            result.symbols,
            renderer,
            self._request_info(symbol_retriever, result.symbols, output_params),
            completeness_warning=completeness_warning,
        )

    @facade_method(uses_project_server=True, corresponding_tool=FindDeclarationTool)
    def find_declaration(
        self,
        relative_path: str,
        regex: str,
        containing_symbol_name_path: str | None = None,
        include_body: bool = False,
        include_info: bool = False,
    ) -> LspSymbol:
        r"""
        Finds the declaration of a symbol based on an occurrence of the symbol in a source file, specified by a regex.

        :param relative_path: the relative path to the source file containing the symbol for which to find the declaration.
        :param regex: a regular expression with one group, where the group matches the symbol for which to perform the lookup.
            For example, to find the declaration of the `process` method in a call like `obj.process()`,
            pass an expression like "obj\.(process)\(process_input_arg=37\)".
            Prefer regexes with sufficiently large context around the group to render the match unambiguous.
            Uses Python syntax with MULTILINE and DOTALL flags enabled.
        :param containing_symbol_name_path: optional name path of a containing symbol whose body shall be searched instead of the full file.
        :param include_body: whether to include the symbol's body in the result. Default False.
        :param include_info: whether to include additional info (hover-like). Default False.
            When True (and include_body is False), unresolved external declarations also append
            available external hover/help info to the raised ValueError.
        :return: the declaring symbol
        """
        self._get_project().validate_relative_path(relative_path)
        self._get_project().ls_sync_file_system_changes()
        symbol_retriever = self._create_symbol_retriever()

        # capture exact source evidence when the server provides authoritative navigation
        lang_server = symbol_retriever.get_language_server(relative_path)
        nav = lang_server.get_authoritative_navigation() if lang_server is not None else None
        if isinstance(nav, AuthoritativeNavigation):
            bound_target = self._resolve_regex_to_bound_target(
                symbol_retriever,
                nav,
                relative_path,
                regex,
                containing_symbol_name_path=containing_symbol_name_path,
            )
            line = bound_target.position.line
            lsp_col = bound_target.position.character
            defining_result = symbol_retriever.find_declaration_for_bound_target(
                bound_target,
                include_body=include_body,
            )
        else:
            # find relevant location for lookup (converting Python code-point col -> LSP UTF-16 col)
            line, lsp_col = self._resolve_regex_to_lsp_position(
                symbol_retriever,
                relative_path,
                regex,
                containing_symbol_name_path=containing_symbol_name_path,
            )

            # retrieve declaration
            defining_result = symbol_retriever.find_declaration_with_status(
                relative_file_path=relative_path, line=line, column=lsp_col, include_body=include_body
            )
        defining_symbol = defining_result.symbol
        if defining_symbol is None:
            base_msg = self._format_unresolved_declaration_error(defining_result, relative_path, line, lsp_col)
            if defining_result.status == "external" and include_info and not include_body:
                try:
                    ext_info = symbol_retriever.request_info_at_position(relative_path, line, lsp_col)
                except Exception as exc:
                    log.debug("Failed to retrieve external hover info for %s:%d:%d: %s", relative_path, line, lsp_col, exc)
                    ext_info = None
                if ext_info:
                    max_info_chars = min(4096, max(512, self._agent.serena_config.default_max_tool_answer_chars // 2))
                    bounded_info = _bound_external_declaration_info(ext_info, max_info_chars)
                    if bounded_info:
                        raise ValueError(f"{base_msg}\n\nInfo:\n{bounded_info}")
            raise ValueError(base_msg)

        output_params = SymbolOutputParams(
            kind=True, relative_path=True, body_location=True, include_body=include_body, include_info=include_info
        )
        collection_renderer = LspSymbolCollectionRenderer(self._agent, -1, output_params)
        info = self._request_info(symbol_retriever, [defining_symbol], output_params).get(defining_symbol)
        return LspSymbol(defining_symbol, LspSymbolRenderer(self._agent, -1, collection_renderer), info)

    @facade_method(uses_project_server=True, corresponding_tool=GetDiagnosticsForFileTool)
    def get_diagnostics_for_file(
        self, relative_path: str, start_line: int = 0, end_line: int = -1, min_severity: int = 4, max_answer_chars: int = -1
    ) -> LspDiagnostics:
        """
        Gets diagnostics for a file.

        Diagnostics are grouped as `relative_path -> severity -> name_path -> diagnostics_results`.
        If a diagnostic cannot be mapped to a symbol, it is grouped under the special name path `<file>`.
        If the language server does not report in time, the result starts with a warning; the absence of diagnostics
        is then not significant.

        :param relative_path: the relative path to the file to inspect.
        :param start_line: the first 0-based line to include. Defaults to 0.
        :param end_line: the last 0-based line to include. Defaults to -1, which means until the end of the file.
        :param min_severity: minimum LSP severity to include, where 1=Error, 2=Warning, 3=Information, 4=Hint.
            Diagnostics with lower-or-equal numeric severity are returned.
        :return: the grouped diagnostics for the requested file.
        """
        self._get_project().validate_relative_path(relative_path)
        symbol_retriever = self._create_symbol_retriever()
        if not symbol_retriever.can_analyze_file(relative_path):
            raise ValueError(f"No configured language server supports this file: {relative_path}")

        self._get_project().ls_sync_file_system_changes()
        result = symbol_retriever.get_file_diagnostics_with_status(
            relative_file_path=relative_path, start_line=start_line, end_line=end_line, min_severity=min_severity
        )

        grouped_diagnostics = GroupedDiagnostics()
        for diagnostic in result.diagnostics:
            diag_start = diagnostic["range"]["start"]
            owner_symbol = symbol_retriever.find_diagnostic_owner_symbol(
                relative_file_path=relative_path, line=diag_start["line"], column=diag_start["character"]
            )
            name_path = owner_symbol.get_name_path() if owner_symbol is not None else self.FILE_LEVEL_DIAGNOSTIC_BUCKET
            grouped_diagnostics.add(relative_path, name_path, diagnostic)

        return self._create_diagnostics(grouped_diagnostics, [] if result.is_reported else [relative_path], max_answer_chars)

    @facade_method(uses_project_server=True, corresponding_tool=GetDiagnosticsForSymbolTool)
    def get_diagnostics_for_symbol(
        self,
        name_path: str,
        reference_file: str = "",
        check_symbol_references: bool = False,
        min_severity: int = 4,
        max_answer_chars: int = -1,
    ) -> LspDiagnostics:
        """
        Gets diagnostics for the specified symbol.

        When `check_symbol_references` is true, diagnostics for all referencing symbols are also included.
        The result is grouped as `relative_path -> severity -> name_path -> diagnostics_results`.
        If the language server does not report in time, the result starts with a warning; the absence of diagnostics
        is then not significant.

        :param name_path: the name path of the symbol to inspect.
        :param reference_file: optional file path used to disambiguate the symbol search.
        :param check_symbol_references: whether to additionally collect diagnostics for symbols that reference the symbol.
        :param min_severity: minimum LSP severity to include, where 1=Error, 2=Warning, 3=Information, 4=Hint.
            Diagnostics with lower-or-equal numeric severity are returned.
        :return: the grouped diagnostics for the requested symbol and, optionally, its referencing symbols.
        """
        if reference_file:
            self._get_project().validate_relative_path(reference_file)

        self._get_project().ls_sync_file_system_changes()

        symbol_retriever = self._create_symbol_retriever()
        result = symbol_retriever.get_symbol_diagnostics_with_status(
            name_path=name_path,
            reference_file=reference_file or None,
            check_symbol_references=check_symbol_references,
            min_severity=min_severity,
        )

        grouped_diagnostics = GroupedDiagnostics()
        for symbol, diagnostics in result.diagnostics_by_symbol.items():
            relative_path = symbol.relative_path
            if relative_path is None:
                continue
            for diagnostic in diagnostics:
                grouped_diagnostics.add(relative_path, symbol.get_name_path(), diagnostic)

        return self._create_diagnostics(grouped_diagnostics, result.unreported_files, max_answer_chars)

    @staticmethod
    def _validate_only_kinds(only_kinds: Sequence[str] | None) -> list[str] | None:
        if only_kinds is None:
            return None
        if isinstance(only_kinds, str):
            raise ValueError("only_kinds must be a sequence of LSP CodeActionKind strings (e.g. ['quickfix']), not a single string.")
        kinds_list = list(only_kinds)
        for kind in kinds_list:
            if not isinstance(kind, str):
                raise ValueError(f"Each entry in only_kinds must be a string; got {type(kind).__name__}.")
        return kinds_list

    def _validate_lsp_file_target(self, relative_path: str) -> None:
        project = self._get_project()
        project.validate_relative_path(relative_path, require_not_ignored=True)
        abs_path = os.path.join(project.project_root, relative_path)
        if not os.path.isfile(abs_path):
            raise FileNotFoundError(f"File not found: {relative_path}")
        symbol_retriever = self._create_symbol_retriever()
        if not symbol_retriever.can_analyze_file(relative_path):
            raise ValueError(f"No configured language server supports this file: {relative_path}")

    @facade_method(uses_project_server=True, corresponding_tool=FindImpactedTestsTool)
    def find_impacted_tests(
        self,
        relative_paths: Sequence[str] | None = None,
        name_paths: Sequence[str] | None = None,
        from_git_diff: bool = False,
        max_depth: int = 4,
        max_nodes: int = 128,
        require_complete: bool = False,
        max_answer_chars: int = -1,
    ) -> LspImpactedTests:
        """
        Finds tests statically impacted by changes to source files or symbols via bounded reverse
        caller/subtype BFS without executing user tests.

        :param relative_paths: optional sequence of repository-relative changed source file paths.
        :param name_paths: optional sequence of symbol name paths within ``relative_paths``.
        :param from_git_diff: if True (and ``relative_paths`` is omitted), discover modified tracked
            files via ``git status``.
        :param max_depth: maximum reverse BFS hops from seed symbols (0..12, default 4).
        :param max_nodes: maximum distinct symbols visited during BFS (1..1024, default 128).
        :param require_complete: if True, raise :class:`IncompleteCoverageError` unless ``status == "complete"``.
        :param max_answer_chars: maximum result length; ``-1`` for the configured default.
        :return: structured impacted-test selection with completeness status, frontier gaps, and
            process-isolated suggested CLI command.
        """
        project = self._get_project()
        project.ls_sync_file_system_changes()
        analyzer = TestImpactAnalyzer(project, self._create_symbol_retriever())
        result = analyzer.analyze(
            relative_paths=relative_paths,
            name_paths=name_paths,
            from_git_diff=from_git_diff,
            max_depth=max_depth,
            max_nodes=max_nodes,
        )
        if require_complete:
            IncompleteCoverageError.check("find_impacted_tests", result.status)
        return LspImpactedTests(result, LspImpactedTestsRenderer(self._agent, max_answer_chars))

    @facade_method(uses_project_server=True, corresponding_tool=GetCodeActionsTool)
    def get_code_actions(
        self,
        relative_path: str,
        start_line: int | None = None,
        end_line: int | None = None,
        only_kinds: Sequence[str] | None = None,
        max_answer_chars: int = -1,
    ) -> LspCodeActions:
        """
        Lists available LSP code actions (quick-fixes and refactorings) for ``relative_path``
        or an inclusive 0-based line range.

        :param relative_path: repository-relative path to inspect.
        :param start_line: optional 0-based inclusive start line.
        :param end_line: optional 0-based inclusive end line.
        :param only_kinds: optional sequence of LSP ``CodeActionKind`` filters (e.g. ``["quickfix"]``).
        :param max_answer_chars: maximum result length; ``-1`` for the configured default.
        :return: structured code actions with stable ``action_id`` handles for ``apply_code_action``.
        """
        validated_kinds = self._validate_only_kinds(only_kinds)
        self._validate_lsp_file_target(relative_path)
        self._get_project().ls_sync_file_system_changes()
        actions = self._create_ls_code_editor().get_code_actions(
            relative_path,
            start_line=start_line,
            end_line=end_line,
            only_kinds=validated_kinds,
        )
        return LspCodeActions(actions, LspCodeActionsRenderer(self._agent, max_answer_chars))

    # edit operations

    @facade_method(can_edit=True, uses_project_server=True, corresponding_tool=FormatFileTool)
    def format_file(
        self,
        relative_path: str,
        start_line: int | None = None,
        end_line: int | None = None,
        tab_size: int = 4,
        insert_spaces: bool = True,
        dry_run: bool = False,
        max_answer_chars: int = -1,
    ) -> LspFormatFileResult:
        """
        Formats ``relative_path`` (or an inclusive 0-based line range) using the language server's
        canonical formatter, preserving uniform line endings and short-circuiting no-ops.

        :param relative_path: repository-relative path to format.
        :param start_line: optional 0-based inclusive start line for range formatting.
        :param end_line: optional 0-based inclusive end line for range formatting.
        :param tab_size: spaces per indentation level (default 4).
        :param insert_spaces: indent using spaces instead of tabs (default True).
        :param dry_run: if True, preview the unified diff without modifying disk.
        :param max_answer_chars: maximum result length; ``-1`` for the configured default.
        :return: formatting outcome including edit count and unified diff on changes.
        """
        self._validate_lsp_file_target(relative_path)
        self._get_project().ls_sync_file_system_changes()
        result = self._create_ls_code_editor().format_file(
            relative_path,
            start_line=start_line,
            end_line=end_line,
            tab_size=tab_size,
            insert_spaces=insert_spaces,
            dry_run=dry_run,
        )
        return LspFormatFileResult(result, LspFormatFileRenderer(self._agent, max_answer_chars))

    @facade_method(can_edit=True, uses_project_server=True, corresponding_tool=ApplyCodeActionTool)
    def apply_code_action(
        self,
        relative_path: str,
        action_id: str | None = None,
        title: str | None = None,
        start_line: int | None = None,
        end_line: int | None = None,
        only_kinds: Sequence[str] | None = None,
        dry_run: bool = False,
        max_answer_chars: int = -1,
    ) -> LspApplyCodeActionResult:
        """
        Applies a uniquely matched LSP code action's ``WorkspaceEdit`` transactionally (with
        optional ``dry_run=True`` diff preview).

        :param relative_path: repository-relative path containing the diagnostic or code action.
        :param action_id: stable ``action_id`` returned by ``get_code_actions``.
        :param title: exact code action title (when ``action_id`` is omitted).
        :param start_line: optional 0-based inclusive start line narrowing action lookup.
        :param end_line: optional 0-based inclusive end line narrowing action lookup.
        :param only_kinds: optional sequence of LSP ``CodeActionKind`` filters.
        :param dry_run: if True, preview the unified diff without modifying disk.
        :param max_answer_chars: maximum result length; ``-1`` for the configured default.
        :return: applied code action summary including affected files and unified diff.
        """
        validated_kinds = self._validate_only_kinds(only_kinds)
        self._validate_lsp_file_target(relative_path)
        self._get_project().ls_sync_file_system_changes()
        result = self._create_ls_code_editor().apply_code_action(
            relative_path,
            action_id=action_id,
            title=title,
            start_line=start_line,
            end_line=end_line,
            only_kinds=validated_kinds,
            dry_run=dry_run,
        )
        return LspApplyCodeActionResult(result, LspApplyCodeActionRenderer(self._agent, max_answer_chars))

    @facade_method(uses_project_server=True, can_edit=True, corresponding_tool=RenameSymbolTool)
    def rename_symbol(self, name_path: str, relative_path: str, new_name: str) -> str:
        """
        Renames the symbol with the given `name_path` to `new_name` throughout the entire codebase.
        Note: for languages with method overloading, like Java, name_path may have to include a method's
        signature to uniquely identify a method.

        :param name_path: name path of the symbol to rename
        :param relative_path: the relative path to the file containing the symbol to rename
        :param new_name: the new name for the symbol
        :return: a result summary indicating success or failure
        """
        self._get_project().validate_relative_path(relative_path)
        self._get_project().ls_sync_file_system_changes()
        return self._create_ls_code_editor().rename_symbol(name_path, relative_path=relative_path, new_name=new_name)

    @facade_method(uses_project_server=True, can_edit=True, corresponding_tool=SafeDeleteSymbol)
    def safe_delete_symbol(self, name_path_pattern: str, relative_path: str) -> str:
        """
        Deletes the symbol if it is safe to do so (i.e., if there are no references to it)
        or returns a list of references to it.

        :param name_path_pattern: name path of the symbol to delete
        :param relative_path: the relative path to the file containing the symbol to delete
        :return: a success message, or a message listing the references preventing deletion
        """
        self._get_project().validate_relative_path(relative_path)
        self._get_project().ls_sync_file_system_changes()

        return self._create_ls_code_editor().safe_delete_symbol(name_path_pattern, relative_path)

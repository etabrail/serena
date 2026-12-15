# SPDX-License-Identifier: GPL-3.0-or-later
"""
The implementation of language server (LSP)-backed operations.
"""

import logging
import os
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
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
)
from serena.tools import (
    FindDeclarationTool,
    FindFieldPathUsagesTool,
    FindImplementationsTool,
    FindOutgoingCallsTool,
    FindReferencingSymbolsTool,
    FindSymbolTool,
    GetDiagnosticsForFileTool,
    GetDiagnosticsForSymbolTool,
    GetStructShapeTool,
    GetSymbolsOverviewTool,
    RenameSymbolTool,
    RestartLanguageServerTool,
    SafeDeleteSymbol,
)
from serena.util.file_system import is_symlink_or_junction, normalize_platform_path
from serena.util.text_utils import LineType, MatchedConsecutiveLines, TextLine, TextOutputUtils, find_text_coordinates
from solidlsp.ls import (
    FieldPathCategoryResult,
    FieldPathOccurrence,
    FieldPathUsagesResult,
    SafeDeletePlanResult,
    StructShapeFieldNode,
    StructShapeResult,
    StructShapeSite,
    UnresolvedReferenceCandidate,
)
from solidlsp.ls_utils import PathUtils, TextUtils
from solidlsp.lsp_protocol_handler.lsp_types import SymbolKind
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
    OutgoingCallTargetKind,
    ResolvedCallSite,
    UnresolvedCallSite,
)
from solidlsp.symbol_source import StaleSymbolSourceError, SymbolSourceSnapshot, SymbolSourceVerifier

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
    The references to a symbol (`ReferenceInLanguageServerSymbol`) together with typed
    completeness metadata (`ReferencingLanguageServerSymbolsResult`).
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
        :param result: typed reference result including completeness status, scope, unresolved candidates,
            failed/skipped files, and dropped locations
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
    When incomplete-analysis evidence is present (unresolved candidates, failed/skipped files, or dropped
    locations), appends a bounded, budget-aware evidence section preserved across shortening tiers.
    """

    DEFAULT_MAX_UNRESOLVED_CANDIDATES = 25
    DEFAULT_MAX_FAILED_FILES = 20
    DEFAULT_MAX_SKIPPED_FILES = 20
    MAX_EXPRESSION_CHARS = 160
    MAX_REASON_CHARS = 240
    RANGE_CONVENTION = "0-based line and UTF-16 character offsets"

    def __init__(self, agent: "SerenaAgent", max_answer_chars: int, grouper: SymbolDictGrouper):
        super().__init__(agent, max_answer_chars)
        self._grouper = grouper

    @staticmethod
    def _truncate_text(text: str, max_chars: int) -> str:
        compact = " ".join(text.split())
        if len(compact) <= max_chars:
            return compact
        return f"{compact[: max_chars - 3]}..."

    @staticmethod
    def _format_candidate_path(cand: UnresolvedReferenceCandidate) -> str:
        if cand.relative_path:
            lowered = cand.relative_path.lower()
            if not lowered.startswith("file:") and "://" not in cand.relative_path:
                return cand.relative_path
        # Never disclose raw file: URIs or unnormalized filesystem URIs in MCP output
        return "<unresolved_path>"

    @staticmethod
    def _format_diagnostic_file_path(entry: str) -> str:
        lowered = entry.lower()
        if lowered.startswith("file:") or "://" in entry:
            return "<unresolved_path>"
        return entry

    @staticmethod
    def _serialize_range(r: Any) -> dict[str, Any]:
        return {
            "start": {"line": r["start"]["line"], "character": r["start"]["character"]},
            "end": {"line": r["end"]["line"], "character": r["end"]["character"]},
        }

    @staticmethod
    def _has_incomplete_evidence(res: ReferencingLanguageServerSymbolsResult) -> bool:
        return res.status != "complete" and bool(
            res.unresolved_candidates or res.failed_files or res.skipped_files or res.dropped_locations
        )

    def _build_evidence_payload(
        self,
        res: ReferencingLanguageServerSymbolsResult,
        *,
        max_candidates: int,
        max_failed_files: int,
        max_skipped_files: int,
        include_expression: bool = True,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": res.status,
            "symbol_scope": res.symbol_scope,
            "non_exhaustive": True,
        }

        shown_candidates = res.unresolved_candidates[:max_candidates] if max_candidates > 0 else []
        if shown_candidates:
            payload["range_coordinates"] = self.RANGE_CONVENTION

        if res.unresolved_candidates:
            total_cands = len(res.unresolved_candidates)
            omitted_cands = total_cands - len(shown_candidates)
            payload["unresolved_candidates_total"] = total_cands
            if omitted_cands > 0:
                payload["unresolved_candidates_omitted"] = omitted_cands
            if shown_candidates:
                serialized: list[dict[str, Any]] = []
                for cand in shown_candidates:
                    c_dict: dict[str, Any] = {
                        "relative_path": self._format_candidate_path(cand),
                        "range": self._serialize_range(cand.range),
                    }
                    if include_expression:
                        c_dict["expression"] = self._truncate_text(cand.expression, self.MAX_EXPRESSION_CHARS)
                    c_dict["reason"] = self._truncate_text(cand.reason, self.MAX_REASON_CHARS)
                    serialized.append(c_dict)
                payload["unresolved_candidates"] = serialized

        if res.failed_files:
            total_failed = len(res.failed_files)
            shown_failed = res.failed_files[:max_failed_files] if max_failed_files > 0 else []
            omitted_failed = total_failed - len(shown_failed)
            payload["failed_files_total"] = total_failed
            if omitted_failed > 0:
                payload["failed_files_omitted"] = omitted_failed
            if shown_failed:
                payload["failed_files"] = [self._format_diagnostic_file_path(f) for f in shown_failed]

        if res.skipped_files:
            total_skipped = len(res.skipped_files)
            shown_skipped = res.skipped_files[:max_skipped_files] if max_skipped_files > 0 else []
            omitted_skipped = total_skipped - len(shown_skipped)
            payload["skipped_files_total"] = total_skipped
            if omitted_skipped > 0:
                payload["skipped_files_omitted"] = omitted_skipped
            if shown_skipped:
                payload["skipped_files"] = [self._format_diagnostic_file_path(f) for f in shown_skipped]

        if res.dropped_locations:
            # Never disclose raw outside/symlinked/ignored paths or URIs in rendered output
            payload["dropped_locations_count"] = len(res.dropped_locations)
            payload["dropped_location_reasons"] = dict(sorted(Counter(d.reason for d in res.dropped_locations).items()))

        return payload

    def _format_evidence_section(self, payload: dict[str, Any]) -> str:
        if "range_coordinates" in payload:
            header = "Incomplete reference evidence (0-based line/character; non-exhaustive — additional unresolved references may exist):"
        else:
            header = "Incomplete reference evidence (non-exhaustive — additional unresolved references may exist):"
        return f"\n\n{header}\n{self._to_json(payload)}"

    def _fit_evidence_section(
        self,
        res: ReferencingLanguageServerSymbolsResult,
        budget: int,
        *,
        allow_counts_only: bool = True,
    ) -> str | None:
        if budget <= 0:
            return None

        def _render_counts(n_cands: int, n_failed: int, n_skipped: int, *, include_expr: bool) -> str:
            return self._format_evidence_section(
                self._build_evidence_payload(
                    res,
                    max_candidates=n_cands,
                    max_failed_files=n_failed,
                    max_skipped_files=n_skipped,
                    include_expression=include_expr,
                )
            )

        cap_cands = min(len(res.unresolved_candidates), self.DEFAULT_MAX_UNRESOLVED_CANDIDATES)
        cap_failed = min(len(res.failed_files), self.DEFAULT_MAX_FAILED_FILES)
        cap_skipped = min(len(res.skipped_files), self.DEFAULT_MAX_SKIPPED_FILES)
        has_list_items = (cap_cands + cap_failed + cap_skipped) > 0

        full_section = _render_counts(cap_cands, cap_failed, cap_skipped, include_expr=True)
        if len(full_section) <= budget:
            return full_section

        counts_only = _render_counts(0, 0, 0, include_expr=True)
        if len(counts_only) > budget:
            return None

        def _fit_cands_given(n_failed: int, n_skipped: int) -> tuple[int, bool, str | None]:
            if cap_cands == 0:
                return 0, True, None
            for try_expr in (True, False):
                lo, hi = 1, cap_cands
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

        # Reserve up to 2 slots each for failed_files and skipped_files so candidates do not starve file gaps
        best_section = counts_only
        n_failed = 0
        n_skipped = 0
        for target in range(1, min(cap_failed, 2) + 1):
            cand_sec = _render_counts(0, target, n_skipped, include_expr=True)
            if len(cand_sec) <= budget:
                n_failed = target
                best_section = cand_sec
            else:
                break
        for target in range(1, min(cap_skipped, 2) + 1):
            cand_sec = _render_counts(0, n_failed, target, include_expr=True)
            if len(cand_sec) <= budget:
                n_skipped = target
                best_section = cand_sec
            else:
                break

        n_cands, include_expr, cand_sec_opt = _fit_cands_given(n_failed, n_skipped)
        if cand_sec_opt is not None:
            best_section = cand_sec_opt
        elif cap_cands > 0 and (n_failed > 1 or n_skipped > 1):
            # If reserving 2 file slots prevented even 1 candidate from fitting, trim reservation to 1 each
            reduced_failed = min(n_failed, 1)
            reduced_skipped = min(n_skipped, 1)
            alt_cands, alt_expr, alt_sec = _fit_cands_given(reduced_failed, reduced_skipped)
            if alt_sec is not None:
                n_failed = reduced_failed
                n_skipped = reduced_skipped
                n_cands = alt_cands
                include_expr = alt_expr
                best_section = alt_sec

        # Expand failed_files and skipped_files up to their caps with any leftover budget
        if n_failed < cap_failed:
            lo, hi = n_failed + 1, cap_failed
            while lo <= hi:
                mid = (lo + hi) // 2
                sec = _render_counts(n_cands, mid, n_skipped, include_expr=include_expr)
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
                sec = _render_counts(n_cands, n_failed, mid, include_expr=include_expr)
                if len(sec) <= budget:
                    n_skipped = mid
                    best_section = sec
                    lo = mid + 1
                else:
                    hi = mid - 1

        if has_list_items and (n_cands + n_failed + n_skipped) == 0 and not allow_counts_only:
            return None
        return best_section

    def render(self, obj: LspReferenceCollection) -> str:
        budget = self._get_max_answer_chars()
        if budget <= 0:
            raise ValueError(f"max_answer_chars must be positive; got: max_answer_chars={budget}")

        reference_dicts = []
        ref_summaries = []
        for ref, content_around_ref in zip(obj.references, obj.contents_around_references_, strict=True):
            ref_dict = dict(ref.symbol.to_dict(kind=True, relative_path=True, depth=0, body=False, body_location=True))
            ref_dict["content_around_reference"] = content_around_ref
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

        if not self._has_incomplete_evidence(obj.result):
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

        res = obj.result
        full_evidence = self._format_evidence_section(
            self._build_evidence_payload(
                res,
                max_candidates=self.DEFAULT_MAX_UNRESOLVED_CANDIDATES,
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
            fitted = self._fit_evidence_section(res, remaining, allow_counts_only=allow_counts_only)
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

        # Tiny-budget fallback: preserve warning (if present) and explicit non-zero omitted-evidence counts.
        omitted_parts: list[str] = []
        if res.unresolved_candidates:
            omitted_parts.append(f"unresolved_candidates={len(res.unresolved_candidates)}")
        if res.failed_files:
            omitted_parts.append(f"failed_files={len(res.failed_files)}")
        if res.skipped_files:
            omitted_parts.append(f"skipped_files={len(res.skipped_files)}")
        if res.dropped_locations:
            omitted_parts.append(f"dropped_locations={len(res.dropped_locations)}")
        omitted_note = f"\nOmitted evidence: {', '.join(omitted_parts)}." if omitted_parts else ""
        return f"{warning_prefix}{too_long_msg}{omitted_note}"


class LspDiagnostics(RepresentableViaRenderer):
    """
    Diagnostics grouped as `relative_path -> severity -> name_path -> diagnostics`; see `grouped.get_dict()`.
    """

    grouped: GroupedDiagnostics

    def __init__(self, grouped: GroupedDiagnostics, renderer: "LspDiagnosticsRenderer"):
        """
        :param grouped: the grouped diagnostics
        :param renderer: the renderer to use for representing the diagnostics
        """
        super().__init__(renderer)
        self.grouped = grouped


class LspDiagnosticsRenderer(Renderer[LspDiagnostics]):
    def render(self, obj: LspDiagnostics) -> str:
        return self._limit_length(self._to_json(obj.grouped.get_dict()))


class LspFieldPathUsages(RepresentableViaRenderer):
    """
    Cross-file struct field-path producers, readers, and existence checks with per-category completeness metadata.
    """

    result: FieldPathUsagesResult
    completeness_warning: str | None

    def __init__(
        self,
        result: FieldPathUsagesResult,
        renderer: "LspFieldPathUsagesRenderer",
        snippets_by_location: dict[tuple[str, int], str] | None = None,
        completeness_warning: str | None = None,
    ):
        super().__init__(renderer)
        self.result = result
        self.snippets_by_location_ = snippets_by_location or {}
        self.completeness_warning = completeness_warning


class LspFieldPathUsagesRenderer(Renderer[LspFieldPathUsages]):
    """
    Renders struct field-path usages as compact grouped JSON (0-based line numbers) with explicit
    completeness banners and progressive length-limiting fallbacks that always preserve warnings.
    """

    def __init__(self, agent: "SerenaAgent", max_answer_chars: int):
        super().__init__(agent, max_answer_chars)

    @staticmethod
    def _serialize_occurrence(
        occ: FieldPathOccurrence,
        *,
        snippets_by_location: dict[tuple[str, int], str],
        include_expression: bool,
        include_snippets: bool,
    ) -> dict[str, Any]:
        line = occ.range["start"]["line"]
        entry: dict[str, Any] = {
            "line": line,
            "scope": occ.enclosing_scope,
            "syntax_kind": occ.syntax_kind,
            "match_role": occ.match_role,
            "conditional": occ.conditional,
        }
        if include_expression:
            entry["expression"] = occ.expression
        if occ.origin_label:
            entry["origin_label"] = occ.origin_label
        if occ.via_helper:
            entry["via_helper"] = occ.via_helper
        if include_snippets and occ.relative_path is not None:
            snippet = snippets_by_location.get((occ.relative_path, line))
            if snippet is not None:
                entry["snippet"] = snippet
        return entry

    def _serialize_category(
        self,
        category: FieldPathCategoryResult,
        *,
        snippets_by_location: dict[tuple[str, int], str],
        include_expression: bool,
        include_snippets: bool,
    ) -> dict[str, Any]:
        by_file: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for occ in category.items:
            file_key = occ.relative_path or occ.uri
            by_file[file_key].append(
                self._serialize_occurrence(
                    occ,
                    snippets_by_location=snippets_by_location,
                    include_expression=include_expression,
                    include_snippets=include_snippets,
                )
            )
        cat_dict: dict[str, Any] = {
            "status": category.status,
            "count": len(category.items),
            "by_file": dict(by_file),
        }
        if category.reasons:
            cat_dict["reasons"] = list(category.reasons)
        return cat_dict

    def _build_payload(
        self,
        obj: LspFieldPathUsages,
        *,
        include_expression: bool,
        include_snippets: bool,
    ) -> dict[str, Any]:
        res = obj.result
        payload: dict[str, Any] = {
            "status": res.status,
            "workspace_scope": res.workspace_scope,
        }
        if res.reason:
            payload["reason"] = res.reason
        if res.query is not None:
            payload["query"] = {
                "relative_path": res.query.relative_path or res.query.uri,
                "line": res.query.range["start"]["line"],
                "root_variable": res.query.root_variable,
                "field_path": list(res.query.field_path),
                "canonical_path": res.query.canonical_path,
                "enclosing_scope": res.query.enclosing_scope,
                "origins": list(res.query.origins),
            }
        payload["producers"] = self._serialize_category(
            res.producers,
            snippets_by_location=obj.snippets_by_location_,
            include_expression=include_expression,
            include_snippets=include_snippets,
        )
        payload["readers"] = self._serialize_category(
            res.readers,
            snippets_by_location=obj.snippets_by_location_,
            include_expression=include_expression,
            include_snippets=include_snippets,
        )
        payload["existence_checks"] = self._serialize_category(
            res.existence_checks,
            snippets_by_location=obj.snippets_by_location_,
            include_expression=include_expression,
            include_snippets=include_snippets,
        )
        if res.unresolved_candidates:
            cands: list[dict[str, Any]] = []
            for cand in res.unresolved_candidates:
                c_dict: dict[str, Any] = {
                    "relative_path": cand.relative_path or cand.uri,
                    "line": cand.range["start"]["line"],
                    "category": cand.category,
                    "kind": cand.kind,
                    "reason": cand.reason,
                }
                if include_expression:
                    c_dict["expression"] = cand.expression
                cands.append(c_dict)
            payload["unresolved_candidates"] = cands
        if res.failed_files:
            payload["failed_files"] = list(res.failed_files)
        if res.skipped_files:
            payload["skipped_files"] = list(res.skipped_files)
        if res.dropped_locations:
            # Never disclose raw outside/symlinked filesystem paths or URIs in rendered output
            payload["dropped_locations_count"] = len(res.dropped_locations)
            payload["dropped_locations"] = [{"reason": d.reason} for d in res.dropped_locations]
        return payload

    def render(self, obj: LspFieldPathUsages) -> str:
        res = obj.result
        warning = obj.completeness_warning
        warning_prefix = f"{warning}\n" if warning else ""

        full_json = self._to_json(self._build_payload(obj, include_expression=True, include_snippets=bool(obj.snippets_by_location_)))
        result = f"{warning_prefix}{full_json}"

        def make_compact_without_snippets_and_expressions() -> str:
            compact_json = self._to_json(self._build_payload(obj, include_expression=False, include_snippets=False))
            return f"{warning_prefix}Compact field-path usages:\n{compact_json}"

        def make_per_file_counts() -> str:
            def _counts(cat: FieldPathCategoryResult) -> dict[str, Any]:
                out: dict[str, Any] = {
                    "status": cat.status,
                    "count": len(cat.items),
                    "per_file": dict(Counter(occ.relative_path or occ.uri for occ in cat.items)),
                }
                if cat.reasons:
                    out["top_reasons"] = list(cat.reasons[:3])
                return out

            summary_payload: dict[str, Any] = {
                "status": res.status,
                "canonical_path": res.query.canonical_path if res.query is not None else None,
                "producers": _counts(res.producers),
                "readers": _counts(res.readers),
                "existence_checks": _counts(res.existence_checks),
                "unresolved_candidates": len(res.unresolved_candidates),
            }
            if res.reason:
                summary_payload["reason"] = res.reason
            return f"{warning_prefix}Field-path usage counts per file:\n{self._to_json(summary_payload)}"

        def make_minimal_summary() -> str:
            path_part = f" for {res.query.canonical_path}" if res.query is not None else ""
            return (
                f"{warning_prefix}Field-path usages{path_part} (status={res.status}): "
                f"producers={len(res.producers.items)} ({res.producers.status}), "
                f"readers={len(res.readers.items)} ({res.readers.status}), "
                f"existence_checks={len(res.existence_checks.items)} ({res.existence_checks.status}), "
                f"unresolved={len(res.unresolved_candidates)}."
            )

        rendered = self._limit_length(
            result,
            shortened_result_factories=[
                make_compact_without_snippets_and_expressions,
                make_per_file_counts,
                make_minimal_summary,
            ],
        )
        if warning and warning not in rendered:
            return f"{warning}\n{rendered}"
        return rendered


class LspStructShape(RepresentableViaRenderer):
    """Structured cross-file struct contract (produced & consumed field tree) with completeness metadata."""

    result: StructShapeResult
    include_sites: bool
    completeness_warning: str | None

    def __init__(
        self,
        result: StructShapeResult,
        renderer: "LspStructShapeRenderer",
        *,
        include_sites: bool = True,
        completeness_warning: str | None = None,
    ):
        super().__init__(renderer)
        self.result = result
        self.include_sites = include_sites
        self.completeness_warning = completeness_warning


class LspStructShapeRenderer(Renderer[LspStructShape]):
    """
    Renders cross-file struct shape trees as compact JSON (0-based line numbers) with 4-tier
    progressive shortening and budget-aware WARNING banner reservation.
    """

    def __init__(self, agent: "SerenaAgent", max_answer_chars: int):
        super().__init__(agent, max_answer_chars)

    @staticmethod
    def _serialize_site(site: StructShapeSite) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "relative_path": site.relative_path or site.uri,
            "line": site.range["start"]["line"],
            "expression": site.expression,
            "enclosing_scope": site.enclosing_scope,
            "syntax_kind": site.syntax_kind,
            "conditional": site.conditional,
        }
        if site.via_helper:
            entry["via_helper"] = site.via_helper
        return entry

    def _serialize_field_node(self, node: StructShapeFieldNode, *, include_sites: bool) -> dict[str, Any]:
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
        if include_sites:
            if node.producers:
                entry["producers"] = [self._serialize_site(s) for s in node.producers]
            if node.readers:
                entry["readers"] = [self._serialize_site(s) for s in node.readers]
            if node.existence_checks:
                entry["existence_checks"] = [self._serialize_site(s) for s in node.existence_checks]
        if node.children:
            entry["children"] = {k: self._serialize_field_node(child, include_sites=include_sites) for k, child in node.children.items()}
        return entry

    def _build_payload(self, obj: LspStructShape, *, include_sites: bool) -> dict[str, Any]:
        res = obj.result
        payload: dict[str, Any] = {
            "status": res.status,
            "produced_status": res.produced_status,
            "consumed_status": res.consumed_status,
            "workspace_scope": res.workspace_scope,
            "max_depth": res.max_depth,
            "truncated_by_depth": res.truncated_by_depth,
            "field_count": res.field_count,
        }
        if res.reason:
            payload["reason"] = res.reason
        if res.query is not None:
            payload["query"] = {
                "relative_path": res.query.relative_path or res.query.uri,
                "line": res.query.range["start"]["line"],
                "root_variable": res.query.root_variable,
                "prefix_path": list(res.query.prefix_path),
                "canonical_prefix": res.query.canonical_prefix,
                "enclosing_scope": res.query.enclosing_scope,
                "origins": list(res.query.origins),
            }
        payload["fields"] = {k: self._serialize_field_node(v, include_sites=include_sites) for k, v in res.fields.items()}
        if res.unresolved_candidates:
            payload["unresolved_candidates"] = [
                {
                    "relative_path": cand.relative_path or cand.uri,
                    "line": cand.range["start"]["line"],
                    "category": cand.category,
                    "kind": cand.kind,
                    "expression": cand.expression,
                    "reason": cand.reason,
                }
                for cand in res.unresolved_candidates
            ]
        if res.failed_files:
            payload["failed_files"] = list(res.failed_files)
        if res.skipped_files:
            payload["skipped_files"] = list(res.skipped_files)
        if res.dropped_locations:
            # Never disclose raw outside/symlinked filesystem paths or URIs in rendered output
            payload["dropped_locations_count"] = len(res.dropped_locations)
            payload["dropped_locations"] = [{"reason": d.reason} for d in res.dropped_locations]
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

    @staticmethod
    def _query_target_label(res: StructShapeResult) -> str:
        if res.query is None:
            return ""
        if res.query.canonical_prefix:
            return f"{res.query.root_variable}.{res.query.canonical_prefix}"
        return res.query.root_variable

    def render(self, obj: LspStructShape) -> str:
        budget = self._get_max_answer_chars()
        if budget <= 0:
            raise ValueError(f"max_answer_chars must be positive; got: max_answer_chars={budget}")

        res = obj.result
        warning = obj.completeness_warning
        min_warning_budget = len("WARNING:")
        if warning is not None and budget < min_warning_budget:
            raise ValueError(
                f"max_answer_chars must be at least {min_warning_budget} for warning-bearing struct-shape results; "
                f"got: max_answer_chars={budget}"
            )
        target_label = self._query_target_label(res)
        target_part = f" for {target_label}" if target_label else ""

        def make_compact_tree() -> str:
            return self._to_json(self._build_payload(obj, include_sites=False))

        def make_flat_path_map() -> str:
            flat_fields: dict[str, str] = {}
            self._flatten_fields(res.fields, flat_fields)
            flat_payload: dict[str, Any] = {
                "status": res.status,
                "produced_status": res.produced_status,
                "consumed_status": res.consumed_status,
                "target": target_label or None,
                "field_count": res.field_count,
                "truncated_by_depth": res.truncated_by_depth,
                "fields": flat_fields,
                "unresolved_candidates": len(res.unresolved_candidates),
            }
            if res.reason:
                flat_payload["reason"] = res.reason
            return f"Flat struct shape map:\n{self._to_json(flat_payload)}"

        def make_minimal_summary() -> str:
            trunc_part = ", truncated_by_depth=true" if res.truncated_by_depth else ""
            return (
                f"Struct shape{target_part} (status={res.status}, produced={res.produced_status}, "
                f"consumed={res.consumed_status}): fields={res.field_count}, "
                f"unresolved={len(res.unresolved_candidates)}{trunc_part}."
            )

        if obj.include_sites:
            initial_body = self._to_json(self._build_payload(obj, include_sites=True))
            shortened_factories: list[Callable[[], str]] = [
                lambda: f"Compact struct shape (sites omitted):\n{make_compact_tree()}",
                make_flat_path_map,
                make_minimal_summary,
            ]
        else:
            initial_body = make_compact_tree()
            shortened_factories = [
                make_flat_path_map,
                make_minimal_summary,
            ]

        if warning is None:
            if len(initial_body) <= budget:
                return initial_body
            too_long_msg = (
                f"The answer is too long ({len(initial_body)} characters). "
                "You can adjust your query or raise the max_answer_chars parameter."
            )
            shortened_bodies: list[str] = []
            for make_body in shortened_factories:
                body = make_body()
                shortened_bodies.append(body)
                candidate = f"{too_long_msg}\n{body}"
                if len(candidate) <= budget:
                    return candidate
            for body in shortened_bodies:
                if len(body) <= budget:
                    return body
            if len(too_long_msg) <= budget:
                return too_long_msg
            minimal = shortened_bodies[-1] if shortened_bodies else too_long_msg
            return f"{minimal[: budget - 3]}..." if budget >= 4 else minimal[:budget]

        # Budget-aware WARNING banner reservation: always keep WARNING: and stay <= budget
        full_initial = f"{warning}\n{initial_body}"
        if len(full_initial) <= budget:
            return full_initial

        too_long_msg = (
            f"The answer is too long ({len(full_initial)} characters). You can adjust your query or raise the max_answer_chars parameter."
        )
        shortened_bodies = [make_body() for make_body in shortened_factories]

        # 1. Try shortened tiers with the full WARNING banner
        for body in shortened_bodies:
            cand_with_note = f"{warning}\n{too_long_msg}\n{body}"
            if len(cand_with_note) <= budget:
                return cand_with_note
            cand = f"{warning}\n{body}"
            if len(cand) <= budget:
                return cand

        # 2. Shorten the WARNING banner (reason first, then status-only) to fit alongside shortened tiers
        compact_reason = " ".join(res.reason.split()) if res.reason else ""
        compact_banner = f"WARNING: Struct-shape results are {res.status} (produced={res.produced_status}, consumed={res.consumed_status})"
        short_banner = f"WARNING: Struct shape is {res.status}"
        tiny_banner = f"WARNING: {res.status}"

        for body in shortened_bodies:
            # Try compact_banner + as much reason as fits + body
            if compact_reason:
                rem = budget - len(compact_banner) - 1 - len(body)
                if rem >= 10:
                    avail = rem - 2  # ": "
                    snippet = f"{compact_reason[: avail - 3]}..." if len(compact_reason) > avail else compact_reason
                    cand = f"{compact_banner}: {snippet}\n{body}"
                    if len(cand) <= budget:
                        return cand
            for banner in (compact_banner, short_banner, tiny_banner):
                cand = f"{banner}\n{body}"
                if len(cand) <= budget:
                    return cand

        # 3. Very small budget: preserve WARNING banner within budget
        if len(warning) <= budget:
            return warning
        if len(compact_banner) <= budget:
            if compact_reason and budget - len(compact_banner) >= 10:
                avail = budget - len(compact_banner) - 2
                snippet = f"{compact_reason[: avail - 3]}..." if len(compact_reason) > avail else compact_reason
                return f"{compact_banner}: {snippet}"
            return compact_banner
        if len(short_banner) <= budget:
            return short_banner
        if len(tiny_banner) <= budget:
            return tiny_banner
        return "WARNING:"


class LspOutgoingCalls(RepresentableViaRenderer):
    """Structured depth-1 outgoing calls result with site-preserving verified evidence and completeness metadata."""

    result: AuthoritativeOutgoingResult
    include_external: bool
    completeness_warning: str | None

    def __init__(
        self,
        result: AuthoritativeOutgoingResult,
        renderer: "LspOutgoingCallsRenderer",
        *,
        include_external: bool = False,
        completeness_warning: str | None = None,
    ):
        super().__init__(renderer)
        self.result = result
        self.include_external = include_external
        self.completeness_warning = completeness_warning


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

    @staticmethod
    def _external_target_group_key(target: ExternalNavigationTarget) -> tuple[str, str, str, str | None]:
        file_key: str | None = None
        if isinstance(target, FileExternalTarget):
            try:
                file_key = os.path.normcase(os.path.normpath(PathUtils.uri_to_path(target.uri)))
            except (ValueError, OSError):
                file_key = target.uri.lower()
        return (target.origin, target.qualified_name, target.kind, file_key)

    @classmethod
    def _group_sites(
        cls,
        res: AuthoritativeOutgoingResult,
    ) -> tuple[
        list[tuple[NavigationEntity, OutgoingCallTargetKind, list[tuple[ResolvedCallSite, CallEdge]]]],
        list[tuple[ExternalNavigationTarget, OutgoingCallTargetKind, list[tuple[ResolvedCallSite, CallEdge]]]],
        list[UnresolvedCallSite],
    ]:
        workspace_order: list[str] = []
        workspace_map: dict[str, tuple[NavigationEntity, OutgoingCallTargetKind, list[tuple[ResolvedCallSite, CallEdge]]]] = {}
        external_order: list[tuple[str, str, str, str | None]] = []
        external_map: dict[
            tuple[str, str, str, str | None],
            tuple[ExternalNavigationTarget, OutgoingCallTargetKind, list[tuple[ResolvedCallSite, CallEdge]]],
        ] = {}
        unresolved: list[UnresolvedCallSite] = []

        for site in res.sites:
            if isinstance(site, UnresolvedCallSite):
                unresolved.append(site)
                continue
            for edge in site.edges:
                if isinstance(edge.target, NavigationEntity):
                    key = edge.target.id
                    if key not in workspace_map:
                        workspace_order.append(key)
                        workspace_map[key] = (edge.target, edge.target_kind, [])
                    workspace_map[key][2].append((site, edge))
                else:
                    ext_key = cls._external_target_group_key(edge.target)
                    if ext_key not in external_map:
                        external_order.append(ext_key)
                        external_map[ext_key] = (edge.target, edge.target_kind, [])
                    external_map[ext_key][2].append((site, edge))

        return (
            [workspace_map[k] for k in workspace_order],
            [external_map[k] for k in external_order],
            unresolved,
        )

    def _serialize_site_entry(
        self,
        site: ResolvedCallSite,
        edge: CallEdge,
        *,
        include_expressions: bool,
        include_full_ranges: bool,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {}
        if include_full_ranges:
            entry["range"] = self._serialize_range(site.range)
        else:
            entry["line"] = site.range.start.line
        if include_expressions:
            entry["expression"] = site.expression
        entry["edge_kind"] = edge.edge_kind
        entry["is_virtual_dispatch"] = edge.is_virtual_dispatch
        return entry

    def _serialize_workspace_group(
        self,
        entity: NavigationEntity,
        target_kind: OutgoingCallTargetKind,
        entries: list[tuple[ResolvedCallSite, CallEdge]],
        *,
        include_expressions: bool,
        include_full_ranges: bool,
    ) -> dict[str, Any]:
        return {
            "entity_id": entity.id,
            "relative_path": entity.relative_path,
            "name": entity.name,
            "qualified_name": entity.qualified_name or entity.name_path,
            "kind": target_kind,
            "line": entity.selection_range.start.line,
            "body_lines": [entity.range.start.line, entity.range.end.line],
            "sites": [
                self._serialize_site_entry(
                    site,
                    edge,
                    include_expressions=include_expressions,
                    include_full_ranges=include_full_ranges,
                )
                for site, edge in entries
            ],
        }

    def _serialize_external_group(
        self,
        target: ExternalNavigationTarget,
        target_kind: OutgoingCallTargetKind,
        entries: list[tuple[ResolvedCallSite, CallEdge]],
        *,
        include_expressions: bool,
        include_full_ranges: bool,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "origin": target.origin,
            "qualified_name": target.qualified_name,
            "kind": target_kind,
            "sites": [
                self._serialize_site_entry(
                    site,
                    edge,
                    include_expressions=include_expressions,
                    include_full_ranges=include_full_ranges,
                )
                for site, edge in entries
            ],
        }
        if isinstance(target, FileExternalTarget):
            entry["uri"] = target.uri
        return entry

    def _build_payload(
        self,
        obj: LspOutgoingCalls,
        *,
        include_expressions: bool,
        include_full_ranges: bool,
        include_external: bool,
    ) -> dict[str, Any]:
        res = obj.result
        workspace_groups, external_groups, unresolved_sites = self._group_sites(res)
        payload: dict[str, Any] = {
            "status": res.status,
        }
        if res.reason:
            payload["reason"] = res.reason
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
                entity,
                target_kind,
                entries,
                include_expressions=include_expressions,
                include_full_ranges=include_full_ranges,
            )
            for entity, target_kind, entries in workspace_groups
        ]
        payload["external_callees_count"] = len(external_groups)
        if include_external:
            payload["external_callees"] = [
                self._serialize_external_group(
                    target,
                    target_kind,
                    entries,
                    include_expressions=include_expressions,
                    include_full_ranges=include_full_ranges,
                )
                for target, target_kind, entries in external_groups
            ]
        if unresolved_sites:
            unresolved_list: list[dict[str, Any]] = []
            for u in unresolved_sites:
                u_dict: dict[str, Any] = {
                    "line": u.range.start.line,
                    "issue": u.issue,
                    "reason": u.reason,
                }
                if include_full_ranges:
                    u_dict["range"] = self._serialize_range(u.range)
                if include_expressions:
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

    def render(self, obj: LspOutgoingCalls) -> str:
        res = obj.result
        workspace_groups, external_groups, unresolved_sites = self._group_sites(res)
        warning = obj.completeness_warning
        warning_prefix = f"{warning}\n" if warning else ""

        full_json = self._to_json(
            self._build_payload(
                obj,
                include_expressions=True,
                include_full_ranges=True,
                include_external=obj.include_external,
            )
        )
        result = f"{warning_prefix}{full_json}"

        def make_compact_without_ranges_and_expressions() -> str:
            compact_json = self._to_json(
                self._build_payload(
                    obj,
                    include_expressions=False,
                    include_full_ranges=False,
                    include_external=obj.include_external,
                )
            )
            return f"{warning_prefix}Compact outgoing calls:\n{compact_json}"

        def make_workspace_summary() -> str:
            summary: dict[str, Any] = {
                "status": res.status,
                "caller": (res.caller.qualified_name or res.caller.name_path) if res.caller is not None else None,
                "workspace_callees": [
                    {
                        "entity_id": entity.id,
                        "qualified_name": entity.qualified_name or entity.name_path,
                        "relative_path": entity.relative_path,
                        "call_sites": len(entries),
                    }
                    for entity, _target_kind, entries in workspace_groups
                ],
                "external_callees_count": len(external_groups),
                "unresolved_sites_count": len(unresolved_sites),
            }
            if unresolved_sites:
                summary["unresolved_sites"] = [{"line": u.range.start.line, "issue": u.issue, "reason": u.reason} for u in unresolved_sites]
            if res.dropped_locations:
                summary["dropped_locations_count"] = len(res.dropped_locations)
            if res.reason:
                summary["reason"] = res.reason
            return f"{warning_prefix}Outgoing calls summary:\n{self._to_json(summary)}"

        def make_minimal_summary() -> str:
            caller_part = f" for {res.caller.qualified_name or res.caller.name_path}" if res.caller is not None else ""
            unresolved_part = ""
            if unresolved_sites:
                issues = ", ".join(f"L{u.range.start.line}:{u.issue}" for u in unresolved_sites)
                unresolved_part = f" unresolved=[{issues}]"
            dropped_part = f", dropped_locations={len(res.dropped_locations)}" if res.dropped_locations else ""
            return (
                f"{warning_prefix}Outgoing calls{caller_part} (status={res.status}): "
                f"workspace_callees={len(workspace_groups)}, "
                f"external_callees={len(external_groups)}, "
                f"unresolved_sites={len(unresolved_sites)}{dropped_part}.{unresolved_part}"
            )

        rendered = self._limit_length(
            result,
            shortened_result_factories=[
                make_compact_without_ranges_and_expressions,
                make_workspace_summary,
                make_minimal_summary,
            ],
        )
        # Always preserve redacted completeness warning, status, counts, and unresolved site issues even under tiny budgets
        if f'"status": "{res.status}"' not in rendered and f"(status={res.status})" not in rendered:
            return f"{make_minimal_summary()}\n{rendered}"
        if warning and warning not in rendered:
            return f"{warning}\n{rendered}"
        return rendered


def _is_not_low_level(symbol: LanguageServerSymbol) -> bool:
    return not symbol.is_low_level()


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

    def _retrieve_content_around_reference(self, reference: ReferenceInLanguageServerSymbol) -> str:
        relative_path = reference.symbol.location.relative_path
        assert relative_path is not None, f"Referencing symbol {reference.symbol.name} has no relative path, this is likely a bug."
        snapshot = reference.source_snapshot or reference.symbol.source_snapshot
        if isinstance(snapshot, SymbolSourceSnapshot):
            lang_server = self._get_project().get_language_server_manager_or_raise().get_language_server(relative_path)
            open_buf = lang_server.find_open_buffer_for_path(snapshot.absolute_path)
            verified_view = SymbolSourceVerifier.read_verified_source(snapshot, open_buffer=open_buf)
            start_lineno, window_lines = verified_view.extract_line_window(
                reference.line,
                context_lines_before=1,
                context_lines_after=1,
            )
            text_lines: list[TextLine] = []
            for offset, line_content in enumerate(window_lines):
                lineno = start_lineno + offset
                if lineno < reference.line:
                    match_type = LineType.BEFORE_MATCH
                elif lineno == reference.line:
                    match_type = LineType.MATCH
                else:
                    match_type = LineType.AFTER_MATCH
                text_lines.append(TextLine(line_number=lineno, line_content=line_content, match_type=match_type))
            return MatchedConsecutiveLines(lines=text_lines, source_file_path=relative_path).to_display_string()

        content = self._get_project().retrieve_content_around_line(
            relative_file_path=relative_path, line=reference.line, context_lines_before=1, context_lines_after=1
        )
        return content.to_display_string()

    @staticmethod
    def _parse_kinds(kinds: Sequence[int]) -> Sequence[SymbolKind] | None:
        return [SymbolKind(k) for k in kinds] if kinds else None

    def _create_diagnostics(self, grouped: GroupedDiagnostics, max_answer_chars: int) -> LspDiagnostics:
        return LspDiagnostics(grouped, LspDiagnosticsRenderer(self._agent, max_answer_chars))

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
        effective_status = query_result.status
        if effective_status == "complete" and (query_result.failed_files or query_result.skipped_files or query_result.dropped_locations):
            effective_status = "partial"
        if effective_status == "complete":
            return None

        details: list[str] = [f"scope: {query_result.scope_kind}"]
        if query_result.failed_files:
            details.append(f"failed_files={len(query_result.failed_files)}")
        if query_result.skipped_files:
            details.append(f"skipped_files={len(query_result.skipped_files)}")
        if query_result.dropped_locations:
            details.append(f"dropped_locations={len(query_result.dropped_locations)}")

        detail_str = f" ({', '.join(details)})"
        reason_str = ""
        if query_result.reason:
            compact_reason = " ".join(query_result.reason.split())
            if len(compact_reason) > 240:
                compact_reason = f"{compact_reason[:237]}..."
            reason_str = f": {compact_reason}"
        return f"WARNING: Symbol results are {effective_status}{detail_str}{reason_str}"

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
        self._get_project().validate_relative_path(relative_path)
        self._get_project().ls_sync_file_system_changes()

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
        relative_path: str = "",
        include_body: bool = False,
        include_info: bool = False,
        include_kinds: Sequence[int] = (),
        exclude_kinds: Sequence[int] = (),
        substring_matching: bool = False,
        max_matches: int = -1,
        max_answer_chars: int = -1,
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
        if relative_path:
            self._get_project().validate_relative_path(relative_path)

        # Synchronize external filesystem edits once before workspace/file symbol lookup.
        self._get_project().ls_sync_file_system_changes()

        if include_body:
            depth = 0  # ignore user-specified depth if include_body is True
        assert max_matches != 0, "max_matches must be > 0 or equal to -1."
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
    def _format_reference_completeness_warning(ref_result: ReferencingLanguageServerSymbolsResult) -> str | None:
        if ref_result.status == "complete":
            return None

        details: list[str] = [f"scope: {ref_result.symbol_scope}"]
        if ref_result.failed_files:
            details.append(f"failed_files={len(ref_result.failed_files)}")
        if ref_result.skipped_files:
            details.append(f"skipped_files={len(ref_result.skipped_files)}")
        if ref_result.unresolved_candidates:
            details.append(f"unresolved_candidates={len(ref_result.unresolved_candidates)}")
        if ref_result.dropped_locations:
            details.append(f"dropped_locations={len(ref_result.dropped_locations)}")

        detail_str = f" ({', '.join(details)})"
        reason_str = ""
        if ref_result.reason:
            compact_reason = " ".join(ref_result.reason.split())
            if len(compact_reason) > 240:
                compact_reason = f"{compact_reason[:237]}..."
            reason_str = f": {compact_reason}"
        return f"WARNING: Reference results are {ref_result.status}{detail_str}{reason_str}"

    @facade_method(uses_project_server=True, corresponding_tool=FindReferencingSymbolsTool)
    def find_referencing_symbols(
        self,
        name_path: str,
        relative_path: str,
        include_kinds: Sequence[int] = (),
        exclude_kinds: Sequence[int] = (),
        max_answer_chars: int = -1,
    ) -> LspReferenceCollection:
        """
        Finds references to the symbol at the given `name_path`.

        The result contains metadata about the confirmed referencing symbols, a short code snippet around each
        reference, and typed completeness metadata on `.result` (status, symbol_scope, unresolved_candidates,
        failed_files, skipped_files, dropped_locations). When results are incomplete, rendered output also
        includes a bounded evidence section with repository-relative paths and 0-based line/character ranges.
        Note: `include_kinds` and `exclude_kinds` filter only confirmed `references`, never `unresolved_candidates`
        or completeness status.

        :param name_path: name path of the symbol
        :param relative_path: the relative path to the file containing the symbol for which to find references.
        :param include_kinds: (optional) limits confirmed results to the given LSP symbol kinds (integers, i.e. values of `SymbolKind`)
        :param exclude_kinds: optional list of LSP symbol kinds (integers, i.e. values of `SymbolKind`) to exclude from confirmed results.
        :return: the references to the symbol together with completeness metadata
        """
        self._get_project().validate_relative_path(relative_path)

        # Synchronize external filesystem edits before querying cross-file references.
        self._get_project().ls_sync_file_system_changes()

        symbol_retriever = self._create_symbol_retriever()
        ref_result = symbol_retriever.find_referencing_symbols_with_status(
            name_path,
            relative_file_path=relative_path,
            include_body=False,  # it is probably never a good idea to include the body of the referencing symbols
            include_kinds=self._parse_kinds(include_kinds),
            exclude_kinds=self._parse_kinds(exclude_kinds),
        )
        # Defense-in-depth: never treat non-empty unresolved/file/drop evidence as complete
        if ref_result.status == "complete" and (
            ref_result.unresolved_candidates or ref_result.failed_files or ref_result.skipped_files or ref_result.dropped_locations
        ):
            ref_result = replace(
                ref_result,
                status="partial",
                reason=ref_result.reason or "Reference results include incomplete analysis evidence.",
            )
        references = ref_result.references
        contents_around_references = [self._retrieve_content_around_reference(ref) for ref in references]
        renderer = LspReferenceCollectionRenderer(self._agent, max_answer_chars, self.references_grouper_)
        completeness_warning = self._format_reference_completeness_warning(ref_result)
        return LspReferenceCollection(
            references,
            contents_around_references,
            renderer,
            completeness_warning=completeness_warning,
            result=ref_result,
        )

    @staticmethod
    def _format_implementation_completeness_warning(impl_result: ImplementingLanguageServerSymbolsResult) -> str | None:
        if impl_result.status == "complete":
            return None

        details: list[str] = []
        if impl_result.failed_files:
            details.append(f"failed_files={len(impl_result.failed_files)}")
        if impl_result.skipped_files:
            details.append(f"skipped_files={len(impl_result.skipped_files)}")
        if impl_result.unresolved_superclasses:
            details.append(f"unresolved_superclasses={len(impl_result.unresolved_superclasses)}")
        if impl_result.cycles:
            details.append(f"cycles={len(impl_result.cycles)}")
        if impl_result.dropped_locations:
            details.append(f"dropped_locations={len(impl_result.dropped_locations)}")
        if impl_result.dropped_symbol_locations:
            details.append(f"dropped_symbols={len(impl_result.dropped_symbol_locations)}")

        detail_str = f" ({', '.join(details)})" if details else ""
        reason_str = f": {impl_result.reason}" if impl_result.reason else ""
        return f"WARNING: Implementation results are {impl_result.status}{detail_str}{reason_str}"

    @facade_method(uses_project_server=True, corresponding_tool=FindImplementationsTool)
    def find_implementations(
        self,
        name_path: str,
        relative_path: str,
        include_info: bool = False,
        include_kinds: Sequence[int] = (),
        exclude_kinds: Sequence[int] = (),
        max_answer_chars: int = -1,
    ) -> LspSymbolCollection:
        """
        Finds implementations of the symbol at the given `name_path`.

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
        symbols = impl_result.symbols
        output_params = SymbolOutputParams(kind=True, relative_path=True, body_location=True, include_info=include_info)
        renderer = LspSymbolCollectionRenderer(self._agent, max_answer_chars, output_params)
        completeness_warning = self._format_implementation_completeness_warning(impl_result)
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
            cand_suffix = ""
            if result.candidates:
                cand_labels = ", ".join(c.label for c in result.candidates[:5])
                cand_suffix = f" Candidates: {cand_labels}."
            return f"Cannot uniquely resolve declaration at {loc} (ambiguous): {reason}{cand_suffix}"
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
        if not containing_symbol_name_path:
            snapshot, verified_view = nav.capture_source_view(relative_path)
            coords = find_text_coordinates(verified_view.analysis_text, regex, require_unique=True)
            assert coords is not None
            line_text = verified_view.analysis_lines[coords.line]
            lsp_col = TextUtils.codepoint_col_to_utf16_col(line_text, coords.col)
            return BoundPositionTarget(
                source=snapshot,
                position=NavigationPosition(line=coords.line, character=lsp_col),
            )

        # retain and verify the containing symbol's original snapshot before applying its bounds
        symbol = symbol_retriever.find_unique(name_path_pattern=containing_symbol_name_path, within_relative_path=relative_path)
        body_line_numbers = symbol.get_body_line_numbers_or_raise()
        snapshot = symbol.source_snapshot
        if isinstance(snapshot, SymbolSourceSnapshot):
            lang_server = symbol_retriever.get_language_server(relative_path)
            open_buf = lang_server.find_open_buffer_for_path(snapshot.absolute_path)
            verified_view = SymbolSourceVerifier.read_verified_source(snapshot, open_buf)
        else:
            snapshot, verified_view = nav.capture_source_view(relative_path)

        start_line, end_line = body_line_numbers
        analysis_lines = verified_view.analysis_lines
        if start_line < 0 or end_line >= len(analysis_lines) or start_line > end_line:
            raise StaleSymbolSourceError(
                f"Containing symbol bounds ({start_line}..{end_line}) are out of range for verified source '{relative_path}'."
            )
        scoped_text = "\n".join(analysis_lines[start_line : end_line + 1])
        coords = find_text_coordinates(scoped_text, regex, require_unique=True)
        assert coords is not None
        abs_line = start_line + coords.line
        line_text = analysis_lines[abs_line]
        lsp_col = TextUtils.codepoint_col_to_utf16_col(line_text, coords.col)
        return BoundPositionTarget(
            source=snapshot,
            position=NavigationPosition(line=abs_line, character=lsp_col),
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

    @staticmethod
    def _format_field_path_completeness_warning(result: FieldPathUsagesResult) -> str | None:
        if (
            result.status == "complete"
            and result.producers.status == "complete"
            and result.readers.status == "complete"
            and result.existence_checks.status == "complete"
        ):
            return None

        details: list[str] = [
            f"producers={result.producers.status}[{len(result.producers.items)}]",
            f"readers={result.readers.status}[{len(result.readers.items)}]",
            f"existence_checks={result.existence_checks.status}[{len(result.existence_checks.items)}]",
        ]
        if result.unresolved_candidates:
            details.append(f"unresolved_candidates={len(result.unresolved_candidates)}")
        if result.failed_files:
            details.append(f"failed_files={len(result.failed_files)}")
        if result.skipped_files:
            details.append(f"skipped_files={len(result.skipped_files)}")
        if result.dropped_locations:
            details.append(f"dropped_locations={len(result.dropped_locations)}")

        reason_str = ""
        if result.reason:
            compact_reason = " ".join(result.reason.split())
            if len(compact_reason) > 240:
                compact_reason = f"{compact_reason[:237]}..."
            reason_str = f": {compact_reason}"
        return f"WARNING: Field-path results are {result.status} ({', '.join(details)}){reason_str}"

    @facade_method(uses_project_server=True, corresponding_tool=FindFieldPathUsagesTool)
    def find_field_path_usages(
        self,
        relative_path: str,
        regex: str,
        containing_symbol_name_path: str | None = None,
        include_snippets: bool = False,
        max_answer_chars: int = -1,
    ) -> LspFieldPathUsages:
        r"""
        Finds cross-file struct field-path producers, readers, and existence checks for the field access matched by `regex`.

        :param relative_path: the relative path to the source file containing the struct field access to trace.
        :param regex: a regular expression with one capturing group matching the target field segment (or literal key).
            Uses Python syntax with MULTILINE and DOTALL flags enabled.
        :param containing_symbol_name_path: optional name path of a containing symbol whose body shall be searched
            instead of the full file.
        :param include_snippets: whether to include a 1-line source snippet for each reported occurrence. Default False.
        :param max_answer_chars: max result length; -1 for default.
        :return: structured field-path usages grouped by category and file with completeness metadata
        """
        self._get_project().validate_relative_path(relative_path)
        self._get_project().ls_sync_file_system_changes()
        symbol_retriever = self._create_symbol_retriever()

        line, lsp_col = self._resolve_regex_to_lsp_position(
            symbol_retriever,
            relative_path,
            regex,
            containing_symbol_name_path=containing_symbol_name_path,
        )
        result = symbol_retriever.find_field_path_usages(
            relative_file_path=relative_path,
            line=line,
            column=lsp_col,
        )

        snippets_by_location: dict[tuple[str, int], str] = {}
        if include_snippets:
            project = self._get_project()
            seen_keys: set[tuple[str, int]] = set()
            for cat in (result.producers, result.readers, result.existence_checks):
                for occ in cat.items:
                    if occ.relative_path is None:
                        continue
                    occ_line = occ.range["start"]["line"]
                    key = (occ.relative_path, occ_line)
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    try:
                        content = project.retrieve_content_around_line(
                            relative_file_path=occ.relative_path,
                            line=occ_line,
                            context_lines_before=0,
                            context_lines_after=0,
                        )
                        snippets_by_location[key] = content.to_display_string().strip()
                    except Exception as exc:
                        log.debug("Failed to retrieve snippet for %s:%d: %s", occ.relative_path, occ_line, exc)

        renderer = LspFieldPathUsagesRenderer(self._agent, max_answer_chars)
        completeness_warning = self._format_field_path_completeness_warning(result)
        return LspFieldPathUsages(
            result,
            renderer,
            snippets_by_location=snippets_by_location,
            completeness_warning=completeness_warning,
        )

    @staticmethod
    def _format_struct_shape_completeness_warning(result: StructShapeResult) -> str | None:
        if result.status == "complete":
            return None
        details = [
            f"produced={result.produced_status}",
            f"consumed={result.consumed_status}",
            f"fields={result.field_count}",
        ]
        if result.truncated_by_depth:
            details.append("truncated_by_depth=true")
        if result.unresolved_candidates:
            details.append(f"unresolved_candidates={len(result.unresolved_candidates)}")
        if result.failed_files:
            details.append(f"failed_files={len(result.failed_files)}")
        if result.skipped_files:
            details.append(f"skipped_files={len(result.skipped_files)}")
        if result.dropped_locations:
            details.append(f"dropped_locations={len(result.dropped_locations)}")

        reason_str = ""
        if result.reason:
            compact_reason = " ".join(result.reason.split())
            if len(compact_reason) > 240:
                compact_reason = f"{compact_reason[:237]}..."
            reason_str = f": {compact_reason}"
        return f"WARNING: Struct-shape results are {result.status} ({', '.join(details)}){reason_str}"

    @facade_method(uses_project_server=True, corresponding_tool=GetStructShapeTool)
    def get_struct_shape(
        self,
        relative_path: str,
        regex: str,
        containing_symbol_name_path: str | None = None,
        max_depth: int = 4,
        include_sites: bool = True,
        max_answer_chars: int = -1,
    ) -> LspStructShape:
        r"""
        Returns the cross-file produced and consumed struct field shape (nested field tree) for the
        struct variable or struct prefix expression matched by `regex`.

        :param relative_path: the relative path to the source file containing the struct reference.
        :param regex: a regular expression with one capturing group matching the target struct variable
            or prefix field segment. Uses Python syntax with MULTILINE and DOTALL flags enabled.
        :param containing_symbol_name_path: optional name path of a containing symbol whose body shall
            be searched instead of the full file.
        :param max_depth: maximum nested field depth to expand (1..8, default 4).
        :param include_sites: whether to include capped producer/reader/existence-check witness sites on
            each field node. Default True.
        :param max_answer_chars: max result length; -1 for default.
        :return: structured produced/consumed struct field tree with tri-state completeness metadata.
        """
        if type(max_depth) is not int or not (1 <= max_depth <= 8):
            raise ValueError(f"max_depth must be an integer between 1 and 8; got {max_depth!r}")
        project = self._get_project()
        raw_posix = relative_path.replace("\\", "/")
        if os.path.isabs(relative_path) or ".." in PurePosixPath(raw_posix).parts:
            raise ValueError(f"{relative_path=} must be a clean repository-relative path without '..' segments")
        project.validate_relative_path(relative_path, require_not_ignored=True)
        project_root = getattr(project, "project_root", None)
        if isinstance(project_root, str) and not project.is_trusted():
            abs_target = os.path.normpath(os.path.join(project_root, relative_path))
            if is_symlink_or_junction(project_root):
                raise ValueError(f"Project root {project_root!r} traverses a symlink/junction in an untrusted project")
            try:
                rel_clean = os.path.relpath(abs_target, project_root)
            except ValueError as exc:
                raise ValueError(f"{relative_path=} points outside the project root ({project_root})") from exc
            if rel_clean.startswith(".."):
                raise ValueError(f"{relative_path=} points outside the project root ({project_root})")
            cur = project_root
            if rel_clean != ".":
                for part in Path(rel_clean).parts:
                    if part in ("", "."):
                        continue
                    cur = os.path.join(cur, part)
                    if is_symlink_or_junction(cur):
                        raise ValueError(f"Path {relative_path!r} traverses a symlink/junction in an untrusted project")
            try:
                resolved_target = os.path.realpath(abs_target)
                resolved_root = os.path.realpath(project_root)
                if os.path.commonpath([os.path.normcase(resolved_root), os.path.normcase(resolved_target)]) != os.path.normcase(
                    resolved_root
                ):
                    raise ValueError(f"Path {relative_path!r} resolves outside the project root in an untrusted project")
            except OSError as exc:
                raise ValueError(f"Path {relative_path!r} cannot be resolved safely: {exc}") from exc
        project.ls_sync_file_system_changes()
        symbol_retriever = self._create_symbol_retriever()

        line, lsp_col = self._resolve_regex_to_lsp_position(
            symbol_retriever,
            relative_path,
            regex,
            containing_symbol_name_path=containing_symbol_name_path,
        )
        result = symbol_retriever.get_struct_shape(
            relative_file_path=relative_path,
            line=line,
            column=lsp_col,
            max_depth=max_depth,
        )
        renderer = LspStructShapeRenderer(self._agent, max_answer_chars)
        completeness_warning = self._format_struct_shape_completeness_warning(result)
        return LspStructShape(
            result,
            renderer,
            include_sites=include_sites,
            completeness_warning=completeness_warning,
        )

    @staticmethod
    def _format_outgoing_calls_completeness_warning(result: AuthoritativeOutgoingResult) -> str | None:
        if result.status == "complete":
            return None
        unresolved_count = sum(1 for s in result.sites if isinstance(s, UnresolvedCallSite))
        details: list[str] = []
        if unresolved_count:
            details.append(f"unresolved_sites={unresolved_count}")
        if result.dropped_locations:
            details.append(f"dropped_locations={len(result.dropped_locations)}")
        detail_str = f" ({', '.join(details)})" if details else ""
        reason_str = ""
        if result.reason:
            compact_reason = " ".join(result.reason.split())
            if len(compact_reason) > 240:
                compact_reason = f"{compact_reason[:237]}..."
            reason_str = f": {compact_reason}"
        return f"WARNING: Outgoing-calls results are {result.status}{detail_str}{reason_str}"

    @facade_method(uses_project_server=True, corresponding_tool=FindOutgoingCallsTool)
    def find_outgoing_calls(
        self,
        relative_path: str,
        caller_kind: Literal["name", "script"],
        name_path: str | None = None,
        include_external: bool = False,
        max_answer_chars: int = -1,
    ) -> LspOutgoingCalls:
        """
        Finds depth-1 outgoing calls made by an explicit named callable (``caller_kind="name"``)
        or script file (``caller_kind="script"``) in ``relative_path``.

        :param relative_path: the relative path to the file containing the caller.
        :param caller_kind: explicit caller kind, either ``"name"`` or ``"script"``.
        :param name_path: required non-blank name path when ``caller_kind="name"``; must be ``None``
            when ``caller_kind="script"``. The legacy ``"<file>"`` sentinel is rejected.
        :param include_external: whether to include external/toolbox/builtin callees in the output. Default False.
        :param max_answer_chars: max result length; -1 for default.
        :return: structured outgoing-calls results with completeness metadata.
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

        self._get_project().validate_relative_path(relative_path)
        self._get_project().ls_sync_file_system_changes()
        symbol_retriever = self._create_symbol_retriever()
        result = symbol_retriever.find_outgoing_calls(
            relative_file_path=relative_path,
            caller_kind=caller_kind,
            name_path=name_path,
        )
        renderer = LspOutgoingCallsRenderer(self._agent, max_answer_chars)
        completeness_warning = self._format_outgoing_calls_completeness_warning(result)
        return LspOutgoingCalls(
            result,
            renderer,
            include_external=include_external,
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

        :param relative_path: the relative path to the file to inspect.
        :param start_line: the first 0-based line to include. Defaults to 0.
        :param end_line: the last 0-based line to include. Defaults to -1, which means until the end of the file.
        :param min_severity: minimum LSP severity to include, where 1=Error, 2=Warning, 3=Information, 4=Hint.
            Diagnostics with lower-or-equal numeric severity are returned.
        :return: the grouped diagnostics for the requested file.
        """
        self._get_project().validate_relative_path(relative_path)
        self._get_project().ls_sync_file_system_changes()

        symbol_retriever = self._create_symbol_retriever()
        diagnostics = symbol_retriever.get_file_diagnostics(
            relative_file_path=relative_path, start_line=start_line, end_line=end_line, min_severity=min_severity
        )

        grouped_diagnostics = GroupedDiagnostics()
        for diagnostic in diagnostics:
            diag_start = diagnostic["range"]["start"]
            owner_symbol = symbol_retriever.find_diagnostic_owner_symbol(
                relative_file_path=relative_path, line=diag_start["line"], column=diag_start["character"]
            )
            name_path = owner_symbol.get_name_path() if owner_symbol is not None else self.FILE_LEVEL_DIAGNOSTIC_BUCKET
            grouped_diagnostics.add(relative_path, name_path, diagnostic)

        return self._create_diagnostics(grouped_diagnostics, max_answer_chars)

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
        diagnostics_by_symbol = symbol_retriever.get_symbol_diagnostics(
            name_path=name_path,
            reference_file=reference_file or None,
            check_symbol_references=check_symbol_references,
            min_severity=min_severity,
        )

        grouped_diagnostics = GroupedDiagnostics()
        for symbol, diagnostics in diagnostics_by_symbol.items():
            relative_path = symbol.relative_path
            if relative_path is None:
                continue
            for diagnostic in diagnostics:
                grouped_diagnostics.add(relative_path, symbol.get_name_path(), diagnostic)

        return self._create_diagnostics(grouped_diagnostics, max_answer_chars)

    # edit operations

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

        symbol_retriever = self._create_symbol_retriever()
        symbol = symbol_retriever.find_unique(name_path_pattern, substring_matching=False, within_relative_path=relative_path)
        symbol_rel_path = symbol.relative_path
        if symbol_rel_path is None or normalize_platform_path(symbol_rel_path) != normalize_platform_path(relative_path):
            raise ValueError(f"Resolved symbol '{name_path_pattern}' belongs to '{symbol_rel_path}', expected '{relative_path}'.")
        symbol_name_path = symbol.get_name_path()

        # check for references
        symbol_line = symbol.line
        symbol_col = symbol.column
        assert symbol_line is not None and symbol_col is not None, (
            f"Symbol {name_path_pattern} has no identifier position, this is likely a bug."
        )
        lang_server = symbol_retriever.get_language_server(symbol_rel_path)

        # Prefer server-backed safe-delete planning when implemented (e.g., MATLAB), never
        # falling back to text-only delete_symbol() when a server returns a SafeDeletePlanResult.
        safe_delete_plan = lang_server.request_safe_delete_plan(symbol_rel_path, symbol_line, symbol_col)
        if isinstance(safe_delete_plan, SafeDeletePlanResult):
            return self._create_ls_code_editor(symbol_retriever).apply_safe_delete_plan(
                lang_server=lang_server,
                symbol_name_path=symbol_name_path,
                plan_result=safe_delete_plan,
            )

        references_result = lang_server.request_references_with_status(symbol_rel_path, symbol_line, symbol_col)
        file_to_lines: dict[str, list[int]] = defaultdict(list)
        for ref_loc in references_result.locations or []:
            ref_relative_path = ref_loc.get("relativePath")
            if ref_relative_path is None:
                continue
            file_to_lines[ref_relative_path].append(ref_loc["range"]["start"]["line"])
        if file_to_lines:
            return f"Cannot delete, the symbol {symbol_name_path} is referenced in: {TextOutputUtils.to_json(file_to_lines)}"
        if references_result.status != "complete":
            reason_suffix = f": {references_result.reason}" if references_result.reason else ""
            return f"Cannot safely delete {symbol_name_path}: reference lookup was {references_result.status}{reason_suffix}"

        self._create_ls_code_editor(symbol_retriever).delete_symbol(symbol_name_path, relative_file_path=symbol_rel_path)
        return SUCCESS_RESULT

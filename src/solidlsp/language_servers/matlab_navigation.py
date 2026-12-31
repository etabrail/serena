"""MATLAB definitions, references, implementations and outgoing calls."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

from solidlsp.language_servers.matlab_definition_decoder import MatlabDefinitionResponseDecoder
from solidlsp.language_servers.matlab_implementations_decoder import MatlabImplementationsResponseDecoder
from solidlsp.language_servers.matlab_outgoing_decoder import MatlabOutgoingResponseDecoder
from solidlsp.language_servers.matlab_references_decoder import MatlabReferencesResponseDecoder
from solidlsp.language_servers.matlab_selectors import MatlabSelectorParser
from solidlsp.language_servers.matlab_targets import MatlabTargets
from solidlsp.navigation import (
    AuthoritativeDefinitionResult,
    AuthoritativeImplementationsResult,
    AuthoritativeNavigation,
    AuthoritativeOutgoingResult,
    AuthoritativeReferencesResult,
    BoundPositionTarget,
    BoundSymbolTarget,
    ImplementationCoverage,
    NamedNavigationSelector,
    OutgoingTarget,
)
from solidlsp.query_paths import QueryPaths
from solidlsp.symbol_source import SymbolSourceSnapshot, VerifiedSourceView

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer


class MatlabAuthoritativeNavigation(AuthoritativeNavigation):
    """Submit source-bound requests and delegate each response to its decoder."""

    METHOD_DEFINITION: ClassVar[str] = MatlabDefinitionResponseDecoder.METHOD
    METHOD_REFERENCES: ClassVar[str] = MatlabReferencesResponseDecoder.METHOD
    METHOD_IMPLEMENTATIONS: ClassVar[str] = MatlabImplementationsResponseDecoder.METHOD
    METHOD_OUTGOING_CALLS: ClassVar[str] = MatlabOutgoingResponseDecoder.METHOD

    def __init__(self, language_server: MatlabLanguageServer) -> None:
        self._ls = language_server
        self._targets = MatlabTargets(language_server)
        self._references = MatlabReferencesResponseDecoder(language_server)

    def validate_source_path(self, relative_file_path: str, source: SymbolSourceSnapshot | None = None) -> None:
        self._targets.validate_source_path(relative_file_path, source)

    def capture_source_view(self, relative_file_path: str) -> tuple[SymbolSourceSnapshot, VerifiedSourceView]:
        self._ls._require_protocol_session()
        return self._targets.capture(self._targets.resolve(relative_file_path))

    def resolve_definition(
        self,
        target: BoundPositionTarget,
        *,
        include_body: bool = False,
    ) -> AuthoritativeDefinitionResult:
        self._ls._require_protocol_session()
        if not isinstance(target, BoundPositionTarget):
            raise TypeError(f"Expected BoundPositionTarget, got {type(target).__name__}.")

        payload = {"target": self._targets.encode_bound_target(target)}
        raw_response = self._ls.server.send_request(self.METHOD_DEFINITION, payload)
        return MatlabDefinitionResponseDecoder(self._ls).decode(raw_response, source=target.source, include_body=include_body)

    def parse_named_selector(self, name_path: str) -> NamedNavigationSelector:
        return MatlabSelectorParser.parse_action(name_path)

    def resolve_references(
        self,
        target: BoundSymbolTarget,
        *,
        include_declaration: bool = False,
        include_imports: bool = False,
        include_body: bool = False,
    ) -> AuthoritativeReferencesResult:
        session = self._ls._require_protocol_session()
        if not session.index_workspace:
            return AuthoritativeReferencesResult(target=None, coverage=self._ls.disabled_reference_coverage())
        if type(include_declaration) is not bool:
            raise TypeError(f"include_declaration must be bool, got {include_declaration!r}.")
        if type(include_imports) is not bool:
            raise TypeError(f"include_imports must be bool, got {include_imports!r}.")

        if not isinstance(target, BoundSymbolTarget):
            raise TypeError(f"Expected a source-bound symbol target, got {type(target).__name__}.")
        paths = QueryPaths.current(self._ls) if session.reference_deltas and not include_body else None
        options: dict[str, object] = {"includeDeclaration": include_declaration, "includeImports": include_imports}
        if paths is not None and self.METHOD_REFERENCES in self._ls.server.read_lease_methods:
            options["referenceCursor"] = paths.previous.cursor if paths.previous else 0
        raw_response = self._targets.request(self.METHOD_REFERENCES, target, **options)
        return self._references.decode(
            raw_response, submitted_target=target, include_body=include_body, reference_runs=session.reference_runs, paths=paths
        )

    def resolve_implementations(
        self,
        target: BoundSymbolTarget,
        *,
        include_body: bool = False,
    ) -> AuthoritativeImplementationsResult:
        session = self._ls._require_protocol_session()
        if not session.index_workspace:
            return AuthoritativeImplementationsResult(
                target=None,
                coverage=ImplementationCoverage(unsupported_reason=self._ls.get_unsupported_implementation_reason()),
            )

        if not isinstance(target, BoundSymbolTarget):
            raise TypeError(f"Expected a source-bound symbol target, got {type(target).__name__}.")
        raw_response = self._targets.request(self.METHOD_IMPLEMENTATIONS, target)
        return MatlabImplementationsResponseDecoder(self._ls).decode(raw_response, submitted_target=target, include_body=include_body)

    def resolve_outgoing_calls(self, target: OutgoingTarget) -> AuthoritativeOutgoingResult:
        self._ls._require_protocol_session()

        if not isinstance(target, OutgoingTarget):
            raise TypeError(f"Expected a source-bound name or script target, got {type(target).__name__}.")
        raw_response = self._targets.request(self.METHOD_OUTGOING_CALLS, target)
        return MatlabOutgoingResponseDecoder(self._ls).decode(raw_response, submitted_target=target)

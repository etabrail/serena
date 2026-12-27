"""MATLAB implementation of :class:`AuthoritativeTestImpact` for ``matlab/resolveTestImpact``."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, ClassVar

from solidlsp.language_servers.matlab_impact_admission import MatlabImpactAdmission
from solidlsp.language_servers.matlab_impact_request import MatlabImpactRequest
from solidlsp.language_servers.matlab_impact_response import MatlabImpactResponse
from solidlsp.language_servers.matlab_targets import MatlabTargets
from solidlsp.test_impact import (
    AuthoritativeTestImpact,
    AuthoritativeTestImpactResult,
    AuthoritativeTestImpactUnsupportedCode,
    TestImpactSeedSpec,
)

if TYPE_CHECKING:
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer


class MatlabAuthoritativeTestImpact(AuthoritativeTestImpact):
    """Submit one test-impact request and return project-visible evidence."""

    METHOD: ClassVar[str] = MatlabImpactRequest.METHOD
    MAX_ALLOWED_DEPTH: ClassVar[int] = 12
    MAX_ALLOWED_NODES: ClassVar[int] = 1024
    _UNSUPPORTED_REASONS: ClassVar[dict[AuthoritativeTestImpactUnsupportedCode, str]] = {
        "matlab_unavailable": "MATLAB is unavailable; find_impacted_tests requires an active MATLAB analysis session.",
        "indexing_disabled": "MATLAB workspace indexing (index_workspace) is disabled; find_impacted_tests is unavailable.",
    }

    def __init__(self, language_server: MatlabLanguageServer) -> None:
        self._ls = language_server
        self._targets = MatlabTargets(language_server)

    def resolve_test_impact(
        self,
        seeds: Sequence[TestImpactSeedSpec],
        *,
        max_depth: int,
        max_nodes: int,
    ) -> AuthoritativeTestImpactResult:
        if not seeds:
            raise ValueError("seeds must be non-empty.")
        if type(max_depth) is not int or max_depth < 0 or max_depth > self.MAX_ALLOWED_DEPTH:
            raise ValueError(f"max_depth must be an integer between 0 and {self.MAX_ALLOWED_DEPTH}, got {max_depth!r}.")
        if type(max_nodes) is not int or max_nodes < 1 or max_nodes > self.MAX_ALLOWED_NODES:
            raise ValueError(f"max_nodes must be an integer between 1 and {self.MAX_ALLOWED_NODES}, got {max_nodes!r}.")

        session = self._ls._require_protocol_session()
        if not session.index_workspace:
            return self._unsupported("indexing_disabled")

        # submit bound seeds and associate the response with their source revisions
        request = MatlabImpactRequest.bind(self._targets, seeds, max_depth=max_depth, max_nodes=max_nodes)
        raw = self._ls.server.send_request(self.METHOD, request.encode())
        response = MatlabImpactResponse.decode(raw, request)
        if isinstance(response, MatlabImpactResponse):
            return MatlabImpactAdmission(self._ls, response).result()
        return self._unsupported(response)

    @classmethod
    def _unsupported(cls, code: AuthoritativeTestImpactUnsupportedCode) -> AuthoritativeTestImpactResult:
        return AuthoritativeTestImpactResult(
            outcome="unsupported", unsupported_code=code, unsupported_reason=cls._UNSUPPORTED_REASONS[code]
        )

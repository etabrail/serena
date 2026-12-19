"""Read the server-owned MATLAB contract fixtures for the paired tests and release gate."""

# SPDX-License-Identifier: MIT

import json
from enum import Enum
from pathlib import Path
from typing import Any

from solidlsp.language_servers.matlab_language_server import MATLAB_ANALYSIS_PROTOCOL_VERSION


class MatlabContractFixture(Enum):
    """Shared test data for the exact protocol supported by Serena."""

    SOURCE_REVISION = "matlab-source-revision.json"
    NAVIGATION = "matlab-navigation.json"
    FIELD_ANALYSIS = "matlab-field-analysis.json"

    def load(self, server_repo: Path) -> dict[str, Any]:
        """Read this fixture and check its version before using the test data."""
        path = server_repo / "tests" / "fixtures" / self.value
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"Cannot read shared MATLAB fixture {path}: {exc}") from exc
        if not isinstance(data, dict):
            raise RuntimeError(f"Shared fixture at {path} must be a JSON object.")
        version = data.get("protocolVersion")
        if type(version) is not int or version != MATLAB_ANALYSIS_PROTOCOL_VERSION:
            raise RuntimeError(
                f"Shared fixture {path} has invalid protocolVersion {version!r}; expected integer {MATLAB_ANALYSIS_PROTOCOL_VERSION}."
            )
        return data

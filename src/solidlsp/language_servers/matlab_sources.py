"""Source revision records for MATLAB navigation and field analysis."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import os
import re
from typing import Any, cast
from urllib.parse import unquote, urlsplit

from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_utils import PathUtils
from solidlsp.symbol_source import DiskSourceEvidence, OpenSourceEvidence, SymbolSourceEvidence, SymbolSourceSnapshot


class MatlabSourceTable:
    """Decode open and closed source records before applying project admission rules."""

    _OPEN_KEYS = frozenset({"uri", "lifecycleState", "openVersion", "textUtf8Sha256"})
    _CLOSED_KEYS = frozenset({"uri", "lifecycleState", "rawByteSha256"})

    @staticmethod
    def file_key(uri: str) -> str:
        """Return a lexical file identity without opening or resolving the path."""
        return os.path.normcase(os.path.normpath(PathUtils.uri_to_path(uri)))

    @classmethod
    def _evidence(cls, item: dict[str, Any]) -> SymbolSourceEvidence:
        if item.get("lifecycleState") == "open" and item.keys() == cls._OPEN_KEYS:
            return OpenSourceEvidence(open_version=item["openVersion"], text_utf8_sha256=item["textUtf8Sha256"])
        if item.get("lifecycleState") == "closed" and item.keys() == cls._CLOSED_KEYS:
            return DiskSourceEvidence(raw_byte_sha256=item["rawByteSha256"])
        raise ValueError("expected exactly the fields for an open or closed source record")

    @classmethod
    def parse(cls, raw_sources: object, method: str, source: SymbolSourceSnapshot) -> dict[str, SymbolSourceEvidence]:
        """Check record shape, unique file identities and the submitted revision."""
        if not isinstance(raw_sources, list):
            raise SolidLSPException(f"Invalid {method} response: 'sources' must be a list.")

        requested_key = cls.file_key(source.uri)
        parsed: dict[str, SymbolSourceEvidence] = {}
        seen: set[str] = set()
        for idx, raw in enumerate(raw_sources):
            try:
                if not isinstance(raw, dict):
                    raise ValueError("expected a source record")
                item = cast(dict[str, Any], raw)
                uri = item.get("uri")
                if not isinstance(uri, str) or not uri.lower().startswith("file://"):
                    raise ValueError("expected a file:// URI")
                if re.search(r"[\x00-\x1f\x7f]|%(?![0-9a-fA-F]{2})", uri):
                    raise ValueError("invalid character or percent escape in file URI")
                parsed_uri = urlsplit(uri)
                decoded = unquote(uri, errors="strict")
                if not parsed_uri.path.startswith("/") or parsed_uri.path == "/" or "?" in uri or "#" in uri:
                    raise ValueError("expected an absolute file URI without a query or fragment")
                if "\\" in decoded or "\x00" in decoded or ".." in decoded.split("/"):
                    raise ValueError("invalid file URI path")
                key = cls.file_key(uri)
                if key in seen:
                    raise ValueError(f"duplicate source record for URI {uri!r}")
                seen.add(key)
                evidence = cls._evidence(item)
                if key == requested_key and evidence != source.evidence:
                    raise ValueError("source evidence does not match the submitted revision")
                parsed[uri] = evidence
            except (ValueError, OSError) as exc:
                raise SolidLSPException(f"Invalid {method} response: sources[{idx}]: {exc}") from exc
        return parsed

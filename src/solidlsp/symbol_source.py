"""
Immutable analyzed-source evidence, admitted source snapshots, and shared verification
for authoritative language-server symbol views.
"""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import codecs
import dataclasses
import hashlib
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from solidlsp.ls_exceptions import InvalidTextLocationError, StaleSymbolSourceError
from solidlsp.ls_utils import TextUtils

if TYPE_CHECKING:
    from solidlsp.ls import LSPFileBuffer, LSPFileBufferState

_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")
LSP_INT32_MIN = -(2**31)
LSP_INT32_MAX = 2**31 - 1


def _validate_sha256_hex(value: str, field_name: str) -> None:
    if not isinstance(value, str) or not _SHA256_HEX_RE.fullmatch(value):
        raise ValueError(f"{field_name} must be a 64-character lowercase hexadecimal SHA-256 digest.")


def _validate_lsp_int32(value: int, field_name: str) -> None:
    if type(value) is not int or not (LSP_INT32_MIN <= value <= LSP_INT32_MAX):
        raise ValueError(f"{field_name} must be a signed 32-bit integer, got {value!r}.")


@dataclasses.dataclass(frozen=True, kw_only=True)
class OpenSourceEvidence:
    """
    Immutable evidence describing an analyzed open LSP text document.
    """

    open_version: int
    text_utf8_sha256: str

    def __post_init__(self) -> None:
        _validate_lsp_int32(self.open_version, "open_version")
        _validate_sha256_hex(self.text_utf8_sha256, "text_utf8_sha256")


@dataclasses.dataclass(frozen=True, kw_only=True)
class DiskSourceEvidence:
    """
    Immutable evidence describing an analyzed closed on-disk source file.
    """

    raw_byte_sha256: str

    def __post_init__(self) -> None:
        _validate_sha256_hex(self.raw_byte_sha256, "raw_byte_sha256")


SymbolSourceEvidence = OpenSourceEvidence | DiskSourceEvidence


@dataclasses.dataclass(frozen=True, kw_only=True)
class SymbolSourceSnapshot:
    """
    Immutable admitted source snapshot attached to an authoritative symbol.

    Contains pure serializable data only (no live buffers, locks, callbacks, or server references).
    """

    uri: str
    absolute_path: str
    relative_path: str
    evidence: SymbolSourceEvidence

    def __post_init__(self) -> None:
        if not isinstance(self.uri, str) or not self.uri:
            raise ValueError("uri must be a non-empty string.")
        if not isinstance(self.absolute_path, str) or not self.absolute_path:
            raise ValueError("absolute_path must be a non-empty string.")
        if not isinstance(self.relative_path, str) or not self.relative_path:
            raise ValueError("relative_path must be a non-empty string.")
        if not isinstance(self.evidence, OpenSourceEvidence | DiskSourceEvidence):
            raise TypeError(f"evidence must be OpenSourceEvidence or DiskSourceEvidence, got {type(self.evidence).__name__}.")


@dataclasses.dataclass(frozen=True, kw_only=True)
class VerifiedSourceView:
    """
    Immutable verified view of an analyzed source and, for edits, its matched live buffer.

    Maps MATLAB analysis coordinates (UTF-16 columns over leading-BOM-stripped, LF-normalized text)
    into Python code-point coordinates for body extraction and buffer edits.
    """

    analysis_text: str
    leading_bom_offset: int = 0
    buffer_text: str | None = None
    _analysis_lines: tuple[str, ...] = dataclasses.field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.leading_bom_offset not in (0, 1):
            raise ValueError(f"leading_bom_offset must be 0 or 1, got {self.leading_bom_offset!r}.")
        object.__setattr__(self, "_analysis_lines", tuple(self.analysis_text.split("\n")))

    @property
    def analysis_lines(self) -> tuple[str, ...]:
        """
        :return: immutable lines of the normalized analysis text
        """
        return self._analysis_lines

    def resolve_analysis_range(
        self,
        start_line: int,
        start_utf16_col: int,
        end_line: int,
        end_utf16_col: int,
    ) -> tuple[int, int, int, int]:
        """
        Converts an analysis-space UTF-16 range into code-point coordinates over :attr:`analysis_lines`.

        :param start_line: 0-based start line
        :param start_utf16_col: 0-based start UTF-16 column
        :param end_line: 0-based end line
        :param end_utf16_col: 0-based end UTF-16 column
        :return: tuple ``(start_line, start_cp_col, end_line, end_cp_col)``
        """
        num_lines = len(self._analysis_lines)
        if start_line < 0 or start_line >= num_lines:
            raise StaleSymbolSourceError(f"Symbol start line {start_line} is out of bounds for file with {num_lines} lines.")

        try:
            start_col = TextUtils.utf16_col_to_codepoint_col(self._analysis_lines[start_line], start_utf16_col)
        except InvalidTextLocationError as exc:
            raise StaleSymbolSourceError(f"Invalid symbol start column ({start_line}, {start_utf16_col}): {exc}") from exc

        if end_line == num_lines and end_utf16_col == 0:
            end_col = 0
        elif 0 <= end_line < num_lines:
            try:
                end_col = TextUtils.utf16_col_to_codepoint_col(self._analysis_lines[end_line], end_utf16_col)
            except InvalidTextLocationError as exc:
                raise StaleSymbolSourceError(f"Invalid symbol end column ({end_line}, {end_utf16_col}): {exc}") from exc
        else:
            raise StaleSymbolSourceError(
                f"Symbol end position ({end_line}, {end_utf16_col}) is out of bounds for file with {num_lines} lines."
            )

        return start_line, start_col, end_line, end_col

    def map_analysis_position_to_buffer(
        self,
        line: int,
        utf16_col: int,
        *,
        allow_past_eof: bool = False,
    ) -> tuple[int, int]:
        """
        Maps an analysis-space UTF-16 ``(line, character)`` position into Python code-point
        ``(line, col)`` coordinates on the verified editable buffer.

        :param line: 0-based line in the analysis view
        :param utf16_col: 0-based UTF-16 code-unit column in the analysis view
        :param allow_past_eof: whether to permit the one-past-EOF position ``(len(lines), 0)``
        :return: buffer code-point position ``(line, col)``
        """
        if self.buffer_text is None:
            raise StaleSymbolSourceError("Verified source view is not bound to an editable buffer.")

        num_lines = len(self._analysis_lines)
        if line < 0 or utf16_col < 0:
            raise StaleSymbolSourceError(f"Negative symbol position ({line}, {utf16_col}) cannot be mapped.")

        if line == num_lines:
            if allow_past_eof and utf16_col == 0:
                return line, 0
            raise StaleSymbolSourceError(f"Symbol position ({line}, {utf16_col}) is out of bounds for file with {num_lines} lines.")

        if line > num_lines:
            raise StaleSymbolSourceError(f"Symbol position ({line}, {utf16_col}) is out of bounds for file with {num_lines} lines.")

        try:
            cp_col = TextUtils.utf16_col_to_codepoint_col(self._analysis_lines[line], utf16_col)
        except InvalidTextLocationError as exc:
            raise StaleSymbolSourceError(f"Invalid symbol UTF-16 column ({line}, {utf16_col}): {exc}") from exc

        if line == 0:
            cp_col += self.leading_bom_offset

        return line, cp_col

    def analysis_line(self, line: int) -> str:
        """Return one normalized line after checking its zero-based index."""
        if line < 0 or line >= len(self._analysis_lines):
            raise StaleSymbolSourceError(f"Line {line} is out of bounds for verified source with {len(self._analysis_lines)} lines.")
        return self._analysis_lines[line]

    def extract_line_window(
        self,
        line: int,
        *,
        context_lines_before: int = 1,
        context_lines_after: int = 1,
    ) -> tuple[int, list[str]]:
        """
        Extracts a bounded window of lines around ``line`` from the verified analysis view.

        :param line: 0-based target line index
        :param context_lines_before: number of preceding lines to include
        :param context_lines_after: number of following lines to include
        :return: tuple ``(window_start_line, lines)``
        """
        self.analysis_line(line)
        num_lines = len(self._analysis_lines)
        start = max(0, line - max(0, context_lines_before))
        end = min(num_lines, line + max(0, context_lines_after) + 1)
        return start, list(self._analysis_lines[start:end])


class SymbolSourceVerifier:
    """
    Verifies admitted :class:`SymbolSourceSnapshot` values against live disk and buffer state.

    Provides two explicit operations — verified source reading for body extraction and verified
    edit-buffer checking — backed by shared private evidence verification logic.
    """

    _UTF8_SIG_CODEC_NAME: ClassVar[str] = "utf-8-sig"

    @classmethod
    def capture_current_source(
        cls,
        *,
        uri: str,
        abs_path: str,
        relative_path: str,
        open_buffer: LSPFileBuffer | None,
    ) -> tuple[SymbolSourceSnapshot, VerifiedSourceView]:
        """
        Captures exact source evidence and a matching verified analysis view in a single read
        without opening a closed file.

        :param uri: canonical ``file://`` URI of the source file
        :param abs_path: normalized absolute filesystem path
        :param relative_path: repository-relative path
        :param open_buffer: local buffer, if available. Only a document open in the server supplies open evidence.
        :return: tuple ``(snapshot, verified_view)`` guaranteed to describe the same source revision
        """
        if open_buffer is not None and open_buffer.is_open_in_ls:
            # capture version and buffer text together without triggering a disk refresh
            state_before = open_buffer.capture_state()
            buffer_text = state_before.contents if state_before.contents is not None else open_buffer.contents
            try:
                encoded_text = buffer_text.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise StaleSymbolSourceError(f"Open buffer contents for '{relative_path}' cannot be encoded as UTF-8: {exc}") from exc

            text_sha = hashlib.sha256(encoded_text).hexdigest()
            state_after = open_buffer.capture_state()
            if (
                not open_buffer.is_open_in_ls
                or state_after.version != state_before.version
                or (state_after.contents is not None and state_after.contents != buffer_text)
            ):
                raise StaleSymbolSourceError(f"Open buffer for '{relative_path}' changed concurrently during source capture.")

            evidence: SymbolSourceEvidence = OpenSourceEvidence(open_version=state_before.version, text_utf8_sha256=text_sha)
            leading_bom_offset = 1 if buffer_text.startswith("\ufeff") else 0
            analysis_text = cls._normalize_matlab_source_text(buffer_text)
            snapshot = SymbolSourceSnapshot(
                uri=uri,
                absolute_path=abs_path,
                relative_path=relative_path,
                evidence=evidence,
            )
            return snapshot, VerifiedSourceView(
                analysis_text=analysis_text,
                leading_bom_offset=leading_bom_offset,
                buffer_text=buffer_text,
            )

        # read exact raw disk bytes once, hash them, then decode strictly as UTF-8
        try:
            with open(Path(abs_path), "rb") as f:
                raw_bytes = f.read()
        except OSError as exc:
            raise StaleSymbolSourceError(f"Failed to read source file '{relative_path}': {exc}") from exc

        raw_sha = hashlib.sha256(raw_bytes).hexdigest()
        try:
            disk_text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise StaleSymbolSourceError(f"Closed source file '{relative_path}' contains invalid UTF-8 bytes: {exc}") from exc

        analysis_text = cls._normalize_matlab_source_text(disk_text)
        snapshot = SymbolSourceSnapshot(
            uri=uri,
            absolute_path=abs_path,
            relative_path=relative_path,
            evidence=DiskSourceEvidence(raw_byte_sha256=raw_sha),
        )
        return snapshot, VerifiedSourceView(analysis_text=analysis_text)

    @classmethod
    def read_verified_source(
        cls,
        snapshot: SymbolSourceSnapshot,
        open_buffer: LSPFileBuffer | None,
    ) -> VerifiedSourceView:
        """
        Verifies current disk or open-buffer state against ``snapshot`` and returns a verified
        analysis view suitable for body extraction.

        :param snapshot: admitted symbol source snapshot
        :param open_buffer: active open buffer for the file, or ``None`` if closed
        :return: immutable verified view carrying normalized analysis text
        """
        if isinstance(snapshot.evidence, OpenSourceEvidence):
            if open_buffer is None or not open_buffer.is_open_in_ls:
                raise StaleSymbolSourceError(
                    f"Analyzed open buffer is no longer open for '{snapshot.relative_path}'; re-query before reading body."
                )
            analysis_text, buffer_text, bom_offset = cls._verify_open_buffer_evidence(
                snapshot.relative_path,
                snapshot.evidence,
                open_buffer,
            )
            if not open_buffer.is_open_in_ls:
                raise StaleSymbolSourceError(f"Buffer for '{snapshot.relative_path}' closed during verification.")
            return VerifiedSourceView(
                analysis_text=analysis_text,
                leading_bom_offset=bom_offset,
                buffer_text=buffer_text,
            )

        # a document opened at version zero already supersedes a closed snapshot
        if open_buffer is not None and open_buffer.is_open_in_ls:
            raise StaleSymbolSourceError(f"Closed source '{snapshot.relative_path}' is now open in the language server.")

        _disk_stat, _had_bom, analysis_text = cls._read_and_verify_disk_evidence(
            snapshot.absolute_path,
            snapshot.relative_path,
            snapshot.evidence,
        )
        if open_buffer is not None and open_buffer.is_open_in_ls:
            raise StaleSymbolSourceError(f"Closed source '{snapshot.relative_path}' opened during verification.")
        return VerifiedSourceView(analysis_text=analysis_text)

    @classmethod
    def verify_edit_buffer(
        cls,
        snapshot: SymbolSourceSnapshot,
        file_buffer: LSPFileBuffer,
    ) -> VerifiedSourceView:
        """
        Verifies ``snapshot`` against ``file_buffer`` (and disk bytes for closed snapshots) without
        triggering an implicit disk refresh that could overwrite unsaved buffer text.

        :param snapshot: admitted symbol source snapshot
        :param file_buffer: live edit buffer about to receive local mutations
        :return: immutable verified coordinate view bound to the verified buffer text
        """
        if isinstance(snapshot.evidence, OpenSourceEvidence):
            analysis_text, buffer_text, bom_offset = cls._verify_open_buffer_evidence(
                snapshot.relative_path,
                snapshot.evidence,
                file_buffer,
            )
            return VerifiedSourceView(
                analysis_text=analysis_text,
                leading_bom_offset=bom_offset,
                buffer_text=buffer_text,
            )

        # capture existing buffer state without triggering a disk refresh
        state_before = file_buffer.capture_state()
        if state_before.version != 0:
            raise StaleSymbolSourceError(
                f"Closed symbol snapshot for '{snapshot.relative_path}' is superseded by modified open buffer "
                f"(version {state_before.version})."
            )

        # read disk stat and bytes once, checking concurrent stat drift before any buffer reload
        disk_stat, source_had_leading_bom, disk_analysis_text = cls._read_and_verify_disk_evidence(
            str(file_buffer.abs_path),
            snapshot.relative_path,
            snapshot.evidence,
            expected_read_stat=state_before.read_file_stat,
        )

        # capture the actual editable buffer text without refreshing existing cached contents
        buffer_text, state_after = cls._capture_edit_buffer_text(
            file_buffer,
            state_before,
            snapshot.relative_path,
            expected_disk_stat=disk_stat,
        )

        # verify exact agreement between the verified disk analysis view and the editable buffer
        leading_bom_offset = cls._match_buffer_to_disk_view(
            buffer_text=buffer_text,
            buffer_encoding=state_after.encoding,
            disk_analysis_text=disk_analysis_text,
            source_had_leading_bom=source_had_leading_bom,
            relative_path=snapshot.relative_path,
        )

        return VerifiedSourceView(
            analysis_text=disk_analysis_text,
            leading_bom_offset=leading_bom_offset,
            buffer_text=buffer_text,
        )

    @staticmethod
    def _normalize_matlab_source_text(text: str) -> str:
        without_bom = text[1:] if text.startswith("\ufeff") else text
        return without_bom.replace("\r\n", "\n").replace("\r", "\n")

    @staticmethod
    def _normalize_codec_name(encoding: str) -> str:
        try:
            return codecs.lookup(encoding).name
        except LookupError:
            return encoding.lower()

    @classmethod
    def _verify_open_buffer_evidence(
        cls,
        relative_path: str,
        evidence: OpenSourceEvidence,
        file_buffer: LSPFileBuffer,
    ) -> tuple[str, str, int]:
        # capture version and cached contents before hashing without refreshing from disk
        state_before = file_buffer.capture_state()
        if state_before.version != evidence.open_version:
            raise StaleSymbolSourceError(
                f"Open buffer version mismatch for '{relative_path}': expected {evidence.open_version}, got {state_before.version}."
            )

        if state_before.contents is not None:
            buffer_text = state_before.contents
        else:
            buffer_text = file_buffer.contents

        # verify exact UTF-8 text digest before performing any normalization
        try:
            encoded_text = buffer_text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise StaleSymbolSourceError(f"Open buffer contents for '{relative_path}' cannot be encoded as UTF-8: {exc}") from exc

        actual_sha = hashlib.sha256(encoded_text).hexdigest()
        if actual_sha != evidence.text_utf8_sha256:
            raise StaleSymbolSourceError(f"Stale open buffer contents for '{relative_path}': digest mismatch against analyzed revision.")

        # reject concurrent version or content mutation observed during verification
        state_after = file_buffer.capture_state()
        if state_after.version != state_before.version or (state_after.contents is not None and state_after.contents != buffer_text):
            raise StaleSymbolSourceError(f"Open buffer for '{relative_path}' changed concurrently during source verification.")

        leading_bom_offset = 1 if buffer_text.startswith("\ufeff") else 0
        analysis_text = cls._normalize_matlab_source_text(buffer_text)
        return analysis_text, buffer_text, leading_bom_offset

    @classmethod
    def _read_and_verify_disk_evidence(
        cls,
        abs_path: str,
        relative_path: str,
        evidence: DiskSourceEvidence,
        *,
        expected_read_stat: tuple[int, int] | None = None,
    ) -> tuple[tuple[int, int], bool, str]:
        # read stat signature and raw bytes from one open handle
        try:
            with open(Path(abs_path), "rb") as f:
                st = os.fstat(f.fileno())
                disk_stat = (st.st_mtime_ns, st.st_size)
                raw_bytes = f.read()
        except OSError as exc:
            raise StaleSymbolSourceError(f"Failed to read source file '{relative_path}': {exc}") from exc

        if expected_read_stat is not None and disk_stat != expected_read_stat:
            raise StaleSymbolSourceError(f"Source file '{relative_path}' changed on disk concurrently with open buffer.")

        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        if actual_sha != evidence.raw_byte_sha256:
            raise StaleSymbolSourceError(f"Stale on-disk source for '{relative_path}': digest mismatch against analyzed revision.")

        # strictly decode the verified byte sequence as UTF-8
        try:
            disk_text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise StaleSymbolSourceError(f"Closed source file '{relative_path}' contains invalid UTF-8 bytes: {exc}") from exc

        source_had_leading_bom = disk_text.startswith("\ufeff")
        analysis_text = cls._normalize_matlab_source_text(disk_text)
        return disk_stat, source_had_leading_bom, analysis_text

    @staticmethod
    def _capture_edit_buffer_text(
        file_buffer: LSPFileBuffer,
        state_before: LSPFileBufferState,
        relative_path: str,
        *,
        expected_disk_stat: tuple[int, int],
    ) -> tuple[str, LSPFileBufferState]:
        if state_before.contents is not None:
            buffer_text = state_before.contents
            state_after = file_buffer.capture_state()
        else:
            # freshly opened buffer with no cached contents yet: populate once using its configured decoder
            buffer_text = file_buffer.contents
            state_after = file_buffer.capture_state()
            if state_after.read_file_stat is not None and state_after.read_file_stat != expected_disk_stat:
                raise StaleSymbolSourceError(f"Source file '{relative_path}' changed on disk while loading edit buffer.")

        if state_after.version != state_before.version or (state_after.contents is not None and state_after.contents != buffer_text):
            raise StaleSymbolSourceError(f"Edit buffer for '{relative_path}' changed concurrently during source verification.")

        return buffer_text, state_after

    @classmethod
    def _match_buffer_to_disk_view(
        cls,
        *,
        buffer_text: str,
        buffer_encoding: str,
        disk_analysis_text: str,
        source_had_leading_bom: bool,
        relative_path: str,
    ) -> int:
        buffer_lf = buffer_text.replace("\r\n", "\n").replace("\r", "\n")
        if buffer_lf == disk_analysis_text:
            if source_had_leading_bom and cls._normalize_codec_name(buffer_encoding) != cls._UTF8_SIG_CODEC_NAME:
                raise StaleSymbolSourceError(
                    f"Edit buffer for '{relative_path}' does not preserve the verified source BOM and cannot be edited safely."
                )
            return 0

        if source_had_leading_bom and buffer_lf.startswith("\ufeff") and buffer_lf[1:] == disk_analysis_text:
            return 1

        raise StaleSymbolSourceError(f"Edit buffer contents for '{relative_path}' do not match the verified analyzed source view.")

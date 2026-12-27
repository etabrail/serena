# SPDX-License-Identifier: GPL-3.0-or-later

import codecs
import difflib
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from abc import ABC, abstractmethod
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Reversible
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Any, Generic, Literal, Self, TypeVar, cast
from urllib.parse import urlparse

from serena.jetbrains.jetbrains_plugin_client import JetBrainsPluginClient, ServerNotFoundError
from serena.symbol import JetBrainsSymbol, LanguageServerSymbol, LanguageServerSymbolRetriever, PositionInFile, Symbol
from solidlsp import SolidLanguageServer, ls_types
from solidlsp.ls import (
    CodeActionItem,
    CommittedSyncFailedError,
    DocumentTextEdit,
    LSPFileBuffer,
    MutationOperation,
    MutationPlan,
    MutationSyncFailure,
    RenameBindingConflict,
    RenameRefusal,
    RenameResourceConflict,
    RenameSiteConflict,
    ResourceCreate,
    ResourceDelete,
    ResourceRename,
    SafeDeleteRefusal,
    StalePlan,
    WorkspaceEditPlan,
    WorkspaceEditRollbackError,
)
from solidlsp.ls_exceptions import StaleSymbolSourceError
from solidlsp.ls_process import request_cancellation_scope
from solidlsp.ls_utils import PathUtils, TextStepper, TextUtils
from solidlsp.lsp_protocol_handler.lsp_types import DidChangeWatchedFilesParams, FileChangeType, FileEvent
from solidlsp.navigation import BoundNameTarget
from solidlsp.symbol_source import (
    OpenSourceEvidence,
    SymbolSourceVerifier,
    VerifiedSourceView,
)

from .ls_manager import LanguageServerFileChangeEvent
from .project import Project
from .util.file_proxy import FileProxy
from .util.file_system import is_symlink_or_junction, normalize_platform_path, write_bytes_atomic, write_file_atomic

log = logging.getLogger(__name__)
_WINDOWS_RESERVED_DEVICE_NAME_RE = re.compile(r"^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", re.IGNORECASE)
TSymbol = TypeVar("TSymbol", bound=Symbol)


class CodeEditor(Generic[TSymbol], ABC):
    def __init__(self, project: Project) -> None:
        self.project = project
        self.project_root = project.project_root
        self.encoding = project.project_config.encoding
        self.line_ending = project.line_ending

    def create_file(self, relative_path: str, contents: str) -> None:
        """
        Creates a new file with the given contents.

        :param relative_path: the relative path of the file to create
        :param contents: the contents of the file to create
        """
        if FileProxy.is_external_path(relative_path, self.project):
            raise ValueError(f"Cannot create external file: {relative_path}")
        self.project.validate_relative_path(relative_path)
        abs_path = os.path.join(self.project_root, relative_path)
        if not os.path.exists(abs_path):
            # create parent directory if it doesn't exist
            parent_dir = os.path.dirname(abs_path)
            os.makedirs(parent_dir, exist_ok=True)
            # write the file atomically to avoid partial writes, normalizing CRLF to LF before newline translation
            newline = self.line_ending.get_newline_str_for_write(abs_path, encoding=self.encoding)
            normalized_contents = contents.replace("\r\n", "\n")
            write_file_atomic(abs_path, normalized_contents, encoding=self.encoding, newline=newline)
            self._on_file_created(relative_path)
        else:
            # file exists, so treat it as an edit
            with self.edited_file_context(relative_path) as edited_file:
                edited_file.set_contents(contents)

    @abstractmethod
    def _on_file_created(self, relative_path: str) -> None:
        """
        Notifies the language backend that a new file has been created if necessary.

        :param relative_path: the relative path of the file that was created
        """

    class EditedFile(ABC):
        """
        Represents an existing file being edited
        """

        def __init__(self, relative_path: str) -> None:
            self.relative_path = relative_path

        @abstractmethod
        def get_contents(self) -> str:
            """
            :return: the contents of the file.
            """

        @abstractmethod
        def set_contents(self, contents: str) -> None:
            """
            Fully resets the contents of the file.

            :param contents: the new contents
            """

        @abstractmethod
        def delete_text_between_positions(self, start_pos: PositionInFile, end_pos: PositionInFile) -> None:
            pass

        @abstractmethod
        def insert_text_at_position(self, pos: PositionInFile, text: str) -> None:
            pass

    @contextmanager
    def _open_file_context(self, relative_path: str) -> Iterator["CodeEditor.EditedFile"]:
        """
        Context manager for opening an exiting file
        """
        raise NotImplementedError("This method must be overridden for each subclass")

    def read_file(self, relative_path: str, lines: tuple[int, int] | None = None) -> str:
        """
        Reads the content of a file.

        :param relative_path: the relative path of the file to read
        :param lines: tuple of (first_line, last_line) to read only a specific line range (0-based, inclusive)
        :return: the content of the file
        """
        with self._open_file_context(relative_path) as file:
            contents = file.get_contents()
            if lines is None:
                return contents
            else:
                first_line, last_line = lines
                return TextUtils.get_text_in_lines_range(contents, first_line, last_line)

    @contextmanager
    def edited_file_context(self, relative_path: str) -> Iterator["CodeEditor.EditedFile"]:
        """
        Context manager for editing an existing file.

        :param relative_path: the relative path of the file to edit
        :yield: an EditedFile instance representing the file being edited. Apply edits to this instance,
            and they will be saved when the context is exited.
        """
        if FileProxy.is_external_path(relative_path, self.project):
            raise ValueError(f"Cannot edit external file: {relative_path}")
        with self._open_file_context(relative_path) as edited_file:
            original_contents = edited_file.get_contents()
            was_dirty_on_entry = self._is_edited_file_dirty(edited_file)
            try:
                yield edited_file
            except BaseException:
                if edited_file.get_contents() != original_contents or (not was_dirty_on_entry and self._is_edited_file_dirty(edited_file)):
                    self._discard_edited_file_changes(edited_file, original_contents, was_dirty_on_entry=was_dirty_on_entry)
                raise
            if edited_file.get_contents() != original_contents:
                try:
                    self._save_edited_file(edited_file)
                except BaseException:
                    self._discard_edited_file_changes(edited_file, original_contents, was_dirty_on_entry=was_dirty_on_entry)
                    raise
            elif not was_dirty_on_entry and self._is_edited_file_dirty(edited_file):
                self._discard_edited_file_changes(edited_file, original_contents, was_dirty_on_entry=False)

    @staticmethod
    def _is_edited_file_dirty(edited_file: "CodeEditor.EditedFile") -> bool:
        _ = edited_file
        return False

    def _discard_edited_file_changes(
        self, edited_file: "CodeEditor.EditedFile", original_contents: str, *, was_dirty_on_entry: bool
    ) -> None:
        _, _, _ = edited_file, original_contents, was_dirty_on_entry

    def _save_edited_file(self, edited_file: "CodeEditor.EditedFile") -> None:
        abs_path = os.path.join(self.project_root, edited_file.relative_path)
        new_contents = edited_file.get_contents().replace("\r\n", "\n")
        newline = self.line_ending.get_newline_str_for_write(abs_path, encoding=self.encoding)
        write_file_atomic(abs_path, new_contents, encoding=self.encoding, newline=newline)

    def restore_raw_bytes(self, relative_path: str, raw_bytes: bytes) -> None:
        """Restore exact raw file bytes on disk (used for lossless rollback without line-ending re-encoding)."""
        self.project.validate_relative_path(relative_path)
        abs_path = os.path.join(self.project_root, relative_path)
        write_bytes_atomic(abs_path, raw_bytes)

    @abstractmethod
    def _find_unique_symbol(self, name_path: str, relative_file_path: str) -> TSymbol:
        """
        Finds the unique symbol with the given name in the given file.
        If no such symbol exists, raises a ValueError.

        :param name_path: the name path
        :param relative_file_path: the relative path of the file in which to search for the symbol.
        :return: the unique symbol
        """

    @dataclass(frozen=True)
    class _PreparedSymbolEdit:
        """Prepared edit file and optional verified/UTF-16 coordinate mapping for a local symbol mutation."""

        edited_file: "CodeEditor.EditedFile"
        verified_view: VerifiedSourceView | None = None
        lsp_source_lines: tuple[str, ...] | None = None

        def map_position(self, pos: PositionInFile, *, allow_past_eof: bool = False) -> PositionInFile:
            """
            Maps an analysis-space position into editable buffer code-point coordinates when a
            verified coordinate view or raw LSP UTF-16 source snapshot is bound, or returns ``pos``
            unchanged for generic symbols.
            """
            if self.verified_view is not None:
                mapped_line, mapped_col = self.verified_view.map_analysis_position_to_buffer(
                    pos.line, pos.col, allow_past_eof=allow_past_eof
                )
                return PositionInFile(line=mapped_line, col=mapped_col)
            if self.lsp_source_lines is not None:
                lines = self.lsp_source_lines
                if 0 <= pos.line < len(lines):
                    mapped_col = TextUtils.utf16_col_to_codepoint_col(lines[pos.line], pos.col)
                    if pos.line == 0 and mapped_col == 0 and lines[0].startswith("\ufeff"):
                        mapped_col = 1
                    return PositionInFile(line=pos.line, col=mapped_col)
            if pos.line == 0 and pos.col == 0 and self.edited_file.get_contents().startswith("\ufeff"):
                return PositionInFile(line=0, col=1)
            return pos

    @contextmanager
    def _prepared_symbol_edit_context(
        self,
        symbol: TSymbol,
        relative_path: str,
    ) -> Iterator["CodeEditor._PreparedSymbolEdit"]:
        """
        Prepares a local symbol edit and yields the target edited file with any verified coordinate view.
        """
        _ = symbol
        with self.edited_file_context(relative_path) as edited_file:
            yield self._PreparedSymbolEdit(edited_file=edited_file)

    def replace_body(self, name_path: str, relative_file_path: str, body: str) -> None:
        """
        Replaces the body of the symbol with the given name_path in the given file.

        :param name_path: the name path of the symbol to replace.
        :param relative_file_path: the relative path of the file in which the symbol is defined.
        :param body: the new body
        """
        symbol = self._find_unique_symbol(name_path, relative_file_path)
        start_pos = symbol.get_body_start_position_or_raise()
        end_pos = symbol.get_body_end_position_or_raise()

        with self._prepared_symbol_edit_context(symbol, relative_file_path) as edit_ctx:
            edited_file = edit_ctx.edited_file
            mapped_start = edit_ctx.map_position(start_pos)
            mapped_end = edit_ctx.map_position(end_pos, allow_past_eof=True)
            # make sure the replacement adds no additional newlines (before or after) - all newlines
            # and whitespace before/after should remain the same, so we strip it entirely
            body = body.strip()

            edited_file.delete_text_between_positions(mapped_start, mapped_end)
            edited_file.insert_text_at_position(mapped_start, body)

    @staticmethod
    def _count_leading_newlines(text: Iterable) -> int:
        cnt = 0
        for c in text:
            if c == "\n":
                cnt += 1
            elif c == "\r":
                continue
            else:
                break
        return cnt

    @classmethod
    def _count_trailing_newlines(cls, text: Reversible) -> int:
        return cls._count_leading_newlines(reversed(text))

    def insert_after_symbol(self, name_path: str, relative_file_path: str, body: str) -> None:
        """
        Inserts content after the symbol with the given name in the given file.
        """
        symbol = self._find_unique_symbol(name_path, relative_file_path)
        # Note: for body to be available, the symbol dto that the symbol instance is built from
        # must have been retrieved either with body or at least with location.
        # since _find_unique_symbol passes include_location=True, it works here
        if symbol.body == symbol.name:
            raise ValueError(
                f"Cannot insert after this symbol (not a function, class or method): {symbol}. Consider using insert_before_symbol instead."
            )

        # make sure body always ends with at least one newline
        if not body.endswith("\n"):
            body += "\n"

        pos = symbol.get_body_end_position_or_raise()

        # start at the beginning of the next line
        col = 0
        line = pos.line + 1

        # make sure a suitable number of leading empty lines is used (at least 0/1 depending on the symbol type,
        # otherwise as many as the caller wanted to insert)
        original_leading_newlines = self._count_leading_newlines(body)
        body = body.lstrip("\r\n")
        min_empty_lines = 0
        if symbol.is_neighbouring_definition_separated_by_empty_line():
            min_empty_lines = 1
        num_leading_empty_lines = max(min_empty_lines, original_leading_newlines)
        if num_leading_empty_lines:
            body = ("\n" * num_leading_empty_lines) + body

        # make sure the one line break succeeding the original symbol, which we repurposed as prefix via
        # `line += 1`, is replaced
        body = body.rstrip("\r\n") + "\n"

        with self._prepared_symbol_edit_context(symbol, relative_file_path) as edit_ctx:
            insert_pos = edit_ctx.map_position(PositionInFile(line, col), allow_past_eof=True)
            edit_ctx.edited_file.insert_text_at_position(insert_pos, body)

    def insert_before_symbol(self, name_path: str, relative_file_path: str, body: str) -> None:
        """
        Inserts content before the symbol with the given name in the given file.
        """
        symbol = self._find_unique_symbol(name_path, relative_file_path)
        symbol_start_pos = symbol.get_body_start_position_or_raise()

        # insert position is the start of line where the symbol is defined
        line = symbol_start_pos.line
        col = 0

        original_trailing_empty_lines = self._count_trailing_newlines(body) - 1

        # ensure eol is present at end
        body = body.rstrip() + "\n"

        # add suitable number of trailing empty lines after the body (at least 0/1 depending on the symbol type,
        # otherwise as many as the caller wanted to insert)
        min_trailing_empty_lines = 0
        if symbol.is_neighbouring_definition_separated_by_empty_line():
            min_trailing_empty_lines = 1
        num_trailing_newlines = max(min_trailing_empty_lines, original_trailing_empty_lines)
        body += "\n" * num_trailing_newlines

        # apply edit
        with self._prepared_symbol_edit_context(symbol, relative_file_path) as edit_ctx:
            insert_pos = edit_ctx.map_position(PositionInFile(line=line, col=col))
            edit_ctx.edited_file.insert_text_at_position(insert_pos, body)

    def insert_at_line(self, relative_path: str, line: int, content: str) -> None:
        """
        Inserts content at the given line in the given file.

        :param relative_path: the relative path of the file in which to insert content
        :param line: the 0-based index of the line to insert content at
        :param content: the content to insert
        """
        if line < 0:
            raise ValueError(f"Line index must be non-negative, got {line}")
        with self.edited_file_context(relative_path) as edited_file:
            insert_col = 1 if line == 0 and edited_file.get_contents().startswith("\ufeff") else 0
            edited_file.insert_text_at_position(PositionInFile(line, insert_col), content)

    def delete_lines(self, relative_path: str, start_line: int, end_line: int) -> None:
        """
        Deletes lines in the given file.

        :param relative_path: the relative path of the file in which to delete lines
        :param start_line: the 0-based index of the first line to delete (inclusive)
        :param end_line: the 0-based index of the last line to delete (inclusive)
        """
        with self.edited_file_context(relative_path) as edited_file:
            self._delete_line_range(edited_file, start_line, end_line)

    def replace_lines(self, relative_path: str, start_line: int, end_line: int, content: str) -> None:
        """
        Replaces a range of lines in the given file, writing the file once.

        Deleting the range and inserting the replacement as two separate operations
        would persist the deletion even if the insertion failed, leaving the file
        without the lines the caller asked to replace.

        :param relative_path: the relative path of the file in which to replace the lines
        :param start_line: the 0-based index of the first line to replace (inclusive)
        :param end_line: the 0-based index of the last line to replace (inclusive)
        :param content: the content to insert in place of the range
        """
        with self.edited_file_context(relative_path) as edited_file:
            insert_col = self._delete_line_range(edited_file, start_line, end_line)
            edited_file.insert_text_at_position(PositionInFile(line=start_line, col=insert_col), content)

    def _delete_line_range(self, edited_file: "CodeEditor.EditedFile", start_line: int, end_line: int) -> int:
        """
        Deletes the given inclusive line range from an open edited file, preserving any leading
        UTF-8 BOM when ``start_line == 0``.

        :param edited_file: the open file to delete from
        :param start_line: the 0-based index of the first line to delete (inclusive)
        :param end_line: the 0-based index of the last line to delete (inclusive)
        :return: the starting column preserved at ``start_line`` (1 if a leading BOM was preserved, else 0)
        """
        if start_line < 0:
            raise ValueError(f"start_line must be non-negative, got {start_line}")
        if end_line < start_line:
            raise ValueError(f"end_line ({end_line}) must be greater than or equal to start_line ({start_line})")
        start_col = 1 if start_line == 0 and edited_file.get_contents().startswith("\ufeff") else 0
        start_pos = PositionInFile(line=start_line, col=start_col)
        end_pos = PositionInFile(line=end_line + 1, col=0)
        edited_file.delete_text_between_positions(start_pos, end_pos)
        return start_col

    def delete_symbol(self, name_path: str, relative_file_path: str) -> None:
        """
        Deletes the symbol with the given name in the given file.
        """
        symbol = self._find_unique_symbol(name_path, relative_file_path)
        start_pos = symbol.get_body_start_position_or_raise()
        end_pos = symbol.get_body_end_position_or_raise()

        with self._prepared_symbol_edit_context(symbol, relative_file_path) as edit_ctx:
            edited_file = edit_ctx.edited_file
            mapped_start = edit_ctx.map_position(start_pos)
            mapped_end = edit_ctx.map_position(end_pos, allow_past_eof=True)

            # do the actual deletion
            edited_file.delete_text_between_positions(mapped_start, mapped_end)

            # empty line removal heuristic:
            # After the deletion, go to the line where the deleted symbol started (preserving any
            # leading BOM on line zero), check whether it and any subsequent lines are empty, and
            # if so, delete them.
            cleanup_start = edit_ctx.map_position(PositionInFile(line=start_pos.line, col=0))
            cleanup_end = PositionInFile(line=cleanup_start.line, col=cleanup_start.col)
            edited_contents = edited_file.get_contents()
            stepper = TextStepper(edited_contents)
            stepper.step_to(cleanup_start.line, cleanup_start.col)
            apply_empty_line_deletion = False
            while True:
                line_check_start = stepper.idx
                if not stepper.step_line():
                    break
                line_text = (
                    edited_contents[line_check_start : stepper.prev_line_end_idx]
                    if stepper.is_newline
                    else edited_contents[line_check_start : stepper.idx]
                )
                if line_text.strip() == "":
                    cleanup_end = PositionInFile(line=stepper.line, col=stepper.col)
                    apply_empty_line_deletion = True
                else:
                    break
            if apply_empty_line_deletion:
                edited_file.delete_text_between_positions(cleanup_start, cleanup_end)

    @abstractmethod
    def rename_symbol(self, name_path: str, relative_path: str, new_name: str) -> str:
        pass


class LanguageServerCodeEditor(CodeEditor[LanguageServerSymbol]):
    _MAX_PLACES_TO_CHECK = 20

    def __init__(self, symbol_retriever: LanguageServerSymbolRetriever):
        super().__init__(project=symbol_retriever.project)
        self._symbol_retriever = symbol_retriever

    def create_file(self, relative_path: str, contents: str) -> None:
        """
        Creates or overwrites a project file atomically without waking idle or unsuitable
        language servers, notifying suitable running servers via explicit project file events.
        """
        if FileProxy.is_external_path(relative_path, self.project):
            raise ValueError(f"Cannot create external file: {relative_path}")
        self.project.validate_relative_path(relative_path)
        abs_path = os.path.join(self.project_root, relative_path)
        if not self.project.is_trusted() and is_symlink_or_junction(abs_path):
            raise ValueError(f"Refusing to overwrite symbolic link in untrusted project: {relative_path}")
        existed = os.path.exists(abs_path)
        parent_dir = os.path.dirname(abs_path)
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)
        newline = self.line_ending.get_newline_str_for_write(abs_path)
        write_file_atomic(abs_path, contents.replace("\r\n", "\n"), encoding=self.encoding, newline=newline)

        ls_manager = self._symbol_retriever.get_ls_manager()
        if not ls_manager.has_suitable_ls_for_file(relative_path):
            return
        if existed and hasattr(ls_manager, "iter_running_language_servers"):
            target_path = Path(abs_path)
            for running_ls in ls_manager.iter_running_language_servers():
                try:
                    running_ls.resync_open_buffer_for_path(target_path, force=True)
                except TypeError:
                    running_ls.resync_open_buffer_for_path(target_path)
                except Exception:
                    log.debug("Failed to force-resync open buffer after create_file for %s", relative_path, exc_info=True)
        change_type = FileChangeType.Changed if existed else FileChangeType.Created
        ls_manager.send_project_file_events([LanguageServerFileChangeEvent(relative_path, change_type)])

    def _on_file_created(self, relative_path: str) -> None:
        # notify language servers of the new file so they can index it
        ls_manager = self._symbol_retriever.get_ls_manager()
        if not ls_manager.has_suitable_ls_for_file(relative_path):
            return
        events = [LanguageServerFileChangeEvent(relative_path, FileChangeType.Created)]
        ls_manager.send_project_file_events(events)

    def _get_language_server(self, relative_path: str) -> SolidLanguageServer:
        return self._symbol_retriever.get_language_server(relative_path)

    class EditedFile(CodeEditor.EditedFile):
        def __init__(self, lang_server: SolidLanguageServer, relative_path: str, file_buffer: LSPFileBuffer):
            super().__init__(relative_path)
            self._lang_server = lang_server
            self._file_buffer = file_buffer

        def get_contents(self) -> str:
            return self._file_buffer.contents

        def set_contents(self, contents: str) -> None:
            self._lang_server.set_file_buffer_contents(self.relative_path, contents)

        def delete_text_between_positions(self, start_pos: PositionInFile, end_pos: PositionInFile) -> None:
            self._lang_server.delete_text_between_positions(self.relative_path, start_pos.to_lsp_position(), end_pos.to_lsp_position())

        def insert_text_at_position(self, pos: PositionInFile, text: str) -> None:
            self._lang_server.insert_text_at_position(self.relative_path, pos.line, pos.col, text)

        def apply_text_edits(self, text_edits: list[ls_types.TextEdit]) -> None:
            return self._lang_server.apply_text_edits_to_file(self.relative_path, text_edits)

    @staticmethod
    def _is_edited_file_dirty(edited_file: "CodeEditor.EditedFile") -> bool:
        if isinstance(edited_file, LanguageServerCodeEditor.EditedFile):
            return bool(getattr(edited_file._file_buffer, "_is_dirty_in_memory", False))
        return False

    def _discard_edited_file_changes(
        self, edited_file: "CodeEditor.EditedFile", original_contents: str, *, was_dirty_on_entry: bool
    ) -> None:
        lang_server = (
            edited_file._lang_server if isinstance(edited_file, self.EditedFile) else self._get_language_server(edited_file.relative_path)
        )
        try:
            if was_dirty_on_entry:
                edited_file.set_contents(original_contents)
            else:
                lang_server.reload_file_buffer_from_disk(edited_file.relative_path)
        except Exception:
            log.debug("Failed to restore open buffer after aborted edit for %s", edited_file.relative_path, exc_info=True)

    def _save_edited_file(self, edited_file: "CodeEditor.EditedFile") -> None:
        lang_server = (
            edited_file._lang_server if isinstance(edited_file, self.EditedFile) else self._get_language_server(edited_file.relative_path)
        )
        super()._save_edited_file(edited_file)

        abs_path = Path(os.path.join(self.project_root, edited_file.relative_path))
        lang_server.mark_file_buffer_saved(edited_file.relative_path)
        lang_server.invalidate_caches_for_paths([abs_path])
        ls_manager = getattr(self.project, "language_server_manager", None)
        if ls_manager is not None:
            if hasattr(ls_manager, "iter_running_language_servers"):
                for other_ls in ls_manager.iter_running_language_servers():
                    if other_ls is lang_server:
                        continue
                    try:
                        other_ls.resync_open_buffer_for_path(abs_path, force=True)
                    except TypeError:
                        other_ls.resync_open_buffer_for_path(abs_path)
                    except Exception:
                        log.debug("Failed to resync sibling open buffer for %s", abs_path, exc_info=True)
            if hasattr(ls_manager, "send_project_file_events"):
                ls_manager.send_project_file_events([LanguageServerFileChangeEvent(edited_file.relative_path, FileChangeType.Changed)])

    def restore_raw_bytes(self, relative_path: str, raw_bytes: bytes) -> None:
        super().restore_raw_bytes(relative_path, raw_bytes)
        abs_path = Path(os.path.join(self.project_root, relative_path))
        lang_server = self._get_language_server(relative_path)
        try:
            lang_server.resync_open_buffer_for_path(abs_path, force=True)
        except TypeError:
            lang_server.resync_open_buffer_for_path(abs_path)
        except Exception:
            log.debug("Failed to resync open buffer during rollback for %s", abs_path, exc_info=True)
        lang_server.invalidate_caches_for_paths([abs_path])
        ls_manager = getattr(self.project, "language_server_manager", None)
        if ls_manager is not None:
            if hasattr(ls_manager, "iter_running_language_servers"):
                for other_ls in ls_manager.iter_running_language_servers():
                    if other_ls is lang_server:
                        continue
                    try:
                        other_ls.resync_open_buffer_for_path(abs_path, force=True)
                    except TypeError:
                        other_ls.resync_open_buffer_for_path(abs_path)
                    except Exception:
                        log.debug("Failed to resync sibling open buffer during rollback for %s", abs_path, exc_info=True)
            if hasattr(ls_manager, "send_project_file_events"):
                ls_manager.send_project_file_events([LanguageServerFileChangeEvent(relative_path, FileChangeType.Changed)])

    @contextmanager
    def _open_file_context(self, relative_path: str) -> Iterator["CodeEditor.EditedFile"]:
        lang_server = self._get_language_server(relative_path)
        with lang_server.open_file(relative_path) as file_buffer:
            yield self.EditedFile(lang_server, relative_path, file_buffer)

    def _get_code_file_content(self, relative_path: str) -> str:
        """Get the content of a file using the language server."""
        lang_server = self._get_language_server(relative_path)
        return lang_server.language_server.retrieve_full_file_content(relative_path)

    def _find_unique_symbol(self, name_path: str, relative_file_path: str) -> LanguageServerSymbol:
        symbol = self._symbol_retriever.find_unique(name_path, within_relative_path=relative_file_path, include_body=True)
        if symbol.relative_path is None or normalize_platform_path(symbol.relative_path) != normalize_platform_path(relative_file_path):
            raise ValueError(f"Resolved symbol '{name_path}' belongs to '{symbol.relative_path}', expected '{relative_file_path}'.")
        return symbol

    @contextmanager
    def _prepared_symbol_edit_context(
        self,
        symbol: LanguageServerSymbol,
        relative_path: str,
    ) -> Iterator["CodeEditor._PreparedSymbolEdit"]:
        lang_server = self._get_language_server(relative_path)
        snapshot = symbol.source_snapshot
        if snapshot is None:
            if lang_server.supports_authoritative_symbol_query() is True:
                raise StaleSymbolSourceError(
                    f"Missing verified source snapshot for authoritative symbol '{symbol.get_name_path()}' in '{relative_path}'."
                )
            with self.edited_file_context(relative_path) as edited_file:
                lsp_lines = tuple(TextUtils.split_lines(edited_file.get_contents()))
                yield self._PreparedSymbolEdit(edited_file=edited_file, lsp_source_lines=lsp_lines)
            return

        if FileProxy.is_external_path(relative_path, self.project):
            raise ValueError(f"Cannot edit external file: {relative_path}")

        # require an active open buffer for open-source snapshots before creating a new buffer
        if isinstance(snapshot.evidence, OpenSourceEvidence):
            if lang_server.find_open_buffer_for_path(snapshot.absolute_path) is None:
                raise StaleSymbolSourceError(
                    f"Analyzed open buffer is no longer open for '{symbol.get_name_path()}' in '{relative_path}'; re-query before editing."
                )

        # open the file buffer without implicit LS sync/refresh so verification preserves unsaved text,
        # then synchronize under res_lock and re-verify against any concurrent disk reload before editing
        with lang_server.open_file(relative_path, open_in_ls=False) as file_buffer:
            was_dirty_on_entry = bool(getattr(file_buffer, "_is_dirty_in_memory", False))
            SymbolSourceVerifier.verify_edit_buffer(snapshot, file_buffer)
            lang_server.ensure_buffer_open_in_ls(file_buffer)
            verified_view = SymbolSourceVerifier.verify_edit_buffer(snapshot, file_buffer)
            edited_file = self.EditedFile(lang_server, relative_path, file_buffer)
            original_contents = edited_file.get_contents()
            try:
                yield self._PreparedSymbolEdit(edited_file=edited_file, verified_view=verified_view)
            except BaseException:
                if edited_file.get_contents() != original_contents or (not was_dirty_on_entry and self._is_edited_file_dirty(edited_file)):
                    self._discard_edited_file_changes(edited_file, original_contents, was_dirty_on_entry=was_dirty_on_entry)
                raise
            if edited_file.get_contents() != original_contents:
                try:
                    self._save_edited_file(edited_file)
                except BaseException:
                    self._discard_edited_file_changes(edited_file, original_contents, was_dirty_on_entry=was_dirty_on_entry)
                    raise
            elif not was_dirty_on_entry and self._is_edited_file_dirty(edited_file):
                self._discard_edited_file_changes(edited_file, original_contents, was_dirty_on_entry=False)

    def _relative_path_from_uri(self, uri: str) -> str:
        return os.path.relpath(PathUtils.uri_to_path(uri), self.project_root)

    @dataclass(frozen=True)
    class _ParsedTextDocumentEdit:
        uri: str
        abs_path: str
        edits: list[ls_types.TextEdit]

    @dataclass(frozen=True)
    class _ParsedDeleteFile:
        uri: str
        abs_path: str
        recursive: bool
        ignore_if_not_exists: bool

    @dataclass(frozen=True)
    class _ParsedRenameFile:
        old_uri: str
        old_abs_path: str
        new_uri: str
        new_abs_path: str
        overwrite: bool
        ignore_if_exists: bool

    @dataclass(frozen=True)
    class _ParsedCreateFile:
        uri: str
        abs_path: str
        overwrite: bool
        ignore_if_exists: bool

    @dataclass(frozen=True)
    class WorkspaceEditApplyResult:
        executed_operations: list[str] = field(default_factory=list)
        changed_uris: list[str] = field(default_factory=list)

    @dataclass(frozen=True)
    class _FinalStateEvent:
        uri: str
        change_type: FileChangeType

    @dataclass(frozen=True)
    class _FinalStateChanges:
        events: tuple["LanguageServerCodeEditor._FinalStateEvent", ...]
        changed_uris: tuple[str, ...]

    def _get_allowed_roots(self, lang_server: SolidLanguageServer | None) -> list[str]:
        roots: list[str] = [os.path.realpath(self.project_root)]
        seen = {os.path.normcase(roots[0])}
        if lang_server is not None:
            for folder in getattr(lang_server, "_abs_workspace_folders_all", ()) or ():
                if not isinstance(folder, str):
                    continue
                resolved = os.path.realpath(folder)
                key = os.path.normcase(resolved)
                if key not in seen:
                    seen.add(key)
                    roots.append(resolved)
        return roots

    @staticmethod
    def _is_within_root(target_real: str, root_real: str) -> bool:
        try:
            Path(os.path.normcase(target_real)).relative_to(Path(os.path.normcase(root_real)))
            return True
        except ValueError:
            return False

    def _validate_and_resolve_uri(
        self,
        uri: str,
        allowed_roots: list[str],
        *,
        forbid_root_itself: bool = False,
        forbid_symlink: bool = False,
    ) -> str:
        if not isinstance(uri, str) or not uri.lower().startswith("file://"):
            raise ValueError(f"WorkspaceEdit URI must be a canonical file:// URI, got: {uri!r}")
        parsed = urlparse(uri)
        netloc = parsed.netloc.lower()
        if netloc and netloc != "localhost":
            allowed_unc: set[str] = set()
            for root in allowed_roots:
                if root.startswith(("\\\\", "//")):
                    host = root.lstrip("\\/").split("\\", 1)[0].split("/", 1)[0].lower()
                    if host:
                        allowed_unc.add(host)
            if netloc not in allowed_unc:
                raise ValueError(f"WorkspaceEdit URI references unauthorized remote host {netloc!r}: {uri!r}")
        abs_path = PathUtils.uri_to_path(uri)
        return self._validate_and_canonicalize_path(
            abs_path,
            allowed_roots,
            forbid_root_itself=forbid_root_itself,
            forbid_symlink=forbid_symlink,
        )

    def _validate_and_canonicalize_path(
        self,
        abs_path: str,
        allowed_roots: list[str],
        *,
        forbid_root_itself: bool = False,
        forbid_symlink: bool = False,
    ) -> str:
        if forbid_symlink and is_symlink_or_junction(abs_path):
            raise ValueError(f"Refusing workspace mutation on symbolic link: {abs_path!r}")
        if sys.platform == "win32":
            isreserved_fn = getattr(os.path, "isreserved", None)
            if callable(isreserved_fn) and isreserved_fn(abs_path):
                raise ValueError(f"Refusing workspace mutation on reserved Windows device name: {abs_path!r}")
            _drive, tail = os.path.splitdrive(abs_path)
            for comp in re.split(r"[\\/]+", tail):
                if not comp:
                    continue
                cleaned = comp.rstrip(" .")
                if cleaned and _WINDOWS_RESERVED_DEVICE_NAME_RE.match(cleaned):
                    raise ValueError(f"Refusing workspace mutation on reserved Windows device name: {abs_path!r}")
        # Check every existing ancestor component for symlink/reparse substitution
        real_path = os.path.realpath(abs_path)
        parent_dir = os.path.dirname(abs_path) or abs_path
        parent_real = os.path.realpath(parent_dir)

        target_contained = any(self._is_within_root(real_path, root) for root in allowed_roots)
        parent_contained = any(self._is_within_root(parent_real, root) for root in allowed_roots)
        if not (target_contained and parent_contained):
            raise ValueError(f"WorkspaceEdit path {abs_path!r} (resolved {real_path!r}) escapes allowed workspace roots {allowed_roots!r}")

        # Reject deleting/renaming ANY allowed root OR any ancestor containing a nested workspace root
        if forbid_root_itself:
            for root in allowed_roots:
                if self._is_within_root(root, real_path):
                    raise ValueError(f"Refusing to delete or rename workspace root directory: {abs_path!r}")

        # Bind the parent directory to its canonical real path while preserving the requested
        # lexical basename (critical on case-insensitive Windows so `Foo.m -> foo.m` does not
        # collapse into a no-op `Foo.m -> Foo.m` via `os.path.realpath()`!).
        return os.path.join(parent_real, os.path.basename(abs_path))

    @staticmethod
    def _parse_strict_bool_option(options: object, key: str, default: bool = False) -> bool:
        if options is None:
            return default
        if not isinstance(options, dict):
            raise ValueError(f"WorkspaceEdit resource operation 'options' must be an object, got {type(options).__name__}")
        options_dict = cast(dict[str, Any], options)
        if key not in options_dict:
            return default
        value = options_dict[key]
        if type(value) is not bool:
            raise ValueError(f"WorkspaceEdit option '{key}' must be a boolean, got {value!r}")
        return value

    @staticmethod
    def _rename_with_retry(src: str, dst: str, *, attempts: int = 10, delay_s: float = 0.05) -> None:
        for attempt in range(attempts):
            try:
                os.rename(src, dst)
                return
            except PermissionError:
                if attempt == attempts - 1:
                    raise
                time.sleep(delay_s)

    def _parse_workspace_edit_ops(
        self,
        workspace_edit: ls_types.WorkspaceEdit,
        allowed_roots: list[str],
    ) -> list["_ParsedTextDocumentEdit | _ParsedDeleteFile | _ParsedRenameFile | _ParsedCreateFile"]:
        ops: list[
            LanguageServerCodeEditor._ParsedTextDocumentEdit
            | LanguageServerCodeEditor._ParsedDeleteFile
            | LanguageServerCodeEditor._ParsedRenameFile
            | LanguageServerCodeEditor._ParsedCreateFile
        ] = []

        # Strict LSP 3.17 precedence: execute ONLY `documentChanges` in array order when present;
        # `changes` is strictly a fallback when `documentChanges` is absent.
        if "documentChanges" in workspace_edit and workspace_edit["documentChanges"] is not None:
            for change in workspace_edit["documentChanges"]:
                if not isinstance(change, dict):
                    raise ValueError(f"Invalid documentChange entry: {change!r}")
                has_text_doc_fields = "textDocument" in change or "edits" in change
                has_resource_fields = "kind" in change or "oldUri" in change or "newUri" in change or "uri" in change or "options" in change
                if has_text_doc_fields and has_resource_fields:
                    raise ValueError(f"Invalid documentChange entry mixing TextDocumentEdit and resource-operation fields: {change!r}")
                if "textDocument" in change and "edits" in change:
                    edits_list = list(change["edits"])
                    if not edits_list:
                        continue
                    uri = change["textDocument"]["uri"]
                    abs_path = self._validate_and_resolve_uri(uri, allowed_roots, forbid_symlink=True)
                    ops.append(self._ParsedTextDocumentEdit(uri=uri, abs_path=abs_path, edits=edits_list))
                elif "kind" in change:
                    kind = change["kind"]
                    options = change.get("options")
                    if kind == "delete":
                        uri = change["uri"]
                        abs_path = self._validate_and_resolve_uri(uri, allowed_roots, forbid_root_itself=True, forbid_symlink=True)
                        ops.append(
                            self._ParsedDeleteFile(
                                uri=uri,
                                abs_path=abs_path,
                                recursive=self._parse_strict_bool_option(options, "recursive", False),
                                ignore_if_not_exists=self._parse_strict_bool_option(options, "ignoreIfNotExists", False),
                            )
                        )
                    elif kind == "rename":
                        old_uri = change["oldUri"]
                        new_uri = change["newUri"]
                        old_abs = self._validate_and_resolve_uri(old_uri, allowed_roots, forbid_root_itself=True, forbid_symlink=True)
                        new_abs = self._validate_and_resolve_uri(new_uri, allowed_roots, forbid_root_itself=True, forbid_symlink=True)
                        ops.append(
                            self._ParsedRenameFile(
                                old_uri=old_uri,
                                old_abs_path=old_abs,
                                new_uri=new_uri,
                                new_abs_path=new_abs,
                                overwrite=self._parse_strict_bool_option(options, "overwrite", False),
                                ignore_if_exists=self._parse_strict_bool_option(options, "ignoreIfExists", False),
                            )
                        )
                    elif kind == "create":
                        uri = change["uri"]
                        abs_path = self._validate_and_resolve_uri(uri, allowed_roots, forbid_root_itself=True, forbid_symlink=True)
                        ops.append(
                            self._ParsedCreateFile(
                                uri=uri,
                                abs_path=abs_path,
                                overwrite=self._parse_strict_bool_option(options, "overwrite", False),
                                ignore_if_exists=self._parse_strict_bool_option(options, "ignoreIfExists", False),
                            )
                        )
                    else:
                        raise ValueError(f"Unhandled document change kind: {change}; Please report to Serena developers.")
                else:
                    raise ValueError(f"Unhandled document change format: {change}; Please report to Serena developers.")
        elif "changes" in workspace_edit and workspace_edit["changes"] is not None:
            for uri, edits in workspace_edit["changes"].items():
                edits_list = list(edits)
                if not edits_list:
                    continue
                abs_path = self._validate_and_resolve_uri(uri, allowed_roots, forbid_symlink=True)
                ops.append(self._ParsedTextDocumentEdit(uri=uri, abs_path=abs_path, edits=edits_list))

        return ops

    def _resolve_mutation_operations(
        self,
        operations: tuple[MutationOperation, ...],
        allowed_roots: list[str],
    ) -> list["_ParsedTextDocumentEdit | _ParsedDeleteFile | _ParsedRenameFile | _ParsedCreateFile"]:
        """Bind the plan's immutable operations to absolute paths without re-interpreting the wire edit."""
        ops: list[
            LanguageServerCodeEditor._ParsedTextDocumentEdit
            | LanguageServerCodeEditor._ParsedDeleteFile
            | LanguageServerCodeEditor._ParsedRenameFile
            | LanguageServerCodeEditor._ParsedCreateFile
        ] = []
        for operation in operations:
            if isinstance(operation, DocumentTextEdit):
                abs_path = self._validate_and_resolve_uri(operation.uri, allowed_roots, forbid_symlink=True)
                ops.append(self._ParsedTextDocumentEdit(uri=operation.uri, abs_path=abs_path, edits=list(operation.edits)))
            elif isinstance(operation, ResourceDelete):
                abs_path = self._validate_and_resolve_uri(operation.uri, allowed_roots, forbid_root_itself=True, forbid_symlink=True)
                ops.append(
                    self._ParsedDeleteFile(
                        uri=operation.uri,
                        abs_path=abs_path,
                        recursive=operation.recursive,
                        ignore_if_not_exists=operation.ignore_if_not_exists,
                    )
                )
            elif isinstance(operation, ResourceRename):
                old_abs = self._validate_and_resolve_uri(operation.old_uri, allowed_roots, forbid_root_itself=True, forbid_symlink=True)
                new_abs = self._validate_and_resolve_uri(operation.new_uri, allowed_roots, forbid_root_itself=True, forbid_symlink=True)
                ops.append(
                    self._ParsedRenameFile(
                        old_uri=operation.old_uri,
                        old_abs_path=old_abs,
                        new_uri=operation.new_uri,
                        new_abs_path=new_abs,
                        overwrite=operation.overwrite,
                        ignore_if_exists=operation.ignore_if_exists,
                    )
                )
            elif isinstance(operation, ResourceCreate):
                abs_path = self._validate_and_resolve_uri(operation.uri, allowed_roots, forbid_root_itself=True, forbid_symlink=True)
                ops.append(
                    self._ParsedCreateFile(
                        uri=operation.uri,
                        abs_path=abs_path,
                        overwrite=operation.overwrite,
                        ignore_if_exists=operation.ignore_if_exists,
                    )
                )
            else:
                raise ValueError(f"Unhandled mutation operation: {operation!r}")
        return ops

    def _apply_text_edits_to_raw_bytes(
        self,
        orig_bytes: bytes,
        edits: list[ls_types.TextEdit],
        *,
        strip_utf8_bom: bool = False,
    ) -> bytes:
        # Preserve untouched CRLF/LF/CR line terminators + `newText` verbatim (TextStepper &
        # TextUtils.apply_lsp_text_edits handle CRLF, CR, and LF natively).
        # BOM coordinate policy:
        # - `utf-8-sig` projects (and servers that explicitly strip UTF-8 BOM before computing
        #   LSP positions, e.g. MATLAB LS): strip BOM before resolving positions, decode/encode
        #   body as plain `utf-8`, and restore the BOM iff it was originally present.
        # - Plain `utf-8` projects on generic LSP servers: keep U+FEFF in the decoded text so
        #   first-line LSP column offsets match `FileUtils.read_file(..., "utf-8")` verbatim.
        try:
            codec_name = codecs.lookup(self.encoding).name
        except LookupError:
            codec_name = self.encoding.lower()
        if codec_name == "utf-8-sig" or (codec_name == "utf-8" and strip_utf8_bom):
            has_bom = orig_bytes.startswith(b"\xef\xbb\xbf")
            body_bytes = orig_bytes[3:] if has_bom else orig_bytes
            decoded = body_bytes.decode("utf-8")
            updated = TextUtils.apply_lsp_text_edits(decoded, [cast(dict, e) for e in edits])
            encoded = updated.encode("utf-8")
            if has_bom and not encoded.startswith(b"\xef\xbb\xbf"):
                return b"\xef\xbb\xbf" + encoded
            return encoded
        decoded = orig_bytes.decode(self.encoding)
        updated = TextUtils.apply_lsp_text_edits(decoded, [cast(dict, e) for e in edits])
        return updated.encode(self.encoding)

    @staticmethod
    def _collect_descendant_file_paths_lexical(dir_path: str) -> list[str]:
        """Collects lexical absolute paths of descendant entries without following symlinks; raises on walk errors."""
        paths: list[str] = []
        if not os.path.isdir(dir_path) or is_symlink_or_junction(dir_path):
            return paths

        def _raise_walk_error(err: OSError) -> None:
            raise err

        for root, dirs, files in os.walk(dir_path, followlinks=False, onerror=_raise_walk_error):
            dirs[:] = [d for d in dirs if not is_symlink_or_junction(os.path.join(root, d))]
            for fname in sorted(files):
                paths.append(os.path.abspath(os.path.join(root, fname)))
        return paths

    @staticmethod
    def _exact_case_lexists(lex_path: str, *, _dir_cache: dict[str, set[str]] | None = None) -> bool:
        """Full multi-component case-exact existence check (catches ancestor case-only renames on Windows and macOS)."""
        if not os.path.lexists(lex_path):
            return False
        if sys.platform not in ("win32", "darwin"):
            return True
        abs_path = os.path.abspath(lex_path)
        drive, tail = os.path.splitdrive(abs_path)
        cur = (drive + os.sep) if drive else os.sep
        parts = [p for p in tail.split(os.sep) if p]
        for part in parts:
            if _dir_cache is not None and cur in _dir_cache:
                names = _dir_cache[cur]
            else:
                try:
                    names = set(os.listdir(cur))
                except OSError:
                    return True
                if _dir_cache is not None:
                    _dir_cache[cur] = names
            if part not in names:
                return False
            cur = os.path.join(cur, part)
        return True

    @classmethod
    def _path_identity_key(cls, abs_path: str) -> str:
        """
        Return a canonical identity key aligned across Windows, macOS APFS (case-insensitive or
        case-sensitive), and Linux so simulation state and expected SHA-256 maps always agree
        with on-disk casing resolution.
        """
        resolved = os.path.realpath(abs_path)
        if sys.platform == "darwin":
            resolved = cls._resolve_actual_on_disk_casing(resolved, preserve_basename=False)
        return os.path.normcase(resolved)

    @staticmethod
    def _resolve_actual_on_disk_casing(lex_path: str, *, preserve_basename: bool = False) -> str:
        """
        Resolves the actual on-disk casing for every existing path component on Windows and macOS
        (stopping at the first absent component, or preserving the final basename verbatim
        when ``preserve_basename=True`` for case-only rename destinations).
        """
        abs_path = os.path.abspath(lex_path)
        if sys.platform not in ("win32", "darwin"):
            return abs_path
        if preserve_basename:
            parent, base = os.path.split(abs_path)
            if not base:
                return abs_path
            return os.path.join(LanguageServerCodeEditor._resolve_actual_on_disk_casing(parent, preserve_basename=False), base)
        drive, tail = os.path.splitdrive(abs_path)
        cur = (drive.upper() + os.sep) if drive else os.sep
        parts = [p for p in tail.split(os.sep) if p]
        for idx, part in enumerate(parts):
            try:
                entries = os.listdir(cur)
            except OSError:
                return os.path.join(cur, *parts[idx:])
            if part in entries:
                cur = os.path.join(cur, part)
            else:
                part_cf = part.casefold()
                matched = next((name for name in entries if name.casefold() == part_cf), None)
                if matched is None:
                    return os.path.join(cur, *parts[idx:])
                if sys.platform == "darwin":
                    candidate_part = os.path.join(cur, part)
                    candidate_matched = os.path.join(cur, matched)
                    try:
                        if not (os.path.lexists(candidate_part) and os.path.samefile(candidate_part, candidate_matched)):
                            return os.path.join(cur, *parts[idx:])
                    except OSError:
                        return os.path.join(cur, *parts[idx:])
                cur = os.path.join(cur, matched)
        return cur

    @classmethod
    def _exact_case_path_kind(
        cls,
        lex_path: str,
        *,
        _dir_cache: dict[str, set[str]] | None = None,
    ) -> Literal["absent", "file", "dir"]:
        if not cls._exact_case_lexists(lex_path, _dir_cache=_dir_cache):
            return "absent"
        return "dir" if (os.path.isdir(lex_path) and not is_symlink_or_junction(lex_path)) else "file"

    @classmethod
    def _derive_final_state_events(
        cls,
        initial_path_state: dict[str, tuple[str, Literal["absent", "file", "dir"]]],
    ) -> "LanguageServerCodeEditor._FinalStateChanges":
        """
        Derives ordered watcher events and distinct synchronization URIs from one exact-case
        initial/final disk-kind comparison. File <-> directory replacement emits both
        Deleted and Created with one synchronization URI.
        """
        deleted_events: list[LanguageServerCodeEditor._FinalStateEvent] = []
        created_events: list[LanguageServerCodeEditor._FinalStateEvent] = []
        changed_events: list[LanguageServerCodeEditor._FinalStateEvent] = []
        seen_events: set[tuple[str, int]] = set()
        dir_cache: dict[str, set[str]] = {}

        def add_event(events: list[LanguageServerCodeEditor._FinalStateEvent], uri: str, change_type: FileChangeType) -> None:
            key = (uri, int(change_type))
            if key not in seen_events:
                seen_events.add(key)
                events.append(LanguageServerCodeEditor._FinalStateEvent(uri, change_type))

        for lex_path, kind_before in initial_path_state.values():
            uri_lex = Path(lex_path).as_uri()
            kind_after = cls._exact_case_path_kind(lex_path, _dir_cache=dir_cache)
            if kind_before == "absent" and kind_after == "absent":
                continue
            if kind_before == "absent" and kind_after != "absent":
                add_event(created_events, uri_lex, FileChangeType.Created)
            elif kind_before != "absent" and kind_after == "absent":
                add_event(deleted_events, uri_lex, FileChangeType.Deleted)
            elif kind_before != kind_after:
                add_event(deleted_events, uri_lex, FileChangeType.Deleted)
                add_event(created_events, uri_lex, FileChangeType.Created)
            elif kind_after == "file":
                add_event(changed_events, uri_lex, FileChangeType.Changed)

        events = (*deleted_events, *created_events, *changed_events)
        return LanguageServerCodeEditor._FinalStateChanges(
            events=events,
            changed_uris=tuple(dict.fromkeys(event.uri for event in events)),
        )

    @staticmethod
    def _restore_file_bytes_if_changed(target_path: str, orig_bytes: bytes) -> None:
        """State-aware file restore: skips rewriting when current disk bytes already equal ``orig_bytes``."""
        try:
            if os.path.isfile(target_path) and not is_symlink_or_junction(target_path) and Path(target_path).read_bytes() == orig_bytes:
                return
        except OSError:
            pass
        write_bytes_atomic(target_path, orig_bytes, forbid_symlink=True)

    @classmethod
    def _collect_descendant_file_uris(cls, dir_path: str) -> list[str]:
        return [Path(p).as_uri() for p in cls._collect_descendant_file_paths_lexical(dir_path)]

    @staticmethod
    def _makedirs_journaled(target_dir: str, rollback_actions: list[Callable[[], None]]) -> None:
        """Creates missing parent directories top-down and journals removal of every directory actually created."""
        if not target_dir or os.path.isdir(target_dir):
            return
        missing: list[str] = []
        cur = os.path.abspath(target_dir)
        while cur and not os.path.lexists(cur):
            missing.append(cur)
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
        if cur and os.path.lexists(cur) and not os.path.isdir(cur):
            raise NotADirectoryError(f"Cannot create parent directory because ancestor is not a directory: {cur!r}")
        for d in reversed(missing):
            rollback_actions.append(lambda p=d: os.rmdir(p) if os.path.isdir(p) else None)
            os.mkdir(d)

    def _finalize_post_mutation_sync(
        self,
        lang_server: SolidLanguageServer,
        mutated_abs_paths: set[Path],
        dir_prefixes: list[str],
        final_changes: "LanguageServerCodeEditor._FinalStateChanges",
        *,
        poll_lock_held: bool = False,
        require_complete_workspace: bool = True,
    ) -> None:
        """
        Shared final-state synchronization sequence used on BOTH commit and rollback:
        1. Purge Serena raw/high-level symbol + diagnostic caches for all old/new paths.
        2. Publish ONE single `workspace/didChangeWatchedFiles` batch (`Deleted` before `Created` before `Changed`).
        3. Atomically update `LanguageServerFileChangeNotifier` polling baseline.
        4. Await ONE `sync_after_workspace_mutation` barrier.
        """
        ls_manager = getattr(self.project, "language_server_manager", None)
        servers_to_notify: list[SolidLanguageServer] = [lang_server]
        if ls_manager is not None and hasattr(ls_manager, "iter_running_language_servers"):
            for other_ls in ls_manager.iter_running_language_servers():
                if other_ls is not lang_server:
                    servers_to_notify.append(other_ls)

        changes: list[FileEvent] = [{"uri": event.uri, "type": event.change_type} for event in final_changes.events]
        watched_params: DidChangeWatchedFilesParams = {"changes": changes}
        changed_paths = [
            Path(PathUtils.uri_to_path(event.uri)) for event in final_changes.events if event.change_type == FileChangeType.Changed
        ]
        deleted_paths = [
            Path(PathUtils.uri_to_path(event.uri)) for event in final_changes.events if event.change_type == FileChangeType.Deleted
        ]

        for target_ls in servers_to_notify:
            if target_ls is lang_server:
                target_ls.invalidate_caches_for_paths(mutated_abs_paths, dir_prefixes)
                if changes and target_ls.is_running():
                    if isinstance(target_ls, SolidLanguageServer):
                        target_ls.notify_watched_files_changed(watched_params)
                    else:
                        target_ls.server.notify.did_change_watched_files(watched_params)
                continue

            try:
                target_ls.invalidate_caches_for_paths(mutated_abs_paths, dir_prefixes)
            except Exception:
                log.debug("Failed to invalidate caches on sibling LS %s", target_ls.ls_id, exc_info=True)
            if changes and target_ls.is_running():
                try:
                    if isinstance(target_ls, SolidLanguageServer):
                        target_ls.notify_watched_files_changed(watched_params)
                    else:
                        target_ls.server.notify.did_change_watched_files(watched_params)
                except Exception:
                    log.debug("Failed to send didChangeWatchedFiles to sibling LS %s", target_ls.ls_id, exc_info=True)
            if target_ls.is_running():
                for deleted_path in deleted_paths:
                    try:
                        target_ls.close_workspace_activation_buffer_for_path(deleted_path)
                    except Exception:
                        log.debug("Failed to close activation buffer on sibling LS for %s", deleted_path, exc_info=True)
                for changed_path in changed_paths:
                    try:
                        try:
                            target_ls.resync_open_buffer_for_path(changed_path, force=True)
                        except TypeError:
                            target_ls.resync_open_buffer_for_path(changed_path)
                    except Exception:
                        log.debug("Failed to resync open buffer on sibling LS for %s", changed_path, exc_info=True)

        if ls_manager is not None and hasattr(ls_manager, "update_file_change_baseline"):
            if poll_lock_held:
                try:
                    ls_manager.update_file_change_baseline(list(mutated_abs_paths), _poll_lock_held=True)
                except TypeError:
                    ls_manager.update_file_change_baseline(list(mutated_abs_paths))
            else:
                ls_manager.update_file_change_baseline(list(mutated_abs_paths))

        with request_cancellation_scope(None):
            if require_complete_workspace:
                sync_res = lang_server.sync_after_workspace_mutation(list(final_changes.changed_uris))
            else:
                try:
                    sync_res = lang_server.sync_after_workspace_mutation(
                        list(final_changes.changed_uris),
                        require_complete_workspace=False,
                    )
                except TypeError:
                    sync_res = lang_server.sync_after_workspace_mutation(list(final_changes.changed_uris))
        if isinstance(sync_res, MutationSyncFailure):
            raise CommittedSyncFailedError(
                executed_operations=[],
                failed_uris=list(sync_res.failed_uris),
                reason=sync_res.describe(),
            )

    @dataclass(frozen=True)
    class _WorkspaceEditSimulationResult:
        """Virtual-filesystem result of preflighting an ordered list of workspace edit operations."""

        sim_state: dict[str, tuple[Literal["absent", "file", "dir"], bytes | None, bool]]
        initial_disk_bytes: dict[str, tuple[str, bytes]]
        display_paths_by_norm: dict[str, str]
        required_existing_file_norms: set[str]
        affected_abs_paths: tuple[str, ...]
        has_non_text_ops: bool

    def _simulate_workspace_edit_ops(
        self,
        ops: list["_ParsedTextDocumentEdit | _ParsedDeleteFile | _ParsedRenameFile | _ParsedCreateFile"],
        allowed_roots: list[str],
        *,
        strip_bom_policy: bool,
        preserve_uniform_eol: bool = False,
    ) -> "LanguageServerCodeEditor._WorkspaceEditSimulationResult":
        """
        Simulate ordered workspace edit operations against an in-memory virtual filesystem
        without mutating disk, validating every path and text edit while recording pre-edit
        file bytes and final simulated contents.
        """
        # norm_key -> (kind, bytes_if_file_else_None, is_from_disk_untouched)
        sim_state: dict[str, tuple[Literal["absent", "file", "dir"], bytes | None, bool]] = {}
        materialized_disk_dirs: set[str] = set()
        required_existing_file_norms: set[str] = set()
        initial_disk_bytes: dict[str, tuple[str, bytes]] = {}
        display_paths_by_norm: dict[str, str] = {}
        affected_abs_paths: list[str] = []
        affected_norms: set[str] = set()
        has_non_text_ops = False

        def _sim_norm(abs_path: str) -> str:
            return self._path_identity_key(abs_path)

        def _record_affected(abs_path: str) -> None:
            norm = _sim_norm(abs_path)
            if norm not in display_paths_by_norm:
                display_paths_by_norm[norm] = os.path.abspath(abs_path)
            if norm not in affected_norms:
                affected_norms.add(norm)
                affected_abs_paths.append(os.path.abspath(abs_path))

        def _record_initial_disk_file(abs_path: str, raw: bytes) -> None:
            norm = _sim_norm(abs_path)
            if norm not in initial_disk_bytes:
                initial_disk_bytes[norm] = (os.path.realpath(abs_path), raw)
            if norm not in display_paths_by_norm:
                display_paths_by_norm[norm] = os.path.abspath(abs_path)

        def _sim_materialize_dir_from_disk(dir_abs: str) -> None:
            dir_norm = _sim_norm(dir_abs)
            if dir_norm in materialized_disk_dirs:
                return
            materialized_disk_dirs.add(dir_norm)
            if not os.path.isdir(dir_abs) or is_symlink_or_junction(dir_abs):
                return
            if dir_norm not in sim_state:
                sim_state[dir_norm] = ("dir", None, True)

            def _raise_err(err: OSError) -> None:
                raise err

            for walk_root, walk_dirs, walk_files in os.walk(dir_abs, followlinks=False, onerror=_raise_err):
                symlink_dirs = [d for d in walk_dirs if is_symlink_or_junction(os.path.join(walk_root, d))]
                walk_dirs[:] = [d for d in walk_dirs if not is_symlink_or_junction(os.path.join(walk_root, d))]
                root_real = os.path.realpath(walk_root)
                root_norm = _sim_norm(walk_root)
                if root_norm not in sim_state:
                    sim_state[root_norm] = ("dir", None, True)
                materialized_disk_dirs.add(root_norm)
                for dname in walk_dirs:
                    d_abs = os.path.join(walk_root, dname)
                    d_norm = _sim_norm(d_abs)
                    if d_norm not in sim_state:
                        sim_state[d_norm] = ("dir", None, True)
                for dname in symlink_dirs:
                    # Keep symlinked subdirs under the parent's resolved path without following the link
                    # so non-recursive DeleteFile detects non-empty dirs and external targets are untouched.
                    d_link_norm = os.path.normcase(os.path.join(root_real, dname))
                    if d_link_norm not in sim_state:
                        sim_state[d_link_norm] = ("file", None, True)
                for fname in sorted(walk_files):
                    f_abs = os.path.join(walk_root, fname)
                    if is_symlink_or_junction(f_abs):
                        f_link_norm = os.path.normcase(os.path.join(root_real, fname))
                        if f_link_norm not in sim_state:
                            sim_state[f_link_norm] = ("file", None, True)
                        continue
                    f_norm = _sim_norm(f_abs)
                    if f_norm not in sim_state:
                        if os.path.isfile(f_abs):
                            raw_bytes = Path(f_abs).read_bytes()
                            _record_initial_disk_file(f_abs, raw_bytes)
                            sim_state[f_norm] = ("file", raw_bytes, True)
                        else:
                            sim_state[f_norm] = ("file", None, True)

        def _sim_get(abs_path: str) -> tuple[Literal["absent", "file", "dir"], bytes | None, bool]:
            norm = _sim_norm(abs_path)
            if norm in sim_state:
                return sim_state[norm]
            # Check if any ancestor was deleted/overwritten in simulation without re-creating this path
            cur = os.path.dirname(os.path.abspath(abs_path))
            while cur:
                cur_norm = _sim_norm(cur)
                cur_entry = sim_state.get(cur_norm)
                if cur_entry is not None and cur_entry[0] != "dir":
                    return ("absent", None, False)
                if cur_norm in materialized_disk_dirs:
                    # Ancestor was fully materialized from disk; absence from sim_state means absent!
                    return ("absent", None, False)
                parent = os.path.dirname(cur)
                if parent == cur:
                    break
                cur = parent
            if not os.path.lexists(abs_path):
                return ("absent", None, False)
            if os.path.isdir(abs_path) and not is_symlink_or_junction(abs_path):
                entry: tuple[Literal["absent", "file", "dir"], bytes | None, bool] = ("dir", None, True)
                sim_state[norm] = entry
                return entry
            raw = Path(abs_path).read_bytes() if (not is_symlink_or_junction(abs_path) and os.path.isfile(abs_path)) else None
            if raw is not None:
                _record_initial_disk_file(abs_path, raw)
            entry = ("file", raw, True)
            sim_state[norm] = entry
            return entry

        def _sim_ensure_parent_dirs(abs_path: str) -> None:
            ancestors: list[str] = []
            cur = os.path.dirname(os.path.abspath(abs_path))
            while cur:
                ancestors.append(cur)
                parent = os.path.dirname(cur)
                if parent == cur:
                    break
                cur = parent
            for anc in reversed(ancestors):
                anc_kind, _, _ = _sim_get(anc)
                if anc_kind == "file":
                    raise NotADirectoryError(f"Cannot create parent directory because ancestor is a file: {anc!r}")
                if anc_kind == "absent":
                    sim_state[_sim_norm(anc)] = ("dir", None, False)

        def _sim_delete_tree(abs_path: str, *, record_required_hashes: bool) -> None:
            _sim_materialize_dir_from_disk(abs_path)
            norm = _sim_norm(abs_path)
            pfx = norm.rstrip(os.sep) + os.sep
            for k in list(sim_state.keys()):
                if k == norm or k.startswith(pfx):
                    k_kind, k_bytes, k_from_disk = sim_state[k]
                    if record_required_hashes and k_kind == "file" and k_from_disk and k_bytes is not None:
                        required_existing_file_norms.add(k)
                    sim_state[k] = ("absent", None, False)
            materialized_disk_dirs.add(norm)

        for op in ops:
            if isinstance(op, self._ParsedTextDocumentEdit):
                self._validate_and_canonicalize_path(op.abs_path, allowed_roots, forbid_symlink=True)
                norm = _sim_norm(op.abs_path)
                kind, cur_bytes, from_disk = _sim_get(op.abs_path)
                if kind != "file" or cur_bytes is None:
                    raise FileNotFoundError(f"TextDocumentEdit target does not exist: {op.abs_path!r}")
                if from_disk:
                    required_existing_file_norms.add(norm)
                edits_to_apply = (
                    self._normalize_edits_for_eol(op.edits, target_eol=self._detect_uniform_eol(cur_bytes))
                    if preserve_uniform_eol
                    else op.edits
                )
                updated_bytes = self._apply_text_edits_to_raw_bytes(cur_bytes, edits_to_apply, strip_utf8_bom=strip_bom_policy)
                sim_state[norm] = ("file", updated_bytes, False)
                _record_affected(op.abs_path)

            elif isinstance(op, self._ParsedDeleteFile):
                has_non_text_ops = True
                self._validate_and_canonicalize_path(op.abs_path, allowed_roots, forbid_root_itself=True, forbid_symlink=True)
                norm = _sim_norm(op.abs_path)
                kind, cur_bytes, from_disk = _sim_get(op.abs_path)
                if kind == "absent":
                    if op.ignore_if_not_exists:
                        continue
                    raise FileNotFoundError(f"DeleteFile target does not exist: {op.abs_path!r}")
                _record_affected(op.abs_path)
                if kind == "dir":
                    _sim_materialize_dir_from_disk(op.abs_path)
                    pfx = norm.rstrip(os.sep) + os.sep
                    if not op.recursive:
                        remaining_child = next(
                            (k for k, v in sim_state.items() if k.startswith(pfx) and v[0] != "absent"),
                            None,
                        )
                        if remaining_child is not None:
                            raise OSError(
                                f"Refusing non-recursive DeleteFile on non-empty directory {op.abs_path!r} "
                                f"(remaining entry: {remaining_child!r})"
                            )
                        sim_state[norm] = ("absent", None, False)
                    else:
                        _sim_delete_tree(op.abs_path, record_required_hashes=True)
                else:
                    if from_disk and cur_bytes is not None:
                        required_existing_file_norms.add(norm)
                    sim_state[norm] = ("absent", None, False)

            elif isinstance(op, self._ParsedRenameFile):
                has_non_text_ops = True
                old_canonical = self._validate_and_canonicalize_path(
                    op.old_abs_path, allowed_roots, forbid_root_itself=True, forbid_symlink=True
                )
                new_canonical = self._validate_and_canonicalize_path(
                    op.new_abs_path, allowed_roots, forbid_root_itself=True, forbid_symlink=True
                )
                old_norm = _sim_norm(old_canonical)
                new_norm = _sim_norm(new_canonical)
                old_kind, old_bytes, old_from_disk = _sim_get(old_canonical)
                if old_kind == "absent":
                    raise FileNotFoundError(f"RenameFile source does not exist: {op.old_abs_path!r}")
                old_drive, old_tail = os.path.splitdrive(old_canonical)
                new_drive, new_tail = os.path.splitdrive(new_canonical)
                if old_drive.upper() == new_drive.upper() and old_tail == new_tail:
                    continue
                if (
                    os.path.lexists(old_canonical)
                    and os.path.lexists(new_canonical)
                    and os.path.samefile(old_canonical, new_canonical)
                    and os.path.basename(old_canonical) == os.path.basename(new_canonical)
                    and os.path.samefile(os.path.dirname(old_canonical), os.path.dirname(new_canonical))
                ):
                    continue
                is_same_file_case_only = old_norm == new_norm or (
                    os.path.lexists(old_canonical)
                    and os.path.lexists(new_canonical)
                    and os.path.samefile(old_canonical, new_canonical)
                    and os.path.samefile(os.path.dirname(old_canonical), os.path.dirname(new_canonical))
                    and os.path.basename(old_canonical).casefold() == os.path.basename(new_canonical).casefold()
                )
                if is_same_file_case_only:
                    _record_affected(old_canonical)
                    _record_affected(new_canonical)
                    if old_kind == "file" and old_from_disk and old_bytes is not None:
                        required_existing_file_norms.add(old_norm)
                    elif old_kind == "dir":
                        _sim_materialize_dir_from_disk(old_canonical)
                        old_pfx = old_norm.rstrip(os.sep) + os.sep
                        for k, (k_kind, k_bytes, k_from_disk) in sim_state.items():
                            if k.startswith(old_pfx) and k_kind == "file" and k_from_disk and k_bytes is not None:
                                required_existing_file_norms.add(k)
                    if old_norm != new_norm:
                        if old_kind == "dir":
                            old_pfx = old_norm.rstrip(os.sep) + os.sep
                            new_pfx = new_norm.rstrip(os.sep) + os.sep
                            moved_case: list[tuple[str, tuple[Literal["absent", "file", "dir"], bytes | None, bool]]] = []
                            for k in list(sim_state.keys()):
                                if k == old_norm or k.startswith(old_pfx):
                                    k_kind, k_bytes, _k_from_disk = sim_state[k]
                                    if k_kind != "absent":
                                        rel = k[len(old_pfx) :] if k.startswith(old_pfx) else ""
                                        dest_k = new_norm if k == old_norm else (new_pfx + rel)
                                        moved_case.append((dest_k, (k_kind, k_bytes, False)))
                                        if dest_k not in display_paths_by_norm:
                                            display_paths_by_norm[dest_k] = (
                                                new_canonical if k == old_norm else os.path.join(new_canonical, rel)
                                            )
                                    sim_state[k] = ("absent", None, False)
                            materialized_disk_dirs.add(old_norm)
                            materialized_disk_dirs.add(new_norm)
                            for dest_k, dest_val in moved_case:
                                sim_state[dest_k] = dest_val
                        else:
                            sim_state[old_norm] = ("absent", None, False)
                            sim_state[new_norm] = ("file", old_bytes, False)
                    continue

                if old_kind == "dir" and new_norm.startswith(old_norm.rstrip(os.sep) + os.sep):
                    raise OSError(f"Cannot rename directory {old_canonical!r} into its own descendant {new_canonical!r}")
                if old_norm.startswith(new_norm.rstrip(os.sep) + os.sep):
                    raise OSError(f"Cannot rename descendant {old_canonical!r} into its own ancestor {new_canonical!r}")

                new_kind, new_bytes, new_from_disk = _sim_get(new_canonical)
                if new_kind != "absent":
                    if op.ignore_if_exists and not op.overwrite:
                        # Exact execution parity: skip rename completely without deleting source!
                        continue
                    if not op.overwrite:
                        raise FileExistsError(f"RenameFile destination already exists: {op.new_abs_path!r}")
                    if new_kind == "dir":
                        _sim_delete_tree(new_canonical, record_required_hashes=True)
                    else:
                        if new_from_disk and new_bytes is not None:
                            required_existing_file_norms.add(new_norm)
                        sim_state[new_norm] = ("absent", None, False)

                _record_affected(old_canonical)
                _record_affected(new_canonical)
                _sim_ensure_parent_dirs(new_canonical)
                if old_kind == "dir":
                    _sim_materialize_dir_from_disk(old_canonical)
                    old_pfx = old_norm.rstrip(os.sep) + os.sep
                    new_pfx = new_norm.rstrip(os.sep) + os.sep
                    moved_entries: list[tuple[str, tuple[Literal["absent", "file", "dir"], bytes | None, bool]]] = []
                    for k in list(sim_state.keys()):
                        if k == old_norm or k.startswith(old_pfx):
                            k_kind, k_bytes, k_from_disk = sim_state[k]
                            if k_kind == "file" and k_from_disk and k_bytes is not None:
                                required_existing_file_norms.add(k)
                            if k_kind != "absent":
                                rel = k[len(old_pfx) :] if k.startswith(old_pfx) else ""
                                dest_k = new_norm if k == old_norm else (new_pfx + rel)
                                moved_entries.append((dest_k, (k_kind, k_bytes, False)))
                                if dest_k not in display_paths_by_norm:
                                    display_paths_by_norm[dest_k] = new_canonical if k == old_norm else os.path.join(new_canonical, rel)
                            sim_state[k] = ("absent", None, False)
                    materialized_disk_dirs.add(old_norm)
                    materialized_disk_dirs.add(new_norm)
                    for dest_k, dest_val in moved_entries:
                        sim_state[dest_k] = dest_val
                else:
                    if old_from_disk and old_bytes is not None:
                        required_existing_file_norms.add(old_norm)
                    sim_state[old_norm] = ("absent", None, False)
                    sim_state[new_norm] = ("file", old_bytes, False)

            elif isinstance(op, self._ParsedCreateFile):
                has_non_text_ops = True
                self._validate_and_canonicalize_path(op.abs_path, allowed_roots, forbid_root_itself=True, forbid_symlink=True)
                norm = _sim_norm(op.abs_path)
                kind, cur_bytes, from_disk = _sim_get(op.abs_path)
                if kind != "absent":
                    if kind == "dir":
                        raise IsADirectoryError(f"CreateFile destination is an existing directory: {op.abs_path!r}")
                    if op.ignore_if_exists and not op.overwrite:
                        continue
                    if not op.overwrite:
                        raise FileExistsError(f"CreateFile destination already exists: {op.abs_path!r}")
                    if from_disk and cur_bytes is not None:
                        required_existing_file_norms.add(norm)
                _record_affected(op.abs_path)
                _sim_ensure_parent_dirs(op.abs_path)
                sim_state[norm] = ("file", b"", False)

        return self._WorkspaceEditSimulationResult(
            sim_state=sim_state,
            initial_disk_bytes=initial_disk_bytes,
            display_paths_by_norm=display_paths_by_norm,
            required_existing_file_norms=required_existing_file_norms,
            affected_abs_paths=tuple(affected_abs_paths),
            has_non_text_ops=has_non_text_ops,
        )

    def _apply_workspace_edit_plan(
        self,
        lang_server: SolidLanguageServer,
        plan: WorkspaceEditPlan,
        *,
        preserve_uniform_eol: bool = False,
        strip_bom_policy: bool | None = None,
    ) -> "LanguageServerCodeEditor.WorkspaceEditApplyResult":
        """
        Applies a typed :class:`WorkspaceEditPlan` transactionally under
        ``transaction_lock -> _poll_lock -> buffer_reservation_lock``, implementing the
        server-side freshness check, full pre-write touched-file SHA-256
        verification (with rename identity propagation), BaseException-safe mutation primitives
        and case-only renames, exact initial-vs-final rollback event derivation, persistent
        exclusion of surviving staging backups, and distinct :class:`CommittedSyncFailedError`
        reporting.
        """
        # isolate mutable edits and hashes so the transaction executes exactly what it validates
        if isinstance(plan, MutationPlan):
            plan = deepcopy(plan)
            lang_server.admit_mutation_plan(plan)
        allowed_roots = self._get_allowed_roots(lang_server)
        if isinstance(plan, MutationPlan):
            ops = self._resolve_mutation_operations(plan.operations, allowed_roots)
        else:
            ops = self._parse_workspace_edit_ops(plan.workspace_edit, allowed_roots)
        if not ops:
            return self.WorkspaceEditApplyResult()

        # Reserve prefixes for EVERY RenameFile old/new path and EVERY recursive or existing-dir
        # DeleteFile regardless of initial existence/type so chained directory ops (A->B, B->C)
        # never leave destination descendants unreserved or evade require_no_open_buffers.
        exact_paths: list[str] = []
        dir_prefixes: list[str] = []
        for op in ops:
            if isinstance(op, self._ParsedTextDocumentEdit | self._ParsedCreateFile):
                exact_paths.append(op.abs_path)
            elif isinstance(op, self._ParsedDeleteFile):
                exact_paths.append(op.abs_path)
                if op.recursive or (os.path.isdir(op.abs_path) and not is_symlink_or_junction(op.abs_path)):
                    dir_prefixes.append(op.abs_path)
            elif isinstance(op, self._ParsedRenameFile):
                exact_paths.append(op.old_abs_path)
                exact_paths.append(op.new_abs_path)
                dir_prefixes.append(op.old_abs_path)
                dir_prefixes.append(op.new_abs_path)

        tx_lock = lang_server._ensure_reservation_state()[0]
        ls_manager = getattr(self.project, "language_server_manager", None)
        if ls_manager is not None and hasattr(ls_manager, "hold_file_change_poll_lock"):
            has_poll_lock_ctx = True
            poll_lock_ctx = ls_manager.hold_file_change_poll_lock()
        else:
            has_poll_lock_ctx = False
            poll_lock_ctx = nullcontext()

        # Strict lock acquisition order: transaction_lock -> _poll_lock -> buffer_reservation_lock
        with tx_lock, poll_lock_ctx, lang_server.reserve_paths(exact_paths, dir_prefixes, require_no_open_buffers=True) as tx_token:
            # 1. Server-side freshness check (`validate_plan_freshness`) and optional pre-write SHA-256 verification
            expected_hashes_by_norm: dict[str, str] | None = None
            expected_paths_by_norm: dict[str, str] = {}
            if isinstance(plan, MutationPlan):
                freshness = lang_server.validate_plan_freshness(plan)
                if isinstance(freshness, StalePlan):
                    raise ValueError(f"Mutation plan is stale and was not applied: {freshness.describe()}")

                expected_hashes_by_norm = {}
                for touched_uri, expected_sha in plan.plan_token.resources.file_hashes.items():
                    touched_abs = self._validate_and_resolve_uri(touched_uri, allowed_roots, forbid_symlink=True)
                    norm = self._path_identity_key(touched_abs)
                    if norm in expected_hashes_by_norm and expected_hashes_by_norm[norm] != expected_sha:
                        raise ValueError(
                            f"Pre-write verification failed: conflicting expected SHA-256 hashes provided for {touched_abs!r}."
                        )
                    expected_hashes_by_norm[norm] = expected_sha
                    expected_paths_by_norm[norm] = touched_abs
            elif plan.expected_file_hashes is not None:
                expected_hashes_by_norm = {}
                for touched_uri, expected_sha in plan.expected_file_hashes:
                    touched_abs = self._validate_and_resolve_uri(touched_uri, allowed_roots, forbid_symlink=True)
                    norm = self._path_identity_key(touched_abs)
                    if norm in expected_hashes_by_norm and expected_hashes_by_norm[norm] != expected_sha:
                        raise ValueError(
                            f"Pre-write verification failed: conflicting expected SHA-256 hashes provided for {touched_abs!r}."
                        )
                    expected_hashes_by_norm[norm] = expected_sha
                    expected_paths_by_norm[norm] = touched_abs

            if strip_bom_policy is None:
                strip_bom_policy = bool(
                    lang_server.strips_utf8_bom_in_document_positions()
                    if hasattr(lang_server, "strips_utf8_bom_in_document_positions")
                    else False
                )

            # 2. Faithful ordered preflight simulation BEFORE mutating any byte on disk.
            sim_result = self._simulate_workspace_edit_ops(
                ops,
                allowed_roots,
                strip_bom_policy=strip_bom_policy,
                preserve_uniform_eol=preserve_uniform_eol,
            )

            # Enforce complete resource-inventory coverage and pre-write hash verification
            # BEFORE modifying any byte on disk for EVERY hash-bound plan (including MutationPlan).
            if expected_hashes_by_norm is not None:
                missing_hashes = sim_result.required_existing_file_norms - set(expected_hashes_by_norm.keys())
                if missing_hashes:
                    raise ValueError(
                        f"Pre-write verification failed: planToken.resources.files is missing {len(missing_hashes)} touched file(s)."
                    )
                for norm, expected_sha in expected_hashes_by_norm.items():
                    if norm in sim_result.initial_disk_bytes:
                        actual_bytes = sim_result.initial_disk_bytes[norm][1]
                    else:
                        path_to_check = expected_paths_by_norm[norm]
                        if not os.path.isfile(path_to_check) or is_symlink_or_junction(path_to_check):
                            raise ValueError(f"Pre-write verification failed: expected file {path_to_check!r} no longer exists on disk.")
                        actual_bytes = Path(path_to_check).read_bytes()
                    if hashlib.sha256(actual_bytes).hexdigest() != expected_sha:
                        raise ValueError(
                            f"Pre-write content hash mismatch for {expected_paths_by_norm[norm]!r}; "
                            "file changed externally, aborting without modifying disk."
                        )

            # Active expected-current SHA-256 map: every mutation verifies against the current expected
            # digest (never suppressing later checks) and updates the expected digest after transaction-
            # owned writes, creates, deletes, and renames (including directory descendants).
            current_expected_hashes: dict[str, str] | None = dict(expected_hashes_by_norm) if expected_hashes_by_norm is not None else None

            def _verify_file_bytes(abs_path: str, raw_bytes: bytes) -> str:
                actual_sha = hashlib.sha256(raw_bytes).hexdigest()
                if current_expected_hashes is None:
                    return actual_sha
                norm = self._path_identity_key(abs_path)
                expected_sha = current_expected_hashes.get(norm)
                if expected_sha is None:
                    raise ValueError(f"Pre-write verification failed: no expected SHA-256 hash recorded for {abs_path!r}.")
                if actual_sha != expected_sha:
                    raise ValueError(
                        f"Pre-write content hash mismatch for {abs_path!r}; file changed externally, aborting without modifying disk."
                    )
                return actual_sha

            def _set_expected_hash(abs_path: str, sha_hex: str) -> None:
                if current_expected_hashes is None:
                    return
                current_expected_hashes[self._path_identity_key(abs_path)] = sha_hex

            def _clear_expected_hash(abs_path: str, *, is_dir: bool = False) -> None:
                if current_expected_hashes is None:
                    return
                norm = self._path_identity_key(abs_path)
                current_expected_hashes.pop(norm, None)
                if is_dir:
                    pfx = norm.rstrip(os.sep) + os.sep
                    for k in [key for key in current_expected_hashes if key.startswith(pfx)]:
                        current_expected_hashes.pop(k, None)

            # 3. Execute disk mutations sequentially with BaseException-safe pre-installed rollback
            #    primitives & exact per-path initial-state snapshots (for BOTH commit and rollback events).
            rollback_actions: list[Callable[[], None]] = []
            # (backup_dir_raw, normalized_reserved_prefix_key) cleaned up ONLY after commit or successful restore
            commit_cleanup_backups: list[tuple[str, str | tuple[str, ...]]] = []
            # (raw_path, normalized_reserved_prefix_key) for every dynamic reservation; promoted to persistent
            # exclusion if the backing staging path still exists on disk when the transaction exits!
            dynamic_reserved_entries: list[tuple[str, str | tuple[str, ...]]] = []
            executed_ops_desc: list[str] = []
            mutated_abs_paths: set[Path] = set()
            # exact lexical abs_path -> (lexical_abs_path, initial_kind) for exact initial-vs-final event derivation
            initial_path_state: dict[str, tuple[str, Literal["absent", "file", "dir"]]] = {}

            def _record_initial_path(abs_path: str, *, preserve_basename: bool = False) -> str:
                lex = self._resolve_actual_on_disk_casing(abs_path, preserve_basename=preserve_basename)
                if lex not in initial_path_state:
                    initial_path_state[lex] = (lex, self._exact_case_path_kind(lex))
                return lex

            def _make_dir_restore_action(
                backup_dir: str,
                backup_target: str,
                dst_path: str,
                res_prefix: str | tuple[str, ...],
            ) -> Callable[[], None]:
                def _restore() -> None:
                    if os.path.lexists(backup_target):
                        try:
                            self._rename_with_retry(backup_target, dst_path)
                        except BaseException as err:
                            # Keep surviving backup permanently excluded from polling so duplicate sources are never indexed
                            lang_server.add_persistent_excluded_prefix(backup_dir)
                            raise OSError(
                                f"Failed to restore backup for {dst_path!r} (backup preserved at {backup_target!r}): {err}"
                            ) from err
                    if os.path.lexists(backup_dir):
                        try:
                            shutil.rmtree(backup_dir)
                        except BaseException as rm_err:
                            lang_server.add_persistent_excluded_prefix(backup_dir)
                            raise OSError(f"Restored {dst_path!r} but failed to remove staging dir {backup_dir!r}: {rm_err}") from rm_err
                    lang_server.remove_reserved_prefix(tx_token, res_prefix)

                return _restore

            def _stage_dir_for_rollback_and_journal(dir_abs: str) -> None:
                backup_parent = os.path.dirname(dir_abs) or "."
                backup_dir = tempfile.mkdtemp(prefix=".serena_rollback_", dir=backup_parent)
                res_prefix = lang_server.add_reserved_prefix(tx_token, backup_dir)
                dynamic_reserved_entries.append((backup_dir, res_prefix))
                backup_target = os.path.join(backup_dir, os.path.basename(dir_abs))
                # Install state-aware rollback action BEFORE performing the rename so BaseException
                # at any point after the syscall is guaranteed to restore `dir_abs`.
                rollback_actions.append(_make_dir_restore_action(backup_dir, backup_target, dir_abs, res_prefix))
                commit_cleanup_backups.append((backup_dir, res_prefix))
                self._rename_with_retry(dir_abs, backup_target)

            try:
                for op in ops:
                    if isinstance(op, self._ParsedTextDocumentEdit):
                        target_path = self._validate_and_canonicalize_path(op.abs_path, allowed_roots, forbid_symlink=True)
                        target_path = _record_initial_path(target_path)
                        orig_bytes = Path(target_path).read_bytes()
                        _verify_file_bytes(target_path, orig_bytes)
                        edits_to_apply = (
                            self._normalize_edits_for_eol(op.edits, target_eol=self._detect_uniform_eol(orig_bytes))
                            if preserve_uniform_eol
                            else op.edits
                        )
                        new_bytes = self._apply_text_edits_to_raw_bytes(orig_bytes, edits_to_apply, strip_utf8_bom=strip_bom_policy)
                        # Install state-aware rollback BEFORE atomic write (immune to BaseException after syscall,
                        # and skips no-op rewrite if the write failed before modifying disk).
                        rollback_actions.append(lambda p=target_path, b=orig_bytes: self._restore_file_bytes_if_changed(p, b))
                        write_bytes_atomic(target_path, new_bytes, forbid_symlink=True)
                        _set_expected_hash(target_path, hashlib.sha256(new_bytes).hexdigest())
                        mutated_abs_paths.add(Path(target_path))
                        executed_ops_desc.append(f"edit:{target_path}")

                    elif isinstance(op, self._ParsedDeleteFile):
                        target_path = self._validate_and_canonicalize_path(
                            op.abs_path, allowed_roots, forbid_root_itself=True, forbid_symlink=True
                        )
                        if not os.path.lexists(target_path):
                            if op.ignore_if_not_exists:
                                continue
                            raise FileNotFoundError(f"DeleteFile target does not exist: {target_path!r}")
                        if is_symlink_or_junction(target_path):
                            raise ValueError(f"Refusing to delete symbolic link: {target_path!r}")

                        if os.path.isdir(target_path):
                            desc_paths = self._collect_descendant_file_paths_lexical(target_path)
                            for dp in desc_paths:
                                if not is_symlink_or_junction(dp) and os.path.isfile(dp):
                                    _verify_file_bytes(dp, Path(dp).read_bytes())
                            for dp in desc_paths:
                                _record_initial_path(dp)
                            target_path = _record_initial_path(target_path)
                            if op.recursive:
                                _stage_dir_for_rollback_and_journal(target_path)
                            else:
                                rollback_actions.append(
                                    lambda p=target_path: os.makedirs(p, exist_ok=True) if not os.path.lexists(p) else None
                                )
                                os.rmdir(target_path)
                            _clear_expected_hash(target_path, is_dir=True)
                            mutated_abs_paths.add(Path(target_path))
                            executed_ops_desc.append(f"delete_dir:{target_path}")
                        else:
                            orig_bytes = Path(target_path).read_bytes()
                            _verify_file_bytes(target_path, orig_bytes)
                            target_path = _record_initial_path(target_path)
                            rollback_actions.append(
                                lambda p=target_path, b=orig_bytes: write_bytes_atomic(p, b, forbid_symlink=True)
                                if not os.path.lexists(p)
                                else None
                            )
                            os.unlink(target_path)
                            _clear_expected_hash(target_path)
                            mutated_abs_paths.add(Path(target_path))
                            executed_ops_desc.append(f"delete:{target_path}")

                    elif isinstance(op, self._ParsedRenameFile):
                        old_path = self._validate_and_canonicalize_path(
                            op.old_abs_path, allowed_roots, forbid_root_itself=True, forbid_symlink=True
                        )
                        new_path = self._validate_and_canonicalize_path(
                            op.new_abs_path, allowed_roots, forbid_root_itself=True, forbid_symlink=True
                        )
                        if not os.path.lexists(old_path):
                            raise FileNotFoundError(f"RenameFile source does not exist: {old_path!r}")

                        # Detect identical lexical old/new URIs BEFORE source-casing resolution so
                        # `RenameFile(foo.m -> foo.m)` on Windows with disk casing `Foo.m` is a true no-op.
                        old_drive, old_tail = os.path.splitdrive(old_path)
                        new_drive, new_tail = os.path.splitdrive(new_path)
                        if old_drive.upper() == new_drive.upper() and old_tail == new_tail:
                            continue
                        if (
                            os.path.lexists(new_path)
                            and os.path.samefile(old_path, new_path)
                            and os.path.basename(old_path) == os.path.basename(new_path)
                            and os.path.samefile(os.path.dirname(old_path), os.path.dirname(new_path))
                        ):
                            continue

                        # Detect exact no-op & Windows case-only rename BEFORE overwrite handling
                        old_path = self._resolve_actual_on_disk_casing(old_path, preserve_basename=False)
                        new_path_target = self._resolve_actual_on_disk_casing(new_path, preserve_basename=True)
                        is_same_file = os.path.lexists(new_path_target) and os.path.samefile(old_path, new_path_target)
                        if is_same_file:
                            old_parent, old_base = os.path.dirname(old_path), os.path.basename(old_path)
                            new_parent, new_base = os.path.dirname(new_path_target), os.path.basename(new_path_target)
                            if os.path.samefile(old_parent, new_parent) and old_base == new_base:
                                continue
                            if (
                                os.path.samefile(old_parent, new_parent)
                                and old_base.casefold() == new_base.casefold()
                                and not is_symlink_or_junction(old_path)
                                and not is_symlink_or_junction(new_path_target)
                            ):
                                new_path = new_path_target
                                is_dir_rename = os.path.isdir(old_path)
                                old_desc_paths = self._collect_descendant_file_paths_lexical(old_path) if is_dir_rename else []
                                verified_file_sha: str | None = None
                                verified_desc_shas: list[tuple[str, str]] = []
                                if not is_dir_rename and os.path.isfile(old_path):
                                    verified_file_sha = _verify_file_bytes(old_path, Path(old_path).read_bytes())
                                elif is_dir_rename:
                                    for dp in old_desc_paths:
                                        if not is_symlink_or_junction(dp) and os.path.isfile(dp):
                                            dp_sha = _verify_file_bytes(dp, Path(dp).read_bytes())
                                            verified_desc_shas.append((os.path.relpath(dp, old_path), dp_sha))

                                _record_initial_path(old_path, preserve_basename=True)
                                _record_initial_path(new_path, preserve_basename=True)
                                if is_dir_rename:
                                    for dp in old_desc_paths:
                                        dp_actual = self._resolve_actual_on_disk_casing(dp)
                                        if dp_actual not in initial_path_state:
                                            initial_path_state[dp_actual] = (dp_actual, self._exact_case_path_kind(dp_actual))
                                        rel_dp = os.path.relpath(dp_actual, old_path)
                                        dest_dp = os.path.join(new_path, rel_dp)
                                        if dest_dp not in initial_path_state:
                                            initial_path_state[dest_dp] = (dest_dp, self._exact_case_path_kind(dest_dp))

                                tmp_sibling = os.path.join(old_parent, f".serena_caserename_{uuid.uuid4().hex}_{new_base}")
                                tmp_prefix = lang_server.add_reserved_prefix(tx_token, tmp_sibling)
                                dynamic_reserved_entries.append((tmp_sibling, tmp_prefix))
                                step2_state = {"attempted": False}

                                # Pre-install BaseException-safe state-aware rollback BEFORE the first rename.
                                # `step2_state["attempted"]` is set BEFORE step 2 syscall so an interrupt
                                # right after step 2 completes still detects `dest` on disk and restores `orig`.
                                def _rollback_case_only(
                                    orig: str = old_path,
                                    dest: str = new_path,
                                    tmp: str = tmp_sibling,
                                    t_pfx: str | tuple[str, ...] = tmp_prefix,
                                    parent: str = old_parent,
                                    state: dict[str, bool] = step2_state,
                                ) -> None:
                                    if os.path.lexists(tmp):
                                        try:
                                            self._rename_with_retry(tmp, orig)
                                        except BaseException as err:
                                            lang_server.add_persistent_excluded_prefix(tmp)
                                            raise OSError(
                                                f"Failed to restore case-only rename source {orig!r} from {tmp!r}: {err}"
                                            ) from err
                                        if not os.path.lexists(tmp):
                                            lang_server.remove_reserved_prefix(tx_token, t_pfx)
                                        return
                                    if state["attempted"] and self._exact_case_lexists(dest) and not self._exact_case_lexists(orig):
                                        undo_tmp = os.path.join(parent, f".serena_caseundo_{uuid.uuid4().hex}_{os.path.basename(orig)}")
                                        undo_pfx = lang_server.add_reserved_prefix(tx_token, undo_tmp)
                                        dynamic_reserved_entries.append((undo_tmp, undo_pfx))
                                        try:
                                            self._rename_with_retry(dest, undo_tmp)
                                            self._rename_with_retry(undo_tmp, orig)
                                        except BaseException as err:
                                            if os.path.lexists(undo_tmp):
                                                lang_server.add_persistent_excluded_prefix(undo_tmp)
                                                raise OSError(
                                                    f"Failed to undo case-only rename {dest!r} -> {orig!r} (staged at {undo_tmp!r}): {err}"
                                                ) from err
                                            raise
                                        if not os.path.lexists(undo_tmp):
                                            lang_server.remove_reserved_prefix(tx_token, undo_pfx)

                                rollback_actions.append(_rollback_case_only)
                                self._rename_with_retry(old_path, tmp_sibling)
                                if os.path.lexists(new_path):
                                    # Hardlink alias! Raising triggers outer rollback (`tmp_sibling -> old_path`)
                                    # with full WorkspaceEditRollbackError protection if restore also fails.
                                    raise FileExistsError(
                                        f"Refusing case-only rename {old_path!r} -> {new_path!r}: destination is a distinct hardlink alias."
                                    )
                                step2_state["attempted"] = True
                                self._rename_with_retry(tmp_sibling, new_path)
                                if not os.path.lexists(tmp_sibling):
                                    lang_server.remove_reserved_prefix(tx_token, tmp_prefix)

                                # Propagate verified current SHA-256 digests to destination
                                _clear_expected_hash(old_path, is_dir=is_dir_rename)
                                if verified_file_sha is not None:
                                    _set_expected_hash(new_path, verified_file_sha)
                                elif is_dir_rename:
                                    for rel_dp, dp_sha in verified_desc_shas:
                                        _set_expected_hash(os.path.join(new_path, rel_dp), dp_sha)

                                mutated_abs_paths.add(Path(old_path))
                                mutated_abs_paths.add(Path(new_path))
                                executed_ops_desc.append(f"rename:{old_path}->{new_path}")
                                continue

                        # Use resolved existing parent casing + exact requested destination basename so
                        # Windows case-alias overwrites (`a.m -> b.m` over `B.m`) track BOTH `B.m` and `b.m`.
                        new_path = new_path_target
                        old_norm_exec = os.path.normcase(os.path.normpath(old_path))
                        new_norm_exec = os.path.normcase(os.path.normpath(new_path))
                        if os.path.isdir(old_path) and new_norm_exec.startswith(old_norm_exec.rstrip(os.sep) + os.sep):
                            raise OSError(f"Cannot rename directory {old_path!r} into its own descendant {new_path!r}")
                        if old_norm_exec.startswith(new_norm_exec.rstrip(os.sep) + os.sep):
                            raise OSError(f"Cannot rename descendant {old_path!r} into its own ancestor {new_path!r}")
                        if os.path.lexists(new_path):
                            if op.ignore_if_exists and not op.overwrite:
                                continue
                            if not op.overwrite:
                                raise FileExistsError(f"RenameFile destination already exists: {new_path!r}")
                            existing_new_path = self._resolve_actual_on_disk_casing(new_path, preserve_basename=False)
                            if os.path.isdir(existing_new_path):
                                new_existing_descs = self._collect_descendant_file_paths_lexical(existing_new_path)
                                for dp in new_existing_descs:
                                    if not is_symlink_or_junction(dp) and os.path.isfile(dp):
                                        _verify_file_bytes(dp, Path(dp).read_bytes())
                                for dp in new_existing_descs:
                                    _record_initial_path(dp)
                                _record_initial_path(existing_new_path)
                                _record_initial_path(new_path, preserve_basename=True)
                                _stage_dir_for_rollback_and_journal(existing_new_path)
                                _clear_expected_hash(existing_new_path, is_dir=True)
                                mutated_abs_paths.add(Path(existing_new_path))
                            else:
                                overwritten_bytes = Path(existing_new_path).read_bytes()
                                _verify_file_bytes(existing_new_path, overwritten_bytes)
                                _record_initial_path(existing_new_path)
                                _record_initial_path(new_path, preserve_basename=True)
                                rollback_actions.append(
                                    lambda p=existing_new_path, b=overwritten_bytes: write_bytes_atomic(p, b, forbid_symlink=True)
                                    if not os.path.lexists(p)
                                    else None
                                )
                                os.unlink(existing_new_path)
                                _clear_expected_hash(existing_new_path)
                                mutated_abs_paths.add(Path(existing_new_path))
                        else:
                            _record_initial_path(new_path, preserve_basename=True)

                        is_dir_rename = os.path.isdir(old_path)
                        old_desc_paths = self._collect_descendant_file_paths_lexical(old_path) if is_dir_rename else []
                        verified_file_sha = None
                        verified_desc_shas = []
                        if not is_dir_rename and os.path.isfile(old_path):
                            verified_file_sha = _verify_file_bytes(old_path, Path(old_path).read_bytes())
                        elif is_dir_rename:
                            for dp in old_desc_paths:
                                if not is_symlink_or_junction(dp) and os.path.isfile(dp):
                                    dp_sha = _verify_file_bytes(dp, Path(dp).read_bytes())
                                    verified_desc_shas.append((os.path.relpath(dp, old_path), dp_sha))

                        _record_initial_path(old_path, preserve_basename=True)
                        if is_dir_rename:
                            for dp in old_desc_paths:
                                dp_actual = self._resolve_actual_on_disk_casing(dp)
                                if dp_actual not in initial_path_state:
                                    initial_path_state[dp_actual] = (dp_actual, self._exact_case_path_kind(dp_actual))
                                # Record planned destination descendant initial state BEFORE the rename
                                # using exact planned casing so absent or case-differing destinations
                                # record `absent` while pre-existing same-case overwritten entries keep `file`.
                                rel_dp = os.path.relpath(dp_actual, old_path)
                                dest_dp = os.path.join(new_path, rel_dp)
                                if dest_dp not in initial_path_state:
                                    initial_path_state[dest_dp] = (dest_dp, self._exact_case_path_kind(dest_dp))

                        self._makedirs_journaled(os.path.dirname(new_path) or ".", rollback_actions)

                        # Install rollback BEFORE rename (immune to BaseException after syscall)
                        rollback_actions.append(
                            lambda src=new_path, dst=old_path: self._rename_with_retry(src, dst)
                            if os.path.lexists(src) and not os.path.lexists(dst)
                            else None
                        )
                        self._rename_with_retry(old_path, new_path)

                        # Propagate verified current SHA-256 digests through rename destinations (file & dir descendants)
                        _clear_expected_hash(old_path, is_dir=is_dir_rename)
                        if verified_file_sha is not None:
                            _set_expected_hash(new_path, verified_file_sha)
                        elif is_dir_rename:
                            for rel_dp, dp_sha in verified_desc_shas:
                                _set_expected_hash(os.path.join(new_path, rel_dp), dp_sha)

                        mutated_abs_paths.add(Path(old_path))
                        mutated_abs_paths.add(Path(new_path))
                        executed_ops_desc.append(f"rename:{old_path}->{new_path}")

                    elif isinstance(op, self._ParsedCreateFile):
                        target_path = self._validate_and_canonicalize_path(
                            op.abs_path, allowed_roots, forbid_root_itself=True, forbid_symlink=True
                        )
                        if os.path.lexists(target_path):
                            if os.path.isdir(target_path):
                                raise IsADirectoryError(f"CreateFile destination is an existing directory: {target_path!r}")
                            if op.ignore_if_exists and not op.overwrite:
                                continue
                            if not op.overwrite:
                                raise FileExistsError(f"CreateFile destination already exists: {target_path!r}")
                            existing_target = self._resolve_actual_on_disk_casing(target_path, preserve_basename=False)
                            req_target = self._resolve_actual_on_disk_casing(target_path, preserve_basename=True)
                            overwritten_bytes = Path(existing_target).read_bytes()
                            _verify_file_bytes(existing_target, overwritten_bytes)
                            _record_initial_path(existing_target)
                            _record_initial_path(req_target, preserve_basename=True)
                            rollback_actions.append(
                                lambda p=existing_target, b=overwritten_bytes: self._restore_file_bytes_if_changed(p, b)
                            )
                            write_bytes_atomic(existing_target, b"", forbid_symlink=True)
                            mutated_abs_paths.add(Path(existing_target))
                            mutated_abs_paths.add(Path(req_target))
                            target_path = existing_target
                        else:
                            req_target = self._resolve_actual_on_disk_casing(target_path, preserve_basename=True)
                            _record_initial_path(req_target, preserve_basename=True)
                            self._makedirs_journaled(os.path.dirname(req_target) or ".", rollback_actions)
                            rollback_actions.append(lambda p=req_target: os.unlink(p) if os.path.lexists(p) else None)
                            write_bytes_atomic(req_target, b"", forbid_symlink=True)
                            mutated_abs_paths.add(Path(req_target))
                            target_path = req_target
                        _set_expected_hash(target_path, hashlib.sha256(b"").hexdigest())
                        executed_ops_desc.append(f"create:{target_path}")

            except BaseException as orig_exc:
                # Pre-commit error (including KeyboardInterrupt/SystemExit): reverse-apply EVERY rollback action
                # catching BaseException so an interrupted undo never skips remaining compensations, final-state
                # synchronization, or persistent exclusion of surviving staging directories.
                rollback_errors: list[Exception] = []
                try:
                    for undo in reversed(rollback_actions):
                        try:
                            undo()
                        except BaseException as rb_exc:
                            rollback_errors.append(
                                rb_exc if isinstance(rb_exc, Exception) else RuntimeError(f"{type(rb_exc).__name__}: {rb_exc}")
                            )

                    if mutated_abs_paths or initial_path_state:
                        try:
                            rollback_changes = self._derive_final_state_events(initial_path_state)
                            rb_sync_paths = set(mutated_abs_paths) | {Path(lex_path) for lex_path, _ in initial_path_state.values()}
                            self._finalize_post_mutation_sync(
                                lang_server=lang_server,
                                mutated_abs_paths=rb_sync_paths,
                                dir_prefixes=dir_prefixes,
                                final_changes=rollback_changes,
                                poll_lock_held=has_poll_lock_ctx,
                                require_complete_workspace=False,
                            )
                        except BaseException as rb_sync_exc:
                            rollback_errors.append(
                                rb_sync_exc
                                if isinstance(rb_sync_exc, Exception)
                                else RuntimeError(f"{type(rb_sync_exc).__name__}: {rb_sync_exc}")
                            )
                finally:
                    for raw_staging, res_prefix in dynamic_reserved_entries:
                        try:
                            if os.path.lexists(raw_staging):
                                # Never unreserve a surviving staging/backup tree!
                                lang_server.add_persistent_excluded_prefix(raw_staging)
                            lang_server.remove_reserved_prefix(tx_token, res_prefix)
                        except BaseException as res_rb_exc:
                            rollback_errors.append(
                                res_rb_exc
                                if isinstance(res_rb_exc, Exception)
                                else RuntimeError(f"{type(res_rb_exc).__name__}: {res_rb_exc}")
                            )

                if rollback_errors:
                    wrapped_orig = orig_exc if isinstance(orig_exc, Exception) else RuntimeError(f"{type(orig_exc).__name__}: {orig_exc}")
                    raise WorkspaceEditRollbackError(wrapped_orig, rollback_errors) from orig_exc
                raise

            # Disk commit point succeeded: precompute pure-memory fallback retry URIs immediately
            # so even if cleanup, reservation finalization, `_derive_final_state_events()`, or
            # `_finalize_post_mutation_sync()` fails or is interrupted (`BaseException`), EVERY
            # surviving staging directory stays persistently excluded and the caller always receives
            # `CommittedSyncFailedError` with all committed operations and retryable URIs.
            fallback_sync_paths: set[Path] = set(mutated_abs_paths) | {Path(lex_path) for lex_path, _ in initial_path_state.values()}
            fallback_retry_uris: list[str] = list(
                dict.fromkeys(Path(p).as_uri() for p in sorted(fallback_sync_paths, key=lambda x: str(x)))
            )

            cleanup_errors: list[str] = []
            post_commit_cause: BaseException | None = None
            derived_retry_uris: list[str] = fallback_retry_uris
            all_changed_uris: list[str] = fallback_retry_uris
            try:
                try:
                    for backup_dir, res_prefix in commit_cleanup_backups:
                        try:
                            if os.path.lexists(backup_dir):
                                shutil.rmtree(backup_dir)
                        except BaseException as clean_exc:
                            if post_commit_cause is None:
                                post_commit_cause = clean_exc
                            cleanup_errors.append(
                                f"Failed to remove rollback backup {backup_dir!r}: {type(clean_exc).__name__}: {clean_exc}"
                            )
                        finally:
                            try:
                                if os.path.lexists(backup_dir):
                                    lang_server.add_persistent_excluded_prefix(backup_dir)
                            except BaseException as excl_exc:
                                if post_commit_cause is None:
                                    post_commit_cause = excl_exc
                                cleanup_errors.append(
                                    f"Failed to persistently exclude backup {backup_dir!r}: {type(excl_exc).__name__}: {excl_exc}"
                                )
                            try:
                                lang_server.remove_reserved_prefix(tx_token, res_prefix)
                            except BaseException as rel_exc:
                                if post_commit_cause is None:
                                    post_commit_cause = rel_exc
                                cleanup_errors.append(
                                    f"Failed to release backup reservation {backup_dir!r}: {type(rel_exc).__name__}: {rel_exc}"
                                )
                finally:
                    for raw_staging, res_prefix in dynamic_reserved_entries:
                        try:
                            if os.path.lexists(raw_staging):
                                lang_server.add_persistent_excluded_prefix(raw_staging)
                        except BaseException as excl_exc:
                            if post_commit_cause is None:
                                post_commit_cause = excl_exc
                            cleanup_errors.append(
                                f"Failed to persistently exclude staging path {raw_staging!r}: {type(excl_exc).__name__}: {excl_exc}"
                            )
                        try:
                            lang_server.remove_reserved_prefix(tx_token, res_prefix)
                        except BaseException as res_exc:
                            if post_commit_cause is None:
                                post_commit_cause = res_exc
                            cleanup_errors.append(
                                f"Failed to finalize staging reservation {raw_staging!r}: {type(res_exc).__name__}: {res_exc}"
                            )

                # 4. Post-commit final-state synchronization: publish and retry the same derived changes.
                commit_changes = self._derive_final_state_events(initial_path_state)
                derived_retry_uris = list(commit_changes.changed_uris) or fallback_retry_uris
                all_changed_uris = list(commit_changes.changed_uris)
                self._finalize_post_mutation_sync(
                    lang_server=lang_server,
                    mutated_abs_paths=fallback_sync_paths,
                    dir_prefixes=dir_prefixes,
                    final_changes=commit_changes,
                    poll_lock_held=has_poll_lock_ctx,
                    require_complete_workspace=isinstance(plan, MutationPlan),
                )
            except CommittedSyncFailedError as sync_err:
                combined_reason = "; ".join([sync_err.reason, *cleanup_errors]) if cleanup_errors else sync_err.reason
                raise CommittedSyncFailedError(
                    executed_operations=executed_ops_desc,
                    failed_uris=sync_err.failed_uris,
                    reason=combined_reason,
                ) from (post_commit_cause or sync_err)
            except BaseException as sync_exc:
                combined_reason = (
                    "; ".join([f"{type(sync_exc).__name__}: {sync_exc}", *cleanup_errors])
                    if cleanup_errors
                    else f"{type(sync_exc).__name__}: {sync_exc}"
                )
                raise CommittedSyncFailedError(
                    executed_operations=executed_ops_desc,
                    failed_uris=derived_retry_uris,
                    reason=combined_reason,
                ) from sync_exc

            if cleanup_errors:
                raise CommittedSyncFailedError(
                    executed_operations=executed_ops_desc,
                    failed_uris=all_changed_uris or fallback_retry_uris,
                    reason="; ".join(cleanup_errors),
                ) from post_commit_cause

            return self.WorkspaceEditApplyResult(
                executed_operations=executed_ops_desc,
                changed_uris=all_changed_uris,
            )

    def _apply_workspace_edit(
        self,
        workspace_edit: ls_types.WorkspaceEdit,
        lang_server: SolidLanguageServer | None = None,
    ) -> int:
        """
        Applies a WorkspaceEdit transactionally.

        :param workspace_edit: the edit to apply
        :param lang_server: optional target language server (inferred from first edit URI if omitted)
        :return: number of edit operations applied
        """
        if lang_server is None:
            # Infer language server from the first file URI present in the WorkspaceEdit
            first_uri: str | None = None
            doc_changes = workspace_edit.get("documentChanges")
            changes_map = workspace_edit.get("changes")
            if doc_changes:
                first_change = doc_changes[0]
                if isinstance(first_change, dict):
                    if "textDocument" in first_change:
                        first_uri = first_change["textDocument"]["uri"]
                    elif "uri" in first_change:
                        first_uri = first_change["uri"]
                    elif "oldUri" in first_change:
                        first_uri = first_change["oldUri"]
            elif changes_map:
                first_uri = next(iter(changes_map.keys()), None)
            if first_uri is None:
                return 0
            lang_server = self._get_language_server(self._relative_path_from_uri(first_uri))

        apply_res = self._apply_workspace_edit_plan(lang_server, WorkspaceEditPlan(workspace_edit=workspace_edit))
        return len(apply_res.executed_operations)

    @staticmethod
    def _format_evidence_heading(label: str, count: int, hidden: int) -> str:
        return f"{label} ({count + hidden})" + (f" hidden={hidden}" if hidden else "")

    @classmethod
    def _format_mutation_refusal(cls, name_path: str, refusal: RenameRefusal | SafeDeleteRefusal) -> str:
        """Report the decision and count all evidence before selecting admitted examples."""
        action = "rename" if isinstance(refusal, RenameRefusal) else "delete"
        details = [f"Cannot safely {action} {name_path} ({refusal.code}). {refusal.reason}"]
        if refusal.scan == "not_run":
            details.append("Reference scan did not run.")
        elif refusal.scan == "partial" and refusal.reason_code != "references_incomplete":
            details.append("Reference scan was partial.")

        # preserve the refusal even when project rules withhold every blocker
        hidden_sites = len(refusal.dropped_sites)
        if refusal.blocking_sites or hidden_sites:
            label = cls._format_evidence_heading("Blocking references", len(refusal.blocking_sites), hidden_sites)
            examples = refusal.blocking_sites if isinstance(refusal, SafeDeleteRefusal) else refusal.blocking_sites[:5]
            if examples:
                label += " by zero-based line and UTF-16 column"
            details.append(label)
            for site in examples:
                location = f"{site.relative_path}:{site.range.start.line}:{site.range.start.character}"
                expression = f" {site.expression}" if site.expression is not None else ""
                details.append(f"[{site.role}] {location}{expression}")
        if isinstance(refusal, RenameRefusal):
            hidden_collisions = len(refusal.dropped_collisions)
            if refusal.collisions or hidden_collisions:
                label = cls._format_evidence_heading("Collisions", len(refusal.collisions), hidden_collisions)
                examples = refusal.collisions[:5]
                if any(isinstance(c, RenameSiteConflict | RenameBindingConflict) for c in examples):
                    label += " by zero-based line and UTF-16 column"
                details.append(label)
                for collision in examples:
                    location = collision.relative_path
                    if isinstance(collision, RenameResourceConflict):
                        kind = ", ".join(collision.causes)
                    elif isinstance(collision, RenameBindingConflict):
                        kind = collision.binding_kind
                        location += f":{collision.range.start.line}:{collision.range.start.character}"
                    else:
                        kind = collision.cause
                        if isinstance(collision, RenameSiteConflict):
                            location += f":{collision.range.start.line}:{collision.range.start.character}"
                        if collision.related_path is not None:
                            location += f" (also {collision.related_path})"
                    details.append(f"[{kind}] {location} {collision.message}")

        # keep diagnostic totals separate from confirmed conflicts
        for label, paths, dropped in (
            ("Failed files", refusal.failed_files, refusal.hidden_count("failed_files")),
            ("Skipped files", refusal.skipped_files, refusal.hidden_count("skipped_files")),
        ):
            if paths or dropped:
                details.append(cls._format_evidence_heading(label, len(paths), dropped) + (f" {', '.join(paths[:5])}" if paths else ""))
        hidden = refusal.hidden_count("unresolved_candidates")
        if refusal.unresolved_candidates or hidden:
            label = cls._format_evidence_heading("Unresolved candidates", len(refusal.unresolved_candidates), hidden)
            if refusal.unresolved_candidates:
                candidate = refusal.unresolved_candidates[0]
                label += f" including {candidate.expression}. {candidate.reason}"
            details.append(label)
        return "\n".join(details)

    def _format_path_for_summary(self, raw_path: str) -> str:
        """Render a project-contained filesystem path as a POSIX repo-relative path."""
        try:
            proj_real = os.path.realpath(self.project_root)
            target_real = os.path.realpath(raw_path)
            if Path(os.path.normcase(target_real)).is_relative_to(Path(os.path.normcase(proj_real))):
                return Path(os.path.relpath(target_real, proj_real)).as_posix()
        except (ValueError, OSError):
            pass
        return raw_path

    def _format_places_to_check(self, plan: MutationPlan) -> str:
        """List the unverified places which a rename left unchanged, using the paths after the rename."""
        count, hidden = len(plan.unresolved_candidates), len(plan.dropped_diagnostics)
        details = [
            self._format_evidence_heading("Places to check", count, hidden)
            + " by zero-based line. They were left unchanged because MATLAB could not verify whether they use the old name."
        ]
        moves = [
            [Path(self._format_path_for_summary(PathUtils.uri_to_path(uri))) for uri in (operation.old_uri, operation.new_uri)]
            for operation in plan.operations
            if isinstance(operation, ResourceRename)
        ]
        for candidate in plan.unresolved_candidates[: self._MAX_PLACES_TO_CHECK]:
            assert candidate.relative_path is not None, "Admitted candidates have a relative path"
            path = Path(candidate.relative_path)
            for old_path, new_path in moves:
                if path.is_relative_to(old_path):
                    path = new_path / path.relative_to(old_path)
            details.append(f"{path.as_posix()}:{candidate.range.start.line} {candidate.expression}")
        if count > self._MAX_PLACES_TO_CHECK:
            details.append(f"... and {count - self._MAX_PLACES_TO_CHECK} more")
        return "\n".join(details)

    def _format_operation_for_summary(self, operation: str) -> str:
        """Format one executed workspace-edit operation using repo-relative paths when possible."""
        kind, sep, payload = operation.partition(":")
        if not sep:
            return operation
        if kind == "rename" and "->" in payload:
            old_path, new_path = payload.split("->", 1)
            return f"rename:{self._format_path_for_summary(old_path)}->{self._format_path_for_summary(new_path)}"
        return f"{kind}:{self._format_path_for_summary(payload)}"

    def apply_safe_delete_plan(
        self,
        lang_server: SolidLanguageServer,
        symbol_name_path: str,
        plan_result: MutationPlan | SafeDeleteRefusal,
    ) -> str:
        """Apply a verified deletion plan or report the reason for refusing deletion."""
        if isinstance(plan_result, SafeDeleteRefusal):
            return self._format_mutation_refusal(symbol_name_path, plan_result)

        apply_res = self._apply_workspace_edit_plan(lang_server, plan_result)
        if not apply_res.executed_operations:
            raise ValueError(f"Safe delete of '{symbol_name_path}' resulted in no executed filesystem operations.")
        ops_summary = ", ".join(self._format_operation_for_summary(op) for op in apply_res.executed_operations)
        return f"OK ({len(apply_res.executed_operations)} operation(s) applied: {ops_summary})"

    @staticmethod
    def _bind_mutation_target(lang_server: SolidLanguageServer, relative_path: str, name_path: str) -> BoundNameTarget:
        """Bind the requested selector to a single admitted file revision."""
        navigation = lang_server.get_authoritative_navigation()
        if navigation is None:
            raise ValueError("Source-bound mutation planning requires an authoritative navigation provider.")
        return navigation.bind_name_target(relative_path, name_path)

    def safe_delete_symbol(self, name_path_pattern: str, relative_path: str) -> str:
        """Delete a symbol only if the server can establish that deletion is safe."""
        lang_server = self._get_language_server(relative_path)
        mutations = lang_server.get_authoritative_mutations()
        if mutations is not None:
            target = self._bind_mutation_target(lang_server, relative_path, name_path_pattern)
            return self.apply_safe_delete_plan(lang_server, name_path_pattern, mutations.plan_safe_delete(target))

        # resolve and check references for standard LSP servers
        target_abs_path = os.path.join(self.project_root, relative_path)
        pre_check_sha: str | None = None
        if os.path.isfile(target_abs_path) and not is_symlink_or_junction(target_abs_path):
            pre_check_sha = hashlib.sha256(Path(target_abs_path).read_bytes()).hexdigest()

        symbol = self._symbol_retriever.find_unique(name_path_pattern, substring_matching=False, within_relative_path=relative_path)
        symbol_rel_path = symbol.relative_path
        if symbol_rel_path is None or normalize_platform_path(symbol_rel_path) != normalize_platform_path(relative_path):
            raise ValueError(f"Resolved symbol '{name_path_pattern}' belongs to '{symbol_rel_path}', expected '{relative_path}'.")
        symbol_name_path = symbol.get_name_path()
        symbol_line = symbol.line
        symbol_col = symbol.column
        assert symbol_line is not None and symbol_col is not None, f"Symbol {name_path_pattern} has no identifier position."

        references_result = lang_server.request_references_with_status(symbol_rel_path, symbol_line, symbol_col)
        file_to_lines: dict[str, list[int]] = defaultdict(list)
        for ref_loc in references_result.locations or []:
            ref_relative_path = ref_loc.get("relativePath")
            if ref_relative_path is None:
                continue
            file_to_lines[ref_relative_path].append(ref_loc["range"]["start"]["line"])
        if file_to_lines:
            return f"Cannot delete, the symbol {symbol_name_path} is referenced in: {json.dumps(dict(file_to_lines), ensure_ascii=False)}"
        coverage = references_result.coverage
        if coverage.status != "complete":
            reason_suffix = f": {coverage.reason}" if coverage.reason else ""
            return f"Cannot safely delete {symbol_name_path}: reference lookup was {coverage.status}{reason_suffix}"

        if pre_check_sha is not None:
            symbol_abs_path = os.path.join(self.project_root, symbol_rel_path)
            if not os.path.isfile(symbol_abs_path) or is_symlink_or_junction(symbol_abs_path):
                raise ValueError(f"Pre-write verification failed: {symbol_rel_path!r} changed or disappeared before safe deletion.")
            if hashlib.sha256(Path(symbol_abs_path).read_bytes()).hexdigest() != pre_check_sha:
                raise ValueError(
                    f"Pre-write content hash mismatch for {symbol_rel_path!r}; file changed during reference verification, aborting deletion."
                )

        anchored_name_path = symbol_name_path if symbol_name_path.startswith("/") else f"/{symbol_name_path}"
        self.delete_symbol(anchored_name_path, relative_file_path=symbol_rel_path)
        return "OK"

    def rename_symbol(self, name_path: str, relative_path: str, new_name: str) -> str:
        """
        Renames a symbol, file, or directory throughout the codebase.

        :param name_path: the name path of the symbol to rename
        :param relative_path: the relative path of the file containing the symbol.
        :param new_name: the new name
        :return: a status message
        """
        lang_server = self._get_language_server(relative_path)
        mutations = lang_server.get_authoritative_mutations()
        if mutations is not None:
            target = self._bind_mutation_target(lang_server, relative_path, name_path)
            plan = mutations.plan_rename(target, new_name)
            if isinstance(plan, RenameRefusal):
                return self._format_mutation_refusal(name_path, plan)
        else:
            # use the editor's standard LSP rename for servers without a mutation planner
            symbol = self._find_unique_symbol(name_path, relative_path)
            line, column = symbol.line, symbol.column
            if line is None or column is None:
                raise ValueError(f"Symbol '{name_path}' does not have a valid position in file for renaming")
            edit = lang_server.request_rename_symbol_edit(
                relative_file_path=symbol.relative_path or relative_path, line=line, column=column, new_name=new_name
            )
            if edit is None:
                raise ValueError(
                    f"Language server for {lang_server.language_id} returned no rename edits for symbol '{name_path}'. "
                    f"The symbol might not support renaming."
                )
            plan = WorkspaceEditPlan(workspace_edit=edit)

        apply_res = self._apply_workspace_edit_plan(lang_server, plan)
        num_changes = len(apply_res.executed_operations)

        if num_changes == 0:
            raise ValueError(
                f"Renaming symbol '{name_path}' to '{new_name}' resulted in no changes being applied; renaming may not be supported."
            )

        msg = f"Successfully renamed '{name_path}' to '{new_name}' ({num_changes} changes applied)"
        if isinstance(plan, MutationPlan) and (plan.unresolved_candidates or plan.dropped_diagnostics):
            msg += "\n" + self._format_places_to_check(plan)
        return msg

    @dataclass(frozen=True, kw_only=True)
    class FormatFileResult:
        """Outcome of an LSP document/range formatting request (dry-run or applied)."""

        relative_path: str
        changed: bool
        dry_run: bool
        num_edits: int
        diff: str = ""

    @dataclass(frozen=True, kw_only=True)
    class ApplyCodeActionResult:
        """Outcome of applying an LSP code action WorkspaceEdit (dry-run or applied)."""

        relative_path: str
        action_id: str
        title: str
        changed: bool
        dry_run: bool
        affected_files: tuple[str, ...] = ()
        diff: str = ""

    @staticmethod
    def _detect_uniform_eol(raw_bytes: bytes) -> Literal["\r\n", "\n"] | None:
        """Detect a uniform CRLF or LF line ending style, returning ``None`` for mixed/bare-CR/single-line files."""
        if b"\r\n" in raw_bytes:
            without_crlf = raw_bytes.replace(b"\r\n", b"")
            if b"\n" not in without_crlf and b"\r" not in without_crlf:
                return "\r\n"
            return None
        if b"\n" in raw_bytes and b"\r" not in raw_bytes:
            return "\n"
        return None

    @staticmethod
    def _normalize_edits_for_eol(
        edits: list[ls_types.TextEdit],
        *,
        target_eol: Literal["\r\n", "\n"] | None,
    ) -> list[ls_types.TextEdit]:
        if target_eol is None:
            return edits
        normalized: list[ls_types.TextEdit] = []
        for edit in edits:
            copy_edit = dict(edit)
            new_text = copy_edit.get("newText")
            if isinstance(new_text, str) and ("\n" in new_text or "\r\n" in new_text):
                lf_text = new_text.replace("\r\n", "\n")
                copy_edit["newText"] = lf_text.replace("\n", "\r\n") if target_eol == "\r\n" else lf_text
            normalized.append(cast(ls_types.TextEdit, copy_edit))
        return normalized

    def _project_relative_if_within(self, abs_path: str) -> str | None:
        """Return POSIX project-relative path only when ``abs_path`` is contained within ``self.project_root``."""
        try:
            proj_real = os.path.realpath(self.project_root)
            target_real = os.path.realpath(abs_path)
            if not Path(target_real).is_relative_to(Path(proj_real)):
                return None
            rel = os.path.relpath(target_real, proj_real)
        except ValueError:
            return None
        if rel == "." or rel.startswith("..") or os.path.isabs(rel):
            return None
        return rel.replace("\\", "/")

    def _unified_diff_bytes(
        self,
        display_path: str,
        orig_bytes: bytes,
        updated_bytes: bytes,
        *,
        existed_before: bool = True,
        exists_after: bool = True,
    ) -> str:
        orig_text = orig_bytes.decode(self.encoding, errors="replace")
        updated_text = updated_bytes.decode(self.encoding, errors="replace")
        if os.path.isabs(display_path):
            rel = self._project_relative_if_within(display_path)
            if rel is not None:
                fromfile = f"a/{rel}" if existed_before else "/dev/null"
                tofile = f"b/{rel}" if exists_after else "/dev/null"
            else:
                norm_abs = display_path.replace("\\", "/")
                fromfile = norm_abs if existed_before else "/dev/null"
                tofile = norm_abs if exists_after else "/dev/null"
        else:
            norm_rel = display_path.replace("\\", "/")
            fromfile = f"a/{norm_rel}" if existed_before else "/dev/null"
            tofile = f"b/{norm_rel}" if exists_after else "/dev/null"
        return "".join(
            difflib.unified_diff(
                orig_text.splitlines(keepends=True),
                updated_text.splitlines(keepends=True),
                fromfile=fromfile,
                tofile=tofile,
            )
        )

    def _assert_not_ignored_in_project(self, abs_path: str, *, is_file: bool | None = None) -> None:
        rel = self._project_relative_if_within(abs_path)
        if rel is None:
            return
        eff_is_file = is_file if is_file is not None else (os.path.isfile(abs_path) if os.path.exists(abs_path) else True)
        if self.project.is_ignored_path(rel, is_file=eff_is_file):
            raise ValueError(f"Refusing to modify ignored project path: {rel!r}")
        # Also verify every parent directory prefix (e.g. .git/hooks/pre-commit or ignored_dir/new.py)
        parts = rel.split("/")
        for depth in range(1, len(parts)):
            parent_rel = "/".join(parts[:depth])
            if self.project.is_ignored_path(parent_rel, is_file=False):
                raise ValueError(f"Refusing to modify path inside ignored project directory: {rel!r}")

    def format_file(
        self,
        relative_path: str,
        *,
        start_line: int | None = None,
        end_line: int | None = None,
        tab_size: int = 4,
        insert_spaces: bool = True,
        dry_run: bool = False,
    ) -> "LanguageServerCodeEditor.FormatFileResult":
        """
        Formats ``relative_path`` (or an inclusive 0-based line range) using the language server's
        canonical formatter, preserving uniform CRLF/LF line endings, short-circuiting no-ops,
        and enforcing pre-write SHA-256 TOCTOU checks under ``tx_lock``.
        """
        lang_server = self._symbol_retriever.get_language_server(relative_path)
        allowed_roots = self._get_allowed_roots(lang_server)
        canonical_path = self._validate_and_canonicalize_path(
            os.path.join(self.project_root, relative_path),
            allowed_roots,
            forbid_symlink=True,
        )
        if not os.path.isfile(canonical_path):
            raise FileNotFoundError(f"Cannot format missing file: {relative_path}")
        orig_bytes = Path(canonical_path).read_bytes()
        orig_sha = hashlib.sha256(orig_bytes).hexdigest()
        target_eol = self._detect_uniform_eol(orig_bytes)

        raw_edits = lang_server.request_document_formatting(
            relative_path,
            start_line=start_line,
            end_line=end_line,
            tab_size=tab_size,
            insert_spaces=insert_spaces,
        )
        if not raw_edits:
            return self.FormatFileResult(relative_path=relative_path, changed=False, dry_run=dry_run, num_edits=0)

        edits = self._normalize_edits_for_eol(raw_edits, target_eol=target_eol)
        # Standard LSP textDocument/formatting edits are addressed against the open TextDocument
        # coordinates sent via didOpen (which retains a leading U+FEFF under plain utf-8).
        updated_bytes = self._apply_text_edits_to_raw_bytes(orig_bytes, edits, strip_utf8_bom=False)
        if updated_bytes == orig_bytes:
            return self.FormatFileResult(relative_path=relative_path, changed=False, dry_run=dry_run, num_edits=0)

        diff = self._unified_diff_bytes(relative_path, orig_bytes, updated_bytes)
        if dry_run:
            if not os.path.isfile(canonical_path) or is_symlink_or_junction(canonical_path):
                raise ValueError(f"Pre-write verification failed: {relative_path!r} changed or disappeared during formatting.")
            if hashlib.sha256(Path(canonical_path).read_bytes()).hexdigest() != orig_sha:
                raise ValueError(f"Pre-write content hash mismatch for {relative_path!r}; file changed externally during formatting.")
            return self.FormatFileResult(
                relative_path=relative_path,
                changed=True,
                dry_run=True,
                num_edits=len(edits),
                diff=diff,
            )

        file_uri = Path(canonical_path).as_uri()
        plan = WorkspaceEditPlan(
            workspace_edit=cast(ls_types.WorkspaceEdit, {"changes": {file_uri: edits}}),
            expected_file_hashes=((file_uri, orig_sha),),
        )
        self._apply_workspace_edit_plan(lang_server, plan, preserve_uniform_eol=True, strip_bom_policy=False)
        return self.FormatFileResult(
            relative_path=relative_path,
            changed=True,
            dry_run=False,
            num_edits=len(edits),
            diff=diff,
        )

    def get_code_actions(
        self,
        relative_path: str,
        *,
        start_line: int | None = None,
        end_line: int | None = None,
        only_kinds: Iterable[str] | None = None,
    ) -> list[CodeActionItem]:
        """Retrieves available LSP code actions for ``relative_path`` (or an inclusive line range)."""
        lang_server = self._symbol_retriever.get_language_server(relative_path)
        return lang_server.request_code_actions(
            relative_path,
            start_line=start_line,
            end_line=end_line,
            only_kinds=list(only_kinds) if only_kinds is not None else None,
        )

    def apply_code_action(
        self,
        relative_path: str,
        *,
        action_id: str | None = None,
        title: str | None = None,
        start_line: int | None = None,
        end_line: int | None = None,
        only_kinds: Iterable[str] | None = None,
        dry_run: bool = False,
    ) -> "LanguageServerCodeEditor.ApplyCodeActionResult":
        """
        Applies a uniquely matched LSP code action's ``WorkspaceEdit`` transactionally with
        pre-write SHA-256 TOCTOU verification across all touched files.
        """
        if not action_id and not title:
            raise ValueError("Provide either action_id or title to select a code action.")

        lang_server = self._symbol_retriever.get_language_server(relative_path)
        allowed_roots = self._get_allowed_roots(lang_server)
        canonical_target = self._validate_and_canonicalize_path(
            os.path.join(self.project_root, relative_path),
            allowed_roots,
            forbid_symlink=True,
        )
        if not os.path.isfile(canonical_target):
            raise FileNotFoundError(f"Cannot apply code action on missing file: {relative_path}")
        initial_target_norm = os.path.normcase(os.path.realpath(canonical_target))
        initial_target_sha = hashlib.sha256(Path(canonical_target).read_bytes()).hexdigest()

        actions = lang_server.request_code_actions(
            relative_path,
            start_line=start_line,
            end_line=end_line,
            only_kinds=list(only_kinds) if only_kinds is not None else None,
        )

        matched: list[CodeActionItem] = []
        for item in actions:
            if action_id is not None and item.action_id != action_id:
                continue
            if title is not None and item.title != title:
                continue
            matched.append(item)

        if not matched:
            available = ", ".join(f"{a.action_id}:{a.title!r}" for a in actions) or "none"
            raise ValueError(
                f"No code action matched (action_id={action_id!r}, title={title!r}) in {relative_path!r}. Available actions: {available}"
            )
        if len(matched) > 1:
            choices = ", ".join(f"{a.action_id}:{a.title!r}" for a in matched)
            raise ValueError(f"Multiple code actions matched in {relative_path!r}; pass an exact action_id to disambiguate: {choices}")

        selected = matched[0]
        if selected.disabled_reason is not None:
            raise ValueError(f"Code action {selected.title!r} ({selected.action_id}) is disabled: {selected.disabled_reason}")
        if selected.workspace_edit is None and selected.is_resolvable:
            selected = lang_server.resolve_code_action(selected, relative_file_path=relative_path)
            if selected.disabled_reason is not None:
                raise ValueError(f"Code action {selected.title!r} ({selected.action_id}) is disabled: {selected.disabled_reason}")
        if selected.workspace_edit is None:
            cmd_info = f" (server command: {selected.command_id!r})" if selected.command_id else ""
            raise ValueError(
                f"Code action {selected.title!r} ({selected.action_id}) does not provide a client-applicable "
                f"WorkspaceEdit{cmd_info} and cannot be applied transactionally."
            )
        if selected.command_id is not None:
            raise ValueError(
                f"Code action {selected.title!r} ({selected.action_id}) requires server command {selected.command_id!r} "
                "in addition to its WorkspaceEdit and cannot be applied partially without running the command."
            )
        if selected.requires_confirmation:
            details = "; ".join(selected.confirmation_descriptions) or "server marked edits with needsConfirmation"
            raise ValueError(
                f"Code action {selected.title!r} ({selected.action_id}) requires explicit user confirmation ({details}) "
                "and cannot be applied automatically."
            )

        ops = self._parse_workspace_edit_ops(selected.workspace_edit, allowed_roots)
        for op in ops:
            if isinstance(op, self._ParsedCreateFile):
                self._assert_not_ignored_in_project(op.abs_path, is_file=True)
            elif isinstance(op, self._ParsedTextDocumentEdit | self._ParsedDeleteFile):
                self._assert_not_ignored_in_project(op.abs_path)
            elif isinstance(op, self._ParsedRenameFile):
                old_is_file = not os.path.isdir(op.old_abs_path) if os.path.exists(op.old_abs_path) else True
                self._assert_not_ignored_in_project(op.old_abs_path, is_file=old_is_file)
                self._assert_not_ignored_in_project(op.new_abs_path, is_file=old_is_file)

        # Standard LSP textDocument/codeAction edits are addressed against the open TextDocument
        # coordinates sent via didOpen (which retains a leading U+FEFF under plain utf-8).
        sim = self._simulate_workspace_edit_ops(
            ops,
            allowed_roots,
            strip_bom_policy=False,
            preserve_uniform_eol=True,
        )
        # Re-verify every materialized source & destination path (catches recursive directory deletes/renames)
        for materialized_path in set(sim.display_paths_by_norm.values()):
            self._assert_not_ignored_in_project(materialized_path, is_file=True)

        # verify anchor target has not changed on disk during codeAction/resolve before returning dry-run or committing
        if not os.path.isfile(canonical_target) or is_symlink_or_junction(canonical_target):
            raise ValueError(f"Pre-write verification failed: {relative_path!r} changed or disappeared during code action resolution.")
        if hashlib.sha256(Path(canonical_target).read_bytes()).hexdigest() != initial_target_sha:
            raise ValueError(
                f"Pre-write content hash mismatch for {relative_path!r}; file changed externally, aborting without modifying disk."
            )

        # capture expected SHA-256 digests across all touched existing files plus the anchor file
        expected_hashes: list[tuple[str, str]] = []
        seen_hash_norms: set[str] = set()
        for norm, (real_path, raw_bytes) in sim.initial_disk_bytes.items():
            seen_hash_norms.add(norm)
            sha_hex = initial_target_sha if norm == initial_target_norm else hashlib.sha256(raw_bytes).hexdigest()
            expected_hashes.append((Path(real_path).as_uri(), sha_hex))
        if initial_target_norm not in seen_hash_norms:
            expected_hashes.append((Path(canonical_target).as_uri(), initial_target_sha))

        # derive diffs and affected paths from the ordered virtual-filesystem simulation
        diffs: list[str] = []
        diff_norms: list[str] = []
        for norm in list(sim.display_paths_by_norm.keys()) + [k for k in sim.initial_disk_bytes if k not in sim.display_paths_by_norm]:
            if norm not in diff_norms:
                diff_norms.append(norm)
        for norm in diff_norms:
            existed_before = norm in sim.initial_disk_bytes
            orig_b = sim.initial_disk_bytes[norm][1] if existed_before else b""
            final_entry = sim.sim_state.get(norm)
            exists_after = final_entry is not None and final_entry[0] == "file" and final_entry[1] is not None
            next_b = final_entry[1] if (exists_after and final_entry is not None and final_entry[1] is not None) else b""
            if existed_before == exists_after and orig_b == next_b:
                continue
            if not existed_before and not exists_after:
                continue
            display_p = sim.display_paths_by_norm.get(norm) or (sim.initial_disk_bytes[norm][0] if existed_before else norm)
            diff_piece = self._unified_diff_bytes(
                display_p,
                orig_b,
                next_b,
                existed_before=existed_before,
                exists_after=exists_after,
            )
            if diff_piece:
                diffs.append(diff_piece)

        affected_rel_paths: list[str] = []
        for abs_p in sim.affected_abs_paths:
            rel_p = PathUtils.get_relative_path(abs_p, self.project_root) or abs_p
            if rel_p not in affected_rel_paths:
                affected_rel_paths.append(rel_p)

        combined_diff = "".join(diffs)
        changed = bool(diffs) or sim.has_non_text_ops

        if not changed or dry_run:
            return self.ApplyCodeActionResult(
                relative_path=relative_path,
                action_id=selected.action_id,
                title=selected.title,
                changed=changed,
                dry_run=dry_run,
                affected_files=tuple(affected_rel_paths),
                diff=combined_diff,
            )

        plan = WorkspaceEditPlan(
            workspace_edit=selected.workspace_edit,
            expected_file_hashes=tuple(expected_hashes),
        )
        self._apply_workspace_edit_plan(lang_server, plan, preserve_uniform_eol=True, strip_bom_policy=False)
        return self.ApplyCodeActionResult(
            relative_path=relative_path,
            action_id=selected.action_id,
            title=selected.title,
            changed=True,
            dry_run=False,
            affected_files=tuple(affected_rel_paths),
            diff=combined_diff,
        )


class JetBrainsCodeEditor(CodeEditor[JetBrainsSymbol]):
    def __init__(self, project: Project) -> None:
        self._project = project
        super().__init__(project)

    def _on_file_created(self, relative_path: str) -> None:
        self._refresh_file_in_ide(relative_path)

    def restore_raw_bytes(self, relative_path: str, raw_bytes: bytes) -> None:
        super().restore_raw_bytes(relative_path, raw_bytes)
        self._refresh_file_in_ide(relative_path)

    class EditedFile(CodeEditor.EditedFile):
        def __init__(self, relative_path: str, project: Project):
            super().__init__(relative_path)
            path = os.path.join(project.project_root, relative_path)
            log.info("Editing file: %s", path)
            self._content = FileProxy.from_project_relative_path(project, relative_path).get_contents()

        def get_contents(self) -> str:
            return self._content

        def set_contents(self, contents: str) -> None:
            self._content = contents

        def delete_text_between_positions(self, start_pos: PositionInFile, end_pos: PositionInFile) -> None:
            self._content, _ = TextUtils.delete_text_between_positions(
                self._content, start_pos.line, start_pos.col, end_pos.line, end_pos.col
            )

        def insert_text_at_position(self, pos: PositionInFile, text: str) -> None:
            self._content, _, _ = TextUtils.insert_text_at_position(self._content, pos.line, pos.col, text)

    @contextmanager
    def _open_file_context(self, relative_path: str) -> Iterator["CodeEditor.EditedFile"]:
        yield self.EditedFile(relative_path, self._project)

    def _refresh_file_in_ide(self, relative_path: str):
        self._project.validate_relative_path(relative_path, allow_external=False)
        try:
            with JetBrainsPluginClient.from_project(self._project) as client:
                client.refresh_file(relative_path)
        except ServerNotFoundError:
            log.debug("JetBrains plugin server not found; file refresh skipped for %s", relative_path)

    def _save_edited_file(self, edited_file: "CodeEditor.EditedFile") -> None:
        super()._save_edited_file(edited_file)
        self._refresh_file_in_ide(edited_file.relative_path)

    def _find_unique_symbol(self, name_path: str, relative_file_path: str) -> JetBrainsSymbol:
        self._project.validate_relative_path(relative_file_path, allow_external=False)
        with JetBrainsPluginClient.from_project(self._project) as client:
            result = client.find_symbol(name_path, relative_path=relative_file_path, include_body=False, depth=0, include_location=True)
            symbols = result["symbols"]
            if not symbols:
                raise ValueError(f"No symbol with name {name_path} found in file {relative_file_path}")
            if len(symbols) > 1:
                raise ValueError(
                    f"Found multiple {len(symbols)} symbols with name {name_path} in file {relative_file_path}: "
                    + json.dumps(symbols, indent=2)
                )
            return JetBrainsSymbol(symbols[0], self._project)

    def rename_symbol(
        self,
        name_path: str | None,
        relative_path: str,
        new_name: str,
        rename_in_comments: bool = False,
        rename_in_text_occurrences: bool = False,
    ) -> str:
        """
        Renames a code symbol, file, or directory throughout the codebase.

        :param name_path: the name path of the symbol to rename. Set to None for renaming a file or directory.
        :param relative_path: if `name_path` is passed, the relative path of the file containing the symbol.
            Otherwise, the path to the directory or file to rename.
        :param new_name: the new name
        :param rename_in_comments: whether to rename occurrences of the symbol in comments
        :param rename_in_text_occurrences: whether to rename occurrences of the symbol in text
        :return: a status message
        """
        self._project.validate_relative_path(relative_path, allow_external=False)
        with JetBrainsPluginClient.from_project(self._project) as client:
            client.rename_symbol(
                name_path=name_path,
                relative_path=relative_path,
                new_name=new_name,
                rename_in_comments=rename_in_comments,
                rename_in_text_occurrences=rename_in_text_occurrences,
            )
            return "Success"


class EditedFileContext:
    """
    Context manager for file editing.

    Create the context, then use `set_updated_content` to set the new content, the original content
    being provided in `original_content`.
    When exiting the context without an exception, the updated content will be written back to the file.
    """

    def __init__(self, relative_path: str, code_editor: CodeEditor):
        self._relative_path = relative_path
        self._code_editor = code_editor
        self._edited_file: CodeEditor.EditedFile | None = None
        self._edited_file_context: Any = None

    def __enter__(self) -> Self:
        self._edited_file_context = self._code_editor.edited_file_context(self._relative_path)
        self._edited_file = self._edited_file_context.__enter__()
        return self

    def get_original_content(self) -> str:
        """
        :return: the original content of the file before any modifications.
        """
        assert self._edited_file is not None
        return self._edited_file.get_contents()

    def set_updated_content(self, content: str) -> None:
        """
        Sets the updated content of the file, which will be written back to the file
        when the context is exited without an exception.

        :param content: the updated content of the file
        """
        assert self._edited_file is not None
        self._edited_file.set_contents(content)

    def __exit__(self, exc_type: type[BaseException] | None, exc_value: BaseException | None, traceback: TracebackType | None) -> None:
        assert self._edited_file_context is not None
        self._edited_file_context.__exit__(exc_type, exc_value, traceback)

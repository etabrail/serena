"""
Provides Python specific instantiation of the LanguageServer class. Contains various configurations and settings specific to Python.
"""
# SPDX-License-Identifier: MIT

import ast
import bisect
import io
import logging
import tokenize
from collections.abc import Hashable
from typing import cast

from overrides import override

from solidlsp import ls_types
from solidlsp.dependency_provider import LanguageServerDependencyProvider
from solidlsp.language_servers.system_command import LanguageServerDependencyProviderSystemCommand, SystemCommand
from solidlsp.ls import DocumentSymbols, LSPFileBuffer, SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.lsp_protocol_handler.lsp_types import InitializeResult
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)


class JediServer(SolidLanguageServer):
    """
    Provides Python specific instantiation of the LanguageServer class. Contains various configurations and settings specific to Python.
    """

    JEDI_LANGUAGE_SERVER = SystemCommand(
        product_name="jedi-language-server",
        names=("jedi-language-server",),
        installation_hint="Please install it, e.g. with `pip install jedi-language-server`, and make sure that it is in your PATH.",
    )

    _REQUIRED_SERVER_CAPABILITIES = ("completionProvider",)
    _IGNORED_DIRNAMES = ("venv", "__pycache__")

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        """
        Creates a JediServer instance. This class is not meant to be instantiated directly. Use LanguageServer.create() instead.
        """
        super().__init__(config, repository_root_path, "python", solidlsp_settings)

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return LanguageServerDependencyProviderSystemCommand(self._custom_settings, self._ls_resources_dir, self.JEDI_LANGUAGE_SERVER)

    @override
    def _document_symbols_cache_fingerprint(self) -> Hashable | None:
        build_document_symbols_version = 2
        return build_document_symbols_version

    @override
    def _build_document_symbols_from_raw_symbols(self, relative_file_path: str, file_buffer: LSPFileBuffer) -> DocumentSymbols:
        """
        Override to make the range of a decorated function or class start at its first decorator.

        jedi-language-server starts these ranges at the `def`/`class` line, so the decorators were neither part
        of the symbol body nor respected by edits relative to the symbol (e.g. `insert_before_symbol` inserted
        content between the decorators and the definition). Pyright includes the decorators in the range.

        IMPORTANT: Update `_document_symbols_cache_fingerprint` when changing this method.
        """
        document_symbols = super()._build_document_symbols_from_raw_symbols(relative_file_path, file_buffer)
        decorator_starts = self._find_decorator_starts(file_buffer.contents)
        if not decorator_starts:
            return document_symbols

        for symbol in document_symbols.iter_symbols():
            name_start = symbol["selectionRange"]["start"]
            decorator_start = decorator_starts.get((name_start["line"], name_start["character"]))
            if decorator_start is None:
                continue
            line, character = decorator_start
            # the nested range and location dictionaries are shared with the cached raw symbols, so replace them
            # instead of modifying them
            location = symbol["location"]
            extended_range = ls_types.Range(start=ls_types.Position(line=line, character=character), end=location["range"]["end"])
            symbol["location"] = cast(ls_types.Location, {**location, "range": extended_range})
            if "range" in symbol:
                symbol["range"] = extended_range
            # update the symbol body to reflect the new range
            symbol["body"].update_coordinates(symbol)
        return document_symbols

    @staticmethod
    def _find_decorator_starts(source: str) -> dict[tuple[int, int], tuple[int, int]]:
        """
        :param source: the source code of a Python file
        :return: a mapping from the position of the name of each decorated function or class to the position of
            the `@` of its first decorator, both as 0-based (line, character) tuples; empty if the source is invalid
        """
        has_bom = source.startswith("\ufeff")
        clean_source = source[1:] if has_bom else source
        try:
            tree = ast.parse(clean_source)
            tokens = list(tokenize.generate_tokens(io.StringIO(clean_source).readline))
        except (SyntaxError, ValueError, tokenize.TokenError):
            return {}
        token_starts = [token.start for token in tokens]

        result: dict[tuple[int, int], tuple[int, int]] = {}
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) or not node.decorator_list:
                continue
            # The AST provides only the position of the decorator expression, which can be on a later line than the `@`.
            # Between the two, there can be only opening parentheses, comments and line breaks.
            decorator = node.decorator_list[0]
            at_index = bisect.bisect_left(token_starts, (decorator.lineno, decorator.col_offset)) - 1
            while tokens[at_index].string != "@":
                at_index -= 1
            # the name is the token following `def` or `class`
            name_index = bisect.bisect_left(token_starts, (node.lineno, node.col_offset))
            while tokens[name_index].string not in ("def", "class"):
                name_index += 1
            name_line, name_character = token_starts[name_index + 1]
            at_line, at_character = token_starts[at_index]
            name_col = name_character + (1 if has_bom and name_line == 1 else 0)
            at_col = at_character + (1 if has_bom and at_line == 1 else 0)
            result[name_line - 1, name_col] = (at_line - 1, at_col)
        return result

    def _create_base_initialize_params(self) -> dict:
        """
        Returns the initialize params for the Jedi Language Server.
        """
        return {
            "capabilities": {
                "workspace": {
                    "applyEdit": True,
                    "workspaceEdit": {
                        "documentChanges": True,
                        "resourceOperations": ["create", "rename", "delete"],
                        "failureHandling": "textOnlyTransactional",
                        "normalizesLineEndings": True,
                        "changeAnnotationSupport": {"groupsOnLabel": True},
                    },
                    "configuration": True,
                    "didChangeWatchedFiles": {"dynamicRegistration": True, "relativePatternSupport": True},
                    "diagnostics": {"refreshSupport": True},
                },
                "textDocument": {
                    "publishDiagnostics": {
                        "relatedInformation": True,
                        "tagSupport": {"valueSet": [1, 2]},
                        "codeDescriptionSupport": True,
                        "dataSupport": True,
                    },
                    "definition": {"linkSupport": True},
                    "implementation": {"linkSupport": True},
                    "diagnostic": {"dynamicRegistration": True},
                },
            },
            # See https://github.com/pappasam/jedi-language-server?tab=readme-ov-file
            # We use the default options except for maxSymbols, where 0 means no limit
            "initializationOptions": {
                "workspace": {
                    "symbols": {"ignoreFolders": [".nox", ".tox", ".venv", "__pycache__", "venv"], "maxSymbols": 0},
                },
            },
            "trace": "verbose",
        }

    @override
    def _process_initialize_response(self, init_response: InitializeResult) -> None:
        super()._process_initialize_response(init_response)

        assert init_response["capabilities"]["textDocumentSync"]["change"] == 2  # type: ignore
        assert init_response["capabilities"]["completionProvider"] == {
            "triggerCharacters": [".", "'", '"'],
            "resolveProvider": True,
        }

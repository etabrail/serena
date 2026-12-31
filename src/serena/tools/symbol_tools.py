"""
Language server-related tools
"""
# SPDX-License-Identifier: GPL-3.0-or-later

from typing import TYPE_CHECKING, Literal, cast

from serena.symbol import SymbolDictGrouper
from serena.tools import (
    EditingToolWithDiagnostics,
    Tool,
    ToolMarkerSymbolicEdit,
    ToolMarkerSymbolicRead,
)
from serena.tools.file_tools import EditApiMixin
from serena.tools.tools_base import ToolMarkerOptional
from serena.workspace_read import WorkspaceRead
from solidlsp.field_analysis import StructShapeSiteMode

if TYPE_CHECKING:
    from serena.repl.api.lsp_api import LspApi


class LspApiMixin:
    """
    Mixin for tools which delegate to the language server API.
    The API is imported locally, since the API module refers to the tools (as corresponding tools).
    """

    def _api(self) -> "LspApi":
        from serena.repl.api.lsp_api import LspApi

        tool = cast(Tool, cast(object, self))
        return LspApi(tool.agent)


class RestartLanguageServerTool(Tool, ToolMarkerOptional, LspApiMixin):
    """Restarts the language server(s)."""

    def apply(self) -> str:
        """Use this tool only on explicit user request or after confirmation.
        It may be necessary to restart the language server if it hangs.
        """
        return self._api().restart_language_server()


class GetSymbolsOverviewTool(Tool, ToolMarkerSymbolicRead, LspApiMixin):
    """
    Gets an overview of the top-level symbols defined in a given file.
    """

    @property
    def symbol_dict_grouper(self) -> SymbolDictGrouper:
        from serena.repl.api.lsp_api import LspApi

        return LspApi.overview_grouper_

    def apply(self, relative_path: str, depth: int = -1, max_answer_chars: int = -1) -> str:
        """
        Use this tool to get a high-level understanding of the code symbols in a file.
        This should be the first tool to call when you want to understand a new file, unless you already know
        what you are looking for.

        :param relative_path: the relative path to the file to get the overview of
        :param depth: depth up to which descendants shall be retrieved.
            Default (-1) results in a language specific choice: 1 for java, kotlin, and matlab and 0 for other languages
        :param max_answer_chars: if the overview is longer than this number of characters,
            no content will be returned. -1 means the default value from the config will be used.
            Don't adjust unless there is really no other way to get the content required for the task.
        :return: a JSON object containing symbols grouped by kind in a compact format.
        """
        with WorkspaceRead.request(self.project, relative_path, overview=True) as read:
            if (
                cached := read.prepare(
                    depth, max_answer_chars, self.agent.serena_config.default_max_tool_answer_chars, self.symbol_dict_grouper.is_enabled
                )
            ) is not None:
                return cached
            result = self._api().get_symbols_overview(relative_path, depth=depth, max_answer_chars=max_answer_chars)
            return read.render(result)


class FindSymbolTool(Tool, ToolMarkerSymbolicRead, LspApiMixin):
    """
    Performs a global (or local) search using the language server backend.
    """

    @property
    def symbol_dict_grouper(self) -> SymbolDictGrouper:
        from serena.repl.api.lsp_api import LspApi

        return LspApi.find_symbol_dict_grouper_

    def apply(
        self,
        name_path_pattern: str,
        depth: int = 0,
        relative_path: str | None = "",
        include_body: bool = False,
        include_info: bool = False,
        include_kinds: list[int] = [],  # noqa: B006
        exclude_kinds: list[int] = [],  # noqa: B006
        substring_matching: bool = False,
        max_matches: int = -1,
        max_answer_chars: int = -1,
        require_complete: bool = False,
    ) -> str:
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
        boundaries (e.g. "aa.scenario.compile", "aa.internal.validate.finiteRealScalar",
        "aa.scenario.compile/buildResult", "pkg.Widget.helper", or "pkg.Widget.get.Prop"); returned results
        retain their physical file-local `name_path` alongside an optional `qualified_name` when applicable.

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
        :param include_kinds: (optional) limits results to the given LSP symbol kinds (integers)
        :param exclude_kinds: (optional) list of LSP symbol kinds (integers) to exclude.
        :param substring_matching: If True, use substring matching for the last segment of `name_path_pattern`
            (i.e. the name of the symbol, e.g. "foo" in "Class/foo" or "my_method" in "my_method").
        :param max_matches: Maximum number of permitted matches. If exceeded, an error containing a shortened result is raised
             which allows refining the search. -1 (default) means no limit. Set to 1 to search for a unique symbol.
        :param max_answer_chars: max result length; -1 for default
        :return: symbols (with locations) matching the name.
        """
        return (
            self._api()
            .find_symbol(
                name_path_pattern,
                depth=depth,
                relative_path=relative_path,
                include_body=include_body,
                include_info=include_info,
                include_kinds=include_kinds,
                exclude_kinds=exclude_kinds,
                substring_matching=substring_matching,
                max_matches=max_matches,
                max_answer_chars=max_answer_chars,
                require_complete=require_complete,
            )
            .represent()
        )

    @classmethod
    def get_param_aliases(cls) -> dict[str, str]:
        return {"name_path": "name_path_pattern"}


class FindReferencingSymbolsTool(Tool, ToolMarkerSymbolicRead, LspApiMixin):
    """
    Finds symbols that reference the given symbol
    """

    @property
    def symbol_dict_grouper(self) -> SymbolDictGrouper:
        from serena.repl.api.lsp_api import LspApi

        return LspApi.references_grouper_

    def apply(
        self,
        name_path: str,
        relative_path: str,
        include_kinds: list[int] = [],  # noqa: B006
        exclude_kinds: list[int] = [],  # noqa: B006
        max_answer_chars: int = -1,
        require_complete: bool = False,
    ) -> str:
        """
        Finds references to the symbol at the given ``name_path``. Each referencing symbol includes a short code snippet.
        Partial or unsupported searches include a warning. When evidence is available, the display separates possible
        matches from confirmed references with unknown owners. It reports repository-relative paths, 0-based UTF-16
        ranges, reasons, and failed or skipped files within the output limit.
        ``include_kinds`` and ``exclude_kinds`` filter only the referencing symbols. Search coverage stays unchanged.

        :param require_complete: Raise on partial or unsupported analysis within the requested scope.
        :param name_path: name path of the symbol
        :param relative_path: the relative path to the file containing the symbol for which to find references.
        :param include_kinds: (optional) limits confirmed results to the given LSP symbol kinds (integers)
        :param exclude_kinds: optional list of LSP symbol kinds (integers) to exclude from confirmed results.
        :param max_answer_chars: max result length; -1 for default
        :return: a list of JSON objects with the symbols referencing the requested symbol (plus completeness evidence when incomplete)
        """
        with WorkspaceRead.request(self.project, relative_path, overview=False) as read:
            if (
                cached := read.prepare(
                    name_path,
                    tuple(include_kinds),
                    tuple(exclude_kinds),
                    max_answer_chars,
                    require_complete,
                    self.agent.serena_config.default_max_tool_answer_chars,
                    self.symbol_dict_grouper.is_enabled,
                )
            ) is not None:
                return cached
            result = self._api().find_referencing_symbols(
                name_path,
                relative_path,
                include_kinds=include_kinds,
                exclude_kinds=exclude_kinds,
                max_answer_chars=max_answer_chars,
                require_complete=require_complete,
            )
            return read.render(result)


class FindImplementationsTool(Tool, ToolMarkerSymbolicRead, LspApiMixin):
    """
    Finds the implementations of a symbol
    """

    def apply(
        self,
        name_path: str,
        relative_path: str,
        include_info: bool = False,
        include_kinds: list[int] = [],  # noqa: B006
        exclude_kinds: list[int] = [],  # noqa: B006
        max_answer_chars: int = -1,
        require_complete: bool = False,
    ) -> str:
        """
        Finds implementations of the symbol at the given `name_path`: the methods overriding an abstract method,
        the classes implementing an interface. For a class or interface whose language server reports no
        implementations, its direct subtypes are returned instead (where the server provides a type hierarchy).

        :param require_complete: Raise on partial or unsupported analysis within the requested scope.
        :param name_path: the symbol's name path
        :param relative_path: the relative path to the file containing the symbol for which to find implementations.
            Note that here you can't pass a directory but must pass a file.
        :param include_info: whether to include additional info (hover-like, typically including docstring and signature),
            about the implementing symbols.
        :param include_kinds: (optional) limits results to the given LSP symbol kinds (integers)
        :param exclude_kinds: (optional) list of LSP symbol kinds (integers) to exclude.
        :param max_answer_chars: max result length; -1 for default
        :return: a list of JSON objects with the symbols implementing the requested symbol
        """
        return (
            self._api()
            .find_implementations(
                name_path,
                relative_path,
                include_info=include_info,
                include_kinds=include_kinds,
                exclude_kinds=exclude_kinds,
                max_answer_chars=max_answer_chars,
                require_complete=require_complete,
            )
            .represent()
        )


class FindTypeHierarchyTool(Tool, ToolMarkerSymbolicRead, LspApiMixin):
    """
    Finds the subtypes or supertypes of a class/interface using the language server's type hierarchy.
    """

    def apply(
        self,
        name_path: str,
        relative_path: str,
        direction: Literal["subtypes", "supertypes"] = "subtypes",
        include_info: bool = False,
        include_kinds: list[int] = [],  # noqa: B006
        exclude_kinds: list[int] = [],  # noqa: B006
        max_answer_chars: int = -1,
    ) -> str:
        """
        Finds the subtypes (the classes extending it, the types implementing it) or the supertypes
        (the bases it extends, the interfaces it implements) of the type at the given `name_path`, as the language
        server reports them: the direct ones per the LSP specification, though some servers (pyrefly) include the
        indirect ones too. Types defined outside the project (the standard library, installed packages) are not
        included. When the server provides no type hierarchy, the answer starts with a warning that says so; its empty
        list then does not mean that there are no related types.

        :param name_path: the type's name path
        :param relative_path: the relative path to the file containing the type. Must be a file, not a directory.
        :param direction: "subtypes" (default) or "supertypes"
        :param include_info: whether to include additional info (hover-like, typically including docstring and signature)
            about the resulting types.
        :param include_kinds: (optional) limits results to the given LSP symbol kinds (integers)
        :param exclude_kinds: (optional) list of LSP symbol kinds (integers) to exclude.
        :param max_answer_chars: max result length; -1 for default
        :return: a list of JSON objects with the related types
        """
        return (
            self._api()
            .find_type_hierarchy(
                name_path,
                relative_path,
                direction=direction,
                include_info=include_info,
                include_kinds=include_kinds,
                exclude_kinds=exclude_kinds,
                max_answer_chars=max_answer_chars,
            )
            .represent()
        )


class FindDeclarationTool(Tool, ToolMarkerSymbolicRead, LspApiMixin):
    """
    Finds the declaration/definition of a symbol
    """

    def apply(
        self,
        relative_path: str,
        regex: str,
        containing_symbol_name_path: str | None = None,
        include_body: bool = False,
        include_info: bool = False,
    ) -> str:
        r"""
        Finds the declaration of a symbol.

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
        """
        relative_path = self._sanitize_input_param(relative_path)
        regex = self._sanitize_input_param(regex)
        return (
            self._api()
            .find_declaration(
                relative_path,
                regex,
                containing_symbol_name_path=containing_symbol_name_path,
                include_body=include_body,
                include_info=include_info,
            )
            .represent()
        )


class FindFieldPathUsagesTool(Tool, ToolMarkerSymbolicRead, LspApiMixin):
    """
    Finds cross-file producers, readers, and existence checks for a struct field path.
    """

    def apply(
        self,
        relative_path: str,
        regex: str,
        containing_symbol_name_path: str | None = None,
        include_snippets: bool = False,
        max_answer_chars: int = -1,
        require_complete: bool = False,
    ) -> str:
        r"""
        MATLAB only: Finds cross-file struct field-path producers (writes/constructors), readers, and existence checks
        (such as `isfield`) for a struct field access matched by `regex`, together with per-category
        completeness statuses (`complete`, `partial`, or `unsupported`).

        :param require_complete: Raise on partial or unsupported analysis within the requested scope.
        :param relative_path: the relative path to the source file containing the struct field access to trace.
        :param regex: a regular expression with one capturing group matching the target field segment (or literal key)
            in the file, e.g. `cfg\.channel\.(cfoMax)` or `getField\(cfg,\s*'([^']+)'\)`.
            Prefer regexes with enough surrounding context to uniquely identify one occurrence.
            Uses Python syntax with MULTILINE and DOTALL flags enabled.
        :param containing_symbol_name_path: optional name path of a containing symbol whose body shall be searched
            instead of the full file.
        :param include_snippets: whether to include a 1-line source snippet for each reported occurrence, directly or through a shared source-lines table. Default False.
        :param max_answer_chars: maximum answer length including warnings. Use -1 for the default.
            Incomplete results need at least 8 characters for a warning.
        :return: field usages by category and file with zero-based line and UTF-16 character start columns.
            Occurrences may use ``context_id`` to reference shared ``site_contexts`` and ``source_line`` to reference
            shared ``source_lines``; both are display-only tables that expand to the ordinary detailed occurrences.
            Detailed queries and unresolved examples include the same coordinates. Coverage causes identify affected
            categories. The server returns up to 40 unresolved examples.
            The total includes omitted and filtered candidates. Filtered occurrences have a separate count.
            Small limits return a summary.
        """
        relative_path = self._sanitize_input_param(relative_path)
        regex = self._sanitize_input_param(regex)
        return (
            self._api()
            .find_field_path_usages(
                relative_path,
                regex,
                containing_symbol_name_path=containing_symbol_name_path,
                include_snippets=include_snippets,
                max_answer_chars=max_answer_chars,
                require_complete=require_complete,
            )
            .represent()
        )


class FindOutgoingCallsTool(Tool, ToolMarkerSymbolicRead, LspApiMixin):
    """
    Finds depth-1 outgoing calls made by a named function, method, constructor, or an explicit script file.
    """

    def apply(
        self,
        relative_path: str,
        caller_kind: Literal["name", "script"],
        name_path: str | None = None,
        include_external: bool = False,
        max_answer_chars: int = -1,
        require_complete: bool = False,
    ) -> str:
        """
        Finds depth-1 outgoing calls made by an explicit named callable (`caller_kind="name"` with a non-blank
        `name_path`) or script file (`caller_kind="script"` with `name_path=None`) in `relative_path`, grouped by
        callee for display with paired per-site ranges, expressions, edge kinds, virtual-dispatch flags, and
        tri-state completeness (`complete`, `partial`, or `unsupported`).

        Works across authoritative servers (such as MATLAB) and LSP 3.17 Call Hierarchy servers (such as
        Python, TypeScript, Rust, Go, Java, C++, C#, Swift, and Kotlin; non-authoritative LSP Call Hierarchy
        results report `status="partial"` with a `best_effort_note` so `require_complete=True` fails closed).

        :param require_complete: Raise on partial or unsupported analysis within the requested scope.
        :param relative_path: the relative path to the file containing the caller.
        :param caller_kind: explicit caller kind, either `"name"` or `"script"`.
        :param name_path: required non-blank symbol name path when `caller_kind="name"`; forbidden when `caller_kind="script"`.
        :param include_external: whether to include external/toolbox/builtin callees in the output.
            Default False (distinct external callee count is still reported; hiding externals does not downgrade status).
        :param max_answer_chars: maximum answer length including the warning. Use -1 for the default.
            A partial or unsupported result needs at least eight characters.
        :return: workspace callees, optional external callees and unresolved sites in JSON. Reduced per-site output
            retains zero-based line and UTF-16 start columns. Short answers give priority to status and counts.

        """
        relative_path = self._sanitize_input_param(relative_path)
        return (
            self._api()
            .find_outgoing_calls(
                relative_path=relative_path,
                caller_kind=caller_kind,
                name_path=name_path,
                include_external=include_external,
                max_answer_chars=max_answer_chars,
                require_complete=require_complete,
            )
            .represent()
        )


class GetStructShapeTool(Tool, ToolMarkerSymbolicRead, LspApiMixin):
    """
    Discovers the cross-file produced and consumed struct field tree (contract) for a struct variable,
    function parameter, output parameter, or dotted struct prefix.
    """

    def apply(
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
    ) -> str:
        r"""
        MATLAB only: Discovers the cross-file nested struct field tree (both produced fields with `always`/`conditional`/`never`
        presence and consumed fields with `required`/`optional`/`never` demand and `has_existence_check`) for a
        struct variable, input parameter, output parameter, or intermediate dotted prefix matched by `regex`.

        :param require_complete: Raise on partial, unsupported or truncated analysis within the requested scope.
        :param relative_path: the relative path to the source file containing the struct variable, parameter,
            output, or dotted struct prefix.
        :param regex: a regular expression with one capturing group matching the target struct identifier
            (e.g. `function (scenario) = compile\(` or `normalizeSpec\(cfg,\s*(spec)\)` or `cfg\.(jammer)\.tone`).
            Prefer regexes with enough surrounding context to uniquely identify one occurrence.
            Uses Python syntax with MULTILINE and DOTALL flags enabled.
        :param containing_symbol_name_path: optional name path of a containing symbol whose body shall be searched
            instead of the full file.
        :param max_depth: maximum nesting depth to expand (integer 1..8, default 4).
        :param site_mode: ``counts`` returns totals only for confirmed occurrences.
            ``sampled`` also retrieves up to three producers, three readers and two existence checks per field.
            Each displayed site gives a zero-based ``line``, a zero-based UTF-16 ``character`` start column,
            and a ``context_id`` that indexes ``site_contexts``.
        :param max_answer_chars: maximum answer length including warnings. Use -1 for the default.
            Incomplete results need at least 8 characters for a warning.
        :param audit_contract: when True, include a strictly sound closed-world ``contract_audit`` section
            reporting provable missing required fields and unchecked conditional reads on complete nodes only.
        :param include_dead_writes: when True (alongside ``audit_contract=True``), also flag written fields
            whose entire subtree is proven unconsumed in the closed world.
        :return: field tree, coverage causes and up to 40 unresolved examples. The total includes omitted and filtered
            candidates. Filtered sites are counted separately. Small limits return a summary.
        """
        relative_path = self._sanitize_input_param(relative_path)
        regex = self._sanitize_input_param(regex)
        return (
            self._api()
            .get_struct_shape(
                relative_path,
                regex,
                containing_symbol_name_path=containing_symbol_name_path,
                max_depth=max_depth,
                site_mode=site_mode,
                max_answer_chars=max_answer_chars,
                require_complete=require_complete,
                audit_contract=audit_contract,
                include_dead_writes=include_dead_writes,
            )
            .represent()
        )


class GetDiagnosticsForFileTool(Tool, ToolMarkerSymbolicRead, LspApiMixin):
    """
    Gets diagnostics for a file, grouped by symbol.
    """

    def apply(
        self,
        relative_path: str,
        start_line: int = 0,
        end_line: int = -1,
        min_severity: int = 4,
        max_answer_chars: int = -1,
    ) -> str:
        """
        Gets diagnostics for a file. Diagnostics are grouped as `relative_path -> severity -> name_path -> diagnostics_results`.
        If a diagnostic cannot be mapped to a symbol, it is grouped under the special name path `<file>`.
        If the language server does not report in time, the result starts with a warning; the absence of diagnostics
        is then not significant.

        :param relative_path: the relative path to the file to inspect.
        :param start_line: the first 0-based line to include. Defaults to 0.
        :param end_line: the last 0-based line to include. Defaults to -1, which means until the end of the file.
        :param min_severity: minimum LSP severity to include, where 1=Error, 2=Warning, 3=Information, 4=Hint.
            Diagnostics with lower-or-equal numeric severity are returned.
        :param max_answer_chars: max result length; -1 for default
        :return: grouped diagnostics for the requested file.
        """
        return (
            self._api()
            .get_diagnostics_for_file(
                relative_path, start_line=start_line, end_line=end_line, min_severity=min_severity, max_answer_chars=max_answer_chars
            )
            .represent()
        )


class GetDiagnosticsForSymbolTool(Tool, ToolMarkerSymbolicRead, LspApiMixin):
    """
    Gets diagnostics for a symbol and, optionally, for symbols that reference it.
    """

    @classmethod
    def get_param_aliases(cls) -> dict[str, str]:
        return {"relative_path": "reference_file"}

    def apply(
        self,
        name_path: str,
        reference_file: str = "",
        check_symbol_references: bool = False,
        min_severity: int = 4,
        max_answer_chars: int = -1,
    ) -> str:
        """
        Gets diagnostics for the specified symbol. When `check_symbol_references` is true, diagnostics for all
        referencing symbols are also included. The result is grouped as
        `relative_path -> severity -> name_path -> diagnostics_results`.
        If the language server does not report in time, the result starts with a warning; the absence of diagnostics
        is then not significant.

        :param name_path: the name path of the symbol to inspect.
        :param reference_file: optional file path used to disambiguate the symbol search.
        :param check_symbol_references: whether to additionally collect diagnostics for symbols that reference the symbol.
        :param min_severity: minimum LSP severity to include, where 1=Error, 2=Warning, 3=Information, 4=Hint.
            Diagnostics with lower-or-equal numeric severity are returned.
        :param max_answer_chars: max result length; -1 for default
        :return: grouped diagnostics for the requested symbol and, optionally, its referencing symbols.
        """
        return (
            self._api()
            .get_diagnostics_for_symbol(
                name_path,
                reference_file=reference_file,
                check_symbol_references=check_symbol_references,
                min_severity=min_severity,
                max_answer_chars=max_answer_chars,
            )
            .represent()
        )


class ReplaceSymbolBodyTool(EditingToolWithDiagnostics, ToolMarkerSymbolicEdit, EditApiMixin):
    """
    Replaces the full definition of a symbol using the language server backend.
    """

    def apply(
        self,
        name_path: str,
        relative_path: str,
        body: str,
    ) -> str:
        r"""
        Replaces the body of the given symbol.

        IMPORTANT: Only replace symbol bodies if you have previously made a retrieval with include_body=True and thus know what
        constitutes the body!

        :param name_path: name path of the symbol whose body to replace
        :param relative_path: the relative path to the file containing the symbol
        :param body: the new symbol body. The symbol body is the definition of a symbol
            in the programming language, including e.g. the signature line for functions.
            Depending on the language, it may or may not include a preceding docstring or other preceding annotations.
        """
        with self.diagnostics_context(relative_path) as diagnostics_context:
            result = self._api().replace_symbol_body(name_path, relative_path, body)
            return diagnostics_context.format_result(result)


class InsertAfterSymbolTool(EditingToolWithDiagnostics, ToolMarkerSymbolicEdit, EditApiMixin):
    """
    Inserts content after the end of the definition of a given symbol.
    """

    def apply(
        self,
        name_path: str,
        relative_path: str,
        body: str,
    ) -> str:
        """
        Use this to insert code after a class/method/function definition.
        Don't use to insert after assignments (constants, fields).

        :param name_path: name path of the symbol after which to insert content
        :param relative_path: the relative path to the file containing the symbol
        :param body: the body/content to be inserted. The inserted code shall begin with the next line after
            the symbol.
        """
        with self.diagnostics_context(relative_path) as diagnostics_context:
            result = self._api().insert_after_symbol(name_path, relative_path, body)
            return diagnostics_context.format_result(result)


class InsertBeforeSymbolTool(EditingToolWithDiagnostics, ToolMarkerSymbolicEdit, EditApiMixin):
    """
    Inserts content before the beginning of the definition of a given symbol.
    """

    def apply(
        self,
        name_path: str,
        relative_path: str,
        body: str,
    ) -> str:
        """
        Inserts the given content before the beginning of the definition of the given symbol (via the symbol's location).
        A typical use case is to insert a new class, function, method, field or variable assignment; or
        a new import statement before the first symbol in the file.

        :param name_path: name path of the symbol before which to insert content
        :param relative_path: the relative path to the file containing the symbol
        :param body: the body/content to be inserted before the line in which the referenced symbol is defined
        """
        with self.diagnostics_context(relative_path) as diagnostics_context:
            result = self._api().insert_before_symbol(name_path, relative_path, body)
            return diagnostics_context.format_result(result)


class RenameSymbolTool(Tool, ToolMarkerSymbolicEdit, LspApiMixin):
    """
    Renames a symbol throughout the codebase using language server refactoring capabilities.
    For JB, we use a separate tool.
    """

    def apply(
        self,
        name_path: str,
        relative_path: str,
        new_name: str,
    ) -> str:
        """
        Renames the symbol with the given `name_path` to `new_name` throughout the entire codebase.
        In one call, this updates the declaration and all references that resolve to the symbol, including
        short names made available by an import. Other symbols with the same name are not affected.
        If the file name has to match the symbol (e.g. for MATLAB functions), the file is renamed as well.
        Mentions in comments may remain.
        Note: for languages with method overloading, like Java, name_path may have to include a method's
        signature to uniquely identify a method.

        :param name_path: name path of the symbol to rename
        :param relative_path: the relative path to the file containing the symbol to rename
        :param new_name: the new name for the symbol
        :return: result summary indicating success or failure
        """
        return self._api().rename_symbol(name_path, relative_path, new_name)


class SafeDeleteSymbol(Tool, ToolMarkerSymbolicEdit, LspApiMixin):
    """
    Deletes a symbol safely if it has no remaining references.
    """

    def apply(
        self,
        name_path_pattern: str,
        relative_path: str,
    ) -> str:
        """
        Deletes the symbol if it is safe to do so (i.e., if there are no references to it)
        or returns a list of references to it.

        :param name_path_pattern: name path of the symbol to delete
        :param relative_path: the relative path to the file containing the symbol to delete
        """
        return self._api().safe_delete_symbol(name_path_pattern, relative_path)

    @classmethod
    def get_param_aliases(cls) -> dict[str, str]:
        return {"name_path": "name_path_pattern"}


class FormatFileTool(Tool, ToolMarkerSymbolicEdit, LspApiMixin):
    """
    Formats a source file (or line range) using the language server's canonical formatter.
    """

    def apply(
        self,
        relative_path: str,
        start_line: int | None = None,
        end_line: int | None = None,
        tab_size: int = 4,
        insert_spaces: bool = True,
        dry_run: bool = False,
        max_answer_chars: int = -1,
    ) -> str:
        """
        Formats ``relative_path`` (or an inclusive 0-based line range) using the language server's
        canonical formatter (for MATLAB, MATLAB's own ``formatCode.m``).

        :param relative_path: repository-relative path to the file to format.
        :param start_line: optional 0-based inclusive start line for range formatting.
        :param end_line: optional 0-based inclusive end line for range formatting.
        :param tab_size: spaces per indentation level (default 4).
        :param insert_spaces: indent using spaces instead of tabs (default True).
        :param dry_run: if True, preview the unified diff without modifying disk.
        :param max_answer_chars: max result length; -1 for default.
        :return: summary of formatting changes (or diff preview on dry run).
        """
        relative_path = self._sanitize_input_param(relative_path)
        return (
            self._api()
            .format_file(
                relative_path,
                start_line=start_line,
                end_line=end_line,
                tab_size=tab_size,
                insert_spaces=insert_spaces,
                dry_run=dry_run,
                max_answer_chars=max_answer_chars,
            )
            .represent()
        )


class GetCodeActionsTool(Tool, ToolMarkerSymbolicRead, LspApiMixin):
    """
    Lists available LSP code actions (quick-fixes and refactorings) for a file or line range.
    """

    def apply(
        self,
        relative_path: str,
        start_line: int | None = None,
        end_line: int | None = None,
        only_kinds: list[str] | None = None,
        max_answer_chars: int = -1,
    ) -> str:
        """
        Lists available LSP code actions (e.g. MLINT ``(CAN FIX)`` quick-fixes, linter fixes,
        or refactorings) with their stable ``action_id`` for use with ``apply_code_action``.

        :param relative_path: repository-relative path to inspect.
        :param start_line: optional 0-based inclusive start line.
        :param end_line: optional 0-based inclusive end line.
        :param only_kinds: optional list of LSP CodeActionKind filters (e.g. ``["quickfix"]``).
        :param max_answer_chars: max result length; -1 for default.
        :return: JSON summary of available code actions with ``action_id``, ``title``, ``kind``,
            and whether each action carries a client-applicable ``WorkspaceEdit``.
        """
        relative_path = self._sanitize_input_param(relative_path)
        return (
            self._api()
            .get_code_actions(
                relative_path,
                start_line=start_line,
                end_line=end_line,
                only_kinds=only_kinds,
                max_answer_chars=max_answer_chars,
            )
            .represent()
        )


class ApplyCodeActionTool(Tool, ToolMarkerSymbolicEdit, LspApiMixin):
    """
    Applies a uniquely matched LSP code action's ``WorkspaceEdit`` transactionally.
    """

    def apply(
        self,
        relative_path: str,
        action_id: str | None = None,
        title: str | None = None,
        start_line: int | None = None,
        end_line: int | None = None,
        only_kinds: list[str] | None = None,
        dry_run: bool = False,
        max_answer_chars: int = -1,
    ) -> str:
        """
        Applies an LSP code action selected by ``action_id`` (preferred, from ``get_code_actions``)
        or exact ``title``. Refuses ambiguous matches and command-only actions without a ``WorkspaceEdit``.

        :param relative_path: repository-relative path containing the diagnostic/code action.
        :param action_id: stable ``action_id`` returned by ``get_code_actions``.
        :param title: exact code action title (when ``action_id`` is omitted).
        :param start_line: optional 0-based inclusive start line narrowing action lookup.
        :param end_line: optional 0-based inclusive end line narrowing action lookup.
        :param only_kinds: optional list of LSP CodeActionKind filters.
        :param dry_run: if True, preview the unified diff without modifying disk.
        :param max_answer_chars: max result length; -1 for default.
        :return: summary of applied edits (or diff preview on dry run).
        """
        relative_path = self._sanitize_input_param(relative_path)
        action_id = self._sanitize_input_param(action_id) if action_id is not None else None
        title = self._sanitize_input_param(title) if title is not None else None
        return (
            self._api()
            .apply_code_action(
                relative_path,
                action_id=action_id,
                title=title,
                start_line=start_line,
                end_line=end_line,
                only_kinds=only_kinds,
                dry_run=dry_run,
                max_answer_chars=max_answer_chars,
            )
            .represent()
        )


class FindImpactedTestsTool(Tool, ToolMarkerSymbolicRead, LspApiMixin):
    """
    Finds tests statically impacted by changes to source files or symbols without executing user tests.
    """

    def apply(
        self,
        relative_paths: list[str] | None = None,
        name_paths: list[str] | None = None,
        from_git_diff: bool = False,
        max_depth: int = 4,
        max_nodes: int = 128,
        require_complete: bool = False,
        max_answer_chars: int = -1,
    ) -> str:
        """
        Traces reverse references, overrides/subtypes, and call-hierarchy callers from the changed files
        or symbols to identify statically impacted tests and suggest a process-isolated CLI test command.

        Reports tri-state completeness (``complete``, ``partial``, ``unsupported``) together with any
        ``frontier_gaps`` (partial reference frontiers, untyped/dynamic dispatch, depth/node caps) so you
        know when a full test suite run is still required.

        :param relative_paths: optional list of repository-relative changed source file paths.
        :param name_paths: optional list of symbol name paths within ``relative_paths`` (single file for
            multiple ``name_paths``, or paired 1:1 with ``relative_paths``).
        :param from_git_diff: if True (and ``relative_paths`` is omitted), discover modified tracked files
            from ``git status``.
        :param max_depth: maximum reverse BFS hops from seed symbols (default 4, max 12).
        :param max_nodes: maximum distinct symbols visited during BFS (default 128, max 1024).
        :param require_complete: if True, raise an error when ``status != "complete"``.
        :param max_answer_chars: max result length; -1 for default.
        :return: structured JSON summary of impacted tests, completeness status, frontier gaps, and
            process-isolated suggested command.
        """
        sanitized_paths = (
            [self._sanitize_input_param(p) if isinstance(p, str) else p for p in relative_paths]
            if isinstance(relative_paths, list)
            else relative_paths
        )
        sanitized_names = (
            [self._sanitize_input_param(n) if isinstance(n, str) else n for n in name_paths] if isinstance(name_paths, list) else name_paths
        )
        return (
            self._api()
            .find_impacted_tests(
                relative_paths=sanitized_paths,
                name_paths=sanitized_names,
                from_git_diff=from_git_diff,
                max_depth=max_depth,
                max_nodes=max_nodes,
                require_complete=require_complete,
                max_answer_chars=max_answer_chars,
            )
            .represent()
        )

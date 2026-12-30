"""
Configuration objects for language servers
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import importlib
import logging
import os
import re
import stat
import threading
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, Self

from solidlsp.util.file_scan import FileVersion

if TYPE_CHECKING:
    from solidlsp import SolidLanguageServer

log = logging.getLogger(__name__)


class FilenameMatcher:
    _SHEBANG_READ_BYTES = 256
    """bytes of an extensionless file read to look for a shebang line — `#!` plus an interpreter path fits comfortably"""

    def __init__(
        self,
        *file_extensions: str,
        case_sensitive: bool = True,
        shebang_interpreters: Sequence[str] = (),
        watch_only_extensions: tuple[str, ...] = (),
    ) -> None:
        """
        :param file_extensions: file extensions, e.g., `.py, .yml`
        :param case_sensitive: whether the file extensions are case-sensitive.
        :param watch_only_extensions: additional suffixes that affect resolution without providing source text
        :param shebang_interpreters: interpreter names (e.g. `python`, `bash`) that route an EXTENSIONLESS script to this
            language by its shebang line (`#!/usr/bin/env python3`, `#!/bin/bash`). A name is matched against the shebang's
            interpreter with a trailing version stripped (`python3.12` -> `python`), after resolving `env` (and its `-S`
            and `VAR=value` arguments). Read only by :meth:`is_relevant_file`, and only for a file that exists;
            :meth:`is_relevant_filename` decides by the name alone and never reads a file.
        """
        self._file_extensions = list(set(file_extensions)) if case_sensitive else list(set(ext.lower() for ext in file_extensions))
        self._case_sensitive = case_sensitive
        self.watch_only_extensions = watch_only_extensions
        self._shebang_interpreters = tuple(shebang_interpreters)
        self._shebang_verdicts: dict[str, tuple[FileVersion, bool]] = {}
        """Cache the interpreter match for each file version during traversal."""
        # Snapshot of the initial configuration, used by ``reset``. Relevant for matchers that are
        # per-language singletons (see ``LanguageServerId.get_source_fn_matcher``): extensions added
        # via ``add_extensions`` for one project must not leak into the next, so the singleton is reset
        # to this snapshot at every language server initialisation.
        self._initial_file_extensions = list(self._file_extensions)

    def reset(self) -> None:
        """
        Restore the matcher to its initial set of extensions (as provided at construction).

        Undoes any extensions added via :meth:`add_extensions`. Intended for the per-language
        singleton matchers, which are reset at the start of every language server initialisation so
        that a previous project's reconfiguration does not leak into a newly activated one.
        """
        self._file_extensions = list(self._initial_file_extensions)

    def copy(self) -> "FilenameMatcher":
        """
        Return an independent copy of this matcher with its own extension set and shebang cache.
        """
        cloned = FilenameMatcher(
            *self._file_extensions,
            case_sensitive=self._case_sensitive,
            shebang_interpreters=self._shebang_interpreters,
            watch_only_extensions=self.watch_only_extensions,
        )
        cloned._initial_file_extensions = list(self._initial_file_extensions)
        return cloned

    @property
    def file_extensions(self) -> list[str]:
        """The file extensions currently registered with this matcher, including any added via
        :meth:`add_extensions`. Returned as a copy.
        """
        return list(self._file_extensions)

    def add_extensions(self, *file_extensions: str) -> None:
        """
        Add further file extensions to this matcher (idempotent).

        This is intended for matchers that are per-language singletons, i.e. those returned by
        :meth:`LanguageServerId.get_source_fn_matcher`: extensions that a user
        configures for a language server (e.g. ``.cgi`` for Perl) can be added here so that every
        consumer of the matcher — symbol index traversal, ignore checks, language composition —
        treats the same set of files as sources, staying in sync with the language server.

        :param file_extensions: the additional file extensions, e.g. ``.cgi``
        """
        for ext in file_extensions:
            norm = ext if self._case_sensitive else ext.lower()
            if norm not in self._file_extensions:
                self._file_extensions.append(norm)

    def is_relevant_filename(self, fn: str) -> bool:
        """
        :param fn: a filename, optionally with its path
        :return: whether the filename carries one of the registered extensions. Decided by the name alone — no file is
            ever read, so a bare filename is as good as a full path; :meth:`is_relevant_file` is the question to ask
            when the file itself is at hand (an extensionless script is routed by its shebang line only there)
        """
        if not self._case_sensitive:
            fn = fn.lower()
        for ext in self._file_extensions:
            if fn.endswith(ext):
                return True
        return False

    def is_watch_only_file(self, path: str) -> bool:
        """Whether the server needs a change event without opening the file as source."""
        return path.endswith(self.watch_only_extensions)

    def is_watched_file(self, path: str) -> bool:
        """Whether changes to this source or resolution dependency need a workspace notification."""
        return self.is_watch_only_file(path) or self.is_relevant_file(path)

    def is_relevant_file(self, path: str) -> bool:
        """
        :param path: the path of a file — absolute, or relative to the working directory
        :return: whether the file is a source file of this matcher's language: its name carries one of the registered
            extensions (:meth:`is_relevant_filename`), or it is an existing file without an extension whose shebang line
            names one of the language's interpreters (`shebang_interpreters`). This is the one method that may read
            the file, which is why it takes a path rather than a filename.
        """
        return self.is_relevant_filename(path) or self._matches_shebang(path)

    @property
    def shebang_interpreters(self) -> tuple[str, ...]:
        """The interpreter names that route an extensionless script to this matcher's language by its shebang line."""
        return self._shebang_interpreters

    def _matches_shebang(self, path: str) -> bool:
        """
        Whether `path` is an existing EXTENSIONLESS file whose first line is a shebang naming one of this matcher's
        interpreters — the way `dev`, `bin/check-*` and the like are Python or shell scripts without saying so in
        their name. Anything with an extension is decided by the extension alone; a path that does not exist (a bare
        filename among them) or is not a file cannot be read and does not match.
        """
        if not self._shebang_interpreters or os.path.splitext(os.path.basename(path))[1]:
            return False
        try:
            info = os.stat(path)
        except OSError:
            return False  # not an existing path (a bare filename, a directory that vanished): nothing to sniff
        if not stat.S_ISREG(info.st_mode):
            return False
        version = FileVersion.from_stat(info)
        cached = self._shebang_verdicts.get(path)
        if cached is not None and cached[0] == version:
            return cached[1]
        verdict = self._shebang_interpreter_of(path) in self._shebang_interpreters
        self._shebang_verdicts[path] = (version, verdict)
        return verdict

    @classmethod
    def _shebang_interpreter_of(cls, fn: str) -> str | None:
        """The interpreter a file's shebang line names, versionless (`python3.12` -> `python`), or None without one."""
        try:
            with open(fn, "rb") as f:
                first_line = f.readline(cls._SHEBANG_READ_BYTES)
        except OSError:
            return None
        if not first_line.startswith(b"#!"):
            return None
        tokens = first_line[2:].decode("utf-8", errors="replace").split()
        if tokens and os.path.basename(tokens[0]) == "env":
            # `#!/usr/bin/env -S python3 -u` / `#!/usr/bin/env FOO=1 python3`: the interpreter is the first
            # argument that is neither an env option nor an assignment
            tokens = [t for t in tokens[1:] if not t.startswith("-") and "=" not in t]
        if not tokens:
            return None
        return re.sub(r"[\d.]+$", "", os.path.basename(tokens[0]))

    def string_contains_relevant_filename(self, string: str) -> bool:
        """:return: whether ``string`` contains an occurrence of any registered extension as
        a *complete* extension — i.e. the extension must either end the string or be followed
        by a non-extension-character (anything other than a letter, digit, or underscore).
        """
        if not self._case_sensitive:
            string = string.lower()
        for ext in self._file_extensions:
            if re.search(rf"{re.escape(ext)}(?:\W|$)", string):
                return True
        return False


class LanguageServerIdLike(Protocol):
    """
    Protocol defining the interface for language server identifiers,
    which can be either a :class:`LanguageServerId` enum member or any other object that implements the same methods.
    For language server adapters defined outside the SolidLSP library, use :class:`ExternalLanguageServerId`.
    """

    def get_key(self) -> str:
        """
        :return: the string key which identifies this language server in configuration files
        """

    def get_source_fn_matcher(self) -> FilenameMatcher:
        pass

    def get_ls_class(self) -> type["SolidLanguageServer"]:
        pass

    def get_priority(self) -> int:
        pass

    def supports_implementation_request(self) -> bool:
        return self.get_ls_class().supports_implementation_request()


_TS_EXTENSIONS = (".ts", ".mts", ".cts")
_TSX_EXTENSIONS = (".tsx", ".mtsx", ".ctsx")
_JS_EXTENSIONS = (".js", ".mjs", ".cjs")
_JSX_EXTENSIONS = (".jsx", ".mjsx", ".cjsx")
_CPP_EXTENSIONS = (
    # from llvm-project/clang/lib/Driver/Types.cpp, types::lookupTypeForExtension:
    # C
    ".c",
    ".h",
    # C++
    ".c++",
    ".cc",
    ".cp",
    ".cpp",
    ".cxx",
    ".hh",
    ".hpp",
    ".hxx",
    # C++ include files
    ".inl",
    ".ipp",
    ".tpp",
    ".txx",
    # Objective-C
    ".m",
    ".mm",
    # Arduino sketch: not in clang's extension table, but it is C++.
    # The project must tell clangd so (a .clangd with CompileFlags Add: [-xc++], or a compile DB),
    # since the clang driver can't infer a job from .ino.
    ".ino",
)

_TYPESCRIPT_FILES = FilenameMatcher(*_TS_EXTENSIONS, *_TSX_EXTENSIONS, *_JS_EXTENSIONS, *_JSX_EXTENSIONS)
_PYTHON_FILES = FilenameMatcher(".py", ".pyi", shebang_interpreters=("python", "pypy"))
_PHP_FILES = FilenameMatcher(".php", ".phtml")  # .phtml is a standard (yet outdated) extension for PHP sources


@dataclass(frozen=True)
class _Definition:
    """
    Defines a language server which is directly supported by SolidLSP.
    """

    key: str
    """the string which identifies the language server in configuration files"""

    implementation: str
    """
    the class which implements the language server, given as `<module>:<class>` with the module's name relative to
    `solidlsp.language_servers`. The module is imported only if the language server is used.
    """

    source_fn_matcher: FilenameMatcher
    """matches the language's source files"""

    is_secondary: bool = False
    """whether another language server is the default for the language or its file extensions"""

    is_experimental: bool = False
    """whether the language server is potentially not robust, such that users must enable it explicitly"""

    is_superset: bool = False
    """whether the language's files include the files of another language, which takes precedence in case of a tie"""

    is_programming_language: bool = True


class LanguageServerId(Enum):
    """
    Enumeration of language servers directly supported by SolidLSP.

    The value of an item is the key which identifies the language server in configuration files.
    """

    _definition: _Definition
    _source_fn_matcher: FilenameMatcher

    def __new__(cls, definition: _Definition) -> Self:
        item = object.__new__(cls)
        item._value_ = definition.key
        item._definition = definition
        # use an own matcher for each item, because matchers can be configured
        item._source_fn_matcher = definition.source_fn_matcher.copy()
        return item

    CSHARP = _Definition("csharp", "csharp_language_server:CSharpLanguageServer", FilenameMatcher(".cs"))
    VBNET = _Definition(
        "vbnet",
        "vbnet_language_server:VBNetLanguageServer",
        FilenameMatcher(".vb", ".cs"),
        is_superset=True,  # also matches .cs, so mixed VB/C# solutions share one Roslyn instance
    )
    PYTHON = _Definition("python", "pyright_server:PyrightServer", _PYTHON_FILES)
    RUST = _Definition("rust", "rust_analyzer:RustAnalyzer", FilenameMatcher(".rs"))
    JAVA = _Definition("java", "eclipse_jdtls:EclipseJDTLS", FilenameMatcher(".java"))
    KOTLIN = _Definition("kotlin", "kotlin_language_server:KotlinLanguageServer", FilenameMatcher(".kt", ".kts"))
    TYPESCRIPT = _Definition("typescript", "typescript_language_server:TypeScriptLanguageServer", _TYPESCRIPT_FILES)
    GO = _Definition("go", "gopls:Gopls", FilenameMatcher(".go"))
    RUBY = _Definition("ruby", "ruby_lsp:RubyLsp", FilenameMatcher(".rb", ".erb", shebang_interpreters=("ruby",)))
    DART = _Definition("dart", "dart_language_server:DartLanguageServer", FilenameMatcher(".dart"))
    CPP = _Definition(
        "cpp",
        "clangd_language_server:ClangdLanguageServer",
        FilenameMatcher(
            *_CPP_EXTENSIONS,
            # C++20 module interface files
            ".c++m",
            ".cppm",
            ".cxxm",
            ".ixx",
            # CUDA
            ".cu",
            # HIP
            ".hip",
            # OpenCL
            ".cl",
            ".clcpp",
            case_sensitive=False,
        ),
    )
    CPP_CCLS = _Definition(
        "cpp_ccls",
        "ccls_language_server:CCLS",
        FilenameMatcher(*_CPP_EXTENSIONS, case_sensitive=False),
        is_secondary=True,
    )
    PHP = _Definition("php", "intelephense:Intelephense", _PHP_FILES)
    PHP_DEVSENSE = _Definition(
        "php_devsense",
        "devsense_php_language_server:DevsensePHPLanguageServer",
        _PHP_FILES,
        is_secondary=True,
    )
    R = _Definition("r", "r_language_server:RLanguageServer", FilenameMatcher(".R", ".r", ".Rmd", ".Rnw"))
    PERL = _Definition(
        "perl",
        "perl_language_server:PerlLanguageServer",
        FilenameMatcher(".pl", ".pm", ".t", shebang_interpreters=("perl",)),
    )
    CLOJURE = _Definition(
        "clojure",
        "clojure_lsp:ClojureLSP",
        FilenameMatcher(".clj", ".cljs", ".cljc", ".edn"),  # codespell:ignore edn
    )
    ELIXIR = _Definition("elixir", "elixir_tools.elixir_tools:ElixirTools", FilenameMatcher(".ex", ".exs"))
    ELM = _Definition("elm", "elm_language_server:ElmLanguageServer", FilenameMatcher(".elm"))
    TERRAFORM = _Definition("terraform", "terraform_ls:TerraformLS", FilenameMatcher(".tf", ".tfvars", ".tfstate"))
    SWIFT = _Definition("swift", "sourcekit_lsp:SourceKitLSP", FilenameMatcher(".swift"))
    BASH = _Definition(
        "bash",
        "bash_language_server:BashLanguageServer",
        FilenameMatcher(".sh", ".bash", shebang_interpreters=("bash", "sh", "zsh", "dash", "ksh")),
    )
    CRYSTAL = _Definition("crystal", "crystal_language_server:CrystalLanguageServer", FilenameMatcher(".cr"))
    CUE = _Definition("cue", "cue_language_server:CueLanguageServer", FilenameMatcher(".cue"))
    ZIG = _Definition("zig", "zls:ZigLanguageServer", FilenameMatcher(".zig", ".zon"))
    LUA = _Definition("lua", "lua_ls:LuaLanguageServer", FilenameMatcher(".lua"))
    LUA_EMMYLUA = _Definition(
        "lua_emmylua",
        "emmylua_ls:EmmyLuaLanguageServer",
        FilenameMatcher(".lua"),
        is_experimental=True,
    )
    """Experimental EmmyLua Analyzer Rust backend for Lua projects."""
    LUAU = _Definition("luau", "luau_lsp:LuauLanguageServer", FilenameMatcher(".luau"))
    """Luau Language Server for Roblox's Luau language (typed Lua 5.1 superset).
    Uses luau-lsp by JohnnyMorganz. Automatically downloads the binary if not found.
    Supports .luau files. Configure via .luaurc in the project root.
    """
    NIX = _Definition("nix", "nixd_ls:NixLanguageServer", FilenameMatcher(".nix"))
    ERLANG = _Definition(
        "erlang",
        "erlang_language_server:ErlangLanguageServer",
        FilenameMatcher(".erl", ".hrl", ".escript", ".config", ".app", ".app.src"),
    )
    OCAML = _Definition("ocaml", "ocaml_lsp_server:OcamlLanguageServer", FilenameMatcher(".ml", ".mli", ".re", ".rei"))
    AL = _Definition("al", "al_language_server:ALLanguageServer", FilenameMatcher(".al", ".dal"))
    FSHARP = _Definition("fsharp", "fsharp_language_server:FSharpLanguageServer", FilenameMatcher(".fs", ".fsx", ".fsi"))
    REGO = _Definition("rego", "regal_server:RegalLanguageServer", FilenameMatcher(".rego"))
    SCALA = _Definition("scala", "scala_language_server:ScalaLanguageServer", FilenameMatcher(".scala", ".sbt"))
    JULIA = _Definition("julia", "julia_server:JuliaLanguageServer", FilenameMatcher(".jl"))
    FORTRAN = _Definition(
        "fortran",
        "fortran_language_server:FortranLanguageServer",
        FilenameMatcher(".f90", ".f95", ".f03", ".f08", ".f", ".for", ".fpp", case_sensitive=False),
    )
    HASKELL = _Definition("haskell", "haskell_language_server:HaskellLanguageServer", FilenameMatcher(".hs", ".lhs"))
    HAXE = _Definition("haxe", "haxe_language_server:HaxeLanguageServer", FilenameMatcher(".hx"))
    """Haxe language server using vshaxe/haxe-language-server.
    Requires Haxe compiler (3.4.0+) and Node.js.
    Discovered from system PATH or vshaxe VSCode extension, otherwise downloaded from Open VSX.
    """
    LEAN4 = _Definition("lean4", "lean4_language_server:Lean4LanguageServer", FilenameMatcher(".lean"))
    GROOVY = _Definition(
        "groovy",
        "groovy_language_server:GroovyLanguageServer",
        FilenameMatcher(".groovy", ".gvy"),
        is_experimental=True,
    )
    VUE = _Definition(
        "vue",
        "vue_language_server:VueLanguageServer",
        FilenameMatcher(".vue", *_TS_EXTENSIONS, *_TSX_EXTENSIONS, *_JS_EXTENSIONS, *_JSX_EXTENSIONS),
        is_superset=True,  # of TypeScript/JavaScript
    )
    SVELTE = _Definition(
        "svelte",
        "svelte_language_server:SvelteLanguageServer",
        FilenameMatcher(".svelte", *_TS_EXTENSIONS, *_JS_EXTENSIONS),
        is_superset=True,  # of TypeScript/JavaScript
    )
    """Svelte language server using svelte-language-server.
    Supports .svelte Single File Components plus TypeScript and JavaScript
    files in Svelte projects. Requires Node.js v18+ and npm.
    """
    ASTRO = _Definition(
        "astro",
        "astro_language_server:AstroLanguageServer",
        FilenameMatcher(".astro", *_TS_EXTENSIONS, *_JS_EXTENSIONS),
        is_superset=True,  # of TypeScript/JavaScript
    )
    """Astro language server using @astrojs/language-server.
    Supports .astro Single File Components plus TypeScript and JavaScript
    files in Astro projects. Requires Node.js v18+ and npm.
    """
    POWERSHELL = _Definition("powershell", "powershell_language_server:PowerShellLanguageServer", FilenameMatcher(".ps1", ".psm1", ".psd1"))
    PASCAL = _Definition("pascal", "pascal_server:PascalLanguageServer", FilenameMatcher(".pas", ".pp", ".lpr", ".dpr", ".dpk", ".inc"))
    """Pascal Language Server (pasls) for Free Pascal and Lazarus projects.
    Automatically downloads pasls binary. Requires FPC for full functionality.
    Set PP and FPCDIR environment variables for source navigation.
    """
    MATLAB = _Definition(
        "matlab",
        "matlab_language_server:MatlabLanguageServer",
        FilenameMatcher(".m", ".M", ".mlx", ".mlapp", watch_only_extensions=(".p", ".P")),
    )
    """MATLAB language server using the maintained MATLAB Language Server protocol.
    Requires MATLAB R2026a or later, Node.js, and ls_specific_settings.matlab.server_script.
    Set MATLAB_PATH environment variable or configure matlab_path in ls_specific_settings.
    """
    MSL = _Definition("msl", "msl_language_server:MslLanguageServer", FilenameMatcher(".mrc"))
    """mIRC Scripting Language (mSL) language server.
    Supports .mrc files used in mIRC and AdiIRC IRC clients.
    Uses a custom LSP server based on pygls. Automatically sets up
    a virtual environment with pygls dependencies on first use.
    """
    BSL = _Definition("bsl", "bsl_language_server:BSLLanguageServer", FilenameMatcher(".bsl", ".os"))
    """BSL Language Server for 1C:Enterprise and OneScript languages.
    Uses bsl-language-server by 1c-syntax. Automatically downloads the JAR.
    Supports .bsl and .os files. Requires Java 21+ on PATH.
    """
    ADA = _Definition("ada", "ada_language_server:AdaLanguageServer", FilenameMatcher(".ads", ".adb", ".ada", case_sensitive=False))
    """Ada / SPARK language server using AdaCore's Ada Language Server (ALS).
    Supports .ads (specs), .adb (bodies), and .ada files. Auto-downloads the
    ALS binary from AdaCore's GitHub releases. Works best with a .gpr GNAT
    project file at the repository root. SPARK files are handled transparently
    by the same server, since SPARK is distinguished by pragmas/aspects in
    source rather than by file extension.
    """
    GDSCRIPT = _Definition("gdscript", "godot_language_server:GodotLanguageServer", FilenameMatcher(".gd", ".gdscript"))
    """GDScript language server for Godot Engine projects (Godot 3 and 4).
    Connects to the Godot editor's built-in LSP server over TCP (port 6008).
    The editor must already be running with its built-in LSP enabled (default).
    Supports .gd and .gdscript files.
    """
    QML = _Definition("qml", "qml_language_server:QmlLanguageServer", FilenameMatcher(".qml"))
    """QML language server using Qt's qmlls (or qmlls6).
    Supports .qml files. Requires Qt 6 installation providing qmlls on PATH.
    See https://doc.qt.io/qt-6/qtqml-tooling-qmlls.html
    """
    GLEAM = _Definition("gleam", "gleam_language_server:GleamLanguageServer", FilenameMatcher(".gleam"))
    """Gleam language server bundled with the Gleam compiler (`gleam lsp`).
    Supports .gleam files. Requires the `gleam` binary on PATH.
    See https://gleam.run/getting-started/installing/ for installation.
    """
    NEXTFLOW = _Definition(
        "nextflow",
        "nextflow_language_server:NextflowLanguageServer",
        # only scripts: the language server also handles .config files, but it provides no symbols for them, so treating
        # them as source files would only pollute the symbol index
        FilenameMatcher(".nf"),
    )
    """Nextflow language server (https://github.com/nextflow-io/language-server), the one that backs the
    official VS Code extension. Supports .nf scripts (Nextflow .config files are parsed by the server, but
    it reports no symbols for them, so they are not treated as source files here).
    Automatically downloads the language server JAR; requires Java 17+ (JAVA_HOME or 'java' on PATH).
    """
    WOLFRAM = _Definition("wolfram", "wolfram_language_server:WolframLanguageServer", FilenameMatcher(".wl", ".wls"))
    """Wolfram Language server using the official WolframResearch LSPServer paclet.
    Requires Wolfram Mathematica 13.0+ or Wolfram Engine 12.1+.
    Set WOLFRAM_PATH environment variable or configure ls_path in ls_specific_settings.
    """
    # Experimental or deprecated Language Servers
    TYPESCRIPT_VTS = _Definition(
        "typescript_vts",
        "vts_language_server:VtsLanguageServer",
        _TYPESCRIPT_FILES,
        is_secondary=True,
    )
    """Use the typescript language server through the natively bundled vscode extension via https://github.com/yioneko/vtsls"""
    TYPESCRIPT_TSGO = _Definition(
        "typescript_tsgo",
        "tsgo_language_server:TsgoLanguageServer",
        _TYPESCRIPT_FILES,
        is_secondary=True,
    )
    """Native language server of TypeScript 7 (``tsc --lsp``) for TypeScript (instead of typescript-language-server, which is the default)"""
    PYTHON_JEDI = _Definition(
        "python_jedi",
        "jedi_server:JediServer",
        _PYTHON_FILES,
        is_secondary=True,
    )
    """Jedi language server for Python (instead of pyright, which is the default)"""
    PYTHON_TY = _Definition(
        "python_ty",
        "ty_server:TyLanguageServer",
        _PYTHON_FILES,
        is_secondary=True,
    )
    """Ty language server for Python (instead of pyright, which is the default)."""
    PYTHON_PYREFLY = _Definition(
        "python_pyrefly",
        "pyrefly_server:PyreflyLanguageServer",
        _PYTHON_FILES,
        is_secondary=True,
    )
    """Pyrefly language server for Python (instead of pyright, which is the default)."""
    PYTHON_BASEDPYRIGHT = _Definition(
        "python_basedpyright",
        "basedpyright_server:BasedPyrightLanguageServer",
        _PYTHON_FILES,
        is_secondary=True,
    )
    """BasedPyright language server for Python (instead of pyright, which is the default)."""
    CSHARP_OMNISHARP = _Definition(
        "csharp_omnisharp",
        "omnisharp:OmniSharp",
        FilenameMatcher(".cs"),
        is_secondary=True,
    )
    """OmniSharp language server for C# (instead of the default csharp-ls by microsoft).
    Currently has problems with finding references, and generally seems less stable and performant.
    """
    RUBY_SOLARGRAPH = _Definition(
        "ruby_solargraph",
        "solargraph:Solargraph",
        FilenameMatcher(".rb", shebang_interpreters=("ruby",)),
        is_secondary=True,
    )
    """Solargraph language server for Ruby (legacy, experimental).
    Use Language.RUBY (ruby-lsp) for better performance and modern LSP features.
    """
    PHP_PHPACTOR = _Definition(
        "php_phpactor",
        "phpactor:PhpactorServer",
        _PHP_FILES,
        is_secondary=True,
    )
    """Phpactor language server for PHP (instead of Intelephense, which is the default).
    Requires PHP 8.1+ on the system. Fully open-source (MIT license).
    """
    PHP_PHPANTOM = _Definition(
        "php_phpantom",
        "phpantom:PHPantomServer",
        _PHP_FILES,
        is_secondary=True,
    )
    """PHPantom language server for PHP (instead of Intelephense, which is the default).
    Uses the open-source Rust-based phpantom_lsp binary and can be auto-downloaded.
    """
    JULIA_FATOU = _Definition(
        "julia_fatou",
        "fatou_language_server:FatouLanguageServer",
        FilenameMatcher(".jl"),
        is_secondary=True,
    )
    """Fatou language server for Julia (instead of LanguageServer.jl, which is the default)."""
    MARKDOWN = _Definition(
        "markdown",
        "marksman:Marksman",
        FilenameMatcher(".md", ".markdown"),
        is_programming_language=False,
    )
    """Marksman language server for Markdown (experimental).
    Must be explicitly specified as the main language, not auto-detected.
    This is an edge case primarily useful when working on documentation-heavy projects.
    """
    LATEX = _Definition(
        "latex",
        "texlab_language_server:TexlabLanguageServer",
        FilenameMatcher(".tex", ".bib", ".sty", ".cls"),
        is_programming_language=False,
    )
    """texlab language server for LaTeX/BibTeX (experimental).
    Must be explicitly specified as the main language, not auto-detected.
    Provides sectioning-hierarchy document symbols plus label/citation definitions and references.
    """
    YAML = _Definition(
        "yaml",
        "yaml_language_server:YamlLanguageServer",
        FilenameMatcher(".yaml", ".yml"),
        is_programming_language=False,
    )
    """YAML language server (experimental).
    Must be explicitly specified as the main language, not auto-detected.
    """
    JSON = _Definition(
        "json",
        "json_language_server:JsonLanguageServer",
        FilenameMatcher(".json", ".jsonc"),
        is_programming_language=False,
    )
    """JSON language server using vscode-json-languageserver (experimental).
    Provides document symbol navigation and hover for JSON files.
    Must be explicitly specified as the main language, not auto-detected.
    Requires Node.js and npm.
    """
    TOML = _Definition(
        "toml",
        "taplo_server:TaploServer",
        FilenameMatcher(".toml"),
        is_programming_language=False,
    )
    """TOML language server using Taplo.
    Supports TOML validation, formatting, and schema support.
    """
    HLSL = _Definition(
        "hlsl",
        "hlsl_language_server:HlslLanguageServer",
        FilenameMatcher(
            ".hlsl",
            ".hlsli",
            ".fx",
            ".fxh",
            ".cginc",
            ".compute",
            ".shader",
            ".glsl",
            ".vert",
            ".frag",
            ".geom",
            ".tesc",
            ".tese",
            ".comp",
            ".wgsl",
        ),
    )
    """Shader language server using shader-language-server (antaalt/shader-sense).
    Supports .hlsl, .hlsli, .fx, .fxh, .cginc, .compute, .shader, .glsl, .vert, .frag, .geom, .tesc, .tese, .comp, .wgsl files.
    Automatically downloads shader-language-server binary.
    """
    SYSTEMVERILOG = _Definition(
        "systemverilog",
        "systemverilog_server:SystemVerilogLanguageServer",
        FilenameMatcher(".sv", ".svh", ".v", ".vh"),
    )
    """SystemVerilog language server using verible-verilog-ls.
    Supports .sv, .svh, .v, .vh files.
    Automatically downloads verible binary.
    """
    SOLIDITY = _Definition(
        "solidity",
        "solidity_language_server:SolidityLanguageServer",
        FilenameMatcher(".sol"),
        is_experimental=True,
    )
    """Solidity language server using the Nomic Foundation Solidity Language Server
    (@nomicfoundation/solidity-language-server).
    Supports .sol files. Provides go-to-definition, find references, document symbols,
    hover, and diagnostics. Requires Node.js and npm.
    Works best with a foundry.toml or hardhat.config.js in the project root.
    """
    ANSIBLE = _Definition(
        "ansible",
        "ansible_language_server:AnsibleLanguageServer",
        FilenameMatcher(".yaml", ".yml"),
        is_secondary=True,  # overlaps with YAML (same extensions)
        is_programming_language=False,
    )
    """Ansible language server (experimental) using @ansible/ansible-language-server.
    Supports .yaml and .yml files (same extensions as YAML, hence experimental).
    Must be explicitly specified in project.yml. Requires Node.js and npm.
    Requires ``ansible`` in PATH for full functionality.
    """
    HTML = _Definition(
        "html",
        "vscode_html_language_server:VsCodeHtmlLanguageServer",
        FilenameMatcher(".html", ".htm"),
        is_experimental=True,
    )
    """HTML language server (experimental) using vscode-html-language-server from
    Microsoft's vscode-langservers-extracted npm package. Supports *.html and *.htm files.
    Must be explicitly specified in project.yml. Requires Node.js and npm.
    Note: HTML LSP provides in-file element/id symbols only; cross-file references
    are not meaningful for HTML. Also used as a companion server by Angular LS for
    plain HTML documentSymbol support.
    """
    SCSS = _Definition(
        "scss",
        "some_sass_language_server:SomeSassLanguageServer",
        # the server handles plain CSS, too; the respective features are enabled at initialization
        FilenameMatcher(".scss", ".sass", ".css"),
        is_experimental=True,
    )
    """SCSS / Sass / CSS language server (experimental) using some-sass-language-server
    (https://github.com/wkillerud/some-sass). Handles *.scss, *.sass, and *.css.
    Must be explicitly specified in project.yml. Requires Node.js and npm.
    Provides full @use/@forward workspace navigation across SCSS files; CSS support
    relies on the same vscode-css-languageservice engine and is enabled at startup
    via the somesass.css.* feature toggles (which default to off upstream).
    """
    ANGULAR = _Definition(
        "angular",
        "angular_language_server:AngularLanguageServer",
        # templates can be separate files or part of the components' .ts files; styles are left to SCSS
        FilenameMatcher(".html", ".htm", *_TS_EXTENSIONS, *_TSX_EXTENSIONS),
        is_experimental=True,
        is_superset=True,  # of TypeScript/JavaScript
    )
    """Angular Language Server (experimental) using the official @angular/language-server
    (ngserver). Supports *.ts and *.html files (Angular templates can be external or inline).
    Understands Angular template syntax (*ngIf, [prop], (event), {{ interpolation }},
    @if/@for blocks, etc.) and provides type-aware navigation between templates and
    component classes — which the plain HTML and TypeScript LSPs cannot.
    Requires Node.js, npm, and a valid Angular workspace (angular.json or Nx project.json
    at the repository root). When activated, do not also enable typescript or html in
    project.yml — Angular LS supersedes both for Angular projects.
    Must be explicitly specified in project.yml.
    """
    DENO = _Definition(
        "deno",
        "deno_language_server:DenoLanguageServer",
        _TYPESCRIPT_FILES,
        is_experimental=True,
    )
    """Deno's built-in language server (``deno lsp``) for Deno TypeScript/JavaScript projects.
    Understands Deno module resolution (``npm:`` / ``jsr:`` / ``https:`` imports) and the
    ``Deno.*`` globals, which the plain typescript-language-server does not. Overlaps the
    TypeScript server on file extensions (.ts/.tsx/.js/.jsx/.mts/.cts/.mjs/.cjs), so it is
    experimental and must be explicitly specified via ``languages: [deno]`` in project.yml;
    do not also enable typescript for the same files. Requires the ``deno`` CLI on PATH.
    """
    GRAPHQL = _Definition(
        "graphql",
        "graphql_language_server:GraphQLLanguageServer",
        FilenameMatcher(".graphql", ".gql"),
        is_experimental=True,
    )
    """GraphQL language server (experimental) using graphql-language-service-cli
    (https://github.com/graphql/graphql-language-service). Supports *.graphql and *.gql files.
    Must be explicitly specified in project.yml. Requires Node.js and npm.
    Requires a graphql-config file (.graphqlrc.yml / graphql.config.{yml,yaml,json}) at the
    repository root that points at the schema. If the server cannot use one -- there is none, or
    it fails to load -- its caches never initialize and *all* features return empty results,
    including document symbols for a single self-contained file, not just cross-file navigation.
    A config that loads but whose schema does not fully resolve is a milder, separate case: the
    caches do come up and document symbols work, while the schema-backed features are degraded.
    """

    @classmethod
    def iter_all(
        cls, include_experimental: bool = True, include_secondary: bool = True, include_non_programming_languages: bool = True
    ) -> Iterable[Self]:
        for lang in cls:
            if include_experimental or not lang.is_experimental():
                if include_secondary or not lang.is_secondary():
                    if include_non_programming_languages or lang.is_programming_language():
                        yield lang

    def get_key(self) -> str:
        return self.value

    def is_secondary(self) -> bool:
        """
        Check if the language server is secondary (not default for respective language/file extension).
        """
        return self._definition.is_secondary

    def is_experimental(self) -> bool:
        """
        Check if the language server is experimental (potentially not robust)
        and therefore should not be auto-enabled (explicit opt-in by user expected).
        """
        return self._definition.is_experimental

    def is_superset_language(self) -> bool:
        """
        Check if the language server is a superset of another language (e.g. Vue/Svelte are supersets of TypeScript/JavaScript).
        This is used to assign lower priority to these languages when breaking ties between languages.
        """
        return self._definition.is_superset

    def is_programming_language(self) -> bool:
        """Whether the supported language should be considered a programming language.
        Solidlsp supports languages like markdown or json, this method returns False for them.
        """
        return self._definition.is_programming_language

    def __str__(self) -> str:
        return self.value

    def get_priority(self) -> int:
        """
        :return: priority of the language for breaking ties between languages; higher is more important.
        """
        # experimental, secondary and non-programming languages have the lowest priority
        # (Serena will not auto-enable them, and they will only be used if explicitly requested by the user)
        if self.is_experimental() or self.is_secondary() or not self.is_programming_language():
            return 0
        # We assign lower priority to languages that are supersets of others, such that
        # the "larger" language is only chosen when it matches more strongly
        if self.is_superset_language():
            return 1
        # regular languages
        else:
            return 2

    def supports_implementation_request(self) -> bool:
        """
        Return whether the default language server for this language supports ``textDocument/implementation``.
        """
        return self.get_ls_class().supports_implementation_request()

    def get_source_fn_matcher(self) -> FilenameMatcher:
        """
        :return: the matcher for the language's source files, which is the same object in every call, i.e. its
            configuration persists
        """
        return self._source_fn_matcher

    def get_ls_class(self) -> type["SolidLanguageServer"]:
        module_name, class_name = self._definition.implementation.split(":")
        return getattr(importlib.import_module(f"solidlsp.language_servers.{module_name}"), class_name)


class ExternalLanguageServerId(LanguageServerIdLike):
    """
    Represents an identifier for a language server that is externally provided and registered.
    """

    def __init__(self, key: str, matcher: FilenameMatcher, implementation: type["SolidLanguageServer"], priority: int = 0):
        self._key = key
        self._matcher = matcher
        self._implementation = implementation
        self._priority = priority

    def get_key(self) -> str:
        return self._key

    def get_source_fn_matcher(self) -> FilenameMatcher:
        return self._matcher

    def get_ls_class(self) -> type["SolidLanguageServer"]:
        return self._implementation

    def get_priority(self) -> int:
        """
        Gets the priority of the language server for determining which languages are considered for
        auto-detection and for breaking ties between languages.
        Specifically, 0 used for experimentaL/secondary/non-programming languages, which are not
        considered for auto-detection and only used if explicitly requested by the user.
        1 used for superset languages, which are considered for auto-detection but have lower priority than regular languages
        (such that they will be selected only if the match a greater number of files than the other language).
        2 used for regular languages.

        :return: the priority (higher is more important)
        """
        return self._priority


class LanguageServerRegistry:
    """
    Registry of language servers
    """

    REGISTRATION_ENTRY_POINT_GROUP = "solidlsp.language_server_registration"
    """
    entry point group for language server registration functions; each function should call use 
    `LanguageServerRegistry.get_instance().register(...)` to register a language server
    """

    _instance = None
    _instance_lock = threading.Lock()

    @classmethod
    def get_instance(cls):
        if cls._instance is None:
            with cls._instance_lock:
                if cls._instance is None:
                    cls._instance = cls(True)
                    cls._discover_language_server_registrations_from_entry_points()
        return cls._instance

    def __init__(self, _singleton: bool):
        if not _singleton:
            raise RuntimeError("LanguageServerRegistry is a singleton. Use get_instance() to access it.")
        self._registered_language_servers: dict[str, LanguageServerIdLike] = {}

        # auto-register built-in language servers
        for ls_id in LanguageServerId:
            self._registered_language_servers[ls_id.get_key()] = ls_id

    @classmethod
    def _discover_language_server_registrations_from_entry_points(cls) -> None:
        """
        Discover and execute language server adapter registration functions from entry points.
        """
        log.debug("Discovering language server registration entry points ...")
        try:
            entry_points = importlib.metadata.entry_points(group=cls.REGISTRATION_ENTRY_POINT_GROUP)
        except Exception as error:
            log.exception("Failed to discover language server registration entry points: %s", error)
            return

        def get_distribution_name(ep: importlib.metadata.EntryPoint) -> str:
            distribution = getattr(ep, "dist", None)
            if distribution is None:
                return "unknown distribution"
            return distribution.name or "unknown distribution"

        log.debug("Found %d language server registration entry points", len(entry_points))
        for entry_point in entry_points:
            try:
                registration = entry_point.load()
                if not callable(registration):
                    raise TypeError("entry point must resolve to a callable registration function")
                registration()
            except Exception as error:
                log.exception(
                    "Failed to load language server adapter entry point '%s' from %s: %s",
                    entry_point.name,
                    get_distribution_name(entry_point),
                    error,
                )

    def resolve(self, key: str) -> LanguageServerIdLike:
        if key in self._registered_language_servers:
            return self._registered_language_servers[key]
        raise ValueError(f"Unknown language server key: '{key}'; Valid keys: {self.get_keys()}")

    def iter_registered_ls_ids(self) -> Iterator[LanguageServerIdLike]:
        """
        Iterate over all registered language servers (built-in + externally-registered via
        entry points). Order follows ``get_keys()`` (alphabetical).
        """
        for key in self.get_keys():
            yield self._registered_language_servers[key]

    def register(self, ls_id: LanguageServerIdLike, allow_override: bool = False) -> None:
        """
        :param ls_id: the identifier to register
        :param allow_override: whether to allow overriding an existing registration with the same key
        """
        log.info("Registering language server: %s (class=%s)", ls_id.get_key(), ls_id.get_ls_class().__name__)
        key = ls_id.get_key()
        if key in self._registered_language_servers and not allow_override:
            raise ValueError(f"Language server id is already registered: {key}")
        self._registered_language_servers[key] = ls_id

    def get_keys(self) -> list[str]:
        """
        :return: the sorted list of all registered string keys
        """
        return sorted(self._registered_language_servers.keys())


@dataclass(frozen=True)
class LanguageServerConfig:
    """
    Configuration parameters for a language server instance
    """

    ls_id: LanguageServerIdLike
    """
    defines the language server to use
    """
    workspace_folders: list[str] = field(default_factory=lambda: ["."])
    """
    list of workspace folders to be used by the language server and to be fully indexed by SolidLSP.
    Paths can either be absolute or relative to the project root.
    These folders must be descendants of the project root.
    """
    additional_workspace_folders: list[str] = field(default_factory=list)
    """
    list of additional workspace folders to be passed to the language server, but which are not to be indexed by SolidLSP. 
    Paths can either be absolute or relative to the project root.
    These folders can potentially be outside of the project root, e.g. for cross-package reference support.
    """
    trace_lsp_communication: bool = False
    start_independent_lsp_process: bool = True
    ignored_paths: list[str] = field(default_factory=list)
    """
    list of ordered ignore patterns (same syntax as .gitignore; only forward slashes) to be used by the language server
    for filtering out files and folders from indexing and analysis.
    """
    encoding: str = "utf-8"
    """File encoding to use when reading source files"""
    is_project_trusted: bool = True
    """
    whether the repository being analysed is trusted, i.e. whether input supplied by the repository itself
    may influence the language server beyond having its code read and analysed. In particular, an untrusted
    repository must not be able to have code from its own dependency tree (e.g. a `node_modules` directory)
    executed as part of the language server.
    The default retains the historical behaviour; applications embedding SolidLSP are expected to pass the
    trust status they have determined for the project.
    """

    @classmethod
    def from_dict(cls, env: dict) -> Self:
        import inspect

        return cls(**{k: v for k, v in env.items() if k in inspect.signature(cls).parameters})

    @staticmethod
    def _is_unc_path(path: str) -> bool:
        return path.startswith(("\\\\", "//"))

    @classmethod
    def _absolute_workspace_folders(
        cls,
        folders: list[str],
        project_root: str,
        *,
        require_within_root: bool = False,
        is_project_trusted: bool = True,
        preserve_links: bool = False,
    ) -> list[str]:
        from serena.util.file_system import is_symlink_or_junction

        abs_workspace_folders: list[str] = []
        norm_root = os.path.normpath(os.path.abspath(project_root))
        real_root = os.path.realpath(norm_root)
        real_root_path = Path(real_root)

        for raw_path in folders:
            if not is_project_trusted and cls._is_unc_path(raw_path):
                log.warning("Refusing UNC workspace folder %r in untrusted project; skipping", raw_path)
                continue

            lexical_path = os.path.normpath(raw_path if os.path.isabs(raw_path) else os.path.join(norm_root, raw_path))
            if require_within_root:
                try:
                    if os.path.commonpath([norm_root, lexical_path]) != norm_root:
                        log.warning(
                            "Refusing workspace folder %r outside project root %s; skipping",
                            raw_path,
                            norm_root,
                        )
                        continue
                except ValueError:
                    log.warning(
                        "Refusing workspace folder %r on different drive/root from %s; skipping",
                        raw_path,
                        norm_root,
                    )
                    continue

                if not is_project_trusted:
                    rel_part = os.path.relpath(lexical_path, norm_root)
                    if rel_part != ".":
                        cur = norm_root
                        has_link = False
                        for comp in Path(rel_part).parts:
                            cur = os.path.join(cur, comp)
                            if is_symlink_or_junction(cur):
                                has_link = True
                                break
                        if has_link:
                            log.warning("Refusing symlinked workspace folder %r in untrusted project; skipping", raw_path)
                            continue

            try:
                abs_path = str(Path(lexical_path).resolve()) if os.path.isabs(raw_path) else os.path.realpath(lexical_path)
            except (OSError, RuntimeError) as exc:
                log.warning("Failed to resolve workspace folder %r (%s); skipping", raw_path, exc)
                continue

            if require_within_root and not is_project_trusted:
                if not Path(abs_path).is_relative_to(real_root_path):
                    log.warning("Refusing workspace folder %r resolving outside untrusted project root %s; skipping", raw_path, real_root)
                    continue

            if not os.path.exists(abs_path):
                log.error("Workspace folder does not exist: %s; skipping", abs_path)
                continue
            if preserve_links:
                # keep the server's workspace URI valid when the target of a trusted link changes
                abs_path = lexical_path
            if abs_path in abs_workspace_folders:
                log.warning("Duplicate workspace folder: %s; skipping", abs_path)
                continue
            abs_workspace_folders.append(abs_path)
        return abs_workspace_folders

    def get_absolute_workspace_folders(self, project_root: str) -> list[str]:
        """
        Get the absolute paths of the workspace folders, resolving relative paths against the project root.

        :param project_root: The root path of the project
        :return: List of absolute workspace folder paths
        """
        return self._absolute_workspace_folders(
            self.workspace_folders,
            project_root,
            require_within_root=True,
            is_project_trusted=self.is_project_trusted,
        )

    def get_absolute_additional_workspace_folders(self, project_root: str) -> list[str]:
        """
        Get the absolute paths of the additional workspace folders, resolving relative paths against the project root.

        Additional workspace folders inside the project root (without symlink escapes or UNC paths) are honored
        for all projects; folders outside the project root are only honored for trusted projects.

        :param project_root: The root path of the project
        :return: List of absolute additional workspace folder paths
        """
        return self._absolute_workspace_folders(
            self.additional_workspace_folders,
            project_root,
            require_within_root=not self.is_project_trusted,
            is_project_trusted=self.is_project_trusted,
            preserve_links=self.is_project_trusted,
        )

import os
from typing import cast

import pytest

from solidlsp import SolidLanguageServer
from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_utils import SymbolUtils


@pytest.mark.vbnet
class TestVBNetLanguageServer:
    @pytest.mark.parametrize("language_server", [LanguageServerId.VBNET], indirect=True)
    def test_find_symbol(self, language_server: SolidLanguageServer) -> None:
        symbols = language_server.request_full_symbol_tree()
        assert SymbolUtils.symbol_tree_contains_name(symbols, "Module1"), "Module1 not found in symbol tree"
        assert SymbolUtils.symbol_tree_contains_name(symbols, "Calculator"), "Calculator class not found in symbol tree"
        assert SymbolUtils.symbol_tree_contains_name(symbols, "Add"), "Add method not found in symbol tree"

    @pytest.mark.parametrize("language_server", [LanguageServerId.VBNET], indirect=True)
    def test_get_document_symbols(self, language_server: SolidLanguageServer) -> None:
        file_path = os.path.join("Module1.vb")
        symbols = language_server.request_document_symbols(file_path).get_all_symbols_and_roots()

        assert len(symbols) > 0

        if isinstance(symbols[0], list):
            symbols = symbols[0]

        names = [s.get("name") for s in symbols]
        assert "Calculator" in names

    @pytest.mark.parametrize("language_server", [LanguageServerId.VBNET], indirect=True)
    def test_find_referencing_symbols(self, language_server: SolidLanguageServer) -> None:
        file_path = os.path.join("Module1.vb")
        symbols = language_server.request_document_symbols(file_path).get_all_symbols_and_roots()
        symbol_list = symbols[0] if symbols and isinstance(symbols[0], list) else symbols
        add_symbol = None
        for sym in symbol_list:
            if sym.get("name") == "Add":
                add_symbol = sym
                break
        assert add_symbol is not None, "Could not find 'Add' method symbol in Module1.vb"
        sel_start = add_symbol["selectionRange"]["start"]
        refs = language_server.request_references(file_path, sel_start["line"], sel_start["character"] + 1)
        assert any("Module1.vb" in ref.get("relativePath", "") for ref in refs), "Module1.vb should reference Add method"

    @pytest.mark.parametrize("language_server", [LanguageServerId.VBNET], indirect=True)
    def test_nested_namespace_symbols(self, language_server: SolidLanguageServer) -> None:
        file_path = os.path.join("Models", "Person.vb")
        symbols = language_server.request_document_symbols(file_path).get_all_symbols_and_roots()

        assert len(symbols) > 0

        if isinstance(symbols[0], list):
            symbols = symbols[0]

        assert any(s.get("name") == "Person" for s in symbols)

        symbol_names = [s.get("name") for s in symbols]
        assert "Name" in symbol_names, "Name property not found"
        assert "Age" in symbol_names, "Age property not found"
        assert "Email" in symbol_names, "Email property not found"
        assert "ToString" in symbol_names, "ToString method not found"
        assert "IsAdult" in symbol_names, "IsAdult method not found"

    @pytest.mark.parametrize("language_server", [LanguageServerId.VBNET], indirect=True)
    def test_find_referencing_symbols_across_files(self, language_server: SolidLanguageServer) -> None:
        file_path = os.path.join("Module1.vb")
        symbols = language_server.request_document_symbols(file_path).get_all_symbols_and_roots()

        symbol_list = symbols[0] if symbols and isinstance(symbols[0], list) else symbols

        subtract_symbol = None
        for sym in symbol_list:
            if sym.get("name") == "Subtract":
                subtract_symbol = sym
                break

        assert subtract_symbol is not None, "Could not find 'Subtract' method symbol in Module1.vb"

        sel_start = subtract_symbol["selectionRange"]["start"]
        refs = language_server.request_references(file_path, sel_start["line"], sel_start["character"] + 1)

        ref_files = cast(list[str], [ref.get("relativePath", "") for ref in refs])

        assert any(os.path.join("Models", "Person.vb") in ref_file for ref_file in ref_files), (
            "Should find reference in Models/Person.vb where Calculator.Subtract is called"
        )
        assert len(refs) > 0, "Should find at least one reference"

        refs_second_call = language_server.request_references(file_path, sel_start["line"], sel_start["character"] + 1)
        assert refs_second_call == refs, "Second call to request_references should return the same results"


@pytest.mark.vbnet
class TestVBNetRuntimeDependencies:
    def test_vbnet_url_construction(self):
        from solidlsp.language_servers.vbnet_language_server import _RUNTIME_DEPENDENCIES, _VBNET_VERSION

        for dep in _RUNTIME_DEPENDENCIES:
            assert dep.url is not None
            assert _VBNET_VERSION in dep.url
            assert "LaunchCG/roslyn-vbnet-languageserver" in dep.url
            assert dep.binary_name == "Microsoft.CodeAnalysis.LanguageServer.dll"
            assert dep.extract_path == "LanguageServer"

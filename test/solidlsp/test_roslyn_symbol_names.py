import pytest

from solidlsp.language_servers.roslyn_language_server import RoslynLanguageServer


@pytest.mark.parametrize(
    ("roslyn_name", "expected"),
    [
        # a parenthesis in the type of a property, e.g. a tuple type, does not start a parameter list
        ("Position : (int X, string Y)", ("Position", ": (int X, string Y)")),
        ("Position : (Integer, String)", ("Position", ": (Integer, String)")),
        ("Name : string", ("Name", ": string")),
        ("Add(int, int) : int", ("Add", "(int, int) : int")),
        ("Add(x As Integer, y As Integer) : Integer", ("Add", "(x As Integer, y As Integer) : Integer")),
        ("ToString()", ("ToString", "()")),
        ("SimpleMethod", ("SimpleMethod", "")),
        ("GetPair() : (int, int)", ("GetPair", "() : (int, int)")),
        ("Merge((int, int) a, (int, int) b) : void", ("Merge", "((int, int) a, (int, int) b) : void")),
    ],
)
def test_extract_base_name_and_type(roslyn_name: str, expected: tuple[str, str]) -> None:
    assert RoslynLanguageServer._extract_base_name_and_type(roslyn_name) == expected

"""Tests for the mcp.py module in serena."""

import asyncio
import logging
from concurrent.futures import Future
from unittest.mock import MagicMock

import pytest
from mcp import Implementation
from mcp.server.connection import Connection
from mcp.server.context import ServerRequestContext
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.tools.base import Tool as MCPTool
from mcp.server.session import ServerSession
from mcp.types import ClientCapabilities, InitializeRequestParams

from serena.agent import Tool, ToolRegistry
from serena.analytics import ReplFacadeMethodUsageStats
from serena.config.context_mode import SerenaAgentContext
from serena.mcp import SerenaMCPFactory
from serena.repl.repl import SerenaRepl
from serena.tools.tools_base import ToolMarkerDoesNotRequireActiveProject

make_tool = SerenaMCPFactory.make_mcp_tool


# Create a mock agent for tool initialization
class MockAgent:
    def __init__(self):
        self.project_config = None
        self.serena_config = None

    @staticmethod
    def get_context() -> SerenaAgentContext:
        return SerenaAgentContext.load_default()

    @staticmethod
    def get_repl() -> SerenaRepl:
        return SerenaRepl([], ReplFacadeMethodUsageStats())

    @staticmethod
    def is_single_project() -> bool:
        return False


class BaseMockTool(Tool):
    """A mock Tool class for testing."""

    def __init__(self):
        super().__init__(MockAgent())


class BasicTool(BaseMockTool):
    """A mock Tool class for testing."""

    def apply(self, name: str, age: int = 0) -> str:
        """This is a test function.

        :param name: The person's name
        :param age: The person's age
        :return: A greeting message
        """
        return f"Hello {name}, you are {age} years old!"

    def apply_ex(
        self,
        log_call: bool = True,
        catch_exceptions: bool = True,
        mcp_ctx: Context | None = None,
        **kwargs,
    ) -> str:
        """Mock implementation of apply_ex."""
        return self.apply(**kwargs)


def test_make_tool_basic() -> None:
    """Test that make_tool correctly creates an MCP tool from a Tool object."""
    mock_tool = BasicTool()

    mcp_tool = make_tool(mock_tool)

    # Test that the MCP tool has the correct properties
    assert isinstance(mcp_tool, MCPTool)
    assert mcp_tool.name == "basic"
    assert "This is a test function. Returns A greeting message." in mcp_tool.description

    # Test that the parameters were correctly processed
    parameters = mcp_tool.parameters
    assert "properties" in parameters
    assert "name" in parameters["properties"]
    assert "age" in parameters["properties"]
    assert parameters["properties"]["name"]["description"] == "The person's name."
    assert parameters["properties"]["age"]["description"] == "The person's age."


def test_make_tool_execution() -> None:
    """Test that the execution function created by make_tool works correctly."""
    mock_tool = BasicTool()
    mcp_tool = make_tool(mock_tool)

    # Execute the MCP tool function
    result = mcp_tool.fn(name="Alice", age=30)

    assert result == "Hello Alice, you are 30 years old!"


def test_make_tool_no_params() -> None:
    """Test make_tool with a function that has no parameters."""

    class NoParamsTool(BaseMockTool):
        def apply(self) -> str:
            """This is a test function with no parameters.

            :return: A simple result
            """
            return "Simple result"

        def apply_ex(self, *args, **kwargs) -> str:
            return self.apply()

    tool = NoParamsTool()
    mcp_tool = make_tool(tool)

    assert mcp_tool.name == "no_params"
    assert "This is a test function with no parameters. Returns A simple result." in mcp_tool.description
    assert mcp_tool.parameters["properties"] == {}


def test_make_tool_no_return_description() -> None:
    """Test make_tool with a function that has no return description."""

    class NoReturnTool(BaseMockTool):
        def apply(self, param: str) -> str:
            """This is a test function.

            :param param: The parameter
            """
            return f"Processed: {param}"

        def apply_ex(self, *args, **kwargs) -> str:
            return self.apply(**kwargs)

    tool = NoReturnTool()
    mcp_tool = make_tool(tool)

    assert mcp_tool.name == "no_return"
    assert mcp_tool.description == "This is a test function."
    assert mcp_tool.parameters["properties"]["param"]["description"] == "The parameter."


def test_make_tool_parameter_not_in_docstring() -> None:
    """Test make_tool when a parameter in properties is not in the docstring."""

    class MissingParamTool(BaseMockTool):
        def apply(self, name: str, missing_param: str = "") -> str:
            """This is a test function.

            :param name: The person's name
            """
            return f"Hello {name}! Missing param: {missing_param}"

        def apply_ex(self, *args, **kwargs) -> str:
            return self.apply(**kwargs)

    tool = MissingParamTool()
    mcp_tool = make_tool(tool)

    assert "name" in mcp_tool.parameters["properties"]
    assert "missing_param" in mcp_tool.parameters["properties"]
    assert mcp_tool.parameters["properties"]["name"]["description"] == "The person's name."
    assert "description" not in mcp_tool.parameters["properties"]["missing_param"]


def test_make_tool_multiline_docstring() -> None:
    """Test make_tool with a complex multi-line docstring."""

    class ComplexDocTool(BaseMockTool):
        def apply(self, project_file_path: str, host: str, port: int) -> str:
            """Create an MCP server.

            This function creates and configures a Model Context Protocol server
            with the specified settings.

            :param project_file_path: The path to the project file, or None
            :param host: The host to bind to
            :param port: The port to bind to
            :return: A configured FastMCP server instance
            """
            return f"Server config: {project_file_path}, {host}:{port}"

        def apply_ex(self, *args, **kwargs) -> str:
            return self.apply(**kwargs)

    tool = ComplexDocTool()
    mcp_tool = make_tool(tool)

    assert "Create an MCP server" in mcp_tool.description
    assert "Returns A configured FastMCP server instance" in mcp_tool.description
    assert mcp_tool.parameters["properties"]["project_file_path"]["description"] == "The path to the project file, or None."
    assert mcp_tool.parameters["properties"]["host"]["description"] == "The host to bind to."
    assert mcp_tool.parameters["properties"]["port"]["description"] == "The port to bind to."


def test_make_tool_capitalization_and_periods() -> None:
    """Test that make_tool properly handles capitalization and periods in descriptions."""

    class FormatTool(BaseMockTool):
        def apply(self, param1: str, param2: str, param3: str) -> str:
            """Test function.

            :param param1: lowercase description
            :param param2: description with period.
            :param param3: description with Capitalized word.
            """
            return f"Formatted: {param1}, {param2}, {param3}"

        def apply_ex(self, *args, **kwargs) -> str:
            return self.apply(**kwargs)

    tool = FormatTool()
    mcp_tool = make_tool(tool)

    assert mcp_tool.parameters["properties"]["param1"]["description"] == "Lowercase description."
    assert mcp_tool.parameters["properties"]["param2"]["description"] == "Description with period."
    assert mcp_tool.parameters["properties"]["param3"]["description"] == "Description with Capitalized word."


def test_make_tool_missing_apply() -> None:
    """Test make_tool with a tool that doesn't have an apply method."""

    class BadTool(BaseMockTool):
        pass

    tool = BadTool()

    with pytest.raises(AttributeError):
        make_tool(tool)


@pytest.mark.parametrize(
    "docstring, expected_description",
    [
        (
            """This is a test function.

            :param param: The parameter
            :return: A result
            """,
            "This is a test function. Returns A result.",
        ),
        (
            """
            :param param: The parameter
            :return: A result
            """,
            "Returns A result.",
        ),
        (
            """
            :param param: The parameter
            """,
            "",
        ),
        ("Description without params.", "Description without params."),
    ],
)
def test_make_tool_descriptions(docstring, expected_description) -> None:
    """Test make_tool with various docstring formats."""

    class TestTool(BaseMockTool):
        def apply(self, param: str) -> str:
            return f"Result: {param}"

        def apply_ex(self, *args, **kwargs) -> str:
            return self.apply(**kwargs)

    # Dynamically set the docstring
    TestTool.apply.__doc__ = docstring

    tool = TestTool()
    mcp_tool = make_tool(tool)

    assert mcp_tool.name == "test"
    assert mcp_tool.description == expected_description


def is_test_mock_class(tool_class: type) -> bool:
    """Check if a class is a test mock class."""
    # Check if the class is defined in a test module
    module_name = tool_class.__module__
    return (
        module_name.startswith(("test.", "tests."))
        or "test_" in module_name
        or tool_class.__name__
        in [
            "BaseMockTool",
            "BasicTool",
            "BadTool",
            "NoParamsTool",
            "NoReturnTool",
            "MissingParamTool",
            "ComplexDocTool",
            "FormatTool",
            "NoDescriptionTool",
        ]
    )


@pytest.mark.parametrize("tool_class", ToolRegistry().get_all_tool_classes())
def test_make_tool_all_tools(tool_class) -> None:
    """Test that make_tool works for all tools in the codebase."""
    # Create an instance of the tool
    tool_instance = tool_class(MockAgent())

    # Try to create an MCP tool from it
    mcp_tool = make_tool(tool_instance)

    # Basic validation
    assert isinstance(mcp_tool, MCPTool)
    assert mcp_tool.name == tool_class.get_name_from_cls()

    # The description should be a string (either from docstring or default)
    assert isinstance(mcp_tool.description, str)


@pytest.fixture
def client_metadata_tool(monkeypatch: pytest.MonkeyPatch) -> Tool:
    class ClientMetadataTool(Tool, ToolMarkerDoesNotRequireActiveProject):
        def apply(self, text: str) -> str:
            """Echo the supplied text.

            :param text: the text to return
            :return: the supplied text
            """
            return text

    agent = MagicMock()
    agent.get_context.return_value = SerenaAgentContext.load_default()
    agent.get_active_tools.return_value.contains_tool_name.return_value = True
    agent.serena_config.tool_timeout = 1
    agent.get_language_server_manager.return_value = None

    def issue_task(fn, **kwargs):
        future = Future()
        future.set_result(fn())
        return future

    agent.issue_task.side_effect = issue_task
    monkeypatch.setattr(Tool, "_last_tool_call_client_str", None)
    return ClientMetadataTool(agent)


def _client_context(client: Implementation | None) -> Context:
    protocol_version = "2025-11-25"
    params = None
    if client is not None:
        params = InitializeRequestParams(
            protocol_version=protocol_version,
            capabilities=ClientCapabilities(),
            client_info=client,
        )
    connection = Connection(MagicMock(), protocol_version=protocol_version, client_params=params)
    session = ServerSession(MagicMock(), connection)
    return Context(
        request_context=ServerRequestContext(
            session=session,
            lifespan_context={},
            protocol_version=protocol_version,
            method="tools/call",
            request_id=1,
        )
    )


@pytest.mark.parametrize(
    "title, expected",
    [("Example Editor", "Example Editor"), (None, "example-client 1.2.3"), ("", "example-client 1.2.3")],
)
def test_client_metadata_from_mcp_call(
    client_metadata_tool: Tool, caplog: pytest.LogCaptureFixture, title: str | None, expected: str
) -> None:
    context = _client_context(Implementation(name="example-client", version="1.2.3", title=title))
    with caplog.at_level(logging.INFO, logger="serena.tools.tools_base"):
        result = asyncio.run(make_tool(client_metadata_tool).run({"text": "unchanged"}, context))
    assert result == "unchanged"
    assert client_metadata_tool.get_last_tool_call_client_str() == expected
    assert not any("Failed to get client info" in record.message for record in caplog.records)


def test_client_metadata_updates_after_another_call(client_metadata_tool: Tool) -> None:
    mcp_tool = make_tool(client_metadata_tool)
    first = _client_context(Implementation(name="first-client", version="1"))
    second = _client_context(Implementation(name="second-client", version="2"))
    assert asyncio.run(mcp_tool.run({"text": "first"}, first)) == "first"
    assert asyncio.run(mcp_tool.run({"text": "second"}, second)) == "second"
    assert client_metadata_tool.get_last_tool_call_client_str() == "second-client 2"


@pytest.mark.parametrize("with_context", [False, True])
def test_client_metadata_without_client_preserves_previous_value(
    client_metadata_tool: Tool, caplog: pytest.LogCaptureFixture, with_context: bool
) -> None:
    Tool.set_last_tool_call_client_str("previous-client 1")
    context = _client_context(None) if with_context else None
    with caplog.at_level(logging.INFO, logger="serena.tools.tools_base"):
        result = client_metadata_tool.apply_ex(log_call=False, mcp_ctx=context, text="unchanged")
    assert result == "unchanged"
    assert client_metadata_tool.get_last_tool_call_client_str() == "previous-client 1"
    assert not any("Failed to get client info" in record.message for record in caplog.records)


def _assert_openai_compatible_schema(schema: object, path: str) -> None:
    if isinstance(schema, list):
        for idx, item in enumerate(schema):
            _assert_openai_compatible_schema(item, f"{path}[{idx}]")
        return
    if not isinstance(schema, dict):
        return

    node_type = schema.get("type")
    assert node_type != "integer", f"Unsanitized integer type at {path}: {schema}"
    if isinstance(node_type, list):
        assert "integer" not in node_type, f"Unsanitized integer in union type at {path}: {schema}"
        assert "null" not in node_type, f"Unsanitized null in union type at {path}: {schema}"
    if node_type == "array":
        assert "items" in schema, f"Array schema missing 'items' at {path}: {schema}"
    if node_type != "null":
        assert not ("default" in schema and schema["default"] is None), f"Non-nullable schema has default: null at {path}: {schema}"

    for union_key in ("anyOf", "oneOf"):
        branches = schema.get(union_key)
        if isinstance(branches, list):
            for idx, branch in enumerate(branches):
                assert not (isinstance(branch, dict) and branch.get("type") == "null"), (
                    f"Unsanitized null branch in {union_key} at {path}: {schema}"
                )
                _assert_openai_compatible_schema(branch, f"{path}.{union_key}[{idx}]")

    for child_key in ("properties", "patternProperties", "definitions", "$defs"):
        mapping = schema.get(child_key)
        if isinstance(mapping, dict):
            for name, sub in mapping.items():
                _assert_openai_compatible_schema(sub, f"{path}.{child_key}.{name}")

    for child_key in ("items", "if", "then", "else"):
        if child_key in schema:
            _assert_openai_compatible_schema(schema[child_key], f"{path}.{child_key}")

    if isinstance(schema.get("allOf"), list):
        _assert_openai_compatible_schema(schema["allOf"], f"{path}.allOf")


def test_openai_schema_sanitizer_preserves_array_items_and_converts_nullable_integers() -> None:
    class NullableParamsTool(BaseMockTool):
        def apply(
            self,
            tags: list[str] | None = None,
            counts: list[int] | None = None,
            start_line: int | None = None,
            mixed: int | str | None = None,
            limit: int = 10,
        ) -> str:
            """Tool with nullable array and integer parameters."""
            return ""

        def apply_ex(self, *args, **kwargs) -> str:
            return self.apply()

    mcp_tool = make_tool(NullableParamsTool(), openai_tool_compatible=True)
    props = mcp_tool.parameters["properties"]

    assert props["tags"]["type"] == "array"
    assert props["tags"]["items"] == {"type": "string"}
    assert "default" not in props["tags"]
    assert props["counts"]["type"] == "array"
    assert props["counts"]["items"] == {"type": "number", "multipleOf": 1}
    assert "default" not in props["counts"]
    assert props["start_line"]["type"] == "number"
    assert props["start_line"]["multipleOf"] == 1
    assert "default" not in props["start_line"]
    assert len(props["mixed"]["anyOf"]) == 2
    assert "default" not in props["mixed"]
    assert props["limit"]["default"] == 10
    _assert_openai_compatible_schema(mcp_tool.parameters, "nullable_params")

    # Dropping parent default: null before branch collapse preserves a surviving branch's non-null default,
    # and stripping null from type lists also drops null from enum lists without misclassifying bool enums as numbers.
    sanitized = SerenaMCPFactory._sanitize_for_openai_tools(
        {
            "type": "object",
            "properties": {
                "branch_default": {
                    "anyOf": [{"type": "string", "default": "fallback"}, {"type": "null"}],
                    "default": None,
                },
                "nullable_enum": {"type": ["string", "null"], "enum": ["a", "b", None], "default": None},
                "bool_enum": {"type": "boolean", "enum": [True, False]},
                "nullable_float": {"type": ["number", "null"], "default": None},
                "int_or_num": {"type": ["integer", "number"]},
                "map_of_ints": {"type": "object", "additionalProperties": {"type": "integer"}},
                "tuple_items": {"type": "array", "items": {"type": "integer"}, "prefixItems": [{"type": "integer"}, {"type": "string"}]},
            },
        }
    )
    assert sanitized["properties"]["branch_default"] == {"type": "string", "default": "fallback"}
    assert sanitized["properties"]["nullable_enum"] == {"type": "string", "enum": ["a", "b"]}
    assert sanitized["properties"]["bool_enum"] == {"type": "boolean", "enum": [True, False]}
    assert sanitized["properties"]["nullable_float"] == {"type": "number"}
    assert sanitized["properties"]["int_or_num"] == {"type": "number"}
    assert sanitized["properties"]["map_of_ints"]["additionalProperties"] == {"type": "number", "multipleOf": 1}
    assert sanitized["properties"]["tuple_items"]["items"] == {"type": "number", "multipleOf": 1}
    assert sanitized["properties"]["tuple_items"]["prefixItems"] == [{"type": "number", "multipleOf": 1}, {"type": "string"}]
    _assert_openai_compatible_schema(sanitized, "raw_edge_cases")


def test_safe_delete_symbol_accepts_name_path_alias() -> None:
    from serena.tools.symbol_tools import SafeDeleteSymbol

    assert SafeDeleteSymbol.get_param_aliases() == {"name_path": "name_path_pattern"}

    agent = MagicMock()
    agent.is_using_language_server.return_value = True
    agent.get_context.return_value = SerenaAgentContext.load_default()
    agent.is_single_project.return_value = False
    agent.issue_task.side_effect = lambda fn, *_args, **_kwargs: MagicMock(result=lambda *_a, **_kw: fn())
    tool = SafeDeleteSymbol(agent)
    api = MagicMock()
    api.safe_delete_symbol.return_value = "OK (1 operation(s) applied: delete:unused.m)"
    tool._api = MagicMock(return_value=api)

    mcp_tool = make_tool(tool, openai_tool_compatible=True)
    context = _client_context(Implementation(name="example-client", version="1.0"))
    res = asyncio.run(mcp_tool.run({"name_path": "unused", "relative_path": "unused.m"}, context))
    assert res == "OK (1 operation(s) applied: delete:unused.m)"
    api.safe_delete_symbol.assert_called_once_with("unused", "unused.m")


def test_get_diagnostics_for_symbol_accepts_relative_path_alias() -> None:
    from serena.tools.symbol_tools import GetDiagnosticsForSymbolTool

    assert GetDiagnosticsForSymbolTool.get_param_aliases() == {"relative_path": "reference_file"}

    agent = MagicMock()
    agent.is_using_language_server.return_value = True
    agent.get_context.return_value = SerenaAgentContext.load_default()
    agent.is_single_project.return_value = False
    agent.issue_task.side_effect = lambda fn, *_args, **_kwargs: MagicMock(result=lambda *_a, **_kw: fn())
    tool = GetDiagnosticsForSymbolTool(agent)
    api = MagicMock()
    api.get_diagnostics_for_symbol.return_value.represent.return_value = "{}"
    tool._api = MagicMock(return_value=api)

    mcp_tool = make_tool(tool, openai_tool_compatible=True)
    context = _client_context(Implementation(name="example-client", version="1.0"))
    res = asyncio.run(mcp_tool.run({"name_path": "myFn", "relative_path": "src/myFn.m"}, context))
    assert res == "{}"
    api.get_diagnostics_for_symbol.assert_called_once_with(
        "myFn",
        reference_file="src/myFn.m",
        check_symbol_references=False,
        min_severity=4,
        max_answer_chars=-1,
    )


def test_initial_instructions_does_not_block_behind_queued_task_executor_work() -> None:
    import threading
    import time

    from serena.agent import SerenaAgent
    from serena.config.serena_config import SerenaConfig
    from serena.tools.workflow_tools import InitialInstructionsTool

    config = SerenaConfig(gui_log_window=False, web_dashboard=False)
    agent = SerenaAgent(serena_config=config)
    started = threading.Event()
    release = threading.Event()
    try:

        def slow_startup() -> None:
            started.set()
            release.wait(timeout=10.0)

        bg_task = agent.issue_task(slow_startup, name="SimulatedSlowLSStartup")
        assert started.wait(timeout=5.0), "Background task did not start on task executor"

        tool = agent.get_tool(InitialInstructionsTool)
        t0 = time.monotonic()
        prompt = tool.apply_ex(log_call=False, catch_exceptions=False)
        elapsed = time.monotonic() - t0

        assert "<serena>" in prompt
        assert "Your Serena session id is" in prompt
        assert elapsed < 2.0, f"InitialInstructionsTool blocked behind task executor ({elapsed:.2f}s)"
        assert not bg_task.is_done(), "Background task should still be running while initial_instructions returned"
    finally:
        release.set()
        agent.on_shutdown()


def test_all_registered_tools_produce_valid_openai_schemas() -> None:
    registry = ToolRegistry()
    mock_agent = MockAgent()
    for tool_cls in registry.get_all_tool_classes():
        mcp_tool = make_tool(tool_cls(mock_agent), openai_tool_compatible=True)
        _assert_openai_compatible_schema(mcp_tool.parameters, tool_cls.get_name_from_cls())

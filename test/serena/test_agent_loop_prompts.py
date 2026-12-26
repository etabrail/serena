# SPDX-License-Identifier: GPL-3.0-or-later

import re
from pathlib import Path

from jinja2 import Template

from serena.agent import SerenaAgent
from serena.config.context_mode import SerenaAgentMode
from serena.config.serena_config import AgentInterface, ProjectConfig, RegisteredProject, SerenaConfig
from serena.constants import PROMPT_TEMPLATES_DIR_INTERNAL
from serena.generated.generated_prompt_factory import PromptFactory
from serena.language_backend import BuiltinLanguageBackend
from serena.project import Project
from serena.tools import LspApiMixin, ToolRegistry

_HEADING_RE = re.compile(r"^\*\*[^*]+\*\*\s*$")


def _assert_no_jinja_leaks_or_orphan_headings(prompt: str) -> None:
    assert "{{" not in prompt, f"Unrendered Jinja expression in prompt:\n{prompt}"
    assert "{%" not in prompt, f"Unrendered Jinja tag in prompt:\n{prompt}"
    lines = [line.rstrip() for line in prompt.splitlines()]
    for idx, line in enumerate(lines):
        if _HEADING_RE.match(line.strip()):
            # Next non-empty line must be prose, not another heading or EOF
            next_non_empty = next((l.strip() for l in lines[idx + 1 :] if l.strip()), None)
            assert next_non_empty is not None and not _HEADING_RE.match(next_non_empty), (
                f"Orphan heading {line!r} found in rendered prompt:\n{prompt}"
            )


def _render_editing_mode(
    available_tools: set[str],
    available_markers: set[str] | None = None,
    tool_names: dict[str, str] | None = None,
) -> str:
    mode = SerenaAgentMode.load("editing")
    mapping = tool_names if tool_names is not None else {t: t for t in available_tools}
    # Supply identity fallbacks for any tool name referenced conditionally
    all_names = {t: mapping.get(t, t) for t in ToolRegistry().get_tool_names()}
    return Template(mode.prompt).render(
        available_tools=available_tools,
        available_markers=available_markers if available_markers is not None else set(),
        tool_names=all_names,
    )


def _render_system_prompt(
    available_tools: set[str],
    available_markers: set[str] | None = None,
    tool_names: dict[str, str] | None = None,
) -> str:
    mapping = tool_names if tool_names is not None else {t: t for t in available_tools}
    all_names = {t: mapping.get(t, t) for t in ToolRegistry().get_tool_names()}
    return PromptFactory(prompts_dir=PROMPT_TEMPLATES_DIR_INTERNAL).create_system_prompt(
        context_system_prompt="",
        mode_system_prompts=[],
        available_tools=available_tools,
        available_markers=available_markers if available_markers is not None else set(),
        tool_names=all_names,
        global_memories_list=[],
    )


def test_editing_mode_prompt_conditionals_and_no_orphan_headings() -> None:
    # 1. Read-only Phase 2/3 tools live in system_prompt.yml (not editing.yml)
    default_tools = {
        "find_symbol",
        "find_referencing_symbols",
        "find_implementations",
        "find_outgoing_calls",
        "find_field_path_usages",
        "get_struct_shape",
        "replace_content",
    }
    rendered_sys = _render_system_prompt(default_tools, {"ToolMarkerSymbolicRead", "ToolMarkerSymbolicEdit"})
    _assert_no_jinja_leaks_or_orphan_headings(rendered_sys)
    for expected in (
        "find_symbol",
        "find_referencing_symbols",
        "find_implementations",
        "find_outgoing_calls",
        "find_field_path_usages",
        "get_struct_shape",
        "audit_contract=True",
        "require_complete=True",
        "authoritative",
    ):
        assert expected in rendered_sys
    assert "find_type_hierarchy" not in rendered_sys
    assert "get_code_actions" not in rendered_sys
    assert "find_impacted_tests" not in rendered_sys

    rendered_edit_default = _render_editing_mode(default_tools, {"ToolMarkerSymbolicRead", "ToolMarkerSymbolicEdit"})
    _assert_no_jinja_leaks_or_orphan_headings(rendered_edit_default)
    assert "Cross-file semantic navigation" not in rendered_edit_default
    assert "Targeted test-impact selection" not in rendered_edit_default
    assert "format_file" not in rendered_edit_default
    assert "get_code_actions" not in rendered_edit_default
    assert "apply_code_action" not in rendered_edit_default

    # 2. Only find_type_hierarchy enabled -> must NOT advertise require_complete=True (which it does not accept)
    rendered_th_only = _render_system_prompt({"find_type_hierarchy"})
    _assert_no_jinja_leaks_or_orphan_headings(rendered_th_only)
    assert "find_type_hierarchy" in rendered_th_only
    assert "require_complete=True" not in rendered_th_only

    # 3. Read-only get_code_actions without apply_code_action -> documented in system_prompt without apply_code_action
    rendered_ro_actions = _render_system_prompt({"get_code_actions"})
    _assert_no_jinja_leaks_or_orphan_headings(rendered_ro_actions)
    assert "get_code_actions" in rendered_ro_actions
    assert "apply_code_action" not in rendered_ro_actions
    assert "Canonical formatting and quick-fixes" not in _render_editing_mode({"get_code_actions"})

    # 4. Only apply_code_action without format_file or get_code_actions -> prose present, no orphan heading
    rendered_apply_only = _render_editing_mode({"apply_code_action"})
    _assert_no_jinja_leaks_or_orphan_headings(rendered_apply_only)
    assert "apply_code_action" in rendered_apply_only
    assert "get_code_actions" not in rendered_apply_only

    # 5. All Phase 2/3 tools enabled across system_prompt + editing mode
    all_opt = default_tools | {
        "find_type_hierarchy",
        "format_file",
        "get_code_actions",
        "apply_code_action",
        "find_impacted_tests",
    }
    rendered_all_sys = _render_system_prompt(all_opt, {"ToolMarkerSymbolicRead", "ToolMarkerSymbolicEdit"})
    rendered_all_edit = _render_editing_mode(all_opt, {"ToolMarkerSymbolicRead", "ToolMarkerSymbolicEdit"})
    _assert_no_jinja_leaks_or_orphan_headings(rendered_all_sys)
    _assert_no_jinja_leaks_or_orphan_headings(rendered_all_edit)
    for expected in ("find_type_hierarchy", "find_impacted_tests", "from_git_diff=True"):
        assert expected in rendered_all_sys
    for expected in ("format_file", "get_code_actions", "apply_code_action"):
        assert expected in rendered_all_edit


def test_jetbrains_mode_excludes_every_lsp_api_mixin_tool() -> None:
    jb_mode = SerenaAgentMode.from_name_internal("jetbrains")
    excluded = set(jb_mode.excluded_tools)
    registry = ToolRegistry()
    lsp_tools = {cls.get_name_from_cls() for cls in registry.get_all_tool_classes() if issubclass(cls, LspApiMixin)}
    missing = sorted(lsp_tools - excluded)
    assert missing == [], f"LspApiMixin tools missing from jetbrains.yml excluded_tools: {missing}"


def test_system_prompt_rendering_across_tools_repl_planning_and_jetbrains(tmp_path: Path) -> None:
    # 1. Default Tools interface exposes Phase 2/3 tools without opt-in config
    cfg_tools = SerenaConfig(
        gui_log_window=False,
        web_dashboard=False,
        agent_interface=AgentInterface.TOOLS,
    )
    agent_tools = SerenaAgent(serena_config=cfg_tools)
    try:
        prompt_tools = agent_tools.create_system_prompt()
        _assert_no_jinja_leaks_or_orphan_headings(prompt_tools)
        for tool_name in (
            "find_type_hierarchy",
            "format_file",
            "get_code_actions",
            "apply_code_action",
            "find_impacted_tests",
        ):
            assert tool_name in prompt_tools
    finally:
        agent_tools.on_shutdown()

    # 2. Default REPL interface maps Phase 2/3 tool references to lsp.* without opt-in config
    cfg_repl = SerenaConfig(
        gui_log_window=False,
        web_dashboard=False,
        agent_interface=AgentInterface.REPL,
    )
    agent_repl = SerenaAgent(serena_config=cfg_repl)
    try:
        prompt_repl = agent_repl.create_system_prompt()
        _assert_no_jinja_leaks_or_orphan_headings(prompt_repl)
        for method_name in (
            "lsp.find_type_hierarchy",
            "lsp.format_file",
            "lsp.get_code_actions",
            "lsp.apply_code_action",
            "lsp.find_impacted_tests",
        ):
            assert method_name in prompt_repl
    finally:
        agent_repl.on_shutdown()

    # 3. Planning (read-only) mode excludes edit tools cleanly
    cfg_plan = SerenaConfig(
        gui_log_window=False,
        web_dashboard=False,
        agent_interface=AgentInterface.TOOLS,
        default_modes=["planning", "interactive"],
        included_optional_tools=["format_file", "get_code_actions", "apply_code_action", "find_impacted_tests"],
    )
    agent_plan = SerenaAgent(serena_config=cfg_plan)
    try:
        active_plan_tools = set(agent_plan.get_active_tool_names())
        assert "format_file" not in active_plan_tools
        assert "apply_code_action" not in active_plan_tools
        assert "get_code_actions" in active_plan_tools
        assert "find_impacted_tests" in active_plan_tools
        prompt_plan = agent_plan.create_system_prompt()
        _assert_no_jinja_leaks_or_orphan_headings(prompt_plan)
        for read_only_tool in (
            "find_symbol",
            "find_referencing_symbols",
            "find_implementations",
            "find_outgoing_calls",
            "find_field_path_usages",
            "get_struct_shape",
            "find_type_hierarchy",
            "get_code_actions",
            "find_impacted_tests",
        ):
            assert read_only_tool in prompt_plan, f"Expected {read_only_tool} guidance in planning mode prompt"
        assert "format_file" not in prompt_plan
        assert "apply_code_action" not in prompt_plan
    finally:
        agent_plan.on_shutdown()

    # 4. JetBrains backend exposes zero LspApiMixin tools
    cfg_jb = SerenaConfig(
        gui_log_window=False,
        web_dashboard=False,
        agent_interface=AgentInterface.TOOLS,
        language_backend=BuiltinLanguageBackend.JETBRAINS.get_instance(),
        included_optional_tools=["find_type_hierarchy", "format_file", "get_code_actions", "apply_code_action", "find_impacted_tests"],
    )
    agent_jb = SerenaAgent(serena_config=cfg_jb)
    try:
        active_jb = set(agent_jb.get_active_tool_names())
        for tool_name in (
            "find_type_hierarchy",
            "format_file",
            "get_code_actions",
            "apply_code_action",
            "find_impacted_tests",
        ):
            assert tool_name not in active_jb, f"{tool_name} leaked into JetBrains backend!"
        prompt_jb = agent_jb.create_system_prompt()
        _assert_no_jinja_leaks_or_orphan_headings(prompt_jb)
    finally:
        agent_jb.on_shutdown()

    # 5. M11: ProjectConfig(read_only=True) with editing.yml on Tools & REPL excludes edit tools cleanly
    for iface in (AgentInterface.TOOLS, AgentInterface.REPL):
        ro_cfg = SerenaConfig(
            gui_log_window=False,
            web_dashboard=False,
            agent_interface=iface,
            default_modes=["editing", "interactive"],
            included_optional_tools=["format_file", "get_code_actions", "apply_code_action", "find_impacted_tests"],
            included_apis=["lsp.format_file", "lsp.get_code_actions", "lsp.apply_code_action", "lsp.find_impacted_tests"],
        )
        ro_proj = Project(
            project_root=str(tmp_path),
            project_config=ProjectConfig(
                project_name=f"ro_prompt_{iface.value}",
                language_servers=[],
                read_only=True,
                ignore_all_files_in_gitignore=False,
            ),
            serena_config=ro_cfg,
        )
        ro_cfg.projects = [RegisteredProject.from_project_instance(ro_proj)]
        ro_agent = SerenaAgent(project=f"ro_prompt_{iface.value}", serena_config=ro_cfg)
        try:
            prompt_ro = ro_agent.create_system_prompt()
            _assert_no_jinja_leaks_or_orphan_headings(prompt_ro)
            assert "format_file" not in prompt_ro
            assert "apply_code_action" not in prompt_ro
            assert "get_code_actions" in prompt_ro
        finally:
            ro_agent.on_shutdown()

    # 6. M11: Planning & JetBrains on REPL interface
    for extra_kwargs in (
        {"default_modes": ["planning", "interactive"]},
        {"language_backend": BuiltinLanguageBackend.JETBRAINS.get_instance()},
    ):
        repl_cfg = SerenaConfig(
            gui_log_window=False,
            web_dashboard=False,
            agent_interface=AgentInterface.REPL,
            included_apis=["lsp.format_file", "lsp.get_code_actions", "lsp.apply_code_action", "lsp.find_impacted_tests"],
            **extra_kwargs,
        )
        repl_agent = SerenaAgent(serena_config=repl_cfg)
        try:
            prompt_r = repl_agent.create_system_prompt()
            _assert_no_jinja_leaks_or_orphan_headings(prompt_r)
            assert "lsp.format_file" not in prompt_r
            assert "lsp.apply_code_action" not in prompt_r
        finally:
            repl_agent.on_shutdown()


def test_single_project_gates_matlab_only_field_tools_and_all_mcp_params_are_documented(tmp_path: Path) -> None:
    from serena.agent import SerenaAgent
    from serena.config.context_mode import SerenaAgentContext
    from serena.config.serena_config import AgentInterface, ProjectConfig, RegisteredProject, SerenaConfig
    from serena.mcp import SerenaFastMCPTool
    from serena.project import Project
    from solidlsp.ls_config import LanguageServerId

    # single-project non-MATLAB context omits MATLAB-only field/struct tools
    py_dir = tmp_path / "py_proj"
    py_dir.mkdir()
    py_cfg = SerenaConfig(gui_log_window=False, web_dashboard=False, agent_interface=AgentInterface.TOOLS)
    py_proj = Project(
        project_root=str(py_dir),
        project_config=ProjectConfig(project_name="py_proj", language_servers=[], ignore_all_files_in_gitignore=False),
        serena_config=py_cfg,
    )
    py_cfg.projects = [RegisteredProject.from_project_instance(py_proj)]
    py_agent = SerenaAgent(project="py_proj", serena_config=py_cfg, context=SerenaAgentContext.load("ide"))
    try:
        py_exposed = {t.get_name() for t in py_agent.get_exposed_tool_instances()}
        assert "find_field_path_usages" not in py_exposed
        assert "get_struct_shape" not in py_exposed
    finally:
        py_agent.on_shutdown()

    # single-project MATLAB context retains both MATLAB field/struct tools
    mat_dir = tmp_path / "mat_proj"
    mat_dir.mkdir()
    mat_cfg = SerenaConfig(gui_log_window=False, web_dashboard=False, agent_interface=AgentInterface.TOOLS)
    mat_proj = Project(
        project_root=str(mat_dir),
        project_config=ProjectConfig(
            project_name="mat_proj",
            language_servers=[LanguageServerId.MATLAB],
            ignore_all_files_in_gitignore=False,
        ),
        serena_config=mat_cfg,
    )
    mat_cfg.projects = [RegisteredProject.from_project_instance(mat_proj)]
    mat_agent = SerenaAgent(project="mat_proj", serena_config=mat_cfg, context=SerenaAgentContext.load("ide"))
    try:
        mat_exposed = {t.get_name() for t in mat_agent.get_exposed_tool_instances()}
        assert "find_field_path_usages" in mat_exposed
        assert "get_struct_shape" in mat_exposed
    finally:
        mat_agent.on_shutdown()

    # multi-project tools mode labels MATLAB-only tools and documents every MCP parameter
    multi_cfg = SerenaConfig(gui_log_window=False, web_dashboard=False, agent_interface=AgentInterface.TOOLS)
    multi_agent = SerenaAgent(serena_config=multi_cfg, context=SerenaAgentContext.load("desktop-app"))
    try:
        schemas = {
            t.get_name(): SerenaFastMCPTool(t, openai_tool_compatible=False, structured_output=False)
            for t in multi_agent.get_exposed_tool_instances()
        }
        assert schemas["find_field_path_usages"].description.startswith("MATLAB only:")
        assert schemas["get_struct_shape"].description.startswith("MATLAB only:")
        missing_param_docs = [
            (name, param)
            for name, tool_schema in schemas.items()
            for param, prop in tool_schema.parameters.get("properties", {}).items()
            if not prop.get("description")
        ]
        assert missing_param_docs == []
    finally:
        multi_agent.on_shutdown()

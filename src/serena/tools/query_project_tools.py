# SPDX-License-Identifier: GPL-3.0-or-later

import json

from serena.jetbrains.jetbrains_plugin_client import JetBrainsPluginClientManager
from serena.project_server import ProjectServer, ProjectServerClient
from serena.tools import Tool, ToolMarkerDoesNotRequireActiveProject, ToolMarkerOptional


class ListQueryableProjectsTool(Tool, ToolMarkerOptional, ToolMarkerDoesNotRequireActiveProject):
    """
    Tool for listing all projects that can be queried by the QueryProjectTool.
    """

    def apply(self, symbol_access: bool = True) -> str:
        """
        Lists available projects that can be queried with `query_project`.

        :param symbol_access: whether to return only projects for which symbol access is available. Default: true
        :return: project names and roots
        """
        # determine relevant projects
        registered_projects = self.agent.serena_config.projects
        if symbol_access:
            backend = self.agent.get_language_backend()
            if backend.is_jetbrains():
                # projects with open IDE instances can be queried
                matched_clients = JetBrainsPluginClientManager().match_clients(registered_projects)
                try:
                    relevant_projects = [mc.registered_project for mc in matched_clients]
                finally:
                    for mc in matched_clients:
                        mc.client.close()
            else:
                # all projects can be queried via ProjectServer (which instantiates projects dynamically)
                relevant_projects = registered_projects
        else:
            relevant_projects = registered_projects

        # return project names and roots
        result = {p.project_name: str(p.project_root) for p in relevant_projects}
        return self._to_json(result)


class QueryProjectTool(Tool, ToolMarkerOptional, ToolMarkerDoesNotRequireActiveProject):
    """
    Tool for querying external project information (i.e. information from projects other than the current one),
    by executing a read-only tool.
    """

    def apply(self, project_name: str, tool_name: str, tool_params_json: str) -> str:
        """
        Queries a project by executing a read-only Serena tool. The tool will be executed in the context of the project.
        Use this to query information from projects other than the activated project.

        :param project_name: the name of the project to query (or root path)
        :param tool_name: the name of the tool to execute in the other project. The tool must be read-only.
        :param tool_params_json: the parameters to pass to the tool, encoded as a JSON string
        """
        if tool_name in ProjectServer._DISALLOWED_QUERY_PROJECT_TOOLS:
            raise ValueError(f"Tool {tool_name} cannot be executed via query_project.")
        tool = self.agent.get_tool_by_name(tool_name)
        if not tool.is_readonly():
            raise ValueError(f"Tool {tool_name} is not read-only and cannot be executed in another project.")
        if not tool.is_active():
            raise ValueError(f"Tool {tool_name} is not active and cannot be executed via query_project.")
        params = json.loads(tool_params_json)
        if not isinstance(params, dict):
            raise ValueError("tool_params_json must decode to a JSON object.")
        if self._is_project_server_required(tool):
            client = ProjectServerClient(self.agent.serena_config)
            return client.query_project(project_name, tool_name, tool_params_json)
        else:
            registered_project = self.agent.serena_config.get_registered_project(project_name)
            if registered_project is None:
                raise ValueError(f"Project {project_name} is not registered and cannot be queried.")
            project = registered_project.get_project_instance(self.agent.serena_config)
            project.set_agent(self.agent)
            from serena.agent import ToolSet
            from serena.config.serena_config import NamedToolInclusionDefinition

            base_toolset = getattr(self.agent, "_base_toolset", None) or ToolSet.default()
            if project.is_trusted():
                effective_toolset = base_toolset.apply(project.project_config)
            elif project.project_config.excluded_tools:
                effective_toolset = base_toolset.apply(
                    NamedToolInclusionDefinition(
                        name=f"QueryProjectExclusions[{project.project_name}]",
                        excluded_tools=list(project.project_config.excluded_tools),
                    )
                )
            else:
                effective_toolset = base_toolset
            if not effective_toolset.includes_name(tool_name):
                raise ValueError(f"Tool {tool_name} is excluded for project {project_name}.")
            with tool.agent.active_project_context(project), tool.agent.active_toolset_context(effective_toolset):
                return tool.apply(**params)

    def _is_project_server_required(self, tool: Tool) -> bool:
        # The project server is relevant to the LSP backend only
        if not self.agent.get_language_backend().is_lsp():
            return False
        # Note: As long as only read-only tools are considered, only symbolic tools require the project server.
        #   But if we were to allow non-read-only tools, then tools using a CodeEditor also indirectly require language servers.
        if not tool.is_readonly():
            raise ValueError(f"Tool {tool.get_name_from_cls()} is not read-only and cannot be executed in another project.")
        return tool.is_symbolic()

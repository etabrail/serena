# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
import pickle
import re
import socket
import threading
import urllib.error
import urllib.request
from html import escape
from typing import TYPE_CHECKING, Any, Self
from urllib.parse import urlparse

import yaml
from filelock import FileLock
from flask import Flask, Response, abort, redirect, request, send_from_directory
from pydantic import BaseModel
from sensai.util import logging

from serena.analytics import ToolUsageStats
from serena.config.serena_config import SerenaConfig, SerenaPaths
from serena.constants import SERENA_DASHBOARD_DIR, SerenaPorts
from serena.task_executor import TaskExecutor
from serena.tools import ReadMemoryTool
from serena.util.file_system import is_symlink_or_junction, write_bytes_atomic, write_file_atomic
from serena.util.logging import MemoryLogHandler
from serena.util.pypi import PyPIPackageInfo
from serena.util.version import Version
from solidlsp.ls_config import LanguageServerRegistry

if TYPE_CHECKING:
    from serena.agent import SerenaAgent

log = logging.getLogger(__name__)

# disable Werkzeug's logging to avoid cluttering the output
logging.getLogger("werkzeug").setLevel(logging.WARNING)


class RequestLog(BaseModel):
    start_idx: int = 0


class ResponseLog(BaseModel):
    messages: list[str]
    max_idx: int
    active_project: str | None = None


class ResponseToolNames(BaseModel):
    tool_names: list[str]


class ResponseToolStats(BaseModel):
    stats: dict[str, dict[str, int]]


class ResponseFacadeMethod(BaseModel):
    name: str
    is_enabled: bool


class ResponseFacade(BaseModel):
    name: str
    is_enabled: bool
    methods: list[ResponseFacadeMethod]


class ResponseConfigOverview(BaseModel):
    web_dashboard_open_on_launch: bool | None
    active_project: dict[str, str | bool | None]
    context: dict[str, str]
    modes: list[dict[str, str]]
    active_tools: list[str]
    agent_interface: str
    language_backend: str
    facades: list[ResponseFacade] | None
    tool_stats_summary: dict[str, dict[str, int]]
    repl_stats_summary: dict[str, dict[str, int]]
    registered_projects: list[dict[str, str | bool]]
    available_tools: list[dict[str, str | bool]]
    available_modes: list[dict[str, str | bool]]
    available_contexts: list[dict[str, str | bool]]
    available_memories: list[str] | None
    jetbrains_mode: bool
    languages: list[str]
    encoding: str | None
    current_client: str | None
    serena_version: str
    newer_serena_version: str | None


class ResponseAvailableLanguages(BaseModel):
    languages: list[str]


class RequestAddLanguage(BaseModel):
    language: str


class RequestRemoveLanguage(BaseModel):
    language: str


class RequestGetMemory(BaseModel):
    memory_name: str


class ResponseGetMemory(BaseModel):
    content: str
    memory_name: str


class RequestSaveMemory(BaseModel):
    memory_name: str
    content: str


class RequestDeleteMemory(BaseModel):
    memory_name: str


class RequestRenameMemory(BaseModel):
    old_name: str
    new_name: str


class ResponseGetSerenaConfig(BaseModel):
    content: str


class RequestSaveSerenaConfig(BaseModel):
    content: str


class RequestCancelTaskExecution(BaseModel):
    task_id: int


class QueuedExecution(BaseModel):
    task_id: int
    is_running: bool
    name: str
    finished_successfully: bool
    logged: bool

    @classmethod
    def from_task_info(cls, task_info: TaskExecutor.TaskInfo) -> Self:
        return cls(
            task_id=task_info.task_id,
            is_running=task_info.is_running,
            name=task_info.name,
            finished_successfully=task_info.finished_successfully(),
            logged=task_info.logged,
        )


class ReadNews:
    def __init__(self, read_ids: list[str], legacy_last_read_id: str | None = None):
        self._read_ids = set(read_ids)
        self._legacy_last_read_id = legacy_last_read_id

    class _RemappingUnpickler(pickle.Unpickler):
        _ALLOWED = frozenset(
            {
                ("serena.dashboard", "ReadNews"),
                ("serena.dashboard.dashboard_api", "ReadNews"),
                ("builtins", "set"),
                ("builtins", "frozenset"),
            }
        )

        def find_class(self, module, name):
            if (module, name) not in self._ALLOWED:
                raise pickle.UnpicklingError(f"Disallowed class in ReadNews cache: {module}.{name}")
            if (module, name) in {("serena.dashboard", "ReadNews"), ("serena.dashboard.dashboard_api", "ReadNews")}:
                return ReadNews
            return super().find_class(module, name)

    @staticmethod
    def load() -> "ReadNews":
        read_news_path = SerenaPaths().news_read_items_file
        legacy_last_read_id_path = SerenaPaths().news_legacy_last_read_id_file

        def load_legacy_last_read_id() -> str | None:
            if not os.path.exists(legacy_last_read_id_path):
                return None
            with open(legacy_last_read_id_path, encoding="utf-8") as f:
                last_read_news_id = f.read().strip()
                if last_read_news_id == "20262103":
                    last_read_news_id = "20260321"  # fix originally misnamed news id
                return last_read_news_id

        os.makedirs(os.path.dirname(read_news_path) or ".", exist_ok=True)
        with FileLock(read_news_path + ".lock"):
            if os.path.exists(read_news_path):
                if is_symlink_or_junction(read_news_path):
                    log.warning("Refusing to unpickle symlink/junction news cache at %s; using fresh state", read_news_path)
                    return ReadNews(read_ids=[], legacy_last_read_id=None)
                try:
                    with open(read_news_path, "rb") as f:
                        loaded = ReadNews._RemappingUnpickler(f).load()
                        if isinstance(loaded, ReadNews):
                            return loaded
                        log.warning("Unexpected object type in news cache at %s; using fresh state", read_news_path)
                except Exception as e:
                    log.warning("Failed to load news cache at %s (%s); using fresh state", read_news_path, e)
                return ReadNews(read_ids=[], legacy_last_read_id=None)
            else:
                instance = ReadNews(read_ids=[], legacy_last_read_id=load_legacy_last_read_id())
                instance._save(_lock_held=True)
                try:
                    os.unlink(legacy_last_read_id_path)
                except OSError:
                    pass
                return instance

    _SAVE_LOCK = threading.Lock()

    def _save(self, *, _lock_held: bool = False) -> None:
        target_path = SerenaPaths().news_read_items_file
        if is_symlink_or_junction(target_path) or is_symlink_or_junction(os.path.dirname(target_path)):
            log.warning("Refusing to write news cache through symlink/junction: %s", target_path)
            return

        def _write_locked() -> None:
            with self._SAVE_LOCK:
                payload = pickle.dumps(self)
                write_bytes_atomic(target_path, payload, forbid_symlink=True)

        if _lock_held:
            _write_locked()
        else:
            os.makedirs(os.path.dirname(target_path) or ".", exist_ok=True)
            with FileLock(target_path + ".lock"):
                _write_locked()

    def is_read(self, identifier: str) -> bool:
        with self._SAVE_LOCK:
            if identifier in self._read_ids:
                return True
            if self._legacy_last_read_id is not None and identifier <= self._legacy_last_read_id:
                return True
            return False

    def mark_read(self, identifier: str) -> None:
        """
        Marks the given news snippet as read, merging with concurrent writers on disk before saving.
        """
        target_path = SerenaPaths().news_read_items_file
        if is_symlink_or_junction(target_path) or is_symlink_or_junction(os.path.dirname(target_path)):
            with self._SAVE_LOCK:
                self._read_ids.add(identifier)
            log.warning("Refusing to write news cache through symlink/junction: %s", target_path)
            return
        os.makedirs(os.path.dirname(target_path) or ".", exist_ok=True)
        with FileLock(target_path + ".lock"):
            with self._SAVE_LOCK:
                if os.path.exists(target_path) and not is_symlink_or_junction(target_path):
                    try:
                        with open(target_path, "rb") as f:
                            loaded = ReadNews._RemappingUnpickler(f).load()
                        if isinstance(loaded, ReadNews):
                            self._read_ids.update(loaded._read_ids)
                            if loaded._legacy_last_read_id is not None and (
                                self._legacy_last_read_id is None or loaded._legacy_last_read_id > self._legacy_last_read_id
                            ):
                                self._legacy_last_read_id = loaded._legacy_last_read_id
                    except Exception:
                        log.debug("Failed to reload news cache before merge; overwriting with in-memory state", exc_info=True)
                self._read_ids.add(identifier)
                payload = pickle.dumps(self)
                write_bytes_atomic(target_path, payload, forbid_symlink=True)


class SerenaDashboardAPI:
    BASE_PORT = SerenaPorts.DASHBOARD_API_BASE_PORT

    log = logging.getLogger(__qualname__)

    def __init__(
        self,
        memory_log_handler: MemoryLogHandler,
        tool_names: list[str],
        agent: "SerenaAgent",
        tool_usage_stats: ToolUsageStats | None = None,
        host: str = "127.0.0.1",
        trusted_hosts: list[str] | None = None,
    ) -> None:
        self._memory_log_handler = memory_log_handler
        self._tool_names = tool_names
        self._agent = agent
        self._host = host
        self._app = Flask(self.__class__.__name__)
        if trusted_hosts:
            self._app.config["TRUSTED_HOSTS"] = trusted_hosts
        self._tool_usage_stats = tool_usage_stats
        self._loaded_news: dict[str, str] = {}
        self._news_ready = threading.Event()
        self._setup_routes()
        self._read_news = ReadNews.load()
        self._newer_serena_version: str | None = None

        # register callback for config changes
        self._current_config_overview: dict[str, Any] | None = None
        self._agent.register_config_changed_callback(self._on_agent_config_changed)

        # start threads for background computations
        # * fetch remote news in background on startup (non-blocking)
        threading.Thread(target=self._fetch_news, daemon=True).start()
        # * determine if a newer Serena version is available
        threading.Thread(target=self._determine_newer_serena_version, daemon=True).start()

    @property
    def memory_log_handler(self) -> MemoryLogHandler:
        return self._memory_log_handler

    def _determine_newer_serena_version(self) -> str | None:
        """
        Checks for availability of a newer Serena version on PyPI and stores it in self._newer_serena_version if found.
        """
        try:
            # query PyPI for the latest released version
            latest_serena_version = PyPIPackageInfo("serena-agent").get_latest_version(timeout_secs=5)

            # compare against the running version
            latest_version = Version(latest_serena_version)
            current_version = Version(self._agent.version)
            log.debug("Latest available Serena version on PyPI: %s, current version: %s", latest_version, current_version)
            if not current_version.is_at_least(*latest_version.components):
                self._newer_serena_version = latest_serena_version
        except Exception as e:
            log.info("Failed to check for newer Serena version on PyPI: %s", e)

    def _setup_routes(self) -> None:
        @self._app.before_request
        def enforce_same_origin() -> None:
            # Block cross-site CSRF and cross-origin browser reads/mutations on dashboard routes
            sec_fetch_site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_fetch_site == "cross-site" and (request.method not in ("GET", "HEAD") or request.path == "/get_serena_config"):
                abort(403)
            origin = request.headers.get("Origin")
            if origin is not None:
                parsed_origin = urlparse(origin)
                if parsed_origin.scheme not in ("http", "https") or (parsed_origin.netloc or "").lower() != (request.host or "").lower():
                    abort(403)

        @self._app.route("/")
        def redirect_to_dashboard() -> Response:
            return redirect("/dashboard/")  # type: ignore[return-value]

        # Static files
        @self._app.route("/dashboard/<path:filename>")
        def serve_dashboard(filename: str) -> Response:
            return send_from_directory(SERENA_DASHBOARD_DIR, filename)

        @self._app.route("/dashboard/")
        def serve_dashboard_index() -> Response:
            return send_from_directory(SERENA_DASHBOARD_DIR, "index.html")

        # API routes

        @self._app.route("/heartbeat", methods=["GET"])
        def get_heartbeat() -> dict[str, Any]:
            return {"status": "alive"}

        @self._app.route("/get_log_messages", methods=["POST"])
        def get_log_messages() -> dict[str, Any]:
            request_data = request.get_json()
            if not request_data:
                request_log = RequestLog()
            else:
                request_log = RequestLog.model_validate(request_data)

            result = self._get_log_messages(request_log)
            return result.model_dump()

        @self._app.route("/get_tool_names", methods=["GET"])
        def get_tool_names() -> dict[str, Any]:
            result = self._get_tool_names()
            return result.model_dump()

        @self._app.route("/get_tool_stats", methods=["GET"])
        def get_tool_stats_route() -> dict[str, Any]:
            result = self._get_tool_stats()
            return result.model_dump()

        @self._app.route("/clear_tool_stats", methods=["POST"])
        def clear_tool_stats_route() -> dict[str, str]:
            self._clear_tool_stats()
            return {"status": "cleared"}

        @self._app.route("/clear_logs", methods=["POST"])
        def clear_logs() -> dict[str, str]:
            self._memory_log_handler.clear_log_messages()
            return {"status": "cleared"}

        @self._app.route("/get_token_count_estimator_name", methods=["GET"])
        def get_token_count_estimator_name() -> dict[str, str]:
            estimator_name = self._tool_usage_stats.token_estimator_name if self._tool_usage_stats else "unknown"
            return {"token_count_estimator_name": estimator_name}

        @self._app.route("/get_config_overview", methods=["GET"])
        def get_config_overview() -> dict[str, Any]:
            result = self._current_config_overview
            if result is None:
                raise ValueError("Config overview not yet available")
            return result

        @self._app.route("/save_web_dashboard_open_on_launch", methods=["POST"])
        def save_web_dashboard_open_on_launch() -> dict[str, str]:
            # require an explicit boolean choice
            request_data = request.get_json()
            value = request_data.get("web_dashboard_open_on_launch") if isinstance(request_data, dict) else None
            if not isinstance(value, bool):
                return {"status": "error", "message": "web_dashboard_open_on_launch must be a boolean"}

            # persist the preference through the task executor
            def run() -> None:
                self._agent.serena_config.save_web_dashboard_open_on_launch(value)

            try:
                self._agent.execute_task(run, logged=True, name="SaveWebDashboardOpenOnLaunch")
                return {"status": "success"}
            except Exception as e:
                return {"status": "error", "message": str(e)}

        @self._app.route("/shutdown", methods=["PUT"])
        def shutdown() -> dict[str, str]:
            self._agent.shutdown()
            return {"status": "shutting down"}

        @self._app.route("/get_available_languages", methods=["GET"])
        def get_available_languages() -> dict[str, Any]:
            result = self._get_available_languages()
            return result.model_dump()

        @self._app.route("/add_language", methods=["POST"])
        def add_language() -> dict[str, str]:
            request_data = request.get_json()
            if not request_data:
                return {"status": "error", "message": "No data provided"}
            request_add_language = RequestAddLanguage.model_validate(request_data)
            try:
                self._add_language(request_add_language)
                return {"status": "success", "message": f"Language {request_add_language.language} added successfully"}
            except Exception as e:
                return {"status": "error", "message": str(e)}

        @self._app.route("/remove_language", methods=["POST"])
        def remove_language() -> dict[str, str]:
            request_data = request.get_json()
            if not request_data:
                return {"status": "error", "message": "No data provided"}
            request_remove_language = RequestRemoveLanguage.model_validate(request_data)
            try:
                self._remove_language(request_remove_language)
                return {"status": "success", "message": f"Language {request_remove_language.language} removed successfully"}
            except Exception as e:
                return {"status": "error", "message": str(e)}

        @self._app.route("/get_memory", methods=["POST"])
        def get_memory() -> dict[str, Any]:
            request_data = request.get_json()
            if not request_data:
                return {"status": "error", "message": "No data provided"}
            request_get_memory = RequestGetMemory.model_validate(request_data)
            try:
                result = self._get_memory(request_get_memory)
                return result.model_dump()
            except Exception as e:
                return {"status": "error", "message": str(e)}

        @self._app.route("/save_memory", methods=["POST"])
        def save_memory() -> dict[str, str]:
            request_data = request.get_json()
            if not request_data:
                return {"status": "error", "message": "No data provided"}
            request_save_memory = RequestSaveMemory.model_validate(request_data)
            try:
                self._save_memory(request_save_memory)
                return {"status": "success", "message": f"Memory {request_save_memory.memory_name} saved successfully"}
            except Exception as e:
                return {"status": "error", "message": str(e)}

        @self._app.route("/delete_memory", methods=["POST"])
        def delete_memory() -> dict[str, str]:
            request_data = request.get_json()
            if not request_data:
                return {"status": "error", "message": "No data provided"}
            request_delete_memory = RequestDeleteMemory.model_validate(request_data)
            try:
                self._delete_memory(request_delete_memory)
                return {"status": "success", "message": f"Memory {request_delete_memory.memory_name} deleted successfully"}
            except Exception as e:
                return {"status": "error", "message": str(e)}

        @self._app.route("/rename_memory", methods=["POST"])
        def rename_memory() -> dict[str, str]:
            request_data = request.get_json()
            if not request_data:
                return {"status": "error", "message": "No data provided"}
            request_rename_memory = RequestRenameMemory.model_validate(request_data)
            try:
                result_message = self._rename_memory(request_rename_memory)
                return {"status": "success", "message": result_message}
            except Exception as e:
                return {"status": "error", "message": str(e)}

        @self._app.route("/get_serena_config", methods=["GET"])
        def get_serena_config() -> dict[str, Any]:
            try:
                result = self._get_serena_config()
                return result.model_dump()
            except Exception as e:
                return {"status": "error", "message": str(e)}

        @self._app.route("/save_serena_config", methods=["POST"])
        def save_serena_config() -> dict[str, str]:
            request_data = request.get_json()
            if not request_data:
                return {"status": "error", "message": "No data provided"}
            request_save_config = RequestSaveSerenaConfig.model_validate(request_data)
            try:
                self._save_serena_config(request_save_config)
                return {"status": "success", "message": "Serena config saved successfully"}
            except Exception as e:
                return {"status": "error", "message": str(e)}

        @self._app.route("/queued_task_executions", methods=["GET"])
        def get_queued_executions() -> dict[str, Any]:
            try:
                current_executions = self._agent.get_current_tasks()
                response = [QueuedExecution.from_task_info(task_info).model_dump() for task_info in current_executions]
                return {"queued_executions": response, "status": "success"}
            except Exception as e:
                return {"status": "error", "message": str(e)}

        @self._app.route("/cancel_task_execution", methods=["POST"])
        def cancel_task_execution() -> dict[str, Any]:
            request_data = request.get_json()
            try:
                request_cancel_task = RequestCancelTaskExecution.model_validate(request_data)
                for task in self._agent.get_current_tasks():
                    if task.task_id == request_cancel_task.task_id:
                        task.cancel()
                        return {"status": "success", "was_cancelled": True}
                return {
                    "status": "success",
                    "was_cancelled": False,
                    "message": f"Task with id {escape(str(request_cancel_task.task_id))} not found, maybe execution was already finished",
                }
            except Exception as e:
                return {"status": "error", "message": str(e), "was_cancelled": False}

        @self._app.route("/last_execution", methods=["GET"])
        def get_last_execution() -> dict[str, Any]:
            try:
                last_execution_info = self._agent.get_last_executed_task()
                response = QueuedExecution.from_task_info(last_execution_info).model_dump() if last_execution_info is not None else None
                return {"last_execution": response, "status": "success"}
            except Exception as e:
                return {"status": "error", "message": str(e)}

        @self._app.route("/fetch_unread_news", methods=["GET"])
        def fetch_unread_news() -> dict[str, dict[str, str] | str]:
            def _fetch_unread_news() -> dict[str, str]:
                """News ids are strings of format YYYYMMDD (publication dates)"""
                self._news_ready.wait()
                all_news = self._loaded_news

                serena_config_creation_date = SerenaConfig.get_config_file_creation_date()
                if serena_config_creation_date is None:
                    # should not normally happen, since config file should exist when the dashboard is started
                    # We assume a fresh installation in this case
                    log.error("Serena config file not found when starting the dashboard")
                    return {}
                serena_config_creation_date = serena_config_creation_date.strftime("%Y%m%d")

                # filter for news after the installation date
                post_installation_news = {k: v for k, v in all_news.items() if k >= serena_config_creation_date}

                # read unread news
                return {k: v for k, v in post_installation_news.items() if not self._read_news.is_read(k)}

            try:
                unread_news = _fetch_unread_news()
                return {"news": unread_news, "status": "success"}
            except Exception as e:
                return {"status": "error", "message": str(e)}

        @self._app.route("/mark_news_snippet_as_read", methods=["POST"])
        def mark_news_snippet_as_read() -> dict[str, str]:
            try:
                request_data = request.get_json()
                raw_id = request_data.get("news_snippet_id") if isinstance(request_data, dict) else None
                if not isinstance(raw_id, str) or not raw_id.strip():
                    return {"status": "error", "message": "news_snippet_id must be a non-empty string"}
                self._read_news.mark_read(raw_id)
                return {"status": "success", "message": f"Marked news snippet {escape(raw_id)} as read"}
            except Exception as e:
                return {"status": "error", "message": str(e)}

    def _get_log_messages(self, request_log: RequestLog) -> ResponseLog:
        messages = self._memory_log_handler.get_log_messages(from_idx=request_log.start_idx)
        project = self._agent.get_active_project()
        project_name = project.project_name if project else None
        return ResponseLog(messages=messages.messages, max_idx=messages.max_idx, active_project=project_name)

    def _get_tool_names(self) -> ResponseToolNames:
        return ResponseToolNames(tool_names=self._tool_names)

    def _get_tool_stats(self) -> ResponseToolStats:
        if self._tool_usage_stats is not None:
            return ResponseToolStats(stats=self._tool_usage_stats.get_tool_stats_dict())
        else:
            return ResponseToolStats(stats={})

    def _clear_tool_stats(self) -> None:
        if self._tool_usage_stats is not None:
            self._tool_usage_stats.clear()

    def _compute_config_overview(self) -> ResponseConfigOverview:
        from serena.config.context_mode import SerenaAgentContext, SerenaAgentMode
        from serena.tools.tools_base import Tool

        # Get active project info
        project = self._agent.get_active_project()
        active_project_name = project.project_name if project else None
        project_info: dict[str, str | bool | None] = {
            "name": active_project_name,
            "language": ", ".join([ls_id.get_key() for ls_id in project.project_config.language_servers]) if project else None,
            "path": str(project.project_root) if project else None,
            "is_trusted": project.is_trusted() if project else None,
        }

        # Get context info
        context = self._agent.get_context()
        context_info = {
            "name": context.name,
            "description": context.description,
            "path": SerenaAgentContext.get_path(context.name, instance=context),
        }

        # Get active modes
        modes = self._agent.get_active_modes().get_modes(include_background_base_modes=False)
        modes_info = [
            {"name": mode.name, "description": mode.description, "path": SerenaAgentMode.get_path(mode.name, instance=mode)}
            for mode in modes
        ]
        active_mode_names = [mode.name for mode in modes]

        # Get active tools
        active_tools = self._agent.get_active_tool_names()

        # Get registered projects
        registered_projects: list[dict[str, str | bool]] = []
        for proj in self._agent.serena_config.projects:
            registered_projects.append(
                {
                    "name": proj.project_name,
                    "path": str(proj.project_root),
                    "is_active": proj.project_name == active_project_name,
                }
            )

        # Get all available tools (excluding active ones)
        all_tool_names = sorted([tool.get_name_from_cls() for tool in self._agent._all_tools.values()])
        available_tools: list[dict[str, str | bool]] = []
        for tool_name in all_tool_names:
            if tool_name not in active_tools:
                available_tools.append(
                    {
                        "name": tool_name,
                        "is_active": False,
                    }
                )

        # Get all available modes
        all_mode_names = SerenaAgentMode.list_registered_mode_names()
        available_modes: list[dict[str, str | bool]] = []
        for mode_name in all_mode_names:
            try:
                mode_path = SerenaAgentMode.get_path(mode_name)
            except FileNotFoundError:
                # Skip modes that can't be found (shouldn't happen for registered modes)
                continue
            available_modes.append(
                {
                    "name": mode_name,
                    "is_active": mode_name in active_mode_names,
                    "path": mode_path,
                }
            )

        # Get all available contexts
        all_context_names = SerenaAgentContext.list_registered_context_names()
        available_contexts: list[dict[str, str | bool]] = []
        for context_name in all_context_names:
            try:
                context_path = SerenaAgentContext.get_path(context_name)
            except FileNotFoundError:
                # Skip contexts that can't be found (shouldn't happen for registered contexts)
                continue
            available_contexts.append(
                {
                    "name": context_name,
                    "is_active": context_name == context.name,
                    "path": context_path,
                }
            )

        # Get basic tool stats (just num_calls for overview)
        tool_stats_summary = {}
        if self._tool_usage_stats is not None:
            full_stats = self._tool_usage_stats.get_tool_stats_dict()
            tool_stats_summary = {name: {"num_calls": stats["num_times_called"]} for name, stats in full_stats.items()}

        # Get available memories if ReadMemoryTool is active
        available_memories = None
        if self._agent.is_tool_function_available(ReadMemoryTool) and project is not None:
            available_memories = project.memory_manager.list_memories().get_full_list()

        # Get the availability of the REPL's facades and their methods (REPL interface only)
        facades = None
        if self._agent.get_agent_interface().is_repl():
            availability_info = self._agent.get_repl().entrypoint.get_facade_availability_info()
            facades = [
                ResponseFacade(
                    name=facade_info.name,
                    is_enabled=facade_info.is_enabled,
                    methods=[ResponseFacadeMethod(name=m.name, is_enabled=m.is_enabled) for m in facade_info.methods],
                )
                for facade_info in availability_info.facades
            ]

        # Get list of languages for the active project
        ls_ids = []
        if project is not None:
            ls_ids = [ls_id.get_key() for ls_id in project.project_config.language_servers]

        # Get file encoding for the active project
        encoding = None
        if project is not None:
            encoding = project.project_config.encoding

        return ResponseConfigOverview(
            web_dashboard_open_on_launch=self._agent.serena_config.web_dashboard_open_on_launch,
            active_project=project_info,
            context=context_info,
            modes=modes_info,
            active_tools=active_tools,
            agent_interface=self._agent.get_agent_interface().value,
            language_backend=self._agent.get_language_backend().get_key(),
            facades=facades,
            tool_stats_summary=tool_stats_summary,
            repl_stats_summary={
                name: {"num_calls": count} for name, count in self._agent.get_repl_facade_method_usage_stats().get_counts().items()
            },
            registered_projects=registered_projects,
            available_tools=available_tools,
            available_modes=available_modes,
            available_contexts=available_contexts,
            available_memories=available_memories,
            jetbrains_mode=self._agent.get_language_backend().is_jetbrains(),
            languages=ls_ids,
            encoding=encoding,
            current_client=Tool.get_last_tool_call_client_str(),
            serena_version=self._agent.version,
            newer_serena_version=self._newer_serena_version,
        )

    def _on_agent_config_changed(self) -> None:
        self._current_config_overview = self._compute_config_overview().model_dump()

    def _get_available_languages(self) -> ResponseAvailableLanguages:
        def run() -> ResponseAvailableLanguages:
            all_languages = LanguageServerRegistry.get_instance().get_keys()

            # Filter out already added languages for the active project
            project = self._agent.get_active_project()
            if project:
                current_languages = [ls_id.get_key() for ls_id in project.project_config.language_servers]
                available_languages = [lang for lang in all_languages if lang not in current_languages]
            else:
                available_languages = all_languages

            return ResponseAvailableLanguages(languages=sorted(available_languages))

        return self._agent.execute_task(run, logged=False)

    def _get_memory(self, request_get_memory: RequestGetMemory) -> ResponseGetMemory:
        def run() -> ResponseGetMemory:
            project = self._agent.get_active_project()
            if project is None:
                raise ValueError("No active project")

            content = project.memory_manager.load_memory(request_get_memory.memory_name)
            return ResponseGetMemory(content=content, memory_name=request_get_memory.memory_name)

        return self._agent.execute_task(run, logged=False)

    def _save_memory(self, request_save_memory: RequestSaveMemory) -> None:
        def run() -> None:
            project = self._agent.get_active_project()
            if project is None:
                raise ValueError("No active project")
            project.memory_manager.save_memory(request_save_memory.memory_name, request_save_memory.content, is_tool_context=False)

        self._agent.execute_task(run, logged=True, name="SaveMemory")

    def _delete_memory(self, request_delete_memory: RequestDeleteMemory) -> None:
        def run() -> None:
            project = self._agent.get_active_project()
            if project is None:
                raise ValueError("No active project")
            project.memory_manager.delete_memory(request_delete_memory.memory_name, is_tool_context=False)

        self._agent.execute_task(run, logged=True, name="DeleteMemory")

    def _rename_memory(self, request_rename_memory: RequestRenameMemory) -> str:
        def run() -> str:
            project = self._agent.get_active_project()
            if project is None:
                raise ValueError("No active project")

            renaming_message, _ = project.memory_manager.rename_memory_and_propagate_references(
                request_rename_memory.old_name, request_rename_memory.new_name, is_tool_context=False
            )
            return renaming_message

        return self._agent.execute_task(run, logged=True, name="RenameMemory")

    _AUTH_SECRET_LINE_RE = re.compile(r"^([ \t]*auth_secret\s*:\s*).*$", re.MULTILINE)
    _REDACTED_AUTH_SECRET = "<redacted>"

    @classmethod
    def _rewrite_yaml_auth_secret(cls, content: str, replacement: str, *, set_if_missing: bool = False) -> str | None:
        """Structurally rewrite top-level ``auth_secret`` using ``ruamel.yaml`` while preserving comments."""
        from io import StringIO

        from ruamel.yaml import YAML

        ryaml = YAML()
        ryaml.preserve_quotes = True
        ryaml.allow_duplicate_keys = True
        data = ryaml.load(content)
        if not isinstance(data, dict):
            return None
        if "auth_secret" not in data and not set_if_missing:
            return content
        data["auth_secret"] = replacement
        buf = StringIO()
        ryaml.dump(data, buf)
        return buf.getvalue()

    def _get_serena_config(self) -> ResponseGetSerenaConfig:
        config_path = self._agent.serena_config.config_file_path
        if config_path is None or not os.path.exists(config_path):
            raise ValueError("Serena config file not found")

        with open(config_path, encoding="utf-8") as f:
            content = f.read()

        # Redact auth_secret structurally (handles quoted, flow, and multiline YAML scalars)
        redacted: str | None = None
        try:
            redacted = self._rewrite_yaml_auth_secret(content, self._REDACTED_AUTH_SECRET)
        except Exception:
            redacted = None
        if redacted is None:
            redacted = self._AUTH_SECRET_LINE_RE.sub(rf"\g<1>{self._REDACTED_AUTH_SECRET}", content)
        # Belt-and-suspenders: never expose the live auth_secret (e.g. via YAML anchors or broken multiline fallback)
        real_secret = getattr(self._agent.serena_config, "auth_secret", None)
        if isinstance(real_secret, str) and real_secret:
            if real_secret in redacted:
                redacted = redacted.replace(real_secret, self._REDACTED_AUTH_SECRET)
            for secret_line in real_secret.splitlines():
                if len(secret_line.strip()) >= 8 and secret_line in redacted:
                    redacted = redacted.replace(secret_line, self._REDACTED_AUTH_SECRET)
        return ResponseGetSerenaConfig(content=redacted)

    def _save_serena_config(self, request_save_config: RequestSaveSerenaConfig) -> None:
        def run() -> None:
            config_path = self._agent.serena_config.config_file_path
            if config_path is None:
                raise ValueError("Serena config file path not set")

            parsed = yaml.safe_load(request_save_config.content)
            if not isinstance(parsed, dict):
                raise ValueError("Serena config must be a valid YAML mapping")

            # Always preserve the server-side auth_secret so the dashboard cannot hijack or erase it
            content_to_write = request_save_config.content
            real_secret = self._agent.serena_config.auth_secret
            if real_secret:
                rewritten = self._rewrite_yaml_auth_secret(
                    content_to_write,
                    real_secret,
                    set_if_missing=True,
                )
                if rewritten is not None:
                    content_to_write = rewritten
            elif "auth_secret" in parsed and parsed.get("auth_secret") != self._REDACTED_AUTH_SECRET:
                raise ValueError("auth_secret cannot be modified via the dashboard")

            with FileLock(f"{config_path}.lock"):
                write_file_atomic(config_path, content_to_write, encoding="utf-8")
                if os.name == "posix":
                    try:
                        os.chmod(config_path, 0o600)
                    except OSError:
                        pass

        self._agent.execute_task(run, logged=True, name="SaveSerenaConfig")

    # ===== Remote News Methods =====

    # The branch from which news are fetched. Change to a feature branch for testing.
    _NEWS_JSON_URL = "https://oraios-software.de/serena_news.json"

    def _fetch_news(self) -> None:
        """Fetch news.json from GitHub using ETag-based caching and store in memory. Silently ignores network errors."""
        paths = SerenaPaths()

        headers: dict[str, str] = {}
        # Load stored ETag if available
        if os.path.exists(paths.news_etag_file) and os.path.exists(paths.news_file):
            try:
                with open(paths.news_etag_file, encoding="utf-8") as f:
                    stored_etag = f.read().strip()
                if stored_etag:
                    headers["If-None-Match"] = stored_etag
            except Exception:
                log.warning("Failed to read stored news ETag at %s, proceeding without it", paths.news_etag_file, exc_info=True)

        fetched_news_dict = None
        try:
            req = urllib.request.Request(self._NEWS_JSON_URL, headers=headers)
            with urllib.request.urlopen(req, timeout=10) as response:
                etag = response.headers.get("ETag", "")
                body = response.read().decode("utf-8")
                # Validate JSON
                fetched_news_dict = json.loads(body)
                # Store news content and ETag atomically under a shared lock
                os.makedirs(os.path.dirname(paths.news_file) or ".", exist_ok=True)
                with FileLock(paths.news_file + ".lock"):
                    write_file_atomic(paths.news_file, body, encoding="utf-8")
                    if etag:
                        write_file_atomic(paths.news_etag_file, etag, encoding="utf-8")
                log.info("Remote news updated from %s", self._NEWS_JSON_URL)
        except urllib.error.HTTPError as e:
            if e.code == 304:
                log.debug("Remote news unchanged (304 Not Modified)")
            else:
                log.warning("Failed to fetch remote news (HTTP %d): %s", e.code, e.reason)
        except Exception as e:
            log.warning("Failed to fetch remote news: %s", e)
        if fetched_news_dict is None:
            fetched_news_dict = self._load_previously_fetched_news_data()
        self._loaded_news = fetched_news_dict
        self._news_ready.set()

    @staticmethod
    def _load_previously_fetched_news_data() -> dict[str, str]:
        """Return the news data dict. Uses local cache if available, otherwise falls back to local news files."""
        paths = SerenaPaths()

        if os.path.exists(paths.news_file):
            try:
                with open(paths.news_file, encoding="utf-8") as f:
                    return json.loads(f.read())
            except Exception:
                log.warning("Failed to read cached news data from %s", paths.news_file)
        return {}

    def _add_language(self, request_add_language: RequestAddLanguage) -> None:
        language = LanguageServerRegistry.get_instance().resolve(request_add_language.language)
        # add_language is already thread-safe
        self._agent.add_language_server(language)

    def _remove_language(self, request_remove_language: RequestRemoveLanguage) -> None:
        language = LanguageServerRegistry.get_instance().resolve(request_remove_language.language)
        # remove_language is already thread-safe
        self._agent.remove_language_server(language)

    @staticmethod
    def _find_first_free_port(start_port: int, host: str) -> int:
        port = start_port
        while port <= 65535:
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                    sock.bind((host, port))
                    return port
            except OSError:
                port += 1

        raise RuntimeError(f"No free ports found starting from {start_port}")

    def run(self, port: int) -> int:
        """
        Runs the dashboard on the given host and port and returns the port number.
        """
        # patch flask.cli.show_server to avoid printing the server info
        from flask import cli

        # ty cannot model reassigning a third-party module's function attribute (it rejects any
        # replacement, even one with an identical signature), so the monkeypatch is suppressed here
        cli.show_server_banner = lambda *args, **kwargs: None  # ty: ignore[invalid-assignment]
        self._app.run(host=self._host, port=port, debug=False, use_reloader=False, threaded=True)
        return port

    def run_in_thread(self) -> tuple[threading.Thread, int]:
        port = self._find_first_free_port(self.BASE_PORT, self._host)
        log.info("Starting dashboard (listen_address=%s, port=%d)", self._host, port)
        thread = threading.Thread(target=lambda: self.run(port=port), daemon=True)
        thread.start()
        return thread, port

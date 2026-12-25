from collections.abc import Callable
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from serena.analytics import ReplFacadeMethodUsageStats
from serena.config.context_mode import SerenaAgentContext
from serena.config.serena_config import AgentInterface
from serena.dashboard.dashboard_api import SerenaDashboardAPI
from serena.language_backend import BuiltinLanguageBackend
from solidlsp.ls_config import LanguageServerId


class _DummyMemoryLogHandler:
    def get_log_messages(self, from_idx: int = 0):  # pragma: no cover - simple stub
        return SimpleNamespace(messages=[], max_idx=-1)

    def clear_log_messages(self) -> None:  # pragma: no cover - simple stub
        pass


class _DummyAgent:
    def __init__(self, project: SimpleNamespace | None) -> None:
        self._project = project

    def register_config_changed_callback(self, callback: Callable[[], None]) -> None:
        pass

    def execute_task(self, func, *, logged: bool | None = None, name: str | None = None):
        del logged, name
        return func()

    def get_active_project(self):
        return self._project


def _make_dashboard(project_languages: list[LanguageServerId] | None) -> SerenaDashboardAPI:
    project = None
    if project_languages is not None:
        project = SimpleNamespace(project_config=SimpleNamespace(language_servers=project_languages))
    agent = _DummyAgent(project)
    return SerenaDashboardAPI(memory_log_handler=_DummyMemoryLogHandler(), tool_names=[], agent=agent, tool_usage_stats=None)


def test_available_languages_include_experimental_when_no_active_project():
    dashboard = _make_dashboard(project_languages=None)
    response = dashboard._get_available_languages()
    expected = sorted(lang.value for lang in LanguageServerId.iter_all(include_experimental=True))
    assert response.languages == expected


def test_available_languages_exclude_project_languages():
    dashboard = _make_dashboard(project_languages=[LanguageServerId.PYTHON, LanguageServerId.MARKDOWN])
    response = dashboard._get_available_languages()
    available = set(response.languages)
    assert LanguageServerId.PYTHON.value not in available
    assert LanguageServerId.MARKDOWN.value not in available
    # ensure experimental languages remain available for selection
    assert LanguageServerId.ANSIBLE.value in available


@pytest.mark.parametrize("open_on_launch", [True, False, None])
@pytest.mark.parametrize("trusted", [True, False, None])
def test_config_overview_reports_project_trust(monkeypatch: pytest.MonkeyPatch, trusted: bool | None, open_on_launch: bool | None) -> None:
    # isolate background network work and provide the configuration used by the overview
    monkeypatch.setattr(SerenaDashboardAPI, "_fetch_news", lambda self: None)
    monkeypatch.setattr(SerenaDashboardAPI, "_determine_newer_serena_version", lambda self: None)
    agent = MagicMock()
    agent.version = "2.0.0"
    agent.get_context.return_value = SerenaAgentContext.load_default()
    agent.get_active_modes.return_value.get_modes.return_value = []
    agent.get_active_tool_names.return_value = []
    agent.serena_config.projects = []
    agent.serena_config.web_dashboard_open_on_launch = open_on_launch
    agent._all_tools = {}
    usage_stats = ReplFacadeMethodUsageStats()
    usage_stats.record_method_call("fs.read_file")
    usage_stats.record_method_call("fs.read_file")
    usage_stats.record_method_call("edit.replace_content")
    agent.get_repl_facade_method_usage_stats.return_value = usage_stats
    agent.is_tool_function_available.return_value = False
    agent.get_agent_interface.return_value = AgentInterface.TOOLS
    agent.get_language_backend.return_value = BuiltinLanguageBackend.LSP.get_instance()
    project = None
    if trusted is not None:
        project = MagicMock()
        project.project_name = "example"
        project.project_root = "/example"
        project.project_config.language_servers = []
        project.project_config.encoding = "utf-8"
        project.is_trusted.return_value = trusted
    agent.get_active_project.return_value = project
    dashboard = SerenaDashboardAPI(memory_log_handler=_DummyMemoryLogHandler(), tool_names=[], agent=agent)

    # expose a boolean for active projects and no trust status without a project
    response = dashboard._compute_config_overview().model_dump()
    assert response["repl_stats_summary"] == {"fs.read_file": {"num_calls": 2}, "edit.replace_content": {"num_calls": 1}}
    assert response["web_dashboard_open_on_launch"] is open_on_launch
    assert response["active_project"]["is_trusted"] is trusted
    assert response["active_project"]["name"] == ("example" if project is not None else None)


def test_dashboard_security_redacts_secret_blocks_csrf_and_handles_missing_task_id(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(SerenaDashboardAPI, "_fetch_news", lambda self: None)
    monkeypatch.setattr(SerenaDashboardAPI, "_determine_newer_serena_version", lambda self: None)
    cfg_file = tmp_path / "serena_config.yml"
    cfg_file.write_text("web_dashboard: true\nauth_secret: super-secret-value\n", encoding="utf-8")

    agent = MagicMock()
    agent.serena_config.config_file_path = str(cfg_file)
    agent.serena_config.auth_secret = "super-secret-value"
    agent.get_current_tasks.return_value = []
    agent.execute_task.side_effect = lambda fn, **_kw: fn()

    dashboard = SerenaDashboardAPI(memory_log_handler=_DummyMemoryLogHandler(), tool_names=[], agent=agent)
    with dashboard._app.test_client() as client:
        # Cross-site POST and mismatched Origin must be blocked (CSRF protection)
        assert client.post("/clear_logs", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
        assert client.post("/clear_tool_stats", headers={"Origin": "https://evil.example"}).status_code == 403

        # /get_serena_config redacts auth_secret, and /save_serena_config preserves the real secret
        cfg_resp = client.get("/get_serena_config")
        assert cfg_resp.status_code == 200
        cfg_body = cfg_resp.get_json()
        assert "super-secret-value" not in cfg_body["content"]
        assert "auth_secret: <redacted>" in cfg_body["content"]

        save_resp = client.post("/save_serena_config", json={"content": cfg_body["content"] + "gui_log_window: false\n"})
        assert save_resp.status_code == 200
        assert save_resp.get_json()["status"] == "success"
        saved_text = cfg_file.read_text(encoding="utf-8")
        assert "auth_secret: super-secret-value" in saved_text
        assert "gui_log_window: false" in saved_text

        # Non-mapping YAML is rejected
        bad_save = client.post("/save_serena_config", json={"content": "- just\n- a\n- list\n"})
        assert bad_save.get_json()["status"] == "error"

        # /cancel_task_execution with already-finished integer task_id does not crash on html.escape(int)
        cancel_resp = client.post("/cancel_task_execution", json={"task_id": 42})
        assert cancel_resp.status_code == 200
        cancel_json = cancel_resp.get_json()
        assert cancel_json["status"] == "success"
        assert cancel_json["was_cancelled"] is False
        assert "42" in cancel_json["message"]


@pytest.mark.parametrize(
    ("raw_yaml", "secret"),
    [
        ("web_dashboard: true\nauth_secret: 'quoted: secret #1'\n", "quoted: secret #1"),
        ("web_dashboard: true\nauth_secret: |\n  line-one-secret\n  line-two-secret\n", "line-one-secret\nline-two-secret\n"),
    ],
)
def test_dashboard_redacts_and_restores_quoted_and_block_auth_secret(
    tmp_path, monkeypatch: pytest.MonkeyPatch, raw_yaml: str, secret: str
) -> None:
    from ruamel.yaml import YAML

    monkeypatch.setattr(SerenaDashboardAPI, "_fetch_news", lambda self: None)
    monkeypatch.setattr(SerenaDashboardAPI, "_determine_newer_serena_version", lambda self: None)
    cfg_file = tmp_path / "serena_config.yml"
    cfg_file.write_text(raw_yaml, encoding="utf-8")

    agent = MagicMock()
    agent.serena_config.config_file_path = str(cfg_file)
    agent.serena_config.auth_secret = secret
    agent.execute_task.side_effect = lambda fn, **_kw: fn()

    dashboard = SerenaDashboardAPI(memory_log_handler=_DummyMemoryLogHandler(), tool_names=[], agent=agent)
    with dashboard._app.test_client() as client:
        cfg_resp = client.get("/get_serena_config")
        assert cfg_resp.status_code == 200
        redacted_yaml = cfg_resp.get_json()["content"]
        for line in secret.splitlines():
            assert line not in redacted_yaml
        assert "<redacted>" in redacted_yaml

        save_resp = client.post("/save_serena_config", json={"content": redacted_yaml + "\ngui_log_window: false\n"})
        assert save_resp.status_code == 200
        assert save_resp.get_json()["status"] == "success"

        # Attempting to overwrite auth_secret with a different value via /save_serena_config preserves the live secret
        hijack_resp = client.post(
            "/save_serena_config",
            json={"content": "web_dashboard: true\nauth_secret: attacker-secret\ngui_log_window: false\n"},
        )
        assert hijack_resp.status_code == 200
        assert hijack_resp.get_json()["status"] == "success"

    parsed = YAML().load(cfg_file.read_text(encoding="utf-8"))
    assert parsed["auth_secret"] == secret
    assert parsed["gui_log_window"] is False


def test_read_news_loader_rejects_disallowed_pickle_classes_and_symlinks(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    import pickle

    from serena.config.serena_config import SerenaPaths
    from serena.dashboard.dashboard_api import ReadNews

    target_path = tmp_path / "read_news.pkl"
    monkeypatch.setattr(SerenaPaths(), "news_read_items_file", str(target_path))

    # Valid pickled ReadNews loads cleanly
    original = ReadNews(read_ids=["item-1"])
    with target_path.open("wb") as f:
        pickle.dump(original, f)
    loaded = ReadNews.load()
    assert loaded.is_read("item-1")

    # Malicious pickle payload referencing a non-allowlisted global is refused safely without aborting startup
    class _Exploit:
        def __reduce__(self):
            return (eval, ("1 + 1",))

    with target_path.open("wb") as f:
        pickle.dump(_Exploit(), f)
    sanitized = ReadNews.load()
    assert not sanitized.is_read("item-1")

    # Symlinked pickle path is refused rather than followed and falls back to fresh state
    real_path = tmp_path / "real_news.pkl"
    with real_path.open("wb") as f:
        pickle.dump(original, f)
    target_path.unlink()
    try:
        target_path.symlink_to(real_path)
    except OSError:
        pytest.skip("symlinks cannot be created in this environment")
    via_link = ReadNews.load()
    assert not via_link.is_read("item-1")

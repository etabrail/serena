# SPDX-License-Identifier: MIT
"""LanguageId mapping for .tsx/.jsx across the adapters with a companion TypeScript server.

Regression guard for the same failure mode fixed for typescript-language-server in
#1436: opening JSX with ``typescript``/``javascript`` makes the parser treat JSX as
syntax errors and truncate symbol ranges at the first multi-line expression.

These unit tests call ``_get_language_id_for_file`` without starting a language
server, so a revert of the mapping fails CI even when LS integration tests are
deselected.
"""

from __future__ import annotations

import pytest

from solidlsp.language_servers.angular_language_server import AngularLanguageServer
from solidlsp.language_servers.astro_language_server import AstroLanguageServer
from solidlsp.language_servers.svelte_language_server import SvelteLanguageServer
from solidlsp.language_servers.typescript_companion import CompanionTypeScriptServer, TypeScriptPlugin
from solidlsp.language_servers.vue_language_server import VueLanguageServer
from solidlsp.ls import SolidLanguageServer


def _server(cls: type[SolidLanguageServer], language_id: str) -> SolidLanguageServer:
    """
    :return: an instance without a process, which has only the attributes that determine language identifiers
    """
    server = object.__new__(cls)
    server.language_id = language_id
    if isinstance(server, CompanionTypeScriptServer):
        server._plugin = TypeScriptPlugin("plugin", "/plugin", language_id)
    return server


@pytest.mark.parametrize(
    ("server_cls", "language_id", "component_file"),
    [
        pytest.param(AngularLanguageServer, "html", "app.component.html", id="angular"),
        pytest.param(AstroLanguageServer, "astro", "src/pages/index.astro", id="astro"),
        pytest.param(SvelteLanguageServer, "svelte", "src/lib/components/Header.svelte", id="svelte"),
        pytest.param(VueLanguageServer, "vue", "src/App.vue", id="vue"),
        pytest.param(CompanionTypeScriptServer, "vue", "src/App.vue", id="companion"),
    ],
)
def test_language_id_depends_on_file_type(server_cls: type[SolidLanguageServer], language_id: str, component_file: str) -> None:
    server = _server(server_cls, language_id)
    expected = {
        "component.tsx": "typescriptreact",
        "src/app/Widget.TSX": "typescriptreact",
        "component.jsx": "javascriptreact",
        "src/lib/Widget.JSX": "javascriptreact",
        "mod.ts": "typescript",
        "mod.js": "javascript",
        component_file: language_id,
    }
    assert {path: server._get_language_id_for_file(path) for path in expected} == expected


class _FakeFB:
    def __init__(self, language_id: str) -> None:
        self.language_id = language_id


class _FakeNotify:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict | None]] = []

    def send_notification(self, method: str, params: dict | None = None) -> None:
        self.sent.append((method, params))


class _FakeServer:
    def __init__(self) -> None:
        self.notify = _FakeNotify()


class _FakeSvelteLS:
    """Minimal stand-in for SvelteLanguageServer._wrap_notify_send_for_ts_js_mirror."""

    def __init__(self) -> None:
        self.server = _FakeServer()
        self.open_file_buffers: dict[str, _FakeFB] = {}


@pytest.mark.parametrize(
    ("uri", "language_id", "expect_mirror"),
    [
        pytest.param("file:///proj/a.tsx", "typescriptreact", True, id="tsx-typescriptreact"),
        pytest.param("file:///proj/b.jsx", "javascriptreact", True, id="jsx-javascriptreact"),
        pytest.param("file:///proj/c.ts", "typescript", True, id="ts-typescript"),
        pytest.param("file:///proj/d.js", "javascript", True, id="js-javascript"),
        pytest.param("file:///proj/e.mts", "typescript", True, id="mts-typescript"),
        pytest.param("file:///proj/f.mjs", "javascript", True, id="mjs-javascript"),
        pytest.param("file:///proj/g.svelte", "svelte", False, id="svelte-skipped"),
        pytest.param("file:///proj/App.vue", "vue", False, id="vue-skipped"),
    ],
)
def test_svelte_did_change_mirror_follows_ts_js_extensions(uri: str, language_id: str, expect_mirror: bool) -> None:
    """Svelte $/onDidChangeTsOrJsFile must include .tsx/.jsx after typescriptreact mapping.

    A languageId whitelist would drop those files, which are opened as typescriptreact/javascriptreact.
    """
    ls = _FakeSvelteLS()
    SvelteLanguageServer._wrap_notify_send_for_ts_js_mirror(ls)
    ls.open_file_buffers[uri] = _FakeFB(language_id)

    changes = [{"text": "x"}]
    ls.server.notify.send_notification(
        "textDocument/didChange",
        {"textDocument": {"uri": uri}, "contentChanges": changes},
    )

    assert ("textDocument/didChange", {"textDocument": {"uri": uri}, "contentChanges": changes}) in ls.server.notify.sent
    mirror = ("$/onDidChangeTsOrJsFile", {"uri": uri, "changes": changes})
    if expect_mirror:
        assert mirror in ls.server.notify.sent
    else:
        assert mirror not in ls.server.notify.sent


def test_svelte_did_change_mirror_skips_when_no_open_buffer() -> None:
    ls = _FakeSvelteLS()
    SvelteLanguageServer._wrap_notify_send_for_ts_js_mirror(ls)
    uri = "file:///proj/orphan.tsx"
    changes = [{"text": "x"}]
    ls.server.notify.send_notification(
        "textDocument/didChange",
        {"textDocument": {"uri": uri}, "contentChanges": changes},
    )
    assert ("$/onDidChangeTsOrJsFile", {"uri": uri, "changes": changes}) not in ls.server.notify.sent

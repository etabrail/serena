"""
Provides QML specific instantiation of the LanguageServer class using Qt's qmlls.
"""
# SPDX-License-Identifier: MIT

import logging

from overrides import override

from solidlsp.dependency_provider import LanguageServerDependencyProvider
from solidlsp.language_servers.system_command import LanguageServerDependencyProviderSystemCommand, SystemCommand
from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)


class QmlLanguageServer(SolidLanguageServer):
    """
    Provides QML specific instantiation of the LanguageServer class using qmlls.

    qmlls is the official QML language server shipped with Qt 6.
    It must be installed separately; see https://doc.qt.io/qt-6/qtqml-tooling-qmlls.html
    for installation instructions.

    Users can override the executable via the ``ls_path`` entry in ``ls_specific_settings.qml``.
    """

    QMLLS = SystemCommand(
        product_name="qmlls (QML language server)",
        names=("qmlls6", "qmlls"),
        installation_hint="Please install Qt 6 and make sure that `qmlls` (or `qmlls6`) is in your PATH. "
        "See: https://doc.qt.io/qt-6/qtqml-tooling-qmlls.html",
    )

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        super().__init__(config, repository_root_path, "qml", solidlsp_settings)

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return LanguageServerDependencyProviderSystemCommand(self._custom_settings, self._ls_resources_dir, self.QMLLS)

    def _create_base_initialize_params(self) -> dict:
        """
        Return the language-specific initialize params for the QML language server.

        ``processId``, ``rootPath``, ``rootUri`` and ``workspaceFolders`` are populated by the
        default ``InitializeParamsBuilder`` and must not be set here.
        """
        return {
            "capabilities": {
                "textDocument": {"definition": {"linkSupport": True}},
                "workspace": {"configuration": True},
            },
        }

"""
Shader language server using shader-language-server (antaalt/shader-sense).
Supports HLSL, GLSL, and WGSL shader file formats.
"""
# SPDX-License-Identifier: MIT

import logging
import os
from typing import Any

from overrides import override

from solidlsp.language_servers.release import LanguageServerDependencyProviderRelease, Release, ReleaseAsset
from solidlsp.ls import LanguageServerDependencyProvider, SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.ls_utils import PlatformId, PlatformUtils
from solidlsp.settings import SolidLSPSettings

from .common import RuntimeDependency, RuntimeDependencyCollection

log = logging.getLogger(__name__)


class HlslLanguageServer(SolidLanguageServer):
    """
    Shader language server using shader-language-server.
    Supports .hlsl, .hlsli, .fx, .fxh, .cginc, .compute, .shader, .glsl, .vert, .frag, .geom, .tesc, .tese, .comp, .wgsl files.

    You can pass the following entries in ``ls_specific_settings["hlsl"]``:
        - version: Override the pinned shader-language-server version downloaded
          or built by Serena (default: the bundled Serena version).
    """

    RELEASE = Release(
        program_name="shader-language-server",
        default_version="1.3.1",
        base_url="https://github.com/antaalt/shader-sense/releases/download/v{version}",
        assets={
            PlatformId.LINUX_x64: ReleaseAsset("shader-language-server-x86_64-unknown-linux-gnu.zip", "shader-language-server"),
            PlatformId.WIN_x64: ReleaseAsset("shader-language-server-x86_64-pc-windows-msvc.zip", "shader-language-server.exe"),
            PlatformId.WIN_arm64: ReleaseAsset("shader-language-server-aarch64-pc-windows-msvc.zip", "shader-language-server.exe"),
        },
        install_dir_name="shader-language-server-{version}",
        legacy_version="1.3.1",
        legacy_install_dir_name="shader-language-server",
        installation_hint="It can be installed with `cargo install shader_language_server --locked`.",
    )

    _REQUIRED_SERVER_CAPABILITIES = ("textDocumentSync",)
    _EXPECTED_SERVER_CAPABILITIES = ("documentSymbolProvider", "definitionProvider")
    # Unity-specific directories that contain no user-authored shaders
    _IGNORED_DIRNAMES = ("Library", "Temp", "Logs", "obj", "Packages")

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings) -> None:
        super().__init__(config, repository_root_path, None, "hlsl", solidlsp_settings)

    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return self.DependencyProvider(self._custom_settings, self._ls_resources_dir)

    class DependencyProvider(LanguageServerDependencyProviderRelease):
        def __init__(self, custom_settings: SolidLSPSettings.CustomLSSettings, ls_resources_dir: str) -> None:
            super().__init__(
                custom_settings,
                ls_resources_dir,
                HlslLanguageServer.RELEASE,
                version_setting_key="version",
                launch_args=("--stdio",),
                system_command="shader-language-server",
            )

        def _get_or_install_managed(self) -> str:
            if PlatformUtils.get_platform_id() not in (PlatformId.OSX_x64, PlatformId.OSX_arm64):
                return super()._get_or_install_managed()

            # there are no prebuilt binaries for macOS, so build from source
            version = self._get_version()
            build = RuntimeDependencyCollection(
                [
                    RuntimeDependency(
                        id="shader-language-server",
                        command=["cargo", "install", "shader_language_server", "--version", version, "--locked", "--root", "."],
                        binary_name="bin/shader-language-server",
                    )
                ]
            )
            install_dir = self._release.get_install_dir(self._ls_resources_dir, version)
            executable_path = build.binary_path(install_dir)
            if not os.path.exists(executable_path):
                log.info("Building shader-language-server %s in %s", version, install_dir)
                build.install(install_dir)
                if not os.path.exists(executable_path):
                    raise FileNotFoundError(f"shader-language-server not found at {executable_path} after the build")
            return executable_path

    def _create_base_initialize_params(self) -> dict:
        initialize_params = {
            "locale": "en",
            "capabilities": {
                "textDocument": {
                    "synchronization": {"didSave": True, "dynamicRegistration": True},
                    "completion": {
                        "dynamicRegistration": True,
                        "completionItem": {"snippetSupport": True},
                    },
                    "definition": {"dynamicRegistration": True},
                    "hover": {
                        "dynamicRegistration": True,
                        "contentFormat": ["markdown", "plaintext"],
                    },
                    "signatureHelp": {
                        "dynamicRegistration": True,
                        "signatureInformation": {
                            "parameterInformation": {"labelOffsetSupport": True},
                        },
                    },
                    "documentSymbol": {
                        "dynamicRegistration": True,
                        "hierarchicalDocumentSymbolSupport": True,
                        "symbolKind": {"valueSet": list(range(1, 27))},
                    },
                    "formatting": {"dynamicRegistration": True},
                    "publishDiagnostics": {"relatedInformation": True},
                },
                "workspace": {
                    "workspaceFolders": True,
                    "didChangeConfiguration": {"dynamicRegistration": True},
                    "configuration": True,
                },
            },
        }
        return initialize_params

    @override
    def _prepare_launch(self) -> None:
        def on_configuration_request(params: Any) -> list[dict]:
            """Respond to workspace/configuration requests.

            shader-language-server requests config with section 'shader-validator'.
            Return empty config to use defaults.
            """
            items = params.get("items", []) if isinstance(params, dict) else []
            return [{}] * len(items)

        self.server.on_request("workspace/configuration", on_configuration_request)

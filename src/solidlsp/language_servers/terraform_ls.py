# SPDX-License-Identifier: MIT

import logging
import os
import shutil

from solidlsp.dependency_provider import LanguageServerDependencyProvider
from solidlsp.language_servers.release import LanguageServerDependencyProviderRelease, Release, ReleaseAsset
from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.ls_utils import PlatformId
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)


class TerraformLS(SolidLanguageServer):
    """
    Provides Terraform specific instantiation of the LanguageServer class using terraform-ls.

    You can pass the following entries in ``ls_specific_settings["terraform"]``:
        - terraform_ls_version: Override the pinned terraform-ls version downloaded
          by Serena (default: the bundled Serena version).
    """

    RELEASE = Release(
        program_name="terraform-ls",
        default_version="0.36.5",
        base_url="https://releases.hashicorp.com/terraform-ls/{version}",
        assets={
            PlatformId.LINUX_x64: ReleaseAsset("terraform-ls_{version}_linux_amd64.zip", "terraform-ls"),
            PlatformId.LINUX_arm64: ReleaseAsset("terraform-ls_{version}_linux_arm64.zip", "terraform-ls"),
            PlatformId.OSX_x64: ReleaseAsset("terraform-ls_{version}_darwin_amd64.zip", "terraform-ls"),
            PlatformId.OSX_arm64: ReleaseAsset("terraform-ls_{version}_darwin_arm64.zip", "terraform-ls"),
            PlatformId.WIN_x64: ReleaseAsset("terraform-ls_{version}_windows_amd64.zip", "terraform-ls.exe"),
        },
        install_dir_name="terraform-ls-{version}",
        legacy_version="0.36.5",
        allowed_hosts=("releases.hashicorp.com",),
        installation_hint="See https://github.com/hashicorp/terraform-ls for more details.",
    )

    _REQUIRED_SERVER_CAPABILITIES = ("textDocumentSync", "completionProvider", "definitionProvider")
    _IGNORED_DIRNAMES = (".terraform", "terraform.tfstate.d")

    @staticmethod
    def _determine_log_level(line: str) -> int:
        """Classify terraform-ls stderr output to avoid false-positive errors."""
        line_lower = line.lower()

        # File discovery messages that are not actual errors
        if any(
            [
                "discover.go:" in line_lower,
                "walker.go:" in line_lower,
                "walking of {file://" in line_lower,
                "bus: -> discover" in line_lower,
            ]
        ):
            return logging.DEBUG

        # Known informational messages from terraform-ls that contain "error" but aren't errors
        # Note: pattern match is flexible to handle file paths between keywords
        if any(
            [
                "loading module metadata returned error:" in line_lower and "state not changed" in line_lower,
                "incoming notification for" in line_lower,
            ]
        ):
            return logging.DEBUG

        return SolidLanguageServer._determine_log_level(line)

    @staticmethod
    def _ensure_tf_command_available() -> None:
        log.debug("Starting terraform version detection...")

        # 1. Try to find terraform using shutil.which
        terraform_cmd = shutil.which("terraform")
        if terraform_cmd is not None:
            log.debug(f"Found terraform via shutil.which: {terraform_cmd}")
            return

        # TODO: is this needed?
        # 2. Fallback to TERRAFORM_CLI_PATH (set by hashicorp/setup-terraform action)
        if not terraform_cmd:
            terraform_cli_path = os.environ.get("TERRAFORM_CLI_PATH")
            if terraform_cli_path:
                log.debug(f"Trying TERRAFORM_CLI_PATH: {terraform_cli_path}")
                if os.name == "nt":
                    terraform_binary = os.path.join(terraform_cli_path, "terraform.exe")
                else:
                    terraform_binary = os.path.join(terraform_cli_path, "terraform")
                if os.path.exists(terraform_binary):
                    terraform_cmd = terraform_binary
                    log.debug(f"Found terraform via TERRAFORM_CLI_PATH: {terraform_cmd}")
                    return

        raise RuntimeError(
            "Terraform executable not found, please ensure Terraform is installed."
            "See https://developer.hashicorp.com/terraform/tutorials/aws-get-started/install-cli for instructions."
        )

    class DependencyProvider(LanguageServerDependencyProviderRelease):
        def __init__(self, custom_settings: SolidLSPSettings.CustomLSSettings, ls_resources_dir: str) -> None:
            super().__init__(
                custom_settings, ls_resources_dir, TerraformLS.RELEASE, version_setting_key="terraform_ls_version", launch_args=("serve",)
            )

        def _get_or_install_core_dependency(self) -> str:
            TerraformLS._ensure_tf_command_available()
            return super()._get_or_install_core_dependency()

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        """
        Creates a TerraformLS instance. This class is not meant to be instantiated directly. Use LanguageServer.create() instead.
        """
        super().__init__(
            config,
            repository_root_path,
            None,
            "terraform",
            solidlsp_settings,
        )
        self.request_id = 0

    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return self.DependencyProvider(self._custom_settings, self._ls_resources_dir)

    def _create_base_initialize_params(self) -> dict:
        """
        Returns the initialize params for the Terraform Language Server.
        """
        result = {
            "locale": "en",
            "capabilities": {
                "textDocument": {
                    "synchronization": {"didSave": True, "dynamicRegistration": True},
                    "completion": {"dynamicRegistration": True, "completionItem": {"snippetSupport": True}},
                    "definition": {"dynamicRegistration": True},
                    "documentSymbol": {
                        "dynamicRegistration": True,
                        "hierarchicalDocumentSymbolSupport": True,
                        "symbolKind": {"valueSet": list(range(1, 27))},
                    },
                },
                "workspace": {"workspaceFolders": True, "didChangeConfiguration": {"dynamicRegistration": True}},
            },
        }
        return result

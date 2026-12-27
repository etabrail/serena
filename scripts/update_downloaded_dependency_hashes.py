# SPDX-License-Identifier: GPL-3.0-or-later

from sensai.util import logging

from solidlsp.language_servers.bsl_language_server import BSLLanguageServer
from solidlsp.language_servers.eclipse_jdtls import EclipseJDTLS
from solidlsp.language_servers.kotlin_language_server import KotlinLanguageServer
from solidlsp.language_servers.nextflow_language_server import NextflowLanguageServer
from solidlsp.language_servers.release import Release
from solidlsp.language_servers.vbnet_language_server import VBNetLanguageServer
from solidlsp.ls_config import LanguageServerId

if __name__ == "__main__":
    logging.configure()

    # update the releases which are declared by the language server classes
    for ls_id in LanguageServerId:
        for release in Release.get_declared_releases(ls_id.get_ls_class()):
            release.update_dep_hashes()

    # update dependencies which are defined by the language servers' dependency providers
    BSLLanguageServer.DependencyProvider.update_dep_hashes()
    EclipseJDTLS.DependencyProvider.update_dep_hashes()
    NextflowLanguageServer.DependencyProvider.update_dep_hashes()
    KotlinLanguageServer.DependencyProvider.update_dep_hashes()
    VBNetLanguageServer.DependencyProvider.update_dep_hashes()

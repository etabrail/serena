# SPDX-License-Identifier: MIT
"""
Guarantees for TypeScript files in projects whose language server is combined with a TypeScript server.
"""

import shutil
from pathlib import Path

import pytest

from solidlsp.ls_config import LanguageServerId
from test.conftest import get_repo_path, start_ls_context

SHAPES = """\
export interface Shape {
  area(): number;
}

export class Square implements Shape {
  area(): number {
    return 4;
  }
}

export const total = (shape: Shape): number => shape.area();
"""


@pytest.mark.parametrize(
    "ls_id",
    [
        pytest.param(LanguageServerId.ANGULAR, marks=pytest.mark.angular),
        pytest.param(LanguageServerId.ASTRO, marks=pytest.mark.astro),
        pytest.param(LanguageServerId.SVELTE, marks=pytest.mark.svelte),
        pytest.param(LanguageServerId.VUE, marks=pytest.mark.vue),
    ],
)
def test_typescript_files_are_fully_supported(ls_id: LanguageServerId, tmp_path: Path) -> None:
    # create a project with a TypeScript file
    project_dir = tmp_path / "project"
    shutil.copytree(get_repo_path(ls_id), project_dir, ignore=shutil.ignore_patterns(".serena", "node_modules"))
    path = "src/shapes.ts"
    (project_dir / path).write_text(SHAPES, encoding="utf-8")

    with start_ls_context(ls_id, repo_path=str(project_dir)) as ls:
        # implementations of the interface
        implementations = ls.request_implementation(path, line=0, column=18)
        assert [(Path(i["relativePath"]).as_posix(), i["range"]["start"]["line"]) for i in implementations] == [(path, 4)]

        # information on the class
        hover = ls.request_hover(path, line=4, column=14)
        assert hover is not None and "class Square" in str(hover["contents"])

        # symbol bodies, which comprise the entire declaration such that they can be replaced
        with ls.open_file(path) as file_buffer:
            symbols = {s["name"]: s for s in ls.request_document_symbols(path, file_buffer).root_symbols}
            assert symbols["total"]["body"].get_text() == SHAPES.splitlines()[-1]

            # unsaved changes
            ls.set_file_buffer_contents(path, SHAPES.replace("class Square", "class Circle"))
            assert "Circle" in {s["name"] for s in ls.request_document_symbols(path, file_buffer).root_symbols}
            unsaved_hover = ls.request_hover_for_open_buffer(file_buffer, line=4, column=14)
            assert unsaved_hover is not None and "class Circle" in str(unsaved_hover["contents"])

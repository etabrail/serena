import shutil

import pytest

from solidlsp.language_servers.elixir_tools.elixir_tools import ElixirTools

pytestmark = pytest.mark.elixir


@pytest.mark.skipif(shutil.which("elixir") is None, reason="Elixir is not installed")
def test_installed_elixir_is_found_and_usable() -> None:
    assert "elixir" in ElixirTools.ELIXIR.get_path().lower()

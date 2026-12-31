"""
Tests that the processes of a language server do not outlive a killed Serena on Windows, where a terminated process
neither runs its own clean-up code nor takes the processes it started with it.
"""

import platform
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import psutil
import pytest

pytestmark = pytest.mark.skipif(platform.system() != "Windows", reason="Job objects are Windows-specific")

_SERVER_SRC = textwrap.dedent(
    """
    import os, subprocess, sys, time
    # the helper is independent of the server, as MATLAB is of the MATLAB language server
    helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"], creationflags=subprocess.CREATE_NO_WINDOW)
    with open("pids.tmp", "w") as f:
        f.write(f"{os.getpid()} {helper.pid}")
    os.replace("pids.tmp", "pids")
    time.sleep(300)
    """
)

_SERENA_SRC = textwrap.dedent(
    """
    import sys, time
    from solidlsp.ls_config import LanguageServerId
    from solidlsp.ls_process import StdioLanguageServer
    from solidlsp.lsp_protocol_handler.server import ProcessLaunchInfo

    language_server = StdioLanguageServer(
        process_launch_info=ProcessLaunchInfo(cmd=[sys.executable, "server.py"], cwd=sys.argv[1]),
        ls_id=LanguageServerId.PYTHON,
        determine_log_level=lambda _line: 0,
    )
    language_server.start()
    time.sleep(300)
    """
)


def test_language_server_and_its_helper_end_with_a_killed_serena(tmp_path: Path) -> None:
    (tmp_path / "server.py").write_text(_SERVER_SRC, encoding="utf-8")
    pids = tmp_path / "pids"
    processes: list[psutil.Process] = []

    serena = subprocess.Popen([sys.executable, "-c", _SERENA_SRC, str(tmp_path)])
    try:
        deadline = time.monotonic() + 20
        while not pids.exists():
            assert time.monotonic() < deadline, "The language server did not start"
            time.sleep(0.05)
        processes = [psutil.Process(int(pid)) for pid in pids.read_text().split()]

        serena.kill()

        _, remaining = psutil.wait_procs(processes, timeout=5)
        assert not remaining
    finally:
        serena.kill()
        for process in processes:
            if process.is_running():
                process.kill()

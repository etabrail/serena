"""Compare isolated Serena workspaces. Run with the project interpreter on Windows."""

# SPDX-License-Identifier: GPL-3.0-or-later

import argparse
import csv
import json
import logging
import subprocess
import sys
from contextlib import contextmanager, nullcontext
from dataclasses import asdict
from pathlib import Path
from statistics import median, quantiles
from tempfile import TemporaryDirectory
from time import perf_counter_ns, process_time_ns, sleep
from unittest.mock import patch

import psutil


class AgentContext:
    """Minimal tool context with a real project and language backend."""

    def __init__(self, project):
        self.project = project
        self.serena_config = project.serena_config
        self.backend = project.language_backend

    def get_active_project_or_raise(self):
        return self.project

    def get_language_backend(self):
        return self.backend


@contextmanager
def session(args, data, root):
    from scripts.compare_matlab_references import make_project
    from serena.config.serena_config import ProjectConfig, SerenaConfig
    from serena.ls_manager import LanguageServerManager
    from serena.project import Project
    from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
    from solidlsp.language_servers.pyright_server import PyrightServer
    from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
    from solidlsp.settings import SolidLSPSettings

    backend = args.workload
    python = backend in ("pyright", "sync", "roots", "traffic", "history")
    language = LanguageServerId.PYTHON if python else LanguageServerId.MATLAB
    extra = []
    if backend == "pyright":
        for path in (args.baseline / "src").rglob("*.py"):
            dest = root / path.relative_to(args.baseline / "src")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(path.read_bytes())
    elif python:
        root.mkdir()
        for i in range(args.files):
            folder = root if not args.partition else root / f"group{i // 64}"
            if folder != root and i % 64 == 0:
                folder.mkdir()
            (folder / f"file{i}.py").write_text("x = 0\n")
        if backend == "traffic":
            output = root / "output"
            output.mkdir()
            for i in range(3000):
                (output / f"sample{i}.csv").write_text("x,y")
            (output / "build.log").touch()
        if backend == "roots":
            import _winapi

            external = data / "external"
            nested = external / "folder"
            nested.mkdir(parents=True)
            extra = [str(external), str(nested)]
            for i in range(50):
                (nested / f"source{i}.py").write_text("x = 0\n")
            for i in range(args.links):
                _winapi.CreateJunction(str(nested), str(root / f"linked{i}"))
    else:
        make_project(root, args.files - 1, args.callers, args.sites, False, 0, False, True)
        if args.distinct:
            for i in range(args.rounds):
                target = args.callers + 1 + 2 * i
                name = f"caller{target + 1:04}"
                (root / f"{name}.m").write_bytes(f"function y = {name}(x)\n    y = caller{target:04}(x);\nend\n".encode())

    project = Project(
        project_root=str(root),
        project_config=ProjectConfig(
            project_name="benchmark",
            language_servers=[language],
            ls_file_system_sync_strategy="full" if args.variant == "original" else args.variant,
        ),
        serena_config=SerenaConfig(),
    )
    config = LanguageServerConfig(ls_id=language, is_project_trusted=True, additional_workspace_folders=extra)
    settings = SolidLSPSettings(solidlsp_dir=str(data / "ls"), project_data_path=str(data / "data"))
    if python:
        ls = PyrightServer(config, str(root), settings)
    elif backend == "live":
        settings = SolidLSPSettings(
            solidlsp_dir=str(data / "ls"),
            project_data_path=str(data / "data"),
            ls_specific_settings={language: {"server_script": str(args.server / "out/index.js"), "matlab_path": args.matlab}},
        )
        ls = MatlabLanguageServer(config, str(root), settings)
    else:
        from test.solidlsp.matlab.contract_stdio import PairedMatlabServer

        peer = PairedMatlabServer(
            harness="navigation",
            repo=args.server,
            package_json=args.server / "package.json",
            entrypoint=args.server / "tests/helpers/navigationStdioHarness.ts",
        )
        files = sorted(root.glob("*.m"))
        fixture = {
            "workspaceRootUri": root.as_uri(),
            "indexWorkspace": True,
            "recordStats": False,
            "files": [{"uri": p.as_uri(), "source": p.read_text(), "lifecycleState": "closed"} for p in files],
            "pathMap": {p.stem: p.as_uri() for p in files},
        }
        ls = peer.write_launcher(data, fixture).create_language_server(root, is_project_trusted=True)

    live = backend not in ("sync", "roots", "traffic", "history")
    startup = 0.0
    try:
        if live and args.variant == "original":
            started = perf_counter_ns()
            ls.start()
            startup = (perf_counter_ns() - started) / 1e6
        held = root / "file0.py"
        with held.open("rb") if args.hold else nullcontext():
            if args.hold:
                with held.open("ab") as writer:
                    writer.write(b"# first\n")
            # match the startup order in each version of LanguageServerManager.from_languages
            ready = perf_counter_ns()
            project.language_server_manager = LanguageServerManager({language: ls}, None, project)
            seed = (perf_counter_ns() - ready) / 1e6
            if live and args.variant != "original":
                started = perf_counter_ns()
                ls.start()
                startup = (perf_counter_ns() - started) / 1e6
            yield project, startup, seed
    finally:
        if project.language_server_manager is not None:
            project.language_server_manager.shutdown(timeout=12)
        else:
            ls.stop()


def worker(args):
    checkout = args.baseline if args.variant == "original" else Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(checkout / "src"), str(checkout)]
    from serena import ls_manager
    from serena.tools import FindReferencingSymbolsTool, GetSymbolsOverviewTool

    assert Path(ls_manager.__file__).resolve().is_relative_to(checkout)
    logging.basicConfig(level=logging.ERROR)
    samples = []
    answers = []
    process = psutil.Process()
    # MATLAB can hold the working directory through process exit. The driver owns final cleanup.
    with TemporaryDirectory(dir=args.worker.parent, ignore_cleanup_errors=True) as tmp:
        data = Path(tmp).resolve()
        root = data / "project"
        with session(args, data, root) as (project, startup, seed):
            manager = project.language_server_manager
            detector = manager._file_change_notifier._event_detector
            context = AgentContext(project)
            sync = project.ls_sync_file_system_changes
            stats = {}

            class TimedLock:
                def __init__(self, lock):
                    self.lock = lock

                def __enter__(self):
                    start = perf_counter_ns()
                    self.lock.acquire()
                    self.held = perf_counter_ns()
                    stats["lock_wait_ms"] = (self.held - start) / 1e6

                def __exit__(self, *args):
                    stats["lock_held_ms"] = (perf_counter_ns() - self.held) / 1e6
                    self.lock.release()

            notifier = manager._file_change_notifier
            notifier._poll_lock = TimedLock(notifier._poll_lock)

            def timed_sync():
                start = perf_counter_ns()
                count = sync()
                stats["sync_ms"] = (perf_counter_ns() - start) / 1e6
                stats["events"] = count
                return count

            if args.workload == "pyright":
                tool = GetSymbolsOverviewTool(context)
                pyfile = "serena/session.py"
                original = (root / pyfile).read_bytes()
            elif args.workload in ("live", "indexed"):
                tool = FindReferencingSymbolsTool(context)

            def measure(operation, iteration, expected, caller=None, symbol="callee"):
                stats.clear()
                cpu = process_time_ns()
                start = perf_counter_ns()
                if args.workload == "pyright":
                    result = tool.apply(pyfile)
                elif args.workload in ("live", "indexed"):
                    result = tool.apply(symbol, f"{symbol}.m", require_complete=True)
                else:
                    result = str(timed_sync())
                total = (perf_counter_ns() - start) / 1e6
                elapsed_cpu = (process_time_ns() - cpu) / 1e6
                assert stats["events"] == expected, (operation, iteration, stats)
                if args.workload == "pyright":
                    assert "SerenaSession" in result
                    if caller:
                        assert caller in result, (caller, result[:300])
                if operation == "distinct":
                    assert caller in result, (caller, result[:300])
                elif args.workload in ("live", "indexed"):
                    assert all(f"caller{j:04}.m" in result for j in range(1, args.callers + 1))
                    assert ("addedcaller.m" in result) == bool(caller), result[:500]
                if iteration >= 0:
                    work = asdict(detector.work) if hasattr(detector, "work") else {}
                    samples.append(
                        dict(
                            variant=args.variant,
                            session=args.session,
                            operation=operation,
                            iteration=iteration,
                            total_ms=total,
                            cpu_ms=elapsed_cpu,
                            startup_ms=startup,
                            seed_ms=seed,
                            rss=process.memory_info().rss,
                            handles=process.num_handles(),
                            **stats,
                            **work,
                        )
                    )
                    answers.append(result.replace(root.as_posix(), "<root>").replace(str(root), "<root>"))

            with patch.object(project, "ls_sync_file_system_changes", timed_sync):
                measure("first", 0, 0)
                for i in range(-3, args.rounds):
                    measure("quiet", i, 0)
                if args.distinct:
                    for i in range(args.rounds):
                        target = args.callers + 1 + 2 * i
                        name = f"caller{target:04}"
                        measure("distinct", i, 0, f"caller{target + 1:04}.m", name)
                if args.workload == "pyright":
                    for i in range(args.rounds):
                        name = f"ExternalClass{i}"
                        (root / pyfile).write_bytes(original + f"\n\nclass {name}:\n    pass\n".encode())
                        measure("edit", i, 1, name)
                if args.workload == "live":
                    caller = root / "addedcaller.m"
                    active = b"function y = addedcaller(x)\n    y = callee(x);\nend\n"
                    inactive = b"function y = addedcaller(x)\n    y = abs(x);\nend\n"
                    for i in range(args.rounds):
                        replacement = data / "temp.m"
                        replacement.write_bytes(active)
                        caller.write_bytes(active)
                        measure("create", i, 1, True)
                        caller.write_bytes(inactive)
                        measure("edit", i, 1)
                        replacement.replace(caller)
                        measure("replace", i, 1, True)
                        caller.unlink()
                        measure("delete", i, 1)
                if args.workload == "history":
                    from serena.ntfs import NtfsJournal

                    # Simulate loss of retained history without changing the host volume.
                    path = root / "file0.py"
                    read = NtfsJournal.read

                    def gap(cursor, tracked, *, after_edit):
                        result = read(cursor, tracked, after_edit=after_edit)
                        result.recovery = "injected gap"
                        return result

                    with path.open("ab") as writer:
                        writer.write(b"# edit\n")
                    measure("edit", 0, 1)
                    with patch.object(NtfsJournal, "read", gap):
                        with path.open("ab") as writer:
                            writer.write(b"# gap\n")
                        # a lost interval can hide same-size saves on every tracked source
                        measure("recovery", 0, args.files)
                    for i in range(2):
                        measure("recovered", i, 0)
                    with path.open("ab") as writer:
                        writer.write(b"# next\n")
                    measure("after_gap", 0, 1)
                if args.workload == "traffic":
                    for i in range(args.rounds):
                        sleep(2)
                        measure("pause_2s", i, 0)
                        with (root / "output/build.log").open("a") as log:
                            log.write("building\n")
                        measure("log_append", i, 0)
                        for count in (1000, 5000):
                            for j in range(count):
                                (data / f"other{j}").write_text(str(i))
                            (root / ("group0" if args.partition else "") / "file0.py").write_text("x = 10\n" + "#" * (count + i))
                            measure(f"edit_busy_{count}", i, 1)
                if args.workload in ("sync", "roots"):
                    folder = root / "group0" if args.partition else root
                    path = folder / "file0.py" if args.workload == "sync" else data / "external/folder/source0.py"
                    for i in range(args.rounds):
                        path.write_text("x = 10\n" + "#" * i)
                        measure("edit", i, 1)
                    if args.workload == "sync":
                        for i in range(3):
                            new = folder / "created.py"
                            new.write_text("value = 1")
                            measure("create", i, 1)
                            new.unlink()
                            measure("delete", i, 1)
                        for i in range(3):
                            for j in range(400):
                                (data / f"other{j}").write_text(str(i))
                            measure("busy", i, 0)
                        for i in range(3):
                            for j in range(min(32, args.files)):
                                (folder / f"file{j}.py").write_text("x = 10\n" + "#" * (100 + i))
                            measure("burst", i, min(32, args.files))
                    else:
                        folder = root / "moved"
                        folder.mkdir()
                        for j in range(20):
                            (folder / f"move{j}.py").write_text("pass")
                        measure("subtree", 0, 20)
                        folder.rename(root / "renamed")
                        measure("rename", 0, 40)
    args.worker.write_text(json.dumps([samples, answers]), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--workload", choices=["pyright", "sync", "roots", "traffic", "live", "indexed", "history"], required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--server", type=Path, default=Path("../MATLAB-language-server"))
    parser.add_argument("--matlab", default="")
    parser.add_argument("--files", type=int, default=257)
    parser.add_argument("--callers", type=int, default=4)
    parser.add_argument("--sites", type=int, default=1)
    parser.add_argument("--rounds", type=int, default=30)
    parser.add_argument("--sessions", type=int, default=3)
    parser.add_argument("--session", type=int, default=0)
    parser.add_argument("--variant", choices=["original", "full", "auto"])
    parser.add_argument("--worker", type=Path)
    parser.add_argument("--hold", action="store_true", help="Keep a reader open throughout a history trial")
    parser.add_argument("--links", type=int, default=1)
    parser.add_argument("--partition", action="store_true", help="Group the files into folders of 64 files")
    parser.add_argument("--distinct", action="store_true", help="Also query a fresh MATLAB target each round")
    args = parser.parse_args()
    if args.distinct and (args.workload not in ("live", "indexed") or args.files <= args.callers + 2 * args.rounds):
        parser.error("Distinct lookups require a MATLAB workspace with two spare files per round.")
    args.baseline = args.baseline.resolve()
    args.server = args.server.resolve()
    if args.worker:
        worker(args)
        return
    variants = ["auto"] if args.workload == "history" else ["original", "full", "auto"]
    with TemporaryDirectory() as tmp, args.output.open("w", newline="", encoding="utf-8") as out:
        writer = None
        result = Path(tmp) / "output.json"
        for n in range(args.session, args.session + args.sessions):
            expected = None
            for variant in variants[n % 3 :] + variants[: n % 3]:
                subprocess.run(
                    [sys.executable, "-B", *sys.argv, "--variant", variant, "--session", str(n + 1), "--worker", str(result)], check=True
                )
                rows, answers = json.loads(result.read_text(encoding="utf-8"))
                if expected is None:
                    expected = answers
                assert answers == expected, (variant, "different rendered results")
                if writer is None:
                    fields = [
                        *rows[0],
                        "entries",
                        "listings",
                        "listed_names",
                        "directories",
                        "links",
                        "uncertain",
                        "reserved",
                        "rechecks",
                        "records",
                        "journal_bytes",
                        "scans",
                        "recovery",
                    ]
                    writer = csv.DictWriter(out, fieldnames=list(dict.fromkeys(fields)))
                    writer.writeheader()
                writer.writerows(rows)
                out.flush()
                for phase in dict.fromkeys(s["operation"] for s in rows):
                    values = [s["total_ms"] for s in rows if s["operation"] == phase]
                    p95 = quantiles(values, n=100, method="inclusive")[94] if len(values) > 1 else values[0]
                    print(n + 1, variant, phase, len(values), round(median(values), 3), round(p95, 3), flush=True)


if __name__ == "__main__":
    main()

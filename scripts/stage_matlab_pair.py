"""Stage, select and launch matched Serena and MATLAB server releases on Windows."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from pathlib import Path


def revision(root: Path) -> str:
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()


def write_json(path: Path, data: dict) -> None:
    staging = path.with_suffix(".tmp")
    staging.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    staging.replace(path)


@dataclass(frozen=True)
class Profile:
    """All runtime paths belong to a single candidate, apart from Node and MATLAB."""

    name: str
    root: str
    serena: str
    server: str
    launcher: str
    server_script: str
    node: str
    matlab: str
    matlab_release: str
    protocol: int
    receipt: str

    @property
    def directory(self) -> Path:
        return Path(self.root)

    @classmethod
    def load(cls, path: Path) -> Profile:
        return cls(**json.loads(path.read_text(encoding="utf-8")))

    @classmethod
    def stage(cls, dest: Path, client_src: Path, server_src: Path, matlab: Path, python: str) -> Profile:
        """Build a candidate in its final directory. An existing prepared server may be supplied in place."""
        client = dest / "serena"
        server = dest / "MATLAB-language-server"
        node = shutil.which("node")
        npm = shutil.which("npm.cmd")
        if node is None or npm is None:
            raise RuntimeError("Install Node.js 26 or later and npm before staging.")
        if client.exists():
            raise FileExistsError(f"Use a new release directory. {client} already exists.")

        # materialise committed trees without sharing the development environments
        dest.mkdir(parents=True, exist_ok=True)
        for source, target in [(client_src, client), (server_src, server)]:
            if source == target:
                continue
            if subprocess.check_output(["git", "status", "--porcelain"], cwd=source):
                raise RuntimeError(f"Commit the selected changes before staging {source}.")
            subprocess.run(["git", "clone", "--no-hardlinks", str(source), str(target)], check=True)

        # create launchers at their permanent paths
        subprocess.run(["uv", "sync", "--locked", "--extra", "dev", "--python", python], cwd=client, check=True)
        if server_src != server:
            subprocess.run([npm, "run", "project-install-clean"], cwd=server, check=True)
        subprocess.run([npm, "run", "package"], cwd=server, check=True)
        subprocess.run([node, "build/checkBundle.cjs"], cwd=server, check=True)
        protocol = json.loads((server / "tests/fixtures/matlab-navigation.json").read_text(encoding="utf-8"))["protocolVersion"]
        profile = cls(
            dest.name,
            str(dest),
            revision(client),
            revision(server),
            str(client / ".venv/Scripts/serena.exe"),
            str(server / "out/index.js"),
            node,
            str(matlab),
            ET.parse(matlab / "VersionInfo.xml").findtext("release") or matlab.name,
            protocol,
            str(dest / "paired.json"),
        )
        profile.create_home(dest / "home")
        write_json(dest / "profile.json", asdict(profile))
        return profile

    def create_home(self, home: Path) -> None:
        """Create an isolated global configuration in JSON-compatible YAML."""
        home.mkdir(parents=True, exist_ok=True)
        write_json(
            home / "serena_config.yml",
            {
                "projects": [],
                "language_backend": "LSP",
                "base_modes": ["interactive", "editing"],
                "web_dashboard": False,
                "trusted_project_path_patterns": [],
                "ls_specific_settings": {
                    "matlab": {
                        "server_script": self.server_script,
                        "matlab_path": self.matlab,
                        "index_workspace": True,
                    }
                },
            },
        )

    def launch(self, options: list[str], home: Path | None = None) -> int:
        """Pass protocol I/O straight through to the selected executable."""
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        env["SERENA_HOME"] = str(home or self.directory / "home")
        env["PATH"] = str(Path(self.node).parent) + os.pathsep + env["PATH"]
        print(f"MATLAB profile {self.name} ({self.matlab_release}) from {self.directory}", file=sys.stderr, flush=True)
        return subprocess.call([self.launcher, "start-mcp-server", *options], env=env)

    def check_evidence(self) -> None:
        """Match both recorded checkouts to the paired and live verification results."""
        gate = json.loads(Path(self.receipt).read_text(encoding="utf-8"))
        live = json.loads((self.directory / "live.json").read_text(encoding="utf-8"))
        if gate["status"] != "passed" or gate["protocol_version"] != self.protocol:
            raise RuntimeError("Paired verification did not pass for this protocol.")
        if live["status"] != "passed" or live["profile"] != asdict(self) or live["suite"] != "release":
            raise RuntimeError("Run both interfaces and both rename trials for this profile.")
        for key, folder in (("serena", "serena"), ("server", "MATLAB-language-server")):
            root = self.directory / folder
            if (
                Path(gate[key]["path"]) != root
                or gate[key]["head_after"] != getattr(self, key)
                or revision(root) != getattr(self, key)
                or subprocess.check_output(["git", "status", "--porcelain"], cwd=root)
            ):
                raise RuntimeError(f"Candidate differs from verified {key} checkout.")


def select(store: Path, name: str) -> None:
    """Switch the shared selector only after both verification layers pass."""
    profile = Profile.load(store / "releases" / name / "profile.json")
    profile.check_evidence()
    selector = store / "active.json"
    previous = json.loads(selector.read_text(encoding="utf-8"))["active"] if selector.exists() else None
    if previous == name:
        return
    write_json(selector, {"active": name, "previous": previous})


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", type=Path, default=Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "SerenaMatlab")
    commands = parser.add_subparsers(dest="action", required=True)
    stage = commands.add_parser("stage")
    stage.add_argument("name")
    stage.add_argument("--serena", type=Path, default=Path(__file__).resolve().parents[1])
    stage.add_argument("--server", type=Path, required=True)
    stage.add_argument("--matlab", type=Path, required=True)
    stage.add_argument("--python", default="3.13")
    commands.add_parser("select").add_argument("name")
    commands.add_parser("rollback")
    launch = commands.add_parser("launch")
    launch.add_argument("--candidate", help="Use an unpromoted profile for the acceptance run.")
    launch.add_argument("--probe-home", type=Path, help=argparse.SUPPRESS)
    launch.add_argument("options", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    store = args.store.resolve()
    if args.action == "stage":
        profile = Profile.stage(
            store / "releases" / args.name, args.serena.resolve(), args.server.resolve(), args.matlab.resolve(), args.python
        )
        launcher = store / "launch.py"
        if not launcher.exists():
            shutil.copyfile(__file__, launcher)
        print(profile.directory / "profile.json")
    elif args.action == "select":
        select(store, args.name)
    elif args.action == "rollback":
        previous = json.loads((store / "active.json").read_text(encoding="utf-8"))["previous"]
        if not previous:
            raise RuntimeError("No previously verified release is available.")
        select(store, previous)
    else:
        name = args.candidate or json.loads((store / "active.json").read_text(encoding="utf-8"))["active"]
        profile = Profile.load(store / "releases" / name / "profile.json")
        return profile.launch(args.options[1:] if args.options[:1] == ["--"] else args.options, args.probe_home)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

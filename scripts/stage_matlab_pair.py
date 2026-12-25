"""Stage, select, inspect, prune and launch matched Serena and MATLAB server releases."""

# SPDX-License-Identifier: MIT

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Collection
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def default_store_dir() -> Path:
    """Return the platform-appropriate default release store directory."""
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        return (Path(local_app_data) if local_app_data else Path.home()) / "SerenaMatlab"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "SerenaMatlab"
    xdg_data_home = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg_data_home) if xdg_data_home else (Path.home() / ".local" / "share")
    return base / "SerenaMatlab"


def find_npm() -> str | None:
    """Locate the npm executable across Windows, macOS, and Linux."""
    if sys.platform == "win32":
        return shutil.which("npm.cmd") or shutil.which("npm")
    return shutil.which("npm")


def venv_executable(venv_dir: Path, name: str) -> Path:
    """Return the platform-appropriate path to an executable inside a Python virtual environment."""
    if sys.platform == "win32":
        return venv_dir / "Scripts" / f"{name}.exe"
    return venv_dir / "bin" / name


def matlab_batch_command(matlab: str | Path, batch_code: str) -> list[str]:
    """Return a cross-platform MATLAB ``-batch`` command (adding ``-wait`` only on Windows)."""
    if sys.platform == "win32":
        return [str(Path(matlab) / "bin" / "matlab.exe"), "-wait", "-batch", batch_code]
    return [str(Path(matlab) / "bin" / "matlab"), "-batch", batch_code]


def detect_matlab_release(matlab: Path) -> str:
    """Read the MATLAB release tag from VersionInfo.xml, falling back to the directory name."""
    version_xml = matlab / "VersionInfo.xml"
    if version_xml.is_file():
        try:
            release = ET.parse(version_xml).findtext("release")
            if release and release.strip():
                return release.strip()
        except (OSError, ET.ParseError):
            pass
    return matlab.name


def revision(root: Path) -> str:
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _replace_with_retry(src: Path, dst: Path, *, attempts: int = 10, delay_s: float = 0.05) -> None:
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(delay_s)


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    staging = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, indent=2) + "\n")
        _replace_with_retry(staging, path)
    except BaseException:
        try:
            staging.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _validate_release_name(name: str) -> str:
    if not name or name in {".", ".."} or "/" in name or "\\" in name or Path(name).name != name:
        raise ValueError(f"Invalid release name: {name!r}")
    return name


def _is_reparse_link(path: Path) -> bool:
    if path.is_symlink():
        return True
    if sys.platform != "win32":
        return False
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is not None:
        return bool(isjunction(path))
    try:
        st = os.lstat(path)
    except OSError:
        return False
    mount_tag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
    return bool(getattr(st, "st_reparse_tag", 0) == mount_tag)


def _extended_windows_path(path: Path, *, resolve: bool = False) -> str:
    text = str(path.resolve()) if resolve else os.path.abspath(str(path))
    if os.name != "nt" or text.startswith("\\\\?\\"):
        return text
    if text.startswith("\\\\"):
        return "\\\\?\\UNC\\" + text[2:]
    return "\\\\?\\" + text


def _dir_size(root: Path) -> int:
    total = 0
    if _is_reparse_link(root):
        return 0
    stack: list[str] = [_extended_windows_path(root, resolve=False)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if not _is_reparse_link(Path(entry.path)):
                            stack.append(entry.path)
                    else:
                        total += entry.stat(follow_symlinks=False).st_size
        except OSError:
            continue
    return total


def _remove_tree(path: Path) -> None:
    if _is_reparse_link(path):
        raise OSError(f"Refusing to remove symbolic link or junction: {path}")

    def _retry_readonly(func: Callable[[str], object], target: str, exc: object) -> None:
        if isinstance(exc, PermissionError) and not _is_reparse_link(Path(target)):
            mode = stat.S_IRWXU if os.path.isdir(target) else stat.S_IWRITE
            os.chmod(target, mode)
            func(target)
            return
        if isinstance(exc, BaseException):
            raise exc
        raise PermissionError(target)

    target_root = _extended_windows_path(path, resolve=False)
    if sys.version_info >= (3, 12):
        shutil.rmtree(target_root, onexc=_retry_readonly)
    else:

        def _retry_readonly_legacy(
            func: Callable[[str], object],
            target: str,
            exc_info: tuple[type[BaseException], BaseException, object],
        ) -> None:
            _retry_readonly(func, target, exc_info[1])

        shutil.rmtree(target_root, onerror=_retry_readonly_legacy)


def _format_bytes(size_bytes: int) -> str:
    if size_bytes >= 1024**3:
        return f"{size_bytes / (1024**3):.2f} GB"
    return f"{size_bytes / (1024**2):.1f} MB"


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


@dataclass(frozen=True)
class SelectorState:
    """Active and previous release pointers persisted in ``active.json``."""

    active: str | None
    previous: str | None

    @property
    def protected_names(self) -> frozenset[str]:
        return frozenset(name for name in (self.active, self.previous) if name)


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
        npm = find_npm()
        if node is None or npm is None:
            raise RuntimeError("Install Node.js 26 or later and npm before staging.")
        if client.exists():
            raise FileExistsError(f"Use a new release directory. {client} already exists.")

        # materialise committed trees without sharing the development environments
        dest.mkdir(parents=True, exist_ok=True)
        for source, target in [(client_src, client), (server_src, server)]:
            if subprocess.check_output(["git", "status", "--porcelain"], cwd=source):
                raise RuntimeError(f"Commit the selected changes before staging {source}.")
            if source == target:
                continue
            source_rev = revision(source)
            subprocess.run(["git", "clone", "--no-hardlinks", "--no-checkout", str(source), str(target)], check=True)
            subprocess.run(["git", "checkout", "--detach", source_rev], cwd=target, check=True)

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
            str(venv_executable(client / ".venv", "serena")),
            str(server / "out/index.js"),
            node,
            str(matlab),
            detect_matlab_release(matlab),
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
        existing_path = env.get("PATH", "")
        node_dir = str(Path(self.node).parent)
        env["PATH"] = f"{node_dir}{os.pathsep}{existing_path}" if existing_path else node_dir
        print(f"MATLAB profile {self.name} ({self.matlab_release}) from {self.directory}", file=sys.stderr, flush=True)
        return subprocess.call([self.launcher, "start-mcp-server", *options], env=env)

    @staticmethod
    def _has_passing_live_runs(live: dict[str, Any]) -> bool:
        runs = live.get("runs")
        if not isinstance(runs, list):
            return False
        passed_interfaces = {run.get("interface") for run in runs if isinstance(run, dict) and run.get("status") == "passed"}
        return {"tools", "REPL"}.issubset(passed_interfaces)

    def _verify_bundle_evidence(self, gate: dict[str, Any]) -> bool:
        bundle = gate.get("bundle")
        if not isinstance(bundle, dict) or bundle.get("unchanged") is not True:
            return False
        bundle_path_raw = bundle.get("path")
        expected_sha = bundle.get("sha256_after")
        if not isinstance(bundle_path_raw, str) or not isinstance(expected_sha, str) or len(expected_sha) != 64:
            return False
        server_script = Path(self.server_script)
        if not server_script.is_file() or Path(bundle_path_raw).resolve() != server_script.resolve():
            return False
        return _sha256_file(server_script) == expected_sha

    def check_evidence(self) -> None:
        """Match both recorded checkouts, built server bundle, and live runs to verified evidence."""
        receipt_path = Path(self.receipt)
        if receipt_path.resolve().parent != self.directory.resolve():
            raise RuntimeError("Paired verification receipt must reside inside the candidate release directory.")
        gate = json.loads(receipt_path.read_text(encoding="utf-8"))
        live = json.loads((self.directory / "live.json").read_text(encoding="utf-8"))
        if not isinstance(gate, dict) or not isinstance(live, dict):
            raise RuntimeError("Verification receipt JSON files must contain JSON objects.")
        if gate.get("status") != "passed" or gate.get("protocol_version") != self.protocol:
            raise RuntimeError("Paired verification did not pass for this protocol.")
        if (
            live.get("status") != "passed"
            or live.get("profile") != asdict(self)
            or live.get("suite") != "release"
            or not self._has_passing_live_runs(live)
        ):
            raise RuntimeError("Run both interfaces and both rename trials for this profile.")
        if not self._verify_bundle_evidence(gate):
            raise RuntimeError("Built server bundle does not match the verified paired receipt SHA-256.")
        for key, folder in (("serena", "serena"), ("server", "MATLAB-language-server")):
            root = (self.directory / folder).resolve()
            repo_gate = gate.get(key)
            if (
                not isinstance(repo_gate, dict)
                or not isinstance(repo_gate.get("path"), str)
                or Path(repo_gate["path"]).resolve() != root
                or repo_gate.get("clean_before") is not True
                or repo_gate.get("clean_after") is not True
                or repo_gate.get("head_before") != getattr(self, key)
                or repo_gate.get("head_after") != getattr(self, key)
                or revision(root) != getattr(self, key)
                or subprocess.check_output(["git", "status", "--porcelain"], cwd=root)
            ):
                raise RuntimeError(f"Candidate differs from verified {key} checkout.")


@dataclass(frozen=True)
class ReleaseRecord:
    """Summary of a staged release directory inside a release store."""

    name: str
    path: Path
    role: str | None
    verification: str
    staged_at: float
    profile: Profile | None
    size_bytes: int | None = None

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "name": self.name,
            "path": str(self.path),
            "role": self.role,
            "verification": self.verification,
            "staged_at_utc": datetime.fromtimestamp(self.staged_at, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "protocol": self.profile.protocol if self.profile else None,
            "matlab_release": self.profile.matlab_release if self.profile else None,
            "serena": self.profile.serena if self.profile else None,
            "server": self.profile.server if self.profile else None,
        }
        if self.size_bytes is not None:
            data["size_bytes"] = self.size_bytes
        return data


@dataclass(frozen=True)
class PruneFailure:
    """Failure recorded when removing a single release directory."""

    name: str
    error: str


@dataclass(frozen=True)
class PruneResult:
    """Outcome of planning or executing a release-store prune."""

    kept: tuple[ReleaseRecord, ...]
    removable: tuple[ReleaseRecord, ...]
    removed: tuple[ReleaseRecord, ...]
    failures: tuple[PruneFailure, ...]
    dry_run: bool
    reclaimed_bytes: int | None = None

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "dry_run": self.dry_run,
            "kept": [r.to_dict() for r in self.kept],
            "removable": [r.to_dict() for r in self.removable],
            "removed": [r.to_dict() for r in self.removed],
            "failures": [asdict(f) for f in self.failures],
        }
        if self.reclaimed_bytes is not None:
            data["reclaimed_bytes"] = self.reclaimed_bytes
        return data


class ReleaseStore:
    """Staged MATLAB-pair release store with selector protection and pruning."""

    def __init__(self, root: Path) -> None:
        self._root = root.resolve()

    @property
    def root(self) -> Path:
        return self._root

    @property
    def releases_dir(self) -> Path:
        return self._root / "releases"

    @property
    def selector_path(self) -> Path:
        return self._root / "active.json"

    @property
    def launcher_path(self) -> Path:
        return self._root / "launch.py"

    def read_selector(self) -> SelectorState:
        """Read ``active.json``, failing closed if it exists and is malformed."""
        if not self.selector_path.exists():
            return SelectorState(active=None, previous=None)
        try:
            raw = json.loads(self.selector_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Cannot read selector {self.selector_path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise RuntimeError(f"Selector {self.selector_path} must contain a JSON object.")

        # validate active and previous names so corrupt pointers never weaken protection
        parsed: dict[str, str | None] = {}
        for field in ("active", "previous"):
            value = raw.get(field)
            if value is None:
                parsed[field] = None
            elif isinstance(value, str):
                try:
                    parsed[field] = _validate_release_name(value)
                except ValueError as exc:
                    raise RuntimeError(f"Invalid {field!r} release name in {self.selector_path}: {value!r}") from exc
            else:
                raise RuntimeError(f"Invalid {field!r} value in {self.selector_path}: expected string or null.")
        return SelectorState(active=parsed["active"], previous=parsed["previous"])

    def sync_launcher(self, source: Path) -> bool:
        """Atomically copy ``source`` to ``launch.py`` unless already running from it."""
        resolved_source = source.resolve()
        resolved_target = self.launcher_path.resolve()
        if resolved_source == resolved_target and self.launcher_path.exists():
            return False
        self._root.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=self._root, prefix=".launch.py.", suffix=".tmp")
        os.close(fd)
        staging = Path(tmp_name)
        try:
            shutil.copyfile(resolved_source, staging)
            _replace_with_retry(staging, self.launcher_path)
        except BaseException:
            try:
                staging.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return True

    def select(self, name: str) -> None:
        """Switch the shared selector only after both verification layers pass."""
        release_name = _validate_release_name(name)
        raw_release_dir = self.releases_dir / release_name
        resolved_releases_dir = self.releases_dir.resolve()
        release_dir = raw_release_dir.resolve()
        if (
            _is_reparse_link(raw_release_dir)
            or not raw_release_dir.is_dir()
            or release_dir.parent != resolved_releases_dir
            or release_dir.name != release_name
        ):
            raise RuntimeError(f"Refusing to select symlink, junction, or out-of-store release directory: {raw_release_dir}")
        profile = Profile.load(release_dir / "profile.json")
        if profile.name != release_name or profile.directory.resolve() != release_dir:
            raise RuntimeError(f"Profile metadata in {release_dir} does not match release {release_name!r}.")
        profile.check_evidence()
        selector = self.read_selector()
        if selector.active == release_name:
            return
        write_json(self.selector_path, {"active": release_name, "previous": selector.active})

    def list_releases(self, *, include_sizes: bool = False) -> list[ReleaseRecord]:
        """Inspect staged release directories ordered newest first."""
        selector = self.read_selector()
        if not self.releases_dir.is_dir():
            return []

        resolved_releases_dir = self.releases_dir.resolve()
        records: list[ReleaseRecord] = []
        for entry in self.releases_dir.iterdir():
            if _is_reparse_link(entry) or not entry.is_dir():
                continue
            resolved_entry = entry.resolve()
            if resolved_entry.parent != resolved_releases_dir or resolved_entry.name != entry.name:
                continue
            records.append(self._inspect_release(entry, selector, include_sizes=include_sizes))

        records.sort(key=lambda r: (r.staged_at, r.name), reverse=True)
        return records

    def plan_prune(
        self,
        *,
        keep: int = 2,
        keep_releases: Collection[str] = (),
        include_sizes: bool = False,
    ) -> PruneResult:
        """Compute which releases stay protected and which can be pruned."""
        if keep < 0:
            raise ValueError("--keep must be non-negative.")

        selector = self.read_selector()
        records = self.list_releases(include_sizes=include_sizes)
        known_names = {r.name for r in records}

        # validate explicit pins before selecting removable candidates
        pinned: set[str] = set()
        for raw_name in keep_releases:
            release_name = _validate_release_name(raw_name)
            if release_name not in known_names:
                raise ValueError(f"Release to keep does not exist: {release_name}")
            pinned.add(release_name)

        protected = selector.protected_names | pinned
        newest_kept = {r.name for r in records[:keep]}
        keep_names = protected | newest_kept

        kept = tuple(r for r in records if r.name in keep_names)
        removable = tuple(r for r in records if r.name not in keep_names)
        reclaimed = sum(r.size_bytes or 0 for r in removable) if include_sizes else None
        return PruneResult(
            kept=kept,
            removable=removable,
            removed=(),
            failures=(),
            dry_run=True,
            reclaimed_bytes=reclaimed,
        )

    def prune(
        self,
        *,
        keep: int = 2,
        keep_releases: Collection[str] = (),
        dry_run: bool = False,
        include_sizes: bool = False,
    ) -> PruneResult:
        """Delete non-protected superseded releases while preserving active and previous pointers."""
        plan = self.plan_prune(keep=keep, keep_releases=keep_releases, include_sizes=include_sizes)
        if dry_run:
            return plan

        selector = self.read_selector()
        resolved_releases_dir = self.releases_dir.resolve()
        removed: list[ReleaseRecord] = []
        failures: list[PruneFailure] = []

        # re-verify safety invariants on every target immediately before deletion
        for record in plan.removable:
            if record.name in selector.protected_names:
                failures.append(PruneFailure(record.name, "Refusing to delete protected active/previous release."))
                continue
            resolved_target = record.path.resolve()
            if _is_reparse_link(record.path) or resolved_target.parent != resolved_releases_dir or resolved_target.name != record.name:
                failures.append(PruneFailure(record.name, "Refusing to delete symlink, junction, or out-of-store path."))
                continue
            try:
                _remove_tree(record.path)
            except OSError as exc:
                failures.append(PruneFailure(record.name, str(exc)))
            else:
                removed.append(record)

        reclaimed = sum(r.size_bytes or 0 for r in removed) if include_sizes else None
        return PruneResult(
            kept=plan.kept,
            removable=plan.removable,
            removed=tuple(removed),
            failures=tuple(failures),
            dry_run=False,
            reclaimed_bytes=reclaimed,
        )

    @staticmethod
    def _inspect_release(entry: Path, selector: SelectorState, *, include_sizes: bool) -> ReleaseRecord:
        profile_path = entry / "profile.json"
        profile: Profile | None = None
        if profile_path.is_file():
            try:
                profile = Profile.load(profile_path)
            except (OSError, json.JSONDecodeError, TypeError, ValueError):
                profile = None

        staged_at = profile_path.stat().st_mtime if profile_path.is_file() else entry.stat().st_mtime
        verification = ReleaseStore._classify_verification(entry, profile)
        role: str | None = None
        if entry.name == selector.active:
            role = "active"
        elif entry.name == selector.previous:
            role = "previous"
        size_bytes = _dir_size(entry) if include_sizes else None
        return ReleaseRecord(
            name=entry.name,
            path=entry,
            role=role,
            verification=verification,
            staged_at=staged_at,
            profile=profile,
            size_bytes=size_bytes,
        )

    @staticmethod
    def _classify_verification(entry: Path, profile: Profile | None) -> str:
        if profile is None or profile.name != entry.name or profile.directory.resolve() != entry.resolve():
            return "incomplete"
        receipt_path = Path(profile.receipt)
        gate: dict[str, Any] | None = None
        if receipt_path.is_file() and receipt_path.resolve().parent == entry.resolve():
            gate = _read_json_dict(receipt_path)
        serena_gate = gate.get("serena") if gate is not None else None
        server_gate = gate.get("server") if gate is not None else None
        paired_ok = (
            gate is not None
            and gate.get("status") == "passed"
            and gate.get("protocol_version") == profile.protocol
            and profile._verify_bundle_evidence(gate)
            and isinstance(serena_gate, dict)
            and isinstance(serena_gate.get("path"), str)
            and Path(serena_gate["path"]).resolve() == (entry / "serena").resolve()
            and serena_gate.get("clean_before") is True
            and serena_gate.get("clean_after") is True
            and serena_gate.get("head_before") == profile.serena
            and serena_gate.get("head_after") == profile.serena
            and isinstance(server_gate, dict)
            and isinstance(server_gate.get("path"), str)
            and Path(server_gate["path"]).resolve() == (entry / "MATLAB-language-server").resolve()
            and server_gate.get("clean_before") is True
            and server_gate.get("clean_after") is True
            and server_gate.get("head_before") == profile.server
            and server_gate.get("head_after") == profile.server
        )
        live = _read_json_dict(entry / "live.json")
        live_ok = (
            live is not None
            and live.get("status") == "passed"
            and live.get("suite") == "release"
            and live.get("profile") == asdict(profile)
            and Profile._has_passing_live_runs(live)
        )
        if paired_ok and live_ok:
            return "verified"
        if paired_ok:
            return "paired-only"
        return "staged"


def select(store: Path, name: str) -> None:
    """Switch the shared selector only after both verification layers pass."""
    ReleaseStore(store).select(name)


def _render_release_table(records: list[ReleaseRecord], *, include_sizes: bool) -> str:
    if not records:
        return "No staged releases found."
    headers = ["NAME", "ROLE", "STATUS", "PROTOCOL", "MATLAB", "STAGED (UTC)"]
    if include_sizes:
        headers.append("SIZE")
    rows: list[list[str]] = []
    for record in records:
        row = [
            record.name,
            record.role or "-",
            record.verification,
            f"v{record.profile.protocol}" if record.profile else "-",
            record.profile.matlab_release if record.profile else "-",
            datetime.fromtimestamp(record.staged_at, tz=UTC).strftime("%Y-%m-%d %H:%MZ"),
        ]
        if include_sizes:
            row.append(_format_bytes(record.size_bytes or 0))
        rows.append(row)

    widths = [max(len(headers[i]), *(len(row[i]) for row in rows)) for i in range(len(headers))]
    lines = ["  ".join(headers[i].ljust(widths[i]) for i in range(len(headers))).rstrip()]
    for row in rows:
        lines.append("  ".join(row[i].ljust(widths[i]) for i in range(len(headers))).rstrip())
    if include_sizes:
        total = sum(r.size_bytes or 0 for r in records)
        lines.append(f"Total: {len(records)} releases, {_format_bytes(total)}")
    return "\n".join(lines)


def _render_prune_summary(result: PruneResult) -> str:
    verb = "Would remove" if result.dry_run else "Removed"
    targets = result.removable if result.dry_run else result.removed
    lines = [f"Kept ({len(result.kept)}): {', '.join(r.name for r in result.kept) or '(none)'}"]
    if targets:
        details = ", ".join(f"{r.name} ({_format_bytes(r.size_bytes)})" if r.size_bytes is not None else r.name for r in targets)
        lines.append(f"{verb} ({len(targets)}): {details}")
    else:
        lines.append(f"{verb} (0): (none)")
    if result.reclaimed_bytes is not None:
        label = "Reclaimable" if result.dry_run else "Reclaimed"
        lines.append(f"{label}: {_format_bytes(result.reclaimed_bytes)}")
    for failure in result.failures:
        lines.append(f"FAILED {failure.name}: {failure.error}")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", type=Path, default=default_store_dir())
    commands = parser.add_subparsers(dest="action", required=True)
    stage = commands.add_parser("stage")
    stage.add_argument("name")
    stage.add_argument("--serena", type=Path, default=Path(__file__).resolve().parents[1])
    stage.add_argument("--server", type=Path, required=True)
    stage.add_argument("--matlab", type=Path, required=True)
    stage.add_argument("--python", default="3.13")
    commands.add_parser("select").add_argument("name")
    commands.add_parser("rollback")
    list_cmd = commands.add_parser("list", help="List staged releases and their selector roles.")
    list_cmd.add_argument("--sizes", action="store_true", help="Compute disk usage for each release.")
    list_cmd.add_argument("--json", action="store_true", help="Output structured JSON.")
    prune_cmd = commands.add_parser("prune", help="Delete superseded releases while protecting active and previous.")
    prune_cmd.add_argument(
        "--keep",
        type=int,
        default=2,
        help="Number of newest releases to keep in addition to active and previous (default: 2).",
    )
    prune_cmd.add_argument(
        "--keep-release",
        action="append",
        default=[],
        help="Pin a specific release name to keep (may be repeated).",
    )
    prune_cmd.add_argument("--dry-run", action="store_true", help="Report what would be removed without deleting anything.")
    prune_cmd.add_argument("--sizes", action="store_true", help="Compute reclaimable/reclaimed disk usage.")
    prune_cmd.add_argument("--json", action="store_true", help="Output structured JSON.")
    launch = commands.add_parser("launch")
    launch.add_argument("--candidate", help="Use an unpromoted profile for the acceptance run.")
    launch.add_argument("--probe-home", type=Path, help=argparse.SUPPRESS)
    launch.add_argument("options", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    release_store = ReleaseStore(args.store)
    if args.action == "stage":
        release_name = _validate_release_name(args.name)
        profile = Profile.stage(
            release_store.releases_dir / release_name,
            args.serena.resolve(),
            args.server.resolve(),
            args.matlab.resolve(),
            args.python,
        )
        release_store.sync_launcher(Path(__file__))
        print(profile.directory / "profile.json")
    elif args.action == "select":
        release_store.select(args.name)
    elif args.action == "rollback":
        previous = release_store.read_selector().previous
        if not previous:
            raise RuntimeError("No previously verified release is available.")
        release_store.select(previous)
    elif args.action == "list":
        selector = release_store.read_selector()
        records = release_store.list_releases(include_sizes=args.sizes)
        if args.json:
            print(
                json.dumps(
                    {
                        "store": str(release_store.root),
                        "active": selector.active,
                        "previous": selector.previous,
                        "releases": [r.to_dict() for r in records],
                    },
                    indent=2,
                )
            )
        else:
            print(_render_release_table(records, include_sizes=args.sizes))
    elif args.action == "prune":
        result = release_store.prune(
            keep=args.keep,
            keep_releases=args.keep_release,
            dry_run=args.dry_run,
            include_sizes=args.sizes,
        )
        if args.json:
            print(json.dumps(result.to_dict(), indent=2))
        else:
            print(_render_prune_summary(result))
        return 1 if result.failures else 0
    else:
        name = args.candidate or release_store.read_selector().active
        if not name:
            raise RuntimeError("No active release is selected.")
        release_name = _validate_release_name(name)
        profile = Profile.load(release_store.releases_dir / release_name / "profile.json")
        return profile.launch(args.options[1:] if args.options[:1] == ["--"] else args.options, args.probe_home)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

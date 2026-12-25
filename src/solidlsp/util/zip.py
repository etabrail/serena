# SPDX-License-Identifier: MIT

import fnmatch
import logging
import os
import shutil
import stat
import sys
import zipfile
from pathlib import Path, PurePath
from typing import Optional

log = logging.getLogger(__name__)


class SafeZipExtractor:
    """
    A utility class for extracting ZIP archives safely.

    Features:
    - Handles long file paths on Windows
    - Skips files that fail to extract, continuing with the rest
    - Creates necessary directories automatically
    - Optional include/exclude pattern filters
    """

    def __init__(
        self,
        archive_path: Path,
        extract_dir: Path,
        verbose: bool = True,
        include_patterns: Optional[list[str]] = None,
        exclude_patterns: Optional[list[str]] = None,
    ) -> None:
        """
        Initialize the SafeZipExtractor.

        :param archive_path: Path to the ZIP archive file
        :param extract_dir: Directory where files will be extracted
        :param verbose: Whether to log status messages
        :param include_patterns: List of glob patterns for files to extract (None = all files)
        :param exclude_patterns: List of glob patterns for files to skip
        """
        self.archive_path = Path(archive_path)
        self.extract_dir = Path(extract_dir)
        self.verbose = verbose
        self.include_patterns = include_patterns or []
        self.exclude_patterns = exclude_patterns or []

    def extract_all(self) -> None:
        """
        Extract all files from the archive, skipping any that fail.
        """
        if not self.archive_path.exists():
            raise FileNotFoundError(f"Archive not found: {self.archive_path}")

        if self.verbose:
            log.info(f"Extracting from: {self.archive_path} to {self.extract_dir}")

        with zipfile.ZipFile(self.archive_path, "r") as zip_ref:
            for member in zip_ref.infolist():
                if self._should_extract(member.filename):
                    self._extract_member(zip_ref, member)
                elif self.verbose:
                    log.info(f"Skipped: {member.filename}")

    def _should_extract(self, filename: str) -> bool:
        """
        Determine whether a file should be extracted based on include/exclude patterns.

        :param filename: The file name from the archive
        :return: True if the file should be extracted
        """
        # If include_patterns is set, only extract if it matches at least one pattern
        if self.include_patterns:
            if not any(fnmatch.fnmatch(filename, pattern) for pattern in self.include_patterns):
                return False

        # If exclude_patterns is set, skip if it matches any pattern
        if self.exclude_patterns:
            if any(fnmatch.fnmatch(filename, pattern) for pattern in self.exclude_patterns):
                return False

        return True

    def _extract_member(self, zip_ref: zipfile.ZipFile, member: zipfile.ZipInfo) -> None:
        """
        Extract a single member from the archive with error handling.

        :param zip_ref: Open ZipFile object
        :param member: ZipInfo object representing the file
        """
        try:
            # Reject symbolic links stored in ZIP archives
            if stat.S_ISLNK(member.external_attr >> 16):
                raise ValueError(f"Refusing to extract symbolic link member: {member.filename!r}")

            normalized_name = member.filename.replace("\\", "/")
            pure_member = PurePath(normalized_name)
            if not normalized_name or normalized_name.startswith("/") or pure_member.drive or pure_member.root or ".." in pure_member.parts:
                raise ValueError(f"Unsafe archive member path: {member.filename!r}")

            extract_root = self.extract_dir.resolve()
            target_path = (extract_root / pure_member).resolve()
            if os.path.commonpath([os.path.normcase(str(extract_root)), os.path.normcase(str(target_path))]) != os.path.normcase(
                str(extract_root)
            ):
                raise ValueError(f"Archive member escapes extraction directory: {member.filename!r}")

            # Handle long paths on Windows
            final_path = self._normalize_path(target_path)

            if member.is_dir():
                final_path.mkdir(parents=True, exist_ok=True)
                return

            # Ensure directory structure exists
            self._normalize_path(target_path.parent).mkdir(parents=True, exist_ok=True)

            # Extract file by streaming
            with zip_ref.open(member) as source, open(final_path, "wb") as target:
                shutil.copyfileobj(source, target)

            # stdlib zipfile does not restore Unix permission bits on extraction; tracked
            # upstream at https://github.com/python/cpython/pull/150061
            if os.name == "posix":
                unix_mode = (member.external_attr >> 16) & 0o777
                if unix_mode:
                    os.chmod(final_path, unix_mode)

            if self.verbose:
                log.info(f"Extracted: {member.filename}")

        except Exception as e:
            log.error(f"Failed to extract {member.filename}: {e}")

    @staticmethod
    def _normalize_path(path: Path) -> Path:
        """
        Adjust path to handle long paths on Windows.

        :param path: Original path
        :return: Normalized path
        """
        if sys.platform.startswith("win"):
            abs_path = os.path.abspath(path)
            if abs_path.startswith("\\\\?\\"):
                return Path(abs_path)
            if abs_path.startswith("\\\\"):
                return Path(f"\\\\?\\UNC\\{abs_path[2:]}")
            return Path(f"\\\\?\\{abs_path}")
        return path


# Example usage:
# extractor = SafeZipExtractor(
#     archive_path=Path("file.nupkg"),
#     extract_dir=Path("extract_dir"),
#     include_patterns=["*.dll", "*.xml"],
#     exclude_patterns=["*.pdb"]
# )
# extractor.extract_all()

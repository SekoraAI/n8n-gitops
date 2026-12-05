"""Read earlier versions of a workflow file from Git. Standard library only.

The deploy's drift guard uses this to answer one question: "did this exact
workflow ever exist in Git?" If the live version in n8n matches any committed
version of its file, the instance is simply behind the repo and a deploy is
safe. If it matches none, someone changed it directly in n8n.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

# Enough to cover any realistic gap between two deploys, small enough to stay fast.
MAX_VERSIONS = 100


class GitUnavailable(Exception):
    """Git history cannot be read (no git binary, or not a repository)."""


class NotARepository(GitUnavailable):
    """The workflows are not in a Git checkout at all (for example a plain copy)."""


@dataclass
class FileVersion:
    commit: str
    date: str  # ISO 8601, committer date
    author: str
    subject: str
    data: Dict[str, Any]

    @property
    def short(self) -> str:
        return self.commit[:8]

    def describe(self) -> str:
        return f"{self.short} ({self.date[:10]}, {self.author}: {self.subject!r})"


class GitHistory:
    def __init__(self, start: Path):
        if shutil.which("git") is None:
            raise GitUnavailable("git is not installed in this job's image")
        self._cwd = start.resolve() if start.is_dir() else start.resolve().parent
        try:
            root = self._git("rev-parse", "--show-toplevel").strip()
        except GitUnavailable:
            raise NotARepository(f"{start} is not inside a Git repository") from None
        self.root = Path(root)
        self._cwd = self.root
        self.shallow = self._git("rev-parse", "--is-shallow-repository").strip() == "true"

    def _git(self, *args: str) -> str:
        # safe.directory: CI checkouts are often owned by another user than the job.
        cmd = ["git", "-c", "safe.directory=*", *args]
        try:
            proc = subprocess.run(cmd, cwd=str(self._cwd), capture_output=True, text=True, encoding="utf-8")
        except OSError as exc:
            raise GitUnavailable(str(exc)) from None
        if proc.returncode != 0:
            raise GitUnavailable(proc.stderr.strip() or f"git {' '.join(args)} failed")
        return proc.stdout

    def _rel(self, path: Path) -> str:
        return path.resolve().relative_to(self.root).as_posix()

    def head(self) -> Optional[str]:
        try:
            return self._git("rev-parse", "--verify", "HEAD").strip() or None
        except GitUnavailable:
            return None

    def resolve(self, ref: str) -> Optional[str]:
        """Full commit id for a ref or abbreviated id, or None if unknown here."""
        try:
            return self._git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").strip() or None
        except GitUnavailable:
            return None

    def _json_at(self, commit: str, rel: str) -> Optional[Dict[str, Any]]:
        try:
            data = json.loads(self._git("show", f"{commit}:{rel}"))
        except (GitUnavailable, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def file_at(self, ref: str, path: Path) -> Optional[Dict[str, Any]]:
        """The file's content at ``ref`` (same path), or None."""
        return self._json_at(ref, self._rel(path))

    def version_at(self, path: Path, ref: str) -> Optional[FileVersion]:
        """The file as it was in commit ``ref``, following renames. None when the
        commit is unknown in this checkout or the file did not exist then."""
        commit = self.resolve(ref)
        if not commit:
            return None
        data = self._json_at(commit, self._rel(path))
        if data is None:  # renamed since: find the newest version that commit contains
            for version in self.versions(path):
                try:
                    self._git("merge-base", "--is-ancestor", version.commit, commit)
                except GitUnavailable:
                    continue
                data = version.data
                break
        if data is None:
            return None
        try:
            date, author, subject = (self._git("log", "-1", "--format=%cI%x1f%an%x1f%s", commit).strip().split("\x1f") + ["", ""])[:3]
        except GitUnavailable:
            date = author = subject = ""
        return FileVersion(commit, date, author, subject, data)

    def merge_base(self, ref: str) -> Optional[str]:
        try:
            return self._git("merge-base", ref, "HEAD").strip() or None
        except GitUnavailable:
            return None

    def changed_files(self, base: str) -> Set[Path]:
        """Files that differ between ``base`` and the working tree."""
        try:
            out = self._git("diff", "--name-only", "-z", base, "--")
        except GitUnavailable:
            return set()
        return {(self.root / name).resolve() for name in out.split("\0") if name}

    def versions(self, path: Path, limit: int = MAX_VERSIONS) -> List[FileVersion]:
        """Committed versions of ``path``, newest first, following renames.
        Versions that are not valid JSON objects are skipped."""
        rel = self._rel(path)
        try:
            out = self._git(
                "log", "--follow", f"-n{limit}", "--format=%x1e%H%x1f%cI%x1f%an%x1f%s", "--name-only", "--", rel
            )
        except GitUnavailable:
            return []
        result = []
        for record in out.split("\x1e")[1:]:
            lines = [line for line in record.splitlines() if line.strip()]
            if not lines:
                continue
            commit, date, author, subject = (lines[0].split("\x1f") + ["", "", ""])[:4]
            name = lines[-1] if len(lines) > 1 else rel
            try:
                data = json.loads(self._git("show", f"{commit}:{name}"))
            except (GitUnavailable, ValueError):
                continue  # deleted in that commit, or not JSON then
            if isinstance(data, dict):
                result.append(FileVersion(commit, date, author, subject, data))
        return result



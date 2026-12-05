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
from typing import Any, Dict, List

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

    def versions(self, path: Path, limit: int = MAX_VERSIONS) -> List[FileVersion]:
        """Committed versions of ``path``, newest first, following renames.
        Versions that are not valid JSON objects are skipped."""
        rel = path.resolve().relative_to(self.root).as_posix()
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



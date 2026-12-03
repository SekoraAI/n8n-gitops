#!/usr/bin/env python3
"""Open a GitLab merge request with the workflows produced by an import.

Used by the ``import`` CI job. It compares two directories (a copy of
WORKFLOWS_DIR taken before the export, and WORKFLOWS_DIR after it). If anything
changed, it creates the branch ``import/n8n-<UTC timestamp>`` with one commit
through the GitLab Commits API, then opens a merge request into the default
branch. Git is not needed in the job image.

Without GITLAB_API_TOKEN it does nothing and exits 0: the CI job then keeps the
exported files as a job artifact.

Usage:
  python3 scripts/open_import_mr.py --before DIR --after DIR

Variables: GITLAB_API_TOKEN (project access token with the ``api`` scope and the
Developer role or higher), plus the predefined CI_API_V4_URL, CI_PROJECT_ID,
CI_DEFAULT_BRANCH.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Mapping, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

from n8n_client import env_str, error, log  # noqa: E402


def _files(root: Path) -> Dict[str, Path]:
    if not root.is_dir():
        return {}
    return {
        p.relative_to(root).as_posix(): p
        for p in root.rglob("*")
        if p.is_file() and not any(part.startswith(".") for part in p.relative_to(root).parts)
    }


def compute_actions(before: Path, after: Path, repo_dir: str) -> List[Dict[str, Any]]:
    """Return GitLab commit actions that turn ``before`` into ``after``."""
    old, new = _files(before), _files(after)
    prefix = PurePosixPath(repo_dir.strip("/") or ".")
    actions = []
    for rel in sorted(set(old) | set(new)):
        file_path = str(prefix / rel)
        if rel not in new:
            actions.append({"action": "delete", "file_path": file_path})
            continue
        content = new[rel].read_text(encoding="utf-8")
        if rel not in old:
            actions.append({"action": "create", "file_path": file_path, "content": content})
        elif old[rel].read_text(encoding="utf-8") != content:
            actions.append({"action": "update", "file_path": file_path, "content": content})
    return actions


class GitLabClient:
    def __init__(self, api_url: str, token: str, project_id: str, timeout: float = 30.0):
        self.api_url = api_url.rstrip("/")
        self.token = token
        self.project = urllib.parse.quote(str(project_id), safe="")
        self.timeout = timeout

    def request(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Any:
        url = f"{self.api_url}/projects/{self.project}{path}"
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("PRIVATE-TOKEN", self.token)
        req.add_header("Content-Type", "application/json")
        req.add_header("User-Agent", "n8n-gitops")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            with exc:
                text = exc.read().decode("utf-8", "replace").strip()
            raise RuntimeError(f"GitLab API {method} {path} failed (HTTP {exc.code}): {text[:2000]}") from None
        except urllib.error.URLError as exc:
            raise RuntimeError(f"GitLab API {method} {path} failed: {exc.reason}") from None
        return json.loads(raw) if raw else None


def build_description(actions: List[Dict[str, Any]]) -> str:
    counts = {k: sum(1 for a in actions if a["action"] == k) for k in ("create", "update", "delete")}
    lines = [
        "Automated import of workflows from n8n by the `import` CI job.",
        "",
        f"- {counts['create']} new, {counts['update']} updated, {counts['delete']} removed",
        "",
        "**Before merging:** review every file for secrets or sensitive data in node parameters",
        "(hardcoded tokens, emails, internal URLs). The secret scanner in the `validate` job is a",
        "safety net, not a guarantee.",
        "",
        "Files:",
    ]
    lines += [f"- `{a['action']}` {a['file_path']}" for a in actions]
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None, environ: Optional[Mapping[str, str]] = None, client: Optional[GitLabClient] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--before", required=True, help="copy of WORKFLOWS_DIR from before the export")
    parser.add_argument("--after", required=True, help="WORKFLOWS_DIR after the export")
    parser.add_argument("--repo-dir", help="path of WORKFLOWS_DIR inside the repo (default: $WORKFLOWS_DIR)")
    args = parser.parse_args(argv)

    token = env_str("GITLAB_API_TOKEN", "", environ)
    if not token and client is None:
        log("GITLAB_API_TOKEN is not set: not opening a merge request. Download the exported files from this job's artifacts.")
        return 0

    repo_dir = args.repo_dir or env_str("WORKFLOWS_DIR", "workflows", environ)
    actions = compute_actions(Path(args.before), Path(args.after), repo_dir)
    if not actions:
        log("No workflow changes since the last import; no merge request needed.")
        return 0

    target = env_str("CI_DEFAULT_BRANCH", "", environ) or env_str("CI_COMMIT_BRANCH", "main", environ)
    if client is None:
        api_url = env_str("CI_API_V4_URL", "", environ)
        project_id = env_str("CI_PROJECT_ID", "", environ)
        if not api_url or not project_id:
            error("CI_API_V4_URL and CI_PROJECT_ID are required (they are set automatically in GitLab CI)")
            return 1
        client = GitLabClient(api_url, token, project_id)

    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
    branch = f"import/n8n-{stamp}"
    title = f"Import n8n workflows ({stamp} UTC)"
    try:
        client.request(
            "POST",
            "/repository/commits",
            {"branch": branch, "start_branch": target, "commit_message": title, "actions": actions},
        )
        log(f"Created branch {branch} with {len(actions)} file change(s)")
        mr = client.request(
            "POST",
            "/merge_requests",
            {
                "source_branch": branch,
                "target_branch": target,
                "title": title,
                "description": build_description(actions),
                "remove_source_branch": True,
            },
        ) or {}
    except RuntimeError as exc:
        error(str(exc))
        return 1
    log(f"Opened merge request: {mr.get('web_url', '(no URL returned)')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

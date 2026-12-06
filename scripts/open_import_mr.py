#!/usr/bin/env python3
"""Open a merge request (GitLab) or pull request (GitHub) with imported workflows.

Used by the ``import`` CI job. It compares two directories (a copy of
WORKFLOWS_DIR taken before the export, and WORKFLOWS_DIR after it). If anything
changed, it creates the branch ``import/n8n-<UTC timestamp>`` with one commit
through the platform's API, then opens a merge/pull request into the default
branch. Git is not needed in the job image.

The platform is detected from the environment: GitHub Actions sets
GITHUB_ACTIONS=true, anything else is treated as GitLab CI.

Without a token it does nothing and exits 0: the CI job then keeps the exported
files as a job artifact.

Usage:
  python3 scripts/open_import_mr.py --before DIR --after DIR [--description-file FILE]

  --description-file  Markdown appended to the description, for example the
                      report written by ``export_n8n.py --merge --report FILE``

GitLab variables: GITLAB_API_TOKEN (project access token with the ``api`` scope
and the Developer role or higher), plus the predefined CI_API_V4_URL,
CI_PROJECT_ID, CI_DEFAULT_BRANCH.

GitHub variables: GITHUB_TOKEN (needs ``contents: write`` and
``pull-requests: write``), N8N_DEFAULT_BRANCH (set by the workflow), plus the
predefined GITHUB_API_URL, GITHUB_REPOSITORY, GITHUB_SERVER_URL.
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


def _http_json(label: str, method: str, url: str, path: str, headers: Mapping[str, str], body: Optional[Dict[str, Any]], timeout: float) -> Any:
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    for key, value in headers.items():
        req.add_header(key, value)
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "n8n-gitops")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        with exc:
            text = exc.read().decode("utf-8", "replace").strip()
        raise RuntimeError(f"{label} API {method} {path} failed (HTTP {exc.code}): {text[:2000]}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"{label} API {method} {path} failed: {exc.reason}") from None
    return json.loads(raw) if raw else None


class GitLabClient:
    def __init__(self, api_url: str, token: str, project_id: str, timeout: float = 30.0):
        self.api_url = api_url.rstrip("/")
        self.token = token
        self.project = urllib.parse.quote(str(project_id), safe="")
        self.timeout = timeout

    def request(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Any:
        url = f"{self.api_url}/projects/{self.project}{path}"
        return _http_json("GitLab", method, url, path, {"PRIVATE-TOKEN": self.token}, body, self.timeout)


class GitHubClient:
    def __init__(self, api_url: str, token: str, repository: str, timeout: float = 30.0):
        self.api_url = api_url.rstrip("/")
        self.token = token
        self.repository = repository
        self.timeout = timeout

    def request(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Any:
        url = f"{self.api_url}/repos/{self.repository}{path}"
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        return _http_json("GitHub", method, url, path, headers, body, self.timeout)


def build_description(actions: List[Dict[str, Any]], extra: str = "") -> str:
    """Markdown body shared by GitLab merge requests and GitHub pull requests."""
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
    if extra.strip():
        lines += ["", extra.strip()]
    return "\n".join(lines)


def open_gitlab(client: Any, actions: List[Dict[str, Any]], branch: str, target: str, title: str, extra: str = "") -> str:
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
            "description": build_description(actions, extra),
            "remove_source_branch": True,
        },
    ) or {}
    return f"Opened merge request: {mr.get('web_url', '(no URL returned)')}"


def github_tree(actions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Translate commit actions into Git tree entries (``sha: None`` deletes a file)."""
    tree = []
    for a in actions:
        entry: Dict[str, Any] = {"path": a["file_path"], "mode": "100644", "type": "blob"}
        if a["action"] == "delete":
            entry["sha"] = None
        else:
            entry["content"] = a["content"]
        tree.append(entry)
    return tree


def open_github(
    client: Any, actions: List[Dict[str, Any]], branch: str, target: str, title: str, server_url: str, repository: str, extra: str = ""
) -> str:
    quoted = urllib.parse.quote(target, safe="")
    base_sha = client.request("GET", f"/git/ref/heads/{quoted}")["object"]["sha"]
    base_tree = client.request("GET", f"/git/commits/{base_sha}")["tree"]["sha"]
    tree = client.request("POST", "/git/trees", {"base_tree": base_tree, "tree": github_tree(actions)})
    commit = client.request("POST", "/git/commits", {"message": title, "tree": tree["sha"], "parents": [base_sha]})
    client.request("POST", "/git/refs", {"ref": f"refs/heads/{branch}", "sha": commit["sha"]})
    log(f"Created branch {branch} with {len(actions)} file change(s)")
    try:
        pr = client.request(
            "POST",
            "/pulls",
            {"title": title, "head": branch, "base": target, "body": build_description(actions, extra)},
        ) or {}
    except RuntimeError as exc:
        compare = f"{server_url.rstrip('/')}/{repository}/compare/{target}...{branch}?expand=1"
        hint = ""
        if "HTTP 403" in str(exc):
            hint = (
                " Allow it under Settings > Actions > General > Workflow permissions >"
                " 'Allow GitHub Actions to create and approve pull requests', or set the"
                " N8N_IMPORT_TOKEN secret (see docs/github-actions.md)."
            )
        raise RuntimeError(f"{exc}\nThe branch {branch} was pushed; open the pull request by hand: {compare}.{hint}") from None
    return f"Opened pull request: {pr.get('html_url', '(no URL returned)')}"


def main(argv: Optional[List[str]] = None, environ: Optional[Mapping[str, str]] = None, client: Optional[Any] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--before", required=True, help="copy of WORKFLOWS_DIR from before the export")
    parser.add_argument("--after", required=True, help="WORKFLOWS_DIR after the export")
    parser.add_argument("--repo-dir", help="path of WORKFLOWS_DIR inside the repo (default: $WORKFLOWS_DIR)")
    parser.add_argument("--description-file", help="Markdown to append to the description (ignored if missing)")
    args = parser.parse_args(argv)
    extra = ""
    if args.description_file and Path(args.description_file).is_file():
        extra = Path(args.description_file).read_text(encoding="utf-8")

    github = env_str("GITHUB_ACTIONS", "", environ).lower() == "true"
    token_name = "GITHUB_TOKEN" if github else "GITLAB_API_TOKEN"
    token = env_str(token_name, "", environ)
    if not token and client is None:
        kind = "pull request" if github else "merge request"
        log(f"{token_name} is not set: not opening a {kind}. Download the exported files from this job's artifacts.")
        return 0

    repo_dir = args.repo_dir or env_str("WORKFLOWS_DIR", "workflows", environ)
    actions = compute_actions(Path(args.before), Path(args.after), repo_dir)
    if not actions:
        log("No workflow changes since the last import; nothing to open.")
        return 0

    if github:
        target = env_str("N8N_DEFAULT_BRANCH", "", environ) or env_str("GITHUB_REF_NAME", "main", environ)
        repository = env_str("GITHUB_REPOSITORY", "", environ)
        server_url = env_str("GITHUB_SERVER_URL", "https://github.com", environ)
        if client is None:
            api_url = env_str("GITHUB_API_URL", "https://api.github.com", environ)
            if not repository:
                error("GITHUB_REPOSITORY is required (it is set automatically in GitHub Actions)")
                return 1
            client = GitHubClient(api_url, token, repository)
    else:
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
        if github:
            message = open_github(client, actions, branch, target, title, server_url, repository, extra)
        else:
            message = open_gitlab(client, actions, branch, target, title, extra)
    except RuntimeError as exc:
        error(str(exc))
        return 1
    log(message)
    return 0


if __name__ == "__main__":
    sys.exit(main())

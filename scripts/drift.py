"""Find changes made directly in n8n that the repo doesn't have yet.

A live workflow is "known" when it matches a version of its file somewhere in
the Git history: the instance is simply behind (or equal to) the repo, and
overwriting it loses nothing. Otherwise someone edited it in n8n. To check
whether the repo file already contains that edit, we merge the live version
into the file (see workflow_merge.py), using the closest committed version as
the common ancestor. If the merge changes nothing, the edit is already in Git.

Shared by deploy_n8n.py (stop before overwriting), its dry run in merge
requests, the drift check, and export_n8n.py --merge (bring the edit in).
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from git_history import FileVersion, GitHistory
from n8n_client import META_KEY, _canon, apply_credential_map, content_differences, to_repo_format, workflow_meta
from workflow_diff import _show, change_size, describe_changes
from workflow_merge import MISSING, Conflict, _node_key, merge_workflows

OVERRIDE_VAR = "N8N_OVERWRITE_DRIFT"
# Written into a file's _n8n_gitops by export_n8n.py --merge: "this file already
# accounts for the n8n version with this id". Lets a person settle a conflict in
# favour of the repo without the guard flagging the same n8n version again.
MERGED_MARKER = "merged_n8n_version"


def live_version(live_api: Mapping[str, Any]) -> str:
    return str(live_api.get("versionId") or live_api.get("updatedAt") or "")


@dataclass
class ManualEdit:
    name: str
    path: Path
    workflow_id: str
    updated_at: str
    base: Optional[FileVersion]
    client_changes: List[str]  # base -> live
    repo_changes: List[str]  # base -> repo file
    merged: Dict[str, Any]  # repo file with the n8n changes merged in (repo credential space)
    conflicts: List[Conflict] = field(default_factory=list)
    credentials_from_n8n: bool = False

    @property
    def repo_also_changed(self) -> bool:
        return bool(self.repo_changes)


def _map(wf: Mapping[str, Any], cmap: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    return apply_credential_map(wf, cmap)[0] if cmap else copy.deepcopy(dict(wf))


def same_state(a: Mapping[str, Any], b: Mapping[str, Any], track_active: bool) -> bool:
    """True when deploying ``a`` over ``b`` would change nothing that matters."""
    if content_differences(a, b):
        return False
    if track_active and isinstance(a.get("active"), bool) and a["active"] != bool(b.get("active")):
        return False
    return True


def _identical(a: Mapping[str, Any], b: Mapping[str, Any], track_active: bool) -> bool:
    keys = ["name", "nodes", "connections", "settings"] + (["active"] if track_active else [])
    return all(_canon(a.get(k)) == _canon(b.get(k)) for k in keys)


def _restore_repo_credentials(merged: Dict[str, Any], ours_mapped: Mapping[str, Any], ours_raw: Mapping[str, Any]) -> bool:
    """The merge ran on credential-mapped data. Put the repo's own credential
    references back wherever they came from the repo. Returns True if some
    node kept a reference taken from n8n (it may need adding to the map)."""
    mapped = {_node_key(n): n for n in ours_mapped.get("nodes") or []}
    raw = {_node_key(n): n for n in ours_raw.get("nodes") or []}
    from_n8n = False
    for node in merged.get("nodes") or []:
        key = _node_key(node)
        if "credentials" not in node:
            continue
        if key in mapped and node.get("credentials") == mapped[key].get("credentials"):
            if "credentials" in raw[key]:
                node["credentials"] = copy.deepcopy(raw[key]["credentials"])
        else:
            from_n8n = True
    return from_n8n


def inspect(
    path: Path,
    ours_raw: Mapping[str, Any],
    live_api: Mapping[str, Any],
    history: GitHistory,
    cmap: Optional[Mapping[str, Any]] = None,
    track_active: bool = True,
) -> Optional[ManualEdit]:
    """Return what was changed in n8n and is missing from the repo file, or None."""
    live = to_repo_format(live_api)
    ours = _map(ours_raw, cmap)
    if same_state(ours, live, track_active):
        return None
    token = live_version(live_api)
    if token and workflow_meta(ours_raw).get(MERGED_MARKER) == token:
        return None  # this n8n version was already merged into the file and reviewed
    versions = history.versions(path)
    mapped = [(v, _map(v.data, cmap)) for v in versions]
    if any(same_state(data, live, track_active) for _, data in mapped):
        return None  # n8n runs a version that is in Git: it is only behind
    base, base_data = (None, None)
    if mapped:
        # The closest committed version is taken as the one n8n was edited from.
        # On a tie the OLDER version wins: if the guess is wrong, that can only
        # produce an extra conflict for a person to settle, never a silent loss.
        base, base_data = min(reversed(mapped), key=lambda vd: change_size(vd[1], live))
    merged, conflicts = merge_workflows(base_data, ours, live, merge_active=track_active)
    if not conflicts and _identical(merged, ours, track_active):
        return None  # the repo file already contains the n8n change
    from_n8n = _restore_repo_credentials(merged, ours, ours_raw) and bool(cmap)
    if token:
        merged.setdefault(META_KEY, {})[MERGED_MARKER] = token
    return ManualEdit(
        name=str(ours_raw.get("name")),
        path=path,
        workflow_id=str(live_api.get("id")),
        updated_at=str(live_api.get("updatedAt") or ""),
        base=base,
        client_changes=describe_changes(base_data or ours, live, include_active=track_active),
        repo_changes=describe_changes(base_data, ours, include_active=track_active) if base_data else [],
        merged=merged,
        conflicts=conflicts,
        credentials_from_n8n=from_n8n,
    )


# --------------------------------------------------------------------------- #
# Report
# --------------------------------------------------------------------------- #

def _short_value(value: Any) -> str:
    return "(not set)" if value is MISSING else _show("value", value)


def describe_edit(edit: ManualEdit, context: str) -> List[str]:
    when = f", last saved in n8n {edit.updated_at.replace('T', ' ')[:16]} UTC" if edit.updated_at else ""
    lines = [f"### {edit.name!r} ({edit.path}, n8n id {edit.workflow_id}{when})", ""]
    if edit.base is None:
        lines += [
            "This workflow exists in n8n, but no version of it was ever committed to Git, so there is",
            "nothing to merge from. It differs from the repo file like this:",
        ]
    else:
        lines.append(f"Changed in n8n, compared with the version from commit {edit.base.describe()}:")
    lines += ["", "```"] + (edit.client_changes or ["(no visible difference)"]) + ["```", ""]
    if edit.repo_also_changed:
        verb = "This deploy also changes" if context == "deploy" else "The repo also changes"
        lines += [f"{verb} this workflow since that commit:", "", "```"] + edit.repo_changes + ["```", ""]
    if edit.conflicts:
        lines.append("**Both sides changed the same thing.** A person has to choose:")
        lines.append("")
        for c in edit.conflicts:
            lines.append(f"- {c.path}: repo {_short_value(c.ours)} / n8n {_short_value(c.theirs)}")
        lines.append("")
    elif edit.repo_also_changed:
        lines += ["The two sets of changes don't overlap, so they can be merged automatically.", ""]
    if edit.credentials_from_n8n:
        lines += [
            "Note: a credential reference in the merged file comes from n8n. With a credential map, check",
            "that the repo file refers to the repo-side credential.",
            "",
        ]
    return lines


IMPORT_HOWTO = [
    "   - GitLab: *Build → Pipelines → Run pipeline* on the default branch, then press ▶ on `import`.",
    "   - GitHub: *Actions → n8n → Run workflow*, job `import`.",
    "   - Or locally, on a new branch from the default branch: `python3 scripts/export_n8n.py --merge`,",
    "     then commit and open a merge request.",
]


def render_report(edits: List[ManualEdit], context: str, overridden: bool = False) -> str:
    """Markdown report. ``context``: deploy, plan, check or sync."""
    n = len(edits)
    them = "it" if n == 1 else "them"
    head = {
        "deploy": f"## Deploy stopped: {n} workflow(s) were changed directly in n8n",
        "plan": f"## This merge request is missing {n} change(s) made directly in n8n",
        "check": f"## Drift: {n} workflow(s) were changed directly in n8n",
        "sync": f"## Merged changes from n8n into {n} workflow file(s)",
    }[context]
    intro = {
        "deploy": "Deploying would overwrite these changes, so **nothing was deployed**. Nothing is lost.",
        "plan": "If this merged and deployed as it is, the deploy would stop to protect these changes.",
        "check": "The repo doesn't have these changes yet. The next deploy will stop until it does.",
        "sync": "Review the changes below, then commit.",
    }[context]
    if overridden:
        intro = f"{OVERRIDE_VAR}=true: these changes in n8n are being OVERWRITTEN by the deploy."
    lines = [head, "", intro, ""]
    for edit in edits:
        lines += describe_edit(edit, context)
    if overridden:
        return "\n".join(lines)

    conflicts = any(e.conflicts for e in edits)
    lines += ["## What to do next", ""]
    if context in ("deploy", "check"):
        lines += [
            "1. Bring the n8n changes into Git. Run the `import` job: it merges what changed in n8n into",
            "   the files on the default branch and opens a merge request with only those changes.",
        ] + IMPORT_HOWTO + [
            "2. Review that merge request" + (" and settle the conflicts listed above." if conflicts else "."),
            "   Ask whoever made the change in n8n if anything is unclear.",
            "3. Merge it. The deploy runs again and now keeps both the n8n changes and the repo's changes.",
            "",
            f"Should the n8n changes be thrown away instead? Run the deploy once with {OVERRIDE_VAR}=true",
            "(GitLab: *Run pipeline* with variables N8N_JOB=deploy and "
            f"{OVERRIDE_VAR}=true; GitHub: *Run workflow*, job `deploy`, tick *overwrite changes made directly in n8n*).",
        ]
    elif context == "plan":
        lines += [
            "1. On this branch, with N8N_URL and N8N_API_KEY in `.env`, run:",
            "",
            "   ```sh",
            "   python3 scripts/export_n8n.py --merge",
            "   ```",
            "",
            "   It merges the n8n changes into your files and keeps your own changes.",
            "2. Check the result" + (", settle the conflicts listed above," if conflicts else "") + " then commit and push.",
            "3. The pipeline runs again and this check passes.",
        ]
    elif context == "sync" and conflicts:
        lines += [
            "Conflicts were found. At each one the file keeps the repo's value. Where the n8n value should",
            "win, change the file by hand. Then commit: the file records which n8n version it was merged",
            f"with (`_n8n_gitops.{MERGED_MARKER}`), so the deploy knows these changes were reviewed.",
            "If someone changes the workflow in n8n again, the check runs again.",
        ]
    return "\n".join(lines)

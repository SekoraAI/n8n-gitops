#!/usr/bin/env python3
"""Deploy workflow files from WORKFLOWS_DIR to the destination n8n instance.

Usage:
  python3 scripts/deploy_n8n.py [options]

Options:
  --dry-run               print the plan; make no write calls (also: N8N_DRY_RUN=true)
  --target {destination,plan}
                          which credentials to use: N8N_URL/N8N_API_KEY (default), or
                          N8N_PLAN_URL/N8N_PLAN_API_KEY for merge request dry runs
  --skip-if-unconfigured  exit 0 with a message when the URL or key is missing
  --check-drift           exit 2 if the instance differs from the repo (no writes)
  --strict-drift          with --check-drift, also count instance-only workflows as drift
  --prune                 also handle instance workflows that are not in the repo
                          (requires N8N_PRUNE=true; lists them unless --confirm-prune)
  --confirm-prune         actually archive/delete them (only with --prune)
  --continue-on-error     keep going after a failed workflow (default: stop)
  --only FILE [FILE ...]  only plan/deploy these workflow files
                          (also: N8N_ONLY, one file per line)
  --plan-json FILE        with --dry-run: also write the plan as JSON (for scripts/ci_jobs.py)
  --changed-since REF     for merge request dry runs: REF is the target branch (or
                          its commit). Prints what the branch changes, and fails
                          only for drift in workflows the branch changes.

Drift guard: before writing, every workflow the deploy would change is compared
with the version it was last deployed from (recorded on the workflow as an n8n
tag "gitops:<commit>"; without one, with its file's Git history). If someone
changed it directly in n8n and the repo doesn't have that change yet, that
workflow is skipped, every other workflow is deployed, and the run exits 3 with
a report of what changed and what to do.
  N8N_DRIFT_MODE=stop        deploy nothing at all when any workflow has drift
  N8N_OVERWRITE_DRIFT=true   overwrite the n8n changes instead
A dry run (the merge request `plan` job) reports the same and also exits 3.

Exit codes: 0 success, 1 failure, 2 drift detected (--check-drift only),
3 one or more workflows were not deployed, to protect changes made in n8n.
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

from n8n_client import (  # noqa: E402
    load_dotenv,
    DEPLOY_TAG_PREFIX,
    KNOWN_SETTINGS_KEYS,
    ConfigError,
    Connection,
    N8nApiError,
    N8nClient,
    Settings,
    api_body,
    apply_credential_map,
    content_differences,
    env_bool,
    env_str,
    error,
    in_scope,
    is_archived,
    load_credential_map,
    load_workflow_files,
    log,
    tag_names,
    unsupported_settings,
    warn,
    workflow_meta,
)
from validate_workflows import Allowlist, instance_hosts_from_env, validate_files  # noqa: E402
from drift import (  # noqa: E402
    OVERRIDE_VAR,
    ManualEdit,
    Removed,
    RemovalIndex,
    inspect,
    render_branch_changes,
    render_removed,
    render_report,
    render_unrelated,
)
from workflow_diff import describe_changes  # noqa: E402
from git_history import GitHistory, GitUnavailable, NotARepository  # noqa: E402

EXIT_DRIFT = 2
EXIT_PROTECTED = 3


class PlanError(Exception):
    pass


@dataclass
class Action:
    path: Path
    name: str
    kind: str  # create | update | unchanged | skip
    workflow: Dict[str, Any]
    target_id: Optional[str] = None
    changes: List[str] = field(default_factory=list)
    activation: Optional[str] = None  # activate | deactivate | None
    note: str = ""
    result: str = ""  # filled during execution
    failed: bool = False
    removed: Optional[Removed] = None  # create only: the workflow was archived or deleted in n8n


@dataclass
class Plan:
    actions: List[Action]
    instance_only: List[Dict[str, Any]]

    def has_drift(self, strict: bool = False) -> bool:
        changed = any(a.kind in ("create", "update") or a.activation for a in self.actions)
        return changed or (strict and bool(self.instance_only))


def desired_active(wf: Mapping[str, Any], mode: str) -> Optional[bool]:
    if mode == "always":
        return True
    if mode == "never":
        return False
    if mode == "respect-file" and isinstance(wf.get("active"), bool):
        return wf["active"]
    return None  # ignore, or the file does not say


def build_plan(files: List[Any], instance: List[Dict[str, Any]], settings: Settings) -> Plan:
    live = [wf for wf in instance if not is_archived(wf)]
    by_name: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    by_id: Dict[str, Dict[str, Any]] = {}
    for wf in live:
        by_name[wf.get("name", "")].append(wf)
        by_id[str(wf.get("id"))] = wf

    removal = RemovalIndex([f.data for f in files], instance, settings.match_by)
    names_in_files = {f.data["name"] for f in files}
    actions: List[Action] = []
    matched_ids = set()
    problems = []
    for wf_file in files:
        wf = wf_file.data
        name = wf["name"]
        if not in_scope(name, wf.get("tags") or [], settings):
            actions.append(Action(wf_file.path, name, "skip", wf, note="filtered by N8N_INCLUDE_TAGS/N8N_EXCLUDE_NAMES"))
            continue
        match = None
        note = ""
        if settings.match_by == "name":
            candidates = by_name.get(name, [])
            if len(candidates) > 1:
                ids = ", ".join(str(c.get("id")) for c in candidates)
                problems.append(
                    f"{wf_file.path}: {len(candidates)} workflows on the instance are named {name!r} (ids {ids}). "
                    "Rename or remove the duplicates in n8n, or use N8N_MATCH_BY=id."
                )
                continue
            match = candidates[0] if candidates else None
            if match is None:
                # Renamed (in n8n or in the file): the file still carries the id of
                # the workflow it was imported from. Without this the deploy would
                # create a second workflow under the file's name.
                by_file_id = by_id.get(str(workflow_meta(wf).get("id")))
                if by_file_id is not None and by_file_id.get("name") not in names_in_files:
                    match = by_file_id
                    note = f"matched by id: named {by_file_id.get('name')!r} in n8n"
        else:
            wf_id = workflow_meta(wf).get("id")
            if wf_id is not None:
                match = by_id.get(str(wf_id))
                if match is None:
                    note = f"id {wf_id} not found on the instance; will create"

        want_active = desired_active(wf, settings.activate)
        if match is None:
            activation = "activate" if want_active else None
            removed = removal.check(wf_file.path, wf)
            if removed:
                note = f"{removed.how} in n8n"
            actions.append(Action(wf_file.path, name, "create", wf, activation=activation, note=note, removed=removed))
            continue
        match_id = str(match.get("id"))
        matched_ids.add(match_id)
        diffs = content_differences(wf, match)
        ignored = unsupported_settings(wf, match)
        if ignored:
            note = f"ignoring settings this instance does not store: {', '.join(ignored)}"
        activation = None
        if want_active is not None and want_active != bool(match.get("active")):
            activation = "activate" if want_active else "deactivate"
        kind = "update" if diffs else "unchanged"
        actions.append(
            Action(wf_file.path, name, kind, wf, target_id=match_id, changes=diffs, activation=activation, note=note)
        )

    if problems:
        raise PlanError("\n".join(problems))
    instance_only = [
        wf
        for wf in live
        if str(wf.get("id")) not in matched_ids and in_scope(wf.get("name", ""), tag_names(wf), settings)
    ]
    return Plan(actions, instance_only)


def print_plan(plan: Plan) -> None:
    log("")
    log("Plan:")
    if not plan.actions:
        log("  (no workflow files)")
    for a in plan.actions:
        detail = []
        if a.target_id:
            detail.append(f"id {a.target_id}")
        if a.changes:
            detail.append("changed: " + ", ".join(a.changes))
        if a.activation:
            detail.append(a.activation)
        if a.note:
            detail.append(a.note)
        log(f"  {a.kind:<9} {a.name}" + (f"  ({'; '.join(detail)})" if detail else ""))


def _send_with_settings_fallback(fn: Callable[[Dict[str, Any]], Any], wf: Dict[str, Any]) -> Any:
    body = api_body(wf)
    try:
        return fn(body)
    except N8nApiError as exc:
        if exc.status != 400 or "settings" not in exc.body.lower():
            raise
        filtered = api_body(wf, KNOWN_SETTINGS_KEYS)
        dropped = sorted(set(body["settings"]) - set(filtered["settings"]))
        if not dropped:
            raise
        warn(f"n8n rejected workflow settings; retrying without unsupported keys: {', '.join(dropped)}")
        return fn(filtered)


def _needs_republish(updated: Any) -> bool:
    """True when an n8n version with draft/published workflow versions reports
    that the running (published) version is older than what was just saved."""
    if not isinstance(updated, dict) or not updated.get("active"):
        return False
    active_version, version = updated.get("activeVersionId"), updated.get("versionId")
    return bool(active_version and version and active_version != version)


def execute(plan: Plan, client: N8nClient, settings: Settings, continue_on_error: bool) -> None:
    for a in plan.actions:
        if a.kind in ("skip",):
            continue
        try:
            if a.kind == "create":
                created = _send_with_settings_fallback(client.create_workflow, a.workflow) or {}
                a.target_id = str(created.get("id"))
                a.result = f"created (id {a.target_id})"
                file_id = workflow_meta(a.workflow).get("id")
                if settings.match_by == "id" and str(file_id) != a.target_id:
                    log(
                        f"  NOTE: {a.path}: new id is {a.target_id}. Set \"_n8n_gitops\": {{\"id\": \"{a.target_id}\"}} "
                        "in the file (or re-import) so future deploys update instead of create."
                    )
            elif a.kind == "update":
                updated = _send_with_settings_fallback(lambda body: client.update_workflow(a.target_id, body), a.workflow)
                a.result = "updated"
                if _needs_republish(updated) and a.activation != "deactivate":
                    # n8n with draft/publish versions kept running the old version.
                    client.activate_workflow(a.target_id)
                    a.result += ", re-published"
            else:
                a.result = "unchanged"
        except N8nApiError as exc:
            a.failed = True
            a.result = "FAILED"
            error(f"{a.path}: {exc}")
            if not continue_on_error:
                return
            continue

        if a.activation:
            try:
                if a.activation == "activate":
                    client.activate_workflow(a.target_id)
                else:
                    client.deactivate_workflow(a.target_id)
                a.result += f", {a.activation}d"
            except N8nApiError as exc:
                if settings.activate == "always" and a.activation == "activate":
                    warn(f"{a.path}: could not activate (N8N_ACTIVATE=always; not counted as a failure): {exc}")
                    a.result += ", activation skipped"
                else:
                    a.failed = True
                    a.result += f", {a.activation} FAILED"
                    error(f"{a.path}: {exc}")
                    if not continue_on_error:
                        return


def prune(plan: Plan, client: N8nClient, settings: Settings, confirm: bool, dry_run: bool) -> int:
    candidates = plan.instance_only
    log("")
    if not candidates:
        log("Prune: no instance workflows outside the repo.")
        return 0
    verb = "archived" if settings.prune_mode == "archive" else "DELETED PERMANENTLY"
    log(f"Prune: {len(candidates)} instance workflow(s) are not in the repo and would be {verb}:")
    for wf in candidates:
        log(f"  - {wf.get('name')} (id {wf.get('id')}{', active' if wf.get('active') else ''})")
    if dry_run or not confirm:
        log("Prune: listing only. A real prune needs N8N_PRUNE=true and --confirm-prune (the manual 'prune' job).")
        return 0
    failures = 0
    for wf in candidates:
        wf_id = str(wf.get("id"))
        deactivated = False
        try:
            if wf.get("active"):
                client.deactivate_workflow(wf_id)
                deactivated = True
            if settings.prune_mode == "archive":
                try:
                    client.archive_workflow(wf_id)
                except N8nApiError as exc:
                    if deactivated:
                        _restore_activation(client, wf)
                    if exc.status in (404, 405):
                        raise N8nApiError(
                            exc.method,
                            exc.path,
                            exc.status,
                            "this n8n version has no archive endpoint in its public API. "
                            "Set N8N_PRUNE_MODE=delete to delete permanently instead. Original error: " + exc.body,
                        ) from None
                    raise
                log(f"  archived: {wf.get('name')} (id {wf_id})")
            else:
                client.delete_workflow(wf_id)
                log(f"  deleted permanently: {wf.get('name')} (id {wf_id})")
        except N8nApiError as exc:
            failures += 1
            error(f"prune {wf.get('name')!r}: {exc}")
    return failures


def _restore_activation(client: N8nClient, wf: Mapping[str, Any]) -> None:
    """Archiving failed after deactivation: turn the workflow back on."""
    try:
        client.activate_workflow(str(wf.get("id")))
        log(f"  re-activated {wf.get('name')!r} because archiving failed")
    except N8nApiError as exc:
        error(f"could not re-activate {wf.get('name')!r} after a failed archive; it is now inactive: {exc}")


def find_manual_edits(
    plan: Plan,
    instance: List[Dict[str, Any]],
    raw_files: Mapping[Path, Dict[str, Any]],
    cmap: Optional[Mapping[str, Any]],
    settings: Settings,
) -> Tuple[List[ManualEdit], Optional[str], Optional[GitHistory]]:
    """Changes made in n8n that this deploy would overwrite.

    Returns (edits, problem, history). ``problem`` is set when Git history could
    not be read although some workflow would be overwritten."""
    candidates = [a for a in plan.actions if a.target_id and (a.kind == "update" or a.activation)]
    try:
        history = GitHistory(settings.workflows_dir)
    except NotARepository as exc:
        if candidates:
            warn(f"drift guard skipped: {exc}. Changes made directly in n8n are not protected.")
        return [], None, None
    except GitUnavailable as exc:
        problem = f"cannot read Git history to protect changes made directly in n8n: {exc}" if candidates else None
        return [], problem, None
    by_id = {str(wf.get("id")): wf for wf in instance}
    track_active = settings.activate == "respect-file"
    edits = []
    for a in candidates:
        live = by_id.get(str(a.target_id))
        if live is None:
            continue
        edit = inspect(a.path, raw_files[a.path], live, history, cmap, track_active)
        if edit:
            edits.append(edit)
    return edits, None, history


def record_deployed_commit(
    plan: Plan,
    client: N8nClient,
    instance: List[Dict[str, Any]],
    history: GitHistory,
    raw_files: Mapping[Path, Dict[str, Any]],
) -> None:
    """Tag every deployed workflow with "gitops:<commit>", so the next drift
    check knows exactly which version it was deployed from. Best effort: a
    failure here (for example an API key without tag permissions) only costs
    precision, so it is a warning."""
    head = history.head()
    if not head:
        return
    name = DEPLOY_TAG_PREFIX + head[:10]

    def deploy_tags(wf: Optional[Mapping[str, Any]]):
        tags = [t for t in (wf or {}).get("tags") or [] if isinstance(t, dict) and t.get("id") is not None]
        return tags, [t for t in tags if str(t.get("name", "")).startswith(DEPLOY_TAG_PREFIX)]

    by_id = {str(wf.get("id")): wf for wf in instance}
    todo = []  # (workflow id, ids of its other tags, ids of its deploy tags)
    replaced = set()  # deploy tag ids taken off a workflow in this run
    for a in plan.actions:
        if a.kind == "skip" or a.failed or not a.result or not a.target_id:
            continue
        tags, mine = deploy_tags(by_id.get(str(a.target_id)))
        names = [t.get("name") for t in mine]
        if names == [name]:
            continue
        raw = raw_files.get(a.path)
        if history.file_at(head, a.path) != raw:
            continue  # uncommitted local changes: there is no commit to record
        # Leave a tag alone when it already points at this file content.
        if a.kind == "unchanged" and len(names) == 1 and history.file_at(names[0][len(DEPLOY_TAG_PREFIX):], a.path) == raw:
            continue
        todo.append((str(a.target_id), [str(t["id"]) for t in tags if t not in mine], [str(t["id"]) for t in mine]))
        replaced.update(str(t["id"]) for t in mine)
    if not todo:
        return
    retagged = {wf_id for wf_id, _, _ in todo}
    still_used = {
        str(t["id"]) for wf in instance if str(wf.get("id")) not in retagged for t in deploy_tags(wf)[1]
    }
    free = sorted(replaced - still_used)  # deploy tags that no workflow carries after this run
    try:
        # Writing a workflow's current tags back changes nothing. It shows whether
        # this key may set workflow tags at all, before any tag is created.
        first_id, first_other, first_mine = todo[0]
        client.set_workflow_tags(first_id, first_other + first_mine)
        tag_id = next((str(t["id"]) for t in client.list_tags() if t.get("name") == name), None)
        if tag_id is None and free:
            # Rename a tag that is no longer needed, so tags don't pile up in n8n
            # (not every key may delete tags).
            try:
                client.rename_tag(free[0], name)
                tag_id = free[0]
            except N8nApiError:
                pass
        if tag_id is None:
            tag_id = str(client.create_tag(name)["id"])
        for wf_id, other_ids, _ in todo:
            client.set_workflow_tags(wf_id, other_ids + [tag_id])
    except (N8nApiError, KeyError, TypeError) as exc:
        warn(
            f"could not record the deployed commit as an n8n tag ({exc}). The deploy itself is fine. Without the "
            "tag, the drift check compares with Git history instead, which can report conflicts that aren't real. "
            "The API key needs to be allowed to create tags and to set the tags of a workflow (on n8n versions "
            "with API key scopes: tag:list, tag:create, tag:update, tag:delete and workflowTags:update)."
        )
        stale = sum(1 for _, _, mine in todo if mine)
        if stale:
            warn(
                f"{stale} deployed workflow(s) still carry an older \"{DEPLOY_TAG_PREFIX}...\" tag. Remove that tag from "
                "them in n8n, or the next deploy will report them as changed directly in n8n."
            )
        return
    for old in free:
        if old == tag_id:
            continue
        try:
            client.delete_tag(old)
        except N8nApiError as exc:
            warn(f"could not delete the unused n8n tag with id {old} ({exc}). It can be deleted by hand in n8n.")
            break


def branch_changes(history: GitHistory, ref: str, files: List[Any], settings: Settings):
    """(changed workflow paths, readable summary rows) for this branch against ``ref``."""
    base = history.merge_base(ref) or history.resolve(ref)
    if not base:
        return None, []
    changed = history.changed_files(base)
    rows = []
    for wf_file in files:
        path = wf_file.path.resolve()
        if path not in changed:
            continue
        before = history.file_at(base, wf_file.path)
        if before is None:
            rows.append((wf_file.data["name"], wf_file.path, ["new workflow"]))
            continue
        detail = describe_changes(before, wf_file.data, include_active=settings.activate == "respect-file")
        rows.append((wf_file.data["name"], wf_file.path, detail or ["(only formatting or metadata changed)"]))
    return changed, rows


def publish_report(text: str, environ: Optional[Mapping[str, str]]) -> None:
    log("")
    for line in text.splitlines():
        log(line)
    summary = env_str("GITHUB_STEP_SUMMARY", "", environ)
    if summary:
        try:
            with open(summary, "a", encoding="utf-8") as fh:
                fh.write(text + "\n")
        except OSError as exc:
            warn(f"could not write the GitHub step summary: {exc}")


def write_plan_json(path: str, plan: Optional[Plan], edits: Iterable[ManualEdit] = (), changed: Optional[set] = None) -> None:
    """Machine-readable dry-run result, read by scripts/ci_jobs.py.

    ``plan`` is None when no n8n connection is configured. ``changed`` is the
    set of files the branch changes (--changed-since), or None when unknown."""
    drifted = {e.path.resolve() for e in edits}
    workflows = []
    for a in plan.actions if plan else []:
        workflows.append(
            {
                "file": a.path.as_posix(),
                "name": a.name,
                "action": a.kind,
                "activation": a.activation,
                "needs_deploy": a.kind in ("create", "update") or bool(a.activation),
                "drift": a.path.resolve() in drifted,
                "removed": a.removed.how if a.removed else None,
                "changed": None if changed is None else a.path.resolve() in changed,
            }
        )
    Path(path).write_text(json.dumps({"configured": plan is not None, "workflows": workflows}, indent=2) + "\n", encoding="utf-8")


def held_reason(edits: int, removed: int) -> str:
    if edits and removed:
        return "changed, archived or deleted directly in n8n"
    return "changed directly in n8n" if edits else "archived or deleted in n8n"


SHALLOW_HINT = (
    "This checkout has incomplete Git history (a shallow clone), so an older deployed version may have been "
    "missed. Fetch full history (GitLab: GIT_DEPTH: 0; GitHub: actions/checkout with fetch-depth: 0)."
)


def print_summary(plan: Plan) -> int:
    """Print the per-workflow results and totals. Returns failed + not-run count."""
    counts: Dict[str, int] = defaultdict(int)
    rows = []
    for a in plan.actions:
        if a.failed:
            status = "failed"
        elif a.kind == "skip":
            status = "skipped"
        elif not a.result:
            status = "not run"
        else:
            status = {"create": "created", "update": "updated"}.get(a.kind, a.kind)
        counts[status] += 1
        rows.append((a.name, a.result or status))
    log("")
    log("Summary:")
    width = max([len(name) for name, _ in rows] + [8])
    log(f"  {'WORKFLOW':<{width}}  RESULT")
    for name, result in rows:
        log(f"  {name:<{width}}  {result}")
    totals = ["created", "updated", "unchanged", "failed"]
    totals += [k for k in ("skipped", "not run") if counts[k]]
    log("  " + " | ".join(f"{k}: {counts[k]}" for k in totals))
    return counts["failed"] + counts["not run"]


def main(argv: Optional[List[str]] = None, environ: Optional[Mapping[str, str]] = None) -> int:
    if environ is None:
        load_dotenv()  # local runs: read .env; real environment variables win
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--target", choices=("destination", "plan"), default="destination")
    parser.add_argument("--skip-if-unconfigured", action="store_true")
    parser.add_argument("--check-drift", action="store_true")
    parser.add_argument("--strict-drift", action="store_true")
    parser.add_argument("--prune", action="store_true")
    parser.add_argument("--confirm-prune", action="store_true")
    parser.add_argument("--continue-on-error", action="store_true")
    parser.add_argument("--only", nargs="+", metavar="FILE")
    parser.add_argument("--changed-since", metavar="REF")
    parser.add_argument("--plan-json", metavar="FILE")
    parser.add_argument("--workflows-dir", help="override $WORKFLOWS_DIR")
    args = parser.parse_args(argv)

    try:
        settings = Settings.from_env(environ)
        if args.workflows_dir:
            settings.workflows_dir = Path(args.workflows_dir)
        allowlist = Allowlist.load(Path(settings.secret_allowlist))
        cmap = load_credential_map(settings.credential_map) if settings.credential_map else None
    except ConfigError as exc:
        error(str(exc))
        return 1
    dry_run = args.dry_run or settings.dry_run or args.check_drift
    if not args.only:
        # The per-workflow CI jobs pass their files this way (one per line).
        args.only = [line.strip() for line in env_str("N8N_ONLY", "", environ).splitlines() if line.strip()] or None
    if args.plan_json and not dry_run:
        error("--plan-json only works together with --dry-run")
        return 1

    # Guard rails for pruning, checked before any network call.
    if args.confirm_prune and not args.prune:
        error("--confirm-prune only works together with --prune")
        return 1
    if args.prune and not settings.prune:
        error("--prune requires N8N_PRUNE=true. Pruning is off by default.")
        return 1
    if args.prune and args.only:
        error("--only cannot be combined with --prune")
        return 1

    # 1. Load and validate everything before touching the API.
    wf_dir = settings.workflows_dir
    if not wf_dir.is_dir():
        error(f"workflows directory {wf_dir} does not exist (WORKFLOWS_DIR)")
        return 1
    files = load_workflow_files([wf_dir])
    report = validate_files(files, settings.match_by, allowlist, instance_hosts_from_env(environ))
    report.print()
    if report.errors:
        error(f"validation failed with {len(report.errors)} error(s); nothing was deployed")
        return 1
    raw_files = {f.path: copy.deepcopy(f.data) for f in files}
    only = None
    if args.only:
        only = {Path(p).resolve() for p in args.only}
        missing = only - {f.path.resolve() for f in files}
        if missing:
            error("--only: not a workflow file in " + str(wf_dir) + ": " + ", ".join(sorted(map(str, missing))))
            return 1
    if cmap:
        total = 0
        for wf_file in files:
            wf_file.data, n = apply_credential_map(wf_file.data, cmap)
            total += n
        log(f"Credential map: rewrote {total} credential reference(s)")

    # 2. Connect.
    try:
        conn = Connection.from_env(args.target, environ)
    except ConfigError as exc:
        if args.skip_if_unconfigured:
            log(f"Skipped: {exc}. (Expected for fork merge requests or when no plan key is configured.)")
            if args.plan_json:
                write_plan_json(args.plan_json, None)
            return 0
        error(str(exc))
        return 1
    client = N8nClient(conn)
    mode = "drift check" if args.check_drift else "dry run" if dry_run else "deploy"
    log(f"{mode.capitalize()} to {conn.url}: {len(files)} workflow file(s) from {wf_dir}")
    version = client.get_server_version()
    if version:
        log(f"n8n version: {version}")

    # 3. Plan.
    try:
        instance = client.list_workflows()
        plan = build_plan(files, instance, settings)
    except (N8nApiError, PlanError) as exc:
        error(str(exc))
        return 1
    if only is not None:
        plan.actions = [a for a in plan.actions if a.path.resolve() in only]
    print_plan(plan)
    if plan.instance_only and not args.prune and only is None:
        log("")
        warn(
            f"{len(plan.instance_only)} workflow(s) exist on the instance but not in the repo (left untouched): "
            + ", ".join(repr(wf.get("name")) for wf in plan.instance_only)
        )

    # 4. Drift guard: changes made directly in n8n that this would overwrite.
    overridden = env_bool(OVERRIDE_VAR, False, environ)
    stop_all = settings.drift_mode == "stop"
    edits, problem, history = find_manual_edits(plan, instance, raw_files, cmap, settings)
    context = "check" if args.check_drift else "plan" if dry_run else "deploy"

    # Merge request dry run: say what the branch changes, and only block on
    # drift in the workflows it changes.
    removed = [a.removed for a in plan.actions if a.removed]
    blocking = edits
    blocking_removed = removed
    changed = None
    if dry_run and not args.check_drift:
        context = "check"  # a plain dry run; becomes "plan" below when it is a merge request
    if args.changed_since and history is not None:
        shown_files = [f for f in files if only is None or f.path.resolve() in only]
        changed, rows = branch_changes(history, args.changed_since, shown_files, settings)
        if changed is None:
            warn(f"--changed-since: {args.changed_since!r} is not a known commit in this checkout; checking every workflow")
        else:
            context = "plan" if dry_run and not args.check_drift else context
            if rows:
                publish_report(render_branch_changes(rows), environ)
            blocking = [e for e in edits if e.path.resolve() in changed]
            unrelated = [e for e in edits if e.path.resolve() not in changed]
            blocking_removed = [r for r in removed if r.path.resolve() in changed]
            unrelated_removed = [r for r in removed if r.path.resolve() not in changed]
            if (unrelated or unrelated_removed) and context == "plan":
                publish_report(render_unrelated(unrelated, unrelated_removed), environ)

    if blocking or (edits and context != "plan"):
        shown = blocking if context == "plan" else edits
        publish_report(
            render_report(shown, context, overridden=overridden and context == "deploy", stop_all=stop_all), environ
        )
        if history is not None and history.shallow:
            warn(SHALLOW_HINT)
    if blocking_removed or (removed and context != "plan"):
        shown_removed = blocking_removed if context == "plan" else removed
        publish_report(
            render_removed(shown_removed, context, overridden=overridden and context == "deploy", stop_all=stop_all),
            environ,
        )
    if problem:
        if context == "deploy" and not overridden:
            error(
                problem + ". Nothing was deployed. Install git in the job image and fetch full history, "
                f"or set {OVERRIDE_VAR}=true to deploy without this check."
            )
            return 1
        warn(problem)

    if args.check_drift:
        drift = plan.has_drift(args.strict_drift)
        log("")
        if edits:
            log(f"Drift detected: {len(edits)} workflow(s) were changed directly in n8n (see above).")
        if removed:
            log(f"Drift detected: {len(removed)} workflow(s) were archived or deleted in n8n (see above).")
        if drift and len(edits) + len(removed) < sum(1 for a in plan.actions if a.kind in ("create", "update") or a.activation):
            log("Drift detected: the repo has changes that are not deployed yet.")
        if not drift:
            log("No drift: the instance matches the repo.")
        return EXIT_DRIFT if drift else 0

    if dry_run:
        if args.plan_json:
            write_plan_json(args.plan_json, plan, edits, changed)
        if args.prune:
            prune(plan, client, settings, confirm=False, dry_run=True)
        log("")
        log("Dry run: no changes were made.")
        held = len(blocking) + len(blocking_removed)
        if held and not overridden:
            error(f"{held} workflow(s) were {held_reason(len(blocking), len(blocking_removed))}; see 'What to do next' above")
            return EXIT_PROTECTED
        return 0

    protected = 0
    reason = held_reason(len(edits), len(removed))
    if (edits or removed) and not overridden:
        protected = len(edits) + len(removed)
        if stop_all:
            error(f"deploy stopped: {protected} workflow(s) were {reason}; see 'What to do next' above")
            return EXIT_PROTECTED
        drifted = {e.path for e in edits}
        for a in plan.actions:
            if a.path in drifted:
                a.kind, a.activation, a.result = "skip", None, "SKIPPED: changed directly in n8n"
            elif a.removed:
                a.kind, a.activation, a.result = "skip", None, f"SKIPPED: {a.removed.how} in n8n"

    # 5. Apply.
    execute(plan, client, settings, args.continue_on_error)
    if history is not None:
        record_deployed_commit(plan, client, instance, history, raw_files)
    failures = print_summary(plan)
    if failures:
        error(f"{failures} workflow(s) failed or were not run")
        return 1
    if args.prune:
        if prune(plan, client, settings, confirm=args.confirm_prune, dry_run=False):
            return 1
    if protected:
        error(f"{protected} workflow(s) were not deployed: {reason}; see 'What to do next' above")
        return EXIT_PROTECTED
    return 0


if __name__ == "__main__":
    sys.exit(main())

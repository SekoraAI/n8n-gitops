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

Exit codes: 0 success, 1 failure, 2 drift detected (--check-drift only).
"""

from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

from n8n_client import (  # noqa: E402
    load_dotenv,
    KNOWN_SETTINGS_KEYS,
    ConfigError,
    Connection,
    N8nApiError,
    N8nClient,
    Settings,
    api_body,
    apply_credential_map,
    content_differences,
    keep_instance_webhook_ids,
    error,
    in_scope,
    is_archived,
    load_credential_map,
    load_workflow_files,
    log,
    resolve_workflow_references,
    tag_names,
    unsupported_settings,
    warn,
    workflow_meta,
    workflow_references,
)
from validate_workflows import Allowlist, instance_hosts_from_env, validate_files  # noqa: E402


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
    source: Optional[Dict[str, Any]] = None  # file content before references were resolved
    pending_refs: List[str] = field(default_factory=list)  # repo workflows that must be created first


@dataclass
class Plan:
    actions: List[Action]
    instance_only: List[Dict[str, Any]]
    repo_names: List[str] = field(default_factory=list)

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


SKIP = object()  # marks a file filtered out by N8N_INCLUDE_TAGS/N8N_EXCLUDE_NAMES


def order_by_calls(files: List[Any]) -> List[Any]:
    """Order workflow files so sub-workflows come before the workflows that call
    them (Execute Workflow nodes). Keeps file order otherwise. Cycles keep file
    order; their references are filled in by a second pass after creation."""
    names = [wf_file.data["name"] for wf_file in files]
    deps = {wf_file.data["name"]: workflow_references(wf_file.data, names)["calls"] for wf_file in files}
    ordered: List[Any] = []
    state: Dict[str, str] = {}
    by_name = {wf_file.data["name"]: wf_file for wf_file in files}

    def visit(name: str) -> None:
        if state.get(name):
            return  # done, or in progress (a cycle)
        state[name] = "visiting"
        for dep in deps.get(name, []):
            if dep != name:
                visit(dep)
        state[name] = "done"
        ordered.append(by_name[name])

    for name in names:
        visit(name)
    return ordered


def build_plan(files: List[Any], instance: List[Dict[str, Any]], settings: Settings) -> Plan:
    live = [wf for wf in instance if not is_archived(wf)]
    by_name: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    by_id: Dict[str, Dict[str, Any]] = {}
    for wf in live:
        by_name[wf.get("name", "")].append(wf)
        by_id[str(wf.get("id"))] = wf

    files = order_by_calls(files)
    repo_names = [wf_file.data["name"] for wf_file in files]

    # 1. Match each file to an instance workflow.
    matches: List[Any] = []  # (wf_file, match or None, note) ; None entries are skipped files
    problems = []
    for wf_file in files:
        wf = wf_file.data
        name = wf["name"]
        if not in_scope(name, wf.get("tags") or [], settings):
            matches.append((wf_file, None, SKIP))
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
        else:
            wf_id = workflow_meta(wf).get("id")
            if wf_id is not None:
                match = by_id.get(str(wf_id))
                if match is None:
                    note = f"id {wf_id} not found on the instance; will create"
        matches.append((wf_file, match, note))
    if problems:
        raise PlanError("\n".join(problems))

    # Repo workflow name -> instance id, for sub-workflow and error-workflow references.
    name_to_id = {wf_file.data["name"]: str(match.get("id")) for wf_file, match, _ in matches if match}

    # 2. Compare.
    actions: List[Action] = []
    matched_ids = set()
    for wf_file, match, note in matches:
        source = wf_file.data
        name = source["name"]
        if note is SKIP:
            actions.append(Action(wf_file.path, name, "skip", source, note="filtered by N8N_INCLUDE_TAGS/N8N_EXCLUDE_NAMES"))
            continue
        if match is not None:
            source = keep_instance_webhook_ids(source, match)
        wf, pending = resolve_workflow_references(source, name_to_id, repo_names)
        if pending:
            ref_note = "references workflow(s) created in this run: " + ", ".join(pending)
            note = f"{note}; {ref_note}" if note else ref_note
        want_active = desired_active(wf, settings.activate)
        if match is None:
            activation = "activate" if want_active else None
            actions.append(
                Action(wf_file.path, name, "create", wf, activation=activation, note=note, source=source, pending_refs=pending)
            )
            continue
        match_id = str(match.get("id"))
        matched_ids.add(match_id)
        diffs = content_differences(wf, match)
        if pending:
            diffs = diffs + ["references"]
        ignored = unsupported_settings(wf, match)
        if ignored:
            extra = f"ignoring settings this instance does not store: {', '.join(ignored)}"
            note = f"{note}; {extra}" if note else extra
        activation = None
        if want_active is not None and want_active != bool(match.get("active")):
            activation = "activate" if want_active else "deactivate"
        kind = "update" if diffs else "unchanged"
        actions.append(
            Action(
                wf_file.path,
                name,
                kind,
                wf,
                target_id=match_id,
                changes=diffs,
                activation=activation,
                note=note,
                source=source,
                pending_refs=pending,
            )
        )

    instance_only = [
        wf
        for wf in live
        if str(wf.get("id")) not in matched_ids and in_scope(wf.get("name", ""), tag_names(wf), settings)
    ]
    return Plan(actions, instance_only, repo_names)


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


def _known_ids(plan: Plan) -> Dict[str, str]:
    return {a.name: a.target_id for a in plan.actions if a.target_id and a.kind != "skip"}


def _refresh_references(a: Action, plan: Plan) -> None:
    """Resolve references to workflows created earlier in this run."""
    if a.pending_refs and a.source is not None:
        a.workflow, a.pending_refs = resolve_workflow_references(a.source, _known_ids(plan), plan.repo_names)


def execute(plan: Plan, client: N8nClient, settings: Settings, continue_on_error: bool) -> None:
    _execute(plan, client, settings, continue_on_error)
    # Second pass: references that could not be resolved when the workflow was
    # sent (a cycle, such as an error workflow that calls a workflow using it).
    for a in plan.actions:
        if a.failed or not a.target_id or not a.pending_refs:
            continue
        _refresh_references(a, plan)
        if a.pending_refs:
            continue  # the referenced workflow failed or was not run
        try:
            updated = _send_with_settings_fallback(lambda body: client.update_workflow(a.target_id, body), a.workflow)
            a.result += ", references linked"
            if _needs_republish(updated):
                client.activate_workflow(a.target_id)
        except N8nApiError as exc:
            a.failed = True
            a.result += ", linking references FAILED"
            error(f"{a.path}: {exc}")
            if not continue_on_error:
                return


def _execute(plan: Plan, client: N8nClient, settings: Settings, continue_on_error: bool) -> None:
    for a in plan.actions:
        if a.kind in ("skip",):
            continue
        _refresh_references(a, plan)
        try:
            if a.kind == "create":
                created = _send_with_settings_fallback(client.create_workflow, a.workflow) or {}
                a.target_id = str(created.get("id"))
                a.result = f"created (id {a.target_id})"
                if a.source is not None:
                    # Keep the webhookIds n8n just assigned for a second-pass update.
                    a.source = keep_instance_webhook_ids(a.source, created)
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

    # Guard rails for pruning, checked before any network call.
    if args.confirm_prune and not args.prune:
        error("--confirm-prune only works together with --prune")
        return 1
    if args.prune and not settings.prune:
        error("--prune requires N8N_PRUNE=true. Pruning is off by default.")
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
    print_plan(plan)
    if plan.instance_only and not args.prune:
        log("")
        warn(
            f"{len(plan.instance_only)} workflow(s) exist on the instance but not in the repo (left untouched): "
            + ", ".join(repr(wf.get("name")) for wf in plan.instance_only)
        )

    if args.check_drift:
        drift = plan.has_drift(args.strict_drift)
        log("")
        log("Drift detected: the instance differs from the repo." if drift else "No drift: the instance matches the repo.")
        return 2 if drift else 0

    if dry_run:
        if args.prune:
            prune(plan, client, settings, confirm=False, dry_run=True)
        log("")
        log("Dry run: no changes were made.")
        return 0

    # 4. Apply.
    execute(plan, client, settings, args.continue_on_error)
    failures = print_summary(plan)
    if failures:
        error(f"{failures} workflow(s) failed or were not run")
        return 1
    if args.prune:
        if prune(plan, client, settings, confirm=args.confirm_prune, dry_run=False):
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

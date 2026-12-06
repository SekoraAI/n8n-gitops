#!/usr/bin/env python3
"""Export workflows from the source n8n instance into WORKFLOWS_DIR.

Reads N8N_SOURCE_URL / N8N_SOURCE_API_KEY (falling back to N8N_URL / N8N_API_KEY),
writes one normalized JSON file per workflow, and prints a summary.

Usage:
  python3 scripts/export_n8n.py [--output-dir DIR] [--dry-run] [--prune-stale] [--merge]

  --dry-run      show what would change; write nothing
  --prune-stale  delete repo files whose workflow (by _n8n_gitops.id) was archived
                 or deleted on the source instance. A file without an id is only
                 deleted when n8n has an archived workflow with its name and no
                 other workflow with that name.
  --merge        don't overwrite repo files with the n8n version. Instead, merge
                 only what was changed directly in n8n into them, keeping the
                 repo's own changes (including ones not deployed yet). Needs the
                 files to be in a Git checkout. Conflicts keep the repo's value
                 and are listed. Use it on a feature branch, or on the default
                 branch after a deploy stopped because of changes made in n8n.
  --report FILE  with --merge, also write the Markdown report to FILE
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

from n8n_client import (  # noqa: E402
    load_dotenv,
    ConfigError,
    Connection,
    N8nApiError,
    N8nClient,
    Settings,
    dump_workflow,
    error,
    in_scope,
    is_archived,
    load_workflow_files,
    log,
    slugify,
    tag_names,
    to_repo_format,
    warn,
    workflow_meta,
)
from validate_workflows import Allowlist, scan_secrets  # noqa: E402
from drift import inspect, render_removed_files, render_report  # noqa: E402
from git_history import GitHistory, GitUnavailable  # noqa: E402
from n8n_client import env_str, load_credential_map  # noqa: E402


def assign_filenames(workflows: List[Dict[str, Any]]) -> List[Tuple[Dict[str, Any], str]]:
    """Map each workflow to ``<slug>.json``. When two names produce the same slug,
    every workflow in that group gets ``-<id>`` appended, so the result does not
    depend on ordering."""
    ordered = sorted(workflows, key=lambda wf: (wf["name"], str(workflow_meta(wf).get("id", ""))))
    counts = Counter(slugify(wf["name"]) for wf in ordered)
    result = []
    used = set()
    for wf in ordered:
        slug = slugify(wf["name"])
        if counts[slug] > 1:
            wf_id = str(workflow_meta(wf).get("id", "")) or "x"
            candidate = f"{slug}-{slugify(wf_id)[:12]}"
            warn(f"workflows named {wf['name']!r} share the file slug {slug!r}; writing {candidate}.json")
            slug = candidate
        base, n = slug, 2
        while slug in used:
            slug = f"{base}-{n}"
            n += 1
        used.add(slug)
        result.append((wf, f"{slug}.json"))
    return result


def main(argv: Optional[List[str]] = None, environ: Optional[Mapping[str, str]] = None) -> int:
    if environ is None:
        load_dotenv()  # local runs: read .env; real environment variables win
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--output-dir", help="directory to write to (default: $WORKFLOWS_DIR)")
    parser.add_argument("--dry-run", action="store_true", help="show changes without writing files")
    parser.add_argument("--prune-stale", action="store_true", help="delete files for workflows gone from the source")
    parser.add_argument("--merge", action="store_true", help="merge changes made in n8n into the repo files")
    parser.add_argument("--report", help="with --merge: write the Markdown report to this file")
    args = parser.parse_args(argv)

    try:
        settings = Settings.from_env(environ)
        conn = Connection.from_env("source", environ)
    except ConfigError as exc:
        error(str(exc))
        return 1
    # N8N_DRY_RUN is a deploy safety switch; export never writes to n8n, so only
    # the --dry-run flag (which skips writing local files) applies here.
    dry_run = args.dry_run
    out_dir = Path(args.output_dir) if args.output_dir else settings.workflows_dir
    client = N8nClient(conn)

    history = None
    cmap = None
    if args.merge:
        try:
            history = GitHistory(out_dir if out_dir.is_dir() else Path.cwd())
        except GitUnavailable as exc:
            error(f"--merge needs the workflow files in a Git checkout with git installed: {exc}")
            return 1
        # Repo files hold the repo's credential references. When reading back from
        # the deploy target (no separate source), compare in the target's terms.
        if settings.credential_map and not env_str("N8N_SOURCE_URL", "", environ):
            try:
                cmap = load_credential_map(settings.credential_map)
            except ConfigError as exc:
                error(str(exc))
                return 1

    log(f"Exporting from {conn.url}" + (" (dry run)" if dry_run else "") + (" (merge)" if args.merge else ""))
    version = client.get_server_version()
    if version:
        log(f"n8n version: {version}")

    # Existing repo files, so renames and allowlists carry over.
    existing_by_id: Dict[str, Path] = {}
    existing_meta: Dict[str, Dict[str, Any]] = {}
    existing_files = load_workflow_files([out_dir]) if out_dir.is_dir() else []
    for wf_file in existing_files:
        meta = workflow_meta(wf_file.data or {})
        if meta.get("id"):
            existing_by_id[str(meta["id"])] = wf_file.path
            existing_meta[str(meta["id"])] = meta

    try:
        summaries = client.list_workflows()
    except N8nApiError as exc:
        error(str(exc))
        return 1

    selected: List[Dict[str, Any]] = []
    live_by_id: Dict[str, Dict[str, Any]] = {}
    skipped = 0
    for summary in summaries:
        name = summary.get("name", "")
        if is_archived(summary):
            log(f"  skip (archived): {name}")
            skipped += 1
            continue
        if not in_scope(name, tag_names(summary), settings):
            log(f"  skip (filtered): {name}")
            skipped += 1
            continue
        try:
            full = client.get_workflow(summary["id"])
        except N8nApiError as exc:
            error(str(exc))
            return 1
        selected.append(to_repo_format(full, existing_meta.get(str(full.get("id")))))
        live_by_id[str(full.get("id"))] = full

    name_counts = Counter(wf["name"] for wf in selected)
    for name, count in name_counts.items():
        if count > 1:
            warn(
                f"{count} workflows on the source are named {name!r}. Rename them in n8n, or set N8N_MATCH_BY=id; "
                "validation fails on duplicate names when matching by name."
            )

    exported = unchanged = renamed = kept = 0
    edits = []
    written_ids = set()
    allowlist = Allowlist.load(Path(settings.secret_allowlist))
    secret_files = []
    if not dry_run:
        out_dir.mkdir(parents=True, exist_ok=True)
    for wf, filename in assign_filenames(selected):
        target = out_dir / filename
        text = dump_workflow(wf)
        wf_id = str(workflow_meta(wf).get("id", ""))
        written_ids.add(wf_id)
        old_path = existing_by_id.get(wf_id)
        if history is not None and (old_path or target.is_file()):
            # Merge mode: the repo file stays where it is and keeps its own changes.
            path = old_path or target
            ours = json.loads(path.read_text(encoding="utf-8"))
            edit = inspect(path, ours, live_by_id[wf_id], history, cmap, settings.activate == "respect-file")
            if edit is None:
                kept += 1
                continue
            edits.append(edit)
            text = dump_workflow(edit.merged)
            log(f"  merge: {path}" + (f" ({len(edit.conflicts)} conflict(s))" if edit.conflicts else ""))
            exported += 1
            if not dry_run:
                path.write_text(text, encoding="utf-8")
            findings = [f for f in scan_secrets(edit.merged) if not allowlist.allows(f, workflow_meta(edit.merged).get("allow_secrets") or [])]
            if findings:
                secret_files.append((path, findings))
            continue
        if old_path and old_path.resolve() != target.resolve():
            log(f"  rename: {old_path} -> {target}")
            renamed += 1
            if not dry_run:
                old_path.unlink()
        if target.is_file() and target.read_text(encoding="utf-8") == text:
            unchanged += 1
        else:
            log(f"  {'new' if not target.exists() else 'update'}: {target}")
            exported += 1
            if not dry_run:
                target.write_text(text, encoding="utf-8")
        findings = [f for f in scan_secrets(wf) if not allowlist.allows(f, workflow_meta(wf).get("allow_secrets") or [])]
        if findings:
            secret_files.append((target, findings))

    # Files whose workflow was archived or deleted in n8n. A file without an id
    # counts only when n8n has an archived workflow with its name and no other.
    archived_ids = {str(wf.get("id")) for wf in summaries if is_archived(wf)}
    archived_names = {wf.get("name") for wf in summaries if is_archived(wf)}
    live_names = {wf.get("name") for wf in summaries if not is_archived(wf)}
    live_ids = {str(wf.get("id")) for wf in summaries if not is_archived(wf)}
    stale = []
    gone = []  # (name, path, "archived" | "deleted")
    for wf_file in existing_files:
        meta = workflow_meta(wf_file.data or {})
        wf_id = str(meta.get("id", ""))
        data = wf_file.data or {}
        name = str(data.get("name", ""))
        if not in_scope(name, data.get("tags") or [], settings):
            continue
        if wf_id and wf_id not in written_ids:
            how = "archived" if wf_id in archived_ids else "no longer selected by the filters" if wf_id in live_ids else "deleted"
        elif not wf_id and settings.match_by == "name" and name in archived_names and name not in live_names:
            how = "archived"
        else:
            continue
        stale.append(wf_file.path)
        gone.append((name, wf_file.path, how))
    for name, path, how in gone:
        if args.prune_stale:
            log(f"  remove ({how} in n8n; no longer on source): {path}")
            if not dry_run:
                path.unlink()
        else:
            log(f"  stale ({how} in n8n; no longer on source, kept; use --prune-stale to remove): {path}")

    for path, findings in secret_files:
        for f in findings:
            warn(f"{path}: possible secret ({f.rule}) at {f.location} [{f.fingerprint}]")
    if secret_files:
        warn(
            f"{len(secret_files)} exported file(s) contain possible secrets. Review them before committing; "
            "validation will fail until they are removed or allowlisted."
        )

    parts = [render_report(edits, "sync")] if edits else []
    if args.merge and args.prune_stale and gone:
        parts.append(render_removed_files(gone))
    if parts:
        report = "\n\n".join(parts)
        log("")
        for line in report.splitlines():
            log(line)
        if args.report:
            Path(args.report).write_text(report + "\n", encoding="utf-8")
    elif args.merge:
        log("No changes made directly in n8n are missing from the repo files.")
    if args.merge and kept:
        log(f"  {kept} file(s) kept as they are: n8n runs a version that is already in Git.")

    log(
        f"Summary: {exported} exported, {unchanged} unchanged, {renamed} renamed, {skipped} skipped, "
        f"{len(stale)} stale{' (removed)' if args.prune_stale and stale else ''}"
        + (" — dry run, nothing written" if dry_run else "")
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

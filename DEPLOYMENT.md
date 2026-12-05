# Deploying, and what to do when n8n and Git disagree

This guide covers the normal path from a change to a running workflow, and the
situations where someone changed a workflow directly in n8n. Setup is in the
[README](README.md) and [docs/getting-started.md](docs/getting-started.md).

## How it works in one minute

- **Git is the source of truth.** The `deploy` job makes n8n match the files on
  the default branch.
- **A deploy never overwrites a change made directly in n8n without asking.**
  Before it writes anything, it compares each workflow it would change with the
  Git history of that workflow's file:

  | What n8n is running | Meaning | What happens |
  |---|---|---|
  | The same as the file | Nothing to do | Skipped |
  | An earlier committed version | n8n is behind; nothing would be lost | Deployed |
  | Something never committed | Someone changed it in n8n | **Deploy stops**, explains, nothing is written |
  | A change the file already includes | It was brought into Git already | Deployed |

- **Changes made in n8n are brought into Git by merging, not by copying.**
  `export_n8n.py --merge` (used by the `import` job) takes only what was changed
  in n8n and merges it into the repo files. Changes already in Git stay, even
  ones that are not deployed yet. It merges per node and per parameter, so a fix
  to one node and a Git change to another node don't clash.
- **The same check runs on merge requests.** The `plan` job fails when the
  branch is missing a change made in n8n, so you find out before merging.

Exit codes of `deploy_n8n.py`: `0` done, `1` error, `2` drift found
(`--check-drift`), `3` stopped to protect changes made in n8n.

## Happy path

### Change a workflow in the JSON (by hand or with an AI tool)

1. Start from an up-to-date default branch and create a branch:
   ```sh
   git switch main && git pull
   git switch -c change-order-sync
   ```
2. Optional but recommended: bring in anything changed in n8n since the last
   deploy, so you start from what is really running:
   ```sh
   python3 scripts/export_n8n.py --merge     # needs N8N_URL / N8N_API_KEY in .env
   ```
3. Edit `workflows/*.json`. Check locally:
   ```sh
   python3 scripts/validate_workflows.py
   python3 scripts/deploy_n8n.py --dry-run   # optional: see the plan
   ```
4. Commit, push, open a merge request. `validate` and `plan` run.
5. Merge. `deploy` applies the change. The job log ends with a summary
   (`updated`, `unchanged`, ...).

### Change a workflow in the n8n UI (on purpose)

Sometimes the editor is the easiest place to make a change. That's fine, as long
as it goes through Git before the next deploy:

1. Make the change in n8n and save it.
2. Run the `import` job:
   - GitLab: *Build → Pipelines → Run pipeline* on the default branch, then ▶ on `import`.
   - GitHub: *Actions → n8n → Run workflow*, job `import`.

   It opens a merge request with just that change.
3. Review and merge it. The deploy that follows changes nothing, because n8n
   already runs that version.

If you work on a separate dev instance and deploy to production, see
[docs/multi-environment.md](docs/multi-environment.md). The same rules apply to
each environment.

### Recommended settings for client work

- Give `plan` a key (`N8N_PLAN_API_KEY`) that can read the production instance,
  so merge requests are checked against what is really running. Reading is
  enough. See [docs/configuration.md](docs/configuration.md#merge-request-dry-runs).
- Schedule a nightly drift check (`N8N_JOB=drift` on GitLab, the default
  schedule on GitHub). It tells you about changes made in n8n before anyone
  tries to deploy.
- Set `GITLAB_API_TOKEN` (GitLab) or allow Actions to open pull requests
  (GitHub), so `import` opens the merge request for you.

## Drift scenarios

Every scenario below is covered by a test in `tests/test_drift.py`.

### 1. Urgent fix in n8n, then an unrelated change is merged

*Someone fixed workflow A in n8n. Later a change to workflow B is merged.*

**What you see:** the `deploy` job fails with
`Deploy stopped: 1 workflow(s) were changed directly in n8n`. Nothing was
deployed, B included. The log (and on GitHub, the run summary) shows:

```
### 'Order sync' (workflows/order-sync.json, n8n id 42, last saved in n8n 2026-12-04 21:13 UTC)

Changed in n8n, compared with the version from commit 1a2b3c4d (2026-12-01, Sam: 'Add retry'):

~ node 'HTTP Request' changed:
    parameters.url: "https://api.example.com/v1" → "https://api.example.com/v2"
+ node 'Wait' added (n8n-nodes-base.wait)
+ connection HTTP Request → Wait
```

followed by **What to do next**.

**Resolve:**
1. Run the `import` job (see above). It merges the fix into the files on the
   default branch and opens a merge request containing only that fix. B's
   change, which is on the default branch but not deployed, is kept.
2. Review the merge request. If anything is unclear, ask whoever made the fix.
3. Merge it. The deploy runs again and deploys both the fix (unchanged, n8n
   already has it) and B's change.

No access to the `import` job? Do it locally:
```sh
git switch main && git pull && git switch -c bring-in-n8n-fix
python3 scripts/export_n8n.py --merge
git commit -am "Bring in fix made in n8n" && git push -u origin HEAD
```

### 2. Fix in n8n while a merge request is open

*A developer branched, edited workflow A and opened a merge request. Meanwhile
the client changed A in n8n.*

**What you see:** the merge request's `plan` job fails with
`This merge request is missing 1 change(s) made directly in n8n`, showing the
client's change.

**Resolve on the same branch (recommended):**
```sh
python3 scripts/export_n8n.py --merge     # on the feature branch
git diff                                  # check: your changes + the client's
git commit -am "Bring in the client's change from n8n" && git push
```
The pipeline runs again and `plan` passes. Merge as usual.

**Alternative:** bring the change into the default branch first (scenario 1's
steps), then update your branch from it (`git rebase main` or `git merge main`).
That's useful when the n8n change should ship on its own, before your work.

### 3. Both sides changed the same thing (conflict)

*Git and n8n changed the same parameter (or n8n deleted a node that Git
changed).*

**What you see:** the report lists the conflict:

```
**Both sides changed the same thing.** A person has to choose:

- node 'Set' > parameters.values.string[0].value: repo "dev" / n8n "client"
```

`export_n8n.py --merge` merges everything else and, at each conflict, keeps the
repo's value. It prints `merge: workflows/a.json (1 conflict(s))`.

**Resolve:**
1. Decide which value is right, with whoever made the change in n8n.
2. If n8n's value should win, edit the file by hand. Otherwise leave it.
3. Commit. The merge wrote `"_n8n_gitops": {"merged_n8n_version": "…"}` into
   the file, which records that this n8n version was reviewed. The check then
   passes, and the deploy puts the chosen value live.

If someone edits the workflow in n8n again, that's a new version and the check
runs again.

### 4. The deploy and the n8n fix touch the same workflow in different places

*The merged commit changes node X of workflow A; the n8n fix changed node Y.*

**What you see:** the deploy stops. The report shows both lists ("Changed in
n8n" and "This deploy also changes this workflow") and says
`The two sets of changes don't overlap, so they can be merged automatically.`

**Resolve:** as in scenario 1. The import merge request contains the combined
workflow.

### 5. Someone turned a workflow off in n8n

**What you see:** `workflow turned OFF (deactivated)` in the report. Turning a
workflow off is often an emergency stop, so the deploy won't turn it back on
by itself. (This applies with the default `N8N_ACTIVATE=respect-file`.)

**Resolve:**
- To keep it off: run `import` (it sets `"active": false` in the file), merge.
- To turn it back on: once the cause is fixed, deploy once with the override
  (scenario 6).

The same report can appear if an earlier deploy failed to activate the
workflow, for example because of a missing credential. Fix the cause, then
deploy with the override.

### 6. The change in n8n should be thrown away

*It was a test, or it's wrong.*

**Resolve:** deploy once with `N8N_OVERWRITE_DRIFT=true`:
- GitLab: *Build → Pipelines → Run pipeline* on the default branch with the
  variables `N8N_JOB=deploy` and `N8N_OVERWRITE_DRIFT=true`.
- GitHub: *Actions → n8n → Run workflow*, job `deploy`, tick *overwrite changes
  made directly in n8n*.
- Locally: `N8N_OVERWRITE_DRIFT=true python3 scripts/deploy_n8n.py`.

The log still lists what is being overwritten. On n8n versions with workflow
history, the overwritten version can be restored from there.

Don't set `N8N_OVERWRITE_DRIFT` as a permanent CI/CD variable: it turns the
protection off.

### 7. A new workflow was created in n8n

The deploy never touches workflows that aren't in the repo (the log lists them
as "exist on the instance but not in the repo"), so nothing is at risk.
To manage it in Git, run `import`. It adds the new file.

### 8. A workflow with the same name was created in n8n before the repo file

*Someone built "Lead intake" in the UI; a developer also added
`workflows/lead-intake.json`.*

**What you see:** `This workflow exists in n8n, but no version of it was ever
committed to Git, so there is nothing to merge from.`

**Resolve, depending on which one is right:**
- **The n8n one:** export it and replace the file:
  `python3 scripts/export_n8n.py --output-dir /tmp/n8n-export`, then copy the
  matching file over yours and commit.
- **The repo one:** deploy with the override (scenario 6).
- **Both should exist:** rename one of them.

### 9. A workflow was deleted or archived in n8n

The deploy sees no workflow to protect and creates it again from the file.
If it should be gone, delete the file in a merge request. (Use `prune` to clean
up the other way round: workflows in n8n that aren't in the repo.)

### 10. The check can't read Git history

**What you see:** `cannot read Git history to protect changes made directly in
n8n: git is not installed …`, and nothing is deployed. Or a warning that the
checkout is a shallow clone.

**Resolve:** the jobs in `.gitlab-ci.yml` and `.github/workflows/n8n.yml`
already install git and fetch full history (`GIT_DEPTH: "0"`, `fetch-depth: 0`).
If you changed the image, or the runner can't install packages, use an image
that has git. Running the scripts from a folder that is not a Git checkout at
all skips the check with a warning.

## Reference

| | |
|---|---|
| `N8N_OVERWRITE_DRIFT=true` | Deploy even if it overwrites changes made in n8n. One-off use only. |
| `export_n8n.py --merge` | Merge changes made in n8n into the repo files, keeping the repo's changes. `--report FILE` also writes the Markdown report. |
| `deploy_n8n.py --dry-run` | What `plan` runs. Exits 3 when the branch is missing a change made in n8n. |
| `deploy_n8n.py --check-drift` | What the drift check runs. Exits 2 when n8n and the repo differ, and explains changes made in n8n. |
| `_n8n_gitops.merged_n8n_version` | Written by `--merge`: the n8n version this file was merged with. |

**How the check decides.** For each workflow the deploy would change, it reads
up to 100 earlier versions of its file from Git. If n8n runs one of them,
nothing is lost by deploying. If not, the closest version is taken as the one
n8n was edited from. The n8n changes are merged into the file from that
version. If the merge would change the file, the repo is missing something and
the deploy stops. When two versions are equally close, the older one is
chosen. If that guess is wrong, the worst outcome is an extra conflict for a
person to settle, never a silent loss.

**Limits.**
- Only workflow content and on/off state are protected. Tags and settings that
  the repo file doesn't set are not compared.
- With a credential map, a credential reference added in n8n is copied into
  the file as-is (the report says so). Check that it refers to the repo-side
  credential.
- The check needs the workflow files' Git history in the job, which the
  provided CI files set up.

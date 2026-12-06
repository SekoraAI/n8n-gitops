# Deploying, and what to do when n8n and Git disagree

This guide covers the normal path from a change to a running workflow, and the
situations where someone changed a workflow directly in n8n ("drift"). Setup is
in the [README](README.md) and [docs/getting-started.md](docs/getting-started.md).

## How it works in one minute

- **Git is the source of truth.** The `deploy` job makes n8n match the files on
  the default branch.
- **A deploy never overwrites a change made directly in n8n.** Each deploy
  records the commit it deployed on the workflow, as an n8n tag
  `gitops:<commit>`. Before the next deploy writes anything, it compares each
  workflow it would change with that commit's version of the file:

  | What n8n is running | Meaning | What happens |
  |---|---|---|
  | The same as the file | Nothing to do | Unchanged |
  | The version that was deployed | n8n is behind; nothing would be lost | Deployed |
  | Something else | Someone changed it in n8n | **That workflow is skipped** |
  | A change the file already includes | It was brought into Git already | Deployed |

- **A deploy never brings back a workflow someone archived or deleted in n8n.**
  The file is still in Git, but the workflow is skipped and its job fails until
  someone decides: remove the file, or restore the workflow
  ([scenario 11](#11-a-workflow-was-deleted-or-archived-in-n8n)).
- **One drifted workflow doesn't hold up the others.** Every workflow gets its
  own job. The job of a workflow that was changed in n8n fails (exit code 3)
  with a report: which workflow, when n8n last saved it, what changed, and what
  to do. The other workflows are deployed in their own jobs.
- **Changes made in n8n come into Git through their own merge request.** The
  `import` job merges only what was changed in n8n into the files on the default
  branch. Changes already in Git stay, even ones not deployed yet. It merges per
  node and per parameter, so a fix to one node and a Git change to another
  don't clash.
- **A developer's merge request shows only the developer's changes.** The `plan`
  job prints them in plain terms. It fails only when a workflow that merge
  request changes was also changed in n8n. The fix is to import that change
  into the default branch first, then update the branch.

Exit codes of `deploy_n8n.py`: `0` done, `1` error, `2` drift found
(`--check-drift`), `3` one or more workflows were not deployed, to protect
changes made in n8n (edited, archived or deleted there).

## One job per workflow

`plan` and `deploy` each begin with a `prepare` job. It does a dry run against
n8n, prints a table of the workflows involved, and creates one job for each:

```
Jobs for this deploy:
  WORKFLOW        ACTION  STATUS
  Order sync      update  ready
  Invoice export  update  changed directly in n8n: its job fails and nothing is overwritten
```

- **Merge requests:** one `plan: <workflow>` job for each workflow the merge
  request changes. You see at a glance which workflows are fine to merge.
- **Default branch:** one `deploy: <workflow>` job for each workflow that needs
  deploying, run one after the other. Workflows that are already up to date get
  no job.
- On GitLab the jobs are in a child pipeline (click the `plan` or `deploy` job,
  or expand *Downstream* in the pipeline view). On GitHub they are listed under
  the run, and `plan` / `deploy` are the single overall results to use as
  required checks.

One job covers everything, as in earlier versions, when:

- there is nothing to do, or no plan key is set;
- more workflows are involved than `N8N_MAX_WORKFLOW_JOBS` (default `20`; set
  `0` to always use one job);
- `N8N_DRIFT_MODE=stop` is set.

**Deploying by hand (GitLab).** Set the CI/CD variable `N8N_DEPLOY_WHEN=manual`.
The deploy jobs then wait for you to press ▶: one per workflow, plus
`deploy: all N workflows without conflicts`, which deploys every workflow that
was not changed in n8n in one go. Jobs you don't press stay undeployed until
the next deploy. On GitHub, add *Required reviewers* to the environment
instead: each workflow's job then waits for approval, and several can be
approved at once.

## Happy path

### Change a workflow in the JSON (by hand or with an AI tool)

1. Start from an up-to-date default branch and create a branch:
   ```sh
   git switch main && git pull
   git switch -c change-order-sync
   ```
2. Edit `workflows/*.json`. Check locally:
   ```sh
   python3 scripts/validate_workflows.py
   python3 scripts/deploy_n8n.py --dry-run --changed-since main   # optional
   ```
3. Commit, push, open a merge request. `validate` and `plan` run. `plan` prints
   **What this merge request changes**, for example:
   ```
   ### 'Order sync' (workflows/order-sync.json)

   ~ node 'HTTP Request' changed:
       parameters.options.timeout: 10000 → 30000
   + node 'Wait' added (n8n-nodes-base.wait)
   + connection HTTP Request → Wait
   ```
4. Merge. `deploy` applies the change in a job named after the workflow. The
   job log ends with a summary (`updated`, `unchanged`, ...).

### Change a workflow in the n8n UI (on purpose)

Sometimes the editor is the easiest place to make a change. That's fine, as long
as it goes through Git:

1. Make the change in n8n and save it.
2. Run the `import` job:
   - GitLab: *Build → Pipelines*, press ▶ on `import` in the newest pipeline of the
     default branch (or *Run pipeline* to start one).
   - GitHub: *Actions → n8n → Run workflow*, job `import`.

   It opens a merge request with just that change, described in plain terms.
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
- Let the deploy key create tags and set the tags of a workflow, so it can
  record the deployed commit. On n8n versions with API key scopes: `tag:list`,
  `tag:create`, `tag:update`, `tag:delete`, `workflowTags:update`. Check the
  first deploy's log: if the key isn't allowed to (seen with the key of a
  non-owner user), the deploy says so and falls back to Git history.

### Workflows that people edit in n8n a lot

The tool guarantees that nothing is overwritten. It can't stop a workflow from
changing again while you work. For a workflow under active editing in n8n:

- Agree a change freeze, or a deploy window when nobody is editing.
- Run `import` just before the window and merge its merge request. One import
  picks up every edit made so far.
- Then merge and deploy. For a fixed time, use a scheduled pipeline with
  `N8N_JOB=deploy` (GitLab) or `N8N_SCHEDULE_JOB=deploy` (GitHub).

## Drift scenarios

Every scenario below is covered by a test in `tests/test_drift.py`.

### 1. Urgent fix in n8n, then an unrelated change is merged

*Someone fixed workflow A in n8n. Later a change to workflow B is merged.*

**What you see:** the job `deploy: B` passes and B is deployed. The job
`deploy: A` fails with `1 workflow(s) not deployed: they were changed directly
in n8n`, and A is left alone. Its log (and on GitHub, the run summary) shows:

```
### 'Order sync' (workflows/order-sync.json, n8n id 42, last saved in n8n 2026-12-04 21:13 UTC)

Changed in n8n since it was deployed from commit 1a2b3c4d (2026-12-01, Sam: 'Add retry'):

~ node 'HTTP Request' changed:
    parameters.url: "https://api.example.com/v1" → "https://api.example.com/v2"
+ node 'Wait' added (n8n-nodes-base.wait)
+ connection HTTP Request → Wait
```

followed by **What to do next**.

**Resolve:**
1. Run the `import` job (see above). It opens a merge request containing only
   that fix.
2. Review the merge request. If anything is unclear, ask whoever made the fix.
3. Merge it. The deploy runs again and passes.

No access to the `import` job? Do it locally:
```sh
git switch main && git pull && git switch -c bring-in-n8n-fix
python3 scripts/export_n8n.py --merge
git commit -am "Bring in fix made in n8n" && git push -u origin HEAD
```

### 2. Fix in n8n while a merge request for the same workflow is open

*A developer branched, edited workflow A and opened a merge request. Meanwhile
the client changed A in n8n.*

**What you see:** the merge request's `plan` job fails with
`This merge request changes 1 workflow(s) that were also changed directly in n8n`,
and shows the client's change.

**Resolve:**
1. Run the `import` job. The client's change gets its own merge request against
   the default branch.
2. Review and merge that one.
3. Update the developer's branch from the default branch:
   ```sh
   git fetch && git rebase origin/main     # or: git merge origin/main
   git push --force-with-lease             # after a rebase
   ```
   The pipeline runs again and `plan` passes.

The developer's merge request now shows only the developer's changes, because
the client's change is already on the default branch. That holds when someone
looks at the merge request months later, too.

Git merges the two versions of the file as text. Changes to different nodes
merge cleanly. If Git reports a conflict, both sides edited neighbouring lines:
resolve it as usual, or see scenario 3.

### 3. A merge request is open, and a *different* workflow was changed in n8n

**What you see:** `plan` passes, with a note:
`1 other workflow(s) were changed directly in n8n … This merge request doesn't
change them, so it isn't blocked.`

**Resolve:** nothing for this merge request. Merge it; its workflows deploy.
Someone should still run `import` for the other workflow (scenario 1).

### 4. Both sides changed the same thing (conflict)

*Git and n8n changed the same parameter (or n8n deleted a node that Git
changed).*

**What you see:** the report lists the conflict:

```
**Both sides changed the same thing.** A person has to choose:

- node 'Set' > parameters.values.string[0].value: repo "dev" / n8n "client"
```

The import merges everything else and, at each conflict, keeps the repo's
value. Its merge request lists the conflicts in the description.

**Resolve:**
1. Decide which value is right, with whoever made the change in n8n.
2. If n8n's value should win, edit the file in the import merge request.
   Otherwise leave it.
3. Merge. The import wrote `"_n8n_gitops": {"merged_n8n_version": "…"}` into
   the file, which records that this n8n version was reviewed. The deploy then
   puts the chosen value live.

If someone edits the workflow in n8n again, that's a new version and the check
runs again.

### 5. The deploy and the n8n fix touch the same workflow in different places

*A merged commit changes node X of workflow A; the n8n fix changed node Y.*

**What you see:** A is skipped. The report shows both lists ("Changed in n8n"
and "This deploy also changes this workflow") and says
`The two sets of changes don't overlap, so they can be merged automatically.`

**Resolve:** as in scenario 1. The import merge request contains the combined
workflow.

### 6. Someone turned a workflow off in n8n

**What you see:** `workflow turned OFF (deactivated)` in the report. Turning a
workflow off is often an emergency stop, so the deploy won't turn it back on
by itself. (This applies with the default `N8N_ACTIVATE=respect-file`.)

**Resolve:**
- To keep it off: run `import` (it sets `"active": false` in the file), merge.
- To turn it back on: once the cause is fixed, deploy once with the override
  (scenario 7).

The same report can appear if an earlier deploy failed to activate the
workflow, for example because of a missing credential. Fix the cause, then
deploy with the override.

### 7. The change in n8n should be thrown away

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

### 8. A change spans several workflows and one of them drifted

*A merge changes a parent workflow and its sub-workflow together. The
sub-workflow was changed in n8n.*

**What you see:** by default the parent's job deploys it and the sub-workflow's
job fails, so the change is live only in part until the import is merged.

**Resolve:** import and merge as in scenario 1; the next deploy completes the
change. If a half-applied change is not acceptable for your workflows, set
`N8N_DRIFT_MODE=stop`: one job then deploys everything, and any drift stops the
whole deploy before anything is written.

### 9. A new workflow was created in n8n

The deploy never touches workflows that aren't in the repo (the log lists them
as "exist on the instance but not in the repo"), so nothing is at risk.
To manage it in Git, run `import`. It adds the new file.

### 10. A workflow with the same name was created in n8n before the repo file

*Someone built "Lead intake" in the UI; a developer also added
`workflows/lead-intake.json`.*

**What you see:** `This workflow exists in n8n, but no version of it was ever
committed to Git, so there is nothing to merge from.`

**Resolve, depending on which one is right:**
- **The n8n one:** export it and replace the file:
  `python3 scripts/export_n8n.py --output-dir /tmp/n8n-export`, then copy the
  matching file over yours and commit.
- **The repo one:** deploy with the override (scenario 7).
- **Both should exist:** rename one of them.

### 11. A workflow was deleted or archived in n8n

*A client archives "Old report" in n8n. Its file is still in Git.*

**What you see:** the deploy does not create it again. Its job fails:

```
## 1 workflow(s) not deployed: they were archived or deleted in n8n

### 'Old report' (workflows/old-report.json)

Archived in n8n (n8n id 57, last changed 2026-12-05 09:30 UTC).
```

Every other workflow is deployed as usual. A merge request is blocked only
when it changes that workflow.

**Resolve.** Ask whoever removed it, then do one of these:
- **It should stay removed:** run `import`. Its merge request removes the file.
  Or delete the file yourself in a merge request.
- **It was archived by mistake:** in n8n, open the archived workflow and choose
  *Unarchive*. Archiving also turned it off, so turn it on again if it was on.
  The next deploy treats it like any other workflow.
- **It should be created again from Git:** run the deploy once with the
  override (scenario 7). That creates a new workflow; an archived one stays in
  n8n's archive.

**How the deploy knows.** An archived workflow is still listed by n8n, so that
case is certain. The file is linked to it by `_n8n_gitops.id`, or by name when
matching by name. A deleted workflow leaves nothing behind in n8n. The deploy
reports it only when the file carries the id of the workflow it was imported
from (`_n8n_gitops.id`), that id is gone, and the ids of other files do exist
on this n8n. So:

- A file written by hand and never imported has no id. If its workflow is
  deleted permanently in n8n, the deploy creates it again. n8n makes you
  archive before deleting, and the archived state is caught, so there is a
  warning before it gets that far. Running `import` after the first deploy
  writes the ids into the files and closes the gap.
- Files whose ids come from another n8n (staging to production, a fresh
  instance) are created as usual. Nothing there looks deleted.

**Renamed in n8n.** When matching by name, a file whose name is no longer found
is matched by its `_n8n_gitops.id` instead. A rename made in n8n is then
reported as a change made in n8n (scenario 1), not deployed as a second
workflow under the old name.

(Use `prune` to clean up the other way round: workflows in n8n that aren't in
the repo.)

### 12. The check can't read Git history, or can't write the tag

**`cannot read Git history to protect changes made directly in n8n`**: nothing
is deployed. The jobs in `.gitlab-ci.yml` and `.github/workflows/n8n.yml`
already install git and fetch full history (`GIT_DEPTH: "0"`, `fetch-depth: 0`).
If you changed the image, or the runner can't install packages, use an image
that has git. Running the scripts from a folder that is not a Git checkout at
all skips the check with a warning.

**`could not record the deployed commit as an n8n tag`**: the deploy worked.
The API key may not create tags or set a workflow's tags (see "Recommended
settings"). No tag is left behind. Without the tag, the check compares n8n with
the file's Git history instead. That still
protects changes made in n8n, but it can report a conflict that isn't real
when the same value was changed more than once.

## Reference

| | |
|---|---|
| `N8N_DRIFT_MODE` | `skip` (default): skip workflows changed in n8n, deploy the rest. `stop`: deploy nothing when any workflow has drift. |
| `N8N_OVERWRITE_DRIFT=true` | Deploy even if it overwrites changes made in n8n, or creates a workflow again that was archived or deleted there. One-off use only. |
| `N8N_MAX_WORKFLOW_JOBS` | Most workflows that get a job of their own (default `20`). Above it, or with `0`, one job covers everything. |
| `N8N_DEPLOY_WHEN=manual` | GitLab: deploy jobs wait for ▶, with one extra job for every workflow without a conflict. |
| `ci_jobs.py plan` / `deploy` | What the `prepare` jobs run. Does a dry run and writes the per-workflow jobs (GitLab: a child pipeline file; GitHub: a job matrix). |
| `export_n8n.py --merge` | What `import` runs. Merges changes made in n8n into the repo files, keeping the repo's changes. `--report FILE` also writes the Markdown report. |
| `deploy_n8n.py --dry-run --changed-since REF` | What `plan` runs. Prints what the branch changes compared with `REF`. Exits 3 when a workflow the branch changes was changed in n8n. |
| `deploy_n8n.py --only FILE …` | Plan or deploy only these workflow files. The per-workflow jobs pass theirs in `N8N_ONLY`. |
| `deploy_n8n.py --check-drift` | What the drift check runs. Exits 2 when n8n and the repo differ, and explains changes made in n8n. |
| `gitops:<commit>` tag in n8n | Written by the deploy: the commit each workflow was deployed from. Leave it alone. It is never written to repo files. |
| `_n8n_gitops.merged_n8n_version` | Written by `--merge`: the n8n version this file was merged with. |

**How the check decides.** For each workflow the deploy would change, it reads
the `gitops:<commit>` tag and takes that commit's version of the file as the
version that was deployed. If n8n still runs it, nothing is lost by deploying.
If not, the changes made in n8n are merged into the file from that version. If
the merge would change the file, the repo is missing something and the workflow
is skipped.

Without a tag (first deploy after upgrading, tag removed, or no tag scopes),
the check reads up to 100 earlier versions of the file from Git instead. If n8n
runs one of them, it deploys. If not, the closest version is taken as the
starting point; when two are equally close, the older one. A wrong guess there
can cause an extra conflict for a person to settle, never a silent loss.

**Limits.**
- Only workflow content, on/off state, and archiving or deleting are protected.
  Tags and settings that the repo file doesn't set are not compared.
- A workflow deleted permanently in n8n is only noticed when its file has an
  `_n8n_gitops.id` (see scenario 11).
- A tag starting with `gitops:` is reserved for the deploy.
- With a credential map, a credential reference added in n8n is copied into
  the file as-is (the report says so). Check that it refers to the repo-side
  credential.
- The check needs the workflow files' Git history in the job, which the
  provided CI files set up.

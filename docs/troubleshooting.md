# Troubleshooting

The scripts print n8n's error body verbatim. Start there.

## Configuration

**`missing required variable(s) for the destination n8n instance: N8N_URL`**
The variable is not set, or it is *protected* and the pipeline runs on an
unprotected branch. Protected variables only reach protected branches and tags.

**`plan` says "Skipped"**
Expected when `N8N_PLAN_API_KEY` is not set, and always for fork merge requests.
See [configuration.md](configuration.md#merge-request-dry-runs).

**`HTTP 401 Unauthorized`**
Wrong, expired or revoked key, or the key belongs to a different instance than
`N8N_URL`. On n8n 3.x, the API key creation response shows the full key only
once.

**`HTTP 403` / `Forbidden`**
On versions with scoped API keys, the key lacks a scope. See
[getting-started.md](getting-started.md#2-create-an-n8n-api-key).

**`could not connect` / timeouts**
The runner can't reach n8n. Check DNS and firewalls from the runner host, or see
[self-hosted-runner.md](self-hosted-runner.md). Raise `N8N_HTTP_TIMEOUT` on slow
instances.

**`CERTIFICATE_VERIFY_FAILED`**
Set `N8N_CA_BUNDLE` to your CA certificate.

## Deploy

**`deploy` doesn't appear in the pipeline**
It runs only when `N8N_URL` is available to the pipeline: set the variable, and
remember that a *protected* variable is only visible on protected branches.

**`request/body must NOT have additional properties`**
Only `name`, `nodes`, `connections` and `settings` are sent, so this usually
comes from `settings`. The deploy retries automatically without unknown
settings keys and prints `n8n rejected workflow settings; retrying without
unsupported keys: ...`. Later plans show "ignoring settings this instance does
not store" for those keys and don't report them as changes.

**`N workflows on the instance are named 'X'`**
With `N8N_MATCH_BY=name`, names must be unique on the instance. Rename or
archive the duplicates in n8n, or switch to `N8N_MATCH_BY=id`. The deploy stops
before writing anything.

**`Workflow has no node to start the workflow`**
You asked to activate a workflow that has no trigger (for example, only a manual
trigger). Set `"active": false` in the file. With `N8N_ACTIVATE=always` this is
only a warning.

**Every deploy shows `update` for the same workflow**
Compare the file with a fresh export (`export_n8n.py --output-dir /tmp/x`). If
your n8n version rewrites some node field on save, re-import so the repo holds
the stored form. Please open an issue with the field name.

**`… workflow(s) not deployed: they were changed directly in n8n`** (exit code 3)
The deploy protected a change made in the n8n UI. Those workflows were skipped;
the others were deployed. Follow "What to do next" in the log, or see
[DEPLOYMENT.md](../DEPLOYMENT.md#drift-scenarios). With `N8N_DRIFT_MODE=stop`
the message is `Deploy stopped: …` and nothing is deployed.

**`This merge request changes … workflow(s) that were also changed directly in n8n`** in `plan`
Run `import`, merge its merge request, then update your branch from the default
branch. See [DEPLOYMENT.md](../DEPLOYMENT.md#2-fix-in-n8n-while-a-merge-request-for-the-same-workflow-is-open).

**`could not record the deployed commit as an n8n tag`**
The deploy worked. The API key may not create tags or set a workflow's tags.
On n8n versions with API key scopes, add `tag:list`, `tag:create`,
`tag:update`, `tag:delete` and `workflowTags:update`. If the key belongs to a
non-owner user and n8n doesn't offer those, nothing else is needed: the check
uses Git history instead. See
[DEPLOYMENT.md](../DEPLOYMENT.md#12-the-check-cant-read-git-history-or-cant-write-the-tag).

**The `plan` or `deploy` job failed, but its log is empty**
They start a child pipeline with one job per workflow. Click the job (or expand
*Downstream* in the pipeline view) and open the failed workflow's job.

**`plan` or `deploy` fails with `downstream pipeline can not be created`**
The generated jobs include `.gitlab/n8n-base.yml`. Make sure that file is in
your copy, next to `.gitlab-ci.yml`.

**`cannot read Git history to protect changes made directly in n8n`**
The job image has no git, or the checkout is shallow. See
[DEPLOYMENT.md](../DEPLOYMENT.md#12-the-check-cant-read-git-history-or-cant-write-the-tag).

**`workflow(s) not deployed: they were archived or deleted in n8n`**
The file is in Git, but someone removed the workflow in n8n, and the deploy
won't bring it back by itself. Run `import` to remove the file, or restore the
workflow in n8n. See
[DEPLOYMENT.md](../DEPLOYMENT.md#11-a-workflow-was-deleted-or-archived-in-n8n).
For a new file copied from another n8n, remove `_n8n_gitops.id` from it.

**A workflow edited in the UI was overwritten**
Only possible with `N8N_OVERWRITE_DRIFT=true`, or from a folder that is not a
Git checkout. Recover the previous version from n8n's workflow history (where
available), then run `import`.

**`re-published` in the result**
On n8n versions with draft and published workflow versions, an update to an
active workflow left the old version running, so the deploy re-activated it to
publish the new one. No action needed.

## Prune

**`this n8n version has no archive endpoint in its public API`**
Older versions (tested: 1.64.0) can't archive through the API. Set
`N8N_PRUNE_MODE=delete` to delete permanently instead, or remove workflows by hand.
The job re-activates any workflow it had deactivated before the archive failed.

## Import

**`Insufficient permissions to set pipeline variables`**
New GitLab projects don't allow pipeline variables. You don't need them for
one-off runs: *Run pipeline* without variables and press ▶ on `import` or
`drift-check`. For schedules that set `N8N_JOB`, raise *Settings → CI/CD →
Variables → Minimum role to use pipeline variables* to the schedule owner's role.

**`import` artifact is empty / "dry run, nothing written"**
Older versions of this template applied `N8N_DRY_RUN` to the export too. Update
`scripts/export_n8n.py`; `N8N_DRY_RUN` now only affects deploys.

**`import` doesn't open a merge request**
`GITLAB_API_TOKEN` isn't set, or isn't available (protected variable on an
unprotected ref). Without it, the files are in the job artifacts. With it, check
the token has the `api` scope and the Developer role.

**`HTTP 403` from GitLab when opening the merge request**
The project access token role is too low, or the default branch protection
doesn't allow the token's role to create branches.

**`possible secret` warnings after export**
Look at the reported location in the file. If the secret is real, move it into
an n8n credential, re-export, and **rotate the secret** if it was ever pushed.
If it's a false positive, add its fingerprint to `.n8n-gitops-allowlist`.

## n8n version notes (from smoke testing)

| Finding | 1.64.0 | 3.4.3 |
|---|---|---|
| `/rest/settings` exposes `versionCli` without login (version shown in logs) | yes | no |
| `POST /api/v1/workflows/{id}/archive` | 404 | works |
| Unknown `settings` keys rejected on create/update | yes | yes |
| PUT to an active workflow publishes immediately | n/a | yes (`activeVersionId == versionId`) |
| Workflow objects include `nodeGroups`, `activeVersion`, `description` | no | yes (not stored in repo files in v1) |
| API key creation response | `apiKey` | full key only in `rawApiKey`; `apiKey` is masked |

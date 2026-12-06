# Configuration reference

Everything is configured with environment variables. In GitLab, set them as
CI/CD variables (*Settings → CI/CD → Variables*). In GitHub, set settings as
repository variables and keys as secrets; see
[github-actions.md](github-actions.md#3-add-variables-and-secrets). Never commit them.

Locally, either export them in your shell or put them in a `.env` file
(`cp .env.example .env`). The scripts read `.env` from the current directory,
or failing that the repo root, and print the names they loaded (never the
values). Variables already set in the environment win over `.env`. `.env` is
git-ignored; CI never reads it.

## Destination: where workflows are deployed

| Variable | Required | Purpose |
|---|---|---|
| `N8N_URL` | for deploy | Base URL of the n8n instance, for example `https://n8n.example.com`. Leave out `/api/v1`; the scripts strip it with a warning if you include it. |
| `N8N_API_KEY` | for deploy | n8n API key. **Masked + protected.** |

## Source: where workflows are imported from

| Variable | Required | Purpose |
|---|---|---|
| `N8N_SOURCE_URL` | no | Instance to import from. Defaults to `N8N_URL`. |
| `N8N_SOURCE_API_KEY` | no | Key for the source. Defaults to `N8N_API_KEY`. **Masked + protected.** |

## Merge request dry runs

| Variable | Required | Purpose |
|---|---|---|
| `N8N_PLAN_URL` | no | Instance the `plan` job compares against. Defaults to `N8N_URL`. |
| `N8N_PLAN_API_KEY` | no | Key for the `plan` job. **Masked, NOT protected.** Without it, `plan` prints "Skipped" and passes. |

GitLab passes **protected** variables only to pipelines that run on protected
branches or tags. Merge request pipelines run on the feature branch, so they
never see `N8N_API_KEY`. That is deliberate: it stops a malicious branch from
reading the deploy key.

To get a dry-run plan on merge requests anyway, create a second key for a
dedicated n8n user and store it in `N8N_PLAN_API_KEY` without the *Protect
variable* flag. **Anyone who can push a branch to the project can read this key**
(for example, by changing the CI file in their branch). Choose one of:

- a key for a low-privilege n8n user, ideally with read-only scopes
  (`workflow:list`, `workflow:read`), on versions that support API key scopes; or
- a key for a separate staging instance (`N8N_PLAN_URL`); or
- no plan key at all. Every `deploy` job prints its plan before applying it.

Merge requests from forks run in the fork's project, which has none of your
variables, so `plan` skips there too.

On GitHub, `N8N_PLAN_API_KEY` is a repository secret. The same trade-off
applies: every pull request from a branch of the repository can read it, and
pull requests from forks can't.

## Behavior flags (all optional)

| Variable | Default | Purpose |
|---|---|---|
| `WORKFLOWS_DIR` | `workflows` | Directory holding workflow JSON files (searched recursively). If you change it, also change the `changes:` paths of `.deploy-rules` in `.gitlab-ci.yml`, or `WORKFLOWS_DIR` in `.github/workflows/n8n.yml`. |
| `N8N_MATCH_BY` | `name` | How repo files are matched to instance workflows: `name` or `id`. See [Matching](#matching). |
| `N8N_ACTIVATE` | `respect-file` | `respect-file`: follow each file's `active`. `always`: activate everything (workflows that can't be activated get a warning, not a failure). `never`: make sure every deployed workflow is **inactive**. `ignore`: never change activation. |
| `N8N_PRUNE` | `false` | Must be `true` before anything can be pruned. See [Pruning](#pruning). |
| `N8N_PRUNE_MODE` | `archive` | `archive` (reversible, needs an n8n version with archive in its public API) or `delete` (permanent). |
| `N8N_INCLUDE_TAGS` | empty | Comma-separated tags. Only workflows with at least one of them are exported, deployed and pruned. |
| `N8N_EXCLUDE_NAMES` | empty | Comma-separated names or glob patterns (`tmp-*`) to skip everywhere. |
| `N8N_CREDENTIAL_MAP` | empty | Path to a credential map file. See [credentials.md](credentials.md). |
| `N8N_SECRET_ALLOWLIST` | `.n8n-gitops-allowlist` | Path to the secret-scan allowlist. |
| `N8N_CA_BUNDLE` | empty | Path to a CA certificate file for self-signed or internal certificates. |
| `N8N_INSECURE_TLS` | `false` | Skips TLS verification. Prints a loud warning. Prefer `N8N_CA_BUNDLE`. |
| `N8N_HTTP_TIMEOUT` | `30` | Per-request timeout in seconds. |
| `N8N_DRIFT_MODE` | `skip` | What a deploy does when workflows were changed directly in n8n. `skip`: leave those alone, deploy the rest, end with exit code 3. `stop`: deploy nothing. See [DEPLOYMENT.md](../DEPLOYMENT.md). |
| `N8N_MAX_WORKFLOW_JOBS` | `20` | `plan` and `deploy` give each workflow its own job, up to this many. Above it, one job covers everything. `0`: always one job. See [DEPLOYMENT.md](../DEPLOYMENT.md#one-job-per-workflow). |
| `N8N_DEPLOY_WHEN` | `auto` | GitLab only. `manual`: the deploy jobs wait for you to press ▶, and one extra job deploys every workflow without a conflict. On GitHub, use required reviewers on the environment. |
| `N8N_OVERWRITE_DRIFT` | `false` | One-off: let a deploy overwrite workflows that were changed directly in n8n, and create workflows again that were archived or deleted there. Never set it permanently. See [DEPLOYMENT.md](../DEPLOYMENT.md#7-the-change-in-n8n-should-be-thrown-away). |
| `N8N_DRY_RUN` | `false` | Forces every deploy to be a dry run (no writes to n8n), same as `deploy_n8n.py --dry-run`. Handy while testing a new project. Does not affect `import`/`export_n8n.py`, which never writes to n8n (use `export_n8n.py --dry-run` to preview without writing files). |

## Import job

| Variable | Purpose |
|---|---|
| `GITLAB_API_TOKEN` | Project access token with the `api` scope and the Developer role or higher. **Masked + protected.** With it, `import` creates the branch `import/n8n-<timestamp>` and opens a merge request. Without it, the exported files are kept as a job artifact for 7 days, downloadable by Developers and above. |
| `N8N_IMPORT_TOKEN` | GitHub only, optional secret. Fine-grained token with *Contents* and *Pull requests* write access. Without it, `import` uses the built-in `GITHUB_TOKEN`, whose pull requests don't start checks. See [github-actions.md](github-actions.md#import-pull-requests). |

## Pipeline control

| Variable | Purpose |
|---|---|
| `N8N_JOB` | Set on a pipeline schedule to run a job unattended: `deploy`, `import`, or `drift`. For one-off runs you don't need it: use *Run pipeline* and press ▶ on the job. New GitLab projects block pipeline variables by default (*Settings → CI/CD → Variables → Minimum role to use pipeline variables*); allow at least the schedule owner's role. |
| `N8N_SCHEDULE_JOB` | GitHub only. What a scheduled run does: `drift` (default), `deploy` or `import`. |
| `N8N_RUNNER` | GitHub only. Runner label for the jobs that talk to n8n (default `ubuntu-latest`). See [github-actions.md](github-actions.md#private-network-self-hosted-runner). |
| `N8N_ENVIRONMENT_NAME` | GitLab or GitHub environment name used by the n8n jobs (default `production`). Lets environment-scoped variables apply. See [multi-environment.md](multi-environment.md). |

## Matching

- **`name`** (default): a repo file updates the instance workflow with exactly the
  same name. If the instance has two workflows with that name, the deploy stops
  before making any change and tells you which ids clash. When no workflow has
  the file's name, the file's `_n8n_gitops.id` is tried (imported files have
  one), so a rename, in the file or in n8n, keeps pointing at the same
  workflow. Renaming a workflow in a file without an id creates a new workflow
  and leaves the old one as "instance-only".
- **`id`**: a repo file updates the workflow whose id is in the file's
  `_n8n_gitops.id`. Files without an id are created, and the log prints the
  new id. So are files whose id is not on the instance, unless other files'
  ids are: then the workflow was deleted in n8n and the deploy skips it
  ([DEPLOYMENT.md](../DEPLOYMENT.md#11-a-workflow-was-deleted-or-archived-in-n8n)). Put that id in the file (or re-import)
  so the next deploy updates instead of creating. Use `id` when names change
  often or are not unique. Ids differ between instances, so `id` suits a single
  instance best.

## Workflow file format

Exported files are normalized so diffs stay small: keys sorted, 2-space indent,
trailing newline. Only these top-level keys are kept:

```json
{
  "_n8n_gitops": { "id": "AbC123", "allow_secrets": ["sha256:0123456789abcdef"] },
  "active": false,
  "connections": {},
  "name": "My workflow",
  "nodes": [],
  "settings": { "executionOrder": "v1" },
  "tags": ["prod"]
}
```

- `_n8n_gitops` holds metadata for these scripts and is never sent to n8n.
  `id` is the source workflow id; `allow_secrets` is the per-file secret allowlist;
  `merged_n8n_version` is written by `export_n8n.py --merge` and records which
  n8n version the file was merged with (see [DEPLOYMENT.md](../DEPLOYMENT.md#3-both-sides-changed-the-same-thing-conflict)).
- `active` is applied with the activate/deactivate endpoints, according to `N8N_ACTIVATE`.
- `tags` is used only for `N8N_INCLUDE_TAGS` filtering. Tags are not synced to n8n in v1.
  The deploy's own `gitops:<commit>` tag is never written to files.
- Volatile or instance-specific fields (`id`, `createdAt`, `updatedAt`,
  `versionId`, `staticData`, `pinData`, `meta`, `shared`, ...) are stripped.
- Only `name`, `nodes`, `connections` and `settings` are sent to the n8n API.
  If an instance rejects a `settings` key, the deploy retries once without the
  unknown keys and logs which keys it dropped.

## Pruning

Pruning removes workflows that are on the instance but not in the repo (within
the `N8N_INCLUDE_TAGS`/`N8N_EXCLUDE_NAMES` scope). It is off by default and
needs **both**:

1. the variable `N8N_PRUNE=true`, and
2. the flag `--confirm-prune`, which only the manually started `prune` job passes.

With only one of them, or in dry-run mode, the workflows are just listed.
Active workflows are deactivated first. In `archive` mode, if the instance has
no archive endpoint, the job stops with a clear message and re-activates the
workflow, and nothing is deleted. Without pruning, every deploy prints a warning
listing the instance-only workflows.

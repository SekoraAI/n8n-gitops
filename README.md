# n8n GitOps for GitLab and GitHub

Keep your self-hosted [n8n](https://n8n.io) workflows in Git, review changes in
merge requests, and let GitLab CI or GitHub Actions deploy them to n8n.

> [!IMPORTANT]
> **Keep your own copy PRIVATE.** This public project is a template. Exported
> workflows often contain business data: internal URLs, email addresses, and
> sometimes hardcoded tokens. Create a **private** project from this template
> for your real workflows, and never push them to a public fork.

## What it does

```
          import (manual / scheduled)                 merge request
  n8n  ─────────────────────────────►  workflows/*.json  ─────────────► review + dry-run plan
   ▲                                                                       │ merge
   └──────────────────── deploy (default branch) ◄─────────────────────────┘
```

1. **Import** existing workflows from n8n into `workflows/` (one JSON file each,
   normalized for clean diffs).
2. **Change** them: edit in the n8n UI and re-import, edit the JSON by hand, or
   use an AI tool.
3. **Commit and push.** Merge requests get validation, a secret scan and an
   optional dry-run plan.
4. **Merge.** The pipeline creates or updates the workflows on n8n. Running it
   again changes nothing.

Safe by default: merge requests only dry-run, deploys run only from the default
(protected) branch, and nothing is ever deleted unless you opt in twice.
Python 3 standard library only, so there is nothing to install.

## Quick start (about 15 minutes)

These steps are for GitLab. On GitHub, follow
[docs/github-actions.md](docs/github-actions.md): same jobs, same scripts, set up
with an environment, repository variables and secrets.

1. **Create a private copy in GitLab.** *New project → Import project → Repository
   by URL*, enter `https://github.com/SekoraAI/n8n-gitops.git`, set visibility to
   **Private**, and keep your default branch protected.
2. **Create an n8n API key.** In n8n: *Settings → n8n API → Create an API key*.
   Use a dedicated n8n user for CI if you can. Newer versions ask for scopes:
   grant `workflow:list/read/create/update/activate/deactivate`,
   `tag:list/create/update/delete` and `workflowTags:update`, and
   `workflow:delete` only if you will prune.
3. **Add CI/CD variables** in *Settings → CI/CD → Variables*:

   | Key | Value | Flags |
   |---|---|---|
   | `N8N_URL` | `https://n8n.example.com` (no `/api` suffix) | Protected |
   | `N8N_API_KEY` | the key from step 2 | **Masked + Protected** |

   Is n8n only reachable on a private network? Register a self-hosted GitLab
   Runner that can reach it and tag the jobs. See
   [docs/self-hosted-runner.md](docs/self-hosted-runner.md).
4. **Import your workflows.** Open the latest pipeline on the default branch and
   press ▶ on the `import` job. With a `GITLAB_API_TOKEN` variable it opens a
   merge request; without one, download the files from the job's artifacts and
   commit them. You can also run it locally:

   ```sh
   cp .env.example .env    # set N8N_URL and N8N_API_KEY; .env is git-ignored
   python3 scripts/export_n8n.py
   ```

   **Review the first import carefully**, especially for secrets in node parameters.
5. **Merge.** The `deploy` job runs. It changes nothing, because the instance already
   matches.
6. **Day to day:** change a workflow, push a branch, open a merge request, check
   the `validate` job (and the `plan` job, if configured), then merge to deploy.

Full walkthrough: [docs/getting-started.md](docs/getting-started.md).
GitHub: [docs/github-actions.md](docs/github-actions.md).

## The one rule

**The repo is the source of truth**, and changes made directly in n8n are
protected until they are in it. Each deploy records the commit it deployed on
the workflow (an n8n tag `gitops:<commit>`). If someone then changes a workflow
in n8n, the next deploy **skips that workflow**, deploys the others, and
reports what changed and how to bring it into Git. `import` puts the change in
its own merge request, without undoing the repo's own changes. A developer's
merge request shows only the developer's changes, and `plan` fails only when
one of its workflows was also changed in n8n.

[DEPLOYMENT.md](DEPLOYMENT.md) has the day-to-day steps and what to do in each
drift scenario.

## Pipeline

The jobs are the same in `.gitlab-ci.yml` and `.github/workflows/n8n.yml`. The
table uses GitLab terms; see [the differences on GitHub](docs/github-actions.md#differences-from-gitlab).

| Job | When | What |
|---|---|---|
| `validate` | every pipeline | JSON and structure checks, secret scan, unit tests. No network. |
| `plan` | merge requests | Dry run against n8n using `N8N_PLAN_API_KEY`, with one job for each workflow the merge request changes. Prints what the merge request changes. A workflow's job fails if that workflow was also changed directly in n8n. Skips cleanly without the key. |
| `deploy` | default branch, when `workflows/`, `scripts/` or the CI file changed (only once `N8N_URL` is set) | Creates and updates workflows, then sets their activation, with one job for each workflow that needs deploying. A workflow that was changed directly in n8n is not overwritten, and one that was archived or deleted there is not created again: its job fails with a report, and the others are still deployed. |
| `import` | manual ▶ on default-branch pipelines, or a schedule with `N8N_JOB=import` | Merges what changed in n8n into the repo files, then opens an MR or saves an artifact. |
| `prune` | manual, only if `N8N_PRUNE=true` | Archives or deletes instance workflows that are not in the repo. |
| `drift-check` | manual ▶ on *Run pipeline*, or a schedule with `N8N_JOB=drift` (for example, nightly) | Fails if the instance differs from the repo. |

`plan` and `deploy` each start with a `prepare` job that lists the workflows and
creates their jobs. More in
[DEPLOYMENT.md](DEPLOYMENT.md#one-job-per-workflow).

Why `plan` needs its own key: GitLab only exposes **protected** variables to
protected branches, so a merge request pipeline can never see `N8N_API_KEY`.
`N8N_PLAN_API_KEY` is masked but not protected. Anyone who can push a branch can
read it, so give it to a low-privilege user, or skip it. Details are in
[docs/configuration.md](docs/configuration.md#merge-request-dry-runs).

## Scripts

All scripts read the same variables and accept `--help`.

| Script | Purpose |
|---|---|
| `scripts/export_n8n.py` | n8n → `workflows/` (`--merge`, `--dry-run`, `--prune-stale`, `--output-dir`) |
| `scripts/deploy_n8n.py` | `workflows/` → n8n (`--dry-run`, `--only`, `--changed-since`, `--check-drift`, `--prune --confirm-prune`, `--continue-on-error`) |
| `scripts/validate_workflows.py` | Offline validation and secret scan |
| `scripts/open_import_mr.py` | Used by the `import` job to open a merge request (GitLab) or pull request (GitHub) |

## Documentation

- [Getting started](docs/getting-started.md)
- [Deploying and drift scenarios](DEPLOYMENT.md): happy path, and what to do when n8n and Git disagree
- [GitHub Actions](docs/github-actions.md): setup and differences from GitLab
- [Configuration reference](docs/configuration.md): every variable and the workflow file format
- [Credentials](docs/credentials.md): credential ids across instances and `N8N_CREDENTIAL_MAP`
- [Multiple environments](docs/multi-environment.md): dev and prod
- [Self-hosted runner](docs/self-hosted-runner.md): n8n on a private network
- [Troubleshooting](docs/troubleshooting.md): includes behavior that differs between n8n versions

## Tested n8n versions

The full flow below was tested end to end against local Docker containers of
**n8n 1.64.0** and **n8n 3.4.3**: create, update, idempotent re-run, export round
trip, matching by id, activation, drift check, and prune. The drift guard was
tested on both with edits made through the editor's own API: skipping a changed
workflow, the deploy tag, the merging import, conflicts, and the override.
Leaving archived, deleted and renamed workflows alone was tested on 1.64.0
(which has no archiving) and 3.4.4.

| Behavior | 1.64.0 | 3.4.3 |
|---|---|---|
| Strict create/update body (`name`, `nodes`, `connections`, `settings`) | yes | yes |
| Rejects unknown `settings` keys (handled by an automatic retry) | yes | yes |
| Archive endpoint in the public API (`N8N_PRUNE_MODE=archive`) | **no**: use `delete` | yes |
| Version shown in logs | yes | no (not exposed without login) |
| Saving in the editor without changes leaves nodes as they are (no false drift) | yes | yes |
| Tag changes keep the workflow version; tags survive an editor save (deploy tag) | yes | yes |
| API key scopes (the deploy tag needs the tag scopes) | no scopes | yes |

Other versions probably work. If yours doesn't, please open an issue with the
error body, which the scripts print verbatim.

## Roadmap (not in v1)

- Other CI ports (GitLab CI and GitHub Actions are supported)
- A prebuilt container image
- Syncing credentials, variables and tags as first-class objects
- Fully automatic two-way sync (changes made in n8n are merged into Git through a merge request, by design)
- Workflow execution tests
- Preserving newer workflow fields (for example `description`, `nodeGroups`)

## Contributing and security

This template is developed on GitHub (issues and pull requests welcome) and
runs on GitLab CI or GitHub Actions in your own private copy.
See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md).
Licensed under the [MIT License](LICENSE).

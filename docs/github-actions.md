# GitHub Actions

The same pipeline as `.gitlab-ci.yml`, for GitHub: `.github/workflows/n8n.yml`.
Both run the same scripts with the same variables. This page covers only what
is different on GitHub. Read [getting-started.md](getting-started.md) for the
n8n side (API key, first import, day-to-day flow).

## 1. Create a private repository

Your real workflows belong in a **private** repository. Don't fork this repo:
forks of public repositories are public. Instead:

```sh
git clone https://github.com/SekoraAI/n8n-gitops.git && cd n8n-gitops
git remote set-url origin git@github.com:<you>/<your-repo>.git   # create it as Private first
git push -u origin main
```

If your default branch is not `main`, change `branches: [main]` under `on.push`
in `.github/workflows/n8n.yml`.

Protect the default branch (*Settings → Rules → Rulesets*, or *Branches*):
require a pull request, and require the `validate` check.

You can delete `.gitlab-ci.yml` and `.gitlab/` from your copy. You can also delete
`.github/workflows/test.yml`: it tests this template on several Python versions,
and `validate` already runs the same checks.

## 2. Create the `production` environment

*Settings → Environments → New environment*, name it `production`.

- **Deployment branches and tags:** *Selected branches and tags*, add your
  default branch. This plays the role of GitLab's protected variables: only
  runs on the default branch can read the environment's secrets.
- **Environment secrets:** add `N8N_API_KEY`.
- Optional: *Required reviewers*, if every deploy should wait for a person to approve it.

## 3. Add variables and secrets

*Settings → Secrets and variables → Actions*.

**Variables** tab, repository variables:

| Name | Value |
|---|---|
| `N8N_URL` | `https://n8n.example.com` (no `/api` suffix). `deploy` only runs once this is set. |

Any setting from [configuration.md](configuration.md) (`N8N_ACTIVATE`,
`N8N_MATCH_BY`, `N8N_INCLUDE_TAGS`, …) also goes here as a repository variable.
They must be **repository** variables, not environment variables, because the
workflow reads them at the top level and in job conditions.

**Secrets:**

| Name | Where | Purpose |
|---|---|---|
| `N8N_API_KEY` | `production` environment | The deploy key. Required. |
| `N8N_SOURCE_API_KEY` | `production` environment | Only if you import from another instance (`N8N_SOURCE_URL`). |
| `N8N_PLAN_API_KEY` | repository | Dry-run plans on pull requests. Read [the trade-off](configuration.md#merge-request-dry-runs) first: anyone who can push a branch can read it. |
| `N8N_IMPORT_TOKEN` | repository or environment | Optional. See [Import pull requests](#import-pull-requests). |

Pull requests from forks never get secrets, so `plan` skips there.

## 4. Run it

- **Import:** *Actions → n8n → Run workflow*, job `import`. The exported files
  are attached to the run as an artifact for 7 days, and a pull request is
  opened if anything changed.
- **Deploy:** merge to the default branch. `deploy` runs when `workflows/`,
  `scripts/` or `.github/workflows/n8n.yml` changed. You can also run it by hand
  with job `deploy`. Each workflow that needs deploying gets its own job
  (`deploy: <workflow name>`), and pull requests get one `plan: <workflow name>`
  job per changed workflow. For branch protection, require the checks `validate`
  and `plan`: their names stay the same. See
  [DEPLOYMENT.md](../DEPLOYMENT.md#one-job-per-workflow).
- **Drift check:** *Run workflow*, job `drift`. It fails when the instance
  differs from the repo, and explains changes made directly in n8n.
- **Overwrite changes made in n8n:** *Run workflow*, job `deploy`, tick
  *overwrite changes made directly in n8n*. See [DEPLOYMENT.md](../DEPLOYMENT.md#7-the-change-in-n8n-should-be-thrown-away).
- **Prune:** set the repository variable `N8N_PRUNE=true`, then *Run workflow*,
  job `prune`. Both are needed, as on GitLab.

Manual runs work only from the default branch.

### Schedules

Uncomment `schedule:` in `.github/workflows/n8n.yml`. A scheduled run does a
drift check by default. To schedule a deploy or an import instead, set the
repository variable `N8N_SCHEDULE_JOB` to `deploy` or `import`. GitHub turns
off schedules in repositories with no activity for 60 days.

## Import pull requests

GitHub blocks pull requests created by Actions until you allow them:
*Settings → Actions → General → Workflow permissions →* **Allow GitHub Actions
to create and approve pull requests**. Organizations may have to allow this at
the organization level first.

Without that setting, `import` still pushes the branch `import/n8n-<timestamp>`.
The job then fails and prints a link that opens the pull request by hand. The
artifact is uploaded either way.

**Checks on import pull requests.** Pull requests opened with the built-in
`GITHUB_TOKEN` don't start other workflows, so `validate` won't run on them,
and a ruleset that requires `validate` blocks the merge. Two ways around it:

- close and reopen the pull request, which starts the checks; or
- create a fine-grained personal access token (or a GitHub App token) for this
  repository only, with *Contents: Read and write* and *Pull requests: Read and
  write*, and save it as the secret `N8N_IMPORT_TOKEN`. Pull requests opened with
  it start checks normally, and you don't need the setting above.

## Private network (self-hosted runner)

GitHub-hosted runners are on the public internet. If n8n is only reachable
inside your network, add a self-hosted runner that can reach it (*Settings →
Actions → Runners → New self-hosted runner*), give it a label such as
`n8n-runner`, and set the repository variable `N8N_RUNNER=n8n-runner`. The jobs
that talk to n8n (`plan`, `deploy`, `import`, `prune`, `drift-check`) then run
there. `validate` stays on GitHub-hosted runners. The runner needs `git` and
Python 3.9 or newer, and nothing else.

Don't attach a self-hosted runner to a public repository: anyone could run code
on it with a pull request.

## Differences from GitLab

| | GitLab CI | GitHub Actions |
|---|---|---|
| Deploy key only on the default branch | Protected variable | Environment secret, environment limited to the default branch |
| Import result | Merge request (with `GITLAB_API_TOKEN`) | Pull request (built-in token, or `N8N_IMPORT_TOKEN`) |
| Run a job by hand | *Run pipeline*, then ▶ on the job | *Run workflow*, choose the job |
| Schedules | Pipeline schedule with `N8N_JOB` | `schedule:` in the workflow file, with `N8N_SCHEDULE_JOB` |
| Private n8n | Runner tags in `.gitlab/n8n-base.yml` | `N8N_RUNNER` variable |
| One job per workflow | Child pipeline | Job matrix |
| Deploy by hand, workflow by workflow | `N8N_DEPLOY_WHEN=manual` | Required reviewers on the environment |
| Export artifact visible to | Developers and above | Everyone with read access to the repository |
| Multiple environments | Environment-scoped variables | Set `N8N_ENVIRONMENT_NAME` to use another environment's secrets; for dev + prod at once, copy the `deploy` job |

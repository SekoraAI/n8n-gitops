# Getting started

This walkthrough goes from an empty GitLab project to automatic deploys.
It takes about 15 minutes.

Using GitHub? Replace steps 1 and 3 below with steps 1–3 of
[github-actions.md](github-actions.md). The n8n steps are the same.

## 1. Create your private project

Your real workflows belong in a **private** project. Either:

- in GitLab, choose *New project → Import project → Repository by URL*, enter
  `https://github.com/SekoraAI/n8n-gitops.git`, and set visibility to
  **Private**; or
- clone it and push it to a new **private** GitLab project:

  ```sh
  git clone https://github.com/SekoraAI/n8n-gitops.git && cd n8n-gitops
  git remote set-url origin git@gitlab.com:<your-group>/<your-project>.git
  git push -u origin main
  ```

Don't use a GitHub fork for your real workflows: forks of public repos are public.

Then make sure the default branch is protected (*Settings → Repository →
Protected branches*). It is by default. Allow pushes only to Maintainers, and
require merge requests.

## 2. Create an n8n API key

In n8n, open *Settings → n8n API* and create a key. Recommendations:

- Create a dedicated n8n user (for example `ci@example.com`) and create the key
  as that user, so CI activity is easy to tell apart in n8n.
- On versions with scoped keys, grant: `workflow:list`, `workflow:read`,
  `workflow:create`, `workflow:update`, `workflow:activate`, `workflow:deactivate`,
  and for the deploy's `gitops:<commit>` tag: `tag:list`, `tag:create`,
  `tag:update`, `tag:delete`, `workflowTags:update`.
  Add `workflow:delete` only if you plan to prune.
- Choose an expiry and put a reminder in your calendar to rotate the key.

The API must be enabled on the instance. It is on by default; if
`N8N_PUBLIC_API_DISABLED=true` is set, it is off.

## 3. Add CI/CD variables

*Settings → CI/CD → Variables → Add variable*:

| Key | Example | Visibility | Protect |
|---|---|---|---|
| `N8N_URL` | `https://n8n.example.com` | Visible | ✅ |
| `N8N_API_KEY` | (your key) | **Masked** | ✅ |

Optional:

| Key | Why |
|---|---|
| `GITLAB_API_TOKEN` | Lets `import` open a merge request. Create it in *Settings → Access tokens*: role Developer, scope `api`. Masked + protected. |
| `N8N_PLAN_API_KEY` | Dry-run plans on merge requests. Read [the trade-off](configuration.md#merge-request-dry-runs) first. Masked, **not** protected. |

If your n8n is only reachable inside your network, set up a runner first:
[self-hosted-runner.md](self-hosted-runner.md).

## 4. Import your existing workflows

**In CI:** go to *Build → Pipelines*, click *Run pipeline* on the default
branch (no variables needed), then press ▶ next to `import`. You can also press
▶ on `import` in any existing pipeline on the default branch.

- With `GITLAB_API_TOKEN`, the job opens a merge request named
  "Import n8n workflows (…)".
- Without it, open the job, download its artifacts, copy `workflows/` into your
  clone, and commit.

**Locally**, with Python 3.9+ and no other dependencies:

```sh
cp .env.example .env                     # git-ignored; set N8N_URL and N8N_API_KEY in it
python3 scripts/export_n8n.py --dry-run  # see what would be written
python3 scripts/export_n8n.py
python3 scripts/validate_workflows.py
```

### Review the import

Before merging, read through the files:

- Does any node contain a hardcoded token, password, or private URL? Move
  secrets into n8n credentials (or `$env` variables) and re-import.
- If the `validate` job reports a "possible secret" that is not a secret, add
  its `sha256:` fingerprint to `.n8n-gitops-allowlist`.
- Are there workflows you don't want managed? Use `N8N_EXCLUDE_NAMES` or
  `N8N_INCLUDE_TAGS`, and delete their files.

## 5. Merge, then deploy

Merging to the default branch runs `deploy`. On the first run it reports every
workflow as `unchanged`, because the instance already matches. The log ends
with a summary table:

```
Summary:
  WORKFLOW        RESULT
  Daily report    unchanged
  Lead intake     unchanged
  created: 0 | updated: 0 | unchanged: 2 | failed: 0
```

## 6. Day-to-day workflow

1. Change a workflow:
   - **In the n8n UI**, then run `import` and merge its MR. Or:
   - **In the JSON**, by hand or with an AI tool. Keep node names and
     `connections` consistent, since `validate` checks both.
2. Push a branch and open a merge request. `validate` (and `plan`, if
   configured) run.
3. Merge. `deploy` applies the changes.

Remember: **the repo is the source of truth.** If a workflow was changed in the
UI and not imported, the deploy skips it instead of overwriting it, and explains
what to do. A nightly pipeline schedule with `N8N_JOB=drift` tells you sooner.
See [DEPLOYMENT.md](../DEPLOYMENT.md) for each scenario.

## Try it on a test instance first

`examples/hello-world.json` is a harmless, inactive workflow (a manual trigger
plus a Set node). To try the pipeline without touching real workflows, copy it
into `workflows/` in a test project that points at a test n8n.

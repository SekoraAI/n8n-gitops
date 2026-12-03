# Multiple environments (dev and prod)

The default pipeline deploys to a single instance. To deploy the same workflows
to a dev instance and a prod instance, use GitLab **environment-scoped variables**.

## 1. Variables per environment

In *Settings → CI/CD → Variables*, add each variable twice and set its
**Environment scope**:

| Key | Scope `dev` | Scope `production` |
|---|---|---|
| `N8N_URL` | `https://n8n-dev.example.com` | `https://n8n.example.com` |
| `N8N_API_KEY` | dev key (masked, protected) | prod key (masked, protected) |
| `N8N_CREDENTIAL_MAP` | `credential-maps/dev.json` | `credential-maps/prod.json` |

The n8n jobs in `.gitlab-ci.yml` set `environment: name: $N8N_ENVIRONMENT_NAME`
(default `production`), so GitLab gives them the variables for that scope.

## 2. Pick a promotion flow

**Branch per environment (the commented example in `.gitlab-ci.yml`):**

- Protect a `develop` branch, so the protected dev key reaches it.
- Uncomment `deploy-dev`. It runs on pushes to `develop` with
  `N8N_ENVIRONMENT_NAME: dev`.
- Merge feature branches into `develop` (deploys to dev), then `develop` into
  the default branch (deploys to prod).

**Manual promotion from one branch:** add a `deploy-dev` job that runs
automatically on the default branch, and make `deploy` (prod) wait for a person:

```yaml
deploy:
  # ...existing settings...
  rules:
    - if: $CI_PIPELINE_SOURCE == "push" && $CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH
      when: manual
```

## 3. Tips

- Use `N8N_ACTIVATE=never` on dev so scheduled workflows don't run twice
  against real systems.
- Match by `name` across environments. Workflow ids differ per instance, so
  `id` matching only fits a single instance.
- Import from **one** instance only (usually prod, or wherever people edit),
  using `N8N_SOURCE_URL`/`N8N_SOURCE_API_KEY`.
- Use a GitLab *protected environment* for `production` if you want deploy
  approvals.

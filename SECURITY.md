# Security policy

## Reporting a vulnerability

Please **do not** open a public issue for security problems.

Report privately by email to **help@sekora.ai**, or through GitHub's private
vulnerability reporting: *Security → Report a vulnerability* on
https://github.com/SekoraAI/n8n-gitops.
Include steps to reproduce and the affected version or commit. You can expect an acknowledgement
within 5 business days.

## Scope

In scope: the scripts in `scripts/`, the pipeline in `.gitlab-ci.yml`, and the
guidance in `docs/` (for example, advice that would lead users to leak keys).

Out of scope: n8n itself (report to the n8n team), GitLab itself, and the
content of your own workflows.

## Design notes for users

- Secrets live only in masked, protected GitLab CI/CD variables. They are never
  written to the repo or printed in logs.
- Protected variables reach only pipelines on protected branches, so feature
  branches and fork merge requests never see `N8N_API_KEY`.
- `N8N_PLAN_API_KEY` is intentionally **not** protected so merge request dry runs
  can use it. Anyone who can push a branch can read it. Give it to a dedicated,
  low-privilege n8n user, or leave it unset.
- The secret scanner in `validate_workflows.py` is a safety net, not a guarantee.
  Review imported workflows before you push them anywhere.
- Keep your own workflow repo **private**. This public project is the template.

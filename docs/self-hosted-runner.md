# Self-hosted runner (n8n on a private network)

GitLab.com's shared runners run on the public internet. If your n8n is only
reachable inside your network (a VPN, a home lab, a VPC), register a GitLab
Runner on a machine that can reach it.

## 1. Install and register a runner

On a host that can reach n8n (`curl https://n8n.internal.example.com/healthz`
should work there):

1. In GitLab: *Settings → CI/CD → Runners → New project runner*. Add a tag such
   as `n8n-runner`, then copy the registration command.
2. Install GitLab Runner using the
   [official instructions](https://docs.gitlab.com/runner/install/), and register
   it with the **docker** executor (default image `python:3.13-alpine`).
3. To keep the runner off other projects' jobs, leave *Run untagged jobs* **off**.

## 2. Send the jobs to it

GitLab cannot take job `tags:` from variables, so edit `.gitlab/n8n-base.yml`
(the settings shared by `.gitlab-ci.yml` and the per-workflow jobs) and
uncomment the block under `default:`:

```yaml
default:
  image: python:3.13-alpine
  interruptible: true
  tags:
    - n8n-runner
```

That sends every job to your runner. To send only the jobs that talk to n8n,
put the `tags:` under `.n8n-protected` (`deploy`, `import`, `prune`,
`drift-check`) and under `.git-history` (`plan`) instead.

## 3. Certificates

If n8n uses an internal CA, don't turn off TLS verification. Instead:

- commit the **public** CA certificate (for example `certs/internal-ca.pem`;
  it isn't secret, but `.gitignore` excludes `*.pem`, so use `git add -f`), and
- set `N8N_CA_BUNDLE=certs/internal-ca.pem`.

Or use a *File* type CI/CD variable named `N8N_CA_BUNDLE`; GitLab writes it to a
temporary file and puts that path in the variable.

`N8N_INSECURE_TLS=true` works as a last resort and prints a loud warning on every run.

## Security

- Use a dedicated runner for this project. A shared runner can see the
  environment of every job it runs.
- Keep the runner host patched, and limit who can change `.gitlab-ci.yml`
  (code owners, protected branches).

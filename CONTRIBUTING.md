# Contributing

Thanks for helping. Please keep these project rules:

- **Python standard library only.** The scripts must run on `python:3.13-alpine`
  with no install step, and on Python 3.9+. A new dependency needs a strong
  reason, discussed in an issue first.
- **No real data.** Never commit real URLs, API keys, tokens or workflows. Use
  `example.com` placeholders and the fixtures in `tests/`. Test code that needs a
  secret-looking string builds it at runtime (see `tests/test_validate.py`).
- **Safe defaults.** New behavior that writes or deletes must be opt-in, and
  must respect `--dry-run`.
- **Tolerate n8n versions.** When an API behavior differs between versions, test
  it and record it in `docs/troubleshooting.md` rather than assuming.

## Development

```sh
python3 -m unittest discover -s tests -v
python3 scripts/validate_workflows.py examples
```

GitHub Actions (`.github/workflows/test.yml`) runs the same checks on every
pull request, on Python 3.9 and 3.13. `.github/workflows/n8n.yml` is the
product's GitHub pipeline; in this repository it only validates, because no
`N8N_URL` is set.

The tests start an in-process fake n8n server (`tests/fake_n8n.py`) on
`127.0.0.1` with a random port. No network access or Docker is needed.

## Manual smoke test against real n8n (Docker)

Run this before a release, against at least one older and one current version.
It uses throwaway containers on localhost only.

```sh
# 1. Start n8n (repeat with another port and an older tag, e.g. n8nio/n8n:1.64.0)
docker run -d --rm --name n8n-smoke -p 127.0.0.1:5678:5678 \
  -e N8N_SECURE_COOKIE=false -e N8N_DIAGNOSTICS_ENABLED=false n8nio/n8n:latest

# 2. Create the owner and an API key (or do it in the UI at http://127.0.0.1:5678)
curl -s -c jar -X POST http://127.0.0.1:5678/rest/owner/setup -H 'Content-Type: application/json' \
  -d '{"email":"owner@example.com","firstName":"Smoke","lastName":"Test","password":"SmokeTest123!"}'
curl -s -b jar -X POST http://127.0.0.1:5678/rest/api-keys -H 'Content-Type: application/json' \
  -d '{"label":"ci","expiresAt":null,"scopes":["workflow:create","workflow:read","workflow:update","workflow:delete","workflow:list","workflow:activate","workflow:deactivate","tag:list","tag:create","tag:update","tag:delete","workflowTags:update"]}'
#    Older versions: omit "scopes". Newer versions return the key in "rawApiKey".

export N8N_URL=http://127.0.0.1:5678 N8N_API_KEY=<key>
export WORKFLOWS_DIR=$(mktemp -d)
cp examples/hello-world.json "$WORKFLOWS_DIR"/   # add a scheduled, active workflow too
```

Then check each step:

| Step | Command | Expect |
|---|---|---|
| Plan | `python3 scripts/deploy_n8n.py --dry-run` | `create` lines; no writes |
| Deploy | `python3 scripts/deploy_n8n.py` | `created`, `activated` for active files |
| Idempotent | run the deploy again | all `unchanged` |
| Update | edit a node value, deploy | one `updated` (`changed: nodes`) |
| Export round trip | `WORKFLOWS_DIR=/tmp/x python3 scripts/export_n8n.py` twice | second run `0 exported` |
| Exported deploy | deploy from `/tmp/x`, also with `N8N_MATCH_BY=id` | all `unchanged` |
| Drift | `python3 scripts/deploy_n8n.py --check-drift` | exit 0; exit 2 after a UI edit |
| Prune (list) | remove a file; `N8N_PRUNE=true ... --prune` | listed only |
| Prune | `N8N_PRUNE=true ... --prune --confirm-prune` | archived (or a clear message on old versions); `N8N_PRUNE_MODE=delete` deletes |

Finally run `docker rm -f n8n-smoke`, then update the "Tested n8n versions"
table in `README.md` and the notes in `docs/troubleshooting.md`.

## Pull requests

Development happens on GitHub: https://github.com/SekoraAI/n8n-gitops

- Add or update tests for behavior changes.
- Keep `docs/` in sync with new variables or flags.
- If you change `.gitlab-ci.yml` or `.gitlab/n8n-base.yml`, check it with GitLab's CI lint
  (*Build → Pipeline editor → Validate* in any GitLab project).
- If you change `.github/workflows/n8n.yml`, run
  [actionlint](https://github.com/rhysd/actionlint) on it, and keep the jobs in
  step with `.gitlab-ci.yml`.
- One topic per pull request, please.

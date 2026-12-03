# Credentials

## What is in a workflow file

Workflow JSON only **references** credentials. A node looks like this:

```json
"credentials": {
  "slackApi": { "id": "AbCdEf123456", "name": "Slack (dev)" }
}
```

The secret values (tokens, passwords) stay encrypted inside n8n and are never
exported. This project does not sync credentials in v1.

## Credentials must exist before you deploy

A workflow that references a credential the destination doesn't have will
deploy, but fail at runtime (and may refuse to activate). Before the first
deploy to a new instance, create the credentials there:

- **In the UI:** *Credentials → Add credential*. Use the same names as on the source.
- **With the n8n CLI** (advanced): on the source, run
  `n8n export:credentials --all --decrypted --output=creds.json`; on the
  destination, run `n8n import:credentials --input=creds.json`. The file contains
  **plaintext secrets**: handle it like a password, and delete it right after.
  Never commit it.
- **With the public API** (advanced): `POST /api/v1/credentials`.

## Different ids on different instances

Credential ids are random per instance. "Slack" on dev has a different id from
"Slack" on prod, even if you created it with the same name. n8n often resolves a
missing id by name, but not reliably across versions. To make deploys
predictable, map credentials explicitly with `N8N_CREDENTIAL_MAP`.

### Credential map

Create a JSON file (see `docs/credential-map.example.json`):

```json
{
  "byId": {
    "AbCdEf123456": { "id": "XyZ987654321", "name": "Slack (prod)" }
  },
  "byName": {
    "Postgres (dev)": { "id": "PgProd000001", "name": "Postgres (prod)" }
  }
}
```

- Keys are what the **repo files** contain (usually the source instance's ids
  and names). Values are the credential on the **destination**.
- Matching tries `byId` first, then `byName`. A value may give `id`, `name`, or both.
  Anything it leaves out is kept.
- References that match nothing are left as they are.

Point `N8N_CREDENTIAL_MAP` at the file. The map contains only ids and names, no
secrets, so you can commit it, for example `credential-maps/prod.json`. For
several environments, set `N8N_CREDENTIAL_MAP` as an environment-scoped variable.

To find the ids on the destination, open the credential in n8n; the id is in the
URL (`/home/credentials/<id>`). Or call `GET /api/v1/credentials` on versions
that allow it.

The map is applied before comparing and deploying, so the repo keeps the source
ids, and a re-run stays idempotent. It is not applied in reverse on import.

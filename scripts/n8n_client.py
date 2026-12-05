"""Shared code for the n8n GitOps scripts.

Standard library only, so the scripts run on a plain ``python:3-alpine`` image
with no install step. Contents:

* configuration loading from environment variables (``Settings``, ``Connection``)
* a small n8n public API client (``N8nClient``)
* helpers for the repo file format (normalizing, slugs, filters, credential map)
"""

from __future__ import annotations

import copy
import fnmatch
import json
import os
import re
import socket
import ssl
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

USER_AGENT = "n8n-gitops"

# Top-level key in a workflow file that holds metadata for these scripts. It is
# always removed before a workflow is sent to the n8n API.
META_KEY = "_n8n_gitops"

# The only top-level keys the n8n public API accepts on create/update.
API_BODY_KEYS = ("name", "nodes", "connections", "settings")

# Top-level keys kept in repo files. Everything else (createdAt, updatedAt,
# versionId, staticData, pinData, meta, shared, isArchived, ...) is volatile or
# instance-specific and is stripped on export.
FILE_KEYS = ("name", "active", "nodes", "connections", "settings", "tags", META_KEY)

# Workflow settings accepted by the public API schema of n8n 1.x. Used only as a
# fallback when an instance rejects unknown keys inside ``settings``.
KNOWN_SETTINGS_KEYS = (
    "saveExecutionProgress",
    "saveManualExecutions",
    "saveDataErrorExecution",
    "saveDataSuccessExecution",
    "executionTimeout",
    "errorWorkflow",
    "timezone",
    "executionOrder",
    "callerPolicy",
    "callerIds",
    "timeSavedPerExecution",
    "availableInMCP",
)

MATCH_MODES = ("name", "id")
ACTIVATE_MODES = ("respect-file", "always", "never", "ignore")
PRUNE_MODES = ("archive", "delete")


class ConfigError(Exception):
    """A required variable is missing or a variable has an invalid value."""


class N8nApiError(Exception):
    """An n8n API call failed. ``body`` is the response body, verbatim."""

    def __init__(self, method: str, path: str, status: Optional[int], body: str):
        self.method = method
        self.path = path
        self.status = status
        self.body = body
        where = f"HTTP {status}" if status is not None else "no response"
        hint = ""
        if status == 403 and method in ("POST", "PUT", "DELETE"):
            hint = (" (the API key may lack the write scope for this call, such as workflow:create, "
                    "workflow:update or workflow:activate; a read-only key passes --dry-run)")
        super().__init__(f"{method} {path} failed ({where}): {body}{hint}")


# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #


def log(message: str = "") -> None:
    print(message, flush=True)


def warn(message: str) -> None:
    print(f"WARNING: {message}", flush=True)


def error(message: str) -> None:
    print(f"ERROR: {message}", flush=True)


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off", ""}


def _env(environ: Optional[Mapping[str, str]]) -> Mapping[str, str]:
    return os.environ if environ is None else environ


REPO_ROOT = Path(__file__).resolve().parent.parent
_ENV_LINE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


def parse_dotenv(text: str) -> Dict[str, str]:
    """Parse KEY=VALUE lines. Supports comments, `export`, and quoted values; no interpolation."""
    values: Dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = _ENV_LINE.match(line)
        if not match:
            continue
        key, value = match.group(1), match.group(2).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
        values[key] = value
    return values


def load_dotenv(paths: Optional[Iterable[Path]] = None, environ: Optional[Dict[str, str]] = None) -> Optional[Path]:
    """Load the first `.env` found (current directory, then repo root) into the environment.

    Variables that are already set win, so CI variables always take precedence.
    Only variable names are printed, never values. Returns the file used, if any.
    """
    target = os.environ if environ is None else environ
    candidates = list(paths) if paths is not None else [Path.cwd() / ".env", REPO_ROOT / ".env"]
    for path in candidates:
        if not path.is_file():
            continue
        loaded = []
        for key, value in parse_dotenv(path.read_text(encoding="utf-8")).items():
            if key not in target:
                target[key] = value
                loaded.append(key)
        if loaded:
            print(f"Loaded {', '.join(sorted(loaded))} from {path}", flush=True)
        return path
    return None


def env_str(name: str, default: str = "", environ: Optional[Mapping[str, str]] = None) -> str:
    value = _env(environ).get(name)
    if value is None:
        return default
    value = value.strip()
    return value if value else default


def env_bool(name: str, default: bool = False, environ: Optional[Mapping[str, str]] = None) -> bool:
    raw = _env(environ).get(name)
    if raw is None or raw.strip() == "":
        return default
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise ConfigError(f"{name} must be true or false, got {raw!r}")


def env_list(name: str, environ: Optional[Mapping[str, str]] = None) -> List[str]:
    raw = env_str(name, "", environ)
    return [part.strip() for part in raw.split(",") if part.strip()]


def env_choice(name: str, default: str, choices: Iterable[str], environ: Optional[Mapping[str, str]] = None) -> str:
    value = env_str(name, default, environ).lower()
    choices = tuple(choices)
    if value not in choices:
        raise ConfigError(f"{name} must be one of {', '.join(choices)}; got {value!r}")
    return value


@dataclass
class Settings:
    """Behavior flags shared by all scripts. See docs/configuration.md."""

    workflows_dir: Path = Path("workflows")
    match_by: str = "name"
    activate: str = "respect-file"
    prune: bool = False
    prune_mode: str = "archive"
    include_tags: List[str] = field(default_factory=list)
    exclude_names: List[str] = field(default_factory=list)
    credential_map: str = ""
    secret_allowlist: str = ".n8n-gitops-allowlist"
    dry_run: bool = False

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> "Settings":
        return cls(
            workflows_dir=Path(env_str("WORKFLOWS_DIR", "workflows", environ)),
            match_by=env_choice("N8N_MATCH_BY", "name", MATCH_MODES, environ),
            activate=env_choice("N8N_ACTIVATE", "respect-file", ACTIVATE_MODES, environ),
            prune=env_bool("N8N_PRUNE", False, environ),
            prune_mode=env_choice("N8N_PRUNE_MODE", "archive", PRUNE_MODES, environ),
            include_tags=env_list("N8N_INCLUDE_TAGS", environ),
            exclude_names=env_list("N8N_EXCLUDE_NAMES", environ),
            credential_map=env_str("N8N_CREDENTIAL_MAP", "", environ),
            secret_allowlist=env_str("N8N_SECRET_ALLOWLIST", ".n8n-gitops-allowlist", environ),
            dry_run=env_bool("N8N_DRY_RUN", False, environ),
        )


# Which variables each role reads, in order of preference.
_ROLE_VARS = {
    "destination": (("N8N_URL",), ("N8N_API_KEY",)),
    "source": (("N8N_SOURCE_URL", "N8N_URL"), ("N8N_SOURCE_API_KEY", "N8N_API_KEY")),
    "plan": (("N8N_PLAN_URL", "N8N_URL"), ("N8N_PLAN_API_KEY", "N8N_API_KEY")),
}


def normalize_base_url(url: str) -> str:
    url = url.strip().rstrip("/")
    for suffix in ("/api/v1", "/api"):
        if url.endswith(suffix):
            warn(f"n8n URL should not include {suffix!r}; using {url[: -len(suffix)]!r}")
            url = url[: -len(suffix)].rstrip("/")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ConfigError(f"n8n URL must start with http:// or https:// (got {url!r})")
    return url


@dataclass
class Connection:
    """How to reach one n8n instance. ``repr`` never includes the API key."""

    url: str
    api_key: str = field(repr=False)
    role: str = "destination"
    timeout: float = 30.0
    ca_bundle: str = ""
    insecure_tls: bool = False

    @classmethod
    def from_env(cls, role: str = "destination", environ: Optional[Mapping[str, str]] = None) -> "Connection":
        if role not in _ROLE_VARS:
            raise ValueError(f"unknown role {role!r}")
        url_vars, key_vars = _ROLE_VARS[role]
        url = next((env_str(v, "", environ) for v in url_vars if env_str(v, "", environ)), "")
        key = next((env_str(v, "", environ) for v in key_vars if env_str(v, "", environ)), "")
        missing = []
        if not url:
            missing.append(" or ".join(url_vars))
        if not key:
            missing.append(" or ".join(key_vars))
        if missing:
            raise ConfigError(f"missing required variable(s) for the {role} n8n instance: {'; '.join(missing)}")
        timeout_raw = env_str("N8N_HTTP_TIMEOUT", "30", environ)
        try:
            timeout = float(timeout_raw)
        except ValueError as exc:
            raise ConfigError(f"N8N_HTTP_TIMEOUT must be a number of seconds, got {timeout_raw!r}") from exc
        ca_bundle = env_str("N8N_CA_BUNDLE", "", environ)
        if ca_bundle and not Path(ca_bundle).is_file():
            raise ConfigError(f"N8N_CA_BUNDLE points to a file that does not exist: {ca_bundle}")
        return cls(
            url=normalize_base_url(url),
            api_key=key,
            role=role,
            timeout=timeout,
            ca_bundle=ca_bundle,
            insecure_tls=env_bool("N8N_INSECURE_TLS", False, environ),
        )


# --------------------------------------------------------------------------- #
# API client
# --------------------------------------------------------------------------- #


def build_ssl_context(conn: Connection) -> ssl.SSLContext:
    if conn.insecure_tls:
        print(
            "!" * 72 + "\n"
            "WARNING: N8N_INSECURE_TLS=true. TLS certificate verification is OFF.\n"
            "Anyone on the network path can read or change traffic, including the\n"
            "API key. Use N8N_CA_BUNDLE with your CA certificate instead.\n" + "!" * 72,
            flush=True,
        )
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    if conn.ca_bundle:
        return ssl.create_default_context(cafile=conn.ca_bundle)
    return ssl.create_default_context()


class N8nClient:
    """Minimal client for the n8n public REST API (``/api/v1``)."""

    def __init__(self, conn: Connection, page_size: int = 100):
        self.conn = conn
        self.base = conn.url + "/api/v1"
        self.page_size = page_size
        self._ssl = build_ssl_context(conn) if conn.url.startswith("https://") else None

    # -- transport ----------------------------------------------------------

    def _open(self, req: urllib.request.Request):
        if self._ssl is not None:
            return urllib.request.urlopen(req, timeout=self.conn.timeout, context=self._ssl)
        return urllib.request.urlopen(req, timeout=self.conn.timeout)

    def request(self, method: str, path: str, body: Any = None, query: Optional[Dict[str, Any]] = None) -> Any:
        url = self.base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("X-N8N-API-KEY", self.conn.api_key)
        req.add_header("Accept", "application/json")
        req.add_header("User-Agent", USER_AGENT)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with self._open(req) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            with exc:
                text = exc.read().decode("utf-8", "replace").strip()
            raise N8nApiError(method, path, exc.code, text[:4000] or exc.reason) from None
        except urllib.error.URLError as exc:
            raise N8nApiError(method, path, None, f"could not connect to {self.conn.url}: {exc.reason}") from None
        except (socket.timeout, TimeoutError):
            raise N8nApiError(method, path, None, f"timed out after {self.conn.timeout}s") from None
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            raise N8nApiError(method, path, None, f"response was not JSON: {raw[:300]!r}") from None

    # -- workflows ----------------------------------------------------------

    def list_workflows(self) -> List[Dict[str, Any]]:
        """Return every workflow, following ``nextCursor`` pagination."""
        results: List[Dict[str, Any]] = []
        cursor = None
        seen = set()
        while True:
            query: Dict[str, Any] = {"limit": self.page_size}
            if cursor:
                query["cursor"] = cursor
            page = self.request("GET", "/workflows", query=query) or {}
            results.extend(page.get("data") or [])
            cursor = page.get("nextCursor")
            if not cursor:
                return results
            if cursor in seen:
                raise N8nApiError("GET", "/workflows", None, "pagination cursor repeated; aborting")
            seen.add(cursor)

    def get_workflow(self, workflow_id: str) -> Dict[str, Any]:
        return self.request("GET", f"/workflows/{_q(workflow_id)}")

    def create_workflow(self, body: Dict[str, Any]) -> Dict[str, Any]:
        return self.request("POST", "/workflows", body=body)

    def update_workflow(self, workflow_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        return self.request("PUT", f"/workflows/{_q(workflow_id)}", body=body)

    def activate_workflow(self, workflow_id: str) -> Any:
        return self.request("POST", f"/workflows/{_q(workflow_id)}/activate")

    def deactivate_workflow(self, workflow_id: str) -> Any:
        return self.request("POST", f"/workflows/{_q(workflow_id)}/deactivate")

    def archive_workflow(self, workflow_id: str) -> Any:
        return self.request("POST", f"/workflows/{_q(workflow_id)}/archive")

    def delete_workflow(self, workflow_id: str) -> Any:
        return self.request("DELETE", f"/workflows/{_q(workflow_id)}")

    def get_server_version(self) -> Optional[str]:
        """Best effort: n8n's public API has no version endpoint, so read the
        unauthenticated UI settings endpoint. The API key is not sent."""
        req = urllib.request.Request(self.conn.url + "/rest/settings", method="GET")
        req.add_header("Accept", "application/json")
        req.add_header("User-Agent", USER_AGENT)
        try:
            with self._open(req) as resp:
                data = json.loads(resp.read())
            return (data.get("data") or data).get("versionCli")
        except Exception:  # noqa: BLE001 - purely informational
            return None


def _q(value: Any) -> str:
    return urllib.parse.quote(str(value), safe="")


def is_archived(wf: Mapping[str, Any]) -> bool:
    return bool(wf.get("isArchived"))


# --------------------------------------------------------------------------- #
# Workflow file format
# --------------------------------------------------------------------------- #


def tag_names(wf: Mapping[str, Any]) -> List[str]:
    names = []
    for tag in wf.get("tags") or []:
        if isinstance(tag, dict):
            if tag.get("name"):
                names.append(str(tag["name"]))
        elif isinstance(tag, str):
            names.append(tag)
    return sorted(set(names))


def to_repo_format(wf: Mapping[str, Any], keep_meta: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Convert an API workflow into the normalized repo file shape."""
    out: Dict[str, Any] = {
        "name": wf["name"],
        "active": bool(wf.get("active", False)),
        "nodes": copy.deepcopy(wf.get("nodes") or []),
        "connections": copy.deepcopy(wf.get("connections") or {}),
        "settings": copy.deepcopy(wf.get("settings") or {}),
    }
    tags = tag_names(wf)
    if tags:
        out["tags"] = tags
    meta: Dict[str, Any] = {}
    if keep_meta:
        meta.update({k: v for k, v in keep_meta.items() if k != "id"})
    if wf.get("id") is not None:
        meta["id"] = str(wf["id"])
    if meta:
        out[META_KEY] = meta
    return out


def dump_workflow(wf: Mapping[str, Any]) -> str:
    """Serialize for the repo: sorted keys, 2-space indent, trailing newline."""
    return json.dumps(wf, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def workflow_meta(wf: Mapping[str, Any]) -> Dict[str, Any]:
    meta = wf.get(META_KEY)
    return meta if isinstance(meta, dict) else {}


def api_body(wf: Mapping[str, Any], settings_allowlist: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """Build a create/update body. Only the keys the API accepts are sent."""
    settings = dict(wf.get("settings") or {})
    if settings_allowlist is not None:
        allowed = set(settings_allowlist)
        settings = {k: v for k, v in settings.items() if k in allowed}
    return {
        "name": wf["name"],
        "nodes": copy.deepcopy(wf.get("nodes") or []),
        "connections": copy.deepcopy(wf.get("connections") or {}),
        "settings": settings,
    }


def _canon(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def keep_instance_webhook_ids(wf: Mapping[str, Any], instance: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Return a copy of ``wf`` whose nodes without a ``webhookId`` take the one
    the instance assigned to the node with the same name and type.

    n8n assigns a webhookId to Wait, Webhook and Form nodes when it saves a
    workflow. A repo file without one would otherwise show as changed on every
    deploy, and each update would make n8n assign a new id (new resume and test
    URLs). An id set in the repo file always wins.
    """
    out = copy.deepcopy(dict(wf))
    have = {
        (n.get("name"), n.get("type")): n.get("webhookId")
        for n in (instance or {}).get("nodes") or []
        if isinstance(n, dict) and n.get("webhookId")
    }
    for node in out.get("nodes") or []:
        if isinstance(node, dict) and not node.get("webhookId"):
            wid = have.get((node.get("name"), node.get("type")))
            if wid:
                node["webhookId"] = wid
    return out


def content_differences(desired: Mapping[str, Any], actual: Mapping[str, Any]) -> List[str]:
    """Return which fields differ between a repo workflow and an instance one.

    ``settings`` is compared as a subset: keys n8n fills in by default on the
    instance do not count as a difference unless the repo file sets them. A key
    that is neither a known setting nor present on the instance is ignored,
    because that instance rejected or dropped it (see ``unsupported_settings``);
    counting it would make every deploy report an update.
    """
    diffs = []
    empty = {"name": None, "nodes": [], "connections": {}}
    for key, default in empty.items():
        if _canon(desired.get(key) or default) != _canon(actual.get(key) or default):
            diffs.append(key)
    want = desired.get("settings") or {}
    have = actual.get("settings") or {}
    unsupported = set(unsupported_settings(desired, actual))
    if any(_canon(v) != _canon(have.get(k)) for k, v in want.items() if k not in unsupported):
        diffs.append("settings")
    return diffs


def unsupported_settings(desired: Mapping[str, Any], actual: Mapping[str, Any]) -> List[str]:
    """Settings keys in the repo file that the instance does not store and that
    are not part of the known public API schema."""
    have = actual.get("settings") or {}
    return sorted(k for k in (desired.get("settings") or {}) if k not in have and k not in KNOWN_SETTINGS_KEYS)


_SLUG_RE = re.compile(r"[^a-z0-9]+")


def slugify(name: str) -> str:
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    slug = _SLUG_RE.sub("-", ascii_name.lower()).strip("-")
    return slug or "workflow"


def name_excluded(name: str, patterns: Iterable[str]) -> bool:
    return any(name == p or fnmatch.fnmatchcase(name, p) for p in patterns)


def in_scope(name: str, tags: Iterable[str], settings: Settings) -> bool:
    if name_excluded(name, settings.exclude_names):
        return False
    if settings.include_tags and not set(settings.include_tags) & set(tags):
        return False
    return True


@dataclass
class WorkflowFile:
    path: Path
    data: Optional[Dict[str, Any]]
    error: Optional[str] = None


def iter_json_files(paths: Iterable[Path]) -> List[Path]:
    found: List[Path] = []
    for path in paths:
        if path.is_dir():
            found.extend(
                p for p in path.rglob("*.json") if not any(part.startswith(".") for part in p.relative_to(path).parts)
            )
        elif path.is_file():
            found.append(path)
    return sorted(set(found))


def load_workflow_files(paths: Iterable[Path]) -> List[WorkflowFile]:
    files = []
    for path in iter_json_files(paths):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            files.append(WorkflowFile(path, None, f"invalid JSON: {exc}"))
            continue
        if not isinstance(data, dict):
            files.append(WorkflowFile(path, None, "top level must be a JSON object"))
            continue
        files.append(WorkflowFile(path, data))
    return files


# --------------------------------------------------------------------------- #
# Credential map
# --------------------------------------------------------------------------- #


def load_credential_map(path: str) -> Dict[str, Dict[str, Dict[str, str]]]:
    """Load a credential map file. Shape::

        {"byId":   {"<repo credential id>":   {"id": "<dest id>", "name": "<dest name>"}},
         "byName": {"<repo credential name>": {"id": "<dest id>", "name": "<dest name>"}}}
    """
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"N8N_CREDENTIAL_MAP: could not read {path}: {exc}") from exc
    if not isinstance(raw, dict) or not set(raw) <= {"byId", "byName", "$comment"}:
        raise ConfigError("N8N_CREDENTIAL_MAP: top level must be an object with 'byId' and/or 'byName'")
    cmap: Dict[str, Dict[str, Dict[str, str]]] = {"byId": {}, "byName": {}}
    for section in ("byId", "byName"):
        entries = raw.get(section) or {}
        if not isinstance(entries, dict):
            raise ConfigError(f"N8N_CREDENTIAL_MAP: '{section}' must be an object")
        for key, target in entries.items():
            if not isinstance(target, dict) or not ({"id", "name"} & set(target)):
                raise ConfigError(f"N8N_CREDENTIAL_MAP: {section}[{key!r}] must be an object with 'id' and/or 'name'")
            cmap[section][str(key)] = {k: str(v) for k, v in target.items() if k in ("id", "name")}
    return cmap


def apply_credential_map(wf: Mapping[str, Any], cmap: Mapping[str, Mapping[str, Mapping[str, str]]]) -> Tuple[Dict[str, Any], int]:
    """Return a copy of ``wf`` with credential references rewritten, and the
    number of references changed."""
    out = copy.deepcopy(dict(wf))
    changed = 0
    for node in out.get("nodes") or []:
        creds = node.get("credentials") if isinstance(node, dict) else None
        if not isinstance(creds, dict):
            continue
        for cred_type, ref in creds.items():
            if not isinstance(ref, dict):
                continue
            target = None
            if ref.get("id") is not None and str(ref["id"]) in cmap.get("byId", {}):
                target = cmap["byId"][str(ref["id"])]
            elif ref.get("name") is not None and str(ref["name"]) in cmap.get("byName", {}):
                target = cmap["byName"][str(ref["name"])]
            if target is None:
                continue
            new_ref = dict(ref)
            new_ref.update(target)
            if new_ref != ref:
                creds[cred_type] = new_ref
                changed += 1
    return out, changed


# --------------------------------------------------------------------------- #
# References between workflows (sub-workflow calls, error workflows)
# --------------------------------------------------------------------------- #

EXECUTE_WORKFLOW_TYPE = "n8n-nodes-base.executeWorkflow"


def _execute_workflow_ref(node: Any) -> Optional[Dict[str, Any]]:
    """The ``workflowId`` resource locator of an Execute Workflow node, if it has one."""
    if not isinstance(node, dict) or node.get("type") != EXECUTE_WORKFLOW_TYPE:
        return None
    params = node.get("parameters")
    ref = params.get("workflowId") if isinstance(params, dict) else None
    if isinstance(ref, dict) and ref.get("cachedResultName"):
        return ref
    return None


def workflow_references(wf: Mapping[str, Any], repo_names: Iterable[str]) -> Dict[str, List[str]]:
    """Names of repo workflows that ``wf`` refers to, split into ``calls``
    (Execute Workflow nodes, by ``cachedResultName``) and ``error`` (the
    ``settings.errorWorkflow`` value, when it holds a repo workflow name)."""
    names = set(repo_names)
    calls = []
    for node in wf.get("nodes") or []:
        ref = _execute_workflow_ref(node)
        if ref and ref["cachedResultName"] in names:
            calls.append(str(ref["cachedResultName"]))
    error_wf = (wf.get("settings") or {}).get("errorWorkflow")
    return {"calls": sorted(set(calls)), "error": [error_wf] if error_wf in names else []}


def resolve_workflow_references(
    wf: Mapping[str, Any], name_to_id: Mapping[str, str], repo_names: Iterable[str]
) -> Tuple[Dict[str, Any], List[str]]:
    """Return a copy of ``wf`` with references to repo workflows pointed at their
    instance ids, and the names that could not be resolved yet (workflows that
    still have to be created). An unresolved ``errorWorkflow`` is dropped from
    the copy, because n8n expects an id there."""
    out = copy.deepcopy(dict(wf))
    names = set(repo_names)
    missing = []
    for node in out.get("nodes") or []:
        ref = _execute_workflow_ref(node)
        if not ref or ref["cachedResultName"] not in names:
            continue
        target = name_to_id.get(ref["cachedResultName"])
        if target is None:
            missing.append(str(ref["cachedResultName"]))
            continue
        ref["value"] = str(target)
        ref["mode"] = "list"
        if "cachedResultUrl" in ref:
            ref["cachedResultUrl"] = f"/workflow/{target}"
    settings = out.get("settings")
    if isinstance(settings, dict) and settings.get("errorWorkflow") in names:
        target = name_to_id.get(settings["errorWorkflow"])
        if target is None:
            missing.append(str(settings.pop("errorWorkflow")))
        else:
            settings["errorWorkflow"] = str(target)
    return out, sorted(set(missing))


def name_error_workflow(wf: Dict[str, Any], id_to_name: Mapping[str, str]) -> Dict[str, Any]:
    """Export side: replace an ``errorWorkflow`` id with the workflow's name, so
    the file works on any instance (deploy turns it back into an id)."""
    settings = wf.get("settings")
    if isinstance(settings, dict) and str(settings.get("errorWorkflow")) in id_to_name:
        settings["errorWorkflow"] = id_to_name[str(settings["errorWorkflow"])]
    return wf


def exit_with_config_error(exc: Exception) -> int:
    error(str(exc))
    return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit("n8n_client.py is a library; run export_n8n.py or deploy_n8n.py")

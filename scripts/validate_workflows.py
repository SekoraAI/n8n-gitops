#!/usr/bin/env python3
"""Offline validation of workflow JSON files. Makes no network calls.

Checks:
  * valid JSON with the required keys ``name``, ``nodes``, ``connections``
  * every node has a ``name`` and a ``type``; node names and ids are unique
  * every node named in ``connections`` exists
  * workflow names (or ``_n8n_gitops.id`` values) are unique across files
  * secret scan: fails on strings that look like API keys, tokens or private keys
  * informational: warns on hardcoded n8n/localhost/private-IP URLs in HTTP Request nodes

Usage:
  python3 scripts/validate_workflows.py [PATH ...]     # default: $WORKFLOWS_DIR

Exit code 0 when there are no errors (warnings are allowed), 1 otherwise.
"""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import math
import re
import sys
import urllib.parse
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

from n8n_client import (  # noqa: E402
    load_dotenv,
    META_KEY,
    ConfigError,
    Settings,
    WorkflowFile,
    env_str,
    load_workflow_files,
    log,
    workflow_meta,
)

# --------------------------------------------------------------------------- #
# Secret scanning
# --------------------------------------------------------------------------- #

SECRET_PATTERNS: List[Tuple[str, "re.Pattern[str]"]] = [
    ("private key", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")),
    ("JWT / n8n API key", re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    ("legacy n8n API key", re.compile(r"\bn8n_api_[A-Za-z0-9]{20,}")),
    ("bearer token", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9\-._~+/]{20,}=*")),
    ("AWS access key id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})")),
    ("GitLab token", re.compile(r"\bgl(?:pat|dt|ptt|rt|cbt|oas)-[A-Za-z0-9_\-]{20,}")),
    ("Slack token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}")),
    ("Slack webhook URL", re.compile(r"https://hooks\.slack\.com/services/T[A-Za-z0-9]+/B[A-Za-z0-9]+/[A-Za-z0-9]{16,}")),
    ("OpenAI/Anthropic-style key", re.compile(r"\bsk-(?:ant-|proj-|live-)?(?=[A-Za-z0-9_\-]*\d)[A-Za-z0-9_\-]{20,}")),
    ("Stripe live key", re.compile(r"\b[rs]k_live_[A-Za-z0-9]{20,}")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}")),
    ("Telegram bot token", re.compile(r"\b\d{8,10}:AA[A-Za-z0-9_-]{33}\b")),
]

SENSITIVE_KEY = re.compile(
    r"(?i)(api[-_ ]?key|apikey|secret|token|passw(?:or)?d|\bpwd\b|access[-_ ]?key|private[-_ ]?key|authorization|x-api-key)"
)
# Keys whose values are n8n option names, not secrets.
NON_SECRET_KEYS = re.compile(r"(?i)(type|mode|location|expiresin|tokentype|field|property|path)$")


def fingerprint(value: str) -> str:
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def mask(value: str) -> str:
    return (value[:4] + "…" + f"({len(value)} chars)") if len(value) > 8 else "…"


def shannon_entropy(value: str) -> float:
    counts = Counter(value)
    total = len(value)
    return -sum((c / total) * math.log2(c / total) for c in counts.values())


# "<scheme> <credential>" as used in Authorization-style headers: "API-Key abc…",
# "Token abc…", "Basic dXNl…", "SSWS abc…". Only the credential part is judged.
AUTH_SCHEME_VALUE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,30}\s+(\S+)$")


def looks_like_literal_secret(value: str) -> bool:
    """Heuristic for a hardcoded secret value next to a sensitive key."""
    value = value.strip()
    scheme = AUTH_SCHEME_VALUE.match(value)
    if scheme and not value.startswith("="):
        value = scheme.group(1)
    if not 16 <= len(value) <= 1024:
        return False
    if value.startswith("=") or "{{" in value or "$env" in value or "$credentials" in value:
        return False  # n8n expression, resolved at runtime
    if re.search(r"\s", value) or re.match(r"^[a-z]+://", value, re.I):
        return False
    classes = sum(bool(re.search(p, value)) for p in (r"[a-z]", r"[A-Z]", r"[0-9]"))
    return classes >= 2 and shannon_entropy(value) >= 3.2


@dataclass
class SecretFinding:
    rule: str
    location: str
    value: str

    @property
    def fingerprint(self) -> str:
        return fingerprint(self.value)


def _walk(obj: Any, path: str = "") -> Iterator[Tuple[str, Optional[str], Any, Any]]:
    """Yield (path, key, value, parent) for every value in a JSON document."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            child = f"{path}.{key}" if path else str(key)
            yield child, str(key), value, obj
            yield from _walk(value, child)
    elif isinstance(obj, list):
        for i, value in enumerate(obj):
            child = f"{path}[{i}]"
            yield child, None, value, obj
            yield from _walk(value, child)


def scan_secrets(data: Any) -> List[SecretFinding]:
    findings: List[SecretFinding] = []
    seen = set()

    def add(rule: str, location: str, value: str) -> None:
        if (location, value) not in seen:
            seen.add((location, value))
            findings.append(SecretFinding(rule, location, value))

    for location, key, value, parent in _walk(data):
        if not isinstance(value, str) or key == META_KEY:
            continue
        for rule, pattern in SECRET_PATTERNS:
            for match in pattern.finditer(value):
                add(rule, location, match.group(0))
        # {"apiKey": "literal"} style
        if key and SENSITIVE_KEY.search(key) and not NON_SECRET_KEYS.search(key) and looks_like_literal_secret(value):
            add(f"hardcoded value for '{key}'", location, value.strip())
        # n8n header/query parameter lists: {"name": "X-API-Key", "value": "literal"}
        if key == "value" and isinstance(parent, dict):
            pname = parent.get("name")
            if isinstance(pname, str) and SENSITIVE_KEY.search(pname) and looks_like_literal_secret(value):
                add(f"hardcoded value for parameter '{pname}'", location, value.strip())
    return findings


@dataclass
class Allowlist:
    fingerprints: List[str] = field(default_factory=list)
    patterns: List["re.Pattern[str]"] = field(default_factory=list)

    @classmethod
    def load(cls, path: Optional[Path]) -> "Allowlist":
        allow = cls()
        if not path or not path.is_file():
            return allow
        for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("sha256:"):
                allow.fingerprints.append(line)
                continue
            try:
                allow.patterns.append(re.compile(line))
            except re.error as exc:
                raise ConfigError(f"{path}:{lineno}: invalid regular expression: {exc}") from exc
        return allow

    def allows(self, finding: SecretFinding, extra_fingerprints: Iterable[str] = ()) -> bool:
        fp = finding.fingerprint
        for allowed in list(self.fingerprints) + [str(x) for x in extra_fingerprints]:
            if len(allowed) >= len("sha256:") + 12 and fp.startswith(allowed):
                return True
        return any(p.search(finding.value) for p in self.patterns)


# --------------------------------------------------------------------------- #
# Structural validation
# --------------------------------------------------------------------------- #

HTTP_NODE_TYPES = {"n8n-nodes-base.httpRequest", "n8n-nodes-base.httpRequestTool", "@n8n/n8n-nodes-langchain.toolHttpRequest"}


@dataclass
class Report:
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    def print(self) -> None:
        for w in self.warnings:
            log(f"WARNING: {w}")
        for e in self.errors:
            log(f"ERROR: {e}")


def _url_warning(url: str, instance_hosts: Iterable[str]) -> Optional[str]:
    if not isinstance(url, str) or url.startswith("=") or "{{" in url:
        return None
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if not host:
        return None
    if host in instance_hosts:
        return "points at your n8n instance"
    if host in ("localhost",) or host.endswith(".local") or host.endswith(".internal"):
        return "points at a local/internal host"
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback:
            return "points at a private IP address"
    except ValueError:
        pass
    return None


def validate_structure(wf_file: WorkflowFile, report: Report, instance_hosts: Iterable[str] = ()) -> None:
    path = wf_file.path
    if wf_file.error:
        report.errors.append(f"{path}: {wf_file.error}")
        return
    data = wf_file.data or {}
    for key in ("name", "nodes", "connections"):
        if key not in data:
            report.errors.append(f"{path}: missing required key '{key}'")
    if "name" in data and (not isinstance(data["name"], str) or not data["name"].strip()):
        report.errors.append(f"{path}: 'name' must be a non-empty string")
    nodes = data.get("nodes", [])
    connections = data.get("connections", {})
    if not isinstance(nodes, list):
        report.errors.append(f"{path}: 'nodes' must be a list")
        nodes = []
    if not isinstance(connections, dict):
        report.errors.append(f"{path}: 'connections' must be an object")
        connections = {}
    if "settings" in data and not isinstance(data["settings"], dict):
        report.errors.append(f"{path}: 'settings' must be an object")
    if "active" in data and not isinstance(data["active"], bool):
        report.errors.append(f"{path}: 'active' must be true or false")
    if META_KEY in data and not isinstance(data[META_KEY], dict):
        report.errors.append(f"{path}: '{META_KEY}' must be an object")

    names: Counter = Counter()
    ids: Counter = Counter()
    missing_ids = 0
    for i, node in enumerate(nodes):
        if not isinstance(node, dict):
            report.errors.append(f"{path}: nodes[{i}] must be an object")
            continue
        name = node.get("name")
        if not isinstance(name, str) or not name:
            report.errors.append(f"{path}: nodes[{i}] has no 'name'")
        else:
            names[name] += 1
        if not node.get("type"):
            report.errors.append(f"{path}: node {name or i!r} has no 'type'")
        if node.get("id"):
            ids[str(node["id"])] += 1
        else:
            missing_ids += 1
        if node.get("type") in HTTP_NODE_TYPES:
            reason = _url_warning((node.get("parameters") or {}).get("url"), instance_hosts)
            if reason:
                report.warnings.append(
                    f"{path}: HTTP node {name!r} has a hardcoded URL that {reason}; consider an expression or variable"
                )
    for name, count in names.items():
        if count > 1:
            report.errors.append(f"{path}: node name {name!r} is used {count} times")
    for node_id, count in ids.items():
        if count > 1:
            report.errors.append(f"{path}: node id {node_id!r} is used {count} times")
    if missing_ids:
        report.warnings.append(f"{path}: {missing_ids} node(s) have no 'id' (older n8n export); n8n will assign ids")

    for source, outputs in connections.items():
        if source not in names:
            report.errors.append(f"{path}: connections reference unknown source node {source!r}")
        if not isinstance(outputs, dict):
            report.errors.append(f"{path}: connections[{source!r}] must be an object")
            continue
        for output_type, branches in outputs.items():
            for branch in branches or []:
                for target in branch or []:
                    target_name = target.get("node") if isinstance(target, dict) else None
                    if target_name not in names:
                        report.errors.append(
                            f"{path}: connection {source!r} -> {target_name!r} ({output_type}) targets an unknown node"
                        )


def validate_files(
    files: List[WorkflowFile],
    match_by: str = "name",
    allowlist: Optional[Allowlist] = None,
    instance_hosts: Iterable[str] = (),
) -> Report:
    report = Report()
    allowlist = allowlist or Allowlist()
    by_name: Dict[str, List[Path]] = defaultdict(list)
    by_id: Dict[str, List[Path]] = defaultdict(list)
    hosts = {h.lower() for h in instance_hosts if h}

    for wf_file in files:
        validate_structure(wf_file, report, hosts)
        if wf_file.data is None:
            continue
        data = wf_file.data
        if isinstance(data.get("name"), str):
            by_name[data["name"]].append(wf_file.path)
        meta = workflow_meta(data)
        if meta.get("id"):
            by_id[str(meta["id"])].append(wf_file.path)
        inline_allow = meta.get("allow_secrets") or []
        for finding in scan_secrets(data):
            if allowlist.allows(finding, inline_allow):
                continue
            report.errors.append(
                f"{wf_file.path}: possible secret ({finding.rule}) at {finding.location}: {mask(finding.value)} "
                f"[{finding.fingerprint}]"
            )

    for name, paths in by_name.items():
        if len(paths) > 1:
            msg = f"workflow name {name!r} is used by {len(paths)} files: {', '.join(map(str, paths))}"
            (report.errors if match_by == "name" else report.warnings).append(msg)
    for wf_id, paths in by_id.items():
        if len(paths) > 1:
            msg = f"{META_KEY}.id {wf_id!r} is used by {len(paths)} files: {', '.join(map(str, paths))}"
            (report.errors if match_by == "id" else report.warnings).append(msg)
    return report


def instance_hosts_from_env(environ: Optional[Mapping[str, str]] = None) -> List[str]:
    hosts = []
    for var in ("N8N_URL", "N8N_SOURCE_URL", "N8N_PLAN_URL"):
        url = env_str(var, "", environ)
        if url:
            host = urllib.parse.urlparse(url).hostname
            if host:
                hosts.append(host)
    return hosts


SECRET_HELP = (
    "Possible secrets were found. Move them into n8n credentials (or $env variables) and re-export.\n"
    "If a finding is a false positive, add its fingerprint (the [sha256:...] value) on its own line\n"
    "to .n8n-gitops-allowlist, or to \"_n8n_gitops\": {\"allow_secrets\": [...]} in that workflow file."
)


def main(argv: Optional[List[str]] = None, environ: Optional[Mapping[str, str]] = None) -> int:
    if environ is None:
        load_dotenv()  # local runs: read .env; real environment variables win
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="*", help="files or directories (default: $WORKFLOWS_DIR)")
    parser.add_argument("--allowlist", help="secret allowlist file (default: $N8N_SECRET_ALLOWLIST or .n8n-gitops-allowlist)")
    args = parser.parse_args(argv)
    try:
        settings = Settings.from_env(environ)
        allowlist = Allowlist.load(Path(args.allowlist or settings.secret_allowlist))
    except ConfigError as exc:
        log(f"ERROR: {exc}")
        return 1
    paths = [Path(p) for p in args.paths] or [settings.workflows_dir]
    for p in paths:
        if not p.exists():
            log(f"ERROR: {p} does not exist")
            return 1
    files = load_workflow_files(paths)
    if not files:
        log(f"No workflow files found in {', '.join(map(str, paths))}. Nothing to validate.")
        return 0
    report = validate_files(files, settings.match_by, allowlist, instance_hosts_from_env(environ))
    report.print()
    if any("possible secret" in e for e in report.errors):
        log(SECRET_HELP)
    log(f"Validated {len(files)} file(s): {len(report.errors)} error(s), {len(report.warnings)} warning(s).")
    return 1 if report.errors else 0


if __name__ == "__main__":
    sys.exit(main())

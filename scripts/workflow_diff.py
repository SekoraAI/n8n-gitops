"""Describe the difference between two versions of a workflow in plain terms.

Used by the deploy's drift guard to explain what someone changed directly in
n8n: which nodes were added, removed or edited (down to the parameter), which
connections changed, and whether the workflow was turned on or off. Values that
look like secrets are never printed.
"""

from __future__ import annotations

import json
from typing import Any, Iterator, List, Mapping, Set, Tuple

from validate_workflows import NON_SECRET_KEYS, SECRET_PATTERNS, SENSITIVE_KEY

MAX_VALUE = 60
MAX_LINES_PER_NODE = 8
# Node keys n8n manages itself; changes to them are not interesting to a reader.
IGNORED_NODE_KEYS = {"id", "webhookId"}


def _short(value: Any) -> str:
    """Strings are shown quoted; numbers, booleans, lists and objects as JSON."""
    if not isinstance(value, str):
        text = json.dumps(value, sort_keys=True, ensure_ascii=False)
        return text[:MAX_VALUE] + "…" if len(text) > MAX_VALUE else text
    text = value.replace("\n", "⏎")
    return json.dumps(text[:MAX_VALUE] + "…" if len(text) > MAX_VALUE else text, ensure_ascii=False)


def _hidden(key: str, value: Any) -> bool:
    if value is None:
        return False
    if SENSITIVE_KEY.search(key) and not NON_SECRET_KEYS.search(key):
        return True
    text = value if isinstance(value, str) else json.dumps(value)
    return any(p.search(text) for _, p in SECRET_PATTERNS)


def _show(path: str, value: Any) -> str:
    if value is None:
        return "(not set)"
    return "(value hidden)" if _hidden(path.rsplit(".", 1)[-1], value) else _short(value)


def _flatten(value: Any, prefix: str = "") -> Iterator[Tuple[str, Any]]:
    """Leaf values by dotted path. Lists of scalars count as one leaf."""
    if isinstance(value, dict) and value:
        for key in sorted(value):
            yield from _flatten(value[key], f"{prefix}.{key}" if prefix else str(key))
    elif isinstance(value, list) and any(isinstance(v, (dict, list)) for v in value):
        for i, item in enumerate(value):
            yield from _flatten(item, f"{prefix}[{i}]")
    else:
        yield prefix, value


def _value_changes(before: Any, after: Any, prefix: str) -> List[str]:
    old, new = dict(_flatten(before, prefix)), dict(_flatten(after, prefix))
    lines = []
    def filled(side: Mapping[str, Any], path: str) -> bool:
        return any(k.startswith((path + ".", path + "[")) for k in side)

    for path in sorted(set(old) | set(new)):
        a, b = old.get(path), new.get(path)
        # An empty {} or [] that got its first entries: the entries say it all.
        if (path in old and a in ({}, []) and filled(new, path)) or (path in new and b in ({}, []) and filled(old, path)):
            continue
        if a != b:
            lines.append(f"{path}: {_show(path, a)} → {_show(path, b)}")
    return lines


def _node_changes(before: Mapping[str, Any], after: Mapping[str, Any]) -> List[str]:
    lines = []
    if before.get("name") != after.get("name"):
        lines.append(f"renamed to {after.get('name')!r}")
    if before.get("type") != after.get("type"):
        lines.append(f"type: {before.get('type')} → {after.get('type')}")
    if before.get("disabled", False) != after.get("disabled", False):
        lines.append("disabled" if after.get("disabled") else "enabled again")
    keys = set(before) | set(after)
    keys -= IGNORED_NODE_KEYS | {"name", "type", "disabled", "position"}
    for key in sorted(keys):
        if key == "credentials" and before.get(key) != after.get(key):
            lines.append("credentials: " + _credentials(before.get(key)) + " → " + _credentials(after.get(key)))
        elif before.get(key) != after.get(key):
            lines += _value_changes(before.get(key), after.get(key), key)
    if not lines and before.get("position") != after.get("position"):
        lines.append("moved on the canvas (no other change)")
    if len(lines) > MAX_LINES_PER_NODE:
        lines = lines[:MAX_LINES_PER_NODE] + [f"… and {len(lines) - MAX_LINES_PER_NODE} more change(s)"]
    return lines


def _credentials(value: Any) -> str:
    if not isinstance(value, dict) or not value:
        return "(none)"
    return ", ".join(f"{kind}={(ref or {}).get('name') or (ref or {}).get('id')!r}" for kind, ref in sorted(value.items()))


def _match_nodes(before: List[Mapping[str, Any]], after: List[Mapping[str, Any]]):
    """Pair nodes by id when both sides have one, otherwise by name."""
    pairs, used = [], set()
    by_id = {n.get("id"): i for i, n in enumerate(after) if n.get("id")}
    by_name = {n.get("name"): i for i, n in enumerate(after)}
    removed = []
    for node in before:
        j = by_id.get(node.get("id")) if node.get("id") else None
        if j is None or j in used:
            j = by_name.get(node.get("name"))
        if j is None or j in used:
            removed.append(node)
            continue
        used.add(j)
        pairs.append((node, after[j]))
    added = [n for i, n in enumerate(after) if i not in used]
    return pairs, removed, added


def _edges(connections: Any) -> Set[str]:
    edges = set()
    if not isinstance(connections, dict):
        return edges
    for source, outputs in connections.items():
        if not isinstance(outputs, dict):
            continue
        for kind, ports in outputs.items():
            for index, targets in enumerate(ports or []):
                for target in targets or []:
                    if not isinstance(target, dict):
                        continue
                    label = f"{source} → {target.get('node')}"
                    if kind != "main":
                        label += f" ({kind})"
                    if index:
                        label += f" [output {index}]"
                    edges.add(label)
    return edges


def describe_changes(before: Mapping[str, Any], after: Mapping[str, Any], include_active: bool = True) -> List[str]:
    """Human-readable lines describing how ``after`` differs from ``before``."""
    lines: List[str] = []
    if before.get("name") != after.get("name"):
        lines.append(f"workflow renamed: {before.get('name')!r} → {after.get('name')!r}")
    if include_active and isinstance(before.get("active"), bool) and bool(before.get("active")) != bool(after.get("active")):
        lines.append("workflow turned OFF (deactivated)" if not after.get("active") else "workflow turned ON (activated)")

    pairs, removed, added = _match_nodes(list(before.get("nodes") or []), list(after.get("nodes") or []))
    for node in added:
        lines.append(f"+ node {node.get('name')!r} added ({node.get('type')})")
    for node in removed:
        lines.append(f"- node {node.get('name')!r} removed ({node.get('type')})")
    for old, new in pairs:
        changes = _node_changes(old, new)
        if changes:
            lines.append(f"~ node {old.get('name')!r} changed:")
            lines += [f"    {c}" for c in changes]

    old_edges, new_edges = _edges(before.get("connections")), _edges(after.get("connections"))
    lines += [f"+ connection {e}" for e in sorted(new_edges - old_edges)]
    lines += [f"- connection {e}" for e in sorted(old_edges - new_edges)]

    want = before.get("settings") or {}
    have = after.get("settings") or {}
    for key in sorted(set(want) | set(have)):
        if key in want and want.get(key) != have.get(key):
            lines.append(f"~ setting {key}: {_show(key, want.get(key))} → {_show(key, have.get(key))}")
    return lines


def change_size(before: Mapping[str, Any], after: Mapping[str, Any]) -> int:
    """Number of individual values that differ; used to pick the committed
    version closest to the live one."""
    size = int(before.get("name") != after.get("name"))
    size += int(bool(before.get("active")) != bool(after.get("active")))
    pairs, removed, added = _match_nodes(list(before.get("nodes") or []), list(after.get("nodes") or []))
    size += len(removed) + len(added)
    for old, new in pairs:
        a, b = dict(_flatten(old)), dict(_flatten(new))
        size += sum(1 for k in set(a) | set(b) if a.get(k) != b.get(k) and not k.startswith("position"))
    size += len(_edges(before.get("connections")) ^ _edges(after.get("connections")))
    want, have = before.get("settings") or {}, after.get("settings") or {}
    size += sum(1 for k in want if want.get(k) != have.get(k))
    return size

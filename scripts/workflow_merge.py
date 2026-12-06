"""Three-way merge of n8n workflows. Standard library only.

Given a common ancestor (``base``), our version (the repo file) and their version
(the live workflow in n8n), produce a workflow that keeps both sides' changes.
It works on workflow structure, not on text lines:

* nodes are matched by id (or by name when a node has no id), and each node's
  fields are merged key by key, so a change to one parameter never clashes with
  a change to another parameter of the same node;
* connections are merged as a set of edges between nodes, so renaming a node on
  one side keeps the other side's new connections;
* ``settings``, ``tags``, ``name`` and ``active`` are merged the same way.

When both sides changed the same value in different ways, the merge keeps OUR
value and records a :class:`Conflict` for a person to look at.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

from n8n_client import META_KEY


class _Missing:
    def __repr__(self) -> str:
        return "(not set)"


MISSING: Any = _Missing()


@dataclass
class Conflict:
    path: str  # e.g. node 'HTTP Request' > parameters.url
    ours: Any
    theirs: Any
    base: Any = MISSING


def _merge_value(base: Any, ours: Any, theirs: Any, path: str, conflicts: List[Conflict]) -> Any:
    if ours == theirs:
        return ours
    if ours == base:
        return theirs
    if theirs == base:
        return ours
    if all(isinstance(v, dict) or v is MISSING for v in (base, ours, theirs)) and ours is not MISSING and theirs is not MISSING:
        b = base if isinstance(base, dict) else {}
        result: Dict[str, Any] = {}
        for key in list(ours) + [k for k in theirs if k not in ours]:
            merged = _merge_value(
                b.get(key, MISSING), ours.get(key, MISSING), theirs.get(key, MISSING), f"{path}.{key}" if path else key, conflicts
            )
            if merged is not MISSING:
                result[key] = merged
        return result
    if (
        isinstance(base, list) and isinstance(ours, list) and isinstance(theirs, list)
        and len(base) == len(ours) == len(theirs)
    ):
        # n8n keeps many parameters as lists of objects; merge them item by item.
        return [_merge_value(b, o, t, f"{path}[{i}]", conflicts) for i, (b, o, t) in enumerate(zip(base, ours, theirs))]
    conflicts.append(Conflict(path, ours, theirs, base))
    return ours


def _node_key(node: Mapping[str, Any]) -> str:
    return f"id:{node['id']}" if node.get("id") else f"name:{node.get('name')}"


def _nodes_by_key(wf: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {_node_key(n): n for n in (wf.get("nodes") or []) if isinstance(n, dict)}


def _label(key: str, *versions: Mapping[str, Dict[str, Any]]) -> str:
    for nodes in versions:
        if key in nodes:
            return f"node {nodes[key].get('name')!r}"
    return f"node {key}"


def _merge_nodes(base: Mapping[str, Any], ours: Mapping[str, Any], theirs: Mapping[str, Any], conflicts: List[Conflict]):
    b, o, t = _nodes_by_key(base), _nodes_by_key(ours), _nodes_by_key(theirs)
    order = [_node_key(n) for n in (ours.get("nodes") or []) if isinstance(n, dict)]
    order += [k for k in (_node_key(n) for n in (theirs.get("nodes") or []) if isinstance(n, dict)) if k not in o]
    merged: Dict[str, Dict[str, Any]] = {}
    for key in order:
        bn, on, tn = b.get(key, MISSING), o.get(key, MISSING), t.get(key, MISSING)
        label = _label(key, o, t, b)
        if on is MISSING or tn is MISSING:
            # Added on one side, or deleted on one side.
            if on is MISSING and tn is MISSING:
                continue
            present = on if on is not MISSING else tn
            if bn is MISSING:
                merged[key] = copy.deepcopy(present)  # added by one side
            elif present == bn:
                continue  # deleted by the other side, unchanged here
            else:
                side = "you deleted it" if on is MISSING else "n8n deleted it"
                conflicts.append(Conflict(f"{label} (changed on one side, {side})", on, tn, bn))
                if on is not MISSING:
                    merged[key] = copy.deepcopy(on)
            continue
        node_conflicts: List[Conflict] = []
        base_node = bn if bn is not MISSING else {}
        node = _merge_value(base_node, on, tn, "", node_conflicts)
        for c in node_conflicts:
            if c.path == "position":
                continue  # both moved the node on the canvas: keep ours, not worth a conflict
            c.path = f"{label} > {c.path}" if c.path else label
            conflicts.append(c)
        merged[key] = copy.deepcopy(node)
    return merged


Edge = Tuple[str, str, int, str, str, int]  # source key, output type, output index, target key, input type, input index


def _edges(wf: Mapping[str, Any]) -> List[Edge]:
    name_to_key = {n.get("name"): _node_key(n) for n in (wf.get("nodes") or []) if isinstance(n, dict)}
    edges: List[Edge] = []
    for source, outputs in (wf.get("connections") or {}).items():
        if not isinstance(outputs, dict):
            continue
        for kind, ports in outputs.items():
            for index, targets in enumerate(ports or []):
                for target in targets or []:
                    if not isinstance(target, dict):
                        continue
                    edges.append(
                        (
                            name_to_key.get(source, f"name:{source}"),
                            kind,
                            index,
                            name_to_key.get(target.get("node"), f"name:{target.get('node')}"),
                            str(target.get("type", kind)),
                            int(target.get("index", 0)),
                        )
                    )
    return edges


def _merge_connections(base, ours, theirs, nodes: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    b, o, t = set(_edges(base)), _edges(ours), _edges(theirs)
    o_set, t_set = set(o), set(t)
    keep = [e for e in o if e in t_set or e not in b]  # ours, minus what n8n removed
    keep += [e for e in t if e not in o_set and e not in b]  # plus what n8n added
    names = {key: node.get("name") for key, node in nodes.items()}
    connections: Dict[str, Any] = {}
    seen = set()
    for edge in keep:
        source, kind, index, target, in_kind, in_index = edge
        if edge in seen or source not in names or target not in names:
            continue  # duplicate, or a connection to a node that no longer exists
        seen.add(edge)
        ports = connections.setdefault(names[source], {}).setdefault(kind, [])
        while len(ports) <= index:
            ports.append([])
        ports[index].append({"node": names[target], "type": in_kind, "index": in_index})
    return connections


def merge_workflows(
    base: Optional[Mapping[str, Any]], ours: Mapping[str, Any], theirs: Mapping[str, Any], merge_active: bool = True
) -> Tuple[Dict[str, Any], List[Conflict]]:
    """Merge ``theirs`` (live n8n) into ``ours`` (repo file) using ``base``.

    Without a base (the workflow never existed in Git) everything that differs
    is a conflict and ours is kept.
    """
    conflicts: List[Conflict] = []
    if base is None:
        if dict(ours) != dict(theirs):
            conflicts.append(Conflict("whole workflow (no common version in Git to merge from)", MISSING, MISSING))
        return copy.deepcopy(dict(ours)), conflicts

    merged: Dict[str, Any] = copy.deepcopy(dict(ours))
    merged["name"] = _merge_value(base.get("name"), ours.get("name"), theirs.get("name"), "workflow name", conflicts)
    if merge_active and "active" in ours:
        merged["active"] = _merge_value(
            bool(base.get("active")), bool(ours.get("active")), bool(theirs.get("active")), "active (on/off)", conflicts
        )
    nodes = _merge_nodes(base, ours, theirs, conflicts)
    merged["nodes"] = list(nodes.values())
    merged["connections"] = _merge_connections(base, ours, theirs, nodes)
    # n8n fills in default settings the repo file never sets. Like the deploy's
    # comparison, only keys the file (or its ancestor) sets are merged, so those
    # defaults don't show up as changes.
    base_settings, our_settings = base.get("settings") or {}, ours.get("settings") or {}
    their_settings = {k: v for k, v in (theirs.get("settings") or {}).items() if k in base_settings or k in our_settings}
    # A key missing on the instance was dropped by n8n (unsupported), not removed by a person.
    for key, value in base_settings.items():
        their_settings.setdefault(key, value)
    settings_conflicts: List[Conflict] = []
    merged["settings"] = _merge_value(base_settings, our_settings, their_settings, "", settings_conflicts)
    for c in settings_conflicts:
        c.path = f"setting {c.path}"
    conflicts += settings_conflicts
    tags = _merge_tags(base.get("tags"), ours.get("tags"), theirs.get("tags"))
    if tags:
        merged["tags"] = tags
    else:
        merged.pop("tags", None)
    if META_KEY in ours:
        merged[META_KEY] = copy.deepcopy(ours[META_KEY])
    return merged, conflicts


def _merge_tags(base: Any, ours: Any, theirs: Any) -> List[str]:
    b, o, t = set(base or []), set(ours or []), set(theirs or [])
    return sorted((o & t) | (o - b) | (t - b))

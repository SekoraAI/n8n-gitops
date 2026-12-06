"""An in-process fake of the n8n public API, for tests. Standard library only.

It copies the behaviors the scripts depend on: API key auth, cursor pagination,
strict request bodies ("must NOT have additional properties"), activation that
needs a trigger node, archive and delete.
"""

from __future__ import annotations

import copy
import json
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

API_KEY = "test-api-key"
BODY_KEYS = {"name", "nodes", "connections", "settings"}
STRICT_SETTINGS = {"executionOrder", "timezone", "saveManualExecutions", "errorWorkflow"}


def is_trigger(node: Dict[str, Any]) -> bool:
    node_type = str(node.get("type", ""))
    return (node_type.endswith("Trigger") and not node_type.endswith("manualTrigger")) or node_type.endswith("webhook")


class FakeN8n:
    def __init__(
        self,
        page_size: int = 2,
        strict_settings: bool = False,
        archive_supported: bool = True,
        draft_versions: bool = False,
        tags_allowed: bool = True,
        member_key: bool = False,
    ):
        self.workflows: Dict[str, Dict[str, Any]] = {}
        self.calls: List[Tuple[str, str, Optional[Dict[str, Any]]]] = []
        self.page_size = page_size
        self.strict_settings = strict_settings
        self.archive_supported = archive_supported
        # Imitate n8n versions where saving an active workflow creates an
        # unpublished draft until it is activated (published) again.
        self.draft_versions = draft_versions
        # False imitates an API key without tag scopes (403 on tag endpoints).
        self.tags_allowed = tags_allowed
        # True imitates the key seen on a real instance for a non-owner user: it may
        # list and create tags, but not set a workflow's tags or delete a tag.
        self.member_key = member_key
        # "no-delete": may do everything with tags except delete them.
        self.tag_delete_allowed = True
        self.tags: Dict[str, str] = {}  # id -> name
        self._next_id = 1
        self._lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:  # silence
                pass

            def _handle(self, method: str) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw) if raw else None
                status, payload = fake.dispatch(method, self.path, self.headers, body)
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                self._handle("GET")

            def do_POST(self) -> None:
                self._handle("POST")

            def do_PUT(self) -> None:
                self._handle("PUT")

            def do_DELETE(self) -> None:
                self._handle("DELETE")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    # -- test helpers ------------------------------------------------------

    def add(self, wf: Dict[str, Any], active: bool = False, tags: Tuple[str, ...] = ()) -> str:
        with self._lock:
            wf_id = f"wf{self._next_id}"
            self._next_id += 1
        for t in tags:
            self.tags[f"t-{t}"] = t
        stored = copy.deepcopy(wf)
        stored.pop("_n8n_gitops", None)
        stored.update(
            id=wf_id,
            active=active,
            tags=[{"id": f"t-{t}", "name": t} for t in tags],
            createdAt="2026-01-01T00:00:00.000Z",
            updatedAt="2026-01-01T00:00:00.000Z",
            versionId="v1",
            staticData=None,
            pinData={},
            settings=stored.get("settings") or {"executionOrder": "v1"},
        )
        stored.pop("_n8n_gitops", None)
        self.workflows[wf_id] = stored
        return wf_id

    def writes(self) -> List[Tuple[str, str, Optional[Dict[str, Any]]]]:
        return [c for c in self.calls if c[0] != "GET"]

    def by_name(self, name: str) -> List[Dict[str, Any]]:
        return [wf for wf in self.workflows.values() if wf["name"] == name]

    # -- request handling --------------------------------------------------

    def dispatch(self, method: str, raw_path: str, headers: Any, body: Any) -> Tuple[int, Any]:
        parsed = urlparse(raw_path)
        path = parsed.path
        self.calls.append((method, path, body))
        if path == "/rest/settings":
            return 200, {"data": {"versionCli": "1.0.0-fake"}}
        if not path.startswith("/api/v1/"):
            return 404, {"message": "not found"}
        if headers.get("X-N8N-API-KEY") != API_KEY:
            return 401, {"message": "unauthorized"}
        route = path[len("/api/v1") :]
        query = parse_qs(parsed.query)

        if route == "/workflows" and method == "GET":
            items = sorted(self.workflows.values(), key=lambda w: int(w["id"][2:]))
            limit = min(int(query.get("limit", ["100"])[0]), self.page_size)
            offset = int(query.get("cursor", ["0"])[0])
            page = items[offset : offset + limit]
            next_cursor = str(offset + limit) if offset + limit < len(items) else None
            return 200, {"data": copy.deepcopy(page), "nextCursor": next_cursor}
        if route == "/workflows" and method == "POST":
            problem = self._check_body(body)
            if problem:
                return 400, {"message": problem}
            wf_id = self.add(body)
            return 200, copy.deepcopy(self.workflows[wf_id])

        if route == "/tags" or route.startswith("/tags/"):
            if not self.tags_allowed:
                return 403, {"message": "Forbidden"}
            if route == "/tags" and method == "GET":
                return 200, {"data": [{"id": i, "name": n} for i, n in self.tags.items()], "nextCursor": None}
            if route == "/tags" and method == "POST":
                if body["name"] in self.tags.values():
                    return 409, {"message": "Tag already exists"}
                with self._lock:
                    tag_id = f"tag{self._next_id}"
                    self._next_id += 1
                self.tags[tag_id] = body["name"]
                return 201, {"id": tag_id, "name": body["name"]}
            tag_id = route[len("/tags/"):]
            if method == "PUT" and tag_id in self.tags:
                if body["name"] in self.tags.values():
                    return 409, {"message": "Tag already exists"}
                self.tags[tag_id] = body["name"]
                for wf in self.workflows.values():
                    for t in wf.get("tags") or []:
                        if t["id"] == tag_id:
                            t["name"] = body["name"]
                return 200, {"id": tag_id, "name": body["name"]}
            if method == "DELETE" and (self.member_key or not self.tag_delete_allowed):
                return 403, {"message": "Forbidden"}
            if method == "DELETE" and tag_id in self.tags:
                name = self.tags.pop(tag_id)
                for wf in self.workflows.values():
                    wf["tags"] = [t for t in wf.get("tags") or [] if t["id"] != tag_id]
                return 200, {"id": tag_id, "name": name}
            return 404, {"message": "Not Found"}

        m = re.fullmatch(r"/workflows/([^/]+)(?:/(activate|deactivate|archive|tags))?", route)
        if not m:
            return 404, {"message": "not found"}
        wf_id, op = m.group(1), m.group(2)
        wf = self.workflows.get(wf_id)
        if wf is None:
            return 404, {"message": "Not Found"}
        if method == "GET" and not op:
            return 200, copy.deepcopy(wf)
        if op == "tags":
            if not self.tags_allowed or self.member_key:
                return 403, {"message": "Forbidden"}
            if method != "PUT" or any(t["id"] not in self.tags for t in body):
                return 404, {"message": "Not Found"}
            wf["tags"] = [{"id": t["id"], "name": self.tags[t["id"]]} for t in body]  # no new versionId
            return 200, copy.deepcopy(wf["tags"])
        if method == "PUT" and not op:
            problem = self._check_body(body)
            if problem:
                return 400, {"message": problem}
            wf.update(copy.deepcopy(body))
            wf["versionId"] = f"v{int(wf['versionId'][1:]) + 1}"
            if not (self.draft_versions and wf["active"]):
                wf["activeVersionId"] = wf["versionId"] if wf["active"] else None
            return 200, copy.deepcopy(wf)
        if method == "DELETE" and not op:
            del self.workflows[wf_id]
            return 200, copy.deepcopy(wf)
        if method == "POST" and op == "activate":
            if not any(is_trigger(n) for n in wf.get("nodes", [])):
                return 400, {
                    "message": "Workflow has no node to start the workflow - at least one trigger, poller or webhook node is required"
                }
            wf["active"] = True
            wf["activeVersionId"] = wf["versionId"]
            return 200, copy.deepcopy(wf)
        if method == "POST" and op == "deactivate":
            wf["active"] = False
            return 200, copy.deepcopy(wf)
        if method == "POST" and op == "archive":
            if not self.archive_supported:
                return 404, {"message": "not found"}
            wf["isArchived"] = True
            return 200, copy.deepcopy(wf)
        return 405, {"message": "method not allowed"}

    def _check_body(self, body: Any) -> Optional[str]:
        if not isinstance(body, dict):
            return "request/body must be object"
        extra = set(body) - BODY_KEYS
        if extra:
            return "request/body must NOT have additional properties"
        for key in sorted(BODY_KEYS):
            if key not in body:
                return f"request/body must have required property '{key}'"
        if self.strict_settings and set(body["settings"]) - STRICT_SETTINGS:
            return "request/body/settings must NOT have additional properties"
        return None


# -- workflow builders -------------------------------------------------------


def make_workflow(name: str, trigger: str = "schedule", active: bool = False, **extra: Any) -> Dict[str, Any]:
    trigger_type = {
        "schedule": "n8n-nodes-base.scheduleTrigger",
        "manual": "n8n-nodes-base.manualTrigger",
        "webhook": "n8n-nodes-base.webhook",
    }[trigger]
    wf = {
        "name": name,
        "active": active,
        "nodes": [
            {"id": "n1", "name": "Start", "type": trigger_type, "typeVersion": 1, "position": [0, 0], "parameters": {}},
            {
                "id": "n2",
                "name": "Set",
                "type": "n8n-nodes-base.set",
                "typeVersion": 3,
                "position": [200, 0],
                "parameters": {"values": {"string": [{"name": "greeting", "value": "hello"}]}},
            },
        ],
        "connections": {"Start": {"main": [[{"node": "Set", "type": "main", "index": 0}]]}},
        "settings": {"executionOrder": "v1"},
    }
    wf.update(extra)
    return wf


def write_workflow(directory: Path, filename: str, wf: Dict[str, Any]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / filename
    path.write_text(json.dumps(wf, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def env_for(fake: FakeN8n, workflows_dir: Path, **extra: str) -> Dict[str, str]:
    env = {
        "N8N_URL": fake.url,
        "N8N_API_KEY": API_KEY,
        "WORKFLOWS_DIR": str(workflows_dir),
        "N8N_SECRET_ALLOWLIST": str(workflows_dir / "__no_allowlist__"),
    }
    env.update(extra)
    return env

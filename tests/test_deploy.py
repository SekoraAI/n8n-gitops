import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from fake_n8n import FakeN8n, env_for, make_workflow, write_workflow

import deploy_n8n


def run(argv, env):
    out = io.StringIO()
    with redirect_stdout(out):
        code = deploy_n8n.main(argv, env)
    return code, out.getvalue()


class DeployTestCase(unittest.TestCase):
    fake_kwargs = {}

    def setUp(self):
        self.fake = FakeN8n(page_size=2, **self.fake_kwargs)
        self.addCleanup(self.fake.close)
        self.dir = Path(tempfile.mkdtemp()) / "workflows"
        self.dir.mkdir()
        self.env = env_for(self.fake, self.dir)


class CreateUpdateTests(DeployTestCase):
    def test_create_then_idempotent(self):
        write_workflow(self.dir, "a.json", make_workflow("A"))
        write_workflow(self.dir, "b.json", make_workflow("B", _n8n_gitops={"id": "elsewhere"}))
        code, out = run([], self.env)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.fake.by_name("A")), 1)
        posts = [c for c in self.fake.writes() if c[0] == "POST"]
        self.assertEqual(len(posts), 2)
        for _, _, body in posts:
            self.assertEqual(set(body), {"name", "nodes", "connections", "settings"})
        self.fake.calls.clear()
        code, out = run([], self.env)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.fake.writes(), [], "second run must make no writes")
        self.assertIn("unchanged: 2", out)

    def test_update_existing_by_name(self):
        wf_id = self.fake.add(make_workflow("A"))
        changed = make_workflow("A")
        changed["nodes"][1]["parameters"]["values"]["string"][0]["value"] = "bye"
        write_workflow(self.dir, "a.json", changed)
        code, out = run([], self.env)
        self.assertEqual(code, 0, out)
        self.assertEqual([c[:2] for c in self.fake.writes()], [("PUT", f"/api/v1/workflows/{wf_id}")])
        self.assertIn("changed: nodes", out)

    def test_instance_webhook_ids_are_kept(self):
        # n8n assigns webhookIds to Webhook/Wait/Form nodes on save. A repo file
        # without them must not show as changed, and updates must keep them.
        wf = make_workflow("Hook", trigger="webhook")
        wf["nodes"].append({"id": "n3", "name": "Wait", "type": "n8n-nodes-base.wait", "typeVersion": 1.1,
                            "position": [400, 0], "parameters": {"amount": 3}})
        write_workflow(self.dir, "hook.json", wf)
        code, out = run([], self.env)
        self.assertEqual(code, 0, out)
        stored = self.fake.by_name("Hook")[0]
        ids = {n["name"]: n["webhookId"] for n in stored["nodes"] if n.get("webhookId")}
        self.assertEqual(set(ids), {"Start", "Wait"}, "the fake assigns ids like n8n")

        self.fake.calls.clear()
        code, out = run([], self.env)
        self.assertEqual(self.fake.writes(), [], out)
        self.assertIn("unchanged: 1", out)

        wf["nodes"][1]["parameters"]["values"]["string"][0]["value"] = "bye"
        write_workflow(self.dir, "hook.json", wf)
        code, out = run([], self.env)
        self.assertEqual(code, 0, out)
        (_, _, body), = [c for c in self.fake.writes() if c[0] == "PUT"]
        self.assertEqual({n["name"]: n.get("webhookId") for n in body["nodes"] if n.get("webhookId")}, ids)

        pinned = dict(wf, nodes=[dict(n, webhookId="from-repo") if n["name"] == "Wait" else n for n in wf["nodes"]])
        write_workflow(self.dir, "hook.json", pinned)
        code, out = run([], self.env)
        self.assertIn("changed: nodes", out, "an id set in the repo file wins")
        self.assertEqual(next(n for n in self.fake.by_name("Hook")[0]["nodes"] if n["name"] == "Wait")["webhookId"], "from-repo")

    def test_dry_run_makes_no_writes(self):
        self.fake.add(make_workflow("Old"))
        write_workflow(self.dir, "a.json", make_workflow("A", active=True))
        for argv, env in ((["--dry-run"], self.env), ([], dict(self.env, N8N_DRY_RUN="true"))):
            code, out = run(argv, env)
            self.assertEqual(code, 0, out)
            self.assertIn("create    A", out)
            self.assertIn("Dry run", out)
        self.assertEqual(self.fake.writes(), [])

    def test_duplicate_instance_names_fail_before_writes(self):
        self.fake.add(make_workflow("Dup"))
        self.fake.add(make_workflow("Dup"))
        write_workflow(self.dir, "dup.json", make_workflow("Dup"))
        write_workflow(self.dir, "other.json", make_workflow("Other"))
        code, out = run([], self.env)
        self.assertEqual(code, 1)
        self.assertIn("2 workflows on the instance are named 'Dup'", out)
        self.assertEqual(self.fake.writes(), [])

    def test_match_by_id(self):
        wf_id = self.fake.add(make_workflow("Old Name"))
        write_workflow(self.dir, "a.json", make_workflow("New Name", _n8n_gitops={"id": wf_id}))
        write_workflow(self.dir, "b.json", make_workflow("Fresh", _n8n_gitops={"id": "missing"}))
        code, out = run([], dict(self.env, N8N_MATCH_BY="id"))
        self.assertEqual(code, 0, out)
        self.assertEqual(self.fake.workflows[wf_id]["name"], "New Name")
        self.assertIn("id missing not found", out)
        self.assertIn("new id is", out)

    def test_validation_failure_blocks_deploy(self):
        bad = make_workflow("A")
        del bad["nodes"]
        write_workflow(self.dir, "a.json", bad)
        code, out = run([], self.env)
        self.assertEqual(code, 1)
        self.assertIn("nothing was deployed", out)
        self.assertEqual(self.fake.calls, [])

    def test_missing_config(self):
        write_workflow(self.dir, "a.json", make_workflow("A"))
        env = {"WORKFLOWS_DIR": str(self.dir)}
        code, out = run([], env)
        self.assertEqual(code, 1)
        self.assertIn("N8N_URL", out)
        code, out = run(["--target", "plan", "--dry-run", "--skip-if-unconfigured"], env)
        self.assertEqual(code, 0)
        self.assertIn("Skipped", out)

    def test_plan_target_uses_plan_key(self):
        write_workflow(self.dir, "a.json", make_workflow("A"))
        env = {"WORKFLOWS_DIR": str(self.dir), "N8N_URL": self.fake.url, "N8N_PLAN_API_KEY": "test-api-key"}
        code, out = run(["--target", "plan", "--dry-run"], env)
        self.assertEqual(code, 0, out)

    def test_stops_on_first_failure(self):
        write_workflow(self.dir, "a.json", make_workflow("A", pinData={}))  # extra key is stripped, fine
        write_workflow(self.dir, "b.json", make_workflow("B"))
        original = self.fake._check_body
        self.fake._check_body = lambda body: "boom" if body["name"] == "A" else original(body)
        code, out = run([], self.env)
        self.assertEqual(code, 1)
        self.assertIn("boom", out)
        self.assertIn("not run", out)
        self.assertEqual(self.fake.by_name("B"), [])
        code, out = run(["--continue-on-error"], self.env)
        self.assertEqual(code, 1)
        self.assertEqual(len(self.fake.by_name("B")), 1)

    def test_instance_only_warning(self):
        self.fake.add(make_workflow("Unmanaged"))
        code, out = run([], self.env)
        self.assertEqual(code, 0)
        self.assertIn("'Unmanaged'", out)
        self.assertIn("left untouched", out)


class StrictSettingsTests(DeployTestCase):
    fake_kwargs = {"strict_settings": True}

    def test_retries_without_unknown_settings(self):
        write_workflow(self.dir, "a.json", make_workflow("A", settings={"executionOrder": "v1", "brandNewSetting": 1}))
        code, out = run([], self.env)
        self.assertEqual(code, 0, out)
        self.assertIn("brandNewSetting", out)
        self.assertEqual(self.fake.by_name("A")[0]["settings"], {"executionOrder": "v1"})
        self.fake.calls.clear()
        code, out = run([], self.env)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.fake.writes(), [], "rejected settings must not cause an update on every run")
        self.assertIn("ignoring settings this instance does not store: brandNewSetting", out)


class DraftVersionTests(DeployTestCase):
    fake_kwargs = {"draft_versions": True}

    def test_republishes_active_workflow_after_update(self):
        wf_id = self.fake.add(make_workflow("A"), active=True)
        self.fake.workflows[wf_id]["activeVersionId"] = "v1"
        changed = make_workflow("A", active=True)
        changed["nodes"][1]["parameters"] = {"changed": True}
        write_workflow(self.dir, "a.json", changed)
        code, out = run([], self.env)
        self.assertEqual(code, 0, out)
        self.assertIn("re-published", out)
        wf = self.fake.workflows[wf_id]
        self.assertEqual(wf["activeVersionId"], wf["versionId"])


class ActivationTests(DeployTestCase):
    def test_respect_file(self):
        write_workflow(self.dir, "a.json", make_workflow("A", active=True))
        code, out = run([], self.env)
        self.assertEqual(code, 0, out)
        self.assertTrue(self.fake.by_name("A")[0]["active"])
        write_workflow(self.dir, "a.json", make_workflow("A", active=False))
        run([], self.env)
        self.assertFalse(self.fake.by_name("A")[0]["active"])

    def test_never(self):
        self.fake.add(make_workflow("A"), active=True)
        write_workflow(self.dir, "a.json", make_workflow("A", active=True))
        run([], dict(self.env, N8N_ACTIVATE="never"))
        self.assertFalse(self.fake.by_name("A")[0]["active"])

    def test_ignore(self):
        self.fake.add(make_workflow("A"), active=True)
        write_workflow(self.dir, "a.json", make_workflow("A", active=False))
        run([], dict(self.env, N8N_ACTIVATE="ignore"))
        self.assertTrue(self.fake.by_name("A")[0]["active"])

    def test_always_tolerates_untriggerable(self):
        write_workflow(self.dir, "a.json", make_workflow("Manual", trigger="manual"))
        write_workflow(self.dir, "b.json", make_workflow("Sched"))
        code, out = run([], dict(self.env, N8N_ACTIVATE="always"))
        self.assertEqual(code, 0, out)
        self.assertIn("could not activate", out)
        self.assertTrue(self.fake.by_name("Sched")[0]["active"])

    def test_respect_file_activation_failure_fails(self):
        write_workflow(self.dir, "a.json", make_workflow("Manual", trigger="manual", active=True))
        code, out = run([], self.env)
        self.assertEqual(code, 1)
        self.assertIn("activate FAILED", out)


class PruneTests(DeployTestCase):
    def setUp(self):
        super().setUp()
        write_workflow(self.dir, "keep.json", make_workflow("Keep"))
        self.fake.add(make_workflow("Keep"))
        self.extra = self.fake.add(make_workflow("Extra"), active=True)

    def test_prune_requires_flag_variable(self):
        code, out = run(["--prune", "--confirm-prune"], self.env)
        self.assertEqual(code, 1)
        self.assertIn("N8N_PRUNE=true", out)
        self.assertEqual(self.fake.calls, [])

    def test_confirm_requires_prune(self):
        code, _ = run(["--confirm-prune"], dict(self.env, N8N_PRUNE="true"))
        self.assertEqual(code, 1)

    def test_prune_without_confirm_lists_only(self):
        code, out = run(["--prune"], dict(self.env, N8N_PRUNE="true"))
        self.assertEqual(code, 0, out)
        self.assertIn("Extra", out)
        self.assertIn("listing only", out)
        self.assertNotIn("isArchived", self.fake.workflows[self.extra])

    def test_prune_dry_run(self):
        code, out = run(["--prune", "--confirm-prune", "--dry-run"], dict(self.env, N8N_PRUNE="true"))
        self.assertEqual(code, 0)
        self.assertEqual(self.fake.writes(), [])

    def test_prune_archives(self):
        code, out = run(["--prune", "--confirm-prune"], dict(self.env, N8N_PRUNE="true"))
        self.assertEqual(code, 0, out)
        wf = self.fake.workflows[self.extra]
        self.assertTrue(wf["isArchived"])
        self.assertFalse(wf["active"])
        self.assertIn("archived: Extra", out)

    def test_prune_delete_mode(self):
        code, out = run(["--prune", "--confirm-prune"], dict(self.env, N8N_PRUNE="true", N8N_PRUNE_MODE="delete"))
        self.assertEqual(code, 0, out)
        self.assertNotIn(self.extra, self.fake.workflows)

    def test_prune_respects_filters(self):
        code, out = run(["--prune", "--confirm-prune"], dict(self.env, N8N_PRUNE="true", N8N_EXCLUDE_NAMES="Extra"))
        self.assertEqual(code, 0, out)
        self.assertNotIn("isArchived", self.fake.workflows[self.extra])

    def test_archive_unsupported_message(self):
        self.fake.archive_supported = False
        code, out = run(["--prune", "--confirm-prune"], dict(self.env, N8N_PRUNE="true"))
        self.assertEqual(code, 1)
        self.assertIn("N8N_PRUNE_MODE=delete", out)
        self.assertIn(self.extra, self.fake.workflows)
        self.assertTrue(self.fake.workflows[self.extra]["active"], "failed archive must restore activation")


class CredentialMapTests(DeployTestCase):
    def test_rewrites_references(self):
        wf = make_workflow("A")
        wf["nodes"][1]["credentials"] = {"slackApi": {"id": "dev1", "name": "Slack dev"}}
        wf["nodes"][0]["credentials"] = {"httpHeaderAuth": {"id": "x", "name": "Header dev"}}
        write_workflow(self.dir, "a.json", wf)
        cmap = Path(self.dir.parent / "map.json")
        cmap.write_text(json.dumps({
            "byId": {"dev1": {"id": "prod1", "name": "Slack prod"}},
            "byName": {"Header dev": {"id": "prod2"}},
        }))
        code, out = run([], dict(self.env, N8N_CREDENTIAL_MAP=str(cmap)))
        self.assertEqual(code, 0, out)
        nodes = self.fake.by_name("A")[0]["nodes"]
        self.assertEqual(nodes[1]["credentials"]["slackApi"], {"id": "prod1", "name": "Slack prod"})
        self.assertEqual(nodes[0]["credentials"]["httpHeaderAuth"], {"id": "prod2", "name": "Header dev"})
        self.fake.calls.clear()
        run([], dict(self.env, N8N_CREDENTIAL_MAP=str(cmap)))
        self.assertEqual(self.fake.writes(), [], "mapped deploy must be idempotent")

    def test_invalid_map(self):
        cmap = Path(self.dir.parent / "map.json")
        cmap.write_text(json.dumps({"wrong": {}}))
        code, out = run([], dict(self.env, N8N_CREDENTIAL_MAP=str(cmap)))
        self.assertEqual(code, 1)
        self.assertIn("N8N_CREDENTIAL_MAP", out)


class DriftTests(DeployTestCase):
    def test_drift(self):
        write_workflow(self.dir, "a.json", make_workflow("A"))
        code, out = run(["--check-drift"], self.env)
        self.assertEqual(code, 2)
        self.assertEqual(self.fake.writes(), [])
        run([], self.env)
        code, out = run(["--check-drift"], self.env)
        self.assertEqual(code, 0, out)
        self.fake.add(make_workflow("Unmanaged"))
        self.assertEqual(run(["--check-drift"], self.env)[0], 0)
        self.assertEqual(run(["--check-drift", "--strict-drift"], self.env)[0], 2)


if __name__ == "__main__":
    unittest.main()


def caller_workflow(name, callee, error_workflow=None):
    wf = make_workflow(name)
    wf["nodes"].append(
        {
            "id": "n3",
            "name": "Call",
            "type": "n8n-nodes-base.executeWorkflow",
            "typeVersion": 1.2,
            "position": [400, 0],
            "parameters": {
                "workflowId": {
                    "__rl": True,
                    "mode": "list",
                    "value": "stale-id",
                    "cachedResultName": callee,
                    "cachedResultUrl": "/workflow/stale-id",
                }
            },
        }
    )
    wf["connections"]["Set"] = {"main": [[{"node": "Call", "type": "main", "index": 0}]]}
    if error_workflow:
        wf["settings"]["errorWorkflow"] = error_workflow
    return wf


class WorkflowReferenceTests(DeployTestCase):
    def call_ref(self, name):
        wf = self.fake.by_name(name)[0]
        node = next(n for n in wf["nodes"] if n["name"] == "Call")
        return node["parameters"]["workflowId"]

    def test_callee_created_first_and_reference_resolved(self):
        # File order puts the caller first; deploy must create the callee first.
        write_workflow(self.dir, "a-caller.json", caller_workflow("Caller", "Callee"))
        write_workflow(self.dir, "b-callee.json", make_workflow("Callee"))
        code, out = run([], self.env)
        self.assertEqual(code, 0, out)
        posts = [body["name"] for method, _, body in self.fake.writes() if method == "POST"]
        self.assertEqual(posts, ["Callee", "Caller"])
        callee_id = self.fake.by_name("Callee")[0]["id"]
        ref = self.call_ref("Caller")
        self.assertEqual(ref["value"], callee_id)
        self.assertEqual(ref["cachedResultUrl"], f"/workflow/{callee_id}")
        self.fake.calls.clear()
        code, out = run(["--check-drift"], self.env)
        self.assertEqual(code, 0, out)

    def test_existing_callee_id_used_in_plan(self):
        callee_id = self.fake.add(make_workflow("Callee"))
        wf = caller_workflow("Caller", "Callee")
        resolved = json.loads(json.dumps(wf))
        resolved["nodes"][2]["parameters"]["workflowId"].update(value=callee_id, cachedResultUrl=f"/workflow/{callee_id}")
        self.fake.add(resolved)
        write_workflow(self.dir, "caller.json", wf)
        write_workflow(self.dir, "callee.json", make_workflow("Callee"))
        code, out = run([], self.env)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.fake.writes(), [], "ids differ only by instance resolution: nothing to change")

    def test_error_workflow_by_name_with_cycle(self):
        # The error handler calls a helper whose own error workflow is the handler.
        write_workflow(self.dir, "handler.json", caller_workflow("Handler", "Helper"))
        write_workflow(self.dir, "helper.json", make_workflow("Helper", settings={"executionOrder": "v1", "errorWorkflow": "Handler"}))
        code, out = run([], self.env)
        self.assertEqual(code, 0, out)
        handler_id = self.fake.by_name("Handler")[0]["id"]
        helper = self.fake.by_name("Helper")[0]
        self.assertEqual(helper["settings"]["errorWorkflow"], handler_id)
        self.assertEqual(self.call_ref("Handler")["value"], helper["id"])
        self.fake.calls.clear()
        code, out = run([], self.env)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.fake.writes(), [], "second run must make no writes")

    def test_dry_run_notes_pending_references(self):
        write_workflow(self.dir, "caller.json", caller_workflow("Caller", "Callee"))
        write_workflow(self.dir, "callee.json", make_workflow("Callee"))
        code, out = run(["--dry-run"], self.env)
        self.assertEqual(code, 0, out)
        self.assertIn("references workflow(s) created in this run: Callee", out)
        self.assertLess(out.index("create    Callee"), out.index("create    Caller"))

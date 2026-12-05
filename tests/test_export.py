import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from fake_n8n import FakeN8n, env_for, make_workflow

import export_n8n


def run(argv, env):
    out = io.StringIO()
    with redirect_stdout(out):
        code = export_n8n.main(argv, env)
    return code, out.getvalue()


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeN8n(page_size=2)
        self.addCleanup(self.fake.close)
        self.dir = Path(tempfile.mkdtemp()) / "workflows"
        self.env = env_for(self.fake, self.dir)

    def test_exports_normalized_files(self):
        wf_id = self.fake.add(make_workflow("Daily Report"), active=True, tags=("prod",))
        self.fake.add(make_workflow("Other"))
        code, out = run([], self.env)
        self.assertEqual(code, 0, out)
        path = self.dir / "daily-report.json"
        text = path.read_text(encoding="utf-8")
        self.assertTrue(text.endswith("}\n"))
        data = json.loads(text)
        self.assertEqual(data["_n8n_gitops"], {"id": wf_id})
        self.assertTrue(data["active"])
        self.assertEqual(data["tags"], ["prod"])
        for volatile in ("createdAt", "updatedAt", "versionId", "staticData", "pinData", "id"):
            self.assertNotIn(volatile, data)
        self.assertIn("2 exported", out)
        self.assertEqual(self.fake.writes(), [], "export must never write to n8n")

    def test_second_run_unchanged(self):
        self.fake.add(make_workflow("A"))
        run([], self.env)
        code, out = run([], self.env)
        self.assertEqual(code, 0)
        self.assertIn("0 exported, 1 unchanged", out)

    def test_slug_collision_is_deterministic(self):
        a = self.fake.add(make_workflow("Report!"))
        b = self.fake.add(make_workflow("Report?"))
        run([], self.env)
        names = sorted(p.name for p in self.dir.glob("*.json"))
        self.assertEqual(names, sorted([f"report-{a}.json", f"report-{b}.json"]))

    def test_filters(self):
        self.fake.add(make_workflow("Keep"), tags=("prod",))
        self.fake.add(make_workflow("Drop"), tags=("dev",))
        self.fake.add(make_workflow("tmp-test"), tags=("prod",))
        env = dict(self.env, N8N_INCLUDE_TAGS="prod", N8N_EXCLUDE_NAMES="tmp-*")
        code, out = run([], env)
        self.assertEqual([p.name for p in self.dir.glob("*.json")], ["keep.json"])
        self.assertIn("2 skipped", out)

    def test_archived_skipped(self):
        wf_id = self.fake.add(make_workflow("Old"))
        self.fake.workflows[wf_id]["isArchived"] = True
        run([], self.env)
        self.assertEqual(list(self.dir.glob("*.json")), [])

    def test_dry_run_writes_nothing(self):
        self.fake.add(make_workflow("A"))
        code, out = run(["--dry-run"], self.env)
        self.assertEqual(code, 0)
        self.assertFalse(self.dir.exists())
        self.assertIn("dry run", out)

    def test_n8n_dry_run_does_not_block_export(self):
        self.fake.add(make_workflow("A"))
        code, out = run([], dict(self.env, N8N_DRY_RUN="true"))
        self.assertEqual(code, 0, out)
        self.assertTrue((self.dir / "a.json").exists())

    def test_rename_and_stale(self):
        wf_id = self.fake.add(make_workflow("First Name"))
        gone = self.fake.add(make_workflow("Gone"))
        run([], self.env)
        self.fake.workflows[wf_id]["name"] = "Second Name"
        del self.fake.workflows[gone]
        code, out = run([], self.env)
        self.assertIn("rename", out)
        self.assertIn("stale", out)
        self.assertTrue((self.dir / "gone.json").exists())
        run(["--prune-stale"], self.env)
        self.assertEqual(sorted(p.name for p in self.dir.glob("*.json")), ["second-name.json"])

    def test_keeps_inline_allowlist(self):
        wf_id = self.fake.add(make_workflow("A"))
        run([], self.env)
        path = self.dir / "a.json"
        data = json.loads(path.read_text())
        data["_n8n_gitops"]["allow_secrets"] = ["sha256:0123456789abcdef"]
        path.write_text(json.dumps(data))
        run([], self.env)
        data = json.loads(path.read_text())
        self.assertEqual(data["_n8n_gitops"], {"id": wf_id, "allow_secrets": ["sha256:0123456789abcdef"]})

    def test_missing_config(self):
        code, out = run([], {"WORKFLOWS_DIR": str(self.dir)})
        self.assertEqual(code, 1)
        self.assertIn("N8N_SOURCE_URL or N8N_URL", out)


if __name__ == "__main__":
    unittest.main()


class ExportLayoutTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeN8n(page_size=2)
        self.addCleanup(self.fake.close)
        self.dir = Path(tempfile.mkdtemp()) / "workflows"
        self.env = env_for(self.fake, self.dir)

    def test_keeps_subdirectory_and_names_error_workflow(self):
        handler_id = self.fake.add(make_workflow("Handler"))
        wf_id = self.fake.add(make_workflow("Job", settings={"executionOrder": "v1", "errorWorkflow": handler_id}))
        sub = self.dir / "team"
        sub.mkdir(parents=True)
        (sub / "job.json").write_text(json.dumps({"name": "Job", "_n8n_gitops": {"id": wf_id}}), encoding="utf-8")
        code, out = run([], self.env)
        self.assertEqual(code, 0, out)
        self.assertIn("0 renamed", out)
        data = json.loads((sub / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(data["settings"]["errorWorkflow"], "Handler")
        self.assertFalse((self.dir / "job.json").exists())

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import fake_n8n  # noqa: F401  (adds scripts/ to sys.path)
import open_import_mr as mr


class RecordingClient:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        if self.fail:
            raise RuntimeError("GitLab API POST /repository/commits failed (HTTP 403): forbidden")
        if path == "/merge_requests":
            return {"web_url": "https://gitlab.example.com/group/project/-/merge_requests/1"}
        return {}


def run(argv, env, client=None):
    out = io.StringIO()
    with redirect_stdout(out):
        code = mr.main(argv, env, client=client)
    return code, out.getvalue()


class ImportMrTests(unittest.TestCase):
    def setUp(self):
        root = Path(tempfile.mkdtemp())
        self.before = root / "before"
        self.after = root / "after"
        self.before.mkdir()
        self.after.mkdir()
        (self.before / "same.json").write_text("{}\n")
        (self.after / "same.json").write_text("{}\n")
        (self.before / "changed.json").write_text('{"a": 1}\n')
        (self.after / "changed.json").write_text('{"a": 2}\n')
        (self.before / "removed.json").write_text("{}\n")
        (self.after / "added.json").write_text("{}\n")
        (self.after / ".gitkeep").write_text("")
        self.argv = ["--before", str(self.before), "--after", str(self.after)]
        self.env = {"WORKFLOWS_DIR": "workflows", "CI_DEFAULT_BRANCH": "main"}

    def test_compute_actions(self):
        actions = mr.compute_actions(self.before, self.after, "workflows")
        summary = [(a["action"], a["file_path"]) for a in actions]
        self.assertEqual(
            summary,
            [("create", "workflows/added.json"), ("update", "workflows/changed.json"), ("delete", "workflows/removed.json")],
        )

    def test_no_token_is_artifact_mode(self):
        code, out = run(self.argv, self.env)
        self.assertEqual(code, 0)
        self.assertIn("artifacts", out)

    def test_opens_branch_and_mr(self):
        client = RecordingClient()
        code, out = run(self.argv, self.env, client)
        self.assertEqual(code, 0, out)
        (m1, p1, commit), (m2, p2, merge) = client.calls
        self.assertEqual((m1, p1), ("POST", "/repository/commits"))
        self.assertTrue(commit["branch"].startswith("import/n8n-"))
        self.assertEqual(commit["start_branch"], "main")
        self.assertEqual(len(commit["actions"]), 3)
        self.assertEqual((m2, p2), ("POST", "/merge_requests"))
        self.assertEqual(merge["target_branch"], "main")
        self.assertIn("secrets", merge["description"])
        self.assertIn("merge_requests/1", out)

    def test_no_changes(self):
        client = RecordingClient()
        code, out = run(["--before", str(self.after), "--after", str(self.after)], self.env, client)
        self.assertEqual(code, 0)
        self.assertEqual(client.calls, [])

    def test_api_failure(self):
        code, out = run(self.argv, self.env, RecordingClient(fail=True))
        self.assertEqual(code, 1)
        self.assertIn("403", out)


if __name__ == "__main__":
    unittest.main()

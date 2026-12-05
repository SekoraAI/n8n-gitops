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


class GitHubRecordingClient:
    def __init__(self, fail_pulls=None):
        self.calls = []
        self.fail_pulls = fail_pulls

    def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        if path.startswith("/git/ref/heads/"):
            return {"object": {"sha": "base-sha"}}
        if path.startswith("/git/commits/"):
            return {"tree": {"sha": "base-tree"}}
        if path == "/git/trees":
            return {"sha": "new-tree"}
        if path == "/git/commits":
            return {"sha": "new-commit"}
        if path == "/pulls":
            if self.fail_pulls:
                raise RuntimeError(self.fail_pulls)
            return {"html_url": "https://github.com/acme/flows/pull/7"}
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



class GitHubImportPrTests(unittest.TestCase):
    setUp = ImportMrTests.setUp

    def gh_env(self):
        return {
            "GITHUB_ACTIONS": "true",
            "WORKFLOWS_DIR": "workflows",
            "N8N_DEFAULT_BRANCH": "main",
            "GITHUB_REPOSITORY": "acme/flows",
            "GITHUB_SERVER_URL": "https://github.com",
        }

    def test_no_token_is_artifact_mode(self):
        code, out = run(self.argv, self.gh_env())
        self.assertEqual(code, 0)
        self.assertIn("GITHUB_TOKEN is not set", out)
        self.assertIn("pull request", out)

    def test_opens_branch_and_pr(self):
        client = GitHubRecordingClient()
        code, out = run(self.argv, self.gh_env(), client)
        self.assertEqual(code, 0, out)
        paths = [(m, p) for m, p, _ in client.calls]
        self.assertEqual(
            paths,
            [
                ("GET", "/git/ref/heads/main"),
                ("GET", "/git/commits/base-sha"),
                ("POST", "/git/trees"),
                ("POST", "/git/commits"),
                ("POST", "/git/refs"),
                ("POST", "/pulls"),
            ],
        )
        tree = client.calls[2][2]
        self.assertEqual(tree["base_tree"], "base-tree")
        entries = {e["path"]: e for e in tree["tree"]}
        self.assertIn("content", entries["workflows/added.json"])
        self.assertIn("content", entries["workflows/changed.json"])
        self.assertIsNone(entries["workflows/removed.json"]["sha"])
        self.assertEqual(client.calls[3][2]["parents"], ["base-sha"])
        ref = client.calls[4][2]
        self.assertTrue(ref["ref"].startswith("refs/heads/import/n8n-"))
        self.assertEqual(ref["sha"], "new-commit")
        pr = client.calls[5][2]
        self.assertEqual(pr["base"], "main")
        self.assertEqual("refs/heads/" + pr["head"], ref["ref"])
        self.assertIn("pull/7", out)

    def test_pr_forbidden_gives_hint_and_compare_link(self):
        client = GitHubRecordingClient(fail_pulls="GitHub API POST /pulls failed (HTTP 403): not permitted")
        code, out = run(self.argv, self.gh_env(), client)
        self.assertEqual(code, 1)
        self.assertIn("https://github.com/acme/flows/compare/main...import/n8n-", out)
        self.assertIn("Allow GitHub Actions to create and approve pull requests", out)

    def test_no_changes(self):
        client = GitHubRecordingClient()
        code, _ = run(["--before", str(self.after), "--after", str(self.after)], self.gh_env(), client)
        self.assertEqual(code, 0)
        self.assertEqual(client.calls, [])


if __name__ == "__main__":
    unittest.main()

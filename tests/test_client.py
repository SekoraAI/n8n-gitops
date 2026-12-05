import io
import unittest
from contextlib import redirect_stdout

from fake_n8n import API_KEY, FakeN8n, make_workflow

import n8n_client as nc


class ConfigTests(unittest.TestCase):
    def test_destination_requires_url_and_key(self):
        with self.assertRaises(nc.ConfigError) as ctx:
            nc.Connection.from_env("destination", {})
        self.assertIn("N8N_URL", str(ctx.exception))
        self.assertIn("N8N_API_KEY", str(ctx.exception))

    def test_source_falls_back_to_destination(self):
        conn = nc.Connection.from_env("source", {"N8N_URL": "https://n8n.example.com/", "N8N_API_KEY": "k"})
        self.assertEqual(conn.url, "https://n8n.example.com")
        self.assertEqual(conn.api_key, "k")

    def test_source_overrides(self):
        env = {"N8N_URL": "https://a.example.com", "N8N_API_KEY": "a", "N8N_SOURCE_URL": "https://b.example.com", "N8N_SOURCE_API_KEY": "b"}
        conn = nc.Connection.from_env("source", env)
        self.assertEqual((conn.url, conn.api_key), ("https://b.example.com", "b"))

    def test_plan_role_uses_plan_key(self):
        env = {"N8N_URL": "https://a.example.com", "N8N_PLAN_API_KEY": "p"}
        conn = nc.Connection.from_env("plan", env)
        self.assertEqual(conn.api_key, "p")

    def test_api_suffix_stripped(self):
        with redirect_stdout(io.StringIO()):
            conn = nc.Connection.from_env("destination", {"N8N_URL": "https://n8n.example.com/api/v1", "N8N_API_KEY": "k"})
        self.assertEqual(conn.url, "https://n8n.example.com")

    def test_key_not_in_repr(self):
        conn = nc.Connection.from_env("destination", {"N8N_URL": "https://n8n.example.com", "N8N_API_KEY": "supersecret"})
        self.assertNotIn("supersecret", repr(conn))

    def test_invalid_flag_values(self):
        with self.assertRaises(nc.ConfigError):
            nc.Settings.from_env({"N8N_MATCH_BY": "uuid"})
        with self.assertRaises(nc.ConfigError):
            nc.Settings.from_env({"N8N_PRUNE": "maybe"})

    def test_settings_defaults(self):
        s = nc.Settings.from_env({})
        self.assertEqual((s.match_by, s.activate, s.prune, s.prune_mode), ("name", "respect-file", False, "archive"))


class DotenvTests(unittest.TestCase):
    def test_parse(self):
        text = "# comment\n\nN8N_URL=https://n8n.example.com\nexport A='x y'\nB=\"q # not comment\"\nC=v # comment\nnot a line\n"
        self.assertEqual(
            nc.parse_dotenv(text),
            {"N8N_URL": "https://n8n.example.com", "A": "x y", "B": "q # not comment", "C": "v"},
        )

    def test_load_does_not_override_and_hides_values(self):
        import tempfile
        from pathlib import Path

        path = Path(tempfile.mkdtemp()) / ".env"
        path.write_text("N8N_URL=https://file.example.com\nN8N_API_KEY=filesecret\n", encoding="utf-8")
        env = {"N8N_URL": "https://ci.example.com"}
        out = io.StringIO()
        with redirect_stdout(out):
            used = nc.load_dotenv([Path("/nonexistent/.env"), path], env)
        self.assertEqual(used, path)
        self.assertEqual(env, {"N8N_URL": "https://ci.example.com", "N8N_API_KEY": "filesecret"})
        self.assertIn("N8N_API_KEY", out.getvalue())
        self.assertNotIn("filesecret", out.getvalue())

    def test_no_file(self):
        env = {}
        self.assertIsNone(nc.load_dotenv([], env))
        self.assertEqual(env, {})


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeN8n(page_size=2)
        self.addCleanup(self.fake.close)
        for i in range(5):
            self.fake.add(make_workflow(f"wf {i}"))
        self.client = nc.N8nClient(nc.Connection(url=self.fake.url, api_key=API_KEY))

    def test_pagination_follows_cursor(self):
        workflows = self.client.list_workflows()
        self.assertEqual(len(workflows), 5)
        list_calls = [c for c in self.fake.calls if c[1] == "/api/v1/workflows"]
        self.assertEqual(len(list_calls), 3)

    def test_error_body_surfaced(self):
        bad = nc.N8nClient(nc.Connection(url=self.fake.url, api_key="wrong"))
        with self.assertRaises(nc.N8nApiError) as ctx:
            bad.list_workflows()
        self.assertEqual(ctx.exception.status, 401)
        self.assertIn("unauthorized", ctx.exception.body)
        self.assertNotIn("wrong", str(ctx.exception))

    def test_connection_error(self):
        client = nc.N8nClient(nc.Connection(url="http://127.0.0.1:9", api_key="k", timeout=2))
        with self.assertRaises(nc.N8nApiError) as ctx:
            client.list_workflows()
        self.assertIsNone(ctx.exception.status)

    def test_server_version(self):
        self.assertEqual(self.client.get_server_version(), "1.0.0-fake")


class ApiErrorTests(unittest.TestCase):
    def test_403_on_write_hints_at_scopes(self):
        err = str(nc.N8nApiError("POST", "/workflows", 403, '{"message":"Forbidden"}'))
        self.assertIn("workflow:create", err)
        self.assertIn("--dry-run", err)
        self.assertNotIn("scope", str(nc.N8nApiError("GET", "/workflows", 403, "Forbidden")))
        self.assertNotIn("scope", str(nc.N8nApiError("POST", "/workflows", 400, "bad")))


class HelperTests(unittest.TestCase):
    def test_slugify(self):
        self.assertEqual(nc.slugify("My Workflow: Daily Report!"), "my-workflow-daily-report")
        self.assertEqual(nc.slugify("Café über"), "cafe-uber")
        self.assertEqual(nc.slugify("!!!"), "workflow")

    def test_api_body_is_strict(self):
        wf = make_workflow("x", active=True, id="1", tags=["a"], _n8n_gitops={"id": "1"}, pinData={})
        self.assertEqual(set(nc.api_body(wf)), {"name", "nodes", "connections", "settings"})

    def test_to_repo_format_strips_volatile(self):
        api_wf = dict(make_workflow("x"), id="42", createdAt="t", updatedAt="t", versionId="v", staticData={"a": 1},
                      pinData={"Set": []}, tags=[{"id": "1", "name": "prod"}], meta={"instanceId": "abc"})
        out = nc.to_repo_format(api_wf)
        self.assertEqual(set(out), {"name", "active", "nodes", "connections", "settings", "tags", "_n8n_gitops"})
        self.assertEqual(out["tags"], ["prod"])
        self.assertEqual(out["_n8n_gitops"], {"id": "42"})

    def test_dump_is_stable(self):
        a = nc.dump_workflow({"b": 1, "a": {"d": 2, "c": 1}})
        self.assertEqual(a, '{\n  "a": {\n    "c": 1,\n    "d": 2\n  },\n  "b": 1\n}\n')

    def test_settings_compared_as_subset(self):
        repo = make_workflow("x", settings={"executionOrder": "v1"})
        live = dict(repo, settings={"executionOrder": "v1", "callerPolicy": "workflowsFromSameOwner"})
        self.assertEqual(nc.content_differences(repo, live), [])
        live["settings"]["executionOrder"] = "v0"
        self.assertEqual(nc.content_differences(repo, live), ["settings"])

    def test_filters(self):
        s = nc.Settings(include_tags=["prod"], exclude_names=["tmp-*"])
        self.assertTrue(nc.in_scope("a", ["prod"], s))
        self.assertFalse(nc.in_scope("a", ["dev"], s))
        self.assertFalse(nc.in_scope("tmp-1", ["prod"], s))


if __name__ == "__main__":
    unittest.main()

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from fake_n8n import make_workflow, write_workflow

import validate_workflows as vw
from n8n_client import load_workflow_files

# Fake secrets assembled at runtime so this file itself does not trip scanners.
FAKE_GH = "ghp_" + "a1B2c3D4e5F6g7H8i9J0" * 2
FAKE_JWT = "eyJ" + "hbGciOiJIUzI1NiJ9" + ".eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0" + "." + "dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
FAKE_PEM = "-----BEGIN " + "RSA PRIVATE KEY-----\nMIIB...\n-----END RSA PRIVATE KEY-----"


def run_validate(files, **kwargs):
    return vw.validate_files(files, **kwargs)


class StructureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def load(self):
        return load_workflow_files([self.tmp])

    def test_valid_workflow_passes(self):
        write_workflow(self.tmp, "a.json", make_workflow("A"))
        report = run_validate(self.load())
        self.assertEqual(report.errors, [])

    def test_invalid_json(self):
        (self.tmp / "bad.json").write_text("{not json", encoding="utf-8")
        report = run_validate(self.load())
        self.assertTrue(any("invalid JSON" in e for e in report.errors))

    def test_missing_keys_and_types(self):
        wf = make_workflow("A")
        del wf["connections"]
        del wf["nodes"][1]["type"]
        write_workflow(self.tmp, "a.json", wf)
        errors = run_validate(self.load()).errors
        self.assertTrue(any("missing required key 'connections'" in e for e in errors))
        self.assertTrue(any("has no 'type'" in e for e in errors))

    def test_duplicate_node_names_and_ids(self):
        wf = make_workflow("A")
        wf["nodes"][1]["name"] = "Start"
        wf["nodes"][1]["id"] = "n1"
        wf["connections"] = {}
        write_workflow(self.tmp, "a.json", wf)
        errors = run_validate(self.load()).errors
        self.assertTrue(any("node name 'Start' is used 2 times" in e for e in errors))
        self.assertTrue(any("node id 'n1' is used 2 times" in e for e in errors))

    def test_missing_node_ids_warn(self):
        wf = make_workflow("A")
        for n in wf["nodes"]:
            del n["id"]
        write_workflow(self.tmp, "a.json", wf)
        report = run_validate(self.load())
        self.assertEqual(report.errors, [])
        self.assertTrue(any("no 'id'" in w for w in report.warnings))

    def test_unknown_connection_target(self):
        wf = make_workflow("A")
        wf["connections"]["Start"]["main"][0][0]["node"] = "Nope"
        write_workflow(self.tmp, "a.json", wf)
        self.assertTrue(any("unknown node" in e for e in run_validate(self.load()).errors))

    def test_duplicate_names_across_files(self):
        write_workflow(self.tmp, "a.json", make_workflow("Same"))
        write_workflow(self.tmp, "b.json", make_workflow("Same"))
        self.assertTrue(any("used by 2 files" in e for e in run_validate(self.load(), match_by="name").errors))
        report = run_validate(self.load(), match_by="id")
        self.assertEqual(report.errors, [])
        self.assertTrue(report.warnings)

    def test_hardcoded_url_warning(self):
        wf = make_workflow("A")
        wf["nodes"].append({"id": "n3", "name": "HTTP", "type": "n8n-nodes-base.httpRequest", "parameters": {"url": "http://192.168.1.10/api"}})
        write_workflow(self.tmp, "a.json", wf)
        report = run_validate(self.load())
        self.assertEqual(report.errors, [])
        self.assertTrue(any("private IP" in w for w in report.warnings))


class SecretTests(unittest.TestCase):
    def test_known_formats(self):
        rules = {f.rule for f in vw.scan_secrets({"a": FAKE_GH, "b": FAKE_JWT, "c": FAKE_PEM})}
        self.assertIn("GitHub token", rules)
        self.assertIn("JWT / n8n API key", rules)
        self.assertIn("private key", rules)

    def test_header_parameter_pair(self):
        params = {"headerParameters": {"parameters": [{"name": "X-API-Key", "value": "Zk3pQ9vX2mL7tR4wB8nC1yH6"}]}}
        self.assertEqual(len(vw.scan_secrets(params)), 1)

    def test_expressions_not_flagged(self):
        data = {
            "apiKey": "={{ $env.MY_API_KEY }}",
            "headerParameters": {"parameters": [{"name": "Authorization", "value": "=Bearer {{ $json.token }}"}]},
            "authentication": "predefinedCredentialType",
            "nodeCredentialType": "slackOAuth2Api",
            "url": "https://api.example.com/v1/items",
        }
        self.assertEqual(vw.scan_secrets(data), [])

    def test_auth_scheme_literals(self):
        # Header values like "API-Key <key>" contain a space, which used to hide them.
        for value in ("API-Key 4f1c9e2ab7d35e8f0c6a1b9d2e7f4a3c5b8d1e6f",
                      "Token Zk3pQ9vX2mL7tR4wB8nC1yH6", "Basic dXNlcjpzM2NyZXRQYXNzd29yZDEyMw=="):
            params = {"headerParameters": {"parameters": [{"name": "Authorization", "value": value}]}}
            self.assertEqual(len(vw.scan_secrets(params)), 1, value)
        self.assertEqual(len(vw.scan_secrets({"apiKey": "Key Zk3pQ9vX2mL7tR4wB8nC1yH6"})), 1)

    def test_auth_scheme_non_secrets(self):
        data = {
            "headerParameters": {"parameters": [
                {"name": "Authorization", "value": "=API-Key {{ $json.key }}"},
                {"name": "Authorization", "value": "Bearer short"},
                {"name": "X-Api-Key-Hint", "value": "Paste your API key into the credential"},
            ]},
        }
        self.assertEqual(vw.scan_secrets(data), [])

    def test_bearer_literal(self):
        self.assertEqual(len(vw.scan_secrets({"h": "Bearer abcdefghijklmnopqrstuvwxyz123456"})), 1)

    def test_allowlist_fingerprint_and_regex(self):
        finding = vw.scan_secrets({"a": FAKE_GH})[0]
        tmp = Path(tempfile.mkdtemp()) / "allow"
        tmp.write_text(f"# comment\n{finding.fingerprint}\n", encoding="utf-8")
        self.assertTrue(vw.Allowlist.load(tmp).allows(finding))
        tmp.write_text("^ghp_a1B2\n", encoding="utf-8")
        self.assertTrue(vw.Allowlist.load(tmp).allows(finding))
        self.assertFalse(vw.Allowlist.load(None).allows(finding))

    def test_inline_allowlist_and_cli(self):
        tmp = Path(tempfile.mkdtemp())
        wf = make_workflow("A")
        wf["nodes"][1]["parameters"]["token"] = FAKE_GH
        write_workflow(tmp, "a.json", wf)
        env = {"WORKFLOWS_DIR": str(tmp), "N8N_SECRET_ALLOWLIST": str(tmp / "none")}
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(vw.main([], env), 1)
        self.assertIn("possible secret", out.getvalue())
        self.assertNotIn(FAKE_GH, out.getvalue(), "secret must not be printed in full")
        fp = vw.fingerprint(FAKE_GH)
        wf["_n8n_gitops"] = {"allow_secrets": [fp]}
        write_workflow(tmp, "a.json", wf)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(vw.main([], env), 0)

    def test_empty_dir_ok(self):
        tmp = Path(tempfile.mkdtemp())
        with redirect_stdout(io.StringIO()):
            self.assertEqual(vw.main([str(tmp)], {"N8N_SECRET_ALLOWLIST": str(tmp / "none")}), 0)


if __name__ == "__main__":
    unittest.main()

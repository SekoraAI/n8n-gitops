"""End-to-end drift scenarios: a real Git repository in a temp directory, the
fake n8n server, and the deploy/export scripts. These are the situations
described in DEPLOYMENT.md."""

import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from fake_n8n import FakeN8n, env_for, make_workflow, write_workflow

import deploy_n8n
import export_n8n

GIT = shutil.which("git")


def run(module, argv, env):
    out = io.StringIO()
    with redirect_stdout(out):
        code = module.main(argv, env)
    return code, out.getvalue()


def node(wf, name):
    return next(n for n in wf["nodes"] if n["name"] == name)


@unittest.skipUnless(GIT, "git is not installed")
class DriftScenarioTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeN8n(page_size=10)
        self.addCleanup(self.fake.close)
        self.repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.repo, True)
        self.dir = self.repo / "workflows"
        self.env = env_for(self.fake, self.dir)
        self.git("init", "-q", "-b", "main")
        # The scripts resolve WORKFLOWS_DIR relative to the current directory in CI;
        # here it is absolute, so the cwd only matters for git.
        write_workflow(self.dir, "a.json", make_workflow("A", active=True))
        write_workflow(self.dir, "b.json", make_workflow("B"))
        self.commit("Add A and B")
        self.deploy_ok()
        self.fake.calls.clear()

    # -- helpers -------------------------------------------------------------

    def git(self, *args):
        env = dict(os.environ, GIT_AUTHOR_NAME="Dev", GIT_AUTHOR_EMAIL="dev@example.com",
                   GIT_COMMITTER_NAME="Dev", GIT_COMMITTER_EMAIL="dev@example.com")
        subprocess.run([GIT, "-c", "commit.gpgsign=false", *args], cwd=self.repo, env=env, check=True, capture_output=True)

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def read(self, name):
        return json.loads((self.dir / name).read_text())

    def edit_file(self, name, fn):
        wf = self.read(name)
        fn(wf)
        write_workflow(self.dir, name, wf)

    def live(self, name):
        return self.fake.by_name(name)[0]

    def edit_in_n8n(self, name, fn):
        """What a client does in the n8n UI: change the workflow, which saves a new version."""
        wf = self.live(name)
        fn(wf)
        wf["versionId"] = f"v{int(wf['versionId'][1:]) + 1}"
        wf["updatedAt"] = "2026-12-04T21:13:00.000Z"

    def deploy(self, *argv, **extra_env):
        return run(deploy_n8n, list(argv), dict(self.env, **extra_env))

    def deploy_ok(self, *argv, **extra_env):
        code, out = self.deploy(*argv, **extra_env)
        self.assertEqual(code, 0, out)
        return out

    def sync(self, *argv):
        return run(export_n8n, ["--merge", *argv], self.env)

    # -- scenarios -----------------------------------------------------------

    def test_hotfix_in_n8n_then_unrelated_merge_stops_the_deploy(self):
        """Scenario 1: someone fixes A in n8n; a change to B is merged; the deploy must not overwrite A."""
        self.edit_in_n8n("A", lambda wf: node(wf, "Set")["parameters"]["values"]["string"][0].update(value="hotfix"))
        self.edit_file("b.json", lambda wf: node(wf, "Set")["parameters"].update(note="unrelated"))
        self.commit("Unrelated change to B")

        code, out = self.deploy()
        self.assertEqual(code, deploy_n8n.EXIT_PROTECTED, out)
        self.assertEqual(self.fake.writes(), [], "nothing may be written when the deploy stops")
        # Clear enough for someone who wasn't there:
        self.assertIn("Deploy stopped: 1 workflow(s) were changed directly in n8n", out)
        self.assertIn("'A'", out)
        self.assertIn("last saved in n8n 2026-12-04 21:13 UTC", out)
        self.assertIn("Changed in n8n, compared with the version from commit", out)
        self.assertIn('parameters.values.string[0].value: "hello" → "hotfix"', out)
        self.assertIn("What to do next", out)
        self.assertIn("`import`", out)
        self.assertIn("N8N_OVERWRITE_DRIFT=true", out)
        self.assertNotIn("'B' (", out, "B was not changed in n8n and must not be reported")

        # Bring the fix back into Git with the import job's merge, then deploy.
        code, out = self.sync()
        self.assertEqual(code, 0, out)
        self.assertIn("merge: ", out)
        a = self.read("a.json")
        self.assertEqual(node(a, "Set")["parameters"]["values"]["string"][0]["value"], "hotfix")
        self.assertEqual(node(self.read("b.json"), "Set")["parameters"]["note"], "unrelated",
                         "the merge must not undo B's change, which n8n doesn't have yet")
        self.commit("Bring in the hotfix from n8n")

        self.deploy_ok()
        self.assertEqual(node(self.live("A"), "Set")["parameters"]["values"]["string"][0]["value"], "hotfix")
        self.assertEqual(node(self.live("B"), "Set")["parameters"]["note"], "unrelated")

    def test_same_workflow_changed_in_git_and_in_n8n(self):
        """Scenario 2: the merged commit and the n8n hotfix both touch A, in different places."""
        self.edit_in_n8n("A", lambda wf: node(wf, "Set")["parameters"]["values"]["string"][0].update(value="hotfix"))
        self.edit_file("a.json", lambda wf: node(wf, "Start")["parameters"].update(rule={"interval": [{"field": "hours"}]}))
        self.commit("Run A hourly")

        code, out = self.deploy()
        self.assertEqual(code, deploy_n8n.EXIT_PROTECTED, out)
        self.assertIn("This deploy also changes this workflow since that commit", out)
        self.assertIn("don't overlap, so they can be merged automatically", out)

        self.sync()
        a = self.read("a.json")
        self.assertEqual(node(a, "Set")["parameters"]["values"]["string"][0]["value"], "hotfix")
        self.assertEqual(node(a, "Start")["parameters"]["rule"], {"interval": [{"field": "hours"}]})
        self.commit("Merge hotfix")
        self.deploy_ok()
        live = self.live("A")
        self.assertEqual(node(live, "Set")["parameters"]["values"]["string"][0]["value"], "hotfix")
        self.assertEqual(node(live, "Start")["parameters"]["rule"], {"interval": [{"field": "hours"}]})

    def test_feature_branch_mr_check_and_sync(self):
        """Scenario 3 (merge request): a developer's branch is missing a change made in n8n meanwhile."""
        self.git("checkout", "-q", "-b", "feature")
        self.edit_file("a.json", lambda wf: add_wait(wf))
        self.commit("Add a Wait node")
        self.edit_in_n8n("A", lambda wf: node(wf, "Set")["parameters"]["values"]["string"][0].update(value="client fix"))

        code, out = self.deploy("--dry-run")
        self.assertEqual(code, deploy_n8n.EXIT_PROTECTED, out)
        self.assertIn("This merge request is missing 1 change(s) made directly in n8n", out)
        self.assertIn("python3 scripts/export_n8n.py --merge", out)
        self.assertEqual(self.fake.writes(), [])

        code, out = self.sync()
        self.assertEqual(code, 0, out)
        a = self.read("a.json")
        self.assertIn("Wait", [n["name"] for n in a["nodes"]], "the developer's change is kept")
        self.assertEqual(node(a, "Set")["parameters"]["values"]["string"][0]["value"], "client fix")
        self.commit("Bring in the client's fix")

        code, out = self.deploy("--dry-run")
        self.assertEqual(code, 0, out)
        self.deploy_ok()
        live = self.live("A")
        self.assertIn("Wait", [n["name"] for n in live["nodes"]])
        self.assertEqual(node(live, "Set")["parameters"]["values"]["string"][0]["value"], "client fix")

    def test_conflict_keeps_repo_value_and_is_settled_by_committing(self):
        """Scenario 4: both sides changed the same value. A person decides; committing records it."""
        self.edit_file("a.json", lambda wf: node(wf, "Set")["parameters"]["values"]["string"][0].update(value="dev"))
        self.commit("Dev change")
        self.edit_in_n8n("A", lambda wf: node(wf, "Set")["parameters"]["values"]["string"][0].update(value="client"))

        code, out = self.deploy()
        self.assertEqual(code, deploy_n8n.EXIT_PROTECTED)
        self.assertIn("Both sides changed the same thing", out)
        self.assertIn('repo "dev" / n8n "client"', out)

        code, out = self.sync()
        self.assertEqual(code, 0, out)
        self.assertIn("1 conflict(s)", out)
        a = self.read("a.json")
        self.assertEqual(node(a, "Set")["parameters"]["values"]["string"][0]["value"], "dev")
        self.assertEqual(a["_n8n_gitops"]["merged_n8n_version"], self.live("A")["versionId"])
        self.commit("Keep the dev value")

        self.deploy_ok()
        self.assertEqual(node(self.live("A"), "Set")["parameters"]["values"]["string"][0]["value"], "dev")

        # A new edit in n8n is a new version: the guard checks again.
        self.edit_in_n8n("A", lambda wf: node(wf, "Set")["parameters"].update(note="again"))
        self.edit_file("b.json", lambda wf: wf["settings"].update(timezone="UTC"))
        self.commit("Touch B")
        self.assertEqual(self.deploy()[0], deploy_n8n.EXIT_PROTECTED)

    def test_turned_off_in_n8n_is_protected(self):
        self.live("A")["active"] = False
        self.edit_file("b.json", lambda wf: wf["settings"].update(timezone="UTC"))
        self.commit("Touch B")
        code, out = self.deploy()
        self.assertEqual(code, deploy_n8n.EXIT_PROTECTED, out)
        self.assertIn("workflow turned OFF (deactivated)", out)
        self.sync()
        self.assertFalse(self.read("a.json")["active"])

    def test_override_overwrites(self):
        self.edit_in_n8n("A", lambda wf: node(wf, "Set")["parameters"]["values"]["string"][0].update(value="hotfix"))
        out = self.deploy_ok(N8N_OVERWRITE_DRIFT="true")
        self.assertIn("OVERWRITTEN", out)
        self.assertEqual(node(self.live("A"), "Set")["parameters"]["values"]["string"][0]["value"], "hello")

    def test_repo_ahead_is_not_drift(self):
        """Normal deploys are not affected: n8n runs an older committed version."""
        self.edit_file("a.json", lambda wf: node(wf, "Set")["parameters"].update(note="v2"))
        self.commit("v2")
        self.edit_file("a.json", lambda wf: node(wf, "Set")["parameters"].update(note="v3"))
        self.commit("v3 (v2 was never deployed)")
        self.deploy_ok()
        self.assertEqual(node(self.live("A"), "Set")["parameters"]["note"], "v3")

    def test_sync_keeps_undeployed_repo_changes(self):
        """The import job on the default branch must not undo changes that are merged but not deployed."""
        self.edit_file("b.json", lambda wf: node(wf, "Set")["parameters"].update(note="not deployed yet"))
        self.commit("B change")
        code, out = self.sync()
        self.assertEqual(code, 0, out)
        self.assertEqual(node(self.read("b.json"), "Set")["parameters"]["note"], "not deployed yet")
        self.assertIn("No changes made directly in n8n", out)

    def test_never_from_git(self):
        """A workflow created in the n8n UI with the same name as a new repo file."""
        self.fake.add(make_workflow("C"))
        wf = make_workflow("C")
        node(wf, "Set")["parameters"]["note"] = "from git"
        write_workflow(self.dir, "c.json", wf)
        code, out = self.deploy()
        self.assertEqual(code, deploy_n8n.EXIT_PROTECTED, out)
        self.assertIn("no version of it was ever committed to Git", out)

    def test_credential_map_round_trip(self):
        """With a credential map the merged file keeps the repo's credential references."""
        cmap = self.repo / "map.json"
        cmap.write_text(json.dumps({"byId": {"dev1": {"id": "prod1", "name": "Slack prod"}}}))
        self.env["N8N_CREDENTIAL_MAP"] = str(cmap)
        self.edit_file("a.json", lambda wf: node(wf, "Set").update(credentials={"slackApi": {"id": "dev1", "name": "Slack dev"}}))
        self.commit("Use Slack")
        self.deploy_ok()
        self.assertEqual(node(self.live("A"), "Set")["credentials"]["slackApi"]["id"], "prod1")
        self.deploy_ok()  # live matches the mapped file: no drift

        self.edit_in_n8n("A", lambda wf: node(wf, "Set")["parameters"].update(note="hotfix"))
        self.assertEqual(self.deploy()[0], deploy_n8n.EXIT_PROTECTED)
        self.sync()
        a = self.read("a.json")
        self.assertEqual(node(a, "Set")["parameters"]["note"], "hotfix")
        self.assertEqual(node(a, "Set")["credentials"]["slackApi"], {"id": "dev1", "name": "Slack dev"})
        self.commit("Bring in hotfix")
        self.deploy_ok()

    def test_drift_check_reports_manual_edits(self):
        self.edit_in_n8n("A", lambda wf: node(wf, "Set")["parameters"].update(note="hotfix"))
        code, out = self.deploy("--check-drift")
        self.assertEqual(code, deploy_n8n.EXIT_DRIFT)
        self.assertIn("Drift: 1 workflow(s) were changed directly in n8n", out)
        self.assertIn("changed directly in n8n (see above)", out)

    def test_github_step_summary(self):
        self.edit_in_n8n("A", lambda wf: node(wf, "Set")["parameters"].update(note="hotfix"))
        summary = self.repo / "summary.md"
        self.deploy(GITHUB_STEP_SUMMARY=str(summary))
        self.assertIn("## What to do next", summary.read_text())

    def test_missing_git_blocks_deploy_unless_overridden(self):
        self.edit_file("a.json", lambda wf: node(wf, "Set")["parameters"].update(note="v2"))
        self.commit("v2")
        with mock.patch("git_history.shutil.which", return_value=None):
            code, out = self.deploy()
            self.assertEqual(code, 1)
            self.assertIn("git is not installed", out)
            self.assertEqual(self.fake.writes(), [])
            self.deploy_ok(N8N_OVERWRITE_DRIFT="true")


def add_wait(wf):
    wf["nodes"].append(
        {"id": "n3", "name": "Wait", "type": "n8n-nodes-base.wait", "typeVersion": 1, "position": [400, 0], "parameters": {}}
    )
    wf["connections"]["Set"] = {"main": [[{"node": "Wait", "type": "main", "index": 0}]]}


if __name__ == "__main__":
    unittest.main()

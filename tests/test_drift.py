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

import ci_jobs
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

    def test_hotfix_in_n8n_then_unrelated_merge_skips_only_that_workflow(self):
        """Scenario 1: someone fixes A in n8n; a change to B is merged. A is protected, B is deployed."""
        self.edit_in_n8n("A", lambda wf: node(wf, "Set")["parameters"]["values"]["string"][0].update(value="hotfix"))
        self.edit_file("b.json", lambda wf: node(wf, "Set")["parameters"].update(note="unrelated"))
        self.commit("Unrelated change to B")

        code, out = self.deploy()
        self.assertEqual(code, deploy_n8n.EXIT_PROTECTED, out)
        a_id = self.live("A")["id"]
        self.assertFalse([c for c in self.fake.writes() if a_id in c[1]], "A must not be touched in any way")
        self.assertEqual(node(self.live("A"), "Set")["parameters"]["values"]["string"][0]["value"], "hotfix")
        self.assertEqual(node(self.live("B"), "Set")["parameters"]["note"], "unrelated", "B is deployed")
        # Clear enough for someone who wasn't there:
        self.assertIn("1 workflow(s) not deployed: they were changed directly in n8n", out)
        self.assertIn("Every other workflow is deployed as usual", out)
        self.assertIn("'A'", out)
        self.assertIn("last saved in n8n 2026-12-04 21:13 UTC", out)
        self.assertIn("Changed in n8n since it was deployed from commit", out)
        self.assertIn('parameters.values.string[0].value: "hello" → "hotfix"', out)
        self.assertIn("What to do next", out)
        self.assertIn("`import`", out)
        self.assertIn("N8N_OVERWRITE_DRIFT=true", out)
        self.assertIn("SKIPPED: changed directly in n8n", out)
        self.assertNotIn("'B' (", out, "B was not changed in n8n and must not be reported")

        # Bring the fix back into Git with the import job's merge, then deploy.
        code, out = self.sync()
        self.assertEqual(code, 0, out)
        self.assertIn("merge: ", out)
        a = self.read("a.json")
        self.assertEqual(node(a, "Set")["parameters"]["values"]["string"][0]["value"], "hotfix")
        self.assertEqual(node(self.read("b.json"), "Set")["parameters"]["note"], "unrelated")
        self.commit("Bring in the hotfix from n8n")

        self.deploy_ok()
        self.assertEqual(node(self.live("A"), "Set")["parameters"]["values"]["string"][0]["value"], "hotfix")

    def test_stop_mode_deploys_nothing(self):
        self.edit_in_n8n("A", lambda wf: node(wf, "Set")["parameters"]["values"]["string"][0].update(value="hotfix"))
        self.edit_file("b.json", lambda wf: node(wf, "Set")["parameters"].update(note="unrelated"))
        self.commit("Unrelated change to B")
        code, out = self.deploy(N8N_DRIFT_MODE="stop")
        self.assertEqual(code, deploy_n8n.EXIT_PROTECTED, out)
        self.assertEqual(self.fake.writes(), [], "nothing may be written in stop mode")
        self.assertIn("Deploy stopped: 1 workflow(s) were changed directly in n8n", out)
        self.assertIn("nothing was deployed", out)

    def test_value_changed_in_n8n_twice_is_not_a_conflict(self):
        """Found against real n8n: the same value is changed in n8n, imported, then changed in n8n again."""
        set_value = lambda v: (lambda wf: node(wf, "Set")["parameters"]["values"]["string"][0].update(value=v))  # noqa: E731
        self.edit_in_n8n("A", set_value("hotfix"))
        self.sync()
        self.commit("Bring in hotfix")
        self.deploy_ok()
        self.edit_file("a.json", lambda wf: node(wf, "Start")["parameters"].update(rule={"interval": [{"field": "hours"}]}))
        self.commit("Run hourly (developer)")
        self.edit_in_n8n("A", set_value("client fix"))

        code, out = self.deploy()
        self.assertEqual(code, deploy_n8n.EXIT_PROTECTED, out)
        self.assertNotIn("Both sides changed the same thing", out)
        self.assertIn('"hotfix" → "client fix"', out)
        code, out = self.sync()
        self.assertNotIn("conflict", out)
        a = self.read("a.json")
        self.assertEqual(node(a, "Set")["parameters"]["values"]["string"][0]["value"], "client fix")
        self.assertEqual(node(a, "Start")["parameters"]["rule"], {"interval": [{"field": "hours"}]})
        self.commit("Bring in client fix")
        self.deploy_ok()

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

    def test_merge_request_changes_a_workflow_that_was_changed_in_n8n(self):
        """Scenario 2: the client's change goes to main in its own MR; the developer's MR keeps only their change."""
        self.git("checkout", "-q", "-b", "feature")
        self.edit_file("a.json", lambda wf: add_wait(wf))
        self.commit("Add a Wait node")
        self.edit_in_n8n("A", lambda wf: node(wf, "Set")["parameters"]["values"]["string"][0].update(value="client fix"))

        code, out = self.deploy("--dry-run", "--changed-since", "main")
        self.assertEqual(code, deploy_n8n.EXIT_PROTECTED, out)
        self.assertIn("What this merge request changes: 1 workflow(s)", out)
        self.assertIn("+ node 'Wait' added", out)
        self.assertIn("This merge request changes 1 workflow(s) that were also changed directly in n8n", out)
        self.assertIn("Update this branch from the default branch", out)
        self.assertEqual(self.fake.writes(), [])

        # The import job, on main: its own commit with only the client's change.
        self.git("checkout", "-q", "main")
        code, out = self.sync()
        self.assertEqual(code, 0, out)
        self.assertNotIn("Wait", [n["name"] for n in self.read("a.json")["nodes"]])
        self.commit("Import: client's fix from n8n")

        # The developer updates the branch. The MR now shows only the developer's change.
        self.git("checkout", "-q", "feature")
        self.git("merge", "-q", "--no-edit", "main")
        code, out = self.deploy("--dry-run", "--changed-since", "main")
        self.assertEqual(code, 0, out)
        summary = out[out.index("What this merge request changes"):]
        self.assertIn("+ node 'Wait' added", summary)
        self.assertNotIn("client fix", summary, "the client's change is not part of this merge request")

        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--ff-only", "feature")
        self.deploy_ok()
        live = self.live("A")
        self.assertIn("Wait", [n["name"] for n in live["nodes"]])
        self.assertEqual(node(live, "Set")["parameters"]["values"]["string"][0]["value"], "client fix")

    def test_merge_request_is_not_blocked_by_drift_in_other_workflows(self):
        self.git("checkout", "-q", "-b", "feature")
        self.edit_file("b.json", lambda wf: node(wf, "Set")["parameters"].update(note="mine"))
        self.commit("Change B")
        self.edit_in_n8n("A", lambda wf: node(wf, "Set")["parameters"].update(note="client"))
        code, out = self.deploy("--dry-run", "--changed-since", "main")
        self.assertEqual(code, 0, out)
        self.assertIn("Note: 1 other workflow(s) were changed directly in n8n", out)
        self.assertIn("isn't blocked", out)
        self.assertNotIn("What to do next", out)

    def test_plain_dry_run_reports_all_drift(self):
        self.edit_in_n8n("A", lambda wf: node(wf, "Set")["parameters"].update(note="client"))
        code, out = self.deploy("--dry-run")
        self.assertEqual(code, deploy_n8n.EXIT_PROTECTED, out)
        self.assertIn("Drift: 1 workflow(s) were changed directly in n8n", out)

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

    # -- the deployed-commit tag ----------------------------------------------

    def deploy_tags(self, name):
        return [t["name"] for t in self.live(name).get("tags", []) if t["name"].startswith("gitops:")]

    def head(self):
        return subprocess.run([GIT, "rev-parse", "HEAD"], cwd=self.repo, capture_output=True, text=True).stdout.strip()

    def test_deploy_records_the_commit_as_a_tag(self):
        first = "gitops:" + self.head()[:10]
        self.assertEqual(self.deploy_tags("A"), [first])
        self.assertEqual(self.deploy_tags("B"), [first])
        self.deploy_ok()
        self.assertEqual(self.fake.writes(), [], "a deploy with nothing to do must make no writes, tags included")

        self.edit_file("b.json", lambda wf: node(wf, "Set")["parameters"].update(note="v2"))
        self.commit("B v2")
        self.deploy_ok()
        self.assertEqual(self.deploy_tags("B"), ["gitops:" + self.head()[:10]])
        self.assertEqual(self.deploy_tags("A"), [first], "A's file did not change, so its tag stays")
        self.assertIn(first, self.fake.tags.values())

        self.edit_file("a.json", lambda wf: node(wf, "Set")["parameters"].update(note="v2"))
        self.commit("A v2")
        self.deploy_ok()
        self.assertNotIn(first, self.fake.tags.values(), "a tag no workflow carries is removed")

    def test_deploy_tag_keeps_other_tags_and_stays_out_of_the_repo(self):
        wf = self.live("A")
        self.fake.tags["t-prod"] = "prod"
        wf["tags"].append({"id": "t-prod", "name": "prod"})
        self.edit_file("a.json", lambda wf: node(wf, "Set")["parameters"].update(note="v2"))
        self.commit("A v2")
        self.deploy_ok()
        self.assertEqual(sorted(t["name"] for t in self.live("A")["tags"]), sorted(["prod", "gitops:" + self.head()[:10]]))
        code, out = run(export_n8n, [], self.env)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.read("a.json")["tags"], ["prod"])

    def test_without_tag_permission_the_deploy_still_works(self):
        self.fake.tags_allowed = False
        self.edit_file("a.json", lambda wf: node(wf, "Set")["parameters"].update(note="v2"))
        self.commit("A v2")
        out = self.deploy_ok()
        self.assertIn("could not record the deployed commit as an n8n tag", out)
        self.assertEqual(node(self.live("A"), "Set")["parameters"]["note"], "v2")

    def test_key_that_may_not_set_workflow_tags_leaves_no_tags_behind(self):
        """Seen on a real instance: the key may create tags but not put them on a workflow."""
        self.fake.member_key = True
        for wf in self.fake.workflows.values():  # as if this key had done every deploy
            wf["tags"] = []
        self.fake.tags.clear()
        before = dict(self.fake.tags)
        for note in ("v2", "v3"):
            self.edit_file("a.json", lambda wf: node(wf, "Set")["parameters"].update(note=note))
            self.commit("A " + note)
            out = self.deploy_ok()
            self.assertIn("could not record the deployed commit as an n8n tag", out)
        self.assertEqual(self.fake.tags, before, "no tag may be created when it cannot be attached")
        self.assertEqual(node(self.live("A"), "Set")["parameters"]["note"], "v3")

    def test_tag_that_can_no_longer_be_updated_is_pointed_out(self):
        self.fake.member_key = True  # the first deploy could tag; this key cannot
        self.edit_file("a.json", lambda wf: node(wf, "Set")["parameters"].update(note="v2"))
        self.commit("A v2")
        out = self.deploy_ok()
        self.assertIn('1 deployed workflow(s) still carry an older "gitops:..." tag', out)

    def test_key_that_may_not_delete_tags_reuses_them(self):
        self.fake.tag_delete_allowed = False
        for note in ("v2", "v3", "v4"):
            for name in ("a.json", "b.json"):
                self.edit_file(name, lambda wf: node(wf, "Set")["parameters"].update(note=note))
            self.commit("A and B " + note)
            self.deploy_ok()
        self.assertEqual(list(self.fake.tags.values()), ["gitops:" + self.head()[:10]], "one tag, renamed on every deploy")
        self.assertEqual(self.deploy_tags("A"), ["gitops:" + self.head()[:10]])

        # A and B on different commits, then both deployed together: one tag is
        # renamed, the other cannot be deleted. The deploy still passes.
        self.edit_file("a.json", lambda wf: node(wf, "Set")["parameters"].update(note="v5"))
        self.commit("A v5")
        self.deploy_ok()
        self.assertEqual(len(self.fake.tags), 2)
        for name in ("a.json", "b.json"):
            self.edit_file(name, lambda wf: node(wf, "Set")["parameters"].update(note="v6"))
        self.commit("A and B v6")
        out = self.deploy_ok()
        self.assertIn("could not delete the unused n8n tag", out)
        self.assertEqual(self.deploy_tags("A"), self.deploy_tags("B"))
        self.assertEqual(self.deploy_tags("A"), ["gitops:" + self.head()[:10]])

    def test_uncommitted_changes_are_not_recorded(self):
        before = self.deploy_tags("A")
        self.edit_file("a.json", lambda wf: node(wf, "Set")["parameters"].update(note="not committed"))
        self.deploy_ok()
        self.assertEqual(self.deploy_tags("A"), before)

    def test_only_limits_the_deploy_to_the_given_files(self):
        self.edit_file("a.json", lambda wf: node(wf, "Set")["parameters"].update(note="a2"))
        self.edit_file("b.json", lambda wf: node(wf, "Set")["parameters"].update(note="b2"))
        self.commit("A and B")
        tag_a = self.deploy_tags("A")
        out = self.deploy_ok("--only", str(self.dir / "b.json"))
        self.assertEqual(node(self.live("B"), "Set")["parameters"]["note"], "b2")
        self.assertNotIn("note", node(self.live("A"), "Set")["parameters"])
        self.assertEqual(self.deploy_tags("A"), tag_a)
        self.assertIn(tag_a[0], self.fake.tags.values(), "A's tag must survive a deploy limited to B")
        code, out = self.deploy("--only", str(self.dir / "nope.json"))
        self.assertEqual(code, 1)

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

    # -- one CI job per workflow (scripts/ci_jobs.py) --------------------------

    def ci_jobs(self, *argv, **extra_env):
        """Run the generator for GitHub and return (matrix, log)."""
        output = self.repo / "github-output.txt"
        output.write_text("")
        env = dict(self.env, GITHUB_OUTPUT=str(output), **extra_env)
        code, out = run(ci_jobs, [*argv, "--github"], env)
        self.assertEqual(code, 0, out)
        return json.loads(output.read_text().split("matrix=", 1)[1]), out

    # -- archived or deleted in n8n --------------------------------------------

    def archive_in_n8n(self, name):
        wf = self.live(name)
        wf.update(isArchived=True, active=False, updatedAt="2026-12-05T09:30:00.000Z")

    def creates(self):
        return [c for c in self.fake.writes() if c[0] == "POST" and c[1].endswith("/workflows")]

    def test_archived_in_n8n_is_not_created_again(self):
        """Scenario 11: someone archives A in n8n; a change to B is merged. A stays archived, B is deployed."""
        self.archive_in_n8n("A")
        self.edit_file("b.json", lambda wf: node(wf, "Set")["parameters"].update(note="unrelated"))
        self.commit("Unrelated change to B")

        code, out = self.deploy()
        self.assertEqual(code, deploy_n8n.EXIT_PROTECTED, out)
        self.assertEqual(self.creates(), [])
        self.assertEqual(len(self.fake.by_name("A")), 1)
        self.assertEqual(node(self.live("B"), "Set")["parameters"]["note"], "unrelated", "B is deployed")
        self.assertIn("1 workflow(s) not deployed: they were archived or deleted in n8n", out)
        self.assertIn("Archived in n8n (n8n id wf1, last changed 2026-12-05 09:30 UTC)", out)
        self.assertIn("It should stay removed", out)
        self.assertIn("Unarchive", out)
        self.assertIn("SKIPPED: archived in n8n", out)

        # It keeps being skipped until someone decides.
        code, out = self.deploy()
        self.assertEqual(code, deploy_n8n.EXIT_PROTECTED, out)
        self.assertEqual(self.creates(), [])

    def test_archived_then_restored_in_n8n_deploys_as_usual(self):
        self.archive_in_n8n("A")
        self.assertEqual(self.deploy()[0], deploy_n8n.EXIT_PROTECTED)
        self.fake.by_name("A")[0].update(isArchived=False)
        # Archiving turned it off. Until someone turns it on again, that is a change made in n8n.
        code, out = self.deploy()
        self.assertEqual(code, deploy_n8n.EXIT_PROTECTED, out)
        self.assertIn("workflow turned OFF", out)
        self.fake.by_name("A")[0].update(active=True)
        self.edit_file("a.json", lambda wf: node(wf, "Set")["parameters"].update(note="mine"))
        self.commit("Change A")
        self.deploy_ok()
        self.assertEqual(len(self.fake.by_name("A")), 1)
        self.assertEqual(node(self.live("A"), "Set")["parameters"]["note"], "mine")

    def test_archived_removed_from_git_by_the_import(self):
        self.archive_in_n8n("A")
        code, out = self.sync("--prune-stale", "--report", str(self.repo / "report.md"))
        self.assertEqual(code, 0, out)
        self.assertFalse((self.dir / "a.json").exists())
        self.assertTrue((self.dir / "b.json").exists())
        report = (self.repo / "report.md").read_text()
        self.assertIn("Removed 1 workflow file(s)", report)
        self.assertIn("'A'", report)
        (self.repo / "report.md").unlink()
        self.commit("Import: A was archived in n8n")
        out = self.deploy_ok()
        self.assertEqual(self.creates(), [])

    def test_override_creates_the_archived_workflow_again(self):
        self.archive_in_n8n("A")
        out = self.deploy_ok(N8N_OVERWRITE_DRIFT="true")
        self.assertIn("CREATED AGAIN", out)
        self.assertEqual(len(self.creates()), 1)
        self.assertEqual(len([wf for wf in self.fake.by_name("A") if not wf.get("isArchived")]), 1)
        self.fake.calls.clear()
        self.deploy_ok()
        self.assertEqual(self.creates(), [], "the new copy is matched from now on")

    def test_stop_mode_stops_for_an_archived_workflow(self):
        self.archive_in_n8n("A")
        self.edit_file("b.json", lambda wf: node(wf, "Set")["parameters"].update(note="unrelated"))
        self.commit("Unrelated change to B")
        code, out = self.deploy(N8N_DRIFT_MODE="stop")
        self.assertEqual(code, deploy_n8n.EXIT_PROTECTED, out)
        self.assertIn("Deploy stopped: 1 workflow(s) were archived or deleted in n8n", out)
        self.assertEqual(self.fake.writes(), [])

    def test_merge_request_that_changes_an_archived_workflow_is_blocked_others_are_not(self):
        self.archive_in_n8n("A")
        self.git("checkout", "-q", "-b", "feature-b")
        self.edit_file("b.json", lambda wf: node(wf, "Set")["parameters"].update(note="mine"))
        self.commit("Change B")
        code, out = self.deploy("--dry-run", "--changed-since", "main")
        self.assertEqual(code, 0, out)
        self.assertIn("Note: 1 other workflow(s) were archived or deleted in n8n", out)
        self.assertNotIn("What to do next", out)

        self.edit_file("a.json", lambda wf: node(wf, "Set")["parameters"].update(note="mine"))
        self.commit("Change A")
        code, out = self.deploy("--dry-run", "--changed-since", "main")
        self.assertEqual(code, deploy_n8n.EXIT_PROTECTED, out)
        self.assertIn("This merge request changes 1 workflow(s) that were archived or deleted in n8n", out)
        self.assertEqual(self.fake.writes(), [])

    def test_drift_check_reports_archived(self):
        self.archive_in_n8n("A")
        code, out = self.deploy("--check-drift")
        self.assertEqual(code, deploy_n8n.EXIT_DRIFT, out)
        self.assertIn("Drift: 1 workflow(s) were archived or deleted in n8n", out)
        self.assertNotIn("the repo has changes that are not deployed yet", out)

    def import_ids(self):
        """Run a plain import, so the files carry the ids of their n8n workflows."""
        code, out = run(export_n8n, [], self.env)
        self.assertEqual(code, 0, out)
        self.commit("Import from n8n")
        self.deploy_ok()
        self.fake.calls.clear()

    def test_deleted_in_n8n_is_not_created_again(self):
        self.import_ids()
        gone = self.live("A")["id"]
        del self.fake.workflows[gone]
        code, out = self.deploy()
        self.assertEqual(code, deploy_n8n.EXIT_PROTECTED, out)
        self.assertEqual(self.creates(), [])
        self.assertIn(f"Deleted in n8n. The file says it is n8n workflow {gone}", out)

        matrix, out = self.ci_jobs("deploy")
        self.assertEqual([m["name"] for m in matrix], ["deploy: A"])
        self.assertIn("deleted in n8n: its job fails and the workflow is not created again", out)

        code, out = self.sync("--prune-stale")
        self.assertEqual(code, 0, out)
        self.assertFalse((self.dir / "a.json").exists())
        self.commit("Import: A was deleted in n8n")
        self.deploy_ok()
        self.assertEqual(self.creates(), [])

    def test_renamed_in_n8n_is_not_created_a_second_time(self):
        self.import_ids()
        self.edit_in_n8n("A", lambda wf: wf.update(name="A (client)"))
        code, out = self.deploy()
        self.assertEqual(code, deploy_n8n.EXIT_PROTECTED, out)
        self.assertEqual(self.fake.writes(), [])
        self.assertIn("were changed directly in n8n", out)
        self.assertIn("A (client)", out)

        code, out = self.sync()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.read("a.json")["name"], "A (client)")
        self.commit("Import: renamed in n8n")
        self.deploy_ok()
        self.assertEqual(len(self.fake.workflows), 2)

    def test_renamed_in_git_updates_the_same_workflow(self):
        self.import_ids()
        self.edit_file("a.json", lambda wf: wf.update(name="A v2"))
        self.commit("Rename A")
        self.deploy_ok()
        self.assertEqual(self.creates(), [])
        self.assertEqual(len(self.fake.workflows), 2)
        self.assertTrue(self.fake.by_name("A v2"))

    def test_one_deploy_job_per_workflow_drifted_job_fails_others_deploy(self):
        self.edit_in_n8n("A", lambda wf: node(wf, "Set")["parameters"]["values"]["string"][0].update(value="hotfix"))
        self.edit_file("b.json", lambda wf: node(wf, "Set")["parameters"].update(note="unrelated"))
        write_workflow(self.dir, "c.json", make_workflow("C"))
        self.commit("Change B, add C")

        matrix, out = self.ci_jobs("deploy")
        self.assertEqual(self.fake.writes(), [], "creating the job list must not write to n8n")
        self.assertEqual([m["name"] for m in matrix], ["deploy: A", "deploy: B", "deploy: C"])
        self.assertIn("changed directly in n8n: its job fails and nothing is overwritten", out)

        results = {m["name"]: self.deploy(N8N_ONLY=m["files"]) for m in matrix}
        code, out = results["deploy: A"]
        self.assertEqual(code, deploy_n8n.EXIT_PROTECTED, out)
        self.assertIn("What to do next", out)
        self.assertNotIn("'B'", out)
        self.assertEqual(results["deploy: B"][0], 0, results["deploy: B"][1])
        self.assertEqual(results["deploy: C"][0], 0, results["deploy: C"][1])
        self.assertEqual(node(self.live("A"), "Set")["parameters"]["values"]["string"][0]["value"], "hotfix")
        self.assertEqual(node(self.live("B"), "Set")["parameters"]["note"], "unrelated")
        self.assertTrue(self.fake.by_name("C"))

        # Afterwards only the protected workflow is left.
        matrix, _ = self.ci_jobs("deploy")
        self.assertEqual([m["name"] for m in matrix], ["deploy: A"])

    def test_nothing_to_deploy_is_one_job_that_passes(self):
        matrix, _ = self.ci_jobs("deploy")
        self.assertEqual(matrix, [{"name": "deploy: no workflow changes", "files": ""}])
        self.deploy_ok(N8N_ONLY=matrix[0]["files"])

    def test_one_plan_job_per_workflow_the_merge_request_changes(self):
        self.git("checkout", "-q", "-b", "feature")
        self.edit_file("a.json", lambda wf: node(wf, "Set")["parameters"].update(note="a2"))
        self.edit_file("b.json", lambda wf: node(wf, "Set")["parameters"].update(note="b2"))
        self.commit("Change A and B")
        self.edit_in_n8n("A", lambda wf: node(wf, "Set")["parameters"]["values"]["string"][0].update(value="hotfix"))

        matrix, out = self.ci_jobs("plan", "--changed-since", "main", N8N_PLAN_URL=self.env["N8N_URL"], N8N_PLAN_API_KEY=self.env["N8N_API_KEY"])
        self.assertEqual([m["name"] for m in matrix], ["plan: A", "plan: B"])
        plan_env = dict(N8N_PLAN_URL=self.env["N8N_URL"], N8N_PLAN_API_KEY=self.env["N8N_API_KEY"])
        argv = ["--dry-run", "--target", "plan", "--skip-if-unconfigured", "--changed-since", "main"]
        code, out = self.deploy(*argv, N8N_ONLY=matrix[0]["files"], **plan_env)
        self.assertEqual(code, deploy_n8n.EXIT_PROTECTED, out)
        self.assertIn("What this merge request changes", out)
        self.assertNotIn("'B'", out, "each job only talks about its own workflow")
        code, out = self.deploy(*argv, N8N_ONLY=matrix[1]["files"], **plan_env)
        self.assertEqual(code, 0, out)
        self.assertIn("'B'", out)
        self.assertNotIn("'A'", out)
        self.assertEqual(self.fake.writes(), [])

    def test_plan_jobs_without_a_plan_key_skip(self):
        env = {k: v for k, v in self.env.items() if not k.startswith("N8N_PLAN")}
        output = self.repo / "github-output.txt"
        code, out = run(ci_jobs, ["plan", "--changed-since", "main", "--github"], dict(env, GITHUB_OUTPUT=str(output)))
        self.assertEqual(code, 0, out)
        matrix = json.loads(output.read_text().split("matrix=", 1)[1])
        self.assertEqual(len(matrix), 1)
        self.assertEqual(matrix[0]["files"], "")

    def test_gitlab_child_pipeline_file(self):
        self.edit_file("b.json", lambda wf: node(wf, "Set")["parameters"].update(note="b2"))
        self.commit("Change B")
        target = self.repo / "jobs.yml"
        code, out = run(ci_jobs, ["deploy", "--gitlab", str(target)], dict(self.env, N8N_DEPLOY_WHEN="manual"))
        self.assertEqual(code, 0, out)
        text = target.read_text()
        self.assertIn('"deploy: B":\n  extends: .n8n-deploy-workflow', text)
        self.assertIn("when: manual", text)

    def test_failed_dry_run_creates_no_jobs(self):
        (self.dir / "broken.json").write_text("{not json")
        code, out = run(ci_jobs, ["deploy", "--gitlab", str(self.repo / "jobs.yml")], self.env)
        self.assertEqual(code, 1, out)
        self.assertFalse((self.repo / "jobs.yml").exists())


def add_wait(wf):
    wf["nodes"].append(
        {"id": "n3", "name": "Wait", "type": "n8n-nodes-base.wait", "typeVersion": 1, "position": [400, 0], "parameters": {}}
    )
    wf["connections"]["Set"] = {"main": [[{"node": "Wait", "type": "main", "index": 0}]]}


if __name__ == "__main__":
    unittest.main()

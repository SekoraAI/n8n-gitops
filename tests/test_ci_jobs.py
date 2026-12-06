"""Unit tests for the per-workflow job list (scripts/ci_jobs.py)."""

import json
import unittest

import fake_n8n  # noqa: F401  (puts scripts/ on sys.path)
import ci_jobs


def wf(name, **kw):
    base = {"file": f"workflows/{name.lower()}.json", "name": name, "action": "update", "activation": None,
            "needs_deploy": True, "drift": False, "changed": None}
    base.update(kw)
    return base


def plan(*workflows, configured=True):
    return {"configured": configured, "workflows": list(workflows)}


class ChooseJobsTests(unittest.TestCase):
    def test_deploy_one_job_per_workflow_that_needs_deploying(self):
        jobs = ci_jobs.choose_jobs(plan(wf("A"), wf("B", drift=True), wf("C", action="unchanged", needs_deploy=False)), "deploy", 20)
        self.assertEqual([(j["name"], j["files"], j["status"]) for j in jobs],
                         [("A", ["workflows/a.json"], "ready"), ("B", ["workflows/b.json"], "changed in n8n")])

    def test_archived_or_deleted_in_n8n_is_not_ready(self):
        jobs = ci_jobs.choose_jobs(plan(wf("A", removed="archived"), wf("B", removed="deleted"), wf("C")), "deploy", 20)
        self.assertEqual([j["status"] for j in jobs], ["archived in n8n", "deleted in n8n", "ready"])
        self.assertIn("archived in n8n: its job fails and the workflow is not created again", ci_jobs.overview("deploy", jobs))
        text = ci_jobs.gitlab_pipeline("deploy", jobs, manual=True)
        self.assertIn('"deploy: all 1 workflows without conflicts"', text)
        one = ci_jobs.choose_jobs(plan(wf("A", removed="archived"), wf("C")), "deploy", 1)
        self.assertEqual(one[0]["status"], "archived in n8n")

    def test_plan_one_job_per_workflow_the_merge_request_changes(self):
        jobs = ci_jobs.choose_jobs(plan(wf("A", changed=True), wf("B", changed=False, drift=True)), "plan", 20)
        self.assertEqual([j["name"] for j in jobs], ["A"])

    def test_plan_without_a_known_base_uses_what_needs_deploying(self):
        jobs = ci_jobs.choose_jobs(plan(wf("A"), wf("B", needs_deploy=False)), "plan", 20)
        self.assertEqual([j["name"] for j in jobs], ["A"])

    def test_nothing_to_do_is_one_job_for_everything(self):
        jobs = ci_jobs.choose_jobs(plan(wf("A", action="unchanged", needs_deploy=False)), "deploy", 20)
        self.assertEqual([(j["name"], j["files"]) for j in jobs], [("no workflow changes", [])])

    def test_not_configured_is_one_job(self):
        jobs = ci_jobs.choose_jobs(plan(configured=False), "plan", 20)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["files"], [])

    def test_more_workflows_than_the_limit_is_one_job(self):
        jobs = ci_jobs.choose_jobs(plan(wf("A"), wf("B"), wf("C")), "deploy", 2)
        self.assertEqual([(j["name"], j["files"]) for j in jobs], [("all 3 workflows", [])])
        self.assertEqual(len(ci_jobs.choose_jobs(plan(wf("A")), "deploy", 0)), 1)
        self.assertEqual(ci_jobs.choose_jobs(plan(wf("A")), "deploy", 0)[0]["files"], [])

    def test_stop_mode_is_one_deploy_job(self):
        jobs = ci_jobs.choose_jobs(plan(wf("A"), wf("B")), "deploy", 20, stop_all=True)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(len(ci_jobs.choose_jobs(plan(wf("A", changed=True), wf("B", changed=True)), "plan", 20, stop_all=True)), 2)

    def test_same_name_twice_gets_the_file_in_the_job_name(self):
        jobs = ci_jobs.choose_jobs(plan(wf("A"), wf("A", file="workflows/a2.json")), "deploy", 20)
        self.assertEqual([j["name"] for j in jobs], ["A (workflows/a.json)", "A (workflows/a2.json)"])

    def test_activation_only(self):
        jobs = ci_jobs.choose_jobs(plan(wf("A", action="unchanged", activation="activate")), "deploy", 20)
        self.assertEqual(jobs[0]["action"], "activate")


class OutputTests(unittest.TestCase):
    def setUp(self):
        self.jobs = ci_jobs.choose_jobs(plan(wf("A"), wf('B "quoted": $x', file="workflows/b $1.json", drift=True)), "deploy", 20)

    def test_gitlab_pipeline(self):
        text = ci_jobs.gitlab_pipeline("deploy", self.jobs)
        self.assertIn("  - local: .gitlab/n8n-base.yml", text)
        self.assertIn('"deploy: A":\n  extends: .n8n-deploy-workflow\n  variables:\n    N8N_ONLY: "workflows/a.json"\n', text)
        # Awkward names stay valid YAML, and "$" in a file name is not expanded by GitLab.
        self.assertIn('"deploy: B \\"quoted\\": $x":', text)
        self.assertIn('N8N_ONLY: "workflows/b $$1.json"', text)
        self.assertNotIn("when: manual", text)

    def test_gitlab_manual_adds_a_button_for_everything_without_conflicts(self):
        jobs = ci_jobs.choose_jobs(plan(wf("A"), wf("B", drift=True), wf("C")), "deploy", 20)
        text = ci_jobs.gitlab_pipeline("deploy", jobs, manual=True)
        self.assertEqual(text.count("when: manual"), 4)
        self.assertIn('"deploy: waiting for you to press play":\n  variables:\n    GIT_STRATEGY: "none"\n  script:', text)
        self.assertIn('"deploy: all 2 workflows without conflicts":\n  extends: .n8n-deploy-workflow\n  variables:\n'
                      '    N8N_ONLY: "workflows/a.json\\nworkflows/c.json"\n  when: manual', text)

    def test_gitlab_plan_jobs_are_never_manual_and_carry_the_base(self):
        jobs = ci_jobs.choose_jobs(plan(wf("A", changed=True)), "plan", 20)
        text = ci_jobs.gitlab_pipeline("plan", jobs, changed_since="abc123", manual=True)
        self.assertIn('variables:\n  N8N_PLAN_BASE: "abc123"', text)
        self.assertIn('"plan: A":\n  extends: .n8n-plan-workflow', text)
        self.assertIn("workflow:\n  rules:\n    - when: always", text)
        self.assertNotIn("when: manual", text)

    def test_one_job_for_everything_has_no_file_list(self):
        jobs = ci_jobs.choose_jobs(plan(), "deploy", 20)
        text = ci_jobs.gitlab_pipeline("deploy", jobs)
        self.assertIn('"deploy: no workflow changes":\n  extends: .n8n-deploy-workflow\n', text)
        self.assertNotIn("N8N_ONLY", text)
        self.assertEqual(json.loads(ci_jobs.github_matrix("deploy", jobs)), [{"name": "deploy: no workflow changes", "files": ""}])

    def test_github_matrix(self):
        matrix = json.loads(ci_jobs.github_matrix("deploy", self.jobs))
        self.assertEqual(matrix[0], {"name": "deploy: A", "files": "workflows/a.json"})
        self.assertEqual(matrix[1]["files"], "workflows/b $1.json")

    def test_overview(self):
        text = ci_jobs.overview("deploy", self.jobs)
        self.assertIn("ready", text)
        self.assertIn("changed directly in n8n: its job fails and nothing is overwritten", text)
        self.assertIn("| Workflow | Action | Status |", ci_jobs.overview("deploy", self.jobs, markdown=True))


if __name__ == "__main__":
    unittest.main()

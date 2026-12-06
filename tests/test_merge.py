"""Unit tests for the three-way workflow merge and the readable diff."""

import copy
import unittest

import fake_n8n  # noqa: F401  (puts scripts/ on sys.path)
from fake_n8n import make_workflow
from workflow_diff import describe_changes
from workflow_merge import merge_workflows


def set_value(wf, value):
    wf["nodes"][1]["parameters"]["values"]["string"][0]["value"] = value


def add_node(wf, name, node_id, after="Set"):
    wf["nodes"].append(
        {"id": node_id, "name": name, "type": "n8n-nodes-base.noOp", "typeVersion": 1, "position": [400, 0], "parameters": {}}
    )
    wf["connections"].setdefault(after, {"main": [[]]})["main"][0].append({"node": name, "type": "main", "index": 0})


class MergeTests(unittest.TestCase):
    def setUp(self):
        self.base = make_workflow("A")
        self.ours = copy.deepcopy(self.base)
        self.theirs = copy.deepcopy(self.base)

    def merge(self):
        return merge_workflows(self.base, self.ours, self.theirs)

    def test_only_theirs_changed(self):
        set_value(self.theirs, "hotfix")
        merged, conflicts = self.merge()
        self.assertEqual(conflicts, [])
        self.assertEqual(merged["nodes"][1]["parameters"]["values"]["string"][0]["value"], "hotfix")

    def test_only_ours_changed(self):
        set_value(self.ours, "mine")
        merged, conflicts = self.merge()
        self.assertEqual(conflicts, [])
        self.assertEqual(merged, self.ours)

    def test_different_parameters_of_same_node_merge(self):
        set_value(self.theirs, "hotfix")
        self.ours["nodes"][1]["parameters"]["options"] = {"dotNotation": False}
        merged, conflicts = self.merge()
        self.assertEqual(conflicts, [])
        params = merged["nodes"][1]["parameters"]
        self.assertEqual(params["values"]["string"][0]["value"], "hotfix")
        self.assertEqual(params["options"], {"dotNotation": False})

    def test_same_parameter_conflicts_and_keeps_ours(self):
        set_value(self.theirs, "hotfix")
        set_value(self.ours, "mine")
        merged, conflicts = self.merge()
        self.assertEqual(len(conflicts), 1)
        self.assertIn("node 'Set' > parameters.values", conflicts[0].path)
        self.assertEqual(merged["nodes"][1]["parameters"]["values"]["string"][0]["value"], "mine")

    def test_same_change_on_both_sides_is_not_a_conflict(self):
        set_value(self.theirs, "same")
        set_value(self.ours, "same")
        merged, conflicts = self.merge()
        self.assertEqual(conflicts, [])

    def test_nodes_added_on_both_sides(self):
        add_node(self.ours, "Mine", "n3")
        add_node(self.theirs, "Theirs", "n4")
        merged, conflicts = self.merge()
        self.assertEqual(conflicts, [])
        self.assertEqual([n["name"] for n in merged["nodes"]], ["Start", "Set", "Mine", "Theirs"])
        targets = {t["node"] for t in merged["connections"]["Set"]["main"][0]}
        self.assertEqual(targets, {"Mine", "Theirs"})

    def test_node_removed_by_n8n(self):
        add_node(self.base, "Extra", "n3")
        self.ours = copy.deepcopy(self.base)
        set_value(self.ours, "mine")
        self.theirs = make_workflow("A")  # n8n removed "Extra" and its connection
        merged, conflicts = self.merge()
        self.assertEqual(conflicts, [])
        self.assertNotIn("Extra", [n["name"] for n in merged["nodes"]])
        self.assertNotIn("Set", merged["connections"])

    def test_removed_by_one_side_changed_by_the_other_conflicts(self):
        self.theirs["nodes"].pop(1)
        self.theirs["connections"] = {}
        set_value(self.ours, "mine")
        merged, conflicts = self.merge()
        self.assertEqual(len(conflicts), 1)
        self.assertIn("n8n deleted it", conflicts[0].path)
        self.assertIn("Set", [n["name"] for n in merged["nodes"]])

    def test_rename_in_n8n_keeps_our_new_connection(self):
        self.theirs["nodes"][1]["name"] = "Set greeting"
        self.theirs["connections"] = {"Start": {"main": [[{"node": "Set greeting", "type": "main", "index": 0}]]}}
        add_node(self.ours, "Mine", "n3")
        merged, conflicts = self.merge()
        self.assertEqual(conflicts, [])
        self.assertEqual(merged["nodes"][1]["name"], "Set greeting")
        self.assertEqual(merged["connections"]["Set greeting"]["main"][0][0]["node"], "Mine")
        self.assertEqual(merged["connections"]["Start"]["main"][0][0]["node"], "Set greeting")

    def test_turned_off_in_n8n(self):
        self.base["active"] = self.ours["active"] = True
        self.theirs["active"] = False
        merged, conflicts = self.merge()
        self.assertEqual(conflicts, [])
        self.assertFalse(merged["active"])

    def test_n8n_default_settings_are_not_merged_in(self):
        self.theirs["settings"] = {"executionOrder": "v1", "saveManualExecutions": True, "callerPolicy": "workflowsFromSameOwner"}
        merged, conflicts = self.merge()
        self.assertEqual(merged["settings"], {"executionOrder": "v1"})

    def test_setting_changed_in_n8n(self):
        self.theirs["settings"] = {"executionOrder": "v0"}
        merged, conflicts = self.merge()
        self.assertEqual(merged["settings"], {"executionOrder": "v0"})

    def test_meta_kept(self):
        self.ours["_n8n_gitops"] = {"id": "x", "allow_secrets": ["sha256:1"]}
        set_value(self.theirs, "hotfix")
        merged, _ = self.merge()
        self.assertEqual(merged["_n8n_gitops"], {"id": "x", "allow_secrets": ["sha256:1"]})

    def test_no_base_is_a_conflict(self):
        set_value(self.theirs, "hotfix")
        merged, conflicts = merge_workflows(None, self.ours, self.theirs)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(merged, self.ours)


class DescribeTests(unittest.TestCase):
    def test_parameter_change(self):
        before = make_workflow("A")
        after = copy.deepcopy(before)
        set_value(after, "hotfix")
        lines = describe_changes(before, after)
        self.assertEqual(lines[0], "~ node 'Set' changed:")
        self.assertIn('parameters.values.string[0].value: "hello" → "hotfix"', lines[1])

    def test_nodes_connections_activation(self):
        before = make_workflow("A", active=True)
        after = copy.deepcopy(before)
        after["active"] = False
        add_node(after, "Wait", "n3")
        after["nodes"][1]["disabled"] = True
        lines = describe_changes(before, after)
        self.assertIn("workflow turned OFF (deactivated)", lines)
        self.assertIn("+ node 'Wait' added (n8n-nodes-base.noOp)", lines)
        self.assertIn("+ connection Set → Wait", lines)
        self.assertIn("    disabled", lines)

    def test_moved_only(self):
        before = make_workflow("A")
        after = copy.deepcopy(before)
        after["nodes"][1]["position"] = [999, 999]
        self.assertIn("    moved on the canvas (no other change)", describe_changes(before, after))

    def test_secret_values_hidden(self):
        before = make_workflow("A")
        after = copy.deepcopy(before)
        token = "sk-" + "live-" + "abc123" * 6
        after["nodes"][1]["parameters"]["apiKey"] = token
        after["nodes"][1]["parameters"]["headerValue"] = "Bearer " + "x1" * 15
        text = "\n".join(describe_changes(before, after))
        self.assertNotIn(token, text)
        self.assertNotIn("x1x1x1", text)
        self.assertIn("(value hidden)", text)

    def test_numbers_and_booleans_are_not_quoted(self):
        before = make_workflow("A")
        after = copy.deepcopy(before)
        after["nodes"][1]["parameters"]["retries"] = 2
        after["nodes"][1]["parameters"]["keep"] = True
        text = "\n".join(describe_changes(before, after))
        self.assertIn("parameters.retries: (not set) → 2", text)
        self.assertIn("parameters.keep: (not set) → true", text)

    def test_empty_object_that_gets_entries_is_one_line(self):
        before = make_workflow("A")
        before["nodes"][1]["parameters"]["options"] = {}
        after = copy.deepcopy(before)
        after["nodes"][1]["parameters"]["options"] = {"dotNotation": False}
        self.assertEqual(describe_changes(before, after)[1:], ["    parameters.options.dotNotation: (not set) → false"])
        self.assertEqual(describe_changes(after, before)[1:], ["    parameters.options.dotNotation: false → (not set)"])

    def test_long_values_shortened(self):
        before = make_workflow("A")
        after = copy.deepcopy(before)
        set_value(after, "y" * 500)
        line = describe_changes(before, after)[1]
        self.assertLess(len(line), 150)


if __name__ == "__main__":
    unittest.main()

import json
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
WORKFLOW_PATH = (
    ROOT
    / "work"
    / "mindsync-canvas"
    / "n8n"
    / "workflows"
    / "mindsync-local-canvas.json"
)


class N8nBatchWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = json.loads(WORKFLOW_PATH.read_text(encoding="utf-8"))
        cls.nodes = {node["id"]: node for node in cls.workflow["nodes"]}
        cls.names = {node["name"] for node in cls.workflow["nodes"]}

    def test_workflow_graph_references_only_existing_nodes(self):
        self.assertEqual(len(self.nodes), len(self.workflow["nodes"]))
        for source, channels in self.workflow["connections"].items():
            self.assertIn(source, self.names)
            for branches in channels.values():
                for branch in branches:
                    for edge in branch:
                        self.assertIn(edge["node"], self.names)

    def test_form_exposes_separate_video_batch_path(self):
        options = self.nodes["form-trigger"]["parameters"]["formFields"]["values"][0][
            "fieldOptions"
        ]["values"]
        self.assertIn("video_batch", [item["option"] for item in options])
        first = self.nodes["video-batch-capability-4"]
        fields = {
            item.get("fieldName"): item
            for item in first["parameters"]["formFields"]["values"]
            if item.get("fieldName")
        }
        self.assertTrue(fields["item_1_prompt"]["requiredField"])
        self.assertFalse(fields["item_2_prompt"].get("requiredField", False))
        self.assertEqual(
            [item["option"] for item in fields["item_1_count"]["fieldOptions"]["values"]],
            ["1", "2", "3", "4", "5"],
        )

    def test_model_specific_batch_duration_dropdowns_match_snapshot(self):
        def options(node_id, field_name):
            fields = self.nodes[node_id]["parameters"]["formFields"]["values"]
            field = next(value for value in fields if value.get("fieldName") == field_name)
            return [item["option"] for item in field["fieldOptions"]["values"]]

        self.assertEqual(
            options("video-batch-capability-7", "item_1_duration"),
            ["4", "8", "12"],
        )
        self.assertEqual(
            options("video-batch-capability-4", "item_1_duration"),
            [str(value) for value in range(4, 16)],
        )

    def test_review_and_paid_submit_are_distinct_form_nodes(self):
        prepare = self.nodes["prepare-video-batch-form"]["parameters"]
        submit = self.nodes["submit-video-batch"]["parameters"]
        self.assertEqual(prepare["url"], "http://127.0.0.1:8787/v1/batches/prepare")
        self.assertNotIn("confirm", prepare["jsonBody"])
        self.assertIn("/submit", submit["url"])
        self.assertIn("JSON.stringify($json.body)", submit["jsonBody"])
        confirmation = self.nodes["confirm-video-batch-form"]["parameters"]["formFields"][
            "values"
        ]
        self.assertTrue(any(field.get("fieldName") == "batch_id" for field in confirmation))
        self.assertTrue(any(field.get("fieldName") == "confirm" for field in confirmation))
        review_code = self.nodes["format-video-batch-review"]["parameters"]["jsCode"]
        self.assertIn("@${labels[type]}", review_code)
        self.assertIn("item.count", review_code)

    def test_webhook_requires_prepare_then_reviewed_batch_submit(self):
        code = self.nodes["build-video-batch-webhook"]["parameters"]["jsCode"]
        self.assertIn("stable idempotency_key", code)
        self.assertIn("source.confirm !== true", code)
        self.assertIn("source.batch_id", code)
        self.assertNotIn("confirm: true", self.nodes["prepare-video-batch-webhook"]["parameters"]["jsonBody"])

    def test_batch_polling_waits_only_for_safe_active_states(self):
        rules = self.nodes["route-video-batch-status"]["parameters"]["rules"]["values"]
        serialized = json.dumps(rules, ensure_ascii=False)
        self.assertIn("submitting", serialized)
        self.assertIn("processing", serialized)
        for unsafe in ("submission_unknown", "auth_required", "page_drift", "failed"):
            self.assertNotIn(unsafe, serialized)
        failure_code = self.nodes["failed-video-batch-result"]["parameters"]["jsCode"]
        self.assertIn("throw new Error", failure_code)


if __name__ == "__main__":
    unittest.main()

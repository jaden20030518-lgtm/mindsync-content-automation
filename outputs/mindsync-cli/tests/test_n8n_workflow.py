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
        for field_name in ("brand", "ip_role", "talking_head_number", "generation_attempt"):
            self.assertTrue(fields[field_name]["requiredField"])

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
        self.assertIn("口播${batch.talking_head_number}", review_code)
        self.assertIn("${batch.generation_attempt}", review_code)

    def test_webhook_requires_prepare_then_reviewed_batch_submit(self):
        code = self.nodes["build-video-batch-webhook"]["parameters"]["jsCode"]
        self.assertIn("stable idempotency_key", code)
        self.assertIn("source.confirm !== true", code)
        self.assertIn("source.batch_id", code)
        self.assertIn("talking_head_number", code)
        self.assertIn("generation_attempt", code)
        self.assertNotIn("confirm: true", self.nodes["prepare-video-batch-webhook"]["parameters"]["jsonBody"])

    def test_single_video_form_requires_complete_delivery_name(self):
        video_nodes = [
            node for node_id, node in self.nodes.items() if node_id.startswith("video-capability-")
        ]
        self.assertTrue(video_nodes)
        for node in video_nodes:
            fields = {
                field.get("fieldName"): field
                for field in node["parameters"]["formFields"]["values"]
                if field.get("fieldName")
            }
            for field_name in (
                "brand", "ip_role", "talking_head_number", "segment_number",
                "generation_attempt",
            ):
                self.assertTrue(fields[field_name]["requiredField"])

        normalise = self.nodes["normalise-request"]["parameters"]["jsCode"]
        self.assertIn("body.brand = brand", normalise)
        self.assertIn("body.segment_number = segmentNumber", normalise)
        self.assertIn("body.duration_seconds = effectiveDurationSeconds", normalise)

    def test_batch_polling_waits_only_for_safe_active_states(self):
        self.assertEqual(self.nodes["wait-status"]["parameters"]["amount"], 2)
        self.assertEqual(
            self.nodes["wait-video-batch-status"]["parameters"]["amount"], 2
        )
        rules = self.nodes["route-video-batch-status"]["parameters"]["rules"]["values"]
        serialized = json.dumps(rules, ensure_ascii=False)
        self.assertIn("submitting", serialized)
        self.assertIn("processing", serialized)
        for unsafe in ("submission_unknown", "auth_required", "page_drift", "failed"):
            self.assertNotIn(unsafe, serialized)
        failure_code = self.nodes["failed-video-batch-result"]["parameters"]["jsCode"]
        self.assertIn("throw new Error", failure_code)

    def test_feishu_extraction_continues_into_reviewed_video_batch(self):
        expected = {
            "feishu-video-batch-model-form",
            "route-feishu-video-batch-model",
            "build-feishu-video-batch-review",
            "prepare-feishu-video-batch",
            "stage-video-batch",
        }
        self.assertTrue(expected.issubset(self.nodes))
        prepare = self.nodes["prepare-feishu-video-batch"]["parameters"]
        self.assertEqual(
            prepare["url"],
            "http://127.0.0.1:8787/v1/feishu/video-batches/prepare",
        )
        self.assertNotIn("confirm", prepare["jsonBody"])
        code = self.nodes["build-feishu-video-batch-review"]["parameters"]["jsCode"]
        self.assertIn("extract_id", code)
        self.assertIn("source_rows", code)
        self.assertIn("reference_mode", code)
        self.assertIn("base_image", code)
        self.assertIn("face_image", code)
        self.assertIn("motion_video", code)
        self.assertIn("voice_audio", code)
        self.assertIn("mindsync_reference_mode", code)
        self.assertIn("ip_style", code)
        self.assertIn("speech_rate", code)
        self.assertNotIn("body.duration_seconds", code)
        self.assertIn("brand", code)
        self.assertIn("talking_head_number", code)
        self.assertIn("generation_attempt", code)
        self.assertIn(r"split(/[,，\s]+/)", code)

        connections = self.workflow["connections"]
        self.assertEqual(
            connections["飞书提取结果（需审核）"]["main"][0][0]["node"],
            "选择飞书批量视频模型",
        )
        self.assertEqual(
            connections["保存飞书批量审核计划"]["main"][0][0]["node"],
            "上传素材并生成面板预览",
        )
        self.assertEqual(
            connections["上传素材并生成面板预览"]["main"][0][0]["node"],
            "显示批量审核摘要",
        )
        stage = self.nodes["stage-video-batch"]["parameters"]
        self.assertIn("/stage", stage["url"])
        self.assertIn("allow_upload", stage["jsonBody"])
        review_code = self.nodes["format-video-batch-review"]["parameters"]["jsCode"]
        self.assertIn("preview_url", review_code)
        self.assertIn("panel_screenshot", review_code)

    def test_local_xlsx_extraction_reuses_reviewed_batch_path(self):
        self.assertIn("xlsx-extract-form", self.nodes)
        self.assertIn("extract-xlsx-scripts", self.nodes)
        options = self.nodes["form-trigger"]["parameters"]["formFields"]["values"][0][
            "fieldOptions"
        ]["values"]
        self.assertIn("xlsx_extract", [item["option"] for item in options])
        request = self.nodes["extract-xlsx-scripts"]["parameters"]
        self.assertEqual(request["url"], "http://127.0.0.1:8787/v1/xlsx/extract")
        self.assertIn("xlsx_extract", request["jsonBody"])
        result_code = self.nodes["feishu-result"]["parameters"]["jsCode"]
        self.assertIn("skipped_custom_rows", result_code)
        self.assertIn("工作表图片已忽略", result_code)
        connections = self.workflow["connections"]
        self.assertEqual(
            connections["读取 XLSX 口播"]["main"][0][0]["node"],
            "飞书提取结果（需审核）",
        )

    def test_xlsx_batch_defaults_to_ip_filtered_rows(self):
        capability_nodes = [
            node
            for node_id, node in self.nodes.items()
            if node_id.startswith("feishu-video-batch-capability-")
        ]
        self.assertTrue(capability_nodes)
        for node in capability_nodes:
            fields = node["parameters"]["formFields"]["values"]
            source_rows = next(
                field for field in fields if field.get("fieldName") == "source_rows"
            )
            self.assertEqual(source_rows.get("defaultValue"), "")
            self.assertIn("留空则自动按明星/IP筛选", source_rows["fieldLabel"])

    def test_xlsx_extraction_does_not_also_enter_paid_generation_route(self):
        rules = self.nodes["route-after-normalise"]["parameters"]["rules"]["values"]
        self.assertEqual(len(rules), 3)
        for rule in rules:
            expression = rule["conditions"]["conditions"][0]["leftValue"]
            self.assertIn("$json.feishu", expression)
            self.assertIn("$json.xlsx_extract", expression)


if __name__ == "__main__":
    unittest.main()

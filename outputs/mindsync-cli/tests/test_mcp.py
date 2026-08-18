import contextlib
import importlib.metadata
import io
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import mindsync_mcp


ROOT = Path(__file__).resolve().parents[1]


class McpProtocolTests(unittest.TestCase):
    def rpc_call(self, name, arguments=None, request_id=1):
        return mindsync_mcp._handle(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments or {}},
            }
        )

    def test_tool_catalog_contains_expected_tools(self):
        names = {tool["name"] for tool in mindsync_mcp.TOOLS}
        self.assertEqual(
            names,
            {
                "doctor",
                "doctor_image",
                "doctor_remove_subtitles",
                "prepare_remove_subtitles",
                "remove_subtitles",
                "status_latest_remove_subtitles",
                "download_latest_remove_subtitles",
                "list_person_assets",
                "download_person_asset",
                "match_xlsx_person_assets",
                "benchmark_recent_downloads",
                "prepare_video",
                "generate_video",
                "prepare_video_batch",
                "stage_video_batch",
                "cancel_video_batch_stage",
                "submit_video_batch",
                "get_video_batch",
                "compile_script_prompts",
                "get_script_compilation",
                "download_latest_video",
                "status_latest_video",
                "prepare_image",
                "generate_image",
                "download_latest_image",
                "status_latest_image",
            },
        )

    def test_package_cli_and_server_versions_match(self):
        packaged = importlib.metadata.version("mindsync-video-cli")
        self.assertEqual(packaged, mindsync_mcp.mindsync_cli.__version__)
        self.assertEqual(packaged, mindsync_mcp.SERVER_VERSION)

    def test_tool_schemas_are_closed_and_annotated(self):
        for tool in mindsync_mcp.TOOLS:
            schema = tool["inputSchema"]
            self.assertEqual(schema["type"], "object")
            self.assertFalse(schema["additionalProperties"])
            self.assertIn("annotations", tool)
            self.assertIn("readOnlyHint", tool["annotations"])
            self.assertIn("destructiveHint", tool["annotations"])
            self.assertIn("idempotentHint", tool["annotations"])
            self.assertIn("openWorldHint", tool["annotations"])
            self.assertEqual(tool["outputSchema"]["type"], "object")

    def test_generation_defaults_and_bounds_are_explicit(self):
        for name in ("prepare_video", "generate_video"):
            properties = next(tool for tool in mindsync_mcp.TOOLS if tool["name"] == name)[
                "inputSchema"
            ]["properties"]
            self.assertEqual(properties["model"]["default"], "Seedance 2.0 Fast")
            self.assertEqual(properties["reference_mode"]["default"], "全能参考")
            self.assertEqual(properties["resolution"]["default"], "720p")
            self.assertEqual(properties["ratio"]["default"], "9:16")
            self.assertEqual(properties["duration_seconds"]["default"], 4)
            self.assertEqual(properties["count"]["default"], 1)
            self.assertIn("preview_out", properties)
        generated = next(tool for tool in mindsync_mcp.TOOLS if tool["name"] == "generate_video")
        wait = generated["inputSchema"]["properties"]["wait_seconds"]
        self.assertEqual(wait["default"], mindsync_mcp.DEFAULT_WAIT_SECONDS)
        self.assertEqual(wait["maximum"], mindsync_mcp.MAX_WAIT_SECONDS)

        runtime = mindsync_mcp._args({})
        self.assertEqual(runtime.profile, mindsync_mcp.DEFAULT_PROFILE)
        self.assertEqual(runtime.model, "Seedance 2.0 Fast")
        self.assertEqual(runtime.reference_mode, "全能参考")
        self.assertEqual(runtime.resolution, "720p")
        self.assertEqual(runtime.duration_seconds, 4)
        self.assertEqual(runtime.count, 1)
        self.assertEqual(runtime.wait_seconds, 5)

    def test_image_generation_defaults_are_explicit(self):
        for name in ("prepare_image", "generate_image"):
            properties = next(tool for tool in mindsync_mcp.TOOLS if tool["name"] == name)[
                "inputSchema"
            ]["properties"]
            self.assertEqual(properties["model"]["default"], "Doubao-Seedream-5.0-Pro")
            self.assertEqual(properties["ratio"]["default"], "9:16")
            self.assertEqual(properties["resolution"]["default"], "2K")
            self.assertEqual(properties["count"]["default"], 1)
        runtime = mindsync_mcp._args(
            {}, model="Doubao-Seedream-5.0-Pro", ratio="9:16", resolution="2K", count=1
        )
        self.assertEqual(runtime.count, 1)

    def test_initialize_and_tools_list(self):
        initialized = mindsync_mcp._handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05"},
            }
        )
        self.assertEqual(initialized["result"]["serverInfo"]["name"], "mindsync-video")
        instructions = initialized["result"]["instructions"]
        self.assertIn("doctor", instructions[:512])
        self.assertIn("confirm=true", instructions[:512])
        self.assertIn("不要", instructions[:512])
        listed = mindsync_mcp._handle(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
        )
        self.assertEqual(len(listed["result"]["tools"]), 26)
        self.assertEqual(listed["result"]["tools"][0]["name"], "doctor")

    def test_generate_without_confirmation_fails_before_browser_launch(self):
        response = self.rpc_call("generate_video", {"prompt": "test", "confirm": False}, 3)
        result = response["result"]
        self.assertTrue(result["isError"])
        self.assertEqual(result["structuredContent"]["error"]["code"], "CONFIRMATION_REQUIRED")

    def test_generate_image_without_confirmation_fails_before_browser_launch(self):
        response = self.rpc_call("generate_image", {"prompt": "cat", "confirm": False}, 4)
        result = response["result"]
        self.assertTrue(result["isError"])
        self.assertEqual(result["structuredContent"]["error"]["code"], "CONFIRMATION_REQUIRED")

    def test_wrong_boolean_types_are_rejected_before_dispatch(self):
        cases = [
            ("generate_video", {"prompt": "x", "confirm": "false"}, "command_generate"),
            ("generate_image", {"prompt": "x", "confirm": 1}, "command_generate_image"),
            ("prepare_video", {"prompt": "x", "allow_upload": "false"}, "command_prepare"),
            ("download_latest_video", {"out": "/tmp/out", "force": "false"}, "command_download_latest"),
            ("download_person_asset", {"asset_id": "asset-20260715130433-vswhm", "force": "false"}, "command_download_person_asset"),
            ("remove_subtitles", {"video": "/tmp/a.mp4", "allow_upload": "true", "confirm": True}, "command_remove_subtitles"),
        ]
        for name, arguments, target in cases:
            with self.subTest(name=name), patch.object(mindsync_mcp.mindsync_cli, target) as backend:
                response = self.rpc_call(name, arguments)
                self.assertIn("error", response)
                self.assertEqual(response["error"]["code"], -32602)
                backend.assert_not_called()

    def test_schema_required_ranges_arrays_and_unknown_fields_are_enforced(self):
        cases = [
            ("prepare_video", {}, "required"),
            ("prepare_video", {"prompt": "x", "bogus": 1}, "unknown"),
            ("prepare_video", {"prompt": "x", "duration_seconds": True}, "integer"),
            ("prepare_video", {"prompt": "x", "duration_seconds": 3}, "minimum"),
            ("prepare_video", {"prompt": "x", "count": 6}, "maximum"),
            ("prepare_video", {"prompt": "x", "asset": [1]}, "string"),
            ("prepare_video_batch", {"ip_role": "李诞", "items": [{"prompt": "x", "duration_seconds": 4}], "idempotency_key": "batch", "asset": ["x"] * 11}, "maximum"),
            ("prepare_image", {"prompt": "x", "ratio": "5:7"}, "allowed"),
            ("generate_video", {"prompt": "x", "confirm": True, "wait_seconds": 46}, "maximum"),
            ("download_person_asset", {"asset_id": "../../private"}, "format"),
            ("list_person_assets", {"limit": 201}, "maximum"),
            ("match_xlsx_person_assets", {"xlsx": "/tmp/a.xlsx", "fetch_limit": 11}, "maximum"),
            ("match_xlsx_person_assets", {"xlsx": "/tmp/a.xlsx", "threshold": 1.1}, "maximum"),
            ("remove_subtitles", {"video": "/tmp/a.mp4", "confirm": True}, "required"),
        ]
        for name, arguments, _label in cases:
            with self.subTest(name=name, arguments=arguments):
                response = self.rpc_call(name, arguments)
                self.assertIn("error", response)
                self.assertEqual(response["error"]["code"], -32602)

    def test_model_specific_video_durations_are_validated(self):
        with patch.object(mindsync_mcp.mindsync_cli, "command_prepare") as backend:
            backend.return_value = {"ok": True, "status": "prepared"}
            accepted = self.rpc_call(
                "prepare_video",
                {
                    "prompt": "x",
                    "model": "Seedance 2.5 支持全能参考 / 首尾帧 new",
                    "duration_seconds": 30,
                },
            )
            self.assertNotIn("error", accepted)
            backend.assert_called_once()

        rejected = self.rpc_call(
            "prepare_video",
            {
                "prompt": "x",
                "model": "Sora-2 仅支持首尾帧",
                "duration_seconds": 6,
            },
        )
        self.assertEqual(rejected["error"]["code"], -32602)

        batch_rejected = self.rpc_call(
            "prepare_video_batch",
            {
                "ip_role": "李诞",
                "model": "Sora-2 仅支持首尾帧",
                "reference_mode": "首尾帧",
                "items": [{"prompt": "第一段", "duration_seconds": 6}],
                "idempotency_key": "review-script-7",
            },
        )
        self.assertEqual(batch_rejected["error"]["code"], -32602)

    def test_batch_tools_use_reviewed_loopback_bridge_flow(self):
        batch_id = "a" * 32
        prepared_response = MagicMock()
        prepared_response.__enter__.return_value.read.return_value = json.dumps(
            {"id": batch_id, "status": "review_required"}
        ).encode()
        staged_response = MagicMock()
        staged_response.__enter__.return_value.read.return_value = json.dumps(
            {"id": batch_id, "status": "review_required", "staged": True}
        ).encode()
        submitted_response = MagicMock()
        submitted_response.__enter__.return_value.read.return_value = json.dumps(
            {"id": batch_id, "status": "submitting"}
        ).encode()
        status_response = MagicMock()
        status_response.__enter__.return_value.read.return_value = json.dumps(
            {"id": batch_id, "status": "processing", "items": []}
        ).encode()
        arguments = {
            "ip_role": "李诞",
            "brand": "燕之坊",
            "talking_head_number": 1,
            "generation_attempt": 2,
            "asset": ["/allowed/图片1.png", "/allowed/视频1.mp4"],
            "items": [{"name": "第一段", "prompt": "提示词", "duration_seconds": 13}],
            "idempotency_key": "review-script-7",
        }
        with patch.object(
            mindsync_mcp,
            "urlopen",
            side_effect=[prepared_response, staged_response, submitted_response, status_response],
        ) as opened:
            prepared = self.rpc_call("prepare_video_batch", arguments)
            staged = self.rpc_call(
                "stage_video_batch", {"batch_id": batch_id, "allow_upload": True}
            )
            submitted = self.rpc_call(
                "submit_video_batch", {"batch_id": batch_id, "confirm": True}
            )
            current = self.rpc_call("get_video_batch", {"batch_id": batch_id})
        self.assertFalse(prepared["result"]["isError"])
        self.assertFalse(staged["result"]["isError"])
        self.assertFalse(submitted["result"]["isError"])
        self.assertFalse(current["result"]["isError"])
        prepare_request = opened.call_args_list[0].args[0]
        self.assertEqual(prepare_request.get_header("Idempotency-key"), "review-script-7")
        prepare_body = json.loads(prepare_request.data)
        self.assertEqual(prepare_body["assets"], arguments["asset"])
        self.assertEqual(prepare_body["brand"], "燕之坊")
        self.assertEqual(prepare_body["talking_head_number"], 1)
        self.assertEqual(prepare_body["generation_attempt"], 2)
        self.assertNotIn("asset", prepare_body)
        self.assertNotIn("idempotency_key", prepare_body)
        self.assertTrue(json.loads(opened.call_args_list[1].args[0].data)["allow_upload"])
        self.assertTrue(json.loads(opened.call_args_list[2].args[0].data)["confirm"])
        self.assertEqual(opened.call_args_list[3].args[0].get_method(), "GET")

    def test_batch_stage_requires_boolean_upload_confirmation(self):
        batch_id = "e" * 32
        with patch.object(mindsync_mcp, "urlopen") as opened:
            response = self.rpc_call(
                "stage_video_batch", {"batch_id": batch_id, "allow_upload": False}
            )
        self.assertTrue(response["result"]["isError"])
        self.assertEqual(
            response["result"]["structuredContent"]["error"]["code"],
            "UPLOAD_CONFIRMATION_REQUIRED",
        )
        opened.assert_not_called()

    def test_script_compiler_tools_use_review_only_bridge_endpoints(self):
        compilation_id = "d" * 24
        compiled_response = MagicMock()
        compiled_response.__enter__.return_value.read.return_value = json.dumps(
            {"id": compilation_id, "review_required": True, "segments": []}
        ).encode()
        loaded_response = MagicMock()
        loaded_response.__enter__.return_value.read.return_value = json.dumps(
            {"id": compilation_id, "review_required": True, "segments": []}
        ).encode()
        arguments = {
            "script": "原样台词。",
            "celebrity": "李诞",
            "reference_mode": "none",
            "reference_assets": {
                "base_image": "@图片1",
                "face_image": None,
                "motion_video": None,
                "voice_audio": "@音频1",
            },
            "duration_seconds": 5,
        }
        with patch.object(
            mindsync_mcp, "urlopen", side_effect=[compiled_response, loaded_response]
        ) as opened:
            compiled = self.rpc_call("compile_script_prompts", arguments)
            loaded = self.rpc_call(
                "get_script_compilation", {"compilation_id": compilation_id}
            )
        self.assertFalse(compiled["result"]["isError"])
        self.assertFalse(loaded["result"]["isError"])
        compile_request = opened.call_args_list[0].args[0]
        self.assertTrue(compile_request.full_url.endswith("/v1/scripts/compile"))
        self.assertNotIn("confirm", json.loads(compile_request.data))
        self.assertTrue(
            opened.call_args_list[1].args[0].full_url.endswith(
                f"/v1/scripts/compilations/{compilation_id}"
            )
        )

    def test_batch_submit_requires_a_separate_boolean_confirmation(self):
        batch_id = "b" * 32
        with patch.object(mindsync_mcp, "urlopen") as opened:
            response = self.rpc_call(
                "submit_video_batch", {"batch_id": batch_id, "confirm": False}
            )
        self.assertTrue(response["result"]["isError"])
        self.assertEqual(
            response["result"]["structuredContent"]["error"]["code"],
            "CONFIRMATION_REQUIRED",
        )
        opened.assert_not_called()

    def test_batch_bridge_rejects_non_loopback_url_before_network_access(self):
        with (
            patch.dict(mindsync_mcp.os.environ, {"MINDSYNC_BRIDGE_URL": "https://example.com"}),
            patch.object(mindsync_mcp, "urlopen") as opened,
        ):
            response = self.rpc_call("get_video_batch", {"batch_id": "c" * 32})
        self.assertTrue(response["result"]["isError"])
        self.assertEqual(
            response["result"]["structuredContent"]["error"]["code"],
            "BRIDGE_URL_REJECTED",
        )
        opened.assert_not_called()

    def test_invalid_rpc_envelopes_and_params_return_protocol_errors(self):
        self.assertEqual(mindsync_mcp._handle([])["error"]["code"], -32600)
        self.assertEqual(
            mindsync_mcp._handle({"jsonrpc": "1.0", "id": 1, "method": "ping"})["error"]["code"],
            -32600,
        )
        self.assertEqual(
            mindsync_mcp._handle(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": []}
            )["error"]["code"],
            -32602,
        )
        self.assertEqual(
            self.rpc_call("does_not_exist", {})["error"]["code"],
            -32602,
        )

    def test_string_and_finite_numeric_request_ids_are_preserved(self):
        for request_id in ("", "request-1", 0, 1.5):
            with self.subTest(request_id=request_id):
                response = mindsync_mcp._handle(
                    {"jsonrpc": "2.0", "id": request_id, "method": "ping", "params": {}}
                )
                self.assertEqual(response["id"], request_id)
        response = mindsync_mcp._handle(
            {"jsonrpc": "2.0", "id": float("inf"), "method": "ping", "params": {}}
        )
        self.assertEqual(response["error"]["code"], -32600)

    def test_notifications_never_reply_or_dispatch(self):
        with patch.object(mindsync_mcp.mindsync_cli, "command_generate") as backend:
            self.assertIsNone(
                mindsync_mcp._handle(
                    {
                        "jsonrpc": "2.0",
                        "method": "tools/call",
                        "params": {
                            "name": "generate_video",
                            "arguments": {"prompt": "x", "confirm": True},
                        },
                    }
                )
            )
            backend.assert_not_called()
        self.assertIsNone(mindsync_mcp._handle({"jsonrpc": "2.0", "method": "ping"}))
        self.assertIsNone(
            mindsync_mcp._handle(
                {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
            )
        )
        self.assertEqual(
            mindsync_mcp._handle({"jsonrpc": "2.0", "id": None, "method": "ping"})["error"]["code"],
            -32600,
        )

    def test_success_envelope_reserves_protocol_fields(self):
        with patch.object(
            mindsync_mcp.mindsync_cli,
            "command_doctor",
            return_value={"status": "ready", "ok": False, "schema": 999},
        ):
            response = self.rpc_call("doctor", {})
        payload = response["result"]["structuredContent"]
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["schema"], 1)
        self.assertEqual(payload["status"], "ready")
        self.assertEqual(payload["data"]["ok"], False)
        self.assertEqual(payload["data"]["schema"], 999)

    def test_auth_required_triggers_one_headless_env_login_and_retry(self):
        auth_error = mindsync_mcp.mindsync_cli.CliError(
            "AUTH_REQUIRED", "login required"
        )
        with (
            patch.dict(
                mindsync_mcp.os.environ,
                {"MINDSYNC_USERNAME": "configured", "MINDSYNC_PASSWORD": "secret"},
            ),
            patch.object(
                mindsync_mcp.mindsync_cli,
                "command_doctor",
                side_effect=[auth_error, {"status": "ready"}],
            ) as doctor,
            patch.object(
                mindsync_mcp.mindsync_cli,
                "command_login",
                return_value={"status": "authenticated"},
            ) as login,
        ):
            response = self.rpc_call("doctor", {})
        self.assertFalse(response["result"]["isError"])
        self.assertEqual(doctor.call_count, 2)
        login.assert_called_once()
        login_args = login.call_args.args[0]
        self.assertTrue(login_args.from_env)
        self.assertTrue(login_args.headless)

    def test_auth_required_without_credentials_is_not_retried(self):
        auth_error = mindsync_mcp.mindsync_cli.CliError(
            "AUTH_REQUIRED", "login required"
        )
        with (
            patch.dict(mindsync_mcp.os.environ, {}, clear=True),
            patch.object(
                mindsync_mcp.mindsync_cli,
                "command_doctor",
                side_effect=auth_error,
            ) as doctor,
            patch.object(mindsync_mcp.mindsync_cli, "command_login") as login,
        ):
            response = self.rpc_call("doctor", {})
        self.assertTrue(response["result"]["isError"])
        self.assertEqual(doctor.call_count, 1)
        login.assert_not_called()

    def test_status_tools_dispatch_to_cli(self):
        with patch.object(
            mindsync_mcp.mindsync_cli,
            "command_status_latest",
            return_value={"status": "processing", "task_id": "t1"},
        ) as video_status, patch.object(
            mindsync_mcp.mindsync_cli,
            "command_status_latest_image",
            return_value={"status": "completed", "task_id": "t2"},
        ) as image_status:
            self.assertEqual(self.rpc_call("status_latest_video", {"task_id": "t1"})["result"]["isError"], False)
            self.assertEqual(self.rpc_call("status_latest_image", {"task_id": "t2"})["result"]["isError"], False)
            self.assertEqual(video_status.call_count, 1)
            self.assertEqual(image_status.call_count, 1)

    def test_remove_subtitles_tools_are_closed_and_dispatch_to_cli(self):
        submit_tool = next(
            tool for tool in mindsync_mcp.TOOLS if tool["name"] == "remove_subtitles"
        )
        self.assertEqual(
            set(submit_tool["inputSchema"]["required"]),
            {"video", "allow_upload", "confirm"},
        )
        with (
            patch.object(
                mindsync_mcp.mindsync_cli,
                "command_prepare_remove_subtitles",
                return_value={"status": "prepared"},
            ) as prepared,
            patch.object(
                mindsync_mcp.mindsync_cli,
                "command_remove_subtitles",
                return_value={"status": "processing", "result_fingerprint": "fp"},
            ) as submitted,
        ):
            preview = self.rpc_call(
                "prepare_remove_subtitles", {"video": "/tmp/a.mp4"}
            )
            created = self.rpc_call(
                "remove_subtitles",
                {
                    "video": "/tmp/a.mp4",
                    "allow_upload": True,
                    "confirm": True,
                },
            )
        self.assertFalse(preview["result"]["isError"])
        self.assertFalse(created["result"]["isError"])
        self.assertEqual(prepared.call_args.args[0].video, "/tmp/a.mp4")
        self.assertTrue(submitted.call_args.args[0].allow_upload)
        self.assertTrue(submitted.call_args.args[0].confirm)

    def test_person_asset_tools_dispatch_and_use_safe_defaults(self):
        asset_id = "asset-20260715130433-vswhm"
        with patch.object(
            mindsync_mcp.mindsync_cli,
            "command_list_person_assets",
            return_value={"status": "ready", "assets": []},
        ) as list_assets, patch.object(
            mindsync_mcp.mindsync_cli,
            "command_download_person_asset",
            return_value={"status": "downloaded", "asset_id": asset_id},
        ) as download_asset:
            listed = self.rpc_call("list_person_assets", {"query": "口播", "limit": 25})
            downloaded = self.rpc_call("download_person_asset", {"asset_id": asset_id})
        self.assertFalse(listed["result"]["isError"])
        self.assertFalse(downloaded["result"]["isError"])
        self.assertEqual(list_assets.call_args.args[0].query, "口播")
        self.assertEqual(list_assets.call_args.args[0].limit, 25)
        self.assertEqual(download_asset.call_args.args[0].asset_id, asset_id)
        self.assertFalse(download_asset.call_args.args[0].force)

    def test_xlsx_asset_match_tool_dispatches_with_restricted_input(self):
        with patch.object(
            mindsync_mcp.mindsync_cli,
            "command_match_xlsx_person_assets",
            return_value={"status": "partial", "matched_images": 1},
        ) as backend:
            response = self.rpc_call(
                "match_xlsx_person_assets",
                {"xlsx": "/tmp/input/sample.xlsx", "fetch_assets": False},
            )
        self.assertFalse(response["result"]["isError"])
        arguments = backend.call_args.args[0]
        self.assertEqual(arguments.xlsx, "/tmp/input/sample.xlsx")
        self.assertTrue(arguments.restrict_xlsx_input)
        self.assertFalse(arguments.fetch_assets)

    def test_benchmark_tool_dispatches_with_default_limit(self):
        with patch.object(
            mindsync_mcp.mindsync_cli,
            "command_benchmark_recent",
            return_value={"status": "completed", "video": {}, "image": {}},
        ) as backend:
            response = self.rpc_call("benchmark_recent_downloads", {})
        self.assertFalse(response["result"]["isError"])
        arguments = backend.call_args.args[0]
        self.assertEqual(arguments.limit, 5)
        self.assertEqual(arguments.profile, mindsync_mcp.DEFAULT_PROFILE)

    def test_cli_error_details_survive_tool_envelope(self):
        error = mindsync_mcp.mindsync_cli.CliError(
            "SUBMITTED_STATUS_UNKNOWN",
            "submitted but status unknown",
            details={"submitted": True, "run_id": "r1", "retry_safe": False},
        )
        payload = mindsync_mcp._error_result(error)["structuredContent"]
        self.assertEqual(payload["error"]["details"]["submitted"], True)
        self.assertEqual(payload["error"]["details"]["retry_safe"], False)

    def test_download_schema_accepts_task_id_binding(self):
        for name, target in (
            ("download_latest_video", "command_download_latest"),
            ("download_latest_image", "command_download_latest_image"),
        ):
            properties = next(tool for tool in mindsync_mcp.TOOLS if tool["name"] == name)[
                "inputSchema"
            ]["properties"]
            self.assertIn("task_id", properties)
            with patch.object(
                mindsync_mcp.mindsync_cli,
                target,
                return_value={"status": "downloaded", "task_id": "task-1"},
            ) as backend:
                response = self.rpc_call(name, {"out": "/tmp/result", "task_id": "task-1"})
                self.assertFalse(response["result"]["isError"])
                self.assertEqual(backend.call_args.args[0].task_id, "task-1")

    def test_internal_errors_are_sanitized(self):
        secret = "TOKEN_secret_123"
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            result = mindsync_mcp._error_result(RuntimeError(secret))
        self.assertNotIn(secret, stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())
        self.assertEqual(result["structuredContent"]["error"]["code"], "INTERNAL")

    def test_newline_reader_recovers_after_bad_frame(self):
        first = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        second = {"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {}}
        stream = io.BytesIO(
            json.dumps(first, ensure_ascii=False).encode("utf-8")
            + b"\nnot-json\n"
            + json.dumps(second).encode("utf-8")
            + b"\n"
        )
        frames = list(mindsync_mcp._read_messages(stream))
        self.assertEqual(frames[0], first)
        self.assertIsInstance(frames[1], mindsync_mcp._ParseFailure)
        self.assertEqual(frames[2], second)

    def test_stdio_bad_frame_then_ping_stays_alive(self):
        payload = "not-json\n" + json.dumps(
            {"jsonrpc": "2.0", "id": 9, "method": "ping", "params": {}},
        ) + "\n"
        completed = subprocess.run(
            [sys.executable, str(ROOT / "mindsync_mcp.py")],
            input=payload,
            text=True,
            capture_output=True,
            check=True,
            cwd=ROOT,
        )
        responses = [json.loads(line) for line in completed.stdout.splitlines() if line]
        self.assertEqual(responses[0]["error"]["code"], -32700)
        self.assertEqual(responses[1]["id"], 9)
        self.assertEqual(completed.stderr, "")

    def test_oversized_newline_frame_is_rejected_and_drained(self):
        oversized = b"x" * (mindsync_mcp.MAX_FRAME_BYTES + 10) + b"\n"
        valid = json.dumps({"jsonrpc": "2.0", "id": 10, "method": "ping"}).encode() + b"\n"
        frames = list(mindsync_mcp._read_messages(io.BytesIO(oversized + valid)))
        self.assertIsInstance(frames[0], mindsync_mcp._ParseFailure)
        self.assertEqual(frames[1]["id"], 10)


if __name__ == "__main__":
    unittest.main()

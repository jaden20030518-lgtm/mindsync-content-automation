import asyncio
import json
import tempfile
import threading
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

import mindsync_bridge


PNG_HEADER = b"\x89PNG\r\n\x1a\nbridge-test"


class ScriptedRunner:
    def __init__(self, *, submit_result=None, status_results=None, download_result=None):
        self.calls = []
        self.submit_result = submit_result or {
            "ok": True,
            "status": "processing",
            "task_id": "remote-1",
        }
        self.status_results = list(status_results or [{"ok": True, "status": "completed"}])
        self.download_result = download_result or {
            "ok": True,
            "status": "downloaded",
            "media_type": "image/png",
        }

    def __call__(self, argv, _timeout):
        self.calls.append(list(argv))
        command = next(
            part
            for part in argv
            if part
            in {
                "generate",
                "generate-image",
                "remove-subtitles",
                "status-latest",
                "status-latest-image",
                "status-latest-remove-subtitles",
                "download-latest",
                "download-latest-image",
                "download-latest-remove-subtitles",
            }
        )
        if command in {"generate", "generate-image", "remove-subtitles"}:
            return mindsync_bridge.CliRun(0, self.submit_result)
        if command in {
            "status-latest",
            "status-latest-image",
            "status-latest-remove-subtitles",
        }:
            payload = self.status_results.pop(0)
            return mindsync_bridge.CliRun(0, payload)
        if self.download_result.get("ok"):
            output = Path(argv[argv.index("--out") + 1])
            output.parent.mkdir(parents=True, exist_ok=True)
            content = (
                b"\x00\x00\x00\x18ftypisombridge-test"
                if command == "download-latest-remove-subtitles"
                else PNG_HEADER
            )
            output.write_bytes(content)
            payload = {**self.download_result, "path": str(output), "bytes": len(content)}
            if command == "download-latest-remove-subtitles":
                payload["media_type"] = "video/mp4"
            return mindsync_bridge.CliRun(0, payload)
        return mindsync_bridge.CliRun(1, self.download_result)


class BatchRunner:
    def __init__(self, *, items=None, stopped=None, returncode=0):
        self.calls = []
        self.items = items if items is not None else [
            {
                "index": 0,
                "name": "第一段",
                "status": "processing",
                "task_id": "batch-remote-1",
                "result_fingerprint": "batch-fingerprint-1",
            },
            {
                "index": 1,
                "name": "第二段",
                "status": "processing",
                "task_id": "batch-remote-2",
                "result_fingerprint": "batch-fingerprint-2",
            },
        ]
        self.stopped = stopped
        self.returncode = returncode
        self.plan = None

    def __call__(self, argv, _timeout):
        self.calls.append(list(argv))
        command = next((part for part in argv if part.startswith(("generate", "status", "download"))), "")
        if command == "generate-video-batch":
            self.plan = json.loads(
                Path(argv[argv.index("--batch-file") + 1]).read_text(encoding="utf-8")
            )
            payload = {"ok": self.returncode == 0, "status": "submitted", "items": self.items}
            if self.stopped is not None:
                payload["stopped"] = self.stopped
            return mindsync_bridge.CliRun(self.returncode, payload)
        if command == "status-latest":
            return mindsync_bridge.CliRun(0, {"ok": True, "status": "completed"})
        if command == "download-latest":
            output = Path(argv[argv.index("--out") + 1])
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(b"\x00\x00\x00\x18ftypisombridge-batch")
            return mindsync_bridge.CliRun(
                0,
                {"ok": True, "status": "downloaded", "path": str(output), "bytes": output.stat().st_size, "media_type": "video/mp4"},
            )
        raise AssertionError(f"unexpected command: {command}")


class FakePreviewSession:
    def __init__(self, settings, *, submit_items=None):
        self.settings = settings
        self.active = None
        self.stage_calls = 0
        self.submit_calls = 0
        self.expire_calls = 0
        self.closed = False
        self.submit_items = submit_items or [
            {
                "index": 0,
                "name": "第一段",
                "status": "processing",
                "task_id": "preview-remote-1",
                "result_fingerprint": "preview-fingerprint-1",
            }
        ]

    async def stage(self, batch):
        self.stage_calls += 1
        preview = (
            self.settings.output_root
            / "previews"
            / f"batch-{batch['id']}-before-submit.png"
        )
        preview.parent.mkdir(parents=True, exist_ok=True)
        preview.write_bytes(PNG_HEADER)
        self.active = {
            "batch_id": batch["id"],
            "status": "ready_for_review",
            "preview_path": str(preview),
            "warm_browser": self.stage_calls > 1,
            "reused": False,
            "timings_ms": {"browser_ready": 1.0, "panel_screenshot": 2.0},
        }
        return dict(self.active)

    async def submit(self, batch):
        self.submit_calls += 1
        self.active = None
        return mindsync_bridge.CliRun(
            0,
            {"ok": True, "status": "submitted", "items": self.submit_items},
        )

    async def expire(self, batch_id):
        self.expire_calls += 1
        if self.active is None or self.active["batch_id"] != batch_id:
            return False
        self.active = None
        return True

    async def close(self):
        self.closed = True

    def matches(self, batch):
        return self.active is not None and self.active["batch_id"] == batch["id"]

    def state_for(self, batch_id):
        if self.active is None or self.active["batch_id"] != batch_id:
            return None
        return dict(self.active)

    @property
    def browser_running(self):
        return not self.closed


class BlockingAccountRunner:
    """Hold a regular submit so a concurrent batch can prove it waits."""

    def __init__(self):
        self.calls = []
        self.regular_started = threading.Event()
        self.batch_started = threading.Event()
        self.release_regular = threading.Event()
        self._lock = threading.Lock()
        self.active = 0
        self.maximum_active = 0

    def __call__(self, argv, _timeout):
        with self._lock:
            self.active += 1
            self.maximum_active = max(self.maximum_active, self.active)
        try:
            self.calls.append(list(argv))
            if "generate-image" in argv:
                self.regular_started.set()
                self.release_regular.wait(2)
                return mindsync_bridge.CliRun(
                    0, {"ok": True, "status": "processing", "task_id": "regular-1"}
                )
            if "generate-video-batch" in argv:
                self.batch_started.set()
                return mindsync_bridge.CliRun(
                    0,
                    {
                        "ok": True,
                        "status": "submitted",
                        "items": [
                            {
                                "index": 0,
                                "status": "processing",
                                "task_id": "batch-1",
                                "result_fingerprint": "batch-fingerprint-1",
                            }
                        ],
                    },
                )
            raise AssertionError(f"unexpected command: {argv}")
        finally:
            with self._lock:
                self.active -= 1


def make_settings(root: Path) -> mindsync_bridge.BridgeSettings:
    return mindsync_bridge.BridgeSettings(
        cli_path=root / "bin" / "mindsync",
        profile_path=root / "profile",
        state_path=root / "state" / "jobs.sqlite3",
        input_root=root / "input",
        asset_root=root / "assets",
        output_root=root / "output",
        reference_asset_root=root / "reference-assets",
        download_root=root / "downloads",
        poll_seconds=0.001,
        command_timeout_seconds=5,
    )


def image_request(**overrides):
    payload = {"kind": "image", "prompt": "本地测试任务", "confirm": True}
    payload.update(overrides)
    return mindsync_bridge.JobRequest(**payload)


class BridgeRequestValidationTests(unittest.TestCase):
    def test_subtitle_removal_requires_one_manual_video_and_no_prompt(self):
        request = mindsync_bridge.JobRequest(
            kind="subtitle_removal",
            assets=["clip.mp4"],
            confirm=True,
        )
        self.assertEqual(request.prompt, "")
        with self.assertRaisesRegex(ValueError, "exactly one"):
            mindsync_bridge.JobRequest(kind="subtitle_removal", assets=[], confirm=True)
        with self.assertRaisesRegex(ValueError, "manual"):
            mindsync_bridge.JobRequest(
                kind="subtitle_removal",
                assets=["clip.mp4"],
                asset_strategy="auto",
                confirm=True,
            )
        with self.assertRaisesRegex(ValueError, "does not accept"):
            mindsync_bridge.JobRequest(
                kind="subtitle_removal",
                assets=["clip.mp4"],
                model="unused",
                confirm=True,
            )

    def test_accepts_model_specific_duration_values(self):
        request = mindsync_bridge.JobRequest(
            kind="video",
            prompt="测试",
            confirm=True,
            model="Seedance 2.5 支持全能参考 / 首尾帧 new",
            duration_seconds=30,
        )
        self.assertEqual(request.duration_seconds, 30)

        request = mindsync_bridge.JobRequest(
            kind="video",
            prompt="测试",
            confirm=True,
            model="Wan2.6-I2V 仅支持首尾帧",
            duration_seconds=2,
        )
        self.assertEqual(request.duration_seconds, 2)

    def test_video_accepts_ip_role_and_subtitle_removal_rejects_it(self):
        request = mindsync_bridge.JobRequest(
            kind="video", prompt="测试", ip_role="李诞", confirm=True
        )
        self.assertEqual(request.ip_role, "李诞")
        with self.assertRaisesRegex(ValueError, "does not accept ip_role"):
            mindsync_bridge.JobRequest(
                kind="subtitle_removal", assets=["clip.mp4"], ip_role="李诞", confirm=True
            )

    def test_video_delivery_naming_requires_complete_metadata(self):
        request = mindsync_bridge.JobRequest(
            kind="video",
            prompt="测试",
            ip_role="李诞",
            brand="燕之坊",
            talking_head_number=1,
            segment_number=2,
            generation_attempt=3,
            duration_seconds=12,
            confirm=True,
        )
        self.assertEqual(request.brand, "燕之坊")
        with self.assertRaisesRegex(ValueError, "duration_seconds"):
            mindsync_bridge.JobRequest(
                kind="video",
                prompt="测试",
                ip_role="李诞",
                brand="燕之坊",
                talking_head_number=1,
                segment_number=2,
                generation_attempt=3,
                confirm=True,
            )

    def test_rejects_duration_not_supported_by_selected_model(self):
        with self.assertRaisesRegex(ValueError, "allowed values: 4, 8, 12"):
            mindsync_bridge.JobRequest(
                kind="video",
                prompt="测试",
                confirm=True,
                model="Sora-2 仅支持首尾帧",
                duration_seconds=6,
            )

    def test_batch_validation_checks_every_item_against_selected_model(self):
        request = mindsync_bridge.VideoBatchPrepareRequest(
            ip_role="李诞",
            model="Sora-2 仅支持首尾帧",
            reference_mode="首尾帧",
            items=[{"prompt": "第一段", "duration_seconds": 4}],
        )
        self.assertEqual(request.items[0].duration_seconds, 4)
        with self.assertRaisesRegex(ValueError, "item 1 duration_seconds"):
            mindsync_bridge.VideoBatchPrepareRequest(
                ip_role="李诞",
                model="Sora-2 仅支持首尾帧",
                reference_mode="首尾帧",
                items=[{"prompt": "第一段", "duration_seconds": 6}],
            )


class BridgeEngineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.settings = make_settings(self.root)

    async def asyncTearDown(self):
        self.tempdir.cleanup()

    async def test_processes_jobs_strictly_one_at_a_time(self):
        runner = ScriptedRunner(status_results=[{"ok": True, "status": "completed"}] * 2)
        bridge = mindsync_bridge.MindSyncBridge(self.settings, runner)
        first, created_first = await bridge.submit(image_request(), "first")
        second, created_second = await bridge.submit(image_request(prompt="第二个任务"), "second")

        self.assertTrue(created_first)
        self.assertTrue(created_second)
        await bridge.process_next()
        self.assertEqual(bridge.get(first["id"])["status"], "completed")
        self.assertEqual(bridge.get(second["id"])["status"], "queued")
        await bridge.process_next()
        self.assertEqual(bridge.get(second["id"])["status"], "completed")
        commands = [
            next(part for part in call if part.startswith(("generate", "status", "download")))
            for call in runner.calls
        ]
        self.assertEqual(
            commands,
            [
                "generate-image",
                "status-latest-image",
                "download-latest-image",
                "generate-image",
                "status-latest-image",
                "download-latest-image",
            ],
        )
        bridge.store.close()

    async def test_bridge_submit_command_returns_after_remote_identity(self):
        bridge = mindsync_bridge.MindSyncBridge(self.settings, ScriptedRunner())
        job, _ = await bridge.submit(image_request(kind="video"), "early-identity")
        command = bridge._command(job, "generate")
        self.assertIn("--return-on-identity", command)
        self.assertEqual(
            command[command.index("--wait-seconds") + 1],
            str(self.settings.batch_identity_timeout_seconds),
        )
        bridge.store.close()

    async def test_bridge_passes_canonical_title_for_native_web_rename(self):
        bridge = mindsync_bridge.MindSyncBridge(self.settings, ScriptedRunner())
        job, _ = await bridge.submit(
            image_request(
                kind="video",
                brand="燕之坊",
                ip_role="李诞",
                talking_head_number=1,
                segment_number=2,
                generation_attempt=3,
                duration_seconds=12,
            ),
            "native-web-rename",
        )
        command = bridge._command(job, "generate")
        self.assertIn("--task-title", command)
        self.assertEqual(
            command[command.index("--task-title") + 1],
            "燕之坊_李诞_口播1_2_3_12s",
        )
        bridge.store.close()

    async def test_subtitle_removal_uses_bound_fingerprint_for_status_and_download(self):
        source = self.settings.input_root / "clip.mp4"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b"local-video")
        fingerprint = "subtitle-fingerprint"
        runner = ScriptedRunner(
            submit_result={
                "ok": True,
                "status": "processing",
                "task_id": None,
                "result_fingerprint": fingerprint,
            },
            status_results=[
                {"ok": True, "status": "completed", "result_fingerprint": fingerprint},
                {"ok": True, "status": "completed", "result_fingerprint": fingerprint},
            ],
        )
        bridge = mindsync_bridge.MindSyncBridge(self.settings, runner)
        request = mindsync_bridge.JobRequest(
            kind="subtitle_removal",
            assets=[str(source)],
            confirm=True,
        )
        job, _ = await bridge.submit(request, "subtitle-job")

        await bridge.process_next()

        stored = bridge.get(job["id"])
        self.assertEqual(stored["status"], "completed")
        self.assertEqual(stored["media_type"], "video/mp4")
        self.assertTrue(Path(stored["result_path"]).is_file())
        submit_call = next(call for call in runner.calls if "remove-subtitles" in call)
        self.assertIn("--allow-upload", submit_call)
        self.assertIn("--confirm", submit_call)
        bound_calls = [
            call
            for call in runner.calls
            if "status-latest-remove-subtitles" in call
            or "download-latest-remove-subtitles" in call
        ]
        self.assertTrue(bound_calls)
        for call in bound_calls:
            self.assertIn("--result-fingerprint", call)
            self.assertIn(fingerprint, call)
        bridge.store.close()

    async def test_idempotency_key_returns_same_job_without_second_queue_entry(self):
        bridge = mindsync_bridge.MindSyncBridge(self.settings, ScriptedRunner())
        original, created = await bridge.submit(image_request(), "same-key")
        replay, replay_created = await bridge.submit(image_request(), "same-key")

        self.assertTrue(created)
        self.assertFalse(replay_created)
        self.assertEqual(original["id"], replay["id"])
        await bridge.process_next()
        self.assertEqual(bridge.get(original["id"])["status"], "completed")
        self.assertTrue(bridge._queue.empty())
        bridge.store.close()

    async def test_public_job_preserves_delivery_naming_metadata(self):
        bridge = mindsync_bridge.MindSyncBridge(self.settings, ScriptedRunner())
        job, _ = await bridge.submit(
            image_request(
                kind="video",
                ip_role="李诞",
                brand="燕之坊",
                talking_head_number=1,
                segment_number=2,
                generation_attempt=3,
                duration_seconds=12,
            ),
            "role-job",
        )
        public = bridge.public_job(job)
        self.assertEqual(
            {key: public[key] for key in (
                "brand", "ip_role", "talking_head_number", "segment_number",
                "generation_attempt", "duration_seconds",
            )},
            {
                "brand": "燕之坊",
                "ip_role": "李诞",
                "talking_head_number": 1,
                "segment_number": 2,
                "generation_attempt": 3,
                "duration_seconds": 12,
            },
        )
        bridge.store.close()

    async def test_rejects_assets_outside_safe_roots(self):
        bridge = mindsync_bridge.MindSyncBridge(self.settings, ScriptedRunner())
        forbidden = self.root / "secret.txt"
        forbidden.write_text("not an upload", encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "input root"):
            await bridge.submit(image_request(assets=[str(forbidden)]), "outside")
        bridge.store.close()

    async def test_accepts_explicit_asset_inside_reference_asset_root(self):
        reference = self.settings.reference_asset_root / "李诞" / "参考图片.png"
        reference.parent.mkdir(parents=True, exist_ok=True)
        reference.write_bytes(PNG_HEADER)
        bridge = mindsync_bridge.MindSyncBridge(self.settings, ScriptedRunner())

        job, created = await bridge.submit(
            image_request(assets=[str(reference)]), "reference-root-explicit"
        )

        self.assertTrue(created)
        self.assertEqual(
            bridge.get(job["id"])["payload"]["assets"], [str(reference.resolve())]
        )
        bridge.store.close()

    async def test_accepts_explicit_asset_inside_downloads_root(self):
        download = self.settings.download_root / "杨雪参考视频.mp4"
        download.parent.mkdir(parents=True, exist_ok=True)
        download.write_bytes(b"download-root-test")
        bridge = mindsync_bridge.MindSyncBridge(self.settings, ScriptedRunner())

        job, created = await bridge.submit(
            image_request(assets=[str(download)]), "downloads-root-explicit"
        )

        self.assertTrue(created)
        self.assertEqual(
            bridge.get(job["id"])["payload"]["assets"], [str(download.resolve())]
        )
        bridge.store.close()

    async def test_auto_asset_strategy_selects_only_allowed_matching_media(self):
        matching = self.settings.input_root / "cat-reference.png"
        recent = self.settings.asset_root / "portrait.png"
        matching.parent.mkdir(parents=True, exist_ok=True)
        recent.parent.mkdir(parents=True, exist_ok=True)
        matching.write_bytes(PNG_HEADER)
        recent.write_bytes(PNG_HEADER)
        bridge = mindsync_bridge.MindSyncBridge(self.settings, ScriptedRunner())

        job, created = await bridge.submit(
            image_request(asset_strategy="auto", asset_query="cat", asset_limit=1),
            "auto-assets",
        )

        self.assertTrue(created)
        stored = bridge.get(job["id"])
        self.assertEqual(stored["payload"]["assets"], [str(matching.resolve())])
        self.assertEqual(stored["payload"]["asset_strategy"], "auto")
        bridge.store.close()

    async def test_reference_asset_search_matches_person_directory_not_generic_filename(self):
        reference_root = self.settings.reference_asset_root
        li_dan = reference_root / "李诞"
        other = reference_root / "李明"
        li_dan.mkdir(parents=True, exist_ok=True)
        other.mkdir(parents=True, exist_ok=True)
        expected = {
            (li_dan / "参考图片.png").resolve(),
            (li_dan / "李诞参考视频.mp4").resolve(),
            (li_dan / "李诞参考音频.MP3").resolve(),
        }
        for path in expected:
            path.write_bytes(PNG_HEADER)
        unrelated = other / "参考图片.png"
        unrelated.write_bytes(PNG_HEADER)
        bridge = mindsync_bridge.MindSyncBridge(self.settings, ScriptedRunner())

        selected = {
            Path(path) for path in bridge._select_assets("video", "李诞", limit=10)
        }

        self.assertEqual(selected, expected)
        self.assertNotIn(unrelated.resolve(), selected)
        self.assertEqual(bridge._select_assets("video", "李某", limit=10), [])
        bridge.store.close()

    async def test_auto_asset_strategy_prefers_ip_role_over_prompt_text(self):
        reference_root = self.settings.reference_asset_root
        expected = reference_root / "李诞" / "参考图片.png"
        wrong = reference_root / "赵樱子" / "参考图片.png"
        expected.parent.mkdir(parents=True, exist_ok=True)
        wrong.parent.mkdir(parents=True, exist_ok=True)
        expected.write_bytes(PNG_HEADER)
        wrong.write_bytes(PNG_HEADER)
        bridge = mindsync_bridge.MindSyncBridge(self.settings, ScriptedRunner())

        job, _ = await bridge.submit(
            image_request(
                kind="video",
                ip_role="李诞",
                prompt="赵樱子面向镜头口播",
                asset_strategy="auto",
                asset_limit=1,
            ),
            "auto-assets-by-role",
        )

        self.assertEqual(
            bridge.get(job["id"])["payload"]["assets"], [str(expected.resolve())]
        )
        bridge.store.close()

    async def test_none_asset_strategy_never_selects_local_files(self):
        candidate = self.settings.input_root / "available.png"
        candidate.parent.mkdir(parents=True, exist_ok=True)
        candidate.write_bytes(PNG_HEADER)
        bridge = mindsync_bridge.MindSyncBridge(self.settings, ScriptedRunner())

        job, _ = await bridge.submit(
            image_request(asset_strategy="none", asset_query="available"),
            "no-assets",
        )

        self.assertEqual(bridge.get(job["id"])["payload"]["assets"], [])
        bridge.store.close()

    async def test_auto_asset_strategy_does_not_upload_unrelated_files(self):
        candidate = self.settings.input_root / "portrait.png"
        candidate.parent.mkdir(parents=True, exist_ok=True)
        candidate.write_bytes(PNG_HEADER)
        bridge = mindsync_bridge.MindSyncBridge(self.settings, ScriptedRunner())

        job, _ = await bridge.submit(
            image_request(asset_strategy="auto", asset_query="不存在的主题", asset_limit=1),
            "no-unrelated-assets",
        )

        self.assertEqual(bridge.get(job["id"])["payload"]["assets"], [])
        bridge.store.close()

    async def test_submission_unknown_is_terminal_and_never_retried(self):
        runner = ScriptedRunner(
            submit_result={
                "ok": False,
                "error": {"code": "SUBMISSION_UNKNOWN", "message": "network interrupted"},
            }
        )
        bridge = mindsync_bridge.MindSyncBridge(self.settings, runner)
        job, _ = await bridge.submit(image_request(), "unknown")

        await bridge.process_next()
        stored = bridge.get(job["id"])
        self.assertEqual(stored["status"], "submission_unknown")
        self.assertEqual(len(runner.calls), 1)
        bridge.store.close()

    async def test_missing_task_id_uses_matching_fingerprint_without_retry(self):
        fingerprint = "stable-result-1"
        runner = ScriptedRunner(
            submit_result={
                "ok": True,
                "status": "processing",
                "task_id": None,
                "result_fingerprint": fingerprint,
            },
            status_results=[
                {
                    "ok": True,
                    "status": "completed",
                    "task_id": None,
                    "result_fingerprint": fingerprint,
                },
                {
                    "ok": True,
                    "status": "completed",
                    "task_id": None,
                    "result_fingerprint": fingerprint,
                },
            ],
        )
        bridge = mindsync_bridge.MindSyncBridge(self.settings, runner)
        job, _ = await bridge.submit(image_request(), "fingerprint-only")

        await bridge.process_next()

        stored = bridge.get(job["id"])
        self.assertEqual(stored["status"], "completed")
        self.assertEqual(stored["result_fingerprint"], fingerprint)
        self.assertIsNone(stored["remote_task_id"])
        self.assertTrue(Path(stored["result_path"]).is_file())
        self.assertFalse(
            any("--task-id" in call for call in runner.calls)
        )
        fingerprint_calls = [
            call
            for call in runner.calls
            if "status-latest-image" in call or "download-latest-image" in call
        ]
        self.assertTrue(fingerprint_calls)
        self.assertTrue(all("--result-fingerprint" in call for call in fingerprint_calls))
        bridge.store.close()

    async def test_fingerprint_mismatch_is_terminal_and_never_downloads(self):
        runner = ScriptedRunner(
            submit_result={
                "ok": True,
                "status": "processing",
                "task_id": None,
                "result_fingerprint": "submitted-result",
            },
            status_results=[
                {
                    "ok": True,
                    "status": "completed",
                    "task_id": None,
                    "result_fingerprint": "different-result",
                }
            ],
        )
        bridge = mindsync_bridge.MindSyncBridge(self.settings, runner)
        job, _ = await bridge.submit(image_request(), "fingerprint-mismatch")

        await bridge.process_next()

        stored = bridge.get(job["id"])
        self.assertEqual(stored["status"], "submission_unknown")
        self.assertEqual(stored["error_code"], "REMOTE_RESULT_MISMATCH")
        commands = [call for call in runner.calls if "download-latest-image" in call]
        self.assertEqual(commands, [])
        bridge.store.close()

    async def test_download_failure_never_marks_result_completed(self):
        runner = ScriptedRunner(
            download_result={
                "ok": False,
                "error": {"code": "DOWNLOAD_FAILED", "message": "not available"},
            }
        )
        bridge = mindsync_bridge.MindSyncBridge(self.settings, runner)
        job, _ = await bridge.submit(image_request(), "download-failure")

        await bridge.process_next()
        stored = bridge.get(job["id"])
        self.assertEqual(stored["status"], "failed")
        self.assertIsNone(stored["result_path"])
        bridge.store.close()

    async def test_batch_prepare_is_review_only_and_submit_binds_all_item_jobs(self):
        runner = BatchRunner()
        bridge = mindsync_bridge.MindSyncBridge(self.settings, runner)
        prepared, created = await bridge.prepare_video_batch(
            mindsync_bridge.VideoBatchPrepareRequest(
                ip_role="李诞",
                brand="燕之坊",
                talking_head_number=1,
                generation_attempt=2,
                asset_strategy="none",
                items=[
                    {"name": "第一段", "prompt": "第一段提示词", "duration_seconds": 4},
                    {"name": "第二段", "prompt": "第二段提示词", "duration_seconds": 5},
                ],
            ),
            "batch-review",
        )
        self.assertTrue(created)
        self.assertEqual(prepared["status"], "review_required")
        self.assertEqual([item["job"]["status"] for item in prepared["items"]], ["review_required", "review_required"])
        self.assertEqual(runner.calls, [])

        accepted = await bridge.submit_video_batch(prepared["id"], confirm=True)
        self.assertEqual(accepted["status"], "submitting")
        await bridge.wait_for_batch_submission(prepared["id"])
        response = bridge.public_batch(bridge.get_batch(prepared["id"]))
        self.assertEqual(response["status"], "processing")
        self.assertEqual(response["brand"], "燕之坊")
        self.assertEqual(response["talking_head_number"], 1)
        self.assertEqual(response["generation_attempt"], 2)
        self.assertEqual(
            [item["job"]["segment_number"] for item in response["items"]], [1, 2]
        )
        self.assertEqual([item["job"]["remote_task_id"] for item in response["items"]], ["batch-remote-1", "batch-remote-2"])
        self.assertEqual([item["count"] for item in response["items"]], [1, 1])
        call = runner.calls[0]
        self.assertIn("generate-video-batch", call)
        self.assertIn("--preview-out", call)
        self.assertEqual(
            call[call.index("--wait-seconds") + 1],
            str(self.settings.batch_identity_timeout_seconds),
        )
        preview = self.settings.output_root / "previews" / f"batch-{prepared['id']}-before-submit.png"
        self.assertEqual(call[call.index("--preview-out") + 1], str(preview))
        self.assertEqual(call.count("--asset"), 0)
        self.assertTrue(Path(call[call.index("--batch-file") + 1]).suffix == ".json")
        self.assertFalse(Path(call[call.index("--batch-file") + 1]).exists())
        self.assertEqual(
            [item["task_title"] for item in runner.plan],
            [
                "燕之坊_李诞_口播1_1_2_4s",
                "燕之坊_李诞_口播1_2_2_5s",
            ],
        )
        bridge.store.close()

    async def test_staged_batch_submits_on_same_preview_session_without_legacy_cli(self):
        runner = BatchRunner()
        bridge = mindsync_bridge.MindSyncBridge(self.settings, runner)
        preview = FakePreviewSession(self.settings)
        bridge._preview_session = preview
        prepared, _ = await bridge.prepare_video_batch(
            mindsync_bridge.VideoBatchPrepareRequest(
                ip_role="李诞",
                asset_strategy="none",
                items=[{"prompt": "第一段", "duration_seconds": 5}],
            ),
            "same-page-submit",
        )

        staged = await bridge.stage_video_batch(prepared["id"], allow_upload=True)
        self.assertEqual(staged["status"], "ready_for_review")
        self.assertEqual(bridge.health()["staged_batch_id"], prepared["id"])
        accepted = await bridge.submit_video_batch(prepared["id"], confirm=True)
        self.assertEqual(accepted["status"], "submitting")
        await bridge.wait_for_batch_submission(prepared["id"])

        response = bridge.public_batch(bridge.get_batch(prepared["id"]))
        self.assertEqual(response["status"], "processing")
        self.assertEqual(response["items"][0]["job"]["remote_task_id"], "preview-remote-1")
        self.assertEqual(preview.submit_calls, 1)
        self.assertEqual(runner.calls, [])
        self.assertIsNone(bridge.health()["staged_batch_id"])
        await preview.close()
        bridge.store.close()

    async def test_cancel_staged_batch_releases_account_but_keeps_browser_warm(self):
        bridge = mindsync_bridge.MindSyncBridge(self.settings, BatchRunner())
        preview = FakePreviewSession(self.settings)
        bridge._preview_session = preview
        prepared, _ = await bridge.prepare_video_batch(
            mindsync_bridge.VideoBatchPrepareRequest(
                ip_role="李诞",
                asset_strategy="none",
                items=[{"prompt": "第一段", "duration_seconds": 5}],
            ),
            "cancel-stage",
        )
        await bridge.stage_video_batch(prepared["id"], allow_upload=True)

        cancelled = await bridge.cancel_video_batch_stage(prepared["id"])

        self.assertTrue(cancelled["stage_cancelled"])
        self.assertIsNone(cancelled["preview"])
        self.assertTrue(preview.browser_running)
        self.assertTrue(bridge._preview_released.is_set())
        self.assertEqual(preview.expire_calls, 1)
        await preview.close()
        bridge.store.close()

    async def test_worker_dispatches_waiting_jobs_without_serial_sleep_blocking(self):
        bridge = mindsync_bridge.MindSyncBridge(self.settings, ScriptedRunner())
        started: set[str] = set()
        release = asyncio.Event()

        async def held_process(job_id):
            started.add(job_id)
            await release.wait()

        bridge.process_job = held_process
        await bridge.start()
        first, _ = await bridge.submit(image_request(), "parallel-wait-one")
        second, _ = await bridge.submit(
            image_request(prompt="第二个任务"), "parallel-wait-two"
        )
        await asyncio.wait_for(bridge._queue.join(), timeout=1)
        for _ in range(20):
            if len(started) == 2:
                break
            await asyncio.sleep(0)
        self.assertEqual(started, {first["id"], second["id"]})
        self.assertEqual(len(bridge._job_tasks), 2)
        release.set()
        await bridge.stop()

    async def test_concurrent_batch_submit_claims_only_one_paid_submission(self):
        runner = BatchRunner(
            items=[
                {
                    "index": 0,
                    "name": "第一段",
                    "status": "processing",
                    "task_id": "batch-remote-1",
                    "result_fingerprint": "batch-fingerprint-1",
                }
            ]
        )
        bridge = mindsync_bridge.MindSyncBridge(self.settings, runner)
        prepared, _ = await bridge.prepare_video_batch(
            mindsync_bridge.VideoBatchPrepareRequest(
                ip_role="李诞",
                asset_strategy="none",
                items=[{"prompt": "第一段", "duration_seconds": 4}],
            ),
            "batch-concurrent-submit",
        )

        first, second = await asyncio.gather(
            bridge.submit_video_batch(prepared["id"], confirm=True),
            bridge.submit_video_batch(prepared["id"], confirm=True),
        )

        self.assertEqual(first["status"], "submitting")
        self.assertEqual(second["status"], "submitting")
        self.assertEqual(
            sorted([first["idempotent_replay"], second["idempotent_replay"]]),
            [False, True],
        )
        self.assertEqual(len(bridge._batch_tasks), 1)
        await bridge.wait_for_batch_submission(prepared["id"])
        batch_calls = [call for call in runner.calls if "generate-video-batch" in call]
        self.assertEqual(len(batch_calls), 1)
        bridge.store.close()

    async def test_batch_stop_marks_unsubmitted_items_unknown_without_another_submit(self):
        runner = BatchRunner(
            items=[
                {
                    "index": 0,
                    "name": "第一段",
                    "status": "processing",
                    "task_id": "batch-remote-1",
                    "result_fingerprint": "batch-fingerprint-1",
                }
            ],
            stopped={"code": "SUBMITTED_STATUS_UNKNOWN", "message": "cannot verify second"},
        )
        bridge = mindsync_bridge.MindSyncBridge(self.settings, runner)
        prepared, _ = await bridge.prepare_video_batch(
            mindsync_bridge.VideoBatchPrepareRequest(
                ip_role="李诞",
                asset_strategy="none",
                items=[
                    {"prompt": "第一段", "duration_seconds": 4},
                    {"prompt": "第二段", "duration_seconds": 5},
                ],
            ),
            "batch-stop",
        )
        accepted = await bridge.submit_video_batch(prepared["id"], confirm=True)
        self.assertEqual(accepted["status"], "submitting")
        await bridge.wait_for_batch_submission(prepared["id"])
        response = bridge.public_batch(bridge.get_batch(prepared["id"]))
        self.assertEqual(response["status"], "submission_unknown")
        self.assertEqual(response["items"][0]["job"]["status"], "processing")
        self.assertEqual(response["items"][1]["job"]["status"], "submission_unknown")
        self.assertEqual(len(runner.calls), 1)
        bridge.store.close()

    async def test_account_lock_serializes_regular_submit_and_batch_session(self):
        runner = BlockingAccountRunner()
        bridge = mindsync_bridge.MindSyncBridge(self.settings, runner)
        regular, _ = await bridge.submit(image_request(), "regular-before-batch")
        prepared, _ = await bridge.prepare_video_batch(
            mindsync_bridge.VideoBatchPrepareRequest(
                ip_role="李诞",
                asset_strategy="none",
                items=[{"prompt": "第一段", "duration_seconds": 4}],
            ),
            "locked-batch",
        )

        regular_task = asyncio.create_task(bridge._submit_job(regular))
        started = await asyncio.to_thread(runner.regular_started.wait, 1)
        self.assertTrue(started)
        health = bridge.health()
        self.assertTrue(health["account_busy"])
        self.assertEqual(health["account_operation"], regular["id"])

        accepted = await bridge.submit_video_batch(prepared["id"], confirm=True)
        self.assertEqual(accepted["status"], "submitting")
        await asyncio.sleep(0.02)
        self.assertFalse(runner.batch_started.is_set())
        runner.release_regular.set()
        await regular_task
        await bridge.wait_for_batch_submission(prepared["id"])

        self.assertTrue(runner.batch_started.is_set())
        self.assertEqual(runner.maximum_active, 1)
        self.assertFalse(bridge.health()["account_busy"])
        self.assertIsNone(bridge.health()["account_operation"])
        bridge.store.close()

    async def test_batch_becomes_completed_after_all_child_downloads(self):
        runner = BatchRunner()
        bridge = mindsync_bridge.MindSyncBridge(self.settings, runner)
        prepared, _ = await bridge.prepare_video_batch(
            mindsync_bridge.VideoBatchPrepareRequest(
                ip_role="李诞",
                asset_strategy="none",
                items=[
                    {"prompt": "第一段", "duration_seconds": 4},
                    {"prompt": "第二段", "duration_seconds": 5},
                ],
            ),
            "batch-completion",
        )
        await bridge.submit_video_batch(prepared["id"], confirm=True)
        await bridge.wait_for_batch_submission(prepared["id"])
        await bridge.process_next()
        await bridge.process_next()

        completed = bridge.get_batch(prepared["id"])
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(
            [item["job"]["status"] for item in completed["items"]],
            ["completed", "completed"],
        )
        bridge.store.close()


class BridgeApiTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.app = mindsync_bridge.create_app(
            make_settings(self.root), runner=ScriptedRunner(), start_worker=False
        )

    def tearDown(self):
        self.tempdir.cleanup()

    def test_health_create_query_and_download_guard(self):
        with TestClient(self.app) as client:
            health = client.get("/health")
            self.assertEqual(health.status_code, 200)
            health_payload = health.json()
            self.assertFalse(health_payload["cli_exists"])
            self.assertEqual(health_payload["bridge_version"], mindsync_bridge.BRIDGE_VERSION)
            self.assertEqual(health_payload["cli_version"], mindsync_bridge.mindsync_cli.__version__)
            self.assertFalse(health_payload["headless"])
            self.assertEqual(health_payload["poll_initial_seconds"], 2.0)
            self.assertEqual(health_payload["poll_max_seconds"], 0.001)
            self.assertEqual(health_payload["batch_identity_timeout_seconds"], 15)
            self.assertEqual(health_payload["compile_concurrency"], 4)

            missing_key = client.post(
                "/v1/jobs", json={"kind": "video", "prompt": "测试", "confirm": True}
            )
            self.assertEqual(missing_key.status_code, 400)

            created = client.post(
                "/v1/jobs",
                headers={"Idempotency-Key": "api-test"},
                json={"kind": "video", "prompt": "测试", "confirm": True},
            )
            self.assertEqual(created.status_code, 202)
            job_id = created.json()["id"]
            self.assertEqual(created.json()["status"], "queued")

            replay = client.post(
                "/v1/jobs",
                headers={"Idempotency-Key": "api-test"},
                json={"kind": "video", "prompt": "测试", "confirm": True},
            )
            self.assertTrue(replay.json()["idempotent_replay"])
            self.assertEqual(replay.json()["id"], job_id)

            job = client.get(f"/v1/jobs/{job_id}")
            self.assertEqual(job.status_code, 200)
            self.assertEqual(job.json()["kind"], "video")

            file_response = client.get(f"/v1/jobs/{job_id}/file")
            self.assertEqual(file_response.status_code, 409)

    def test_confirm_must_be_json_boolean_true(self):
        with TestClient(self.app) as client:
            response = client.post(
                "/v1/jobs",
                headers={"Idempotency-Key": "false-confirm"},
                json={"kind": "image", "prompt": "测试", "confirm": False},
            )
            self.assertEqual(response.status_code, 422)

            string_response = client.post(
                "/v1/jobs",
                headers={"Idempotency-Key": "string-confirm"},
                json={"kind": "image", "prompt": "测试", "confirm": "true"},
            )
            self.assertEqual(string_response.status_code, 422)

    def test_subtitle_removal_api_accepts_one_allowed_video_without_prompt(self):
        source = self.root / "input" / "clip.mov"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b"video")
        with TestClient(self.app) as client:
            response = client.post(
                "/v1/jobs",
                headers={"Idempotency-Key": "subtitle-api"},
                json={
                    "kind": "subtitle_removal",
                    "assets": [str(source)],
                    "confirm": True,
                },
            )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["kind"], "subtitle_removal")

    def test_batch_prepare_submit_and_query_api(self):
        app = mindsync_bridge.create_app(
            make_settings(self.root), runner=BatchRunner(), start_worker=False
        )
        with TestClient(app) as client:
            review = client.post(
                "/v1/batches/prepare",
                headers={"Idempotency-Key": "batch-api"},
                json={
                    "ip_role": "李诞",
                    "asset_strategy": "none",
                    "items": [{"prompt": "第一段", "duration_seconds": 4}, {"prompt": "第二段", "duration_seconds": 5}],
                },
            )
            self.assertEqual(review.status_code, 201)
            batch_id = review.json()["id"]
            self.assertEqual(review.json()["status"], "review_required")
            denied = client.post(f"/v1/batches/{batch_id}/submit", json={"confirm": False})
            self.assertEqual(denied.status_code, 409)
            submitted = client.post(f"/v1/batches/{batch_id}/submit", json={"confirm": True})
            self.assertEqual(submitted.status_code, 202)
            self.assertEqual(submitted.json()["status"], "submitting")
            replay = client.post(f"/v1/batches/{batch_id}/submit", json={"confirm": True})
            self.assertEqual(replay.status_code, 202)
            self.assertTrue(replay.json()["idempotent_replay"])
            status_response = client.get(f"/v1/batches/{batch_id}")
            self.assertEqual(status_response.status_code, 200)
            self.assertEqual(len(status_response.json()["items"]), 2)

    def test_batch_stage_preview_and_cancel_api(self):
        app = mindsync_bridge.create_app(
            make_settings(self.root), runner=BatchRunner(), start_worker=False
        )
        fake = FakePreviewSession(app.state.bridge.settings)
        app.state.bridge._preview_session = fake
        with TestClient(app) as client:
            review = client.post(
                "/v1/batches/prepare",
                headers={"Idempotency-Key": "batch-stage-api"},
                json={
                    "ip_role": "李诞",
                    "asset_strategy": "none",
                    "items": [{"prompt": "第一段", "duration_seconds": 5}],
                },
            )
            batch_id = review.json()["id"]
            denied = client.post(
                f"/v1/batches/{batch_id}/stage", json={"allow_upload": False}
            )
            self.assertEqual(denied.status_code, 409)

            staged = client.post(
                f"/v1/batches/{batch_id}/stage", json={"allow_upload": True}
            )
            self.assertEqual(staged.status_code, 200)
            payload = staged.json()
            self.assertTrue(payload["staged"])
            self.assertEqual(payload["status"], "review_required")
            self.assertEqual(payload["preview"]["status"], "ready_for_review")
            self.assertEqual(
                payload["preview_url"], f"/v1/batches/{batch_id}/preview"
            )
            image = client.get(payload["preview_url"])
            self.assertEqual(image.status_code, 200)
            self.assertEqual(image.content, PNG_HEADER)

            cancelled = client.delete(f"/v1/batches/{batch_id}/stage")
            self.assertEqual(cancelled.status_code, 200)
            self.assertTrue(cancelled.json()["stage_cancelled"])
            self.assertIsNone(cancelled.json()["preview"])
            self.assertTrue(fake.browser_running)

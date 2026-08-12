import asyncio
import sqlite3
import subprocess
import tempfile
import time
import unittest
import zipfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
import sys

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import mindsync_delivery


MP4 = b"\x00\x00\x00\x18ftypisomdelivery-test"


class FakeImporter:
    def __init__(self, *, ready=True, probe_code=None, import_ok=True, import_code=None):
        self.ready = ready
        self.probe_code = probe_code
        self.import_ok = import_ok
        self.import_code = import_code
        self.paths = []

    def probe(self):
        return self.ready, self.probe_code, "waiting" if not self.ready else None

    def import_file(self, path):
        self.paths.append(Path(path))
        return self.import_ok, self.import_code, "failed" if not self.import_ok else None


class FakeNotifier:
    def __init__(self):
        self.messages = []

    def notify(self, title, message):
        self.messages.append((title, message))


def make_settings(root: Path, *, settle=0.0):
    return mindsync_delivery.DeliverySettings(
        state_path=root / "state" / "delivery.sqlite3",
        bridge_state_path=root / "state" / "jobs.sqlite3",
        output_root=root / "output",
        download_roots=(root / "downloads",),
        token_path=root / "state" / "token",
        scan_seconds=0.01,
        download_settle_seconds=settle,
        download_timeout_seconds=30,
        idle_seconds=0,
        command_timeout_seconds=1,
        import_verify_seconds=0,
    )


def create_bridge_db(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute(
        """CREATE TABLE jobs (
            id TEXT PRIMARY KEY, kind TEXT, status TEXT, remote_task_id TEXT,
            result_path TEXT, media_type TEXT, updated_at REAL
        )"""
    )
    connection.commit()
    connection.close()


class DeliveryEngineTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.settings = make_settings(self.root)
        create_bridge_db(self.settings.bridge_state_path)
        self.importer = FakeImporter()
        self.notifier = FakeNotifier()
        self.engine = mindsync_delivery.DeliveryEngine(
            self.settings, importer=self.importer, notifier=self.notifier
        )

    def tearDown(self):
        self.engine.store.close()
        self.tempdir.cleanup()

    def test_first_bridge_scan_is_baseline_then_new_completed_video_is_imported(self):
        old_path = self.root / "old.mp4"
        old_path.write_bytes(MP4)
        connection = sqlite3.connect(self.settings.bridge_state_path)
        connection.execute(
            "INSERT INTO jobs VALUES (?, 'video', 'completed', ?, ?, 'video/mp4', ?)",
            ("old", "100", str(old_path), time.time()),
        )
        connection.commit()
        connection.close()

        self.assertEqual(self.engine.discover_bridge_jobs(), 0)
        self.assertEqual(self.engine.store.get_external("bridge:old")["status"], "baseline")

        new_path = self.root / "new.mp4"
        new_path.write_bytes(MP4 + b"new")
        connection = sqlite3.connect(self.settings.bridge_state_path)
        connection.execute(
            "INSERT INTO jobs VALUES (?, 'video', 'completed', ?, ?, 'video/mp4', ?)",
            ("new", "101", str(new_path), time.time()),
        )
        connection.commit()
        connection.close()

        self.assertEqual(self.engine.discover_bridge_jobs(), 1)
        result = self.engine.process_one()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(self.importer.paths), 1)
        self.assertTrue(self.importer.paths[0].is_file())

    def test_quark_event_binds_only_new_mindsync_download(self):
        event = mindsync_delivery.QuarkCompletion(
            event_id="card-12345678",
            fingerprint="12345678",
            download_clicked_at_ms=int(time.time() * 1000),
        )
        delivery, created = self.engine.submit_quark_completion(event)
        self.assertTrue(created)
        unrelated = self.settings.download_roots[0] / "holiday.mp4"
        unrelated.parent.mkdir(parents=True, exist_ok=True)
        unrelated.write_bytes(MP4)
        generated = self.settings.download_roots[0] / "video-generation-217999-1.mp4"
        generated.write_bytes(MP4 + b"generated")

        self.assertEqual(self.engine.bind_quark_downloads(), 1)
        bound = self.engine.store.get(delivery["id"])
        self.assertEqual(bound["remote_task_id"], "217999")
        self.assertEqual(Path(bound["source_path"]), generated.resolve())

    def test_download_scan_recovers_only_files_created_after_token_baseline(self):
        baseline = time.time() - 20
        self.settings.token_path.touch()
        self.settings.token_path.chmod(0o600)
        self.settings.token_path.write_text("x" * 32, encoding="utf-8")
        import os
        os.utime(self.settings.token_path, (baseline, baseline))

        old_path = self.settings.download_roots[0] / "video-generation-217900-1.mp4"
        old_path.parent.mkdir(parents=True, exist_ok=True)
        old_path.write_bytes(MP4 + b"old")
        os.utime(old_path, (baseline - 1, baseline - 1))
        new_path = self.settings.download_roots[0] / "video-generation-217901-1.mp4"
        new_path.write_bytes(MP4 + b"new")
        os.utime(new_path, (baseline + 1, baseline + 1))

        self.assertEqual(self.engine.discover_download_jobs(), 1)
        self.assertIsNone(self.engine.store.get_external(
            "download:" + mindsync_delivery.hashlib.sha256(str(old_path.resolve()).encode()).hexdigest()
        ))
        recovered = self.engine.store.list({"ready"}, limit=10)
        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0]["source"], "download_scan")
        self.assertEqual(recovered[0]["remote_task_id"], "217901")

    def test_download_scan_is_persistent_and_idempotent(self):
        self.engine.store.set_meta("download_scan_baseline_time", str(time.time() - 20))
        generated = self.settings.download_roots[0] / "video-generation-217902-1.mp4"
        generated.parent.mkdir(parents=True, exist_ok=True)
        generated.write_bytes(MP4 + b"generated")

        self.assertEqual(self.engine.discover_download_jobs(), 1)
        self.assertEqual(self.engine.discover_download_jobs(), 0)
        self.assertEqual(len(self.engine.store.list(limit=10)), 1)

    def test_download_scan_waits_until_file_is_valid(self):
        self.engine.store.set_meta("download_scan_baseline_time", str(time.time() - 20))
        generated = self.settings.download_roots[0] / "video-generation-217903-1.mp4"
        generated.parent.mkdir(parents=True, exist_ok=True)
        generated.write_bytes(b"partial")

        self.assertEqual(self.engine.discover_download_jobs(), 0)
        generated.write_bytes(MP4 + b"complete")
        self.assertEqual(self.engine.discover_download_jobs(), 1)

    def test_same_content_is_imported_once(self):
        self.engine.store.set_meta("bridge_baseline_initialized", "1")
        first_source = self.root / "first.mp4"
        second_source = self.root / "second.mp4"
        first_source.write_bytes(MP4)
        second_source.write_bytes(MP4)
        first, _ = self.engine.store.create(
            source="bridge", external_id="bridge:first", title="first",
            status_value="ready", source_path=str(first_source)
        )
        second, _ = self.engine.store.create(
            source="quark", external_id="quark:second", title="second",
            status_value="ready", source_path=str(second_source)
        )
        self.engine._prepare_source(first)
        self.engine._prepare_source(second)

        self.engine.process_one()
        second_result = self.engine.process_one()

        self.assertEqual(len(self.importer.paths), 1)
        self.assertEqual(second_result["status"], "completed")
        self.assertIsNotNone(second_result["duplicate_of"])

    def test_role_naming_uses_month_day_and_increments_without_overwrite(self):
        created_at = time.mktime((2026, 8, 12, 9, 0, 0, 0, 0, -1))
        self.engine.settings.output_root.mkdir(parents=True, exist_ok=True)
        (self.engine.settings.output_root / "0812_李诞_口播1.mp4").write_bytes(MP4)
        first, _ = self.engine.store.create(
            source="bridge", external_id="bridge:role-first", title="first",
            status_value="ready", remote_task_id="1", ip_role="李诞",
        )
        second, _ = self.engine.store.create(
            source="bridge", external_id="bridge:role-second", title="second",
            status_value="ready", remote_task_id="2", ip_role="李诞",
        )
        self.engine.store.update(first["id"], managed_path=str(self.engine.settings.output_root / "0812_李诞_口播2.mp4"))
        first = self.engine.store.get(first["id"])
        second = self.engine.store.get(second["id"])
        self.engine.store._connection.execute(
            "UPDATE deliveries SET created_at = ? WHERE id IN (?, ?)",
            (created_at, first["id"], second["id"]),
        )
        self.engine.store._connection.commit()
        second = self.engine.store.get(second["id"])

        named = self.engine._managed_output_path(second, self.root / "source.mp4")

        self.assertEqual(named.name, "0812_李诞_口播3.mp4")

    def test_unknown_role_uses_explicit_safe_fallback_name(self):
        delivery, _ = self.engine.store.create(
            source="download_scan", external_id="download:unknown", title="unknown",
            status_value="ready",
        )
        named = self.engine._managed_output_path(delivery, self.root / "source.mp4")
        self.assertRegex(named.name, r"^\d{4}_未识别IP_口播1\.mp4$")

    def test_quark_event_extracts_explicit_role_label(self):
        event = mindsync_delivery.QuarkCompletion(
            event_id="card-role-123", fingerprint="role-1234", title="IP角色：李诞 口播测试"
        )
        delivery, _ = self.engine.submit_quark_completion(event)
        self.assertEqual(delivery["ip_role"], "李诞")

    def test_active_user_keeps_video_queued(self):
        importer = FakeImporter(ready=False, probe_code="USER_ACTIVE")
        self.engine.importer = importer
        source = self.root / "active.mp4"
        source.write_bytes(MP4)
        delivery, _ = self.engine.store.create(
            source="bridge", external_id="bridge:active", title="active",
            status_value="ready", source_path=str(source)
        )
        self.engine._prepare_source(delivery)

        result = self.engine.process_one()

        self.assertEqual(result["status"], "waiting_idle")
        self.assertEqual(importer.paths, [])

    def test_unknown_import_is_terminal_and_not_retried(self):
        self.engine.importer = FakeImporter(import_ok=False, import_code="IMPORT_UNKNOWN")
        source = self.root / "unknown.mp4"
        source.write_bytes(MP4)
        delivery, _ = self.engine.store.create(
            source="bridge", external_id="bridge:unknown", title="unknown",
            status_value="ready", source_path=str(source)
        )
        self.engine._prepare_source(delivery)

        result = self.engine.process_one()

        self.assertEqual(result["status"], "import_unknown")
        self.assertIsNone(self.engine.process_one())

    def test_import_not_started_is_deferred_without_immediate_refocus(self):
        self.engine.importer = FakeImporter(
            import_ok=False, import_code="IMPORT_NOT_STARTED"
        )
        source = self.root / "deferred.mp4"
        source.write_bytes(MP4 + b"deferred")
        delivery, _ = self.engine.store.create(
            source="bridge",
            external_id="bridge:deferred",
            title="deferred",
            status_value="ready",
            source_path=str(source),
        )
        self.engine._prepare_source(delivery)

        result = self.engine.process_one()

        self.assertEqual(result["status"], "waiting_editor")
        self.assertEqual(result["import_attempts"], 1)
        self.assertGreater(result["next_attempt_at"], time.time())
        self.assertIsNone(self.engine.process_one())
        self.assertEqual(len(self.engine.importer.paths), 1)

    def test_import_stops_after_three_failed_attempts(self):
        self.engine.importer = FakeImporter(
            import_ok=False, import_code="IMPORT_NOT_STARTED"
        )
        source = self.root / "retry-limit.mp4"
        source.write_bytes(MP4 + b"retry-limit")
        delivery, _ = self.engine.store.create(
            source="bridge",
            external_id="bridge:retry-limit",
            title="retry limit",
            status_value="ready",
            source_path=str(source),
        )
        delivery = self.engine._prepare_source(delivery)

        for attempt in range(1, 4):
            if attempt > 1:
                delivery = self.engine.store.update(
                    delivery["id"], next_attempt_at=time.time() - 1
                )
            delivery = self.engine.process_one()

        self.assertEqual(delivery["status"], "failed")
        self.assertEqual(delivery["error_code"], "IMPORT_RETRY_EXHAUSTED")
        self.assertEqual(delivery["import_attempts"], 3)
        self.assertEqual(len(self.engine.importer.paths), 3)

    def test_tick_batches_successful_imports_in_one_focus_window(self):
        for index in range(2):
            source = self.root / f"batch-{index}.mp4"
            source.write_bytes(MP4 + str(index).encode("ascii"))
            delivery, _ = self.engine.store.create(
                source="bridge",
                external_id=f"bridge:batch-{index}",
                title=f"batch {index}",
                status_value="ready",
                source_path=str(source),
            )
            self.engine._prepare_source(delivery)

        self.engine.tick()

        self.assertEqual(len(self.importer.paths), 2)
        self.assertTrue(
            all(item["status"] == "completed" for item in self.engine.store.list(limit=10))
        )

    def test_target_task_mode_only_processes_requested_remote_task(self):
        self.engine.settings = replace(
            self.engine.settings, target_remote_task_id="217672"
        )
        for task_id in ("217671", "217672"):
            source = self.root / f"video-generation-{task_id}-1.mp4"
            source.write_bytes(MP4 + task_id.encode("ascii"))
            delivery, _ = self.engine.store.create(
                source="bridge",
                external_id=f"bridge:{task_id}",
                title=task_id,
                status_value="ready",
                remote_task_id=task_id,
                source_path=str(source),
            )
            self.engine._prepare_source(delivery)

        result = self.engine.process_one()

        self.assertEqual(result["remote_task_id"], "217672")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(
            self.engine.store.get_external("bridge:217671")["status"], "ready"
        )

    def test_startup_resumes_only_explicitly_paused_ui_test(self):
        paused, _ = self.engine.store.create(
            source="bridge",
            external_id="bridge:paused",
            title="paused",
            status_value="failed",
        )
        self.engine.store.update(
            paused["id"],
            error_code="MANUAL_UI_TEST",
            error_message="paused",
            import_attempts=2,
            next_attempt_at=time.time() + 100,
        )

        self.assertEqual(self.engine.store.resume_paused_imports(), 1)
        resumed = self.engine.store.get(paused["id"])
        self.assertEqual(resumed["status"], "ready")
        self.assertIsNone(resumed["error_code"])
        self.assertEqual(resumed["import_attempts"], 0)
        self.assertIsNone(resumed["next_attempt_at"])

    def test_bridge_zip_expands_and_imports_every_video(self):
        archive = self.root / "video-generation-218000.zip"
        with zipfile.ZipFile(archive, "w") as output:
            output.writestr("one.mp4", MP4 + b"one")
            output.writestr("nested/two.mp4", MP4 + b"two")
            output.writestr("notes.txt", b"ignored")
        delivery, _ = self.engine.store.create(
            source="bridge", external_id="bridge:archive", title="archive",
            status_value="ready", source_path=str(archive)
        )

        prepared = self.engine._prepare_source(delivery)
        self.assertEqual(prepared["status"], "ready")
        self.engine.process_one()
        self.engine.process_one()

        self.assertEqual(len(self.importer.paths), 2)
        self.assertTrue(all(path.is_file() for path in self.importer.paths))


class DeliveryApiTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.settings = make_settings(self.root)
        create_bridge_db(self.settings.bridge_state_path)

    def tearDown(self):
        self.tempdir.cleanup()

    def test_health_userscript_and_authenticated_idempotent_event(self):
        app = mindsync_delivery.create_app(
            self.settings,
            importer=FakeImporter(),
            notifier=FakeNotifier(),
            start_worker=False,
        )
        with TestClient(app) as client:
            health = client.get("/health")
            self.assertEqual(health.status_code, 200)
            self.assertTrue(health.json()["ok"])

            script = client.get("/mindsync-delivery.user.js")
            self.assertEqual(script.status_code, 200)
            self.assertIn("MindSync 本地自动交付", script.text)
            self.assertIn(app.state.delivery.token, script.text)

            payload = {"event_id": "card-abcdef12", "fingerprint": "abcdef12"}
            denied = client.post("/v1/quark/completions", json=payload)
            self.assertEqual(denied.status_code, 401)
            headers = {"X-MindSync-Delivery-Token": app.state.delivery.token}
            created = client.post("/v1/quark/completions", json=payload, headers=headers)
            replay = client.post("/v1/quark/completions", json=payload, headers=headers)
            self.assertEqual(created.status_code, 202)
            self.assertTrue(created.json()["submitted"])
            self.assertFalse(replay.json()["submitted"])


class DeliveryWatcherTests(unittest.IsolatedAsyncioTestCase):
    async def test_file_event_wakes_delivery_without_waiting_for_poll(self):
        tempdir = tempfile.TemporaryDirectory()
        root = Path(tempdir.name)
        settings = replace(
            make_settings(root, settle=0.05),
            scan_seconds=30,
        )
        create_bridge_db(settings.bridge_state_path)
        importer = FakeImporter()
        engine = mindsync_delivery.DeliveryEngine(
            settings, importer=importer, notifier=FakeNotifier()
        )
        try:
            await engine.start()
            await asyncio.sleep(0.1)
            started = time.monotonic()
            generated = settings.download_roots[0] / "video-generation-218100-1.mp4"
            generated.write_bytes(MP4 + b"watch-event")
            delivery = None
            for _ in range(100):
                delivery = engine.store.get_external(
                    "download:"
                    + mindsync_delivery.hashlib.sha256(
                        str(generated.resolve()).encode("utf-8")
                    ).hexdigest()
                )
                if delivery and delivery["status"] == "completed":
                    break
                await asyncio.sleep(0.02)
            self.assertIsNotNone(delivery)
            self.assertEqual(delivery["status"], "completed")
            self.assertLess(time.monotonic() - started, 2.0)
            self.assertEqual(len(importer.paths), 1)
        finally:
            await engine.stop()
            tempdir.cleanup()


class JianyingImporterTests(unittest.TestCase):
    def test_probe_waits_while_user_is_active(self):
        settings = replace(make_settings(Path(tempfile.mkdtemp())), idle_seconds=12)
        importer = mindsync_delivery.JianyingImporter(settings)
        with patch.object(importer, "_idle_seconds", return_value=1.0):
            ready, code, _ = importer.probe()
        self.assertFalse(ready)
        self.assertEqual(code, "USER_ACTIVE")

    def test_import_confirms_media_name_in_library(self):
        settings = make_settings(Path(tempfile.mkdtemp()))
        importer = mindsync_delivery.JianyingImporter(settings)
        completed = subprocess.CompletedProcess([], 0, stdout="IMPORTED\n", stderr="")
        with (
            patch.object(importer, "_run_applescript", return_value=completed) as run,
            patch.object(importer, "already_contains", return_value=True),
        ):
            imported, code, message = importer.import_file(Path("/tmp/mindsync-123.mp4"))
        self.assertTrue(imported)
        self.assertIsNone(code)
        self.assertIsNone(message)
        self.assertEqual(run.call_args.args[-1], "/tmp/mindsync-123.mp4")
        self.assertIn('keystroke "i" using command down', run.call_args.args[0])
        self.assertIn('windowName is "打开"', run.call_args.args[0])
        self.assertIn('"open-panel"', run.call_args.args[0])
        self.assertIn("set the clipboard to mediaPath", run.call_args.args[0])
        self.assertIn('keystroke "a" using command down', run.call_args.args[0])
        self.assertIn('keystroke "v" using command down', run.call_args.args[0])
        self.assertIn("set the clipboard to savedClipboard", run.call_args.args[0])
        self.assertNotIn("keystroke mediaPath", run.call_args.args[0])
        self.assertIn('click button "导入" of chooserWindow', run.call_args.args[0])

    def test_closed_chooser_without_draft_record_is_not_reported_completed(self):
        settings = make_settings(Path(tempfile.mkdtemp()))
        importer = mindsync_delivery.JianyingImporter(settings)
        completed = subprocess.CompletedProcess([], 0, stdout="IMPORTED\n", stderr="")
        with (
            patch.object(importer, "_run_applescript", return_value=completed),
            patch.object(importer, "already_contains", return_value=False),
        ):
            imported, code, message = importer.import_file(Path("/tmp/mindsync-123.mp4"))
        self.assertFalse(imported)
        self.assertEqual(code, "IMPORT_UNKNOWN")
        self.assertIn("未记录", message)

    def test_import_without_chooser_is_safe_to_retry(self):
        settings = make_settings(Path(tempfile.mkdtemp()))
        importer = mindsync_delivery.JianyingImporter(settings)
        completed = subprocess.CompletedProcess([], 0, stdout="CHOOSER_NOT_OPEN\n", stderr="")
        with patch.object(importer, "_run_applescript", return_value=completed):
            imported, code, _ = importer.import_file(Path("/tmp/mindsync-123.mp4"))
        self.assertFalse(imported)
        self.assertEqual(code, "IMPORT_NOT_STARTED")

    def test_detects_source_already_in_open_draft(self):
        root = Path(tempfile.mkdtemp())
        settings = replace(make_settings(root), jianying_projects_root=root / "projects")
        draft = settings.jianying_projects_root / "current"
        content = draft / "subdraft" / "one" / "draft_content.json"
        content.parent.mkdir(parents=True)
        (draft / ".locked").touch()
        source = root / "downloads" / "video-generation-217999-1.mp4"
        content.write_text(
            mindsync_delivery.json.dumps({"materials": [{"path": str(source)}]}),
            encoding="utf-8",
        )
        importer = mindsync_delivery.JianyingImporter(settings)

        self.assertTrue(importer.already_contains(source))
        self.assertFalse(importer.already_contains(root / "missing.mp4"))

    def test_detects_same_remote_task_from_a_different_directory(self):
        root = Path(tempfile.mkdtemp())
        settings = replace(make_settings(root), jianying_projects_root=root / "projects")
        draft = settings.jianying_projects_root / "current"
        content = draft / "subdraft" / "one" / "draft_content.json"
        content.parent.mkdir(parents=True)
        (draft / ".locked").touch()
        content.write_text(
            mindsync_delivery.json.dumps(
                {"materials": [{"path": "/another/location/seedance_217999_1.mp4"}]}
            ),
            encoding="utf-8",
        )
        importer = mindsync_delivery.JianyingImporter(settings)

        self.assertTrue(
            importer.already_contains(
                root / "downloads" / "video-generation-217999-1.mp4"
            )
        )


if __name__ == "__main__":
    unittest.main()

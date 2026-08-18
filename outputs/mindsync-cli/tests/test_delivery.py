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


def make_settings(root: Path, *, settle=0.0, auto_import=True):
    return mindsync_delivery.DeliverySettings(
        state_path=root / "state" / "delivery.sqlite3",
        bridge_state_path=root / "state" / "jobs.sqlite3",
        output_root=root / "output",
        download_roots=(root / "downloads",),
        token_path=root / "state" / "token",
        auto_import=auto_import,
        scan_seconds=0.01,
        download_settle_seconds=settle,
        download_timeout_seconds=30,
        idle_seconds=0,
        command_timeout_seconds=1,
        import_verify_seconds=0,
        account_monitor_enabled=False,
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

    def test_bridge_notifies_as_soon_as_result_is_downloadable(self):
        self.engine.store.set_meta("bridge_baseline_initialized", "1")
        connection = sqlite3.connect(self.settings.bridge_state_path)
        connection.execute(
            "INSERT INTO jobs VALUES (?, 'video', 'downloading', ?, NULL, 'video/mp4', ?)",
            ("new", "101", time.time()),
        )
        connection.commit()
        connection.close()

        self.assertEqual(self.engine.discover_bridge_jobs(), 1)
        delivery = self.engine.store.get_external("bridge:new")
        self.assertEqual(delivery["status"], "waiting_bridge_file")
        self.assertEqual(delivery["notified_completed"], 1)
        self.assertEqual(
            self.notifier.messages,
            [("MindSync 视频生成完成", "视频已生成（任务 101）。")],
        )
        self.assertEqual(self.engine.discover_bridge_jobs(), 0)
        self.assertEqual(len(self.notifier.messages), 1)

    def test_bridge_reconciles_naming_metadata_for_inflight_delivery_after_restart(self):
        self.engine.store.set_meta("bridge_baseline_initialized", "1")
        delivery, _ = self.engine.store.create(
            source="bridge",
            external_id="bridge:inflight-naming",
            title="inflight",
            status_value="waiting_bridge_file",
            remote_task_id="102",
        )
        connection = sqlite3.connect(self.settings.bridge_state_path)
        connection.execute("ALTER TABLE jobs ADD COLUMN payload_json TEXT")
        payload = {
            "ip_role": "李诞",
            "brand": "燕之坊",
            "talking_head_number": 1,
            "segment_number": 2,
            "generation_attempt": 3,
            "duration_seconds": 12,
        }
        connection.execute(
            "INSERT INTO jobs (id, kind, status, remote_task_id, result_path, media_type, updated_at, payload_json) "
            "VALUES (?, 'video', 'downloading', ?, NULL, 'video/mp4', ?, ?)",
            ("inflight-naming", "102", time.time(), mindsync_delivery.json.dumps(payload)),
        )
        connection.commit()
        connection.close()

        self.assertEqual(self.engine.discover_bridge_jobs(), 0)

        updated = self.engine.store.get(delivery["id"])
        self.assertEqual(updated["brand"], "燕之坊")
        self.assertEqual(updated["ip_role"], "李诞")
        self.assertEqual(updated["talking_head_number"], 1)
        self.assertEqual(updated["segment_number"], 2)
        self.assertEqual(updated["generation_attempt"], 3)
        self.assertEqual(updated["duration_seconds"], 12)

    def test_quark_completion_notifies_once_before_download_binding(self):
        event = mindsync_delivery.QuarkCompletion(
            event_id="card-notify-123",
            fingerprint="notify-1234",
            title="IP角色：李诞 新口播",
        )

        delivery, created = self.engine.submit_quark_completion(event)
        replay, replay_created = self.engine.submit_quark_completion(event)

        self.assertTrue(created)
        self.assertFalse(replay_created)
        self.assertEqual(delivery["notified_completed"], 1)
        self.assertEqual(replay["id"], delivery["id"])
        self.assertEqual(
            self.notifier.messages,
            [("MindSync 视频生成完成", "视频已生成（李诞）。")],
        )

    def test_account_monitor_baselines_history_without_replaying_notifications(self):
        self.engine._run_account_snapshot = lambda: {
            "ok": True,
            "records": [
                {
                    "task_id": "223500",
                    "result_fingerprint": "fp-223500",
                    "status": "completed",
                    "text": "已完成",
                }
            ],
        }

        result = self.engine.poll_account_history()

        self.assertEqual(result["status"], "baseline")
        self.assertEqual(result["notified"], 0)
        self.assertEqual(self.notifier.messages, [])

    def test_account_monitor_notifies_processing_to_completed_once(self):
        self.engine.store.set_meta(
            "account_history_snapshot_v2",
            mindsync_delivery.json.dumps(
                {
                    "task:223501": {
                        "task_id": "223501",
                        "result_fingerprint": "fp-223501",
                        "status": "processing",
                    }
                }
            ),
        )
        payload = {
            "ok": True,
            "records": [
                {
                    "task_id": "223501",
                    "result_fingerprint": "fp-223501",
                    "status": "completed",
                    "text": "已完成",
                }
            ],
        }
        self.engine._run_account_snapshot = lambda: payload

        first = self.engine.poll_account_history()
        second = self.engine.poll_account_history()

        self.assertEqual(first["notified"], 1)
        self.assertEqual(second["notified"], 0)
        self.assertEqual(
            self.notifier.messages,
            [("MindSync 视频生成完成", "任务 223501已完成。")],
        )

    def test_account_monitor_does_not_duplicate_bridge_completion_notification(self):
        delivery, _ = self.engine.store.create(
            source="bridge",
            external_id="bridge:223502",
            title="bridge completion",
            status_value="waiting_bridge_file",
            remote_task_id="223502",
        )
        self.engine.store.update(delivery["id"], notified_completed=1)
        self.engine.store.set_meta(
            "account_history_snapshot_v2",
            mindsync_delivery.json.dumps(
                {"task:223502": {"task_id": "223502", "status": "processing"}}
            ),
        )
        self.engine._run_account_snapshot = lambda: {
            "ok": True,
            "records": [{"task_id": "223502", "status": "completed"}],
        }

        result = self.engine.poll_account_history()

        self.assertEqual(result["notified"], 0)
        self.assertEqual(self.notifier.messages, [])

    def test_account_monitor_skips_profile_busy_without_error(self):
        self.engine._run_account_snapshot = lambda: {
            "ok": False,
            "error": {"code": "PROFILE_BUSY", "message": "busy"},
        }

        result = self.engine.poll_account_history()

        self.assertEqual(result, {"status": "busy", "notified": 0})
        self.assertIsNone(self.engine._account_monitor_last_error)

    def test_account_monitor_does_not_replace_nonempty_baseline_with_empty_snapshot(self):
        previous = {"task:223503": {"task_id": "223503", "status": "processing"}}
        self.engine.store.set_meta(
            "account_history_snapshot_v2", mindsync_delivery.json.dumps(previous)
        )
        self.engine._run_account_snapshot = lambda: {"ok": True, "records": []}

        result = self.engine.poll_account_history()

        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["notified"], 0)
        self.assertEqual(
            mindsync_delivery.json.loads(
                self.engine.store.get_meta("account_history_snapshot_v2")
            ),
            previous,
        )

    def test_notification_only_mode_never_calls_jianying(self):
        self.engine.settings = replace(self.engine.settings, auto_import=False)
        source = self.root / "notification-only.mp4"
        source.write_bytes(MP4)
        delivery, _ = self.engine.store.create(
            source="bridge",
            external_id="bridge:notification-only",
            title="notification only",
            status_value="ready",
            source_path=str(source),
        )
        self.engine._prepare_source(delivery)

        result = self.engine.process_one()

        self.assertEqual(result["status"], "downloaded")
        self.assertEqual(self.importer.paths, [])
        self.assertEqual(self.notifier.messages, [])

    def test_explicit_request_requeues_only_one_downloaded_video(self):
        first_path = self.settings.output_root / "first.mp4"
        second_path = self.settings.output_root / "second.mp4"
        first_path.parent.mkdir(parents=True, exist_ok=True)
        first_path.write_bytes(MP4 + b"first")
        second_path.write_bytes(MP4 + b"second")
        first, _ = self.engine.store.create(
            source="bridge",
            external_id="bridge:first-downloaded",
            title="first",
            status_value="downloaded",
        )
        second, _ = self.engine.store.create(
            source="bridge",
            external_id="bridge:second-downloaded",
            title="second",
            status_value="downloaded",
        )
        self.engine.store.update(first["id"], managed_path=str(first_path))
        self.engine.store.update(second["id"], managed_path=str(second_path))

        queued, changed = self.engine.request_import(first["id"])

        self.assertTrue(changed)
        self.assertEqual(queued["status"], "ready")
        self.assertEqual(self.engine.store.get(second["id"])["status"], "downloaded")

    def test_unknown_import_result_cannot_be_requeued(self):
        path = self.settings.output_root / "unknown.mp4"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(MP4)
        delivery, _ = self.engine.store.create(
            source="bridge",
            external_id="bridge:unknown-import",
            title="unknown",
            status_value="import_unknown",
        )
        self.engine.store.update(delivery["id"], managed_path=str(path))

        with self.assertRaisesRegex(ValueError, "IMPORT_RESULT_UNKNOWN"):
            self.engine.request_import(delivery["id"])

    def test_reconcile_repairs_only_unknown_item_confirmed_in_open_draft(self):
        confirmed_path = self.settings.output_root / "confirmed.mp4"
        missing_path = self.settings.output_root / "missing.mp4"
        confirmed_path.parent.mkdir(parents=True, exist_ok=True)
        confirmed_path.write_bytes(MP4)
        confirmed, _ = self.engine.store.create(
            source="download_scan", external_id="download:confirmed", title="confirmed",
            status_value="import_unknown", source_path=str(confirmed_path),
        )
        missing, _ = self.engine.store.create(
            source="download_scan", external_id="download:missing", title="missing",
            status_value="import_unknown", source_path=str(missing_path),
        )
        self.engine.importer.already_contains = lambda *paths: confirmed_path in paths

        repaired = self.engine.reconcile_confirmed_imports()

        self.assertEqual(repaired, 1)
        self.assertEqual(self.engine.store.get(confirmed["id"])["status"], "completed")
        self.assertEqual(self.engine.store.get(missing["id"])["status"], "import_unknown")

    def test_quark_event_binds_only_new_mindsync_download(self):
        event = mindsync_delivery.QuarkCompletion(
            event_id="card-12345678",
            fingerprint="12345678",
            title="德施曼/口播1:3",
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
        renamed = self.settings.download_roots[0] / "德施曼_口播1_3.mp4"
        self.assertEqual(Path(bound["source_path"]), renamed.resolve())
        self.assertTrue(renamed.is_file())
        self.assertFalse(generated.exists())

    def test_task_title_download_path_is_safe_and_collision_free(self):
        root = self.settings.download_roots[0]
        root.mkdir(parents=True, exist_ok=True)
        source = root / "video-generation-218001-1.mp4"
        source.write_bytes(MP4)
        existing = root / "品牌_IP_口播1_.mp4"
        existing.write_bytes(MP4 + b"existing")

        target = mindsync_delivery.titled_download_path(
            source, ' 品牌/IP:口播1? ', result_number=1
        )

        self.assertEqual(target.name, "品牌_IP_口播1__2.mp4")
        self.assertEqual(mindsync_delivery.safe_task_title_stem("..."), "MindSync任务")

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

    def test_same_content_is_blocked_after_unknown_first_import(self):
        self.engine.importer = FakeImporter(import_ok=False, import_code="IMPORT_UNKNOWN")
        first_source = self.root / "video-generation-223389-1.mp4"
        second_source = self.root / "seedance_223389_1.mp4"
        first_source.write_bytes(MP4 + b"same-result")
        second_source.write_bytes(MP4 + b"same-result")
        first, _ = self.engine.store.create(
            source="download_scan", external_id="download:first-unknown", title="first",
            status_value="ready", source_path=str(first_source),
        )
        second, _ = self.engine.store.create(
            source="download_scan", external_id="download:second-duplicate", title="second",
            status_value="ready", source_path=str(second_source),
        )
        self.engine._prepare_source(first)
        self.engine._prepare_source(second)

        first_result = self.engine.process_one()
        second_result = self.engine.process_one()

        self.assertEqual(first_result["error_code"], "IMPORT_UNKNOWN")
        self.assertEqual(second_result["error_code"], "DUPLICATE_IMPORT_BLOCKED")
        self.assertEqual(second_result["duplicate_of"], first_result["id"])
        self.assertEqual(len(self.engine.importer.paths), 1)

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

    def test_complete_metadata_uses_business_filename_before_import(self):
        source = self.root / "source.mp4"
        source.write_bytes(MP4 + b"business-name")
        delivery, _ = self.engine.store.create(
            source="bridge",
            external_id="bridge:business-name",
            title="business-name",
            status_value="ready",
            ip_role="李诞",
            brand="燕之坊",
            talking_head_number=1,
            segment_number=2,
            generation_attempt=3,
            duration_seconds=12,
            source_path=str(source),
        )

        prepared = self.engine._prepare_source(delivery)

        self.assertEqual(
            Path(prepared["managed_path"]).name,
            "燕之坊_李诞_口播1_2_3_12s.mp4",
        )
        self.engine.process_one()
        self.assertEqual(self.importer.paths, [Path(prepared["managed_path"])])

    def test_complete_metadata_collision_adds_result_suffix_without_overwrite(self):
        existing = self.settings.output_root / "燕-之-坊_李诞_口播1_1_1_12s.mp4"
        existing.parent.mkdir(parents=True, exist_ok=True)
        existing.write_bytes(MP4 + b"existing")
        delivery, _ = self.engine.store.create(
            source="bridge",
            external_id="bridge:business-collision",
            title="business-collision",
            status_value="ready",
            ip_role="李诞",
            brand="燕/之_坊",
            talking_head_number=1,
            segment_number=1,
            generation_attempt=1,
            duration_seconds=12,
        )

        named = self.engine._managed_output_path(delivery, self.root / "source.mp4")

        self.assertEqual(named.name, "燕-之-坊_李诞_口播1_1_1_12s_结果2.mp4")
        self.assertEqual(existing.read_bytes(), MP4 + b"existing")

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
            status_value="ready", source_path=str(archive), ip_role="李诞",
            brand="燕之坊", talking_head_number=1, segment_number=1,
            generation_attempt=1, duration_seconds=12,
        )

        prepared = self.engine._prepare_source(delivery)
        self.assertEqual(prepared["status"], "ready")
        self.engine.process_one()
        self.engine.process_one()

        self.assertEqual(len(self.importer.paths), 2)
        self.assertTrue(all(path.is_file() for path in self.importer.paths))
        self.assertEqual(
            sorted(path.name for path in self.importer.paths),
            ["燕之坊_李诞_口播1_1_1_12s.mp4", "燕之坊_李诞_口播1_1_1_12s_结果2.mp4"],
        )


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
            self.assertTrue(health.json()["notification_enabled"])
            self.assertTrue(health.json()["auto_import"])

            script = client.get("/mindsync-delivery.user.js")
            self.assertEqual(script.status_code, 200)
            self.assertIn("MindSync 本地自动交付", script.text)
            self.assertIn("@version      0.9.9", script.text)
            self.assertIn(
                "@updateURL    http://127.0.0.1:8790/mindsync-delivery.user.js",
                script.text,
            )
            self.assertNotIn("输入网页任务名称", script.text)
            self.assertNotIn("data-mindsync-delivery-rename", script.text)
            self.assertNotIn("function addRenameButton", script.text)
            self.assertIn("function downloadButtons(root)", script.text)
            self.assertIn("querySelectorAll('button, [role=\"button\"]')", script.text)
            self.assertIn(
                "target?.closest('button, [role=\"button\"]')", script.text
            )
            self.assertIn("function taskTitle(card)", script.text)
            self.assertIn("function taskCard(button)", script.text)
            self.assertIn("const card = button ? taskCard(button) : null", script.text)
            self.assertIn("function reportManualDownload(card)", script.text)
            self.assertIn("download_clicked_at_ms: clickedAt", script.text)
            self.assertIn("const cards = taskCards()", script.text)
            self.assertNotIn("const cards = [...document.querySelectorAll('article')]", script.text)
            self.assertIn("function safeFilenameStem(value)", script.text)
            self.assertIn("HTMLAnchorElement.prototype.click", script.text)
            self.assertIn("title,", script.text)
            self.assertLess(script.text.index("report(payload, key, download)"), script.text.index("await download()"))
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

    def test_explicit_import_endpoint_requires_confirmation_and_queues_one_item(self):
        app = mindsync_delivery.create_app(
            self.settings,
            importer=FakeImporter(),
            notifier=FakeNotifier(),
            start_worker=False,
        )
        output = self.settings.output_root / "ready-to-import.mp4"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(MP4)
        delivery, _ = app.state.delivery.store.create(
            source="bridge",
            external_id="bridge:api-downloaded",
            title="api downloaded",
            status_value="downloaded",
        )
        app.state.delivery.store.update(delivery["id"], managed_path=str(output))

        with TestClient(app) as client:
            missing = client.post(f"/v1/deliveries/{delivery['id']}/import", json={})
            denied = client.post(
                f"/v1/deliveries/{delivery['id']}/import", json={"confirm": False}
            )
            queued = client.post(
                f"/v1/deliveries/{delivery['id']}/import", json={"confirm": True}
            )

        self.assertEqual(missing.status_code, 422)
        self.assertEqual(denied.status_code, 400)
        self.assertEqual(queued.status_code, 202)
        self.assertTrue(queued.json()["queued"])
        self.assertEqual(queued.json()["status"], "ready")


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
        self.assertEqual(run.call_args.args[-2], "/tmp/mindsync-123.mp4")
        self.assertEqual(run.call_args.args[-1], "mindsync-123.mp4")
        self.assertIn('click menu item "导入"', run.call_args.args[0])
        self.assertIn('menu bar item "文件"', run.call_args.args[0])
        self.assertNotIn('click at {', run.call_args.args[0])
        self.assertIn('windowName is "打开"', run.call_args.args[0])
        self.assertIn('"open-panel"', run.call_args.args[0])
        self.assertIn("set the clipboard to mediaPath", run.call_args.args[0])
        self.assertIn('keystroke "a" using command down', run.call_args.args[0])
        self.assertIn('keystroke "v" using command down', run.call_args.args[0])
        self.assertIn("set the clipboard to savedClipboard", run.call_args.args[0])
        self.assertIn("A second Return invokes the panel's default action", run.call_args.args[0])
        self.assertNotIn("keystroke mediaPath", run.call_args.args[0])
        self.assertNotIn("entire contents of chooserWindow", run.call_args.args[0])
        self.assertNotIn('click button "导入" of chooserWindow', run.call_args.args[0])
        self.assertNotIn('click button "打开" of chooserWindow', run.call_args.args[0])

    def test_import_confirms_one_new_virtual_library_material(self):
        settings = make_settings(Path(tempfile.mkdtemp()))
        importer = mindsync_delivery.JianyingImporter(settings)
        completed = subprocess.CompletedProcess([], 0, stdout="IMPORTED\n", stderr="")
        with (
            patch.object(importer, "_run_applescript", return_value=completed),
            patch.object(
                importer,
                "_open_project_material_snapshot",
                side_effect=[
                    ("/draft/current", frozenset({("", "folder"), ("folder", "old")})),
                    (
                        "/draft/current",
                        frozenset({("", "folder"), ("folder", "old"), ("folder", "new")}),
                    ),
                ],
            ),
            patch.object(importer, "already_contains", return_value=False),
        ):
            imported, code, message = importer.import_file(Path("/tmp/mindsync-123.mp4"))
        self.assertTrue(imported)
        self.assertIsNone(code)
        self.assertIsNone(message)

    def test_import_ignores_unrelated_virtual_library_refresh(self):
        settings = make_settings(Path(tempfile.mkdtemp()))
        importer = mindsync_delivery.JianyingImporter(settings)
        completed = subprocess.CompletedProcess([], 0, stdout="IMPORTED\n", stderr="")
        with (
            patch.object(importer, "_run_applescript", return_value=completed),
            patch.object(
                importer,
                "_open_project_material_snapshot",
                side_effect=[
                    ("/draft/current", frozenset({("", "folder")})),
                    (
                        "/draft/current",
                        frozenset(
                            {
                                ("", "folder"),
                                ("folder", "new-1"),
                                ("folder", "new-2"),
                                ("folder", "new-3"),
                                ("folder", "new-4"),
                                ("folder", "new-5"),
                            }
                        ),
                    ),
                ],
            ),
            patch.object(importer, "already_contains", return_value=True),
        ):
            imported, code, message = importer.import_file(Path("/tmp/mindsync-123.mp4"))
        self.assertTrue(imported)
        self.assertIsNone(code)
        self.assertIsNone(message)

    def test_import_rejects_draft_switch_during_verification(self):
        settings = make_settings(Path(tempfile.mkdtemp()))
        importer = mindsync_delivery.JianyingImporter(settings)
        completed = subprocess.CompletedProcess([], 0, stdout="IMPORTED\n", stderr="")
        with (
            patch.object(importer, "_run_applescript", return_value=completed),
            patch.object(
                importer,
                "_open_project_material_snapshot",
                side_effect=[
                    ("/draft/first", frozenset({("", "folder")})),
                    ("/draft/second", frozenset({("", "folder"), ("folder", "new")})),
                ],
            ),
            patch.object(importer, "already_contains", return_value=False),
        ):
            imported, code, message = importer.import_file(Path("/tmp/mindsync-123.mp4"))
        self.assertFalse(imported)
        self.assertEqual(code, "IMPORT_DRAFT_CHANGED")
        self.assertIn("切换", message)

    def test_diagnostics_exposes_current_locked_draft_snapshot(self):
        settings = make_settings(Path(tempfile.mkdtemp()))
        importer = mindsync_delivery.JianyingImporter(settings)
        with patch.object(
                importer,
                "_open_project_material_snapshot",
                return_value=("/draft/current", frozenset({("", "folder"), ("folder", "one")})),
            ):
            diagnostics = importer.diagnostics()
        self.assertTrue(diagnostics["draft_detected"])
        self.assertEqual(diagnostics["current_draft"], "/draft/current")
        self.assertEqual(diagnostics["material_relations"], 2)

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

    def test_detects_source_in_jianying_agency_config(self):
        root = Path(tempfile.mkdtemp())
        settings = replace(make_settings(root), jianying_projects_root=root / "projects")
        draft = settings.jianying_projects_root / "current"
        draft.mkdir(parents=True)
        (draft / ".locked").touch()
        source = root / "downloads" / "seedance_223392_1.mp4"
        (draft / "draft_agency_config.json").write_text(
            mindsync_delivery.json.dumps(
                {"marterials": [{"source_path": str(source), "use_converter": True}]}
            ),
            encoding="utf-8",
        )
        importer = mindsync_delivery.JianyingImporter(settings)

        self.assertTrue(importer.already_contains(source))
        self.assertFalse(importer.already_contains(root / "downloads" / "missing.mp4"))

    def test_exact_chooser_close_is_success_evidence(self):
        settings = make_settings(Path(tempfile.mkdtemp()))
        importer = mindsync_delivery.JianyingImporter(settings)
        completed = subprocess.CompletedProcess([], 0, stdout="IMPORTED_EXACT\n", stderr="")
        with patch.object(importer, "_run_applescript", return_value=completed):
            imported, code, message = importer.import_file(Path("/tmp/0813_李诞_口播1.mp4"))
        self.assertTrue(imported)
        self.assertIsNone(code)
        self.assertIsNone(message)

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

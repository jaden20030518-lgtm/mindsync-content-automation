import tempfile
import unittest
import contextlib
import base64
import io
import json
import struct
import zipfile
from argparse import Namespace
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import mindsync_cli


class CountLocator:
    def __init__(self, count, visible=True):
        self._count = count
        self._visible = visible

    def count(self):
        return self._count

    def is_visible(self):
        return self._visible

    def filter(self, **_kwargs):
        return self


class MarkerPage:
    def __init__(
        self,
        account_count=0,
        account_visible=True,
        dialog_count=0,
        login_button_count=0,
        password_login_button_count=0,
    ):
        self.account_count = account_count
        self.account_visible = account_visible
        self.dialog_count = dialog_count
        self.login_button_count = login_button_count
        self.password_login_button_count = password_login_button_count

    def locator(self, selector):
        if selector == mindsync_cli.AUTHENTICATED_SELECTOR:
            return CountLocator(self.account_count, self.account_visible)
        return CountLocator(0)

    def get_by_role(self, role, name=None, exact=None):
        if role == "dialog":
            return CountLocator(self.dialog_count)
        if role == "button" and name == "登录" and exact:
            return CountLocator(self.login_button_count)
        if role == "button" and name == "密码登录" and exact:
            return CountLocator(self.password_login_button_count)
        return CountLocator(0)


class FakeElement:
    def __init__(self, *, text="", visible=True, enabled=True, attributes=None):
        self.text = text
        self.visible = visible
        self.enabled = enabled
        self.attributes = attributes or {}
        self.clicked = False

    def is_visible(self):
        return self.visible

    def inner_text(self):
        return self.text

    def is_enabled(self):
        return self.enabled

    def get_attribute(self, name):
        return self.attributes.get(name)

    def click(self):
        self.clicked = True

    def evaluate(self, _script):
        return False


class FakeLocator:
    def __init__(self, items=()):
        self.items = list(items)

    def count(self):
        return len(self.items)

    def nth(self, index):
        return self.items[index]

    @property
    def first(self):
        return self.items[0]

    def filter(self, **_kwargs):
        return self

    def is_visible(self):
        return self.items[0].is_visible()

    def inner_text(self):
        return self.items[0].inner_text()

    def is_enabled(self):
        return self.items[0].is_enabled()

    def get_attribute(self, name):
        return self.items[0].get_attribute(name)

    def locator(self, _selector):
        return FakeLocator()


class VisibilityMarkerPage:
    def __init__(self, *, account=(), dialog=(), login=(), password_login=()):
        self.account = FakeLocator(FakeElement(visible=value) for value in account)
        self.dialog = FakeLocator(FakeElement(visible=value) for value in dialog)
        self.login = FakeLocator(FakeElement(visible=value) for value in login)
        self.password_login = FakeLocator(
            FakeElement(visible=value) for value in password_login
        )

    def locator(self, selector):
        if selector == mindsync_cli.AUTHENTICATED_SELECTOR:
            return self.account
        return FakeLocator()

    def get_by_role(self, role, name=None, exact=None):
        if role == "dialog":
            return self.dialog
        if role == "button" and name == "登录" and exact:
            return self.login
        if role == "button" and name == "密码登录" and exact:
            return self.password_login
        return FakeLocator()


class FakeSlider(FakeElement):
    def __init__(self, value, minimum, maximum):
        super().__init__(
            attributes={
                "aria-valuemin": str(minimum),
                "aria-valuemax": str(maximum),
                "aria-valuenow": str(value),
                "value": str(value),
            }
        )
        self.value = value

    def input_value(self):
        return str(self.value)

    def evaluate(self, _script):
        return "INPUT"

    def fill(self, value):
        self.value = int(value)
        self.attributes["aria-valuenow"] = value
        self.attributes["value"] = value

    def dispatch_event(self, _name):
        return None


class SettingsPage:
    def __init__(self, duration_sliders, count_sliders):
        self.sliders = {
            "视频时长": list(duration_sliders),
            "视频数量": list(count_sliders),
        }
        self.buttons = {
            "模型选择": FakeElement(text="Seedance 2.0 Fast"),
            "参考模式选择": FakeElement(text="全能参考"),
            "打开更多参数设置": FakeElement(text="9:16 720p 5条"),
            "设置视频时长": FakeElement(text="12 秒"),
            "设置生成数量": FakeElement(text="5 条"),
        }

    def get_by_role(self, role, name=None, exact=None):
        if role == "slider":
            matches = []
            for label, sliders in self.sliders.items():
                if name.search(label):
                    matches.extend(sliders)
            return FakeLocator(matches)
        if role == "button":
            item = self.buttons.get(name)
            return FakeLocator([item] if item else [])
        if role == "switch" and name == "静音" and exact:
            return FakeLocator(
                [FakeElement(attributes={"aria-checked": "false"})]
            )
        return FakeLocator()

    def locator(self, selector):
        if selector == mindsync_cli.SEND_SELECTOR:
            return FakeLocator([FakeElement(enabled=True)])
        prefix = 'button[aria-label="'
        if selector.startswith(prefix) and selector.endswith('"]'):
            item = self.buttons.get(selector[len(prefix) : -2])
            return FakeLocator([item] if item else [])
        if selector in (mindsync_cli.PROMPT_SELECTOR, 'input[type="file"]'):
            return FakeLocator([FakeElement()])
        return FakeLocator()


class ResultArticle:
    def __init__(self, download_button, *, image_count=0, result_button_count=0):
        self.download_button = download_button
        self.image_count = image_count
        self.result_button_count = result_button_count

    def inner_text(self):
        return "已完成"

    def locator(self, selector):
        if selector == mindsync_cli.DOWNLOAD_ALL_SELECTOR:
            return FakeLocator([self.download_button])
        if selector == "img":
            return FakeLocator(FakeElement() for _ in range(self.image_count))
        if selector == mindsync_cli.IMAGE_RESULT_BUTTON_SELECTOR:
            return FakeLocator(
                FakeElement() for _ in range(self.result_button_count)
            )
        return FakeLocator()


class DownloadPage:
    def __init__(self, download_context, *, url=mindsync_cli.VIDEO_URL):
        self.download_context = download_context
        self.url = url

    def expect_download(self, timeout):
        if isinstance(self.download_context, Exception):
            raise self.download_context
        return self.download_context


class CliSafetyTests(unittest.TestCase):
    @staticmethod
    def write_iso_video(path, duration_seconds):
        def box(kind, payload):
            return struct.pack(">I4s", len(payload) + 8, kind) + payload

        timescale = 1000
        mvhd = b"\x00\x00\x00\x00" + struct.pack(
            ">IIII", 0, 0, timescale, int(duration_seconds * timescale)
        )
        path.write_bytes(box(b"moov", box(b"mvhd", mvhd)))

    def test_prepare_remove_subtitles_validates_video_without_browser(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            video = Path(temp_dir) / "input.mp4"
            self.write_iso_video(video, 4)
            args = mindsync_cli.build_parser().parse_args(
                ["prepare-remove-subtitles", "--video", str(video)]
            )
            with patch.object(mindsync_cli, "browser_session") as browser:
                result = mindsync_cli.command_prepare_remove_subtitles(args)
            self.assertEqual(result["status"], "prepared")
            self.assertEqual(result["video"]["duration_seconds"], 4.0)
            browser.assert_not_called()

    def test_video_batch_requires_confirmation_before_browser_launch(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            plan = Path(temp_dir) / "batch.json"
            plan.write_text(
                json.dumps([{"prompt": "第一段", "duration_seconds": 4}]),
                encoding="utf-8",
            )
            args = Namespace(
                confirm=False,
                batch_file=str(plan),
                profile="/tmp/unused",
                headless=True,
                timeout_ms=1000,
                asset=[],
                ratio="9:16",
                model=mindsync_cli.DEFAULT_MODEL,
                reference_mode="全能参考",
                resolution="720p",
                count=1,
                mute=None,
                wait_seconds=1,
            )
            with patch.object(mindsync_cli, "browser_session") as browser:
                with self.assertRaises(mindsync_cli.CliError) as raised:
                    mindsync_cli.command_generate_video_batch(args)
            self.assertEqual(raised.exception.code, "CONFIRMATION_REQUIRED")
            browser.assert_not_called()

    def test_video_batch_uploads_once_and_reuses_one_browser_session(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            plan = Path(temp_dir) / "batch.json"
            plan.write_text(
                json.dumps(
                    [
                        {"name": "第一段", "prompt": "提示词一", "duration_seconds": 4},
                        {"name": "第二段", "prompt": "提示词二", "duration_seconds": 5},
                    ]
                ),
                encoding="utf-8",
            )
            args = Namespace(
                confirm=True,
                batch_file=str(plan),
                profile="/tmp/unused",
                headless=True,
                timeout_ms=1000,
                asset=["/tmp/图片1.png", "/tmp/视频1.mp4"],
                ratio="9:16",
                model=mindsync_cli.DEFAULT_MODEL,
                reference_mode="全能参考",
                resolution="720p",
                count=1,
                mute=None,
                wait_seconds=1,
            )
            page = object()
            preview = Path(temp_dir) / "before-submit.png"
            args.preview_out = str(preview)
            prepared = {"settings": {"model": args.model}}
            submitted = [
                {"index": 0, "status": "processing", "task_id": "remote-1"},
                {"index": 1, "status": "processing", "task_id": "remote-2"},
            ]
            with (
                patch.object(
                    mindsync_cli,
                    "browser_session",
                    return_value=contextlib.nullcontext(object()),
                ) as browser,
                patch.object(mindsync_cli, "first_page", return_value=page),
                patch.object(mindsync_cli, "validated_assets", return_value=[]),
                patch.object(
                    mindsync_cli, "prepare_generation", return_value=prepared
                ) as first_prepare,
                patch.object(
                    mindsync_cli,
                    "prepare_following_video_generation",
                    return_value=prepared,
                ) as following_prepare,
                patch.object(
                    mindsync_cli, "_submit_prepared_video", side_effect=submitted
                ) as submit,
                patch.object(
                    mindsync_cli,
                    "capture_generation_panel",
                    side_effect=lambda _page, path: path.write_bytes(b"png"),
                ) as capture,
            ):
                result = mindsync_cli.command_generate_video_batch(args)

            self.assertEqual(result["status"], "submitted")
            self.assertEqual(len(result["items"]), 2)
            browser.assert_called_once()
            first_args = first_prepare.call_args.args[1]
            following_args = following_prepare.call_args.args[1]
            self.assertEqual(first_args.asset, args.asset)
            self.assertTrue(first_args.allow_upload)
            self.assertEqual(following_args.asset, [])
            self.assertFalse(following_args.allow_upload)
            self.assertEqual(submit.call_count, 2)
            self.assertEqual(result["preview_path"], str(preview.resolve()))
            self.assertTrue(preview.is_file())
            capture.assert_called_once_with(page, preview.resolve())

    def test_video_batch_stops_before_preparing_another_item_after_unknown_submit(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            plan = Path(temp_dir) / "batch.json"
            plan.write_text(
                json.dumps(
                    [
                        {"prompt": "提示词一", "duration_seconds": 4},
                        {"prompt": "提示词二", "duration_seconds": 5},
                        {"prompt": "提示词三", "duration_seconds": 6},
                    ]
                ),
                encoding="utf-8",
            )
            args = Namespace(
                confirm=True,
                batch_file=str(plan),
                profile="/tmp/unused",
                headless=True,
                timeout_ms=1000,
                asset=[],
                ratio="9:16",
                model=mindsync_cli.DEFAULT_MODEL,
                reference_mode="全能参考",
                resolution="720p",
                count=1,
                mute=None,
                wait_seconds=1,
            )
            unknown = mindsync_cli.CliError(
                "SUBMITTED_STATUS_UNKNOWN",
                "second item identity is unknown",
                details={"submitted": True, "item_index": 1, "retry_safe": False},
            )
            with (
                patch.object(
                    mindsync_cli,
                    "browser_session",
                    return_value=contextlib.nullcontext(object()),
                ),
                patch.object(mindsync_cli, "first_page", return_value=object()),
                patch.object(mindsync_cli, "validated_assets", return_value=[]),
                patch.object(
                    mindsync_cli,
                    "prepare_generation",
                    return_value={"settings": {}},
                ),
                patch.object(
                    mindsync_cli,
                    "prepare_following_video_generation",
                    return_value={"settings": {}},
                ) as following_prepare,
                patch.object(
                    mindsync_cli,
                    "_submit_prepared_video",
                    side_effect=[
                        {"index": 0, "status": "processing", "task_id": "remote-1"},
                        unknown,
                    ],
                ) as submit,
            ):
                result = mindsync_cli.command_generate_video_batch(args)

            self.assertEqual(result["status"], "stopped")
            self.assertEqual(result["submitted_count"], 1)
            self.assertEqual(result["stopped"]["code"], "SUBMITTED_STATUS_UNKNOWN")
            self.assertFalse(result["stopped"]["retry_safe"])
            self.assertEqual(following_prepare.call_count, 1)
            self.assertEqual(submit.call_count, 2)

    def test_video_batch_does_not_submit_when_preview_is_not_saved(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            plan = Path(temp_dir) / "batch.json"
            plan.write_text(
                json.dumps([{"prompt": "提示词一", "duration_seconds": 4}]),
                encoding="utf-8",
            )
            args = Namespace(
                confirm=True,
                batch_file=str(plan),
                profile="/tmp/unused",
                headless=True,
                timeout_ms=1000,
                asset=[],
                ratio="9:16",
                model=mindsync_cli.DEFAULT_MODEL,
                reference_mode="全能参考",
                resolution="720p",
                count=1,
                mute=None,
                wait_seconds=1,
                preview_out=str(Path(temp_dir) / "missing.png"),
            )

            with (
                patch.object(
                    mindsync_cli,
                    "browser_session",
                    return_value=contextlib.nullcontext(object()),
                ),
                patch.object(
                    mindsync_cli, "first_page", return_value=object()
                ),
                patch.object(mindsync_cli, "validated_assets", return_value=[]),
                patch.object(
                    mindsync_cli,
                    "prepare_generation",
                    return_value={"settings": {"model": args.model}},
                ),
                patch.object(mindsync_cli, "_submit_prepared_video") as submit,
                patch.object(
                    mindsync_cli,
                    "capture_generation_panel",
                    side_effect=mindsync_cli.CliError(
                        "PREVIEW_CAPTURE_FAILED", "missing", mindsync_cli.EXIT_PAGE
                    ),
                ),
            ):
                result = mindsync_cli.command_generate_video_batch(args)

            self.assertEqual(result["status"], "stopped")
            self.assertEqual(result["stopped"]["code"], "PREVIEW_CAPTURE_FAILED")
            self.assertEqual(result["submitted_count"], 0)
            submit.assert_not_called()

    def test_remove_subtitles_rejects_long_video_and_requires_both_confirmations(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            video = Path(temp_dir) / "input.mov"
            self.write_iso_video(video, 31)
            with self.assertRaises(mindsync_cli.CliError) as raised:
                mindsync_cli.validate_subtitle_video(video)
            self.assertEqual(raised.exception.code, "VIDEO_TOO_LONG")

            args = Namespace(
                video=str(video),
                allow_upload=False,
                confirm=False,
                profile="/tmp/unused",
                headless=True,
                timeout_ms=1000,
                wait_seconds=1,
            )
            with patch.object(mindsync_cli, "browser_session") as browser:
                with self.assertRaises(mindsync_cli.CliError) as confirmation:
                    mindsync_cli.command_remove_subtitles(args)
            self.assertEqual(confirmation.exception.code, "UPLOAD_CONFIRMATION_REQUIRED")
            browser.assert_not_called()

    def test_subtitle_fingerprint_ignores_status_and_download_action(self):
        processing = "处理中\nclip.mp4\n今天 12:34"
        completed = "下载视频\nclip.mp4\n今天 12:34"
        self.assertEqual(
            mindsync_cli.subtitle_record_fingerprint(processing),
            mindsync_cli.subtitle_record_fingerprint(completed),
        )

    def test_remove_subtitles_parser_exposes_complete_command_set(self):
        parser = mindsync_cli.build_parser()
        prepared = parser.parse_args(["prepare-remove-subtitles", "--video", "a.mp4"])
        submitted = parser.parse_args(
            [
                "remove-subtitles",
                "--video",
                "a.mp4",
                "--allow-upload",
                "--confirm",
                "--headless",
            ]
        )
        status = parser.parse_args(
            ["status-latest-remove-subtitles", "--result-fingerprint", "abc"]
        )
        downloaded = parser.parse_args(
            ["download-latest-remove-subtitles", "--out", "out.mp4"]
        )
        self.assertEqual(prepared.command, "prepare-remove-subtitles")
        self.assertTrue(submitted.allow_upload)
        self.assertTrue(submitted.confirm)
        self.assertEqual(status.result_fingerprint, "abc")
        self.assertEqual(downloaded.command, "download-latest-remove-subtitles")

    def test_subtitle_video_source_fallback_uses_authenticated_request(self):
        class Preview:
            def evaluate(self, _script):
                return "https://example.invalid/result.mp4"

        class Article:
            def locator(self, selector):
                self.assert_selector = selector
                return Namespace(first=Preview())

        class Response:
            ok = True

            def body(self):
                return b"\x00\x00\x00\x18ftypisom" + b"\x00" * 20

        requests = []
        page = Namespace(
            context=Namespace(
                request=Namespace(
                    get=lambda url: requests.append(url) or Response()
                )
            )
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "result.part"
            media_type = mindsync_cli.download_video_source(page, Article(), output)
            self.assertEqual(media_type, "video/mp4")
            self.assertEqual(requests, ["https://example.invalid/result.mp4"])
            self.assertTrue(output.is_file())

    def test_subtitle_video_source_fallback_rejects_blob_url(self):
        class Preview:
            def evaluate(self, _script):
                return "blob:https://agent.mindsync.com.cn/private"

        class Article:
            def locator(self, _selector):
                return Namespace(first=Preview())

        page = Namespace(context=Namespace(request=object()))
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "result.part"
            with self.assertRaises(mindsync_cli.CliError) as raised:
                mindsync_cli.download_video_source(page, Article(), output)
            self.assertEqual(raised.exception.code, "DOWNLOAD_SOURCE_UNSUPPORTED")
            self.assertFalse(output.exists())

    def test_login_username_placeholder_accepts_current_and_legacy_copy(self):
        pattern = mindsync_cli.LOGIN_USERNAME_PLACEHOLDER
        self.assertIsNotNone(pattern.fullmatch("请输入手机号"))
        self.assertIsNotNone(pattern.fullmatch("请输入用户名或手机号"))
        self.assertIsNone(pattern.fullmatch("请输入验证码"))

    def test_login_parser_supports_headless_from_env(self):
        args = mindsync_cli.build_parser().parse_args(
            ["login", "--from-env", "--headless"]
        )
        self.assertTrue(args.from_env)
        self.assertTrue(args.headless)

    def test_login_passes_headless_to_browser_session(self):
        page = Namespace(goto=lambda *_args, **_kwargs: None)
        args = Namespace(
            profile="/tmp/mindsync-test-profile",
            headless=True,
            timeout_ms=1000,
            wait_seconds=1,
            from_env=True,
        )
        with (
            patch.object(
                mindsync_cli,
                "browser_session",
                return_value=contextlib.nullcontext(object()),
            ) as browser_session,
            patch.object(mindsync_cli, "first_page", return_value=page),
            patch.object(mindsync_cli, "wait_for_auth_or_login", return_value=True),
            patch.object(mindsync_cli, "save_auth_state"),
        ):
            result = mindsync_cli.command_login(args)
        self.assertEqual(result["status"], "authenticated")
        self.assertTrue(browser_session.call_args.kwargs["headless"])

    def test_browser_channel_prefers_system_chrome_on_macos(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch.dict(mindsync_cli.os.environ, {}, clear=True),
                patch.object(mindsync_cli.sys, "platform", "darwin"),
                patch.object(mindsync_cli, "MACOS_CHROME_APP", Path(temp_dir)),
            ):
                self.assertEqual(mindsync_cli.preferred_browser_channel(), "chrome")

    def test_browser_channel_can_force_bundled_chromium(self):
        with patch.dict(
            mindsync_cli.os.environ,
            {mindsync_cli.BROWSER_CHANNEL_ENV: "bundled"},
            clear=True,
        ):
            self.assertIsNone(mindsync_cli.preferred_browser_channel())

    def test_profile_lock_serializes_second_browser_process(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            profile = Path(temp_dir) / "profile"
            with mindsync_cli.profile_lock(profile, timeout_seconds=0.01):
                with self.assertRaises(mindsync_cli.CliError) as raised:
                    with mindsync_cli.profile_lock(profile, timeout_seconds=0.01):
                        pass
            self.assertEqual(raised.exception.code, "PROFILE_BUSY")

    def test_person_asset_id_and_filename_are_restricted(self):
        asset_id = "asset-20260715130433-vswhm"
        self.assertEqual(mindsync_cli.validate_person_asset_id(asset_id), asset_id)
        with self.assertRaises(mindsync_cli.CliError) as raised:
            mindsync_cli.validate_person_asset_id("../../private")
        self.assertEqual(raised.exception.code, "INVALID_ASSET_ID")
        self.assertEqual(
            mindsync_cli.safe_download_filename(asset_id, "../人物包.zip"),
            f"{asset_id}--人物包.zip",
        )
        self.assertEqual(
            mindsync_cli.safe_download_filename(asset_id, ".hidden"),
            f"{asset_id}--asset.bin",
        )

    def test_person_asset_text_parser_deduplicates_ids_and_keeps_labels(self):
        records = mindsync_cli.extract_person_asset_records(
            """
            人物资产库
            口播5IP皮肤 asset-20260715130433-nnn7d
            asset-20260715130433-nnn7d
            asset-20260715130433-vswhm
            口播4IP皮肤
            """
        )
        self.assertEqual(
            [record["asset_id"] for record in records],
            ["asset-20260715130433-nnn7d", "asset-20260715130433-vswhm"],
        )
        self.assertEqual(records[0]["label"], "口播5IP皮肤")
        self.assertEqual(records[1]["label"], "口播4IP皮肤")

    def test_person_asset_download_uses_safe_root_and_cleans_partial_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "assets"
            output = root / "asset-20260715130433-vswhm--person.png"
            class AssetDownload:
                suggested_filename = "person.png"

                def save_as(self, path):
                    Path(path).write_bytes(b"\x89PNG\r\n\x1a\nasset")

            class AssetPage(DownloadPage):
                def expect_download(self, timeout):
                    return contextlib.nullcontext(Namespace(value=AssetDownload()))

            args = Namespace(
                asset_id="asset-20260715130433-vswhm",
                force=False,
                profile="/tmp/unused",
                headless=True,
                timeout_ms=1000,
            )
            with (
                patch.dict(mindsync_cli.os.environ, {mindsync_cli.ASSET_ROOT_ENV: str(root)}),
                patch.object(
                    mindsync_cli,
                    "browser_session",
                    return_value=contextlib.nullcontext(object()),
                ),
                patch.object(mindsync_cli, "first_page", return_value=AssetPage(None)),
                patch.object(mindsync_cli, "goto_person_asset_page"),
                patch.object(mindsync_cli, "apply_person_asset_search"),
                patch.object(mindsync_cli, "find_person_asset_download_control", return_value=FakeElement()),
            ):
                result = mindsync_cli.command_download_person_asset(args)
            self.assertEqual(result["status"], "downloaded")
            self.assertEqual(Path(result["path"]), output.resolve())
            self.assertEqual(output.read_bytes(), b"\x89PNG\r\n\x1a\nasset")
            self.assertFalse(list(root.glob("*.part")))

    def test_person_asset_commands_parse_runtime_options(self):
        parser = mindsync_cli.build_parser()
        listed = parser.parse_args(
            ["assets-list", "--query", "口播", "--limit", "25", "--headless"]
        )
        self.assertEqual(listed.command, "assets-list")
        self.assertEqual(listed.query, "口播")
        self.assertEqual(listed.limit, 25)
        downloaded = parser.parse_args(
            [
                "asset-download",
                "--asset-id",
                "asset-20260715130433-vswhm",
                "--profile",
                "/tmp/profile",
            ]
        )
        self.assertEqual(downloaded.command, "asset-download")
        self.assertEqual(downloaded.profile, "/tmp/profile")

        matched = parser.parse_args(
            [
                "match-xlsx-assets",
                "--xlsx",
                "/tmp/sample.xlsx",
                "--fetch-assets",
                "--fetch-limit",
                "4",
                "--headless",
            ]
        )
        self.assertEqual(matched.command, "match-xlsx-assets")
        self.assertTrue(matched.fetch_assets)
        self.assertEqual(matched.fetch_limit, 4)

        benchmark = parser.parse_args(["benchmark-recent", "--limit", "5", "--headless"])
        self.assertEqual(benchmark.command, "benchmark-recent")
        self.assertEqual(benchmark.limit, 5)
        self.assertTrue(benchmark.headless)

    def test_mcp_xlsx_input_is_restricted_but_cli_path_is_explicit(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "input"
            root.mkdir()
            allowed = root / "allowed.xlsx"
            allowed.write_bytes(b"placeholder")
            outside = Path(temp_dir) / "outside.xlsx"
            outside.write_bytes(b"placeholder")
            with patch.dict(
                mindsync_cli.os.environ,
                {mindsync_cli.XLSX_INPUT_ROOT_ENV: str(root)},
            ):
                self.assertEqual(
                    mindsync_cli.validate_xlsx_input_path(str(allowed), restricted=True),
                    allowed.resolve(),
                )
                self.assertEqual(
                    mindsync_cli.validate_xlsx_input_path(str(outside), restricted=False),
                    outside.resolve(),
                )
                with self.assertRaises(mindsync_cli.CliError) as raised:
                    mindsync_cli.validate_xlsx_input_path(str(outside), restricted=True)
            self.assertEqual(raised.exception.code, "XLSX_PATH_REJECTED")

    def test_person_asset_media_detection_accepts_zip_packages(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            archive = Path(temp_dir) / "person.zip"
            with zipfile.ZipFile(archive, "w") as package:
                package.writestr("person/readme.txt", "asset")
            self.assertEqual(
                mindsync_cli.detect_person_asset_media_type(archive),
                "application/zip",
            )

    def test_benchmark_summary_reports_throughput_and_slow_items(self):
        summary = mindsync_cli._benchmark_summary(
            [
                {
                    "status": "downloaded",
                    "bytes": 2 * 1024 * 1024,
                    "elapsed_ms": 2000,
                    "slow": False,
                },
                {
                    "status": "downloaded",
                    "bytes": 4 * 1024 * 1024,
                    "elapsed_ms": 12000,
                    "slow": True,
                },
                {"status": "failed", "error_code": "DOWNLOAD_FAILED"},
            ],
            image=False,
        )
        self.assertEqual(summary["kind"], "video")
        self.assertEqual(summary["downloaded"], 2)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["slow_count"], 1)
        self.assertEqual(summary["total_bytes"], 6 * 1024 * 1024)
        self.assertGreater(summary["throughput_mib_s"], 0)

    def test_benchmark_accepts_unique_card_fingerprint_without_remote_id(self):
        records = [
            {
                "task_id": None,
                "fingerprint": "unique-result",
                "text": "已完成",
                "article": object(),
            }
        ]
        with (
            patch.object(mindsync_cli, "goto_video_page"),
            patch.object(mindsync_cli, "wait_for_history_hydration"),
            patch.object(mindsync_cli, "article_records", return_value=records),
            patch.object(
                mindsync_cli,
                "_benchmark_download_one",
                return_value={"status": "failed"},
            ) as download_one,
        ):
            mindsync_cli._benchmark_history_page(
                Namespace(url=mindsync_cli.VIDEO_URL),
                image=False,
                limit=1,
                output_dir=Path("/tmp/out"),
                timeout_ms=1000,
            )
        record = download_one.call_args.args[1]
        self.assertEqual(record["benchmark_identity"], "card-unique-result")
        self.assertEqual(record["benchmark_identity_source"], "card_fingerprint")

    def test_benchmark_rejects_duplicate_card_fingerprints(self):
        records = [
            {"task_id": None, "fingerprint": "same", "text": "已完成", "article": object()},
            {"task_id": None, "fingerprint": "same", "text": "已完成", "article": object()},
        ]
        with (
            patch.object(mindsync_cli, "goto_video_page"),
            patch.object(mindsync_cli, "wait_for_history_hydration"),
            patch.object(mindsync_cli, "article_records", return_value=records),
            patch.object(
                mindsync_cli,
                "_benchmark_download_one",
                return_value={"status": "failed"},
            ) as download_one,
        ):
            mindsync_cli._benchmark_history_page(
                Namespace(url=mindsync_cli.VIDEO_URL),
                image=False,
                limit=2,
                output_dir=Path("/tmp/out"),
                timeout_ms=1000,
            )
        self.assertNotIn("benchmark_identity", download_one.call_args_list[0].args[1])
        self.assertNotIn("benchmark_identity", download_one.call_args_list[1].args[1])

    def test_benchmark_command_reuses_one_browser_session_for_both_types(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            args = Namespace(
                profile="/tmp/profile",
                timeout_ms=1000,
                headless=True,
                limit=5,
                out_root=temp_dir,
            )
            page = object()
            fake_summary = {
                "kind": "video",
                "requested": 0,
                "downloaded": 0,
                "failed": 0,
                "items": [],
            }
            with (
                patch.object(
                    mindsync_cli,
                    "browser_session",
                    return_value=contextlib.nullcontext(object()),
                ) as browser,
                patch.object(mindsync_cli, "first_page", return_value=page),
                patch.object(
                    mindsync_cli,
                    "_benchmark_history_page",
                    side_effect=[fake_summary, {**fake_summary, "kind": "image"}],
                ) as benchmark_page,
            ):
                result = mindsync_cli.command_benchmark_recent(args)
            self.assertTrue(Path(result["manifest_path"]).is_file())
        self.assertEqual(browser.call_count, 1)
        self.assertEqual(benchmark_page.call_count, 2)
        self.assertEqual(benchmark_page.call_args_list[0].args[0], page)
        self.assertEqual(benchmark_page.call_args_list[1].args[0], page)

    def test_blank_hydrating_page_is_not_authenticated(self):
        self.assertFalse(mindsync_cli.is_authenticated(MarkerPage()))

    def test_visible_account_marker_is_required_for_authentication(self):
        self.assertTrue(mindsync_cli.is_authenticated(MarkerPage(account_count=1)))

    def test_hidden_account_marker_is_not_authenticated(self):
        self.assertFalse(
            mindsync_cli.is_authenticated(
                MarkerPage(account_count=1, account_visible=False)
            )
        )

    def test_login_surface_overrides_account_marker(self):
        self.assertFalse(
            mindsync_cli.is_authenticated(
                MarkerPage(account_count=1, dialog_count=1)
            )
        )

    def test_password_login_surface_overrides_account_marker(self):
        self.assertFalse(
            mindsync_cli.is_authenticated(
                MarkerPage(account_count=1, password_login_button_count=1)
            )
        )

    def test_hidden_login_elements_do_not_override_visible_account(self):
        page = VisibilityMarkerPage(
            account=(True,), dialog=(False,), login=(False,), password_login=(False,)
        )
        self.assertTrue(mindsync_cli.is_authenticated(page))

    def test_one_visible_account_marker_authenticates_among_duplicates(self):
        page = VisibilityMarkerPage(account=(False, True, False))
        self.assertTrue(mindsync_cli.is_authenticated(page))

    def test_url_matcher_requires_exact_origin_and_path(self):
        expected = mindsync_cli.VIDEO_URL
        self.assertTrue(mindsync_cli.same_origin_path(expected + "?from=test#ready", expected))
        self.assertTrue(mindsync_cli.same_origin_path(expected + "/", expected))
        self.assertFalse(mindsync_cli.same_origin_path(expected + "-legacy", expected))
        self.assertFalse(mindsync_cli.same_origin_path(expected + "/history", expected))
        self.assertFalse(
            mindsync_cli.same_origin_path(
                "https://agent.mindsync.com.cn.evil.example/ai-creation/video-generation-2",
                expected,
            )
        )

    def test_saved_auth_state_is_private(self):
        class FakeContext:
            pages = []

            def storage_state(self):
                return {"cookies": [], "origins": []}

        with tempfile.TemporaryDirectory() as temp_dir:
            state = mindsync_cli.save_auth_state(FakeContext(), Path(temp_dir))
            self.assertEqual(state.name, mindsync_cli.AUTH_STATE_FILENAME)
            self.assertEqual(state.stat().st_mode & 0o777, 0o600)

    def test_prompt_hash_is_stable_and_redacted(self):
        prompt = "private prompt text"
        digest = mindsync_cli.prompt_hash(prompt)
        self.assertEqual(digest, mindsync_cli.prompt_hash(prompt))
        self.assertEqual(len(digest), 16)
        self.assertNotIn(prompt, digest)

    def test_record_fingerprint_ignores_status_only_changes(self):
        processing = "视频生成-测试任务\n处理中\nSeedance 2.0 Mini\n4s\n今天 13:18"
        completed = "视频生成-测试任务\n已完成\nSeedance 2.0 Mini\n4s\n今天 13:18"
        self.assertEqual(
            mindsync_cli.record_fingerprint(processing),
            mindsync_cli.record_fingerprint(completed),
        )

    def test_record_fingerprint_ignores_generation_progress_counter(self):
        processing = "视频生成-测试任务\n生成中 0/1\nSeedance 2.0 Fast\n今天 17:44"
        completed = "视频生成-测试任务\n已完成\nSeedance 2.0 Fast\n今天 17:44"
        self.assertEqual(
            mindsync_cli.record_fingerprint(processing),
            mindsync_cli.record_fingerprint(completed),
        )

    def test_article_records_skip_skeleton_cards(self):
        class Article:
            def __init__(self, text, skeleton):
                self.text = text
                self.skeleton = skeleton

            def inner_text(self):
                return self.text

            def locator(self, selector):
                if selector == ".animate-pulse":
                    return CountLocator(1 if self.skeleton else 0)
                return CountLocator(0)

            def evaluate(self, _script):
                return []

        class Page:
            def locator(self, selector):
                if selector == "article":
                    return FakeLocator(
                        [Article("", True), Article("视频生成-测试\n已完成", False)]
                    )
                return FakeLocator()

        records = mindsync_cli.article_records(Page())
        self.assertEqual(len(records), 1)
        self.assertIn("视频生成-测试", records[0]["text"])

    def test_history_snapshot_returns_bounded_serializable_records(self):
        completed_article = ResultArticle(FakeElement())
        records = [
            {
                "task_id": "223500",
                "fingerprint": "fp-223500",
                "text": "视频任务\n已完成",
                "article": completed_article,
            },
            {
                "task_id": "223499",
                "fingerprint": "fp-223499",
                "text": "视频任务\n处理中",
                "article": completed_article,
            },
        ]
        with patch.object(mindsync_cli, "article_records", return_value=records):
            result = mindsync_cli._history_snapshot_for_page(object(), limit=1)

        self.assertEqual(result["observed_count"], 1)
        self.assertEqual(
            result["records"],
            [
                {
                    "task_id": "223500",
                    "result_fingerprint": "fp-223500",
                    "status": "completed",
                    "text": "视频任务\n已完成",
                }
            ],
        )

    def test_existing_output_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "video.mp4"
            output.write_bytes(b"existing")
            with self.assertRaises(mindsync_cli.CliError) as raised:
                mindsync_cli.safe_output_path(output, force=False)
            self.assertEqual(raised.exception.code, "OUTPUT_EXISTS")

    def test_string_false_never_forces_overwrite(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "video.mp4"
            output.write_bytes(b"existing")
            with self.assertRaises(mindsync_cli.CliError) as raised:
                mindsync_cli.safe_output_path(output, force="false")
            self.assertEqual(raised.exception.code, "OUTPUT_EXISTS")

    def test_generate_requires_confirmation_before_browser_launch(self):
        args = mindsync_cli.build_parser().parse_args(
            ["generate", "--prompt", "test prompt"]
        )
        with self.assertRaises(mindsync_cli.CliError) as raised:
            mindsync_cli.command_generate(args)
        self.assertEqual(raised.exception.code, "CONFIRMATION_REQUIRED")

    def test_prepare_command_parses_supported_options(self):
        args = mindsync_cli.build_parser().parse_args(
            [
                "prepare",
                "--prompt",
                "test prompt",
                "--ratio",
                "9:16",
                "--resolution",
                "720p",
                "--mute",
            ]
        )
        self.assertEqual(args.command, "prepare")
        self.assertEqual(args.ratio, "9:16")
        self.assertEqual(args.resolution, "720p")
        self.assertEqual(args.model, mindsync_cli.DEFAULT_MODEL)
        self.assertEqual(args.reference_mode, mindsync_cli.DEFAULT_REFERENCE_MODE)
        self.assertTrue(args.mute)

    def test_prepare_uses_requested_generation_defaults(self):
        args = mindsync_cli.build_parser().parse_args(
            ["prepare", "--prompt", "test prompt"]
        )
        self.assertEqual(args.model, "Seedance 2.0 Fast")
        self.assertEqual(args.reference_mode, "全能参考")
        self.assertEqual(args.resolution, "720p")
        self.assertEqual(args.duration_seconds, mindsync_cli.DEFAULT_VIDEO_DURATION)
        self.assertEqual(args.count, mindsync_cli.DEFAULT_VIDEO_COUNT)

    def test_generation_counts_and_status_commands_parse(self):
        video = mindsync_cli.build_parser().parse_args(
            ["prepare", "--prompt", "x", "--duration-seconds", "15", "--count", "5"]
        )
        image = mindsync_cli.build_parser().parse_args(
            ["prepare-image", "--prompt", "x", "--count", "10"]
        )
        status = mindsync_cli.build_parser().parse_args(
            ["status-latest-image", "--profile", "~/mindsync-test", "--task-id", "211044"]
        )
        self.assertEqual((video.duration_seconds, video.count), (15, 5))
        self.assertEqual(image.count, 10)
        self.assertEqual(status.task_id, "211044")
        self.assertEqual(status.profile, "~/mindsync-test")

    def test_video_duration_options_follow_the_selected_model(self):
        self.assertEqual(
            mindsync_cli.video_durations_for_model(
                "Sora-2 仅支持首尾帧"
            ),
            (4, 8, 12),
        )
        self.assertEqual(
            mindsync_cli.video_durations_for_model(
                "Veo-3.1 仅支持首尾帧"
            ),
            (4, 6, 8),
        )
        self.assertEqual(
            mindsync_cli.video_durations_for_model(
                "Seedance 2.5 支持全能参考 / 首尾帧 new"
            )[-1],
            30,
        )
        self.assertEqual(
            mindsync_cli.video_durations_for_model(
                "Wan2.6-I2V 仅支持首尾帧"
            )[0],
            2,
        )

    def test_model_display_name_removes_capability_badges(self):
        self.assertEqual(
            mindsync_cli.model_display_name(
                "Seedance 2.0 Mini 支持全能参考 / 首尾帧"
            ),
            "Seedance 2.0 Mini",
        )
        self.assertEqual(
            mindsync_cli.model_display_name("Sora-2 仅支持首尾帧"),
            "Sora-2",
        )
        self.assertEqual(
            mindsync_cli.model_display_name("Doubao-Seedream-5.0-Pro"),
            "Doubao-Seedream-5.0-Pro",
        )

    def test_upload_input_uses_first_duplicate(self):
        first = FakeElement()
        second = FakeElement()

        class UploadPage:
            def locator(self, _selector):
                return FakeLocator([first, second])

        self.assertIs(mindsync_cli.upload_input(UploadPage()), first)

    def test_redesigned_controls_can_hydrate_after_editor_is_ready(self):
        target = FakeElement()

        class DelayedLocator:
            calls = 0

            def count(self):
                self.calls += 1
                return 0 if self.calls == 1 else 1

            def nth(self, _index):
                return target

        page = Namespace(wait_for_timeout=lambda _milliseconds: None)
        locator = DelayedLocator()
        selected = mindsync_cli.wait_for_unique_visible(
            page, locator, "missing", timeout_seconds=1
        )
        self.assertIs(selected, target)

    def test_video_page_waits_for_all_redesigned_controls(self):
        labels = {
            "模型选择",
            "参考模式选择",
            "设置视频时长",
            "打开更多参数设置",
            "插入素材引用",
        }

        class Page:
            url = mindsync_cli.VIDEO_URL
            waits = 0

            def locator(self, selector):
                prefix = 'button[aria-label="'
                name = selector[len(prefix) : -2] if selector.startswith(prefix) else None
                if name in labels:
                    return FakeLocator([FakeElement()] if self.waits else [])
                return FakeLocator()

            def wait_for_timeout(self, _milliseconds):
                self.waits += 1

        page = Page()
        with (
            patch.object(mindsync_cli, "has_login_surface", return_value=False),
            patch.object(mindsync_cli, "is_authenticated", return_value=True),
            patch.object(mindsync_cli.time, "monotonic", side_effect=[0.0, 0.1, 0.2]),
        ):
            mindsync_cli.wait_for_video_controls(page, timeout_seconds=1)
        self.assertEqual(page.waits, 1)

    def test_expected_asset_labels_preserve_reference_type_order(self):
        labels = mindsync_cli.expected_asset_labels(
            [Path("base.png"), Path("face.webp"), Path("motion.mp4"), Path("voice.MP3")]
        )
        self.assertEqual(labels, ["图片1", "图片2", "视频1", "音频1"])

    def test_wait_for_uploaded_assets_fails_closed_when_video_is_missing(self):
        assets = [Path("base.png"), Path("motion.mp4"), Path("voice.mp3")]
        with (
            patch.object(mindsync_cli, "ASSET_READY_TIMEOUT_SECONDS", 0),
            patch.object(
                mindsync_cli,
                "visible_asset_labels",
                return_value={"图片1", "音频1"},
            ),
        ):
            with self.assertRaises(mindsync_cli.CliError) as raised:
                mindsync_cli.wait_for_uploaded_assets(object(), assets)
        self.assertEqual(raised.exception.code, "ASSET_UPLOAD_INCOMPLETE")
        self.assertEqual(raised.exception.details["expected"], ["图片1", "视频1", "音频1"])
        self.assertEqual(raised.exception.details["submitted"], False)

    def test_video_assets_dispatch_together_and_wait_once(self):
        class Upload:
            def __init__(self):
                self.files = []

            def set_input_files(self, value):
                self.files.append(value)

        assets = [Path("base.png"), Path("motion.mp4"), Path("voice.mp3")]
        upload = Upload()
        waits = []

        def wait(_page, current_assets):
            waits.append(list(current_assets))
            return mindsync_cli.expected_asset_labels(current_assets)

        with (
            patch.object(mindsync_cli, "upload_input", return_value=upload) as input_locator,
            patch.object(mindsync_cli, "wait_for_uploaded_assets", side_effect=wait),
            patch.object(
                mindsync_cli,
                "compatible_upload_path",
                side_effect=lambda asset: contextlib.nullcontext(asset),
            ),
        ):
            labels = mindsync_cli.upload_assets_concurrently(object(), assets)

        self.assertEqual(upload.files, [[str(asset) for asset in assets]])
        self.assertEqual(waits, [assets])
        self.assertEqual(labels, ["图片1", "视频1", "音频1"])
        self.assertEqual(input_locator.call_count, 1)

    def test_custom_duration_slider_is_used_without_waiting_for_legacy_slider(self):
        class Page:
            waits = 0

            def locator(self, selector):
                self.selector = selector
                return FakeLocator([FakeElement()] if selector == ".video-generation2-duration-slider" else [])

            def wait_for_timeout(self, _milliseconds):
                self.waits += 1

        page = Page()
        opener = FakeElement()
        with (
            patch.object(mindsync_cli, "aria_button", return_value=FakeLocator([opener])),
            patch.object(mindsync_cli, "unique_slider", return_value=None),
            patch.object(mindsync_cli, "custom_duration_slider_ready", return_value=True),
            patch.object(mindsync_cli, "set_custom_duration_slider", return_value=True) as custom,
        ):
            mindsync_cli.set_numeric_slider(
                page,
                button_labels=("设置视频时长",),
                slider_patterns=("视频时长", "时长"),
                value=8,
            )

        self.assertTrue(opener.clicked)
        custom.assert_called_once_with(page, 8)
        self.assertEqual(page.waits, 0)

    def test_custom_duration_slider_waits_for_the_actual_rail(self):
        rail = FakeElement()

        class Container(FakeElement):
            def locator(self, selector):
                return FakeLocator([rail] if selector == ".t-slider__rail" else [])

        class Page:
            def locator(self, selector):
                return FakeLocator(
                    [Container()] if selector == ".video-generation2-duration-slider" else []
                )

        self.assertTrue(mindsync_cli.custom_duration_slider_ready(Page()))

    def test_quicktime_file_with_mp4_suffix_uploads_through_mov_alias(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "motion.mp4"
            source.write_bytes(b"\x00\x00\x00\x14ftypqt  " + b"payload")

            with mindsync_cli.compatible_upload_path(source) as upload_path:
                self.assertEqual(upload_path.suffix, ".mov")
                self.assertEqual(upload_path.read_bytes(), source.read_bytes())
                self.assertEqual(upload_path.stat().st_ino, source.stat().st_ino)
                alias = upload_path

            self.assertFalse(alias.exists())
            self.assertTrue(source.exists())

    def test_standard_mp4_upload_path_is_unchanged(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "motion.mp4"
            source.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"payload")

            with mindsync_cli.compatible_upload_path(source) as upload_path:
                self.assertEqual(upload_path, source)

    def test_asset_menu_can_be_temporarily_absent_while_uploading(self):
        class Page:
            def locator(self, selector):
                self.request = selector
                return FakeLocator()

        page = Page()
        self.assertEqual(
            mindsync_cli.visible_asset_labels(page, ["图片1", "视频1", "音频1"]),
            set(),
        )
        self.assertEqual(page.request, 'button[aria-label="插入素材引用"]')

    def test_submit_prompt_verification_fails_closed_on_extra_at_token(self):
        class Editor:
            def count(self):
                return 1

            def input_value(self):
                return "@审核提示词"

            def locator(self, _selector):
                return FakeLocator()

        class Page:
            def locator(self, selector):
                self.selector = selector
                return Editor()

        with self.assertRaises(mindsync_cli.CliError) as raised:
            mindsync_cli.verified_prompt_text(Page(), "审核提示词")
        self.assertEqual(raised.exception.code, "PROMPT_CHANGED_BEFORE_SUBMIT")
        self.assertEqual(raised.exception.details["submitted"], False)

    def test_submit_prompt_verification_allows_only_line_trailing_space_loss(self):
        class Editor:
            def count(self):
                return 1

            def input_value(self):
                return "你就这样\n一拿 一扫 一放\n结束"

            def locator(self, _selector):
                return FakeLocator()

        class Page:
            def locator(self, _selector):
                return Editor()

        mindsync_cli.verified_prompt_text(
            Page(), "你就这样  \n一拿 一扫 一放 \n结束"
        )
        with self.assertRaises(mindsync_cli.CliError) as raised:
            mindsync_cli.verified_prompt_text(
                Page(), "你就这样  \n一拿一扫一放 \n结束"
            )
        self.assertEqual(raised.exception.code, "PROMPT_CHANGED_BEFORE_SUBMIT")

    def test_prompt_reference_labels_preserve_repeated_order(self):
        self.assertEqual(
            mindsync_cli.prompt_reference_labels("@图片1 与 @视频1，再看 @图片1"),
            ["图片1", "视频1", "图片1"],
        )

    def test_bound_reference_verification_fails_closed_on_plain_tokens(self):
        class Editor:
            def count(self):
                return 1

            def input_value(self):
                return "看@图片1"

            def locator(self, _selector):
                return FakeLocator()

        class Page:
            def locator(self, _selector):
                return Editor()

        with self.assertRaises(mindsync_cli.CliError) as raised:
            mindsync_cli.verified_prompt_text(Page(), "看@图片1")
        self.assertEqual(raised.exception.code, "REFERENCE_BINDING_MISSING")

    def test_open_asset_menu_verifies_bound_prompt_before_screenshot(self):
        class Keyboard:
            pressed = []

            def press(self, key):
                self.pressed.append(key)

        page = Namespace(keyboard=Keyboard(), wait_for_timeout=lambda _ms: None)
        button = FakeElement()
        with (
            patch.object(
                page,
                "locator",
                return_value=FakeLocator([button]),
                create=True,
            ),
            patch.object(page, "evaluate", return_value=None, create=True),
            patch.object(page, "get_by_text", return_value=FakeLocator([FakeElement()]), create=True),
            patch.object(mindsync_cli, "verified_prompt_text") as verified,
        ):
            mindsync_cli.open_verified_asset_menu(
                page, ["图片1"], prompt="审核提示词"
            )
        verified.assert_called_once_with(page, "审核提示词")

    def test_string_confirmation_never_launches_browser(self):
        args = Namespace(
            confirm="false", prompt="x", asset=[], allow_upload=False,
            profile="/tmp/unused", headless=True, timeout_ms=1000,
        )
        with patch.object(mindsync_cli, "browser_session") as browser:
            with self.assertRaises(mindsync_cli.CliError) as raised:
                mindsync_cli.command_generate(args)
        self.assertEqual(raised.exception.code, "CONFIRMATION_REQUIRED")
        browser.assert_not_called()

    def test_string_image_confirmation_never_launches_browser(self):
        args = Namespace(
            confirm="false", prompt="x", asset=[], allow_upload=False,
            profile="/tmp/unused", headless=True, timeout_ms=1000,
        )
        with patch.object(mindsync_cli, "browser_session") as browser:
            with self.assertRaises(mindsync_cli.CliError) as raised:
                mindsync_cli.command_generate_image(args)
        self.assertEqual(raised.exception.code, "CONFIRMATION_REQUIRED")
        browser.assert_not_called()

    def test_string_upload_consent_is_rejected(self):
        args = Namespace(asset=["private.png"], allow_upload="false", confirm=False)
        with self.assertRaises(mindsync_cli.CliError) as raised:
            mindsync_cli.validate_upload_consent(args)
        self.assertEqual(raised.exception.code, "UPLOAD_CONFIRMATION_REQUIRED")

    def test_prepare_assets_require_explicit_upload_consent(self):
        args = mindsync_cli.build_parser().parse_args(
            ["prepare", "--prompt", "test prompt", "--asset", "private.png"]
        )
        with self.assertRaises(mindsync_cli.CliError) as raised:
            mindsync_cli.command_prepare(args)
        self.assertEqual(raised.exception.code, "UPLOAD_CONFIRMATION_REQUIRED")

    def test_prepare_can_save_generation_panel_review_screenshot(self):
        page = object()
        with tempfile.TemporaryDirectory() as temp_dir:
            preview = Path(temp_dir) / "review.png"
            args = Namespace(
                asset=[],
                allow_upload=False,
                confirm=False,
                profile="/tmp/unused",
                headless=True,
                timeout_ms=1000,
                preview_out=str(preview),
            )
            with (
                patch.object(
                    mindsync_cli,
                    "browser_session",
                    return_value=contextlib.nullcontext(object()),
                ),
                patch.object(mindsync_cli, "first_page", return_value=page),
                patch.object(
                    mindsync_cli,
                    "prepare_generation",
                    return_value={"settings": {"ratio": "9:16"}},
                ),
                patch.object(
                    mindsync_cli,
                    "capture_generation_panel",
                    side_effect=lambda _page, path: path.write_bytes(b"preview"),
                ) as capture,
            ):
                result = mindsync_cli.command_prepare(args)
            self.assertEqual(result["preview_path"], str(preview.resolve()))
            capture.assert_called_once_with(page, preview.resolve())
            self.assertEqual(preview.read_bytes(), b"preview")

    def test_generation_panel_capture_uses_fast_cdp_clip(self):
        class EmptyLocator:
            def count(self):
                return 0

        class Locator:
            def __init__(self, box):
                self.box = box

            def count(self):
                return 1

            def bounding_box(self):
                return self.box

            def is_visible(self):
                return True

            def nth(self, _index):
                return self

            def hover(self, force=False):
                page.hovered = force

            def locator(self, _selector):
                return EmptyLocator()

        class Session:
            def __init__(self):
                self.calls = []
                self.detached = False

            def send(self, method, payload):
                self.calls.append((method, payload))
                return {"data": base64.b64encode(b"png-bytes").decode("ascii")}

            def detach(self):
                self.detached = True

        class Context:
            def __init__(self, session):
                self.session = session

            def new_cdp_session(self, _page):
                return self.session

        class Page:
            viewport_size = {"width": 1000, "height": 800}

            def __init__(self):
                self.session = Session()
                self.context = Context(self.session)
                self.hovered = False
                self.locators = [
                    Locator({"x": 100, "y": 200, "width": 600, "height": 240}),
                    Locator({"x": 720, "y": 390, "width": 40, "height": 40}),
                ]

            def locator(self, _selector):
                return self.locators.pop(0) if self.locators else EmptyLocator()

        page = Page()
        with tempfile.TemporaryDirectory() as temp_dir:
            preview = Path(temp_dir) / "panel.png"
            mindsync_cli.capture_generation_panel(page, preview)
            self.assertEqual(preview.read_bytes(), b"png-bytes")
        method, payload = page.session.calls[0]
        self.assertEqual(method, "Page.captureScreenshot")
        self.assertEqual(payload["clip"]["scale"], 2)
        self.assertEqual(payload["clip"]["x"], 0.0)
        self.assertEqual(payload["clip"]["y"], 176)
        self.assertFalse(page.hovered)
        self.assertTrue(page.session.detached)

    def test_generation_panel_capture_expands_and_verifies_reference_cards(self):
        class Item:
            def __init__(self, box=None, title=None, label=None):
                self.box = box
                self.title = title
                self.label = label
                self.hovered = False

            def bounding_box(self):
                return self.box

            def is_visible(self):
                return True

            def get_attribute(self, name):
                if name == "title":
                    return self.title
                if name == "data-label":
                    return self.label
                return None

            def hover(self, force=False):
                self.hovered = force

        class Collection:
            def __init__(self, items):
                self.items = items

            def count(self):
                return len(self.items)

            def nth(self, index):
                return self.items[index]

        class Editor(Item):
            def __init__(self, box, labels):
                super().__init__(box=box)
                self.labels = labels

            def count(self):
                return 1

            def locator(self, _selector):
                return Collection([Item(label=label) for label in self.labels])

        class Singleton(Item):
            def count(self):
                return 1

        class Session:
            def __init__(self):
                self.calls = []
                self.detached = False

            def send(self, method, payload):
                self.calls.append((method, payload))
                return {"data": base64.b64encode(b"expanded-png").decode("ascii")}

            def detach(self):
                self.detached = True

        class Context:
            def __init__(self, session):
                self.session = session

            def new_cdp_session(self, _page):
                return self.session

        class Page:
            viewport_size = {"width": 1280, "height": 720}

            def __init__(self):
                self.editor = Editor(
                    {"x": 315, "y": 119, "width": 920, "height": 194},
                    ["图片1", "视频1", "音频1"],
                )
                self.send = Singleton(
                    {"x": 1190, "y": 339, "width": 40, "height": 40}
                )
                self.stack = Item({"x": 245, "y": 119, "width": 236, "height": 76})
                self.cards = [
                    Item(
                        {"x": 249, "y": 126, "width": 54, "height": 69},
                        title="图片1，可拖拽排序",
                    ),
                    Item(
                        {"x": 305, "y": 127, "width": 51, "height": 66},
                        title="视频1，可拖拽排序",
                    ),
                    Item(
                        {"x": 361, "y": 129, "width": 48, "height": 64},
                        title="音频1，可拖拽排序",
                    ),
                ]
                self.session = Session()
                self.context = Context(self.session)
                self.waited = []

            def locator(self, selector):
                if selector == mindsync_cli.PROMPT_SELECTOR:
                    return self.editor
                if selector == mindsync_cli.SEND_SELECTOR:
                    return self.send
                if selector == '[aria-label="展开已上传内容"]':
                    return Collection([self.stack])
                if selector == '[aria-label="收起"]':
                    return Collection([Item()])
                if selector == '[title$="，可拖拽排序"]':
                    return Collection(self.cards)
                return Collection([])

            def wait_for_timeout(self, milliseconds):
                self.waited.append(milliseconds)

        page = Page()
        with tempfile.TemporaryDirectory() as temp_dir:
            preview = Path(temp_dir) / "expanded-panel.png"
            mindsync_cli.capture_generation_panel(page, preview)
            self.assertEqual(preview.read_bytes(), b"expanded-png")
        self.assertTrue(page.stack.hovered)
        self.assertEqual(page.waited, [600])
        _, payload = page.session.calls[0]
        self.assertLessEqual(payload["clip"]["x"], 129)
        self.assertLessEqual(payload["clip"]["y"], 70)
        self.assertTrue(page.session.detached)

    def test_image_page_uses_distinct_url_and_submit_selector(self):
        self.assertIn("image-generation-2", mindsync_cli.IMAGE_URL)
        self.assertIn("image2.generate", mindsync_cli.IMAGE_SEND_SELECTOR)
        self.assertNotEqual(mindsync_cli.IMAGE_SEND_SELECTOR, mindsync_cli.SEND_SELECTOR)

    def test_prepare_image_uses_page_defaults(self):
        args = mindsync_cli.build_parser().parse_args(
            ["prepare-image", "--prompt", "cat"]
        )
        self.assertEqual(args.model, "Doubao-Seedream-5.0-Pro")
        self.assertEqual(args.ratio, "9:16")
        self.assertEqual(args.resolution, "2K")

    def test_generate_image_requires_confirmation_before_browser_launch(self):
        args = mindsync_cli.build_parser().parse_args(
            ["generate-image", "--prompt", "cat"]
        )
        with self.assertRaises(mindsync_cli.CliError) as raised:
            mindsync_cli.command_generate_image(args)
        self.assertEqual(raised.exception.code, "CONFIRMATION_REQUIRED")

    def test_prepare_image_assets_require_explicit_upload_consent(self):
        args = mindsync_cli.build_parser().parse_args(
            ["prepare-image", "--prompt", "cat", "--asset", "private.png"]
        )
        with self.assertRaises(mindsync_cli.CliError) as raised:
            mindsync_cli.command_prepare_image(args)
        self.assertEqual(raised.exception.code, "UPLOAD_CONFIRMATION_REQUIRED")

    def test_numeric_text_requires_the_requested_suffix(self):
        self.assertEqual(
            mindsync_cli.parse_numeric_text("9:16 2K 1张", ("张",)),
            1,
        )
        self.assertIsNone(mindsync_cli.parse_numeric_text("9:16 2K", ("张",)))

    def test_slider_setting_and_exact_settings_extraction(self):
        duration = FakeSlider(4, 4, 15)
        count = FakeSlider(5, 1, 5)
        mindsync_cli.set_slider_value(duration, 12)
        self.assertEqual(duration.value, 12)
        duration.attributes["aria-valuenow"] = "4"
        duration.attributes["value"] = "4"
        self.assertEqual(mindsync_cli.slider_value(duration), 12)

        settings = mindsync_cli.current_settings(SettingsPage([duration], [count]))
        self.assertEqual(settings["duration_seconds"], 12)
        self.assertEqual(settings["count"], 5)

    def test_slider_setting_handles_discrete_model_durations(self):
        duration = FakeSlider(4, 4, 12)
        duration.evaluate = lambda _script: "DIV"
        duration.focus = lambda: None

        def press_discrete(key):
            options = (4, 8, 12)
            index = options.index(duration.value)
            if key == "ArrowRight":
                duration.value = options[min(index + 1, len(options) - 1)]
            else:
                duration.value = options[max(index - 1, 0)]
            duration.attributes["aria-valuenow"] = str(duration.value)
            duration.attributes["value"] = str(duration.value)

        duration.press = press_discrete
        mindsync_cli.set_slider_value(duration, 8)
        self.assertEqual(duration.value, 8)

        with self.assertRaises(mindsync_cli.CliError) as raised:
            mindsync_cli.set_slider_value(duration, 6)
        self.assertEqual(raised.exception.code, "OPTION_UNAVAILABLE")

    def test_identical_visible_sliders_are_still_ambiguous(self):
        page = SettingsPage(
            [FakeSlider(4, 4, 15), FakeSlider(4, 4, 15)],
            [FakeSlider(1, 1, 5)],
        )
        with self.assertRaises(mindsync_cli.CliError) as raised:
            mindsync_cli.unique_slider(page, ("视频时长", "时长"))
        self.assertEqual(raised.exception.code, "PAGE_DRIFT")

    def test_detect_image_media_type(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            image = Path(temp_dir) / "image.bin"
            image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"payload")
            self.assertEqual(mindsync_cli.detect_image_media_type(image), "image/png")
            image.write_bytes(b"not-an-image")
            self.assertIsNone(mindsync_cli.detect_image_media_type(image))

    def test_task_id_parser_handles_card_and_modal_text(self):
        self.assertEqual(mindsync_cli.task_id_from_text("任务ID #211044 · 创作于今天"), "211044")
        self.assertEqual(mindsync_cli.task_id_from_text("Task ID: abc_123"), "abc_123")
        self.assertEqual(mindsync_cli.task_id_from_text("生成失败，未提供任务信息"), None)

    def test_video_magic_bytes_and_zip_are_detected(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "result.bin"
            path.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"payload")
            self.assertEqual(mindsync_cli.detect_video_media_type(path), "video/mp4")
            path.write_bytes(b"PK\x03\x04payload")
            self.assertEqual(mindsync_cli.detect_video_media_type(path), "application/zip")
            path.write_bytes(b"random response body")
            self.assertIsNone(mindsync_cli.detect_video_media_type(path))

    def test_poll_failure_after_click_is_not_retry_safe(self):
        send = FakeElement()

        class SubmitPage:
            def locator(self, selector):
                self.assert_selector = selector
                return send

        page = SubmitPage()
        args = Namespace(
            confirm=True,
            prompt="测试提示词",
            profile="/tmp/unused",
            headless=True,
            timeout_ms=1000,
            wait_seconds=1,
            asset=[],
            allow_upload=False,
        )
        prepared = {"settings": {"duration_seconds": 4, "count": 1}}
        with (
            patch.object(mindsync_cli, "validated_assets", return_value=[]),
            patch.object(
                mindsync_cli,
                "browser_session",
                return_value=contextlib.nullcontext(object()),
            ),
            patch.object(mindsync_cli, "first_page", return_value=page),
            patch.object(mindsync_cli, "prepare_generation", return_value=prepared),
            patch.object(mindsync_cli, "verified_prompt_text"),
            patch.object(mindsync_cli, "snapshot_records", return_value={}),
            patch.object(
                mindsync_cli,
                "wait_for_latest_result",
                side_effect=RuntimeError("poll failed"),
            ),
        ):
            with self.assertRaises(mindsync_cli.CliError) as raised:
                mindsync_cli.command_generate(args)
        self.assertTrue(send.clicked)
        self.assertEqual(raised.exception.code, "SUBMITTED_STATUS_UNKNOWN")
        self.assertEqual(raised.exception.details["submitted"], True)
        self.assertEqual(raised.exception.details["retry_safe"], False)
        self.assertTrue(raised.exception.details["run_id"].startswith("msync-"))

    def test_changed_existing_task_is_not_mistaken_for_new_submission(self):
        class WaitPage:
            url = mindsync_cli.VIDEO_URL

            def wait_for_timeout(self, _milliseconds):
                return None

        record = {
            "task_id": "existing-task",
            "fingerprint": "changed-text",
            "text": "已完成 新内容",
            "article": object(),
        }
        baseline = {"task_ids": {"existing-task"}, "count": 1, "records": []}
        with (
            patch.object(mindsync_cli, "has_login_surface", return_value=False),
            patch.object(mindsync_cli, "is_authenticated", return_value=True),
            patch.object(mindsync_cli, "article_records", return_value=[record]),
            patch.object(mindsync_cli.time, "monotonic", side_effect=[0.0, 0.1, 2.0]),
        ):
            result = mindsync_cli.wait_for_new_result(WaitPage(), 1, baseline)
        self.assertEqual(result["status"], "processing")
        self.assertIsNone(result["task_id"])
        self.assertIsNone(result["result_fingerprint"])

    def test_new_task_without_id_is_tracked_by_stable_fingerprint(self):
        class WaitPage:
            url = mindsync_cli.VIDEO_URL

            def wait_for_timeout(self, _milliseconds):
                return None

        record = {
            "task_id": None,
            "fingerprint": "new-result",
            "text": "视频生成-新任务 已完成",
            "article": object(),
        }
        baseline = {
            "task_ids": set(),
            "fingerprints": {"old-result"},
            "count": 1,
            "records": [],
        }
        with (
            patch.object(mindsync_cli, "has_login_surface", return_value=False),
            patch.object(mindsync_cli, "is_authenticated", return_value=True),
            patch.object(mindsync_cli, "article_records", return_value=[record]),
            patch.object(mindsync_cli.time, "monotonic", side_effect=[0.0, 0.1]),
        ):
            result = mindsync_cli.wait_for_new_result(WaitPage(), 1, baseline)
        self.assertEqual(result["status"], "completed")
        self.assertIsNone(result["task_id"])
        self.assertEqual(result["result_fingerprint"], "new-result")

    def test_batch_wait_returns_immediately_after_remote_task_id_appears(self):
        class WaitPage:
            url = mindsync_cli.VIDEO_URL

            def __init__(self):
                self.waits = []

            def wait_for_timeout(self, milliseconds):
                self.waits.append(milliseconds)

        record = {
            "task_id": "remote-task",
            "fingerprint": "stable-card",
            "text": "视频生成\n处理中",
            "article": object(),
        }
        page = WaitPage()
        with (
            patch.object(mindsync_cli, "has_login_surface", return_value=False),
            patch.object(mindsync_cli, "is_authenticated", return_value=True),
            patch.object(mindsync_cli, "article_records", return_value=[record]),
            patch.object(mindsync_cli.time, "monotonic", side_effect=[0.0, 0.1]),
        ):
            result = mindsync_cli.wait_for_new_result(
                page,
                15,
                {"task_ids": set(), "fingerprints": set()},
                return_on_identity=True,
            )
        self.assertEqual(result["status"], "processing")
        self.assertEqual(result["task_id"], "remote-task")
        self.assertEqual(page.waits, [])

    def test_generate_requests_early_identity_return_when_bridge_enables_it(self):
        send = FakeElement()

        class SubmitPage:
            def locator(self, _selector):
                return send

        args = Namespace(
            confirm=True,
            prompt="测试提示词",
            profile="/tmp/unused",
            headless=True,
            timeout_ms=1000,
            wait_seconds=15,
            return_on_identity=True,
            asset=[],
            allow_upload=False,
        )
        result = {
            "status": "processing",
            "task_id": "remote-task",
            "result_fingerprint": "stable-card",
        }
        with (
            patch.object(mindsync_cli, "validated_assets", return_value=[]),
            patch.object(
                mindsync_cli,
                "browser_session",
                return_value=contextlib.nullcontext(object()),
            ),
            patch.object(mindsync_cli, "first_page", return_value=SubmitPage()),
            patch.object(
                mindsync_cli,
                "prepare_generation",
                return_value={"settings": {}},
            ),
            patch.object(mindsync_cli, "verified_prompt_text"),
            patch.object(mindsync_cli, "snapshot_records", return_value={}),
            patch.object(
                mindsync_cli, "wait_for_latest_result", return_value=result
            ) as wait,
        ):
            response = mindsync_cli.command_generate(args)
        self.assertEqual(response["task_id"], "remote-task")
        self.assertTrue(wait.call_args.kwargs["return_on_identity"])

    def test_native_task_rename_uses_rightmost_overflow_then_rename(self):
        class Interactive(FakeElement):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.filled = None
                self.pressed = []

            def fill(self, value):
                self.filled = value

            def press(self, value):
                self.pressed.append(value)

        first = Interactive(text="再做一条")
        download = Interactive(attributes={"title": "下载当前任务全部结果"})
        overflow = Interactive()
        rename_item = Interactive(text="重命名")
        task_input = Interactive()
        confirm = Interactive(text="确认重命名")

        class Article:
            def inner_text(self):
                return "燕之坊_李诞_口播1_1_1_12s\n已完成"

            def get_by_role(self, role, name=None, exact=None):
                if role == "button" and name == "确认重命名":
                    return FakeLocator([confirm])
                return FakeLocator()

            def locator(self, selector):
                if selector == 'button, [role="button"]':
                    return FakeLocator([first, download, overflow])
                if selector == "input":
                    return FakeLocator([task_input])
                return FakeLocator()

        article = Article()
        old_record = {
            "task_id": "remote-1",
            "fingerprint": "before",
            "text": "视频生成 已完成",
            "article": article,
        }
        class Page:
            def get_by_role(self, role, name=None, exact=None):
                if role == "menuitem" and name == "重命名":
                    return FakeLocator([rename_item])
                return FakeLocator()

            def locator(self, _selector):
                return FakeLocator()

            def wait_for_timeout(self, _milliseconds):
                return None

        with patch.object(mindsync_cli, "article_records", return_value=[old_record]):
            result = mindsync_cli.rename_video_task(
                Page(),
                result_fingerprint="before",
                title="燕之坊_李诞_口播1_1_1_12s",
            )

        self.assertTrue(overflow.clicked)
        self.assertFalse(download.clicked)
        self.assertTrue(rename_item.clicked)
        self.assertEqual(task_input.filled, "燕之坊_李诞_口播1_1_1_12s")
        self.assertTrue(confirm.clicked)
        self.assertEqual(result["status"], "renamed")
        self.assertEqual(
            result["result_fingerprint"],
            mindsync_cli.record_fingerprint(
                "燕之坊_李诞_口播1_1_1_12s\n已完成"
            ),
        )

    def test_task_rename_without_stable_id_is_safely_skipped(self):
        result = mindsync_cli.try_rename_video_task(
            object(),
            task_id=None,
            result_fingerprint=None,
            title="燕之坊_李诞_口播1_1_1_12s",
        )
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["code"], "STABLE_TASK_IDENTITY_REQUIRED")

    def test_fingerprint_only_identity_must_be_observed_twice(self):
        class WaitPage:
            url = mindsync_cli.VIDEO_URL

            def __init__(self):
                self.waits = []

            def wait_for_timeout(self, milliseconds):
                self.waits.append(milliseconds)

        record = {
            "task_id": None,
            "fingerprint": "stable-card",
            "text": "视频生成\n处理中",
            "article": object(),
        }
        page = WaitPage()
        with (
            patch.object(mindsync_cli, "has_login_surface", return_value=False),
            patch.object(mindsync_cli, "is_authenticated", return_value=True),
            patch.object(mindsync_cli, "article_records", return_value=[record]),
            patch.object(mindsync_cli.time, "monotonic", side_effect=[0.0, 0.1, 0.2]),
        ):
            result = mindsync_cli.wait_for_new_result(
                page,
                15,
                {"task_ids": set(), "fingerprints": set()},
                return_on_identity=True,
            )
        self.assertEqual(result["result_fingerprint"], "stable-card")
        self.assertEqual(page.waits, [mindsync_cli.RESULT_POLL_INTERVAL_MS])

    def test_video_status_and_download_select_exact_result_fingerprint(self):
        completed_article = ResultArticle(FakeElement())
        records = [
            {
                "task_id": None,
                "fingerprint": "newer-unrelated",
                "text": "视频任务\n已完成",
                "article": ResultArticle(FakeElement()),
            },
            {
                "task_id": None,
                "fingerprint": "target-result",
                "text": "视频任务\n已完成",
                "article": completed_article,
            },
        ]
        with patch.object(mindsync_cli, "article_records", return_value=records):
            status = mindsync_cli._status_for_page(
                object(),
                image=False,
                task_id=None,
                result_fingerprint="target-result",
            )
            selected = mindsync_cli.select_result_article(
                object(),
                image=False,
                task_id=None,
                result_fingerprint="target-result",
            )

        self.assertEqual(status["result_fingerprint"], "target-result")
        self.assertTrue(status["identity_verified"])
        self.assertIs(selected, completed_article)

    def test_video_download_error_removes_partial_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "result.mp4"
            temporary = output.with_suffix(".mp4.part")

            class PartialButton(FakeElement):
                def click(self):
                    temporary.write_bytes(b"partial download")
                    raise RuntimeError("download interrupted")

            article = ResultArticle(PartialButton())
            page = DownloadPage(contextlib.nullcontext(object()))
            args = Namespace(
                out=str(output),
                force=False,
                task_id=None,
                profile="/tmp/unused",
                headless=True,
                timeout_ms=1000,
            )
            with (
                patch.object(
                    mindsync_cli,
                    "browser_session",
                    return_value=contextlib.nullcontext(object()),
                ),
                patch.object(mindsync_cli, "first_page", return_value=page),
                patch.object(mindsync_cli, "goto_video_page"),
                patch.object(
                    mindsync_cli, "select_result_article", return_value=article
                ),
            ):
                with self.assertRaises(mindsync_cli.CliError) as raised:
                    mindsync_cli.command_download_latest(args)
            self.assertEqual(raised.exception.code, "DOWNLOAD_FAILED")
            self.assertFalse(output.exists())
            self.assertFalse(temporary.exists())

    def test_stale_partial_file_is_removed_when_navigation_fails(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "result.mp4"
            temporary = output.with_suffix(".mp4.part")
            temporary.write_bytes(b"stale partial download")
            args = Namespace(
                out=str(output),
                force=False,
                task_id=None,
                profile="/tmp/unused",
                headless=True,
                timeout_ms=1000,
            )
            with (
                patch.object(
                    mindsync_cli,
                    "browser_session",
                    return_value=contextlib.nullcontext(object()),
                ),
                patch.object(mindsync_cli, "first_page", return_value=object()),
                patch.object(
                    mindsync_cli,
                    "goto_video_page",
                    side_effect=mindsync_cli.CliError("PAGE_DRIFT", "moved"),
                ),
            ):
                with self.assertRaises(mindsync_cli.CliError):
                    mindsync_cli.command_download_latest(args)
            self.assertFalse(temporary.exists())

    def test_multi_image_zip_requires_zip_output_without_preview_fallback(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "results.png"

            class ArchiveDownload:
                def save_as(self, path):
                    Path(path).write_bytes(b"PK\x03\x04archive")

            download_info = Namespace(value=ArchiveDownload())
            page = DownloadPage(
                contextlib.nullcontext(download_info),
                url=mindsync_cli.IMAGE_URL,
            )
            article = ResultArticle(
                FakeElement(), image_count=2, result_button_count=2
            )
            args = Namespace(
                out=str(output),
                force=False,
                task_id=None,
                profile="/tmp/unused",
                headless=True,
                timeout_ms=1000,
            )
            with (
                patch.object(
                    mindsync_cli,
                    "browser_session",
                    return_value=contextlib.nullcontext(object()),
                ),
                patch.object(mindsync_cli, "first_page", return_value=page),
                patch.object(mindsync_cli, "goto_image_page"),
                patch.object(
                    mindsync_cli, "select_result_article", return_value=article
                ),
                patch.object(mindsync_cli, "download_image_source") as preview,
            ):
                with self.assertRaises(mindsync_cli.CliError) as raised:
                    mindsync_cli.command_download_latest_image(args)
            self.assertEqual(raised.exception.code, "MULTIPLE_IMAGES_ARCHIVE")
            preview.assert_not_called()
            self.assertFalse(output.exists())
            self.assertFalse(Path(str(output) + ".part").exists())

    def test_multi_image_download_failure_never_falls_back_to_first_preview(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "results.zip"
            page = DownloadPage(
                RuntimeError("no browser download event"),
                url=mindsync_cli.IMAGE_URL,
            )
            article = ResultArticle(
                FakeElement(), image_count=1, result_button_count=2
            )
            args = Namespace(
                out=str(output),
                force=False,
                task_id=None,
                profile="/tmp/unused",
                headless=True,
                timeout_ms=1000,
            )
            with (
                patch.object(
                    mindsync_cli,
                    "browser_session",
                    return_value=contextlib.nullcontext(object()),
                ),
                patch.object(mindsync_cli, "first_page", return_value=page),
                patch.object(mindsync_cli, "goto_image_page"),
                patch.object(
                    mindsync_cli, "select_result_article", return_value=article
                ),
                patch.object(mindsync_cli, "download_image_source") as preview,
            ):
                with self.assertRaises(mindsync_cli.CliError) as raised:
                    mindsync_cli.command_download_latest_image(args)
            self.assertEqual(raised.exception.code, "MULTIPLE_IMAGES_ARCHIVE")
            preview.assert_not_called()
            self.assertFalse(output.exists())

    def test_main_usage_errors_are_one_json_envelope(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = mindsync_cli.main(["does-not-exist"])
        payload = json.loads(stdout.getvalue())
        self.assertEqual(code, mindsync_cli.EXIT_USAGE)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "USAGE")


if __name__ == "__main__":
    unittest.main()

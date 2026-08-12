import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

import mindsync_bridge
import mindsync_feishu


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


class FeishuLinkTests(unittest.TestCase):
    def test_recognises_supported_https_share_links(self):
        sheet = mindsync_feishu.parse_feishu_link(
            "https://befriends.feishu.cn/sheets/EyvlsyZwNhV4AntAxWUc3hkLnLe?sheet=0PSXVu"
        )
        self.assertEqual(sheet.kind, "sheet")
        self.assertEqual(sheet.token, "EyvlsyZwNhV4AntAxWUc3hkLnLe")
        self.assertEqual(sheet.requested_sheet, "0PSXVu")
        self.assertEqual(
            mindsync_feishu.parse_feishu_link("https://example.larksuite.com/docx/AbCdEf123").kind,
            "doc",
        )
        self.assertEqual(
            mindsync_feishu.parse_feishu_link("https://x.feishu.cn/wiki/AbCdEf123").kind,
            "wiki",
        )

    def test_rejects_non_feishu_or_non_https_links(self):
        for value in (
            "http://befriends.feishu.cn/sheets/AbCdEf123",
            "https://example.com/sheets/AbCdEf123",
            "https://befriends.feishu.cn/drive/AbCdEf123",
        ):
            with self.assertRaises(ValueError):
                mindsync_feishu.parse_feishu_link(value)


class FeishuExtractorTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.calls = []

    def tearDown(self):
        self.tempdir.cleanup()

    def _request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if url.endswith("/auth/v3/tenant_access_token/internal"):
            return FakeResponse({"code": 0, "tenant_access_token": "secret-token"})
        if url.endswith("/sheets/query"):
            return FakeResponse(
                {
                    "code": 0,
                    "data": {
                        "title": "交付表",
                        "sheets": [{"sheet_id": "sheet-1", "title": "杨雪"}],
                    },
                }
            )
        if "/values/" in url:
            return FakeResponse(
                {
                    "code": 0,
                    "data": {
                        "valueRange": {
                            "values": [
                                ["产品", "IP角色", "汇总文案（终版不可修改）", "素材", "模型", "时长"],
                                ["蛋白粉", "杨雪", "面对镜头讲解蛋白粉卖点", "杨雪_正面.png", "Seedance 2.0", 4],
                            ]
                        }
                    },
                }
            )
        raise AssertionError(f"unexpected request: {method} {url}")

    def test_extracts_sheet_to_review_only_plan(self):
        extractor = mindsync_feishu.FeishuExtractor(
            self.root / "feishu-extracts",
            app_id="app-id",
            app_secret="app-secret",
            request=self._request,
        )
        result = extractor.extract(
            mindsync_feishu.FeishuExtractRequest(
                url="https://befriends.feishu.cn/sheets/EyvlsyZwNhV4AntAxWUc3hkLnLe",
                sheet_name="杨雪",
                max_rows=100,
            )
        )

        self.assertTrue(result["review_required"])
        self.assertEqual(result["source"]["type"], "sheet")
        self.assertEqual(result["source"]["title"], "交付表")
        self.assertEqual(result["summary"]["row_count"], 1)
        self.assertEqual(result["rows"][0]["ip_role"], "杨雪")
        self.assertEqual(result["rows"][0]["script"], "面对镜头讲解蛋白粉卖点")
        self.assertEqual(result["rows"][0]["assets_hint"], ["杨雪_正面.png"])
        self.assertEqual(result["rows"][0]["generation_settings"]["duration_seconds"], "4")
        stored = Path(result["storage_path"])
        self.assertTrue(stored.is_file())
        saved = json.loads(stored.read_text(encoding="utf-8"))
        self.assertNotIn("secret-token", json.dumps(saved, ensure_ascii=False))
        self.assertFalse(any("jobs" in url for _, url, _ in self.calls))

    def test_missing_configuration_does_not_make_network_request(self):
        extractor = mindsync_feishu.FeishuExtractor(self.root / "state", app_id="", app_secret="", request=self._request)
        with self.assertRaisesRegex(mindsync_feishu.FeishuError, "FEISHU_APP_ID") as context:
            extractor.extract(
                mindsync_feishu.FeishuExtractRequest(
                    url="https://befriends.feishu.cn/sheets/EyvlsyZwNhV4AntAxWUc3hkLnLe"
                )
            )
        self.assertEqual(context.exception.code, "FEISHU_AUTH_REQUIRED")
        self.assertEqual(self.calls, [])

    def test_permission_error_is_explicit(self):
        def denied(method, url, **kwargs):
            if url.endswith("/auth/v3/tenant_access_token/internal"):
                return FakeResponse({"code": 0, "tenant_access_token": "token"})
            return FakeResponse({"code": 99991663, "msg": "permission denied"}, status_code=403)

        extractor = mindsync_feishu.FeishuExtractor(
            self.root / "state", app_id="id", app_secret="secret", request=denied
        )
        with self.assertRaises(mindsync_feishu.FeishuError) as context:
            extractor.extract(
                mindsync_feishu.FeishuExtractRequest(
                    url="https://befriends.feishu.cn/sheets/EyvlsyZwNhV4AntAxWUc3hkLnLe"
                )
            )
        self.assertEqual(context.exception.code, "FEISHU_PERMISSION_DENIED")


class FeishuBridgeApiTests(unittest.TestCase):
    def test_endpoint_reports_missing_feishu_credentials_without_creating_jobs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = mindsync_bridge.BridgeSettings(
                cli_path=root / "bin" / "mindsync",
                profile_path=root / "profile",
                state_path=root / "state" / "jobs.sqlite3",
                input_root=root / "input",
                asset_root=root / "assets",
                output_root=root / "output",
            )
            app = mindsync_bridge.create_app(settings, start_worker=False)
            with TestClient(app) as client:
                response = client.post(
                    "/v1/feishu/extract",
                    json={"url": "https://befriends.feishu.cn/sheets/EyvlsyZwNhV4AntAxWUc3hkLnLe"},
                )
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.json()["detail"]["code"], "FEISHU_AUTH_REQUIRED")
                self.assertEqual(client.get("/v1/jobs/not-created").status_code, 404)

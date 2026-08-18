import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

import mindsync_bridge
import mindsync_feishu
import mindsync_xlsx_scripts
from mindsync_prompt_compiler import PerformanceAnnotation, PerformanceProposal


class EchoSemanticRunner:
    def __call__(self, *, segments, celebrity, ip_style, speech_rate, prompt_hint):
        return PerformanceProposal(
            annotations=[
                PerformanceAnnotation(
                    index=index,
                    actions=["轻微点头", "自然眨眼"],
                )
                for index, _text in enumerate(segments, start=1)
            ]
        )


VALID_TALKING_HEAD_SCRIPT = "这是一段用于验证飞书批处理链路的完整真人口播测试文案。"
VALID_IP_STYLE = "沉稳自然，表达清楚，有真实交流感"


def add_required_reference_assets(root: Path) -> dict[str, str | None]:
    input_root = root / "input"
    input_root.mkdir(parents=True, exist_ok=True)
    base_image = input_root / "base.png"
    face_image = input_root / "face.png"
    voice_audio = input_root / "voice.wav"
    base_image.write_bytes(b"png")
    face_image.write_bytes(b"png")
    voice_audio.write_bytes(b"wav")
    return {
        "reference_mode": "image",
        "base_image": str(base_image),
        "face_image": str(face_image),
        "motion_video": None,
        "voice_audio": str(voice_audio),
        "mindsync_reference_mode": "全能参考",
    }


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

    def test_consecutive_numbered_xlsx_scripts_are_independent_variants(self):
        variants = mindsync_bridge._split_numbered_script_variants(
            "1.第一条完整口播。\n2、第二条完整口播。\n3．第三条完整口播。"
        )
        self.assertEqual(
            variants,
            [
                (1, "第一条完整口播。"),
                (2, "第二条完整口播。"),
                (3, "第三条完整口播。"),
            ],
        )

    def test_decimal_or_nonconsecutive_numbers_are_not_split(self):
        decimal = "1.5kg产品说明。\n2.不是连续脚本。"
        self.assertEqual(
            mindsync_bridge._split_numbered_script_variants(decimal),
            [(None, decimal)],
        )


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

        loaded = extractor.load(result["extract_id"])
        self.assertEqual(loaded["extract_id"], result["extract_id"])
        self.assertEqual(loaded["rows"][0]["script"], "面对镜头讲解蛋白粉卖点")

    def test_load_rejects_paths_and_unknown_extraction_ids(self):
        extractor = mindsync_feishu.FeishuExtractor(self.root / "feishu-extracts")
        for extract_id in ("../secret", "/tmp/secret", "0" * 24):
            with self.assertRaises(mindsync_feishu.FeishuError) as context:
                extractor.load(extract_id)
            self.assertEqual(context.exception.code, "FEISHU_EXTRACT_NOT_FOUND")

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

    def test_document_content_is_split_into_reviewable_paragraphs(self):
        def document_request(method, url, **kwargs):
            if url.endswith("/auth/v3/tenant_access_token/internal"):
                return FakeResponse({"code": 0, "tenant_access_token": "token"})
            if url.endswith("/raw_content"):
                return FakeResponse(
                    {
                        "code": 0,
                        "data": {
                            "title": "口播脚本",
                            "content": "第一段口播内容。\n\n第二段口播内容。",
                        },
                    }
                )
            raise AssertionError(f"unexpected request: {method} {url}")

        extractor = mindsync_feishu.FeishuExtractor(
            self.root / "feishu-extracts",
            app_id="app-id",
            app_secret="app-secret",
            request=document_request,
        )
        result = extractor.extract(
            mindsync_feishu.FeishuExtractRequest(
                url="https://example.feishu.cn/docx/AbCdEf123"
            )
        )

        self.assertEqual([row["source_row"] for row in result["rows"]], [1, 2])
        self.assertEqual(
            [row["script"] for row in result["rows"]],
            ["第一段口播内容。", "第二段口播内容。"],
        )
        self.assertTrue(
            all("document_paragraph_requires_review" in row["warnings"] for row in result["rows"])
        )


def write_talking_script_xlsx(path: Path) -> None:
    content_types = """<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Default Extension="jpeg" ContentType="image/jpeg"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>"""
    relationships = """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>"""
    workbook = """<?xml version="1.0" encoding="UTF-8"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheets><sheet name="杨雪（6号）" sheetId="1" r:id="rId1"/></sheets>
</workbook>"""
    workbook_relationships = """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
</Relationships>"""
    rows = [
        ["", "产品", "汇总文案（终版不可修改）", "人物动作"],
        ["定制1", "蛋白粉", "定制脚本不能进入批次", "展示礼盒"],
        ["口播脚本1", "蛋白粉", "第一条口播", "面对镜头"],
        ["参考案例", "样例", "示例内容不能进入批次", ""],
        ["口播2", "蛋白粉", "第二条口播", "自然手势"],
    ]
    row_xml = []
    for row_index, values in enumerate(rows, start=1):
        cells = []
        for column_index, value in enumerate(values):
            column = chr(65 + column_index)
            cells.append(
                f'<c r="{column}{row_index}" t="inlineStr"><is><t>{value}</t></is></c>'
            )
        row_xml.append(f'<row r="{row_index}">{"".join(cells)}</row>')
    worksheet = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(row_xml)}</sheetData></worksheet>'
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", relationships)
        archive.writestr("xl/workbook.xml", workbook)
        archive.writestr("xl/_rels/workbook.xml.rels", workbook_relationships)
        archive.writestr("xl/worksheets/sheet1.xml", worksheet)
        archive.writestr("xl/media/ignored.jpeg", b"not-read-by-script-extractor")


class LocalXlsxScriptExtractorTests(unittest.TestCase):
    def test_month_worksheet_name_is_not_treated_as_an_ip_role(self):
        self.assertEqual(mindsync_xlsx_scripts._role_from_sheet_name("第一个月"), "")
        self.assertEqual(mindsync_xlsx_scripts._role_from_sheet_name("第二个月"), "")

    def test_extracts_only_talking_scripts_and_infers_role_from_sheet_name(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_root = root / "input"
            input_root.mkdir()
            xlsx = input_root / "scripts.xlsx"
            write_talking_script_xlsx(xlsx)
            extractor = mindsync_xlsx_scripts.LocalXlsxScriptExtractor(
                input_root, root / "state" / "feishu-extracts"
            )
            result = extractor.extract(
                mindsync_xlsx_scripts.XlsxScriptExtractRequest(xlsx=xlsx.name)
            )

            self.assertEqual([row["script"] for row in result["rows"]], ["第一条口播", "第二条口播"])
            self.assertEqual([row["source_excel_row"] for row in result["rows"]], [3, 5])
            self.assertTrue(all(row["ip_role"] == "杨雪" for row in result["rows"]))
            self.assertTrue(all("口播" in row["task_type"] for row in result["rows"]))
            self.assertEqual(result["summary"]["skipped_custom_rows"], 1)
            self.assertTrue(result["summary"]["images_ignored"])
            self.assertEqual(result["summary"]["detected_ip_roles"], ["杨雪"])
            self.assertTrue(Path(result["storage_path"]).is_file())

    def test_rejects_xlsx_outside_allowed_input_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_root = root / "input"
            input_root.mkdir()
            outside = root / "outside.xlsx"
            write_talking_script_xlsx(outside)
            extractor = mindsync_xlsx_scripts.LocalXlsxScriptExtractor(
                input_root, root / "state"
            )
            with self.assertRaises(mindsync_xlsx_scripts.XlsxScriptError) as context:
                extractor.extract(
                    mindsync_xlsx_scripts.XlsxScriptExtractRequest(xlsx=str(outside))
                )
            self.assertEqual(context.exception.code, "XLSX_PATH_NOT_ALLOWED")


class FeishuBridgeApiTests(unittest.TestCase):
    def test_xlsx_numbered_scripts_prepare_as_independent_items(self):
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
            extract_id = "e" * 24
            extract_root = settings.state_path.parent / "feishu-extracts"
            extract_root.mkdir(parents=True)
            second_script = VALID_TALKING_HEAD_SCRIPT.replace("飞书", "表格")
            (extract_root / f"{extract_id}.json").write_text(
                json.dumps(
                    {
                        "extract_id": extract_id,
                        "source": {"type": "xlsx", "title": "测试", "sheet_name": "杨雪"},
                        "rows": [{
                            "source_row": 3,
                            "source_label": "杨雪!8",
                            "task_type": "口播三",
                            "ip_role": "杨雪",
                            "script": f"1.{VALID_TALKING_HEAD_SCRIPT}\n2.{second_script}",
                            "generation_settings": {"duration_seconds": "5"},
                            "warnings": [],
                        }],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            app = mindsync_bridge.create_app(
                settings, semantic_runner=EchoSemanticRunner(), start_worker=False
            )
            with TestClient(app) as client:
                response = client.post(
                    "/v1/feishu/video-batches/prepare",
                    headers={"Idempotency-Key": "xlsx-numbered-variants"},
                    json={
                        "extract_id": extract_id,
                        "ip_role": "杨雪",
                        "ip_style": VALID_IP_STYLE,
                        "source_rows": [3],
                        "pronunciation_replacements": {"飞书": "飞树"},
                        "model": "Seedance 2.0 Fast",
                        "duration_seconds": 5,
                        **add_required_reference_assets(root),
                    },
                )
        self.assertEqual(response.status_code, 201)
        payload = response.json()
        self.assertEqual(
            [item["name"] for item in payload["items"]],
            ["杨雪!8-第1条", "杨雪!8-第2条"],
        )
        self.assertEqual(
            [report["variant_number"] for report in payload["source"]["compilations"]],
            [1, 2],
        )
        self.assertTrue(
            all(report["variant_count"] == 2 for report in payload["source"]["compilations"])
        )
        self.assertEqual(
            [report["pronunciation_replacements"] for report in payload["source"]["compilations"]],
            [{"飞书": "飞树"}, {}],
        )
        self.assertNotIn("1.", payload["items"][0]["prompt"])
        self.assertNotIn("2.", payload["items"][1]["prompt"])

    def test_local_xlsx_endpoint_extracts_talking_scripts_without_credentials(self):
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
            settings.input_root.mkdir(parents=True)
            write_talking_script_xlsx(settings.input_root / "scripts.xlsx")
            app = mindsync_bridge.create_app(settings, start_worker=False)
            with TestClient(app) as client:
                response = client.post(
                    "/v1/xlsx/extract",
                    json={"xlsx": "scripts.xlsx", "max_rows": 100},
                )
                self.assertEqual(response.status_code, 200)
                payload = response.json()
                self.assertEqual(payload["summary"]["script_rows"], 2)
                self.assertEqual(payload["summary"]["detected_ip_roles"], ["杨雪"])
                health = client.get("/health").json()
                self.assertTrue(health["xlsx_script_extractor"]["images_ignored"])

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

    def test_prepares_persisted_feishu_plan_as_review_only_video_batch(self):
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
            extract_id = "a" * 24
            extract_root = settings.state_path.parent / "feishu-extracts"
            extract_root.mkdir(parents=True)
            (extract_root / f"{extract_id}.json").write_text(
                json.dumps(
                    {
                        "extract_id": extract_id,
                        "review_required": True,
                        "source": {"type": "sheet", "title": "交付表", "sheet_name": "杨雪"},
                        "rows": [
                            {
                                "source_row": 2,
                                "ip_role": "杨雪",
                                "product": "蛋白粉",
                                "script": VALID_TALKING_HEAD_SCRIPT,
                                "prompt_hint": "中景固定镜头",
                                "assets_hint": [],
                                "generation_settings": {"duration_seconds": "5"},
                                "warnings": [],
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            app = mindsync_bridge.create_app(
                settings, semantic_runner=EchoSemanticRunner(), start_worker=False
            )
            body = {
                "extract_id": extract_id,
                "ip_role": "杨雪",
                "ip_style": VALID_IP_STYLE,
                "model": "Seedance 2.0 Fast",
                "duration_seconds": 5,
                **add_required_reference_assets(root),
            }
            with TestClient(app) as client:
                response = client.post(
                    "/v1/feishu/video-batches/prepare",
                    headers={"Idempotency-Key": "feishu-review-1"},
                    json=body,
                )
                self.assertEqual(response.status_code, 201)
                payload = response.json()
                self.assertEqual(payload["status"], "review_required")
                self.assertEqual(payload["source"]["extract_id"], extract_id)
                self.assertEqual(payload["source"]["source_rows"], [2])
                self.assertEqual(payload["items"][0]["duration_seconds"], 5)
                self.assertIn("@图片1人物面向镜头口播", payload["items"][0]["prompt"])
                report = payload["source"]["compilations"][0]
                self.assertEqual(report["speech_rate"], 6.0)
                self.assertTrue(report["source_verification"]["exact_match"])
                self.assertEqual(report["segments"][0]["duration_seconds"], 5)
                self.assertIn("cut_reason", report["segments"][0])
                self.assertIsNone(payload["submitted_at"])

                replay = client.post(
                    "/v1/feishu/video-batches/prepare",
                    headers={"Idempotency-Key": "feishu-review-1"},
                    json=body,
                )
                self.assertEqual(replay.json()["id"], payload["id"])
                self.assertTrue(replay.json()["idempotent_replay"])

    def test_xlsx_batch_rejects_a_custom_row_even_when_explicitly_selected(self):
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
            extract_id = "c" * 24
            extract_root = settings.state_path.parent / "feishu-extracts"
            extract_root.mkdir(parents=True)
            (extract_root / f"{extract_id}.json").write_text(
                json.dumps(
                    {
                        "extract_id": extract_id,
                        "source": {"type": "xlsx", "title": "测试", "sheet_name": "杨雪"},
                        "rows": [{
                            "source_row": 1,
                            "source_label": "杨雪!2",
                            "task_type": "定制1",
                            "ip_role": "杨雪",
                            "script": "不应提交",
                            "generation_settings": {},
                            "warnings": [],
                        }],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            app = mindsync_bridge.create_app(
                settings, semantic_runner=EchoSemanticRunner(), start_worker=False
            )
            with TestClient(app) as client:
                response = client.post(
                    "/v1/feishu/video-batches/prepare",
                    headers={"Idempotency-Key": "xlsx-custom-reject"},
                    json={
                        "extract_id": extract_id,
                        "ip_role": "杨雪",
                        "ip_style": VALID_IP_STYLE,
                        "source_rows": [1],
                        "model": "Seedance 2.0 Fast",
                        "duration_seconds": 5,
                        **add_required_reference_assets(root),
                    },
                )
                self.assertEqual(response.status_code, 422)
                self.assertIn("not a talking-head row", response.json()["detail"])

    def test_xlsx_batch_with_empty_source_rows_selects_only_requested_ip(self):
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
            extract_id = "d" * 24
            extract_root = settings.state_path.parent / "feishu-extracts"
            extract_root.mkdir(parents=True)
            (extract_root / f"{extract_id}.json").write_text(
                json.dumps(
                    {
                        "extract_id": extract_id,
                        "source": {"type": "xlsx", "title": "多明星口播"},
                        "rows": [
                            {
                                "source_row": 1,
                                "source_label": "杨雪!8",
                                "task_type": "口播脚本1",
                                "ip_role": "杨雪",
                                "script": VALID_TALKING_HEAD_SCRIPT,
                                "generation_settings": {},
                                "warnings": [],
                            },
                            {
                                "source_row": 2,
                                "source_label": "安赛龙!9",
                                "task_type": "口播1",
                                "ip_role": "安赛龙",
                                "script": VALID_TALKING_HEAD_SCRIPT,
                                "generation_settings": {},
                                "warnings": [],
                            },
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            app = mindsync_bridge.create_app(
                settings, semantic_runner=EchoSemanticRunner(), start_worker=False
            )
            with TestClient(app) as client:
                response = client.post(
                    "/v1/feishu/video-batches/prepare",
                    headers={"Idempotency-Key": "xlsx-ip-filter"},
                    json={
                        "extract_id": extract_id,
                        "ip_role": "安赛龙",
                        "ip_style": VALID_IP_STYLE,
                        "source_rows": [],
                        "model": "Seedance 2.0 Fast",
                        "duration_seconds": 5,
                        **add_required_reference_assets(root),
                    },
                )
                self.assertEqual(response.status_code, 201)
                payload = response.json()
                self.assertEqual(payload["source"]["source_rows"], [2])
                self.assertEqual([item["name"] for item in payload["items"]], ["安赛龙!9"])
                self.assertEqual(payload["ip_role"], "安赛龙")

    def test_feishu_batch_rejects_model_duration_mismatch_before_creating_batch(self):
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
            extract_id = "b" * 24
            extract_root = settings.state_path.parent / "feishu-extracts"
            extract_root.mkdir(parents=True)
            (extract_root / f"{extract_id}.json").write_text(
                json.dumps(
                    {
                        "extract_id": extract_id,
                        "source": {"type": "sheet", "title": "测试"},
                        "rows": [{
                            "source_row": 2,
                            "ip_role": "李诞",
                            "script": "测试脚本",
                            "generation_settings": {"duration_seconds": "5"},
                            "warnings": [],
                        }],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            app = mindsync_bridge.create_app(
                settings, semantic_runner=EchoSemanticRunner(), start_worker=False
            )
            with TestClient(app) as client:
                response = client.post(
                    "/v1/feishu/video-batches/prepare",
                    headers={"Idempotency-Key": "feishu-invalid-duration"},
                    json={
                        "extract_id": extract_id,
                        "ip_role": "李诞",
                        "ip_style": VALID_IP_STYLE,
                        "model": "Sora-2 仅支持首尾帧",
                        **{
                            **add_required_reference_assets(root),
                            "mindsync_reference_mode": "首尾帧",
                        },
                    },
                )
                self.assertEqual(response.status_code, 422)
                self.assertIn("source row 2 duration", response.json()["detail"])

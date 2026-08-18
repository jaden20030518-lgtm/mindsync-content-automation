"""Read-only Feishu link extraction for the local MindSync canvas.

The public Feishu web application renders Sheets in a canvas, so HTML scraping
is neither complete nor stable.  This module intentionally uses the official
OpenAPI with a tenant access token.  It never creates MindSync jobs, uploads
files, or stores access tokens in extraction artifacts.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, quote, urlparse

import httpx
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator


FEISHU_API_BASE_URL = "https://open.feishu.cn"
MAX_EXTRACT_ROWS = 1_000
MAX_DOCUMENT_CHARS = 120_000
MAX_CELL_CHARS = 12_000


class FeishuError(RuntimeError):
    """A safe API error suitable for local API clients and n8n."""

    def __init__(self, code: str, message: str, *, status_code: int = 502) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class FeishuLink:
    url: str
    kind: str
    token: str
    requested_sheet: str | None = None


class FeishuExtractRequest(BaseModel):
    """Strict request accepted by the loopback Bridge only."""

    model_config = ConfigDict(extra="forbid")

    url: HttpUrl
    sheet_name: str | None = Field(default=None, min_length=1, max_length=200)
    max_rows: int = Field(default=300, ge=1, le=MAX_EXTRACT_ROWS)

    @field_validator("url")
    @classmethod
    def supported_url(cls, value: HttpUrl) -> HttpUrl:
        parse_feishu_link(str(value))
        return value


def _allowed_host(hostname: str | None) -> bool:
    if not hostname:
        return False
    host = hostname.lower().rstrip(".")
    return host == "feishu.cn" or host.endswith(".feishu.cn") or host == "larksuite.com" or host.endswith(".larksuite.com")


def parse_feishu_link(value: str) -> FeishuLink:
    """Recognise the canonical Sheets, Docs, and Wiki share-link forms."""
    parsed = urlparse(value)
    if parsed.scheme != "https" or not _allowed_host(parsed.hostname):
        raise ValueError("url must be an HTTPS Feishu or Lark link")
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 2:
        raise ValueError("unsupported Feishu link; expected a Sheets, Docs, or Wiki link")
    section, token = parts[0].lower(), parts[1]
    kind_by_section = {
        "sheets": "sheet",
        "docx": "doc",
        "docs": "doc",
        "wiki": "wiki",
    }
    kind = kind_by_section.get(section)
    if kind is None or not re.fullmatch(r"[A-Za-z0-9_-]{6,200}", token):
        raise ValueError("unsupported Feishu link; expected a Sheets, Docs, or Wiki link")
    requested_sheet = parse_qs(parsed.query).get("sheet", [None])[0]
    return FeishuLink(url=value, kind=kind, token=token, requested_sheet=requested_sheet)


class _ApiClient:
    """Small adapter around httpx to keep API behaviour easy to test."""

    def __init__(self, api_base_url: str, request: Callable[..., Any] | None = None) -> None:
        self.api_base_url = api_base_url.rstrip("/")
        self._request = request

    def request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        url = f"{self.api_base_url}{path}"
        try:
            if self._request is not None:
                response = self._request(method, url, **kwargs)
            else:
                with httpx.Client(timeout=httpx.Timeout(20.0, connect=8.0)) as client:
                    response = client.request(method, url, **kwargs)
        except httpx.RequestError as exc:
            raise FeishuError(
                "FEISHU_NETWORK_ERROR",
                "Unable to reach the Feishu OpenAPI. Check the network and API base URL.",
            ) from exc

        status_code = int(getattr(response, "status_code", 200))
        try:
            data = response.json() if hasattr(response, "json") else response
        except (TypeError, ValueError) as exc:
            raise FeishuError("FEISHU_API_ERROR", "Feishu returned an invalid API response.") from exc
        if not isinstance(data, dict):
            raise FeishuError("FEISHU_API_ERROR", "Feishu returned an invalid API response.")
        if status_code >= 400:
            code, message = _api_error(data, status_code)
            raise FeishuError(code, message, status_code=status_code)
        if data.get("code", 0) not in (0, "0", None):
            code, message = _api_error(data, status_code)
            raise FeishuError(code, message, status_code=status_code)
        return data


def _api_error(payload: dict[str, Any], status_code: int) -> tuple[str, str]:
    detail_code = str(payload.get("code") or "")
    message = str(payload.get("msg") or payload.get("message") or "Feishu OpenAPI request failed.")
    lower = message.lower()
    if status_code in {401, 403} or "permission" in lower or "access denied" in lower or detail_code in {
        "99991663",
        "99991664",
        "99991668",
        "99991672",
    }:
        return "FEISHU_PERMISSION_DENIED", "The Feishu app does not have permission to read this item. Share it with the app or grant the required scope."
    if "token" in lower or "app_secret" in lower or "app id" in lower:
        return "FEISHU_AUTH_REQUIRED", "Feishu app authentication failed. Check FEISHU_APP_ID and FEISHU_APP_SECRET."
    return "FEISHU_API_ERROR", message


def _normalise_header(value: str) -> str:
    return re.sub(r"[\s_\-()（）【】\[\]{}:：/\\]+", "", value).lower()


COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "ip_role": ("ip角色", "角色", "达人", "主播", "姓名", "人物", "账号"),
    "product": ("产品", "品名", "商品", "品牌", "产品名称"),
    "script": ("汇总文案", "口播文案", "最终文案", "脚本", "台词", "口播"),
    "prompt_hint": ("提示词", "prompt", "分镜", "画面需求", "文案", "需求"),
    "assets_hint": ("素材", "参考", "图片", "视频", "音频", "资产"),
    "model": ("模型",),
    "ratio": ("比例", "画幅"),
    "resolution": ("分辨率", "清晰度"),
    "duration_seconds": ("时长", "秒数", "时长秒"),
    "status": ("状态", "进度", "交付状态"),
}


def _column_mapping(headers: list[str]) -> dict[str, str]:
    normalised = [_normalise_header(header) for header in headers]
    mapping: dict[str, str] = {}
    for field, aliases in COLUMN_ALIASES.items():
        for alias in aliases:
            normalised_alias = _normalise_header(alias)
            index = next(
                (
                    idx
                    for idx, header in enumerate(normalised)
                    if header == normalised_alias or normalised_alias in header
                ),
                None,
            )
            if index is not None:
                mapping[field] = headers[index]
                break
    return mapping


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()[:MAX_CELL_CHARS]
    if isinstance(value, (int, float, bool)):
        return str(value)
    return json.dumps(value, ensure_ascii=False)[:MAX_CELL_CHARS]


def _asset_hints(value: str) -> list[str]:
    return [item.strip() for item in re.split(r"[\n,，;；|]+", value) if item.strip()][:20]


class FeishuExtractor:
    """Retrieve an item and persist a review-only generation plan."""

    def __init__(
        self,
        state_root: Path,
        *,
        app_id: str | None = None,
        app_secret: str | None = None,
        api_base_url: str | None = None,
        request: Callable[..., Any] | None = None,
    ) -> None:
        self.state_root = state_root
        self.app_id = app_id if app_id is not None else os.environ.get("FEISHU_APP_ID")
        self.app_secret = app_secret if app_secret is not None else os.environ.get("FEISHU_APP_SECRET")
        self.api = _ApiClient(api_base_url or os.environ.get("FEISHU_API_BASE_URL", FEISHU_API_BASE_URL), request)

    @property
    def configured(self) -> bool:
        return bool(self.app_id and self.app_secret)

    def _token(self) -> str:
        if not self.configured:
            raise FeishuError(
                "FEISHU_AUTH_REQUIRED",
                "Set FEISHU_APP_ID and FEISHU_APP_SECRET for a Feishu app with read access before extracting a link.",
                status_code=401,
            )
        payload = self.api.request(
            "POST",
            "/open-apis/auth/v3/tenant_access_token/internal",
            json={"app_id": self.app_id, "app_secret": self.app_secret},
        )
        token = payload.get("tenant_access_token")
        if not isinstance(token, str) or not token:
            raise FeishuError("FEISHU_AUTH_REQUIRED", "Feishu did not return a tenant access token.", status_code=401)
        return token

    @staticmethod
    def _headers(token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    def _api_data(self, method: str, path: str, token: str, **kwargs: Any) -> dict[str, Any]:
        payload = self.api.request(method, path, headers=self._headers(token), **kwargs)
        data = payload.get("data", {})
        if not isinstance(data, dict):
            raise FeishuError("FEISHU_API_ERROR", "Feishu returned an invalid data payload.")
        return data

    def _resolve_wiki(self, link: FeishuLink, token: str) -> FeishuLink:
        data = self._api_data("GET", "/open-apis/wiki/v2/spaces/get_node", token, params={"token": link.token})
        node = data.get("node")
        if not isinstance(node, dict):
            raise FeishuError("FEISHU_API_ERROR", "Feishu did not return a Wiki node.")
        object_type = str(node.get("obj_type") or "").lower()
        object_token = node.get("obj_token")
        kinds = {"sheet": "sheet", "doc": "doc", "docx": "doc"}
        if object_type not in kinds or not isinstance(object_token, str) or not object_token:
            raise FeishuError("FEISHU_UNSUPPORTED_WIKI_TYPE", "This Wiki item is not a Feishu Sheet or Doc.", status_code=422)
        return FeishuLink(link.url, kinds[object_type], object_token, link.requested_sheet)

    def _read_sheet(self, link: FeishuLink, token: str, sheet_name: str | None, max_rows: int) -> dict[str, Any]:
        data = self._api_data("GET", f"/open-apis/sheets/v3/spreadsheets/{quote(link.token, safe='')}/sheets/query", token)
        sheets = data.get("sheets")
        if not isinstance(sheets, list) or not sheets:
            raise FeishuError("FEISHU_API_ERROR", "No worksheets were returned by Feishu.")
        target = sheet_name or link.requested_sheet
        selected: dict[str, Any] | None = None
        for sheet in sheets:
            if not isinstance(sheet, dict):
                continue
            title = str(sheet.get("title") or "")
            sheet_id = str(sheet.get("sheet_id") or "")
            if target and target in {title, sheet_id}:
                selected = sheet
                break
            if not target and selected is None:
                selected = sheet
        if selected is None:
            available = [str(item.get("title") or item.get("sheet_id") or "") for item in sheets if isinstance(item, dict)]
            raise FeishuError("FEISHU_SHEET_NOT_FOUND", f"Worksheet not found. Available worksheets: {', '.join(filter(None, available))}", status_code=422)
        title = str(selected.get("title") or selected.get("sheet_id") or "Sheet")
        # The official values endpoint uses A1 notation. Quoting the sheet name
        # handles spaces and CJK labels without relying on the displayed page.
        cell_range = f"'{title}'!A1:AZ{max_rows + 1}"
        path = f"/open-apis/sheets/v2/spreadsheets/{quote(link.token, safe='')}/values/{quote(cell_range, safe='!:')}"
        values_data = self._api_data("GET", path, token)
        value_range = values_data.get("valueRange", values_data.get("value_range", values_data))
        if not isinstance(value_range, dict):
            raise FeishuError("FEISHU_API_ERROR", "Feishu returned an invalid worksheet range.")
        values = value_range.get("values", [])
        if not isinstance(values, list):
            raise FeishuError("FEISHU_API_ERROR", "Feishu returned invalid worksheet values.")
        return {"title": title, "values": values, "spreadsheet_title": str(data.get("title") or "")}

    def _sheet_plan(self, link: FeishuLink, sheet: dict[str, Any], max_rows: int) -> dict[str, Any]:
        raw_values = sheet["values"]
        rows = [row if isinstance(row, list) else [] for row in raw_values]
        if not rows:
            raise FeishuError("FEISHU_EMPTY_SOURCE", "The selected worksheet has no readable rows.", status_code=422)
        headers = [_cell(value) or f"column_{index + 1}" for index, value in enumerate(rows[0])]
        mapping = _column_mapping(headers)
        plan_rows: list[dict[str, Any]] = []
        warnings: list[str] = []
        for source_row, raw_row in enumerate(rows[1 : max_rows + 1], start=2):
            record = {headers[index]: _cell(value) for index, value in enumerate(raw_row) if index < len(headers)}
            if not any(record.values()):
                continue
            def mapped(field: str) -> str:
                column = mapping.get(field)
                return record.get(column, "") if column else ""

            script = mapped("script")
            row_warnings: list[str] = []
            if not script:
                row_warnings.append("missing_script")
            if not mapped("ip_role"):
                row_warnings.append("missing_ip_role")
            plan_rows.append(
                {
                    "source_row": source_row,
                    "ip_role": mapped("ip_role") or sheet["title"],
                    "product": mapped("product"),
                    "script": script,
                    "prompt_hint": mapped("prompt_hint"),
                    "assets_hint": _asset_hints(mapped("assets_hint")),
                    "generation_settings": {
                        key: mapped(key)
                        for key in ("model", "ratio", "resolution", "duration_seconds")
                        if mapped(key)
                    },
                    "source_values": record,
                    "warnings": row_warnings,
                }
            )
        if "script" not in mapping:
            warnings.append("No script column was recognised. Select or rename a column using 文案、脚本、口播文案 or 汇总文案.")
        if not plan_rows:
            warnings.append("No non-empty rows were found in the selected range.")
        return {
            "source": {
                "url": link.url,
                "type": "sheet",
                "title": sheet["spreadsheet_title"] or sheet["title"],
                "sheet_name": sheet["title"],
            },
            "rows": plan_rows,
            "column_mapping": mapping,
            "warnings": warnings,
        }

    def _read_doc(self, link: FeishuLink, token: str) -> dict[str, Any]:
        data = self._api_data("GET", f"/open-apis/docx/v1/documents/{quote(link.token, safe='')}/raw_content", token)
        content = data.get("content")
        if not isinstance(content, str) or not content.strip():
            raise FeishuError("FEISHU_EMPTY_SOURCE", "The document has no readable text content.", status_code=422)
        content = content.strip()[:MAX_DOCUMENT_CHARS]
        title = str(data.get("title") or link.token)
        paragraphs = [
            paragraph.strip()
            for paragraph in re.split(r"\n\s*\n|(?<=。)\s*\n", content)
            if paragraph.strip()
        ]
        if not paragraphs:
            paragraphs = [content]
        return {
            "source": {"url": link.url, "type": "doc", "title": title, "sheet_name": None},
            "rows": [
                {
                    "source_row": index,
                    "ip_role": "",
                    "product": "",
                    "script": paragraph,
                    "prompt_hint": "",
                    "assets_hint": [],
                    "generation_settings": {},
                    "source_values": {"document_paragraph": paragraph},
                    "warnings": ["missing_ip_role", "document_paragraph_requires_review"],
                }
                for index, paragraph in enumerate(paragraphs, start=1)
            ],
            "column_mapping": {"script": "document_paragraph"},
            "warnings": [
                "Document content was split by paragraphs. Review and select the actual script paragraphs before preparing a batch."
            ],
        }

    def _persist(self, plan: dict[str, Any]) -> Path:
        extract_id = str(plan.get("extract_id") or "")
        if not re.fullmatch(r"[0-9a-f]{24}", extract_id):
            raise FeishuError("FEISHU_PLAN_INVALID", "The extracted plan has no valid identity.")
        destination = self.state_root / f"{extract_id}.json"
        self.state_root.mkdir(parents=True, exist_ok=True)
        try:
            self.state_root.chmod(0o700)
        except OSError:
            pass
        temporary = destination.with_suffix(".tmp")
        temporary.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            temporary.chmod(0o600)
        except OSError:
            pass
        temporary.replace(destination)
        return destination

    def load(self, extract_id: str) -> dict[str, Any]:
        """Load one previously extracted review plan without accepting a path."""
        if not re.fullmatch(r"[0-9a-f]{24}", extract_id):
            raise FeishuError(
                "FEISHU_EXTRACT_NOT_FOUND",
                "The Feishu extraction plan was not found.",
                status_code=404,
            )
        source = self.state_root / f"{extract_id}.json"
        try:
            plan = json.loads(source.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError) as exc:
            raise FeishuError(
                "FEISHU_EXTRACT_NOT_FOUND",
                "The Feishu extraction plan was not found or is unreadable.",
                status_code=404,
            ) from exc
        if not isinstance(plan, dict) or plan.get("extract_id") != extract_id:
            raise FeishuError(
                "FEISHU_PLAN_INVALID",
                "The stored Feishu extraction plan is invalid.",
                status_code=422,
            )
        return plan

    def extract(self, request: FeishuExtractRequest) -> dict[str, Any]:
        link = parse_feishu_link(str(request.url))
        token = self._token()
        if link.kind == "wiki":
            link = self._resolve_wiki(link, token)
        if link.kind == "sheet":
            plan = self._sheet_plan(link, self._read_sheet(link, token, request.sheet_name, request.max_rows), request.max_rows)
        else:
            plan = self._read_doc(link, token)
        plan["extract_id"] = hashlib.sha256(
            f"{plan['source']['url']}:{time.time_ns()}".encode("utf-8")
        ).hexdigest()[:24]
        plan["review_required"] = True
        plan["summary"] = {
            "row_count": len(plan["rows"]),
            "script_rows": sum(1 for row in plan["rows"] if row.get("script")),
            "rows_with_warnings": sum(1 for row in plan["rows"] if row.get("warnings")),
            "source_type": plan["source"]["type"],
        }
        plan["storage_path"] = str(self._persist(plan))
        return plan

"""Extract talking-head scripts from locally exported XLSX workbooks.

The extractor reads only workbook and worksheet XML. Embedded images and
drawing relationships are deliberately ignored so large reference images do
not slow down script extraction or become generation assets by accident.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from pydantic import BaseModel, ConfigDict, Field, field_validator


MAX_XLSX_BYTES = 500 * 1024 * 1024
MAX_XML_BYTES = 32 * 1024 * 1024
MAX_EXTRACT_ROWS = 1_000
MAX_CELL_CHARS = 12_000
MAX_WORKSHEETS = 100

PACKAGE_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
DOCUMENT_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
SHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"

SCRIPT_ALIASES = (
    "汇总文案",
    "口播文案",
    "最终文案",
    "文案",
    "脚本",
    "台词",
    "口播",
)
PRODUCT_ALIASES = ("产品", "品名", "商品", "品牌", "产品名称")
PROMPT_ALIASES = ("人物动作", "提示词", "prompt", "分镜", "画面需求", "需求")
TASK_TYPE_ALIASES = ("任务类型", "交付类型", "内容类型", "类型")
GENERIC_SHEET_RE = re.compile(
    r"证明材料|产品材料|说明|目录|汇总|模板|sheet\d*|"
    r"第[一二三四五六七八九十百\d]+个?月",
    re.IGNORECASE,
)
ROLE_SUFFIX_RE = re.compile(
    r"(?:\s*[（(]\s*\d+\s*号?\s*[)）]\s*$|\s*[-_]?口播(?:脚本|素材|模板)?\s*$)",
    re.IGNORECASE,
)
CELL_REFERENCE_RE = re.compile(r"^([A-Z]+)\d+$")


class XlsxScriptError(RuntimeError):
    def __init__(self, code: str, message: str, *, status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class XlsxScriptExtractRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    xlsx: str = Field(min_length=1, max_length=2_000)
    sheet_name: str | None = Field(default=None, min_length=1, max_length=200)
    max_rows: int = Field(default=300, ge=1, le=MAX_EXTRACT_ROWS)

    @field_validator("xlsx")
    @classmethod
    def xlsx_only(cls, value: str) -> str:
        if Path(value.strip()).suffix.lower() != ".xlsx":
            raise ValueError("xlsx must reference an .xlsx file")
        return value.strip()


@dataclass(frozen=True)
class WorksheetText:
    name: str
    rows: list[list[str]]


def _normalise(value: str) -> str:
    return re.sub(r"[\s_\-()（）【】\[\]{}:：/\\]+", "", value).lower()


def _role_from_sheet_name(sheet_name: str) -> str:
    role = ROLE_SUFFIX_RE.sub("", sheet_name.strip()).strip()
    if not role or GENERIC_SHEET_RE.search(role):
        return ""
    return role[:80]


def _column_index(reference: str) -> int | None:
    match = CELL_REFERENCE_RE.fullmatch(reference.upper())
    if match is None:
        return None
    value = 0
    for character in match.group(1):
        value = value * 26 + ord(character) - 64
    return value - 1


def _relationships(archive: zipfile.ZipFile, part: str) -> dict[str, str]:
    relations_part = posixpath.join(
        posixpath.dirname(part), "_rels", f"{posixpath.basename(part)}.rels"
    )
    try:
        root = ElementTree.fromstring(_read_bounded(archive, relations_part))
    except KeyError:
        return {}
    except ElementTree.ParseError as exc:
        raise XlsxScriptError("INVALID_XLSX", "XLSX relationship XML is damaged.") from exc
    result: dict[str, str] = {}
    for relation in root.findall(f"{{{PACKAGE_REL_NS}}}Relationship"):
        if relation.attrib.get("TargetMode") == "External":
            continue
        relation_id = relation.attrib.get("Id")
        target = relation.attrib.get("Target")
        if not relation_id or not target:
            continue
        if target.startswith("/"):
            resolved = posixpath.normpath(target.lstrip("/"))
        else:
            resolved = posixpath.normpath(posixpath.join(posixpath.dirname(part), target))
        if resolved.startswith("../") or not resolved.startswith("xl/"):
            continue
        result[relation_id] = resolved
    return result


def _read_bounded(archive: zipfile.ZipFile, member: str) -> bytes:
    try:
        info = archive.getinfo(member)
    except KeyError:
        raise
    if info.file_size > MAX_XML_BYTES:
        raise XlsxScriptError("XLSX_XML_TOO_LARGE", f"XLSX XML part is too large: {member}")
    return archive.read(member)


def _shared_strings(archive: zipfile.ZipFile) -> list[str]:
    try:
        root = ElementTree.fromstring(_read_bounded(archive, "xl/sharedStrings.xml"))
    except KeyError:
        return []
    except ElementTree.ParseError as exc:
        raise XlsxScriptError("INVALID_XLSX", "XLSX shared strings are damaged.") from exc
    return [
        "".join(node.text or "" for node in item.findall(f".//{{{SHEET_NS}}}t"))[
            :MAX_CELL_CHARS
        ]
        for item in root.findall(f"{{{SHEET_NS}}}si")
    ]


def _cell_text(cell: ElementTree.Element, shared: list[str]) -> str:
    cell_type = cell.attrib.get("t", "")
    if cell_type == "inlineStr":
        return "".join(
            node.text or "" for node in cell.findall(f".//{{{SHEET_NS}}}t")
        ).strip()[:MAX_CELL_CHARS]
    value_node = cell.find(f"{{{SHEET_NS}}}v")
    raw = value_node.text if value_node is not None and value_node.text is not None else ""
    if cell_type == "s" and raw:
        try:
            return shared[int(raw)].strip()[:MAX_CELL_CHARS]
        except (ValueError, IndexError) as exc:
            raise XlsxScriptError("INVALID_XLSX", "XLSX contains an invalid shared string reference.") from exc
    if cell_type == "b":
        return "true" if raw == "1" else "false"
    return raw.strip()[:MAX_CELL_CHARS]


def _worksheet_rows(
    archive: zipfile.ZipFile, member: str, shared: list[str], max_rows: int
) -> list[list[str]]:
    try:
        root = ElementTree.fromstring(_read_bounded(archive, member))
    except (KeyError, ElementTree.ParseError) as exc:
        raise XlsxScriptError("INVALID_XLSX", f"XLSX worksheet is damaged: {member}") from exc
    result: list[list[str]] = []
    for row in root.findall(f".//{{{SHEET_NS}}}sheetData/{{{SHEET_NS}}}row"):
        try:
            row_number = int(row.attrib.get("r", "0"))
        except ValueError:
            row_number = len(result) + 1
        if row_number > max_rows + 20:
            break
        values: dict[int, str] = {}
        for cell in row.findall(f"{{{SHEET_NS}}}c"):
            index = _column_index(cell.attrib.get("r", ""))
            if index is not None and index <= 51:
                values[index] = _cell_text(cell, shared)
        if values:
            width = max(values) + 1
            values_row = [values.get(index, "") for index in range(width)]
        else:
            values_row = []
        while len(result) < max(0, row_number - 1):
            result.append([])
        result.append(values_row)
    return result


def read_xlsx_text(path: Path, max_rows: int) -> list[WorksheetText]:
    if not path.is_file() or path.suffix.lower() != ".xlsx":
        raise XlsxScriptError("INVALID_XLSX", "The XLSX file does not exist or has the wrong extension.")
    if path.stat().st_size > MAX_XLSX_BYTES:
        raise XlsxScriptError("XLSX_TOO_LARGE", "XLSX exceeds the 500MB limit.")
    try:
        archive = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise XlsxScriptError("INVALID_XLSX", "The file is not a valid XLSX workbook.") from exc
    with archive:
        try:
            workbook = ElementTree.fromstring(_read_bounded(archive, "xl/workbook.xml"))
        except (KeyError, ElementTree.ParseError) as exc:
            raise XlsxScriptError("INVALID_XLSX", "XLSX workbook structure is damaged.") from exc
        relationships = _relationships(archive, "xl/workbook.xml")
        shared = _shared_strings(archive)
        sheets = workbook.findall(f".//{{{SHEET_NS}}}sheet")
        if len(sheets) > MAX_WORKSHEETS:
            raise XlsxScriptError("TOO_MANY_WORKSHEETS", "XLSX contains more than 100 worksheets.")
        result: list[WorksheetText] = []
        for sheet in sheets:
            relation_id = sheet.attrib.get(f"{{{DOCUMENT_REL_NS}}}id", "")
            member = relationships.get(relation_id)
            if member:
                result.append(
                    WorksheetText(
                        name=sheet.attrib.get("name", "")[:200],
                        rows=_worksheet_rows(archive, member, shared, max_rows),
                    )
                )
        return result


def _matching_column(headers: list[str], aliases: tuple[str, ...]) -> int | None:
    normalised = [_normalise(header) for header in headers]
    for alias in aliases:
        target = _normalise(alias)
        for index, header in enumerate(normalised):
            if header == target or target in header:
                return index
    return None


def _value(row: list[str], index: int | None) -> str:
    return row[index].strip() if index is not None and index < len(row) else ""


class LocalXlsxScriptExtractor:
    def __init__(self, input_root: Path, state_root: Path) -> None:
        self.input_root = input_root.expanduser().resolve()
        self.state_root = state_root.expanduser().resolve()

    def _resolve(self, value: str) -> Path:
        candidate = Path(value).expanduser()
        if not candidate.is_absolute():
            candidate = self.input_root / candidate
        candidate = candidate.resolve()
        try:
            candidate.relative_to(self.input_root)
        except ValueError as exc:
            raise XlsxScriptError(
                "XLSX_PATH_NOT_ALLOWED",
                f"XLSX must be inside the allowed input directory: {self.input_root}",
                status_code=403,
            ) from exc
        return candidate

    def _persist(self, plan: dict[str, Any]) -> Path:
        self.state_root.mkdir(parents=True, exist_ok=True)
        try:
            self.state_root.chmod(0o700)
        except OSError:
            pass
        destination = self.state_root / f"{plan['extract_id']}.json"
        temporary = destination.with_suffix(".tmp")
        temporary.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            temporary.chmod(0o600)
        except OSError:
            pass
        temporary.replace(destination)
        return destination

    def extract(self, request: XlsxScriptExtractRequest) -> dict[str, Any]:
        path = self._resolve(request.xlsx)
        worksheets = read_xlsx_text(path, request.max_rows)
        if request.sheet_name:
            worksheets = [sheet for sheet in worksheets if sheet.name == request.sheet_name]
            if not worksheets:
                available = ", ".join(sheet.name for sheet in read_xlsx_text(path, 1))
                raise XlsxScriptError(
                    "XLSX_SHEET_NOT_FOUND",
                    f"Worksheet not found. Available worksheets: {available}",
                )

        plan_rows: list[dict[str, Any]] = []
        skipped_custom = 0
        skipped_non_talking = 0
        sheet_summaries: list[dict[str, Any]] = []
        for sheet in worksheets:
            role = _role_from_sheet_name(sheet.name)
            if not sheet.rows:
                continue
            header_index = next(
                (
                    index
                    for index, row in enumerate(sheet.rows[:20])
                    if _matching_column(row, SCRIPT_ALIASES) is not None
                ),
                None,
            )
            if header_index is None:
                continue
            headers = sheet.rows[header_index]
            script_index = _matching_column(headers, SCRIPT_ALIASES)
            product_index = _matching_column(headers, PRODUCT_ALIASES)
            prompt_index = _matching_column(headers, PROMPT_ALIASES)
            task_index = _matching_column(headers, TASK_TYPE_ALIASES)
            if task_index is None:
                task_index = 0
            extracted_for_sheet = 0
            for excel_row, row in enumerate(sheet.rows[header_index + 1 :], start=header_index + 2):
                task_type = _value(row, task_index)
                normalised_task = _normalise(task_type)
                if "定制" in normalised_task:
                    skipped_custom += 1
                    continue
                if "口播" not in normalised_task:
                    if any(value.strip() for value in row):
                        skipped_non_talking += 1
                    continue
                script = _value(row, script_index)
                if not script:
                    continue
                warnings: list[str] = []
                if not role:
                    warnings.append("missing_ip_role")
                source_row = len(plan_rows) + 1
                plan_rows.append(
                    {
                        "source_row": source_row,
                        "source_excel_row": excel_row,
                        "source_sheet": sheet.name,
                        "source_label": f"{sheet.name}!{excel_row}",
                        "task_type": task_type,
                        "ip_role": role,
                        "product": _value(row, product_index),
                        "script": script,
                        "prompt_hint": _value(row, prompt_index),
                        "assets_hint": [],
                        "generation_settings": {},
                        "source_values": {
                            headers[index] or f"column_{index + 1}": value
                            for index, value in enumerate(row)
                            if value.strip()
                        },
                        "warnings": warnings,
                    }
                )
                extracted_for_sheet += 1
            sheet_summaries.append(
                {"sheet_name": sheet.name, "ip_role": role, "talking_script_rows": extracted_for_sheet}
            )

        if not plan_rows:
            raise XlsxScriptError(
                "XLSX_NO_TALKING_SCRIPTS",
                "No non-empty rows labelled 口播 were found. Rows labelled 定制 are intentionally ignored.",
            )
        roles = sorted({str(row["ip_role"]) for row in plan_rows if row.get("ip_role")})
        extract_id = hashlib.sha256(f"{path}:{time.time_ns()}".encode()).hexdigest()[:24]
        plan: dict[str, Any] = {
            "extract_id": extract_id,
            "review_required": True,
            "source": {
                "type": "xlsx",
                "title": path.stem,
                "sheet_name": request.sheet_name,
                "path": str(path),
                "images_ignored": True,
                "filter": "talking_scripts_only",
            },
            "rows": plan_rows,
            "column_mapping": {
                "task_type": "auto-detected or first column",
                "script": "口播文案/汇总文案/文案/脚本",
                "ip_role": "worksheet name",
            },
            "warnings": [] if roles else ["No celebrity/IP name could be inferred from worksheet names."],
            "sheet_summaries": sheet_summaries,
            "summary": {
                "row_count": len(plan_rows),
                "script_rows": len(plan_rows),
                "rows_with_warnings": sum(1 for row in plan_rows if row["warnings"]),
                "source_type": "xlsx",
                "detected_ip_roles": roles,
                "skipped_custom_rows": skipped_custom,
                "skipped_non_talking_rows": skipped_non_talking,
                "images_ignored": True,
            },
        }
        plan["storage_path"] = str(self._persist(plan))
        return plan

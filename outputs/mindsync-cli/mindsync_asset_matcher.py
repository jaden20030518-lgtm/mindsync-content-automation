"""Match watermarked images embedded in XLSX files to local clean assets."""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import posixpath
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable
from xml.etree import ElementTree


DEFAULT_MATCH_THRESHOLD = 0.86
DEFAULT_MATCH_MARGIN = 0.035
MAX_XLSX_BYTES = 500 * 1024 * 1024
MAX_XLSX_MEDIA_BYTES = 1024 * 1024 * 1024
MAX_IMAGE_BYTES = 100 * 1024 * 1024
MAX_XLSX_IMAGES = 2000
MAX_ASSET_FILES = 20_000
MAX_ARCHIVE_IMAGES = 2000
MAX_ARCHIVE_MEDIA_BYTES = 1024 * 1024 * 1024

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
ARCHIVE_SUFFIXES = {".zip"}
ASSET_ID_SEARCH = re.compile(
    r"(?<![A-Za-z0-9-])asset-[A-Za-z0-9][A-Za-z0-9-]{3,127}(?![A-Za-z0-9-])"
)

REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
DOC_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
SHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
DRAWING_NS = "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
PICTURE_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"


class AssetMatchError(RuntimeError):
    """A bounded, user-safe failure raised by the local matcher."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ImageSignature:
    width: int
    height: int
    perceptual_hash: int
    difference_hash: int
    histogram: tuple[float, ...]


@dataclass(frozen=True)
class EmbeddedImage:
    sheet: str
    person_query: str
    cell: str | None
    media_path: str
    sha256: str
    media_type: str
    signature: ImageSignature


@dataclass(frozen=True)
class CandidateImage:
    source_path: Path
    archive_member: str | None
    sha256: str
    media_type: str
    signature: ImageSignature
    asset_id: str | None


def _pillow_modules() -> tuple[Any, Any, type[Exception]]:
    try:
        from PIL import Image, ImageOps, UnidentifiedImageError
    except ImportError as exc:  # pragma: no cover - exercised before installation only
        raise AssetMatchError(
            "PILLOW_MISSING",
            "XLSX 图片匹配需要 Pillow；请重新安装当前 MindSync CLI 项目依赖。",
        ) from exc
    return Image, ImageOps, UnidentifiedImageError


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _media_type_for_format(value: str | None) -> str:
    return {
        "JPEG": "image/jpeg",
        "PNG": "image/png",
        "WEBP": "image/webp",
        "BMP": "image/bmp",
        "TIFF": "image/tiff",
    }.get((value or "").upper(), "application/octet-stream")


def _extension_for_media_type(media_type: str) -> str:
    return {
        "image/jpeg": ".jpg",
        "image/png": ".png",
        "image/webp": ".webp",
        "image/bmp": ".bmp",
        "image/tiff": ".tiff",
    }.get(media_type, ".img")


def _dct_hash(values: list[int], size: int = 32, low_size: int = 8) -> int:
    coefficients: list[float] = []
    cosine = [
        [math.cos((2 * point + 1) * frequency * math.pi / (2 * size)) for point in range(size)]
        for frequency in range(low_size)
    ]
    for vertical in range(low_size):
        for horizontal in range(low_size):
            total = 0.0
            for row in range(size):
                row_offset = row * size
                vertical_cosine = cosine[vertical][row]
                for column in range(size):
                    total += (
                        values[row_offset + column]
                        * vertical_cosine
                        * cosine[horizontal][column]
                    )
            coefficients.append(total)
    reference = sorted(coefficients[1:])[len(coefficients[1:]) // 2]
    result = 0
    for coefficient in coefficients:
        result = (result << 1) | int(coefficient >= reference)
    return result


def _pixel_values(image: Any) -> list[Any]:
    getter = getattr(image, "get_flattened_data", None)
    return list(getter() if getter is not None else image.getdata())


def _difference_hash(image: Any, Image: Any) -> int:
    resized = image.resize((17, 16), Image.Resampling.LANCZOS)
    values = _pixel_values(resized)
    result = 0
    for row in range(16):
        offset = row * 17
        for column in range(16):
            result = (result << 1) | int(
                values[offset + column] > values[offset + column + 1]
            )
    return result


def image_signature(data: bytes) -> tuple[ImageSignature, str]:
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise AssetMatchError("IMAGE_TOO_LARGE", "图片为空或超过 100MB 限制。")
    Image, ImageOps, UnidentifiedImageError = _pillow_modules()
    try:
        with Image.open(io.BytesIO(data)) as opened:
            media_type = _media_type_for_format(opened.format)
            image = ImageOps.exif_transpose(opened).convert("RGB")
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise AssetMatchError("INVALID_IMAGE", "文件不是受支持的图片。") from exc
    if media_type == "application/octet-stream":
        raise AssetMatchError("INVALID_IMAGE", "图片格式不受支持。")
    width, height = image.size
    if width < 16 or height < 16:
        raise AssetMatchError("IMAGE_TOO_SMALL", "图片尺寸过小，无法可靠匹配。")

    grayscale = image.convert("L").resize((32, 32), Image.Resampling.LANCZOS)
    perceptual_hash = _dct_hash(_pixel_values(grayscale))
    difference_hash = _difference_hash(image.convert("L"), Image)

    histogram_image = image.resize((64, 64), Image.Resampling.BILINEAR)
    histogram_values: list[float] = []
    pixel_count = 64 * 64
    for channel in histogram_image.split():
        raw = channel.histogram()
        for start in range(0, 256, 16):
            histogram_values.append(sum(raw[start : start + 16]) / pixel_count)
    return (
        ImageSignature(
            width=width,
            height=height,
            perceptual_hash=perceptual_hash,
            difference_hash=difference_hash,
            histogram=tuple(histogram_values),
        ),
        media_type,
    )


def _hamming_similarity(first: int, second: int, bits: int) -> float:
    return 1.0 - ((first ^ second).bit_count() / bits)


def compare_signatures(first: ImageSignature, second: ImageSignature) -> dict[str, float]:
    perceptual = _hamming_similarity(first.perceptual_hash, second.perceptual_hash, 64)
    difference = _hamming_similarity(first.difference_hash, second.difference_hash, 256)
    histogram = sum(min(a, b) for a, b in zip(first.histogram, second.histogram)) / 3
    first_ratio = first.width / first.height
    second_ratio = second.width / second.height
    aspect = max(0.0, 1.0 - abs(math.log(first_ratio / second_ratio)) / 0.5)
    score = 0.55 * perceptual + 0.25 * difference + 0.15 * histogram + 0.05 * aspect
    return {
        "score": round(score, 6),
        "perceptual": round(perceptual, 6),
        "difference": round(difference, 6),
        "histogram": round(histogram, 6),
        "aspect": round(aspect, 6),
    }


def person_query_from_sheet_name(sheet_name: str) -> str:
    query = re.sub(
        r"\s*[（(]\s*\d+\s*号?\s*[)）]\s*$",
        "",
        (sheet_name or "").strip(),
    ).strip()
    return query or (sheet_name or "").strip()


def _relationships(archive: zipfile.ZipFile, part: str) -> dict[str, tuple[str, str]]:
    relationships_part = posixpath.join(
        posixpath.dirname(part), "_rels", f"{posixpath.basename(part)}.rels"
    )
    try:
        root = ElementTree.fromstring(archive.read(relationships_part))
    except KeyError:
        return {}
    except ElementTree.ParseError as exc:
        raise AssetMatchError("INVALID_XLSX", "XLSX 关系文件损坏。") from exc
    result: dict[str, tuple[str, str]] = {}
    for relation in root.findall(f"{{{REL_NS}}}Relationship"):
        if relation.attrib.get("TargetMode") == "External":
            continue
        relation_id = relation.attrib.get("Id")
        target = relation.attrib.get("Target")
        relation_type = relation.attrib.get("Type", "")
        if not relation_id or not target:
            continue
        if target.startswith("/"):
            resolved = posixpath.normpath(target.lstrip("/"))
        else:
            resolved = posixpath.normpath(posixpath.join(posixpath.dirname(part), target))
        if resolved.startswith("../") or not resolved.startswith("xl/"):
            continue
        result[relation_id] = (resolved, relation_type)
    return result


def _column_name(index: int) -> str:
    value = index + 1
    result = ""
    while value:
        value, remainder = divmod(value - 1, 26)
        result = chr(65 + remainder) + result
    return result


def _drawing_images(
    archive: zipfile.ZipFile,
    drawing_part: str,
) -> list[tuple[str, str | None]]:
    try:
        root = ElementTree.fromstring(archive.read(drawing_part))
    except (KeyError, ElementTree.ParseError) as exc:
        raise AssetMatchError("INVALID_XLSX", "XLSX 图片锚点文件损坏。") from exc
    relations = _relationships(archive, drawing_part)
    result: list[tuple[str, str | None]] = []
    anchor_names = ("twoCellAnchor", "oneCellAnchor", "absoluteAnchor")
    for anchor_name in anchor_names:
        for anchor in root.findall(f"{{{DRAWING_NS}}}{anchor_name}"):
            blip = anchor.find(f".//{{{PICTURE_NS}}}blip")
            if blip is None:
                continue
            relation_id = blip.attrib.get(f"{{{DOC_REL_NS}}}embed")
            relation = relations.get(relation_id or "")
            if relation is None or not relation[1].endswith("/image"):
                continue
            cell = None
            start = anchor.find(f"{{{DRAWING_NS}}}from")
            if start is not None:
                row_node = start.find(f"{{{DRAWING_NS}}}row")
                column_node = start.find(f"{{{DRAWING_NS}}}col")
                if row_node is not None and column_node is not None:
                    try:
                        cell = f"{_column_name(int(column_node.text or '0'))}{int(row_node.text or '0') + 1}"
                    except ValueError:
                        cell = None
            result.append((relation[0], cell))
    return result


def extract_xlsx_images(xlsx_path: Path) -> list[EmbeddedImage]:
    xlsx_path = xlsx_path.expanduser().resolve()
    if not xlsx_path.is_file() or xlsx_path.suffix.lower() != ".xlsx":
        raise AssetMatchError("INVALID_XLSX", "请输入存在的 .xlsx 文件。")
    if xlsx_path.stat().st_size > MAX_XLSX_BYTES:
        raise AssetMatchError("XLSX_TOO_LARGE", "XLSX 超过 500MB 限制。")
    try:
        archive = zipfile.ZipFile(xlsx_path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise AssetMatchError("INVALID_XLSX", "文件不是有效的 XLSX。") from exc

    with archive:
        try:
            workbook_root = ElementTree.fromstring(archive.read("xl/workbook.xml"))
        except (KeyError, ElementTree.ParseError) as exc:
            raise AssetMatchError("INVALID_XLSX", "XLSX 缺少有效工作簿结构。") from exc
        workbook_relations = _relationships(archive, "xl/workbook.xml")
        selected: list[tuple[str, str, str | None]] = []
        for sheet in workbook_root.findall(f".//{{{SHEET_NS}}}sheet"):
            sheet_name = sheet.attrib.get("name", "")
            relation_id = sheet.attrib.get(f"{{{DOC_REL_NS}}}id")
            relation = workbook_relations.get(relation_id or "")
            if relation is None:
                continue
            sheet_part = relation[0]
            for _, (target, relation_type) in _relationships(archive, sheet_part).items():
                if not relation_type.endswith("/drawing"):
                    continue
                for media_path, cell in _drawing_images(archive, target):
                    selected.append((sheet_name, media_path, cell))
        if len(selected) > MAX_XLSX_IMAGES:
            raise AssetMatchError("TOO_MANY_IMAGES", "XLSX 嵌入图片超过 2000 张限制。")

        selected_sizes = []
        for _, media_path, _ in selected:
            try:
                selected_sizes.append(archive.getinfo(media_path).file_size)
            except KeyError as exc:
                raise AssetMatchError("INVALID_XLSX", "XLSX 引用的嵌入图片不存在。") from exc
        if any(size > MAX_IMAGE_BYTES for size in selected_sizes):
            raise AssetMatchError("IMAGE_TOO_LARGE", "XLSX 中有图片超过 100MB 限制。")
        if sum(selected_sizes) > MAX_XLSX_MEDIA_BYTES:
            raise AssetMatchError("XLSX_MEDIA_TOO_LARGE", "XLSX 嵌入图片总量超过 1GB 限制。")

        images: list[EmbeddedImage] = []
        for sheet_name, media_path, cell in selected:
            data = archive.read(media_path)
            signature, media_type = image_signature(data)
            images.append(
                EmbeddedImage(
                    sheet=sheet_name,
                    person_query=person_query_from_sheet_name(sheet_name),
                    cell=cell,
                    media_path=media_path,
                    sha256=_sha256(data),
                    media_type=media_type,
                    signature=signature,
                )
            )
        return images


def _asset_id_for_candidate(source_path: Path, member: str | None) -> str | None:
    downloaded_prefix = source_path.name.split("--", 1)[0]
    if ASSET_ID_SEARCH.fullmatch(downloaded_prefix):
        return downloaded_prefix
    match = ASSET_ID_SEARCH.search(f"{source_path.name} {member or ''}")
    return match.group(0) if match else None


def _candidate_from_data(
    source_path: Path,
    archive_member: str | None,
    data: bytes,
) -> CandidateImage:
    signature, media_type = image_signature(data)
    return CandidateImage(
        source_path=source_path,
        archive_member=archive_member,
        sha256=_sha256(data),
        media_type=media_type,
        signature=signature,
        asset_id=_asset_id_for_candidate(source_path, archive_member),
    )


def _archive_candidates(path: Path) -> Iterable[CandidateImage]:
    try:
        archive = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile):
        return
    with archive:
        members = [
            member
            for member in archive.infolist()
            if not member.is_dir() and Path(member.filename).suffix.lower() in IMAGE_SUFFIXES
        ]
        if len(members) > MAX_ARCHIVE_IMAGES:
            raise AssetMatchError(
                "ASSET_ARCHIVE_TOO_LARGE",
                f"资产压缩包图片超过 {MAX_ARCHIVE_IMAGES} 张限制：{path.name}",
            )
        if any(member.file_size > MAX_IMAGE_BYTES for member in members):
            raise AssetMatchError(
                "ASSET_IMAGE_TOO_LARGE", f"资产压缩包中有图片超过 100MB：{path.name}"
            )
        if sum(member.file_size for member in members) > MAX_ARCHIVE_MEDIA_BYTES:
            raise AssetMatchError(
                "ASSET_ARCHIVE_TOO_LARGE", f"资产压缩包图片总量超过 1GB：{path.name}"
            )
        for member in members:
            try:
                yield _candidate_from_data(path, member.filename, archive.read(member))
            except AssetMatchError as exc:
                if exc.code in {"INVALID_IMAGE", "IMAGE_TOO_SMALL"}:
                    continue
                raise


def collect_candidate_images(asset_root: Path) -> list[CandidateImage]:
    asset_root = asset_root.expanduser().resolve()
    asset_root.mkdir(parents=True, exist_ok=True)
    files = []
    for path in asset_root.rglob("*"):
        if not path.is_file() or path.name.startswith("."):
            continue
        try:
            resolved_path = path.resolve()
            resolved_path.relative_to(asset_root)
        except ValueError:
            # Do not let a symlinked asset escape the configured root.
            continue
        relative_parts = path.relative_to(asset_root).parts
        if "xlsx-matches" in relative_parts:
            continue
        files.append(path)
        if len(files) > MAX_ASSET_FILES:
            raise AssetMatchError(
                "TOO_MANY_ASSETS", f"资产目录文件超过 {MAX_ASSET_FILES} 个限制。"
            )

    candidates_by_hash: dict[str, CandidateImage] = {}
    for path in sorted(files):
        suffix = path.suffix.lower()
        if suffix in IMAGE_SUFFIXES:
            if path.stat().st_size > MAX_IMAGE_BYTES:
                continue
            try:
                candidate = _candidate_from_data(path, None, path.read_bytes())
            except AssetMatchError as exc:
                if exc.code in {"INVALID_IMAGE", "IMAGE_TOO_SMALL"}:
                    continue
                raise
            candidates_by_hash.setdefault(candidate.sha256, candidate)
        elif suffix in ARCHIVE_SUFFIXES:
            for candidate in _archive_candidates(path):
                candidates_by_hash.setdefault(candidate.sha256, candidate)
    return list(candidates_by_hash.values())


def _read_candidate(candidate: CandidateImage) -> bytes:
    if candidate.archive_member is None:
        data = candidate.source_path.read_bytes()
    else:
        try:
            with zipfile.ZipFile(candidate.source_path) as archive:
                info = archive.getinfo(candidate.archive_member)
                if info.file_size > MAX_IMAGE_BYTES:
                    raise AssetMatchError("ASSET_IMAGE_TOO_LARGE", "匹配资产图片超过 100MB。")
                data = archive.read(info)
        except (OSError, KeyError, zipfile.BadZipFile) as exc:
            raise AssetMatchError("ASSET_READ_FAILED", "无法重新读取匹配到的资产图片。") from exc
    if _sha256(data) != candidate.sha256:
        raise AssetMatchError("ASSET_CHANGED", "匹配期间资产文件发生变化，已停止输出。")
    return data


def _safe_component(value: str, fallback: str) -> str:
    result = re.sub(r"[\\/:*?\"<>|\x00-\x1f\x7f]", "_", value).strip(" ._")
    return (result or fallback)[:100]


def _candidate_report(candidate: CandidateImage, asset_root: Path) -> dict[str, Any]:
    try:
        source = str(candidate.source_path.relative_to(asset_root))
    except ValueError:
        source = candidate.source_path.name
    return {
        "source": source,
        "archive_member": candidate.archive_member,
        "asset_id": candidate.asset_id,
        "sha256": candidate.sha256,
        "width": candidate.signature.width,
        "height": candidate.signature.height,
        "media_type": candidate.media_type,
    }


def _write_matched_image(
    candidate: CandidateImage,
    *,
    destination: Path,
    force: bool,
) -> tuple[Path, bool]:
    data = _read_candidate(candidate)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        if destination.is_file() and hashlib.sha256(destination.read_bytes()).hexdigest() == candidate.sha256:
            return destination, True
        if not force:
            raise AssetMatchError(
                "OUTPUT_EXISTS", f"匹配结果已存在且内容不同：{destination.name}"
            )
    temporary = destination.parent / f".{destination.name}.{os.getpid()}.part"
    try:
        temporary.write_bytes(data)
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)
    return destination, False


def match_xlsx_to_assets(
    xlsx_path: Path,
    *,
    asset_root: Path,
    threshold: float = DEFAULT_MATCH_THRESHOLD,
    margin: float = DEFAULT_MATCH_MARGIN,
    force: bool = False,
) -> dict[str, Any]:
    if not 0.5 <= threshold <= 1.0:
        raise AssetMatchError("INVALID_THRESHOLD", "threshold 必须在 0.5 到 1.0 之间。")
    if not 0.0 <= margin <= 0.25:
        raise AssetMatchError("INVALID_MARGIN", "margin 必须在 0 到 0.25 之间。")
    xlsx_path = xlsx_path.expanduser().resolve()
    asset_root = asset_root.expanduser().resolve()
    embedded = extract_xlsx_images(xlsx_path)
    candidates = collect_candidate_images(asset_root)
    workbook_digest = hashlib.sha256(xlsx_path.read_bytes()).hexdigest()
    result_dir = asset_root / "xlsx-matches" / (
        f"{_safe_component(xlsx_path.stem, 'workbook')}--{workbook_digest[:12]}"
    )
    matched_dir = result_dir / "matched"

    matches: list[dict[str, Any]] = []
    matched_count = 0
    for image_index, image in enumerate(embedded, start=1):
        ranked: list[tuple[dict[str, float], CandidateImage]] = []
        for candidate in candidates:
            score = compare_signatures(image.signature, candidate.signature)
            ranked.append((score, candidate))
        ranked.sort(key=lambda item: item[0]["score"], reverse=True)
        best_score = ranked[0][0]["score"] if ranked else 0.0
        second_score = ranked[1][0]["score"] if len(ranked) > 1 else 0.0
        exact = bool(ranked and ranked[0][1].sha256 == image.sha256)
        accepted = bool(
            ranked
            and (exact or best_score >= threshold)
            and (exact or len(ranked) == 1 or best_score - second_score >= margin)
        )
        output_path = None
        reused = False
        if accepted:
            best_candidate = ranked[0][1]
            extension = _extension_for_media_type(best_candidate.media_type)
            filename = (
                f"{image_index:03d}--{_safe_component(image.sheet, 'sheet')}--"
                f"{_safe_component(image.cell or 'image', 'image')}{extension}"
            )
            output, reused = _write_matched_image(
                best_candidate,
                destination=matched_dir / filename,
                force=force,
            )
            output_path = str(output)
            matched_count += 1

        candidates_report = []
        for score, candidate in ranked[:3]:
            item = _candidate_report(candidate, asset_root)
            item["similarity"] = score
            candidates_report.append(item)
        matches.append(
            {
                "sheet": image.sheet,
                "person_query": image.person_query,
                "cell": image.cell,
                "media_path": image.media_path,
                "watermarked_sha256": image.sha256,
                "width": image.signature.width,
                "height": image.signature.height,
                "status": "matched" if accepted else "unmatched",
                "best_score": best_score,
                "runner_up_score": second_score if len(ranked) > 1 else None,
                "output_path": output_path,
                "reused": reused if accepted else False,
                "candidates": candidates_report,
            }
        )

    unmatched_queries = sorted(
        {
            item["person_query"]
            for item in matches
            if item["status"] == "unmatched" and item["person_query"]
        }
    )
    if not embedded:
        status = "no_images"
    elif matched_count == len(embedded):
        status = "matched"
    elif matched_count:
        status = "partial"
    else:
        status = "no_match"
    report: dict[str, Any] = {
        "status": status,
        "xlsx_path": str(xlsx_path),
        "xlsx_sha256": workbook_digest,
        "asset_root": str(asset_root),
        "result_dir": str(result_dir),
        "threshold": threshold,
        "margin": margin,
        "embedded_images": len(embedded),
        "candidate_images": len(candidates),
        "matched_images": matched_count,
        "unmatched_images": len(embedded) - matched_count,
        "unmatched_queries": unmatched_queries,
        "matches": matches,
    }
    result_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = result_dir / "manifest.json"
    temporary_manifest = result_dir / f".manifest.{os.getpid()}.part"
    try:
        temporary_manifest.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        temporary_manifest.replace(manifest_path)
    finally:
        temporary_manifest.unlink(missing_ok=True)
    report["manifest_path"] = str(manifest_path)
    return report

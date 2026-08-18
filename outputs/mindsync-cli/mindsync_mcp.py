#!/usr/bin/env python3
"""Small, defensive stdio MCP server for the MindSync CLI adapter.

The transport deliberately stays on the Python standard library.  Playwright
is imported lazily by :mod:`mindsync_cli`, so protocol discovery remains useful
even on a machine which has not installed the browser runtime yet.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
from argparse import Namespace
from typing import Any, BinaryIO, Iterator
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

import mindsync_cli


SERVER_NAME = "mindsync-video"
SERVER_VERSION = getattr(mindsync_cli, "__version__", "0.4.0")
PROTOCOL_VERSION = "2024-11-05"
DEFAULT_WAIT_SECONDS = 5
MAX_WAIT_SECONDS = 45
MAX_FRAME_BYTES = 2 * 1024 * 1024
MAX_ASSETS = 20
MAX_PROMPT_LENGTH = 20_000
DEFAULT_PROFILE = str(
    mindsync_cli.default_profile_path()
    if hasattr(mindsync_cli, "default_profile_path")
    else "~/.mindsync-profile"
)
DEFAULT_BRIDGE_URL = "http://127.0.0.1:8787"
BRIDGE_TIMEOUT_SECONDS = 30


class InvalidParams(ValueError):
    """A safe, non-sensitive validation error for JSON-RPC -32602."""


class _ParseFailure:
    __slots__ = ("message",)

    def __init__(self, message: str = "Parse error") -> None:
        self.message = message


def _schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        result["required"] = required
    return result


def _annotation(
    *,
    read_only: bool,
    destructive: bool,
    idempotent: bool,
    open_world: bool = True,
) -> dict[str, bool]:
    # Tool annotations are descriptive hints; the runtime still enforces all
    # safety checks and must not rely on an MCP client honoring these values.
    return {
        "readOnlyHint": read_only,
        "destructiveHint": destructive,
        "idempotentHint": idempotent,
        "openWorldHint": open_world,
    }


def _output_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "schema": {"type": "integer", "const": 1},
            "ok": {"type": "boolean"},
            "data": {"type": ["object", "null"]},
            "error": {"type": ["object", "null"]},
        },
        "required": ["schema", "ok"],
        "additionalProperties": True,
    }


COMMON = {
    "profile": {
        "type": "string",
        "minLength": 1,
        "description": "专用 Playwright 登录目录；不要使用日常 Chrome 配置目录。",
        "default": DEFAULT_PROFILE,
    },
    "timeout_ms": {
        "type": "integer",
        "minimum": 1000,
        "maximum": 120000,
        "default": 20000,
    },
    "headless": {
        "type": "boolean",
        "default": False,
        "description": "后台运行；遇到登录风控时改为 false。",
    },
}

_VIDEO_RATIO = {
    "type": "string",
    "enum": ["9:16", "3:4", "1:1", "4:3", "16:9", "21:9"],
    "default": getattr(mindsync_cli, "DEFAULT_VIDEO_RATIO", "9:16"),
}
_VIDEO_DURATION = {
    "type": "integer",
    "minimum": min(getattr(mindsync_cli, "VIDEO_DURATIONS", (4,))),
    "maximum": max(getattr(mindsync_cli, "VIDEO_DURATIONS", (15,))),
    "default": getattr(mindsync_cli, "DEFAULT_VIDEO_DURATION", 4),
}
_VIDEO_COUNT = {
    "type": "integer",
    "minimum": min(getattr(mindsync_cli, "VIDEO_COUNTS", (1,))),
    "maximum": max(getattr(mindsync_cli, "VIDEO_COUNTS", (5,))),
    "default": getattr(mindsync_cli, "DEFAULT_VIDEO_COUNT", 1),
}
_IMAGE_COUNT = {
    "type": "integer",
    "minimum": min(getattr(mindsync_cli, "IMAGE_COUNTS", (1,))),
    "maximum": max(getattr(mindsync_cli, "IMAGE_COUNTS", (10,))),
    "default": getattr(mindsync_cli, "DEFAULT_IMAGE_COUNT", 1),
}
_ASSETS = {
    "type": "array",
    "items": {"type": "string", "minLength": 1},
    "maxItems": MAX_ASSETS,
    "default": [],
}
_PROMPT = {"type": "string", "minLength": 1, "maxLength": MAX_PROMPT_LENGTH}
_IP_ROLE = {
    "type": "string",
    "minLength": 1,
    "maxLength": 80,
    "description": "IP 角色名，用于本机交付副本命名，例如 李诞。",
}
_BRAND = {
    "type": "string",
    "minLength": 1,
    "maxLength": 80,
    "description": "品牌名，用于下载后自动命名，例如 燕之坊。",
}
_NAMING_NUMBER = {"type": "integer", "minimum": 1, "maximum": 9999}
_WAIT = {"type": "integer", "minimum": 1, "maximum": MAX_WAIT_SECONDS, "default": DEFAULT_WAIT_SECONDS}
_CONFIRM = {
    "type": "boolean",
    "description": "明确确认上传/提交可能产生的外部副作用和额度消耗。",
    "default": False,
}

BATCH_ITEM = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "maxLength": 200},
        "prompt": _PROMPT,
        "duration_seconds": _VIDEO_DURATION,
        "count": _VIDEO_COUNT,
    },
    "required": ["prompt", "duration_seconds"],
    "additionalProperties": False,
}
BATCH_PREPARE = {
    "ip_role": _IP_ROLE,
    "brand": _BRAND,
    "talking_head_number": {
        **_NAMING_NUMBER,
        "description": "口播编号；段落序号由批次条目顺序自动生成。",
    },
    "generation_attempt": {
        **_NAMING_NUMBER,
        "default": 1,
        "description": "该批内容的生成次数。",
    },
    "asset": {**_ASSETS, "maxItems": 10},
    "asset_strategy": {
        "type": "string",
        "enum": ["manual", "none"],
        "default": "manual",
    },
    "ratio": _VIDEO_RATIO,
    "model": {"type": "string", "minLength": 1, "default": mindsync_cli.DEFAULT_MODEL},
    "reference_mode": {
        "type": "string",
        "minLength": 1,
        "default": mindsync_cli.DEFAULT_REFERENCE_MODE,
    },
    "resolution": {
        "type": "string",
        "enum": ["480p", "720p"],
        "default": mindsync_cli.DEFAULT_RESOLUTION,
    },
    "mute": {"type": ["boolean", "null"], "default": None},
    "items": {"type": "array", "items": BATCH_ITEM, "minItems": 1, "maxItems": 50},
    "idempotency_key": {
        "type": "string",
        "minLength": 1,
        "maxLength": 200,
        "pattern": r"[A-Za-z0-9._:-]+",
        "description": "调用方生成的稳定审核计划标识；重试同一份计划必须复用它。",
    },
}
BATCH_SUBMIT = {
    "batch_id": {"type": "string", "pattern": r"[0-9a-f]{32}"},
    "confirm": _CONFIRM,
}
BATCH_STAGE = {
    "batch_id": {"type": "string", "pattern": r"[0-9a-f]{32}"},
    "allow_upload": {
        "type": "boolean",
        "description": "明确允许把本地参考素材上传到 MindSync 预览页；不会点击生成。",
        "default": False,
    },
}
BATCH_STATUS = {
    "batch_id": {"type": "string", "pattern": r"[0-9a-f]{32}"},
}
REFERENCE_ASSETS = {
    "type": "object",
    "properties": {
        "base_image": {"type": "string", "minLength": 1, "maxLength": 2000},
        "face_image": {"type": ["string", "null"], "maxLength": 2000},
        "motion_video": {"type": ["string", "null"], "maxLength": 2000},
        "voice_audio": {"type": "string", "minLength": 1, "maxLength": 2000},
    },
    "required": ["base_image", "voice_audio"],
    "additionalProperties": False,
}
CELEBRITY_REFERENCE = {
    "type": "object",
    "properties": {
        "celebrity": _IP_ROLE,
        "reference_mode": {
            "type": ["string", "null"],
            "enum": ["image", "video", "none", None],
        },
        "reference_assets": REFERENCE_ASSETS,
    },
    "required": ["celebrity"],
    "additionalProperties": False,
}
SCRIPT_COMPILE = {
    "script": {"type": "string", "minLength": 1, "maxLength": 50000},
    "celebrity": _IP_ROLE,
    "ip_style": {
        "type": "string",
        "minLength": 1,
        "maxLength": 500,
        "default": "热情自然、有交流感，语气积极，重点词清晰有力，节奏随内容自然增强",
        "description": "可选的单次表演覆盖；默认对所有IP统一使用热情自然、有交流感的口播状态，不按IP姓名预设限制。",
    },
    "speech_rate": {
        "type": "number",
        "minimum": 1.0,
        "maximum": 20.0,
        "default": 6.0,
        "description": "有效发音单位/秒；只用于时长计算。",
    },
    "reference_mode": {
        "type": ["string", "null"],
        "enum": ["image", "video", "none", None],
        "description": "任务级人物参考模式；可覆盖 celebrity_default，最终不得为空。",
    },
    "reference_assets": {**REFERENCE_ASSETS, "type": ["object", "null"]},
    "celebrity_default": {**CELEBRITY_REFERENCE, "type": ["object", "null"]},
    "model": {"type": "string", "minLength": 1, "default": mindsync_cli.DEFAULT_MODEL},
    "duration_seconds": {"type": ["integer", "null"], "minimum": 5, "maximum": 15},
    "prompt_hint": {"type": "string", "maxLength": 5000, "default": ""},
    "pronunciation_replacements": {
        "type": "object",
        "default": {},
        "maxProperties": 50,
        "additionalProperties": {"type": "string", "minLength": 1, "maxLength": 100},
        "description": "用户明确批准的原文写法到实际发音稿替换，例如 B10→B幺零；只改变引号内发音稿，原文仍逐字校验。",
    },
}
COMPILATION_STATUS = {
    "compilation_id": {"type": "string", "pattern": r"[0-9a-f]{24}"},
}


def _tool(
    name: str,
    description: str,
    properties: dict[str, Any],
    *,
    required: list[str] | None = None,
    annotation: dict[str, bool],
) -> dict[str, Any]:
    return {
        "name": name,
        "title": name.replace("_", " ").title(),
        "description": description,
        "inputSchema": _schema(properties, required),
        "outputSchema": _output_schema(),
        "annotations": annotation,
    }


VIDEO_PREPARE = {
    **COMMON,
    "prompt": _PROMPT,
    "ip_role": _IP_ROLE,
    "asset": _ASSETS,
    "allow_upload": {"type": "boolean", "default": False},
    "ratio": _VIDEO_RATIO,
    "model": {"type": "string", "minLength": 1, "default": mindsync_cli.DEFAULT_MODEL},
    "reference_mode": {
        "type": "string",
        "minLength": 1,
        "default": mindsync_cli.DEFAULT_REFERENCE_MODE,
    },
    "resolution": {
        "type": "string",
        "enum": ["480p", "720p"],
        "default": mindsync_cli.DEFAULT_RESOLUTION,
    },
    "mute": {"type": ["boolean", "null"], "default": None},
    "duration_seconds": _VIDEO_DURATION,
    "count": _VIDEO_COUNT,
    "preview_out": {"type": "string", "minLength": 1, "maxLength": 4096},
}
IMAGE_PREPARE = {
    **COMMON,
    "prompt": _PROMPT,
    "asset": _ASSETS,
    "allow_upload": {"type": "boolean", "default": False},
    "model": {"type": "string", "minLength": 1, "default": mindsync_cli.DEFAULT_IMAGE_MODEL},
    "ratio": {
        "type": "string",
        "enum": list(mindsync_cli.IMAGE_RATIOS),
        "default": mindsync_cli.DEFAULT_IMAGE_RATIO,
    },
    "resolution": {
        "type": "string",
        "enum": list(mindsync_cli.IMAGE_RESOLUTIONS),
        "default": mindsync_cli.DEFAULT_IMAGE_RESOLUTION,
    },
    "count": _IMAGE_COUNT,
}
DOWNLOAD = {
    **COMMON,
    "out": {"type": "string", "minLength": 1, "maxLength": 4096},
    "task_id": {"type": "string", "minLength": 1, "maxLength": 256},
    "force": {"type": "boolean", "default": False},
}
STATUS = {
    **COMMON,
    "task_id": {"type": "string", "minLength": 1, "maxLength": 256},
}
PERSON_ASSET_LIST = {
    **COMMON,
    "query": {"type": "string", "maxLength": 256, "default": ""},
    "limit": {
        "type": "integer",
        "minimum": 1,
        "maximum": mindsync_cli.MAX_PERSON_ASSET_LIMIT,
        "default": mindsync_cli.DEFAULT_PERSON_ASSET_LIMIT,
    },
}
PERSON_ASSET_DOWNLOAD = {
    **COMMON,
    "asset_id": {
        "type": "string",
        "minLength": 8,
        "maxLength": 134,
        "pattern": r"^asset-[A-Za-z0-9][A-Za-z0-9-]{3,127}$",
        "description": "MindSync 人物资产 ID，例如 asset-20260715130433-vswhm。",
    },
    "force": {"type": "boolean", "default": False},
}
XLSX_ASSET_MATCH = {
    **COMMON,
    "xlsx": {
        "type": "string",
        "minLength": 1,
        "maxLength": 4096,
        "description": (
            "待处理 XLSX；MCP 只允许读取 work/mindsync-canvas/input（或 "
            "MINDSYNC_XLSX_INPUT_ROOT）下的文件。"
        ),
    },
    "fetch_assets": {
        "type": "boolean",
        "default": False,
        "description": "本地候选不足时，按工作表人物名从 MindSync 下载候选资产。",
    },
    "fetch_limit": {"type": "integer", "minimum": 1, "maximum": 10, "default": 3},
    "threshold": {
        "type": "number",
        "minimum": 0.5,
        "maximum": 1.0,
        "default": mindsync_cli.mindsync_asset_matcher.DEFAULT_MATCH_THRESHOLD,
    },
    "margin": {
        "type": "number",
        "minimum": 0.0,
        "maximum": 0.25,
        "default": mindsync_cli.mindsync_asset_matcher.DEFAULT_MATCH_MARGIN,
    },
    "force": {"type": "boolean", "default": False},
}
BENCHMARK_RECENT = {
    **COMMON,
    "limit": {
        "type": "integer",
        "minimum": 1,
        "maximum": mindsync_cli.MAX_BENCHMARK_LIMIT,
        "default": mindsync_cli.DEFAULT_BENCHMARK_LIMIT,
    },
}
SUBTITLE_PREPARE = {
    **COMMON,
    "video": {
        "type": "string",
        "minLength": 1,
        "maxLength": 4096,
        "description": "本地 MP4/MOV；500MB 内且时长不超过 30 秒。",
    },
}
SUBTITLE_SUBMIT = {
    **SUBTITLE_PREPARE,
    "allow_upload": {
        "type": "boolean",
        "description": "明确允许把该本地视频上传到 MindSync。",
        "default": False,
    },
    "confirm": _CONFIRM,
    "wait_seconds": _WAIT,
}
SUBTITLE_STATUS = {
    **COMMON,
    "task_id": {"type": "string", "minLength": 1, "maxLength": 256},
    "result_fingerprint": {"type": "string", "minLength": 1, "maxLength": 64},
}
SUBTITLE_DOWNLOAD = {
    **SUBTITLE_STATUS,
    "out": {"type": "string", "minLength": 1, "maxLength": 4096},
    "force": {"type": "boolean", "default": False},
}

TOOLS: list[dict[str, Any]] = [
    _tool(
        "doctor",
        "只读检查 MindSync 登录态、视频生成页面和控件；不会上传、发送或下载。",
        COMMON,
        annotation=_annotation(read_only=True, destructive=False, idempotent=True),
    ),
    _tool(
        "doctor_image",
        "只读检查 MindSync 登录态、图片生成页面和控件；不会上传、发送或下载。",
        COMMON,
        annotation=_annotation(read_only=True, destructive=False, idempotent=True),
    ),
    _tool(
        "doctor_remove_subtitles",
        "只读检查 MindSync 去字幕页面、上传限制和历史记录；不会上传或创建任务。",
        COMMON,
        annotation=_annotation(read_only=True, destructive=False, idempotent=True),
    ),
    _tool(
        "prepare_remove_subtitles",
        "在本地校验 MP4/MOV 的格式、大小和时长；不会打开网页或上传视频。",
        SUBTITLE_PREPARE,
        required=["video"],
        annotation=_annotation(read_only=True, destructive=False, idempotent=True, open_world=False),
    ),
    _tool(
        "remove_subtitles",
        "上传一个 500MB 内、30 秒内的 MP4/MOV 并创建去字幕任务；必须同时传 allow_upload=true 和 confirm=true，提交状态未知时绝不重试。",
        SUBTITLE_SUBMIT,
        required=["video", "allow_upload", "confirm"],
        annotation=_annotation(read_only=False, destructive=True, idempotent=False),
    ),
    _tool(
        "status_latest_remove_subtitles",
        "读取去字幕历史任务状态；可用任务 ID 或稳定结果指纹精确绑定，不会上传或下载。",
        SUBTITLE_STATUS,
        annotation=_annotation(read_only=True, destructive=False, idempotent=True),
    ),
    _tool(
        "download_latest_remove_subtitles",
        "下载已完成的去字幕视频到本地；不会创建新的处理任务。",
        SUBTITLE_DOWNLOAD,
        required=["out"],
        annotation=_annotation(read_only=False, destructive=True, idempotent=False),
    ),
    _tool(
        "list_person_assets",
        "只读列出或搜索当前 MindSync 账号的人物资产库，返回 asset ID 和页面标签；不会下载或提交生成。",
        PERSON_ASSET_LIST,
        annotation=_annotation(read_only=True, destructive=False, idempotent=True),
    ),
    _tool(
        "download_person_asset",
        "按 asset ID 将人物资产下载到受限的 outputs/mindsync-assets 目录；不会生成内容或消耗生成额度，默认不覆盖同名文件。",
        PERSON_ASSET_DOWNLOAD,
        required=["asset_id"],
        annotation=_annotation(read_only=False, destructive=False, idempotent=False),
    ),
    _tool(
        "match_xlsx_person_assets",
        (
            "提取 XLSX 中的水印人物图，与 outputs/mindsync-assets 下的图片或 ZIP 资产包做感知相似度匹配，"
            "高置信度时输出无水印图片，低置信度时只返回前三候选；fetch_assets=true 时会从 MindSync 下载候选资产。"
        ),
        XLSX_ASSET_MATCH,
        required=["xlsx"],
        annotation=_annotation(read_only=False, destructive=False, idempotent=False),
    ),
    _tool(
        "benchmark_recent_downloads",
        (
            "下载默认 MindSync profile 中最近已完成的指定数量视频和图片，复用一个浏览器会话并返回每个文件的大小、"
            "下载就绪时间、写盘时间、吞吐和失败原因；不会创建生成任务。"
        ),
        BENCHMARK_RECENT,
        annotation=_annotation(read_only=False, destructive=False, idempotent=False),
    ),
    _tool(
        "prepare_video",
        "填写并校验视频生成参数，可保存审核截图，但不会点击发送。提供素材时必须显式 allow_upload=true，因为页面可能立即上传素材。",
        VIDEO_PREPARE,
        required=["prompt"],
        annotation=_annotation(read_only=False, destructive=False, idempotent=False),
    ),
    _tool(
        "generate_video",
        "提交 MindSync 视频生成任务并轮询页面结果。此工具可能消耗额度、上传素材并创建外部任务；必须传 confirm=true，等待上限为 45 秒且不会自动重试。",
        {**VIDEO_PREPARE, "confirm": _CONFIRM, "wait_seconds": _WAIT},
        required=["prompt", "confirm"],
        annotation=_annotation(read_only=False, destructive=True, idempotent=False),
    ),
    _tool(
        "prepare_video_batch",
        "把视频批量计划写入本机 Bridge；不会打开网页、上传素材或消耗额度。返回 batch_id 后先调用 stage_video_batch 生成真实面板预览。",
        BATCH_PREPARE,
        required=["ip_role", "items", "idempotency_key"],
        annotation=_annotation(read_only=False, destructive=False, idempotent=True, open_world=False),
    ),
    _tool(
        "stage_video_batch",
        "在 Bridge 常驻浏览器中上传首段参考素材、绑定提示词并生成局部面板截图；不会点击生成或消耗生成额度。必须传 allow_upload=true。",
        BATCH_STAGE,
        required=["batch_id", "allow_upload"],
        annotation=_annotation(read_only=False, destructive=False, idempotent=True),
    ),
    _tool(
        "cancel_video_batch_stage",
        "取消当前批次的待审核预览并释放单账号队列；浏览器保持常驻以便下一次快速预览，不会删除批次。",
        BATCH_STATUS,
        required=["batch_id"],
        annotation=_annotation(read_only=False, destructive=False, idempotent=True, open_world=False),
    ),
    _tool(
        "submit_video_batch",
        "提交已经审核的 Bridge 视频批次并立即返回 submitting。必须传 batch_id 和 confirm=true；同一 batch_id 重放只返回当前状态，不会重复提交。只在首条上传参考素材，后续条目复用素材，任一条状态未知即停止。",
        BATCH_SUBMIT,
        required=["batch_id", "confirm"],
        annotation=_annotation(read_only=False, destructive=True, idempotent=True),
    ),
    _tool(
        "get_video_batch",
        "读取 Bridge 批次状态以及每条视频的远端任务、下载链接和失败原因；不会打开网页或创建任务。",
        BATCH_STATUS,
        required=["batch_id"],
        annotation=_annotation(read_only=True, destructive=False, idempotent=True, open_world=False),
    ),
    _tool(
        "compile_script_prompts",
        (
            "调用本机 Bridge 的结构化语义编译器，把原始口播脚本生成待审核的 Seedance 分段提示词。"
            "必须为每个任务配置 image/video/none 参考模式；只写本地审核稿，不上传 MindSync 或创建生成任务。"
        ),
        SCRIPT_COMPILE,
        required=["script", "celebrity"],
        annotation=_annotation(read_only=False, destructive=False, idempotent=False),
    ),
    _tool(
        "get_script_compilation",
        "读取已保存的脚本编译审核稿；不会调用模型、上传素材或创建 MindSync 任务。",
        COMPILATION_STATUS,
        required=["compilation_id"],
        annotation=_annotation(read_only=True, destructive=False, idempotent=True, open_world=False),
    ),
    _tool(
        "download_latest_video",
        "下载历史记录中的最新成片到本地；不会创建生成任务。",
        DOWNLOAD,
        required=["out"],
        annotation=_annotation(read_only=False, destructive=True, idempotent=False, open_world=True),
    ),
    _tool(
        "status_latest_video",
        "读取视频历史中的最新任务状态；不会创建任务、上传素材或下载文件。",
        STATUS,
        annotation=_annotation(read_only=True, destructive=False, idempotent=True),
    ),
    _tool(
        "prepare_image",
        "填写并校验图片生成参数，但不会点击发送。提供参考素材时必须显式 allow_upload=true，因为页面可能立即上传素材。",
        IMAGE_PREPARE,
        required=["prompt"],
        annotation=_annotation(read_only=False, destructive=False, idempotent=False),
    ),
    _tool(
        "generate_image",
        "提交 MindSync 图片生成任务并轮询页面结果。此工具可能消耗额度、上传素材并创建外部任务；必须传 confirm=true，等待上限为 45 秒且不会自动重试。",
        {**IMAGE_PREPARE, "confirm": _CONFIRM, "wait_seconds": _WAIT},
        required=["prompt", "confirm"],
        annotation=_annotation(read_only=False, destructive=True, idempotent=False),
    ),
    _tool(
        "download_latest_image",
        "下载图片生成历史中的最新已完成图片到本地；不会创建生成任务。",
        DOWNLOAD,
        required=["out"],
        annotation=_annotation(read_only=False, destructive=True, idempotent=False, open_world=True),
    ),
    _tool(
        "status_latest_image",
        "读取图片历史中的最新任务状态；不会创建任务、上传素材或下载文件。",
        STATUS,
        annotation=_annotation(read_only=True, destructive=False, idempotent=True),
    ),
]

_TOOLS_BY_NAME = {tool["name"]: tool for tool in TOOLS}


def _type_matches(value: Any, expected: str) -> bool:
    if expected == "object":
        return type(value) is dict
    if expected == "array":
        return type(value) is list
    if expected == "string":
        return type(value) is str
    if expected == "integer":
        return type(value) is int
    if expected == "number":
        return type(value) in (int, float) and not isinstance(value, bool)
    if expected == "boolean":
        return type(value) is bool
    if expected == "null":
        return value is None
    return True


def _type_description(expected: Any) -> str:
    if isinstance(expected, list):
        return " or ".join(str(item) for item in expected)
    return str(expected)


def _validate_value(value: Any, schema: dict[str, Any], path: str) -> None:
    expected = schema.get("type")
    types = expected if isinstance(expected, list) else [expected]
    if expected is not None and not any(_type_matches(value, item) for item in types):
        raise InvalidParams(f"{path} must be {_type_description(expected)}")
    if "const" in schema and value != schema["const"]:
        raise InvalidParams(f"{path} has an invalid value")
    if "enum" in schema and value not in schema["enum"]:
        raise InvalidParams(f"{path} is not an allowed value")
    if type(value) is str:
        if len(value) < schema.get("minLength", 0):
            raise InvalidParams(f"{path} is too short")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise InvalidParams(f"{path} is too long")
        if "pattern" in schema and re.fullmatch(schema["pattern"], value) is None:
            raise InvalidParams(f"{path} has an invalid format")
    if type(value) in (int, float) and not isinstance(value, bool):
        if isinstance(value, float) and not math.isfinite(value):
            raise InvalidParams(f"{path} must be finite")
        if "minimum" in schema and value < schema["minimum"]:
            raise InvalidParams(f"{path} is below the minimum")
        if "maximum" in schema and value > schema["maximum"]:
            raise InvalidParams(f"{path} is above the maximum")
    if type(value) is list:
        if len(value) < schema.get("minItems", 0):
            raise InvalidParams(f"{path} has too few items")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise InvalidParams(f"{path} has too many items")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(value):
                _validate_value(item, item_schema, f"{path}[{index}]")
    if type(value) is dict:
        properties = schema.get("properties", {})
        for required in schema.get("required", []):
            if required not in value:
                raise InvalidParams(f"{path}.{required} is required")
        if schema.get("additionalProperties") is False:
            unknown = set(value) - set(properties)
            if unknown:
                raise InvalidParams(f"{path} contains an unknown field")
        for key, item in value.items():
            if key in properties:
                _validate_value(item, properties[key], f"{path}.{key}")


def _validated_tool_arguments(name: str, arguments: Any) -> dict[str, Any]:
    if not isinstance(name, str) or not name:
        raise InvalidParams("tools/call.name is required")
    tool = _TOOLS_BY_NAME.get(name)
    if tool is None:
        raise InvalidParams("unknown tool")
    if not isinstance(arguments, dict):
        raise InvalidParams("tools/call.arguments must be an object")
    _validate_value(arguments, tool["inputSchema"], "arguments")
    if name in {"prepare_video", "generate_video", "prepare_video_batch"}:
        model = arguments.get("model", mindsync_cli.DEFAULT_MODEL)
        try:
            durations = mindsync_cli.video_durations_for_model(model)
        except mindsync_cli.CliError as exc:
            raise InvalidParams(str(exc)) from exc
        requested = (
            [item["duration_seconds"] for item in arguments["items"]]
            if name == "prepare_video_batch"
            else [arguments.get("duration_seconds", mindsync_cli.DEFAULT_VIDEO_DURATION)]
        )
        for index, duration in enumerate(requested, start=1):
            if duration not in durations:
                allowed = ", ".join(str(value) for value in durations)
                prefix = f"items[{index - 1}]." if name == "prepare_video_batch" else ""
                raise InvalidParams(
                    f"{prefix}duration_seconds is not supported by {model}; "
                    f"allowed values: {allowed}"
                )
    return arguments


def _args(arguments: dict[str, Any], **defaults: Any) -> Namespace:
    values = {**defaults, **arguments}
    values.setdefault("profile", DEFAULT_PROFILE)
    values.setdefault("timeout_ms", 20000)
    values.setdefault("headless", False)
    values.setdefault("asset", [])
    values.setdefault("ratio", getattr(mindsync_cli, "DEFAULT_VIDEO_RATIO", "9:16"))
    values.setdefault("model", mindsync_cli.DEFAULT_MODEL)
    values.setdefault("reference_mode", mindsync_cli.DEFAULT_REFERENCE_MODE)
    values.setdefault("resolution", mindsync_cli.DEFAULT_RESOLUTION)
    values.setdefault("mute", None)
    values.setdefault("allow_upload", False)
    values.setdefault("confirm", False)
    values.setdefault("wait_seconds", DEFAULT_WAIT_SECONDS)
    values.setdefault("force", False)
    values.setdefault("duration_seconds", getattr(mindsync_cli, "DEFAULT_VIDEO_DURATION", 4))
    values.setdefault("count", getattr(mindsync_cli, "DEFAULT_VIDEO_COUNT", 1))
    values.setdefault("task_id", None)
    values.setdefault("query", "")
    values.setdefault("limit", mindsync_cli.DEFAULT_PERSON_ASSET_LIMIT)
    values.setdefault("asset_id", None)
    values.setdefault("xlsx", None)
    values.setdefault("fetch_assets", False)
    values.setdefault("fetch_limit", 3)
    values.setdefault(
        "threshold", mindsync_cli.mindsync_asset_matcher.DEFAULT_MATCH_THRESHOLD
    )
    values.setdefault("margin", mindsync_cli.mindsync_asset_matcher.DEFAULT_MATCH_MARGIN)
    values.setdefault("restrict_xlsx_input", True)
    values.setdefault("preview_out", None)
    values.setdefault("video", None)
    values.setdefault("result_fingerprint", None)
    values.setdefault("batch_file", None)
    return Namespace(**values)


def _call_with_auto_login(command: Any, arguments: Namespace) -> dict[str, Any]:
    try:
        return command(arguments)
    except mindsync_cli.CliError as exc:
        if exc.code != "AUTH_REQUIRED":
            raise
        if not os.environ.get("MINDSYNC_USERNAME") or not os.environ.get(
            "MINDSYNC_PASSWORD"
        ):
            raise

    mindsync_cli.command_login(
        Namespace(
            profile=arguments.profile,
            timeout_ms=arguments.timeout_ms,
            wait_seconds=30,
            headless=True,
            from_env=True,
        )
    )
    return command(arguments)


def _bridge_base_url() -> str:
    raw = os.environ.get("MINDSYNC_BRIDGE_URL", DEFAULT_BRIDGE_URL).strip()
    parsed = urlparse(raw)
    if (
        parsed.scheme != "http"
        or parsed.hostname not in {"127.0.0.1", "::1", "localhost"}
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        raise mindsync_cli.CliError(
            "BRIDGE_URL_REJECTED",
            "MINDSYNC_BRIDGE_URL must be a plain HTTP loopback origin.",
            mindsync_cli.EXIT_USAGE,
        )
    return raw.rstrip("/")


def _bridge_timeout_seconds() -> float:
    raw = os.environ.get("MINDSYNC_BRIDGE_TIMEOUT_SECONDS", str(BRIDGE_TIMEOUT_SECONDS))
    try:
        value = float(raw)
    except ValueError as exc:
        raise mindsync_cli.CliError(
            "BRIDGE_CONFIG_INVALID",
            "MINDSYNC_BRIDGE_TIMEOUT_SECONDS must be numeric.",
            mindsync_cli.EXIT_USAGE,
        ) from exc
    if not math.isfinite(value) or value < 1 or value > 7200:
        raise mindsync_cli.CliError(
            "BRIDGE_CONFIG_INVALID",
            "MINDSYNC_BRIDGE_TIMEOUT_SECONDS must be between 1 and 7200.",
            mindsync_cli.EXIT_USAGE,
        )
    return value


def _bridge_error(status_code: int, raw: bytes) -> mindsync_cli.CliError:
    code = f"BRIDGE_HTTP_{status_code}"
    message = f"MindSync Bridge rejected the request (HTTP {status_code})."
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        payload = None
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if isinstance(detail, dict):
        remote_code = detail.get("code")
        remote_message = detail.get("message")
        if isinstance(remote_code, str) and re.fullmatch(r"[A-Z0-9_]{1,80}", remote_code):
            code = remote_code
        if isinstance(remote_message, str) and 0 < len(remote_message) <= 500:
            message = remote_message
    elif isinstance(detail, str) and 0 < len(detail) <= 500:
        message = detail
    return mindsync_cli.CliError(code, message)


def _bridge_request(
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    request_headers = {"Accept": "application/json", **(headers or {})}
    if data is not None:
        request_headers["Content-Type"] = "application/json"
    request = Request(
        _bridge_base_url() + path,
        data=data,
        headers=request_headers,
        method=method,
    )
    try:
        with urlopen(request, timeout=_bridge_timeout_seconds()) as response:
            raw = response.read(MAX_FRAME_BYTES + 1)
    except HTTPError as exc:
        raise _bridge_error(exc.code, exc.read(MAX_FRAME_BYTES + 1)) from exc
    except (URLError, OSError, TimeoutError) as exc:
        raise mindsync_cli.CliError(
            "BRIDGE_UNAVAILABLE",
            "The local MindSync Bridge is unavailable.",
        ) from exc
    if len(raw) > MAX_FRAME_BYTES:
        raise mindsync_cli.CliError("BRIDGE_PROTOCOL_ERROR", "Bridge response is too large.")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise mindsync_cli.CliError(
            "BRIDGE_PROTOCOL_ERROR", "Bridge returned an invalid JSON response."
        ) from exc
    if not isinstance(payload, dict):
        raise mindsync_cli.CliError(
            "BRIDGE_PROTOCOL_ERROR", "Bridge response must be a JSON object."
        )
    return payload


def _dispatch(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    arguments = _validated_tool_arguments(name, arguments)
    if name == "doctor":
        return _call_with_auto_login(mindsync_cli.command_doctor, _args(arguments))
    if name == "doctor_image":
        return _call_with_auto_login(mindsync_cli.command_doctor_image, _args(arguments))
    if name == "doctor_remove_subtitles":
        return _call_with_auto_login(
            mindsync_cli.command_doctor_remove_subtitles, _args(arguments)
        )
    if name == "prepare_remove_subtitles":
        return mindsync_cli.command_prepare_remove_subtitles(_args(arguments))
    if name == "remove_subtitles":
        return _call_with_auto_login(
            mindsync_cli.command_remove_subtitles, _args(arguments)
        )
    if name == "status_latest_remove_subtitles":
        return _call_with_auto_login(
            mindsync_cli.command_status_latest_remove_subtitles, _args(arguments)
        )
    if name == "download_latest_remove_subtitles":
        return _call_with_auto_login(
            mindsync_cli.command_download_latest_remove_subtitles, _args(arguments)
        )
    if name == "list_person_assets":
        return _call_with_auto_login(mindsync_cli.command_list_person_assets, _args(arguments))
    if name == "download_person_asset":
        return _call_with_auto_login(
            mindsync_cli.command_download_person_asset, _args(arguments)
        )
    if name == "match_xlsx_person_assets":
        return _call_with_auto_login(
            mindsync_cli.command_match_xlsx_person_assets, _args(arguments)
        )
    if name == "benchmark_recent_downloads":
        return _call_with_auto_login(
            mindsync_cli.command_benchmark_recent,
            _args(arguments, limit=mindsync_cli.DEFAULT_BENCHMARK_LIMIT)
        )
    if name == "prepare_video":
        return _call_with_auto_login(mindsync_cli.command_prepare, _args(arguments))
    if name == "generate_video":
        return _call_with_auto_login(mindsync_cli.command_generate, _args(arguments))
    if name == "prepare_video_batch":
        body = {key: value for key, value in arguments.items() if key != "idempotency_key"}
        body["assets"] = body.pop("asset", [])
        if body.get("brand") and body.get("talking_head_number") and "generation_attempt" not in body:
            body["generation_attempt"] = 1
        return _bridge_request(
            "POST",
            "/v1/batches/prepare",
            body=body,
            headers={"Idempotency-Key": arguments["idempotency_key"]},
        )
    if name == "stage_video_batch":
        if arguments["allow_upload"] is not True:
            raise mindsync_cli.CliError(
                "UPLOAD_CONFIRMATION_REQUIRED",
                "allow_upload must be the boolean value true before staging references.",
                mindsync_cli.EXIT_USAGE,
            )
        return _bridge_request(
            "POST",
            f"/v1/batches/{quote(arguments['batch_id'], safe='')}/stage",
            body={"allow_upload": True},
        )
    if name == "cancel_video_batch_stage":
        return _bridge_request(
            "DELETE",
            f"/v1/batches/{quote(arguments['batch_id'], safe='')}/stage",
        )
    if name == "submit_video_batch":
        if arguments["confirm"] is not True:
            raise mindsync_cli.CliError(
                "CONFIRMATION_REQUIRED",
                "confirm must be the boolean value true before submitting a paid batch.",
                mindsync_cli.EXIT_USAGE,
            )
        return _bridge_request(
            "POST",
            f"/v1/batches/{quote(arguments['batch_id'], safe='')}/submit",
            body={"confirm": True},
        )
    if name == "get_video_batch":
        return _bridge_request(
            "GET", f"/v1/batches/{quote(arguments['batch_id'], safe='')}"
        )
    if name == "compile_script_prompts":
        return _bridge_request("POST", "/v1/scripts/compile", body=arguments)
    if name == "get_script_compilation":
        return _bridge_request(
            "GET",
            f"/v1/scripts/compilations/{quote(arguments['compilation_id'], safe='')}",
        )
    if name == "download_latest_video":
        return _call_with_auto_login(mindsync_cli.command_download_latest, _args(arguments))
    if name == "status_latest_video":
        return _call_with_auto_login(mindsync_cli.command_status_latest, _args(arguments))
    if name == "prepare_image":
        return _call_with_auto_login(
            mindsync_cli.command_prepare_image,
            _args(
                arguments,
                model=mindsync_cli.DEFAULT_IMAGE_MODEL,
                ratio=mindsync_cli.DEFAULT_IMAGE_RATIO,
                resolution=mindsync_cli.DEFAULT_IMAGE_RESOLUTION,
                count=getattr(mindsync_cli, "DEFAULT_IMAGE_COUNT", 1),
            )
        )
    if name == "generate_image":
        return _call_with_auto_login(
            mindsync_cli.command_generate_image,
            _args(
                arguments,
                model=mindsync_cli.DEFAULT_IMAGE_MODEL,
                ratio=mindsync_cli.DEFAULT_IMAGE_RATIO,
                resolution=mindsync_cli.DEFAULT_IMAGE_RESOLUTION,
                count=getattr(mindsync_cli, "DEFAULT_IMAGE_COUNT", 1),
            )
        )
    if name == "download_latest_image":
        return _call_with_auto_login(
            mindsync_cli.command_download_latest_image, _args(arguments)
        )
    if name == "status_latest_image":
        return _call_with_auto_login(
            mindsync_cli.command_status_latest_image, _args(arguments)
        )
    # This is unreachable after _validated_tool_arguments, but keeps direct
    # callers safe if the dispatch table is changed later.
    raise InvalidParams("unknown tool")


def _success_payload(value: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TypeError("tool result must be an object")
    # Keep legacy fields at the top level while reserving envelope keys so a
    # future CLI result cannot forge the protocol's status indicators.
    payload: dict[str, Any] = {"schema": 1, "ok": True, "data": dict(value)}
    payload.update({key: item for key, item in value.items() if key not in payload})
    return payload


def _result_content(value: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return {
        "content": [{"type": "text", "text": text}],
        "structuredContent": value,
        "isError": is_error,
    }


def _error_result(exc: Exception) -> dict[str, Any]:
    if isinstance(exc, mindsync_cli.CliError):
        payload = {
            "schema": 1,
            "ok": False,
            "data": None,
            "error": {"code": exc.code, "message": str(exc)},
        }
        if exc.details:
            payload["error"]["details"] = dict(exc.details)
    elif isinstance(exc, InvalidParams):
        # Invalid tool arguments are normally converted to -32602 before
        # dispatch.  Keep this branch for direct callers of _error_result.
        payload = {
            "schema": 1,
            "ok": False,
            "data": None,
            "error": {"code": "INVALID_ARGUMENTS", "message": str(exc)},
        }
    else:
        _safe_log("internal error", exc)
        payload = {
            "schema": 1,
            "ok": False,
            "data": None,
            "error": {"code": "INTERNAL", "message": "MCP 工具执行失败。"},
        }
    return _result_content(payload, is_error=True)


def _safe_log(context: str, exc: Exception | None = None) -> None:
    # Never print exception text or traceback by default: Playwright messages
    # can contain URLs, local paths, selectors, and other caller-controlled
    # data.  Operators still get a useful stable class name for diagnostics.
    suffix = f" ({type(exc).__name__})" if exc is not None else ""
    print(f"mindsync MCP {context}{suffix}", file=sys.stderr)


def _response(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _rpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _valid_request_id(value: Any) -> bool:
    if type(value) is str:
        return True
    if type(value) in (int, float) and not isinstance(value, bool):
        return not isinstance(value, float) or math.isfinite(value)
    return False


def _validate_rpc_params(method: str, params: dict[str, Any]) -> None:
    if method == "initialize":
        allowed = {"protocolVersion", "capabilities", "clientInfo", "_meta"}
        if set(params) - allowed:
            raise InvalidParams("initialize contains an unknown field")
        if "protocolVersion" in params and type(params["protocolVersion"]) is not str:
            raise InvalidParams("initialize.protocolVersion must be string")
        for key in ("capabilities", "clientInfo", "_meta"):
            if key in params and type(params[key]) is not dict:
                raise InvalidParams(f"initialize.{key} must be object")
    elif method == "tools/list":
        allowed = {"cursor", "_meta"}
        if set(params) - allowed:
            raise InvalidParams("tools/list contains an unknown field")
        if "cursor" in params and type(params["cursor"]) is not str:
            raise InvalidParams("tools/list.cursor must be string")
        if "_meta" in params and type(params["_meta"]) is not dict:
            raise InvalidParams("tools/list._meta must be object")
    elif method == "ping":
        if set(params) - {"_meta"}:
            raise InvalidParams("ping contains an unknown field")
        if "_meta" in params and type(params["_meta"]) is not dict:
            raise InvalidParams("ping._meta must be object")
    elif method == "tools/call":
        if "name" not in params:
            raise InvalidParams("tools/call.name is required")
        if type(params["name"]) is not str or not params["name"]:
            raise InvalidParams("tools/call.name must be a non-empty string")
        if "arguments" in params and type(params["arguments"]) is not dict:
            raise InvalidParams("tools/call.arguments must be object")
        allowed = {"name", "arguments", "_meta"}
        if set(params) - allowed:
            raise InvalidParams("tools/call contains an unknown field")
        if "_meta" in params and type(params["_meta"]) is not dict:
            raise InvalidParams("tools/call._meta must be object")


def _handle(message: Any) -> dict[str, Any] | None:
    if type(message) is not dict:
        return _rpc_error(None, -32600, "Invalid Request")
    has_id = "id" in message
    request_id = message.get("id") if has_id else None
    if message.get("jsonrpc") != "2.0" or (has_id and not _valid_request_id(request_id)):
        return _rpc_error(None, -32600, "Invalid Request")
    method = message.get("method")
    if type(method) is not str or not method:
        return _rpc_error(request_id if has_id else None, -32600, "Invalid Request")
    if "params" not in message:
        params: Any = {}
    else:
        params = message["params"]
    if type(params) is not dict:
        if not has_id:
            return None
        return _rpc_error(request_id, -32602, "Invalid params")

    # Notifications are intentionally never dispatched.  In particular, an
    # id-less tools/call must not be able to create a paid remote task.
    if not has_id:
        return None
    if method in {"notifications/initialized", "notifications/cancelled"}:
        return _rpc_error(request_id, -32601, "Method not found")

    try:
        _validate_rpc_params(method, params)
    except InvalidParams as exc:
        return _rpc_error(request_id, -32602, "Invalid params: " + str(exc))

    if method == "ping":
        return _response(request_id, {})
    if method == "initialize":
        return _response(
            request_id,
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": (
                    "不要自动确认、自动重试或并发操作同一个账号。"
                    "配置 MINDSYNC_USERNAME/PASSWORD 后会在登录失效时自动续登；否则先运行 mindsync login。"
                    "只读检查请先调用 doctor 或 doctor_image；"
                    "去字幕先调用 prepare_remove_subtitles 做本地预检，再由用户明确授权 allow_upload=true、confirm=true 后调用 remove_subtitles；"
                    "人物资产可用 list_person_assets 只读查询，再用 download_person_asset 按 asset ID 下载到受限素材目录；"
                    "XLSX 水印图可用 match_xlsx_person_assets 与本地资产包匹配，只有 fetch_assets=true 时才访问网站下载候选；"
                    "速度测试可调用 benchmark_recent_downloads，它只下载已有历史结果，不会提交生成任务；"
                    "批量视频先用 prepare_video_batch 写入本机计划，再用 stage_video_batch(allow_upload=true) 在常驻浏览器上传素材并生成局部面板截图；"
                    "向用户展示截图、每条时长和提示词，用户单独确认后才可调用 submit_video_batch(confirm=true)。取消审核可用 cancel_video_batch_stage。"
                    "脚本转提示词使用 compile_script_prompts；它要求每个任务显式选择 image、video 或 none，"
                    "只生成 review_required 审核稿，不上传素材或创建 MindSync 任务。"
                    "填写参数必须先 prepare_video/prepare_image，再由用户明确授权后才可传 confirm=true 调用生成。"
                    "不要把 confirm、allow_upload 或 force 作为字符串传入，也不要在提交状态未知时重试。"
                    "生成返回 processing 或 SUBMITTED_STATUS_UNKNOWN 后，使用对应的 status 工具查询，"
                    "完成后再调用对应 download 工具。CLI 会用跨进程锁自动串行同一个 profile。"
                ),
            },
        )
    if method == "tools/list":
        return _response(request_id, {"tools": TOOLS})
    if method == "tools/call":
        arguments = params.get("arguments", {})
        try:
            value = _dispatch(params["name"], arguments)
            return _response(request_id, _result_content(_success_payload(value)))
        except InvalidParams as exc:
            # Bad tool arguments are protocol errors, not remote execution
            # failures.  No browser should have been opened at this point.
            return _rpc_error(request_id, -32602, "Invalid params: " + str(exc))
        except Exception as exc:
            return _response(request_id, _error_result(exc))
    return _rpc_error(request_id, -32601, "Method not found")


def _read_messages(stream: BinaryIO) -> Iterator[dict[str, Any] | _ParseFailure]:
    """Read newline-delimited MCP JSON without allowing one bad frame to kill the server."""
    while True:
        try:
            line = stream.readline(MAX_FRAME_BYTES + 1)
        except (OSError, ValueError):
            return
        if not line:
            return
        if isinstance(line, str):
            line = line.encode("utf-8", "replace")
        oversized = len(line) > MAX_FRAME_BYTES
        if oversized and not line.endswith((b"\n", b"\r")):
            # Drain the rest of this physical line before accepting another
            # request, otherwise its suffix could be parsed as a new message.
            while True:
                try:
                    chunk = stream.readline(MAX_FRAME_BYTES + 1)
                except (OSError, ValueError):
                    return
                if not chunk or chunk.endswith((b"\n", b"\r")):
                    break
        if oversized:
            yield _ParseFailure("Request frame is too large")
            continue
        raw = line.strip()
        if not raw:
            continue
        try:
            text = raw.decode("utf-8")
            value = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError):
            yield _ParseFailure()
            continue
        yield value


def serve_stdio() -> None:
    stdin = getattr(sys.stdin, "buffer", sys.stdin)
    stdout = getattr(sys.stdout, "buffer", sys.stdout)
    for frame in _read_messages(stdin):
        try:
            if isinstance(frame, _ParseFailure):
                response = _rpc_error(None, -32700, frame.message)
            else:
                response = _handle(frame)
            if response is None:
                continue
            encoded = (json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
                "utf-8"
            )
            stdout.write(encoded)
            stdout.flush()
        except (BrokenPipeError, OSError):
            return
        except Exception as exc:
            _safe_log("protocol error", exc)
            try:
                stdout.write((json.dumps(_rpc_error(None, -32603, "Internal error")) + "\n").encode("utf-8"))
                stdout.flush()
            except (BrokenPipeError, OSError):
                return


def main() -> int:
    if "--list-tools" in sys.argv[1:]:
        print(json.dumps(TOOLS, ensure_ascii=False, indent=2))
        return 0
    serve_stdio()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

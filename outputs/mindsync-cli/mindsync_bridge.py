#!/usr/bin/env python3
"""Loopback-only job bridge for the local MindSync CLI.

The bridge deliberately keeps one queued worker.  MindSync page history is
account scoped, so running tasks for the same browser profile concurrently can
bind a download to the wrong task.  This module does not inspect credentials;
it invokes the existing ``mindsync`` CLI with a configured profile path.
"""

from __future__ import annotations

import asyncio
import argparse
import hashlib
import json
import mimetypes
import os
import re
import sqlite3
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal
from uuid import uuid4

from fastapi import FastAPI, Header, HTTPException, Request, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator

import mindsync_cli
from mindsync_naming import canonical_video_stem
from mindsync_feishu import FeishuError, FeishuExtractRequest, FeishuExtractor
from mindsync_xlsx_scripts import (
    LocalXlsxScriptExtractor,
    XlsxScriptError,
    XlsxScriptExtractRequest,
)
from mindsync_prompt_compiler import (
    CompilerError,
    DEFAULT_PERFORMANCE_STYLE,
    DEFAULT_SPEECH_RATE,
    PromptCompiler,
    ReferenceAssets,
    SemanticRunner,
    ScriptCompileRequest,
)


BRIDGE_VERSION = "0.9.2"
PROJECT_ROOT = Path(__file__).resolve().parent
WORKSPACE_ROOT = PROJECT_ROOT.parent.parent
DEFAULT_CANVAS_ROOT = WORKSPACE_ROOT / "work" / "mindsync-canvas"
DEFAULT_ASSET_ROOT = WORKSPACE_ROOT / "outputs" / "mindsync-assets"
DEFAULT_OUTPUT_ROOT = WORKSPACE_ROOT / "outputs" / "mindsync-canvas"
DEFAULT_DOWNLOAD_ROOT = Path.home() / "Downloads"

TERMINAL_STATUSES = {
    "completed",
    "failed",
    "submission_unknown",
    "auth_required",
    "page_drift",
}
BATCH_TERMINAL_STATUSES = {"completed", "failed", "submission_unknown", "auth_required", "page_drift"}
RECOVERABLE_STATUSES = {"queued", "processing", "downloading"}
UNKNOWN_SUBMISSION_CODES = {"SUBMISSION_UNKNOWN", "SUBMITTED_STATUS_UNKNOWN"}
ASSET_STRATEGIES = {"auto", "manual", "none"}
IMAGE_ASSET_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff"}
VIDEO_ASSET_SUFFIXES = IMAGE_ASSET_SUFFIXES | {
    ".mp4", ".mov", ".m4v", ".webm", ".avi", ".mkv", ".mpeg", ".mpg", ".wav", ".mp3", ".m4a"
}
VIDEO_FILE_SUFFIXES = {".mp4", ".mov", ".m4v", ".webm", ".avi", ".mkv", ".mpeg", ".mpg"}
AUDIO_FILE_SUFFIXES = {".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg"}
SUBTITLE_VIDEO_SUFFIXES = {".mp4", ".mov"}
_NUMBERED_SCRIPT_PATTERN = re.compile(
    r"(?m)^[ \t]*(?P<number>[1-9]\d*)[.．、](?!\d)[ \t]*"
)


def _split_numbered_script_variants(script: str) -> list[tuple[int | None, str]]:
    """Split an XLSX cell containing consecutive 1..N independent scripts."""

    matches = list(_NUMBERED_SCRIPT_PATTERN.finditer(script))
    if len(matches) < 2 or script[: matches[0].start()].strip():
        return [(None, script.strip())]
    numbers = [int(match.group("number")) for match in matches]
    if numbers != list(range(1, len(matches) + 1)):
        return [(None, script.strip())]
    variants: list[tuple[int | None, str]] = []
    for position, match in enumerate(matches):
        end = matches[position + 1].start() if position + 1 < len(matches) else len(script)
        text = script[match.end() : end].strip()
        if not text:
            return [(None, script.strip())]
        variants.append((numbers[position], text))
    return variants


class JobRequest(BaseModel):
    """Public loopback API request.  Extra fields are rejected deliberately."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["video", "image", "subtitle_removal"]
    prompt: str = Field(default="", max_length=10_000)
    ip_role: str | None = Field(default=None, min_length=1, max_length=80)
    brand: str | None = Field(default=None, min_length=1, max_length=80)
    talking_head_number: int | None = Field(default=None, ge=1, le=9999)
    segment_number: int | None = Field(default=None, ge=1, le=9999)
    generation_attempt: int | None = Field(default=None, ge=1, le=9999)
    confirm: StrictBool
    assets: list[str] = Field(default_factory=list, max_length=10)
    asset_strategy: Literal["auto", "manual", "none"] = "manual"
    asset_query: str = Field(default="", max_length=10_000)
    asset_limit: int = Field(default=3, ge=0, le=10)
    model: str | None = Field(default=None, min_length=1, max_length=128)
    ratio: str | None = Field(default=None, max_length=16)
    resolution: str | None = Field(default=None, max_length=16)
    count: int | None = Field(default=None, ge=1, le=10)
    duration_seconds: int | None = Field(
        default=None,
        ge=min(mindsync_cli.VIDEO_DURATIONS),
        le=max(mindsync_cli.VIDEO_DURATIONS),
    )
    reference_mode: str | None = Field(default=None, min_length=1, max_length=64)
    mute: StrictBool | None = None

    @field_validator("assets")
    @classmethod
    def assets_are_nonempty_strings(cls, value: list[str]) -> list[str]:
        if any(not item.strip() for item in value):
            raise ValueError("assets cannot contain empty paths")
        return value

    @model_validator(mode="after")
    def request_matches_kind(self) -> "JobRequest":
        if self.kind in {"video", "image"} and not self.prompt.strip():
            raise ValueError("prompt is required for image and video generation")
        if self.kind == "subtitle_removal":
            if self.ip_role is not None:
                raise ValueError("subtitle_removal does not accept ip_role")
            if any(
                value is not None
                for value in (
                    self.brand,
                    self.talking_head_number,
                    self.segment_number,
                    self.generation_attempt,
                )
            ):
                raise ValueError("subtitle_removal does not accept delivery naming fields")
            if len(self.assets) != 1:
                raise ValueError("subtitle_removal requires exactly one video asset")
            if self.asset_strategy != "manual":
                raise ValueError("subtitle_removal only supports manual asset selection")
            if any(
                value is not None
                for value in (
                    self.model,
                    self.ratio,
                    self.resolution,
                    self.count,
                    self.duration_seconds,
                    self.reference_mode,
                    self.mute,
                )
            ):
                raise ValueError("subtitle_removal does not accept generation settings")
        naming_values = (
            self.brand,
            self.talking_head_number,
            self.segment_number,
            self.generation_attempt,
        )
        if self.kind == "video" and any(value is not None for value in naming_values):
            required = {
                "brand": self.brand,
                "ip_role": self.ip_role,
                "talking_head_number": self.talking_head_number,
                "segment_number": self.segment_number,
                "generation_attempt": self.generation_attempt,
                "duration_seconds": self.duration_seconds,
            }
            missing = [key for key, value in required.items() if value is None]
            if missing:
                raise ValueError(
                    "video delivery naming requires: " + ", ".join(missing)
                )
        if self.kind != "video" or self.duration_seconds is None:
            return self
        try:
            durations = mindsync_cli.video_durations_for_model(self.model)
        except mindsync_cli.CliError as exc:
            raise ValueError(str(exc)) from exc
        if self.duration_seconds not in durations:
            selected = self.model or mindsync_cli.DEFAULT_MODEL
            allowed = ", ".join(str(value) for value in durations)
            raise ValueError(
                f"duration_seconds is not supported by {selected}; allowed values: {allowed}"
            )
        return self


class BatchItemRequest(BaseModel):
    """One script segment in a reviewed video batch."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="", max_length=200)
    prompt: str = Field(min_length=1, max_length=10_000)
    duration_seconds: int = Field(
        ge=min(mindsync_cli.VIDEO_DURATIONS),
        le=max(mindsync_cli.VIDEO_DURATIONS),
    )
    count: int = Field(default=1, ge=1, le=max(mindsync_cli.VIDEO_COUNTS))


class VideoBatchPrepareRequest(BaseModel):
    """Review-only plan. This request never opens a browser or creates remote work."""

    model_config = ConfigDict(extra="forbid")

    ip_role: str = Field(min_length=1, max_length=80)
    brand: str | None = Field(default=None, min_length=1, max_length=80)
    talking_head_number: int | None = Field(default=None, ge=1, le=9999)
    generation_attempt: int | None = Field(default=None, ge=1, le=9999)
    assets: list[str] = Field(default_factory=list, max_length=10)
    asset_strategy: Literal["manual", "none"] = "manual"
    model: str = Field(default=mindsync_cli.DEFAULT_MODEL, min_length=1, max_length=128)
    ratio: str = Field(default=mindsync_cli.DEFAULT_VIDEO_RATIO, max_length=16)
    resolution: str = Field(default=mindsync_cli.DEFAULT_RESOLUTION, max_length=16)
    reference_mode: str = Field(default=mindsync_cli.DEFAULT_REFERENCE_MODE, min_length=1, max_length=64)
    mute: StrictBool | None = None
    items: list[BatchItemRequest] = Field(min_length=1, max_length=50)

    @field_validator("assets")
    @classmethod
    def batch_assets_are_nonempty_strings(cls, value: list[str]) -> list[str]:
        if any(not item.strip() for item in value):
            raise ValueError("assets cannot contain empty paths")
        return value

    @model_validator(mode="after")
    def batch_settings_are_supported(self) -> "VideoBatchPrepareRequest":
        try:
            durations = mindsync_cli.video_durations_for_model(self.model)
        except mindsync_cli.CliError as exc:
            raise ValueError(str(exc)) from exc
        if self.asset_strategy == "none" and self.assets:
            raise ValueError("asset_strategy none cannot include assets")
        if "仅支持首尾帧" in self.model and self.reference_mode != "首尾帧":
            raise ValueError("selected model only supports 首尾帧 reference mode")
        naming_values = (self.brand, self.talking_head_number, self.generation_attempt)
        if any(value is not None for value in naming_values) and not all(
            value is not None for value in naming_values
        ):
            raise ValueError(
                "batch delivery naming requires brand, talking_head_number, and generation_attempt"
            )
        for index, item in enumerate(self.items, start=1):
            if item.duration_seconds not in durations:
                allowed = ", ".join(str(value) for value in durations)
                raise ValueError(
                    f"item {index} duration_seconds is not supported by {self.model}; allowed values: {allowed}"
                )
        return self


class BatchSubmitRequest(BaseModel):
    """The separate paid-action confirmation for a reviewed batch."""

    model_config = ConfigDict(extra="forbid")

    confirm: StrictBool


class BatchStageRequest(BaseModel):
    """Explicit permission to upload local references into a non-paid preview."""

    model_config = ConfigDict(extra="forbid")

    allow_upload: StrictBool


class FeishuVideoBatchPrepareRequest(BaseModel):
    """Convert a persisted Feishu extraction into a review-only video batch."""

    model_config = ConfigDict(extra="forbid")

    extract_id: str = Field(pattern=r"^[0-9a-f]{24}$")
    ip_role: str = Field(min_length=1, max_length=80)
    ip_style: str = Field(
        default=DEFAULT_PERFORMANCE_STYLE,
        min_length=1,
        max_length=500,
    )
    speech_rate: float = Field(default=DEFAULT_SPEECH_RATE, ge=1.0, le=20.0)
    pronunciation_replacements: dict[str, str] = Field(default_factory=dict, max_length=50)
    brand: str | None = Field(default=None, min_length=1, max_length=80)
    talking_head_number: int | None = Field(default=None, ge=1, le=9999)
    generation_attempt: int | None = Field(default=None, ge=1, le=9999)
    source_rows: list[int] = Field(default_factory=list, max_length=50)
    reference_mode: Literal["image", "video", "none"]
    base_image: str = Field(min_length=1, max_length=2_000)
    face_image: str | None = Field(default=None, min_length=1, max_length=2_000)
    motion_video: str | None = Field(default=None, min_length=1, max_length=2_000)
    voice_audio: str = Field(min_length=1, max_length=2_000)
    model: str = Field(default=mindsync_cli.DEFAULT_MODEL, min_length=1, max_length=128)
    ratio: str = Field(default=mindsync_cli.DEFAULT_VIDEO_RATIO, max_length=16)
    resolution: str = Field(default=mindsync_cli.DEFAULT_RESOLUTION, max_length=16)
    mindsync_reference_mode: str = Field(
        default=mindsync_cli.DEFAULT_REFERENCE_MODE, min_length=1, max_length=64
    )
    duration_seconds: int | None = Field(
        default=None,
        ge=5,
        le=15,
    )
    count: int = Field(default=1, ge=1, le=max(mindsync_cli.VIDEO_COUNTS))
    mute: StrictBool | None = None

    @field_validator("source_rows")
    @classmethod
    def source_rows_are_unique(cls, value: list[int]) -> list[int]:
        if any(row < 1 for row in value):
            raise ValueError("source_rows must contain positive row numbers")
        if len(set(value)) != len(value):
            raise ValueError("source_rows cannot contain duplicates")
        return value

    @model_validator(mode="after")
    def settings_are_supported(self) -> "FeishuVideoBatchPrepareRequest":
        try:
            durations = mindsync_cli.video_durations_for_model(self.model)
        except mindsync_cli.CliError as exc:
            raise ValueError(str(exc)) from exc
        if self.duration_seconds is not None and self.duration_seconds not in durations:
            allowed = ", ".join(str(value) for value in durations)
            raise ValueError(
                f"duration_seconds is not supported by {self.model}; allowed values: {allowed}"
            )
        if "仅支持首尾帧" in self.model and self.mindsync_reference_mode != "首尾帧":
            raise ValueError("selected model only supports 首尾帧 reference mode")
        naming_values = (self.brand, self.talking_head_number, self.generation_attempt)
        if any(value is not None for value in naming_values) and not all(
            value is not None for value in naming_values
        ):
            raise ValueError(
                "batch delivery naming requires brand, talking_head_number, and generation_attempt"
            )
        if self.reference_mode == "image":
            if not self.face_image:
                raise ValueError("image reference_mode requires face_image")
            if self.motion_video is not None:
                raise ValueError("image reference_mode cannot include motion_video")
        elif self.reference_mode == "video":
            if not self.motion_video:
                raise ValueError("video reference_mode requires motion_video")
            if self.face_image is not None:
                raise ValueError("video reference_mode cannot include face_image")
        elif self.face_image is not None or self.motion_video is not None:
            raise ValueError("none reference_mode cannot include face_image or motion_video")
        return self


@dataclass(frozen=True)
class BridgeSettings:
    cli_path: Path
    profile_path: Path
    state_path: Path
    input_root: Path
    asset_root: Path
    output_root: Path
    reference_asset_root: Path | None = None
    # Keep Downloads explicit for services launched outside the user's shell.
    download_root: Path = DEFAULT_DOWNLOAD_ROOT
    poll_seconds: float = 8.0
    poll_initial_seconds: float = 2.0
    batch_identity_timeout_seconds: int = 15
    compile_concurrency: int = 4
    preview_ttl_seconds: int = 1800
    timeout_ms: int = 20_000
    command_timeout_seconds: int = 360
    headless: bool = False

    @classmethod
    def from_environment(cls) -> "BridgeSettings":
        canvas_root = Path(os.environ.get("MINDSYNC_CANVAS_ROOT", DEFAULT_CANVAS_ROOT))
        cli_default = PROJECT_ROOT / ".venv" / "bin" / "mindsync"
        return cls(
            cli_path=Path(os.environ.get("MINDSYNC_CLI", cli_default)).expanduser(),
            profile_path=Path(
                os.environ.get("MINDSYNC_PROFILE", "~/.mindsync-profile")
            ).expanduser(),
            state_path=Path(
                os.environ.get("MINDSYNC_BRIDGE_DB", canvas_root / "state" / "jobs.sqlite3")
            ).expanduser(),
            input_root=Path(
                os.environ.get("MINDSYNC_INPUT_ROOT", canvas_root / "input")
            ).expanduser(),
            asset_root=Path(
                os.environ.get("MINDSYNC_ASSET_ROOT", DEFAULT_ASSET_ROOT)
            ).expanduser(),
            output_root=Path(
                os.environ.get("MINDSYNC_OUTPUT_ROOT", DEFAULT_OUTPUT_ROOT)
            ).expanduser(),
            reference_asset_root=(
                Path(os.environ["MINDSYNC_REFERENCE_ASSET_ROOT"]).expanduser()
                if os.environ.get("MINDSYNC_REFERENCE_ASSET_ROOT")
                else None
            ),
            download_root=Path(
                os.environ.get("MINDSYNC_DOWNLOAD_ROOT", DEFAULT_DOWNLOAD_ROOT)
            ).expanduser(),
            poll_seconds=max(1.0, float(os.environ.get("MINDSYNC_POLL_SECONDS", "8"))),
            poll_initial_seconds=max(
                1.0, float(os.environ.get("MINDSYNC_POLL_INITIAL_SECONDS", "2"))
            ),
            batch_identity_timeout_seconds=min(
                120,
                max(5, int(os.environ.get("MINDSYNC_BATCH_IDENTITY_TIMEOUT_SECONDS", "15"))),
            ),
            compile_concurrency=min(
                8, max(1, int(os.environ.get("MINDSYNC_COMPILE_CONCURRENCY", "4")))
            ),
            preview_ttl_seconds=min(
                1800,
                max(30, int(os.environ.get("MINDSYNC_PREVIEW_TTL_SECONDS", "1800"))),
            ),
            timeout_ms=max(1_000, int(os.environ.get("MINDSYNC_TIMEOUT_MS", "20000"))),
            command_timeout_seconds=max(
                30, int(os.environ.get("MINDSYNC_COMMAND_TIMEOUT_SECONDS", "360"))
            ),
            headless=os.environ.get("MINDSYNC_HEADLESS", "1") == "1",
        )

    @property
    def asset_roots(self) -> tuple[Path, ...]:
        roots = (
            self.input_root,
            self.asset_root,
            self.reference_asset_root,
            self.download_root,
        )
        unique: list[Path] = []
        seen: set[Path] = set()
        for root in roots:
            if root is None:
                continue
            resolved = root.expanduser().resolve()
            if resolved not in seen:
                seen.add(resolved)
                unique.append(resolved)
        return tuple(unique)

    def prepare_directories(self) -> None:
        for directory in (self.state_path.parent, self.input_root, self.output_root):
            directory.mkdir(parents=True, exist_ok=True)
            try:
                directory.chmod(0o700)
            except OSError:
                pass


@dataclass(frozen=True)
class CliRun:
    returncode: int
    payload: dict[str, Any]
    stderr: str = ""


CliRunner = Callable[[list[str], int], CliRun]


class PersistentVideoBatchSession:
    """Own one thread-affine Playwright page across preview and confirmation."""

    def __init__(self, settings: BridgeSettings) -> None:
        self.settings = settings
        self._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="mindsync-browser"
        )
        self._playwright_manager: Any = None
        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        self._active: dict[str, Any] | None = None
        self._browser_started_at: float | None = None

    @staticmethod
    def _batch_plan(batch: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {
                "index": item["item_index"],
                "name": item["name"],
                "prompt": item["job"]["payload"]["prompt"],
                "duration_seconds": item["duration_seconds"],
                "count": item["job"]["payload"].get("count") or 1,
                "task_title": canonical_video_stem(item["job"]["payload"]),
            }
            for item in batch["items"]
        ]

    def _batch_args(self, batch: dict[str, Any]) -> argparse.Namespace:
        payload = batch["payload"]
        return argparse.Namespace(
            profile=str(self.settings.profile_path),
            headless=self.settings.headless,
            timeout_ms=self.settings.timeout_ms,
            asset=list(payload["assets"]),
            ratio=payload["ratio"],
            model=payload["model"],
            reference_mode=payload["reference_mode"],
            resolution=payload["resolution"],
            count=1,
            mute=payload.get("mute"),
        )

    def _ensure_browser(self) -> tuple[Any, bool, float]:
        started = time.perf_counter()
        if (
            self._context is not None
            and self._page is not None
            and not self._page.is_closed()
        ):
            return self._page, True, round((time.perf_counter() - started) * 1000, 1)
        self._close_sync()
        sync_playwright, _ = mindsync_cli.import_playwright()
        self._playwright_manager = sync_playwright()
        self._playwright = self._playwright_manager.start()
        launch_options: dict[str, Any] = {"headless": self.settings.headless}
        channel = mindsync_cli.preferred_browser_channel()
        if channel:
            launch_options["channel"] = channel
        self._browser = self._playwright.chromium.launch(**launch_options)
        browser_state, session_storage = mindsync_cli.load_auth_state(
            self.settings.profile_path
        )
        self._context = self._browser.new_context(
            accept_downloads=True,
            storage_state=browser_state,
        )
        if session_storage:
            serialized = json.dumps(session_storage, ensure_ascii=False)
            self._context.add_init_script(
                script=f"""(() => {{
                    const values = {serialized}[location.origin];
                    if (!values) return;
                    for (const [key, value] of Object.entries(values)) {{
                        window.sessionStorage.setItem(key, value);
                    }}
                }})();"""
            )
        self._context.set_default_timeout(self.settings.timeout_ms)
        self._page = mindsync_cli.first_page(self._context)
        self._browser_started_at = time.time()
        return self._page, False, round((time.perf_counter() - started) * 1000, 1)

    def _stage_sync(self, batch: dict[str, Any]) -> dict[str, Any]:
        payload_hash = _payload_hash(batch["payload"])
        preview = (
            self.settings.output_root
            / "previews"
            / f"batch-{batch['id']}-before-submit.png"
        ).resolve()
        if (
            self._active is not None
            and self._active.get("batch_id") == batch["id"]
            and self._active.get("payload_hash") == payload_hash
            and preview.is_file()
            and self._page is not None
            and not self._page.is_closed()
        ):
            return {
                **self._active["public"],
                "reused": True,
                "warm_browser": True,
                "preview_path": str(preview),
            }

        page, warm_browser, browser_ready_ms = self._ensure_browser()
        plan = self._batch_plan(batch)
        if not plan:
            raise mindsync_cli.CliError(
                "BATCH_FILE_INVALID", "批次没有可预览条目。", mindsync_cli.EXIT_USAGE
            )
        args = self._batch_args(batch)
        first_args = mindsync_cli._batch_item_args(args, plan[0], upload=True)
        prepared = mindsync_cli.prepare_generation(page, first_args)
        preview.parent.mkdir(parents=True, exist_ok=True)
        screenshot_started = time.perf_counter()
        mindsync_cli.capture_generation_panel(page, preview)
        screenshot_ms = round((time.perf_counter() - screenshot_started) * 1000, 1)
        public = {
            "batch_id": batch["id"],
            "status": "ready_for_review",
            "payload_hash": payload_hash,
            "prompt_sha256_prefix": prepared["prompt_sha256_prefix"],
            "asset_labels": prepared["asset_labels"],
            "bound_reference_labels": prepared["bound_reference_labels"],
            "settings": prepared["settings"],
            "timings_ms": {
                **(prepared.get("timings_ms") or {}),
                "browser_ready": browser_ready_ms,
                "panel_screenshot": screenshot_ms,
            },
            "preview_path": str(preview),
            "warm_browser": warm_browser,
            "reused": False,
        }
        self._active = {
            "batch_id": batch["id"],
            "payload_hash": payload_hash,
            "plan": plan,
            "args": args,
            "first_prepared": prepared,
            "public": public,
        }
        return public

    def _submit_sync(self, batch: dict[str, Any]) -> CliRun:
        active = self._active
        if (
            active is None
            or active.get("batch_id") != batch["id"]
            or active.get("payload_hash") != _payload_hash(batch["payload"])
            or self._page is None
            or self._page.is_closed()
        ):
            return CliRun(
                1,
                {
                    "ok": False,
                    "error": {
                        "code": "PREVIEW_SESSION_MISSING",
                        "message": "The reviewed browser page is no longer available; stage it again before submitting.",
                    },
                },
            )
        submitted: list[dict[str, Any]] = []
        stopped: dict[str, Any] | None = None
        try:
            for item in active["plan"]:
                item_args = mindsync_cli._batch_item_args(
                    active["args"], item, upload=False
                )
                prepared = (
                    active["first_prepared"]
                    if item["index"] == 0
                    else mindsync_cli.prepare_following_video_generation(
                        self._page, item_args
                    )
                )
                submitted.append(
                    mindsync_cli._submit_prepared_video(
                        self._page,
                        item=item,
                        settings=prepared["settings"],
                        wait_seconds=self.settings.batch_identity_timeout_seconds,
                    )
                )
        except mindsync_cli.CliError as exc:
            stopped = {
                "item_index": exc.details.get("item_index", len(submitted)),
                "code": exc.code,
                "message": str(exc),
                "submitted": exc.details.get("submitted", False),
                "retry_safe": False,
            }
        finally:
            self._active = None
        payload = {
            "schema": 1,
            "ok": stopped is None,
            "status": "submitted" if stopped is None else "stopped",
            "submitted_count": len(submitted),
            "items": submitted,
            "stopped": stopped,
        }
        return CliRun(0 if stopped is None else 1, payload)

    def _expire_sync(self, batch_id: str) -> bool:
        if self._active is None or self._active.get("batch_id") != batch_id:
            return False
        self._active = None
        try:
            if self._page is not None and not self._page.is_closed():
                mindsync_cli.clear_video_generation_draft(self._page)
        except Exception:
            pass
        return True

    def _close_sync(self) -> None:
        self._active = None
        if self._context is not None:
            try:
                if any(
                    mindsync_cli.is_authenticated(page)
                    for page in self._context.pages
                ):
                    mindsync_cli.save_auth_state(
                        self._context, self.settings.profile_path
                    )
            except Exception:
                pass
            try:
                self._context.close()
            except Exception:
                pass
        if self._browser is not None:
            try:
                self._browser.close()
            except Exception:
                pass
        if self._playwright is not None:
            try:
                self._playwright.stop()
            except Exception:
                pass
        self._playwright_manager = None
        self._playwright = None
        self._browser = None
        self._context = None
        self._page = None

    async def stage(self, batch: dict[str, Any]) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, self._stage_sync, batch)

    async def submit(self, batch: dict[str, Any]) -> CliRun:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, self._submit_sync, batch)

    async def expire(self, batch_id: str) -> bool:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, self._expire_sync, batch_id)

    async def close(self) -> None:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self._executor, self._close_sync)
        self._executor.shutdown(wait=True, cancel_futures=True)

    def matches(self, batch: dict[str, Any]) -> bool:
        return bool(
            self._active is not None
            and self._active.get("batch_id") == batch["id"]
            and self._active.get("payload_hash") == _payload_hash(batch["payload"])
        )

    def state_for(self, batch_id: str) -> dict[str, Any] | None:
        if self._active is None or self._active.get("batch_id") != batch_id:
            return None
        return dict(self._active["public"])

    @property
    def browser_running(self) -> bool:
        return self._context is not None and self._page is not None


def _canonical_json(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _payload_hash(value: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _default_cli_runner(argv: list[str], timeout_seconds: int) -> CliRun:
    completed = subprocess.run(
        argv,
        capture_output=True,
        check=False,
        text=True,
        timeout=timeout_seconds,
    )
    payload: dict[str, Any] = {}
    for line in reversed(completed.stdout.splitlines()):
        try:
            candidate = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, dict):
            payload = candidate
            break
    if not payload:
        payload = {
            "ok": False,
            "error": {
                "code": "CLI_PROTOCOL_ERROR",
                "message": "MindSync CLI did not return a JSON result.",
            },
        }
    return CliRun(completed.returncode, payload, completed.stderr)


class JobStore:
    def __init__(self, state_path: Path) -> None:
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(state_path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute("PRAGMA foreign_keys=ON")
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                idempotency_key TEXT NOT NULL UNIQUE,
                request_hash TEXT NOT NULL,
                kind TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL,
                remote_task_id TEXT,
                result_fingerprint TEXT,
                result_path TEXT,
                media_type TEXT,
                result_bytes INTEGER,
                error_code TEXT,
                error_message TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        columns = {
            row[1] for row in self._connection.execute("PRAGMA table_info(jobs)").fetchall()
        }
        if "result_fingerprint" not in columns:
            self._connection.execute("ALTER TABLE jobs ADD COLUMN result_fingerprint TEXT")
        self._connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS batches (
                id TEXT PRIMARY KEY,
                idempotency_key TEXT NOT NULL UNIQUE,
                request_hash TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL,
                error_code TEXT,
                error_message TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                submitted_at REAL
            );
            CREATE TABLE IF NOT EXISTS batch_items (
                batch_id TEXT NOT NULL,
                item_index INTEGER NOT NULL,
                job_id TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                prompt_sha256_prefix TEXT NOT NULL,
                duration_seconds INTEGER NOT NULL,
                status TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY(batch_id, item_index),
                FOREIGN KEY(batch_id) REFERENCES batches(id) ON DELETE CASCADE,
                FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS batch_items_job_idx ON batch_items(job_id);
            """
        )
        self._connection.commit()

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def _row(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        value = dict(row)
        value["payload"] = json.loads(value.pop("payload_json"))
        return value

    def create_or_get(
        self, request: dict[str, Any], idempotency_key: str
    ) -> tuple[dict[str, Any], bool]:
        request_hash = _payload_hash(request)
        with self._lock:
            existing = self._connection.execute(
                "SELECT * FROM jobs WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            if existing is not None:
                job = self._row(existing)
                assert job is not None
                if job["request_hash"] != request_hash:
                    raise ValueError("Idempotency-Key was already used with different input.")
                return job, False
            now = time.time()
            job_id = uuid4().hex
            self._connection.execute(
                """
                INSERT INTO jobs (
                    id, idempotency_key, request_hash, kind, payload_json, status,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'queued', ?, ?)
                """,
                (
                    job_id,
                    idempotency_key,
                    request_hash,
                    request["kind"],
                    _canonical_json(request),
                    now,
                    now,
                ),
            )
            self._connection.commit()
            job = self.get(job_id)
            assert job is not None
            return job, True

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return self._row(row)

    def list_statuses(self, statuses: set[str]) -> list[dict[str, Any]]:
        placeholders = ",".join("?" for _ in statuses)
        with self._lock:
            rows = self._connection.execute(
                f"SELECT * FROM jobs WHERE status IN ({placeholders}) ORDER BY created_at ASC",
                tuple(sorted(statuses)),
            ).fetchall()
            return [job for row in rows if (job := self._row(row)) is not None]

    def create_batch_or_get(
        self, request: dict[str, Any], idempotency_key: str
    ) -> tuple[dict[str, Any], bool]:
        request_hash = _payload_hash(request)
        with self._lock:
            existing = self._connection.execute(
                "SELECT * FROM batches WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            if existing is not None:
                batch = self._batch_row(existing)
                assert batch is not None
                if batch["request_hash"] != request_hash:
                    raise ValueError("Idempotency-Key was already used with different input.")
                hydrated = self.get_batch(batch["id"])
                assert hydrated is not None
                return hydrated, False
            now = time.time()
            batch_id = uuid4().hex
            self._connection.execute(
                """
                INSERT INTO batches (
                    id, idempotency_key, request_hash, payload_json, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'review_required', ?, ?)
                """,
                (batch_id, idempotency_key, request_hash, _canonical_json(request), now, now),
            )
            for item_index, item in enumerate(request["items"]):
                job_id = uuid4().hex
                job_payload = {
                    "kind": "video",
                    "prompt": item["prompt"],
                    "ip_role": request["ip_role"],
                    "brand": request.get("brand"),
                    "talking_head_number": request.get("talking_head_number"),
                    "segment_number": item_index + 1,
                    "generation_attempt": request.get("generation_attempt"),
                    "confirm": True,
                    "assets": request["assets"],
                    "asset_strategy": request["asset_strategy"],
                    "asset_query": "",
                    "asset_limit": 0,
                    "model": request["model"],
                    "ratio": request["ratio"],
                    "resolution": request["resolution"],
                    "count": item["count"],
                    "duration_seconds": item["duration_seconds"],
                    "reference_mode": request["reference_mode"],
                    "mute": request.get("mute"),
                }
                job_key = f"batch:{batch_id}:{item_index}"
                self._connection.execute(
                    """
                    INSERT INTO jobs (
                        id, idempotency_key, request_hash, kind, payload_json, status,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, 'video', ?, 'review_required', ?, ?)
                    """,
                    (job_id, job_key, _payload_hash(job_payload), _canonical_json(job_payload), now, now),
                )
                self._connection.execute(
                    """
                    INSERT INTO batch_items (
                        batch_id, item_index, job_id, name, prompt_sha256_prefix,
                        duration_seconds, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'review_required', ?, ?)
                    """,
                    (
                        batch_id,
                        item_index,
                        job_id,
                        item.get("name", ""),
                        mindsync_cli.prompt_hash(item["prompt"]),
                        item["duration_seconds"],
                        now,
                        now,
                    ),
                )
            self._connection.commit()
            batch = self.get_batch(batch_id)
            assert batch is not None
            return batch, True

    def _batch_row(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        value = dict(row)
        value["payload"] = json.loads(value.pop("payload_json"))
        return value

    def get_batch(self, batch_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()
            batch = self._batch_row(row)
            if batch is None:
                return None
            rows = self._connection.execute(
                "SELECT * FROM batch_items WHERE batch_id = ? ORDER BY item_index ASC", (batch_id,)
            ).fetchall()
            items: list[dict[str, Any]] = []
            for item_row in rows:
                item = dict(item_row)
                job = self.get(item["job_id"])
                item["job"] = job
                items.append(item)
            batch["items"] = items
            return batch

    def update_batch(
        self,
        batch_id: str,
        *,
        status_value: str,
        error_code: str | None = None,
        error_message: str | None = None,
        submitted: bool = False,
    ) -> dict[str, Any]:
        assignments = ["status = ?", "updated_at = ?"]
        values: list[Any] = [status_value, time.time()]
        if error_code is not None:
            assignments.append("error_code = ?")
            values.append(error_code)
        if error_message is not None:
            assignments.append("error_message = ?")
            values.append(error_message)
        if submitted:
            assignments.append("submitted_at = ?")
            values.append(time.time())
        values.append(batch_id)
        with self._lock:
            self._connection.execute(
                f"UPDATE batches SET {', '.join(assignments)} WHERE id = ?", tuple(values)
            )
            self._connection.commit()
            batch = self.get_batch(batch_id)
            assert batch is not None
            return batch

    def claim_batch_submission(self, batch_id: str) -> tuple[dict[str, Any] | None, bool]:
        """Atomically claim a reviewed batch for its one paid submission."""
        now = time.time()
        with self._lock:
            cursor = self._connection.execute(
                """
                UPDATE batches
                SET status = 'submitting', submitted_at = ?, updated_at = ?
                WHERE id = ? AND status = 'review_required'
                """,
                (now, now, batch_id),
            )
            self._connection.commit()
            return self.get_batch(batch_id), cursor.rowcount == 1

    def update_batch_item(self, batch_id: str, item_index: int, *, status_value: str) -> None:
        with self._lock:
            self._connection.execute(
                "UPDATE batch_items SET status = ?, updated_at = ? WHERE batch_id = ? AND item_index = ?",
                (status_value, time.time(), batch_id, item_index),
            )
            self._connection.commit()

    def batch_inflight(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM batches WHERE status = 'submitting' ORDER BY created_at ASC"
            ).fetchall()
            return [batch for row in rows if (batch := self._batch_row(row)) is not None]

    def batch_for_job(self, job_id: str) -> str | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT batch_id FROM batch_items WHERE job_id = ?", (job_id,)
            ).fetchone()
            return str(row["batch_id"]) if row is not None else None

    def update(
        self,
        job_id: str,
        *,
        status_value: str,
        remote_task_id: str | None = None,
        result_fingerprint: str | None = None,
        result_path: str | None = None,
        media_type: str | None = None,
        result_bytes: int | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> dict[str, Any]:
        assignments = ["status = ?", "updated_at = ?"]
        values: list[Any] = [status_value, time.time()]
        for column, value in (
            ("remote_task_id", remote_task_id),
            ("result_fingerprint", result_fingerprint),
            ("result_path", result_path),
            ("media_type", media_type),
            ("result_bytes", result_bytes),
            ("error_code", error_code),
            ("error_message", error_message),
        ):
            if value is not None:
                assignments.append(f"{column} = ?")
                values.append(value)
        values.append(job_id)
        with self._lock:
            self._connection.execute(
                f"UPDATE jobs SET {', '.join(assignments)} WHERE id = ?", tuple(values)
            )
            self._connection.commit()
            job = self.get(job_id)
            assert job is not None
            return job


class MindSyncBridge:
    def __init__(self, settings: BridgeSettings, runner: CliRunner | None = None) -> None:
        settings.prepare_directories()
        self.settings = settings
        self.store = JobStore(settings.state_path)
        self._runner = runner or _default_cli_runner
        self._queue: asyncio.Queue[str | None] = asyncio.Queue()
        self._worker: asyncio.Task[None] | None = None
        self._job_tasks: dict[str, asyncio.Task[None]] = {}
        self._batch_tasks: dict[str, asyncio.Task[None]] = {}
        self._active_job_ids: set[str] = set()
        # The CLI also holds a profile-level cross-process lock, but the
        # Bridge must queue calls before they reach it.  Otherwise a regular
        # status/download command can time out behind a long batch browser
        # session and be recorded as a task failure instead of simply waiting.
        # This lock is deliberately held per CLI invocation, not while a job
        # is sleeping between polls, so a batch keeps its single submission
        # session while completed work can still be downloaded between polls.
        self._account_lock = asyncio.Lock()
        self._account_operation: str | None = None
        self._preview_session = PersistentVideoBatchSession(settings)
        self._preview_released = asyncio.Event()
        self._preview_released.set()
        self._preview_timeout_task: asyncio.Task[None] | None = None
        self._staged_batch_id: str | None = None

    async def start(self) -> None:
        # A process cannot know whether the browser click completed after a crash.
        for job in self.store.list_statuses({"submitting"}):
            self._terminal(
                job["id"],
                "submission_unknown",
                "BRIDGE_RESTART_DURING_SUBMISSION",
                "Bridge restarted while a task submission was in progress; it will not retry.",
            )
        for batch in self.store.batch_inflight():
            self.store.update_batch(
                batch["id"],
                status_value="submission_unknown",
                error_code="BRIDGE_RESTART_DURING_BATCH_SUBMISSION",
                error_message="Bridge restarted while a batch was submitting; it will not continue or retry.",
            )
            for item in self.store.get_batch(batch["id"])["items"]:  # type: ignore[index]
                job = item["job"]
                if job and job["status"] in {"review_required", "submitting"}:
                    self._terminal(
                        job["id"],
                        "submission_unknown",
                        "BRIDGE_RESTART_DURING_BATCH_SUBMISSION",
                        "Batch submission was interrupted by a Bridge restart; it will not retry.",
                    )
                    self.store.update_batch_item(batch["id"], item["item_index"], status_value="submission_unknown")
        for job in self.store.list_statuses(RECOVERABLE_STATUSES):
            self._queue.put_nowait(job["id"])
        if self._worker is None:
            self._worker = asyncio.create_task(self._worker_loop(), name="mindsync-bridge-worker")

    async def stop(self) -> None:
        if self._batch_tasks:
            await asyncio.gather(*tuple(self._batch_tasks.values()), return_exceptions=True)
            self._batch_tasks.clear()
        if self._worker is not None:
            self._queue.put_nowait(None)
            await self._worker
            self._worker = None
        if self._job_tasks:
            await asyncio.gather(*tuple(self._job_tasks.values()), return_exceptions=True)
            self._job_tasks.clear()
        if self._preview_timeout_task is not None:
            self._preview_timeout_task.cancel()
            await asyncio.gather(self._preview_timeout_task, return_exceptions=True)
            self._preview_timeout_task = None
        self._preview_released.set()
        await self._preview_session.close()
        self.store.close()

    async def submit(
        self, request: JobRequest, idempotency_key: str
    ) -> tuple[dict[str, Any], bool]:
        if request.confirm is not True:
            raise ValueError("confirm must be the boolean value true before a task can be submitted.")
        payload = request.model_dump(mode="json")
        explicit_assets = payload["assets"]
        if payload["kind"] == "subtitle_removal":
            payload["assets"] = self._resolve_assets(explicit_assets)
            if Path(payload["assets"][0]).suffix.lower() not in SUBTITLE_VIDEO_SUFFIXES:
                raise ValueError("subtitle_removal only accepts MP4 or MOV files")
        elif payload["asset_strategy"] == "none":
            payload["assets"] = []
        elif payload["asset_strategy"] == "auto" and not explicit_assets:
            payload["assets"] = self._select_assets(
                payload["kind"],
                payload.get("ip_role") or payload["asset_query"] or payload["prompt"],
                payload["asset_limit"],
            )
        else:
            payload["assets"] = self._resolve_assets(explicit_assets)
        job, created = self.store.create_or_get(payload, idempotency_key)
        if created:
            self._queue.put_nowait(job["id"])
        return job, created

    async def prepare_video_batch(
        self, request: VideoBatchPrepareRequest, idempotency_key: str
    ) -> tuple[dict[str, Any], bool]:
        payload = request.model_dump(mode="json")
        if payload["asset_strategy"] == "none":
            payload["assets"] = []
        else:
            payload["assets"] = self._resolve_assets(payload["assets"])
        return self.store.create_batch_or_get(payload, idempotency_key)

    async def stage_video_batch(
        self, batch_id: str, *, allow_upload: bool
    ) -> dict[str, Any]:
        if allow_upload is not True:
            raise ValueError(
                "allow_upload must be the boolean value true before local references are uploaded."
            )
        batch = self.store.get_batch(batch_id)
        if batch is None:
            raise KeyError(batch_id)
        if batch["status"] != "review_required":
            raise ValueError(f"batch is not awaiting review: {batch['status']}")
        current = self._preview_session.state_for(batch_id)
        if current is not None:
            return current
        while True:
            await self._preview_released.wait()
            await self._account_lock.acquire()
            if self._preview_released.is_set():
                break
            self._account_lock.release()
        try:
            self._preview_released.clear()
            previous_operation = self._account_operation
            self._account_operation = f"preview:{batch_id}"
            try:
                staged = await self._preview_session.stage(batch)
            except Exception:
                self._account_operation = previous_operation
                self._preview_released.set()
                raise
            self._staged_batch_id = batch_id
            if self._preview_timeout_task is not None:
                self._preview_timeout_task.cancel()
            self._preview_timeout_task = asyncio.create_task(
                self._expire_preview_after_ttl(batch_id),
                name=f"mindsync-preview-expiry:{batch_id}",
            )
            return staged
        finally:
            self._account_lock.release()

    async def _expire_preview_after_ttl(self, batch_id: str) -> None:
        try:
            await asyncio.sleep(self.settings.preview_ttl_seconds)
            async with self._account_lock:
                if self._staged_batch_id != batch_id:
                    return
                await self._preview_session.expire(batch_id)
                self._staged_batch_id = None
                self._account_operation = None
                self._preview_released.set()
        except asyncio.CancelledError:
            raise

    async def _release_preview(self, batch_id: str) -> None:
        if self._preview_timeout_task is not None:
            self._preview_timeout_task.cancel()
            self._preview_timeout_task = None
        if self._staged_batch_id == batch_id:
            self._staged_batch_id = None
            self._account_operation = None
            self._preview_released.set()

    async def cancel_video_batch_stage(self, batch_id: str) -> dict[str, Any]:
        batch = self.store.get_batch(batch_id)
        if batch is None:
            raise KeyError(batch_id)
        cancelled = False
        async with self._account_lock:
            if self._staged_batch_id == batch_id:
                cancelled = await self._preview_session.expire(batch_id)
                await self._release_preview(batch_id)
        response = self.public_batch(self.store.get_batch(batch_id) or batch)
        response["stage_cancelled"] = cancelled
        return response

    async def prepare_feishu_video_batch(
        self,
        plan: dict[str, Any],
        request: FeishuVideoBatchPrepareRequest,
        idempotency_key: str,
        prompt_compiler: PromptCompiler,
    ) -> tuple[dict[str, Any], bool]:
        rows = plan.get("rows")
        if not isinstance(rows, list):
            raise ValueError("the Feishu extraction has no valid rows")
        indexed = {
            row.get("source_row"): row
            for row in rows
            if isinstance(row, dict) and type(row.get("source_row")) is int
        }
        if request.source_rows:
            missing = [row for row in request.source_rows if row not in indexed]
            if missing:
                raise ValueError(f"source_rows were not found in the extraction: {missing}")
            selected = [indexed[row] for row in request.source_rows]
        else:
            selected = []
            for row in rows:
                if not isinstance(row, dict) or not str(row.get("script") or "").strip():
                    continue
                warnings = row.get("warnings") if isinstance(row.get("warnings"), list) else []
                row_role = str(row.get("ip_role") or "").strip()
                if "missing_ip_role" in warnings or row_role == request.ip_role:
                    selected.append(row)
        if not selected:
            raise ValueError("no script rows matched the selected IP role")
        if len(selected) > 50:
            raise ValueError("at most 50 Feishu script rows may be prepared at once")

        for row in selected:
            source_row = row.get("source_row")
            script_text = str(row.get("script") or "").strip()
            warnings = row.get("warnings") if isinstance(row.get("warnings"), list) else []
            row_role = str(row.get("ip_role") or "").strip()
            source = plan.get("source") if isinstance(plan.get("source"), dict) else {}
            if source.get("type") == "xlsx":
                task_type = str(row.get("task_type") or "").strip()
                if "定制" in task_type or "口播" not in task_type:
                    raise ValueError(
                        f"XLSX source row {source_row} is not a talking-head row"
                    )
            if not script_text:
                raise ValueError(f"Feishu source row {source_row} has no script")
            if "missing_ip_role" not in warnings and row_role and row_role != request.ip_role:
                raise ValueError(
                    f"Feishu source row {source_row} belongs to a different IP role: {row_role}"
                )

        role_assets = [request.base_image]
        if request.reference_mode == "image":
            assert request.face_image is not None
            role_assets.append(request.face_image)
        elif request.reference_mode == "video":
            assert request.motion_video is not None
            role_assets.append(request.motion_video)
        role_assets.append(request.voice_audio)
        assets = self._resolve_assets(role_assets)
        asset_cursor = 0
        base_image = assets[asset_cursor]
        asset_cursor += 1
        face_image = None
        motion_video = None
        if request.reference_mode == "image":
            face_image = assets[asset_cursor]
            asset_cursor += 1
        elif request.reference_mode == "video":
            motion_video = assets[asset_cursor]
            asset_cursor += 1
        voice_audio = assets[asset_cursor]
        reference_assets = ReferenceAssets(
            base_image=base_image,
            face_image=face_image,
            motion_video=motion_video,
            voice_audio=voice_audio,
        )
        expected_tokens = {
            "image": "@图片1 @图片2 @音频1",
            "video": "@图片1 @视频1 @音频1",
            "none": "@图片1 @音频1",
        }
        actual_tokens = self._reference_tokens(assets)
        if actual_tokens != expected_tokens[request.reference_mode]:
            raise ValueError(
                f"reference asset order/type mismatch: expected {expected_tokens[request.reference_mode]}, got {actual_tokens or 'none'}"
            )

        items: list[dict[str, Any]] = []
        selected_rows: list[int] = []
        source = plan.get("source") if isinstance(plan.get("source"), dict) else {}
        source_type = str(source.get("type") or "feishu")
        compile_inputs: list[
            tuple[int, str, int | None, int, ScriptCompileRequest]
        ] = []
        for row in selected:
            source_row = int(row["source_row"])
            settings = row.get("generation_settings")
            raw_duration = settings.get("duration_seconds") if isinstance(settings, dict) else None
            if raw_duration in (None, ""):
                duration = request.duration_seconds
            else:
                try:
                    duration = int(str(raw_duration).rstrip("秒sS "))
                except ValueError as exc:
                    raise ValueError(
                        f"Feishu source row {source_row} has an invalid duration: {raw_duration}"
                    ) from exc
                allowed_durations = mindsync_cli.video_durations_for_model(request.model)
                if duration not in allowed_durations:
                    allowed = ", ".join(str(value) for value in allowed_durations)
                    raise ValueError(
                        f"Feishu source row {source_row} duration is not supported by {request.model}; allowed values: {allowed}"
                    )
            base_name = (
                str(row.get("source_label") or f"XLSX第{source_row}行")
                if source_type == "xlsx"
                else f"飞书第{source_row}行"
            )
            row_script = str(row.get("script") or "").strip()
            variants = (
                _split_numbered_script_variants(row_script)
                if source_type == "xlsx"
                else [(None, row_script)]
            )
            for variant_number, variant_script in variants:
                variant_name = (
                    f"{base_name}-第{variant_number}条"
                    if variant_number is not None
                    else base_name
                )
                compile_inputs.append(
                    (
                        source_row,
                        variant_name,
                        variant_number,
                        len(variants),
                        ScriptCompileRequest(
                            script=variant_script,
                            celebrity=request.ip_role,
                            ip_style=request.ip_style,
                            speech_rate=request.speech_rate,
                            pronunciation_replacements={
                                source: spoken
                                for source, spoken in request.pronunciation_replacements.items()
                                if source in variant_script
                            },
                            reference_mode=request.reference_mode,
                            reference_assets=reference_assets,
                            model=request.model,
                            duration_seconds=duration,
                            prompt_hint=str(row.get("prompt_hint") or "").strip(),
                        ),
                    )
                )
            selected_rows.append(source_row)

        compile_slots = asyncio.Semaphore(self.settings.compile_concurrency)

        async def compile_one(value: ScriptCompileRequest):
            async with compile_slots:
                return await asyncio.to_thread(prompt_compiler.compile, value)

        compiled_rows = await asyncio.gather(
            *(compile_one(value) for _, _, _, _, value in compile_inputs)
        )
        compilation_reports: list[dict[str, Any]] = []
        for (source_row, base_name, variant_number, variant_count, _), compiled in zip(
            compile_inputs, compiled_rows, strict=True
        ):
            compilation_reports.append(
                {
                    "source_row": source_row,
                    "variant_number": variant_number,
                    "variant_count": variant_count,
                    "source_script": compiled.source_script,
                    "pronunciation_replacements": compiled.pronunciation_replacements,
                    "original_visible_characters": compiled.original_visible_characters,
                    "pronunciation_units": compiled.pronunciation_units,
                    "speech_rate": compiled.speech_rate,
                    "estimated_total_speech_seconds": compiled.estimated_total_speech_seconds,
                    "theoretical_minimum_generations": compiled.theoretical_minimum_generations,
                    "actual_generations": compiled.actual_generations,
                    "original_generation_total_seconds": compiled.original_generation_total_seconds,
                    "source_verification": compiled.source_verification.model_dump(mode="json"),
                    "segments": [
                        {
                            "index": segment.index,
                            "source_text": segment.source_text,
                            "spoken_text": segment.spoken_text,
                            "pronunciation_units": segment.pronunciation_units,
                            "estimated_speech_seconds": segment.estimated_speech_seconds,
                            "duration_seconds": segment.duration_seconds,
                            "buffer_seconds": segment.buffer_seconds,
                            "cut_reason": segment.cut_reason,
                            "risk_flags": segment.risk_flags,
                        }
                        for segment in compiled.segments
                    ],
                }
            )
            for segment in compiled.segments:
                segment_name = (
                    base_name
                    if len(compiled.segments) == 1
                    else f"{base_name}-第{segment.index}段"
                )
                items.append(
                    {
                        "name": segment_name,
                        "prompt": segment.prompt,
                        "duration_seconds": segment.duration_seconds,
                        "count": request.count,
                    }
                )

        batch_request = VideoBatchPrepareRequest(
            ip_role=request.ip_role,
            brand=request.brand,
            talking_head_number=request.talking_head_number,
            generation_attempt=request.generation_attempt,
            assets=assets,
            asset_strategy="manual",
            model=request.model,
            ratio=request.ratio,
            resolution=request.resolution,
            reference_mode=request.mindsync_reference_mode,
            mute=request.mute,
            items=items,
        )
        payload = batch_request.model_dump(mode="json")
        payload["source"] = {
            "type": source_type,
            "extract_id": request.extract_id,
            "title": str(source.get("title") or ""),
            "sheet_name": source.get("sheet_name"),
            "source_rows": selected_rows,
            "reference_mode": request.reference_mode,
            "mindsync_reference_mode": request.mindsync_reference_mode,
            "ip_style": request.ip_style,
            "speech_rate": request.speech_rate,
            "pronunciation_replacements": request.pronunciation_replacements,
            "compilations": compilation_reports,
        }
        return self.store.create_batch_or_get(payload, idempotency_key)

    async def submit_video_batch(self, batch_id: str, *, confirm: bool) -> dict[str, Any]:
        if confirm is not True:
            raise ValueError("confirm must be the boolean value true before a batch can be submitted.")
        batch, claimed = self.store.claim_batch_submission(batch_id)
        if batch is None:
            raise KeyError(batch_id)
        if not claimed:
            if batch["submitted_at"] is not None:
                return self.public_batch(batch, idempotent_replay=True)
            raise ValueError(f"batch is not awaiting review: {batch['status']}")
        if self._staged_batch_id == batch_id and self._preview_timeout_task is not None:
            self._preview_timeout_task.cancel()
            self._preview_timeout_task = None
        task = asyncio.create_task(
            self._process_batch_submission(batch_id, batch),
            name=f"mindsync-batch-submit:{batch_id}",
        )
        self._batch_tasks[batch_id] = task
        task.add_done_callback(lambda _task, key=batch_id: self._batch_tasks.pop(key, None))
        return self.public_batch(batch)

    async def _process_batch_submission(
        self, batch_id: str, batch: dict[str, Any]
    ) -> None:
        try:
            await self._run_batch_submit(batch)
        except asyncio.CancelledError:
            current = self.store.get_batch(batch_id)
            if current is not None and current["status"] == "submitting":
                self._stop_batch(
                    current,
                    "BRIDGE_STOPPED_DURING_BATCH_SUBMISSION",
                    "Bridge stopped while the batch was submitting; it will not retry.",
                    submitted_items=set(),
                )
            raise
        except Exception:
            current = self.store.get_batch(batch_id)
            if current is not None and current["status"] == "submitting":
                self._stop_batch(
                    current,
                    "BATCH_INTERNAL_ERROR",
                    "Bridge could not safely finish the batch submission; it will not retry.",
                    submitted_items=set(),
                )

    async def wait_for_batch_submission(self, batch_id: str) -> None:
        """Wait for an accepted batch submit; used by shutdown and deterministic tests."""
        task = self._batch_tasks.get(batch_id)
        if task is not None:
            await task

    def get(self, job_id: str) -> dict[str, Any] | None:
        return self.store.get(job_id)

    def get_batch(self, batch_id: str) -> dict[str, Any] | None:
        return self.store.get_batch(batch_id)

    def health(self) -> dict[str, Any]:
        reference_root = self.settings.reference_asset_root
        return {
            "ok": True,
            "bridge_version": BRIDGE_VERSION,
            "cli_version": mindsync_cli.__version__,
            "cli_exists": self.settings.cli_path.is_file(),
            "worker_running": self._worker is not None and not self._worker.done(),
            "active_job_id": next(iter(sorted(self._active_job_ids)), None),
            "active_job_ids": sorted(self._active_job_ids),
            "account_busy": (
                self._account_lock.locked() or not self._preview_released.is_set()
            ),
            "account_operation": self._account_operation,
            "queued_jobs": len(self.store.list_statuses({"queued"})),
            "batch_submitting": len(self.store.batch_inflight()),
            "browser_running": self._preview_session.browser_running,
            "staged_batch_id": self._staged_batch_id,
            "preview_ttl_seconds": self.settings.preview_ttl_seconds,
            "headless": self.settings.headless,
            "poll_initial_seconds": self.settings.poll_initial_seconds,
            "poll_max_seconds": self.settings.poll_seconds,
            "batch_identity_timeout_seconds": self.settings.batch_identity_timeout_seconds,
            "compile_concurrency": self.settings.compile_concurrency,
            "profile_path": str(self.settings.profile_path),
            "input_root": str(self.settings.input_root),
            "asset_root": str(self.settings.asset_root),
            "download_root": str(self.settings.download_root),
            "allowed_asset_roots": [str(root) for root in self.settings.asset_roots],
            "reference_asset_root": {
                "path": str(reference_root) if reference_root is not None else None,
                "configured": reference_root is not None,
                "exists": reference_root.is_dir() if reference_root is not None else False,
                "read_only": True,
            },
            "output_root": str(self.settings.output_root),
            "feishu_extractor": {
                "configured": bool(os.environ.get("FEISHU_APP_ID") and os.environ.get("FEISHU_APP_SECRET")),
                "read_only": True,
                "supported_links": ["sheets", "docx", "docs", "wiki"],
            },
            "xlsx_script_extractor": {
                "configured": True,
                "read_only": True,
                "talking_scripts_only": True,
                "images_ignored": True,
                "ip_role_source": "worksheet_name",
            },
            "prompt_compiler": {
                "runner": os.environ.get("MINDSYNC_PROMPT_RUNNER", "openai"),
                "configured": (
                    bool(os.environ.get("OPENAI_API_KEY"))
                    if os.environ.get("MINDSYNC_PROMPT_RUNNER", "openai") == "openai"
                    else True
                ),
                "model": os.environ.get("OPENAI_MODEL")
                if os.environ.get("MINDSYNC_PROMPT_RUNNER", "openai") == "openai"
                else os.environ.get("CODEX_MODEL"),
                "base_url": os.environ.get("OPENAI_BASE_URL")
                if os.environ.get("MINDSYNC_PROMPT_RUNNER", "openai") == "openai"
                else None,
                "reasoning_effort": os.environ.get("OPENAI_REASONING_EFFORT", "high")
                if os.environ.get("MINDSYNC_PROMPT_RUNNER", "openai") == "openai"
                else None,
                "review_required": True,
                "reference_modes": ["image", "video", "none"],
                "allowed_asset_roots": [str(root) for root in self.settings.asset_roots],
            },
        }

    def public_job(self, job: dict[str, Any], *, idempotent_replay: bool = False) -> dict[str, Any]:
        return {
            "id": job["id"],
            "kind": job["kind"],
            "status": job["status"],
            "remote_task_id": job["remote_task_id"],
            "result_fingerprint": job["result_fingerprint"],
            "assets": job["payload"].get("assets", []),
            "ip_role": job["payload"].get("ip_role"),
            "brand": job["payload"].get("brand"),
            "talking_head_number": job["payload"].get("talking_head_number"),
            "segment_number": job["payload"].get("segment_number"),
            "generation_attempt": job["payload"].get("generation_attempt"),
            "duration_seconds": job["payload"].get("duration_seconds"),
            "asset_strategy": job["payload"].get("asset_strategy", "manual"),
            "error": (
                {"code": job["error_code"], "message": job["error_message"]}
                if job["error_code"]
                else None
            ),
            "result": (
                {
                    "path": job["result_path"],
                    "media_type": job["media_type"],
                    "bytes": job["result_bytes"],
                    "download_url": f"/v1/jobs/{job['id']}/file",
                }
                if job["result_path"]
                else None
            ),
            "created_at": job["created_at"],
            "updated_at": job["updated_at"],
            "idempotent_replay": idempotent_replay,
        }

    def public_batch(self, batch: dict[str, Any], *, idempotent_replay: bool = False) -> dict[str, Any]:
        payload = batch["payload"]
        preview_path = (
            self.settings.output_root
            / "previews"
            / f"batch-{batch['id']}-before-submit.png"
        )
        return {
            "id": batch["id"],
            "status": batch["status"],
            "ip_role": payload["ip_role"],
            "brand": payload.get("brand"),
            "talking_head_number": payload.get("talking_head_number"),
            "generation_attempt": payload.get("generation_attempt"),
            "assets": payload["assets"],
            "settings": {
                key: payload.get(key)
                for key in ("model", "ratio", "resolution", "reference_mode", "mute")
            },
            "items": [
                {
                    "index": item["item_index"],
                    "name": item["name"],
                    "duration_seconds": item["duration_seconds"],
                    "count": item["job"]["payload"].get("count", 1) if item["job"] else 1,
                    "prompt": item["job"]["payload"].get("prompt", "") if item["job"] else "",
                    "prompt_sha256_prefix": item["prompt_sha256_prefix"],
                    "status": item["status"],
                    "job": self.public_job(item["job"]) if item["job"] else None,
                }
                for item in batch["items"]
            ],
            "error": (
                {"code": batch["error_code"], "message": batch["error_message"]}
                if batch["error_code"]
                else None
            ),
            "created_at": batch["created_at"],
            "updated_at": batch["updated_at"],
            "submitted_at": batch["submitted_at"],
            "source": payload.get("source"),
            "preview_path": str(preview_path) if preview_path.is_file() else None,
            "preview_url": (
                f"/v1/batches/{batch['id']}/preview" if preview_path.is_file() else None
            ),
            "preview": self._preview_session.state_for(batch["id"]),
            "idempotent_replay": idempotent_replay,
        }

    def _is_allowed(self, path: Path) -> bool:
        for root in self.settings.asset_roots:
            try:
                path.relative_to(root)
                return True
            except ValueError:
                continue
        return False

    def _resolve_assets(self, values: list[str]) -> list[str]:
        resolved: list[str] = []
        for raw in values:
            candidate = Path(raw).expanduser()
            if not candidate.is_absolute():
                candidate = self.settings.input_root / candidate
            try:
                candidate = candidate.resolve(strict=True)
            except FileNotFoundError as exc:
                raise ValueError(f"asset does not exist: {raw}") from exc
            if not candidate.is_file():
                raise ValueError(f"asset is not a file: {raw}")
            if not self._is_allowed(candidate):
                raise ValueError(
                    "asset must be inside the configured input root, MindSync asset root, "
                    "reference asset root, or Downloads root."
                )
            resolved.append(str(candidate))
        return resolved

    @staticmethod
    def _asset_tokens(value: str) -> list[str]:
        return [
            token
            for token in re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", value.lower())
            if token
        ]

    @staticmethod
    def _reference_tokens(assets: list[str]) -> str:
        counters = {"image": 0, "video": 0, "audio": 0, "asset": 0}
        labels: list[str] = []
        for value in assets:
            suffix = Path(value).suffix.lower()
            if suffix in IMAGE_ASSET_SUFFIXES:
                kind, label = "image", "图片"
            elif suffix in VIDEO_FILE_SUFFIXES:
                kind, label = "video", "视频"
            elif suffix in AUDIO_FILE_SUFFIXES:
                kind, label = "audio", "音频"
            else:
                kind, label = "asset", "素材"
            counters[kind] += 1
            labels.append(f"@{label}{counters[kind]}")
        return " ".join(labels)

    def _select_assets(self, kind: str, query: str, limit: int) -> list[str]:
        """Choose matching media from configured roots without reading elsewhere."""
        if limit <= 0:
            return []
        suffixes = VIDEO_ASSET_SUFFIXES if kind == "video" else IMAGE_ASSET_SUFFIXES
        query_tokens = self._asset_tokens(query)
        candidates: list[tuple[int, int, float, Path]] = []
        for root in self.settings.asset_roots:
            if not root.is_dir():
                continue
            for path in root.rglob("*"):
                if not path.is_file() or path.name.startswith(".") or path.suffix.lower() not in suffixes:
                    continue
                try:
                    resolved = path.resolve(strict=True)
                    modified = resolved.stat().st_mtime
                except OSError:
                    continue
                if not self._is_allowed(resolved):
                    continue
                try:
                    haystack = str(resolved.relative_to(root)).lower()
                except ValueError:
                    continue
                matched_tokens = sum(1 for token in query_tokens if token in haystack)
                score = matched_tokens * 3
                candidates.append((score, matched_tokens, modified, resolved))
        if query_tokens:
            complete_matches = [
                item for item in candidates if item[1] == len(query_tokens)
            ]
            candidates = complete_matches
        candidates.sort(key=lambda item: (item[0], item[2]), reverse=True)
        if query_tokens and (not candidates or candidates[0][0] == 0):
            return []
        return [str(path) for _, _, _, path in candidates[:limit]]

    def _terminal(self, job_id: str, state: str, code: str, message: str) -> dict[str, Any]:
        return self.store.update(
            job_id,
            status_value=state,
            error_code=code,
            error_message=message,
        )

    def _command(self, job: dict[str, Any], action: str, *, output: Path | None = None) -> list[str]:
        payload = job["payload"]
        argv = [
            str(self.settings.cli_path),
            "--profile",
            str(self.settings.profile_path),
            "--timeout-ms",
            str(self.settings.timeout_ms),
        ]
        command = {
            ("video", "generate"): "generate",
            ("image", "generate"): "generate-image",
            ("subtitle_removal", "generate"): "remove-subtitles",
            ("video", "status"): "status-latest",
            ("image", "status"): "status-latest-image",
            ("subtitle_removal", "status"): "status-latest-remove-subtitles",
            ("video", "download"): "download-latest",
            ("image", "download"): "download-latest-image",
            ("subtitle_removal", "download"): "download-latest-remove-subtitles",
        }[(payload["kind"], action)]
        argv.append(command)
        if action == "generate":
            if payload["kind"] == "subtitle_removal":
                argv.extend(
                    [
                        "--video",
                        payload["assets"][0],
                        "--allow-upload",
                        "--confirm",
                        "--wait-seconds",
                        "30",
                    ]
                )
                if self.settings.headless:
                    argv.append("--headless")
                return argv
            argv.extend(["--prompt", payload["prompt"]])
            for asset in payload["assets"]:
                argv.extend(["--asset", asset])
            for option, key in (("--model", "model"), ("--ratio", "ratio"), ("--resolution", "resolution")):
                if payload.get(key) is not None:
                    argv.extend([option, str(payload[key])])
            if payload.get("count") is not None:
                argv.extend(["--count", str(payload["count"])])
            if payload["kind"] == "video":
                if payload.get("reference_mode") is not None:
                    argv.extend(["--reference-mode", payload["reference_mode"]])
                if payload.get("duration_seconds") is not None:
                    argv.extend(["--duration-seconds", str(payload["duration_seconds"])])
                if payload.get("mute") is True:
                    argv.append("--mute")
                elif payload.get("mute") is False:
                    argv.append("--no-mute")
                task_title = canonical_video_stem(payload)
                if task_title:
                    argv.extend(["--task-title", task_title])
            # Give the page a short, bounded window to expose its remote task
            # ID.  A one-second wait commonly returns no ID and would make an
            # otherwise successful paid submission impossible to track safely.
            argv.extend(
                [
                    "--confirm",
                    "--wait-seconds",
                    str(self.settings.batch_identity_timeout_seconds),
                    "--return-on-identity",
                ]
            )
        elif action == "status":
            if job["remote_task_id"]:
                argv.extend(["--task-id", job["remote_task_id"]])
            elif job["result_fingerprint"]:
                argv.extend(["--result-fingerprint", job["result_fingerprint"]])
        elif action == "download":
            assert output is not None
            if job["remote_task_id"]:
                argv.extend(["--task-id", job["remote_task_id"]])
            elif job["result_fingerprint"]:
                argv.extend(["--result-fingerprint", job["result_fingerprint"]])
            argv.extend(["--out", str(output)])
        if self.settings.headless:
            argv.append("--headless")
        return argv

    def _batch_command(self, batch: dict[str, Any], batch_file: Path) -> list[str]:
        payload = batch["payload"]
        argv = [
            str(self.settings.cli_path),
            "--profile",
            str(self.settings.profile_path),
            "--timeout-ms",
            str(self.settings.timeout_ms),
            "generate-video-batch",
            "--batch-file",
            str(batch_file),
            "--model",
            payload["model"],
            "--reference-mode",
            payload["reference_mode"],
            "--ratio",
            payload["ratio"],
            "--resolution",
            payload["resolution"],
            "--count",
            "1",
            "--preview-out",
            str(
                self.settings.output_root
                / "previews"
                / f"batch-{batch['id']}-before-submit.png"
            ),
            "--wait-seconds",
            str(self.settings.batch_identity_timeout_seconds),
            "--confirm",
        ]
        for asset in payload["assets"]:
            argv.extend(["--asset", asset])
        if payload.get("mute") is True:
            argv.append("--mute")
        elif payload.get("mute") is False:
            argv.append("--no-mute")
        if self.settings.headless:
            argv.append("--headless")
        return argv

    async def _run(self, argv: list[str], *, operation: str | None = None) -> CliRun:
        """Run one browser-facing CLI command under the account-wide lock."""
        while True:
            await self._preview_released.wait()
            await self._account_lock.acquire()
            if self._preview_released.is_set():
                break
            self._account_lock.release()
        previous_operation = self._account_operation
        self._account_operation = operation
        try:
            try:
                return await asyncio.to_thread(
                    self._runner, argv, self.settings.command_timeout_seconds
                )
            except subprocess.TimeoutExpired:
                return CliRun(
                    1,
                    {
                        "ok": False,
                        "error": {
                            "code": "CLI_TIMEOUT",
                            "message": "MindSync CLI command timed out.",
                        },
                    },
                )
            except OSError as exc:
                return CliRun(
                    1,
                    {
                        "ok": False,
                        "error": {
                            "code": "CLI_UNAVAILABLE",
                            "message": f"MindSync CLI could not be started: {exc.strerror or exc}.",
                        },
                    },
                )
        finally:
            self._account_operation = previous_operation
            self._account_lock.release()

    async def _run_batch_submit(self, batch: dict[str, Any]) -> dict[str, Any]:
        if self._preview_session.matches(batch):
            async with self._account_lock:
                try:
                    result = await self._preview_session.submit(batch)
                finally:
                    await self._release_preview(batch["id"])
            return self._apply_batch_submit_result(batch, result)

        plan_path = self.settings.state_path.parent / f"batch-{batch['id']}.json"
        plan = [
            {
                "name": item["name"],
                "prompt": item["job"]["payload"]["prompt"],
                "duration_seconds": item["duration_seconds"],
                "count": item["job"]["payload"].get("count") or 1,
                "task_title": canonical_video_stem(item["job"]["payload"]),
            }
            for item in batch["items"]
        ]
        temporary = plan_path.with_suffix(".json.part")
        try:
            # The CLI intentionally accepts a plain list. Keep this on-disk file
            # small and non-sensitive: it contains the already-reviewed prompts.
            temporary.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
            temporary.replace(plan_path)
            result = await self._run(
                self._batch_command(batch, plan_path), operation=f"batch:{batch['id']}"
            )
        finally:
            temporary.unlink(missing_ok=True)
            plan_path.unlink(missing_ok=True)

        return self._apply_batch_submit_result(batch, result)

    def _apply_batch_submit_result(
        self, batch: dict[str, Any], result: CliRun
    ) -> dict[str, Any]:
        result_items = result.payload.get("items") if isinstance(result.payload, dict) else None
        if not isinstance(result_items, list):
            code, message = self._error(result)
            return self._stop_batch(batch, code, message, submitted_items=[])

        submitted_indices: set[int] = set()
        for entry in result_items:
            if not isinstance(entry, dict) or type(entry.get("index")) is not int:
                return self._stop_batch(
                    batch,
                    "BATCH_PROTOCOL_ERROR",
                    "MindSync CLI returned an invalid batch item result; remaining items were not submitted.",
                    submitted_items=submitted_indices,
                )
            index = entry["index"]
            if index in submitted_indices or index < 0 or index >= len(batch["items"]):
                return self._stop_batch(
                    batch,
                    "BATCH_PROTOCOL_ERROR",
                    "MindSync CLI returned duplicate or out-of-range batch item identities.",
                    submitted_items=submitted_indices,
                )
            task_id = entry.get("task_id")
            fingerprint = entry.get("result_fingerprint")
            if not isinstance(task_id, str) and not isinstance(fingerprint, str):
                return self._stop_batch(
                    batch,
                    "REMOTE_IDENTITY_MISSING",
                    "A submitted batch item did not return a safe remote identity.",
                    submitted_items=submitted_indices,
                )
            item = batch["items"][index]
            status_value = "downloading" if entry.get("status") == "completed" else "processing"
            self.store.update(
                item["job_id"],
                status_value=status_value,
                remote_task_id=task_id if isinstance(task_id, str) else None,
                result_fingerprint=fingerprint if isinstance(fingerprint, str) else None,
            )
            self.store.update_batch_item(batch["id"], index, status_value=status_value)
            self._queue.put_nowait(item["job_id"])
            submitted_indices.add(index)

        stopped = result.payload.get("stopped")
        if result.returncode != 0 or result.payload.get("ok") is not True or stopped:
            if isinstance(stopped, dict):
                code = str(stopped.get("code") or "SUBMISSION_UNKNOWN")
                message = str(stopped.get("message") or "Batch submission stopped before all items were confirmed.")
            else:
                code, message = self._error(result)
            return self._stop_batch(batch, code, message, submitted_items=submitted_indices)

        if len(submitted_indices) != len(batch["items"]):
            return self._stop_batch(
                batch,
                "BATCH_INCOMPLETE",
                "MindSync CLI returned fewer confirmed submissions than planned.",
                submitted_items=submitted_indices,
            )
        return self._refresh_batch_status(batch["id"])

    def _stop_batch(
        self,
        batch: dict[str, Any],
        code: str,
        message: str,
        *,
        submitted_items: set[int],
    ) -> dict[str, Any]:
        state = self._failure_state(code)
        batch_state = state if state in BATCH_TERMINAL_STATUSES else "failed"
        for item in batch["items"]:
            if item["item_index"] in submitted_items:
                continue
            job = self.store.get(item["job_id"])
            if job and job["status"] == "review_required":
                self._terminal(
                    job["id"],
                    "submission_unknown",
                    "BATCH_STOPPED",
                    "The batch stopped before this item could be submitted; do not retry it automatically.",
                )
                self.store.update_batch_item(batch["id"], item["item_index"], status_value="submission_unknown")
        updated = self.store.update_batch(
            batch["id"],
            status_value=batch_state,
            error_code=code,
            error_message=message,
        )
        return self.public_batch(updated)

    def _refresh_batch_status(self, batch_id: str) -> dict[str, Any]:
        batch = self.store.get_batch(batch_id)
        assert batch is not None
        for item in batch["items"]:
            if item["job"] and item["status"] != item["job"]["status"]:
                self.store.update_batch_item(batch_id, item["item_index"], status_value=item["job"]["status"])
        batch = self.store.get_batch(batch_id)
        assert batch is not None
        statuses = [item["job"]["status"] for item in batch["items"] if item["job"]]
        if any(state in {"submission_unknown", "auth_required", "page_drift"} for state in statuses):
            updated = self.store.update_batch(
                batch_id,
                status_value="submission_unknown",
                error_code="BATCH_ITEM_UNSAFE",
                error_message="At least one batch item cannot be safely tracked or resumed.",
            )
        elif any(state == "failed" for state in statuses):
            updated = self.store.update_batch(
                batch_id,
                status_value="failed",
                error_code="BATCH_ITEM_FAILED",
                error_message="At least one batch item failed.",
            )
        elif statuses and all(state == "completed" for state in statuses):
            updated = self.store.update_batch(batch_id, status_value="completed")
        else:
            updated = self.store.update_batch(batch_id, status_value="processing")
        return self.public_batch(updated)

    def _error(self, result: CliRun) -> tuple[str, str]:
        error = result.payload.get("error") if isinstance(result.payload, dict) else None
        if isinstance(error, dict):
            code = str(error.get("code") or "CLI_FAILED")
            message = str(error.get("message") or "MindSync CLI command failed.")
            return code, message
        return "CLI_FAILED", "MindSync CLI command failed."

    def _failure_state(self, code: str) -> str:
        if code in UNKNOWN_SUBMISSION_CODES:
            return "submission_unknown"
        if code.startswith("AUTH_"):
            return "auth_required"
        if code == "PAGE_DRIFT":
            return "page_drift"
        return "failed"

    def _output_path(self, job: dict[str, Any]) -> Path:
        count = job["payload"].get("count") or 1
        if count > 1:
            suffix = ".zip"
        elif job["kind"] in {"video", "subtitle_removal"}:
            suffix = ".mp4"
        else:
            # The final suffix is corrected from the verified media type after download.
            suffix = ".image"
        return self.settings.output_root / f"{job['id']}{suffix}"

    def _normalise_output_name(self, path: Path, media_type: str | None) -> Path:
        suffixes = {
            "image/png": ".png",
            "image/jpeg": ".jpg",
            "image/gif": ".gif",
            "image/webp": ".webp",
            "video/mp4": ".mp4",
            "video/webm": ".webm",
            "video/ogg": ".ogv",
            "application/zip": ".zip",
        }
        suffix = suffixes.get(media_type or "")
        if suffix is None or path.suffix == suffix:
            return path
        destination = path.with_suffix(suffix)
        if destination.exists():
            raise RuntimeError("output target already exists")
        path.replace(destination)
        return destination

    async def _submit_job(self, job: dict[str, Any]) -> dict[str, Any]:
        self.store.update(job["id"], status_value="submitting")
        result = await self._run(self._command(job, "generate"), operation=job["id"])
        if result.returncode != 0 or result.payload.get("ok") is not True:
            code, message = self._error(result)
            return self._terminal(job["id"], self._failure_state(code), code, message)
        remote_task_id = result.payload.get("task_id")
        result_fingerprint = result.payload.get("result_fingerprint")
        remote_status = result.payload.get("status")
        if not isinstance(remote_task_id, str) or not remote_task_id:
            if not isinstance(result_fingerprint, str) or not result_fingerprint:
                return self._terminal(
                    job["id"],
                    "submission_unknown",
                    "REMOTE_TASK_ID_MISSING",
                    "MindSync accepted submission but returned neither a task ID nor a stable result fingerprint; it will not retry.",
                )
            if remote_status == "failed":
                return self._terminal(
                    job["id"], "failed", "GENERATION_FAILED", "MindSync reported a failed task."
                )
            return self.store.update(
                job["id"],
                status_value="downloading" if remote_status == "completed" else "processing",
                result_fingerprint=result_fingerprint,
            )
        if remote_status == "failed":
            return self._terminal(job["id"], "failed", "GENERATION_FAILED", "MindSync reported a failed task.")
        return self.store.update(
            job["id"],
            status_value="processing",
            remote_task_id=remote_task_id,
            result_fingerprint=(
                result_fingerprint if isinstance(result_fingerprint, str) else None
            ),
        )

    async def _poll_job(self, job: dict[str, Any]) -> dict[str, Any]:
        if not job["remote_task_id"] and not job["result_fingerprint"]:
            return self._terminal(
                job["id"],
                "submission_unknown",
                "REMOTE_IDENTITY_MISSING",
                "A task ID or stable result fingerprint is required before status can be queried safely.",
            )
        result = await self._run(self._command(job, "status"), operation=job["id"])
        if result.returncode != 0 or result.payload.get("ok") is not True:
            code, message = self._error(result)
            return self._terminal(job["id"], self._failure_state(code), code, message)
        observed_fingerprint = result.payload.get("result_fingerprint")
        if not job["remote_task_id"] and observed_fingerprint != job["result_fingerprint"]:
            return self._terminal(
                job["id"],
                "submission_unknown",
                "REMOTE_RESULT_MISMATCH",
                "The latest MindSync result no longer matches the submitted task fingerprint; it will not download or retry.",
            )
        remote_status = result.payload.get("status")
        if remote_status == "completed":
            return self.store.update(job["id"], status_value="downloading")
        if remote_status == "failed":
            return self._terminal(job["id"], "failed", "GENERATION_FAILED", "MindSync reported a failed task.")
        return self.store.update(job["id"], status_value="processing")

    async def _download_job(self, job: dict[str, Any]) -> dict[str, Any]:
        if not job["remote_task_id"]:
            status_result = await self._run(
                self._command(job, "status"), operation=job["id"]
            )
            if status_result.returncode != 0 or status_result.payload.get("ok") is not True:
                code, message = self._error(status_result)
                return self._terminal(job["id"], self._failure_state(code), code, message)
            if (
                status_result.payload.get("status") != "completed"
                or status_result.payload.get("result_fingerprint") != job["result_fingerprint"]
            ):
                return self._terminal(
                    job["id"],
                    "submission_unknown",
                    "REMOTE_RESULT_MISMATCH",
                    "The latest completed MindSync result does not match the submitted task fingerprint.",
                )
        output = self._output_path(job)
        result = await self._run(
            self._command(job, "download", output=output), operation=job["id"]
        )
        if result.returncode != 0 or result.payload.get("ok") is not True:
            code, message = self._error(result)
            return self._terminal(job["id"], self._failure_state(code), code, message)
        result_path = Path(str(result.payload.get("path") or output))
        if not result_path.is_file() or result_path.stat().st_size <= 0:
            return self._terminal(
                job["id"], "failed", "DOWNLOAD_EMPTY", "MindSync CLI did not produce a usable output file."
            )
        media_type = result.payload.get("media_type")
        try:
            result_path = self._normalise_output_name(result_path, media_type)
        except OSError as exc:
            return self._terminal(job["id"], "failed", "OUTPUT_RENAME_FAILED", str(exc))
        return self.store.update(
            job["id"],
            status_value="completed",
            result_path=str(result_path),
            media_type=str(media_type) if media_type else mimetypes.guess_type(result_path.name)[0],
            result_bytes=result_path.stat().st_size,
        )

    async def process_job(self, job_id: str) -> None:
        self._active_job_ids.add(job_id)
        poll_attempt = 0
        try:
            while True:
                job = self.store.get(job_id)
                if job is None or job["status"] in TERMINAL_STATUSES:
                    return
                if job["status"] == "queued":
                    await self._submit_job(job)
                    continue
                if job["status"] == "processing":
                    updated = await self._poll_job(job)
                    if updated["status"] == "processing":
                        delay = min(
                            self.settings.poll_seconds,
                            self.settings.poll_initial_seconds * (2 ** min(poll_attempt, 3)),
                        )
                        poll_attempt += 1
                        await asyncio.sleep(delay)
                    continue
                if job["status"] == "downloading":
                    await self._download_job(job)
                    continue
                self._terminal(
                    job_id,
                    "submission_unknown",
                    "UNEXPECTED_JOB_STATE",
                    f"Bridge encountered an unsafe job state: {job['status']}",
                )
                return
        finally:
            self._active_job_ids.discard(job_id)
            self._refresh_parent_batch_for_job(job_id)

    def _refresh_parent_batch_for_job(self, job_id: str) -> None:
        batch_id = self.store.batch_for_job(job_id)
        if batch_id is not None:
            self._refresh_batch_status(batch_id)

    async def process_next(self) -> None:
        job_id = await self._queue.get()
        try:
            if job_id is not None:
                await self.process_job(job_id)
        finally:
            self._queue.task_done()

    async def _worker_loop(self) -> None:
        while True:
            job_id = await self._queue.get()
            try:
                if job_id is None:
                    return
                existing = self._job_tasks.get(job_id)
                if existing is None or existing.done():
                    task = asyncio.create_task(
                        self.process_job(job_id), name=f"mindsync-job:{job_id}"
                    )
                    self._job_tasks[job_id] = task
                    task.add_done_callback(
                        lambda _task, key=job_id: self._job_tasks.pop(key, None)
                    )
            finally:
                self._queue.task_done()


def _validate_idempotency_key(value: str | None) -> str:
    if value is None or not value.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Idempotency-Key header is required.",
        )
    key = value.strip()
    if len(key) > 200:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Idempotency-Key must be at most 200 characters.",
        )
    return key


def create_app(
    settings: BridgeSettings | None = None,
    *,
    runner: CliRunner | None = None,
    semantic_runner: SemanticRunner | None = None,
    start_worker: bool = True,
) -> FastAPI:
    bridge = MindSyncBridge(settings or BridgeSettings.from_environment(), runner=runner)
    feishu_extractor = FeishuExtractor(
        bridge.settings.state_path.parent / "feishu-extracts"
    )
    xlsx_script_extractor = LocalXlsxScriptExtractor(
        bridge.settings.input_root,
        bridge.settings.state_path.parent / "feishu-extracts",
    )
    prompt_compiler = PromptCompiler(
        bridge.settings.state_path.parent,
        runner=semantic_runner,
        allowed_roots=bridge.settings.asset_roots,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if start_worker:
            await bridge.start()
        try:
            yield
        finally:
            await bridge.stop()

    app = FastAPI(
        title="MindSync Local Bridge",
        version=BRIDGE_VERSION,
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.bridge = bridge

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return bridge.health()

    @app.post("/v1/feishu/extract")
    async def extract_feishu(body: FeishuExtractRequest) -> dict[str, Any]:
        """Read a Feishu Sheet/Doc/Wiki item into a review-only local plan."""
        try:
            return await asyncio.to_thread(feishu_extractor.extract, body)
        except FeishuError as exc:
            raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": exc.message}) from exc
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc

    @app.post("/v1/xlsx/extract")
    async def extract_xlsx_scripts(body: XlsxScriptExtractRequest) -> dict[str, Any]:
        """Read only talking-head rows from an allowed local XLSX workbook."""
        try:
            return await asyncio.to_thread(xlsx_script_extractor.extract, body)
        except XlsxScriptError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"code": exc.code, "message": exc.message},
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
            ) from exc

    @app.post("/v1/scripts/compile", status_code=status.HTTP_201_CREATED)
    async def compile_script(body: ScriptCompileRequest) -> dict[str, Any]:
        """Compile semantic script annotations into a review-only prompt plan."""
        try:
            result = await asyncio.to_thread(prompt_compiler.compile, body)
        except CompilerError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"code": exc.code, "message": exc.message},
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
            ) from exc
        payload = result.model_dump(mode="json")
        payload["get_url"] = f"/v1/scripts/compilations/{result.id}"
        return payload

    @app.get("/v1/scripts/compilations/{compilation_id}")
    async def get_compilation(compilation_id: str) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(prompt_compiler.load, compilation_id)
        except CompilerError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"code": exc.code, "message": exc.message},
            ) from exc

    @app.post("/v1/feishu/video-batches/prepare", status_code=status.HTTP_201_CREATED)
    async def prepare_feishu_batch(
        body: FeishuVideoBatchPrepareRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, Any]:
        key = _validate_idempotency_key(idempotency_key)
        try:
            plan = feishu_extractor.load(body.extract_id)
            batch, created = await bridge.prepare_feishu_video_batch(
                plan, body, key, prompt_compiler
            )
        except FeishuError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"code": exc.code, "message": exc.message},
            ) from exc
        except CompilerError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"code": exc.code, "message": exc.message},
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
            ) from exc
        response = bridge.public_batch(batch, idempotent_replay=not created)
        response["prepared"] = created
        return response

    @app.post("/v1/jobs", status_code=status.HTTP_202_ACCEPTED)
    async def create_job(
        body: JobRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, Any]:
        key = _validate_idempotency_key(idempotency_key)
        try:
            job, created = await bridge.submit(body, key)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
        response = bridge.public_job(job, idempotent_replay=not created)
        response["submitted"] = created
        return response

    @app.post("/v1/batches/prepare", status_code=status.HTTP_201_CREATED)
    async def prepare_batch(
        body: VideoBatchPrepareRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, Any]:
        key = _validate_idempotency_key(idempotency_key)
        try:
            batch, created = await bridge.prepare_video_batch(body, key)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
        response = bridge.public_batch(batch, idempotent_replay=not created)
        response["prepared"] = created
        return response

    @app.post("/v1/batches/{batch_id}/submit", status_code=status.HTTP_202_ACCEPTED)
    async def submit_batch(batch_id: str, body: BatchSubmitRequest) -> dict[str, Any]:
        try:
            return await bridge.submit_video_batch(batch_id, confirm=body.confirm)
        except KeyError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="batch not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    @app.post("/v1/batches/{batch_id}/stage")
    async def stage_batch(
        batch_id: str, body: BatchStageRequest
    ) -> dict[str, Any]:
        try:
            staged = await bridge.stage_video_batch(
                batch_id, allow_upload=body.allow_upload
            )
            batch = bridge.get_batch(batch_id)
            if batch is None:
                raise KeyError(batch_id)
            response = bridge.public_batch(batch)
            response["preview"] = staged
            response["staged"] = True
            return response
        except KeyError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="batch not found"
            ) from exc
        except mindsync_cli.CliError as exc:
            detail: dict[str, Any] = {"code": exc.code, "message": str(exc)}
            if exc.details:
                detail["details"] = dict(exc.details)
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=detail,
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=str(exc)
            ) from exc

    @app.delete("/v1/batches/{batch_id}/stage")
    async def cancel_batch_stage(batch_id: str) -> dict[str, Any]:
        try:
            return await bridge.cancel_video_batch_stage(batch_id)
        except KeyError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="batch not found"
            ) from exc

    @app.get("/v1/batches/{batch_id}/preview")
    async def get_batch_preview(batch_id: str) -> FileResponse:
        batch = bridge.get_batch(batch_id)
        if batch is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="batch not found"
            )
        preview = (
            bridge.settings.output_root
            / "previews"
            / f"batch-{batch_id}-before-submit.png"
        ).resolve()
        if not preview.is_file():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="batch preview has not been staged",
            )
        return FileResponse(preview, media_type="image/png", filename=preview.name)

    @app.get("/v1/batches/{batch_id}")
    async def get_batch(batch_id: str) -> dict[str, Any]:
        batch = bridge.get_batch(batch_id)
        if batch is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="batch not found")
        return bridge.public_batch(batch)

    @app.get("/v1/jobs/{job_id}")
    async def get_job(job_id: str) -> dict[str, Any]:
        job = bridge.get(job_id)
        if job is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job not found")
        return bridge.public_job(job)

    @app.get("/v1/jobs/{job_id}/file")
    async def get_job_file(job_id: str, request: Request) -> FileResponse:
        job = bridge.get(job_id)
        if job is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job not found")
        if job["status"] != "completed" or not job["result_path"]:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="job has no completed result file",
            )
        path = Path(job["result_path"])
        if not path.is_file():
            raise HTTPException(status_code=status.HTTP_410_GONE, detail="result file is unavailable")
        return FileResponse(
            path,
            media_type=job["media_type"] or "application/octet-stream",
            filename=path.name,
        )

    return app


def main() -> None:
    """Run the loopback-only service used by the n8n canvas."""
    import uvicorn

    port = int(os.environ.get("MINDSYNC_BRIDGE_PORT", "8787"))
    uvicorn.run(create_app(), host="127.0.0.1", port=port, log_level="info")


if __name__ == "__main__":  # pragma: no cover
    main()

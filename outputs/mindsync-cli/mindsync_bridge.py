#!/usr/bin/env python3
"""Loopback-only job bridge for the local MindSync CLI.

The bridge deliberately keeps one queued worker.  MindSync page history is
account scoped, so running tasks for the same browser profile concurrently can
bind a download to the wrong task.  This module does not inspect credentials;
it invokes the existing ``mindsync`` CLI with a configured profile path.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import mimetypes
import os
import re
import sqlite3
import subprocess
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal
from uuid import uuid4

from fastapi import FastAPI, Header, HTTPException, Request, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator

import mindsync_cli
from mindsync_feishu import FeishuError, FeishuExtractRequest, FeishuExtractor


BRIDGE_VERSION = "0.4.0"
PROJECT_ROOT = Path(__file__).resolve().parent
WORKSPACE_ROOT = PROJECT_ROOT.parent.parent
DEFAULT_CANVAS_ROOT = WORKSPACE_ROOT / "work" / "mindsync-canvas"
DEFAULT_ASSET_ROOT = WORKSPACE_ROOT / "outputs" / "mindsync-assets"
DEFAULT_OUTPUT_ROOT = WORKSPACE_ROOT / "outputs" / "mindsync-canvas"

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
SUBTITLE_VIDEO_SUFFIXES = {".mp4", ".mov"}


class JobRequest(BaseModel):
    """Public loopback API request.  Extra fields are rejected deliberately."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["video", "image", "subtitle_removal"]
    prompt: str = Field(default="", max_length=10_000)
    ip_role: str | None = Field(default=None, min_length=1, max_length=80)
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


@dataclass(frozen=True)
class BridgeSettings:
    cli_path: Path
    profile_path: Path
    state_path: Path
    input_root: Path
    asset_root: Path
    output_root: Path
    poll_seconds: float = 15.0
    poll_initial_seconds: float = 3.0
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
            poll_seconds=max(1.0, float(os.environ.get("MINDSYNC_POLL_SECONDS", "15"))),
            poll_initial_seconds=max(
                1.0, float(os.environ.get("MINDSYNC_POLL_INITIAL_SECONDS", "3"))
            ),
            timeout_ms=max(1_000, int(os.environ.get("MINDSYNC_TIMEOUT_MS", "20000"))),
            command_timeout_seconds=max(
                30, int(os.environ.get("MINDSYNC_COMMAND_TIMEOUT_SECONDS", "360"))
            ),
            headless=os.environ.get("MINDSYNC_HEADLESS", "1") == "1",
        )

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
                return batch, False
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
        self._batch_tasks: dict[str, asyncio.Task[None]] = {}
        self._active_job_id: str | None = None
        # The CLI also holds a profile-level cross-process lock, but the
        # Bridge must queue calls before they reach it.  Otherwise a regular
        # status/download command can time out behind a long batch browser
        # session and be recorded as a task failure instead of simply waiting.
        # This lock is deliberately held per CLI invocation, not while a job
        # is sleeping between polls, so a batch keeps its single submission
        # session while completed work can still be downloaded between polls.
        self._account_lock = asyncio.Lock()
        self._account_operation: str | None = None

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
                payload["kind"], payload["asset_query"] or payload["prompt"], payload["asset_limit"]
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
        return {
            "ok": True,
            "bridge_version": BRIDGE_VERSION,
            "cli_version": mindsync_cli.__version__,
            "cli_exists": self.settings.cli_path.is_file(),
            "worker_running": self._worker is not None and not self._worker.done(),
            "active_job_id": self._active_job_id,
            "account_busy": self._account_lock.locked(),
            "account_operation": self._account_operation,
            "queued_jobs": len(self.store.list_statuses({"queued"})),
            "batch_submitting": len(self.store.batch_inflight()),
            "headless": self.settings.headless,
            "poll_initial_seconds": self.settings.poll_initial_seconds,
            "poll_max_seconds": self.settings.poll_seconds,
            "profile_path": str(self.settings.profile_path),
            "input_root": str(self.settings.input_root),
            "output_root": str(self.settings.output_root),
            "feishu_extractor": {
                "configured": bool(os.environ.get("FEISHU_APP_ID") and os.environ.get("FEISHU_APP_SECRET")),
                "read_only": True,
                "supported_links": ["sheets", "docx", "docs", "wiki"],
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
        return {
            "id": batch["id"],
            "status": batch["status"],
            "ip_role": payload["ip_role"],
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
            "idempotent_replay": idempotent_replay,
        }

    def _is_allowed(self, path: Path) -> bool:
        for root in (self.settings.input_root.resolve(), self.settings.asset_root.resolve()):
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
                    "asset must be inside the configured input root or MindSync asset root."
                )
            resolved.append(str(candidate))
        return resolved

    @staticmethod
    def _asset_tokens(value: str) -> list[str]:
        return [token for token in re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]", value.lower()) if token]

    def _select_assets(self, kind: str, query: str, limit: int) -> list[str]:
        """Choose only recent, allowed media files; never reads outside the two roots."""
        if limit <= 0:
            return []
        suffixes = VIDEO_ASSET_SUFFIXES if kind == "video" else IMAGE_ASSET_SUFFIXES
        query_tokens = self._asset_tokens(query)
        candidates: list[tuple[int, float, Path]] = []
        for root in (self.settings.input_root, self.settings.asset_root):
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
                haystack = resolved.stem.lower()
                score = sum(3 for token in query_tokens if token in haystack)
                candidates.append((score, modified, resolved))
        candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
        if query_tokens and (not candidates or candidates[0][0] == 0):
            return []
        return [str(path) for _, _, path in candidates[:limit]]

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
            # Give the page a short, bounded window to expose its remote task
            # ID.  A one-second wait commonly returns no ID and would make an
            # otherwise successful paid submission impossible to track safely.
            argv.extend(["--confirm", "--wait-seconds", "30"])
        elif action == "status":
            if job["remote_task_id"]:
                argv.extend(["--task-id", job["remote_task_id"]])
            elif payload["kind"] == "subtitle_removal" and job["result_fingerprint"]:
                argv.extend(["--result-fingerprint", job["result_fingerprint"]])
        elif action == "download":
            assert output is not None
            if job["remote_task_id"]:
                argv.extend(["--task-id", job["remote_task_id"]])
            elif payload["kind"] == "subtitle_removal" and job["result_fingerprint"]:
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
        async with self._account_lock:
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

    async def _run_batch_submit(self, batch: dict[str, Any]) -> dict[str, Any]:
        plan_path = self.settings.state_path.parent / f"batch-{batch['id']}.json"
        plan = [
            {
                "name": item["name"],
                "prompt": item["job"]["payload"]["prompt"],
                "duration_seconds": item["duration_seconds"],
                "count": item["job"]["payload"].get("count") or 1,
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
        self._active_job_id = job_id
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
            self._active_job_id = None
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
                await self.process_job(job_id)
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
    start_worker: bool = True,
) -> FastAPI:
    bridge = MindSyncBridge(settings or BridgeSettings.from_environment(), runner=runner)
    feishu_extractor = FeishuExtractor(
        bridge.settings.state_path.parent / "feishu-extracts"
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

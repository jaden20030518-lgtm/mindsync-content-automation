"""Local delivery service for completed MindSync videos.

The service consumes completed Bridge jobs and completion events emitted by a
small userscript running in the user's existing Quark session.  It never opens
a second MindSync browser profile.  Every video is copied into a managed output
directory, deduplicated by content hash, and imported into the currently open
Jianying draft through the application's Import command.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import zipfile
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

from fastapi import FastAPI, Header, HTTPException, Response, status
from pydantic import BaseModel, Field
from watchfiles import awatch


DELIVERY_VERSION = "0.4.0"
LOGGER = logging.getLogger("mindsync.delivery")
WORKSPACE_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CANVAS_ROOT = WORKSPACE_ROOT / "work" / "mindsync-canvas"
DEFAULT_BRIDGE_STATE = DEFAULT_CANVAS_ROOT / "state" / "jobs.sqlite3"
DEFAULT_STATE_PATH = DEFAULT_CANVAS_ROOT / "state" / "delivery.sqlite3"
DEFAULT_OUTPUT_ROOT = WORKSPACE_ROOT / "outputs" / "mindsync-delivery"
VIDEO_SUFFIXES = {".mp4", ".mov", ".webm"}
DOWNLOAD_SUFFIXES = VIDEO_SUFFIXES | {".zip"}
DOWNLOAD_NAME_RE = re.compile(
    r"(?:video-generation|seedance)[-_](?P<task_id>\d+)(?:[-_].*)?\.(?:mp4|mov|webm|zip)$",
    re.IGNORECASE,
)
ACTIVE_STATUSES = {"ready", "waiting_idle", "waiting_editor", "waiting_permission"}
TERMINAL_STATUSES = {"completed", "failed", "import_unknown", "baseline"}
MAX_IMPORT_ATTEMPTS = 3
IMPORT_RETRY_SECONDS = (30.0, 120.0)
SAFE_ROLE_RE = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff.-]+")
NUMBERED_TALKING_HEAD_RE = re.compile(
    r"^(?P<date>\d{4})_(?P<role>.+)_口播(?P<number>\d+)$"
)


class QuarkCompletion(BaseModel):
    event_id: str = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    fingerprint: str = Field(min_length=8, max_length=128)
    title: str = Field(default="MindSync 视频", max_length=2_000)
    completed_at_text: str = Field(default="", max_length=100)
    download_clicked_at_ms: int | None = Field(default=None, ge=0)
    result_count: int = Field(default=1, ge=1, le=10)
    ip_role: str | None = Field(default=None, min_length=1, max_length=80)


@dataclass(frozen=True)
class DeliverySettings:
    state_path: Path
    bridge_state_path: Path
    output_root: Path
    download_roots: tuple[Path, ...]
    token_path: Path
    scan_seconds: float = 0.5
    download_settle_seconds: float = 0.1
    download_timeout_seconds: float = 600.0
    idle_seconds: float = 0.0
    command_timeout_seconds: float = 30.0
    import_verify_seconds: float = 3.0
    target_remote_task_id: str | None = None
    jianying_app_path: Path = Path("/Applications/VideoFusion-macOS.app")
    jianying_process_name: str = "剪映专业版"
    jianying_projects_root: Path = Path.home() / "Movies/JianyingPro/User Data/Projects/com.lveditor.draft"

    @classmethod
    def from_environment(cls) -> "DeliverySettings":
        canvas_root = Path(
            os.environ.get("MINDSYNC_CANVAS_ROOT", DEFAULT_CANVAS_ROOT)
        ).expanduser().resolve()
        raw_roots = os.environ.get("MINDSYNC_DOWNLOAD_ROOTS")
        if raw_roots:
            roots = tuple(
                Path(value).expanduser().resolve()
                for value in raw_roots.split(os.pathsep)
                if value.strip()
            )
        else:
            roots = (
                (Path.home() / "Downloads" / "Quark_Download").resolve(),
                (Path.home() / "Downloads").resolve(),
            )
        return cls(
            state_path=Path(
                os.environ.get("MINDSYNC_DELIVERY_STATE", canvas_root / "state" / "delivery.sqlite3")
            ).expanduser().resolve(),
            bridge_state_path=Path(
                os.environ.get("MINDSYNC_BRIDGE_STATE", canvas_root / "state" / "jobs.sqlite3")
            ).expanduser().resolve(),
            output_root=Path(
                os.environ.get("MINDSYNC_DELIVERY_OUTPUT", DEFAULT_OUTPUT_ROOT)
            ).expanduser().resolve(),
            download_roots=roots,
            token_path=Path(
                os.environ.get("MINDSYNC_DELIVERY_TOKEN_FILE", canvas_root / "state" / "delivery-token")
            ).expanduser().resolve(),
            scan_seconds=max(0.1, float(os.environ.get("MINDSYNC_DELIVERY_SCAN_SECONDS", "0.5"))),
            download_settle_seconds=max(
                0.0, float(os.environ.get("MINDSYNC_DOWNLOAD_SETTLE_SECONDS", "0.1"))
            ),
            download_timeout_seconds=max(
                30.0, float(os.environ.get("MINDSYNC_DOWNLOAD_TIMEOUT_SECONDS", "600"))
            ),
            idle_seconds=max(0.0, float(os.environ.get("MINDSYNC_IMPORT_IDLE_SECONDS", "0"))),
            command_timeout_seconds=max(
                5.0, float(os.environ.get("MINDSYNC_IMPORT_TIMEOUT_SECONDS", "30"))
            ),
            import_verify_seconds=max(
                0.0, float(os.environ.get("MINDSYNC_IMPORT_VERIFY_SECONDS", "3"))
            ),
            target_remote_task_id=(
                os.environ.get("MINDSYNC_DELIVERY_TASK_ID", "").strip() or None
            ),
            jianying_projects_root=Path(
                os.environ.get(
                    "MINDSYNC_JIANYING_PROJECTS_ROOT",
                    Path.home() / "Movies/JianyingPro/User Data/Projects/com.lveditor.draft",
                )
            ).expanduser().resolve(),
        )

    def prepare(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.output_root.mkdir(parents=True, exist_ok=True)
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        for root in self.download_roots:
            root.mkdir(parents=True, exist_ok=True)


class DeliveryStore:
    def __init__(self, path: Path) -> None:
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS deliveries (
                id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                external_id TEXT NOT NULL UNIQUE,
                remote_task_id TEXT,
                fingerprint TEXT,
                ip_role TEXT,
                title TEXT NOT NULL,
                source_path TEXT,
                managed_path TEXT,
                media_sha256 TEXT,
                status TEXT NOT NULL,
                error_code TEXT,
                error_message TEXT,
                duplicate_of TEXT,
                result_count INTEGER NOT NULL DEFAULT 1,
                download_requested_at REAL,
                import_attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt_at REAL,
                notified_ready INTEGER NOT NULL DEFAULT 0,
                notified_terminal INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                FOREIGN KEY(duplicate_of) REFERENCES deliveries(id)
            );
            CREATE INDEX IF NOT EXISTS deliveries_status_idx
                ON deliveries(status, created_at);
            CREATE INDEX IF NOT EXISTS deliveries_hash_idx
                ON deliveries(media_sha256, status);
            CREATE TABLE IF NOT EXISTS delivery_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        columns = {
            str(row[1]) for row in self._connection.execute("PRAGMA table_info(deliveries)")
        }
        if "import_attempts" not in columns:
            self._connection.execute(
                "ALTER TABLE deliveries ADD COLUMN import_attempts INTEGER NOT NULL DEFAULT 0"
            )
        if "next_attempt_at" not in columns:
            self._connection.execute(
                "ALTER TABLE deliveries ADD COLUMN next_attempt_at REAL"
            )
        if "ip_role" not in columns:
            self._connection.execute("ALTER TABLE deliveries ADD COLUMN ip_role TEXT")
        self._connection.commit()

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    @staticmethod
    def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return dict(row) if row is not None else None

    def get(self, delivery_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._row(
                self._connection.execute(
                    "SELECT * FROM deliveries WHERE id = ?", (delivery_id,)
                ).fetchone()
            )

    def get_external(self, external_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._row(
                self._connection.execute(
                    "SELECT * FROM deliveries WHERE external_id = ?", (external_id,)
                ).fetchone()
            )

    def list(self, statuses: set[str] | None = None, *, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            if statuses:
                placeholders = ",".join("?" for _ in statuses)
                rows = self._connection.execute(
                    f"SELECT * FROM deliveries WHERE status IN ({placeholders}) "
                    "ORDER BY created_at ASC LIMIT ?",
                    (*sorted(statuses), limit),
                ).fetchall()
            else:
                rows = self._connection.execute(
                    "SELECT * FROM deliveries ORDER BY created_at DESC LIMIT ?", (limit,)
                ).fetchall()
            return [dict(row) for row in rows]

    def next_actionable(
        self, statuses: set[str], *, remote_task_id: str | None = None
    ) -> dict[str, Any] | None:
        placeholders = ",".join("?" for _ in statuses)
        target_clause = " AND remote_task_id = ?" if remote_task_id else ""
        params: list[Any] = [*sorted(statuses), time.time()]
        if remote_task_id:
            params.append(remote_task_id)
        with self._lock:
            return self._row(
                self._connection.execute(
                    f"SELECT * FROM deliveries WHERE status IN ({placeholders}) "
                    "AND (next_attempt_at IS NULL OR next_attempt_at <= ?) "
                    f"{target_clause} ORDER BY created_at ASC LIMIT 1",
                    tuple(params),
                ).fetchone()
            )

    def create(
        self,
        *,
        source: str,
        external_id: str,
        title: str,
        status_value: str,
        remote_task_id: str | None = None,
        fingerprint: str | None = None,
        ip_role: str | None = None,
        source_path: str | None = None,
        result_count: int = 1,
        download_requested_at: float | None = None,
    ) -> tuple[dict[str, Any], bool]:
        with self._lock:
            existing = self.get_external(external_id)
            if existing is not None:
                return existing, False
            now = time.time()
            delivery_id = uuid4().hex
            self._connection.execute(
                """
                INSERT INTO deliveries (
                    id, source, external_id, remote_task_id, fingerprint, ip_role, title,
                    source_path, status, result_count, download_requested_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    delivery_id,
                    source,
                    external_id,
                    remote_task_id,
                    fingerprint,
                    ip_role,
                    title,
                    source_path,
                    status_value,
                    result_count,
                    download_requested_at,
                    now,
                    now,
                ),
            )
            self._connection.commit()
            created = self.get(delivery_id)
            assert created is not None
            return created, True

    def update(self, delivery_id: str, **values: Any) -> dict[str, Any]:
        allowed = {
            "remote_task_id",
            "ip_role",
            "source_path",
            "managed_path",
            "media_sha256",
            "status",
            "error_code",
            "error_message",
            "duplicate_of",
            "notified_ready",
            "notified_terminal",
            "import_attempts",
            "next_attempt_at",
        }
        assignments = []
        params: list[Any] = []
        for key, value in values.items():
            if key not in allowed:
                raise ValueError(f"unsupported delivery field: {key}")
            assignments.append(f"{key} = ?")
            params.append(value)
        assignments.append("updated_at = ?")
        params.extend((time.time(), delivery_id))
        with self._lock:
            self._connection.execute(
                f"UPDATE deliveries SET {', '.join(assignments)} WHERE id = ?", tuple(params)
            )
            self._connection.commit()
            updated = self.get(delivery_id)
            if updated is None:
                raise KeyError(delivery_id)
            return updated

    def completed_with_hash(self, digest: str, *, exclude_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._row(
                self._connection.execute(
                    "SELECT * FROM deliveries WHERE media_sha256 = ? AND status = 'completed' "
                    "AND id <> ? ORDER BY updated_at ASC LIMIT 1",
                    (digest, exclude_id),
                ).fetchone()
            )

    def claimed_source_paths(self) -> set[str]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT source_path FROM deliveries WHERE source_path IS NOT NULL"
            ).fetchall()
            return {str(row[0]) for row in rows}

    def get_meta(self, key: str) -> str | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT value FROM delivery_meta WHERE key = ?", (key,)
            ).fetchone()
            return str(row[0]) if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._connection.execute(
                "INSERT INTO delivery_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
            self._connection.commit()

    def resume_paused_imports(self) -> int:
        with self._lock:
            cursor = self._connection.execute(
                "UPDATE deliveries SET status = 'ready', error_code = NULL, "
                "error_message = NULL, import_attempts = 0, next_attempt_at = NULL, "
                "updated_at = ? WHERE status = 'failed' AND error_code = 'MANUAL_UI_TEST'",
                (time.time(),),
            )
            self._connection.commit()
            return int(cursor.rowcount)


class Importer(Protocol):
    def probe(self) -> tuple[bool, str | None, str | None]: ...

    def import_file(self, path: Path) -> tuple[bool, str | None, str | None]: ...


class Notifier(Protocol):
    def notify(self, title: str, message: str) -> None: ...


def _run_command(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


class MacOSNotifier:
    def __init__(self, timeout: float = 5.0) -> None:
        self.timeout = timeout

    def notify(self, title: str, message: str) -> None:
        if sys.platform != "darwin":
            return
        script = "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run"
        try:
            _run_command(["osascript", "-e", script, title, message], self.timeout)
        except (OSError, subprocess.SubprocessError):
            return


class JianyingImporter:
    def __init__(self, settings: DeliverySettings) -> None:
        self.settings = settings

    def _idle_seconds(self) -> float | None:
        try:
            result = _run_command(
                ["ioreg", "-c", "IOHIDSystem", "-d", "4"],
                self.settings.command_timeout_seconds,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        match = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', result.stdout)
        return int(match.group(1)) / 1_000_000_000 if match else None

    def _run_applescript(self, script: str, *args: str) -> subprocess.CompletedProcess[str]:
        return _run_command(
            ["osascript", "-e", script, *args], self.settings.command_timeout_seconds
        )

    def probe(self) -> tuple[bool, str | None, str | None]:
        if sys.platform != "darwin":
            return False, "UNSUPPORTED_PLATFORM", "剪映自动导入仅支持 macOS。"
        idle = self._idle_seconds()
        if idle is not None and idle < self.settings.idle_seconds:
            return False, "USER_ACTIVE", f"等待键鼠空闲 {self.settings.idle_seconds:g} 秒后导入。"
        process_name = self.settings.jianying_process_name
        script = """
on run argv
    set processName to item 1 of argv
    tell application "System Events"
        if not (exists process processName) then return "NOT_RUNNING"
        tell process processName
            if not (exists window 1) then return "NO_WINDOW"
            return "READY"
        end tell
    end tell
end run
"""
        try:
            result = self._run_applescript(script, process_name)
        except (OSError, subprocess.SubprocessError) as exc:
            return False, "ACCESSIBILITY_ERROR", str(exc)
        output = result.stdout.strip()
        error = result.stderr.strip()
        if result.returncode != 0:
            if "not allowed assistive access" in error.lower() or "不允许辅助访问" in error:
                return False, "ACCESSIBILITY_REQUIRED", "需要为运行服务的终端授予辅助功能权限。"
            return False, "EDITOR_PROBE_FAILED", error or "无法读取剪映窗口。"
        if output == "READY":
            return True, None, None
        if output == "NOT_RUNNING":
            return False, "EDITOR_NOT_RUNNING", "剪映尚未打开。"
        return False, "DRAFT_NOT_OPEN", "剪映未打开草稿编辑器。"

    def already_contains(self, *paths: Path) -> bool:
        candidates: set[str] = set()
        candidate_names: set[str] = set()
        candidate_task_ids: set[str] = set()
        for path in paths:
            if path:
                expanded = path.expanduser()
                candidates.add(str(expanded))
                candidates.add(str(expanded.resolve()))
                candidate_names.add(expanded.name)
                task_id = _task_id_from_filename(expanded)
                if task_id:
                    candidate_task_ids.add(task_id)
        root = self.settings.jianying_projects_root
        if not candidates or not root.is_dir():
            return False
        try:
            projects = [path for path in root.iterdir() if (path / ".locked").is_file()]
        except OSError:
            return False
        for project in projects:
            documents = [
                project / "draft_info.json",
                project / "draft_meta_info.json",
                project / "Timelines" / "project.json",
                *project.glob("subdraft/*/draft_content.json"),
            ]
            for document in documents:
                try:
                    data = json.loads(document.read_text(encoding="utf-8"))
                except (OSError, UnicodeError, json.JSONDecodeError):
                    continue
                stack = [data]
                while stack:
                    item = stack.pop()
                    if isinstance(item, str):
                        if item in candidates:
                            return True
                        item_path = Path(item)
                        if item_path.name in candidate_names:
                            return True
                        item_task_id = _task_id_from_filename(item_path)
                        if item_task_id and item_task_id in candidate_task_ids:
                            return True
                    elif isinstance(item, dict):
                        stack.extend(item.values())
                    elif isinstance(item, list):
                        stack.extend(item)
        return False

    def import_file(self, path: Path) -> tuple[bool, str | None, str | None]:
        process_name = self.settings.jianying_process_name
        script = """
on run argv
    set processName to item 1 of argv
    set mediaPath to item 2 of argv
    tell application "System Events"
        if not (exists process processName) then error "Jianying is not running"
        tell process processName
            set frontmost to true
            set originalWindowCount to count of windows
            set {windowX, windowY} to position of window 1
            set chooserOpen to false
            set chooserWindow to missing value
            keystroke "i" using command down
            repeat 12 times
                try
                    if exists sheet 1 of window 1 then
                        set chooserOpen to true
                        set chooserWindow to sheet 1 of window 1
                    end if
                end try
                repeat with appWindow in windows
                    try
                        set windowName to name of appWindow as text
                        if windowName is "打开" or windowName is "Open" then
                            set chooserOpen to true
                            set chooserWindow to appWindow
                        end if
                    end try
                    try
                        if (value of attribute "AXIdentifier" of appWindow as text) is "open-panel" then
                            set chooserOpen to true
                            set chooserWindow to appWindow
                        end if
                    end try
                end repeat
                if chooserOpen then exit repeat
                delay 0.15
            end repeat
            if not chooserOpen then
                click at {windowX + 31, windowY + 48}
                delay 0.5
                click at {windowX + 140, windowY + 98}
                repeat 12 times
                    try
                        if exists sheet 1 of window 1 then
                            set chooserOpen to true
                            set chooserWindow to sheet 1 of window 1
                        end if
                    end try
                    repeat with appWindow in windows
                        try
                            set windowName to name of appWindow as text
                            if windowName is "打开" or windowName is "Open" then
                                set chooserOpen to true
                                set chooserWindow to appWindow
                            end if
                        end try
                        try
                            if (value of attribute "AXIdentifier" of appWindow as text) is "open-panel" then
                                set chooserOpen to true
                                set chooserWindow to appWindow
                            end if
                        end try
                    end repeat
                    if chooserOpen then exit repeat
                    delay 0.15
                end repeat
            end if
            if not chooserOpen then return "CHOOSER_NOT_OPEN"
            set savedClipboard to the clipboard
            set the clipboard to mediaPath
            keystroke "g" using {command down, shift down}
            delay 0.4
            keystroke "a" using command down
            keystroke "v" using command down
            delay 0.1
            set the clipboard to savedClipboard
            key code 36
            delay 0.7
            set importClicked to false
            repeat 10 times
                try
                    click button "导入" of chooserWindow
                    set importClicked to true
                end try
                if not importClicked then
                    try
                        click button "打开" of chooserWindow
                        set importClicked to true
                    end try
                end if
                if not importClicked then
                    try
                        click button "Open" of chooserWindow
                        set importClicked to true
                    end try
                end if
                if importClicked then exit repeat
                delay 0.2
            end repeat
            if not importClicked then return "IMPORT_NOT_CONFIRMED"
            repeat 40 times
                delay 0.25
                set chooserStillOpen to false
                try
                    if (count of windows) > originalWindowCount then set chooserStillOpen to true
                end try
                try
                    if exists sheet 1 of window 1 then set chooserStillOpen to true
                end try
                repeat with appWindow in windows
                    try
                        set windowName to name of appWindow as text
                        if windowName is "打开" or windowName is "Open" then set chooserStillOpen to true
                    end try
                    try
                        if (value of attribute "AXIdentifier" of appWindow as text) is "open-panel" then set chooserStillOpen to true
                    end try
                end repeat
                if not chooserStillOpen then return "IMPORTED"
            end repeat
        end tell
    end tell
    return "IMPORT_NOT_CONFIRMED"
end run
"""
        try:
            result = self._run_applescript(script, process_name, str(path))
        except (OSError, subprocess.SubprocessError) as exc:
            return False, "IMPORT_UNKNOWN", str(exc)
        output = result.stdout.strip()
        if result.returncode == 0 and output == "IMPORTED":
            deadline = time.monotonic() + self.settings.import_verify_seconds
            while True:
                if self.already_contains(path):
                    return True, None, None
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.1)
            return (
                False,
                "IMPORT_UNKNOWN",
                "文件选择窗口已关闭，但当前剪映草稿未记录该视频。",
            )
        if result.returncode == 0 and output == "CHOOSER_NOT_OPEN":
            return False, "IMPORT_NOT_STARTED", "剪映未打开文件选择窗口，稍后安全重试。"
        message = result.stderr.strip() or output or "剪映导入结果未知。"
        if "not allowed assistive access" in message.lower() or "不允许辅助访问" in message:
            return False, "ACCESSIBILITY_REQUIRED", "需要为运行服务的终端授予辅助功能权限。"
        return False, "IMPORT_UNKNOWN", message


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _normalise_ip_role(value: Any) -> str | None:
    """Keep a role label readable while preventing it from escaping the output folder."""
    if not isinstance(value, str):
        return None
    cleaned = SAFE_ROLE_RE.sub("", value.strip())
    return cleaned[:40] or None


def _role_from_text(value: str) -> str | None:
    """Best-effort fallback for manually created tasks without explicit metadata."""
    match = re.search(r"(?:IP角色|角色|人物)\s*[:：]\s*([^\s，。；;、|]+)", value)
    return _normalise_ip_role(match.group(1)) if match else None


def _video_header_is_valid(path: Path, expected_suffix: str | None = None) -> bool:
    try:
        with path.open("rb") as stream:
            header = stream.read(32)
    except OSError:
        return False
    suffix = (expected_suffix or path.suffix).lower()
    if suffix in {".mp4", ".mov"}:
        return len(header) >= 8 and header[4:8] == b"ftyp"
    if suffix == ".webm":
        return header.startswith(b"\x1a\x45\xdf\xa3")
    return False


def _download_file_is_valid(path: Path) -> bool:
    if path.suffix.lower() in VIDEO_SUFFIXES:
        return _video_header_is_valid(path)
    if path.suffix.lower() == ".zip":
        try:
            return zipfile.is_zipfile(path)
        except OSError:
            return False
    return False


def _task_id_from_filename(path: Path) -> str | None:
    match = DOWNLOAD_NAME_RE.search(path.name)
    return match.group("task_id") if match else None


class DeliveryEngine:
    def __init__(
        self,
        settings: DeliverySettings,
        *,
        importer: Importer | None = None,
        notifier: Notifier | None = None,
    ) -> None:
        settings.prepare()
        self.settings = settings
        self.store = DeliveryStore(settings.state_path)
        self.importer = importer or JianyingImporter(settings)
        self.notifier = notifier or MacOSNotifier()
        self.token = self._load_or_create_token()
        self._tick_lock = threading.Lock()
        self._worker: asyncio.Task[None] | None = None
        self._download_watcher: asyncio.Task[None] | None = None

    def _load_or_create_token(self) -> str:
        if self.settings.token_path.is_file():
            token = self.settings.token_path.read_text(encoding="utf-8").strip()
            if len(token) >= 32:
                return token
        token = secrets.token_urlsafe(32)
        self.settings.token_path.write_text(token + "\n", encoding="utf-8")
        self.settings.token_path.chmod(0o600)
        return token

    async def start(self) -> None:
        self.store.resume_paused_imports()
        self.discover_bridge_jobs()
        self.bind_quark_downloads()
        self.discover_download_jobs()
        if self._worker is None:
            self._worker = asyncio.create_task(self._worker_loop(), name="mindsync-delivery-worker")
        if self._download_watcher is None:
            self._download_watcher = asyncio.create_task(
                self._download_watch_loop(), name="mindsync-download-watcher"
            )

    async def stop(self) -> None:
        tasks = [task for task in (self._worker, self._download_watcher) if task is not None]
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._worker = None
        self._download_watcher = None
        await asyncio.to_thread(self._wait_for_tick)
        self.store.close()

    def _wait_for_tick(self) -> None:
        with self._tick_lock:
            return

    def submit_quark_completion(self, event: QuarkCompletion) -> tuple[dict[str, Any], bool]:
        clicked_at = (
            event.download_clicked_at_ms / 1000.0
            if event.download_clicked_at_ms
            else time.time()
        )
        return self.store.create(
            source="quark",
            external_id=f"quark:{event.event_id}",
            title=event.title or "MindSync 视频",
            status_value="waiting_download",
            fingerprint=event.fingerprint,
            ip_role=event.ip_role or _role_from_text(event.title),
            result_count=event.result_count,
            download_requested_at=clicked_at,
        )

    def _bridge_completed_rows(self) -> list[dict[str, Any]]:
        if not self.settings.bridge_state_path.is_file():
            return []
        connection = sqlite3.connect(
            f"file:{self.settings.bridge_state_path}?mode=ro", uri=True, timeout=1.0
        )
        connection.row_factory = sqlite3.Row
        try:
            columns = {
                str(row[1]) for row in connection.execute("PRAGMA table_info(jobs)").fetchall()
            }
            payload_column = "payload_json" if "payload_json" in columns else "NULL AS payload_json"
            rows = connection.execute(
                "SELECT id, kind, remote_task_id, result_path, media_type, "
                f"{payload_column}, updated_at "
                "FROM jobs WHERE status = 'completed' AND kind = 'video' "
                "AND result_path IS NOT NULL ORDER BY updated_at ASC"
            ).fetchall()
            items: list[dict[str, Any]] = []
            for row in rows:
                item = dict(row)
                try:
                    payload = json.loads(item.pop("payload_json") or "{}")
                except (TypeError, json.JSONDecodeError):
                    payload = {}
                item["ip_role"] = _normalise_ip_role(payload.get("ip_role"))
                items.append(item)
            return items
        except sqlite3.Error:
            return []
        finally:
            connection.close()

    def discover_bridge_jobs(self) -> int:
        rows = self._bridge_completed_rows()
        baseline_key = "bridge_baseline_initialized"
        if self.store.get_meta(baseline_key) is None:
            for row in rows:
                self.store.create(
                    source="bridge",
                    external_id=f"bridge:{row['id']}",
                    title=f"MindSync Bridge 视频 {row['remote_task_id'] or row['id'][:8]}",
                    status_value="baseline",
                    remote_task_id=row["remote_task_id"],
                    ip_role=row.get("ip_role"),
                    source_path=row["result_path"],
                )
            self.store.set_meta(baseline_key, str(time.time()))
            return 0
        created_count = 0
        for row in rows:
            delivery, created = self.store.create(
                source="bridge",
                external_id=f"bridge:{row['id']}",
                title=f"MindSync Bridge 视频 {row['remote_task_id'] or row['id'][:8]}",
                status_value="ready",
                remote_task_id=row["remote_task_id"],
                ip_role=row.get("ip_role"),
                source_path=row["result_path"],
            )
            if created:
                created_count += 1
                self._prepare_source(delivery)
        return created_count

    def _candidate_downloads(self, requested_at: float) -> list[Path]:
        claimed = self.store.claimed_source_paths()
        candidates: list[Path] = []
        seen: set[str] = set()
        earliest = requested_at - 5.0
        for root in self.settings.download_roots:
            if not root.is_dir():
                continue
            try:
                items = root.rglob("*")
                for path in items:
                    try:
                        resolved = path.resolve()
                        if not path.is_file() or path.suffix.lower() not in DOWNLOAD_SUFFIXES:
                            continue
                        if (
                            str(resolved) in claimed
                            or str(resolved) in seen
                            or path.stat().st_mtime < earliest
                        ):
                            continue
                        if DOWNLOAD_NAME_RE.search(path.name) and _download_file_is_valid(path):
                            candidates.append(resolved)
                            seen.add(str(resolved))
                    except OSError:
                        continue
            except OSError:
                continue
        return sorted(candidates, key=lambda path: (path.stat().st_mtime, str(path)))

    def bind_quark_downloads(self) -> int:
        waiting = self.store.list({"waiting_download"}, limit=100)
        bound = 0
        now = time.time()
        for delivery in waiting:
            requested = delivery["download_requested_at"] or delivery["created_at"]
            if now - requested < self.settings.download_settle_seconds:
                continue
            candidates = self._candidate_downloads(requested)
            if not candidates:
                if now - requested >= self.settings.download_timeout_seconds:
                    self.store.update(
                        delivery["id"],
                        status="failed",
                        error_code="DOWNLOAD_NOT_FOUND",
                        error_message="夸克触发下载后，未在下载目录找到对应视频。",
                    )
                continue
            selected = candidates[: max(1, delivery["result_count"])]
            for index, path in enumerate(selected):
                if index == 0:
                    updated = self.store.update(
                        delivery["id"],
                        source_path=str(path),
                        remote_task_id=_task_id_from_filename(path),
                        status="ready",
                    )
                else:
                    updated, _ = self.store.create(
                        source="quark",
                        external_id=f"{delivery['external_id']}:result:{index + 1}",
                        title=f"{delivery['title']} - 结果 {index + 1}",
                        status_value="ready",
                        remote_task_id=_task_id_from_filename(path),
                        fingerprint=delivery["fingerprint"],
                        ip_role=delivery.get("ip_role"),
                        source_path=str(path),
                    )
                self._prepare_source(updated)
                bound += 1
        return bound

    def _download_scan_baseline(self) -> float:
        key = "download_scan_baseline_time"
        stored = self.store.get_meta(key)
        if stored is not None:
            try:
                return float(stored)
            except ValueError:
                pass
        try:
            baseline = self.settings.token_path.stat().st_mtime
        except OSError:
            baseline = time.time()
        self.store.set_meta(key, str(baseline))
        return baseline

    def discover_download_jobs(self) -> int:
        """Recover valid MindSync downloads even when the userscript cannot report."""
        baseline = self._download_scan_baseline()
        claimed = self.store.claimed_source_paths()
        now = time.time()
        candidates: list[Path] = []
        seen: set[str] = set()
        for root in self.settings.download_roots:
            if not root.is_dir():
                continue
            try:
                paths = root.rglob("*")
                for path in paths:
                    try:
                        if not path.is_file() or path.suffix.lower() not in DOWNLOAD_SUFFIXES:
                            continue
                        resolved = path.resolve()
                        resolved_text = str(resolved)
                        stat_result = path.stat()
                        if (
                            resolved_text in claimed
                            or resolved_text in seen
                            or stat_result.st_mtime < baseline
                            or now - stat_result.st_mtime < self.settings.download_settle_seconds
                            or not DOWNLOAD_NAME_RE.search(path.name)
                            or not _download_file_is_valid(path)
                        ):
                            continue
                        candidates.append(resolved)
                        seen.add(resolved_text)
                    except OSError:
                        continue
            except OSError:
                continue

        created_count = 0
        for path in sorted(candidates, key=lambda item: (item.stat().st_mtime, str(item))):
            task_id = _task_id_from_filename(path)
            path_key = hashlib.sha256(str(path).encode("utf-8")).hexdigest()
            delivery, created = self.store.create(
                source="download_scan",
                external_id=f"download:{path_key}",
                title=f"MindSync 下载视频 {task_id or path.stem}",
                status_value="ready",
                remote_task_id=task_id,
                ip_role=_role_from_text(path.stem),
                source_path=str(path),
            )
            if created:
                created_count += 1
                self._prepare_source(delivery)
        return created_count

    def _managed_output_path(self, delivery: dict[str, Any], source: Path) -> Path:
        suffix = source.suffix.lower()
        date_text = time.strftime("%m%d", time.localtime(float(delivery["created_at"])))
        role = _normalise_ip_role(delivery.get("ip_role")) or "未识别IP"
        prefix = f"{date_text}_{role}_口播"
        reserved = {
            Path(item["managed_path"]).name
            for item in self.store.list(limit=10_000)
            if item.get("managed_path") and item["id"] != delivery["id"]
        }
        number = 1
        while True:
            candidate = self.settings.output_root / f"{prefix}{number}{suffix}"
            if candidate.name not in reserved and not candidate.exists():
                return candidate
            number += 1

    def _prepare_source(self, delivery: dict[str, Any]) -> dict[str, Any]:
        if delivery.get("managed_path") and Path(delivery["managed_path"]).is_file():
            return delivery
        source_value = delivery.get("source_path")
        if not source_value:
            return delivery
        source = Path(source_value).expanduser().resolve()
        if not source.is_file() or source.stat().st_size <= 0:
            return self.store.update(
                delivery["id"],
                status="failed",
                error_code="SOURCE_UNAVAILABLE",
                error_message="MindSync 视频文件不存在或为空。",
            )
        if source.suffix.lower() == ".zip":
            return self._prepare_archive(delivery, source)
        if source.suffix.lower() not in VIDEO_SUFFIXES or not _video_header_is_valid(source):
            return self.store.update(
                delivery["id"],
                status="failed",
                error_code="SOURCE_NOT_VIDEO",
                error_message="下载结果不是受支持的视频文件。",
            )
        output = self._managed_output_path(delivery, source)
        temporary = output.with_suffix(output.suffix + ".part")
        try:
            if source != output:
                temporary.unlink(missing_ok=True)
                shutil.copy2(source, temporary)
                if not _video_header_is_valid(temporary, source.suffix):
                    raise ValueError("copied media failed validation")
                temporary.replace(output)
            digest = _sha256(output)
        except (OSError, ValueError) as exc:
            temporary.unlink(missing_ok=True)
            return self.store.update(
                delivery["id"],
                status="failed",
                error_code="COPY_FAILED",
                error_message=str(exc),
            )
        return self.store.update(
            delivery["id"], managed_path=str(output), media_sha256=digest, status="ready"
        )

    def _prepare_archive(self, delivery: dict[str, Any], source: Path) -> dict[str, Any]:
        extract_root = self.settings.output_root / f"{delivery['id']}-archive"
        extract_root.mkdir(parents=True, exist_ok=True)
        extracted: list[Path] = []
        try:
            with zipfile.ZipFile(source) as archive:
                members = [
                    member
                    for member in archive.infolist()
                    if not member.is_dir() and Path(member.filename).suffix.lower() in VIDEO_SUFFIXES
                ]
                if not members or len(members) > 20:
                    raise ValueError("压缩包必须包含 1 到 20 个视频。")
                if sum(member.file_size for member in members) > 20 * 1024 * 1024 * 1024:
                    raise ValueError("压缩包内视频总大小超过 20GB。")
                for index, member in enumerate(members, start=1):
                    suffix = Path(member.filename).suffix.lower()
                    target = extract_root / f"result-{index:02d}{suffix}"
                    temporary = target.with_suffix(target.suffix + ".part")
                    with archive.open(member) as source_stream, temporary.open("wb") as output_stream:
                        shutil.copyfileobj(source_stream, output_stream)
                    if not _video_header_is_valid(temporary, suffix):
                        raise ValueError(f"压缩包内第 {index} 个结果不是有效视频。")
                    temporary.replace(target)
                    extracted.append(target)
        except (OSError, ValueError, zipfile.BadZipFile) as exc:
            return self.store.update(
                delivery["id"],
                status="failed",
                error_code="ARCHIVE_INVALID",
                error_message=str(exc),
            )

        first_result: dict[str, Any] | None = None
        for index, path in enumerate(extracted, start=1):
            if index == 1:
                first_result = self.store.update(
                    delivery["id"],
                    managed_path=str(path),
                    media_sha256=_sha256(path),
                    status="ready",
                )
                continue
            item, created = self.store.create(
                source=delivery["source"],
                external_id=f"{delivery['external_id']}:archive:{index}",
                title=f"{delivery['title']} - 结果 {index}",
                status_value="ready",
                remote_task_id=delivery["remote_task_id"],
                fingerprint=delivery["fingerprint"],
                ip_role=delivery.get("ip_role"),
                source_path=str(source),
            )
            if created or not item.get("managed_path"):
                self.store.update(
                    item["id"],
                    managed_path=str(path),
                    media_sha256=_sha256(path),
                    status="ready",
                )
        assert first_result is not None
        return first_result

    def _notify_ready_once(self, delivery: dict[str, Any]) -> dict[str, Any]:
        if delivery["notified_ready"]:
            return delivery
        self.notifier.notify("MindSync 视频已完成", "视频已下载，正在准备导入当前剪映草稿。")
        return self.store.update(delivery["id"], notified_ready=1)

    def _notify_terminal_once(self, delivery: dict[str, Any], message: str) -> dict[str, Any]:
        if delivery["notified_terminal"]:
            return delivery
        self.notifier.notify("MindSync 自动交付", message)
        return self.store.update(delivery["id"], notified_terminal=1)

    def process_one(self) -> dict[str, Any] | None:
        delivery = self.store.next_actionable(
            ACTIVE_STATUSES, remote_task_id=self.settings.target_remote_task_id
        )
        if delivery is None:
            return None
        if not delivery.get("managed_path"):
            delivery = self._prepare_source(delivery)
            if delivery["status"] == "failed":
                return self._notify_terminal_once(delivery, "视频准备失败，请查看交付服务状态。")
        already_contains = getattr(self.importer, "already_contains", None)
        source_path = Path(delivery["source_path"]) if delivery.get("source_path") else None
        managed_path = Path(delivery["managed_path"])
        if callable(already_contains) and already_contains(source_path, managed_path):
            completed = self.store.update(
                delivery["id"],
                status="completed",
                error_code=None,
                error_message=None,
                next_attempt_at=None,
            )
            return self._notify_terminal_once(completed, "视频已在当前剪映草稿中，无需重复导入。")
        delivery = self._notify_ready_once(delivery)
        duplicate = self.store.completed_with_hash(
            delivery["media_sha256"], exclude_id=delivery["id"]
        )
        if duplicate is not None:
            completed = self.store.update(
                delivery["id"],
                status="completed",
                duplicate_of=duplicate["id"],
                error_code=None,
                error_message=None,
                next_attempt_at=None,
            )
            return self._notify_terminal_once(completed, "重复视频已去重，无需再次导入剪映。")
        ready, code, message = self.importer.probe()
        if not ready:
            wait_status = {
                "USER_ACTIVE": "waiting_idle",
                "ACCESSIBILITY_REQUIRED": "waiting_permission",
            }.get(code or "", "waiting_editor")
            return self.store.update(
                delivery["id"],
                status=wait_status,
                error_code=code,
                error_message=message,
                next_attempt_at=(time.time() + 300 if code == "ACCESSIBILITY_REQUIRED" else None),
            )
        attempts = int(delivery.get("import_attempts") or 0) + 1
        delivery = self.store.update(
            delivery["id"],
            status="importing",
            error_code=None,
            error_message=None,
            import_attempts=attempts,
            next_attempt_at=None,
        )
        imported, code, message = self.importer.import_file(Path(delivery["managed_path"]))
        if imported:
            completed = self.store.update(
                delivery["id"],
                status="completed",
                error_code=None,
                error_message=None,
                next_attempt_at=None,
            )
            return self._notify_terminal_once(completed, "视频已导入当前剪映草稿的媒体库。")
        terminal = code == "IMPORT_UNKNOWN"
        retry_exhausted = code == "IMPORT_NOT_STARTED" and attempts >= MAX_IMPORT_ATTEMPTS
        retry_delay = IMPORT_RETRY_SECONDS[min(attempts - 1, len(IMPORT_RETRY_SECONDS) - 1)]
        failed = self.store.update(
            delivery["id"],
            status=(
                "import_unknown"
                if terminal
                else "failed"
                if retry_exhausted
                else "waiting_editor"
                if code == "IMPORT_NOT_STARTED"
                else "waiting_permission"
            ),
            error_code=("IMPORT_RETRY_EXHAUSTED" if retry_exhausted else code or "IMPORT_FAILED"),
            error_message=(
                f"连续 {attempts} 次未能打开剪映导入窗口，已停止自动重试。"
                if retry_exhausted
                else message or "剪映导入失败。"
            ),
            next_attempt_at=(
                time.time() + retry_delay
                if code == "IMPORT_NOT_STARTED" and not retry_exhausted
                else None
            ),
        )
        if terminal:
            return self._notify_terminal_once(failed, "剪映导入结果未知，程序不会自动重试以免重复。")
        if retry_exhausted:
            return self._notify_terminal_once(failed, "剪映导入窗口连续打开失败，已停止重试。")
        return failed

    def process_available(self, *, limit: int = 10) -> int:
        processed = 0
        for _ in range(limit):
            result = self.process_one()
            if result is None:
                break
            processed += 1
            if result["status"] != "completed":
                break
        return processed

    def tick(self) -> None:
        if not self._tick_lock.acquire(blocking=False):
            return
        try:
            self.discover_bridge_jobs()
            self.bind_quark_downloads()
            self.discover_download_jobs()
            self.process_available()
        finally:
            self._tick_lock.release()

    async def _worker_loop(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.tick)
            except Exception:
                LOGGER.exception("MindSync delivery scan failed")
            await asyncio.sleep(self.settings.scan_seconds)

    async def _download_watch_loop(self) -> None:
        roots = tuple(str(path) for path in self.settings.download_roots)
        while True:
            try:
                async for _ in awatch(
                    *roots,
                    debounce=50,
                    step=10,
                    rust_timeout=200,
                    yield_on_timeout=True,
                    recursive=True,
                ):
                    await asyncio.sleep(self.settings.download_settle_seconds)
                    await asyncio.to_thread(self.tick)
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("MindSync download watcher failed")
                await asyncio.sleep(1.0)

    def health(self) -> dict[str, Any]:
        active = self.store.list(ACTIVE_STATUSES | {"waiting_download", "importing"}, limit=500)
        download_scan_since = self.store.get_meta("download_scan_baseline_time")
        return {
            "ok": True,
            "delivery_version": DELIVERY_VERSION,
            "worker_running": self._worker is not None and not self._worker.done(),
            "download_watcher_running": (
                self._download_watcher is not None and not self._download_watcher.done()
            ),
            "import_mode": "turbo" if self.settings.idle_seconds == 0 else "safe",
            "target_remote_task_id": self.settings.target_remote_task_id,
            "poll_seconds": self.settings.scan_seconds,
            "pending_deliveries": len(active),
            "waiting_downloads": sum(item["status"] == "waiting_download" for item in active),
            "waiting_for_jianying": sum(
                item["status"] in {"waiting_idle", "waiting_editor", "waiting_permission"}
                for item in active
            ),
            "deferred_imports": sum(
                bool(item.get("next_attempt_at") and item["next_attempt_at"] > time.time())
                for item in active
            ),
            "bridge_state_path": str(self.settings.bridge_state_path),
            "output_root": str(self.settings.output_root),
            "download_roots": [str(path) for path in self.settings.download_roots],
            "download_scan_enabled": True,
            "download_scan_since": float(download_scan_since) if download_scan_since else None,
            "userscript_url": "http://127.0.0.1:8790/mindsync-delivery.user.js",
        }


def render_userscript(token: str) -> str:
    token_js = json.dumps(token)
    return r'''// ==UserScript==
// @name         MindSync 本地自动交付
// @namespace    http://127.0.0.1:8790/
// @version      0.4.0
// @description  新视频完成后自动下载，并交给本机服务导入剪映媒体库
// @match        https://agent.mindsync.com.cn/ai-creation/video-generation-2*
// @grant        GM_xmlhttpRequest
// @connect      127.0.0.1
// @run-at       document-idle
// ==/UserScript==

(function () {
  'use strict';
  const TOKEN = __TOKEN__;
  const API = 'http://127.0.0.1:8790/v1/quark/completions';
  const STATE_KEY = 'mindsync-delivery-state-v1';
  const INSTALL_KEY = 'mindsync-delivery-installed-at-v1';
  const installedAt = Number(localStorage.getItem(INSTALL_KEY) || Date.now());
  localStorage.setItem(INSTALL_KEY, String(installedAt));
  let state = {};
  try { state = JSON.parse(localStorage.getItem(STATE_KEY) || '{}'); } catch (_) {}
  let firstScan = !localStorage.getItem(STATE_KEY);
  let scanning = false;

  function normalise(value) {
    return String(value || '').replace(/\s+/g, ' ').trim();
  }

  function stableText(card) {
    return normalise(card.innerText)
      .replace(/排队中|提交中|处理中|生成中|下载中|已完成|失败|已取消|取消/g, '')
      .replace(/(?:今天|\d{2}-\d{2})\s+\d{1,2}:\d{2}/g, '')
      .replace(/\s+/g, ' ')
      .trim();
  }

  function hash(value) {
    let h1 = 0x811c9dc5;
    let h2 = 0x01000193;
    for (let i = 0; i < value.length; i += 1) {
      h1 = Math.imul(h1 ^ value.charCodeAt(i), 0x01000193) >>> 0;
      h2 = Math.imul(h2 ^ value.charCodeAt(i), 0x85ebca6b) >>> 0;
    }
    return h1.toString(16).padStart(8, '0') + h2.toString(16).padStart(8, '0');
  }

  function cardTime(text) {
    const now = new Date();
    let match = text.match(/今天\s+(\d{1,2}):(\d{2})/);
    if (match) {
      const result = new Date(now);
      result.setHours(Number(match[1]), Number(match[2]), 0, 0);
      return result.getTime();
    }
    match = text.match(/(\d{2})-(\d{2})\s+(\d{1,2}):(\d{2})/);
    if (!match) return 0;
    const result = new Date(now.getFullYear(), Number(match[1]) - 1, Number(match[2]), Number(match[3]), Number(match[4]));
    if (result.getTime() > now.getTime() + 86400000) result.setFullYear(result.getFullYear() - 1);
    return result.getTime();
  }

  function ipRole(text) {
    const match = text.match(/(?:IP角色|角色|人物)\s*[:：]\s*([^\s，。；;、|]+)/);
    return match ? normalise(match[1]).slice(0, 80) : null;
  }

  function save() {
    const entries = Object.entries(state).sort((a, b) => (b[1].updatedAt || 0) - (a[1].updatedAt || 0)).slice(0, 400);
    state = Object.fromEntries(entries);
    localStorage.setItem(STATE_KEY, JSON.stringify(state));
  }

  function report(payload, key) {
    GM_xmlhttpRequest({
      method: 'POST',
      url: API,
      headers: {'Content-Type': 'application/json', 'X-MindSync-Delivery-Token': TOKEN},
      data: JSON.stringify(payload),
      timeout: 10000,
      onload: response => {
        if (response.status >= 200 && response.status < 300 && state[key]) {
          state[key].reported = true;
          state[key].updatedAt = Date.now();
          save();
        }
      }
    });
  }

  async function scan() {
    if (scanning) return;
    scanning = true;
    try {
      const cards = [...document.querySelectorAll('article')];
      for (const card of cards) {
        const raw = normalise(card.innerText);
        if (!raw) continue;
        const key = hash(stableText(card));
        const completed = raw.includes('已完成');
        const failed = raw.includes('失败') || raw.includes('已取消');
        const previous = state[key];
        if (firstScan) {
          state[key] = {status: completed ? 'completed' : failed ? 'failed' : 'processing', updatedAt: Date.now(), baseline: true};
          continue;
        }
        if (!completed) {
          state[key] = {...previous, status: failed ? 'failed' : 'processing', updatedAt: Date.now()};
          continue;
        }
        const isNewAfterInstall = cardTime(raw) >= installedAt - 60000;
        const shouldDownload = previous ? previous.status !== 'completed' : isNewAfterInstall;
        if (!shouldDownload && !previous?.downloadClicked) {
          state[key] = {...previous, status: 'completed', updatedAt: Date.now()};
          continue;
        }
        const eventId = `card-${key}`;
        const payload = {
          event_id: eventId,
          fingerprint: key,
          title: raw.slice(0, 2000),
          completed_at_text: (raw.match(/(?:今天|\d{2}-\d{2})\s+\d{1,2}:\d{2}/) || [''])[0],
          download_clicked_at_ms: previous?.downloadClickedAt || Date.now(),
          result_count: Math.max(1, Math.min(10,
            card.querySelectorAll('video').length ||
            [...card.querySelectorAll('button')].filter(button => (button.getAttribute('aria-label') || '').includes('查看第')).length ||
            1
          )),
          ip_role: ipRole(raw)
        };
        if (!previous?.downloadClicked) {
          const button = card.querySelector('button[title="下载当前任务全部结果"]');
          if (!button || button.disabled) continue;
          state[key] = {status: 'completed', downloadClicked: true, downloadClickedAt: Date.now(), reported: false, updatedAt: Date.now()};
          save();
          button.click();
          await new Promise(resolve => setTimeout(resolve, 1200));
        }
        if (!state[key]?.reported) report(payload, key);
      }
      firstScan = false;
      save();
    } finally {
      scanning = false;
    }
  }

  new MutationObserver(() => { window.clearTimeout(window.__mindsyncDeliveryTimer); window.__mindsyncDeliveryTimer = window.setTimeout(scan, 800); })
    .observe(document.documentElement, {subtree: true, childList: true, characterData: true});
  scan();
  window.setInterval(scan, 10000);
})();
'''.replace("__TOKEN__", token_js)


def _public_delivery(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item["id"],
        "source": item["source"],
        "remote_task_id": item["remote_task_id"],
        "title": item["title"],
        "ip_role": item.get("ip_role"),
        "status": item["status"],
        "path": item["managed_path"],
        "duplicate_of": item["duplicate_of"],
        "import_attempts": item.get("import_attempts", 0),
        "next_attempt_at": item.get("next_attempt_at"),
        "error": (
            {"code": item["error_code"], "message": item["error_message"]}
            if item["error_code"]
            else None
        ),
        "created_at": item["created_at"],
        "updated_at": item["updated_at"],
    }


def create_app(
    settings: DeliverySettings | None = None,
    *,
    importer: Importer | None = None,
    notifier: Notifier | None = None,
    start_worker: bool = True,
) -> FastAPI:
    engine = DeliveryEngine(settings or DeliverySettings.from_environment(), importer=importer, notifier=notifier)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if start_worker:
            await engine.start()
        try:
            yield
        finally:
            if start_worker:
                await engine.stop()
            else:
                engine.store.close()

    app = FastAPI(
        title="MindSync Local Delivery",
        version=DELIVERY_VERSION,
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.delivery = engine

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return engine.health()

    @app.get("/mindsync-delivery.user.js")
    async def userscript() -> Response:
        return Response(render_userscript(engine.token), media_type="application/javascript")

    @app.post("/v1/quark/completions", status_code=status.HTTP_202_ACCEPTED)
    async def quark_completion(
        body: QuarkCompletion,
        token: str | None = Header(default=None, alias="X-MindSync-Delivery-Token"),
    ) -> dict[str, Any]:
        if not token or not secrets.compare_digest(token, engine.token):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid delivery token")
        delivery, created = engine.submit_quark_completion(body)
        return {**_public_delivery(delivery), "submitted": created}

    @app.get("/v1/deliveries")
    async def deliveries(limit: int = 50) -> dict[str, Any]:
        safe_limit = max(1, min(200, limit))
        return {"items": [_public_delivery(item) for item in engine.store.list(limit=safe_limit)]}

    return app


def main() -> None:
    import uvicorn

    port = int(os.environ.get("MINDSYNC_DELIVERY_PORT", "8790"))
    uvicorn.run(create_app(), host="127.0.0.1", port=port, log_level="info")


if __name__ == "__main__":  # pragma: no cover
    main()

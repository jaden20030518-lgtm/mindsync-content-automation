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
from pydantic import BaseModel, Field, StrictBool
from watchfiles import awatch

from mindsync_naming import canonical_video_stem


DELIVERY_VERSION = "0.9.3"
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
TERMINAL_STATUSES = {"completed", "downloaded", "failed", "import_unknown", "baseline"}
RECOVERABLE_IMPORT_ERRORS = {
    "ACCESSIBILITY_REQUIRED",
    "DRAFT_NOT_OPEN",
    "EDITOR_NOT_RUNNING",
    "EDITOR_PROBE_FAILED",
    "IMPORT_NOT_STARTED",
    "IMPORT_RETRY_EXHAUSTED",
    "MANUAL_UI_TEST",
}
MAX_IMPORT_ATTEMPTS = 3
IMPORT_RETRY_SECONDS = (30.0, 120.0)
SAFE_ROLE_RE = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff.-]+")
UNSAFE_DOWNLOAD_TITLE_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]+')
NUMBERED_TALKING_HEAD_RE = re.compile(
    r"^(?P<date>\d{4})_(?P<role>.+)_口播(?P<number>\d+)$"
)


def _environment_flag(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    normalised = value.strip().lower()
    if normalised in {"1", "true", "yes", "on"}:
        return True
    if normalised in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be true or false")


def safe_task_title_stem(value: str | None) -> str:
    """Convert a task title into a portable, bounded download filename stem."""
    title = re.sub(r"\s+", " ", str(value or "")).strip()
    title = UNSAFE_DOWNLOAD_TITLE_RE.sub("_", title).strip(" .")
    title = title[:160].rstrip(" .")
    return title or "MindSync任务"


def titled_download_path(
    source: Path, title: str | None, *, result_number: int = 1
) -> Path:
    """Return a collision-free sibling path named after the MindSync task."""
    stem = safe_task_title_stem(title)
    if result_number > 1:
        stem = f"{stem}_结果{result_number}"
    suffix = source.suffix.lower()
    candidate = source.with_name(f"{stem}{suffix}")
    if candidate == source or not candidate.exists():
        return candidate
    collision = 2
    while True:
        candidate = source.with_name(f"{stem}_{collision}{suffix}")
        if candidate == source or not candidate.exists():
            return candidate
        collision += 1


class QuarkCompletion(BaseModel):
    event_id: str = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    fingerprint: str = Field(min_length=8, max_length=128)
    title: str = Field(default="MindSync 视频", max_length=2_000)
    completed_at_text: str = Field(default="", max_length=100)
    download_clicked_at_ms: int | None = Field(default=None, ge=0)
    result_count: int = Field(default=1, ge=1, le=10)
    ip_role: str | None = Field(default=None, min_length=1, max_length=80)


class DeliveryImportRequest(BaseModel):
    confirm: StrictBool


@dataclass(frozen=True)
class DeliverySettings:
    state_path: Path
    bridge_state_path: Path
    output_root: Path
    download_roots: tuple[Path, ...]
    token_path: Path
    auto_import: bool = True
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
    account_monitor_enabled: bool = True
    account_monitor_seconds: float = 15.0
    account_monitor_timeout_seconds: float = 30.0
    account_history_limit: int = 30
    cli_path: Path = Path(sys.executable).with_name("mindsync")
    profile_path: Path = Path.home() / ".mindsync-profile"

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
            auto_import=_environment_flag("MINDSYNC_AUTO_IMPORT", True),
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
                0.0, float(os.environ.get("MINDSYNC_IMPORT_VERIFY_SECONDS", "10"))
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
            account_monitor_enabled=_environment_flag("MINDSYNC_ACCOUNT_MONITOR", True),
            account_monitor_seconds=max(
                5.0, float(os.environ.get("MINDSYNC_ACCOUNT_MONITOR_SECONDS", "15"))
            ),
            account_monitor_timeout_seconds=max(
                10.0, float(os.environ.get("MINDSYNC_ACCOUNT_MONITOR_TIMEOUT_SECONDS", "30"))
            ),
            account_history_limit=max(
                5, min(100, int(os.environ.get("MINDSYNC_ACCOUNT_HISTORY_LIMIT", "30")))
            ),
            cli_path=Path(
                os.environ.get("MINDSYNC_CLI_PATH", Path(sys.executable).with_name("mindsync"))
            ).expanduser().resolve(),
            profile_path=Path(
                os.environ.get("MINDSYNC_PROFILE", Path.home() / ".mindsync-profile")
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
                brand TEXT,
                talking_head_number INTEGER,
                segment_number INTEGER,
                generation_attempt INTEGER,
                duration_seconds INTEGER,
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
                notified_completed INTEGER NOT NULL DEFAULT 0,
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
        for column, definition in (
            ("brand", "TEXT"),
            ("talking_head_number", "INTEGER"),
            ("segment_number", "INTEGER"),
            ("generation_attempt", "INTEGER"),
            ("duration_seconds", "INTEGER"),
        ):
            if column not in columns:
                self._connection.execute(
                    f"ALTER TABLE deliveries ADD COLUMN {column} {definition}"
                )
        if "notified_completed" not in columns:
            self._connection.execute(
                "ALTER TABLE deliveries ADD COLUMN notified_completed INTEGER NOT NULL DEFAULT 0"
            )
            self._connection.execute(
                "UPDATE deliveries SET notified_completed = 1"
            )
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
        brand: str | None = None,
        talking_head_number: int | None = None,
        segment_number: int | None = None,
        generation_attempt: int | None = None,
        duration_seconds: int | None = None,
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
                    id, source, external_id, remote_task_id, fingerprint, ip_role, brand,
                    talking_head_number, segment_number, generation_attempt, duration_seconds,
                    title, source_path, status, result_count, download_requested_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    delivery_id,
                    source,
                    external_id,
                    remote_task_id,
                    fingerprint,
                    ip_role,
                    brand,
                    talking_head_number,
                    segment_number,
                    generation_attempt,
                    duration_seconds,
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
            "brand",
            "talking_head_number",
            "segment_number",
            "generation_attempt",
            "duration_seconds",
            "source_path",
            "managed_path",
            "media_sha256",
            "status",
            "error_code",
            "error_message",
            "duplicate_of",
            "notified_ready",
            "notified_completed",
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

    def prior_with_hash(
        self, digest: str, *, delivery_id: str, created_at: float
    ) -> dict[str, Any] | None:
        with self._lock:
            return self._row(
                self._connection.execute(
                    "SELECT * FROM deliveries WHERE media_sha256 = ? AND id <> ? "
                    "AND (created_at < ? OR (created_at = ? AND id < ?)) "
                    "ORDER BY created_at ASC, id ASC LIMIT 1",
                    (digest, delivery_id, created_at, created_at, delivery_id),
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

    def has_completion_notification(self, remote_task_id: str) -> bool:
        with self._lock:
            row = self._connection.execute(
                "SELECT 1 FROM deliveries WHERE remote_task_id = ? "
                "AND notified_completed = 1 LIMIT 1",
                (remote_task_id,),
            ).fetchone()
            return row is not None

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
            try
                set importItem to menu item "导入" of menu 1 of menu bar item "文件" of menu bar 1
            on error
                try
                    set importItem to menu item "Import" of menu 1 of menu bar item "File" of menu bar 1
                on error
                    return "NO_IMPORT_COMMAND"
                end try
            end try
            if not enabled of importItem then return "NO_IMPORT_COMMAND"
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
        if output in {"NO_EDITOR", "NO_IMPORT_COMMAND"}:
            return False, "DRAFT_NOT_OPEN", "剪映当前未打开可导入素材的草稿编辑器。"
        return False, "DRAFT_NOT_OPEN", "剪映未打开可导入素材的草稿编辑器。"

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
                project / "draft_agency_config.json",
                project / "draft_info.json",
                project / "draft_meta_info.json",
                project / "Timelines" / "draft_info.json",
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

    def _open_project_material_snapshot(self) -> tuple[str, frozenset[tuple[str, str]]] | None:
        """Return the locked draft and its virtual-library relations without modifying it."""
        root = self.settings.jianying_projects_root
        if not root.is_dir():
            return None
        try:
            projects = [path for path in root.iterdir() if (path / ".locked").is_file()]
        except OSError:
            return None
        if len(projects) != 1:
            return None
        try:
            data = json.loads(
                (projects[0] / "draft_virtual_store.json").read_text(encoding="utf-8")
            )
            stores = data.get("draft_virtual_store", [])
            relations = next(
                item.get("value", []) for item in stores if item.get("type") == 1
            )
            material_relations = frozenset(
                (str(item.get("parent_id", "")), str(item["child_id"]))
                for item in relations
                if isinstance(item, dict) and item.get("child_id")
            )
            return str(projects[0].resolve()), material_relations
        except (OSError, UnicodeError, json.JSONDecodeError, StopIteration, TypeError):
            return None

    def _open_project_material_count(self) -> int | None:
        snapshot = self._open_project_material_snapshot()
        return len(snapshot[1]) if snapshot is not None else None

    def diagnostics(self) -> dict[str, Any]:
        """Expose a fast read-only draft snapshot; UI readiness is checked before import."""
        snapshot = self._open_project_material_snapshot()
        return {
            "draft_detected": snapshot is not None,
            "current_draft": snapshot[0] if snapshot is not None else None,
            "material_relations": len(snapshot[1]) if snapshot is not None else None,
        }

    def import_file(self, path: Path) -> tuple[bool, str | None, str | None]:
        process_name = self.settings.jianying_process_name
        material_snapshot_before = self._open_project_material_snapshot()
        script = """
on run argv
    set processName to item 1 of argv
    set mediaPath to item 2 of argv
    set mediaName to item 3 of argv
    tell application "System Events"
        if not (exists process processName) then error "Jianying is not running"
        tell process processName
            set frontmost to true
            set originalWindowCount to count of windows
            set chooserOpen to false
            set chooserWindow to missing value
            try
                click menu item "导入" of menu 1 of menu bar item "文件" of menu bar 1
            on error
                try
                    click menu item "Import" of menu 1 of menu bar item "File" of menu bar 1
                on error
                    return "IMPORT_COMMAND_UNAVAILABLE"
                end try
            end try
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
            -- The first Return resolves the exact POSIX file in Go to Folder.
            -- A second Return invokes the panel's default action only when that
            -- exact file is selectable.  Never click a generic enabled button:
            -- it can target the containing directory and import every file.
            delay 0.5
            key code 36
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
                if not chooserStillOpen then return "IMPORTED_EXACT"
            end repeat
            key code 53
        end tell
    end tell
    return "IMPORT_NOT_CONFIRMED"
end run
"""
        try:
            result = self._run_applescript(script, process_name, str(path), path.name)
        except (OSError, subprocess.SubprocessError) as exc:
            return False, "IMPORT_UNKNOWN", str(exc)
        output = result.stdout.strip()
        if result.returncode == 0 and output in {"IMPORTED_EXACT", "IMPORTED"}:
            deadline = time.monotonic() + self.settings.import_verify_seconds
            while True:
                material_snapshot_after = self._open_project_material_snapshot()
                if material_snapshot_before is not None and material_snapshot_after is not None:
                    project_before, relations_before = material_snapshot_before
                    project_after, relations_after = material_snapshot_after
                    if project_after != project_before:
                        return (
                            False,
                            "IMPORT_DRAFT_CHANGED",
                            "导入期间当前剪映草稿发生切换，无法确认目标视频所在草稿。",
                        )
                    added_relations = relations_after - relations_before
                    removed_relations = relations_before - relations_after
                    if len(added_relations) == 1 and not removed_relations:
                        return True, None, None
                if output == "IMPORTED_EXACT":
                    return True, None, None
                if self.already_contains(path):
                    return True, None, None
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.1)
            return (
                False,
                "IMPORT_UNKNOWN",
                "文件选择窗口已关闭，但当前剪映草稿尚未记录该视频。",
            )
        if result.returncode == 0 and output == "CHOOSER_NOT_OPEN":
            return False, "IMPORT_NOT_STARTED", "剪映未打开文件选择窗口，稍后安全重试。"
        if result.returncode == 0 and output == "IMPORT_COMMAND_UNAVAILABLE":
            return False, "IMPORT_NOT_STARTED", "剪映当前窗口没有可用的“文件 → 导入”命令。"
        if result.returncode == 0 and output == "FILE_NOT_SELECTED":
            return False, "IMPORT_NOT_STARTED", "文件选择窗口未明确选中目标视频。"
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
        self._account_monitor_lock = threading.Lock()
        self._worker: asyncio.Task[None] | None = None
        self._download_watcher: asyncio.Task[None] | None = None
        self._account_monitor: asyncio.Task[None] | None = None
        self._account_monitor_last_success: float | None = None
        self._account_monitor_last_error: dict[str, str] | None = None
        self._account_monitor_observed_count = 0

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
        self.reconcile_confirmed_imports()
        self.discover_bridge_jobs()
        self.bind_quark_downloads()
        self.discover_download_jobs()
        if self._worker is None:
            self._worker = asyncio.create_task(self._worker_loop(), name="mindsync-delivery-worker")
        if self._download_watcher is None:
            self._download_watcher = asyncio.create_task(
                self._download_watch_loop(), name="mindsync-download-watcher"
            )
        if self.settings.account_monitor_enabled and self._account_monitor is None:
            self._account_monitor = asyncio.create_task(
                self._account_monitor_loop(), name="mindsync-account-monitor"
            )

    async def stop(self) -> None:
        tasks = [
            task
            for task in (self._worker, self._download_watcher, self._account_monitor)
            if task is not None
        ]
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._worker = None
        self._download_watcher = None
        self._account_monitor = None
        await asyncio.to_thread(self._wait_for_tick)
        await asyncio.to_thread(self._wait_for_account_monitor)
        self.store.close()

    def _wait_for_tick(self) -> None:
        with self._tick_lock:
            return

    def _wait_for_account_monitor(self) -> None:
        with self._account_monitor_lock:
            return

    def submit_quark_completion(self, event: QuarkCompletion) -> tuple[dict[str, Any], bool]:
        clicked_at = (
            event.download_clicked_at_ms / 1000.0
            if event.download_clicked_at_ms
            else time.time()
        )
        delivery, created = self.store.create(
            source="quark",
            external_id=f"quark:{event.event_id}",
            title=event.title or "MindSync 视频",
            status_value="waiting_download",
            fingerprint=event.fingerprint,
            ip_role=event.ip_role or _role_from_text(event.title),
            result_count=event.result_count,
            download_requested_at=clicked_at,
        )
        if created:
            delivery = self._notify_generation_completed_once(delivery)
        return delivery, created

    @staticmethod
    def _history_identity(record: dict[str, Any]) -> str | None:
        task_id = record.get("task_id")
        if isinstance(task_id, str) and task_id:
            return f"task:{task_id}"
        fingerprint = record.get("result_fingerprint")
        if isinstance(fingerprint, str) and fingerprint:
            return f"fingerprint:{fingerprint}"
        return None

    def _run_account_snapshot(self) -> dict[str, Any]:
        argv = [
            str(self.settings.cli_path),
            "--profile",
            str(self.settings.profile_path),
            "--timeout-ms",
            str(int(self.settings.account_monitor_timeout_seconds * 1000)),
            "history-snapshot",
            "--limit",
            str(self.settings.account_history_limit),
            "--headless",
        ]
        environment = dict(os.environ)
        environment["MINDSYNC_PROFILE_LOCK_TIMEOUT_SECONDS"] = "0.1"
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=self.settings.account_monitor_timeout_seconds + 5,
            check=False,
            env=environment,
        )
        for line in reversed(completed.stdout.splitlines()):
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict):
                return payload
        return {
            "ok": False,
            "error": {"code": "CLI_PROTOCOL_ERROR", "message": "账号监听未返回状态快照。"},
        }

    def poll_account_history(self) -> dict[str, Any]:
        with self._account_monitor_lock:
            return self._poll_account_history_locked()

    def _poll_account_history_locked(self) -> dict[str, Any]:
        try:
            payload = self._run_account_snapshot()
        except (OSError, subprocess.SubprocessError) as exc:
            payload = {
                "ok": False,
                "error": {"code": "ACCOUNT_MONITOR_FAILED", "message": str(exc)},
            }
        if payload.get("ok") is not True:
            error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
            code = str(error.get("code") or "ACCOUNT_MONITOR_FAILED")
            message = str(error.get("message") or "账号历史监听失败。")
            if code == "PROFILE_BUSY":
                self._account_monitor_last_error = None
                return {"status": "busy", "notified": 0}
            self._account_monitor_last_error = {"code": code, "message": message}
            return {"status": "error", "notified": 0, "error": self._account_monitor_last_error}

        records = payload.get("records") if isinstance(payload.get("records"), list) else []
        current: dict[str, dict[str, Any]] = {}
        for record in records:
            if not isinstance(record, dict):
                continue
            identity = self._history_identity(record)
            if identity:
                current[identity] = record
        snapshot_key = "account_history_snapshot_v2"
        previous_text = self.store.get_meta(snapshot_key)
        try:
            previous = json.loads(previous_text) if previous_text else None
        except json.JSONDecodeError:
            previous = None
        if isinstance(previous, dict) and previous and not current:
            self._account_monitor_last_error = {
                "code": "HISTORY_SNAPSHOT_INCOMPLETE",
                "message": "账号历史本轮为空，已保留上次快照且不会发出提醒。",
            }
            return {
                "status": "incomplete",
                "observed_count": 0,
                "notified": 0,
                "error": self._account_monitor_last_error,
            }
        notified = 0
        if isinstance(previous, dict):
            for identity, record in current.items():
                current_status = str(record.get("status") or "processing")
                old = previous.get(identity)
                old_status = str(old.get("status") or "processing") if isinstance(old, dict) else None
                if current_status == old_status or current_status not in {"completed", "failed"}:
                    continue
                task_id = record.get("task_id")
                if (
                    current_status == "completed"
                    and isinstance(task_id, str)
                    and self.store.has_completion_notification(task_id)
                ):
                    continue
                task_label = f"任务 {task_id}" if task_id else "一个新任务"
                if current_status == "completed":
                    self.notifier.notify("MindSync 视频生成完成", f"{task_label}已完成。")
                else:
                    self.notifier.notify("MindSync 视频生成失败", f"{task_label}失败或已取消。")
                notified += 1
        merged = dict(previous) if isinstance(previous, dict) else {}
        merged.update(current)
        if len(merged) > 400:
            merged = dict(list(merged.items())[-400:])
        self.store.set_meta(
            snapshot_key,
            json.dumps(merged, ensure_ascii=False, separators=(",", ":")),
        )
        self._account_monitor_last_success = time.time()
        self._account_monitor_last_error = None
        self._account_monitor_observed_count = len(current)
        return {
            "status": "baseline" if previous is None else "ready",
            "observed_count": len(current),
            "notified": notified,
        }

    def request_import(self, delivery_id: str) -> tuple[dict[str, Any], bool]:
        if not self.settings.auto_import:
            raise ValueError("AUTO_IMPORT_DISABLED")
        delivery = self.store.get(delivery_id)
        if delivery is None:
            raise KeyError(delivery_id)
        if delivery["status"] in ACTIVE_STATUSES | {"importing"}:
            return delivery, False
        if delivery["status"] == "completed":
            return delivery, False
        if delivery["status"] == "import_unknown":
            raise ValueError("IMPORT_RESULT_UNKNOWN")
        if delivery["status"] == "failed" and delivery.get("error_code") not in RECOVERABLE_IMPORT_ERRORS:
            raise ValueError("DELIVERY_NOT_RECOVERABLE")
        if delivery["status"] not in {"downloaded", "failed"}:
            raise ValueError("DELIVERY_NOT_IMPORTABLE")

        managed_value = delivery.get("managed_path")
        if not managed_value:
            raise ValueError("MANAGED_FILE_UNAVAILABLE")
        managed_path = Path(managed_value).expanduser().resolve()
        try:
            managed_path.relative_to(self.settings.output_root.resolve())
        except ValueError as exc:
            raise ValueError("MANAGED_FILE_OUTSIDE_OUTPUT") from exc
        if (
            not managed_path.is_file()
            or managed_path.suffix.lower() not in VIDEO_SUFFIXES
            or not _video_header_is_valid(managed_path)
        ):
            raise ValueError("MANAGED_FILE_INVALID")

        return (
            self.store.update(
                delivery_id,
                status="ready",
                error_code=None,
                error_message=None,
                import_attempts=0,
                next_attempt_at=None,
                notified_terminal=0,
            ),
            True,
        )

    def reconcile_confirmed_imports(self, *, limit: int = 50) -> int:
        """Repair false-unknown records only when the open draft proves the exact file exists."""
        already_contains = getattr(self.importer, "already_contains", None)
        if not callable(already_contains):
            return 0
        repaired = 0
        for delivery in self.store.list({"import_unknown"}, limit=limit):
            candidates = [
                Path(value)
                for value in (delivery.get("source_path"), delivery.get("managed_path"))
                if value
            ]
            if not candidates or not already_contains(*candidates):
                continue
            self.store.update(
                delivery["id"],
                status="completed",
                error_code=None,
                error_message=None,
                next_attempt_at=None,
            )
            repaired += 1
            LOGGER.info(
                "Reconciled confirmed Jianying import delivery=%s task=%s",
                delivery["id"],
                delivery.get("remote_task_id"),
            )
        return repaired

    def _bridge_completion_rows(self) -> list[dict[str, Any]]:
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
                "SELECT id, kind, status, remote_task_id, result_path, media_type, "
                f"{payload_column}, updated_at "
                "FROM jobs WHERE status IN ('downloading', 'completed') AND kind = 'video' "
                "ORDER BY updated_at ASC"
            ).fetchall()
            items: list[dict[str, Any]] = []
            for row in rows:
                item = dict(row)
                try:
                    payload = json.loads(item.pop("payload_json") or "{}")
                except (TypeError, json.JSONDecodeError):
                    payload = {}
                item["ip_role"] = _normalise_ip_role(payload.get("ip_role"))
                item["brand"] = payload.get("brand")
                item["talking_head_number"] = payload.get("talking_head_number")
                item["segment_number"] = payload.get("segment_number")
                item["generation_attempt"] = payload.get("generation_attempt")
                item["duration_seconds"] = payload.get("duration_seconds")
                items.append(item)
            return items
        except sqlite3.Error:
            return []
        finally:
            connection.close()

    def discover_bridge_jobs(self) -> int:
        rows = self._bridge_completion_rows()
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
                    brand=row.get("brand"),
                    talking_head_number=row.get("talking_head_number"),
                    segment_number=row.get("segment_number"),
                    generation_attempt=row.get("generation_attempt"),
                    duration_seconds=row.get("duration_seconds"),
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
                status_value=("ready" if row["result_path"] else "waiting_bridge_file"),
                remote_task_id=row["remote_task_id"],
                ip_role=row.get("ip_role"),
                brand=row.get("brand"),
                talking_head_number=row.get("talking_head_number"),
                segment_number=row.get("segment_number"),
                generation_attempt=row.get("generation_attempt"),
                duration_seconds=row.get("duration_seconds"),
                source_path=row["result_path"],
            )
            if created:
                created_count += 1
                delivery = self._notify_generation_completed_once(delivery)
            elif delivery["status"] == "baseline":
                continue
            else:
                updates = {
                    key: row[key]
                    for key in (
                        "ip_role",
                        "brand",
                        "talking_head_number",
                        "segment_number",
                        "generation_attempt",
                        "duration_seconds",
                    )
                    if row.get(key) is not None and delivery.get(key) is None
                }
                if row["result_path"] and not delivery.get("source_path"):
                    updates.update(source_path=row["result_path"], status="ready")
                if updates:
                    delivery = self.store.update(delivery["id"], **updates)
            if row["result_path"]:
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
                remote_task_id = _task_id_from_filename(path)
                target = titled_download_path(
                    path, delivery.get("title"), result_number=index + 1
                )
                if target != path:
                    try:
                        path.replace(target)
                        path = target
                    except OSError:
                        LOGGER.exception(
                            "Could not rename MindSync download %s to task title", path
                        )
                if index == 0:
                    updated = self.store.update(
                        delivery["id"],
                        source_path=str(path),
                        remote_task_id=remote_task_id,
                        status="ready",
                    )
                else:
                    updated, _ = self.store.create(
                        source="quark",
                        external_id=f"{delivery['external_id']}:result:{index + 1}",
                        title=f"{delivery['title']} - 结果 {index + 1}",
                        status_value="ready",
                        remote_task_id=remote_task_id,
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
        reserved = {
            Path(item["managed_path"]).name
            for item in self.store.list(limit=10_000)
            if item.get("managed_path") and item["id"] != delivery["id"]
        }
        canonical_stem = canonical_video_stem(delivery)
        if canonical_stem:
            candidate = self.settings.output_root / f"{canonical_stem}{suffix}"
            if candidate.name not in reserved and not candidate.exists():
                return candidate
            result_number = 2
            while True:
                candidate = self.settings.output_root / (
                    f"{canonical_stem}_结果{result_number}{suffix}"
                )
                if candidate.name not in reserved and not candidate.exists():
                    return candidate
                result_number += 1

        date_text = time.strftime("%m%d", time.localtime(float(delivery["created_at"])))
        role = _normalise_ip_role(delivery.get("ip_role")) or "未识别IP"
        prefix = f"{date_text}_{role}_口播"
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
                prepared = self.store.update(
                    delivery["id"],
                    source_path=str(path),
                    managed_path=None,
                    media_sha256=None,
                    status="ready",
                )
                first_result = self._prepare_source(prepared)
                continue
            item, created = self.store.create(
                source=delivery["source"],
                external_id=f"{delivery['external_id']}:archive:{index}",
                title=f"{delivery['title']} - 结果 {index}",
                status_value="ready",
                remote_task_id=delivery["remote_task_id"],
                fingerprint=delivery["fingerprint"],
                ip_role=delivery.get("ip_role"),
                brand=delivery.get("brand"),
                talking_head_number=delivery.get("talking_head_number"),
                segment_number=delivery.get("segment_number"),
                generation_attempt=delivery.get("generation_attempt"),
                duration_seconds=delivery.get("duration_seconds"),
                source_path=str(path),
            )
            if created or not item.get("managed_path"):
                item = self.store.update(
                    item["id"],
                    source_path=str(path),
                    managed_path=None,
                    media_sha256=None,
                    status="ready",
                )
                self._prepare_source(item)
        assert first_result is not None
        return first_result

    def _notify_ready_once(self, delivery: dict[str, Any]) -> dict[str, Any]:
        if delivery["notified_ready"]:
            return delivery
        self.notifier.notify("MindSync 视频已下载", "本地视频文件已准备完成。")
        return self.store.update(delivery["id"], notified_ready=1)

    def _notify_generation_completed_once(self, delivery: dict[str, Any]) -> dict[str, Any]:
        if delivery["notified_completed"]:
            return delivery
        details: list[str] = []
        if delivery.get("ip_role"):
            details.append(str(delivery["ip_role"]))
        if delivery.get("remote_task_id"):
            details.append(f"任务 {delivery['remote_task_id']}")
        suffix = f"（{' · '.join(details)}）" if details else ""
        self.notifier.notify("MindSync 视频生成完成", f"视频已生成{suffix}。")
        return self.store.update(delivery["id"], notified_completed=1)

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
        if not self.settings.auto_import:
            return self.store.update(
                delivery["id"],
                status="downloaded",
                error_code=None,
                error_message=None,
                next_attempt_at=None,
            )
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
        duplicate = self.store.prior_with_hash(
            delivery["media_sha256"],
            delivery_id=delivery["id"],
            created_at=float(delivery["created_at"]),
        )
        if duplicate is not None:
            if duplicate["status"] != "completed":
                blocked = self.store.update(
                    delivery["id"],
                    status="import_unknown",
                    duplicate_of=duplicate["id"],
                    error_code="DUPLICATE_IMPORT_BLOCKED",
                    error_message=(
                        "相同内容的较早交付尚未确认成功，已阻止再次操作剪映以避免重复导入。"
                    ),
                    next_attempt_at=None,
                )
                return self._notify_terminal_once(
                    blocked, "检测到同内容视频，已阻止重复操作剪映。"
                )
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
        LOGGER.info(
            "Starting exact Jianying import delivery=%s task=%s file=%s attempt=%d",
            delivery["id"],
            delivery.get("remote_task_id"),
            managed_path.name,
            attempts,
        )
        delivery = self.store.update(
            delivery["id"],
            status="importing",
            error_code=None,
            error_message=None,
            import_attempts=attempts,
            next_attempt_at=None,
        )
        imported, code, message = self.importer.import_file(Path(delivery["managed_path"]))
        LOGGER.info(
            "Finished Jianying import delivery=%s imported=%s code=%s",
            delivery["id"],
            imported,
            code,
        )
        if imported:
            completed = self.store.update(
                delivery["id"],
                status="completed",
                error_code=None,
                error_message=None,
                next_attempt_at=None,
            )
            return self._notify_terminal_once(completed, "视频已导入当前剪映草稿的媒体库。")
        terminal = code in {"IMPORT_UNKNOWN", "IMPORT_DRAFT_CHANGED"}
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
            return self._notify_terminal_once(
                failed,
                "剪映导入结果异常，程序不会自动重试以免重复或批量导入。",
            )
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

    async def _account_monitor_loop(self) -> None:
        while True:
            started = time.monotonic()
            try:
                await asyncio.to_thread(self.poll_account_history)
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("MindSync account history monitor failed")
            elapsed = time.monotonic() - started
            await asyncio.sleep(max(0.5, self.settings.account_monitor_seconds - elapsed))

    def health(self) -> dict[str, Any]:
        active = self.store.list(
            ACTIVE_STATUSES | {"waiting_download", "waiting_bridge_file", "importing"},
            limit=500,
        )
        download_scan_since = self.store.get_meta("download_scan_baseline_time")
        importer_diagnostics = getattr(self.importer, "diagnostics", None)
        jianying: dict[str, Any] | None = None
        if callable(importer_diagnostics):
            try:
                jianying = importer_diagnostics()
            except Exception as exc:
                jianying = {
                    "draft_detected": False,
                    "code": "DIAGNOSTICS_FAILED",
                    "message": str(exc),
                    "current_draft": None,
                    "material_relations": None,
                }
        return {
            "ok": True,
            "delivery_version": DELIVERY_VERSION,
            "worker_running": self._worker is not None and not self._worker.done(),
            "download_watcher_running": (
                self._download_watcher is not None and not self._download_watcher.done()
            ),
            "account_monitor": {
                "enabled": self.settings.account_monitor_enabled,
                "running": self._account_monitor is not None and not self._account_monitor.done(),
                "poll_seconds": self.settings.account_monitor_seconds,
                "last_success": self._account_monitor_last_success,
                "last_error": self._account_monitor_last_error,
                "observed_count": self._account_monitor_observed_count,
                "baseline_initialized": self.store.get_meta("account_history_snapshot_v2") is not None,
            },
            "notification_enabled": True,
            "completion_notification_timing": "account_completed",
            "auto_import": self.settings.auto_import,
            "import_mode": (
                "disabled"
                if not self.settings.auto_import
                else "turbo"
                if self.settings.idle_seconds == 0
                else "safe"
            ),
            "target_remote_task_id": self.settings.target_remote_task_id,
            "poll_seconds": self.settings.scan_seconds,
            "pending_deliveries": len(active),
            "waiting_downloads": sum(
                item["status"] in {"waiting_download", "waiting_bridge_file"}
                for item in active
            ),
            "waiting_for_jianying": sum(
                item["status"] in {"waiting_idle", "waiting_editor", "waiting_permission"}
                for item in active
            ),
            "deferred_imports": sum(
                bool(item.get("next_attempt_at") and item["next_attempt_at"] > time.time())
                for item in active
            ),
            "jianying": jianying,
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
// @version      0.9.9
// @description  MindSync 完成提醒并按网页任务标题命名下载文件
// @match        https://agent.mindsync.com.cn/ai-creation/video-generation-2*
// @grant        GM_xmlhttpRequest
// @connect      127.0.0.1
// @updateURL    http://127.0.0.1:8790/mindsync-delivery.user.js
// @downloadURL  http://127.0.0.1:8790/mindsync-delivery.user.js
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
  let pendingDownloadName = null;
  const namedAnchors = new WeakSet();
  const nativeAnchorClick = HTMLAnchorElement.prototype.click;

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

  function taskTitle(card) {
    const excluded = /^(?:已完成|处理中|生成中|排队中|失败|已取消|再做一条|下载|改名|全能参考|专业模式|\d{1,2}s|\d{3,4}p|\d+:\d+)$/;
    const preferred = [...card.querySelectorAll('h1, h2, h3, h4, h5, h6, [data-task-title], [data-testid*="title"]')]
      .map(node => normalise(node.innerText || node.textContent))
      .find(value => value && value.length <= 180 && !excluded.test(value));
    if (preferred) return preferred;
    const fallback = String(card.innerText || '')
      .split(/\n+/)
      .map(normalise)
      .find(value => value && value.length <= 180 && !excluded.test(value));
    const statusBoundary = normalise(fallback || card.innerText)
      .match(/^(.*?)\s+(?:已完成|处理中|生成中|排队中|失败|已取消)(?:\s|$)/);
    return normalise(statusBoundary?.[1] || fallback) || 'MindSync任务';
  }

  function taskCard(button) {
    const legacyCard = button?.closest('article') || null;
    let node = button?.parentElement || null;
    while (node && node !== document.body) {
      const downloads = downloadButtons(node);
      if (downloads.length > 1) break;
      const text = normalise(node.innerText);
      if (downloads.length === 1 && downloads[0] === button &&
          /(?:已完成|处理中|生成中|排队中|失败|已取消)/.test(text)) {
        return node;
      }
      node = node.parentElement;
    }
    return legacyCard;
  }

  function taskCards() {
    return [...new Set(
      downloadButtons(document)
        .map(taskCard)
        .filter(Boolean)
    )];
  }

  function isDownloadButton(button) {
    const hint = normalise([
      button?.getAttribute?.('title'), button?.getAttribute?.('aria-label'), button?.innerText
    ].filter(Boolean).join(' '));
    return /下载当前任务全部结果/.test(hint);
  }

  function downloadButtons(root) {
    return [...root.querySelectorAll('button, [role="button"]')].filter(isDownloadButton);
  }

  function safeFilenameStem(value) {
    const cleaned = normalise(value)
      .replace(/[\\/:*?"<>|\u0000-\u001f\u007f]+/g, '_')
      .replace(/[. ]+$/g, '')
      .slice(0, 160)
      .replace(/[. ]+$/g, '');
    return cleaned || 'MindSync任务';
  }

  function resultCount(card) {
    return Math.max(1, Math.min(10,
      card.querySelectorAll('video').length ||
      [...card.querySelectorAll('button, [role="button"]')].filter(button => (button.getAttribute('aria-label') || '').includes('查看第')).length ||
      1
    ));
  }

  function downloadExtension(anchor) {
    const candidates = [anchor.download, anchor.getAttribute('href'), anchor.href];
    for (const candidate of candidates) {
      const match = String(candidate || '').match(/\.(mp4|mov|webm|zip|png|jpe?g|webp|gif|mp3|wav|m4a)(?:$|[?#])/i);
      if (match) return `.${match[1].toLowerCase().replace('jpeg', 'jpg')}`;
    }
    return '';
  }

  function armDownloadName(card) {
    pendingDownloadName = {
      stem: safeFilenameStem(taskTitle(card)),
      count: resultCount(card),
      index: 1,
      expiresAt: Date.now() + 15000
    };
  }

  function applyDownloadName(anchor) {
    const pending = pendingDownloadName;
    if (!pending || Date.now() > pending.expiresAt || namedAnchors.has(anchor)) return;
    namedAnchors.add(anchor);
    const suffix = pending.index > 1 ? `_结果${pending.index}` : '';
    const extension = downloadExtension(anchor);
    anchor.setAttribute('download', `${pending.stem}${suffix}${extension}`);
    pending.index += 1;
    if (pending.index > pending.count) pendingDownloadName = null;
  }

  HTMLAnchorElement.prototype.click = function (...args) {
    applyDownloadName(this);
    return nativeAnchorClick.apply(this, args);
  };

  function reportManualDownload(card) {
    const raw = normalise(card?.innerText);
    const title = taskTitle(card);
    const clickedAt = Date.now();
    const key = `manual-${hash(`${title}|${raw}|${clickedAt}`)}`;
    state[key] = {
      status: 'completed',
      title,
      filenameStem: safeFilenameStem(title),
      downloadClicked: true,
      downloadClickedAt: clickedAt,
      updatedAt: clickedAt
    };
    save();
    report({
      event_id: key,
      fingerprint: hash(`${title}|${raw}`),
      title,
      completed_at_text: (raw.match(/(?:今天|\d{2}-\d{2})\s+\d{1,2}:\d{2}/) || [''])[0],
      download_clicked_at_ms: clickedAt,
      result_count: resultCount(card),
      ip_role: ipRole(raw)
    }, key);
  }

  document.addEventListener('click', event => {
    const target = event.target instanceof Element ? event.target : null;
    const candidate = target?.closest('button, [role="button"]');
    const button = isDownloadButton(candidate) ? candidate : null;
    const card = button ? taskCard(button) : null;
    if (card) {
      armDownloadName(card);
      reportManualDownload(card);
    }
    const anchor = target?.closest('a');
    if (anchor) applyDownloadName(anchor);
  }, true);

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

  function report(payload, key, afterReport) {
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
          if (afterReport) afterReport();
        }
      }
    });
  }

  async function scan() {
    if (scanning) return;
    scanning = true;
    try {
      const cards = taskCards();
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
        const title = taskTitle(card);
        const count = resultCount(card);
        const payload = {
          event_id: eventId,
          fingerprint: key,
          title,
          completed_at_text: (raw.match(/(?:今天|\d{2}-\d{2})\s+\d{1,2}:\d{2}/) || [''])[0],
          download_clicked_at_ms: previous?.downloadClickedAt || Date.now(),
          result_count: count,
          ip_role: ipRole(raw)
        };
        const download = async () => {
          if (state[key]?.downloadClicked) return;
          const button = downloadButtons(card)[0];
          if (!button || button.disabled) return;
          armDownloadName(card);
          state[key] = {...state[key], status: 'completed', title, filenameStem: safeFilenameStem(title), downloadClicked: true, downloadClickedAt: Date.now(), reported: true, updatedAt: Date.now()};
          save();
          button.click();
          await new Promise(resolve => setTimeout(resolve, 1200));
        };
        if (!state[key]?.reported) {
          report(payload, key, download);
        } else {
          await download();
        }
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

    @app.post("/v1/deliveries/{delivery_id}/import", status_code=status.HTTP_202_ACCEPTED)
    async def import_delivery(
        delivery_id: str, body: DeliveryImportRequest
    ) -> dict[str, Any]:
        if body.confirm is not True:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="confirm must be true",
            )
        try:
            delivery, queued = engine.request_import(delivery_id)
        except KeyError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="delivery not found"
            ) from None
        except ValueError as exc:
            code = str(exc)
            status_code = (
                status.HTTP_409_CONFLICT
                if code
                in {
                    "AUTO_IMPORT_DISABLED",
                    "IMPORT_RESULT_UNKNOWN",
                    "DELIVERY_NOT_RECOVERABLE",
                    "DELIVERY_NOT_IMPORTABLE",
                }
                else status.HTTP_422_UNPROCESSABLE_ENTITY
            )
            raise HTTPException(status_code=status_code, detail=code) from None
        return {**_public_delivery(delivery), "queued": queued}

    return app


def main() -> None:
    import uvicorn

    port = int(os.environ.get("MINDSYNC_DELIVERY_PORT", "8790"))
    uvicorn.run(create_app(), host="127.0.0.1", port=port, log_level="info")


if __name__ == "__main__":  # pragma: no cover
    main()

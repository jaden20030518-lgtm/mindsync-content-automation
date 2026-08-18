#!/usr/bin/env python3
"""Small, deliberately conservative CLI wrapper for MindSync creation pages.

The site does not expose a public API, so this tool drives the rendered page
with Playwright.  It keeps authentication in a dedicated browser profile and
never accepts a password as a command-line argument.
"""

from __future__ import annotations

import argparse
import base64
import errno
import fcntl
import hashlib
import json
import os
import re
import struct
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import mindsync_asset_matcher


__version__ = "0.12.0"

SITE_URL = "https://agent.mindsync.com.cn/"
VIDEO_URL = "https://agent.mindsync.com.cn/ai-creation/video-generation-2"
IMAGE_URL = "https://agent.mindsync.com.cn/ai-creation/image-generation-2"
REMOVE_SUBTITLES_URL = "https://agent.mindsync.com.cn/ai-creation/remove-subtitles"
PERSON_ASSET_URL_ENV = "MINDSYNC_PERSON_ASSET_URL"
ASSET_ROOT_ENV = "MINDSYNC_ASSET_ROOT"
XLSX_INPUT_ROOT_ENV = "MINDSYNC_XLSX_INPUT_ROOT"
PROMPT_SELECTOR = (
    'textarea[placeholder*="请描述"]:visible, '
    '[contenteditable="true"][data-placeholder*="结合参考"]:visible'
)
REFERENCE_TOKEN_PATTERN = re.compile(r"@((?:图片|视频|音频)\d+)")
SEND_SELECTOR = 'button[data-track-id="ai-creation.seedance.submit"]'
IMAGE_PROMPT_SELECTOR = 'textarea[placeholder="写下画面主体、商品卖点、构图、光线与风格。"]'
IMAGE_SEND_SELECTOR = 'button[data-track-id="ai-creation.image2.generate"]'
IMAGE_RESULT_BUTTON_SELECTOR = 'button[aria-label*="张图片详情"]'
DOWNLOAD_ALL_SELECTOR = 'button[title="下载当前任务全部结果"]'
SUBTITLE_UPLOAD_SELECTOR = 'input[type="file"][accept*="video/mp4"]'
SUBTITLE_DOWNLOAD_SELECTOR = 'button:has-text("下载视频")'
AUTHENTICATED_SELECTOR = (
    'button[title="查看余额账单"], '
    'button[title="点击查看账单"], '
    'button[aria-label="账号信息"]'
)
AUTH_STATE_FILENAME = "auth-state.json"
PROFILE_LOCK_FILENAME = "automation.lock"
LOGIN_ERROR_TEXT = "用户名/手机号或密码错误"
LOGIN_USERNAME_PLACEHOLDER = re.compile(r"^请输入(?:用户名或)?手机号$")
DEFAULT_MODEL = "Seedance 2.0 Fast"
DEFAULT_REFERENCE_MODE = "全能参考"
DEFAULT_RESOLUTION = "720p"
DEFAULT_VIDEO_RATIO = "9:16"
DEFAULT_VIDEO_DURATION = 4
DEFAULT_VIDEO_COUNT = 1
DEFAULT_IMAGE_MODEL = "Doubao-Seedream-5.0-Pro"
DEFAULT_IMAGE_RATIO = "9:16"
DEFAULT_IMAGE_RESOLUTION = "2K"
DEFAULT_IMAGE_COUNT = 1
DEFAULT_TIMEOUT_MS = 20000
DEFAULT_PROFILE_TEXT = "~/.mindsync-profile"
LEGACY_DEFAULT_PROFILE_TEXT = ".mindsync-profile"
BROWSER_CHANNEL_ENV = "MINDSYNC_BROWSER_CHANNEL"
MACOS_CHROME_APP = Path("/Applications/Google Chrome.app")
READY_TIMEOUT_SECONDS = 45
ASSET_READY_TIMEOUT_SECONDS = 60
HISTORY_READY_TIMEOUT_SECONDS = 12
DEFAULT_PROFILE_LOCK_TIMEOUT_SECONDS = 60.0
DEFAULT_PERSON_ASSET_LIMIT = 50
MAX_PERSON_ASSET_LIMIT = 200
DEFAULT_BENCHMARK_LIMIT = 5
MAX_BENCHMARK_LIMIT = 20
IMAGE_DOWNLOAD_EVENT_TIMEOUT_MS = 5000
RESULT_POLL_INTERVAL_MS = 250
SLOW_DOWNLOAD_SECONDS = 10.0
MAX_SUBTITLE_VIDEO_BYTES = 500 * 1024 * 1024
MAX_SUBTITLE_VIDEO_SECONDS = 30.0
SUBTITLE_VIDEO_SUFFIXES = {".mp4", ".mov"}
PERSON_ASSET_ID_PATTERN = re.compile(r"^asset-[A-Za-z0-9][A-Za-z0-9-]{3,127}$")
PERSON_ASSET_ID_SEARCH = re.compile(r"(?<![A-Za-z0-9-])asset-[A-Za-z0-9][A-Za-z0-9-]{3,127}(?![A-Za-z0-9-])")
PERSON_ASSET_NAV_LABELS = ("人物资产库", "人像资产库", "人物资产", "人像资产", "资产库")
VIDEO_MODEL_DURATIONS = {
    "Seedance 2.0 Fast": tuple(range(4, 16)),
    "Seedance 2.5 支持全能参考 / 首尾帧 new": tuple(range(4, 31)),
    "Seedance 2.0 Fast 支持全能参考 / 首尾帧": tuple(range(4, 16)),
    "Seedance 2.0 Mini 支持全能参考 / 首尾帧": tuple(range(4, 16)),
    "Seedance 2.0 支持全能参考 / 首尾帧": tuple(range(4, 16)),
    "Seedance-1.5-Pro 仅支持首尾帧": tuple(range(4, 13)),
    "Sora-2 仅支持首尾帧": (4, 8, 12),
    "Veo-3.1 仅支持首尾帧": (4, 6, 8),
    "Wan2.6-I2V 仅支持首尾帧": tuple(range(2, 16)),
    "可灵 V3 仅支持首尾帧": tuple(range(3, 16)),
    "可灵 V3 全能版 支持全能参考 / 首尾帧": tuple(range(3, 16)),
    "Gemini-Omni 支持文生 / 图生 / 视频编辑": tuple(range(3, 11)),
    "HappyHorse 支持图片 / 视频参考": tuple(range(4, 16)),
}
VIDEO_DURATIONS = tuple(
    sorted({duration for values in VIDEO_MODEL_DURATIONS.values() for duration in values})
)
VIDEO_COUNTS = tuple(range(1, 6))
IMAGE_COUNTS = tuple(range(1, 11))
IMAGE_RATIOS = ("1:1", "3:4", "4:3", "16:9", "9:16", "2:3", "3:2", "21:9")
IMAGE_RESOLUTIONS = ("2K", "3K")
VIDEO_COUNT_BUTTON_LABELS = ("设置生成数量", "设置视频数量")
IMAGE_COUNT_BUTTON_LABELS = ("设置生成数量", "设置图片数量")

EXIT_USAGE = 2
EXIT_AUTH = 3
EXIT_PAGE = 4
EXIT_SUBMIT_UNKNOWN = 5
EXIT_GENERATION = 6
EXIT_DOWNLOAD = 7


class CliError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        exit_code: int = EXIT_PAGE,
        *,
        details: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code
        self.details = details or {}


class JsonArgumentParser(argparse.ArgumentParser):
    """Raise structured usage errors instead of writing non-JSON stdout."""

    def error(self, message: str) -> None:
        raise CliError("USAGE", message, EXIT_USAGE)


def video_durations_for_model(model: str | None) -> tuple[int, ...]:
    selected = model or DEFAULT_MODEL
    if selected == "使用默认模型":
        selected = DEFAULT_MODEL
    durations = VIDEO_MODEL_DURATIONS.get(selected)
    if durations is None:
        raise CliError(
            "OPTION_UNAVAILABLE",
            f"尚未记录该模型的视频时长能力：{selected}",
            EXIT_USAGE,
        )
    return durations


def model_display_name(model: str) -> str:
    """Return the compact name shown after selecting a descriptive menu item."""
    for marker in (" 仅支持", " 支持", " 图片生成", " 默认通道"):
        if marker in model:
            return model.split(marker, 1)[0]
    return model


def emit(payload: dict[str, Any]) -> None:
    """Write exactly one machine-readable result to stdout."""
    print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


def log(message: str) -> None:
    print(message, file=sys.stderr)


def prompt_hash(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]


def default_profile_path() -> Path:
    raw = os.environ.get("MINDSYNC_PROFILE", DEFAULT_PROFILE_TEXT)
    return Path(raw).expanduser().resolve()


def resolve_profile_path(path: str | Path) -> Path:
    if str(path) == LEGACY_DEFAULT_PROFILE_TEXT:
        return default_profile_path()
    return Path(path).expanduser().resolve()


def private_dir(path: Path) -> Path:
    path = resolve_profile_path(path)
    path.mkdir(parents=True, exist_ok=True)
    try:
        path.chmod(0o700)
    except OSError:
        pass
    return path


def profile_lock_timeout_seconds() -> float:
    raw = os.environ.get("MINDSYNC_PROFILE_LOCK_TIMEOUT_SECONDS")
    if raw is None:
        return DEFAULT_PROFILE_LOCK_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError as exc:
        raise CliError(
            "INVALID_LOCK_TIMEOUT",
            "MINDSYNC_PROFILE_LOCK_TIMEOUT_SECONDS 必须是数字。",
            EXIT_USAGE,
        ) from exc
    if not 0.1 <= value <= 3600:
        raise CliError(
            "INVALID_LOCK_TIMEOUT",
            "MINDSYNC_PROFILE_LOCK_TIMEOUT_SECONDS 必须在 0.1 到 3600 秒之间。",
            EXIT_USAGE,
        )
    return value


@contextmanager
def profile_lock(profile: Path, *, timeout_seconds: float | None = None) -> Iterator[Path]:
    """Serialize every browser process that uses the same auth profile."""
    profile = private_dir(resolve_profile_path(profile))
    lock_path = profile / PROFILE_LOCK_FILENAME
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.monotonic() + (
        profile_lock_timeout_seconds() if timeout_seconds is None else max(0.0, timeout_seconds)
    )
    acquired = False
    try:
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                if time.monotonic() >= deadline:
                    raise CliError(
                        "PROFILE_BUSY",
                        "另一个 MindSync CLI、MCP 或 Bridge 操作正在使用同一登录 profile；本次操作未启动浏览器。",
                        EXIT_PAGE,
                        details={"retry_safe": True},
                    ) from exc
                time.sleep(0.1)
        os.ftruncate(descriptor, 0)
        os.write(
            descriptor,
            json.dumps({"pid": os.getpid(), "started_at": time.time()}).encode("ascii"),
        )
        os.fsync(descriptor)
        yield lock_path
    finally:
        if acquired:
            try:
                os.ftruncate(descriptor, 0)
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(descriptor)


def auth_state_path(profile: Path) -> Path:
    return profile / AUTH_STATE_FILENAME


def load_auth_state(profile: Path) -> tuple[dict[str, Any] | None, dict[str, dict[str, str]]]:
    state = auth_state_path(profile)
    if not state.is_file():
        return None, {}
    try:
        payload = json.loads(state.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, {}
    if not isinstance(payload, dict):
        return None, {}
    browser_state = {
        key: payload[key] for key in ("cookies", "origins") if key in payload
    }
    session_storage = payload.get("session_storage", {})
    if not isinstance(session_storage, dict):
        session_storage = {}
    return browser_state or None, session_storage


def save_auth_state(context: Any, profile: Path) -> Path:
    state = auth_state_path(private_dir(profile))
    payload = context.storage_state()
    session_storage: dict[str, dict[str, str]] = {}
    for page in context.pages:
        try:
            origin = page.evaluate("location.origin")
            values = page.evaluate(
                """() => {
                    const result = {};
                    for (let index = 0; index < sessionStorage.length; index += 1) {
                        const key = sessionStorage.key(index);
                        if (key !== null) result[key] = sessionStorage.getItem(key);
                    }
                    return result;
                }"""
            )
        except Exception:
            continue
        if isinstance(origin, str) and origin not in ("", "null") and isinstance(values, dict):
            session_storage[origin] = {
                str(key): str(value) for key, value in values.items() if value is not None
            }
    payload["session_storage"] = session_storage
    temporary = state.with_suffix(state.suffix + ".part")
    try:
        temporary.unlink(missing_ok=True)
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False)
        temporary.replace(state)
        state.chmod(0o600)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return state


def import_playwright():
    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover - depends on local setup
        raise CliError(
            "PLAYWRIGHT_MISSING",
            "请先安装依赖：pip install -r requirements.txt && playwright install chromium",
            EXIT_PAGE,
        ) from exc
    return sync_playwright, PlaywrightTimeoutError


def preferred_browser_channel() -> str | None:
    """Prefer a full system browser for media codecs; allow a bundled fallback."""
    configured = os.environ.get(BROWSER_CHANNEL_ENV, "").strip()
    if configured.lower() in {"bundled", "chromium"}:
        return None
    if configured:
        return configured
    if sys.platform == "darwin" and MACOS_CHROME_APP.is_dir():
        return "chrome"
    return None


@contextmanager
def browser_session(profile: Path, *, headless: bool, timeout_ms: int) -> Iterator[Any]:
    sync_playwright, _ = import_playwright()
    profile = private_dir(resolve_profile_path(profile))
    with profile_lock(profile):
        browser_state, session_storage = load_auth_state(profile)
        with sync_playwright() as playwright:
            launch_options: dict[str, Any] = {"headless": headless}
            channel = preferred_browser_channel()
            if channel:
                launch_options["channel"] = channel
            try:
                browser = playwright.chromium.launch(**launch_options)
            except Exception as exc:
                message = str(exc)
                if "Executable doesn't exist" in message or "playwright install" in message:
                    raise CliError(
                        "BROWSER_MISSING",
                        "Chromium 尚未安装：请运行 playwright install chromium。",
                        EXIT_PAGE,
                    ) from exc
                raise CliError(
                    "BROWSER_LAUNCH_FAILED",
                    "无法启动 Chromium；请检查浏览器安装和当前运行权限。",
                    EXIT_PAGE,
                ) from exc
            context = browser.new_context(
                accept_downloads=True,
                storage_state=browser_state,
            )
            if session_storage:
                serialized = json.dumps(session_storage, ensure_ascii=False)
                context.add_init_script(
                    script=f"""(() => {{
                        const values = {serialized}[location.origin];
                        if (!values) return;
                        for (const [key, value] of Object.entries(values)) {{
                            window.sessionStorage.setItem(key, value);
                        }}
                    }})();"""
                )
            context.set_default_timeout(timeout_ms)
            try:
                yield context
            finally:
                try:
                    if any(is_authenticated(page) for page in context.pages):
                        save_auth_state(context, profile)
                except Exception:
                    log("警告：未能刷新 MindSync 登录状态。")
                finally:
                    context.close()
                    browser.close()


def first_page(context: Any) -> Any:
    page = context.pages[0] if context.pages else context.new_page()
    return page


def login_dialog(page: Any) -> Any:
    return page.get_by_role("dialog").filter(has_text="欢迎使用 MindSync")


def visible_items(locator: Any) -> list[Any]:
    """Return visible matches while tolerating detached responsive duplicates."""
    items: list[Any] = []
    try:
        count = locator.count()
    except Exception:
        return items
    for index in range(count):
        candidate = locator.nth(index) if hasattr(locator, "nth") else locator
        try:
            if candidate.is_visible():
                items.append(candidate)
        except Exception:
            continue
    return items


def any_visible(locator: Any) -> bool:
    return bool(visible_items(locator))


def unique_visible(locator: Any, error_message: str) -> Any:
    matches = visible_items(locator)
    if len(matches) != 1:
        raise CliError("PAGE_DRIFT", error_message, EXIT_PAGE)
    return matches[0]


def aria_button(page: Any, label: str) -> Any:
    return page.locator(f'button[aria-label="{label}"]')


def wait_for_unique_visible(
    page: Any,
    locator: Any,
    error_message: str,
    timeout_seconds: float = READY_TIMEOUT_SECONDS,
) -> Any:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        matches = visible_items(locator)
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise CliError("PAGE_DRIFT", error_message, EXIT_PAGE)
        page.wait_for_timeout(100)
    raise CliError("PAGE_DRIFT", error_message, EXIT_PAGE)


def has_login_surface(page: Any) -> bool:
    return (
        any_visible(login_dialog(page))
        or any_visible(page.get_by_role("button", name="登录", exact=True))
        or any_visible(page.get_by_role("button", name="密码登录", exact=True))
    )


def is_authenticated(page: Any) -> bool:
    # The anonymous preview can render creation controls behind the login layer,
    # so require the account-only billing control as a positive marker.
    account = page.locator(AUTHENTICATED_SELECTOR)
    return any_visible(account) and not has_login_surface(page)


def same_origin_path(actual: str, expected: str) -> bool:
    actual_url = urlsplit(actual)
    expected_url = urlsplit(expected)
    actual_path = actual_url.path.rstrip("/") or "/"
    expected_path = expected_url.path.rstrip("/") or "/"
    return (
        actual_url.scheme.lower() == expected_url.scheme.lower()
        and actual_url.netloc.lower() == expected_url.netloc.lower()
        and actual_path == expected_path
    )


def wait_for_auth_or_login(page: Any, timeout_seconds: int) -> bool:
    """Return True for the workspace and False for a rendered login surface."""
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if is_authenticated(page):
            return True
        if has_login_surface(page):
            return False
        page.wait_for_timeout(250)
    raise CliError("PAGE_NOT_READY", "MindSync 页面未能完成加载。", EXIT_PAGE)


def wait_for_creation_ready(
    page: Any,
    *,
    expected_url: str,
    prompt_selector: str,
    send_selector: str,
    timeout_seconds: int = READY_TIMEOUT_SECONDS,
) -> None:
    deadline = time.monotonic() + max(1, timeout_seconds)
    while time.monotonic() < deadline:
        if has_login_surface(page):
            raise CliError("AUTH_REQUIRED", "当前浏览器配置未登录 MindSync。", EXIT_AUTH)
        prompt = page.locator(prompt_selector)
        send = page.locator(send_selector)
        if (
            same_origin_path(page.url, expected_url)
            and is_authenticated(page)
            and prompt.count() == 1
            and send.count() == 1
            and any_visible(prompt)
            and any_visible(send)
        ):
            return
        page.wait_for_timeout(250)

    if not same_origin_path(page.url, expected_url):
        raise CliError("PAGE_DRIFT", "MindSync 跳转到了非预期页面。", EXIT_PAGE)
    if not is_authenticated(page):
        raise CliError("AUTH_REQUIRED", "当前浏览器配置未登录 MindSync。", EXIT_AUTH)
    raise CliError("PAGE_NOT_READY", "MindSync 创作页面未在限定时间内就绪。", EXIT_PAGE)


def goto_video_page(page: Any) -> None:
    page.goto(VIDEO_URL, wait_until="domcontentloaded")
    wait_for_creation_ready(
        page,
        expected_url=VIDEO_URL,
        prompt_selector=PROMPT_SELECTOR,
        send_selector=SEND_SELECTOR,
    )
    wait_for_video_controls(page)


def wait_for_video_controls(
    page: Any, timeout_seconds: int = READY_TIMEOUT_SECONDS
) -> None:
    labels = (
        "模型选择",
        "参考模式选择",
        "设置视频时长",
        "打开更多参数设置",
        "插入素材引用",
    )
    deadline = time.monotonic() + max(1, timeout_seconds)
    while time.monotonic() < deadline:
        if has_login_surface(page) or not is_authenticated(page):
            raise CliError("AUTH_REQUIRED", "等待视频控件时登录状态已失效。", EXIT_AUTH)
        if not same_origin_path(page.url, VIDEO_URL):
            raise CliError("PAGE_DRIFT", "等待视频控件时离开了视频生成页面。", EXIT_PAGE)
        counts = [
            len(visible_items(aria_button(page, label)))
            for label in labels
        ]
        if all(count == 1 for count in counts):
            return
        if any(count > 1 for count in counts):
            raise CliError("PAGE_DRIFT", "新版视频页面存在重复控制项。", EXIT_PAGE)
        page.wait_for_timeout(100)
    raise CliError("PAGE_NOT_READY", "新版视频参数控件未在限定时间内就绪。", EXIT_PAGE)


def goto_image_page(page: Any) -> None:
    page.goto(IMAGE_URL, wait_until="domcontentloaded")
    wait_for_creation_ready(
        page,
        expected_url=IMAGE_URL,
        prompt_selector=IMAGE_PROMPT_SELECTOR,
        send_selector=IMAGE_SEND_SELECTOR,
    )


def goto_remove_subtitles_page(page: Any) -> None:
    page.goto(REMOVE_SUBTITLES_URL, wait_until="domcontentloaded")
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if has_login_surface(page):
            raise CliError("AUTH_REQUIRED", "当前浏览器配置未登录 MindSync。", EXIT_AUTH)
        upload = page.locator(SUBTITLE_UPLOAD_SELECTOR)
        if (
            same_origin_path(page.url, REMOVE_SUBTITLES_URL)
            and is_authenticated(page)
            and upload.count() == 1
        ):
            return
        page.wait_for_timeout(250)
    if not same_origin_path(page.url, REMOVE_SUBTITLES_URL):
        raise CliError("PAGE_DRIFT", "MindSync 跳转到了非预期去字幕页面。", EXIT_PAGE)
    if not is_authenticated(page):
        raise CliError("AUTH_REQUIRED", "当前浏览器配置未登录 MindSync。", EXIT_AUTH)
    raise CliError("PAGE_NOT_READY", "MindSync 去字幕页面未在限定时间内就绪。", EXIT_PAGE)


def wait_for_login(page: Any, timeout_seconds: int) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if any_visible(page.get_by_text(LOGIN_ERROR_TEXT, exact=True)):
            raise CliError("AUTH_FAILED", "MindSync 返回账号或密码错误。", EXIT_AUTH)
        if is_authenticated(page):
            return
        page.wait_for_timeout(250)
    raise CliError("AUTH_REQUIRED", "登录未完成或会话已失效。", EXIT_AUTH)


def login_from_env(page: Any, timeout_seconds: int) -> None:
    username = os.environ.get("MINDSYNC_USERNAME")
    password = os.environ.get("MINDSYNC_PASSWORD")
    if not username or not password:
        raise CliError(
            "CREDENTIALS_MISSING",
            "请在浏览器中手动登录，或设置 MINDSYNC_USERNAME/MINDSYNC_PASSWORD。",
            EXIT_AUTH,
        )
    password_login = page.get_by_role("button", name="密码登录", exact=True)
    if any_visible(password_login):
        unique_visible(password_login, "找不到唯一的密码登录入口。").click()
        page.wait_for_timeout(200)
    user_field = page.get_by_placeholder(LOGIN_USERNAME_PLACEHOLDER)
    pass_field = page.get_by_placeholder("请输入密码", exact=True)
    user_field.fill(username)
    pass_field.fill(password)
    form = page.locator("form").filter(has=user_field)
    form.get_by_role("button", name="登录", exact=True).click()
    wait_for_login(page, timeout_seconds)


def command_login(args: argparse.Namespace) -> dict[str, Any]:
    profile = private_dir(resolve_profile_path(args.profile))
    with browser_session(
        profile,
        headless=getattr(args, "headless", False),
        timeout_ms=args.timeout_ms,
    ) as context:
        page = first_page(context)
        page.goto(VIDEO_URL, wait_until="domcontentloaded")
        if wait_for_auth_or_login(page, min(args.wait_seconds, 30)):
            save_auth_state(context, profile)
            return {"status": "authenticated", "profile": str(profile)}
        if args.from_env:
            login_from_env(page, args.wait_seconds)
        else:
            log("请在打开的浏览器窗口中完成 MindSync 登录（验证码/CAPTCHA 请手动处理）。")
            log("登录成功后回到终端按回车继续。")
            input()
            wait_for_login(page, args.wait_seconds)
        save_auth_state(context, profile)
        return {"status": "authenticated", "profile": str(profile)}


def normalized_text(value: str | None) -> str:
    return " ".join((value or "").split())


def parse_numeric_text(value: str | None, suffixes: tuple[str, ...] = ()) -> int | None:
    text = normalized_text(value)
    if not text:
        return None
    suffix_pattern = "|".join(re.escape(item) for item in suffixes)
    pattern = (
        rf"(?<!\d)(\d+)\s*(?:{suffix_pattern})(?![\w])"
        if suffix_pattern
        else r"(?<!\d)(\d+)(?!\d)"
    )
    match = re.search(pattern, text, flags=re.IGNORECASE)
    return int(match.group(1)) if match else None


def choice_from_text(value: str | None, options: tuple[str, ...]) -> str | None:
    text = normalized_text(value)
    if not text:
        return None
    for option in sorted(options, key=len, reverse=True):
        pattern = rf"(?<![\w]){re.escape(option)}(?![\w])"
        if re.search(pattern, text, flags=re.IGNORECASE):
            return option
    return None


def button_text_any(page: Any, labels: tuple[str, ...]) -> str | None:
    for label in labels:
        locator = aria_button(page, label)
        matches = visible_items(locator)
        if len(matches) == 1:
            return normalized_text(matches[0].inner_text())
        if len(matches) > 1:
            return None
    return None


def upload_input(page: Any) -> Any:
    """Return the first media upload input when the page renders duplicates."""
    locator = page.locator('input[type="file"]')
    if locator.count() == 0:
        raise CliError("PAGE_DRIFT", "找不到素材上传控件。", EXIT_PAGE)
    return locator.first


def expected_asset_labels(assets: list[Path]) -> list[str]:
    """Map local media order to the labels MindSync assigns in its @ menu."""
    counters = {"图片": 0, "视频": 0, "音频": 0}
    labels: list[str] = []
    for asset in assets:
        suffix = asset.suffix.lower()
        if suffix in {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tiff", ".tif", ".gif", ".heic", ".heif"}:
            kind = "图片"
        elif suffix in {".mp4", ".mov"}:
            kind = "视频"
        elif suffix in {".mp3", ".wav"}:
            kind = "音频"
        else:
            raise CliError("ASSET_TYPE_UNSUPPORTED", f"MindSync 不支持该素材格式：{asset.name}", EXIT_USAGE)
        counters[kind] += 1
        labels.append(f"{kind}{counters[kind]}")
    return labels


def restore_prompt_text(page: Any, prompt: str) -> None:
    """Restore the exact reviewed prompt after inspecting the reference menu."""
    editor = page.locator(PROMPT_SELECTOR)
    if editor.count() != 1:
        raise CliError("PAGE_DRIFT", "找不到唯一的创意输入区。", EXIT_PAGE)
    editor.fill(prompt)


def prompt_reference_labels(prompt: str) -> list[str]:
    return [match.group(1) for match in REFERENCE_TOKEN_PATTERN.finditer(prompt)]


def bound_prompt_reference_labels(editor: Any) -> list[str]:
    references = editor.locator('span[data-label][contenteditable="false"]')
    return [
        str(references.nth(index).get_attribute("data-label") or "")
        for index in range(references.count())
    ]


def browser_prompt_canonical(text: str) -> str:
    """Mirror only the lossless whitespace normalisation of contenteditable."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return re.sub(r"[ \t]+(?=\n|$)", "", normalized)


def fill_prompt_with_bound_references(
    page: Any, prompt: str, available_labels: list[str]
) -> list[str]:
    """Type the prompt only after uploads so MindSync auto-binds every @ reference."""
    editor = page.locator(PROMPT_SELECTOR)
    if editor.count() != 1:
        raise CliError("PAGE_DRIFT", "找不到唯一的创意输入区。", EXIT_PAGE)
    references = prompt_reference_labels(prompt)
    missing = sorted(set(references) - set(available_labels))
    if missing:
        raise CliError(
            "REFERENCE_ASSET_MISSING",
            f"提示词引用了未上传的素材：{', '.join(missing)}；没有提交生成任务。",
            EXIT_PAGE,
            details={"missing": missing, "submitted": False},
        )
    editor.fill("")
    editor.click()
    page.context.grant_permissions(
        ["clipboard-read", "clipboard-write"],
        origin="https://agent.mindsync.com.cn",
    )
    page.evaluate("text => navigator.clipboard.writeText(text)", prompt)
    page.keyboard.press("Meta+V" if sys.platform == "darwin" else "Control+V")
    page.wait_for_timeout(500)
    blur_prompt_editor(page)
    page.wait_for_timeout(150)
    verified_prompt_text(page, prompt)
    return references


def verified_prompt_text(page: Any, prompt: str) -> None:
    """Fail closed unless reviewed text and every blue reference node are exact."""
    editor = page.locator(PROMPT_SELECTOR)
    if editor.count() != 1:
        raise CliError("PAGE_DRIFT", "找不到唯一的创意输入区。", EXIT_PAGE)
    try:
        actual = editor.input_value()
    except Exception:
        actual = editor.inner_text()
    if browser_prompt_canonical(actual) != browser_prompt_canonical(prompt):
        difference = next(
            (
                index
                for index, (expected_character, actual_character) in enumerate(
                    zip(prompt, actual)
                )
                if expected_character != actual_character
            ),
            min(len(prompt), len(actual)),
        )
        raise CliError(
            "PROMPT_CHANGED_BEFORE_SUBMIT",
            "页面提示词与审核文本不一致，因此没有提交生成任务。",
            EXIT_PAGE,
            details={
                "submitted": False,
                "expected_length": len(prompt),
                "actual_length": len(actual),
                "first_difference": difference,
                "expected_sha256_prefix": prompt_hash(prompt),
                "actual_sha256_prefix": prompt_hash(actual),
                "expected_context": repr(prompt[max(0, difference - 12) : difference + 12]),
                "actual_context": repr(actual[max(0, difference - 12) : difference + 12]),
            },
        )
    expected_references = prompt_reference_labels(prompt)
    actual_references = bound_prompt_reference_labels(editor)
    if actual_references != expected_references:
        raise CliError(
            "REFERENCE_BINDING_MISSING",
            "提示词中的素材编号不是完整的蓝色引用节点，因此没有提交生成任务。",
            EXIT_PAGE,
            details={
                "expected": expected_references,
                "observed": actual_references,
                "submitted": False,
            },
        )


def set_prompt_visual_text(page: Any, prompt: str) -> None:
    """Repair screenshot text without changing the editor's application state."""
    editor = page.locator(PROMPT_SELECTOR)
    if editor.count() != 1:
        raise CliError("PAGE_DRIFT", "找不到唯一的创意输入区。", EXIT_PAGE)
    editor.evaluate("(element, value) => { element.innerText = value; }", prompt)
    if editor.inner_text() != prompt:
        raise CliError(
            "PROMPT_CHANGED_BEFORE_SUBMIT",
            "审核截图中的提示词与待提交文本不一致。",
            EXIT_PAGE,
            details={"submitted": False},
        )


def blur_prompt_editor(page: Any) -> None:
    """Prevent the reference-menu button from inserting a literal @ token."""
    try:
        page.evaluate("document.activeElement && document.activeElement.blur()")
    except Exception:
        pass


def visible_asset_labels(
    page: Any, expected: list[str], *, prompt: str | None = None
) -> set[str]:
    """Read the website's actual accepted references from the @ asset menu."""
    buttons = visible_items(aria_button(page, "插入素材引用"))
    if not buttons:
        return set()
    if len(buttons) > 1:
        raise CliError("PAGE_DRIFT", "找不到唯一的素材引用菜单。", EXIT_PAGE)
    blur_prompt_editor(page)
    buttons[0].click()
    page.wait_for_timeout(150)
    try:
        return {
            label
            for label in expected
            if visible_items(page.get_by_text(label, exact=True))
        }
    finally:
        page.keyboard.press("Escape")
        if prompt is not None:
            restore_prompt_text(page, prompt)


def open_verified_asset_menu(
    page: Any, expected: list[str], *, prompt: str | None = None
) -> None:
    """Leave the verified @ menu open so a pre-submit screenshot proves the references."""
    if not expected:
        return
    buttons = visible_items(aria_button(page, "插入素材引用"))
    if len(buttons) != 1:
        raise CliError("PAGE_DRIFT", "截图前找不到唯一的素材引用菜单。", EXIT_PAGE)
    blur_prompt_editor(page)
    buttons[0].click()
    page.wait_for_timeout(150)
    observed = {
        label
        for label in expected
        if visible_items(page.get_by_text(label, exact=True))
    }
    if observed != set(expected):
        page.keyboard.press("Escape")
        if prompt is not None:
            restore_prompt_text(page, prompt)
        missing = [label for label in expected if label not in observed]
        raise CliError(
            "ASSET_UPLOAD_INCOMPLETE",
            f"截图前参考素材校验失败，缺少：{', '.join(missing)}；没有提交生成任务。",
            EXIT_PAGE,
            details={"expected": expected, "observed": sorted(observed), "submitted": False},
        )
    if prompt is not None:
        verified_prompt_text(page, prompt)


def wait_for_uploaded_assets(
    page: Any, assets: list[Path], *, prompt: str | None = None
) -> list[str]:
    """Fail closed unless every uploaded file is visible as a numbered reference."""
    expected = expected_asset_labels(assets)
    if not expected:
        return []
    deadline = time.monotonic() + ASSET_READY_TIMEOUT_SECONDS
    observed: set[str] = set()
    while time.monotonic() < deadline:
        observed = visible_asset_labels(page, expected, prompt=prompt)
        if observed == set(expected):
            return expected
        page.wait_for_timeout(500)
    missing = [label for label in expected if label not in observed]
    raise CliError(
        "ASSET_UPLOAD_INCOMPLETE",
        f"网页未确认全部参考素材，缺少：{', '.join(missing)}；没有提交生成任务。",
        EXIT_PAGE,
        details={"expected": expected, "observed": sorted(observed), "submitted": False},
    )


@contextmanager
def compatible_upload_path(asset: Path) -> Iterator[Path]:
    """Expose mislabeled QuickTime files as .mov without copying or transcoding."""
    if asset.suffix.lower() != ".mp4":
        yield asset
        return
    try:
        with asset.open("rb") as stream:
            header = stream.read(12)
    except OSError:
        yield asset
        return
    if len(header) < 12 or header[4:8] != b"ftyp" or header[8:12] != b"qt  ":
        yield asset
        return
    with tempfile.TemporaryDirectory(prefix=".mindsync-upload-", dir=asset.parent) as temporary:
        alias = Path(temporary) / f"{asset.stem}.mov"
        os.link(asset, alias)
        yield alias


def upload_assets_concurrently(page: Any, assets: list[Path]) -> list[str]:
    """Dispatch all references together, then fail closed on the numbered labels."""
    with ExitStack() as stack:
        upload_paths = [
            stack.enter_context(compatible_upload_path(asset)) for asset in assets
        ]
        upload_input(page).set_input_files([str(path) for path in upload_paths])
        return wait_for_uploaded_assets(page, assets)


def slider_value(slider: Any) -> int | None:
    try:
        parsed_input = parse_numeric_text(slider.input_value())
    except Exception:
        parsed_input = None
    if parsed_input is not None:
        return parsed_input
    for attribute in ("aria-valuenow", "value"):
        try:
            value = slider.get_attribute(attribute)
        except Exception:
            value = None
        parsed = parse_numeric_text(value)
        if parsed is not None:
            return parsed
    return None


def slider_matches(page: Any, patterns: tuple[str, ...]) -> list[Any]:
    if not patterns:
        return []
    combined = re.compile(
        "|".join(f"(?:{pattern})" for pattern in patterns),
        re.IGNORECASE,
    )
    try:
        locator = page.get_by_role("slider", name=combined)
    except Exception:
        return []
    return visible_items(locator)


def unique_slider(page: Any, patterns: tuple[str, ...], *, required: bool = True) -> Any | None:
    matches = slider_matches(page, patterns)
    if len(matches) > 1:
        raise CliError("PAGE_DRIFT", "找不到唯一的数字滑块。", EXIT_PAGE)
    if not matches:
        if required:
            raise CliError("PAGE_DRIFT", "找不到所需的数字滑块。", EXIT_PAGE)
        return None
    return matches[0]


def set_slider_value(slider: Any, value: int) -> None:
    minimum = parse_numeric_text(slider.get_attribute("aria-valuemin"))
    maximum = parse_numeric_text(slider.get_attribute("aria-valuemax"))
    if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
        raise CliError("OPTION_UNAVAILABLE", f"滑块不支持数值：{value}", EXIT_USAGE)
    try:
        tag_name = str(slider.evaluate("el => el.tagName")).lower()
    except Exception:
        tag_name = ""
    if tag_name == "input":
        try:
            slider.fill(str(value))
        except Exception:
            tag_name = ""
    if tag_name != "input":
        current = slider_value(slider)
        if current is None:
            raise CliError("PAGE_DRIFT", "数字滑块没有可读的当前值。", EXIT_PAGE)
        slider.focus()
        key = "ArrowRight" if value >= current else "ArrowLeft"
        for _ in range(100):
            if current == value:
                break
            previous = current
            slider.press(key)
            current = slider_value(slider)
            if current is None:
                raise CliError("PAGE_DRIFT", "数字滑块没有可读的当前值。", EXIT_PAGE)
            if current == previous or (key == "ArrowRight" and current > value) or (
                key == "ArrowLeft" and current < value
            ):
                raise CliError("OPTION_UNAVAILABLE", f"滑块不支持数值：{value}", EXIT_USAGE)
    try:
        slider.dispatch_event("change")
    except Exception:
        pass
    if slider_value(slider) != value:
        raise CliError("SETTINGS_MISMATCH", f"滑块未设置为请求值：{value}", EXIT_PAGE)


def set_custom_duration_slider(page: Any, value: int) -> bool:
    containers = visible_items(page.locator(".video-generation2-duration-slider"))
    if not containers:
        return False
    if len(containers) > 1:
        raise CliError("PAGE_DRIFT", "页面存在多个视频时长控件。", EXIT_PAGE)
    container = containers[0]
    bounds = re.search(r"(\d+)\s*-\s*(\d+)\s*秒", normalized_text(container.inner_text()))
    if bounds is None:
        raise CliError("PAGE_DRIFT", "无法读取视频时长范围。", EXIT_PAGE)
    minimum, maximum = (int(item) for item in bounds.groups())
    if value < minimum or value > maximum:
        raise CliError("OPTION_UNAVAILABLE", f"视频时长不可用：{value}", EXIT_USAGE)

    rails = visible_items(container.locator(".t-slider__rail"))
    if len(rails) != 1:
        raise CliError("PAGE_DRIFT", "找不到唯一的自定义视频时长滑轨。", EXIT_PAGE)
    rail = rails[0]
    box = rail.bounding_box()
    if not box or box["width"] <= 0 or box["height"] <= 0:
        raise CliError("PAGE_DRIFT", "无法读取视频时长滑轨尺寸。", EXIT_PAGE)
    fraction = (value - minimum) / (maximum - minimum)
    rail.click(
        position={
            "x": max(1.0, min(box["width"] - 1.0, box["width"] * fraction)),
            "y": box["height"] / 2,
        },
        force=True,
    )

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        duration_text = button_text_any(page, ("设置视频时长",))
        if parse_numeric_text(duration_text, ("秒", "s")) == value:
            return True
        page.wait_for_timeout(100)
    raise CliError("SETTINGS_MISMATCH", f"视频时长未设置为请求值：{value}", EXIT_PAGE)


def custom_duration_slider_ready(page: Any) -> bool:
    containers = visible_items(page.locator(".video-generation2-duration-slider"))
    if len(containers) > 1:
        raise CliError("PAGE_DRIFT", "页面存在多个视频时长控件。", EXIT_PAGE)
    if not containers:
        return False
    rails = visible_items(containers[0].locator(".t-slider__rail"))
    if len(rails) > 1:
        raise CliError("PAGE_DRIFT", "页面存在多个自定义视频时长滑轨。", EXIT_PAGE)
    return len(rails) == 1


def set_numeric_slider(
    page: Any,
    *,
    button_labels: tuple[str, ...],
    slider_patterns: tuple[str, ...],
    value: int,
    open_advanced: bool = False,
) -> None:
    existing = unique_slider(page, slider_patterns, required=False)
    if existing is not None and slider_value(existing) == value:
        return
    opener: Any | None = None
    for label in button_labels:
        locator = aria_button(page, label)
        matches = visible_items(locator)
        if len(matches) > 1:
            raise CliError("PAGE_DRIFT", f"找不到唯一的{label}控件。", EXIT_PAGE)
        if matches:
            opener = matches[0]
            break
    if opener is not None:
        opener.click()
    elif open_advanced:
        menu = aria_button(page, "打开更多参数设置")
        unique_visible(menu, "找不到唯一的高级参数控件。").click()
    else:
        raise CliError("PAGE_DRIFT", "找不到数字设置控件。", EXIT_PAGE)
    deadline = time.monotonic() + 5
    slider: Any | None = None
    is_duration = any(
        pattern in {"视频时长", "时长"} for pattern in slider_patterns
    )
    while time.monotonic() < deadline:
        slider = unique_slider(page, slider_patterns, required=False)
        if slider is not None:
            break
        if is_duration and custom_duration_slider_ready(page):
            if set_custom_duration_slider(page, value):
                return
        page.wait_for_timeout(100)
    if slider is None:
        if is_duration:
            if set_custom_duration_slider(page, value):
                return
        raise CliError("PAGE_DRIFT", "数字设置面板没有出现滑块。", EXIT_PAGE)
    set_slider_value(slider, value)


def current_settings(page: Any) -> dict[str, Any]:
    def button_text(label: str) -> str | None:
        locator = aria_button(page, label)
        matches = visible_items(locator)
        if len(matches) != 1:
            return None
        return " ".join(matches[0].inner_text().split())

    send = page.locator(SEND_SELECTOR)
    prompt = page.locator(PROMPT_SELECTOR)
    mute = page.get_by_role("switch", name="静音", exact=True)
    advanced = button_text("打开更多参数设置")
    duration_text = button_text("设置视频时长")
    count_text = button_text_any(page, VIDEO_COUNT_BUTTON_LABELS)
    duration_slider = unique_slider(page, ("视频时长", "时长"), required=False)
    count_slider = unique_slider(page, ("视频数量", "生成数量"), required=False)
    duration = slider_value(duration_slider) if duration_slider is not None else None
    count = slider_value(count_slider) if count_slider is not None else None
    if duration is None:
        duration = parse_numeric_text(duration_text, ("秒", "s"))
    if duration is None:
        duration = parse_numeric_text(duration_text)
    if count is None:
        count = parse_numeric_text(count_text, ("个", "条", "张"))
    if count is None:
        count = parse_numeric_text(count_text)
    if count is None:
        count = parse_numeric_text(advanced, ("个", "条", "张"))
    return {
        "model": button_text("模型选择"),
        "reference_mode": button_text("参考模式选择"),
        "duration_seconds": duration,
        "count": count,
        "ratio": choice_from_text(advanced, (DEFAULT_VIDEO_RATIO, "3:4", "1:1", "4:3", "16:9", "21:9")),
        "advanced": advanced,
        "resolution": choice_from_text(advanced, ("480p", "720p")),
        "prompt_editor_count": prompt.count(),
        "upload_input_count": page.locator('input[type="file"]').count(),
        "send_enabled": send.count() == 1 and send.is_enabled(),
        "muted": mute.get_attribute("aria-checked") == "true" if mute.count() else None,
    }


def command_doctor(args: argparse.Namespace) -> dict[str, Any]:
    with browser_session(Path(args.profile), headless=args.headless, timeout_ms=args.timeout_ms) as context:
        page = first_page(context)
        goto_video_page(page)
        settings = current_settings(page)
        if (
            settings["prompt_editor_count"] != 1
            or settings["upload_input_count"] < 1
            or page.locator(SEND_SELECTOR).count() != 1
            or not same_origin_path(page.url, VIDEO_URL)
        ):
            raise CliError("PAGE_DRIFT", "页面控件与当前 CLI 选择器不匹配。", EXIT_PAGE)
        return {"status": "ready", "url": page.url, "controls": settings}


def image_articles(page: Any) -> Any:
    return page.locator("article").filter(
        has=page.locator(IMAGE_RESULT_BUTTON_SELECTOR)
    )


def current_image_settings(page: Any) -> dict[str, Any]:
    def button_text(label: str) -> str | None:
        locator = page.get_by_role("button", name=label, exact=True)
        matches = visible_items(locator)
        if len(matches) != 1:
            return None
        return normalized_text(matches[0].inner_text())

    advanced = button_text("打开更多参数设置")
    count_text = button_text_any(page, IMAGE_COUNT_BUTTON_LABELS)
    count_slider = unique_slider(page, ("图片数量", "生成数量"), required=False)
    count = slider_value(count_slider) if count_slider is not None else None
    if count is None:
        count = parse_numeric_text(count_text, ("张", "个"))
    if count is None:
        count = parse_numeric_text(count_text)
    if count is None:
        count = parse_numeric_text(advanced, ("张", "个"))
    return {
        "model": button_text("模型选择"),
        "advanced": advanced,
        "ratio": choice_from_text(advanced, IMAGE_RATIOS),
        "resolution": choice_from_text(advanced, IMAGE_RESOLUTIONS),
        "count": count,
        "prompt_editor_count": page.locator(IMAGE_PROMPT_SELECTOR).count(),
        "upload_input_count": page.locator('input[type="file"]').count(),
        "send_button_count": page.locator(IMAGE_SEND_SELECTOR).count(),
        "send_enabled": page.locator(IMAGE_SEND_SELECTOR).count() == 1
        and page.locator(IMAGE_SEND_SELECTOR).is_enabled(),
        "result_count": image_articles(page).count(),
    }


def command_doctor_image(args: argparse.Namespace) -> dict[str, Any]:
    with browser_session(Path(args.profile), headless=args.headless, timeout_ms=args.timeout_ms) as context:
        page = first_page(context)
        goto_image_page(page)
        if not same_origin_path(page.url, IMAGE_URL):
            raise CliError("PAGE_DRIFT", "未进入图片生成页面。", EXIT_PAGE)
        settings = current_image_settings(page)
        if (
            settings["prompt_editor_count"] != 1
            or settings["upload_input_count"] < 1
            or settings["send_button_count"] != 1
        ):
            raise CliError("PAGE_DRIFT", "图片页面控件与当前 CLI 选择器不匹配。", EXIT_PAGE)
        return {"status": "ready", "url": page.url, "controls": settings}


def set_advanced_option(page: Any, option: str) -> None:
    menu = aria_button(page, "打开更多参数设置")
    menu_button = wait_for_unique_visible(
        page, menu, "找不到唯一的高级参数控件。"
    )
    if choice_from_text(menu_button.inner_text(), (option,)) == option:
        return
    menu_button.click()
    candidate = find_visible_option(page, option)
    if candidate is None:
        raise CliError("OPTION_UNAVAILABLE", f"高级参数不可用：{option}", EXIT_USAGE)
    candidate.click()
    wait_for_text(page, menu_button, option)


def set_menu_option(page: Any, menu_label: str, option: str) -> None:
    menu = aria_button(page, menu_label)
    menu_button = wait_for_unique_visible(
        page, menu, f"找不到唯一的{menu_label}控件。"
    )
    confirmation_text = model_display_name(option) if menu_label == "模型选择" else option
    if choice_from_text(menu_button.inner_text(), (confirmation_text,)) == confirmation_text:
        return
    menu_button.click()
    candidate = find_visible_option(page, option)
    if candidate is None:
        raise CliError("OPTION_UNAVAILABLE", f"{menu_label}不可用：{option}", EXIT_USAGE)
    candidate.click()
    wait_for_text(page, menu_button, confirmation_text)


def find_visible_option(page: Any, option: str) -> Any | None:
    """Find one exact visible option without clicking hidden duplicate menus."""
    candidates: list[Any] = []
    for role in ("option", "menuitem", "button"):
        try:
            locator = page.get_by_role(role, name=option, exact=True)
            candidates.extend(visible_items(locator))
        except Exception:
            continue
    if len(candidates) != 1:
        if len(candidates) == 0:
            return None
        raise CliError("PAGE_DRIFT", f"页面存在多个同名选项：{option}", EXIT_PAGE)
    return candidates[0]


def wait_for_text(page: Any, locator: Any, expected: str, timeout_seconds: int = 5) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            if choice_from_text(locator.inner_text(), (expected,)) == expected:
                return
        except Exception:
            pass
        page.wait_for_timeout(100)
    raise CliError("SETTINGS_MISMATCH", f"页面没有确认设置：{expected}", EXIT_PAGE)


def close_advanced_panel(page: Any) -> None:
    close = page.get_by_role("button", name="关闭", exact=True)
    matches = visible_items(close)
    if len(matches) > 1:
        raise CliError("PAGE_DRIFT", "页面存在多个高级参数关闭控件。", EXIT_PAGE)
    if matches:
        matches[0].click()


def clear_video_generation_draft(page: Any) -> None:
    clear = page.get_by_role(
        "button", name="一键清空视频生成内容", exact=True
    )
    matches = visible_items(clear)
    if len(matches) > 1:
        raise CliError("PAGE_DRIFT", "页面存在多个视频草稿清空控件。", EXIT_PAGE)
    if not matches or not matches[0].is_enabled():
        return
    matches[0].click()
    page.wait_for_timeout(250)


def prepare_generation(page: Any, args: argparse.Namespace) -> dict[str, Any]:
    started = time.perf_counter()
    phase_started = started
    goto_video_page(page)
    clear_video_generation_draft(page)
    timings_ms = {
        "page_ready": round((time.perf_counter() - phase_started) * 1000, 1)
    }
    ratio = getattr(args, "ratio", None) or DEFAULT_VIDEO_RATIO
    duration = getattr(args, "duration_seconds", None)
    if duration is None:
        duration = DEFAULT_VIDEO_DURATION
    count = getattr(args, "count", None)
    if count is None:
        count = DEFAULT_VIDEO_COUNT
    if duration not in video_durations_for_model(args.model):
        raise CliError(
            "OPTION_UNAVAILABLE",
            f"模型 {args.model} 不支持 {duration} 秒视频",
            EXIT_USAGE,
        )
    if count not in VIDEO_COUNTS:
        raise CliError("OPTION_UNAVAILABLE", f"视频数量不可用：{count}", EXIT_USAGE)

    phase_started = time.perf_counter()
    set_menu_option(page, "模型选择", args.model)
    set_menu_option(page, "参考模式选择", args.reference_mode)
    timings_ms["model_and_reference"] = round(
        (time.perf_counter() - phase_started) * 1000, 1
    )

    prompt = args.prompt
    assets = validated_assets(args)
    editor = page.locator(PROMPT_SELECTOR)
    if editor.count() != 1:
        raise CliError("PAGE_DRIFT", "找不到唯一的创意输入区。", EXIT_PAGE)
    editor.fill("")
    phase_started = time.perf_counter()
    if assets:
        accepted_asset_labels = upload_assets_concurrently(page, assets)
    else:
        accepted_asset_labels = []
    timings_ms["asset_upload_and_ready"] = round(
        (time.perf_counter() - phase_started) * 1000, 1
    )
    phase_started = time.perf_counter()
    bound_reference_labels = fill_prompt_with_bound_references(
        page, prompt, accepted_asset_labels
    )
    timings_ms["prompt_paste_and_bind"] = round(
        (time.perf_counter() - phase_started) * 1000, 1
    )

    phase_started = time.perf_counter()
    set_advanced_option(page, ratio)
    set_advanced_option(page, args.resolution)
    if current_settings(page).get("duration_seconds") != duration:
        set_numeric_slider(
            page,
            button_labels=("设置视频时长",),
            slider_patterns=("视频时长", "时长"),
            value=duration,
        )
    if current_settings(page).get("count") != count:
        set_numeric_slider(
            page,
            button_labels=VIDEO_COUNT_BUTTON_LABELS,
            slider_patterns=("视频数量", "生成数量"),
            value=count,
            open_advanced=True,
        )

    if args.mute is not None:
        mute = page.get_by_role("switch", name="静音", exact=True)
        if mute.count() != 1:
            raise CliError("PAGE_DRIFT", "找不到静音开关。", EXIT_PAGE)
        current = mute.get_attribute("aria-checked") == "true"
        if current != args.mute:
            mute.click()

    settings = current_settings(page)
    expected = {
        "model": model_display_name(args.model),
        "reference_mode": args.reference_mode,
        "ratio": ratio,
        "resolution": args.resolution,
        "duration_seconds": duration,
        "count": count,
    }
    mismatched = {
        key: {"expected": value, "actual": settings.get(key)}
        for key, value in expected.items()
        if settings.get(key) != value
    }
    if mismatched:
        raise CliError(
            "SETTINGS_MISMATCH",
            f"页面最终设置与请求不一致：{mismatched}",
            EXIT_PAGE,
        )
    close_advanced_panel(page)
    send = page.locator(SEND_SELECTOR)
    if send.count() != 1 or not any_visible(send) or not send.is_enabled():
        raise CliError("NOT_READY", "发送按钮未启用，请检查提示词和素材。", EXIT_USAGE)
    timings_ms["parameters_and_final_check"] = round(
        (time.perf_counter() - phase_started) * 1000, 1
    )
    timings_ms["prepare_total"] = round(
        (time.perf_counter() - started) * 1000, 1
    )
    return {
        "prompt_sha256_prefix": prompt_hash(prompt),
        "asset_count": len(assets),
        "asset_labels": accepted_asset_labels,
        "bound_reference_labels": bound_reference_labels,
        "settings": settings,
        "timings_ms": timings_ms,
        "submission_required": True,
    }


def prepare_following_video_generation(page: Any, args: argparse.Namespace) -> dict[str, Any]:
    """Prepare another item without clearing the references uploaded for item one."""
    duration = getattr(args, "duration_seconds", None)
    if duration is None:
        duration = DEFAULT_VIDEO_DURATION
    count = getattr(args, "count", None)
    if count is None:
        count = DEFAULT_VIDEO_COUNT
    if duration not in video_durations_for_model(args.model):
        raise CliError(
            "OPTION_UNAVAILABLE",
            f"模型 {args.model} 不支持 {duration} 秒视频",
            EXIT_USAGE,
        )
    if count not in VIDEO_COUNTS:
        raise CliError("OPTION_UNAVAILABLE", f"视频数量不可用：{count}", EXIT_USAGE)

    editor = page.locator(PROMPT_SELECTOR)
    if editor.count() != 1:
        raise CliError("PAGE_DRIFT", "找不到唯一的创意输入区。", EXIT_PAGE)
    available_labels = list(getattr(args, "reference_labels", []) or [])
    bound_reference_labels = fill_prompt_with_bound_references(
        page, args.prompt, available_labels
    )

    if current_settings(page).get("duration_seconds") != duration:
        set_numeric_slider(
            page,
            button_labels=("设置视频时长",),
            slider_patterns=("视频时长", "时长"),
            value=duration,
        )
    if current_settings(page).get("count") != count:
        set_numeric_slider(
            page,
            button_labels=VIDEO_COUNT_BUTTON_LABELS,
            slider_patterns=("视频数量", "生成数量"),
            value=count,
            open_advanced=True,
        )
    if args.mute is not None:
        mute = page.get_by_role("switch", name="静音", exact=True)
        if mute.count() != 1:
            raise CliError("PAGE_DRIFT", "找不到静音开关。", EXIT_PAGE)
        current = mute.get_attribute("aria-checked") == "true"
        if current != args.mute:
            mute.click()

    settings = current_settings(page)
    expected = {
        "model": model_display_name(args.model),
        "reference_mode": args.reference_mode,
        "ratio": args.ratio or DEFAULT_VIDEO_RATIO,
        "resolution": args.resolution,
        "duration_seconds": duration,
        "count": count,
    }
    mismatched = {
        key: {"expected": value, "actual": settings.get(key)}
        for key, value in expected.items()
        if settings.get(key) != value
    }
    if args.mute is not None and settings.get("muted") != args.mute:
        mismatched["muted"] = {"expected": args.mute, "actual": settings.get("muted")}
    if mismatched:
        raise CliError(
            "SETTINGS_MISMATCH",
            f"页面最终设置与请求不一致：{mismatched}",
            EXIT_PAGE,
        )
    close_advanced_panel(page)
    send = page.locator(SEND_SELECTOR)
    if send.count() != 1 or not any_visible(send) or not send.is_enabled():
        raise CliError("NOT_READY", "发送按钮未启用，请检查提示词和已保留的素材。", EXIT_USAGE)
    return {
        "prompt_sha256_prefix": prompt_hash(args.prompt),
        "asset_count": 0,
        "asset_labels": available_labels,
        "bound_reference_labels": bound_reference_labels,
        "settings": settings,
        "submission_required": True,
    }


def article_fingerprint(article: Any) -> str | None:
    if article.count() == 0:
        return None
    text = normalized_text(article.inner_text())
    return prompt_hash(text) if text else None


def normalize_task_id(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > 256:
        return None
    return value


def task_id_from_sources(sources: Any) -> str | None:
    if not isinstance(sources, list):
        return None
    direct_keys = {
        "data-task-id",
        "data-taskid",
        "data-job-id",
        "data-jobid",
        "data-request-id",
        "data-requestid",
    }
    for source in sources:
        if not isinstance(source, dict):
            continue
        key = str(source.get("key", "")).lower()
        value = normalize_task_id(source.get("value"))
        if not value:
            continue
        if key in direct_keys:
            return value
        if key == "href":
            parsed = urlsplit(value)
            query = parse_qs(parsed.query)
            for query_key in ("taskId", "task_id", "jobId", "job_id", "requestId", "request_id"):
                found = query.get(query_key)
                if found and normalize_task_id(found[0]):
                    return normalize_task_id(found[0])
            match = re.search(r"/(?:tasks?|jobs?)/([^/?#]+)", parsed.path, re.IGNORECASE)
            if match:
                return normalize_task_id(match.group(1))
        if key in {"id", "aria-label"} and re.search(
            r"(?:task|job|request|任务|作业)", value, re.IGNORECASE
        ):
            match = re.search(r"(?:task|job|request|任务|作业)[\s_-]*(?:id|编号)?\s*[:：#-]?\s*([A-Za-z0-9_-]{4,})", value, re.IGNORECASE)
            if match:
                return normalize_task_id(match.group(1))
    return None


def task_id_from_text(text: str | None) -> str | None:
    """Extract the stable remote id shown by MindSync cards/modals."""
    normalized = normalized_text(text)
    if not normalized:
        return None
    patterns = (
        r"(?:任务\s*ID|任务编号|task\s*id|job\s*id|request\s*id)\s*[#：:#-]?\s*([A-Za-z0-9_-]{3,})",
        r"(?:任务|作业)\s*[#：:#-]\s*([A-Za-z0-9_-]{3,})",
    )
    for pattern in patterns:
        match = re.search(pattern, normalized, flags=re.IGNORECASE)
        if match:
            return normalize_task_id(match.group(1).rstrip(".,;，。；"))
    return None


def article_task_id(article: Any) -> str | None:
    try:
        sources = article.evaluate(
            """element => {
                const attrs = [
                    'data-task-id', 'data-taskid', 'data-job-id', 'data-jobid',
                    'data-request-id', 'data-requestid', 'data-id', 'id'
                ];
                const nodes = [element, ...element.querySelectorAll('*')];
                const result = [];
                for (const node of nodes) {
                    for (const key of attrs) {
                        const value = node.getAttribute(key);
                        if (value) result.push({key, value});
                    }
                    if (node.tagName === 'A') {
                        const value = node.getAttribute('href');
                        if (value) result.push({key: 'href', value});
                    }
                    const label = node.getAttribute('aria-label');
                    if (label) result.push({key: 'aria-label', value: label});
                }
                return result;
            }"""
        )
    except Exception:
        sources = []
    task_id = task_id_from_sources(sources)
    if task_id:
        return task_id
    try:
        return task_id_from_text(article.inner_text())
    except Exception:
        return None


def article_is_skeleton(article: Any) -> bool:
    """Return True while MindSync is rendering a placeholder history card."""
    try:
        if article.locator(".animate-pulse").count() > 0:
            return True
        return not normalized_text(article.inner_text())
    except Exception:
        return True


def record_fingerprint(text: str | None) -> str | None:
    """Hash stable card content while ignoring status-only transitions."""
    if not text:
        return None
    transient = {
        "排队中",
        "提交中",
        "处理中",
        "生成中",
        "下载中",
        "已完成",
        "失败",
        "已取消",
        "取消",
        "再做一条",
        "◷",
    }
    status_line = re.compile(
        r"^(?:排队中|提交中|处理中|生成中|下载中|已完成|失败|已取消|取消)(?:\s+\d+/\d+)?$"
    )
    stable_lines = []
    for raw_line in text.splitlines():
        normalized = normalized_text(raw_line)
        if not normalized or normalized in transient or status_line.fullmatch(normalized):
            continue
        stable_lines.append(normalized)
    stable_text = "\n".join(stable_lines)
    return prompt_hash(stable_text) if stable_text else None


def article_records(page: Any, *, image: bool = False) -> list[dict[str, Any]]:
    articles = image_articles(page) if image else page.locator("article")
    records: list[dict[str, Any]] = []
    for index in range(articles.count()):
        article = articles.nth(index)
        if article_is_skeleton(article):
            continue
        raw_text = article.inner_text()
        text = normalized_text(raw_text)
        records.append(
            {
                "task_id": article_task_id(article),
                "fingerprint": record_fingerprint(raw_text),
                "text": text,
                "article": article,
                "index": index,
            }
        )
    return records


def _task_record_by_identity(
    page: Any,
    *,
    task_id: str | None = None,
    result_fingerprint: str | None = None,
) -> dict[str, Any] | None:
    records = article_records(page, image=False)
    if task_id:
        return next(
            (record for record in records if record.get("task_id") == task_id),
            None,
        )
    if result_fingerprint:
        matches = [
            record
            for record in records
            if record.get("fingerprint") == result_fingerprint
        ]
        return matches[0] if len(matches) == 1 else None
    return None


def _record_displays_title(record: dict[str, Any], title: str) -> bool:
    text = normalized_text(str(record.get("text") or ""))
    return text == title or text.startswith(f"{title} ")


def rename_video_task(
    page: Any,
    *,
    title: str,
    task_id: str | None = None,
    result_fingerprint: str | None = None,
) -> dict[str, Any]:
    """Rename one video task through MindSync's native overflow menu.

    A stable task ID is preferred.  The redesigned page may expose only the
    twice-observed unique card fingerprint; in that case the same live article
    locator is used to calculate the replacement fingerprint after renaming.
    The fallback deliberately requires at least three card controls before
    treating the rightmost control as the overflow button, avoiding an
    accidental click on a lone download button after a page redesign.
    """

    desired = normalized_text(title)
    if (
        not desired
        or len(desired) > 160
        or any(ord(character) < 32 for character in desired)
    ):
        raise CliError("INVALID_TASK_TITLE", "网页任务名称必须为 1–160 个可见字符。", EXIT_USAGE)
    if not task_id and not result_fingerprint:
        raise CliError(
            "STABLE_TASK_IDENTITY_REQUIRED",
            "网页任务重命名需要稳定任务 ID 或唯一结果指纹。",
            EXIT_PAGE,
        )
    record = _task_record_by_identity(
        page,
        task_id=task_id,
        result_fingerprint=result_fingerprint,
    )
    if record is None:
        raise CliError("TASK_NOT_FOUND", "无法找到需要重命名的网页任务。", EXIT_PAGE)
    if _record_displays_title(record, desired):
        return {
            "status": "already_named",
            "title": desired,
            "result_fingerprint": record.get("fingerprint"),
        }

    article = record["article"]
    explicit = []
    for name in ("更多操作", "更多", "操作", "菜单"):
        try:
            explicit.extend(
                visible_items(article.get_by_role("button", name=name, exact=True))
            )
        except (AttributeError, TypeError):
            continue
    if explicit:
        menu_button = explicit[-1]
    else:
        controls = visible_items(article.locator('button, [role="button"]'))
        labelled = []
        for control in controls:
            hint = normalized_text(
                " ".join(
                    str(control.get_attribute(attribute) or "")
                    for attribute in ("aria-label", "title", "data-testid")
                )
            )
            if re.search(r"更多|操作|菜单|more|overflow", hint, re.IGNORECASE):
                labelled.append(control)
        if labelled:
            menu_button = labelled[-1]
        elif len(controls) >= 3:
            menu_button = controls[-1]
        else:
            raise CliError("PAGE_DRIFT", "找不到任务卡片右侧的原生更多操作按钮。", EXIT_PAGE)
    menu_button.click()

    rename_items: list[Any] = []
    try:
        rename_items.extend(
            visible_items(page.get_by_role("menuitem", name="重命名", exact=True))
        )
    except (AttributeError, TypeError):
        pass
    if not rename_items:
        try:
            rename_items.extend(visible_items(page.get_by_text("重命名", exact=True)))
        except (AttributeError, TypeError):
            pass
    if len(rename_items) != 1:
        try:
            page.keyboard.press("Escape")
        except (AttributeError, TypeError):
            pass
        raise CliError("PAGE_DRIFT", "原生更多操作菜单中没有唯一的“重命名”。", EXIT_PAGE)
    rename_items[0].click()

    inputs = visible_items(article.locator("input"))
    if not inputs:
        for selector in (
            'input[placeholder*="任务"]',
            'input[placeholder*="名称"]',
        ):
            inputs = visible_items(page.locator(selector))
            if inputs:
                break
    if len(inputs) != 1:
        raise CliError("PAGE_DRIFT", "点击重命名后没有找到唯一的任务名称输入框。", EXIT_PAGE)
    task_input = inputs[0]
    task_input.fill(desired)

    confirmations: list[Any] = []
    for scope in (article, page):
        for label in ("确认重命名", "确认"):
            try:
                confirmations.extend(
                    visible_items(scope.get_by_role("button", name=label, exact=True))
                )
            except (AttributeError, TypeError):
                continue
        if confirmations:
            break
    if confirmations:
        confirmations[0].click()
    else:
        task_input.press("Enter")

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            raw_text = article.inner_text()
            live_record = {
                "text": normalized_text(raw_text),
                "fingerprint": record_fingerprint(raw_text),
            }
        except Exception:
            live_record = None
        if live_record is not None and _record_displays_title(live_record, desired):
            return {
                "status": "renamed",
                "title": desired,
                "result_fingerprint": live_record.get("fingerprint"),
            }
        if task_id:
            latest = _task_record_by_identity(page, task_id=task_id)
            if latest is not None and _record_displays_title(latest, desired):
                return {
                    "status": "renamed",
                    "title": desired,
                    "result_fingerprint": latest.get("fingerprint"),
                }
        page.wait_for_timeout(200)
    raise CliError("TASK_RENAME_UNVERIFIED", "已执行网页重命名，但页面未显示新名称。", EXIT_PAGE)


def try_rename_video_task(
    page: Any,
    *,
    task_id: str | None,
    result_fingerprint: str | None,
    title: str | None,
) -> dict[str, Any] | None:
    """Best-effort post-submit rename that never obscures a paid submission."""

    if not title:
        return None
    if not task_id and not result_fingerprint:
        return {
            "status": "skipped",
            "title": normalized_text(title),
            "code": "STABLE_TASK_IDENTITY_REQUIRED",
        }
    try:
        return rename_video_task(
            page,
            task_id=task_id,
            result_fingerprint=result_fingerprint,
            title=title,
        )
    except CliError as exc:
        log(f"网页任务重命名失败（任务仍已提交）：{exc.code} {exc}")
        return {
            "status": "failed",
            "title": normalized_text(title),
            "code": exc.code,
            "message": str(exc),
        }


def snapshot_records(page: Any, *, image: bool = False) -> dict[str, Any]:
    records = article_records(page, image=image)
    return {
        "records": records,
        "task_ids": {item["task_id"] for item in records if item["task_id"]},
        "fingerprints": {
            item["fingerprint"] for item in records if item["fingerprint"]
        },
        "count": len(records),
    }


def history_is_loading(page: Any, *, image: bool = False) -> bool:
    try:
        articles = image_articles(page) if image else page.locator("article")
        return any(
            article_is_skeleton(articles.nth(index))
            for index in range(articles.count())
        )
    except (AttributeError, TypeError):
        return False


def wait_for_history_hydration(
    page: Any,
    *,
    image: bool = False,
    timeout_seconds: int = HISTORY_READY_TIMEOUT_SECONDS,
) -> bool:
    """Wait for skeleton cards without blocking accounts that have no history."""
    deadline = time.monotonic() + max(0, timeout_seconds)
    while history_is_loading(page, image=image) and time.monotonic() < deadline:
        page.wait_for_timeout(250)
    return not history_is_loading(page, image=image)


def record_status(record: dict[str, Any], *, image: bool) -> str:
    text = record["text"]
    article = record["article"]
    if "失败" in text or "取消" in text:
        return "failed"
    if "已完成" in text:
        if not image or article.locator("img").count() > 0 or article.locator("video").count() > 0:
            return "completed"
    return "processing"


def _status_for_page(
    page: Any,
    *,
    image: bool,
    task_id: str | None,
    result_fingerprint: str | None = None,
) -> dict[str, Any]:
    records = article_records(page, image=image)
    if not records:
        raise CliError("NO_RESULT", "没有找到历史任务。", EXIT_DOWNLOAD)
    selected: dict[str, Any] | None = None
    if task_id:
        selected = next((item for item in records if item["task_id"] == task_id), None)
        if selected is None:
            raise CliError("TASK_NOT_FOUND", "页面中没有找到指定任务。", EXIT_DOWNLOAD)
    elif result_fingerprint:
        matches = [
            item for item in records if item["fingerprint"] == result_fingerprint
        ]
        if len(matches) != 1:
            raise CliError(
                "TASK_NOT_FOUND" if not matches else "PAGE_DRIFT",
                "页面中没有找到唯一的指定结果指纹。",
                EXIT_DOWNLOAD if not matches else EXIT_PAGE,
            )
        selected = matches[0]
    else:
        selected = records[0]
    observed_id = selected.get("task_id")
    return {
        "status": record_status(selected, image=image),
        "task_id": observed_id,
        "result_fingerprint": selected.get("fingerprint"),
        "identity_verified": bool(observed_id or result_fingerprint),
        "observed_count": len(records),
    }


def _history_snapshot_for_page(page: Any, *, limit: int) -> dict[str, Any]:
    records = article_records(page, image=False)[:limit]
    return {
        "status": "ready",
        "observed_at": time.time(),
        "observed_count": len(records),
        "records": [
            {
                "task_id": record.get("task_id"),
                "result_fingerprint": record.get("fingerprint"),
                "status": record_status(record, image=False),
                "text": str(record.get("text") or "")[:2_000],
            }
            for record in records
        ],
    }


def command_history_snapshot(args: argparse.Namespace) -> dict[str, Any]:
    """Read recent video task states without creating, downloading, or retrying work."""
    with browser_session(
        resolve_profile_path(args.profile),
        headless=args.headless,
        timeout_ms=args.timeout_ms,
    ) as context:
        page = first_page(context)
        goto_video_page(page)
        wait_for_history_hydration(page)
        return _history_snapshot_for_page(page, limit=args.limit)


def command_status_latest(args: argparse.Namespace) -> dict[str, Any]:
    with browser_session(resolve_profile_path(args.profile), headless=args.headless, timeout_ms=args.timeout_ms) as context:
        page = first_page(context)
        goto_video_page(page)
        wait_for_history_hydration(page)
        return _status_for_page(
            page,
            image=False,
            task_id=getattr(args, "task_id", None),
            result_fingerprint=getattr(args, "result_fingerprint", None),
        )


def command_status_latest_image(args: argparse.Namespace) -> dict[str, Any]:
    with browser_session(resolve_profile_path(args.profile), headless=args.headless, timeout_ms=args.timeout_ms) as context:
        page = first_page(context)
        goto_image_page(page)
        wait_for_history_hydration(page, image=True)
        return _status_for_page(page, image=True, task_id=getattr(args, "task_id", None))


def subtitle_record_fingerprint(text: str | None) -> str | None:
    if not text:
        return None
    transient = {
        "上传中",
        "排队中",
        "处理中",
        "处理失败",
        "失败",
        "已完成",
        "下载视频",
    }
    stable_lines = [
        normalized
        for raw_line in text.splitlines()
        if (normalized := normalized_text(raw_line)) and normalized not in transient
    ]
    stable = "\n".join(stable_lines)
    return prompt_hash(stable) if stable else None


def subtitle_article_records(page: Any) -> list[dict[str, Any]]:
    articles = page.locator("article")
    records: list[dict[str, Any]] = []
    for index in range(articles.count()):
        article = articles.nth(index)
        if article_is_skeleton(article):
            continue
        raw_text = article.inner_text()
        records.append(
            {
                "task_id": article_task_id(article),
                "fingerprint": subtitle_record_fingerprint(raw_text),
                "text": normalized_text(raw_text),
                "article": article,
                "index": index,
            }
        )
    return records


def subtitle_record_status(record: dict[str, Any]) -> str:
    text = record["text"]
    article = record["article"]
    if "失败" in text or "取消" in text:
        return "failed"
    if (
        article.locator("video").count() > 0
        and len(visible_items(article.get_by_role("button", name="下载视频", exact=True))) == 1
    ):
        return "completed"
    return "processing"


def snapshot_subtitle_records(page: Any) -> dict[str, Any]:
    records = subtitle_article_records(page)
    return {
        "records": records,
        "task_ids": {item["task_id"] for item in records if item["task_id"]},
        "fingerprints": {item["fingerprint"] for item in records if item["fingerprint"]},
        "count": len(records),
    }


def select_subtitle_record(
    page: Any,
    *,
    task_id: str | None,
    result_fingerprint: str | None,
) -> dict[str, Any]:
    records = subtitle_article_records(page)
    if not records:
        raise CliError("NO_RESULT", "没有找到去字幕历史任务。", EXIT_DOWNLOAD)
    if task_id:
        matches = [item for item in records if item["task_id"] == task_id]
    elif result_fingerprint:
        matches = [item for item in records if item["fingerprint"] == result_fingerprint]
    else:
        matches = [records[0]]
    if not matches:
        raise CliError("TASK_NOT_FOUND", "页面中没有找到指定去字幕任务。", EXIT_DOWNLOAD)
    if len(matches) != 1:
        raise CliError("PAGE_DRIFT", "去字幕任务身份不唯一。", EXIT_PAGE)
    return matches[0]


def subtitle_status_for_page(
    page: Any,
    *,
    task_id: str | None,
    result_fingerprint: str | None,
) -> dict[str, Any]:
    selected = select_subtitle_record(
        page,
        task_id=task_id,
        result_fingerprint=result_fingerprint,
    )
    observed_id = selected.get("task_id")
    return {
        "status": subtitle_record_status(selected),
        "task_id": observed_id,
        "result_fingerprint": selected.get("fingerprint"),
        "identity_verified": bool(observed_id or result_fingerprint),
        "observed_count": len(subtitle_article_records(page)),
    }


def wait_for_new_subtitle_result(
    page: Any,
    timeout_seconds: int,
    baseline: dict[str, Any],
) -> dict[str, Any]:
    deadline = time.monotonic() + max(1, timeout_seconds)
    target_id: str | None = None
    target_fingerprint: str | None = None
    while time.monotonic() < deadline:
        if has_login_surface(page) or not is_authenticated(page):
            raise CliError("AUTH_REQUIRED", "等待去字幕结果时登录状态已失效。", EXIT_AUTH)
        if not same_origin_path(page.url, REMOVE_SUBTITLES_URL):
            raise CliError("PAGE_DRIFT", "等待去字幕结果时离开了预期页面。", EXIT_PAGE)
        records = subtitle_article_records(page)
        if target_id is None and target_fingerprint is None:
            new_records = [
                item
                for item in records
                if (
                    item["task_id"]
                    and item["task_id"] not in baseline.get("task_ids", set())
                )
                or (
                    not item["task_id"]
                    and item["fingerprint"]
                    and item["fingerprint"] not in baseline.get("fingerprints", set())
                )
            ]
            if len(new_records) > 1:
                raise CliError("PAGE_DRIFT", "提交后同时出现多个去字幕任务，无法安全绑定。", EXIT_PAGE)
            if new_records:
                target_id = new_records[0]["task_id"]
                target_fingerprint = new_records[0]["fingerprint"]
        if target_id is not None:
            matching = [item for item in records if item["task_id"] == target_id]
        elif target_fingerprint is not None:
            matching = [item for item in records if item["fingerprint"] == target_fingerprint]
        else:
            matching = []
        if len(matching) == 1:
            record = matching[0]
            target_fingerprint = record["fingerprint"]
            status = subtitle_record_status(record)
            if status in {"completed", "failed"}:
                return {
                    "status": status,
                    "task_id": target_id,
                    "result_fingerprint": target_fingerprint,
                }
        elif len(matching) > 1:
            raise CliError("PAGE_DRIFT", "去字幕任务身份不唯一。", EXIT_PAGE)
        page.wait_for_timeout(1000)
    return {
        "status": "processing",
        "task_id": target_id,
        "result_fingerprint": target_fingerprint,
    }


def command_doctor_remove_subtitles(args: argparse.Namespace) -> dict[str, Any]:
    with browser_session(
        resolve_profile_path(args.profile),
        headless=args.headless,
        timeout_ms=args.timeout_ms,
    ) as context:
        page = first_page(context)
        goto_remove_subtitles_page(page)
        records = subtitle_article_records(page)
        return {
            "status": "ready",
            "url": page.url,
            "controls": {
                "upload_input_count": page.locator(SUBTITLE_UPLOAD_SELECTOR).count(),
                "accepted_formats": [".mp4", ".mov"],
                "max_bytes": MAX_SUBTITLE_VIDEO_BYTES,
                "max_duration_seconds": MAX_SUBTITLE_VIDEO_SECONDS,
                "history_count": len(records),
                "completed_count": sum(
                    1 for record in records if subtitle_record_status(record) == "completed"
                ),
            },
        }


def command_prepare_remove_subtitles(args: argparse.Namespace) -> dict[str, Any]:
    video = validate_subtitle_video(args.video)
    return {
        "status": "prepared",
        "submitted": False,
        "video": {**video, "path": str(video["path"])},
        "upload_required": True,
        "submission_required": True,
    }


def command_remove_subtitles(args: argparse.Namespace) -> dict[str, Any]:
    if args.allow_upload is not True:
        raise CliError(
            "UPLOAD_CONFIRMATION_REQUIRED",
            "去字幕会上传本地视频；请显式追加 --allow-upload。",
            EXIT_USAGE,
        )
    if args.confirm is not True:
        raise CliError(
            "CONFIRMATION_REQUIRED",
            "去字幕会创建远端处理任务；请显式追加 --confirm。",
            EXIT_USAGE,
        )
    video = validate_subtitle_video(args.video)
    run_id = f"msync-subtitle-{uuid4().hex}"
    with browser_session(
        resolve_profile_path(args.profile),
        headless=args.headless,
        timeout_ms=args.timeout_ms,
    ) as context:
        page = first_page(context)
        goto_remove_subtitles_page(page)
        wait_for_history_hydration(page)
        baseline = snapshot_subtitle_records(page)
        upload = page.locator(SUBTITLE_UPLOAD_SELECTOR)
        if upload.count() != 1:
            raise CliError("PAGE_DRIFT", "找不到唯一的去字幕视频上传控件。", EXIT_PAGE)
        try:
            upload.set_input_files(str(video["path"]))
        except Exception as exc:
            raise CliError(
                "SUBMISSION_UNKNOWN",
                "设置去字幕视频时发生异常，无法判断任务是否已提交；不会自动重试。",
                EXIT_SUBMIT_UNKNOWN,
                details={"submitted": "unknown", "run_id": run_id, "retry_safe": False},
            ) from exc
        try:
            result = wait_for_new_subtitle_result(page, args.wait_seconds, baseline)
        except Exception as exc:
            raise CliError(
                "SUBMITTED_STATUS_UNKNOWN",
                "去字幕视频已经交给网页，但无法确认远端状态；不要自动重试。",
                EXIT_SUBMIT_UNKNOWN,
                details={"submitted": True, "run_id": run_id, "retry_safe": False},
            ) from exc
        if not result.get("task_id") and not result.get("result_fingerprint"):
            raise CliError(
                "SUBMITTED_STATUS_UNKNOWN",
                "去字幕任务已提交，但页面没有提供可安全跟踪的任务身份；不要自动重试。",
                EXIT_SUBMIT_UNKNOWN,
                details={"submitted": True, "run_id": run_id, "retry_safe": False},
            )
        if result["status"] == "failed":
            raise CliError(
                "PROCESSING_FAILED",
                "MindSync 显示去字幕处理失败。",
                EXIT_GENERATION,
                details={"submitted": True, "run_id": run_id, "retry_safe": False},
            )
        return {
            "status": result["status"],
            "run_id": run_id,
            "submitted": True,
            "task_id": result.get("task_id"),
            "result_fingerprint": result.get("result_fingerprint"),
            "video": {**video, "path": str(video["path"])},
        }


def command_status_latest_remove_subtitles(args: argparse.Namespace) -> dict[str, Any]:
    with browser_session(
        resolve_profile_path(args.profile),
        headless=args.headless,
        timeout_ms=args.timeout_ms,
    ) as context:
        page = first_page(context)
        goto_remove_subtitles_page(page)
        wait_for_history_hydration(page)
        return subtitle_status_for_page(
            page,
            task_id=getattr(args, "task_id", None),
            result_fingerprint=getattr(args, "result_fingerprint", None),
        )


def command_download_latest_remove_subtitles(args: argparse.Namespace) -> dict[str, Any]:
    output = safe_output_path(Path(args.out), args.force)
    temporary = output.with_suffix(output.suffix + ".part")
    try:
        temporary.unlink(missing_ok=True)
        with browser_session(
            resolve_profile_path(args.profile),
            headless=args.headless,
            timeout_ms=args.timeout_ms,
        ) as context:
            page = first_page(context)
            goto_remove_subtitles_page(page)
            wait_for_history_hydration(page)
            record = select_subtitle_record(
                page,
                task_id=getattr(args, "task_id", None),
                result_fingerprint=getattr(args, "result_fingerprint", None),
            )
            if subtitle_record_status(record) != "completed":
                raise CliError("NO_COMPLETED_RESULT", "指定去字幕任务尚未完成。", EXIT_DOWNLOAD)
            article = record["article"]
            download_button = article.get_by_role("button", name="下载视频", exact=True)
            if len(visible_items(download_button)) != 1:
                raise CliError("PAGE_DRIFT", "找不到唯一的去字幕结果下载按钮。", EXIT_PAGE)
            media_type: str | None = None
            download_event_received = False
            try:
                try:
                    with page.expect_download(timeout=args.timeout_ms) as download_info:
                        unique_visible(download_button, "找不到唯一的去字幕下载按钮。").click()
                    download_event_received = True
                    download_info.value.save_as(str(temporary))
                except Exception:
                    if download_event_received:
                        raise
                    temporary.unlink(missing_ok=True)
                    media_type = download_video_source(page, article, temporary)
            except CliError:
                raise
            except Exception as exc:
                raise CliError("DOWNLOAD_FAILED", "未能下载去字幕结果。", EXIT_DOWNLOAD) from exc
            if not temporary.is_file() or temporary.stat().st_size == 0:
                raise CliError("DOWNLOAD_EMPTY", "去字幕结果文件为空。", EXIT_DOWNLOAD)
            if media_type is None:
                media_type = detect_video_media_type(temporary)
            if media_type not in {"video/mp4", "video/webm", "video/ogg"}:
                raise CliError("DOWNLOAD_NOT_VIDEO", "去字幕结果不是受支持的视频格式。", EXIT_DOWNLOAD)
            temporary.replace(output)
            return {
                "status": "downloaded",
                "path": str(output),
                "bytes": output.stat().st_size,
                "media_type": media_type,
                "task_id": record.get("task_id"),
                "result_fingerprint": record.get("fingerprint"),
            }
    finally:
        temporary.unlink(missing_ok=True)


def wait_for_new_result(
    page: Any,
    timeout_seconds: int,
    baseline: dict[str, Any],
    *,
    image: bool = False,
    return_on_identity: bool = False,
) -> dict[str, Any]:
    """Wait for a submitted task identity, or for its terminal result."""
    deadline = time.monotonic() + max(1, timeout_seconds)
    target_id: str | None = None
    target_fingerprint: str | None = None
    fingerprint_observations = 0
    baseline_fingerprints = baseline.get("fingerprints", set())
    expected_url = IMAGE_URL if image else VIDEO_URL
    while time.monotonic() < deadline:
        if has_login_surface(page) or not is_authenticated(page):
            raise CliError("AUTH_REQUIRED", "等待结果时登录状态已失效。", EXIT_AUTH)
        if not same_origin_path(page.url, expected_url):
            raise CliError("PAGE_DRIFT", "等待结果时离开了预期创作页面。", EXIT_PAGE)
        records = article_records(page, image=image)
        if target_id is None and target_fingerprint is None:
            new_records = [
                item for item in records
                if (
                    item["task_id"]
                    and item["task_id"] not in baseline["task_ids"]
                )
                or (
                    not item["task_id"]
                    and item["fingerprint"]
                    and item["fingerprint"] not in baseline_fingerprints
                )
            ]
            if new_records:
                target_id = new_records[0]["task_id"]
                target_fingerprint = new_records[0]["fingerprint"]
        matching = []
        if target_id is not None:
            matching = [item for item in records if item["task_id"] == target_id]
        elif target_fingerprint is not None:
            matching = [
                item for item in records
                if item["fingerprint"] == target_fingerprint
            ]
        if matching:
            record = matching[0]
            target_fingerprint = record["fingerprint"]
            status = record_status(record, image=image)
            if status in {"completed", "failed"}:
                return {
                    "status": status,
                    "task_id": target_id,
                    "result_fingerprint": target_fingerprint,
                }
            if return_on_identity and target_id:
                return {
                    "status": "processing",
                    "task_id": target_id,
                    "result_fingerprint": target_fingerprint,
                }
            if return_on_identity and target_fingerprint:
                fingerprint_observations += 1
                if fingerprint_observations >= 2:
                    return {
                        "status": "processing",
                        "task_id": None,
                        "result_fingerprint": target_fingerprint,
                    }
        page.wait_for_timeout(RESULT_POLL_INTERVAL_MS)
    return {
        "status": "processing",
        "task_id": target_id,
        "result_fingerprint": target_fingerprint,
    }


def wait_for_latest_result(
    page: Any,
    timeout_seconds: int,
    baseline: dict[str, Any],
    *,
    return_on_identity: bool = False,
) -> dict[str, Any]:
    return wait_for_new_result(
        page,
        timeout_seconds,
        baseline,
        image=False,
        return_on_identity=return_on_identity,
    )


def wait_for_latest_image_result(
    page: Any, timeout_seconds: int, baseline: dict[str, Any]
) -> dict[str, Any]:
    return wait_for_new_result(page, timeout_seconds, baseline, image=True)


def command_prepare(args: argparse.Namespace) -> dict[str, Any]:
    command_started = time.perf_counter()
    validated_assets(args)
    with browser_session(Path(args.profile), headless=args.headless, timeout_ms=args.timeout_ms) as context:
        page = first_page(context)
        prepared = prepare_generation(page, args)
        prepared_at = time.perf_counter()
        preview_path = None
        screenshot_ms = 0.0
        if getattr(args, "preview_out", None):
            preview = Path(args.preview_out).expanduser().resolve()
            if preview.suffix.lower() != ".png":
                raise CliError(
                    "INVALID_PREVIEW_PATH",
                    "审核截图必须使用 .png 扩展名。",
                    EXIT_USAGE,
                )
            preview.parent.mkdir(parents=True, exist_ok=True)
            screenshot_started = time.perf_counter()
            capture_generation_panel(page, preview)
            screenshot_ms = round(
                (time.perf_counter() - screenshot_started) * 1000, 1
            )
            preview_path = str(preview)
        timings_ms = dict(prepared.get("timings_ms") or {})
        timings_ms.update(
            {
                "browser_launch_and_prepare": round(
                    (prepared_at - command_started) * 1000, 1
                ),
                "screenshot": screenshot_ms,
                "command_total": round(
                    (time.perf_counter() - command_started) * 1000, 1
                ),
            }
        )
        return {
            "status": "prepared",
            "submitted": False,
            "preview_path": preview_path,
            **prepared,
            "timings_ms": timings_ms,
        }


def command_generate(args: argparse.Namespace) -> dict[str, Any]:
    if args.confirm is not True:
        raise CliError(
            "CONFIRMATION_REQUIRED",
            "生成任务可能消耗额度；预览通过后请追加 --confirm 才会点击发送。",
            EXIT_USAGE,
        )
    validated_assets(args)
    run_id = f"msync-{uuid4().hex}"
    with browser_session(Path(args.profile), headless=args.headless, timeout_ms=args.timeout_ms) as context:
        page = first_page(context)
        prepared = prepare_generation(page, args)
        verified_prompt_text(page, args.prompt)
        log(f"提交任务 {run_id}：{prepared['settings']}")
        wait_for_history_hydration(page)
        baseline = snapshot_records(page, image=False)
        try:
            page.locator(SEND_SELECTOR).click()
        except Exception as exc:
            raise CliError(
                "SUBMISSION_UNKNOWN",
                "点击发送时发生异常，无法判断任务是否已提交；不会自动重试。",
                EXIT_SUBMIT_UNKNOWN,
                details={"submitted": "unknown", "run_id": run_id, "retry_safe": False},
            ) from exc
        try:
            result = wait_for_latest_result(
                page,
                args.wait_seconds,
                baseline,
                return_on_identity=getattr(args, "return_on_identity", False),
            )
        except Exception as exc:
            raise CliError(
                "SUBMITTED_STATUS_UNKNOWN",
                "视频任务已经点击提交，但无法确认远端状态；不要自动重试。",
                EXIT_SUBMIT_UNKNOWN,
                details={"submitted": True, "run_id": run_id, "retry_safe": False},
            ) from exc
        if result["status"] == "failed":
            raise CliError(
                "GENERATION_FAILED",
                "远程任务显示生成失败。",
                EXIT_GENERATION,
                details={"submitted": True, "run_id": run_id, "retry_safe": False},
            )
        task_rename = try_rename_video_task(
            page,
            task_id=result.get("task_id"),
            result_fingerprint=result.get("result_fingerprint"),
            title=getattr(args, "task_title", None),
        )
        if task_rename and task_rename.get("result_fingerprint"):
            result["result_fingerprint"] = task_rename["result_fingerprint"]
        return {
            "status": result["status"],
            "run_id": run_id,
            "submitted": True,
            "task_id": result.get("task_id"),
            "result_fingerprint": result["result_fingerprint"],
            "settings": prepared["settings"],
            "task_rename": task_rename,
        }


def _batch_item_args(args: argparse.Namespace, item: dict[str, Any], *, upload: bool) -> argparse.Namespace:
    return argparse.Namespace(
        profile=args.profile,
        headless=args.headless,
        timeout_ms=args.timeout_ms,
        prompt=item["prompt"],
        asset=list(getattr(args, "asset", [])) if upload else [],
        allow_upload=upload,
        reference_labels=expected_asset_labels(
            [Path(value).expanduser() for value in getattr(args, "asset", [])]
        ),
        ratio=args.ratio,
        model=args.model,
        reference_mode=args.reference_mode,
        resolution=args.resolution,
        duration_seconds=item["duration_seconds"],
        count=item.get("count", args.count),
        mute=args.mute,
    )


def _submit_prepared_video(page: Any, *, item: dict[str, Any], settings: dict[str, Any], wait_seconds: int) -> dict[str, Any]:
    run_id = f"msync-batch-{uuid4().hex}"
    verified_prompt_text(page, item["prompt"])
    wait_for_history_hydration(page)
    baseline = snapshot_records(page, image=False)
    try:
        page.locator(SEND_SELECTOR).click()
    except Exception as exc:
        raise CliError(
            "SUBMISSION_UNKNOWN",
            f"批量第 {item['index'] + 1} 条点击发送时发生异常；无法判断是否已提交，后续条目不会发送。",
            EXIT_SUBMIT_UNKNOWN,
            details={"submitted": "unknown", "run_id": run_id, "item_index": item["index"], "retry_safe": False},
        ) from exc
    try:
        identity_started = time.monotonic()
        result = wait_for_latest_result(
            page,
            wait_seconds,
            baseline,
            return_on_identity=True,
        )
        identity_wait_ms = round((time.monotonic() - identity_started) * 1000)
    except Exception as exc:
        raise CliError(
            "SUBMITTED_STATUS_UNKNOWN",
            f"批量第 {item['index'] + 1} 条已经点击发送，但无法确认远端状态；后续条目不会发送。",
            EXIT_SUBMIT_UNKNOWN,
            details={"submitted": True, "run_id": run_id, "item_index": item["index"], "retry_safe": False},
        ) from exc
    task_id = result.get("task_id")
    fingerprint = result.get("result_fingerprint")
    if not task_id and not fingerprint:
        raise CliError(
            "SUBMITTED_STATUS_UNKNOWN",
            f"批量第 {item['index'] + 1} 条已经点击发送，但页面没有提供可安全跟踪的任务身份；后续条目不会发送。",
            EXIT_SUBMIT_UNKNOWN,
            details={"submitted": True, "run_id": run_id, "item_index": item["index"], "retry_safe": False},
        )
    if result["status"] == "failed":
        raise CliError(
            "GENERATION_FAILED",
            f"批量第 {item['index'] + 1} 条远程任务显示失败；后续条目不会发送。",
            EXIT_GENERATION,
            details={"submitted": True, "run_id": run_id, "item_index": item["index"], "retry_safe": False},
        )
    task_rename = try_rename_video_task(
        page,
        task_id=task_id,
        result_fingerprint=fingerprint,
        title=item.get("task_title"),
    )
    if task_rename and task_rename.get("result_fingerprint"):
        fingerprint = task_rename["result_fingerprint"]
    return {
        "index": item["index"],
        "name": item.get("name", ""),
        "status": result["status"],
        "submitted": True,
        "run_id": run_id,
        "task_id": task_id,
        "result_fingerprint": fingerprint,
        "identity_wait_ms": identity_wait_ms,
        "settings": settings,
        "task_rename": task_rename,
    }


def capture_generation_panel(page: Any, preview: Path) -> None:
    """Capture only the active generation card instead of the full history page."""
    editor = page.locator(PROMPT_SELECTOR)
    send = page.locator(SEND_SELECTOR)
    if editor.count() != 1 or send.count() != 1:
        raise CliError(
            "PAGE_DRIFT",
            "无法定位唯一的生成面板用于审核截图。",
            EXIT_PAGE,
        )
    editor_box = editor.bounding_box()
    send_box = send.bounding_box()
    if not editor_box or not send_box:
        raise CliError(
            "PREVIEW_CAPTURE_FAILED",
            "生成面板不可见，无法保存审核截图。",
            EXIT_PAGE,
        )
    # MindSync collapses uploaded references into an overlapping stack. Hover
    # the website's explicit expansion target before every review capture, then
    # prove each blue prompt reference has a visible titled card.
    expected_cards = list(dict.fromkeys(bound_prompt_reference_labels(editor)))
    reference_boxes: list[dict[str, float]] = []
    if expected_cards:
        stacks = visible_items(page.locator('[aria-label="展开已上传内容"]'))
        if len(stacks) != 1:
            raise CliError(
                "PREVIEW_CAPTURE_FAILED",
                "截图前找不到唯一的参考素材展开区域。",
                EXIT_PAGE,
            )
        try:
            stacks[0].hover(force=True)
            page.wait_for_timeout(600)
            editor_box = editor.bounding_box() or editor_box
            send_box = send.bounding_box() or send_box
            collapsed = visible_items(page.locator('[aria-label="收起"]'))
            if len(collapsed) != 1:
                raise CliError(
                    "PREVIEW_CAPTURE_FAILED",
                    "截图前参考素材区域没有进入展开状态。",
                    EXIT_PAGE,
                )
            visible_asset_cards = visible_items(
                page.locator('[title$="，可拖拽排序"]')
            )
            cards_by_label: dict[str, list[Any]] = {}
            for card in visible_asset_cards:
                title = str(card.get_attribute("title") or "")
                label = title.removesuffix("，可拖拽排序")
                cards_by_label.setdefault(label, []).append(card)
            missing_cards: list[str] = []
            card_counts: dict[str, int] = {}
            for label in expected_cards:
                cards = cards_by_label.get(label, [])
                card_counts[label] = len(cards)
                if not cards:
                    missing_cards.append(label)
                    continue
                for card in cards:
                    box = card.bounding_box()
                    if box:
                        reference_boxes.append(box)
            if missing_cards:
                raise CliError(
                    "PREVIEW_CAPTURE_FAILED",
                    "截图前参考素材未全部展开："
                    + "、".join(missing_cards)
                    + f"（可见卡片数：{card_counts}）",
                    EXIT_PAGE,
                )
            ordered_boxes = sorted(reference_boxes, key=lambda box: box["x"])
            if len(ordered_boxes) > 1 and any(
                current["x"]
                < previous["x"] + min(previous["width"], current["width"]) * 0.55
                for previous, current in zip(ordered_boxes, ordered_boxes[1:])
            ):
                raise CliError(
                    "PREVIEW_CAPTURE_FAILED",
                    "截图前参考素材卡片仍然互相遮挡。",
                    EXIT_PAGE,
                )
        except CliError:
            raise
        except Exception as exc:
            raise CliError(
                "PREVIEW_CAPTURE_FAILED",
                "无法在截图前展开参考素材列表。",
                EXIT_PAGE,
            ) from exc
    padding = 24
    # The uploaded reference cards sit roughly one column to the left of the
    # editor.  Keep that whole review column in frame, not only the blue @
    # tokens inside the prompt.
    reference_column_padding = 120
    left = max(
        0.0,
        min(
            editor_box["x"],
            send_box["x"],
            *(box["x"] for box in reference_boxes),
        )
        - reference_column_padding,
    )
    top_padding = 56 if reference_boxes else padding
    top = max(
        0.0,
        min(
            editor_box["y"],
            send_box["y"],
            *(box["y"] for box in reference_boxes),
        )
        - top_padding,
    )
    right = max(
        editor_box["x"] + editor_box["width"],
        send_box["x"] + send_box["width"],
        *(box["x"] + box["width"] for box in reference_boxes),
    ) + padding
    bottom = max(
        editor_box["y"] + editor_box["height"],
        send_box["y"] + send_box["height"],
        *(box["y"] + box["height"] for box in reference_boxes),
    ) + padding
    viewport = page.viewport_size or {}
    if viewport.get("width"):
        right = min(right, float(viewport["width"]))
    if viewport.get("height"):
        bottom = min(bottom, float(viewport["height"]))
    clip = {
        "x": left,
        "y": top,
        "width": max(1.0, right - left),
        "height": max(1.0, bottom - top),
    }
    # Playwright's high-level screenshot waits for page-wide cosmetic
    # transitions even though this validated panel is already stable.  The
    # Chromium DevTools capture is immediate and uses the same explicit clip.
    session = page.context.new_cdp_session(page)
    try:
        result = session.send(
            "Page.captureScreenshot",
            {
                "format": "png",
                "fromSurface": True,
                "captureBeyondViewport": False,
                # Two physical pixels per CSS pixel keeps thumbnails, file
                # badges and prompt text readable in the approval view.
                "clip": {**clip, "scale": 2},
            },
        )
        preview.write_bytes(base64.b64decode(result["data"], validate=True))
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise CliError(
            "PREVIEW_CAPTURE_FAILED",
            "生成面板审核截图未成功保存。",
            EXIT_PAGE,
        ) from exc
    finally:
        try:
            session.detach()
        except Exception:
            pass
    if not preview.is_file() or preview.stat().st_size == 0:
        raise CliError(
            "PREVIEW_CAPTURE_FAILED",
            "生成面板审核截图未成功保存。",
            EXIT_PAGE,
        )


def command_generate_video_batch(args: argparse.Namespace) -> dict[str, Any]:
    """Submit a verified video batch using one page and one set of references."""
    if args.confirm is not True:
        raise CliError(
            "CONFIRMATION_REQUIRED",
            "批量视频会依次创建多个任务；请先审核计划，再追加 --confirm。",
            EXIT_USAGE,
        )
    try:
        raw_items = json.loads(Path(args.batch_file).expanduser().read_text(encoding="utf-8"))
    except OSError as exc:
        raise CliError("BATCH_FILE_UNREADABLE", "无法读取批量计划文件。", EXIT_USAGE) from exc
    except json.JSONDecodeError as exc:
        raise CliError("BATCH_FILE_INVALID", "批量计划必须是有效 JSON。", EXIT_USAGE) from exc
    if not isinstance(raw_items, list) or not raw_items:
        raise CliError("BATCH_FILE_INVALID", "批量计划必须是一个非空数组。", EXIT_USAGE)
    items: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_items):
        if not isinstance(raw, dict):
            raise CliError("BATCH_FILE_INVALID", f"第 {index + 1} 条必须是对象。", EXIT_USAGE)
        prompt = raw.get("prompt")
        duration = raw.get("duration_seconds")
        count = raw.get("count", args.count)
        if not isinstance(prompt, str) or not prompt.strip():
            raise CliError("BATCH_FILE_INVALID", f"第 {index + 1} 条缺少 prompt。", EXIT_USAGE)
        if type(duration) is not int or duration not in video_durations_for_model(args.model):
            allowed = ", ".join(str(value) for value in video_durations_for_model(args.model))
            raise CliError(
                "BATCH_ITEM_DURATION_UNSUPPORTED",
                f"第 {index + 1} 条时长不可用；模型 {args.model} 仅支持：{allowed} 秒。",
                EXIT_USAGE,
            )
        if type(count) is not int or count not in VIDEO_COUNTS:
            raise CliError("BATCH_FILE_INVALID", f"第 {index + 1} 条数量必须在 1 到 5 之间。", EXIT_USAGE)
        task_title = raw.get("task_title")
        if task_title is not None and (
            not isinstance(task_title, str)
            or not task_title.strip()
            or len(normalized_text(task_title)) > 160
        ):
            raise CliError(
                "BATCH_FILE_INVALID",
                f"第 {index + 1} 条 task_title 必须为 1–160 个字符。",
                EXIT_USAGE,
            )
        items.append(
            {
                "index": index,
                "name": str(raw.get("name") or ""),
                "prompt": prompt,
                "duration_seconds": duration,
                "count": count,
                "task_title": normalized_text(task_title) if task_title else None,
            }
        )
    validated_assets(args)
    submitted: list[dict[str, Any]] = []
    stopped: dict[str, Any] | None = None
    preview_path: str | None = None
    try:
        with browser_session(Path(args.profile), headless=args.headless, timeout_ms=args.timeout_ms) as context:
            page = first_page(context)
            for item in items:
                item_args = _batch_item_args(args, item, upload=item["index"] == 0)
                prepared = (
                    prepare_generation(page, item_args)
                    if item["index"] == 0
                    else prepare_following_video_generation(page, item_args)
                )
                if item["index"] == 0 and getattr(args, "preview_out", None):
                    preview = Path(args.preview_out).expanduser().resolve()
                    if preview.suffix.lower() != ".png":
                        raise CliError(
                            "INVALID_PREVIEW_PATH",
                            "批量提交前截图必须使用 .png 扩展名。",
                            EXIT_USAGE,
                        )
                    preview.parent.mkdir(parents=True, exist_ok=True)
                    capture_generation_panel(page, preview)
                    if not preview.is_file() or preview.stat().st_size == 0:
                        raise CliError(
                            "PREVIEW_CAPTURE_FAILED",
                            "批量任务提交前截图未成功保存，因此没有点击发送。",
                            EXIT_PAGE,
                        )
                    preview_path = str(preview)
                submitted.append(
                    _submit_prepared_video(
                        page,
                        item=item,
                        settings=prepared["settings"],
                        wait_seconds=args.wait_seconds,
                    )
                )
    except CliError as exc:
        item_index = exc.details.get("item_index", len(submitted))
        stopped = {
            "item_index": item_index,
            "code": exc.code,
            "message": str(exc),
            "submitted": exc.details.get("submitted", False),
            "retry_safe": False,
        }
    return {
        "status": "submitted" if stopped is None else "stopped",
        "submitted_count": len(submitted),
        "items": submitted,
        "stopped": stopped,
        "preview_path": preview_path,
    }


def prepare_image_generation(page: Any, args: argparse.Namespace) -> dict[str, Any]:
    goto_image_page(page)
    if not same_origin_path(page.url, IMAGE_URL):
        raise CliError("PAGE_DRIFT", "未进入图片生成页面。", EXIT_PAGE)
    ratio = getattr(args, "ratio", None) or DEFAULT_IMAGE_RATIO
    resolution = getattr(args, "resolution", None) or DEFAULT_IMAGE_RESOLUTION
    count = getattr(args, "count", None)
    if count is None:
        count = DEFAULT_IMAGE_COUNT
    if count not in IMAGE_COUNTS:
        raise CliError("OPTION_UNAVAILABLE", f"图片数量不可用：{count}", EXIT_USAGE)

    editor = page.locator(IMAGE_PROMPT_SELECTOR)
    if editor.count() != 1:
        raise CliError("PAGE_DRIFT", "找不到唯一的图片提示词输入区。", EXIT_PAGE)
    editor.fill(args.prompt)

    assets = validated_assets(args)
    if assets:
        upload = upload_input(page)
        upload.set_input_files([str(item) for item in assets])

    set_menu_option(page, "模型选择", args.model)
    set_advanced_option(page, ratio)
    set_advanced_option(page, resolution)
    # Newer page versions show the default image count in the advanced-summary
    # button but no longer expose the legacy slider. Keep the already-matching
    # default instead of opening that incompatible control.
    if current_image_settings(page).get("count") != count:
        set_numeric_slider(
            page,
            button_labels=IMAGE_COUNT_BUTTON_LABELS,
            slider_patterns=("图片数量", "生成数量"),
            value=count,
            open_advanced=True,
        )

    settings = current_image_settings(page)
    expected = {
        "model": model_display_name(args.model),
        "ratio": ratio,
        "resolution": resolution,
        "count": count,
    }
    mismatched = {
        key: {"expected": value, "actual": settings.get(key)}
        for key, value in expected.items()
        if settings.get(key) != value
    }
    if mismatched:
        raise CliError(
            "SETTINGS_MISMATCH",
            f"图片页面最终设置与请求不一致：{mismatched}",
            EXIT_PAGE,
        )
    close_advanced_panel(page)
    send = page.locator(IMAGE_SEND_SELECTOR)
    if send.count() != 1 or not any_visible(send) or not send.is_enabled():
        raise CliError("NOT_READY", "图片发送按钮未启用，请检查提示词和素材。", EXIT_USAGE)
    return {
        "prompt_sha256_prefix": prompt_hash(args.prompt),
        "asset_count": len(assets),
        "settings": settings,
        "submission_required": True,
    }


def command_prepare_image(args: argparse.Namespace) -> dict[str, Any]:
    validated_assets(args)
    with browser_session(Path(args.profile), headless=args.headless, timeout_ms=args.timeout_ms) as context:
        page = first_page(context)
        prepared = prepare_image_generation(page, args)
        return {"status": "prepared", "submitted": False, **prepared}


def command_generate_image(args: argparse.Namespace) -> dict[str, Any]:
    if args.confirm is not True:
        raise CliError(
            "CONFIRMATION_REQUIRED",
            "图片生成可能消耗额度；预览通过后请追加 --confirm 才会点击发送。",
            EXIT_USAGE,
        )
    validated_assets(args)
    run_id = f"msync-image-{uuid4().hex}"
    with browser_session(Path(args.profile), headless=args.headless, timeout_ms=args.timeout_ms) as context:
        page = first_page(context)
        prepared = prepare_image_generation(page, args)
        wait_for_history_hydration(page, image=True)
        baseline = snapshot_records(page, image=True)
        log(f"提交图片任务 {run_id}：{prepared['settings']}")
        try:
            page.locator(IMAGE_SEND_SELECTOR).click()
        except Exception as exc:
            raise CliError(
                "SUBMISSION_UNKNOWN",
                "点击图片发送时发生异常，无法判断任务是否已提交；不会自动重试。",
                EXIT_SUBMIT_UNKNOWN,
                details={"submitted": "unknown", "run_id": run_id, "retry_safe": False},
            ) from exc
        try:
            result = wait_for_new_result(
                page,
                args.wait_seconds,
                baseline,
                image=True,
                return_on_identity=getattr(args, "return_on_identity", False),
            )
        except Exception as exc:
            raise CliError(
                "SUBMITTED_STATUS_UNKNOWN",
                "图片任务已经点击提交，但无法确认远端状态；不要自动重试。",
                EXIT_SUBMIT_UNKNOWN,
                details={"submitted": True, "run_id": run_id, "retry_safe": False},
            ) from exc
        if result["status"] == "failed":
            raise CliError(
                "GENERATION_FAILED",
                "远程图片任务显示生成失败。",
                EXIT_GENERATION,
                details={"submitted": True, "run_id": run_id, "retry_safe": False},
            )
        return {
            "status": result["status"],
            "run_id": run_id,
            "submitted": True,
            "task_id": result.get("task_id"),
            "result_fingerprint": result["result_fingerprint"],
            "settings": prepared["settings"],
        }


def validate_upload_consent(args: argparse.Namespace) -> list[Path]:
    raw_assets = getattr(args, "asset", [])
    if not isinstance(raw_assets, (list, tuple)):
        raise CliError("INVALID_ARGUMENTS", "素材参数必须是数组。", EXIT_USAGE)
    assets = [Path(item).expanduser().resolve() for item in raw_assets]
    allow_upload = getattr(args, "allow_upload", False) is True
    confirm = getattr(args, "confirm", False) is True
    if assets and not (allow_upload or confirm):
        raise CliError(
            "UPLOAD_CONFIRMATION_REQUIRED",
            "上传素材会把文件发送到 MindSync；请追加 --allow-upload，或对正式生成使用 --confirm。",
            EXIT_USAGE,
        )
    return assets


def validated_assets(args: argparse.Namespace) -> list[Path]:
    assets = validate_upload_consent(args)
    for asset in assets:
        if not asset.is_file():
            raise CliError("ASSET_NOT_FOUND", f"素材不存在：{asset}", EXIT_USAGE)
    return assets


def safe_output_path(path: Path, force: bool) -> Path:
    path = path.expanduser().resolve()
    if path.exists() and path.is_dir():
        raise CliError("OUTPUT_INVALID", f"输出路径是目录：{path}", EXIT_DOWNLOAD)
    if path.exists() and force is not True:
        raise CliError("OUTPUT_EXISTS", f"输出文件已存在：{path}（使用 --force 才会覆盖）", EXIT_DOWNLOAD)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def select_result_article(
    page: Any,
    *,
    image: bool,
    task_id: str | None,
    result_fingerprint: str | None = None,
) -> Any:
    records = article_records(page, image=image)
    if not records:
        raise CliError("NO_RESULT", "没有找到历史结果。", EXIT_DOWNLOAD)
    if task_id:
        selected = next((item for item in records if item["task_id"] == task_id), None)
        if selected is None:
            raise CliError("TASK_NOT_FOUND", "页面中没有找到指定任务。", EXIT_DOWNLOAD)
        return selected["article"]
    if result_fingerprint:
        matches = [
            item for item in records if item["fingerprint"] == result_fingerprint
        ]
        if not matches:
            raise CliError("TASK_NOT_FOUND", "页面中没有找到指定结果指纹。", EXIT_DOWNLOAD)
        if len(matches) != 1:
            raise CliError("PAGE_DRIFT", "指定结果指纹对应多个任务。", EXIT_PAGE)
        return matches[0]["article"]
    downloadable = [
        item for item in records
        if item["article"].locator(DOWNLOAD_ALL_SELECTOR).count() > 0
    ]
    if not downloadable:
        raise CliError("NO_COMPLETED_RESULT", "没有找到可下载的已完成任务。", EXIT_DOWNLOAD)
    return downloadable[0]["article"]


def command_download_latest(args: argparse.Namespace) -> dict[str, Any]:
    output = safe_output_path(Path(args.out), args.force)
    temporary = output.with_suffix(output.suffix + ".part")
    try:
        temporary.unlink(missing_ok=True)
        with browser_session(Path(args.profile), headless=args.headless, timeout_ms=args.timeout_ms) as context:
            page = first_page(context)
            goto_video_page(page)
            wait_for_history_hydration(page)
            article = select_result_article(
                page,
                image=False,
                task_id=getattr(args, "task_id", None),
                result_fingerprint=getattr(args, "result_fingerprint", None),
            )
            if "已完成" not in normalized_text(article.inner_text()):
                raise CliError("NO_COMPLETED_RESULT", "指定视频任务尚未完成。", EXIT_DOWNLOAD)
            download_button = article.locator(DOWNLOAD_ALL_SELECTOR)
            if len(visible_items(download_button)) != 1:
                raise CliError("PAGE_DRIFT", "找不到成片下载按钮。", EXIT_PAGE)
            try:
                with page.expect_download(timeout=args.timeout_ms) as download_info:
                    unique_visible(download_button, "找不到唯一的成片下载按钮。").click()
                download = download_info.value
                download.save_as(str(temporary))
                if not temporary.exists() or temporary.stat().st_size == 0:
                    raise CliError("DOWNLOAD_EMPTY", "下载文件为空。", EXIT_DOWNLOAD)
                media_type = detect_video_media_type(temporary)
                if media_type == "application/zip" and output.suffix.lower() != ".zip":
                    raise CliError(
                        "MULTIPLE_VIDEO_ARCHIVE",
                        "页面返回了多条视频压缩包；请将输出路径改为 .zip。",
                        EXIT_DOWNLOAD,
                    )
                if media_type not in {"video/mp4", "video/webm", "video/ogg", "application/zip"}:
                    raise CliError("DOWNLOAD_NOT_VIDEO", "下载内容不是受支持的视频格式。", EXIT_DOWNLOAD)
                temporary.replace(output)
            except CliError:
                raise
            except Exception as exc:
                raise CliError("DOWNLOAD_FAILED", "未能从页面下载成片。", EXIT_DOWNLOAD) from exc
            return {
                "status": "downloaded",
                "path": str(output),
                "bytes": output.stat().st_size,
                "media_type": media_type,
            }
    finally:
        temporary.unlink(missing_ok=True)


def detect_video_media_type(path: Path) -> str | None:
    with path.open("rb") as stream:
        header = stream.read(32)
    if len(header) >= 8 and header[4:8] == b"ftyp":
        return "video/mp4"
    if header.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm"
    if header.startswith(b"OggS"):
        return "video/ogg"
    if header.startswith(b"PK\x03\x04"):
        return "application/zip"
    return None


def _iso_boxes(stream: Any, start: int, end: int) -> Iterator[tuple[bytes, int, int]]:
    position = start
    while position + 8 <= end:
        stream.seek(position)
        header = stream.read(8)
        if len(header) != 8:
            break
        size, box_type = struct.unpack(">I4s", header)
        header_size = 8
        if size == 1:
            extended = stream.read(8)
            if len(extended) != 8:
                raise CliError("INVALID_VIDEO", "视频容器头不完整。", EXIT_USAGE)
            size = struct.unpack(">Q", extended)[0]
            header_size = 16
        elif size == 0:
            size = end - position
        if size < header_size or position + size > end:
            raise CliError("INVALID_VIDEO", "视频容器结构无效。", EXIT_USAGE)
        yield box_type, position + header_size, position + size
        position += size


def iso_video_duration_seconds(path: Path) -> float:
    """Read an MP4/MOV mvhd duration without requiring ffmpeg."""
    file_size = path.stat().st_size
    with path.open("rb") as stream:
        moov: tuple[int, int] | None = None
        for box_type, payload_start, box_end in _iso_boxes(stream, 0, file_size):
            if box_type == b"moov":
                moov = (payload_start, box_end)
                break
        if moov is None:
            raise CliError("INVALID_VIDEO", "视频缺少可读取的时长信息。", EXIT_USAGE)
        for box_type, payload_start, box_end in _iso_boxes(stream, *moov):
            if box_type != b"mvhd":
                continue
            stream.seek(payload_start)
            payload = stream.read(min(40, box_end - payload_start))
            if len(payload) < 20:
                break
            version = payload[0]
            if version == 0 and len(payload) >= 20:
                timescale = struct.unpack(">I", payload[12:16])[0]
                duration = struct.unpack(">I", payload[16:20])[0]
            elif version == 1 and len(payload) >= 32:
                timescale = struct.unpack(">I", payload[20:24])[0]
                duration = struct.unpack(">Q", payload[24:32])[0]
            else:
                break
            if timescale <= 0 or duration <= 0:
                break
            return duration / timescale
    raise CliError("INVALID_VIDEO", "视频时长信息无效。", EXIT_USAGE)


def validate_subtitle_video(value: str | Path) -> dict[str, Any]:
    path = Path(value).expanduser().resolve()
    if not path.is_file():
        raise CliError("VIDEO_NOT_FOUND", f"去字幕视频不存在：{path}", EXIT_USAGE)
    if path.suffix.lower() not in SUBTITLE_VIDEO_SUFFIXES:
        raise CliError("VIDEO_FORMAT_UNSUPPORTED", "去字幕仅支持 MP4 或 MOV。", EXIT_USAGE)
    size = path.stat().st_size
    if size <= 0:
        raise CliError("VIDEO_EMPTY", "去字幕视频为空文件。", EXIT_USAGE)
    if size > MAX_SUBTITLE_VIDEO_BYTES:
        raise CliError("VIDEO_TOO_LARGE", "去字幕视频不能超过 500MB。", EXIT_USAGE)
    duration = iso_video_duration_seconds(path)
    if duration > MAX_SUBTITLE_VIDEO_SECONDS + 0.01:
        raise CliError("VIDEO_TOO_LONG", "去字幕视频时长不能超过 30 秒。", EXIT_USAGE)
    return {
        "path": path,
        "bytes": size,
        "duration_seconds": round(duration, 3),
        "media_type": "video/quicktime" if path.suffix.lower() == ".mov" else "video/mp4",
    }


def detect_zip_archive(path: Path) -> bool:
    with path.open("rb") as stream:
        return stream.read(4) == b"PK\x03\x04"


def detect_image_media_type(path: Path) -> str | None:
    with path.open("rb") as stream:
        header = stream.read(16)
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if header.startswith(b"RIFF") and header[8:12] == b"WEBP":
        return "image/webp"
    return None


def download_image_source(page: Any, article: Any, output: Path) -> str:
    preview = article.locator("img").first
    try:
        source = preview.evaluate("el => el.currentSrc || el.src")
    except Exception:
        source = preview.get_attribute("src")
    if not source:
        raise CliError("PAGE_DRIFT", "图片结果没有可下载的源地址。", EXIT_PAGE)
    if str(source).startswith(("blob:", "data:")):
        raise CliError("DOWNLOAD_SOURCE_UNSUPPORTED", "图片源不是可复用的登录态 URL。", EXIT_DOWNLOAD)
    response = page.context.request.get(str(source))
    if not response.ok:
        raise CliError("DOWNLOAD_FAILED", "未能读取图片结果。", EXIT_DOWNLOAD)
    output.write_bytes(response.body())
    media_type = detect_image_media_type(output)
    if not media_type:
        output.unlink(missing_ok=True)
        raise CliError("DOWNLOAD_NOT_IMAGE", "下载内容不是受支持的图片格式。", EXIT_DOWNLOAD)
    return media_type


def download_video_source(page: Any, article: Any, output: Path) -> str:
    preview = article.locator("video").first
    try:
        source = preview.evaluate("el => el.currentSrc || el.src")
    except Exception:
        source = preview.get_attribute("src")
    if not source:
        raise CliError("PAGE_DRIFT", "视频结果没有可下载的源地址。", EXIT_PAGE)
    if str(source).startswith(("blob:", "data:")):
        raise CliError(
            "DOWNLOAD_SOURCE_UNSUPPORTED",
            "视频源不是可复用的登录态 URL。",
            EXIT_DOWNLOAD,
        )
    response = page.context.request.get(str(source))
    if not response.ok:
        raise CliError("DOWNLOAD_FAILED", "未能读取视频结果。", EXIT_DOWNLOAD)
    output.write_bytes(response.body())
    media_type = detect_video_media_type(output)
    if media_type not in {"video/mp4", "video/webm", "video/ogg"}:
        output.unlink(missing_ok=True)
        raise CliError("DOWNLOAD_NOT_VIDEO", "下载内容不是受支持的视频格式。", EXIT_DOWNLOAD)
    return media_type


def image_result_count(article: Any) -> int:
    """Return a fail-closed estimate for rendered image results in a task."""
    counts: list[int] = []
    for selector in ("img", IMAGE_RESULT_BUTTON_SELECTOR):
        try:
            counts.append(article.locator(selector).count())
        except Exception:
            continue
    return max(counts, default=0)


def command_download_latest_image(args: argparse.Namespace) -> dict[str, Any]:
    output = safe_output_path(Path(args.out), args.force)
    temporary = output.with_suffix(output.suffix + ".part")
    try:
        temporary.unlink(missing_ok=True)
        with browser_session(Path(args.profile), headless=args.headless, timeout_ms=args.timeout_ms) as context:
            page = first_page(context)
            goto_image_page(page)
            if not same_origin_path(page.url, IMAGE_URL):
                raise CliError("PAGE_DRIFT", "未进入图片生成页面。", EXIT_PAGE)
            wait_for_history_hydration(page, image=True)
            article = select_result_article(
                page, image=True, task_id=getattr(args, "task_id", None)
            )
            text = normalized_text(article.inner_text())
            if "已完成" not in text or article.locator("img").count() == 0:
                raise CliError("NO_COMPLETED_RESULT", "最新图片任务尚未完成。", EXIT_DOWNLOAD)
            download_button = article.locator(DOWNLOAD_ALL_SELECTOR)
            if len(visible_items(download_button)) != 1:
                raise CliError("PAGE_DRIFT", "找不到图片下载按钮。", EXIT_PAGE)
            media_type: str | None = None
            download_event_received = False
            try:
                try:
                    with page.expect_download(timeout=args.timeout_ms) as download_info:
                        unique_visible(download_button, "找不到唯一的图片下载按钮。").click()
                    download_event_received = True
                    download_info.value.save_as(str(temporary))
                except Exception as exc:
                    if download_event_received:
                        raise
                    temporary.unlink(missing_ok=True)
                    if image_result_count(article) != 1:
                        raise CliError(
                            "MULTIPLE_IMAGES_ARCHIVE",
                            "页面有多个图片结果，不能静默退回第一张预览；请从页面下载全部结果 ZIP。",
                            EXIT_DOWNLOAD,
                        ) from exc
                    media_type = download_image_source(page, article, temporary)
                if media_type is None:
                    if not temporary.exists() or temporary.stat().st_size == 0:
                        raise CliError("DOWNLOAD_EMPTY", "下载图片为空。", EXIT_DOWNLOAD)
                    if detect_zip_archive(temporary):
                        if output.suffix.lower() != ".zip":
                            raise CliError(
                                "MULTIPLE_IMAGES_ARCHIVE",
                                "页面返回了多图压缩包；请将输出路径改为 .zip，不能静默下载第一张预览。",
                                EXIT_DOWNLOAD,
                            )
                        media_type = "application/zip"
                    else:
                        media_type = detect_image_media_type(temporary)
                        if media_type is None:
                            raise CliError("DOWNLOAD_NOT_IMAGE", "下载内容不是受支持的图片格式。", EXIT_DOWNLOAD)
                temporary.replace(output)
            except CliError:
                raise
            except Exception as exc:
                raise CliError("DOWNLOAD_FAILED", "未能从页面下载图片。", EXIT_DOWNLOAD) from exc
            return {
                "status": "downloaded",
                "path": str(output),
                "bytes": output.stat().st_size,
                "media_type": media_type,
            }
    finally:
        temporary.unlink(missing_ok=True)


def _benchmark_filename(index: int, task_id: str, media_type: str) -> str:
    safe_id = re.sub(r"[^A-Za-z0-9._-]+", "_", task_id).strip("._")[:100]
    if not safe_id:
        safe_id = f"task-{index:02d}"
    extension = {
        "video/mp4": ".mp4",
        "video/webm": ".webm",
        "video/ogg": ".ogg",
        "image/jpeg": ".jpg",
        "image/png": ".png",
        "image/gif": ".gif",
        "image/webp": ".webp",
        "application/zip": ".zip",
    }.get(media_type, ".bin")
    return f"{index:02d}-{safe_id}{extension}"


def _benchmark_download_one(
    page: Any,
    record: dict[str, Any],
    *,
    image: bool,
    output_dir: Path,
    index: int,
    timeout_ms: int,
) -> dict[str, Any]:
    task_id = record.get("task_id")
    download_identity = task_id or record.get("benchmark_identity")
    identity_source = "task_id" if task_id else record.get("benchmark_identity_source")
    started = time.perf_counter()
    result: dict[str, Any] = {
        "index": index,
        "task_id": task_id,
        "download_identity": download_identity,
        "identity_source": identity_source,
        "result_fingerprint": record.get("fingerprint"),
        "kind": "image" if image else "video",
        "status": "failed",
    }
    if not download_identity:
        result.update(
            {
                "error_code": "IDENTITY_UNVERIFIED",
                "error": "历史卡片没有远端任务 ID，也没有页面内唯一的稳定指纹。",
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
            }
        )
        return result

    output_dir.mkdir(parents=True, exist_ok=True)
    temporary = output_dir / f".{index:02d}-{uuid4().hex}.part"
    download_ready_at: float | None = None
    media_type: str | None = None
    fallback_source = False
    try:
        article = record["article"]
        if record.get("fingerprint") != record_fingerprint(article.inner_text()):
            raise CliError("IDENTITY_CHANGED", "历史卡片在下载前发生变化。", EXIT_DOWNLOAD)
        if "已完成" not in normalized_text(article.inner_text()):
            raise CliError("NO_COMPLETED_RESULT", "历史任务尚未完成。", EXIT_DOWNLOAD)
        if image and article.locator("img").count() == 0:
            raise CliError("NO_COMPLETED_RESULT", "图片历史任务没有可下载图片。", EXIT_DOWNLOAD)
        download_button = article.locator(DOWNLOAD_ALL_SELECTOR)
        if len(visible_items(download_button)) != 1:
            raise CliError("PAGE_DRIFT", "找不到唯一的历史结果下载按钮。", EXIT_PAGE)

        if image:
            event_timeout = min(timeout_ms, IMAGE_DOWNLOAD_EVENT_TIMEOUT_MS)
        else:
            event_timeout = timeout_ms
        try:
            with page.expect_download(timeout=event_timeout) as download_info:
                unique_visible(download_button, "找不到唯一的历史结果下载按钮。").click()
            download_ready_at = time.perf_counter()
            download_info.value.save_as(str(temporary))
        except Exception as exc:
            if not image or image_result_count(article) != 1:
                raise
            temporary.unlink(missing_ok=True)
            fallback_source = True
            media_type = download_image_source(page, article, temporary)
            download_ready_at = time.perf_counter()
            if media_type is None:
                raise CliError("DOWNLOAD_NOT_IMAGE", "图片源内容不是受支持的图片。", EXIT_DOWNLOAD) from exc

        if not temporary.is_file() or temporary.stat().st_size == 0:
            raise CliError("DOWNLOAD_EMPTY", "下载文件为空。", EXIT_DOWNLOAD)
        if media_type is None:
            media_type = detect_image_media_type(temporary) if image else detect_video_media_type(temporary)
            if image and media_type is None and detect_zip_archive(temporary):
                media_type = "application/zip"
        valid_types = (
            {"image/jpeg", "image/png", "image/gif", "image/webp", "application/zip"}
            if image
            else {"video/mp4", "video/webm", "video/ogg", "application/zip"}
        )
        if media_type not in valid_types:
            code = "DOWNLOAD_NOT_IMAGE" if image else "DOWNLOAD_NOT_VIDEO"
            raise CliError(code, "下载内容不是受支持的结果格式。", EXIT_DOWNLOAD)
        output = output_dir / _benchmark_filename(index, download_identity, media_type)
        temporary.replace(output)
        finished = time.perf_counter()
        bytes_count = output.stat().st_size
        elapsed_seconds = finished - started
        ready_seconds = (download_ready_at or finished) - started
        write_seconds = finished - (download_ready_at or started)
        result.update(
            {
                "status": "downloaded",
                "path": str(output),
                "bytes": bytes_count,
                "media_type": media_type,
                "fallback_source": fallback_source,
                "download_ready_ms": round(ready_seconds * 1000, 1),
                "write_ms": round(write_seconds * 1000, 1),
                "elapsed_ms": round(elapsed_seconds * 1000, 1),
                "throughput_mib_s": round(bytes_count / max(elapsed_seconds, 0.001) / 1024 / 1024, 3),
                "slow": elapsed_seconds >= SLOW_DOWNLOAD_SECONDS,
            }
        )
        return result
    except CliError as exc:
        result.update(
            {
                "error_code": exc.code,
                "error": str(exc),
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
            }
        )
        return result
    except Exception:
        result.update(
            {
                "error_code": "DOWNLOAD_FAILED",
                "error": "批量下载该历史结果失败。",
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
            }
        )
        return result
    finally:
        temporary.unlink(missing_ok=True)


def _benchmark_summary(items: list[dict[str, Any]], *, image: bool) -> dict[str, Any]:
    downloaded = [item for item in items if item.get("status") == "downloaded"]
    elapsed = [float(item.get("elapsed_ms", 0)) for item in downloaded]
    elapsed_sorted = sorted(elapsed)
    total_bytes = sum(int(item.get("bytes", 0)) for item in downloaded)
    total_elapsed_ms = sum(elapsed)
    p50 = elapsed_sorted[(len(elapsed_sorted) - 1) // 2] if elapsed_sorted else None
    p95 = elapsed_sorted[min(len(elapsed_sorted) - 1, max(0, int(len(elapsed_sorted) * 0.95) - 1))] if elapsed_sorted else None
    return {
        "kind": "image" if image else "video",
        "requested": len(items),
        "downloaded": len(downloaded),
        "failed": len(items) - len(downloaded),
        "total_bytes": total_bytes,
        "total_elapsed_ms": round(total_elapsed_ms, 1),
        "throughput_mib_s": round(total_bytes / max(total_elapsed_ms / 1000, 0.001) / 1024 / 1024, 3) if downloaded else None,
        "p50_elapsed_ms": p50,
        "p95_elapsed_ms": p95,
        "slow_count": sum(1 for item in downloaded if item.get("slow")),
        "items": items,
    }


def _benchmark_history_page(
    page: Any,
    *,
    image: bool,
    limit: int,
    output_dir: Path,
    timeout_ms: int,
) -> dict[str, Any]:
    if image:
        goto_image_page(page)
    else:
        goto_video_page(page)
    if not same_origin_path(page.url, IMAGE_URL if image else VIDEO_URL):
        raise CliError("PAGE_DRIFT", "未进入预期历史页面。", EXIT_PAGE)
    wait_for_history_hydration(page, image=image)
    records = article_records(page, image=image)
    if not records:
        deadline = time.monotonic() + HISTORY_READY_TIMEOUT_SECONDS
        while not records and time.monotonic() < deadline:
            page.wait_for_timeout(250)
            records = article_records(page, image=image)
    completed = [
        item for item in records
        if record_status(item, image=image) == "completed"
    ]
    selected = completed[:limit]
    fingerprint_counts: dict[str, int] = {}
    for item in records:
        fingerprint = item.get("fingerprint")
        if fingerprint:
            fingerprint_counts[fingerprint] = fingerprint_counts.get(fingerprint, 0) + 1
    for item in selected:
        if item.get("task_id"):
            continue
        fingerprint = item.get("fingerprint")
        if fingerprint and fingerprint_counts.get(fingerprint) == 1:
            item["benchmark_identity"] = f"card-{fingerprint}"
            item["benchmark_identity_source"] = "card_fingerprint"
    items = [
        _benchmark_download_one(
            page,
            record,
            image=image,
            output_dir=output_dir,
            index=index,
            timeout_ms=timeout_ms,
        )
        for index, record in enumerate(selected, start=1)
    ]
    summary = _benchmark_summary(items, image=image)
    summary["history_count"] = len(records)
    summary["completed_count"] = len(completed)
    summary["skipped_incomplete"] = len(records) - len(completed)
    return summary


def default_benchmark_root() -> Path:
    return Path(__file__).resolve().parent.parent / "mindsync-benchmark"


def command_benchmark_recent(args: argparse.Namespace) -> dict[str, Any]:
    limit = int(getattr(args, "limit", DEFAULT_BENCHMARK_LIMIT))
    if not 1 <= limit <= MAX_BENCHMARK_LIMIT:
        raise CliError(
            "INVALID_LIMIT",
            f"limit 必须在 1 到 {MAX_BENCHMARK_LIMIT} 之间。",
            EXIT_USAGE,
        )
    root = Path(getattr(args, "out_root", default_benchmark_root())).expanduser().resolve()
    run_dir = root / time.strftime("%Y%m%d-%H%M%S", time.gmtime()) / uuid4().hex[:8]
    video_dir = run_dir / "videos"
    image_dir = run_dir / "images"
    started = time.perf_counter()
    with browser_session(resolve_profile_path(args.profile), headless=args.headless, timeout_ms=args.timeout_ms) as context:
        page = first_page(context)
        video = _benchmark_history_page(
            page,
            image=False,
            limit=limit,
            output_dir=video_dir,
            timeout_ms=args.timeout_ms,
        )
        image = _benchmark_history_page(
            page,
            image=True,
            limit=limit,
            output_dir=image_dir,
            timeout_ms=args.timeout_ms,
        )
    report = {
        "schema": 1,
        "status": "completed",
        "profile": str(resolve_profile_path(args.profile)),
        "limit": limit,
        "run_dir": str(run_dir),
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        "video": video,
        "image": image,
    }
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest = run_dir / "benchmark.json"
    temporary = run_dir / ".benchmark.json.part"
    try:
        temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(manifest)
    finally:
        temporary.unlink(missing_ok=True)
    report["manifest_path"] = str(manifest)
    return report


def default_person_asset_root() -> Path:
    default = Path(__file__).resolve().parent.parent / "mindsync-assets"
    return Path(os.environ.get(ASSET_ROOT_ENV, default)).expanduser().resolve()


def default_xlsx_input_root() -> Path:
    default = Path(__file__).resolve().parents[2] / "work" / "mindsync-canvas" / "input"
    return Path(os.environ.get(XLSX_INPUT_ROOT_ENV, default)).expanduser().resolve()


def _path_is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def validate_xlsx_input_path(value: str, *, restricted: bool) -> Path:
    path = Path(value).expanduser().resolve()
    if restricted and not _path_is_within(path, default_xlsx_input_root()):
        raise CliError(
            "XLSX_PATH_REJECTED",
            f"MCP 只允许读取 {default_xlsx_input_root()} 下的 XLSX；终端 CLI 可直接使用其他显式路径。",
            EXIT_USAGE,
        )
    if not path.is_file() or path.suffix.lower() != ".xlsx":
        raise CliError("INVALID_XLSX", "请输入存在的 .xlsx 文件。", EXIT_USAGE)
    return path


def validate_person_asset_id(value: str) -> str:
    asset_id = normalized_text(value)
    if not PERSON_ASSET_ID_PATTERN.fullmatch(asset_id):
        raise CliError(
            "INVALID_ASSET_ID",
            "人物资产 ID 格式无效；应类似 asset-20260715130433-vswhm。",
            EXIT_USAGE,
        )
    return asset_id


def same_origin(actual: str, expected: str = SITE_URL) -> bool:
    actual_url = urlsplit(actual)
    expected_url = urlsplit(expected)
    return (
        actual_url.scheme.lower() == expected_url.scheme.lower()
        and actual_url.netloc.lower() == expected_url.netloc.lower()
    )


def _asset_page_body(page: Any) -> str:
    try:
        return page.locator("body").inner_text()
    except Exception:
        return ""


def _asset_dom_metadata(page: Any) -> str:
    try:
        locator = page.locator(
            '[data-asset-id], [data-id^="asset-"], a[href*="asset-"], '
            '[title*="asset-"]'
        )
        count = min(locator.count(), 500)
    except Exception:
        return ""
    values: list[str] = []
    for index in range(count):
        item = locator.nth(index)
        parts: list[str] = []
        for attribute in ("data-asset-id", "data-id", "href", "title"):
            try:
                value = item.get_attribute(attribute)
            except Exception:
                value = None
            if value:
                parts.append(str(value))
        try:
            text = item.inner_text()
        except Exception:
            text = ""
        if text:
            parts.append(text)
        values.append(" ".join(parts))
    return "\n".join(values)


def _visible_asset_search_inputs(page: Any) -> list[Any]:
    candidates = visible_items(
        page.locator(
            'input[placeholder*="搜索"], input[placeholder*="资产"], '
            'input[placeholder*="人物"], input[placeholder*="人像"]'
        )
    )
    if len(candidates) <= 1:
        return candidates
    preferred = []
    for item in candidates:
        try:
            placeholder = normalized_text(item.get_attribute("placeholder"))
        except Exception:
            placeholder = ""
        if any(token in placeholder for token in ("资产", "人物", "人像", "ID")):
            preferred.append(item)
    return preferred or candidates


def goto_person_asset_page(page: Any) -> None:
    configured = os.environ.get(PERSON_ASSET_URL_ENV)
    target = configured or SITE_URL
    if not same_origin(target):
        raise CliError(
            "ASSET_URL_REJECTED",
            f"{PERSON_ASSET_URL_ENV} 必须指向 MindSync 官方站点。",
            EXIT_USAGE,
        )
    page.goto(target, wait_until="domcontentloaded")
    if not wait_for_auth_or_login(page, READY_TIMEOUT_SECONDS):
        raise CliError("AUTH_REQUIRED", "当前浏览器配置未登录 MindSync。", EXIT_AUTH)
    if configured:
        return

    for label in PERSON_ASSET_NAV_LABELS:
        locators = (
            page.get_by_role("link", name=label, exact=True),
            page.get_by_role("button", name=label, exact=True),
            page.get_by_text(label, exact=True),
        )
        for locator in locators:
            matches = visible_items(locator)
            if len(matches) > 1:
                raise CliError("PAGE_DRIFT", f"人物资产入口“{label}”不唯一。", EXIT_PAGE)
            if not matches:
                continue
            matches[0].click()
            page.wait_for_timeout(800)
            if not same_origin(page.url):
                raise CliError("PAGE_DRIFT", "人物资产入口跳转到了非 MindSync 页面。", EXIT_PAGE)
            if has_login_surface(page) or not is_authenticated(page):
                raise CliError("AUTH_REQUIRED", "当前浏览器配置未登录 MindSync。", EXIT_AUTH)
            return

    body = normalized_text(_asset_page_body(page))
    if PERSON_ASSET_ID_SEARCH.search(body) and any(
        label in body for label in PERSON_ASSET_NAV_LABELS
    ):
        return
    raise CliError(
        "PAGE_DRIFT",
        f"找不到人物资产库入口；可在确认官方页面地址后设置 {PERSON_ASSET_URL_ENV}。",
        EXIT_PAGE,
    )


def apply_person_asset_search(page: Any, query: str) -> None:
    query = normalized_text(query)
    if not query:
        return
    inputs = _visible_asset_search_inputs(page)
    if len(inputs) > 1:
        raise CliError("PAGE_DRIFT", "人物资产库搜索框不唯一。", EXIT_PAGE)
    if not inputs:
        return
    inputs[0].fill(query)
    try:
        inputs[0].press("Enter")
    except Exception:
        pass
    page.wait_for_timeout(600)


def extract_person_asset_records(text: str) -> list[dict[str, str]]:
    lines = [normalized_text(line) for line in (text or "").splitlines()]
    records: list[dict[str, str]] = []
    seen: set[str] = set()
    for index, line in enumerate(lines):
        for match in PERSON_ASSET_ID_SEARCH.finditer(line):
            asset_id = match.group(0)
            if asset_id in seen:
                continue
            label = normalized_text(line.replace(asset_id, " ").strip(" -|:："))
            if not label:
                for offset in (-1, 1, -2, 2):
                    neighbor_index = index + offset
                    if not 0 <= neighbor_index < len(lines):
                        continue
                    neighbor = lines[neighbor_index]
                    if (
                        neighbor
                        and not PERSON_ASSET_ID_SEARCH.search(neighbor)
                        and neighbor not in PERSON_ASSET_NAV_LABELS
                        and len(neighbor) <= 160
                    ):
                        label = neighbor
                        break
            seen.add(asset_id)
            records.append({"asset_id": asset_id, "label": label})
    return records


def collect_person_assets(page: Any, *, query: str, limit: int) -> list[dict[str, str]]:
    collected: dict[str, dict[str, str]] = {}
    stable_rounds = 0
    previous_height: int | None = None
    for _ in range(12):
        visible_text = f"{_asset_page_body(page)}\n{_asset_dom_metadata(page)}"
        for record in extract_person_asset_records(visible_text):
            collected.setdefault(record["asset_id"], record)
        if len(collected) >= limit:
            break
        try:
            height = int(page.evaluate("document.documentElement.scrollHeight"))
            page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
        except Exception:
            break
        page.wait_for_timeout(250)
        stable_rounds = stable_rounds + 1 if previous_height == height else 0
        previous_height = height
        if stable_rounds >= 2:
            break
    values = list(collected.values())
    normalized_query = normalized_text(query).casefold()
    if normalized_query:
        values = [
            item
            for item in values
            if normalized_query in item["asset_id"].casefold()
            or normalized_query in item["label"].casefold()
        ]
    return values[:limit]


def command_list_person_assets(args: argparse.Namespace) -> dict[str, Any]:
    limit = int(args.limit)
    if not 1 <= limit <= MAX_PERSON_ASSET_LIMIT:
        raise CliError(
            "INVALID_LIMIT",
            f"limit 必须在 1 到 {MAX_PERSON_ASSET_LIMIT} 之间。",
            EXIT_USAGE,
        )
    query = normalized_text(getattr(args, "query", ""))
    with browser_session(Path(args.profile), headless=args.headless, timeout_ms=args.timeout_ms) as context:
        page = first_page(context)
        goto_person_asset_page(page)
        apply_person_asset_search(page, query)
        assets = collect_person_assets(page, query=query, limit=limit)
        return {
            "status": "ready",
            "url": page.url,
            "query": query,
            "count": len(assets),
            "assets": assets,
        }


def _download_controls(scope: Any) -> list[Any]:
    locators = (
        scope.get_by_role("button", name=re.compile("下载")),
        scope.get_by_role("link", name=re.compile("下载")),
        scope.locator(
            'button[title*="下载"], a[title*="下载"], a[download], '
            '[data-track-id*="download"]'
        ),
    )
    for locator in locators:
        matches = visible_items(locator)
        if matches:
            return matches
    return []


def find_person_asset_download_control(page: Any, asset_id: str) -> Any:
    targets = visible_items(page.get_by_text(asset_id, exact=False))
    data_targets = visible_items(
        page.locator(
            f'[data-asset-id="{asset_id}"], [data-id="{asset_id}"], '
            f'a[href*="{asset_id}"]'
        )
    )
    targets.extend(data_targets)
    if not targets:
        raise CliError("ASSET_NOT_FOUND", "人物资产库中没有找到指定 ID。", EXIT_DOWNLOAD)

    for target in targets:
        scopes = []
        for selector in (
            "xpath=ancestor::article[1]",
            "xpath=ancestor::*[@role='listitem'][1]",
            "xpath=ancestor::tr[1]",
            "xpath=ancestor::*[contains(@class,'card')][1]",
            "xpath=parent::*",
        ):
            try:
                scope = target.locator(selector)
                if scope.count() > 0:
                    scopes.append(scope.first)
            except Exception:
                continue
        for scope in scopes:
            found = _download_controls(scope)
            if len(found) == 1:
                return found[0]
            if len(found) > 1:
                raise CliError("PAGE_DRIFT", "指定人物资产出现多个下载按钮。", EXIT_PAGE)

    visible_targets = []
    for item in targets:
        try:
            if item.is_visible():
                visible_targets.append(item)
        except Exception:
            continue
    if len(visible_targets) != 1:
        raise CliError("PAGE_DRIFT", "指定人物资产无法唯一打开详情。", EXIT_PAGE)
    visible_targets[0].click()
    page.wait_for_timeout(500)
    dialog = page.get_by_role("dialog")
    dialog_matches = visible_items(dialog)
    scope = dialog_matches[0] if len(dialog_matches) == 1 else page
    controls = _download_controls(scope)
    if len(controls) != 1:
        raise CliError("PAGE_DRIFT", "人物资产详情中找不到唯一下载按钮。", EXIT_PAGE)
    return controls[0]


def safe_download_filename(asset_id: str, suggested: str | None) -> str:
    filename = Path(suggested or "asset.bin").name
    filename = re.sub(r"[\x00-\x1f\x7f]", "_", filename).strip()
    if filename in ("", ".", "..") or filename.startswith("."):
        filename = "asset.bin"
    return filename if asset_id in filename else f"{asset_id}--{filename}"


def detect_person_asset_media_type(path: Path) -> str | None:
    image_type = detect_image_media_type(path)
    if image_type:
        return image_type
    video_type = detect_video_media_type(path)
    if video_type:
        return video_type
    with path.open("rb") as stream:
        header = stream.read(16)
    if header.startswith(b"RIFF") and header[8:12] == b"WAVE":
        return "audio/wav"
    if header.startswith(b"ID3") or header[:2] in {b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"}:
        return "audio/mpeg"
    if detect_zip_archive(path):
        return "application/zip"
    return None


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _download_person_asset_with_page(
    page: Any,
    *,
    asset_id: str,
    root: Path,
    timeout_ms: int,
    force: bool,
    reuse_existing: bool = False,
) -> dict[str, Any]:
    root.mkdir(parents=True, exist_ok=True)
    if reuse_existing and not force:
        existing = sorted(
            path
            for path in root.glob(f"{asset_id}--*")
            if path.is_file() and not path.name.startswith(".")
        )
        if len(existing) == 1:
            media_type = detect_person_asset_media_type(existing[0])
            if media_type:
                return {
                    "status": "existing",
                    "asset_id": asset_id,
                    "path": str(existing[0]),
                    "filename": existing[0].name,
                    "bytes": existing[0].stat().st_size,
                    "media_type": media_type,
                    "sha256": file_sha256(existing[0]),
                }
    temporary = root / f".{asset_id}.{uuid4().hex}.part"
    try:
        apply_person_asset_search(page, asset_id)
        control = find_person_asset_download_control(page, asset_id)
        try:
            with page.expect_download(timeout=timeout_ms) as download_info:
                control.click()
            download = download_info.value
            suggested_filename = download.suggested_filename
            download.save_as(str(temporary))
        except CliError:
            raise
        except Exception as exc:
            raise CliError("DOWNLOAD_FAILED", "未能从人物资产库下载文件。", EXIT_DOWNLOAD) from exc
        if not temporary.is_file() or temporary.stat().st_size == 0:
            raise CliError("DOWNLOAD_EMPTY", "人物资产下载文件为空。", EXIT_DOWNLOAD)
        media_type = detect_person_asset_media_type(temporary)
        if media_type is None:
            raise CliError(
                "DOWNLOAD_UNSUPPORTED",
                "人物资产下载内容不是受支持的图片、视频、音频或 ZIP 文件。",
                EXIT_DOWNLOAD,
            )
        output = root / safe_download_filename(asset_id, suggested_filename)
        if output.exists() and force is not True:
            raise CliError(
                "OUTPUT_EXISTS",
                f"人物资产文件已存在：{output}（使用 --force 才会覆盖）",
                EXIT_DOWNLOAD,
            )
        temporary.replace(output)
        digest = file_sha256(output)
        return {
            "status": "downloaded",
            "asset_id": asset_id,
            "path": str(output),
            "filename": output.name,
            "bytes": output.stat().st_size,
            "media_type": media_type,
            "sha256": digest,
        }
    finally:
        temporary.unlink(missing_ok=True)


def command_download_person_asset(args: argparse.Namespace) -> dict[str, Any]:
    asset_id = validate_person_asset_id(args.asset_id)
    root = default_person_asset_root()
    with browser_session(Path(args.profile), headless=args.headless, timeout_ms=args.timeout_ms) as context:
        page = first_page(context)
        goto_person_asset_page(page)
        return _download_person_asset_with_page(
            page,
            asset_id=asset_id,
            root=root,
            timeout_ms=args.timeout_ms,
            force=args.force is True,
        )


def _asset_label_matches_query(label: str, query: str) -> bool:
    normalized_label = re.sub(r"\s+", "", normalized_text(label)).casefold()
    normalized_query = re.sub(r"\s+", "", normalized_text(query)).casefold()
    return bool(normalized_query and normalized_query in normalized_label)


def fetch_person_assets_for_queries(
    args: argparse.Namespace,
    queries: list[str],
) -> dict[str, Any]:
    limit = int(getattr(args, "fetch_limit", 3))
    if not 1 <= limit <= 10:
        raise CliError("INVALID_LIMIT", "fetch-limit 必须在 1 到 10 之间。", EXIT_USAGE)
    root = default_person_asset_root()
    selected: dict[str, dict[str, str]] = {}
    query_results: list[dict[str, Any]] = []
    with browser_session(Path(args.profile), headless=args.headless, timeout_ms=args.timeout_ms) as context:
        page = first_page(context)
        for query in queries:
            goto_person_asset_page(page)
            apply_person_asset_search(page, query)
            records = collect_person_assets(page, query=query, limit=MAX_PERSON_ASSET_LIMIT)
            eligible = [
                record
                for record in records
                if _asset_label_matches_query(record.get("label", ""), query)
            ]
            if not eligible and len(records) == 1:
                eligible = records
            eligible = eligible[:limit]
            for record in eligible:
                selected.setdefault(record["asset_id"], record)
            query_results.append(
                {
                    "query": query,
                    "found": len(records),
                    "selected_asset_ids": [record["asset_id"] for record in eligible],
                }
            )

        downloads = []
        for asset_id in selected:
            goto_person_asset_page(page)
            downloads.append(
                _download_person_asset_with_page(
                    page,
                    asset_id=asset_id,
                    root=root,
                    timeout_ms=args.timeout_ms,
                    force=args.force is True,
                    reuse_existing=True,
                )
            )
    return {"queries": query_results, "downloads": downloads}


def command_match_xlsx_person_assets(args: argparse.Namespace) -> dict[str, Any]:
    xlsx_path = validate_xlsx_input_path(
        args.xlsx,
        restricted=getattr(args, "restrict_xlsx_input", False) is True,
    )
    root = default_person_asset_root()

    def run_match() -> dict[str, Any]:
        try:
            return mindsync_asset_matcher.match_xlsx_to_assets(
                xlsx_path,
                asset_root=root,
                threshold=float(args.threshold),
                margin=float(args.margin),
                force=args.force is True,
            )
        except mindsync_asset_matcher.AssetMatchError as exc:
            exit_code = EXIT_USAGE if exc.code.startswith("INVALID_") else EXIT_DOWNLOAD
            raise CliError(exc.code, str(exc), exit_code) from exc

    result = run_match()
    fetch_report = None
    if args.fetch_assets is True and result["unmatched_queries"]:
        fetch_report = fetch_person_assets_for_queries(args, result["unmatched_queries"])
        result = run_match()
    result["fetch_assets"] = args.fetch_assets is True
    result["fetch_report"] = fetch_report
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = JsonArgumentParser(prog="mindsync")
    parser.add_argument("--profile", default=str(default_profile_path()), help="专用 Playwright 登录目录")
    parser.add_argument("--timeout-ms", type=int, default=20000)
    sub = parser.add_subparsers(dest="command", required=True, parser_class=JsonArgumentParser)

    login = sub.add_parser("login", help="打开浏览器并建立登录态")
    login.add_argument("--from-env", action="store_true", help="从 MINDSYNC_USERNAME/PASSWORD 读取登录信息")
    login.add_argument("--headless", action="store_true", help="后台自动登录；仅适用于 --from-env")
    login.add_argument("--wait-seconds", type=int, default=180)

    doctor = sub.add_parser("doctor", help="只读检查登录态和页面控件")
    doctor.add_argument("--headless", action="store_true", help="后台运行；遇到风控时请去掉")

    doctor_image = sub.add_parser("doctor-image", help="只读检查图片生成页面")
    doctor_image.add_argument("--headless", action="store_true", help="后台运行；遇到风控时请去掉")

    doctor_remove_subtitles = sub.add_parser(
        "doctor-remove-subtitles", help="只读检查去字幕页面"
    )
    doctor_remove_subtitles.add_argument(
        "--headless", action="store_true", help="后台运行；遇到风控时请去掉"
    )

    prepare_remove_subtitles = sub.add_parser(
        "prepare-remove-subtitles", help="本地校验去字幕视频，但不上传"
    )
    prepare_remove_subtitles.add_argument("--video", required=True)

    remove_subtitles = sub.add_parser(
        "remove-subtitles", help="上传视频并创建去字幕任务"
    )
    remove_subtitles.add_argument("--video", required=True)
    remove_subtitles.add_argument(
        "--allow-upload", action="store_true", help="明确允许上传本地视频"
    )
    remove_subtitles.add_argument(
        "--confirm", action="store_true", help="明确确认创建远端去字幕任务"
    )
    remove_subtitles.add_argument(
        "--wait-seconds", type=int, choices=range(1, 301), default=300
    )
    remove_subtitles.add_argument(
        "--headless", action="store_true", help="后台运行；遇到风控时请去掉"
    )

    status_remove_subtitles = sub.add_parser(
        "status-latest-remove-subtitles", help="查询最新去字幕任务状态"
    )
    status_remove_subtitles.add_argument("--task-id")
    status_remove_subtitles.add_argument("--result-fingerprint")
    status_remove_subtitles.add_argument(
        "--headless", action="store_true", help="后台运行；遇到风控时请去掉"
    )

    download_remove_subtitles = sub.add_parser(
        "download-latest-remove-subtitles", help="下载去字幕历史中的完成视频"
    )
    download_remove_subtitles.add_argument("--out", required=True)
    download_remove_subtitles.add_argument("--task-id")
    download_remove_subtitles.add_argument("--result-fingerprint")
    download_remove_subtitles.add_argument("--force", action="store_true")
    download_remove_subtitles.add_argument(
        "--headless", action="store_true", help="后台运行；遇到风控时请去掉"
    )

    def add_generation_options(command_parser: argparse.ArgumentParser) -> None:
        command_parser.add_argument("--prompt", required=True)
        command_parser.add_argument(
            "--asset", action="append", default=[], help="图片/视频/音频素材，可重复"
        )
        command_parser.add_argument(
            "--allow-upload",
            action="store_true",
            help="允许 prepare 将本地素材上传到页面；generate 使用 --confirm 时自动允许",
        )
        command_parser.add_argument(
            "--ratio",
            choices=["9:16", "3:4", "1:1", "4:3", "16:9", "21:9"],
            default=DEFAULT_VIDEO_RATIO,
        )
        command_parser.add_argument("--model", default=DEFAULT_MODEL)
        command_parser.add_argument("--reference-mode", default=DEFAULT_REFERENCE_MODE)
        command_parser.add_argument(
            "--resolution", choices=["480p", "720p"], default=DEFAULT_RESOLUTION
        )
        command_parser.add_argument(
            "--duration-seconds", type=int, choices=VIDEO_DURATIONS, default=DEFAULT_VIDEO_DURATION,
            help="视频时长；实际可选值由模型决定",
        )
        command_parser.add_argument(
            "--count", type=int, choices=VIDEO_COUNTS, default=DEFAULT_VIDEO_COUNT,
            help="生成视频数量，1-5 条",
        )
        command_parser.add_argument(
            "--mute", action=argparse.BooleanOptionalAction, default=None
        )
        command_parser.add_argument(
            "--headless", action="store_true", help="后台运行；遇到风控时请去掉"
        )

    prepare = sub.add_parser("prepare", help="填写并校验参数，但绝不点击发送")
    add_generation_options(prepare)
    prepare.add_argument("--preview-out", help="将填好参数的审核页面保存为 PNG")

    generate = sub.add_parser("generate", help="准备并提交视频生成任务")
    add_generation_options(generate)
    generate.add_argument("--confirm", action="store_true", help="明确确认提交并消耗额度")
    generate.add_argument("--wait-seconds", type=int, choices=range(1, 301), default=300)
    generate.add_argument(
        "--return-on-identity",
        action="store_true",
        help="确认远端任务身份后立即返回，由调用方继续轮询",
    )
    generate.add_argument(
        "--task-title",
        help="获得稳定任务 ID 后，通过网页原生三点菜单重命名该任务",
    )

    generate_batch = sub.add_parser(
        "generate-video-batch",
        help="单次上传素材后，依次提交 JSON 计划中的多个视频任务",
    )
    def add_batch_generation_options(command_parser: argparse.ArgumentParser) -> None:
        command_parser.add_argument(
            "--asset", action="append", default=[], help="图片/视频/音频素材，可重复"
        )
        command_parser.add_argument(
            "--ratio",
            choices=["9:16", "3:4", "1:1", "4:3", "16:9", "21:9"],
            default=DEFAULT_VIDEO_RATIO,
        )
        command_parser.add_argument("--model", default=DEFAULT_MODEL)
        command_parser.add_argument("--reference-mode", default=DEFAULT_REFERENCE_MODE)
        command_parser.add_argument(
            "--resolution", choices=["480p", "720p"], default=DEFAULT_RESOLUTION
        )
        command_parser.add_argument(
            "--count", type=int, choices=VIDEO_COUNTS, default=DEFAULT_VIDEO_COUNT,
            help="每条默认生成数量，计划条目可单独覆盖",
        )
        command_parser.add_argument("--mute", action=argparse.BooleanOptionalAction, default=None)
        command_parser.add_argument("--headless", action="store_true", help="后台运行；遇到风控时请去掉")

    add_batch_generation_options(generate_batch)
    generate_batch.add_argument("--batch-file", required=True, help="JSON 数组，每条包含 prompt 和 duration_seconds")
    generate_batch.add_argument(
        "--preview-out",
        help="第一条任务填好且点击发送前，将审核页面保存为 PNG",
    )
    generate_batch.add_argument("--confirm", action="store_true", help="明确确认提交整批任务并消耗额度")
    generate_batch.add_argument(
        "--wait-seconds",
        type=int,
        choices=range(1, 301),
        default=15,
        help="每条提交后等待网页给出可追踪任务身份的最长秒数",
    )

    download = sub.add_parser("download-latest", help="下载历史记录中的最新成片")
    download.add_argument("--out", required=True)
    download.add_argument("--task-id", help="指定 MindSync 远端任务 ID，避免下载错历史任务")
    download.add_argument("--result-fingerprint", help="按唯一结果卡片指纹精确下载")
    download.add_argument("--force", action="store_true")
    download.add_argument("--headless", action="store_true", help="后台运行；遇到风控时请去掉")

    def add_image_generation_options(command_parser: argparse.ArgumentParser) -> None:
        command_parser.add_argument("--prompt", required=True)
        command_parser.add_argument(
            "--asset", action="append", default=[], help="图片或视频参考素材，可重复"
        )
        command_parser.add_argument(
            "--allow-upload",
            action="store_true",
            help="允许 prepare-image 将本地素材上传；generate-image 使用 --confirm 时自动允许",
        )
        command_parser.add_argument("--model", default=DEFAULT_IMAGE_MODEL)
        command_parser.add_argument(
            "--ratio", choices=IMAGE_RATIOS, default=DEFAULT_IMAGE_RATIO
        )
        command_parser.add_argument(
            "--resolution", choices=IMAGE_RESOLUTIONS, default=DEFAULT_IMAGE_RESOLUTION
        )
        command_parser.add_argument(
            "--count", type=int, choices=IMAGE_COUNTS, default=DEFAULT_IMAGE_COUNT,
            help="生成图片数量，1-10 张",
        )
        command_parser.add_argument(
            "--headless", action="store_true", help="后台运行；遇到风控时请去掉"
        )

    prepare_image = sub.add_parser(
        "prepare-image", help="填写并校验图片参数，但绝不点击发送"
    )
    add_image_generation_options(prepare_image)

    generate_image = sub.add_parser("generate-image", help="准备并提交图片生成任务")
    add_image_generation_options(generate_image)
    generate_image.add_argument("--confirm", action="store_true", help="明确确认提交并消耗额度")
    generate_image.add_argument("--wait-seconds", type=int, choices=range(1, 301), default=300)
    generate_image.add_argument(
        "--return-on-identity",
        action="store_true",
        help="确认远端任务身份后立即返回，由调用方继续轮询",
    )

    download_image = sub.add_parser(
        "download-latest-image", help="下载历史记录中的最新图片"
    )
    download_image.add_argument("--out", required=True)
    download_image.add_argument("--task-id", help="指定 MindSync 远端任务 ID，避免下载错历史任务")
    download_image.add_argument("--force", action="store_true")
    download_image.add_argument("--headless", action="store_true", help="后台运行；遇到风控时请去掉")

    status = sub.add_parser("status-latest", help="查询最新视频任务状态")
    status.add_argument("--task-id", help="指定 MindSync 远端任务 ID")
    status.add_argument("--result-fingerprint", help="按唯一结果卡片指纹精确查询")
    status.add_argument("--headless", action="store_true", help="后台运行；遇到风控时请去掉")

    history_snapshot = sub.add_parser(
        "history-snapshot", help="只读获取最近视频任务状态快照"
    )
    history_snapshot.add_argument("--limit", type=int, choices=range(1, 101), default=30)
    history_snapshot.add_argument(
        "--headless", action="store_true", help="后台运行；遇到风控时请去掉"
    )

    status_image = sub.add_parser("status-latest-image", help="查询最新图片任务状态")
    status_image.add_argument("--task-id", help="指定 MindSync 远端任务 ID")
    status_image.add_argument("--headless", action="store_true", help="后台运行；遇到风控时请去掉")

    person_assets = sub.add_parser("assets-list", help="只读列出 MindSync 人物资产库")
    person_assets.add_argument("--query", default="", help="按人物名称或 asset ID 筛选")
    person_assets.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_PERSON_ASSET_LIMIT,
        help=f"最多返回数量，1-{MAX_PERSON_ASSET_LIMIT}",
    )
    person_assets.add_argument("--headless", action="store_true", help="后台运行；遇到风控时请去掉")

    download_person_asset = sub.add_parser(
        "asset-download", help="按 asset ID 下载人物资产到受限素材目录"
    )
    download_person_asset.add_argument("--asset-id", required=True)
    download_person_asset.add_argument("--force", action="store_true")
    download_person_asset.add_argument("--headless", action="store_true", help="后台运行；遇到风控时请去掉")

    benchmark_recent = sub.add_parser(
        "benchmark-recent",
        help="下载最近已完成的视频和图片并记录速度指标",
    )
    benchmark_recent.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_BENCHMARK_LIMIT,
        help=f"每种类型下载数量，1-{MAX_BENCHMARK_LIMIT}，默认 {DEFAULT_BENCHMARK_LIMIT}",
    )
    benchmark_recent.add_argument("--headless", action="store_true", help="后台运行；遇到风控时请去掉")

    match_xlsx = sub.add_parser(
        "match-xlsx-assets",
        help="从 XLSX 嵌入水印图匹配人物资产库中的无水印图片",
    )
    match_xlsx.add_argument("--xlsx", required=True, help="输入 .xlsx 文件")
    match_xlsx.add_argument(
        "--threshold",
        type=float,
        default=mindsync_asset_matcher.DEFAULT_MATCH_THRESHOLD,
        help="自动接受的相似度阈值，默认 0.86",
    )
    match_xlsx.add_argument(
        "--margin",
        type=float,
        default=mindsync_asset_matcher.DEFAULT_MATCH_MARGIN,
        help="最佳候选领先第二候选的最小差距，默认 0.035",
    )
    match_xlsx.add_argument(
        "--fetch-assets",
        action="store_true",
        help="对未匹配人物按工作表名称从 MindSync 人物资产库下载候选后再匹配",
    )
    match_xlsx.add_argument(
        "--fetch-limit",
        type=int,
        default=3,
        help="每个人物最多下载候选资产数量，1-10",
    )
    match_xlsx.add_argument("--force", action="store_true", help="允许覆盖同名匹配结果")
    match_xlsx.add_argument("--headless", action="store_true", help="后台运行；遇到风控时请去掉")

    # Accept runtime options after the subcommand as well as before it.  The
    # subparser defaults are suppressed so they do not overwrite top-level
    # values when the options are omitted.
    command_parsers = (
        login, doctor, doctor_image, doctor_remove_subtitles,
        prepare_remove_subtitles, remove_subtitles, status_remove_subtitles,
        download_remove_subtitles, prepare, generate, generate_batch, download,
        prepare_image, generate_image, download_image, status, history_snapshot, status_image,
        person_assets, download_person_asset, benchmark_recent, match_xlsx,
    )
    for command_parser in command_parsers:
        command_parser.add_argument("--profile", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        command_parser.add_argument("--timeout-ms", type=int, default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        if args.command == "login":
            result = command_login(args)
        elif args.command == "doctor":
            result = command_doctor(args)
        elif args.command == "doctor-image":
            result = command_doctor_image(args)
        elif args.command == "doctor-remove-subtitles":
            result = command_doctor_remove_subtitles(args)
        elif args.command == "prepare-remove-subtitles":
            result = command_prepare_remove_subtitles(args)
        elif args.command == "remove-subtitles":
            result = command_remove_subtitles(args)
        elif args.command == "status-latest-remove-subtitles":
            result = command_status_latest_remove_subtitles(args)
        elif args.command == "download-latest-remove-subtitles":
            result = command_download_latest_remove_subtitles(args)
        elif args.command == "prepare":
            result = command_prepare(args)
        elif args.command == "generate":
            result = command_generate(args)
        elif args.command == "generate-video-batch":
            result = command_generate_video_batch(args)
        elif args.command == "download-latest":
            result = command_download_latest(args)
        elif args.command == "prepare-image":
            result = command_prepare_image(args)
        elif args.command == "generate-image":
            result = command_generate_image(args)
        elif args.command == "download-latest-image":
            result = command_download_latest_image(args)
        elif args.command == "status-latest":
            result = command_status_latest(args)
        elif args.command == "history-snapshot":
            result = command_history_snapshot(args)
        elif args.command == "status-latest-image":
            result = command_status_latest_image(args)
        elif args.command == "assets-list":
            result = command_list_person_assets(args)
        elif args.command == "asset-download":
            result = command_download_person_asset(args)
        elif args.command == "benchmark-recent":
            result = command_benchmark_recent(args)
        elif args.command == "match-xlsx-assets":
            result = command_match_xlsx_person_assets(args)
        else:  # pragma: no cover
            raise CliError("USAGE", "未知命令。", EXIT_USAGE)
        emit({"schema": 1, "ok": True, **result})
        return 0
    except CliError as exc:
        error: dict[str, Any] = {"code": exc.code, "message": str(exc)}
        if exc.details:
            error["details"] = exc.details
        emit({"schema": 1, "ok": False, "error": error})
        return exc.exit_code
    except KeyboardInterrupt:
        emit({"schema": 1, "ok": False, "error": {"code": "INTERRUPTED", "message": "已中断。"}})
        return EXIT_USAGE
    except Exception as exc:  # pragma: no cover - defensive boundary
        emit({"schema": 1, "ok": False, "error": {"code": "UNEXPECTED", "message": "命令执行失败。"}})
        return EXIT_PAGE


if __name__ == "__main__":
    raise SystemExit(main())

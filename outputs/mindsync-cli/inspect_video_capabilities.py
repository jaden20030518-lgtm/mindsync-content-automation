#!/usr/bin/env python3
"""Read model-specific MindSync video options without submitting a task."""

from __future__ import annotations

import json
import os
from pathlib import Path

import mindsync_cli


VIDEO_MODELS = [
    "Seedance 2.0 Fast",
    "Seedance 2.5 支持全能参考 / 首尾帧 new",
    "Seedance 2.0 Fast 支持全能参考 / 首尾帧",
    "Seedance 2.0 Mini 支持全能参考 / 首尾帧",
    "Seedance 2.0 支持全能参考 / 首尾帧",
    "Seedance-1.5-Pro 仅支持首尾帧",
    "Sora-2 仅支持首尾帧",
    "Veo-3.1 仅支持首尾帧",
    "Wan2.6-I2V 仅支持首尾帧",
    "可灵 V3 仅支持首尾帧",
    "可灵 V3 全能版 支持全能参考 / 首尾帧",
    "Gemini-Omni 支持文生 / 图生 / 视频编辑",
    "HappyHorse 支持图片 / 视频参考",
]


def visible_text(page: object, role: str) -> list[str]:
    locator = page.get_by_role(role)  # type: ignore[attr-defined]
    values: list[str] = []
    for item in mindsync_cli.visible_items(locator):
        text = " ".join(item.inner_text().split()).strip()
        if text and text not in values:
            values.append(text)
    return values


def main() -> None:
    profile = Path(os.environ.get("MINDSYNC_PROFILE", "~/.mindsync-profile")).expanduser()
    results: list[dict[str, object]] = []
    with mindsync_cli.browser_session(profile, headless=True, timeout_ms=20_000) as context:
        page = mindsync_cli.first_page(context)
        for model in VIDEO_MODELS:
            mindsync_cli.goto_video_page(page)
            try:
                mindsync_cli.set_menu_option(page, "模型选择", model)
                error = None
            except mindsync_cli.CliError as exc:
                error = {"code": exc.code, "message": str(exc)}
            if error is not None:
                model_button = mindsync_cli.unique_visible(
                    page.get_by_role("button", name="模型选择", exact=True),
                    "找不到唯一的模型选择控件。",
                )
                if not any(mindsync_cli.visible_items(page.get_by_role(role)) for role in ("option", "menuitem")):
                    model_button.click()
                page.wait_for_timeout(200)
                results.append({
                    "requested_model": model,
                    "error": error,
                    "model_options": {
                        "option": visible_text(page, "option"),
                        "menuitem": visible_text(page, "menuitem"),
                        "button": visible_text(page, "button"),
                    },
                })
                continue
            opener = mindsync_cli.unique_visible(
                page.get_by_role("button", name="打开更多参数设置", exact=True),
                "找不到唯一的高级参数控件。",
            )
            opener.click()
            page.wait_for_timeout(200)
            results.append({
                "requested_model": model,
                "error": None,
                "settings": mindsync_cli.current_settings(page),
                "capability_options": {
                    "option": visible_text(page, "option"),
                    "menuitem": visible_text(page, "menuitem"),
                },
            })
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

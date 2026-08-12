#!/usr/bin/env python3
"""Print the visible video model menu; this never clicks generation."""

from __future__ import annotations

import json
import os
from pathlib import Path

import mindsync_cli


def main() -> None:
    mindsync_cli.READY_TIMEOUT_SECONDS = 45
    profile = Path(os.environ.get("MINDSYNC_PROFILE", "~/.mindsync-profile")).expanduser()
    with mindsync_cli.browser_session(profile, headless=True, timeout_ms=20_000) as context:
        page = mindsync_cli.first_page(context)
        mindsync_cli.goto_video_page(page)
        button = mindsync_cli.unique_visible(
            page.get_by_role("button", name="模型选择", exact=True),
            "找不到唯一的模型选择控件。",
        )
        button.click()
        page.wait_for_timeout(250)
        values = []
        for role in ("option", "menuitem", "button"):
            items = []
            for item in mindsync_cli.visible_items(page.get_by_role(role)):
                text = " ".join(item.inner_text().split()).strip()
                if text and text not in items:
                    items.append(text)
            values.append({"role": role, "items": items})
        print(json.dumps(values, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

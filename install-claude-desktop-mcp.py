#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import shutil
import stat
from datetime import datetime
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parent
LAUNCHER = PROJECT_ROOT / "outputs" / "mindsync-cli" / "mindsync-mcp-keychain"
MINDSYNC_USERNAME = os.environ.get("MINDSYNC_USERNAME", "").strip()
CONFIG = (
    Path.home()
    / "Library"
    / "Application Support"
    / "Claude"
    / "claude_desktop_config.json"
)


def main() -> None:
    if not MINDSYNC_USERNAME:
        raise SystemExit(
            "MINDSYNC_USERNAME is required. Set it in the environment; it is never stored in this repository."
        )
    if not LAUNCHER.is_file():
        raise SystemExit(f"MCP launcher not found: {LAUNCHER}")

    config: dict[str, object] = {}
    if CONFIG.exists():
        try:
            loaded = json.loads(CONFIG.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SystemExit(f"Cannot read Claude Desktop config: {exc}") from exc
        if not isinstance(loaded, dict):
            raise SystemExit("Claude Desktop config must contain a JSON object.")
        config = loaded

    servers = config.get("mcpServers")
    if servers is None:
        servers = {}
        config["mcpServers"] = servers
    if not isinstance(servers, dict):
        raise SystemExit("Claude Desktop mcpServers setting must be a JSON object.")

    servers["mindsync"] = {
        "command": str(LAUNCHER),
        "args": [],
        "env": {"MINDSYNC_USERNAME": MINDSYNC_USERNAME},
    }

    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    if CONFIG.exists():
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = CONFIG.with_name(f"claude_desktop_config.json.backup-{timestamp}")
        shutil.copy2(CONFIG, backup)
        print(f"Backup: {backup}")

    temporary = CONFIG.with_name(f".{CONFIG.name}.tmp-{os.getpid()}")
    temporary.write_text(
        json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temporary.chmod(stat.S_IRUSR | stat.S_IWUSR)
    os.replace(temporary, CONFIG)
    print(f"Installed MindSync MCP: {CONFIG}")
    print("Completely quit and reopen Claude Desktop to load the server.")


if __name__ == "__main__":
    main()

# MindSync 内容生产自动化系统

这是一个面向单个 MindSync 账号的本地内容生产工作台。它通过 Playwright 驱动 MindSync 网页，在没有公开 API 的情况下提供图片、视频和去字幕 CLI，并通过 MCP、FastAPI Bridge 和 n8n 本地画布串成可审核的自动化流程。

## 能力概览

- MindSync 图片、视频、去字幕任务：模型、比例、分辨率和视频时长按网页能力校验。
- MCP：供 Codex、Claude Desktop 或其他 MCP 客户端调用。
- Bridge：`127.0.0.1:8787`，单账号任务串行、幂等、状态追踪和结果下载。
- n8n 画布：`127.0.0.1:5678`，提供 Form/Webhook 入口、模型能力联动、轮询和审核边界。
- 飞书只读提取：Sheets、Docs、Wiki 链接解析为结构化脚本计划，未配置凭据时不会创建付费任务。
- 人物资产库和 XLSX 水印图匹配：只读取或下载已有资产，不触发生成任务。
- 自动交付：生成视频下载后保存、命名并导入当前打开的剪映草稿媒体库（macOS）。

核心实现位于 [`outputs/mindsync-cli`](outputs/mindsync-cli)，本地画布位于 [`work/mindsync-canvas`](work/mindsync-canvas)。面向 HR 的离线展示页在 [`deliverables/hr-demo-mindsync-workflow`](deliverables/hr-demo-mindsync-workflow)。

## 安全边界

本仓库不包含账号密码、Cookie、浏览器 profile、飞书密钥、真实素材、生成结果、任务数据库、日志、Node/Python 运行环境或缓存。密码只应写入 macOS 登录钥匙串；登录后的 `~/.mindsync-profile` 只保留在本机。

复制示例配置后填写自己的用户名：

```bash
cp .mcp.json.example .mcp.json
export MINDSYNC_USERNAME="your-mindsync-username"
./setup-mindsync-keychain.sh
```

不要把密码放进命令行参数、工作流 JSON 或 Git。若账号曾在聊天、日志或截图中泄露，应先修改密码。

## 安装 CLI/MCP

需要 Python 3.10+、macOS Chromium/Playwright 环境。Apple Silicon 建议使用 ARM64 Python 和 Node.js LTS。

```bash
cd outputs/mindsync-cli
python3 -m venv .venv
.venv/bin/python -m pip install -e .
.venv/bin/python -m playwright install chromium
MINDSYNC_USERNAME="your-mindsync-username" .venv/bin/mindsync login
.venv/bin/mindsync doctor
```

CLI 可独立运行；提交生成任务必须显式加 `--confirm`，素材上传还必须满足 `--allow-upload`。MCP 启动器从钥匙串读取密码，不把密码传给客户端。

Claude Desktop 安装：

```bash
MINDSYNC_USERNAME="your-mindsync-username" ./install-claude-desktop-mcp.py
```

Codex 使用 `.mcp.json`（或把同样的 `mcp_servers` 配置放入用户配置），路径应改为本机绝对路径。

## 启动本地画布

先安装 Node.js LTS 和 n8n，之后启动 Bridge、自动交付服务和 n8n：

```bash
cd work/mindsync-canvas
./n8n/install-node.sh
./n8n/install-n8n.sh
./start-all.sh
```

访问 `http://127.0.0.1:5678` 导入并激活 `n8n/workflows/mindsync-local-canvas.json`。服务只监听回环地址，不暴露到局域网或公网。Bridge 健康检查：

```bash
curl http://127.0.0.1:8787/health
curl http://127.0.0.1:8790/health
```

如需飞书提取，只在启动 Bridge 的终端设置 `FEISHU_APP_ID` 和 `FEISHU_APP_SECRET`；应用必须拥有目标文档的官方 OpenAPI 读取权限。飞书分支只做提取和审核，不会自动提交 MindSync 付费任务。

## 测试

```bash
outputs/mindsync-cli/.venv/bin/python -m pytest -q outputs/mindsync-cli/tests
```

测试覆盖 CLI、MCP、Bridge 队列与 API、飞书提取、资产匹配和交付服务。真实网页生成需要另行确认，测试本身不应消耗额度。

## 目录与提交策略

`work/mindsync-canvas/input/` 是受控素材入口；`outputs/mindsync-assets/`、`outputs/mindsync-canvas/` 和 `outputs/mindsync-delivery/` 是本机数据目录。它们都被 `.gitignore` 排除。n8n 只提交 `package.json`、`package-lock.json`、启动脚本和工作流 JSON，克隆后重新安装依赖即可。

HR 演示包是离线静态页面，不包含真实账号或媒体。需要继续开发时，先读 [`work/mindsync-canvas/CONTEXT.md`](work/mindsync-canvas/CONTEXT.md) 和 CLI README，再从只读 `doctor` 检查开始。

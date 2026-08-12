# MindSync 本地画布

这个目录只在本机运行：Bridge 监听 `127.0.0.1:8787`，自动交付服务监听 `127.0.0.1:8790`，n8n 监听 `127.0.0.1:5678`。所有网页操作通过 `outputs/mindsync-cli` 的单一登录 profile 串行执行。

当前工作流上下文和更新约定见 [`CONTEXT.md`](CONTEXT.md)。

## 目录约定

- `input/`：手动放入图片、视频和音频素材。工作流中可填写相对此目录的路径。
- `../outputs/mindsync-assets/`：此前从人像资产库下载的素材，也可以填写绝对路径。
- `../outputs/mindsync-canvas/`：Bridge 保存生成结果。
- `../outputs/mindsync-delivery/`：交付服务保存准备导入剪映的视频副本。
- `state/`：本地队列、n8n 数据和日志；其中可能包含任务提示词，不应上传或提交到 Git。

## 启动

先运行 `n8n/install-node.sh`，再执行 `n8n/install-n8n.sh`。完成后用下面的脚本启动三个本地服务：

```bash
./start-all.sh
```

打开 `http://127.0.0.1:5678`，完成 n8n 本地管理员初始化后，导入 `n8n/workflows/mindsync-local-canvas.json`。本次安装已导入该工作流；以后若更新 JSON，可重新执行 `n8n/import-workflow.sh`，脚本会在导入后发布当前版本。

Bridge 首次使用前，需要通过现有 CLI 手动完成一次登录。登录会打开独立 Chromium 窗口；如出现验证码或 CAPTCHA，请在窗口内手动完成：

```bash
../../outputs/mindsync-cli/.venv/bin/mindsync login
```

启动后可先只读检查：

```bash
curl http://127.0.0.1:8787/health
curl http://127.0.0.1:8790/health
../../outputs/mindsync-cli/.venv/bin/mindsync doctor
```

## 自动下载、提醒和剪映导入

交付服务覆盖两类视频任务：MCP、n8n 或 Bridge 创建的任务直接从 Bridge 完成记录发现；夸克中手动创建的任务由“MindSync 本地自动交付”篡改猴脚本发现。在夸克打开 `http://127.0.0.1:8790/mindsync-delivery.user.js` 即可进入安装页。

脚本首次运行会把当前 MindSync 历史设为基线，不会重新下载旧任务。之后新卡片从处理中变为已完成时，脚本只点击该卡片的下载按钮并尝试把本地事件发给 `8790`；它不读取密码、Cookie 或浏览器会话内容。即使夸克拦截了本地事件，服务也会以交付令牌创建时间为起点，独立扫描 `~/Downloads/Quark_Download` 中的新 MindSync 文件。视频会复制到 `outputs/mindsync-delivery/`，按 SHA-256 去重，并发送 macOS 完成提醒。

新下载的视频副本按 `MMDD_IP角色_口播N.扩展名` 命名，例如 `0812_李诞_口播1.mp4`、`0812_李诞_口播2.mp4`。n8n 视频表单和本机 Webhook 应显式传 `ip_role`；同一日期和角色自动递增，绝不覆盖已有文件。夸克手动任务可在提示词或卡片文本中写 `IP角色：李诞` 来带入角色；没有明确角色时命名为 `MMDD_未识别IP_口播N`，不会猜测人物身份。夸克原始下载文件保持不动，命名后的副本才会被导入剪映。

交付服务默认使用极速模式：macOS 文件事件会在新下载落盘后立即唤醒处理，Bridge 兜底轮询间隔为 0.5 秒，并立即打开剪映导入窗口。若需要避免工作时抢占剪映，可在启动前设置 `MINDSYNC_IMPORT_IDLE_SECONDS=12` 切回安全等待模式。

极速模式只会立即执行第一次剪映导入。若导入窗口未打开，任务会分别等待 30 秒和 120 秒再试，连续 3 次失败后停止，不会循环抢占前台。同一批成功任务会在一次前台会话中连续导入。

剪映专业版必须已经打开到一个草稿编辑器。极速模式会立即使用剪映的 `Command+I` 导入命令把视频加入当前草稿媒体库，不拖入时间线；安全模式才会等待键鼠空闲。文件选择窗口关闭后，服务还会在当前锁定草稿中确认视频记录，找不到时不会误报完成，也不会自动重试，以免媒体库出现重复项。剪映未打开、没有草稿或辅助功能权限尚未授予时，任务保留在队列中。

交付状态可只读查看：

```bash
curl http://127.0.0.1:8790/v1/deliveries
```

## Webhook

导入并激活工作流后，有两个仅本机入口：

- 表单：`http://127.0.0.1:5678/form/mindsync/form`
- Webhook：`http://127.0.0.1:5678/webhook/mindsync/generate`

Webhook 请求必须带 JSON 布尔值 `confirm: true`（字符串 `"true"` 不接受），否则工作流会在提交到 Bridge 前停止。

### 单会话批量视频

表单首屏的 `video_batch` 入口会先按所选模型显示对应的比例、分辨率和每个分段的可用时长。每个有提示词的分段会成为一个子任务；第 1 段上传参考素材，后续分段在同一个浏览器会话中复用素材，只替换提示词、时长和数量。流程先写入 Bridge 的 `review_required` 计划，展示批次 ID、素材顺序、每段时长和提示词摘要，再打开第二页要求单独勾选付费确认；未确认不会上传或提交。

批量 Webhook 使用两阶段请求。第一阶段只创建审核计划：

```json
{
  "kind": "video_batch",
  "action": "prepare",
  "idempotency_key": "script-20260812-001",
  "ip_role": "李诞",
  "assets": ["/absolute/path/to/图片1.png", "/absolute/path/to/视频1.mp4", "/absolute/path/to/音频1.mp3"],
  "asset_strategy": "manual",
  "model": "Seedance 2.0 Mini 支持全能参考 / 首尾帧",
  "reference_mode": "全能参考",
  "ratio": "9:16",
  "resolution": "720p",
  "items": [
    {"name": "第一段", "prompt": "完整提示词 1", "duration_seconds": 4, "count": 1},
    {"name": "第二段", "prompt": "完整提示词 2", "duration_seconds": 4, "count": 1}
  ]
}
```

Bridge 返回 `review_required` 的 `batch_id` 后，必须由人工审核，再单独提交：

```json
{"kind":"video_batch","action":"submit","batch_id":"<batch_id>","confirm":true}
```

提交接口只做异步受理并立即返回 `submitting`，不会让 n8n 或 MCP 一直占着 HTTP 连接等待整批网页点击完成。同一 `batch_id` 的网络重放只返回当前状态，不会启动第二次浏览器会话。随后每 5 秒查询 `GET /v1/batches/<batch_id>`。`submitting`、`processing` 会继续等待，`completed` 返回每个子任务的下载链接和本地路径；`submission_unknown`、`auth_required`、`page_drift` 或 `failed` 立即终止，不自动重试。`idempotency_key` 必须在同一审核计划的网络重试中保持不变，避免重复创建付费批次。

表单首屏可选 `video`、`image`、`subtitle_removal` 或 `feishu_extract`。图片和视频继续进入模型页及该模型专属的能力参数页；去字幕会跳过模型、比例、分辨率和时长选项，直接要求一个本地视频路径和明确确认。视频参数页必须填写 `IP 角色`，用于成片命名；图片任务不需要该字段。生成参数页接受模糊需求，工作流会补齐主体清晰、构图、光线、稳定性等提示词约束；比例、分辨率、数量和视频时长均为下拉选项，不能自由填写。素材策略可选自动、手动或不使用；自动模式只在允许目录内按需求匹配最近素材。参考模式可选自动、全能参考或首尾帧；自动模式会根据模型标签、需求词和素材情况选择。每个模型有独立的能力节点，后续同步网页能力时只需更新对应节点。视频时长下拉按所选模型读取，不再统一显示 `4–15` 秒；Webhook、Bridge 和 CLI 会再次校验模型与时长组合。选择“使用默认模型”会交由 CLI 按任务类型使用默认模型。

### 飞书链接提取与审核

`feishu_extract` 是独立的只读分支：输入飞书 Sheets、文档或 Wiki 链接后，Bridge 从飞书官方 OpenAPI 提取结构化脚本计划，保存到 `state/feishu-extracts/`，并在 n8n 输出标题、可用行数、缺失字段和审核文件路径。它不会上传素材、创建 MindSync 任务或消耗额度，也不会接入“提交到 MindSync Bridge”节点。

先在飞书开放平台创建内部应用，给应用授予读取云文档/电子表格所需权限，并把目标文件分享给应用或授予应用访问范围。只在启动 Bridge 的终端设置凭据，不能写入 n8n 工作流 JSON、源码或交接包：

```bash
export FEISHU_APP_ID="cli_xxx"
export FEISHU_APP_SECRET="your-app-secret"
./start-bridge.sh
```

也可由本机脚本直接调用：

```bash
curl -X POST http://127.0.0.1:8787/v1/feishu/extract \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://example.feishu.cn/sheets/your_token","sheet_name":"杨雪","max_rows":300}'
```

支持 `/sheets/`、`/docx/`、`/docs/` 和 `/wiki/` 链接。表格列名会按 `IP角色`、`产品`、`汇总文案/口播文案/脚本`、`素材/参考`、`模型`、`比例`、`分辨率`、`时长` 等别名映射。提取后先审核 JSON 中每行的 `script`、`ip_role`、素材提示和警告；批量生成必须在后续独立的审核通过步骤中明确发起，当前版本绝不自动提交。

未配置应用会返回 `FEISHU_AUTH_REQUIRED`；应用没有文档访问权会返回 `FEISHU_PERMISSION_DENIED`。公开网页链接不等于 OpenAPI 应用可以读取，不能依赖浏览器 HTML 或 Cookie 抓取表格数据。

模型列表使用当前账号页面读取到的可用模型：

- 视频：`Seedance 2.0 Fast`、`Seedance 2.5 支持全能参考 / 首尾帧 new`、`Seedance 2.0 Fast 支持全能参考 / 首尾帧`、`Seedance 2.0 Mini 支持全能参考 / 首尾帧`、`Seedance 2.0 支持全能参考 / 首尾帧`、`Seedance-1.5-Pro 仅支持首尾帧`、`Sora-2 仅支持首尾帧`、`Veo-3.1 仅支持首尾帧`、`Wan2.6-I2V 仅支持首尾帧`、`可灵 V3 仅支持首尾帧`、`可灵 V3 全能版 支持全能参考 / 首尾帧`、`Gemini-Omni 支持文生 / 图生 / 视频编辑`、`HappyHorse 支持图片 / 视频参考`
- 图片：`Doubao-Seedream-5.0-Pro`、`gpt-image-2 图片生成`、`Doubao-Seedream-5.0-Pro 默认通道 new`、`Qwen-Image-3.0 图片生成`、`Qwen-Image-3.0-Pro 图片生成`、`Nano-Banana 图片生成`、`Nano-Banana-Pro 图片生成`、`Nano-Banana-2 图片生成`、`可灵 V3 图片生成`、`可灵 V3 全能版 图片生成`

选择“使用默认模型”时使用 CLI 按任务类型选择的默认模型。当前已验证的网页选项是：视频比例 `9:16`、`3:4`、`1:1`、`4:3`、`16:9`、`21:9`，视频分辨率 `480p`、`720p`；图片比例 `1:1`、`3:4`、`4:3`、`16:9`、`9:16`、`2:3`、`3:2`、`21:9`，图片分辨率 `2K`、`3K`。没有把未经页面确认的 `1080p` 写入表单。模型清单和能力节点是导入时的快照；MindSync 页面新增模型或某模型能力变化后，先做只读检查，再运行 `n8n/workflows/build-workflow.mjs` 并重新导入工作流即可更新。

网页只读检查确认的视频时长能力：Seedance 2.5 为 `4–30` 秒；Seedance 2.0 Fast、Seedance 2.0 Mini、Seedance 2.0 和 HappyHorse 为 `4–15` 秒；Seedance 1.5 Pro 为 `4–12` 秒；Sora-2 仅 `4/8/12` 秒；Veo-3.1 仅 `4/6/8` 秒；Wan2.6-I2V 为 `2–15` 秒；可灵 V3 两个版本为 `3–15` 秒；Gemini-Omni 为 `3–10` 秒。

```json
{
  "kind": "video",
  "ip_role": "李诞",
  "request": "口播角色在雨后街道向镜头走来，保持角色外观一致",
  "asset_strategy": "auto",
  "reference_mode": "自动选择",
  "confirm": true,
  "assets": [],
  "model": "Seedance 2.0 Mini 支持全能参考 / 首尾帧",
  "duration_seconds": 4,
  "resolution": "720p"
}
```

去字幕 Webhook 示例：

```json
{
  "kind": "subtitle_removal",
  "assets": [
    "/absolute/path/to/work/mindsync-canvas/input/clip.mp4"
  ],
  "confirm": true
}
```

去字幕只接受一个位于 `input/` 或 `outputs/mindsync-assets/` 允许目录内的 MP4/MOV，最大 500MB、最长 30 秒。Bridge 会将其作为严格串行任务处理，结果保存到 `outputs/mindsync-canvas/`。表单中的确认项与 Webhook 的 JSON 布尔值 `confirm: true` 都是必需的；不会接收模型、比例、分辨率、数量或生成时长参数。

提交会消耗 MindSync 账号额度。Bridge 对单账号严格串行；提交状态未知时会停止并标记任务，不会自动重试。

Bridge 默认在后台模式运行，首次登录或遇到风控时可临时执行 `MINDSYNC_HEADLESS=0 ./start-bridge.sh`。`/health` 会返回当前 Bridge/CLI 版本、后台模式和轮询间隔，便于确认重启后是否加载了新版。状态查询采用 `3s → 6s → 12s → 15s` 的自适应间隔，n8n 每 5 秒读取一次本地 Bridge 状态。MindSync 不返回任务 ID 时，Bridge 只在最新卡片稳定指纹与提交记录完全一致时继续下载；不一致仍会终止且绝不重新提交。

CLI/MCP 的 `asset-download` / `download_person_asset` 会把人物资产保存到 `outputs/mindsync-assets/`；现有 Bridge 和 n8n 自动素材策略会直接读取该目录，因此第一版人物资产下载不需要修改画布。CLI、MCP 和 Bridge 共享 profile 跨进程锁，不会同时启动两个 MindSync 浏览器操作。

### XLSX 水印图匹配

CLI 的 `match-xlsx-assets` 和 MCP 的 `match_xlsx_person_assets` 可以把口播工作簿中嵌入的水印人物图，与 `outputs/mindsync-assets/` 下的图片或 ZIP 资产包做感知相似度匹配。高置信度结果写入 `xlsx-matches/`，低置信度只返回候选；MCP 读取的 XLSX 必须先放入 `work/mindsync-canvas/input/`。该流程不创建视频或图片生成任务，`fetch_assets=true` 仅表示按工作表人物名下载已有资产候选。

CLI 的 `benchmark-recent` / MCP 的 `benchmark_recent_downloads` 会在单个浏览器会话中下载最近已完成的视频和图片，用于区分页面加载、下载就绪和写盘耗时；不会创建生成任务。

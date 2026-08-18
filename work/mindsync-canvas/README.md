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

如果只需要 MindSync 视频生成完成后立即发送 macOS 通知，不允许服务操作剪映，启动：

```bash
./start-notifier.sh
```

提醒覆盖 Bridge/MCP/n8n 任务和网页手动任务。服务每 10 秒通过独立登录 profile 只读检查账号最近视频历史，因此夸克不需要停留在 MindSync 页面；任务从生成中变为已完成或失败时发送一次 macOS 通知。首次启动只建立基线，重启不会重放历史提醒；Bridge 正在占用唯一账号时，本轮账号检查会立即跳过并在下一轮继续。

交付服务覆盖两类视频任务：MCP、n8n 或 Bridge 创建的任务直接从 Bridge 完成记录发现；夸克中手动创建的任务由“MindSync 本地自动交付”篡改猴脚本发现。在夸克打开 `http://127.0.0.1:8790/mindsync-delivery.user.js` 即可进入安装页。

账号级监听只负责状态提醒，不会点击下载。若还需要让夸克网页任务自动下载，则保持 MindSync 页面打开，由用户脚本在新卡片完成时点击该卡片自己的下载按钮并尝试把本地事件发给 `8790`；下载文件以任务标题命名，多结果依次追加 `_结果2`、`_结果3`，非法文件名字符自动替换为下划线。脚本不读取密码、Cookie 或浏览器会话内容。即使夸克拦截了本地事件，服务也会以交付令牌创建时间为起点，独立扫描 `~/Downloads/Quark_Download` 中的新 MindSync 文件。视频会复制到 `outputs/mindsync-delivery/` 并按 SHA-256 去重。

Bridge 创建的视频任务会按 `品牌_IP角色_口播编号_段落序号_生成次数_时长s` 生成规范标题，例如 `燕之坊_李诞_口播1_1_1_12s`。CLI 获得稳定远端任务 ID，或连续两次确认同一唯一卡片指纹后，会打开该卡片最右侧的 MindSync 原生三点菜单，选择“重命名”并确认；不会向网页注入重复的改名按钮。改名后会从同一张卡片重新计算指纹，保证中台不再暴露任务 ID 时仍能继续查询和下载。若原生菜单结构发生变化，任务仍保持已提交状态并记录改名失败，不会重试付费生成。下载后、导入剪映前也会使用同一标题命名本地文件。单条任务填写全部字段；批量、飞书和 XLSX 任务自动按最终分段顺序生成段落序号。一次任务返回多个视频时，后续结果追加 `_结果2`、`_结果3`，绝不覆盖已有文件。Bridge 和脚本编译接口显式素材允许来自 `work/mindsync-canvas/input/`、`outputs/mindsync-assets/`、配置的 IP 资产根目录和 `~/Downloads/`；目录之外的路径仍会拒绝。`start-bridge.sh` 会把 `MINDSYNC_DOWNLOAD_ROOT` 固定为当前用户的 Downloads，避免后台启动时 HOME 不同导致编译误拒绝。夸克手动网页任务优先使用卡片任务标题；若浏览器绕过标准下载链接，`8790` 服务会在文件落盘后执行同样的标题重命名，且不会覆盖同名文件。

交付服务默认使用极速模式：macOS 文件事件会在新下载落盘后立即唤醒处理，Bridge 兜底轮询间隔为 0.5 秒，并立即打开剪映导入窗口。若需要避免工作时抢占剪映，可在启动前设置 `MINDSYNC_IMPORT_IDLE_SECONDS=12` 切回安全等待模式。

极速模式只会立即执行第一次剪映导入。若导入窗口未打开，任务会分别等待 30 秒和 120 秒再试，连续 3 次失败后停止，不会循环抢占前台。同一批成功任务会在一次前台会话中连续导入。导入使用剪映的“文件 → 导入”命令，把一个精确文件路径交给 macOS 原生选择窗口；不会扫描或选择整个交付目录。

剪映专业版必须已经打开到一个草稿编辑器，并且“文件 → 导入”菜单可用。服务只把视频加入当前草稿媒体库，不拖入时间线；安全模式才会等待键鼠空闲。剪映 11 等新版会加密草稿正文，因此服务不会修改或解密草稿。导入时先用 macOS“前往文件夹”定位一个完整文件路径，再由文件选择器的默认动作接收这个精确文件；不会因为“导入”按钮可用就点击并误选整个目录。精确选择器正常关闭即视为导入完成，草稿中的明文路径记录用于重启后的状态纠错。虚拟素材关系数量只保留为健康诊断，因为剪映可能在单次导入后集中刷新多条旧关系，不能据此判断批量导入。导入期间切换草稿仍会立即停止。`/health` 的 `jianying` 字段会显示当前草稿、草稿路径和素材关系数；导入菜单可用性在真正导入前检查。

通知模式中已下载但未导入的视频不会在切回自动导入后批量恢复。需要补导某一个文件时，先从 `/v1/deliveries` 找到它的 `id`，再显式确认：

```bash
curl -X POST http://127.0.0.1:8790/v1/deliveries/<id>/import \
  -H 'Content-Type: application/json' \
  -d '{"confirm":true}'
```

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

表单首屏的 `video_batch` 入口会先按所选模型显示对应的比例、分辨率和每个分段的可用时长。每个有提示词的分段会成为一个子任务。流程先写入 Bridge 的 `review_required` 计划，再在 Bridge 常驻浏览器中上传第 1 段素材、绑定提示词并截取生成面板局部图；截图前自动悬停参考素材区，只有页面进入展开状态且当前引用卡片均横向可见时才保存。审核页展示真实面板截图、素材顺序、每段时长和提示词，然后要求单独勾选付费确认。确认后直接复用这张页面，不重新启动浏览器或上传首段素材；后续分段继续复用素材。未确认只会产生素材上传和预览，不会点击生成或消耗生成额度。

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

提交接口只做异步受理并立即返回 `submitting`，不会让 n8n 或 MCP 一直占着 HTTP 连接等待整批网页点击完成。同一 `batch_id` 的网络重放只返回当前状态，不会启动第二次浏览器会话。网页出现远端任务 ID 后会立即准备下一条；没有任务 ID 时，稳定指纹必须连续出现两次。随后 n8n 每 2 秒查询 `GET /v1/batches/<batch_id>`。`submitting`、`processing` 会继续等待，`completed` 返回每个子任务的下载链接和本地路径；`submission_unknown`、`auth_required`、`page_drift` 或 `failed` 立即终止，不自动重试。`idempotency_key` 必须在同一审核计划的网络重试中保持不变，避免重复创建付费批次。

表单首屏可选 `video`、`image`、`video_batch`、`subtitle_removal`、`feishu_extract` 或 `xlsx_extract`。图片和视频继续进入模型页及该模型专属的能力参数页；去字幕会跳过模型、比例、分辨率和时长选项，直接要求一个本地视频路径和明确确认。单条视频参数页必须填写品牌、IP 角色、口播编号、段落序号和生成次数；批量视频只填写品牌、IP 角色、口播编号和生成次数，段落序号自动生成。图片任务不需要命名字段。生成参数页接受模糊需求，工作流会补齐主体清晰、构图、光线、稳定性等提示词约束；比例、分辨率、数量和视频时长均为下拉选项，不能自由填写。素材策略可选自动、手动或不使用；自动模式只在允许目录内按需求匹配最近素材。参考模式可选自动、全能参考或首尾帧；自动模式会根据模型标签、需求词和素材情况选择。每个模型有独立的能力节点，后续同步网页能力时只需更新对应节点。视频时长下拉按所选模型读取，不再统一显示 `4–15` 秒；Webhook、Bridge 和 CLI 会再次校验模型与时长组合。选择“使用默认模型”会交由 CLI 按任务类型使用默认模型。

### 飞书链接提取、Prompt 编排与批量审核

不申请飞书开放平台权限时，可先用已登录浏览器把表格导出为 XLSX，并放入 `work/mindsync-canvas/input/`。n8n 任务类型选择 `xlsx_extract`，填写文件名；多人物工作簿建议同时填写明星/IP 对应的工作表名称。Bridge 只读取单元格文字，完全忽略工作表图片，只保留首列或任务类型列中包含 `口播` 的非空行，明确排除包含 `定制` 的行。明星/IP 默认从工作表名称自动识别，例如 `杨雪（6号）` 会识别为 `杨雪`。结果继续进入同一批量审核与独立付费确认流程。

`feishu_extract` 的读取阶段仍是只读：输入飞书 Sheets、文档或 Wiki 链接后，Bridge 从飞书官方 OpenAPI 提取结构化脚本计划并保存到 `state/feishu-extracts/`。Sheets 按数据行保留脚本、角色、产品、素材提示和模型设置；文档按非空段落拆成可审核脚本项。

提取成功后，n8n 会继续进入批量视频编排页：先审核源行和警告，再选择 MindSync 视频模型；随后按该模型显示比例、分辨率、MindSync 网页参考模式和时长下拉列表。每个人物任务必须另选 `image`、`video` 或 `none`，并明确填写 `@图片1` 基础人物图、对应的 `@图片2` 静态五官图或 `@视频1` 动态参考，以及 `@音频1` 声音音频。系统不再自动猜测素材角色或编号。

Python 先根据标点、完整意群、有效发音单位和模型 5～15 秒能力确定性切分脚本；模型只为已经切好的短片段返回语气、表演状态和 2 至 4 个自然动作，不再负责复制台词、决定切点或识别风险，风险限制由本地规则即时判断。XLSX 单元格若从行首开始包含连续的 `1.`、`2、`、`3．` 等编号，会先拆成互不关联的独立口播，再分别切分；编号只作为制作标签，不进入台词。小数、缺号和非连续编号不会触发拆分。Python 再按 `reference_mode` 渲染独立提示词。口播状态默认对所有 IP 统一采用“热情自然、有交流感，语气积极，重点词清晰有力，节奏随内容自然增强”，不根据人物姓名添加沉稳、克制或冷淡等专属限制；单次任务仍可覆盖。默认语速为每秒 `6.0` 个有效发音单位，可为单次任务覆盖；每段限制为 5～15 秒、缓冲不超过 1 秒，优先 11～14.5 秒和最少生成次数。`image` 只注入静态参考句，`video` 只注入动态参考句，`none` 两者都不注入；所有台词只由 `@图片1` 人物完成。审核页展示总时长估算、分段表、切点说明、完整提示词、逐字校验和 MindSync 生成面板局部截图。原文回拼、文件类型、素材顺序、网页实际素材编号、模型时长和互斥引用任一校验失败都会停止，不会创建或提交付费任务。本机 `start-bridge.sh` 默认复用已登录的 Codex CLI；设置 `MINDSYNC_PROMPT_RUNNER=openai` 和 `OPENAI_API_KEY` 可切换到 OpenAI 兼容接口。

转换接口为 `POST /v1/feishu/video-batches/prepare`。它只用 `extract_id` 读取 Bridge 自己持久化的计划，不接受任意本机 JSON 路径；输出仍是 `review_required` 批次。批次审核页会展示来源、飞书源行、Prompt 摘要、素材顺序和模型设置，之后必须在独立页面勾选付费确认。提取、Prompt 编排、素材匹配和批次准备均不会打开 MindSync 或消耗额度。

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

支持 `/sheets/`、`/docx/`、`/docs/` 和 `/wiki/` 链接。表格列名会按 `IP角色`、`产品`、`汇总文案/口播文案/脚本`、`素材/参考`、`模型`、`比例`、`分辨率`、`时长` 等别名映射。飞书行里的时长若不被所选模型支持，会在创建审核批次前失败；角色混用、缺失脚本、找不到指定源行或参考配置/素材不匹配也会明确报错，不会静默猜测或直接提交。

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

提交会消耗 MindSync 账号额度。Bridge 的网页访问对单账号严格串行；多个已提交任务可并行等待下一次轮询。提交状态未知时会停止并标记任务，不会自动重试。

Bridge 默认在后台模式运行，首次登录或遇到风控时可临时执行 `MINDSYNC_HEADLESS=0 ./start-bridge.sh`。`/health` 会返回当前 Bridge/CLI 版本、后台模式和轮询间隔，便于确认重启后是否加载了新版。状态查询采用 `2s → 4s → 8s` 的自适应间隔，n8n 每 2 秒读取一次本地 Bridge 状态。MindSync 不返回任务 ID 时，Bridge 只在最新卡片稳定指纹与提交记录完全一致时继续下载；不一致仍会终止且绝不重新提交。

CLI/MCP 的 `asset-download` / `download_person_asset` 会把人物资产保存到 `outputs/mindsync-assets/`；现有 Bridge 和 n8n 自动素材策略会直接读取该目录，因此第一版人物资产下载不需要修改画布。CLI、MCP 和 Bridge 共享 profile 跨进程锁，不会同时启动两个 MindSync 浏览器操作。

### XLSX 水印图匹配

CLI 的 `match-xlsx-assets` 和 MCP 的 `match_xlsx_person_assets` 可以把口播工作簿中嵌入的水印人物图，与 `outputs/mindsync-assets/` 下的图片或 ZIP 资产包做感知相似度匹配。高置信度结果写入 `xlsx-matches/`，低置信度只返回候选；MCP 读取的 XLSX 必须先放入 `work/mindsync-canvas/input/`。该流程不创建视频或图片生成任务，`fetch_assets=true` 仅表示按工作表人物名下载已有资产候选。

CLI 的 `benchmark-recent` / MCP 的 `benchmark_recent_downloads` 会在单个浏览器会话中下载最近已完成的视频和图片，用于区分页面加载、下载就绪和写盘耗时；不会创建生成任务。

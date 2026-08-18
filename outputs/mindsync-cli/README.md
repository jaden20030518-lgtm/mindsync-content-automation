# MindSync 图片/视频/去字幕 CLI 与 MCP

这个项目通过 Playwright 驱动 MindSync 网页，在没有公开 API 的情况下完成图片生成、视频生成和去字幕任务。它不依赖 Codex：CLI 可以单独在普通终端、Shell 脚本或 CI 中运行；`mindsync-mcp` 只是给 Codex 或其他 MCP 客户端使用的可选接口。

认证状态保存在独立的浏览器状态目录中。密码不会作为命令行参数传入，也不会写进代码或日志。

视频 `prepare` 的 JSON 结果包含 `timings_ms`，分别记录页面就绪、模型与参考模式、素材上传确认、提示词蓝色引用绑定、参数与最终校验、截图及总耗时，便于比较 MindSync 页面改版前后的性能。macOS 默认优先使用已安装的 Google Chrome，以获得完整媒体解码支持；如需强制使用 Playwright 自带 Chromium，可设置 `MINDSYNC_BROWSER_CHANNEL=bundled`。图片、视频和音频会在同一次文件选择事件中并行派发，随后统一校验网页的全部编号，缺少任一编号仍会停止。

## 独立终端安装

下面的安装和运行都不需要先启动 Codex。把 `MINDSYNC_DIR` 换成实际的项目目录：
需要 Python 3.10 或更高版本。

```bash
MINDSYNC_DIR="/absolute/path/to/mindsync-cli"
python3 -m venv "$MINDSYNC_DIR/.venv"
"$MINDSYNC_DIR/.venv/bin/python" -m pip install -e "$MINDSYNC_DIR"
"$MINDSYNC_DIR/.venv/bin/python" -m playwright install chromium
```

可以激活虚拟环境，也可以始终使用绝对路径，不激活环境：

```bash
MINDSYNC_BIN="$MINDSYNC_DIR/.venv/bin/mindsync"
"$MINDSYNC_BIN" --help
```

`mindsync-video` 是兼容旧脚本的别名；新脚本建议使用 `mindsync`。如果只安装了 wheel，请同样执行一次 `python -m playwright install chromium`，因为浏览器运行时不随 Python wheel 打包。

## 登录与 profile

默认 profile 是 `~/.mindsync-profile`，与当前终端所在目录无关。也可以用 `MINDSYNC_PROFILE` 或全局 `--profile` 指定绝对目录：

```bash
export MINDSYNC_PROFILE="~/.mindsync-profile"
"$MINDSYNC_BIN" login

# --profile 和 --timeout-ms 可放在子命令之前或之后
"$MINDSYNC_BIN" --profile "/private/path/mindsync-profile" login
"$MINDSYNC_BIN" doctor --profile "/private/path/mindsync-profile"
```

登录会打开浏览器窗口。请手动完成账号登录、验证码和 CAPTCHA，然后回到终端按回车。非交互环境可以显式使用环境变量，密码不要放在命令行历史中：

```bash
MINDSYNC_USERNAME="your-user" MINDSYNC_PASSWORD="your-password" \
  "$MINDSYNC_BIN" login --from-env

# 锁屏或无图形桌面时可使用无界面模式
MINDSYNC_USERNAME="your-user" MINDSYNC_PASSWORD="your-password" \
  "$MINDSYNC_BIN" login --from-env --headless
```

`auth-state.json` 等同登录凭证，文件不加密但应仅当前用户可读写。不要把 profile 目录复制、上传或提交到 Git；不要使用日常 Chrome profile。

所有 CLI、MCP 和 Bridge 启动的浏览器会话都会获取 profile 内的跨进程锁。同一个账号正在被其他操作使用时，新命令返回 `PROFILE_BUSY`，不会启动第二个浏览器。默认最多等待 60 秒；可通过 `MINDSYNC_PROFILE_LOCK_TIMEOUT_SECONDS` 设置 `0.1–3600` 秒。

## 只读检查

```bash
"$MINDSYNC_BIN" doctor
"$MINDSYNC_BIN" doctor-image
"$MINDSYNC_BIN" doctor-remove-subtitles
```

这些命令只检查登录态和页面控件，不上传素材、不点击发送、不创建任务。无图形桌面时可追加 `--headless`；首次登录和遇到风控时保留有界面模式。

## 固定默认值

除非显式覆盖，CLI 和 MCP 使用同一组默认值：

| 类型 | 模型 | 参考模式 | 比例 | 分辨率 | 时长 | 数量 |
| --- | --- | --- | --- | --- | --- | --- |
| 视频 | `Seedance 2.0 Fast` | `全能参考` | `9:16` | `720p` | `4秒` | `1条` |
| 图片 | `Doubao-Seedream-5.0-Pro` | 无 | `9:16` | `2K` | 无 | `1张` |

## 标准任务流程

提交类操作始终分成四步：`prepare` -> `generate --confirm` -> `status` -> `download`。

### 视频

先填写并校验页面；`prepare` 绝不会点击发送：

```bash
"$MINDSYNC_BIN" prepare \
  --prompt "产品宣传视频，竖屏，简洁自然" \
  --duration-seconds 4 \
  --count 1
```

确认预览结果后才提交。`--confirm` 是唯一允许点击发送并消耗额度的开关：

```bash
"$MINDSYNC_BIN" generate \
  --prompt "产品宣传视频，竖屏，简洁自然" \
  --duration-seconds 4 \
  --count 1 \
  --confirm
```

生成可能仍在处理。使用只读状态检查，不要再次调用 `generate`：

```bash
"$MINDSYNC_BIN" status-latest

# generate 返回 task_id 后可精确绑定该任务
"$MINDSYNC_BIN" status-latest --task-id "211044"
```

状态为 `completed` 后再下载：

```bash
"$MINDSYNC_BIN" download-latest --task-id "211044" --out "./out/video.mp4"
```

### 图片

```bash
"$MINDSYNC_BIN" prepare-image \
  --prompt "一只坐在窗边的橘猫，自然光，写实摄影" \
  --count 1

"$MINDSYNC_BIN" generate-image \
  --prompt "一只坐在窗边的橘猫，自然光，写实摄影" \
  --count 1 \
  --confirm

"$MINDSYNC_BIN" status-latest-image

"$MINDSYNC_BIN" download-latest-image --out "./out/cat.jpg"
```

`generate`/`generate-image` 的等待只是便利轮询；返回 `processing` 不代表失败。点击发送期间返回 `SUBMISSION_UNKNOWN`，或点击后轮询返回 `SUBMITTED_STATUS_UNKNOWN`，都表示远端状态无法确认：**绝不自动重试，也不要再次执行 generate**。先用对应的 `status-latest*` 查看页面，再决定是否下载。

历史页加载时会先出现骨架卡片。CLI 会等待骨架卡片完成加载后再判断状态。若网站没有暴露远端任务 ID，批量下载只接受页面内唯一的稳定卡片指纹，并在点击前再次校验卡片内容；重复或发生变化的卡片会停止下载，不会按页面位置猜选，也不会重试提交。

### 去字幕

去字幕只接受 MP4/MOV，文件不能超过 500MB，视频不能超过 30 秒。`prepare-remove-subtitles` 只解析本地容器并校验，不打开网页、不上传：

```bash
"$MINDSYNC_BIN" prepare-remove-subtitles --video "./input/clip.mp4"
```

真实处理会在选择文件后立即创建远端任务，因此必须同时显式允许上传和确认处理：

```bash
"$MINDSYNC_BIN" remove-subtitles \
  --video "./input/clip.mp4" \
  --allow-upload \
  --confirm

"$MINDSYNC_BIN" status-latest-remove-subtitles \
  --result-fingerprint "<提交返回的指纹>"

"$MINDSYNC_BIN" download-latest-remove-subtitles \
  --result-fingerprint "<提交返回的指纹>" \
  --out "./out/clip-no-subtitles.mp4"
```

网站不提供任务 ID 时，CLI 会用历史卡片中忽略状态文字后的稳定指纹绑定同一个任务。提交状态未知、登录失效或页面变化均为终态，不会自动重新上传。

完成卡片的“下载视频”按钮如果没有触发浏览器标准下载事件，CLI 会退回到同一卡片的登录态 HTTPS 视频源；仍会校验实际文件头，拒绝 `blob:`、`data:` 或非视频内容。

### 最近结果下载测速

`benchmark-recent` 会在同一个浏览器会话中读取历史页，分别下载最近已完成的 5 个视频和 5 个图片任务，并记录每项的文件大小、下载就绪耗时、写盘耗时、总耗时和 MiB/s。远端任务 ID 优先作为身份；网站未提供时使用页面内唯一卡片指纹。重复指纹、身份变化、处理中和失败任务都不会下载。

```bash
"$MINDSYNC_BIN" benchmark-recent --headless
```

报告和文件保存到 `outputs/mindsync-benchmark/<时间>/<运行 ID>/benchmark.json`。MCP 对应工具是 `benchmark_recent_downloads`，默认同样是每种类型 5 个。该操作只读取并下载已有历史结果，不会提交生成任务。

## 模型和参数覆盖

视频可覆盖 `--model`、`--reference-mode`、`--ratio`、`--resolution`、`--duration-seconds`、`--count` 和 `--mute`。图片可覆盖 `--model`、`--ratio`、`--resolution`、`--count`：

```bash
"$MINDSYNC_BIN" prepare-image \
  --prompt "极简产品海报" \
  --model gpt-image-2 \
  --ratio 1:1 \
  --resolution 2K \
  --count 1
```

页面改版或模型不可用时，命令会以非零退出码结束，不会点击发送。

## 素材与路径

`--asset` 可以重复指定。`prepare`/`prepare-image` 带素材时必须显式 `--allow-upload`，因为页面可能在填写阶段立即上传；正式 `generate*` 使用 `--confirm` 时同时表示同意上传素材。

CLI 中未以 `/` 或 `~` 开头的素材和输出路径，按启动 CLI 的终端当前工作目录解析。MCP 中相对路径按 MCP 服务进程的工作目录解析，而不是 Codex 对话的工作目录。自动化脚本建议始终传绝对路径；MCP 配置中的 `env -C` 会固定服务工作目录。Bridge 和脚本编译接口显式素材现在允许 `work/mindsync-canvas/input/`、`outputs/mindsync-assets/`、配置的 IP 资产根目录以及 `~/Downloads/` 下的文件；启动脚本会固定 Downloads 根目录，仍拒绝这些目录之外的路径。

输出文件默认不会覆盖；确认需要覆盖时才加 `--force`。下载使用临时 `.part` 文件，任务失败时不会留下可误用的成品。

Bridge 还可以连接一个独立的本机只读参考素材库：

```bash
export MINDSYNC_REFERENCE_ASSET_ROOT="/absolute/path/to/IP资产包"
```

该目录只用于校验显式素材路径、自动查找和提示词编译，不会被 Bridge 创建、移动或修改。自动查找会同时匹配人物目录名和文件名；人物名没有完整命中时返回空，不会用同姓或部分命中的其他人物素材代替。

## 交付文件命名

Bridge 任务可以携带 `brand`、`ip_role`、`talking_head_number`、`segment_number`、`generation_attempt` 和 `duration_seconds`。视频下载完成后，交付服务会在导入剪映前生成：

```text
品牌_IP名称_口播编号_段落序号_生成次数_时长s.mp4
燕之坊_李诞_口播1_1_1_12s.mp4
```

批量、飞书和 XLSX 批次自动把条目顺序写入段落序号；同一命名已存在时追加 `_结果2` 等后缀，原始下载文件不改写。缺少完整业务字段的旧任务继续使用交付服务的日期兼容命名。

## 人物资产库

人物资产工具不会创建生成任务，也不会消耗生成额度。先只读列出或按名称、asset ID 搜索：

```bash
"$MINDSYNC_BIN" assets-list --headless
"$MINDSYNC_BIN" assets-list --query "口播" --limit 25 --headless
```

按 ID 下载人物资产：

```bash
"$MINDSYNC_BIN" asset-download \
  --asset-id "asset-20260715130433-vswhm" \
  --headless
```

下载目录固定为 `outputs/mindsync-assets/`，也可以用 `MINDSYNC_ASSET_ROOT` 指向另一个受控素材根目录。文件名会带 asset ID，下载过程使用临时文件并校验图片、视频、音频或 ZIP 格式以及 SHA-256；已有同名文件不会覆盖，除非明确传 `--force`。

CLI 默认从 MindSync 首页查找“人物资产库/人像资产库/人物资产/人像资产/资产库”入口。若网站移动了入口，可以在人工确认官方页面地址后设置 `MINDSYNC_PERSON_ASSET_URL`；非 `agent.mindsync.com.cn` 地址会被拒绝。

### 从 XLSX 水印图匹配无水印人物图

`match-xlsx-assets` 会解析工作表名称、图片锚点和嵌入图片，扫描 `outputs/mindsync-assets/` 下的图片及 ZIP 资产包，用抗水印的感知相似度匹配。默认只有分数达到 `0.86` 且明显领先第二候选时才输出无水印图片；不确定时保留前三候选在 `manifest.json`，不会猜选。

终端 CLI 可以读取用户明确指定的绝对路径：

```bash
"$MINDSYNC_BIN" match-xlsx-assets \
  --xlsx "/absolute/path/口播测试样本.xlsx"
```

结果保存到 `outputs/mindsync-assets/xlsx-matches/<工作簿名>--<工作簿哈希>/`，其中 `manifest.json` 记录每张图的工作表、单元格、相似度、候选和输出路径。已有无水印候选不足时，可以显式追加 `--fetch-assets`，程序会按工作表人物名从 MindSync 人物资产库下载最多 `--fetch-limit` 个候选后再匹配；这只下载已有资产，不创建生成任务。

MCP 工具名为 `match_xlsx_person_assets`。出于本机文件安全，MCP 只接受 `work/mindsync-canvas/input/`（或 `MINDSYNC_XLSX_INPUT_ROOT`）下的 XLSX；先把工作簿放入该目录，再传 `xlsx`。`fetch_assets` 默认是 `false`，需要访问网站下载候选时必须显式传 `true`。Bridge 和 n8n 不需要新增节点：结果仍落在已有 `outputs/mindsync-assets/` 允许根目录。

## 脚本语义编译与参考素材契约

Bridge 提供 `POST /v1/scripts/compile`，用于把原始口播脚本编译成待审核的 Seedance 分段提示词。Python 先按标点、完整意群、发音单位、5～15 秒模型能力和不超过 1 秒缓冲进行确定性分段；模型只接收这些不可修改的短片段，并返回语气、表演状态和2～4个动作，不再负责复制原文、决定切点或识别风险。促销、引导、密集数量、产品操作和地点清单均由本地规则即时判断。Python 随后渲染模板并做逐字、时长与参考素材互斥校验。这个接口不会创建 MindSync 任务。

飞书/XLSX批量准备会识别单元格行首连续的 `1.`、`2、`、`3．` 编号，将每个编号块作为独立口播，再分别调用编译器；编号不进入发音台词。小数、缺号和非连续编号保持原样，避免误拆普通数字。任务级读音替换只下发给实际包含该词的子脚本，仍保留严格的“替换源必须存在”校验。

自动时长默认按 `6.0 个有效发音单位/秒`计算，也可由每次任务的 `speech_rate` 覆盖；语速只参与时长计算，不写入最终提示词。中文汉字按一个单位，标点和空白不计，数字、英文、缩写和单位按实际读音换算，例如 `450g` 按“四百五十克”计 5 个单位、`>90%` 按“超过百分之九十”计 7 个单位、`5200mAh` 按“五千二百毫安时”计 7 个单位。每段只能选择 5 至 15 秒，优先完整意群、11 至 14.5 秒和最少生成次数，缓冲不得超过 1 秒，最后一段不得短于 5 秒。任何无法满足约束的分段都会停止，不能靠加速、吞字或压缩停顿硬塞。

默认通过 OpenAI Responses API 的结构化输出调用模型：

```bash
export OPENAI_API_KEY="..."
export OPENAI_MODEL="gpt-5.6"
export OPENAI_BASE_URL="https://api.openai.com/v1"
export OPENAI_REASONING_EFFORT="low"
export MINDSYNC_PROMPT_RUNNER="openai"
# 可选高速模式：首次立即返回本地安全语义，远端模型在后台精炼并写入缓存
export MINDSYNC_PROMPT_BACKGROUND_SEMANTICS="1"
```

`OPENAI_BASE_URL` 也可指向 OpenAI 兼容服务。Gemini 兼容模型自动使用 Chat Completions JSON 模式，其他模型使用 Responses API 结构化输出。高速模式下，新文案的首个审核稿不等待远端接口；模型精炼完成后写入语义缓存，同一输入再次编译时自动命中。返回的 `timings_ms` 会标明本地分段、模型/缓存、渲染校验和总耗时。Bridge 健康页会显示运行器、模型、接口地址和推理强度，但绝不返回 API Key。本地画布启动器会自动读取被 Git 忽略的 `work/mindsync-canvas/.env`。

也可复用本机已登录的 Codex CLI，不需要 API Key：

```bash
export MINDSYNC_PROMPT_RUNNER="codex"
# 可选：export CODEX_MODEL="gpt-5.6-sol"
```

MCP 客户端可调用 `compile_script_prompts` 创建审核稿，再用 `get_script_compilation` 查询；这两个工具不会触发 MindSync 付费生成。`ip_style` 是可选的单次覆盖项；默认对所有人物统一使用“热情自然、有交流感，语气积极，重点词清晰有力，节奏随内容自然增强”，不按 IP 姓名预设沉稳、克制或冷淡等限制。每个人物任务仍需单独设置 `reference_mode`。返回结果包含总时长估算、理论/实际生成次数、逐段发音单位、预计时长、生成时长、缓冲、切点说明、风险，以及逐字一致性校验。

批量视频预览采用常驻浏览器：`POST /v1/batches/<batch_id>/stage`（JSON 布尔值 `allow_upload:true`）上传首段素材、写入提示词并截取生成面板局部图，但绝不点击生成。每次截图前都会悬停 MindSync 的参考素材堆叠区，等待它切换为“收起”状态，并校验 `图片1`、`视频1`、`音频1` 等当前引用卡片已经横向展开、不再互相遮挡；任一校验失败都会停止截图。审核确认后 `POST /submit` 直接复用同一页面；默认预览保留 1800 秒（30 分钟），可用 `MINDSYNC_PREVIEW_TTL_SECONDS` 调整。放弃审核可调用 `DELETE /v1/batches/<batch_id>/stage`，它只清空当前草稿并释放单账号队列，浏览器仍保持热启动。MCP 对应工具为 `stage_video_batch` 和 `cancel_video_batch_stage`。

每个任务必须显式设置 `reference_mode`，不能全局写死：

- `image`：素材顺序必须是基础人物图、静态五官图、声音音频，分别得到 `@图片1 @图片2 @音频1`。
- `video`：素材顺序必须是基础人物图、动态人物视频、声音音频，分别得到 `@图片1 @视频1 @音频1`。
- `none`：素材顺序必须是基础人物图、声音音频，分别得到 `@图片1 @音频1`。

每段提示词都是完全独立的：重新写明本段所有参考文件，只允许 `@图片1` 人物口播，不使用“同上”或依赖上一段的表达。`image` 固定写入“`@图片2是@图片1人物五官和自然表情的静态参考。`”；`video` 固定写入“`@视频1是@图片1人物五官、头部动态和自然表情的动态参考。`”。动作限定为 2 至 4 个简单自然动作，促销、引导、数量、产品操作和地点清单限制仅在当前台词命中时加入。

配置缺失、文件类型错误、素材顺序不匹配、模型改写原文或互斥引用同时出现时，编译会停止。飞书/XLSX 画布中的“辅助人物参考”使用上述三值；“MindSync 网页参考模式”仍单独选择“全能参考/首尾帧”。编译完成后仍先产生 `review_required` 批次，用户另行确认才会创建付费任务。

用户明确批准品牌、型号、英文或数字的实际读法时，可传 `pronunciation_replacements`，例如 `{"B10":"B幺零","32G":"三十二G"}`。编译器仍用原始文案完成逐字一致性校验，只在 Seedance 引号内台词与时长计算中使用替换后的发音稿；找不到替换源时会停止，不会自行猜测。

## JSON 输出与退出码

成功时 stdout 输出一行 JSON，日志写入 stderr。例如：

```json
{"schema":1,"ok":true,"status":"prepared","submitted":false,"settings":{"model":"Seedance 2.0 Fast","ratio":"9:16","resolution":"720p","duration_seconds":4,"count":1}}
```

错误时仍输出同一 envelope，并返回非零退出码：

```json
{"schema":1,"ok":false,"error":{"code":"CONFIRMATION_REQUIRED","message":"生成任务可能消耗额度；请追加 --confirm。"}}
```

| 退出码 | 含义 | 常见代码 |
| ---: | --- | --- |
| `0` | 成功；也可能是任务仍在处理 | `prepared`、`processing`、`completed` |
| `2` | 参数或显式确认缺失 | `USAGE`、`CONFIRMATION_REQUIRED`、`UPLOAD_CONFIRMATION_REQUIRED` |
| `3` | 未登录或登录失效 | `AUTH_REQUIRED`、`AUTH_FAILED` |
| `4` | 页面或本地运行环境不匹配 | `PAGE_DRIFT`、`PLAYWRIGHT_MISSING` |
| `5` | 点击发送期间或之后的提交状态未知 | `SUBMISSION_UNKNOWN`、`SUBMITTED_STATUS_UNKNOWN` |
| `6` | MindSync 任务明确失败 | `GENERATION_FAILED` |
| `7` | 下载失败或没有已完成结果 | `NO_RESULT`、`DOWNLOAD_FAILED` |

脚本应同时检查进程退出码和 JSON 的 `ok`/`status`，不能只判断命令是否返回。

## MCP（可选）

MCP 不是 CLI 的依赖。先用上面的 CLI 登录一次，再把 stdio 服务注册到 Codex 或任意支持 MCP 的客户端：

### Claude Code 自动登录（macOS）

项目根目录提供 `.mcp.json`，账号名已配置为当前 MindSync 账号。不要把密码写入该文件；先运行一次 `./setup-mindsync-keychain.sh`，它会将密码保存到 macOS 登录钥匙串。随后 `outputs/mindsync-cli/mindsync-mcp-keychain` 从钥匙串注入 `MINDSYNC_PASSWORD`，MCP 在登录失效时自动续登。密码不会进入源代码、命令历史、日志或 Claude Code 上下文。

```toml
[mcp_servers.mindsync]
command = "/usr/bin/env"
args = ["-C", "/absolute/path/to/mindsync-cli", "/absolute/path/to/mindsync-cli/.venv/bin/mindsync-mcp"]
tool_timeout_sec = 90
```

也可以使用 Codex CLI：

```bash
codex mcp add mindsync -- /usr/bin/env -C "/absolute/path/to/mindsync-cli" "/absolute/path/to/mindsync-cli/.venv/bin/mindsync-mcp"
codex mcp list
```

当前 schema 提供 22 个工具，去字幕相关工具为：

`doctor_remove_subtitles`、`prepare_remove_subtitles`、`remove_subtitles`、`status_latest_remove_subtitles`、`download_latest_remove_subtitles`。

其余工具覆盖图片/视频生成、人物资产、XLSX 资产匹配和最近结果测速；批量视频使用 `prepare_video_batch`、`submit_video_batch`、`get_video_batch` 三个工具，完整清单以 `tools/list` 为准。批量必须先审核 `prepare_video_batch` 返回的计划，再单独传 JSON 布尔值 `confirm=true` 调用 `submit_video_batch`；提交后只用 `get_video_batch` 查询，不能重新调用 prepare 或 submit 代替状态查询。`remove_subtitles` 必须同时传 JSON 布尔值 `allow_upload=true` 和 `confirm=true`。

工具清单以 MCP 的 `tools/list` 响应为准；不要依赖客户端缓存的旧列表。更新 MCP 后请重启 Codex，或新建一个任务，再执行 `/mcp` 检查 schema。MCP 生成也必须显式传 `confirm=true`，素材上传必须显式传 `allow_upload=true`（正式生成的 `confirm=true` 同时授权上传）。

## 限制

- 这是网页自动化，不是官方 API；页面选择器可能随 MindSync 改版而失效。
- 登录过期、风控、验证码和 CAPTCHA 需要人工处理。
- 生成提交后不自动重试，避免重复扣费；提交状态未知时只能先查询状态。
- 请遵守 MindSync 账号、额度和服务条款；跨进程锁会阻止同一 profile 的并发浏览器操作。

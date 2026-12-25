# AI 任务看板与云端对话复盘系统 (AI Task Dashboard)

![Python](https://img.shields.io/badge/python-3.9%2B-3776AB)
![FastAPI](https://img.shields.io/badge/FastAPI-SQLite-009688)
![Docker](https://img.shields.io/badge/docker-single--container-2496ED)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](./LICENSE)

轻量自托管的 AI 编程任务监控与云端对话复盘看板。汇总多台开发机（Windows / macOS / Linux）上 **Antigravity、Claude Code、Codex 与 Grok Build** 的会话轨迹，提供 Token 与费用分析、实时同步、AI / 人工评分、免登录分享与反向 WebSocket 远程续聊。

## 核心特性

1. **单条出参透视**：对话抽屉里每条模型回复都显示本条折算费用（美元）和 Token 组成（输入 / 输出 / 读缓存 / 写缓存）。
2. **列表汇总**：每个会话的总 Tokens、总费用、缓存命中率、起止时间、交互轮数；默认按完成时间倒序排列（进行中自动置顶），支持按完成时间、日期、Tokens、费用、缓存命中率、轮数排序。点击任意一行打开对话记录。
3. **搜索过滤**：任务名、提问内容、评语、会话 ID 模糊检索；按日期、工具、模型、设备、评价过滤。模型精确匹配，下拉项取自库里的实际数据并随所选工具联动。
4. **汇总报表**：按模型 / 工具 / 设备 / 日期分组，列出使用次数（一行对话算一次）、交互轮次、Tokens、缓存命中率、折合费用、平均每次费用、每百万 Token 消耗与平均评分，带合计行；点击一行即把该组设为筛选条件，可导出 CSV。
5. **人工与 AI 评分**：在列表或对话详情中手动打分，也可发起单条或筛选范围内的批量 `Gemini Decision 2` 评分。批量打分默认将多条会话合并请求，主评分支持并发，返工归因按时间顺序处理。系统会补齐跨天收尾回复、识别返工并追溯历史缺陷。人工评分锁定后，AI 只能提醒复核。详见 [AI 评分口径](#ai-评分口径)。
6. **统计图（ECharts）**：每日使用次数（按工具堆叠柱）、每日折合费用（按工具折线）、每日 Tokens（面积图）；工具占比、各模型费用占比、单次费用分布（环形图）；各模型使用次数、各模型平均评分（条形图）；使用日历（按天的日历热力图，取日期范围截止日往前 13 周）。除使用日历外，指标、报表、统计图都按当前日期范围和筛选条件统计（未选日期时每日趋势取近 120 天）。所有日期均为北京时间。
7. **费用底色**：单次费用 ≤ $1 无底色，$1–3 绿底，$3–10 黄底，> $10 红底（上界含本身），与“单次费用分布”图的分档一致。
8. **账号登录**：打开页面先登录，没有账号可注册；每个账号只看到、只能评价自己的数据。上报脚本同样要登录，数据归到登录的账号下。
9. **人工复盘、重命名与收藏**：行内点评分胶囊或详情抽屉直接拖动 1–10 滑块评分（可随时一键「撤销打分」），点评语格编辑；详情页可重命名会话标题、一键收藏会话，列表支持按评分来源（人工 / AI / 未评分 / 含返工与待复核）和「只看收藏」筛选。重复上报按 `(工具, 会话 ID)` 原地更新轮数、Token、费用，不新增重复记录，且**不覆盖** Web 端改过的标题、评分、评语、收藏和分享状态。
10. **免登录对话分享**：详情抽屉一键生成 `/s/<随机令牌>` 独立公开短链（默认 24 小时有效，可随时取消分享），无需登录即可查看该段对话记录，不暴露看板 `SECRET_PATH` 与个人复盘评语。
11. **实时同步与进行中状态**：支持通过各 AI 工具生命周期 Hook 在任务开始时立刻同步一条“进行中”记录到云端、任务完成或中断时自动同步完整对话与费用；云端列表自动将进行中任务置顶并显示动态计时与静默轮询刷新。统计报表自动排除 0 Token 进行中占位任务，首轮未回复即取消时自动清理占位，超过 60 分钟无更新自动按已结束兜底。
12. **轻量部署**：FastAPI + SQLite 单容器，前端为单文件 Vue 3 + Element Plus 页面（CDN 版本已固定）。
13. **远程继续执行本地任务（反连 Worker）**：开发机（Windows / macOS）在本机桌面会话常驻纯标准库脚本 `scripts/remote_worker.py`，通过 WSS 主动反连云端看板；支持在对话抽屉直接原地续跑 `codex`（桌面端与 CLI 共用会话）、`antigravity-cli`、`claude`、`grok` 任务，对隔离目录的 `antigravity-app` 桌面任务自动带历史上下文派生新 CLI 会话继续，并支持实时流式输出、停止生成、断线重连自愈与远程发起新任务。

## 目录结构

```
ai-task-dashboard/
├── backend/
│   ├── app/
│   │   ├── config.py          # 版本读取与环境变量配置（注册开关、安全路径、DB）
│   │   ├── database.py        # SQLAlchemy 引擎与会话、建表与补列
│   │   ├── models.py          # 用户、登录令牌、AITask 表
│   │   ├── auth.py            # 密码哈希、令牌签发与校验
│   │   ├── manage.py          # 账号管理命令（建账号、划归历史数据、改密码）
│   │   ├── schemas.py         # Pydantic 请求 / 响应模型
│   │   ├── crud.py            # 幂等上报、列表、详情、分享、统计、趋势
│   │   ├── scorer.py          # Gemini Decision 2 手动/两阶段并发批量打分与跨会话返工归因
│   │   ├── notifier.py        # Bark 完成后异步推送（纯标准库，按会话手动开启）
│   │   ├── logging_setup.py   # 服务端按大小轮转日志与密钥脱敏落盘（data/logs/app.log）
│   │   ├── remote.py          # 反连 Worker 调度中心、WS 实时流与断线对账
│   │   └── main.py            # FastAPI 入口与静态页挂载
│   ├── requirements.txt
│   └── requirements-dev.txt   # 测试额外依赖
├── frontend/static/
│   ├── index.html             # 看板 Vue 模板
│   ├── dashboard.css          # 看板样式
│   ├── dashboard.mjs          # 页面入口、状态与各功能模块的组装
│   ├── dashboard-data.mjs     # 请求协调、统计复用和价格标记
│   ├── analytics.mjs          # 统计指标计算
│   ├── charts.mjs             # ECharts 渲染、交互与释放
│   ├── conversation.mjs       # 消息分组、Markdown 渲染与代码高亮
│   ├── format.mjs             # 数字、费用和评分格式化
│   ├── scoring.mjs            # 人工评分和 AI 评分
│   ├── remote.mjs             # 远程设备、任务和 WebSocket
│   ├── remote-models.mjs      # 远程模型和推理强度选择
│   ├── voice-input.mjs        # 语音录入与纠正
│   ├── share.html             # 免登录公开分享页
│   └── favicon.svg
├── scripts/
│   ├── backup_db.py           # SQLite 在线备份、校验和定时副本轮换
│   ├── deploy_pro.sh          # 同步代码并在远程 docker compose 部署（默认排除 .env）
│   ├── report_client.py       # 本地采集会话并上报（只用标准库）
│   └── remote_worker.py       # 本机反连远程执行 Worker（只用标准库）
├── tests/                     # 服务端接口与上报客户端测试
├── VERSION                    # 当前语义化版本号（单一来源）
├── CHANGELOG.md               # 版本更新日志
├── AGENTS.md                  # AI 代理运维速查与执行环境约束
├── .env.example               # 配置模板，复制为 .env
├── Dockerfile
└── docker-compose.yml
```

## 配置

所有敏感配置放在仓库根目录 `.env`（已 gitignore），服务端、部署脚本、上报客户端共用：

```bash
cp .env.example .env   # 然后填写真实值
```

| 变量 | 用途 |
| --- | --- |
| `ALLOW_REGISTER` | 是否开放注册，未配置时代码默认 `true`，建好账号后建议设为 `false` |
| `ENABLE_DOCS` | 是否暴露 FastAPI `/docs` 与 `/openapi.json`，默认 `false` |
| `WEB_TOKEN_DAYS` | 网页登录有效期（天），默认 30；上报客户端的登录不过期 |
| `SHARE_TOKEN_HOURS` | 免登录对话分享链接默认有效期（小时），默认 24 |
| `RUNNING_TIMEOUT_MINUTES` | 进行中状态超时自动结束阈值（分钟），默认 60 |
| `SECRET_PATH` | 安全路径前缀；设置后根路径返回 404，页面和 API 都挂在 `/<SECRET_PATH>/` 下 |
| `HOST_PORT` | 宿主机端口，默认 18081；只绑 127.0.0.1，外网经 nginx 反代访问 |
| `AI_STATS_SERVER_URL` | 客户端上报地址，带安全路径前缀 |
| `AI_STATS_DEVICE_NAME` | 可选：覆盖上报设备名称（默认取本机短主机名） |
| `DEPLOY_HOST` / `DEPLOY_APP_DIR` | 部署脚本的 ssh 主机别名与远程目录 |
| `GEMINI_API_BASE_URL` / `GEMINI_API_KEY` | 可选：Gemini 网关与密钥，供 AI 打分与两段式语音输入共用（留空则隐藏/禁用对应功能） |
| `GEMINI_FALLBACK_API_BASE_URL` / `GEMINI_FALLBACK_API_KEY` / `GEMINI_FALLBACK_PROXY` | 可选：主网关连续 429 时的官方 AI Studio 降级地址（默认官方域名）、密钥（留空禁用）与仅降级使用的 HTTP/HTTPS 代理 |
| `GEMINI_FALLBACK_TRIGGER_429_COUNT` / `GEMINI_FALLBACK_COOLDOWN_SECONDS` | 可选：触发官方降级所需的主网关连续 429 次数（默认 `3`）与冷却跳过秒数（默认 `300`，设为 `0` 关闭冷却） |
| `GEMINI_DECISION_MODEL` / `GEMINI_DECISION_TIMEOUT` / `GEMINI_DECISION_CONCURRENCY` | 可选：Decision 模型名（默认 `gemini-decision-2`）、请求超时秒数（默认 `60`）与批量并发数（默认 `3`） |
| `GEMINI_DECISION_PACK_MAX_TASKS` / `GEMINI_DECISION_PACK_MAX_TOKENS` / `GEMINI_DECISION_FOLLOWUP_PACK_MAX_TASKS` | 主评分每包最多 `10` 条，返工归因每包最多 `6` 条。两阶段默认按 `48000` Tokens 估算分包。 |
| `GEMINI_VOICE_TRANSCRIBE_MODEL` / `GEMINI_VOICE_REFINE_MODEL` / `GEMINI_VOICE_REFINE_THINKING_LEVEL` / `GEMINI_VOICE_TIMEOUT` / `GEMINI_VOICE_FALLBACK_ENABLED` | 可选：两段式语音转写模型（默认 `gemini-transcribe-1`）、定稿模型（默认 `gemini-helium`）、定稿思考档位（默认 `low`）、超时秒数（默认 `30`）与 429 官方降级开关（默认 `false`） |
| `AI_SCORE_SENSITIVE_WORKSPACES` / `AI_SCORE_SENSITIVE_KEYWORDS` | 可选：逗号分隔的敏感工作区目录名 / 关键词，命中时跳过 AI 打分并标注 |
| `BARK_URL` / `BARK_GROUP` / `BARK_SOUND` / `BARK_ICON` | 可选：Bark 完成后推送地址（含设备 Key，逗号可填多个，留空隐藏/禁用）与分组/铃声/图标；默认全员关闭，仅手动开启的会话完成后推送 |
| `DASHBOARD_PUBLIC_URL` | 可选：点击 Bark 推送跳转回任务详情的看板根地址，留空自动复用 `AI_STATS_SERVER_URL` |
| `LOG_LEVEL` / `LOG_MAX_BYTES` / `LOG_BACKUP_COUNT` | 可选：服务端轮转日志级别（默认 `INFO`）、单文件上限（默认 10MB）与保留份数（默认 5，落盘 `data/logs/app.log`，自动脱敏） |

> **多机开发与 `.env` 防覆盖约定**：`.env` 已在 `.gitignore` 中忽略，**严禁提交到仓库**。本地各开发机各自保存 `.env`，远端服务器 `<DEPLOY_APP_DIR>/.env` 作为线上配置独立维护；`./scripts/deploy_pro.sh` 默认排除 `.env`，不会用本机配置覆盖云端，避免某台机器未更新的 `.env` 冲掉线上 `GEMINI_API_KEY` 等密钥。

## 使用

### 部署

```bash
./scripts/deploy_pro.sh             # 常规部署（仅同步代码，默认保留远端 .env）
./scripts/deploy_pro.sh --build     # 强制重建镜像（同样保留远端 .env）
./scripts/deploy_pro.sh --sync-env  # 首次部署或显式推送本地 .env 到远端（自动备份并拦截漏配键）
```

脚本默认通过 rsync 同步代码并**排除 `data/` 与 `.env`**，避免多机发布时意外冲掉线上密钥。仅在首次部署或确认需要把本地 `.env` 同步到云端时传入 `--sync-env`：脚本会先将远端原有 `.env` 以 `600` 权限备份到 `~/backup/ai-task-dashboard.env.bak.<时间戳>`，并比对配置键名——若本地 `.env` 缺少或清空了远端已有的非空配置项，会直接中止并列出缺失键名（确需删键时传 `--force-sync-env`）。若直接在远端修改 `.env`，须执行 `docker compose up -d --no-build` 重建容器加载新环境变量（单独 `docker compose restart` 不会重读 `.env`）。`docker-compose.yml` 已只读挂载 `VERSION`、`backend/app` 与 `frontend/static`，仅在 `Dockerfile` / `backend/requirements.txt` 变化、无本地镜像或传 `--build` 时才重建镜像，随后执行健康检查。数据在远程 `<DEPLOY_APP_DIR>/data/tasks.db`，启动时自动建表并补列。

### SQLite 在线备份

部署机运行 `python3 scripts/backup_db.py`，通过 SQLite 在线备份接口读取包含 WAL 的一致快照。快照通过完整性和任务表检查后，原子发布到 `~/backup/ai-task-dashboard/daily-YYYY-MM-DD.sqlite3`，文件权限为 `0600`。

仅在新副本发布成功后轮换，保留最近 **3 个成功备份日期**。同日重跑成功时替换当天副本，失败时原有副本保持不变。脚本只清理符合上述命名的定时副本，发布前手动备份（如 `before-*.sqlite3`）单独保留。备份期间需要额外预留一份快照的空间。部署脚本不修改定时配置。

建议在部署机配置 cron 每日定时备份（如 `15 3 * * *`）。可在服务器查看 `~/backup/ai-task-dashboard/backup.log`，使用 SQLite 客户端单独打开备份并运行 `PRAGMA integrity_check;`。实际恢复前先停服务、备份当前数据库和 WAL，将验证通过的副本恢复到独立数据目录，避免混用旧的 WAL。

### 版本管理

以根目录 `VERSION` 文件为单一版本号来源（如 `1.0.1`），服务端 FastAPI OpenAPI、`/api/v1/health`、`/api/v1/meta`、前端登录后的顶栏徽章与 `report_client.py --version` 统一读取；变更记录写在 `CHANGELOG.md`。发版流程：更新 `VERSION` → 补充 `CHANGELOG.md` → 提交并打附注标签 `git tag -a vX.Y.Z -m "Release vX.Y.Z"` → 同步部署到远程（若改动了 `docker-compose.yml` 挂载，需执行 `docker compose up -d --no-build --force-recreate`）。

> **Windows / 中文路径注意**：当 `DEPLOY_APP_DIR` 含中文目录且本机无 `rsync` 改用自定义脚本部署时，读取 `.env` 必须显式按 UTF-8 解码（PowerShell 5.1 需加 `-Encoding UTF8`，或用 Python `encoding="utf-8"`），并通过 UTF-8 标准输入传给远程 `ssh <host> bash -s`，避免中文路径按 GBK 乱码而误建空目录、挂载空库；同步与重建容器前应先校验目标目录下的 `data/tasks.db` 已存在。

### 账号

页面和上报都要登录。账号在页面上注册，或在服务端用命令管理（密码交互输入）：

```bash
# 进入容器执行
docker compose exec ai-task-dashboard python -m app.manage create-user admin --claim  # 建账号并划归没有归属的历史数据
docker compose exec ai-task-dashboard python -m app.manage claim admin                # 已有账号，划归没有归属的历史数据
docker compose exec ai-task-dashboard python -m app.manage passwd admin               # 改密码，同时作废该账号所有登录
```

密码用 PBKDF2-SHA256 加盐存储；登录令牌库里只存 SHA-256。同一会话（工具 + 会话 ID）已属于别的账号时，上报会跳过这条。

### 上报

```bash
# 首次上报会提示登录（没有账号输入 r 注册），令牌存在 ~/.config/ai-task-dashboard/auth.json
python3 scripts/report_client.py

# 单独登录 / 注册 / 退出
python3 scripts/report_client.py --login
python3 scripts/report_client.py --register
python3 scripts/report_client.py --logout

# 补报一个区间（--since 与 --until 默认均为北京时间当天，只传 --since 即补报到今天）
python3 scripts/report_client.py --since 2026-10-01 --until 2026-10-10

# 强制刷新在线模型价格缓存后再上报
python3 scripts/report_client.py --since 2026-10-01 --update-pricing

# 只看采集结果，不上报（不需要登录）
python3 scripts/report_client.py --since 2026-10-10 --until 2026-10-10 --dry-run

# 查看客户端版本号
python3 scripts/report_client.py --version
```

### 实时 Hook 同步（任务开始 / 完成自动上报）

可按需为各工具开启实时同步，任务开始运行即在云端展示「进行中」并自动置顶，完成后自动同步完整对话与费用并切回「已完成」：

```bash
# 查看当前实时同步开关与各工具安装状态
python3 scripts/report_client.py --hook-status

# 按需安装到指定工具（必须显式指定 --tool，修改前会自动备份原配置文件）
python3 scripts/report_client.py --install-hooks --tool antigravity
# 其他工具（按需显式执行）：claude / codex / grok / all

# 卸载指定工具的同步 Hook（同样自动备份）
python3 scripts/report_client.py --uninstall-hooks --tool antigravity
```

- **本地可配置开关**：安装时会自动创建 `~/.config/ai-task-dashboard/hook_config.json`，支持随时调整 `enabled`（全局总开关）、`sync_on_start`、`sync_on_finish`、`finish_delay_sec`（结束等待落盘秒数，默认 `1.5`）及 `tools` 分工具开关；同步排障日志位于 `~/.config/ai-task-dashboard/hook_sync.log`（自动滚动截断）。
- **四工具触发事件与防阻塞机制**：
  - **Antigravity**（`~/.gemini/config/hooks.json`）：`PreInvocation`（仅 `invocationNum == 0` 触发开始） + `Stop`（含正常完成、错误、取消）；
  - **Claude Code**（`~/.claude/settings.json`）：`UserPromptSubmit` + `Stop` / `StopFailure` / `Interrupt` / `SessionEnd`；
  - **Codex**（`~/.codex/hooks.json`）：`UserPromptSubmit` + `Stop` / `Interrupt` / `SessionEnd`（安装后还需在 CLI 中授权，步骤见下文）；
  - **Grok Build**（`~/.grok/hooks/ai-task-dashboard.json`）：`UserPromptSubmit` + `Stop` / `StopFailure` / `StopCancelled` / `SessionEnd`（脚本自动通过 `GROK_SESSION_ID` 避免与 Claude 兼容层重复触发）。
  - 所有 Hook 前台入口均采用**毫秒级门控 + 脱离式后台子进程上报**并立即返回 `{}`，不阻塞 AI 响应。
- **数据一致性与兜底规则**：
  - **统计排除**：顶部 KPI、汇总报表、趋势、分布图和筛选项自动排除 0 Token 的进行中占位任务；已有历史消耗的老会话追问时保留历史数据不降级。
  - **空跑自动清理**：首轮刚开始即被手动取消、本地未产生任何模型回复时，自动调用 `/tasks/cancel-placeholder` 删除 0 Token 占位记录。
  - **乱序与僵尸态兜底**：分别记录状态与内容的事件时间，避免过期快照回退对话和计费。跨日补报不会结束更新的实时任务。只有显式标记为临时占位且无助手回复、无人工编辑的记录才允许在取消时清理；Antigravity 在下一次任意会话触发 `start` / `finish` 时会跨 `AGY_ROOTS`（IDE 与 CLI）点查 `conversation_summaries.db`，自动收敛漏触发 `Stop` 的空闲会话（使用目标会话自身时间戳并复查未续跑）以及回滚/已删空占位；超过 `RUNNING_TIMEOUT_MINUTES`（默认 60 分钟）无状态更新的进行中任务自动按已结束展示且不再置顶，手动执行全量上报同样会收敛残留状态。

#### Codex Hook 授权与验证

1. 执行 `python3 scripts/report_client.py --hook-status`，确认 Codex 已安装、配置开关已开启，并检查总开关、开始和结束同步开关。未安装时执行 `python3 scripts/report_client.py --install-hooks --tool codex`。脚本的状态检查只确认配置，Codex 的 Hook 信任状态需要另行确认。
2. 在项目目录启动 `codex`，输入 `/hooks`。macOS 上如果终端提示 `command not found: codex`，可使用 ChatGPT 自带的 CLI：

   ```bash
   "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex" -C "$PWD"
   ```

3. 审核调用 `report_client.py` 的四个 Hook（`UserPromptSubmit`、`Stop`、`Interrupt`、`SessionEnd`），逐个确认信任。如果待授权的 Hook 均已核对，也可以选择 `Trust all and continue`。授权完成后应显示为 Active；`PreToolUse` 为 0 属于正常情况。
4. 在 Codex 中发送一条测试消息，等待回复完成，查看最新同步日志并刷新云端看板确认该会话已入库：

   ```bash
   rg '\[codex/' ~/.config/ai-task-dashboard/hook_sync.log | tail -10
   ```

   正常完成的一轮应有 `[codex/start] ... -> running` 和 `[codex/finish] ... -> completed` 成功记录。2026-12-21 已在 macOS 实测，CLI 授权后直接在桌面端发起新会话即可自动上报，无需重启 Codex。

采集规则：

- **Claude Code**：读 `~/.claude/projects/*/*.jsonl`。一条 API 回复会被拆成多行、每行带同一份 usage，按 `message.id` 合并后再计费；跳过 `isMeta`、斜杠命令回显。子代理日志在 `<会话ID>/subagents/agent-*.jsonl`，标签取旁边 `.meta.json` 的 `agentType：description`；早期写在主文件里的 `isSidechain` 行按 `agentId` 分组。
- **Antigravity**：同时扫描 `~/.gemini/antigravity/`（IDE / 桌面版）与 `~/.gemini/antigravity-cli/`（CLI），读 `brain/*/.system_generated/logs/transcript_full.jsonl`，标题取自 `conversation_summaries.db`，模型优先从 `conversations/<id>.db`（`gen_metadata` 与 `steps`）精确提取（缺失时回退到 `<USER_SETTINGS_CHANGE>`）。子代理登记在父会话的 `.system_generated/subagents/*.json`，各有自己的 brain 目录（日志没有 `USER_INPUT`）：模型优先读子代理自身的 `.db`，未记时取父会话在 `spawnStepIndex` 那一步用的模型，子代理再派的子代理沿用；子代理目录不单独成任务。
- **Codex**：读 `~/.codex/sessions/**/rollout-*.jsonl` 与 `~/.codex/archived_sessions/`，标题取自 `session_index.jsonl`。用户提问取 `item_completed` 的 `UserMessage`；每条 `token_usage_record` 是一次请求（按 `response_id` 去重），模型取所在 turn 的 `turn_context`。`usage.input_tokens` 含缓存命中，拆开后计价；`output_tokens` 已含推理 Token。只有用户发起的会话成任务；子代理、自动审批（guardian）等非用户线程按 `session_meta.session_id`（根线程 ID）挂到父会话，取不到再用 `parent_thread_id` 或 `source.subagent.thread_spawn.parent_thread_id` 逐级往上找。
- **Grok Build**：读 `~/.grok/sessions/*/*/summary.json` 与 `updates.jsonl`，标题取自 `session_summary` 或 `generated_title`。用户提问取 `user_message_chunk`（排除注入系统提醒）；每条 `turn_completed` 是一次模型请求响应，提取 usage 中的 `inputTokens`、`outputTokens` 与 `cachedReadTokens`（`inputTokens` 已含缓存命中，拆开后再计价）。只有用户主会话（非 `subagent`）成任务；子代理通过 `subagents/*/meta.json` 登记并读取其子目录 `usage.json` 或 `updates.jsonl` 把 Token 和费用并进父会话。
- **子代理**：各工具的子代理都不单独成任务，每个子代理并成父会话里的一条 `[子代理] 角色 · N 次请求 · 模型` 消息，按开始时间插入；Token 和费用（逐次请求计价后相加）计入父会话，子代理结束得比父会话晚时，结束时间顺延。
- **附件占位标记**：各工具用户消息中的图片、音频、视频、文档等附件不上报二进制原件，统一在消息文本末尾标出 `[图片]` / `[图片×N]` / `[音频×N]` / `[文件: 文件名]`（系统自动生成的随机媒体名不展示）；纯附件无文字的提问也会保留该轮记录。
- 没有模型回复的会话（中断、空跑）不算任务。
- 最后修改时间早于起始日期的会话文件直接跳过（Codex 的非用户线程除外：子代理可能早已结束、父会话还在继续）。
- 任务日期、起止时间、排序时间一律按北京时间（UTC+8）计算，与上报机器的系统时区无关；跨天的会话结束时间带日期（如 `10-10 11:57`）。
- 不依赖 tokscale：Token 与费用直接从本地会话日志和内置价格表算出，只需要 Python 3（标准库，3.9 起可用）。

### AI 评分口径

项目 v1.4.2 起，单条和批量打分共用评分规则 **v2.3**，版本记录在 `score_meta.scorer_version`。升级不会重算历史评分。批量打分默认跳过已评会话，主动选择重评后才会更新已有的 AI 初始分。人工评分受锁定保护，撤销后才能交给 AI 打分。

#### 批量请求与续跑

从 v1.4.3 起，批量打分恢复两阶段合包。主评分默认最多并发 3 包，每包最多 10 条。返工归因每包最多 6 个修复会话，每个会话有自己的候选来源，扣分按时间顺序写入。单条打分仍单独请求。

归因合包时，系统为每个修复会话的候选来源添加独立编号。例如，第一条修复会话的首个候选为 `F01_c1`，第二条为 `F02_c1`。模型选中其他会话的编号时，该条答案无效，系统只补跑无效项。单条请求和拆包重试会按本次请求重新编号。

批量预览只估算主评分请求。长对话会提前分包，实际包大小可能小于上限。跨会话归因、缺失答案补跑、风控拆包和网络重试另计，进度面板显示实际发送次数。

| 模式 | `GEMINI_DECISION_PACK_MAX_TASKS` | `GEMINI_DECISION_FOLLOWUP_PACK_MAX_TASKS` |
|---|---:|---:|
| 两阶段合包（默认） | 10 | 6 |
| 仅主评分合包 | 10 | 1 |
| 逐条独立评估 | 1 | 1 |

合包可以减少请求，同包内容和顺序也可能影响评分及归因。主评分上限设为 `1` 时，两阶段都逐条请求。已有环境变量优先于默认值。从 v1.4.2 升级时，若远端 `.env` 显式设置过逐条模式，需将两项上限分别改为 `10` 和 `6`，并执行 `docker compose up -d --no-build`。重新打开批量评分预览，确认显示“每包最多 10 条”。

如果限流或中止发生在主评分保存之后，系统会保留待归因标记。在原筛选范围重新发起批量打分，保持“跨会话返工归因”开启、“重算已有 AI 评分”关闭，即可补跑未完成的归因，无需重复请求已保存的主评分。

从 v1.4.1 起，新评分的 `score_meta.score_mode` 记录入口（`single` 单条、`batch` 批量），`pack_size` 和 `followup_pack_size` 分别记录主评分和返工归因实际采用的包大小。拆包后按最终取得有效答案的请求记录。归因无候选时包大小为 0，尚未归因时没有该字段。历史记录缺少字段时无法推断包大小。

在 `data/logs/app.log` 中按 `批量 AI 分包` 和 `job_id` 查找各包记录。`request` 是该包首次发送时的批内请求序号，`elapsed_ms` 包含退避和重试时间，`input_tokens` 取自上游响应，未返回用量时显示 `-`。`split_reason` 中的 `safety` 表示风控拆包，`invalid_answers` 表示答案缺失或无效。

#### 评分依据与计算

评分前会补齐跨日收尾、检查敏感内容、脱敏并压缩对话。评分输入省略模型、来源工具和费用字段。同一条消息里的多次同名工具调用分别计数。连续调用不超过 8 次时保留顺序，超过 8 次时按工具汇总次数，最多列出 8 种工具。子代理用量摘要只标记发生过子代理活动。

完成状态按用户最终确认的范围判断。只要求方案、诊断或测试报告时，交付相应内容即可算完成。简短收尾前的交付也计入判断。评分范围为 1～10 分，保留一位小数，分为好（≥ 7.5）、中（4.5～7.4）和差（< 4.5）。

| 反馈情况 | 基础分 | 最高分 |
|---|---|---|
| 有实质反馈，反馈信号 ≥ 0.5 | 输出质量 × 65% ＋ 用户满意度 × 35% | 10 |
| 无实质反馈，满意度 ≥ 5 且返工信号 < 0.5 | 输出质量 | 8.2 |
| 无实质反馈，满意度 < 5 或返工信号 ≥ 0.5 | 输出质量 × 60% ＋ 用户满意度 × 40% | 8.2 |

重复发送同一条短指令按无实质反馈处理。基础分还会根据返工和完成状态调整，多项上限同时适用时取最低值。

- **同一会话内返工**。有实质反馈、任务已完成且完成置信度 ≥ 0.80 时，满意度仍影响得分，免去额外返工扣分。返工信号 ≥ 0.65 时仍最高 8.2 分。其余情况按返工信号、满意度和完成状态分层扣分。
- **暂停或失败**。外部暂停或部分完成最高 8.2 分。采集在执行中截断时会单独判断。失败或未解决通常最高 6.8 分。
- **跨会话修复**。默认回看 72 小时，明确引用会话 ID 时可回看 7 天。确认旧会话引入实质缺陷后，原会话每次扣 1～2.5 分，累计最多扣 4.5 分，最低保留 1 分。正常迭代、新功能和一般续接不扣分。人工锁定的会话只提示复核。
- **看板均分**。全局与模型均分按轮次、输出 Token 和费用分配六档权重（0.25、0.5、1、2、3、4 倍）。同样的评分信号下，消耗更多 Token 或费用不会改变单条分数。

### 费用口径

按官方 API 标准价折算，**不等于订阅实际支出**。定价按 `本地自定义配置 > Models.dev 在线实时价格库 > 内置静态兜底表` 优先级自动匹配，**新模型上线后无需改动项目代码即可同步**：

- **自动同步（Models.dev）**：上报客户端自动从 `https://models.dev/api.json` 拉取最新模型名称、基础单价与长上下文阶梯（`tiers`），缓存在 `~/.config/ai-task-dashboard/pricing_cache.json`（有效期 24 小时）；遇未缓存的新模型会自动重试刷新一次，也可用 `--update-pricing` 强制刷新。
- **本地自定义补充**：对于 `models.dev` 暂未收录的内测/独占模型（例如 `gemini-pro-orchestrator-g1-pro`），可在 `~/.config/ai-task-dashboard/custom_pricing.json`（或环境变量 `AI_TASK_CUSTOM_PRICING`）直接配置 `"alias_of"` 复用已有模型价格，或直接填写单价。
- Claude：<https://platform.claude.com/docs/en/about-claude/pricing>。Claude Code 的缓存写入按 usage 里的 5 分钟 / 1 小时拆分分别计价。
- Gemini 3.8 Flash：<https://ai.google.dev/gemini-api/docs/pricing>，用的是 2026-12-31 前的优惠价，2027-01-01 起翻倍，到时要更新。
- Gemini 4 Helium：`gemini-4-helium` 与 `gemini-helium` 在内置静态表统一规范展示为 `Gemini 4 Helium`，与同系列命名对齐；`gemini-4-carbon` / `gemini-4-argon` / `gemini-4-hydrogen` / `gemini-4-neon` 均已补充静态兜底价（在线缓存存在时优先沿用 `models.dev` 动态单价）。
- OpenAI（GPT-6.1 Sol、GPT-6 Astra 等）：<https://developers.openai.com/api/docs/pricing>。单次请求输入超过 272K 时整次按长上下文价；GPT-5.6 Sol 是促销价（至少到 2026-11-21）。
- xAI（Grok 4.7）：<https://docs.x.ai/docs/models>。标准输入 $2 / M，缓存读 $0.5 / M，输出 $6 / M。
- Claude Haiku 5.5 单次提示超过 100K 时按高档价。
- 未配置价格的调用仅累计 Token，`pricing_missing=true` 表示本次会话包含未定价调用。列表提示“未配置价格”或“含未定价”。旧数据中有 Token、总费用为 0 且无定价标记的记录提示“价格待核”。已配置零费率的模型不提示。汇总和 CSV 标注待核数量，金额只累计已知费用。

价格表调整后，重新跑一遍上报即可刷新历史数据的费用（评价和评语不受影响）。

### 远程继续执行本地任务（本机反连 Worker）

本机运行纯标准库脚本 `scripts/remote_worker.py`，复用已有的 `~/.config/ai-task-dashboard/auth.json` 长期令牌主动通过 WSS 连回云端看板（不经过 SSH，避免触发 `agy` 的 SSH 文件凭据回退导致账号分裂）：

```bash
# 查看本机设备名、登录态、工作目录白名单与自动探测到的 CLI
python3 scripts/remote_worker.py --status

# 生成默认配置 ~/.config/ai-task-dashboard/worker_config.json（可编辑白名单目录与权限开关）
python3 scripts/remote_worker.py --init-config

# 前台启动反连 Worker
python3 scripts/remote_worker.py

# 安装开机自启（Windows 交互登录计划任务 / macOS LaunchAgent Aqua 会话，崩了自动拉起）
python3 scripts/remote_worker.py --install-service
python3 scripts/remote_worker.py --uninstall-service
```

- **工具兼容**：`codex`（桌面端与 CLI 共用 `~/.codex/sessions`）、`agy` CLI、`claude`、`grok` 支持按原 `raw_session_id` 原地续跑并默认继承上次 `last_model` 与 `reasoning_effort`；Antigravity 桌面端（`~/.gemini/antigravity`）因会话目录与 CLI 隔离，在看板续聊时自动提取历史上下文并在原工作目录派生新 CLI 会话，新会话上报后前端自动平滑跳转接管。
- **两段式语音输入**：配置 `GEMINI_API_BASE_URL` / `GEMINI_API_KEY` 后，抽屉续聊与新建远程任务弹窗支持“灰字草稿 → 多轮口头纠正 → 确认定稿”语音录入，续聊定稿可按需在服务端附带最近 3 轮已脱敏对话作指代参照（复用 `scorer` 敏感跳过与密钥脱敏）。
- **断线与宕机自愈**：网络闪断或云端重启时，Worker 指数退避自动重连且不杀正在跑的本地子进程，缓存事件重连后按序号补发去重；重启后自动对账孤儿任务。
- **安全护栏**：`worker_config.json` 默认校验 `allowed_workspace_roots` 目录白名单并关闭 `allow_bypass_permissions`，公开分享短链 `/s/<token>` 不暴露本地路径与远程接口。

远程事件在服务端保存输出、步骤和序号后才累计确认。服务重启时，Worker 重连会恢复正在执行的续聊锁并补发未确认事件。Worker 遇到会话尚未落盘或临时网络故障时最多尝试 3 次。执行完成但回写失败时面板保留输出并提示补报，未同步的空占位不进入统计。更新脚本后在空闲时重启常驻 Worker 以启用新的客户端逻辑。

## 测试

```bash
python3 -m venv .venv && .venv/bin/pip install -r backend/requirements-dev.txt
.venv/bin/python -m unittest discover -s tests -v
node --test tests/dashboard-data.test.mjs
```

## API

前缀 `/<SECRET_PATH>/api/v1`。除 `/health`、`/auth/register`、`/auth/login`、`/auth/options` 外都要带 `Authorization: Bearer <令牌>`，只返回当前账号的数据。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查（返回 `status`、`protected`、`version`） |
| POST | `/auth/register` | 注册并登录，`{username, password, kind: web/client, name}`，返回令牌 |
| POST | `/auth/login` | 登录，参数同上；`kind=client` 的令牌不过期 |
| POST | `/auth/logout` | 作废当前令牌 |
| GET | `/auth/me` | 当前账号 |
| GET | `/auth/options` | 是否开放注册 |
| POST | `/tasks/report` | 批量幂等上报到当前账号（支持 `status` / `running_since` / `event_time` / `is_placeholder`），返回新增 / 更新 / 跳过条数 |
| POST | `/tasks/cancel-placeholder` | 首轮无模型回复取消时删除 0 Token 进行中占位（有历史消耗或已编辑的记录仅收敛回 `completed`） |
| GET | `/tasks` | 列表，支持过滤、排序、分页（进行中自动置顶；过滤参数：`date_from` `date_to` `source` `model_name` `device_name` `rating` `score_source` `cost_range` `keyword` `favorited` `status`；`sort_by` 支持 `sort_time` / `cost` / `rounds` / `total_tokens` / `cache_hit_rate` / `task_date` / `score`） |
| GET | `/tasks/{id}` | 详情含对话流与当前分享状态 |
| PATCH | `/tasks/{id}/review` | 更新会话标题重命名（`task_name`）、1–10 人工评分（`score`）、撤销评分（`clear_score`）、忽略返工提醒（`dismiss_review`）、评语与收藏状态（`is_favorited`） |
| POST | `/ai-score/preview` | 预览当前筛选范围内可批量 AI 打分的条数、跳过人工数与预估费用 |
| POST | `/ai-score/tasks/{id}` | 手动触发单条会话 Decision 2 打分（遇人工锁定返回 409） |
| POST | `/ai-score/batch` | 手动发起筛选范围内两阶段并发批量 AI 打分（始终跳过人工锁定） |
| GET | `/ai-score/batch/active` | 查询当前账号是否有正在运行的批量 AI 打分任务（关闭弹窗重开自动接管） |
| GET | `/ai-score/batch/{job_id}` | 查询批量 AI 打分实时进度（含阶段 1 并发评分 / 阶段 2 跨会话归因） |
| POST | `/ai-score/batch/{job_id}/cancel` | 中止正在运行的批量 AI 打分任务 |
| POST | `/tasks/{id}/share` | 生成或续期免登录分享短链 `/s/<token>`（默认 24 小时有效） |
| DELETE | `/tasks/{id}/share` | 取消该对话的免登录分享链接 |
| GET | `/stats/summary` | 筛选范围内的使用次数、轮次、Tokens 明细、平均缓存命中率、费用、平均每次费用、每百万 Token 消耗、平均评分与好 / 中 / 差次数，过滤参数同 `/tasks` |
| GET | `/stats/report?group_by=model` | 汇总报表，`group_by` 可选 `model` / `source` / `device` / `date`，返回各组与合计（含平均缓存命中率与每百万 Token 消耗），过滤参数同 `/tasks` |
| GET | `/stats/insights` | 统计图数据：按模型汇总、单次费用分布，过滤参数同 `/tasks` |
| GET | `/stats/trend` | 筛选范围内每日使用次数与费用（含按工具拆分）、Token；不传日期取近 120 天，最多 180 天 |
| GET | `/meta` | 筛选项：`models`（含所属工具）、`devices` 与服务版本号 `version` |
| GET | `/remote/devices` | 当前账号在线的反连 Worker 设备及可用 CLI 列表 |
| GET | `/remote/runs` | 查询当前账号远程执行记录（支持按 `task_id` 过滤） |
| GET | `/remote/runs/{run_id}` | 获取单次远程执行完整快照（断线/刷新恢复） |
| POST | `/tasks/{id}/remote/continue` | 在线设备上继续执行已有任务（Antigravity 桌面任务自动派生 CLI 会话） |
| POST | `/remote/runs` | 在指定在线设备的白名单目录下远程发起新任务 |
| POST | `/remote/runs/{run_id}/abort` | 中止正在运行的远程任务并终止本机子进程树 |
| WS | `/worker/ws` | 本机反连 Worker 双向心跳与流式回传通道 |
| WS | `/remote/ws` | 浏览器实时流通道（首帧 JSON `auth` 鉴权） |

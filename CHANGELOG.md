# 更新日志

版本号遵循语义化版本规范，当前版本以仓库根目录 `VERSION` 文件为单一来源，服务端接口（`/api/v1/health`、`/api/v1/meta`）、前端顶栏与上报客户端（`--version`）统一读取。

## [1.4.5] - 2026-12-25

### 补齐全局关键链路排障日志并修复延迟 Bark 日志键名

- **基础设施与全局异常落盘**：`uvicorn` 与 `uvicorn.error` 异常堆栈同步脱敏落盘至 `data/logs/app.log`（自动过滤高频 `uvicorn.access`）；新增 422 参数校验失败、5xx 服务端异常与 413 语音请求体超限日志；启动日志补齐 `ai_fallback`、`voice`、`voice_fallback`、`fallback_proxy`、`trigger_429`、`cooldown`、`running_timeout`、`secret_path` 等关键开关；`database.begin_write` 补齐 SQLite 写锁失败告警。
- **认证、上报、Bark 与远程 Worker/WS 链路**：补齐无效 Bearer 令牌 401、注册被拒/冲突、登出、分享创建/撤销/无效访问（仅记截断前缀）、正常批量上报完成摘要、复盘操作与损坏对话 JSON 告警，消除 3 处静默 `except Exception: pass`；补齐 Bark 推送耗时/错误体、抑制旧通知告警与延迟兜底 `task_id` 键名修复；补齐 Worker/浏览器 WebSocket 鉴权失败（4401）、握手非法/超时、同名挤线（4001）、运行期异常（1011）、设备未在线/工具不可用/权限拒绝及未知 `run_id` 事件告警。
- **AI 打分、降级与语音链路**：`gemini_fallback` 补齐冷却到期恢复主网关、试探自愈清零、计数过窗复位及同源误配告警；`scorer` 补齐 5xx/网络中间重试、非 JSON/缺 `answers` 告警、单条打分失败关联与耗时、批量阶段 1 云端风控跳过 `task_id`、分包 `channel` 与汇总 `fallback_reqs`；`voice` 补齐频控/并发满告警、上游安全拦截与业务错误、敏感上下文跳过及全链路 `proxy`/`elapsed_ms`/`voice_fallback` 字段。

## [1.4.4] - 2026-12-25

### 中转连续 429 自动降级官方接口、代理支持与现网日志修复

- **连续 429 自动降级官方 AI Studio**：新增 `GEMINI_FALLBACK_API_BASE_URL`、`GEMINI_FALLBACK_API_KEY`、`GEMINI_FALLBACK_PROXY`、`GEMINI_FALLBACK_TRIGGER_429_COUNT`（默认 `3`）、`GEMINI_FALLBACK_COOLDOWN_SECONDS`（默认 `300`）。主网关按模型连续命中 3 次 HTTP 429 后自动切官方 AI Studio 重试并进入冷却窗口（冷却到期自动恢复优先探测主网关）；支持仅为官方降级请求走独立代理，不影响中转直连与 Bark 推送；400 风控/鉴权等非 429 错误绝不切官方。
- **语音降级默认关闭可配置**：新增 `GEMINI_VOICE_FALLBACK_ENABLED`（默认 `false`），关闭时语音遇 429 直接按原逻辑报错不切官方；开启后复用同一套连续 3 次 429 降级与代理能力。
- **密钥脱敏补盲**：日志与会话脱敏补齐 `GEMINI_FALLBACK_API_KEY` 字面替换、Google 新版 `AQ.` 密钥正则脱敏及代理认证段脱敏，并将 429 告警日志截断放宽至 400 字符保留完整配额 metric。
- **现网体验修复**：修复批量/单条 AI 打分与撤销评分后前端统计接口瞬间双发；预览与入队阶段对 `<=4KB` 短会话预检空残片，运行时过滤的空残片同步扣减 `total`，消除熔断时 `done` 与 `succeeded` 计数错位。

## [1.4.3] - 2026-12-24

### 恢复批量打分的默认分包，隔离同包归因候选

- **默认分包**。恢复主评分每包最多 10 条、归因每包最多 6 条，按 48,000 Tokens 估算分包，主评分最多并发 3 包。单条打分不变。保留 v2.3 的工具计数和完成状态判断。
- **归因候选**。每个修复会话使用独立的候选编号，防止同包内的不同来源共用一个编号。返回了其他会话的候选编号时，仅补跑无效项，保留同包其他有效结果。
- **升级说明**。沿用已有评分和人工锁定。若此前在 `.env` 中显式设置了逐条模式，需调整分包上限才能启用合包，见 [批量请求与续跑](README.md#批量请求与续跑)。

## [1.4.2] - 2026-12-24

### AI 评分规则 v2.3

- **批量评分默认逐条请求**。主评分保留 3 路并发，返工归因每次只评估一个修复会话及其候选来源。预览会显示当前模式和预计请求数。逐条评估可以避免同包会话及顺序干扰，代价是请求次数增加。
- **工具记录**。同一条消息里的多次调用分别计数，连续 8 次以内保留调用顺序，超过 8 次按工具统计。子代理用量摘要只保留活动标记，隐藏模型和用量。占位消息不再计作工具调用。
- **完成状态**。按用户最终确认的范围检查交付。只要求方案、诊断或测试报告时，交付相应内容即可算完成。评分会参考收尾消息之前的交付和对话中的实际证据。
- **升级说明**。评分权重、分档和返工扣分阈值保持不变。已有评分不自动重算，人工锁定继续生效。显式配置的分包上限优先于新默认值，切换方法见 [AI 评分口径](README.md#ai-评分口径)。

## [1.4.1] - 2026-12-24

### 批量评分续跑、并发保护与分包记录

- **限流与续跑**。熔断后停止补包和退避重试，收齐已发出的成功结果。主评分已保存的会话可在原筛选范围只补归因。请求计数包含重试和拆包，按上游 `Retry-After` 等待。
- **评分与扣分校验**。按实际提问逐项校验答案，只补跑缺失或无效的会话。单条仍不完整时报告错误。归因期间若修复会话或前置会话内容已变更，放弃过期扣分。
- **分包记录**。日志记录每包的阶段、模型、会话数、输入 Token、耗时、重试次数和拆包原因。`score_meta` 记录评分方式和两个阶段实际采用的包大小，历史评分保持原样。
- **部署配置**。Docker Compose 透传三个分包参数，默认超时调整为 60 秒。主评分仍为每包最多 10 条、估算 48,000 Tokens，归因每包最多 6 条，并发数为 3。

## [1.4.0] - 2026-12-24

### 批量 AI 打分多会话打包、分级 429 熔断与弹窗体验优化

- **两阶段多会话动态打包（大幅压低日请求次数）**：
  - 批量 AI 打分阶段 1 支持将多条会话以 `<session id="Sxx">` 强边界 + 标题锚定合并进单次 Decisions API 请求（默认最多 `10` 条/包、估算 `<= 48,000` Tokens，单轮无反馈会话省略 `has_user_feedback` 题，超长巨型会话独立成包），在保证评分与分类一致性的前提下将日请求次数压缩约 85%–90%。
  - 阶段 2 跨会话返工归因同步支持按 `<followup_case id="Fxx">` 合包请求（默认最多 `6` 条/包），拿到答案后仍按时间正序串行扣分落库并重新校验前置任务最新状态。
  - 包内遇到云端安全风控（HTTP 400）或响应缺键时自动二分拆包降级，精准隔离问题会话不连坐同包正常任务；新增 `GEMINI_DECISION_PACK_MAX_TASKS`、`GEMINI_DECISION_PACK_MAX_TOKENS`、`GEMINI_DECISION_FOLLOWUP_PACK_MAX_TASKS` 配置项，默认超时放宽至 `60s`。
  - 预览弹窗与进度面板同步展示“预计请求数”与“已发请求数”，修正单条预览题干 Token 估算口径。
- **分级 HTTP 429 限流重试与滑动窗口熔断**：
  - 区分“硬限流（日配额耗尽 / 账号池冷却）”与“软限流（瞬时 RPM/并发抖动）”：硬限流 0 无效重试并立即熔断当前批次，保留已成功落库任务与预计最早恢复时间；软限流先按 `Retry-After` 或 `2s / 5s / 10s` 退避重试，批量侧采用滑动窗口并发提交，仅在连续 2 包重试仍 429 时优雅熔断，避免偶发抖动直接掐死或排队抢跑多余请求。
  - 单条打分接口遇 429 直接返回 HTTP `429` 与精简中文提示（含预计恢复时间）。
- **批量完成自动关闭弹窗**：
  - 批量任务全成功完成或用户手动中止后自动刷新列表/统计、弹出汇总 Toast 并自动关闭弹窗；遇到 429 熔断、执行异常或部分失败时保留弹窗展示熔断原因、恢复提示与错误明细。

## [1.3.10] - 2026-12-23

### AI 评分规则 v2.2

- 单条和批量评分统一以交付质量为主。有实质反馈时，输出质量占 65%，用户满意度占 35%，取消两三轮短对话的独立权重。无实质反馈时统一最高 8.2 分，费用和 Token 用量不再影响单条分数。
- 同一会话内返工后，若有实质反馈、任务判定为已完成且完成置信度达到 0.80，不再额外扣返工分。返工信号达到 0.65 时仍保留 8.2 分上限。失败、暂停、日志截断和跨会话缺陷归因沿用原规则。
- 将采集器生成的子代理用量摘要按工具步骤处理，避免模型名进入评分文本，也避免把用量摘要当成最终交付。
- 升级保留已有评分和人工锁定。新增 AI 评分及主动重评使用 v2.2，具体计算方式见 [AI 评分口径](README.md#ai-评分口径)。

## [1.3.9] - 2026-12-22

- Codex 远程续聊撞锁自动分叉与语音输入交互简化：
  - `remote_worker.py` 在 Codex 原地续聊（`exec resume`）命中本机桌面版写锁冲突（`thread-store conflict` / `already has an active writer`）且尚未产生输出时，自动降级为 `codex exec fork` 继承完整历史并派生新会话继续执行，并在报错兜底时提供明确中文提示。
  - `backend/app/remote.py` 与 `frontend/static/remote.mjs` 支持 `forked` 事件：自动释放原会话锁、复原原任务状态并动态转为 `derive_cli` 为新会话建占位绑定，前端抽屉无缝自动跳转至分叉新会话继续接收实时流。
  - `frontend/static/voice-input.mjs` 新增 Web Audio 自适应底噪静音停顿检测（VAD）：说完停顿约 1.8 秒自动停止并转写（同时保留「立即转写」手动按钮与浏览器降噪/自动增益），点击一次「确认并纠错」自动润色填入正式输入框并自动聚焦，再点一次即可发送。

## [1.3.8] - 2026-12-21

- 远程执行抽屉同步后自动收起重复输出卡与会话自动跳转优化：
  - 后端 `RemoteRunResponse` 新增 `synced_to_task` 状态判定（区分等待同步、同步失败、未同步与已同步入库，并记录 `continue` 启动前内容时间戳防止连续续跑误判；浏览器 WS `subscribe` 在内存态已回收或重启后支持回退查询数据库返回快照）。
  - 前端在收到 `task_synced` 并完成抽屉静默刷新后再原子收起实时流卡片（避免闪白与正文重复展示），纯 `/compact` 同步完成后弹出提示；保留进行中、失败/中止与同步失败卡片，原桌面会话已绑定的 `derive_cli` 也不再重复挂新会话输出卡。
  - 补齐 WS 断线重连 `hello` 阶段对派生/新建会话的自动跳转与缺失追踪任务快照补拉；「新建远程任务」弹窗支持在拿到新会话后自动关闭弹窗并打开新会话抽屉接管实时流。

## [1.3.7] - 2026-12-21

- 补齐关键环节结构化排查日志（无敏感原文、自动脱敏且低噪音）：
  - AI 打分与跨会话归因：记录单条打分完成/跳过、阶段 2 归因命中扣分与未扣分原因（`reason/cands/type/choice/sev/refs`）、乐观锁放弃落库、批量启动/单条冲突失败/取消及云端风控拦截。
  - 上报与远程执行：记录批量上报发生跳过（`stale/foreign` 与样本 ID）、超时运行态滞后收敛、占位取消收敛、Worker 重连恢复任务数、409 会话锁拒绝、远程中止转发/终态跳过、延迟 Bark 8s 兜底触发、Hook 抢先抑制误报及 Worker 端回写汇总/空采集告警。

## [1.3.6] - 2026-12-21

- 修复 `backend/app/crud.py` 缺少 `typing.Dict` 导入导致 Python 3.12 容器启动失败的问题。

## [1.3.5] - 2026-12-21

### 优化与修复
- **AI 打分盲评、完成态三分类与专项 Review 归因升级（`scorer_version: 2.0`）**：
  - 隐藏外发给 Decision 2 的 `Tool`、`Model`、`OutputTokens`、`Cost` 信息，提升跨模型盲评中立性。
  - 将任务完成度拆分为 `completed` / `paused_or_partial` / `failed_or_incomplete` 三档：采集截断与外部暂停不再同时标注「任务完成」并收紧上限与置信度，失败任务封顶 `<= 6.8`；单轮无反馈且无返工的小任务直接按输出质量计分（完全正确落 `7.7–7.8`「好」，仍保持 `7.8 / 8.2` 封顶）。
  - 跨会话返工归因支持显式 UUID / 8 位短 ID 引用置顶（7 天窗口）、保留首条实质诊断/审查结论与候选后期提问，并将专项 Review 检出修复的高危/实质功能缺陷纳入扣分范围，同时记录 `followup_debug` 便于核查。
  - 聚合接口新增排除 `0.25×` 极轻任务后的 `non_light_*` 指标，前端「各模型加权评分」卡片支持 `全部 / 非极轻` 切换并提示极轻占比与小样本。
- **并发写锁、Worker 回写同步与批量打分竞态修复**：
  - `remote_worker.py` 执行后同步改为每次重试实时生成 `event_time`，服务端 `/tasks/report` 区分 `skipped_stale` 与 `skipped_foreign`，Hook 抢先落库、跨天部分跳过或轻微时钟差不再误报「会话同步失败」；`remote.py` 在 `task_synced(synced=False)` 落库核实已同步完成时同步抑制误报。
  - `_commit_scores` 改为校验内容与评分态快照（不受幂等重报、收藏、改标题、分享刷新 `updated_at` 干扰），批量阶段 1 先处理敏感跳过并在同 chunk 解绑返工后刷新待提交快照，消除自踩 `ScoreChangedError`；补齐 `remote.py` 4 处先读后写事务的 `begin_write(db)` 与流快照失败锁释放保护，恢复超时僵尸 `running` 行滞后补报收敛；`backup_db.py` 改用北京时间（CST）生成备份文件名日期。
- **静态资源缓存、分享页缺价展示与前端细节收口**：
  - 静态资源响应统一附加 `Cache-Control: no-cache`（配合 ETag 走 304 防止同版本热修缓存错配），禁止直访未替换的 `/static/index.html` 模板，`serve_index` 动态拼接 ASGI `root_path`。
  - 公开分享页 `share.html` 对齐主看板缺价文案并在缺价/待核时展示已知费用；修复移动端列表 `含未定价` 隐藏金额、汇总报表合计行缺 `*`、抽屉静默刷新漏比费用/评分、`keywordTimer` 卸载/登出清理与 `conversation.mjs` 无 `DOMPurify` 导入保护。

## [1.3.4] - 2026-12-21

- 定时备份按成功日期保留最近 3 份。校验和原子发布都成功后才轮换，同日重跑只占一份，发布前手动备份单独保留。
- 拆分看板模板、样式、统计、图表、对话、评分、远程执行与语音模块。静态资源路径统一跟随应用版本，页面卸载时释放图表和窗口监听器。

## [1.3.3] - 2026-12-21

- 远程执行合并持久化输出、步骤与事件序号，落库后才累计确认。服务重启时恢复在线 Worker 的会话锁，避免并发续聊和重复拼接输出。
- Worker 对会话尚未落盘及临时回写异常短暂重试，区分执行完成与同步失败。未同步的空占位不计入汇总，旧回执不再结束新一轮续聊。
- 修复静默刷新接替手动刷新后加载遮罩不消失的问题。抽出前端请求和费用显示模块，复用同筛选的模型统计与总计，合并筛选项查询，任务列表按主键分页后加载详情。
- 从客户端到列表、分享和 CSV 标记未配置价格或待核实的历史零费用，保留真实免费模型和已有金额。

## [1.3.2] - 2026-12-21

- 分开记录状态和内容的事件时间，串行化 SQLite 上报读写，保护并发首次上报、跨天追问、历史零 Token 对话和分享记录。
- 单条、批量 AI 评分和跨会话归因在短事务中复核任务版本与人工锁定，放弃过期结果。
- 新增 SQLite 在线备份、完整性检查及 7 天定时副本轮换。保留加权均分与简单均分两位小数。

## [1.3.1] - 2026-12-21

### 修复与边界加固
- **前端模型输入与语音状态机边界修复**：修复 `claude` / `grok` 无预设模型列表时输入首字符触发 `<el-input>` 与 `<el-select>` 闪切失焦的问题；补齐收起「重新派生」表单、登录过期（401 `requireLogin`）、`recorder.start()` 异常及直接提交表单时的语音状态复位与麦克风轨道释放；补齐 Antigravity 兜底显示名（`Orchestrator (Neon/Carbon)`、`Claude 5.5`）到标准 CLI ID 的映射。
- **语音接口 413 前置防线、限流与上游断流保护**：新增纯 ASGI `VoiceBodyLimitMiddleware`，在 FastAPI 解析 JSON 之前按字节上限拦截超限 `Content-Length` 与 chunked 大包（直接返回中文 `413` 防止 OOM），放宽 `VoiceDraftRequest.audio_base64` 长度校验交由解码层返回统一中文上限提示；`/voice/draft` 与 `/voice/confirm` 入口前置检查 `voice_enabled()`（未配置立即返回 `503` 不耗配额）；重构 `voice_slot` 先抢信号量后计配额并定期清理过期空桶，避免并发繁忙误扣单用户额度；`call_generate_content` 补充捕获 `http.client.HTTPException` 防上游分块断流返回 `500`。
- **模型/推理强度同步与采集切换收敛**：抽取 `_backfill_derived_task_fields` 统一覆盖 `derive_cli`/`new` 并发抢插（`IntegrityError`）与 `bind_task_for_session_in_db` 的 `last_model`/`reasoning_effort` 回填，原地 `continue` 下发新模型/档位时同步更新任务记录；统一前后端与 Worker 的 `effort` 小写归一及 `model`(128) / `effort`(32) 长度约束；修复 `report_client.py` 中 Antigravity 经 CLI 切换无档位模型与 Codex `turn_context` 切换无档位模型时残留旧 `effort` 的问题；补齐 `README.md` 语音与推理强度文档及对应回归单测。

## [1.3.0] - 2026-12-21

### 新增与交互优化
- **两段式语音输入（灰色草稿 → 多轮口头纠正 → 确认定稿）**：新增 `backend/app/voice.py` 及 `/api/v1/voice/draft`、`/api/v1/voice/confirm` 接口（复用 `GEMINI_API_BASE_URL` / `GEMINI_API_KEY`，默认 `gemini-transcribe-1` 转写 + `gemini-helium` `thinkingLevel=low` 定稿），支持按 `task_id` 安全附带最近 3 轮已脱敏对话作指代参照（复用 `scorer` 敏感跳过、尾部二次复检与密钥脱敏）；内置思考段（`thought=True`）过滤、429/5xx 指数退避、单用户限流与并发信号量及请求体上限拦截；前端支持抽屉续聊与新建弹窗两段式录音，具备请求代数防串台、权限中断自动释放麦克风、Safari/iOS 真实 MIME 检测、3 分钟自动停录与随时取消能力。
- **模型与推理强度上报及续聊自动继承**：采集端（Antigravity / Claude / Codex / Grok）保留多数投票 `model_name` 不变，新增解析上报 `last_model` 与 `reasoning_effort`（统一 `(Max|Ultra|Persistent|Extra High)` 剥离与 `xhigh` 归一、防 `qwen*-max` 误切及切无档位模型自动清空残留 effort）；`ai_tasks` 与 `remote_runs` 自动增量迁移对应列，抽屉续聊与派生 CLI 跳转均默认继承上次模型与推理强度（兼容历史任务 `model_name` 归一化匹配，固定无档位模型自动禁用档位下拉）并在列表/抽屉展示微标签。
- **派生 CLI 会话过渡 loading 与自动平滑跳转**：从 Antigravity 桌面会话下发 `derive_cli` 后，旧会话抽屉进入等待过渡态并禁用旧任务的「收藏 / 完成通知」与续聊表单防误操作；服务端在收到新 CLI `session` 事件（或 Hook 上报）时秒级绑定/创建 `running` 占位任务（遵循 CST `sort_time`、不写入服务端时钟至 `last_event_at` 并同步继承 `last_model`/`reasoning_effort`/`notify_on_complete`），通过 WebSocket 通知前端自动切换至新 CLI 会话；`GET /api/v1/remote/runs` 与前端实时流同步兼容 `result_task_id`，跳转后无缝接管流式输出、步骤与停止控制；失败/中止/孤儿对账时自动清理 0 Token 纯占位避免污染统计与 AI 打分；再次打开已派生过的桌面会话时突出展示直达引导条并默认折叠重新派生表单。

### 修复与安全加固
- **Bark 通知原子防重、延迟深链补全与隔离修复**：修复 `_clear_active_run_notify` 在新行未 `flush` 时产生 `IS NULL` 误清无关 `new` / `derive_cli` 任务通知的问题，隔离 `derive_cli` 原桌面任务，并在 `db.commit()` 后经事件循环线程安全同步内存态；Worker 同步完成后再经原子条件更新消费推送以带齐 `?task=<id>` 深链与最新统计（附 8s 超时兜底），同步清理跨天 `continue` 原任务残留开关；修复离线中止 `derive_cli` 误改原桌面任务状态及重启恢复 `LiveRunState` 漏恢复 `notify_on_complete`；严格校验 Bark 响应 JSON 对象与 `code`（排除 `false == 0` 与 WAF HTML），并用 `urlsplit` 全面脱敏凭据/子路径/查询串。
- **服务端日志、登录限流与 Decision 2 脱敏补盲**：日志脱敏移至 `Formatter.format` 覆盖完整 `exc_info` 堆栈，同步接管 `uvicorn` / `uvicorn.access` / `uvicorn.error` 脱敏，`RotatingFileHandler` 轮转保持 `0o600` 权限，内存库不再误建 `./logs/app.log`；`client_ip_from_request` 强制 `ipaddress` 校验并解包 IPv4-mapped IPv6，修复限流器高基数稳态绕过 30s GC 冷却；Decision 2 脱敏覆盖下划线前缀环境变量（如 `GEMINI_API_KEY` / `PG_PASSWORD`）、数字开头混合密码与配置密钥字面替换，并在压缩后最终外发文本补跑敏感词检查消除超长会话尾部盲区。
- **前端抽屉竞态、Worker 与部署脚本修复**：修复 `openChatDrawer` 静默刷新打断加载导致 `loading` 锁死，为 `upsertRemoteRun` 增加单调序号/终态保护并为 `loadTaskRemoteRuns` 补齐 `drawerSeq` 守卫，修复新建弹窗关闭按钮尺寸；`remote_worker.py` 日志截断加线程锁与按换行切分防 UTF-8 截断，plist 设 `0o600`；`deploy_pro.sh` 停止 `source .env` 改用 `awk` 安全解析（支持无引号空格与行内注释）、`LC_ALL=C` 稳定排序且重建容器后不再多余 `restart`；`docker-compose.yml` 补齐透传 `LOGIN_*`、`REGISTER_MAX_PER_IP`、`GEMINI_DECISION_TIMEOUT`、`LOG_FILE`。

## [1.2.9] - 2026-12-21

### 修复与可观测性增强
- **服务端轮转日志与脱敏落盘**：新增 `backend/app/logging_setup.py`，按大小自动轮转落盘至 `data/logs/app.log`（默认单文件 10MB × 5 份，北京时间，内置 `SECRET_PATH` / `GEMINI_API_KEY` / `BARK_URL` / `Bearer` 脱敏过滤器），并补齐 Docker `json-file` 日志轮转上限；记录启动配置、登录失败/限流锁定、AI 打分失败/批跑汇总、续报清分、Bark 推送结果、远程 Worker 生命周期及未捕获异常栈，便于线上排查。
- **远程任务与 Bark 通知边界修复**：修复 `derive_cli` 派生任务完成时早于 `task_synced` 到达可能误绑旧桌面任务的问题；`RemoteContinueRequest.notify_on_complete` 支持显式关闭并同步复位；补齐孤儿任务对账失败通知与离线中止/下发失败开关清理；跨天兄弟行收敛代发通知时同步清除关联 `RemoteRun` 标记防重推；Bark 推送补充 HTTP 200 响应体业务 `code` 校验。
- **移动端细节与脚本修复**：修正手机端批量打分弹窗右上角关闭按钮尺寸与定位；抽屉静默刷新时同步底部「完成后 Bark 通知」复选框状态；`scripts/deploy_pro.sh --help` 不再强依赖本地 `.env`。

## [1.2.8] - 2026-12-21

### 新增与优化
- **续聊重报自动清空旧 AI 评分**：同一会话继续对话或编辑重报导致轮次/Token 实质变化时，自动清空过期的 `auto` 评分并解除旧返工关联，待后续重新打分；人工锁定评分、敏感跳过标注与无内容变化的幂等重报（如刷新价格）均保持不变。
- **云端可配置 Bark 任务完成推送（按会话手动开启）**：新增 `BARK_URL` / `BARK_GROUP` / `BARK_SOUND` / `BARK_ICON` / `DASHBOARD_PUBLIC_URL` 环境变量与后台异步推送模块 `backend/app/notifier.py`。默认所有会话不通知，支持在手机端进行中卡片、详情抽屉操作栏及远程续聊/新建弹窗按需开启；任务完成（含 Hook 上报与远程 Worker 终态，自动去重）即推送 Bark 并支持点击 `?task=<id>` 深链直达详情，触发后自动复位开关。
- **手机端批量打分确认弹窗与评分弹窗排版修复**：修复批量 AI 打分弹窗内复选框长文案在移动端水平溢出的问题，优化统计卡片与底部按钮的移动端自适应布局。

## [1.2.7] - 2026-12-21

### 安全与优化
- **云端登录/注册双层防爆破与接口加固**：新增内存滑动窗口限流与临时锁定（同 IP+账号 15 分钟失败 5 次锁 15 分钟、同 IP 全局 15 分钟失败 15 次锁 15 分钟、注册频率限制，触发返回 `429` + `Retry-After`；仅在直连来自可信反向代理时读取 `X-Real-IP` 防伪造，内置键数上限防内存膨胀）；新增 `ENABLE_DOCS` 开关默认关闭 `/docs` 与 `/openapi.json`；前端登录表单完善非 JSON `429` 限流提示。
- **Decision 2 脱敏扩面与防误伤精校**：覆盖 PEM 私钥、带密码 URI/DSN、Webhook/Bark 密钥、`SECRET_PATH` 与 `/sec_...`、云厂商 AK/Token、JWT、`Bearer/Basic`、多行及行内 `Cookie`、敏感键值、本机路径用户名（含裸主目录）、公网 IPv4（保留回环与内网段）、邮箱（保留常见 Git SSH 远端）、手机/座机、身份证、统一社会信用代码/税号、Luhn 校验银行卡（不误伤普通数字 ID）及中国车牌。
- **敏感/隐私会话本地跳过与云端风控兜底标注**：新增 `AI_SCORE_SENSITIVE_WORKSPACES`（默认空，按需配置）与 `AI_SCORE_SENSITIVE_KEYWORDS` 配置，事前本地预判敏感工作区、高敏财税/证件/医疗隐私与高风险话题直接标为 `score_source="skipped"` 不外发（含阶段 2 跨会话候选正文复检），事后云端内容风控拦截自动兜底标注 `skipped`（精准区分 Key/IP 封禁）；前端补齐「已跳过」琥珀徽标、独立筛选、详情/弹窗原因说明、「取消跳过」与手动打分覆盖。

## [1.2.6] - 2026-12-20

### 优化
- **默认时间排序改为按完成时间倒序**：任务列表默认排序与点击「时间」列排序均改为按完成时间（`task_date + end_time`，同分钟按精确开始时间与 ID 兜底，兼容历史跨天 `MM-DD HH:MM` 格式），刚完成的长会话会立刻排在最上方（进行中任务仍自动置顶）。

## [1.2.5] - 2026-12-20

### 调整
- **取消测试/探针会话强制跳过**：批量 AI 打分不再无条件跳过短测试、暗号或探针会话，未勾选「跳过极轻小任务（权重 0.25×）」时所有有实质对话内容的会话均参与打分，并统一以 `0.25×` 极轻权重计入规模加权均分。

## [1.2.4] - 2026-12-20

### 优化与修复
- **6 档规模加权评分体系（大问题高权、小问题低权）**：全局 KPI、汇总报表与模型排名从原纯按轮数加权（`0.25×–2.5×`）升级为按 `output_tokens`、`cost` 与 `rounds` 综合规模 6 档加权（极轻 `0.25×` / 轻量 `0.5×` / 常规 `1.0×` / 中大型 `2.0×` / 重型 `3.0×` / 超大型 `4.0×`），SQL `WEIGHT_EXPR` 与 Python `calc_score_weight` 严格等价；多轮极低产出测试会话不再拿到高权重，少轮高复杂度大工程自动上浮至 `2×–4×`。
- **AI 打分策略校准与超长/跨天边界修复**：
  - **跨天拆分收尾拼接与截断防护**：前一天结尾停在工具调用/未回完且次日存在同根无新提问 `(续)` 收尾段时，打分前自动按 `raw_session_id` 与自然日连续性合并次日交付回复；非跨天健康半轮截断自动标注 `采集截断` 并避免按交付失败重罚。
  - **超长会话全量用户轨迹压缩**：超过 32KB 预算时改为优先全量保留全部 `[User]` 消息与尾 4 轮完整 `[Assistant]` 回复，中间 AI 回复压为头尾摘要，不再丢失长对话中间的用户纠错与情绪变化（修复 `_clip_head_tail` 短限长边界）。
  - **消除单轮虚高与 2–3 轮直给交付倒挂**：收紧单轮无反馈封顶（极轻/轻量 `<= 7.8`、重型单轮 `<= 8.2`），并对 2–3 轮无返工高质量交付采用均衡权重（`0.45*sat + 0.55*qual`）；区分正常业务追问与真实 AI 返工，返工采用温和分层扣分并保持严重分支上限严于轻度分支。
  - **跨会话召回平衡与测试探针过滤**：阶段 1 `is_followup_fix` 召回阈值回调至 `0.42` 交由阶段 2 四分类严格裁决；批量预览与批跑自动跳过极低产出的测试/暗号/问候与自动化回归探针会话，避免污染模型均分。

## [1.2.3] - 2026-12-20

### 优化与美化
- **远程执行默认权限改为 `auto` 且模型与推理强度彻底分开配置**：新建任务弹窗、抽屉续聊面板、服务端请求模型与 Worker 默认配置统一以 `auto` 为默认权限模式；Antigravity（默认 `gemini-4-neon` + `high`）与 Codex（默认 `gpt-6.3-astra` + `xhigh`）均将「模型」与「推理强度」拆分为两个独立下拉，按所选模型动态联动可用档位（固定无档位模型如 Orchestrator 自动置灰提示）并完整透传 `--model` 与 `--effort` / `-c model_reasoning_effort`。
- **远程执行 UI 精修与移动端专项适配（基于 Unslop 暖纸体系）**：
  - 统一顶栏在线状态、抽屉续聊面板、新建任务弹窗与实时执行流卡至整站暖纸灰令牌（修复原 `var(--bg)` 缺省变量与 Tailwind 硬编码色，去除圆点发光光晕与冗余胶囊，归整 4px 间距栅格与嵌套圆角，弹窗头尾补齐 hairline 分隔，新增 `<kbd>` 快捷键键帽与 IME 安全回车守卫）。
  - 抽屉与弹窗统一采用三列响应式参数网格（桌面三列“模型 | 推理强度 | 权限模式”，手机端 `<= 680px` 自动切换为“模型通栏 + 推理强度/权限模式双列”、快捷目录芯片截断防溢出、目录标签不竖折、动作栏与弹窗底部按钮满宽等宽易触控、顶栏在线胶囊紧凑不换行）。
- **修复远程实时流渲染崩溃**：补齐 Vue `setup()` 中 `renderMarkdown` 导出，修复远程新建与续聊收到流式正文输出或打开含远程记录的任务抽屉时抛出 `renderMarkdown is not a function` 的阻断 Bug。

## [1.2.2] - 2026-12-20

### 优化与修复
- **Antigravity 桌面端派生 CLI 改本地 `transcript.jsonl` 指针优先**：同机续跑桌面端会话时，服务端下发 `source_session_id` / `raw_user_prompt` 并保留摘要兜底，本机 Worker 检测到非空 `~/.gemini/antigravity/brain/<id>/.system_generated/logs/transcript.jsonl` 时直接传极简会话指针并附带 `--add-dir <brain_dir>` 供 `agy` CLI 按需读取完整原日志与产物（含路径与软链穿越防呆）；跨设备或本地日志缺失时自动回退摘要。
- **远程面板模型与推理档位下拉选 + Codex `effort` 透传**：抽屉续聊与远程新建弹窗改为支持搜索与自定义输入的下拉选，Antigravity 默认选中 `gemini-4-neon-high`（`Gemini 4 Neon (High)`），Codex 默认选中 `gpt-6.3-astra` 与 `xhigh` 档位并通过 `-c model_reasoning_effort=<effort>` 透传；压缩 `/compact` 保持原会话模型不切换，修复新建弹窗设备列表冷启动异步竞态与重开覆写清空模型的问题，并统一校验服务端与 Worker 的 `model`/`effort` 参数与 `/goal`、`/compact` 词边界。
- **AI 跨会话打分四分类甄别与单轮权重校准**：
  - 跨会话归因新增 `followup_type` 四分类（`defect_fix` / `iterative_refinement` / `new_feature` / `continuation`），仅确凿 `defect_fix`（类型置信度 `>= 0.65`、归因置信度 `>= 0.78`、严重度 `>= 0.50`）才扣前置分（`1.0–2.5` 分），不再把需求迭代、新模板调整、UI 打磨、新功能补充误当返工扣分。
  - 候选召回排除跨天 `(续)` 同根会话并按 `workspace_path` 隔离不同项目（兼容 Mac/Win 同仓库名）、延迟按需加载 `messages_json`；归因输入补充后置会话 AI 最终排查结论；重评前置任务时自动清洗失效旧 `followup_fixes`。
  - 撤销修复会话评分时同步解绑前置会话连带扣分（前端联动刷新列表），解绑或重评已有返工项不再误复活人工任务已忽略的 `needs_review` 提醒。
  - 无用户反馈且无返工的高质量单轮会话权重调整为 `0.15 * sat + 0.85 * qual`（上限仍为 `8.5`），减少被默认中档满意度拖进「中」档的误判。

## [1.2.1] - 2026-12-20

### 优化与修复
- **两阶段并发批量 AI 打分**：`BatchScoreManager` 升级为两阶段并发流水线——阶段 1 分片加载对话并按 `GEMINI_DECISION_CONCURRENCY`（默认 `3`，`.env.example` 与 `docker-compose.yml` 可配置）并发调用 Decision 2、由单一协调线程顺序写 SQLite 避免锁竞争，遇到 `429 / 5xx` 或临时超时自动指数退避重试；阶段 2 按时间正序仅对命中 `is_followup_fix` 的少量会话执行跨会话返工归因与扣分，兼顾吞吐与上游稳定性。
- **基于 699 条实测数据的打分策略校准**：
  - 跳过仅含 `/compact` 等纯斜杠命令的单轮控制会话，避免误打低分污染均分。
  - 修复跨天复用会话反复发送同一短指令（如多次「同步」）被误判为多轮正向反馈的问题（去重独立用户提问 `≤1` 时按无反馈处理并设 `8.5` 分上限）。
  - 校准 `output_quality` 与 `user_satisfaction` 题干：简短精确答复简单/约束性问题不再因字数短被误扣，满分档仅留给低摩擦顺畅交付，同时对高置信 AI 返工保留温和分层折损。
  - 跨会话返工归因明确排除外部第三方风控/网络故障等非代码缺陷，置信度阈值微调至 `0.68`。
- **合并体检与前端交互修复**：
  - 修复批量弹窗 `:close-on-click-modal` 误判 `batchScore.stage !== 'running'`（改为 `batchScore.job.status !== 'running'`），进度视图支持阶段 1 / 阶段 2 独立进度条与后台持续运行说明，启动接口即返回并发数，轮询遇偶发网络错误自动退避重试；后端中止批量任务时立即释放线程池并跳过未提交落库。
  - 修复 `GEMINI_DECISION_CONCURRENCY` / `GEMINI_DECISION_TIMEOUT` 环境变量为空字符串时启动报错的边界问题。
  - 修复详情抽屉静默刷新（进行中轮询或远程续聊完成后）无条件覆盖 `scoreDrafts` 导致拖拽评分滑块中途回弹的问题（仅在非拖拽态同步）。
  - 修复登录过期 / 退出登录（`requireLogin`）未停止批量打分轮询定时器并关闭弹窗的遗漏。
- **文档同步**：补齐 `README.md` 中的 1–10 精细评分、多轮加权均分、Gemini Decision 2 配置项与 `/ai-score/*` 接口说明。

## [1.2.0] - 2026-12-20

### 新增与优化
- **本机反连 Worker 远程任务执行**：新增纯 Python 3 标准库脚本 `scripts/remote_worker.py`（内置 RFC 6455 WebSocket 客户端、指数退避重连与断线事件缓冲续传、工作目录白名单、`allow_bypass_permissions` 默认关闭、自动清理 `SSH_*` 环境变量复用系统 Keyring），支持 Antigravity（`agy`）、Codex（含 Windows Store 注册表探测与 macOS ChatGPT 内置 CLI 探测）、Claude Code、Grok 远程新建与续聊，并提供 macOS `LaunchAgent`（`Aqua` 会话）与 Windows 交互登录计划任务安装。
- **服务端远程调度与流式协议**：新增 `backend/app/remote.py` 与 `/api/v1/worker/ws`、`/api/v1/remote/ws`、`/api/v1/remote/devices`、`/api/v1/remote/runs`、`/api/v1/tasks/{id}/remote/continue`、`/api/v1/remote/runs/{id}/abort` 接口；支持 WebSocket 首帧 `auth` 鉴权、多账号隔离、同会话并发互斥、断线续传去重、工具步骤按 `step_id` 原地去重更新、Windows 进程树强杀与单轮超时兜底、重启孤儿对账及完成态收敛；Antigravity 桌面端会话自动携带历史上下文在原目录派生新 CLI 会话继续，通过 `result_task_id` 支持直达派生会话。
- **Antigravity `/compact` 压缩与 `/goal` 长任务模式**：新增严格白名单 `slash_command`（`compact` / `goal`，仅限 Antigravity）；详情抽屉提供独立「压缩 /compact」按钮（附带冷启动未触发 `checkpoint` 的止损保护）与「/goal 模式」开关（默认 4 小时超时），远程新建弹窗同步支持 `/goal` 长任务模式。
- **前端远程 UI 与会话元数据采集**：顶栏新增在线设备指示，抽屉新增远程续聊实时 Markdown / 工具步骤流与停止生成控制，新增远程新建任务弹窗；`report_client.py` 扩展上报 `raw_session_id`、`workspace_path`、`client_kind`（公开分享接口隔离本地路径），`database.py` 启动自动迁移新增列与 `remote_runs` 审计表。

## [1.1.0] - 2026-12-20

### 新增与优化
- **Gemini Decision 2 手动与批量 AI 打分**：新增 `backend/app/scorer.py`（纯 Python 标准库调用 `/v1beta/decisions`，自动脱敏密钥/Token/手机号/身份证并折叠工具调用噪音），支持单条手动触发与按筛选范围批量异步打分（含预估费用/条数预览、实时进度、单活防重入与中途取消）。
- **1–10 分制拖拽评分与人工保护**：列表评分胶囊弹窗与详情抽屉常驻升级为原生 1–10 分拖拽条与刻度直点，区分「人工锁定 / AI 评分」来源徽章；人工评分绝不被上报或 AI 批跑覆盖，支持随时一键「撤销打分」归回未评并交由 AI 批跑；历史三档评价自动迁移为 `10.0 / 5.5 / 1.0` 并标记人工锁定。
- **跨会话后验返工降分**：依据开场 1–2 轮提问识别后续排障/修复会话，在近 72 小时前置候选中归因引入缺陷的前置会话；前置为 AI 评分时自动叠加返工扣分并留痕可跳转，前置为人工锁定时不改分仅挂待复核提醒（支持忽略）。
- **多轮加权平均分**：全局 KPI、汇总报表与模型排名改用阶梯多轮加权均分（1 轮轻任务 `0.25×`、重型单轮与 2–3 轮 `1.0×`、4–7 轮 `1.5×`、8–15 轮 `2.0×`、16+ 轮 `2.5×`），tooltip 同步展示简单均分对照；批量打分自动跳过无用户提问的跨天续接残片。
- **配置与筛选增强**：`.env.example` 与 `docker-compose.yml` 新增 `GEMINI_API_BASE_URL`、`GEMINI_API_KEY`、`GEMINI_DECISION_MODEL`；列表新增按 `score` 排序与 `score_source`（人工 / AI / 未评分 / 含返工与待复核）筛选。

## [1.0.1] - 2026-12-19

### 修复
- 空闲会话对账收敛旧会话 `S` 时改用 `S` 自身时间戳（`max(last_modified_time, last_start)`），并在上报前复查 `hook_active.json` 确认未续跑，避免借用当前会话时间误抬高 `last_event_at`。
- `_cleanup_stale_split_rows` 增加 `exclude_sids` 跳过同批目标 `session_id`，与 `_settle_sibling_running_rows` 保持一致防唯一约束冲突。
- `_is_agy_rolled_back_empty_in_roots` 按根目录独立核对 `brain` 与 `.db` 状态，避免跨根目录新建尚未落盘 `.db` 时误判回滚。
- `MODEL_PRICING` 补充 `gemini-helium` 统一映射为 `Gemini 4 Helium`，并对齐 `gemini-4-carbon`、`gemini-4-argon` 静态兜底价至 `(4.00, 4.00, 4.00, 0.20, 20.00)`。

## [1.0.0] - 2026-12-19

首个正式定版版本。

### 修复
- 修复跨天会话首轮 `finish` 同批上报 `[父行, 当日行]` 且当日 0 Token 纯占位仍为 `running` 时，`_settle_sibling_running_rows` 未 `flush` 删除即重新 `INSERT` 导致的 HTTP 500（`UNIQUE constraint failed`）。
- 统一 `gemini-4-helium` 展示名为 `Gemini 4 Helium`（与 `Gemini 4 Neon / Carbon / Hydrogen / Argon` 对齐），并在前端色板 `MODEL_SLOT` 中固定槽位 `9`。

### 新增与优化
- 新增版本管理：`VERSION` 文件（`1.0.0`）、`/api/v1/health` 与 `/api/v1/meta` 返回 `version`、FastAPI OpenAPI 版本联动、前端顶栏版本徽章及 `report_client.py --version`。
- 扩展 Antigravity 空闲会话自动对账：跨 `AGY_ROOTS` 主键点查 `conversation_summaries.db`，自动收敛漏触发 `Stop` 的空闲会话与回滚/已删空占位。
- `report_client.py` 静态 `MODEL_PRICING` 补充 `gemini-4-neon`、`gemini-4-hydrogen`、`gemini-4-helium` 离线兜底单价；Hook worker 报错日志补充 `session_id` 前 8 位便于排障。

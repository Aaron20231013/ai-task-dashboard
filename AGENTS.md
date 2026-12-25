# AGENTS.md

本项目是个人 AI 任务看板与云端对话复盘系统（FastAPI + SQLite + 单页 Vue 3），详细功能与采集口径见 `README.md`。本文件面向 AI 代理，提供高频运维命令与执行环境约束，避免重复探查与无效试错。

## 关键路径

- `scripts/report_client.py`：本地会话采集与云端幂等上报脚本（仅依赖 Python 3 标准库）。
- `scripts/remote_worker.py`：本机反连云端看板执行远程续聊/新建任务的常驻 Worker（仅依赖 Python 3 标准库）。
- `scripts/deploy_pro.sh`：同步代码到远程并通过 `docker compose` 部署（默认排除 `.env`，仅显式传 `--sync-env` 时才备份并同步 `.env`）。
- `VERSION` / `CHANGELOG.md`：语义化版本号单一来源（服务端、前端、`report_client.py --version` 共用）与更新日志。
- `.env`：仓库根目录本地敏感配置（`AI_STATS_SERVER_URL`、`SECRET_PATH`、`DEPLOY_HOST`、`GEMINI_API_BASE_URL`、`GEMINI_API_KEY` 等，已 gitignore，**不要读取并输出其密钥或提交到仓库**；多机开发时常规部署默认保留远端 `.env`，避免互相覆盖）。
- `~/.config/ai-task-dashboard/auth.json`：本机已保存的看板登录令牌（不要输出内容）。
- `~/.config/ai-task-dashboard/hook_config.json` / `hook_sync.log`：实时同步 Hook 的本地开关配置与滚动日志。
- `~/.config/ai-task-dashboard/worker_config.json` / `remote_worker.log`：远程执行 Worker 的本机白名单配置与运行日志。
- `data/logs/app.log`（云端 `<DEPLOY_APP_DIR>/data/logs/app.log`）：服务端持久化轮转日志（默认 10MB × 5 份，北京时间，自动脱敏），排查登录限流、AI 打分失败、Bark 推送与远程 Worker 异常时优先查阅。
- `tests/`：服务端接口与上报客户端单元测试。

## 高频命令速查

### 1. 同步本机数据到云端

```bash
# 同步今天（--since 与 --until 默认均为北京时间当天）
python3 scripts/report_client.py

# 同步指定区间（如同步某月至今，--until 可省或显式传当天）
python3 scripts/report_client.py --since 2026-12-01 --until 2026-12-17

# 仅本地试采集并打印汇总，不上报（无需登录）
python3 scripts/report_client.py --since 2026-12-01 --dry-run

# 强制刷新在线模型价格缓存后再上报
python3 scripts/report_client.py --since 2026-12-01 --update-pricing

# 查看实时同步 Hook 状态 / 按需安装或卸载指定工具（必须显式传 --tool，自动备份原配置）
python3 scripts/report_client.py --hook-status
python3 scripts/report_client.py --install-hooks --tool antigravity
python3 scripts/report_client.py --uninstall-hooks --tool antigravity

# 查看客户端版本号
python3 scripts/report_client.py --version
```

说明：
- 收到“同步今天 / 同步 X 月数据到云端”等请求时，直接按北京时间计算起止日期并执行上述命令，无需先读 `README.md`、查 `--help` 或通读 `report_client.py`。
- 上报按 `(工具, 会话 ID)` 幂等更新，不会覆盖 Web 端修改过的标题、评价、评语、收藏和分享状态。
- 检查 Codex 自动上报时，先执行 `python3 scripts/report_client.py --hook-status` 确认安装与开关，再确认 Codex 的 Hook 信任状态。即使显示“已安装: 是 | 配置开关: 开”，仍需在 Codex CLI 的 `/hooks` 中授权 `UserPromptSubmit`、`Stop`、`Interrupt`、`SessionEnd` 四个调用 `report_client.py` 的 Hook。也可用 `codex app-server --stdio` 的 `hooks/list` 接口（`initialize` 时启用 `experimentalApi`，传入 `cwds: [当前项目绝对路径]`）只读核对四个 Hook 均为 `enabled: true`、`trustStatus: trusted`。
- macOS 终端找不到 `codex` 时，使用 `"/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex" -C "$PWD"`。授权后直接发起一轮测试，执行 `rg '\[codex/' ~/.config/ai-task-dashboard/hook_sync.log | tail -10` 确认 `start -> running`、`finish -> completed` 的成功记录，并核对云端看板。2026-12-21 实测授权后已有桌面端可直接自动上报，无需重启。完整步骤见 `README.md` 的“Codex Hook 授权与验证”。

### 2. 部署与测试

```bash
# 本地单测（Windows 下用 .venv\Scripts\python.exe）
.venv/bin/python -m unittest discover -s tests -v
node --test tests/dashboard-data.test.mjs

# 常规部署（默认仅同步代码、保留远端 .env；仅依赖变更时加 --build；无 rsync 的 Windows 环境可 scp 同步改动文件后 restart / recreate，切勿随意覆盖远端 .env）
./scripts/deploy_pro.sh

# 首次部署或明确需要推送本地 .env 到远端时（自动先备份远端 .env 并拦截缺失的非空键；确需删键时用 --force-sync-env）
./scripts/deploy_pro.sh --sync-env
```

说明：
- 常规代码发布不要传 `--sync-env`，防止本机未同步的 `.env` 冲掉远端 `GEMINI_API_KEY` 等线上密钥。
- 直接修改远端 `.env` 后必须执行 `docker compose up -d --no-build` 重建容器才会生效（单独 `docker compose restart` 不会重新加载 `.env`）。

## 执行环境约束（避免沙盒卡顿与重试）

以下命令需要访问工作区外的宿主机目录或外网/SSH，**不要先在受限沙盒中试跑**，直接请求非沙盒执行：

1. **`python3 scripts/report_client.py`（含 `--dry-run`）**：需读取 `~/.config/ai-task-dashboard/`、`~/.gemini/`、`~/.claude/`、`~/.codex/`、`~/.grok/` 及请求云端看板与 `models.dev`。若在沙盒中试跑，因无法读取 `auth.json`，脚本会误判未登录并卡在交互式登录提示等待 stdin 输入。
2. **Git 写操作与远端交互（`git add` / `git commit` / `git fetch` / `git pull` / `git push`）**：沙盒会阻止写入 `.git/index.lock`、`.git/FETCH_HEAD` 与 SSH/HTTPS 联网。
3. **`./scripts/deploy_pro.sh`**：需通过 SSH 和 `rsync` 连接远端部署机。

耗时参考：单月上报通常需 10–30 秒（批量分片上传），建议 `WaitMsBeforeAsync` 设为 10000ms 并配合 `NotificationTimeoutSeconds`，避免误判挂起。

## 改动规范

- 修改 `backend/`、`frontend/`、`scripts/report_client.py` 或 `scripts/remote_worker.py` 后，提交前先运行 `.venv/bin/python -m unittest discover -s tests -v` 与 `node --test tests/dashboard-data.test.mjs`。
- `report_client.py` 与 `remote_worker.py` 必须保持仅依赖 Python 3 标准库，不引入第三方包。

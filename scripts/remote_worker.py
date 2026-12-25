#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AI Task Dashboard 本机反连 Worker（纯 Python 3 标准库，无第三方依赖）

工作原理：
  - 常驻在本机桌面登录会话中（Windows 交互计划任务 / macOS LaunchAgent Aqua 会话），
    自动复用系统 Keyring 中的 Antigravity / Codex 等登录态，避免 SSH 触发账号分裂。
  - 读取 ~/.config/ai-task-dashboard/auth.json 的长期客户端令牌，主动向云端看板建立
    WSS/WS 长连接（/api/v1/worker/ws），接收远程续聊/新建指令并实时回传流式输出。
  - 网络闪断或服务端重启时自动指数退避重连，正在运行的本地子进程不中断并缓存事件，
    重连后按序号补发；每轮执行结束后自动调用 report_client.py 精准同步完整会话与费用。

常用命令：
  python3 scripts/remote_worker.py                    # 前台启动反连 Worker
  python3 scripts/remote_worker.py --status           # 检查配置、令牌与已探测到的本机 CLI
  python3 scripts/remote_worker.py --init-config      # 生成默认 worker_config.json
  python3 scripts/remote_worker.py --install-service  # 安装开机自启（macOS LaunchAgent / Windows 计划任务）
  python3 scripts/remote_worker.py --uninstall-service
"""
import argparse
import base64
import collections
import glob
import hashlib
import json
import os
import platform
import plistlib
import re
import shutil
import signal
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import report_client  # noqa: E402

WORKER_CONFIG_FILE = Path(os.path.expanduser("~/.config/ai-task-dashboard/worker_config.json"))
WORKER_LOG_FILE = Path(os.path.expanduser("~/.config/ai-task-dashboard/remote_worker.log"))
WORKER_LAUNCHD_LOG_FILE = Path(os.path.expanduser("~/.config/ai-task-dashboard/remote_worker.launchd.log"))
MAC_LAUNCH_AGENT_LABEL = "com.ai-task-dashboard.remote-worker"
MAC_LAUNCH_AGENT_PLIST = Path(os.path.expanduser(f"~/Library/LaunchAgents/{MAC_LAUNCH_AGENT_LABEL}.plist"))
WIN_TASK_NAME = "AITaskDashboardRemoteWorker"

MAX_JOB_BUFFER = 2000
MAX_LOG_BYTES = 512 * 1024
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def default_worker_config() -> Dict[str, Any]:
    return {
        "enabled": True,
        "device_name": "",
        "allowed_workspace_roots": ["~/IdeaProjects", "~/Documents"],
        "default_permission_mode": "auto",
        "allow_bypass_permissions": False,
        "max_concurrent_runs": 2,
        "heartbeat_sec": 20,
        "turn_timeout_sec": 3600,
        "goal_timeout_sec": 14400,
        "sync_after_run": True,
        "sync_delay_sec": 1.5,
        "tools": {
            "antigravity": {"enabled": True, "bin": ""},
            "codex": {"enabled": True, "bin": ""},
            "claude": {"enabled": True, "bin": ""},
            "grok": {"enabled": True, "bin": ""},
        },
    }


def load_worker_config(path: Optional[Path] = None) -> Dict[str, Any]:
    cfg_path = path or WORKER_CONFIG_FILE
    base = default_worker_config()
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if k == "tools" and isinstance(v, dict):
                        for tk, tv in v.items():
                            if isinstance(tv, dict):
                                merged = dict(base["tools"].get(tk, {"enabled": True, "bin": ""}))
                                merged.update(tv)
                                base["tools"][tk] = merged
                    else:
                        base[k] = v
        except (OSError, ValueError):
            pass
    return base


def save_worker_config(cfg: Dict[str, Any], path: Optional[Path] = None) -> Path:
    cfg_path = path or WORKER_CONFIG_FILE
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return cfg_path


def redact_url_secret(url: str) -> str:
    """脱敏 URL 中位于 /api/ 之前的隐藏路径前缀（如 SECRET_PATH）与敏感凭据"""
    raw = (url or "").strip()
    if not raw:
        return raw
    try:
        parsed = urllib.parse.urlsplit(raw)
    except Exception:
        return raw
    netloc = parsed.netloc
    if "@" in netloc:
        _, host_part = netloc.rsplit("@", 1)
        netloc = f"***@{host_part}"
    path = parsed.path or ""
    api_idx = path.find("/api/")
    if api_idx > 0:
        path = "/<redacted>" + path[api_idx:]
    elif "/sec_" in path:
        parts = [("<redacted>" if seg.startswith("sec_") else seg) for seg in path.split("/")]
        path = "/".join(parts)
    query = "<redacted>" if parsed.query else ""
    return urllib.parse.urlunsplit((parsed.scheme, netloc, path, query, ""))


_LOG_LOCK = threading.Lock()


def log_worker(msg: str, level: str = "INFO", log_file: Optional[Path] = None) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] [{level}] {msg}"
    try:
        if sys.stdout and sys.stdout.isatty():
            print(line, flush=True)
    except Exception:
        pass
    lf = log_file or WORKER_LOG_FILE
    with _LOG_LOCK:
        try:
            lf.parent.mkdir(parents=True, exist_ok=True)
            if lf.is_file() and lf.stat().st_size > MAX_LOG_BYTES:
                data = lf.read_bytes()[-MAX_LOG_BYTES // 2:]
                nl = data.find(b"\n")
                if nl >= 0 and nl + 1 < len(data):
                    data = data[nl + 1:]
                lf.write_bytes(data)
            with lf.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
            if os.name != "nt":
                try:
                    os.chmod(lf, 0o600)
                except OSError:
                    pass
        except OSError:
            pass


# ==================== 工作目录安全校验 ====================

def _norm_path_for_compare(p: str) -> str:
    real = os.path.realpath(os.path.expanduser(p))
    return os.path.normcase(os.path.normpath(real))


def validate_workspace_path(workspace_path: str, allowed_roots: List[str]) -> Tuple[bool, str]:
    """
    严格校验目标工作目录存在且位于白名单根目录内，防御路径穿越与前缀伪装（如 IdeaProjects2）。
    """
    raw = (workspace_path or "").strip()
    if not raw:
        return False, "未指定工作目录"
    expanded = os.path.expanduser(raw)
    if not os.path.isdir(expanded):
        return False, f"工作目录不存在：{expanded}"
    real_target = os.path.realpath(expanded)
    cmp_target = os.path.normcase(os.path.normpath(real_target))

    roots = [r for r in (allowed_roots or []) if isinstance(r, str) and r.strip()]
    if not roots:
        return False, "本机 worker_config.json 未配置 allowed_workspace_roots 白名单"

    for root in roots:
        root_exp = os.path.expanduser(root.strip())
        if not os.path.exists(root_exp):
            continue
        cmp_root = _norm_path_for_compare(root_exp)
        try:
            if os.path.commonpath([cmp_target, cmp_root]) == cmp_root:
                return True, real_target
        except ValueError:
            # Windows 跨盘符会抛 ValueError，直接跳过该根目录
            continue
    return False, f"工作目录不在本机允许的白名单根目录内：{real_target}"


def expand_existing_roots(allowed_roots: List[str]) -> List[str]:
    out = []
    for root in allowed_roots or []:
        if not isinstance(root, str) or not root.strip():
            continue
        exp = os.path.expanduser(root.strip())
        if os.path.isdir(exp):
            out.append(os.path.realpath(exp))
        else:
            out.append(exp)
    return out


# ==================== 环境与本机 CLI 自动探测 ====================

def build_clean_env() -> Dict[str, str]:
    """清理 SSH 会话变量避免触发 agy 文件凭据回退，并补齐常见 CLI 安装路径"""
    env = dict(os.environ)
    for key in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"):
        env.pop(key, None)
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "1"
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")

    extra_dirs = []
    home = os.path.expanduser("~")
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
        extra_dirs.extend([
            os.path.join(local_app, "agy", "bin"),
            os.path.join(home, ".grok", "bin"),
            os.path.join(home, ".local", "bin"),
        ])
    else:
        extra_dirs.extend([
            os.path.join(home, ".local", "bin"),
            os.path.join(home, ".grok", "bin"),
            "/opt/homebrew/bin",
            "/usr/local/bin",
        ])

    cur_path = env.get("PATH", "")
    parts = [p for p in cur_path.split(os.pathsep) if p]
    existing_norm = {os.path.normcase(p) for p in parts}
    add = [d for d in extra_dirs if os.path.isdir(d) and os.path.normcase(d) not in existing_norm]
    if add:
        env["PATH"] = os.pathsep.join(add + parts)
    return env


def _probe_version(bin_path: str, env: Dict[str, str]) -> str:
    try:
        res = subprocess.run(
            [bin_path, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=4,
            env=env,
        )
        text = (res.stdout or res.stderr or "").strip().splitlines()
        return text[0][:64] if text else ""
    except Exception:
        return ""


def find_tool_binary(source: str, configured_bin: str = "", env: Optional[Dict[str, str]] = None) -> str:
    if configured_bin:
        exp = os.path.expanduser(configured_bin)
        if os.path.isfile(exp):
            return exp
        found = shutil.which(configured_bin, path=(env or os.environ).get("PATH"))
        if found:
            return found

    path_str = (env or os.environ).get("PATH")
    home = os.path.expanduser("~")

    if source == "antigravity":
        found = shutil.which("agy", path=path_str)
        if found:
            return found
        cands = (
            [os.path.join(os.environ.get("LOCALAPPDATA", ""), "agy", "bin", "agy.exe")]
            if os.name == "nt"
            else [os.path.join(home, ".local", "bin", "agy"), "/usr/local/bin/agy"]
        )
        return next((c for c in cands if c and os.path.isfile(c)), "")

    if source == "codex":
        found = shutil.which("codex", path=path_str)
        if found:
            return found
        if os.name == "nt":
            # WindowsApps 目录默认拒绝列举，优先通过当前用户注册表 AppModel 定位商店版 Codex 内置 codex.exe
            reg_cands = []
            try:
                import winreg
                subkey = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as k:
                    idx = 0
                    while True:
                        try:
                            pkg_name = winreg.EnumKey(k, idx)
                            idx += 1
                        except OSError:
                            break
                        if pkg_name.startswith("OpenAI.Codex_"):
                            try:
                                with winreg.OpenKey(k, pkg_name) as pk:
                                    folder, _ = winreg.QueryValueEx(pk, "PackageRootFolder")
                                    cand = os.path.join(folder, "app", "resources", "codex.exe")
                                    if os.path.isfile(cand):
                                        reg_cands.append((pkg_name, cand))
                            except OSError:
                                pass
            except Exception:
                pass
            if reg_cands:
                reg_cands.sort(key=lambda item: item[0], reverse=True)
                return reg_cands[0][1]
            matches = sorted(
                glob.glob(r"C:\Program Files\WindowsApps\OpenAI.Codex_*\app\resources\codex.exe"),
                reverse=True,
            )
            if matches:
                return matches[0]
        else:
            cands = [
                "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
                "/Applications/Codex.app/Contents/Resources/codex",
                os.path.join(home, ".local", "bin", "codex"),
            ]
            return next((c for c in cands if os.path.isfile(c)), "")
        return ""

    if source == "claude":
        found = shutil.which("claude", path=path_str)
        if found:
            return found
        cands = [
            os.path.join(home, ".local", "bin", "claude.exe" if os.name == "nt" else "claude"),
            os.path.join(home, ".claude", "local", "claude"),
        ]
        return next((c for c in cands if os.path.isfile(c)), "")

    if source == "grok":
        found = shutil.which("grok", path=path_str)
        if found:
            return found
        cands = [os.path.join(home, ".grok", "bin", "grok.exe" if os.name == "nt" else "grok")]
        return next((c for c in cands if os.path.isfile(c)), "")

    return ""


def discover_tools(cfg: Dict[str, Any], env: Optional[Dict[str, str]] = None, probe_ver: bool = True) -> List[Dict[str, Any]]:
    env = env or build_clean_env()
    tools_cfg = cfg.get("tools") or {}
    out = []
    for source in ("antigravity", "codex", "claude", "grok"):
        entry = tools_cfg.get(source) or {}
        if not entry.get("enabled", True):
            continue
        bin_path = find_tool_binary(source, str(entry.get("bin") or ""), env=env)
        if not bin_path:
            continue
        ver = _probe_version(bin_path, env) if probe_ver else ""
        out.append({
            "source": source,
            "available": True,
            "version": ver,
            "bin_path": bin_path,
            "supports_continue": True,
        })
    return out


# ==================== 四工具 CLI 命令构造与流解析 ====================

_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SAFE_CLI_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,127}$")
_SAFE_EFFORT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
_AGY_EFFORT_WHITELIST = {"none", "low", "medium", "high", "xhigh", "max"}
_SLASH_COMPACT_PREFIX_RE = re.compile(r"^/compact(?:\s+|$)", re.IGNORECASE)
_SLASH_GOAL_PREFIX_RE = re.compile(r"^/goal(?:\s+|$)", re.IGNORECASE)


def resolve_local_desktop_handoff(
    source_session_id: str,
    *,
    desktop_root: Optional[str] = None,
) -> Optional[Tuple[str, str]]:
    """
    校验并返回本机 Antigravity 桌面端原会话的 (brain_dir, transcript_path)。
    仅当会话 ID 合法且 transcript.jsonl 真实路径仍在会话目录内且非空时返回，防止路径/软链穿越。
    """
    sid = (source_session_id or "").strip()
    if not sid or sid in (".", "..") or not _SAFE_SESSION_ID_RE.match(sid):
        return None
    root_dir = os.path.expanduser(desktop_root or "~/.gemini/antigravity")
    brain_root = os.path.realpath(os.path.join(root_dir, "brain"))
    if not os.path.isdir(brain_root):
        return None
    candidate_dir = os.path.realpath(os.path.join(brain_root, sid))
    cmp_root = _norm_path_for_compare(brain_root)
    cmp_cand = _norm_path_for_compare(candidate_dir)
    try:
        if os.path.commonpath([cmp_cand, cmp_root]) != cmp_root or cmp_cand == cmp_root:
            return None
    except ValueError:
        return None
    if not os.path.isdir(candidate_dir):
        return None
    transcript_raw = os.path.join(candidate_dir, ".system_generated", "logs", "transcript.jsonl")
    transcript_path = os.path.realpath(transcript_raw)
    try:
        if os.path.commonpath([_norm_path_for_compare(transcript_path), cmp_cand]) != cmp_cand:
            return None
        if os.path.isfile(transcript_path) and os.path.getsize(transcript_path) > 0:
            return candidate_dir, transcript_path
    except (OSError, ValueError):
        return None
    return None


def build_local_desktop_handoff_prompt(
    *,
    source_session_id: str,
    brain_dir: str,
    transcript_path: str,
    user_prompt: str,
    task_title: str = "",
    workspace_path: str = "",
) -> str:
    """
    构造极简的本地桌面端会话交接提示，指引 agy CLI 按需直接检索原会话目录与 transcript.jsonl。
    """
    lines = [
        "你正在接管同一本机上此前在 Antigravity 桌面端进行的历史会话，请在同一项目目录继续推进。",
        f"原桌面端会话 ID：{source_session_id}",
    ]
    if task_title:
        lines.append(f"原任务标题：{task_title}")
    if workspace_path:
        lines.append(f"工作目录：{workspace_path}")
    lines.append(f"原会话目录：{brain_dir}")
    lines.append(f"对话日志：{transcript_path}")
    lines.append(
        "请按需直接搜索或分段读取上述对话日志（文件较大时请指定行号范围或关键词检索，避免整文件盲读）及原会话目录下的产物文档来还原上下文，无需复述全部历史，直接基于上下文执行用户的新指令："
    )
    lines.append((user_prompt or "").strip())
    return "\n".join(lines)


_CODEX_LOCK_CONFLICT_TOKENS = (
    "already has an active writer",
    "thread-store conflict",
)


def _is_codex_writer_lock_conflict(error_text: str, stderr_lines: List[str]) -> bool:
    haystack = "\n".join([error_text or "", *(stderr_lines or [])]).lower()
    return any(tok in haystack for tok in _CODEX_LOCK_CONFLICT_TOKENS)


def build_cli_invocation(
    *,
    source: str,
    bin_path: str,
    action: str,
    session_id: str,
    workspace_path: str,
    prompt: str,
    model: str = "",
    effort: str = "",
    permission_mode: str = "accept_edits",
    allow_bypass: bool = False,
    slash_command: str = "",
    extra_dirs: Optional[List[str]] = None,
) -> Tuple[List[str], Optional[str], List[str]]:
    """
    构造无 shell 拼接风险的 CLI 调用参数，返回 (argv, stdin_text, temp_files_to_cleanup)。
    """
    mode = (permission_mode or "accept_edits").strip().lower()
    if mode == "bypass" and not allow_bypass:
        raise PermissionError("本机未启用 allow_bypass_permissions，已拒绝免确认模式")

    is_continue = (action == "continue" and bool(session_id))
    slash_cmd = (slash_command or "").strip().lower()
    clean_model = (model or "").strip()
    if clean_model and not _SAFE_CLI_MODEL_RE.match(clean_model):
        raise ValueError(f"非法模型参数：{model}")
    clean_effort = (effort or "").strip().lower()
    if clean_effort and not _SAFE_EFFORT_RE.match(clean_effort):
        raise ValueError(f"非法推理档位参数：{effort}")
    temp_files: List[str] = []

    if source == "antigravity":
        if clean_effort and clean_effort.lower() not in _AGY_EFFORT_WHITELIST:
            raise ValueError(f"Antigravity 不支持的推理档位：{effort}")
        allow_slash = slash_cmd in ("compact", "goal")
        argv = [
            bin_path,
            "--input-format", "stream-json",
            "--output-format", "stream-json",
        ]
        # 仅白名单斜杠命令（/compact、/goal）放开解析，普通消息始终禁用防误触
        if not allow_slash:
            argv.append("--disable-slash-commands")
        if is_continue:
            argv.extend(["--conversation", session_id])
        for extra_dir in (extra_dirs or []):
            if extra_dir:
                argv.extend(["--add-dir", extra_dir])
        if clean_model:
            argv.extend(["--model", clean_model])
        if clean_effort:
            argv.extend(["--effort", clean_effort.lower()])
        if mode == "bypass":
            argv.append("--dangerously-skip-permissions")
        elif mode == "auto":
            argv.extend(["--mode", "auto"])
        elif mode == "plan":
            argv.extend(["--mode", "plan"])
        else:
            argv.extend(["--mode", "accept-edits"])

        content = prompt
        if slash_cmd == "compact" and not _SLASH_COMPACT_PREFIX_RE.match(content.lstrip()):
            content = f"/compact {content}".strip() if content.strip() else "/compact"
        elif slash_cmd == "goal" and not _SLASH_GOAL_PREFIX_RE.match(content.lstrip()):
            content = f"/goal {content}".strip()
        stdin_text = json.dumps({"event": "user", "message": {"content": content}}, ensure_ascii=False) + "\n"
        return argv, stdin_text, temp_files

    if source == "codex":
        if is_continue:
            argv = [bin_path, "exec", "resume", session_id, "--json", "--all", "--skip-git-repo-check"]
            if clean_model:
                argv.extend(["-m", clean_model])
            if clean_effort:
                argv.extend(["-c", f"model_reasoning_effort={clean_effort}"])
            if mode == "bypass":
                argv.append("--dangerously-bypass-approvals-and-sandbox")
            argv.append("-")
        elif action in ("fork", "derive_cli") and session_id:
            argv = [bin_path, "exec", "fork", session_id, "--json", "--skip-git-repo-check"]
            if clean_model:
                argv.extend(["-m", clean_model])
            if clean_effort:
                argv.extend(["-c", f"model_reasoning_effort={clean_effort}"])
            if mode == "bypass":
                argv.append("--dangerously-bypass-approvals-and-sandbox")
            argv.append("-")
        else:
            argv = [bin_path, "exec", "--json", "--skip-git-repo-check"]
            if workspace_path:
                argv.extend(["-C", workspace_path])
            if clean_model:
                argv.extend(["-m", clean_model])
            if clean_effort:
                argv.extend(["-c", f"model_reasoning_effort={clean_effort}"])
            if mode == "bypass":
                argv.append("--dangerously-bypass-approvals-and-sandbox")
            elif mode == "plan":
                argv.extend(["-s", "read-only"])
            else:
                argv.append("--approve-for-me")
            argv.append("-")
        return argv, prompt, temp_files

    if source == "claude":
        argv = [bin_path, "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages"]
        if is_continue:
            argv.extend(["--resume", session_id])
        if clean_model:
            argv.extend(["--model", clean_model])
        if mode == "bypass":
            argv.append("--dangerously-skip-permissions")
        elif mode == "plan":
            argv.extend(["--permission-mode", "plan"])
        elif mode == "auto":
            argv.extend(["--permission-mode", "auto"])
        else:
            argv.extend(["--permission-mode", "acceptEdits"])
        return argv, prompt, temp_files

    if source == "grok":
        fd, tmp_prompt = tempfile.mkstemp(prefix="aitd_grok_prompt_", suffix=".txt")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(prompt)
        temp_files.append(tmp_prompt)
        argv = [
            bin_path,
            "--prompt-file", tmp_prompt,
            "--output-format", "stream-json",
            "--include-partial-messages",
        ]
        if workspace_path:
            argv.extend(["--cwd", workspace_path])
        if is_continue:
            argv.extend(["--resume", session_id])
        if clean_model:
            argv.extend(["-m", clean_model])
        if clean_effort:
            argv.extend(["--reasoning-effort", clean_effort])
        if mode == "bypass":
            argv.append("--always-approve")
        elif mode == "plan":
            argv.extend(["--permission-mode", "plan"])
        elif mode == "auto":
            argv.extend(["--permission-mode", "auto"])
        else:
            argv.extend(["--permission-mode", "acceptEdits"])
        return argv, None, temp_files

    raise ValueError(f"不支持的工具类型：{source}")


def _summarize_tool_params(params: Any) -> str:
    if isinstance(params, str):
        return params.strip()[:300]
    if not isinstance(params, dict) or not params:
        return ""
    for key in ("CommandLine", "command", "cmd", "Path", "path", "file_path", "TargetFile", "query", "pattern", "url"):
        val = params.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()[:300]
    try:
        return json.dumps(params, ensure_ascii=False)[:300]
    except Exception:
        return ""


class StreamParser:
    """将不同 CLI 的 NDJSON 行统一归一化为标准事件列表"""

    def __init__(self, source: str) -> None:
        self.source = source
        self.session_id: str = ""
        self.final_text: str = ""
        self.accumulated_text: str = ""
        self.error_text: str = ""
        self.saw_result: bool = False
        self.saw_checkpoint: bool = False
        self._agy_last_text_step: Optional[int] = None
        self._codex_msg_text: Dict[str, str] = {}

    def _record_text(self, delta: str) -> None:
        if delta and len(self.accumulated_text) < 500_000:
            self.accumulated_text += delta[: 500_000 - len(self.accumulated_text)]

    def feed_line(self, raw_line: str) -> List[Dict[str, Any]]:
        line = (raw_line or "").strip()
        if not line:
            return []
        try:
            obj = json.loads(line)
        except ValueError:
            return []
        if not isinstance(obj, dict):
            return []

        if self.source == "antigravity":
            return self._parse_agy(obj)
        if self.source == "codex":
            return self._parse_codex(obj)
        if self.source == "claude":
            return self._parse_claude(obj)
        if self.source == "grok":
            return self._parse_grok(obj)
        return []

    def _parse_agy(self, obj: Dict[str, Any]) -> List[Dict[str, Any]]:
        events: List[Dict[str, Any]] = []
        ev = obj.get("event")
        if ev == "init":
            cid = str(obj.get("conversation_id") or "").strip()
            if cid and cid != self.session_id:
                self.session_id = cid
                events.append({"event": "session", "session_id": cid})
            return events

        if ev == "step_update":
            su = obj.get("step_update") or {}
            if not isinstance(su, dict):
                return events
            step_type = str(su.get("step_type") or "").strip().lower()
            step_idx_raw = su.get("step_index")
            try:
                step_idx = int(step_idx_raw) if step_idx_raw is not None else None
            except (TypeError, ValueError):
                step_idx = None
            state_val = str(su.get("state") or su.get("status") or "").strip().upper()

            # 对齐知微线上 agy 协议：仅 agent_response（或无 step_type 的兼容帧）写入正文，跨 step_index 自动补段落空行
            if step_type == "agent_response" or (not step_type and su.get("text_delta")):
                delta = su.get("text_delta") or ""
                if isinstance(delta, str) and delta:
                    if (
                        self._agy_last_text_step is not None
                        and step_idx is not None
                        and self._agy_last_text_step != step_idx
                        and self.accumulated_text
                        and not self.accumulated_text.endswith("\n\n")
                    ):
                        delta = "\n\n" + delta
                    if step_idx is not None:
                        self._agy_last_text_step = step_idx
                    self._record_text(delta)
                    events.append({"event": "text_delta", "text": delta})
                return events

            if step_type in ("tool", "tool_call") or su.get("tool_name") or isinstance(su.get("tool_info"), dict):
                info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
                tool_name = str(
                    su.get("tool_name")
                    or info.get("name")
                    or (su.get("tool_call") or {}).get("name")
                    or "tool"
                )
                detail = (
                    _summarize_tool_params(info.get("parameters"))
                    or str(su.get("summary") or su.get("description") or "").strip()[:300]
                )
                if state_val in ("DONE", "COMPLETED", "SUCCESS"):
                    step_status = "done"
                elif state_val in ("ERROR", "FAILED", "CANCELLED"):
                    step_status = "failed"
                else:
                    step_status = "running"
                step_id = f"agy-{step_idx}" if step_idx is not None else f"agy-{tool_name}"
                events.append({
                    "event": "tool_step",
                    "step_id": step_id,
                    "kind": "tool",
                    "title": tool_name[:120],
                    "detail": detail,
                    "step_status": step_status,
                })
            elif step_type == "checkpoint":
                self.saw_checkpoint = True
                step_status = "done" if state_val in ("DONE", "COMPLETED", "SUCCESS") else "running"
                events.append({
                    "event": "tool_step",
                    "step_id": f"agy-checkpoint-{step_idx}" if step_idx is not None else "agy-checkpoint",
                    "kind": "checkpoint",
                    "title": "压缩上下文 (checkpoint)",
                    "detail": "已完成上下文摘要压缩" if step_status == "done" else "正在生成上下文摘要...",
                    "step_status": step_status,
                })
            return events

        if ev == "result":
            self.saw_result = True
            res = obj.get("result") or {}
            if isinstance(res, dict):
                cid = str(res.get("conversation_id") or "").strip()
                if cid and cid != self.session_id:
                    self.session_id = cid
                    events.append({"event": "session", "session_id": cid})
                resp = res.get("response")
                if isinstance(resp, str) and resp:
                    self.final_text = resp
                status_val = str(res.get("status") or "").upper()
                err = str(res.get("error") or "").strip()
                if err or (status_val and status_val not in ("SUCCESS", "DONE", "COMPLETED", "OK")):
                    self.error_text = err or f"agy 返回异常状态：{status_val}"
        return events

    def _parse_codex(self, obj: Dict[str, Any]) -> List[Dict[str, Any]]:
        events: List[Dict[str, Any]] = []
        ev_type = str(obj.get("type") or "")
        if ev_type == "thread.started":
            tid = str(obj.get("thread_id") or "").strip()
            if tid and tid != self.session_id:
                self.session_id = tid
                events.append({"event": "session", "session_id": tid})
            return events

        if ev_type in ("item.started", "item.updated", "item.completed"):
            item = obj.get("item") or {}
            if not isinstance(item, dict):
                return events
            itype = str(item.get("type") or "")
            iid = str(item.get("id") or "default")
            if itype == "agent_message":
                text = item.get("text")
                if isinstance(text, str) and text:
                    prev = self._codex_msg_text.get(iid, "")
                    if text.startswith(prev):
                        delta = text[len(prev):]
                        if delta:
                            self._record_text(delta)
                            events.append({"event": "text_delta", "text": delta})
                    else:
                        self._record_text(text)
                        events.append({"event": "text_delta", "text": text})
                    self._codex_msg_text[iid] = text
                    self.final_text = text
            elif itype == "command_execution":
                cmd = str(item.get("command") or "")
                st = "done" if ev_type == "item.completed" else "running"
                events.append({
                    "event": "tool_step",
                    "step_id": f"codex-{iid}",
                    "kind": "command",
                    "title": "执行命令",
                    "detail": cmd[:300],
                    "step_status": st,
                })
            elif itype == "file_change":
                changes = item.get("changes") or []
                paths = ", ".join(str(c.get("path") or "") for c in changes if isinstance(c, dict))[:300]
                events.append({
                    "event": "tool_step",
                    "step_id": f"codex-{iid}",
                    "kind": "file",
                    "title": "修改文件",
                    "detail": paths or "更新工作区文件",
                    "step_status": "done" if ev_type == "item.completed" else "running",
                })
            elif itype in ("mcp_tool_call", "web_search", "tool_call"):
                title = str(item.get("tool") or item.get("name") or itype)
                detail = str(item.get("query") or item.get("server") or "")
                events.append({
                    "event": "tool_step",
                    "step_id": f"codex-{iid}",
                    "kind": "tool",
                    "title": title[:120],
                    "detail": detail[:300],
                    "step_status": "done" if ev_type == "item.completed" else "running",
                })
            return events

        if ev_type == "turn.completed":
            self.saw_result = True
            return events

        if ev_type in ("turn.failed", "error"):
            self.saw_result = True
            err = obj.get("error")
            if isinstance(err, dict):
                self.error_text = str(err.get("message") or err)
            elif err:
                self.error_text = str(err)
            elif obj.get("message"):
                self.error_text = str(obj.get("message"))
        return events

    def _parse_claude(self, obj: Dict[str, Any]) -> List[Dict[str, Any]]:
        events: List[Dict[str, Any]] = []
        sid = str(obj.get("session_id") or "").strip()
        if sid and sid != self.session_id:
            self.session_id = sid
            events.append({"event": "session", "session_id": sid})

        ev_type = str(obj.get("type") or "")
        if ev_type == "stream_event":
            inner = obj.get("event") or {}
            if isinstance(inner, dict) and inner.get("type") == "content_block_delta":
                delta = inner.get("delta") or {}
                if isinstance(delta, dict) and delta.get("type") == "text_delta" and delta.get("text"):
                    txt = str(delta["text"])
                    self._record_text(txt)
                    events.append({"event": "text_delta", "text": txt})
            return events

        if ev_type == "assistant":
            msg = obj.get("message") or {}
            for block in (msg.get("content") or []):
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    bid = str(block.get("id") or block.get("name") or "tool")
                    events.append({
                        "event": "tool_step",
                        "step_id": f"claude-{bid}",
                        "kind": "tool",
                        "title": str(block.get("name") or "tool")[:120],
                        "detail": _summarize_tool_params(block.get("input")),
                        "step_status": "running",
                    })
            return events

        if ev_type == "result":
            self.saw_result = True
            res_text = obj.get("result")
            if isinstance(res_text, str) and res_text:
                self.final_text = res_text
            if obj.get("is_error"):
                self.error_text = str(obj.get("result") or obj.get("error") or "Claude 执行失败")
        return events

    def _parse_grok(self, obj: Dict[str, Any]) -> List[Dict[str, Any]]:
        events: List[Dict[str, Any]] = []
        sid = str(obj.get("session_id") or obj.get("sessionId") or "").strip()
        if sid and sid != self.session_id:
            self.session_id = sid
            events.append({"event": "session", "session_id": sid})

        ev_type = str(obj.get("type") or obj.get("event") or "")
        text = obj.get("delta") or obj.get("text_delta") or ""
        if isinstance(text, str) and text:
            self._record_text(text)
            events.append({"event": "text_delta", "text": text})
        elif ev_type in ("assistant_message_chunk", "message_delta") and isinstance(obj.get("content"), str):
            self._record_text(obj["content"])
            events.append({"event": "text_delta", "text": obj["content"]})
        elif ev_type in ("tool_call", "tool_use"):
            tid = str(obj.get("id") or obj.get("name") or obj.get("tool") or "tool")
            events.append({
                "event": "tool_step",
                "step_id": f"grok-{tid}",
                "kind": "tool",
                "title": str(obj.get("name") or obj.get("tool") or "tool")[:120],
                "detail": _summarize_tool_params(obj.get("arguments") or obj.get("input")),
                "step_status": "running",
            })
        elif ev_type in ("result", "turn_completed"):
            self.saw_result = True
            if isinstance(obj.get("response"), str) and obj["response"]:
                self.final_text = obj["response"]
            if obj.get("error"):
                self.error_text = str(obj["error"])
        return events


# ==================== 纯标准库 RFC 6455 WebSocket 客户端 ====================

class WebSocketClosed(Exception):
    pass


def _should_bypass_proxy(host: str) -> bool:
    h = (host or "").strip().lower()
    if h in ("127.0.0.1", "localhost", "::1"):
        return True
    no_proxy = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    if not no_proxy:
        return False
    for item in no_proxy.split(","):
        pat = item.strip().lower()
        if not pat:
            continue
        if pat == "*" or h == pat or h.endswith("." + pat.lstrip(".")):
            return True
    return False


class StdlibWebSocket:
    """零第三方依赖的 RFC 6455 客户端，支持 ws/wss、Bearer 认证、Ping/Pong 与分片帧"""

    def __init__(self, url: str, headers: Optional[Dict[str, str]] = None, timeout: float = 15.0) -> None:
        self.url = url
        self.headers = dict(headers or {})
        self.timeout = timeout
        self._sock: Optional[socket.socket] = None
        self._leftover = bytearray()
        self._send_lock = threading.Lock()
        self._closed = False
        self.last_pong = time.monotonic()

    def connect(self) -> None:
        parsed = urllib.parse.urlparse(self.url)
        if parsed.scheme not in ("ws", "wss"):
            raise ValueError(f"不支持的 WebSocket 协议：{parsed.scheme}")
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "wss" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        raw_sock = self._open_tcp_socket(host, port, is_tls=(parsed.scheme == "wss"))
        if parsed.scheme == "wss":
            ctx = ssl.create_default_context()
            raw_sock = ctx.wrap_socket(raw_sock, server_hostname=host)
        self._sock = raw_sock
        self._sock.settimeout(self.timeout)

        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        host_header = f"{host}:{port}" if parsed.port else host
        req_lines = [
            f"GET {path} HTTP/1.1",
            f"Host: {host_header}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {ws_key}",
            "Sec-WebSocket-Version: 13",
        ]
        for k, v in self.headers.items():
            req_lines.append(f"{k}: {v}")
        req_lines.extend(["", ""])
        self._sock.sendall("\r\n".join(req_lines).encode("utf-8"))

        # 读取 HTTP 握手响应头
        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket 握手失败：连接提前关闭")
            buf.extend(chunk)
            if len(buf) > 65536:
                raise ConnectionError("WebSocket 握手响应头异常过长")

        head_end = buf.index(b"\r\n\r\n")
        header_text = bytes(buf[:head_end]).decode("iso-8859-1", errors="replace")
        self._leftover = bytearray(buf[head_end + 4:])
        lines = header_text.split("\r\n")
        status_line = lines[0] if lines else ""
        if " 101 " not in status_line:
            raise ConnectionError(f"WebSocket 握手被拒绝：{status_line}")

        resp_headers = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                resp_headers[k.strip().lower()] = v.strip()
        expected = base64.b64encode(hashlib.sha1((ws_key + WS_GUID).encode("ascii")).digest()).decode("ascii")
        if resp_headers.get("sec-websocket-accept") != expected:
            raise ConnectionError("WebSocket Sec-WebSocket-Accept 校验失败")
        self.last_pong = time.monotonic()

    def _open_tcp_socket(self, host: str, port: int, is_tls: bool) -> socket.socket:
        proxy_url = ""
        if not _should_bypass_proxy(host):
            proxy_url = (
                os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
                if is_tls
                else os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy")
            ) or ""
        if proxy_url:
            p = urllib.parse.urlparse(proxy_url)
            if p.hostname and p.port:
                sock = socket.create_connection((p.hostname, p.port), timeout=self.timeout)
                connect_req = f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n"
                if p.username:
                    cred = base64.b64encode(f"{p.username}:{p.password or ''}".encode()).decode("ascii")
                    connect_req += f"Proxy-Authorization: Basic {cred}\r\n"
                connect_req += "\r\n"
                sock.sendall(connect_req.encode("ascii"))
                resp = bytearray()
                while b"\r\n\r\n" not in resp:
                    ch = sock.recv(2048)
                    if not ch:
                        sock.close()
                        raise ConnectionError("HTTP 代理 CONNECT 隧道失败")
                    resp.extend(ch)
                first_line = bytes(resp).split(b"\r\n", 1)[0].decode("ascii", errors="replace")
                if " 200 " not in first_line:
                    sock.close()
                    raise ConnectionError(f"HTTP 代理拒绝连接：{first_line}")
                return sock
        return socket.create_connection((host, port), timeout=self.timeout)

    def _recv_exact(self, n: int) -> bytes:
        if n == 0:
            return b""
        out = bytearray()
        if self._leftover:
            take = min(n, len(self._leftover))
            out.extend(self._leftover[:take])
            del self._leftover[:take]
        while len(out) < n:
            assert self._sock is not None
            chunk = self._sock.recv(n - len(out))
            if not chunk:
                raise WebSocketClosed("socket EOF")
            out.extend(chunk)
        return bytes(out)

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self._closed or self._sock is None:
            raise WebSocketClosed("already closed")
        mask_key = os.urandom(4)
        length = len(payload)
        header = bytearray()
        header.append(0x80 | (opcode & 0x0F))
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        with self._send_lock:
            self._sock.sendall(bytes(header) + masked)

    def send_json(self, obj: Dict[str, Any]) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send_frame(0x1, raw)

    def send_ping(self, payload: bytes = b"hb") -> None:
        self._send_frame(0x9, payload)

    def send_pong(self, payload: bytes = b"") -> None:
        self._send_frame(0xA, payload)

    def set_recv_timeout(self, timeout: Optional[float]) -> None:
        if self._sock:
            self._sock.settimeout(timeout)

    def recv_json(self) -> Optional[Dict[str, Any]]:
        """读取一条完整文本 JSON 消息；超时返回 None，对端关闭抛 WebSocketClosed"""
        fragments: List[bytes] = []
        frag_opcode: Optional[int] = None
        frag_started: Optional[float] = None
        while True:
            try:
                head = self._recv_exact(2)
            except socket.timeout:
                if fragments:
                    if frag_started is not None and (time.monotonic() - frag_started) > self.timeout:
                        raise ConnectionError("WebSocket 分片帧接收超时")
                    continue
                return None
            b1, b2 = head[0], head[1]
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask_key = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length)
            if masked:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            if opcode == 0x8:  # Close
                try:
                    self._send_frame(0x8, b"")
                except Exception:
                    pass
                raise WebSocketClosed("remote closed")
            if opcode == 0x9:  # Ping
                try:
                    self.send_pong(payload)
                except Exception:
                    pass
                continue
            if opcode == 0xA:  # Pong
                self.last_pong = time.monotonic()
                continue

            if opcode in (0x1, 0x2):
                frag_opcode = opcode
                fragments = [payload]
                frag_started = time.monotonic()
            elif opcode == 0x0:
                fragments.append(payload)
            else:
                continue

            if fin:
                full = b"".join(fragments)
                fragments = []
                if frag_opcode == 0x1:
                    try:
                        data = json.loads(full.decode("utf-8"))
                        return data if isinstance(data, dict) else None
                    except (UnicodeDecodeError, ValueError):
                        return None
                return None

    def close(self) -> None:
        self._closed = True
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None


# ==================== 任务执行与断线事件缓冲 ====================

def terminate_process_tree(proc: subprocess.Popen) -> None:
    """跨平台终止子进程及其派生进程树"""
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            # Windows 必须先 taskkill /T 沿进程树一并终止子进程，不能先杀父进程导致子进程孤儿化并继续占住 stdout 管道
            res = subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=5,
            )
            if res.returncode != 0 and proc.poll() is None:
                proc.kill()
        else:
            try:
                pgid = os.getpgid(proc.pid)
                os.killpg(pgid, signal.SIGTERM)
            except OSError:
                proc.terminate()
            try:
                proc.wait(timeout=3.0)
                return
            except subprocess.TimeoutExpired:
                pass
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except OSError:
                proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


class WorkerJob:
    def __init__(self, run_id: str, spec: Dict[str, Any]) -> None:
        self.run_id = run_id
        self.spec = spec
        self.proc: Optional[subprocess.Popen] = None
        self.abort_requested = threading.Event()
        self.timeout_triggered = threading.Event()
        self.finished = False
        self.finished_at: float = 0.0
        self.session_id: str = str(spec.get("session_id") or "")
        self.seq: int = 0
        self.ack_seq: int = 0
        self.buffer: collections.deque = collections.deque(maxlen=MAX_JOB_BUFFER)
        self.lock = threading.Lock()

    def next_event(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self.lock:
            self.seq += 1
            msg = dict(payload)
            msg["type"] = "run_event"
            msg["run_id"] = self.run_id
            msg["seq"] = self.seq
            self.buffer.append((self.seq, msg))
            return msg

    def ack(self, seq: int) -> None:
        with self.lock:
            if seq > self.ack_seq:
                self.ack_seq = seq
            while self.buffer and self.buffer[0][0] <= self.ack_seq:
                self.buffer.popleft()

    def pending_events(self) -> List[Dict[str, Any]]:
        with self.lock:
            return [m for s, m in self.buffer if s > self.ack_seq]


def build_worker_ws_url(server_url: str) -> str:
    base = server_url.rstrip("/")
    if base.startswith("https://"):
        ws_base = "wss://" + base[len("https://"):]
    elif base.startswith("http://"):
        ws_base = "ws://" + base[len("http://"):]
    elif base.startswith(("ws://", "wss://")):
        ws_base = base
    else:
        ws_base = "wss://" + base
    return f"{ws_base}/api/v1/worker/ws"


class RemoteWorker:
    def __init__(
        self,
        server_url: str,
        token: str,
        cfg: Dict[str, Any],
        device_name: Optional[str] = None,
        sync_fn: Optional[Callable[[str, str, str], bool]] = None,
    ) -> None:
        self.server_url = server_url.rstrip("/")
        self.ws_url = build_worker_ws_url(self.server_url)
        self.token = token
        self.cfg = cfg
        self.device_name = (device_name or cfg.get("device_name") or report_client.get_device_name()).strip()
        self.env = build_clean_env()
        self.tools = discover_tools(cfg, env=self.env)
        self.tool_bins = {t["source"]: t["bin_path"] for t in self.tools}
        self._jobs: Dict[str, WorkerJob] = {}
        self._jobs_lock = threading.Lock()
        self._ws: Optional[StdlibWebSocket] = None
        self._ws_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._connected_once = False
        self._sync_fn = sync_fn or self._default_sync_session

    def _default_sync_session(self, source: str, session_id: str, device_name: str) -> bool:
        if not session_id:
            return False
        delay = float(self.cfg.get("sync_delay_sec", 1.5))
        for attempt in range(3):
            if delay > 0:
                time.sleep(delay)
            try:
                tasks = report_client.collect_single_session_tasks(source, session_id, device_name)
                if isinstance(tasks, list) and tasks:
                    event_time = datetime.now(timezone.utc).isoformat()
                    payload = [dict(t, event_time=event_time) for t in tasks]
                    res = report_client.api_post(self.server_url, "/tasks/report", {"tasks": payload}, self.token)
                    ins = int(res.get("inserted") or 0)
                    upd = int(res.get("updated") or 0)
                    skip = int(res.get("skipped") or 0)
                    stale = int(res.get("skipped_stale") or 0)
                    foreign = int(res.get("skipped_foreign") or 0)
                    ok = False
                    if res.get("success") and foreign == 0:
                        if ins + upd > 0 or skip == 0 or (skip > 0 and stale >= skip):
                            ok = True
                    if ok:
                        log_worker(
                            f"执行后回写完成 ({source}/{session_id[:8]}): ins={ins} upd={upd} skip={skip} stale={stale}"
                        )
                    else:
                        log_worker(
                            f"执行后回写未通过 ({source}/{session_id[:8]}): success={res.get('success')} ins={ins} upd={upd} skip={skip} stale={stale} foreign={foreign}",
                            level="WARN",
                        )
                    return ok
            except Exception as exc:
                log_worker(f"执行后回写会话失败 ({source}/{session_id[:8]}): {exc}", level="WARN")
                if getattr(exc, "code", 0) in (400, 401, 403, 404, 422):
                    break
            delay = 1.0 + attempt
        log_worker(f"执行后回写未采集到会话记录 ({source}/{session_id[:8]})，已重试 3 次", level="WARN")
        return False

    def _send_if_connected(self, msg: Dict[str, Any]) -> bool:
        with self._ws_lock:
            ws = self._ws
        if ws is None:
            return False
        try:
            ws.send_json(msg)
            return True
        except Exception:
            return False

    def _emit(self, job: WorkerJob, payload: Dict[str, Any]) -> None:
        msg = job.next_event(payload)
        self._send_if_connected(msg)

    def _flush_pending_events(self, ws: StdlibWebSocket) -> None:
        with self._jobs_lock:
            jobs = list(self._jobs.values())
        for job in jobs:
            for msg in job.pending_events():
                ws.send_json(msg)

    def _gc_jobs(self) -> None:
        now = time.monotonic()
        with self._jobs_lock:
            drop = [
                rid for rid, job in self._jobs.items()
                if job.finished and not job.pending_events() and (now - job.finished_at) > 60
            ]
            for rid in drop:
                self._jobs.pop(rid, None)

    def _active_and_buffered_ids(self) -> Tuple[List[str], List[str]]:
        with self._jobs_lock:
            active = [rid for rid, j in self._jobs.items() if not j.finished]
            buffered = [rid for rid, j in self._jobs.items() if j.finished and j.pending_events()]
        return active, buffered

    def _handle_run_command(self, msg: Dict[str, Any]) -> None:
        run_id = str(msg.get("run_id") or "").strip()
        if not run_id:
            return
        with self._jobs_lock:
            if run_id in self._jobs:
                return
            active_cnt = sum(1 for j in self._jobs.values() if not j.finished)
            max_conc = max(1, int(self.cfg.get("max_concurrent_runs", 2)))
            job = WorkerJob(run_id, msg)
            self._jobs[run_id] = job

        if active_cnt >= max_conc:
            self._emit(job, {"event": "failed", "error": f"本机并发已达上限（{max_conc}），请稍后重试"})
            job.finished = True
            job.finished_at = time.monotonic()
            return

        t = threading.Thread(target=self._execute_job, args=(job,), daemon=True, name=f"job-{run_id[:8]}")
        t.start()

    def _handle_abort_command(self, run_id: str) -> None:
        with self._jobs_lock:
            job = self._jobs.get(run_id)
        if not job or job.finished:
            return
        job.abort_requested.set()
        proc = job.proc
        if proc is not None:
            terminate_process_tree(proc)

    def _execute_job(self, job: WorkerJob) -> None:
        spec = job.spec
        source = str(spec.get("source") or "").strip().lower()
        action = str(spec.get("action") or "continue").strip().lower()
        session_id = str(spec.get("session_id") or "").strip()
        ws_path_raw = str(spec.get("workspace_path") or "").strip()
        model = str(spec.get("model") or "").strip()
        effort = str(spec.get("effort") or "").strip()
        perm_mode = str(spec.get("permission_mode") or self.cfg.get("default_permission_mode") or "accept_edits").strip()
        slash_cmd = str(spec.get("slash_command") or "").strip().lower()
        prompt = str(spec.get("prompt") or "")
        source_session_id = str(spec.get("source_session_id") or "").strip()
        source_task_title = str(spec.get("source_task_title") or "").strip()
        raw_user_prompt = str(spec.get("raw_user_prompt") or "").strip()

        temp_files: List[str] = []
        try:
            bin_path = self.tool_bins.get(source)
            if not bin_path:
                raise RuntimeError(f"本机未探测到 {source} CLI 可执行文件")

            # 校验工作目录白名单（continue 模式若历史任务未带 cwd，回退到首个白名单根目录）
            allowed_roots = self.cfg.get("allowed_workspace_roots") or []
            if not ws_path_raw and action == "continue":
                existing = [os.path.expanduser(r) for r in allowed_roots if os.path.isdir(os.path.expanduser(r))]
                ws_path_raw = existing[0] if existing else ""
            ok, resolved_ws = validate_workspace_path(ws_path_raw, allowed_roots)
            if not ok:
                raise PermissionError(resolved_ws)

            effective_prompt = prompt
            extra_dirs: List[str] = []
            used_local_handoff = False
            if source == "antigravity" and action == "derive_cli" and source_session_id and raw_user_prompt:
                local_handoff = resolve_local_desktop_handoff(source_session_id)
                if local_handoff is not None:
                    brain_dir, transcript_path = local_handoff
                    effective_prompt = build_local_desktop_handoff_prompt(
                        source_session_id=source_session_id,
                        brain_dir=brain_dir,
                        transcript_path=transcript_path,
                        user_prompt=raw_user_prompt,
                        task_title=source_task_title,
                        workspace_path=resolved_ws,
                    )
                    extra_dirs.append(brain_dir)
                    used_local_handoff = True

            turn_timeout = float(
                self.cfg.get("goal_timeout_sec", 14400)
                if slash_cmd == "goal"
                else self.cfg.get("turn_timeout_sec", 3600)
            )
            bare_compact = (
                source == "antigravity"
                and slash_cmd == "compact"
                and prompt.strip().lower() == "/compact"
            )

            log_worker(
                f"启动远程任务 {job.run_id[:8]}: {source}/{action} cwd={resolved_ws}"
                + (" [本地transcript指针]" if used_local_handoff else "")
            )
            self._emit(job, {"event": "started"})

            current_action = action
            did_codex_fork = False
            compact_missed = False
            rc = 0
            stderr_lines: List[str] = []
            parser = StreamParser(source)

            while True:
                argv, stdin_text, attempt_temp_files = build_cli_invocation(
                    source=source,
                    bin_path=bin_path,
                    action=current_action,
                    session_id=session_id,
                    workspace_path=resolved_ws,
                    prompt=effective_prompt,
                    model=model,
                    effort=effort,
                    permission_mode=perm_mode,
                    allow_bypass=bool(self.cfg.get("allow_bypass_permissions", False)),
                    slash_command=slash_cmd,
                    extra_dirs=extra_dirs,
                )
                temp_files.extend(attempt_temp_files)

                popen_kw: Dict[str, Any] = {
                    "cwd": resolved_ws,
                    "env": self.env,
                    "stdin": subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.PIPE,
                    "text": True,
                    "encoding": "utf-8",
                    "errors": "replace",
                    "bufsize": 1,
                }
                if os.name == "nt":
                    popen_kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
                else:
                    popen_kw["start_new_session"] = True

                proc = subprocess.Popen(argv, **popen_kw)
                job.proc = proc

                timeout_timer: Optional[threading.Timer] = None
                post_result_timer: Optional[threading.Timer] = None

                def _on_turn_timeout(target_proc=proc):
                    if not job.finished and target_proc.poll() is None:
                        job.timeout_triggered.set()
                        log_worker(f"任务 {job.run_id[:8]} 超过单轮超时阈值 ({turn_timeout:.0f}s)，强制终止", level="WARN")
                        terminate_process_tree(target_proc)

                if turn_timeout > 0:
                    timeout_timer = threading.Timer(turn_timeout, _on_turn_timeout)
                    timeout_timer.daemon = True
                    timeout_timer.start()

                if stdin_text is not None and proc.stdin is not None:
                    try:
                        proc.stdin.write(stdin_text)
                        proc.stdin.flush()
                        proc.stdin.close()
                    except OSError:
                        pass

                stderr_lines = []

                def _drain_stderr(target_proc=proc, buf=stderr_lines):
                    assert target_proc.stderr is not None
                    for ln in target_proc.stderr:
                        if len(buf) < 60:
                            buf.append(ln.rstrip())

                err_thread = threading.Thread(target=_drain_stderr, daemon=True)
                err_thread.start()

                parser = StreamParser(source)
                compact_missed = False
                emitted_output_or_step = False
                assert proc.stdout is not None
                try:
                    for raw_line in proc.stdout:
                        if job.abort_requested.is_set() or job.timeout_triggered.is_set():
                            break
                        parsed_events = parser.feed_line(raw_line)
                        # 对齐知微 compact.mjs 止损逻辑：纯 /compact 若未见 checkpoint 却直接开始正文/工具输出，
                        # 说明命中 agy 冷启动竞态被当普通文本处理，立刻终止避免空耗并污染历史
                        if bare_compact and not parser.saw_checkpoint:
                            if any(ev.get("event") in ("text_delta", "tool_step") and ev.get("kind") != "checkpoint" for ev in parsed_events):
                                compact_missed = True
                                terminate_process_tree(proc)
                                break
                        for ev in parsed_events:
                            if ev.get("event") in ("text_delta", "text_replace", "tool_step"):
                                emitted_output_or_step = True
                            if ev.get("event") == "session" and ev.get("session_id"):
                                job.session_id = str(ev["session_id"])
                            self._emit(job, ev)
                        # 收到明确终态 result 后给予 5 秒优雅退出宽限，避免 CLI 残留子进程永久阻塞 stdout
                        if parser.saw_result and post_result_timer is None:
                            post_result_timer = threading.Timer(5.0, lambda p=proc: terminate_process_tree(p))
                            post_result_timer.daemon = True
                            post_result_timer.start()

                    rc = proc.wait()
                finally:
                    if timeout_timer is not None:
                        timeout_timer.cancel()
                    if post_result_timer is not None:
                        post_result_timer.cancel()
                    err_thread.join(timeout=2)
                    for pipe in (proc.stdout, proc.stderr):
                        if pipe is not None:
                            try:
                                pipe.close()
                            except OSError:
                                pass

                # Codex 原地续聊若命中桌面端独占写锁，在尚未产生任何输出前自动改走 exec fork 派生新会话继续
                if (
                    source == "codex"
                    and current_action == "continue"
                    and session_id
                    and not did_codex_fork
                    and not emitted_output_or_step
                    and not job.abort_requested.is_set()
                    and not job.timeout_triggered.is_set()
                    and (parser.error_text or rc != 0)
                    and _is_codex_writer_lock_conflict(parser.error_text, stderr_lines)
                ):
                    did_codex_fork = True
                    current_action = "fork"
                    job.session_id = ""
                    log_worker(
                        f"任务 {job.run_id[:8]} 会话 {session_id[:8]} 正被桌面端 Codex 锁定，自动分叉为新会话继续",
                        level="WARN",
                    )
                    self._emit(job, {
                        "event": "forked",
                        "source_session_id": session_id,
                        "reason": "原会话正被桌面版 Codex 占用写锁，已自动分叉新会话继续",
                    })
                    continue
                break

            if parser.session_id:
                job.session_id = parser.session_id

            full_text = parser.final_text or parser.accumulated_text
            if job.abort_requested.is_set():
                self._emit(job, {"event": "aborted", "session_id": job.session_id, "error": "已手动停止"})
            elif compact_missed or (bare_compact and not parser.saw_checkpoint and not parser.error_text):
                self._emit(job, {
                    "event": "failed",
                    "session_id": job.session_id,
                    "error": "agy 冷启动未拦截 /compact（未产生原生 checkpoint 压缩，已自动止损）；建议在本机执行 agy server start 保持共享 CLI 服务常驻后重试",
                })
            elif job.timeout_triggered.is_set():
                self._emit(job, {
                    "event": "failed",
                    "session_id": job.session_id,
                    "error": f"单轮执行超时（超过 {int(turn_timeout)} 秒），已自动终止本机进程",
                })
            elif parser.error_text or (rc != 0 and not parser.saw_result):
                err_msg = parser.error_text or "\n".join(stderr_lines[-8:]).strip() or f"CLI 退出码 {rc}"
                if did_codex_fork and "unrecognized subcommand" in err_msg.lower() and "fork" in err_msg.lower():
                    err_msg = f"原会话正被本机桌面版 Codex 占用写锁，且当前本机 Codex CLI 不支持自动分叉（fork）；请完全退出本机桌面版 Codex 后重试。\n{err_msg}"
                elif source == "codex" and _is_codex_writer_lock_conflict(parser.error_text, stderr_lines):
                    err_msg = f"原会话正被本机桌面版 Codex 占用写锁，请完全退出本机桌面版 Codex（含托盘）后重试。\n{err_msg}"
                self._emit(job, {"event": "failed", "session_id": job.session_id, "error": err_msg[:1500]})
            else:
                will_sync = bool(self.cfg.get("sync_after_run", True) and job.session_id)
                self._emit(job, {
                    "event": "completed",
                    "session_id": job.session_id,
                    "text": full_text,
                    "syncing": will_sync,
                })
                if will_sync:
                    synced_ok = False
                    try:
                        synced_ok = bool(self._sync_fn(source, job.session_id, self.device_name))
                    except Exception as sync_exc:
                        log_worker(f"任务 {job.run_id[:8]} 完成后同步异常: {sync_exc}", level="WARN")
                    self._emit(job, {"event": "task_synced", "session_id": job.session_id, "synced": synced_ok})
        except Exception as exc:
            log_worker(f"任务 {job.run_id[:8]} 执行异常: {exc}", level="ERROR")
            self._emit(job, {"event": "failed", "session_id": job.session_id, "error": str(exc)[:1500]})
        finally:
            job.finished = True
            job.finished_at = time.monotonic()
            for tf in temp_files:
                try:
                    os.unlink(tf)
                except OSError:
                    pass

    def run_forever(self) -> None:
        backoff = 1.0
        hb_interval = max(10.0, float(self.cfg.get("heartbeat_sec", 20)))
        safe_ws_url = redact_url_secret(self.ws_url)
        log_worker(
            f"Worker 启动：device={self.device_name} server={safe_ws_url} "
            f"tools={[t['source'] for t in self.tools]}"
        )
        while not self._stop_event.is_set():
            ws = StdlibWebSocket(self.ws_url, headers={"Authorization": f"Bearer {self.token}"}, timeout=15.0)
            try:
                ws.connect()
                active_ids, buffered_ids = self._active_and_buffered_ids()
                ws.send_json({
                    "type": "hello",
                    "device_name": self.device_name,
                    "os_name": f"{platform.system()} {platform.release()}".strip(),
                    "hostname": socket.gethostname(),
                    "worker_version": report_client.APP_VERSION,
                    "tools": self.tools,
                    "workspace_roots": expand_existing_roots(self.cfg.get("allowed_workspace_roots") or []),
                    "allow_bypass_permissions": bool(self.cfg.get("allow_bypass_permissions", False)),
                    "active_runs": active_ids,
                    "buffered_runs": buffered_ids,
                    "reconcile": not self._connected_once,
                })
                self._connected_once = True
                backoff = 1.0
                log_worker(f"已连接云端看板：{safe_ws_url}（在线工具：{[t['source'] for t in self.tools]}）")

                # 补发完成后才允许发送新事件，避免高序号先到使旧事件被累计确认。
                with self._ws_lock:
                    self._flush_pending_events(ws)
                    self._ws = ws
                ws.set_recv_timeout(2.0)
                last_ping = time.monotonic()

                while not self._stop_event.is_set():
                    msg = ws.recv_json()
                    now = time.monotonic()
                    if msg is not None:
                        mtype = msg.get("type")
                        if mtype == "pong":
                            ws.last_pong = now
                        elif mtype == "run":
                            self._handle_run_command(msg)
                        elif mtype == "abort":
                            self._handle_abort_command(str(msg.get("run_id") or ""))
                        elif mtype == "ack":
                            rid = str(msg.get("run_id") or "")
                            seq = int(msg.get("seq") or 0)
                            with self._jobs_lock:
                                job = self._jobs.get(rid)
                            if job:
                                job.ack(seq)
                        elif mtype == "hello_ack":
                            pass

                    if now - last_ping >= hb_interval:
                        active_ids, _ = self._active_and_buffered_ids()
                        ws.send_json({"type": "heartbeat", "active_runs": active_ids})
                        ws.send_ping()
                        last_ping = now
                        self._gc_jobs()

                    if now - ws.last_pong > hb_interval * 3.5:
                        raise ConnectionError("心跳超时，主动重建连接")
            except (WebSocketClosed, ConnectionError, OSError, ssl.SSLError) as exc:
                log_worker(f"连接断开：{exc}，{backoff:.0f}s 后自动重连...", level="WARN")
            except Exception as exc:
                log_worker(f"未知异常：{exc}，{backoff:.0f}s 后自动重连...", level="ERROR")
            finally:
                with self._ws_lock:
                    if self._ws is ws:
                        self._ws = None
                ws.close()

            if self._stop_event.wait(backoff):
                break
            backoff = min(backoff * 2.0, 30.0)

    def stop(self) -> None:
        self._stop_event.set()
        with self._ws_lock:
            if self._ws:
                self._ws.close()


# ==================== 本机开机自启安装（Windows 计划任务 / macOS LaunchAgent） ====================

def render_macos_plist(python_exe: str, script_path: str, server_url: str = "") -> bytes:
    args = [python_exe, script_path]
    if server_url:
        args.extend(["--server", server_url])
    env_vars = {
        "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        "PYTHONUNBUFFERED": "1",
    }
    plist_obj = {
        "Label": MAC_LAUNCH_AGENT_LABEL,
        "ProgramArguments": args,
        "RunAtLoad": True,
        "KeepAlive": True,
        "LimitLoadToSessionType": "Aqua",
        "StandardOutPath": str(WORKER_LAUNCHD_LOG_FILE),
        "StandardErrorPath": str(WORKER_LAUNCHD_LOG_FILE),
        "EnvironmentVariables": env_vars,
    }
    return plistlib.dumps(plist_obj)


def _stable_macos_python(exe: str) -> str:
    """Homebrew 升级次版本后 Cellar/opt 版本化路径会失效，优先返回稳定的 /opt/homebrew/bin/python3"""
    homebrew_py = "/opt/homebrew/bin/python3"
    if (
        exe.startswith(("/opt/homebrew/opt/python@", "/opt/homebrew/Cellar/python@"))
        and os.path.isfile(homebrew_py)
        and os.access(homebrew_py, os.X_OK)
    ):
        return homebrew_py
    return exe


def install_service(server_url: str = "") -> None:
    script_path = str(Path(__file__).resolve())
    if platform.system() == "Darwin":
        MAC_LAUNCH_AGENT_PLIST.parent.mkdir(parents=True, exist_ok=True)
        py_exe = _stable_macos_python(sys.executable)
        MAC_LAUNCH_AGENT_PLIST.write_bytes(render_macos_plist(py_exe, script_path, server_url))
        try:
            os.chmod(MAC_LAUNCH_AGENT_PLIST, 0o600)
        except OSError:
            pass
        uid = os.getuid()
        subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(MAC_LAUNCH_AGENT_PLIST)], capture_output=True)
        res = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(MAC_LAUNCH_AGENT_PLIST)],
                             capture_output=True, text=True)
        if res.returncode != 0:
            subprocess.run(["launchctl", "load", "-w", str(MAC_LAUNCH_AGENT_PLIST)], check=False)
        print(f"[OK] 已安装 macOS LaunchAgent（Aqua 桌面会话，与 Keychain 共享登录态）：{MAC_LAUNCH_AGENT_PLIST}")
        return

    if os.name == "nt":
        py_exe = Path(sys.executable)
        pyw = py_exe.with_name("pythonw.exe")
        exe_str = str(pyw if pyw.is_file() else py_exe)
        arg_parts = [f'"{script_path}"']
        if server_url:
            arg_parts.extend(["--server", f'"{server_url}"'])
        arg_str = " ".join(arg_parts)
        ps_cmd = (
            f"$action = New-ScheduledTaskAction -Execute '{exe_str}' -Argument '{arg_str}'; "
            f"$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME; "
            f"$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
            f"-ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1); "
            f"Register-ScheduledTask -TaskName '{WIN_TASK_NAME}' -Action $action -Trigger $trigger "
            f"-Settings $settings -Force | Out-Null; "
            f"Start-ScheduledTask -TaskName '{WIN_TASK_NAME}'"
        )
        res = subprocess.run(["powershell", "-NoProfile", "-Command", ps_cmd], capture_output=True, text=True)
        if res.returncode != 0:
            sys.exit(f"注册 Windows 计划任务失败：{res.stderr or res.stdout}")
        print(f"[OK] 已安装并启动 Windows 交互登录计划任务：{WIN_TASK_NAME}")
        return

    print("当前系统暂未内置自启安装，请使用 systemd --user 常驻运行 python3 scripts/remote_worker.py")


def uninstall_service() -> None:
    if platform.system() == "Darwin":
        uid = os.getuid()
        subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(MAC_LAUNCH_AGENT_PLIST)], capture_output=True)
        if MAC_LAUNCH_AGENT_PLIST.is_file():
            MAC_LAUNCH_AGENT_PLIST.unlink()
        print(f"[OK] 已卸载 macOS LaunchAgent：{MAC_LAUNCH_AGENT_LABEL}")
        return

    if os.name == "nt":
        ps_cmd = (
            f"Stop-ScheduledTask -TaskName '{WIN_TASK_NAME}' -ErrorAction SilentlyContinue; "
            f"Unregister-ScheduledTask -TaskName '{WIN_TASK_NAME}' -Confirm:$false -ErrorAction SilentlyContinue"
        )
        subprocess.run(["powershell", "-NoProfile", "-Command", ps_cmd], capture_output=True, text=True)
        print(f"[OK] 已卸载 Windows 计划任务：{WIN_TASK_NAME}")
        return

    print("当前系统请手动停止 systemd --user 服务")


def resolve_server_url(cli_server: Optional[str] = None) -> str:
    if cli_server:
        return cli_server.rstrip("/")
    env_url = os.getenv("AI_STATS_SERVER_URL")
    if env_url:
        return env_url.rstrip("/")
    # 读取仓库根目录 .env（与 report_client 一致）
    env_file = SCRIPT_DIR.parent / ".env"
    if env_file.is_file():
        for raw in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == "AI_STATS_SERVER_URL":
                val = v.strip().strip('"').strip("'")
                if val:
                    return val.rstrip("/")
    return ""


def print_status(server_url: str, cfg: Dict[str, Any]) -> None:
    device = (cfg.get("device_name") or report_client.get_device_name()).strip()
    auth = report_client.saved_auth(server_url) if server_url else None
    env = build_clean_env()
    tools = discover_tools(cfg, env=env)
    print(f"设备名: {device}")
    print(f"配置文件: {WORKER_CONFIG_FILE} ({'已存在' if WORKER_CONFIG_FILE.is_file() else '未初始化，使用默认'})")
    print(f"看板地址: {server_url or '(未配置 AI_STATS_SERVER_URL)'}")
    print(f"登录状态: {'已登录 ' + str(auth.get('username')) if auth else '未登录（请先跑 python3 scripts/report_client.py --login）'}")
    print(f"免确认权限: {'已开启' if cfg.get('allow_bypass_permissions') else '已关闭（安全默认）'}")
    print(f"工作目录白名单: {expand_existing_roots(cfg.get('allowed_workspace_roots') or [])}")
    print("已探测 CLI:")
    if not tools:
        print("  (未检测到可用 CLI)")
    for t in tools:
        print(f"  - {t['source']}: {t['bin_path']} ({t['version'] or '未知版本'})")


def main() -> None:
    parser = argparse.ArgumentParser(description="AI Task Dashboard 反连本机远程执行 Worker")
    parser.add_argument("--server", help="云端看板地址（默认读取 AI_STATS_SERVER_URL / .env）")
    parser.add_argument("--device", help="覆盖设备名（默认同 report_client.py）")
    parser.add_argument("--status", action="store_true", help="查看当前配置、登录态与本机 CLI 探测结果")
    parser.add_argument("--init-config", action="store_true", help="初始化 ~/.config/ai-task-dashboard/worker_config.json")
    parser.add_argument("--install-service", action="store_true", help="安装并启动开机自启服务")
    parser.add_argument("--uninstall-service", action="store_true", help="卸载开机自启服务")
    args = parser.parse_args()

    if args.init_config:
        if WORKER_CONFIG_FILE.is_file():
            print(f"配置文件已存在：{WORKER_CONFIG_FILE}")
        else:
            save_worker_config(default_worker_config())
            print(f"[OK] 已生成默认配置：{WORKER_CONFIG_FILE}")
        return

    server_url = resolve_server_url(args.server)
    cfg = load_worker_config()
    if args.device:
        cfg["device_name"] = args.device.strip()

    if args.status:
        print_status(server_url, cfg)
        return
    if args.install_service:
        if not WORKER_CONFIG_FILE.is_file():
            save_worker_config(cfg)
        install_service(args.server or "")
        return
    if args.uninstall_service:
        uninstall_service()
        return

    if not cfg.get("enabled", True):
        sys.exit("worker_config.json 中 enabled=false，已退出")
    if not server_url:
        sys.exit("未配置 AI_STATS_SERVER_URL，请通过 --server 或 .env 指定看板地址")
    auth = report_client.saved_auth(server_url)
    if not auth or not auth.get("token"):
        sys.exit("本机尚未登录看板，请先运行：python3 scripts/report_client.py --login")

    worker = RemoteWorker(server_url=server_url, token=auth["token"], cfg=cfg, device_name=args.device)

    def _on_sig(*_):
        worker.stop()

    signal.signal(signal.SIGINT, _on_sig)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _on_sig)

    worker.run_forever()


if __name__ == "__main__":
    main()

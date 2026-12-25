"""
Bark 推送通知模块（纯标准库实现，后台守护线程异步发送，不阻塞主请求链路）。
"""
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

from app import config
from app import logging_setup

logger = logging.getLogger("ai_task_dashboard.notifier")

_SOURCE_LABELS = {
    "antigravity": "Antigravity",
    "claude": "Claude Code",
    "codex": "Codex",
    "grok": "Grok Build",
}


def bark_urls() -> List[str]:
    raw = (config.BARK_URL or "").strip()
    if not raw:
        return []
    out: List[str] = []
    for part in raw.split(","):
        u = part.strip().rstrip("/")
        if u.startswith(("http://", "https://")):
            out.append(u)
    return out


def bark_enabled() -> bool:
    return bool(bark_urls())


def _mask_bark_url(url: str) -> str:
    """日志脱敏：隐藏 Bark URL 中的凭据、密钥路径段与查询参数（兼容自建子路径与带查询串形态）"""
    raw = (url or "").strip()
    if not raw:
        return raw
    try:
        parsed = urllib.parse.urlsplit(raw)
        if parsed.scheme and parsed.netloc:
            netloc = parsed.netloc
            if "@" in netloc:
                _, host_part = netloc.rsplit("@", 1)
                netloc = f"***@{host_part}"
            path = "/***" if parsed.path and parsed.path != "/" else parsed.path
            query = "***" if parsed.query else ""
            return urllib.parse.urlunsplit((parsed.scheme, netloc, path, query, ""))
    except Exception:
        pass
    return re.sub(r"(https?://[^/]+/).*", r"\1***", raw)


def build_task_deep_link(task_id: Optional[int]) -> str:
    if not task_id:
        return ""
    base = (config.DASHBOARD_PUBLIC_URL or "").strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        return ""
    return f"{base}/?task={int(task_id)}"


def send_bark_notification(
    title: str,
    body: str,
    *,
    url: str = "",
    group: str = "",
    level: str = "active",
    timeout: int = 8,
) -> bool:
    """同步发送 Bark JSON 推送；任意目标成功返回 True，失败仅记脱敏告警日志"""
    targets = bark_urls()
    if not targets:
        return False

    payload_dict: Dict[str, Any] = {
        "title": (title or "AI 任务看板")[:120],
        "body": (body or "")[:800],
        "group": (group or config.BARK_GROUP or "AI 任务看板")[:64],
        "level": level or "active",
    }
    if url:
        payload_dict["url"] = url
    if config.BARK_SOUND:
        payload_dict["sound"] = config.BARK_SOUND
    if config.BARK_ICON:
        payload_dict["icon"] = config.BARK_ICON

    payload = json.dumps(payload_dict, ensure_ascii=False).encode("utf-8")
    any_ok = False
    for target in targets:
        req = urllib.request.Request(
            target,
            data=payload,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        started = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status_code = getattr(resp, "status", 200)
                raw_body = resp.read(8192).decode("utf-8", "ignore")
                elapsed_ms = round((time.monotonic() - started) * 1000)
                if 200 <= status_code < 300:
                    trimmed = raw_body.strip()
                    if not trimmed:
                        any_ok = True
                        logger.info(
                            "Bark 推送成功: title=%s target=%s elapsed_ms=%s",
                            payload_dict["title"], _mask_bark_url(target), elapsed_ms,
                        )
                        continue
                    try:
                        parsed = json.loads(trimmed)
                    except ValueError:
                        logger.warning(
                            "Bark 推送返回非 JSON 响应 (HTTP %s elapsed_ms=%s): target=%s body=%s",
                            status_code,
                            elapsed_ms,
                            _mask_bark_url(target),
                            logging_setup.redact_log_text(trimmed[:160]),
                        )
                        continue
                    if not isinstance(parsed, dict):
                        logger.warning(
                            "Bark 推送返回非对象 JSON (HTTP %s elapsed_ms=%s): target=%s body=%s",
                            status_code,
                            elapsed_ms,
                            _mask_bark_url(target),
                            logging_setup.redact_log_text(trimmed[:160]),
                        )
                        continue
                    biz_code = parsed.get("code") if "code" in parsed else 200
                    code_ok = biz_code is None or (
                        not isinstance(biz_code, bool) and str(biz_code).strip() in ("200", "0")
                    )
                    if code_ok:
                        any_ok = True
                        logger.info(
                            "Bark 推送成功: title=%s target=%s elapsed_ms=%s",
                            payload_dict["title"], _mask_bark_url(target), elapsed_ms,
                        )
                    else:
                        logger.warning(
                            "Bark 业务返回失败 (code=%s elapsed_ms=%s): target=%s body=%s",
                            biz_code,
                            elapsed_ms,
                            _mask_bark_url(target),
                            logging_setup.redact_log_text(trimmed[:160]),
                        )
                else:
                    logger.warning("Bark 推送非 2xx (%s elapsed_ms=%s): %s", status_code, elapsed_ms, _mask_bark_url(target))
        except urllib.error.HTTPError as exc:
            elapsed_ms = round((time.monotonic() - started) * 1000)
            err_body = ""
            try:
                err_body = logging_setup.redact_log_text(exc.read(1024).decode("utf-8", "ignore"))[:160]
            except Exception:
                pass
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            logger.warning(
                "Bark 推送 HTTP %s (elapsed_ms=%s): target=%s body=%s",
                exc.code, elapsed_ms, _mask_bark_url(target), err_body or exc.reason,
            )
        except Exception as exc:
            elapsed_ms = round((time.monotonic() - started) * 1000)
            logger.warning(
                "Bark 推送异常 (%s elapsed_ms=%s): target=%s err=%s",
                type(exc).__name__, elapsed_ms, _mask_bark_url(target), logging_setup.redact_log_text(str(exc))[:160],
            )
    return any_ok


def format_task_completion_message(
    snapshot: Dict[str, Any],
    *,
    outcome: str = "completed",
    error_message: str = "",
) -> Dict[str, str]:
    src = str(snapshot.get("source") or "").strip().lower()
    src_label = _SOURCE_LABELS.get(src, src or "AI")
    if outcome == "failed":
        title = f"任务执行失败 · {src_label}"
    elif outcome == "aborted":
        title = f"任务已中止 · {src_label}"
    else:
        title = f"任务已完成 · {src_label}"

    task_name = str(snapshot.get("task_name") or snapshot.get("prompt") or "未命名会话").strip()
    if len(task_name) > 80:
        task_name = task_name[:79] + "…"

    meta_parts: List[str] = []
    model_name = str(snapshot.get("model_name") or "").strip()
    if model_name:
        meta_parts.append(model_name)
    rounds = snapshot.get("rounds")
    if rounds:
        meta_parts.append(f"{int(rounds)} 轮")
    cost_str = str(snapshot.get("cost_str") or "").strip()
    if cost_str and cost_str != "$0.00":
        meta_parts.append(cost_str)
    device_name = str(snapshot.get("device_name") or "").strip()
    if device_name:
        meta_parts.append(device_name)

    lines = [task_name]
    if meta_parts:
        lines.append(" · ".join(meta_parts))
    err = (error_message or "").strip()
    if err and outcome in ("failed", "aborted", "completed"):
        lines.append(f"原因：{err[:120]}")

    return {
        "title": title,
        "body": "\n".join(lines),
        "url": build_task_deep_link(snapshot.get("task_id")),
    }


def notify_task_completed_async(
    snapshot: Dict[str, Any],
    *,
    outcome: str = "completed",
    error_message: str = "",
) -> None:
    """在后台守护线程异步推送 Bark，避免阻塞上报或 WebSocket 事件处理"""
    if not bark_enabled():
        return
    msg = format_task_completion_message(snapshot, outcome=outcome, error_message=error_message)
    level = "timeSensitive" if outcome == "failed" else "active"

    def _worker():
        send_bark_notification(msg["title"], msg["body"], url=msg["url"], level=level)

    threading.Thread(target=_worker, name="bark-notify", daemon=True).start()

"""
服务端轮转日志初始化模块（纯标准库实现）：
- 默认落盘至 <数据库目录>/logs/app.log（容器内 /app/data/logs/app.log，随 data 卷持久化）
- 按大小自动轮转（默认 10MB × 5 份，上限约 60MB），统一使用北京时间（UTC+8）
- 内置敏感信息脱敏过滤器，防止 SECRET_PATH / GEMINI_API_KEY / BARK_URL / Bearer 令牌意外写入日志
"""
import logging
import os
import re
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

from app import config

_LOGGER_ROOT = "ai_task_dashboard"
_configured_path: Optional[str] = None

_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}", re.I)
_BARK_URL_RE = re.compile(r"(https?://(?:api\.day\.app|[^/\s]*bark[^/\s]*)/)[^\s?#\"'<>]+", re.I)
_SEC_PATH_RE = re.compile(r"/sec_[0-9a-fA-F]{12,}")
_API_KEY_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_-])AQ\.[A-Za-z0-9._-]{24,}(?![A-Za-z0-9_-])|\b(?:sk-[A-Za-z0-9_-]{12,}|AIza[0-9A-Za-z_-]{20,})\b)"
)
_PROXY_AUTH_RE = re.compile(r"(https?://)([^/\s:@]+:[^/\s@]+)@", re.I)


def redact_log_text(text: str) -> str:
    if not text:
        return text
    out = text
    for secret in (config.GEMINI_API_KEY, config.GEMINI_FALLBACK_API_KEY, config.SECRET_PATH):
        if secret and len(secret) >= 6 and secret in out:
            out = out.replace(secret, "***")
    if config.BARK_URL:
        for part in config.BARK_URL.split(","):
            u = part.strip().rstrip("/")
            if u and u in out:
                masked = re.sub(r"(https?://[^/]+/).*", r"\1***", u)
                out = out.replace(u, masked)
    out = _BEARER_RE.sub(r"\1***", out)
    out = _BARK_URL_RE.sub(r"\1***", out)
    out = _SEC_PATH_RE.sub("/sec_***", out)
    out = _API_KEY_RE.sub("***", out)
    out = _PROXY_AUTH_RE.sub(r"\1***@", out)
    return out


class _SecretRedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            redacted = redact_log_text(msg)
            if redacted != msg:
                record.msg = redacted
                record.args = None
        except Exception:
            pass
        return True


class _RedactingFormatterProxy(logging.Formatter):
    """包装第三方 logger（如 uvicorn）已有 Formatter，对完整输出（含异常栈）统一脱敏"""

    def __init__(self, inner: Optional[logging.Formatter]) -> None:
        super().__init__()
        self._inner = inner or logging.Formatter("%(levelname)s: %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        return redact_log_text(self._inner.format(record))


class _CSTFormatter(logging.Formatter):
    def formatTime(self, record: logging.LogRecord, datefmt: Optional[str] = None) -> str:
        dt = datetime.fromtimestamp(record.created, tz=config.CST)
        if datefmt:
            return dt.strftime(datefmt)
        return dt.strftime("%Y-%m-%d %H:%M:%S")

    def format(self, record: logging.LogRecord) -> str:
        # 对包含 exc_info / stack_info 在内的最终完整日志文本统一脱敏
        return redact_log_text(super().format(record))


class _PrivateRotatingFileHandler(RotatingFileHandler):
    """确保首次创建及每次轮转新建的日志文件均保持 0o600 权限"""

    def _open(self):
        stream = super()._open()
        if os.name != "nt":
            try:
                os.chmod(self.baseFilename, 0o600)
            except OSError:
                pass
        return stream


class _ExcludeUvicornAccessFilter(logging.Filter):
    """允许 uvicorn 与 uvicorn.error 落盘，但过滤高频 uvicorn.access 防止刷爆 app.log"""

    def filter(self, record: logging.LogRecord) -> bool:
        return record.name != "uvicorn.access"


def _install_uvicorn_redaction(file_handler: Optional[logging.Handler] = None) -> None:
    """为 uvicorn / uvicorn.access / uvicorn.error 挂载脱敏，并把 uvicorn 错误日志同步落盘到 app.log"""
    for name in ("uvicorn", "uvicorn.access", "uvicorn.error"):
        lg = logging.getLogger(name)
        for h in list(lg.handlers):
            if getattr(h, "_ai_dashboard_managed_file", False):
                lg.removeHandler(h)
                continue
            if not isinstance(h.formatter, _RedactingFormatterProxy):
                h.setFormatter(_RedactingFormatterProxy(h.formatter))
    if file_handler is not None:
        uv_root = logging.getLogger("uvicorn")
        uv_err = logging.getLogger("uvicorn.error")
        setattr(file_handler, "_ai_dashboard_managed_file", True)
        if not any(isinstance(f, _ExcludeUvicornAccessFilter) for f in file_handler.filters):
            file_handler.addFilter(_ExcludeUvicornAccessFilter())
        uv_root.addHandler(file_handler)
        # 若 uvicorn.error 关闭了向上冒泡，单独挂载避免遗漏崩溃堆栈
        if not uv_err.propagate:
            uv_err.addHandler(file_handler)


def resolve_log_file() -> Optional[Path]:
    raw = (config.LOG_FILE or "").strip()
    if raw.lower() in ("off", "none", "false", "0"):
        return None
    if raw:
        return Path(raw)
    db_url = config.DATABASE_URL or ""
    if db_url.startswith("sqlite:///"):
        raw_db = db_url.replace("sqlite:///", "", 1).strip()
        if not raw_db or raw_db == ":memory:" or raw_db.startswith("file::memory:"):
            return None
        db_path = Path(raw_db)
        return db_path.parent / "logs" / "app.log"
    return Path("./data/logs/app.log")


def setup_logging(force: bool = False) -> Optional[Path]:
    """初始化 ai_task_dashboard 命名空间轮转文件日志与控制台输出，幂等可重入"""
    global _configured_path
    log_path = resolve_log_file()
    key = str(log_path.resolve()) if log_path else "off"

    root_logger = logging.getLogger(_LOGGER_ROOT)
    level_name = (config.LOG_LEVEL or "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    root_logger.setLevel(level)
    root_logger.propagate = False

    if not force and _configured_path == key and root_logger.handlers:
        existing_fh = next((h for h in root_logger.handlers if isinstance(h, RotatingFileHandler)), None)
        _install_uvicorn_redaction(existing_fh)
        return log_path

    for h in list(root_logger.handlers):
        root_logger.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass

    fmt = _CSTFormatter("[%(asctime)s] [%(levelname)s] [%(name)s] %(message)s")
    redactor = _SecretRedactionFilter()

    stream_handler = logging.StreamHandler()
    stream_handler.setLevel(level)
    stream_handler.setFormatter(fmt)
    stream_handler.addFilter(redactor)
    root_logger.addHandler(stream_handler)

    actual_path: Optional[Path] = None
    file_handler: Optional[RotatingFileHandler] = None
    if log_path is not None:
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            file_handler = _PrivateRotatingFileHandler(
                filename=str(log_path),
                maxBytes=config.LOG_MAX_BYTES,
                backupCount=config.LOG_BACKUP_COUNT,
                encoding="utf-8",
            )
            file_handler.setLevel(level)
            file_handler.setFormatter(fmt)
            file_handler.addFilter(redactor)
            root_logger.addHandler(file_handler)
            actual_path = log_path
        except OSError as exc:
            root_logger.warning("无法初始化轮转日志文件 %s：%s（仅保留控制台输出）", log_path, exc)

    _install_uvicorn_redaction(file_handler)
    _configured_path = key
    return actual_path

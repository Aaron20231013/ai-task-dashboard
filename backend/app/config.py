import os
from datetime import timedelta, timezone
from pathlib import Path


def _load_app_version() -> str:
    """读取 VERSION 文件（容器内 /app/VERSION，本地开发为仓库根目录 VERSION）"""
    here = Path(__file__).resolve()
    for cand in (here.parents[1] / "VERSION", here.parents[2] / "VERSION"):
        if cand.is_file():
            ver = cand.read_text(encoding="utf-8").strip()
            if ver:
                return ver
    return "0.0.0"


APP_VERSION = _load_app_version()
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./data/tasks.db")

# 是否开放注册；只给自己用时，建好账号后可设为 false
ALLOW_REGISTER = os.getenv("ALLOW_REGISTER", "true").strip().lower() not in ("0", "false", "no")

# 是否暴露 FastAPI /docs 与 /openapi.json，生产环境默认关闭
ENABLE_DOCS = os.getenv("ENABLE_DOCS", "false").strip().lower() in ("1", "true", "yes")

# 登录与注册防爆破参数（滑动窗口与锁定时长）
LOGIN_WINDOW_SECONDS = max(60, int(os.getenv("LOGIN_WINDOW_SECONDS") or "900"))
LOGIN_LOCKOUT_SECONDS = max(60, int(os.getenv("LOGIN_LOCKOUT_SECONDS") or "900"))
LOGIN_MAX_FAILS_PER_USER = max(3, int(os.getenv("LOGIN_MAX_FAILS_PER_USER") or "5"))
LOGIN_MAX_FAILS_PER_IP = max(5, int(os.getenv("LOGIN_MAX_FAILS_PER_IP") or "15"))
REGISTER_MAX_PER_IP = max(3, int(os.getenv("REGISTER_MAX_PER_IP") or "5"))

# 网页登录有效期（天）；上报客户端的令牌不过期，退出登录或改密码时作废
WEB_TOKEN_DAYS = int(os.getenv("WEB_TOKEN_DAYS", "30"))

# 免登录分享链接默认有效期（小时）
SHARE_TOKEN_HOURS = int(os.getenv("SHARE_TOKEN_HOURS", "24"))

# 进行中状态超时自动结束阈值（分钟）；超过该时长无新状态更新则不再视为进行中
RUNNING_TIMEOUT_MINUTES = max(1, int(os.getenv("RUNNING_TIMEOUT_MINUTES", "60")))

# 安全访问路径前缀 (为空则走根路径，非空则隐藏真实服务)
SECRET_PATH = os.getenv("SECRET_PATH", "").strip("/")

# Gemini Decision 2 打分服务配置（仅手动触发时调用）
GEMINI_API_BASE_URL = os.getenv("GEMINI_API_BASE_URL", "https://generativelanguage.googleapis.com").strip().rstrip("/")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
# 主网关（中转）触发连续 429 时的官方 AI Studio 降级配置（留空密钥则禁用降级）
GEMINI_FALLBACK_API_BASE_URL = (
    os.getenv("GEMINI_FALLBACK_API_BASE_URL", "https://generativelanguage.googleapis.com").strip().rstrip("/")
    or "https://generativelanguage.googleapis.com"
)
GEMINI_FALLBACK_API_KEY = os.getenv("GEMINI_FALLBACK_API_KEY", "").strip()
GEMINI_FALLBACK_PROXY = os.getenv("GEMINI_FALLBACK_PROXY", "").strip()
GEMINI_FALLBACK_TRIGGER_429_COUNT = max(1, min(10, int(os.getenv("GEMINI_FALLBACK_TRIGGER_429_COUNT") or "3")))
GEMINI_FALLBACK_COOLDOWN_SECONDS = max(0, min(86400, int(os.getenv("GEMINI_FALLBACK_COOLDOWN_SECONDS") or "300")))
GEMINI_DECISION_MODEL = os.getenv("GEMINI_DECISION_MODEL", "gemini-decision-2").strip() or "gemini-decision-2"
GEMINI_DECISION_TIMEOUT = max(5, int(os.getenv("GEMINI_DECISION_TIMEOUT") or "60"))
GEMINI_DECISION_CONCURRENCY = max(1, min(16, int(os.getenv("GEMINI_DECISION_CONCURRENCY") or "3")))
GEMINI_DECISION_PACK_MAX_TASKS = max(1, min(100, int(os.getenv("GEMINI_DECISION_PACK_MAX_TASKS") or "10")))
GEMINI_DECISION_PACK_MAX_TOKENS = max(4000, min(220000, int(os.getenv("GEMINI_DECISION_PACK_MAX_TOKENS") or "48000")))
GEMINI_DECISION_FOLLOWUP_PACK_MAX_TASKS = max(
    1, min(30, int(os.getenv("GEMINI_DECISION_FOLLOWUP_PACK_MAX_TASKS") or "6"))
)

# 两段式语音输入配置（复用 GEMINI_API_BASE_URL / GEMINI_API_KEY）
GEMINI_VOICE_TRANSCRIBE_MODEL = (
    os.getenv("GEMINI_VOICE_TRANSCRIBE_MODEL", "gemini-transcribe-1").strip() or "gemini-transcribe-1"
)
GEMINI_VOICE_REFINE_MODEL = (
    os.getenv("GEMINI_VOICE_REFINE_MODEL", "gemini-helium").strip() or "gemini-helium"
)
_VALID_VOICE_THINKING_LEVELS = {"minimal", "low", "medium", "high", "extra_high", "off"}
_raw_voice_thinking = os.getenv("GEMINI_VOICE_REFINE_THINKING_LEVEL", "low").strip().lower()
GEMINI_VOICE_REFINE_THINKING_LEVEL = (
    _raw_voice_thinking if _raw_voice_thinking in _VALID_VOICE_THINKING_LEVELS else "low"
)
GEMINI_VOICE_TIMEOUT = max(10, int(os.getenv("GEMINI_VOICE_TIMEOUT") or "30"))
# 语音输入是否在主网关连续 429 时降级至官方接口（默认关闭，关闭时遇 429 直接报错）
GEMINI_VOICE_FALLBACK_ENABLED = (
    os.getenv("GEMINI_VOICE_FALLBACK_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
)

# 敏感会话跳过 AI 打分配置（逗号分隔，命中工作区目录名或自定义关键词时直接跳过并标注）
AI_SCORE_SENSITIVE_WORKSPACES = [
    x.strip().lower()
    for x in os.getenv("AI_SCORE_SENSITIVE_WORKSPACES", "").split(",")
    if x.strip()
]
AI_SCORE_SENSITIVE_KEYWORDS = [
    x.strip().lower()
    for x in os.getenv("AI_SCORE_SENSITIVE_KEYWORDS", "").split(",")
    if x.strip()
]

# Bark 完成后推送配置（留空则隐藏/禁用，多个地址可用逗号分隔）
BARK_URL = os.getenv("BARK_URL", "").strip()
BARK_GROUP = os.getenv("BARK_GROUP", "AI 任务看板").strip() or "AI 任务看板"
BARK_SOUND = os.getenv("BARK_SOUND", "").strip()
BARK_ICON = os.getenv("BARK_ICON", "").strip()
# 点击推送直达看板详情的公网根地址（未单独设置时自动回退 AI_STATS_SERVER_URL）
DASHBOARD_PUBLIC_URL = (
    os.getenv("DASHBOARD_PUBLIC_URL") or os.getenv("AI_STATS_SERVER_URL") or ""
).strip().rstrip("/")

# 服务端轮转日志配置（默认落盘至 <数据库目录>/logs/app.log，单文件 10MB × 5 份；设 LOG_FILE=off 可关闭文件日志）
LOG_FILE = os.getenv("LOG_FILE", "").strip()
LOG_LEVEL = (os.getenv("LOG_LEVEL") or "INFO").strip().upper()
LOG_MAX_BYTES = max(1024 * 1024, int(os.getenv("LOG_MAX_BYTES") or str(10 * 1024 * 1024)))
LOG_BACKUP_COUNT = max(1, min(30, int(os.getenv("LOG_BACKUP_COUNT") or "5")))

# 任务日期统一按北京时间计算，与客户端一致
CST = timezone(timedelta(hours=8))

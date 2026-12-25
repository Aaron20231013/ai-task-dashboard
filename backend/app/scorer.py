import json
import logging
import math
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from sqlalchemy import func, inspect, or_
from sqlalchemy.orm import Session, undefer

from app import config
from app import gemini_fallback
from app import logging_setup
from app.config import CST
from app.database import SessionLocal, begin_write
from app.models import AITask, utcnow

# 1–10 分制与旧三档评价的双向映射
LEGACY_RATING_TO_SCORE = {"好": 10.0, "中": 5.5, "差": 1.0}

# Paid Tier 输入单价：Gemini Decision 2 为 $0.10 / 1M input tokens，0 output tokens
DECISION_INPUT_PRICE_PER_M = 0.10

# 发往 Decision 2 的单会话最大字符数与单条消息上限（过滤无关噪音，控费且提准）
MAX_SERIALIZED_CHARS = 32000
MAX_USER_MSG_CHARS = 2400
MAX_ASSISTANT_MSG_CHARS = 3000

# 评分规则版本号（写入 score_meta.scorer_version，便于后续口径对比与校准）
SCORER_VERSION = "2.3"

# 跨会话返工归因的时间回溯窗口、触发阈值、归因置信度门槛与最大候选数
FOLLOWUP_LOOKBACK_HOURS = 72
FOLLOWUP_REF_LOOKBACK_HOURS = 168
FOLLOWUP_TRIGGER_THRESHOLD = 0.42
FOLLOWUP_ATTR_CONFIDENCE = 0.78
FOLLOWUP_TYPE_CONFIDENCE = 0.65
FOLLOWUP_MIN_SEVERITY = 0.50
FOLLOWUP_MAX_CANDIDATES = 8
FOLLOWUP_CANDIDATE_SCAN_LIMIT = 80
FOLLOWUP_VALID_TYPES = ("defect_fix", "iterative_refinement", "new_feature", "continuation")
COMPLETION_VALID_STATUSES = ("completed", "paused_or_partial", "failed_or_incomplete")
MAX_TOTAL_PENALTY = 4.5
_SPLIT_DAY_SUFFIX_RE = re.compile(r"^(.+)_(\d{8})$")
_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
_SHORT_HEX_ID_RE = re.compile(r"(?<![0-9a-fA-FxX#])[0-9a-fA-F]{8}(?![0-9a-fA-F])")
_POLLING_STATUS_RE = re.compile(r"(?:仍在运行|秒后复查|正在等待|正在读取|已设置定时检查|接下来开始)")
_DIAGNOSIS_HINT_RE = re.compile(
    r"(?:缺陷|高危|漏洞|泄漏|泄露|根因|报错|失败|异常|边界|回归|展示不全|截断|遗漏|审查|review|\bbug\b|\bissue\b|\berror\b|\bbroken\b|\bregression\b|修复)",
    re.IGNORECASE,
)
_CONTROL_CMD_RE = re.compile(r"^/(?:compact|clear|status|help|exit|quit|reset)\s*$", re.IGNORECASE)
_QUESTION_PREFIX_RE = re.compile(r"^\d+、")
_ACK_ONLY_RE = re.compile(
    r"^(?:ok|ok了|好的|好|嗯|嗯嗯|行|收到|谢谢|多谢|感谢|辛苦了?|不错|很好|挺好的|很不错|可以|可以的|可以了|看起来可以|看着不错|没问题|没啥问题|明白了|知道了|搞定|完美|赞|正常了|这次正常了|解决了|已解决|生效了|就这样吧?|先这样吧?|thanks|thx|lgtm|great)(?:[，,。.！!~]*\s*(?:谢谢|感谢|辛苦了?))?$",
    re.IGNORECASE,
)
_TOOL_SUMMARY_ROLE = "__tool_summary__"

# 纯工具调用 / 占位回复。采集器生成的子代理用量摘要带有模型名，也不能当成实际交付。
_TOOL_ONLY_RE = re.compile(
    r"^(?:执行工具调用:\s*.+|\[工具调用:\s*.+\]|\[子代理\] .* · \d+ 次请求(?: · .*)?"
    r"|思考完成\s*\(模型已输出\)|系统已输出|模型已回复)\s*$",
    re.MULTILINE,
)

# 脱敏正则：避免把本地密钥、私钥、Token、隐藏路径、连接串、公网 IP、邮箱、手机号、身份证、本机用户名发往外部打分模型
# 同时保留协议/端口/项目名与语义占位符，确保 Decision 2 评分与跨会话归因准确度不受影响
_SANITIZE_PATTERNS = [
    # 1. PEM 私钥块（优先整块替换）
    (
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
        "[REDACTED_PRIVATE_KEY]",
    ),
    # 2. 带账号密码的 URI/DSN 连接串（保留协议、主机和库名）
    (
        re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]{1,15}://)(?:[^/\s:@'\"`]+:[^/\s@'\"`]+|:[^/\s@'\"`]+)@"),
        r"\1[REDACTED_CRED]@",
    ),
    # 3. 常见 Webhook / Bark 推送地址中的密钥段（含自建 bark 域名与子路径）
    (
        re.compile(
            r"(?i)(https?://(?:qyapi\.weixin\.qq\.com/cgi-bin/webhook/send\?key=|"
            r"oapi\.dingtalk\.com/robot/send\?access_token=|"
            r"open\.feishu\.cn/open-apis/bot/v2/hook/|"
            r"(?:api\.day\.app|[^/\s]*bark[^/\s]*)/))[^\s'\"`&<>)]+"
        ),
        r"\1[REDACTED_KEY]",
    ),
    # 4. 隐藏访问路径前缀 /sec_... 或独立 12+ 位 hex sec_...
    (re.compile(r"(?<=/)sec_[A-Za-z0-9_-]{8,}(?=[/?#\s'\"`]|$)"), "[REDACTED_SECRET_PATH]"),
    (re.compile(r"\bsec_[0-9a-fA-F]{12,}\b"), "[REDACTED_SECRET_PATH]"),
    # 5. 主流模型/云厂商/代码平台 API Key 与 Token
    (re.compile(r"\bsk-[A-Za-z0-9_-]{14,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"(?<![A-Za-z0-9_-])AQ\.[A-Za-z0-9._-]{24,}(?![A-Za-z0-9_-])"), "[REDACTED_KEY]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"(?<![A-Za-z0-9])LTAI[A-Za-z0-9]{12,}(?![A-Za-z0-9])"), "[REDACTED_KEY]"),
    (re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9])"), "[REDACTED_KEY]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "[REDACTED_TOKEN]"),
    # 6. JWT、Authorization（Bearer/Basic）、Cookie 头
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), "[REDACTED_JWT]"),
    (re.compile(r"(?i)\b(Bearer|Basic)(\s+)[A-Za-z0-9._+/=-]{12,}"), r"\1\2[REDACTED_TOKEN]"),
    (re.compile(r"(?i)(x-goog-api-key\s*[:=]\s*)['\"]?[^\s'\"\\,;]{8,}['\"]?"), r"\1[REDACTED_KEY]"),
    (re.compile(r"(?im)^(\s*(?:Set-)?Cookie\s*:\s*)[^\r\n]+$"), r"\1[REDACTED_COOKIE]"),
    (re.compile(r"(?i)(['\"]\s*(?:Set-)?Cookie\s*:\s*)[^'\"\r\n]+(['\"])"), r"\1[REDACTED_COOKIE]\2"),
    # 7. 敏感配置键值（支持带下划线前缀如 GEMINI_API_KEY / PG_PASSWORD，排除纯数字计数/布尔/已脱敏占位符）
    (
        re.compile(
            r"(?i)(['\"]?(?<![A-Za-z0-9])(?:password|passwd|pwd|db[_-]?pass(?:word)?|redis[_-]?pass(?:word)?|mysql[_-]?pwd|"
            r"api[_-]?key|access[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|session[_-]?token|"
            r"secret[_-]?key|secret[_-]?path|client[_-]?secret|private[_-]?key|bark[_-]?key|jwt[_-]?secret|"
            r"webhook[_-]?secret|token|secret)\b['\"]?\s*[:=]\s*['\"]?)"
            r"(?!\[REDACTED|true\b|false\b|null\b|none\b|\d+(?=[\s'\"\\,;{}()\[\]]|$))([^\s'\"\\,;{}()\[\]]{8,})(['\"]?)"
        ),
        r"\1[REDACTED]\3",
    ),
    # 8. 本机绝对路径里的系统用户名（保留项目名与相对路径，同时覆盖末尾无斜杠的裸主目录路径）
    (re.compile(r"(?<=file://)/(?:Users|home)/[^/\s'\"`<>),;:]+(?=[/\s'\"`<>),;:]|$)"), "<HOME>"),
    (re.compile(r"(?<![A-Za-z0-9_])/(?:Users|home)/[^/\s'\"`<>),;:]+(?=[/\s'\"`<>),;:]|$)"), "<HOME>"),
    (re.compile(r"(?i)(?<![A-Za-z0-9_])[A-Z]:\\Users\\[^\\\s'\"`<>),;:]+(?=[\\\s'\"`<>),;:]|$)"), "<HOME>"),
    (re.compile(r"(?i)(?<![A-Za-z0-9_])[A-Z]:/Users/[^/\s'\"`<>),;:]+(?=[/\s'\"`<>),;:]|$)"), "<HOME>"),
    # 9. 个人标识信息：统一社会信用代码/税号、带标签私人字段、邮箱、手机/固话、身份证、车牌（银行卡走下方 Luhn 校验回调）
    (
        re.compile(r"\b(?:91|92|93|51|52|53|11|12|13)[0-9A-HJ-NPQRTUWXY]{16}\b"),
        "[REDACTED_TAX_ID]",
    ),
    (
        re.compile(
            r"((?:真实姓名|姓名|收件人|联系人|家庭住址|收货地址|通讯地址|联系地址|详细地址|"
            r"微信号?|QQ号?|开户银行|开户行|银行账号|对公账户|纳税人识别号|税号|统一社会信用代码)"
            r"\s*[:：]\s*)(?!\[REDACTED)[^\s,，。；;'\"<>()（）\[\]\r\n]{2,}"
        ),
        r"\1[REDACTED_PII]",
    ),
    (
        re.compile(
            r"(?<![A-Za-z0-9._%+-])(?!git@(?:github|gitlab|gitee|bitbucket)\.)"
            r"[A-Za-z0-9._%+-]{2,}@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9.-])"
        ),
        "[REDACTED_EMAIL]",
    ),
    (re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), "[REDACTED_PHONE]"),
    (re.compile(r"(?<!\d)0(?:10|2\d|[3-9]\d{2})[- ]\d{7,8}(?!\d)"), "[REDACTED_PHONE]"),
    (re.compile(r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"), "[REDACTED_ID]"),
    (
        re.compile(
            r"(?<![A-Za-z0-9])[京津沪渝冀豫云辽黑湘皖鲁新苏浙赣鄂桂甘晋蒙陕吉闽贵粤青藏川宁琼]"
            r"[A-HJ-NP-Z][·•\- ]?(?=(?:[A-HJ-NP-Z0-9]*\d){2})[A-HJ-NP-Z0-9]{5,6}(?![A-Za-z0-9])"
        ),
        "[REDACTED_PLATE]",
    ),
]

# 敏感/高敏隐私会话本地预判规则（直接跳过 Decision 2，不外发也不触发云端风控）
_PRIVACY_TOPIC_RE = re.compile(
    r"(?:电子税务局|数电发票|季度零申报|jiangsu-etax|个人所得税申报|银行流水|"
    r"身份证正反面|身份证照片|体检报告|病历诊断|个人征信报告|开票抬头|专票.*税点)",
    re.IGNORECASE,
)
_STRONG_RISK_TOPIC_RE = re.compile(
    r"(?:drama-script-masker|prohibited\s+use\s+policy|敏感词拦截|原味尺度|可逆脱敏|"
    r"绕过风控|反侦察|免杀木马|钓鱼攻击|社工库|色情内容|成人视频|裸聊|博彩平台|自残|自杀方法)",
    re.IGNORECASE,
)
_SAFETY_BLOCK_ERROR_RE = re.compile(
    r"(?:PROHIBITED_CONTENT|HARM_CATEGORY|BLOCK_REASON|blockReason|IMAGE_SAFETY|SPII|RECITATION|"
    r"\bSAFETY\b|prohibited\s+use|content\s+policy|policy\s+violation|unsafe\s+content|"
    r"blocked\s+(?:by|due\s+to)\s+(?:safety|policy|content)|prompt\s+(?:was\s+)?blocked)",
    re.IGNORECASE,
)
_NON_SAFETY_BLOCK_RE = re.compile(
    r"(?:API_KEY_[A-Z_]+|IP_ADDRESS_BLOCKED|HTTP_REFERRER_BLOCKED|ANDROID_APP_BLOCKED|IOS_APP_BLOCKED|"
    r"RESOURCE_EXHAUSTED|BILLING_NOT_ACTIVE|QUOTA_EXCEEDED)",
    re.IGNORECASE,
)


def _is_safety_block_text(text: str) -> bool:
    if not text or _NON_SAFETY_BLOCK_RE.search(text):
        return False
    return bool(_SAFETY_BLOCK_ERROR_RE.search(text))


_BANK_CARD_RE = re.compile(r"(?<!\d)(?:62\d{14,17}|(?:4|5[1-5])\d{15})(?!\d)")


def _luhn_valid(num: str) -> bool:
    total = 0
    for idx, ch in enumerate(reversed(num)):
        d = ord(ch) - 48
        if idx % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _redact_bank_card(match: re.Match) -> str:
    raw = match.group(0)
    return "[REDACTED_BANK_CARD]" if _luhn_valid(raw) else raw

_IPV4_RE = re.compile(r"(?<![A-Za-z0-9_.])(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?![A-Za-z0-9_.])")


def _redact_public_ipv4(match: re.Match) -> str:
    octets = [int(match.group(i)) for i in range(1, 5)]
    if any(o > 255 for o in octets):
        return match.group(0)
    a, b = octets[0], octets[1]
    # 保留回环、未指定、RFC1918 内网与链路本地地址，避免破坏本地排障上下文
    if a in (0, 10, 127) or (a == 192 and b == 168) or (a == 172 and 16 <= b <= 31) or (a == 169 and b == 254):
        return match.group(0)
    return "[REDACTED_IP]"

_WORD_RE = re.compile(r"[A-Za-z0-9_./-]{3,}|[\u4e00-\u9fff]{2,}")


class DecisionApiError(RuntimeError):
    """调用 Gemini Decisions API 失败"""


class _BatchStopped(Exception):
    """取消或熔断后不再发起新请求，保留在途请求已经返回的结果。"""


class _IncompleteAnswers(DecisionApiError):
    """模型未返回可用于打分的完整答案。"""


class DecisionSafetyBlockedError(DecisionApiError):
    """云端 Gemini Decisions API 触发安全/内容策略风控拦截"""


class DecisionRateLimitError(DecisionApiError):
    """云端 Gemini Decisions API 触发 HTTP 429 限流或配额耗尽"""

    def __init__(
        self,
        message: str,
        *,
        is_quota_exhausted: bool = False,
        retry_after: Optional[float] = None,
        resume_at: Optional[str] = None,
        raw_detail: str = "",
    ):
        super().__init__(message)
        self.is_quota_exhausted = bool(is_quota_exhausted)
        self.retry_after = retry_after
        self.resume_at = resume_at
        self.raw_detail = raw_detail


_DAILY_QUOTA_RE = re.compile(
    r"daily\s+(?:limit|quota)|(?:requests?|tokens?)\s+per\s+day|\brpd\b|per_day",
    re.IGNORECASE,
)
_COOLING_POOL_RE = re.compile(
    r"all\s+available\s+accounts.*cooling\s+down|cooling\s+down",
    re.IGNORECASE,
)
_MINUTE_RATE_LIMIT_RE = re.compile(
    r"(?:requests?|tokens?)\s+per\s+minute|per_minute|per\s+minute|\brpm\b|\btpm\b",
    re.IGNORECASE,
)
_GENERIC_QUOTA_RE = re.compile(
    r"quota\s+exceeded|exceeded\s+your\s+current\s+quota",
    re.IGNORECASE,
)
_RESUME_AT_RE = re.compile(
    r"earliest\s+available\s+at\s+([0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2})?(?:Z|[+-][0-9]{2}:?[0-9]{2})?)",
    re.IGNORECASE,
)
_RETRY_IN_SEC_RE = re.compile(r"retry\s+(?:in|after)\s+(\d+(?:\.\d+)?)\s*(?:s|sec|seconds?)\b", re.IGNORECASE)
_SHORT_COOLDOWN_MAX_SECONDS = 20.0


def _parse_retry_after_header(headers: Any) -> Optional[float]:
    if headers is None:
        return None
    ra_raw = None
    try:
        ra_raw = headers.get("Retry-After") or headers.get("retry-after")
    except Exception:
        return None
    if ra_raw is None:
        return None
    raw_str = str(ra_raw).strip()
    if not raw_str:
        return None
    try:
        val = float(raw_str)
        if math.isfinite(val) and val > 0:
            return max(0.5, val)
        return None
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        if delta > 0:
            return max(0.5, delta)
    except Exception:
        pass
    return None


def _seconds_until_iso(ts_str: Optional[str]) -> Optional[float]:
    if not ts_str:
        return None
    try:
        norm = ts_str.strip().replace(" ", "T")
        if norm.endswith("Z"):
            norm = norm[:-1] + "+00:00"
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=CST)
        return (dt - datetime.now(timezone.utc)).total_seconds()
    except Exception:
        return None


def _classify_rate_limit_error(
    err_body: str,
    headers: Any = None,
) -> Tuple[bool, Optional[float], Optional[str], str]:
    """
    区分硬限流（日配额耗尽/长时账号池冷却）与软限流（瞬时 RPM/TPM/短时重试），提取恢复时间与 Retry-After。
    注意：Google 分钟级 RPM/TPM 报错同样包含 'exceeded your current quota'，需结合 per_minute 与短时 retry 提示避免误掐死。
    """
    text = err_body or ""
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
            msg = str(parsed["error"].get("message") or "").strip()
            if msg:
                text = msg
    except Exception:
        pass

    resume_match = _RESUME_AT_RE.search(text)
    resume_at = resume_match.group(1).strip() if resume_match else None
    resume_delta = _seconds_until_iso(resume_at)

    retry_after = _parse_retry_after_header(headers)
    if retry_after is None:
        m_sec = _RETRY_IN_SEC_RE.search(text)
        if m_sec:
            try:
                raw_retry_sec = float(m_sec.group(1))
                if math.isfinite(raw_retry_sec) and raw_retry_sec > 0:
                    retry_after = max(0.5, raw_retry_sec)
            except Exception:
                pass

    has_daily = bool(_DAILY_QUOTA_RE.search(text))
    has_cooling = bool(_COOLING_POOL_RE.search(text))
    has_minute = bool(_MINUTE_RATE_LIMIT_RE.search(text))
    has_generic_quota = bool(_GENERIC_QUOTA_RE.search(text))
    has_short_retry = retry_after is not None and retry_after <= _SHORT_COOLDOWN_MAX_SECONDS

    if has_daily:
        is_quota = True
    elif has_cooling:
        # 若账号池明确给出了 <=20s 的极短冷却恢复时间，按软限流等待重试而非直接掐死
        if resume_delta is not None and 0 < resume_delta <= _SHORT_COOLDOWN_MAX_SECONDS:
            is_quota = False
            if retry_after is None:
                retry_after = max(1.0, resume_delta)
        else:
            is_quota = True
    elif has_minute:
        is_quota = False
    elif has_generic_quota:
        is_quota = not has_short_retry
    else:
        is_quota = False

    if is_quota:
        if resume_at:
            friendly = f"Decisions API 配额已耗尽或账号池冷却中（预计最早恢复：{resume_at}）"
        else:
            friendly = "Decisions API 日配额或账号池额度已耗尽"
    else:
        if retry_after is not None:
            friendly = f"Decisions API 触发 429 频率限流（建议等待约 {int(round(retry_after))}s 后重试）"
        else:
            friendly = "Decisions API 触发 429 频率限流，多次退避重试后仍受限"

    return is_quota, retry_after, resume_at, friendly


def detect_sensitive_text_reason(text: str) -> Optional[Tuple[str, str]]:
    """对任意即将外发的纯文本执行敏感词、风控话题与个人隐私匹配"""
    if not text:
        return None
    lowered = text.lower()
    for kw in config.AI_SCORE_SENSITIVE_KEYWORDS:
        if kw and kw in lowered:
            return ("sensitive_custom", "自定义敏感词跳过")
    if _STRONG_RISK_TOPIC_RE.search(text):
        return ("sensitive_topic", "敏感话题（防风控跳过）")
    if _PRIVACY_TOPIC_RE.search(text):
        return ("personal_privacy", "个人隐私会话")
    return None


def detect_sensitive_skip_reason(
    task_name: Optional[str] = None,
    workspace_path: Optional[str] = None,
    questions: Optional[str] = None,
    messages: Optional[List[Dict[str, Any]]] = None,
) -> Optional[Tuple[str, str]]:
    """
    本地预判敏感/高敏隐私会话，命中时直接跳过 Decision 2 并返回 (category, reason)，避免隐私外发或触发云端风控。
    注意：仅做路径字符串与文本匹配，不读取或扫描任何本地目录。
    """
    ws_norm = (workspace_path or "").replace("\\", "/").lower()
    if ws_norm and config.AI_SCORE_SENSITIVE_WORKSPACES:
        segments = [seg for seg in ws_norm.split("/") if seg]
        for kw in config.AI_SCORE_SENSITIVE_WORKSPACES:
            if any(seg == kw or kw in seg for seg in segments):
                return ("sensitive_workspace", "敏感工作区")

    probe_parts: List[str] = [task_name or "", questions or ""]
    if messages:
        # 覆盖单条助手回复序列化上限（MAX_ASSISTANT_MSG_CHARS=3000）的头尾片段，避免中段盲区
        budget = 80_000
        for m in messages:
            if budget <= 0:
                break
            c = str(m.get("content") or "")
            if not c:
                continue
            chunk = c if len(c) <= 3200 else f"{c[:2000]}\n{c[-1200:]}"
            if len(chunk) > budget:
                chunk = chunk[:budget]
            probe_parts.append(chunk)
            budget -= len(chunk)
    combined = "\n".join(p for p in probe_parts if p)
    return detect_sensitive_text_reason(combined)


def mark_task_skipped(
    task: AITask,
    reason: str,
    category: str = "sensitive_topic",
    *,
    db: Optional[Session] = None,
    user_id: Optional[int] = None,
) -> Dict[str, Any]:
    """将敏感/隐私/风控拦截会话标注为 skipped（不参与均分统计，保留人工覆盖能力；同步解除旧跨会话连带扣分）"""
    old_meta = parse_score_meta(task.score_meta_json)
    old_origin_id = (old_meta.get("fixed_origin") or {}).get("task_id")
    if db is not None and user_id is not None and old_origin_id:
        _detach_old_followup_link(db, user_id, task.id, old_origin_id)
    meta: Dict[str, Any] = {
        "skipped": True,
        "skip_reason": reason,
        "skip_category": category,
        "skipped_at": datetime.now(CST).isoformat(timespec="seconds"),
        "signals": [f"已跳过 · {reason}"],
    }
    if old_meta.get("followup_fixes"):
        meta["followup_fixes"] = old_meta["followup_fixes"]
    task.raw_score = None
    task.score = None
    task.rating = None
    task.score_source = "skipped"
    task.score_confidence = None
    task.needs_review = False
    task.score_meta_json = dump_score_meta(meta)
    task.updated_at = utcnow()
    return meta


def ai_score_enabled() -> bool:
    return bool(config.GEMINI_API_BASE_URL and config.GEMINI_API_KEY)


def score_to_rating(score: Optional[float]) -> Optional[str]:
    """1–10 分映射至兼容三档：>=7.5 好，4.5–7.4 中，<4.5 差"""
    if score is None:
        return None
    if score >= 7.5:
        return "好"
    if score >= 4.5:
        return "中"
    return "差"


def is_light_single_round(rounds: Optional[int], output_tokens: Optional[int], cost: Optional[float]) -> bool:
    """是否为极轻小任务（权重 0.25×）：1 轮低消耗，或极低产出且低费用的多轮探针/短问"""
    r = int(rounds or 0)
    outp = int(output_tokens or 0)
    c = float(cost or 0.0)
    return (r <= 1 and outp < 4000 and c < 0.5) or (outp < 2000 and c < 0.3)


def calc_score_weight(rounds: Optional[int], output_tokens: Optional[int], cost: Optional[float]) -> float:
    """
    按任务综合规模（产出 Token、费用与交互轮次）分 6 档加权（需与 crud.WEIGHT_EXPR 严格一致）：
    - 极轻小任务（1 轮且 output<4K & cost<$0.5，或任意轮次 output<2K & cost<$0.3）：0.25×
    - 轻量任务（output<15K & cost<$1 & rounds<=4）：0.5×
    - 常规中等任务：1.0×
    - 中大型任务（output>=50K 或 cost>=$4 或 8+ 轮且 output>=20K/cost>=$1.5）：2.0×
    - 重型大任务（output>=150K 或 cost>=$10 或 16+ 轮且 output>=50K/cost>=$4）：3.0×
    - 超大型复杂工程（output>=350K 或 cost>=$20）：4.0×
    """
    r = int(rounds or 0)
    outp = int(output_tokens or 0)
    c = float(cost or 0.0)
    if is_light_single_round(r, outp, c):
        return 0.25
    if outp >= 350000 or c >= 20.0:
        return 4.0
    if outp >= 150000 or c >= 10.0 or (r >= 16 and (outp >= 50000 or c >= 4.0)):
        return 3.0
    if outp >= 50000 or c >= 4.0 or (r >= 8 and (outp >= 20000 or c >= 1.5)):
        return 2.0
    if outp < 15000 and c < 1.0 and r <= 4:
        return 0.5
    return 1.0


def parse_score_meta(raw: Optional[str]) -> Dict[str, Any]:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}


def dump_score_meta(meta: Dict[str, Any]) -> Optional[str]:
    if not meta:
        return None
    return json.dumps(meta, ensure_ascii=False)


def sanitize_text(text: str) -> str:
    if not text:
        return ""
    res = text
    # 精确替换当前部署配置的敏感密钥、隐藏路径与 Bark URL
    secret_path = (config.SECRET_PATH or "").strip("/")
    if len(secret_path) >= 6 and secret_path in res:
        res = res.replace(secret_path, "[REDACTED_SECRET_PATH]")
    for gemini_key in (
        (config.GEMINI_API_KEY or "").strip(),
        (config.GEMINI_FALLBACK_API_KEY or "").strip(),
    ):
        if len(gemini_key) >= 6 and gemini_key in res:
            res = res.replace(gemini_key, "[REDACTED_KEY]")
    if config.BARK_URL:
        for part in config.BARK_URL.split(","):
            u = part.strip().rstrip("/")
            if u and u in res:
                masked = re.sub(r"(https?://[^/]+/).*", r"\1[REDACTED_KEY]", u)
                res = res.replace(u, masked)
    for pat, repl in _SANITIZE_PATTERNS:
        res = pat.sub(repl, res)
    res = _BANK_CARD_RE.sub(_redact_bank_card, res)
    res = _IPV4_RE.sub(_redact_public_ipv4, res)
    return res


def _clip_head_tail(text: str, limit: int) -> str:
    text = text.strip()
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit <= 36:
        return text[:limit]
    # 按最大省略提示串长度动态计算头尾，严格保证 len(out) <= limit 且绝不触发 text[-0:]
    probe_note = f"\n...[中间省略 {len(text)} 字]...\n"
    avail = limit - len(probe_note)
    if avail <= 2:
        return text[:limit]
    head = int(avail * 0.62)
    tail = avail - head
    if tail <= 0:
        return text[:limit]
    omitted = max(1, len(text) - head - tail)
    note = f"\n...[中间省略 {omitted} 字]...\n"
    out = f"{text[:head]}{note}{text[-tail:]}"
    return out[:limit] if len(out) > limit else out


def _extract_tool_names(content: str) -> List[str]:
    names: List[str] = []
    for line in content.splitlines():
        s = line.strip()
        if s.startswith("执行工具调用:"):
            rest = s.split(":", 1)[1]
            names.extend([x.strip() for x in rest.split(",") if x.strip()])
        elif s.startswith("[工具调用:") and s.endswith("]"):
            inner = s[len("[工具调用:"):-1].strip()
            if inner:
                names.append(inner)
    return names


def _is_tool_only_content(content: str) -> bool:
    s = (content or "").strip()
    if not s:
        return True
    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    return all(_TOOL_ONLY_RE.match(ln) for ln in lines)


def _has_substantive_assistant_reply(messages: List[Dict[str, Any]]) -> bool:
    for m in messages:
        if str(m.get("role") or "").lower() == "assistant":
            content = str(m.get("content") or "").strip()
            if content and not _is_tool_only_content(content):
                return True
    return False


def _detect_mid_execution_tail(messages: List[Dict[str, Any]], end_time: str = "") -> bool:
    """
    判断对话记录是否在未收到最终文字答复时截断：
    - 仅当已有前置实质 AI 回复或接近跨午夜（end_time >= '23:50'）时，才认定末尾用户指令/纯工具调用为采集截断；
      避免 1 轮开局 AI 0 回复或工具报错卡死被误当健康截断而免罚；
    - 末尾为短致谢/确认语或控制命令时不算截断。
    """
    has_prior_reply = _has_substantive_assistant_reply(messages)
    near_midnight = (end_time or "") >= "23:50"
    for m in reversed(messages):
        role = str(m.get("role") or "assistant").lower()
        content = str(m.get("content") or "").strip()
        if not content:
            continue
        if role == "user":
            if _CONTROL_CMD_RE.match(content):
                continue
            cleaned = re.sub(r"[\s！!。,.，？?~]+$", "", content)
            if len(cleaned) <= 12 and _ACK_ONLY_RE.match(cleaned):
                return False
            return has_prior_reply or near_midnight
        if role == "assistant":
            if _is_tool_only_content(content):
                return has_prior_reply or near_midnight
            return False
        continue
    return False


def _compress_long_blocks(
    header: str,
    structured: List[Tuple[str, str]],
    max_chars: int = MAX_SERIALIZED_CHARS,
) -> str:
    """
    超长会话压缩策略：优先全量保留全部 [User] 发言（保留完整纠错与情绪轨迹），
    同时保留尾部 4 轮较完整 [Assistant] 交付，中间 [Assistant] 压缩为精简头尾摘要。
    """
    user_indices = [i for i, (role, _) in enumerate(structured) if role == "user"]
    asst_indices = [i for i, (role, _) in enumerate(structured) if role == "assistant"]
    recent_asst_set = set(asst_indices[-4:])
    n_users = len(user_indices)

    user_limit = 600 if n_users <= 15 else (360 if n_users <= 40 else 220)
    mid_asst_limit = 260 if n_users <= 25 else 150
    tail_asst_limit = 1600

    def render(u_lim: int, mid_a_lim: int, tail_a_lim: int, other_lim: int) -> str:
        parts: List[str] = []
        for idx, (role, content) in enumerate(structured):
            if role == _TOOL_SUMMARY_ROLE:
                if mid_a_lim > 0:
                    parts.append(content)
            elif role == "user":
                parts.append(f"[User]\n{_clip_head_tail(content, u_lim)}")
            elif role == "assistant":
                if idx in recent_asst_set:
                    parts.append(f"[Assistant]\n{_clip_head_tail(content, tail_a_lim)}")
                elif mid_a_lim > 0:
                    parts.append(f"[Assistant]\n{_clip_head_tail(content, mid_a_lim)}")
            else:
                if other_lim > 0:
                    parts.append(f"[{role}]\n{_clip_head_tail(content, other_lim)}")
        return header + "\n\n".join(parts)

    levels = (
        (user_limit, mid_asst_limit, tail_asst_limit, 240),
        (280, 110, 1100, 160),
        (180, 70, 700, 100),
        (130, 0, 500, 60),
    )
    res = ""
    for u_lim, mid_a_lim, tail_a_lim, other_lim in levels:
        res = render(u_lim, mid_a_lim, tail_a_lim, other_lim)
        if len(res) <= max_chars:
            return res

    return _clip_head_tail(res, max_chars)


def serialize_task_for_decision(
    task: AITask,
    messages: List[Dict[str, Any]],
    ended_mid_execution: bool = False,
) -> str:
    """将对话流整理为干净、脱敏、去噪的文本，供 Decisions API 一次 prefill 评估（隐藏模型、工具与费用，保证盲评中立）"""
    header_lines = [
        f"Title: {sanitize_text(task.task_name or '')}",
        f"Date: {task.task_date} {task.start_time}-{task.end_time} | Rounds: {task.rounds or 0}",
    ]
    structured: List[Tuple[str, str]] = []
    tool_run_names: List[str] = []

    def flush_tools():
        if not tool_run_names:
            return
        # 同一条消息可记录多次调用。短序列保留顺序，长序列按工具统计，避免重复调用被折叠成一次。
        count = len(tool_run_names)
        if count <= 8:
            sample = ", ".join(tool_run_names)
        else:
            counts = Counter(tool_run_names)
            sample = ", ".join(f"{name} ×{n}" for name, n in list(counts.items())[:8])
            if len(counts) > 8:
                sample += f" (+{len(counts) - 8} other tools)"
        structured.append((_TOOL_SUMMARY_ROLE, f"[Recorded tool calls ({count}): {sample}]"))
        tool_run_names.clear()

    for m in messages:
        role = str(m.get("role") or "assistant").lower()
        content = sanitize_text(str(m.get("content") or "")).strip()
        if not content:
            continue
        if role == "user" and _CONTROL_CMD_RE.match(content):
            continue
        if role == "assistant" and _is_tool_only_content(content):
            tool_run_names.extend(_extract_tool_names(content))
            if content.startswith("[子代理]"):
                # 只保留发生过子代理活动的证据，不透露模型、用量，也不推断任务已完成。
                flush_tools()
                structured.append((_TOOL_SUMMARY_ROLE, "[Subagent activity recorded]"))
            continue
        flush_tools()
        structured.append((role, content))
    flush_tools()

    if not structured and task.questions:
        structured.append(("User Summary", sanitize_text(task.questions)))

    blocks: List[str] = []
    for role, content in structured:
        if role == _TOOL_SUMMARY_ROLE:
            blocks.append(content)
        elif role == "user":
            blocks.append(f"[User]\n{_clip_head_tail(content, MAX_USER_MSG_CHARS)}")
        elif role == "assistant":
            blocks.append(f"[Assistant]\n{_clip_head_tail(content, MAX_ASSISTANT_MSG_CHARS)}")
        else:
            blocks.append(f"[{role}]\n{_clip_head_tail(content, 800)}")

    tail_note = ""
    if ended_mid_execution:
        tail_note = (
            "\n\n[System Note: Log capture stopped mid-turn right after the last user prompt or tool execution "
            "(e.g., cross-day split or in-flight capture); do NOT treat the missing final reply alone as a failed delivery "
            "if prior progress in the conversation was healthy, and classify completion_status as 'paused_or_partial' "
            "rather than 'completed' or 'failed_or_incomplete'.]"
        )

    header = "\n".join(header_lines) + "\n\n"
    body = "\n\n".join(blocks)
    if len(header) + len(body) + len(tail_note) <= MAX_SERIALIZED_CHARS:
        return header + body + tail_note

    body_budget = max(1000, MAX_SERIALIZED_CHARS - len(tail_note))
    compressed = _compress_long_blocks(header, structured, max_chars=body_budget)
    return compressed + tail_note


_SINGLE_SESSION_QUESTION_TOKENS = 1500
_SINGLE_SESSION_NO_FB_QUESTION_TOKENS = 1350
_FOLLOWUP_QUESTION_TOKENS = 650
_MAX_QUESTIONS_PER_REQUEST = 900
_SOFT_429_BACKOFF_SECONDS = (2.0, 5.0, 10.0)
_SOFT_429_BATCH_TRIP_THRESHOLD = 2
_HARD_429_PROBE_DELAYS = (1.0, 1.5)
_FALLBACK_SOFT_429_WAIT_CAP = 5.0


def estimate_tokens_from_lengths(
    messages_len: Optional[int],
    questions_len: Optional[int],
    title_len: Optional[int],
) -> int:
    """仅基于 SQL LENGTH() 估算单条会话参与 Decision 2 评分的输入 Token 数，避免预览时将大段对话加载进内存"""
    if messages_len and messages_len > 0:
        chars = min(int(messages_len), MAX_SERIALIZED_CHARS)
    else:
        chars = int(questions_len or 0) + int(title_len or 0)
    # 中英混合保守按 1.6 字符 ≈ 1 token，外加单条 6 题题干约 1500 tokens
    return int(chars / 1.6) + _SINGLE_SESSION_QUESTION_TOKENS


def estimate_packed_request_count(
    item_tokens: List[int],
    max_tasks: Optional[int] = None,
    max_tokens: Optional[int] = None,
) -> int:
    """按与批量打包器一致的贪心分包规则，估算阶段 1 所需的 API 请求总次数"""
    if not item_tokens:
        return 0
    limit_tasks = max(1, int(max_tasks if max_tasks is not None else config.GEMINI_DECISION_PACK_MAX_TASKS))
    limit_tokens = max(4000, int(max_tokens if max_tokens is not None else config.GEMINI_DECISION_PACK_MAX_TOKENS))
    if limit_tasks <= 1:
        return len(item_tokens)
    solo_threshold = max(16000, limit_tokens // 2)
    packs = 0
    cur_count = 0
    cur_tokens = 0
    for raw_tok in item_tokens:
        tok = max(1, int(raw_tok or 0))
        if tok >= solo_threshold:
            if cur_count > 0:
                packs += 1
                cur_count = 0
                cur_tokens = 0
            packs += 1
            continue
        if cur_count > 0 and (cur_count >= limit_tasks or cur_tokens + tok > limit_tokens):
            packs += 1
            cur_count = 0
            cur_tokens = 0
        cur_count += 1
        cur_tokens += tok
    if cur_count > 0:
        packs += 1
    return packs


_RETRYABLE_HTTP_CODES = {500, 502, 503, 504}
logger = logging.getLogger("ai_task_dashboard.scorer")

# 只在执行当前包的线程内绑定，单条调用和不同账号的批次互不影响。
_batch_retry_wait: ContextVar[Optional[Callable[[float], None]]] = ContextVar("batch_retry_wait", default=None)
_batch_channel_hook: ContextVar[Optional[Callable[[str], None]]] = ContextVar("batch_channel_hook", default=None)


def call_decisions_api(input_text: str, questions: Dict[str, Any], max_retries: int = 2) -> Dict[str, Any]:
    """
    通过纯标准库调用 Gemini Decisions API (v1beta/decisions)：
    - 未配置官方降级时：
      - 429 硬限流（日配额耗尽/账号池冷却）：0 重试立即抛 DecisionRateLimitError(is_quota_exhausted=True)
      - 429 软限流（瞬时 RPM/并发）：按 Retry-After 或 2s/5s/10s 退避重试，避免偶发抖动直接掐死
    - 配置了官方 AI Studio 降级（GEMINI_FALLBACK_API_KEY）时：
      - 主网关连续命中 >= GEMINI_FALLBACK_TRIGGER_429_COUNT（默认 3）次 HTTP 429 后，自动切换至官方接口重试
      - 400/403/451 风控或鉴权错误与 5xx/网络错误绝不切官方；官方通道若同样 429 则按自身退避/熔断结束，不回切
    - 5xx 与临时网络超时：在当前通道指数退避重试
    """
    if not ai_score_enabled():
        raise DecisionApiError("未配置 GEMINI_API_BASE_URL 或 GEMINI_API_KEY，无法调用 AI 打分")

    model = config.GEMINI_DECISION_MODEL
    primary_url = gemini_fallback.decisions_url(config.GEMINI_API_BASE_URL)
    primary_key = config.GEMINI_API_KEY
    use_fallback_feature = gemini_fallback.fallback_configured()
    fallback_url = gemini_fallback.decisions_url(config.GEMINI_FALLBACK_API_BASE_URL) if use_fallback_feature else ""
    fallback_key = config.GEMINI_FALLBACK_API_KEY if use_fallback_feature else ""

    payload = json.dumps(
        {
            "model": model,
            "input": input_text,
            "questions": questions,
        },
        ensure_ascii=False,
    ).encode("utf-8")

    last_err: Optional[Exception] = None
    retries = max(0, int(max_retries))
    soft_429_retries = max(retries, len(_SOFT_429_BACKOFF_SECONDS)) if retries > 0 else 0
    retryable_hits = 0
    soft_429_hits = 0
    primary_429_attempts = 0
    wait_retry = _batch_retry_wait.get() or time.sleep
    on_channel = _batch_channel_hook.get()
    using_fallback = False
    if use_fallback_feature and gemini_fallback.is_primary_in_cooldown(model):
        using_fallback = True
        logger.info(
            "Decisions API 主网关处于 429 冷却期，本次直接使用官方备用接口: fallback=official model=%s proxy=%s",
            model,
            bool(config.GEMINI_FALLBACK_PROXY),
        )

    while True:
        # 并发场景下若其他请求在等待期间已触发主网关冷却，唤醒后直接切官方不再白撞中转
        if use_fallback_feature and not using_fallback and gemini_fallback.is_primary_in_cooldown(model):
            using_fallback = True
            retryable_hits = 0
            soft_429_hits = 0
            logger.info(
                "Decisions API 等待期间主网关已进入冷却，改走官方备用接口: fallback=official model=%s proxy=%s",
                model,
                bool(config.GEMINI_FALLBACK_PROXY),
            )

        target_url = fallback_url if using_fallback else primary_url
        target_key = fallback_key if using_fallback else primary_key
        channel_tag = "fallback=official" if using_fallback else "channel=primary"
        proxy_used = bool(using_fallback and config.GEMINI_FALLBACK_PROXY)
        if on_channel is not None:
            on_channel("official" if using_fallback else "primary")
        attempt_started = time.monotonic()
        raw = ""
        req = urllib.request.Request(
            target_url,
            data=payload,
            headers={
                "x-goog-api-key": target_key,
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with gemini_fallback.open_url(
                req,
                timeout=config.GEMINI_DECISION_TIMEOUT,
                use_fallback_proxy=using_fallback,
                urlopen_fn=urllib.request.urlopen,
            ) as resp:
                raw = resp.read().decode("utf-8", "ignore")
                data = json.loads(raw)
            attempt_ms = round((time.monotonic() - attempt_started) * 1000)
            if use_fallback_feature and not using_fallback:
                gemini_fallback.record_primary_success(model)
            if isinstance(data, dict):
                err_obj = data.get("error") if isinstance(data.get("error"), dict) else {}
                block_reason = (
                    data.get("blockReason")
                    or (data.get("promptFeedback") or {}).get("blockReason")
                    or err_obj.get("status")
                )
                err_msg = str(err_obj.get("message") or "")
                if block_reason and _is_safety_block_text(f"{block_reason} {err_msg}"):
                    raise DecisionSafetyBlockedError(f"云端风控拦截 ({block_reason})")
                if err_msg and _is_safety_block_text(err_msg):
                    raise DecisionSafetyBlockedError("云端风控拦截")
            if not isinstance(data, dict) or "answers" not in data:
                if _is_safety_block_text(raw[:500]):
                    raise DecisionSafetyBlockedError("云端风控拦截")
                logger.warning(
                    "Decisions API 响应缺少 answers 字段(%s proxy=%s elapsed_ms=%s): raw=%s",
                    channel_tag,
                    proxy_used,
                    attempt_ms,
                    logging_setup.redact_log_text(raw[:200]),
                )
                raise _IncompleteAnswers("Decisions API 响应缺少 answers 字段")
            if using_fallback:
                logger.info(
                    "Decisions API 官方备用接口调用成功: fallback=official model=%s proxy=%s elapsed_ms=%s",
                    model,
                    proxy_used,
                    attempt_ms,
                )
            return data
        except DecisionSafetyBlockedError as e:
            logger.warning("Decisions API 触发云端风控拦截(%s proxy=%s): %s", channel_tag, proxy_used, e)
            raise
        except urllib.error.HTTPError as e:
            attempt_ms = round((time.monotonic() - attempt_started) * 1000)
            err_body = ""
            try:
                err_body = logging_setup.redact_log_text(e.read().decode("utf-8", "ignore")[:4096])
            except Exception:
                pass
            finally:
                e.close()
            if e.code in (400, 403, 451) and _is_safety_block_text(err_body[:1000]):
                logger.warning("Decisions API 触发云端风控拦截(%s proxy=%s): HTTP %s", channel_tag, proxy_used, e.code)
                raise DecisionSafetyBlockedError(f"云端风控拦截 (HTTP {e.code})") from e
            if e.code == 429:
                is_quota, retry_after, resume_at, friendly_msg = _classify_rate_limit_error(
                    err_body, getattr(e, "headers", None)
                )
                if using_fallback:
                    friendly_msg = f"官方备用接口同样受限：{friendly_msg}"
                rl_err = DecisionRateLimitError(
                    friendly_msg,
                    is_quota_exhausted=is_quota,
                    retry_after=retry_after,
                    resume_at=resume_at,
                    raw_detail=err_body[:400],
                )
                last_err = rl_err

                if use_fallback_feature and not using_fallback:
                    primary_429_attempts += 1
                    consec, threshold, should_fallback, cooldown_sec = gemini_fallback.record_primary_429(
                        model,
                        is_quota_exhausted=is_quota,
                        retry_after=retry_after,
                        resume_delta=_seconds_until_iso(resume_at),
                    )
                    if should_fallback:
                        logger.warning(
                            "Decisions API 主网关连续 429 达到 %s/%s 次（%s），自动降级至官方备用接口重试（冷却 %.0fs）: "
                            "fallback=official proxy=%s elapsed_ms=%s (%s)",
                            consec,
                            threshold,
                            "硬限流" if is_quota else "软限流",
                            cooldown_sec,
                            bool(config.GEMINI_FALLBACK_PROXY),
                            attempt_ms,
                            err_body[:400],
                        )
                        using_fallback = True
                        retryable_hits = 0
                        soft_429_hits = 0
                        wait_retry(0)
                        continue
                    if retries > 0 and primary_429_attempts < threshold:
                        if is_quota:
                            delay = _HARD_429_PROBE_DELAYS[
                                min(primary_429_attempts - 1, len(_HARD_429_PROBE_DELAYS) - 1)
                            ]
                        else:
                            raw_delay = (
                                retry_after
                                if retry_after is not None
                                else _SOFT_429_BACKOFF_SECONDS[
                                    min(soft_429_hits, len(_SOFT_429_BACKOFF_SECONDS) - 1)
                                ]
                            )
                            delay = min(raw_delay, _FALLBACK_SOFT_429_WAIT_CAP)
                            soft_429_hits += 1
                        logger.warning(
                            "Decisions API 主网关触发 429（连续 %s/%s 次，%s，elapsed_ms=%s），%.1fs 后继续试探主网关 (%s)",
                            consec,
                            threshold,
                            "硬限流" if is_quota else "软限流",
                            attempt_ms,
                            delay,
                            err_body[:400],
                        )
                        wait_retry(delay)
                        continue
                    logger.warning(
                        "Decisions API 主网关触发 429（连续 %s/%s 次，未允许继续重试，elapsed_ms=%s）: %s (%s)",
                        consec,
                        threshold,
                        attempt_ms,
                        friendly_msg,
                        err_body[:400],
                    )
                    raise rl_err from e

                if is_quota:
                    logger.warning(
                        "Decisions API 触发硬限流(%s proxy=%s elapsed_ms=%s): %s (%s)",
                        channel_tag, proxy_used, attempt_ms, friendly_msg, err_body[:400],
                    )
                    raise rl_err from e
                if soft_429_hits < soft_429_retries:
                    delay = (
                        retry_after
                        if retry_after is not None
                        else _SOFT_429_BACKOFF_SECONDS[min(soft_429_hits, len(_SOFT_429_BACKOFF_SECONDS) - 1)]
                    )
                    soft_429_hits += 1
                    logger.info(
                        "Decisions API 触发瞬时 429 限流(%s proxy=%s elapsed_ms=%s)，%.1fs 后进行第 %s/%s 次重试",
                        channel_tag,
                        proxy_used,
                        attempt_ms,
                        delay,
                        soft_429_hits,
                        soft_429_retries,
                    )
                    wait_retry(delay)
                    continue
                logger.warning(
                    "Decisions API 瞬时 429 重试耗尽(%s proxy=%s elapsed_ms=%s): %s (%s)",
                    channel_tag, proxy_used, attempt_ms, friendly_msg, err_body[:400],
                )
                raise rl_err from e
            prefix = "Decisions API 官方备用接口返回" if using_fallback else "Decisions API 返回"
            last_err = DecisionApiError(f"{prefix} HTTP {e.code}: {err_body[:500]}")
            if e.code in _RETRYABLE_HTTP_CODES and retryable_hits < retries:
                delay = 0.6 * (2 ** retryable_hits)
                retryable_hits += 1
                logger.warning(
                    "Decisions API 触发 HTTP %s(%s proxy=%s elapsed_ms=%s)，%.1fs 后进行第 %s/%s 次重试 (%s)",
                    e.code, channel_tag, proxy_used, attempt_ms, delay, retryable_hits, retries, err_body[:240],
                )
                wait_retry(delay)
                continue
            logger.warning(
                "Decisions API 调用失败(%s proxy=%s elapsed_ms=%s): HTTP %s (%s)",
                channel_tag, proxy_used, attempt_ms, e.code, err_body[:400],
            )
            raise last_err from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            attempt_ms = round((time.monotonic() - attempt_started) * 1000)
            reason = getattr(e, "reason", e)
            prefix = "无法连接 Decisions API 官方备用接口" if using_fallback else "无法连接 Decisions API"
            last_err = DecisionApiError(f"{prefix}: {reason}")
            if retryable_hits < retries:
                delay = 0.6 * (2 ** retryable_hits)
                retryable_hits += 1
                logger.warning(
                    "Decisions API 网络/超时异常(%s proxy=%s elapsed_ms=%s)，%.1fs 后进行第 %s/%s 次重试: %s",
                    channel_tag, proxy_used, attempt_ms, delay, retryable_hits, retries, reason,
                )
                wait_retry(delay)
                continue
            logger.warning(
                "Decisions API 网络异常(%s proxy=%s elapsed_ms=%s): %s",
                channel_tag, proxy_used, attempt_ms, reason,
            )
            raise last_err from e
        except ValueError as e:
            attempt_ms = round((time.monotonic() - attempt_started) * 1000)
            logger.warning(
                "Decisions API 响应 JSON 解析失败(%s proxy=%s elapsed_ms=%s): err=%s raw=%s",
                channel_tag, proxy_used, attempt_ms, e, logging_setup.redact_log_text(raw[:200]),
            )
            raise DecisionApiError(f"Decisions API 响应 JSON 解析失败: {e}") from e


def _root_session_id(session_id: str) -> str:
    m = _SPLIT_DAY_SUFFIX_RE.match(session_id or "")
    return m.group(1) if m else (session_id or "")


def is_control_only_questions(questions: Optional[str]) -> bool:
    """判断提问摘要是否仅包含 /compact 等纯控制斜杠命令（无实质对话内容）"""
    if not questions or not questions.strip():
        return False
    lines = [_QUESTION_PREFIX_RE.sub("", ln.strip()).strip() for ln in questions.splitlines() if ln.strip()]
    return bool(lines) and all(_CONTROL_CMD_RE.match(ln) for ln in lines)


def count_unique_user_turns(messages: List[Dict[str, Any]], fallback_rounds: Optional[int] = 0) -> int:
    """统计去重后的独立实质用户提问数（排除 /compact 等控制命令），避免重复短指令（如多次“同步”）误判为多轮反馈"""
    norm = set()
    for m in messages:
        if str(m.get("role") or "").lower() != "user":
            continue
        raw = str(m.get("content") or "").strip()
        if not raw or _CONTROL_CMD_RE.match(raw):
            continue
        norm.add(re.sub(r"\s+", " ", raw).lower())
    if norm:
        return len(norm)
    return int(fallback_rounds or 0)


def is_empty_messages_fragment(
    questions: Optional[str],
    messages: Optional[List[Dict[str, Any]]] = None,
) -> bool:
    """
    判断是否为无需单独打分的非实质会话：
    1. 跨天拆分后无任何用户提问的系统收尾残片（questions 以 `1、[续] ` 开头或无非空 user 消息）；
    2. 仅包含 `/compact`、`/clear` 等纯控制命令、无实质任务的会话。
    """
    q = (questions or "").strip()
    if messages is not None and messages:
        user_texts = [
            str(m.get("content") or "").strip()
            for m in messages
            if str(m.get("role") or "").lower() == "user" and str(m.get("content") or "").strip()
        ]
        if not user_texts:
            return True
        if all(_CONTROL_CMD_RE.match(t) for t in user_texts):
            return True
        return False
    if q.startswith("1、[续] "):
        return True
    if is_control_only_questions(q):
        return True
    return False


def is_empty_continuation_fragment(task: AITask, messages: Optional[List[Dict[str, Any]]] = None) -> bool:
    return is_empty_messages_fragment(task.questions, messages)


def _enrich_messages_with_continuation(
    db: Session,
    user_id: int,
    task: AITask,
    messages: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    若当前会话结尾停在工具调用/未回完（典型为跨午夜拆分），按自然日连续性向后拼接同根会话次日无实质用户新提问的 `(续)` 收尾回复，
    避免前一天因为回复落在 00:00 之后而被误判为“未完成差评”。
    """
    if not task.session_id or not task.task_date:
        return messages
    if not _detect_mid_execution_tail(messages, end_time=task.end_time or "") and (task.end_time or "") < "23:50":
        return messages
    root_id = (task.raw_session_id or "").strip() or _root_session_id(task.session_id)
    if not root_id:
        return messages

    escaped_root = root_id.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    max_date = task.task_date + timedelta(days=3)
    # 优先走带索引的 raw_session_id，并用转义 LIKE 兼容历史空 raw_session_id 数据；先只查轻量列
    sib_candidates = (
        db.query(AITask)
        .filter(
            AITask.user_id == user_id,
            AITask.id != task.id,
            AITask.source == task.source,
            or_(
                AITask.raw_session_id == root_id,
                AITask.session_id.like(f"{escaped_root}\\_%", escape="\\"),
            ),
            AITask.task_date > task.task_date,
            AITask.task_date <= max_date,
        )
        .order_by(AITask.task_date.asc(), AITask.sort_time.asc(), AITask.id.asc())
        .limit(10)
        .all()
    )
    # 按自然日连续性（Day+1、Day+2）精确筛选同根续接子行，最多加载 2 条 messages_json
    next_ids: List[int] = []
    expected_date = task.task_date + timedelta(days=1)
    for cand in sib_candidates:
        cand_root = (cand.raw_session_id or "").strip() or _root_session_id(cand.session_id)
        if cand_root != root_id:
            continue
        if cand.task_date != expected_date:
            continue
        next_ids.append(cand.id)
        expected_date = expected_date + timedelta(days=1)
        if len(next_ids) >= 2:
            break

    if not next_ids:
        return messages

    loaded = (
        db.query(AITask)
        .options(undefer(AITask.messages_json))
        .filter(AITask.user_id == user_id, AITask.id.in_(next_ids))
        .all()
    )
    by_id = {r.id: r for r in loaded}

    merged = list(messages)
    for sid in next_ids:
        sib = by_id.get(sid)
        if not sib:
            continue
        sib_msgs = _parse_task_messages(sib)
        if not sib_msgs:
            continue
        # 仅拼接无实质用户新提问的纯收尾残片（过滤 /compact 等纯控制命令，不吞并次日新发起的多轮续聊）
        sib_users = [
            str(m.get("content") or "").strip()
            for m in sib_msgs
            if str(m.get("role") or "").lower() == "user"
            and str(m.get("content") or "").strip()
            and not _CONTROL_CMD_RE.match(str(m.get("content") or "").strip())
        ]
        if sib_users:
            break
        merged.extend(sib_msgs)
        if not _detect_mid_execution_tail(merged, end_time=sib.end_time or ""):
            break
    return merged


def _single_session_questions() -> Dict[str, Any]:
    return {
        "user_satisfaction": {
            "type": "score",
            "instructions": (
                "Based on the entire conversation between the user and the AI assistant "
                "(especially the user's follow-up reactions, tone, acceptance, or dissatisfaction with the AI's work), "
                "how satisfied does the user appear with the AI's performance? "
                "Do NOT penalize the AI if the user corrected the user's own mistaken input (e.g., pasted the wrong ticket ID), "
                "paused mid-task due to external reasons like quota/time while the AI cleanly saved progress, "
                "or simply accepted the AI's recommendation by issuing the next execution command and ending cleanly without saying 'thanks'. "
                "If the user adopted the AI's advice/plan and the AI cleanly delivered the final output with zero complaints, rate it Satisfied (level 3). "
                "Reserve Very satisfied (level 4) ONLY for substantive, smooth, low-friction deliveries with clear approval, deployment, or multi-step completion."
            ),
            "criteria": [
                "Very dissatisfied: user explicitly rejected the AI's result, reported severe AI-caused errors/breakage, expressed frustration with the AI, or abandoned/reverted the AI's work as unusable.",
                "Dissatisfied: user repeatedly corrected major AI mistakes, reported the AI's fix failed to work, or ended with significant unresolved AI-caused issues.",
                "Neutral or mixed: noticeable AI-caused rework/friction even if eventually resolved, OR single-turn outcome with no user reaction.",
                "Satisfied: AI solved the request effectively (including when the user adopted the AI's suggestion into an execution turn and ended cleanly without extra praise, or paused for external reasons) with minimal friction.",
                "Very satisfied: AI delivered an accurate, thorough, high-value result with virtually zero AI-caused rework, and user clearly approved, deployed, or captured it into docs/knowledge base.",
            ],
        },
        "output_quality": {
            "type": "score",
            "instructions": (
                "Evaluating the AI assistant's responses against the user's requests, "
                "how high is the quality, correctness, completeness, and actionability of the AI's delivery? "
                "Judge quality RELATIVE to the scope and constraints of the user's prompt: a concise, exact answer "
                "to a simple question or brevity-constrained prompt deserves Good (level 3), NOT Poor; "
                "however, reserve Excellent (level 4) for genuinely thorough, insightful, well-verified, or high-complexity deliveries "
                "rather than routine one-liners or mechanical sync commands."
            ),
            "criteria": [
                "Very poor: wrong, off-topic, hallucinated, or failed to address the user's goal.",
                "Poor: major gaps, flawed logic, or broken/unverified output.",
                "Acceptable: addresses the main ask but misses important details, lacks clarity, or needs notable follow-up.",
                "Good: accurate, clear, well-matched to the user's scope, and directly useful/actionable (standard bar for clean routine tasks).",
                "Excellent: thorough, razor-sharp, well-verified, anticipates edge cases, and immediately usable on a non-trivial or complex request.",
            ],
        },
        "has_user_feedback": {
            "type": "noul",
            "instructions": (
                "Does the conversation contain follow-up messages from the user reacting to the AI assistant's output "
                "(such as confirming results, adopting suggestions to execute, asking follow-up refinements, reporting bugs, or continuing to the next step)? "
                "Repeating the exact same trigger command (e.g., typing '同步' repeatedly on different times) is NOT feedback."
            ),
            "criteria": {
                "true_description": "There is at least one distinct follow-up user turn after an AI reply that reacts to, adopts, critiques, confirms, or builds on the AI output.",
                "false_description": "Only a single user prompt, or mechanical repetition of the same short trigger command with no substantive reaction.",
            },
        },
        "rework_or_correction": {
            "type": "noul",
            "instructions": (
                "Did the user report that the AI assistant's own output, code change, UI, or action was wrong, ineffective, "
                "broken, ugly/unusable, or introduced bugs/regressions so the AI had to redo or fix its own mistake? "
                "Do NOT mark true when the user is merely exploring business implications, asking critical domain questions, "
                "adding new requirements/features, or correcting the user's own mistaken input."
            ),
            "criteria": {
                "true_description": "User pointed out concrete mistakes, failures, 'still not working', bugs, broken UI/motion, or wrong behavior caused by the AI's own error/oversight and asked the AI to fix or redo its work.",
                "false_description": "User only asked progressive follow-ups, added new requirements, raised business/domain questions ('what if the channel also supports withdrawals?'), requested routine review, accepted the result, or corrected the user's own mistaken input.",
            },
        },
        "completion_status": {
            "type": "choice",
            "instructions": (
                "Classify completion against the user's final agreed scope. A plan, diagnosis or test report is a complete delivery if that is all the user requested. "
                "Consider the entire exchange, including results delivered before a brief closing message. "
                "Use the actual evidence: summarized tool logs can omit details, and a claim of success cannot override a clearly wrong result. "
                "Use paused_or_partial for external pauses and mid-turn log truncation. "
                "Use failed_or_incomplete when the core answer is demonstrably wrong or the task was left unresolved due to AI error."
            ),
            "criteria": {
                "completed": "The user's primary task/goal was substantively completed and delivered by the end of the session.",
                "paused_or_partial": "Only partially completed, paused due to external limits (quota/time/user pause) with progress saved, OR log capture truncated mid-turn before the final reply.",
                "failed_or_incomplete": "The task remained broken, abandoned/reverted due to poor AI quality, blocked by unresolved AI errors, or failed to deliver.",
            },
        },
        "is_followup_fix": {
            "type": "noul",
            "instructions": (
                "Look at the user's opening message(s) (first 1-2 user turns) and the AI's diagnosis/review findings in this session. "
                "Is this a NEW session that either: "
                "(a) investigates or fixes a concrete bug, broken display/layout, wrong calculation/sync, crash, or regression "
                "in an existing project that may have been caused by an earlier AI coding/config session, OR "
                "(b) performs a code/session review of an earlier AI session (e.g., '<session_id> review一遍', 'review一下改动') "
                "AND actually uncovers and fixes concrete functional bugs, security/privacy leaks, data-loss/concurrency risks, or regressions? "
                "Answer false for reviews that found no real defects or only cosmetic/docs tweaks, brand-new standalone features, "
                "routine Q&A/translations/docs, user self-correction ('I got it wrong myself'), or purely external third-party/upstream issues."
            ),
            "criteria": {
                "true_description": "This session reports/fixes a concrete defect, wrong data/calculation, broken UI/layout, crash/regression in the user's project, OR is a review session that uncovered and fixed concrete bugs, security/privacy leaks, or functional flaws from an earlier AI session.",
                "false_description": "A brand-new standalone feature/design, a clean review with no substantive defect found, routine Q&A/docs, user self-correction ('不是，我搞错了'), or purely external third-party/vendor issues.",
            },
        },
    }


def _extract_keywords(text: str) -> set:
    if not text:
        return set()
    tokens = set()
    for w in _WORD_RE.findall(text.lower()):
        if len(w) >= 4 and all("\u4e00" <= ch <= "\u9fff" for ch in w):
            # 中文长词切 2-gram 提升相似度召回
            for i in range(len(w) - 1):
                tokens.add(w[i : i + 2])
        else:
            tokens.add(w)
    return tokens


def _norm_ws_path(path: Optional[str]) -> str:
    raw = (path or "").strip()
    if not raw:
        return ""
    norm = raw.replace("\\", "/")
    if len(norm) > 1:
        norm = norm.rstrip("/")
    return norm.lower()


def _workspaces_conflict(ws_a: str, ws_b: str) -> bool:
    """判断两个规范化工作目录是否确定分属不同项目（兼容 Mac/Win 跨 OS 同一仓库名）"""
    if not ws_a or not ws_b or ws_a == ws_b:
        return False
    a_is_win = len(ws_a) >= 2 and ws_a[1] == ":"
    b_is_win = len(ws_b) >= 2 and ws_b[1] == ":"
    if a_is_win != b_is_win:
        base_a = ws_a.rsplit("/", 1)[-1]
        base_b = ws_b.rsplit("/", 1)[-1]
        if base_a and base_a == base_b:
            return False
    return True


def _workspaces_match(ws_a: str, ws_b: str) -> bool:
    return bool(ws_a and ws_b and not _workspaces_conflict(ws_a, ws_b))


def _extract_final_assistant_reply(messages: List[Dict[str, Any]], max_chars: int = 320) -> str:
    for m in reversed(messages):
        if str(m.get("role") or "").lower() == "assistant":
            c = sanitize_text(str(m.get("content") or "")).strip()
            if c and not _is_tool_only_content(c):
                return _clip_head_tail(c, max_chars)
    return ""


def _extract_initial_assistant_diagnosis(messages: List[Dict[str, Any]], max_chars: int = 900) -> str:
    """提取修复/Review 会话中最早的实质性诊断或审查结论（避开轮询状态行，且不与最终收尾回复重复）"""
    substantive: List[str] = []
    for m in messages:
        if str(m.get("role") or "").lower() != "assistant":
            continue
        c = sanitize_text(str(m.get("content") or "")).strip()
        if not c or _is_tool_only_content(c):
            continue
        substantive.append(c)
    if len(substantive) < 2:
        return ""
    earlier = substantive[:-1]
    candidates = [
        c for c in earlier
        if len(c) >= 80 and not (len(c) < 180 and _POLLING_STATUS_RE.search(c))
    ]
    if not candidates:
        return ""
    for c in candidates:
        if _DIAGNOSIS_HINT_RE.search(c):
            return _clip_head_tail(c, max_chars)
    for c in candidates:
        if len(c) >= 160:
            return _clip_head_tail(c, max_chars)
    return ""


def _extract_referenced_session_tokens(
    task: AITask,
    messages: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[List[str], List[str]]:
    """从当前会话标题、提问与前几轮对话中提取显式引用的前置会话 UUID / 8 位短 ID（排除自身）"""
    self_tokens = set()
    for raw in (task.session_id, task.raw_session_id, task.short_id, _root_session_id(task.session_id or "")):
        s = (raw or "").strip().lower()
        if s:
            self_tokens.add(s)
            if len(s) >= 8:
                self_tokens.add(s[:8])

    priority_chunks: List[str] = []
    if task.task_name:
        priority_chunks.append(task.task_name)
    if task.questions:
        priority_chunks.append(task.questions[:2000])
    secondary_chunks: List[str] = []
    u_seen = 0
    a_seen = 0
    for m in (messages or []):
        role = str(m.get("role") or "").lower()
        c = str(m.get("content") or "").strip()
        if not c:
            continue
        if role == "user" and u_seen < 3:
            priority_chunks.append(c[:4000])
            u_seen += 1
        elif role == "assistant" and a_seen < 2 and not _is_tool_only_content(c):
            secondary_chunks.append(c[:4000])
            a_seen += 1
        if u_seen >= 3 and a_seen >= 2:
            break

    full_uuids: List[str] = []
    short_ids: List[str] = []
    for blob in ("\n".join(priority_chunks), "\n".join(secondary_chunks)):
        if not blob:
            continue
        for u in _UUID_RE.findall(blob):
            ul = u.lower()
            if ul in self_tokens or ul[:8] in self_tokens:
                continue
            if ul not in full_uuids:
                full_uuids.append(ul)
            if ul[:8] not in short_ids:
                short_ids.append(ul[:8])
        for tok in _SHORT_HEX_ID_RE.findall(blob):
            tl = tok.lower()
            if tl in self_tokens:
                continue
            # 要求同时含数字与十六进制字母，避免误把日期数字（20261221）或英文词当会话短 ID
            if not (any("a" <= ch <= "f" for ch in tl) and any(ch.isdigit() for ch in tl)):
                continue
            if tl not in short_ids:
                short_ids.append(tl)
    return full_uuids[:8], short_ids[:12]


def _candidate_matches_refs(cand: AITask, full_refs: List[str], short_refs: List[str]) -> bool:
    if not full_refs and not short_refs:
        return False
    full_set = set(full_refs)
    short_set = set(short_refs)
    for raw in (cand.raw_session_id, cand.session_id, _root_session_id(cand.session_id or "")):
        s = (raw or "").strip().lower()
        if s and (s in full_set or s[:8] in short_set):
            return True
    sid = (cand.short_id or "").strip().lower()
    return bool(sid and sid in short_set)


def _extract_candidate_asks(task: AITask) -> Tuple[str, str]:
    """提取候选前置会话的首轮提问与末尾实质提问（覆盖多阶段会话后半段改动，如首轮改逻辑、末轮改手机端 UI）"""
    lines = [
        sanitize_text(ln).strip()
        for ln in (task.questions or "").splitlines()
        if ln.strip()
    ]
    if not lines:
        return "", ""
    first_q = lines[0]
    later_q = ""
    for ln in reversed(lines[1:]):
        cleaned = _QUESTION_PREFIX_RE.sub("", ln).strip()
        cleaned_core = re.sub(r"[\s！!。,.，？?~]+$", "", cleaned)
        if len(cleaned_core) >= 12 and not _ACK_ONLY_RE.match(cleaned_core) and not _CONTROL_CMD_RE.match(cleaned_core):
            later_q = ln
            break
    return first_q, later_q


def _candidate_snippet(task: AITask, messages: List[Dict[str, Any]], is_referenced: bool = False) -> str:
    first_q, later_q = _extract_candidate_asks(task)
    last_ans = _extract_final_assistant_reply(messages, max_chars=550)
    short_id = (task.short_id or (task.session_id or "")[:8]).strip()
    ref_tag = " [EXPLICITLY REFERENCED BY CURRENT SESSION]" if is_referenced else ""
    parts = [
        f"Title: {sanitize_text(task.task_name or '')}",
        f"SessionID: {short_id}{ref_tag}",
        f"Time: {task.task_date} {task.start_time}-{task.end_time}",
    ]
    if task.workspace_path:
        parts.append(f"Workspace: {sanitize_text(task.workspace_path)}")
    if first_q:
        parts.append(f"Ask: {_clip_head_tail(first_q, 260)}")
    if later_q:
        parts.append(f"Later Ask: {_clip_head_tail(later_q, 240)}")
    if last_ans:
        parts.append(f"Final AI Reply: {last_ans}")
    return "\n".join(parts)


def _find_followup_candidates(
    db: Session,
    user_id: int,
    task: AITask,
    messages: Optional[List[Dict[str, Any]]] = None,
) -> List[AITask]:
    if not task.sort_time:
        return []
    full_refs, short_refs = _extract_referenced_session_tokens(task, messages)
    cutoff = task.sort_time - timedelta(hours=FOLLOWUP_LOOKBACK_HOURS)
    # 先只查轻量列（不加载 messages_json），放宽扫描上限避免多项目并行时被其他项目占满前 24 条
    pool = (
        db.query(AITask)
        .filter(
            AITask.user_id == user_id,
            AITask.id != task.id,
            AITask.status == "completed",
            AITask.sort_time.isnot(None),
            AITask.sort_time < task.sort_time,
            AITask.sort_time >= cutoff,
        )
        .order_by(AITask.sort_time.desc(), AITask.id.desc())
        .limit(FOLLOWUP_CANDIDATE_SCAN_LIMIT)
        .all()
    )
    if full_refs or short_refs:
        ref_cutoff = task.sort_time - timedelta(hours=FOLLOWUP_REF_LOOKBACK_HOURS)
        conds = []
        if full_refs:
            conds.append(func.lower(AITask.raw_session_id).in_(full_refs))
            conds.append(func.lower(AITask.session_id).in_(full_refs))
        if short_refs:
            conds.append(func.lower(AITask.short_id).in_(short_refs))
            conds.append(func.substr(func.lower(AITask.raw_session_id), 1, 8).in_(short_refs))
            conds.append(func.substr(func.lower(AITask.session_id), 1, 8).in_(short_refs))
        ref_rows = (
            db.query(AITask)
            .filter(
                AITask.user_id == user_id,
                AITask.id != task.id,
                AITask.status == "completed",
                AITask.sort_time.isnot(None),
                AITask.sort_time < task.sort_time,
                AITask.sort_time >= ref_cutoff,
                or_(*conds),
            )
            .order_by(AITask.sort_time.desc(), AITask.id.desc())
            .limit(12)
            .all()
        )
        seen_ids = {c.id for c in pool}
        for rc in ref_rows:
            if rc.id not in seen_ids:
                pool.append(rc)
                seen_ids.add(rc.id)

    task_root = _root_session_id(task.session_id)
    task_ws = _norm_ws_path(task.workspace_path)
    filtered: List[AITask] = []
    for c in pool:
        if (c.questions or "").strip().startswith("1、[续] ") or is_control_only_questions(c.questions):
            continue
        # 已标注跳过或命中敏感规则的会话绝不拼入跨会话归因外发给 Decision 2
        if c.score_source == "skipped" or detect_sensitive_skip_reason(c.task_name, c.workspace_path, c.questions):
            continue
        # 同一原始会话跨天拆分的 (续) 子行属于正常跨日推进，不把次日排查反扣回首日
        if _root_session_id(c.session_id) == task_root:
            continue
        # 双方均有工作目录且属于不同项目时直接排除，防跨项目误挂
        cand_ws = _norm_ws_path(c.workspace_path)
        if _workspaces_conflict(task_ws, cand_ws):
            continue
        filtered.append(c)

    if len(filtered) > FOLLOWUP_MAX_CANDIDATES or full_refs or short_refs:
        target_kw = _extract_keywords(f"{task.task_name or ''} {task.questions or ''}")

        def rank_key(cand: AITask) -> Tuple[int, float]:
            ref_hit = 100 if _candidate_matches_refs(cand, full_refs, short_refs) else 0
            cand_kw = _extract_keywords(f"{cand.task_name or ''} {cand.questions or ''}")
            overlap = len(target_kw & cand_kw)
            same_ws = 4 if _workspaces_match(task_ws, _norm_ws_path(cand.workspace_path)) else 0
            same_dev = 1 if (task.device_name and cand.device_name == task.device_name) else 0
            recency = cand.sort_time.timestamp() if cand.sort_time else 0.0
            return (ref_hit + same_ws + overlap * 2 + same_dev, recency)

        filtered = sorted(filtered, key=rank_key, reverse=True)[:FOLLOWUP_MAX_CANDIDATES]

    if not filtered:
        return []
    # 仅对最终入围的 <=8 条候选按需加载 messages_json，保持原排序
    chosen_ids = [c.id for c in filtered]
    loaded = (
        db.query(AITask)
        .options(undefer(AITask.messages_json))
        .filter(AITask.user_id == user_id, AITask.id.in_(chosen_ids))
        .all()
    )
    by_id = {c.id: c for c in loaded}
    # 加载正文后再次校验敏感词，防止标题正常但正文含敏感/隐私内容的候选被拼入阶段 2 外发
    safe_candidates: List[AITask] = []
    for cid in chosen_ids:
        cand = by_id.get(cid)
        if not cand:
            continue
        if detect_sensitive_skip_reason(cand.task_name, cand.workspace_path, cand.questions, _parse_task_messages(cand)):
            continue
        safe_candidates.append(cand)
    return safe_candidates


def _parse_task_messages(task: AITask) -> List[Dict[str, Any]]:
    if not task.messages_json:
        return []
    try:
        arr = json.loads(task.messages_json)
        return arr if isinstance(arr, list) else []
    except (ValueError, TypeError):
        return []


def _recalc_origin_after_followup_change(
    origin: AITask,
    fixes: List[Dict[str, Any]],
    meta: Dict[str, Any],
    *,
    is_new_fix: bool = False,
) -> Tuple[bool, Optional[float]]:
    """根据最新的 followup_fixes 列表重算前置会话的扣分、生效分或待复核状态"""
    total_penalty = round(min(MAX_TOTAL_PENALTY, sum(float(x.get("penalty") or 0.0) for x in fixes)), 1)
    origin.penalty_score = total_penalty
    if fixes:
        meta["followup_fixes"] = fixes
    else:
        meta.pop("followup_fixes", None)

    applied = False
    if origin.score_source == "auto" and origin.raw_score is not None:
        new_score = round(max(1.0, float(origin.raw_score) - total_penalty), 1)
        origin.score = new_score
        origin.rating = score_to_rating(new_score)
        origin.needs_review = False
        applied = True
    elif origin.score_source == "manual":
        # 人工打分绝不覆盖：仅在新增返工关联时挂待复核提醒，解绑至空时清除，其余保持用户已忽略状态
        if not fixes:
            origin.needs_review = False
        elif is_new_fix:
            origin.needs_review = True
        applied = False
    else:
        origin.needs_review = False
        applied = False

    origin.score_meta_json = dump_score_meta(meta)
    origin.updated_at = utcnow()
    return applied, origin.score


def _detach_old_followup_link(db: Session, user_id: int, fixer_task_id: int, old_origin_id: Optional[int]) -> None:
    if not old_origin_id:
        return
    origin = db.query(AITask).filter(AITask.id == old_origin_id, AITask.user_id == user_id).first()
    if not origin:
        return
    meta = parse_score_meta(origin.score_meta_json)
    fixes = [x for x in (meta.get("followup_fixes") or []) if x.get("task_id") != fixer_task_id]
    _recalc_origin_after_followup_change(origin, fixes, meta, is_new_fix=False)


def _render_followup_candidates(
    summary: str, candidates: Dict[str, Tuple[str, str]], prefix: str = "",
) -> Tuple[str, Dict[str, str]]:
    """正文与选项共用候选编号。只给生成的编号加前缀，不替换用户原文里的同名片段。"""
    parts = [summary]
    criteria = {}
    for key, (snippet, label) in candidates.items():
        choice = prefix + key
        parts.append(f"[{choice}]\n{snippet}\n")
        criteria[choice] = f"Candidate {choice} {label}"
    criteria["none"] = (
        "None of the listed earlier sessions clearly introduced an AI-authored code/config bug or high-risk defect; "
        "pick 'none' for iterative refinement/new template/UI polish, new feature or edge-case additions, "
        "user self-correction, ops/restart/third-party issues, clean reviews with no substantive bug, or ambiguous evidence."
    )
    return "\n".join(parts), criteria


def _prepare_followup_attribution_context(
    db: Session,
    user_id: int,
    task: AITask,
    messages: List[Dict[str, Any]],
) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    """准备单条会话的跨会话返工归因上下文与问题集；若无候选前置会话直接返回 None（零 API 消耗）"""
    full_refs, short_refs = _extract_referenced_session_tokens(task, messages)
    candidates = _find_followup_candidates(db, user_id, task, messages=messages)
    if not candidates:
        return None, {
            "candidates": 0,
            "referenced_candidates": short_refs,
            "rejected_reason": "no_candidates",
        }

    user_msgs = [
        _clip_head_tail(sanitize_text(str(m.get("content") or "")), 800)
        for m in messages
        if str(m.get("role") or "").lower() == "user" and str(m.get("content") or "").strip()
    ]
    initial_diagnosis = _extract_initial_assistant_diagnosis(messages, max_chars=900)
    final_ai_diagnosis = _extract_final_assistant_reply(messages, max_chars=800)
    current_summary = [
        "=== CURRENT SESSION ===",
        f"Title: {sanitize_text(task.task_name or '')}",
        f"Time: {task.task_date} {task.start_time}-{task.end_time}",
    ]
    if task.workspace_path:
        current_summary.append(f"Workspace: {sanitize_text(task.workspace_path)}")
    current_summary.extend([
        "User Messages:",
        "\n---\n".join(user_msgs[:3]) if user_msgs else sanitize_text(task.questions or ""),
    ])
    if initial_diagnosis:
        current_summary.append(f"Initial AI Diagnosis / Review Findings:\n{initial_diagnosis}")
    if final_ai_diagnosis:
        current_summary.append(f"Final AI Diagnosis / Reply:\n{final_ai_diagnosis}")
    current_summary.extend([
        "",
        "=== CANDIDATE EARLIER SESSIONS ===",
    ])

    summary = "\n".join(current_summary)
    candidate_details: Dict[str, Tuple[str, str]] = {}
    cand_id_map: Dict[str, int] = {}
    matched_ref_ids: List[str] = []
    for idx, cand in enumerate(candidates, start=1):
        key = f"c{idx}"
        cand_id_map[key] = cand.id
        is_ref = _candidate_matches_refs(cand, full_refs, short_refs)
        if is_ref:
            matched_ref_ids.append(cand.short_id or (cand.session_id or "")[:8])
        cand_msgs = _parse_task_messages(cand)
        snippet = _candidate_snippet(cand, cand_msgs, is_referenced=is_ref)
        sid = (cand.short_id or (cand.session_id or "")[:8]).strip()
        ref_note = " [referenced]" if is_ref else ""
        candidate_details[key] = (snippet, f"({sid}){ref_note}: {sanitize_text(cand.task_name or '')[:120]}")

    context_text, criteria = _render_followup_candidates(summary, candidate_details)
    questions = {
        "followup_type": {
            "type": "choice",
            "instructions": (
                "Classify the PRIMARY nature of this session relative to prior work. "
                "Pick 'defect_fix' whenever the session confirms and repairs a real functional bug, security/privacy leak, "
                "data-loss/concurrency flaw, broken UI/layout, crash, regression, or missed explicitly agreed requirement "
                "introduced by an earlier AI session — WHETHER initially reported by the user OR uncovered and fixed by a subsequent "
                "code/session review (e.g., '<session_id> review一遍'). "
                "Do NOT pick 'defect_fix' for minor UI/UX polish, naming/style tweaks, docs-only sync, new formatting/template preferences, "
                "new features, user self-correction, external ops/restart/third-party issues, or reviews that found no substantive defect."
            ),
            "criteria": {
                "defect_fix": "Confirmed AI-caused functional bug, security/privacy leak, broken UI/layout, data/concurrency flaw, regression, or missed agreed requirement from a prior AI session (whether user-reported or review-uncovered).",
                "iterative_refinement": "Normal post-delivery iteration: new formatting/template standard, minor UI/UX polish, naming/docs tweaks, layout/latency tuning, or scope adjustment after reviewing v1.",
                "new_feature": "New feature, new scenario/edge-case capability, or phase-2 enhancement building on prior work.",
                "continuation": "Routine follow-up, deployment/restart check, clean review with no real bug, third-party/external log troubleshooting, user self-correction, or unrelated work.",
            },
        },
        "origin_task": {
            "type": "choice",
            "instructions": (
                "If and ONLY IF followup_type is 'defect_fix', which candidate earlier session most likely introduced "
                "the AI-authored code/config bug, security/privacy flaw, or regression that this session is repairing? "
                "Pay close attention to any [EXPLICITLY REFERENCED BY CURRENT SESSION] candidate whose session ID is cited. "
                "Pick 'none' for iterative refinement, new features, continuation, user error, external/ops issues, or uncertainty."
            ),
            "criteria": criteria,
        },
        "fix_severity": {
            "type": "score",
            "instructions": (
                "If this session is fixing a confirmed AI-introduced defect (whether user-reported or review-uncovered), "
                "how severe is that defect?"
            ),
            "criteria": [
                "Minor polish, cosmetic/doc tweak, or harmless non-blocking edge case (should NOT penalize prior session).",
                "Clear functional bug, broken UI/behavior, security/privacy boundary defect, or regression in previously agreed scope that needed follow-up repair.",
                "Severe breakage, high-risk security/secret leak, data loss/production error, or failed delivery requiring major rework or rollback.",
            ],
        },
    }

    return {
        "summary": summary,
        "candidate_details": candidate_details,
        "context_text": context_text,
        "questions": questions,
        "cand_id_map": cand_id_map,
        "candidate_content": {c.id: _task_score_snapshot(c)[_SCORE_STATE_LEN:] for c in candidates},
        "matched_ref_ids": matched_ref_ids,
        "candidates_count": len(candidates),
        "title": sanitize_text(task.task_name or "")[:80],
    }, {}


def _apply_followup_attribution_answers(
    db: Session,
    user_id: int,
    task: AITask,
    ctx: Dict[str, Any],
    answers: Dict[str, Any],
    usage_tokens: int,
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]], int, Optional[str], Dict[str, Any]]:
    """根据 Decisions API 返回的阶段 2 答案执行阈值判定，并加载最新前置任务行叠加扣分/待复核状态"""
    type_ans = answers.get("followup_type") or {}
    origin_ans = answers.get("origin_task") or {}
    sev_ans = answers.get("fix_severity") or {}

    raw_type = str(type_ans.get("choice") or "").strip()
    followup_type = raw_type if raw_type in FOLLOWUP_VALID_TYPES else None
    type_conf = float(type_ans.get("confidence") or 0.0)
    choice = origin_ans.get("choice")
    conf = float(origin_ans.get("confidence") or 0.0)
    sev_val = float(sev_ans.get("score") if sev_ans.get("score") is not None else 1.0)  # 0..2
    cand_id_map: Dict[str, int] = ctx["cand_id_map"]

    debug_info: Dict[str, Any] = {
        "candidates": ctx["candidates_count"],
        "referenced_candidates": ctx["matched_ref_ids"],
        "followup_type": followup_type or raw_type or None,
        "type_confidence": round(type_conf, 3),
        "origin_choice": choice,
        "origin_confidence": round(conf, 3),
        "severity": round(sev_val, 2),
        "rejected_reason": None,
    }

    if followup_type != "defect_fix":
        debug_info["rejected_reason"] = f"type_{followup_type or 'invalid'}"
        return None, [], usage_tokens, followup_type, debug_info
    if type_conf < FOLLOWUP_TYPE_CONFIDENCE:
        debug_info["rejected_reason"] = "low_type_confidence"
        return None, [], usage_tokens, "uncertain", debug_info

    if not choice or choice == "none" or choice not in cand_id_map or conf < FOLLOWUP_ATTR_CONFIDENCE:
        if not choice or choice == "none":
            debug_info["rejected_reason"] = "origin_none"
        elif choice not in cand_id_map:
            debug_info["rejected_reason"] = "invalid_origin_choice"
        else:
            debug_info["rejected_reason"] = "low_origin_confidence"
        return None, [], usage_tokens, "uncertain", debug_info

    # 轻微打磨/非阻塞边缘优化（< 0.5 档）不扣前置会话分，避免把正常二期微调误打成低分
    if sev_val < FOLLOWUP_MIN_SEVERITY:
        debug_info["rejected_reason"] = "low_severity"
        return None, [], usage_tokens, "iterative_refinement", debug_info

    origin_id = cand_id_map[choice]
    origin = (
        db.query(AITask)
        .populate_existing()
        .filter(AITask.id == origin_id, AITask.user_id == user_id)
        .first()
    )
    if not origin:
        debug_info["rejected_reason"] = "origin_missing"
        return None, [], usage_tokens, "uncertain", debug_info

    if _task_score_snapshot(origin)[_SCORE_STATE_LEN:] != ctx["candidate_content"][origin_id]:
        raise ScoreChangedError("归因期间前置会话内容已变更，请重新归因")

    # 严重度 0.5..2.0 线性映射至 1.0..2.5 分（明确功能 Bug sev=1.0 -> -1.5，严重崩坏 sev=2.0 -> -2.5）
    penalty = round(min(2.5, max(1.0, 0.5 + sev_val * 1.0)), 1)
    detected_at = datetime.now(CST).isoformat(timespec="seconds")

    origin_meta = parse_score_meta(origin.score_meta_json)
    prev_fixes = origin_meta.get("followup_fixes") or []
    is_new_fix = not any(x.get("task_id") == task.id for x in prev_fixes)
    fixes = [x for x in prev_fixes if x.get("task_id") != task.id]
    fixes.append(
        {
            "task_id": task.id,
            "short_id": task.short_id or task.session_id[:8],
            "task_name": task.task_name,
            "followup_type": followup_type,
            "severity": round(sev_val, 2),
            "penalty": penalty,
            "confidence": round(conf, 3),
            "detected_at": detected_at,
        }
    )
    applied, new_score = _recalc_origin_after_followup_change(origin, fixes, origin_meta, is_new_fix=is_new_fix)

    fixed_origin_info = {
        "task_id": origin.id,
        "short_id": origin.short_id or origin.session_id[:8],
        "task_name": origin.task_name,
        "origin_score_source": origin.score_source,
        "followup_type": followup_type,
        "severity": round(sev_val, 2),
        "penalty": penalty,
        "confidence": round(conf, 3),
        "applied": applied,
    }
    adjustment = {
        "origin_task_id": origin.id,
        "origin_short_id": origin.short_id or origin.session_id[:8],
        "origin_task_name": origin.task_name,
        "origin_score_source": origin.score_source,
        "penalty": penalty,
        "confidence": round(conf, 3),
        "applied": applied,
        "new_score": new_score,
    }
    return fixed_origin_info, [adjustment], usage_tokens, followup_type, debug_info


def _attribute_followup_fix(
    db: Session,
    user_id: int,
    task: AITask,
    messages: List[Dict[str, Any]],
    call_fn: Callable[[str, Dict[str, Any]], Dict[str, Any]],
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]], int, Optional[str], Dict[str, Any]]:
    """
    当会话 B 命中 is_followup_fix 时，对近 72 小时同项目（及显式引用 ID）的候选前置会话做四分类甄别与归因。
    仅当确认为 defect_fix（AI 引入的实质缺陷/高危漏洞/回归，含专项 Review 检出修复）且严重度与置信度达标时才扣前置分。
    返回 (fixed_origin_info, adjustments_list, usage_tokens, followup_type, followup_debug)。
    """
    ctx, empty_debug = _prepare_followup_attribution_context(db, user_id, task, messages)
    if not ctx:
        return None, [], 0, None, empty_debug

    resp = call_fn(ctx["context_text"], ctx["questions"])
    usage_tokens = int((resp.get("usage") or {}).get("total_input_tokens") or 0)
    answers = _checked_answers(ctx["questions"], resp.get("answers"))
    return _apply_followup_attribution_answers(db, user_id, task, ctx, answers, usage_tokens)


def _split_usage_tokens(total_tokens: int, weights: List[int]) -> List[int]:
    """按正文字符长度权重精确分摊整包输入 Token，保证分摊总和严格等于 total_tokens"""
    n = len(weights)
    if n == 0:
        return []
    total = max(0, int(total_tokens or 0))
    if n == 1 or total == 0:
        return [total] + [0] * (n - 1) if n > 0 else []
    safe_weights = [max(1, int(w or 0)) for w in weights]
    weight_sum = sum(safe_weights)
    shares = [int(total * w / weight_sum) for w in safe_weights]
    remainder = total - sum(shares)
    if remainder > 0:
        shares[0] += remainder
    return shares


def _pack_ready_items(
    ready_items: List[Tuple[Any, ...]],
    max_tasks: int,
    max_tokens: int,
) -> List[List[Tuple[Any, ...]]]:
    """将阶段 1 待评会话按条数、估算 Token 与题数上限贪心分包；超长巨型会话独立成包避免污染短会话"""
    if not ready_items:
        return []
    limit_tasks = max(1, int(max_tasks))
    limit_tokens = max(4000, int(max_tokens))
    if limit_tasks <= 1:
        return [[item] for item in ready_items]

    solo_threshold = max(16000, limit_tokens // 2)
    packs: List[List[Tuple[Any, ...]]] = []
    cur_pack: List[Tuple[Any, ...]] = []
    cur_tokens = 0
    cur_questions = 0

    for item in ready_items:
        input_text = item[5]
        uniq_turns = item[6]
        q_cnt = 5 if uniq_turns <= 1 else 6
        q_tok = _SINGLE_SESSION_NO_FB_QUESTION_TOKENS if uniq_turns <= 1 else _SINGLE_SESSION_QUESTION_TOKENS
        est_tok = int(len(input_text) / 1.6) + q_tok
        if est_tok >= solo_threshold:
            if cur_pack:
                packs.append(cur_pack)
                cur_pack = []
                cur_tokens = 0
                cur_questions = 0
            packs.append([item])
            continue
        if cur_pack and (
            len(cur_pack) >= limit_tasks
            or cur_tokens + est_tok > limit_tokens
            or cur_questions + q_cnt > _MAX_QUESTIONS_PER_REQUEST
        ):
            packs.append(cur_pack)
            cur_pack = []
            cur_tokens = 0
            cur_questions = 0
        cur_pack.append(item)
        cur_tokens += est_tok
        cur_questions += q_cnt

    if cur_pack:
        packs.append(cur_pack)
    return packs


def _escape_pack_tag_content(text: str, tag_name: str) -> str:
    """转义正文中与打包外层边界同名的 XML 标签，防止用户对话内容截断或串扰相邻会话"""
    if not text:
        return ""
    return re.sub(
        rf"<(/?){re.escape(tag_name)}([\s/][^>]*)?>",
        lambda m: f"&lt;{m.group(1)}{tag_name}{m.group(2) or ''}&gt;",
        text,
        flags=re.IGNORECASE,
    )


def _clean_anchor_label(text: str, max_len: int = 80) -> str:
    cleaned = re.sub(r"[\r\n]+", " ", str(text or "")).replace("<", "[").replace(">", "]").strip()
    return cleaned[:max_len]


def _build_packed_single_session_request(
    pack_items: List[Tuple[Any, ...]],
) -> Tuple[str, Dict[str, Any], Optional[List[str]]]:
    """构造阶段 1 请求：单条零额外包装，多条采用 XML 标签 + 标题锚点合包"""
    if len(pack_items) == 1:
        return pack_items[0][5], _single_session_questions(), None

    base_questions = _single_session_questions()
    parts = [
        'Below are multiple independent AI coding sessions, each enclosed in <session id="Sxx">...</session> tags. '
        'Each question targets ONLY ONE specific <session id="Sxx">. '
        'Completely ignore all other sessions when answering each question.'
    ]
    questions: Dict[str, Any] = {}
    tags: List[str] = []
    for idx, item in enumerate(pack_items, start=1):
        tag = f"S{idx:02d}"
        tags.append(tag)
        title = item[1]
        input_text = item[5]
        uniq_turns = item[6]
        first_line = _clean_anchor_label(input_text.splitlines()[0] if input_text else str(title), 80)
        safe_body = _escape_pack_tag_content(input_text, "session")
        parts.append(f'<session id="{tag}">\n{safe_body}\n</session>')
        for qk, qv in base_questions.items():
            if qk == "has_user_feedback" and uniq_turns <= 1:
                continue
            qcopy = dict(qv)
            qcopy["instructions"] = (
                f'Target ONLY <session id="{tag}"> ({first_line}). Ignore all other sessions. '
                + str(qv["instructions"])
            )
            questions[f"{tag}_{qk}"] = qcopy
    return "\n\n".join(parts), questions, tags


def _checked_answers(
    questions: Dict[str, Any], answers: Any, prefix: str = "",
) -> Dict[str, Any]:
    """逐题核对本次实际提问，允许旧版二值完成态，拒绝用缺失答案生成评分或扣分。"""
    if not isinstance(answers, dict):
        raise _IncompleteAnswers("Decisions API 返回的 answers 格式异常")
    result = {}
    for full_key, question in questions.items():
        if not full_key.startswith(prefix):
            continue
        key = full_key[len(prefix):]
        answer = answers.get(full_key)
        kind = question["type"]
        if key == "completion_status" and answer is None and prefix + "task_completed" in answers:
            key, kind = "task_completed", "noul"
            answer = answers[prefix + key]
        value = answer.get(kind) if isinstance(answer, dict) else None
        if kind == "choice":
            valid = isinstance(value, str) and value in question["criteria"]
        else:
            upper = len(question["criteria"]) - 1 if kind == "score" else 1
            valid = type(value) in (float, int) and 0 <= value <= upper
        confidence = answer.get("confidence", 0.5) if isinstance(answer, dict) else None
        if not valid or type(confidence) not in (float, int) or not 0 <= confidence <= 1:
            raise _IncompleteAnswers(f"Decisions API 答案缺失或无效: {key}")
        # 先按当前会话的完整选项校验，再还原本地编号。拆包重试时标签可能变化。
        if prefix and key == "origin_task" and value != "none":
            answer = dict(answer, choice=value.removeprefix(prefix))
        result[key] = answer
    return result


@dataclass
class _PackStats:
    """单次分包请求的统计，独立于同一批次的其他并发包。"""
    job_id: str = ""
    first_request: int = 0
    started: float = 0.0
    retries: int = 0
    input_tokens: Optional[int] = None
    channel: str = "primary"


_PackCall = Callable[[str, Dict[str, Any], _PackStats], Dict[str, Any]]


def _evaluate_packed_answers(
    items: list,
    call_api: _PackCall,
    stop_check: Optional[Callable[[], bool]],
    *,
    followup: bool,
) -> Tuple[Dict[int, Tuple[Dict[str, Any], int, int]], set, Dict[int, str], Optional[DecisionRateLimitError]]:
    """两阶段共用拆包逻辑。保留完整答案，仅补跑不完整项，单条仍无效则独立报错。"""
    results, blocked, errors = {}, set(), {}
    build = _build_packed_followup_request if followup else _build_packed_single_session_request

    def task_id(item):
        return item["tid"] if followup else item[0]

    def evaluate(batch):
        if not batch or (stop_check and stop_check()):
            return None
        text, questions, tags = build(batch)
        stats = _PackStats()
        status = "error"
        missing = []
        try:
            resp = call_api(text, questions, stats)
        except _BatchStopped:
            status = "stopped"
            return None
        except DecisionRateLimitError as exc:
            status = "quota" if exc.is_quota_exhausted else "rate_limited"
            return exc
        except DecisionSafetyBlockedError:
            status = "safety"
            if len(batch) == 1:
                blocked.add(task_id(batch[0]))
                return None
            missing = batch
        except _IncompleteAnswers as exc:
            status = "invalid_answers"
            if len(batch) == 1:
                errors[task_id(batch[0])] = str(exc)
                return None
            missing = batch
        except DecisionApiError as exc:
            errors.update({task_id(item): str(exc) for item in batch})
            return None
        else:
            shares = _split_usage_tokens(stats.input_tokens or 0, [
                len(it["ctx"]["context_text"] if followup else it[5]) for it in batch
            ])
            status = "ok"
            for i, item in enumerate(batch):
                try:
                    answers = _checked_answers(questions, resp.get("answers"), tags[i] + "_" if tags else "")
                except _IncompleteAnswers as exc:
                    status = "invalid_answers"
                    if len(batch) == 1:
                        errors[task_id(item)] = str(exc)
                    else:
                        missing.append(item)
                    continue
                results[task_id(item)] = (answers, shares[i], len(batch))
        finally:
            if stats.first_request:
                logger.info(
                    "批量 AI 分包: job_id=%s request=%s stage=%s model=%s size=%s input_tokens=%s "
                    "elapsed_ms=%s retries=%s status=%s split_reason=%s split_tasks=%s channel=%s",
                    stats.job_id, stats.first_request, "followup" if followup else "scoring",
                    config.GEMINI_DECISION_MODEL, len(batch),
                    stats.input_tokens if stats.input_tokens is not None else "-",
                    round((time.monotonic() - stats.started) * 1000), stats.retries, status,
                    status if missing else "-", len(missing), stats.channel,
                )

        if not missing:
            return None
        if len(missing) < len(batch):
            return evaluate(missing)
        mid = len(missing) // 2
        left = evaluate(missing[:mid])
        if left and left.is_quota_exhausted:
            return left
        return evaluate(missing[mid:]) or left

    limit = evaluate(items)
    return results, blocked, errors, limit


def _evaluate_packed_single_session_batch(
    pack_items: List[Tuple[Any, ...]],
    call_api: _PackCall,
    stop_check: Optional[Callable[[], bool]] = None,
) -> Tuple[Dict[int, Dict[str, Any]], set, Dict[int, str], Optional[DecisionRateLimitError]]:
    by_tid, blocked, errors, limit = _evaluate_packed_answers(
        pack_items, call_api, stop_check, followup=False
    )
    results = {}
    for tid, _, rounds, out, cost, _, uniq_turns, ended_mid, _ in pack_items:
        if tid in by_tid:
            answers, tokens, pack_size = by_tid[tid]
            results[tid] = _compute_single_session_result(
                rounds, out, cost, answers, tokens, unique_user_turns=uniq_turns, ended_mid_execution=ended_mid,
            )
            results[tid]["pack_size"] = pack_size
    return results, blocked, errors, limit


def _build_packed_followup_request(
    fup_items: List[Dict[str, Any]],
) -> Tuple[str, Dict[str, Any], Optional[List[str]]]:
    """构造阶段 2 跨会话归因请求：单条零包装，多条按 <followup_case id="Fxx"> 打包"""
    if len(fup_items) == 1:
        ctx = fup_items[0]["ctx"]
        return ctx["context_text"], ctx["questions"], None

    parts = [
        'Below are multiple independent follow-up attribution cases, each enclosed in <followup_case id="Fxx">...</followup_case> tags. '
        'Each question targets ONLY ONE specific <followup_case id="Fxx">. '
        'Completely ignore all other cases when answering each question.'
    ]
    questions: Dict[str, Any] = {}
    tags: List[str] = []
    for idx, item in enumerate(fup_items, start=1):
        tag = f"F{idx:02d}"
        tags.append(tag)
        ctx = item["ctx"]
        body, criteria = _render_followup_candidates(ctx["summary"], ctx["candidate_details"], f"{tag}_")
        safe_body = _escape_pack_tag_content(body, "followup_case")
        safe_title = _clean_anchor_label(ctx["title"], 80)
        parts.append(f'<followup_case id="{tag}">\n{safe_body}\n</followup_case>')
        for qk, qv in ctx["questions"].items():
            qcopy = dict(qv)
            if qk == "origin_task":
                qcopy["criteria"] = criteria
            qcopy["instructions"] = (
                f'Target ONLY <followup_case id="{tag}"> (Title: {safe_title}). Ignore all other cases. '
                + str(qv["instructions"])
            )
            questions[f"{tag}_{qk}"] = qcopy
    return "\n\n".join(parts), questions, tags


def _compute_single_session_result(
    rounds: Optional[int],
    output_tokens: Optional[int],
    cost: Optional[float],
    answers: Dict[str, Any],
    usage_tokens: int,
    unique_user_turns: Optional[int] = None,
    ended_mid_execution: bool = False,
) -> Dict[str, Any]:
    """纯数值计算的单会话评分逻辑（供单条与多会话打包模式共用）"""
    sat_ans = answers.get("user_satisfaction") or {}
    qual_ans = answers.get("output_quality") or {}
    fb_ans = answers.get("has_user_feedback") or {}
    rework_ans = answers.get("rework_or_correction") or {}
    comp_status_ans = answers.get("completion_status") or {}
    comp_ans = answers.get("task_completed") or {}
    fix_ans = answers.get("is_followup_fix") or {}

    sat_raw = float(sat_ans.get("score") if sat_ans.get("score") is not None else 2.0)  # 0..4
    qual_raw = float(qual_ans.get("score") if qual_ans.get("score") is not None else 2.0)  # 0..4
    sat_conf = float(sat_ans.get("confidence") or 0.5)
    qual_conf = float(qual_ans.get("confidence") or 0.5)
    has_feedback = float(fb_ans.get("noul") if fb_ans.get("noul") is not None else (1.0 if (rounds or 0) >= 2 else 0.0))
    # 独立用户提问 <= 1（含跨天复用反复发相同短指令如多次“同步”）按无后续反馈处理，防误判多轮刷高分
    effective_unique = unique_user_turns if unique_user_turns is not None else int(rounds or 0)
    if effective_unique <= 1:
        has_feedback = min(has_feedback, 0.30)

    rework = float(rework_ans.get("noul") or 0.0)
    is_followup = float(fix_ans.get("noul") or 0.0)

    # 先映射到 1.0–10.0，再结合完成态与采集截断判定
    sat_10 = 1.0 + (min(4.0, max(0.0, sat_raw)) / 4.0) * 9.0
    qual_10 = 1.0 + (min(4.0, max(0.0, qual_raw)) / 4.0) * 9.0
    healthy_mid_trunc = ended_mid_execution and sat_10 >= 5.5 and rework < 0.65

    raw_comp_choice = str(comp_status_ans.get("choice") or "").strip()
    comp_conf = float(comp_status_ans.get("confidence") or 0.5)
    if raw_comp_choice in COMPLETION_VALID_STATUSES:
        completion_status = raw_comp_choice
        if completion_status == "completed":
            completed = round(min(1.0, max(0.5, comp_conf)), 3)
        elif completion_status == "paused_or_partial":
            completed = 0.5
        else:
            completed = round(max(0.0, 1.0 - max(0.5, comp_conf)), 3)
    else:
        # 兼容旧版或测试桩仅返回二值 task_completed 的情况
        completed = float(comp_ans.get("noul") if comp_ans.get("noul") is not None else 0.5)
        if ended_mid_execution and (completed >= 0.50 or healthy_mid_trunc):
            completion_status = "paused_or_partial"
            completed = min(completed, 0.5)
        elif completed >= 0.65:
            completion_status = "completed"
        elif completed < 0.50:
            completion_status = "failed_or_incomplete"
        else:
            completion_status = "paused_or_partial"
    # 本地确认为半轮采集截断时，绝不同时标成“已完成”
    if ended_mid_execution and completion_status == "completed":
        completion_status = "paused_or_partial"
        completed = min(completed, 0.5)

    if has_feedback >= 0.5:
        # 有实质反馈时按交付质量与满意度计分，不再按对话长短切换权重。
        base = 0.65 * qual_10 + 0.35 * sat_10
        confidence = round(min(1.0, max(0.0, 0.65 * qual_conf + 0.35 * sat_conf)), 3)
        score_cap = 10.0
    else:
        # 无实质反馈时统一封顶。费用与 Token 仅参与规模统计，不影响单条分数。
        if rework < 0.50 and sat_10 >= 5.0:
            base = qual_10
        else:
            base = 0.40 * sat_10 + 0.60 * qual_10
        confidence = round(min(0.75, max(0.0, 0.25 * sat_conf + 0.75 * qual_conf)), 3)
        score_cap = 8.2

    # 有实质反馈且确认已完成时，满意度已反映纠错成本，明显返工只保留上限。
    confirmed_delivery = has_feedback >= 0.5 and completion_status == "completed" and completed >= 0.80
    if rework >= 0.65 and confirmed_delivery:
        score_cap = min(score_cap, 8.2)
    elif rework >= 0.65 and (
        completion_status == "failed_or_incomplete"
        or (completion_status == "completed" and completed < 0.70)
        or sat_10 < 6.5
    ):
        base -= 0.35 + (rework - 0.65) * 1.5
        score_cap = min(score_cap, 7.2)
    elif rework >= 0.65:
        base -= 0.20 + (rework - 0.65) * 0.9
        score_cap = min(score_cap, 8.2)
    elif rework >= 0.45 and not confirmed_delivery:
        base -= (rework - 0.45) * 0.8

    # 完成态折损：采集截断与外部暂停不按 AI 失败重罚，但收紧分数上限与置信度且不贴“任务完成”
    if healthy_mid_trunc:
        score_cap = min(score_cap, 8.2)
        confidence = min(confidence, 0.72)
    elif completion_status == "paused_or_partial":
        score_cap = min(score_cap, 8.2)
        confidence = min(confidence, 0.75)
    elif completion_status == "failed_or_incomplete":
        if completed < 0.55:
            base -= (0.55 - completed) * 2.8
        score_cap = min(score_cap, 6.8)

    raw_score = round(min(score_cap, max(1.0, base)), 1)

    signals: List[str] = []
    if has_feedback < 0.5:
        signals.append("单轮无反馈")
    else:
        signals.append("多轮反馈")
    if ended_mid_execution:
        signals.append("采集截断")
    elif completion_status == "completed":
        signals.append("任务完成")
    elif completion_status == "paused_or_partial":
        signals.append("外部暂停/部分完成")
    else:
        signals.append("未完全解决")
    if rework >= 0.65:
        signals.append("曾纠错返工")
    if is_followup >= 0.50:
        signals.append("后续修复会话")
    if is_light_single_round(rounds, output_tokens, cost):
        signals.append("极轻 0.25×")

    return {
        "raw_score": raw_score,
        "confidence": confidence,
        "signals": signals,
        "metrics": {
            "user_satisfaction": round(sat_10, 1),
            "output_quality": round(qual_10, 1),
            "has_user_feedback": round(has_feedback, 3),
            "rework_or_correction": round(rework, 3),
            "task_completed": round(completed, 3),
            "completion_status": completion_status,
            "is_followup_fix": round(is_followup, 3),
        },
        "is_followup": is_followup,
        "usage_tokens": usage_tokens,
    }


def _evaluate_single_session_payload(
    rounds: Optional[int],
    output_tokens: Optional[int],
    cost: Optional[float],
    input_text: str,
    call_api: Callable[[str, Dict[str, Any]], Dict[str, Any]],
    unique_user_turns: Optional[int] = None,
    ended_mid_execution: bool = False,
) -> Dict[str, Any]:
    """纯网络与数值计算的单会话打分（无数据库访问，可安全放进线程池高并发执行）"""
    questions = _single_session_questions()
    resp = call_api(input_text, questions)
    usage_tokens = int((resp.get("usage") or {}).get("total_input_tokens") or 0)
    answers = _checked_answers(questions, resp.get("answers"))
    return _compute_single_session_result(
        rounds,
        output_tokens,
        cost,
        answers,
        usage_tokens,
        unique_user_turns=unique_user_turns,
        ended_mid_execution=ended_mid_execution,
    )


def _prune_stale_followup_fixes(db: Session, user_id: int, task: AITask, fixes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """重评前置任务时清理失效历史扣分（已删除、已撤销未评、同根跨天续聊、跨项目误挂）"""
    if not fixes:
        return []
    ref_ids = [int(x["task_id"]) for x in fixes if x.get("task_id") is not None]
    if not ref_ids:
        return []
    rows = db.query(AITask).filter(AITask.user_id == user_id, AITask.id.in_(ref_ids)).all()
    by_id = {r.id: r for r in rows}
    task_root = _root_session_id(task.session_id)
    task_ws = _norm_ws_path(task.workspace_path)
    kept: List[Dict[str, Any]] = []
    for item in fixes:
        fid = item.get("task_id")
        if fid is None or int(fid) not in by_id:
            continue
        fixer = by_id[int(fid)]
        if fixer.score_source is None:
            continue
        if _root_session_id(fixer.session_id) == task_root:
            continue
        if _workspaces_conflict(task_ws, _norm_ws_path(fixer.workspace_path)):
            continue
        kept.append(item)
    return kept


def _persist_base_score(
    db: Session,
    user_id: int,
    task: AITask,
    eval_res: Dict[str, Any],
    clear_old_followup_if_not_triggered: bool = False,
) -> Dict[str, Any]:
    """将阶段 1 的基础 AI 打分落库（单写者线程调用），保留本任务有效的后验扣分"""
    old_meta = parse_score_meta(task.score_meta_json)
    existing_fixes = _prune_stale_followup_fixes(db, user_id, task, old_meta.get("followup_fixes") or [])
    old_fixed_origin = old_meta.get("fixed_origin")
    old_fixed_origin_id = (old_fixed_origin or {}).get("task_id")

    if clear_old_followup_if_not_triggered and old_fixed_origin_id and eval_res["is_followup"] < FOLLOWUP_TRIGGER_THRESHOLD:
        _detach_old_followup_link(db, user_id, task.id, old_fixed_origin_id)
        old_fixed_origin = None

    raw_score = eval_res["raw_score"]
    total_penalty = round(min(MAX_TOTAL_PENALTY, sum(float(x.get("penalty") or 0.0) for x in existing_fixes)), 1)
    final_score = round(max(1.0, raw_score - total_penalty), 1)
    rating = score_to_rating(final_score) or "中"

    meta: Dict[str, Any] = {
        "model": config.GEMINI_DECISION_MODEL,
        "scorer_version": SCORER_VERSION,
        "score_mode": "batch" if "pack_size" in eval_res else "single",
        "pack_size": eval_res.get("pack_size", 1),
        "scored_at": datetime.now(CST).isoformat(timespec="seconds"),
        "signals": eval_res["signals"],
        "metrics": eval_res["metrics"],
        "usage_tokens": eval_res["usage_tokens"],
    }
    if existing_fixes:
        meta["followup_fixes"] = existing_fixes
    if old_fixed_origin:
        meta["fixed_origin"] = old_fixed_origin
    # 与主评分同事务保存，限流、取消或进程重启后可只补归因。
    if clear_old_followup_if_not_triggered and eval_res["is_followup"] >= FOLLOWUP_TRIGGER_THRESHOLD:
        meta["followup_pending"] = True

    task.raw_score = raw_score
    task.penalty_score = total_penalty
    task.score = final_score
    task.rating = rating
    task.score_source = "auto"
    task.score_confidence = eval_res["confidence"]
    task.needs_review = False
    task.score_meta_json = dump_score_meta(meta)
    task.updated_at = utcnow()
    return meta


def _persist_followup_attribution_result(
    db: Session,
    user_id: int,
    task: AITask,
    fixed_origin_info: Optional[Dict[str, Any]],
    adjustments: List[Dict[str, Any]],
    extra_tokens: int,
    followup_type: Optional[str],
    followup_debug: Dict[str, Any],
    pack_size: int = 1,
) -> Tuple[List[Dict[str, Any]], int]:
    """将阶段 2 跨会话归因结果写入任务 score_meta，并解绑失效的旧前置关联"""
    meta = parse_score_meta(task.score_meta_json)
    old_fixed_origin_id = (meta.get("fixed_origin") or {}).get("task_id")
    meta.pop("followup_pending", None)
    meta["followup_pack_size"] = pack_size if followup_debug.get("candidates") else 0
    new_origin_id = fixed_origin_info["task_id"] if fixed_origin_info else None
    if old_fixed_origin_id and old_fixed_origin_id != new_origin_id:
        _detach_old_followup_link(db, user_id, task.id, old_fixed_origin_id)

    if followup_type and followup_type in FOLLOWUP_VALID_TYPES:
        meta["followup_classification"] = followup_type
    else:
        meta.pop("followup_classification", None)
    if followup_debug:
        meta["followup_debug"] = followup_debug
    else:
        meta.pop("followup_debug", None)

    if fixed_origin_info:
        meta["fixed_origin"] = fixed_origin_info
        signals = list(meta.get("signals") or [])
        if "后续修复会话" not in signals:
            signals.append("后续修复会话")
            meta["signals"] = signals
        logger.info(
            "跨会话返工归因命中: fixer=%s(%s) -> origin=%s(%s) pen=-%s sev=%s conf=%s applied=%s refs=%s",
            task.id,
            (task.short_id or (task.session_id or "")[:8]),
            fixed_origin_info["task_id"],
            fixed_origin_info["short_id"],
            fixed_origin_info["penalty"],
            fixed_origin_info["severity"],
            fixed_origin_info["confidence"],
            fixed_origin_info["applied"],
            (followup_debug or {}).get("referenced_candidates") or [],
        )
    else:
        meta.pop("fixed_origin", None)
        # 阶段 2 未确认为可归因的缺陷修复（如迭代打磨/新功能/不确定/无同项目候选）时，清除阶段 1 误标的“后续修复会话”信号
        signals = [s for s in (meta.get("signals") or []) if s != "后续修复会话"]
        meta["signals"] = signals
        dbg = followup_debug or {}
        logger.info(
            "跨会话返工归因未扣分: task_id=%s sid=%s reason=%s cands=%s type=%s(%s) choice=%s(%s) sev=%s refs=%s",
            task.id,
            (task.short_id or (task.session_id or "")[:8]),
            dbg.get("rejected_reason"),
            dbg.get("candidates", 0),
            dbg.get("followup_type"),
            dbg.get("type_confidence"),
            dbg.get("origin_choice"),
            dbg.get("origin_confidence"),
            dbg.get("severity"),
            dbg.get("referenced_candidates") or [],
        )
    meta["usage_tokens"] = int(meta.get("usage_tokens") or 0) + extra_tokens
    task.score_meta_json = dump_score_meta(meta)
    task.updated_at = utcnow()
    return adjustments, extra_tokens


def _run_task_followup_attribution(
    db: Session,
    user_id: int,
    task: AITask,
    messages: List[Dict[str, Any]],
    call_api: Callable[[str, Dict[str, Any]], Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], int]:
    """执行跨会话返工归因，并同步更新修复会话自身 fixed_origin 与前置会话扣分/待复核状态"""
    fixed_origin_info, adjustments, extra_tokens, followup_type, followup_debug = _attribute_followup_fix(
        db, user_id, task, messages, call_api
    )
    return _persist_followup_attribution_result(
        db, user_id, task, fixed_origin_info, adjustments, extra_tokens, followup_type, followup_debug
    )


class ScoreChangedError(PermissionError):
    """打分期间数据发生变化，旧结果不能再应用。"""


_SCORE_STATE_ATTRS = (
    "score_source",
    "raw_score",
    "score",
    "penalty_score",
    "score_meta_json",
)
_SCORE_CONTENT_ATTRS = (
    "rounds",
    "q_count",
    "output_tokens",
    "total_tokens",
    "questions",
)
_SCORE_SNAP_ATTRS = _SCORE_STATE_ATTRS + _SCORE_CONTENT_ATTRS
_SCORE_STATE_LEN = len(_SCORE_STATE_ATTRS)
_SCORE_SNAP_COLS = (
    AITask.id,
    AITask.score_source,
    AITask.raw_score,
    AITask.score,
    AITask.penalty_score,
    AITask.score_meta_json,
    AITask.rounds,
    AITask.q_count,
    AITask.output_tokens,
    AITask.total_tokens,
    AITask.questions,
)


def _task_score_snapshot(task: AITask) -> Tuple[Any, ...]:
    """提取与评分有效性直接相关的内容与评分态快照（不受收藏、改标题、分享或无变更幂等重报刷新 updated_at 干扰）"""
    return tuple(getattr(task, attr) for attr in _SCORE_SNAP_ATTRS)


def _dirty_original_snapshot(obj: AITask) -> Tuple[Any, ...]:
    state = inspect(obj)
    vals = []
    for attr in _SCORE_SNAP_ATTRS:
        hist = state.attrs[attr].history
        vals.append(hist.deleted[0] if hist.deleted else getattr(obj, attr))
    return tuple(vals)


def _commit_scores(db: Session, user_id: int, task_id: int, snapshot: Tuple[Any, ...]) -> List[int]:
    """仅在网络调用全部结束后加写锁。核对内容与评分快照，主评分和返工关联要么一起保存，要么一起放弃。返回同事务附带改动的其他任务 ID。"""
    snapshots: Dict[int, Tuple[Any, ...]] = {task_id: snapshot}
    other_ids: List[int] = []
    for obj in db.dirty:
        if isinstance(obj, AITask) and obj.id != task_id:
            snapshots[obj.id] = _dirty_original_snapshot(obj)
            other_ids.append(obj.id)
    with db.no_autoflush:
        begin_write(db)
        rows = db.query(*_SCORE_SNAP_COLS).filter(
            AITask.user_id == user_id, AITask.id.in_(snapshots)
        ).with_for_update().all()
        if any(row[0] == task_id and row[1] == "manual" for row in rows):
            db.rollback()
            logger.info("AI 打分放弃落库(期间已人工锁定): task_id=%s", task_id)
            raise PermissionError("打分期间已人工评分，保留人工结果")
        if {row[0]: tuple(row[1:]) for row in rows} != snapshots:
            db.rollback()
            logger.warning("AI 打分放弃落库(期间内容或关联变更): task_id=%s dirty=%s", task_id, list(snapshots.keys()))
            raise ScoreChangedError("打分期间任务或关联会话已变更，请重新打分")
    db.commit()
    return other_ids


def score_single_task(
    db: Session,
    user_id: int,
    task_id: int,
    check_followup: bool = True,
    call_fn: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    手动触发对单个会话执行 Decision 2 打分（拒绝覆盖人工锁定任务）。
    """
    call_api = call_fn or call_decisions_api
    task = (
        db.query(AITask)
        .options(undefer(AITask.messages_json))
        .filter(AITask.id == task_id, AITask.user_id == user_id)
        .first()
    )
    if not task:
        raise LookupError("任务不存在")
    if task.score_source == "manual":
        raise PermissionError("该任务已人工评分锁定，请先撤销人工评分再由 AI 打分")
    if task.is_placeholder or (task.status == "running" and (task.total_tokens or 0) == 0):
        raise ValueError("尚未同步对话的占位任务无法打分")

    version = _task_score_snapshot(task)
    messages = _parse_task_messages(task)
    if not messages and not task.questions:
        raise ValueError("该任务没有对话记录或提问内容，无法打分")
    if is_empty_continuation_fragment(task, messages):
        raise ValueError("该会话无实质用户提问（如跨天空续接或纯控制命令），无需单独打分")

    eval_messages = _enrich_messages_with_continuation(db, user_id, task, messages)
    skip_hit = detect_sensitive_skip_reason(task.task_name, task.workspace_path, task.questions, eval_messages)
    if skip_hit:
        skip_cat, skip_reason = skip_hit
        meta = mark_task_skipped(task, skip_reason, skip_cat, db=db, user_id=user_id)
        _commit_scores(db, user_id, task_id, version)
        db.refresh(task)
        logger.info("单条 AI 打分跳过: task_id=%s sid=%s cat=%s reason=%s", task.id, (task.short_id or (task.session_id or "")[:8]), skip_cat, skip_reason)
        return {
            "success": True,
            "task_id": task.id,
            "score": None,
            "raw_score": None,
            "penalty_score": round(float(task.penalty_score or 0.0), 1),
            "rating": None,
            "score_source": "skipped",
            "score_confidence": None,
            "score_weight": calc_score_weight(task.rounds, task.output_tokens, task.cost),
            "score_meta": meta,
            "usage_tokens": 0,
            "followup_adjustments": [],
            "skipped": True,
            "skip_reason": skip_reason,
        }

    ended_mid = _detect_mid_execution_tail(eval_messages, end_time=task.end_time or "")
    input_text = serialize_task_for_decision(task, eval_messages, ended_mid_execution=ended_mid)
    # 对压缩后的真实外发正文补跑一次敏感检查，消除超长会话前 80KB 耗尽后的尾部盲区
    tail_skip_hit = detect_sensitive_text_reason(input_text)
    if tail_skip_hit:
        skip_cat, skip_reason = tail_skip_hit
        meta = mark_task_skipped(task, skip_reason, skip_cat, db=db, user_id=user_id)
        _commit_scores(db, user_id, task_id, version)
        db.refresh(task)
        logger.info("单条 AI 打分尾部复检跳过: task_id=%s sid=%s cat=%s reason=%s", task.id, (task.short_id or (task.session_id or "")[:8]), skip_cat, skip_reason)
        return {
            "success": True,
            "task_id": task.id,
            "score": None,
            "raw_score": None,
            "penalty_score": round(float(task.penalty_score or 0.0), 1),
            "rating": None,
            "score_source": "skipped",
            "score_confidence": None,
            "score_weight": calc_score_weight(task.rounds, task.output_tokens, task.cost),
            "score_meta": meta,
            "usage_tokens": 0,
            "followup_adjustments": [],
            "skipped": True,
            "skip_reason": skip_reason,
        }
    single_started = time.monotonic()
    uniq_turns = count_unique_user_turns(eval_messages, task.rounds)
    try:
        eval_res = _evaluate_single_session_payload(
            task.rounds,
            task.output_tokens,
            task.cost,
            input_text,
            call_api,
            unique_user_turns=uniq_turns,
            ended_mid_execution=ended_mid,
        )
    except DecisionSafetyBlockedError:
        meta = mark_task_skipped(task, "云端风控拦截", "cloud_safety_block", db=db, user_id=user_id)
        _commit_scores(db, user_id, task_id, version)
        db.refresh(task)
        logger.warning("单条 AI 打分触发云端风控跳过: task_id=%s sid=%s", task.id, (task.short_id or (task.session_id or "")[:8]))
        return {
            "success": True,
            "task_id": task.id,
            "score": None,
            "raw_score": None,
            "penalty_score": round(float(task.penalty_score or 0.0), 1),
            "rating": None,
            "score_source": "skipped",
            "score_confidence": None,
            "score_weight": calc_score_weight(task.rounds, task.output_tokens, task.cost),
            "score_meta": meta,
            "usage_tokens": 0,
            "followup_adjustments": [],
            "skipped": True,
            "skip_reason": "云端风控拦截",
        }
    _persist_base_score(db, user_id, task, eval_res, clear_old_followup_if_not_triggered=check_followup)

    usage_tokens = eval_res["usage_tokens"]
    adjustments: List[Dict[str, Any]] = []
    if check_followup and eval_res["is_followup"] >= FOLLOWUP_TRIGGER_THRESHOLD:
        try:
            adjustments, extra_tokens = _run_task_followup_attribution(db, user_id, task, eval_messages, call_api)
            usage_tokens += extra_tokens
        except DecisionSafetyBlockedError:
            # 阶段 1 主评分已有效，阶段 2 归因触发风控时仅跳过归因而不覆盖主评分
            logger.warning("单条跨会话归因触发云端风控已跳过: task_id=%s sid=%s", task.id, (task.short_id or (task.session_id or "")[:8]))
            adjustments = []

    _commit_scores(db, user_id, task_id, version)
    db.refresh(task)
    meta = parse_score_meta(task.score_meta_json)
    logger.info(
        "单条 AI 打分完成: user_id=%s task_id=%s sid=%s score=%s(%s) comp=%s conf=%s pen=%s tok=%s elapsed_ms=%s",
        user_id,
        task.id,
        (task.short_id or (task.session_id or "")[:8]),
        task.score,
        task.rating,
        (meta.get("metrics") or {}).get("completion_status"),
        task.score_confidence,
        round(float(task.penalty_score or 0.0), 1),
        usage_tokens,
        round((time.monotonic() - single_started) * 1000),
    )

    return {
        "success": True,
        "task_id": task.id,
        "score": task.score,
        "raw_score": task.raw_score,
        "penalty_score": round(float(task.penalty_score or 0.0), 1),
        "rating": task.rating or "中",
        "score_source": "auto",
        "score_confidence": task.score_confidence,
        "score_weight": calc_score_weight(task.rounds, task.output_tokens, task.cost),
        "score_meta": meta,
        "usage_tokens": usage_tokens,
        "followup_adjustments": adjustments,
    }


class BatchScoreManager:
    """
    手动批量 AI 打分后台任务管理器（两阶段多会话打包 + 分级 429 熔断流水线）：
    - 阶段 1：按条数与 Token 上限动态打包多条会话进单次 Decisions API 请求并并发执行，主协调线程顺序落库
    - 阶段 2：对命中 is_followup_fix 的会话分包批量调用跨会话归因，拿到答案后按时间正序串行扣分落库
    - 429 保护：日配额耗尽/全池冷却立即熔断本批保留已完成结果；瞬时 RPM 限流先退避重试，连续多包受限再熔断
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._jobs: Dict[str, Dict[str, Any]] = {}

    def _prune(self):
        if len(self._jobs) <= 40:
            return
        finished = [jid for jid, j in self._jobs.items() if j["status"] != "running"]
        for jid in finished[:-20]:
            self._jobs.pop(jid, None)

    def start_job(
        self,
        user_id: int,
        task_ids: List[int],
        skipped_manual: int = 0,
        skipped_sensitive: int = 0,
        check_followup: bool = True,
        call_fn: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None,
        concurrency: Optional[int] = None,
        sync: bool = False,
        pack_max_tasks: Optional[int] = None,
        pack_max_tokens: Optional[int] = None,
        include_auto: bool = False,
    ) -> Dict[str, Any]:
        job_id = secrets.token_hex(8)
        now_str = datetime.now(CST).isoformat(timespec="seconds")
        workers = max(1, min(16, int(concurrency or config.GEMINI_DECISION_CONCURRENCY)))
        pack_max = max(
            1,
            min(100, int(pack_max_tasks if pack_max_tasks is not None else config.GEMINI_DECISION_PACK_MAX_TASKS)),
        )
        pack_tok_limit = max(
            4000,
            min(220000, int(pack_max_tokens if pack_max_tokens is not None else config.GEMINI_DECISION_PACK_MAX_TOKENS)),
        )
        followup_pack_max = max(
            1,
            min(30, int(config.GEMINI_DECISION_FOLLOWUP_PACK_MAX_TASKS if pack_max > 1 else 1)),
        )
        job: Dict[str, Any] = {
            "job_id": job_id,
            "user_id": user_id,
            "status": "completed" if not task_ids else "running",
            "stage": "done" if not task_ids else "scoring",
            "concurrency": workers,
            "pack_max_tasks": pack_max,
            "api_requests": 0,
            "total": len(task_ids),
            "done": 0,
            "succeeded": 0,
            "failed": 0,
            "skipped_manual": skipped_manual,
            "skipped_sensitive": skipped_sensitive,
            "followup_total": 0,
            "followup_done": 0,
            "penalties_applied": 0,
            "flagged_manual_count": 0,
            "total_input_tokens": 0,
            "estimated_cost_usd": 0.0,
            "current_task_name": "",
            "rate_limited": False,
            "rate_limit_message": None,
            "rate_limit_resume_at": None,
            "errors": [],
            "started_at": now_str,
            "finished_at": now_str if not task_ids else None,
            "_cancel": threading.Event(),
            "_trip": threading.Event(),
            "_fallback_reqs": 0,
        }
        with self._lock:
            self._prune()
            # 同一账号禁止同时启动多个并发批量打分任务，防止重复扣费与跨会话写竞争
            for existing in self._jobs.values():
                if existing["user_id"] == user_id and existing["status"] == "running":
                    raise RuntimeError(existing["job_id"])
            self._jobs[job_id] = job

        if not task_ids:
            return self._snapshot(job)

        logger.info(
            "批量 AI 打分启动: job_id=%s user_id=%s total=%s workers=%s pack_max=%s check_followup=%s",
            job_id, user_id, len(task_ids), workers, pack_max, check_followup,
        )
        request = call_fn or call_decisions_api
        pause_until = 0.0

        def count_attempt() -> int:
            # 只推迟下一次发送，保留协调线程收取在途结果的能力。
            while True:
                with self._lock:
                    if job["_trip"].is_set() or job["_cancel"].is_set():
                        raise _BatchStopped()
                    delay = pause_until - time.monotonic()
                    if delay <= 0:
                        job["api_requests"] += 1
                        return job["api_requests"]
                job["_trip"].wait(delay)

        def call_api(text: str, questions: Dict[str, Any], stats: _PackStats):
            nonlocal pause_until

            def wait_retry(seconds: float):
                if job["_trip"].wait(seconds):
                    raise _BatchStopped()
                count_attempt()
                stats.retries += 1

            def on_channel(ch: str):
                stats.channel = ch
                if ch == "official":
                    with self._lock:
                        job["_fallback_reqs"] += 1

            # 每次发出请求时计数，包括重试、拆包与最终未能落库的请求。
            stats.job_id = job_id
            stats.first_request = count_attempt()
            stats.started = time.monotonic()
            token = _batch_retry_wait.set(wait_retry)
            ch_token = _batch_channel_hook.set(on_channel)
            try:
                response = request(text, questions)
            except DecisionRateLimitError as err:
                with self._lock:
                    if err.is_quota_exhausted:
                        job["_trip"].set()
                    else:
                        pause_until = max(pause_until, time.monotonic() + (err.retry_after or 3.0))
                raise
            finally:
                _batch_channel_hook.reset(ch_token)
                _batch_retry_wait.reset(token)
            used = (response.get("usage") or {}).get("total_input_tokens")
            stats.input_tokens = int(used) if used is not None else None
            with self._lock:
                job["total_input_tokens"] += stats.input_tokens or 0
                job["estimated_cost_usd"] = round(job["total_input_tokens"] * DECISION_INPUT_PRICE_PER_M / 1_000_000.0, 6)
            return response

        order_index = {tid: idx for idx, tid in enumerate(task_ids)}

        def worker():
            db = SessionLocal()
            followup_candidates: List[int] = []
            consecutive_soft_429 = 0

            def queue_followup(tid):
                followup_candidates.append(tid)
                with self._lock:
                    job["followup_total"] = len(followup_candidates)

            def mark_cancelled():
                with self._lock:
                    job["status"] = "cancelled"
                    job["stage"] = "done"
                    job["current_task_name"] = ""
                    if not job["finished_at"]:
                        job["finished_at"] = datetime.now(CST).isoformat(timespec="seconds")
                    done_cnt, total_cnt, req_cnt, fb_cnt = (
                        job["done"], job["total"], job["api_requests"], job["_fallback_reqs"],
                    )
                logger.info(
                    "批量 AI 打分已取消: job_id=%s done=%s/%s api_reqs=%s fallback_reqs=%s",
                    job_id, done_cnt, total_cnt, req_cnt, fb_cnt,
                )

            def mark_rate_limited(rl_err: DecisionRateLimitError):
                job["_trip"].set()
                msg = str(rl_err)
                with self._lock:
                    job["status"] = "rate_limited"
                    job["stage"] = "done"
                    job["rate_limited"] = True
                    job["rate_limit_message"] = msg
                    job["rate_limit_resume_at"] = rl_err.resume_at
                    job["current_task_name"] = ""
                    if not job["finished_at"]:
                        job["finished_at"] = datetime.now(CST).isoformat(timespec="seconds")
                    summary = (
                        job["done"],
                        job["total"],
                        job["succeeded"],
                        job["failed"],
                        job["api_requests"],
                        job["_fallback_reqs"],
                    )
                logger.warning(
                    "批量 AI 打分触发 429 熔断: job_id=%s quota=%s done=%s/%s ok=%s failed=%s api_reqs=%s fallback_reqs=%s msg=%s",
                    job_id,
                    rl_err.is_quota_exhausted,
                    *summary,
                    msg,
                )

            try:
                # 阶段 1：按小批分片加载对话（控内存）-> 贪心打包 -> 线程池并发请求 -> 单线程顺序落库
                chunk_size = min(120, max(16, workers * pack_max * 2))
                pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix=f"d2-{job_id[:6]}")
                stopped = False
                try:
                    for offset in range(0, len(task_ids), chunk_size):
                        if job["_cancel"].is_set():
                            stopped = True
                            mark_cancelled()
                            return
                        if job["_trip"].is_set():
                            stopped = True
                            return

                        chunk_ids = task_ids[offset : offset + chunk_size]
                        rows = (
                            db.query(AITask)
                            .options(undefer(AITask.messages_json))
                            .filter(AITask.user_id == user_id, AITask.id.in_(chunk_ids))
                            .all()
                        )
                        row_map = {r.id: r for r in rows}

                        # 1) 纯只读扫描整批 chunk（无中途 commit），区分本地敏感跳过与待打包打分项
                        local_skips = []
                        ready_items = []
                        for tid in chunk_ids:
                            if job["_cancel"].is_set():
                                break
                            task = row_map.get(tid)
                            if not task:
                                with self._lock:
                                    job["total"] = max(job["done"], job["total"] - 1)
                                continue
                            if task.score_source == "manual":
                                with self._lock:
                                    job["skipped_manual"] += 1
                                    job["done"] += 1
                                continue
                            if task.score_source == "skipped":
                                with self._lock:
                                    job["skipped_sensitive"] += 1
                                    job["done"] += 1
                                continue
                            if task.is_placeholder or (task.status == "running" and (task.total_tokens or 0) == 0):
                                with self._lock:
                                    job["total"] = max(job["done"], job["total"] - 1)
                                continue
                            msgs = _parse_task_messages(task)
                            if (not msgs and not task.questions) or is_empty_continuation_fragment(task, msgs):
                                with self._lock:
                                    job["total"] = max(job["done"], job["total"] - 1)
                                continue

                            orig_snap = _task_score_snapshot(task)
                            title = task.task_name or f"#{tid}"
                            eval_msgs = _enrich_messages_with_continuation(db, user_id, task, msgs)
                            skip_hit = detect_sensitive_skip_reason(task.task_name, task.workspace_path, task.questions, eval_msgs)
                            if not skip_hit:
                                ended_mid = _detect_mid_execution_tail(eval_msgs, end_time=task.end_time or "")
                                input_text = serialize_task_for_decision(task, eval_msgs, ended_mid_execution=ended_mid)
                                skip_hit = detect_sensitive_text_reason(input_text)
                            if skip_hit:
                                local_skips.append((tid, title, skip_hit[0], skip_hit[1], orig_snap))
                                continue
                            if (check_followup and not include_auto and task.score_source == "auto"
                                    and parse_score_meta(task.score_meta_json).get("followup_pending")):
                                queue_followup(tid)
                                with self._lock:
                                    job["done"] += 1
                                    job["succeeded"] += 1
                                continue
                            uniq_turns = count_unique_user_turns(eval_msgs, task.rounds)
                            ready_items.append(
                                (tid, title, task.rounds, task.output_tokens, task.cost, input_text, uniq_turns, ended_mid, orig_snap)
                            )

                        if job["_cancel"].is_set():
                            stopped = True
                            mark_cancelled()
                            return

                        # 2) 先统一提交本地敏感跳过，记录因此被同批解绑的前置任务 ID
                        pre_detached_ids: set = set()
                        for tid, title, skip_cat, skip_reason, orig_snap in local_skips:
                            if job["_cancel"].is_set():
                                stopped = True
                                mark_cancelled()
                                return
                            try:
                                fresh_skip = db.query(AITask).populate_existing().filter(
                                    AITask.id == tid, AITask.user_id == user_id
                                ).first()
                                if not fresh_skip:
                                    continue
                                if fresh_skip.score_source == "manual":
                                    with self._lock:
                                        job["skipped_manual"] += 1
                                    continue
                                cur_snap = _task_score_snapshot(fresh_skip)
                                use_snap = (
                                    cur_snap[:_SCORE_STATE_LEN] + orig_snap[_SCORE_STATE_LEN:]
                                    if tid in pre_detached_ids and cur_snap[_SCORE_STATE_LEN:] == orig_snap[_SCORE_STATE_LEN:]
                                    else orig_snap
                                )
                                mark_task_skipped(fresh_skip, skip_reason, skip_cat, db=db, user_id=user_id)
                                pre_detached_ids.update(_commit_scores(db, user_id, tid, use_snap))
                                with self._lock:
                                    job["skipped_sensitive"] += 1
                            except PermissionError as e:
                                db.rollback()
                                with self._lock:
                                    if isinstance(e, ScoreChangedError):
                                        job["failed"] += 1
                                        if len(job["errors"]) < 10:
                                            job["errors"].append(f"{title}: {e}")
                                        logger.warning("批量 AI 打分冲突: job_id=%s stage=pre_skip task_id=%s err=%s", job_id, tid, e)
                                    else:
                                        job["skipped_manual"] += 1
                            except Exception as e:
                                db.rollback()
                                logger.warning("批量 AI 打分失败: job_id=%s stage=pre_skip task_id=%s err=%s", job_id, tid, e)
                                with self._lock:
                                    job["failed"] += 1
                                    if len(job["errors"]) < 10:
                                        job["errors"].append(f"{title}: {e}")
                            finally:
                                with self._lock:
                                    job["done"] += 1

                        # 3) 构建待并发任务快照：仅在内容段完全未变时同步同批解绑带来的评分态变化
                        pending_snaps: Dict[int, Tuple[Any, ...]] = {item[0]: item[8] for item in ready_items}
                        skip_before_submit: Dict[int, str] = {}
                        if ready_items and pre_detached_ids:
                            check_ids = [item[0] for item in ready_items if item[0] in pre_detached_ids]
                            if check_ids:
                                refreshed = (
                                    db.query(AITask)
                                    .populate_existing()
                                    .filter(AITask.user_id == user_id, AITask.id.in_(check_ids))
                                    .all()
                                )
                                for r_obj in refreshed:
                                    old_snap = pending_snaps[r_obj.id]
                                    new_snap = _task_score_snapshot(r_obj)
                                    if r_obj.score_source in ("manual", "skipped"):
                                        skip_before_submit[r_obj.id] = r_obj.score_source
                                    elif new_snap[_SCORE_STATE_LEN:] == old_snap[_SCORE_STATE_LEN:]:
                                        pending_snaps[r_obj.id] = new_snap[:_SCORE_STATE_LEN] + old_snap[_SCORE_STATE_LEN:]

                        submittable_items: List[Tuple[Any, ...]] = []
                        for item in ready_items:
                            tid = item[0]
                            pre_src = skip_before_submit.get(tid)
                            if pre_src or tid not in pending_snaps:
                                pending_snaps.pop(tid, None)
                                with self._lock:
                                    if pre_src == "manual":
                                        job["skipped_manual"] += 1
                                    elif pre_src == "skipped":
                                        job["skipped_sensitive"] += 1
                                    job["done"] += 1
                                continue
                            submittable_items.append(item)

                        def _refresh_same_chunk_snaps(other_ids: List[int]) -> None:
                            targets = [oid for oid in other_ids if oid in pending_snaps]
                            if not targets:
                                return
                            refreshed = (
                                db.query(AITask)
                                .populate_existing()
                                .filter(AITask.user_id == user_id, AITask.id.in_(targets))
                                .all()
                            )
                            for r_obj in refreshed:
                                old_snap = pending_snaps[r_obj.id]
                                new_snap = _task_score_snapshot(r_obj)
                                if new_snap[0] != "manual" and new_snap[_SCORE_STATE_LEN:] == old_snap[_SCORE_STATE_LEN:]:
                                    pending_snaps[r_obj.id] = new_snap[:_SCORE_STATE_LEN] + old_snap[_SCORE_STATE_LEN:]

                        # 4) 动态分包并以滑动窗口提交线程池（最多同时在途 workers 个包），确保 429 熔断或软退避期间不抢跑多余包
                        packs = _pack_ready_items(submittable_items, max_tasks=pack_max, max_tokens=pack_tok_limit)
                        should_stop = lambda: job["_cancel"].is_set() or job["_trip"].is_set()
                        pack_iter = iter(packs)
                        in_flight: Dict[Any, List[Tuple[Any, ...]]] = {}

                        def _fill_window() -> None:
                            while len(in_flight) < workers and not should_stop():
                                try:
                                    nxt = next(pack_iter)
                                except StopIteration:
                                    break
                                fut = pool.submit(
                                    _evaluate_packed_single_session_batch,
                                    nxt,
                                    call_api,
                                    should_stop,
                                )
                                in_flight[fut] = nxt

                        # 熔断后停止补包与退避重试，继续收齐在途结果再结束任务。
                        trip_reason: Optional[DecisionRateLimitError] = None
                        _fill_window()
                        while in_flight:
                            done_futs, _ = wait(list(in_flight.keys()), return_when=FIRST_COMPLETED)
                            for fut in done_futs:
                                pack = in_flight.pop(fut)
                                if job["_cancel"].is_set():
                                    stopped = True
                                    mark_cancelled()
                                    return

                                pack_label = (
                                    pack[0][1]
                                    if len(pack) == 1
                                    else f"{pack[0][1]} 等 {len(pack)} 条（打包请求）"
                                )
                                with self._lock:
                                    job["current_task_name"] = pack_label

                                try:
                                    res_map, blocked_ids, pack_errors, rl_err = fut.result()
                                except Exception as fut_exc:
                                    db.rollback()
                                    logger.warning("批量 AI 打分包执行异常: job_id=%s stage=scoring size=%s err=%s", job_id, len(pack), fut_exc)
                                    with self._lock:
                                        job["failed"] += len(pack)
                                        job["done"] += len(pack)
                                        if len(job["errors"]) < 10:
                                            job["errors"].append(f"{pack_label}: {fut_exc}")
                                    for it in pack:
                                        pending_snaps.pop(it[0], None)
                                    continue

                                # 先落库所有已经拿到的结果（含二分降级时已成功的部分，避免浪费配额）
                                pack_succeeded = 0
                                unfinished_items: List[Tuple[Any, ...]] = []
                                for it in pack:
                                    tid, title = it[0], it[1]
                                    if tid in pack_errors:
                                        pending_snaps.pop(tid, None)
                                        logger.warning("批量 AI 打分无有效结果: job_id=%s task_id=%s err=%s", job_id, tid, pack_errors[tid])
                                        with self._lock:
                                            job["failed"] += 1
                                            job["done"] += 1
                                            if len(job["errors"]) < 10:
                                                job["errors"].append(f"{title}: {pack_errors[tid]}")
                                        continue
                                    if tid not in res_map and tid not in blocked_ids:
                                        unfinished_items.append(it)
                                        continue
                                    version = pending_snaps.pop(tid, None)
                                    if version is None:
                                        continue
                                    try:
                                        fresh = db.query(AITask).populate_existing().filter(
                                            AITask.id == tid, AITask.user_id == user_id
                                        ).first()
                                        if not fresh:
                                            continue
                                        if fresh.score_source == "manual":
                                            with self._lock:
                                                job["skipped_manual"] += 1
                                            continue
                                        if tid in blocked_ids:
                                            mark_task_skipped(fresh, "云端风控拦截", "cloud_safety_block", db=db, user_id=user_id)
                                            other_ids = _commit_scores(db, user_id, tid, version)
                                            _refresh_same_chunk_snaps(other_ids)
                                            logger.warning("批量 AI 打分触发云端风控跳过: job_id=%s task_id=%s", job_id, tid)
                                            with self._lock:
                                                job["skipped_sensitive"] += 1
                                            continue
                                        eval_res = res_map[tid]
                                        _persist_base_score(
                                            db, user_id, fresh, eval_res, clear_old_followup_if_not_triggered=check_followup
                                        )
                                        other_ids = _commit_scores(db, user_id, tid, version)
                                        _refresh_same_chunk_snaps(other_ids)
                                        if check_followup and eval_res["is_followup"] >= FOLLOWUP_TRIGGER_THRESHOLD:
                                            queue_followup(tid)
                                        pack_succeeded += 1
                                        with self._lock:
                                            job["succeeded"] += 1
                                    except PermissionError as e:
                                        db.rollback()
                                        with self._lock:
                                            if isinstance(e, ScoreChangedError):
                                                job["failed"] += 1
                                                if len(job["errors"]) < 10:
                                                    job["errors"].append(f"{title}: {e}")
                                                logger.warning("批量 AI 打分冲突: job_id=%s stage=scoring task_id=%s err=%s", job_id, tid, e)
                                            else:
                                                job["skipped_manual"] += 1
                                    except Exception as e:
                                        db.rollback()
                                        logger.warning("批量 AI 打分落库失败: job_id=%s stage=scoring task_id=%s err=%s", job_id, tid, e)
                                        with self._lock:
                                            job["failed"] += 1
                                            if len(job["errors"]) < 10:
                                                job["errors"].append(f"{title}: {e}")
                                    finally:
                                        with self._lock:
                                            job["done"] += 1

                                if rl_err is None:
                                    if pack_succeeded > 0 or blocked_ids:
                                        consecutive_soft_429 = 0
                                    continue

                                # 命中 429：区分硬限流（日配额/全池冷却 -> 立即熔断）与软限流（不一下子掐死，连续多包再熔断）
                                if rl_err.is_quota_exhausted:
                                    trip_reason = rl_err
                                    job["_trip"].set()
                                    continue

                                consecutive_soft_429 += 1
                                if consecutive_soft_429 >= _SOFT_429_BATCH_TRIP_THRESHOLD:
                                    trip_reason = trip_reason or rl_err
                                    job["_trip"].set()
                                    continue

                                # 首次包级软 429：记录本包未完成项失败但不掐死后续包，给下游短暂恢复空间
                                if unfinished_items:
                                    for it in unfinished_items:
                                        pending_snaps.pop(it[0], None)
                                    with self._lock:
                                        job["failed"] += len(unfinished_items)
                                        job["done"] += len(unfinished_items)
                                        if len(job["errors"]) < 10:
                                            job["errors"].append(f"{pack_label}: {rl_err}")
                                logger.warning(
                                    "批量 AI 打分遇到瞬时 429（第 %s/%s 次，暂不熔断）: job_id=%s err=%s",
                                    consecutive_soft_429,
                                    _SOFT_429_BATCH_TRIP_THRESHOLD,
                                    job_id,
                                    rl_err,
                                )

                            _fill_window()

                        if trip_reason is not None:
                            mark_rate_limited(trip_reason)
                            return

                        # 释放本批大对象，避免长时间批跑积累 ORM 会话内存
                        db.expire_all()
                finally:
                    pool.shutdown(wait=not stopped, cancel_futures=stopped)

                # 阶段 2：按时间正序分包批量调用跨会话归因，拿到答案后严格按时间正序串行扣分落库
                if check_followup and followup_candidates and not job["_cancel"].is_set() and not job["_trip"].is_set():
                    followup_candidates.sort(key=lambda x: order_index.get(x, 0))
                    with self._lock:
                        job["stage"] = "followup"
                        job["followup_total"] = len(followup_candidates)
                        job["followup_done"] = 0

                    fup_done = 0
                    fup_should_stop = lambda: job["_cancel"].is_set() or job["_trip"].is_set()
                    idx_cursor = 0
                    while idx_cursor < len(followup_candidates):
                        if job["_cancel"].is_set():
                            mark_cancelled()
                            return
                        if job["_trip"].is_set():
                            return

                        # 收集当前阶段 2 批次（同时受条数与 Token 上限约束）
                        ready_fups: List[Dict[str, Any]] = []
                        batch_est_tokens = 0
                        while idx_cursor < len(followup_candidates) and len(ready_fups) < followup_pack_max:
                            if job["_cancel"].is_set():
                                mark_cancelled()
                                return
                            tid = followup_candidates[idx_cursor]
                            task = (
                                db.query(AITask)
                                .options(undefer(AITask.messages_json))
                                .filter(AITask.id == tid, AITask.user_id == user_id)
                                .first()
                            )
                            if (not task or task.score_source != "auto"
                                    or not parse_score_meta(task.score_meta_json).get("followup_pending")):
                                idx_cursor += 1
                                fup_done += 1
                                with self._lock:
                                    job["followup_done"] = fup_done
                                continue
                            msgs = _parse_task_messages(task)
                            eval_msgs = _enrich_messages_with_continuation(db, user_id, task, msgs)
                            ctx, empty_debug = _prepare_followup_attribution_context(db, user_id, task, eval_msgs)
                            if not ctx:
                                # 无候选前置会话：直接写入 debug 并提交，0 API 请求
                                try:
                                    version = _task_score_snapshot(task)
                                    _persist_followup_attribution_result(
                                        db, user_id, task, None, [], 0, None, empty_debug
                                    )
                                    _commit_scores(db, user_id, tid, version)
                                except Exception as e:
                                    db.rollback()
                                    logger.warning("批量跨会话归因(无候选)落库失败: job_id=%s task_id=%s err=%s", job_id, tid, e)
                                    with self._lock:
                                        if len(job["errors"]) < 10:
                                            job["errors"].append(f"[归因] #{tid}: {e}")
                                idx_cursor += 1
                                fup_done += 1
                                with self._lock:
                                    job["followup_done"] = fup_done
                                continue

                            est_tok = int(len(ctx["context_text"]) / 1.6) + _FOLLOWUP_QUESTION_TOKENS
                            if ready_fups and batch_est_tokens + est_tok > pack_tok_limit:
                                break
                            ready_fups.append({
                                "tid": tid,
                                "title": task.task_name or f"#{tid}",
                                "ctx": ctx,
                                "version": _task_score_snapshot(task),
                            })
                            batch_est_tokens += est_tok
                            idx_cursor += 1

                        if not ready_fups:
                            db.expire_all()
                            continue

                        fup_label = (
                            f"跨会话归因 ({fup_done + 1}/{len(followup_candidates)})：{ready_fups[0]['title']}"
                            if len(ready_fups) == 1
                            else f"跨会话归因打包 ({fup_done + 1}-{fup_done + len(ready_fups)}/{len(followup_candidates)})"
                        )
                        with self._lock:
                            job["current_task_name"] = fup_label

                        try:
                            ans_map, blk_ids, fup_errors, rl_err = _evaluate_packed_answers(
                                ready_fups, call_api, fup_should_stop, followup=True
                            )
                        except Exception as e:
                            db.rollback()
                            logger.warning("批量跨会话归因包失败: job_id=%s size=%s err=%s", job_id, len(ready_fups), e)
                            fup_done += len(ready_fups)
                            with self._lock:
                                job["followup_done"] = fup_done
                                if len(job["errors"]) < 10:
                                    job["errors"].append(f"[归因] {fup_label}: {e}")
                            db.expire_all()
                            continue

                        if job["_cancel"].is_set():
                            mark_cancelled()
                            return

                        # 按时间正序逐条应用归因扣分（每条内部重新拉取最新行并单事务提交）
                        fup_applied_ok = 0
                        fup_unfinished_cnt = 0
                        for item in ready_fups:
                            tid = item["tid"]
                            title = item["title"]
                            if tid in blk_ids or tid in fup_errors:
                                reason = fup_errors.get(tid, "云端风控拦截")
                                logger.warning("批量跨会话归因未完成: job_id=%s task_id=%s err=%s", job_id, tid, reason)
                                fup_done += 1
                                with self._lock:
                                    job["followup_done"] = fup_done
                                    if len(job["errors"]) < 10:
                                        job["errors"].append(f"[归因] {title}: {reason}")
                                continue
                            if tid not in ans_map:
                                fup_unfinished_cnt += 1
                                continue
                            sub_answers, extra_tokens, actual_pack_size = ans_map[tid]
                            try:
                                fresh = db.query(AITask).populate_existing().filter(
                                    AITask.id == tid, AITask.user_id == user_id
                                ).first()
                                if not fresh or fresh.score_source == "manual":
                                    continue
                                # 使用发出请求前的快照，避免把旧归因套用到续聊或重评后的会话上。
                                version = item["version"]
                                if _task_score_snapshot(fresh) != version:
                                    raise ScoreChangedError("归因期间会话已变更，已放弃旧结果")
                                fixed_origin_info, adjustments, used_tok, ftype, fdbg = _apply_followup_attribution_answers(
                                    db, user_id, fresh, item["ctx"], sub_answers, extra_tokens
                                )
                                adjs, _ = _persist_followup_attribution_result(
                                    db, user_id, fresh, fixed_origin_info, adjustments, used_tok, ftype, fdbg,
                                    pack_size=actual_pack_size,
                                )
                                if job["_cancel"].is_set():
                                    db.rollback()
                                    mark_cancelled()
                                    return
                                _commit_scores(db, user_id, tid, version)
                                fup_applied_ok += 1
                                with self._lock:
                                    for adj in adjs:
                                        if adj.get("applied"):
                                            job["penalties_applied"] += 1
                                        elif adj.get("origin_score_source") == "manual":
                                            job["flagged_manual_count"] += 1
                            except Exception as e:
                                db.rollback()
                                logger.warning("批量跨会话归因落库失败: job_id=%s task_id=%s err=%s", job_id, tid, e)
                                with self._lock:
                                    if len(job["errors"]) < 10:
                                        job["errors"].append(f"[归因] {title}: {e}")
                            finally:
                                fup_done += 1
                                with self._lock:
                                    job["followup_done"] = fup_done

                        if rl_err is None:
                            if fup_applied_ok > 0 or blk_ids:
                                consecutive_soft_429 = 0
                        else:
                            if rl_err.is_quota_exhausted:
                                mark_rate_limited(rl_err)
                                return
                            consecutive_soft_429 += 1
                            if consecutive_soft_429 >= _SOFT_429_BATCH_TRIP_THRESHOLD:
                                mark_rate_limited(rl_err)
                                return
                            fup_done += fup_unfinished_cnt
                            with self._lock:
                                job["followup_done"] = fup_done
                                if len(job["errors"]) < 10:
                                    job["errors"].append(f"[归因] {fup_label}: {rl_err}")

                        db.expire_all()

                with self._lock:
                    if job["status"] == "running":
                        job["status"] = "completed"
                    job["stage"] = "done"
                    job["current_task_name"] = ""
                    job["finished_at"] = datetime.now(CST).isoformat(timespec="seconds")
                    summary = (
                        job["status"], job["total"], job["succeeded"], job["failed"],
                        job["skipped_sensitive"], job["penalties_applied"], job["api_requests"], job["_fallback_reqs"],
                    )
                logger.info(
                    "批量 AI 打分结束: job_id=%s status=%s total=%s ok=%s failed=%s skipped_sensitive=%s penalties=%s api_reqs=%s fallback_reqs=%s",
                    job_id, *summary,
                )
            except Exception as e:
                logger.exception("批量 AI 打分发生未预期异常: job_id=%s", job_id)
                with self._lock:
                    job["status"] = "failed"
                    job["stage"] = "done"
                    job["current_task_name"] = ""
                    if len(job["errors"]) < 10:
                        job["errors"].append(str(e))
                    job["finished_at"] = datetime.now(CST).isoformat(timespec="seconds")
            finally:
                db.close()

        if sync:
            worker()
            return self._snapshot(job)
        # 开始接口固定返回启动时的快照，避免极快的限流响应抢先改写状态。
        started = self._snapshot(job)
        t = threading.Thread(target=worker, name=f"ai-score-{job_id}", daemon=True)
        t.start()
        return started

    def _snapshot(self, job: Dict[str, Any]) -> Dict[str, Any]:
        return {k: (list(v) if isinstance(v, list) else v) for k, v in job.items() if not k.startswith("_") and k != "user_id"}

    def get_active_job(self, user_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            for job in self._jobs.values():
                if job["user_id"] == user_id and job["status"] == "running":
                    return self._snapshot(job)
            return None

    def get_status(self, user_id: int, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job["user_id"] != user_id:
                return None
            return self._snapshot(job)

    def cancel_job(self, user_id: int, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job["user_id"] != user_id:
                return None
            if job["status"] == "running":
                job["_cancel"].set()
                job["_trip"].set()
                job["status"] = "cancelled"
                job["stage"] = "done"
                job["finished_at"] = datetime.now(CST).isoformat(timespec="seconds")
                logger.info("收到批量 AI 打分中止请求: user_id=%s job_id=%s", user_id, job_id)
            return self._snapshot(job)


batch_manager = BatchScoreManager()

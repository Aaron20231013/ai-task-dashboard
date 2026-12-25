"""
Gemini 主网关（中转）连续 429 后的官方 AI Studio 降级控制模块（纯标准库实现）：
- 按 model 维度线程安全记录主网关连续 HTTP 429 次数与冷却窗口；
- 仅在主网关连续命中 >= GEMINI_FALLBACK_TRIGGER_429_COUNT（默认 3）次 429 时触发降级；
- 支持仅为官方降级请求配置独立 HTTP/HTTPS 代理（GEMINI_FALLBACK_PROXY），不影响中转直连与其他外联；
- 自动识别主备同源同密钥场景，避免无效双打。
"""
from dataclasses import dataclass
import logging
import threading
import time
import urllib.request
from typing import Any, Callable, Dict, Optional, Tuple

from app import config

logger = logging.getLogger("ai_task_dashboard.gemini_fallback")
_same_origin_warned = False

_MAX_HARD_COOLDOWN_SECONDS = 1800.0
_DEFAULT_SOFT_COOLDOWN_SECONDS = 15.0
_MAX_SOFT_COOLDOWN_SECONDS = 60.0
_CONSECUTIVE_429_WINDOW_SECONDS = 120.0


@dataclass
class _ModelFallbackState:
    consecutive_429: int = 0
    cooldown_until: float = 0.0
    last_429_at: float = 0.0


_state_lock = threading.Lock()
_model_states: Dict[str, _ModelFallbackState] = {}
_proxy_opener_lock = threading.Lock()
_proxy_opener_cache: Tuple[str, Optional[urllib.request.OpenerDirector]] = ("", None)


def _norm_model(model: str) -> str:
    return (model or "").strip().removeprefix("models/").lower() or "default"


def normalize_gemini_base(base_url: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    if base.endswith("/decisions"):
        base = base[: -len("/decisions")].rstrip("/")
    if base.endswith("/v1beta"):
        base = base[: -len("/v1beta")].rstrip("/")
    return base


def decisions_url(base_url: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    if base.endswith("/decisions"):
        return base
    if base.endswith("/v1beta"):
        return f"{base}/decisions"
    return f"{base}/v1beta/decisions"


def generate_content_url(base_url: str, model: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    if base.endswith("/decisions"):
        base = base[: -len("/decisions")].rstrip("/")
    clean_model = (model or "").strip().removeprefix("models/")
    if base.endswith("/v1beta"):
        return f"{base}/models/{clean_model}:generateContent"
    return f"{base}/v1beta/models/{clean_model}:generateContent"


def fallback_configured() -> bool:
    """是否配置了与主网关不同源或不同密钥的官方备用接口"""
    global _same_origin_warned
    fb_base = (config.GEMINI_FALLBACK_API_BASE_URL or "").strip()
    fb_key = (config.GEMINI_FALLBACK_API_KEY or "").strip()
    if not fb_base or not fb_key:
        return False
    primary_base = normalize_gemini_base(config.GEMINI_API_BASE_URL)
    primary_key = (config.GEMINI_API_KEY or "").strip()
    if normalize_gemini_base(fb_base) == primary_base and fb_key == primary_key:
        if not _same_origin_warned:
            _same_origin_warned = True
            logger.warning("GEMINI_FALLBACK 配置与主网关同源且密钥相同，已自动忽略避免重复请求")
        return False
    return True


def voice_fallback_enabled() -> bool:
    """两段式语音输入是否允许在主网关连续 429 时降级至官方接口（默认关闭）"""
    return bool(config.GEMINI_VOICE_FALLBACK_ENABLED and fallback_configured())


def trigger_429_threshold() -> int:
    return max(1, int(getattr(config, "GEMINI_FALLBACK_TRIGGER_429_COUNT", 3) or 3))


def reset_fallback_state() -> None:
    """清空所有模型的连续 429 计数与冷却状态（用于单测隔离）"""
    global _proxy_opener_cache, _same_origin_warned
    with _state_lock:
        _model_states.clear()
    with _proxy_opener_lock:
        _proxy_opener_cache = ("", None)
    _same_origin_warned = False


def is_primary_in_cooldown(model: str, now: Optional[float] = None) -> bool:
    """检查指定模型的主网关是否处于 429 冷却窗口内；冷却到期时自动清零恢复试探主网关"""
    if not fallback_configured():
        return False
    key = _norm_model(model)
    ts = time.monotonic() if now is None else float(now)
    expired = False
    with _state_lock:
        st = _model_states.get(key)
        if st is None or st.cooldown_until <= 0:
            return False
        if ts < st.cooldown_until:
            return True
        st.cooldown_until = 0.0
        st.consecutive_429 = 0
        st.last_429_at = 0.0
        expired = True
    if expired:
        logger.info("主网关 429 冷却期已结束，恢复优先试探主网关: model=%s", key)
    return False


def record_primary_success(model: str) -> None:
    """主网关请求成功，立即清零该模型的连续 429 计数与冷却状态"""
    key = _norm_model(model)
    prev_429 = 0
    with _state_lock:
        st = _model_states.get(key)
        if st is not None:
            prev_429 = st.consecutive_429
            st.consecutive_429 = 0
            st.cooldown_until = 0.0
            st.last_429_at = 0.0
    if prev_429 > 0:
        logger.info("主网关请求恢复成功，清零连续 429 计数: model=%s prev_429=%s", key, prev_429)


def record_primary_429(
    model: str,
    *,
    is_quota_exhausted: bool = False,
    retry_after: Optional[float] = None,
    resume_delta: Optional[float] = None,
    now: Optional[float] = None,
) -> Tuple[int, int, bool, float]:
    """
    记录指定模型主网关命中一次 HTTP 429。
    返回 (当前连续 429 次数, 降级阈值, 是否已达到降级条件, 激活的主网关冷却秒数)。
    """
    key = _norm_model(model)
    threshold = trigger_429_threshold()
    base_cooldown = max(0.0, float(getattr(config, "GEMINI_FALLBACK_COOLDOWN_SECONDS", 300) or 0))
    stale_window = max(_CONSECUTIVE_429_WINDOW_SECONDS, base_cooldown)
    ts = time.monotonic() if now is None else float(now)

    reset_reason = ""
    reset_prev = 0
    reset_idle = 0.0
    with _state_lock:
        st = _model_states.get(key)
        if st is None:
            st = _ModelFallbackState()
            _model_states[key] = st
        # 若此前冷却已过期，或距上次 429 已超过连续判定窗口，先复位再从 1 计起，避免历史偶发 429 跨时段叠加误降级
        if st.cooldown_until > 0 and ts >= st.cooldown_until:
            reset_reason = "cooldown_expired"
            reset_prev = st.consecutive_429
            st.cooldown_until = 0.0
            st.consecutive_429 = 0
            st.last_429_at = 0.0
        elif st.last_429_at > 0 and (ts - st.last_429_at) > stale_window:
            reset_reason = "window_expired"
            reset_prev = st.consecutive_429
            reset_idle = ts - st.last_429_at
            st.consecutive_429 = 0
            st.last_429_at = 0.0
        st.consecutive_429 += 1
        st.last_429_at = ts
        consec = st.consecutive_429
        if consec < threshold:
            res = (consec, threshold, False, 0.0)
        else:
            cooldown_sec = 0.0
            if base_cooldown > 0:
                if is_quota_exhausted:
                    cooldown_sec = base_cooldown
                    if resume_delta is not None and resume_delta > 0:
                        max_hard = max(base_cooldown, _MAX_HARD_COOLDOWN_SECONDS)
                        cooldown_sec = max(base_cooldown, min(float(resume_delta), max_hard))
                else:
                    soft_base = float(retry_after) if (retry_after is not None and retry_after > 0) else _DEFAULT_SOFT_COOLDOWN_SECONDS
                    cooldown_sec = min(max(soft_base, 5.0), min(base_cooldown, _MAX_SOFT_COOLDOWN_SECONDS))
                st.cooldown_until = max(st.cooldown_until, ts + cooldown_sec)
            else:
                # 显式关闭冷却窗口时，本次降级后归零，下次请求继续从头按连续阈值试探主网关
                st.consecutive_429 = 0
                st.last_429_at = 0.0
            res = (consec, threshold, True, cooldown_sec)

    if reset_reason == "cooldown_expired":
        logger.info("主网关 429 冷却期已结束，重新开始连续 429 计数: model=%s prev_429=%s", key, reset_prev)
    elif reset_reason == "window_expired":
        logger.info(
            "主网关历史 429 计数已过连续窗口，重新计起: model=%s prev_429=%s idle_sec=%.0f",
            key, reset_prev, reset_idle,
        )
    return res


def _normalize_proxy_url(proxy_url: str) -> str:
    raw = (proxy_url or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        return f"http://{raw}"
    return raw


def _get_proxy_opener(proxy_url: str) -> urllib.request.OpenerDirector:
    global _proxy_opener_cache
    norm_url = _normalize_proxy_url(proxy_url)
    with _proxy_opener_lock:
        cached_url, cached_opener = _proxy_opener_cache
        if cached_url == norm_url and cached_opener is not None:
            return cached_opener
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": norm_url, "https": norm_url})
        )
        _proxy_opener_cache = (norm_url, opener)
        return opener


def open_url(
    req: urllib.request.Request,
    *,
    timeout: float,
    use_fallback_proxy: bool = False,
    urlopen_fn: Optional[Callable[..., Any]] = None,
):
    """
    发出 HTTP 请求：
    - 主网关或未配置 GEMINI_FALLBACK_PROXY 时，直接调用 urlopen_fn（默认 urllib.request.urlopen），保持测试 patch 兼容；
    - 官方降级且配置了 GEMINI_FALLBACK_PROXY 时，仅对该请求使用独立 ProxyHandler opener。
    """
    proxy_url = (config.GEMINI_FALLBACK_PROXY or "").strip() if use_fallback_proxy else ""
    if proxy_url:
        return _get_proxy_opener(proxy_url).open(req, timeout=timeout)
    opener = urlopen_fn or urllib.request.urlopen
    return opener(req, timeout=timeout)

import base64
import binascii
from collections import deque
from contextlib import contextmanager
import http.client
import json
import logging
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Deque, Dict, List, Optional

from app import config
from app import gemini_fallback
from app import logging_setup
from app import scorer

logger = logging.getLogger("ai_task_dashboard.voice")

MAX_AUDIO_BYTES = 15 * 1024 * 1024
MAX_AUDIO_BODY_BYTES = 22 * 1024 * 1024
MAX_VOICE_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_DRAFT_CHARS = 8000
MAX_CORRECTION_ITEMS = 12
MAX_CORRECTION_CHARS = 2000
MAX_CONTEXT_MESSAGES = 6
MAX_CONTEXT_USER_CHARS = 600
MAX_CONTEXT_ASSISTANT_CHARS = 1000
MAX_CONTEXT_TOTAL_CHARS = 4000
_RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}
_VOICE_MAX_CONCURRENCY = 4
_VOICE_USER_WINDOW_SEC = 60.0
_VOICE_USER_MAX_REQ = 30
_voice_sem = threading.BoundedSemaphore(_VOICE_MAX_CONCURRENCY)
_voice_rate_lock = threading.Lock()
_voice_user_hits: Dict[int, Deque[float]] = {}

_AUDIO_MIME_ALIASES = {
    "audio/webm": "audio/webm",
    "audio/mp4": "audio/mp4",
    "audio/m4a": "audio/mp4",
    "audio/x-m4a": "audio/mp4",
    "audio/ogg": "audio/ogg",
    "audio/wav": "audio/wav",
    "audio/x-wav": "audio/wav",
    "audio/mpeg": "audio/mp3",
    "audio/mp3": "audio/mp3",
    "audio/aac": "audio/aac",
    "audio/flac": "audio/flac",
}

_DRAFT_SYSTEM_PROMPT = (
    "你是高精度语音转写引擎，负责将用户的中英文混合语音逐字准确转写为纯文本。"
    "保持原意与英文专有名词/模型名/命令行参数（如 Neon、Helium、Hydrogen、Carbon、"
    "xhigh、high、medium、low、compact、goal、codex、claude、grok、antigravity 等）准确写法，"
    "不要回答语音里的问题，不要添加解释、标题或引号。"
)

_REFINE_WITH_CORRECTIONS_PROMPT = (
    "你是 AI 编程助手的语音提示词定稿器。"
    "用户先口述了一段灰色草稿，然后给出了口头纠正（可能有多条，后面的纠正优先级高于前面）。"
    "请严格依据纠正内容修改草稿，去除纯口头禅（如嗯、呃、那个、就是说）并整理标点，"
    "保留所有技术术语、模型名、推理档位、路径与代码标识符原貌。"
    "若提供了「最近对话参考」，它仅用于核对文件名、参数、报错信息、方案编号与指代消解；"
    "绝不要把历史对话里的旧要求重新混入输出，也不要回答历史问题。"
    "只输出最终确认后的本轮提示词正文，不要任何解释、前缀、Markdown 围栏或引号。"
)

_REFINE_POLISH_ONLY_PROMPT = (
    "你是 AI 编程助手的语音提示词定稿器。"
    "用户刚刚确认了以下语音转写草稿，没有额外口头纠正。"
    "请仅做轻度清理：去掉纯口头禅（如嗯、呃、那个、然后呢）、修正明显标点与同音误写/常见英文术语大小写，"
    "绝不增删需求、不改变原意、不扩写。"
    "若提供了「最近对话参考」，它仅用于核对文件名、参数、报错信息、方案编号与指代消解；"
    "绝不要把历史对话里的旧要求重新混入输出，也不要回答历史问题。"
    "只输出最终确认后的本轮提示词正文，不要任何解释、前缀、Markdown 围栏或引号。"
)


class VoiceError(RuntimeError):
    """语音接口通用错误基类"""


class VoiceConfigError(VoiceError):
    """服务端未配置 Gemini 网关或密钥"""


class VoiceValidationError(VoiceError):
    """前端传入的音频或文本参数不合法"""


class VoiceUpstreamError(VoiceError):
    """上游 Gemini 接口调用失败"""


class VoiceRateLimitError(VoiceError):
    """语音请求过于频繁或服务端并发已满"""


@contextmanager
def voice_slot(user_id: int):
    """限制单用户调用频率与全局并发数，避免长时间阻塞线程池或刷爆网关额度"""
    now = time.monotonic()
    cutoff = now - _VOICE_USER_WINDOW_SEC
    with _voice_rate_lock:
        if len(_voice_user_hits) > 256:
            stale_uids = [uid for uid, hits in _voice_user_hits.items() if not hits or hits[-1] <= cutoff]
            for uid in stale_uids:
                _voice_user_hits.pop(uid, None)
        dq = _voice_user_hits.get(user_id)
        if dq is not None:
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if not dq:
                _voice_user_hits.pop(user_id, None)
            elif len(dq) >= _VOICE_USER_MAX_REQ:
                logger.warning("语音请求触发单用户频控: user_id=%s limit=%s/%ss", user_id, _VOICE_USER_MAX_REQ, int(_VOICE_USER_WINDOW_SEC))
                raise VoiceRateLimitError("语音请求过于频繁，请稍后再试")
    acquired = _voice_sem.acquire(timeout=2.0)
    if not acquired:
        logger.warning("语音请求触发全局并发上限: user_id=%s max_concurrency=%s", user_id, _VOICE_MAX_CONCURRENCY)
        raise VoiceRateLimitError("当前语音识别并发繁忙，请稍后再试")
    try:
        now_acquired = time.monotonic()
        cutoff_acquired = now_acquired - _VOICE_USER_WINDOW_SEC
        with _voice_rate_lock:
            dq = _voice_user_hits.setdefault(user_id, deque())
            while dq and dq[0] <= cutoff_acquired:
                dq.popleft()
            if len(dq) >= _VOICE_USER_MAX_REQ:
                logger.warning("语音请求触发单用户频控: user_id=%s limit=%s/%ss", user_id, _VOICE_USER_MAX_REQ, int(_VOICE_USER_WINDOW_SEC))
                raise VoiceRateLimitError("语音请求过于频繁，请稍后再试")
            dq.append(now_acquired)
        yield
    finally:
        _voice_sem.release()


def reset_voice_limiter() -> None:
    with _voice_rate_lock:
        _voice_user_hits.clear()


def voice_enabled() -> bool:
    return bool(config.GEMINI_API_BASE_URL and config.GEMINI_API_KEY)


def normalize_audio_mime(mime_type: str) -> str:
    raw = (mime_type or "").split(";", 1)[0].strip().lower()
    canonical = _AUDIO_MIME_ALIASES.get(raw)
    if not canonical:
        raise VoiceValidationError(f"不支持的音频格式：{mime_type or '未知'}")
    return canonical


def decode_audio_payload(audio_base64: str, mime_type: str) -> tuple[bytes, str]:
    canonical_mime = normalize_audio_mime(mime_type)
    raw_b64 = (audio_base64 or "").strip()
    if "," in raw_b64 and raw_b64.startswith("data:"):
        raw_b64 = raw_b64.split(",", 1)[1].strip()
    if not raw_b64:
        raise VoiceValidationError("音频数据为空")
    # 预先按长度上限拦截超大 Base64，避免无谓解码占内存
    if len(raw_b64) > (MAX_AUDIO_BYTES * 4 // 3) + 1024:
        raise VoiceValidationError("录音文件过大（上限 15 MB）")
    try:
        audio_bytes = base64.b64decode(raw_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise VoiceValidationError("音频 Base64 编码无效") from exc
    if not audio_bytes:
        raise VoiceValidationError("音频内容为空")
    if len(audio_bytes) > MAX_AUDIO_BYTES:
        raise VoiceValidationError("录音文件过大（上限 15 MB）")
    return audio_bytes, canonical_mime


def _extract_candidate_text(data: Dict[str, Any]) -> str:
    candidates = data.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        block_reason = ((data.get("promptFeedback") or {}).get("blockReason") or "").strip()
        if block_reason:
            logger.warning("语音请求被上游安全拦截: block_reason=%s", block_reason)
            raise VoiceUpstreamError(f"语音请求被上游拦截 ({block_reason})")
        logger.warning("语音上游未返回 candidates")
        raise VoiceUpstreamError("上游未返回有效识别结果")
    content = (candidates[0] or {}).get("content") or {}
    parts = content.get("parts") or []
    # Gemini thinking 模型（如 gemini-helium + thinkingLevel=low）可能返回 {"thought": true, "text": "..."} 思考段，必须剔除
    chunks = [
        str(p.get("text"))
        for p in parts
        if isinstance(p, dict) and not p.get("thought") and p.get("text") is not None
    ]
    text = "".join(chunks).strip()
    if not text and any(isinstance(p, dict) and p.get("thought") for p in parts):
        logger.warning("语音上游仅返回思考过程未输出最终正文")
        raise VoiceUpstreamError("上游仅返回思考过程未输出最终正文，请重试")
    return text


def call_generate_content(
    model: str,
    contents: List[Dict[str, Any]],
    *,
    system_instruction: Optional[str] = None,
    generation_config: Optional[Dict[str, Any]] = None,
    max_retries: int = 1,
) -> Dict[str, Any]:
    if not voice_enabled():
        raise VoiceConfigError("未配置 GEMINI_API_BASE_URL 或 GEMINI_API_KEY，无法使用语音输入")

    clean_model = (model or "").strip().removeprefix("models/")
    primary_url = gemini_fallback.generate_content_url(config.GEMINI_API_BASE_URL, clean_model)
    primary_key = config.GEMINI_API_KEY
    use_fallback_feature = gemini_fallback.voice_fallback_enabled()
    fallback_url = (
        gemini_fallback.generate_content_url(config.GEMINI_FALLBACK_API_BASE_URL, clean_model)
        if use_fallback_feature
        else ""
    )
    fallback_key = config.GEMINI_FALLBACK_API_KEY if use_fallback_feature else ""

    body: Dict[str, Any] = {"contents": contents}
    if system_instruction:
        body["systemInstruction"] = {"parts": [{"text": system_instruction}]}
    if generation_config:
        body["generationConfig"] = generation_config
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")

    last_err: Optional[Exception] = None
    retries = max(0, int(max_retries))
    retryable_hits = 0
    primary_429_attempts = 0
    using_fallback = False
    if use_fallback_feature and gemini_fallback.is_primary_in_cooldown(clean_model):
        using_fallback = True
        logger.info(
            "语音主网关处于 429 冷却期，本次直接使用官方备用接口: fallback=official model=%s proxy=%s",
            clean_model,
            bool(config.GEMINI_FALLBACK_PROXY),
        )

    while True:
        if use_fallback_feature and not using_fallback and gemini_fallback.is_primary_in_cooldown(clean_model):
            using_fallback = True
            retryable_hits = 0
            logger.info(
                "语音等待期间主网关已进入冷却，改走官方备用接口: fallback=official model=%s proxy=%s",
                clean_model,
                bool(config.GEMINI_FALLBACK_PROXY),
            )

        target_url = fallback_url if using_fallback else primary_url
        target_key = fallback_key if using_fallback else primary_key
        channel_tag = "fallback=official" if using_fallback else "channel=primary"
        proxy_used = bool(using_fallback and config.GEMINI_FALLBACK_PROXY)
        attempt_started = time.monotonic()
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
                timeout=config.GEMINI_VOICE_TIMEOUT,
                use_fallback_proxy=using_fallback,
                urlopen_fn=urllib.request.urlopen,
            ) as resp:
                raw = resp.read(MAX_VOICE_RESPONSE_BYTES).decode("utf-8", "ignore")
            attempt_ms = round((time.monotonic() - attempt_started) * 1000)
            data = json.loads(raw)
            if use_fallback_feature and not using_fallback:
                gemini_fallback.record_primary_success(clean_model)
            if not isinstance(data, dict):
                logger.warning("语音上游响应格式异常(%s proxy=%s elapsed_ms=%s): model=%s", channel_tag, proxy_used, attempt_ms, clean_model)
                raise VoiceUpstreamError("上游响应格式异常")
            if isinstance(data.get("error"), dict):
                msg = logging_setup.redact_log_text(str(data["error"].get("message") or "上游返回错误"))[:200]
                logger.warning("语音上游业务返回错误(%s proxy=%s elapsed_ms=%s): model=%s msg=%s", channel_tag, proxy_used, attempt_ms, clean_model, msg)
                raise VoiceUpstreamError(f"语音服务调用失败：{msg}")
            if using_fallback:
                logger.info(
                    "语音官方备用接口调用成功: fallback=official model=%s proxy=%s elapsed_ms=%s",
                    clean_model,
                    proxy_used,
                    attempt_ms,
                )
            return data
        except VoiceUpstreamError:
            raise
        except urllib.error.HTTPError as exc:
            attempt_ms = round((time.monotonic() - attempt_started) * 1000)
            err_body = ""
            try:
                err_body = logging_setup.redact_log_text(exc.read(4096).decode("utf-8", "ignore"))
            except Exception:
                pass
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            prefix = "语音官方备用服务" if using_fallback else "语音服务"
            last_err = VoiceUpstreamError(f"{prefix} HTTP {exc.code}: {err_body[:200] or exc.reason}")
            if exc.code == 429 and use_fallback_feature and not using_fallback:
                primary_429_attempts += 1
                is_quota, retry_after, resume_at, _ = scorer._classify_rate_limit_error(
                    err_body, getattr(exc, "headers", None)
                )
                consec, threshold, should_fallback, cooldown_sec = gemini_fallback.record_primary_429(
                    clean_model,
                    is_quota_exhausted=is_quota,
                    retry_after=retry_after,
                    resume_delta=scorer._seconds_until_iso(resume_at),
                )
                if should_fallback:
                    logger.warning(
                        "语音主网关连续 429 达到 %s/%s 次，自动降级至官方备用接口重试（冷却 %.0fs）: "
                        "fallback=official model=%s proxy=%s elapsed_ms=%s body=%s",
                        consec, threshold, cooldown_sec, clean_model,
                        bool(config.GEMINI_FALLBACK_PROXY), attempt_ms, err_body[:240],
                    )
                    using_fallback = True
                    retryable_hits = 0
                    continue
                if retries > 0 and primary_429_attempts < threshold:
                    logger.warning(
                        "语音主网关 HTTP 429（连续 %s/%s 次，elapsed_ms=%s），继续试探主网关: model=%s body=%s",
                        consec, threshold, attempt_ms, clean_model, err_body[:240],
                    )
                    time.sleep(0.5)
                    continue
                raise last_err from exc
            logger.warning(
                "语音上游 HTTP 错误(%s proxy=%s elapsed_ms=%s voice_fallback=%s): model=%s status=%s attempt=%s/%s body=%s",
                channel_tag, proxy_used, attempt_ms, use_fallback_feature,
                clean_model, exc.code, retryable_hits + 1, retries + 1, err_body[:240],
            )
            if exc.code not in _RETRYABLE_HTTP_CODES or retryable_hits >= retries:
                raise last_err from exc
            time.sleep(0.6 * (2 ** retryable_hits))
            retryable_hits += 1
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, json.JSONDecodeError) as exc:
            attempt_ms = round((time.monotonic() - attempt_started) * 1000)
            prefix = "语音官方备用服务" if using_fallback else "语音服务"
            last_err = VoiceUpstreamError(f"{prefix}网络或解析异常：{type(exc).__name__}")
            logger.warning(
                "语音上游调用异常(%s proxy=%s elapsed_ms=%s voice_fallback=%s): model=%s err=%s attempt=%s/%s",
                channel_tag, proxy_used, attempt_ms, use_fallback_feature,
                clean_model, type(exc).__name__, retryable_hits + 1, retries + 1,
            )
            if retryable_hits >= retries:
                raise last_err from exc
            time.sleep(0.6 * (2 ** retryable_hits))
            retryable_hits += 1
    raise last_err or VoiceUpstreamError("语音服务调用失败")


def transcribe_audio_draft(
    audio_base64: str,
    mime_type: str,
    context_hint: str = "",
    call_fn=None,
) -> Dict[str, str]:
    raw_b64 = (audio_base64 or "").strip()
    if "," in raw_b64 and raw_b64.startswith("data:"):
        raw_b64 = raw_b64.split(",", 1)[1].strip()
    audio_bytes, canonical_mime = decode_audio_payload(raw_b64, mime_type)
    audio_len = len(audio_bytes)
    # 若入参已是不含空白的规范 Base64，直接复用避免大音频二次编码占双倍内存
    if raw_b64.isascii() and not any(ch.isspace() for ch in raw_b64):
        encoded = raw_b64
    else:
        encoded = base64.b64encode(audio_bytes).decode("ascii")
    del audio_bytes
    prompt = f"{_DRAFT_SYSTEM_PROMPT}\n请逐字转写这段语音，不要回答内容。"
    hint = (context_hint or "").strip()
    if hint:
        prompt += f"\n可能出现的上下文术语参考：{hint[:400]}"
    model = config.GEMINI_VOICE_TRANSCRIBE_MODEL
    invoker = call_fn or call_generate_content
    # gemini-transcribe-1 不支持 systemInstruction (Developer instruction)，统一拼入 user text part
    data = invoker(
        model,
        [
            {
                "role": "user",
                "parts": [
                    {"text": prompt},
                    {"inlineData": {"mimeType": canonical_mime, "data": encoded}},
                ],
            }
        ],
        generation_config={"temperature": 0.0},
    )
    text = _extract_candidate_text(data)
    logger.info(
        "语音转写完成: model=%s mime=%s bytes=%d chars=%d",
        model, canonical_mime, audio_len, len(text),
    )
    return {"text": text, "model": str(data.get("modelVersion") or model)}


def build_recent_conversation_context(task: Any) -> tuple[str, bool, str]:
    """
    提取会话最近 3 轮（最多 6 条有效 user/assistant 消息）作为定稿参照上下文。
    复用 scorer 的敏感预判与脱敏规则，返回 (上下文文本, 是否可用, 跳过原因)。
    """
    raw_messages: List[Dict[str, Any]] = []
    if getattr(task, "messages_json", None):
        try:
            parsed = json.loads(task.messages_json)
            if isinstance(parsed, list):
                raw_messages = [m for m in parsed if isinstance(m, dict)]
        except (TypeError, ValueError):
            raw_messages = []

    if not raw_messages:
        return "", False, ""

    sensitive = scorer.detect_sensitive_skip_reason(
        task_name=getattr(task, "task_name", None),
        workspace_path=getattr(task, "workspace_path", None),
        questions=getattr(task, "questions", None),
        messages=raw_messages,
    )
    if sensitive:
        return "", False, sensitive[1]

    picked: List[str] = []
    raw_picked: List[str] = []
    for m in reversed(raw_messages):
        role = str(m.get("role") or "").lower()
        if role not in ("user", "assistant"):
            continue
        content = str(m.get("content") or "").strip()
        if not content or (role == "assistant" and scorer._is_tool_only_content(content)):
            continue
        raw_picked.append(content)
        sanitized = scorer.sanitize_text(content)
        limit = MAX_CONTEXT_USER_CHARS if role == "user" else MAX_CONTEXT_ASSISTANT_CHARS
        clipped = scorer._clip_head_tail(sanitized, limit)
        if not clipped:
            continue
        label = "用户" if role == "user" else "助手"
        picked.append(f"{label}：{clipped}")
        if len(picked) >= MAX_CONTEXT_MESSAGES:
            break

    if not picked:
        return "", False, ""

    # 超长会话可能超出 detect_sensitive_skip_reason 的前 80KB 扫描预算，对实际抽出的最后 3 轮原文强制二次复检
    tail_hit = scorer.detect_sensitive_text_reason("\n".join(raw_picked))
    if tail_hit:
        return "", False, tail_hit[1]

    picked.reverse()
    out_blocks: List[str] = []
    used = 0
    for block in reversed(picked):
        cost = len(block) + (2 if out_blocks else 0)
        if out_blocks and used + cost > MAX_CONTEXT_TOTAL_CHARS:
            break
        if len(block) > MAX_CONTEXT_TOTAL_CHARS:
            block = scorer._clip_head_tail(block, MAX_CONTEXT_TOTAL_CHARS)
            cost = len(block)
        out_blocks.append(block)
        used += cost
    out_blocks.reverse()
    joined = "\n\n".join(out_blocks)
    joined_hit = scorer.detect_sensitive_text_reason(joined)
    if joined_hit:
        return "", False, joined_hit[1]
    return joined, bool(out_blocks), ""


def refine_voice_prompt(
    draft_text: str,
    corrections: Optional[List[str]] = None,
    base_prompt: str = "",
    conversation_context: str = "",
    context_used: bool = False,
    context_skipped_reason: str = "",
    call_fn=None,
) -> Dict[str, Any]:
    draft = (draft_text or "").strip()
    if not draft:
        raise VoiceValidationError("草稿内容为空，无法确认定稿")
    if len(draft) > MAX_DRAFT_CHARS:
        raise VoiceValidationError(f"草稿长度超出上限（{MAX_DRAFT_CHARS} 字）")

    clean_corrections = [
        str(c).strip()[:MAX_CORRECTION_CHARS]
        for c in (corrections or [])
        if str(c or "").strip()
    ][:MAX_CORRECTION_ITEMS]

    sections: List[str] = []
    ctx = (conversation_context or "").strip()
    if ctx:
        sections.append(
            "最近对话参考（仅用于核对术语、文件名、参数、方案编号与指代消解，切勿混入旧需求）：\n"
            f"{ctx}"
        )

    if clean_corrections:
        corr_lines = "\n".join(f"{i + 1}. {c}" for i, c in enumerate(clean_corrections))
        sections.append(f"原草稿：\n{draft}\n\n口头纠正（按时间顺序，后者优先）：\n{corr_lines}")
        sys_prompt = _REFINE_WITH_CORRECTIONS_PROMPT
    else:
        sections.append(f"待定稿草稿：\n{draft}")
        sys_prompt = _REFINE_POLISH_ONLY_PROMPT

    base_ctx = scorer.sanitize_text((base_prompt or "").strip())
    if base_ctx and not scorer.detect_sensitive_text_reason(base_ctx):
        sections.append(
            f"（背景：正式输入框中此前已有如下文本，本条结果将追加其后，无需重复输出此前文本）\n{base_ctx[-600:]}"
        )

    user_text = "\n\n".join(sections)
    model = config.GEMINI_VOICE_REFINE_MODEL
    thinking_level = config.GEMINI_VOICE_REFINE_THINKING_LEVEL
    gen_cfg: Dict[str, Any] = {"temperature": 0.1}
    if thinking_level and thinking_level != "off":
        gen_cfg["thinkingConfig"] = {"thinkingLevel": thinking_level}

    invoker = call_fn or call_generate_content
    data = invoker(
        model,
        [{"role": "user", "parts": [{"text": user_text}]}],
        system_instruction=sys_prompt,
        generation_config=gen_cfg,
    )
    text = _extract_candidate_text(data)
    logger.info(
        "语音提示词定稿完成: model=%s thinking=%s corrections=%d ctx_used=%s ctx_chars=%d draft_chars=%d final_chars=%d",
        model, thinking_level, len(clean_corrections), bool(ctx or context_used), len(ctx), len(draft), len(text),
    )
    return {
        "text": text,
        "model": str(data.get("modelVersion") or model),
        "context_used": bool(ctx or context_used),
        "context_skipped_reason": context_skipped_reason or None,
    }

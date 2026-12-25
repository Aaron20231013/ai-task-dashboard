import asyncio
import logging
import re
from datetime import date
from html import escape
from pathlib import Path
from typing import Literal, Optional
from fastapi import FastAPI, APIRouter, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect, status
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.database import init_db, get_db, SessionLocal
from app.config import ALLOW_REGISTER, APP_VERSION, ENABLE_DOCS, SECRET_PATH, SHARE_TOKEN_HOURS
from app.auth import (
    authenticate,
    client_ip_from_request,
    current_token,
    current_user,
    hash_password,
    issue_token,
    login_limiter,
    resolve_token,
)
from app.models import AuthToken, User
from app.schemas import (
    AuthRequest, AuthResponse, MeResponse,
    BatchReportRequest, BatchReportResponse,
    CancelPlaceholderRequest, CancelPlaceholderResponse,
    TaskListResponse, TaskDetailResponse,
    TaskReviewRequest, TaskShareRequest, TaskShareResponse, SharedTaskResponse,
    StatsSummaryResponse, StatsTrendResponse, MetaResponse, ReportResponse, InsightsResponse,
    AIScoreBatchRequest, AIScorePreviewResponse, AIScoreSingleResponse,
    AIScoreBatchStartResponse, AIScoreBatchStatusResponse,
    RemoteDevicesResponse, RemoteContinueRequest, RemoteNewRunRequest,
    RemoteRunResponse, RemoteRunListResponse,
    VoiceDraftRequest, VoiceConfirmRequest, VoiceTextResponse,
)
from app import config
from app import crud
from app import gemini_fallback
from app import logging_setup
from app import notifier
from app import scorer
from app import voice
from app.logging_setup import setup_logging
from app.remote import remote_hub, build_desktop_handoff_prompt

# 初始化服务端轮转日志（落盘至 <数据目录>/logs/app.log，默认 10MB × 5 份，自动脱敏）
_log_file = setup_logging()
logger = logging.getLogger("ai_task_dashboard.main")

# 初始化数据库表结构
init_db()
_fallback_proxy_label = (
    logging_setup.redact_log_text(config.GEMINI_FALLBACK_PROXY)
    if config.GEMINI_FALLBACK_PROXY
    else "direct"
)
if config.BARK_URL and not notifier.bark_enabled():
    logger.warning("已设置 BARK_URL 但未解析到有效 http(s) 地址，Bark 推送未启用")
logger.info(
    "AI Task Dashboard 启动完成: version=%s ai_score=%s ai_fallback=%s voice=%s voice_fallback=%s "
    "fallback_proxy=%s trigger_429=%s cooldown=%ss bark=%s running_timeout=%sm "
    "allow_register=%s enable_docs=%s secret_path=%s log_file=%s",
    APP_VERSION,
    scorer.ai_score_enabled(),
    gemini_fallback.fallback_configured(),
    voice.voice_enabled(),
    gemini_fallback.voice_fallback_enabled(),
    _fallback_proxy_label,
    config.GEMINI_FALLBACK_TRIGGER_429_COUNT,
    config.GEMINI_FALLBACK_COOLDOWN_SECONDS,
    notifier.bark_enabled(),
    config.RUNNING_TIMEOUT_MINUTES,
    ALLOW_REGISTER,
    ENABLE_DOCS,
    bool(SECRET_PATH),
    str(_log_file) if _log_file else "disabled",
)

# 安全路径前缀
path_prefix = f"/{SECRET_PATH}" if SECRET_PATH else ""

app = FastAPI(
    title="AI Task Dashboard API",
    description="个人 AI 任务与效能复盘看板系统",
    version=APP_VERSION,
    docs_url=f"{path_prefix}/docs" if ENABLE_DOCS else None,
    openapi_url=f"{path_prefix}/openapi.json" if ENABLE_DOCS else None,
    redoc_url=None,
)
app.add_middleware(GZipMiddleware, minimum_size=1000)


@app.middleware("http")
async def log_unhandled_exceptions(request: Request, call_next):
    try:
        return await call_next(request)
    except Exception:
        logger.exception("请求处理未捕获异常: %s %s", request.method, request.url.path)
        raise


@app.exception_handler(RequestValidationError)
async def log_request_validation_error(request: Request, exc: RequestValidationError):
    fields = [
        ".".join(str(p) for p in (err.get("loc") or ())) + f"({err.get('type') or 'invalid'})"
        for err in (exc.errors() or [])[:5]
    ]
    logger.warning("请求参数校验失败(422): %s %s fields=%s", request.method, request.url.path, fields)
    return await request_validation_exception_handler(request, exc)


@app.exception_handler(StarletteHTTPException)
async def log_server_http_exception(request: Request, exc: StarletteHTTPException):
    if exc.status_code >= 500:
        logger.error(
            "服务端 HTTP %s 响应: %s %s detail=%s",
            exc.status_code, request.method, request.url.path, str(exc.detail)[:240],
        )
    return await http_exception_handler(request, exc)


class VoiceBodyLimitMiddleware:
    """在 FastAPI 解析 JSON 之前按字节上限拦截超大语音草稿请求（兼容 Content-Length 与 chunked 流）"""

    def __init__(self, app_asgi, target_path: str, max_bytes_getter):
        self.app_asgi = app_asgi
        self.target_path = target_path
        self.max_bytes_getter = max_bytes_getter

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("method") != "POST" or scope.get("path") != self.target_path:
            await self.app_asgi(scope, receive, send)
            return
        max_bytes = int(self.max_bytes_getter())
        for k, v in scope.get("headers") or []:
            if k.lower() == b"content-length":
                try:
                    content_len = int(v.decode("ascii").strip())
                    if content_len > max_bytes:
                        logger.warning(
                            "语音请求体超限被拦截(413): path=%s content_len=%s limit=%s",
                            scope.get("path"), content_len, max_bytes,
                        )
                        resp = JSONResponse(status_code=413, content={"detail": "录音请求体积过大（上限 15 MB 音频）"})
                        await resp(scope, receive, send)
                        return
                except ValueError:
                    pass
                break
        chunks = []
        total = 0
        while True:
            msg = await receive()
            msg_type = msg.get("type")
            if msg_type == "http.disconnect":
                return
            if msg_type != "http.request":
                continue
            chunk = msg.get("body") or b""
            total += len(chunk)
            if total > max_bytes:
                logger.warning(
                    "语音请求体超限被拦截(413 chunked): path=%s bytes=%s limit=%s",
                    scope.get("path"), total, max_bytes,
                )
                resp = JSONResponse(status_code=413, content={"detail": "录音请求体积过大（上限 15 MB 音频）"})
                await resp(scope, receive, send)
                return
            if chunk:
                chunks.append(chunk)
            if not msg.get("more_body", False):
                break
        full_body = b"".join(chunks)
        replayed = False

        async def replay_receive():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": full_body, "more_body": False}
            return await receive()

        await self.app_asgi(scope, replay_receive, send)


app.add_middleware(
    VoiceBodyLimitMiddleware,
    target_path=f"{path_prefix}/api/v1/voice/draft",
    max_bytes_getter=lambda: voice.MAX_AUDIO_BODY_BYTES,
)


# 核心业务 API 路由分组
api_router = APIRouter(prefix=f"{path_prefix}/api/v1")


@api_router.get("/health")
def health_check():
    return {
        "status": "ok",
        "message": "AI Task Dashboard is healthy",
        "protected": bool(SECRET_PATH),
        "version": APP_VERSION,
    }


def _too_many_requests(retry_after: int, detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=detail,
        headers={"Retry-After": str(retry_after)},
    )


@api_router.post("/auth/register", response_model=AuthResponse)
def register(body: AuthRequest, request: Request, db: Session = Depends(get_db)):
    """注册并直接登录"""
    ip = client_ip_from_request(request)
    if not ALLOW_REGISTER:
        logger.warning("注册被拒(已关闭注册): user=%s ip=%s", body.username, ip)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="已关闭注册，请联系管理员")
    retry_after = login_limiter.check_register_allowed(ip)
    if retry_after is not None:
        logger.warning("注册被限流拦截: ip=%s retry_after=%ss", ip, retry_after)
        raise _too_many_requests(retry_after, f"注册请求过于频繁，请 {retry_after} 秒后再试")
    if db.query(User).filter(User.username == body.username).first():
        logger.info("注册冲突(账号已存在): user=%s ip=%s", body.username, ip)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="账号已存在")
    user = User(username=body.username, password_hash=hash_password(body.password))
    db.add(user)
    db.commit()
    raw, record = issue_token(db, user, body.kind, body.name)
    logger.info("新用户注册成功: user=%s ip=%s", user.username, ip)
    return AuthResponse(token=raw, username=user.username, expires_at=record.expires_at)


@api_router.post("/auth/login", response_model=AuthResponse)
def login(body: AuthRequest, request: Request, db: Session = Depends(get_db)):
    ip = client_ip_from_request(request)
    retry_after = login_limiter.check_login_allowed(ip, body.username)
    if retry_after is not None:
        logger.warning("登录被限流拦截: user=%s ip=%s retry_after=%ss", body.username, ip, retry_after)
        raise _too_many_requests(retry_after, f"登录失败次数过多，请 {retry_after} 秒后再试")
    user = authenticate(db, body.username, body.password)
    if not user:
        locked_for = login_limiter.record_login_failure(ip, body.username)
        if locked_for is not None:
            logger.warning("登录连续失败触发锁定: user=%s ip=%s lock=%ss", body.username, ip, locked_for)
            raise _too_many_requests(locked_for, f"登录失败次数过多，已临时锁定 {locked_for} 秒")
        logger.warning("登录密码错误: user=%s ip=%s", body.username, ip)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="账号或密码错误")
    login_limiter.clear_login_failures(ip, body.username)
    raw, record = issue_token(db, user, body.kind, body.name)
    logger.info("登录成功: user=%s kind=%s ip=%s", user.username, body.kind, ip)
    return AuthResponse(token=raw, username=user.username, expires_at=record.expires_at)


@api_router.post("/auth/logout")
def logout(token: AuthToken = Depends(current_token), db: Session = Depends(get_db)):
    uid, kind, name = token.user_id, token.kind, token.name
    db.delete(token)
    db.commit()
    logger.info("退出登录: user_id=%s kind=%s name=%s", uid, kind, name)
    return {"success": True}


@api_router.get("/auth/me", response_model=MeResponse)
def me(user: User = Depends(current_user)):
    return MeResponse(username=user.username)


@api_router.get("/auth/options")
def auth_options():
    """登录页用：是否开放注册"""
    return {"allow_register": ALLOW_REGISTER}


@api_router.post("/tasks/report", response_model=BatchReportResponse)
def report_tasks(payload: BatchReportRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """客户端批量上报任务到当前账号（支持幂等与完整对话流）"""
    detail: dict = {}
    inserted, updated, skipped = (
        crud.upsert_tasks(db, user.id, payload.tasks, detail_out=detail) if payload.tasks else (0, 0, 0)
    )
    return BatchReportResponse(
        success=True,
        total=len(payload.tasks),
        inserted=inserted,
        updated=updated,
        skipped=skipped,
        skipped_stale=detail.get("skipped_stale", 0),
        skipped_foreign=detail.get("skipped_foreign", 0),
    )


@api_router.post("/tasks/cancel-placeholder", response_model=CancelPlaceholderResponse)
def cancel_placeholder(
    body: CancelPlaceholderRequest,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """首轮未产生模型回复即取消时，清理 0 Token 进行中占位任务（有历史消耗的记录仅收敛状态为 completed）"""
    deleted, completed = crud.cancel_running_placeholder(db, user.id, body.source, body.session_id, body.event_time)
    return CancelPlaceholderResponse(success=True, deleted=deleted, completed=completed)


def task_filter(
    date_from: Optional[date] = Query(None, description="起始日期 YYYY-MM-DD（北京时间）"),
    date_to: Optional[date] = Query(None, description="截止日期 YYYY-MM-DD（北京时间）"),
    source: Optional[str] = Query(None, description="来源: antigravity / claude / codex / grok"),
    model_name: Optional[str] = Query(None, description="模型名称（精确匹配）"),
    device_name: Optional[str] = Query(None, description="设备名称（精确匹配）"),
    rating: Optional[str] = Query(None, description="评价: 好 / 中 / 差 / 未评价"),
    score_source: Optional[Literal["manual", "auto", "skipped", "unscored", "followup"]] = Query(
        None, description="评分来源: manual / auto / skipped / unscored / followup"
    ),
    cost_range: Optional[Literal["lte_1", "1_3", "3_10", "gt_10"]] = Query(
        None, description="费用区间: lte_1 (≤ $1) / 1_3 ($1 – 3) / 3_10 ($3 – 10) / gt_10 (> $10)"
    ),
    keyword: Optional[str] = Query(None, description="全文模糊搜索关键词"),
    favorited: Optional[bool] = Query(None, description="是否收藏: true / false"),
    status: Optional[Literal["running", "completed"]] = Query(None, description="状态: running / completed"),
    user: User = Depends(current_user),
) -> crud.TaskFilter:
    return crud.TaskFilter(
        user.id, date_from, date_to, source, model_name, device_name, rating, keyword, favorited, cost_range, status,
        score_source,
    )


@api_router.get("/tasks", response_model=TaskListResponse)
def list_tasks(
    f: crud.TaskFilter = Depends(task_filter),
    sort_by: str = Query("sort_time", description="排序字段: sort_time(按完成时间) / end_time / start_time / cost / rounds / total_tokens / cache_hit_rate / task_date / score"),
    order: str = Query("desc", description="排序方向: asc / desc"),
    page: int = Query(1, ge=1, description="页码"),
    page_size: int = Query(20, ge=1, le=200, description="每页条数"),
    db: Session = Depends(get_db)
):
    """获取任务列表（含总 Token 信息与费用，进行中自动置顶）"""
    total, running_count, items = crud.get_tasks(db, f, sort_by, order, skip=(page - 1) * page_size, limit=page_size)
    return TaskListResponse(total=total, running_count=running_count, items=items)


@api_router.get("/tasks/{task_id}", response_model=TaskDetailResponse)
def get_task_detail(task_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """获取单任务详情，包含对话流历史与每轮系统出参的价格/Token组成"""
    task = crud.get_task_detail(db, user.id, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    return task


@api_router.patch("/tasks/{task_id}/review")
def review_task(task_id: int, review: TaskReviewRequest, user: User = Depends(current_user),
                db: Session = Depends(get_db)):
    """在 Web 端更新标题重命名、1–10 人工评分、撤销评分、复盘评语、收藏与完成通知开关"""
    try:
        task = crud.update_task_review(db, user.id, task_id, review)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    return {
        "success": True,
        "task_id": task.id,
        "task_name": task.task_name,
        "rating": task.rating,
        "score": task.score,
        "score_source": task.score_source,
        "raw_score": task.raw_score,
        "penalty_score": round(float(task.penalty_score or 0.0), 1),
        "score_confidence": task.score_confidence,
        "needs_review": bool(task.needs_review),
        "score_weight": scorer.calc_score_weight(task.rounds, task.output_tokens, task.cost),
        "score_meta": scorer.parse_score_meta(task.score_meta_json) or None,
        "comment": task.comment,
        "is_favorited": bool(task.is_favorited),
        "notify_on_complete": bool(task.notify_on_complete),
    }


@api_router.post("/ai-score/preview", response_model=AIScorePreviewResponse)
def preview_ai_score_batch(
    body: AIScoreBatchRequest,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """预览当前筛选范围内可参与批量 AI 打分的条数与预估费用（不会调用外部 API）"""
    _, preview = crud.select_ai_score_candidates(db, user.id, body)
    return preview


@api_router.post("/ai-score/tasks/{task_id}", response_model=AIScoreSingleResponse)
def ai_score_single_task(
    task_id: int,
    check_followup: bool = Query(True, description="是否启用跨会话返工归因与后验降分"),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """手动触发对单条会话执行 Gemini Decision 2 打分（绝不覆盖人工锁定任务）"""
    if not scorer.ai_score_enabled():
        raise HTTPException(status_code=503, detail="服务端未配置 Gemini Decision 2 API Key")
    try:
        return scorer.score_single_task(db, user.id, task_id, check_followup=check_followup)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except scorer.DecisionRateLimitError as e:
        logger.warning("单条 AI 打分触发 429: user_id=%s task_id=%s err=%s", user.id, task_id, e)
        raise HTTPException(status_code=429, detail=str(e))
    except scorer.DecisionApiError as e:
        logger.warning("单条 AI 打分失败: user_id=%s task_id=%s err=%s", user.id, task_id, e)
        raise HTTPException(status_code=502, detail=str(e))


@api_router.get("/ai-score/batch/active", response_model=Optional[AIScoreBatchStatusResponse])
def get_active_ai_score_batch(user: User = Depends(current_user)):
    """查询当前账号是否已有正在运行的批量 AI 打分任务（关闭弹窗重进时自动接管进度）"""
    return scorer.batch_manager.get_active_job(user.id)


@api_router.post("/ai-score/batch", response_model=AIScoreBatchStartResponse)
def start_ai_score_batch(
    body: AIScoreBatchRequest,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """手动发起批量 AI 打分（按时间正序异步执行，始终跳过人工已评任务）"""
    if not scorer.ai_score_enabled():
        raise HTTPException(status_code=503, detail="服务端未配置 Gemini Decision 2 API Key")
    active_job = scorer.batch_manager.get_active_job(user.id)
    if active_job:
        raise HTTPException(
            status_code=409,
            detail=f"已有批量打分任务正在进行中（{active_job['job_id']}），请等待完成或先中止",
        )
    eligible_ids, preview = crud.select_ai_score_candidates(db, user.id, body, mark_sensitive=True)
    try:
        snap = scorer.batch_manager.start_job(
            user_id=user.id,
            task_ids=eligible_ids,
            skipped_manual=preview.skipped_manual_count,
            skipped_sensitive=preview.skipped_sensitive_count,
            check_followup=body.check_followup,
            include_auto=body.include_auto,
        )
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=f"已有批量打分任务正在进行中（{e}），请等待完成或先中止")
    return AIScoreBatchStartResponse(
        job_id=snap["job_id"],
        status=snap["status"],
        concurrency=snap["concurrency"],
        pack_max_tasks=snap.get("pack_max_tasks", 1),
        total=snap["total"],
        skipped_manual=snap["skipped_manual"],
        skipped_sensitive=snap.get("skipped_sensitive", 0),
    )


@api_router.get("/ai-score/batch/{job_id}", response_model=AIScoreBatchStatusResponse)
def get_ai_score_batch_status(job_id: str, user: User = Depends(current_user)):
    """查询批量 AI 打分任务实时进度"""
    snap = scorer.batch_manager.get_status(user.id, job_id)
    if not snap:
        raise HTTPException(status_code=404, detail="批量打分任务不存在")
    return snap


@api_router.post("/ai-score/batch/{job_id}/cancel", response_model=AIScoreBatchStatusResponse)
def cancel_ai_score_batch(job_id: str, user: User = Depends(current_user)):
    """中止正在执行的批量 AI 打分任务"""
    snap = scorer.batch_manager.cancel_job(user.id, job_id)
    if not snap:
        raise HTTPException(status_code=404, detail="批量打分任务不存在")
    return snap


@api_router.post("/tasks/{task_id}/share", response_model=TaskShareResponse)
def share_task(
    task_id: int,
    body: Optional[TaskShareRequest] = None,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """生成或续期免登录对话分享链接（默认 24 小时有效）"""
    hours = body.hours if body and body.hours else SHARE_TOKEN_HOURS
    res = crud.create_task_share(db, user.id, task_id, hours)
    if not res:
        raise HTTPException(status_code=404, detail="任务不存在")
    token, exp_cst = res
    return TaskShareResponse(share_token=token, share_path=f"/s/{token}", share_expires_at=exp_cst)


@api_router.delete("/tasks/{task_id}/share")
def unshare_task(task_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """取消该对话的免登录分享链接"""
    if not crud.revoke_task_share(db, user.id, task_id):
        raise HTTPException(status_code=404, detail="任务不存在")
    return {"success": True}


@api_router.get("/stats/summary", response_model=StatsSummaryResponse)
def get_stats_summary(f: crud.TaskFilter = Depends(task_filter), db: Session = Depends(get_db)):
    """当前筛选范围内的汇总指标"""
    return crud.get_stats_summary(db, f)


@api_router.get("/stats/report", response_model=ReportResponse)
def get_report(
    group_by: Literal["model", "source", "device", "date"] = Query("model", description="分组：model / source / device / date"),
    f: crud.TaskFilter = Depends(task_filter),
    db: Session = Depends(get_db)
):
    """汇总报表：每组的使用次数、轮次、Tokens、费用、平均评分，附合计"""
    return crud.get_report(db, f, group_by)


@api_router.get("/stats/insights", response_model=InsightsResponse)
def get_insights(f: crud.TaskFilter = Depends(task_filter), db: Session = Depends(get_db)):
    """统计图数据：按模型汇总、单次费用分布"""
    return crud.get_insights(db, f)


@api_router.get("/stats/trend", response_model=StatsTrendResponse)
def get_stats_trend(f: crud.TaskFilter = Depends(task_filter), db: Session = Depends(get_db)):
    """筛选范围内每日使用次数（分工具）、Token 与费用（无日期时取近 120 天，最多 180 天）"""
    return crud.get_stats_trend(db, f)


@api_router.get("/meta", response_model=MetaResponse)
def get_meta(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """筛选项：当前账号数据里出现过的模型与设备"""
    return crud.get_meta(db, user.id)


# ==================== 两段式语音输入（草稿转写 + 口头纠正定稿） ====================

@api_router.post("/voice/draft", response_model=VoiceTextResponse)
def create_voice_draft(body: VoiceDraftRequest, user: User = Depends(current_user)):
    """将前端录音转为灰色草稿或口头纠正文本（复用服务端 Gemini 网关）"""
    if not voice.voice_enabled():
        raise HTTPException(status_code=503, detail="服务端未配置 Gemini 网关或密钥，语音输入不可用")
    try:
        with voice.voice_slot(user.id):
            res = voice.transcribe_audio_draft(
                audio_base64=body.audio_base64,
                mime_type=body.mime_type,
                context_hint=body.context_hint or "",
            )
        return VoiceTextResponse(**res)
    except voice.VoiceRateLimitError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except voice.VoiceConfigError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except voice.VoiceValidationError as exc:
        logger.warning("语音转写参数校验失败: user_id=%s err=%s", user.id, exc)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except voice.VoiceUpstreamError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@api_router.post("/voice/confirm", response_model=VoiceTextResponse)
def confirm_voice_prompt(
    body: VoiceConfirmRequest,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """将灰色草稿与可选口头纠正合并定稿为最终提示词（可按 task_id 附带最近 3 轮脱敏会话参考）"""
    if not voice.voice_enabled():
        raise HTTPException(status_code=503, detail="服务端未配置 Gemini 网关或密钥，语音输入不可用")
    conv_ctx = ""
    ctx_used = False
    ctx_skip_reason = ""
    if body.include_context and body.task_id:
        task = crud._own_task(db, user.id, body.task_id, with_messages=True)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        conv_ctx, ctx_used, ctx_skip_reason = voice.build_recent_conversation_context(task)
        if ctx_skip_reason:
            logger.info("语音定稿跳过敏感会话上下文: user_id=%s task_id=%s reason=%s", user.id, body.task_id, ctx_skip_reason)

    try:
        with voice.voice_slot(user.id):
            res = voice.refine_voice_prompt(
                draft_text=body.draft_text,
                corrections=body.corrections,
                base_prompt=body.base_prompt or "",
                conversation_context=conv_ctx,
                context_used=ctx_used,
                context_skipped_reason=ctx_skip_reason,
            )
        return VoiceTextResponse(**res)
    except voice.VoiceRateLimitError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except voice.VoiceConfigError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except voice.VoiceValidationError as exc:
        logger.warning("语音定稿参数校验失败: user_id=%s err=%s", user.id, exc)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except voice.VoiceUpstreamError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


# ==================== 远程执行（反连本机 Worker + 浏览器实时流） ====================

def _auth_ws_bearer(header_value: Optional[str]) -> Optional[User]:
    scheme, _, raw = (header_value or "").partition(" ")
    if scheme.lower() != "bearer" or not raw.strip():
        return None
    db = SessionLocal()
    try:
        res = resolve_token(db, raw)
        return res[1] if res else None
    finally:
        db.close()


@api_router.get("/remote/devices", response_model=RemoteDevicesResponse)
def list_remote_devices(user: User = Depends(current_user)):
    """获取当前账号下在线的反连本机 Worker 列表"""
    return RemoteDevicesResponse(devices=remote_hub.list_devices(user.id))


@api_router.get("/remote/runs", response_model=RemoteRunListResponse)
def list_remote_runs(
    task_id: Optional[int] = Query(None, description="按关联任务 ID 过滤"),
    limit: int = Query(20, ge=1, le=100),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """查询远程执行记录（优先合并进行中的实时缓存）"""
    return RemoteRunListResponse(runs=remote_hub.list_runs(db, user.id, task_id=task_id, limit=limit))


@api_router.get("/remote/runs/{run_id}", response_model=RemoteRunResponse)
def get_remote_run(run_id: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """获取单条远程执行的完整快照（用于刷新恢复与轮询兜底）"""
    run = remote_hub.get_run(db, user.id, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="远程任务不存在")
    return run


@api_router.post("/tasks/{task_id}/remote/continue", response_model=RemoteRunResponse)
async def remote_continue_task(
    task_id: int,
    body: RemoteContinueRequest,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """在对应设备继续执行已有任务；Antigravity 桌面端会话自动带上下文派生 CLI 新会话"""
    task = crud._own_task(db, user.id, task_id, with_messages=True)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")

    device_name = (body.device_name or task.device_name or "").strip()
    if not device_name:
        raise HTTPException(status_code=400, detail="该任务未记录来源设备，请手动选择在线设备")

    raw_sid = (task.raw_session_id or crud._root_session_id(task.session_id)).strip()
    workspace_path = (body.workspace_path or task.workspace_path or "").strip()
    client_kind = (task.client_kind or "").strip()
    source = (task.source or "").strip().lower()

    if source not in ("antigravity", "codex", "claude", "grok"):
        raise HTTPException(status_code=400, detail=f"暂不支持远程续跑该来源：{source}")

    # 决策原地续跑还是派生 CLI：
    # Antigravity 桌面 App（或历史未标记 client_kind 的老 Antigravity 任务）在 auto 模式下默认派生 CLI 续聊，
    # 避免桌面端会话目录与 agy CLI 隔离导致找不到 session_id
    action = body.action
    if action == "auto":
        if source == "antigravity" and client_kind != "antigravity-cli":
            action = "derive_cli"
        else:
            action = "continue"

    if action == "derive_cli" and source != "antigravity":
        action = "continue"

    if action == "derive_cli" and not workspace_path:
        raise HTTPException(status_code=400, detail="该历史任务缺少工作目录，请先在输入框旁指定项目路径后再派生续聊")

    slash_cmd = body.slash_command
    if slash_cmd and source != "antigravity":
        raise HTTPException(status_code=400, detail="仅 Antigravity 支持 /compact 与 /goal 斜杠命令")
    if slash_cmd == "compact" and action == "derive_cli":
        raise HTTPException(status_code=400, detail="桌面端派生新会话无需执行 /compact")

    clean_prompt = (body.prompt or "").strip()
    raw_user_prompt = clean_prompt
    if slash_cmd == "compact":
        # 仅按词边界剥离 /compact 前缀，避免误截 /compacts 等普通词
        tail = re.sub(r"^/compact(?:\s+|$)", "", clean_prompt, count=1, flags=re.IGNORECASE).strip()
        display_prompt = f"/compact {tail}".strip() if tail else "/compact"
        effective_prompt = display_prompt
        raw_user_prompt = tail
    elif slash_cmd == "goal":
        tail = re.sub(r"^/goal(?:\s+|$)", "", clean_prompt, count=1, flags=re.IGNORECASE).strip()
        if not tail:
            raise HTTPException(status_code=400, detail="/goal 模式必须填写目标描述")
        display_prompt = f"/goal {tail}"
        raw_user_prompt = tail
        if action == "derive_cli":
            effective_prompt = f"/goal {build_desktop_handoff_prompt(task, tail)}"
        else:
            effective_prompt = display_prompt
    else:
        display_prompt = clean_prompt
        effective_prompt = (
            build_desktop_handoff_prompt(task, clean_prompt)
            if action == "derive_cli"
            else clean_prompt
        )
    target_sid = None if action == "derive_cli" else raw_sid
    clean_model = (body.model or "").strip() or None
    if clean_model and not re.match(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,127}$", clean_model):
        raise HTTPException(status_code=400, detail=f"非法模型名称：{clean_model}")
    clean_effort = (body.effort or "").strip().lower() or None
    if clean_effort:
        if source == "antigravity" and clean_effort not in ("none", "low", "medium", "high", "xhigh", "max"):
            raise HTTPException(status_code=400, detail=f"Antigravity 不支持的推理档位：{clean_effort}")
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$", clean_effort):
            raise HTTPException(status_code=400, detail=f"非法推理档位：{clean_effort}")
        if source == "claude":
            clean_effort = None

    return await remote_hub.dispatch_run(
        db,
        user.id,
        task=task,
        device_name=device_name,
        action=action,
        source=source,
        client_kind="antigravity-cli" if action == "derive_cli" else (client_kind or None),
        target_session_id=target_sid,
        source_session_id=raw_sid if action == "derive_cli" else None,
        source_task_title=(task.task_name or "").strip() if action == "derive_cli" else None,
        raw_user_prompt=raw_user_prompt if action == "derive_cli" else None,
        workspace_path=workspace_path or None,
        model=clean_model,
        effort=clean_effort,
        permission_mode=body.permission_mode,
        prompt=display_prompt,
        effective_prompt=effective_prompt,
        slash_command=slash_cmd,
        notify_on_complete=body.notify_on_complete,
    )


@api_router.post("/remote/runs", response_model=RemoteRunResponse)
async def create_remote_run(
    body: RemoteNewRunRequest,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """在指定在线设备的白名单目录下直接发起新远程任务"""
    slash_cmd = body.slash_command
    if slash_cmd and body.source != "antigravity":
        raise HTTPException(status_code=400, detail="仅 Antigravity 支持 /goal 长任务模式")
    clean_prompt = body.prompt.strip()
    if slash_cmd == "goal":
        tail = re.sub(r"^/goal(?:\s+|$)", "", clean_prompt, count=1, flags=re.IGNORECASE).strip()
        if not tail:
            raise HTTPException(status_code=400, detail="/goal 模式必须填写目标描述")
        effective_prompt = f"/goal {tail}"
    else:
        effective_prompt = clean_prompt

    clean_model = (body.model or "").strip() or None
    if clean_model and not re.match(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,127}$", clean_model):
        raise HTTPException(status_code=400, detail=f"非法模型名称：{clean_model}")
    clean_effort = (body.effort or "").strip().lower() or None
    if clean_effort:
        if body.source == "antigravity" and clean_effort not in ("none", "low", "medium", "high", "xhigh", "max"):
            raise HTTPException(status_code=400, detail=f"Antigravity 不支持的推理档位：{clean_effort}")
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$", clean_effort):
            raise HTTPException(status_code=400, detail=f"非法推理档位：{clean_effort}")
        if body.source == "claude":
            clean_effort = None

    client_kind_map = {
        "antigravity": "antigravity-cli",
        "codex": "codex",
        "claude": "claude-cli",
        "grok": "grok-cli",
    }
    return await remote_hub.dispatch_run(
        db,
        user.id,
        task=None,
        device_name=body.device_name.strip(),
        action="new",
        source=body.source,
        client_kind=client_kind_map.get(body.source),
        target_session_id=None,
        workspace_path=body.workspace_path.strip(),
        model=clean_model,
        effort=clean_effort,
        permission_mode=body.permission_mode,
        prompt=effective_prompt,
        effective_prompt=effective_prompt,
        slash_command=slash_cmd,
        notify_on_complete=body.notify_on_complete,
    )


@api_router.post("/remote/runs/{run_id}/abort", response_model=RemoteRunResponse)
async def abort_remote_run(run_id: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """请求本机 Worker 立即终止正在运行的远程任务"""
    return await remote_hub.abort_run(db, user.id, run_id)


@api_router.websocket("/worker/ws")
async def worker_ws_endpoint(websocket: WebSocket):
    """本机反连 Worker 专属 WebSocket 通道（支持请求头 Bearer 或首帧 auth 鉴权）"""
    peer = websocket.client.host if websocket.client else "-"
    user = _auth_ws_bearer(websocket.headers.get("authorization"))
    await websocket.accept()
    conn = None
    try:
        first_msg = await asyncio.wait_for(websocket.receive_json(), timeout=15)
        if not isinstance(first_msg, dict):
            logger.warning("Worker WS 握手格式非法(4400): peer=%s", peer)
            await websocket.close(code=4400, reason="invalid handshake")
            return
        if user is None:
            if first_msg.get("type") == "auth":
                db = SessionLocal()
                try:
                    res = resolve_token(db, str(first_msg.get("token") or ""))
                    user = res[1] if res else None
                finally:
                    db.close()
                if user is None:
                    logger.warning("Worker WS 首帧鉴权失败(4401): peer=%s", peer)
                    await websocket.close(code=4401, reason="unauthorized")
                    return
                await websocket.send_json({"type": "auth_ok", "username": user.username})
                first_msg = await asyncio.wait_for(websocket.receive_json(), timeout=15)
            else:
                logger.warning("Worker WS 未提供鉴权(4401): peer=%s first_type=%s", peer, first_msg.get("type"))
                await websocket.close(code=4401, reason="unauthorized")
                return

        if not isinstance(first_msg, dict) or first_msg.get("type") != "hello":
            logger.warning("Worker WS 缺少 hello 帧(4400): user_id=%s peer=%s", user.id, peer)
            await websocket.close(code=4400, reason="expected hello")
            return

        try:
            conn = await remote_hub.register_worker(user.id, websocket, first_msg)
        except ValueError as exc:
            logger.warning("Worker WS 注册被拒(4400): user_id=%s peer=%s err=%s", user.id, peer, exc)
            await websocket.close(code=4400, reason=str(exc))
            return

        await conn.send_json({
            "type": "hello_ack",
            "device_name": conn.device_name,
            "username": user.username,
        })

        while True:
            msg = await websocket.receive_json()
            if isinstance(msg, dict):
                await remote_hub.handle_worker_message(conn, msg)
    except asyncio.TimeoutError:
        logger.warning("Worker WS 握手超时关闭: peer=%s device=%s", peer, conn.device_name if conn else "-")
    except WebSocketDisconnect as exc:
        if conn is None:
            logger.info("Worker WS 握手前断开: peer=%s code=%s", peer, exc.code)
    except Exception:
        logger.exception("Worker WS 运行期未捕获异常(1011): peer=%s device=%s", peer, conn.device_name if conn else "-")
        try:
            await websocket.close(code=1011)
        except Exception:
            pass
    finally:
        if conn is not None:
            await remote_hub.unregister_worker(conn)


@api_router.websocket("/remote/ws")
async def browser_remote_ws_endpoint(websocket: WebSocket):
    """浏览器实时流通道：首帧发送 {type: 'auth', token} 认证，避免令牌进入 URL 与访问日志"""
    peer = websocket.client.host if websocket.client else "-"
    await websocket.accept()
    bconn = None
    try:
        auth_msg = await asyncio.wait_for(websocket.receive_json(), timeout=10)
        if not isinstance(auth_msg, dict) or auth_msg.get("type") != "auth":
            logger.warning("浏览器 WS 未发送 auth 首帧(4401): peer=%s", peer)
            await websocket.close(code=4401, reason="auth required")
            return
        db = SessionLocal()
        try:
            res = resolve_token(db, str(auth_msg.get("token") or ""))
            user = res[1] if res else None
        finally:
            db.close()
        if user is None:
            logger.warning("浏览器 WS 鉴权失败(4401): peer=%s", peer)
            await websocket.close(code=4401, reason="unauthorized")
            return

        bconn = await remote_hub.register_browser(user.id, websocket)
        while True:
            msg = await websocket.receive_json()
            if not isinstance(msg, dict):
                continue
            mtype = msg.get("type")
            if mtype == "ping":
                await bconn.send_json({"type": "pong"})
            elif mtype == "subscribe":
                rid = str(msg.get("run_id") or "").strip()
                after_seq = int(msg.get("after_seq") or 0)
                if rid:
                    bconn.subscribed_runs.add(rid)
                    state = remote_hub._runs.get(rid)
                    if state and state.user_id == user.id:
                        missed = [ev for ev in state.events if int(ev.get("seq") or 0) > after_seq]
                        if state.status == "completed" and not state.synced_to_task and not state.error_message:
                            with SessionLocal() as db:
                                run_resp = remote_hub.get_run(db, user.id, rid) or state.to_response()
                        else:
                            run_resp = state.to_response()
                        await bconn.send_json({
                            "type": "run_snapshot",
                            "run": run_resp.model_dump(mode="json"),
                            "missed_events": missed[-100:],
                        })
                    else:
                        with SessionLocal() as db:
                            run_resp = remote_hub.get_run(db, user.id, rid)
                        if run_resp is not None:
                            await bconn.send_json({
                                "type": "run_snapshot",
                                "run": run_resp.model_dump(mode="json"),
                                "missed_events": [],
                            })
    except asyncio.TimeoutError:
        logger.warning("浏览器 WS 鉴权握手超时关闭: peer=%s", peer)
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.exception("浏览器 WS 运行期未捕获异常(1011): peer=%s user_id=%s", peer, bconn.user_id if bconn else "-")
        try:
            await websocket.close(code=1011)
        except Exception:
            pass
    finally:
        if bconn is not None:
            remote_hub.unregister_browser(bconn)


app.include_router(api_router)


# 独立公开短链 API（挂在根路径 /s/ 下，不依赖也不暴露 SECRET_PATH）
@app.get("/s/api/{share_token}", response_model=SharedTaskResponse, include_in_schema=False)
def get_public_shared_task(share_token: str, request: Request, db: Session = Depends(get_db)):
    state, data = crud.get_shared_task(db, share_token)
    if state == "expired":
        logger.warning("公开分享访问已过期(410): ip=%s token_prefix=%s", client_ip_from_request(request), share_token[:4])
        raise HTTPException(status_code=410, detail="分享链接已过期")
    if state != "ok" or not data:
        logger.warning("公开分享访问无效(404): ip=%s token_prefix=%s", client_ip_from_request(request), share_token[:4])
        raise HTTPException(status_code=404, detail="分享链接不存在或已取消")
    return data


# 静态文件目录：容器内为 /app/static，本地开发为 frontend/static
_app_dir = Path(__file__).resolve().parent
static_dir = next(
    (p for p in (_app_dir.parent / "static", _app_dir.parents[1] / "frontend" / "static") if p.is_dir()),
    None
)

class _DashboardStaticFiles(StaticFiles):
    """为前端静态资源显式加 Cache-Control: no-cache（配合 ETag 走 304 防同版本热修缓存错配），并禁止直访未替换的 index.html 模板"""

    async def get_response(self, path: str, scope):
        norm = path.strip("/").lower()
        if norm == "index.html":
            return PlainTextResponse("Not Found", status_code=404)
        response = await super().get_response(path, scope)
        if response.status_code < 400:
            response.headers["Cache-Control"] = "no-cache"
        return response


if static_dir:
    index_file = static_dir / "index.html"
    share_file = static_dir / "share.html"
    favicon_file = static_dir / "favicon.svg"
    # 相对导入的子模块共享入口版本目录，发布后整组资源一起更新。
    asset_root = f"{path_prefix}/static/v{APP_VERSION}"
    static_files = _DashboardStaticFiles(directory=static_dir)
    app.mount(asset_root, static_files, name="versioned_static")
    app.mount(f"{path_prefix}/static", static_files, name="static")

    @app.get("/s/{share_token}", include_in_schema=False)
    def serve_share_page(share_token: str):
        return FileResponse(
            share_file,
            headers={
                "Cache-Control": "no-cache",
                "Referrer-Policy": "no-referrer",
                "X-Robots-Tag": "noindex, nofollow",
            },
        )

    if favicon_file.is_file():
        @app.get(f"{path_prefix}/favicon.ico", include_in_schema=False)
        def serve_favicon():
            return FileResponse(favicon_file, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})

    @app.get(f"{path_prefix}/")
    def serve_index(request: Request):
        root_path = (request.scope.get("root_path") or "").rstrip("/")
        effective_asset_root = f"{root_path}{asset_root}"
        html = index_file.read_text(encoding="utf-8").replace("__STATIC_ROOT__", escape(effective_asset_root))
        return HTMLResponse(html, headers={"Cache-Control": "no-cache"})

    if SECRET_PATH:
        # 不带斜杠的前缀也能打开；前端按 location.pathname 拼 API 地址，所以这里不重定向
        app.add_api_route(path_prefix, serve_index, methods=["GET"], include_in_schema=False)

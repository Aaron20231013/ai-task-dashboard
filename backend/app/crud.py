import json
import logging
import re
import secrets
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, date, timedelta, timezone
from typing import Dict, Optional, List, Tuple
from sqlalchemy.orm import Session, Query, undefer
from sqlalchemy import Integer, String, cast, or_, func, case
from app import config, notifier, voice
from app.config import CST
from app.database import begin_write
from app.models import AITask, RemoteRun, utcnow

logger = logging.getLogger("ai_task_dashboard.crud")
from app.schemas import (
    TaskReportItem, TaskReviewRequest, StatsSummaryResponse,
    TaskListItemResponse, TaskDetailResponse, SharedTaskResponse, ChatMessageItem,
    StatsTrendResponse, TrendPoint, MetaResponse, ModelOption,
    Aggregate, ReportRow, ReportResponse, CostBucket, InsightsResponse,
    AIScoreBatchRequest, AIScorePreviewResponse,
)
from app.scorer import (
    DECISION_INPUT_PRICE_PER_M,
    LEGACY_RATING_TO_SCORE,
    _detach_old_followup_link,
    ai_score_enabled,
    calc_score_weight,
    detect_sensitive_skip_reason,
    dump_score_meta,
    estimate_packed_request_count,
    estimate_tokens_from_lengths,
    is_control_only_questions,
    is_empty_messages_fragment,
    is_light_single_round,
    mark_task_skipped,
    parse_score_meta,
    score_to_rating,
)

# 重复上报时刷新的字段；手动重命名过的标题、评价、评语、收藏、分享、设备名、对话流单独处理
SYNC_FIELDS = (
    "task_date", "model_name", "last_model", "reasoning_effort", "start_time", "end_time",
    "questions", "q_count", "rounds_summary", "rounds",
    "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
    "total_tokens", "token_detail", "cost", "cost_str",
)

# 缓存命中率：读缓存 / (输入 + 读缓存 + 写缓存)；全部输入为 0 时为 NULL
PROMPT_TOKENS = (
    func.coalesce(AITask.input_tokens, 0)
    + func.coalesce(AITask.cache_read_tokens, 0)
    + func.coalesce(AITask.cache_write_tokens, 0)
)
CACHE_HIT_RATE = case(
    (PROMPT_TOKENS > 0, func.coalesce(AITask.cache_read_tokens, 0) * 1.0 / PROMPT_TOKENS),
    else_=None,
)

# 单次费用分级，上界含本身（1 美元整算 “≤ $1”）；与前端费用底色一致：无色 / 绿 / 黄 / 红
# 每项：(筛选参数, 展示标签, 下界, 上界含本身)
COST_BUCKETS = [
    ("lte_1", "≤ $1", 0.0, 1.0),
    ("1_3", "$1 – 3", 1.0, 3.0),
    ("3_10", "$3 – 10", 3.0, 10.0),
    ("gt_10", "> $10", 10.0, None),
]
COST_BUCKET_MAP = {key: (lo, hi) for key, _, lo, hi in COST_BUCKETS}

# 完成时间排序表达式（YYYY-MM-DD HH:MM，兼容标准 5 位 HH:MM、历史跨天 11 位 MM-DD HH:MM 及缺失兜底）
_TASK_DATE_STR = func.strftime("%Y-%m-%d", AITask.task_date, type_=String)
_TASK_YEAR_STR = func.substr(_TASK_DATE_STR, 1, 4, type_=String)
_END_TIME_YEAR = case(
    (
        (func.substr(_TASK_DATE_STR, 6, 2) == "12") & (func.substr(AITask.end_time, 1, 2) == "01"),
        cast(cast(_TASK_YEAR_STR, Integer) + 1, String),
    ),
    else_=_TASK_YEAR_STR,
)
END_TIME_SORT_EXPR = case(
    (
        (func.length(AITask.end_time) == 5) & (func.substr(AITask.end_time, 3, 1) == ":"),
        _TASK_DATE_STR.concat(" ").concat(AITask.end_time),
    ),
    (
        (func.length(AITask.end_time) == 11)
        & (func.substr(AITask.end_time, 3, 1) == "-")
        & (func.substr(AITask.end_time, 6, 1) == " ")
        & (func.substr(AITask.end_time, 9, 1) == ":"),
        _END_TIME_YEAR.concat("-").concat(AITask.end_time),
    ),
    (
        (func.length(AITask.start_time) == 5) & (func.substr(AITask.start_time, 3, 1) == ":"),
        _TASK_DATE_STR.concat(" ").concat(AITask.start_time),
    ),
    else_=_TASK_DATE_STR.concat(" 00:00"),
)

# 允许排序的列，防止任意属性名注入（默认时间列 sort_time 按完成时间排序）
SORTABLE = {
    "sort_time": END_TIME_SORT_EXPR,
    "end_time": END_TIME_SORT_EXPR,
    "start_time": AITask.sort_time,
    "cost": AITask.cost,
    "rounds": AITask.rounds,
    "total_tokens": AITask.total_tokens,
    "cache_hit_rate": CACHE_HIT_RATE,
    "task_date": AITask.task_date,
    "score": AITask.score,
}


def today_cst() -> date:
    return datetime.now(CST).date()


def _to_utc_naive(dt: Optional[datetime]) -> Optional[datetime]:
    """统一将带时区时间（或无时区的北京时间）转换为库内 UTC naive 时间"""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=CST).astimezone(timezone.utc).replace(tzinfo=None)
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def _utc_naive_to_cst(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc).astimezone(CST)


def _running_cutoff(now: Optional[datetime] = None) -> datetime:
    now = now or utcnow()
    return now - timedelta(minutes=max(1, config.RUNNING_TIMEOUT_MINUTES))


def _effective_running_expr(cutoff: datetime):
    """未超过超时阈值的运行中任务 SQL 条件"""
    return (AITask.status == "running") & (func.coalesce(AITask.status_updated_at, AITask.updated_at) >= cutoff)


def _is_effectively_running(r: AITask, now: Optional[datetime] = None) -> bool:
    if r.status != "running":
        return False
    ref = r.status_updated_at or r.updated_at
    if ref is None:
        return False
    return ref >= _running_cutoff(now)


def _apply_effective_status(resp: TaskListItemResponse, r: AITask, now: datetime) -> TaskListItemResponse:
    if _is_effectively_running(r, now):
        resp.status = "running"
        resp.running_since = _utc_naive_to_cst(r.running_since or r.status_updated_at or r.updated_at)
    else:
        resp.status = "completed"
        resp.running_since = None
    resp.raw_session_id = r.raw_session_id or _root_session_id(r.session_id)
    if resp.score is None and r.rating in LEGACY_RATING_TO_SCORE:
        resp.score = LEGACY_RATING_TO_SCORE[r.rating]
    resp.score_weight = calc_score_weight(r.rounds, r.output_tokens, r.cost)
    meta = parse_score_meta(r.score_meta_json)
    resp.score_meta = meta or None
    return resp


def _root_session_id(session_id: str) -> str:
    m = _SPLIT_DAY_RE.match(session_id)
    return m.group(1) if m else session_id


def _clear_active_run_notify(db: Session, user_id: int, task: AITask) -> List[str]:
    """消费任务完成通知时同步清除关联 RemoteRun 的数据库通知标记，返回需在提交后同步清理内存态的 run_id 列表"""
    sids = [s for s in {task.session_id, task.raw_session_id} if s]
    conds = []
    if task.id is not None:
        # 仅 continue 动作与原 task_id 是同一会话，隔离 derive_cli 派生任务
        conds.append((RemoteRun.action == "continue") & (RemoteRun.task_id == task.id))
        conds.append(RemoteRun.result_task_id == task.id)
    if sids:
        conds.append(RemoteRun.target_session_id.in_(sids))
        conds.append(RemoteRun.result_session_id.in_(sids))
    if not conds:
        return []
    runs = (
        db.query(RemoteRun)
        .filter(
            RemoteRun.user_id == user_id,
            RemoteRun.notify_on_complete.is_(True),
            or_(*conds),
        )
        .all()
    )
    if not runs:
        return []
    cleared_ids = [r.id for r in runs]
    for r in runs:
        r.notify_on_complete = False
    return cleared_ids


def _notify_hub_cleared_runs(run_ids: List[str]) -> None:
    if not run_ids:
        return
    try:
        from app.remote import remote_hub

        remote_hub.clear_run_notify_memory(run_ids)
    except Exception:
        logger.exception("同步清理远程任务内存通知标记失败: run_ids=%s", [r[:8] for r in run_ids[:5]])


def _task_notify_snapshot(task: AITask) -> dict:
    return {
        "task_id": task.id,
        "task_name": task.task_name,
        "source": task.source,
        "model_name": task.model_name,
        "rounds": task.rounds,
        "cost_str": task.cost_str,
        "device_name": task.device_name,
    }


def is_pure_placeholder(task: AITask) -> bool:
    """旧库和真实会话默认保留。仅删除明确标记的无回复、无人工编辑的临时行。"""
    return bool(
        task.status == "running" and task.is_placeholder and not task.total_tokens
        and not task.rating and task.score is None and not task.score_source
        and not task.comment and not task.is_favorited and not task.name_customized
        and not task.share_token
    )


def _newer_sibling(row: AITask, event_at: Optional[datetime]) -> bool:
    # 无时间戳的历史补报也不能替其他日期的实时 Hook 结束本轮执行。
    return row.last_event_at is not None and (event_at is None or row.last_event_at > event_at)


def _settle_sibling_running_rows(db: Session, user_id: int, target: AITask, now: datetime,
                                 existing_map: Optional[dict] = None, exclude_sids: Optional[set] = None,
                                 event_at: Optional[datetime] = None) -> bool:
    """同一原始会话完成时，清理跨天未产生回复的 0 Token 纯占位行，并将有数据的残留 running 行收敛为 completed"""
    root_sid = _root_session_id(target.session_id)
    candidates = (
        db.query(AITask)
        .filter(
            AITask.user_id == user_id,
            AITask.source == target.source,
            AITask.status == "running",
            AITask.session_id != target.session_id,
            or_(
                AITask.session_id == root_sid,
                AITask.session_id.like(f"{root_sid}_%"),
            ),
        )
        .all()
    )
    sibling_notify = False
    for row in candidates:
        # 同批请求即将更新的会话跳过提前删除/结算，避免 db.delete 未 flush 与后续 db.add 冲突
        if (exclude_sids and row.session_id in exclude_sids) or _newer_sibling(row, event_at):
            continue
        if row.session_id == root_sid or (_SPLIT_DAY_RE.match(row.session_id) and _root_session_id(row.session_id) == root_sid):
            if row.notify_on_complete:
                if row.id is not None:
                    claimed = (
                        db.query(AITask)
                        .filter(AITask.id == row.id, AITask.notify_on_complete.is_(True))
                        .update({AITask.notify_on_complete: False}, synchronize_session=False)
                    )
                    if claimed:
                        sibling_notify = True
                else:
                    sibling_notify = True
                row.notify_on_complete = False
            if is_pure_placeholder(row):
                if existing_map is not None:
                    existing_map.pop((row.source, row.session_id), None)
                db.delete(row)
            else:
                row.status = "completed"
                row.running_since = None
                row.status_updated_at = now
    return sibling_notify


# 跨天拆分的子记录 session_id 形态：{原session_id}_{YYYYMMDD}
_SPLIT_DAY_RE = re.compile(r"^(.+)_(\d{8})$")


def _cleanup_stale_split_rows(db: Session, user_id: int, target: AITask, existing_map: dict,
                              exclude_sids: Optional[set] = None, event_at: Optional[datetime] = None) -> bool:
    """
    当某原始会话以首日记录（不带 _YYYYMMDD）重推且 task_date 后移时（如修复分叉会话不再包含父会话旧日历史），
    同会话 <= 新首日的旧拆天记录（{sid}_{YYYYMMDD}）在逻辑上不可能再合法存在；
    将其上可能已有的人工重命名/评价/收藏合并到首日记录后删除，避免重推留下同日重复僵尸行。
    若 target 已完成且旧行带有未消费的通知标记，返回 True 交由调用方代发通知避免残留。
    """
    if _SPLIT_DAY_RE.match(target.session_id):
        return False
    prefix = f"{target.session_id}_"
    candidates = (
        db.query(AITask)
        .filter(
            AITask.user_id == user_id,
            AITask.source == target.source,
            AITask.session_id.like(f"{prefix}%"),
            AITask.task_date <= target.task_date,
        )
        .all()
    )
    stale_notify = False
    for stale in candidates:
        if exclude_sids and stale.session_id in exclude_sids:
            continue
        if stale.status == "running" and _newer_sibling(stale, event_at):
            continue
        m = _SPLIT_DAY_RE.match(stale.session_id)
        if not m or m.group(1) != target.session_id:
            continue
        if stale.name_customized and not target.name_customized:
            target.task_name = stale.task_name
            target.name_customized = True
        if stale.rating and not target.rating:
            target.rating = stale.rating
        if stale.score is not None and target.score is None:
            target.score = stale.score
            target.score_source = stale.score_source
            target.raw_score = stale.raw_score
            target.penalty_score = stale.penalty_score or 0.0
            target.score_confidence = stale.score_confidence
            target.score_meta_json = stale.score_meta_json
            target.needs_review = bool(stale.needs_review)
        elif stale.score_source == "skipped" and target.score is None and not target.score_source:
            target.score_source = "skipped"
            target.score_meta_json = stale.score_meta_json
        if stale.comment and not target.comment:
            target.comment = stale.comment
        if stale.is_favorited and not target.is_favorited:
            target.is_favorited = True
        if stale.notify_on_complete:
            if target.status == "completed":
                if stale.id is not None:
                    claimed = (
                        db.query(AITask)
                        .filter(AITask.id == stale.id, AITask.notify_on_complete.is_(True))
                        .update({AITask.notify_on_complete: False}, synchronize_session=False)
                    )
                    if claimed:
                        stale_notify = True
                else:
                    stale_notify = True
                stale.notify_on_complete = False
            elif not target.notify_on_complete:
                target.notify_on_complete = True
        # 迁移仍在有效期内的分享令牌：先清空旧行并 flush，避免触发 share_token 唯一索引冲突
        stale_token, _ = _active_share_info(stale)
        if stale_token and not _active_share_info(target)[0]:
            stale_exp = stale.share_expires_at
            stale.share_token = None
            stale.share_expires_at = None
            db.flush()
            target.share_token = stale_token
            target.share_expires_at = stale_exp
        existing_map.pop((stale.source, stale.session_id), None)
        db.delete(stale)
    return stale_notify


def upsert_tasks(
    db: Session,
    user_id: int,
    tasks: List[TaskReportItem],
    *,
    detail_out: Optional[Dict[str, int]] = None,
) -> Tuple[int, int, int]:
    """按 (工具, 会话ID) 幂等写入当前账号；会话已归属别的账号时跳过，返回 (新增, 更新, 跳过)"""
    begin_write(db)
    inserted = updated = skipped = 0
    skipped_stale = skipped_foreign = 0
    skipped_sample_sids: List[str] = []
    now = utcnow()
    pending_notify_tasks: List[AITask] = []
    notified_task_keys: set = set()
    bound_remote_runs: List[Tuple[str, int, str]] = []
    cleared_run_ids: List[str] = []
    sids = {t.session_id for t in tasks}
    existing_map = {
        (r.source, r.session_id): r
        for r in db.query(AITask).filter(AITask.session_id.in_(sids)).all()
    } if sids else {}

    for item in tasks:
        existing = existing_map.get((item.source, item.session_id))
        event_at = _to_utc_naive(item.event_time)
        running_since_utc = _to_utc_naive(item.running_since)

        messages_str = json.dumps(
            [m.model_dump() for m in item.messages], ensure_ascii=False
        ) if item.messages else None

        if existing and existing.user_id not in (None, user_id):
            skipped += 1
            skipped_foreign += 1
            if len(skipped_sample_sids) < 3:
                skipped_sample_sids.append((item.session_id or "")[:8])
            continue
        if existing:
            # 状态时间和内容时间分开比较。新一轮 start 先到时仍允许补入上一轮尚未落库的回复。
            late = event_at is not None and existing.last_event_at is not None and event_at < existing.last_event_at
            if late and (
                item.status == "running" or existing.status == "completed"
                or (existing.last_content_at is not None and event_at <= existing.last_content_at)
                or (existing.last_content_at is None and not existing.is_placeholder
                    and item.total_tokens <= (existing.total_tokens or 0))
            ):
                skipped += 1
                skipped_stale += 1
                if len(skipped_sample_sids) < 3:
                    skipped_sample_sids.append((item.session_id or "")[:8])
                continue

            was_running = existing.status == "running"
            if not was_running and not existing.last_content_at:
                existing.last_content_at = existing.last_event_at
            old_rounds = int(existing.rounds or 0)
            old_q_count = int(existing.q_count or 0)
            old_output_tokens = int(existing.output_tokens or 0)
            old_total_tokens = int(existing.total_tokens or 0)

            existing.user_id = user_id
            # 追问/轻量占位保护：不降级已有统计和对话流，只更新运行状态与最新事件时间
            preserve_existing_data = (
                item.status == "running"
                and (
                    item.is_placeholder
                    or (item.total_tokens == 0 and (existing.total_tokens or 0) > 0)
                )
            )
            content_changed = (
                not preserve_existing_data
                and (
                    int(item.rounds or 0) != old_rounds
                    or int(item.q_count or 0) != old_q_count
                    or int(item.output_tokens or 0) != old_output_tokens
                    or int(item.total_tokens or 0) != old_total_tokens
                )
            )
            if not preserve_existing_data:
                existing.is_placeholder = False
                if item.pricing_missing is not None or content_changed:
                    existing.pricing_missing = item.pricing_missing
                if event_at is not None and (
                    content_changed or existing.last_content_at is None or (was_running and item.status == "completed")
                ):
                    existing.last_content_at = event_at
                prev_last_model = existing.last_model
                prev_effort = existing.reasoning_effort
                for field in SYNC_FIELDS:
                    setattr(existing, field, getattr(item, field))
                # 老版本客户端未上报 last_model / reasoning_effort 时保留已有值；若已切到新无档位模型则允许清空 effort
                if not item.last_model and prev_last_model:
                    existing.last_model = prev_last_model
                if not item.reasoning_effort and prev_effort and (not item.last_model or item.last_model == prev_last_model):
                    existing.reasoning_effort = prev_effort
                # 标题保护：Web 端手动重命名过的会话不被重复上报覆盖
                if not existing.name_customized:
                    existing.task_name = item.task_name
                existing.short_id = item.short_id or existing.short_id
                existing.sort_time = item.sort_time or existing.sort_time
                if messages_str:
                    existing.messages_json = messages_str
            else:
                if item.model_name and item.model_name not in ("", "未知", "auto", "待定") and existing.model_name in ("", "未知", "auto", "待定"):
                    existing.model_name = item.model_name
                if item.last_model and not existing.last_model:
                    existing.last_model = item.last_model
                if item.reasoning_effort and not existing.reasoning_effort:
                    existing.reasoning_effort = item.reasoning_effort

            existing.device_name = item.device_name or existing.device_name
            existing.raw_session_id = item.raw_session_id or existing.raw_session_id or _root_session_id(existing.session_id)
            existing.workspace_path = item.workspace_path or existing.workspace_path
            existing.client_kind = item.client_kind or existing.client_kind
            if item.status == "running":
                # 已处于有效进行中状态时（如子代理唤醒主代理续跑），保留原 running_since 仅续期，避免计时归零
                keep_running_since = _is_effectively_running(existing, now) and existing.running_since is not None
                existing.status = "running"
                existing.status_updated_at = now
                if not keep_running_since:
                    existing.running_since = running_since_utc or existing.running_since or now
            elif not (late and _is_effectively_running(existing, now)):
                if late and was_running:
                    logger.info(
                        "超时运行态收到滞后补报收敛为完成: task_id=%s sid=%s",
                        existing.id,
                        (existing.session_id or "")[:8],
                    )
                existing.status = "completed"
                existing.status_updated_at = now
                existing.running_since = None

            if event_at is not None and (existing.last_event_at is None or event_at >= existing.last_event_at):
                existing.last_event_at = event_at
            existing.updated_at = now

            # 续聊/再次编辑上报导致轮次或 Token 发生实质变化时，清空旧 AI 评分待后续重评；
            # 人工评分始终锁定不被清空，同内容幂等重报（如刷新价格）也保留原 AI 评分。
            if content_changed and existing.score_source == "auto":
                old_meta = parse_score_meta(existing.score_meta_json)
                old_origin_id = (old_meta.get("fixed_origin") or {}).get("task_id")
                if old_origin_id:
                    _detach_old_followup_link(db, user_id, existing.id, old_origin_id)
                existing.score = None
                existing.rating = None
                existing.score_source = None
                existing.raw_score = None
                existing.score_confidence = None
                existing.needs_review = False
                kept = {"followup_fixes": old_meta["followup_fixes"]} if old_meta.get("followup_fixes") else {}
                existing.score_meta_json = dump_score_meta(kept)
                logger.info(
                    "续报内容变更自动清空旧 AI 评分: task_id=%s sid=%s rounds=%s->%s tokens=%s->%s",
                    existing.id, existing.short_id or existing.session_id[:8],
                    old_rounds, int(item.rounds or 0), old_total_tokens, int(item.total_tokens or 0),
                )

            # 评价、精细评分与评语保护：Web 端已填写、AI 已打分或已标注跳过的不被重复上报覆盖
            if existing.score is None and not existing.rating and existing.score_source != "skipped":
                if item.score is not None:
                    existing.score = round(float(item.score), 1)
                    existing.rating = score_to_rating(existing.score)
                    existing.score_source = item.score_source or "manual"
                elif item.rating in LEGACY_RATING_TO_SCORE:
                    existing.rating = item.rating
                    existing.score = LEGACY_RATING_TO_SCORE[item.rating]
                    existing.score_source = item.score_source or "manual"
            existing.comment = existing.comment or item.comment

            if existing.notify_on_complete and existing.status == "completed" and (was_running or content_changed):
                db.flush()
                claimed = (
                    db.query(AITask)
                    .filter(AITask.id == existing.id, AITask.notify_on_complete.is_(True))
                    .update({AITask.notify_on_complete: False}, synchronize_session=False)
                )
                existing.notify_on_complete = False
                if claimed:
                    cleared_run_ids.extend(_clear_active_run_notify(db, user_id, existing))
                    key = (existing.source, existing.session_id)
                    if key not in notified_task_keys:
                        notified_task_keys.add(key)
                        pending_notify_tasks.append(existing)

            target = existing
            updated += 1
        else:
            data = item.model_dump(exclude={"messages", "event_time", "is_placeholder", "running_since"})
            if data.get("score") is not None:
                data["score"] = round(float(data["score"]), 1)
                data["rating"] = score_to_rating(data["score"])
                data["score_source"] = data.get("score_source") or "manual"
            elif data.get("rating") in LEGACY_RATING_TO_SCORE:
                data["score"] = LEGACY_RATING_TO_SCORE[data["rating"]]
                data["score_source"] = data.get("score_source") or "manual"
            data["sort_time"] = item.sort_time or now
            if not data.get("raw_session_id"):
                data["raw_session_id"] = _root_session_id(item.session_id)
            new_task = AITask(
                **data,
                user_id=user_id,
                messages_json=messages_str,
                status_updated_at=now,
                running_since=(running_since_utc or now) if item.status == "running" else None,
                last_event_at=event_at,
                last_content_at=event_at if item.status == "completed" else None,
                is_placeholder=(
                    item.status == "running" and item.is_placeholder and item.total_tokens == 0
                    and not any(m.role == "assistant" for m in (item.messages or []))
                ),
                created_at=now,
                updated_at=now,
            )
            db.add(new_task)
            db.flush()
            existing_map[(item.source, item.session_id)] = new_task
            target = new_task
            inserted += 1

        stale_had_notify = _cleanup_stale_split_rows(db, user_id, target, existing_map, exclude_sids=sids, event_at=event_at)
        if target.status == "completed":
            sibling_had_notify = _settle_sibling_running_rows(db, user_id, target, now, existing_map, exclude_sids=sids, event_at=event_at)
            if sibling_had_notify or stale_had_notify:
                cleared_run_ids.extend(_clear_active_run_notify(db, user_id, target))
                key = (target.source, target.session_id)
                if key not in notified_task_keys:
                    notified_task_keys.add(key)
                    pending_notify_tasks.append(target)
        try:
            from app.remote import remote_hub

            bound_remote_runs.extend(remote_hub.bind_task_for_session_in_db(db, user_id, target))
        except Exception:
            logger.exception("上报回写远程任务绑定失败: user_id=%s task_id=%s sid=%s", user_id, target.id, target.session_id)

    db.commit()
    _notify_hub_cleared_runs(cleared_run_ids)
    if bound_remote_runs:
        try:
            from app.remote import remote_hub

            remote_hub.notify_runs_task_bound(user_id, bound_remote_runs)
        except Exception:
            logger.exception("广播远程任务绑定事件失败: user_id=%s runs=%s", user_id, len(bound_remote_runs))
    for t in pending_notify_tasks:
        logger.info("触发任务完成 Bark 推送入队: user_id=%s task_id=%s sid=%s", user_id, t.id, (t.session_id or "")[:12])
        notifier.notify_task_completed_async(_task_notify_snapshot(t), outcome="completed")
    if skipped > 0:
        log_fn = logger.warning if skipped_foreign > 0 else logger.info
        log_fn(
            "批量上报存在跳过: user_id=%s total=%s ins=%s upd=%s stale=%s foreign=%s sample_sids=%s",
            user_id, len(tasks), inserted, updated, skipped_stale, skipped_foreign, skipped_sample_sids,
        )
    elif tasks:
        src_counts = dict(Counter(t.source for t in tasks))
        logger.info(
            "批量上报完成: user_id=%s total=%s ins=%s upd=%s sources=%s",
            user_id, len(tasks), inserted, updated, src_counts,
        )
    if detail_out is not None:
        detail_out["skipped_stale"] = skipped_stale
        detail_out["skipped_foreign"] = skipped_foreign
    return inserted, updated, skipped


def cancel_running_placeholder(
    db: Session,
    user_id: int,
    source: str,
    session_id: str,
    event_time: Optional[datetime] = None,
) -> Tuple[int, int]:
    """
    结束/取消时发现本地无模型回复（如首轮开始后秒取消）：
    - 0 Token 且无人工编辑的纯占位行直接删除；
    - 已有历史 Token 或人工编辑的记录不删除，仅将状态收敛为 completed。
    返回 (deleted, completed)。
    """
    begin_write(db)
    now = utcnow()
    event_at = _to_utc_naive(event_time)
    root_sid = _root_session_id(session_id)
    rows = (
        db.query(AITask)
        .filter(
            AITask.user_id == user_id,
            AITask.source == source,
            or_(
                AITask.session_id == session_id,
                AITask.session_id == root_sid,
                AITask.session_id.like(f"{root_sid}_%"),
            ),
        )
        .all()
    )
    deleted = completed = 0
    for r in rows:
        if r.session_id != session_id and _root_session_id(r.session_id) != root_sid:
            continue
        if r.status != "running":
            continue
        if event_at is not None and r.last_event_at is not None and event_at < r.last_event_at:
            continue
        if is_pure_placeholder(r):
            db.delete(r)
            deleted += 1
        else:
            r.status = "completed"
            r.running_since = None
            r.notify_on_complete = False
            r.status_updated_at = now
            if event_at is not None and (r.last_event_at is None or event_at >= r.last_event_at):
                r.last_event_at = event_at
            r.updated_at = now
            completed += 1
    db.commit()
    if deleted > 0 or completed > 0:
        logger.info(
            "取消运行占位收敛: user_id=%s src=%s sid=%s deleted=%s completed=%s",
            user_id, source, (session_id or "")[:8], deleted, completed,
        )
    return deleted, completed


@dataclass
class TaskFilter:
    """列表、汇总、趋势共用的筛选条件；user_id 必填，只能看自己的数据"""
    user_id: int
    date_from: Optional[date] = None
    date_to: Optional[date] = None
    source: Optional[str] = None
    model_name: Optional[str] = None
    device_name: Optional[str] = None
    rating: Optional[str] = None
    keyword: Optional[str] = None
    favorited: Optional[bool] = None
    cost_range: Optional[str] = None
    status: Optional[str] = None
    score_source: Optional[str] = None


def apply_filter(
    query: Query, f: TaskFilter, for_stats: bool = False, now: Optional[datetime] = None,
    resume_followups: bool = False,
) -> Query:
    query = query.filter(AITask.user_id == f.user_id)
    # 统计接口排除 0 Token 的进行中占位记录（避免拉低平均费用和污染报表），有历史消耗的追问任务保留
    if for_stats:
        query = query.filter(AITask.is_placeholder.is_(False), ~((AITask.status == "running") & (func.coalesce(AITask.total_tokens, 0) == 0)))
    if f.date_from:
        query = query.filter(AITask.task_date >= f.date_from)
    if f.date_to:
        query = query.filter(AITask.task_date <= f.date_to)
    if f.source:
        query = query.filter(AITask.source == f.source)
    if f.model_name:
        query = query.filter(AITask.model_name == f.model_name)
    if f.device_name:
        query = query.filter(AITask.device_name == f.device_name)
    # 批量打分从“未评分”筛选发起后，主分已保存的待归因项仍应允许在原范围内续跑。
    pending = (
        (AITask.score_source == "auto") & AITask.score_meta_json.contains('"followup_pending"', autoescape=True)
        if resume_followups else False
    )
    if f.rating:
        if f.rating == "未评价":
            query = query.filter(or_(pending, AITask.score.is_(None) & or_(AITask.rating.is_(None), AITask.rating == "")))
        else:
            query = query.filter(AITask.rating == f.rating)
    if f.score_source:
        if f.score_source == "manual":
            query = query.filter(AITask.score_source == "manual")
        elif f.score_source == "auto":
            query = query.filter(AITask.score_source == "auto")
        elif f.score_source == "skipped":
            query = query.filter(AITask.score_source == "skipped")
        elif f.score_source == "unscored":
            query = query.filter(or_(
                pending,
                AITask.score.is_(None)
                & or_(AITask.rating.is_(None), AITask.rating == "")
                & or_(AITask.score_source.is_(None), AITask.score_source == ""),
            ))
        elif f.score_source == "followup":
            query = query.filter(
                or_(
                    AITask.needs_review.is_(True),
                    (AITask.score_source == "auto") & (func.coalesce(AITask.penalty_score, 0.0) > 0),
                )
            )
    if f.cost_range and f.cost_range in COST_BUCKET_MAP:
        lo, hi = COST_BUCKET_MAP[f.cost_range]
        cost_col = func.coalesce(AITask.cost, 0.0)
        if lo > 0:
            query = query.filter(cost_col > lo)
        if hi is not None:
            query = query.filter(cost_col <= hi)
    if f.favorited is True:
        query = query.filter(AITask.is_favorited.is_(True))
    elif f.favorited is False:
        query = query.filter(or_(AITask.is_favorited.is_(False), AITask.is_favorited.is_(None)))
    if f.status in ("running", "completed"):
        cutoff = _running_cutoff(now)
        if f.status == "running":
            query = query.filter(_effective_running_expr(cutoff))
        else:
            query = query.filter(~_effective_running_expr(cutoff))
    if f.keyword and f.keyword.strip():
        kw_pattern = f"%{f.keyword.strip()}%"
        query = query.filter(
            or_(
                AITask.task_name.ilike(kw_pattern),
                AITask.questions.ilike(kw_pattern),
                AITask.comment.ilike(kw_pattern),
                AITask.session_id.ilike(kw_pattern),
                AITask.short_id.ilike(kw_pattern)
            )
        )
    return query


def get_tasks(
    db: Session,
    f: TaskFilter,
    sort_by: str = "sort_time",
    order: str = "desc",
    skip: int = 0,
    limit: int = 20
) -> Tuple[int, int, List[TaskListItemResponse]]:
    now = utcnow()
    cutoff = _running_cutoff(now)
    running_expr = _effective_running_expr(cutoff)

    query = apply_filter(db.query(AITask.id), f, now=now)
    total = query.count()
    running_count = query.filter(running_expr).count()

    # 有效进行中的任务始终自动置顶，再按所选字段排序（时间列默认按完成时间，同分钟按 sort_time 与 id 兜底）
    running_rank = case((running_expr, 0), else_=1)
    sort_col = SORTABLE.get(sort_by, END_TIME_SORT_EXPR)
    is_end_sort = sort_col is END_TIME_SORT_EXPR
    if order.lower() == "asc":
        if is_end_sort:
            query = query.order_by(
                running_rank.asc(), sort_col.asc().nulls_last(), AITask.sort_time.asc().nulls_last(), AITask.id.asc()
            )
        else:
            query = query.order_by(running_rank.asc(), sort_col.asc().nulls_last(), AITask.id.asc())
    else:
        if is_end_sort:
            query = query.order_by(
                running_rank.asc(), sort_col.desc().nulls_last(), AITask.sort_time.desc().nulls_last(), AITask.id.desc()
            )
        else:
            query = query.order_by(running_rank.asc(), sort_col.desc().nulls_last(), AITask.id.desc())

    # 排序和分页只处理主键，避免临时排序表携带对话和评分等大字段。
    ids = [tid for (tid,) in query.offset(skip).limit(limit).all()]
    rows = {
        row.id: row for row in db.query(AITask).filter(AITask.user_id == f.user_id, AITask.id.in_(ids)).all()
    } if ids else {}
    items = [
        _apply_effective_status(TaskListItemResponse.model_validate(rows[tid]), rows[tid], now)
        for tid in ids if tid in rows
    ]
    return total, running_count, items


def _own_task(db: Session, user_id: int, task_id: int, with_messages: bool = False) -> Optional[AITask]:
    q = db.query(AITask).filter(AITask.id == task_id, AITask.user_id == user_id)
    if with_messages:
        q = q.options(undefer(AITask.messages_json))
    return q.first()


def _parse_messages(r: AITask) -> List[ChatMessageItem]:
    if not r.messages_json:
        return []
    try:
        return [ChatMessageItem(**m) for m in json.loads(r.messages_json)]
    except (ValueError, TypeError) as exc:
        logger.warning("任务对话 JSON 解析失败: task_id=%s err=%s", r.id, exc)
        return []


def _active_share_info(r: AITask, now: Optional[datetime] = None) -> Tuple[Optional[str], Optional[datetime]]:
    now = now or utcnow()
    if not r.share_token:
        return None, None
    if r.share_expires_at and r.share_expires_at <= now:
        return None, None
    exp_cst = r.share_expires_at.replace(tzinfo=timezone.utc).astimezone(CST) if r.share_expires_at else None
    return r.share_token, exp_cst


def get_task_detail(db: Session, user_id: int, task_id: int) -> Optional[TaskDetailResponse]:
    r = _own_task(db, user_id, task_id, with_messages=True)
    if not r:
        return None

    now = utcnow()
    detail = TaskDetailResponse.model_validate(r)
    _apply_effective_status(detail, r, now)
    detail.messages = _parse_messages(r)
    detail.share_token, detail.share_expires_at = _active_share_info(r, now)
    return detail


def update_task_review(db: Session, user_id: int, task_id: int, review: TaskReviewRequest) -> Optional[AITask]:
    begin_write(db)
    task = _own_task(db, user_id, task_id)
    if not task:
        return None

    if review.task_name is not None:
        task.task_name = review.task_name
        task.name_customized = True

    if review.clear_score is True or (review.rating == "" and review.score is None):
        # 撤销人工/AI 评分，恢复未评状态：
        # - 保留别人挂在本任务上的 followup_fixes（便于下次重评继续生效）
        # - 解除本任务曾作为“修复会话”挂到前置任务的连带扣分，避免撤销后残留幽灵扣分
        old_meta = parse_score_meta(task.score_meta_json)
        old_origin_id = (old_meta.get("fixed_origin") or {}).get("task_id")
        if old_origin_id:
            _detach_old_followup_link(db, user_id, task.id, old_origin_id)
        task.score = None
        task.rating = None
        task.score_source = None
        task.raw_score = None
        task.score_confidence = None
        task.needs_review = False
        kept = {}
        if old_meta.get("followup_fixes"):
            kept["followup_fixes"] = old_meta["followup_fixes"]
        task.score_meta_json = dump_score_meta(kept)
    elif review.score is not None:
        val = round(float(review.score), 1)
        old_meta = parse_score_meta(task.score_meta_json)
        if task.score_source == "skipped" or old_meta.get("skipped"):
            kept = {"followup_fixes": old_meta["followup_fixes"]} if old_meta.get("followup_fixes") else {}
            task.score_meta_json = dump_score_meta(kept)
        task.score = val
        task.rating = score_to_rating(val)
        task.score_source = "manual"
        task.raw_score = None
        task.score_confidence = None
        task.needs_review = False
    elif review.rating in LEGACY_RATING_TO_SCORE:
        val = LEGACY_RATING_TO_SCORE[review.rating]
        old_meta = parse_score_meta(task.score_meta_json)
        if task.score_source == "skipped" or old_meta.get("skipped"):
            kept = {"followup_fixes": old_meta["followup_fixes"]} if old_meta.get("followup_fixes") else {}
            task.score_meta_json = dump_score_meta(kept)
        task.score = val
        task.rating = review.rating
        task.score_source = "manual"
        task.raw_score = None
        task.score_confidence = None
        task.needs_review = False

    if review.dismiss_review is True:
        task.needs_review = False
    if review.comment is not None:
        task.comment = review.comment.strip() or None
    if review.is_favorited is not None:
        task.is_favorited = review.is_favorited
    cleared_run_ids: List[str] = []
    if review.notify_on_complete is not None:
        if review.notify_on_complete and not notifier.bark_enabled():
            raise ValueError("服务端尚未配置 BARK_URL，无法开启完成通知")
        task.notify_on_complete = bool(review.notify_on_complete)
        if not task.notify_on_complete:
            cleared_run_ids = _clear_active_run_notify(db, user_id, task)

    task.updated_at = utcnow()
    db.commit()
    _notify_hub_cleared_runs(cleared_run_ids)
    db.refresh(task)
    actions: List[str] = []
    if review.clear_score is True or (review.rating == "" and review.score is None):
        actions.append("clear_score")
    elif review.score is not None or review.rating in LEGACY_RATING_TO_SCORE:
        actions.append(f"manual_score={task.score}")
    if review.dismiss_review is True:
        actions.append("dismiss_review")
    if review.notify_on_complete is not None:
        actions.append(f"notify={task.notify_on_complete}")
    if review.task_name is not None:
        actions.append("rename")
    if actions:
        logger.info("任务复盘更新: user_id=%s task_id=%s actions=%s", user_id, task.id, ",".join(actions))
    return task


def create_task_share(db: Session, user_id: int, task_id: int, hours: int) -> Optional[Tuple[str, datetime]]:
    """生成或续期免登录分享令牌；已有未过期令牌则复用并顺延有效期"""
    task = _own_task(db, user_id, task_id)
    if not task:
        return None
    now = utcnow()
    if not task.share_token or (task.share_expires_at and task.share_expires_at <= now):
        task.share_token = secrets.token_urlsafe(16)
    task.share_expires_at = now + timedelta(hours=hours)
    db.commit()
    exp_cst = task.share_expires_at.replace(tzinfo=timezone.utc).astimezone(CST)
    logger.info(
        "创建/续期分享链接: user_id=%s task_id=%s hours=%s token_prefix=%s",
        user_id, task.id, hours, task.share_token[:4],
    )
    return task.share_token, exp_cst


def revoke_task_share(db: Session, user_id: int, task_id: int) -> bool:
    task = _own_task(db, user_id, task_id)
    if not task:
        return False
    task.share_token = None
    task.share_expires_at = None
    db.commit()
    logger.info("撤销分享链接: user_id=%s task_id=%s", user_id, task.id)
    return True


def get_shared_task(db: Session, share_token: str) -> Tuple[str, Optional[SharedTaskResponse]]:
    if not share_token:
        return "not_found", None
    r = (
        db.query(AITask)
        .options(undefer(AITask.messages_json))
        .filter(AITask.share_token == share_token)
        .first()
    )
    if not r:
        return "not_found", None
    now = utcnow()
    if r.share_expires_at and r.share_expires_at <= now:
        return "expired", None
    exp_cst = r.share_expires_at.replace(tzinfo=timezone.utc).astimezone(CST) if r.share_expires_at else None
    return "ok", SharedTaskResponse(
        task_date=r.task_date,
        source=r.source,
        session_id=r.session_id,
        short_id=r.short_id,
        model_name=r.model_name,
        last_model=r.last_model,
        reasoning_effort=r.reasoning_effort,
        task_name=r.task_name,
        start_time=r.start_time,
        end_time=r.end_time,
        rounds=r.rounds,
        input_tokens=r.input_tokens,
        output_tokens=r.output_tokens,
        cache_read_tokens=r.cache_read_tokens,
        cache_write_tokens=r.cache_write_tokens,
        total_tokens=r.total_tokens,
        cost=r.cost,
        cost_str=r.cost_str,
        pricing_missing=r.pricing_missing,
        device_name=r.device_name,
        share_expires_at=exp_cst,
        messages=_parse_messages(r),
    )


# 1–10 生效分表达式：优先使用精确分 score，兜底兼容历史三档 rating
SCORE_EXPR = case(
    (AITask.score.isnot(None), AITask.score),
    (AITask.rating == "好", 10.0),
    (AITask.rating == "中", 5.5),
    (AITask.rating == "差", 1.0),
    else_=None,
)

# 6 档规模加权权重（与 scorer.calc_score_weight 严格一致）：
# 极轻 0.25× / 轻量 0.5× / 常规 1.0× / 中大型 2.0× / 重型 3.0× / 超大型 4.0×
_R_COL = func.coalesce(AITask.rounds, 0)
_OUT_COL = func.coalesce(AITask.output_tokens, 0)
_COST_COL = func.coalesce(AITask.cost, 0.0)
WEIGHT_EXPR = case(
    (
        ((_R_COL <= 1) & (_OUT_COL < 4000) & (_COST_COL < 0.5))
        | ((_OUT_COL < 2000) & (_COST_COL < 0.3)),
        0.25,
    ),
    ((_OUT_COL >= 350000) | (_COST_COL >= 20.0), 4.0),
    (
        (_OUT_COL >= 150000)
        | (_COST_COL >= 10.0)
        | ((_R_COL >= 16) & ((_OUT_COL >= 50000) | (_COST_COL >= 4.0))),
        3.0,
    ),
    (
        (_OUT_COL >= 50000)
        | (_COST_COL >= 4.0)
        | ((_R_COL >= 8) & ((_OUT_COL >= 20000) | (_COST_COL >= 1.5))),
        2.0,
    ),
    ((_OUT_COL < 15000) & (_COST_COL < 1.0) & (_R_COL <= 4), 0.5),
    else_=1.0,
)


# 汇总查询累加字段名（与 _agg_columns 顺序严格一致，供合计行复用）
_AGG_SUM_KEYS = (
    "usage_count",
    "rounds",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "total_tokens",
    "cost",
    "rated_count",
    "manual_rated_count",
    "auto_rated_count",
    "good_count",
    "medium_count",
    "poor_count",
    "weighted_score_sum",
    "score_weight_sum",
    "score_sum",
    "non_light_rated_count",
    "non_light_weighted_score_sum",
    "non_light_score_weight_sum",
    "non_light_score_sum",
    "unpriced_count",
)


def _agg_columns():
    non_light_cond = SCORE_EXPR.isnot(None) & (WEIGHT_EXPR > 0.25)
    return (
        func.count(AITask.id),
        func.coalesce(func.sum(AITask.rounds), 0),
        func.coalesce(func.sum(AITask.input_tokens), 0),
        func.coalesce(func.sum(AITask.output_tokens), 0),
        func.coalesce(func.sum(AITask.cache_read_tokens), 0),
        func.coalesce(func.sum(AITask.cache_write_tokens), 0),
        func.coalesce(func.sum(AITask.total_tokens), 0),
        func.coalesce(func.sum(AITask.cost), 0.0),
        func.count(SCORE_EXPR),
        func.coalesce(
            func.sum(case((SCORE_EXPR.isnot(None) & or_(AITask.score_source == "manual", AITask.score_source.is_(None)), 1), else_=0)),
            0,
        ),
        func.coalesce(func.sum(case((SCORE_EXPR.isnot(None) & (AITask.score_source == "auto"), 1), else_=0)), 0),
        func.coalesce(func.sum(case((SCORE_EXPR >= 7.5, 1), else_=0)), 0),
        func.coalesce(func.sum(case(((SCORE_EXPR >= 4.5) & (SCORE_EXPR < 7.5), 1), else_=0)), 0),
        func.coalesce(func.sum(case((SCORE_EXPR < 4.5, 1), else_=0)), 0),
        func.coalesce(func.sum(case((SCORE_EXPR.isnot(None), SCORE_EXPR * WEIGHT_EXPR), else_=0.0)), 0.0),
        func.coalesce(func.sum(case((SCORE_EXPR.isnot(None), WEIGHT_EXPR), else_=0.0)), 0.0),
        func.coalesce(func.sum(case((SCORE_EXPR.isnot(None), SCORE_EXPR), else_=0.0)), 0.0),
        func.coalesce(func.sum(case((non_light_cond, 1), else_=0)), 0),
        func.coalesce(func.sum(case((non_light_cond, SCORE_EXPR * WEIGHT_EXPR), else_=0.0)), 0.0),
        func.coalesce(func.sum(case((non_light_cond, WEIGHT_EXPR), else_=0.0)), 0.0),
        func.coalesce(func.sum(case((non_light_cond, SCORE_EXPR), else_=0.0)), 0.0),
        func.count(case((or_(
            AITask.pricing_missing.is_(True),
            AITask.pricing_missing.is_(None) & (AITask.total_tokens > 0) & (AITask.cost == 0),
        ), 1))),
    )


def _to_agg(values) -> dict:
    sums = dict(zip(_AGG_SUM_KEYS, values))
    usage = int(sums["usage_count"] or 0)
    rounds = int(sums["rounds"] or 0)
    inp = int(sums["input_tokens"] or 0)
    out = int(sums["output_tokens"] or 0)
    cr = int(sums["cache_read_tokens"] or 0)
    cw = int(sums["cache_write_tokens"] or 0)
    tokens = int(sums["total_tokens"] or 0)
    cost = float(sums["cost"] or 0.0)
    rated_count = int(sums["rated_count"] or 0)
    w_sum = float(sums["weighted_score_sum"] or 0.0)
    w_total = float(sums["score_weight_sum"] or 0.0)
    s_sum = float(sums["score_sum"] or 0.0)
    nl_rated = int(sums["non_light_rated_count"] or 0)
    nl_w_sum = float(sums["non_light_weighted_score_sum"] or 0.0)
    nl_w_total = float(sums["non_light_score_weight_sum"] or 0.0)
    nl_s_sum = float(sums["non_light_score_sum"] or 0.0)
    avg_score = round(w_sum / w_total, 2) if w_total > 0 else None
    simple_avg = round(s_sum / rated_count, 2) if rated_count > 0 else None
    nl_avg = round(nl_w_sum / nl_w_total, 2) if nl_w_total > 0 else None
    prompt_tokens = inp + cr + cw
    return dict(
        usage_count=usage,
        rounds=rounds,
        input_tokens=inp,
        output_tokens=out,
        cache_read_tokens=cr,
        cache_write_tokens=cw,
        total_tokens=tokens,
        cost=round(cost, 4),
        avg_cost=round(cost / usage, 4) if usage else 0.0,
        unpriced_count=int(sums["unpriced_count"] or 0),
        cache_hit_rate=round(cr * 100.0 / prompt_tokens, 2) if prompt_tokens > 0 else None,
        cost_per_m_tokens=round(cost * 1_000_000.0 / tokens, 4) if tokens > 0 else None,
        rated_count=rated_count,
        manual_rated_count=int(sums["manual_rated_count"] or 0),
        auto_rated_count=int(sums["auto_rated_count"] or 0),
        good_count=int(sums["good_count"] or 0),
        medium_count=int(sums["medium_count"] or 0),
        poor_count=int(sums["poor_count"] or 0),
        avg_score=avg_score,
        simple_avg_score=simple_avg,
        weighted_score_sum=round(w_sum, 4),
        score_weight_sum=round(w_total, 4),
        score_sum=round(s_sum, 4),
        non_light_rated_count=nl_rated,
        non_light_avg_score=nl_avg,
        non_light_weighted_score_sum=round(nl_w_sum, 4),
        non_light_score_weight_sum=round(nl_w_total, 4),
        non_light_score_sum=round(nl_s_sum, 4),
    )


def get_stats_summary(db: Session, f: TaskFilter) -> StatsSummaryResponse:
    return StatsSummaryResponse(**_to_agg(apply_filter(db.query(*_agg_columns()), f, for_stats=True).one()))


# 报表分组维度 -> 分组列
REPORT_GROUPS = {
    "model": (AITask.model_name, AITask.source),
    "source": (AITask.source,),
    "device": (func.coalesce(AITask.device_name, "未知"),),
    "date": (AITask.task_date,),
}


def get_report(db: Session, f: TaskFilter, group_by: str) -> ReportResponse:
    """按模型 / 工具 / 设备 / 日期汇总使用次数、缓存命中率、费用与多轮加权平均评分，附合计行"""
    cols = REPORT_GROUPS[group_by]
    rows = apply_filter(db.query(*cols, *_agg_columns()), f, for_stats=True).group_by(*cols).all()

    report_rows = []
    float_keys = {
        "cost",
        "weighted_score_sum",
        "score_weight_sum",
        "score_sum",
        "non_light_weighted_score_sum",
        "non_light_score_weight_sum",
        "non_light_score_sum",
    }
    tot = {k: (0.0 if k in float_keys else 0) for k in _AGG_SUM_KEYS}
    for r in rows:
        keys, values = r[:len(cols)], r[len(cols):]
        for k, v in zip(_AGG_SUM_KEYS, values):
            tot[k] += v or 0
        report_rows.append(ReportRow(
            key=str(keys[0]),
            source=keys[1] if group_by == "model" else None,
            **_to_agg(values)
        ))
    if group_by == "date":
        report_rows.sort(key=lambda x: x.key, reverse=True)
    else:
        report_rows.sort(key=lambda x: (x.usage_count, x.cost), reverse=True)

    total = Aggregate(**_to_agg(tuple(tot[k] for k in _AGG_SUM_KEYS)))
    return ReportResponse(group_by=group_by, rows=report_rows, total=total)


MAX_TREND_DAYS = 180


def get_stats_trend(db: Session, f: TaskFilter) -> StatsTrendResponse:
    """筛选范围内每日使用次数（分工具）、Token 与费用；没给日期时取近 120 天，最多 180 天，空日期补 0"""
    end = f.date_to or today_cst()
    start = f.date_from or end - timedelta(days=119)
    start = max(start, end - timedelta(days=MAX_TREND_DAYS - 1))
    ranged = TaskFilter(**{**f.__dict__, "date_from": start, "date_to": end})

    rows = apply_filter(db.query(
        AITask.task_date,
        AITask.source,
        func.count(AITask.id),
        func.coalesce(func.sum(AITask.rounds), 0),
        func.coalesce(func.sum(AITask.total_tokens), 0),
        func.coalesce(func.sum(AITask.cost), 0.0),
    ), ranged, for_stats=True).group_by(AITask.task_date, AITask.source).all()

    by_date = {}
    for d, src, cnt, rounds_cnt, tokens, cost in rows:
        p = by_date.setdefault(d, TrendPoint(task_date=d, usage_count=0, rounds=0, total_tokens=0, cost=0.0))
        p.usage_count += cnt
        p.rounds += int(rounds_cnt or 0)
        p.total_tokens += tokens
        p.cost = round(p.cost + cost, 4)
        p.by_source[src] = cnt
        p.rounds_by_source[src] = int(rounds_cnt or 0)
        p.cost_by_source[src] = round(cost, 4)

    daily = []
    for i in range((end - start).days + 1):
        d = start + timedelta(days=i)
        daily.append(by_date.get(d) or TrendPoint(task_date=d, usage_count=0, rounds=0, total_tokens=0, cost=0.0))
    return StatsTrendResponse(daily=daily)


def get_insights(db: Session, f: TaskFilter) -> InsightsResponse:
    """统计图数据：按模型汇总、单次费用分布"""
    report = get_report(db, f, "model")

    cost_col = func.coalesce(AITask.cost, 0.0)
    cost_case = case(
        *[(cost_col <= hi, i) for i, (_, _, _, hi) in enumerate(COST_BUCKETS) if hi is not None],
        else_=len(COST_BUCKETS) - 1
    )
    bucket_rows = dict(
        (idx, (cnt, cost)) for idx, cnt, cost in apply_filter(db.query(
            cost_case, func.count(AITask.id), func.coalesce(func.sum(AITask.cost), 0.0)
        ), f, for_stats=True).group_by(cost_case).all()
    )
    buckets = [
        CostBucket(label=label, min_cost=lo, max_cost=hi,
                   usage_count=bucket_rows.get(i, (0, 0.0))[0], cost=round(bucket_rows.get(i, (0, 0.0))[1], 4))
        for i, (_, label, lo, hi) in enumerate(COST_BUCKETS)
    ]

    return InsightsResponse(models=report.rows, model_total=report.total, cost_buckets=buckets)


def get_meta(db: Session, user_id: int) -> MetaResponse:
    rows = apply_filter(
        db.query(AITask.source, AITask.model_name, AITask.device_name), TaskFilter(user_id), for_stats=True
    ).distinct().all()
    models = [
        ModelOption(source=src, model_name=model)
        for src, model in sorted({(src, model) for src, model, _ in rows if model})
    ]
    devices = sorted({device for _, _, device in rows if device})
    return MetaResponse(
        models=models,
        devices=devices,
        version=config.APP_VERSION,
        ai_score_enabled=ai_score_enabled(),
        ai_score_model=config.GEMINI_DECISION_MODEL if ai_score_enabled() else "",
        bark_enabled=notifier.bark_enabled(),
        voice_enabled=voice.voice_enabled(),
        voice_transcribe_model=config.GEMINI_VOICE_TRANSCRIBE_MODEL if voice.voice_enabled() else "",
        voice_refine_model=config.GEMINI_VOICE_REFINE_MODEL if voice.voice_enabled() else "",
        voice_refine_thinking_level=config.GEMINI_VOICE_REFINE_THINKING_LEVEL if voice.voice_enabled() else "",
    )


def select_ai_score_candidates(
    db: Session,
    user_id: int,
    req: AIScoreBatchRequest,
    mark_sensitive: bool = False,
) -> Tuple[List[int], AIScorePreviewResponse]:
    """
    按当前筛选范围筛选可批量 AI 打分的已完成会话（按时间正序排列，便于后续修复会话准确归因前置会话）。
    始终跳过人工锁定（score_source == 'manual'）、已标注跳过（score_source == 'skipped'）、命中敏感/隐私规则及正在运行中的会话。
    """
    now = utcnow()
    cutoff = _running_cutoff(now)
    f = TaskFilter(
        user_id=user_id,
        date_from=req.date_from,
        date_to=req.date_to,
        source=req.source,
        model_name=req.model_name,
        device_name=req.device_name,
        rating=req.rating,
        keyword=req.keyword,
        favorited=req.favorited,
        cost_range=req.cost_range,
        status=req.status,
        score_source=req.score_source,
    )
    # 仅查询轻量元数据与 SQL LENGTH()，严禁在预览阶段把全量 messages_json 大文本加载到内存
    q = apply_filter(
        db.query(
            AITask.id,
            AITask.score_source,
            AITask.rounds,
            AITask.output_tokens,
            AITask.cost,
            func.coalesce(func.length(AITask.messages_json), 0),
            func.coalesce(func.length(AITask.questions), 0),
            func.coalesce(func.length(AITask.task_name), 0),
            AITask.questions,
            AITask.task_name,
            AITask.workspace_path,
            case((AITask.score_meta_json.contains('"followup_pending"', autoescape=True), AITask.score_meta_json)),
            # 仅对 <=4KB 的短消息顺带查出正文，用于过滤无有效 user 消息的空残片，避免大对话占内存
            case((func.coalesce(func.length(AITask.messages_json), 0).between(1, 4096), AITask.messages_json)),
        ),
        f,
        for_stats=True,
        now=now,
        resume_followups=req.check_followup and not req.include_auto,
    )
    q = q.filter(~_effective_running_expr(cutoff))
    if req.task_ids:
        q = q.filter(AITask.id.in_(req.task_ids))
    rows = q.order_by(AITask.sort_time.asc().nulls_last(), AITask.id.asc()).all()

    eligible_ids: List[int] = []
    per_task_tokens: List[int] = []
    skipped_manual = skipped_auto = skipped_light = skipped_empty = skipped_sensitive = 0
    sensitive_to_mark: List[Tuple[int, str, str]] = []
    est_tokens = pending_count = 0

    for tid, src, rounds, outp, cost, msg_len, q_len, title_len, q_text, t_name, ws_path, pending_meta, small_msgs_json in rows:
        if src == "manual":
            skipped_manual += 1
            continue
        if src == "skipped":
            skipped_sensitive += 1
            continue
        resume = (
            src == "auto" and not req.include_auto and req.check_followup
            and parse_score_meta(pending_meta).get("followup_pending")
        )
        if src == "auto" and not req.include_auto and not resume:
            skipped_auto += 1
            continue
        skip_hit = detect_sensitive_skip_reason(t_name, ws_path, q_text)
        if skip_hit:
            skipped_sensitive += 1
            if mark_sensitive:
                sensitive_to_mark.append((tid, skip_hit[0], skip_hit[1]))
            continue
        if req.skip_light_single_round and is_light_single_round(rounds, outp, cost):
            skipped_light += 1
            continue
        # 跳过无内容会话、跨天无有效用户提问的系统收尾残片，以及仅含 /compact 等纯控制命令的会话
        parsed_small_msgs = None
        if small_msgs_json:
            try:
                raw_msgs = json.loads(small_msgs_json)
                if isinstance(raw_msgs, list):
                    parsed_small_msgs = [m for m in raw_msgs if isinstance(m, dict)]
            except (TypeError, ValueError):
                parsed_small_msgs = None
        if (
            (not msg_len and not q_len)
            or (q_text or "").strip().startswith("1、[续] ")
            or is_control_only_questions(q_text)
            or (parsed_small_msgs is not None and is_empty_messages_fragment(q_text, parsed_small_msgs))
        ):
            skipped_empty += 1
            continue
        eligible_ids.append(tid)
        if resume:
            pending_count += 1
            continue
        t_est = estimate_tokens_from_lengths(msg_len, q_len, title_len)
        per_task_tokens.append(t_est)
        est_tokens += t_est

    if mark_sensitive and sensitive_to_mark:
        mark_ids = [item[0] for item in sensitive_to_mark]
        hit_map = {tid: (cat, reason) for tid, cat, reason in sensitive_to_mark}
        begin_write(db)
        to_update = db.query(AITask).populate_existing().filter(AITask.user_id == user_id, AITask.id.in_(mark_ids)).all()
        for row in to_update:
            if row.score_source != "manual":
                cat, reason = hit_map[row.id]
                mark_task_skipped(row, reason, cat, db=db, user_id=user_id)
        db.commit()

    est_cost = round(est_tokens * DECISION_INPUT_PRICE_PER_M / 1_000_000.0, 5)
    est_requests = estimate_packed_request_count(per_task_tokens)
    preview = AIScorePreviewResponse(
        total_matched=len(rows),
        eligible_count=len(eligible_ids),
        skipped_manual_count=skipped_manual,
        skipped_auto_count=skipped_auto,
        skipped_light_single_count=skipped_light,
        skipped_no_messages_count=skipped_empty,
        skipped_sensitive_count=skipped_sensitive,
        estimated_input_tokens=est_tokens,
        estimated_cost_usd=est_cost,
        estimated_requests=est_requests,
        pending_followup_count=pending_count,
        pack_max_tasks=config.GEMINI_DECISION_PACK_MAX_TASKS,
    )
    return eligible_ids, preview

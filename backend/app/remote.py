"""
远程执行调度中心：管理反连本机 Worker 与浏览器实时订阅连接、运行态缓存、断线重放与持久化审计。
"""
import asyncio
import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from fastapi import HTTPException, WebSocket
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import crud, notifier
from app.config import CST
from app.database import SessionLocal, begin_write
from app.models import AITask, RemoteRun, utcnow
from app.schemas import (
    RemoteDeviceInfo,
    RemoteRunResponse,
    RemoteStepItem,
    RemoteToolInfo,
)

TERMINAL_STATUSES = {"completed", "failed", "aborted"}
MAX_BUFFERED_EVENTS = 500
MAX_CACHED_FINISHED_RUNS = 80
MAX_OUTPUT_CHARS = 500_000
MAX_STEPS = 200

logger = logging.getLogger("ai_task_dashboard.remote")


def _utc_to_cst(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).astimezone(CST)
    return dt.astimezone(CST)


def _iso_utc(dt: Optional[datetime] = None) -> str:
    val = dt or utcnow()
    if val.tzinfo is None:
        return val.replace(tzinfo=timezone.utc).isoformat()
    return val.astimezone(timezone.utc).isoformat()


def _parse_steps(steps_json: Optional[str]) -> List[RemoteStepItem]:
    if not steps_json:
        return []
    try:
        raw = json.loads(steps_json)
        if not isinstance(raw, list):
            return []
        return [RemoteStepItem(**s) for s in raw if isinstance(s, dict) and s.get("title")]
    except (ValueError, TypeError):
        return []


def build_desktop_handoff_prompt(task: AITask, user_prompt: str, max_chars: int = 16000) -> str:
    """
    Antigravity 桌面 App 会话与 CLI 目录隔离，派生 CLI 新会话时把原任务最近上下文压缩为结构化交接种子。
    """
    msgs = crud._parse_messages(task)
    sections: List[str] = []
    used = 0
    # 优先保留最近的对话轮次，避免超长历史撑爆首轮提示
    for m in reversed(msgs):
        role = (m.role or "").strip().lower()
        if role not in ("user", "assistant"):
            continue
        content = (m.content or "").strip()
        if not content:
            continue
        if len(content) > 4000:
            content = content[:3600] + "\n...[已截断]..."
        label = "用户" if role == "user" else "助手"
        block = f"【{label}】\n{content}"
        if sections and used + len(block) > max_chars:
            break
        sections.append(block)
        used += len(block) + 2
    sections.reverse()

    title = (task.task_name or "").strip()
    ws = (task.workspace_path or "").strip()
    header_lines = [
        "以下是此前在 Antigravity 桌面端进行过的历史对话摘要，现在由你在同一项目目录继续推进。",
    ]
    if title:
        header_lines.append(f"原任务标题：{title}")
    if ws:
        header_lines.append(f"工作目录：{ws}")
    if sections:
        header_lines.append("\n--- 历史对话片段 ---")
        header_lines.append("\n\n".join(sections))
        header_lines.append("--- 历史对话结束 ---\n")
    header_lines.append("请基于以上上下文，继续执行用户的新指令：")
    header_lines.append(user_prompt.strip())
    return "\n".join(header_lines)


@dataclass(eq=False)
class WorkerConn:
    user_id: int
    device_name: str
    ws: WebSocket
    os_name: str = ""
    hostname: str = ""
    worker_version: str = ""
    tools: List[Dict[str, Any]] = field(default_factory=list)
    workspace_roots: List[str] = field(default_factory=list)
    allow_bypass_permissions: bool = False
    connected_at: datetime = field(default_factory=utcnow)
    last_heartbeat: datetime = field(default_factory=utcnow)
    active_run_ids: Set[str] = field(default_factory=set)
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def to_info(self) -> RemoteDeviceInfo:
        parsed_tools = []
        for t in self.tools:
            if isinstance(t, dict) and t.get("source"):
                parsed_tools.append(RemoteToolInfo(
                    source=str(t["source"]),
                    available=bool(t.get("available", True)),
                    version=str(t.get("version") or ""),
                    bin_path=str(t.get("bin_path") or ""),
                    supports_continue=bool(t.get("supports_continue", True)),
                ))
        return RemoteDeviceInfo(
            device_name=self.device_name,
            os_name=self.os_name,
            hostname=self.hostname,
            worker_version=self.worker_version,
            tools=parsed_tools,
            workspace_roots=list(self.workspace_roots),
            allow_bypass_permissions=bool(self.allow_bypass_permissions),
            active_run_ids=sorted(self.active_run_ids),
            connected_at=_utc_to_cst(self.connected_at),
            last_heartbeat=_utc_to_cst(self.last_heartbeat),
        )

    async def send_json(self, payload: Dict[str, Any]) -> bool:
        try:
            async with self.send_lock:
                await self.ws.send_json(payload)
            return True
        except Exception:
            return False


@dataclass(eq=False)
class BrowserConn:
    user_id: int
    ws: WebSocket
    subscribed_runs: Set[str] = field(default_factory=set)
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def send_json(self, payload: Dict[str, Any]) -> bool:
        try:
            async with self.send_lock:
                await self.ws.send_json(payload)
            return True
        except Exception:
            return False


@dataclass
class LiveRunState:
    id: str
    user_id: int
    task_id: Optional[int]
    result_task_id: Optional[int]
    device_name: str
    action: str
    source: str
    client_kind: Optional[str]
    target_session_id: Optional[str]
    result_session_id: Optional[str]
    workspace_path: Optional[str]
    model: Optional[str]
    effort: Optional[str] = None
    permission_mode: str = "auto"
    prompt: str = ""
    notify_on_complete: bool = False
    status: str = "queued"
    output_text: str = ""
    steps: List[Dict[str, Any]] = field(default_factory=list)
    error_message: Optional[str] = None
    last_seq: int = 0
    sync_pending: bool = False
    synced_to_task: bool = False
    settled_without_sync: bool = False
    prev_content_at: Optional[datetime] = None
    events: List[Dict[str, Any]] = field(default_factory=list)
    created_at: datetime = field(default_factory=utcnow)
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    session_lock_key: Optional[Tuple[int, str, str, str]] = None

    def to_response(self, *, synced_to_task: Optional[bool] = None) -> RemoteRunResponse:
        return RemoteRunResponse(
            id=self.id,
            task_id=self.task_id,
            result_task_id=self.result_task_id,
            device_name=self.device_name,
            action=self.action,
            source=self.source,
            client_kind=self.client_kind,
            target_session_id=self.target_session_id,
            result_session_id=self.result_session_id,
            workspace_path=self.workspace_path,
            model=self.model,
            effort=self.effort,
            permission_mode=self.permission_mode,
            prompt=self.prompt,
            notify_on_complete=bool(self.notify_on_complete),
            status=self.status,
            output_text=self.output_text,
            steps=[RemoteStepItem(**s) for s in self.steps],
            error_message=self.error_message,
            last_seq=self.last_seq,
            synced_to_task=self.synced_to_task if synced_to_task is None else bool(synced_to_task),
            created_at=_utc_to_cst(self.created_at),
            started_at=_utc_to_cst(self.started_at),
            finished_at=_utc_to_cst(self.finished_at),
        )


def _db_run_to_response(r: RemoteRun, *, synced_to_task: bool = False) -> RemoteRunResponse:
    return RemoteRunResponse(
        id=r.id,
        task_id=r.task_id,
        result_task_id=r.result_task_id,
        device_name=r.device_name,
        action=r.action,
        source=r.source,
        client_kind=r.client_kind,
        target_session_id=r.target_session_id,
        result_session_id=r.result_session_id,
        workspace_path=r.workspace_path,
        model=r.model,
        effort=getattr(r, "effort", None),
        permission_mode=r.permission_mode or "accept_edits",
        prompt=r.prompt,
        notify_on_complete=bool(getattr(r, "notify_on_complete", False)),
        status=r.status,
        output_text=r.output_text or "",
        steps=_parse_steps(r.steps_json),
        error_message=r.error_message,
        last_seq=r.last_seq or 0,
        synced_to_task=bool(synced_to_task),
        created_at=_utc_to_cst(r.created_at),
        started_at=_utc_to_cst(r.started_at),
        finished_at=_utc_to_cst(r.finished_at),
    )


class RemoteHub:
    """线程/协程安全的远程执行协调中心（单进程内存态 + SQLite 持久化兜底）"""

    def __init__(self) -> None:
        self._workers: Dict[Tuple[int, str], WorkerConn] = {}
        self._browsers: Dict[int, Set[BrowserConn]] = {}
        self._runs: Dict[str, LiveRunState] = {}
        self._session_locks: Dict[Tuple[int, str, str, str], str] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stream_saves: Dict[str, asyncio.Task] = {}
        self._deferred_bark_tasks: Dict[str, asyncio.Task] = {}
        self._deferred_bark_timeout: float = 8.0

    def reset(self) -> None:
        """供测试重置内存状态"""
        for t in list(self._deferred_bark_tasks.values()):
            if not t.done():
                t.cancel()
        self._deferred_bark_tasks.clear()
        for pending in self._stream_saves.values():
            pending.cancel()
        self._stream_saves.clear()
        self._workers.clear()
        self._browsers.clear()
        self._runs.clear()
        self._session_locks.clear()

    def _remember_loop(self) -> None:
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            pass

    def _cancel_deferred_bark(self, run_id: str) -> None:
        task = self._deferred_bark_tasks.pop(run_id, None)
        if task is not None and not task.done():
            task.cancel()

    def _clear_run_notify_in_loop(self, run_ids: List[str]) -> None:
        for rid in run_ids:
            st = self._runs.get(rid)
            if st is not None:
                st.notify_on_complete = False
            task = self._deferred_bark_tasks.pop(rid, None)
            if task is not None and not task.done():
                task.cancel()

    def clear_run_notify_memory(self, run_ids: List[str]) -> None:
        """供同步线程（如 crud 提交后）安全清理内存态通知标记并取消延迟推送定时器"""
        if not run_ids:
            return
        ids_copy = list(run_ids)
        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(self._clear_run_notify_in_loop, ids_copy)
                return
            except RuntimeError:
                pass
        self._clear_run_notify_in_loop(ids_copy)

    def _resolve_linked_task(
        self,
        db: Session,
        user_id: int,
        db_run: RemoteRun,
        matched_task: Optional[AITask] = None,
    ) -> Optional[AITask]:
        if matched_task is not None:
            return matched_task
        # 仅 continue 动作与原 task_id 是同一会话；derive_cli / new 只能绑定 result_task_id
        tid = db_run.result_task_id or (db_run.task_id if db_run.action == "continue" else None)
        if not tid:
            return None
        return db.query(AITask).filter(AITask.id == tid, AITask.user_id == user_id).first()

    @staticmethod
    def _linked_task_id(run_obj: Any) -> Optional[int]:
        return run_obj.result_task_id or (run_obj.task_id if run_obj.action == "continue" else None)

    def _load_linked_tasks_map(self, db: Session, user_id: int, runs: List[Any]) -> Dict[int, AITask]:
        tids = {tid for r in runs for tid in (self._linked_task_id(r),) if tid}
        if not tids:
            return {}
        rows = db.query(AITask).filter(AITask.user_id == user_id, AITask.id.in_(tids)).all()
        return {t.id: t for t in rows}

    @staticmethod
    def _is_run_synced_to_task(
        run_obj: Any,
        linked_task: Optional[AITask],
        *,
        explicit_sync_ok: bool = False,
    ) -> bool:
        """判断已完成的远程任务是否已同步入目标会话对话流，供前端决定是否收起重复的实时输出卡"""
        if getattr(run_obj, "status", None) != "completed" or getattr(run_obj, "error_message", None):
            return False
        if linked_task is None or linked_task.status != "completed":
            return False
        if crud.is_pure_placeholder(linked_task):
            return False
        has_output = bool((getattr(run_obj, "output_text", None) or "").strip())
        if has_output and not getattr(linked_task, "has_messages", False):
            return False
        if getattr(run_obj, "action", None) == "continue" and has_output and not explicit_sync_ok:
            prev_content_at = getattr(run_obj, "prev_content_at", None)
            if prev_content_at is not None:
                if linked_task.last_content_at is None or linked_task.last_content_at <= prev_content_at:
                    return False
                return True
            if getattr(run_obj, "settled_without_sync", False) and linked_task.last_content_at is None:
                return False
            ref_ts = getattr(run_obj, "started_at", None) or getattr(run_obj, "created_at", None)
            if ref_ts is not None:
                if linked_task.last_content_at is not None:
                    return linked_task.last_content_at >= ref_ts
                if linked_task.status_updated_at is not None:
                    return linked_task.status_updated_at >= ref_ts
        return True

    def _find_task_by_session(self, db: Session, user_id: int, source: str, sid: str) -> Optional[AITask]:
        if not sid:
            return None
        return (
            db.query(AITask)
            .filter(
                AITask.user_id == user_id,
                AITask.source == source,
                (AITask.session_id == sid) | (AITask.raw_session_id == sid),
            )
            .order_by(AITask.sort_time.desc(), AITask.id.desc())
            .first()
        )

    @staticmethod
    def _backfill_derived_task_fields(db_run: RemoteRun, task: AITask) -> None:
        if task.status != "running":
            return
        if db_run.notify_on_complete and not task.notify_on_complete:
            task.notify_on_complete = True
        if (task.total_tokens or 0) == 0:
            run_model = (db_run.model or "").strip() or None
            run_effort = (getattr(db_run, "effort", None) or "").strip().lower() or None
            if run_model and not task.last_model:
                task.last_model = run_model
            if run_effort and not task.reasoning_effort:
                task.reasoning_effort = run_effort

    def _ensure_task_for_derived_session(
        self,
        db: Session,
        user_id: int,
        db_run: RemoteRun,
        sid: str,
        now: datetime,
    ) -> Optional[AITask]:
        """
        derive_cli / new 拿到新 CLI session_id 时，立即关联已上报任务或创建标准 running 占位任务，
        并继承通知开关，使前端可在 1~2 秒内直接跳转到新会话无缝接管实时流与操作栏。
        """
        matched = self._find_task_by_session(db, user_id, db_run.source, sid)
        run_model = (db_run.model or "").strip() or None
        run_effort = (getattr(db_run, "effort", None) or "").strip().lower() or None
        if matched is not None:
            if db_run.action in ("derive_cli", "new"):
                self._backfill_derived_task_fields(db_run, matched)
            return matched

        if db_run.action not in ("derive_cli", "new") or db_run.status not in ("queued", "running"):
            return None

        now_cst = now.replace(tzinfo=timezone.utc).astimezone(CST)
        prompt_head = " ".join((db_run.prompt or "").split())[:48] or "远程 CLI 会话"
        placeholder = AITask(
            user_id=user_id,
            task_date=now_cst.date(),
            source=db_run.source,
            session_id=sid,
            raw_session_id=sid,
            short_id=sid[:8],
            model_name=run_model or "待定",
            last_model=run_model,
            reasoning_effort=run_effort,
            task_name=f"{prompt_head} ({sid[:8]})",
            start_time=now_cst.strftime("%H:%M"),
            end_time=now_cst.strftime("%H:%M"),
            sort_time=now_cst.replace(tzinfo=None),
            questions=prompt_head,
            q_count=1,
            rounds_summary="1 轮",
            rounds=1,
            input_tokens=0,
            output_tokens=0,
            cache_read_tokens=0,
            cache_write_tokens=0,
            total_tokens=0,
            token_detail="输入 0 | 输出 0",
            cost=0.0,
            cost_str="$0.00",
            device_name=db_run.device_name,
            workspace_path=db_run.workspace_path,
            client_kind=db_run.client_kind,
            status="running",
            status_updated_at=now,
            running_since=db_run.started_at or now,
            last_event_at=None,
            is_placeholder=True,
            notify_on_complete=bool(db_run.notify_on_complete),
            created_at=now,
            updated_at=now,
        )
        try:
            with db.begin_nested():
                db.add(placeholder)
                db.flush()
            return placeholder
        except IntegrityError:
            # 并发 Hook 刚抢先插入同一 (source, session_id)，回查并复用该行
            matched = self._find_task_by_session(db, user_id, db_run.source, sid)
            if matched is not None:
                self._backfill_derived_task_fields(db_run, matched)
            return matched

    def bind_task_for_session_in_db(self, db: Session, user_id: int, task: AITask) -> List[Tuple[str, int, str]]:
        """供 crud.upsert_tasks 在新/更新任务落库后反向绑定尚未关联 result_task_id 的 derive_cli / new 远程任务"""
        if task.id is None:
            return []
        sids = [s for s in {task.session_id, task.raw_session_id} if s]
        if not sids:
            return []
        runs = (
            db.query(RemoteRun)
            .filter(
                RemoteRun.user_id == user_id,
                RemoteRun.source == task.source,
                RemoteRun.action.in_(("derive_cli", "new")),
                RemoteRun.result_task_id.is_(None),
                RemoteRun.result_session_id.in_(sids),
            )
            .order_by(RemoteRun.created_at.desc())
            .all()
        )
        bound: List[Tuple[str, int, str]] = []
        for r in runs:
            r.result_task_id = task.id
            self._backfill_derived_task_fields(r, task)
            bound.append((r.id, task.id, r.result_session_id or ""))
        return bound

    def _apply_and_broadcast_task_bound(self, user_id: int, bindings: List[Tuple[str, int, str]]) -> None:
        for run_id, task_id, sid in bindings:
            st = self._runs.get(run_id)
            if st is None or st.user_id != user_id:
                continue
            st.result_task_id = task_id
            payload = {
                "type": "run_event",
                "run_id": run_id,
                "seq": st.last_seq,
                "event": "task_bound",
                "status": st.status,
                "task_id": st.task_id,
                "result_task_id": task_id,
                "session_id": st.result_session_id or sid,
                "run": st.to_response().model_dump(mode="json"),
                "ts": _iso_utc(),
            }
            loop = self._loop
            if loop is not None and loop.is_running():
                loop.create_task(self.broadcast_user(user_id, payload))

    def notify_runs_task_bound(self, user_id: int, bindings: List[Tuple[str, int, str]]) -> None:
        """提交后在事件循环线程安全同步内存态 result_task_id 并向浏览器广播 task_bound 事件"""
        if not bindings:
            return
        items = list(bindings)
        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(self._apply_and_broadcast_task_bound, user_id, items)
                return
            except RuntimeError:
                pass
        self._apply_and_broadcast_task_bound(user_id, items)

    def _build_bark_snapshot(
        self,
        db_run: RemoteRun,
        state: Optional[LiveRunState],
        linked_task: Optional[AITask],
    ) -> Dict[str, Any]:
        if linked_task is not None:
            return {
                "task_id": linked_task.id,
                "task_name": linked_task.task_name,
                "source": linked_task.source,
                "model_name": linked_task.model_name,
                "rounds": linked_task.rounds,
                "cost_str": linked_task.cost_str,
                "device_name": linked_task.device_name or db_run.device_name,
            }
        fallback_tid = db_run.result_task_id or (db_run.task_id if db_run.action == "continue" else None)
        return {
            "task_id": fallback_tid,
            "task_name": (state.prompt if state else db_run.prompt) or "",
            "source": state.source if state else db_run.source,
            "model_name": (state.model if state else db_run.model) or "",
            "rounds": None,
            "cost_str": "",
            "device_name": state.device_name if state else db_run.device_name,
        }

    def _claim_bark_notification(
        self,
        db: Session,
        user_id: int,
        db_run: RemoteRun,
        state: Optional[LiveRunState],
        linked_task: Optional[AITask],
        *,
        outcome: str,
        error_message: str = "",
    ) -> Optional[Tuple[Dict[str, Any], str, str]]:
        """原子消费 RemoteRun 与关联 AITask 的通知开关，消除与 /tasks/report Hook 上报的并发双推竞态"""
        db.flush()
        claimed_run = (
            db.query(RemoteRun)
            .filter(RemoteRun.id == db_run.id, RemoteRun.notify_on_complete.is_(True))
            .update({RemoteRun.notify_on_complete: False}, synchronize_session=False)
        )
        db_run.notify_on_complete = False
        if state is not None:
            state.notify_on_complete = False

        claimed_task = 0
        if linked_task is not None:
            claimed_task = (
                db.query(AITask)
                .filter(AITask.id == linked_task.id, AITask.notify_on_complete.is_(True))
                .update({AITask.notify_on_complete: False}, synchronize_session=False)
            )
            linked_task.notify_on_complete = False

        # 跨天 continue 时 result_task_id 可能指向次日新行，需同步清空昨日原 task_id 的通知开关防止永久残留
        if (
            db_run.action == "continue"
            and db_run.task_id
            and (linked_task is None or linked_task.id != db_run.task_id)
        ):
            claimed_orig = (
                db.query(AITask)
                .filter(AITask.id == db_run.task_id, AITask.notify_on_complete.is_(True))
                .update({AITask.notify_on_complete: False}, synchronize_session=False)
            )
            claimed_task += claimed_orig

        if not (claimed_run or claimed_task):
            return None
        return (self._build_bark_snapshot(db_run, state, linked_task), outcome, error_message)

    def _finish_sync(
        self, db: Session, run: RemoteRun, state: Optional[LiveRunState], matched: Optional[AITask]
    ) -> Optional[Tuple[Dict[str, Any], str, str]]:
        """同步通知可能迟于下一次续跑。禁止旧回执结束新任务或消费新一轮通知。"""
        linked = self._resolve_linked_task(db, run.user_id, run, matched)
        task_id = run.task_id if run.action == "continue" else run.result_task_id
        if run.finished_at:
            ids = {tid for tid in (task_id, linked.id if linked else None) if tid}
            if ids and db.query(AITask.id).filter(
                AITask.user_id == run.user_id, AITask.id.in_(ids),
                AITask.status == "running", AITask.status_updated_at > run.finished_at,
            ).first():
                run.notify_on_complete = False
                if state:
                    state.notify_on_complete = False
                logger.info(
                    "抑制旧远程任务 Bark 推送(已发起新一轮续跑): run_id=%s task_id=%s",
                    run.id[:8], task_id,
                )
                return None
        self._settle_task_if_failed(db, run.user_id, task_id, utcnow())
        return self._claim_bark_notification(
            db, run.user_id, run, state, linked, outcome="completed", error_message=run.error_message or ""
        )

    def _schedule_deferred_bark(self, user_id: int, run_id: str) -> None:
        """等待 Worker task_synced 落库再推带 ?task=<id> 深链与最新统计的通知，超时后兜底推送"""
        self._cancel_deferred_bark(run_id)
        try:
            loop = asyncio.get_running_loop()
            self._loop = loop
        except RuntimeError:
            return

        async def _fallback():
            try:
                await asyncio.sleep(self._deferred_bark_timeout)
                bark_payload: Optional[Tuple[Dict[str, Any], str, str]] = None
                db = SessionLocal()
                try:
                    begin_write(db)
                    db_run = (
                        db.query(RemoteRun)
                        .filter(RemoteRun.id == run_id, RemoteRun.user_id == user_id)
                        .first()
                    )
                    if not db_run or db_run.status != "completed":
                        return
                    state = self._runs.get(run_id)
                    matched_task = None
                    if db_run.result_session_id:
                        matched_task = (
                            db.query(AITask)
                            .filter(
                                AITask.user_id == user_id,
                                AITask.source == db_run.source,
                                (AITask.session_id == db_run.result_session_id)
                                | (AITask.raw_session_id == db_run.result_session_id),
                            )
                            .order_by(AITask.sort_time.desc(), AITask.id.desc())
                            .first()
                        )
                        if matched_task:
                            db_run.result_task_id = matched_task.id
                            if state is not None:
                                state.result_task_id = matched_task.id
                    linked_before = self._resolve_linked_task(db, user_id, db_run, matched_task)
                    linked_was_completed = bool(linked_before is not None and linked_before.status == "completed")
                    bark_payload = self._finish_sync(db, db_run, state, matched_task)
                    if state is not None:
                        state.sync_pending = False
                        if linked_was_completed:
                            state.synced_to_task = self._is_run_synced_to_task(state, linked_before)
                        else:
                            state.settled_without_sync = True
                    db.commit()
                finally:
                    db.close()
                if bark_payload is not None:
                    logger.info(
                        "延迟 Bark 兜底触发: run_id=%s task_id=%s outcome=%s",
                        run_id[:8],
                        (bark_payload[0] or {}).get("task_id"),
                        bark_payload[1],
                    )
                    notifier.notify_task_completed_async(
                        bark_payload[0],
                        outcome=bark_payload[1],
                        error_message=bark_payload[2],
                    )
            except asyncio.CancelledError:
                return
            except Exception:
                logger.exception("延迟 Bark 兜底推送异常: run_id=%s", run_id[:8])
            finally:
                if self._deferred_bark_tasks.get(run_id) is asyncio.current_task():
                    self._deferred_bark_tasks.pop(run_id, None)

        self._deferred_bark_tasks[run_id] = loop.create_task(_fallback())

    def list_devices(self, user_id: int) -> List[RemoteDeviceInfo]:
        result = [
            w.to_info()
            for (uid, _), w in self._workers.items()
            if uid == user_id
        ]
        result.sort(key=lambda d: d.device_name.lower())
        return result

    def get_worker(self, user_id: int, device_name: str) -> Optional[WorkerConn]:
        w = self._workers.get((user_id, device_name))
        if w:
            return w
        target = (device_name or "").strip().lower()
        for (uid, dev), conn in self._workers.items():
            if uid == user_id and dev.lower() == target:
                return conn
        return None

    def _restore_run(self, db_run: RemoteRun) -> LiveRunState:
        state = LiveRunState(
            id=db_run.id,
            user_id=db_run.user_id,
            task_id=db_run.task_id,
            result_task_id=db_run.result_task_id,
            device_name=db_run.device_name,
            action=db_run.action,
            source=db_run.source,
            client_kind=db_run.client_kind,
            target_session_id=db_run.target_session_id,
            result_session_id=db_run.result_session_id,
            workspace_path=db_run.workspace_path,
            model=db_run.model,
            effort=getattr(db_run, "effort", None),
            permission_mode=db_run.permission_mode or "accept_edits",
            prompt=db_run.prompt or "",
            notify_on_complete=bool(getattr(db_run, "notify_on_complete", False)),
            status=db_run.status,
            last_seq=db_run.last_seq or 0,
            output_text=db_run.output_text or "",
            steps=[s.model_dump() for s in _parse_steps(db_run.steps_json)],
            error_message=db_run.error_message,
            created_at=db_run.created_at or utcnow(),
            started_at=db_run.started_at,
            finished_at=db_run.finished_at,
        )
        if state.action == "continue" and state.target_session_id and state.status not in TERMINAL_STATUSES:
            key = (state.user_id, state.device_name, state.source, state.target_session_id)
            self._session_locks[key] = state.id
            state.session_lock_key = key
        self._runs[state.id] = state
        return state

    async def register_worker(self, user_id: int, ws: WebSocket, hello: Dict[str, Any]) -> WorkerConn:
        self._remember_loop()
        device_name = str(hello.get("device_name") or "").strip()
        if not device_name or len(device_name) > 64:
            raise ValueError("无效的 device_name")

        key = (user_id, device_name)
        old = self._workers.get(key)
        now = utcnow()
        active_reported = {str(x) for x in (hello.get("active_runs") or []) if x}
        buffered_reported = {str(x) for x in (hello.get("buffered_runs") or []) if x}
        keep_ids = active_reported | buffered_reported

        conn = WorkerConn(
            user_id=user_id,
            device_name=device_name,
            ws=ws,
            os_name=str(hello.get("os_name") or "")[:64],
            hostname=str(hello.get("hostname") or "")[:128],
            worker_version=str(hello.get("worker_version") or "")[:32],
            tools=[t for t in (hello.get("tools") or []) if isinstance(t, dict)],
            workspace_roots=[str(p) for p in (hello.get("workspace_roots") or []) if isinstance(p, str)],
            allow_bypass_permissions=bool(hello.get("allow_bypass_permissions", False)),
            connected_at=now,
            last_heartbeat=now,
            active_run_ids=set(active_reported),
        )
        # 服务重启后，先还原 Worker 仍持有的任务与会话锁，再对外发布在线状态。
        missing = keep_ids.difference(self._runs)
        restored_count = 0
        if missing:
            with SessionLocal() as db:
                for run in db.query(RemoteRun).filter(
                    RemoteRun.user_id == user_id, RemoteRun.device_name == device_name,
                    RemoteRun.id.in_(missing),
                ):
                    self._restore_run(run)
                    restored_count += 1
        if restored_count:
            logger.info("Worker 重连恢复运行中任务与会话锁: device=%s restored=%s", device_name, restored_count)
        self._workers[key] = conn

        if old and old.ws is not ws:
            logger.warning("Worker 同名重连替换旧连接: user_id=%s device=%s", user_id, device_name)
            try:
                await old.ws.close(code=4001, reason="replaced by new worker connection")
            except Exception:
                pass

        # 重连对账：若 Worker 明确声明已完成重启（reconcile=True），把该设备残留的孤儿 running 任务收敛为 failed
        if hello.get("reconcile", True):
            await self._reconcile_orphaned_runs(user_id, device_name, keep_ids)

        await self.broadcast_devices(user_id)
        avail_tools = [t.get("source") for t in conn.tools if t.get("available", True) and t.get("source")]
        logger.info("Worker 已上线: user_id=%s device=%s tools=%s", user_id, device_name, avail_tools)
        return conn

    async def unregister_worker(self, conn: WorkerConn) -> None:
        key = (conn.user_id, conn.device_name)
        if self._workers.get(key) is conn:
            del self._workers[key]
            logger.info("Worker 已离线: user_id=%s device=%s", conn.user_id, conn.device_name)
            await self.broadcast_devices(conn.user_id)

    async def _reconcile_orphaned_runs(self, user_id: int, device_name: str, keep_ids: Set[str]) -> None:
        now = utcnow()
        orphans: List[LiveRunState] = []
        for state in list(self._runs.values()):
            if (
                state.user_id == user_id
                and state.device_name == device_name
                and state.status not in TERMINAL_STATUSES
                and state.id not in keep_ids
            ):
                state.status = "failed"
                state.error_message = "设备工作进程重启或异常断开，未完成该轮执行"
                state.finished_at = now
                state.notify_on_complete = False
                self._cancel_deferred_bark(state.id)
                self._release_lock(state)
                orphans.append(state)

        orphan_barks: List[Tuple[Dict[str, Any], str]] = []
        db = SessionLocal()
        try:
            begin_write(db)
            rows = (
                db.query(RemoteRun)
                .filter(
                    RemoteRun.user_id == user_id,
                    RemoteRun.device_name == device_name,
                    RemoteRun.status.in_(("queued", "running")),
                )
                .all()
            )
            reconciled_count = 0
            for r in rows:
                if r.id in keep_ids:
                    continue
                r.status = "failed"
                r.error_message = r.error_message or "设备工作进程重启或异常断开，未完成该轮执行"
                r.finished_at = now
                r.updated_at = now
                reconciled_count += 1
                self._cancel_deferred_bark(r.id)
                st_live = self._runs.get(r.id)
                linked_task = self._resolve_linked_task(db, user_id, r)
                is_pure_derived = (
                    r.action in ("derive_cli", "new")
                    and linked_task is not None
                    and crud.is_pure_placeholder(linked_task)
                )
                bark_item = self._claim_bark_notification(
                    db,
                    user_id,
                    r,
                    st_live,
                    linked_task,
                    outcome="failed",
                    error_message=r.error_message or "",
                )
                if r.action == "continue":
                    self._settle_task_if_failed(db, user_id, r.task_id, now, clear_notify=True)
                elif r.result_task_id:
                    deleted = self._settle_task_if_failed(
                        db, user_id, r.result_task_id, now, clear_notify=True, delete_if_pure_placeholder=True
                    )
                    if deleted:
                        r.result_task_id = None
                        if st_live is not None:
                            st_live.result_task_id = None
                if bark_item is not None:
                    snap = bark_item[0]
                    if is_pure_derived:
                        snap = self._build_bark_snapshot(r, st_live, None)
                    orphan_barks.append((snap, bark_item[2]))
            if reconciled_count:
                db.commit()
                logger.warning("对账收敛 %s 条孤儿远程任务为 failed: device=%s", reconciled_count, device_name)
        finally:
            db.close()

        for snap, err_msg in orphan_barks:
            notifier.notify_task_completed_async(snap, outcome="failed", error_message=err_msg)

        for st in orphans:
            await self.broadcast_user(user_id, {
                "type": "run_event",
                "run_id": st.id,
                "seq": st.last_seq + 1,
                "event": "failed",
                "error": st.error_message,
                "status": "failed",
                "run": st.to_response().model_dump(mode="json"),
            })

    async def register_browser(self, user_id: int, ws: WebSocket) -> BrowserConn:
        self._remember_loop()
        conn = BrowserConn(user_id=user_id, ws=ws)
        self._browsers.setdefault(user_id, set()).add(conn)
        active = [
            st.to_response().model_dump(mode="json")
            for st in self._runs.values()
            if st.user_id == user_id and st.status not in TERMINAL_STATUSES
        ]
        await conn.send_json({
            "type": "hello",
            "devices": [d.model_dump(mode="json") for d in self.list_devices(user_id)],
            "active_runs": active,
        })
        return conn

    def unregister_browser(self, conn: BrowserConn) -> None:
        bucket = self._browsers.get(conn.user_id)
        if bucket:
            bucket.discard(conn)
            if not bucket:
                self._browsers.pop(conn.user_id, None)

    async def broadcast_devices(self, user_id: int) -> None:
        payload = {
            "type": "devices_update",
            "devices": [d.model_dump(mode="json") for d in self.list_devices(user_id)],
        }
        await self.broadcast_user(user_id, payload)

    async def broadcast_user(self, user_id: int, payload: Dict[str, Any]) -> None:
        conns = list(self._browsers.get(user_id) or ())
        if not conns:
            return
        dead: List[BrowserConn] = []
        for c in conns:
            ok = await c.send_json(payload)
            if not ok:
                dead.append(c)
        for c in dead:
            self.unregister_browser(c)

    def _release_lock(self, state: LiveRunState) -> None:
        if state.session_lock_key and self._session_locks.get(state.session_lock_key) == state.id:
            self._session_locks.pop(state.session_lock_key, None)

    def _gc_finished(self) -> None:
        finished = [st for st in self._runs.values() if st.status in TERMINAL_STATUSES]
        if len(finished) <= MAX_CACHED_FINISHED_RUNS:
            return
        finished.sort(key=lambda s: s.finished_at or s.created_at)
        for st in finished[: len(finished) - MAX_CACHED_FINISHED_RUNS]:
            self._runs.pop(st.id, None)

    def _settle_task_if_failed(
        self,
        db: Session,
        user_id: int,
        task_id: Optional[int],
        now: datetime,
        *,
        clear_notify: bool = False,
        delete_if_pure_placeholder: bool = False,
    ) -> bool:
        """收敛失败/中止任务的 running 状态；若 delete_if_pure_placeholder=True 且为 0 Token 纯占位则直接删除，返回是否已删除"""
        if not task_id:
            return False
        task = db.query(AITask).filter(AITask.id == task_id, AITask.user_id == user_id).first()
        if not task:
            return False
        if delete_if_pure_placeholder and crud.is_pure_placeholder(task):
            db.delete(task)
            return True
        changed = False
        if task.status == "running":
            task.status = "completed"
            task.running_since = None
            task.status_updated_at = now
            changed = True
        if clear_notify and task.notify_on_complete:
            task.notify_on_complete = False
            changed = True
        if changed:
            task.updated_at = now
        return False

    async def dispatch_run(
        self,
        db: Session,
        user_id: int,
        *,
        task: Optional[AITask],
        device_name: str,
        action: str,
        source: str,
        client_kind: Optional[str],
        target_session_id: Optional[str],
        source_session_id: Optional[str] = None,
        source_task_title: Optional[str] = None,
        raw_user_prompt: Optional[str] = None,
        workspace_path: Optional[str],
        model: Optional[str],
        effort: Optional[str],
        permission_mode: str,
        prompt: str,
        effective_prompt: Optional[str] = None,
        slash_command: Optional[str] = None,
        notify_on_complete: Optional[bool] = None,
    ) -> RemoteRunResponse:
        self._remember_loop()
        worker = self.get_worker(user_id, device_name)
        if not worker:
            online = [d.device_name for d in self.list_devices(user_id)]
            logger.warning(
                "远程下发被拒(设备未在线): user_id=%s device=%s source=%s online=%s",
                user_id, device_name, source, online,
            )
            hint = f"（当前在线设备：{', '.join(online)}）" if online else "（当前没有在线设备，请先在目标电脑启动 remote_worker.py）"
            raise HTTPException(status_code=503, detail=f"目标设备 {device_name} 未在线{hint}")

        tool_entry = next((t for t in worker.tools if t.get("source") == source), None)
        if not tool_entry or not tool_entry.get("available", True):
            logger.warning(
                "远程下发被拒(工具不可用): user_id=%s device=%s source=%s",
                user_id, worker.device_name, source,
            )
            raise HTTPException(status_code=400, detail=f"设备 {worker.device_name} 未启用或未检测到 {source} CLI")

        if permission_mode == "bypass" and not worker.allow_bypass_permissions:
            logger.warning(
                "远程下发被拒(未开启免确认权限): user_id=%s device=%s source=%s",
                user_id, worker.device_name, source,
            )
            raise HTTPException(
                status_code=403,
                detail=f"设备 {worker.device_name} 未开启免确认权限（需在本地 worker_config.json 设置 allow_bypass_permissions: true）",
            )

        lock_key: Optional[Tuple[int, str, str, str]] = None
        try:
            begin_write(db)
            if task is not None:
                db.refresh(task)
            if action == "continue" and target_session_id:
                lock_key = (user_id, worker.device_name, source, target_session_id)
                busy_run = self._session_locks.get(lock_key)
                if not busy_run or busy_run not in self._runs:
                    busy_run = db.query(RemoteRun.id).filter(
                        RemoteRun.user_id == user_id, RemoteRun.device_name == worker.device_name,
                        RemoteRun.action == "continue", RemoteRun.source == source,
                        RemoteRun.target_session_id == target_session_id,
                        RemoteRun.status.in_(("queued", "running")),
                    ).limit(1).scalar()
                if busy_run:
                    logger.warning(
                        "远程下发被会话锁拒绝(409): device=%s src=%s sid=%s busy_run=%s",
                        worker.device_name, source, (target_session_id or "")[:8], busy_run[:8],
                    )
                    raise HTTPException(status_code=409, detail=f"该会话正在远程执行中（run_id={busy_run[:8]}），请等待完成或先停止")

            run_id = uuid.uuid4().hex
            now = utcnow()
            if notify_on_complete is None:
                arm_notify = bool(task and task.notify_on_complete and action == "continue" and notifier.bark_enabled())
            elif notify_on_complete is True:
                arm_notify = bool(notifier.bark_enabled())
            else:
                arm_notify = False
            db_run = RemoteRun(
                id=run_id,
                user_id=user_id,
                task_id=task.id if task else None,
                result_task_id=task.id if (task and action == "continue") else None,
                device_name=worker.device_name,
                action=action,
                source=source,
                client_kind=client_kind,
                target_session_id=target_session_id,
                workspace_path=workspace_path,
                model=model,
                effort=effort,
                permission_mode=permission_mode,
                prompt=prompt,
                notify_on_complete=arm_notify,
                status="queued",
                created_at=now,
                updated_at=now,
            )
            db.add(db_run)

            prev_content_at = task.last_content_at if (task and action == "continue") else None
            if task and action == "continue":
                task.status = "running"
                task.running_since = now
                task.status_updated_at = now
                task.last_event_at = now
                task.updated_at = now
                task.notify_on_complete = arm_notify
                norm_effort = (effort or "").strip().lower() or None
                if model:
                    if model != (task.last_model or ""):
                        task.last_model = model
                        task.reasoning_effort = norm_effort
                    elif norm_effort:
                        task.reasoning_effort = norm_effort
                elif norm_effort:
                    task.reasoning_effort = norm_effort
            db.commit()
        except Exception:
            db.rollback()
            raise

        state = LiveRunState(
            id=run_id,
            user_id=user_id,
            task_id=task.id if task else None,
            result_task_id=task.id if (task and action == "continue") else None,
            device_name=worker.device_name,
            action=action,
            source=source,
            client_kind=client_kind,
            target_session_id=target_session_id,
            result_session_id=target_session_id if action == "continue" else None,
            workspace_path=workspace_path,
            model=model,
            effort=effort,
            permission_mode=permission_mode,
            prompt=prompt,
            notify_on_complete=arm_notify,
            status="queued",
            prev_content_at=prev_content_at,
            created_at=now,
            session_lock_key=lock_key,
        )
        self._runs[run_id] = state
        if lock_key:
            self._session_locks[lock_key] = run_id
        worker.active_run_ids.add(run_id)

        dispatch_payload = {
            "type": "run",
            "run_id": run_id,
            "action": action,
            "source": source,
            "client_kind": client_kind or "",
            "session_id": target_session_id or "",
            "source_session_id": source_session_id or "",
            "source_task_title": source_task_title or "",
            "raw_user_prompt": raw_user_prompt or "",
            "workspace_path": workspace_path or "",
            "model": model or "",
            "effort": effort or "",
            "permission_mode": permission_mode,
            "slash_command": slash_command or "",
            "prompt": effective_prompt if effective_prompt is not None else prompt,
        }
        sent = await worker.send_json(dispatch_payload)
        if not sent:
            worker.active_run_ids.discard(run_id)
            state.status = "failed"
            state.error_message = "向本机 Worker 下发任务失败，连接已中断"
            state.finished_at = utcnow()
            state.notify_on_complete = False
            self._release_lock(state)
            try:
                begin_write(db)
                db_run_fail = db.query(RemoteRun).filter(RemoteRun.id == run_id, RemoteRun.user_id == user_id).first()
                if db_run_fail:
                    db_run_fail.status = "failed"
                    db_run_fail.error_message = state.error_message
                    db_run_fail.finished_at = state.finished_at
                    db_run_fail.notify_on_complete = False
                    db_run_fail.updated_at = state.finished_at
                if task and action == "continue":
                    self._settle_task_if_failed(db, user_id, task.id, state.finished_at, clear_notify=True)
                db.commit()
            except Exception:
                db.rollback()
                raise
            logger.warning("远程下发失败(连接中断): run_id=%s device=%s action=%s", run_id[:8], worker.device_name, action)
            raise HTTPException(status_code=502, detail=state.error_message)

        logger.info(
            "已下发远程任务: run_id=%s device=%s action=%s source=%s task_id=%s notify=%s",
            run_id[:8], worker.device_name, action, source, task.id if task else None, arm_notify,
        )
        resp = state.to_response()
        await self.broadcast_user(user_id, {
            "type": "run_created",
            "run": resp.model_dump(mode="json"),
        })
        await self.broadcast_devices(user_id)
        return resp

    async def abort_run(self, db: Session, user_id: int, run_id: str) -> RemoteRunResponse:
        state = self._runs.get(run_id)
        db_run = db.query(RemoteRun).filter(RemoteRun.id == run_id, RemoteRun.user_id == user_id).first()
        if not db_run and (not state or state.user_id != user_id):
            raise HTTPException(status_code=404, detail="远程任务不存在")

        if state and state.user_id != user_id:
            raise HTTPException(status_code=404, detail="远程任务不存在")

        current_status = state.status if state else db_run.status
        if current_status in TERMINAL_STATUSES:
            return state.to_response() if state else _db_run_to_response(db_run)

        device_name = state.device_name if state else db_run.device_name
        worker = self.get_worker(user_id, device_name)
        if worker:
            sent = await worker.send_json({"type": "abort", "run_id": run_id})
            if sent:
                logger.info("已转发远程中止指令: run_id=%s device=%s", run_id[:8], device_name)
                return state.to_response() if state else _db_run_to_response(db_run)

        # Worker 已离线，直接本地标记为已中止，避免前端卡死（先结束读事务再以 BEGIN IMMEDIATE 加写锁并复查终态）
        now = utcnow()
        self._cancel_deferred_bark(run_id)
        db.rollback()
        try:
            begin_write(db)
            db_run = db.query(RemoteRun).filter(RemoteRun.id == run_id, RemoteRun.user_id == user_id).first()
            state = self._runs.get(run_id) or state
            if not db_run and not state:
                db.rollback()
                raise HTTPException(status_code=404, detail="远程任务不存在")
            if (db_run and db_run.status in TERMINAL_STATUSES) or (state and state.status in TERMINAL_STATUSES):
                final_status = (state.status if state and state.status in TERMINAL_STATUSES else (db_run.status if db_run else ""))
                logger.info("离线中止跳过(任务已终态): run_id=%s status=%s", run_id[:8], final_status)
                db.rollback()
                return state.to_response() if state else _db_run_to_response(db_run)
            if state:
                state.status = "aborted"
                state.error_message = "已请求停止（设备当前离线）"
                state.finished_at = now
                state.notify_on_complete = False
                self._release_lock(state)
            if db_run:
                db_run.status = "aborted"
                db_run.error_message = "已请求停止（设备当前离线）"
                db_run.finished_at = now
                db_run.notify_on_complete = False
                db_run.updated_at = now
                if db_run.action == "continue":
                    self._settle_task_if_failed(db, user_id, db_run.task_id, now, clear_notify=True)
                elif db_run.result_task_id:
                    deleted = self._settle_task_if_failed(
                        db, user_id, db_run.result_task_id, now, clear_notify=True, delete_if_pure_placeholder=True
                    )
                    if deleted:
                        db_run.result_task_id = None
                        if state is not None:
                            state.result_task_id = None
                db.commit()
            else:
                db.rollback()
        except Exception:
            db.rollback()
            raise
        logger.info("离线中止远程任务: run_id=%s device=%s", run_id[:8], device_name)
        resp = state.to_response() if state else _db_run_to_response(db_run)
        await self.broadcast_user(user_id, {
            "type": "run_event",
            "run_id": run_id,
            "seq": (state.last_seq + 1) if state else 1,
            "event": "aborted",
            "error": resp.error_message,
            "status": "aborted",
            "run": resp.model_dump(mode="json"),
        })
        return resp

    def _queue_stream_save(self, state: LiveRunState) -> None:
        """合并高频增量。提交后才累计确认，重启前未确认的部分由 Worker 补发。"""
        rid = state.id
        if rid in self._stream_saves:
            return

        async def save():
            await asyncio.sleep(0.15)
            self._stream_saves.pop(rid, None)
            if self._runs.get(rid) is not state or state.status in TERMINAL_STATUSES:
                return
            seq = state.last_seq
            conn = self.get_worker(state.user_id, state.device_name)
            try:
                with SessionLocal() as db:
                    begin_write(db)
                    db.query(RemoteRun).filter(RemoteRun.id == rid, RemoteRun.last_seq < seq).update({
                        RemoteRun.output_text: state.output_text,
                        RemoteRun.steps_json: json.dumps(state.steps, ensure_ascii=False) if state.steps else None,
                        RemoteRun.last_seq: seq,
                    }, synchronize_session=False)
                    db.commit()
            except Exception:
                logger.exception("远程流快照保存失败: run_id=%s", rid[:8])
                self._runs.pop(rid, None)
                self._release_lock(state)
                if conn:
                    try:
                        await conn.ws.close(code=1011)
                    except Exception:
                        pass
                return
            if conn:
                await conn.send_json({"type": "ack", "run_id": rid, "seq": seq})

        self._stream_saves[rid] = asyncio.create_task(save())

    async def handle_worker_message(self, conn: WorkerConn, msg: Dict[str, Any]) -> None:
        self._remember_loop()
        mtype = str(msg.get("type") or "")
        conn.last_heartbeat = utcnow()

        if mtype == "ping":
            await conn.send_json({"type": "pong", "ts": _iso_utc()})
            return

        if mtype == "heartbeat":
            if isinstance(msg.get("active_runs"), list):
                conn.active_run_ids = {str(x) for x in msg["active_runs"] if x}
            await conn.send_json({"type": "pong", "ts": _iso_utc()})
            return

        if mtype != "run_event":
            return

        run_id = str(msg.get("run_id") or "").strip()
        if not run_id:
            return
        try:
            seq = int(msg.get("seq") or 0)
        except (TypeError, ValueError):
            seq = 0
        event = str(msg.get("event") or "").strip()

        state = self._runs.get(run_id)
        if not state:
            # 服务端重启后 Worker 重连补发事件：尝试从 DB 恢复 LiveRunState
            db = SessionLocal()
            try:
                db_run = db.query(RemoteRun).filter(RemoteRun.id == run_id, RemoteRun.user_id == conn.user_id).first()
                if not db_run:
                    logger.warning(
                        "忽略未知 run_id 的 Worker 事件: device=%s run_id=%s event=%s seq=%s",
                        conn.device_name, run_id[:8], event, seq,
                    )
                    return
                if db_run.device_name != conn.device_name:
                    logger.warning(
                        "忽略设备不匹配的 Worker 事件: got_device=%s expect_device=%s run_id=%s event=%s",
                        conn.device_name, db_run.device_name, run_id[:8], event,
                    )
                    return
                state = self._restore_run(db_run)
            finally:
                db.close()

        if state.user_id != conn.user_id or state.device_name != conn.device_name:
            logger.warning(
                "忽略归属不匹配的 Worker 事件: device=%s run_id=%s event=%s",
                conn.device_name, run_id[:8], event,
            )
            return

        # 幂等去重：断线重连补发的旧序号事件只回 ack，不重复拼接
        if (seq > 0 and seq <= state.last_seq) or (state.status in TERMINAL_STATUSES and event != "task_synced"):
            if run_id in self._stream_saves:
                return  # 未提交的增量随下一次快照一起确认
            await conn.send_json({"type": "ack", "run_id": run_id, "seq": seq})
            return
        if seq > 0:
            state.last_seq = seq
        else:
            state.last_seq += 1
            seq = state.last_seq

        now = utcnow()
        persist_db = False
        devices_changed = False
        sync_failed_reported = False

        if event == "started":
            state.status = "running"
            state.started_at = state.started_at or now
            conn.active_run_ids.add(run_id)
            persist_db = True
        elif event == "forked":
            if state.action == "continue":
                self._release_lock(state)
                state.action = "derive_cli"
                state.target_session_id = None
                state.result_session_id = None
            reason = str(msg.get("reason") or "原会话正被桌面版 Codex 占用写锁，已自动分叉新会话继续")[:200]
            step = {
                "step_id": "codex-auto-fork",
                "kind": "info",
                "title": reason,
                "detail": str(msg.get("source_session_id") or "")[:64],
                "status": "done",
                "ts": _iso_utc(now),
            }
            if not any(s.get("step_id") == "codex-auto-fork" for s in state.steps):
                if len(state.steps) < MAX_STEPS:
                    state.steps.append(step)
                else:
                    state.steps[-1] = step
            logger.info(
                "远程续聊撞锁自动分叉: run_id=%s device=%s source=%s source_task_id=%s",
                run_id[:8], state.device_name, state.source, state.task_id,
            )
            persist_db = True
        elif event == "session":
            sid = str(msg.get("session_id") or "").strip()
            if sid:
                state.result_session_id = sid
                persist_db = True
        elif event == "text_delta":
            delta = str(msg.get("text") or "")
            if delta and len(state.output_text) < MAX_OUTPUT_CHARS:
                state.output_text += delta[: MAX_OUTPUT_CHARS - len(state.output_text)]
        elif event == "text_replace":
            text = str(msg.get("text") or "")
            state.output_text = text[:MAX_OUTPUT_CHARS]
        elif event == "tool_step":
            step_id = str(msg.get("step_id") or "").strip()[:64] or None
            step = {
                "step_id": step_id,
                "kind": str(msg.get("kind") or "tool")[:24],
                "title": str(msg.get("title") or "执行步骤")[:160],
                "detail": str(msg.get("detail") or "")[:500],
                "status": str(msg.get("step_status") or "running")[:24],
                "ts": _iso_utc(now),
            }
            updated_existing = False
            if step_id:
                for idx, existing in enumerate(state.steps):
                    if existing.get("step_id") == step_id:
                        merged = dict(existing)
                        merged.update({k: v for k, v in step.items() if v not in (None, "") or k in ("status", "ts")})
                        state.steps[idx] = merged
                        updated_existing = True
                        break
            if not updated_existing:
                if len(state.steps) < MAX_STEPS:
                    state.steps.append(step)
                else:
                    state.steps[-1] = step
        elif event == "completed":
            sid = str(msg.get("session_id") or "").strip()
            if sid:
                state.result_session_id = sid
            final_text = msg.get("text")
            if isinstance(final_text, str) and final_text and len(final_text) >= len(state.output_text):
                state.output_text = final_text[:MAX_OUTPUT_CHARS]
            state.status = "completed"
            state.finished_at = now
            state.sync_pending = bool(msg.get("syncing") is True)
            if state.sync_pending:
                state.synced_to_task = False
            conn.active_run_ids.discard(run_id)
            self._release_lock(state)
            persist_db = True
            devices_changed = True
        elif event == "failed":
            sid = str(msg.get("session_id") or "").strip()
            if sid:
                state.result_session_id = sid
            state.status = "failed"
            state.sync_pending = False
            state.synced_to_task = False
            state.error_message = str(msg.get("error") or "执行失败")[:2000]
            state.finished_at = now
            conn.active_run_ids.discard(run_id)
            self._release_lock(state)
            persist_db = True
            devices_changed = True
        elif event == "aborted":
            state.status = "aborted"
            state.sync_pending = False
            state.synced_to_task = False
            state.error_message = str(msg.get("error") or "已手动停止")[:500]
            state.finished_at = now
            conn.active_run_ids.discard(run_id)
            self._release_lock(state)
            persist_db = True
            devices_changed = True
        elif event == "task_synced":
            state.sync_pending = False
            sync_failed_reported = bool(msg.get("synced") is False and state.status == "completed")
            sid = str(msg.get("session_id") or "").strip()
            if sid:
                state.result_session_id = sid
            persist_db = True

        bark_payload: Optional[Tuple[Dict[str, Any], str, str]] = None
        defer_bark = False
        newly_bound_task = False
        if persist_db:
            pending = self._stream_saves.pop(run_id, None)
            if pending:
                pending.cancel()
            db = SessionLocal()
            try:
                begin_write(db)
                db_run = db.query(RemoteRun).filter(
                    RemoteRun.user_id == conn.user_id, RemoteRun.id == run_id
                ).first()
                if db_run:
                    prev_result_task_id = state.result_task_id
                    if event == "forked" and db_run.action == "continue":
                        db_run.action = "derive_cli"
                        db_run.target_session_id = None
                        self._settle_task_if_failed(db, conn.user_id, db_run.task_id, now, clear_notify=True)
                    db_run.last_seq = seq
                    db_run.status = state.status
                    db_run.result_session_id = state.result_session_id
                    db_run.output_text = state.output_text
                    db_run.steps_json = json.dumps(state.steps, ensure_ascii=False) if state.steps else None
                    db_run.error_message = state.error_message
                    db_run.started_at = state.started_at
                    db_run.finished_at = state.finished_at
                    db_run.updated_at = now
                    matched_task = None
                    # 派生或新建会话获得 session_id 或同步落库后，尽早记录目标任务 ID 到 result_task_id，保持原 task_id 不变
                    if event in ("session", "completed", "task_synced") and state.result_session_id:
                        if event == "session":
                            matched_task = self._ensure_task_for_derived_session(
                                db, conn.user_id, db_run, state.result_session_id, now
                            )
                        else:
                            matched_task = self._find_task_by_session(
                                db, conn.user_id, state.source, state.result_session_id
                            )
                        if matched_task:
                            state.result_task_id = matched_task.id
                            db_run.result_task_id = matched_task.id
                            if prev_result_task_id != matched_task.id:
                                newly_bound_task = True
                    if event in ("completed", "failed", "aborted"):
                        linked_task = self._resolve_linked_task(db, conn.user_id, db_run, matched_task)
                        linked_was_completed = bool(linked_task is not None and linked_task.status == "completed")
                        should_delete_placeholder = (
                            event in ("failed", "aborted")
                            and db_run.action in ("derive_cli", "new")
                            and linked_task is not None
                            and crud.is_pure_placeholder(linked_task)
                        )
                        has_pending_notify = bool(db_run.notify_on_complete) or bool(linked_task and linked_task.notify_on_complete)
                        if event == "completed" and msg.get("syncing") is True and has_pending_notify:
                            # Worker 即将上报新会话并发送 task_synced，暂缓至落库后推送以带齐 ?task=<id> 深链与最新统计
                            defer_bark = True
                        else:
                            self._cancel_deferred_bark(run_id)
                            bark_payload = self._claim_bark_notification(
                                db,
                                conn.user_id,
                                db_run,
                                state,
                                linked_task,
                                outcome=state.status,
                                error_message=state.error_message or "",
                            )
                        if db_run.action == "continue":
                            if not (event == "completed" and msg.get("syncing") is True):
                                self._settle_task_if_failed(db, conn.user_id, db_run.task_id, now)
                        elif db_run.result_task_id and (
                            event in ("failed", "aborted") or msg.get("syncing") is not True
                        ):
                            deleted = self._settle_task_if_failed(
                                db,
                                conn.user_id,
                                db_run.result_task_id,
                                now,
                                delete_if_pure_placeholder=(event in ("failed", "aborted")),
                            )
                            if deleted:
                                db_run.result_task_id = None
                                state.result_task_id = None
                                if bark_payload is not None and should_delete_placeholder:
                                    bark_payload = (
                                        self._build_bark_snapshot(db_run, state, None),
                                        bark_payload[1],
                                        bark_payload[2],
                                    )
                        if event == "completed" and msg.get("syncing") is not True:
                            # 未等待 Worker 回写时，仅当 Hook 已抢先同步完成真实会话才标记 synced_to_task
                            if linked_was_completed:
                                state.synced_to_task = self._is_run_synced_to_task(state, linked_task)
                            else:
                                state.settled_without_sync = True
                                state.synced_to_task = False
                        if state.status == "failed":
                            logger.warning(
                                "远程任务失败: run_id=%s device=%s action=%s err=%s",
                                run_id[:8], state.device_name, state.action, (state.error_message or "")[:200],
                            )
                        else:
                            logger.info(
                                "远程任务结束: run_id=%s status=%s device=%s action=%s result_task_id=%s",
                                run_id[:8], state.status, state.device_name, state.action, state.result_task_id,
                            )
                    elif event == "task_synced":
                        self._cancel_deferred_bark(run_id)
                        already_synced = False
                        if sync_failed_reported:
                            linked_check = self._resolve_linked_task(db, conn.user_id, db_run, matched_task)
                            # 以服务端同源时钟 status_updated_at 与 ref_ts 核实：若 Hook 已将真实会话同步至 completed，不再误报失败
                            ref_ts = db_run.started_at or db_run.created_at
                            already_synced = bool(
                                linked_check is not None
                                and not crud.is_pure_placeholder(linked_check)
                                and linked_check.status == "completed"
                                and (
                                    db_run.action != "continue"
                                    or (
                                        linked_check.last_content_at is not None
                                        and linked_check.status_updated_at is not None
                                        and ref_ts is not None
                                        and linked_check.status_updated_at >= ref_ts
                                    )
                                )
                            )
                            if already_synced:
                                logger.info(
                                    "Worker 回写报失败但库内已同步完成，抑制误报: run_id=%s task_id=%s",
                                    run_id[:8], linked_check.id if linked_check else None,
                                )
                            else:
                                state.error_message = "执行已完成，但会话同步失败，请在来源设备补报。"
                                db_run.error_message = state.error_message
                                state.synced_to_task = False
                                logger.warning("Worker 回写会话失败: run_id=%s", run_id[:8])
                        if db_run.status == "completed":
                            bark_payload = self._finish_sync(db, db_run, state, matched_task)
                            if not state.error_message:
                                linked_after = self._resolve_linked_task(db, conn.user_id, db_run, matched_task)
                                state.synced_to_task = self._is_run_synced_to_task(
                                    db_run,
                                    linked_after,
                                    explicit_sync_ok=bool(not sync_failed_reported or already_synced),
                                )
                    db.commit()
            except Exception:
                logger.exception("远程事件落库失败: run_id=%s event=%s", run_id[:8], event)
                self._runs.pop(run_id, None)
                self._release_lock(state)
                raise
            finally:
                db.close()

        if defer_bark:
            self._schedule_deferred_bark(conn.user_id, run_id)
        elif bark_payload is not None:
            notifier.notify_task_completed_async(
                bark_payload[0],
                outcome=bark_payload[1],
                error_message=bark_payload[2],
            )

        outbound = {
            "type": "run_event",
            "run_id": run_id,
            "seq": seq,
            "event": event,
            "status": state.status,
            "task_id": state.task_id,
            "result_task_id": state.result_task_id,
            "session_id": state.result_session_id or "",
            "step_id": msg.get("step_id", ""),
            "text": msg.get("text", ""),
            "kind": msg.get("kind", ""),
            "title": msg.get("title", ""),
            "detail": msg.get("detail", ""),
            "step_status": msg.get("step_status", ""),
            "error": state.error_message or "",
            "ts": _iso_utc(now),
        }
        if event in ("completed", "failed", "aborted", "task_synced", "forked") or newly_bound_task:
            outbound["run"] = state.to_response().model_dump(mode="json")

        state.events.append(outbound)
        if len(state.events) > MAX_BUFFERED_EVENTS:
            state.events = state.events[-MAX_BUFFERED_EVENTS:]

        if persist_db:
            await conn.send_json({"type": "ack", "run_id": run_id, "seq": seq})
        else:
            self._queue_stream_save(state)
        await self.broadcast_user(conn.user_id, outbound)
        if devices_changed:
            await self.broadcast_devices(conn.user_id)
            self._gc_finished()

    def _resolve_live_synced(self, live: LiveRunState, linked_task: Optional[AITask]) -> bool:
        if live.synced_to_task:
            return True
        if live.status != "completed" or live.error_message:
            return False
        if live.sync_pending:
            ref_done = live.finished_at or live.created_at
            if ref_done is not None and (utcnow() - ref_done) <= timedelta(seconds=15):
                return False
            live.sync_pending = False
        synced = self._is_run_synced_to_task(live, linked_task)
        if synced:
            live.synced_to_task = True
        return synced

    def get_run(self, db: Session, user_id: int, run_id: str) -> Optional[RemoteRunResponse]:
        state = self._runs.get(run_id)
        if state and state.user_id == user_id:
            if state.status == "completed" and not state.synced_to_task and not state.error_message:
                linked_map = self._load_linked_tasks_map(db, user_id, [state])
                tid = self._linked_task_id(state)
                synced = self._resolve_live_synced(state, linked_map.get(tid) if tid else None)
                return state.to_response(synced_to_task=synced)
            return state.to_response()
        r = db.query(RemoteRun).filter(RemoteRun.id == run_id, RemoteRun.user_id == user_id).first()
        if not r:
            return None
        linked_map = self._load_linked_tasks_map(db, user_id, [r])
        tid = self._linked_task_id(r)
        return _db_run_to_response(r, synced_to_task=self._is_run_synced_to_task(r, linked_map.get(tid) if tid else None))

    def list_runs(
        self,
        db: Session,
        user_id: int,
        task_id: Optional[int] = None,
        limit: int = 20,
    ) -> List[RemoteRunResponse]:
        q = db.query(RemoteRun).filter(RemoteRun.user_id == user_id)
        if task_id is not None:
            q = q.filter((RemoteRun.task_id == task_id) | (RemoteRun.result_task_id == task_id))
        rows = q.order_by(RemoteRun.created_at.desc()).limit(limit).all()
        candidates: List[Any] = []
        for r in rows:
            live = self._runs.get(r.id)
            candidates.append(live if (live and live.user_id == user_id) else r)
        linked_map = self._load_linked_tasks_map(db, user_id, candidates)
        out = []
        for obj in candidates:
            tid = self._linked_task_id(obj)
            linked_task = linked_map.get(tid) if tid else None
            if isinstance(obj, LiveRunState):
                synced = self._resolve_live_synced(obj, linked_task)
                out.append(obj.to_response(synced_to_task=synced))
            else:
                out.append(_db_run_to_response(obj, synced_to_task=self._is_run_synced_to_task(obj, linked_task)))
        return out


remote_hub = RemoteHub()

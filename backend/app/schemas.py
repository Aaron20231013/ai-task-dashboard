from datetime import date, datetime
from typing import Any, Optional, List, Literal, Dict
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.config import CST


class ChatMessageItem(BaseModel):
    role: str = Field(..., description="user / assistant / system")
    content: str = Field(..., description="消息内容或摘要")
    created_at: Optional[str] = Field(None, description="消息时间戳")
    # 系统出参 Token 组成
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    total_tokens: int = 0
    # 单条价格
    cost: float = Field(0.0, description="单条价格数值(美元)")
    cost_str: str = Field("$0.00", description="单条价格展示文本")


class TaskBase(BaseModel):
    """上报与查询共用的任务字段"""
    task_date: date = Field(..., description="任务所属日期 YYYY-MM-DD（北京时间）")
    source: str = Field(..., description="来源: antigravity / claude / codex / grok")
    session_id: str = Field(..., description="会话唯一ID")
    short_id: Optional[str] = None
    model_name: str
    last_model: Optional[str] = Field(None, max_length=128, description="最后一次调用的标准模型 ID")
    reasoning_effort: Optional[str] = Field(None, max_length=32, description="最后一次调用的推理强度")
    task_name: str
    start_time: str = Field(..., description="开始时间 HH:MM")
    end_time: str = Field(..., description="结束时间 HH:MM")
    sort_time: Optional[datetime] = None
    questions: Optional[str] = None
    q_count: int = 1
    rounds_summary: Optional[str] = None
    rounds: int = 1

    # 总 Token 组成与费用
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    total_tokens: int = 0
    token_detail: Optional[str] = None
    cost: float = 0.0
    cost_str: str = "$0.00"

    pricing_missing: Optional[bool] = None
    rating: Optional[str] = None
    score: Optional[float] = None
    score_source: Optional[Literal["manual", "auto", "skipped"]] = None
    raw_score: Optional[float] = None
    penalty_score: float = 0.0
    score_confidence: Optional[float] = None
    needs_review: bool = False
    comment: Optional[str] = None
    device_name: Optional[str] = None
    raw_session_id: Optional[str] = None
    workspace_path: Optional[str] = None
    client_kind: Optional[str] = None
    status: Literal["running", "completed"] = "completed"
    running_since: Optional[datetime] = None

    @field_validator("sort_time")
    @classmethod
    def to_naive_cst(cls, v: Optional[datetime]) -> Optional[datetime]:
        """带时区的时间统一换成北京时间再去掉时区，库里只存北京时间"""
        if v is not None and v.tzinfo is not None:
            return v.astimezone(CST).replace(tzinfo=None)
        return v


class TaskReportItem(TaskBase):
    # 对话流列表（每条系统出参携带其独立的价格与 token 组成）
    messages: Optional[List[ChatMessageItem]] = None
    event_time: Optional[datetime] = Field(None, description="客户端事件发生时间（用于并发乱序防护）")
    is_placeholder: bool = Field(False, description="是否为开始同步阶段的轻量占位上报（不降级已有统计和对话流）")


class BatchReportRequest(BaseModel):
    tasks: List[TaskReportItem]


class BatchReportResponse(BaseModel):
    success: bool
    total: int
    inserted: int
    updated: int
    skipped: int = Field(0, description="会话已属于其他账号或乱序过时而跳过的条数")
    skipped_stale: int = Field(0, description="因库内已有更新状态或内容而跳过的过时条数")
    skipped_foreign: int = Field(0, description="因会话属于其他账号而跳过的条数")


class CancelPlaceholderRequest(BaseModel):
    source: str = Field(..., description="来源: antigravity / claude / codex / grok")
    session_id: str = Field(..., description="原始会话ID")
    event_time: Optional[datetime] = Field(None, description="客户端事件发生时间")


class CancelPlaceholderResponse(BaseModel):
    success: bool
    deleted: int = 0
    completed: int = 0


class AuthRequest(BaseModel):
    username: str = Field(..., pattern=r"^[A-Za-z0-9_.-]{3,32}$", description="账号：3-32 位字母、数字、_ . -")
    password: str = Field(..., min_length=6, max_length=128)
    kind: Literal["web", "client"] = Field("web", description="web：网页登录；client：上报客户端")
    name: Optional[str] = Field(None, max_length=64, description="客户端设备名")

    @field_validator("username")
    @classmethod
    def lower_username(cls, v: str) -> str:
        return v.lower()


class AuthResponse(BaseModel):
    token: str
    username: str
    expires_at: Optional[datetime] = None


class MeResponse(BaseModel):
    username: str


class TaskReviewRequest(BaseModel):
    task_name: Optional[str] = Field(None, min_length=1, max_length=255, description="手动重命名后的标题")
    rating: Optional[Literal["好", "中", "差", ""]] = Field(None, description="兼容旧版三档评价；空串表示撤销评分")
    score: Optional[float] = Field(None, ge=1.0, le=10.0, description="1–10 分人工评分（保留 1 位小数）")
    clear_score: Optional[bool] = Field(None, description="true 表示撤销人工/AI 评分，恢复未评状态")
    dismiss_review: Optional[bool] = Field(None, description="true 表示忽略跨会话返工复核提醒")
    comment: Optional[str] = Field(None, description="复盘评语，空串表示清空")
    is_favorited: Optional[bool] = Field(None, description="是否收藏")
    notify_on_complete: Optional[bool] = Field(None, description="完成后是否推送 Bark 通知（默认关闭）")

    @field_validator("task_name")
    @classmethod
    def strip_task_name(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            v = v.strip()
            if not v:
                raise ValueError("任务名称不能为空")
        return v

    @field_validator("score")
    @classmethod
    def round_score(cls, v: Optional[float]) -> Optional[float]:
        if v is not None:
            return round(float(v), 1)
        return v


class TaskListItemResponse(TaskBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    has_messages: bool
    is_placeholder: bool = False
    is_favorited: bool = False
    notify_on_complete: bool = False
    score_weight: float = 1.0
    score_meta: Optional[Dict[str, Any]] = None

    @field_validator("is_favorited", "needs_review", "notify_on_complete", mode="before")
    @classmethod
    def coerce_bool_flags(cls, v) -> bool:
        return bool(v)

    @field_validator("penalty_score", mode="before")
    @classmethod
    def coerce_penalty(cls, v) -> float:
        return round(float(v or 0.0), 1)


class TaskDetailResponse(TaskListItemResponse):
    share_token: Optional[str] = Field(None, description="当前有效的分享令牌；未分享或已过期为空")
    share_expires_at: Optional[datetime] = Field(None, description="分享过期时间（北京时间）")
    messages: List[ChatMessageItem] = []


class TaskShareRequest(BaseModel):
    hours: Optional[int] = Field(None, ge=1, le=720, description="分享有效时长（小时），默认取服务端配置 24 小时")


class TaskShareResponse(BaseModel):
    share_token: str
    share_path: str
    share_expires_at: datetime


class SharedTaskResponse(BaseModel):
    """免登录公开查看的单段对话详情（不含内部主键、账号与个人评价）"""
    task_date: date
    source: str
    session_id: str
    short_id: Optional[str] = None
    model_name: str
    last_model: Optional[str] = Field(None, max_length=128, description="最后一次调用的标准模型 ID")
    reasoning_effort: Optional[str] = Field(None, max_length=32, description="最后一次调用的推理强度")
    task_name: str
    start_time: str
    end_time: str
    rounds: int = 1
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    total_tokens: int = 0
    cost: float = 0.0
    cost_str: str = "$0.00"
    pricing_missing: Optional[bool] = None
    device_name: Optional[str] = None
    share_expires_at: Optional[datetime] = None
    messages: List[ChatMessageItem] = []


class TaskListResponse(BaseModel):
    total: int
    running_count: int = 0
    items: List[TaskListItemResponse]


class Aggregate(BaseModel):
    """一组对话的汇总；一行任务算一次使用"""
    usage_count: int
    rounds: int
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    total_tokens: int
    cost: float
    avg_cost: float
    unpriced_count: int = 0
    cache_hit_rate: Optional[float] = Field(
        None,
        description="平均缓存命中率（百分比 0-100）：总读缓存 / 总输入（输入 + 读缓存 + 写缓存），总输入为 0 时为空",
    )
    cost_per_m_tokens: Optional[float] = Field(
        None,
        description="平均每百万 Token 消耗（美元）：折合费用 / (总 Tokens / 100万)，总 Tokens 为 0 时为空",
    )
    rated_count: int
    manual_rated_count: int = 0
    auto_rated_count: int = 0
    good_count: int
    medium_count: int
    poor_count: int
    avg_score: Optional[float] = Field(None, description="多轮加权平均分（1–10 分制，只算已评分的；无评分为空）")
    simple_avg_score: Optional[float] = Field(None, description="简单算术平均分（不加权，供对照）")
    weighted_score_sum: float = Field(0.0, description="已评任务加权得分总和")
    score_weight_sum: float = Field(0.0, description="已评任务权重总和")
    score_sum: float = Field(0.0, description="已评任务原始得分总和")
    non_light_rated_count: int = Field(0, description="排除极轻任务(0.25×)后的已评会话数")
    non_light_avg_score: Optional[float] = Field(None, description="排除极轻任务(0.25×)后的加权平均分")
    non_light_weighted_score_sum: float = Field(0.0, description="排除极轻任务后的加权得分总和")
    non_light_score_weight_sum: float = Field(0.0, description="排除极轻任务后的权重总和")
    non_light_score_sum: float = Field(0.0, description="排除极轻任务后的原始得分总和")


class StatsSummaryResponse(Aggregate):
    """当前筛选范围内的汇总指标"""


class ReportRow(Aggregate):
    key: str = Field(..., description="分组值：模型名 / 工具 / 设备 / 日期")
    source: Optional[str] = Field(None, description="按模型分组时为所属工具")


class ReportResponse(BaseModel):
    group_by: Literal["model", "source", "device", "date"]
    rows: List[ReportRow]
    total: Aggregate


class TrendPoint(BaseModel):
    task_date: date
    usage_count: int
    rounds: int = 0
    total_tokens: int
    cost: float
    by_source: Dict[str, int] = Field(default_factory=dict, description="各工具的会话数")
    rounds_by_source: Dict[str, int] = Field(default_factory=dict, description="各工具的主动对话次数（交互轮次）")
    cost_by_source: Dict[str, float] = Field(default_factory=dict, description="各工具的折合费用")


class StatsTrendResponse(BaseModel):
    daily: List[TrendPoint]


class CostBucket(BaseModel):
    label: str
    min_cost: float
    max_cost: Optional[float]
    usage_count: int
    cost: float


class InsightsResponse(BaseModel):
    """统计图用的分布数据，跟随筛选条件"""
    models: List[ReportRow] = Field(..., description="按模型汇总，同 /stats/report?group_by=model")
    model_total: Aggregate
    cost_buckets: List[CostBucket] = Field(..., description="单次费用分布")


class ModelOption(BaseModel):
    source: str
    model_name: str


class MetaResponse(BaseModel):
    """筛选下拉框的可选值与服务版本号，来自库里实际出现过的数据与 VERSION 文件"""
    models: List[ModelOption]
    devices: List[str]
    version: str = ""
    ai_score_enabled: bool = False
    ai_score_model: str = ""
    bark_enabled: bool = False
    voice_enabled: bool = False
    voice_transcribe_model: str = ""
    voice_refine_model: str = ""
    voice_refine_thinking_level: str = ""


class RemoteToolInfo(BaseModel):
    source: str
    available: bool = True
    version: str = ""
    bin_path: str = ""
    supports_continue: bool = True


class RemoteDeviceInfo(BaseModel):
    device_name: str
    os_name: str = ""
    hostname: str = ""
    worker_version: str = ""
    tools: List[RemoteToolInfo] = []
    workspace_roots: List[str] = []
    allow_bypass_permissions: bool = False
    active_run_ids: List[str] = []
    connected_at: Optional[datetime] = None
    last_heartbeat: Optional[datetime] = None


class RemoteDevicesResponse(BaseModel):
    devices: List[RemoteDeviceInfo] = []


class RemoteStepItem(BaseModel):
    step_id: Optional[str] = None
    kind: str = "tool"
    title: str
    detail: str = ""
    status: str = "running"
    ts: Optional[str] = None


class RemoteContinueRequest(BaseModel):
    prompt: str = Field("", max_length=50000, description="续聊指令内容（仅 slash_command=compact 时可留空）")
    action: Literal["auto", "continue", "derive_cli"] = Field("auto", description="auto 根据来源自动决策，derive_cli 派生新 CLI 会话")
    slash_command: Optional[Literal["compact", "goal"]] = Field(None, description="受控斜杠命令白名单（仅 Antigravity 支持）")
    device_name: Optional[str] = Field(None, max_length=64, description="覆盖目标设备名，默认取任务来源设备")
    workspace_path: Optional[str] = Field(None, max_length=512, description="覆盖工作目录（历史任务缺失时可手动指定）")
    model: Optional[str] = Field(None, max_length=128, description="可选模型 ID")
    effort: Optional[str] = Field(None, max_length=32, description="可选推理强度")
    permission_mode: Literal["accept_edits", "auto", "plan", "bypass"] = Field("auto", description="执行权限模式")
    notify_on_complete: Optional[bool] = Field(None, description="完成后是否推送 Bark 通知；不传则 continue 沿用任务当前设置")

    @model_validator(mode="after")
    def validate_prompt_required(self):
        if self.slash_command != "compact" and not (self.prompt or "").strip():
            raise ValueError("指令内容不能为空")
        return self


class RemoteNewRunRequest(BaseModel):
    device_name: str = Field(..., min_length=1, max_length=64)
    source: Literal["antigravity", "codex", "claude", "grok"] = Field(..., description="执行工具")
    workspace_path: str = Field(..., min_length=1, max_length=512)
    prompt: str = Field(..., min_length=1, max_length=50000)
    slash_command: Optional[Literal["goal"]] = Field(None, description="新建任务仅支持 /goal 长任务模式（仅 Antigravity 支持）")
    model: Optional[str] = Field(None, max_length=128)
    effort: Optional[str] = Field(None, max_length=32)
    permission_mode: Literal["accept_edits", "auto", "plan", "bypass"] = Field("auto")
    notify_on_complete: bool = Field(False, description="完成后是否推送 Bark 通知")


class RemoteRunResponse(BaseModel):
    id: str
    task_id: Optional[int] = None
    result_task_id: Optional[int] = None
    device_name: str
    action: str
    source: str
    client_kind: Optional[str] = None
    target_session_id: Optional[str] = None
    result_session_id: Optional[str] = None
    workspace_path: Optional[str] = None
    model: Optional[str] = None
    effort: Optional[str] = None
    permission_mode: str = "auto"
    prompt: Optional[str] = None
    notify_on_complete: bool = False
    status: str
    output_text: str = ""
    steps: List[RemoteStepItem] = []
    error_message: Optional[str] = None
    last_seq: int = 0
    synced_to_task: bool = False
    created_at: Optional[datetime] = None
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None


class RemoteRunListResponse(BaseModel):
    runs: List[RemoteRunResponse] = []


class AIScoreBatchRequest(BaseModel):
    """手动批量 AI 打分请求（复用当前筛选范围，始终跳过人工已评任务）"""
    date_from: Optional[date] = None
    date_to: Optional[date] = None
    source: Optional[str] = None
    model_name: Optional[str] = None
    device_name: Optional[str] = None
    rating: Optional[str] = None
    score_source: Optional[str] = None
    cost_range: Optional[Literal["lte_1", "1_3", "3_10", "gt_10"]] = None
    keyword: Optional[str] = None
    favorited: Optional[bool] = None
    status: Optional[Literal["running", "completed"]] = None
    include_auto: bool = Field(False, description="是否重算已有 AI 评分的任务（始终跳过人工锁定）")
    skip_light_single_round: bool = Field(False, description="是否跳过极轻小任务（权重 0.25×）")
    check_followup: bool = Field(True, description="是否启用跨会话返工归因与后验降分")
    task_ids: Optional[List[int]] = Field(None, description="显式指定待打分任务 ID 列表（可选）")


class AIScorePreviewResponse(BaseModel):
    total_matched: int
    eligible_count: int
    skipped_manual_count: int
    skipped_auto_count: int
    skipped_light_single_count: int
    skipped_no_messages_count: int
    skipped_sensitive_count: int = 0
    estimated_input_tokens: int
    estimated_cost_usd: float
    estimated_requests: int = 0
    pending_followup_count: int = 0
    pack_max_tasks: int = 10


class FollowupAdjustmentItem(BaseModel):
    origin_task_id: int
    origin_short_id: Optional[str] = None
    origin_task_name: str
    origin_score_source: Optional[str] = None
    penalty: float
    confidence: float
    applied: bool = Field(..., description="true 表示已自动下调前置 AI 分数；false 表示前置为人工锁定，仅挂待复核提醒")
    new_score: Optional[float] = None


class AIScoreSingleResponse(BaseModel):
    success: bool
    task_id: int
    score: Optional[float] = None
    raw_score: Optional[float] = None
    penalty_score: float = 0.0
    rating: Optional[str] = None
    score_source: Literal["auto", "skipped"] = "auto"
    score_confidence: Optional[float] = None
    score_weight: float
    score_meta: Dict[str, Any]
    usage_tokens: int = 0
    followup_adjustments: List[FollowupAdjustmentItem] = Field(default_factory=list)
    skipped: bool = False
    skip_reason: Optional[str] = None


class AIScoreBatchStartResponse(BaseModel):
    job_id: str
    status: Literal["running", "completed"]
    concurrency: int = 1
    pack_max_tasks: int = 1
    total: int
    skipped_manual: int = 0
    skipped_sensitive: int = 0


class AIScoreBatchStatusResponse(BaseModel):
    job_id: str
    status: Literal["running", "completed", "cancelled", "failed", "rate_limited"]
    stage: Literal["scoring", "followup", "done"] = "scoring"
    concurrency: int = 1
    pack_max_tasks: int = 1
    api_requests: int = 0
    total: int
    done: int
    succeeded: int
    failed: int
    skipped_manual: int = 0
    skipped_sensitive: int = 0
    followup_total: int = 0
    followup_done: int = 0
    penalties_applied: int = 0
    flagged_manual_count: int = 0
    total_input_tokens: int = 0
    estimated_cost_usd: float = 0.0
    current_task_name: str = ""
    rate_limited: bool = False
    rate_limit_message: Optional[str] = None
    rate_limit_resume_at: Optional[str] = None
    errors: List[str] = Field(default_factory=list)
    started_at: str
    finished_at: Optional[str] = None


class VoiceDraftRequest(BaseModel):
    audio_base64: str = Field(..., min_length=1, max_length=23_068_672, description="录音 Base64 内容（可带 data: 前缀）")
    mime_type: str = Field("audio/webm", max_length=64, description="录音 MIME 类型")
    context_hint: Optional[str] = Field(None, max_length=400, description="可选术语提示")


class VoiceConfirmRequest(BaseModel):
    draft_text: str = Field(..., min_length=1, max_length=8000, description="灰色草稿文本")
    corrections: List[str] = Field(default_factory=list, max_length=12, description="按时间排序的口头纠正列表")
    base_prompt: Optional[str] = Field(None, max_length=2000, description="正式输入框原有正文（仅作背景参考）")
    task_id: Optional[int] = Field(None, description="可选关联会话 ID，用于在服务端安全提取最近 3 轮对话上下文")
    include_context: bool = Field(True, description="是否附带最近 3 轮脱敏对话上下文（命中敏感规则时自动跳过）")

    @field_validator("corrections")
    @classmethod
    def validate_correction_items(cls, v: List[str]) -> List[str]:
        for item in v:
            if len(str(item or "")) > 2000:
                raise ValueError("单条口头纠正文本不能超过 2000 字")
        return v


class VoiceTextResponse(BaseModel):
    text: str
    model: str
    context_used: bool = False
    context_skipped_reason: Optional[str] = None


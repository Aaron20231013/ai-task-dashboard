from datetime import datetime, timezone
from sqlalchemy import (
    Column, Integer, String, Text, Float, Date, DateTime, Boolean, UniqueConstraint, Index, ForeignKey
)
from sqlalchemy.orm import column_property, deferred
from app.database import Base


def utcnow():
    """naive UTC 时间，SQLite 不存时区"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, autoincrement=True)
    username = Column(String(32), nullable=False, unique=True)
    password_hash = Column(String(255), nullable=False)       # pbkdf2_sha256$轮数$盐$摘要
    created_at = Column(DateTime, default=utcnow)


class AuthToken(Base):
    """登录令牌，库里只存 SHA-256；网页令牌有过期时间，上报客户端令牌长期有效"""
    __tablename__ = "auth_tokens"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    token_hash = Column(String(64), nullable=False, unique=True)
    kind = Column(String(16), nullable=False, default="web")  # web / client
    name = Column(String(64), nullable=True)                  # 客户端设备名
    created_at = Column(DateTime, default=utcnow)
    last_used_at = Column(DateTime, default=utcnow)
    expires_at = Column(DateTime, nullable=True)              # 为空表示不过期


class AITask(Base):
    __tablename__ = "ai_tasks"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)  # 所属账号
    task_date = Column(Date, nullable=False, index=True)
    source = Column(String(32), nullable=False)               # antigravity / claude / codex / grok
    session_id = Column(String(64), nullable=False)           # 原始会话ID
    short_id = Column(String(16), nullable=True)              # 8位短ID
    model_name = Column(String(64), nullable=False)           # 模型名
    last_model = Column(String(128), nullable=True)           # 最后一次调用的标准模型 ID（供远程续跑继承）
    reasoning_effort = Column(String(32), nullable=True)      # 最后一次调用的推理强度（如 low/medium/high/xhigh/max）
    task_name = Column(String(255), nullable=False)           # 任务标题
    start_time = Column(String(16), nullable=False)           # 开始时间 HH:MM
    end_time = Column(String(16), nullable=False)             # 结束时间 HH:MM
    sort_time = Column(DateTime, nullable=True)               # 精确排序时间戳
    questions = Column(Text, nullable=True)                   # 格式化提问内容摘要
    q_count = Column(Integer, default=1)                      # 提问条数
    rounds_summary = Column(String(64), nullable=True)        # 交互概要，如 '共 5 轮交互'
    rounds = Column(Integer, default=1)                       # 交互轮数

    # 总 Token 组成字段（用于列表总计显示）
    input_tokens = Column(Integer, default=0)
    output_tokens = Column(Integer, default=0)
    cache_read_tokens = Column(Integer, default=0)
    cache_write_tokens = Column(Integer, default=0)
    total_tokens = Column(Integer, default=0)
    token_detail = Column(Text, nullable=True)                # 多行文本格式的 Token 明细

    # 费用信息
    cost = Column(Float, default=0.0)                         # 费用数值(美元)
    cost_str = Column(String(32), default="$0.00")            # 格式化费用字符串

    pricing_missing = Column(Boolean, nullable=True)  # NULL 为旧客户端，不能把全部零费率视为缺价

    # 人工复盘、精细评分与收藏
    name_customized = Column(Boolean, default=False, nullable=False)             # 是否手动重命名过标题
    rating = Column(String(16), nullable=True, index=True)    # 好 / 中 / 差（由 1–10 分同步映射）
    score = Column(Float, nullable=True, index=True)          # 1.0–10.0 生效分（保留 1 位小数）
    score_source = Column(String(16), nullable=True, index=True)  # manual / auto / skipped / NULL
    raw_score = Column(Float, nullable=True)                  # AI 原始未扣分分值
    penalty_score = Column(Float, default=0.0, nullable=False)    # 跨会话后验返工扣分合计
    score_confidence = Column(Float, nullable=True)           # AI 打分置信度 0–1
    score_meta_json = Column(Text, nullable=True)             # AI 信号、概率明细与返工关联 JSON
    needs_review = Column(Boolean, default=False, nullable=False, index=True)  # 人工锁定任务疑似被后续返工时的复核提醒
    comment = Column(Text, nullable=True)                     # 评语
    is_favorited = Column(Boolean, default=False, nullable=False, index=True)  # 是否收藏
    notify_on_complete = Column(Boolean, default=False, nullable=False)        # 完成后是否推送 Bark 通知（默认关闭）
    # 来源设备与本地续跑定位元数据
    device_name = Column(String(64), nullable=True)           # 来源设备
    raw_session_id = Column(String(64), nullable=True, index=True)  # 跨天拆分前的原始会话ID
    workspace_path = Column(String(512), nullable=True)       # 本地工作目录路径
    client_kind = Column(String(32), nullable=True)           # antigravity-app / antigravity-cli / codex / claude-cli / grok-cli

    # 免登录分享（随机令牌，默认 24 小时有效）
    share_token = Column(String(64), nullable=True, unique=True, index=True)
    share_expires_at = Column(DateTime, nullable=True)        # UTC naive

    # 任务运行状态（running / completed；历史存量默认 completed）
    status = Column(String(16), nullable=False, default="completed", index=True)
    status_updated_at = Column(DateTime, nullable=True)       # UTC naive，状态最近变更时间
    running_since = Column(DateTime, nullable=True)           # UTC naive，本轮开始运行时间
    last_event_at = Column(DateTime, nullable=True)           # UTC naive，客户端事件时间戳（防并发乱序）

    is_placeholder = Column(Boolean, default=False, nullable=False)  # 仅新建且没有助手回复的占位可清理
    last_content_at = Column(DateTime, nullable=True)              # 最近一次内容快照的事件时间，与状态独立

    # 完整对话历史 JSON（延迟加载，列表查询不读大文本）
    messages_json = deferred(Column(Text, nullable=True))

    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    __table_args__ = (
        UniqueConstraint('source', 'session_id', name='uq_source_session'),
        Index('idx_source_model', 'source', 'model_name'),
        Index('idx_user_task_date', 'user_id', 'task_date'),
        Index('idx_user_sort_time', 'user_id', 'sort_time'),
    )


AITask.has_messages = column_property(
    AITask.__table__.c.messages_json.isnot(None) & (AITask.__table__.c.messages_json != "")
)


class RemoteRun(Base):
    """远程执行任务记录（由反连本机 Worker 承接，用于断线恢复与审计）"""
    __tablename__ = "remote_runs"

    id = Column(String(40), primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    task_id = Column(Integer, nullable=True, index=True)              # 发起来源任务 ID（不变）
    result_task_id = Column(Integer, nullable=True, index=True)       # 执行后落库/派生的目标任务 ID
    device_name = Column(String(64), nullable=False, index=True)
    action = Column(String(24), nullable=False, default="continue")   # continue / derive_cli / new
    source = Column(String(32), nullable=False)                       # antigravity / codex / claude / grok
    client_kind = Column(String(32), nullable=True)
    target_session_id = Column(String(64), nullable=True)
    result_session_id = Column(String(64), nullable=True)
    workspace_path = Column(String(512), nullable=True)
    model = Column(String(128), nullable=True)
    effort = Column(String(32), nullable=True)
    permission_mode = Column(String(32), nullable=False, default="accept_edits")
    prompt = Column(Text, nullable=True)
    notify_on_complete = Column(Boolean, default=False, nullable=False)        # 完成后是否推送 Bark 通知（默认关闭）
    status = Column(String(24), nullable=False, default="queued", index=True)  # queued / running / completed / failed / aborted
    output_text = Column(Text, nullable=True)
    steps_json = Column(Text, nullable=True)
    last_seq = Column(Integer, default=0, nullable=False)       # 与输出、步骤同一事务落库的累计确认序号
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime, default=utcnow)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    __table_args__ = (
        Index("idx_remote_runs_user_created", "user_id", "created_at"),
        Index("idx_remote_runs_user_task", "user_id", "task_id"),
    )

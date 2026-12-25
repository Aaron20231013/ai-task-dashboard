import logging
import os
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker, declarative_base
from app.config import DATABASE_URL

logger = logging.getLogger("ai_task_dashboard.database")

if DATABASE_URL.startswith("sqlite"):
    db_file = DATABASE_URL.replace("sqlite:///", "")
    db_dir = os.path.dirname(db_file)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    engine = create_engine(
        DATABASE_URL,
        connect_args={"check_same_thread": False}
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_conn, _):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA temp_store=MEMORY")
        cursor.execute("PRAGMA cache_size=-16000")
        cursor.close()
else:
    engine = create_engine(
        DATABASE_URL,
        pool_pre_ping=True,
        pool_recycle=3600
    )

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def begin_write(db):
    """SQLite 在读改写前获取写锁，避免两个请求都读到旧值。仅用于无网络等待的短事务。"""
    conn = db.connection()
    if conn.dialect.name == "sqlite" and not conn.connection.driver_connection.in_transaction:
        try:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        except OperationalError as exc:
            logger.warning("SQLite 获取写锁失败: %s", exc)
            raise


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db():
    """建表，并给老库补上后加的列与复合索引（create_all 不会改已有表）"""
    from app import models  # noqa: F401  注册模型

    Base.metadata.create_all(bind=engine)
    columns = {c["name"] for c in inspect(engine).get_columns("ai_tasks")}
    with engine.begin() as conn:
        if "user_id" not in columns:
            conn.execute(text("ALTER TABLE ai_tasks ADD COLUMN user_id INTEGER REFERENCES users(id)"))
            conn.execute(text("CREATE INDEX ix_ai_tasks_user_id ON ai_tasks (user_id)"))
        if "name_customized" not in columns:
            conn.execute(text("ALTER TABLE ai_tasks ADD COLUMN name_customized BOOLEAN NOT NULL DEFAULT 0"))
        if "is_favorited" not in columns:
            conn.execute(text("ALTER TABLE ai_tasks ADD COLUMN is_favorited BOOLEAN NOT NULL DEFAULT 0"))
        if "share_token" not in columns:
            conn.execute(text("ALTER TABLE ai_tasks ADD COLUMN share_token VARCHAR(64)"))
        if "share_expires_at" not in columns:
            conn.execute(text("ALTER TABLE ai_tasks ADD COLUMN share_expires_at DATETIME"))
        if "status" not in columns:
            conn.execute(text("ALTER TABLE ai_tasks ADD COLUMN status VARCHAR(16) NOT NULL DEFAULT 'completed'"))
        if "status_updated_at" not in columns:
            conn.execute(text("ALTER TABLE ai_tasks ADD COLUMN status_updated_at DATETIME"))
        if "running_since" not in columns:
            conn.execute(text("ALTER TABLE ai_tasks ADD COLUMN running_since DATETIME"))
        if "last_event_at" not in columns:
            conn.execute(text("ALTER TABLE ai_tasks ADD COLUMN last_event_at DATETIME"))
        if "raw_session_id" not in columns:
            conn.execute(text("ALTER TABLE ai_tasks ADD COLUMN raw_session_id VARCHAR(64)"))
        if "workspace_path" not in columns:
            conn.execute(text("ALTER TABLE ai_tasks ADD COLUMN workspace_path VARCHAR(512)"))
        if "client_kind" not in columns:
            conn.execute(text("ALTER TABLE ai_tasks ADD COLUMN client_kind VARCHAR(32)"))
        if "score" not in columns:
            conn.execute(text("ALTER TABLE ai_tasks ADD COLUMN score FLOAT"))
        if "score_source" not in columns:
            conn.execute(text("ALTER TABLE ai_tasks ADD COLUMN score_source VARCHAR(16)"))
        if "raw_score" not in columns:
            conn.execute(text("ALTER TABLE ai_tasks ADD COLUMN raw_score FLOAT"))
        if "penalty_score" not in columns:
            conn.execute(text("ALTER TABLE ai_tasks ADD COLUMN penalty_score FLOAT NOT NULL DEFAULT 0.0"))
        if "score_confidence" not in columns:
            conn.execute(text("ALTER TABLE ai_tasks ADD COLUMN score_confidence FLOAT"))
        if "score_meta_json" not in columns:
            conn.execute(text("ALTER TABLE ai_tasks ADD COLUMN score_meta_json TEXT"))
        if "needs_review" not in columns:
            conn.execute(text("ALTER TABLE ai_tasks ADD COLUMN needs_review BOOLEAN NOT NULL DEFAULT 0"))
        if "notify_on_complete" not in columns:
            conn.execute(text("ALTER TABLE ai_tasks ADD COLUMN notify_on_complete BOOLEAN NOT NULL DEFAULT 0"))
        if "pricing_missing" not in columns:
            conn.execute(text("ALTER TABLE ai_tasks ADD COLUMN pricing_missing BOOLEAN"))
        if "is_placeholder" not in columns:
            conn.execute(text("ALTER TABLE ai_tasks ADD COLUMN is_placeholder BOOLEAN NOT NULL DEFAULT 0"))
        if "last_content_at" not in columns:
            conn.execute(text("ALTER TABLE ai_tasks ADD COLUMN last_content_at DATETIME"))
        if "last_model" not in columns:
            conn.execute(text("ALTER TABLE ai_tasks ADD COLUMN last_model VARCHAR(128)"))
        if "reasoning_effort" not in columns:
            conn.execute(text("ALTER TABLE ai_tasks ADD COLUMN reasoning_effort VARCHAR(32)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_ai_tasks_status ON ai_tasks (status)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_ai_tasks_raw_session_id ON ai_tasks (raw_session_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_ai_tasks_is_favorited ON ai_tasks (is_favorited)"))
        conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_ai_tasks_share_token ON ai_tasks (share_token)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS idx_user_task_date ON ai_tasks (user_id, task_date)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS idx_user_sort_time ON ai_tasks (user_id, sort_time)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_ai_tasks_score ON ai_tasks (score)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_ai_tasks_score_source ON ai_tasks (score_source)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_ai_tasks_needs_review ON ai_tasks (needs_review)"))
        # 存量老数据一次性无损回填：已有 rating 统一折算到 1–10 分制并标记为人工锁定
        conn.execute(text("""
            UPDATE ai_tasks
            SET score = CASE rating WHEN '好' THEN 10.0 WHEN '中' THEN 5.5 WHEN '差' THEN 1.0 END,
                score_source = 'manual'
            WHERE rating IN ('好', '中', '差') AND score IS NULL AND score_source IS NULL
        """))

        run_columns = {c["name"] for c in inspect(engine).get_columns("remote_runs")}
        if "last_seq" not in run_columns:
            conn.execute(text("ALTER TABLE remote_runs ADD COLUMN last_seq INTEGER NOT NULL DEFAULT 0"))
        if "result_task_id" not in run_columns:
            conn.execute(text("ALTER TABLE remote_runs ADD COLUMN result_task_id INTEGER"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_remote_runs_result_task_id ON remote_runs (result_task_id)"))
        if "notify_on_complete" not in run_columns:
            conn.execute(text("ALTER TABLE remote_runs ADD COLUMN notify_on_complete BOOLEAN NOT NULL DEFAULT 0"))
        if "effort" not in run_columns:
            conn.execute(text("ALTER TABLE remote_runs ADD COLUMN effort VARCHAR(32)"))

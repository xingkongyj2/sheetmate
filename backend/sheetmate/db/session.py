"""SQLite 连接与会话管理（SQLAlchemy 2.0）。

本地优先：单文件数据库 data/app.db，零部署；量大以后可以换 PostgreSQL，上层代码不用改。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import threading

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import NullPool

from sheetmate.core.config.settings import settings


class Base(DeclarativeBase):
    """所有 ORM 模型的基类。"""


settings.ensure_dirs()
# 本地单文件 SQLite 不应受 SQLAlchemy 2.0 默认 QueuePool(5+10) 连接数上限约束：
# 多文件批量交付、SSE 长连接、后台脱敏与前端轮询并发时，QueuePool 容易触发 15 连接耗尽报错；
# 使用 NullPool 每次会话结束即释放本地文件句柄，配合 WAL + busy_timeout 支持高并发读写。
engine = create_engine(
    f"sqlite:///{settings.db_path}",
    connect_args={"check_same_thread": False, "timeout": 60},
    poolclass=NullPool,
)
_wal_lock = threading.Lock()
_wal_initialized = False


@event.listens_for(engine, "connect")
def _sqlite_pragmas(dbapi_connection, _record) -> None:
    """启用外键约束、WAL 并发读写、锁等待超时与合理刷盘策略。"""
    global _wal_initialized
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA busy_timeout=60000")
    if not _wal_initialized:
        with _wal_lock:
            if not _wal_initialized:
                cursor.execute("PRAGMA journal_mode=WAL")
                _wal_initialized = True
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA temp_store=MEMORY")
    cursor.execute("PRAGMA cache_size=-16000")
    cursor.close()


SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)


def init_db() -> None:
    """建表（幂等），并给已有的表补上新版本新增的列（本地升级时不用手动迁移）。"""
    from sheetmate.db import models # noqa: F401  确保模型已注册

    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        _add_missing_columns(conn)
        _ensure_indexes(conn)


def _ensure_indexes(conn) -> None:
    """为老库补齐模型上新增的索引（幂等），避免消息/文件/记忆/运行记录全表扫描。"""
    inspector = inspect(conn)
    for table in Base.metadata.sorted_tables:
        if not inspector.has_table(table.name):
            continue
        existing = {idx["name"] for idx in inspector.get_indexes(table.name)}
        for index in table.indexes:
            if index.name not in existing:
                index.create(conn, checkfirst=True)


def _add_missing_columns(conn) -> list[str]:
    """轻量迁移：模型里有、数据库里没有的列，用 ALTER TABLE ADD COLUMN 补上（SQLite 只支持加列，正好够用）。

    新列一律允许为空；模型里写了标量默认值的，同时作为数据库默认值，已有的行会得到这个值。
    """
    inspector = inspect(conn)
    added: list[str] = []
    for table in Base.metadata.sorted_tables:
        if not inspector.has_table(table.name):
            continue
        existing = {c["name"] for c in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in existing:
                continue
            ddl = f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {column.type.compile(dialect=conn.dialect)}'
            default = column.default.arg if column.default is not None and column.default.is_scalar else None
            if isinstance(default, bool):
                ddl += f" DEFAULT {int(default)}"
            elif isinstance(default, (int, float)):
                ddl += f" DEFAULT {default}"
            elif isinstance(default, str):
                ddl += " DEFAULT '" + default.replace("'", "''") + "'"
            conn.exec_driver_sql(ddl)
            added.append(f"{table.name}.{column.name}")
    _ensure_memory_id_sequence(conn)
    return added


def _ensure_memory_id_sequence(conn) -> None:
    """Seed a monotonic memory ID watermark without rebuilding legacy tables."""
    from sheetmate.db.models import MemoryIdSequence

    MemoryIdSequence.__table__.create(conn, checkfirst=True)
    if not inspect(conn).has_table("memories"):
        return
    maximum = int(conn.execute(text("SELECT COALESCE(MAX(id), 0) FROM memories")).scalar_one())
    if conn.dialect.name == "sqlite":
        has_sequence = conn.execute(text(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_sequence'"
        )).first()
        if has_sequence:
            sqlite_max = conn.execute(text(
                "SELECT COALESCE(MAX(seq), 0) FROM sqlite_sequence WHERE name = 'memories'"
            )).scalar_one()
            maximum = max(maximum, int(sqlite_max or 0))
    conn.execute(text(
        "INSERT INTO memory_id_sequence (name, last_id) VALUES ('memories', :maximum) "
        "ON CONFLICT(name) DO UPDATE SET last_id = MAX(memory_id_sequence.last_id, excluded.last_id)"
    ), {"maximum": maximum})
    if conn.dialect.name == "sqlite":
        conn.exec_driver_sql(
            "CREATE TRIGGER IF NOT EXISTS memories_advance_id_watermark "
            "AFTER INSERT ON memories BEGIN "
            "INSERT INTO memory_id_sequence (name, last_id) VALUES ('memories', NEW.id) "
            "ON CONFLICT(name) DO UPDATE SET last_id = MAX(memory_id_sequence.last_id, excluded.last_id); "
            "END"
        )


@event.listens_for(Base.metadata, "after_create")
def _initialise_memory_id_sequence(_metadata, connection, **_kwargs) -> None:
    # Also install the allocator in isolated databases created by metadata,
    # including tests and future command-line import tools.
    _ensure_memory_id_sequence(connection)


@contextmanager
def session_scope() -> Iterator[Session]:
    """服务层使用的事务上下文：成功提交，异常回滚。"""
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_db() -> Iterator[Session]:
    """FastAPI 依赖：每个请求一个会话。"""
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

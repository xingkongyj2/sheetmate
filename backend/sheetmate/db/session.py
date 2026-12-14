"""数据库连接与会话管理（SQLAlchemy 2.0，兼容 MySQL 8.0+ 与本地 SQLite）。

- 配置了 `DATABASE_URL`（或 `MYSQL_HOST`）时自动连接 MySQL（使用 PyMySQL + 连接池保活）；
- 未配置时回退到本地单文件 SQLite（`data/app.db`），保持单机开发与单元测试零部署。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import threading
from typing import Any

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.engine.url import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import NullPool

from sheetmate.core.config.settings import settings


class Base(DeclarativeBase):
    """所有 ORM 模型的基类。"""


_wal_lock = threading.Lock()
_wal_initialized = False


def _build_engine(database_url: str) -> Engine:
    if database_url.startswith("sqlite:"):
        # 本地单文件 SQLite 不应受 SQLAlchemy 2.0 默认 QueuePool(5+10) 连接数上限约束：
        # 多文件批量交付、SSE 长连接、后台脱敏与前端轮询并发时，QueuePool 容易触发 15 连接耗尽报错；
        # 使用 NullPool 每次会话结束即释放本地文件句柄，配合 WAL + busy_timeout 支持高并发读写。
        eng = create_engine(
            database_url,
            connect_args={"check_same_thread": False, "timeout": 60},
            poolclass=NullPool,
            echo=settings.db_echo,
        )

        @event.listens_for(eng, "connect")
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

        return eng

    connect_args: dict[str, Any] = {}
    if database_url.startswith("mysql+"):
        connect_args["charset"] = "utf8mb4"
    return create_engine(
        database_url,
        pool_pre_ping=True,
        pool_size=max(1, settings.db_pool_size),
        max_overflow=max(0, settings.db_max_overflow),
        pool_recycle=max(60, settings.db_pool_recycle),
        pool_timeout=max(5, settings.db_pool_timeout),
        connect_args=connect_args,
        echo=settings.db_echo,
    )


settings.ensure_dirs()
engine = _build_engine(settings.effective_database_url)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)


def insert_ignore(db: Session, model: Any, values: dict[str, Any], *, index_elements: list[str] | None = None):
    """方言无关的幂等插入：冲突时静默忽略并返回执行结果（新建 rowcount==1，冲突忽略 rowcount==0）。"""
    dialect = db.get_bind().dialect.name
    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        return db.execute(sqlite_insert(model).values(**values).on_conflict_do_nothing(index_elements=index_elements))
    if dialect == "mysql":
        from sqlalchemy.dialects.mysql import insert as mysql_insert

        return db.execute(mysql_insert(model).values(**values).prefix_with("IGNORE"))
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    return db.execute(pg_insert(model).values(**values).on_conflict_do_nothing(index_elements=index_elements))


def _is_mysql_unknown_database(exc: OperationalError) -> bool:
    orig = getattr(exc, "orig", None)
    args = getattr(orig, "args", ()) if orig is not None else ()
    if args and args[0] == 1049:
        return True
    return "unknown database" in str(exc).lower()


def ensure_database_exists(database_url: str, *, auto_create: bool = True, target_engine: Engine | None = None) -> bool:
    """MySQL 目标库不存在时自动建库（utf8mb4）；返回本次是否新建了数据库。

    若库已存在则直接返回 False（不要求当前账号具备建库权限，兼容公司 DBA 预建库场景）。
    """
    if not database_url.startswith("mysql+"):
        return False
    url = make_url(database_url)
    db_name = (url.database or "").strip()
    if not db_name:
        return False
    eng = target_engine or engine
    try:
        with eng.connect() as conn:
            conn.execute(text("SELECT 1"))
        return False
    except OperationalError as exc:
        if not _is_mysql_unknown_database(exc):
            raise
        if not auto_create:
            raise RuntimeError(
                f"MySQL 数据库「{db_name}」不存在且已关闭自动建库（DB_AUTO_CREATE=0），"
                f"请先创建数据库：CREATE DATABASE `{db_name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;"
            ) from exc

    eng.dispose()
    server_url = url.set(database="")
    temp_engine = create_engine(server_url, connect_args={"charset": "utf8mb4"}, poolclass=NullPool)
    safe_db = db_name.replace("`", "``")
    try:
        with temp_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.exec_driver_sql(
                f"CREATE DATABASE IF NOT EXISTS `{safe_db}` "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
    except Exception as create_exc:
        raise RuntimeError(
            f"MySQL 数据库「{db_name}」不存在，且当前账号自动建库失败（可能无 CREATE 权限）：{create_exc}。"
            f"请联系管理员/DBA 先执行：CREATE DATABASE `{db_name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;"
        ) from create_exc
    finally:
        temp_engine.dispose()
    return True


def init_db() -> None:
    """自动建库（如配置了 MySQL 且库尚不存在）、建表（幂等），并给已有的表补上新版本新增的列。"""
    from sheetmate.db import models  # noqa: F401  确保模型已注册

    ensure_database_exists(settings.effective_database_url, auto_create=settings.db_auto_create)
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        _add_missing_columns(conn)
        _ensure_indexes(conn)


def _ensure_indexes(conn) -> None:
    """为老库补齐模型上新增的索引（幂等），避免消息/文件/记忆/运行记录全表扫描。"""
    import sheetmate.db.models  # noqa: F401  # 确保所有 ORM 模型都已注册到 Base.metadata

    inspector = inspect(conn)
    for table in Base.metadata.sorted_tables:
        if not inspector.has_table(table.name):
            continue
        existing = {idx["name"] for idx in inspector.get_indexes(table.name)}
        for index in table.indexes:
            if index.name not in existing:
                index.create(conn, checkfirst=True)


def _add_missing_columns(conn) -> list[str]:
    """轻量迁移：模型里有、数据库里没有的列，用 ALTER TABLE ADD COLUMN 补上。

    新列一律允许为空；模型里写了标量默认值的，同时作为数据库默认值（MySQL 的 TEXT/JSON/BLOB 除外）。
    """
    import sheetmate.db.models  # noqa: F401  # 确保所有 ORM 模型都已注册到 Base.metadata

    inspector = inspect(conn)
    preparer = conn.dialect.identifier_preparer
    is_mysql = conn.dialect.name == "mysql"
    added: list[str] = []
    for table in Base.metadata.sorted_tables:
        if not inspector.has_table(table.name):
            continue
        existing = {c["name"] for c in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in existing:
                continue
            compiled_type = column.type.compile(dialect=conn.dialect)
            ddl = (
                f"ALTER TABLE {preparer.quote(table.name)} "
                f"ADD COLUMN {preparer.quote(column.name)} {compiled_type}"
            )
            default = column.default.arg if column.default is not None and column.default.is_scalar else None
            # MySQL 不允许 TEXT / LONGTEXT / BLOB / JSON 列带字面 DEFAULT
            disallow_default = is_mysql and any(
                token in compiled_type.upper() for token in ("TEXT", "BLOB", "JSON")
            )
            if not disallow_default:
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
    if conn.dialect.name == "mysql":
        conn.execute(text(
            "INSERT INTO memory_id_sequence (name, last_id) VALUES ('memories', :maximum) "
            "ON DUPLICATE KEY UPDATE last_id = GREATEST(last_id, :maximum)"
        ), {"maximum": maximum})
        return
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

"""
数据库连接管理
异步 SQLAlchemy 引擎 + Session 工厂 + Alembic 迁移引导
"""

import asyncio
import sys
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, select, text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import settings
from app.models import Base


def _ensure_db_dir():
    """确保 SQLite 数据库文件所在目录存在"""
    if "sqlite" in settings.DATABASE_URL:
        # 从 URL 提取路径: sqlite+aiosqlite:///./data/gpu_cloud.db
        db_path = settings.DATABASE_URL.split("///")[-1]
        db_dir = Path(db_path).parent
        db_dir.mkdir(parents=True, exist_ok=True)


# 确保目录存在
_ensure_db_dir()

# 创建异步引擎
engine = create_async_engine(
    settings.DATABASE_URL,
    echo=settings.APP_DEBUG,
    pool_pre_ping=True,
)

# Session 工厂
async_session_factory = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


def _alembic_config() -> Config:
    """构造指向项目内 alembic 目录的迁移配置"""
    root = settings.project_root
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))
    return cfg


def _run_alembic(command_name: str, revision: str = "head"):
    cfg = _alembic_config()
    if command_name == "upgrade":
        command.upgrade(cfg, revision)
    elif command_name == "stamp":
        command.stamp(cfg, revision)
    else:
        raise ValueError(f"未知的 alembic 命令: {command_name}")


def _detect_legacy_revision(tables: set[str], columns: dict[str, set[str]]) -> str:
    """只为确实存在的旧 schema 补基线，不能直接 stamp head。"""
    if not {"tenants", "tenant_models", "deployed_services"} <= tables:
        raise RuntimeError("无法识别现有数据库结构，拒绝自动标记迁移版本")
    if "nodes" in tables and "node_id" in columns.get("deployed_services", set()):
        return "b64d30ee7a54"
    return "80146c9534b7"


async def init_db():
    """控制面执行迁移；节点只检查连接，避免多节点并发修改共享 schema。"""
    if settings.NODE_ROLE == "node":
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return

    if settings.DATABASE_URL.startswith("postgresql"):
        async with engine.connect() as lock_conn:
            transaction = await lock_conn.begin()
            await lock_conn.execute(text("SELECT pg_advisory_xact_lock(824719364)"))
            tables, stamped, columns = await lock_conn.run_sync(_migration_state)
            await _migrate_detected_state(tables, stamped, columns)
            await transaction.commit()
    else:
        async with engine.begin() as conn:
            tables, stamped, columns = await conn.run_sync(_migration_state)
        await _migrate_detected_state(tables, stamped, columns)


async def _migrate_detected_state(tables, stamped, columns):
    if stamped:
        await asyncio.to_thread(_run_alembic, "upgrade")
    elif tables:
        baseline = _detect_legacy_revision(set(tables), columns)
        await asyncio.to_thread(_run_alembic, "stamp", baseline)
        await asyncio.to_thread(_run_alembic, "upgrade")
    else:
        await asyncio.to_thread(_run_alembic, "upgrade")



def _migration_state(sync_conn) -> tuple[list[str], bool, dict[str, set[str]]]:
    insp = inspect(sync_conn)
    tables = insp.get_table_names()
    columns = {
        table: {column["name"] for column in insp.get_columns(table)}
        for table in tables
        if table in {"tenants", "tenant_models", "deployed_services"}
    }
    stamped = False
    if "alembic_version" in tables:
        stamped = bool(
            sync_conn.execute(text("SELECT 1 FROM alembic_version LIMIT 1")).scalar()
        )
    return tables, stamped, columns


async def get_db() -> AsyncSession:
    """获取数据库 Session（依赖注入用）"""
    async with async_session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()

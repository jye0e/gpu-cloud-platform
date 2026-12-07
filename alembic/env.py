"""
Alembic 迁移环境（异步引擎）
数据库 URL 来自 app.config.settings.DATABASE_URL，支持 aiosqlite / asyncpg
"""

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy.ext.asyncio import async_engine_from_config

from app.config import settings
from app.models import Base

config = context.config
# 优先使用调用方显式指定的 URL（如数据迁移脚本），否则回退到应用配置
if config.get_main_option("sqlalchemy.url") is None:
    config.set_main_option("sqlalchemy.url", settings.DATABASE_URL)

_url = config.get_main_option("sqlalchemy.url")
if _url.startswith("sqlite://") and not _url.startswith("sqlite+"):
    config.set_main_option("sqlalchemy.url", _url.replace("sqlite://", "sqlite+aiosqlite://", 1))
elif _url.startswith("postgresql://") and not _url.startswith("postgresql+"):
    config.set_main_option("sqlalchemy.url", _url.replace("postgresql://", "postgresql+asyncpg://", 1))

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    engine = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
    )
    async with engine.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await engine.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()

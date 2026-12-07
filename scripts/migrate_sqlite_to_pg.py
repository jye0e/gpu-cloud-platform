"""
一次性数据迁移脚本: SQLite → PostgreSQL

用法（在项目根目录执行）:
  py scripts/migrate_sqlite_to_pg.py --target postgresql+asyncpg://user:pass@host:5432/gpu_cloud

行为:
  1. 对目标库执行 alembic upgrade head（可 --skip-schema 跳过）
  2. 校验目标库为空（防止重复迁移覆盖数据）
  3. 按外键依赖顺序搬运 5 张表数据（保留原 id）
  4. 重置 PostgreSQL 序列到 max(id)

也可以用 --source 指定其他 SQLite 文件路径，默认取应用配置中的 DATABASE_URL。
"""

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from alembic import command
from alembic.config import Config
from sqlalchemy import func, insert, select, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import settings
from app.models import Base


def upgrade_target(target_url: str) -> None:
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))
    cfg.set_main_option("sqlalchemy.url", target_url)
    command.upgrade(cfg, "head")


def to_async_sqlite_url(source: str) -> str:
    if "://" in source:
        return source
    return "sqlite+aiosqlite:///" + str(Path(source).resolve())


async def check_target_empty(dst_engine) -> list[str]:
    non_empty = []
    async with dst_engine.connect() as conn:
        for table in Base.metadata.sorted_tables:
            count = (
                await conn.execute(select(func.count()).select_from(table))
            ).scalar()
            if count:
                non_empty.append(f"{table.name}={count}")
    return non_empty


async def copy_data(src_engine, dst_engine) -> dict[str, int]:
    counts: dict[str, int] = {}
    async with src_engine.connect() as src:
        for table in Base.metadata.sorted_tables:
            rows = (await src.execute(select(table))).mappings().all()
            counts[table.name] = len(rows)
            if rows:
                async with dst_engine.begin() as dst:
                    await dst.execute(insert(table), [dict(r) for r in rows])
    return counts


async def reset_sequences(dst_engine) -> None:
    async with dst_engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            max_id = (await conn.execute(select(func.max(table.c.id)))).scalar()
            if max_id is not None:
                await conn.execute(
                    text("SELECT setval(pg_get_serial_sequence(:t, 'id'), :v)"),
                    {"t": table.name, "v": max_id},
                )
            else:
                await conn.execute(
                    text("SELECT setval(pg_get_serial_sequence(:t, 'id'), 1, false)"),
                    {"t": table.name},
                )


async def main_async(args) -> None:
    src_engine = create_async_engine(to_async_sqlite_url(args.source))
    dst_engine = create_async_engine(args.target)

    non_empty = await check_target_empty(dst_engine)
    if non_empty:
        print(f"[中止] 目标库非空: {', '.join(non_empty)}，为防止覆盖数据拒绝迁移")
        sys.exit(1)

    print("开始搬运数据（保留原 id）...")
    counts = await copy_data(src_engine, dst_engine)
    await reset_sequences(dst_engine)

    await src_engine.dispose()
    await dst_engine.dispose()

    print("迁移完成:")
    for name, count in counts.items():
        print(f"  {name}: {count} 行")


def main() -> None:
    parser = argparse.ArgumentParser(description="SQLite → PostgreSQL 数据迁移")
    parser.add_argument(
        "--source",
        default=settings.DATABASE_URL,
        help="SQLite 文件路径或连接 URL，默认取应用配置",
    )
    parser.add_argument(
        "--target",
        required=True,
        help="PostgreSQL URL, 如 postgresql+asyncpg://user:pass@host:5432/dbname",
    )
    parser.add_argument(
        "--skip-schema",
        action="store_true",
        help="跳过对目标库执行 alembic upgrade（目标库已建表时使用）",
    )
    args = parser.parse_args()

    if not args.skip_schema:
        print("对目标库执行 alembic upgrade head ...")
        upgrade_target(args.target)

    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()

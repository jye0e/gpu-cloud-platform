"""租户级操作锁。锁只保护短事务，不得在持有期间等待容器或下载。"""

from contextlib import asynccontextmanager

from app.core.redis import DistributedLock


@asynccontextmanager
async def tenant_operation_lock(tenant_id: str, operation: str = "write", ttl: int = 60):
    lock = DistributedLock(
        f"tenant:{tenant_id}:{operation}",
        ttl=ttl,
        max_wait=30,
    )
    await lock.acquire()
    try:
        yield
    finally:
        await lock.release()

"""
Redis 连接管理
- REDIS_URL 未配置: 进程内存降级实现（语义一致，仅单实例部署可用）
- 已配置: 分布式限流/锁/跨实例状态（集群部署必须）
"""

import asyncio
import time
import uuid
from typing import Optional
from urllib.parse import urlsplit

import redis.asyncio as aioredis

from app.config import settings
from app.core.logging import logger

redis_client: Optional[aioredis.Redis] = None

# 释放锁的原子脚本：只有持有人才能删锁
_RELEASE_LOCK_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
else
    return 0
end
"""


async def init_redis() -> None:
    """应用启动时调用；未配置 REDIS_URL 时不建立连接"""
    global redis_client
    if not settings.REDIS_URL:
        logger.warning(
            "未配置 REDIS_URL：限流/分布式锁/导入任务状态使用进程内存实现，"
            "仅支持单实例部署；集群部署必须配置 Redis"
        )
        return
    redis_client = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
    await redis_client.ping()
    parsed = urlsplit(settings.REDIS_URL)
    host = parsed.hostname or ""
    port = f":{parsed.port}" if parsed.port else ""
    auth = ":***@" if parsed.username else ""
    logger.info(f"Redis 连接成功 | {parsed.scheme}://{auth}{host}{port}{parsed.path}")


async def close_redis() -> None:
    global redis_client
    if redis_client is not None:
        await redis_client.aclose()
        redis_client = None


def is_cluster_mode() -> bool:
    return redis_client is not None


def get_redis() -> Optional[aioredis.Redis]:
    """获取当前 Redis 客户端（未配置/未初始化时为 None）。
    消费方必须在调用时获取，禁止模块顶层 from-import 绑定（init 在导入之后才执行）"""
    return redis_client


class DistributedLock:
    """
    分布式锁（SET NX EX + Lua 释放）
    - Redis 模式: 跨实例互斥，等待通过轮询实现
    - 内存模式: 进程内 asyncio.Lock，同 key 排队（与原实现语义一致）
    """

    _memory_locks: dict[str, asyncio.Lock] = {}

    def __init__(
        self,
        key: str,
        ttl: int = 60,
        poll_interval: float = 0.2,
        max_wait: Optional[float] = None,
    ):
        self.key = f"lock:{key}"
        self.ttl = ttl
        self.poll_interval = poll_interval
        self.max_wait = max_wait
        self._token: Optional[str] = None

    @classmethod
    def _memory_lock(cls, key: str) -> asyncio.Lock:
        return cls._memory_locks.setdefault(key, asyncio.Lock())

    async def acquire(self) -> None:
        if redis_client is None:
            await self._memory_lock(self.key).acquire()
            return

        deadline = time.monotonic() + self.max_wait if self.max_wait else None
        while True:
            token = uuid.uuid4().hex
            if await redis_client.set(self.key, token, nx=True, ex=self.ttl):
                self._token = token
                return
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError(f"获取锁超时: {self.key}")
            await asyncio.sleep(self.poll_interval)

    async def release(self) -> None:
        if redis_client is None:
            self._memory_lock(self.key).release()
            return
        if self._token is not None:
            await redis_client.eval(
                _RELEASE_LOCK_LUA, 1, self.key, self._token
            )
            self._token = None

    async def __aenter__(self) -> "DistributedLock":
        await self.acquire()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.release()


async def try_acquire_lock(key: str, ttl: int) -> Optional[str]:
    """
    尝试获取锁（不等待），成功返回 token，失败返回 None
    用于选主场景；用 release_lock(token) 释放
    """
    if redis_client is None:
        # 内存模式：视为恒定单实例，直接持有
        lock = DistributedLock._memory_lock(f"lock:{key}")
        if lock.locked():
            return None
        await lock.acquire()
        return "memory"

    token = uuid.uuid4().hex
    if await redis_client.set(f"lock:{key}", token, nx=True, ex=ttl):
        return token
    return None


async def release_lock(key: str, token: str) -> None:
    if redis_client is None:
        DistributedLock._memory_lock(f"lock:{key}").release()
        return
    await redis_client.eval(_RELEASE_LOCK_LUA, 1, f"lock:{key}", token)

"""
租户鉴权模块
- Token 生成与验证
- 请求级租户身份解析
- 权限隔离中间件
"""

import hashlib
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.redis import get_redis
from app.database import get_db
from app.models import Tenant, TenantStatus

# Bearer Token 提取器
bearer_scheme = HTTPBearer(auto_error=False)


def generate_tenant_id() -> str:
    """生成租户唯一ID"""
    return f"tnt_{uuid.uuid4().hex[:16]}"


def generate_api_key() -> str:
    """生成租户 API 密钥"""
    return f"sk_{''.join(secrets.token_hex(16))}"


def hash_token(token: str) -> str:
    """Token 哈希存储（不存明文）"""
    return hashlib.sha256(token.encode()).hexdigest()


def generate_access_token(tenant: Tenant) -> str:
    payload = {
        "tenant_id": tenant.tenant_id,
        "credential_version": tenant.credential_version,
        "token_type": "access",
        "iat": datetime.now(timezone.utc),
        "exp": datetime.now(timezone.utc) + timedelta(hours=settings.JWT_EXPIRE_HOURS),
    }
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def verify_access_token(token: str) -> Optional[dict]:
    """验证 JWT 并返回 payload"""
    try:
        payload = jwt.decode(
            token,
            settings.JWT_SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM],
        )
        return payload
    except jwt.ExpiredSignatureError:
        return None
    except jwt.InvalidTokenError:
        return None


# 租户级 QPS 限流（内存模式兜底）：tenant_id -> 最近 1 秒窗口内的请求时间戳（monotonic）
_tenant_qps_buckets: dict[str, list[float]] = {}


def _qps_rejected(tenant: Tenant) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=f"请求过于频繁，租户限流 {tenant.qps_limit} QPS",
        headers={"Retry-After": "1"},
    )


async def _enforce_tenant_qps(tenant: Tenant) -> None:
    limit = tenant.qps_limit
    if limit is None or limit <= 0:
        return

    # Redis 模式: ZSET 滑动窗口（跨实例全局限流）
    r = get_redis()
    if r is not None:
        key = f"qps:{tenant.tenant_id}"
        now = time.time()
        member = f"{now:.6f}:{uuid.uuid4().hex[:8]}"
        async with r.pipeline(transaction=True) as pipe:
            pipe.zremrangebyscore(key, "-inf", now - 1.0)
            pipe.zadd(key, {member: now})
            pipe.zcard(key)
            pipe.expire(key, 2)
            results = await pipe.execute()
        if results[2] > limit:
            raise _qps_rejected(tenant)
        return

    # 内存路径（原逻辑）
    now = time.monotonic()
    hits = [t for t in _tenant_qps_buckets.get(tenant.tenant_id, []) if now - t < 1.0]
    if len(hits) >= limit:
        raise _qps_rejected(tenant)
    hits.append(now)
    _tenant_qps_buckets[tenant.tenant_id] = hits


async def get_current_tenant(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
    db: AsyncSession = Depends(get_db),
) -> Tenant:
    """
    核心依赖：从请求中解析租户身份
    支持两种认证方式：
    1. API Key 直接认证（推荐）：Bearer sk_xxxx
    2. JWT Token 认证（兼容）：Bearer eyJxxxx
    解析成功后按租户 qps_limit 执行限流
    """
    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="缺少认证凭证，请在 Authorization 头中提供 Bearer Token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token = credentials.credentials

    if token.startswith("sk_"):
        result = await db.execute(
            select(Tenant).where(Tenant.api_key_hash == hash_token(token))
        )
        tenant = result.scalar_one_or_none()
    else:
        payload = verify_access_token(token)
        if payload is None or payload.get("token_type") != "access":
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token 无效或已过期",
                headers={"WWW-Authenticate": "Bearer"},
            )
        tenant_id = payload.get("tenant_id")
        version = payload.get("credential_version")
        if not tenant_id or not isinstance(version, int):
            raise HTTPException(status_code=401, detail="Token 内容已失效")
        result = await db.execute(select(Tenant).where(Tenant.tenant_id == tenant_id))
        tenant = result.scalar_one_or_none()
        if tenant is None or tenant.credential_version != version:
            raise HTTPException(status_code=401, detail="登录已失效，请重新登录")

    if tenant is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="凭证无效",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if tenant.status != TenantStatus.ACTIVE:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"租户账户状态异常: {tenant.status.value}，请联系管理员",
        )

    await _enforce_tenant_qps(tenant)
    return tenant


class TenantContext:
    """
    租户上下文工具类
    提供租户级别的路径隔离、配额检查等工具方法
    """

    @staticmethod
    def get_tenant_storage_path(tenant_id: str) -> "Path":
        """获取租户专属存储目录"""
        from pathlib import Path
        path = settings.storage_path / tenant_id / "models"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @staticmethod
    def get_tenant_container_prefix(tenant_id: str) -> str:
        """获取租户容器命名前缀"""
        return f"tnt_{tenant_id}"

    @staticmethod
    def get_tenant_network_name(tenant_id: str) -> str:
        """获取租户专属 Docker 网络名"""
        return f"net_{tenant_id}"

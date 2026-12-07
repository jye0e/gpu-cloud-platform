"""
资源管控服务
- GPU 资源监控
- 存储配额管理
- 闲置服务休眠
- QPS 限流
"""

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.logging import logger
from app.models import DeployedService, Node, NodeStatus, ServiceStatus, Tenant
from app.services.docker_service import (
    get_gpu_info,
    stop_service,
    get_container_status,
)


async def get_tenant_resource_usage(tenant: Tenant) -> dict:
    """获取租户资源使用概况"""
    from app.services.upload_service import get_tenant_storage_usage

    storage_bytes = await get_tenant_storage_usage(tenant.tenant_id)

    # 计算租户可用 GPU 显存总量（未分配设备则统计全部 GPU）
    gpu_info = await asyncio.to_thread(get_gpu_info)
    assigned_ids = [
        x.strip() for x in (tenant.gpu_device_ids or "").split(",") if x.strip()
    ]
    target_gpus = (
        {k: v for k, v in gpu_info.items() if k in assigned_ids}
        if assigned_ids
        else gpu_info
    )
    total_memory_mb = sum(v["total_mb"] for v in target_gpus.values())

    # 查询运行中的服务数
    return {
        "tenant_id": tenant.tenant_id,
        "tenant_name": tenant.name,
        "storage": {
            "used_bytes": storage_bytes,
            "used_gb": round(storage_bytes / (1024**3), 2),
            "quota_gb": tenant.storage_quota_gb,
            "usage_percent": round(storage_bytes / (tenant.storage_quota_gb * 1024**3) * 100, 1),
        },
        "gpu_config": {
            "total_memory_gb": round(total_memory_mb / 1024, 1),
            "gpu_memory_util_limit": tenant.gpu_memory_util,
            "max_model_len": tenant.max_model_len,
            "assigned_gpu_ids": tenant.gpu_device_ids,
        },
        "qps_limit": tenant.qps_limit,
    }


async def get_gpu_resource_overview() -> dict:
    """获取 GPU 资源概况：集群模式聚合各节点心跳快照，单机模式读本机"""
    from app.services import node_service

    cluster_nodes: list[Node] = []
    try:
        from app.database import async_session_factory
        async with async_session_factory() as db:
            if await node_service.cluster_mode_enabled(db):
                result = await db.execute(select(Node).order_by(Node.id))
                cluster_nodes = list(result.scalars().all())
    except Exception as e:
        logger.warning(f"读取节点 GPU 快照失败，回退本机模式: {e}")

    if cluster_nodes:
        gpus = []
        for node in cluster_nodes:
            for gpu_id, info in (node.gpu_json or {}).items():
                available = info["free_mb"] - settings.GPU_MEMORY_RESERVE_MB
                gpus.append({
                    "node": node.name,
                    "node_status": node.status.value if hasattr(node.status, "value") else str(node.status),
                    "gpu_id": gpu_id,
                    "name": info["name"],
                    "total_mb": info["total_mb"],
                    "used_mb": info["used_mb"],
                    "free_mb": info["free_mb"],
                    "available_mb": max(available, 0),
                    "usage_percent": round(info["used_mb"] / info["total_mb"] * 100, 1)
                    if info["total_mb"] else 0,
                })
        return {
            "mode": "cluster",
            "total_gpus": len(gpus),
            "nodes": [
                {
                    "name": n.name,
                    "ip": n.ip,
                    "status": n.status.value if hasattr(n.status, "value") else str(n.status),
                    "last_heartbeat": n.last_heartbeat.isoformat() if n.last_heartbeat else None,
                    "gpu_count": len(n.gpu_json or {}),
                }
                for n in cluster_nodes
            ],
            "gpus": gpus,
            "reserved_mb": settings.GPU_MEMORY_RESERVE_MB,
        }

    gpu_info = await asyncio.to_thread(get_gpu_info)

    overview = {
        "mode": "standalone",
        "total_gpus": len(gpu_info),
        "gpus": [],
        "reserved_mb": settings.GPU_MEMORY_RESERVE_MB,
    }

    for gpu_id, info in gpu_info.items():
        available = info["free_mb"] - settings.GPU_MEMORY_RESERVE_MB
        overview["gpus"].append({
            "gpu_id": gpu_id,
            "name": info["name"],
            "total_mb": info["total_mb"],
            "used_mb": info["used_mb"],
            "free_mb": info["free_mb"],
            "available_mb": max(available, 0),
            "usage_percent": round(info["used_mb"] / info["total_mb"] * 100, 1),
        })

    return overview


async def check_idle_services(db: AsyncSession) -> list[DeployedService]:
    """
    检查闲置服务
    超过 IDLE_TIMEOUT_MINUTES 未活跃的服务将被标记为休眠候选
    """
    threshold = datetime.now(timezone.utc) - timedelta(
        minutes=settings.IDLE_TIMEOUT_MINUTES
    )

    result = await db.execute(
        select(DeployedService).where(
            DeployedService.status == ServiceStatus.RUNNING,
            DeployedService.last_active_at < threshold,
        )
    )
    idle_services = result.scalars().all()

    if idle_services:
        logger.info(
            f"发现 {len(idle_services)} 个闲置服务（超过 "
            f"{settings.IDLE_TIMEOUT_MINUTES} 分钟未活跃）"
        )

    return idle_services


async def sleep_idle_services(db: AsyncSession):
    """
    将闲置服务休眠（停止容器，保留配置）
    可由定时任务调用
    """
    idle_services = await check_idle_services(db)

    for service in idle_services:
        try:
            logger.info(
                f"自动休眠闲置服务 | service={service.service_name} "
                f"last_active={service.last_active_at}"
            )
            await stop_service(service)
            service.status = ServiceStatus.SLEEPING
            await db.flush()
        except Exception as e:
            logger.error(
                f"休眠服务失败 | service={service.service_name} error={e}"
            )


_last_activity_update: dict[int, float] = {}


async def update_service_activity(db: AsyncSession, service_id: int):
    import time

    now = time.monotonic()
    if now - _last_activity_update.get(service_id, 0) < 60:
        return
    _last_activity_update[service_id] = now
    await db.execute(
        update(DeployedService)
        .where(DeployedService.id == service_id)
        .values(last_active_at=datetime.now(timezone.utc))
    )
    await db.commit()


async def check_tenant_can_deploy(
    db: AsyncSession,
    tenant: Tenant,
) -> bool:
    """
    检查租户是否可以部署新服务
    - 最大并发服务数限制（上限由管理员按租户配置）
    - 存储配额在上传 init 时校验，部署不占存储，此处不检查
    """
    result = await db.execute(
        select(DeployedService).where(
            DeployedService.tenant_id == tenant.id,
            DeployedService.status.in_([
                ServiceStatus.RUNNING,
                ServiceStatus.DEPLOYING,
                ServiceStatus.PENDING,
            ]),
        )
    )
    active_count = len(result.scalars().all())
    max_services = tenant.max_concurrent_services or 5

    if active_count >= max_services:
        raise ValueError(
            f"已达到最大并发服务数限制（{max_services}），当前运行中: {active_count}"
        )

    return True

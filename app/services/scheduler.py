"""
集群调度器
- 显存账本 best-fit：候选节点过滤 → 每卡账本占用 → 选节点选卡
- 事务内 FOR UPDATE 锁租户/节点行，串行化并发部署，避免超卖
- 节点创建失败释放账本换下一候选节点重试（≤3 次）
"""

import asyncio
import os
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.logging import logger
from app.models import DeployedService, Node, NodeStatus, ServiceStatus, Tenant, TenantModel, utcnow
from app.core.tenant_locks import tenant_operation_lock
from app.services.docker_service import estimate_model_size_mb
from app.services.engine_registry import (
    get_engine_config,
    build_engine_command,
    get_health_check_path,
)
from app.services import node_service


MAX_NODE_RETRIES = 3


def _heartbeat_fresh_deadline() -> datetime:
    return utcnow() - timedelta(seconds=settings.HEARTBEAT_INTERVAL * 3)


async def _list_candidate_nodes(db: AsyncSession) -> list[Node]:
    """在线且心跳新鲜的节点（有 GPU 快照）"""
    result = await db.execute(
        select(Node)
        .where(
            Node.status == NodeStatus.ONLINE,
            Node.last_heartbeat >= _heartbeat_fresh_deadline(),
        )
        .order_by(Node.id)
    )
    return [n for n in result.scalars().all() if n.gpu_json]


async def _node_ledger(db: AsyncSession, node: Node) -> dict[str, float]:
    """
    该节点每张卡的账本占用（MB）
    账本口径：节点上 PENDING/DEPLOYING/RUNNING 服务按 gpu_device_id 均摊模型权重需求
    （权重无法估算的服务按 gpu_memory_utilization × 卡容量 记账）
    """
    result = await db.execute(
        select(DeployedService, TenantModel)
        .join(TenantModel, DeployedService.model_id == TenantModel.id)
        .where(
            DeployedService.node_id == node.id,
            DeployedService.status.in_([
                ServiceStatus.PENDING,
                ServiceStatus.DEPLOYING,
                ServiceStatus.RUNNING,
            ]),
            DeployedService.gpu_device_id.isnot(None),
        )
    )
    ledger: dict[str, float] = {}
    counts: dict[str, int] = {}
    gpu_json = node.gpu_json or {}
    for svc, model in result.all():
        gpu_ids = [g.strip() for g in (svc.gpu_device_id or "").split(",") if g.strip()]
        if not gpu_ids:
            continue
        size_mb = await asyncio.to_thread(estimate_model_size_mb, model.model_path)
        if size_mb > 0:
            per_gpu = size_mb * 1.1 / len(gpu_ids)
        else:
            total = gpu_json.get(gpu_ids[0], {}).get("total_mb", 0)
            util = (svc.deploy_params or {}).get("gpu_memory_utilization", 0.4)
            per_gpu = total * util
        for gid in gpu_ids:
            ledger[gid] = ledger.get(gid, 0.0) + per_gpu
            counts[gid] = counts.get(gid, 0) + 1
    return ledger, counts


def _select_gpus_on_node(
    node: Node,
    ledger: dict[str, float],
    need_total_mb: float,
    gpu_memory_util: float,
    bound_ids: list[str],
    min_gpus: int,
    service_counts: dict[str, int] | None = None,
) -> list[str] | None:
    """
    在单节点上选卡（与本地 select_gpus_for_tenant 同口径）：
    每卡可用 = (free_mb - RESERVE) × util - 账本占用；取最少卡数装下需求
    binpack 按可用升序（填满已占用卡），spread 按可用降序（摊开到空闲卡）
    返回 None 表示该节点放不下
    """
    usable = {}
    service_counts = service_counts or {}
    for gid, info in (node.gpu_json or {}).items():
        if service_counts.get(gid, 0) >= settings.MAX_TENANTS_PER_GPU:
            continue
        if bound_ids and gid not in bound_ids:
            continue
        avail = (info["free_mb"] - settings.GPU_MEMORY_RESERVE_MB) * gpu_memory_util - ledger.get(gid, 0.0)
        if avail > 0:
            usable[gid] = avail
    if not usable:
        return None

    reverse = settings.SCHEDULING_STRATEGY != "binpack"
    ranked = sorted(usable.items(), key=lambda x: x[1], reverse=reverse)
    start = max(1, min_gpus)
    if start > len(ranked):
        return None
    for n in range(start, len(ranked) + 1):
        # 权重均分：前 n 张中最小可用 × n 覆盖总需求即可
        if min(avail for _, avail in ranked[:n]) * n >= need_total_mb:
            return [gid for gid, _ in ranked[:n]]
    return None


async def schedule_and_deploy(
    db: AsyncSession,
    tenant: Tenant,
    service: DeployedService,
    model_path: str,
    deploy_params: dict,
    engine_type: str = "vllm",
    custom_image=None,
    custom_entrypoint=None,
) -> DeployedService:
    """集群调度部署入口（docker_service.deploy_service 的集群分支）"""
    logger.info(
        f"集群调度部署 | tenant={tenant.tenant_id} service={service.service_name} "
        f"engine={engine_type} model_path={model_path}"
    )

    engine_config = get_engine_config(engine_type, custom_image)
    model_path = os.path.abspath(model_path)
    model_size_mb = await asyncio.to_thread(estimate_model_size_mb, model_path)
    gpu_memory_util = deploy_params.get("gpu_memory_utilization", 0.4)
    user_tp = int(deploy_params.get("tensor_parallel_size", 1))
    need_total_mb = model_size_mb * 1.1 if model_size_mb > 0 else 0.0
    bound_ids = [g.strip() for g in (tenant.gpu_device_ids or "").split(",") if g.strip()]
    container_name = f"{tenant.tenant_id}_svc_{service.id}"

    candidates = await _list_candidate_nodes(db)
    if not candidates:
        service.status = ServiceStatus.ERROR
        service.error_message = "没有在线的计算节点（节点心跳超时或尚未注册）"
        await db.commit()
        raise RuntimeError(service.error_message)

    ranked_candidates = []
    for node in candidates:
        ledger, counts = await _node_ledger(db, node)
        gpu_ids = _select_gpus_on_node(
            node, ledger, need_total_mb, gpu_memory_util, bound_ids, user_tp, counts
        )
        if gpu_ids is None:
            continue
        gpu_json = node.gpu_json or {}
        waste = sum(
            (gpu_json[g]["free_mb"] - settings.GPU_MEMORY_RESERVE_MB) * gpu_memory_util - ledger.get(g, 0.0)
            for g in gpu_ids
        ) - need_total_mb
        ranked_candidates.append((waste, node, gpu_ids))
    ranked_candidates.sort(key=lambda x: x[0])

    failures = []
    for waste, node, gpu_ids in ranked_candidates[:MAX_NODE_RETRIES]:
        async with tenant_operation_lock(tenant.tenant_id, "deploy", ttl=360):
            await db.execute(select(Node.id).where(Node.id == node.id).with_for_update())
            ledger, counts = await _node_ledger(db, node)
            gpu_ids = _select_gpus_on_node(
                node, ledger, need_total_mb, gpu_memory_util, bound_ids, user_tp, counts
            )
            if gpu_ids is None:
                failures.append(f"{node.name}: 账本复核后显存不足")
                continue

            service.status = ServiceStatus.DEPLOYING
            service.node_id = node.id
            service.node_ip = node.ip
            service.gpu_device_id = ",".join(gpu_ids)
            service.container_name = container_name
            await db.commit()

        params = {**deploy_params, "tensor_parallel_size": len(gpu_ids)}
        engine_cmd = build_engine_command(
            engine_type=engine_type,
            model_path=model_path,
            deploy_params=params,
            engine_config=engine_config,
            custom_entrypoint=custom_entrypoint,
        )
        environment = dict(engine_config.extra_env)
        if engine_type == "vllm":
            environment["VLLM_MEMORY_PROFILER_ESTIMATE_CUDAGRAPHS"] = "0"

        payload = {
            "container_name": container_name,
            "engine_type": engine_type,
            "image": engine_config.docker_image,
            "command": engine_cmd,
            "model_path": model_path,
            "gpu_ids": gpu_ids,
            "model_size_mb": model_size_mb,
            "environment": environment,
            "mem_limit_gb": params.get("memory_limit_gb", 16),
            "cpu_limit": params.get("cpu_limit", 4.0),
            "health_check_path": get_health_check_path(engine_type, engine_config),
            "labels": {
                "gpu-cloud.managed": "true",
                "gpu-cloud.tenant-id": tenant.tenant_id,
                "gpu-cloud.service-id": str(service.id),
            },
        }
        logger.info(
            f"调度选中节点 | node={node.name} gpu={gpu_ids} "
            f"need={need_total_mb:.0f}MB ledger={ {k: round(v) for k, v in ledger.items()} }"
        )

        try:
            result = await node_service.deploy_on_node(node.ip, node.agent_port, payload)
        except Exception as e:
            logger.error(
                f"节点部署失败，释放账本换节点重试 | node={node.name} "
                f"service={service.service_name} error={e}"
            )
            failures.append(f"{node.name}: {e}")
            await db.rollback()
            persisted = await db.get(DeployedService, service.id)
            if persisted is not None:
                persisted.node_id = None
                persisted.node_ip = None
                persisted.gpu_device_id = None
                persisted.container_name = None
                await db.commit()
            service = persisted
            if service is None:
                raise RuntimeError("部署服务记录在重试期间消失") from e
            continue

        service.container_id = result["container_id"]
        service.vllm_port = result["port"]
        service.service_port = result["port"]
        service.status = ServiceStatus.RUNNING
        service.error_message = None
        await db.commit()
        logger.info(
            f"集群部署成功 | tenant={tenant.tenant_id} service={service.service_name} "
            f"node={node.name} gpu={','.join(gpu_ids)} port={result['port']}"
        )
        return service

    detail = "；".join(failures) or "无可用候选节点"
    service.status = ServiceStatus.ERROR
    service.error_message = f"所有候选节点部署失败：{detail}"
    await db.commit()
    raise RuntimeError(f"集群部署失败：{detail}")

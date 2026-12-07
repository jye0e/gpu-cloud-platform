"""
管理端路由
- 创建租户
- 查看租户列表
- 查看整机资源
- 管理租户状态

注意：管理端接口使用独立的 admin token 鉴权，与租户 token 隔离
"""

import secrets
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Header, Request, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.auth import (
    generate_tenant_id,
    generate_api_key,
    hash_token,
)
from app.core.logging import logger, log_audit
from app.database import get_db
from app.models import (
    DeployedService,
    ImportStatus,
    ImportTask,
    Node,
    ServiceStatus,
    Tenant,
    TenantStatus,
    UploadStatus,
    UploadTask,
)
from app.api.schemas import (
    CreateTenantRequest,
    CreateTenantResponse,
    TenantInfoResponse,
    UpdateTenantQuotaRequest,
    RotateApiKeyResponse,
)
from app.services.resource_service import get_gpu_resource_overview

router = APIRouter(prefix="/admin", tags=["管理端"])

async def verify_admin_token(
    x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token"),
):
    if not settings.ADMIN_TOKEN or not x_admin_token or not secrets.compare_digest(
        x_admin_token, settings.ADMIN_TOKEN
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="管理端 Token 无效",
        )
    return True


@router.post(
    "/tenants",
    response_model=CreateTenantResponse,
    summary="创建租户",
    description="创建新租户，分配专属 Token、API Key 和资源配额",
)
async def create_tenant(
    req: CreateTenantRequest,
    _auth: bool = Depends(verify_admin_token),
    db: AsyncSession = Depends(get_db),
):
    # 生成租户凭证
    tenant_id = generate_tenant_id()
    api_key = generate_api_key()

    tenant = Tenant(
        tenant_id=tenant_id,
        name=req.name,
        token_hash="",
        api_key_hash=hash_token(api_key),
        status=TenantStatus.ACTIVE,
        gpu_memory_util=req.gpu_memory_util,
        max_model_len=req.max_model_len,
        storage_quota_gb=req.storage_quota_gb,
        qps_limit=req.qps_limit,
        max_concurrent_services=req.max_concurrent_services,
        gpu_device_ids=req.gpu_device_ids,
    )
    db.add(tenant)
    await db.flush()

    logger.info(f"创建租户 | tenant_id={tenant_id} name={req.name}")

    await log_audit(db, None, "admin.tenant.create", tenant_id, {"name": req.name})
    return CreateTenantResponse(
        tenant_id=tenant_id,
        name=req.name,
        api_key=api_key,
        status=TenantStatus.ACTIVE.value,
    )


@router.get(
    "/tenants",
    response_model=list[TenantInfoResponse],
    summary="查看所有租户",
)
async def list_tenants(
    include_deleted: bool = False,
    _auth: bool = Depends(verify_admin_token),
    db: AsyncSession = Depends(get_db),
):
    query = select(Tenant).order_by(Tenant.created_at.desc())
    if not include_deleted:
        query = query.where(Tenant.status != TenantStatus.DELETED)
    result = await db.execute(query)
    tenants = result.scalars().all()

    return [
        TenantInfoResponse(
            tenant_id=t.tenant_id,
            name=t.name,
            status=t.status.value if hasattr(t.status, 'value') else str(t.status),
            gpu_memory_util=t.gpu_memory_util,
            max_model_len=t.max_model_len,
            storage_quota_gb=t.storage_quota_gb,
            qps_limit=t.qps_limit,
            max_concurrent_services=t.max_concurrent_services,
            gpu_device_ids=t.gpu_device_ids,
            created_at=t.created_at.isoformat(),
        )
        for t in tenants
    ]


@router.get(
    "/tenants/{tenant_id}",
    response_model=TenantInfoResponse,
    summary="查看租户详情",
)
async def get_tenant(
    tenant_id: str,
    _auth: bool = Depends(verify_admin_token),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Tenant).where(Tenant.tenant_id == tenant_id)
    )
    tenant = result.scalar_one_or_none()
    if not tenant:
        raise HTTPException(status_code=404, detail="租户不存在")

    return TenantInfoResponse(
        tenant_id=tenant.tenant_id,
        name=tenant.name,
        status=tenant.status.value if hasattr(tenant.status, 'value') else str(tenant.status),
        gpu_memory_util=tenant.gpu_memory_util,
        max_model_len=tenant.max_model_len,
        storage_quota_gb=tenant.storage_quota_gb,
        qps_limit=tenant.qps_limit,
        max_concurrent_services=tenant.max_concurrent_services,
        gpu_device_ids=tenant.gpu_device_ids,
        created_at=tenant.created_at.isoformat(),
    )


@router.post(
    "/tenants/{tenant_id}/rotate-key",
    response_model=RotateApiKeyResponse,
    summary="轮换租户 API Key",
    description="旧 API Key 与已签发 JWT 立即失效；新 Key 仅在本次响应中出现，数据库只保存哈希。",
)
async def rotate_tenant_api_key(
    tenant_id: str,
    _auth: bool = Depends(verify_admin_token),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(Tenant).where(Tenant.tenant_id == tenant_id))
    tenant = result.scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=404, detail="租户不存在")

    api_key = generate_api_key()
    tenant.api_key_hash = hash_token(api_key)
    tenant.credential_version += 1
    await db.flush()
    await log_audit(db, None, "admin.tenant.rotate_key", tenant_id)
    return RotateApiKeyResponse(tenant_id=tenant_id, api_key=api_key)


@router.patch(
    "/tenants/{tenant_id}/status",
    summary="修改租户状态",
)
async def update_tenant_status(
    tenant_id: str,
    new_status: str,
    _auth: bool = Depends(verify_admin_token),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Tenant).where(Tenant.tenant_id == tenant_id)
    )
    tenant = result.scalar_one_or_none()
    if not tenant:
        raise HTTPException(status_code=404, detail="租户不存在")

    try:
        tenant.status = TenantStatus(new_status)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=f"无效状态: {new_status}，可选: active/suspended/deleted",
        )

    # 删除前置校验：存在容器或进行中任务时拒绝，避免留下无人可操作的孤儿资源
    if tenant.status == TenantStatus.DELETED:
        svc_result = await db.execute(
            select(func.count()).select_from(DeployedService).where(
                DeployedService.tenant_id == tenant.id,
                DeployedService.status.in_([
                    ServiceStatus.PENDING,
                    ServiceStatus.DEPLOYING,
                    ServiceStatus.RUNNING,
                    ServiceStatus.SLEEPING,
                ]),
            )
        )
        svc_count = svc_result.scalar() or 0
        upload_result = await db.execute(
            select(func.count()).select_from(UploadTask).where(
                UploadTask.tenant_id == tenant.id,
                UploadTask.status == UploadStatus.UPLOADING,
            )
        )
        upload_count = upload_result.scalar() or 0
        import_result = await db.execute(
            select(func.count()).select_from(ImportTask).where(
                ImportTask.tenant_id == tenant.id,
                ImportTask.status.in_([ImportStatus.PENDING, ImportStatus.DOWNLOADING]),
            )
        )
        import_count = import_result.scalar() or 0
        if svc_count or upload_count or import_count:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"租户仍有未清理资源：{svc_count} 个服务记录、"
                    f"{upload_count} 个进行中上传、{import_count} 个进行中导入。"
                    "请先让租户删除服务并等待任务结束（或先置为暂停），再执行删除"
                ),
            )

    await db.flush()
    logger.info(f"租户状态更新 | tenant_id={tenant_id} status={new_status}")

    return {"message": f"租户状态已更新为 {new_status}"}


@router.patch(
    "/tenants/{tenant_id}/quota",
    summary="更新租户资源配额",
    description="更新租户的GPU显存利用率、存储配额、QPS限制等资源配置",
)
async def update_tenant_quota(
    tenant_id: str,
    req: UpdateTenantQuotaRequest,
    _auth: bool = Depends(verify_admin_token),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Tenant).where(Tenant.tenant_id == tenant_id)
    )
    tenant = result.scalar_one_or_none()
    if not tenant:
        raise HTTPException(status_code=404, detail="租户不存在")

    # 只更新传入的字段
    if req.gpu_memory_util is not None:
        tenant.gpu_memory_util = req.gpu_memory_util
    if req.max_model_len is not None:
        tenant.max_model_len = req.max_model_len
    if req.storage_quota_gb is not None:
        tenant.storage_quota_gb = req.storage_quota_gb
    if req.qps_limit is not None:
        tenant.qps_limit = req.qps_limit
    if req.max_concurrent_services is not None:
        tenant.max_concurrent_services = req.max_concurrent_services
    if req.gpu_device_ids is not None:
        tenant.gpu_device_ids = req.gpu_device_ids if req.gpu_device_ids else None

    await db.flush()
    logger.info(f"租户资源配额更新 | tenant_id={tenant_id}")

    return {"message": "租户资源配额已更新"}


@router.get(
    "/gpu/overview",
    summary="查看 GPU 资源",
    description="集群模式返回所有节点聚合的 GPU 显存快照，单机模式返回本机 GPU",
)
async def get_gpu_overview(
    _auth: bool = Depends(verify_admin_token),
):
    return await get_gpu_resource_overview()


@router.get(
    "/nodes",
    summary="查看集群节点列表",
    description="列出所有已注册计算节点及其状态、GPU 概况、最后心跳时间",
)
async def list_nodes(
    _auth: bool = Depends(verify_admin_token),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(Node).order_by(Node.created_at.desc()))
    nodes = result.scalars().all()

    return {
        "nodes": [
            {
                "node_id": n.id,
                "name": n.name,
                "ip": n.ip,
                "agent_port": n.agent_port,
                "status": n.status.value if hasattr(n.status, "value") else str(n.status),
                "gpu_count": len(n.gpu_json or {}),
                "gpu_total_free_mb": sum(
                    g.get("free_mb", 0) for g in (n.gpu_json or {}).values()
                ),
                "container_count": len(n.container_json or []),
                "last_heartbeat": n.last_heartbeat.isoformat() if n.last_heartbeat else None,
                "created_at": n.created_at.isoformat(),
            }
            for n in nodes
        ],
        "total": len(nodes),
    }


@router.delete(
    "/nodes/{node_id}",
    summary="移除节点",
    description="从集群中移除节点记录。节点上存在任何部署服务（含已停止/异常）时拒绝移除，需先删除相关服务。",
)
async def remove_node(
    node_id: int,
    _auth: bool = Depends(verify_admin_token),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(Node).where(Node.id == node_id))
    node = result.scalar_one_or_none()
    if node is None:
        raise HTTPException(status_code=404, detail="节点不存在")

    # 有服务引用时 FK 会拒绝删除；即使允许级联也会让历史服务失去节点上下文，故显式拦截
    ref = await db.execute(
        select(func.count()).select_from(DeployedService).where(
            DeployedService.node_id == node_id
        )
    )
    if (ref.scalar() or 0) > 0:
        raise HTTPException(
            status_code=409,
            detail=f"节点 {node.name} 上存在部署服务记录，请先在服务列表删除相关服务",
        )

    await db.delete(node)
    logger.info(f"节点已移除 | node={node.name} ip={node.ip}")
    return {"message": f"节点 {node.name} 已移除"}

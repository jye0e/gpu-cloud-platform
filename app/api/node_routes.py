"""
节点内部路由（/internal，X-Internal-Token 鉴权）
- 控制面侧: POST /internal/nodes/heartbeat   接收节点心跳并 upsert
- 节点侧:   POST /internal/containers         创建并启动推理容器（含显存二次校验）
            DELETE /internal/containers/{name}          停止（可选删除）容器
            POST   /internal/containers/{name}/start    启动已停止的容器
            GET    /internal/containers/{name}/status   容器实时状态
            GET    /internal/containers/{name}/logs     容器日志
            GET    /internal/gpus                       GPU 显存快照

所有实例（control/node 同镜像）都注册本路由；节点只回连控制面的心跳地址，
内部容器 API 仅由控制面调用。
"""

import asyncio
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.logging import logger
from app.core.paths import (
    UnsafePathError,
    validate_model_path,
    validate_platform_container_name,
)
from app.database import get_db
from app.services import node_service
from app.services.docker_service import (
    NodeGpuShortageError,
    get_docker_client,
    get_gpu_info,
    node_local_deploy,
)
from docker.errors import NotFound

router = APIRouter(prefix="/internal", tags=["节点内部接口"], include_in_schema=False)


async def verify_token(x_internal_token: Optional[str] = Header(None)):
    if not node_service.verify_internal_token(x_internal_token):
        raise HTTPException(status_code=403, detail="内部接口鉴权失败")


@router.post("/nodes/heartbeat", summary="节点心跳上报")
async def receive_heartbeat(
    payload: dict,
    _auth: bool = Depends(verify_token),
    db: AsyncSession = Depends(get_db),
):
    for key in ("name", "ip", "agent_port"):
        if not payload.get(key):
            raise HTTPException(status_code=400, detail=f"心跳缺少字段: {key}")

    node = await node_service.upsert_heartbeat(db, payload)
    return {"ok": True, "node_id": node.id}


@router.post("/containers", summary="创建并启动推理容器")
async def create_container(
    payload: dict,
    _auth: bool = Depends(verify_token),
):
    for key in ("container_name", "image", "model_path", "gpu_ids"):
        if not payload.get(key):
            raise HTTPException(status_code=400, detail=f"缺少字段: {key}")
    try:
        validate_platform_container_name(payload["container_name"])
        validate_model_path(payload["model_path"], settings.STORAGE_ROOT)
        labels = payload.get("labels") or {}
        if (
            labels.get("gpu-cloud.managed") != "true"
            or not labels.get("gpu-cloud.tenant-id")
            or not labels.get("gpu-cloud.service-id")
        ):
            raise UnsafePathError("容器缺少平台所有权标签")
        if not isinstance(payload["gpu_ids"], list) or not 1 <= len(payload["gpu_ids"]) <= 8:
            raise UnsafePathError("GPU 列表无效")
    except UnsafePathError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        result = await node_local_deploy(payload)
    except NodeGpuShortageError as e:
        # 调度决策与实际创建之间显存被抢占，控制面据此换节点重试
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        logger.error(f"节点创建容器失败 | container={payload.get('container_name')} error={e}")
        raise HTTPException(status_code=500, detail=str(e))
    return result


async def _get_owned_container(name: str, db: AsyncSession | None = None):
    try:
        validate_platform_container_name(name)
    except UnsafePathError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        def _get() -> object:
            container = get_docker_client().containers.get(name)
            return container
        container = await asyncio.to_thread(_get)
        labels = container.attrs.get("Config", {}).get("Labels", {}) or {}
        owned = labels.get("gpu-cloud.managed") == "true"
        if not owned and db is not None:
            from sqlalchemy import select
            from app.models import DeployedService
            owned = await db.scalar(
                select(DeployedService.id).where(DeployedService.container_name == name)
            ) is not None
        if not owned:
            raise HTTPException(status_code=403, detail="容器不属于本平台")
        return container
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="容器不存在") from exc


@router.delete("/containers/{container_name}", summary="停止（可选删除）容器")
async def stop_container(
    container_name: str,
    remove: bool = False,
    _auth: bool = Depends(verify_token),
):
    await _get_owned_container(container_name)
    try:
        client = get_docker_client()
        container = await asyncio.to_thread(client.containers.get, container_name)
    except NotFound:
        raise HTTPException(status_code=404, detail="容器不存在")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"停止容器失败: {e}")

    try:
        def _stop_remove() -> None:
            container.stop(timeout=10)
            if remove:
                container.remove()
        await asyncio.to_thread(_stop_remove)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"停止容器失败: {e}")
    return {"ok": True, "removed": remove}


@router.post("/containers/{container_name}/start", summary="启动已停止的容器")
async def start_container(
    container_name: str,
    _auth: bool = Depends(verify_token),
):
    await _get_owned_container(container_name)
    try:
        client = get_docker_client()
        container = await asyncio.to_thread(client.containers.get, container_name)
    except NotFound:
        raise HTTPException(status_code=404, detail="容器不存在")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"启动容器失败: {e}")

    try:
        await asyncio.to_thread(container.start)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"启动容器失败: {e}")
    return {"ok": True}


@router.get("/containers/{container_name}/status", summary="容器实时状态")
async def container_status(
    container_name: str,
    _auth: bool = Depends(verify_token),
):
    await _get_owned_container(container_name)
    try:
        def _inspect() -> dict:
            container = get_docker_client().containers.get(container_name)
            container.reload()
            return {
                "exists": True,
                "status": container.status,
                "name": container.name,
                "image": container.image.tags[0] if container.image.tags else "unknown",
            }
        return await asyncio.to_thread(_inspect)
    except NotFound:
        raise HTTPException(status_code=404, detail="容器不存在")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"查询容器状态失败: {e}")


@router.get("/containers/{container_name}/logs", summary="容器日志")
async def container_logs(
    container_name: str,
    tail: int = 100,
    _auth: bool = Depends(verify_token),
):
    await _get_owned_container(container_name)
    try:
        def _logs() -> str:
            container = get_docker_client().containers.get(container_name)
            return container.logs(tail=tail).decode("utf-8", errors="replace")
        logs = await asyncio.to_thread(_logs)
    except NotFound:
        raise HTTPException(status_code=404, detail="容器不存在")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"获取日志失败: {e}")
    return Response(content=logs, media_type="text/plain; charset=utf-8")


@router.get("/gpus", summary="本节点 GPU 显存快照")
async def node_gpus(_auth: bool = Depends(verify_token)):
    return await asyncio.to_thread(get_gpu_info)

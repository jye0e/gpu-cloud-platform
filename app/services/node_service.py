"""
集群节点服务
- 节点角色：采集本地 GPU/容器状态，定时心跳上报控制面
- 控制面：心跳 upsert 节点、心跳超时标记 unreachable、容器状态对账（只告警不自动处置）
- 控制面调用节点内部 API 的 HTTP client（X-Internal-Token 鉴权）
"""

import asyncio
import secrets
from datetime import timedelta
from typing import Optional

import httpx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.logging import logger
from app.models import DeployedService, Node, NodeStatus, ServiceStatus, utcnow


class ContainerNotFoundOnNodeError(RuntimeError):
    """节点上目标容器不存在"""


# ==================== 鉴权 ====================


def verify_internal_token(token: Optional[str]) -> bool:
    """节点内部接口鉴权：Token 未配置时拒绝所有请求（fail closed）"""
    return bool(settings.INTERNAL_API_TOKEN and token) and secrets.compare_digest(
        token, settings.INTERNAL_API_TOKEN
    )


def internal_headers() -> dict:
    return {"X-Internal-Token": settings.INTERNAL_API_TOKEN}


# ==================== 节点角色：心跳上报 ====================


def collect_local_state() -> dict:
    """采集本机 GPU 与容器状态（节点角色心跳内容）"""
    from app.services.docker_service import get_docker_client, get_gpu_info

    containers = []
    try:
        client = get_docker_client()
        for c in client.containers.list(all=True):
            containers.append({"name": c.name, "status": c.status})
    except Exception as e:
        logger.warning(f"采集容器状态失败: {e}")

    return {
        "name": settings.node_name,
        "ip": settings.NODE_IP,
        "agent_port": settings.NODE_AGENT_PORT,
        "gpus": get_gpu_info(),
        "containers": containers,
    }


async def heartbeat_loop():
    """节点角色后台任务：定时向控制面上报心跳"""
    logger.info(
        f"节点心跳已启动 | name={settings.node_name} ip={settings.NODE_IP} "
        f"control={settings.CONTROL_PLANE_URL} interval={settings.HEARTBEAT_INTERVAL}s"
    )
    while True:
        try:
            # nvidia-smi 与容器列表是同步阻塞，移出事件循环避免冻结心跳/限流
            payload = await asyncio.to_thread(collect_local_state)
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.post(
                    f"{settings.CONTROL_PLANE_URL}/internal/nodes/heartbeat",
                    json=payload,
                    headers=internal_headers(),
                )
            if resp.status_code >= 400:
                logger.warning(f"心跳上报被拒绝: HTTP {resp.status_code} {resp.text[:200]}")
        except Exception as e:
            logger.warning(f"心跳上报失败: {e}")
        await asyncio.sleep(settings.HEARTBEAT_INTERVAL)


# ==================== 控制面：心跳接收与对账 ====================


async def upsert_heartbeat(db: AsyncSession, payload: dict) -> Node:
    """心跳 upsert 节点行，并对账该节点上服务的容器状态"""
    result = await db.execute(select(Node).where(Node.name == payload["name"]))
    node = result.scalar_one_or_none()
    if node is None:
        node = Node(name=payload["name"])
        logger.info(f"新节点注册 | name={payload['name']} ip={payload['ip']}")

    # IP 变化（DHCP/迁移网络）时同步该节点所有服务的地址快照，否则推理请求仍打到旧 IP
    if node.id is not None and node.ip and node.ip != payload["ip"]:
        await db.execute(
            update(DeployedService)
            .where(DeployedService.node_id == node.id)
            .values(node_ip=payload["ip"])
        )
        logger.warning(
            f"节点 IP 变更 | node={node.name} {node.ip} -> {payload['ip']}，"
            f"已同步其服务的推理地址"
        )

    node.ip = payload["ip"]
    node.agent_port = payload["agent_port"]
    node.status = NodeStatus.ONLINE
    node.gpu_json = payload.get("gpus") or {}
    node.container_json = payload.get("containers") or []
    node.last_heartbeat = utcnow()
    db.add(node)
    await db.flush()

    await _reconcile_node_services(db, node)
    return node


async def _reconcile_node_services(db: AsyncSession, node: Node):
    """容器状态对账：数据库声称运行/休眠但节点上报不符的服务标记 ERROR（只告警不自动处置容器）"""
    result = await db.execute(
        select(DeployedService).where(
            DeployedService.node_id == node.id,
            DeployedService.status.in_([ServiceStatus.RUNNING, ServiceStatus.SLEEPING]),
        )
    )
    services = result.scalars().all()
    if not services:
        return

    reported = {c.get("name"): c.get("status") for c in (node.container_json or [])}
    for svc in services:
        status = reported.get(svc.container_name)
        if svc.status == ServiceStatus.RUNNING and status != "running":
            svc.status = ServiceStatus.ERROR
            svc.error_message = (
                f"节点 {node.name} 上报容器状态异常: "
                f"{status if status else '容器不存在'}，请查看服务日志"
            )
            logger.warning(
                f"节点心跳对账 | service={svc.service_name} node={node.name} "
                f"DB=running 上报={status or '不存在'}"
            )
        elif svc.status == ServiceStatus.SLEEPING and status is None:
            svc.status = ServiceStatus.ERROR
            svc.error_message = f"节点 {node.name} 上报休眠容器已被删除，需要重新部署"
            logger.warning(
                f"节点心跳对账 | service={svc.service_name} node={node.name} "
                f"DB=sleeping 上报=不存在"
            )


async def mark_stale_nodes(db: AsyncSession):
    """
    心跳超时的节点标记为 unreachable，并将其 active 服务标记 ERROR + 告警。
    不自动疏散重建（节点可能只是网络抖动，脑裂时误处置代价更高），恢复后需人工重新部署。
    """
    deadline = utcnow() - timedelta(seconds=settings.HEARTBEAT_INTERVAL * 3)
    result = await db.execute(
        select(Node).where(
            Node.status == NodeStatus.ONLINE,
            Node.last_heartbeat < deadline,
        )
    )
    stale = result.scalars().all()
    if not stale:
        return

    from app.services import alert_service

    for node in stale:
        node.status = NodeStatus.UNREACHABLE
        logger.warning(f"节点心跳超时，标记不可达 | node={node.name} ip={node.ip}")
        svc_result = await db.execute(
            select(DeployedService).where(
                DeployedService.node_id == node.id,
                DeployedService.status.in_([ServiceStatus.RUNNING, ServiceStatus.SLEEPING]),
            )
        )
        services = svc_result.scalars().all()
        for svc in services:
            svc.status = ServiceStatus.ERROR
            svc.error_message = (
                f"节点 {node.name} 心跳超时不可达，服务标记异常；"
                "节点恢复后请人工确认并重新部署"
            )
        await alert_service.notify(
            "node.unreachable",
            f"节点 {node.name}({node.ip}) 心跳超时已标记不可达，"
            f"其上 {len(services)} 个服务已标记异常",
            level="error",
        )


async def cluster_mode_enabled(db: AsyncSession) -> bool:
    """控制面是否已进入集群模式：存在任何已注册节点即视为集群"""
    if settings.NODE_ROLE != "control":
        return False
    result = await db.execute(select(Node.id).limit(1))
    return result.scalar_one_or_none() is not None


# ==================== 控制面 → 节点 HTTP client ====================


async def resolve_agent_port(node_ip: str) -> int:
    """按节点 IP 查询内部 API 端口；查不到回退到本进程配置"""
    try:
        from app.database import async_session_factory

        async with async_session_factory() as db:
            row = await db.execute(select(Node.agent_port).where(Node.ip == node_ip))
            port = row.scalar_one_or_none()
            if port:
                return port
    except Exception as e:
        # 查询失败时回退到本进程配置可能连错端口，必须留痕
        logger.warning(f"按节点 IP 查询内部端口失败，回退配置值 {settings.NODE_AGENT_PORT}: {e}")
    return settings.NODE_AGENT_PORT


async def node_request(
    node_ip: str, method: str, path: str, *,
    json: Optional[dict] = None, params: Optional[dict] = None, timeout: float = 30,
) -> httpx.Response:
    base_port = await resolve_agent_port(node_ip)
    async with httpx.AsyncClient(timeout=timeout) as client:
        return await client.request(
            method,
            f"http://{node_ip}:{base_port}{path}",
            json=json,
            params=params,
            headers=internal_headers(),
        )


async def deploy_on_node(node_ip: str, agent_port: int, payload: dict) -> dict:
    """调用节点创建并启动推理容器，返回 {container_id, container_name, port}"""
    async with httpx.AsyncClient(timeout=360) as client:
        resp = await client.post(
            f"http://{node_ip}:{agent_port}/internal/containers",
            json=payload,
            headers=internal_headers(),
        )
    if resp.status_code != 200:
        raise RuntimeError(
            f"节点 {node_ip} 创建容器失败(HTTP {resp.status_code}): {resp.text[:300]}"
        )
    return resp.json()


async def stop_container_on_node(node_ip: str, container_name: str, remove: bool = False):
    """节点上停止（可选删除）容器；404 视为容器已不存在"""
    resp = await node_request(
        node_ip, "DELETE", f"/internal/containers/{container_name}",
        params={"remove": str(remove).lower()}, timeout=60,
    )
    if resp.status_code == 404:
        logger.warning(f"容器不存在: {container_name}")
        return
    if resp.status_code >= 400:
        raise RuntimeError(f"节点 {node_ip} 停止容器失败: {resp.text[:300]}")


async def start_container_on_node(node_ip: str, container_name: str):
    """节点上启动已停止的容器"""
    resp = await node_request(
        node_ip, "POST", f"/internal/containers/{container_name}/start", timeout=60,
    )
    if resp.status_code == 404:
        raise ContainerNotFoundOnNodeError("容器已被删除，需要重新部署")
    if resp.status_code >= 400:
        raise RuntimeError(f"节点 {node_ip} 启动容器失败: {resp.text[:300]}")


async def container_status_on_node(node_ip: str, container_name: str) -> dict:
    """查询节点上容器实时状态；节点不可达返回 exists=False + error"""
    try:
        resp = await node_request(
            node_ip, "GET", f"/internal/containers/{container_name}/status", timeout=15,
        )
    except httpx.HTTPError as e:
        return {"exists": False, "error": f"节点 {node_ip} 不可达: {e}"}
    if resp.status_code == 404:
        return {"exists": False}
    if resp.status_code >= 400:
        return {"exists": False, "error": resp.text[:300]}
    return resp.json()


async def container_logs_on_node(node_ip: str, container_name: str, tail: int = 100) -> str:
    resp = await node_request(
        node_ip, "GET", f"/internal/containers/{container_name}/logs",
        params={"tail": tail}, timeout=15,
    )
    if resp.status_code >= 400:
        return f"获取日志失败: HTTP {resp.status_code} {resp.text[:200]}"
    return resp.text


async def gpus_on_node(node_ip: str) -> dict:
    resp = await node_request(node_ip, "GET", "/internal/gpus", timeout=15)
    if resp.status_code >= 400:
        raise RuntimeError(f"获取节点 GPU 信息失败: {resp.text[:200]}")
    return resp.json()

"""
Docker 容器管理服务
- 容器创建与调度
- GPU 资源分配
- 多引擎推理服务启动
- 容器生命周期管理
"""

import asyncio
import json
import os
import socket
from pathlib import Path
from typing import Optional

import docker
import httpx
from docker.errors import DockerException, NotFound, APIError

from app.config import settings
from app.core.logging import logger
from app.models import DeployedService, ServiceStatus, Tenant
from app.services.engine_registry import (
    EngineType,
    get_engine_config,
    build_engine_command,
    get_health_check_url,
)


class NodeGpuShortageError(RuntimeError):
    """节点创建容器前 nvidia-smi 二次校验发现显存不足"""


class ContainerNotFoundError(RuntimeError):
    """节点上目标容器不存在"""


# Docker 客户端（延迟初始化，服务器上才有）
_docker_client: Optional[docker.DockerClient] = None


def get_docker_client() -> docker.DockerClient:
    """获取 Docker 客户端单例"""
    global _docker_client
    if _docker_client is None:
        try:
            _docker_client = docker.DockerClient(
                base_url=settings.DOCKER_SOCKET,
                timeout=30,
            )
            # 测试连接
            _docker_client.ping()
            logger.info("Docker 客户端连接成功")
        except DockerException as e:
            logger.error(f"Docker 连接失败: {e}")
            raise
    return _docker_client


def inference_bind_host() -> str:
    return settings.NODE_INFERENCE_BIND_IP or "127.0.0.1"


def find_free_port(start: int = 28000, end: int = 29000) -> int:
    """查找推理发布端口；默认只绑定回环，节点部署可配置内网地址。"""
    host = inference_bind_host()
    for port in range(start, end):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind((host, port))
                return port
            except OSError:
                continue
    raise RuntimeError(f"在 {start}-{end} 范围内未找到可用端口")


def to_host_model_path(app_path: str) -> str:
    """
    应用视角模型路径 → Docker daemon（宿主机）视角路径
    Docker bind mount 的源路径由 daemon 解析，与应用容器内路径可能不同。
    HOST_STORAGE_ROOT 为空（单机部署）时与应用路径一致，行为不变。
    """
    host_root = settings.HOST_STORAGE_ROOT
    if not host_root:
        return app_path
    storage_root = str(Path(settings.STORAGE_ROOT).resolve())
    if app_path.startswith(storage_root):
        return host_root.rstrip("/") + app_path[len(storage_root):]
    logger.warning(f"模型路径不在 STORAGE_ROOT 下，按原样挂载 | path={app_path}")
    return app_path


def container_labels(tenant_id: str, service_id: int) -> dict[str, str]:
    return {
        "gpu-cloud.managed": "true",
        "gpu-cloud.tenant-id": tenant_id,
        "gpu-cloud.service-id": str(service_id),
    }


def tenant_network_name(tenant_id: str) -> str:
    return f"net-{tenant_id}"


def ensure_tenant_network(client, tenant_id: str):
    """获取或创建租户专属网络（幂等）。残留网络不清理，无容器挂靠时无害。"""
    name = tenant_network_name(tenant_id)
    try:
        return client.networks.get(name)
    except NotFound:
        return client.networks.create(name, driver="bridge")


def build_container_kwargs(
    *,
    image: str,
    name: str,
    gpu_ids: list,
    engine_port: int,
    model_path: str,
    engine_type: str,
    environment: dict,
    mem_limit_gb: Optional[float],
    cpu_limit: Optional[float],
    labels: Optional[dict[str, str]] = None,
    network: Optional[str] = None,
) -> dict:
    """构建容器创建参数（本地部署与节点内部 API 共用）"""
    kwargs = dict(
        image=image,
        name=name,
        ports={"8000/tcp": (inference_bind_host(), engine_port)},
        detach=True,
        auto_remove=False,
        labels=labels or {},
    )
    # 租户网络隔离：默认 bridge 下同节点所有容器可经容器 IP 互访（vLLM 端口无鉴权）
    if network:
        kwargs["network"] = network
    else:
        kwargs["network_mode"] = "bridge"

    # 挂载模型文件（非 Ollama 等管理型引擎）
    # 源路径用宿主机视角（daemon 解析），容器内挂载点保持应用路径
    if engine_type != EngineType.OLLAMA.value:
        kwargs["volumes"] = {
            to_host_model_path(model_path): {"bind": model_path, "mode": "ro"},
        }

    # 多卡张量并行依赖 NCCL 通信，默认 64MB 共享内存不够用；
    # tmpfs 惰性分配不预留物理内存，shm_size 只设上限，避免 ipc_mode=host 打穿容器边界
    if len(gpu_ids) > 1:
        kwargs["shm_size"] = "64G"

    if mem_limit_gb:
        kwargs["mem_limit"] = f"{mem_limit_gb}g"
    if cpu_limit:
        # Docker SDK 使用 cpu_quota/cpu_period 而非 cpu_limit
        # cpu_period 默认为 100000 微秒，表示一个 CPU 周期
        kwargs["cpu_period"] = 100000
        kwargs["cpu_quota"] = int(cpu_limit * 100000)

    if environment:
        kwargs["environment"] = dict(environment)

    return kwargs


async def wait_for_http_health(
    url: str,
    *,
    timeout_seconds: int = 300,
    interval_seconds: float = 5,
    exited_check=None,
) -> None:
    import asyncio

    deadline = asyncio.get_running_loop().time() + timeout_seconds
    async with httpx.AsyncClient(timeout=5) as client:
        while True:
            if exited_check is not None:
                reason = await asyncio.to_thread(exited_check)
                if reason:
                    raise RuntimeError(f"容器已退出: {reason}")
            try:
                response = await client.get(url)
                if response.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TimeoutError(f"服务在 {timeout_seconds} 秒内未就绪: {url}")
            await asyncio.sleep(min(interval_seconds, remaining))


def _container_exit_reason(container) -> str | None:
    try:
        container.reload()
        if container.status in {"exited", "dead"}:
            return f"status={container.status}, exit_code={container.attrs.get('State', {}).get('ExitCode')}"
    except NotFound:
        return "容器不存在"
    except DockerException:
        return None
    return None


async def _safe_remove_container(container) -> None:
    import asyncio

    def remove():
        try:
            container.stop(timeout=10)
        except (NotFound, DockerException):
            pass
        try:
            container.remove(force=True)
        except NotFound:
            pass

    try:
        await asyncio.to_thread(remove)
    except Exception:
        logger.exception(f"容器删除补偿失败 | container={getattr(container, 'name', '?')}")


async def node_local_deploy(payload: dict) -> dict:
    """
    节点本地创建并启动推理容器（节点内部 API 调用）
    payload 字段: container_name / engine_type / image / command / model_path /
                  gpu_ids / model_size_mb / environment / mem_limit_gb / cpu_limit /
                  health_check_path
    返回 {container_id, container_name, port}
    """
    import asyncio

    container_name = payload["container_name"]
    engine_type = payload.get("engine_type", "custom")
    model_path = payload["model_path"]
    gpu_ids = payload["gpu_ids"]

    # 二次校验：调度决策与实际创建之间显存可能被其他进程抢占
    model_size_mb = float(payload.get("model_size_mb") or 0)
    if model_size_mb > 0:
        gpu_info = await asyncio.to_thread(get_gpu_info)
        need_per_gpu = model_size_mb * 1.1 / len(gpu_ids)
        lack = [
            gid for gid in gpu_ids
            if gid not in gpu_info or gpu_info[gid]["free_mb"] < need_per_gpu
        ]
        if lack:
            raise NodeGpuShortageError(
                f"节点显存不足：GPU {lack} 可用显存低于每卡需求 {need_per_gpu:.0f}MB"
            )

    engine_port = find_free_port()
    tenant_id = (payload.get("labels") or {}).get("gpu-cloud.tenant-id")
    if not tenant_id:
        raise ValueError("创建容器缺少租户标识（gpu-cloud.tenant-id 标签）")
    await asyncio.to_thread(ensure_tenant_network, get_docker_client(), tenant_id)
    container_kwargs = build_container_kwargs(
        image=payload["image"],
        name=container_name,
        gpu_ids=gpu_ids,
        engine_port=engine_port,
        model_path=model_path,
        engine_type=engine_type,
        environment=payload.get("environment") or {},
        mem_limit_gb=payload.get("mem_limit_gb"),
        cpu_limit=payload.get("cpu_limit"),
        network=tenant_network_name(tenant_id),
    )
    container_kwargs["device_requests"] = [
        docker.types.DeviceRequest(device_ids=gpu_ids, capabilities=[["gpu"]])
    ]
    container_kwargs["labels"] = payload.get("labels") or {}
    command = payload.get("command")
    if command:
        container_kwargs["command"] = command

    client = get_docker_client()
    # create 可能触发镜像拉取（分钟级），start 也会阻塞，必须移出事件循环
    container = await asyncio.to_thread(client.containers.create, **container_kwargs)
    await asyncio.to_thread(container.start)
    logger.info(
        f"节点容器已启动 | container={container_name} id={container.id[:12]} "
        f"gpu={','.join(gpu_ids)} port={engine_port} engine={engine_type}"
    )

    health_path = payload.get("health_check_path") or "/health"
    health_url = f"http://{settings.NODE_HEALTH_CHECK_HOST}:{engine_port}{health_path}"
    try:
        await wait_for_http_health(
            health_url, exited_check=lambda: _container_exit_reason(container)
        )
        return {
            "container_id": container.id,
            "container_name": container_name,
            "port": engine_port,
        }
    except Exception as exc:
        try:
            logs = await asyncio.to_thread(container.logs, tail=50)
            logger.error(f"节点部署失败，容器日志:\n{logs.decode('utf-8', errors='replace')}")
        except DockerException:
            pass
        await _safe_remove_container(container)
        raise RuntimeError(f"{engine_type} 服务未就绪: {exc}") from exc


def get_gpu_info() -> dict:
    """
    获取 GPU 信息（通过 nvidia-smi）
    返回每块 GPU 的显存使用情况
    """
    import subprocess
    try:
        result = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=index,name,memory.total,memory.used,memory.free",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            return {}

        gpus = {}
        for line in result.stdout.strip().split("\n"):
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 5:
                gpu_id = parts[0]
                gpus[gpu_id] = {
                    "name": parts[1],
                    "total_mb": int(parts[2]),
                    "used_mb": int(parts[3]),
                    "free_mb": int(parts[4]),
                }
        return gpus
    except Exception as e:
        logger.warning(f"获取 GPU 信息失败: {e}")
        return {}


# 参与显存估算的权重文件扩展名
_WEIGHT_EXTS = {".safetensors", ".bin", ".gguf", ".pt", ".pth"}


def estimate_model_size_mb(model_path: str) -> float:
    """估算模型权重总大小（MB），无法估算时返回 0（由调用方退回单卡）"""
    p = Path(model_path)
    try:
        if p.is_file():
            return p.stat().st_size / (1024 ** 2)
        if p.is_dir():
            total = sum(
                f.stat().st_size
                for f in p.rglob("*")
                if f.is_file() and f.suffix.lower() in _WEIGHT_EXTS
            )
            return total / (1024 ** 2)
    except OSError as e:
        logger.warning(f"估算模型大小失败: {e}")
    return 0.0


def select_gpus_for_tenant(
    tenant: Tenant,
    model_size_mb: float,
    gpu_memory_util: float,
    min_gpus: int = 1,
    service_counts: dict[str, int] | None = None,
) -> list[str]:
    """
    为租户选择 GPU：单卡放得下就用 1 张，放不下自动扩展到多卡
    策略：按可用显存降序，取满足权重容量的最少卡数（TP 下权重均分）
    """
    gpu_info = get_gpu_info()
    # 管理员为租户绑定设备后，只允许从绑定的卡中分配
    bound = [g.strip() for g in (tenant.gpu_device_ids or "").split(",") if g.strip()]
    if not gpu_info:
        logger.warning("无法获取 GPU 信息，默认使用 GPU 0")
        return bound or ["0"]

    usable = {}
    service_counts = service_counts or {}
    for gpu_id, info in gpu_info.items():
        if service_counts.get(gpu_id, 0) >= settings.MAX_TENANTS_PER_GPU:
            continue
        available = (info["free_mb"] - settings.GPU_MEMORY_RESERVE_MB) * gpu_memory_util
        if available > 0:
            usable[gpu_id] = available

    if bound:
        usable = {gid: m for gid, m in usable.items() if gid in bound}
        if not usable:
            raise RuntimeError(
                f"租户绑定的 GPU {bound} 不可用（设备不存在或显存不足）"
            )

    if not usable:
        raise RuntimeError("没有可用的 GPU 资源")

    ranked = sorted(usable.items(), key=lambda x: -x[1])

    # 留 10% 余量抵消权重加载期的临时开销
    need_mb = model_size_mb * 1.1
    start = max(1, min_gpus)
    for n in range(start, len(ranked) + 1):
        # 排序后第 n 项即前 n 张中最小的可用显存
        if ranked[n - 1][1] * n >= need_mb:
            gpu_ids = [gid for gid, _ in ranked[:n]]
            logger.info(
                f"为租户 {tenant.tenant_id} 分配 GPU {gpu_ids} "
                f"(模型约 {model_size_mb:.0f}MB, "
                f"每卡可用: {', '.join(f'{m:.0f}MB' for _, m in ranked[:n])})"
            )
            return gpu_ids

    total_usable = sum(m for _, m in ranked)
    raise RuntimeError(
        f"GPU 资源不足：模型约 {model_size_mb:.0f}MB，"
        f"全部 {len(ranked)} 张可用 GPU 合计仅可承载 {total_usable:.0f}MB"
        + (f"，且无法满足指定的 {start} 卡并行" if start > len(ranked) else "")
    )


async def deploy_service(
    db,
    tenant: Tenant,
    service: DeployedService,
    model_path: str,
    deploy_params: dict,
    engine_type: str = "vllm",
    custom_image: Optional[str] = None,
    custom_entrypoint: Optional[list[str]] = None,
) -> DeployedService:
    """
    核心部署逻辑：
    1. 选择 GPU
    2. 创建 Docker 容器（挂载模型文件、分配 GPU）
    3. 启动推理引擎服务
    4. 等待服务就绪
    """
    logger.info(
        f"开始部署服务 | tenant={tenant.tenant_id} service={service.service_name} "
        f"engine={engine_type} model_path={model_path}"
    )

    # 计算节点不受理部署（其容器必须经控制面调度记账，否则显存账本失真）
    if settings.NODE_ROLE == "node":
        raise RuntimeError("计算节点不受理部署请求，请通过控制面部署")

    # 集群模式：存在已注册节点即全部走节点调度；无节点保持本地直连
    from app.services import node_service
    if await node_service.cluster_mode_enabled(db):
        from app.services.scheduler import schedule_and_deploy
        return await schedule_and_deploy(
            db=db,
            tenant=tenant,
            service=service,
            model_path=model_path,
            deploy_params=deploy_params,
            engine_type=engine_type,
            custom_image=custom_image,
            custom_entrypoint=custom_entrypoint,
        )

    try:
        # Docker 挂载卷要求绝对路径
        model_path = os.path.abspath(model_path)

        # 更新状态为部署中
        service.status = ServiceStatus.DEPLOYING
        await db.flush()

        # 获取引擎配置
        engine_config = get_engine_config(engine_type, custom_image)
        logger.info(f"引擎配置: {engine_config.label} ({engine_config.docker_image})")

        client = get_docker_client()

        # 1. 估算模型大小并选择 GPU（超出单卡容量自动扩展多卡）
        # rglob 扫描与 nvidia-smi 均为同步阻塞，移出事件循环
        gpu_memory_util = deploy_params.get("gpu_memory_utilization", 0.4)
        model_size_mb = await asyncio.to_thread(estimate_model_size_mb, model_path)
        user_tp = int(deploy_params.get("tensor_parallel_size", 1))
        from sqlalchemy import func, select
        from app.models import DeployedService as ServiceModel

        counts = (await db.execute(
            select(ServiceModel.gpu_device_id, func.count(ServiceModel.id))
            .where(
                ServiceModel.status.in_([
                    ServiceStatus.PENDING,
                    ServiceStatus.DEPLOYING,
                    ServiceStatus.RUNNING,
                ]),
                ServiceModel.gpu_device_id.isnot(None),
                ServiceModel.id != service.id,
            )
            .group_by(ServiceModel.gpu_device_id)
        )).all()
        service_counts: dict[str, int] = {}
        for devices, count in counts:
            for gid in (devices or "").split(","):
                if gid.strip():
                    service_counts[gid.strip()] = service_counts.get(gid.strip(), 0) + count
        gpu_ids = await asyncio.to_thread(
            select_gpus_for_tenant,
            tenant, model_size_mb, gpu_memory_util,
            user_tp, service_counts,
        )
        service.gpu_device_id = ",".join(gpu_ids)

        # 写回实际卡数，引擎命令据此生成 --tensor-parallel-size
        deploy_params = {**deploy_params, "tensor_parallel_size": len(gpu_ids)}

        # 2. 分配内部端口
        engine_port = find_free_port()
        service.vllm_port = engine_port

        # 3. 构建容器名称
        container_name = f"{tenant.tenant_id}_svc_{service.id}"
        service.container_name = container_name

        # 4. 构建引擎启动命令
        engine_cmd = build_engine_command(
            engine_type=engine_type,
            model_path=model_path,
            deploy_params=deploy_params,
            engine_config=engine_config,
            custom_entrypoint=custom_entrypoint,
        )
        logger.info(f"引擎启动命令: {engine_cmd}")

        # 5. 创建 Docker 容器
        environment = dict(engine_config.extra_env)
        # vLLM 特定环境变量：禁用 CUDA Graph 内存预估（避免初始化失败）
        if engine_type == "vllm":
            environment["VLLM_MEMORY_PROFILER_ESTIMATE_CUDAGRAPHS"] = "0"

        await asyncio.to_thread(ensure_tenant_network, get_docker_client(), tenant.tenant_id)
        container_kwargs = build_container_kwargs(
            image=engine_config.docker_image,
            name=container_name,
            gpu_ids=gpu_ids,
            engine_port=engine_port,
            model_path=model_path,
            engine_type=engine_type,
            environment=environment,
            mem_limit_gb=deploy_params.get("memory_limit_gb", 16),
            cpu_limit=deploy_params.get("cpu_limit", 4.0),
            labels=container_labels(tenant.tenant_id, service.id),
            network=tenant_network_name(tenant.tenant_id),
        )
        container_kwargs["device_requests"] = [
            docker.types.DeviceRequest(device_ids=gpu_ids, capabilities=[["gpu"]])
        ]
        # 只有非空命令才传
        if engine_cmd:
            container_kwargs["command"] = engine_cmd

        # create 可能触发镜像拉取（分钟级），必须移出事件循环
        container = await asyncio.to_thread(client.containers.create, **container_kwargs)

        service.container_id = container.id
        await db.flush()

        # 6. 启动容器
        await asyncio.to_thread(container.start)
        logger.info(
            f"容器已启动 | container={container_name} id={container.id[:12]} "
            f"gpu={','.join(gpu_ids)} port={engine_port} engine={engine_type}"
        )

        # 7. 等待服务就绪（最多等待 300 秒，大模型加载需要时间）
        import asyncio
        import httpx

        health_url = get_health_check_url(engine_type, engine_config, engine_port)
        try:
            await wait_for_http_health(
                health_url, exited_check=lambda: _container_exit_reason(container)
            )
        except Exception as exc:
            try:
                logs = await asyncio.to_thread(container.logs, tail=50)
                logger.error(f"{engine_type} 启动失败，容器日志:\n{logs.decode('utf-8', errors='replace')}")
            except DockerException:
                pass
            await _safe_remove_container(container)
            service.container_id = None
            raise RuntimeError(f"{engine_type} 服务未就绪: {exc}") from exc

        # 8. 部署成功
        service.status = ServiceStatus.RUNNING
        service.error_message = None
        service.service_port = engine_port
        await db.flush()

        logger.info(
            f"部署成功 | tenant={tenant.tenant_id} service={service.service_name} "
            f"engine={engine_type} port={engine_port} gpu={','.join(gpu_ids)}"
        )

        return service

    except Exception as e:
        logger.error(f"部署失败: {e}", exc_info=True)
        service.status = ServiceStatus.ERROR
        service.error_message = str(e)
        # 先提交再抛错：get_db 捕获异常后会回滚，否则失败服务记录不落库
        try:
            await db.commit()
        except Exception:
            logger.warning("部署失败状态提交失败", exc_info=True)
        raise


async def stop_service(service: DeployedService):
    """停止服务（停止容器但保留）"""
    if not service.container_id:
        return

    if service.node_id:
        # 集群模式：容器在节点上，走节点内部 API
        from app.services.node_service import stop_container_on_node
        await stop_container_on_node(service.node_ip, service.container_name)
    else:
        try:
            client = get_docker_client()
            container = await asyncio.to_thread(
                client.containers.get, service.container_id
            )
            await asyncio.to_thread(container.stop, timeout=10)
            logger.info(f"容器已停止 | container={service.container_name}")
        except NotFound:
            logger.warning(f"容器不存在: {service.container_id}")
        except Exception as e:
            logger.error(f"停止容器失败: {e}")
            raise

    service.status = ServiceStatus.STOPPED


async def start_service(service: DeployedService, health_url: str | None = None):
    """启动已停止的服务并等待健康；未就绪时不标记 running。"""
    import asyncio

    if not service.container_id and not service.container_name:
        raise ValueError("容器不存在，需要重新部署")

    if service.node_id:
        from app.services.node_service import ContainerNotFoundOnNodeError, start_container_on_node
        try:
            await start_container_on_node(service.node_ip, service.container_name)
        except ContainerNotFoundOnNodeError as exc:
            service.status = ServiceStatus.ERROR
            service.error_message = "容器已被删除，需要重新部署"
            raise ValueError(service.error_message) from exc
    else:
        try:
            client = get_docker_client()
            container = await asyncio.to_thread(
                client.containers.get, service.container_id or service.container_name
            )
            await asyncio.to_thread(container.start)
        except NotFound as exc:
            service.status = ServiceStatus.ERROR
            service.error_message = "容器已被删除，需要重新部署"
            raise ValueError(service.error_message) from exc

    if health_url:
        await wait_for_http_health(health_url)
    service.status = ServiceStatus.RUNNING
    service.error_message = None


async def remove_service(service: DeployedService) -> bool:
    """返回 True 表示容器已删除或确认 404；节点异常向上抛出且保留数据库记录。"""
    if not service.container_id and not service.container_name:
        return True

    if service.node_id:
        from app.services.node_service import stop_container_on_node
        await stop_container_on_node(service.node_ip, service.container_name, remove=True)
        return True

    import asyncio

    try:
        client = get_docker_client()
        container = await asyncio.to_thread(
            client.containers.get, service.container_id or service.container_name
        )
        await _safe_remove_container(container)
        return True
    except NotFound:
        return True


async def get_container_status(service: DeployedService) -> dict:
    """获取容器实时状态"""
    if not service.container_id:
        return {"exists": False}

    if service.node_id:
        from app.services.node_service import container_status_on_node
        return await container_status_on_node(service.node_ip, service.container_name)

    try:
        def _inspect() -> dict:
            client = get_docker_client()
            container = client.containers.get(service.container_id)
            container.reload()
            return {
                "exists": True,
                "status": container.status,  # running / exited / paused
                "name": container.name,
                "image": container.image.tags[0] if container.image.tags else "unknown",
            }
        return await asyncio.to_thread(_inspect)
    except NotFound:
        return {"exists": False}
    except Exception as e:
        return {"exists": False, "error": str(e)}


async def get_container_logs(service: DeployedService, tail: int = 100) -> str:
    """获取容器日志（用于调试）"""
    if not service.container_id:
        return "容器不存在"

    if service.node_id:
        from app.services.node_service import container_logs_on_node
        return await container_logs_on_node(service.node_ip, service.container_name, tail=tail)

    try:
        def _logs() -> str:
            client = get_docker_client()
            container = client.containers.get(service.container_id)
            return container.logs(tail=tail).decode("utf-8", errors="replace")
        return await asyncio.to_thread(_logs)
    except Exception as e:
        return f"获取日志失败: {e}"

from types import SimpleNamespace

import pytest

from app.config import settings
from app.models import DeployedService, ServiceStatus
from app.services import docker_service, scheduler


def _node(gpus):
    return SimpleNamespace(
        id=1,
        name="node-1",
        ip="10.0.0.1",
        gpu_json={
            gid: {"name": "GPU", "total_mb": 80000, "free_mb": free}
            for gid, free in gpus.items()
        },
    )


def test_gpu_count_limit_blocks_full_card(monkeypatch):
    monkeypatch.setattr(settings, "MAX_TENANTS_PER_GPU", 2)
    node = _node({"0": 70000, "1": 70000})
    selected = scheduler._select_gpus_on_node(
        node, {}, 1000, 0.9, [], 1, {"0": 2, "1": 0}
    )
    assert selected == ["1"]
    assert scheduler._select_gpus_on_node(
        node, {}, 1000, 0.9, [], 1, {"0": 2, "1": 2}
    ) is None


def test_gpu_memory_ledger_prevents_oversubscription(monkeypatch):
    monkeypatch.setattr(settings, "GPU_MEMORY_RESERVE_MB", 2048)
    node = _node({"0": 80000})
    assert scheduler._select_gpus_on_node(
        node, {"0": 30000}, 20000, 0.9, [], 1
    ) == ["0"]
    assert scheduler._select_gpus_on_node(
        node, {"0": 65000}, 20000, 0.9, [], 1
    ) is None


def test_tenant_gpu_binding_is_enforced():
    node = _node({"0": 70000, "1": 70000})
    assert scheduler._select_gpus_on_node(
        node, {}, 1000, 0.9, ["1"], 1
    ) == ["1"]
    assert scheduler._select_gpus_on_node(
        node, {}, 1000, 0.9, ["8"], 1
    ) is None


def test_scheduling_strategy_binpack_vs_spread(monkeypatch):
    monkeypatch.setattr(settings, "SCHEDULING_STRATEGY", "binpack")
    node = _node({"0": 70000, "1": 10000})
    assert scheduler._select_gpus_on_node(node, {}, 1000, 0.9, [], 1) == ["1"]

    monkeypatch.setattr(settings, "SCHEDULING_STRATEGY", "spread")
    assert scheduler._select_gpus_on_node(node, {}, 1000, 0.9, [], 1) == ["0"]


def test_scheduling_strategy_multi_gpu_min_check(monkeypatch):
    monkeypatch.setattr(settings, "SCHEDULING_STRATEGY", "binpack")
    node = _node({"0": 70000, "1": 40000, "2": 20000})
    # binpack 取最满的两张卡 2+1，均分后 16000×2 覆盖 20000
    assert scheduler._select_gpus_on_node(node, {}, 20000, 0.9, [], 2) == ["2", "1"]


async def test_health_wait_detects_container_exit():
    def exited():
        return "status=exited, exit_code=1"

    with pytest.raises(RuntimeError, match="容器已退出"):
        await docker_service.wait_for_http_health(
            "http://127.0.0.1:1/health",
            timeout_seconds=1,
            interval_seconds=0.01,
            exited_check=exited,
        )


async def test_remove_service_node_failure_keeps_database_record(monkeypatch):
    service = DeployedService(
        id=1,
        tenant_id=1,
        model_id=1,
        service_name="svc",
        engine_type="vllm",
        container_name="tnt_x_svc_1",
        node_id=2,
        node_ip="10.0.0.2",
        status=ServiceStatus.RUNNING,
        deploy_params={},
    )

    async def fail(*args, **kwargs):
        raise RuntimeError("node unreachable")

    monkeypatch.setattr(
        "app.services.node_service.stop_container_on_node", fail
    )
    with pytest.raises(RuntimeError, match="node unreachable"):
        await docker_service.remove_service(service)
    assert service.status == ServiceStatus.RUNNING


def test_container_kwargs_bind_loopback_and_labels(monkeypatch):
    monkeypatch.setattr(settings, "NODE_INFERENCE_BIND_IP", "127.0.0.1")
    kwargs = docker_service.build_container_kwargs(
        image="example/image:latest",
        name="tnt_x_svc_1",
        gpu_ids=["0"],
        engine_port=28000,
        model_path="/data/models/m",
        engine_type="vllm",
        environment={},
        mem_limit_gb=16,
        cpu_limit=2,
        labels=docker_service.container_labels("tnt_x", 1),
    )
    assert kwargs["ports"]["8000/tcp"] == ("127.0.0.1", 28000)
    assert kwargs["labels"]["gpu-cloud.service-id"] == "1"
    assert kwargs["volumes"]["/data/models/m"]["mode"] == "ro"
    assert kwargs["network_mode"] == "bridge"


def test_container_kwargs_tenant_network_and_shm(monkeypatch):
    kwargs = docker_service.build_container_kwargs(
        image="example/image:latest",
        name="tnt_x_svc_1",
        gpu_ids=["0", "1"],
        engine_port=28000,
        model_path="/data/models/m",
        engine_type="vllm",
        environment={},
        mem_limit_gb=16,
        cpu_limit=2,
        labels=docker_service.container_labels("tnt_x", 1),
        network=docker_service.tenant_network_name("tnt_x"),
    )
    assert kwargs["network"] == "net-tnt_x"
    assert "network_mode" not in kwargs
    assert kwargs["shm_size"] == "64G"
    assert "ipc_mode" not in kwargs

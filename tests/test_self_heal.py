from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.core.auth import hash_token
from app.models import (
    Base,
    DeployedService,
    Node,
    NodeStatus,
    ServiceStatus,
    Tenant,
    TenantModel,
    utcnow,
)
from app.services import alert_service, docker_service, heal_service, node_service


@pytest.fixture
async def env(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'heal.db').as_posix()}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as db:
        tenant = Tenant(tenant_id="tnt_heal", name="自愈测试", api_key_hash=hash_token("sk_heal"))
        db.add(tenant)
        await db.flush()
        model = TenantModel(
            tenant_id=tenant.id, model_name="m", served_model_name="m",
            model_path="/models/m", model_format="safetensors", file_size_bytes=10,
        )
        db.add(model)
        await db.commit()
        tenant_id, model_id = tenant.id, model.id
    yield factory, tenant_id, model_id
    await engine.dispose()


def _service(tenant_id: int, model_id: int, **kwargs) -> DeployedService:
    return DeployedService(
        tenant_id=tenant_id,
        model_id=model_id,
        service_name=kwargs.pop("service_name", "svc"),
        engine_type="vllm",
        deploy_params={},
        status=ServiceStatus.RUNNING,
        container_id="cid_1",
        container_name="tnt_heal_svc_1",
        **kwargs,
    )


async def _only_service(factory) -> DeployedService:
    async with factory() as db:
        return (await db.execute(select(DeployedService))).scalars().one()


async def test_heal_restarts_exited_container(env, monkeypatch):
    factory, tenant_id, model_id = env
    calls = []

    async def fake_start(service, health_url=None):
        service.status = ServiceStatus.RUNNING
        calls.append(service.id)

    async def fake_status(service):
        return {"exists": True, "status": "exited"}

    monkeypatch.setattr(docker_service, "start_service", fake_start)
    monkeypatch.setattr(docker_service, "get_container_status", fake_status)

    async with factory() as db:
        db.add(_service(tenant_id, model_id))
        await db.commit()
        healed = await heal_service.heal_failed_services(db)
        assert healed == 1

    svc = await _only_service(factory)
    assert calls == [svc.id]
    assert svc.restart_count == 1
    assert svc.last_restart_at is not None
    assert svc.status == ServiceStatus.RUNNING


async def test_heal_stops_after_budget_exhausted(env, monkeypatch):
    factory, tenant_id, model_id = env
    monkeypatch.setattr(settings, "AUTO_RESTART_MAX", 3)
    monkeypatch.setattr(settings, "AUTO_RESTART_WINDOW_MINUTES", 30)

    async def fail_start(*args, **kwargs):
        raise AssertionError("超限后不应再重启")

    async def fake_status(service):
        return {"exists": True, "status": "exited"}

    notified = []

    async def fake_notify(event, message, level="warning"):
        notified.append(event)

    monkeypatch.setattr(docker_service, "start_service", fail_start)
    monkeypatch.setattr(docker_service, "get_container_status", fake_status)
    monkeypatch.setattr(alert_service, "notify", fake_notify)

    async with factory() as db:
        db.add(_service(
            tenant_id, model_id,
            restart_count=3, last_restart_at=utcnow() - timedelta(minutes=5),
        ))
        await db.commit()
        healed = await heal_service.heal_failed_services(db)

    assert healed == 0
    assert notified == ["service.restart_exhausted"]
    svc = await _only_service(factory)
    assert svc.status == ServiceStatus.ERROR
    assert "人工排查" in svc.error_message


async def test_heal_resets_count_after_window(env, monkeypatch):
    factory, tenant_id, model_id = env
    monkeypatch.setattr(settings, "AUTO_RESTART_MAX", 3)
    monkeypatch.setattr(settings, "AUTO_RESTART_WINDOW_MINUTES", 30)

    async def fake_start(service, health_url=None):
        service.status = ServiceStatus.RUNNING

    async def fake_status(service):
        return {"exists": True, "status": "exited"}

    monkeypatch.setattr(docker_service, "start_service", fake_start)
    monkeypatch.setattr(docker_service, "get_container_status", fake_status)

    async with factory() as db:
        db.add(_service(
            tenant_id, model_id,
            restart_count=3, last_restart_at=utcnow() - timedelta(minutes=31),
        ))
        await db.commit()
        await heal_service.heal_failed_services(db)

    svc = await _only_service(factory)
    assert svc.restart_count == 1


async def test_heal_skips_running_and_probe_error(env, monkeypatch):
    factory, tenant_id, model_id = env

    async def fake_start(*args, **kwargs):
        raise AssertionError("不应重启")

    async def fake_status(service):
        return {"exists": False, "error": "节点 10.0.0.2 不可达"}

    monkeypatch.setattr(docker_service, "start_service", fake_start)
    monkeypatch.setattr(docker_service, "get_container_status", fake_status)

    async with factory() as db:
        db.add(_service(tenant_id, model_id))
        await db.commit()
        healed = await heal_service.heal_failed_services(db)
        assert healed == 0

    svc = await _only_service(factory)
    assert svc.status == ServiceStatus.RUNNING


async def test_stale_node_marks_active_services_error(env, monkeypatch):
    factory, tenant_id, model_id = env
    notified = []

    async def fake_notify(event, message, level="warning"):
        notified.append(event)

    monkeypatch.setattr(alert_service, "notify", fake_notify)

    async with factory() as db:
        node = Node(
            name="node-1", ip="10.0.0.1", agent_port=8100,
            status=NodeStatus.ONLINE,
            last_heartbeat=utcnow() - timedelta(seconds=settings.HEARTBEAT_INTERVAL * 10),
        )
        db.add(node)
        await db.flush()
        svc_running = _service(tenant_id, model_id, service_name="a")
        svc_running.node_id = node.id
        svc_running.node_ip = node.ip
        svc_sleeping = _service(tenant_id, model_id, service_name="b")
        svc_sleeping.node_id = node.id
        svc_sleeping.status = ServiceStatus.SLEEPING
        db.add_all([svc_running, svc_sleeping])
        await db.commit()
        node_id = node.id

        await node_service.mark_stale_nodes(db)
        await db.commit()

    assert notified == ["node.unreachable"]
    async with factory() as db:
        node = await db.get(Node, node_id)
        assert node.status == NodeStatus.UNREACHABLE
        svcs = (await db.execute(select(DeployedService))).scalars().all()
        assert {s.status for s in svcs} == {ServiceStatus.ERROR}


async def test_alert_notify_without_webhook_only_logs(monkeypatch):
    monkeypatch.setattr(settings, "ALERT_WEBHOOK_URL", "")

    class _FailClient:
        def __init__(self, *args, **kwargs):
            raise AssertionError("未配置 webhook 不应发起 HTTP 请求")

    monkeypatch.setattr(httpx, "AsyncClient", _FailClient)
    await alert_service.notify("test.event", "message", level="warning")


async def test_alert_notify_posts_webhook(monkeypatch):
    monkeypatch.setattr(settings, "ALERT_WEBHOOK_URL", "http://hook.example/alert")
    posted = {}

    class _Resp:
        status_code = 200
        text = ""

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None):
            posted["url"] = url
            posted["json"] = json
            return _Resp()

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    await alert_service.notify("test.event", "message", level="error")

    assert posted["url"] == "http://hook.example/alert"
    assert posted["json"]["event"] == "test.event"
    assert posted["json"]["level"] == "error"

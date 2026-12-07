import asyncio
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.core.auth import hash_token
from app.models import Base, ImportStatus, ImportTask, Tenant, utcnow
from app.services import import_service


@pytest.fixture
async def env(tmp_path, monkeypatch):
    root = tmp_path / "models"
    root.mkdir()
    monkeypatch.setattr(settings, "STORAGE_ROOT", str(root))
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'import.db').as_posix()}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as db:
        tenant = Tenant(
            tenant_id="tnt_import",
            name="导入测试",
            api_key_hash=hash_token("sk_import"),
            storage_quota_gb=1,
        )
        db.add(tenant)
        await db.commit()
        tenant_id = tenant.id

    monkeypatch.setattr(import_service, "async_session_factory", factory)
    yield factory, tenant_id, root
    import_service._runtimes.clear()
    await engine.dispose()


async def _tenant(factory, tenant_id):
    async with factory() as db:
        return await db.get(Tenant, tenant_id)


def _fake_transport(files: dict[str, bytes]):
    def handler(request: httpx.Request):
        path = request.url.path
        from urllib.parse import parse_qs
        relative = parse_qs(request.url.query.decode() if isinstance(request.url.query, bytes) else request.url.query).get("FilePath", [""])[0]
        if relative in files:
            return httpx.Response(200, content=files[relative])
        for candidate, content in files.items():
            if path.endswith("/" + candidate):
                return httpx.Response(200, content=content)
        return httpx.Response(404)

    return httpx.MockTransport(handler)


async def test_import_downloads_and_persists_model(env, monkeypatch):
    factory, tenant_id, root = env
    files = [
        {"path": "config.json", "size": 2},
        {"path": "model.safetensors", "size": 6},
    ]
    monkeypatch.setattr(import_service, "_list_repo_files", lambda *args: files)
    transport = _fake_transport({"config.json": b"{}", "model.safetensors": b"abcdef"})
    real_async_client = httpx.AsyncClient

    class TestClient(real_async_client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(import_service.httpx, "AsyncClient", TestClient)
    async with factory() as db:
        tenant = await db.get(Tenant, tenant_id)
        task = await import_service.start_import(
            db, tenant, "owner/model", request_ip="127.0.0.1"
        )
        task_id = task.task_id
        await db.commit()

    for _ in range(100):
        await asyncio.sleep(0.05)
        async with factory() as db:
            task = await db.get(ImportTask, task.id)
            if task.status in (ImportStatus.COMPLETED, ImportStatus.FAILED):
                break
    assert task.status == ImportStatus.COMPLETED, task.error_message
    final = root / "tnt_import" / "models" / "model"
    assert (final / "model.safetensors").read_bytes() == b"abcdef"
    assert task.reserved_bytes == 0

    # 新会话仍可从数据库读取，不依赖运行时内存。
    async with factory() as db:
        data = await import_service.get_task_dict(db, task_id, tenant)
        assert data["status"] == "completed"
        assert data["model_id"] == task.model_id


def test_malicious_remote_path_rejected_before_download(monkeypatch):
    payload = {"Code": 200, "Data": {"Files": [
        {"Path": "../outside", "Type": "blob", "Size": 1},
    ]}}

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return payload

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, *args, **kwargs):
            return Response()

    monkeypatch.setattr(import_service.httpx, "Client", Client)
    with pytest.raises(ValueError, match="非法路径"):
        import_service._list_repo_files("modelscope", "owner/model")


async def test_cancel_marks_task_and_cleans_private_directory(env, monkeypatch):
    factory, tenant_id, root = env
    files = [{"path": "model.safetensors", "size": 100}]
    monkeypatch.setattr(import_service, "_list_repo_files", lambda *args: files)
    started = asyncio.Event()

    class SlowStream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def raise_for_status(self):
            return None

        async def aiter_bytes(self, size):
            started.set()
            yield b"x"
            await asyncio.sleep(10)

    class SlowClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, *args, **kwargs):
            return SlowStream()

    monkeypatch.setattr(import_service.httpx, "AsyncClient", SlowClient)
    async with factory() as db:
        tenant = await db.get(Tenant, tenant_id)
        task = await import_service.start_import(db, tenant, "owner/model")
        task_id = task.task_id
        await db.commit()
    for _ in range(100):
        if started.is_set():
            break
        await asyncio.sleep(0.02)
    async with factory() as db:
        tenant = await db.get(Tenant, tenant_id)
        data = await import_service.request_cancel(db, task_id, tenant)
        assert data["status"] in ("pending", "downloading")
        await db.commit()

    for _ in range(100):
        await asyncio.sleep(0.05)
        async with factory() as db:
            task = await db.get(ImportTask, task.id)
            if task.status == ImportStatus.CANCELLED:
                break
    assert task.status == ImportStatus.CANCELLED
    assert not Path(task.temp_dir).exists()


async def test_expired_lease_releases_reservation(env):
    factory, tenant_id, root = env
    async with factory() as db:
        task = ImportTask(
            task_id="import_stale",
            tenant_id=tenant_id,
            repo_id="owner/model",
            source="modelscope",
            model_name="stale",
            status=ImportStatus.DOWNLOADING,
            total_size=100,
            reserved_bytes=100,
            temp_dir=str(root / "tnt_import" / "temp" / "import_stale"),
            heartbeat_at=utcnow() - timedelta(seconds=300),
        )
        Path(task.temp_dir).mkdir(parents=True)
        db.add(task)
        await db.commit()

    count = await import_service.recover_expired_tasks()
    assert count == 1
    async with factory() as db:
        recovered = await db.get(ImportTask, task.id)
        assert recovered.status == ImportStatus.INTERRUPTED
        assert recovered.reserved_bytes == 0
    assert not Path(task.temp_dir).exists()

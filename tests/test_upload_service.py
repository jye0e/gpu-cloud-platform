import asyncio
import hashlib
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.core.auth import hash_token
from app.models import Base, DeployedService, ServiceStatus, Tenant, TenantModel
from app.services import upload_service


@pytest.fixture
async def env(tmp_path, monkeypatch):
    root = tmp_path / "models"
    root.mkdir()
    monkeypatch.setattr(settings, "STORAGE_ROOT", str(root))
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'upload.db').as_posix()}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as db:
        tenant = Tenant(
            tenant_id="tnt_upload",
            name="上传测试",
            api_key_hash=hash_token("sk_upload"),
            storage_quota_gb=1,
        )
        db.add(tenant)
        await db.commit()
        tenant_id = tenant.id
    yield factory, tenant_id, root
    await engine.dispose()


async def _tenant(db, tenant_id):
    return await db.get(Tenant, tenant_id)


async def test_concurrent_chunks_and_complete(env):
    factory, tenant_id, root = env
    content = b"x" * (upload_service.MIN_CHUNK_SIZE + 17)
    chunk_size = upload_service.MIN_CHUNK_SIZE
    async with factory() as db:
        tenant = await _tenant(db, tenant_id)
        task = await upload_service.create_upload_task(
            db, tenant, "model.safetensors", len(content), chunk_size
        )
        task_id = task.task_id
        total = task.total_chunks
        await db.commit()

    async def upload(index):
        async with factory() as db:
            tenant = await _tenant(db, tenant_id)
            start = index * chunk_size
            await upload_service.upload_chunk(
                db, tenant, task_id, index, content[start:start + chunk_size]
            )
            await db.commit()

    await asyncio.gather(*(upload(i) for i in range(total)))
    async with factory() as db:
        task = await upload_service.get_upload_task_status(db, await _tenant(db, tenant_id), task_id)
        assert task.uploaded_chunks == total
        model = await upload_service.complete_upload(db, await _tenant(db, tenant_id), task_id)
        await db.commit()
        assert model.served_model_name == "model.safetensors"
        assert Path(model.model_path).read_bytes() == content
        assert model.file_sha256 == hashlib.sha256(content).hexdigest()


async def test_rejects_too_small_chunk_size(env):
    factory, tenant_id, _ = env
    async with factory() as db:
        tenant = await _tenant(db, tenant_id)
        with pytest.raises(ValueError, match="分片大小"):
            await upload_service.create_upload_task(
                db,
                tenant,
                "small.safetensors",
                upload_service.MIN_CHUNK_SIZE,
                upload_service.MIN_CHUNK_SIZE - 1,
            )

async def test_duplicate_model_and_hash_failure_do_not_publish(env):
    factory, tenant_id, root = env
    size = upload_service.MIN_CHUNK_SIZE
    good_content = b"good".ljust(size, b"x")
    bad_content = b"data".ljust(size, b"x")
    async with factory() as db:
        tenant = await _tenant(db, tenant_id)
        first = await upload_service.create_upload_task(
            db, tenant, "same.safetensors", size, size
        )
        await upload_service.upload_chunk(db, tenant, first.task_id, 0, good_content)
        model = await upload_service.complete_upload(
            db, tenant, first.task_id, hashlib.sha256(good_content).hexdigest()
        )
        await db.commit()

        with pytest.raises(ValueError, match="已存在"):
            await upload_service.create_upload_task(
                db, tenant, "same.safetensors", size, size
            )

        bad = await upload_service.create_upload_task(
            db, tenant, "bad.safetensors", size, size
        )
        await upload_service.upload_chunk(db, tenant, bad.task_id, 0, bad_content)
        await db.commit()
        with pytest.raises(ValueError, match="SHA256"):
            await upload_service.complete_upload(
                db, tenant, bad.task_id, "0" * 64
            )
        assert not (root / "tnt_upload" / "models" / "bad.safetensors").exists()
        assert Path(model.model_path).read_bytes() == good_content


async def test_concurrent_upload_init_respects_quota(env, monkeypatch):
    factory, tenant_id, root = env
    async with factory() as db:
        tenant = await _tenant(db, tenant_id)
        tenant.storage_quota_gb = 1
        await db.commit()

    # 构造已提交记录占 1GB-(最小分片+8 字节)，使第一个任务通过、第二个任务超配额。
    async with factory() as db:
        db.add(TenantModel(
            tenant_id=tenant_id,
            model_name="existing.safetensors",
            served_model_name="existing",
            model_path=str(root / "existing"),
            model_format="safetensors",
            file_size_bytes=1024**3 - upload_service.MIN_CHUNK_SIZE - 8,
        ))
        await db.commit()

    async def init(name):
        async with factory() as db:
            tenant = await _tenant(db, tenant_id)
            task = await upload_service.create_upload_task(
                db, tenant, name, upload_service.MIN_CHUNK_SIZE, upload_service.MIN_CHUNK_SIZE
            )
            await db.commit()
            return task.task_id

    results = await asyncio.gather(init("a.safetensors"), init("b.safetensors"), return_exceptions=True)
    successes = [r for r in results if isinstance(r, str)]
    failures = [r for r in results if isinstance(r, ValueError)]
    assert len(successes) == 1
    assert len(failures) == 1


async def test_delete_model_protects_service_and_shared_path(env):
    factory, tenant_id, root = env
    model_dir = root / "tnt_upload" / "models" / "shared"
    model_dir.mkdir(parents=True)
    (model_dir / "model.safetensors").write_bytes(b"weights")
    async with factory() as db:
        model = TenantModel(
            tenant_id=tenant_id,
            model_name="shared",
            served_model_name="shared",
            model_path=str(model_dir),
            model_format="safetensors",
            file_size_bytes=7,
        )
        db.add(model)
        await db.flush()
        service = DeployedService(
            tenant_id=tenant_id,
            model_id=model.id,
            service_name="svc",
            engine_type="vllm",
            deploy_params={},
            status=ServiceStatus.STOPPED,
        )
        db.add(service)
        await db.commit()
        with pytest.raises(ValueError, match="服务记录引用"):
            await upload_service.delete_model(db, await _tenant(db, tenant_id), model.id)
        await db.delete(service)
        await db.commit()

        second = TenantModel(
            tenant_id=tenant_id,
            model_name="shared-copy",
            served_model_name="shared",
            model_path=str(model_dir),
            model_format="safetensors",
            file_size_bytes=7,
        )
        db.add(second)
        await db.commit()
        await upload_service.delete_model(db, await _tenant(db, tenant_id), model.id)
        assert model_dir.exists()
        await upload_service.delete_model(db, await _tenant(db, tenant_id), second.id)
        assert not model_dir.exists()

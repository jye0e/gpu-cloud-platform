from datetime import datetime, timedelta, timezone

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.core.auth import generate_access_token, hash_token
from app.main import app
from app.models import AuditLog, Base, DeployedService, ServiceStatus, Tenant, TenantModel, TenantStatus


@pytest.fixture
async def client(tmp_path, monkeypatch):
    db_path = tmp_path / "auth.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with session_factory() as session:
        tenant = Tenant(
            tenant_id="tnt_auth_test",
            name="认证测试租户",
            api_key_hash=hash_token("sk_valid_test_key"),
            status=TenantStatus.ACTIVE,
            credential_version=0,
        )
        session.add(tenant)
        await session.commit()

    async def override_db():
        async with session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    from app.database import get_db
    app.dependency_overrides[get_db] = override_db
    monkeypatch.setattr(settings, "ADMIN_TOKEN", "x" * 40)
    monkeypatch.setattr(settings, "JWT_SECRET_KEY", "test-secret-" + "y" * 30)
    monkeypatch.setattr(settings, "GATEWAY_RATE_LIMIT", 10000)
    test_client = TestClient(app, raise_server_exceptions=True)
    yield test_client, session_factory
    test_client.close()
    app.dependency_overrides.clear()
    await engine.dispose()


def test_api_key_and_jwt_authenticate(client):
    http, _ = client
    response = http.get(
        "/api/tenant/resource_overview",
        headers={"Authorization": "Bearer sk_valid_test_key"},
    )
    assert response.status_code == 200

    login = http.post("/api/auth/login", json={"api_key": "sk_valid_test_key"})
    assert login.status_code == 200
    token = login.json()["access_token"]
    payload = jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])
    assert "api_key" not in payload
    assert payload["credential_version"] == 0

    response = http.get(
        "/api/tenant/resource_overview", headers={"Authorization": f"Bearer {token}"}
    )
    assert response.status_code == 200


def test_old_jwt_with_api_key_is_rejected(client):
    http, _ = client
    old_token = jwt.encode(
        {
            "tenant_id": "tnt_auth_test",
            "api_key": "sk_valid_test_key",
            "exp": datetime.now(timezone.utc) + timedelta(hours=1),
        },
        settings.JWT_SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM,
    )
    response = http.get(
        "/api/tenant/resource_overview", headers={"Authorization": f"Bearer {old_token}"}
    )
    assert response.status_code == 401


def test_admin_never_returns_api_key_and_rotation_revokes_jwt(client):
    http, session_factory = client
    headers = {"X-Admin-Token": settings.ADMIN_TOKEN}
    created = http.post(
        "/admin/tenants",
        headers=headers,
        json={"name": "新建租户"},
    )
    assert created.status_code == 200
    body = created.json()
    assert body["api_key"].startswith("sk_")
    assert "access_token" not in body
    tenant_id = body["tenant_id"]

    listing = http.get("/admin/tenants", headers=headers)
    assert listing.status_code == 200
    assert all("api_key" not in item for item in listing.json())

    login = http.post("/api/auth/login", json={"api_key": body["api_key"]})
    jwt_token = login.json()["access_token"]
    rotated = http.post(f"/admin/tenants/{tenant_id}/rotate-key", headers=headers)
    assert rotated.status_code == 200
    new_key = rotated.json()["api_key"]
    assert new_key != body["api_key"]

    old_key_response = http.post("/api/auth/login", json={"api_key": body["api_key"]})
    assert old_key_response.status_code == 401
    old_jwt_response = http.get(
        "/api/tenant/resource_overview", headers={"Authorization": f"Bearer {jwt_token}"}
    )
    assert old_jwt_response.status_code == 401
    new_login = http.post("/api/auth/login", json={"api_key": new_key})
    assert new_login.status_code == 200

    bad_admin = http.get("/admin/tenants", headers={"X-Admin-Token": "wrong"})
    assert bad_admin.status_code == 403


@pytest.mark.asyncio
async def test_audit_uses_request_ip_and_does_not_store_secret(client):
    http, session_factory = client
    response = http.post(
        "/admin/tenants",
        headers={"X-Admin-Token": settings.ADMIN_TOKEN},
        json={"name": "审计租户"},
    )
    assert response.status_code == 200

    async with session_factory() as session:
        rows = (await session.execute(
            select(AuditLog).where(AuditLog.action == "admin.tenant.create")
        )).scalars().all()
        assert rows
        assert rows[-1].ip_address == "testclient"
        assert "api_key" not in rows[-1].detail
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["X-Frame-Options"] == "DENY"


async def test_deleted_tenants_filtered_and_blocked_by_resources(client):
    http, session_factory = client
    headers = {"X-Admin-Token": settings.ADMIN_TOKEN}

    def create(name):
        resp = http.post("/admin/tenants", headers=headers, json={"name": name})
        assert resp.status_code == 200
        return resp.json()

    keep = create("保留租户")
    gone = create("待删租户")
    blocked = create("有服务租户")

    # 无资源租户可正常软删除，且默认列表不再显示
    assert http.patch(
        f"/admin/tenants/{gone['tenant_id']}/status?new_status=deleted", headers=headers
    ).status_code == 200
    visible = http.get("/admin/tenants", headers=headers).json()
    assert gone["tenant_id"] not in {t["tenant_id"] for t in visible}
    assert keep["tenant_id"] in {t["tenant_id"] for t in visible}
    all_tenants = http.get(
        "/admin/tenants?include_deleted=true", headers=headers
    ).json()
    assert gone["tenant_id"] in {t["tenant_id"] for t in all_tenants}

    # 有服务记录的租户删除被 409 拦截
    async with session_factory() as session:
        result = await session.execute(
            select(Tenant).where(Tenant.tenant_id == blocked["tenant_id"])
        )
        tenant = result.scalar_one()
        model = TenantModel(
            tenant_id=tenant.id,
            model_name="m.safetensors",
            served_model_name="m",
            model_path="unused",
            model_format="safetensors",
            file_size_bytes=1,
        )
        session.add(model)
        await session.flush()
        session.add(DeployedService(
            tenant_id=tenant.id,
            model_id=model.id,
            service_name="svc",
            engine_type="vllm",
            deploy_params={},
            status=ServiceStatus.RUNNING,
        ))
        await session.commit()

    resp = http.patch(
        f"/admin/tenants/{blocked['tenant_id']}/status?new_status=deleted",
        headers=headers,
    )
    assert resp.status_code == 409
    assert "服务记录" in resp.json()["detail"]

    still_visible = http.get("/admin/tenants", headers=headers).json()
    assert blocked["tenant_id"] in {t["tenant_id"] for t in still_visible}


def test_production_rejects_insecure_config(monkeypatch):
    from app.config import Settings

    insecure = Settings(
        ENVIRONMENT="production",
        DATABASE_URL="sqlite+aiosqlite:///./data/test.db",
        REDIS_URL="",
        JWT_SECRET_KEY="short",
        ADMIN_TOKEN="",
    )
    with pytest.raises(RuntimeError) as exc:
        insecure.validate_security()
    message = str(exc.value)
    assert "JWT_SECRET_KEY" in message
    assert "ADMIN_TOKEN" in message
    assert "PostgreSQL" in message
    assert "REDIS_URL" in message

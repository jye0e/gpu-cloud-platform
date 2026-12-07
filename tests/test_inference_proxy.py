import asyncio
from types import SimpleNamespace

import httpx
import pytest

from app.models import DeployedService, ServiceStatus, TenantModel
from app.services import inference_service


def _service():
    return DeployedService(
        id=1,
        tenant_id=1,
        model_id=1,
        service_name="svc",
        engine_type="vllm",
        status=ServiceStatus.RUNNING,
        service_port=28000,
        node_ip="127.0.0.1",
        deploy_params={},
        model=TenantModel(
            id=1,
            tenant_id=1,
            model_name="display-name",
            served_model_name="actual-served-name",
            model_path="/tmp/model",
            model_format="safetensors",
            file_size_bytes=1,
        ),
    )


def test_inference_path_allowlist():
    assert inference_service.validate_inference_path("/v1/chat/completions") == "/v1/chat/completions"
    with pytest.raises(ValueError):
        inference_service.validate_inference_path("/v1/../admin/tenants")
    with pytest.raises(ValueError):
        inference_service.validate_inference_path("/v1/engines")
    with pytest.raises(ValueError):
        inference_service.validate_inference_path("http://evil/v1/models")


def test_forward_headers_remove_credentials_and_hop_headers():
    headers = {
        "Authorization": "Bearer secret",
        "X-Admin-Token": "admin-secret",
        "Host": "public.example",
        "Connection": "keep-alive",
        "Content-Length": "99",
        "Accept": "application/json",
    }
    forwarded = inference_service._forward_headers(headers, "POST")
    assert "authorization" not in {k.lower() for k in forwarded}
    assert "x-admin-token" not in {k.lower() for k in forwarded}
    assert "host" not in {k.lower() for k in forwarded}
    assert forwarded["Accept"] == "application/json"


async def test_non_stream_forwards_status_and_rewrites_model(monkeypatch):
    captured = {}

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def request(self, **kwargs):
            captured.update(kwargs)
            request = httpx.Request("POST", kwargs["url"])
            return httpx.Response(
                400, json={"error": "bad request"}, request=request,
                headers={"content-type": "application/json", "content-length": "30"},
            )

    monkeypatch.setattr(inference_service.httpx, "AsyncClient", Client)
    monkeypatch.setattr(
        inference_service, "update_service_activity", lambda *args: asyncio.sleep(0)
    )
    response = await inference_service.proxy_inference_request(
        db=None,
        tenant=SimpleNamespace(tenant_id="tnt"),
        service=_service(),
        path="/v1/chat/completions",
        method="POST",
        body=b'{"model":"wrong","messages":[]}',
        headers={"Authorization": "secret", "Content-Type": "application/json"},
    )
    assert response.status_code == 400
    assert b"actual-served-name" in captured["content"]
    assert "authorization" not in {k.lower() for k in captured["headers"]}


async def test_stream_forwards_sse_and_error_event(monkeypatch):
    class Stream:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_bytes(self):
            yield b"data: {\"choices\":[]}\n\n"
            raise httpx.ReadError("upstream disconnected")

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, *args, **kwargs):
            return Stream()

    monkeypatch.setattr(inference_service.httpx, "AsyncClient", Client)
    monkeypatch.setattr(
        inference_service, "update_service_activity", lambda *args: asyncio.sleep(0)
    )
    response = await inference_service.proxy_inference_streaming(
        db=None,
        tenant=SimpleNamespace(tenant_id="tnt"),
        service=_service(),
        path="/v1/chat/completions",
        method="POST",
        body=b'{"model":"wrong","stream":true}',
        headers={"Authorization": "secret"},
    )
    chunks = [chunk async for chunk in response.body_iterator]
    assert b"data: " in chunks[0]
    assert b'"error"' in b"".join(chunks)
    assert response.headers["x-accel-buffering"] == "no"

"""
推理代理路由
将租户的推理请求路由到对应的 vLLM 容器
支持标准 OpenAI 兼容接口，包括流式请求

路由模式:
  POST /api/tenant/inference/{service_name}/v1/chat/completions
  POST /api/tenant/inference/{service_name}/v1/completions
  GET  /api/tenant/inference/{service_name}/v1/models
  (流式) POST /api/tenant/inference/{service_name}/v1/chat/completions (stream=true)
"""

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_tenant
from app.core.logging import logger, log_audit
from app.database import get_db
from app.models import Tenant
from app.services.inference_service import (
    find_service_for_inference,
    proxy_inference,
    validate_inference_path,
    MAX_INFERENCE_BODY,
    ServiceNotReadyError,
)

router = APIRouter(prefix="/api/tenant/inference", tags=["租户-推理调用"])


@router.api_route(
    "/{service_name}/v1/{path:path}",
    methods=["GET", "POST", "PUT", "DELETE"],
    summary="推理服务代理",
    description="""
    标准 OpenAI 兼容接口代理（支持流式）。

    使用方式与 OpenAI / 火山引擎 / 阿里云完全一致：
    - POST /v1/chat/completions   对话补全
    - POST /v1/completions        文本补全
    - GET  /v1/models             模型列表
    - stream: true 时返回 SSE 流式响应

    鉴权：使用租户 API Key (Bearer Token)
    """,
)
async def inference_proxy(
    request: Request,
    service_name: str,
    path: str,
    tenant: Tenant = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
):
    # 1. 查找服务
    try:
        service = await find_service_for_inference(
            db=db, tenant=tenant, service_name=service_name
        )
    except ServiceNotReadyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    try:
        inference_path = validate_inference_path(f"/v1/{path}")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    content_length = request.headers.get("content-length")
    if content_length:
        try:
            declared_length = int(content_length)
        except ValueError:
            raise HTTPException(status_code=400, detail="非法 Content-Length") from None
        if declared_length < 0 or declared_length > MAX_INFERENCE_BODY:
            raise HTTPException(status_code=413, detail="推理请求体超过 8MB 上限")
    body_buffer = bytearray()
    async for chunk in request.stream():
        if len(body_buffer) + len(chunk) > MAX_INFERENCE_BODY:
            raise HTTPException(status_code=413, detail="推理请求体超过 8MB 上限")
        body_buffer.extend(chunk)
    body = bytes(body_buffer)
    if len(body) > MAX_INFERENCE_BODY:
        raise HTTPException(status_code=413, detail="推理请求体超过 8MB 上限")

    try:
        result = await proxy_inference(
            db=db,
            tenant=tenant,
            service=service,
            path=inference_path,
            method=request.method,
            body=body,
            headers=dict(request.headers),
        )
    except ServiceNotReadyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"推理上游不可用: {type(exc).__name__}") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.error(f"推理代理失败: {exc}", exc_info=True)
        raise HTTPException(status_code=500, detail="推理代理内部错误") from exc

    # 4. 记录审计日志
    status_code = 200
    if isinstance(result, StreamingResponse):
        status_code = 200
    else:
        status_code = result.status_code

    await log_audit(
        db, tenant.id, "inference_call",
        resource=service.service_name,
        detail={
            "path": f"/v1/{path}",
            "method": request.method,
            "status_code": status_code,
            "streaming": isinstance(result, StreamingResponse),
        },
        status_code=status_code,
    )

    # 5. 返回响应
    if isinstance(result, StreamingResponse):
        return result

    from app.services.inference_service import upstream_response_headers

    return Response(
        content=result.content,
        status_code=result.status_code,
        headers=upstream_response_headers(result.headers),
        media_type=result.headers.get("content-type"),
    )
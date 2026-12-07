"""
应用主入口
- 创建 FastAPI 应用
- 注册路由
- 配置中间件（限流、审计、CORS）
- 启动事件（数据库初始化、定时任务）
"""

import asyncio
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import text

from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware

from app.config import settings
from app.core.logging import setup_logging, logger, set_request_ip, reset_request_ip
from app.core.redis import (
    close_redis,
    get_redis,
    init_redis,
    release_lock,
    try_acquire_lock,
)
from app.database import init_db
from app.api import (
    admin_routes,
    upload_routes,
    deploy_routes,
    inference_routes,
    resource_routes,
    import_routes,
    auth_routes,
    node_routes,
)


# ==================== 限流中间件 ====================

def _client_ip(request: Request) -> str:
    """反代部署时取真实客户端 IP（nginx 覆盖写入的 X-Real-IP 不可伪造）；直连用对端 IP"""
    if settings.TRUST_PROXY_HEADERS:
        real = request.headers.get("X-Real-IP")
        if real:
            return real.strip()
        xff = request.headers.get("X-Forwarded-For")
        if xff:
            return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


class RateLimitMiddleware(BaseHTTPMiddleware):
    """
    IP 级固定窗口限流
    - Redis 模式: 跨实例全局限流（INCR + EXPIRE）
    - 内存模式: 进程内令牌桶（仅单实例可用）
    """

    def __init__(self, app, max_requests: int = 100, window_seconds: int = 60):
        super().__init__(app)
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._buckets: dict[str, list[datetime]] = {}

    async def dispatch(self, request: Request, call_next):
        # 跳过健康检查
        if request.url.path in ("/health", "/docs", "/openapi.json", "/redoc"):
            return await call_next(request)

        client_ip = _client_ip(request)

        r = get_redis()
        if r is not None:
            window_start = int(datetime.now().timestamp()) // self.window_seconds
            key = f"ratelimit:{client_ip}:{window_start}"
            try:
                async with r.pipeline(transaction=True) as pipe:
                    pipe.incr(key)
                    pipe.expire(key, self.window_seconds, nx=True)
                    count, _ = await pipe.execute()
            except Exception:
                logger.exception("Redis 限流失败")
                if settings.RATE_LIMIT_FAIL_CLOSED:
                    return Response(
                        content='{"detail":"限流服务暂时不可用"}',
                        status_code=503,
                        media_type="application/json",
                    )
                return await call_next(request)
            if count > self.max_requests:
                return self._too_many()
            return await call_next(request)

        now = datetime.now(timezone.utc)
        hits = [
            timestamp for timestamp in self._buckets.get(client_ip, [])
            if (now - timestamp).total_seconds() < self.window_seconds
        ]
        if len(hits) >= self.max_requests:
            self._buckets[client_ip] = hits
            return self._too_many()
        hits.append(now)
        self._buckets[client_ip] = hits
        if len(self._buckets) > 10000:
            self._buckets = {
                ip: values for ip, values in self._buckets.items()
                if values and (now - values[-1]).total_seconds() < self.window_seconds
            }
        return await call_next(request)

    def _too_many(self) -> Response:
        return Response(
            content='{"detail": "请求过于频繁，请稍后再试"}',
            status_code=429,
            media_type="application/json",
            headers={"Retry-After": str(self.window_seconds)},
        )


# ==================== 审计日志中间件 ====================

class AuditMiddleware(BaseHTTPMiddleware):
    """记录所有请求的访问日志"""

    async def dispatch(self, request: Request, call_next):
        start_time = datetime.now(timezone.utc)
        ip = _client_ip(request)
        token = set_request_ip(ip)
        try:
            response = await call_next(request)
            duration_ms = (datetime.now(timezone.utc) - start_time).total_seconds() * 1000
            logger.info(
                f"{request.method} {request.url.path} | "
                f"status={response.status_code} | "
                f"duration={duration_ms:.1f}ms | ip={ip}"
            )
            response.headers.setdefault("X-Content-Type-Options", "nosniff")
            response.headers.setdefault("X-Frame-Options", "DENY")
            response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data: blob:; connect-src 'self'; frame-ancestors 'none'",
            )
            return response
        finally:
            reset_request_ip(token)


# ==================== 应用生命周期 ====================

@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期管理"""
    settings.validate_security()
    setup_logging()
    logger.info("=" * 60)
    logger.info("云端硬件托管·租户自助模型部署平台 启动中...")
    logger.info(f"监听地址: {settings.APP_HOST}:{settings.APP_PORT}")
    logger.info(f"调试模式: {settings.APP_DEBUG}")
    logger.info(f"存储根目录: {settings.STORAGE_ROOT}")
    logger.info(f"vLLM 镜像: {settings.VLLM_IMAGE}")
    logger.info("=" * 60)

    # 初始化数据库
    await init_db()
    logger.info("数据库初始化完成")

    # 初始化 Redis（未配置则使用进程内存实现）
    await init_redis()

    # 节点角色：不参与选主/闲置检查，只上报心跳
    if settings.NODE_ROLE == "node":
        from app.services.node_service import heartbeat_loop

        heartbeat_task = asyncio.create_task(heartbeat_loop())
        logger.info(
            f"节点角色启动完成 | name={settings.node_name} agent_port={settings.NODE_AGENT_PORT}"
        )
        yield
        heartbeat_task.cancel()
        await close_redis()
        logger.info("节点已关闭")
        return

    # 启动定时任务（闲置服务休眠检查 + 节点心跳超时标记，Redis 模式下选主执行）
    async def idle_check_loop():
        while True:
            await asyncio.sleep(300)  # 每 5 分钟检查一次
            # 选主：TTL 240s < 间隔 300s，leader 崩溃后锁会先于下一轮过期
            # 选主也依赖 Redis，异常必须留在循环内，否则定时任务静默停摆
            token = None
            try:
                token = await try_acquire_lock("leader:idle_check", ttl=240)
                if token is None:
                    continue  # 其他实例持有本轮检查权
                from app.database import async_session_factory
                from app.services.resource_service import sleep_idle_services
                from app.services.node_service import mark_stale_nodes
                from app.services.import_service import recover_expired_tasks
                from app.services.heal_service import heal_failed_services

                async with async_session_factory() as db:
                    await sleep_idle_services(db)
                    await mark_stale_nodes(db)
                    healed = await heal_failed_services(db)
                    await db.commit()
                recovered = await recover_expired_tasks()
                if recovered:
                    logger.warning(f"回收过期导入任务 | count={recovered}")
                if healed:
                    logger.warning(f"故障自愈重启 | count={healed}")
            except Exception as e:
                logger.error(f"闲置检查任务异常: {e}")
            finally:
                if token:
                    await release_lock("leader:idle_check", token)

    idle_task = asyncio.create_task(idle_check_loop())
    logger.info("定时任务已启动（闲置服务休眠检查）")

    yield

    # 关闭
    idle_task.cancel()
    await close_redis()
    logger.info("平台已关闭")


# ==================== 创建应用 ====================

app = FastAPI(
    docs_url=None if settings.ENVIRONMENT == "production" else "/docs",
    redoc_url=None if settings.ENVIRONMENT == "production" else "/redoc",
    openapi_url=None if settings.ENVIRONMENT == "production" else "/openapi.json",
    title="云端硬件托管·租户自助模型部署平台",
    description="""
    ## 云厂商模式 GPU 算力托管平台

    对标火山引擎、阿里云 GPU 托管服务模式。

    ### 核心能力
    - **自主模型上传**：分片上传、断点续传、格式校验
    - **自主模型部署**：一键部署、自动容器调度、GPU 分配
    - **自主服务管理**：启停、查询、调试
    - **标准推理接口**：OpenAI 兼容 API

    ### 鉴权方式
    所有租户接口使用 `Authorization: Bearer <token>` 鉴权。
    """,
    version="1.0.0",
    lifespan=lifespan,
)

# 中间件
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Admin-Token", "X-Request-ID"],
)
app.add_middleware(AuditMiddleware)
app.add_middleware(
    RateLimitMiddleware,
    max_requests=settings.GATEWAY_RATE_LIMIT,
    window_seconds=60,
)

# 注册路由
app.include_router(auth_routes.router)
app.include_router(admin_routes.router)
app.include_router(upload_routes.router)
app.include_router(deploy_routes.router)
app.include_router(inference_routes.router)
app.include_router(resource_routes.router)
app.include_router(import_routes.router)
app.include_router(node_routes.router)


# 健康检查
@app.get("/health", tags=["系统"], summary="健康检查")
async def health_check():
    return {"status": "ok", "timestamp": datetime.now(timezone.utc).isoformat()}


@app.get("/ready", tags=["系统"], summary="就绪检查")
async def readiness_check():
    from app.database import engine

    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception:
        return Response(
            content='{"status":"not_ready"}', status_code=503,
            media_type="application/json",
        )
    return {"status": "ready"}


# SSE 测试端点
@app.get("/test-sse", tags=["系统"], summary="SSE 流测试")
async def test_sse():
    from starlette.responses import StreamingResponse
    import asyncio

    async def generate():
        yield "data: {\"message\": \"hello\"}\n\n"
        await asyncio.sleep(0.5)
        yield "data: {\"message\": \"world\"}\n\n"
        await asyncio.sleep(0.5)
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        },
    )


# ==================== 前端静态文件托管 ====================
# 构建后的前端产物放在 web/dist 目录下，由 FastAPI 直接托管
# PyInstaller 打包后（frozen）从 _MEIPASS 解包目录中定位 web/dist
def _get_web_dist() -> Path:
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    else:
        base = Path(__file__).resolve().parent.parent
    return base / "web" / "dist"


_web_dist = _get_web_dist()
if _web_dist.exists():
    app.mount("/assets", StaticFiles(directory=_web_dist / "assets"), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_spa(full_path: str):
        """SPA 回退：所有非 API 路径返回 index.html"""
        # 如果是 API 路径，不走这里
        if full_path.startswith(("api/", "admin/", "health", "docs", "openapi", "redoc")):
            return Response(status_code=404, content="Not Found")
        # 查找静态文件，URL 解码后的路径不得逃逸构建目录；根路径直接回退 index.html
        from app.core.paths import safe_resolve, UnsafePathError

        file_path = None
        if full_path:
            try:
                file_path = safe_resolve(_web_dist, full_path)
            except UnsafePathError:
                return Response(status_code=404, content="Not Found")
        if file_path is not None and file_path.is_file():
            return FileResponse(file_path)
        # SPA 回退到 index.html
        index = _web_dist / "index.html"
        if index.exists():
            return Response(content=index.read_text(encoding="utf-8"), media_type="text/html")
        return Response(status_code=404, content="Frontend not built. Run 'npm run build' in web/ directory.")


@app.get("/", tags=["系统"], summary="系统信息")
async def root():
    return {
        "name": "云端硬件托管·租户自助模型部署平台",
        "version": "1.0.0",
        "docs": "/docs",
        "health": "/health",
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "app.main:app",
        host=settings.APP_HOST,
        port=settings.APP_PORT,
        reload=settings.APP_DEBUG,
    )

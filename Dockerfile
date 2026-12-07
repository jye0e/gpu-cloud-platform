# ===============================================
# 阶段一：构建前端
# ===============================================
FROM node:20-alpine AS frontend-builder

WORKDIR /app/web

# 利用 Docker 缓存层：先复制依赖定义文件
COPY web/package.json web/package-lock.json ./
RUN npm ci --registry=https://registry.npmmirror.com

# 复制前端源码并构建
COPY web/ ./
RUN npm run build

# ===============================================
# 阶段二：构建 Python 依赖（编译工具不进入运行镜像）
# ===============================================
FROM python:3.11-slim AS python-wheels

WORKDIR /app

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        build-essential \
        && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip wheel --no-cache-dir --wheel-dir /wheels \
        -r requirements.txt \
        -i https://pypi.tuna.tsinghua.edu.cn/simple

# ===============================================
# 阶段三：运行后端（精简生产镜像）
# ===============================================
FROM python:3.11-slim

LABEL maintainer="GPU Cloud Platform"
LABEL description="云端硬件托管·租户自助模型部署平台"

WORKDIR /app

# python-magic 运行时依赖；其余 Python 构建工具仅存在于 python-wheels 阶段
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        libmagic1 \
        && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
COPY --from=python-wheels /wheels /tmp/wheels
RUN pip install --no-cache-dir --no-index \
        --find-links=/tmp/wheels -r requirements.txt && \
    rm -rf /tmp/wheels

# 复制后端代码、启动迁移和运维数据迁移脚本
COPY app/ ./app/
COPY alembic.ini ./alembic.ini
COPY alembic/ ./alembic/
COPY scripts/ ./scripts/

# 复制构建好的前端产物
COPY --from=frontend-builder /app/web/dist ./web/dist

# 创建数据与日志目录
RUN mkdir -p /app/data /app/logs /data/models

# 未显式配置时仅用于本机开发；生产由 Compose 强制注入安全配置。
# 特别地，镜像不再内置 JWT_SECRET_KEY。
ENV ENVIRONMENT=development \
    APP_HOST=0.0.0.0 \
    APP_PORT=8000 \
    APP_DEBUG=false \
    DATABASE_URL=sqlite+aiosqlite:///./data/gpu_cloud.db \
    STORAGE_ROOT=/data/models \
    LOG_DIR=./logs \
    IMAGE_MIRROR_PREFIX= \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

EXPOSE 8000

# /ready 会执行数据库 SELECT 1；启动迁移期间不计为就绪。
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/ready', timeout=5)" || exit 1

# 启动命令
CMD ["python", "-m", "app.main"]

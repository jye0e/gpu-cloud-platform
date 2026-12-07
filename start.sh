#!/bin/bash
# ============================================
# 源码/虚拟环境启动脚本（容器部署请使用 Compose）
# ============================================

set -e

echo "========================================"
echo "  云端硬件托管·租户自助模型部署平台"
echo "========================================"

# 检查 Python
if ! command -v python3 &> /dev/null; then
    echo "[ERROR] 未找到 Python3，请先安装"
    exit 1
fi

# 检查 Docker（本机推理容器管理需要）
if ! command -v docker &> /dev/null; then
    echo "[ERROR] 未找到 Docker，请先安装"
    exit 1
fi

# 检查 nvidia-smi
if ! command -v nvidia-smi &> /dev/null; then
    echo "[WARNING] 未找到 nvidia-smi，GPU 功能将不可用"
fi

# 首次只生成配置模板，不使用空密钥继续启动。
if [ ! -f .env ]; then
    cp .env.example .env
    echo "[ERROR] 已从 .env.example 创建 .env。请填写 JWT_SECRET_KEY、ADMIN_TOKEN、"
    echo "        DATABASE_URL、REDIS_URL（集群/生产）等配置后重新运行本脚本。"
    exit 1
fi

# 创建虚拟环境（如果不存在）
if [ ! -d "venv" ]; then
    echo "[INFO] 创建虚拟环境..."
    python3 -m venv venv
fi

# 激活虚拟环境
source venv/bin/activate

# 安装依赖
echo "[INFO] 检查依赖..."
pip install -r requirements.txt -q

# 创建必要目录
mkdir -p data logs

echo "[INFO] 启动服务..."
echo "[INFO] 存活检查: http://127.0.0.1:8000/health"
echo "[INFO] 就绪检查（含数据库）: http://127.0.0.1:8000/ready"
echo "[INFO] 生产模式会强制 PostgreSQL、Redis、强密钥、关闭 DEBUG 和明确 CORS。"
echo "========================================"

# 在安装依赖后校验显式密钥；生产配置同时执行应用的完整 fail-fast 校验。
python - <<'PY'
import sys
from app.config import settings

if not settings.JWT_SECRET_KEY or not settings.ADMIN_TOKEN:
    print("[ERROR] 请先在 .env 填写 JWT_SECRET_KEY 和 ADMIN_TOKEN")
    sys.exit(1)
if not settings.DATABASE_URL:
    print("[ERROR] 请在 .env 配置 DATABASE_URL；开发可用 SQLite，生产必须用 PostgreSQL")
    sys.exit(1)
if settings.ENVIRONMENT == "production":
    from urllib.parse import urlsplit

    pg = urlsplit(settings.DATABASE_URL)
    redis = urlsplit(settings.REDIS_URL)
    if pg.scheme != "postgresql+asyncpg" or not pg.password:
        print("[ERROR] 生产 DATABASE_URL 必须为带密码的 postgresql+asyncpg 连接串")
        sys.exit(1)
    if redis.scheme not in {"redis", "rediss"} or not redis.password:
        print("[ERROR] 生产 REDIS_URL 必须为带密码的 redis/rediss 连接串")
        sys.exit(1)
    settings.validate_security()
elif len(settings.JWT_SECRET_KEY) < 32 or len(settings.ADMIN_TOKEN) < 32:
    print("[WARNING] 开发模式密钥较短，不得用于公网或生产环境")
PY

# 使用应用配置启动，避免 uvicorn 命令行默认 host/port 覆盖 .env。
python run.py

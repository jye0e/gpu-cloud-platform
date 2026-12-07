"""
应用配置模块
从 .env 文件加载配置，提供全局配置实例
"""

import platform
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """全局配置"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- 服务配置 ---
    ENVIRONMENT: str = "development"  # development / production / test
    APP_HOST: str = "0.0.0.0"
    APP_PORT: int = 8000
    APP_DEBUG: bool = False

    # --- JWT 配置 ---
    JWT_SECRET_KEY: str = "change-me-in-production"
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRE_HOURS: int = 24

    # --- 管理端 ---
    ADMIN_TOKEN: str = ""

    # --- 浏览器跨域（逗号分隔；同源部署不需要把本站加入 CORS） ---
    CORS_ALLOW_ORIGINS: str = "http://localhost:5173,http://127.0.0.1:5173"
    RATE_LIMIT_FAIL_CLOSED: bool = False

    # --- 数据库 ---
    DATABASE_URL: str = "sqlite+aiosqlite:///./data/gpu_cloud.db"

    # --- Redis（集群部署必须配置；留空则使用进程内存实现，仅支持单实例） ---
    REDIS_URL: str = ""

    # --- 存储配置 ---
    STORAGE_ROOT: str = "./data/models"
    # Docker daemon（宿主机）视角的存储根路径；集群部署时节点将 NFS 挂载到该路径。
    # 留空 = 与 STORAGE_ROOT 相同（单机部署语义，Docker bind mount 源直接用应用路径）
    HOST_STORAGE_ROOT: str = ""

    # --- Docker 配置 ---
    DOCKER_SOCKET: str = "unix:///var/run/docker.sock"

    # --- 集群节点配置 ---
    # control = 控制面（调度/路由）；node = 计算节点（接收内部 API 调用，心跳上报）
    NODE_ROLE: str = "control"
    # 本节点名称（心跳注册用，留空自动取 hostname）
    NODE_NAME: str = ""
    # 节点角色必填：本机对控制面/其他节点可达的 IP
    NODE_IP: str = ""
    # 节点内部 API 监听端口（与主应用同进程）
    NODE_AGENT_PORT: int = 8100
    # 推理容器端口绑定地址：单机回环；集群节点应设为节点内网 IP。
    # 控制面访问节点使用 NODE_IP，不依赖此地址。
    NODE_INFERENCE_BIND_IP: str = "127.0.0.1"
    # 健康检查从 Docker 宿主机访问发布端口的地址；容器化节点通常需 host.docker.internal 或节点 IP。
    NODE_HEALTH_CHECK_HOST: str = "127.0.0.1"
    # 节点回连控制面的地址
    CONTROL_PLANE_URL: str = "http://127.0.0.1:8000"
    # 节点内部接口鉴权 Token（未配置则内部接口拒绝所有请求）
    INTERNAL_API_TOKEN: str = ""
    # 心跳上报间隔（秒）
    HEARTBEAT_INTERVAL: int = 10

    # --- 推理引擎配置 ---
    DEFAULT_ENGINE: str = "vllm"

    # 镜像源前缀（用于国内加速，留空则使用原始地址）
    # 示例: "m.daocloud.io/docker.io/" 将 Docker Hub 镜像走 DaoCloud 代理
    IMAGE_MIRROR_PREFIX: str = "m.daocloud.io/docker.io/"

    # 各引擎默认镜像（配置中可覆盖）
    VLLM_IMAGE: str = "vllm/vllm-openai:v0.26.0"
    TENSORRT_LLM_IMAGE: str = "nvcr.io/nvidia/tensorrt-llm:latest"
    LM_DEPLOY_IMAGE: str = "openmmlab/lmdeploy:latest"
    SGLANG_IMAGE: str = "lmsysorg/sglang:latest"
    TGI_IMAGE: str = "ghcr.io/huggingface/text-generation-inference:latest"
    OLLAMA_IMAGE: str = "ollama/ollama:latest"

    # 自定义引擎镜像（由用户部署时指定，不经过镜像替换）
    CUSTOM_IMAGE: str = ""

    # --- GPU 配置 ---
    GPU_MEMORY_RESERVE_MB: int = 2048
    MAX_TENANTS_PER_GPU: int = 2
    # 单容器资源上限，防止租户通过部署参数耗尽宿主机
    MAX_CONTAINER_MEMORY_GB: float = 64
    MAX_CONTAINER_CPU: float = 16
    # 调度选卡策略：binpack = 优先填满已占用的卡（碎片最少）；spread = 优先摊开到空闲卡
    SCHEDULING_STRATEGY: str = "spread"

    # --- 故障自愈 ---
    # 窗口期内最多自动重启次数，超过后服务保持 ERROR 等人工介入
    AUTO_RESTART_MAX: int = 3
    AUTO_RESTART_WINDOW_MINUTES: int = 30

    # --- 告警 webhook（留空则仅写日志） ---
    ALERT_WEBHOOK_URL: str = ""

    # --- 默认资源配额 ---
    DEFAULT_GPU_MEMORY_UTIL: float = 0.4
    DEFAULT_MAX_MODEL_LEN: int = 4096
    DEFAULT_STORAGE_QUOTA_GB: int = 50
    DEFAULT_QPS_LIMIT: int = 10

    # --- 网关配置 ---
    GATEWAY_RATE_LIMIT: int = 100
    IDLE_TIMEOUT_MINUTES: int = 30
    # 经 nginx 等反代部署时开启：限流/审计按 X-Real-IP / X-Forwarded-For 取真实客户端 IP
    # 直连部署务必保持关闭，否则客户端可伪造该头绕过 IP 限流
    TRUST_PROXY_HEADERS: bool = False

    # --- 日志 ---
    LOG_LEVEL: str = "INFO"
    LOG_DIR: str = "./logs"

    # --- 合规模型文件扩展名 ---
    ALLOWED_MODEL_EXTENSIONS: list[str] = [
        ".safetensors",
        ".gguf",
        ".bin",
        ".pt",
        ".pth",
    ]

    @property
    def node_name(self) -> str:
        return self.NODE_NAME or platform.node()

    @property
    def project_root(self) -> Path:
        return Path(__file__).resolve().parent.parent

    @property
    def storage_path(self) -> Path:
        path = Path(self.STORAGE_ROOT)
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def log_path(self) -> Path:
        path = Path(self.LOG_DIR)
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def cors_origins(self) -> list[str]:
        return [item.strip() for item in self.CORS_ALLOW_ORIGINS.split(",") if item.strip()]

    def validate_security(self) -> None:
        if self.ENVIRONMENT == "test":
            return
        if self.NODE_ROLE not in {"control", "node"}:
            raise ValueError("NODE_ROLE 必须为 control 或 node")
        if self.SCHEDULING_STRATEGY not in {"binpack", "spread"}:
            raise ValueError("SCHEDULING_STRATEGY 必须为 binpack 或 spread")
        if self.ENVIRONMENT != "production":
            return

        errors: list[str] = []
        if len(self.JWT_SECRET_KEY) < 32 or self.JWT_SECRET_KEY == "change-me-in-production":
            errors.append("JWT_SECRET_KEY 必须设置为至少 32 字符的随机值")
        if len(self.ADMIN_TOKEN) < 32:
            errors.append("ADMIN_TOKEN 必须设置为至少 32 字符的随机值")
        if self.NODE_ROLE == "node" and len(self.INTERNAL_API_TOKEN) < 32:
            errors.append("节点角色必须设置至少 32 字符的 INTERNAL_API_TOKEN")
        if self.NODE_ROLE == "control" and self.INTERNAL_API_TOKEN and len(self.INTERNAL_API_TOKEN) < 32:
            errors.append("INTERNAL_API_TOKEN 至少需要 32 字符")
        if self.CORS_ALLOW_ORIGINS.strip() == "*":
            errors.append("CORS_ALLOW_ORIGINS 不允许为 *")
        if self.JWT_ALGORITHM not in {"HS256", "HS384", "HS512"}:
            errors.append("JWT_ALGORITHM 仅允许 HS256/HS384/HS512")
        if self.NODE_INFERENCE_BIND_IP in {"0.0.0.0", "::"}:
            errors.append("NODE_INFERENCE_BIND_IP 不允许绑定通配地址")
        if self.APP_DEBUG:
            errors.append("生产环境必须关闭 APP_DEBUG")
        if self.MAX_CONTAINER_MEMORY_GB <= 0 or self.MAX_CONTAINER_CPU <= 0:
            errors.append("容器 CPU/内存上限必须大于 0")
        if self.DATABASE_URL.startswith("sqlite"):
            errors.append("生产环境必须使用 PostgreSQL，不允许 SQLite")
        if not self.REDIS_URL:
            errors.append("生产环境必须配置 REDIS_URL")
        if "change-me" in self.DATABASE_URL or "password@" in self.DATABASE_URL:
            errors.append("DATABASE_URL 不能使用示例密码")
        if errors:
            raise RuntimeError("生产配置不安全，拒绝启动：\n- " + "\n- ".join(errors))

    def apply_mirror(self, image: str, skip_mirror: bool = False) -> str:
        """
        对镜像名应用国内镜像源前缀（仅限 Docker Hub 镜像）。
        Docker 标准规则：去除 digest 后，首段含 '.' 或 ':' 或为 localhost
        即视为完整 registry 引用，不加前缀；否则视为 Docker Hub 镜像加前缀。
        skip_mirror=True 或 IMAGE_MIRROR_PREFIX 为空: 原样返回
        """
        if skip_mirror or not self.IMAGE_MIRROR_PREFIX:
            return image

        # 如果镜像已经是完整路径（包含镜像前缀本身），直接返回
        if image.startswith(self.IMAGE_MIRROR_PREFIX):
            return image

        name = image.split("@", 1)[0]
        first_segment = name.split("/", 1)[0]
        if "." in first_segment or ":" in first_segment or first_segment == "localhost":
            return image

        # Docker Hub 镜像: 添加镜像前缀
        return self.IMAGE_MIRROR_PREFIX + image


# 全局配置单例
settings = Settings()

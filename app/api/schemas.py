"""
Pydantic 请求/响应模型定义
"""

from typing import Literal, Optional
from pydantic import BaseModel, Field, field_validator

from app.core.paths import validate_container_name


# ==================== 模型上传 ====================

class UploadFileSpec(BaseModel):
    """多文件模型中的单个文件描述"""
    name: str = Field(
        ...,
        description="模型内相对路径，如 config.json 或 model-00001-of-00002.safetensors",
        min_length=1,
        max_length=4096,
    )
    size: int = Field(..., description="文件大小（字节）", ge=0)
    sha256: Optional[str] = Field(None, description="可选：该文件的SHA256校验值")


class CreateUploadRequest(BaseModel):
    """创建上传任务"""
    model_name: str = Field(
        ...,
        description="单文件模式为文件名（含扩展名）；多文件模式为模型目录名",
        examples=["kimi-lora.safetensors"],
        min_length=1,
        max_length=256,
    )
    total_size: int = Field(..., description="全部文件总大小（字节）", gt=0)
    chunk_size: int = Field(
        default=10485760,
        description="分片大小（字节），默认10MB",
        ge=1048576,
        le=16 * 1024 * 1024,
    )
    files: Optional[list[UploadFileSpec]] = Field(
        None,
        description="多文件模型清单：分片按清单顺序的拼接字节流编号，完成时切分写入模型目录。缺省为单文件模式",
    )


class CreateUploadResponse(BaseModel):
    task_id: str
    model_name: str
    total_chunks: int
    chunk_size: int
    total_size: int
    uploaded_chunks: int = 0


class UploadStatusResponse(BaseModel):
    task_id: str
    model_name: str
    total_chunks: int
    uploaded_chunks: int
    status: str
    progress_percent: float


# ==================== 模型部署 ====================

class DeployParams(BaseModel):
    gpu_memory_utilization: float = Field(0.4, ge=0.1, le=0.95)
    max_model_len: int = Field(4096, ge=256, le=1_048_576)
    tensor_parallel_size: int = Field(1, ge=1, le=8)
    dtype: Literal["auto", "float16", "bfloat16", "float32", "half"] = "auto"
    memory_limit_gb: float = Field(16, ge=1, le=2048)
    cpu_limit: float = Field(4.0, ge=0.5, le=128)


class DeployRequest(BaseModel):
    """部署模型请求"""
    model_id: int = Field(..., gt=0)
    service_name: str = Field(..., min_length=2, max_length=128)
    engine_type: Literal[
        "vllm", "tensorrt_llm", "lmdeploy", "sglang", "tgi", "ollama", "custom"
    ] = "vllm"
    custom_image: Optional[str] = Field(
        default=None, description="自定义引擎 Docker 镜像（engine_type=custom 时必填）",
    )
    custom_entrypoint: Optional[list[str]] = Field(
        default=None, description="自定义引擎启动命令",
    )
    deploy_params: DeployParams = Field(default_factory=DeployParams)

    @field_validator("service_name")
    @classmethod
    def validate_service_name(cls, value: str) -> str:
        try:
            return validate_container_name(value)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc

    @field_validator("custom_entrypoint")
    @classmethod
    def validate_entrypoint(cls, value: Optional[list[str]]) -> Optional[list[str]]:
        if value is None:
            return None
        if len(value) > 64 or any(not item or len(item) > 4096 for item in value):
            raise ValueError("启动命令最多 64 项，每项 1-4096 字符")
        return value


class DeployResponse(BaseModel):
    service_id: int
    service_name: str
    model_name: str
    engine_type: str = "vllm"
    status: str
    gpu_device_id: Optional[str] = None
    service_port: Optional[int] = None
    inference_endpoint: Optional[str] = None


# ==================== 服务管理 ====================

class ServiceInfoResponse(BaseModel):
    service_id: int
    service_name: str
    model_name: str
    engine_type: str = "vllm"
    status: str
    gpu_device_id: Optional[str] = None
    service_port: Optional[int] = None
    inference_endpoint: Optional[str] = None
    deploy_params: dict = {}
    created_at: str
    last_active_at: str
    error_message: Optional[str] = None


class ServiceOperateRequest(BaseModel):
    """服务操作"""
    action: str = Field(..., description="操作类型: start/stop/restart/remove")
    service_id: int = Field(..., description="服务ID")


# ==================== 租户管理（管理端） ====================

class CreateTenantRequest(BaseModel):
    """创建租户"""
    name: str = Field(..., description="租户名称", max_length=128)
    gpu_memory_util: float = Field(default=0.4, ge=0.1, le=0.9)
    max_model_len: int = Field(default=4096, gt=0)
    storage_quota_gb: int = Field(default=50, gt=0)
    qps_limit: int = Field(default=10, gt=0)
    max_concurrent_services: int = Field(default=5, ge=1, description="最大并发服务数")
    gpu_device_ids: Optional[str] = Field(None, description="指定GPU ID，逗号分隔")


class CreateTenantResponse(BaseModel):
    tenant_id: str
    name: str
    api_key: str
    status: str


class RotateApiKeyResponse(BaseModel):
    tenant_id: str
    api_key: str


class UpdateTenantQuotaRequest(BaseModel):
    """更新租户资源配额"""
    gpu_memory_util: Optional[float] = Field(None, ge=0.1, le=0.9)
    max_model_len: Optional[int] = Field(None, gt=0)
    storage_quota_gb: Optional[int] = Field(None, gt=0)
    qps_limit: Optional[int] = Field(None, gt=0)
    max_concurrent_services: Optional[int] = Field(None, ge=1)
    gpu_device_ids: Optional[str] = None


class TenantInfoResponse(BaseModel):
    tenant_id: str
    name: str
    status: str
    gpu_memory_util: float
    max_model_len: int
    storage_quota_gb: int
    qps_limit: int
    max_concurrent_services: int
    gpu_device_ids: Optional[str] = None
    created_at: str

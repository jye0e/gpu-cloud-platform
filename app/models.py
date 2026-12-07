"""数据库模型定义。"""

from datetime import datetime, timezone
from enum import Enum as PyEnum

from sqlalchemy import (
    Enum,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class UTCDateTime(TypeDecorator):
    """数据库保存 naive UTC，ORM 统一返回 aware UTC，兼容 SQLite/PostgreSQL。"""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        return value

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


def enum_column(enum_type, **kwargs):
    return mapped_column(
        Enum(
            enum_type,
            native_enum=False,
            length=32,
            values_callable=lambda values: [item.value for item in values],
        ),
        **kwargs,
    )


class Base(DeclarativeBase):
    pass


class TenantStatus(PyEnum):
    ACTIVE = "active"
    SUSPENDED = "suspended"
    DELETED = "deleted"


class ServiceStatus(PyEnum):
    PENDING = "pending"
    DEPLOYING = "deploying"
    RUNNING = "running"
    STOPPED = "stopped"
    ERROR = "error"
    SLEEPING = "sleeping"


class NodeStatus(PyEnum):
    ONLINE = "online"
    UNREACHABLE = "unreachable"
    OFFLINE = "offline"


class UploadStatus(PyEnum):
    UPLOADING = "uploading"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ImportStatus(PyEnum):
    PENDING = "pending"
    DOWNLOADING = "downloading"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


class Node(Base):
    __tablename__ = "nodes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    ip: Mapped[str] = mapped_column(String(64))
    agent_port: Mapped[int] = mapped_column(Integer)
    status: Mapped[NodeStatus] = enum_column(NodeStatus, default=NodeStatus.ONLINE)
    gpu_json: Mapped[dict] = mapped_column(JSON, nullable=True)
    container_json: Mapped[list] = mapped_column(JSON, nullable=True)
    last_heartbeat: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow)


class Tenant(Base):
    __tablename__ = "tenants"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(128))
    token_hash: Mapped[str] = mapped_column(String(256), default="")
    api_key_hash: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True, index=True)
    credential_version: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[TenantStatus] = enum_column(TenantStatus, default=TenantStatus.ACTIVE)

    gpu_memory_util: Mapped[float] = mapped_column(Float, default=0.4)
    max_model_len: Mapped[int] = mapped_column(Integer, default=4096)
    storage_quota_gb: Mapped[int] = mapped_column(Integer, default=50)
    qps_limit: Mapped[int] = mapped_column(Integer, default=10)
    max_concurrent_services: Mapped[int] = mapped_column(Integer, default=5)
    gpu_device_ids: Mapped[str | None] = mapped_column(String(256), nullable=True)

    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow)

    models: Mapped[list["TenantModel"]] = relationship(back_populates="tenant", cascade="all, delete-orphan")
    services: Mapped[list["DeployedService"]] = relationship(back_populates="tenant", cascade="all, delete-orphan")
    upload_tasks: Mapped[list["UploadTask"]] = relationship(back_populates="tenant", cascade="all, delete-orphan")
    import_tasks: Mapped[list["ImportTask"]] = relationship(back_populates="tenant", cascade="all, delete-orphan")
    audit_logs: Mapped[list["AuditLog"]] = relationship(back_populates="tenant", cascade="all, delete-orphan")


class TenantModel(Base):
    __tablename__ = "tenant_models"
    __table_args__ = (
        UniqueConstraint("tenant_id", "model_name", name="uq_tenant_models_tenant_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), index=True)
    model_name: Mapped[str] = mapped_column(String(256))
    served_model_name: Mapped[str] = mapped_column(String(256))
    model_path: Mapped[str] = mapped_column(String(512))
    model_format: Mapped[str] = mapped_column(String(32))
    file_size_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    file_sha256: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)

    tenant: Mapped["Tenant"] = relationship(back_populates="models")
    services: Mapped[list["DeployedService"]] = relationship(back_populates="model")


class UploadTask(Base):
    __tablename__ = "upload_tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), index=True)
    task_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    model_name: Mapped[str] = mapped_column(String(256))
    total_chunks: Mapped[int] = mapped_column(Integer)
    uploaded_chunks: Mapped[int] = mapped_column(Integer, default=0)
    chunk_size: Mapped[int] = mapped_column(BigInteger)
    total_size: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[UploadStatus] = enum_column(UploadStatus, default=UploadStatus.UPLOADING)
    temp_dir: Mapped[str] = mapped_column(String(512))
    final_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow)

    tenant: Mapped["Tenant"] = relationship(back_populates="upload_tasks")


class ImportTask(Base):
    __tablename__ = "import_tasks"
    __table_args__ = (
        Index("ix_import_tasks_tenant_status", "tenant_id", "status"),
        Index("ix_import_tasks_lease", "status", "heartbeat_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"))
    repo_id: Mapped[str] = mapped_column(String(256))
    source: Mapped[str] = mapped_column(String(32), default="modelscope")
    model_name: Mapped[str] = mapped_column(String(256))
    status: Mapped[ImportStatus] = enum_column(ImportStatus, default=ImportStatus.PENDING)
    total_files: Mapped[int] = mapped_column(Integer, default=0)
    downloaded_files: Mapped[int] = mapped_column(Integer, default=0)
    total_size: Mapped[int] = mapped_column(BigInteger, default=0)
    downloaded_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    reserved_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    current_file: Mapped[str | None] = mapped_column(String(512), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    temp_dir: Mapped[str] = mapped_column(String(512))
    final_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    model_id: Mapped[int | None] = mapped_column(ForeignKey("tenant_models.id"), nullable=True)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    worker_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    request_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)

    tenant: Mapped["Tenant"] = relationship(back_populates="import_tasks")
    model: Mapped["TenantModel"] = relationship()


class DeployedService(Base):
    __tablename__ = "deployed_services"
    __table_args__ = (
        UniqueConstraint("tenant_id", "service_name", name="uq_services_tenant_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), index=True)
    model_id: Mapped[int] = mapped_column(ForeignKey("tenant_models.id"), index=True)
    service_name: Mapped[str] = mapped_column(String(128))
    engine_type: Mapped[str] = mapped_column(String(32), default="vllm")
    container_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    container_name: Mapped[str | None] = mapped_column(String(128), nullable=True)

    node_id: Mapped[int | None] = mapped_column(ForeignKey("nodes.id"), nullable=True, index=True)
    node_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)

    deploy_params: Mapped[dict] = mapped_column(JSON, default=dict)
    gpu_device_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    vllm_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    service_port: Mapped[int | None] = mapped_column(Integer, nullable=True)

    status: Mapped[ServiceStatus] = enum_column(ServiceStatus, default=ServiceStatus.PENDING)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_active_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    restart_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_restart_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow)

    tenant: Mapped["Tenant"] = relationship(back_populates="services")
    model: Mapped["TenantModel"] = relationship(back_populates="services")


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int | None] = mapped_column(ForeignKey("tenants.id"), nullable=True, index=True)
    action: Mapped[str] = mapped_column(String(64))
    resource: Mapped[str | None] = mapped_column(String(256), nullable=True)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, index=True)

    tenant: Mapped["Tenant"] = relationship(back_populates="audit_logs")

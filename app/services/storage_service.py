"""租户存储用量与进行中任务预留。"""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ImportStatus, ImportTask, TenantModel, UploadStatus, UploadTask


async def get_committed_storage_bytes(db: AsyncSession, tenant_db_id: int) -> int:
    result = await db.execute(
        select(func.coalesce(func.sum(TenantModel.file_size_bytes), 0)).where(
            TenantModel.tenant_id == tenant_db_id
        )
    )
    return int(result.scalar() or 0)


async def get_reserved_storage_bytes(db: AsyncSession, tenant_db_id: int) -> int:
    uploads = await db.execute(
        select(func.coalesce(func.sum(UploadTask.total_size), 0)).where(
            UploadTask.tenant_id == tenant_db_id,
            UploadTask.status == UploadStatus.UPLOADING,
        )
    )
    imports = await db.execute(
        select(func.coalesce(func.sum(ImportTask.reserved_bytes), 0)).where(
            ImportTask.tenant_id == tenant_db_id,
            ImportTask.status.in_([
                ImportStatus.PENDING,
                ImportStatus.DOWNLOADING,
            ]),
        )
    )
    return int(uploads.scalar() or 0) + int(imports.scalar() or 0)


async def ensure_storage_available(
    db: AsyncSession,
    tenant,
    required_bytes: int,
    *,
    exclude_upload_task_id: str | None = None,
    exclude_import_task_id: str | None = None,
) -> None:
    committed = await get_committed_storage_bytes(db, tenant.id)
    reserved = await get_reserved_storage_bytes(db, tenant.id)
    if exclude_upload_task_id:
        result = await db.execute(
            select(UploadTask.total_size).where(UploadTask.task_id == exclude_upload_task_id)
        )
        reserved -= int(result.scalar() or 0)
    if exclude_import_task_id:
        result = await db.execute(
            select(ImportTask.reserved_bytes).where(ImportTask.task_id == exclude_import_task_id)
        )
        reserved -= int(result.scalar() or 0)

    quota = tenant.storage_quota_gb * 1024**3
    if committed + max(reserved, 0) + required_bytes > quota:
        raise ValueError(
            f"存储空间不足：已提交 {committed / 1024**3:.2f} GB，"
            f"进行中任务预留 {max(reserved, 0) / 1024**3:.2f} GB，"
            f"本次需要 {required_bytes / 1024**3:.2f} GB，"
            f"配额 {tenant.storage_quota_gb} GB"
        )

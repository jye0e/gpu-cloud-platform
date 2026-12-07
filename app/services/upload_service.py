"""
模型上传服务
- 分片上传
- 断点续传
- 文件格式校验
- 存储隔离
"""

import os
import json
import uuid
import shutil
import hashlib
from pathlib import Path
from typing import Optional

import asyncio
import aiofiles

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.logging import logger
from app.core.paths import (
    UnsafePathError,
    remove_task_directory,
    safe_resolve,
    validate_model_name,
    validate_relative_path,
)
from app.core.redis import DistributedLock
from app.core.tenant_locks import tenant_operation_lock
from app.models import (
    ImportStatus,
    ImportTask,
    Tenant,
    TenantModel,
    UploadTask,
    UploadStatus,
)
from app.services.storage_service import ensure_storage_available


# 分片大小常量（默认 10MB）
DEFAULT_CHUNK_SIZE = 10 * 1024 * 1024

# 过小的分片会制造海量文件和元数据，完成上传时逐片扫描也会拖垮进程
MIN_CHUNK_SIZE = 1 * 1024 * 1024

# 分片大小上限：分片数据会整体读入内存，超大分片可打爆服务进程
MAX_CHUNK_SIZE = 16 * 1024 * 1024

# 50GB 默认配额按 1MB 最小分片也只有 51200 片；显式上限用于防御异常旧数据
MAX_TOTAL_CHUNKS = 100_000

# 多文件模型清单文件名（存于任务临时目录）
MANIFEST_NAME = "manifest.json"


def _expected_chunk_size(task: UploadTask, index: int) -> int:
    """计算指定索引分片的期望字节数（末片为总大小余数）"""
    offset = index * task.chunk_size
    return min(task.chunk_size, task.total_size - offset)


def _get_tenant_storage(tenant_id: str) -> Path:
    path = safe_resolve(settings.STORAGE_ROOT, f"{tenant_id}/models")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _get_tenant_temp(tenant_id: str) -> Path:
    path = safe_resolve(settings.STORAGE_ROOT, f"{tenant_id}/temp")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _task_temp_dir(task: UploadTask) -> Path:
    return Path(task.temp_dir).resolve(strict=False)


def _validate_file_extension(filename: str) -> bool:
    """校验文件扩展名是否合规"""
    ext = Path(filename).suffix.lower()
    return ext in settings.ALLOWED_MODEL_EXTENSIONS


def _get_file_format(filename: str) -> str:
    """根据扩展名获取模型格式标识"""
    ext = Path(filename).suffix.lower().lstrip(".")
    return ext


def _validate_manifest(files: list[dict]) -> None:
    """校验多文件清单：路径安全、无重复、至少一个权重文件"""
    if not files:
        raise ValueError("文件清单不能为空")

    seen = set()
    for spec in files:
        name = spec.get("name", "")
        try:
            validate_relative_path(name)
        except UnsafePathError as exc:
            raise ValueError(str(exc)) from exc
        if name in seen:
            raise ValueError(f"文件清单存在重复: {name}")
        seen.add(name)

        sha = spec.get("sha256")
        if sha is not None and (
            len(sha) != 64 or any(c not in "0123456789abcdefABCDEF" for c in sha)
        ):
            raise ValueError(f"非法的SHA256值: {name}")

    if not any(
        Path(spec["name"]).suffix.lower() in settings.ALLOWED_MODEL_EXTENSIONS
        for spec in files
    ):
        raise ValueError(
            "文件清单必须至少包含一个模型权重文件。"
            f"允许的格式: {', '.join(settings.ALLOWED_MODEL_EXTENSIONS)}"
        )


def _write_manifest(temp_dir: Path, files: list[dict]) -> None:
    """将多文件清单写入任务临时目录（分片编号 = 清单顺序拼接的字节流）"""
    path = temp_dir / MANIFEST_NAME
    path.write_text(
        json.dumps({"version": 1, "files": files}, ensure_ascii=False),
        encoding="utf-8",
    )


def _load_manifest(task: UploadTask) -> Optional[list[dict]]:
    """加载多文件清单；单文件任务返回 None"""
    path = Path(task.temp_dir) / MANIFEST_NAME
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise ValueError(f"文件清单损坏，无法完成上传: {e}")
    files = data.get("files")
    if not isinstance(files, list):
        raise ValueError("文件清单格式错误，无法完成上传")
    _validate_manifest(files)
    if sum(f["size"] for f in files) != task.total_size:
        raise ValueError("文件清单与总大小不一致，无法完成上传")
    return files


def _split_to_dir(merged_file: Path, dest_dir: Path, files: list[dict]) -> None:
    """按清单大小把合并流切分写入目标目录；中途失败由调用方清理 dest_dir"""
    with open(merged_file, "rb") as src:
        for spec in files:
            target = dest_dir / spec["name"]
            target.parent.mkdir(parents=True, exist_ok=True)
            expect_sha = (spec.get("sha256") or "").strip().lower()
            sha = hashlib.sha256() if expect_sha else None
            remaining = spec["size"]
            with open(target, "wb") as out:
                while remaining > 0:
                    data = src.read(min(1024 * 1024, remaining))
                    if not data:
                        raise ValueError(f"合并数据不足: {spec['name']}")
                    out.write(data)
                    remaining -= len(data)
                    if sha:
                        sha.update(data)
            if sha and sha.hexdigest() != expect_sha:
                raise ValueError(
                    f"文件SHA256校验失败: {spec['name']} "
                    f"预期 {expect_sha}, 实际 {sha.hexdigest()}"
                )


def _detect_dir_format(target_dir: Path) -> str:
    """根据目录内权重文件推断模型格式"""
    for f in target_dir.rglob("*"):
        ext = f.suffix.lower()
        if ext in settings.ALLOWED_MODEL_EXTENSIONS:
            return ext.lstrip(".")
    return "safetensors"


async def get_tenant_storage_usage(tenant_id: str, db: AsyncSession | None = None, tenant: Tenant | None = None) -> int:
    if db is not None and tenant is not None:
        from app.services.storage_service import get_committed_storage_bytes
        return await get_committed_storage_bytes(db, tenant.id)
    storage_path = _get_tenant_storage(tenant_id)
    return await asyncio.to_thread(_disk_storage_usage, storage_path)


def _disk_storage_usage(storage_path: Path) -> int:
    return sum(f.stat().st_size for f in storage_path.rglob("*") if f.is_file())


async def create_upload_task(
    db: AsyncSession,
    tenant: Tenant,
    model_name: str,
    total_size: int,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    files: Optional[list[dict]] = None,
) -> UploadTask:
    """
    创建分片上传任务
    租户发起上传前先调用此接口，获取 task_id 和分片方案
    files: 多文件清单（存入 manifest.json），缺省为单文件模式
    """
    if not MIN_CHUNK_SIZE <= chunk_size <= MAX_CHUNK_SIZE:
        raise ValueError(
            f"分片大小必须在 {MIN_CHUNK_SIZE // (1024 * 1024)}-"
            f"{MAX_CHUNK_SIZE // (1024 * 1024)}MB 之间"
        )
    if total_size <= 0 or total_size > tenant.storage_quota_gb * 1024**3:
        raise ValueError("文件总大小无效或超过租户存储配额")
    try:
        validate_model_name(model_name)
    except UnsafePathError as exc:
        raise ValueError(str(exc)) from exc

    if files:
        _validate_manifest(files)
        if sum(f["size"] for f in files) != total_size:
            raise ValueError("文件清单总大小与 total_size 不一致")
    elif not _validate_file_extension(model_name):
        raise ValueError(
            f"不支持的模型文件格式。允许的格式: {', '.join(settings.ALLOWED_MODEL_EXTENSIONS)}"
        )

    task_id = f"upload_{uuid.uuid4().hex[:16]}"
    async with tenant_operation_lock(tenant.tenant_id, "storage"):
        existing_model = await db.execute(
            select(TenantModel.id).where(
                TenantModel.tenant_id == tenant.id,
                TenantModel.model_name == model_name,
            )
        )
        existing_upload = await db.execute(
            select(UploadTask.id).where(
                UploadTask.tenant_id == tenant.id,
                UploadTask.model_name == model_name,
                UploadTask.status == UploadStatus.UPLOADING,
            )
        )
        existing_import = await db.execute(
            select(ImportTask.id).where(
                ImportTask.tenant_id == tenant.id,
                ImportTask.model_name == model_name,
                ImportTask.status.in_([ImportStatus.PENDING, ImportStatus.DOWNLOADING]),
            )
        )
        final_path = safe_resolve(_get_tenant_storage(tenant.tenant_id), model_name)
        if (
            existing_model.scalar_one_or_none()
            or existing_upload.scalar_one_or_none()
            or existing_import.scalar_one_or_none()
            or await asyncio.to_thread(final_path.exists)
        ):
            raise ValueError(f"目标模型已存在或有同名任务进行中: {model_name}")

        await ensure_storage_available(db, tenant, total_size)
        total_chunks = (total_size + chunk_size - 1) // chunk_size
        if total_chunks > MAX_TOTAL_CHUNKS:
            raise ValueError(f"分片数量超过上限：{MAX_TOTAL_CHUNKS}")
        temp_dir = _get_tenant_temp(tenant.tenant_id) / task_id
        await asyncio.to_thread(temp_dir.mkdir, parents=True, exist_ok=False)
        if files:
            await asyncio.to_thread(_write_manifest, temp_dir, files)

        task = UploadTask(
            tenant_id=tenant.id,
            task_id=task_id,
            model_name=model_name,
            total_chunks=total_chunks,
            uploaded_chunks=0,
            chunk_size=chunk_size,
            total_size=total_size,
            status=UploadStatus.UPLOADING,
            temp_dir=str(temp_dir),
        )
        db.add(task)
        await db.flush()

    logger.info(
        f"创建上传任务 | tenant={tenant.tenant_id} task={task_id} "
        f"model={model_name} chunks={total_chunks} size={total_size}"
    )
    return task


async def upload_chunk(
    db: AsyncSession,
    tenant: Tenant,
    task_id: str,
    chunk_index: int,
    chunk_data: bytes,
) -> UploadTask:
    """
    上传单个分片
    支持断点续传：已上传的分片会被跳过
    """
    # 查询任务
    result = await db.execute(
        select(UploadTask).where(
            UploadTask.task_id == task_id,
            UploadTask.tenant_id == tenant.id,
        )
    )
    task = result.scalar_one_or_none()

    if task is None:
        raise ValueError(f"上传任务不存在: {task_id}")

    if task.status == UploadStatus.COMPLETED:
        raise ValueError("上传任务已完成")

    if task.status == UploadStatus.FAILED:
        # 失败（大小/SHA256校验未过）可重传修复：无法定位坏分片，清空临时分片从头传
        for stale in Path(task.temp_dir).glob("chunk_*"):
            stale.unlink(missing_ok=True)
        await db.execute(
            update(UploadTask)
            .where(UploadTask.id == task.id)
            .values(uploaded_chunks=0)
        )
        task.uploaded_chunks = 0
        task.status = UploadStatus.UPLOADING
        logger.info(f"失败任务恢复重传 | task={task_id}")

    if chunk_index < 0 or chunk_index >= task.total_chunks:
        raise ValueError(f"分片索引无效: {chunk_index}, 总分片数: {task.total_chunks}")

    expected_size = _expected_chunk_size(task, chunk_index)
    if len(chunk_data) != expected_size:
        raise ValueError(
            f"分片大小不符: 索引 {chunk_index} 预期 {expected_size} 字节, "
            f"实际 {len(chunk_data)} 字节"
        )

    temp_dir = _task_temp_dir(task)
    expected_parent = _get_tenant_temp(tenant.tenant_id).resolve()
    if temp_dir.parent != expected_parent or temp_dir.name != task_id:
        raise ValueError("上传任务临时目录不安全")
    chunk_file = temp_dir / f"chunk_{chunk_index:06d}"
    if chunk_file.exists():
        if chunk_file.stat().st_size == expected_size:
            # 以磁盘为准重算进度：修复“分片已落盘但计数未持久化”导致永远凑不满的死锁
            count = 0
            for f in Path(task.temp_dir).glob("chunk_*"):
                try:
                    idx = int(f.name.split("_", 1)[1])
                except ValueError:
                    continue
                if (
                    0 <= idx < task.total_chunks
                    and f.stat().st_size == _expected_chunk_size(task, idx)
                ):
                    count += 1
            await _persist_chunk_count(db, task, count)
            await db.flush()
            logger.debug(f"分片已存在，跳过 | task={task_id} chunk={chunk_index}")
            return task
        # 半截分片：大小不符则删除后重写
        chunk_file.unlink()

    temp_chunk = temp_dir / f"chunk_{chunk_index:06d}.{uuid.uuid4().hex}.tmp"
    try:
        async with aiofiles.open(temp_chunk, "wb") as f:
            await f.write(chunk_data)
            await f.flush()
        if await asyncio.to_thread(lambda: temp_chunk.stat().st_size) != expected_size:
            raise ValueError("分片写入磁盘大小不符")
        await asyncio.to_thread(os.replace, temp_chunk, chunk_file)
    finally:
        await asyncio.to_thread(temp_chunk.unlink, missing_ok=True)

    valid_count = await asyncio.to_thread(_count_valid_chunks, task, temp_dir)
    await _persist_chunk_count(db, task, valid_count)
    await db.flush()

    logger.debug(
        f"分片上传完成 | task={task_id} chunk={chunk_index}/{task.total_chunks - 1}"
    )

    return task


async def _persist_chunk_count(db: AsyncSession, task: UploadTask, count: int) -> None:
    # 并发分片会话各自按磁盘快照重算，提交顺序不定；计数只允许单调递增，防止旧快照回退覆盖新值
    await db.execute(
        update(UploadTask)
        .where(UploadTask.id == task.id, UploadTask.uploaded_chunks < count)
        .values(uploaded_chunks=count)
    )
    task.uploaded_chunks = max(task.uploaded_chunks, count)


def _count_valid_chunks(task: UploadTask, temp_dir: Path) -> int:
    count = 0
    for index in range(task.total_chunks):
        path = temp_dir / f"chunk_{index:06d}"
        try:
            if path.stat().st_size == _expected_chunk_size(task, index):
                count += 1
        except FileNotFoundError:
            continue
    return count


def _merge_chunks(task: UploadTask, temp_dir: Path, merged_file: Path):
    digest = hashlib.sha256()
    total_written = 0
    with open(merged_file, "wb") as out_f:
        for index in range(task.total_chunks):
            chunk_file = temp_dir / f"chunk_{index:06d}"
            with open(chunk_file, "rb") as in_f:
                while data := in_f.read(1024 * 1024):
                    out_f.write(data)
                    digest.update(data)
                    total_written += len(data)
    return total_written, digest.hexdigest()


async def complete_upload(
    db: AsyncSession,
    tenant: Tenant,
    task_id: str,
    expected_sha256: Optional[str] = None,
) -> TenantModel:
    async with DistributedLock(f"upload-complete:{task_id}", ttl=3600, max_wait=120):
        return await _complete_upload_unlocked(db, tenant, task_id, expected_sha256)


async def _complete_upload_unlocked(
    db: AsyncSession,
    tenant: Tenant,
    task_id: str,
    expected_sha256: Optional[str] = None,
) -> TenantModel:
    result = await db.execute(
        select(UploadTask).where(
            UploadTask.task_id == task_id,
            UploadTask.tenant_id == tenant.id,
        )
    )
    task = result.scalar_one_or_none()

    if task is None:
        raise ValueError(f"上传任务不存在: {task_id}")
    if task.status == UploadStatus.COMPLETED and task.final_path:
        existing = await db.execute(
            select(TenantModel).where(
                TenantModel.tenant_id == tenant.id,
                TenantModel.model_name == task.model_name,
            )
        )
        model = existing.scalar_one_or_none()
        if model is not None:
            return model
    if task.status == UploadStatus.CANCELLED:
        raise ValueError("上传任务已取消")

    temp_dir = _task_temp_dir(task)
    expected_parent = _get_tenant_temp(tenant.tenant_id).resolve()
    if temp_dir.parent != expected_parent or temp_dir.name != task_id:
        raise ValueError("上传任务临时目录不安全")

    valid_count = await asyncio.to_thread(_count_valid_chunks, task, temp_dir)
    if valid_count != task.total_chunks:
        raise ValueError(f"分片不完整: {task.total_chunks - valid_count} 片缺失或大小不符")
    task.uploaded_chunks = task.total_chunks

    manifest = await asyncio.to_thread(_load_manifest, task)
    storage_path = _get_tenant_storage(tenant.tenant_id)
    final_path = safe_resolve(storage_path, task.model_name)
    if await asyncio.to_thread(final_path.exists):
        raise ValueError(f"目标模型已存在: {task.model_name}")

    merged_file = temp_dir / "merged.bin"
    try:
        total_written, file_sha256 = await asyncio.to_thread(
            _merge_chunks, task, temp_dir, merged_file
        )
        if total_written != task.total_size:
            raise ValueError(
                f"文件大小校验失败: 预期 {task.total_size}, 实际 {total_written}"
            )
        expect = (expected_sha256 or "").strip().lower()
        if expect and expect != file_sha256:
            raise ValueError(f"SHA256校验失败: 预期 {expect}, 实际 {file_sha256}")

        staging_path = storage_path / f".staging-{task_id}"
        if manifest:
            await asyncio.to_thread(staging_path.mkdir)
            await asyncio.to_thread(_split_to_dir, merged_file, staging_path, manifest)
            model_format = await asyncio.to_thread(_detect_dir_format, staging_path)
        else:
            staging_file = storage_path / f".staging-{task_id}-{task.model_name}"
            await asyncio.to_thread(os.replace, merged_file, staging_file)
            staging_path = staging_file
            model_format = _get_file_format(task.model_name)

        async with tenant_operation_lock(tenant.tenant_id, "storage"):
            duplicate = await db.execute(
                select(TenantModel.id).where(
                    TenantModel.tenant_id == tenant.id,
                    TenantModel.model_name == task.model_name,
                )
            )
            if duplicate.scalar_one_or_none() or await asyncio.to_thread(final_path.exists):
                raise ValueError(f"目标模型已存在: {task.model_name}")
            await asyncio.to_thread(os.replace, staging_path, final_path)

        model = TenantModel(
            tenant_id=tenant.id,
            model_name=task.model_name,
            served_model_name=task.model_name,
            model_path=str(final_path),
            model_format=model_format,
            file_size_bytes=total_written,
            file_sha256=file_sha256,
        )
        db.add(model)
        task.status = UploadStatus.COMPLETED
        task.final_path = str(final_path)
        await db.flush()
    except Exception as exc:
        task.status = UploadStatus.FAILED
        if isinstance(exc, ValueError):
            await db.commit()
        raise
    finally:
        await asyncio.to_thread(merged_file.unlink, missing_ok=True)
        staging = storage_path / f".staging-{task_id}"
        if await asyncio.to_thread(staging.exists):
            await asyncio.to_thread(shutil.rmtree, staging, ignore_errors=True)
        for candidate in storage_path.glob(f".staging-{task_id}-*"):
            await asyncio.to_thread(candidate.unlink, missing_ok=True)

    await asyncio.to_thread(
        remove_task_directory, temp_dir, expected_parent, task_id
    )
    logger.info(
        f"模型上传完成 | tenant={tenant.tenant_id} model={task.model_name} "
        f"size={total_written} sha256={file_sha256[:16]}..."
    )
    return model


async def get_upload_task_status(
    db: AsyncSession,
    tenant: Tenant,
    task_id: str,
) -> Optional[UploadTask]:
    """查询上传任务状态"""
    result = await db.execute(
        select(UploadTask).where(
            UploadTask.task_id == task_id,
            UploadTask.tenant_id == tenant.id,
        )
    )
    return result.scalar_one_or_none()


async def cancel_upload_task(
    db: AsyncSession,
    tenant: Tenant,
    task_id: str,
):
    """取消上传任务，清理临时文件"""
    result = await db.execute(
        select(UploadTask).where(
            UploadTask.task_id == task_id,
            UploadTask.tenant_id == tenant.id,
        )
    )
    task = result.scalar_one_or_none()

    if task is None:
        raise ValueError(f"上传任务不存在: {task_id}")

    if task.status == UploadStatus.COMPLETED:
        raise ValueError("已完成的上传任务不能取消")
    temp_dir = _task_temp_dir(task)
    parent = _get_tenant_temp(tenant.tenant_id).resolve()
    await asyncio.to_thread(remove_task_directory, temp_dir, parent, task_id)
    task.status = UploadStatus.CANCELLED
    await db.flush()
    logger.info(f"上传任务已取消 | task={task_id}")


async def delete_model(db: AsyncSession, tenant: Tenant, model_id: int) -> None:
    from app.models import DeployedService

    model = await db.scalar(
        select(TenantModel).where(
            TenantModel.id == model_id,
            TenantModel.tenant_id == tenant.id,
        )
    )
    if model is None:
        raise LookupError("模型不存在")
    refs = await db.scalar(
        select(DeployedService.id).where(DeployedService.model_id == model_id).limit(1)
    )
    if refs is not None:
        raise ValueError("模型仍被服务记录引用，请先删除相关服务（包括已停止和异常服务）")

    path = Path(model.model_path).resolve(strict=False)
    storage = _get_tenant_storage(tenant.tenant_id).resolve()
    try:
        path.relative_to(storage)
    except ValueError as exc:
        raise ValueError("模型路径越界，拒绝删除") from exc
    if path == storage:
        raise ValueError("拒绝删除模型存储根目录")

    shared = await db.scalar(
        select(TenantModel.id).where(
            TenantModel.tenant_id == tenant.id,
            TenantModel.model_path == model.model_path,
            TenantModel.id != model.id,
        ).limit(1)
    )
    if shared is None:
        await asyncio.to_thread(_delete_model_path, path)
    await db.delete(model)
    await db.flush()


def _delete_model_path(path: Path) -> None:
    if path.is_symlink():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()

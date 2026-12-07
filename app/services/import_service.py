"""模型仓库导入：安全下载、配额预留、数据库任务状态与租约恢复。"""

import asyncio
import os
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote

import httpx
from aiofiles import open as aio_open
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import logger, log_audit
from app.core.paths import (
    UnsafePathError,
    remove_task_directory,
    safe_resolve,
    validate_model_name,
    validate_repo_id,
    validate_relative_path,
)
from app.core.tenant_locks import tenant_operation_lock
from app.models import (
    AuditLog,
    ImportStatus,
    ImportTask,
    Tenant,
    TenantModel,
    UploadStatus,
    UploadTask,
    utcnow,
)
from app.database import async_session_factory
from app.services.storage_service import ensure_storage_available
from app.services.upload_service import _get_tenant_storage, _get_tenant_temp

DOWNLOAD_CONCURRENCY = 3
CHUNK_SIZE = 1024 * 1024
MAX_FILES = 10000
LEASE_SECONDS = 90
HEARTBEAT_INTERVAL = 10

MODELSCOPE_API = "https://modelscope.cn/api/v1/models"
HF_ENDPOINT = "https://huggingface.co"


@dataclass
class ImportRuntime:
    file_list: list[dict]
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    downloaded_bytes: int = 0
    files_done: int = 0
    current_file: str = ""
    total_bytes: int = 0
    worker_id: str = ""
    lease_token: str = ""
    workers: set[asyncio.Task] = field(default_factory=set)

    def cancel_workers(self):
        for worker in self.workers:
            worker.cancel()


_runtimes: dict[str, ImportRuntime] = {}


def _is_ignored_repo_path(path: str) -> bool:
    first = path.split("/", 1)[0]
    return first.startswith(".") and first not in (".", "..")


def _list_repo_files(source: str, repo_id: str) -> list[dict]:
    with httpx.Client(timeout=30) as client:
        if source == "modelscope":
            resp = client.get(
                f"{MODELSCOPE_API}/{repo_id}/repo/files",
                params={"Revision": "master"},
            )
            resp.raise_for_status()
            data = resp.json()
            if data.get("Code") != 200:
                raise ValueError(f"ModelScope 仓库不存在或不可访问: {repo_id}")
            raw_files = [
                {"path": item["Path"], "size": item.get("Size", 0) or 0}
                for item in data["Data"]["Files"]
                if item.get("Type") == "blob" and not _is_ignored_repo_path(item["Path"])
            ]
        elif source == "hf":
            resp = client.get(
                f"{HF_ENDPOINT}/api/models/{repo_id}/tree/main",
                params={"recursive": "true"},
            )
            resp.raise_for_status()
            raw_files = [
                {"path": item["path"], "size": item.get("size", 0) or 0}
                for item in resp.json()
                if item.get("type") == "blob" and not _is_ignored_repo_path(item["path"])
            ]
        else:
            raise ValueError("不支持的模型源，可选: modelscope / hf")

    if len(raw_files) > MAX_FILES:
        raise ValueError(f"仓库文件数超过上限 {MAX_FILES}")
    files: list[dict] = []
    seen: set[str] = set()
    total = 0
    for item in raw_files:
        path = item["path"]
        try:
            validate_relative_path(path)
        except UnsafePathError as exc:
            raise ValueError(f"远端仓库包含非法路径，已拒绝导入: {path!r}") from exc
        if path in seen:
            raise ValueError(f"远端仓库包含重复路径: {path}")
        size = item["size"]
        if not isinstance(size, int) or size < 0:
            raise ValueError(f"远端文件大小无效: {path}")
        seen.add(path)
        total += size
        files.append({"path": path, "size": size})
    if not files:
        raise ValueError("仓库为空或没有可下载文件")
    return files


def _download_url(source: str, repo_id: str, path: str) -> str:
    encoded_path = quote(path, safe="/")
    if source == "modelscope":
        return (
            f"{MODELSCOPE_API}/{repo_id}/repo?"
            f"Revision=master&FilePath={quote(path, safe='')}"
        )
    return f"{HF_ENDPOINT}/{repo_id}/resolve/main/{encoded_path}"


def _detect_model_format(target_dir: Path) -> str:
    for file_path in target_dir.rglob("*"):
        if file_path.suffix.lower() == ".gguf":
            return "gguf"
    return "safetensors"


def _task_dict(task: ImportTask) -> dict:
    status = task.status.value if hasattr(task.status, "value") else str(task.status)
    created = task.created_at
    speed = 0.0
    if status == ImportStatus.DOWNLOADING.value and created:
        elapsed = max((utcnow() - created).total_seconds(), 0.001)
        speed = task.downloaded_bytes / elapsed / (1024 * 1024)
    return {
        "task_id": task.task_id,
        "repo_id": task.repo_id,
        "source": task.source,
        "model_name": task.model_name,
        "status": status,
        "total_bytes": task.total_size,
        "downloaded_bytes": task.downloaded_bytes,
        "files_total": task.total_files,
        "files_done": task.downloaded_files,
        "current_file": task.current_file or "",
        "progress_percent": round(task.downloaded_bytes / task.total_size * 100, 1)
        if task.total_size > 0 else 0,
        "speed_mb_s": round(speed, 1),
        "error": task.error_message or "",
        "model_id": task.model_id,
        "created_at": created.isoformat() if created else None,
    }


async def start_import(
    db: AsyncSession,
    tenant: Tenant,
    repo_id: str,
    source: str = "modelscope",
    request_ip: str | None = None,
) -> ImportTask:
    try:
        repo_id = validate_repo_id(repo_id.strip().strip("/"))
    except UnsafePathError as exc:
        raise ValueError(str(exc)) from exc
    if source not in ("modelscope", "hf"):
        raise ValueError("不支持的模型源，可选: modelscope / hf")
    model_name = repo_id.split("/")[-1]
    try:
        validate_model_name(model_name)
    except UnsafePathError as exc:
        raise ValueError(str(exc)) from exc

    files = await asyncio.to_thread(_list_repo_files, source, repo_id)
    total_size = sum(item["size"] for item in files)
    if total_size <= 0:
        raise ValueError("仓库文件总大小未知或为 0，拒绝无配额预估的导入")

    task_id = f"import_{uuid.uuid4().hex[:16]}"
    async with tenant_operation_lock(tenant.tenant_id, "storage"):
        model_exists = await db.scalar(
            select(TenantModel.id).where(
                TenantModel.tenant_id == tenant.id,
                TenantModel.model_name == model_name,
            )
        )
        upload_exists = await db.scalar(
            select(UploadTask.id).where(
                UploadTask.tenant_id == tenant.id,
                UploadTask.model_name == model_name,
                UploadTask.status == UploadStatus.UPLOADING,
            )
        )
        import_exists = await db.scalar(
            select(ImportTask.id).where(
                ImportTask.tenant_id == tenant.id,
                ImportTask.model_name == model_name,
                ImportTask.status.in_([ImportStatus.PENDING, ImportStatus.DOWNLOADING]),
            )
        )
        final_path = safe_resolve(_get_tenant_storage(tenant.tenant_id), model_name)
        if model_exists or upload_exists or import_exists or await asyncio.to_thread(final_path.exists):
            raise ValueError(f"模型已存在或有同名任务进行中: {model_name}")

        await ensure_storage_available(db, tenant, total_size)
        temp_dir = _get_tenant_temp(tenant.tenant_id) / task_id
        await asyncio.to_thread(temp_dir.mkdir, parents=True, exist_ok=False)
        task = ImportTask(
            task_id=task_id,
            tenant_id=tenant.id,
            repo_id=repo_id,
            source=source,
            model_name=model_name,
            status=ImportStatus.PENDING,
            total_files=len(files),
            total_size=total_size,
            reserved_bytes=total_size,
            temp_dir=str(temp_dir),
            request_ip=request_ip,
        )
        db.add(task)
        await db.flush()
        await log_audit(
            db, tenant.id, "import_start", model_name,
            {"task_id": task_id, "repo_id": repo_id, "source": source},
        )

    _runtimes[task_id] = ImportRuntime(
        file_list=files, total_bytes=total_size
    )
    asyncio.create_task(_run_import(task_id))
    logger.info(f"创建导入任务 | tenant={tenant.tenant_id} task={task_id} size={total_size}")
    return task


async def _claim_task(task_id: str) -> ImportTask | None:
    worker_id = uuid.uuid4().hex
    lease_token = uuid.uuid4().hex
    now = utcnow()
    async with async_session_factory() as db:
        task = await db.scalar(select(ImportTask).where(ImportTask.task_id == task_id))
        if task is None or task.status not in (ImportStatus.PENDING, ImportStatus.DOWNLOADING):
            return None
        if task.cancel_requested:
            temp_dir = Path(task.temp_dir).resolve()
            expected_parent = temp_dir.parent
            if temp_dir.name != task.task_id or not temp_dir.name.startswith("import_"):
                raise ValueError("导入临时目录名称不安全")
            await asyncio.to_thread(
                remove_task_directory, temp_dir, expected_parent, task.task_id
            )
            task.status = ImportStatus.CANCELLED
            task.error_message = "用户取消导入"
            task.reserved_bytes = 0
            task.current_file = None
            task.worker_id = None
            task.lease_token = None
            task.completed_at = utcnow()
            await db.commit()
            return None
        if task.heartbeat_at and now - task.heartbeat_at < timedelta(seconds=LEASE_SECONDS):
            if task.worker_id and task.lease_token and task.task_id in _runtimes:
                return None
        result = await db.execute(
            update(ImportTask)
            .where(
                ImportTask.id == task.id,
                ImportTask.status.in_([ImportStatus.PENDING, ImportStatus.DOWNLOADING]),
                ImportTask.cancel_requested.is_(False),
                or_(
                    ImportTask.heartbeat_at.is_(None),
                    ImportTask.heartbeat_at <= now - timedelta(seconds=LEASE_SECONDS),
                ),
            )
            .values(
                status=ImportStatus.DOWNLOADING,
                worker_id=worker_id,
                lease_token=lease_token,
                heartbeat_at=now,
                updated_at=now,
            )
        )
        if result.rowcount != 1:
            return None
        await db.commit()
        task = await db.get(ImportTask, task.id)
        task.lease_token = lease_token
        return task


async def _heartbeat(task_id: str, runtime: ImportRuntime) -> bool:
    now = utcnow()
    async with async_session_factory() as db:
        requested = await db.scalar(
            select(ImportTask.cancel_requested).where(ImportTask.task_id == task_id)
        )
        if requested:
            runtime.cancel_event.set()
            runtime.cancel_workers()
        result = await db.execute(
            update(ImportTask)
            .where(
                ImportTask.task_id == task_id,
                ImportTask.lease_token == runtime.lease_token,
                ImportTask.status == ImportStatus.DOWNLOADING,
            )
            .values(
                heartbeat_at=now,
                downloaded_bytes=runtime.downloaded_bytes,
                downloaded_files=runtime.files_done,
                current_file=runtime.current_file,
            )
        )
        await db.commit()
        return result.rowcount == 1


async def _watch(task_id: str, runtime: ImportRuntime):
    try:
        while not runtime.cancel_event.is_set():
            await asyncio.sleep(HEARTBEAT_INTERVAL)
            if not await _heartbeat(task_id, runtime):
                runtime.cancel_event.set()
                logger.error(f"导入租约丢失，停止 worker | task={task_id}")
                runtime.cancel_workers()
                break
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(f"导入心跳异常 | task={task_id} error={exc}")


async def _download_file(
    client: httpx.AsyncClient,
    task: ImportTask,
    runtime: ImportRuntime,
    file_info: dict,
    temp_dir: Path,
):
    relative = file_info["path"]
    dest = safe_resolve(temp_dir, relative)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + f".{uuid.uuid4().hex}.part")
    url = _download_url(task.source, task.repo_id, relative)
    try:
        async with client.stream("GET", url) as response:
            response.raise_for_status()
            async with aio_open(part, "wb") as output:
                async for chunk in response.aiter_bytes(CHUNK_SIZE):
                    if runtime.cancel_event.is_set():
                        raise asyncio.CancelledError()
                    await output.write(chunk)
                    runtime.downloaded_bytes += len(chunk)
                    if runtime.downloaded_bytes > task.total_size:
                        raise ValueError("远端实际下载量超过仓库清单总大小")
        actual = await asyncio.to_thread(lambda: part.stat().st_size)
        if file_info["size"] and actual != file_info["size"]:
            raise ValueError(
                f"文件大小不一致: {relative}，预期 {file_info['size']}，实际 {actual}"
            )
        await asyncio.to_thread(os.replace, part, dest)
    finally:
        await asyncio.to_thread(part.unlink, missing_ok=True)


async def _finish_failure(task_id: str, runtime: ImportRuntime, message: str, cancelled: bool):
    async with async_session_factory() as db:
        task = await db.scalar(select(ImportTask).where(ImportTask.task_id == task_id))
        if task is None or task.lease_token != runtime.lease_token:
            return
        temp_dir = Path(task.temp_dir).resolve()
        expected_parent = temp_dir.parent
        if temp_dir.name != task_id or not temp_dir.name.startswith("import_"):
            raise ValueError("导入临时目录名称不安全")
        await asyncio.to_thread(
            remove_task_directory, temp_dir, expected_parent, task_id
        )

    async with async_session_factory() as db:
        task = await db.scalar(select(ImportTask).where(ImportTask.task_id == task_id))
        if task is None or task.lease_token != runtime.lease_token:
            return
        task.status = ImportStatus.CANCELLED if cancelled else ImportStatus.FAILED
        task.error_message = message[:4000]
        task.reserved_bytes = 0
        task.downloaded_bytes = runtime.downloaded_bytes
        task.downloaded_files = runtime.files_done
        task.current_file = None
        task.worker_id = None
        task.lease_token = None
        task.completed_at = utcnow()
        await db.commit()


async def _complete_import(task_id: str, runtime: ImportRuntime):
    async with async_session_factory() as db:
        task = await db.scalar(select(ImportTask).where(ImportTask.task_id == task_id))
        if task is None or task.lease_token != runtime.lease_token:
            raise RuntimeError("导入租约已失效，不能发布模型")
        tenant = await db.get(Tenant, task.tenant_id)
        if tenant is None:
            raise RuntimeError("租户不存在")
        temp_dir = Path(task.temp_dir).resolve()
        expected_parent = _get_tenant_temp(tenant.tenant_id).resolve()
        if temp_dir.parent != expected_parent or temp_dir.name != task_id:
            raise RuntimeError("导入临时目录不安全")
        final_path = safe_resolve(_get_tenant_storage(tenant.tenant_id), task.model_name)
        published = False

        async with tenant_operation_lock(tenant.tenant_id, "storage"):
            duplicate = await db.scalar(
                select(TenantModel.id).where(
                    TenantModel.tenant_id == tenant.id,
                    TenantModel.model_name == task.model_name,
                )
            )
            if duplicate or await asyncio.to_thread(final_path.exists):
                raise ValueError(f"目标模型已存在: {task.model_name}")
            await asyncio.to_thread(os.replace, temp_dir, final_path)
            published = True

        try:
            model = TenantModel(
                tenant_id=tenant.id,
                model_name=task.model_name,
                served_model_name=task.model_name,
                model_path=str(final_path),
                model_format=await asyncio.to_thread(_detect_model_format, final_path),
                file_size_bytes=runtime.downloaded_bytes,
            )
            db.add(model)
            await db.flush()
            task.status = ImportStatus.COMPLETED
            task.model_id = model.id
            task.final_path = str(final_path)
            task.downloaded_bytes = runtime.downloaded_bytes
            task.downloaded_files = runtime.files_done
            task.reserved_bytes = 0
            task.current_file = None
            task.error_message = None
            task.worker_id = None
            task.lease_token = None
            task.completed_at = utcnow()
            await log_audit(
                db, tenant.id, "model_import", task.model_name,
                {"task_id": task_id, "repo_id": task.repo_id, "size": runtime.downloaded_bytes},
            )
            await db.commit()
        except Exception:
            await db.rollback()
            if published and await asyncio.to_thread(final_path.exists):
                try:
                    await asyncio.to_thread(os.replace, final_path, temp_dir)
                except OSError:
                    logger.exception("导入发布失败且无法移回临时目录")
            raise


async def _run_import(task_id: str):
    runtime = _runtimes.get(task_id)
    if runtime is None:
        return
    claimed = await _claim_task(task_id)
    if claimed is None:
        _runtimes.pop(task_id, None)
        return
    task = claimed
    runtime.worker_id = task.worker_id or ""
    runtime.lease_token = task.lease_token or ""
    watcher = asyncio.create_task(_watch(task_id, runtime))
    semaphore = asyncio.Semaphore(DOWNLOAD_CONCURRENCY)

    async def worker(client: httpx.AsyncClient, file_info: dict):
        current = asyncio.current_task()
        if current:
            runtime.workers.add(current)
        try:
            async with semaphore:
                if runtime.cancel_event.is_set():
                    raise asyncio.CancelledError()
                runtime.current_file = file_info["path"]
                await _download_file(client, task, runtime, file_info, Path(task.temp_dir))
                runtime.files_done += 1
        finally:
            if current:
                runtime.workers.discard(current)

    cancelled = False
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(connect=15, read=120, write=60, pool=60),
            follow_redirects=True,
        ) as client:
            results = await asyncio.gather(
                *(worker(client, item) for item in runtime.file_list),
                return_exceptions=True,
            )
        if runtime.cancel_event.is_set() or any(
            isinstance(result, asyncio.CancelledError) for result in results
        ):
            cancelled = True
            raise asyncio.CancelledError()
        first_error = next(
            (str(result) for result in results if isinstance(result, Exception)), None
        )
        if first_error:
            raise RuntimeError(first_error)
        await _complete_import(task_id, runtime)
        logger.info(f"模型导入完成 | task={task_id}")
    except asyncio.CancelledError:
        workers = list(runtime.workers)
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        await _finish_failure(task_id, runtime, "用户取消导入", cancelled=True)
    except Exception as exc:
        logger.exception(f"模型导入失败 | task={task_id}")
        await _finish_failure(task_id, runtime, str(exc), cancelled=cancelled)
    finally:
        watcher.cancel()
        _runtimes.pop(task_id, None)


async def get_task_dict(db: AsyncSession, task_id: str, tenant: Tenant) -> dict | None:
    task = await db.scalar(
        select(ImportTask).where(
            ImportTask.task_id == task_id,
            ImportTask.tenant_id == tenant.id,
        )
    )
    return _task_dict(task) if task else None


async def list_task_dicts(db: AsyncSession, tenant: Tenant) -> list[dict]:
    tasks = (await db.execute(
        select(ImportTask)
        .where(ImportTask.tenant_id == tenant.id)
        .order_by(ImportTask.created_at.desc())
        .limit(200)
    )).scalars().all()
    return [_task_dict(task) for task in tasks]


async def request_cancel(db: AsyncSession, task_id: str, tenant: Tenant) -> dict | None:
    task = await db.scalar(
        select(ImportTask).where(
            ImportTask.task_id == task_id,
            ImportTask.tenant_id == tenant.id,
        )
    )
    if task is None:
        return None
    if task.status not in (ImportStatus.PENDING, ImportStatus.DOWNLOADING):
        raise ValueError(f"任务已结束（{task.status.value}），无法取消")
    task.cancel_requested = True
    await db.flush()
    data = _task_dict(task)
    runtime = _runtimes.get(task_id)
    if runtime:
        runtime.cancel_event.set()
        runtime.cancel_workers()
    return data


async def recover_expired_tasks() -> int:
    """回收心跳过期的任务；只清理任务专属临时目录并释放预留。"""
    cutoff = utcnow() - timedelta(seconds=LEASE_SECONDS)
    async with async_session_factory() as db:
        tasks = (await db.execute(
            select(ImportTask).where(
                ImportTask.status.in_([ImportStatus.PENDING, ImportStatus.DOWNLOADING]),
                or_(
                    ImportTask.heartbeat_at.is_(None),
                    ImportTask.heartbeat_at < cutoff,
                ),
            )
        )).scalars().all()
        recovered = 0
        for task in tasks:
            if task.status == ImportStatus.PENDING and task.created_at > cutoff:
                continue
            task.status = ImportStatus.INTERRUPTED
            task.error_message = "执行实例心跳超时，任务已中断；请重新发起导入"
            task.reserved_bytes = 0
            task.worker_id = None
            task.lease_token = None
            task.completed_at = utcnow()
            temp_dir = Path(task.temp_dir)
            if temp_dir.parent == _get_tenant_temp(
                (await db.get(Tenant, task.tenant_id)).tenant_id
            ).resolve() and temp_dir.name == task.task_id:
                await asyncio.to_thread(
                    remove_task_directory, temp_dir, temp_dir.parent, task.task_id
                )
            recovered += 1
        await db.commit()
    return recovered

"""模型存储路径、仓库名和容器名的统一安全校验。"""

import re
import shutil
from pathlib import Path
from urllib.parse import unquote


class UnsafePathError(ValueError):
    """输入可能逃逸出租户或任务目录。"""


_CONTAINER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{1,127}$")
_REPO_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def _has_control_char(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def validate_model_name(name: str, *, max_length: int = 255) -> str:
    if not isinstance(name, str):
        raise UnsafePathError("模型名称必须是字符串")
    if not name or len(name) > max_length or name != name.strip():
        raise UnsafePathError("模型名称为空、过长或首尾包含空白")
    if name in (".", "..") or _has_control_char(name):
        raise UnsafePathError("非法模型名称")
    if "/" in name or "\\" in name or any(ch in name for ch in ':*?"<>|'):
        raise UnsafePathError("模型名称不能包含路径分隔符或 Windows 保留字符")
    if name.endswith((".", " ")):
        raise UnsafePathError("模型名称不能以点或空格结尾")
    stem = name.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED:
        raise UnsafePathError("模型名称使用了系统保留名称")
    return name


def validate_relative_path(name: str, *, max_length: int = 4096) -> str:
    if not isinstance(name, str) or not name or len(name) > max_length:
        raise UnsafePathError("文件路径为空或过长")
    if "\\" in name or name.startswith("/") or _has_control_char(name):
        raise UnsafePathError(f"非法文件路径: {name!r}")

    decoded = name
    for _ in range(2):
        next_decoded = unquote(decoded)
        if next_decoded == decoded:
            break
        decoded = next_decoded
    if decoded != name:
        return validate_relative_path(decoded, max_length=max_length)

    if ":" in name:
        raise UnsafePathError(f"文件路径不能包含盘符或冒号: {name!r}")
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise UnsafePathError(f"非法文件路径: {name!r}")
    return name


def validate_repo_id(repo_id: str) -> str:
    if not isinstance(repo_id, str):
        raise UnsafePathError("模型仓库 ID 必须是字符串")
    repo_id = repo_id.strip()
    parts = repo_id.split("/")
    if not 2 <= len(parts) <= 3:
        raise UnsafePathError("模型仓库 ID 应为 namespace/model 或 group/subgroup/model")
    for part in parts:
        if not part or part in (".", "..") or not _REPO_SEGMENT_RE.fullmatch(part):
            raise UnsafePathError(f"模型仓库名称包含非法路径段: {part!r}")
    return repo_id


def validate_container_name(name: str) -> str:
    if not isinstance(name, str) or not _CONTAINER_NAME_RE.fullmatch(name):
        raise UnsafePathError("容器名称只能包含字母、数字、点、下划线和连字符，且长度为 2-128")
    return name


def safe_resolve(root: str | Path, relative: str) -> Path:
    """将相对路径解析到 root 内，并拒绝已存在的越界符号链接。"""
    relative = validate_relative_path(relative)
    root_path = Path(root).resolve()
    candidate = root_path.joinpath(*relative.split("/")).resolve(strict=False)
    try:
        candidate.relative_to(root_path)
    except ValueError as exc:
        raise UnsafePathError(f"路径逃逸出存储目录: {relative!r}") from exc
    if candidate == root_path:
        raise UnsafePathError("不能操作存储根目录")
    return candidate


def validate_model_path(path: str | Path, storage_root: str | Path) -> Path:
    root = Path(storage_root).resolve()
    candidate = Path(path).resolve(strict=False)
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise UnsafePathError("模型路径不在允许的存储根目录内") from exc
    if candidate == root:
        raise UnsafePathError("模型路径不能是存储根目录")
    return candidate


def validate_platform_container_name(name: str) -> str:
    validate_container_name(name)
    if "_svc_" not in name or not name.startswith("tnt_"):
        raise UnsafePathError("只能操作平台创建的服务容器")
    return name


def validate_child_directory(path: str | Path, parent: str | Path, expected_name: str) -> Path:
    """证明待删除目录是 parent 的直接子目录且名称与任务一致。"""
    parent_path = Path(parent).resolve()
    candidate = Path(path)
    if candidate.is_symlink():
        raise UnsafePathError("不能删除符号链接目录")
    resolved = candidate.resolve(strict=False)
    if resolved.parent != parent_path or resolved.name != expected_name:
        raise UnsafePathError(f"拒绝清理非任务专属目录: {path}")
    if resolved == parent_path or resolved == Path(resolved.anchor):
        raise UnsafePathError("拒绝删除存储根目录")
    return resolved


def remove_task_directory(path: str | Path, parent: str | Path, expected_name: str) -> None:
    target = validate_child_directory(path, parent, expected_name)
    if target.exists():
        shutil.rmtree(target)

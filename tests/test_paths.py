from pathlib import Path

import pytest

from app.core.paths import (
    UnsafePathError,
    remove_task_directory,
    safe_resolve,
    validate_model_name,
    validate_relative_path,
    validate_repo_id,
)


@pytest.mark.parametrize("name", [
    "..", ".", "../escape", "a/b", r"a\b", "/etc/passwd", "C:model",
    "model\x00", "model\n", " model", "model ", "CON", "model.",
])
def test_reject_unsafe_model_names(name):
    with pytest.raises(UnsafePathError):
        validate_model_name(name)


def test_accept_normal_model_names():
    assert validate_model_name("Qwen2.5-0.5B") == "Qwen2.5-0.5B"
    assert validate_model_name("中文模型_v1") == "中文模型_v1"


@pytest.mark.parametrize("name", [
    "../config.json", "/etc/passwd", "a/../../b", "a//b", "a/./b",
    r"a\b", "C:/bad", "a/%2e%2e/b", "%2fetc/passwd", "a\x00b", "",
])
def test_reject_unsafe_relative_paths(name):
    with pytest.raises(UnsafePathError):
        validate_relative_path(name)


def test_safe_resolve_rejects_symlink_escape(tmp_path: Path):
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    try:
        (root / "link").symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"当前 Windows 环境不允许创建符号链接: {exc}")

    with pytest.raises(UnsafePathError):
        safe_resolve(root, "link/model")

    target = safe_resolve(root, "models/config.json")
    assert target == root / "models" / "config.json"


@pytest.mark.parametrize("repo", [
    "../secret", "owner/..", "owner/repo/../x", "/owner/repo",
    "owner/repo/extra/more", "-owner/repo", ".owner/repo",
])
def test_reject_unsafe_repo_ids(repo):
    with pytest.raises(UnsafePathError):
        validate_repo_id(repo)


def test_accept_normal_repo_ids():
    assert validate_repo_id("Qwen/Qwen2.5-0.5B-Instruct") == "Qwen/Qwen2.5-0.5B-Instruct"
    assert validate_repo_id("group/sub/model") == "group/sub/model"


def test_remove_task_directory_requires_exact_child(tmp_path: Path):
    parent = tmp_path / "temp"
    parent.mkdir()
    task = parent / "upload_1"
    task.mkdir()
    sentinel = parent / "other"
    sentinel.mkdir()
    (sentinel / "keep").write_text("keep", encoding="utf-8")

    with pytest.raises(UnsafePathError):
        remove_task_directory(sentinel, parent, "upload_1")
    with pytest.raises(UnsafePathError):
        remove_task_directory(parent, parent, "upload_1")

    remove_task_directory(task, parent, "upload_1")
    assert not task.exists()
    assert (sentinel / "keep").read_text(encoding="utf-8") == "keep"

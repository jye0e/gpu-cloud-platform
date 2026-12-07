import os
from pathlib import Path

import pytest


@pytest.fixture
def storage_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "models"
    root.mkdir()
    monkeypatch.setattr("app.config.settings.STORAGE_ROOT", str(root))
    return root


@pytest.fixture
def db_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    url = f"sqlite+aiosqlite:///{(tmp_path / 'test.db').as_posix()}"
    monkeypatch.setattr("app.config.settings.DATABASE_URL", url)
    return url


@pytest.fixture(autouse=True)
def isolated_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setattr("app.config.settings.ENVIRONMENT", "test", raising=False)
    monkeypatch.setattr("app.config.settings.LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr("app.config.settings.REDIS_URL", "")
    monkeypatch.setattr("app.core.redis.redis_client", None)
    yield

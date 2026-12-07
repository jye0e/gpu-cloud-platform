import sqlite3
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect

from app.core.auth import hash_token

ROOT = Path(__file__).resolve().parents[1]
PREVIOUS_REVISION = "b64d30ee7a54"
HEAD_REVISION = "f2a1b7c93d40"
PUBLIC_KEY = "sk_1683601c8ac505c56c7542df3443683d"
VALID_KEY = "sk_valid_non_public_key_for_migration"


def _config(db_path: Path) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")
    return cfg


def _insert_legacy_data(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            INSERT INTO tenants (
                tenant_id, name, token_hash, api_key, status, gpu_memory_util,
                max_model_len, storage_quota_gb, qps_limit,
                max_concurrent_services, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'ACTIVE', 0.4, 4096, 50, 10, 5,
                      '2026-01-01 00:00:00', '2026-01-01 00:00:00')
            """,
            ("tnt_legacy", "旧租户", "", PUBLIC_KEY),
        )
        tenant_id = conn.execute("SELECT id FROM tenants").fetchone()[0]
        conn.execute(
            """
            INSERT INTO tenants (
                tenant_id, name, token_hash, api_key, status, gpu_memory_util,
                max_model_len, storage_quota_gb, qps_limit,
                max_concurrent_services, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'ACTIVE', 0.4, 4096, 50, 10, 5,
                      '2026-01-01 00:00:00', '2026-01-01 00:00:00')
            """,
            ("tnt_valid", "有效租户", "", VALID_KEY),
        )
        for index in range(2):
            conn.execute(
                """
                INSERT INTO tenant_models (
                    tenant_id, model_name, model_path, model_format,
                    file_size_bytes, created_at
                ) VALUES (?, 'same-model', ?, 'safetensors', 10,
                          '2026-01-01 00:00:00')
                """,
                (tenant_id, f"/models/{index}"),
            )
        model_ids = [row[0] for row in conn.execute("SELECT id FROM tenant_models")]
        for model_id in model_ids:
            conn.execute(
                """
                INSERT INTO deployed_services (
                    tenant_id, model_id, service_name, engine_type,
                    deploy_params, status, last_active_at, created_at, updated_at
                ) VALUES (?, ?, 'same-service', 'vllm', '{}', 'RUNNING',
                          '2026-01-01 00:00:00', '2026-01-01 00:00:00',
                          '2026-01-01 00:00:00')
                """,
                (tenant_id, model_id),
            )
        conn.commit()
    finally:
        conn.close()


def test_upgrade_legacy_sqlite_preserves_rows_and_integrity(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    cfg = _config(db_path)
    command.upgrade(cfg, PREVIOUS_REVISION)
    _insert_legacy_data(db_path)

    command.upgrade(cfg, HEAD_REVISION)

    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM tenants").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM tenant_models").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM deployed_services").fetchone()[0] == 2
        names = [row[0] for row in conn.execute(
            "SELECT model_name FROM tenant_models ORDER BY id"
        )]
        assert len(set(names)) == 2
        assert names[1] == f"same-model#{2}"
        served = [row[0] for row in conn.execute(
            "SELECT served_model_name FROM tenant_models ORDER BY id"
        )]
        assert served == ["same-model", "same-model"]
        service_names = [row[0] for row in conn.execute(
            "SELECT service_name FROM deployed_services ORDER BY id"
        )]
        assert len(set(service_names)) == 2
        assert service_names[1] == f"same-service#{2}"

        hashes = dict(conn.execute("SELECT tenant_id, api_key_hash FROM tenants"))
        assert hashes["tnt_legacy"] is None
        assert hashes["tnt_valid"] == hash_token(VALID_KEY)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(tenants)")}
        assert "api_key" not in columns

        conn.execute(
            "UPDATE tenant_models SET file_size_bytes = ? WHERE id = 1",
            (2**31 + 123,),
        )
        assert conn.execute(
            "SELECT file_size_bytes FROM tenant_models WHERE id = 1"
        ).fetchone()[0] == 2**31 + 123

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO import_tasks (
                    task_id, tenant_id, repo_id, source, model_name, status,
                    total_files, downloaded_files, total_size, downloaded_bytes,
                    reserved_bytes, temp_dir, cancel_requested, created_at, updated_at
                ) VALUES ('task-dup', 1, 'a/b', 'modelscope', 'm', 'pending',
                          0, 0, 0, 0, 0, '/tmp/t', 0,
                          '2026-01-01', '2026-01-01')
                """
            )
            conn.execute(
                """
                INSERT INTO import_tasks (
                    task_id, tenant_id, repo_id, source, model_name, status,
                    total_files, downloaded_files, total_size, downloaded_bytes,
                    reserved_bytes, temp_dir, cancel_requested, created_at, updated_at
                ) VALUES ('task-dup', 1, 'a/b', 'modelscope', 'm2', 'pending',
                          0, 0, 0, 0, 0, '/tmp/t2', 0,
                          '2026-01-01', '2026-01-01')
                """
            )
        conn.rollback()
    finally:
        conn.close()


def test_empty_sqlite_upgrades_to_head(tmp_path: Path):
    db_path = tmp_path / "empty.db"
    command.upgrade(_config(db_path), "head")

    conn = sqlite3.connect(db_path)
    try:
        tables = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert "import_tasks" in tables
        version = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        assert version == HEAD_REVISION
    finally:
        conn.close()

"""production integrity and import tasks

Revision ID: c4f7a9d21e60
Revises: b64d30ee7a54
Create Date: 2026-12-04 22:50:00

"""

import hashlib
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c4f7a9d21e60"
down_revision: Union[str, None] = "b64d30ee7a54"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_PUBLIC_DEFAULT_KEY = "sk_1683601c8ac505c56c7542df3443683d"
_STATUS_TABLES = ("tenants", "nodes", "upload_tasks", "deployed_services")


def _hash_key(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _rename_duplicates(table: str, name_column: str, max_length: int) -> None:
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            f"SELECT id, tenant_id, {name_column} AS name FROM {table} "
            f"ORDER BY tenant_id, {name_column}, id"
        )
    ).mappings().all()
    seen: set[tuple[int, str]] = set()
    for row in rows:
        key = (row["tenant_id"], row["name"])
        if key not in seen:
            seen.add(key)
            continue
        suffix = f"#{row['id']}"
        # 截断上限必须匹配列实际长度（legacy service_name 为 128），否则 PG 严格模式会中断迁移
        base = row["name"][: max_length - len(suffix)]
        new_name = f"{base}{suffix}"
        bind.execute(
            sa.text(f"UPDATE {table} SET {name_column} = :new WHERE id = :id"),
            {"new": new_name, "id": row["id"]},
        )


def _normalize_statuses() -> None:
    bind = op.get_bind()
    for table in _STATUS_TABLES:
        is_enum = False
        if bind.dialect.name == "postgresql":
            is_enum = bool(bind.execute(
                sa.text(
                    "SELECT 1 FROM information_schema.columns "
                    "WHERE table_name = :table AND column_name = 'status' "
                    "AND data_type = 'USER-DEFINED'"
                ),
                {"table": table},
            ).scalar())
        if is_enum:
            bind.execute(
                sa.text(
                    f"ALTER TABLE {table} ALTER COLUMN status TYPE VARCHAR(32) "
                    f"USING lower(status::text)"
                )
            )
        else:
            bind.execute(sa.text(f"UPDATE {table} SET status = lower(status)"))


def upgrade() -> None:
    bind = op.get_bind()

    with op.batch_alter_table("tenant_models") as batch_op:
        batch_op.add_column(sa.Column("served_model_name", sa.String(length=256), nullable=True))
    bind.execute(sa.text("UPDATE tenant_models SET served_model_name = model_name"))
    with op.batch_alter_table("tenant_models") as batch_op:
        batch_op.alter_column("served_model_name", existing_type=sa.String(256), nullable=False)
        batch_op.alter_column(
            "file_size_bytes", existing_type=sa.Integer(), type_=sa.BigInteger(),
            existing_nullable=False,
        )

    with op.batch_alter_table("upload_tasks") as batch_op:
        batch_op.alter_column(
            "chunk_size", existing_type=sa.Integer(), type_=sa.BigInteger(),
            existing_nullable=False,
        )
        batch_op.alter_column(
            "total_size", existing_type=sa.Integer(), type_=sa.BigInteger(),
            existing_nullable=False,
        )

    _rename_duplicates("tenant_models", "model_name", 256)
    _rename_duplicates("deployed_services", "service_name", 128)

    with op.batch_alter_table("tenant_models") as batch_op:
        batch_op.create_unique_constraint(
            "uq_tenant_models_tenant_name", ["tenant_id", "model_name"]
        )
    with op.batch_alter_table("deployed_services") as batch_op:
        batch_op.create_unique_constraint(
            "uq_services_tenant_name", ["tenant_id", "service_name"]
        )

    op.create_table(
        "import_tasks",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("task_id", sa.String(length=64), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("repo_id", sa.String(length=256), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("model_name", sa.String(length=256), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("total_files", sa.Integer(), nullable=False),
        sa.Column("downloaded_files", sa.Integer(), nullable=False),
        sa.Column("total_size", sa.BigInteger(), nullable=False),
        sa.Column("downloaded_bytes", sa.BigInteger(), nullable=False),
        sa.Column("reserved_bytes", sa.BigInteger(), nullable=False),
        sa.Column("current_file", sa.String(length=512), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("temp_dir", sa.String(length=512), nullable=False),
        sa.Column("final_path", sa.String(length=512), nullable=True),
        sa.Column("model_id", sa.Integer(), nullable=True),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False),
        sa.Column("worker_id", sa.String(length=64), nullable=True),
        sa.Column("lease_token", sa.String(length=64), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(), nullable=True),
        sa.Column("request_ip", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["model_id"], ["tenant_models.id"]),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("import_tasks") as batch_op:
        batch_op.create_index(batch_op.f("ix_import_tasks_task_id"), ["task_id"], unique=True)
        batch_op.create_index("ix_import_tasks_tenant_status", ["tenant_id", "status"])
        batch_op.create_index("ix_import_tasks_lease", ["status", "heartbeat_at"])

    _normalize_statuses()

    with op.batch_alter_table("tenants") as batch_op:
        batch_op.add_column(sa.Column("api_key_hash", sa.String(length=64), nullable=True))
        batch_op.add_column(
            sa.Column("credential_version", sa.Integer(), nullable=False, server_default="0")
        )

    rows = bind.execute(sa.text("SELECT id, api_key FROM tenants")).mappings().all()
    for row in rows:
        key_hash = None if row["api_key"] == _PUBLIC_DEFAULT_KEY else _hash_key(row["api_key"])
        bind.execute(
            sa.text("UPDATE tenants SET api_key_hash = :hash WHERE id = :id"),
            {"hash": key_hash, "id": row["id"]},
        )

    with op.batch_alter_table("tenants") as batch_op:
        batch_op.create_index(batch_op.f("ix_tenants_api_key_hash"), ["api_key_hash"], unique=True)

    with op.batch_alter_table("tenants") as batch_op:
        if bind.dialect.name == "postgresql":
            batch_op.drop_constraint("tenants_api_key_key", type_="unique")
        batch_op.drop_column("api_key")


def downgrade() -> None:
    # 明文 API Key 无法从哈希恢复。回滚结构后 api_key 为空，旧版本需从备份恢复凭证。
    with op.batch_alter_table("tenants") as batch_op:
        batch_op.add_column(sa.Column("api_key", sa.String(length=128), nullable=True))
        batch_op.drop_column("credential_version")
        batch_op.drop_index(batch_op.f("ix_tenants_api_key_hash"))
        batch_op.drop_column("api_key_hash")

    with op.batch_alter_table("import_tasks") as batch_op:
        batch_op.drop_index("ix_import_tasks_lease")
        batch_op.drop_index("ix_import_tasks_tenant_status")
        batch_op.drop_index(batch_op.f("ix_import_tasks_task_id"))
    op.drop_table("import_tasks")

    with op.batch_alter_table("deployed_services") as batch_op:
        batch_op.drop_constraint("uq_services_tenant_name", type_="unique")
    with op.batch_alter_table("tenant_models") as batch_op:
        batch_op.drop_constraint("uq_tenant_models_tenant_name", type_="unique")
        batch_op.alter_column(
            "file_size_bytes", existing_type=sa.BigInteger(), type_=sa.Integer(),
            existing_nullable=False,
        )
        batch_op.drop_column("served_model_name")
    with op.batch_alter_table("upload_tasks") as batch_op:
        batch_op.alter_column(
            "chunk_size", existing_type=sa.BigInteger(), type_=sa.Integer(),
            existing_nullable=False,
        )
        batch_op.alter_column(
            "total_size", existing_type=sa.BigInteger(), type_=sa.Integer(),
            existing_nullable=False,
        )

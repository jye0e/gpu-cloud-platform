"""service self heal fields

Revision ID: f2a1b7c93d40
Revises: c4f7a9d21e60
Create Date: 2026-12-05 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'f2a1b7c93d40'
down_revision: Union[str, None] = 'c4f7a9d21e60'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('deployed_services', schema=None) as batch_op:
        batch_op.add_column(sa.Column('restart_count', sa.Integer(), nullable=False,
                                      server_default='0', comment='窗口期内自动重启次数'))
        batch_op.add_column(sa.Column('last_restart_at', sa.DateTime(), nullable=True,
                                      comment='最近一次自动重启时间'))


def downgrade() -> None:
    with op.batch_alter_table('deployed_services', schema=None) as batch_op:
        batch_op.drop_column('last_restart_at')
        batch_op.drop_column('restart_count')

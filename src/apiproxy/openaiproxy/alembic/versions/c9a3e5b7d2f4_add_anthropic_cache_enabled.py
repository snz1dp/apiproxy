"""add anthropic cache enabled flag to nodes

Revision ID: c9a3e5b7d2f4
Revises: b8e2f4a6c1d3
Create Date: 2026-12-08 00:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c9a3e5b7d2f4'
down_revision: Union[str, None] = 'b8e2f4a6c1d3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """为节点增加Anthropic显式缓存断点注入开关（默认关闭）。"""
    with op.batch_alter_table('openaiapi_nodes', schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                'anthropic_cache_enabled',
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )


def downgrade() -> None:
    """移除Anthropic显式缓存断点注入开关。"""
    with op.batch_alter_table('openaiapi_nodes', schema=None) as batch_op:
        batch_op.drop_column('anthropic_cache_enabled')
"""
Add affinity observation columns to node request logs.

请求日志表增加前缀指纹、亲和键哈希、亲和结果三列，用于观测提示词前缀
亲和路由的命中情况；cached_tokens 改为可空，NULL 表示后端未上报缓存
命中数，0 表示上报了未命中，保证命中率统计口径准确。

Revision ID: b8e2f4a6c1d3
Revises: fdd4dcd25111
Create Date: 2026-12-08 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b8e2f4a6c1d3'
down_revision: Union[str, None] = 'fdd4dcd25111'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('openaiapi_nodelogs', schema=None) as batch_op:
        batch_op.alter_column(
            'cached_tokens',
            existing_type=sa.Integer(),
            nullable=True,
            server_default=None,
        )
        batch_op.add_column(sa.Column('prefix_fingerprint', sa.VARCHAR(length=32), nullable=True))
        batch_op.add_column(sa.Column('affinity_key_hash', sa.VARCHAR(length=16), nullable=True))
        batch_op.add_column(sa.Column('affinity_result', sa.VARCHAR(length=20), nullable=True))
        batch_op.create_index(
            batch_op.f('ix_openaiapi_nodelogs_prefix_fingerprint'),
            ['prefix_fingerprint'],
            unique=False,
        )
        batch_op.create_index(
            batch_op.f('ix_openaiapi_nodelogs_affinity_key_hash'),
            ['affinity_key_hash'],
            unique=False,
        )


def downgrade() -> None:
    with op.batch_alter_table('openaiapi_nodelogs', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_openaiapi_nodelogs_affinity_key_hash'))
        batch_op.drop_index(batch_op.f('ix_openaiapi_nodelogs_prefix_fingerprint'))
        batch_op.drop_column('affinity_result')
        batch_op.drop_column('affinity_key_hash')
        batch_op.drop_column('prefix_fingerprint')

    op.execute("UPDATE openaiapi_nodelogs SET cached_tokens = 0 WHERE cached_tokens IS NULL")
    with op.batch_alter_table('openaiapi_nodelogs', schema=None) as batch_op:
        batch_op.alter_column(
            'cached_tokens',
            existing_type=sa.Integer(),
            nullable=False,
            server_default='0',
        )
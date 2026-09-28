"""add taiyi user identity columns to nodelogs

为请求日志表 openaiapi_nodelogs 增加 X-Taiyi-* 用户身份与链路追踪列，
用于按最终用户 / Agent / 会话维度关联请求日志与用量计量。

Revision ID: a7c3e9f1d2b4
Revises: 3c054a7ffdb8
Create Date: 2026-09-28 10:05:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a7c3e9f1d2b4'
down_revision: Union[str, None] = '3c054a7ffdb8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('openaiapi_nodelogs', schema=None) as batch_op:
        batch_op.add_column(sa.Column('taiyi_user_id', sa.VARCHAR(length=100), nullable=True))
        batch_op.add_column(sa.Column('taiyi_username', sa.VARCHAR(length=100), nullable=True))
        batch_op.add_column(sa.Column('taiyi_app_id', sa.VARCHAR(length=100), nullable=True))
        batch_op.add_column(sa.Column('taiyi_flow_id', sa.VARCHAR(length=100), nullable=True))
        batch_op.add_column(sa.Column('taiyi_session_id', sa.VARCHAR(length=100), nullable=True))
        batch_op.add_column(sa.Column('taiyi_run_id', sa.VARCHAR(length=100), nullable=True))
        batch_op.add_column(sa.Column('taiyi_request_id', sa.VARCHAR(length=100), nullable=True))

    op.create_index(
        'ix_openaiapi_nodelogs_taiyi_user_id',
        'openaiapi_nodelogs',
        ['taiyi_user_id'],
    )
    op.create_index(
        'ix_openaiapi_nodelogs_taiyi_session_id',
        'openaiapi_nodelogs',
        ['taiyi_session_id'],
    )
    op.create_index(
        'ix_openaiapi_nodelogs_taiyi_run_id',
        'openaiapi_nodelogs',
        ['taiyi_run_id'],
    )


def downgrade() -> None:
    op.drop_index('ix_openaiapi_nodelogs_taiyi_run_id', table_name='openaiapi_nodelogs')
    op.drop_index('ix_openaiapi_nodelogs_taiyi_session_id', table_name='openaiapi_nodelogs')
    op.drop_index('ix_openaiapi_nodelogs_taiyi_user_id', table_name='openaiapi_nodelogs')

    with op.batch_alter_table('openaiapi_nodelogs', schema=None) as batch_op:
        batch_op.drop_column('taiyi_request_id')
        batch_op.drop_column('taiyi_run_id')
        batch_op.drop_column('taiyi_session_id')
        batch_op.drop_column('taiyi_flow_id')
        batch_op.drop_column('taiyi_app_id')
        batch_op.drop_column('taiyi_username')
        batch_op.drop_column('taiyi_user_id')

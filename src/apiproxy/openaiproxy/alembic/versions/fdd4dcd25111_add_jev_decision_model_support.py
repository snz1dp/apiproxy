"""add jev decision model support

为 Jev System One 决策模型代理端点扩展枚举：
- modeltype 新增 'jev'（节点模型映射的模型类型）
- requestaction 新增 'decisions'（请求日志动作）

Revision ID: fdd4dcd25111
Revises: a7c3e9f1d2b4
Create Date: 2026-10-21 16:44:19.660160

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'fdd4dcd25111'
down_revision: Union[str, None] = 'a7c3e9f1d2b4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _postgres_enum_exists(enum_name: str) -> bool:
    """Check whether a PostgreSQL enum type exists."""
    bind = op.get_bind()
    if bind.dialect.name != 'postgresql':
        return False
    query = sa.text(
        "SELECT EXISTS (SELECT 1 FROM pg_type WHERE typname = :enum_name)"
    )
    return bool(bind.execute(query, {'enum_name': enum_name}).scalar())


def upgrade() -> None:
    """Add jev/decisions enum values for existing PostgreSQL databases."""
    bind = op.get_bind()
    if bind.dialect.name != 'postgresql':
        return

    if _postgres_enum_exists('modeltype'):
        bind.execute(sa.text("ALTER TYPE modeltype ADD VALUE IF NOT EXISTS 'jev'"))

    if _postgres_enum_exists('requestaction'):
        bind.execute(sa.text("ALTER TYPE requestaction ADD VALUE IF NOT EXISTS 'decisions'"))


def downgrade() -> None:
    """Downgrade is a no-op because PostgreSQL enum values are not removed in place."""

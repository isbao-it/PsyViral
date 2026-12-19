"""${message}

Revision ID: ${up_revision}
Revises: ${down_revision | comma,n}
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
${imports if imports else ""}

revision: str = ${repr(up_revision)}
down_revision: str | Sequence[str] | None = ${repr(down_revision)}
branch_labels: str | Sequence[str] | None = ${repr(branch_labels)}
depends_on: str | Sequence[str] | None = ${repr(depends_on)}


def upgrade() -> None:
    """应用本版本结构变更，写入目标数据库。"""
    ${upgrades if upgrades else "pass"}


def downgrade() -> None:
    """schema 可逆，不承诺保留业务数据。"""
    ${downgrades if downgrades else "pass"}

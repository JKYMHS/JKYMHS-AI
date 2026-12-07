"""장소 중분류 사본 `place_categories`

관광지·축제 전체의 `jkymhs.contents.lcls2`를 담는다. 보강 정보(`place_profiles`)는 개요가 있는
장소에만 만들지만, 분류는 개요가 없는 장소에도 필요해 따로 둔다. 장소 보강 배치가 채운다.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-04
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "place_categories",
        sa.Column("content_id", mysql.BIGINT(), autoincrement=False, nullable=False),
        sa.Column("lcls2", sa.String(length=6), nullable=True),
        sa.Column("updated_at", mysql.DATETIME(fsp=6), nullable=False),
        sa.PrimaryKeyConstraint("content_id"),
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
    )


def downgrade() -> None:
    op.drop_table("place_categories")

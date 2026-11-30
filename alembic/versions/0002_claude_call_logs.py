"""LLM 호출 기록을 Claude 기준으로 (DB.md 3.4, 3.5)

Gemini에서 Claude로 바꾸면서 호출 메타데이터의 열을 Claude 응답에 맞춘다.

`ai_call_logs`
- `thinking_budget`(INT) → `effort`(VARCHAR(10)): 값의 뜻이 달라
  이름만 바꾸지 않고 지우고 새로 만든다.
- `finish_reason` → `stop_reason`, `cached_tokens` → `cache_read_tokens`: 이름만 바꾼다(값 유지).
- `cache_creation_tokens` 추가, `thoughts_tokens` 삭제
  (Claude는 thinking 토큰을 따로 보고하지 않는다).

`ai_call_daily_stats`
- `thoughts_tokens` 삭제, `cached_tokens` → `cache_read_tokens`,
  `cache_creation_tokens`(BIGINT NOT NULL DEFAULT 0) 추가.

`outcome` 값은 그대로다. 되돌리면 지운 열은 비어 있는 값(NULL·0)으로 돌아온다.

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-30
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 3.4 LLM 호출 기록
    op.drop_column("ai_call_logs", "thinking_budget")
    op.add_column("ai_call_logs", sa.Column("effort", sa.String(length=10), nullable=True))
    op.alter_column(
        "ai_call_logs",
        "finish_reason",
        new_column_name="stop_reason",
        existing_type=sa.String(length=30),
        existing_nullable=True,
    )
    op.alter_column(
        "ai_call_logs",
        "cached_tokens",
        new_column_name="cache_read_tokens",
        existing_type=sa.Integer(),
        existing_nullable=True,
    )
    op.add_column("ai_call_logs", sa.Column("cache_creation_tokens", sa.Integer(), nullable=True))
    op.drop_column("ai_call_logs", "thoughts_tokens")

    # 3.5 일별 집계
    op.drop_column("ai_call_daily_stats", "thoughts_tokens")
    op.alter_column(
        "ai_call_daily_stats",
        "cached_tokens",
        new_column_name="cache_read_tokens",
        existing_type=mysql.BIGINT(),
        existing_nullable=False,
    )
    op.add_column(
        "ai_call_daily_stats",
        sa.Column(
            "cache_creation_tokens", mysql.BIGINT(), server_default=sa.text("0"), nullable=False
        ),
    )


def downgrade() -> None:
    # 3.5 일별 집계
    op.drop_column("ai_call_daily_stats", "cache_creation_tokens")
    op.alter_column(
        "ai_call_daily_stats",
        "cache_read_tokens",
        new_column_name="cached_tokens",
        existing_type=mysql.BIGINT(),
        existing_nullable=False,
    )
    # 0001에는 기본값이 없다. 있던 행을 0으로 채운 뒤 기본값을 지운다.
    op.add_column(
        "ai_call_daily_stats",
        sa.Column("thoughts_tokens", mysql.BIGINT(), server_default=sa.text("0"), nullable=False),
    )
    op.alter_column(
        "ai_call_daily_stats",
        "thoughts_tokens",
        server_default=None,
        existing_type=mysql.BIGINT(),
        existing_nullable=False,
    )

    # 3.4 LLM 호출 기록
    op.add_column("ai_call_logs", sa.Column("thoughts_tokens", sa.Integer(), nullable=True))
    op.drop_column("ai_call_logs", "cache_creation_tokens")
    op.alter_column(
        "ai_call_logs",
        "cache_read_tokens",
        new_column_name="cached_tokens",
        existing_type=sa.Integer(),
        existing_nullable=True,
    )
    op.alter_column(
        "ai_call_logs",
        "stop_reason",
        new_column_name="finish_reason",
        existing_type=sa.String(length=30),
        existing_nullable=True,
    )
    op.drop_column("ai_call_logs", "effort")
    op.add_column("ai_call_logs", sa.Column("thinking_budget", sa.Integer(), nullable=True))

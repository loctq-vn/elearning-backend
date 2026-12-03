"""add ai_summary_logs, ai_rate_limit_events, and null-safe unique index on ai_summaries.

Revision ID: 9c4d2e8f1b30
Revises: 7f2c9d1e4a10
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "9c4d2e8f1b30"
down_revision: str | Sequence[str] | None = "7f2c9d1e4a10"


def upgrade() -> None:
    summary_scope_enum = postgresql.ENUM(
        "lesson",
        "chapter",
        name="summary_scope",
        create_type=False,
    )

    op.execute(
        sa.text(
            """
            DELETE FROM ai_summaries a
            USING ai_summaries b
            WHERE a.chapter_id IS NULL
              AND b.chapter_id IS NULL
              AND a.lesson_id = b.lesson_id
              AND a.scope = b.scope
              AND a.transcript_version = b.transcript_version
              AND (
                  a.created_at < b.created_at
                  OR (a.created_at = b.created_at AND a.id < b.id)
              )
            """
        )
    )

    op.create_index(
        "uq_ai_summaries_lesson_scope_version_no_chapter",
        "ai_summaries",
        ["lesson_id", "scope", "transcript_version"],
        unique=True,
        postgresql_where=sa.text("chapter_id IS NULL"),
    )

    op.create_table(
        "ai_summary_logs",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("lesson_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("scope", summary_scope_enum, nullable=False),
        sa.Column("chapter_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("summary_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "is_cached",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column("model", sa.String(length=50), nullable=True),
        sa.Column("response_time_ms", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["chapter_id"], ["chapters.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["lesson_id"], ["lessons.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["summary_id"], ["ai_summaries.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_summary_logs_user_day",
        "ai_summary_logs",
        ["user_id", "created_at"],
        unique=False,
    )

    op.create_table(
        "ai_rate_limit_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("bucket_key", sa.String(length=128), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_ai_rate_limit_bucket_created",
        "ai_rate_limit_events",
        ["bucket_key", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_ai_rate_limit_bucket_created", table_name="ai_rate_limit_events")
    op.drop_table("ai_rate_limit_events")
    op.drop_index("ix_summary_logs_user_day", table_name="ai_summary_logs")
    op.drop_table("ai_summary_logs")
    op.drop_index(
        "uq_ai_summaries_lesson_scope_version_no_chapter",
        table_name="ai_summaries",
    )

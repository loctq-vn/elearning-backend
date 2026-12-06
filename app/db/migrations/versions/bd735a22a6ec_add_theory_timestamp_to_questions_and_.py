"""add_theory_timestamp_to_questions_and_exam_questions

Revision ID: bd735a22a6ec
Revises: 9c4d2e8f1b30
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "bd735a22a6ec"
down_revision: str | Sequence[str] | None = "9c4d2e8f1b30"


def upgrade() -> None:
    op.add_column("questions", sa.Column("theory_timestamp", sa.Double(), nullable=True))
    op.create_check_constraint(
        "ck_questions_theory_timestamp_non_negative",
        "questions",
        "theory_timestamp IS NULL OR theory_timestamp >= 0",
    )
    op.add_column("exam_questions", sa.Column("theory_timestamp", sa.Double(), nullable=True))
    op.create_check_constraint(
        "ck_exam_questions_theory_timestamp_non_negative",
        "exam_questions",
        "theory_timestamp IS NULL OR theory_timestamp >= 0",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_exam_questions_theory_timestamp_non_negative",
        "exam_questions",
        type_="check",
    )
    op.drop_column("exam_questions", "theory_timestamp")
    op.drop_constraint(
        "ck_questions_theory_timestamp_non_negative",
        "questions",
        type_="check",
    )
    op.drop_column("questions", "theory_timestamp")

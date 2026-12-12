"""Cycle days: a period gets its last day, and the daily "has it ended?" prompt.

Revision ID: 0011
Revises: 0010
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KINDS_OLD = (
    "'morning', 'evening', 'morning_reminder', 'evening_reminder', 'session_brief', "
    "'weekly_report', 'pre_walk'"
)
KINDS_NEW = KINDS_OLD + ", 'cycle_end'"
KIND_CK = "ck_scheduled_prompts_kind_valid"
END_CK = "ck_cycle_starts_end_not_before_start"


def upgrade() -> None:
    op.add_column("cycle_starts", sa.Column("end_date", sa.Date(), nullable=True))
    op.add_column("cycle_starts", sa.Column("open_through", sa.Date(), nullable=True))
    op.create_check_constraint(op.f(END_CK), "cycle_starts", "end_date >= start_date")

    op.drop_constraint(op.f(KIND_CK), "scheduled_prompts", type_="check")
    op.create_check_constraint(op.f(KIND_CK), "scheduled_prompts", f"kind IN ({KINDS_NEW})")


def downgrade() -> None:
    op.execute("DELETE FROM scheduled_prompts WHERE kind = 'cycle_end'")
    op.drop_constraint(op.f(KIND_CK), "scheduled_prompts", type_="check")
    op.create_check_constraint(op.f(KIND_CK), "scheduled_prompts", f"kind IN ({KINDS_OLD})")

    op.drop_constraint(op.f(END_CK), "cycle_starts", type_="check")
    op.drop_column("cycle_starts", "open_through")
    op.drop_column("cycle_starts", "end_date")

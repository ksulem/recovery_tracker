"""Watch data: sleep sessions and daily steps from Health Connect's export,
and which version of the export file was imported last.

Revision ID: 0009
Revises: 0008
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "watch_daily_steps",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("local_date", sa.Date(), nullable=False),
        sa.Column("steps", sa.Integer(), nullable=False),
        sa.Column("source_package", sa.Text(), nullable=False),
        sa.Column("imported_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_watch_daily_steps_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("user_id", "local_date", name=op.f("pk_watch_daily_steps")),
    )
    op.create_table(
        "watch_sleep_sessions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("record_uid", sa.Text(), nullable=False),
        sa.Column("start_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("local_start", sa.DateTime(), nullable=False),
        sa.Column("local_end", sa.DateTime(), nullable=False),
        sa.Column("wake_date", sa.Date(), nullable=False),
        sa.Column("has_stages", sa.Boolean(), nullable=False),
        sa.Column("asleep_minutes", sa.Integer(), nullable=True),
        sa.Column("awake_minutes", sa.Integer(), nullable=True),
        sa.Column("source_package", sa.Text(), nullable=False),
        sa.Column("imported_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_watch_sleep_sessions_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_watch_sleep_sessions")),
        sa.UniqueConstraint("user_id", "record_uid", name=op.f("uq_watch_sleep_sessions_user_id")),
    )
    op.create_index(
        "ix_watch_sleep_sessions_user_wake",
        "watch_sleep_sessions",
        ["user_id", "wake_date"],
        unique=False,
    )
    op.add_column(
        "users", sa.Column("watch_file_modified_utc", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "users", sa.Column("watch_imported_at_utc", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("users", "watch_imported_at_utc")
    op.drop_column("users", "watch_file_modified_utc")
    op.drop_index("ix_watch_sleep_sessions_user_wake", table_name="watch_sleep_sessions")
    op.drop_table("watch_sleep_sessions")
    op.drop_table("watch_daily_steps")

"""Food diary days, workouts and active kilocalories from the watch.

* ``food_days`` — daily totals read from the owner's food-diary snapshots, and
  on ``users`` which snapshot was imported last.
* ``watch_workouts`` — workouts found in Health Connect's export.
* ``watch_daily_steps`` gets ``active_kcal``; ``steps`` may now be NULL (a day
  can have one without the other).

Revision ID: 0012
Revises: 0011
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "food_days",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("local_date", sa.Date(), nullable=False),
        sa.Column("kcal_total", sa.Float(), nullable=True),
        sa.Column("protein_g", sa.Float(), nullable=True),
        sa.Column("fat_g", sa.Float(), nullable=True),
        sa.Column("carbs_g", sa.Float(), nullable=True),
        sa.Column(
            "meals",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("workout", sa.Text(), nullable=True),
        sa.Column("source_file", sa.Text(), nullable=False),
        sa.Column("imported_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_food_days_user_id_users"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("user_id", "local_date", name=op.f("pk_food_days")),
    )
    op.create_table(
        "watch_workouts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("record_uid", sa.Text(), nullable=False),
        sa.Column("start_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("local_start", sa.DateTime(), nullable=False),
        sa.Column("local_end", sa.DateTime(), nullable=False),
        sa.Column("local_date", sa.Date(), nullable=False),
        sa.Column("exercise_type", sa.Integer(), nullable=True),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("source_package", sa.Text(), nullable=False),
        sa.Column("imported_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_watch_workouts_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_watch_workouts")),
        sa.UniqueConstraint("user_id", "record_uid", name=op.f("uq_watch_workouts_user_id")),
    )
    op.create_index(
        "ix_watch_workouts_user_date", "watch_workouts", ["user_id", "local_date"], unique=False
    )
    op.add_column("users", sa.Column("food_snapshot", sa.Text(), nullable=True))
    op.add_column(
        "users", sa.Column("food_imported_at_utc", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("watch_daily_steps", sa.Column("active_kcal", sa.Integer(), nullable=True))
    op.alter_column("watch_daily_steps", "steps", existing_type=sa.INTEGER(), nullable=True)
    # The export on Drive hasn't changed, but there is now more to take from it:
    # forget which file was imported, so the next check reads it again and
    # brings the workouts and active kilocalories of the whole history. The
    # import replaces what the export covers, so reading it twice is safe.
    op.execute("UPDATE users SET watch_file_modified_utc = NULL")


def downgrade() -> None:
    # Days that only had active kilocalories have nothing left to keep.
    op.execute("DELETE FROM watch_daily_steps WHERE steps IS NULL")
    op.alter_column("watch_daily_steps", "steps", existing_type=sa.INTEGER(), nullable=False)
    op.drop_column("watch_daily_steps", "active_kcal")
    op.drop_column("users", "food_imported_at_utc")
    op.drop_column("users", "food_snapshot")
    op.drop_index("ix_watch_workouts_user_date", table_name="watch_workouts")
    op.drop_table("watch_workouts")
    op.drop_table("food_days")

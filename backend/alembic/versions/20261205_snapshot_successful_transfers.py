"""snapshot: record successful transfers in task_savepath_snapshots.

Revision ID: 20261205_snapshot_successful_transfers
Revises: 20260731_tasks_add_shareurl_list
Create Date: 2026-12-05
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "20261205_snapshot_successful_transfers"
down_revision = "20260731_tasks_add_shareurl_list"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    columns = {c["name"] for c in inspector.get_columns("task_savepath_snapshots")}
    if "successful_transfers_json" not in columns:
        with op.batch_alter_table("task_savepath_snapshots") as batch_op:
            batch_op.add_column(sa.Column("successful_transfers_json", sa.Text(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    columns = {c["name"] for c in inspector.get_columns("task_savepath_snapshots")}
    if "successful_transfers_json" in columns:
        with op.batch_alter_table("task_savepath_snapshots") as batch_op:
            batch_op.drop_column("successful_transfers_json")

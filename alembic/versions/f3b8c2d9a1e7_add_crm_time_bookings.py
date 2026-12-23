"""add crm_orders task/project columns and crm_time_bookings

Booking deploy time in the CRM (docs/superpowers/specs/2026-12-13-crm-time-booking-design.md).
Additive only: new nullable columns and a new table, so nothing existing changes and the
downgrade loses only booking history.

Revision ID: f3b8c2d9a1e7
Revises: d7a3f1c9e2b4
Create Date: 2026-12-13
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "f3b8c2d9a1e7"
down_revision: Union[str, Sequence[str], None] = "d7a3f1c9e2b4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("crm_orders", sa.Column("task_custom_id", sa.String(length=255), nullable=True))
    op.add_column("crm_orders", sa.Column("project_crm_id", sa.Integer(), nullable=True))
    op.add_column("crm_orders", sa.Column("project_custom_id", sa.String(length=255), nullable=True))
    op.add_column("crm_orders", sa.Column("project_checked_at", sa.DateTime(), nullable=True))

    op.create_table(
        "crm_time_bookings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("request_id", sa.Integer(), sa.ForeignKey("deployment_requests.id"), nullable=False),
        sa.Column("project_custom_id", sa.String(length=255), nullable=True),
        sa.Column("booked_for_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("hours", sa.Numeric(5, 2), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("last_attempt_at", sa.DateTime(), nullable=True),
        sa.Column("booked_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("request_id", "project_custom_id", name="uq_crm_time_bookings_request_project"),
    )
    op.create_index("ix_crm_time_bookings_request_id", "crm_time_bookings", ["request_id"])


def downgrade() -> None:
    op.drop_index("ix_crm_time_bookings_request_id", table_name="crm_time_bookings")
    op.drop_table("crm_time_bookings")
    op.drop_column("crm_orders", "project_checked_at")
    op.drop_column("crm_orders", "project_custom_id")
    op.drop_column("crm_orders", "project_crm_id")
    op.drop_column("crm_orders", "task_custom_id")

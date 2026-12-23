"""add troubleshooting tables

Troubleshooting time (docs/superpowers/specs/2026-12-23-troubleshooting-time-design.md).
New tables only; nothing existing changes. The downgrade deletes the troubleshooting
records here, not the entries already booked in the CRM.

Revision ID: c1d7e3a9f5b2
Revises: e4a9c7b2d810
Create Date: 2026-12-23
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c1d7e3a9f5b2"
down_revision: Union[str, Sequence[str], None] = "e4a9c7b2d810"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "troubleshooting_jobs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("problem", sa.String(length=500), nullable=False),
        sa.Column("task_custom_id", sa.String(length=50), nullable=True),
        sa.Column("order_custom_id", sa.String(length=50), nullable=True),
        sa.Column("project_custom_id", sa.String(length=50), nullable=True),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "troubleshooting_members",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("job_id", sa.Integer(), sa.ForeignKey("troubleshooting_jobs.id"), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("assigned_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("assign_note", sa.Text(), nullable=True),
        sa.Column("decline_reason", sa.Text(), nullable=True),
        sa.Column("outcome", sa.Text(), nullable=True),
        sa.Column("project_custom_id", sa.String(length=50), nullable=True),
        sa.UniqueConstraint("job_id", "user_id", name="uq_troubleshooting_members_job_user"),
    )
    op.create_index("ix_troubleshooting_members_job_id", "troubleshooting_members", ["job_id"])
    op.create_index("ix_troubleshooting_members_user_id", "troubleshooting_members", ["user_id"])
    op.create_table(
        "troubleshooting_sessions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("member_id", sa.Integer(), sa.ForeignKey("troubleshooting_members.id"), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("ended_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_troubleshooting_sessions_member_id", "troubleshooting_sessions", ["member_id"])
    op.create_table(
        "troubleshooting_days",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("member_id", sa.Integer(), sa.ForeignKey("troubleshooting_members.id"), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("hours", sa.Numeric(5, 2), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("project_custom_id", sa.String(length=50), nullable=True),
        sa.Column("booked_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("member_id", "day", name="uq_troubleshooting_days_member_day"),
    )
    op.create_index("ix_troubleshooting_days_member_id", "troubleshooting_days", ["member_id"])


def downgrade() -> None:
    op.drop_table("troubleshooting_days")
    op.drop_table("troubleshooting_sessions")
    op.drop_table("troubleshooting_members")
    op.drop_table("troubleshooting_jobs")

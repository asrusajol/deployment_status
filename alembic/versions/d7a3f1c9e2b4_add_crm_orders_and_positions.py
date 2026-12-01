"""add crm_orders, crm_order_positions and deployment_requests.crm_position_ids

The Task ID picker moves from deployable_tasks (operations from /get-orders, one team,
classified by operation name) to every open CRM order and its positions, from
/planvisu/orders/list. Add-only on purpose: deployable_tasks and
deployment_requests.deployable_task_ids are left exactly as they are, so reverting the
code is a complete rollback. They're dropped in a later release once the
`backfill-crm-orders` command has run on live.
See docs/superpowers/specs/2026-11-18-crm-orders-import-design.md.

Revision ID: d7a3f1c9e2b4
Revises: c6f2a9d4e1b7
Create Date: 2026-11-18
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "d7a3f1c9e2b4"
down_revision: Union[str, Sequence[str], None] = "c6f2a9d4e1b7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "crm_orders",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("custom_id", sa.String(length=255), nullable=False),
        sa.Column("name", sa.String(length=500), nullable=True),
        sa.Column("customer_crm_id", sa.Integer(), nullable=True),
        sa.Column("customer_name", sa.String(length=255), nullable=True),
        sa.Column("source_type", sa.String(length=255), nullable=True),
        sa.Column("source_id", sa.Integer(), nullable=True),
        sa.Column("is_closed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("closed_at", sa.DateTime(), nullable=True),
        sa.Column("first_seen_at", sa.DateTime(), nullable=True),
        sa.Column("last_synced_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_crm_orders_custom_id"), "crm_orders", ["custom_id"], unique=False)

    op.create_table(
        "crm_order_positions",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("order_id", sa.Integer(), nullable=False),
        sa.Column("pos", sa.String(length=20), nullable=False),
        sa.Column("item_crm_id", sa.Integer(), nullable=True),
        sa.Column("item_custom_id", sa.String(length=255), nullable=True),
        sa.Column("item_name", sa.String(length=255), nullable=True),
        sa.Column("quantity", sa.Integer(), nullable=True),
        sa.Column("due_date", sa.DateTime(), nullable=True),
        sa.Column("status", sa.String(length=50), nullable=True),
        sa.Column("status_plan", sa.String(length=50), nullable=True),
        sa.Column("operations", sa.JSON(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("is_finished", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("last_synced_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["order_id"], ["crm_orders.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_crm_order_positions_order_id"), "crm_order_positions", ["order_id"], unique=False)

    op.add_column("deployment_requests", sa.Column("crm_position_ids", sa.String(length=500), nullable=True))


def downgrade() -> None:
    op.drop_column("deployment_requests", "crm_position_ids")
    op.drop_index(op.f("ix_crm_order_positions_order_id"), table_name="crm_order_positions")
    op.drop_table("crm_order_positions")
    op.drop_index(op.f("ix_crm_orders_custom_id"), table_name="crm_orders")
    op.drop_table("crm_orders")

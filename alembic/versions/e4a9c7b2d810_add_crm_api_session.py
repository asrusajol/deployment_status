"""add crm_api_session

One row holding the CRM login token that imports and time bookings share
(docs/superpowers/specs/2026-12-13-crm-time-booking-design.md).

Revision ID: e4a9c7b2d810
Revises: b7d4e1f0a2c5
Create Date: 2026-12-23
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "e4a9c7b2d810"
down_revision: Union[str, Sequence[str], None] = "b7d4e1f0a2c5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "crm_api_session",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("base_url", sa.String(length=255), nullable=False),
        sa.Column("username", sa.String(length=255), nullable=False),
        sa.Column("token", sa.Text(), nullable=False),
        sa.Column("crm_user_id", sa.Integer(), nullable=True),
        sa.Column("obtained_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("crm_api_session")

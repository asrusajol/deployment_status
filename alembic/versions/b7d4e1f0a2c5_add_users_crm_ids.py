"""add users.crm_user_id and users.crm_machine_id

The CRM's numeric ids, needed to book deploy time through /time-visu/registered-times
(docs/superpowers/specs/2026-12-13-crm-time-booking-design.md). Filled by the next roster sync.

Revision ID: b7d4e1f0a2c5
Revises: f3b8c2d9a1e7
Create Date: 2026-12-23
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b7d4e1f0a2c5"
down_revision: Union[str, Sequence[str], None] = "f3b8c2d9a1e7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("users", sa.Column("crm_user_id", sa.Integer(), nullable=True))
    op.add_column("users", sa.Column("crm_machine_id", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "crm_machine_id")
    op.drop_column("users", "crm_user_id")

"""add troubleshooting_jobs.is_request

Marks a job someone outside the deploy team asked for: the whole team sees it until one of
them takes it.

Revision ID: f4a1d9c3b7e6
Revises: d8f2b6c4e7a1
Create Date: 2026-12-23
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "f4a1d9c3b7e6"
down_revision: Union[str, Sequence[str], None] = "d8f2b6c4e7a1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("troubleshooting_jobs", sa.Column("is_request", sa.Boolean(), server_default="false", nullable=False))


def downgrade() -> None:
    op.drop_column("troubleshooting_jobs", "is_request")

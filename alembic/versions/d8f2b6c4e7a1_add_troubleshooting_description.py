"""add troubleshooting_jobs.description

The CRM task's description, kept so a teammate sees it without the CRM. Its own step
rather than part of c1d7e3a9f5b2, which was already pushed and may have been run.

Revision ID: d8f2b6c4e7a1
Revises: c1d7e3a9f5b2
Create Date: 2026-12-23
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "d8f2b6c4e7a1"
down_revision: Union[str, Sequence[str], None] = "c1d7e3a9f5b2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("troubleshooting_jobs", sa.Column("description", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("troubleshooting_jobs", "description")

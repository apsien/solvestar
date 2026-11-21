"""Email trace context: the trace an inbound email arrived in, which answering it continues.

Revision ID: 0015
Revises: 0014
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("email_messages", sa.Column("trace_context", JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("email_messages", "trace_context")

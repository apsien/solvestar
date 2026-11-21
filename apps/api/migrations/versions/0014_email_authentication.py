"""Email authentication: whether an inbound email's sender passed SPF and DKIM.

Revision ID: 0014
Revises: 0013
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("email_messages", sa.Column("authenticated", sa.Boolean(), nullable=True))


def downgrade() -> None:
    op.drop_column("email_messages", "authenticated")

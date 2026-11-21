"""Email replies: the store's outbound emails, and what answering and sending need.

Inbound emails already stored are marked answered: they arrived before the agent answered
email, and answering them now would reply to old messages.

Revision ID: 0013
Revises: 0012
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("email_messages", sa.Column("recipient", sa.LargeBinary(), nullable=True))
    op.add_column("email_messages", sa.Column("body", sa.LargeBinary(), nullable=True))
    op.add_column(
        "email_messages",
        sa.Column(
            "removed", postgresql.JSONB(astext_type=sa.Text()), server_default="[]", nullable=False
        ),
    )
    op.add_column(
        "email_messages", sa.Column("answered_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("email_messages", sa.Column("status", sa.String(), nullable=True))
    op.add_column("email_messages", sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True))
    op.execute("UPDATE email_messages SET answered_at = received_at WHERE direction = 'inbound'")


def downgrade() -> None:
    op.execute("DELETE FROM email_messages WHERE direction = 'outbound'")
    for column in ("sent_at", "status", "answered_at", "removed", "body", "recipient"):
        op.drop_column("email_messages", column)

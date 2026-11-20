"""Conversation lifecycle: resolved_at, and one open conversation per channel thread.

Revision ID: 0009
Revises: 0008
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "conversations", sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.drop_constraint(
        "uq_conversations_tenant_id_channel_external_ref", "conversations", type_="unique"
    )
    op.create_index(
        "uq_conversations_open_thread",
        "conversations",
        ["tenant_id", "channel", "external_ref"],
        unique=True,
        postgresql_where=sa.text("closed_at IS NULL"),
    )


def downgrade() -> None:
    # Fails if a thread has a closed conversation and a newer one.
    op.drop_index("uq_conversations_open_thread", table_name="conversations")
    op.create_unique_constraint(
        "uq_conversations_tenant_id_channel_external_ref",
        "conversations",
        ["tenant_id", "channel", "external_ref"],
    )
    op.drop_column("conversations", "resolved_at")

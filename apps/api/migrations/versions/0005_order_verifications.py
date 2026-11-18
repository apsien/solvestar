"""Order verifications, and conversations.helpdesk_ticket_id.

Revision ID: 0005
Revises: 0004
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "order_verifications",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("conversation_id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False),
        sa.Column("order_id", sa.String(), nullable=False),
        sa.Column(
            "verified_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["conversation_id"],
            ["conversations.id"],
            name=op.f("fk_order_verifications_conversation_id_conversations"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_order_verifications_tenant_id_tenants")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_order_verifications")),
        sa.UniqueConstraint(
            "conversation_id",
            "order_id",
            name=op.f("uq_order_verifications_conversation_id_order_id"),
        ),
    )
    op.create_index(
        op.f("ix_order_verifications_tenant_id"), "order_verifications", ["tenant_id"], unique=False
    )
    op.add_column("conversations", sa.Column("helpdesk_ticket_id", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("conversations", "helpdesk_ticket_id")
    op.drop_index(op.f("ix_order_verifications_tenant_id"), table_name="order_verifications")
    op.drop_table("order_verifications")

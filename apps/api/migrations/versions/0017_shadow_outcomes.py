"""Shadow mode's outcomes (item 5.1 part B): shadow_outcomes, a row per finished shadowed
conversation, with the comparison of the staff member's outcome and the AI's.

Revision ID: 0017
Revises: 0016
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "shadow_outcomes",
        sa.Column("conversation_id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False),
        sa.Column("intent", sa.String(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("order_id", sa.String(), nullable=True),
        sa.Column("amount", sa.Numeric(12, 2), nullable=True),
        sa.Column("finished_by", sa.String(), nullable=False),
        sa.Column(
            "finished_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("ai_intent", sa.String(), nullable=True),
        sa.Column("ai_action", sa.String(), nullable=False),
        sa.Column("ai_order_id", sa.String(), nullable=True),
        sa.Column("ai_amount", sa.Numeric(12, 2), nullable=True),
        sa.Column("ai_handed_over", sa.Boolean(), nullable=False),
        sa.Column("intent_agrees", sa.Boolean(), nullable=False),
        sa.Column("action_agrees", sa.Boolean(), nullable=False),
        sa.Column("handover_agrees", sa.Boolean(), nullable=False),
        sa.Column("agrees", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ["conversation_id"],
            ["conversations.id"],
            name=op.f("fk_shadow_outcomes_conversation_id_conversations"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_shadow_outcomes_tenant_id_tenants")
        ),
        sa.PrimaryKeyConstraint("conversation_id", name=op.f("pk_shadow_outcomes")),
    )
    op.create_index(
        op.f("ix_shadow_outcomes_tenant_id"), "shadow_outcomes", ["tenant_id"], unique=False
    )


def downgrade() -> None:
    op.drop_table("shadow_outcomes")

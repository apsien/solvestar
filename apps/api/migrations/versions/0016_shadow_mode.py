"""Shadow mode and rollout stages (item 5.1): rollout_stages, shadow_messages,
shadow_actions, and conversations.shadow_of.

Revision ID: 0016
Revises: 0015
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("conversations", sa.Column("shadow_of", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_conversations_shadow_of_conversations"),
        "conversations",
        "conversations",
        ["shadow_of"],
        ["id"],
    )
    op.create_index(
        op.f("ix_conversations_shadow_of"), "conversations", ["shadow_of"], unique=False
    )

    op.create_table(
        "rollout_stages",
        sa.Column("tenant_id", sa.String(), nullable=False),
        sa.Column("intent", sa.String(), nullable=False),
        sa.Column("stage", sa.String(), nullable=False),
        sa.Column("updated_by", sa.String(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_rollout_stages_tenant_id_tenants")
        ),
        sa.PrimaryKeyConstraint("tenant_id", "intent", name=op.f("pk_rollout_stages")),
    )

    op.create_table(
        "shadow_messages",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False),
        sa.Column("conversation_id", sa.Uuid(), nullable=False),
        sa.Column("message_id", sa.Uuid(), nullable=False),
        sa.Column("body", sa.String(), nullable=False),
        sa.Column("pii_tokens", sa.LargeBinary(), nullable=True),
        sa.Column("handed_over", sa.Boolean(), nullable=False),
        sa.Column("handover_reason", sa.String(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("trace_id", sa.String(), nullable=True),
        sa.ForeignKeyConstraint(
            ["conversation_id"],
            ["conversations.id"],
            name=op.f("fk_shadow_messages_conversation_id_conversations"),
        ),
        sa.ForeignKeyConstraint(
            ["message_id"], ["messages.id"], name=op.f("fk_shadow_messages_message_id_messages")
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_shadow_messages_tenant_id_tenants")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_shadow_messages")),
        sa.UniqueConstraint("message_id", name=op.f("uq_shadow_messages_message_id")),
    )
    op.create_index(
        op.f("ix_shadow_messages_tenant_id"), "shadow_messages", ["tenant_id"], unique=False
    )
    op.create_index(
        op.f("ix_shadow_messages_conversation_id"),
        "shadow_messages",
        ["conversation_id"],
        unique=False,
    )

    op.create_table(
        "shadow_actions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False),
        sa.Column("conversation_id", sa.Uuid(), nullable=False),
        sa.Column("shadow_message_id", sa.Uuid(), nullable=True),
        sa.Column("tool", sa.String(), nullable=False),
        sa.Column("order_id", sa.String(), nullable=False),
        sa.Column("args", sa.LargeBinary(), nullable=False),
        sa.Column("policy_outcome", sa.String(), nullable=False),
        sa.Column(
            "rule_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default="[]",
            nullable=False,
        ),
        sa.Column("policy_version", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["conversation_id"],
            ["conversations.id"],
            name=op.f("fk_shadow_actions_conversation_id_conversations"),
        ),
        sa.ForeignKeyConstraint(
            ["shadow_message_id"],
            ["shadow_messages.id"],
            name=op.f("fk_shadow_actions_shadow_message_id_shadow_messages"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_shadow_actions_tenant_id_tenants")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_shadow_actions")),
    )
    op.create_index(
        op.f("ix_shadow_actions_tenant_id"), "shadow_actions", ["tenant_id"], unique=False
    )
    op.create_index(
        op.f("ix_shadow_actions_conversation_id"),
        "shadow_actions",
        ["conversation_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_shadow_actions_shadow_message_id"),
        "shadow_actions",
        ["shadow_message_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_table("shadow_actions")
    op.drop_table("shadow_messages")
    op.drop_table("rollout_stages")
    op.drop_index(op.f("ix_conversations_shadow_of"), table_name="conversations")
    op.drop_constraint(
        op.f("fk_conversations_shadow_of_conversations"), "conversations", type_="foreignkey"
    )
    op.drop_column("conversations", "shadow_of")

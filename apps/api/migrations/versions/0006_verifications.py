"""Verifications: one-time codes for account-level verification.

Revision ID: 0006
Revises: 0005
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "verifications",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("conversation_id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False),
        sa.Column("method", sa.String(), nullable=False),
        sa.Column("target_hash", sa.String(), nullable=False),
        sa.Column("external_customer_id", sa.String(), nullable=True),
        sa.Column("code_hash", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["conversation_id"],
            ["conversations.id"],
            name=op.f("fk_verifications_conversation_id_conversations"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_verifications_tenant_id_tenants")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_verifications")),
    )
    op.create_index(
        op.f("ix_verifications_conversation_id"),
        "verifications",
        ["conversation_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_verifications_tenant_id"), "verifications", ["tenant_id"], unique=False
    )
    op.create_index(
        "ix_verifications_tenant_id_target_hash_created_at",
        "verifications",
        ["tenant_id", "target_hash", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_verifications_tenant_id_target_hash_created_at", table_name="verifications")
    op.drop_index(op.f("ix_verifications_tenant_id"), table_name="verifications")
    op.drop_index(op.f("ix_verifications_conversation_id"), table_name="verifications")
    op.drop_table("verifications")

"""Console settings: policy versions saved by admins, and the chat widget's look.

Revision ID: 0010
Revises: 0009
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "policies",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("created_by", sa.String(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_policies_tenant_id_tenants"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_policies"),
        sa.UniqueConstraint("tenant_id", "version", name="uq_policies_tenant_id_version"),
    )
    op.create_index("ix_policies_tenant_id", "policies", ["tenant_id"])
    op.add_column("tenants", sa.Column("widget_color", sa.String(), nullable=True))
    op.add_column("tenants", sa.Column("widget_logo_url", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("tenants", "widget_logo_url")
    op.drop_column("tenants", "widget_color")
    op.drop_index("ix_policies_tenant_id", table_name="policies")
    op.drop_table("policies")

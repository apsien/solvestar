"""Personal data encrypted at rest: the model's transcript and action arguments.

Both become bytes, encrypted by the application (DESIGN.md §15). Rows already there are
kept as plain JSON bytes, which the application still reads; they aren't encrypted, since
a migration has no key.

Revision ID: 0011
Revises: 0010
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS = [("agent_messages", "content"), ("actions", "args")]


def upgrade() -> None:
    for table, column in COLUMNS:
        op.execute(
            f"ALTER TABLE {table} ALTER COLUMN {column} TYPE bytea "
            f"USING convert_to({column}::text, 'UTF8')"
        )


def downgrade() -> None:
    # Plain JSON goes back as it was; an encrypted value becomes a JSON string of the
    # encrypted text, which stays unreadable without the key.
    for table, column in COLUMNS:
        op.execute(
            f"ALTER TABLE {table} ALTER COLUMN {column} TYPE jsonb USING "
            f"CASE WHEN substr({column}, 1, 1) IN ('\\x5b'::bytea, '\\x7b'::bytea) "
            f"THEN convert_from({column}, 'UTF8')::jsonb "
            f"ELSE to_jsonb(convert_from({column}, 'UTF8')) END"
        )

"""Index the audit trail in the order its list is paged: newest first, then by id."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e4b81c6d2a95"
down_revision: str | None = "c7e3a9f14b26"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_event_occurred_at_id",
        "event",
        [sa.text("occurred_at DESC"), sa.text("id DESC")],
        schema="audit",
    )


def downgrade() -> None:
    op.drop_index("ix_event_occurred_at_id", table_name="event", schema="audit")

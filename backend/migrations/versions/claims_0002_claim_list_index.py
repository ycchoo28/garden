"""Index claims in the order their list is paged: newest first, then by id."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "5d2f9a7c1e64"
down_revision: str | None = "17a123343398"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_claim_created_at_id",
        "claim",
        [sa.text("created_at DESC"), sa.text("id DESC")],
        schema="claims",
    )


def downgrade() -> None:
    op.drop_index("ix_claim_created_at_id", table_name="claim", schema="claims")

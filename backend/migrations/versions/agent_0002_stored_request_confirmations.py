"""Store the request body and execution result on agent confirmations (ADR 0037)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7f4d2e9a3c6"
down_revision: str | None = "a6e3c1d8f2b5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "confirmation", sa.Column("cli_login_id", sa.Uuid(), nullable=True), schema="agent"
    )
    op.add_column(
        "confirmation", sa.Column("request_body", sa.Text(), nullable=True), schema="agent"
    )
    op.add_column(
        "confirmation",
        sa.Column("executed_at", sa.DateTime(timezone=True), nullable=True),
        schema="agent",
    )
    op.add_column(
        "confirmation", sa.Column("result_status", sa.Integer(), nullable=True), schema="agent"
    )
    op.add_column(
        "confirmation", sa.Column("result_body", sa.Text(), nullable=True), schema="agent"
    )
    op.execute(
        "UPDATE agent.confirmation "
        "SET expires_at = NOW() "
        "WHERE approved IS NULL AND used_at IS NULL AND expires_at > NOW()"
    )


def downgrade() -> None:
    op.drop_column("confirmation", "result_body", schema="agent")
    op.drop_column("confirmation", "result_status", schema="agent")
    op.drop_column("confirmation", "executed_at", schema="agent")
    op.drop_column("confirmation", "request_body", schema="agent")
    op.drop_column("confirmation", "cli_login_id", schema="agent")

"""Streamers by game (2026-12-08): a campaign's Twitch category restriction, and each recorded stream's category
timeline.

Only adds nullable / defaulted columns: existing campaigns and recordings keep every value (no restriction, empty
timeline).

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-08 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("campaigns", schema=None) as batch_op:
        batch_op.add_column(sa.Column("twitch_game", sa.String(length=100), nullable=True))
    with op.batch_alter_table("chat_streams", schema=None) as batch_op:
        batch_op.add_column(sa.Column("games_json", sa.JSON(), server_default="[]", nullable=False))


def downgrade() -> None:
    with op.batch_alter_table("chat_streams", schema=None) as batch_op:
        batch_op.drop_column("games_json")
    with op.batch_alter_table("campaigns", schema=None) as batch_op:
        batch_op.drop_column("twitch_game")

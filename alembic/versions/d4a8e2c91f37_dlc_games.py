"""The game entry a DLC stands for (#153)

Steam sells some collections' games as DLC (SEGA Mega Drive, Halo: MCC). Once
such a game has its own library entry, dlc_games says which one, and
completions go there instead of on the DLC.

Revision ID: d4a8e2c91f37
Revises: c7f2a9d4e610
"""

import sqlalchemy as sa
from alembic import op

revision = "d4a8e2c91f37"
down_revision = "c7f2a9d4e610"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "dlc_games",
        sa.Column("dlc_entry_id", sa.Integer(), sa.ForeignKey("user_library.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("game_entry_id", sa.Integer(), sa.ForeignKey("user_library.id", ondelete="CASCADE"), nullable=False),
    )
    op.create_index("ix_dlc_games_game_entry_id", "dlc_games", ["game_entry_id"])


def downgrade() -> None:
    op.drop_table("dlc_games")

"""Collection membership between library entries, many to many (#153)

games.parent_id said both "DLC of" and "in this collection", so a game could
be in one collection only, on every platform at once. Membership moves to
collection_members, between two library entries: the Steam and PS3 copies of
a collection each hold their own games, and a game can be in several.

parent_id keeps the DLC links and is cleared for collection members.
A member goes under the collection's copy on its own platform; a game listed
on its original platform (NES, Arcade) goes under every copy, as it showed
before.

Downgrade puts parent_id back from the first membership: the old shape holds
only one per game.

Revision ID: c7f2a9d4e610
Revises: b5e8d1f3a7c2
"""

import sqlalchemy as sa
from alembic import op

revision = "c7f2a9d4e610"
down_revision = "b5e8d1f3a7c2"
branch_labels = None
depends_on = None

_LINKED = """
    SELECT c.id AS collection_entry_id, m.id AS member_entry_id, cr.platform = mr.platform AS same_platform
    FROM games g
    JOIN games p ON p.id = g.parent_id
    JOIN game_releases mr ON mr.game_id = g.id
    JOIN user_library m ON m.release_id = mr.id
    JOIN game_releases cr ON cr.game_id = p.id
    JOIN user_library c ON c.release_id = cr.id AND c.user_id = m.user_id
    WHERE g.is_dlc = 0
"""


def upgrade() -> None:
    op.create_table(
        "collection_members",
        sa.Column("collection_entry_id", sa.Integer(), sa.ForeignKey("user_library.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("member_entry_id", sa.Integer(), sa.ForeignKey("user_library.id", ondelete="CASCADE"), primary_key=True),
    )
    op.create_index("ix_collection_members_member_entry_id", "collection_members", ["member_entry_id"])
    op.execute(f"""
        INSERT INTO collection_members (collection_entry_id, member_entry_id)
        WITH linked AS ({_LINKED})
        SELECT collection_entry_id, member_entry_id FROM linked l
        WHERE same_platform
           OR NOT EXISTS (SELECT 1 FROM linked o WHERE o.member_entry_id = l.member_entry_id AND o.same_platform)
    """)
    # Only links now held by the new table: a parent nobody owns stays put.
    op.execute("""
        UPDATE games SET parent_id = NULL
        WHERE is_dlc = 0 AND parent_id IS NOT NULL AND id IN (
            SELECT r.game_id FROM collection_members cm
            JOIN user_library m ON m.id = cm.member_entry_id
            JOIN game_releases r ON r.id = m.release_id
        )
    """)


def downgrade() -> None:
    op.execute("""
        UPDATE games SET parent_id = (
            SELECT cr.game_id FROM collection_members cm
            JOIN user_library m ON m.id = cm.member_entry_id
            JOIN game_releases mr ON mr.id = m.release_id
            JOIN user_library c ON c.id = cm.collection_entry_id
            JOIN game_releases cr ON cr.id = c.release_id
            WHERE mr.game_id = games.id ORDER BY cm.collection_entry_id LIMIT 1
        )
        WHERE is_dlc = 0 AND parent_id IS NULL
    """)
    op.drop_index("ix_collection_members_member_entry_id", table_name="collection_members")
    op.drop_table("collection_members")

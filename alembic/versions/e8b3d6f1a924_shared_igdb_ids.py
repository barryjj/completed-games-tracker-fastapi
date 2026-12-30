"""Let games share an IGDB id

games.igdb_id was unique, so a collection's own Final Fight couldn't be the
IGDB game that another collection's DLC already was. Two records can now point
to the same IGDB game; copies on different platforms still share one record.

SQLite can only drop the constraint by rebuilding the table. That must happen
with foreign keys off, or dropping the old one would delete what points to it.

Downgrade keeps the id on one game each, a full game before DLC.

Revision ID: e8b3d6f1a924
Revises: c7f2a9d4e610
"""

import sqlalchemy as sa
from alembic import op

revision = "e8b3d6f1a924"
down_revision = "c7f2a9d4e610"
branch_labels = None
depends_on = None

_NAMES = {"uq": "uq_%(table_name)s_%(column_0_name)s"}  # the constraint was made without a name


def _rebuild():
    db = op.get_bind()
    if db.execute(sa.text("PRAGMA foreign_keys")).scalar():
        raise RuntimeError("foreign keys are on: rebuilding games would delete the library")
    # Without the option, an id freed by a delete could be handed out again.
    return op.batch_alter_table("games", recreate="always", naming_convention=_NAMES, table_kwargs={"sqlite_autoincrement": True})


def _last_id() -> int:
    return op.get_bind().execute(sa.text("SELECT seq FROM sqlite_sequence WHERE name = 'games'")).scalar() or 0


def _keep_last_id(last: int) -> None:
    op.get_bind().execute(sa.text("UPDATE sqlite_sequence SET seq = max(seq, :last) WHERE name = 'games'"), {"last": last})


def upgrade() -> None:
    last = _last_id()
    with _rebuild() as games:
        games.drop_constraint("uq_games_igdb_id", type_="unique")
    op.create_index("ix_games_igdb_id", "games", ["igdb_id"])
    _keep_last_id(last)


def downgrade() -> None:
    op.execute("""
        UPDATE games SET igdb_id = NULL WHERE igdb_id IS NOT NULL AND id != (
            SELECT o.id FROM games o WHERE o.igdb_id = games.igdb_id ORDER BY o.is_dlc, o.id LIMIT 1
        )
    """)
    op.drop_index("ix_games_igdb_id", table_name="games")
    last = _last_id()
    with _rebuild() as games:
        games.create_unique_constraint("uq_games_igdb_id", ["igdb_id"])
    _keep_last_id(last)

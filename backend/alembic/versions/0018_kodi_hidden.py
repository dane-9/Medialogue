"""Titles and libraries kept out of Kodi.

Revision ID: 0018
Revises: 0017

0001 creates the schema from the current models, so only a database created
before this has to gain the columns; offline SQL starts from 0001.
"""

import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None

_TABLES = ("libraries", "movies", "shows")


def upgrade() -> None:
    if op.get_context().as_sql:
        return
    inspector = sa.inspect(op.get_bind())
    for table in _TABLES:
        if "kodi_hidden" not in {column["name"] for column in inspector.get_columns(table)}:
            op.add_column(table, sa.Column("kodi_hidden", sa.Boolean(), nullable=False, server_default=sa.text("0")))


def downgrade() -> None:
    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} DROP COLUMN kodi_hidden")

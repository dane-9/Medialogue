"""Movies and shows that are never added to the library.

Revision ID: 0013
Revises: 0012

0001 creates the schema from the current models, so a fresh database already
has this table; IF NOT EXISTS covers both.
"""

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE TABLE IF NOT EXISTS title_blocklist ("
        "id CHAR(32) NOT NULL, "
        "media_type VARCHAR(6) NOT NULL, "
        "tmdb_id INTEGER NOT NULL, "
        "title VARCHAR(512) NOT NULL, "
        "year INTEGER, "
        "poster_ref TEXT, "
        "reason TEXT, "
        "created_at DATETIME NOT NULL, "
        "PRIMARY KEY (id), "
        "CONSTRAINT uq_title_blocklist_tmdb UNIQUE (media_type, tmdb_id))"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS title_blocklist")

"""Kodi installations that follow this library.

Revision ID: 0015
Revises: 0014

0001 creates the schema from the current models, so a fresh database already
has this table; IF NOT EXISTS covers both.
"""

from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE TABLE IF NOT EXISTS kodi_devices ("
        "id CHAR(32) NOT NULL, "
        "name VARCHAR(128) NOT NULL, "
        "token_digest VARCHAR(64) NOT NULL, "
        "created_at DATETIME NOT NULL, "
        "last_seen_at DATETIME, "
        "status JSON NOT NULL, "
        "PRIMARY KEY (id), "
        "CONSTRAINT uq_kodi_devices_token UNIQUE (token_digest))"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS kodi_devices")

"""Upgrades set aside until a date.

Revision ID: 0014
Revises: 0013

0001 creates the schema from the current models, so a fresh database already
has this table; IF NOT EXISTS covers both.
"""

from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE TABLE IF NOT EXISTS upgrade_snoozes ("
        "target_key VARCHAR(160) NOT NULL, "
        "snoozed_until DATETIME NOT NULL, "
        "created_at DATETIME NOT NULL, "
        "PRIMARY KEY (target_key))"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS upgrade_snoozes")

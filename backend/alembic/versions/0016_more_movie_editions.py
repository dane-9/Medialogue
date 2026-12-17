"""Give movies already in the library the editions the parser newly knows.

Revision ID: 0016
Revises: 0015

"Special Edition" and a "DC" after the year used to count as no edition. Only
releases without any edition, whether found or chosen by hand, are touched.
"""

import json

import sqlalchemy as sa
from alembic import context, op

from app.parser import parse_release

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None

_NEW = ("Special Edition", "Director's Cut")


def upgrade() -> None:
    # Which rows change depends on the data, so offline SQL has nothing to say.
    if context.is_offline_mode():
        return

    connection = op.get_bind()
    rows = connection.execute(sa.text(
        "SELECT id, raw_release_name, parse_snapshot FROM movie_releases "
        "WHERE parsed_edition IS NULL AND effective_edition IS NULL "
        "AND manual_edition_override IS NULL AND NOT edition_override_active"
    )).mappings().all()
    for row in rows:
        edition = parse_release(row["raw_release_name"]).edition
        if edition not in _NEW:
            continue
        snapshot = row["parse_snapshot"]
        snapshot = json.loads(snapshot) if isinstance(snapshot, str) else dict(snapshot or {})
        connection.execute(
            sa.text("UPDATE movie_releases SET parsed_edition = :edition, effective_edition = :edition, parse_snapshot = :snapshot WHERE id = :id"),
            {"edition": edition, "snapshot": json.dumps({**snapshot, "edition": edition}), "id": row["id"]},
        )


def downgrade() -> None:
    pass

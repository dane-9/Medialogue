"""Index the columns torrents, releases and files are looked up by.

Revision ID: 0017
Revises: 0016

Without them every lookup read its whole table: the Downloads page did so for
each torrent, and so did a qBittorrent poll. 0001 creates the schema from the
current models, so a fresh database already has these; IF NOT EXISTS covers both.
"""

from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None

_INDEXES = {
    "ix_movie_release_torrents_torrent": "movie_release_torrents (torrent_id)",
    "ix_show_release_torrents_torrent": "show_release_torrents (torrent_id)",
    "ix_media_directories_movie_release": "media_directories (movie_release_id)",
    "ix_media_directories_show_release": "media_directories (show_release_id)",
    "ix_episode_media_maps_media_file": "episode_media_maps (media_file_id)",
    "ix_episode_media_maps_show_release": "episode_media_maps (show_release_id)",
    "ix_episodes_season": "episodes (season_id)",
    "ix_show_releases_season": "show_releases (season_id)",
}


def upgrade() -> None:
    for name, target in _INDEXES.items():
        op.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {target}")


def downgrade() -> None:
    for name in _INDEXES:
        op.execute(f"DROP INDEX IF EXISTS {name}")

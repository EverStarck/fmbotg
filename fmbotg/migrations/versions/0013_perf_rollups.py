"""Pre-aggregated per-user play rollups and covering index for fast stats queries

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-16
"""
import sqlalchemy as sa
from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_user_plays_user_artist_time", "user_plays", ["user_id", "artist_key", "played_at"])

    op.create_table(
        "user_play_totals",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("playcount", sa.Integer(), nullable=False),
        sa.Column("min_played_at", sa.BigInteger(), nullable=False),
        sa.Column("max_played_at", sa.BigInteger(), nullable=False),
    )

    op.create_table(
        "user_artists",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("artist_key", sa.String(512), primary_key=True),
        sa.Column("artist", sa.String(512), nullable=False),
        sa.Column("playcount", sa.Integer(), nullable=False),
        sa.Column("first_played_at", sa.BigInteger(), nullable=False),
        sa.Column("last_played_at", sa.BigInteger(), nullable=False),
    )

    op.create_table(
        "user_albums",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("artist_key", sa.String(512), primary_key=True),
        sa.Column("album_key", sa.String(512), primary_key=True),
        sa.Column("artist", sa.String(512), nullable=False),
        sa.Column("album", sa.String(512), nullable=False),
        sa.Column("playcount", sa.Integer(), nullable=False),
        sa.Column("first_played_at", sa.BigInteger(), nullable=False),
        sa.Column("last_played_at", sa.BigInteger(), nullable=False),
    )

    op.create_table(
        "user_tracks",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("artist_key", sa.String(512), primary_key=True),
        sa.Column("track_key", sa.String(512), primary_key=True),
        sa.Column("artist", sa.String(512), nullable=False),
        sa.Column("track", sa.String(512), nullable=False),
        sa.Column("playcount", sa.Integer(), nullable=False),
        sa.Column("first_played_at", sa.BigInteger(), nullable=False),
        sa.Column("last_played_at", sa.BigInteger(), nullable=False),
    )

    # Backfill from existing plays before creating secondary indexes
    op.execute("""
        INSERT INTO user_play_totals (user_id, playcount, min_played_at, max_played_at)
        SELECT user_id, COUNT(*), MIN(played_at), MAX(played_at)
        FROM user_plays
        GROUP BY user_id
    """)
    op.execute("""
        INSERT INTO user_artists (user_id, artist_key, artist, playcount, first_played_at, last_played_at)
        SELECT user_id, artist_key, MAX(artist), COUNT(*), MIN(played_at), MAX(played_at)
        FROM user_plays
        GROUP BY user_id, artist_key
    """)
    op.execute("""
        INSERT INTO user_albums (user_id, artist_key, album_key, artist, album, playcount, first_played_at, last_played_at)
        SELECT user_id, artist_key, album_key, MAX(artist), MAX(album), COUNT(*), MIN(played_at), MAX(played_at)
        FROM user_plays
        WHERE album_key IS NOT NULL
        GROUP BY user_id, artist_key, album_key
    """)
    op.execute("""
        INSERT INTO user_tracks (user_id, artist_key, track_key, artist, track, playcount, first_played_at, last_played_at)
        SELECT user_id, artist_key, track_key, MAX(artist), MAX(track), COUNT(*), MIN(played_at), MAX(played_at)
        FROM user_plays
        GROUP BY user_id, artist_key, track_key
    """)

    op.create_index("ix_user_artists_top", "user_artists", ["user_id", "playcount", "artist"])
    op.create_index("ix_user_artists_first", "user_artists", ["user_id", "first_played_at", "playcount", "artist"])
    op.create_index("ix_user_artists_key", "user_artists", ["artist_key", "user_id", "playcount", "artist"])

    op.create_index("ix_user_albums_top", "user_albums", ["user_id", "playcount", "album", "artist"])
    op.create_index("ix_user_albums_artist_top", "user_albums", ["user_id", "artist_key", "playcount", "album", "artist"])
    op.create_index("ix_user_albums_key", "user_albums", ["artist_key", "album_key", "user_id", "playcount", "artist", "album"])

    op.create_index("ix_user_tracks_top", "user_tracks", ["user_id", "playcount", "track", "artist"])
    op.create_index("ix_user_tracks_artist_top", "user_tracks", ["user_id", "artist_key", "playcount", "track", "artist"])
    op.create_index("ix_user_tracks_key", "user_tracks", ["artist_key", "track_key", "user_id", "playcount", "artist", "track"])

    op.execute("ANALYZE")


def downgrade() -> None:
    op.drop_table("user_tracks")
    op.drop_table("user_albums")
    op.drop_table("user_artists")
    op.drop_table("user_play_totals")
    op.drop_index("ix_user_plays_user_artist_time", table_name="user_plays")

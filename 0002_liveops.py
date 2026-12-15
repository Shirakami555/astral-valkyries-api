"""LiveOps tables: daily_logins, player_quests, gacha_banners.

Revision ID: 0002_liveops
Revises: 0001_initial
Create Date: 2026-12-14
"""

from alembic import op
import sqlalchemy as sa

revision = "0002_liveops"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "daily_logins",
        sa.Column("player_id", sa.Text(),
                  sa.ForeignKey("players.id"), nullable=False),
        sa.Column("login_date", sa.Text(), nullable=False),
        sa.Column("day_index", sa.Integer(), nullable=False),
        sa.Column("claimed_at", sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint("player_id", "login_date"),
    )
    op.create_table(
        "player_quests",
        sa.Column("player_id", sa.Text(),
                  sa.ForeignKey("players.id"), nullable=False),
        sa.Column("quest_date", sa.Text(), nullable=False),
        sa.Column("quest_id", sa.Text(), nullable=False),
        sa.Column("progress", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("claimed", sa.Integer(), nullable=False, server_default="0"),
        sa.PrimaryKeyConstraint("player_id", "quest_date", "quest_id"),
    )
    op.create_table(
        "gacha_banners",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("featured_char_id", sa.Text(), nullable=False),
        sa.Column("start_time", sa.Float(), nullable=False),
        sa.Column("end_time", sa.Float(), nullable=False),
        sa.Column("image_url", sa.Text()),
    )


def downgrade() -> None:
    op.drop_table("gacha_banners")
    op.drop_table("player_quests")
    op.drop_table("daily_logins")

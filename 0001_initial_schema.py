"""Initial schema: players, characters, meta-game, PvP, ledger.

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-14
"""

from alembic import op
import sqlalchemy as sa

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "players",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("gold", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("star_gem", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("character_exp", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("player_exp", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("stamina", sa.Integer(), nullable=False, server_default="120"),
        sa.Column("highest_stage_id", sa.Text()),
        sa.Column("last_afk_claim_at", sa.Float(), nullable=False),
        sa.Column("afk_equipment_remainder", sa.Float(), nullable=False,
                  server_default="0"),
        sa.Column("created_at", sa.Float(), nullable=False),
        sa.Column("device_id", sa.Text(), unique=True),
        sa.Column("email", sa.Text(), unique=True),
        sa.Column("password_hash", sa.Text()),
    )
    op.create_table(
        "player_characters",
        sa.Column("instance_id", sa.Text(), primary_key=True),
        sa.Column("player_id", sa.Text(),
                  sa.ForeignKey("players.id"), nullable=False),
        sa.Column("character_id", sa.Text(), nullable=False),
        sa.Column("level", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("stars", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.Float(), nullable=False),
    )
    op.create_index("ix_player_characters_player",
                    "player_characters", ["player_id"])
    op.create_table(
        "player_items",
        sa.Column("player_id", sa.Text(),
                  sa.ForeignKey("players.id"), nullable=False),
        sa.Column("item_id", sa.Text(), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False, server_default="0"),
        sa.PrimaryKeyConstraint("player_id", "item_id"),
    )
    op.create_table(
        "gacha_pity",
        sa.Column("player_id", sa.Text(),
                  sa.ForeignKey("players.id"), nullable=False),
        sa.Column("banner_key", sa.Text(), nullable=False),
        sa.Column("pulls_since_ssr", sa.Integer(), nullable=False,
                  server_default="0"),
        sa.PrimaryKeyConstraint("player_id", "banner_key"),
    )
    op.create_table(
        "pvp_defense",
        sa.Column("player_id", sa.Text(),
                  sa.ForeignKey("players.id"), primary_key=True),
        sa.Column("team_json", sa.Text(), nullable=False),
        sa.Column("team_power", sa.Float(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.Float(), nullable=False),
    )
    op.create_table(
        "pvp_ratings",
        sa.Column("player_id", sa.Text(),
                  sa.ForeignKey("players.id"), primary_key=True),
        sa.Column("rating", sa.Integer(), nullable=False, server_default="1000"),
        sa.Column("wins", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("losses", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_table(
        "resonance_slots",
        sa.Column("player_id", sa.Text(),
                  sa.ForeignKey("players.id"), nullable=False),
        sa.Column("slot_index", sa.Integer(), nullable=False),
        sa.Column("instance_id", sa.Text(), nullable=False),
        sa.Column("assigned_at", sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint("player_id", "slot_index"),
        sa.UniqueConstraint("player_id", "instance_id"),
    )
    op.create_table(
        "equipment_master",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("slot", sa.Text(), nullable=False),
        sa.Column("rarity", sa.Text(), nullable=False),
        sa.Column("set_id", sa.Text(), nullable=False),
        sa.Column("base_hp", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("base_atk", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("base_def", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_table(
        "player_equipment",
        sa.Column("instance_id", sa.Text(), primary_key=True),
        sa.Column("player_id", sa.Text(),
                  sa.ForeignKey("players.id"), nullable=False),
        sa.Column("equipment_id", sa.Text(),
                  sa.ForeignKey("equipment_master.id"), nullable=False),
        sa.Column("enhance_level", sa.Integer(), nullable=False,
                  server_default="0"),
        sa.Column("equipped_instance_id", sa.Text()),
        sa.Column("created_at", sa.Float(), nullable=False),
    )
    op.create_table(
        "tower_floors",
        sa.Column("floor", sa.Integer(), primary_key=True),
        sa.Column("enemy_power", sa.Integer(), nullable=False),
        sa.Column("reward_gold", sa.Integer(), nullable=False),
        sa.Column("reward_character_exp", sa.Integer(), nullable=False),
        sa.Column("reward_star_gem", sa.Integer(), nullable=False,
                  server_default="0"),
    )
    op.create_table(
        "player_tower",
        sa.Column("player_id", sa.Text(),
                  sa.ForeignKey("players.id"), primary_key=True),
        sa.Column("highest_floor", sa.Integer(), nullable=False,
                  server_default="0"),
    )
    op.create_table(
        "ledger",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("player_id", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("detail_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Float(), nullable=False),
    )


def downgrade() -> None:
    for table in ("ledger", "player_tower", "tower_floors",
                  "player_equipment", "equipment_master", "resonance_slots",
                  "pvp_ratings", "pvp_defense", "gacha_pity", "player_items",
                  "player_characters", "players"):
        op.drop_table(table)

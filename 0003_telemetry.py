"""Closed Beta tables: telemetry, feedback, redeem codes.

Revision ID: 0003_telemetry
Revises: 0002_liveops
Create Date: 2026-12-14
"""

from alembic import op
import sqlalchemy as sa

revision = "0003_telemetry"
down_revision = "0002_liveops"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "telemetry_events",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("player_id", sa.Text(), nullable=False),
        sa.Column("event_name", sa.Text(), nullable=False),
        sa.Column("properties_json", sa.Text(), nullable=False,
                  server_default="{}"),
        sa.Column("app_version", sa.Text()),
        sa.Column("platform", sa.Text()),
        sa.Column("created_at", sa.Float(), nullable=False),
    )
    op.create_index("ix_telemetry_event", "telemetry_events", ["event_name"])
    op.create_table(
        "feedback_reports",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("player_id", sa.Text(), nullable=False),
        sa.Column("category", sa.Text(), nullable=False, server_default="bug"),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("device_info", sa.Text()),
        sa.Column("app_version", sa.Text()),
        sa.Column("created_at", sa.Float(), nullable=False),
    )
    op.create_table(
        "redeem_codes",
        sa.Column("code", sa.Text(), primary_key=True),
        sa.Column("rewards_json", sa.Text(), nullable=False),
        sa.Column("max_uses", sa.Integer()),
        sa.Column("uses", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("expires_at", sa.Float()),
    )
    op.create_table(
        "code_redemptions",
        sa.Column("player_id", sa.Text(), nullable=False),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("redeemed_at", sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint("player_id", "code"),
    )


def downgrade() -> None:
    op.drop_table("code_redemptions")
    op.drop_table("redeem_codes")
    op.drop_table("feedback_reports")
    op.drop_table("telemetry_events")

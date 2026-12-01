"""finder-v3: discovered campaigns, rule gaps, browser action log, chat recordings; campaign rule columns and the
`paused` status; crowd and Gemini scores per candidate.

Only adds tables and columns (nullable or with a default) and widens the campaign status CHECK to allow 'paused':
existing campaigns, sources, candidates, clips and posts (approved or published ones included) keep every value.

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-28 10:44:14.298981
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import clipforge.db.models

STATUS_OLD = "status IN ('active', 'drained', 'ended')"
STATUS_NEW = "status IN ('active', 'drained', 'ended', 'paused')"


revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "discovered_campaigns",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("org", sa.Text(), nullable=False),
        sa.Column("hosted_on", sa.String(length=16), nullable=False),
        sa.Column("rate_usd", sa.Float(), nullable=True),
        sa.Column("budget_paid_usd", sa.Float(), nullable=True),
        sa.Column("budget_total_usd", sa.Float(), nullable=True),
        sa.Column("participants", sa.Integer(), nullable=True),
        sa.Column("platforms", sa.JSON(), nullable=False),
        sa.Column("rules_json", sa.JSON(), nullable=False),
        sa.Column("decision", sa.String(length=16), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("campaign_id", sa.Integer(), nullable=True),
        sa.Column("message_id", sa.Integer(), nullable=True),
        sa.Column("first_seen_at", clipforge.db.models.UTCDateTime(), nullable=False),
        sa.Column("last_seen_at", clipforge.db.models.UTCDateTime(), nullable=False),
        sa.Column("checked_on", sa.Date(), nullable=True),
        sa.Column("page_hash", sa.String(length=64), nullable=True),
        sa.ForeignKeyConstraint(
            ["campaign_id"], ["campaigns.id"], name=op.f("fk_discovered_campaigns_campaign_id_campaigns")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_discovered_campaigns")),
        sa.UniqueConstraint("url", name=op.f("uq_discovered_campaigns_url")),
    )
    op.create_table(
        "rule_gaps",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("at", clipforge.db.models.UTCDateTime(), nullable=False),
        sa.Column("last_seen_at", clipforge.db.models.UTCDateTime(), nullable=False),
        sa.Column("campaign_name", sa.Text(), nullable=False),
        sa.Column("campaign_url", sa.Text(), nullable=False),
        sa.Column("campaign_id", sa.Integer(), nullable=True),
        sa.Column("rate_usd", sa.Float(), nullable=True),
        sa.Column("budget_remaining_usd", sa.Float(), nullable=True),
        sa.Column("rule_key", sa.String(length=64), nullable=False),
        sa.Column("rule_text", sa.Text(), nullable=False),
        sa.Column("category", sa.String(length=32), nullable=False),
        sa.Column("verdict", sa.String(length=16), nullable=False),
        sa.Column("why", sa.Text(), nullable=False),
        sa.Column("stage", sa.String(length=16), nullable=False),
        sa.Column("enhancement", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(["campaign_id"], ["campaigns.id"], name=op.f("fk_rule_gaps_campaign_id_campaigns")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_rule_gaps")),
        sa.UniqueConstraint("campaign_url", "stage", "rule_key", name=op.f("uq_rule_gaps_campaign_url_stage_rule_key")),
    )
    with op.batch_alter_table("rule_gaps", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_rule_gaps_at"), ["at"], unique=False)
        batch_op.create_index(batch_op.f("ix_rule_gaps_category"), ["category"], unique=False)

    op.create_table(
        "chat_streams",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("login", sa.String(length=32), nullable=False),
        sa.Column("broadcaster_id", sa.String(length=32), nullable=False),
        sa.Column("stream_id", sa.String(length=32), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("started_at", clipforge.db.models.UTCDateTime(), nullable=False),
        sa.Column("ended_at", clipforge.db.models.UTCDateTime(), nullable=True),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("messages", sa.Integer(), nullable=False),
        sa.Column("gaps_json", sa.JSON(), nullable=False),
        sa.Column("vod_id", sa.String(length=32), nullable=True),
        sa.Column("source_id", sa.Integer(), nullable=True),
        sa.Column("linked_at", clipforge.db.models.UTCDateTime(), nullable=True),
        sa.ForeignKeyConstraint(["source_id"], ["sources.id"], name=op.f("fk_chat_streams_source_id_sources")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_chat_streams")),
        sa.UniqueConstraint("stream_id", name=op.f("uq_chat_streams_stream_id")),
    )
    with op.batch_alter_table("chat_streams", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_chat_streams_login"), ["login"], unique=False)

    op.create_table(
        "cr_actions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("at", clipforge.db.models.UTCDateTime(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("post_id", sa.Integer(), nullable=True),
        sa.Column("outcome", sa.String(length=16), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(["post_id"], ["posts.id"], name=op.f("fk_cr_actions_post_id_posts")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_cr_actions")),
    )
    with op.batch_alter_table("cr_actions", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_cr_actions_at"), ["at"], unique=False)

    with op.batch_alter_table("campaigns", schema=None) as batch_op:
        batch_op.add_column(sa.Column("auto_register_vods", sa.Boolean(), server_default="0", nullable=False))
        batch_op.add_column(sa.Column("min_clip_s", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("max_clip_s", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("rules_json", sa.JSON(), server_default="[]", nullable=False))
        batch_op.add_column(sa.Column("source_page_url", sa.Text(), nullable=True))
        batch_op.drop_constraint(op.f("ck_campaigns_campaign_status"), type_="check")
        batch_op.create_check_constraint(op.f("ck_campaigns_campaign_status"), STATUS_NEW)

    with op.batch_alter_table("sources", schema=None) as batch_op:
        batch_op.add_column(sa.Column("recorded_at", clipforge.db.models.UTCDateTime(), nullable=True))
    with op.batch_alter_table("posts", schema=None) as batch_op:
        batch_op.add_column(sa.Column("publish_mode", sa.String(length=16), nullable=True))
    with op.batch_alter_table("candidates", schema=None) as batch_op:
        batch_op.add_column(sa.Column("crowd_score", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("watched_score", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("crowd_json", sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column("gemini_json", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("posts", schema=None) as batch_op:
        batch_op.drop_column("publish_mode")
    with op.batch_alter_table("sources", schema=None) as batch_op:
        batch_op.drop_column("recorded_at")
    with op.batch_alter_table("candidates", schema=None) as batch_op:
        batch_op.drop_column("gemini_json")
        batch_op.drop_column("crowd_json")
        batch_op.drop_column("watched_score")
        batch_op.drop_column("crowd_score")

    with op.batch_alter_table("campaigns", schema=None) as batch_op:
        batch_op.drop_constraint(op.f("ck_campaigns_campaign_status"), type_="check")
        batch_op.create_check_constraint(op.f("ck_campaigns_campaign_status"), STATUS_OLD)
        batch_op.drop_column("source_page_url")
        batch_op.drop_column("rules_json")
        batch_op.drop_column("max_clip_s")
        batch_op.drop_column("min_clip_s")
        batch_op.drop_column("auto_register_vods")

    with op.batch_alter_table("cr_actions", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_cr_actions_at"))

    op.drop_table("cr_actions")
    with op.batch_alter_table("chat_streams", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_chat_streams_login"))

    op.drop_table("chat_streams")
    with op.batch_alter_table("rule_gaps", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_rule_gaps_category"))
        batch_op.drop_index(batch_op.f("ix_rule_gaps_at"))

    op.drop_table("rule_gaps")
    op.drop_table("discovered_campaigns")

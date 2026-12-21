"""add_notification_tables

Revision ID: e20fd421250b
Revises: 72156e1bb530
Create Date: 2026-12-07 15:39:24.088164

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e20fd421250b'
down_revision: Union[str, None] = '72156e1bb530'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bigint_pk = sa.BigInteger().with_variant(sa.Integer(), "sqlite")

    op.create_table(
        "notifications",
        sa.Column("id", bigint_pk, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id"), nullable=True),
        sa.Column("store_id", sa.Integer(), sa.ForeignKey("stores.id", ondelete="SET NULL"), nullable=True),
        sa.Column("scope", sa.String(30), server_default="tenant", nullable=False),
        sa.Column("event_code", sa.String(100), nullable=False),
        sa.Column("category", sa.String(50), server_default="system", nullable=False),
        sa.Column("priority", sa.String(20), server_default="normal", nullable=False),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("data_payload", sa.JSON(), nullable=True),
        sa.Column("entity_type", sa.String(50), nullable=True),
        sa.Column("entity_id", sa.Integer(), nullable=True),
        sa.Column("sender_type", sa.String(30), server_default="system", nullable=False),
        sa.Column("sender_id", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(30), server_default="dispatched", nullable=False),
        sa.Column("scheduled_at", sa.DateTime(), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("idempotency_key", sa.String(191), nullable=True),
        sa.Column("is_deleted", sa.Boolean(), server_default=sa.text("0"), nullable=False),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), onupdate=sa.func.now(), nullable=False),
        sa.UniqueConstraint("idempotency_key", name="uq_notifications_idempotency_key"),
    )
    op.create_index("ix_notifications_tenant_id", "notifications", ["tenant_id"], unique=False)
    op.create_index("ix_notifications_store_id", "notifications", ["store_id"], unique=False)
    op.create_index("ix_notifications_scope", "notifications", ["scope"], unique=False)
    op.create_index("ix_notifications_event_code", "notifications", ["event_code"], unique=False)
    op.create_index("ix_notifications_category", "notifications", ["category"], unique=False)
    op.create_index("ix_notifications_priority", "notifications", ["priority"], unique=False)
    op.create_index("ix_notifications_status", "notifications", ["status"], unique=False)
    op.create_index("ix_notifications_scheduled_at", "notifications", ["scheduled_at"], unique=False)
    op.create_index("ix_notifications_is_deleted", "notifications", ["is_deleted"], unique=False)
    op.create_index("ix_notifications_tenant_created", "notifications", ["tenant_id", "created_at"], unique=False)
    op.create_index("ix_notifications_tenant_store_cat", "notifications", ["tenant_id", "store_id", "category"], unique=False)
    op.create_index("ix_notifications_entity", "notifications", ["entity_type", "entity_id"], unique=False)
    op.create_index("ix_notifications_status_sched", "notifications", ["status", "scheduled_at"], unique=False)

    op.create_table(
        "notification_recipients",
        sa.Column("id", bigint_pk, primary_key=True, autoincrement=True),
        sa.Column("notification_id", bigint_pk, sa.ForeignKey("notifications.id", ondelete="CASCADE"), nullable=False),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id"), nullable=True),
        sa.Column("store_id", sa.Integer(), sa.ForeignKey("stores.id", ondelete="SET NULL"), nullable=True),
        sa.Column("recipient_type", sa.String(30), nullable=False),
        sa.Column("recipient_id", sa.Integer(), nullable=False),
        sa.Column("is_read", sa.Boolean(), server_default=sa.text("0"), nullable=False),
        sa.Column("read_at", sa.DateTime(), nullable=True),
        sa.Column("is_archived", sa.Boolean(), server_default=sa.text("0"), nullable=False),
        sa.Column("archived_at", sa.DateTime(), nullable=True),
        sa.Column("is_deleted", sa.Boolean(), server_default=sa.text("0"), nullable=False),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), onupdate=sa.func.now(), nullable=False),
        sa.UniqueConstraint("notification_id", "recipient_type", "recipient_id", name="uq_notif_recipient"),
    )
    op.create_index("ix_notification_recipients_notification_id", "notification_recipients", ["notification_id"], unique=False)
    op.create_index("ix_notification_recipients_tenant_id", "notification_recipients", ["tenant_id"], unique=False)
    op.create_index("ix_notification_recipients_store_id", "notification_recipients", ["store_id"], unique=False)
    op.create_index("ix_notification_recipients_recipient_type", "notification_recipients", ["recipient_type"], unique=False)
    op.create_index("ix_notification_recipients_recipient_id", "notification_recipients", ["recipient_id"], unique=False)
    op.create_index("ix_notification_recipients_is_read", "notification_recipients", ["is_read"], unique=False)
    op.create_index("ix_notification_recipients_is_archived", "notification_recipients", ["is_archived"], unique=False)
    op.create_index("ix_notification_recipients_is_deleted", "notification_recipients", ["is_deleted"], unique=False)
    op.create_index(
        "ix_notif_recipient_inbox",
        "notification_recipients",
        ["tenant_id", "recipient_type", "recipient_id", "is_deleted", "is_archived", "is_read", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_notif_recipient_actor",
        "notification_recipients",
        ["recipient_type", "recipient_id", "is_deleted"],
        unique=False,
    )

    op.create_table(
        "notification_preferences",
        sa.Column("id", bigint_pk, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("actor_type", sa.String(30), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("event_code", sa.String(100), server_default="GLOBAL", nullable=False),
        sa.Column("in_app_enabled", sa.Boolean(), server_default=sa.text("1"), nullable=False),
        sa.Column("email_enabled", sa.Boolean(), server_default=sa.text("1"), nullable=False),
        sa.Column("sms_enabled", sa.Boolean(), server_default=sa.text("1"), nullable=False),
        sa.Column("whatsapp_enabled", sa.Boolean(), server_default=sa.text("1"), nullable=False),
        sa.Column("push_enabled", sa.Boolean(), server_default=sa.text("0"), nullable=False),
        sa.Column("digest_mode", sa.String(30), server_default="immediate", nullable=False),
        sa.Column("quiet_hours_start", sa.Time(), nullable=True),
        sa.Column("quiet_hours_end", sa.Time(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), onupdate=sa.func.now(), nullable=False),
        sa.UniqueConstraint("tenant_id", "actor_type", "actor_id", "event_code", name="uq_notif_pref_actor_event"),
    )
    op.create_index("ix_notification_preferences_tenant_id", "notification_preferences", ["tenant_id"], unique=False)
    op.create_index("ix_notification_preferences_actor_type", "notification_preferences", ["actor_type"], unique=False)
    op.create_index("ix_notification_preferences_actor_id", "notification_preferences", ["actor_id"], unique=False)
    op.create_index("ix_notification_preferences_event_code", "notification_preferences", ["event_code"], unique=False)
    op.create_index(
        "ix_notif_pref_actor_lookup",
        "notification_preferences",
        ["tenant_id", "actor_type", "actor_id"],
        unique=False,
    )

    op.create_table(
        "notification_templates",
        sa.Column("id", bigint_pk, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id"), nullable=True),
        sa.Column(
            "tenant_scope_key",
            sa.Integer(),
            sa.Computed("COALESCE(tenant_id, 0)", persisted=False),
            nullable=False,
        ),
        sa.Column("event_code", sa.String(100), nullable=False),
        sa.Column("channel", sa.String(30), nullable=False),
        sa.Column("locale", sa.String(16), server_default="en", nullable=False),
        sa.Column("subject_template", sa.String(255), nullable=True),
        sa.Column("body_template", sa.Text(), nullable=False),
        sa.Column("external_template_name", sa.String(100), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("1"), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), onupdate=sa.func.now(), nullable=False),
        sa.UniqueConstraint(
            "tenant_scope_key",
            "event_code",
            "channel",
            "locale",
            name="uq_notif_template_scope_event_channel_locale",
        ),
    )
    op.create_index("ix_notification_templates_tenant_id", "notification_templates", ["tenant_id"], unique=False)
    op.create_index("ix_notification_templates_event_code", "notification_templates", ["event_code"], unique=False)
    op.create_index("ix_notification_templates_channel", "notification_templates", ["channel"], unique=False)
    op.create_index("ix_notification_templates_is_active", "notification_templates", ["is_active"], unique=False)
    op.create_index(
        "ix_notif_template_lookup",
        "notification_templates",
        ["tenant_id", "event_code", "channel", "is_active"],
        unique=False,
    )

    op.create_table(
        "notification_delivery_logs",
        sa.Column("id", bigint_pk, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id"), nullable=True),
        sa.Column("notification_id", bigint_pk, sa.ForeignKey("notifications.id", ondelete="CASCADE"), nullable=False),
        sa.Column("recipient_id", bigint_pk, sa.ForeignKey("notification_recipients.id", ondelete="SET NULL"), nullable=True),
        sa.Column("channel", sa.String(30), nullable=False),
        sa.Column("destination", sa.String(255), nullable=True),
        sa.Column("status", sa.String(30), server_default="pending", nullable=False),
        sa.Column("provider_name", sa.String(50), nullable=True),
        sa.Column("provider_message_id", sa.String(150), nullable=True),
        sa.Column("attempt_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("max_attempts", sa.Integer(), server_default=sa.text("3"), nullable=False),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("next_retry_at", sa.DateTime(), nullable=True),
        sa.Column("sent_at", sa.DateTime(), nullable=True),
        sa.Column("delivered_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), onupdate=sa.func.now(), nullable=False),
    )
    op.create_index("ix_notification_delivery_logs_tenant_id", "notification_delivery_logs", ["tenant_id"], unique=False)
    op.create_index("ix_notification_delivery_logs_notification_id", "notification_delivery_logs", ["notification_id"], unique=False)
    op.create_index("ix_notification_delivery_logs_recipient_id", "notification_delivery_logs", ["recipient_id"], unique=False)
    op.create_index("ix_notification_delivery_logs_channel", "notification_delivery_logs", ["channel"], unique=False)
    op.create_index("ix_notification_delivery_logs_status", "notification_delivery_logs", ["status"], unique=False)
    op.create_index("ix_notification_delivery_logs_provider_message_id", "notification_delivery_logs", ["provider_message_id"], unique=False)
    op.create_index("ix_notification_delivery_logs_next_retry_at", "notification_delivery_logs", ["next_retry_at"], unique=False)
    op.create_index("ix_notif_delivery_retry", "notification_delivery_logs", ["tenant_id", "status", "next_retry_at"], unique=False)
    op.create_index("ix_notif_delivery_notif_chan", "notification_delivery_logs", ["notification_id", "channel"], unique=False)
    op.create_index("ix_notif_delivery_created", "notification_delivery_logs", ["tenant_id", "created_at"], unique=False)


def downgrade() -> None:
    op.drop_table("notification_delivery_logs")
    op.drop_table("notification_templates")
    op.drop_table("notification_preferences")
    op.drop_table("notification_recipients")
    op.drop_table("notifications")

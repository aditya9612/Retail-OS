"""reconcile storefront_settings and document_settings schema

Revision ID: f7e8d9c0b1a2
Revises: e1f6a2b4c9d0
Create Date: 2026-12-08 18:45:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f7e8d9c0b1a2"
down_revision: Union[str, None] = "e1f6a2b4c9d0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _add_missing_columns(table_name: str, columns: list[sa.Column]) -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = {c["name"] for c in inspector.get_columns(table_name)}
    for col in columns:
        if col.name not in existing:
            op.add_column(table_name, col)


def _rename_or_copy_column(
    table_name: str,
    old_name: str,
    new_col: sa.Column,
) -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = {c["name"] for c in inspector.get_columns(table_name)}
    new_name = new_col.name
    if new_name in existing:
        if old_name in existing:
            op.execute(
                sa.text(
                    f"UPDATE {table_name} SET {new_name} = COALESCE({new_name}, {old_name}) "
                    f"WHERE {old_name} IS NOT NULL"
                )
            )
        return
    if old_name in existing:
        with op.batch_alter_table(table_name) as batch_op:
            batch_op.alter_column(
                old_name,
                new_column_name=new_name,
                existing_type=new_col.type,
                existing_nullable=new_col.nullable,
            )
    else:
        op.add_column(table_name, new_col)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "document_settings" in tables:
        doc_cols = {c["name"]: c for c in inspector.get_columns("document_settings")}
        if "phone" in doc_cols:
            with op.batch_alter_table("document_settings") as batch_op:
                batch_op.alter_column(
                    "phone",
                    existing_type=sa.String(length=20),
                    type_=sa.String(length=25),
                    existing_nullable=True,
                )

        _add_missing_columns(
            "document_settings",
            [
                sa.Column("country", sa.String(100), nullable=True),
                sa.Column("state", sa.String(100), nullable=True),
                sa.Column("city", sa.String(100), nullable=True),
                sa.Column("pincode", sa.String(20), nullable=True),
                sa.Column("pan_number", sa.String(20), nullable=True),
                sa.Column("cin_number", sa.String(30), nullable=True),
                sa.Column("fssai_license", sa.String(30), nullable=True),
                sa.Column("currency", sa.String(10), server_default="INR", nullable=True),
                sa.Column("currency_symbol", sa.String(10), server_default="₹", nullable=True),
                sa.Column("timezone", sa.String(64), server_default="Asia/Kolkata", nullable=True),
                sa.Column("date_format", sa.String(30), server_default="DD/MM/YYYY", nullable=True),
                sa.Column("time_format", sa.String(10), server_default="12h", nullable=True),
                sa.Column("bank_account_details", sa.Text(), nullable=True),
                sa.Column("invoice_start_number", sa.Integer(), server_default="1", nullable=False),
                sa.Column("sequence_reset_frequency", sa.String(20), server_default="yearly", nullable=True),
                sa.Column("document_template", sa.String(30), server_default="modern", nullable=True),
                sa.Column("signature_image_url", sa.String(500), nullable=True),
            ],
        )

    if "storefront_settings" in tables:
        _rename_or_copy_column(
            "storefront_settings",
            "terms_and_conditions",
            sa.Column("terms_conditions", sa.Text(), nullable=True),
        )
        _rename_or_copy_column(
            "storefront_settings",
            "refund_policy",
            sa.Column("return_policy", sa.Text(), nullable=True),
        )
        _rename_or_copy_column(
            "storefront_settings",
            "maintenance_mode",
            sa.Column("is_maintenance_mode", sa.Boolean(), server_default=sa.false(), nullable=False),
        )

        _add_missing_columns(
            "storefront_settings",
            [
                sa.Column("og_image_url", sa.String(500), nullable=True),
                sa.Column("og_title", sa.String(255), nullable=True),
                sa.Column("og_description", sa.Text(), nullable=True),
                sa.Column("canonical_url", sa.String(255), nullable=True),
                sa.Column("robots_meta", sa.String(100), server_default="index,follow", nullable=True),
                sa.Column("sitemap_enabled", sa.Boolean(), server_default=sa.true(), nullable=False),
                sa.Column("domain_verified", sa.Boolean(), server_default=sa.false(), nullable=False),
                sa.Column("domain_verification_token", sa.String(100), nullable=True),
                sa.Column("domain_verified_at", sa.DateTime(), nullable=True),
                sa.Column("shipping_policy", sa.Text(), nullable=True),
                sa.Column("faq", sa.Text(), nullable=True),
                sa.Column("pages_publish_status", sa.JSON(), nullable=True),
                sa.Column("contact_email", sa.String(255), nullable=True),
                sa.Column("contact_phone", sa.String(50), nullable=True),
                sa.Column("alternate_phone", sa.String(25), nullable=True),
                sa.Column("address", sa.String(500), nullable=True),
                sa.Column("country", sa.String(100), nullable=True),
                sa.Column("state", sa.String(100), nullable=True),
                sa.Column("city", sa.String(100), nullable=True),
                sa.Column("pincode", sa.String(20), nullable=True),
                sa.Column("google_maps_url", sa.String(500), nullable=True),
                sa.Column("business_hours", sa.String(500), nullable=True),
                sa.Column("youtube_url", sa.String(500), nullable=True),
                sa.Column("linkedin_url", sa.String(500), nullable=True),
                sa.Column("other_social_links", sa.JSON(), nullable=True),
                sa.Column("custom_css", sa.Text(), nullable=True),
                sa.Column("custom_js", sa.Text(), nullable=True),
                sa.Column(
                    "maintenance_message",
                    sa.String(500),
                    server_default="We are currently performing maintenance. Please check back soon!",
                    nullable=True,
                ),
            ],
        )

        # Align defaults with ORM (show_out_of_stock=True, guest_checkout=False)
        with op.batch_alter_table("storefront_settings") as batch_op:
            batch_op.alter_column(
                "show_out_of_stock",
                existing_type=sa.Boolean(),
                existing_nullable=False,
                server_default=sa.true(),
            )
            batch_op.alter_column(
                "guest_checkout",
                existing_type=sa.Boolean(),
                existing_nullable=False,
                server_default=sa.false(),
            )

    if "storefront_custom_pages" not in tables:
        op.create_table(
            "storefront_custom_pages",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id"), nullable=False, index=True),
            sa.Column("store_id", sa.Integer(), sa.ForeignKey("stores.id"), nullable=True, index=True),
            sa.Column("title", sa.String(200), nullable=False),
            sa.Column("slug", sa.String(120), nullable=False, index=True),
            sa.Column("content", sa.Text(), nullable=True),
            sa.Column("is_published", sa.Boolean(), server_default=sa.true(), nullable=False),
            sa.Column("display_order", sa.Integer(), server_default="0", nullable=False),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("tenant_id", "store_id", "slug", name="uq_sf_custom_page_tenant_store_slug"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "storefront_custom_pages" in tables:
        op.drop_table("storefront_custom_pages")

    if "document_settings" in tables:
        cols = {c["name"] for c in inspector.get_columns("document_settings")}
        for col_name in [
            "signature_image_url",
            "document_template",
            "sequence_reset_frequency",
            "invoice_start_number",
            "bank_account_details",
            "time_format",
            "date_format",
            "timezone",
            "currency_symbol",
            "currency",
            "fssai_license",
            "cin_number",
            "pan_number",
            "pincode",
            "city",
            "state",
            "country",
        ]:
            if col_name in cols:
                op.drop_column("document_settings", col_name)

"""add_document_footer_signature_fields

Revision ID: o9c0d1e2f3a4
Revises: n8b9c0d1e2f3
Create Date: 2026-12-29 13:15:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "o9c0d1e2f3a4"
down_revision: Union[str, None] = "n8b9c0d1e2f3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "document_settings" not in set(inspector.get_table_names()):
        return

    existing_cols = {col["name"] for col in inspector.get_columns("document_settings")}
    columns_to_add = [
        ("show_footer", sa.Column("show_footer", sa.Boolean(), server_default=sa.text("1"), nullable=False)),
        ("footer_title", sa.Column("footer_title", sa.String(255), nullable=True)),
        ("footer_message", sa.Column("footer_message", sa.String(500), nullable=True)),
        ("signature_label", sa.Column("signature_label", sa.String(100), nullable=True)),
        ("signatory_name", sa.Column("signatory_name", sa.String(150), nullable=True)),
        ("show_company_stamp", sa.Column("show_company_stamp", sa.Boolean(), server_default=sa.text("0"), nullable=False)),
        ("company_stamp_url", sa.Column("company_stamp_url", sa.String(500), nullable=True)),
        ("show_page_number", sa.Column("show_page_number", sa.Boolean(), server_default=sa.text("1"), nullable=False)),
        ("show_powered_by", sa.Column("show_powered_by", sa.Boolean(), server_default=sa.text("1"), nullable=False)),
        ("show_cashier_name", sa.Column("show_cashier_name", sa.Boolean(), server_default=sa.text("1"), nullable=False)),
    ]
    for col_name, col_def in columns_to_add:
        if col_name not in existing_cols:
            op.add_column("document_settings", col_def)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "document_settings" not in set(inspector.get_table_names()):
        return

    existing_cols = {col["name"] for col in inspector.get_columns("document_settings")}
    for col_name in [
        "show_cashier_name",
        "show_powered_by",
        "show_page_number",
        "company_stamp_url",
        "show_company_stamp",
        "signatory_name",
        "signature_label",
        "footer_message",
        "footer_title",
        "show_footer",
    ]:
        if col_name in existing_cols:
            op.drop_column("document_settings", col_name)

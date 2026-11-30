"""mercadopago oauth per tenant (split 1:1)

Revision ID: 0023_mp_oauth
Revises: 0022_tenant_payments
"""

import sqlalchemy as sa
from alembic import op

revision = "0023_mp_oauth"
down_revision = "0022_tenant_payments"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "platform_settings",
        sa.Column("mercadopago_seller_user_id", sa.String(length=50), nullable=True),
    )
    op.add_column(
        "platform_settings",
        sa.Column("mercadopago_seller_access_token_encrypted", sa.Text(), nullable=True),
    )
    op.add_column(
        "platform_settings",
        sa.Column("mercadopago_seller_refresh_token_encrypted", sa.Text(), nullable=True),
    )
    op.add_column(
        "platform_settings",
        sa.Column(
            "mercadopago_seller_token_expires_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )
    op.add_column(
        "platform_settings",
        sa.Column(
            "mercadopago_oauth_connected",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
    )
    op.add_column(
        "platform_settings",
        sa.Column(
            "mercadopago_oauth_connected_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )
    op.add_column(
        "platform_settings",
        sa.Column("mercadopago_oauth_live_mode", sa.Boolean(), nullable=True),
    )


def downgrade() -> None:
    for column in (
        "mercadopago_oauth_live_mode",
        "mercadopago_oauth_connected_at",
        "mercadopago_oauth_connected",
        "mercadopago_seller_token_expires_at",
        "mercadopago_seller_refresh_token_encrypted",
        "mercadopago_seller_access_token_encrypted",
        "mercadopago_seller_user_id",
    ):
        op.drop_column("platform_settings", column)

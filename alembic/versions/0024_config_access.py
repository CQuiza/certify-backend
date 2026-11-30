"""config access grants + in-app notifications

Revision ID: 0024_config_access
Revises: 0023_mp_oauth
"""

import sqlalchemy as sa
from alembic import op

from app.core.settings import get_settings

revision = "0024_config_access"
down_revision = "0023_mp_oauth"
branch_labels = None
depends_on = None


def _grant(table: str, sequence: str) -> None:
    role = get_settings().app_db_role.strip()
    if not role:
        return
    op.execute(f'GRANT SELECT, INSERT, UPDATE, DELETE ON "{table}" TO "{role}"')
    op.execute(f'GRANT USAGE, SELECT ON SEQUENCE "{sequence}" TO "{role}"')


def upgrade() -> None:
    op.create_table(
        "tenant_config_grants",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("section", sa.String(length=30), nullable=False),
        sa.Column("granted_by", sa.Integer(), nullable=True),
        sa.Column(
            "granted_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_by", sa.Integer(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["granted_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["revoked_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_tenant_config_grants_tenant_id", "tenant_config_grants", ["tenant_id"]
    )
    op.create_index(
        "ix_tenant_config_grants_section", "tenant_config_grants", ["section"]
    )

    op.create_table(
        "tenant_notifications",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=50), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("body", sa.Text(), nullable=True),
        sa.Column("link", sa.String(length=255), nullable=True),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_tenant_notifications_tenant_id", "tenant_notifications", ["tenant_id"]
    )
    op.create_index(
        "ix_tenant_notifications_user_id", "tenant_notifications", ["user_id"]
    )
    op.create_index(
        "ix_tenant_notifications_created_at", "tenant_notifications", ["created_at"]
    )

    _grant("tenant_config_grants", "tenant_config_grants_id_seq")
    _grant("tenant_notifications", "tenant_notifications_id_seq")


def downgrade() -> None:
    op.drop_table("tenant_notifications")
    op.drop_table("tenant_config_grants")

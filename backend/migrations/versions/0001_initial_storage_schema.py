"""Initial connections schema

Revision ID: 0001
"""

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "connections",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("provider", sa.String(), nullable=False),
        sa.Column("external_user_id", sa.String(), nullable=False),
        sa.Column("display_name", sa.String(), nullable=True),
        sa.Column("encrypted_credentials", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "provider", "external_user_id", name="uq_connections_account"
        ),
    )


def downgrade() -> None:
    if op.get_context().as_sql:
        raise CommandError("Downgrade 0001 requires a live schema check")
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if tables - {"alembic_version", "connections"}:
        raise CommandError("Cannot downgrade 0001 while other tables are present")
    op.drop_table("connections")

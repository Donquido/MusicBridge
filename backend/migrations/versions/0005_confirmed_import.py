"""Store the confirmed import plan with its migration.

Revision ID: 0005
"""

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("migrations", sa.Column("confirmed_import", sa.JSON()))


def downgrade() -> None:
    if op.get_context().as_sql:
        raise CommandError("Downgrade 0005 needs to check for confirmed imports")
    saved_plan = op.get_bind().exec_driver_sql(
        "SELECT 1 FROM migrations WHERE confirmed_import IS NOT NULL LIMIT 1"
    )
    if saved_plan.first() is not None:
        raise CommandError("Cannot downgrade 0005 while confirmed imports are present")
    op.drop_column("migrations", "confirmed_import")

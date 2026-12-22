"""Keep the ENS name used at registration alongside the resolved address."""

import sqlalchemy as sa
from alembic import op

revision = "0003_ens_name"
down_revision = "0002_accounts"


def upgrade() -> None:
    op.add_column("accounts", sa.Column("ens_name", sa.Text))


def downgrade() -> None:
    raise NotImplementedError("Restore the pre-upgrade backup")

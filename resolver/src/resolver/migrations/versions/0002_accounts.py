"""Remember public accounts, preserving any pre-release version 4 registry."""

import sqlalchemy as sa
from alembic import op

revision = "0002_accounts"
down_revision = "0001_library"


def upgrade() -> None:
    op.create_table(
        "accounts",
        sa.Column("chain_id", sa.Text, primary_key=True),
        sa.Column("address", sa.Text, primary_key=True),
        sa.Column("label", sa.Text),
        if_not_exists=True,
    )


def downgrade() -> None:
    raise NotImplementedError("Restore the pre-upgrade backup")

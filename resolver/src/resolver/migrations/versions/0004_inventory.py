"""Checkpoint account holdings and successful metadata reads separately."""

import sqlalchemy as sa
from alembic import op

revision = "0004_inventory"
down_revision = "0003_ens_name"


def upgrade() -> None:
    op.add_column("accounts", sa.Column("holdings_at", sa.Text))
    op.add_column("accounts", sa.Column("refresh_phase", sa.Text))
    op.create_table(
        "account_tokens",
        sa.Column("chain_id", sa.Text, primary_key=True),
        sa.Column("address", sa.Text, primary_key=True),
        sa.Column("contract", sa.Text, primary_key=True),
        sa.Column("token_id", sa.Text, primary_key=True),
        sa.Column("standard", sa.Text, nullable=False),
        sa.Column("name", sa.Text),
        sa.Column("description", sa.Text),
        sa.Column("token_uri", sa.Text),
        sa.Column("primary_ref", sa.Text),
        sa.Column("metadata_at", sa.Text),
    )


def downgrade() -> None:
    raise NotImplementedError("Restore the pre-upgrade backup")

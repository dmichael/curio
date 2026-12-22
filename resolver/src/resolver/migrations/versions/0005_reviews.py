"""Keep collector decisions independent of transient account holdings."""

import sqlalchemy as sa
from alembic import op

revision = '0005_reviews'
down_revision = '0004_inventory'


def upgrade() -> None:
    op.create_table(
        "token_reviews",
        sa.Column("chain_id", sa.Text, primary_key=True),
        sa.Column("contract", sa.Text, primary_key=True),
        sa.Column("token_id", sa.Text, primary_key=True),
        sa.Column("classification", sa.Text, nullable=False),
    )


def downgrade() -> None:
    raise NotImplementedError("Restore the pre-upgrade backup")

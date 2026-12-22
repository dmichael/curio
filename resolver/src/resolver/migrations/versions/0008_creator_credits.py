"""Save who each token's metadata credits, with any indexer alias, for local browsing."""

import sqlalchemy as sa
from alembic import op

revision = "0008_creator_credits"
down_revision = "0007_discovery"


def upgrade() -> None:
    op.add_column("account_tokens", sa.Column("creator_credits", sa.JSON))


def downgrade() -> None:
    raise NotImplementedError("Restore the pre-upgrade backup")

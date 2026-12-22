"""Keep collection labels and metadata failures separate from confirmed titles."""

import sqlalchemy as sa
from alembic import op

revision = '0007_discovery'
down_revision = '0006_manifest_retry'


def upgrade() -> None:
    op.add_column("account_tokens", sa.Column("collection_name", sa.Text))
    op.add_column("account_tokens", sa.Column("metadata_issue", sa.Text))


def downgrade() -> None:
    raise NotImplementedError("Restore the pre-upgrade backup")

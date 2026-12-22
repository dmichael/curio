"""Retry empty Arweave records previously accepted as token metadata."""

from alembic import op

revision = "0006_manifest_retry"
down_revision = "0005_reviews"


def upgrade() -> None:
    op.execute("""
        UPDATE account_tokens SET metadata_at = NULL
        WHERE name IS NULL AND description IS NULL AND primary_ref IS NULL
          AND (token_uri LIKE 'ar:%' OR token_uri LIKE 'https://arweave.net/%'
               OR token_uri LIKE 'https://www.arweave.net/%' OR token_uri LIKE 'http://arweave.net/%'
               OR token_uri LIKE 'http://www.arweave.net/%')
    """)


def downgrade() -> None:
    raise NotImplementedError("Restore the pre-upgrade backup")

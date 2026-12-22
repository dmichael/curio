"""Create the library or adopt Curio's pre-Alembic media and playback catalogue."""

import sqlalchemy as sa
from alembic import op

revision = "0001_library"
down_revision = None


def upgrade() -> None:
    sql = op.get_bind().exec_driver_sql
    sql("""CREATE TABLE IF NOT EXISTS media (
        id TEXT NOT NULL PRIMARY KEY, digest TEXT NOT NULL, filename TEXT,
        media_type TEXT, bytes INTEGER NOT NULL, storage_status TEXT NOT NULL,
        source_ref TEXT NOT NULL, retrieved_at TEXT NOT NULL, accessed_at TEXT NOT NULL
    )""")
    columns = {row.name for row in sql("PRAGMA table_info(media)")}
    if "keep_state" in columns and "storage_status" not in columns:
        sql("ALTER TABLE media RENAME COLUMN keep_state TO storage_status")
    if "accessed_at" not in columns:
        sql("ALTER TABLE media ADD COLUMN accessed_at TEXT")
    sql("UPDATE media SET accessed_at = retrieved_at WHERE accessed_at IS NULL")
    sql("UPDATE media SET storage_status = 'stored' WHERE storage_status = 'kept'")
    sql("UPDATE media SET source_ref = 'legacy:' || id WHERE source_ref IS NULL")
    if not any(row.name == "media_source_digest" for row in sql("PRAGMA index_list(media)")):
        # Match the legacy deduplication rule: durable first, then newest.
        sql("""DELETE FROM media WHERE id IN (
            SELECT id FROM (
                SELECT id, row_number() OVER (
                    PARTITION BY source_ref, digest
                    ORDER BY CASE storage_status WHEN 'stored' THEN 1 ELSE 0 END DESC,
                             retrieved_at DESC, id DESC
                ) AS position
                FROM media
            ) WHERE position > 1
        )""")
        sql("CREATE UNIQUE INDEX media_source_digest ON media(source_ref, digest)")
    # SQLite's historical TEXT PRIMARY KEY declaration permits NULL. Normalize
    # legacy columns after filling missing values, before accepting ORM writes.
    nullable = [c["name"] for c in sa.inspect(op.get_bind()).get_columns("media")
                if c["nullable"] and c["name"] in ("id", "source_ref", "accessed_at")]
    if nullable:
        with op.batch_alter_table("media") as batch:
            for name in nullable:
                batch.alter_column(name, nullable=False)
    sql("CREATE INDEX IF NOT EXISTS media_digest ON media(digest)")
    sql("CREATE INDEX IF NOT EXISTS media_cache_lru ON media(storage_status, accessed_at)")
    sql("""CREATE TABLE IF NOT EXISTS resolutions (
        canonical_ref TEXT NOT NULL PRIMARY KEY, ref TEXT NOT NULL, final_ref TEXT NOT NULL,
        media_path TEXT NOT NULL, status TEXT NOT NULL CONSTRAINT resolution_status
        CHECK(status IN ('ready', 'live-dependent', 'failed')),
        media_type TEXT, reason TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
    )""")
    if any(c["name"] == "canonical_ref" and c["nullable"]
           for c in sa.inspect(op.get_bind()).get_columns("resolutions")):
        # Batch reflection omits the old unnamed CHECK; restore it explicitly.
        check = sa.CheckConstraint("status IN ('ready', 'live-dependent', 'failed')", name="resolution_status")
        with op.batch_alter_table("resolutions", table_args=(check,)) as batch:
            batch.alter_column("canonical_ref", nullable=False)
    sql("CREATE INDEX IF NOT EXISTS resolutions_status ON resolutions(status)")


def downgrade() -> None:
    raise NotImplementedError("Restore the pre-upgrade backup")

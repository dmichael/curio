"""Run the entire upgrade under one SQLite writer lock, including DDL."""

import fcntl
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile

from alembic import context
from sqlalchemy import inspect

from resolver.database import sqlite_engine
from resolver.models import Base


def migrate(path: Path) -> None:
    engine = sqlite_engine(path)
    with path.with_name(".library.sqlite3.init.lock").open("a") as lock:
        # WAL setup must happen outside the transaction, even on simultaneous first starts.
        fcntl.flock(lock, fcntl.LOCK_EX)
        with engine.connect() as db:
            db.exec_driver_sql("PRAGMA journal_mode=WAL")
            db.exec_driver_sql("BEGIN IMMEDIATE")
            context.configure(connection=db, target_metadata=Base.metadata,
                              transactional_ddl=True, render_as_batch=True)
            current = context.get_context().get_current_revision()
            if current is None and db.exec_driver_sql("PRAGMA user_version").scalar_one() > 4:
                raise RuntimeError("Unknown Curio library version; refusing to migrate")
            if current:
                # Reject an unknown revision before touching a previous backup.
                context.script.get_revision(current)
            head = context.get_head_revision()
            if current != head and inspect(db).has_table("media"):
                # Read the last committed snapshot separately while holding the writer lock.
                backup = path.with_name(f"{path.name}.before-{head}.bak")
                with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
                    snapshot = Path(tmp.name)
                try:
                    with closing(sqlite3.connect(path)) as source, closing(sqlite3.connect(snapshot)) as dest:
                        source.backup(dest)
                    snapshot.replace(backup)
                finally:
                    snapshot.unlink(missing_ok=True)
            context.run_migrations()
            db.commit()


path = context.config.attributes.get("path")
if path is None:
    # Require an explicit target for developer CLI commands.
    path = Path(os.environ["RESOLVER_STATIC_ROOT"]) / "library.sqlite3"
migrate(path)

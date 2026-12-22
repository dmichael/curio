"""One migrated library engine per path, shared by REST and MCP."""

import threading
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import URL, Connection, Engine, create_engine, event
from sqlalchemy.pool import NullPool

_engines: dict[Path, Engine] = {}
# Alembic installs a process-global proxy for its migration context.
_lock = threading.Lock()


def _begin(connection: Connection) -> None:
    immediate = connection.get_execution_options().get("immediate")
    connection.exec_driver_sql("BEGIN IMMEDIATE" if immediate else "BEGIN")


def sqlite_engine(path: Path) -> Engine:
    # SQLAlchemy controls BEGIN explicitly, including for SQLite DDL.
    return create_engine(
        URL.create("sqlite", database=str(path)), poolclass=NullPool,
        connect_args={"timeout": 30, "isolation_level": None},
    )


def library_engine(root: Path) -> Engine:
    path = root.resolve() / "library.sqlite3"
    with _lock:
        if path not in _engines:
            path.parent.mkdir(parents=True, exist_ok=True)
            config = Config(attributes={"path": path})
            config.set_main_option("script_location", "resolver:migrations")
            command.upgrade(config, "head")
            engine = sqlite_engine(path)
            event.listen(engine, "begin", _begin)
            _engines[path] = engine
        return _engines[path]

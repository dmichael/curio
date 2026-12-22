"""Exercise the same packaged Alembic environment used at resolver startup."""

import sqlite3
from contextlib import closing

import pytest
from alembic import command
from alembic.config import Config
from alembic.operations import Operations

from resolver.inventory import list_accounts
from resolver.static_store import StaticStore


def test_fresh_library_matches_models(tmp_path):
    config = Config(attributes={"path": tmp_path / "library.sqlite3"})
    config.set_main_option("script_location", "resolver:migrations")
    command.upgrade(config, "head")
    command.check(config)
    assert not list(tmp_path.glob("*.bak"))


def test_retry_only_empty_arweave_metadata(tmp_path):
    path = tmp_path / "library.sqlite3"
    config = Config(attributes={"path": path})
    config.set_main_option("script_location", "resolver:migrations")
    command.upgrade(config, "0005_reviews")
    root = "https://arweave.net/" + "a" * 43
    with closing(sqlite3.connect(path)) as db:
        db.executemany("""INSERT INTO account_tokens
            (chain_id,address,contract,token_id,standard,token_uri,primary_ref,metadata_at)
            VALUES ('eip155:1','alice','c',?,'ERC-721',?,?,'t')""",
            [("1", root + "/1", None), ("2", root + "/2", "ipfs://art"), ("3", "ipfs://meta", None)])
        db.execute("INSERT INTO token_reviews VALUES ('eip155:1','c','1','art')")
        db.commit()
    command.upgrade(config, "head")
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT metadata_at FROM account_tokens ORDER BY token_id").fetchall() == [
            (None,), ("t",), ("t",)]
        assert db.execute("SELECT classification FROM token_reviews").fetchall() == [("art",)]
        assert db.execute("SELECT primary_ref, creator_credits FROM account_tokens ORDER BY token_id"
                          ).fetchall() == [(None, None), ("ipfs://art", None), (None, None)]


@pytest.mark.parametrize("version", [3, 4])
def test_adopt_populated_library(tmp_path, version):
    path = tmp_path / "library.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(f"""
            PRAGMA user_version = {version};
            CREATE TABLE media (
                id TEXT PRIMARY KEY, digest TEXT NOT NULL, filename TEXT,
                media_type TEXT, bytes INTEGER NOT NULL, storage_status TEXT NOT NULL,
                source_ref TEXT NOT NULL, retrieved_at TEXT NOT NULL, accessed_at TEXT NOT NULL
            );
            CREATE UNIQUE INDEX media_source_digest ON media(source_ref, digest);
            INSERT INTO media VALUES ('original', 'sha', NULL, NULL, 3, 'stored', 'url', 't', 't');
            CREATE TABLE resolutions (
                canonical_ref TEXT PRIMARY KEY, ref TEXT NOT NULL, final_ref TEXT NOT NULL,
                media_path TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('ready', 'live-dependent', 'failed')),
                media_type TEXT, reason TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            INSERT INTO resolutions VALUES ('ref', 'ref', 'final', '/ipfs/example', 'ready', NULL, NULL, 't', 't');
        """)
        if version == 4:
            db.executescript("""
                CREATE TABLE accounts (chain_id TEXT NOT NULL, address TEXT NOT NULL, label TEXT,
                                       PRIMARY KEY (chain_id, address));
                INSERT INTO accounts VALUES ('eip155:1', 'example', 'Artist');
            """)
    (tmp_path / "objects").mkdir()
    (tmp_path / "objects" / "sha").write_bytes(b"art")
    store = StaticStore(str(tmp_path))
    assert store.get("original")[1].read_bytes() == b"art"
    assert store.resolution("ref")["media_path"] == "/ipfs/example"
    assert [a["label"] for a in list_accounts(str(tmp_path))] == (["Artist"] if version == 4 else [])
    backup, = tmp_path.glob("*.bak")
    with closing(sqlite3.connect(backup)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("SELECT id, accessed_at FROM media").fetchall() == [("original", "t")]
        assert not db.execute("SELECT name FROM sqlite_master WHERE name='alembic_version'").fetchall()
    config = Config(attributes={"path": path})
    config.set_main_option("script_location", "resolver:migrations")
    command.upgrade(config, "head")
    command.check(config)
    with closing(sqlite3.connect(path)) as db, pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        db.execute("UPDATE resolutions SET status = 'unknown'")
    with closing(sqlite3.connect(backup)) as db:
        assert db.execute("SELECT accessed_at FROM media").fetchone() == ("t",)


def test_failed_upgrade_rolls_back_schema_data_and_revision(tmp_path, monkeypatch):
    path = tmp_path / "library.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE media (id TEXT PRIMARY KEY, digest TEXT, filename TEXT, media_type TEXT,
                bytes INTEGER, keep_state TEXT, source_ref TEXT, retrieved_at TEXT);
            INSERT INTO media VALUES ('a', 'sha', NULL, NULL, 1, 'kept', NULL, 'time');
        """)
    create_table = Operations.create_table

    def fail_after_create(self, name, *args, **kwargs):
        result = create_table(self, name, *args, **kwargs)
        if name == "accounts":
            raise RuntimeError("interrupted migration")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(Operations, "create_table", fail_after_create)
        with pytest.raises(RuntimeError, match="interrupted migration"):
            StaticStore(str(tmp_path))
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [("media",)]
        assert db.execute("SELECT keep_state, source_ref FROM media").fetchone() == ("kept", None)
    assert list_accounts(str(tmp_path)) == []
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT storage_status, source_ref, accessed_at FROM media").fetchone() == (
            "stored", "legacy:a", "time",
        )

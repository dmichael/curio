"""Curio's bounded local HTTP/data media backend."""
from __future__ import annotations

import hashlib
import mimetypes
from collections.abc import Iterable
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from uuid import uuid4

from sqlalchemy import delete, exists, func, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from .database import library_engine
from .fixups import static_media_id
from .models import Media, Resolution


class ResolutionStatus(StrEnum):
    """The complete public state of a submitted Curio reference."""

    READY = "ready"
    LIVE_DEPENDENT = "live-dependent"
    FAILED = "failed"


def playable(record: dict[str, object]) -> bool:
    """A recorded failure is not playable, whatever media_path it retained."""
    return record["status"] != ResolutionStatus.FAILED.value


class CacheQuotaError(ValueError):
    """The evictable public cache cannot admit another object."""


class StaticStore:
    """Content-addressed objects and source records.

    Stored records are durable. Other records share an evictable quota; digests
    with stored records are excluded from both the quota and eviction.
    """

    def __init__(self, root: str, cache_max_bytes: int = 1_000_000_000):
        self.root = Path(root)
        self.objects = self.root / "objects"
        self.engine = library_engine(self.root)
        self.cache_max_bytes = cache_max_bytes

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="microseconds")

    @staticmethod
    def _source_identity(source_ref: str | None, digest: str) -> str:
        # Never store a multi-megabyte data URI in the catalogue.
        if source_ref and source_ref.startswith("data:"):
            return f"data:sha256:{digest}"
        return source_ref or f"anonymous:sha256:{digest}"

    def put(self, data: bytes, *, media_type: str | None, filename: str | None,
            source_ref: str | None, storage_status: str = "cached") -> dict[str, object]:
        temporary = self.root / f".upload-{uuid4().hex}"
        temporary.write_bytes(data)
        try:
            return self.put_file(temporary, media_type=media_type, filename=filename,
                                 source_ref=source_ref, storage_status=storage_status)
        finally:
            temporary.unlink(missing_ok=True)

    def _evict_for(self, db: Session, needed: int) -> list[str]:
        if needed > self.cache_max_bytes:
            raise CacheQuotaError(
                f"static cache quota ({self.cache_max_bytes} bytes) cannot admit a {needed}-byte object"
            )
        # Charge each digest once. One stored reference protects the whole object.
        cached = select(
            Media.digest, func.max(Media.bytes).label("size"), func.max(Media.accessed_at).label("at"),
        ).group_by(Media.digest).having(func.max(Media.storage_status == "stored") == 0).subquery()
        total = db.scalar(select(func.sum(cached.c.size))) or 0
        removed = []
        if total + needed > self.cache_max_bytes:
            for digest, size, _ in db.execute(select(cached).order_by(cached.c.at, cached.c.digest)):
                db.execute(delete(Media).where(Media.digest == digest))
                removed.append(digest)
                total -= size
                if total + needed <= self.cache_max_bytes:
                    break
        return removed

    def _remove_unreferenced(self, db: Session, digests: list[str]) -> None:
        # A writer may have reused the bytes since eviction committed. Keep
        # the writer lock from the last reference check through unlink.
        with db.begin():
            db.connection(execution_options={"immediate": True})
            for digest in digests:
                if not db.scalar(select(exists().where(Media.digest == digest))):
                    (self.objects / digest).unlink(missing_ok=True)

    def put_file(self, temporary: Path, *, media_type: str | None, filename: str | None,
                 source_ref: str | None, storage_status: str = "cached") -> dict[str, object]:
        hasher = hashlib.sha256()
        size = 0
        with temporary.open("rb") as source:
            for chunk in iter(lambda: source.read(65536), b""):
                hasher.update(chunk)
                size += len(chunk)
        digest = hasher.hexdigest()
        source_identity = self._source_identity(source_ref, digest)
        self.objects.mkdir(exist_ok=True)
        path = self.objects / digest
        removed: list[str] = []
        moved = False
        with Session(self.engine) as db:
            try:
                with db.begin():
                    # Serialize identity lookup, quota calculation and insertion across workers.
                    db.connection(execution_options={"immediate": True})
                    media = db.scalar(select(Media).where(
                        Media.source_ref == source_identity, Media.digest == digest,
                    ))
                    if media is None:
                        if storage_status != "stored" and not db.scalar(
                            select(exists().where(Media.digest == digest))
                        ):
                            removed = self._evict_for(db, size)
                        now = self._now()
                        media = Media(id=uuid4().hex, digest=digest, filename=filename,
                                      media_type=media_type, bytes=size, storage_status=storage_status,
                                      source_ref=source_identity, retrieved_at=now, accessed_at=now)
                        db.add(media)
                    if not path.is_file():
                        temporary.replace(path)
                        moved = True
                    result = {"id": media.id, "digest": digest, "bytes": media.bytes,
                              "media_type": media.media_type, "storage_status": media.storage_status}
            except Exception:
                if moved:
                    self._remove_unreferenced(db, [digest])
                raise
            finally:
                temporary.unlink(missing_ok=True)
            if removed:
                self._remove_unreferenced(db, removed)
            return result

    def get(self, file_id: str) -> tuple[dict[str, object], Path] | None:
        # Reserve the write before reading so a concurrent access cannot invalidate the snapshot.
        with self.engine.connect().execution_options(immediate=True) as db, db.begin():
            row = db.execute(select(Media).where(Media.id == file_id)).mappings().first()
            if row is None:
                return None
            path = self.objects / row["digest"]
            if not path.is_file():
                return None
            db.execute(update(Media).where(Media.id == file_id).values(accessed_at=self._now()))
            return dict(row), path

    def store(self, file_id: str) -> bool:
        with self.engine.begin() as db:
            return db.execute(update(Media).where(Media.id == file_id).values(
                storage_status="stored",
            )).rowcount == 1

    def record_resolution(
        self,
        *,
        canonical_ref: str,
        ref: str,
        final_ref: str,
        media_path: str,
        status: ResolutionStatus,
        media_type: str | None = None,
        reason: str | None = None,
    ) -> dict[str, object]:
        """Insert or update the one playback route for a submitted reference."""
        if not media_path.startswith(("/ipfs/", "/arweave/", "/media/")):
            raise ValueError("resolution media_path must use a Curio media route")
        now = self._now()
        values = dict(ref=ref, final_ref=final_ref, media_path=media_path, status=status.value,
                      media_type=media_type, reason=reason, updated_at=now)
        statement = insert(Resolution).values(canonical_ref=canonical_ref, created_at=now, **values)
        with self.engine.begin() as db:
            db.execute(statement.on_conflict_do_update(index_elements=[Resolution.canonical_ref], set_=values))
            return dict(db.execute(select(Resolution).where(
                Resolution.canonical_ref == canonical_ref,
            )).mappings().one())

    def resolution(self, canonical_ref: str) -> dict[str, object] | None:
        """Return a stored reference's playback route without resolving it again."""
        return self.resolutions([canonical_ref]).get(canonical_ref)

    def resolutions(self, canonical_refs: Iterable[str]) -> dict[str, dict[str, object]]:
        """Read catalogue rows and check their static files in one connection."""
        keys = list(dict.fromkeys(canonical_refs))
        records: dict[str, dict[str, object]] = {}
        if not keys:
            return records
        # Stay below SQLite's historical limit of 999 bind parameters.
        batch_size = 900
        with self.engine.connect() as db:
            for start in range(0, len(keys), batch_size):
                static_ids = {}
                rows = db.execute(select(Resolution).where(
                    Resolution.canonical_ref.in_(keys[start:start + batch_size]),
                )).mappings()
                for row in rows:
                    key = row["canonical_ref"]
                    records[key] = dict(row)
                    file_id = static_media_id(row["media_path"])
                    if playable(records[key]) and file_id is not None:
                        static_ids[key] = file_id
                if static_ids:
                    digests = dict(db.execute(select(Media.id, Media.digest).where(
                        Media.id.in_(set(static_ids.values())),
                    )).tuples().all())
                    for key, file_id in static_ids.items():
                        digest = digests.get(file_id)
                        if digest is None or not (self.objects / digest).is_file():
                            # Restoring the bytes makes the route playable again.
                            records[key].update(status=ResolutionStatus.FAILED.value,
                                                reason="Stored media is missing")
        return records

    def arweave_media_paths(self) -> list[str]:
        """Distinct media_path values for non-failed Arweave resolutions."""
        with self.engine.connect() as db:
            return list(db.scalars(select(Resolution.media_path).distinct().where(
                Resolution.media_path.like("/arweave/%"), Resolution.status != "failed",
            )))

    def guessed_type(self, filename: str | None) -> str | None:
        return mimetypes.guess_type(filename or "")[0]

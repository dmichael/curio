"""SQLAlchemy mappings for the local library. Alembic owns schema changes."""

from sqlalchemy import JSON, CheckConstraint, Index, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    type_annotation_map = {str: Text}


class Account(Base):
    __tablename__ = "accounts"

    chain_id: Mapped[str] = mapped_column(primary_key=True)
    address: Mapped[str] = mapped_column(primary_key=True)
    label: Mapped[str | None]
    ens_name: Mapped[str | None]
    holdings_at: Mapped[str | None]
    refresh_phase: Mapped[str | None]


class AccountToken(Base):
    __tablename__ = "account_tokens"

    chain_id: Mapped[str] = mapped_column(primary_key=True)
    address: Mapped[str] = mapped_column(primary_key=True)
    contract: Mapped[str] = mapped_column(primary_key=True)
    token_id: Mapped[str] = mapped_column(primary_key=True)
    standard: Mapped[str]
    collection_name: Mapped[str | None]
    metadata_issue: Mapped[str | None]
    name: Mapped[str | None]
    description: Mapped[str | None]
    creator_credits: Mapped[list | None] = mapped_column(JSON(none_as_null=True))
    token_uri: Mapped[str | None]
    primary_ref: Mapped[str | None]
    metadata_at: Mapped[str | None]


class TokenReview(Base):
    __tablename__ = "token_reviews"

    chain_id: Mapped[str] = mapped_column(primary_key=True)
    contract: Mapped[str] = mapped_column(primary_key=True)
    token_id: Mapped[str] = mapped_column(primary_key=True)
    classification: Mapped[str]


class Media(Base):
    __tablename__ = "media"
    __table_args__ = (
        Index("media_source_digest", "source_ref", "digest", unique=True),
        Index("media_digest", "digest"),
        Index("media_cache_lru", "storage_status", "accessed_at"),
    )

    id: Mapped[str] = mapped_column(primary_key=True)
    digest: Mapped[str]
    filename: Mapped[str | None]
    media_type: Mapped[str | None]
    bytes: Mapped[int]
    storage_status: Mapped[str]
    source_ref: Mapped[str]
    retrieved_at: Mapped[str]
    accessed_at: Mapped[str]


class Resolution(Base):
    __tablename__ = "resolutions"
    __table_args__ = (
        Index("resolutions_status", "status"),
        CheckConstraint("status IN ('ready', 'live-dependent', 'failed')", name="resolution_status"),
    )

    canonical_ref: Mapped[str] = mapped_column(primary_key=True)
    ref: Mapped[str]
    final_ref: Mapped[str]
    media_path: Mapped[str]
    status: Mapped[str]
    media_type: Mapped[str | None]
    reason: Mapped[str | None]
    created_at: Mapped[str]
    updated_at: Mapped[str]

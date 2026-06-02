"""CineRadar ORM 模型。

核心模型:
- Content: 内容主表(电影 / 剧集 / 动漫)
- ContentNotified: 通知历史(避免重复推送)
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """所有模型的基类。"""


class Content(Base):
    """一个被追踪的视频内容(电影 / 剧集 / 动漫)。"""

    __tablename__ = "content"
    __table_args__ = (
        # 跨源去重:同一外部 ID 必须唯一
        UniqueConstraint("source", "external_id", name="uq_content_source_external"),
        Index("ix_content_type", "type"),
        Index("ix_content_release_date", "release_date"),
        Index("ix_content_signature", "signature"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    external_id: Mapped[str] = mapped_column(String(128), nullable=False)
    type: Mapped[str] = mapped_column(String(16), nullable=False)  # movie / tv / anime
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    original_title: Mapped[str | None] = mapped_column(String(512), nullable=True)
    year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    overview: Mapped[str | None] = mapped_column(Text, nullable=True)
    poster_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    backdrop_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    vote_average: Mapped[float | None] = mapped_column(Float, nullable=True)
    genres: Mapped[list[Any] | None] = mapped_column(JSON, nullable=True)
    release_date: Mapped[str | None] = mapped_column(String(32), nullable=True)
    raw_data: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)

    # 跨源合并签名(去重引擎计算的)
    signature: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # 跨源 ID(便于多源合并)
    tmdb_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    tvdb_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    anilist_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    imdb_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)

    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=func.current_timestamp(),
        onupdate=func.current_timestamp(),
        nullable=False,
    )

    def __repr__(self) -> str:
        return f"<Content id={self.id} {self.source}:{self.external_id} {self.title!r}>"


class ContentNotified(Base):
    """通知发送历史。"""

    __tablename__ = "content_notified"
    __table_args__ = (
        Index("ix_notified_content", "content_id"),
        Index("ix_notified_notifier", "notifier_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    content_id: Mapped[int] = mapped_column(Integer, nullable=False)
    notifier_name: Mapped[str] = mapped_column(String(64), nullable=False)
    notified_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp(), nullable=False
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # success / failed
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    def __repr__(self) -> str:
        return (
            f"<ContentNotified content_id={self.content_id} "
            f"notifier={self.notifier_name} status={self.status}>"
        )


__all__ = ["Base", "Content", "ContentNotified"]

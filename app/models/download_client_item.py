from datetime import UTC, datetime

from sqlalchemy import DateTime, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


def _utcnow() -> datetime:
    return datetime.now(UTC)


class DownloadClientItem(Base):
    """A download-client item that an Optimizarr grab created.

    This is the proof of ownership for anything that tags, recategorizes,
    strikes or deletes. It lives outside DownloadJob because retries clear
    DownloadJob.download_hash while the client item may still exist.
    """

    __tablename__ = 'download_client_items'
    __table_args__ = (
        UniqueConstraint('client_type', 'client_id', name='uq_download_client_items_type_id'),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    client_type: Mapped[str] = mapped_column(String(16), nullable=False)  # 'qbittorrent' or 'sabnzbd'
    client_id: Mapped[str] = mapped_column(String(256), nullable=False)   # lowercase infohash or NZO id
    # Category configured when the item was grabbed. Delayed retries reuse it so
    # a later settings change never recategorizes an existing download.
    category: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)

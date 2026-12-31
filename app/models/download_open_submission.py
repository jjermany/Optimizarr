from datetime import UTC, datetime

from sqlalchemy import DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


def _utcnow() -> datetime:
    return datetime.now(UTC)


class DownloadOpenSubmission(Base):
    """An add to a download client whose result was still unknown when its job went away.

    A job can be deleted, cancelled or reset while the client has not yet
    confirmed (or refused) the release it was handed. The submission is kept
    here so the download it may have created is still found and recorded as
    Optimizarr's, instead of being left in the client untracked.
    """

    __tablename__ = 'download_open_submissions'

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    client_type: Mapped[str] = mapped_column(String(16), nullable=False)  # 'qbittorrent' or 'sabnzbd'
    # The file the job was for: a new search for it settles this first.
    source_file_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    # What the action that parked it does to a tracked download: 'keep' leaves
    # it in the client (a deleted job), 'remove' takes it out (a reset job).
    on_found: Mapped[str] = mapped_column(String(16), nullable=False, default='keep')
    # The job's pending_submission record, as it was.
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)

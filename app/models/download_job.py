from datetime import UTC, datetime
from enum import Enum

from sqlalchemy import Boolean, DateTime, Enum as SqlEnum, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


def _utcnow() -> datetime:
    return datetime.now(UTC)


class DownloadJobStatus(str, Enum):
    pending = 'pending'           # waiting in queue for its turn
    checking = 'checking'         # startup/recovery is reconciling with the client
    searching = 'searching'
    queued = 'queued'             # accepted by client, waiting for client-side queue slot
    paused = 'paused'             # paused in the download client
    downloading = 'downloading'
    repairing = 'repairing'
    unpacking = 'unpacking'
    moving = 'moving'
    stalled = 'stalled'
    importing = 'importing'
    needs_review = 'needs_review' # downloaded payload needs manual import confirmation
    complete = 'complete'
    file_deleted = 'file_deleted' # library link/file removed manually; client payload may remain for seeding
    failed = 'failed'
    timed_out = 'timed_out'
    waiting_encode = 'waiting_encode'
    fallback_queued = 'fallback_queued'


class DownloadJob(Base):
    __tablename__ = 'download_jobs'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    library_id: Mapped[int | None] = mapped_column(ForeignKey('libraries.id'), nullable=True)
    source_file_path: Mapped[str] = mapped_column(Text, nullable=False)
    search_query: Mapped[str | None] = mapped_column(Text, nullable=True)
    release_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    indexer_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    indexer_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    selected_release_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    failed_release_keys: Mapped[str | None] = mapped_column(Text, nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_retries: Mapped[int] = mapped_column(Integer, default=5, nullable=False)
    download_hash: Mapped[str | None] = mapped_column(String(256), nullable=True)
    client_type: Mapped[str | None] = mapped_column(String(16), nullable=True)  # 'qbittorrent' or 'sabnzbd'
    status: Mapped[str] = mapped_column(String(32), default='pending', nullable=False)
    progress_percent: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    progress_observed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    eta_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    download_speed_bps: Mapped[int | None] = mapped_column(Integer, nullable=True)
    downloaded_file_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    imported_file_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    review_data: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    # JSON. What was handed to the download client and has not been confirmed
    # yet: the expected hash or legacy tag, release and client. Written before the
    # request is made so a timeout or restart never submits a release twice.
    pending_submission: Mapped[str | None] = mapped_column(Text, nullable=True)
    encode_job_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The user stopped this file's encode to search again. A search that finds
    # nothing then leaves the job stopped; it never starts the encode again.
    manual_search: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    download_started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

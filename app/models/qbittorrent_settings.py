from sqlalchemy import Boolean, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class QBittorrentSettings(Base):
    __tablename__ = 'qbittorrent_settings'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    host: Mapped[str] = mapped_column(String(255), default='http://localhost', nullable=False)
    port: Mapped[int] = mapped_column(Integer, default=8080, nullable=False)
    username: Mapped[str] = mapped_column(String(255), default='admin', nullable=False)
    password: Mapped[str] = mapped_column(Text, default='', nullable=False)
    max_download_retries: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    category: Mapped[str] = mapped_column(String(255), default='optimizarr', nullable=False)
    # On for new installs; the migration adds it as off for existing databases
    # so an update never starts deleting torrents on its own.
    remove_completed: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

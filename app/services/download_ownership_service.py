"""Who owns a download-client item.

Everything that tags, recategorizes, strikes or deletes a torrent or NZB must
ask this module first. A configurable category is never proof of ownership:
setting the category to ``radarr`` must not turn Radarr's downloads into ours.

An item is ours when either

* this app's grab created it, which is recorded in ``download_client_items``, or
* it predates that table and matches the narrow legacy rule:
  - qBittorrent: tagged ``optimizarr`` AND its category is ``optimizarr`` or
    the category Prowlarr's qBittorrent client uses (only ``optimizarr`` when
    Prowlarr cannot be reached). The configured category never counts;
  - SABnzbd: its category is literally ``optimizarr``.

Anything else is borrowed. Importing from a borrowed item is fine; changing or
removing it is not.
"""
from __future__ import annotations

import logging
import time
from datetime import UTC, datetime

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.download_client_item import DownloadClientItem
from app.services import download_client_service, prowlarr_service

logger = logging.getLogger(__name__)

QBITTORRENT = 'qbittorrent'
SABNZBD = 'sabnzbd'
LEGACY_CATEGORY = 'optimizarr'

# A recorded torrent must have been added by the time its grab returned. A
# torrent with the same hash that shows up later was added by something else
# (for example the grab never reached qBittorrent and another app added the
# release afterwards), so the record does not cover it.
_ADDED_AFTER_RECORD_TOLERANCE_SECONDS = 300

_PROWLARR_CATEGORY_TTL_SECONDS = 300
_PROWLARR_CATEGORY_FAILURE_TTL_SECONDS = 60
_prowlarr_category_cache: dict[str, object] = {'expires': 0.0, 'categories': None}


def reset_caches() -> None:
    _prowlarr_category_cache['expires'] = 0.0
    _prowlarr_category_cache['categories'] = None


def normalize_client_id(client_type: str, client_id: object) -> str:
    text = str(client_id or '').strip()
    if str(client_type or '').strip().lower() == QBITTORRENT:
        return text.lower()
    return text


def get_owned_item(db: Session, client_type: str, client_id: object) -> DownloadClientItem | None:
    normalized_type = str(client_type or '').strip().lower()
    normalized_id = normalize_client_id(normalized_type, client_id)
    if not normalized_type or not normalized_id:
        return None
    return (
        db.query(DownloadClientItem)
        .filter(
            DownloadClientItem.client_type == normalized_type,
            DownloadClientItem.client_id == normalized_id,
        )
        .first()
    )


def record_owned_item(db: Session, client_type: str, client_id: object, *, category: str | None = None) -> bool:
    """Record that an Optimizarr grab created this client item."""
    normalized_type = str(client_type or '').strip().lower()
    normalized_id = normalize_client_id(normalized_type, client_id)
    if normalized_type not in {QBITTORRENT, SABNZBD} or not normalized_id:
        return False
    existing = get_owned_item(db, normalized_type, normalized_id)
    if existing is not None:
        # A new grab created this id again (the earlier item was removed):
        # refresh the record so it covers the item that exists now.
        existing.created_at = datetime.now(UTC)
        existing.category = category
        db.commit()
        return True
    db.add(DownloadClientItem(client_type=normalized_type, client_id=normalized_id, category=category))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
    logger.info('Recorded Optimizarr ownership of %s item %s', normalized_type, normalized_id)
    return True


def forget_owned_item(db: Session, client_type: str, client_id: object) -> None:
    row = get_owned_item(db, client_type, client_id)
    if row is not None:
        db.delete(row)
        db.commit()


def _split_tags(torrent: dict) -> set[str]:
    return {part.strip().lower() for part in str(torrent.get('tags') or '').split(',') if part.strip()}


def _prowlarr_qbt_categories(db: Session) -> set[str] | None:
    """Categories Prowlarr's qBittorrent client(s) assign, or None when unknown."""
    now = time.monotonic()
    if now < float(_prowlarr_category_cache['expires'] or 0.0):
        cached = _prowlarr_category_cache['categories']
        return set(cached) if cached is not None else None

    categories: set[str] | None = None
    try:
        prowlarr = prowlarr_service.get_or_create_prowlarr_settings(db)
        if getattr(prowlarr, 'enabled', False):
            clients = prowlarr_service.get_download_clients(prowlarr)
            # get_download_clients() returns [] when Prowlarr cannot be reached.
            if clients:
                categories = set()
                for client in clients:
                    if not isinstance(client, dict):
                        continue
                    if 'qbittorrent' not in str(client.get('implementation') or '').lower():
                        continue
                    for field in client.get('fields') or []:
                        if isinstance(field, dict) and str(field.get('name') or '').lower() == 'category':
                            value = str(field.get('value') or '').strip().lower()
                            if value:  # a blank category would match every uncategorized torrent
                                categories.add(value)
                    for mapping in client.get('categories') or []:
                        if isinstance(mapping, dict):
                            mapped = str(mapping.get('clientCategory') or '').strip().lower()
                            if mapped:
                                categories.add(mapped)
    except Exception as exc:
        logger.warning('Could not read Prowlarr download client categories: %s', exc)
        categories = None

    _prowlarr_category_cache['categories'] = set(categories) if categories is not None else None
    _prowlarr_category_cache['expires'] = now + (
        _PROWLARR_CATEGORY_TTL_SECONDS if categories is not None else _PROWLARR_CATEGORY_FAILURE_TTL_SECONDS
    )
    return categories


def prowlarr_qbt_categories(db: Session) -> set[str] | None:
    """Non-blank categories Prowlarr's qBittorrent client(s) assign; None when unreadable.

    An empty set means Prowlarr was read and its client assigns no category.
    """
    return _prowlarr_qbt_categories(db)


def _row_covers_torrent(row: DownloadClientItem, torrent: dict) -> bool:
    try:
        added_on = float(torrent.get('added_on'))
    except (TypeError, ValueError):
        return True
    if added_on <= 0 or row.created_at is None:
        return True
    created = row.created_at
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    return added_on <= created.timestamp() + _ADDED_AFTER_RECORD_TOLERANCE_SECONDS


def qbt_torrent_is_owned(db: Session, qbt: object, torrent: dict | None) -> bool:
    """Return True only when Optimizarr owns this qBittorrent torrent."""
    if not isinstance(torrent, dict):
        return False
    torrent_hash = normalize_client_id(QBITTORRENT, torrent.get('hash'))
    if not torrent_hash:
        return False

    row = get_owned_item(db, QBITTORRENT, torrent_hash)
    if row is not None:
        if _row_covers_torrent(row, torrent):
            return True
        logger.warning(
            'qBittorrent torrent %s was added after Optimizarr recorded it; treating it as not ours',
            torrent_hash,
        )
        return False

    # Legacy rule for downloads from before the ownership table existed.
    if download_client_service._QBT_TAG not in _split_tags(torrent):
        return False
    category = str(torrent.get('category') or '').strip().lower()
    if not category:
        return False  # an uncategorized torrent never matches the legacy rule
    # The configured category is deliberately not part of this rule: it is
    # user input and may be another app's category. Everything grabbed since
    # the ownership table exists is recognized by its record above.
    if category == LEGACY_CATEGORY:
        return True
    prowlarr_categories = _prowlarr_qbt_categories(db)
    return prowlarr_categories is not None and category in prowlarr_categories


def qbt_hash_is_owned(db: Session, qbt: object, torrent_hash: object) -> bool:
    """Ownership check for a hash when the torrent's info is not at hand."""
    normalized = normalize_client_id(QBITTORRENT, torrent_hash)
    if not normalized:
        return False
    torrent = download_client_service.get_qbt_torrent(qbt, normalized)
    if torrent is None:
        # Not in the client (or unreadable): there is nothing to change, and
        # an unreadable torrent is never treated as ours.
        return False
    torrent = {**torrent, 'hash': torrent.get('hash') or normalized}
    return qbt_torrent_is_owned(db, qbt, torrent)


def sab_item_is_owned(db: Session, nzo_id: object, category: object = None) -> bool:
    """Return True only when Optimizarr owns this SABnzbd job.

    ``category`` is the job's current category in SABnzbd when known. It only
    feeds the legacy rule; the configured category is deliberately ignored.
    """
    normalized = normalize_client_id(SABNZBD, nzo_id)
    if not normalized:
        return False
    if get_owned_item(db, SABNZBD, normalized) is not None:
        return True
    return str(category or '').strip().lower() == LEGACY_CATEGORY


def sab_nzo_is_owned(db: Session, sab: object, nzo_id: object) -> bool:
    """Ownership check for an NZO id when its category is not at hand."""
    normalized = normalize_client_id(SABNZBD, nzo_id)
    if not normalized:
        return False
    if get_owned_item(db, SABNZBD, normalized) is not None:
        return True
    if sab is None:
        return False
    return sab_item_is_owned(db, normalized, download_client_service.get_sab_item_category(sab, normalized))


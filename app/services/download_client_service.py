from __future__ import annotations

import logging
import time
import uuid
from pathlib import Path
import re

import httpx
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import secrets_store
from app.core.security import normalize_http_host_without_port
from app.models.qbittorrent_settings import QBittorrentSettings
from app.models.sabnzbd_settings import SabnzbdSettings
from app.services.media_identity import Verdict, match_media

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT = 15

# qBittorrent torrent states that indicate a completed download
_QBT_COMPLETE_STATES = {
    'uploading',
    'stalledUP',
    'seeding',
    'forcedUP',
    'queuedUP',
    'checkingUP',
    'pausedUP',   # qBittorrent < 5.0
    'stoppedUP',  # qBittorrent 5.0+ (Web API v2.11.0+): renamed from pausedUP
}
_QBT_MOVING_STATES = {'moving'}
_QBT_WAITING_STATES = {
    'queuedDL',
}
# 'pausedDL' (qBittorrent < 5.0) / 'stoppedDL' (5.0+, Web API v2.11.0+: renamed
# from pausedDL) both mean the user paused an in-progress download -- distinct
# from a transient stall the client might recover from on its own.
_QBT_PAUSED_STATES = {'pausedDL', 'stoppedDL'}

MEDIA_SUFFIXES = {'.mkv', '.mp4'}

_QBT_TAG = 'optimizarr'
# Every torrent Optimizarr adds carries one extra tag that nothing else uses,
# "optimizarr-<uuid>". The torrent found under that tag afterwards is the one
# this add created, whatever name or hash qBittorrent gave it. The tag is
# removed again once ownership is recorded.
QBT_ONE_TIME_TAG_RE = re.compile(r'^optimizarr-[0-9a-f]{32}$')
_SUBMIT_TIMEOUT = 60

# What is known about an add request after it was made.
ADD_NOT_SENT = 'not_sent'    # the client was never asked: nothing was added
ADD_ANSWERED = 'answered'    # the client answered; what it did is looked up, not read from the answer
ADD_UNKNOWN = 'unknown'      # no usable answer: the item may or may not exist
ADD_ACCEPTED = 'accepted'    # SABnzbd returned the id of the new job
ADD_REJECTED = 'rejected'    # SABnzbd answered without an id
DEFAULT_DOWNLOAD_CATEGORY = 'optimizarr'
# States a finished torrent sits in once qBittorrent has stopped seeding it:
# 'stoppedUP' on qBittorrent 5, 'pausedUP' on qBittorrent 4.
QBT_FINISHED_SEED_STATES = frozenset({'stoppedUP', 'pausedUP'})


def normalize_download_category(value: object) -> str:
    """Trim and validate a download-client category name.

    Raises ValueError for names qBittorrent/SABnzbd cannot use safely.
    """
    text = str(value if value is not None else '').strip()
    if not text:
        raise ValueError('Category cannot be empty')
    if len(text) > 255:
        raise ValueError('Category is too long')
    if '\\' in text:
        raise ValueError('Category cannot contain backslashes')
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise ValueError('Category cannot contain control characters')
    if text.startswith('/') or text.endswith('/') or '//' in text:
        raise ValueError('Category cannot start or end with "/" or contain "//"')
    return text


def configured_category(settings: object) -> str:
    """Return the category configured on a client settings row."""
    try:
        return normalize_download_category(getattr(settings, 'category', None))
    except ValueError:
        return DEFAULT_DOWNLOAD_CATEGORY


# ─────────────────────────────────────────────────────────────────────────────
# qBittorrent — persistence helpers
# ─────────────────────────────────────────────────────────────────────────────

def get_or_create_qbt_settings(db: Session) -> QBittorrentSettings:
    settings = db.query(QBittorrentSettings).filter(QBittorrentSettings.id == 1).first()
    if settings is None:
        settings = QBittorrentSettings(id=1)
        db.add(settings)
        try:
            db.commit()
            db.refresh(settings)
        except IntegrityError:
            # Initial UI requests are concurrent. Another request may create
            # this singleton after our first SELECT but before our INSERT.
            db.rollback()
            settings = db.query(QBittorrentSettings).filter(QBittorrentSettings.id == 1).first()
            if settings is None:
                raise
    if settings.password and not secrets_store.is_encrypted_secret(settings.password):
        settings.password = secrets_store.encrypt_secret(settings.password)
        db.commit()
        db.refresh(settings)
    return settings


def update_qbt_settings(db: Session, data: dict) -> QBittorrentSettings:
    settings = get_or_create_qbt_settings(db)
    for key, value in data.items():
        if key == 'password':
            if secrets_store.is_masked_secret(value):
                continue
            value = secrets_store.encrypt_secret(value or '')
        elif key == 'host' and value is not None:
            value = normalize_http_host_without_port(value)
        elif key == 'max_download_retries':
            value = max(0, min(20, int(value)))
        elif key == 'category':
            value = normalize_download_category(value)
        elif key == 'remove_completed':
            value = bool(value)
        setattr(settings, key, value)
    db.commit()
    db.refresh(settings)
    return settings


def qbt_settings_to_payload(s: QBittorrentSettings) -> dict:
    return {
        'enabled': s.enabled,
        'host': s.host,
        'port': s.port,
        'username': s.username,
        'password': secrets_store.mask_secret(s.password),
        'max_download_retries': max(0, min(20, int(getattr(s, 'max_download_retries', 1) or 0))),
        'category': configured_category(s),
        'remove_completed': bool(getattr(s, 'remove_completed', False)),
    }


# ─────────────────────────────────────────────────────────────────────────────
# qBittorrent — API helpers
# ─────────────────────────────────────────────────────────────────────────────

def _qbt_base_url(s: QBittorrentSettings) -> str:
    host = normalize_http_host_without_port(s.host or 'http://localhost').rstrip('/')
    return f"{host}:{s.port}"


def _qbt_session(s: QBittorrentSettings) -> httpx.Client:
    base = _qbt_base_url(s)
    # qBittorrent 4.1+ enforces CSRF protection: requests without a matching
    # Referer/Origin header are rejected with 403 Forbidden.
    client = httpx.Client(
        base_url=base,
        timeout=_DEFAULT_TIMEOUT,
        headers={'Referer': base, 'Origin': base},
    )
    qbt_password = secrets_store.decrypt_secret(s.password)
    resp = client.post('/api/v2/auth/login', data={'username': s.username, 'password': qbt_password})
    resp.raise_for_status()
    # qBittorrent commonly returns HTTP 200 with body "Ok."; some versions and
    # reverse-proxy setups return 204 No Content on successful login.
    login_body = resp.text.strip()
    if resp.status_code == 204:
        return client
    if login_body != 'Ok.':
        raise RuntimeError(f'qBittorrent login failed: {login_body!r}')
    return client


def _qbt_torrent_info(client: httpx.Client, torrent_hash: str) -> dict | None:
    # qBittorrent stores hashes in lowercase; normalise before querying.
    resp = client.get('/api/v2/torrents/info', params={'hashes': torrent_hash.lower()})
    resp.raise_for_status()
    items = resp.json()
    return items[0] if items else None


def _ensure_qbt_tag(client: httpx.Client) -> None:
    """Create the 'optimizarr' tag in qBittorrent if it does not already exist.

    Older qBittorrent versions (< 4.4) require the tag to be created via
    /api/v2/torrents/createTags before it can be applied; calling addTags on a
    non-existent tag silently does nothing on those versions.
    """
    try:
        resp = client.post('/api/v2/torrents/createTags', data={'tags': _QBT_TAG})
        if resp.status_code != 200:
            logger.warning('createTags returned HTTP %d (non-fatal)', resp.status_code)
    except Exception as exc:
        logger.warning('createTags call failed (non-fatal): %s', exc)


def _ensure_qbt_category(client: httpx.Client, category: str) -> bool:
    """Create a qBittorrent category if it is missing.

    Only the name is sent: an existing category is never edited and no save
    path is ever set. HTTP 409 means the category already exists.
    """
    try:
        resp = client.post('/api/v2/torrents/createCategory', data={'category': category})
    except Exception as exc:
        logger.warning('createCategory call failed for %r: %s', category, exc)
        return False
    if resp.status_code in (200, 409):
        return True
    logger.warning('createCategory returned HTTP %d for %r', resp.status_code, category)
    return False


def _qbt_has_tag(info: dict) -> bool:
    return _QBT_TAG in {part.strip().lower() for part in str(info.get('tags') or '').split(',')}


def mark_qbt_torrent(
    s: QBittorrentSettings,
    torrent_hash: str,
    *,
    category: str | None = None,
    max_attempts: int = 5,
) -> bool:
    """Tag a torrent with 'optimizarr' and, when given, move it to a category.

    Only call this for torrents Optimizarr owns. Calls createTags first to
    ensure the tag exists on older qBittorrent versions, creates the category
    if it is missing, then retries up to max_attempts times with a short
    back-off to handle the race where the torrent hasn't been indexed by qBit
    yet (e.g. magnet links need metadata first). Returns True once the tag,
    and the category when requested, are confirmed on the torrent.
    Use max_attempts=1 for a quick fire-and-check with no sleeping.

    Automatic Torrent Management is never switched on or off here. When it is
    on, qBittorrent may move the files after a category change, so callers
    must read the current content_path before importing.
    """
    try:
        client = _qbt_session(s)
        _ensure_qbt_tag(client)
        if category:
            _ensure_qbt_category(client, category)
        hash_lower = torrent_hash.lower()
        for attempt in range(max_attempts):
            resp = client.post('/api/v2/torrents/addTags', data={'hashes': hash_lower, 'tags': _QBT_TAG})
            if resp.status_code != 200:
                logger.warning(
                    'addTags returned HTTP %d for torrent %s (attempt %d/%d)',
                    resp.status_code, torrent_hash, attempt + 1, max_attempts,
                )
            info = _qbt_torrent_info(client, hash_lower)
            if info is not None and category and str(info.get('category') or '') != category:
                resp = client.post(
                    '/api/v2/torrents/setCategory',
                    data={'hashes': hash_lower, 'category': category},
                )
                if resp.status_code != 200:
                    logger.warning(
                        'setCategory returned HTTP %d for torrent %s (attempt %d/%d)',
                        resp.status_code, torrent_hash, attempt + 1, max_attempts,
                    )
                info = _qbt_torrent_info(client, hash_lower)
            if info is None:
                logger.debug(
                    'mark_qbt_torrent: torrent %s not found in qBit on attempt %d/%d — '
                    'torrent may not be indexed yet',
                    torrent_hash, attempt + 1, max_attempts,
                )
            elif _qbt_has_tag(info) and (not category or str(info.get('category') or '') == category):
                logger.info(
                    'Confirmed optimizarr tag%s on torrent %s (attempt %d)',
                    f' and category {category!r}' if category else '',
                    torrent_hash,
                    attempt + 1,
                )
                return True
            else:
                logger.debug(
                    'mark_qbt_torrent: tag/category not confirmed on torrent %s '
                    '(attempt %d/%d); current tags=%r category=%r',
                    torrent_hash, attempt + 1, max_attempts, info.get('tags'), info.get('category'),
                )
            if attempt < max_attempts - 1:
                time.sleep(3)
        logger.warning(
            'Could not verify optimizarr tag/category on torrent %s after %d attempts',
            torrent_hash,
            max_attempts,
        )
        return False
    except Exception as exc:
        logger.warning('Failed to tag qBittorrent torrent %s: %s', torrent_hash, exc)
        return False


def tag_qbt_torrent(s: QBittorrentSettings, torrent_hash: str, max_attempts: int = 5) -> bool:
    """Tag an owned torrent with 'optimizarr' without changing its category."""
    return mark_qbt_torrent(s, torrent_hash, category=None, max_attempts=max_attempts)


def get_all_qbt_tagged_torrents(s: QBittorrentSettings) -> list[dict]:
    """Return all torrents tagged with 'optimizarr' from qBittorrent.

    Used on startup to reconcile in-flight download jobs against what qBit
    actually has, including finding downloads that completed while offline.
    """
    try:
        client = _qbt_session(s)
        resp = client.get('/api/v2/torrents/info', params={'tag': _QBT_TAG})
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        logger.warning('Failed to fetch tagged torrents from qBittorrent: %s', exc)
        return []


def list_qbt_torrents(s: QBittorrentSettings) -> list[dict] | None:
    """Return ALL torrents from qBittorrent, or None when they cannot be read.

    Use this instead of get_all_qbt_torrents() wherever "no torrents" and
    "qBittorrent did not answer" must not be confused, such as ownership
    decisions and anything that deletes.
    """
    try:
        client = _qbt_session(s)
        resp = client.get('/api/v2/torrents/info')
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, list):
            raise ValueError('unexpected torrents/info payload')
        return [item for item in payload if isinstance(item, dict)]
    except Exception as exc:
        logger.warning('Failed to fetch all torrents from qBittorrent: %s', exc)
        return None


def get_all_qbt_torrents(s: QBittorrentSettings) -> list[dict]:
    """Return ALL torrents from qBittorrent (no tag filter).

    Each dict includes at minimum: hash, name, added_on,
    state, content_path, save_path, progress. Returns [] on failure.
    """
    torrents = list_qbt_torrents(s)
    return torrents if torrents is not None else []


def get_qbt_torrent(s: QBittorrentSettings, torrent_hash: str) -> dict | None:
    """Return one torrent's info, or None when it is missing or unreadable."""
    try:
        client = _qbt_session(s)
        return _qbt_torrent_info(client, str(torrent_hash or ''))
    except Exception as exc:
        logger.warning('Failed to read qBittorrent torrent %s: %s', torrent_hash, exc)
        return None


def get_qbt_preferences(s: QBittorrentSettings) -> dict | None:
    """Return qBittorrent's application preferences, or None when unreadable."""
    try:
        client = _qbt_session(s)
        resp = client.get('/api/v2/app/preferences')
        resp.raise_for_status()
        payload = resp.json()
        return payload if isinstance(payload, dict) else None
    except Exception as exc:
        logger.warning('Failed to read qBittorrent preferences: %s', exc)
        return None


def _as_number(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None  # reject NaN


# How long before an inactive-limit stop the torrent must have been seen
# seeding: the removal check interval (300s) plus a small margin. A torrent
# stopped by hand inside this window cannot be told apart, so limits that are
# not comfortably longer than the window are not honoured at all.
_QBT_INACTIVE_STOP_SLACK_SECONDS = 360
_LIMIT_NONE = 'none'
_LIMIT_UNKNOWN = 'unknown'


# ─────────────────────────────────────────────────────────────────────────────
# qBittorrent — adding torrents
# ─────────────────────────────────────────────────────────────────────────────

# torrents/add takes "tags" since Web API 2.6.2 (qBittorrent 4.3.2). An older
# qBittorrent ignores them, so the one-time tag that proves which torrent is
# ours would never arrive.
QBT_MIN_WEBAPI_VERSION = (2, 6, 2)
QBT_TOO_OLD_MESSAGE = 'qBittorrent is too old; update to 4.3.2 or newer'


def parse_qbt_webapi_version(text: object) -> tuple[int, ...] | None:
    """'2.11.2' -> (2, 11, 2). The parts are numbers, so 2.11 is newer than 2.8."""
    parts = str(text or '').strip().lstrip('vV').split('.')
    if not parts or not all(part.isdigit() for part in parts):
        return None
    return tuple(int(part) for part in parts)


def get_qbt_webapi_version(s: QBittorrentSettings) -> tuple[int, ...] | None:
    """qBittorrent's Web API version, or None when it cannot be read."""
    try:
        client = _qbt_session(s)
        resp = client.get('/api/v2/app/webapiVersion')
        resp.raise_for_status()
        version = parse_qbt_webapi_version(resp.text)
    except Exception as exc:
        logger.warning('Failed to read the qBittorrent Web API version: %s', type(exc).__name__)
        return None
    if version is None:
        logger.warning('qBittorrent reported a Web API version that could not be understood')
    return version


def qbt_webapi_version_is_too_old(version: tuple[int, ...]) -> bool:
    return tuple(version) < QBT_MIN_WEBAPI_VERSION


def new_qbt_one_time_tag() -> str:
    return f'{_QBT_TAG}-{uuid.uuid4().hex}'


def is_qbt_one_time_tag(tag: object) -> bool:
    return bool(QBT_ONE_TIME_TAG_RE.fullmatch(str(tag or '').strip().lower()))


def qbt_torrent_tags(torrent: dict | None) -> set[str]:
    if not isinstance(torrent, dict):
        return set()
    return {part.strip().lower() for part in str(torrent.get('tags') or '').split(',') if part.strip()}


def _format_limit(value: float | int) -> str:
    number = float(value)
    return str(int(number)) if number == int(number) else repr(number)


def add_qbt_torrent(
    s: QBittorrentSettings,
    *,
    category: str,
    one_time_tag: str,
    torrent_file: bytes | None = None,
    magnet: str | None = None,
    ratio_limit: float | None = None,
    seeding_time_limit: int | None = None,
) -> str:
    """Add a torrent file or magnet link to qBittorrent in Optimizarr's category.

    The torrent gets the ``optimizarr`` tag and ``one_time_tag``. No save
    path, Automatic Torrent Management mode or stopped state is sent, so
    qBittorrent's own settings and the category decide those. Share limits are
    sent only when given, so qBittorrent's global limits apply otherwise.

    The answer is not interpreted ("Ok.", "Fails.", HTTP 409 and JSON all occur
    depending on the version): callers look the torrent up by ``one_time_tag``.
    Returns ADD_NOT_SENT, ADD_ANSWERED or ADD_UNKNOWN.
    """
    if not is_qbt_one_time_tag(one_time_tag) or bool(torrent_file) == bool(magnet):
        return ADD_NOT_SENT
    try:
        client = _qbt_session(s)
        _ensure_qbt_tag(client)
        if not _ensure_qbt_category(client, category):
            return ADD_NOT_SENT
    except Exception as exc:
        logger.warning('qBittorrent could not be prepared for an add: %s', type(exc).__name__)
        return ADD_NOT_SENT

    data: dict[str, str] = {'category': category, 'tags': f'{_QBT_TAG},{one_time_tag}'}
    if ratio_limit is not None:
        data['ratioLimit'] = _format_limit(ratio_limit)
    if seeding_time_limit is not None:
        data['seedingTimeLimit'] = str(int(seeding_time_limit))
    try:
        if torrent_file:
            resp = client.post(
                '/api/v2/torrents/add',
                data=data,
                files={'torrents': ('release.torrent', torrent_file, 'application/x-bittorrent')},
                timeout=_SUBMIT_TIMEOUT,
            )
        else:
            resp = client.post('/api/v2/torrents/add', data={**data, 'urls': magnet}, timeout=_SUBMIT_TIMEOUT)
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        logger.warning('qBittorrent add was not sent: %s', type(exc).__name__)
        return ADD_NOT_SENT
    except Exception as exc:
        # The magnet link is part of the request: never log the exception text.
        logger.warning('qBittorrent add got no answer: %s', type(exc).__name__)
        return ADD_UNKNOWN
    logger.info('qBittorrent add answered HTTP %d %r', resp.status_code, resp.text[:40])
    if resp.status_code >= 500:
        # A server error says nothing about whether the torrent was added.
        return ADD_UNKNOWN
    return ADD_ANSWERED


def find_qbt_torrents_by_tag(s: QBittorrentSettings, tag: str) -> list[dict] | None:
    """Return the torrents carrying ``tag``, or None when qBittorrent cannot be read."""
    wanted = str(tag or '').strip().lower()
    if not wanted:
        return []
    try:
        client = _qbt_session(s)
        resp = client.get('/api/v2/torrents/info', params={'tag': wanted})
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, list):
            raise ValueError('unexpected torrents/info payload')
    except Exception as exc:
        logger.warning('Failed to look up qBittorrent torrents by tag: %s', exc)
        return None
    # A qBittorrent that does not know the tag filter returns every torrent,
    # so the tag is always checked here as well.
    return [item for item in payload if isinstance(item, dict) and wanted in qbt_torrent_tags(item)]


def list_qbt_tags(s: QBittorrentSettings) -> list[str] | None:
    """Return every tag qBittorrent knows, or None when unreadable."""
    try:
        client = _qbt_session(s)
        resp = client.get('/api/v2/torrents/tags')
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, list):
            raise ValueError('unexpected torrents/tags payload')
        return [str(item) for item in payload]
    except Exception as exc:
        logger.warning('Failed to list qBittorrent tags: %s', exc)
        return None


def clear_qbt_one_time_tag(s: QBittorrentSettings, tag: str, torrent_hash: str | None = None) -> bool:
    """Take a one-time tag off its torrent and delete it from qBittorrent's tag list.

    Refuses anything that is not a one-time tag, so the ``optimizarr`` tag and
    other apps' tags can never be removed through here.
    """
    wanted = str(tag or '').strip().lower()
    if not is_qbt_one_time_tag(wanted):
        return False
    try:
        client = _qbt_session(s)
        if torrent_hash:
            client.post(
                '/api/v2/torrents/removeTags',
                data={'hashes': str(torrent_hash).lower(), 'tags': wanted},
            ).raise_for_status()
        client.post('/api/v2/torrents/deleteTags', data={'tags': wanted}).raise_for_status()
        return True
    except Exception as exc:
        logger.warning('Failed to remove qBittorrent one-time tag: %s', exc)
        return False


def _limits_equal(current: object, wanted: float) -> bool:
    number = _as_number(current)
    return number is not None and abs(number - float(wanted)) < 0.005


def ensure_qbt_share_limits(
    s: QBittorrentSettings,
    torrent_hash: str,
    *,
    ratio_limit: float | None = None,
    seeding_time_limit: int | None = None,
) -> bool:
    """Make sure an owned torrent has the share limits it was added with.

    Older qBittorrent versions ignore the limits sent with an add. A limit
    that is not given is left exactly as qBittorrent has it. Returns True once
    the given limits are confirmed on the torrent.
    """
    if ratio_limit is None and seeding_time_limit is None:
        return True
    try:
        client = _qbt_session(s)
        hash_lower = str(torrent_hash or '').lower()
        info = _qbt_torrent_info(client, hash_lower)
        if info is None:
            return False

        def confirmed(current: dict) -> bool:
            return (
                (ratio_limit is None or _limits_equal(current.get('ratio_limit'), ratio_limit))
                and (seeding_time_limit is None or _limits_equal(current.get('seeding_time_limit'), seeding_time_limit))
            )

        if confirmed(info):
            return True

        def keep(field: str) -> str:
            number = _as_number(info.get(field))
            return _format_limit(number) if number is not None else '-2'

        data = {
            'hashes': hash_lower,
            'ratioLimit': _format_limit(ratio_limit) if ratio_limit is not None else keep('ratio_limit'),
            'seedingTimeLimit': (
                str(int(seeding_time_limit)) if seeding_time_limit is not None else keep('seeding_time_limit')
            ),
            'inactiveSeedingTimeLimit': keep('inactive_seeding_time_limit'),
        }
        # Newer qBittorrent versions require these with setShareLimits. The
        # torrent's own values are sent back, so nothing else about it changes.
        for info_field, form_field in (
            ('share_limit_action', 'shareLimitAction'),
            ('share_limits_mode', 'shareLimitsMode'),
        ):
            value = info.get(info_field)
            if value is not None and str(value).strip() != '':
                data[form_field] = str(value)
        resp = client.post('/api/v2/torrents/setShareLimits', data=data)
        if resp.status_code != 200:
            logger.warning('setShareLimits returned HTTP %d for torrent %s', resp.status_code, hash_lower)
        info = _qbt_torrent_info(client, hash_lower)
        return info is not None and confirmed(info)
    except Exception as exc:
        logger.warning('Failed to set share limits on qBittorrent torrent %s: %s', torrent_hash, exc)
        return False


def _resolve_qbt_share_limit(
    torrent: dict,
    prefs: dict,
    torrent_key: str,
    prefs_enabled_key: str,
    prefs_value_key: str,
    *,
    missing_means_none: bool = False,
) -> float | str:
    """Return the limit that applies to a torrent, _LIMIT_NONE or _LIMIT_UNKNOWN.

    qBittorrent uses -2 for "use the global setting" and -1 for "no limit".
    """
    if torrent_key not in torrent:
        return _LIMIT_NONE if missing_means_none else _LIMIT_UNKNOWN
    value = _as_number(torrent.get(torrent_key))
    if value is None:
        return _LIMIT_UNKNOWN
    if value == -1:
        return _LIMIT_NONE
    if value == -2:
        enabled = prefs.get(prefs_enabled_key)
        if not isinstance(enabled, bool):
            return _LIMIT_UNKNOWN
        if not enabled:
            return _LIMIT_NONE
        global_value = _as_number(prefs.get(prefs_value_key))
        if global_value is None or global_value < 0:
            return _LIMIT_UNKNOWN
        return global_value
    if value < 0:
        return _LIMIT_UNKNOWN
    return value


def _qbt_share_limits_match_all(torrent: dict, prefs: dict) -> bool:
    """True when qBittorrent requires every enabled limit (newer versions only)."""
    def parse(value: object) -> bool | None:
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, (int, float)):
            if value == 1:
                return True
            if value == 0:
                return False
            return None
        text = str(value).strip().lower()
        if text in {'matchall', 'all'}:
            return True
        if text in {'matchany', 'any'}:
            return False
        return None

    own = parse(torrent.get('share_limits_mode'))
    if own is not None:
        return own
    return bool(parse(prefs.get('share_limits_mode')))


def qbt_seeding_limit_reached(
    torrent: dict,
    prefs: dict,
    *,
    now: float | None = None,
    last_seen_seeding: float | None = None,
) -> str | None:
    """Describe the seeding limit a torrent has reached, or return None.

    Uses the torrent's own ratio_limit / seeding_time_limit /
    inactive_seeding_time_limit, falling back to the global preferences for
    -2. Limits are in minutes; seeding_time is in seconds. Missing or
    unreadable data never counts as a reached limit.

    A torrent stopped by hand keeps accumulating inactivity, so the inactive
    limit only counts when ``last_seen_seeding`` (wall-clock time the caller
    last saw the torrent still seeding) falls close to the moment the limit
    was due. Without that observation the inactive limit is ignored.
    """
    if not isinstance(torrent, dict) or not isinstance(prefs, dict):
        return None
    current = time.time() if now is None else now
    checks: list[tuple[str, bool]] = []  # (description, met) for each limit that applies
    unknown = False

    ratio_limit = _resolve_qbt_share_limit(torrent, prefs, 'ratio_limit', 'max_ratio_enabled', 'max_ratio')
    if ratio_limit == _LIMIT_UNKNOWN:
        unknown = True
    elif ratio_limit != _LIMIT_NONE:
        ratio = _as_number(torrent.get('ratio'))
        # qBittorrent reports -1 for an unbounded ratio; treat it as unknown.
        met = ratio is not None and ratio >= 0 and ratio >= ratio_limit
        checks.append((f'ratio {ratio if ratio is not None else "?"} >= limit {ratio_limit:g}', met))

    seeding_limit = _resolve_qbt_share_limit(
        torrent, prefs, 'seeding_time_limit', 'max_seeding_time_enabled', 'max_seeding_time',
    )
    if seeding_limit == _LIMIT_UNKNOWN:
        unknown = True
    elif seeding_limit != _LIMIT_NONE:
        seeding_seconds = _as_number(torrent.get('seeding_time'))
        seeding_minutes = int(seeding_seconds // 60) if seeding_seconds is not None and seeding_seconds >= 0 else None
        met = seeding_minutes is not None and seeding_minutes >= seeding_limit
        checks.append((
            f'seeding time {seeding_minutes if seeding_minutes is not None else "?"} min >= limit {seeding_limit:g} min',
            met,
        ))

    inactive_limit = _resolve_qbt_share_limit(
        torrent,
        prefs,
        'inactive_seeding_time_limit',
        'max_inactive_seeding_time_enabled',
        'max_inactive_seeding_time',
        missing_means_none=True,  # qBittorrent older than 4.6 has no inactive limit
    )
    if inactive_limit == _LIMIT_UNKNOWN:
        unknown = True
    elif inactive_limit != _LIMIT_NONE:
        last_activity = _as_number(torrent.get('last_activity'))
        inactive_minutes = (
            int((current - last_activity) // 60)
            if last_activity is not None and 0 < last_activity <= current
            else None
        )
        seen_seeding_near_limit = (
            last_seen_seeding is not None
            and last_activity is not None
            and inactive_limit * 60 >= 2 * _QBT_INACTIVE_STOP_SLACK_SECONDS
            and last_seen_seeding >= last_activity + inactive_limit * 60 - _QBT_INACTIVE_STOP_SLACK_SECONDS
        )
        met = seen_seeding_near_limit and inactive_minutes is not None and inactive_minutes >= inactive_limit
        checks.append((
            f'inactive seeding time {inactive_minutes if inactive_minutes is not None else "?"} min '
            f'>= limit {inactive_limit:g} min',
            met,
        ))

    if _qbt_share_limits_match_all(torrent, prefs):
        # Every enabled limit must be met, and one that cannot be checked
        # (including the newer minimum-seed-count limit) blocks removal.
        seed_count_limit = _resolve_qbt_share_limit(
            torrent, prefs, 'min_seed_count_limit', 'min_seed_count_enabled', 'min_seed_count',
            missing_means_none=not prefs.get('min_seed_count_enabled'),
        )
        if unknown or seed_count_limit != _LIMIT_NONE or not checks:
            return None
        if all(met for _description, met in checks):
            return ' and '.join(description for description, _met in checks)
        return None

    for description, met in checks:
        if met:
            return description
    return None


def qbt_state_flags(state: str) -> dict:
    """Classify a qBittorrent torrent 'state' string into status flags.

    Shared by get_qbt_status() and download_monitor_service's replacement-
    torrent recovery paths so the state->flag mapping only lives in one place.
    """
    is_complete = state in _QBT_COMPLETE_STATES
    return {
        'is_complete': is_complete,
        'is_moving': state in _QBT_MOVING_STATES and not is_complete,
        'is_waiting': state in _QBT_WAITING_STATES and not is_complete,
        'is_paused': state in _QBT_PAUSED_STATES,
        # 'error'/'missingFiles' are terminal -- qBit will not recover these on
        # its own, unlike a transient 'stalledDL', so they should be retried
        # right away rather than waiting out the generic download timeout. A
        # user-initiated pause ('pausedDL'/'stoppedDL') is reported via
        # is_paused above, not is_stalled.
        'is_stalled': state in ('stalledDL', 'missingFiles', 'error'),
        'is_failed': state in ('error', 'missingFiles'),
    }


def get_qbt_status(s: QBittorrentSettings, torrent_hash: str) -> dict:
    """Returns progress, eta, speed, completion, and save_path for a torrent."""
    try:
        client = _qbt_session(s)
        info = _qbt_torrent_info(client, torrent_hash)
        if info is None:
            return {
                'progress_percent': 0,
                'eta_seconds': None,
                'download_speed_bps': None,
                'is_complete': False,
                'is_moving': False,
                'is_waiting': False,
                'is_paused': False,
                'is_stalled': False,
                'is_failed': False,
                'qbt_state': None,
                'save_path': None,
                'not_found': True,
            }

        state = info.get('state', '')
        progress = int(info.get('progress', 0) * 100)
        eta_raw = info.get('eta')
        eta_seconds: int | None
        try:
            eta_seconds = int(float(eta_raw))
        except (TypeError, ValueError):
            eta_seconds = None
        if eta_seconds is not None and eta_seconds < 0:
            eta_seconds = None
        dl_speed = info.get('dlspeed')
        try:
            download_speed_bps = int(float(dl_speed))
        except (TypeError, ValueError):
            download_speed_bps = None
        if download_speed_bps is not None and download_speed_bps < 0:
            download_speed_bps = None
        # content_path is the actual file/folder; fall back to save_path (directory)
        save_path = info.get('content_path') or info.get('save_path')
        return {
            'progress_percent': progress,
            'eta_seconds': eta_seconds,
            'download_speed_bps': download_speed_bps,
            **qbt_state_flags(state),
            'name': info.get('name') or '',
            'hash': info.get('hash') or torrent_hash,
            'added_on': info.get('added_on'),
            'qbt_state': state,
            'save_path': save_path,
            'not_found': False,
        }
    except Exception as exc:
        logger.warning('qBittorrent status check failed for %s: %s', torrent_hash, exc)
        return {
            'progress_percent': 0,
            'eta_seconds': None,
            'download_speed_bps': None,
            'is_complete': False,
            'is_moving': False,
            'is_waiting': False,
            'is_paused': False,
            'is_stalled': False,
            'is_failed': False,
            'qbt_state': None,
            'save_path': None,
            'not_found': False,
            'status_unavailable': True,
        }


def remove_qbt_torrent(s: QBittorrentSettings, torrent_hash: str, *, delete_files: bool = False) -> bool:
    """Remove an incomplete torrent from qBittorrent.

    Completed torrents are deliberately immutable here: removing either the
    torrent or its payload would stop seeding and can violate tracker rules.
    """
    try:
        client = _qbt_session(s)
        info = _qbt_torrent_info(client, torrent_hash)
        if info is None:
            return True
        state = str(info.get('state') or '')
        try:
            progress = float(info.get('progress') or 0)
        except (TypeError, ValueError):
            progress = 0.0
        if state in _QBT_COMPLETE_STATES or progress >= 1.0:
            logger.warning(
                'qBittorrent: refusing to remove completed torrent %s '
                '(state=%s, delete_files=%s); seeding must be preserved',
                torrent_hash,
                state or 'unknown',
                delete_files,
            )
            return False
        resp = client.post(
            '/api/v2/torrents/delete',
            data={
                'hashes': str(torrent_hash or '').lower(),
                'deleteFiles': 'true' if delete_files else 'false',
            },
        )
        resp.raise_for_status()
        return True
    except Exception as exc:
        logger.warning('qBittorrent: failed to remove torrent %s: %s', torrent_hash, exc)
        return False


def set_qbt_torrent_paused(s: QBittorrentSettings, torrent_hash: str, *, paused: bool) -> bool:
    """Pause or resume one unfinished torrent. Returns True when qBittorrent confirmed it."""
    hash_lower = str(torrent_hash or '').strip().lower()
    # Web API 2.11 (qBittorrent 5) renamed pause/resume to stop/start.
    names = ('stop', 'pause') if paused else ('start', 'resume')
    try:
        client = _qbt_session(s)
        info = _qbt_torrent_info(client, hash_lower)
        # The call also takes "all" and lists of hashes: only go on for a hash
        # that names exactly the torrent qBittorrent just returned.
        if info is None or str(info.get('hash') or '').lower() != hash_lower:
            return False
        progress = _as_number(info.get('progress'))
        if progress is None or progress >= 1.0 or str(info.get('state') or '') in _QBT_COMPLETE_STATES:
            logger.info('qBittorrent: not pausing or resuming torrent %s; it has finished downloading', hash_lower)
            return False
        for name in names:
            resp = client.post(f'/api/v2/torrents/{name}', data={'hashes': hash_lower})
            if resp.status_code != 404:
                break
        resp.raise_for_status()
        return True
    except Exception as exc:
        logger.warning(
            'qBittorrent: failed to %s torrent %s: %s', 'pause' if paused else 'resume', hash_lower, type(exc).__name__,
        )
        return False


def remove_finished_qbt_seed(
    s: QBittorrentSettings,
    torrent_hash: str,
    *,
    delete_files: bool,
    confirm=None,
) -> bool:
    """Remove a torrent that qBittorrent has finished seeding and stopped.

    Kept separate from remove_qbt_torrent() on purpose: that function is the
    one retry/reset code calls and it must keep refusing completed torrents.
    This one is the opposite and refuses anything that is not 100% complete
    and stopped. The torrent is re-read here; ``confirm`` receives that fresh
    info and must return True for the delete to go ahead.
    """
    try:
        client = _qbt_session(s)
        hash_lower = str(torrent_hash or '').strip().lower()
        if not hash_lower:
            return False
        info = _qbt_torrent_info(client, hash_lower)
        if info is None:
            return False
        state = str(info.get('state') or '')
        progress = _as_number(info.get('progress'))
        if state not in QBT_FINISHED_SEED_STATES or progress is None or progress < 1.0:
            logger.info(
                'qBittorrent: not removing torrent %s; it changed before the delete (state=%s progress=%s)',
                torrent_hash, state or 'unknown', progress,
            )
            return False
        if confirm is not None and not confirm(info):
            logger.info('qBittorrent: not removing torrent %s; it no longer meets the removal rules', torrent_hash)
            return False
        resp = client.post(
            '/api/v2/torrents/delete',
            data={'hashes': hash_lower, 'deleteFiles': 'true' if delete_files else 'false'},
        )
        resp.raise_for_status()
        return True
    except Exception as exc:
        logger.warning('qBittorrent: failed to remove finished torrent %s: %s', torrent_hash, exc)
        return False


def get_qbt_default_save_path(s: QBittorrentSettings) -> str | None:
    """Return qBittorrent's configured default completed-download directory."""
    try:
        client = _qbt_session(s)
        resp = client.get('/api/v2/app/preferences')
        resp.raise_for_status()
        payload = resp.json()
        save_path = payload.get('save_path')
        if isinstance(save_path, str) and save_path.strip():
            return save_path.strip()
    except Exception as exc:
        logger.warning('Failed to read qBittorrent default save path: %s', exc)
    return None


def test_qbt_connection(s: QBittorrentSettings) -> dict:
    try:
        client = _qbt_session(s)
        resp = client.get('/api/v2/app/version')
        resp.raise_for_status()
        result: dict = {'success': True, 'version': resp.text.strip()}
    except Exception as exc:
        return {'success': False, 'error': str(exc)}

    # A warning never fails the test.
    try:
        api_resp = client.get('/api/v2/app/webapiVersion')
        api_resp.raise_for_status()
        api_version = parse_qbt_webapi_version(api_resp.text)
        if api_version is not None and qbt_webapi_version_is_too_old(api_version):
            # Nothing can be downloaded through this client: say only this.
            result['warning'] = (
                f'{QBT_TOO_OLD_MESSAGE}. Optimizarr marks the torrents it adds with a tag, '
                'and this version cannot take one with a new torrent.'
            )
            return result
    except Exception as exc:
        logger.debug('qBittorrent connection test could not read the Web API version: %s', type(exc).__name__)
    try:
        prefs_resp = client.get('/api/v2/app/preferences')
        prefs_resp.raise_for_status()
        action = _as_number((prefs_resp.json() or {}).get('max_ratio_act'))
        if action == 1:
            result['warning'] = (
                'qBittorrent is set to remove torrents when they reach the seeding limit. '
                '"Remove torrent" leaves the files behind and Optimizarr can no longer clean them up. '
                'Set the action to "Stop torrent" instead.'
            )
        elif action == 3:
            result['warning'] = (
                'qBittorrent is set to remove torrents and their files when they reach the seeding limit. '
                'A download that reaches its limit before Optimizarr imports it is lost. '
                'Set the action to "Stop torrent" and let "Remove completed" clean up instead.'
            )
        elif action == 2:
            result['warning'] = (
                'qBittorrent is set to enable super seeding at the seeding limit, so torrents never stop '
                'and "Remove completed" never runs. Set the action to "Stop torrent" instead.'
            )
    except Exception as exc:
        logger.debug('qBittorrent connection test could not read preferences: %s', exc)
    return result


# ─────────────────────────────────────────────────────────────────────────────
# SABnzbd — persistence helpers
# ─────────────────────────────────────────────────────────────────────────────

def get_or_create_sab_settings(db: Session) -> SabnzbdSettings:
    settings = db.query(SabnzbdSettings).filter(SabnzbdSettings.id == 1).first()
    if settings is None:
        settings = SabnzbdSettings(id=1)
        db.add(settings)
        try:
            db.commit()
            db.refresh(settings)
        except IntegrityError:
            db.rollback()
            settings = db.query(SabnzbdSettings).filter(SabnzbdSettings.id == 1).first()
            if settings is None:
                raise
    if settings.api_key and not secrets_store.is_encrypted_secret(settings.api_key):
        settings.api_key = secrets_store.encrypt_secret(settings.api_key)
        db.commit()
        db.refresh(settings)
    return settings


def update_sab_settings(db: Session, data: dict) -> SabnzbdSettings:
    settings = get_or_create_sab_settings(db)
    for key, value in data.items():
        if key == 'api_key':
            if secrets_store.is_masked_secret(value):
                continue
            value = secrets_store.encrypt_secret(value or '')
        elif key == 'host' and value is not None:
            value = normalize_http_host_without_port(value)
        elif key == 'max_download_retries':
            value = max(0, min(20, int(value)))
        elif key == 'category':
            value = normalize_download_category(value)
        setattr(settings, key, value)
    db.commit()
    db.refresh(settings)
    return settings


def sab_settings_to_payload(s: SabnzbdSettings) -> dict:
    return {
        'enabled': s.enabled,
        'host': s.host,
        'port': s.port,
        'api_key': secrets_store.mask_secret(s.api_key),
        'max_download_retries': max(0, min(20, int(getattr(s, 'max_download_retries', 10) or 0))),
        'category': configured_category(s),
    }


# ─────────────────────────────────────────────────────────────────────────────
# SABnzbd — API helpers
# ─────────────────────────────────────────────────────────────────────────────

def _sab_base_url(s: SabnzbdSettings) -> str:
    host = normalize_http_host_without_port(s.host or 'http://localhost').rstrip('/')
    return f"{host}:{s.port}"


class SabApiError(RuntimeError):
    """A SABnzbd API call failed. The message never contains the request URL."""


def _sab_api(s: SabnzbdSettings, **params) -> dict:
    url = f"{_sab_base_url(s)}/api"
    merged = {'output': 'json', 'apikey': secrets_store.decrypt_secret(s.api_key), **params}
    # The API key is part of the request URL, and httpx puts the URL in its
    # error messages. Errors are replaced so the key cannot reach a log or the
    # Test Connection result.
    try:
        resp = httpx.get(url, params=merged, timeout=_DEFAULT_TIMEOUT)
    except httpx.HTTPError as exc:
        raise SabApiError(f'SABnzbd request failed ({type(exc).__name__})') from None
    if resp.status_code >= 400:
        raise SabApiError(f'SABnzbd answered HTTP {resp.status_code}') from None
    try:
        return resp.json()
    except ValueError:
        raise SabApiError('SABnzbd returned an unreadable answer') from None


def _parse_sab_eta_seconds(value: object) -> int | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text == '-':
        return None
    if ':' in text:
        parts = text.split(':')
        try:
            nums = [int(float(part.strip())) for part in parts]
        except ValueError:
            return None
        if len(nums) == 3:
            return max(0, (nums[0] * 3600) + (nums[1] * 60) + nums[2])
        if len(nums) == 2:
            return max(0, (nums[0] * 60) + nums[1])
        return None
    try:
        parsed = int(float(text))
    except ValueError:
        return None
    return parsed if parsed >= 0 else None


def _sab_call_succeeded(payload: object) -> bool:
    if not isinstance(payload, dict):
        return False
    if payload.get('error'):
        return False
    status = payload.get('status')
    if isinstance(status, bool):
        return status
    if status is None:
        # Some SAB endpoints return data without a "status" key.
        return True
    status_text = str(status).strip().lower()
    return status_text in {'true', 'ok', 'success', '1'}


def _sab_is_moving_status(status: object) -> bool:
    status_text = str(status or '').strip().lower()
    return status_text in {'moving', 'move'}


def _sab_is_unpacking_status(status: object) -> bool:
    status_text = str(status or '').strip().lower()
    return status_text in {
        'extracting',
        'unpacking',
    }


def _sab_is_repairing_status(status: object) -> bool:
    status_text = str(status or '').strip().lower()
    return status_text in {
        'repairing',
        'verifying',
    }


def _sab_is_waiting_status(status: object) -> bool:
    status_text = str(status or '').strip().lower()
    return status_text in {
        'queued',
        'paused',
        'idle',
    }


def _sab_status_from_snapshot(nzo_id: str, queue_data: dict, history_data: dict | None) -> dict:
    """Compute an NZO's status from an already-fetched queue/history snapshot.

    Pure function, no API calls -- shared by get_sab_status() (fetches its own
    snapshot for a single NZO) and get_sab_status_from_snapshot() (reuses one
    snapshot across many NZOs in a single monitor tick). history_data may be
    None to check only the queue, matching get_sab_status()'s lazy fetch of
    history only when the NZO isn't found in the queue.
    """
    target_nzo_id = str(nzo_id or '').strip()
    if not isinstance(queue_data, dict) or not isinstance(queue_data.get('queue'), dict):
        return {'status_unavailable': True}
    queue_info = queue_data['queue']
    # SABnzbd's top-level queue.paused flag reflects an engine-wide pause
    # (the user paused the whole queue). This is a separate signal from
    # each slot's own `status` text, which is not guaranteed to be
    # rewritten to "Paused" for a slot that was actively transferring
    # when the pause was applied.
    queue_paused = bool(queue_info.get('paused'))
    slots = queue_info.get('slots', [])
    for slot_index, slot in enumerate(slots):
        if str(slot.get('nzo_id') or '').strip() == target_nzo_id:
            pct = slot.get('percentage', 0)
            try:
                pct = int(float(pct))
            except (TypeError, ValueError):
                pct = 0
            status = slot.get('status', '')
            status_text = str(status or '').strip().lower()
            is_stalled = status_text in {'stalled', 'failed'}
            is_moving = _sab_is_moving_status(status)
            is_repairing = _sab_is_repairing_status(status)
            is_unpacking = _sab_is_unpacking_status(status)

            # Compute the slot's own reported transfer speed before
            # deciding is_waiting. SAB's queue array position alone is
            # not a fully reliable signal for "actively receiving bytes
            # right now" -- a brief article/par2 pre-check can leave a
            # not-yet-active slot with partial percentage even though
            # it's still waiting its turn, so the head slot must also
            # show real throughput, not just occupy position 0.
            speed_bps: int | None = None
            speed_sources: list[tuple[object, str]] = []
            if slot.get('mbps') is not None:
                speed_sources.append((slot.get('mbps'), 'mbps'))
            if slot.get('kbpersec') is not None:
                speed_sources.append((slot.get('kbpersec'), 'kbps'))
            if slot_index == 0 and queue_info.get('mbps') is not None:
                speed_sources.append((queue_info.get('mbps'), 'mbps'))
            if slot_index == 0 and queue_info.get('kbpersec') is not None:
                speed_sources.append((queue_info.get('kbpersec'), 'kbps'))

            for raw_value, unit_hint in speed_sources:
                speed_text = str(raw_value).strip().lower().replace(',', '.')
                try:
                    if speed_text.endswith('mb/s'):
                        speed_bps = int(float(speed_text.replace('mb/s', '').strip()) * 1024 * 1024)
                    elif speed_text.endswith('kb/s'):
                        speed_bps = int(float(speed_text.replace('kb/s', '').strip()) * 1024)
                    elif unit_hint == 'mbps':
                        speed_bps = int(float(speed_text) * 1024 * 1024)
                    else:
                        speed_bps = int(float(speed_text) * 1024)
                except ValueError:
                    speed_bps = None
                if speed_bps is not None:
                    break

            # A queue-wide pause freezes every slot except ones actively
            # post-processing (moving) or already errored (stalled/
            # failed) -- SAB keeps those running even while the download
            # queue itself is paused.
            is_queue_wide_paused = queue_paused and not is_moving and not is_repairing and not is_unpacking and not is_stalled
            has_active_speed = bool(speed_bps)
            # A slot already reporting its own "Stalled"/"Failed" status
            # text is a stronger, more specific signal than the lack of
            # throughput below -- treating it as merely "waiting its turn"
            # would park the stall/retry timeout clock forever, so a
            # stalled/failed slot must never be reclassified as waiting.
            is_waiting = (
                is_queue_wide_paused
                or _sab_is_waiting_status(status)
                or (slot_index > 0 and not is_repairing and not is_unpacking)
                or (slot_index == 0 and not is_moving and not is_repairing and not is_unpacking and not is_stalled and not has_active_speed)
            )
            # Normalize the reported status so downstream consumers see
            # "Paused" even when SAB left this slot's own status text
            # unchanged (e.g. still "Downloading") while the queue is
            # globally paused.
            effective_status = 'Paused' if is_queue_wide_paused else status
            eta_seconds = None if is_waiting else _parse_sab_eta_seconds(slot.get('timeleft'))
            if eta_seconds is None and not is_waiting and slot_index == 0:
                eta_seconds = _parse_sab_eta_seconds(queue_info.get('timeleft'))
            if is_waiting:
                speed_bps = 0
            return {
                'name': slot.get('filename') or slot.get('name') or '',
                'nzo_id': target_nzo_id,
                'progress_percent': pct,
                'eta_seconds': eta_seconds,
                'download_speed_bps': speed_bps,
                'client_queue_position': slot_index,
                'is_complete': False,
                'is_moving': is_moving,
                'is_repairing': is_repairing,
                'is_unpacking': is_unpacking,
                'is_waiting': is_waiting,
                'is_stalled': is_stalled,
                # Unlike a transient stall, SAB reporting "Failed" text
                # already in the live queue means nothing further will
                # happen without a retry -- mirrors the history branch and
                # qBittorrent's error/missingFiles handling below so this
                # in-queue case also gets the immediate-retry treatment
                # instead of waiting out the generic download timeout.
                'is_failed': status_text == 'failed',
                'sab_status': effective_status,
                'save_path': None,
                'not_found': False,
            }

    if history_data is not None:
        if not isinstance(history_data, dict) or not isinstance(history_data.get('history'), dict):
            return {'status_unavailable': True}
        for slot in history_data['history'].get('slots', []):
            if str(slot.get('nzo_id') or '').strip() == target_nzo_id:
                status = slot.get('status', '')
                is_complete = status == 'Completed'
                is_moving = _sab_is_moving_status(status) and not is_complete
                is_repairing = _sab_is_repairing_status(status) and not is_complete
                is_unpacking = _sab_is_unpacking_status(status) and not is_complete
                is_waiting = _sab_is_waiting_status(status) and not is_complete
                save_path = slot.get('storage') if is_complete else None
                return {
                    'name': slot.get('name') or slot.get('filename') or '',
                    'nzo_id': target_nzo_id,
                    'progress_percent': 100 if is_complete else 0,
                    'eta_seconds': 0 if is_complete else None,
                    'download_speed_bps': 0 if is_complete else None,
                    'client_queue_position': None,
                    'is_complete': is_complete,
                    'is_moving': is_moving,
                    'is_repairing': is_repairing,
                    'is_unpacking': is_unpacking,
                    'is_waiting': is_waiting,
                    'is_stalled': status == 'Failed',
                    # A history entry means SAB has already given up on this
                    # NZO -- unlike an in-queue "Stalled" slot, nothing further
                    # will happen without a retry, so this is a terminal
                    # failure rather than a transient stall.
                    'is_failed': status == 'Failed',
                    'sab_status': status,
                    'save_path': save_path,
                    'not_found': False,
                }

    return {
        'progress_percent': 0,
        'eta_seconds': None,
        'download_speed_bps': None,
        'client_queue_position': None,
        'is_complete': False,
        'is_moving': False,
        'is_repairing': False,
        'is_unpacking': False,
        'is_waiting': False,
        'is_stalled': False,
        'is_failed': False,
        'sab_status': None,
        'save_path': None,
        'not_found': True,
    }


def get_sab_status(s: SabnzbdSettings, nzo_id: str) -> dict:
    """Returns progress, eta, speed, completion, and save_path for an NZO."""
    try:
        # Check active queue first
        queue_data = _sab_api(s, mode='queue')
        result = _sab_status_from_snapshot(nzo_id, queue_data, None)
        if not result.get('not_found'):
            return result

        # Not in the queue -- check history for a completed/failed entry.
        history_data = _sab_api(s, mode='history', limit=100)
        # None is the internal queue-only sentinel, never a successful
        # history response from the client.
        if history_data is None:
            return {'status_unavailable': True}
        return _sab_status_from_snapshot(nzo_id, queue_data, history_data)
    except Exception as exc:
        logger.warning('SABnzbd status check failed for %s: %s', nzo_id, exc)
        return {
            'progress_percent': 0,
            'eta_seconds': None,
            'download_speed_bps': None,
            'client_queue_position': None,
            'is_complete': False,
            'is_moving': False,
            'is_waiting': False,
            'is_stalled': False,
            'is_failed': False,
            'sab_status': None,
            'save_path': None,
            'not_found': False,
            'status_unavailable': True,
        }


def get_sab_queue_and_history_snapshot(s: SabnzbdSettings) -> tuple[dict, dict] | tuple[None, None]:
    """Fetch SAB's queue and history once, for reuse across many status checks.

    Checking N tracked SAB jobs by calling get_sab_status() N times means N
    separate full-queue (and sometimes full-history) fetches per monitor tick
    -- with a large backlog that's 100+ redundant HTTP requests per second
    against SABnzbd's API. Callers that need to check many NZOs in one pass
    should fetch this once and pass it to get_sab_status_from_snapshot() for
    each job instead.

    Returns (None, None) if the fetch fails, so callers can fall back to the
    per-job get_sab_status() path (which has its own error handling) instead
    of silently treating a fetch failure as "not found in SAB".
    """
    try:
        queue_data = _sab_api(s, mode='queue')
        history_data = _sab_api(s, mode='history', limit=100)
        return queue_data, history_data
    except Exception as exc:
        logger.warning('SABnzbd queue/history snapshot fetch failed: %s', exc)
        return None, None


def get_sab_status_from_snapshot(nzo_id: str, queue_data: dict, history_data: dict) -> dict:
    """Same result as get_sab_status(), computed from an already-fetched snapshot.

    Pair with get_sab_queue_and_history_snapshot() to check many NZOs against
    a single fetch instead of one fetch per NZO.
    """
    return _sab_status_from_snapshot(nzo_id, queue_data, history_data)


def get_sab_queue_items(s: SabnzbdSettings) -> list[dict]:
    """Return active SAB queue entries with normalized ids/names/progress."""
    try:
        queue_data = _sab_api(s, mode='queue')
    except Exception as exc:
        logger.warning('SABnzbd queue fetch failed: %s', exc)
        return []

    slots = queue_data.get('queue', {}).get('slots', [])
    items: list[dict] = []
    for index, slot in enumerate(slots):
        nzo_id = str(slot.get('nzo_id') or '').strip()
        name = str(slot.get('filename') or slot.get('name') or slot.get('nzb_name') or '').strip()
        if not nzo_id or not name:
            continue
        try:
            percentage = float(slot.get('percentage') or 0)
        except (TypeError, ValueError):
            percentage = 0.0
        items.append({
            'nzo_id': nzo_id,
            'name': name,
            'percentage': max(0.0, min(100.0, percentage)),
            'status': str(slot.get('status') or '').strip(),
            'category': str(slot.get('cat') or slot.get('category') or '').strip(),
            'index': index,
        })
    return items


def list_sab_nzo_ids(s: SabnzbdSettings) -> set[str] | None:
    """Return every NZO id in SABnzbd's queue and history, or None when unreadable."""
    # An answer without a queue or history section (an error payload such as
    # {"status": false}) is unreadable, not an empty SABnzbd.
    try:
        queue_data = _sab_api(s, mode='queue')
        history_data = _sab_api(s, mode='history', limit=500)
        queue_slots = queue_data['queue'].get('slots') or []
        history_slots = history_data['history'].get('slots') or []
    except Exception as exc:
        logger.warning('SABnzbd id listing failed: %s', type(exc).__name__)
        return None
    ids: set[str] = set()
    for slot in [*queue_slots, *history_slots]:
        if not isinstance(slot, dict):
            continue
        nzo_id = str(slot.get('nzo_id') or '').strip()
        if nzo_id:
            ids.add(nzo_id)
    return ids


def get_sab_item_category(s: SabnzbdSettings, nzo_id: str) -> str | None:
    """Return the category of a SABnzbd queue/history item, or None when unknown."""
    target = str(nzo_id or '').strip()
    if not target:
        return None
    try:
        queue_data = _sab_api(s, mode='queue')
        for slot in (queue_data.get('queue', {}).get('slots', []) or []):
            if str(slot.get('nzo_id') or '').strip() == target:
                return str(slot.get('cat') or slot.get('category') or '').strip()
        history_data = _sab_api(s, mode='history', limit=500)
        for slot in (history_data.get('history', {}).get('slots', []) or []):
            if str(slot.get('nzo_id') or '').strip() == target:
                return str(slot.get('category') or slot.get('cat') or '').strip()
    except Exception as exc:
        logger.warning('SABnzbd category lookup failed for %s: %s', nzo_id, exc)
    return None


def get_sab_item_name(s: SabnzbdSettings, nzo_id: str) -> str | None:
    """Return the name of a SABnzbd queue/history item, or None when unknown."""
    target = str(nzo_id or '').strip()
    if not target:
        return None
    try:
        queue_data = _sab_api(s, mode='queue')
        for slot in (queue_data.get('queue', {}).get('slots', []) or []):
            if str(slot.get('nzo_id') or '').strip() == target:
                return str(slot.get('filename') or slot.get('name') or '').strip() or None
        history_data = _sab_api(s, mode='history', limit=500)
        for slot in (history_data.get('history', {}).get('slots', []) or []):
            if str(slot.get('nzo_id') or '').strip() == target:
                return str(slot.get('name') or slot.get('filename') or '').strip() or None
    except Exception as exc:
        logger.warning('SABnzbd name lookup failed for %s: %s', nzo_id, exc)
    return None


def get_sab_categories(s: SabnzbdSettings) -> list[str] | None:
    """Return SABnzbd's configured category names, or None when unreadable."""
    try:
        payload = _sab_api(s, mode='get_cats')
    except Exception as exc:
        logger.warning('SABnzbd category list failed: %s', exc)
        return None
    categories = payload.get('categories') if isinstance(payload, dict) else None
    if not isinstance(categories, list):
        return None
    return [str(item).strip() for item in categories if str(item).strip()]


def get_sab_category_folder_names(s: SabnzbdSettings) -> set[str] | None:
    """Return every SABnzbd category name and category folder, lowercased.

    None when they cannot be read. Used to refuse deleting a category folder.
    """
    try:
        payload = _sab_api(s, mode='get_config', section='categories')
        categories = payload['config']['categories']
    except Exception as exc:
        logger.warning('SABnzbd category folder lookup failed: %s', exc)
        return None
    if not isinstance(categories, list):
        return None
    names: set[str] = set()
    for entry in categories:
        if not isinstance(entry, dict):
            continue
        for key in ('name', 'dir'):
            text = str(entry.get(key) or '').strip().replace('\\', '/').strip('/').lower()
            if not text or text == '*':
                continue
            names.add(text)
            names.add(text.rsplit('/', 1)[-1])
    return names


def get_sab_completed_dir(s: SabnzbdSettings) -> str | None:
    """Return SABnzbd's completed-downloads folder, or None when unknown."""
    try:
        payload = _sab_api(s, mode='get_config', section='misc', keyword='complete_dir')
    except Exception as exc:
        logger.warning('SABnzbd completed folder lookup failed: %s', exc)
        return None
    try:
        value = payload['config']['misc']['complete_dir']
    except (KeyError, TypeError):
        return None
    text = str(value or '').strip()
    return text or None


def find_sab_nzo_for_release(
    s: SabnzbdSettings, release_name: str, *, source_path: str | None = None,
) -> str | None:
    """Look a release up in SABnzbd by its title.

    Returns the NZO id, '' when SABnzbd was read and does not have it, and
    None when SABnzbd could not be read. "Not there" and "could not look"
    must not be confused: a caller that uploads or searches again on the
    strength of '' would download the release twice.
    """
    # Keep this release-specific: a different encode of the same movie
    # cannot stand in for the release chosen by search.
    def release_words(name: str) -> list[str]:
        return re.findall(r'[^\W_]+', name.casefold().removesuffix('.nzb'))

    words = release_words(release_name)
    if not words:
        return ''
    expected = source_path or f'{release_name}.mkv'
    try:
        for mode, params in (('queue', {}), ('history', {'limit': 200})):
            response = _sab_api(s, mode=mode, **params)
            for slot in response[mode].get('slots') or []:
                field, alternate = ('filename', 'name') if mode == 'queue' else ('name', 'filename')
                name = str(slot.get(field) or slot.get(alternate) or '')
                nzo_id = str(slot.get('nzo_id') or '').strip()
                if not nzo_id or release_words(name) != words:
                    continue
                if match_media(expected, name).verdict is Verdict.MATCH:
                    return nzo_id
    except Exception as exc:
        logger.warning('SABnzbd release lookup failed for %r: %s', release_name, type(exc).__name__)
        return None
    return ''


def list_sab_items(s: SabnzbdSettings) -> list[dict] | None:
    """Return every SABnzbd queue and history job with its names, or None when unreadable.

    Each entry has ``nzo_id``, ``names`` (every name SABnzbd reports for the
    job) and ``category``.
    """
    try:
        queue_data = _sab_api(s, mode='queue')
        history_data = _sab_api(s, mode='history', limit=500)
        queue_slots = queue_data['queue'].get('slots') or []
        history_slots = history_data['history'].get('slots') or []
    except Exception as exc:
        logger.warning('SABnzbd job listing failed: %s', type(exc).__name__)
        return None
    items: list[dict] = []
    for slot in [*queue_slots, *history_slots]:
        if not isinstance(slot, dict):
            continue
        nzo_id = str(slot.get('nzo_id') or '').strip()
        if not nzo_id:
            continue
        names = [
            str(slot.get(key) or '').strip()
            for key in ('filename', 'name', 'nzb_name')
            if str(slot.get(key) or '').strip()
        ]
        items.append({
            'nzo_id': nzo_id,
            'names': names,
            'category': str(slot.get('cat') or slot.get('category') or '').strip(),
        })
    return items


def _sab_upload_filename(name: str) -> str:
    safe = re.sub(r'[\x00-\x1f\x7f<>:"/\\|?*]+', ' ', str(name or '')).strip(' .')
    return f"{safe[:200] or 'release'}.nzb"


def add_sab_nzb(s: SabnzbdSettings, *, nzb: bytes, name: str, category: str) -> tuple[str, str]:
    """Upload an NZB to SABnzbd with Optimizarr's category at normal priority.

    Post-processing (``pp``) is not sent, so the category's own setting
    applies. Returns ``(outcome, nzo_id)`` where outcome is ADD_ACCEPTED (with
    the new job's id), ADD_REJECTED, ADD_NOT_SENT or ADD_UNKNOWN.
    """
    if not nzb:
        return ADD_NOT_SENT, ''
    try:
        url = f'{_sab_base_url(s)}/api'
        # The API key travels in the form body so it cannot end up in a URL.
        data = {
            'mode': 'addfile',
            'output': 'json',
            'apikey': secrets_store.decrypt_secret(s.api_key),
            'nzbname': str(name or '').strip(),
            'cat': category,
            'priority': str(_SAB_NORMAL_PRIORITY),
        }
    except Exception as exc:
        logger.warning('SABnzbd upload could not be prepared: %s', type(exc).__name__)
        return ADD_NOT_SENT, ''
    try:
        resp = httpx.post(
            url,
            data=data,
            files={'name': (_sab_upload_filename(name), nzb, 'application/x-nzb')},
            timeout=_SUBMIT_TIMEOUT,
        )
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        logger.warning('SABnzbd upload was not sent: %s', type(exc).__name__)
        return ADD_NOT_SENT, ''
    except Exception as exc:
        logger.warning('SABnzbd upload got no answer: %s', type(exc).__name__)
        return ADD_UNKNOWN, ''

    if resp.status_code >= 500:
        logger.warning('SABnzbd upload answered HTTP %d', resp.status_code)
        return ADD_UNKNOWN, ''
    try:
        payload = resp.json()
    except Exception:
        payload = None
    if not isinstance(payload, dict):
        if 200 <= resp.status_code < 300:
            logger.warning('SABnzbd upload answer could not be read')
            return ADD_UNKNOWN, ''
        logger.warning('SABnzbd rejected the upload: HTTP %d', resp.status_code)
        return ADD_REJECTED, ''
    nzo_ids = payload.get('nzo_ids')
    nzo_id = ''
    if isinstance(nzo_ids, list):
        nzo_id = next((str(item).strip() for item in nzo_ids if str(item or '').strip()), '')
    if nzo_id and payload.get('status') is not False:
        logger.info('SABnzbd accepted upload as %s', nzo_id)
        return ADD_ACCEPTED, nzo_id
    logger.warning('SABnzbd rejected the upload: %s', str(payload.get('error') or 'no job id returned')[:200])
    return ADD_REJECTED, ''


def get_sab_completed_history_items(s: SabnzbdSettings, limit: int = 500) -> list[dict]:
    """Return completed SAB history entries with normalized fields."""
    try:
        history_data = _sab_api(s, mode='history', limit=max(1, int(limit)))
    except Exception as exc:
        logger.warning('SABnzbd history fetch failed: %s', exc)
        return []

    slots = history_data.get('history', {}).get('slots', [])
    items: list[dict] = []
    for slot in slots:
        if str(slot.get('status') or '').lower() != 'completed':
            continue
        nzo_id = str(slot.get('nzo_id') or '').strip()
        name = str(slot.get('name') or slot.get('filename') or slot.get('nzb_name') or '').strip()
        save_path = str(slot.get('storage') or '').strip()
        if not nzo_id or not name or not save_path:
            continue
        items.append(
            {
                'nzo_id': nzo_id,
                'name': name,
                'save_path': save_path,
                # Ownership marker used by Optimizarr's conservative orphan
                # cleanup. Never infer ownership from a release name/path.
                'category': str(slot.get('category') or slot.get('cat') or '').strip(),
            }
        )
    return items


def set_sab_category(s: SabnzbdSettings, nzo_id: str, category: str = DEFAULT_DOWNLOAD_CATEGORY) -> bool:
    """Assign category on a SABnzbd job. Returns True if a call succeeded."""
    nzo = str(nzo_id or '').strip()
    cat = str(category or '').strip()
    if not nzo or not cat:
        return False

    attempts = (
        {'mode': 'change_cat', 'value': nzo, 'value2': cat},
        {'mode': 'queue', 'name': 'change_cat', 'value': nzo, 'value2': cat},
        {'mode': 'change_opts', 'value': nzo, 'name': 'cat', 'value2': cat},
        {'mode': 'change_opts', 'value': nzo, 'name': 'category', 'value2': cat},
        {'mode': 'queue', 'name': 'change_opts', 'value': nzo, 'cat': cat},
    )
    for params in attempts:
        try:
            payload = _sab_api(s, **params)
            if _sab_call_succeeded(payload):
                logger.info('SABnzbd: set category=%r for NZO %s', cat, nzo)
                return True
        except Exception:
            continue
    logger.warning('SABnzbd: failed setting category=%r for NZO %s', cat, nzo)
    return False


# SABnzbd priority values (see sabnzbd/constants.py): assigning a category
# resets an NZO's priority to that category's configured default unless it is
# pinned back explicitly. If the configured category has a non-Normal
# default (e.g. Force/High, a common setup for automation categories), every
# freshly-categorized job jumps the queue and bumps whatever was already
# downloading -- which looks like SAB abandoning a partial download to start
# another one. Pinning Normal priority right after categorizing prevents that.
_SAB_NORMAL_PRIORITY = 0


def set_sab_priority(s: SabnzbdSettings, nzo_id: str, priority: int = _SAB_NORMAL_PRIORITY) -> bool:
    """Pin an NZO's queue priority so category assignment can't reorder the queue."""
    nzo = str(nzo_id or '').strip()
    if not nzo:
        return False

    attempts = (
        {'mode': 'queue', 'name': 'priority', 'value': nzo, 'value2': priority},
        {'mode': 'change_priority', 'value': nzo, 'value2': priority},
    )
    for params in attempts:
        try:
            payload = _sab_api(s, **params)
            if _sab_call_succeeded(payload):
                logger.info('SABnzbd: set priority=%r for NZO %s', priority, nzo)
                return True
        except Exception:
            continue
    logger.warning('SABnzbd: failed setting priority=%r for NZO %s', priority, nzo)
    return False


def set_sab_queue_position(s: SabnzbdSettings, nzo_id: str, position: int) -> bool:
    """Move an NZO to a queue index. Returns True if SAB accepted the request."""
    nzo = str(nzo_id or '').strip()
    if not nzo:
        return False
    try:
        target_position = max(0, int(position))
    except (TypeError, ValueError):
        return False

    try:
        payload = _sab_api(s, mode='switch', value=nzo, value2=target_position)
        if _sab_call_succeeded(payload) or isinstance(payload.get('result') if isinstance(payload, dict) else None, dict):
            logger.info('SABnzbd: moved NZO %s to queue position %s', nzo, target_position)
            return True
    except Exception as exc:
        logger.warning('SABnzbd: failed moving NZO %s to queue position %s: %s', nzo, target_position, exc)
    return False


def set_sab_category_and_priority(
    s: SabnzbdSettings,
    nzo_id: str,
    *,
    category: str = DEFAULT_DOWNLOAD_CATEGORY,
    priority: int = _SAB_NORMAL_PRIORITY,
) -> bool:
    """Assign category/priority without letting a new SAB job briefly jump the queue."""
    nzo = str(nzo_id or '').strip()
    if not nzo:
        return False

    original_position: int | None = None
    try:
        for item in get_sab_queue_items(s):
            if str(item.get('nzo_id') or '').strip() == nzo:
                original_position = int(item.get('index'))
                break
    except Exception:
        original_position = None

    paused_for_update = set_sab_priority(s, nzo, -2)
    category_ok = set_sab_category(s, nzo, category=category)
    priority_ok = set_sab_priority(s, nzo, priority)

    if original_position is not None and original_position > 0:
        set_sab_queue_position(s, nzo, original_position)

    if not paused_for_update:
        logger.warning('SABnzbd: could not pause NZO %s before category/priority update', nzo)
    return category_ok and priority_ok


def delete_sab_history(s: SabnzbdSettings, nzo_id: str) -> None:
    """Remove a completed download from SABnzbd history (does not delete files)."""
    try:
        _sab_api(s, mode='history', name='delete', del_files=0, value=nzo_id)
        logger.info('SABnzbd: deleted history entry %s', nzo_id)
    except Exception as exc:
        logger.warning('SABnzbd: failed to delete history entry %s: %s', nzo_id, exc)


def remove_sab_job(s: SabnzbdSettings, nzo_id: str, *, delete_files: bool = False) -> bool:
    """Remove an item from the SABnzbd queue and history. Returns True on success."""
    try:
        _sab_api(s, mode='queue', name='delete', value=nzo_id, del_files=1 if delete_files else 0)
        # If the item already moved to history, this call safely no-ops.
        _sab_api(s, mode='history', name='delete', value=nzo_id, del_files=1 if delete_files else 0)
        return True
    except Exception as exc:
        logger.warning('SABnzbd: failed to remove NZO %s: %s', nzo_id, exc)
        return False


def set_sab_job_paused(s: SabnzbdSettings, nzo_id: str, *, paused: bool) -> bool:
    """Pause or resume one job in the SABnzbd queue. Returns True when SABnzbd confirmed it."""
    nzo = str(nzo_id or '').strip()
    name = 'pause' if paused else 'resume'
    try:
        slots = _sab_api(s, mode='queue')['queue'].get('slots') or []
        # The call also takes a list of ids: only go on for exactly one job.
        if not nzo or sum(str(slot.get('nzo_id') or '').strip() == nzo for slot in slots) != 1:
            return False
        payload = _sab_api(s, mode='queue', name=name, value=nzo)
        # Unlike elsewhere, an answer without a status does not confirm anything.
        return isinstance(payload, dict) and 'status' in payload and _sab_call_succeeded(payload)
    except Exception as exc:
        logger.warning('SABnzbd: failed to %s NZO %s: %s', name, nzo, type(exc).__name__)
        return False


def test_sab_connection(s: SabnzbdSettings) -> dict:
    try:
        data = _sab_api(s, mode='version')
        result: dict = {'success': True, 'version': data.get('version', 'unknown')}
    except Exception as exc:
        return {'success': False, 'error': str(exc)}

    # A warning never fails the test, and the category is never created here.
    category = configured_category(s)
    categories = get_sab_categories(s)
    if categories is not None and category.lower() not in {name.lower() for name in categories}:
        result['warning'] = (
            f'SABnzbd has no category named "{category}". Create it in SABnzbd '
            '(Config > Categories), otherwise SABnzbd files new downloads under its Default category.'
        )
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Unified status check (dispatches by client_type string)
# ─────────────────────────────────────────────────────────────────────────────

def get_download_status(client_type: str, qbt: QBittorrentSettings | None, sab: SabnzbdSettings | None, download_hash: str) -> dict:
    """Dispatch status check to the appropriate client based on client_type."""
    if client_type == 'qbittorrent' and qbt is not None:
        return get_qbt_status(qbt, download_hash)
    if client_type == 'sabnzbd' and sab is not None:
        return get_sab_status(sab, download_hash)
    logger.error('get_download_status: unknown client_type=%r or missing settings', client_type)
    return {
        'progress_percent': 0,
        'eta_seconds': None,
        'download_speed_bps': None,
        'client_queue_position': None,
        'is_complete': False,
        'is_moving': False,
        'is_waiting': False,
        'is_stalled': False,
        'qbt_state': None,
        'save_path': None,
        'not_found': False,
        'status_unavailable': True,
    }


# ─────────────────────────────────────────────────────────────────────────────
# File discovery
# ─────────────────────────────────────────────────────────────────────────────

def find_video_in_path(path: str) -> Path | None:
    """
    Given a path (file or directory from the download client's complete folder),
    find the largest video file with a supported extension.
    """
    candidate = Path(path)

    if candidate.is_file():
        if candidate.suffix.lower() in MEDIA_SUFFIXES:
            return candidate
        return None

    if candidate.is_dir():
        matches = []
        for suffix in MEDIA_SUFFIXES:
            matches.extend(candidate.rglob(f'*{suffix}'))
        if matches:
            return max(matches, key=lambda p: p.stat().st_size)

    return None

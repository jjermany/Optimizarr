"""Fetch the .torrent, magnet link or .nzb of a release found through Prowlarr.

Prowlarr is used for search only. The release's ``downloadUrl`` (usually a
Prowlarr proxy link) is fetched here and the result is handed to the download
client by Optimizarr itself.

``downloadUrl`` carries Prowlarr's API key in its query string and a magnet
link may carry a private tracker passkey, so nothing in this module logs,
stores or returns a URL. Errors carry a short reason only.
"""
from __future__ import annotations

import base64
import binascii
import gzip
import hashlib
import io
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx

from app.core import secrets_store

logger = logging.getLogger(__name__)

TORRENT = 'torrent'
MAGNET = 'magnet'
NZB = 'nzb'

MAX_REDIRECTS = 5
MAX_TORRENT_BYTES = 32 * 1024 * 1024
MAX_NZB_BYTES = 128 * 1024 * 1024
_FETCH_TIMEOUT = 30
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_DEFAULT_RETRY_AFTER_SECONDS = 300
_MAX_RETRY_AFTER_SECONDS = 86400
_BENCODE_MAX_DEPTH = 200
_USER_AGENT = 'Optimizarr'


# httpx logs every request URL at INFO level. That is normally switched off
# (see logging_config), but the download link must not be logged even when it
# is not, so the HTTP client's log records are dropped while a fetch runs.
_fetch_in_progress = threading.local()


class _DropLogsDuringFetch(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not getattr(_fetch_in_progress, 'active', False)


_drop_logs_during_fetch = _DropLogsDuringFetch()
for _logger_name in (
    'httpx', 'httpcore', 'httpcore.connection', 'httpcore.http11', 'httpcore.http2', 'httpcore.proxy', 'httpcore.socks',
):
    logging.getLogger(_logger_name).addFilter(_drop_logs_during_fetch)


class FetchError(Exception):
    """The release could not be fetched. ``reason`` is safe to log and show."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class FetchRateLimited(FetchError):
    """HTTP 429: the indexer must not be asked again for ``retry_after_seconds``."""

    def __init__(self, retry_after_seconds: float):
        super().__init__('HTTP 429 (rate limited)')
        self.retry_after_seconds = retry_after_seconds


@dataclass(frozen=True)
class FetchedRelease:
    kind: str                       # TORRENT, MAGNET or NZB
    content: bytes | None = None    # the .torrent or .nzb file
    magnet: str | None = field(default=None, repr=False)
    # Every id qBittorrent may list the torrent under (v1, v2, truncated v2).
    hashes: frozenset[str] = frozenset()


# ─────────────────────────────────────────────────────────────────────────────
# Torrent files
# ─────────────────────────────────────────────────────────────────────────────

def _bdecode(data: bytes, index: int, depth: int = 0) -> tuple[object, int]:
    if depth > _BENCODE_MAX_DEPTH:
        raise ValueError('nested too deeply')
    if index >= len(data):
        raise ValueError('truncated')
    lead = data[index:index + 1]
    if lead == b'i':
        end = data.index(b'e', index)
        text = data[index + 1:end]
        if not re.fullmatch(rb'-?\d+', text):
            raise ValueError('bad integer')
        return int(text), end + 1
    if lead == b'l':
        index += 1
        items = []
        while data[index:index + 1] != b'e':
            item, index = _bdecode(data, index, depth + 1)
            items.append(item)
        return items, index + 1
    if lead == b'd':
        index += 1
        mapping: dict[bytes, object] = {}
        while data[index:index + 1] != b'e':
            key, index = _bdecode(data, index, depth + 1)
            if not isinstance(key, bytes):
                raise ValueError('dictionary key is not a string')
            mapping[key], index = _bdecode(data, index, depth + 1)
        return mapping, index + 1
    if lead.isdigit():
        colon = data.index(b':', index)
        length_text = data[index:colon]
        if not length_text.isdigit():
            raise ValueError('bad string length')
        start = colon + 1
        end = start + int(length_text)
        if end > len(data):
            raise ValueError('truncated string')
        return data[start:end], end
    raise ValueError('not bencoded')


def torrent_file_hashes(data: bytes) -> frozenset[str]:
    """Validate a .torrent file and return the ids qBittorrent may list it under.

    A v1 torrent is listed under its SHA-1 info-hash; a v2-only torrent and a
    hybrid under the truncated SHA-256 info-hash. A hybrid's SHA-1 is included
    as well: qBittorrent reports it as ``infohash_v1``, and versions differ in
    which one they list it under. The full SHA-256 is included because
    qBittorrent reports it as ``infohash_v2``.
    Raises ValueError when the data is not a torrent with an info dictionary.
    """
    if not data or data[:1] != b'd':
        raise ValueError('not a bencoded dictionary')
    index = 1
    info_span: tuple[int, int] | None = None
    info: object = None
    try:
        while data[index:index + 1] != b'e':
            key, index = _bdecode(data, index, 1)
            if not isinstance(key, bytes):
                raise ValueError('dictionary key is not a string')
            start = index
            value, index = _bdecode(data, index, 1)
            if key == b'info':
                info_span = (start, index)
                info = value
        if index >= len(data):
            raise ValueError('truncated')
    except (IndexError, RecursionError) as exc:
        raise ValueError('truncated or malformed') from exc
    if data[index + 1:].strip():
        raise ValueError('data after the end of the torrent')
    if info_span is None or not isinstance(info, dict) or not info:
        raise ValueError('no info dictionary')

    raw_info = data[info_span[0]:info_span[1]]
    is_v2 = info.get(b'meta version') == 2
    has_v1 = b'pieces' in info or not is_v2
    hashes: set[str] = set()
    if has_v1:
        hashes.add(hashlib.sha1(raw_info).hexdigest())  # noqa: S324 - BitTorrent v1 info-hash
    if is_v2:
        v2 = hashlib.sha256(raw_info).hexdigest()
        hashes.add(v2)
        hashes.add(v2[:40])
    return frozenset(hashes)


# ─────────────────────────────────────────────────────────────────────────────
# Magnet links
# ─────────────────────────────────────────────────────────────────────────────

def is_magnet(value: object) -> bool:
    return str(value or '').strip().lower().startswith('magnet:')


def magnet_hashes(magnet: str) -> frozenset[str]:
    """Return the ids qBittorrent may list a magnet link's torrent under.

    Raises ValueError when the link names no usable info-hash.
    """
    query = urlsplit(str(magnet or '').strip()).query
    hashes: set[str] = set()
    for xt in parse_qs(query).get('xt', []):
        value = xt.strip()
        lowered = value.lower()
        if lowered.startswith('urn:btih:'):
            raw = value[len('urn:btih:'):]
            if re.fullmatch(r'[0-9a-fA-F]{40}', raw):
                hashes.add(raw.lower())
            elif re.fullmatch(r'[A-Za-z2-7]{32}', raw):
                try:
                    hashes.add(base64.b32decode(raw.upper()).hex())
                except (binascii.Error, ValueError):
                    continue
        elif lowered.startswith('urn:btmh:1220'):
            raw = lowered[len('urn:btmh:1220'):]
            if re.fullmatch(r'[0-9a-f]{64}', raw):
                hashes.add(raw)
                hashes.add(raw[:40])
    if not hashes:
        raise ValueError('magnet link without an info-hash')
    return frozenset(hashes)


# ─────────────────────────────────────────────────────────────────────────────
# NZB files
# ─────────────────────────────────────────────────────────────────────────────

def validate_nzb(data: bytes) -> bytes:
    """Return the NZB document (gunzipped when needed) or raise ValueError."""
    if data[:2] == b'\x1f\x8b':
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as handle:
                data = handle.read(MAX_NZB_BYTES + 1)
        except (OSError, EOFError) as exc:
            raise ValueError('unreadable gzip data') from exc
        if len(data) > MAX_NZB_BYTES:
            raise ValueError('file is too large')
    head = data[:4096].lower()
    if b'<html' in head or b'<!doctype html' in head:
        raise ValueError('an HTML page, not an NZB')
    if not re.search(rb'<nzb[\s>]', data, re.IGNORECASE):
        raise ValueError('not an NZB document')
    if not re.search(rb'<file[\s>]', data, re.IGNORECASE) or not re.search(rb'<segment[\s>]', data, re.IGNORECASE):
        raise ValueError('NZB lists no files')
    return data


# ─────────────────────────────────────────────────────────────────────────────
# Fetching
# ─────────────────────────────────────────────────────────────────────────────

def _origin(url: str) -> tuple[str, str, int] | None:
    try:
        parts = urlsplit(url)
        scheme = (parts.scheme or '').lower()
        host = (parts.hostname or '').lower()
        port = parts.port or {'http': 80, 'https': 443}.get(scheme, 0)
    except ValueError:
        return None
    if scheme not in {'http', 'https'} or not host:
        return None
    return scheme, host, port


def parse_retry_after(value: object, *, now: float | None = None) -> float:
    """Seconds to wait for a Retry-After header (delay or HTTP date)."""
    text = str(value or '').strip()
    seconds: float | None = None
    if text:
        try:
            seconds = float(text)
        except ValueError:
            try:
                when = parsedate_to_datetime(text)
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                current = now if now is not None else time.time()
                seconds = when.timestamp() - current
            except (TypeError, ValueError):
                seconds = None
    if seconds is None or seconds != seconds:  # missing, unparsable or NaN
        seconds = _DEFAULT_RETRY_AFTER_SECONDS
    return float(max(1.0, min(_MAX_RETRY_AFTER_SECONDS, seconds)))


def _read_limited(response: httpx.Response, limit: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_bytes():
        total += len(chunk)
        if total > limit:
            raise FetchError('file is too large')
        chunks.append(chunk)
    return b''.join(chunks)


def _magnet_result(magnet: str) -> FetchedRelease:
    try:
        hashes = magnet_hashes(magnet)
    except ValueError as exc:
        raise FetchError(str(exc)) from None
    return FetchedRelease(kind=MAGNET, magnet=magnet.strip(), hashes=hashes)


def _fetch_one(client: httpx.Client, url: str, *, prowlarr_origin, api_key: str, protocol: str) -> FetchedRelease:
    limit = MAX_TORRENT_BYTES if protocol == 'torrent' else MAX_NZB_BYTES
    for _hop in range(MAX_REDIRECTS + 1):
        if is_magnet(url):
            if protocol != 'torrent':
                raise FetchError('a magnet link instead of an NZB')
            return _magnet_result(url)
        origin = _origin(url)
        if origin is None:
            raise FetchError('unsupported link')
        headers = {'User-Agent': _USER_AGENT}
        # Prowlarr's API key goes to Prowlarr only, never to a redirect target.
        if api_key and origin == prowlarr_origin:
            headers['X-Api-Key'] = api_key
        try:
            with client.stream('GET', url, headers=headers) as response:
                status = response.status_code
                if status in _REDIRECT_STATUSES:
                    location = str(response.headers.get('location') or '').strip()
                    if not location:
                        raise FetchError(f'HTTP {status} redirect without a target')
                    url = location if is_magnet(location) else urljoin(url, location)
                    continue
                if status == 429:
                    raise FetchRateLimited(parse_retry_after(response.headers.get('retry-after')))
                if status != 200:
                    raise FetchError(f'HTTP {status}')
                data = _read_limited(response, limit)
        except FetchError:
            raise
        except httpx.TimeoutException:
            raise FetchError('timed out') from None
        except httpx.HTTPError as exc:
            # str(exc) can contain the URL, and with it the API key.
            raise FetchError(f'connection failed ({type(exc).__name__})') from None
        except Exception as exc:  # noqa: BLE001 - never let a URL escape in a traceback
            raise FetchError(f'failed ({type(exc).__name__})') from None

        if protocol == 'torrent':
            if is_magnet(data[:64].decode('latin-1')):
                return _magnet_result(data.decode('utf-8', errors='replace'))
            try:
                hashes = torrent_file_hashes(data)
            except ValueError as exc:
                raise FetchError(f'not a torrent file ({exc})') from None
            return FetchedRelease(kind=TORRENT, content=data, hashes=hashes)
        try:
            return FetchedRelease(kind=NZB, content=validate_nzb(data))
        except ValueError as exc:
            raise FetchError(f'not an NZB file ({exc})') from None
    raise FetchError('too many redirects')


def fetch_release(settings: object, release: dict, *, protocol: str) -> FetchedRelease:
    """Fetch a release's torrent/magnet/NZB.

    Tries ``downloadUrl`` first and falls back to ``magnetUrl``. Relative links
    are resolved against the Prowlarr host. Redirects are followed by hand, at
    most MAX_REDIRECTS times; a redirect to a magnet link is a normal result.
    Raises FetchRateLimited on HTTP 429 and FetchError for everything else.
    """
    protocol = 'torrent' if str(protocol or '').strip().lower() == 'torrent' else 'usenet'
    host = str(getattr(settings, 'host', '') or '').strip().rstrip('/')
    prowlarr_origin = _origin(host) if host else None
    try:
        api_key = secrets_store.decrypt_secret(getattr(settings, 'api_key', '') or '')
    except Exception:  # noqa: BLE001
        api_key = ''

    candidates: list[str] = []
    for key in ('downloadUrl', 'magnetUrl'):
        value = str((release or {}).get(key) or '').strip()
        if not value or value in candidates:
            continue
        if key == 'magnetUrl' and protocol != 'torrent':
            continue
        candidates.append(value)
    if not candidates:
        raise FetchError('release has no download link')

    last_error: FetchError | None = None
    _fetch_in_progress.active = True
    try:
        with httpx.Client(follow_redirects=False, timeout=_FETCH_TIMEOUT) as client:
            for candidate in candidates:
                url = candidate
                if not is_magnet(url) and host:
                    url = urljoin(host + '/', url)
                try:
                    return _fetch_one(
                        client, url, prowlarr_origin=prowlarr_origin, api_key=api_key, protocol=protocol,
                    )
                except FetchRateLimited:
                    raise
                except FetchError as exc:
                    last_error = exc
    except FetchError:
        raise
    except Exception as exc:  # noqa: BLE001 - never let a URL escape in a traceback
        raise FetchError(f'failed ({type(exc).__name__})') from None
    finally:
        _fetch_in_progress.active = False
    raise last_error or FetchError('release has no download link')


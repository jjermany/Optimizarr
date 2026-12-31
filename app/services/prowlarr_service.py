from __future__ import annotations

import logging

import httpx
from sqlalchemy.orm import Session

from app.core import secrets_store
from app.core.security import normalize_http_origin_with_optional_port
from app.models.prowlarr_settings import ProwlarrSettings

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT = 15
# Prowlarr fans a search out to every configured indexer and waits on the
# slowest one before responding. A broad/free-text fallback query can hit far
# more indexers than a precise TmdbId query, so it routinely needs longer than
# the default timeout used for simple, single-purpose Prowlarr endpoints.
_SEARCH_TIMEOUT = 60
_SEARCH_RESULT_LIMIT = 100


def get_or_create_prowlarr_settings(db: Session) -> ProwlarrSettings:
    settings = db.query(ProwlarrSettings).first()
    if settings is None:
        settings = ProwlarrSettings()
        db.add(settings)
        db.commit()
        db.refresh(settings)
    if settings.api_key and not secrets_store.is_encrypted_secret(settings.api_key):
        settings.api_key = secrets_store.encrypt_secret(settings.api_key)
        db.commit()
        db.refresh(settings)
    return settings


def update_settings(db: Session, data: dict) -> ProwlarrSettings:
    settings = get_or_create_prowlarr_settings(db)
    for key, value in data.items():
        if key == 'api_key':
            if secrets_store.is_masked_secret(value):
                continue
            value = secrets_store.encrypt_secret(value or '')
        elif key == 'host' and value is not None:
            value = normalize_http_origin_with_optional_port(value)
        setattr(settings, key, value)
    db.commit()
    db.refresh(settings)
    return settings


def settings_to_payload(settings: ProwlarrSettings) -> dict:
    return {
        'enabled': settings.enabled,
        'host': settings.host,
        'api_key': secrets_store.mask_secret(settings.api_key),
    }


def test_connection(settings: ProwlarrSettings) -> dict:
    """Test connectivity to Prowlarr by fetching the indexer list."""
    try:
        api_key = secrets_store.decrypt_secret(settings.api_key)
        url = f"{settings.host.rstrip('/')}/api/v1/indexer"
        resp = httpx.get(
            url,
            headers={'X-Api-Key': api_key},
            timeout=_DEFAULT_TIMEOUT,
        )
        resp.raise_for_status()
        indexers = resp.json()
        return {'success': True, 'indexer_count': len(indexers)}
    except httpx.HTTPStatusError as exc:
        return {'success': False, 'error': f'HTTP {exc.response.status_code}: {exc.response.text[:200]}'}
    except Exception as exc:
        return {'success': False, 'error': str(exc)}


def search(
    settings: ProwlarrSettings,
    query: str,
    categories: list[int] | None = None,
    search_type: str | None = None,
) -> list[dict] | None:
    """
    Search Prowlarr indexers for a query string.

    Categories: 2000 = Movies, 5000 = TV
    Returns a list of release dicts with keys: guid, indexerId, title, size, seeders, downloadUrl, etc.
    Returns None on a connection/HTTP error so callers can distinguish a
    transient failure from a successful search that returned zero results.
    """
    if categories is None:
        categories = [2000, 5000]

    try:
        api_key = secrets_store.decrypt_secret(settings.api_key)
        url = f"{settings.host.rstrip('/')}/api/v1/search"
        params: dict = {'query': query, 'limit': _SEARCH_RESULT_LIMIT}
        if search_type:
            params['type'] = search_type
        if categories:
            # Prowlarr accepts repeated 'categories' params
            params['categories'] = categories

        resp = httpx.get(
            url,
            params=params,
            headers={'X-Api-Key': api_key},
            timeout=_SEARCH_TIMEOUT,
        )
        resp.raise_for_status()
        return resp.json()
    except httpx.HTTPStatusError as exc:
        logger.warning('Prowlarr search failed HTTP %s: %s', exc.response.status_code, exc.response.text[:200])
        return None
    except Exception as exc:
        logger.warning('Prowlarr search error: %s', exc)
        return None


def get_download_clients(settings: ProwlarrSettings) -> list[dict]:
    """Return configured Prowlarr download clients."""
    try:
        api_key = secrets_store.decrypt_secret(settings.api_key)
        url = f"{settings.host.rstrip('/')}/api/v1/downloadclient"
        resp = httpx.get(
            url,
            headers={'X-Api-Key': api_key},
            timeout=_DEFAULT_TIMEOUT,
        )
        resp.raise_for_status()
        payload = resp.json()
        return payload if isinstance(payload, list) else []
    except Exception as exc:
        logger.warning('Prowlarr download clients query failed: %s', exc)
        return []


def list_indexers(settings: ProwlarrSettings) -> list[dict] | None:
    """Return configured Prowlarr indexers (priority and seed settings), or None when unreadable."""
    try:
        api_key = secrets_store.decrypt_secret(settings.api_key)
        url = f"{settings.host.rstrip('/')}/api/v1/indexer"
        resp = httpx.get(
            url,
            headers={'X-Api-Key': api_key},
            timeout=_DEFAULT_TIMEOUT,
        )
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, list):
            raise ValueError('unexpected indexer payload')
        return [item for item in payload if isinstance(item, dict)]
    except Exception as exc:
        logger.warning('Prowlarr indexer query failed: %s', type(exc).__name__)
        return None


def _seed_number(value: object) -> float | None:
    """A seed setting as a number; None when blank or unusable."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number < 0 or number in (float('inf'),):
        return None
    return number


def indexer_seed_settings(indexer: object, *, season_pack: bool = False) -> dict[str, float | int]:
    """Seed limits configured on a Prowlarr torrent indexer.

    Returns ``ratio_limit`` and/or ``seeding_time_limit`` (minutes), leaving out
    whatever is blank so the download client's global limit applies. A season
    pack uses ``packSeedTime``, falling back to ``seedTime`` when that is blank.
    """
    values: dict[str, object] = {}
    if isinstance(indexer, dict):
        for item in indexer.get('fields') or []:
            if isinstance(item, dict):
                name = str(item.get('name') or '')
                if name.startswith('torrentBaseSettings.'):
                    values[name.split('.', 1)[1]] = item.get('value')
        nested = indexer.get('torrentBaseSettings')
        if isinstance(nested, dict):
            for key, value in nested.items():
                values.setdefault(str(key), value)

    limits: dict[str, float | int] = {}
    ratio = _seed_number(values.get('seedRatio'))
    if ratio is not None:
        limits['ratio_limit'] = ratio
    seed_time = _seed_number(values.get('seedTime'))
    if season_pack:
        pack_time = _seed_number(values.get('packSeedTime'))
        if pack_time is not None:
            seed_time = pack_time
    if seed_time is not None:
        limits['seeding_time_limit'] = int(seed_time)
    return limits

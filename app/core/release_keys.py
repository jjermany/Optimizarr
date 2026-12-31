"""Keys that identify a release without keeping its GUID.

An indexer's GUID is often a link, and that link can carry an API key or a
passkey. Only a SHA-256 of it is ever stored: that is enough to recognize the
same release again, which is all the key is used for.
"""
from __future__ import annotations

import hashlib
import json

GUID_KEY_PREFIX = 'guid-sha256:'
_RAW_GUID_KEY_PREFIX = 'guid:'


def guid_release_key(guid: object) -> str:
    """The key stored for a release with this GUID ('' when there is none)."""
    text = str(guid or '').strip()
    if not text:
        return ''
    return GUID_KEY_PREFIX + hashlib.sha256(text.encode('utf-8', 'surrogatepass')).hexdigest()


def protect_release_key(key: object) -> str:
    """Turn a key from an older version, which held the GUID itself, into the hashed form.

    Any other key is returned as it is, so this can be applied any number of times.
    """
    text = str(key or '').strip()
    if text.startswith(_RAW_GUID_KEY_PREFIX):
        return guid_release_key(text[len(_RAW_GUID_KEY_PREFIX):])
    return text


def protect_release_key_list(raw: object) -> str | None:
    """``protect_release_key`` for a stored JSON list of keys. None when nothing changes."""
    try:
        payload = json.loads(str(raw or ''))
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, list):
        return None
    converted = sorted({protect_release_key(item) for item in payload if str(item or '').strip()})
    if converted == payload:
        return None
    return json.dumps(converted)


def protect_pending_submission(raw: object) -> str | None:
    """``protect_release_key`` for the release key inside a stored submission. None when nothing changes."""
    try:
        payload = json.loads(str(raw or ''))
    except (TypeError, ValueError):
        return None
    release = payload.get('release') if isinstance(payload, dict) else None
    if not isinstance(release, dict):
        return None
    key = release.get('key')
    converted = protect_release_key(key)
    if not key or converted == key:
        return None
    release['key'] = converted
    return json.dumps(payload, sort_keys=True)

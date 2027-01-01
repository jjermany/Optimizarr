"""Stand-ins for fetching a release and handing it to a download client."""
from __future__ import annotations

import hashlib

from app.services import download_client_service, release_fetch_service
from app.services.release_fetch_service import FetchedRelease, FetchError


def bencode(value) -> bytes:
    if isinstance(value, int):
        return b'i%de' % value
    if isinstance(value, bytes):
        return b'%d:%s' % (len(value), value)
    if isinstance(value, str):
        return bencode(value.encode())
    if isinstance(value, list):
        return b'l' + b''.join(bencode(item) for item in value) + b'e'
    if isinstance(value, dict):
        items = sorted((key.encode() if isinstance(key, str) else key, item) for key, item in value.items())
        return b'd' + b''.join(bencode(key) + bencode(item) for key, item in items) + b'e'
    raise TypeError(type(value))


def torrent_file(name: str = 'Example', *, v1: bool = True, v2: bool = False) -> tuple[bytes, dict]:
    """A small .torrent file and its info-hashes: {'v1': sha1, 'v2': sha256}."""
    info: dict = {'name': name, 'piece length': 16384}
    if v1:
        info['pieces'] = b'\x01' * 20
        info['length'] = 1000
    if v2:
        info['meta version'] = 2
        info['file tree'] = {name: {'': {'length': 1000, 'pieces root': b'\x02' * 32}}}
    raw_info = bencode(info)
    data = b'd8:announce15:http://tracker/4:info' + raw_info + b'e'
    hashes = {}
    if v1:
        hashes['v1'] = hashlib.sha1(raw_info).hexdigest()
    if v2:
        hashes['v2'] = hashlib.sha256(raw_info).hexdigest()
    return data, hashes


NZB = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n<nzb xmlns="http://www.newzbin.com/DTD/2003/nzb">'
    b'<file poster="p" date="1" subject="s"><groups><group>a.b</group></groups>'
    b'<segments><segment bytes="1" number="1">id@host</segment></segments></file></nzb>'
)


class SubmitFakes:
    """Fetch and both download clients, in memory.

    ``on_fetch(settings, guid, indexer_id)`` plays the part the indexer and the
    client play together: the ``downloadId`` it returns is the id the client
    gives the new item (a torrent hash or an NZO id); ``None`` is a failed fetch.
    """

    def __init__(self, monkeypatch, on_fetch=None, *, torrent_name: str | None = None):
        self.on_fetch = on_fetch or (lambda *_a, **_k: {'downloadId': 'a' * 40})
        self.torrent_name = torrent_name
        self.fetched: list[dict] = []
        self.qbt_adds: list[dict] = []
        self.sab_adds: list[dict] = []
        self.cleared_tags: list[tuple[str, str | None]] = []
        self.share_limits: list[dict] = []
        self.added_torrents: dict[str, dict] = {}   # one-time tag -> torrent
        self._next_id: dict[str, str] = {}
        monkeypatch.setattr(release_fetch_service, 'fetch_release', self._fetch)
        monkeypatch.setattr(download_client_service, 'add_qbt_torrent', self._add_qbt)
        previous_list = download_client_service.list_qbt_torrents
        def list_with_added(settings):
            existing = previous_list(settings)
            return None if existing is None else [*existing, *self.added_torrents.values()]
        monkeypatch.setattr(download_client_service, 'list_qbt_torrents', list_with_added)
        monkeypatch.setattr(download_client_service, 'clear_qbt_one_time_tag', self._clear_tag)
        monkeypatch.setattr(download_client_service, 'ensure_qbt_share_limits', self._ensure_limits)
        monkeypatch.setattr(download_client_service, 'add_sab_nzb', self._add_sab)

    def _fetch(self, settings, release, *, protocol):
        self.fetched.append(release)
        result = self.on_fetch(settings, release.get('guid'), release.get('indexerId'))
        if result is None:
            raise FetchError('HTTP 404')
        new_id = str(result.get('downloadId') or '')
        if protocol == 'torrent':
            self._next_id['torrent'] = new_id.lower()
            return FetchedRelease(kind=release_fetch_service.TORRENT, content=b'd4:infodee', hashes=frozenset({new_id.lower()}))
        self._next_id['usenet'] = new_id
        return FetchedRelease(kind=release_fetch_service.NZB, content=NZB)

    def _add_qbt(self, _settings, **kwargs):
        self.qbt_adds.append(kwargs)
        torrent_hash = self._next_id.get('torrent', '')
        self.added_torrents[torrent_hash] = {
            'hash': torrent_hash,
            'name': self.torrent_name or 'added by optimizarr',
            'tags': '',
            'category': kwargs['category'],
            'added_on': 1,
            'state': 'downloading',
            'progress': 0.0,
        }
        return download_client_service.ADD_ANSWERED

    def _by_tag(self, _settings, tag):
        torrent = self.added_torrents.get(tag)
        return [torrent] if torrent else []

    def _clear_tag(self, _settings, tag, torrent_hash=None):
        self.cleared_tags.append((tag, torrent_hash))
        return True

    def _ensure_limits(self, _settings, torrent_hash, *, ratio_limit=None, seeding_time_limit=None):
        self.share_limits.append(
            {'hash': torrent_hash, 'ratio_limit': ratio_limit, 'seeding_time_limit': seeding_time_limit},
        )
        return True

    def _add_sab(self, _settings, *, nzb, name, category):
        self.sab_adds.append({'nzb': nzb, 'name': name, 'category': category})
        nzo_id = self._next_id.get('usenet', '')
        if not nzo_id:
            return download_client_service.ADD_REJECTED, ''
        return download_client_service.ADD_ACCEPTED, nzo_id


def patch_submit(monkeypatch, on_fetch=None, **kwargs) -> SubmitFakes:
    return SubmitFakes(monkeypatch, on_fetch, **kwargs)

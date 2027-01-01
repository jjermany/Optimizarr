"""Optimizarr fetches releases itself and hands them to qBittorrent / SABnzbd.

Prowlarr is used for search only. These tests cover the fetch, the add to each
client, the seed limits taken from the indexer, and what happens when an add
times out or Optimizarr restarts in the middle of one.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import logging
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest

from app.api import routes
from app.core.database import SessionLocal
from app.models.download_client_item import DownloadClientItem
from app.models.download_job import DownloadJob, DownloadJobStatus
from app.models.library import Library, LibraryProfile, OutputConflictPolicyEnum
from app.services import download_client_service, download_monitor_service, prowlarr_service, release_fetch_service
from app.services import download_ownership_service as ownership
from app.services.download_monitor_service import _check_download_progress, _do_search, _process_searching_jobs
from app.services.release_fetch_service import FetchedRelease, FetchError, FetchRateLimited
from tests.submit_fakes import NZB, torrent_file

SECRET = 'SECRETAPIKEY123'
_REAL_HTTPX_CLIENT = httpx.Client
_REAL_GET_QBT_WEBAPI_VERSION = getattr(download_client_service, 'get_qbt_webapi_version', None)
PROWLARR = SimpleNamespace(enabled=True, host='http://prowlarr:9696', api_key=SECRET)
HASH_OTHER = 'b' * 40


def _guid_key(guid):
    """What is stored for a release with this GUID: its SHA-256, never the GUID."""
    return 'guid-sha256:' + hashlib.sha256(guid.encode()).hexdigest()


KEY = _guid_key('guid-direct')
KEY_NZB = _guid_key('guid-direct-nzb')
TITLE = 'Direct.Movie.2025.1080p.WEB-DL'
TORRENT_RELEASE = {
    'title': TITLE, 'seeders': 9, 'size': 1000, 'protocol': 'torrent', 'guid': 'guid-direct', 'indexerId': 1,
    'downloadUrl': f'http://prowlarr:9696/1/download?apikey={SECRET}&link=abc&file=direct',
}
USENET_RELEASE = {
    'title': TITLE, 'seeders': 0, 'size': 1000, 'protocol': 'usenet', 'guid': 'guid-direct-nzb', 'indexerId': 2,
    'downloadUrl': f'http://prowlarr:9696/2/download?apikey={SECRET}&link=xyz&file=direct',
}


def _indexer(indexer_id=1, **seed):
    return {
        'id': indexer_id, 'name': f'Idx{indexer_id}', 'priority': 1,
        'fields': [{'name': f'torrentBaseSettings.{key}', 'value': value} for key, value in seed.items()],
    }


def _qbt(**overrides):
    return SimpleNamespace(**{'enabled': True, 'remove_completed': False, 'category': 'optimizarr', **overrides})


def _sab(**overrides):
    return SimpleNamespace(**{
        'enabled': True, 'category': 'optimizarr', 'api_key': 'sabkey', 'host': 'http://sab', 'port': 8080, **overrides,
    })


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    with SessionLocal() as db:
        db.query(DownloadClientItem).delete()
        db.query(DownloadJob).delete()
        db.query(LibraryProfile).delete()
        db.query(Library).delete()
        db.commit()
    monkeypatch.setattr(prowlarr_service, 'get_or_create_prowlarr_settings', lambda _db: SimpleNamespace(enabled=False))
    monkeypatch.setattr(secrets_store_of(download_client_service), 'decrypt_secret', lambda value: value)
    monkeypatch.setattr(download_monitor_service, '_QBT_ADD_CONFIRM_DELAYS', ())
    yield


def secrets_store_of(module):
    return module.secrets_store


def _job(db, *, title=TITLE, **fields):
    library = Library(name='Movies', path='/media', enabled=True)
    db.add(library)
    db.commit()
    db.refresh(library)
    db.add(LibraryProfile(
        library_id=library.id, download_enabled=True, output_conflict_policy=OutputConflictPolicyEnum.overwrite,
    ))
    db.commit()
    dj = DownloadJob(**{
        'library_id': library.id,
        'source_file_path': f"/media/{title.split('.1080p')[0].replace('.', ' ')}.mkv",
        'status': DownloadJobStatus.searching.value,
        **fields,
    })
    db.add(dj)
    db.commit()
    db.refresh(dj)
    return dj


def _prowlarr(monkeypatch, releases, *, indexers='default'):
    searches = []
    monkeypatch.setattr(prowlarr_service, 'search', lambda *_a, **_k: searches.append(True) or [dict(r) for r in releases])
    listing = [_indexer(1), _indexer(2)] if indexers == 'default' else indexers
    monkeypatch.setattr(prowlarr_service, 'list_indexers', lambda *_a, **_k: listing)
    return searches


def _fetch(monkeypatch, result=None):
    """Replace the fetch. ``result`` is a FetchedRelease, an exception, or a callable(release)."""
    calls = []

    def fake(_settings, release, *, protocol):
        calls.append(release)
        outcome = result(release) if callable(result) else result
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(release_fetch_service, 'fetch_release', fake)
    return calls


def _fetched_torrent(name='Direct', **kinds):
    data, hashes = torrent_file(name, **kinds)
    return FetchedRelease(
        kind=release_fetch_service.TORRENT, content=data, hashes=release_fetch_service.torrent_file_hashes(data),
    ), hashes


# ─────────────────────────────────────────────────────────────────────────────
# A qBittorrent that only exists in memory, spoken to over its Web API
# ─────────────────────────────────────────────────────────────────────────────

class _Response:
    def __init__(self, status_code=200, text='', payload=None):
        self.status_code = status_code
        self._payload = payload
        self.text = text if payload is None else json.dumps(payload)

    def json(self):
        if self._payload is None:
            raise ValueError('not JSON')
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            request = httpx.Request('GET', 'http://qbt')
            raise httpx.HTTPStatusError('error', request=request, response=httpx.Response(self.status_code, request=request))


class FakeQbittorrent:
    """qBittorrent's Web API, as far as Optimizarr uses it.

    ``style`` picks how this version answers an add: 'text' ("Ok." / "Fails."),
    '409' (HTTP 409 for a duplicate) or 'json'.
    """

    def __init__(self, monkeypatch, torrents=(), *, style='text', name='Shown.Under.Another.Name'):
        self.torrents: list[dict] = [dict(t) for t in torrents]
        self.known_tags: set[str] = set()
        self.categories: set[str] = set()
        self.style = style
        self.name = name
        self.readable = True
        self.accept = True              # False: the add is turned down (bad torrent)
        self.timeout_on_add = False     # the add is processed but the answer never arrives
        self.hidden_for_lookups = 0     # the new torrent only shows up after this many listings
        self.rival_adds_first = False   # another app adds the same torrent just before us
        self.ignore_tag_filter = False  # old versions return everything for ?tag=
        self.ignore_limits_on_add = False
        self.share_limits_need_action = False   # newer versions refuse setShareLimits without it
        self.add_status = None                  # answer the add with this HTTP status instead
        self.fail_delete = False                # removing a torrent fails
        self.adds: list[dict] = []
        self.changes: list[tuple[str, dict]] = []
        self._hidden: list[dict] = []
        self.webapi_version = '2.11.2'          # None: the version cannot be read
        monkeypatch.setattr(download_client_service, '_qbt_session', self._session)
        monkeypatch.setattr(
            download_client_service, 'get_qbt_webapi_version', _REAL_GET_QBT_WEBAPI_VERSION, raising=False,
        )

    def _session(self, _settings):
        if not self.readable:
            raise httpx.ConnectError('down')
        return self

    @staticmethod
    def _ids(data, files):
        if files:
            hashes = release_fetch_service.torrent_file_hashes(files['torrents'][1])
        else:
            hashes = release_fetch_service.magnet_hashes(data['urls'])
        v2 = next((value for value in hashes if len(value) == 64), '')
        v1 = next((value for value in hashes if len(value) == 40 and value != v2[:40]), '')
        # As qBittorrent does: a torrent with a v2 hash is listed under its shortened form.
        return {'hash': v2[:40] or v1, 'infohash_v1': v1, 'infohash_v2': v2}

    def _render(self, torrent):
        return {**torrent, 'tags': ', '.join(torrent['tags'])}

    def _visible(self):
        if self._hidden:
            if self.hidden_for_lookups <= 0:
                self.torrents.extend(self._hidden)
                self._hidden = []
            else:
                self.hidden_for_lookups -= 1
        return self.torrents

    def tagged(self, tag):
        return [t for t in self.torrents if tag in t['tags']]

    def one_time_tags(self):
        tags = set(self.known_tags)
        for torrent in self.torrents:
            tags.update(torrent['tags'])
        return sorted(tag for tag in tags if download_client_service.is_qbt_one_time_tag(tag))

    def get(self, path, params=None):
        params = params or {}
        if path == '/api/v2/torrents/info':
            torrents = self._visible()
            if 'hashes' in params:
                torrents = [t for t in torrents if t['hash'] == params['hashes']]
            elif 'tag' in params and not self.ignore_tag_filter:
                torrents = [t for t in torrents if params['tag'] in t['tags']]
            return _Response(payload=[self._render(t) for t in torrents])
        if path == '/api/v2/app/version':
            return _Response(text='v4.2.5')
        if path == '/api/v2/app/webapiVersion':
            return _Response(text=self.webapi_version) if self.webapi_version is not None else _Response(500, 'error')
        if path == '/api/v2/torrents/tags':
            tags = set(self.known_tags)
            for torrent in self.torrents:
                tags.update(torrent['tags'])
            return _Response(payload=sorted(tags))
        raise AssertionError(f'unexpected GET {path}')

    def post(self, path, data=None, files=None, timeout=None):
        data = dict(data or {})
        if path == '/api/v2/torrents/createTags':
            self.known_tags.update(list(filter(None, data.get('tags', '').split(','))))
            return _Response(text='')
        if path == '/api/v2/torrents/createCategory':
            if data['category'] in self.categories:
                return _Response(409, 'exists')
            self.categories.add(data['category'])
            return _Response(text='')
        if path == '/api/v2/torrents/add':
            return self._add(data, files)
        self.changes.append((path.rsplit('/', 1)[-1], data))
        hashes = set(str(data.get('hashes') or '').split('|'))
        targets = [t for t in self.torrents if t['hash'] in hashes]
        if path == '/api/v2/torrents/removeTags':
            for torrent in targets:
                torrent['tags'] = [tag for tag in torrent['tags'] if tag not in list(filter(None, data.get('tags', '').split(',')))]
        elif path == '/api/v2/torrents/deleteTags':
            gone = set(list(filter(None, data.get('tags', '').split(','))))
            self.known_tags -= gone
            for torrent in self.torrents:
                torrent['tags'] = [tag for tag in torrent['tags'] if tag not in gone]
        elif path == '/api/v2/torrents/setShareLimits':
            if self.share_limits_need_action and 'shareLimitAction' not in data:
                return _Response(400, 'Bad Request')
            for torrent in targets:
                torrent['ratio_limit'] = float(data['ratioLimit'])
                torrent['seeding_time_limit'] = int(data['seedingTimeLimit'])
        elif path == '/api/v2/torrents/addTags':
            for torrent in targets:
                torrent['tags'] = [*torrent['tags'], *[t for t in list(filter(None, data.get('tags', '').split(','))) if t not in torrent['tags']]]
        elif path == '/api/v2/torrents/delete':
            if self.fail_delete:
                return _Response(500, 'Internal Server Error')
            self.torrents = [t for t in self.torrents if t['hash'] not in hashes]
        elif path == '/api/v2/torrents/setCategory':
            for torrent in targets:
                torrent['category'] = data['category']
        else:
            raise AssertionError(f'unexpected POST {path}')
        return _Response(text='')

    def _add(self, data, files):
        self.adds.append({'data': data, 'files': files})
        ids = self._ids(data, files)
        if self.rival_adds_first:
            self.torrents.append({
                **ids, 'name': TITLE, 'tags': ['radarr'], 'category': 'radarr',
                'added_on': time.time(), 'state': 'downloading', 'progress': 0.0,
                'ratio_limit': -2, 'seeding_time_limit': -2, 'inactive_seeding_time_limit': -2,
            })
        duplicate = any(t['hash'] == ids['hash'] for t in [*self.torrents, *self._hidden])
        created = self.accept and not duplicate
        if created:
            self.known_tags.update(list(filter(None, data.get('tags', '').split(','))))
            torrent = {
                **ids, 'name': self.name, 'tags': list(filter(None, data.get('tags', '').split(','))), 'category': data['category'],
                'added_on': time.time(), 'state': 'downloading', 'progress': 0.0,
                'ratio_limit': -2 if self.ignore_limits_on_add else float(data.get('ratioLimit', -2)),
                'seeding_time_limit': -2 if self.ignore_limits_on_add else int(data.get('seedingTimeLimit', -2)),
                'inactive_seeding_time_limit': -2,
                **({'share_limit_action': 'Stop'} if self.share_limits_need_action else {}),
            }
            (self._hidden if self.hidden_for_lookups else self.torrents).append(torrent)
        if self.timeout_on_add:
            raise httpx.ReadTimeout('timed out')
        if self.add_status:
            return _Response(self.add_status, 'Internal Server Error')
        if self.style == 'json':
            return _Response(payload={'success_count': int(created), 'failure_count': int(not created)})
        if created:
            return _Response(text='Ok.')
        if self.style == '409' and duplicate:
            return _Response(409, 'Conflict')
        return _Response(text='Fails.')


def _poll_search(db, dj, qbt, sab, polls=1):
    """Run the search step as the monitor does: only while the job is still searching."""
    for _poll in range(polls):
        db.refresh(dj)
        if dj.status != DownloadJobStatus.searching.value:
            break
        _do_search(db, dj, PROWLARR, qbt, sab)
    db.refresh(dj)


def _add_fields(fake):
    assert len(fake.adds) == 1
    return fake.adds[0]['data']


def _owned(db, torrent_hash):
    return ownership.get_owned_item(db, 'qbittorrent', torrent_hash)


# ─────────────────────────────────────────────────────────────────────────────
# 1. Fetch
# ─────────────────────────────────────────────────────────────────────────────

def _transport(monkeypatch, handler):
    """Serve the fetch's HTTP requests from ``handler`` and record them."""
    requests = []

    def recording(request):
        requests.append(request)
        return handler(request)

    monkeypatch.setattr(
        release_fetch_service.httpx, 'Client',
        lambda **kwargs: _REAL_HTTPX_CLIENT(transport=httpx.MockTransport(recording), **kwargs),
    )
    monkeypatch.setattr(release_fetch_service.secrets_store, 'decrypt_secret', lambda value: value)
    return requests


def test_fetch_returns_the_torrent_file_and_its_hash(monkeypatch):
    data, hashes = torrent_file()
    requests = _transport(monkeypatch, lambda _r: httpx.Response(200, content=data))

    fetched = release_fetch_service.fetch_release(PROWLARR, TORRENT_RELEASE, protocol='torrent')

    assert fetched.kind == 'torrent' and fetched.content == data
    assert fetched.hashes == {hashes['v1']}
    assert requests[0].headers['x-api-key'] == SECRET  # Prowlarr's own host gets the key


def test_fetch_resolves_a_relative_link_against_the_prowlarr_host(monkeypatch):
    data, _hashes = torrent_file()
    requests = _transport(monkeypatch, lambda _r: httpx.Response(200, content=data))

    release_fetch_service.fetch_release(PROWLARR, {'downloadUrl': '/1/download?link=abc'}, protocol='torrent')

    assert str(requests[0].url) == 'http://prowlarr:9696/1/download?link=abc'


def test_fetch_uses_the_magnet_link_when_there_is_no_download_url(monkeypatch):
    requests = _transport(monkeypatch, lambda _r: pytest.fail('a magnet link needs no request'))
    magnet = f'magnet:?xt=urn:btih:{HASH_OTHER.upper()}&dn=Direct&tr=http://tracker/announce?passkey=PASSKEY'

    fetched = release_fetch_service.fetch_release(PROWLARR, {'magnetUrl': magnet}, protocol='torrent')

    assert fetched.kind == 'magnet' and fetched.magnet == magnet and fetched.hashes == {HASH_OTHER}
    assert requests == []
    assert 'PASSKEY' not in repr(fetched)


def test_fetch_falls_back_to_the_magnet_link_when_the_download_url_fails(monkeypatch):
    _transport(monkeypatch, lambda _r: httpx.Response(404))
    release = {**TORRENT_RELEASE, 'magnetUrl': f'magnet:?xt=urn:btih:{HASH_OTHER}'}

    assert release_fetch_service.fetch_release(PROWLARR, release, protocol='torrent').kind == 'magnet'


def test_fetch_treats_a_redirect_to_a_magnet_link_as_a_normal_result(monkeypatch):
    magnet = f'magnet:?xt=urn:btih:{HASH_OTHER}&dn=Direct'
    requests = _transport(monkeypatch, lambda _r: httpx.Response(302, headers={'Location': magnet}))

    fetched = release_fetch_service.fetch_release(PROWLARR, TORRENT_RELEASE, protocol='torrent')

    assert fetched.kind == 'magnet' and fetched.hashes == {HASH_OTHER}
    assert len(requests) == 1


def test_fetch_accepts_base32_and_v2_magnet_hashes():
    import base64

    base32 = base64.b32encode(bytes.fromhex(HASH_OTHER)).decode()
    assert release_fetch_service.magnet_hashes(f'magnet:?xt=urn:btih:{base32}') == {HASH_OTHER}
    v2 = 'c' * 64
    assert release_fetch_service.magnet_hashes(f'magnet:?xt=urn:btmh:1220{v2}') == {v2, v2[:40]}
    with pytest.raises(ValueError):
        release_fetch_service.magnet_hashes('magnet:?dn=no-hash')


def test_fetch_never_sends_the_prowlarr_api_key_to_another_host(monkeypatch):
    data, _hashes = torrent_file()

    def handler(request):
        if request.url.host == 'prowlarr':
            return httpx.Response(301, headers={'Location': 'https://indexer.example/dl/42.torrent'})
        return httpx.Response(200, content=data)

    requests = _transport(monkeypatch, handler)

    fetched = release_fetch_service.fetch_release(PROWLARR, TORRENT_RELEASE, protocol='torrent')

    assert fetched.kind == 'torrent'
    assert [request.url.host for request in requests] == ['prowlarr', 'indexer.example']
    assert 'x-api-key' in requests[0].headers
    assert 'x-api-key' not in requests[1].headers
    assert SECRET not in str(requests[1].url) and SECRET not in str(dict(requests[1].headers))


@pytest.mark.parametrize('other', ['http://prowlarr:9697/x', 'https://prowlarr:9696/x', 'http://prowlarr.evil.example:9696/x'])
def test_fetch_api_key_header_needs_the_exact_prowlarr_origin(monkeypatch, other):
    data, _hashes = torrent_file()
    requests = _transport(
        monkeypatch,
        lambda request: httpx.Response(200, content=data) if len(requests) > 1
        else httpx.Response(302, headers={'Location': other}),
    )

    release_fetch_service.fetch_release(PROWLARR, TORRENT_RELEASE, protocol='torrent')

    assert 'x-api-key' not in requests[1].headers


def test_fetch_follows_a_limited_number_of_redirects(monkeypatch):
    requests = _transport(monkeypatch, lambda _r: httpx.Response(302, headers={'Location': '/again'}))

    with pytest.raises(FetchError, match='too many redirects'):
        release_fetch_service.fetch_release(PROWLARR, TORRENT_RELEASE, protocol='torrent')

    assert len(requests) == release_fetch_service.MAX_REDIRECTS + 1


@pytest.mark.parametrize('body', [
    b'<!DOCTYPE html><html><body>Please log in</body></html>',
    b'{"error": "Query limit reached"}',
    b'',
    b'd8:announce3:url',                      # truncated
    b'd8:announce15:http://tracker/e',        # bencoded, but no info dictionary
    b'd4:info0:e',                            # info is not a dictionary
])
def test_fetch_rejects_anything_that_is_not_a_torrent(monkeypatch, body):
    _transport(monkeypatch, lambda _r: httpx.Response(200, content=body))

    with pytest.raises(FetchError) as caught:
        release_fetch_service.fetch_release(PROWLARR, TORRENT_RELEASE, protocol='torrent')

    assert not isinstance(caught.value, FetchRateLimited)


def test_fetch_enforces_a_size_limit(monkeypatch):
    monkeypatch.setattr(release_fetch_service, 'MAX_TORRENT_BYTES', 64)
    _transport(monkeypatch, lambda _r: httpx.Response(200, content=b'd' + b'x' * 200))

    with pytest.raises(FetchError, match='too large'):
        release_fetch_service.fetch_release(PROWLARR, TORRENT_RELEASE, protocol='torrent')


def test_fetch_returns_a_real_nzb_and_rejects_an_html_page(monkeypatch):
    _transport(monkeypatch, lambda _r: httpx.Response(200, content=NZB))
    fetched = release_fetch_service.fetch_release(PROWLARR, USENET_RELEASE, protocol='usenet')
    assert fetched.kind == 'nzb' and fetched.content == NZB

    for body in (b'<html><body>Error</body></html>', b'<nzb></nzb>', b'not xml at all'):
        _transport(monkeypatch, lambda _r, body=body: httpx.Response(200, content=body))
        with pytest.raises(FetchError):
            release_fetch_service.fetch_release(PROWLARR, USENET_RELEASE, protocol='usenet')


@pytest.mark.parametrize(('header', 'expected'), [
    ({'Retry-After': '120'}, 120),
    ({}, 300),                                # no header: a default wait
    ({'Retry-After': 'soon'}, 300),
    ({'Retry-After': '999999999'}, 86400),    # capped at a day
])
def test_fetch_429_reports_retry_after(monkeypatch, header, expected):
    _transport(monkeypatch, lambda _r: httpx.Response(429, headers=header))
    release = {**TORRENT_RELEASE, 'magnetUrl': f'magnet:?xt=urn:btih:{HASH_OTHER}'}

    with pytest.raises(FetchRateLimited) as caught:
        release_fetch_service.fetch_release(PROWLARR, release, protocol='torrent')

    assert caught.value.retry_after_seconds == expected


def test_fetch_429_understands_an_http_date():
    now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC).timestamp()
    assert release_fetch_service.parse_retry_after('Thu, 01 Jan 2026 12:10:00 GMT', now=now) == 600


def _secret_failures():
    def connect_error(request):
        raise httpx.ConnectError(f'cannot reach {request.url}', request=request)

    def read_timeout(request):
        raise httpx.ReadTimeout(f'timed out reading {request.url}', request=request)

    yield 'connect error', connect_error
    yield 'timeout', read_timeout
    yield 'http 500', lambda request: httpx.Response(500, text=f'failed for {request.url}')
    yield 'html', lambda request: httpx.Response(200, text=f'<html>{request.url}</html>')
    yield '429', lambda _r: httpx.Response(429, headers={'Retry-After': '60'})
    yield 'redirect loop', lambda request: httpx.Response(302, headers={'Location': str(request.url)})
    yield 'bad redirect', lambda _r: httpx.Response(302, headers={'Location': f'ftp://x/?apikey={SECRET}'})


@pytest.mark.parametrize('handler', [h for _n, h in _secret_failures()], ids=[n for n, _h in _secret_failures()])
def test_fetch_errors_and_logs_never_contain_the_api_key(monkeypatch, caplog, handler):
    _transport(monkeypatch, handler)
    caplog.set_level(logging.DEBUG)

    with pytest.raises(FetchError) as caught:
        release_fetch_service.fetch_release(PROWLARR, TORRENT_RELEASE, protocol='torrent')

    assert SECRET not in str(caught.value) and SECRET not in caught.value.reason
    assert caught.value.__cause__ is None        # no chained exception carrying the URL
    assert SECRET not in caplog.text


@pytest.mark.parametrize('handler', [h for _n, h in _secret_failures()], ids=[n for n, _h in _secret_failures()])
def test_a_failed_fetch_leaves_no_api_key_on_the_job_or_in_the_log(monkeypatch, caplog, handler):
    _transport(monkeypatch, handler)
    caplog.set_level(logging.DEBUG)
    FakeQbittorrent(monkeypatch)
    _prowlarr(monkeypatch, [TORRENT_RELEASE])

    with SessionLocal() as db:
        dj = _job(db)
        _do_search(db, dj, PROWLARR, _qbt(), _sab(enabled=False))
        db.refresh(dj)
        stored = json.dumps({column.name: str(getattr(dj, column.name)) for column in DownloadJob.__table__.columns})

    assert SECRET not in stored
    assert SECRET not in caplog.text


def test_fetch_failure_uses_the_try_the_next_release_path(monkeypatch):
    fake = FakeQbittorrent(monkeypatch)
    _prowlarr(monkeypatch, [TORRENT_RELEASE])
    _fetch(monkeypatch, FetchError('HTTP 404'))

    with SessionLocal() as db:
        dj = _job(db)
        _do_search(db, dj, PROWLARR, _qbt(max_download_retries=3), _sab(enabled=False))
        db.refresh(dj)

        assert fake.adds == []
        assert KEY in json.loads(dj.failed_release_keys)
        assert dj.pending_submission is None
        assert 'Could not fetch the release (HTTP 404)' in dj.error_message


def test_429_blocks_the_indexer_until_retry_after_without_marking_the_release_bad(monkeypatch):
    fake = FakeQbittorrent(monkeypatch)
    other = {**TORRENT_RELEASE, 'guid': 'guid-other-indexer', 'indexerId': 2, 'seeders': 1}
    _prowlarr(monkeypatch, [TORRENT_RELEASE, other])
    fetched, _hashes = _fetched_torrent()
    calls = _fetch(monkeypatch, lambda release: FetchRateLimited(600) if release['indexerId'] == 1 else fetched)

    with SessionLocal() as db:
        dj = _job(db)
        _do_search(db, dj, PROWLARR, _qbt(), _sab(enabled=False))
        db.refresh(dj)

        assert [release['indexerId'] for release in calls] == [1]
        assert dj.status == DownloadJobStatus.searching.value
        assert not dj.failed_release_keys                      # not marked as bad
        assert dj.retry_count == 0
        assert fake.adds == []
        until = download_monitor_service._indexer_fetch_blocked_until[1]
        assert 590 <= until - time.time() <= 600

        # Next poll: indexer 1 is left alone, the other indexer's release is used.
        _do_search(db, dj, PROWLARR, _qbt(), _sab(enabled=False))
        db.refresh(dj)
        assert [release['indexerId'] for release in calls] == [1, 2]
        assert dj.status == DownloadJobStatus.downloading.value and dj.indexer_id == 2


def test_429_with_no_other_indexer_waits_instead_of_falling_back_to_encode(monkeypatch):
    FakeQbittorrent(monkeypatch)
    searches = _prowlarr(monkeypatch, [TORRENT_RELEASE])
    calls = _fetch(monkeypatch, FetchRateLimited(600))
    monkeypatch.setattr(
        download_monitor_service, '_fallback_to_encode', lambda *_a, **_k: pytest.fail('must wait, not encode'),
    )
    monkeypatch.setattr('app.workers.queue.is_queue_paused', lambda: False)
    monkeypatch.setattr(prowlarr_service, 'get_or_create_prowlarr_settings', lambda _db: PROWLARR)
    monkeypatch.setattr(download_client_service, 'get_or_create_qbt_settings', lambda _db: _qbt())
    monkeypatch.setattr(download_client_service, 'get_or_create_sab_settings', lambda _db: _sab(enabled=False))

    with SessionLocal() as db:
        dj = _job(db)
        _process_searching_jobs(db)            # fetch answers 429
        _process_searching_jobs(db)            # searches again: nothing outside the blocked indexer
        searched = len(searches)
        for _poll in range(4):
            _process_searching_jobs(db)        # waiting: no search, no fetch
        db.refresh(dj)

        assert len(calls) == 1 and len(searches) == searched
        assert dj.status == DownloadJobStatus.searching.value
        assert dj.error_message == 'Indexer is rate limited; will retry'
        assert not dj.failed_release_keys

        # Once Retry-After has passed the same release is fetched again.
        download_monitor_service._indexer_fetch_blocked_until[1] = time.time() - 1
        download_monitor_service._search_not_before.clear()
        _process_searching_jobs(db)
        assert len(calls) == 2


# ─────────────────────────────────────────────────────────────────────────────
# 2. qBittorrent
# ─────────────────────────────────────────────────────────────────────────────

def _submit_torrent(monkeypatch, fake, *, fetched=None, qbt=None, indexers='default', polls=1):
    _prowlarr(monkeypatch, [TORRENT_RELEASE], indexers=indexers)
    if fetched is None:
        fetched, _hashes = _fetched_torrent()
    fetch_calls = _fetch(monkeypatch, fetched)
    db = SessionLocal()
    dj = _job(db)
    _poll_search(db, dj, qbt or _qbt(), _sab(enabled=False), polls)
    return db, dj, fetch_calls


def test_add_sends_category_without_tags(monkeypatch):
    fake = FakeQbittorrent(monkeypatch)
    db, dj, _calls = _submit_torrent(monkeypatch, fake, qbt=_qbt(category='opt-movies'))

    fields = _add_fields(fake)
    assert fields['category'] == 'opt-movies'
    assert 'tags' not in fields
    assert 'optimizarr' not in fake.known_tags
    assert 'opt-movies' in fake.categories                     # created because it was missing
    # No save path, Automatic Torrent Management or stopped state is sent.
    assert set(fields) == {'category'}
    assert fake.adds[0]['files']['torrents'][1].startswith(b'd')
    db.close()


def test_added_torrent_is_owned_even_when_its_name_differs_from_the_title(monkeypatch):
    fake = FakeQbittorrent(monkeypatch, name='Completely different name')
    db, dj, _calls = _submit_torrent(monkeypatch, fake, qbt=_qbt(category='opt-movies'))
    _fetched, hashes = _fetched_torrent()

    assert dj.status == DownloadJobStatus.downloading.value
    assert dj.download_hash == hashes['v1'] and dj.client_type == 'qbittorrent'
    assert dj.release_name == TITLE and dj.indexer_id == 1 and dj.indexer_name == 'Idx1'
    assert dj.pending_submission is None
    assert _owned(db, hashes['v1']).category == 'opt-movies'
    # No tags were applied or removed.
    assert fake.torrents[0]['tags'] == []
    assert fake.one_time_tags() == []
    assert fake.changes == []
    db.close()


def test_magnet_link_is_added_and_owned(monkeypatch):
    fake = FakeQbittorrent(monkeypatch)
    magnet = f'magnet:?xt=urn:btih:{HASH_OTHER}&dn=Direct'
    fetched = FetchedRelease(kind='magnet', magnet=magnet, hashes=frozenset({HASH_OTHER}))
    db, dj, _calls = _submit_torrent(monkeypatch, fake, fetched=fetched)

    assert _add_fields(fake)['urls'] == magnet and fake.adds[0]['files'] is None
    assert dj.download_hash == HASH_OTHER and _owned(db, HASH_OTHER) is not None
    assert fake.torrents[0]['category'] == 'optimizarr'
    assert fake.torrents[0]['tags'] == []
    db.close()


@pytest.mark.parametrize("category", ["radarr", "optimizarr"])
def test_hash_already_in_qbittorrent_is_borrowed_and_left_untouched(monkeypatch, category):
    fetched, hashes = _fetched_torrent()
    existing = {
        'hash': hashes['v1'], 'name': TITLE, 'tags': ['radarr'], 'category': category,
        'added_on': 500, 'state': 'downloading', 'progress': 0.4,
    }
    fake = FakeQbittorrent(monkeypatch, [existing])
    db, dj, _calls = _submit_torrent(monkeypatch, fake, fetched=fetched, qbt=_qbt(category='optimizarr'))

    assert fake.adds == [] and fake.changes == []
    assert fake.torrents == [existing]
    assert dj.download_hash == hashes['v1'] and dj.status == DownloadJobStatus.downloading.value
    assert _owned(db, hashes['v1']) is None
    db.close()


@pytest.mark.parametrize('tags', [[], ['optimizarr']])
def test_hash_already_in_qbittorrent_that_we_own_is_reused_not_resubmitted(monkeypatch, tags):
    fetched, hashes = _fetched_torrent()
    with SessionLocal() as db:
        ownership.record_owned_item(db, 'qbittorrent', hashes['v1'], category='optimizarr')
    existing = {
        'hash': hashes['v1'], 'name': TITLE, 'tags': tags, 'category': 'optimizarr',
        'added_on': 500, 'state': 'downloading', 'progress': 0.4,
    }
    fake = FakeQbittorrent(monkeypatch, [existing])
    db, dj, _calls = _submit_torrent(monkeypatch, fake, fetched=fetched)

    assert fake.adds == [] and fake.changes == []
    assert _calls == []  # The recorded hash and exact name suffice even without the legacy tag.
    assert fake.torrents[0]['tags'] == tags
    assert dj.download_hash == hashes['v1'] and _owned(db, hashes['v1']) is not None
    db.close()


@pytest.mark.parametrize('style', ['text', '409', 'json'])
def test_torrent_another_app_adds_first_is_borrowed(monkeypatch, style):
    fake = FakeQbittorrent(monkeypatch, style=style)
    fake.rival_adds_first = True
    db, dj, _calls = _submit_torrent(monkeypatch, fake)
    _fetched, hashes = _fetched_torrent()

    assert len(fake.adds) == 1
    assert dj.download_hash == hashes['v1'] and dj.status == DownloadJobStatus.downloading.value
    assert dj.pending_submission is None
    assert _owned(db, hashes['v1']) is None                    # Radarr's, not ours
    assert fake.torrents[0]['tags'] == ['radarr'] and fake.torrents[0]['category'] == 'radarr'
    assert [name for name, _data in fake.changes] == []        # nothing was changed on it
    db.close()


@pytest.mark.parametrize('style', ['text', '409', 'json'])
def test_every_answer_style_of_an_accepted_add_ends_owned(monkeypatch, style):
    fake = FakeQbittorrent(monkeypatch, style=style)
    db, dj, _calls = _submit_torrent(monkeypatch, fake)
    _fetched, hashes = _fetched_torrent()

    assert dj.download_hash == hashes['v1'] and _owned(db, hashes['v1']) is not None
    db.close()


@pytest.mark.parametrize('style', ['text', '409', 'json'])
def test_every_answer_style_of_a_refused_add_ends_in_the_failure_path(monkeypatch, style):
    fake = FakeQbittorrent(monkeypatch, style=style)
    fake.accept = False
    monkeypatch.setattr(download_monitor_service, '_SUBMIT_SETTLE_ANSWERED_SECONDS', 0)
    db, dj, _calls = _submit_torrent(monkeypatch, fake, qbt=_qbt(max_download_retries=3))

    assert len(fake.adds) == 1
    assert dj.status == DownloadJobStatus.searching.value and dj.download_hash is None
    assert dj.pending_submission is None
    assert KEY in json.loads(dj.failed_release_keys)
    assert db.query(DownloadClientItem).count() == 0
    db.close()


def test_the_answer_is_not_trusted_a_torrent_that_never_appears_is_not_ours(monkeypatch):
    fake = FakeQbittorrent(monkeypatch)
    # qBittorrent says "Ok." but no torrent shows up.
    monkeypatch.setattr(fake, '_add', lambda data, files: fake.adds.append({'data': data, 'files': files}) or _Response(text='Ok.'))
    db, dj, _calls = _submit_torrent(monkeypatch, fake)

    assert dj.status == DownloadJobStatus.searching.value
    assert dj.error_message == 'Waiting for qBittorrent to confirm the download'
    assert json.loads(dj.pending_submission)['state'] == 'answered'
    assert db.query(DownloadClientItem).count() == 0
    db.close()


@pytest.mark.parametrize(('kinds', 'listed_under'), [
    ({'v1': True, 'v2': False}, 'v1'),
    ({'v1': True, 'v2': True}, 'v2-truncated'),   # hybrid: listed under the shortened v2 hash
    ({'v1': False, 'v2': True}, 'v2-truncated'),
])
def test_hash_comes_from_qbittorrent_for_v1_v2_and_hybrid_torrents(monkeypatch, kinds, listed_under):
    fetched, hashes = _fetched_torrent(**kinds)
    expected = hashes['v1'] if listed_under == 'v1' else hashes['v2'][:40]
    fake = FakeQbittorrent(monkeypatch)
    db, dj, _calls = _submit_torrent(monkeypatch, fake, fetched=fetched)

    assert dj.download_hash == expected and _owned(db, expected) is not None
    assert fake.torrents[0]['hash'] == expected
    db.close()


@pytest.mark.parametrize('listed', ['hash', 'infohash_v1', 'infohash_v2'])
def test_hybrid_torrent_already_present_under_any_of_its_ids_is_not_resubmitted(monkeypatch, listed):
    fetched, hashes = _fetched_torrent(v1=True, v2=True)
    existing = {
        'hash': 'd' * 40, 'infohash_v1': '', 'infohash_v2': '', 'name': TITLE, 'tags': [], 'category': 'radarr',
        'added_on': 500, 'state': 'downloading', 'progress': 0.4,
    }
    existing[listed] = hashes['v2'] if listed == 'infohash_v2' else hashes['v1']
    fake = FakeQbittorrent(monkeypatch, [existing])
    db, dj, _calls = _submit_torrent(monkeypatch, fake, fetched=fetched)

    assert fake.adds == []
    assert dj.download_hash == existing['hash']
    assert db.query(DownloadClientItem).count() == 0
    db.close()


def test_torrent_that_takes_a_moment_to_appear_is_still_found(monkeypatch):
    fake = FakeQbittorrent(monkeypatch)
    fake.hidden_for_lookups = 2
    monkeypatch.setattr(download_monitor_service, '_QBT_ADD_CONFIRM_DELAYS', (0.001, 0.001, 0.001))
    db, dj, _calls = _submit_torrent(monkeypatch, fake)
    _fetched, hashes = _fetched_torrent()

    assert len(fake.adds) == 1
    assert dj.download_hash == hashes['v1'] and _owned(db, hashes['v1']) is not None
    db.close()


def test_tag_lookup_never_trusts_a_qbittorrent_that_ignores_the_tag_filter(monkeypatch):
    stranger = {'hash': HASH_OTHER, 'name': 'Someone elses', 'tags': ['sonarr'], 'category': 'tv', 'added_on': 1}
    fake = FakeQbittorrent(monkeypatch, [stranger])
    fake.ignore_tag_filter = True
    tag = download_client_service.new_qbt_one_time_tag()

    assert download_client_service.find_qbt_torrents_by_tag(_qbt(), tag) == []
    fake.readable = False
    assert download_client_service.find_qbt_torrents_by_tag(_qbt(), tag) is None


def test_one_time_tag_helpers_refuse_other_tags(monkeypatch):
    fake = FakeQbittorrent(monkeypatch, [{'hash': HASH_OTHER, 'name': 'x', 'tags': ['optimizarr', 'radarr'], 'category': ''}])

    for tag in ('optimizarr', 'radarr', 'optimizarr-not-a-uuid', ''):
        assert download_client_service.clear_qbt_one_time_tag(_qbt(), tag, HASH_OTHER) is False
    assert fake.changes == []
    assert download_client_service.add_qbt_torrent(
        _qbt(), category='optimizarr', torrent_file=None,
    ) == download_client_service.ADD_NOT_SENT
    assert fake.adds == []


def test_orphaned_one_time_tags_are_cleaned_up(monkeypatch):
    stale_tag = download_client_service.new_qbt_one_time_tag()        # tag removal failed after a finished add
    deleted_job_tag = download_client_service.new_qbt_one_time_tag()  # job deleted while its add was open
    open_tag = download_client_service.new_qbt_one_time_tag()         # an add that is still being settled
    unused_tag = download_client_service.new_qbt_one_time_tag()       # in the tag list, on no torrent
    fresh_tag = download_client_service.new_qbt_one_time_tag()        # on a torrent added a moment ago
    with SessionLocal() as db:
        ownership.record_owned_item(db, 'qbittorrent', 'a' * 40, category='optimizarr')
        dj = _job(db, pending_submission=json.dumps({
            'state': 'unknown', 'client': 'qbittorrent', 'token': open_tag, 'at': time.time(), 'release': {},
        }))
        job_id = dj.id
    fake = FakeQbittorrent(monkeypatch, [
        {'hash': 'a' * 40, 'name': 'recorded', 'tags': ['optimizarr', stale_tag], 'category': 'optimizarr', 'added_on': 1},
        {'hash': 'c' * 40, 'name': 'never recorded', 'tags': ['optimizarr', deleted_job_tag], 'category': 'opt', 'added_on': 1},
        {'hash': 'e' * 40, 'name': 'open', 'tags': ['optimizarr', open_tag], 'category': 'optimizarr', 'added_on': 1},
        {'hash': HASH_OTHER, 'name': 'radarr', 'tags': ['radarr'], 'category': 'radarr', 'added_on': 1},
        # Added moments ago under a tag this Optimizarr has no record of: possibly
        # another Optimizarr's add that is still open. Left alone for now.
        {'hash': 'f' * 40, 'name': 'fresh', 'tags': ['optimizarr', fresh_tag], 'category': 'optimizarr',
         'added_on': time.time()},
    ])
    fake.known_tags.update({unused_tag, 'radarr', 'optimizarr'})

    with SessionLocal() as db:
        assert download_monitor_service._cleanup_orphaned_qbt_one_time_tags(db, _qbt(), force=True) == 3
        # A torrent that still carries one of our one-time tags was added by us.
        assert _owned(db, 'c' * 40).category == 'opt'
        assert _owned(db, HASH_OTHER) is None and _owned(db, 'e' * 40) is None and _owned(db, 'f' * 40) is None
        assert db.get(DownloadJob, job_id).pending_submission is not None

    assert fake.one_time_tags() == sorted([open_tag, fresh_tag])
    assert {'radarr', 'optimizarr'} <= fake.known_tags
    assert next(t for t in fake.torrents if t['hash'] == HASH_OTHER)['tags'] == ['radarr']


# ─────────────────────────────────────────────────────────────────────────────
# 3. Seeding limits
# ─────────────────────────────────────────────────────────────────────────────

def test_indexer_seed_time_is_sent_with_the_add(monkeypatch):
    fake = FakeQbittorrent(monkeypatch)
    db, dj, _calls = _submit_torrent(
        monkeypatch, fake, indexers=[_indexer(1, seedRatio=1.5, seedTime=10080, packSeedTime=20160)],
    )

    fields = _add_fields(fake)
    assert fields['seedingTimeLimit'] == '10080'               # minutes, exactly as Prowlarr has it
    assert fields['ratioLimit'] == '1.5'
    assert fake.torrents[0]['seeding_time_limit'] == 10080 and fake.torrents[0]['ratio_limit'] == 1.5
    assert dj.pending_submission is None
    db.close()


@pytest.mark.parametrize('seed', [{}, {'seedRatio': None, 'seedTime': None}, {'seedRatio': '', 'seedTime': ''}])
def test_blank_indexer_seed_settings_are_not_sent(monkeypatch, seed):
    fake = FakeQbittorrent(monkeypatch)
    db, _dj, _calls = _submit_torrent(monkeypatch, fake, indexers=[_indexer(1, **seed)])

    fields = _add_fields(fake)
    assert 'seedingTimeLimit' not in fields and 'ratioLimit' not in fields   # qBittorrent's global limits apply
    assert not any(name == 'setShareLimits' for name, _data in fake.changes)
    db.close()


def test_only_the_seed_setting_that_is_filled_in_is_sent(monkeypatch):
    fake = FakeQbittorrent(monkeypatch)
    db, _dj, _calls = _submit_torrent(monkeypatch, fake, indexers=[_indexer(1, seedRatio=None, seedTime=4320)])

    fields = _add_fields(fake)
    assert fields['seedingTimeLimit'] == '4320' and 'ratioLimit' not in fields
    db.close()


def test_season_pack_uses_the_pack_seed_time():
    indexer = _indexer(1, seedRatio=2, seedTime=10080, packSeedTime=20160)

    assert prowlarr_service.indexer_seed_settings(indexer) == {'ratio_limit': 2.0, 'seeding_time_limit': 10080}
    assert prowlarr_service.indexer_seed_settings(indexer, season_pack=True) == {
        'ratio_limit': 2.0, 'seeding_time_limit': 20160,
    }
    # A blank pack seed time falls back to the normal seed time, never to nothing.
    assert prowlarr_service.indexer_seed_settings(
        _indexer(1, seedTime=10080, packSeedTime=None), season_pack=True,
    ) == {'seeding_time_limit': 10080}
    assert prowlarr_service.indexer_seed_settings({'id': 1}) == {}

    pack = download_monitor_service._release_is_season_pack
    assert pack('Some.Show.S02.1080p.WEB-DL') and pack('Some Show Season 2 1080p') and pack('Some.Show.Complete.Series.1080p')
    assert not pack('Some.Show.S02E03.1080p.WEB-DL') and not pack('Direct.Movie.2025.1080p.WEB-DL')


def test_season_pack_release_is_added_with_the_pack_seed_time(monkeypatch):
    fake = FakeQbittorrent(monkeypatch)
    fetched, _hashes = _fetched_torrent()
    _fetch(monkeypatch, fetched)
    release = {**TORRENT_RELEASE, 'title': 'Some.Show.S02.1080p.WEB-DL'}
    meta = {'title': release['title'], 'key': KEY, 'indexer_id': 1, 'indexer_name': 'Idx1'}

    with SessionLocal() as db:
        dj = _job(db)
        library = db.get(Library, dj.library_id)
        download_monitor_service._submit_torrent_release(
            db, dj, library, library.profile, PROWLARR, _qbt(), _sab(enabled=False), release, meta,
            indexer=_indexer(1, seedTime=10080, packSeedTime=20160),
        )

    assert _add_fields(fake)['seedingTimeLimit'] == '20160'


@pytest.mark.parametrize('indexers', [None, [], [_indexer(7, seedTime=10080)]])
def test_unreadable_indexer_settings_mean_no_grab_yet(monkeypatch, indexers):
    fake = FakeQbittorrent(monkeypatch)
    db, dj, fetch_calls = _submit_torrent(monkeypatch, fake, indexers=indexers, polls=3)

    assert fetch_calls == [] and fake.adds == []
    assert dj.status == DownloadJobStatus.searching.value
    assert dj.error_message == 'Prowlarr indexer settings unreadable; will retry'
    assert not dj.failed_release_keys and dj.retry_count == 0
    assert download_monitor_service._search_not_before[dj.id] > time.monotonic()
    db.close()


def test_grab_goes_ahead_once_the_indexer_settings_can_be_read_again(monkeypatch):
    fake = FakeQbittorrent(monkeypatch)
    db, dj, _calls = _submit_torrent(monkeypatch, fake, indexers=None)
    monkeypatch.setattr(prowlarr_service, 'list_indexers', lambda *_a, **_k: [_indexer(1, seedTime=10080)])

    _do_search(db, dj, PROWLARR, _qbt(), _sab(enabled=False))
    db.refresh(dj)

    assert _add_fields(fake)['seedingTimeLimit'] == '10080'
    assert dj.status == DownloadJobStatus.downloading.value and dj.error_message is None
    db.close()


def test_seed_limits_are_applied_afterwards_when_qbittorrent_ignored_them_on_add(monkeypatch):
    fake = FakeQbittorrent(monkeypatch)
    fake.ignore_limits_on_add = True       # older qBittorrent versions
    db, dj, _calls = _submit_torrent(monkeypatch, fake, indexers=[_indexer(1, seedTime=10080)])

    assert ('setShareLimits', {
        'hashes': dj.download_hash, 'ratioLimit': '-2', 'seedingTimeLimit': '10080', 'inactiveSeedingTimeLimit': '-2',
    }) in fake.changes
    assert fake.torrents[0]['seeding_time_limit'] == 10080
    assert fake.torrents[0]['ratio_limit'] == -2               # the blank limit stays on the global setting
    assert dj.pending_submission is None
    db.close()


def test_seed_limits_that_could_not_be_confirmed_are_retried_on_later_polls(monkeypatch):
    fake = FakeQbittorrent(monkeypatch, name=TITLE)
    fake.ignore_limits_on_add = True
    confirmations = iter([False, False, True])
    limit_calls = []

    def ensure(_q, torrent_hash, *, ratio_limit=None, seeding_time_limit=None):
        limit_calls.append((torrent_hash, ratio_limit, seeding_time_limit))
        return next(confirmations)

    monkeypatch.setattr(download_client_service, 'ensure_qbt_share_limits', ensure)
    monkeypatch.setattr(download_client_service, 'get_download_status', lambda *_a: {'status_unavailable': True})
    db, dj, _calls = _submit_torrent(monkeypatch, fake, indexers=[_indexer(1, seedRatio=1, seedTime=10080)])

    assert dj.status == DownloadJobStatus.downloading.value
    assert json.loads(dj.pending_submission) == {
        'state': 'limits', 'hash': dj.download_hash, 'limits': {'ratio_limit': 1.0, 'seeding_time_limit': 10080},
    }
    for _poll in range(2):
        download_monitor_service._pending_settle_retry_at.clear()
        _check_download_progress(db, dj, _qbt(), _sab(enabled=False))
        db.refresh(dj)
    assert limit_calls == [(dj.download_hash, 1.0, 10080)] * 3
    assert dj.pending_submission is None
    db.close()


# ─────────────────────────────────────────────────────────────────────────────
# 4. SABnzbd
# ─────────────────────────────────────────────────────────────────────────────

class FakeSabnzbd:
    """SABnzbd's API, as far as Optimizarr uses it. ``mode`` picks what an upload does."""

    def __init__(self, monkeypatch, queue=(), *, mode='accept'):
        self.queue: list[dict] = [dict(slot) for slot in queue]
        self.history: list[dict] = []
        self.mode = mode
        self.readable = True
        self.uploads: list[dict] = []
        self.calls: list[dict] = []
        self.categories: list[str] | None = ['*', 'opt-usenet', 'radarr']   # None: cannot be read
        monkeypatch.setattr(download_client_service, '_sab_api', self._api)
        monkeypatch.setattr(download_client_service.httpx, 'post', self._post)

    def _api(self, _settings, **params):
        if not self.readable:
            raise httpx.ConnectError('down')
        mode = params.get('mode')
        if mode == 'queue' and 'name' not in params:
            return {'queue': {'slots': [dict(slot) for slot in self.queue], 'kbpersec': '0'}}
        if mode == 'history' and 'name' not in params:
            return {'history': {'slots': [dict(slot) for slot in self.history]}}
        if mode == 'get_cats':
            return {'categories': list(self.categories)} if self.categories is not None else {'status': False}
        self.calls.append(params)
        if params.get('name') == 'delete':
            self.queue = [slot for slot in self.queue if slot['nzo_id'] != params.get('value')]
            self.history = [slot for slot in self.history if slot['nzo_id'] != params.get('value')]
        return {'status': True}

    def _post(self, url, data=None, files=None, timeout=None):
        self.uploads.append({'url': url, 'data': dict(data or {}), 'files': files})
        if self.mode == 'down':
            raise httpx.ConnectError('down')
        if self.mode == 'lost':
            raise httpx.ReadTimeout('timed out')
        if self.mode == 'reject':
            return _Response(payload={'status': False, 'nzo_ids': []})
        nzo_id = f'SABnzbd_nzo_new{len(self.uploads)}'
        self.queue.append({
            'nzo_id': nzo_id, 'filename': data['nzbname'], 'cat': data['cat'], 'percentage': '0', 'status': 'Queued',
        })
        if self.mode == 'timeout':
            raise httpx.ReadTimeout('timed out')
        if self.mode == 'error-500':
            return _Response(500, 'Internal Server Error')
        return _Response(payload={'status': True, 'nzo_ids': [nzo_id]})


def _submit_nzb(monkeypatch, fake, *, sab=None, polls=1):
    _prowlarr(monkeypatch, [USENET_RELEASE])
    fetch_calls = _fetch(monkeypatch, FetchedRelease(kind='nzb', content=NZB))
    db = SessionLocal()
    dj = _job(db)
    _poll_search(db, dj, _qbt(enabled=False), sab or _sab(category='opt-usenet'), polls)
    return db, dj, fetch_calls


def test_nzb_is_uploaded_with_the_right_fields(monkeypatch):
    fake = FakeSabnzbd(monkeypatch)
    db, dj, _calls = _submit_nzb(monkeypatch, fake)

    assert len(fake.uploads) == 1
    upload = fake.uploads[0]
    assert upload['data'] == {
        'mode': 'addfile', 'output': 'json', 'apikey': 'sabkey',
        'nzbname': TITLE, 'cat': 'opt-usenet', 'priority': '0',      # normal priority
    }
    assert 'pp' not in upload['data']                                # the category's own setting applies
    assert 'apikey' not in upload['url']
    filename, content, _content_type = upload['files']['name']
    assert filename == f'{TITLE}.nzb' and content == NZB
    # Nothing is changed afterwards: no category, priority or queue position calls.
    assert fake.calls == []
    db.close()


def test_returned_nzo_id_is_recorded_as_ours_at_once(monkeypatch):
    fake = FakeSabnzbd(monkeypatch, [{'nzo_id': 'SABnzbd_nzo_other', 'filename': 'Unrelated', 'cat': 'tv'}])
    db, dj, _calls = _submit_nzb(monkeypatch, fake)

    assert dj.download_hash == 'SABnzbd_nzo_new1' and dj.client_type == 'sabnzbd'
    assert dj.status == DownloadJobStatus.queued.value
    assert dj.release_name == TITLE and dj.indexer_id == 2
    assert dj.pending_submission is None
    assert ownership.get_owned_item(db, 'sabnzbd', 'SABnzbd_nzo_new1').category == 'opt-usenet'
    assert ownership.get_owned_item(db, 'sabnzbd', 'SABnzbd_nzo_other') is None
    db.close()


def test_rejected_upload_uses_the_failure_path(monkeypatch):
    fake = FakeSabnzbd(monkeypatch, mode='reject')
    db, dj, _calls = _submit_nzb(monkeypatch, fake, sab=_sab(max_download_retries=3))

    assert len(fake.uploads) == 1
    assert dj.status == DownloadJobStatus.searching.value and dj.download_hash is None
    assert dj.pending_submission is None
    assert KEY_NZB in json.loads(dj.failed_release_keys)
    assert 'SABnzbd rejected the NZB' in dj.error_message
    assert db.query(DownloadClientItem).count() == 0
    db.close()


def test_upload_that_could_not_be_sent_waits_for_sabnzbd_without_blaming_the_release(monkeypatch):
    fake = FakeSabnzbd(monkeypatch, mode='down')
    db, dj, _calls = _submit_nzb(monkeypatch, fake)

    assert dj.status == DownloadJobStatus.searching.value
    assert dj.error_message == 'SABnzbd unreachable; will retry'
    assert dj.pending_submission is None and not dj.failed_release_keys
    db.close()


# ─────────────────────────────────────────────────────────────────────────────
# 5. Crashes and timeouts: never download twice
# ─────────────────────────────────────────────────────────────────────────────

def test_qbt_timeout_after_the_client_accepted_gives_exactly_one_owned_download(monkeypatch):
    fake = FakeQbittorrent(monkeypatch)
    fake.timeout_on_add = True
    db, dj, fetch_calls = _submit_torrent(monkeypatch, fake, polls=3)
    _fetched, hashes = _fetched_torrent()

    assert len(fake.adds) == 1 and len(fetch_calls) == 1
    assert len(fake.torrents) == 1
    assert dj.status == DownloadJobStatus.downloading.value and dj.download_hash == hashes['v1']
    assert _owned(db, hashes['v1']) is not None and db.query(DownloadClientItem).count() == 1
    assert fake.one_time_tags() == []
    db.close()


def test_qbt_timeout_with_a_late_torrent_is_found_on_a_later_poll_not_resubmitted(monkeypatch):
    fake = FakeQbittorrent(monkeypatch)
    fake.timeout_on_add = True
    fake.hidden_for_lookups = 3                 # not there during the first poll
    searches = _prowlarr(monkeypatch, [TORRENT_RELEASE])
    fetched, hashes = _fetched_torrent()
    fetch_calls = _fetch(monkeypatch, fetched)

    with SessionLocal() as db:
        dj = _job(db)
        _do_search(db, dj, PROWLARR, _qbt(), _sab(enabled=False))
        db.refresh(dj)
        assert dj.status == DownloadJobStatus.searching.value
        assert json.loads(dj.pending_submission)['state'] == 'unknown'
        assert SECRET not in dj.pending_submission

        _poll_search(db, dj, _qbt(), _sab(enabled=False), 3)

        assert len(fake.adds) == 1 and len(fetch_calls) == 1 and len(searches) == 1
        assert dj.status == DownloadJobStatus.downloading.value and dj.download_hash == hashes['v1']
        assert _owned(db, hashes['v1']) is not None


def test_qbt_unreadable_after_a_timeout_waits_and_never_resubmits(monkeypatch):
    fake = FakeQbittorrent(monkeypatch)
    fake.timeout_on_add = True
    fake.hidden_for_lookups = 99
    monkeypatch.setattr(download_monitor_service, '_SUBMIT_SETTLE_UNKNOWN_SECONDS', 0)   # even with no time left
    _prowlarr(monkeypatch, [TORRENT_RELEASE])
    fetched, hashes = _fetched_torrent()
    fetch_calls = _fetch(monkeypatch, fetched)

    with SessionLocal() as db:
        dj = _job(db)
        real_session = fake._session
        calls = {'n': 0}

        def flaky(settings):
            # qBittorrent takes the add and then stops answering.
            calls['n'] += 1
            if fake.adds:
                raise httpx.ConnectError('down')
            return real_session(settings)

        monkeypatch.setattr(download_client_service, '_qbt_session', flaky)
        for _poll in range(4):
            _do_search(db, dj, PROWLARR, _qbt(), _sab(enabled=False))
            download_monitor_service._client_unreadable_until.clear()
        db.refresh(dj)

        assert len(fake.adds) == 1 and len(fetch_calls) == 1
        assert dj.status == DownloadJobStatus.searching.value
        assert dj.error_message == 'qBittorrent unreachable; will retry'
        assert dj.pending_submission is not None and not dj.failed_release_keys

        # qBittorrent is back and has the torrent: it is ours.
        monkeypatch.setattr(download_client_service, '_qbt_session', real_session)
        fake.hidden_for_lookups = 0
        _do_search(db, dj, PROWLARR, _qbt(), _sab(enabled=False))
        db.refresh(dj)
        assert len(fake.adds) == 1
        assert dj.download_hash == hashes['v1'] and _owned(db, hashes['v1']) is not None


def test_qbt_restart_between_submit_and_record_gives_exactly_one_owned_download(monkeypatch):
    fake = FakeQbittorrent(monkeypatch)
    _prowlarr(monkeypatch, [TORRENT_RELEASE], indexers=[_indexer(1, seedTime=10080)])
    fetched, hashes = _fetched_torrent()
    fetch_calls = _fetch(monkeypatch, fetched)

    class Crash(BaseException):
        pass

    with SessionLocal() as db:
        dj = _job(db)
        job_id = dj.id
        # Optimizarr dies right after qBittorrent took the torrent.
        monkeypatch.setattr(
            download_monitor_service, '_resolve_pending_qbt_submission',
            lambda *_a, **_k: (_ for _ in ()).throw(Crash()),
        )
        with pytest.raises(Crash):
            _do_search(db, dj, PROWLARR, _qbt(), _sab(enabled=False))
    assert len(fake.adds) == 1 and len(fake.torrents) == 1
    monkeypatch.undo()

    # After the restart: everything in memory is gone, the job row is not.
    FakeQbittorrent.__init__  # (the same qBittorrent keeps running)
    monkeypatch.setattr(download_client_service, '_qbt_session', fake._session)
    monkeypatch.setattr(download_monitor_service, '_QBT_ADD_CONFIRM_DELAYS', ())
    searches = _prowlarr(monkeypatch, [TORRENT_RELEASE])
    fetch_calls_after = _fetch(monkeypatch, fetched)
    download_monitor_service._categorized_qbt_job_ids.clear()
    with SessionLocal() as db:
        dj = db.get(DownloadJob, job_id)
        assert dj.status == DownloadJobStatus.searching.value and dj.download_hash is None
        assert 'token' not in json.loads(dj.pending_submission)
        assert fake.torrents[0]['tags'] == []
        assert db.query(DownloadClientItem).count() == 0

        _do_search(db, dj, PROWLARR, _qbt(), _sab(enabled=False))
        db.refresh(dj)

        assert len(fake.adds) == 1 and len(fake.torrents) == 1          # exactly one download
        assert searches == [] and fetch_calls_after == [] and len(fetch_calls) == 1
        assert dj.status == DownloadJobStatus.downloading.value and dj.download_hash == hashes['v1']
        assert dj.release_name == TITLE and dj.indexer_name == 'Idx1'
        assert _owned(db, hashes['v1']) is not None                     # and it is ours
        assert fake.torrents[0]['tags'] == [] and fake.one_time_tags() == []
        assert fake.torrents[0]['seeding_time_limit'] == 10080


def test_qbt_restart_before_the_add_was_sent_fails_the_release_after_the_wait(monkeypatch):
    fake = FakeQbittorrent(monkeypatch)
    searches = _prowlarr(monkeypatch, [TORRENT_RELEASE])
    fetch_calls = _fetch(monkeypatch, FetchError('must not be fetched'))
    token = download_client_service.new_qbt_one_time_tag()
    pending = {
        'state': 'submitting', 'client': 'qbittorrent', 'token': token, 'category': 'optimizarr',
        'hashes': [HASH_OTHER], 'limits': {},
        'release': {'title': TITLE, 'key': KEY, 'indexer_id': 1, 'indexer_name': 'Idx1'},
        'at': time.time(),
    }

    with SessionLocal() as db:
        dj = _job(db, pending_submission=json.dumps(pending))
        # Too early to tell: wait, without searching or submitting.
        _do_search(db, dj, PROWLARR, _qbt(max_download_retries=3), _sab(enabled=False))
        db.refresh(dj)
        assert dj.pending_submission is not None and searches == [] and fetch_calls == [] and fake.adds == []
        assert dj.error_message == 'Waiting for qBittorrent to confirm the download'

        # qBittorrent has been readable without it for long enough: that add never happened.
        waiting = json.loads(dj.pending_submission)
        assert waiting['empty_since'] >= pending['at']
        waiting['empty_since'] = time.time() - 3600
        dj.pending_submission = json.dumps(waiting)
        db.commit()
        _do_search(db, dj, PROWLARR, _qbt(max_download_retries=3), _sab(enabled=False))
        db.refresh(dj)
        assert dj.pending_submission is None and fake.adds == []
        assert KEY in json.loads(dj.failed_release_keys)
        assert db.query(DownloadClientItem).count() == 0


def test_sab_timeout_after_the_client_accepted_gives_exactly_one_owned_download(monkeypatch):
    fake = FakeSabnzbd(monkeypatch, mode='timeout')
    db, dj, fetch_calls = _submit_nzb(monkeypatch, fake, polls=3)

    assert len(fake.uploads) == 1 and len(fetch_calls) == 1
    assert dj.download_hash == 'SABnzbd_nzo_new1' and dj.pending_submission is None
    assert ownership.get_owned_item(db, 'sabnzbd', 'SABnzbd_nzo_new1') is not None
    assert db.query(DownloadClientItem).count() == 1
    db.close()


def test_sab_recovery_only_takes_a_job_with_the_exact_name_that_was_not_there_before(monkeypatch):
    fake = FakeSabnzbd(monkeypatch)
    pending = {
        'state': 'unknown', 'client': 'sabnzbd', 'category': 'opt-usenet',
        'known_ids': ['SABnzbd_nzo_before'],
        'release': {'title': TITLE, 'key': KEY_NZB, 'indexer_id': 2, 'indexer_name': 'Idx2'},
        'at': time.time(),
    }
    fake.queue = [
        {'nzo_id': 'SABnzbd_nzo_before', 'filename': TITLE, 'cat': 'radarr'},              # same name, older
        {'nzo_id': 'SABnzbd_nzo_similar', 'filename': f'{TITLE}.REPACK-OTHER', 'cat': 'x'},  # another release
    ]
    searches = _prowlarr(monkeypatch, [USENET_RELEASE])
    fetch_calls = _fetch(monkeypatch, FetchError('must not be fetched'))
    # Which of several downloads of one title is kept is another rule's business.
    monkeypatch.setattr(download_monitor_service, '_reconcile_duplicate_sab_downloads', lambda *_a: 0)

    with SessionLocal() as db:
        dj = _job(db, pending_submission=json.dumps(pending))
        _do_search(db, dj, PROWLARR, _qbt(enabled=False), _sab())
        db.refresh(dj)
        assert dj.status == DownloadJobStatus.searching.value
        assert dj.error_message == 'Waiting for SABnzbd to confirm the download'
        assert db.query(DownloadClientItem).count() == 0

        fake.history.append({'nzo_id': 'SABnzbd_nzo_ours', 'name': TITLE, 'category': 'opt-usenet', 'status': 'Queued'})
        _do_search(db, dj, PROWLARR, _qbt(enabled=False), _sab())
        db.refresh(dj)

        assert dj.download_hash == 'SABnzbd_nzo_ours' and dj.pending_submission is None
        assert [row.client_id for row in db.query(DownloadClientItem).all()] == ['SABnzbd_nzo_ours']
        assert searches == [] and fetch_calls == [] and fake.uploads == []


def test_sab_unreadable_after_a_timeout_waits_and_never_resubmits(monkeypatch):
    fake = FakeSabnzbd(monkeypatch, mode='lost')
    monkeypatch.setattr(download_monitor_service, '_SUBMIT_SETTLE_UNKNOWN_SECONDS', 0)
    _prowlarr(monkeypatch, [USENET_RELEASE])
    fetch_calls = _fetch(monkeypatch, FetchedRelease(kind='nzb', content=NZB))

    with SessionLocal() as db:
        dj = _job(db)
        real_post = fake._post

        def post_then_go_down(*args, **kwargs):
            fake.readable = False
            return real_post(*args, **kwargs)

        monkeypatch.setattr(download_client_service.httpx, 'post', post_then_go_down)
        for _poll in range(4):
            _do_search(db, dj, PROWLARR, _qbt(enabled=False), _sab(max_download_retries=3))
            download_monitor_service._client_unreadable_until.clear()
        db.refresh(dj)

        assert len(fake.uploads) == 1 and len(fetch_calls) == 1
        assert dj.status == DownloadJobStatus.searching.value
        assert dj.error_message == 'SABnzbd unreachable; will retry'
        assert dj.pending_submission is not None and not dj.failed_release_keys

        # SABnzbd is back and does not have it: only now is the release given up on.
        fake.readable = True
        _do_search(db, dj, PROWLARR, _qbt(enabled=False), _sab(max_download_retries=3))
        db.refresh(dj)
        assert len(fake.uploads) == 1
        assert dj.pending_submission is None
        assert KEY_NZB in json.loads(dj.failed_release_keys)


def test_sab_server_error_is_an_unknown_result_not_a_rejection(monkeypatch):
    fake = FakeSabnzbd(monkeypatch, mode='error-500')
    db, dj, _calls = _submit_nzb(monkeypatch, fake, polls=2)

    assert len(fake.uploads) == 1
    assert dj.download_hash == 'SABnzbd_nzo_new1'
    assert ownership.get_owned_item(db, 'sabnzbd', 'SABnzbd_nzo_new1') is not None
    db.close()


def test_pending_submission_is_saved_before_the_request_is_made(monkeypatch):
    seen = {}
    fake = FakeQbittorrent(monkeypatch)
    real_add = download_client_service.add_qbt_torrent

    def spying_add(settings, **kwargs):
        with SessionLocal() as other:
            row = other.query(DownloadJob).one()
            seen['pending'] = json.loads(row.pending_submission)
            seen['status'] = row.status
        return real_add(settings, **kwargs)

    monkeypatch.setattr(download_client_service, 'add_qbt_torrent', spying_add)
    db, dj, _calls = _submit_torrent(monkeypatch, fake, qbt=_qbt(category='opt-movies'))
    _fetched, hashes = _fetched_torrent()

    pending = seen['pending']
    assert pending['state'] == 'submitting' and pending['client'] == 'qbittorrent'
    assert 'token' not in pending and 'tags' not in _add_fields(fake)
    assert pending['release'] == {'title': TITLE, 'key': KEY, 'indexer_id': 1, 'indexer_name': 'Idx1'}
    assert pending['category'] == 'opt-movies' and pending['hashes'] == [hashes['v1']]
    assert SECRET not in json.dumps(pending) and 'download' not in json.dumps(pending).lower()
    db.close()


def test_job_pointed_elsewhere_during_an_open_add_still_gets_its_torrent_recorded(monkeypatch):
    token = download_client_service.new_qbt_one_time_tag()
    fake = FakeQbittorrent(monkeypatch, [
        {'hash': 'a' * 40, 'name': 'ours', 'tags': ['optimizarr', token], 'category': 'optimizarr', 'added_on': time.time(),
         'state': 'downloading', 'progress': 0.1, 'ratio_limit': -2, 'seeding_time_limit': -2,
         'inactive_seeding_time_limit': -2},
    ])
    monkeypatch.setattr(download_client_service, 'get_download_status', lambda *_a: {'status_unavailable': True})

    with SessionLocal() as db:
        dj = _job(
            db, status=DownloadJobStatus.downloading.value, client_type='qbittorrent', download_hash=HASH_OTHER,
            release_name=TITLE, download_started_at=datetime.now(UTC),
            pending_submission=json.dumps({
                'state': 'unknown', 'client': 'qbittorrent', 'token': token, 'category': 'optimizarr',
                'hashes': ['a' * 40], 'limits': {}, 'release': {}, 'at': time.time(),
            }),
        )
        _check_download_progress(db, dj, _qbt(), _sab(enabled=False))
        db.refresh(dj)

        assert _owned(db, 'a' * 40) is not None and _owned(db, HASH_OTHER) is None
        assert dj.pending_submission is None and dj.download_hash == HASH_OTHER
    assert fake.one_time_tags() == []


# ─────────────────────────────────────────────────────────────────────────────
# 6. What stays: downloads from the previous version, and no Prowlarr grab
# ─────────────────────────────────────────────────────────────────────────────

def _downloading_status(**overrides):
    return {
        'progress_percent': 40, 'eta_seconds': 60, 'download_speed_bps': 10, 'is_complete': False,
        'is_moving': False, 'is_waiting': False, 'is_paused': False, 'is_stalled': False, 'is_failed': False,
        'qbt_state': 'downloading', 'save_path': None, 'not_found': False, **overrides,
    }


def test_in_flight_torrent_grabbed_through_prowlarr_keeps_tracking(monkeypatch):
    # Grabbed by the previous version: recorded as ours, in Prowlarr's category.
    with SessionLocal() as db:
        ownership.record_owned_item(db, 'qbittorrent', HASH_OTHER, category='optimizarr')
    fake = FakeQbittorrent(monkeypatch, [{
        'hash': HASH_OTHER, 'name': TITLE, 'tags': ['optimizarr'], 'category': 'optimizarr', 'added_on': 500,
        'state': 'downloading', 'progress': 0.4,
    }])
    monkeypatch.setattr(download_client_service, 'get_qbt_status', lambda _q, _h: _downloading_status())

    with SessionLocal() as db:
        dj = _job(
            db, status=DownloadJobStatus.downloading.value, client_type='qbittorrent', download_hash=HASH_OTHER,
            release_name=TITLE, download_started_at=datetime.now(UTC),
        )
        _check_download_progress(db, dj, _qbt(), _sab(enabled=False))
        db.refresh(dj)

        assert dj.status == DownloadJobStatus.downloading.value and dj.progress_percent == 40
        assert download_monitor_service._download_job_client_item_is_owned(db, dj, _qbt(), None) is True
    assert fake.adds == []


def test_in_flight_legacy_torrent_without_a_record_is_still_ours(monkeypatch):
    # From before ownership records: 'optimizarr' tag plus the category Prowlarr's client assigned.
    monkeypatch.setattr(prowlarr_service, 'get_or_create_prowlarr_settings', lambda _db: SimpleNamespace(enabled=True))
    monkeypatch.setattr(prowlarr_service, 'get_download_clients', lambda _s: [
        {'implementation': 'QBittorrent', 'fields': [{'name': 'category', 'value': 'prowlarr'}]},
    ])
    ownership.reset_caches()
    legacy = {'hash': HASH_OTHER, 'name': TITLE, 'tags': 'optimizarr', 'category': 'prowlarr', 'added_on': 500}
    mine = {**legacy, 'category': 'optimizarr'}
    theirs = {**legacy, 'tags': '', 'category': 'prowlarr'}

    with SessionLocal() as db:
        assert ownership.qbt_torrent_is_owned(db, _qbt(), legacy) is True
        assert ownership.qbt_torrent_is_owned(db, _qbt(), mine) is True
        assert ownership.qbt_torrent_is_owned(db, _qbt(), theirs) is False
        assert ownership.sab_item_is_owned(db, 'SABnzbd_nzo_legacy', 'optimizarr') is True
        assert ownership.sab_item_is_owned(db, 'SABnzbd_nzo_legacy', 'radarr') is False


def test_in_flight_job_without_a_hash_is_found_by_name_and_tracked_but_never_claimed(monkeypatch):
    # The previous version's Prowlarr grab returned no hash and Optimizarr was updated before finding it.
    fake = FakeQbittorrent(monkeypatch, [{
        'hash': HASH_OTHER, 'name': TITLE, 'tags': [], 'category': 'prowlarr', 'added_on': time.time(),
        'state': 'downloading', 'progress': 0.4,
    }])
    monkeypatch.setattr(download_client_service, 'get_qbt_status', lambda _q, _h: _downloading_status())

    with SessionLocal() as db:
        dj = _job(
            db, status=DownloadJobStatus.downloading.value, client_type='qbittorrent', download_hash=None,
            release_name=TITLE, download_started_at=datetime.now(UTC),
        )
        _check_download_progress(db, dj, _qbt(), _sab(enabled=False))
        db.refresh(dj)

        assert dj.download_hash == HASH_OTHER and dj.progress_percent == 40
        assert db.query(DownloadClientItem).count() == 0
    assert fake.changes == [] and fake.torrents[0]['tags'] == []


def test_in_flight_sab_job_keeps_tracking(monkeypatch):
    with SessionLocal() as db:
        ownership.record_owned_item(db, 'sabnzbd', 'SABnzbd_nzo_old', category='optimizarr')
    fake = FakeSabnzbd(monkeypatch, [{
        'nzo_id': 'SABnzbd_nzo_old', 'filename': TITLE, 'cat': 'optimizarr', 'percentage': '55',
        'status': 'Downloading', 'timeleft': '0:01:00',
    }])

    with SessionLocal() as db:
        dj = _job(
            db, status=DownloadJobStatus.downloading.value, client_type='sabnzbd', download_hash='SABnzbd_nzo_old',
            release_name=TITLE, download_started_at=datetime.now(UTC),
        )
        _check_download_progress(db, dj, _qbt(enabled=False), _sab())
        db.refresh(dj)

        assert dj.progress_percent == 55 and dj.download_hash == 'SABnzbd_nzo_old'
        assert ownership.sab_nzo_is_owned(db, _sab(), 'SABnzbd_nzo_old') is True
    assert fake.uploads == []


def test_no_code_path_calls_prowlarrs_grab_endpoint(monkeypatch):
    assert not hasattr(prowlarr_service, 'grab')
    # Prowlarr is only ever read: nothing in its service sends a POST.
    assert 'post(' not in inspect.getsource(prowlarr_service)
    for module in (download_monitor_service, download_client_service, release_fetch_service, ownership):
        source = inspect.getsource(module)
        assert 'prowlarr_service.grab' not in source
        assert '/api/v1/search' not in source

    posts = []
    monkeypatch.setattr(prowlarr_service.httpx, 'post', lambda *args, **kwargs: posts.append(args) or pytest.fail('POST to Prowlarr'))
    fake = FakeQbittorrent(monkeypatch)
    db, dj, _calls = _submit_torrent(monkeypatch, fake)
    assert dj.status == DownloadJobStatus.downloading.value and posts == []
    db.close()


# ─────────────────────────────────────────────────────────────────────────────
# 7. Found by the independent review
# ─────────────────────────────────────────────────────────────────────────────

def _monitor_settings(monkeypatch, *, qbt=None, sab=None):
    monkeypatch.setattr('app.workers.queue.is_queue_paused', lambda: False)
    monkeypatch.setattr(prowlarr_service, 'get_or_create_prowlarr_settings', lambda _db: PROWLARR)
    monkeypatch.setattr(download_client_service, 'get_or_create_qbt_settings', lambda _db: qbt or _qbt())
    monkeypatch.setattr(download_client_service, 'get_or_create_sab_settings', lambda _db: sab or _sab(enabled=False))


def _qbt_pending(token, **overrides):
    return {
        'state': 'unknown', 'client': 'qbittorrent', 'token': token, 'category': 'optimizarr',
        'hashes': [HASH_OTHER], 'limits': {},
        'release': {'title': TITLE, 'key': KEY, 'indexer_id': 1, 'indexer_name': 'Idx1'},
        'at': time.time(), **overrides,
    }


def _sab_pending(**overrides):
    return {
        'state': 'unknown', 'client': 'sabnzbd', 'category': 'opt-usenet', 'known_ids': [],
        'release': {'title': TITLE, 'key': KEY_NZB, 'indexer_id': 2, 'indexer_name': 'Idx2'},
        'at': time.time(), **overrides,
    }


def test_sab_recovery_never_takes_a_new_job_with_the_same_name_in_another_apps_category(monkeypatch):
    fake = FakeSabnzbd(monkeypatch)
    # Radarr grabbed the very same release while our upload was unanswered.
    fake.queue = [{'nzo_id': 'SABnzbd_nzo_radarr', 'filename': TITLE, 'cat': 'radarr'}]
    _prowlarr(monkeypatch, [USENET_RELEASE])
    _fetch(monkeypatch, FetchError('must not be fetched'))

    with SessionLocal() as db:
        dj = _job(db, pending_submission=json.dumps(_sab_pending()))
        _do_search(db, dj, PROWLARR, _qbt(enabled=False), _sab(category='opt-usenet'))
        db.refresh(dj)

        assert dj.status == DownloadJobStatus.searching.value and dj.download_hash is None
        assert dj.error_message == 'Waiting for SABnzbd to confirm the download'
        assert db.query(DownloadClientItem).count() == 0
    assert fake.calls == [] and fake.uploads == []


@pytest.mark.parametrize(('categories', 'outcome'), [
    (['*', 'radarr'], 'ours'),             # our category does not exist: SABnzbd filed the upload under Default
    (['*', 'opt-usenet'], 'not ours'),     # it exists, so a Default job was not uploaded by us
    (None, 'wait'),                        # cannot tell which: wait
])
def test_sab_recovery_takes_a_default_category_job_only_when_our_category_is_missing(monkeypatch, categories, outcome):
    fake = FakeSabnzbd(monkeypatch)
    fake.categories = categories
    fake.queue = [{'nzo_id': 'SABnzbd_nzo_default', 'filename': TITLE, 'cat': '*', 'percentage': '0', 'status': 'Queued'}]
    _prowlarr(monkeypatch, [USENET_RELEASE])
    _fetch(monkeypatch, FetchError('must not be fetched'))
    monkeypatch.setattr(download_monitor_service, '_reconcile_duplicate_sab_downloads', lambda *_a: 0)

    with SessionLocal() as db:
        dj = _job(db, pending_submission=json.dumps(_sab_pending()))
        _do_search(db, dj, PROWLARR, _qbt(enabled=False), _sab(category='opt-usenet'))
        db.refresh(dj)
        records = [row.client_id for row in db.query(DownloadClientItem).all()]

        if outcome == 'ours':
            assert dj.download_hash == 'SABnzbd_nzo_default' and records == ['SABnzbd_nzo_default']
        else:
            assert dj.status == DownloadJobStatus.searching.value and dj.download_hash is None
            assert dj.pending_submission is not None and records == []
            assert dj.error_message == (
                'SABnzbd unreachable; will retry' if outcome == 'wait'
                else 'Waiting for SABnzbd to confirm the download'
            )
    assert fake.uploads == []


def test_a_job_waiting_for_its_client_does_not_hold_up_the_other_jobs(monkeypatch):
    fake = FakeQbittorrent(monkeypatch)
    _prowlarr(monkeypatch, [TORRENT_RELEASE])
    fetched, hashes = _fetched_torrent()
    _fetch(monkeypatch, fetched)
    _monitor_settings(monkeypatch)

    with SessionLocal() as db:
        waiting = _job(
            db, title='Waiting.Movie.2024.1080p.WEB-DL',
            pending_submission=json.dumps(_qbt_pending(download_client_service.new_qbt_one_time_tag())),
        )
        other = DownloadJob(
            library_id=waiting.library_id, source_file_path='/media/Direct Movie 2025.mkv',
            status=DownloadJobStatus.searching.value,
        )
        db.add(other)
        db.commit()

        _process_searching_jobs(db)
        db.refresh(waiting)
        db.refresh(other)

        assert waiting.status == DownloadJobStatus.searching.value and waiting.pending_submission is not None
        assert waiting.error_message == 'Waiting for qBittorrent to confirm the download'
        assert other.status == DownloadJobStatus.downloading.value and other.download_hash == hashes['v1']
    assert len(fake.adds) == 1


def test_a_job_waiting_for_an_unreadable_client_does_not_hold_up_the_other_jobs(monkeypatch):
    fake = FakeSabnzbd(monkeypatch)
    _prowlarr(monkeypatch, [USENET_RELEASE])
    _fetch(monkeypatch, FetchedRelease(kind='nzb', content=NZB))
    # The job's torrent client was switched off while its add was unanswered.
    _monitor_settings(monkeypatch, qbt=_qbt(enabled=False), sab=_sab(category='opt-usenet'))

    with SessionLocal() as db:
        waiting = _job(
            db, title='Waiting.Movie.2024.1080p.WEB-DL',
            pending_submission=json.dumps(_qbt_pending(download_client_service.new_qbt_one_time_tag())),
        )
        other = DownloadJob(
            library_id=waiting.library_id, source_file_path='/media/Direct Movie 2025.mkv',
            status=DownloadJobStatus.searching.value,
        )
        db.add(other)
        db.commit()

        for _poll in range(3):
            _process_searching_jobs(db)
        db.refresh(waiting)
        db.refresh(other)

        assert waiting.status == DownloadJobStatus.searching.value and waiting.pending_submission is not None
        assert not waiting.failed_release_keys
        assert other.download_hash == 'SABnzbd_nzo_new1' and other.client_type == 'sabnzbd'
    assert len(fake.uploads) == 1


def test_startup_with_qbittorrent_down_keeps_the_job_instead_of_searching_again(monkeypatch):
    fake = FakeQbittorrent(monkeypatch)
    fake.readable = False
    _monitor_settings(monkeypatch)
    searched = []
    monkeypatch.setattr(
        download_monitor_service, '_reset_download_job_to_searching', lambda *_a, **_k: searched.append(True),
    )

    with SessionLocal() as db:
        ownership.record_owned_item(db, 'qbittorrent', HASH_OTHER, category='optimizarr')
        dj = _job(
            db, status=DownloadJobStatus.downloading.value, client_type='qbittorrent', download_hash=HASH_OTHER,
            release_name=TITLE, download_started_at=datetime.now(UTC),
        )
        download_monitor_service.run_download_startup_recovery(db)
        db.refresh(dj)

        assert searched == []
        assert dj.status == DownloadJobStatus.downloading.value and dj.download_hash == HASH_OTHER
        assert _owned(db, HASH_OTHER) is not None


def test_the_wait_for_confirmation_starts_when_the_client_is_first_read_not_at_the_submission(monkeypatch):
    fake = FakeQbittorrent(monkeypatch)
    searches = _prowlarr(monkeypatch, [TORRENT_RELEASE])
    _fetch(monkeypatch, FetchError('must not be fetched'))
    # Submitted hours ago; qBittorrent could not be read since. This is the first look.
    pending = _qbt_pending(download_client_service.new_qbt_one_time_tag(), at=time.time() - 7200)

    with SessionLocal() as db:
        dj = _job(db, pending_submission=json.dumps(pending))
        _do_search(db, dj, PROWLARR, _qbt(max_download_retries=3), _sab(enabled=False))
        db.refresh(dj)

        assert dj.pending_submission is not None and not dj.failed_release_keys
        assert dj.error_message == 'Waiting for qBittorrent to confirm the download'
    assert searches == [] and fake.adds == []


def test_a_server_error_on_add_is_an_unknown_result_and_the_torrent_is_still_found(monkeypatch):
    fake = FakeQbittorrent(monkeypatch)
    fake.add_status = 500
    fake.hidden_for_lookups = 99
    db, dj, fetch_calls = _submit_torrent(monkeypatch, fake)

    assert json.loads(dj.pending_submission)['state'] == 'unknown'
    fake.hidden_for_lookups = 0
    _poll_search(db, dj, _qbt(), _sab(enabled=False))

    assert len(fake.adds) == 1 and len(fetch_calls) == 1
    assert dj.status == DownloadJobStatus.downloading.value and _owned(db, dj.download_hash) is not None
    db.close()


def test_set_share_limits_sends_back_the_fields_newer_qbittorrent_requires(monkeypatch):
    fake = FakeQbittorrent(monkeypatch)
    fake.ignore_limits_on_add = True
    fake.share_limits_need_action = True
    db, dj, _calls = _submit_torrent(monkeypatch, fake, indexers=[_indexer(1, seedTime=10080)])

    sent = next(data for name, data in fake.changes if name == 'setShareLimits')
    assert sent['shareLimitAction'] == 'Stop' and sent['seedingTimeLimit'] == '10080'
    assert fake.torrents[0]['seeding_time_limit'] == 10080
    assert dj.pending_submission is None
    db.close()


def test_seed_limits_are_on_record_from_the_moment_the_job_is_linked(monkeypatch):
    fake = FakeQbittorrent(monkeypatch)
    seen = []

    def ensure(_q, torrent_hash, **_limits):
        # A restart here must not lose the limits: they are already saved with the job.
        with SessionLocal() as other:
            seen.append(other.query(DownloadJob).one().pending_submission)
        return True

    monkeypatch.setattr(download_client_service, 'ensure_qbt_share_limits', ensure)
    db, dj, _calls = _submit_torrent(monkeypatch, fake, indexers=[_indexer(1, seedTime=10080)])

    assert json.loads(seen[0]) == {
        'state': 'limits', 'hash': dj.download_hash, 'limits': {'seeding_time_limit': 10080},
    }
    assert dj.pending_submission is None
    db.close()


@pytest.mark.parametrize('torrent_still_there', [True, False])
def test_unconfirmed_seed_limits_are_still_applied_after_the_job_has_finished(monkeypatch, torrent_still_there):
    torrent = {
        'hash': HASH_OTHER, 'name': TITLE, 'tags': ['optimizarr'], 'category': 'optimizarr', 'added_on': 500,
        'state': 'uploading', 'progress': 1.0, 'ratio_limit': -2, 'seeding_time_limit': -2,
        'inactive_seeding_time_limit': -2,
    }
    fake = FakeQbittorrent(monkeypatch, [torrent] if torrent_still_there else [])
    _monitor_settings(monkeypatch)
    for name in ('_cleanup_stale_qbt_torrents', '_reconcile_duplicate_qbt_downloads', '_reconcile_duplicate_sab_downloads'):
        monkeypatch.setattr(download_monitor_service, name, lambda *_a, **_k: 0)

    with SessionLocal() as db:
        ownership.record_owned_item(db, 'qbittorrent', HASH_OTHER, category='optimizarr')
        dj = _job(
            db, status=DownloadJobStatus.complete.value, client_type='qbittorrent', download_hash=HASH_OTHER,
            pending_submission=json.dumps({
                'state': 'limits', 'hash': HASH_OTHER, 'limits': {'seeding_time_limit': 10080},
            }),
        )
        download_monitor_service._process_downloading_jobs(db)
        db.refresh(dj)

        assert dj.pending_submission is None and dj.status == DownloadJobStatus.complete.value
    if torrent_still_there:
        assert fake.torrents[0]['seeding_time_limit'] == 10080


def test_magnet_of_a_hybrid_torrent_stays_ours_when_qbittorrent_lists_it_under_its_v2_hash(monkeypatch):
    v1, v2 = 'a' * 40, 'c' * 64
    fake = FakeQbittorrent(monkeypatch, [{
        'hash': v2[:40], 'infohash_v1': v1, 'infohash_v2': v2, 'name': 'a8f3c0de91b2',
        'tags': ['optimizarr'], 'category': 'optimizarr', 'added_on': time.time() - 60,
        'state': 'downloading', 'progress': 0.3, 'dlspeed': 10, 'eta': 60,
    }])

    with SessionLocal() as db:
        # Added from a magnet link that named only the v1 hash, and recorded under it.
        ownership.record_owned_item(db, 'qbittorrent', v1, category='optimizarr')
        dj = _job(
            db, status=DownloadJobStatus.downloading.value, client_type='qbittorrent', download_hash=v1,
            release_name=TITLE, download_started_at=datetime.now(UTC),
        )
        _check_download_progress(db, dj, _qbt(), _sab(enabled=False))
        db.refresh(dj)

        assert dj.download_hash == v2[:40]
        assert _owned(db, v2[:40]) is not None and _owned(db, v1) is None
        assert download_monitor_service._download_job_client_item_is_owned(db, dj, _qbt(), None) is True
    assert fake.adds == []


def test_a_torrent_added_after_our_record_does_not_inherit_it(monkeypatch):
    v1, v2 = 'a' * 40, 'c' * 64
    readded_by_another_app = {
        'hash': v2[:40], 'infohash_v1': v1, 'infohash_v2': v2, 'name': 'x', 'tags': ['radarr'],
        'category': 'radarr', 'added_on': time.time() + 3600,
    }
    with SessionLocal() as db:
        ownership.record_owned_item(db, 'qbittorrent', v1, category='optimizarr')
        dj = _job(db, status=DownloadJobStatus.downloading.value, client_type='qbittorrent', download_hash=v1)

        assert download_monitor_service._rekeyed_owned_qbt_torrent(db, dj, [readded_by_another_app]) is None
        assert _owned(db, v2[:40]) is None and _owned(db, v1) is not None


def test_an_owned_torrent_that_has_not_started_is_not_swapped_for_another_apps_torrent(monkeypatch):
    fake = FakeQbittorrent(monkeypatch, [
        {'hash': HASH_OTHER, 'name': 'a8f3c0de91b2', 'tags': ['optimizarr'], 'category': 'optimizarr',
         'added_on': 500, 'state': 'stalledDL', 'progress': 0.0},
        # Radarr has the same release, under the release's own name, and is further along.
        {'hash': 'd' * 40, 'name': TITLE, 'tags': ['radarr'], 'category': 'radarr', 'added_on': 400,
         'state': 'downloading', 'progress': 0.5},
    ])
    monkeypatch.setattr(
        download_client_service, 'get_qbt_status', lambda _q, _h: _downloading_status(progress_percent=0),
    )

    with SessionLocal() as db:
        ownership.record_owned_item(db, 'qbittorrent', HASH_OTHER, category='optimizarr')
        dj = _job(
            db, status=DownloadJobStatus.downloading.value, client_type='qbittorrent', download_hash=HASH_OTHER,
            release_name=TITLE, download_started_at=datetime.now(UTC),
        )
        _check_download_progress(db, dj, _qbt(), _sab(enabled=False))
        db.refresh(dj)

        assert dj.download_hash == HASH_OTHER
    assert next(t for t in fake.torrents if t['hash'] == 'd' * 40)['tags'] == ['radarr']


def test_unrelated_results_from_a_rate_limited_indexer_do_not_keep_a_job_waiting(monkeypatch):
    FakeQbittorrent(monkeypatch)
    unrelated = {**TORRENT_RELEASE, 'title': 'Some.Other.Film.1999.1080p.WEB-DL', 'guid': 'guid-unrelated'}
    _prowlarr(monkeypatch, [unrelated])
    _fetch(monkeypatch, FetchError('must not be fetched'))
    download_monitor_service._indexer_fetch_blocked_until[TORRENT_RELEASE['indexerId']] = time.time() + 600
    fell_back = []
    monkeypatch.setattr(download_monitor_service, '_fallback_to_encode', lambda *_a, **_k: fell_back.append(True))

    with SessionLocal() as db:
        dj = _job(db)
        _do_search(db, dj, PROWLARR, _qbt(), _sab(enabled=False))
        assert fell_back == [True]
        assert dj.id not in download_monitor_service._search_not_before


def _sab_http_failures():
    def connect_error(url, params=None, timeout=None):
        raise httpx.ConnectError(f'could not connect to {httpx.URL(url, params=params)}')

    def forbidden(url, params=None, timeout=None):
        return httpx.Response(403, request=httpx.Request('GET', url, params=params), text='API Key Incorrect')

    def not_json(url, params=None, timeout=None):
        return httpx.Response(200, request=httpx.Request('GET', url, params=params), text='<html>login</html>')

    return [connect_error, forbidden, not_json]


@pytest.mark.parametrize('failure', _sab_http_failures())
def test_sabnzbd_errors_never_contain_the_api_key(monkeypatch, caplog, failure):
    monkeypatch.setattr(download_client_service.httpx, 'get', failure)
    sab = _sab(api_key=SECRET)

    with caplog.at_level(logging.DEBUG):
        result = download_client_service.test_sab_connection(sab)
        assert download_client_service.list_sab_nzo_ids(sab) is None
        assert download_client_service.list_sab_items(sab) is None
        assert download_client_service.get_sab_categories(sab) is None
        assert download_client_service.find_sab_nzo_for_release(sab, TITLE) is None
        assert download_client_service.get_sab_queue_items(sab) == []

    assert result['success'] is False and result['error']
    assert SECRET not in result['error'] and SECRET not in caplog.text


def test_a_sabnzbd_error_payload_is_unreadable_not_an_empty_sabnzbd(monkeypatch):
    monkeypatch.setattr(
        download_client_service, '_sab_api', lambda _s, **_p: {'status': False, 'error': 'API Key Incorrect'},
    )
    assert download_client_service.list_sab_nzo_ids(_sab()) is None
    assert download_client_service.list_sab_items(_sab()) is None


def test_prowlarr_indexer_errors_never_log_the_api_key(monkeypatch, caplog):
    def boom(*_a, **kwargs):
        raise httpx.LocalProtocolError(f"Illegal header value {kwargs['headers']['X-Api-Key']!r}")

    monkeypatch.setattr(prowlarr_service.httpx, 'get', boom)
    monkeypatch.setattr(secrets_store_of(prowlarr_service), 'decrypt_secret', lambda value: value)
    with caplog.at_level(logging.DEBUG):
        assert prowlarr_service.list_indexers(PROWLARR) is None
    assert SECRET not in caplog.text


# ─────────────────────────────────────────────────────────────────────────────
# 8. A job deleted, cancelled or reset while its add is still unanswered
# ─────────────────────────────────────────────────────────────────────────────

def _parked_rows(db):
    """The adds that are on record apart from any job, waiting to be settled."""
    from sqlalchemy import inspect, text

    db.expire_all()
    assert 'download_open_submissions' in inspect(db.get_bind()).get_table_names(), (
        'nothing keeps an open add on record once its job is gone'
    )
    return db.execute(text('SELECT id, client_type, on_found FROM download_open_submissions ORDER BY id')).fetchall()


def _settle(db):
    """One pass of the search loop, which settles what open adds left behind."""
    _process_searching_jobs(db)
    db.expire_all()


def _our_torrent(token, torrent_hash='a' * 40, **overrides):
    return {
        'hash': torrent_hash, 'name': 'Shown.Under.Another.Name', 'tags': ['optimizarr', token],
        'category': 'optimizarr', 'added_on': time.time(), 'state': 'downloading', 'progress': 0.2,
        'ratio_limit': -2, 'seeding_time_limit': -2, 'inactive_seeding_time_limit': -2, **overrides,
    }


def _delete_one(db, dj):
    routes.delete_download_job(dj.id, None, db)


def _delete_all(db, _dj):
    routes.delete_all_download_jobs(None, db)


def _clear_history(db, dj):
    dj.status = DownloadJobStatus.failed.value
    db.commit()
    routes.remove_all_jobs_endpoint(None, db)


def _clear_queue(db, _dj):
    routes.clear_queue_endpoint(None, db)


def _remove_library(db, dj):
    routes.delete_library(dj.library_id, None, db)


def _removed_as_duplicate(db, dj):
    blocker = DownloadJob(
        library_id=dj.library_id, source_file_path=dj.source_file_path, status=DownloadJobStatus.complete.value,
    )
    db.add(blocker)
    db.commit()
    download_monitor_service._remove_duplicate_unstarted_download_job(db, dj, blocker)


def _cancel(db, dj):
    routes.cancel_download_job(dj.id, None, db)


def _retry(db, dj):
    dj.status = DownloadJobStatus.failed.value
    db.commit()
    routes.retry_download_job(dj.id, None, db)


def _retry_from_review(db, dj):
    dj.status = DownloadJobStatus.needs_review.value
    db.commit()
    routes.retry_reviewed_download(dj.id, None, db)


def _promoted_from_encode(db, dj):
    # A cancelled encode is turned back into a download, reusing the old (failed) download job.
    dj.status = DownloadJobStatus.failed.value
    db.commit()
    encode_job = SimpleNamespace(id=4242, library_id=dj.library_id, source_path=dj.source_file_path)
    assert routes._promote_encode_to_download(db, encode_job) is True


def _delete_file_and_retry(db, dj):
    dj.status = DownloadJobStatus.complete.value
    db.commit()
    routes.delete_downloaded_file(dj.id, routes.DeleteDownloadedFileRequest(retry=True), None, db)


def _fallback_from_review(db, dj):
    dj.status = DownloadJobStatus.needs_review.value
    db.commit()
    routes.fallback_reviewed_download(dj.id, None, db)


# Actions that leave a tracked download in the client, and actions that take it out.
_DELETIONS = [
    _delete_one, _delete_all, _clear_history, _clear_queue, _remove_library, _removed_as_duplicate,
    _promoted_from_encode, _delete_file_and_retry,
]
_RESETS = [_cancel, _retry, _retry_from_review, _fallback_from_review]


@pytest.fixture
def _quiet_routes(monkeypatch):
    monkeypatch.setattr(routes, '_record_log_event', lambda *_a, **_k: None)
    monkeypatch.setattr(routes.broker, 'publish_system_event', lambda *_a, **_k: None)
    monkeypatch.setattr(routes.broker, 'publish_library_update', lambda *_a, **_k: None)
    monkeypatch.setattr(download_monitor_service, 'can_attempt_download', lambda _db: True)
    # A job that was reset searches again; unless a test says otherwise the indexers have nothing.
    monkeypatch.setattr(prowlarr_service, 'search', lambda *_a, **_k: [])
    monkeypatch.setattr(prowlarr_service, 'list_indexers', lambda *_a, **_k: [], raising=False)
    monkeypatch.setattr(download_monitor_service, '_fallback_to_encode', lambda *_a, **_k: None)


@pytest.mark.parametrize('deletion', _DELETIONS)
@pytest.mark.parametrize('legacy_tag', [True, False])
def test_qbt_download_of_a_deleted_job_is_still_recorded_as_ours_and_left_in_the_client(
    monkeypatch, _quiet_routes, deletion, legacy_tag,
):
    token = download_client_service.new_qbt_one_time_tag() if legacy_tag else None
    fake = FakeQbittorrent(monkeypatch, [_our_torrent(token, tags=["optimizarr", token] if legacy_tag else [])])
    fake.hidden_for_lookups = 0
    _monitor_settings(monkeypatch)

    with SessionLocal() as db:
        dj = _job(db, pending_submission=json.dumps(_qbt_pending(token, hashes=['a' * 40])))
        deletion(db, dj)
        db.expire_all()
        # No job carries the open add any more ...
        assert db.query(DownloadJob).filter(DownloadJob.pending_submission.is_not(None)).count() == 0

    # ... and Optimizarr restarts before qBittorrent was looked at again.
    download_monitor_service._client_unreadable_until.clear()
    download_monitor_service._search_not_before.clear()
    with SessionLocal() as db:
        db.query(DownloadJob).delete()      # whatever is left of the job plays no part
        db.commit()
        _settle(db)

        assert _owned(db, 'a' * 40) is not None            # confirmed by the original submission evidence
        assert _parked_rows(db) == []
    assert [t['hash'] for t in fake.torrents] == ['a' * 40]  # a deleted job's download stays in the client
    assert fake.one_time_tags() == [] and fake.adds == []


@pytest.mark.parametrize('reset', _RESETS)
@pytest.mark.parametrize('legacy_tag', [True, False])
def test_qbt_download_of_a_reset_job_is_recorded_and_then_removed_like_a_tracked_one(
    monkeypatch, _quiet_routes, reset, legacy_tag,
):
    token = download_client_service.new_qbt_one_time_tag() if legacy_tag else None
    fake = FakeQbittorrent(monkeypatch, [_our_torrent(token, tags=["optimizarr", token] if legacy_tag else [])])
    _monitor_settings(monkeypatch)
    monkeypatch.setattr(prowlarr_service, 'get_or_create_prowlarr_settings', lambda _db: SimpleNamespace(enabled=False))

    with SessionLocal() as db:
        dj = _job(db, pending_submission=json.dumps(_qbt_pending(token, hashes=['a' * 40])))
        reset(db, dj)
        db.refresh(dj)
        assert dj.pending_submission is None
        assert fake.torrents != []                          # nothing is removed on a guess

        _settle(db)
        assert _parked_rows(db) == []
        assert _owned(db, 'a' * 40) is None                 # removed, so the record went with it
    # What a reset does to the download a job points at: it is taken out of the client.
    assert fake.torrents == []
    assert ('delete', {'hashes': 'a' * 40, 'deleteFiles': 'true'}) in fake.changes
    assert fake.one_time_tags() == []


def test_a_completed_torrent_of_a_reset_job_is_recorded_but_keeps_seeding(monkeypatch, _quiet_routes):
    token = download_client_service.new_qbt_one_time_tag()
    fake = FakeQbittorrent(monkeypatch, [_our_torrent(token, state='uploading', progress=1.0)])
    _monitor_settings(monkeypatch)
    monkeypatch.setattr(prowlarr_service, 'get_or_create_prowlarr_settings', lambda _db: SimpleNamespace(enabled=False))

    with SessionLocal() as db:
        dj = _job(db, pending_submission=json.dumps(_qbt_pending(token, hashes=['a' * 40])))
        _cancel(db, dj)
        _settle(db)
        assert _owned(db, 'a' * 40) is not None and _parked_rows(db) == []
    assert len(fake.torrents) == 1      # a reset never removes a finished torrent


def test_parked_qbt_add_does_nothing_while_qbittorrent_cannot_be_read(monkeypatch, _quiet_routes):
    token = download_client_service.new_qbt_one_time_tag()
    fake = FakeQbittorrent(monkeypatch, [_our_torrent(token)])
    monkeypatch.setattr(download_monitor_service, '_SUBMIT_SETTLE_UNKNOWN_SECONDS', 0)   # even with no time left
    _monitor_settings(monkeypatch)

    with SessionLocal() as db:
        dj = _job(db, pending_submission=json.dumps(_qbt_pending(token, hashes=['a' * 40])))
        _cancel(db, dj)
        fake.readable = False
        for _poll in range(3):
            download_monitor_service._client_unreadable_until.clear()
            _settle(db)
        assert len(_parked_rows(db)) == 1 and _owned(db, 'a' * 40) is None
        assert len(fake.torrents) == 1 and fake.changes == []

        fake.readable = True
        download_monitor_service._client_unreadable_until.clear()
        _settle(db)
        assert _parked_rows(db) == [] and fake.torrents == []


def test_parked_qbt_add_never_touches_a_torrent_another_app_holds(monkeypatch, _quiet_routes):
    token = download_client_service.new_qbt_one_time_tag()
    radarrs = {
        'hash': 'a' * 40, 'name': TITLE, 'tags': ['radarr'], 'category': 'radarr', 'added_on': time.time(),
        'state': 'downloading', 'progress': 0.2,
    }
    fake = FakeQbittorrent(monkeypatch, [radarrs])
    fake.known_tags.add(token)
    _monitor_settings(monkeypatch)

    with SessionLocal() as db:
        dj = _job(db, pending_submission=json.dumps(_qbt_pending(token, hashes=['a' * 40])))
        _cancel(db, dj)
        _settle(db)

        assert _parked_rows(db) == [] and _owned(db, 'a' * 40) is None
    assert fake.torrents[0]['tags'] == ['radarr'] and fake.torrents[0]['category'] == 'radarr'
    assert [name for name, _data in fake.changes] == ['deleteTags']     # only our own leftover tag
    assert fake.one_time_tags() == []


def test_parked_qbt_add_that_never_shows_up_is_dropped_after_the_normal_wait(monkeypatch, _quiet_routes):
    token = download_client_service.new_qbt_one_time_tag()
    fake = FakeQbittorrent(monkeypatch)
    _monitor_settings(monkeypatch)

    with SessionLocal() as db:
        dj = _job(db, pending_submission=json.dumps(_qbt_pending(token, at=time.time() - 7200)))
        _delete_one(db, dj)
        _settle(db)
        # First readable look without it: the wait starts now, however old the add is.
        assert len(_parked_rows(db)) == 1

        monkeypatch.setattr(download_monitor_service, '_SUBMIT_SETTLE_UNKNOWN_SECONDS', 0)
        _settle(db)
        assert _parked_rows(db) == []
        assert db.query(DownloadClientItem).count() == 0
    assert fake.torrents == [] and fake.adds == []


@pytest.mark.parametrize(
    ('action', 'left_in_sabnzbd'),
    [(action, True) for action in _DELETIONS] + [(action, False) for action in _RESETS],
)
def test_sab_download_of_a_deleted_or_reset_job_is_found_and_handled(
    monkeypatch, _quiet_routes, action, left_in_sabnzbd,
):
    fake = FakeSabnzbd(monkeypatch)
    _monitor_settings(monkeypatch, qbt=_qbt(enabled=False), sab=_sab(category='opt-usenet'))

    with SessionLocal() as db:
        dj = _job(db, pending_submission=json.dumps(_sab_pending()))
        action(db, dj)
        db.expire_all()
        assert db.query(DownloadJob).filter(DownloadJob.pending_submission.is_not(None)).count() == 0
        fake.queue = [
            {'nzo_id': 'SABnzbd_nzo_ours', 'filename': TITLE, 'cat': 'opt-usenet', 'percentage': '5', 'status': 'Downloading'},
        ]
        _settle(db)

        assert _parked_rows(db) == []
        record = ownership.get_owned_item(db, 'sabnzbd', 'SABnzbd_nzo_ours')
    if left_in_sabnzbd:
        assert record is not None and len(fake.queue) == 1
        assert [call for call in fake.calls if call.get('name') == 'delete'] == []
    else:
        assert record is None and fake.queue == []
        assert {'mode': 'queue', 'name': 'delete', 'value': 'SABnzbd_nzo_ours', 'del_files': 1} in fake.calls
    assert fake.uploads == []


@pytest.mark.parametrize('queue', [
    # Two new jobs with the release's name: which is ours cannot be told.
    [{'nzo_id': 'SABnzbd_nzo_one', 'filename': TITLE, 'cat': 'opt-usenet'},
     {'nzo_id': 'SABnzbd_nzo_two', 'filename': TITLE, 'cat': 'opt-usenet'}],
    # The same release, grabbed by another app into its own category.
    [{'nzo_id': 'SABnzbd_nzo_radarr', 'filename': TITLE, 'cat': 'radarr'}],
])
def test_parked_sab_upload_acts_on_nothing_it_cannot_be_sure_of(monkeypatch, _quiet_routes, queue):
    fake = FakeSabnzbd(monkeypatch, queue)
    monkeypatch.setattr(download_monitor_service, '_SUBMIT_SETTLE_UNKNOWN_SECONDS', 0)
    _monitor_settings(monkeypatch, qbt=_qbt(enabled=False), sab=_sab(category='opt-usenet'))

    with SessionLocal() as db:
        dj = _job(db, pending_submission=json.dumps(_sab_pending()))
        _cancel(db, dj)
        for _poll in range(2):
            _settle(db)

        assert _parked_rows(db) == []
        assert db.query(DownloadClientItem).count() == 0
    assert len(fake.queue) == len(queue)
    assert [call for call in fake.calls if call.get('name')] == []       # nothing deleted or changed


def test_parked_sab_upload_does_nothing_while_sabnzbd_cannot_be_read(monkeypatch, _quiet_routes):
    fake = FakeSabnzbd(monkeypatch, [{'nzo_id': 'SABnzbd_nzo_ours', 'filename': TITLE, 'cat': 'opt-usenet'}])
    monkeypatch.setattr(download_monitor_service, '_SUBMIT_SETTLE_UNKNOWN_SECONDS', 0)
    _monitor_settings(monkeypatch, qbt=_qbt(enabled=False), sab=_sab(category='opt-usenet'))

    with SessionLocal() as db:
        dj = _job(db, pending_submission=json.dumps(_sab_pending()))
        _cancel(db, dj)
        fake.readable = False
        for _poll in range(3):
            download_monitor_service._client_unreadable_until.clear()
            _settle(db)
        assert len(_parked_rows(db)) == 1 and len(fake.queue) == 1

        fake.readable = True
        download_monitor_service._client_unreadable_until.clear()
        _settle(db)
        assert _parked_rows(db) == [] and fake.queue == []


def test_same_file_searched_again_settles_the_old_add_first_and_does_not_download_twice(monkeypatch, _quiet_routes):
    fetched, hashes = _fetched_torrent()
    token = download_client_service.new_qbt_one_time_tag()
    fake = FakeQbittorrent(monkeypatch)
    searches = _prowlarr(monkeypatch, [TORRENT_RELEASE])
    fetch_calls = _fetch(monkeypatch, fetched)
    _monitor_settings(monkeypatch)

    with SessionLocal() as db:
        deleted = _job(db, pending_submission=json.dumps(_qbt_pending(token, hashes=[hashes['v1']])))
        library_id, source = deleted.library_id, deleted.source_file_path
        _delete_one(db, deleted)

        # The same file is queued for download again before qBittorrent showed the torrent.
        again = DownloadJob(library_id=library_id, source_file_path=source, status=DownloadJobStatus.searching.value)
        db.add(again)
        db.commit()
        for _poll in range(3):
            download_monitor_service._search_not_before.clear()
            _process_searching_jobs(db)
        db.refresh(again)
        assert searches == [] and fetch_calls == [] and fake.adds == []
        assert again.status == DownloadJobStatus.searching.value
        assert again.error_message == 'Waiting for qBittorrent to confirm an earlier download'

        # Now it shows up: it is recorded as ours, and the new job uses it instead of adding it again.
        fake.torrents.append(_our_torrent(token, hashes['v1'], name=TITLE))
        download_monitor_service._search_not_before.clear()
        _process_searching_jobs(db)
        db.refresh(again)

        assert _owned(db, hashes['v1']) is not None and _parked_rows(db) == []
        assert again.download_hash == hashes['v1'] and again.status == DownloadJobStatus.downloading.value
    assert fake.adds == [] and len(fake.torrents) == 1


def test_a_reset_job_searching_again_removes_the_old_download_before_adding_a_new_one(monkeypatch, _quiet_routes):
    fetched, hashes = _fetched_torrent()
    token = download_client_service.new_qbt_one_time_tag()
    fake = FakeQbittorrent(monkeypatch, [_our_torrent(token, 'c' * 40)])
    _prowlarr(monkeypatch, [TORRENT_RELEASE])
    _fetch(monkeypatch, fetched)
    _monitor_settings(monkeypatch)

    with SessionLocal() as db:
        dj = _job(db, pending_submission=json.dumps(_qbt_pending(token, hashes=['c' * 40])))
        _cancel(db, dj)
        dj.status = DownloadJobStatus.searching.value
        db.commit()
        _do_search(db, dj, PROWLARR, _qbt(), _sab(enabled=False))
        db.refresh(dj)

        assert dj.download_hash == hashes['v1'] and _owned(db, hashes['v1']) is not None
        assert _owned(db, 'c' * 40) is None and _parked_rows(db) == []
    assert [t['hash'] for t in fake.torrents] == [hashes['v1']] and len(fake.adds) == 1


def test_the_same_release_for_another_file_also_waits_for_the_old_add(monkeypatch, _quiet_routes):
    fetched, _hashes = _fetched_torrent()
    fake = FakeQbittorrent(monkeypatch)
    _prowlarr(monkeypatch, [TORRENT_RELEASE])
    fetch_calls = _fetch(monkeypatch, fetched)

    with SessionLocal() as db:
        gone = _job(db, pending_submission=json.dumps(_qbt_pending(download_client_service.new_qbt_one_time_tag())))
        gone.source_file_path = '/media/Another Copy/Direct Movie 2025.mkv'
        db.commit()
        library_id = gone.library_id
        _delete_one(db, gone)

        other = DownloadJob(
            library_id=library_id, source_file_path='/media/Direct Movie 2025.mkv',
            status=DownloadJobStatus.searching.value,
        )
        db.add(other)
        db.commit()
        _do_search(db, other, PROWLARR, _qbt(), _sab(enabled=False))
        db.refresh(other)

        assert other.error_message == 'Waiting for qBittorrent to confirm an earlier download'
    assert fetch_calls == [] and fake.adds == []


def test_a_searching_job_whose_library_is_gone_still_has_its_add_settled(monkeypatch):
    token = download_client_service.new_qbt_one_time_tag()
    fake = FakeQbittorrent(monkeypatch, [_our_torrent(token)])
    _monitor_settings(monkeypatch)
    monkeypatch.setattr(download_monitor_service.notification_service, 'enqueue_download_job_failed', lambda _dj: None)

    with SessionLocal() as db:
        dj = _job(db, pending_submission=json.dumps(_qbt_pending(token, hashes=['a' * 40])))
        db.query(LibraryProfile).delete()
        db.query(Library).delete()
        db.commit()
        for _poll in range(2):
            _process_searching_jobs(db)
        db.refresh(dj)

        assert dj.status == DownloadJobStatus.failed.value and dj.pending_submission is None
        assert _owned(db, 'a' * 40) is not None
    assert len(fake.torrents) == 1 and fake.one_time_tags() == []



def test_parked_add_whose_torrent_appears_between_the_two_looks_is_still_ours(monkeypatch, _quiet_routes):
    token = download_client_service.new_qbt_one_time_tag()
    fake = FakeQbittorrent(monkeypatch)
    fake._hidden = [_our_torrent(token)]
    fake.hidden_for_lookups = 1         # not there for the tag lookup, there for the full listing
    fake.known_tags.add(token)
    _monitor_settings(monkeypatch)

    with SessionLocal() as db:
        dj = _job(db, pending_submission=json.dumps(_qbt_pending(token, hashes=['a' * 40])))
        _delete_one(db, dj)
        _settle(db)

        assert _owned(db, 'a' * 40) is not None and _parked_rows(db) == []
    assert len(fake.torrents) == 1 and fake.one_time_tags() == []


@pytest.mark.parametrize('client', ['qbittorrent', 'sabnzbd'])
def test_parked_removal_never_takes_a_download_a_job_is_tracking(monkeypatch, _quiet_routes, client):
    # The add was answered after all and the job was linked to it, although it had been reset meanwhile.
    token = download_client_service.new_qbt_one_time_tag()
    qbt_fake = FakeQbittorrent(monkeypatch, [_our_torrent(token)])
    sab_fake = FakeSabnzbd(monkeypatch, [
        {'nzo_id': 'SABnzbd_nzo_ours', 'filename': TITLE, 'cat': 'opt-usenet', 'percentage': '5', 'status': 'Downloading'},
    ])
    is_qbt = client == 'qbittorrent'
    client_id = 'a' * 40 if is_qbt else 'SABnzbd_nzo_ours'
    _monitor_settings(
        monkeypatch, qbt=_qbt(enabled=is_qbt), sab=_sab(enabled=not is_qbt, category='opt-usenet'),
    )
    monkeypatch.setattr(download_monitor_service, '_process_downloading_jobs', lambda _db: None)

    with SessionLocal() as db:
        pending = _qbt_pending(token, hashes=['a' * 40]) if is_qbt else _sab_pending()
        dj = _job(db, pending_submission=json.dumps(pending))
        _cancel(db, dj)
        dj.status, dj.client_type, dj.download_hash = DownloadJobStatus.downloading.value, client, client_id
        db.commit()
        _settle(db)

        assert _parked_rows(db) == []
        assert ownership.get_owned_item(db, client, client_id) is not None
    assert len(qbt_fake.torrents) == 1 and len(sab_fake.queue) == 1
    assert 'delete' not in [name for name, _data in qbt_fake.changes]
    assert [call for call in sab_fake.calls if call.get('name') == 'delete'] == []


def test_parked_removal_that_fails_is_tried_again_instead_of_forgotten(monkeypatch, _quiet_routes):
    token = download_client_service.new_qbt_one_time_tag()
    fake = FakeQbittorrent(monkeypatch, [_our_torrent(token)])
    fake.fail_delete = True
    _monitor_settings(monkeypatch)

    with SessionLocal() as db:
        dj = _job(db, pending_submission=json.dumps(_qbt_pending(token, hashes=['a' * 40])))
        _cancel(db, dj)
        for _poll in range(2):
            download_monitor_service._search_not_before.clear()
            _settle(db)
        assert len(_parked_rows(db)) == 1 and len(fake.torrents) == 1
        assert _owned(db, 'a' * 40) is not None

        fake.fail_delete = False
        download_monitor_service._search_not_before.clear()
        _settle(db)
        assert _parked_rows(db) == [] and fake.torrents == []


def test_parked_removal_interrupted_after_the_tag_came_off_is_finished_on_the_next_pass(monkeypatch, _quiet_routes):
    token = download_client_service.new_qbt_one_time_tag()
    fake = FakeQbittorrent(monkeypatch, [_our_torrent(token)])
    _monitor_settings(monkeypatch)
    real_ensure = download_client_service.ensure_qbt_share_limits
    interruptions = iter([RuntimeError('stopped right after the tag was removed')])

    def ensure(*args, **kwargs):
        for error in interruptions:
            raise error
        return real_ensure(*args, **kwargs)

    monkeypatch.setattr(download_client_service, 'ensure_qbt_share_limits', ensure)

    with SessionLocal() as db:
        dj = _job(db, pending_submission=json.dumps(_qbt_pending(token, hashes=['a' * 40])))
        _cancel(db, dj)
        download_monitor_service._settle_parked_submissions(db, _qbt(), _sab(enabled=False))
        # Interrupted: the tag is gone, the torrent is still there, and the record still knows which one it is.
        assert fake.one_time_tags() == [] and len(fake.torrents) == 1 and len(_parked_rows(db)) == 1

        download_monitor_service._search_not_before.clear()
        _settle(db)
        assert _parked_rows(db) == [] and fake.torrents == [] and _owned(db, 'a' * 40) is None


@pytest.mark.parametrize(('new_path', 'new_release'), [
    # The same film under another file name, and the indexer now lists the release under another GUID.
    ('/media/Direct Movie 2025.mp4', {**TORRENT_RELEASE, 'guid': 'guid-relisted'}),
    # Another file altogether for which the same release title is picked, under another GUID.
    ('/media/Elsewhere/Direct Movie 2025.mkv', {**TORRENT_RELEASE, 'guid': 'guid-relisted'}),
])
def test_same_title_under_another_path_or_guid_also_waits_for_the_old_add(
    monkeypatch, _quiet_routes, new_path, new_release,
):
    fetched, _hashes = _fetched_torrent()
    fake = FakeQbittorrent(monkeypatch)
    _prowlarr(monkeypatch, [new_release])
    fetch_calls = _fetch(monkeypatch, fetched)

    with SessionLocal() as db:
        gone = _job(db, pending_submission=json.dumps(_qbt_pending(download_client_service.new_qbt_one_time_tag())))
        library_id = gone.library_id
        _delete_one(db, gone)

        other = DownloadJob(library_id=library_id, source_file_path=new_path, status=DownloadJobStatus.searching.value)
        db.add(other)
        db.commit()
        _do_search(db, other, PROWLARR, _qbt(), _sab(enabled=False))
        db.refresh(other)

        assert other.error_message == 'Waiting for qBittorrent to confirm an earlier download'
        assert other.status == DownloadJobStatus.searching.value
    assert fetch_calls == [] and fake.adds == []


def test_an_open_add_on_a_client_that_was_switched_off_is_kept_but_does_not_hold_the_file_up(
    monkeypatch, _quiet_routes,
):
    FakeQbittorrent(monkeypatch)
    sab_fake = FakeSabnzbd(monkeypatch)
    _prowlarr(monkeypatch, [USENET_RELEASE])
    _fetch(monkeypatch, FetchedRelease(kind='nzb', content=NZB))

    with SessionLocal() as db:
        gone = _job(db, pending_submission=json.dumps(_qbt_pending(download_client_service.new_qbt_one_time_tag())))
        library_id, source = gone.library_id, gone.source_file_path
        _delete_one(db, gone)

        again = DownloadJob(library_id=library_id, source_file_path=source, status=DownloadJobStatus.searching.value)
        db.add(again)
        db.commit()
        # qBittorrent has been switched off since; the user moved to SABnzbd.
        _do_search(db, again, PROWLARR, _qbt(enabled=False), _sab(category='opt-usenet'))
        db.refresh(again)

        assert again.client_type == 'sabnzbd' and len(sab_fake.uploads) == 1
        assert len(_parked_rows(db)) == 1          # still on record for when qBittorrent is back



def test_sab_same_file_searched_again_settles_the_old_upload_first_and_does_not_upload_twice(
    monkeypatch, _quiet_routes,
):
    fake = FakeSabnzbd(monkeypatch)
    searches = _prowlarr(monkeypatch, [USENET_RELEASE])
    fetch_calls = _fetch(monkeypatch, FetchedRelease(kind='nzb', content=NZB))
    _monitor_settings(monkeypatch, qbt=_qbt(enabled=False), sab=_sab(category='opt-usenet'))

    with SessionLocal() as db:
        deleted = _job(db, pending_submission=json.dumps(_sab_pending()))
        library_id, source = deleted.library_id, deleted.source_file_path
        _delete_one(db, deleted)

        again = DownloadJob(library_id=library_id, source_file_path=source, status=DownloadJobStatus.searching.value)
        db.add(again)
        db.commit()
        for _poll in range(3):
            download_monitor_service._search_not_before.clear()
            _process_searching_jobs(db)
        db.refresh(again)
        assert searches == [] and fetch_calls == [] and fake.uploads == []
        assert again.error_message == 'Waiting for SABnzbd to confirm an earlier download'

        # The upload did arrive: it is recorded as ours and the new job uses it.
        fake.queue.append(
            {'nzo_id': 'SABnzbd_nzo_ours', 'filename': TITLE, 'cat': 'opt-usenet', 'percentage': '5', 'status': 'Downloading'},
        )
        download_monitor_service._search_not_before.clear()
        _process_searching_jobs(db)
        db.refresh(again)

        assert ownership.get_owned_item(db, 'sabnzbd', 'SABnzbd_nzo_ours') is not None and _parked_rows(db) == []
        assert again.download_hash == 'SABnzbd_nzo_ours'
    assert fake.uploads == [] and len(fake.queue) == 1


@pytest.mark.parametrize('delete', [_delete_one, _delete_all])
def test_an_add_saved_just_as_its_job_is_deleted_is_still_kept_on_record(monkeypatch, _quiet_routes, delete):
    token = download_client_service.new_qbt_one_time_tag()
    fake = FakeSabnzbd(monkeypatch)
    _monitor_settings(monkeypatch, qbt=_qbt(enabled=False), sab=_sab(category='opt-usenet'))
    real_delete = download_monitor_service.delete_download_jobs

    def delete_after_the_monitor_saved_an_add(db, job_ids):
        # The request has already looked at the job; only now does the monitor save the add it is making.
        with SessionLocal() as monitor:
            monitor.query(DownloadJob).update({DownloadJob.pending_submission: json.dumps(_sab_pending(token=token))})
            monitor.commit()
        return real_delete(db, job_ids)

    monkeypatch.setattr(download_monitor_service, 'delete_download_jobs', delete_after_the_monitor_saved_an_add)

    with SessionLocal() as db:
        dj = _job(db)
        assert dj.pending_submission is None        # what the request's session believes
        delete(db, dj)
        assert db.query(DownloadJob).count() == 0 and len(_parked_rows(db)) == 1

        # SABnzbd, which cannot be recovered by a tag, still gets its upload recorded.
        fake.queue = [{'nzo_id': 'SABnzbd_nzo_ours', 'filename': TITLE, 'cat': 'opt-usenet'}]
        _settle(db)
        assert ownership.get_owned_item(db, 'sabnzbd', 'SABnzbd_nzo_ours') is not None and _parked_rows(db) == []


@pytest.mark.parametrize('state', ['paused', 'stopped'])
def test_parked_adds_are_settled_while_the_queue_is_paused_or_stopped(monkeypatch, _quiet_routes, state):
    token = download_client_service.new_qbt_one_time_tag()
    fake = FakeQbittorrent(monkeypatch, [_our_torrent(token)])
    searches = _prowlarr(monkeypatch, [TORRENT_RELEASE])
    _monitor_settings(monkeypatch)

    with SessionLocal() as db:
        dj = _job(db, pending_submission=json.dumps(_qbt_pending(token, hashes=['a' * 40])))
        _cancel(db, dj)
        if state == 'paused':
            monkeypatch.setattr('app.workers.queue.is_queue_paused', lambda: True)
        else:
            monkeypatch.setattr(download_monitor_service, '_download_queue_stopped', True)
        _settle(db)
        db.refresh(dj)

        assert _parked_rows(db) == [] and fake.torrents == []     # the cancelled download does not keep running
        assert dj.status == DownloadJobStatus.pending.value and searches == []   # and nothing is searched


@pytest.mark.parametrize('ended_as', ['failed', 'waiting_encode', 'fallback_queued', 'complete'])
def test_an_open_add_left_on_a_job_that_has_ended_holds_up_a_new_job_for_the_same_file(
    monkeypatch, _quiet_routes, ended_as,
):
    fetched, hashes = _fetched_torrent()
    token = download_client_service.new_qbt_one_time_tag()
    fake = FakeQbittorrent(monkeypatch)
    _prowlarr(monkeypatch, [TORRENT_RELEASE])
    fetch_calls = _fetch(monkeypatch, fetched)

    with SessionLocal() as db:
        ended = _job(
            db, status=ended_as, pending_submission=json.dumps(_qbt_pending(token, hashes=[hashes['v1']])),
        )
        again = DownloadJob(
            library_id=ended.library_id, source_file_path='/media/Direct Movie 2025.mp4',
            status=DownloadJobStatus.searching.value,
        )
        db.add(again)
        db.commit()
        _do_search(db, again, PROWLARR, _qbt(), _sab(enabled=False))
        db.refresh(again)
        db.refresh(ended)

        assert again.error_message == 'Waiting for qBittorrent to confirm an earlier download'
        assert fetch_calls == [] and fake.adds == []
        assert ended.pending_submission is None and ended.status == ended_as and len(_parked_rows(db)) == 1

        # When it shows up it is recorded as ours and left in the client, as for any ended job.
        fake.torrents.append(_our_torrent(token, hashes['v1']))
        download_monitor_service._settle_parked_submissions(db, _qbt(), _sab(enabled=False))
        assert _owned(db, hashes['v1']) is not None and _parked_rows(db) == []
    assert fake.adds == [] and len(fake.torrents) == 1 and fake.one_time_tags() == []


@pytest.mark.parametrize('client', ['qbittorrent', 'sabnzbd'])
def test_parked_add_survives_a_restart_with_startup_recovery(monkeypatch, _quiet_routes, client):
    token = download_client_service.new_qbt_one_time_tag()
    is_qbt = client == 'qbittorrent'
    qbt_fake = FakeQbittorrent(monkeypatch, [_our_torrent(token)])
    sab_fake = FakeSabnzbd(monkeypatch, [
        {'nzo_id': 'SABnzbd_nzo_ours', 'filename': TITLE, 'cat': 'opt-usenet', 'percentage': '5', 'status': 'Downloading'},
    ])
    _monitor_settings(
        monkeypatch, qbt=_qbt(enabled=is_qbt), sab=_sab(enabled=not is_qbt, category='opt-usenet'),
    )

    with SessionLocal() as db:
        pending = _qbt_pending(token, hashes=['a' * 40]) if is_qbt else _sab_pending()
        dj = _job(db, pending_submission=json.dumps(pending))
        _cancel(db, dj)
        # A job that is tracking something else, so startup recovery has work to do.
        other_id = HASH_OTHER if is_qbt else 'SABnzbd_nzo_other'
        ownership.record_owned_item(db, client, other_id, category='optimizarr')
        db.add(DownloadJob(
            library_id=dj.library_id, source_file_path='/media/Unrelated 2019.mkv',
            status=DownloadJobStatus.downloading.value, client_type=client, download_hash=other_id,
            release_name='Unrelated.2019.1080p.WEB-DL', download_started_at=datetime.now(UTC),
        ))
        db.commit()
    qbt_fake.torrents.append({
        'hash': HASH_OTHER, 'name': 'Unrelated.2019.1080p.WEB-DL', 'tags': ['optimizarr'], 'category': 'optimizarr',
        'added_on': 500, 'state': 'downloading', 'progress': 0.4,
    })
    sab_fake.queue.append({
        'nzo_id': 'SABnzbd_nzo_other', 'filename': 'Unrelated.2019.1080p.WEB-DL', 'cat': 'opt-usenet',
        'percentage': '40', 'status': 'Downloading',
    })

    # Restart: everything held in memory is gone, and startup recovery runs first.
    for state in (
        download_monitor_service._client_unreadable_until, download_monitor_service._search_not_before,
        download_monitor_service._pending_settle_retry_at, download_monitor_service._categorized_qbt_job_ids,
        download_monitor_service._categorized_sab_job_ids,
    ):
        state.clear()
    with SessionLocal() as db:
        download_monitor_service.run_download_startup_recovery(db)
        assert len(_parked_rows(db)) == 1           # recovery leaves it for the settle loop
        _settle(db)

        assert _parked_rows(db) == []
        assert ownership.get_owned_item(db, client, 'a' * 40 if is_qbt else 'SABnzbd_nzo_ours') is None
        assert ownership.get_owned_item(db, client, other_id) is not None
    # The cancelled job's download is removed; the unrelated tracked one is untouched.
    if is_qbt:
        assert [t['hash'] for t in qbt_fake.torrents] == [HASH_OTHER]
    else:
        assert [slot['nzo_id'] for slot in sab_fake.queue] == ['SABnzbd_nzo_other']


# ─────────────────────────────────────────────────────────────────────────────
# 9. A qBittorrent too old to take tags with a new torrent
# ─────────────────────────────────────────────────────────────────────────────

TOO_OLD = 'qBittorrent is too old; update to 4.3.2 or newer'


@pytest.mark.parametrize(('version', 'too_old'), [
    ('2.6.1', True), ('2.5', True), ('2.2.0', True), ('1.9.9', True),
    ('2.6.2', False), ('2.6.10', False), ('2.7.0', False), ('2.8.3', False),
    ('2.11.2', False), ('2.11', False), ('v2.9.3', False), ('3.0', False),
])
def test_web_api_version_parts_are_compared_as_numbers(version, too_old):
    parsed = download_client_service.parse_qbt_webapi_version(version)
    assert download_client_service.qbt_webapi_version_is_too_old(parsed) is too_old


def test_web_api_version_2_11_is_newer_than_2_8():
    parse = download_client_service.parse_qbt_webapi_version
    assert parse('2.11') > parse('2.8') and parse('2.11.2') > parse('2.8.19')
    assert parse('') is None and parse('Forbidden') is None and parse('2.x') is None


@pytest.mark.parametrize('version', ['2.6.1', '2.2.1', '2.0'])
def test_too_old_qbittorrent_gets_no_fetch_and_no_add_and_the_job_waits_with_a_clear_message(monkeypatch, version):
    fake = FakeQbittorrent(monkeypatch)
    fake.webapi_version = version
    searches = _prowlarr(monkeypatch, [TORRENT_RELEASE])
    fetched, _hashes = _fetched_torrent()
    fetch_calls = _fetch(monkeypatch, fetched)
    monkeypatch.setattr(
        download_monitor_service, '_fallback_to_encode', lambda *_a, **_k: pytest.fail('must wait, not encode'),
    )

    with SessionLocal() as db:
        dj = _job(db)
        _poll_search(db, dj, _qbt(), _sab(enabled=False), polls=3)

        assert dj.status == DownloadJobStatus.searching.value and dj.error_message == TOO_OLD
        assert not dj.failed_release_keys and dj.pending_submission is None
        assert dj.id in download_monitor_service._search_not_before     # waiting, not polling Prowlarr
    assert searches == [] and fetch_calls == [] and fake.adds == []


def test_qbittorrent_from_the_first_version_with_tags_on_add_is_used(monkeypatch):
    fake = FakeQbittorrent(monkeypatch)
    fake.webapi_version = '2.6.2'
    db, dj, _calls = _submit_torrent(monkeypatch, fake)

    assert len(fake.adds) == 1 and dj.status == DownloadJobStatus.downloading.value
    db.close()


def test_unreadable_web_api_version_is_treated_as_an_unreachable_client(monkeypatch):
    fake = FakeQbittorrent(monkeypatch)
    fake.webapi_version = None
    searches = _prowlarr(monkeypatch, [TORRENT_RELEASE])
    fetched, _hashes = _fetched_torrent()
    fetch_calls = _fetch(monkeypatch, fetched)

    with SessionLocal() as db:
        dj = _job(db)
        _poll_search(db, dj, _qbt(), _sab(enabled=False), polls=2)

        assert dj.status == DownloadJobStatus.searching.value
        assert dj.error_message == 'qBittorrent unreachable; will retry'
        assert download_monitor_service._client_is_waiting('qbittorrent')
    assert searches == [] and fetch_calls == [] and fake.adds == []


def test_sabnzbd_is_used_when_qbittorrent_is_too_old(monkeypatch):
    # Usenet is preferred anyway when both have the release; what matters here is
    # that a too-old qBittorrent does not stop the job from using SABnzbd.
    qbt_fake = FakeQbittorrent(monkeypatch)
    qbt_fake.webapi_version = '2.5.1'
    sab_fake = FakeSabnzbd(monkeypatch)
    _prowlarr(monkeypatch, [TORRENT_RELEASE, USENET_RELEASE])
    fetch_calls = _fetch(monkeypatch, FetchedRelease(kind='nzb', content=NZB))

    with SessionLocal() as db:
        dj = _job(db)
        _poll_search(db, dj, _qbt(), _sab(category='opt-usenet'))

        assert dj.client_type == 'sabnzbd' and dj.download_hash == 'SABnzbd_nzo_new1'
    assert qbt_fake.adds == [] and len(sab_fake.uploads) == 1
    assert [call['protocol'] for call in fetch_calls] == ['usenet']


def test_too_old_qbittorrent_with_nothing_on_usenet_waits_instead_of_giving_up(monkeypatch):
    qbt_fake = FakeQbittorrent(monkeypatch)
    qbt_fake.webapi_version = '2.5.1'
    sab_fake = FakeSabnzbd(monkeypatch)
    _prowlarr(monkeypatch, [TORRENT_RELEASE])
    fetch_calls = _fetch(monkeypatch, FetchError('must not be fetched'))
    monkeypatch.setattr(
        download_monitor_service, '_fallback_to_encode', lambda *_a, **_k: pytest.fail('must wait, not encode'),
    )

    with SessionLocal() as db:
        dj = _job(db)
        _poll_search(db, dj, _qbt(), _sab(category='opt-usenet'))
        assert dj.status == DownloadJobStatus.searching.value and dj.error_message == TOO_OLD
    assert fetch_calls == [] and qbt_fake.adds == [] and sab_fake.uploads == []


@pytest.mark.parametrize(('version', 'warned'), [('2.6.1', True), ('2.6.2', False), ('2.11.2', False), (None, False)])
def test_connection_test_warns_about_a_too_old_qbittorrent(monkeypatch, version, warned):
    fake = FakeQbittorrent(monkeypatch)
    fake.webapi_version = version
    result = download_client_service.test_qbt_connection(_qbt())

    assert result['success'] is True
    assert (TOO_OLD in str(result.get('warning') or '')) is warned


# ─────────────────────────────────────────────────────────────────────────────
# 10. Release GUIDs are never stored
# ─────────────────────────────────────────────────────────────────────────────

PASSKEY = 'PASSKEY0123456789'
GUID_WITH_PASSKEY = f'https://indexer.example/details/42?passkey={PASSKEY}'
RELEASE_WITH_PASSKEY_GUID = {**TORRENT_RELEASE, 'guid': GUID_WITH_PASSKEY}


def _everything_stored(db):
    """Every text column of every download-related row, as one string."""
    from sqlalchemy import text

    stored = []
    for table in ('download_jobs', 'download_client_items', 'download_open_submissions'):
        try:
            stored.extend(str(tuple(row)) for row in db.execute(text(f'SELECT * FROM {table}')).fetchall())
        except Exception:
            db.rollback()
    return '\n'.join(stored)


def test_a_failed_release_is_remembered_by_the_hash_of_its_guid(monkeypatch, caplog):
    FakeQbittorrent(monkeypatch)
    _prowlarr(monkeypatch, [RELEASE_WITH_PASSKEY_GUID])
    fetch_calls = _fetch(monkeypatch, FetchError('no torrent'))

    with SessionLocal() as db, caplog.at_level(logging.DEBUG):
        dj = _job(db)
        _do_search(db, dj, PROWLARR, _qbt(max_download_retries=3), _sab(enabled=False))
        db.refresh(dj)

        assert json.loads(dj.failed_release_keys) == [_guid_key(GUID_WITH_PASSKEY)]
        assert PASSKEY not in _everything_stored(db)
        assert PASSKEY not in routes.DownloadJobResponse.from_orm(dj).model_dump_json()

        # It is still skipped the next time, although only its hash is known.
        monkeypatch.setattr(download_monitor_service, '_fallback_to_encode', lambda *_a, **_k: None)
        _do_search(db, dj, PROWLARR, _qbt(max_download_retries=3), _sab(enabled=False))
    assert len(fetch_calls) == 1
    assert PASSKEY not in caplog.text


def test_the_submission_record_and_the_tracked_job_hold_only_the_hash_of_the_guid(monkeypatch, caplog):
    fake = FakeQbittorrent(monkeypatch)
    _prowlarr(monkeypatch, [RELEASE_WITH_PASSKEY_GUID])
    fetched, _hashes = _fetched_torrent()
    _fetch(monkeypatch, fetched)
    stored_at_add = []
    real_add = download_client_service.add_qbt_torrent

    def spying_add(settings, **kwargs):
        with SessionLocal() as other:
            stored_at_add.append(_everything_stored(other))
        return real_add(settings, **kwargs)

    monkeypatch.setattr(download_client_service, 'add_qbt_torrent', spying_add)

    with SessionLocal() as db, caplog.at_level(logging.DEBUG):
        dj = _job(db)
        _do_search(db, dj, PROWLARR, _qbt(), _sab(enabled=False))
        db.refresh(dj)

        assert dj.status == DownloadJobStatus.downloading.value
        assert dj.selected_release_key == _guid_key(GUID_WITH_PASSKEY)
        assert PASSKEY not in _everything_stored(db)
        assert PASSKEY not in routes.DownloadJobResponse.from_orm(dj).model_dump_json()
    assert len(fake.adds) == 1
    assert _guid_key(GUID_WITH_PASSKEY) in stored_at_add[0] and PASSKEY not in stored_at_add[0]
    assert PASSKEY not in caplog.text


def test_stored_guids_are_converted_once_at_startup_and_failed_releases_stay_skipped(monkeypatch):
    from app.core import database

    FakeQbittorrent(monkeypatch)
    _prowlarr(monkeypatch, [RELEASE_WITH_PASSKEY_GUID])
    fetch_calls = _fetch(monkeypatch, FetchError('must not be fetched: it failed before the update'))
    monkeypatch.setattr(download_monitor_service, '_fallback_to_encode', lambda *_a, **_k: None)
    raw_key = f'guid:{GUID_WITH_PASSKEY}'
    token = download_client_service.new_qbt_one_time_tag()

    with SessionLocal() as db:
        # Rows as the previous version wrote them.
        searching = _job(db, failed_release_keys=json.dumps([raw_key, 'protocol:usenet', 'title:x:idx:1:proto:torrent']))
        tracked = DownloadJob(
            library_id=searching.library_id, source_file_path='/media/Other 2020.mkv',
            status=DownloadJobStatus.downloading.value, selected_release_key=raw_key,
            pending_submission=json.dumps(_qbt_pending(token, release={'title': TITLE, 'key': raw_key})),
        )
        db.add(tracked)
        db.commit()
        searching_id, tracked_id = searching.id, tracked.id

    database.init_db()
    with SessionLocal() as db:
        after_first = _everything_stored(db)
    database.init_db()                       # safe to repeat: nothing changes the second time

    hashed = _guid_key(GUID_WITH_PASSKEY)
    with SessionLocal() as db:
        assert _everything_stored(db) == after_first and PASSKEY not in after_first
        searching, tracked = db.get(DownloadJob, searching_id), db.get(DownloadJob, tracked_id)
        assert json.loads(searching.failed_release_keys) == sorted(
            [hashed, 'protocol:usenet', 'title:x:idx:1:proto:torrent'],
        )
        assert tracked.selected_release_key == hashed
        pending = json.loads(tracked.pending_submission)
        assert pending['release']['key'] == hashed and pending['token'] == token

        _do_search(db, searching, PROWLARR, _qbt(), _sab(enabled=False))
    assert fetch_calls == []                 # the release that failed before the update is still skipped


# ─────────────────────────────────────────────────────────────────────────────
# 11. SABnzbd: "not there" and "could not look" are different answers
# ─────────────────────────────────────────────────────────────────────────────

def test_sab_release_lookup_tells_not_there_from_could_not_look(monkeypatch):
    fake = FakeSabnzbd(monkeypatch, [{'nzo_id': 'SABnzbd_nzo_there', 'filename': TITLE, 'cat': 'radarr'}])
    assert download_client_service.find_sab_nzo_for_release(_sab(), TITLE) == 'SABnzbd_nzo_there'
    assert download_client_service.find_sab_nzo_for_release(_sab(), 'Some.Other.Film.1999.1080p') == ''

    fake.readable = False
    assert download_client_service.find_sab_nzo_for_release(_sab(), TITLE) is None

    monkeypatch.setattr(
        download_client_service, '_sab_api', lambda _s, **_p: {'status': False, 'error': 'API Key Incorrect'},
    )
    assert download_client_service.find_sab_nzo_for_release(_sab(), TITLE) is None


def test_a_lookup_that_fails_before_an_upload_means_no_fetch_and_no_upload(monkeypatch):
    fake = FakeSabnzbd(monkeypatch)
    _prowlarr(monkeypatch, [USENET_RELEASE])
    fetch_calls = _fetch(monkeypatch, FetchedRelease(kind='nzb', content=NZB))
    looked = []
    real_lookup = download_client_service.find_sab_nzo_for_release

    def lookup_while_sabnzbd_is_down(settings, name, **kwargs):
        # SABnzbd answered the listing a moment ago and stops answering now.
        looked.append(name)
        fake.readable = False
        try:
            return real_lookup(settings, name, **kwargs)
        finally:
            fake.readable = True

    monkeypatch.setattr(download_client_service, 'find_sab_nzo_for_release', lookup_while_sabnzbd_is_down)

    with SessionLocal() as db:
        dj = _job(db)
        _do_search(db, dj, PROWLARR, _qbt(enabled=False), _sab(category='opt-usenet', max_download_retries=3))
        db.refresh(dj)

        assert looked == [TITLE]
        assert dj.status == DownloadJobStatus.searching.value
        assert dj.error_message == 'SABnzbd unreachable; will retry'
        assert not dj.failed_release_keys and dj.pending_submission is None
        # The existing client-down wait is on: nothing is searched for meanwhile.
        assert download_monitor_service._client_is_waiting('sabnzbd')
    assert fetch_calls == [] and fake.uploads == []


def test_a_failed_lookup_for_a_missing_sab_job_does_not_send_the_job_off_to_search_again(monkeypatch):
    fake = FakeSabnzbd(monkeypatch)
    monkeypatch.setattr(download_client_service, 'find_sab_nzo_for_release', lambda _s, _name, **_kwargs: None)
    monkeypatch.setattr(
        download_monitor_service, '_retry_failed_download', lambda *_a, **_k: pytest.fail('must wait, not search again'),
    )
    monkeypatch.setattr(
        download_monitor_service, '_fallback_to_encode', lambda *_a, **_k: pytest.fail('must wait, not encode'),
    )

    with SessionLocal() as db:
        ownership.record_owned_item(db, 'sabnzbd', 'SABnzbd_nzo_ours', category='opt-usenet')
        dj = _job(
            db, status=DownloadJobStatus.downloading.value, client_type='sabnzbd', download_hash='SABnzbd_nzo_ours',
            release_name=TITLE, download_started_at=datetime(2020, 1, 1, tzinfo=UTC),
        )
        _check_download_progress(db, dj, _qbt(enabled=False), _sab(category='opt-usenet'))
        db.refresh(dj)

        assert dj.status == DownloadJobStatus.downloading.value and dj.download_hash == 'SABnzbd_nzo_ours'
    assert fake.uploads == []


def test_too_old_qbittorrent_with_only_a_doubtful_usenet_match_waits_too(monkeypatch):
    qbt_fake = FakeQbittorrent(monkeypatch)
    qbt_fake.webapi_version = '2.5.1'
    sab_fake = FakeSabnzbd(monkeypatch)
    _prowlarr(monkeypatch, [TORRENT_RELEASE, {**USENET_RELEASE, 'title': 'Direct.Movie.1080p.WEB-DL'}])
    fetch_calls = _fetch(monkeypatch, FetchError('must not be fetched'))
    monkeypatch.setattr(
        download_monitor_service, '_fallback_to_encode', lambda *_a, **_k: pytest.fail('must wait, not encode'),
    )

    with SessionLocal() as db:
        dj = _job(db)
        _poll_search(db, dj, _qbt(), _sab(category='opt-usenet'))
        assert dj.status == DownloadJobStatus.searching.value and dj.error_message == TOO_OLD
    assert fetch_calls == [] and qbt_fake.adds == [] and sab_fake.uploads == []


def test_a_malformed_stored_guid_cannot_stop_the_conversion():
    from app.core.release_keys import protect_release_key

    assert protect_release_key('guid:\ud800broken').startswith('guid-sha256:')

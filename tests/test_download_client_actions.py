"""What the user can do to a download that is in the client: pause, resume, remove."""
from datetime import UTC, datetime, timedelta
import logging
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.database import SessionLocal
from app.main import app
from app.models.download_client_item import DownloadClientItem
from app.models.download_job import DownloadJob
from app.models.library import Library, LibraryProfile
from app.services import download_client_service as clients
from app.services import download_monitor_service as monitor
from app.services import download_ownership_service as ownership
from app.services import prowlarr_service, release_fetch_service
from app.services.realtime_service import broker

HASH = 'c' * 40
NZO = 'SABnzbd_nzo_actions'
SECRET = 'https://indexer.example/dl?apikey=SECRETKEY'


class FakeQbt:
    """qBittorrent's Web API for one torrent. ``version`` 4 only knows pause/resume."""

    def __init__(self, monkeypatch):
        self.torrent = {'hash': HASH, 'name': 'A.Movie', 'state': 'downloading', 'progress': 0.4, 'tags': '', 'category': 'optimizarr'}
        self.version = 5
        self.readable = True
        self.refuse = False
        self.posts = []
        monkeypatch.setattr(clients, '_qbt_session', self._session)
        monkeypatch.setattr(clients, 'get_or_create_qbt_settings', lambda _db: self.settings)
        self.settings = SimpleNamespace(enabled=True, category='optimizarr', max_download_retries=1)

    def _session(self, _settings):
        if not self.readable:
            raise httpx.ConnectError(f'down {SECRET}')
        return self

    def _answer(self, status, payload=None):
        return httpx.Response(status, json=payload, request=httpx.Request('GET', 'http://qbt/'))

    def get(self, path, params=None):
        assert path == '/api/v2/torrents/info'
        found = self.torrent and (params or {}).get('hashes', self.torrent['hash']) == self.torrent['hash']
        return self._answer(200, [self.torrent] if found else [])

    def post(self, path, data=None):
        name = path.rsplit('/', 1)[1]
        known = {'stop', 'start', 'delete'} if self.version >= 5 else {'pause', 'resume', 'delete'}
        if name not in known:
            return self._answer(404)
        if self.refuse:
            return self._answer(500)
        self.posts.append((name, data))
        if name == 'delete':
            self.torrent = None
        else:
            self.torrent['state'] = ('stoppedDL' if self.version >= 5 else 'pausedDL') if name in {'stop', 'pause'} else 'downloading'
        return self._answer(200)


class FakeSab:
    def __init__(self, monkeypatch):
        self.slots = [
            {'nzo_id': NZO, 'filename': 'A.Movie', 'status': 'Downloading', 'percentage': '40', 'mbps': '5', 'cat': 'optimizarr'},
            {'nzo_id': 'SABnzbd_nzo_other', 'filename': 'B', 'status': 'Queued', 'percentage': '0', 'cat': 'radarr'},
        ]
        self.history = []
        self.readable = True
        self.confirm = {'status': True}
        self.calls = []
        self.settings = SimpleNamespace(enabled=True, category='optimizarr', max_download_retries=1)
        monkeypatch.setattr(clients, '_sab_api', self._api)
        monkeypatch.setattr(clients, 'get_or_create_sab_settings', lambda _db: self.settings)

    def _api(self, _settings, **params):
        if not self.readable:
            raise clients.SabApiError('SABnzbd request failed (ConnectError)')
        if 'name' not in params:
            return {params['mode']: {'slots': self.slots if params['mode'] == 'queue' else self.history}}
        self.calls.append(params)
        if params['name'] == 'delete':
            self.slots = [slot for slot in self.slots if slot['nzo_id'] != params['value']]
        return self.confirm


@pytest.fixture
def qbt(monkeypatch):
    return FakeQbt(monkeypatch)


@pytest.fixture
def sab(monkeypatch):
    return FakeSab(monkeypatch)


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    """Nothing here may search, fetch or submit; ownership starts empty."""
    for module, name in (
        (release_fetch_service, 'fetch_release'), (clients, 'add_qbt_torrent'), (clients, 'add_sab_nzb'),
        (monitor, '_do_search'), (monitor, '_retry_failed_download'), (monitor, '_fallback_to_encode'),
    ):
        monkeypatch.setattr(module, name, lambda *_a, _name=name, **_k: pytest.fail(f'{_name} must not be called'))
    monkeypatch.setattr(prowlarr_service, 'get_or_create_prowlarr_settings', lambda _db: SimpleNamespace(enabled=False))
    with SessionLocal() as db:
        db.query(DownloadClientItem).filter(DownloadClientItem.client_id.in_([HASH, NZO])).delete()
        db.query(DownloadJob).filter(DownloadJob.download_hash.in_([HASH, NZO])).delete()
        db.commit()


def _job(status, client='qbittorrent', *, owned=True, **fields):
    client_id = HASH if client == 'qbittorrent' else NZO
    with SessionLocal() as db:
        library = Library(name='Actions', path=f'/media/actions-{uuid4().hex}', enabled=True)
        db.add(library)
        db.commit()
        db.add(LibraryProfile(library_id=library.id, download_enabled=True, download_timeout_minutes=60))
        dj = DownloadJob(**{
            'library_id': library.id, 'source_file_path': '/media/actions/A Movie (2020).mkv', 'status': status,
            'client_type': client, 'download_hash': client_id, 'progress_percent': 40, 'release_name': 'A.Movie', **fields,
        })
        db.add(dj)
        db.commit()
        if owned:
            ownership.record_owned_item(db, client, client_id)
        return dj.id


def _row(job_id):
    with SessionLocal() as db:
        dj = db.get(DownloadJob, job_id)
        return dj and (dj.status, dj.download_hash)


def _post(path):
    with TestClient(app) as client:
        return client.post(path)


# ─────────────────────────────────────────────────────────────────────────────
# Pause and resume
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('version, names', [(5, ['stop', 'start']), (4, ['pause', 'resume'])])
def test_pause_and_resume_a_torrent(monkeypatch, qbt, sab, version, names):
    qbt.version = version
    job_id = _job('downloading')
    published = []
    monkeypatch.setattr(broker, 'publish', lambda kind, payload: published.append((kind, payload.get('status'))))

    paused = _post(f'/download-jobs/{job_id}/pause')
    assert (paused.status_code, paused.json()['status']) == (200, 'paused')
    assert _row(job_id) == ('paused', HASH)
    resumed = _post(f'/download-jobs/{job_id}/resume')
    assert (resumed.status_code, resumed.json()['status']) == (200, 'queued')

    assert qbt.posts == [(name, {'hashes': HASH}) for name in names]
    assert [status for kind, status in published if kind == 'download_job_update'] == ['paused', 'queued']


def test_pause_and_resume_a_sab_job(qbt, sab):
    job_id = _job('queued', 'sabnzbd')
    assert _post(f'/download-jobs/{job_id}/pause').json()['status'] == 'paused'
    sab.slots[0]['status'] = 'Paused'
    assert _post(f'/download-jobs/{job_id}/resume').json()['status'] == 'queued'
    assert sab.calls == [{'mode': 'queue', 'name': name, 'value': NZO} for name in ('pause', 'resume')]


@pytest.mark.parametrize('status, action, fields', [
    *[(status, 'pause', {}) for status in (
        'pending', 'checking', 'searching', 'paused', 'repairing', 'unpacking', 'moving', 'importing', 'needs_review',
        'complete', 'file_deleted', 'failed', 'timed_out', 'waiting_encode', 'fallback_queued',
    )],
    *[(status, 'resume', {}) for status in ('queued', 'downloading', 'stalled', 'complete', 'failed')],
    ('downloading', 'pause', {'download_hash': None}),
])
def test_other_states_answer_409(qbt, sab, status, action, fields):
    job_id = _job(status, **fields)
    response = _post(f'/download-jobs/{job_id}/{action}')
    assert response.status_code == 409
    assert _row(job_id)[0] == status
    assert qbt.posts == []


@pytest.mark.parametrize('client', ['qbittorrent', 'sabnzbd'])
@pytest.mark.parametrize('status, action', [('downloading', 'pause'), ('paused', 'resume')])
def test_nothing_happens_while_the_client_cannot_be_read(qbt, sab, caplog, client, status, action):
    job_id = _job(status, client, selected_release_key=SECRET)
    qbt.readable = sab.readable = False
    with caplog.at_level(logging.DEBUG, logger=clients.__name__):
        response = _post(f'/download-jobs/{job_id}/{action}')
        assert clients.set_qbt_torrent_paused(qbt.settings, HASH, paused=True) is False
        assert clients.set_sab_job_paused(sab.settings, NZO, paused=True) is False
    assert response.status_code == 502
    assert 'could not be read' in response.json()['detail']
    assert 'SECRETKEY' not in response.text
    assert not [r for r in caplog.records if r.getMessage().startswith('qBittorrent: failed') and 'SECRETKEY' in r.getMessage()]
    assert _row(job_id)[0] == status
    assert qbt.posts == [] and sab.calls == []


@pytest.mark.parametrize('client', ['qbittorrent', 'sabnzbd'])
@pytest.mark.parametrize('status, action', [('downloading', 'pause'), ('paused', 'resume')])
def test_a_borrowed_download_is_not_paused_or_resumed(qbt, sab, client, status, action):
    job_id = _job(status, client, owned=False)
    sab.slots[0]['cat'] = 'radarr'
    response = _post(f'/download-jobs/{job_id}/{action}')
    assert response.status_code == 409
    assert 'added itself' in response.json()['detail']
    assert _row(job_id)[0] == status
    assert qbt.posts == [] and sab.calls == []


@pytest.mark.parametrize('state, progress', [('uploading', 1.0), ('stalledUP', 1.0), ('checkingUP', 0.5), ('downloading', 1.0)])
def test_a_finished_torrent_is_never_stopped_from_seeding(qbt, sab, state, progress):
    job_id = _job('downloading')
    qbt.torrent.update(state=state, progress=progress)
    assert _post(f'/download-jobs/{job_id}/pause').status_code == 409
    assert clients.set_qbt_torrent_paused(qbt.settings, HASH, paused=True) is False
    assert qbt.posts == []


def test_an_unconfirmed_pause_changes_nothing(qbt, sab):
    qbt.refuse = True
    torrent_job = _job('downloading')
    assert _post(f'/download-jobs/{torrent_job}/pause').status_code == 502
    assert _row(torrent_job)[0] == 'downloading'
    sab_job = _job('downloading', 'sabnzbd')
    for answer in ({'status': False}, {}, {'status': True, 'error': 'x'}):
        sab.confirm = answer
        assert _post(f'/download-jobs/{sab_job}/pause').status_code == 502
    assert _row(sab_job)[0] == 'downloading'


def test_only_exactly_one_client_item_is_ever_named(qbt, sab):
    for not_one in ('all', '', f'{HASH}|{"d" * 40}'):
        assert clients.set_qbt_torrent_paused(qbt.settings, not_one, paused=True) is False
        assert clients.set_sab_job_paused(sab.settings, not_one, paused=True) is False
    sab.slots.append(dict(sab.slots[0]))
    assert clients.set_sab_job_paused(sab.settings, NZO, paused=True) is False
    assert qbt.posts == [] and sab.calls == []


def test_a_job_that_moved_on_meanwhile_is_not_overwritten(monkeypatch, qbt, sab):
    job_id = _job('downloading')

    def confirm(*_args, **_kwargs):
        with SessionLocal() as db:
            db.get(DownloadJob, job_id).status = 'importing'
            db.commit()
        return True

    monkeypatch.setattr(clients, 'set_qbt_torrent_paused', confirm)
    assert _post(f'/download-jobs/{job_id}/pause').json()['status'] == 'importing'


# ─────────────────────────────────────────────────────────────────────────────
# A paused download is left in peace
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('client, version', [('qbittorrent', 5), ('qbittorrent', 4), ('sabnzbd', None)])
def test_a_paused_download_never_times_out(monkeypatch, qbt, sab, client, version):
    monkeypatch.setattr(clients, 'tag_qbt_torrent', lambda *_a, **_k: True)
    job_id = _job('paused', client, download_started_at=datetime.now(UTC) - timedelta(days=3))
    qbt.torrent['state'] = 'stoppedDL' if version == 5 else 'pausedDL'
    sab.slots[0]['status'] = 'Paused'
    with SessionLocal() as db:
        monitor._check_download_progress(db, db.get(DownloadJob, job_id), qbt.settings, sab.settings)
    assert _row(job_id) == ('paused', HASH if client == 'qbittorrent' else NZO)
    with SessionLocal() as db:
        started = db.get(DownloadJob, job_id).download_started_at.replace(tzinfo=UTC)
    assert datetime.now(UTC) - started < timedelta(minutes=1)
    assert qbt.posts == [] and sab.calls == []


@pytest.mark.parametrize('state, slow_limit', [('stoppedDL', '0'), ('pausedDL', '1000'), ('stalledDL', '0'), ('metaDL', '0')])
def test_a_paused_download_gets_no_strikes(monkeypatch, qbt, sab, state, slow_limit):
    for name in ('STALLED', 'METADATA', 'SLOW'):
        monkeypatch.setenv(f'OPTIMIZARR_QBT_{name}_MAX_STRIKES', '1')
    monkeypatch.setattr(
        monitor, '_qbt_settings_int',
        lambda _s, attr, *_a, **_k: int(slow_limit) if attr == 'qbt_slow_min_speed_bps' else 1,
    )
    job_id = _job('paused')
    qbt.torrent['state'] = state
    with SessionLocal() as db:
        assert monitor._cleanup_stale_qbt_torrents(db, qbt.settings, force=True) == 0
    assert _row(job_id) == ('paused', HASH)
    assert qbt.posts == []


def test_a_torrent_stopped_before_the_job_says_paused_gets_no_strikes(monkeypatch, qbt, sab):
    monkeypatch.setattr(monitor, '_qbt_settings_int', lambda _s, attr, *_a, **_k: 0 if 'speed' in attr else 1)
    _job('downloading')
    qbt.torrent['state'] = 'stoppedDL'
    with SessionLocal() as db:
        assert monitor._cleanup_stale_qbt_torrents(db, qbt.settings, force=True) == 0
    assert qbt.posts == []


# ─────────────────────────────────────────────────────────────────────────────
# Remove a failed download from the client as well
# ─────────────────────────────────────────────────────────────────────────────

ENDED = ['failed', 'timed_out']


def _remove(job_id, flag=True):
    with TestClient(app) as client:
        return client.delete(f'/download-jobs/{job_id}' + ('?remove_from_client=true' if flag else ''))


def test_a_plain_remove_never_touches_the_client(qbt, sab):
    job_id = _job('failed')
    response = _remove(job_id, flag=False)
    assert (response.status_code, response.content) == (204, b'')
    assert _row(job_id) is None
    assert qbt.posts == []


@pytest.mark.parametrize('status', ENDED)
def test_an_unfinished_own_torrent_is_deleted_with_its_files(qbt, sab, status):
    job_id = _job(status)
    response = _remove(job_id)
    assert (response.status_code, response.json()) == (200, {'client_result': 'removed'})
    assert qbt.posts == [('delete', {'hashes': HASH, 'deleteFiles': 'true'})]
    assert _row(job_id) is None
    with SessionLocal() as db:
        assert ownership.get_owned_item(db, 'qbittorrent', HASH) is None


@pytest.mark.parametrize('status', ENDED)
@pytest.mark.parametrize('state, progress', [
    ('uploading', 1.0), ('stalledUP', 1.0), ('forcedUP', 1.0), ('queuedUP', 1.0),
    ('pausedUP', 1.0), ('stoppedUP', 1.0), ('checkingUP', 0.3), ('moving', 1.0),
])
def test_a_torrent_that_finished_since_keeps_seeding(qbt, sab, status, state, progress):
    job_id = _job(status, progress_percent=40)   # what Optimizarr last saw
    qbt.torrent.update(state=state, progress=progress)
    response = _remove(job_id)
    assert (response.status_code, response.json()) == (200, {'client_result': 'finished'})
    assert qbt.posts == []
    assert _row(job_id) is None
    with SessionLocal() as db:
        # Still ours, so "Remove completed" can take it out once it has seeded enough.
        assert ownership.get_owned_item(db, 'qbittorrent', HASH) is not None


def test_a_torrent_that_finishes_during_the_removal_is_kept(monkeypatch, qbt, sab):
    job_id = _job('failed')
    real = ownership.qbt_hash_is_owned

    def finishes_now(*args):
        qbt.torrent.update(state='uploading', progress=1.0)
        return real(*args)

    monkeypatch.setattr(ownership, 'qbt_hash_is_owned', finishes_now)
    assert _remove(job_id).json() == {'client_result': 'finished'}
    assert qbt.posts == []


@pytest.mark.parametrize('client', ['qbittorrent', 'sabnzbd'])
def test_an_unreadable_client_removes_nothing_and_keeps_the_record(qbt, sab, client):
    job_id = _job('failed', client)
    qbt.readable = sab.readable = False
    response = _remove(job_id)
    assert response.status_code == 502
    assert 'nothing was removed' in response.json()['detail']
    assert _row(job_id)[0] == 'failed'
    assert qbt.posts == [] and sab.calls == []


def test_a_torrent_qbittorrent_is_still_loading_is_not_judged(qbt, sab):
    job_id = _job('failed')
    qbt.torrent.update(state='checkingResumeData', progress=0)
    assert _remove(job_id).status_code == 502
    assert _row(job_id)[0] == 'failed'
    assert qbt.posts == []


@pytest.mark.parametrize('client', ['qbittorrent', 'sabnzbd'])
def test_a_borrowed_download_is_never_removed(qbt, sab, client):
    job_id = _job('failed', client, owned=False)
    sab.slots[0]['cat'] = 'radarr'
    assert _remove(job_id).json() == {'client_result': 'left'}
    assert _row(job_id) is None
    assert qbt.posts == [] and sab.calls == []


def test_a_failed_removal_keeps_the_record(qbt, sab):
    job_id = _job('failed')
    qbt.refuse = True
    assert _remove(job_id).status_code == 502
    assert _row(job_id)[0] == 'failed'


def test_an_own_sab_job_is_deleted_with_its_files(monkeypatch, qbt, sab):
    purged = []
    monkeypatch.setattr(monitor, '_purge_sab_completed_path', lambda path, _sab: purged.append(path))
    job_id = _job('failed', 'sabnzbd')
    assert _remove(job_id).json() == {'client_result': 'removed'}
    assert [(call['mode'], call['value'], call['del_files']) for call in sab.calls] == [('queue', NZO, 1), ('history', NZO, 1)]
    assert purged == []

    sab.slots, sab.history = [], [{'nzo_id': NZO, 'status': 'Completed', 'storage': '/sab/complete/A.Movie', 'category': 'optimizarr'}]
    assert _remove(_job('failed', 'sabnzbd')).json() == {'client_result': 'removed'}
    assert purged == ['/sab/complete/A.Movie']


def test_a_download_that_is_gone_from_the_client_only_leaves_the_list(qbt, sab):
    job_id = _job('failed')
    qbt.torrent = None
    assert _remove(job_id).json() == {'client_result': 'gone'}
    assert _row(job_id) is None


@pytest.mark.parametrize('status, fields', [
    ('complete', {'imported_file_path': '/media/new.mkv'}), ('file_deleted', {}), ('downloading', {}),
    ('failed', {'imported_file_path': '/media/new.mkv'}),
])
def test_only_an_ended_download_that_was_not_imported_can_be_deleted(qbt, sab, status, fields):
    job_id = _job(status, **fields)
    assert _remove(job_id).status_code == 409
    assert _row(job_id)[0] == status
    assert qbt.posts == []


def test_an_item_another_download_uses_is_kept(qbt, sab):
    _job('downloading')
    failed = _job('failed')
    response = _remove(failed)
    assert response.status_code == 409
    assert _row(failed)[0] == 'failed'
    assert qbt.posts == []

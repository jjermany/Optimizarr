"""Identity gates at the points where a client ID or a payload changes hands."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.core.database import SessionLocal
from app.models.download_client_item import DownloadClientItem
from app.models.download_job import DownloadJob, DownloadJobStatus
from app.models.library import Library, LibraryProfile
from app.services import download_client_service as client
from app.services import download_monitor_service as monitor
from app.services import download_ownership_service as ownership


SOURCE = '/media/Toy Story (1995).mkv'
NAME = 'Toy.Story.1995.1080p.WEB-DL'
HASH = 'a' * 40
ON = SimpleNamespace(enabled=True)
OFF = SimpleNamespace(enabled=False)


@pytest.fixture
def tracked(monkeypatch):
    monkeypatch.setattr(monitor, '_publish_download_job', lambda *_a, **_kw: None)
    monkeypatch.setattr(monitor.notification_service, 'enqueue_download_needs_review', lambda *_a: None)
    with SessionLocal() as db:
        for model in (DownloadClientItem, DownloadJob, LibraryProfile, Library):
            db.query(model).delete()
        library = Library(name='Movies', path='/media', enabled=True)
        db.add(library)
        db.flush()
        db.add(LibraryProfile(library_id=library.id, download_enabled=True, target_resolution=1080))
        job = DownloadJob(
            library_id=library.id, source_file_path=SOURCE, release_name=NAME,
            client_type='qbittorrent', download_hash=HASH, status=DownloadJobStatus.downloading.value,
        )
        db.add(job)
        db.commit()
        yield db, job, library


def test_finder_filters_before_exact_name_tag_and_age():
    wrong = 'Toy.Story.4.1995.1080p'
    job = DownloadJob(source_file_path=SOURCE, release_name=wrong)
    options = [
        dict(name=wrong, tags='optimizarr', added_on=500),
        dict(name='Toy.Story.1996.1080p', tags='optimizarr', added_on=400),
        dict(name=NAME, added_on=300),
        dict(name=NAME, tags='optimizarr', added_on=100),
        dict(name=NAME, tags='optimizarr', added_on=200),
    ]
    assert monitor._find_qbt_torrent_for_release(job, options) is options[-1]


def test_duplicate_reconciliation_cannot_resume_a_held_job(tracked, monkeypatch):
    db, job, _ = tracked
    job.client_type = 'sabnzbd'
    job.download_hash = 'held'
    job.status = DownloadJobStatus.needs_review.value
    ownership.record_owned_item(db, 'sabnzbd', 'held', category='optimizarr')
    db.commit()
    items = [
        dict(name=NAME, nzo_id='held', percentage=10),
        dict(name=NAME, nzo_id='other', percentage=90),
    ]
    monkeypatch.setattr(client, 'get_sab_queue_items', lambda _: items)
    monkeypatch.setattr(client, 'remove_sab_job', lambda *_a, **_kw: pytest.fail('removed held item'))
    assert monitor._reconcile_duplicate_sab_downloads(db, ON) == 0
    assert job.download_hash == 'held'
    assert job.status == DownloadJobStatus.needs_review.value


@pytest.mark.parametrize('name', ['Heat.1995', 'Story.of.Your.Life.1995', 'Toy.Story.1996', 'Toy.Story.1080p'])
def test_sole_recent_torrent_cannot_force_a_binding(tracked, monkeypatch, name):
    db, job, _ = tracked
    job.download_hash = job.release_name = None
    db.commit()
    torrents = [dict(name=name, hash=HASH, added_on=datetime.now(UTC).timestamp() + 30)]
    monkeypatch.setattr(client, 'get_all_qbt_torrents', lambda _: torrents)
    monkeypatch.setattr(client, 'get_download_status', lambda *_: pytest.fail('polled unrelated item'))
    monkeypatch.setattr(monitor, '_mark_qbt_download', lambda *_a, **_kw: pytest.fail('tagged unrelated item'))
    monkeypatch.setattr(monitor, '_retry_failed_download', lambda *_a, **_kw: pytest.fail('retried'))
    assert monitor._recover_qbt_hash_for_job(job, torrents) == ''
    monitor._check_download_progress(db, job, ON, OFF)
    assert job.download_hash is None
    assert job.status == DownloadJobStatus.downloading.value


@pytest.mark.parametrize('owned,reused,allowed', [(False, False, False), (True, True, False), (True, False, True)])
def test_undated_qbt_requires_bound_ownership_and_no_reuse(tracked, owned, reused, allowed):
    db, job, _ = tracked
    if owned:
        ownership.record_owned_item(db, 'qbittorrent', HASH, category='optimizarr')
    item = dict(hash=HASH, name='Toy.Story.1080p', tags='optimizarr', category='optimizarr',
                added_on=datetime.now(UTC).timestamp() + 3600 if reused else 1)
    assert monitor._binding_allowed(db, job, ON, item) is allowed
    assert job.download_hash == HASH
    if not allowed:
        assert job.status == DownloadJobStatus.needs_review.value


def test_conflicting_owned_torrent_is_unlinked_before_tagging(tracked, monkeypatch):
    db, job, _ = tracked
    ownership.record_owned_item(db, 'qbittorrent', HASH, category='optimizarr')
    monkeypatch.setattr(client, 'get_download_status', lambda *_: dict(hash=HASH, name='Toy.Story.4.2019'))
    monkeypatch.setattr(monitor, '_mark_qbt_download', lambda *_a, **_kw: pytest.fail('tagged'))
    monitor._check_download_progress(db, job, ON, OFF)
    assert job.download_hash is None
    assert job.status == DownloadJobStatus.searching.value


@pytest.mark.parametrize('stored,owned,allowed', [
    ('id1', 'id1', True), ('id1', 'id2', False), ('id2', 'id1', False),
])
def test_ambiguous_sab_status_requires_the_same_recorded_id(tracked, stored, owned, allowed):
    db, job, _ = tracked
    job.client_type = 'sabnzbd'
    job.download_hash = stored
    ownership.record_owned_item(db, 'sabnzbd', owned, category='optimizarr')
    item = client.get_sab_status_from_snapshot(
        'id1', {'queue': {'slots': []}}, {'history': {'slots': [{'nzo_id': 'id1', 'status': 'Completed'}]}},
    )
    assert monitor._binding_allowed(db, job, OFF, item) is allowed


def test_stored_hash_does_not_authorize_reused_id_or_new_binding(tracked):
    db, job, _ = tracked
    ownership.record_owned_item(db, 'qbittorrent', HASH, category='optimizarr')
    item = dict(hash=HASH, name='', added_on=1)
    assert not monitor._binding_allowed(db, job, ON, item, already_bound=False)


def test_unknown_hybrid_torrent_rekeys_by_original_record(tracked):
    db, job, _ = tracked
    ownership.record_owned_item(db, 'qbittorrent', HASH, category='optimizarr')
    torrent = dict(hash='b' * 40, name='', infohash_v1=HASH, added_on=1)
    assert monitor._rekeyed_owned_qbt_torrent(db, job, [torrent]) is torrent
    assert ownership.get_owned_item(db, 'qbittorrent', torrent['hash']) is not None


def test_existing_hash_conflict_is_neither_borrowed_nor_submitted(tracked, monkeypatch):
    db, job, library = tracked
    job.download_hash = None
    job.status = DownloadJobStatus.searching.value
    db.commit()
    monkeypatch.setattr(client, 'list_qbt_torrents', lambda _: [dict(hash=HASH, name='Toy.Story.4.2019')])
    monkeypatch.setattr(client, 'add_qbt_torrent', lambda *_a, **_kw: pytest.fail('duplicate add'))
    monkeypatch.setattr(monitor, '_mark_qbt_download', lambda *_a, **_kw: pytest.fail('tagged'))
    monitor._submit_torrent_release(
        db, job, library, library.profile, None, ON, OFF,
        {'infoHash': HASH, 'title': NAME}, {'title': NAME}, indexer={},
    )
    assert job.download_hash is None
    assert job.status == DownloadJobStatus.needs_review.value


@pytest.mark.parametrize('mode', ['queue', 'history'])
def test_sab_lookup_continues_past_prefix_and_other_encode(monkeypatch, mode):
    title = 'Dune.Part.Two.2024.1080p.WEB-DL'
    slots = [{'nzo_id': 'prefix', 'name': 'Dune'}, {'nzo_id': 'encode', 'name': 'Dune.Part.Two.2024.720p'}]
    responses = {'queue': {'slots': slots}, 'history': {'slots': []}}
    monkeypatch.setattr(client, '_sab_api', lambda *_a, **_kw: responses)
    assert client.find_sab_nzo_for_release(ON, title) == ''
    responses[mode]['slots'].append({'nzo_id': 'correct', 'name': title})
    assert client.find_sab_nzo_for_release(ON, title) == 'correct'
    assert client.find_sab_nzo_for_release(ON, title, source_path=SOURCE) == ''
    del responses['queue']
    assert client.find_sab_nzo_for_release(ON, title) is None


def test_shorter_sab_job_does_not_prevent_upload(tracked, monkeypatch):
    db, job, library = tracked
    job.source_file_path = '/movies/Dune Part Two (2024).mkv'
    job.client_type = 'sabnzbd'
    job.download_hash = None
    job.status = DownloadJobStatus.searching.value
    db.commit()
    title = 'Dune.Part.Two.2024.1080p.WEB-DL'
    uploads = []
    responses = {'queue': {'slots': [{'name': 'Dune', 'nzo_id': 'short'}]}, 'history': {'slots': []}}
    monkeypatch.setattr(client, '_sab_api', lambda *_a, **_kw: responses)
    monkeypatch.setattr(monitor.release_fetch_service, 'fetch_release', lambda *_a, **_kw: SimpleNamespace(content=b'nzb'))
    monkeypatch.setattr(client, 'add_sab_nzb', lambda _, **kw: uploads.append(kw['name']) or (client.ADD_ACCEPTED, 'new'))
    monitor._submit_usenet_release(db, job, library, library.profile, None, OFF, ON, {}, {'title': title})
    assert uploads == [title]
    assert job.download_hash == 'new'
    assert ownership.get_owned_item(db, 'sabnzbd', 'short') is None


@pytest.mark.parametrize('context', ['startup', 'scan'])
@pytest.mark.parametrize('current,adopt', [
    ({'status_unavailable': True}, False),
    ({'progress_percent': 12}, False),
    ({'is_complete': True}, False),
    ({'is_failed': True}, True),
    ({'not_found': True}, True),
])
def test_sab_history_preserves_live_binding(tracked, monkeypatch, context, current, adopt):
    db, job, _ = tracked
    job.client_type = 'sabnzbd'
    job.download_hash = 'current'
    db.commit()
    history = [
        dict(name='Toy.Story.4.2019.1080p.WEB-DL', nzo_id='wrong', save_path='/wrong'),
        dict(name=NAME, nzo_id='correct', save_path='/correct'),
    ]
    paths = []
    monkeypatch.setattr(client, 'get_sab_completed_history_items', lambda _: history)
    monkeypatch.setattr(client, 'get_sab_status', lambda *_: current)
    monkeypatch.setattr(monitor, '_import_file', lambda _db, _job, path, *_: paths.append(path))
    count = monitor._recover_sab_completed_for_existing_download_jobs(db, OFF, ON, context=context)
    assert count == int(adopt)
    assert paths == (['/correct'] if adopt else [])
    assert job.download_hash == ('correct' if adopt else 'current')


@pytest.mark.parametrize('history', [None, {'status': False}, {'history': None}])
def test_failed_history_read_is_not_absence(monkeypatch, history):
    monkeypatch.setattr(client, '_sab_api', lambda _, mode, **_kw: {'queue': {'slots': []}} if mode == 'queue' else history)
    result = client.get_sab_status(ON, 'current')
    assert result.get('status_unavailable') and not result.get('not_found')


@pytest.mark.parametrize('recover', [monitor.run_download_startup_recovery, monitor.run_scan_recovery])
@pytest.mark.parametrize('unavailable', [True, False])
def test_recovery_does_not_redirect_a_running_sab_job(tracked, monkeypatch, recover, unavailable):
    db, job, _ = tracked
    job.client_type = 'sabnzbd'
    job.download_hash = 'current'
    db.commit()
    history = [dict(name=NAME, nzo_id='other', save_path='/other')]
    status = {'status_unavailable': True} if unavailable else dict(name=NAME, nzo_id='current', progress_percent=13)
    monkeypatch.setattr(client, 'get_or_create_qbt_settings', lambda _: OFF)
    monkeypatch.setattr(client, 'get_or_create_sab_settings', lambda _: ON)
    monkeypatch.setattr(client, 'get_sab_completed_history_items', lambda _: history)
    monkeypatch.setattr(client, 'get_sab_status', lambda *_: status)
    imports = []
    monkeypatch.setattr(monitor, '_import_file', lambda *_: imports.append(True))
    monkeypatch.setattr(monitor, '_retry_failed_download', lambda *_a, **_kw: pytest.fail('unexpected retry'))
    if unavailable:
        monkeypatch.setattr(monitor, '_cleanup_orphaned_sab_completed_downloads', lambda _: pytest.fail('cleanup'))
    assert recover(db)['imported'] == 0
    assert not imports
    assert job.download_hash == 'current'
    assert job.status == DownloadJobStatus.downloading.value

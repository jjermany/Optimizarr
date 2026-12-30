"""Ownership, configurable category and "Remove completed" behaviour."""
from datetime import UTC, datetime, timedelta
import inspect
import time
from types import SimpleNamespace

import pytest

from app.core.database import SessionLocal
from app.models.download_client_item import DownloadClientItem
from app.models.download_job import DownloadJob, DownloadJobStatus
from app.models.library import Library, LibraryProfile
from app.services import download_client_service, download_monitor_service, prowlarr_service
from app.services import download_ownership_service as ownership
from app.services.download_monitor_service import (
    _check_download_progress,
    _cleanup_download_client,
    _cleanup_orphaned_sab_completed_downloads,
    _cleanup_stale_qbt_torrents,
    _do_search,
    _import_file,
    _purge_sab_completed_path,
    _qbt_strike_state,
    _reconcile_duplicate_qbt_downloads,
    _reconcile_duplicate_sab_downloads,
    _remember_grab,
    _remove_completed_qbt_torrents,
)

HASH_A = 'a' * 40
HASH_B = 'b' * 40
HASH_C = 'c' * 40
FOURTEEN_DAYS_MINUTES = 14 * 24 * 60

GLOBAL_PREFS = {
    'max_ratio_enabled': False,
    'max_ratio': -1,
    'max_seeding_time_enabled': True,
    'max_seeding_time': FOURTEEN_DAYS_MINUTES,
    'max_inactive_seeding_time_enabled': False,
    'max_inactive_seeding_time': -1,
    'max_ratio_act': 0,
}
NO_LIMIT_PREFS = {**GLOBAL_PREFS, 'max_seeding_time_enabled': False, 'max_seeding_time': -1}


def _qbt(**overrides):
    return SimpleNamespace(**{'enabled': True, 'remove_completed': True, 'category': 'optimizarr', **overrides})


def _sab(**overrides):
    return SimpleNamespace(**{'enabled': True, 'category': 'optimizarr', **overrides})


def _finished_torrent(torrent_hash=HASH_A, **overrides):
    """A torrent qBittorrent stopped after 14 days of seeding, using global limits."""
    torrent = {
        'hash': torrent_hash,
        'name': f'Finished.Seed.{torrent_hash[:4]}.2025.1080p.WEB-DL',
        'state': 'stoppedUP',
        'progress': 1.0,
        'tags': '',
        'category': 'optimizarr',
        'ratio': 0.4,
        'ratio_limit': -2,
        'seeding_time_limit': -2,
        'inactive_seeding_time_limit': -2,
        'seeding_time': FOURTEEN_DAYS_MINUTES * 60 + 30,
        'last_activity': int(time.time()) - 600,
        'content_path': f'/downloads/complete/{torrent_hash[:4]}',
        'added_on': 1000,
    }
    torrent.update(overrides)
    return torrent


def _own(client_type, client_id, category='optimizarr'):
    with SessionLocal() as db:
        ownership.record_owned_item(db, client_type, client_id, category=category)


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    with SessionLocal() as db:
        db.query(DownloadClientItem).delete()
        db.query(DownloadJob).delete()
        db.query(LibraryProfile).delete()
        db.query(Library).delete()
        db.commit()
    _qbt_strike_state.clear()
    # No Prowlarr in tests unless a test provides one.
    monkeypatch.setattr(prowlarr_service, 'get_or_create_prowlarr_settings', lambda _db: SimpleNamespace(enabled=False))
    monkeypatch.setattr(download_client_service, 'get_sab_item_category', lambda _sab, _nzo: None)
    monkeypatch.setattr(download_client_service, 'get_sab_item_name', lambda _sab, _nzo_id: None)
    monkeypatch.setattr(download_client_service, 'get_sab_completed_dir', lambda _sab: '/sab/complete')
    monkeypatch.setattr(download_client_service, 'get_sab_category_folder_names', lambda _sab: set())
    yield


class _FakeQbt:
    """Stand-in for the qBittorrent calls used by "Remove completed"."""

    def __init__(self, monkeypatch, torrents, prefs=GLOBAL_PREFS, *, later_torrents=None):
        self.torrents = torrents
        self.later_torrents = later_torrents
        self.prefs = prefs
        self.list_calls = 0
        self.removed: list[tuple[str, bool]] = []
        monkeypatch.setattr(download_client_service, 'get_qbt_preferences', lambda _q: self.prefs)
        monkeypatch.setattr(download_client_service, 'list_qbt_torrents', self._list)
        monkeypatch.setattr(download_client_service, 'remove_finished_qbt_seed', self._remove)
        # The guarded function for incomplete torrents must never be used here.
        monkeypatch.setattr(
            download_client_service,
            'remove_qbt_torrent',
            lambda *_a, **_k: pytest.fail('remove_qbt_torrent must not be used for finished seeds'),
        )

    def _list(self, _qbt_settings):
        self.list_calls += 1
        if self.later_torrents is not None and self.list_calls > 1:
            return self.later_torrents
        return self.torrents

    def _remove(self, _qbt_settings, torrent_hash, *, delete_files, confirm=None):
        current = self.later_torrents if self.later_torrents is not None else self.torrents
        info = next((t for t in (current or []) if t['hash'] == torrent_hash), None)
        if info is None or (confirm is not None and not confirm(info)):
            return False
        self.removed.append((torrent_hash, delete_files))
        return True


def _run_removal(qbt=None):
    with SessionLocal() as db:
        return _remove_completed_qbt_torrents(db, qbt or _qbt())


# ─────────────────────────────────────────────────────────────────────────────
# Remove completed: happens
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('state', ['stoppedUP', 'pausedUP'])
def test_remove_completed_removes_owned_torrent_at_global_seeding_time_limit(monkeypatch, state):
    _own('qbittorrent', HASH_A)
    fake = _FakeQbt(monkeypatch, [_finished_torrent(state=state)])

    assert _run_removal() == 1
    assert fake.removed == [(HASH_A, True)]
    with SessionLocal() as db:
        assert ownership.get_owned_item(db, 'qbittorrent', HASH_A) is None


@pytest.mark.parametrize(
    ('torrent_fields', 'prefs'),
    [
        # ratio: per-torrent limit, then global limit
        ({'ratio': 2.0, 'ratio_limit': 1.5, 'seeding_time': 60, 'seeding_time_limit': -1}, NO_LIMIT_PREFS),
        ({'ratio': 2.0, 'seeding_time': 60}, {**NO_LIMIT_PREFS, 'max_ratio_enabled': True, 'max_ratio': 2.0}),
        # seeding time: per-torrent limit is minutes, seeding_time is seconds
        ({'seeding_time_limit': 90, 'seeding_time': 90 * 60}, NO_LIMIT_PREFS),
    ],
)
def test_remove_completed_honours_ratio_and_seeding_time_limits(monkeypatch, torrent_fields, prefs):
    _own('qbittorrent', HASH_A)
    fake = _FakeQbt(monkeypatch, [_finished_torrent(**torrent_fields)], prefs)

    assert _run_removal() == 1
    assert fake.removed == [(HASH_A, True)]


@pytest.mark.parametrize(
    ('torrent_fields', 'prefs'),
    [
        ({'inactive_seeding_time_limit': 60}, NO_LIMIT_PREFS),
        ({}, {**NO_LIMIT_PREFS, 'max_inactive_seeding_time_enabled': True, 'max_inactive_seeding_time': 60}),
    ],
)
def test_remove_completed_honours_inactive_limit_after_seeing_torrent_seed(monkeypatch, torrent_fields, prefs):
    _own('qbittorrent', HASH_A)
    now = int(time.time())
    seeding = _finished_torrent(
        state='stalledUP', seeding_time=600, last_activity=now - 58 * 60, **torrent_fields,
    )
    fake = _FakeQbt(monkeypatch, [seeding], prefs)
    assert _run_removal() == 0  # still seeding, but now observed close to its limit

    fake.torrents = [{**seeding, 'state': 'stoppedUP', 'last_activity': now - 61 * 60}]
    assert _run_removal() == 1
    assert fake.removed == [(HASH_A, True)]


def test_remove_completed_ignores_inactive_limit_for_torrent_never_seen_seeding(monkeypatch):
    # A torrent stopped by hand keeps accumulating inactivity, so the inactive
    # limit alone is not proof that qBittorrent stopped it.
    _own('qbittorrent', HASH_A)
    torrent = _finished_torrent(
        seeding_time=600, inactive_seeding_time_limit=60, last_activity=int(time.time()) - 5 * 3600,
    )
    fake = _FakeQbt(monkeypatch, [torrent], NO_LIMIT_PREFS)

    assert _run_removal() == 0
    assert fake.removed == []


def test_remove_completed_removes_torrent_of_retried_job_whose_hash_was_cleared(monkeypatch):
    _own('qbittorrent', HASH_A)
    with SessionLocal() as db:
        # The job moved on to another release; nothing references the hash now.
        db.add(DownloadJob(source_file_path='/media/Retried (2025).mkv', status=DownloadJobStatus.searching.value))
        db.add(DownloadJob(
            source_file_path='/media/Done (2025).mkv',
            status=DownloadJobStatus.complete.value,
            download_hash=HASH_A.upper(),
            client_type='qbittorrent',
        ))
        db.commit()
    fake = _FakeQbt(monkeypatch, [_finished_torrent()])

    assert _run_removal() == 1
    assert fake.removed == [(HASH_A, True)]


def test_remove_completed_keeps_files_when_content_path_is_shared(monkeypatch):
    _own('qbittorrent', HASH_A)
    cross_seed = _finished_torrent(HASH_B, state='uploading', content_path='/downloads/complete/shared/')
    fake = _FakeQbt(monkeypatch, [_finished_torrent(content_path='/downloads/complete/shared'), cross_seed])

    assert _run_removal() == 1
    assert fake.removed == [(HASH_A, False)]


def test_remove_completed_legacy_tagged_torrent_with_prowlarr_category(monkeypatch):
    monkeypatch.setattr(prowlarr_service, 'get_or_create_prowlarr_settings', lambda _db: SimpleNamespace(enabled=True))
    monkeypatch.setattr(prowlarr_service, 'get_download_clients', lambda _s: [
        {'implementation': 'QBittorrent', 'fields': [{'name': 'category', 'value': 'prowlarr'}]},
        {'implementation': 'Sabnzbd', 'fields': [{'name': 'category', 'value': 'usenet'}]},
    ])
    ours = _finished_torrent(HASH_A, tags='optimizarr', category='prowlarr')
    literal = _finished_torrent(HASH_B, tags='seed, optimizarr', category='optimizarr')
    other_app = _finished_torrent(HASH_C, tags='optimizarr', category='radarr')
    untagged = _finished_torrent('d' * 40, tags='', category='prowlarr')
    fake = _FakeQbt(monkeypatch, [ours, literal, other_app, untagged])

    assert _run_removal() == 2
    assert fake.removed == [(HASH_A, True), (HASH_B, True)]


def test_legacy_rule_without_prowlarr_only_trusts_literal_optimizarr_category(monkeypatch):
    monkeypatch.setattr(prowlarr_service, 'get_or_create_prowlarr_settings', lambda _db: SimpleNamespace(enabled=True))
    monkeypatch.setattr(prowlarr_service, 'get_download_clients', lambda _s: [])  # unreachable
    qbt = _qbt(category='opt-movies')
    with SessionLocal() as db:
        owned = lambda category, tags='optimizarr': ownership.qbt_torrent_is_owned(  # noqa: E731
            db, qbt, {'hash': HASH_A, 'tags': tags, 'category': category},
        )
        assert owned('optimizarr') is True
        assert owned('opt-movies') is False  # the configured category is never proof
        assert owned('prowlarr') is False
        assert owned('') is False
        assert owned('opt-movies', tags='') is False


# ─────────────────────────────────────────────────────────────────────────────
# Remove completed: does not happen
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize(
    ('torrent_fields', 'prefs'),
    [
        ({'state': 'uploading'}, GLOBAL_PREFS),                      # still seeding
        ({'state': 'stalledUP'}, GLOBAL_PREFS),
        ({'state': 'stoppedDL', 'progress': 0.4}, GLOBAL_PREFS),     # not complete
        ({'seeding_time': 3 * 24 * 3600}, GLOBAL_PREFS),             # stopped by hand early
        ({'seeding_time': 3 * 24 * 3600, 'ratio': 0.9, 'ratio_limit': 1.0}, GLOBAL_PREFS),
        ({}, NO_LIMIT_PREFS),                                        # no limit set
        ({'seeding_time_limit': -1}, GLOBAL_PREFS),                  # this torrent is exempt
        ({'seeding_time_limit': FOURTEEN_DAYS_MINUTES * 60}, GLOBAL_PREFS),  # minutes, not seconds
        ({'seeding_time': None}, GLOBAL_PREFS),                      # missing data
        ({}, {'max_ratio_act': 0}),                                  # preferences without limits
    ],
)
def test_remove_completed_leaves_torrent_that_did_not_reach_a_limit(monkeypatch, torrent_fields, prefs):
    _own('qbittorrent', HASH_A)
    fake = _FakeQbt(monkeypatch, [_finished_torrent(**torrent_fields)], prefs)

    assert _run_removal() == 0
    assert fake.removed == []


@pytest.mark.parametrize('status', [
    DownloadJobStatus.needs_review.value,
    DownloadJobStatus.importing.value,
    DownloadJobStatus.moving.value,
    DownloadJobStatus.stalled.value,
    DownloadJobStatus.downloading.value,
    DownloadJobStatus.waiting_encode.value,
])
def test_remove_completed_protects_torrent_a_download_job_still_needs(monkeypatch, status):
    _own('qbittorrent', HASH_A)
    with SessionLocal() as db:
        db.add(DownloadJob(
            source_file_path='/media/Needed (2025).mkv',
            status=status,
            download_hash=HASH_A,
            client_type='qbittorrent',
        ))
        db.commit()
    fake = _FakeQbt(monkeypatch, [_finished_torrent()])

    assert _run_removal() == 0
    assert fake.removed == []


def test_remove_completed_does_nothing_when_toggle_is_off(monkeypatch):
    _own('qbittorrent', HASH_A)
    fake = _FakeQbt(monkeypatch, [_finished_torrent()])

    assert _run_removal(_qbt(remove_completed=False)) == 0
    assert fake.removed == []
    assert fake.list_calls == 0


@pytest.mark.parametrize('unreadable', ['prefs', 'torrents'])
def test_remove_completed_skips_run_when_qbittorrent_is_unreadable(monkeypatch, unreadable):
    _own('qbittorrent', HASH_A)
    fake = _FakeQbt(monkeypatch, [_finished_torrent()])
    if unreadable == 'prefs':
        fake.prefs = None
    else:
        fake.torrents = None

    assert _run_removal() == 0
    assert fake.removed == []


def test_remove_completed_rechecks_torrent_that_changed_before_the_delete(monkeypatch):
    _own('qbittorrent', HASH_A)
    resumed = _finished_torrent(state='uploading')
    fake = _FakeQbt(monkeypatch, [_finished_torrent()], later_torrents=[resumed])

    assert _run_removal() == 0
    assert fake.removed == []


def test_remove_completed_never_touches_torrents_optimizarr_does_not_own(monkeypatch):
    # Category set to "radarr": Radarr's finished torrents share it but are not ours.
    radarr = _finished_torrent(HASH_A, category='radarr', tags='')
    tagged_by_old_version = _finished_torrent(HASH_B, category='radarr', tags='optimizarr')
    fake = _FakeQbt(monkeypatch, [radarr, tagged_by_old_version])

    assert _run_removal(_qbt(category='radarr')) == 0
    assert fake.removed == []


def test_tagged_torrent_in_configured_category_without_record_is_never_touched(monkeypatch):
    # Configured category "radarr"; a Radarr torrent an older Optimizarr tagged
    # has the tag and that category but no ownership record. Not ours.
    _fail_on_client_changes(monkeypatch)
    qbt = _qbt(category='radarr')
    torrent = {
        'hash': HASH_A, 'name': 'Radarr.Tagged.2025.1080p.WEB-DL', 'state': 'stalledDL', 'progress': 0.3,
        'tags': 'optimizarr', 'category': 'radarr', 'added_on': 500, 'dlspeed': 0,
    }
    monkeypatch.setattr(download_client_service, 'get_all_qbt_torrents', lambda _q: [torrent])
    monkeypatch.setattr(download_client_service, 'list_qbt_torrents', lambda _q: [torrent])
    monkeypatch.setattr(download_client_service, 'get_qbt_torrent', lambda _q, _h: torrent)
    monkeypatch.setattr(download_client_service, 'get_qbt_preferences', lambda _q: GLOBAL_PREFS)
    monkeypatch.setattr(download_client_service, 'get_qbt_status', lambda _q, _h: {
        'progress_percent': 30, 'eta_seconds': 60, 'download_speed_bps': 10, 'is_complete': False,
        'is_moving': False, 'is_waiting': False, 'is_paused': False, 'is_stalled': False, 'is_failed': False,
        'qbt_state': 'downloading', 'save_path': None, 'not_found': False,
    })
    monkeypatch.setenv('OPTIMIZARR_QBT_STALLED_MAX_STRIKES', '1')
    monkeypatch.setenv('OPTIMIZARR_QBT_METADATA_MAX_STRIKES', '1')

    with SessionLocal() as db:
        library = _seed_library(db)
        dj = DownloadJob(
            library_id=library.id,
            source_file_path='/media/Radarr Tagged (2025).mkv',
            release_name='Radarr.Tagged.2025.1080p.WEB-DL',
            download_hash=HASH_A,
            client_type='qbittorrent',
            status=DownloadJobStatus.downloading.value,
            download_started_at=datetime.now(UTC),
        )
        db.add(dj)
        db.commit()
        db.refresh(dj)

        assert ownership.qbt_torrent_is_owned(db, qbt, torrent) is False
        # Never recategorized or re-tagged by the delayed retry.
        _check_download_progress(db, dj, qbt, _sab(enabled=False))
        # Never struck, in any strike state.
        for state in ('stalledDL', 'metaDL', 'error'):
            torrent['state'] = state
            for _ in range(3):
                assert _cleanup_stale_qbt_torrents(db, qbt, force=True) == 0
        assert _qbt_strike_state == {}
        # Never removed: not by retry cleanup, duplicate reconciliation or "Remove completed".
        _cleanup_download_client(dj, qbt, None, delete_files=True)
        assert _reconcile_duplicate_qbt_downloads(db, qbt) == 0
        torrent.update(_finished_torrent(HASH_A, tags='optimizarr', category='radarr'))
        dj.status = DownloadJobStatus.complete.value
        db.commit()
        assert _remove_completed_qbt_torrents(db, qbt) == 0
        assert ownership.get_owned_item(db, 'qbittorrent', HASH_A) is None


def test_ownership_record_does_not_cover_a_torrent_added_later(monkeypatch):
    _own('qbittorrent', HASH_A)
    readded = _finished_torrent(added_on=int(time.time()) + 3600)
    fake = _FakeQbt(monkeypatch, [readded])

    assert _run_removal() == 0
    assert fake.removed == []


# ─────────────────────────────────────────────────────────────────────────────
# Category "radarr" must not make Radarr's downloads ours
# ─────────────────────────────────────────────────────────────────────────────

def test_strikes_never_hit_another_apps_torrents_when_category_matches(monkeypatch):
    torrents = [
        {'hash': HASH_A, 'name': 'Radarr.Stuck.2025', 'state': 'metaDL', 'tags': '', 'category': 'radarr', 'progress': 0},
        {'hash': HASH_B, 'name': 'Radarr.Stalled.2025', 'state': 'stalledDL', 'tags': 'optimizarr', 'category': 'radarr',
         'progress': 0.2},
    ]
    removed = []
    monkeypatch.setenv('OPTIMIZARR_QBT_METADATA_MAX_STRIKES', '1')
    monkeypatch.setenv('OPTIMIZARR_QBT_STALLED_MAX_STRIKES', '1')
    monkeypatch.setattr(download_client_service, 'get_all_qbt_torrents', lambda _q: torrents)
    monkeypatch.setattr(
        download_client_service, 'remove_qbt_torrent',
        lambda _q, torrent_hash, *, delete_files=False: removed.append(torrent_hash) or True,
    )

    with SessionLocal() as db:
        for _ in range(3):
            assert _cleanup_stale_qbt_torrents(db, _qbt(category='radarr'), force=True) == 0
    assert removed == []
    assert _qbt_strike_state == {}


def test_sab_orphan_cleanup_ignores_configured_category(monkeypatch, tmp_path):
    radarr_dir = tmp_path / 'complete' / 'Radarr.Release'
    ours_dir = tmp_path / 'complete' / 'Our.Release'
    legacy_dir = tmp_path / 'complete' / 'Legacy.Release'
    for directory in (radarr_dir, ours_dir, legacy_dir):
        directory.mkdir(parents=True)
        (directory / 'payload.mkv').write_bytes(b'payload')
    _own('sabnzbd', 'NZO-OURS', category='radarr')

    monkeypatch.setattr(download_client_service, 'get_or_create_sab_settings', lambda _db: _sab(category='radarr'))
    monkeypatch.setattr(download_client_service, 'get_sab_completed_history_items', lambda _sab_settings: [
        {'nzo_id': 'NZO-RADARR', 'category': 'radarr', 'save_path': str(radarr_dir)},
        {'nzo_id': 'NZO-OURS', 'category': 'radarr', 'save_path': str(ours_dir)},
        {'nzo_id': 'NZO-LEGACY', 'category': 'optimizarr', 'save_path': str(legacy_dir)},
    ])
    removed = []
    monkeypatch.setattr(
        download_client_service, 'remove_sab_job',
        lambda _s, nzo_id, delete_files=False: removed.append((nzo_id, delete_files)) or True,
    )

    with SessionLocal() as db:
        assert _cleanup_orphaned_sab_completed_downloads(db) == 2

    assert removed == [('NZO-OURS', True), ('NZO-LEGACY', True)]
    assert radarr_dir.exists()
    assert not ours_dir.exists()
    assert not legacy_dir.exists()


def test_duplicate_reconciliation_never_removes_another_apps_downloads(monkeypatch):
    with SessionLocal() as db:
        library = Library(name='Movies', path='/media/movies', enabled=True)
        db.add(library)
        db.commit()
        db.refresh(library)
        db.add(DownloadJob(
            library_id=library.id,
            source_file_path='/media/movies/Shared Title (2026)/Shared.Title.2026.2160p.mkv',
            release_name='Shared.Title.2026.1080p.WEB-DL.x264-OURS',
            download_hash=HASH_A,
            client_type='qbittorrent',
            status=DownloadJobStatus.downloading.value,
        ))
        db.commit()

        torrents = [
            {'hash': HASH_A, 'name': 'Shared.Title.2026.1080p.WEB-DL.x264-OURS', 'progress': 0.5, 'state': 'downloading',
             'category': 'radarr'},
            {'hash': HASH_B, 'name': 'Shared.Title.2026.1080p.BluRay.x264-RADARR', 'progress': 0.1, 'state': 'downloading',
             'category': 'radarr', 'tags': ''},
        ]
        removed = []
        monkeypatch.setattr(download_client_service, 'get_all_qbt_torrents', lambda _q: torrents)
        monkeypatch.setattr(
            download_client_service, 'remove_qbt_torrent',
            lambda _q, torrent_hash, *, delete_files=False: removed.append(torrent_hash) or True,
        )
        assert _reconcile_duplicate_qbt_downloads(db, _qbt(category='radarr')) == 0

        sab_items = [
            {'nzo_id': 'NZO-OURS', 'name': 'Shared.Title.2026.1080p.WEB-DL.x264-OURS', 'percentage': 50, 'index': 0,
             'category': 'radarr'},
            {'nzo_id': 'NZO-RADARR', 'name': 'Shared.Title.2026.1080p.BluRay.x264-RADARR', 'percentage': 5, 'index': 1,
             'category': 'radarr'},
        ]
        monkeypatch.setattr(download_client_service, 'get_sab_queue_items', lambda _s: sab_items)
        monkeypatch.setattr(
            download_client_service, 'remove_sab_job',
            lambda _s, nzo_id, *, delete_files=False: removed.append(nzo_id) or True,
        )
        assert _reconcile_duplicate_sab_downloads(db, _sab(category='radarr')) == 0

    assert removed == []


# ─────────────────────────────────────────────────────────────────────────────
# Borrowed downloads
# ─────────────────────────────────────────────────────────────────────────────

def _seed_library(db, tmp_path=None):
    from app.models.library import OutputConflictPolicyEnum

    library = Library(name='Movies', path=str(tmp_path) if tmp_path else '/media', enabled=True)
    db.add(library)
    db.commit()
    db.refresh(library)
    db.add(LibraryProfile(
        library_id=library.id,
        download_enabled=True,
        output_conflict_policy=OutputConflictPolicyEnum.overwrite,
    ))
    db.commit()
    db.refresh(library)
    return library


def _fail_on_client_changes(monkeypatch):
    """Any call that would change or delete a client item fails the test."""
    for name in (
        'tag_qbt_torrent', 'mark_qbt_torrent', 'remove_qbt_torrent', 'remove_finished_qbt_seed',
        'set_sab_category_and_priority', 'set_sab_category', 'set_sab_priority',
        'remove_sab_job', 'delete_sab_history',
    ):
        monkeypatch.setattr(
            download_client_service, name,
            lambda *_a, _name=name, **_k: pytest.fail(f'{_name} must not be called for a borrowed download'),
        )


def test_borrowed_torrent_is_never_tagged_struck_or_removed(monkeypatch):
    _fail_on_client_changes(monkeypatch)
    borrowed = {
        'hash': HASH_A, 'name': 'Borrowed.Movie.2025.1080p.WEB-DL', 'state': 'stalledDL', 'progress': 0.3,
        'tags': 'radarr', 'category': 'movies', 'added_on': 500,
    }
    monkeypatch.setattr(download_client_service, 'get_all_qbt_torrents', lambda _q: [borrowed])
    monkeypatch.setattr(download_client_service, 'list_qbt_torrents', lambda _q: [borrowed])
    monkeypatch.setattr(download_client_service, 'get_qbt_torrent', lambda _q, _h: borrowed)
    monkeypatch.setattr(download_client_service, 'get_qbt_status', lambda _q, _h: {
        'progress_percent': 30, 'eta_seconds': 60, 'download_speed_bps': 10, 'is_complete': False,
        'is_moving': False, 'is_waiting': False, 'is_paused': False, 'is_stalled': False, 'is_failed': False,
        'qbt_state': 'downloading', 'save_path': None, 'not_found': False,
    })
    monkeypatch.setenv('OPTIMIZARR_QBT_STALLED_MAX_STRIKES', '1')

    with SessionLocal() as db:
        library = _seed_library(db)
        dj = DownloadJob(
            library_id=library.id,
            source_file_path='/media/Borrowed Movie (2025).mkv',
            release_name='Borrowed.Movie.2025.1080p.WEB-DL',
            download_hash=HASH_A,
            client_type='qbittorrent',
            status=DownloadJobStatus.downloading.value,
            download_started_at=datetime.now(UTC),
        )
        db.add(dj)
        db.commit()
        db.refresh(dj)

        # Delayed tag/category retry in the progress check.
        _check_download_progress(db, dj, _qbt(), _sab(enabled=False))
        assert dj.id in download_monitor_service._tagged_job_ids  # settled: nothing to retry
        # Strikes, cleanup and "Remove completed".
        assert _cleanup_stale_qbt_torrents(db, _qbt(), force=True) == 0
        _cleanup_download_client(dj, _qbt(), None, delete_files=True)
        monkeypatch.setattr(download_client_service, 'get_qbt_preferences', lambda _q: GLOBAL_PREFS)
        borrowed.update(_finished_torrent(HASH_A, tags='radarr', category='movies'))
        dj.status = DownloadJobStatus.complete.value
        db.commit()
        assert _remove_completed_qbt_torrents(db, _qbt()) == 0
        assert ownership.get_owned_item(db, 'qbittorrent', HASH_A) is None


def test_borrowed_sab_job_import_keeps_source_file_and_job(monkeypatch, tmp_path):
    _fail_on_client_changes(monkeypatch)
    monkeypatch.setattr(download_monitor_service, 'probe_video_height', lambda _p: 1080)
    monkeypatch.setattr(download_monitor_service, 'probe_video_width', lambda _p: 1920)
    monkeypatch.setattr(download_monitor_service, 'probe_video_codec', lambda _p: 'hevc')
    monkeypatch.setattr(download_monitor_service, 'probe_video_duration', lambda _p: 100.0)
    monkeypatch.setattr(download_monitor_service, 'is_hdr_video', lambda _p: False)
    monkeypatch.setattr(download_client_service, 'get_sab_item_category', lambda _s, _n: 'radarr')

    source = tmp_path / 'library' / 'Borrowed Movie (2025).mkv'
    source.parent.mkdir(parents=True)
    source.write_bytes(b'source')
    completed_dir = tmp_path / 'complete' / 'radarr' / 'Borrowed.Movie.2025.1080p.WEB-DL'
    completed_dir.mkdir(parents=True)
    completed_video = completed_dir / 'Borrowed.Movie.2025.1080p.WEB-DL.mkv'
    completed_video.write_bytes(b'radarr-download')

    with SessionLocal() as db:
        library = _seed_library(db, tmp_path / 'library')
        dj = DownloadJob(
            library_id=library.id,
            source_file_path=str(source),
            release_name='Borrowed.Movie.2025.1080p.WEB-DL',
            download_hash='SABnzbd_nzo_radarr',
            client_type='sabnzbd',
            status=DownloadJobStatus.downloading.value,
        )
        db.add(dj)
        db.commit()
        db.refresh(dj)

        # Category configured as "radarr" must still not make this job ours.
        _import_file(db, dj, str(completed_dir), library, library.profile, _qbt(enabled=False), _sab(category='radarr'))
        db.refresh(dj)

        assert dj.status == DownloadJobStatus.complete.value
        imported = dj.imported_file_path
        _cleanup_download_client(dj, None, _sab(category='radarr'), save_path=str(completed_dir), delete_files=True)

    assert imported and open(imported, 'rb').read() == b'radarr-download'
    assert completed_video.read_bytes() == b'radarr-download'  # source survived the import
    assert completed_dir.exists()


def _search_setup(monkeypatch, db, release, grab_result):
    library = _seed_library(db)
    dj = DownloadJob(
        library_id=library.id,
        source_file_path=f"/media/{release['title'].split('.1080p')[0].replace('.', ' ')}.mkv",
        status=DownloadJobStatus.searching.value,
    )
    db.add(dj)
    db.commit()
    db.refresh(dj)
    monkeypatch.setattr(prowlarr_service, 'search', lambda *_a, **_k: [release])
    monkeypatch.setattr(prowlarr_service, 'get_indexers', lambda *_a, **_k: [{'id': 1, 'name': 'Idx', 'priority': 1}])
    grabs = []
    monkeypatch.setattr(prowlarr_service, 'grab', lambda *_a, **_k: grabs.append(True) or grab_result)
    return dj, grabs


_PROWLARR = SimpleNamespace(enabled=True, host='http://prowlarr', api_key='key')


def test_grab_that_lands_on_another_apps_torrent_is_borrowed(monkeypatch):
    _fail_on_client_changes(monkeypatch)
    release = {
        'title': 'Shared.Grab.2025.1080p.WEB-DL', 'seeders': 9, 'size': 1000, 'protocol': 'torrent',
        'guid': 'guid-shared', 'indexerId': 1,
    }
    # Radarr already has this hash; the search payload carries no hash, so the
    # grab goes ahead and Prowlarr reports the pre-existing torrent's hash.
    existing = [{'hash': HASH_A, 'name': 'Radarr named it differently', 'added_on': 500, 'tags': '', 'category': 'radarr'}]
    monkeypatch.setattr(download_client_service, 'list_qbt_torrents', lambda _q: existing)
    monkeypatch.setattr(download_client_service, 'get_all_qbt_torrents', lambda _q: existing)
    monkeypatch.setattr(download_client_service, 'get_qbt_torrent', lambda _q, _h: existing[0])

    with SessionLocal() as db:
        dj, grabs = _search_setup(monkeypatch, db, release, {'downloadId': HASH_A.upper()})
        _do_search(db, dj, _PROWLARR, _qbt(category='radarr'), _sab(enabled=False))
        db.refresh(dj)

        assert grabs == [True]
        assert dj.download_hash == HASH_A
        assert ownership.get_owned_item(db, 'qbittorrent', HASH_A) is None


@pytest.mark.parametrize('client', ['qBittorrent', 'SABnzbd'])
def test_search_is_deferred_when_client_contents_cannot_be_read(monkeypatch, client):
    release = {
        'title': 'Deferred.Grab.2025.1080p.WEB-DL', 'seeders': 9, 'size': 1000,
        'protocol': 'torrent' if client == 'qBittorrent' else 'usenet', 'guid': 'guid-deferred', 'indexerId': 1,
    }
    monkeypatch.setattr(download_client_service, 'list_qbt_torrents', lambda _q: None)
    monkeypatch.setattr(download_client_service, 'list_sab_nzo_ids', lambda _s: None)

    with SessionLocal() as db:
        dj, grabs = _search_setup(monkeypatch, db, release, {'downloadId': HASH_A})
        _do_search(db, dj, _PROWLARR, _qbt(enabled=client == 'qBittorrent'), _sab(enabled=client == 'SABnzbd'))
        db.refresh(dj)

        assert grabs == []
        assert dj.status == DownloadJobStatus.searching.value
        assert dj.error_message == f'{client} unreachable; will retry'


# ─────────────────────────────────────────────────────────────────────────────
# Configurable category
# ─────────────────────────────────────────────────────────────────────────────

def test_torrent_grab_records_ownership_and_applies_configured_category(monkeypatch):
    release = {
        'title': 'Fresh.Grab.2025.1080p.WEB-DL', 'seeders': 9, 'size': 1000, 'protocol': 'torrent',
        'guid': 'guid-fresh', 'indexerId': 1,
    }
    monkeypatch.setattr(download_client_service, 'list_qbt_torrents', lambda _q: [])
    monkeypatch.setattr(download_client_service, 'get_all_qbt_torrents', lambda _q: [])
    marks = []
    monkeypatch.setattr(
        download_client_service, 'mark_qbt_torrent',
        lambda _q, torrent_hash, *, category=None, max_attempts=5: marks.append((torrent_hash, category)) or True,
    )

    with SessionLocal() as db:
        dj, _grabs = _search_setup(monkeypatch, db, release, {'downloadId': HASH_A.upper()})
        _do_search(db, dj, _PROWLARR, _qbt(category='opt-movies'), _sab(enabled=False))
        db.refresh(dj)

        assert dj.download_hash == HASH_A
        row = ownership.get_owned_item(db, 'qbittorrent', HASH_A)
        assert row is not None and row.category == 'opt-movies'
        assert marks == [(HASH_A, 'opt-movies')]
        assert dj.id in download_monitor_service._tagged_job_ids


def test_changing_category_setting_does_not_recategorize_existing_download(monkeypatch):
    _own('qbittorrent', HASH_A, category='old-category')
    torrent = {'hash': HASH_A, 'name': 'Existing.Download.2025.1080p.WEB-DL', 'state': 'downloading', 'progress': 0.5,
               'tags': 'optimizarr', 'category': 'old-category', 'added_on': 500}
    monkeypatch.setattr(download_client_service, 'get_qbt_torrent', lambda _q, _h: torrent)
    monkeypatch.setattr(download_client_service, 'get_all_qbt_torrents', lambda _q: [torrent])
    monkeypatch.setattr(download_client_service, 'get_qbt_status', lambda _q, _h: {
        'progress_percent': 50, 'eta_seconds': 60, 'download_speed_bps': 10, 'is_complete': False,
        'is_moving': False, 'is_waiting': False, 'is_paused': False, 'is_stalled': False, 'is_failed': False,
        'qbt_state': 'downloading', 'save_path': None, 'not_found': False,
    })
    marks = []
    monkeypatch.setattr(
        download_client_service, 'mark_qbt_torrent',
        lambda _q, torrent_hash, *, category=None, max_attempts=5: marks.append((torrent_hash, category)) or True,
    )

    with SessionLocal() as db:
        library = _seed_library(db)
        dj = DownloadJob(
            library_id=library.id,
            source_file_path='/media/Existing Download (2025).mkv',
            release_name='Existing.Download.2025.1080p.WEB-DL',
            download_hash=HASH_A,
            client_type='qbittorrent',
            status=DownloadJobStatus.downloading.value,
            download_started_at=datetime.now(UTC),
        )
        db.add(dj)
        db.commit()
        db.refresh(dj)
        # After a restart the delayed retry runs again, with a new setting.
        _check_download_progress(db, dj, _qbt(category='new-category'), _sab(enabled=False))

    assert marks == [(HASH_A, 'old-category')]


def test_no_hardcoded_sab_category_remains_in_monitor():
    source = inspect.getsource(download_monitor_service)
    assert "category='optimizarr'" not in source
    assert source.count('set_sab_category_and_priority(') == 1  # only via _categorize_sab_download


def _sab_category_recorder(monkeypatch):
    calls = []
    monkeypatch.setattr(
        download_client_service, 'set_sab_category_and_priority',
        lambda _s, nzo_id, *, category='optimizarr', priority=0: calls.append((nzo_id, category)) or True,
    )
    monkeypatch.setattr(download_client_service, 'get_sab_status', lambda *_a: {'not_found': True})
    monkeypatch.setattr(download_client_service, 'get_sab_queue_items', lambda _s: [])
    return calls


_USENET_RELEASE = {
    'title': 'Usenet.Grab.2025.1080p.WEB-DL', 'seeders': 0, 'size': 1000, 'protocol': 'usenet',
    'guid': 'guid-usenet', 'indexerId': 1,
}


def test_sab_grab_with_id_uses_configured_category(monkeypatch):
    calls = _sab_category_recorder(monkeypatch)
    monkeypatch.setattr(download_client_service, 'list_sab_nzo_ids', lambda _s: {'SABnzbd_nzo_other'})
    monkeypatch.setattr(download_client_service, 'find_sab_nzo_for_release', lambda _s, _name: '')

    with SessionLocal() as db:
        dj, _grabs = _search_setup(monkeypatch, db, _USENET_RELEASE, {'downloadId': 'SABnzbd_nzo_new'})
        _do_search(db, dj, _PROWLARR, _qbt(enabled=False), _sab(category='opt-usenet'))

        assert calls == [('SABnzbd_nzo_new', 'opt-usenet')]
        assert ownership.get_owned_item(db, 'sabnzbd', 'SABnzbd_nzo_new').category == 'opt-usenet'


def test_sab_grab_without_id_recovers_and_uses_configured_category(monkeypatch):
    calls = _sab_category_recorder(monkeypatch)
    monkeypatch.setattr(download_client_service, 'list_sab_nzo_ids', lambda _s: set())
    lookups = iter(['', 'SABnzbd_nzo_recovered'])  # nothing before the grab, ours after it
    monkeypatch.setattr(download_client_service, 'find_sab_nzo_for_release', lambda _s, _name: next(lookups))
    monkeypatch.setattr(download_client_service, 'get_sab_item_name', lambda _s, _nzo: _USENET_RELEASE['title'])

    with SessionLocal() as db:
        dj, _grabs = _search_setup(monkeypatch, db, _USENET_RELEASE, {'id': 7})
        _do_search(db, dj, _PROWLARR, _qbt(enabled=False), _sab(category='opt-usenet'))
        db.refresh(dj)

        assert dj.download_hash == 'SABnzbd_nzo_recovered'
        assert calls == [('SABnzbd_nzo_recovered', 'opt-usenet')]


def test_sab_recovery_on_later_poll_uses_configured_category_only_for_our_grab(monkeypatch):
    calls = _sab_category_recorder(monkeypatch)
    monkeypatch.setattr(download_client_service, 'find_sab_nzo_for_release', lambda _s, _name: 'SABnzbd_nzo_late')
    monkeypatch.setattr(download_client_service, 'get_download_status', lambda *_a: {'status_unavailable': True})

    with SessionLocal() as db:
        library = _seed_library(db)

        def add_job(name):
            dj = DownloadJob(
                library_id=library.id,
                source_file_path=f'/media/{name} (2025).mkv',
                release_name=f'{name}.2025.1080p.WEB-DL',
                client_type='sabnzbd',
                status=DownloadJobStatus.downloading.value,
                download_started_at=datetime.now(UTC),
            )
            db.add(dj)
            db.commit()
            db.refresh(dj)
            return dj

        ours = add_job('Late.Ours')
        monkeypatch.setattr(download_client_service, 'get_sab_item_name', lambda _s, _nzo: 'Late.Ours.2025.1080p.WEB-DL')
        now = time.time()
        _remember_grab(ours, 'sabnzbd', {'SABnzbd_nzo_someone_else'}, now - 5, now - 4)
        _check_download_progress(db, ours, _qbt(enabled=False), _sab(category='opt-usenet'))
        assert calls == [('SABnzbd_nzo_late', 'opt-usenet')]

        # The same NZO was already there before this job's grab: borrowed.
        calls.clear()
        db.query(DownloadClientItem).delete()
        db.commit()
        borrowed = add_job('Late.Borrowed')
        monkeypatch.setattr(download_client_service, 'get_sab_item_name', lambda _s, _nzo: 'Late.Borrowed.2025.1080p.WEB-DL')
        _remember_grab(borrowed, 'sabnzbd', {'SABnzbd_nzo_late'}, now - 5, now - 4)
        _check_download_progress(db, borrowed, _qbt(enabled=False), _sab(category='opt-usenet'))
        assert calls == []
        assert ownership.get_owned_item(db, 'sabnzbd', 'SABnzbd_nzo_late') is None

        # No evidence at all (for example after a restart): also borrowed.
        unknown = add_job('Late.Unknown')
        _check_download_progress(db, unknown, _qbt(enabled=False), _sab(category='opt-usenet'))
        assert calls == []


# The fuzzy lookup accepts a name that merely contains the release name (or the
# other way round), so what it finds may be another app's job for the same title.
_FUZZY_NAMES = [
    ('Usenet.Grab.2025.1080p.WEB-DL', True),                 # the release that was grabbed
    ('usenet grab 2025 1080p web-dl', True),                 # same release, client's spelling
    ('Usenet.Grab.2025.1080p.WEB-DL.REPACK-OTHER', False),   # a different release
    ('', False),                                             # name could not be read
    (None, False),
]


@pytest.mark.parametrize(('found_name', 'ours'), _FUZZY_NAMES)
def test_do_search_sab_fuzzy_recovery_claims_only_the_grabbed_release(monkeypatch, found_name, ours):
    calls = _sab_category_recorder(monkeypatch)
    monkeypatch.setattr(download_client_service, 'list_sab_nzo_ids', lambda _s: set())
    lookups = iter(['', 'SABnzbd_nzo_fuzzy'])  # nothing before the grab; found by title after it
    monkeypatch.setattr(download_client_service, 'find_sab_nzo_for_release', lambda _s, _name: next(lookups))
    monkeypatch.setattr(download_client_service, 'get_sab_item_name', lambda _s, _nzo: found_name)
    monkeypatch.setattr(
        download_client_service, 'remove_sab_job',
        lambda *_a, **_k: pytest.fail('a job found by title must not be removed'),
    )

    with SessionLocal() as db:
        dj, _grabs = _search_setup(monkeypatch, db, _USENET_RELEASE, {'id': 7})
        _do_search(db, dj, _PROWLARR, _qbt(enabled=False), _sab(category='opt-usenet'))
        db.refresh(dj)

        assert dj.download_hash == 'SABnzbd_nzo_fuzzy'  # still tracked and imported from
        assert (ownership.get_owned_item(db, 'sabnzbd', 'SABnzbd_nzo_fuzzy') is not None) is ours
        assert calls == ([('SABnzbd_nzo_fuzzy', 'opt-usenet')] if ours else [])


@pytest.mark.parametrize('path', ['recovery', 'replacement'])
@pytest.mark.parametrize(('found_name', 'ours'), _FUZZY_NAMES)
def test_progress_check_sab_fuzzy_recovery_claims_only_the_grabbed_release(monkeypatch, path, found_name, ours):
    calls = _sab_category_recorder(monkeypatch)  # the queue is empty: only the fuzzy lookup finds it
    monkeypatch.setattr(download_client_service, 'find_sab_nzo_for_release', lambda _s, _name: 'SABnzbd_nzo_fuzzy')
    monkeypatch.setattr(download_client_service, 'get_sab_item_name', lambda _s, _nzo: found_name)
    monkeypatch.setattr(
        download_client_service, 'get_download_status',
        lambda _type, _q, _s, nzo_id: {'not_found': True} if nzo_id == 'SABnzbd_nzo_gone' else {'status_unavailable': True},
    )
    monkeypatch.setattr(
        download_client_service, 'remove_sab_job',
        lambda *_a, **_k: pytest.fail('a job found by title must not be removed'),
    )

    with SessionLocal() as db:
        library = _seed_library(db)
        dj = DownloadJob(
            library_id=library.id,
            source_file_path='/media/Usenet Grab (2025).mkv',
            release_name=_USENET_RELEASE['title'],
            client_type='sabnzbd',
            # recovery: the grab returned no id. replacement: the id it returned is gone.
            download_hash=None if path == 'recovery' else 'SABnzbd_nzo_gone',
            status=DownloadJobStatus.downloading.value,
            download_started_at=datetime.now(UTC),
        )
        db.add(dj)
        db.commit()
        db.refresh(dj)
        now = time.time()
        _remember_grab(dj, 'sabnzbd', {'SABnzbd_nzo_someone_else'}, now - 5, now - 4)

        _check_download_progress(db, dj, _qbt(enabled=False), _sab(category='opt-usenet'))
        db.refresh(dj)

        assert dj.download_hash == 'SABnzbd_nzo_fuzzy'
        assert (ownership.get_owned_item(db, 'sabnzbd', 'SABnzbd_nzo_fuzzy') is not None) is ours
        assert calls == ([('SABnzbd_nzo_fuzzy', 'opt-usenet')] if ours else [])


def test_recovered_torrent_is_only_claimed_when_added_during_the_grab(monkeypatch):
    with SessionLocal() as db:
        library = _seed_library(db)
        dj = DownloadJob(library_id=library.id, source_file_path='/media/Claim (2025).mkv',
                         release_name='Claim.2025.1080p.WEB-DL-GRP', status=DownloadJobStatus.downloading.value)
        db.add(dj)
        db.commit()
        db.refresh(dj)
        now = time.time()
        _remember_grab(dj, 'qbittorrent', {HASH_B}, now - 10, now - 8)
        claim = download_monitor_service._claim_grabbed_client_item
        name = 'Claim 2025 1080p WEB-DL-GRP'  # same release, the client's spelling

        def found(added_on, torrent_name=name):
            return {'added_on': added_on, 'name': torrent_name}

        assert claim(db, dj, _qbt(), _sab(), 'qbittorrent', HASH_B, torrent=found(now - 9), found_by='matched') is False
        assert claim(db, dj, _qbt(), _sab(), 'qbittorrent', HASH_A, torrent=found(now - 3600), found_by='matched') is False
        assert claim(db, dj, _qbt(), _sab(), 'qbittorrent', HASH_A, torrent=found(now + 3600), found_by='matched') is False
        assert claim(db, dj, _qbt(), _sab(), 'sabnzbd', 'NZO', found_by='grab_response') is False  # evidence is for another client
        # Another release of the same title, added at the same moment by another app.
        assert claim(db, dj, _qbt(), _sab(), 'qbittorrent', HASH_A, torrent=found(now - 9, 'Claim.2025.2160p.BluRay-OTHER'), found_by='matched') is False
        assert claim(db, dj, _qbt(), _sab(), 'qbittorrent', HASH_A, torrent=found(now - 9, ''), found_by='matched') is False
        assert ownership.get_owned_item(db, 'qbittorrent', HASH_A) is None
        assert claim(db, dj, _qbt(category='mine'), _sab(), 'qbittorrent', HASH_A.upper(), torrent=found(now - 9), found_by='matched')
        assert ownership.get_owned_item(db, 'qbittorrent', HASH_A).category == 'mine'

        # Without an added time, the claim window closes shortly after the grab.
        _remember_grab(dj, 'qbittorrent', set(), now - 3600, now - 3590)
        assert claim(db, dj, _qbt(), _sab(), 'qbittorrent', HASH_C, found_by='grab_response') is False


# ─────────────────────────────────────────────────────────────────────────────
# SABnzbd path safety
# ─────────────────────────────────────────────────────────────────────────────

def test_purge_refuses_category_folder_and_completed_folder(monkeypatch, tmp_path):
    completed = tmp_path / 'sab-finished'
    category_dir = completed / 'Opt-Usenet'
    legacy_dir = completed / 'optimizarr'
    release_dir = category_dir / 'Some.Release.2025'
    for directory in (release_dir, legacy_dir):
        directory.mkdir(parents=True)
    (category_dir / 'loose.mkv').write_bytes(b'x')
    monkeypatch.setattr(download_client_service, 'get_sab_completed_dir', lambda _s: str(completed))
    sab = _sab(category='opt-usenet')

    _purge_sab_completed_path(str(category_dir), sab)   # job without its own folder
    _purge_sab_completed_path(str(legacy_dir), sab)
    _purge_sab_completed_path(str(completed), sab)
    assert category_dir.exists() and legacy_dir.exists() and completed.exists()
    assert (category_dir / 'loose.mkv').exists()

    _purge_sab_completed_path(str(release_dir), sab)    # a real per-release folder still goes
    assert not release_dir.exists()


def test_sab_claim_needs_an_nzo_id_and_the_grabbed_release_name(monkeypatch):
    with SessionLocal() as db:
        library = _seed_library(db)
        dj = DownloadJob(library_id=library.id, source_file_path='/media/Claim (2025).mkv',
                         release_name='Claim.2025.1080p.WEB-DL-GRP', status=DownloadJobStatus.downloading.value)
        db.add(dj)
        db.commit()
        db.refresh(dj)
        now = time.time()
        _remember_grab(dj, 'sabnzbd', {'SABnzbd_nzo_old'}, now - 10, now - 8)
        claim = download_monitor_service._claim_grabbed_client_item

        # A guid or URL that came back instead of an NZO id is never recorded.
        assert claim(db, dj, _qbt(), _sab(), 'sabnzbd', 'https://indexer/guid-1', found_by='grab_response') is False
        assert claim(db, dj, _qbt(), _sab(), 'sabnzbd', 'SABnzbd_nzo_old', found_by='grab_response') is False
        # Found by title: another app's job for the same film is not ours.
        assert claim(db, dj, _qbt(), _sab(), 'sabnzbd', 'SABnzbd_nzo_x', item_name='Claim.2025.720p.HDTV-OTHER', found_by='matched') is False
        # Found by matching with no name to compare: never claimed.
        assert claim(db, dj, _qbt(), _sab(), 'sabnzbd', 'SABnzbd_nzo_x', found_by='matched') is False
        assert claim(db, dj, _qbt(), _sab(), 'qbittorrent', HASH_A, found_by='matched') is False
        assert claim(db, dj, _qbt(), _sab(), 'sabnzbd', 'SABnzbd_nzo_x', found_by='guess') is False
        assert claim(db, dj, _qbt(), _sab(), 'sabnzbd', 'SABnzbd_nzo_new', item_name='Claim.2025.1080p.WEB-DL-GRP', found_by='matched')
        assert ownership.get_owned_item(db, 'sabnzbd', 'SABnzbd_nzo_new') is not None
        assert ownership.get_owned_item(db, 'sabnzbd', 'SABnzbd_nzo_x') is None


@pytest.mark.parametrize(('job_fields', 'protected'), [
    # Adopted from the completed folder: points at the torrent's files.
    ({'status': 'needs_review', 'downloaded_file_path': '/downloads/complete/aaaa/film.mkv'}, True),
    ({'status': 'importing', 'review_data': '{"save_path": "/downloads/complete/aaaa"}'}, True),
    ({'status': 'needs_review',
      'review_data': '{"candidates": [{"path": "/downloads/complete/aaaa/sub/film.mkv"}]}'}, True),
    # Grabbed without a hash coming back: known only by the release name.
    ({'status': 'downloading', 'release_name': 'Finished.Seed.aaaa.2025.1080p.WEB-DL'}, True),
    # Retried and searching again for the same title: the old seed is not needed.
    ({'status': 'searching', 'release_name': 'Finished.Seed.aaaa.2025.1080p.WEB-DL'}, False),
    ({'status': 'complete', 'downloaded_file_path': '/downloads/complete/aaaa/film.mkv'}, False),
    ({'status': 'needs_review', 'downloaded_file_path': '/downloads/complete/other/film.mkv'}, False),
    # A usenet job never needs a torrent.
    ({'status': 'needs_review', 'client_type': 'sabnzbd',
      'downloaded_file_path': '/downloads/complete/aaaa/film.mkv'}, False),
])
def test_remove_completed_protects_torrent_needed_by_job_without_a_hash(monkeypatch, job_fields, protected):
    _own('qbittorrent', HASH_A)
    with SessionLocal() as db:
        db.add(DownloadJob(**{'source_file_path': '/media/Unrelated Title (1999).mkv', **job_fields}))
        db.commit()
    fake = _FakeQbt(monkeypatch, [_finished_torrent()])

    assert _run_removal() == (0 if protected else 1)
    assert fake.removed == ([] if protected else [(HASH_A, True)])


@pytest.mark.parametrize(('other', 'delete_files'), [
    # Another torrent whose location cannot be read might use the same files.
    ({'content_path': '', 'save_path': '', 'name': ''}, False),
    ({'content_path': '', 'save_path': '/downloads/complete', 'name': 'aaaa'}, False),
    ({'content_path': '', 'save_path': '/downloads/elsewhere', 'name': 'Other'}, True),
])
def test_remove_completed_keeps_files_when_another_torrents_path_is_unknown(monkeypatch, other, delete_files):
    _own('qbittorrent', HASH_A)
    neighbour = _finished_torrent(HASH_B, state='uploading', **other)
    fake = _FakeQbt(monkeypatch, [_finished_torrent(), neighbour])

    assert _run_removal() == 1
    assert fake.removed == [(HASH_A, delete_files)]


def test_blank_prowlarr_category_does_not_make_uncategorized_torrents_ours(monkeypatch):
    monkeypatch.setattr(prowlarr_service, 'get_or_create_prowlarr_settings', lambda _db: SimpleNamespace(enabled=True))
    monkeypatch.setattr(prowlarr_service, 'get_download_clients', lambda _s: [
        {'implementation': 'QBittorrent', 'fields': [{'name': 'category', 'value': ''}],
         'categories': [{'clientCategory': None}]},
    ])
    fake = _FakeQbt(monkeypatch, [_finished_torrent(tags='optimizarr', category='')])

    assert _run_removal() == 0
    assert fake.removed == []


def test_grabbing_a_hash_again_renews_its_ownership_record(monkeypatch):
    _own('qbittorrent', HASH_A)
    with SessionLocal() as db:
        row = ownership.get_owned_item(db, 'qbittorrent', HASH_A)
        row.created_at = datetime.now(UTC) - timedelta(days=30)
        db.commit()
        readded = _finished_torrent(added_on=int(time.time()))
        assert ownership.qbt_torrent_is_owned(db, _qbt(), readded) is False  # the old record is stale

        assert ownership.record_owned_item(db, 'qbittorrent', HASH_A.upper(), category='films')
        assert ownership.qbt_torrent_is_owned(db, _qbt(), readded) is True
        assert ownership.get_owned_item(db, 'qbittorrent', HASH_A).category == 'films'
        assert db.query(DownloadClientItem).count() == 1


@pytest.mark.parametrize('unreadable', ['completed_dir', 'category_folders', 'settings'])
def test_purge_deletes_no_directory_when_sabnzbd_folders_are_unknown(monkeypatch, tmp_path, unreadable):
    release_dir = tmp_path / 'complete' / 'Some.Release.2025'
    release_dir.mkdir(parents=True)
    monkeypatch.setattr(download_client_service, 'get_sab_completed_dir',
                        lambda _s: None if unreadable == 'completed_dir' else str(tmp_path / 'complete'))
    monkeypatch.setattr(download_client_service, 'get_sab_category_folder_names',
                        lambda _s: None if unreadable == 'category_folders' else set())

    _purge_sab_completed_path(str(release_dir), None if unreadable == 'settings' else _sab())
    assert release_dir.exists()


def test_purge_refuses_any_sabnzbd_category_folder(monkeypatch, tmp_path):
    completed = tmp_path / 'complete'
    movies_dir = completed / 'Movies'        # Radarr's category folder
    release_dir = movies_dir / 'Some.Release.2025'
    release_dir.mkdir(parents=True)
    monkeypatch.setattr(download_client_service, 'get_sab_completed_dir', lambda _s: str(completed))
    monkeypatch.setattr(download_client_service, 'get_sab_category_folder_names', lambda _s: {'movies', 'tv'})

    _purge_sab_completed_path(str(movies_dir), _sab())
    assert release_dir.exists()

    _purge_sab_completed_path(str(release_dir), _sab())
    assert not release_dir.exists()


def test_stale_job_statuses_cover_the_released_set():
    # Guards the "no DownloadJob still needs it" rule against status additions.
    released = download_monitor_service._QBT_SEED_RELEASED_JOB_STATUSES
    assert released == {'complete', 'file_deleted', 'failed', 'timed_out'}
    assert timedelta(seconds=download_monitor_service._QBT_REMOVE_COMPLETED_INTERVAL_SECONDS) == timedelta(minutes=5)

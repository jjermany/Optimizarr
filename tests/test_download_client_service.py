from types import SimpleNamespace

import pytest
from sqlalchemy.exc import IntegrityError

from app.models.qbittorrent_settings import QBittorrentSettings
from app.models.sabnzbd_settings import SabnzbdSettings
from app.services import download_client_service


@pytest.mark.parametrize(
    ('getter', 'existing'),
    [
        (
            download_client_service.get_or_create_qbt_settings,
            QBittorrentSettings(id=1, enabled=False, host='http://localhost', port=8080, username='admin', password=''),
        ),
        (
            download_client_service.get_or_create_sab_settings,
            SabnzbdSettings(id=1, enabled=False, host='http://localhost', port=8080, api_key=''),
        ),
    ],
)
def test_get_or_create_download_settings_recovers_from_concurrent_singleton_insert(getter, existing):
    class FakeQuery:
        def __init__(self):
            self.calls = 0

        def filter(self, *_args):
            return self

        def first(self):
            self.calls += 1
            return None if self.calls == 1 else existing

    query = FakeQuery()
    db = SimpleNamespace(
        query=lambda _model: query,
        add=lambda _row: None,
        commit=lambda: (_ for _ in ()).throw(IntegrityError('insert', {}, Exception('duplicate'))),
        refresh=lambda _row: None,
        rollback=lambda: setattr(db, 'rolled_back', True),
        rolled_back=False,
    )

    assert getter(db) is existing
    assert db.rolled_back is True


def test_get_sab_status_parses_timeleft_eta_and_speed(monkeypatch):
    queue_payload = {
        'queue': {
            'kbpersec': '1024',
            'slots': [
                {
                    'nzo_id': 'NZO123',
                    'percentage': '55',
                    'status': 'Downloading',
                    'timeleft': '0:03:10',
                }
            ],
        }
    }

    monkeypatch.setattr(download_client_service, '_sab_api', lambda *_args, **params: queue_payload if params.get('mode') == 'queue' else {'history': {'slots': []}})
    status = download_client_service.get_sab_status(SimpleNamespace(), 'NZO123')

    assert status['progress_percent'] == 55
    assert status['eta_seconds'] == 190
    assert status['download_speed_bps'] == 1024 * 1024
    assert status['client_queue_position'] == 0
    assert status['is_complete'] is False
    assert status['not_found'] is False


def test_find_sab_nzo_for_release_skips_a_different_movie_edition(monkeypatch):
    release = 'Example Movie (2024) 1080p WEB-DL'
    slots = {
        'queue': [{'name': f'{release} Extended Cut', 'nzo_id': 'extended'}],
        'history': [{'name': release, 'nzo_id': 'standard'}],
    }
    monkeypatch.setattr(download_client_service, '_sab_api', lambda _settings, mode, **_kwargs: {mode: {'slots': slots[mode]}})

    assert download_client_service.find_sab_nzo_for_release(SimpleNamespace(), release) == 'standard'


def test_get_sab_status_from_snapshot_matches_get_sab_status_for_queued_item():
    queue_payload = {
        'queue': {
            'kbpersec': '1024',
            'slots': [
                {
                    'nzo_id': 'NZO123',
                    'percentage': '55',
                    'status': 'Downloading',
                    'timeleft': '0:03:10',
                }
            ],
        }
    }
    history_payload = {'history': {'slots': []}}

    status = download_client_service.get_sab_status_from_snapshot('NZO123', queue_payload, history_payload)

    assert status['progress_percent'] == 55
    assert status['eta_seconds'] == 190
    assert status['download_speed_bps'] == 1024 * 1024
    assert status['client_queue_position'] == 0
    assert status['is_complete'] is False
    assert status['not_found'] is False


def test_get_sab_status_from_snapshot_checks_history_when_not_in_queue():
    queue_payload = {'queue': {'slots': []}}
    history_payload = {
        'history': {
            'slots': [
                {'nzo_id': 'NZO_DONE', 'status': 'Completed', 'storage': '/complete/Some.Movie'},
            ],
        }
    }

    status = download_client_service.get_sab_status_from_snapshot('NZO_DONE', queue_payload, history_payload)

    assert status['is_complete'] is True
    assert status['save_path'] == '/complete/Some.Movie'
    assert status['not_found'] is False


def test_get_sab_status_from_snapshot_reports_not_found_when_absent_from_both():
    queue_payload = {'queue': {'slots': []}}
    history_payload = {'history': {'slots': []}}

    status = download_client_service.get_sab_status_from_snapshot('NZO_GHOST', queue_payload, history_payload)

    assert status['not_found'] is True


def test_get_sab_status_from_snapshot_matches_normalized_nzo_id():
    queue_payload = {
        'queue': {
            'slots': [
                {
                    'nzo_id': 12345,
                    'percentage': '0',
                    'status': 'Queued',
                }
            ],
        }
    }

    status = download_client_service.get_sab_status_from_snapshot('12345', queue_payload, {'history': {'slots': []}})

    assert status['not_found'] is False
    assert status['is_waiting'] is True
    assert status['sab_status'] == 'Queued'


def test_get_sab_queue_and_history_snapshot_fetches_both_once(monkeypatch):
    calls = []

    def fake_sab_api(_settings, **params):
        calls.append(params.get('mode'))
        if params.get('mode') == 'queue':
            return {'queue': {'slots': []}}
        return {'history': {'slots': []}}

    monkeypatch.setattr(download_client_service, '_sab_api', fake_sab_api)

    queue_data, history_data = download_client_service.get_sab_queue_and_history_snapshot(SimpleNamespace())

    assert calls == ['queue', 'history']
    assert queue_data == {'queue': {'slots': []}}
    assert history_data == {'history': {'slots': []}}


def test_get_sab_queue_and_history_snapshot_returns_none_pair_on_failure(monkeypatch):
    def failing_sab_api(_settings, **_params):
        raise RuntimeError('connection refused')

    monkeypatch.setattr(download_client_service, '_sab_api', failing_sab_api)

    queue_data, history_data = download_client_service.get_sab_queue_and_history_snapshot(SimpleNamespace())

    assert queue_data is None
    assert history_data is None


def test_get_sab_status_failure_reports_status_unavailable(monkeypatch):
    def failing_sab_api(_settings, **_params):
        raise RuntimeError('connection refused')

    monkeypatch.setattr(download_client_service, '_sab_api', failing_sab_api)

    status = download_client_service.get_sab_status(SimpleNamespace(), 'NZO-OFFLINE')

    assert status['status_unavailable'] is True
    assert status['not_found'] is False
    assert status['is_waiting'] is False


def test_get_qbt_status_failure_reports_status_unavailable(monkeypatch):
    def failing_session(_settings):
        raise RuntimeError('connection refused')

    monkeypatch.setattr(download_client_service, '_qbt_session', failing_session)

    status = download_client_service.get_qbt_status(SimpleNamespace(), 'abc123')

    assert status['status_unavailable'] is True
    assert status['not_found'] is False
    assert status['progress_percent'] == 0


def test_get_sab_status_head_slot_without_real_speed_is_waiting(monkeypatch):
    # A slot can occupy array position 0 and carry partial percentage (e.g.
    # from a brief article/par2 pre-check) without actually being the item
    # SAB is currently transferring. With no reported per-slot or queue-level
    # throughput, it should be treated as still waiting its turn rather than
    # "downloading".
    queue_payload = {
        'queue': {
            'slots': [
                {
                    'nzo_id': 'NZO-PRECHECK-ONLY',
                    'percentage': '1',
                    'status': 'Downloading',
                    'timeleft': '19:29',
                }
            ],
        }
    }

    monkeypatch.setattr(
        download_client_service,
        '_sab_api',
        lambda *_args, **params: queue_payload if params.get('mode') == 'queue' else {'history': {'slots': []}},
    )
    status = download_client_service.get_sab_status(SimpleNamespace(), 'NZO-PRECHECK-ONLY')

    assert status['is_waiting'] is True
    assert status['eta_seconds'] is None
    assert status['download_speed_bps'] == 0
    assert status['progress_percent'] == 1


def test_get_sab_status_head_slot_with_real_speed_is_not_waiting(monkeypatch):
    queue_payload = {
        'queue': {
            'slots': [
                {
                    'nzo_id': 'NZO-ACTUALLY-ACTIVE',
                    'percentage': '38',
                    'status': 'Downloading',
                    'timeleft': '1:26',
                    'kbpersec': '11800',
                }
            ],
        }
    }

    monkeypatch.setattr(
        download_client_service,
        '_sab_api',
        lambda *_args, **params: queue_payload if params.get('mode') == 'queue' else {'history': {'slots': []}},
    )
    status = download_client_service.get_sab_status(SimpleNamespace(), 'NZO-ACTUALLY-ACTIVE')

    assert status['is_waiting'] is False
    assert status['download_speed_bps'] == int(11800 * 1024)
    assert status['eta_seconds'] == 86


def test_set_sab_category_uses_change_cat_first(monkeypatch):
    calls = []

    def fake_sab_api(_settings, **params):
        calls.append(params)
        return {'status': True}

    monkeypatch.setattr(download_client_service, '_sab_api', fake_sab_api)

    ok = download_client_service.set_sab_category(SimpleNamespace(), 'NZO456', category='optimizarr')

    assert ok is True
    assert calls
    assert calls[0].get('mode') == 'change_cat'
    assert calls[0].get('value') == 'NZO456'
    assert calls[0].get('value2') == 'optimizarr'


def test_get_sab_completed_history_items_includes_ownership_category(monkeypatch):
    monkeypatch.setattr(
        download_client_service,
        '_sab_api',
        lambda *_args, **_params: {
            'history': {
                'slots': [{
                    'status': 'Completed',
                    'nzo_id': 'NZO123',
                    'name': 'Example.Release',
                    'storage': '/downloads/complete/Example.Release',
                    'category': 'optimizarr',
                }]
            }
        },
    )

    assert download_client_service.get_sab_completed_history_items(SimpleNamespace()) == [{
        'nzo_id': 'NZO123',
        'name': 'Example.Release',
        'save_path': '/downloads/complete/Example.Release',
        'category': 'optimizarr',
    }]


def test_set_sab_priority_pins_normal_priority_by_default(monkeypatch):
    calls = []

    def fake_sab_api(_settings, **params):
        calls.append(params)
        return {'status': True}

    monkeypatch.setattr(download_client_service, '_sab_api', fake_sab_api)

    ok = download_client_service.set_sab_priority(SimpleNamespace(), 'NZO456')

    assert ok is True
    assert calls
    assert calls[0].get('mode') == 'queue'
    assert calls[0].get('name') == 'priority'
    assert calls[0].get('value') == 'NZO456'
    assert calls[0].get('value2') == 0


def test_set_sab_priority_falls_back_when_first_attempt_fails(monkeypatch):
    calls = []

    def fake_sab_api(_settings, **params):
        calls.append(params)
        if params.get('mode') == 'queue':
            return {'status': False, 'error': 'nope'}
        return {'status': True}

    monkeypatch.setattr(download_client_service, '_sab_api', fake_sab_api)

    ok = download_client_service.set_sab_priority(SimpleNamespace(), 'NZO456')

    assert ok is True
    assert len(calls) == 2
    assert calls[1].get('mode') == 'change_priority'


def test_set_sab_priority_returns_false_without_nzo_id(monkeypatch):
    monkeypatch.setattr(download_client_service, '_sab_api', lambda *_a, **_kw: {'status': True})

    assert download_client_service.set_sab_priority(SimpleNamespace(), '') is False


def test_set_sab_category_and_priority_pauses_and_restores_position(monkeypatch):
    calls = []

    def fake_sab_api(_settings, **params):
        calls.append(params)
        if params.get('mode') == 'queue' and params.get('name') is None:
            return {
                'queue': {
                    'slots': [
                        {'nzo_id': 'ACTIVE', 'filename': 'Active.Release', 'percentage': '40', 'status': 'Downloading'},
                        {'nzo_id': 'NZO456', 'filename': 'Queued.Release', 'percentage': '0', 'status': 'Queued'},
                    ]
                }
            }
        if params.get('mode') == 'switch':
            return {'result': {'position': params.get('value2'), 'priority': 0}}
        return {'status': True}

    monkeypatch.setattr(download_client_service, '_sab_api', fake_sab_api)

    ok = download_client_service.set_sab_category_and_priority(SimpleNamespace(), 'NZO456', category='optimizarr')

    assert ok is True
    operations = [
        (call.get('mode'), call.get('name'), call.get('value'), call.get('value2'))
        for call in calls
        if call.get('mode') != 'queue' or call.get('name') is not None
    ]
    assert operations == [
        ('queue', 'priority', 'NZO456', -2),
        ('change_cat', None, 'NZO456', 'optimizarr'),
        ('queue', 'priority', 'NZO456', 0),
        ('switch', None, 'NZO456', 1),
    ]


def test_get_sab_status_prefers_mbps_over_mb_size_field(monkeypatch):
    queue_payload = {
        'queue': {
            'kbpersec': '1024',
            'slots': [
                {
                    'nzo_id': 'NZO999',
                    'percentage': '40',
                    'status': 'Downloading',
                    'timeleft': '0:01:10',
                    'mb': '8.05',
                    'mbps': '67',
                }
            ],
        }
    }

    monkeypatch.setattr(download_client_service, '_sab_api', lambda *_args, **params: queue_payload if params.get('mode') == 'queue' else {'history': {'slots': []}})
    status = download_client_service.get_sab_status(SimpleNamespace(), 'NZO999')

    assert status['download_speed_bps'] == 67 * 1024 * 1024


def test_get_qbt_status_marks_moving_state(monkeypatch):
    monkeypatch.setattr(download_client_service, '_qbt_session', lambda _s: object())
    monkeypatch.setattr(
        download_client_service,
        '_qbt_torrent_info',
        lambda _client, _hash: {
            'state': 'moving',
            'progress': 0,
            'eta': -1,
            'dlspeed': 0,
            'content_path': '/downloads/complete/Movie.2025.1080p',
        },
    )

    status = download_client_service.get_qbt_status(SimpleNamespace(), 'abc123')

    assert status['is_moving'] is True
    assert status['is_complete'] is False
    assert status['not_found'] is False


def test_get_qbt_status_marks_queued_download_as_waiting(monkeypatch):
    monkeypatch.setattr(download_client_service, '_qbt_session', lambda _s: object())
    monkeypatch.setattr(
        download_client_service,
        '_qbt_torrent_info',
        lambda _client, _hash: {
            'state': 'queuedDL',
            'progress': 0,
            'eta': 8640000,
            'dlspeed': 0,
            'content_path': '/downloads/incomplete/Queued.Movie.2025.1080p',
        },
    )

    status = download_client_service.get_qbt_status(SimpleNamespace(), 'abc123')

    assert status['is_waiting'] is True
    assert status['qbt_state'] == 'queuedDL'
    assert status['is_stalled'] is False
    assert status['is_complete'] is False
    assert status['not_found'] is False


def test_get_qbt_status_marks_error_state_as_failed(monkeypatch):
    monkeypatch.setattr(download_client_service, '_qbt_session', lambda _s: object())
    monkeypatch.setattr(
        download_client_service,
        '_qbt_torrent_info',
        lambda _client, _hash: {
            'state': 'error',
            'progress': 0.1,
            'eta': -1,
            'dlspeed': 0,
            'content_path': '/downloads/incomplete/Errored.Movie.2025.1080p',
        },
    )

    status = download_client_service.get_qbt_status(SimpleNamespace(), 'abc123')

    assert status['is_stalled'] is True
    assert status['is_failed'] is True
    assert status['is_complete'] is False


def test_get_qbt_status_marks_missing_files_as_failed(monkeypatch):
    monkeypatch.setattr(download_client_service, '_qbt_session', lambda _s: object())
    monkeypatch.setattr(
        download_client_service,
        '_qbt_torrent_info',
        lambda _client, _hash: {
            'state': 'missingFiles',
            'progress': 0.4,
            'eta': -1,
            'dlspeed': 0,
            'content_path': '/downloads/incomplete/Missing.Files.Movie.2025.1080p',
        },
    )

    status = download_client_service.get_qbt_status(SimpleNamespace(), 'abc123')

    assert status['is_failed'] is True


def test_get_qbt_status_stalled_download_is_not_marked_failed(monkeypatch):
    monkeypatch.setattr(download_client_service, '_qbt_session', lambda _s: object())
    monkeypatch.setattr(
        download_client_service,
        '_qbt_torrent_info',
        lambda _client, _hash: {
            'state': 'stalledDL',
            'progress': 0.2,
            'eta': -1,
            'dlspeed': 0,
            'content_path': '/downloads/incomplete/Stalled.Movie.2025.1080p',
        },
    )

    status = download_client_service.get_qbt_status(SimpleNamespace(), 'abc123')

    assert status['is_stalled'] is True
    assert status['is_failed'] is False


def test_get_qbt_status_stopped_state_marks_is_paused_not_stalled(monkeypatch):
    monkeypatch.setattr(download_client_service, '_qbt_session', lambda _s: object())
    monkeypatch.setattr(
        download_client_service,
        '_qbt_torrent_info',
        lambda _client, _hash: {
            'state': 'stoppedDL',
            'progress': 0.45,
            'eta': -1,
            'dlspeed': 0,
            'content_path': '/downloads/incomplete/User.Paused.Movie.2025.1080p',
        },
    )

    status = download_client_service.get_qbt_status(SimpleNamespace(), 'abc123')

    # A user-initiated pause is distinct from a transient stall -- it must not
    # be retried/timed-out like a genuine stall, and must be surfaced as paused.
    assert status['is_paused'] is True
    assert status['is_stalled'] is False
    assert status['is_failed'] is False


def test_get_qbt_status_paused_dl_legacy_state_marks_is_paused(monkeypatch):
    monkeypatch.setattr(download_client_service, '_qbt_session', lambda _s: object())
    monkeypatch.setattr(
        download_client_service,
        '_qbt_torrent_info',
        lambda _client, _hash: {
            'state': 'pausedDL',
            'progress': 0.1,
            'eta': -1,
            'dlspeed': 0,
            'content_path': '/downloads/incomplete/Legacy.Paused.Movie.2025.1080p',
        },
    )

    status = download_client_service.get_qbt_status(SimpleNamespace(), 'abc123')

    assert status['is_paused'] is True
    assert status['is_stalled'] is False


def test_qbt_session_accepts_204_login_success(monkeypatch):
    posts = []

    class Response:
        status_code = 204
        text = ''

        def raise_for_status(self):
            return None

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def post(self, path, data=None):
            posts.append((path, data))
            return Response()

    monkeypatch.setattr(download_client_service.httpx, 'Client', Client)
    monkeypatch.setattr(download_client_service.secrets_store, 'decrypt_secret', lambda value: value)

    settings = SimpleNamespace(host='http://qbit.local', port=8080, username='user', password='pass')

    client = download_client_service._qbt_session(settings)

    assert isinstance(client, Client)
    assert posts == [('/api/v2/auth/login', {'username': 'user', 'password': 'pass'})]


def test_get_sab_status_marks_moving_state(monkeypatch):
    queue_payload = {
        'queue': {
            'slots': [
                {
                    'nzo_id': 'NZO-MOVE',
                    'percentage': '0',
                    'status': 'Moving',
                    'timeleft': '0',
                }
            ],
        }
    }

    monkeypatch.setattr(
        download_client_service,
        '_sab_api',
        lambda *_args, **params: queue_payload if params.get('mode') == 'queue' else {'history': {'slots': []}},
    )
    status = download_client_service.get_sab_status(SimpleNamespace(), 'NZO-MOVE')

    assert status['is_moving'] is True
    assert status['is_complete'] is False
    assert status['not_found'] is False


def test_get_sab_status_marks_unpacking_state(monkeypatch):
    queue_payload = {
        'queue': {
            'slots': [
                {
                    'nzo_id': 'NZO-UNPACK',
                    'percentage': '0',
                    'status': 'Extracting',
                    'timeleft': '0:04:30',
                }
            ],
        }
    }

    monkeypatch.setattr(
        download_client_service,
        '_sab_api',
        lambda *_args, **params: queue_payload if params.get('mode') == 'queue' else {'history': {'slots': []}},
    )
    status = download_client_service.get_sab_status(SimpleNamespace(), 'NZO-UNPACK')

    assert status['is_unpacking'] is True
    assert status['is_waiting'] is False
    assert status['is_complete'] is False
    assert status['not_found'] is False
    assert status['eta_seconds'] == 270


def test_get_sab_status_marks_repairing_state_separately(monkeypatch):
    queue_payload = {
        'queue': {
            'slots': [
                {
                    'nzo_id': 'NZO-REPAIR',
                    'percentage': '0',
                    'status': 'Repairing',
                    'timeleft': '0:02:00',
                }
            ],
        }
    }

    monkeypatch.setattr(
        download_client_service,
        '_sab_api',
        lambda *_args, **params: queue_payload if params.get('mode') == 'queue' else {'history': {'slots': []}},
    )
    status = download_client_service.get_sab_status(SimpleNamespace(), 'NZO-REPAIR')

    assert status['is_repairing'] is True
    assert status['is_unpacking'] is False
    assert status['is_waiting'] is False
    assert status['is_complete'] is False
    assert status['not_found'] is False
    assert status['eta_seconds'] == 120


def test_get_sab_status_marks_queued_status_as_waiting(monkeypatch):
    queue_payload = {
        'queue': {
            'kbpersec': '1234',
            'mbps': '67',
            'timeleft': '0:01:30',
            'slots': [
                {
                    'nzo_id': 'NZO-QUEUED',
                    'percentage': '0',
                    'status': 'Queued',
                    'timeleft': '-',
                }
            ],
        }
    }

    monkeypatch.setattr(
        download_client_service,
        '_sab_api',
        lambda *_args, **params: queue_payload if params.get('mode') == 'queue' else {'history': {'slots': []}},
    )
    status = download_client_service.get_sab_status(SimpleNamespace(), 'NZO-QUEUED')

    assert status['is_waiting'] is True
    assert status['sab_status'] == 'Queued'
    assert status['eta_seconds'] is None
    assert status['download_speed_bps'] == 0
    assert status['is_stalled'] is False
    assert status['is_complete'] is False
    assert status['not_found'] is False


def test_get_sab_status_marks_queue_wide_pause_as_paused_for_active_slot(monkeypatch):
    queue_payload = {
        'queue': {
            'paused': True,
            'kbpersec': '0',
            'slots': [
                {
                    'nzo_id': 'NZO-QPAUSE',
                    'percentage': '24',
                    'status': 'Downloading',
                    'timeleft': '0:12:00',
                }
            ],
        }
    }

    monkeypatch.setattr(
        download_client_service,
        '_sab_api',
        lambda *_args, **params: queue_payload if params.get('mode') == 'queue' else {'history': {'slots': []}},
    )
    status = download_client_service.get_sab_status(SimpleNamespace(), 'NZO-QPAUSE')

    assert status['is_waiting'] is True
    assert str(status['sab_status']).strip().lower() == 'paused'
    assert status['progress_percent'] == 24
    assert status['eta_seconds'] is None
    assert status['download_speed_bps'] == 0
    assert status['is_stalled'] is False
    assert status['is_moving'] is False
    assert status['not_found'] is False


def test_get_sab_status_queue_wide_pause_does_not_override_moving_slot(monkeypatch):
    queue_payload = {
        'queue': {
            'paused': True,
            'slots': [
                {
                    'nzo_id': 'NZO-QPAUSE-MOVE',
                    'percentage': '100',
                    'status': 'Moving',
                    'timeleft': '0',
                }
            ],
        }
    }

    monkeypatch.setattr(
        download_client_service,
        '_sab_api',
        lambda *_args, **params: queue_payload if params.get('mode') == 'queue' else {'history': {'slots': []}},
    )
    status = download_client_service.get_sab_status(SimpleNamespace(), 'NZO-QPAUSE-MOVE')

    assert status['is_moving'] is True
    assert status['sab_status'] == 'Moving'
    assert status['is_waiting'] is False


def test_get_sab_status_queue_wide_pause_does_not_override_stalled_slot(monkeypatch):
    queue_payload = {
        'queue': {
            'paused': True,
            'slots': [
                {
                    'nzo_id': 'NZO-QPAUSE-STALL',
                    'percentage': '10',
                    'status': 'Stalled',
                    'timeleft': '0',
                }
            ],
        }
    }

    monkeypatch.setattr(
        download_client_service,
        '_sab_api',
        lambda *_args, **params: queue_payload if params.get('mode') == 'queue' else {'history': {'slots': []}},
    )
    status = download_client_service.get_sab_status(SimpleNamespace(), 'NZO-QPAUSE-STALL')

    assert status['is_stalled'] is True
    assert status['sab_status'] == 'Stalled'
    # A slot already reporting "Stalled" must never also be reclassified as
    # "waiting" just because it has no throughput -- that would park the
    # stall/retry timeout clock forever and the download would never time out.
    assert status['is_waiting'] is False


def test_get_sab_status_queue_failed_slot_marks_is_failed(monkeypatch):
    queue_payload = {
        'queue': {
            'slots': [
                {
                    'nzo_id': 'NZO-QUEUE-FAILED',
                    'percentage': '10',
                    'status': 'Failed',
                    'timeleft': '0',
                }
            ],
        }
    }

    monkeypatch.setattr(
        download_client_service,
        '_sab_api',
        lambda *_args, **params: queue_payload if params.get('mode') == 'queue' else {'history': {'slots': []}},
    )
    status = download_client_service.get_sab_status(SimpleNamespace(), 'NZO-QUEUE-FAILED')

    # An in-queue slot reporting "Failed" (not yet moved to history) must be
    # marked is_failed too, so it gets the same immediate-retry treatment as
    # a history "Failed" entry instead of waiting out the full stall timeout.
    assert status['is_stalled'] is True
    assert status['is_failed'] is True
    assert status['is_waiting'] is False


def test_get_sab_status_no_queue_wide_pause_leaves_active_slot_downloading(monkeypatch):
    queue_payload = {
        'queue': {
            'paused': False,
            'kbpersec': '512',
            'slots': [
                {
                    'nzo_id': 'NZO-ACTIVE-OK',
                    'percentage': '24',
                    'status': 'Downloading',
                    'timeleft': '0:12:00',
                }
            ],
        }
    }
    monkeypatch.setattr(
        download_client_service,
        '_sab_api',
        lambda *_args, **params: queue_payload if params.get('mode') == 'queue' else {'history': {'slots': []}},
    )
    status = download_client_service.get_sab_status(SimpleNamespace(), 'NZO-ACTIVE-OK')

    assert status['is_waiting'] is False
    assert status['sab_status'] == 'Downloading'
    assert status['eta_seconds'] == 720


def test_get_sab_status_does_not_apply_global_speed_to_later_queue_slot(monkeypatch):
    queue_payload = {
        'queue': {
            'kbpersec': '3400',
            'timeleft': '3:26:00',
            'slots': [
                {
                    'nzo_id': 'NZO-ACTIVE',
                    'percentage': '42',
                    'status': 'Downloading',
                    'timeleft': '0:22:00',
                },
                {
                    'nzo_id': 'NZO-WAITING',
                    'percentage': '0',
                    'status': 'Downloading',
                    'timeleft': '3:26:00',
                    'kbpersec': '3400',
                },
            ],
        }
    }

    monkeypatch.setattr(
        download_client_service,
        '_sab_api',
        lambda *_args, **params: queue_payload if params.get('mode') == 'queue' else {'history': {'slots': []}},
    )
    status = download_client_service.get_sab_status(SimpleNamespace(), 'NZO-WAITING')

    assert status['is_waiting'] is True
    assert status['client_queue_position'] == 1
    assert status['eta_seconds'] is None
    assert status['download_speed_bps'] == 0
    assert status['is_complete'] is False


def test_get_sab_status_history_failed_entry_marks_is_failed(monkeypatch):
    history_payload = {
        'history': {
            'slots': [
                {
                    'nzo_id': 'NZO-HIST-FAILED',
                    'status': 'Failed',
                }
            ],
        }
    }

    monkeypatch.setattr(
        download_client_service,
        '_sab_api',
        lambda *_args, **params: {'queue': {'slots': []}} if params.get('mode') == 'queue' else history_payload,
    )
    status = download_client_service.get_sab_status(SimpleNamespace(), 'NZO-HIST-FAILED')

    assert status['is_failed'] is True
    assert status['is_stalled'] is True
    assert status['is_complete'] is False
    assert status['not_found'] is False


def test_get_sab_status_history_completed_entry_is_not_marked_failed(monkeypatch):
    history_payload = {
        'history': {
            'slots': [
                {
                    'nzo_id': 'NZO-HIST-DONE',
                    'status': 'Completed',
                    'storage': '/downloads/complete/Finished.Movie.2025.1080p',
                }
            ],
        }
    }

    monkeypatch.setattr(
        download_client_service,
        '_sab_api',
        lambda *_args, **params: {'queue': {'slots': []}} if params.get('mode') == 'queue' else history_payload,
    )
    status = download_client_service.get_sab_status(SimpleNamespace(), 'NZO-HIST-DONE')

    assert status['is_complete'] is True
    assert status['is_failed'] is False
    assert status['not_found'] is False


def test_remove_qbt_torrent_refuses_completed_seed(monkeypatch):
    posts = []

    class FakeClient:
        def get(self, *_args, **_kwargs):
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: [{'state': 'seeding', 'progress': 1.0}],
            )

        def post(self, *args, **kwargs):
            posts.append((args, kwargs))
            return SimpleNamespace(raise_for_status=lambda: None)

    monkeypatch.setattr(download_client_service, '_qbt_session', lambda _settings: FakeClient())

    assert download_client_service.remove_qbt_torrent(SimpleNamespace(), 'ABC123', delete_files=True) is False
    assert posts == []


def test_remove_qbt_torrent_allows_incomplete_transfer(monkeypatch):
    posts = []

    class FakeClient:
        def get(self, *_args, **_kwargs):
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: [{'state': 'downloading', 'progress': 0.25}],
            )

        def post(self, *args, **kwargs):
            posts.append((args, kwargs))
            return SimpleNamespace(raise_for_status=lambda: None)

    monkeypatch.setattr(download_client_service, '_qbt_session', lambda _settings: FakeClient())

    assert download_client_service.remove_qbt_torrent(SimpleNamespace(), 'ABC123', delete_files=True) is True
    assert posts[0][1]['data'] == {'hashes': 'abc123', 'deleteFiles': 'true'}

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


# ─────────────────────────────────────────────────────────────────────────────
# Category, finished-seed removal and connection-test warnings
# ─────────────────────────────────────────────────────────────────────────────

class _CategoryClient:
    """Fake qBittorrent session recording posts; the torrent appears after N lookups."""

    def __init__(self, *, create_status=200, visible_after=0):
        self.posts = []
        self.lookups = 0
        self.create_status = create_status
        self.visible_after = visible_after
        self.torrent = {'hash': 'abc123', 'tags': '', 'category': 'prowlarr'}

    def get(self, _url, **_kwargs):
        self.lookups += 1
        visible = self.lookups > self.visible_after
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: [dict(self.torrent)] if visible else [])

    def post(self, url, data=None, **_kwargs):
        self.posts.append((url, data))
        status = 200
        if url.endswith('/createCategory'):
            status = self.create_status
        elif self.lookups >= self.visible_after:
            if url.endswith('/addTags'):
                self.torrent['tags'] = ', '.join(filter(None, [self.torrent['tags'], data['tags']]))
            elif url.endswith('/setCategory'):
                self.torrent['category'] = data['category']
        return SimpleNamespace(status_code=status, raise_for_status=lambda: None)

    def urls(self):
        return [url.rsplit('/', 1)[-1] for url, _data in self.posts]


@pytest.mark.parametrize('create_status', [200, 409])
def test_mark_qbt_torrent_creates_category_without_tagging(monkeypatch, create_status):
    client = _CategoryClient(create_status=create_status)
    monkeypatch.setattr(download_client_service, '_qbt_session', lambda _s: client)

    assert download_client_service.mark_qbt_torrent(SimpleNamespace(), 'ABC123', category='opt-movies') is True

    # Only the name is sent: no save path, and an existing category (409) is not edited.
    assert ('/api/v2/torrents/createCategory', {'category': 'opt-movies'}) in client.posts
    assert 'editCategory' not in client.urls()
    assert ('/api/v2/torrents/setCategory', {'hashes': 'abc123', 'category': 'opt-movies'}) in client.posts
    assert 'addTags' not in client.urls()
    assert 'createTags' not in client.urls()
    assert 'removeTags' not in client.urls()
    assert 'setAutoManagement' not in client.urls()
    assert client.torrent == {'hash': 'abc123', 'tags': '', 'category': 'opt-movies'}


def test_mark_qbt_torrent_retries_until_torrent_is_indexed(monkeypatch):
    client = _CategoryClient(visible_after=2)
    sleeps = []
    monkeypatch.setattr(download_client_service, '_qbt_session', lambda _s: client)
    monkeypatch.setattr(download_client_service.time, 'sleep', lambda seconds: sleeps.append(seconds))

    assert download_client_service.mark_qbt_torrent(SimpleNamespace(), 'abc123', category='opt-movies') is True
    assert sleeps == [3, 3]
    assert client.torrent['category'] == 'opt-movies'
    assert client.torrent['tags'] == ''


def test_mark_qbt_torrent_gives_up_when_torrent_never_appears(monkeypatch):
    client = _CategoryClient(visible_after=99)
    monkeypatch.setattr(download_client_service, '_qbt_session', lambda _s: client)
    monkeypatch.setattr(download_client_service.time, 'sleep', lambda _seconds: None)

    assert download_client_service.mark_qbt_torrent(SimpleNamespace(), 'abc123', category='x', max_attempts=3) is False
    assert 'setCategory' not in client.urls()


def test_category_confirmation_preserves_existing_tags(monkeypatch):
    client = _CategoryClient()
    client.torrent['tags'] = 'optimizarr, personal'
    monkeypatch.setattr(download_client_service, '_qbt_session', lambda _s: client)

    assert download_client_service.mark_qbt_torrent(SimpleNamespace(), 'abc123', category='prowlarr')
    assert client.urls() == ['createCategory']
    assert client.torrent['tags'] == 'optimizarr, personal'


@pytest.mark.parametrize('value', ['', '   ', 'a\\b', 'a\x00b', 'tab\there', 'line\nbreak', '/lead', 'trail/', 'a//b'])
def test_normalize_download_category_rejects_bad_values(value):
    with pytest.raises(ValueError):
        download_client_service.normalize_download_category(value)


def test_normalize_download_category_trims():
    assert download_client_service.normalize_download_category('  tv/optimizarr ') == 'tv/optimizarr'
    assert download_client_service.configured_category(SimpleNamespace()) == 'optimizarr'
    assert download_client_service.configured_category(SimpleNamespace(category=' movies ')) == 'movies'


def _seed_client(info, posts):
    class FakeClient:
        def get(self, *_args, **_kwargs):
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: [info] if info else [])

        def post(self, *args, **kwargs):
            posts.append((args, kwargs))
            return SimpleNamespace(raise_for_status=lambda: None)

    return FakeClient()


@pytest.mark.parametrize('state', ['stoppedUP', 'pausedUP'])
def test_remove_finished_qbt_seed_deletes_stopped_complete_torrent(monkeypatch, state):
    posts = []
    monkeypatch.setattr(
        download_client_service, '_qbt_session', lambda _s: _seed_client({'state': state, 'progress': 1.0}, posts),
    )

    assert download_client_service.remove_finished_qbt_seed(SimpleNamespace(), 'ABC123', delete_files=True) is True
    assert posts[0][1]['data'] == {'hashes': 'abc123', 'deleteFiles': 'true'}


@pytest.mark.parametrize('info', [
    {'state': 'uploading', 'progress': 1.0},
    {'state': 'stalledUP', 'progress': 1.0},
    {'state': 'stoppedDL', 'progress': 0.5},
    {'state': 'stoppedUP', 'progress': 0.99},
    {'state': 'stoppedUP'},
    None,
])
def test_remove_finished_qbt_seed_refuses_anything_else(monkeypatch, info):
    posts = []
    monkeypatch.setattr(download_client_service, '_qbt_session', lambda _s: _seed_client(info, posts))

    assert download_client_service.remove_finished_qbt_seed(SimpleNamespace(), 'abc123', delete_files=True) is False
    assert posts == []


def test_remove_finished_qbt_seed_honours_confirm_on_fresh_info(monkeypatch):
    posts = []
    seen = []
    monkeypatch.setattr(
        download_client_service, '_qbt_session',
        lambda _s: _seed_client({'state': 'stoppedUP', 'progress': 1.0, 'ratio': 0.1}, posts),
    )

    result = download_client_service.remove_finished_qbt_seed(
        SimpleNamespace(), 'abc123', delete_files=True, confirm=lambda info: seen.append(info) or False,
    )
    assert result is False
    assert seen == [{'state': 'stoppedUP', 'progress': 1.0, 'ratio': 0.1}]
    assert posts == []


_LIMIT_PREFS = {
    'max_ratio_enabled': True, 'max_ratio': 2.0,
    'max_seeding_time_enabled': True, 'max_seeding_time': 100,
    'max_inactive_seeding_time_enabled': True, 'max_inactive_seeding_time': 30,
}


def _limit_torrent(**fields):
    return {
        'ratio': 0.5, 'ratio_limit': -2, 'seeding_time': 60, 'seeding_time_limit': -2,
        'inactive_seeding_time_limit': -2, 'last_activity': 1_000_000, **fields,
    }


def test_seeding_limit_units_and_global_fallback():
    reached = download_client_service.qbt_seeding_limit_reached
    now = 1_000_000 + 60

    assert reached(_limit_torrent(), _LIMIT_PREFS, now=now) is None
    assert 'ratio' in reached(_limit_torrent(ratio=2.0), _LIMIT_PREFS, now=now)
    # 100 minutes is 6000 seconds; 5999 seconds is not there yet.
    assert reached(_limit_torrent(seeding_time=5999), _LIMIT_PREFS, now=now) is None
    assert 'seeding time' in reached(_limit_torrent(seeding_time=6000), _LIMIT_PREFS, now=now)
    # -1 exempts the torrent, an explicit value overrides the global one.
    assert reached(_limit_torrent(seeding_time=6000, seeding_time_limit=-1), _LIMIT_PREFS, now=now) is None
    assert reached(_limit_torrent(seeding_time=6000, seeding_time_limit=200), _LIMIT_PREFS, now=now) is None
    assert reached(_limit_torrent(ratio=1.0, ratio_limit=1.0), _LIMIT_PREFS, now=now)
    # Disabled global limits and missing data never count.
    disabled = {key: (False if key.endswith('_enabled') else value) for key, value in _LIMIT_PREFS.items()}
    assert reached(_limit_torrent(ratio=9, seeding_time=10**9), disabled, now=now) is None
    assert reached(_limit_torrent(ratio=9, seeding_time=10**9), {}, now=now) is None
    assert reached({'ratio': 9, 'seeding_time': 10**9}, _LIMIT_PREFS, now=now) is None
    assert reached(_limit_torrent(ratio=-1), _LIMIT_PREFS, now=now) is None


def test_seeding_limit_inactive_needs_recent_seeding_observation():
    reached = download_client_service.qbt_seeding_limit_reached
    last_activity = 1_000_000
    now = last_activity + 45 * 60  # 45 minutes idle, limit is 30
    torrent = _limit_torrent(last_activity=last_activity)

    assert reached(torrent, _LIMIT_PREFS, now=now) is None
    # Seen seeding long before the limit was due: it may have been stopped by hand.
    assert reached(torrent, _LIMIT_PREFS, now=now, last_seen_seeding=last_activity + 60) is None
    # Seen seeding just before the limit was due: qBittorrent stopped it.
    assert 'inactive' in reached(torrent, _LIMIT_PREFS, now=now, last_seen_seeding=last_activity + 28 * 60)
    # Not idle long enough yet.
    assert reached(torrent, _LIMIT_PREFS, now=last_activity + 20 * 60, last_seen_seeding=last_activity + 19 * 60) is None


def test_sab_item_name_lookup_reads_queue_then_history(monkeypatch):
    def _api(_s, mode, **_k):
        if mode == 'queue':
            return {'queue': {'slots': [{'nzo_id': 'NZO-Q', 'filename': 'Queued.Release'}]}}
        return {'history': {'slots': [{'nzo_id': 'NZO-H', 'name': 'Done.Release'}, {'nzo_id': 'NZO-BLANK'}]}}

    monkeypatch.setattr(download_client_service, '_sab_api', _api)
    name = download_client_service.get_sab_item_name
    assert name(SimpleNamespace(), 'NZO-Q') == 'Queued.Release'
    assert name(SimpleNamespace(), 'NZO-H') == 'Done.Release'
    assert name(SimpleNamespace(), 'NZO-BLANK') is None
    assert name(SimpleNamespace(), 'NZO-MISSING') is None
    assert name(SimpleNamespace(), '') is None

    def _boom(_s, **_k):
        raise RuntimeError('down')

    monkeypatch.setattr(download_client_service, '_sab_api', _boom)
    assert name(SimpleNamespace(), 'NZO-Q') is None


def test_sab_category_folder_names_include_names_and_folders(monkeypatch):
    payload = {'config': {'categories': [
        {'name': '*', 'dir': ''},
        {'name': 'Movies', 'dir': 'films'},
        {'name': 'tv', 'dir': 'D:\\\\Usenet\\\\Series\\\\'},
        'junk',
    ]}}
    monkeypatch.setattr(download_client_service, '_sab_api', lambda _s, **_k: payload)
    names = download_client_service.get_sab_category_folder_names(SimpleNamespace())
    assert {'movies', 'films', 'tv', 'series'} <= names
    assert '*' not in names and '' not in names

    def _boom(_s, **_k):
        raise RuntimeError('down')

    monkeypatch.setattr(download_client_service, '_sab_api', _boom)
    assert download_client_service.get_sab_category_folder_names(SimpleNamespace()) is None


def test_seeding_limit_inactive_ignores_limits_too_short_to_tell_from_a_manual_stop():
    reached = download_client_service.qbt_seeding_limit_reached
    last_activity = 1_000_000
    prefs = {**_LIMIT_PREFS, 'max_inactive_seeding_time': 10}
    torrent = _limit_torrent(last_activity=last_activity)
    now = last_activity + 30 * 60

    # A 10 minute limit is not much longer than the gap between checks.
    assert reached(torrent, prefs, now=now, last_seen_seeding=last_activity + 9 * 60) is None
    # Seen seeding 7 minutes before a 30 minute limit was due: too early to be sure.
    assert reached(torrent, _LIMIT_PREFS, now=now + 3600, last_seen_seeding=last_activity + 23 * 60) is None
    assert reached(torrent, _LIMIT_PREFS, now=now + 3600, last_seen_seeding=last_activity + 25 * 60)


def test_seeding_limit_match_all_mode_requires_every_limit():
    reached = download_client_service.qbt_seeding_limit_reached
    prefs = {**_LIMIT_PREFS, 'max_inactive_seeding_time_enabled': False, 'share_limits_mode': 'MatchAll'}
    now = 1_000_060

    assert reached(_limit_torrent(ratio=2.0), prefs, now=now) is None
    both = reached(_limit_torrent(ratio=2.0, seeding_time=6000), prefs, now=now)
    assert 'ratio' in both and 'seeding time' in both
    # A per-torrent mode overrides the global one.
    assert reached(_limit_torrent(ratio=2.0, share_limits_mode='MatchAny'), prefs, now=now)
    assert reached(_limit_torrent(ratio=2.0, seeding_time=6000, share_limits_mode='MatchAll'), _LIMIT_PREFS, now=now) is None
    # A limit that cannot be checked blocks removal in this mode.
    with_seed_count = {**prefs, 'min_seed_count_enabled': True, 'min_seed_count': 5}
    assert reached(_limit_torrent(ratio=2.0, seeding_time=6000), with_seed_count, now=now) is None


@pytest.mark.parametrize(('action', 'expect_warning'), [(0, False), (1, True), (2, True), (3, True)])
def test_qbt_connection_test_warns_about_remove_action(monkeypatch, action, expect_warning):
    class FakeClient:
        def get(self, url, **_kwargs):
            if url.endswith('/version'):
                return SimpleNamespace(raise_for_status=lambda: None, text='v5.0.4\n')
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {'max_ratio_act': action})

    monkeypatch.setattr(download_client_service, '_qbt_session', lambda _s: FakeClient())

    result = download_client_service.test_qbt_connection(SimpleNamespace())
    assert result['success'] is True
    assert result['version'] == 'v5.0.4'
    assert ('warning' in result) is expect_warning
    if expect_warning:
        assert 'Stop torrent' in result['warning']


def test_qbt_connection_test_succeeds_when_preferences_unreadable(monkeypatch):
    class FakeClient:
        def get(self, url, **_kwargs):
            if url.endswith('/version'):
                return SimpleNamespace(raise_for_status=lambda: None, text='v4.6.7')
            raise RuntimeError('forbidden')

    monkeypatch.setattr(download_client_service, '_qbt_session', lambda _s: FakeClient())

    assert download_client_service.test_qbt_connection(SimpleNamespace()) == {'success': True, 'version': 'v4.6.7'}


@pytest.mark.parametrize(('categories', 'expect_warning'), [
    (['*', 'movies', 'Optimizarr'], False),
    (['*', 'movies'], True),
])
def test_sab_connection_test_warns_when_category_missing_and_never_creates_it(monkeypatch, categories, expect_warning):
    calls = []

    def fake_sab_api(_settings, **params):
        calls.append(params)
        if params.get('mode') == 'version':
            return {'version': '4.4.1'}
        if params.get('mode') == 'get_cats':
            return {'categories': categories}
        raise AssertionError(f'unexpected SABnzbd call: {params}')

    monkeypatch.setattr(download_client_service, '_sab_api', fake_sab_api)

    result = download_client_service.test_sab_connection(SimpleNamespace(category='optimizarr'))
    assert result['success'] is True
    assert result['version'] == '4.4.1'
    assert ('warning' in result) is expect_warning
    if expect_warning:
        # Optimizarr uploads the NZB itself, so Prowlarr's category plays no part.
        assert 'Prowlarr' not in result['warning']
        assert 'files new downloads under its Default category' in result['warning']
    assert [call['mode'] for call in calls] == ['version', 'get_cats']


def test_sab_connection_test_succeeds_when_categories_unreadable(monkeypatch):
    def fake_sab_api(_settings, **params):
        if params.get('mode') == 'version':
            return {'version': '4.4.1'}
        raise RuntimeError('boom')

    monkeypatch.setattr(download_client_service, '_sab_api', fake_sab_api)

    assert download_client_service.test_sab_connection(SimpleNamespace()) == {'success': True, 'version': '4.4.1'}


def test_strict_listings_return_none_when_client_unreadable(monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError('connection refused')

    monkeypatch.setattr(download_client_service, '_qbt_session', broken)
    monkeypatch.setattr(download_client_service, '_sab_api', broken)

    assert download_client_service.list_qbt_torrents(SimpleNamespace()) is None
    assert download_client_service.get_all_qbt_torrents(SimpleNamespace()) == []
    assert download_client_service.get_qbt_preferences(SimpleNamespace()) is None
    assert download_client_service.list_sab_nzo_ids(SimpleNamespace()) is None
    assert download_client_service.get_sab_item_category(SimpleNamespace(), 'NZO') is None


def test_sab_category_and_id_lookups(monkeypatch):
    def fake_sab_api(_settings, **params):
        if params.get('mode') == 'queue':
            return {'queue': {'slots': [{'nzo_id': 'NZO-Q', 'filename': 'Queued', 'cat': 'radarr'}]}}
        return {'history': {'slots': [{'nzo_id': 'NZO-H', 'name': 'Done', 'category': 'optimizarr'}]}}

    monkeypatch.setattr(download_client_service, '_sab_api', fake_sab_api)

    assert download_client_service.list_sab_nzo_ids(SimpleNamespace()) == {'NZO-Q', 'NZO-H'}
    assert download_client_service.get_sab_item_category(SimpleNamespace(), 'NZO-Q') == 'radarr'
    assert download_client_service.get_sab_item_category(SimpleNamespace(), 'NZO-H') == 'optimizarr'
    assert download_client_service.get_sab_item_category(SimpleNamespace(), 'NZO-MISSING') is None
    assert download_client_service.get_sab_queue_items(SimpleNamespace())[0]['category'] == 'radarr'

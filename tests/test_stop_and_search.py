"""Stopping an encode to search again, and the application log shown in the UI."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.api import routes
from app.core.database import SessionLocal, engine
from app.main import app
from app.models.download_job import DownloadJob, DownloadJobStatus
from app.models.job import Job
from app.models.library import Library, LibraryProfile
from app.services import app_log_service, download_monitor_service, job_service, optimization_service

SOURCE = '/media/Stop And Search (2025).mkv'


@pytest.fixture
def library(monkeypatch):
    monkeypatch.setattr(routes, '_record_log_event', lambda *_a, **_k: None)
    monkeypatch.setattr(download_monitor_service, 'can_attempt_download', lambda _db: True)
    monkeypatch.setattr(job_service, '_get_settings', lambda _db: object())
    monkeypatch.setattr(optimization_service, 'stop_active_ffmpeg', lambda *_a, **_k: None)
    monkeypatch.setattr(optimization_service, 'delete_workspace', lambda *_a, **_k: None)
    monkeypatch.setattr('app.services.job_timing_service.stop_encode_timing', lambda *_a, **_k: None)
    with SessionLocal() as db:
        db.query(DownloadJob).delete()
        db.query(Job).delete()
        db.query(LibraryProfile).delete()
        db.query(Library).delete()
        db.commit()
        lib = Library(name='Movies', path='/media', enabled=True)
        db.add(lib)
        db.commit()
        db.add(LibraryProfile(library_id=lib.id, download_enabled=True))
        db.commit()
        yield lib.id
    with SessionLocal() as db:
        db.query(DownloadJob).delete()
        db.query(Job).delete()
        db.commit()


def _encode_job(db, library_id, status='running'):
    job = Job(input_path=SOURCE, library_id=library_id, status=status, progress_percent=12)
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def _download_job(db, library_id, **fields):
    dj = DownloadJob(library_id=library_id, source_file_path=SOURCE, **fields)
    db.add(dj)
    db.commit()
    db.refresh(dj)
    return dj


def _encode_jobs_created(monkeypatch):
    created = []

    def create_job(db, source, **_kwargs):
        job = Job(input_path=source, library_id=_kwargs.get('library_id'), status='queued')
        db.add(job)
        db.commit()
        db.refresh(job)
        created.append(job.id)
        return job

    monkeypatch.setattr(download_monitor_service, 'create_job', create_job)
    monkeypatch.setattr(download_monitor_service, 'probe_video_height', lambda _p: 2160)
    monkeypatch.setattr(download_monitor_service, 'is_hdr_video', lambda _p: False)
    return created


def test_stopping_an_encode_to_search_marks_the_fallback_job_as_a_search_the_user_asked_for(library):
    with SessionLocal() as db:
        encode_id = _encode_job(db, library).id
        dj_id = _download_job(db, library, status=DownloadJobStatus.waiting_encode.value, encode_job_id=encode_id).id

    with TestClient(app) as client:
        response = client.post(f'/jobs/{encode_id}/discard-progress')
    assert response.status_code == 200
    assert response.json()['status'] == 'cancelled'

    with SessionLocal() as db:
        dj = db.get(DownloadJob, dj_id)
        assert dj.status == DownloadJobStatus.pending.value
        assert dj.manual_search is True
        assert dj.encode_job_id == encode_id


def test_stopping_an_encode_that_never_had_a_download_job_creates_a_marked_one(library):
    with SessionLocal() as db:
        encode_id = _encode_job(db, library).id

    with TestClient(app) as client:
        assert client.post(f'/jobs/{encode_id}/discard-progress').status_code == 200

    with SessionLocal() as db:
        dj = db.query(DownloadJob).one()
        assert dj.status == DownloadJobStatus.pending.value
        assert dj.manual_search is True
        assert dj.encode_job_id == encode_id


def test_search_the_user_asked_for_that_finds_nothing_does_not_start_the_encode_again(library, monkeypatch):
    created = _encode_jobs_created(monkeypatch)
    events = []
    monkeypatch.setattr(
        download_monitor_service.broker, 'publish_system_event', lambda event, **data: events.append((event, data)),
    )
    with SessionLocal() as db:
        lib = db.get(Library, library)
        dj = _download_job(db, library, status=DownloadJobStatus.searching.value, manual_search=True)
        download_monitor_service._fallback_to_encode(db, dj, lib, lib.profile)
        db.refresh(dj)

        assert created == []
        assert db.query(Job).count() == 0
        assert dj.status == DownloadJobStatus.failed.value
        assert dj.error_message == 'No download found'
        assert dj.completed_at is not None
        # Nothing may open a new automatic attempt for this file behind the user's back.
        assert download_monitor_service._download_attempts_are_closed(dj) is True
        assert download_monitor_service.download_job_exists_for_source(db, SOURCE, library) is True
    assert [event for event, _data in events] == ['download_search_stopped']


def test_automatic_search_that_finds_nothing_still_falls_back_to_encode(library, monkeypatch):
    created = _encode_jobs_created(monkeypatch)
    with SessionLocal() as db:
        lib = db.get(Library, library)
        dj = _download_job(db, library, status=DownloadJobStatus.searching.value)
        download_monitor_service._fallback_to_encode(db, dj, lib, lib.profile)
        db.refresh(dj)

        assert dj.status == DownloadJobStatus.waiting_encode.value
        assert created == [dj.encode_job_id]


def test_encode_button_sends_a_stopped_job_to_the_encoder(library, monkeypatch):
    created = _encode_jobs_created(monkeypatch)
    with SessionLocal() as db:
        dj_id = _download_job(
            db, library, status=DownloadJobStatus.failed.value, manual_search=True,
            error_message='No download found', encode_job_id=4242,
        ).id

    with TestClient(app) as client:
        response = client.post(f'/download-jobs/{dj_id}/encode')
    assert response.status_code == 200
    payload = response.json()
    assert payload['status'] == DownloadJobStatus.waiting_encode.value
    assert payload['manual_search'] is False

    with SessionLocal() as db:
        dj = db.get(DownloadJob, dj_id)
        assert created == [dj.encode_job_id]
        assert dj.error_message is None


def test_encode_button_is_refused_for_a_job_that_is_still_working(library, monkeypatch):
    created = _encode_jobs_created(monkeypatch)
    with SessionLocal() as db:
        dj_id = _download_job(db, library, status=DownloadJobStatus.searching.value).id

    with TestClient(app) as client:
        assert client.post(f'/download-jobs/{dj_id}/encode').status_code == 409
        assert client.post('/download-jobs/999999/encode').status_code == 404
    assert created == []


def test_searching_again_keeps_the_job_from_encoding_on_its_own(library, monkeypatch):
    monkeypatch.setattr(routes.broker, 'publish_system_event', lambda *_a, **_k: None)
    with SessionLocal() as db:
        dj_id = _download_job(
            db, library, status=DownloadJobStatus.failed.value, manual_search=True,
            error_message='No download found', encode_job_id=4242,
        ).id

    with TestClient(app) as client:
        response = client.post(f'/download-jobs/{dj_id}/retry')
    assert response.status_code == 200
    assert response.json()['manual_search'] is True
    assert response.json()['status'] == DownloadJobStatus.pending.value


def test_existing_databases_get_the_new_column():
    with engine.connect() as connection:
        columns = {row[1] for row in connection.execute(text('PRAGMA table_info(download_jobs)'))}
    assert 'manual_search' in columns


# ── Application log ──────────────────────────────────────────────────────────

LOG = (
    '2026-12-30 21:00:36 INFO [app.services.download_monitor_service] Download job 673 match\n'
    '2026-12-30 21:00:37 WARNING [app.services.download_monitor_service] does not match profile\n'
    '2026-12-30 21:00:38 ERROR [app.workers.queue] Worker failed\n'
    'Traceback (most recent call last):\n'
    '  File "x.py", line 1, in <module>\n'
    'ValueError: boom\n'
    '2026-12-30 21:00:39 DEBUG [app.core] detail\n'
)


@pytest.fixture
def log_dir(tmp_path, monkeypatch):
    monkeypatch.setenv('OPTIMIZARR_LOG_DIR', str(tmp_path))
    return tmp_path


def test_log_entries_are_parsed_oldest_first_with_tracebacks_attached(log_dir):
    (log_dir / 'optimizarr.log').write_text(LOG, encoding='utf-8')
    entries = app_log_service.read_entries()

    assert [entry['level'] for entry in entries] == ['INFO', 'WARNING', 'ERROR', 'DEBUG']
    assert entries[0] == {
        'id': 0, 'time': '2026-12-30 21:00:36', 'level': 'INFO',
        'logger': 'app.services.download_monitor_service', 'message': 'Download job 673 match',
    }
    assert entries[2]['message'].endswith('ValueError: boom')
    assert entries[2]['message'].startswith('Worker failed\nTraceback')


def test_log_entries_can_be_limited_to_a_level_and_a_count(log_dir):
    (log_dir / 'optimizarr.log').write_text(LOG, encoding='utf-8')

    assert [entry['level'] for entry in app_log_service.read_entries(min_level='warning')] == ['WARNING', 'ERROR']
    newest = app_log_service.read_entries(limit=2)
    assert [entry['level'] for entry in newest] == ['ERROR', 'DEBUG']


def test_log_reads_on_into_the_rotated_file_when_the_current_one_is_short(log_dir):
    (log_dir / 'optimizarr.log.1').write_text('2026-12-30 20:00:00 INFO [app] older\n', encoding='utf-8')
    (log_dir / 'optimizarr.log').write_text('2026-12-30 21:00:00 INFO [app] newer\n', encoding='utf-8')

    assert [entry['message'] for entry in app_log_service.read_entries()] == ['older', 'newer']


def test_missing_log_file_reads_as_empty(log_dir):
    assert app_log_service.read_entries() == []


def test_only_the_end_of_a_large_log_is_read(log_dir, monkeypatch):
    monkeypatch.setattr(app_log_service, '_MAX_TAIL_BYTES', 120)
    lines = ''.join(f'2026-12-30 21:00:{i:02d} INFO [app] line {i}\n' for i in range(30))
    (log_dir / 'optimizarr.log').write_text(lines, encoding='utf-8')

    entries = app_log_service.read_entries()
    assert 0 < len(entries) < 30
    assert entries[-1]['message'] == 'line 29'
    assert all(entry['message'].startswith('line ') for entry in entries)


def test_log_endpoints_serve_the_file(log_dir):
    with TestClient(app) as client:
        assert client.get('/logs/app').json() == []
        assert client.get('/logs/app/download').status_code == 404

        (log_dir / 'optimizarr.log').write_text(LOG, encoding='utf-8')
        entries = client.get('/logs/app', params={'level': 'ERROR'}).json()
        assert [entry['level'] for entry in entries] == ['ERROR']

        download = client.get('/logs/app/download')
        assert download.status_code == 200
        assert 'Download job 673 match' in download.text
        assert client.get('/logs/app', params={'limit': 0}).status_code == 422

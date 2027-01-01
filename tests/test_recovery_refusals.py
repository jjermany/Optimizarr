"""Idle recovery must not repeat the same refused match every 30 seconds."""
from __future__ import annotations

import logging
from types import SimpleNamespace

from app.core.database import SessionLocal
from app.models.download_job import DownloadJob, DownloadJobStatus
from app.models.library import Library, LibraryProfile
from app.services import download_monitor_service
from app.services.download_client_service import _QBT_COMPLETE_STATES

NAME = '28.Years.Later.2025.REPACK.UHD.BluRay.2160p.DDP.7.1.DV.HDR10Plus.x265-GRP.mp4'
HASH = 'a' * 40
QBT = SimpleNamespace(enabled=True)
SAB = SimpleNamespace(enabled=False)


def _setup(db):
    db.query(DownloadJob).delete()
    db.query(LibraryProfile).delete()
    db.query(Library).delete()
    db.commit()
    library = Library(name='Movies', path='/media-refusal', enabled=True)
    db.add(library)
    db.commit()
    db.add(LibraryProfile(library_id=library.id, download_enabled=True, target_resolution=1080))
    dj = DownloadJob(
        library_id=library.id,
        source_file_path='/media-refusal/28 Years Later (2025)/28 Years Later (2025).mkv',
        status=DownloadJobStatus.failed.value,
        client_type='qbittorrent',
    )
    db.add(dj)
    db.commit()
    db.refresh(dj)
    return dj


def _torrent(name=NAME, torrent_hash=HASH):
    return {'hash': torrent_hash, 'name': name, 'state': sorted(_QBT_COMPLETE_STATES)[0], 'content_path': '/dl/x'}


def _run(db, dj, torrents):
    qbt_map = {t['hash']: t for t in torrents}
    return download_monitor_service._import_completed_qbt_candidates(db, QBT, SAB, None, qbt_map, torrents, [dj], context='scan')


def _refusals(caplog):
    return [r for r in caplog.records if 'does not match profile' in r.getMessage()]


def test_a_refused_match_is_logged_once_not_on_every_pass(caplog):
    caplog.set_level(logging.INFO)
    with SessionLocal() as db:
        dj = _setup(db)
        for _ in range(5):
            assert _run(db, dj, [_torrent()]) == 0
    assert len(_refusals(caplog)) == 1
    assert len([r for r in caplog.records if ' match: ' in r.getMessage()]) == 1


def test_the_job_is_looked_at_again_when_qbittorrent_holds_something_new(caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    imported = []
    monkeypatch.setattr(download_monitor_service, '_import_file', lambda _db, job, path, *_a, **_k: imported.append(path))
    with SessionLocal() as db:
        dj = _setup(db)
        _run(db, dj, [_torrent()])
        good = _torrent('28.Years.Later.2025.1080p.WEB-DL.H265-GRP', 'b' * 40)
        good['added_on'] = 10
        assert _run(db, dj, [_torrent(), good]) == 1
    assert imported == ['/dl/x']


def test_a_refusal_is_forgotten_after_an_hour(caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    with SessionLocal() as db:
        dj = _setup(db)
        _run(db, dj, [_torrent()])
        signature, when = download_monitor_service._recovery_refusals[dj.id]
        download_monitor_service._recovery_refusals[dj.id] = (signature, when - 3601)
        _run(db, dj, [_torrent()])
    assert len(_refusals(caplog)) == 2


def test_an_unrelated_torrent_arriving_does_not_repeat_the_refusal(caplog):
    caplog.set_level(logging.INFO)
    with SessionLocal() as db:
        dj = _setup(db)
        _run(db, dj, [_torrent()])
        unrelated = _torrent('Gladiator.II.2024.1080p.AMZN.WEB-DL.H.264-GRP.mkv', 'c' * 40)
        _run(db, dj, [_torrent(), unrelated])
    assert len(_refusals(caplog)) == 1
    assert len([r for r in caplog.records if ' match: ' in r.getMessage()]) == 1


def test_a_match_that_is_still_downloading_is_logged_once_then_imported_when_it_finishes(caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    imported = []
    monkeypatch.setattr(download_monitor_service, '_import_file', lambda _db, job, path, *_a, **_k: imported.append(path))
    with SessionLocal() as db:
        dj = _setup(db)
        downloading = _torrent('28.Years.Later.2025.1080p.WEB-DL.H265-GRP', 'b' * 40)
        downloading['state'] = 'downloading'
        for _ in range(5):
            assert _run(db, dj, [downloading]) == 0
        assert len([r for r in caplog.records if ' match: ' in r.getMessage()]) == 1

        finished = {**downloading, 'state': sorted(_QBT_COMPLETE_STATES)[0]}
        assert _run(db, dj, [finished]) == 1
    assert imported == ['/dl/x']

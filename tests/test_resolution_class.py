"""A frame is named by the standard frame it fills, not by its height alone."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api import routes
from app.core.database import SessionLocal
from app.core.resolution import meets_minimum_resolution, resolution_class
from app.main import app
from app.models.job import Job
from app.services import discovery_service, optimization_service


@pytest.mark.parametrize(
    ('width', 'height', 'expected'),
    [
        (3840, 2160, 2160),
        (3840, 1600, 2160),   # 2.39:1 film, bars cropped
        (3840, 1608, 2160),
        (4096, 2160, 2160),   # cinema 4K is not 8K
        (5120, 2160, 2160),
        (2880, 2160, 2160),   # 4:3 at full height
        (2560, 1440, 1440),
        (2560, 1066, 1440),
        (3440, 1440, 1440),   # ultrawide monitor capture
        (1920, 1080, 1080),
        (1920, 800, 1080),
        (1920, 1040, 1080),
        (1440, 1080, 1080),
        (1280, 720, 720),
        (1280, 536, 720),
        (720, 576, 576),
        (720, 480, 480),
        (640, 360, 360),      # below every standard: its own height
        (None, 2160, 2160),
        (None, 2000, 2160),
        (None, 1080, 1080),
        (None, None, None),
    ],
)
def test_resolution_class(width, height, expected):
    assert resolution_class(width, height) == expected


def test_minimum_is_met_by_class_or_by_height():
    assert meets_minimum_resolution(3840, 1600, 2160)
    assert not meets_minimum_resolution(1920, 800, 2160)
    assert not meets_minimum_resolution(None, 1600, 2160)
    # A minimum that is not a standard height still compares against the real height.
    assert meets_minimum_resolution(None, 1200, 1200)
    assert not meets_minimum_resolution(None, None, 480)


def _scan(client, library_path, profile):
    created = client.post('/libraries', json={'name': 'Films', 'path': str(library_path), 'enabled': True})
    assert created.status_code == 201
    library_id = created.json()['id']
    assert client.put(f'/libraries/{library_id}/profile', json=profile).status_code == 200
    scanned = client.post(f'/libraries/{library_id}/scan')
    assert scanned.status_code == 200
    return scanned.json()['created_jobs']


def _library(monkeypatch, tmp_path, frames, *, hdr):
    media_root = tmp_path / 'media'
    library_path = media_root / 'films'
    library_path.mkdir(parents=True)
    for name in frames:
        (library_path / name).write_text('video')
    monkeypatch.setattr(routes, 'MEDIA_ROOT', media_root)
    monkeypatch.setattr(discovery_service, 'probe_video_width', lambda path: frames[Path(path).name][0])
    monkeypatch.setattr(discovery_service, 'probe_video_height', lambda path: frames[Path(path).name][1])
    monkeypatch.setattr(discovery_service, 'is_hdr_video', lambda _: hdr)
    return library_path


def test_scan_accepts_cropped_4k_for_a_2160p_library(monkeypatch, tmp_path):
    # Neither name says 4K, so only the frame can decide.
    library_path = _library(
        monkeypatch, tmp_path,
        {'Cropped Film (2021).mkv': (3840, 1600), 'Small Film (2020).mkv': (1920, 800)},
        hdr=True,
    )

    with TestClient(app) as client:
        created_jobs = _scan(client, library_path, {'hdr_only': True, 'minimum_source_resolution': 2160})

        assert [Path(job['source_path']).name for job in created_jobs] == ['Cropped Film (2021).mkv']
        listed = client.get('/jobs').json()
        job = next(
            item for item in (listed['items'] if isinstance(listed, dict) else listed)
            if item['source_path'] == created_jobs[0]['source_path']
        )
        assert job['source_resolution'] == 1600
        assert job['source_width'] == 3840
        assert job['source_resolution_class'] == 2160

    with SessionLocal() as db:
        stored = db.query(Job).filter(Job.input_path == created_jobs[0]['source_path']).one()
        assert (stored.source_width, stored.source_resolution) == (3840, 1600)


def test_scan_queues_a_wide_source_that_is_shorter_than_the_target(monkeypatch, tmp_path):
    # 2560x1066 is 1440p; it is wider than a 1080p frame though not as tall.
    library_path = _library(
        monkeypatch, tmp_path,
        {'Wide Film (2019).mkv': (2560, 1066), 'Already 1080 (2018).mkv': (1920, 800)},
        hdr=False,
    )

    with TestClient(app) as client:
        created_jobs = _scan(
            client, library_path,
            {'hdr_only': False, 'tone_map_hdr': False, 'minimum_source_resolution': 1440, 'target_resolution': 1080},
        )

    assert [Path(job['source_path']).name for job in created_jobs] == ['Wide Film (2019).mkv']


class _Settings:
    workspace_root = None
    profile_snapshot_json = (
        '{"output_suffix":"-2160p","container":"mkv","output_conflict_policy":"overwrite",'
        '"target_resolution":2160,"minimum_source_resolution":2160}'
    )


def _skip_reason(monkeypatch, tmp_path, width, height):
    input_path = tmp_path / 'film.mkv'
    input_path.write_text('placeholder')
    _Settings.workspace_root = str(tmp_path / 'work')
    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: height)
    monkeypatch.setattr(optimization_service, '_probe_width', lambda _: width)
    monkeypatch.setattr(optimization_service, 'audio_language_problem', lambda *_: None)
    metrics = optimization_service.optimize_video(str(input_path), _Settings())
    assert metrics.status == 'skipped'
    return metrics.skipped_reason


def test_encoder_counts_cropped_4k_as_meeting_a_2160p_minimum(monkeypatch, tmp_path):
    # Past the minimum check; stopped only because it already fits the 2160p target.
    assert _skip_reason(monkeypatch, tmp_path, 3840, 1600) == 'source_height_below_target'


def test_encoder_still_refuses_a_source_below_the_minimum(monkeypatch, tmp_path):
    assert _skip_reason(monkeypatch, tmp_path, 1920, 800) == 'source_height_below_threshold'

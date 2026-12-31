"""The per-library audio language: track choice, refusal, and release filtering."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.database import SessionLocal, engine
from app.main import app
from app.models.library import Library, LibraryProfile
from app.services import audio_language, download_monitor_service, optimization_service
from app.services.audio_language import pick_audio_track, release_is_in_another_language


def _stream(language=None, default=False):
    stream = {'disposition': {'default': 1 if default else 0}}
    if language is not None:
        stream['tags'] = {'language': language}
    return stream


GERMAN_DEFAULT_WITH_ENGLISH = [_stream('ger', default=True), _stream('eng')]


# ── Choosing the track ───────────────────────────────────────────────────────

def test_without_a_preference_the_default_track_is_kept():
    assert pick_audio_track(GERMAN_DEFAULT_WITH_ENGLISH, '') == ('default', 0)
    assert pick_audio_track([_stream('ger'), _stream('eng', default=True)], '') == ('default', 1)
    assert pick_audio_track([_stream('ger'), _stream('eng')], '') == ('default', 0)


def test_english_is_picked_even_when_german_is_the_default_track():
    assert pick_audio_track(GERMAN_DEFAULT_WITH_ENGLISH, 'eng') == ('matched', 1)


@pytest.mark.parametrize('tag', ['eng', 'en', 'EN', 'English', 'en-US', 'en_GB'])
def test_every_way_of_writing_the_language_is_understood(tag):
    assert pick_audio_track([_stream('ger', default=True), _stream(tag)], 'eng') == ('matched', 1)


def test_of_several_tracks_in_the_language_the_default_one_wins_then_the_first():
    assert pick_audio_track([_stream('eng'), _stream('eng', default=True)], 'eng') == ('matched', 1)
    assert pick_audio_track([_stream('ger', default=True), _stream('eng'), _stream('eng')], 'eng') == ('matched', 1)


def test_a_file_with_only_other_languages_has_no_usable_track():
    assert pick_audio_track([_stream('ger', default=True), _stream('fre')], 'eng')[0] == 'missing'


@pytest.mark.parametrize('tag', [None, '', 'und'])
def test_an_untagged_track_is_trusted_rather_than_refused(tag):
    assert pick_audio_track([_stream(tag, default=True)], 'eng') == ('untagged', 0)
    assert pick_audio_track([_stream('ger'), _stream(tag, default=True)], 'eng') == ('untagged', 1)


def test_an_unreadable_file_and_an_unknown_setting_fall_back_to_the_default_track():
    assert pick_audio_track([], 'eng') == ('default', 0)
    assert pick_audio_track(GERMAN_DEFAULT_WITH_ENGLISH, 'klingon') == ('default', 0)
    assert audio_language.normalize_preference('ENG ') == 'eng'
    assert audio_language.normalize_preference(None) == ''


# ── The encoder ──────────────────────────────────────────────────────────────

def test_the_encode_command_maps_the_english_track(monkeypatch):
    monkeypatch.setattr(optimization_service, '_probe_audio_streams', lambda _p: GERMAN_DEFAULT_WITH_ENGLISH)
    args = optimization_service._stream_map_args('/in.mkv', '/out.mp4', {'audio_language': 'eng'})
    assert args == ['-map', '0:v:0', '-map', '0:a:1?']


def test_the_encode_command_is_unchanged_without_the_setting(monkeypatch):
    monkeypatch.setattr(optimization_service, '_probe_audio_streams', lambda _p: GERMAN_DEFAULT_WITH_ENGLISH)
    assert optimization_service._stream_map_args('/in.mkv', '/out.mp4', {}) == ['-map', '0:v:0', '-map', '0:a:0?']
    assert optimization_service._stream_map_args('/in.mkv', '/out.mp4', {'audio_language': ''}) == [
        '-map', '0:v:0', '-map', '0:a:0?',
    ]


def test_a_file_without_the_language_is_refused_before_anything_is_encoded(monkeypatch, tmp_path):
    source = tmp_path / 'Film (2025).mkv'
    source.write_bytes(b'x')
    monkeypatch.setattr(optimization_service, '_probe_audio_streams', lambda _p: [_stream('ger', default=True)])
    monkeypatch.setattr(optimization_service, '_probe_height', lambda _p: 2160)
    monkeypatch.setattr(
        optimization_service, '_profile_from_settings',
        lambda _s: {'audio_language': 'eng', 'container': 'mkv', 'target_resolution': 1080},
    )
    monkeypatch.setattr(
        optimization_service.subprocess, 'Popen',
        lambda *_a, **_k: pytest.fail('ffmpeg must not be started'),
    )
    settings = SimpleNamespace(workspace_root=str(tmp_path / 'ws'))

    metrics = optimization_service.optimize_video(str(source), settings, job_id=1)

    assert metrics.status == 'failed'
    assert metrics.skipped_reason == 'audio_language_missing'
    assert metrics.error_message == 'No English audio track in the source file; nothing was encoded.'
    assert source.exists()


def test_building_a_command_for_a_file_without_the_language_raises(monkeypatch):
    monkeypatch.setattr(optimization_service, '_probe_audio_streams', lambda _p: [_stream('ger', default=True)])
    with pytest.raises(optimization_service.AudioLanguageMissing):
        optimization_service._stream_map_args('/in.mkv', '/out.mp4', {'audio_language': 'eng'})


def test_the_job_snapshot_carries_the_language():
    from app.services.job_service import _profile_snapshot
    import json

    profile = LibraryProfile(library_id=1, audio_language='eng')
    with SessionLocal() as db:
        db.query(LibraryProfile).delete()
        db.query(Library).delete()
        db.commit()
        library = Library(name='Movies', path='/media-lang', enabled=True)
        db.add(library)
        db.commit()
        profile = LibraryProfile(library_id=library.id, audio_language='eng')
        db.add(profile)
        db.commit()
        db.refresh(profile)
        assert json.loads(_profile_snapshot(profile))['audio_language'] == 'eng'


# ── Releases ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('title', [
    'The.Toxic.Avenger.2025.GERMAN.1080p.WEB.H264-GRP',
    'The.Toxic.Avenger.2025.GERMAN.1080p.WEB-DL.H264-GRP',
    'The.Toxic.Avenger.2025.GERMAN.1080p.WEBDL.H264-GRP',
    'The.Toxic.Avenger.2025.FRENCH.1080p.WEB.H264-GRP',
    'The.Toxic.Avenger.2025.TRUEFRENCH.1080p.BluRay.x264-GRP',
    'The Toxic Avenger (2025) iTA 1080p WEB-DL x264',
    'The.Toxic.Avenger.2025.1080p.WEB-DL.LATINO.x264',
    'Show.S01E02.German.1080p.WEB.h264-GRP',
])
def test_a_release_in_another_language_only_is_rejected(title):
    assert release_is_in_another_language(title, 'eng') is True


@pytest.mark.parametrize('title', [
    'The.Toxic.Avenger.2025.1080p.WEB-DL.DDP5.1.H.264-GRP',            # names no language
    'The.Toxic.Avenger.2025.GERMAN.DL.1080p.WEB.H264-GRP',             # dual language
    'The.Toxic.Avenger.2025.German.DL.1080p.WEB-DL.H264-GRP',
    'The.Toxic.Avenger.2025.MULTi.1080p.WEB.H264-GRP',
    'The.Toxic.Avenger.2025.Dual.Audio.1080p.WEB.H264-GRP',
    'The.Toxic.Avenger.2025.iTA.ENG.1080p.WEB.H264-GRP',               # names ours too
    'The.Toxic.Avenger.2025.ENGLISH.1080p.WEB.H264-GRP',
    'The.French.Dispatch.2021.1080p.BluRay.x264-GRP',                  # a word of the title
    'The.Italian.Job.2003.1080p.BluRay.x264-GRP',
    'Russian.Doll.S01E01.1080p.WEB.H264-GRP',
    'German.Film.Without.A.Year.1080p',                                # nothing to go on
])
def test_a_release_that_has_or_may_have_the_language_is_accepted(title):
    assert release_is_in_another_language(title, 'eng') is False


def test_no_release_is_rejected_without_the_setting():
    assert release_is_in_another_language('Film.2025.GERMAN.1080p.WEB.H264-GRP', '') is False


def test_the_setting_works_for_other_languages_too():
    assert release_is_in_another_language('Film.2025.GERMAN.1080p.WEB.H264-GRP', 'ger') is False
    assert release_is_in_another_language('Film.2025.FRENCH.1080p.WEB.H264-GRP', 'ger') is True


def _release(title):
    return {'title': title, 'protocol': 'torrent', 'seeders': 50, 'size': 4_000_000_000, 'indexerId': 1}


def _profile(language):
    with SessionLocal() as db:
        db.query(LibraryProfile).delete()
        db.query(Library).delete()
        db.commit()
        library = Library(name='Movies', path='/media-lang', enabled=True)
        db.add(library)
        db.commit()
        profile = LibraryProfile(library_id=library.id, download_enabled=True, target_resolution=1080, audio_language=language)
        db.add(profile)
        db.commit()
        db.refresh(profile)
        db.expunge(profile)
        return profile


def test_search_skips_the_foreign_release_and_takes_the_dual_language_one():
    releases = [
        _release('Some.Film.2025.GERMAN.1080p.WEB.H265-GRP'),
        _release('Some.Film.2025.GERMAN.DL.1080p.WEB.H265-GRP'),
    ]
    source = '/media-lang/Some Film (2025)/Some Film (2025).mkv'

    best = download_monitor_service._select_best_release(releases, _profile('eng'), True, True, source_path=source)
    assert best['title'] == 'Some.Film.2025.GERMAN.DL.1080p.WEB.H265-GRP'

    only_foreign = download_monitor_service._select_best_release(releases[:1], _profile('eng'), True, True, source_path=source)
    assert only_foreign is None

    unset = download_monitor_service._select_best_release(releases[:1], _profile(''), True, True, source_path=source)
    assert unset['title'] == releases[0]['title']


# ── Settings ─────────────────────────────────────────────────────────────────

def test_the_language_can_be_set_cleared_and_is_validated():
    profile = _profile('')
    with TestClient(app) as client:
        url = f'/libraries/{profile.library_id}/profile'
        assert client.get(url).json()['audio_language'] == ''
        assert client.put(url, json={'audio_language': 'eng'}).json()['audio_language'] == 'eng'
        assert client.get(url).json()['audio_language'] == 'eng'
        assert client.put(url, json={'audio_language': ''}).json()['audio_language'] == ''
        assert client.put(url, json={'audio_language': 'klingon'}).status_code == 422


def test_existing_databases_get_the_column_with_the_old_behaviour():
    with engine.connect() as connection:
        columns = {row[1]: row[4] for row in connection.execute(text('PRAGMA table_info(library_profiles)'))}
    assert 'audio_language' in columns

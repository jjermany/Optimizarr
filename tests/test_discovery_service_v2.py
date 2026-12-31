from app.core.database import SessionLocal
from app.models.job import Job
from app.models.library import Library, LibraryProfile
from app.services.discovery_service import _prepare_probe_candidate
from pathlib import Path

def test_prepare_probe_candidate_skips_if_completed_job_exists(tmp_path):
    with SessionLocal() as db:
        db.query(Job).delete()
        db.query(LibraryProfile).delete()
        db.query(Library).delete()
        db.commit()

        library_path = tmp_path / "movies"
        library_path.mkdir()

        library = Library(name='Movies', path=str(library_path), enabled=True)
        db.add(library)
        db.commit()
        db.refresh(library)

        profile = LibraryProfile(library_id=library.id, output_suffix='-optimized')
        db.add(profile)
        db.commit()
        db.refresh(profile)

        # Create a completed job in the database
        output_file = library_path / "Example Movie (2023)-optimized.mkv"
        output_file.touch()
        completed_job = Job(
            input_path=str(library_path / "Example Movie (2023).mkv"),
            library_id=library.id,
            status='complete',
            output_path=str(output_file)
        )
        db.add(completed_job)
        db.commit()

        # This file should be skipped because a completed version exists
        new_media_file = library_path / "Example Movie (2023) 2160p.mkv"
        new_media_file.touch()

        candidate = _prepare_probe_candidate(db, new_media_file, library, profile)
        assert candidate is None

        # This file should be processed as it's a different movie
        another_movie_file = library_path / "Another Movie (2023).mkv"
        another_movie_file.touch()
        candidate = _prepare_probe_candidate(db, another_movie_file, library, profile)
        assert candidate is not None
        assert candidate.media_file == another_movie_file


def test_prepare_probe_candidate_skips_same_movie_target_sibling_with_different_id_tag(tmp_path):
    with SessionLocal() as db:
        db.query(Job).delete()
        db.query(LibraryProfile).delete()
        db.query(Library).delete()
        db.commit()

        library_path = tmp_path / "movies"
        library_path.mkdir()

        library = Library(name='Movies', path=str(library_path), enabled=True)
        db.add(library)
        db.commit()
        db.refresh(library)

        profile = LibraryProfile(
            library_id=library.id,
            output_suffix='-1080p',
            target_resolution=1080,
        )
        db.add(profile)
        db.commit()
        db.refresh(profile)

        existing_optimized = library_path / (
            "Companion (2025) {imdb-tt26584495} [Bluray-2160p][DV HDR10Plus]"
            "[TrueHD Atmos 7.1][x265]-SEV-1080p.mkv"
        )
        existing_optimized.touch()

        source_file = library_path / (
            "Companion (2025) {tmdb-1084199} [MA][WEBDL-2160p][DV HDR10]"
            "[EAC3 5.1][h265]-DVT.mkv"
        )
        source_file.touch()

        candidate = _prepare_probe_candidate(db, source_file, library, profile)

        assert candidate is None


def _fresh_library(db, library_path, **profile_kwargs):
    db.query(Job).delete()
    db.query(LibraryProfile).delete()
    db.query(Library).delete()
    db.commit()
    library = Library(name='Movies', path=str(library_path), enabled=True)
    db.add(library)
    db.commit()
    db.refresh(library)
    profile = LibraryProfile(library_id=library.id, **profile_kwargs)
    db.add(profile)
    db.commit()
    db.refresh(profile)
    return library, profile


def test_prepare_probe_candidate_skips_in_progress_commit_temp_file(tmp_path):
    library_path = tmp_path / 'movies'
    library_path.mkdir()
    temp_file = library_path / '.optimizarr-commit-7-1700000000000.mkv'
    temp_file.write_text('partial copy')
    with SessionLocal() as db:
        library, profile = _fresh_library(db, library_path, output_suffix='-1080p')
        assert _prepare_probe_candidate(db, temp_file, library, profile) is None


def test_iter_media_file_states_skips_commit_temp_file(tmp_path):
    from app.services.discovery_service import _iter_media_file_states

    (tmp_path / '.optimizarr-commit-7-1700000000000.mkv').write_text('partial copy')
    (tmp_path / 'Real Movie (2020).mkv').write_text('movie')
    names = [state.path.name for state in _iter_media_file_states(tmp_path)]
    assert names == ['Real Movie (2020).mkv']


def test_prepare_probe_candidate_empty_suffix_does_not_skip_every_file(tmp_path):
    library_path = tmp_path / 'movies'
    library_path.mkdir()
    media_file = library_path / 'Example Movie (2023) [Remux-2160p].mp4'
    media_file.write_text('source')
    with SessionLocal() as db:
        library, profile = _fresh_library(db, library_path, output_suffix='', container='mkv')
        assert _prepare_probe_candidate(db, media_file, library, profile) is not None


def test_discovery_skips_all_optimizarr_temp_files():
    from pathlib import Path
    from app.services.discovery_service import _is_commit_temp_file
    assert _is_commit_temp_file(Path('/m/.optimizarr-import-3-1700000000000.mkv'))
    assert _is_commit_temp_file(Path('/m/.optimizarr-commit-abc.mkv'))
    assert not _is_commit_temp_file(Path('/m/Movie (2020).mkv'))


def test_discovery_removes_only_stale_optimizarr_temp_files(tmp_path, monkeypatch):
    import os
    import time
    from app.services import discovery_service
    from app.services.discovery_service import _iter_media_file_states
    backdated = tmp_path / '.optimizarr-import-3-1700000000000.mkv'
    fresh = tmp_path / '.optimizarr-commit-abc.mkv'
    other = tmp_path / '.optimizarr-other-abc.mkv'
    keep = tmp_path / 'Movie (2020).mkv'
    for path in (backdated, fresh, other, keep):
        path.write_text('x')
    old = time.time() - 3 * 24 * 3600
    os.utime(backdated, (old, old))

    found = [state.path.name for state in _iter_media_file_states(tmp_path)]

    assert found == ['Movie (2020).mkv']
    assert fresh.exists()  # may still be in use by an import/commit
    # An old mtime alone is not enough: the file was created (ctime) just now,
    # as a hard link of an old download would be.
    assert backdated.exists()

    # No OS lets a test backdate ctime, so move the clock forward instead.
    real_time = time.time
    monkeypatch.setattr(discovery_service.time, 'time', lambda: real_time() + 3 * 24 * 3600)

    found = [state.path.name for state in _iter_media_file_states(tmp_path)]

    assert found == ['Movie (2020).mkv']
    assert not backdated.exists()
    assert not fresh.exists()
    assert other.exists()  # not a temp file this cleanup owns
    assert keep.exists()


def test_discovery_removes_temp_files_after_a_day(tmp_path, monkeypatch):
    import time
    from app.services import discovery_service
    leftover = tmp_path / '.optimizarr-import-9-1700000000000.mkv'
    leftover.write_text('x')
    real_time = time.time
    monkeypatch.setattr(discovery_service.time, 'time', lambda: real_time() + 2 * 24 * 3600)

    list(discovery_service._iter_media_file_states(tmp_path))

    assert not leftover.exists()

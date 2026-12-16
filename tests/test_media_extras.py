from pathlib import Path

import pytest

from app.core.database import SessionLocal
from app.models.job import Job
from app.models.library import Library, LibraryProfile
from app.services import discovery_service, job_service
from app.services.discovery_service import _iter_media_file_states, _prepare_probe_candidate
from app.services.media_extras import has_extra_suffix, is_extra_media_file
from app.workers import queue as worker_queue


@pytest.mark.parametrize('name', [
    'Dune (2021)-trailer.mkv',
    'Dune (2021)-Trailer.mp4',
    'Dune (2021)-featurette.mkv',
    'Dune (2021)-behindthescenes.mkv',
    'Dune (2021)-deleted.mkv',
    'Dune (2021)-interview.mkv',
    'Dune (2021)-scene.mkv',
    'Dune (2021)-short.mkv',
    'Dune (2021)-other.mkv',
    'dune.2021.2160p-sample.mkv',
])
def test_has_extra_suffix_matches_media_server_extras(name):
    assert has_extra_suffix(Path('/movies/Dune (2021)') / name)


@pytest.mark.parametrize('name', [
    'Dune (2021) [Remux-2160p].mkv',
    'Dune (2021)-1080p.mkv',
    'Trailer Park Boys (2001) - S01E01.mkv',
    'The Trailer (2020).mkv',
    # Upper-case tags after the last hyphen are release groups, not extras.
    'Dune.2021.2160p.BluRay.x265-SCENE.mkv',
    'Dune.2021.2160p.BluRay.x265-OTHER.mkv',
])
def test_has_extra_suffix_ignores_real_media(name):
    assert not has_extra_suffix(Path('/movies/Dune (2021)') / name)


def test_is_extra_media_file_uses_folders_below_the_library_root():
    root = Path('/data/movies')
    assert is_extra_media_file(root / 'Dune (2021)' / 'Trailers' / 'Official Trailer.mkv', root)
    assert is_extra_media_file(root / 'Dune (2021)' / 'Extras' / 'Making Of' / 'Part 1.mkv', root)
    assert is_extra_media_file(root / 'Show (2022)' / 'Season 01' / 'Featurettes' / 'Recap.mkv', root)
    assert not is_extra_media_file(root / 'Dune (2021)' / 'Dune (2021).mkv', root)
    # A folder directly under the root is a category of real media.
    assert not is_extra_media_file(root / 'Shorts' / 'Film (2020)' / 'Film (2020).mkv', root)
    # Names in the library's own path never count.
    other_root = Path('/mnt/other/extras')
    assert not is_extra_media_file(other_root / 'Dune (2021)' / 'Dune (2021).mkv', other_root)


def test_is_extra_media_file_without_root_checks_the_parent_folder():
    assert is_extra_media_file('/data/movies/Dune (2021)/Trailers/Official Trailer.mkv')
    assert not is_extra_media_file('/data/movies/Dune (2021)/Dune (2021).mkv')


def test_iter_media_file_states_skips_trailers_and_extras_folders(tmp_path):
    movie_dir = tmp_path / 'Dune (2021)'
    (movie_dir / 'Trailers').mkdir(parents=True)
    (movie_dir / 'Behind The Scenes' / 'nested').mkdir(parents=True)
    (tmp_path / 'Shorts' / 'Film (2020)').mkdir(parents=True)
    for path in (
        movie_dir / 'Dune (2021) [Remux-2160p].mkv',
        movie_dir / 'Dune (2021)-trailer.mkv',
        movie_dir / 'Trailers' / 'Official Trailer.mkv',
        movie_dir / 'Behind The Scenes' / 'nested' / 'Making Of.mp4',
        tmp_path / 'Shorts' / 'Film (2020)' / 'Film (2020).mkv',
    ):
        path.write_text('video')

    names = sorted(state.path.name for state in _iter_media_file_states(tmp_path))

    assert names == ['Dune (2021) [Remux-2160p].mkv', 'Film (2020).mkv']


def _fresh_library(db, library_path, **profile_kwargs):
    db.query(Job).delete()
    db.query(LibraryProfile).delete()
    db.query(Library).delete()
    db.commit()
    library = Library(name='Movies', path=str(library_path), enabled=True)
    db.add(library)
    db.commit()
    db.refresh(library)
    profile = LibraryProfile(library_id=library.id, target_resolution=1080, **profile_kwargs)
    db.add(profile)
    db.commit()
    db.refresh(profile)
    return library, profile


def _probe_1080p_trailers(monkeypatch):
    """Report trailers as 1080p SDR and everything else as 2160p."""
    def height(path):
        return 1080 if 'trailer' in str(path).lower() else 2160

    def width(path):
        return 1920 if 'trailer' in str(path).lower() else 3840

    for module in (job_service.optimization_service, discovery_service, worker_queue):
        monkeypatch.setattr(module, 'probe_video_height', height)
        monkeypatch.setattr(module, 'probe_video_width', width)
    monkeypatch.setattr(discovery_service, 'is_hdr_video', lambda path: 'trailer' not in str(path).lower())
    monkeypatch.setattr(worker_queue, 'is_hdr_video', lambda path: 'trailer' not in str(path).lower())


def test_trailer_beside_movie_is_not_an_existing_target_artifact(tmp_path, monkeypatch):
    _probe_1080p_trailers(monkeypatch)
    movie = tmp_path / 'Dune (2021) [Remux-2160p].mkv'
    trailer = tmp_path / 'Dune (2021)-trailer.mkv'
    movie.write_text('movie')
    trailer.write_text('trailer')

    assert job_service.find_existing_target_artifact_for_identity(str(movie), 1080, '-1080p') is None

    # A real optimized copy is still found.
    optimized = tmp_path / 'Dune (2021) [Remux-2160p]-1080p.mkv'
    optimized.write_text('optimized')
    assert job_service.find_existing_target_artifact_for_identity(str(movie), 1080, '-1080p') == optimized


def test_trailer_beside_movie_is_not_a_target_sdr_sibling(tmp_path, monkeypatch):
    _probe_1080p_trailers(monkeypatch)
    movie = tmp_path / 'Dune (2021) [Remux-2160p].mkv'
    movie.write_text('movie')
    (tmp_path / 'Dune (2021)-trailer.mkv').write_text('trailer')

    assert not discovery_service._has_existing_target_sdr_sibling(movie, 1080)
    assert not worker_queue._has_existing_target_sdr_sibling(movie, 1080)


def test_prepare_probe_candidate_queues_movie_and_skips_its_trailers(tmp_path, monkeypatch):
    _probe_1080p_trailers(monkeypatch)
    library_path = tmp_path / 'movies'
    movie_dir = library_path / 'Dune (2021)'
    (movie_dir / 'Trailers').mkdir(parents=True)
    movie = movie_dir / 'Dune (2021) [Remux-2160p].mkv'
    trailer = movie_dir / 'Dune (2021)-trailer.mkv'
    folder_trailer = movie_dir / 'Trailers' / 'Official Trailer 4K.mkv'
    for path in (movie, trailer, folder_trailer):
        path.write_text('video')

    with SessionLocal() as db:
        library, profile = _fresh_library(db, library_path)

        candidate = _prepare_probe_candidate(db, movie, library, profile)
        assert candidate is not None
        assert candidate.media_file == movie
        assert _prepare_probe_candidate(db, trailer, library, profile) is None
        assert _prepare_probe_candidate(db, folder_trailer, library, profile) is None

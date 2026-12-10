from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import discovery_service, download_monitor_service, optimization_service
from app.services.job_service import find_existing_target_artifact_for_identity, media_identity_key
from app.services.output_naming import clean_source_stem, normalize_output_naming, output_path_for_source
from app.workers import queue

ODESSA = "O'Dessa (2025) {tmdb-1075456} [WEBDL-2160p Proper][DV HDR10][EAC3 Atmos 5.1][h265]-FLUX"


@pytest.mark.parametrize(
    ('stem', 'expected'),
    [
        (ODESSA, "O'Dessa (2025) {tmdb-1075456}"),
        (
            'Dune Part Two (2024) {imdb-tt15239678} {edition-IMAX} [Bluray-2160p][HDR10][TrueHD 7.1][x265]-GRP',
            'Dune Part Two (2024) {imdb-tt15239678} {edition-IMAX}',
        ),
        ('Movie (2020) [tmdbid-123] [Remux-2160p][DV]', 'Movie (2020) [tmdbid-123]'),
        ('Spider-Man No Way Home (2021) [WEBDL-2160p][h265]-NTb', 'Spider-Man No Way Home (2021)'),
        ('Show (2020) - S01E02 - Pilot [WEBDL-2160p][HDR10][x265]-GRP', 'Show (2020) - S01E02 - Pilot'),
        ('Show (2020) - S01E02 [WEBDL-2160p]', 'Show (2020) - S01E02'),
        # No bracket tags: title and tags can't be told apart, keep as-is.
        ('Movie.2025.2160p.WEB-DL.DDP5.1.DV.H.265-FLUX', 'Movie.2025.2160p.WEB-DL.DDP5.1.DV.H.265-FLUX'),
        ('Plain Movie (2019)', 'Plain Movie (2019)'),
        # Nothing left after cleaning, or unbalanced brackets: keep as-is.
        ('[WEBDL-2160p][h265]', '[WEBDL-2160p][h265]'),
        ('Odd [Name (2020)', 'Odd [Name (2020)'),
    ],
)
def test_clean_source_stem(stem, expected):
    assert clean_source_stem(stem) == expected


def test_clean_naming_builds_short_name():
    out = output_path_for_source(f'/media/{ODESSA}.mkv', '-1080p', 'mkv', 'clean')
    assert out == Path("/media/O'Dessa (2025) {tmdb-1075456}-1080p.mkv")


def test_source_naming_is_unchanged_behaviour():
    out = output_path_for_source(f'/media/{ODESSA}.mkv', '-1080p', 'mkv', 'source')
    assert out == Path(f'/media/{ODESSA}-1080p.mkv')


@pytest.mark.parametrize('value', [None, '', 'bogus', 'SOURCE'])
def test_missing_or_unknown_naming_keeps_source_name(value):
    assert normalize_output_naming(value) == 'source'
    out = output_path_for_source(f'/media/{ODESSA}.mkv', '-1080p', 'mkv', value)
    assert out.name == f'{ODESSA}-1080p.mkv'


def test_clean_naming_never_targets_the_source_file():
    source = Path('/media/Movie (2020) [WEBDL-1080p].mkv')
    # Empty suffix: cleaning would give "Movie (2020).mkv", not the source,
    # but a source already named like the clean result must not be reused.
    clean_source = Path('/media/Movie (2020).mkv')
    assert output_path_for_source(source, '', 'mkv', 'clean') != source
    assert output_path_for_source(clean_source, '', 'mkv', 'clean') == clean_source  # same as old scheme
    # The worker's output_is_source guard still skips that case, as before.


def test_identity_matches_for_source_and_both_output_styles():
    source = f'/media/{ODESSA}.mkv'
    new = output_path_for_source(source, '-1080p', 'mkv', 'clean')
    old = output_path_for_source(source, '-1080p', 'mkv', 'source')
    assert media_identity_key(source) == media_identity_key(str(new)) == media_identity_key(str(old))


@pytest.fixture
def no_probe(monkeypatch):
    monkeypatch.setattr(optimization_service, 'probe_video_height', lambda _p: None)
    monkeypatch.setattr(optimization_service, 'probe_video_width', lambda _p: None)


def _folder_with_output(tmp_path: Path, stem: str, style: str) -> tuple[Path, Path]:
    source = tmp_path / f'{stem}.mkv'
    source.write_bytes(b'src')
    output = output_path_for_source(source, '-1080p', 'mkv', style)
    output.write_bytes(b'out')
    return source, output


@pytest.mark.parametrize('stem', [ODESSA, 'Show (2020) - S01E02 - Pilot [WEBDL-2160p][x265]-GRP', 'Movie.2025.2160p.WEB-DL-FLUX'])
@pytest.mark.parametrize('style', ['clean', 'source'])
def test_identity_dedupe_finds_existing_output_of_either_style(tmp_path, no_probe, stem, style):
    source, output = _folder_with_output(tmp_path, stem, style)
    assert find_existing_target_artifact_for_identity(str(source), 1080, '-1080p') == output


def _profile(naming: str) -> SimpleNamespace:
    return SimpleNamespace(
        output_suffix='-1080p',
        output_naming=naming,
        container='mkv',
        target_resolution=1080,
        download_enabled=False,
        output_conflict_policy='skip',
    )


@pytest.mark.parametrize('existing_style', ['clean', 'source'])
@pytest.mark.parametrize('profile_naming', ['clean', 'source'])
def test_discovery_skips_source_with_existing_output_of_either_style(
    tmp_path, no_probe, existing_style, profile_naming,
):
    source, _output = _folder_with_output(tmp_path, ODESSA, existing_style)
    library = SimpleNamespace(id=1)
    assert discovery_service._prepare_probe_candidate(None, source, library, _profile(profile_naming)) is None


@pytest.mark.parametrize('style', ['clean', 'source'])
def test_discovery_never_treats_an_output_as_a_new_source(tmp_path, no_probe, style):
    _source, output = _folder_with_output(tmp_path, ODESSA, style)
    library = SimpleNamespace(id=1)
    assert discovery_service._prepare_probe_candidate(None, output, library, _profile('clean')) is None


@pytest.mark.parametrize('existing_style', ['clean', 'source'])
@pytest.mark.parametrize('profile_naming', ['clean', 'source'])
def test_download_skip_policy_finds_existing_output_of_either_style(
    tmp_path, no_probe, existing_style, profile_naming,
):
    source, output = _folder_with_output(tmp_path, ODESSA, existing_style)
    found = download_monitor_service._skip_policy_existing_output(str(source), _profile(profile_naming))
    assert found == output


def test_download_import_destination_follows_profile_naming(tmp_path):
    source = tmp_path / f'{ODESSA}.mkv'
    assert download_monitor_service._download_import_destination(str(source), _profile('clean')).name == (
        "O'Dessa (2025) {tmdb-1075456}-1080p.mkv"
    )
    assert download_monitor_service._download_import_destination(str(source), _profile('source')).name == (
        f'{ODESSA}-1080p.mkv'
    )


def test_preflight_and_encoder_agree_on_output_path(tmp_path):
    source = tmp_path / f'{ODESSA}.mkv'
    snapshot = {'output_suffix': '-1080p', 'container': 'mkv', 'output_naming': 'clean'}
    job = SimpleNamespace(input_path=str(source))
    preflight = queue._preflight_output_path(job, snapshot)
    final, _partial = optimization_service._output_paths(str(source), snapshot, tmp_path / 'ws')
    assert preflight == str(final) == str(tmp_path / "O'Dessa (2025) {tmdb-1075456}-1080p.mkv")


def test_jobs_queued_before_the_setting_keep_their_original_name(tmp_path):
    source = tmp_path / f'{ODESSA}.mkv'
    old_snapshot = {'output_suffix': '-1080p', 'container': 'mkv'}  # no output_naming key
    job = SimpleNamespace(input_path=str(source))
    assert queue._preflight_output_path(job, old_snapshot) == str(tmp_path / f'{ODESSA}-1080p.mkv')


def test_upgraded_database_keeps_existing_profiles_on_source_naming(tmp_path, monkeypatch):
    import sqlalchemy as sa

    from app.core import database

    engine = sa.create_engine(f'sqlite:///{tmp_path / "old.db"}')
    with engine.begin() as connection:
        connection.execute(sa.text('CREATE TABLE library_profiles (id INTEGER PRIMARY KEY, output_suffix VARCHAR(64))'))
        connection.execute(sa.text("INSERT INTO library_profiles (id, output_suffix) VALUES (1, '-1080p')"))
        database._add_column_if_missing(
            connection, 'library_profiles', 'output_naming', "output_naming VARCHAR(16) NOT NULL DEFAULT 'source'",
        )
        value = connection.execute(sa.text('SELECT output_naming FROM library_profiles WHERE id = 1')).scalar_one()
    assert value == 'source'


@pytest.mark.parametrize('stem', [ODESSA, 'Show (2020) - S01E02 - Pilot [WEBDL-2160p][x265]-GRP'])
@pytest.mark.parametrize('style', ['clean', 'source'])
def test_queue_sdr_sibling_check_finds_existing_output_of_either_style(tmp_path, monkeypatch, stem, style):
    source, _output = _folder_with_output(tmp_path, stem, style)
    monkeypatch.setattr(queue, 'probe_video_height', lambda _p: None)
    monkeypatch.setattr(queue, 'probe_video_width', lambda _p: None)
    monkeypatch.setattr(queue, 'is_hdr_video', lambda _p: False)
    assert queue._has_existing_target_sdr_sibling(source, 1080) is True

"""Release and client-item matching must never treat different media as one."""

from types import SimpleNamespace

import pytest

from app.core.database import SessionLocal
from app.models.download_client_item import DownloadClientItem
from app.models.download_job import DownloadJob, DownloadJobStatus
from app.models.library import Library
from app.services import download_client_service
from app.services import download_ownership_service as ownership
from app.services.download_monitor_service import (
    _extract_source_title_and_year,
    _find_sab_queue_item_for_download_job,
    _reconcile_duplicate_qbt_downloads,
    _reconcile_duplicate_sab_downloads,
    _release_matches_source_title,
)


@pytest.mark.parametrize(
    ('release', 'source'),
    [
        # Titles with no word longer than two letters used to accept anything.
        ('Some.Other.Movie.2009.1080p.BluRay.x265-GRP', '/m/Up (2009)/Up (2009).mkv'),
        ('Up.in.the.Air.2009.1080p.BluRay.x265-GRP', '/m/Up (2009)/Up (2009).mkv'),
        ('Up.2010.1080p.BluRay.x265-GRP', '/m/Up (2009)/Up (2009).mkv'),
        ('It.Follows.2017.1080p.BluRay.x265-GRP', '/m/It (2017)/It (2017).mkv'),
        ('It.Chapter.Two.2019.1080p.BluRay.x265-GRP', '/m/It (2017)/It (2017).mkv'),
        ('Them.2019.1080p.BluRay.x265-GRP', '/m/Us (2019)/Us (2019).mkv'),
        # A title that is itself a year used to be read as the year.
        ('Totally.Unrelated.2019.1080p.WEB-DL.x265', '/m/1917 (2019)/1917 (2019).mkv'),
        ('Another.Film.2009.1080p.WEB-DL.x265', '/m/2012 (2009)/2012 (2009).mkv'),
        # Numeric show names.
        ('Other.Show.S02E03.1080p.WEB.x265', '/tv/24/Season 02/24 - S02E03 - Title.mkv'),
        ('Other.Show.S05E09.1080p.WEB.x265', '/tv/24/Season 02/24 - S02E03 - Title.mkv'),
        ('24.S02E04.1080p.WEB.x265', '/tv/24/Season 02/24 - S02E03 - Title.mkv'),
        # A title that is only a year must not match on the release year.
        ('Gremlins.1984.1080p.BluRay.x265', '/m/1984 (1984)/1984 (1984).mkv'),
        ('Looper.2012.1080p.BluRay.x265', '/m/2012.mkv'),
        # "Show (Year)" naming must not turn the year into the title.
        ('Friends.1994.S01E01.1080p.WEB.x265', '/tv/ER (1994)/Season 01/ER (1994) - S01E01 - Pilot.mkv'),
        ('Smallville.2001.S02E03.1080p.WEB.x265', '/tv/24 (2001)/Season 02/24 (2001) - S02E03 - x.mkv'),
        ('9-1-1.Lone.Star.S01E01.1080p.WEB.x265', '/tv/9-1-1/Season 01/9-1-1 - S01E01 - Pilot.mkv'),
        # Sequels are still different films.
        ('Toy.Story.4.2019.1080p.BluRay.x265', '/m/Toy Story (1995)/Toy Story (1995).mkv'),
    ],
)
def test_release_for_other_media_is_refused(release, source):
    assert _release_matches_source_title(release, source) is False


@pytest.mark.parametrize(
    ('release', 'source'),
    [
        ('Up.2009.1080p.BluRay.x265-GRP', '/m/Up (2009)/Up (2009).mkv'),
        ('Up (2009) 1080p BluRay x265', '/m/Up (2009)/Up (2009).mkv'),
        ('It.2017.1080p.BluRay.x265-GRP', '/m/It (2017)/It (2017).mkv'),
        ('Us.2019.2160p.WEB-DL.x265-GRP', '/m/Us (2019)/Us (2019).mkv'),
        ('1917.2019.1080p.BluRay.x265-GRP', '/m/1917 (2019)/1917 (2019).mkv'),
        ('2012.2009.1080p.BluRay.x265-GRP', '/m/2012 (2009)/2012 (2009).mkv'),
        ('24.S02E03.1080p.WEB.x265-GRP', '/tv/24/Season 02/24 - S02E03 - Title.mkv'),
        ('2001.A.Space.Odyssey.1968.1080p.BluRay.x265', '/m/2001 A Space Odyssey (1968)/2001 A Space Odyssey (1968).mkv'),
        ('Blade.Runner.2049.2017.1080p.BluRay.x265', '/m/Blade Runner 2049 (2017)/Blade Runner 2049 (2017).mkv'),
        # Apostrophes and accents are written many ways in release names.
        ('Schindlers.List.1993.1080p.BluRay.x265-GRP', "/m/Schindler's List (1993)/Schindler's List (1993).mkv"),
        ("Schindler's.List.1993.1080p.BluRay.x265-GRP", "/m/Schindler's List (1993)/Schindler's List (1993).mkv"),
        ('Schindler.s.List.1993.1080p.BluRay.x265-GRP', "/m/Schindler's List (1993)/Schindler's List (1993).mkv"),
        ('Oceans.Eleven.2001.1080p.BluRay.x265-GRP', "/m/Ocean’s Eleven (2001)/Ocean’s Eleven (2001).mkv"),
        ('Amelie.2001.1080p.BluRay.x265-GRP', '/m/Amélie (2001)/Amélie (2001).mkv'),
        ('Amélie.2001.1080p.BluRay.x265-GRP', '/m/Amelie (2001)/Amelie (2001).mkv'),
        ('The.Gorge.2025.1080p.WEB-DL.x265', '/m/The Gorge (2025)/The Gorge (2025).mkv'),
        ('1984.1984.1080p.BluRay.x265', '/m/1984 (1984)/1984 (1984).mkv'),
        ('ER.S01E01.1080p.WEB.x265', '/tv/ER (1994)/Season 01/ER (1994) - S01E01 - Pilot.mkv'),
        ('ER.1994.S01E01.1080p.WEB.x265', '/tv/ER (1994)/Season 01/ER (1994) - S01E01 - Pilot.mkv'),
        ('24.S02E03.1080p.WEB.x265', '/tv/24 (2001)/Season 02/24 (2001) - S02E03 - x.mkv'),
        # Contractions written with a separator instead of the apostrophe.
        ('Don.t.Look.Up.2021.1080p.WEB.x265', "/m/Don't Look Up (2021)/Don't Look Up (2021).mkv"),
        ('Dont.Look.Up.2021.1080p.WEB.x265', "/m/Don't Look Up (2021)/Don't Look Up (2021).mkv"),
        ('We.re.the.Millers.2013.1080p.BluRay.x265', "/m/We're the Millers (2013)/We're the Millers (2013).mkv"),
        ('You.ve.Got.Mail.1998.1080p.BluRay.x265', "/m/You've Got Mail (1998)/You've Got Mail (1998).mkv"),
        # Dotted acronyms.
        ('Agents.of.SHIELD.S01E01.1080p.WEB.x265', '/tv/Agents of S.H.I.E.L.D/Season 01/Agents of S.H.I.E.L.D. - S01E01 - Pilot.mkv'),
        ('Marvels.Agents.of.SHIELD.S01E01.1080p.WEB.x265', '/tv/Agents of S.H.I.E.L.D/Season 01/Agents of S.H.I.E.L.D. - S01E01 - Pilot.mkv'),
        ('SWAT.S01E01.1080p.WEB.x265', '/tv/S.W.A.T/Season 01/S.W.A.T. - S01E01 - Pilot.mkv'),
        ('S.W.A.T.S01E01.1080p.WEB.x265', '/tv/S.W.A.T/Season 01/S.W.A.T. - S01E01 - Pilot.mkv'),
        ('MASH.S01E01.1080p.WEB.x265', '/tv/MASH/Season 01/M.A.S.H - S01E01 - Pilot.mkv'),
        ('911.S01E01.1080p.WEB.x265', '/tv/9-1-1/Season 01/9-1-1 - S01E01 - Pilot.mkv'),
        ('The.OA.S01E01.1080p.WEB.x265', '/tv/The OA/Season 01/The OA - S01E01 - Homecoming.mkv'),
        ('OA.S01E01.1080p.WEB.x265', '/tv/The OA/Season 01/The OA - S01E01 - Homecoming.mkv'),
        ('RIPD.2013.1080p.BluRay.x265', '/m/R.I.P.D. (2013)/R.I.P.D. (2013).mkv'),
        # A remaster year after the release year.
        ('Blade.Runner.1982.Final.Cut.1080p.BluRay.x265', '/m/Blade.Runner.1982.Remastered.2007.1080p.mkv'),
    ],
)
def test_release_for_the_same_media_is_accepted(release, source):
    assert _release_matches_source_title(release, source) is True


@pytest.mark.parametrize(
    ('source', 'expected'),
    [
        ('/m/1917 (2019)/1917 (2019).mkv', ('1917', 2019)),
        ('/m/2012 (2009).mkv', ('2012', 2009)),
        ('/m/Blade Runner 2049 (2017).mkv', ('Blade Runner 2049', 2017)),
        ('/m/Wonder.Woman.1984.2020.2160p.mkv', ('Wonder Woman 1984', 2020)),
        ('/m/2001.A.Space.Odyssey.1968.1080p.mkv', ('2001 A Space Odyssey', 1968)),
        ('/m/2012.mkv', ('2012', None)),
        ('/m/The Gorge (2025).mkv', ('The Gorge', 2025)),
        ('/m/The.Gorge.2025.1080p.mkv', ('The Gorge', 2025)),
        ('/m/Blade.Runner.1982.Remastered.2007.1080p.mkv', ('Blade Runner', 1982)),
        ('/m/Metropolis 1927 Restored 2010 1080p.mkv', ('Metropolis', 1927)),
        ('/m/Aliens 1986 [Remaster 2024].mkv', ('Aliens', 1986)),
        ('/m/2012.2009.1080p.mkv', ('2012', 2009)),
        ('/m/Blade.Runner.2049.2017.1080p.mkv', ('Blade Runner 2049', 2017)),
    ],
)
def test_source_year_is_not_taken_from_the_title(source, expected):
    assert _extract_source_title_and_year(source) == expected


def _two_movie_jobs(db, client_type, first_id, second_id):
    db.query(DownloadClientItem).delete()
    db.query(DownloadJob).delete()
    db.query(Library).delete()
    db.commit()
    library = Library(name='Movies', path='/media/movies', enabled=True)
    db.add(library)
    db.commit()
    db.refresh(library)
    jobs = [
        DownloadJob(
            library_id=library.id,
            source_file_path='/media/movies/Star Trek Beyond (2016)/Star Trek Beyond (2016).mkv',
            release_name='Star.Trek.Beyond.2016.1080p.BluRay.x265-GRP',
            download_hash=first_id,
            client_type=client_type,
            status=DownloadJobStatus.downloading.value,
        ),
        DownloadJob(
            library_id=library.id,
            source_file_path='/media/movies/Rogue One (2016)/Star Wars Rogue One (2016).mkv',
            release_name='Star.Wars.Rogue.One.2016.1080p.BluRay.x265-GRP',
            download_hash=second_id,
            client_type=client_type,
            status=DownloadJobStatus.downloading.value,
        ),
    ]
    db.add_all(jobs)
    db.commit()
    for client_id in (first_id, second_id):
        ownership.record_owned_item(db, client_type, client_id, category='optimizarr')
    return jobs


def test_qbt_reconcile_leaves_two_different_movies_of_one_year_alone(monkeypatch):
    first, second = 'a' * 40, 'b' * 40
    with SessionLocal() as db:
        jobs = _two_movie_jobs(db, 'qbittorrent', first, second)
        torrents = [
            {'hash': first, 'name': 'Star.Trek.Beyond.2016.1080p.BluRay.x265-GRP', 'progress': 0.6,
             'state': 'downloading', 'added_on': 100},
            {'hash': second, 'name': 'Star.Wars.Rogue.One.2016.1080p.BluRay.x265-GRP', 'progress': 0.1,
             'state': 'downloading', 'added_on': 101},
        ]
        removed = []
        monkeypatch.setattr(download_client_service, 'get_all_qbt_torrents', lambda _qbt: torrents)
        monkeypatch.setattr(download_client_service, 'list_qbt_torrents', lambda _qbt: torrents)
        monkeypatch.setattr(
            download_client_service, 'get_qbt_torrent',
            lambda _qbt, wanted: next(t for t in torrents if t['hash'] == wanted),
        )
        monkeypatch.setattr(
            download_client_service, 'remove_qbt_torrent',
            lambda _qbt, torrent_hash, *, delete_files=False: removed.append(torrent_hash) or True,
        )

        assert _reconcile_duplicate_qbt_downloads(db, SimpleNamespace(enabled=True)) == 0

        assert removed == []
        for job, expected_hash in zip(jobs, (first, second)):
            db.refresh(job)
            assert job.download_hash == expected_hash
            assert job.status == DownloadJobStatus.downloading.value


def test_sab_reconcile_leaves_two_different_movies_of_one_year_alone(monkeypatch):
    first, second = 'SABnzbd_nzo_first', 'SABnzbd_nzo_second'
    with SessionLocal() as db:
        jobs = _two_movie_jobs(db, 'sabnzbd', first, second)
        items = [
            {'nzo_id': first, 'name': 'Star.Trek.Beyond.2016.1080p.BluRay.x265-GRP', 'percentage': '60',
             'index': 0, 'category': 'optimizarr'},
            {'nzo_id': second, 'name': 'Star.Wars.Rogue.One.2016.1080p.BluRay.x265-GRP', 'percentage': '10',
             'index': 1, 'category': 'optimizarr'},
        ]
        removed = []
        monkeypatch.setattr(download_client_service, 'get_sab_queue_items', lambda _sab: items)
        monkeypatch.setattr(
            download_client_service, 'remove_sab_job',
            lambda _sab, nzo_id, delete_files=False: removed.append(nzo_id) or True,
        )

        assert _reconcile_duplicate_sab_downloads(db, SimpleNamespace(enabled=True)) == 0

        assert removed == []
        for job, expected_id in zip(jobs, (first, second)):
            db.refresh(job)
            assert job.download_hash == expected_id
            assert job.status == DownloadJobStatus.downloading.value


def test_sab_adoption_ignores_a_different_movie_of_the_same_year(monkeypatch):
    dj = DownloadJob(
        source_file_path='/media/movies/Rogue One (2016)/Star Wars Rogue One (2016).mkv',
        release_name=None,
        client_type='sabnzbd',
        status=DownloadJobStatus.searching.value,
    )
    items = [{'nzo_id': 'other', 'name': 'Star.Trek.Beyond.2016.1080p.BluRay.x265-GRP', 'percentage': '60'}]
    monkeypatch.setattr(download_client_service, 'get_sab_queue_items', lambda _sab: items)

    assert _find_sab_queue_item_for_download_job(dj, SimpleNamespace(enabled=True)) is None


def test_sab_adoption_still_finds_the_jobs_own_release(monkeypatch):
    dj = DownloadJob(
        source_file_path='/media/movies/Rogue One (2016)/Star Wars Rogue One (2016).mkv',
        release_name=None,
        client_type='sabnzbd',
        status=DownloadJobStatus.searching.value,
    )
    items = [{'nzo_id': 'mine', 'name': 'Star.Wars.Rogue.One.2016.1080p.BluRay.x265-GRP', 'percentage': '60'}]
    monkeypatch.setattr(download_client_service, 'get_sab_queue_items', lambda _sab: items)

    found = _find_sab_queue_item_for_download_job(dj, SimpleNamespace(enabled=True))

    assert found is not None and found['nzo_id'] == 'mine'


def _two_jobs(db, client_type, entries):
    db.query(DownloadClientItem).delete()
    db.query(DownloadJob).delete()
    db.query(Library).delete()
    db.commit()
    library = Library(name='Media', path='/media', enabled=True)
    db.add(library)
    db.commit()
    db.refresh(library)
    jobs = []
    for source, release, client_id in entries:
        jobs.append(DownloadJob(
            library_id=library.id, source_file_path=source, release_name=release,
            download_hash=client_id, client_type=client_type,
            status=DownloadJobStatus.downloading.value,
        ))
        ownership.record_owned_item(db, client_type, client_id, category='optimizarr')
    db.add_all(jobs)
    db.commit()
    return jobs


@pytest.mark.parametrize(
    'entries',
    [
        # A remake shares the show name; only the year tells them apart.
        [
            ('/media/tv/Ghosts (2019)/Season 01/Ghosts (2019) - S01E01 - Pilot.mkv', 'Ghosts.2019.S01E01.1080p.WEB.x265-GRP', 'a' * 40),
            ('/media/tv/Ghosts (2021)/Season 01/Ghosts (2021) - S01E01 - Pilot.mkv', 'Ghosts.2021.S01E01.1080p.WEB.x265-GRP', 'b' * 40),
        ],
        # Titles in another script reduce to almost nothing as an identity key.
        [
            ('/media/movies/Брат 2 (2000)/Брат 2 (2000).mkv', 'Брат.2.2000.1080p.BluRay.x265-GRP', 'a' * 40),
            ('/media/movies/Такси 2 (2000)/Такси 2 (2000).mkv', 'Такси.2.2000.1080p.BluRay.x265-GRP', 'b' * 40),
        ],
    ],
)
def test_qbt_reconcile_never_groups_media_it_cannot_tell_apart(monkeypatch, entries):
    with SessionLocal() as db:
        jobs = _two_jobs(db, 'qbittorrent', entries)
        torrents = [
            {'hash': client_id, 'name': release, 'progress': 0.6 - index * 0.5, 'state': 'downloading', 'added_on': 100 + index}
            for index, (_source, release, client_id) in enumerate(entries)
        ]
        removed = []
        monkeypatch.setattr(download_client_service, 'get_all_qbt_torrents', lambda _qbt: torrents)
        monkeypatch.setattr(download_client_service, 'list_qbt_torrents', lambda _qbt: torrents)
        monkeypatch.setattr(
            download_client_service, 'get_qbt_torrent',
            lambda _qbt, wanted: next(t for t in torrents if t['hash'] == wanted),
        )
        monkeypatch.setattr(
            download_client_service, 'remove_qbt_torrent',
            lambda _qbt, torrent_hash, *, delete_files=False: removed.append(torrent_hash) or True,
        )

        assert _reconcile_duplicate_qbt_downloads(db, SimpleNamespace(enabled=True)) == 0

        assert removed == []
        for job, (_source, _release, client_id) in zip(jobs, entries):
            db.refresh(job)
            assert job.download_hash == client_id
            assert job.status == DownloadJobStatus.downloading.value


def test_sab_reconcile_never_groups_a_show_with_its_remake(monkeypatch):
    entries = [
        ('/media/tv/Ghosts (2019)/Season 01/Ghosts (2019) - S01E01 - Pilot.mkv', 'Ghosts.2019.S01E01.1080p.WEB.x265-GRP', 'nzo_one'),
        ('/media/tv/Ghosts (2021)/Season 01/Ghosts (2021) - S01E01 - Pilot.mkv', 'Ghosts.2021.S01E01.1080p.WEB.x265-GRP', 'nzo_two'),
    ]
    with SessionLocal() as db:
        _two_jobs(db, 'sabnzbd', entries)
        items = [
            {'nzo_id': client_id, 'name': release, 'percentage': str(60 - index * 50), 'index': index, 'category': 'optimizarr'}
            for index, (_source, release, client_id) in enumerate(entries)
        ]
        removed = []
        monkeypatch.setattr(download_client_service, 'get_sab_queue_items', lambda _sab: items)
        monkeypatch.setattr(
            download_client_service, 'remove_sab_job',
            lambda _sab, nzo_id, delete_files=False: removed.append(nzo_id) or True,
        )

        assert _reconcile_duplicate_sab_downloads(db, SimpleNamespace(enabled=True)) == 0
        assert removed == []


def test_sab_adoption_ignores_the_remake_of_a_show(monkeypatch):
    dj = DownloadJob(
        source_file_path='/media/tv/Ghosts (2019)/Season 01/Ghosts (2019) - S01E01 - Pilot.mkv',
        release_name=None, client_type='sabnzbd', status=DownloadJobStatus.searching.value,
    )
    items = [{'nzo_id': 'other', 'name': 'Ghosts.2021.S01E01.1080p.WEB.x265-GRP', 'percentage': '60'}]
    monkeypatch.setattr(download_client_service, 'get_sab_queue_items', lambda _sab: items)

    assert _find_sab_queue_item_for_download_job(dj, SimpleNamespace(enabled=True)) is None


@pytest.mark.parametrize(
    ('release', 'source'),
    [
        ('Up.2009.1080p.BluRay.x265-GRP', '/m/Up (2009)/Up (2009).mkv'),
        ('It.2017.1080p.BluRay.x265-GRP', '/m/It (2017)/It (2017).mkv'),
        ('24.S02E03.1080p.WEB.x265-GRP', '/tv/24/Season 02/24 - S02E03 - Title.mkv'),
    ],
)
def test_short_titles_score_high_enough_to_be_grabbed(release, source):
    from app.services.download_monitor_service import _release_match_confidence_score

    assert _release_match_confidence_score(release, source) >= 75
    assert _release_match_confidence_score('Some.Other.Film.2009.1080p', source) == 0

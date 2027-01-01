"""One set of media pairs for the pure comparison and download path tests."""

from typing import NamedTuple

import pytest

from app.services.media_identity import (
    Reason, Verdict, allows_tracking, compare, match_media, parse_candidate, parse_source,
)


class Case(NamedTuple):
    id: str
    source: str
    candidate: str
    reason: Reason
    release: str | None = None
    folder: str | None = None

    @property
    def verdict(self):
        if self.reason is Reason.SAME_MEDIA:
            return Verdict.MATCH
        if self.reason in {
            Reason.UNREADABLE_TITLE, Reason.MISSING_YEAR, Reason.MISSING_EPISODE,
            Reason.MISSING_EDITION, Reason.AMBIGUOUS_YEAR,
        }:
            return Verdict.UNKNOWN
        return Verdict.NO_MATCH


ANIMAL = '/movies/Animal Farm (2026).mkv'
BONE = '/movies/28 Years Later (2025).mkv'
TOY = '/movies/Toy Story (1995).mkv'
GHOSTS = '/tv/Ghosts (2019)/Season 01/Ghosts.S01E01.mkv'
FALLOUT = '/tv/Fallout - S01E06 - The Trap.mkv'
ROGUE = '/movies/Star Wars Rogue One (2016).mkv'
ALIAS = 'Rogue.One.A.Star.Wars.Story.2016'
CUT = '/movies/Toy Story (1995) {edition-Extended}/Toy Story (1995).mkv'

CASES = [
    Case('D1-minus-one', ANIMAL, 'Animal.Farm.2025.1080p', Reason.YEAR_MISMATCH, 'Animal Farm 1080p'),
    Case('D1-plus-one', ANIMAL, 'Animal.Farm.2027.1080p', Reason.YEAR_MISMATCH),
    Case('D1-exact', ANIMAL, 'Animal.Farm.2026.1080p', Reason.SAME_MEDIA),
    Case('D1-undated', ANIMAL, 'Animal.Farm.1080p', Reason.MISSING_YEAR),
    Case('D2-sequel', BONE, '28.Years.Later.The.Bone.Temple.2026', Reason.TITLE_MISMATCH),
    Case('D2-remake', GHOSTS, 'Ghosts.2021.S01E01', Reason.YEAR_MISMATCH),
    Case('D2-restoration', '/m/Metropolis (1927).mkv', 'Metropolis.2010', Reason.YEAR_MISMATCH),
    Case('D3-digit', TOY, 'Toy.Story.4.2019', Reason.TITLE_MISMATCH),
    Case('D4-yearless', BONE, '28.Years.Later.The.Bone.Temple.1080p', Reason.TITLE_MISMATCH),
    Case('D4-yearless-digit', TOY, 'Toy.Story.2.1080p', Reason.TITLE_MISMATCH),
    Case('D4-same-year', TOY, 'Toy.Story.2.1995', Reason.TITLE_MISMATCH),
    Case('D4-same-year-4', TOY, 'Toy.Story.4.1995', Reason.TITLE_MISMATCH),
    Case('D5-it', '/m/It (2017)/It.mkv', 'Split.2016', Reason.TITLE_MISMATCH),
    Case('D5-up', '/m/Up.mkv', 'Supergirl.2016', Reason.TITLE_MISMATCH),
    Case('D5-it-dated', '/m/It (2017).mkv', 'Split.2016', Reason.TITLE_MISMATCH),
    Case('D5-it-prefix', '/m/It (2017).mkv', 'It.Follows.2014', Reason.TITLE_MISMATCH),
    Case('D5-up-prefix', '/m/Up (2009).mkv', 'Upgrade.2018', Reason.TITLE_MISMATCH),
    Case('D6-word', TOY, 'Story.of.Your.Life.2016', Reason.TITLE_MISMATCH),
    Case('D6-word-same-year', TOY, 'Story.of.Your.Life.1995', Reason.TITLE_MISMATCH),
    Case('D6-sole-recent', TOY, 'Heat.1995', Reason.TITLE_MISMATCH),
    Case('D7-sab', '/m/Dune Part Two (2024).mkv', 'Dune', Reason.TITLE_MISMATCH, 'Dune.Part.Two.2024.1080p'),
    Case('D8-accent', '/m/Amélie (2001).mkv', 'Amelie.2001', Reason.SAME_MEDIA),
    Case('D9-unordered', ROGUE, ALIAS, Reason.TITLE_MISMATCH),
    Case('D9-with-release', ROGUE, ALIAS, Reason.TITLE_MISMATCH, ALIAS),
    Case('D10-number', '/m/Wonder Woman 1984 (2020).mkv', 'Wonder.Woman.1984.2020', Reason.SAME_MEDIA),
    Case('D11-no-year', GHOSTS, 'Ghosts.S01E01', Reason.SAME_MEDIA),
    Case('D11-wrong-year', GHOSTS, 'Ghosts.2021.S01E01.1080p', Reason.YEAR_MISMATCH),
    Case('D12-notation', '/tv/Show - 1x02.mkv', 'Show.S01E02', Reason.SAME_MEDIA),
    Case('D13-episode-title', FALLOUT, 'Fallout.S01E06.1080p.WEB', Reason.SAME_MEDIA),
    Case('D13-year', '/tv/Fallout (2024) - S01E06 - The Trap.mkv', 'Fallout.S01E06.1080p.WEB', Reason.SAME_MEDIA),
    Case('D13-code', '/tv/Fallout.S01E06.mkv', 'Fallout.S01E06.1080p.WEB', Reason.SAME_MEDIA),
    Case('D13-wrong', FALLOUT, 'Fallout.S01E07.1080p.WEB', Reason.EPISODE_MISMATCH),
    Case('D14-cyrillic', '/m/Брат 2 (2000).mkv', 'Такси.2.2000', Reason.TITLE_MISMATCH),
    Case('D14-positive', '/m/Брат 2 (2000).mkv', 'Брат.2.2000', Reason.SAME_MEDIA),
    Case('D15-extra', TOY, 'Toy.Story.1995.Extended', Reason.EDITION_MISMATCH),
    Case('D15-conflict', CUT, 'Toy.Story.1995.Theatrical', Reason.EDITION_MISMATCH),
    Case('D15-required', CUT, 'Toy.Story.1995', Reason.MISSING_EDITION),
    Case('D15-match', CUT, 'Toy.Story.Extended.Cut.1995', Reason.SAME_MEDIA),
    Case('D15-other-year', CUT, 'Toy.Story.1996', Reason.YEAR_MISMATCH),
    Case('empty', TOY, '', Reason.UNREADABLE_TITLE),
    Case('metadata-only', TOY, '1080p.BluRay.x265-GRP', Reason.UNREADABLE_TITLE),
    Case('opaque', TOY, 'a8f3c0de91b2.mkv', Reason.UNREADABLE_TITLE, folder='Toy.Story.1995'),
    Case('no-episode', FALLOUT, 'Fallout.1080p.WEB', Reason.MISSING_EPISODE),
    Case('wrong-season', FALLOUT, 'Fallout.2x06', Reason.EPISODE_MISMATCH),
    Case('season', FALLOUT, 'Fallout.S01.Complete', Reason.PACK),
    Case('range', FALLOUT, 'Fallout.S01E06-E09', Reason.PACK),
    Case('range-spaced', FALLOUT, 'Fallout.S01E06 - 09.1080p.WEB', Reason.PACK),
    Case('range-verbose', FALLOUT, 'Fallout.S01E06.Episodes.06-09', Reason.PACK),
    Case('double', FALLOUT, 'Fallout.S01E06+E07.1080p', Reason.PACK),
    Case('multi', FALLOUT, 'Fallout.S01E06E07', Reason.PACK),
    Case('movie-tv', TOY, 'Toy.Story.S01E02', Reason.KIND_MISMATCH),
    Case('movie-tv-x', TOY, 'Toy.Story.1x02', Reason.KIND_MISMATCH),
    Case('roman', TOY, 'Toy.Story.IV.1995', Reason.TITLE_MISMATCH),
    Case('repeat', TOY, 'Toy.Toy.Story.1995', Reason.TITLE_MISMATCH),
    Case('number-title', '/m/1917 (2019).mkv', '1917.2019.1080p', Reason.SAME_MEDIA),
    Case('remaster', '/m/Blade Runner (1982).mkv', 'Blade.Runner.1982.Remastered.2007', Reason.SAME_MEDIA),
    Case('undated-source', '/m/Toy Story.mkv', 'Toy.Story.1995', Reason.SAME_MEDIA),
    Case('ambiguous', TOY, 'Toy Story (1995) (1996)', Reason.AMBIGUOUS_YEAR),
    Case('contraction', "/m/Don't Look Up (2021).mkv", 'Don.t.Look.Up.2021', Reason.SAME_MEDIA),
    Case('acronym', '/tv/S.W.A.T.S01E02.mkv', 'SWAT.S01E02', Reason.SAME_MEDIA),
    Case('edition-alias', '/m/Film (2024) Uncut.mkv', 'Film.2024.Uncensored', Reason.SAME_MEDIA),
    Case('folder-year', TOY, 'Toy.Story.mkv', Reason.SAME_MEDIA, folder='Toy.Story.1995'),
    Case('folder-conflict', TOY, 'Toy.Story.1995.mkv', Reason.YEAR_MISMATCH, folder='Toy.Story.1996'),
    Case('file-conflict', TOY, 'Toy.Story.1996.mkv', Reason.YEAR_MISMATCH, folder='Toy.Story.1995'),
    Case('folder-edition', CUT, 'Toy.Story.1995.mkv', Reason.SAME_MEDIA, folder='Toy.Story.1995.Extended'),
    Case('folder-title', TOY, 'Toy.Story.1995.mkv', Reason.TITLE_MISMATCH, folder='Heat.1995'),
    Case('folder-generic', TOY, 'Toy.Story.mkv', Reason.MISSING_YEAR, folder='completed'),
]


@pytest.mark.parametrize('case', CASES, ids=lambda case: case.id)
def test_identity(case):
    result = match_media(case.source, case.candidate, folder=case.folder)
    assert result.verdict is case.verdict
    assert result.reason is case.reason
    assert allows_tracking(result, verified_binding=False) is (case.verdict is Verdict.MATCH)
    assert allows_tracking(result, verified_binding=True) is (case.verdict is not Verdict.NO_MATCH)


def test_windows_series_folder():
    source = parse_source(r'C:\tv\Ghosts (2019)\Season 01\Ghosts - 1x02.mkv')
    assert (source.title, source.year, source.season, source.episode) == ('Ghosts', 2019, 1, 2)
    assert compare(source, parse_candidate('Ghosts.S01E02.2021')).reason is Reason.YEAR_MISMATCH


def test_title_check_alone_does_not_decide_edition():
    assert match_media(CUT, 'Toy.Story.1995', check_edition=False).verdict is Verdict.MATCH


@pytest.mark.parametrize('description', ['Episode 12', '123 Days'])
def test_episode_description_does_not_replace_code_or_create_pack(description):
    path = f'/tv/Fallout/Season 01/Fallout - S01E06 - {description}.mkv'
    assert match_media(path, 'Fallout.S01E06').verdict is Verdict.MATCH


def test_season_directory_supplies_season_for_verbose_episode_name():
    path = '/tv/Fallout (2024)/Season 01/Fallout - Episode 6.mkv'
    assert match_media(path, 'Fallout.S01E06').verdict is Verdict.MATCH
    assert match_media(path, 'Fallout.2023.S01E06').reason is Reason.YEAR_MISMATCH


def test_episode_folder_cannot_supply_file_episode():
    result = match_media(FALLOUT, 'Fallout.mkv', folder='Fallout.S01E06')
    assert result.reason is Reason.MISSING_EPISODE


def test_release_date_precedes_remaster_date():
    result = match_media('/m/Blade Runner (2007).mkv', 'Blade.Runner.1982.Remastered.2007')
    assert result.reason is Reason.YEAR_MISMATCH

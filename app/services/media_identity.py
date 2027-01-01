"""Compare release and payload names with a library source, without I/O."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, replace
from enum import Enum
from functools import lru_cache

from app.services.movie_edition import movie_path_edition, split_movie_edition


class Verdict(str, Enum):
    MATCH = 'MATCH'
    NO_MATCH = 'NO_MATCH'
    UNKNOWN = 'UNKNOWN'


class Reason(str, Enum):
    SAME_MEDIA = 'SAME_MEDIA'
    KIND_MISMATCH = 'KIND_MISMATCH'
    PACK = 'PACK'
    TITLE_MISMATCH = 'TITLE_MISMATCH'
    YEAR_MISMATCH = 'YEAR_MISMATCH'
    EPISODE_MISMATCH = 'EPISODE_MISMATCH'
    EDITION_MISMATCH = 'EDITION_MISMATCH'
    UNREADABLE_TITLE = 'UNREADABLE_TITLE'
    MISSING_YEAR = 'MISSING_YEAR'
    MISSING_EPISODE = 'MISSING_EPISODE'
    MISSING_EDITION = 'MISSING_EDITION'
    AMBIGUOUS_YEAR = 'AMBIGUOUS_YEAR'


@dataclass(frozen=True)
class Result:
    verdict: Verdict
    reason: Reason


@dataclass(frozen=True)
class Identity:
    title: str
    tokens: tuple[str, ...]
    year: int | None
    season: int | None
    episode: int | None
    pack: bool
    editions: frozenset[str]
    ambiguous_year: bool = False
    folder: Identity | None = None

    @property
    def is_tv(self) -> bool:
        return self.season is not None or self.pack


_VIDEO = re.compile(r'\.(?:mkv|mp4|m4v|avi|mov|wmv|ts|m2ts|webm|nzb|torrent)$', re.I)
_YEAR = re.compile(r'\b(?:19|20)\d{2}\b')
_EPISODE = re.compile(
    r'\b(?:s(\d{1,2})\s*e|(\d{1,2})x|season\s*(\d{1,2})\s*episode\s*)'
    r'(\d{1,3})(?=\b|e\d)', re.I,
)
# " - 123" may be an episode title. A bare end number needs a compact
# hyphen, an explicit range word or an E marker.
_RANGE = re.compile(
    r'(?:-|\s*(?:[-+&]\s*)?e|\s*(?:to|thru|through)\s*e?)\d{1,3}\b'
    r'|\s*[-+&]\s*\d{1,3}(?=\s*(?:$|\d{3,4}[pi]\b))'
    r'|\s*(?:episodes?|eps?)\s*\d{1,3}\s*(?:-|to|thru|through)\s*\d{1,3}\b',
    re.I,
)
_PACK = re.compile(r'\b(?:s\d{1,2}|seasons?\s*\d{1,2}|complete series|series pack)\b', re.I)
_TECH = re.compile(
    r'\b(?:(?:480|576|720|1080|1440|2160|4320)[pi]|\d{3,4}x\d{3,4}|[248]k|'
    r'blu[ -]?ray|remux|web[ -]?dl|webrip|hdtv|dvdrip|hevc|av1|[hx] ?26[45]|'
    r'remaster(?:ed)?|restored)\b', re.I,
)
_ALIASES = {
    ('the', 'oa'): ('oa',),
    ('marvels', 'agents', 'of', 'shield'): ('agents', 'of', 'shield'),
}


def _words(title: str, *, split: bool = False) -> tuple[str, ...]:
    folded = unicodedata.normalize('NFKD', title.casefold())
    folded = ''.join(c for c in folded if not unicodedata.combining(c))
    folded = re.sub(r"['‘’ʼ\x60´]", ' ' if split else '', folded)
    # Join dotted initialisms and numbers such as 9-1-1, never arbitrary words.
    folded = re.sub(r'\b[a-z0-9](?:[ .-][a-z0-9]){2,}\b',
                    lambda m: re.sub(r'[ .-]', '', m.group()), folded)
    words = tuple(re.findall(r'[^\W_]+', folded))
    return _ALIASES.get(words, words)


def _same_title(left: Identity, right: Identity) -> bool:
    return left.tokens == right.tokens or _words(left.title, split=True) == _words(right.title, split=True)


def _title_and_year(text: str) -> tuple[str, int | None, bool]:
    """A leading year is a title. Adjacent title numbers precede the date."""
    years = [m for m in _YEAR.finditer(text) if text[:m.start()].strip(' ([{')]
    if not years:
        return text, None, False
    marked = [m for m in years if text[m.start()-1:m.end()+1] == f'({m.group()})']
    chosen = marked[0] if marked else years[-1]
    ambiguous = len(marked) > 1 or (
        not marked and any(text[a.end():b.start()].strip(' -') for a, b in zip(years, years[1:]))
    )
    if ambiguous:
        chosen = years[0]
    return text[:chosen.start()], None if ambiguous else int(chosen.group()), ambiguous


@lru_cache(maxsize=4096)
def _parse(name: str) -> Identity:
    stem = _VIDEO.sub('', name)
    text = re.sub(r'\{(?:imdb|tmdb|tvdb|edition)-[^}]*\}', '', stem, flags=re.I)
    text = re.sub(r'[._\s]+', ' ', text).strip()
    episodes = list(_EPISODE.finditer(text))
    season = episode = None
    series_year = None
    if episodes:
        code = episodes[0]
        season = int(code[1] or code[2] or code[3])
        episode = int(code[4])
        tail = text[code.end():]
        pack = len(episodes) > 1 or bool(_RANGE.match(tail))
        # Some indexers put the series date directly after the episode code.
        date = _YEAR.match(tail.lstrip(' (['))
        series_year = int(date.group()) if date else None
        text = text[:code.start()]
    else:
        marker = _PACK.search(text)
        pack = bool(marker)
        if marker:
            text = text[:marker.start()]

    text = _TECH.split(text, maxsplit=1)[0]
    title, year, ambiguous = _title_and_year(text)
    title = title.strip(' ()[]{}-')
    if series_year and year and year != series_year:
        ambiguous = True
    editions = frozenset() if episodes or pack else split_movie_edition(stem)[1]
    if editions:
        # Use only edition boundaries here. The edition parser's first year
        # may be part of the title (e.g. Wonder Woman 1984).
        base, before_date = split_movie_edition(title)
        if before_date and base:
            title = base
    if re.fullmatch(r'[a-fA-F0-9]{12,}', title):
        title = ''
    return Identity(title, _words(title), year or series_year, season, episode, pack, editions, ambiguous)


def _parts(path: str) -> list[str]:
    return re.split(r'[/\\]+', str(path or '').rstrip('/\\'))


@lru_cache(maxsize=1024)
def parse_source(path: str) -> Identity:
    parts = _parts(path)
    source = _parse(parts[-1])
    if len(parts) > 1:
        parent = parts[-2]
        season_dir = re.fullmatch(r'Season\s*(\d+)', parent, re.I)
        if season_dir and len(parts) > 2:
            parent = parts[-3]
            match = re.search(r'\bEpisode\s*(\d{1,3})\b', re.sub(r'[._]', ' ', parts[-1]), re.I)
            if match and not source.is_tv:
                source = _parse(f'{parts[-1][:match.start()]} S{season_dir[1]}E{match[1]}')
        context = _parse(parent)
        if source.is_tv and not source.tokens:
            source = replace(source, title=context.title, tokens=context.tokens)
        if source.year is None and _same_title(source, context):
            source = replace(source, year=context.year, ambiguous_year=source.ambiguous_year or context.ambiguous_year)
    if not source.is_tv:
        source = replace(source, editions=movie_path_edition(str(path or '')))
    return source


def parse_candidate(name: str, *, folder: str | None = None) -> Identity:
    item = _parse(_parts(name)[-1])
    if folder:
        label = _parts(folder)[-1]
        parent = _parse(label)
        # Ordinary download roots and season directories are not releases.
        if parent.tokens and (parent.year or parent.ambiguous_year or parent.is_tv
                              or parent.editions or _TECH.search(label)):
            item = replace(item, folder=parent)
    return item


def compare(expected: Identity, candidate: Identity, *, check_edition: bool = True) -> Result:
    """Check every contradiction before allowing missing evidence to decide."""
    evidence = (candidate, candidate.folder) if candidate.folder else (candidate,)
    if not expected.is_tv and any(item.is_tv for item in evidence):
        return Result(Verdict.NO_MATCH, Reason.KIND_MISMATCH)
    if expected.pack or any(item.pack for item in evidence):
        return Result(Verdict.NO_MATCH, Reason.PACK)
    if expected.tokens and any(item.tokens and not _same_title(expected, item) for item in evidence):
        return Result(Verdict.NO_MATCH, Reason.TITLE_MISMATCH)
    years = {item.year for item in (expected, *evidence) if item.year is not None}
    if len(years) > 1:
        return Result(Verdict.NO_MATCH, Reason.YEAR_MISMATCH)
    if any(item.episode is not None and (item.season, item.episode) != (expected.season, expected.episode)
           for item in evidence):
        return Result(Verdict.NO_MATCH, Reason.EPISODE_MISMATCH)
    movie_edition = check_edition and not expected.is_tv
    if movie_edition and any(item.editions and item.editions != expected.editions for item in evidence):
        return Result(Verdict.NO_MATCH, Reason.EDITION_MISMATCH)

    if not expected.tokens or not candidate.tokens:
        return Result(Verdict.UNKNOWN, Reason.UNREADABLE_TITLE)
    if expected.ambiguous_year or any(item.ambiguous_year for item in evidence):
        return Result(Verdict.UNKNOWN, Reason.AMBIGUOUS_YEAR)
    if expected.is_tv and candidate.episode is None:
        return Result(Verdict.UNKNOWN, Reason.MISSING_EPISODE)
    if not expected.is_tv and expected.year is not None and not any(item.year for item in evidence):
        return Result(Verdict.UNKNOWN, Reason.MISSING_YEAR)
    if movie_edition and expected.editions and not any(item.editions for item in evidence):
        return Result(Verdict.UNKNOWN, Reason.MISSING_EDITION)
    return Result(Verdict.MATCH, Reason.SAME_MEDIA)


def match_media(source_path: str, candidate_name: str, *, folder: str | None = None,
                check_edition: bool = True) -> Result:
    return compare(parse_source(source_path), parse_candidate(candidate_name, folder=folder),
                   check_edition=check_edition)


def allows_tracking(result: Result, *, verified_binding: bool) -> bool:
    return result.verdict is Verdict.MATCH or (verified_binding and result.verdict is Verdict.UNKNOWN)

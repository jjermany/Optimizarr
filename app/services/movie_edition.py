import re


_YEAR = re.compile(r'\b(?:19|20)\d{2}\b')
_RELEASE_INFO = re.compile(
    r'\b(?:(?:480|576|720|1080|1440|2160|4320)[pi]|[248]k|bluray|remux|web\s?dl|webrip|hdtv)\b',
    re.IGNORECASE,
)
_EDITION_TAG = re.compile(r'\{edition-([^}]+)\}', re.IGNORECASE)
_VIDEO_EXTENSION = re.compile(r'\.(?:mkv|mp4|m4v|avi|mov|wmv|ts|m2ts|webm)$', re.IGNORECASE)
_SEPARATORS = re.compile(r'[._-]+')
_EDITION_PATTERNS = {
    'sing along': r'sing\s*along(?:\s+version)?',
    'directors cut': r"director(?:'|’)?s?\s*cut",
    'extended': r'extended(?:\s+(?:cut|edition|version))?',
    'theatrical': r'theatrical(?:\s+(?:cut|edition|version))?',
    'imax': r'imax(?:\s+enhanced)?',
    'open matte': r'open\s*matte',
    'unrated': r'unrated',
    'uncut': r'(?:uncut|uncensored)(?:\s+(?:edition|version))?',
    'censored': r'censored(?:\s+(?:edition|version))?',
    'final cut': r'final\s+cut',
}
_EDITION_MARKER = re.compile(
    r'\b(?:edition\s+)?(?:' + '|'.join(
        f"(?P<{edition.replace(' ', '_')}>{pattern})" for edition, pattern in _EDITION_PATTERNS.items()
    ) + r')\b',
    re.IGNORECASE,
)


def _explicit_edition(label: str) -> str:
    normalized = _SEPARATORS.sub(' ', label).strip().lower()
    return next(
        (edition for edition, pattern in _EDITION_PATTERNS.items() if re.fullmatch(pattern, normalized)),
        ' '.join(re.findall(r'[^\W_]+', normalized)),
    )


def split_movie_edition(name: str) -> tuple[str, frozenset[str]]:
    """Return the base title and edition labels from a filename or release name."""
    name = _VIDEO_EXTENSION.sub('', name)
    tags = {_explicit_edition(match) for match in _EDITION_TAG.findall(name)} - {''}
    clean = _SEPARATORS.sub(' ', _EDITION_TAG.sub(' ', name))
    boundary = re.search(r'\((?:19|20)\d{2}\)', clean) or _YEAR.search(clean) or _RELEASE_INFO.search(clean)
    title = clean[:boundary.start()] if boundary else clean
    metadata = clean[boundary.end():] if boundary else ''
    editions = tags | {match.lastgroup.replace('_', ' ') for match in _EDITION_MARKER.finditer(metadata)}

    # Releases also put edition labels immediately before the year or quality tag.
    title = title.strip(' ()[]{}')
    while match := next((match for match in _EDITION_MARKER.finditer(title) if match.end() == len(title)), None):
        base_title = title[:match.start()].rstrip(' ()[]{}')
        if not base_title or base_title.lower() in {'the', 'a', 'an'}:
            break
        editions.add(match.lastgroup.replace('_', ' '))
        title = base_title

    return title, frozenset(editions)


def movie_path_edition(path: str) -> frozenset[str]:
    """Read edition labels from the file or its immediate movie folder."""
    parts = re.split(r'[\\/]+', str(path or ''))
    title, editions = split_movie_edition(parts[-1])
    if editions or len(parts) < 2:
        return editions

    folder = parts[-2]
    folder_title, folder_editions = split_movie_edition(folder)
    if folder_editions and (
        _EDITION_TAG.search(folder)
        or _YEAR.search(_SEPARATORS.sub(' ', folder))
        or folder_title.casefold() == title.casefold()
    ):
        return folder_editions
    return editions

"""Recognise trailers and other extras that live beside real media.

Tools such as Trailarr, Plex, Jellyfin and Emby keep extras either in a named
subfolder of the movie/show folder (``Trailers/``) or next to the main file
with a suffix (``Movie (2021)-trailer.mkv``). They share the title and year of
the main media, so they must never be queued or mistaken for an optimized copy.
"""

from pathlib import Path

# Subfolder names used by Plex, Jellyfin and Emby (compared case-insensitively).
_EXTRAS_DIRECTORY_NAMES = frozenset({
    'trailers',
    'extras',
    'featurettes',
    'behind the scenes',
    'deleted scenes',
    'interviews',
    'scenes',
    'shorts',
    'other',
    'clips',
    'sample',
    'samples',
    'backdrops',
    'theme-music',
})

# Filename suffixes that only ever mean "extra"; matched in any letter case.
_EXTRA_SUFFIXES_ANY_CASE = (
    '-trailer',
    '-featurette',
    '-behindthescenes',
    '-deleted',
    '-deletedscene',
    '-interview',
    '-sample',
)

# These double as plausible release-group tags (``...x265-SCENE``), which are
# conventionally upper case, so only the lower-case media-server form counts.
_EXTRA_SUFFIXES_LOWER_ONLY = ('-scene', '-short', '-other', '-clip', '-extra')


def is_extras_directory_name(name: str) -> bool:
    return str(name or '').strip().lower() in _EXTRAS_DIRECTORY_NAMES


def has_extra_suffix(path: Path | str) -> bool:
    stem = Path(path).stem
    return stem.lower().endswith(_EXTRA_SUFFIXES_ANY_CASE) or stem.endswith(_EXTRA_SUFFIXES_LOWER_ONLY)


def is_extra_media_file(path: Path | str, library_root: Path | str | None = None) -> bool:
    """Return True for a trailer/extra file.

    Extras folders sit inside a movie or show folder, so a folder directly
    under ``library_root`` is treated as a category (``Movies/Shorts/...``),
    not as extras. Without a root only the file's own folder is checked.
    """
    media_path = Path(path)
    if has_extra_suffix(media_path):
        return True

    if library_root is not None and str(library_root).strip():
        try:
            folders = media_path.relative_to(Path(library_root)).parts[:-1]
        except ValueError:
            folders = None
        if folders is not None:
            return any(is_extras_directory_name(folder) for folder in folders[1:])

    return is_extras_directory_name(media_path.parent.name)

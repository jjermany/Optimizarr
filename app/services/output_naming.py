"""Output filename construction shared by encodes and download imports.

Per-profile ``output_naming``: ``source`` keeps the full source stem and adds
the output suffix (the original behaviour); ``clean`` drops the source release's square-bracket tags (quality, HDR,
audio, codec) and its trailing release group, since none of them describe
the optimized file, then append the profile's output suffix (e.g. ``-1080p``).

    O'Dessa (2025) {tmdb-1075456} [WEBDL-2160p Proper][DV HDR10][EAC3 Atmos 5.1][h265]-FLUX
    -> O'Dessa (2025) {tmdb-1075456}-1080p

Kept on purpose:
* curly-brace tags (``{tmdb-..}``, ``{imdb-..}``, ``{edition-..}``) so media
  servers still match the same movie and edition;
* square-bracket metadata-id tags (``[tmdbid-..]``, ``[imdbid-..]``,
  ``[tvdbid-..]``) for the same reason.

Names without square-bracket tags (scene-style ``Movie.2025.2160p.WEB-DL-GRP``)
are left as they are: there is no reliable way to tell the title from the
tags, so the source stem is used unchanged, as before.

The output suffix always stays at the end of the stem, which is what the
duplicate-output detection (discovery skip, cleanup, identity matching)
relies on, so existing outputs named with the full source stem are still
recognised.
"""

from __future__ import annotations

import re
from pathlib import Path

_ID_TAG_RE = re.compile(r'^(?:tmdb|imdb|tvdb)(?:id)?-[A-Za-z0-9]+$', re.IGNORECASE)
_BRACKET_RE = re.compile(r'\[([^\[\]]*)\]')
# A release group directly after the last bracket tag: "...[h265]-FLUX".
_TRAILING_GROUP_RE = re.compile(r'\]-[A-Za-z0-9][A-Za-z0-9._]*$')


def clean_source_stem(stem: str) -> str:
    """Return ``stem`` without release tags, or ``stem`` itself if unsure."""
    if '[' not in stem:
        return stem

    without_group = _TRAILING_GROUP_RE.sub(']', stem)

    def _keep_id_tags(match: re.Match[str]) -> str:
        inner = match.group(1).strip()
        return f' [{inner}] ' if _ID_TAG_RE.match(inner) else ' '

    cleaned = _BRACKET_RE.sub(_keep_id_tags, without_group)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip(' ._-')
    # Tidy separators left dangling by removed tags: "Title - - S01E02".
    cleaned = re.sub(r'(?:\s-)+\s*$', '', cleaned).strip(' ._-')
    if not cleaned or cleaned.count('[') != cleaned.count(']'):
        return stem
    return cleaned


def output_stem(source_stem: str, output_suffix: str) -> str:
    return f'{clean_source_stem(source_stem)}{output_suffix}'


OUTPUT_NAMING_CLEAN = 'clean'
OUTPUT_NAMING_SOURCE = 'source'
OUTPUT_NAMING_CHOICES = (OUTPUT_NAMING_CLEAN, OUTPUT_NAMING_SOURCE)


def normalize_output_naming(value: object) -> str:
    """Anything but an explicit ``clean`` keeps the original naming.

    Jobs queued before this setting existed carry no value in their profile
    snapshot; they must keep the name their pre-flight checks were based on.
    """
    raw = getattr(value, 'value', value)
    return OUTPUT_NAMING_CLEAN if str(raw or '').strip().lower() == OUTPUT_NAMING_CLEAN else OUTPUT_NAMING_SOURCE


def output_path_for_source(
    source: Path | str,
    output_suffix: str,
    container: str,
    naming: object = OUTPUT_NAMING_SOURCE,
) -> Path:
    """Final output path for ``source`` (never equal to ``source``)."""
    source_path = Path(source)
    extension = str(container or '').strip().lstrip('.') or source_path.suffix.lstrip('.') or 'mkv'
    if normalize_output_naming(naming) == OUTPUT_NAMING_CLEAN:
        stem = output_stem(source_path.stem, output_suffix)
    else:
        stem = f'{source_path.stem}{output_suffix}'
    candidate = source_path.with_name(f'{stem}.{extension}')
    if candidate.name.lower() == source_path.name.lower():
        # Cleaning produced the source's own name (e.g. empty suffix): fall
        # back to the previous scheme rather than ever targeting the source.
        candidate = source_path.with_name(f'{source_path.stem}{output_suffix}.{extension}')
    return candidate

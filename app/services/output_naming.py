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

import json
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


# --- Output suffix -----------------------------------------------------------
#
# The suffix is derived from the profile's target resolution ("-1080p"), so it
# always describes the output and can't be mistyped. Profiles keep their old
# free-text ``output_suffix`` column only so outputs written under a custom
# suffix (e.g. "-opt") are still recognised.

_DEFAULT_TARGET_RESOLUTION = 1080
_RESOLUTION_LABEL_RE = re.compile(r'^[\s._-]*\d{3,4}[pi]$', re.IGNORECASE)


def _target_value(target_resolution: object) -> int:
    try:
        value = int(target_resolution)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return _DEFAULT_TARGET_RESOLUTION
    return value if value > 0 else _DEFAULT_TARGET_RESOLUTION


def resolution_suffix(target_resolution: object) -> str:
    """The output suffix for a target resolution: 1080 -> ``-1080p``."""
    return f'-{_target_value(target_resolution)}p'


def _legacy(legacy_suffix: object) -> str:
    return str(legacy_suffix or '').strip()


def target_satisfying_suffixes(target_resolution: object, legacy_suffix: object = None) -> tuple[str, ...]:
    """Suffixes that mark a file as an optimized output *meeting the target*.

    A legacy suffix that is itself a resolution label ("-1080p") only counts
    when it matches the current target; otherwise, after lowering the target
    to 720, every old 1080p output would wrongly count as already done.
    """
    suffixes = [resolution_suffix(target_resolution)]
    legacy = _legacy(legacy_suffix)
    if legacy and legacy not in suffixes and not _RESOLUTION_LABEL_RE.match(legacy):
        suffixes.append(legacy)
    return tuple(suffixes)


def parse_known_suffixes(raw: object) -> list[str]:
    """Suffixes a profile used for earlier targets (stored as a JSON list)."""
    if isinstance(raw, (list, tuple)):
        items = raw
    else:
        try:
            items = json.loads(str(raw or '') or '[]')
        except (TypeError, ValueError):
            return []
    if not isinstance(items, list):
        return []
    return [str(item).strip() for item in items if str(item or '').strip()]


def remember_output_suffix(raw: object, suffix: str) -> str:
    """Add ``suffix`` to a stored known-suffix list, returning the new JSON."""
    known = parse_known_suffixes(raw)
    suffix = str(suffix or '').strip()
    if suffix and suffix not in known:
        known.append(suffix)
    return json.dumps(known)


def output_marker_suffixes(
    target_resolution: object,
    legacy_suffix: object = None,
    known_suffixes: object = None,
) -> tuple[str, ...]:
    """Suffixes that mark a file as an Optimizarr output of *any* target.

    Includes suffixes from earlier targets, so outputs are never picked up as
    new sources after the target resolution changes.
    """
    suffixes = [resolution_suffix(target_resolution)]
    for extra in [_legacy(legacy_suffix), *parse_known_suffixes(known_suffixes)]:
        if extra and extra not in suffixes:
            suffixes.append(extra)
    return tuple(suffixes)


_OUTPUT_CONTAINERS = ('mkv', 'mp4')


def existing_output_for_source(
    source: Path | str,
    container: str,
    target_resolution: object,
    legacy_suffix: object = None,
) -> Path | None:
    """An existing output of ``source`` for this target under any naming.

    Covers both naming styles, a legacy custom suffix and either container,
    so the conflict policy sees an output written before a naming change
    instead of writing a second copy next to it. Never returns the source.
    """
    source_path = Path(source)
    containers = [str(container or '').strip().lstrip('.').lower() or 'mkv']
    containers += [item for item in _OUTPUT_CONTAINERS if item not in containers]
    try:
        source_resolved = source_path.resolve()
    except OSError:
        source_resolved = source_path
    for suffix in target_satisfying_suffixes(target_resolution, legacy_suffix):
        for naming in OUTPUT_NAMING_CHOICES:
            for extension in containers:
                candidate = output_path_for_source(source_path, suffix, extension, naming)
                try:
                    if candidate.resolve() == source_resolved:
                        continue
                except OSError:
                    if candidate == source_path:
                        continue
                if candidate.is_file():
                    return candidate
    return None

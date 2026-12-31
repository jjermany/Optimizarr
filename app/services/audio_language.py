"""The audio language a library wants: picking the track and judging releases."""
from __future__ import annotations

import re

# code -> (label, language tags a file may carry, words a release title may carry)
_LANGUAGES: dict[str, tuple[str, frozenset[str], frozenset[str]]] = {
    'eng': ('English', frozenset({'eng', 'en', 'english'}), frozenset({'english', 'eng'})),
    'ger': ('German', frozenset({'ger', 'deu', 'de', 'german'}), frozenset({'german', 'deutsch', 'ger'})),
    'fre': ('French', frozenset({'fre', 'fra', 'fr', 'french'}), frozenset({'french', 'truefrench', 'vff', 'vfq', 'vof'})),
    'spa': ('Spanish', frozenset({'spa', 'es', 'spanish'}), frozenset({'spanish', 'castellano', 'latino', 'spa'})),
    'ita': ('Italian', frozenset({'ita', 'it', 'italian'}), frozenset({'italian', 'ita'})),
    'por': ('Portuguese', frozenset({'por', 'pt', 'portuguese'}), frozenset({'portuguese', 'dublado'})),
    'dut': ('Dutch', frozenset({'dut', 'nld', 'nl', 'dutch'}), frozenset({'dutch'})),
    'rus': ('Russian', frozenset({'rus', 'ru', 'russian'}), frozenset({'russian', 'rus'})),
    'jpn': ('Japanese', frozenset({'jpn', 'ja', 'japanese'}), frozenset({'japanese', 'jpn'})),
    'kor': ('Korean', frozenset({'kor', 'ko', 'korean'}), frozenset({'korean', 'kor'})),
    'chi': ('Chinese', frozenset({'chi', 'zho', 'zh', 'cmn', 'yue', 'chinese'}), frozenset({'chinese', 'mandarin', 'cantonese'})),
    'hin': ('Hindi', frozenset({'hin', 'hi', 'hindi'}), frozenset({'hindi'})),
}
# Languages that cannot be chosen but still mark a release as not being in the chosen one.
_OTHER_RELEASE_WORDS = frozenset({
    'swedish', 'norwegian', 'danish', 'finnish', 'nordic', 'polish', 'czech', 'hungarian',
    'turkish', 'thai', 'tamil', 'telugu', 'arabic', 'hebrew', 'greek', 'ukrainian', 'vietnamese',
})
# A release with several audio languages; these normally include the original.
_MULTI_WORDS = frozenset({'multi', 'multilang', 'multilingual', 'dual', 'dl', 'ml'})
_UNKNOWN_TAGS = frozenset({'', 'und', 'unk', 'zxx', 'mis', 'mul'})
# Language words only count after the year or episode number, never in the title itself
# ("The French Dispatch", "The Italian Job").
_AFTER_TITLE_RE = re.compile(r'(?:^|[^a-z0-9])(?:(?:19|20)\d{2}|s\d{1,2}e\d{1,3})(?:[^a-z0-9]|$)(?P<rest>.*)$', re.DOTALL)

KEEP_DEFAULT = ''
SUPPORTED_CODES = tuple(_LANGUAGES)


def normalize_preference(value) -> str:
    """Return a supported language code, or '' for 'keep the file's default track'."""
    code = str(value or '').strip().lower()
    return code if code in _LANGUAGES else KEEP_DEFAULT


def language_label(code: str) -> str:
    entry = _LANGUAGES.get(normalize_preference(code))
    return entry[0] if entry else ''


def _tag(stream: dict) -> str:
    raw = str((stream.get('tags') or {}).get('language') or '').strip().lower()
    return re.split(r'[-_]', raw, maxsplit=1)[0]


def _is_default(stream: dict) -> bool:
    return bool((stream.get('disposition') or {}).get('default'))


def default_audio_ordinal(streams: list[dict]) -> int:
    for ordinal, stream in enumerate(streams):
        if _is_default(stream):
            return ordinal
    return 0


def pick_audio_track(streams: list[dict], preference) -> tuple[str, int]:
    """Choose the audio track to keep.

    Returns (outcome, ordinal among the audio streams):
      'default'  no preference set, or the file could not be read: the file's default track
      'matched'  a track in the preferred language
      'untagged' no track is tagged with the preferred language but some carry no
                 language at all, so the default track is kept on trust
      'missing'  every track is tagged, and none is the preferred language
    """
    code = normalize_preference(preference)
    fallback = default_audio_ordinal(streams)
    if not code or not streams:
        return 'default', fallback
    wanted = _LANGUAGES[code][1]
    matches = [ordinal for ordinal, stream in enumerate(streams) if _tag(stream) in wanted]
    if matches:
        flagged = [ordinal for ordinal in matches if _is_default(streams[ordinal])]
        return 'matched', (flagged or matches)[0]
    if any(_tag(stream) in _UNKNOWN_TAGS for stream in streams):
        return 'untagged', fallback
    return 'missing', fallback


def release_is_in_another_language(title: str, preference) -> bool:
    """True when a release title says its audio is another language only.

    A release naming several languages, or marked MULTI or dual language, is
    accepted. So is one that names no language at all.
    """
    code = normalize_preference(preference)
    if not code:
        return False
    match = _AFTER_TITLE_RE.search(str(title or '').lower())
    if not match:
        return False
    # 'WEB-DL' is a source, not the dual-language marker 'DL'.
    rest = re.sub(r'web[^a-z0-9]?dl', ' ', match.group('rest'))
    words = set(re.split(r'[^a-z0-9]+', rest))
    if words & _MULTI_WORDS or words & _LANGUAGES[code][2]:
        return False
    other_words = set(_OTHER_RELEASE_WORDS)
    for other_code, (_label, _tags, release_words) in _LANGUAGES.items():
        if other_code != code:
            other_words |= release_words
    return bool(words & other_words)

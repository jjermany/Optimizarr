from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
from threading import Event, Lock, RLock, Thread
import time
from typing import Any, Callable, Iterator

from app.core.resolution import meets_minimum_resolution, standard_width
from app.core.security import coerce_workspace_root
from app.services import audio_language
from app.services.output_naming import output_path_for_source, resolution_suffix

logger = logging.getLogger(__name__)

FPS_REGEX = re.compile(r"fps\s*=\s*(?P<fps>[0-9]*\.?[0-9]+)")
_ENCODER_CACHE: dict[str, bool] = {}
_SUPPORTED_ENCODERS = {
    'h264_qsv', 'hevc_qsv', 'av1_qsv',
    'h264_vaapi', 'hevc_vaapi', 'av1_vaapi',
    'libsvtav1', 'libx264', 'libx265',
}
_QSV_ERROR_PATTERN = re.compile(
    r'(qsv|mfx|vaapi|dri|renderD|hw_device|hwdevice|hwaccel|opencl)'
    r'.*(init|error|failed|device|open|create|alloc|load|unavailable|unsupported|permission|access)',
    re.IGNORECASE,
)
_FFMPEG_ERROR_PATTERN = re.compile(r'\b(error|failed|invalid|cannot|unable|no such|permission denied)\b', re.IGNORECASE)
# Matches the specific VAAPI output-buffer exhaustion error produced when the GPU
# encoder runs out of buffer slots (e.g. concurrent Plex transcodes holding them).
# This is a transient resource-contention error, not a permanent encoder failure.
_VAAPI_BUFFER_ERROR_PATTERN = re.compile(r'Failed to map output buffers', re.IGNORECASE)
# Backoff intervals (seconds) between VAAPI buffer retry attempts.
_VAAPI_BUFFER_RETRY_WAITS = (30, 60, 120)
# HDR-to-SDR software tone mapping filter chain.
# Converts HDR10/HLG (BT.2020 / PQ / HLG) to SDR BT.709 using zscale + tonemap.
# Used as a fallback when VAAPI hardware tone mapping is unavailable.
_HDR_TONEMAP_FILTERS = [
    'zscale=t=linear:npl=100',
    'format=gbrpf32le',
    'zscale=p=bt709',
    'tonemap=hable:desat=0',
    'zscale=t=bt709:m=bt709:r=tv',
    'format=yuv420p',
]
# HDR-to-SDR hardware tone mapping via Intel VEBOX (tonemap_vaapi).
# Requires the input to already be in a VAAPI surface (hardware decode).
# Produces NV12 output in VAAPI memory, ready for VAAPI encode.
# Used only for HDR10 and HLG (static metadata) where VEBOX is reliable.
# DV and HDR10+ use VAAPI hw-decode + hwdownload + CPU zscale instead —
# see the 'dolby_vision'/'hdr10plus' branch in _build_command_with_selection.
_VAAPI_TONEMAP_FILTER = 'tonemap_vaapi=format=nv12:p=bt709:t=bt709:m=bt709'
# HDR-to-SDR GPU tone mapping via Intel QSV VPP (vpp_qsv).
# Operates entirely within QSV surfaces; no CPU round-trip.  Handles HDR10/HLG
# dynamic metadata.  Note: color_primaries/color_transfer/color_matrix were
# removed — these options were only added in newer FFmpeg builds and cause an
# "Option not found" hard failure on older builds.  BT.709 output tagging is
# applied as stream-level codec flags at the encode step instead.
_VPP_QSV_TONEMAP_FILTER = 'vpp_qsv=tonemap=1'
ENCODER_OPTIONS_BY_CODEC = {
    # VAAPI is listed first: it uses the iHD driver directly (same as Plex) and
    # works without the Intel oneVPL GPU runtime that QSV requires.  QSV remains
    # as a secondary option so it can still be selected explicitly or used if a
    # future image ships a working VPL runtime.
    'h264': ['h264_vaapi', 'h264_qsv', 'libx264'],
    'hevc': ['hevc_vaapi', 'hevc_qsv', 'libx265'],
    'av1': ['av1_vaapi', 'av1_qsv', 'libsvtav1'],
}
_ACTIVE_FFMPEG_LOCK = Lock()
# Helper subprocess timeouts: a stalled network mount must not hang discovery,
# preflight or commit forever.
_FFPROBE_TIMEOUT_SECS = 60
_FFMPEG_CONCAT_TIMEOUT_SECS = 3600
_ACTIVE_FFMPEG_PROCESSES: dict[int, subprocess.Popen] = {}
_ACTIVE_FFMPEG_POSITIONS: dict[int, float] = {}
# Video frames encoded so far by each running job. The position above can stand
# still while these keep rising; see _run_ffmpeg.
_ACTIVE_FFMPEG_FRAMES: dict[int, int] = {}
_ACTIVE_RUNS: dict[int, 'ActiveRun'] = {}
# One lock per job workspace, held by an encode for as long as it runs. Whoever
# merges or deletes files in a workspace takes it first.
_WORKSPACE_LOCKS: dict[str, Any] = {}
_WORKSPACE_LOCK_WAIT_SECS = 30.0
_PROBE_ATTEMPTS = 3
_PROBE_RETRY_WAIT_SECS = 2.0
# ffprobe messages that blame the file itself. Anything else (a timeout, an I/O
# error on a flaky mount) says nothing about the saved progress.
_UNREADABLE_MEDIA_PATTERN = re.compile(
    r'invalid data found|moov atom not found|end of file|EBML header parsing failed', re.IGNORECASE,
)
# Stands in for a resume position while the saved encode could not be measured.
# Any position makes the next run look at the workspace; the exact one is always
# read from the files.
UNMEASURED_RESUME_POSITION = 0.001
# Less video than this left to encode counts as a finished encode.
_NEGLIGIBLE_REMAINDER_SECS = 0.5
# When QSV fails at runtime (MFX session error), try the VAAPI equivalent before
# giving up.  VAAPI uses the iHD driver directly — no VPL runtime needed.
_QSV_VAAPI_FALLBACK: dict[str, str] = {
    'h264_qsv': 'h264_vaapi',
    'hevc_qsv': 'hevc_vaapi',
    'av1_qsv': 'av1_vaapi',
}
# When VAAPI tonemap_vaapi (VEBOX) fails for HDR10/HLG content (unexpected driver
# or bitstream edge case), try the QSV equivalent before falling back to CPU zscale.
# DV and HDR10+ skip tonemap_vaapi entirely and never reach this path — they are
# handled proactively with VAAPI hw-decode + hwdownload + CPU zscale.
_VAAPI_QSV_FALLBACK: dict[str, str] = {
    'h264_vaapi': 'h264_qsv',
    'hevc_vaapi': 'hevc_qsv',
    'av1_vaapi': 'av1_qsv',
}


class ProbeFailed(Exception):
    """The saved encode could not be examined, which does not mean it is bad."""


@dataclass
class OptimizationMetrics:
    input_path: str
    output_path: str
    status: str
    skipped_reason: str | None = None
    height: int | None = None
    duration_seconds: float | None = None
    processed_seconds: float = 0.0
    fps: float | None = None
    return_code: int | None = None
    encoder_used: str | None = None
    codec_used: str | None = None
    hwaccel_used: bool | None = None
    used_fallback: bool = False
    fallback_reason: str | None = None
    error_message: str | None = None
    # stop_active_ffmpeg() ended this encode. Whoever called it owns the job's
    # next status, which may not be committed yet.
    stop_requested: bool = False


@dataclass
class ActiveRun:
    """State of one optimize_video() call, reachable from other threads.

    A fresh object per run, so a stop request can never carry over to a later
    run of the same job.
    """
    stop_requested: Event = field(default_factory=Event)
    # Source position already on disk when this run started.
    resume_offset: float = 0.0


@dataclass
class EncoderSelection:
    codec: str
    encoder: str
    use_qsv: bool
    use_vaapi: bool = False
    is_explicit_preference: bool = False
    hw_decode: bool = False
    # When True, skip vpp_qsv tonemap and fall back to CPU (zscale) tone mapping.
    # Set after a vpp_qsv tonemap failure; QSV encoding is preserved, only the
    # tone-mapping step moves to CPU.
    force_sw_tonemap: bool = False


def _container_from_profile(profile: dict[str, Any]) -> str:
    container = str(profile.get('container', 'mkv')).lower().strip('.')
    return container or 'mkv'


def _workspace_root_from_settings(settings: Any) -> Path:
    configured = str(getattr(settings, 'workspace_root', '/cache/workspaces') or '/cache/workspaces')
    return Path(coerce_workspace_root(configured))


def _job_workspace_path(settings: Any, job_id: int | None) -> Path:
    workspace_root = _workspace_root_from_settings(settings)
    folder_name = str(job_id) if job_id is not None else 'adhoc'
    return workspace_root / folder_name


def _ensure_clean_workspace(workspace_path: Path) -> None:
    if workspace_path.exists():
        shutil.rmtree(workspace_path, ignore_errors=True)
    workspace_path.mkdir(parents=True, exist_ok=True)


def _output_paths(input_path: str, profile: dict[str, Any], workspace_path: Path) -> tuple[Path, Path]:
    source = Path(input_path)
    resolved_output_path = str(profile.get('resolved_output_path') or '').strip()
    if resolved_output_path:
        final_output_path = Path(resolved_output_path)
        container = final_output_path.suffix.lstrip('.') or _container_from_profile(profile)
    else:
        container = _container_from_profile(profile)
        output_suffix = resolution_suffix(profile.get('target_resolution'))
        final_output_path = output_path_for_source(source, output_suffix, container, profile.get('output_naming'))
    partial_output_path = workspace_path / f'output.partial.{container}'
    return final_output_path, partial_output_path


@contextmanager
def workspace_lock(workspace: Path, timeout: float | None = None) -> Iterator[bool]:
    """Hold a job workspace; yields False if it stayed busy for `timeout` seconds."""
    with _ACTIVE_FFMPEG_LOCK:
        lock = _WORKSPACE_LOCKS.setdefault(str(workspace), RLock())
    acquired = lock.acquire(timeout=-1 if timeout is None else timeout)
    try:
        yield acquired
    finally:
        if acquired:
            lock.release()


def _resolve_conflict_target(path: Path) -> Path:
    if not path.exists():
        return path

    version = 2
    candidate = path
    while candidate.exists():
        candidate = path.with_name(f'{path.stem}-v{version}{path.suffix}')
        version += 1
    return candidate


def delete_workspace(settings: Any, job_id: int) -> None:
    workspace_path = _job_workspace_path(settings, job_id)
    shutil.rmtree(workspace_path, ignore_errors=True)


def delete_partial_output(settings: Any, job_id: int) -> None:
    workspace_path = _job_workspace_path(settings, job_id)
    if not workspace_path.exists():
        return
    for partial in workspace_path.glob('output.partial.*'):
        partial.unlink(missing_ok=True)


def get_active_run(job_id: int) -> ActiveRun | None:
    with _ACTIVE_FFMPEG_LOCK:
        return _ACTIVE_RUNS.get(job_id)


def stop_active_ffmpeg(job_id: int, wait_seconds: float = 5.0, only_run: ActiveRun | None = None) -> bool:
    """Stop the job's encode; with `only_run`, leave any other run of the job alone."""
    with _ACTIVE_FFMPEG_LOCK:
        # Mark the run before signalling the process: the encoder must be able to
        # tell a requested stop from a failure as soon as FFmpeg exits.
        run = _ACTIVE_RUNS.get(job_id)
        if only_run is not None and run is not only_run:
            return False
        if run is not None:
            run.stop_requested.set()
        process = _ACTIVE_FFMPEG_PROCESSES.get(job_id)
    if process is None:
        return False
    if process.poll() is not None:
        return True
    try:
        process.terminate()
        process.wait(timeout=max(0.1, float(wait_seconds)))
    except subprocess.TimeoutExpired:
        logger.warning('FFmpeg for job %s did not stop after terminate; killing it', job_id)
        try:
            process.kill()
            process.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            logger.exception('Failed to kill FFmpeg for job %s', job_id)
    except OSError:
        logger.exception('Failed to stop FFmpeg for job %s', job_id)
    return True


def get_active_position(job_id: int) -> float | None:
    """Return the most recently reported encode position (seconds) for an active job.

    A resumed encode never reports less than what it resumed from, so pausing it
    before FFmpeg prints its first progress line keeps the saved position.
    """
    with _ACTIVE_FFMPEG_LOCK:
        position = _ACTIVE_FFMPEG_POSITIONS.get(job_id)
        run = _ACTIVE_RUNS.get(job_id)
    if run is not None and run.resume_offset > (position or 0.0):
        return run.resume_offset
    return position


def _is_same_filesystem(source_path: Path, destination_dir: Path) -> bool:
    try:
        return os.stat(source_path).st_dev == os.stat(destination_dir).st_dev
    except OSError:
        return False


def _same_resolved_path(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return left == right


def _commit_output_file(
    partial_output_path: Path,
    final_output_path: Path,
    job_id: int | None,
    should_cancel: Callable[[], bool] | None = None,
) -> bool:
    final_output_path.parent.mkdir(parents=True, exist_ok=True)

    if _is_same_filesystem(partial_output_path, final_output_path.parent):
        try:
            os.replace(partial_output_path, final_output_path)
        except OSError:
            return False
        return True

    temp_target_name = f'.optimizarr-commit-{job_id or "job"}-{int(time.time() * 1000)}{final_output_path.suffix}'
    temp_target_path = final_output_path.parent / temp_target_name
    try:
        shutil.copy2(partial_output_path, temp_target_path)
        if should_cancel and should_cancel():
            # Copying a film takes minutes; a stop in the meantime still counts.
            temp_target_path.unlink(missing_ok=True)
            return False
        os.replace(temp_target_path, final_output_path)
        partial_output_path.unlink(missing_ok=True)
        return True
    except OSError:
        temp_target_path.unlink(missing_ok=True)
        return False


def _encoded_output_passes_size_floor(
    output_path: Path,
    duration_seconds: float | None,
    profile: dict[str, Any],
) -> tuple[bool, str | None]:
    """Reject only implausibly small long-form outputs.

    File size is not a direct quality measurement (codec and content complexity
    matter), so this is intentionally a low corruption/misconfiguration floor,
    not a target bitrate. Candidate ranking applies the stronger preference for
    larger source releases.
    """
    if not duration_seconds or duration_seconds < 600:
        return True, None
    try:
        size_bytes = output_path.stat().st_size
    except OSError:
        return False, 'encoded output is missing'

    target_height = int(profile.get('target_resolution') or 1080)
    if target_height >= 2160:
        minimum_mbps = 0.75
    elif target_height >= 1080:
        minimum_mbps = 0.30
    elif target_height >= 720:
        minimum_mbps = 0.18
    else:
        minimum_mbps = 0.10
    actual_mbps = (size_bytes * 8) / (float(duration_seconds) * 1_000_000)
    if actual_mbps < minimum_mbps:
        return (
            False,
            f'encoded output bitrate {actual_mbps:.2f} Mbps is below the '
            f'{minimum_mbps:.2f} Mbps safety floor for {target_height}p',
        )
    return True, None


_OUTPUT_DURATION_UNKNOWN = 'could not read encoded output duration'


def _encoded_output_duration_ok(output_path: Path, source_duration: float | None) -> tuple[bool, str | None]:
    """Reject outputs whose duration does not match the source (truncated encodes).

    FFmpeg can exit 0 after writing a short file (e.g. input read errors on a
    flaky mount). Skipped only when the source duration is unknown.
    """
    if not source_duration or source_duration <= 0:
        return True, None
    output_duration = _probe_media_duration(output_path)
    if output_duration is None:
        return False, _OUTPUT_DURATION_UNKNOWN
    tolerance = max(1.0, float(source_duration) * 0.02)
    if abs(output_duration - float(source_duration)) > tolerance:
        return (
            False,
            f'encoded output duration {output_duration:.1f}s does not match '
            f'source duration {float(source_duration):.1f}s',
        )
    return True, None


def refresh_encoder_cache() -> None:
    for name in _SUPPORTED_ENCODERS:
        _ENCODER_CACHE.setdefault(name, False)

    try:
        result = subprocess.run(
            ['ffmpeg', '-hide_banner', '-encoders'],
            capture_output=True, text=True, check=False, timeout=_FFPROBE_TIMEOUT_SECS,
        )
    except (OSError, subprocess.TimeoutExpired):
        logger.error('ffmpeg not found or not executable — encoder cache could not be populated')
        return

    if result.returncode != 0:
        logger.error('ffmpeg -encoders exited with code %s; encoder cache not populated', result.returncode)
        return

    encoder_lines = result.stdout
    for name in _SUPPORTED_ENCODERS:
        _ENCODER_CACHE[name] = bool(re.search(rf"\b{re.escape(name)}\b", encoder_lines))

    available = [n for n, ok in _ENCODER_CACHE.items() if ok]
    unavailable = [n for n, ok in _ENCODER_CACHE.items() if not ok]
    logger.info('Encoder cache refreshed — available: %s; unavailable: %s', available, unavailable)


def _encoder_available(encoder_name: str) -> bool:
    if not _ENCODER_CACHE:
        refresh_encoder_cache()
    if encoder_name not in _ENCODER_CACHE:
        return False
    return _ENCODER_CACHE[encoder_name]


def available_encoders_by_codec() -> dict[str, list[str]]:
    if not _ENCODER_CACHE:
        refresh_encoder_cache()

    available: dict[str, list[str]] = {}
    for codec, candidates in ENCODER_OPTIONS_BY_CODEC.items():
        available[codec] = [name for name in candidates if _encoder_available(name)]
    return available


def _libplacebo_available() -> bool:
    """Compatibility shim for older tests/config paths.

    The optimizer no longer routes through libplacebo at runtime, but some test
    suites monkeypatch this symbol directly.
    """
    return False


def _select_encoder(profile: dict[str, Any]) -> EncoderSelection | None:
    codec = str(profile.get('codec', 'h264')).lower()
    candidates = ENCODER_OPTIONS_BY_CODEC.get(codec, [])
    if not candidates:
        logger.warning('No known encoder candidates for codec %r', codec)
        return None

    preferred_encoder = str(profile.get('preferred_video_encoder', 'auto')).lower()
    if preferred_encoder and preferred_encoder != 'auto':
        if preferred_encoder in candidates:
            logger.debug('Using explicitly preferred encoder %r for codec %r', preferred_encoder, codec)
            return EncoderSelection(
                codec=codec,
                encoder=preferred_encoder,
                use_qsv=preferred_encoder.endswith('_qsv'),
                use_vaapi=preferred_encoder.endswith('_vaapi'),
                hw_decode=preferred_encoder.endswith('_vaapi'),
                is_explicit_preference=True,
            )
        logger.warning('Preferred encoder %r is not a valid candidate for codec %r; falling back to auto', preferred_encoder, codec)

    for candidate in candidates:
        if _encoder_available(candidate):
            logger.debug('Auto-selected encoder %r for codec %r', candidate, codec)
            return EncoderSelection(
                codec=codec,
                encoder=candidate,
                use_qsv=candidate.endswith('_qsv'),
                use_vaapi=candidate.endswith('_vaapi'),
                hw_decode=candidate.endswith('_vaapi'),
            )

    logger.warning('No available encoder found for codec %r (candidates checked: %s)', codec, candidates)
    return None


def _audio_args(audio_mode: str) -> list[str]:
    if audio_mode == 'copy':
        return ['-c:a', 'copy']
    if audio_mode == 'aac':
        return ['-c:a', 'aac', '-b:a', '192k']
    if audio_mode == 'ac3':
        return ['-c:a', 'ac3', '-b:a', '640k']
    if audio_mode == 'eac3':
        return ['-c:a', 'eac3', '-b:a', '768k']
    return ['-c:a', 'copy']


def _probe_audio_streams(input_path: str) -> list[dict[str, Any]]:
    command = [
        'ffprobe',
        '-v',
        'error',
        '-select_streams',
        'a',
        '-show_entries',
        'stream=index:stream_disposition=default:stream_tags=language',
        '-of',
        'json',
        input_path,
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=_FFPROBE_TIMEOUT_SECS)
    except (OSError, subprocess.TimeoutExpired):
        return []
    if result.returncode != 0:
        return []
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        return []
    streams = payload.get('streams') if isinstance(payload, dict) else None
    return streams if isinstance(streams, list) else []


class AudioLanguageMissing(Exception):
    """The source has no audio track in the language the library asks for."""


def audio_language_problem(input_path: str, profile: dict[str, Any]) -> str | None:
    """Say why the source cannot be encoded in the library's audio language, if so."""
    preference = audio_language.normalize_preference(profile.get('audio_language'))
    if not preference:
        return None
    outcome, _ordinal = audio_language.pick_audio_track(_probe_audio_streams(input_path), preference)
    if outcome != 'missing':
        return None
    return f'No {audio_language.language_label(preference)} audio track in the source file; nothing was encoded.'


def _select_primary_audio_index(input_path: str, preference: str = '') -> int:
    """Return the 0-based ordinal (among audio streams) of the track to keep.

    With a preferred language the track in that language wins, whichever track
    the file marks as default. A file with no such track is refused.
    """
    preference = audio_language.normalize_preference(preference)
    if preference:
        streams = _probe_audio_streams(input_path)
        outcome, ordinal = audio_language.pick_audio_track(streams, preference)
        label = audio_language.language_label(preference)
        if outcome == 'missing':
            raise AudioLanguageMissing(f'No {label} audio track in the source file; nothing was encoded.')
        if outcome == 'matched':
            logger.info('Selected %s audio track %d from %s', label, ordinal, input_path)
            return ordinal
        if outcome == 'untagged':
            logger.warning(
                'No audio track is tagged %s but some carry no language; keeping the default track %d from %s',
                label, ordinal, input_path,
            )
            return ordinal
    return _select_default_audio_index(input_path)


def _select_default_audio_index(input_path: str) -> int:
    """Return the 0-based ordinal (among audio streams) of the source's primary track.

    Without explicit mapping, FFmpeg selects the audio stream with the most
    channels, which frequently lands on a foreign-language dub track instead of
    the source's original language. Honour the container's own idea of the
    primary track: the stream flagged 'default', falling back to the first
    audio stream.
    """
    streams = _probe_audio_streams(input_path)
    for ordinal, stream in enumerate(streams):
        disposition = stream.get('disposition') or {}
        if disposition.get('default'):
            language = (stream.get('tags') or {}).get('language') or 'und'
            logger.info(
                'Selected default-flagged audio track %d (language=%s) from %s',
                ordinal, language, input_path,
            )
            return ordinal
    if streams:
        language = (streams[0].get('tags') or {}).get('language') or 'und'
        logger.info(
            'No default-flagged audio track; selected first audio track (language=%s) from %s',
            language, input_path,
        )
    return 0


# Subtitle codecs MKV can store as-is.
_MKV_COPYABLE_SUBTITLE_CODECS = {
    'subrip', 'srt', 'ass', 'ssa', 'webvtt',
    'hdmv_pgs_subtitle', 'dvd_subtitle', 'dvb_subtitle',
}
# Text-based codecs MKV cannot store directly but that convert cleanly to SRT.
_TEXT_SUBTITLE_CODECS = {'mov_text', 'text'}


def _probe_subtitle_codecs(input_path: str) -> list[str] | None:
    """Return codec names of the input's subtitle streams, or None if probing failed."""
    command = [
        'ffprobe',
        '-v',
        'error',
        '-select_streams',
        's',
        '-show_entries',
        'stream=codec_name',
        '-of',
        'json',
        input_path,
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=_FFPROBE_TIMEOUT_SECS)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    streams = payload.get('streams') if isinstance(payload, dict) else None
    if not isinstance(streams, list):
        return None
    return [str(stream.get('codec_name') or '').lower() for stream in streams]


def _subtitle_map_args(input_path: str) -> list[str]:
    codecs = _probe_subtitle_codecs(input_path)
    if codecs is None:
        # Probe failed — map whatever is there and copy, matching mkv-source behaviour.
        return ['-map', '0:s?', '-c:s', 'copy']
    args: list[str] = []
    output_ordinal = 0
    for source_ordinal, codec in enumerate(codecs):
        if codec in _MKV_COPYABLE_SUBTITLE_CODECS:
            subtitle_codec = 'copy'
        elif codec in _TEXT_SUBTITLE_CODECS:
            subtitle_codec = 'srt'
        else:
            logger.info(
                'Dropping subtitle track %d (codec=%s) not representable in MKV from %s',
                source_ordinal, codec, input_path,
            )
            continue
        args.extend(['-map', f'0:s:{source_ordinal}', f'-c:s:{output_ordinal}', subtitle_codec])
        output_ordinal += 1
    return args


def _stream_map_args(input_path: str, output_path: str, profile: dict[str, Any]) -> list[str]:
    container = Path(output_path).suffix.lstrip('.').lower() or _container_from_profile(profile)
    audio_index = _select_primary_audio_index(input_path, str(profile.get('audio_language') or ''))
    args = ['-map', '0:v:0', '-map', f'0:a:{audio_index}?']
    if container == 'mkv':
        # MKV can hold nearly any subtitle codec plus font attachments; keep them.
        args.extend(_subtitle_map_args(input_path))
        args.extend(['-map', '0:t?'])
    return args


def _software_preset(speed_preset: str) -> str:
    return {
        'fast': 'veryfast',
        'medium': 'medium',
        'slow': 'slow',
    }.get(speed_preset, 'medium')


def _qsv_preset(speed_preset: str) -> str:
    # These are conservative values supported by modern Intel QSV encoders.
    return {
        'fast': 'faster',
        'medium': 'medium',
        'slow': 'slow',
    }.get(speed_preset, 'medium')


def _vaapi_compression_level(speed_preset: str) -> str:
    # VAAPI exposes speed/quality trade-offs via -compression_level (Mesa 22.3+ / VCN).
    # 0 = speed (fastest, lower quality), 2 = balanced, 4 = quality (slowest, best quality).
    return {
        'fast': '0',
        'medium': '2',
        'slow': '4',
    }.get(speed_preset, '2')


def _svt_av1_preset(speed_preset: str) -> str:
    return {
        'fast': '8',
        'medium': '6',
        'slow': '4',
    }.get(speed_preset, '6')


def _derive_qsv_bitrate_from_crf(crf: int, target_height: int) -> int:
    # QSV quality controls are not consistently CRF-equivalent across codecs/drivers.
    # We emulate CRF by deriving a VBR target bitrate using a simple model:
    # - baseline: CRF 23 @ 1080p ~= 8 Mbps
    # - every 6 CRF points roughly doubles/halves target bitrate
    # - scale by pixel ratio against 1080p (height^2 approximation for similar AR)
    base_bitrate = 8.0
    quality_multiplier = 2 ** ((23 - crf) / 6.0)
    resolution_multiplier = (max(360, target_height) / 1080.0) ** 2
    derived = int(round(base_bitrate * quality_multiplier * resolution_multiplier))
    return max(1, min(80, derived))


def _video_rate_args(codec_impl: str, bitrate_mode: str, bitrate_mbps: int, crf: int, target_height: int) -> list[str]:
    if bitrate_mode == 'cbr':
        return [
            '-b:v',
            f'{bitrate_mbps}M',
            '-maxrate',
            f'{bitrate_mbps + 2}M',
            '-bufsize',
            f'{bitrate_mbps * 2}M',
        ]

    if codec_impl in {'libx264', 'libx265', 'libsvtav1'}:
        return ['-crf', str(crf)]

    if codec_impl in {'h264_qsv', 'hevc_qsv', 'av1_qsv', 'h264_vaapi', 'hevc_vaapi', 'av1_vaapi'}:
        # Neither QSV nor VAAPI support -crf; derive an equivalent VBR bitrate target.
        derived = _derive_qsv_bitrate_from_crf(crf, target_height)
        return ['-b:v', f'{derived}M', '-maxrate', f'{derived + 2}M', '-bufsize', f'{derived * 2}M']

    return ['-crf', str(crf)]


def _build_command_with_selection(
    input_path: str,
    output_path: str,
    profile: dict[str, Any],
    selection: EncoderSelection,
) -> list[str]:
    bitrate_mode = str(profile.get('bitrate_mode', 'cbr')).lower()
    speed_preset = str(profile.get('speed_preset', 'medium')).lower()
    audio_mode = str(profile.get('audio_mode', 'copy')).lower()
    target_height = int(profile.get('target_resolution', 1080) or 1080)
    bitrate_mbps = int(profile.get('bitrate_mbps', 8) or 8)
    crf = int(profile.get('crf', 23) or 23)

    source_height = _probe_height(input_path)
    source_width = _probe_width(input_path)
    should_scale = _should_scale_to_target_box(source_width, source_height, target_height)
    vaapi_scale_filter = _scale_filter_for_target_box(source_width, source_height, target_height, 'scale_vaapi', '-2')
    qsv_scale_filter = _scale_filter_for_target_box(source_width, source_height, target_height, 'scale_qsv', '-1')
    sw_scale_filter = _scale_filter_for_target_box(source_width, source_height, target_height, 'scale', '-2')

    video_preset_args: list[str] = []

    if selection.encoder in {'h264_qsv', 'hevc_qsv', 'av1_qsv'}:
        video_preset_args = ['-preset', _qsv_preset(speed_preset)]
    elif selection.encoder in {'h264_vaapi', 'hevc_vaapi', 'av1_vaapi'}:
        # VAAPI exposes speed/quality trade-offs via -compression_level (Mesa 22.3+ / VCN).
        video_preset_args = ['-compression_level', _vaapi_compression_level(speed_preset)]
    elif selection.encoder == 'libsvtav1':
        video_preset_args = ['-preset', _svt_av1_preset(speed_preset)]
    else:
        video_preset_args = ['-preset', _software_preset(speed_preset)]

    hw_device = str(profile.get('qsv_device') or '/dev/dri/renderD128').strip()
    apply_tonemap = bool(profile.get('source_is_hdr')) and bool(profile.get('tone_map_hdr'))

    if selection.use_vaapi and selection.hw_decode and not apply_tonemap:
        # Full GPU pipeline (SDR): VAAPI hardware decode keeps frames in GPU memory.
        # Eliminates the costly CPU decode + format=nv12 + hwupload step.
        command = [
            'ffmpeg',
            '-hwaccel', 'vaapi',
            '-hwaccel_device', hw_device,
            '-hwaccel_output_format', 'vaapi',
            '-i', input_path,
        ]
    elif selection.use_vaapi and selection.hw_decode and apply_tonemap:
        # Full GPU pipeline (HDR): hardware decode so tonemap_vaapi (Intel VEBOX) can
        # operate directly on VAAPI surfaces without a CPU round-trip.
        command = [
            'ffmpeg',
            '-hwaccel', 'vaapi',
            '-hwaccel_device', hw_device,
            '-hwaccel_output_format', 'vaapi',
            '-i', input_path,
        ]
    elif selection.use_vaapi:
        # Software decode fallback — used when hw_decode is off (e.g. after hw tonemap
        # failed and the job was retried with hw_decode=False).
        command = ['ffmpeg', '-vaapi_device', hw_device, '-i', input_path]
    elif selection.use_qsv:
        # All QSV paths (HDR vpp_qsv, HDR CPU-tonemap fallback, SDR) use software
        # decode via the VAAPI→QSV bridge.  The VAAPI device is needed for QSV
        # device enumeration; actual decoding happens on the CPU so we never hit
        # VEBOX or tonemap_vaapi here.
        command = [
            'ffmpeg',
            '-init_hw_device', f'vaapi=va:{hw_device}',
            '-init_hw_device', 'qsv=qs@va',
            '-filter_hw_device', 'qs',
            '-i', input_path,
        ]
    else:
        command = ['ffmpeg', '-i', input_path]

    if selection.use_vaapi and selection.hw_decode and not apply_tonemap:
        # Full GPU pipeline (SDR): frames already in VAAPI surfaces — only scale if needed.
        filters = [vaapi_scale_filter] if should_scale else []
        if filters:
            command.extend(['-vf', ','.join(filters)])
    elif selection.use_vaapi and selection.hw_decode and apply_tonemap:
        hdr_format = profile.get('source_hdr_format')
        if hdr_format in ('dolby_vision', 'hdr10plus'):
            # DV/HDR10+ carry dynamic/complex metadata that tonemap_vaapi (VEBOX)
            # handles unreliably.  Keep the fast VAAPI HW decoder, then hwdownload
            # to CPU for zscale tone mapping.  libplacebo (Vulkan) is intentionally
            # avoided here: running Vulkan shaders and VAAPI VDEnc simultaneously
            # causes GPU resource contention that makes encoding significantly slower
            # than letting the CPU handle tone mapping while the GPU encodes freely.
            filters = ['hwdownload,format=p010le'] + list(_HDR_TONEMAP_FILTERS) + ['format=nv12', 'hwupload']
        else:
            # HDR10/HLG: static metadata only — VEBOX (tonemap_vaapi) handles it well.
            # Full GPU pipeline: hardware decode → tonemap_vaapi → VAAPI encode.
            filters = [_VAAPI_TONEMAP_FILTER]
        if should_scale:
            filters.append(vaapi_scale_filter)
        command.extend(['-vf', ','.join(filters)])
    elif selection.use_vaapi:
        # Software decode fallback: CPU tone mapping → NV12 → hwupload → VAAPI encode.
        filters = []
        if apply_tonemap:
            filters.extend(_HDR_TONEMAP_FILTERS)
        filters.extend(['format=nv12', 'hwupload'])
        if should_scale:
            filters.append(vaapi_scale_filter)
        command.extend(['-vf', ','.join(filters)])
    elif selection.use_qsv and apply_tonemap and not selection.force_sw_tonemap:
        # QSV GPU tone mapping via Intel VPP (vpp_qsv=tonemap=1).
        # SW decode preserves 10-bit HDR pixel data; hwupload moves frames to QSV
        # surfaces in their native bit depth. vpp_qsv reads the stream's HDR
        # metadata and performs tone mapping entirely within the QSV pipeline —
        # no VEBOX (tonemap_vaapi) involved, so DV/HDR10+ content is handled.
        filters = ['hwupload=extra_hw_frames=64', _VPP_QSV_TONEMAP_FILTER]
        if should_scale:
            filters.append(qsv_scale_filter)
        command.extend(['-vf', ','.join(filters)])
    elif selection.use_qsv and apply_tonemap:
        # QSV encode with CPU tone mapping — used when vpp_qsv=tonemap=1 failed
        # (e.g. driver too old / pre-11th-gen Intel).
        # SW decode → CPU zscale/tonemap → NV12 → hwupload → QSV encode.
        filters = list(_HDR_TONEMAP_FILTERS)
        filters.extend(['format=nv12', 'hwupload=extra_hw_frames=64'])
        if should_scale:
            filters.append(qsv_scale_filter)
        command.extend(['-vf', ','.join(filters)])
    elif selection.use_qsv:
        # SDR path: software decode → format=nv12 → hwupload → scale_qsv → QSV encode.
        filters = ['format=nv12', 'hwupload=extra_hw_frames=64']
        if should_scale:
            filters.append(qsv_scale_filter)
        command.extend(['-vf', ','.join(filters)])
    else:
        filters = []
        if apply_tonemap:
            filters.extend(_HDR_TONEMAP_FILTERS)
        if should_scale:
            filters.append(sw_scale_filter)
        if filters:
            command.extend(['-vf', ','.join(filters)])

    command.extend(_stream_map_args(input_path, output_path, profile))
    command.extend(['-c:v', selection.encoder])
    command.extend(video_preset_args)
    command.extend(_video_rate_args(selection.encoder, bitrate_mode, bitrate_mbps, crf, target_height))
    command.extend(_audio_args(audio_mode))
    command.extend(['-progress', 'pipe:1', '-nostats', output_path])
    # Never prompt: fallbacks can re-run into an existing workspace file, and
    # FFmpeg would otherwise wait on stdin or refuse ("Not overwriting").
    command[1:1] = ['-nostdin', '-y']
    return command


def build_encoder_command(input_path: str, output_path: str, profile: dict[str, Any]) -> list[str]:
    selection = _select_encoder(profile)
    if not selection:
        codec = str(profile.get('codec', 'h264')).lower()
        fallback_encoder = 'libx264' if codec == 'h264' else 'libx265'
        selection = EncoderSelection(codec=codec, encoder=fallback_encoder, use_qsv=False)
    return _build_command_with_selection(input_path, output_path, profile, selection)


def _has_qsv_error(output_lines: list[str]) -> bool:
    return any(_QSV_ERROR_PATTERN.search(line) for line in output_lines)


def _has_vaapi_buffer_error(output_lines: list[str]) -> bool:
    return any(_VAAPI_BUFFER_ERROR_PATTERN.search(line) for line in output_lines)


# How long FFmpeg may go without advancing its output position before it is
# considered hung and terminated.  5 minutes is generous enough to tolerate
# slow hardware-init or brief I/O stalls while still catching a truly frozen
# process well before the user notices hours of silence.
_FFMPEG_STALL_TIMEOUT_SECS = 300
# How often the watchdog checks for stalls.  Keep well below
# _FFMPEG_STALL_TIMEOUT_SECS so detection is reasonably prompt.
_FFMPEG_WATCHDOG_POLL_SECS = 30


# Jobs whose last FFmpeg run was stopped by the watchdog. A stall ends with the
# same return code as any other kill, so this is what lets the log say which.
_FFMPEG_STALLED_JOBS: set[int] = set()

# One "key=value" line of FFmpeg's -progress output ("frame=36609", "speed=0.632x").
_PROGRESS_COUNTER_PATTERN = re.compile(r'^[a-z][a-z0-9_]*=\S*$')


def _ffmpeg_failure_reason(job_id: int | None, return_code: int | None) -> str:
    if job_id is not None and job_id in _FFMPEG_STALLED_JOBS:
        return 'stalled and was stopped'
    return f'failed (rc={return_code})'


def _ffmpeg_failure_tail(output_lines: list[str], limit: int = 40) -> list[str]:
    """The end of FFmpeg's output without the progress counters, which say nothing about a failure."""
    return [line for line in output_lines if not _PROGRESS_COUNTER_PATTERN.match(line)][-limit:]


def _run_ffmpeg_watchdog(
    job_id: int,
    process: subprocess.Popen,
    job_tag: str,
    stop_flag: Event,
) -> None:
    """Background thread that kills FFmpeg if it stops making progress.

    The main readline loop blocks indefinitely on a hung FFmpeg process.  This
    watchdog checks every 30 seconds; if neither the output position nor the
    number of encoded frames has moved for ``_FFMPEG_STALL_TIMEOUT_SECS`` it
    terminates the process, which closes the stdout pipe and unblocks the
    stalled loop.

    The position alone is not enough. FFmpeg 7 reports the position of the
    output stream that is furthest behind, and a subtitle track with few lines
    stays where its last line was, for many minutes, while the video is encoded
    normally.
    """
    last_position: float = 0.0
    last_frames: int = 0
    stall_start: float | None = None

    while not stop_flag.wait(timeout=_FFMPEG_WATCHDOG_POLL_SECS):
        if process.poll() is not None:
            # Process already finished naturally.
            break

        with _ACTIVE_FFMPEG_LOCK:
            current_position = _ACTIVE_FFMPEG_POSITIONS.get(job_id, 0.0)
            current_frames = _ACTIVE_FFMPEG_FRAMES.get(job_id, 0)

        if current_position > last_position or current_frames > last_frames:
            last_position = max(last_position, current_position)
            last_frames = max(last_frames, current_frames)
            stall_start = None
        else:
            if stall_start is None:
                stall_start = time.monotonic()
            stalled_for = time.monotonic() - stall_start
            if stalled_for >= _FFMPEG_STALL_TIMEOUT_SECS:
                logger.error(
                    '[%s] FFmpeg stalled (no encode progress for %.0fs), terminating process',
                    job_tag,
                    stalled_for,
                )
                _FFMPEG_STALLED_JOBS.add(job_id)
                try:
                    process.terminate()
                except OSError:
                    pass
                break


# "frame=1234" in FFmpeg's -progress output.
_PROGRESS_FRAME_PATTERN = re.compile(r'^frame=\s*(\d+)')


def _source_frame_rate(ffmpeg_command: list[str]) -> float | None:
    """Frames per second of the video the command reads, or None when it cannot be told."""
    try:
        input_path = ffmpeg_command[ffmpeg_command.index('-i') + 1]
        value = _run_ffprobe_value(input_path, 'stream=avg_frame_rate')
        if not value:
            return None
        numerator, _, denominator = value.partition('/')
        rate = float(numerator) / float(denominator or 1)
    except (ValueError, IndexError, ZeroDivisionError, TypeError, OSError):
        return None
    # Anything outside this is a misread, and would turn frames into nonsense.
    return rate if 1.0 <= rate <= 240.0 else None


def _run_ffmpeg(
    job_id: int | None,
    ffmpeg_command: list[str],
    duration: float | None,
    progress_callback: Callable[[dict[str, float | int | None]], None] | None,
    should_cancel: Callable[[], bool] | None,
    active_position_offset: float = 0.0,
) -> tuple[int | None, float, float | None, bool, list[str]]:
    job_tag = f'job {job_id}' if job_id is not None else 'adhoc'
    if should_cancel and should_cancel():
        # Stopped between attempts (e.g. paused or discarded while an earlier
        # encoder was failing over): don't start another ffmpeg.
        logger.info('[%s] Not starting FFmpeg: job was stopped', job_tag)
        return None, 0.0, None, True, []
    if job_id is not None:
        _FFMPEG_STALLED_JOBS.discard(job_id)
    logger.info('[%s] Running FFmpeg command: %s', job_tag, ' '.join(ffmpeg_command))
    try:
        process = subprocess.Popen(
            ffmpeg_command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    except OSError as exc:
        logger.error('[%s] Failed to launch FFmpeg: %s', job_tag, exc)
        return None, 0.0, None, bool(should_cancel and should_cancel()), []

    _watchdog_stop: Event | None = None
    if job_id is not None:
        with _ACTIVE_FFMPEG_LOCK:
            _ACTIVE_FFMPEG_PROCESSES[job_id] = process
            _ACTIVE_FFMPEG_POSITIONS[job_id] = 0.0
            _ACTIVE_FFMPEG_FRAMES[job_id] = 0
        _watchdog_stop = Event()
        Thread(
            target=_run_ffmpeg_watchdog,
            args=(job_id, process, job_tag, _watchdog_stop),
            daemon=True,
            name=f'ffmpeg-watchdog-{job_id}',
        ).start()

    current_fps: float | None = None
    processed_seconds = 0.0
    # What the progress shown to the user is worked out from. FFmpeg's own
    # position can lag far behind the video (see the watchdog), so the frames
    # encoded are counted as well, and the further of the two is shown.
    frame_rate = _source_frame_rate(ffmpeg_command) if progress_callback else None
    shown_seconds = 0.0
    was_cancelled = False
    started_at = time.monotonic()
    output_lines: list[str] = []

    assert process.stdout is not None
    finished_reading = False
    try:
        for raw_line in process.stdout:
            if should_cancel and should_cancel():
                was_cancelled = True
                process.terminate()
                break

            line = raw_line.strip()
            if not line:
                continue
            output_lines.append(line)

            if line.startswith('fps='):
                try:
                    current_fps = float(line.split('=', maxsplit=1)[1].strip())
                except ValueError:
                    current_fps = current_fps
            else:
                fps_match = FPS_REGEX.search(line)
                if fps_match:
                    current_fps = float(fps_match.group('fps'))

            if line.startswith('out_time_ms='):
                try:
                    out_time_ms = int(line.split('=', maxsplit=1)[1].strip())
                    processed_seconds = out_time_ms / 1_000_000
                    if job_id is not None:
                        with _ACTIVE_FFMPEG_LOCK:
                            _ACTIVE_FFMPEG_POSITIONS[job_id] = processed_seconds + max(0.0, active_position_offset)
                except ValueError:
                    # "N/A" until every output stream has written something.
                    processed_seconds = processed_seconds
                shown_seconds = max(shown_seconds, processed_seconds)
            else:
                frame_match = _PROGRESS_FRAME_PATTERN.match(line)
                if frame_match:
                    frames = int(frame_match.group(1))
                    if job_id is not None:
                        with _ACTIVE_FFMPEG_LOCK:
                            _ACTIVE_FFMPEG_FRAMES[job_id] = frames
                    if frame_rate:
                        shown_seconds = max(shown_seconds, frames / frame_rate)

            if progress_callback:
                progress_percent = 0
                eta_seconds: int | None = None
                if duration and duration > 0:
                    progress_percent = max(0, min(99, int((shown_seconds / duration) * 100)))
                    remaining = max(0.0, duration - shown_seconds)
                    elapsed = max(0.1, time.monotonic() - started_at)
                    processing_rate = shown_seconds / elapsed
                    eta_seconds = int(remaining / processing_rate) if processing_rate > 0 else int(remaining)

                progress_callback({'progress_percent': progress_percent, 'fps': current_fps, 'eta_seconds': eta_seconds})
        finished_reading = True
    finally:
        if _watchdog_stop is not None:
            _watchdog_stop.set()
        if finished_reading:
            process.wait()
        else:
            # A callback raised mid-encode: never leave FFmpeg running orphaned.
            try:
                process.terminate()
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                    process.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            except OSError:
                pass
        if job_id is not None:
            with _ACTIVE_FFMPEG_LOCK:
                _ACTIVE_FFMPEG_PROCESSES.pop(job_id, None)
                _ACTIVE_FFMPEG_POSITIONS.pop(job_id, None)
                _ACTIVE_FFMPEG_FRAMES.pop(job_id, None)

    rc = process.returncode
    if rc != 0 and not was_cancelled and should_cancel and should_cancel():
        # Killed from outside while no output line was being read.
        was_cancelled = True
        logger.info('[%s] FFmpeg stopped on request (return code %s)', job_tag, rc)
    if rc != 0 and not was_cancelled:
        logger.error('[%s] FFmpeg exited with return code %s', job_tag, rc)
        # Log all lines that look like errors first, then a tail of the full output
        error_lines = [l for l in output_lines if _FFMPEG_ERROR_PATTERN.search(l)]
        if error_lines:
            logger.error('[%s] FFmpeg error lines:\n%s', job_tag, '\n'.join(error_lines))
        tail = _ffmpeg_failure_tail(output_lines)
        logger.error('[%s] FFmpeg output (last %d lines):\n%s', job_tag, len(tail), '\n'.join(tail))
    elif rc == 0:
        logger.info('[%s] FFmpeg completed successfully (processed %.1fs)', job_tag, processed_seconds)

    return rc, processed_seconds, current_fps, was_cancelled, output_lines


def _run_ffprobe_value(input_path: str, entry: str) -> str | None:
    command = [
        'ffprobe',
        '-v',
        'error',
        '-select_streams',
        'v:0',
        '-show_entries',
        entry,
        '-of',
        'default=noprint_wrappers=1:nokey=1',
        input_path,
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=_FFPROBE_TIMEOUT_SECS)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None

    value = result.stdout.strip().splitlines()
    if not value:
        return None
    return value[-1].strip()


def _probe_height(input_path: str) -> int | None:
    value = _run_ffprobe_value(input_path, 'stream=height')
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _probe_width(input_path: str) -> int | None:
    try:
        value = _run_ffprobe_value(input_path, 'stream=width')
    except TypeError:
        return None
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _target_max_width(target_height: int) -> int:
    # Treat named heights as a standard 16:9 bounding box: 1080p => 1920x1080.
    return standard_width(target_height)


def _should_scale_to_target_box(source_width: int | None, source_height: int | None, target_height: int) -> bool:
    if source_height is None:
        return False
    return source_height > target_height or (
        source_width is not None and source_width > _target_max_width(target_height)
    )


def _scale_filter_for_target_box(
    source_width: int | None,
    source_height: int | None,
    target_height: int,
    filter_name: str,
    auto_dimension: str,
) -> str:
    max_width = _target_max_width(target_height)
    if source_width and source_height and (source_width / source_height) > (max_width / target_height):
        return f'{filter_name}={max_width}:{auto_dimension}'
    return f'{filter_name}={auto_dimension}:{target_height}'


def probe_video_height(input_path: str) -> int | None:
    return _probe_height(input_path)


def probe_video_width(input_path: str) -> int | None:
    return _probe_width(input_path)


def exceeds_target_box(width: int | None, height: int | None, target_height: int) -> bool:
    """Whether a frame is larger than the target's frame in either direction."""
    return _should_scale_to_target_box(width, height, target_height)


def dimensions_match_target_box(
    width: int | None,
    height: int | None,
    target_height: int,
    *,
    tolerance: int = 32,
) -> bool:
    """Return whether dimensions fill a standard target-resolution box.

    Scope releases commonly omit encoded black bars (for example 1920x800 for
    1080p). Either full target height or full target width therefore identifies
    the resolution class, provided neither dimension exceeds the target box.
    """
    if height is None:
        return False

    target_height = int(target_height)
    target_width = _target_max_width(target_height)
    height_matches = abs(int(height) - target_height) <= tolerance
    width_matches = width is not None and abs(int(width) - target_width) <= tolerance
    fits_box = int(height) <= target_height + tolerance and (
        width is None or int(width) <= target_width + tolerance
    )
    return fits_box and (height_matches or width_matches)


def probe_video_codec(input_path: str) -> str | None:
    value = _run_ffprobe_value(input_path, 'stream=codec_name')
    return value.lower() if value else None


def probe_video_duration(input_path: str) -> float | None:
    return _probe_duration_seconds(input_path)


def _probe_duration_seconds(input_path: str) -> float | None:
    value = _run_ffprobe_value(input_path, 'format=duration')
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _probe_partial_duration(workspace: Path) -> float | None:
    """Return the encoded length of the partial output in the workspace, ready to resume from."""
    partial = _find_partial(workspace)
    return _finalise_segment(partial) if partial is not None else None


def _find_partial(workspace: Path) -> Path | None:
    """Return the saved partial output, ignoring a half-finished merge next to it."""
    return next(
        (path for path in workspace.glob('output.partial.*') if not path.name.startswith('output.partial.recovered')),
        None,
    )


def _run_probe(command: list[str], timeout: float) -> str:
    """Run ffprobe on a saved encode; '' means the file is unreadable.

    Raises ProbeFailed when ffprobe could not do its job, so that a slow disk is
    never mistaken for a broken file.
    """
    problem = ''
    for attempt in range(_PROBE_ATTEMPTS):
        if attempt:
            time.sleep(_PROBE_RETRY_WAIT_SECS)
        try:
            result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=timeout)
        except FileNotFoundError as exc:  # no ffprobe: trying again will not help
            problem = str(exc)
            break
        except (OSError, subprocess.TimeoutExpired) as exc:
            problem = str(exc)
            continue
        if result.returncode == 0:
            return result.stdout
        problem = result.stderr.strip()
        if _UNREADABLE_MEDIA_PATTERN.search(problem):
            return ''
    raise ProbeFailed(f'ffprobe could not read {command[-1]}: {problem}')


def _probe_written_end(path: Path) -> tuple[bool, float | None]:
    """Return (has video, end of the video as recorded when the file was closed)."""
    output = _run_probe([
        'ffprobe', '-v', 'error',
        '-select_streams', 'v:0',
        '-show_entries', 'stream=duration:stream_tags=DURATION',
        '-of', 'json',
        str(path),
    ], _FFPROBE_TIMEOUT_SECS)
    try:
        streams = json.loads(output)['streams'] if output else []
    except (ValueError, KeyError, TypeError) as exc:
        raise ProbeFailed(f'unexpected ffprobe output for {path}') from exc
    if not streams:
        return False, None
    # MP4 keeps a duration per stream; Matroska writes it as a tag on a clean exit.
    tags = streams[0].get('tags') or {}
    return True, _parse_seconds(streams[0].get('duration')) or _parse_seconds(tags.get('DURATION')) or None


def _scan_complete_video(path: Path) -> tuple[int, float | None]:
    """Return how many leading video packets form a gapless run, and where it ends.

    A frame that others are reordered around is stored before them, so a killed
    encode can hold a frame whose predecessors were never written. Everything
    before the last packet that advances the timeline is complete.
    """
    output = _run_probe([
        'ffprobe', '-v', 'error',
        '-select_streams', 'v:0',
        '-show_entries', 'packet=pts_time,duration_time',
        '-of', 'csv=p=0',
        str(path),
    ], _FFMPEG_CONCAT_TIMEOUT_SECS)
    count, complete_end = 0, None
    latest, end = -1.0, 0.0
    for index, line in enumerate(output.splitlines()):
        fields = line.split(',')
        pts = _parse_seconds(fields[0])
        if pts is None:
            continue
        if pts > latest:
            count, complete_end, latest = index, end or None, pts
        end = max(end, pts + ((_parse_seconds(fields[1]) if len(fields) > 1 else None) or 0.0))
    return count, complete_end


def _probe_encoded_end(path: Path) -> float | None:
    """Return where the video in an interrupted encode really ends, in seconds.

    The container duration cannot be used here. The Matroska header is written
    with the length of the source and only corrected when FFmpeg exits cleanly,
    so a killed encode claims to be complete. Even after a clean exit it covers a
    subtitle that outlasts the last video frame.
    """
    has_video, end = _probe_written_end(path)
    if end or not has_video:
        return end
    return _scan_complete_video(path)[1]


def _finalise_segment(path: Path) -> float | None:
    """Close a segment whose encode was killed, and return where its video ends."""
    has_video, end = _probe_written_end(path)
    if end or not has_video:
        return end
    count, end = _scan_complete_video(path)
    if not count or not end:
        return None
    closed_path = path.with_name(f'output.closing{path.suffix}')
    command = [
        'ffmpeg', '-nostdin', '-y', '-v', 'error',
        '-i', str(path),
        '-map', '0:v', '-map', '0:a?', '-map', '0:s?', '-map', '0:t?',
        '-c', 'copy',
        # Drops the incomplete tail. -frames:v would also cut subtitles that
        # FFmpeg has not matched up with the video yet.
        '-bsf:v', f'noise=drop=gte(n\\,{count})',
        str(closed_path),
    ]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, check=False, timeout=_FFMPEG_CONCAT_TIMEOUT_SECS,
        )
        if result.returncode != 0:
            raise ProbeFailed(f'could not close {path}: {result.stderr[-500:]}')
        closed_end = _probe_written_end(closed_path)[1]
        if not closed_end or abs(closed_end - end) > _NEGLIGIBLE_REMAINDER_SECS:
            raise ProbeFailed(f'closing {path} gave {closed_end}s of video instead of {end}s')
        os.replace(closed_path, path)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ProbeFailed(f'could not close {path}: {exc}') from exc
    finally:
        closed_path.unlink(missing_ok=True)
    return closed_end


def _parse_seconds(value: str | None) -> float | None:
    """Parse '12.5' or '00:00:12.500000000'."""
    try:
        seconds = 0.0
        for part in str(value).split(':'):
            seconds = seconds * 60 + float(part)
        return seconds
    except ValueError:
        return None


def _probe_media_duration(path: str | Path) -> float | None:
    command = [
        'ffprobe', '-v', 'error',
        '-select_streams', 'v:0',
        '-show_entries', 'format=duration',
        '-of', 'default=noprint_wrappers=1:nokey=1',
        str(path),
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=_FFPROBE_TIMEOUT_SECS)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    values = result.stdout.strip().splitlines()
    if not values:
        return None
    try:
        return float(values[-1].strip())
    except ValueError:
        return None


def recover_resume_position(workspace: Path, job_id: int | None = None) -> float | None:
    """Return the furthest safe resume point for a workspace.

    When a resumed encode is interrupted again, the workspace can contain both the
    original ``output.partial.*`` and a newer ``output.resume.*`` segment. Merge
    them back into ``output.partial.*`` so future retries/restarts keep the most
    recent progress instead of falling back to the first interruption point.

    Returns None when nothing usable is saved. Raises ProbeFailed when that could
    not be found out; the files are left as they are.
    """
    if not workspace.exists():
        return None
    with workspace_lock(workspace, _WORKSPACE_LOCK_WAIT_SECS) as acquired:
        if not acquired:
            raise ProbeFailed(f'{workspace} is in use')

        # A resume segment without a partial is of no use: it does not start at 0.
        partial_path = _find_partial(workspace)
        end = _finalise_segment(partial_path) if partial_path is not None else None
        resume_path = next(workspace.glob('output.resume.*'), None)
        if not end or resume_path is None:
            return end

        # Only a segment that continues the partial may be merged. One left behind
        # by a crash right after a merge starts before the partial's new end.
        start = _read_encode_state(workspace).get('resume_start')
        if start is None or abs(start - end) > 0.001 or not _finalise_segment(resume_path):
            return end

        merged_partial_path = workspace / f'output.partial.recovered{partial_path.suffix}'
        try:
            if _concat_partial_and_resume(workspace, partial_path, resume_path, merged_partial_path, job_id):
                os.replace(merged_partial_path, partial_path)
                resume_path.unlink(missing_ok=True)
        except OSError as exc:
            logger.error('[job %s] Failed to promote recovered partial: %s', job_id, exc)
        finally:
            merged_partial_path.unlink(missing_ok=True)
            (workspace / 'concat_list.txt').unlink(missing_ok=True)
        return _probe_encoded_end(partial_path)


def saved_resume_position(workspace: Path) -> float | None:
    """Return a resume position for the job row, or None when nothing is saved.

    Keeps the job resumable when its files cannot be examined right now.
    """
    try:
        return recover_resume_position(workspace)
    except ProbeFailed as exc:
        logger.warning('Could not measure the saved progress in %s; keeping it: %s', workspace, exc)
        return UNMEASURED_RESUME_POSITION


def _read_encode_state(workspace: Path) -> dict[str, Any]:
    """Return what is recorded about the segments in a workspace ({} when nothing is)."""
    try:
        state = json.loads((workspace / 'encode_state.json').read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ProbeFailed(f'could not read the encode state in {workspace}: {exc}') from exc
    except ValueError:
        return {}
    return state if isinstance(state, dict) else {}


def _write_encode_state(workspace: Path, state: dict[str, Any]) -> None:
    path = workspace / 'encode_state.json'
    temp_path = workspace / 'encode_state.json.tmp'
    try:
        temp_path.write_text(json.dumps(state), encoding='utf-8')
        os.replace(temp_path, path)
    except OSError as exc:
        # Without a record the next interruption starts over instead of resuming.
        logger.warning('Could not record the encode state in %s: %s', workspace, exc)
        path.unlink(missing_ok=True)


def _encode_params(
    input_path: str, partial_output_path: Path, profile: dict[str, Any], selection: EncoderSelection,
) -> dict[str, Any]:
    """Describe everything that must be equal in two segments for them to be joined.

    Taken from the command itself, because the preset and quality end up in the
    stream headers too. How the source is decoded does not matter.
    """
    command = _build_command_with_selection(input_path, str(partial_output_path), profile, selection)
    target_height = int(profile.get('target_resolution', 1080) or 1080)
    source_width, source_height = _probe_width(input_path), _probe_height(input_path)
    scale = None
    if _should_scale_to_target_box(source_width, source_height, target_height):
        scale = _scale_filter_for_target_box(source_width, source_height, target_height, 'scale', '-2')
    try:
        source_stat = os.stat(input_path)
        source = [source_stat.st_size, int(source_stat.st_mtime)]
    except OSError:
        source = None
    return {
        'streams': command[command.index('-map'):command.index('-progress')],
        'scale': scale,
        'tone_map': bool(profile.get('source_is_hdr')) and bool(profile.get('tone_map_hdr')),
        'container': partial_output_path.suffix,
        'source': source,
    }


def _record_new_encode(
    input_path: str, partial_output_path: Path, profile: dict[str, Any], selection: EncoderSelection,
) -> None:
    """Record what is about to produce a partial that starts at 0."""
    _write_encode_state(partial_output_path.parent, {
        'params': _encode_params(input_path, partial_output_path, profile, selection),
        'selection': asdict(selection),
        'profile_codec': str(profile.get('codec', 'h264')).lower(),
        'preferred_encoder': str(profile.get('preferred_video_encoder') or 'auto').lower(),
    })


def _record_resume_start(workspace: Path, start: float) -> None:
    _write_encode_state(workspace, {**_read_encode_state(workspace), 'resume_start': start})


def _selection_matching_partial(
    input_path: str, partial_output_path: Path, profile: dict[str, Any], selection: EncoderSelection,
) -> EncoderSelection | None:
    """Return the encoder that can continue the saved partial, or None if it must be redone.

    The encoder that wrote the partial is preferred over the normal choice: it may
    have been a fallback, and the profile still allows it.
    """
    state = _read_encode_state(partial_output_path.parent)
    if not state.get('params'):
        return None
    candidates = [selection]
    try:
        saved = EncoderSelection(**state['selection'])
    except (KeyError, TypeError):
        return None
    codec = str(profile.get('codec', 'h264')).lower()
    preferred = str(profile.get('preferred_video_encoder') or 'auto').lower()
    if codec in {state.get('profile_codec'), saved.codec} and preferred in {
        state.get('preferred_encoder'), saved.encoder,
    }:
        candidates.insert(0, saved)
    # Twice, because the comparison probes the source and one failed probe must
    # not cost the saved progress.
    for candidate in candidates * 2:
        if _encode_params(input_path, partial_output_path, profile, candidate) == state['params']:
            return candidate
    return None


def _prepare_fallback(
    can_resume: bool,
    job_id: int | None,
    input_path: str,
    partial_output_path: Path,
    profile: dict[str, Any],
    selection: EncoderSelection,
) -> bool:
    """Set the workspace up for another encoder; return whether it can still resume.

    Segments from different encoders cannot be joined, so a fallback that changes
    the output starts from the beginning.
    """
    workspace_path = partial_output_path.parent
    if can_resume:
        if _encode_params(input_path, partial_output_path, profile, selection) == _read_encode_state(
            workspace_path).get('params'):
            return True
        logger.warning(
            '[job %s] The saved part cannot be continued with encoder %r; encoding from the beginning',
            job_id, selection.encoder,
        )
        _set_resume_offset(job_id, 0.0)
    try:
        _ensure_clean_workspace(workspace_path)
    except OSError:
        pass
    _record_new_encode(input_path, partial_output_path, profile, selection)
    return False


def _set_resume_offset(job_id: int | None, offset: float) -> None:
    if job_id is None:
        return
    with _ACTIVE_FFMPEG_LOCK:
        if job_id in _ACTIVE_RUNS:
            _ACTIVE_RUNS[job_id].resume_offset = offset


def _is_fully_encoded(input_path: str, duration: float | None, encoded_end: float) -> bool:
    """Tell whether a saved partial already covers the whole source."""
    if duration and encoded_end >= duration - _NEGLIGIBLE_REMAINDER_SECS:
        return True
    # Audio or subtitles can outlast the video, so the end of the video counts too.
    try:
        video_end = _probe_written_end(Path(input_path))[1]
    except ProbeFailed:
        return False
    return video_end is not None and abs(encoded_end - video_end) <= _NEGLIGIBLE_REMAINDER_SECS


def _run_ffprobe_stream_json(input_path: str) -> dict[str, Any] | None:
    command = [
        'ffprobe',
        '-v',
        'error',
        '-select_streams',
        'v:0',
        '-show_entries',
        'stream=color_transfer,color_primaries,color_space,color_range,pix_fmt,bits_per_raw_sample,profile,side_data_list',
        '-of',
        'json',
        input_path,
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=_FFPROBE_TIMEOUT_SECS)
    except (OSError, subprocess.TimeoutExpired):
        return None

    if result.returncode != 0:
        return None

    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None

    if not isinstance(payload, dict):
        return None
    return payload


def _probe_first_frame_hdr_format(input_path: str) -> str | None:
    """Probe the first video frame for DV or HDR10+ side data.

    DV Profile 8 in MKV containers embeds the Dolby Vision RPU inside the HEVC
    bitstream rather than as a container-level side-data record.  As a result,
    ffprobe's stream-level side_data_list never sees a DOVI Configuration Record
    for these files, and stream-level detection returns 'hdr10' instead of
    'dolby_vision' or 'hdr10plus'.  Frame-level side data (emitted once the
    demuxer has read at least one packet) exposes the RPU/SMPTE 2094-40 records
    that the stream-level probe misses.

    This function reads only the first video frame (-read_intervals "%+#1") so the
    overhead is minimal — typically a single packet read.

    Returns 'dolby_vision', 'hdr10plus', or None (inconclusive; caller keeps its
    own detection result).
    """
    command = [
        'ffprobe',
        '-v', 'error',
        '-select_streams', 'v:0',
        '-read_intervals', '%+#1',
        '-show_frames',
        '-of', 'json',
        input_path,
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None

    if result.returncode != 0:
        return None

    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None

    if not isinstance(payload, dict):
        return None

    _dv_frame_markers = {'dovi', 'dolby vision', 'dovi metadata', 'dovi configuration'}
    has_dv = False
    has_hdr10plus = False

    for frame in payload.get('frames', []):
        if not isinstance(frame, dict):
            continue
        for side_data in frame.get('side_data_list', []):
            if not isinstance(side_data, dict):
                continue
            sdt = str(side_data.get('side_data_type', '')).lower()
            if any(m in sdt for m in _dv_frame_markers):
                has_dv = True
            if 'smpte2094-40' in sdt or 'hdr10plus' in sdt or 'hdr10+' in sdt:
                has_hdr10plus = True

    if has_dv:
        return 'dolby_vision'
    if has_hdr10plus:
        return 'hdr10plus'
    return None


def is_hdr_video(input_path: str) -> bool:
    # Plex surfaces HDR flags from stream metadata (transfer/primaries/colorspace and Dolby Vision side-data).
    hdr_transfer_markers = {'smpte2084', 'arib-std-b67'}
    hdr_space_markers = {'bt2020nc', 'bt2020c', 'bt2020ncl', 'bt2020cl'}
    hdr_primaries_markers = {'bt2020'}
    dolby_vision_markers = {'dovi configuration record', 'dolby vision rpu metadata', 'dolby vision'}

    payload = _run_ffprobe_stream_json(input_path)
    if payload:
        streams = payload.get('streams', [])
        if isinstance(streams, list) and streams:
            stream = streams[0] if isinstance(streams[0], dict) else {}
            transfer = str(stream.get('color_transfer', '')).strip().lower()
            primaries = str(stream.get('color_primaries', '')).strip().lower()
            color_space = str(stream.get('color_space', '')).strip().lower()
            profile = str(stream.get('profile', '')).strip().lower()
            pixel_format = str(stream.get('pix_fmt', '')).strip().lower()
            bit_depth_raw = str(stream.get('bits_per_raw_sample', '0') or '0').strip() or '0'
            try:
                bit_depth = int(bit_depth_raw)
            except ValueError:
                bit_depth = 0

            if transfer in hdr_transfer_markers:
                return True
            if primaries in hdr_primaries_markers and (transfer or color_space in hdr_space_markers or bit_depth >= 10):
                return True
            if color_space in hdr_space_markers and (transfer in hdr_transfer_markers or bit_depth >= 10):
                return True
            if 'dvhe' in profile or 'dvh1' in profile:
                return True
            if 'yuv420p10' in pixel_format and primaries in hdr_primaries_markers and transfer in hdr_transfer_markers:
                return True

            side_data_list = stream.get('side_data_list', [])
            if isinstance(side_data_list, list):
                for side_data in side_data_list:
                    if not isinstance(side_data, dict):
                        continue
                    side_data_type = str(side_data.get('side_data_type', '')).lower()
                    if side_data_type in {'mastering display metadata', 'content light level metadata'}:
                        return True
                    if side_data_type in dolby_vision_markers:
                        return True

    transfer = _run_ffprobe_value(input_path, 'stream=color_transfer')
    primaries = _run_ffprobe_value(input_path, 'stream=color_primaries')
    color_space = _run_ffprobe_value(input_path, 'stream=color_space')

    normalized_transfer = (transfer or '').strip().lower()
    normalized_primaries = (primaries or '').strip().lower()
    normalized_color_space = (color_space or '').strip().lower()

    return (
        normalized_transfer in hdr_transfer_markers
        or normalized_primaries in hdr_primaries_markers
        or normalized_color_space in hdr_space_markers
    )


def _detect_hdr_format(input_path: str) -> str | None:
    """Return the specific HDR format of the primary video stream.

    Returns one of: 'dolby_vision', 'hdr10plus', 'hdr10', 'hlg', or None (SDR).

    Detection priority (highest first):
      1. Dolby Vision — dvhe/dvh1 codec profile, or DOVI side-data record.
      2. HDR10+       — SMPTE 2094-40 dynamic metadata side-data.
      3. HLG          — arib-std-b67 transfer function.
      4. HDR10        — smpte2084 (PQ) transfer function without DV/HDR10+.
    """
    _dv_markers = {'dovi configuration record', 'dolby vision rpu metadata', 'dolby vision'}

    payload = _run_ffprobe_stream_json(input_path)
    if payload:
        streams = payload.get('streams', [])
        if isinstance(streams, list) and streams:
            stream = streams[0] if isinstance(streams[0], dict) else {}
            transfer = str(stream.get('color_transfer', '')).strip().lower()
            profile = str(stream.get('profile', '')).strip().lower()

            # 1. Dolby Vision — codec profile is the fastest indicator.
            if 'dvhe' in profile or 'dvh1' in profile:
                return 'dolby_vision'

            has_dv = False
            has_hdr10plus = False
            side_data_list = stream.get('side_data_list', [])
            if isinstance(side_data_list, list):
                for side_data in side_data_list:
                    if not isinstance(side_data, dict):
                        continue
                    sdt = str(side_data.get('side_data_type', '')).lower()
                    if sdt in _dv_markers:
                        has_dv = True
                    # HDR10+ uses SMPTE ST 2094-40; ffprobe reports the full
                    # string which may vary slightly across versions.
                    if 'smpte2094-40' in sdt or 'hdr10plus' in sdt or 'hdr10+' in sdt:
                        has_hdr10plus = True

            if has_dv:
                return 'dolby_vision'
            if has_hdr10plus:
                return 'hdr10plus'

            # 3. HLG
            if transfer == 'arib-std-b67':
                return 'hlg'
            # 4. HDR10 (PQ) — but DV Profile 8 in MKV also uses smpte2084 transfer
            # without exposing a DOVI Configuration Record at the stream level.  The
            # DV RPU (and HDR10+ SMPTE 2094-40 records) only appear as frame-level
            # side data once the demuxer reads a packet.  Do a secondary frame probe
            # before concluding this is plain HDR10.
            if transfer == 'smpte2084':
                frame_fmt = _probe_first_frame_hdr_format(input_path)
                return frame_fmt if frame_fmt else 'hdr10'

    # Scalar fallback for minimal ffprobe output.
    transfer = (_run_ffprobe_value(input_path, 'stream=color_transfer') or '').strip().lower()
    if transfer == 'arib-std-b67':
        return 'hlg'
    if transfer == 'smpte2084':
        frame_fmt = _probe_first_frame_hdr_format(input_path)
        return frame_fmt if frame_fmt else 'hdr10'

    return None


def _profile_from_settings(settings: Any) -> dict[str, Any]:
    profile_snapshot_json = getattr(settings, 'profile_snapshot_json', None)
    if profile_snapshot_json:
        try:
            parsed = json.loads(profile_snapshot_json)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

    return {
        'codec': 'h264',
        'bitrate_mode': 'cbr',
        'speed_preset': 'medium',
        'audio_mode': 'copy',
        'container': 'mkv',
        'target_resolution': int(getattr(settings, 'target_resolution', 1080) or 1080),
        'bitrate_mbps': int(getattr(settings, 'bitrate_mbps', 8) or 8),
        'crf': 23,
        'qsv_device': os.getenv('QSV_DEVICE', '/dev/dri/renderD128'),
    }


def _build_resume_command(
    input_path: str,
    resume_position_seconds: float,
    output_path: str,
    profile: dict[str, Any],
    selection: 'EncoderSelection',
) -> list[str]:
    """Build an FFmpeg command that seeks into the input and encodes the remaining portion."""
    seek_args = ['-ss', str(resume_position_seconds)]

    bitrate_mode = str(profile.get('bitrate_mode', 'cbr')).lower()
    speed_preset = str(profile.get('speed_preset', 'medium')).lower()
    audio_mode = str(profile.get('audio_mode', 'copy')).lower()
    target_height = int(profile.get('target_resolution', 1080) or 1080)
    bitrate_mbps = int(profile.get('bitrate_mbps', 8) or 8)
    crf = int(profile.get('crf', 23) or 23)

    source_height = _probe_height(input_path)
    source_width = _probe_width(input_path)
    should_scale = _should_scale_to_target_box(source_width, source_height, target_height)
    vaapi_scale_filter = _scale_filter_for_target_box(source_width, source_height, target_height, 'scale_vaapi', '-2')
    qsv_scale_filter = _scale_filter_for_target_box(source_width, source_height, target_height, 'scale_qsv', '-1')
    sw_scale_filter = _scale_filter_for_target_box(source_width, source_height, target_height, 'scale', '-2')

    video_preset_args: list[str] = []
    if selection.encoder in {'h264_qsv', 'hevc_qsv', 'av1_qsv'}:
        video_preset_args = ['-preset', _qsv_preset(speed_preset)]
    elif selection.encoder in {'h264_vaapi', 'hevc_vaapi', 'av1_vaapi'}:
        video_preset_args = ['-compression_level', _vaapi_compression_level(speed_preset)]
    elif selection.encoder == 'libsvtav1':
        video_preset_args = ['-preset', _svt_av1_preset(speed_preset)]
    else:
        video_preset_args = ['-preset', _software_preset(speed_preset)]

    hw_device = str(profile.get('qsv_device') or '/dev/dri/renderD128').strip()
    apply_tonemap = bool(profile.get('source_is_hdr')) and bool(profile.get('tone_map_hdr'))

    if selection.use_vaapi and selection.hw_decode:
        # Both SDR and HDR hardware paths use VAAPI hardware decode.
        # tonemap_vaapi (VEBOX) and scale_vaapi operate on VAAPI surfaces produced here.
        command = [
            'ffmpeg',
            '-hwaccel', 'vaapi',
            '-hwaccel_device', hw_device,
            '-hwaccel_output_format', 'vaapi',
        ] + seek_args + ['-i', input_path]
    elif selection.use_vaapi:
        command = ['ffmpeg', '-vaapi_device', hw_device] + seek_args + ['-i', input_path]
    elif selection.use_qsv:
        # All QSV paths use SW decode via the VAAPI→QSV bridge (same as SDR).
        # vpp_qsv handles GPU tone mapping without VAAPI hw decode.
        command = [
            'ffmpeg',
            '-init_hw_device', f'vaapi=va:{hw_device}',
            '-init_hw_device', 'qsv=qs@va',
            '-filter_hw_device', 'qs',
        ] + seek_args + ['-i', input_path]
    else:
        command = ['ffmpeg'] + seek_args + ['-i', input_path]

    if selection.use_vaapi and selection.hw_decode and not apply_tonemap:
        filters = [vaapi_scale_filter] if should_scale else []
        if filters:
            command.extend(['-vf', ','.join(filters)])
    elif selection.use_vaapi and selection.hw_decode and apply_tonemap:
        hdr_format = profile.get('source_hdr_format')
        if hdr_format in ('dolby_vision', 'hdr10plus'):
            # DV/HDR10+: keep VAAPI HW decode, download to CPU for zscale tone mapping.
            # libplacebo (Vulkan) is intentionally avoided — Vulkan shaders and VAAPI
            # VDEnc competing for the same GPU causes significant slowdowns.
            filters = ['hwdownload,format=p010le'] + list(_HDR_TONEMAP_FILTERS) + ['format=nv12', 'hwupload']
        else:
            # HDR10/HLG: static metadata — VEBOX handles it reliably.
            filters = [_VAAPI_TONEMAP_FILTER]
        if should_scale:
            filters.append(vaapi_scale_filter)
        command.extend(['-vf', ','.join(filters)])
    elif selection.use_vaapi:
        filters = []
        if apply_tonemap:
            filters.extend(_HDR_TONEMAP_FILTERS)
        filters.extend(['format=nv12', 'hwupload'])
        if should_scale:
            filters.append(vaapi_scale_filter)
        command.extend(['-vf', ','.join(filters)])
    elif selection.use_qsv and apply_tonemap and not selection.force_sw_tonemap:
        # QSV GPU tone mapping via Intel VPP.  SW decode keeps native 10-bit HDR
        # frames; hwupload pushes them into QSV surfaces; vpp_qsv=tonemap=1 converts
        # to SDR fully on-GPU without involving VEBOX / tonemap_vaapi.
        filters = ['hwupload=extra_hw_frames=64', _VPP_QSV_TONEMAP_FILTER]
        if should_scale:
            filters.append(qsv_scale_filter)
        command.extend(['-vf', ','.join(filters)])
    elif selection.use_qsv and apply_tonemap:
        # CPU tone-map fallback (vpp_qsv unsupported on this host).
        filters = list(_HDR_TONEMAP_FILTERS)
        filters.extend(['format=nv12', 'hwupload=extra_hw_frames=64'])
        if should_scale:
            filters.append(qsv_scale_filter)
        command.extend(['-vf', ','.join(filters)])
    elif selection.use_qsv:
        # SDR path: software decode → format=nv12 → hwupload → scale_qsv → QSV encode.
        filters = ['format=nv12', 'hwupload=extra_hw_frames=64']
        if should_scale:
            filters.append(qsv_scale_filter)
        command.extend(['-vf', ','.join(filters)])
    else:
        filters = []
        if apply_tonemap:
            filters.extend(_HDR_TONEMAP_FILTERS)
        if should_scale:
            filters.append(sw_scale_filter)
        if filters:
            command.extend(['-vf', ','.join(filters)])

    command.extend(_stream_map_args(input_path, output_path, profile))
    command.extend(['-c:v', selection.encoder])
    command.extend(video_preset_args)
    command.extend(_video_rate_args(selection.encoder, bitrate_mode, bitrate_mbps, crf, target_height))
    command.extend(_audio_args(audio_mode))
    # Seeking starts at the keyframe before the cut. Encoded tracks are trimmed to
    # the exact position, but copied ones would repeat everything since then.
    command.extend(['-copypriorss', '0'])
    command.extend(['-progress', 'pipe:1', '-nostats', output_path])
    # Never prompt: fallbacks can re-run into an existing workspace file, and
    # FFmpeg would otherwise wait on stdin or refuse ("Not overwriting").
    command[1:1] = ['-nostdin', '-y']
    return command


def _disposition_args(path: Path) -> list[str]:
    """Return -disposition options that repeat the track flags (default, forced...) of a file.

    The concat demuxer does not carry them over.
    """
    command = [
        'ffprobe', '-v', 'error',
        '-show_entries', 'stream=codec_type:stream_disposition',
        '-of', 'json',
        str(path),
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=_FFPROBE_TIMEOUT_SECS)
        streams = json.loads(result.stdout)['streams'] if result.returncode == 0 else []
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return []
    args: list[str] = []
    counts: dict[str, int] = {}
    for stream in streams:
        kind = {'video': 'v', 'audio': 'a', 'subtitle': 's'}.get(stream.get('codec_type'))
        if kind is None:
            continue
        ordinal = counts.get(kind, 0)
        counts[kind] = ordinal + 1
        flags = [name for name, is_set in (stream.get('disposition') or {}).items() if is_set]
        args.extend([f'-disposition:{kind}:{ordinal}', '+'.join(flags) or '0'])
    return args


def _stream_layout(path: Path) -> list[tuple]:
    """Return the properties that must be equal in two files for a stream-copy join."""
    output = _run_probe([
        'ffprobe', '-v', 'error',
        '-show_entries', 'stream=codec_type,codec_name,width,height,pix_fmt,sample_rate,channels',
        '-of', 'json',
        str(path),
    ], _FFPROBE_TIMEOUT_SECS)
    return [
        tuple(stream.get(key) for key in (
            'codec_type', 'codec_name', 'width', 'height', 'pix_fmt', 'sample_rate', 'channels'))
        for stream in (json.loads(output)['streams'] if output else [])
        if stream.get('codec_type') in {'video', 'audio', 'subtitle'}
    ]


def _concat_partial_and_resume(
    workspace_path: Path,
    partial_path: Path,
    resume_path: Path,
    combined_path: Path,
    job_id: int | None,
) -> bool:
    """Concatenate partial and resume segments into a single output file using stream copy."""
    concat_list_path = workspace_path / 'concat_list.txt'
    job_tag = f'job {job_id}' if job_id is not None else 'adhoc'
    partial_end = _probe_encoded_end(partial_path)
    resume_length = _probe_encoded_end(resume_path)
    if not partial_end or not resume_length:
        logger.error('[%s] Cannot join segments: one of them holds no video', job_tag)
        return False
    if _stream_layout(partial_path) != _stream_layout(resume_path):
        logger.error('[%s] Cannot join segments: their streams differ', job_tag)
        return False
    # The second segment was encoded from exactly this position. Unless told, the
    # demuxer would place it after the duration in the first one's header, which
    # also covers a subtitle that outlasts the video.
    outpoint = f'outpoint {partial_end}\n'
    try:
        concat_list_path.write_text(
            f"file '{partial_path}'\n{outpoint}file '{resume_path}'\n"
        )
    except OSError as exc:
        logger.error('[job %s] Failed to write concat list: %s', job_id, exc)
        return False

    concat_cmd = [
        # Without -xerror FFmpeg reports success even if the second file is unusable.
        'ffmpeg', '-nostdin', '-y', '-xerror',
        '-f', 'concat',
        '-safe', '0',
        '-i', str(concat_list_path),
        # The concat demuxer drops the title, chapters and track flags; take them
        # from the first segment, which was written with the full chapter list.
        '-i', str(partial_path),
        # Without explicit maps FFmpeg keeps one stream per type. Data streams are
        # left out: MP4 exposes its chapter track as one and refuses to mux it.
        '-map', '0:v', '-map', '0:a?', '-map', '0:s?', '-map', '0:t?',
        '-map_metadata', '1',
        '-map_chapters', '1',
        '-c', 'copy',
        *_disposition_args(partial_path),
        str(combined_path),
    ]
    logger.info('[%s] Concatenating partial and resume segments', job_tag)
    try:
        result = subprocess.run(
            concat_cmd, capture_output=True, text=True, check=False, timeout=_FFMPEG_CONCAT_TIMEOUT_SECS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.error('[%s] Failed to run FFmpeg concat: %s', job_tag, exc)
        return False

    if result.returncode != 0:
        logger.error('[%s] FFmpeg concat failed (rc=%s):\n%s', job_tag, result.returncode, result.stderr[-2000:])
        return False

    joined_end = _probe_encoded_end(combined_path) or 0.0
    if abs(joined_end - (partial_end + resume_length)) > _NEGLIGIBLE_REMAINDER_SECS:
        logger.error(
            '[%s] Joined segments end at %.1fs instead of %.1fs', job_tag, joined_end, partial_end + resume_length,
        )
        return False

    logger.info('[%s] Concat succeeded: %r', job_tag, str(combined_path))
    return True


def _handle_vaapi_buffer_retry(
    return_code: int,
    was_cancelled: bool,
    output_lines: list[str],
    processed_seconds: float,
    current_fps: float | None,
    job_tag: str,
    job_id: int | None,
    should_cancel: Callable[[], bool] | None,
    workspace_path: Path,
    input_path: str,
    profile: dict[str, Any],
    selection: EncoderSelection,
    duration: float | None,
    progress_callback: Callable[[dict[str, float | int | None]], None] | None,
    ffmpeg_command: list[str],
    can_resume: bool = False,
    resume_segment_path: Path | None = None,
    resume_partial_path: Path | None = None,
    resume_offset_seconds: float = 0.0,
) -> tuple[int, bool, list[str], bool, Path | None, float, float | None, Path | None, float]:
    """Handle VAAPI buffer exhaustion by waiting and retrying the encode.

    The incoming resume state is returned unchanged unless a retry from the
    workspace partial succeeds; then the returned partial path and offset
    describe the segments the caller must concatenate.
    """

    for _wait_secs in _VAAPI_BUFFER_RETRY_WAITS:
        if return_code == 0 or was_cancelled:
            break
        if not _has_vaapi_buffer_error(output_lines):
            break

        logger.warning(
            '[%s] VAAPI encoder buffer exhausted (rc=%s); waiting %ds for GPU resources '
            'to free before retrying from partial',
            job_tag, return_code, _wait_secs,
        )
        _deadline = time.monotonic() + _wait_secs
        while time.monotonic() < _deadline:
            if should_cancel and should_cancel():
                was_cancelled = True
                break
            time.sleep(1)
        if was_cancelled:
            break

        for _stale in workspace_path.glob('output.resume.*'):
            _stale.unlink(missing_ok=True)
        _partial_dur = _probe_partial_duration(workspace_path)
        _partial_path = _find_partial(workspace_path)

        if _partial_dur and _partial_dur > 0 and _partial_path is not None:
            container = _container_from_profile(profile)
            _retry_seg = workspace_path / f'output.resume.{container}'
            _retry_cmd = _build_resume_command(
                input_path, _partial_dur, str(_retry_seg), profile, selection,
            )
            _record_resume_start(workspace_path, _partial_dur)
            _remaining = (duration - _partial_dur) if duration else None
            _retry_start_pct = int((_partial_dur / duration) * 100) if duration else 0
            _retry_span = 100 - _retry_start_pct
            _orig_cb = progress_callback

            def _retry_progress_cb(
                update: dict,
                _s: int = _retry_start_pct,
                _sp: int = _retry_span,
                _cb: Callable[[dict], None] | None = _orig_cb,
            ) -> None:
                if _cb:
                    pct = int(update.get('progress_percent') or 0)
                    update['progress_percent'] = min(99, _s + int(pct * _sp / 100))
                    _cb(update)
            logger.info(
                '[%s] VAAPI buffer retry: resuming encode from %.1fs',
                job_tag, _partial_dur,
            )
            return_code, processed_seconds, current_fps, was_cancelled, output_lines = _run_ffmpeg(
                job_id, _retry_cmd, _remaining, _retry_progress_cb, should_cancel,
                active_position_offset=_partial_dur,
            )
            if return_code == 0:
                can_resume = True
                resume_segment_path = _retry_seg
                resume_partial_path = _partial_path
                resume_offset_seconds = _partial_dur
        else:
            logger.info('[%s] VAAPI buffer retry: no partial found, retrying from scratch', job_tag)
            return_code, processed_seconds, current_fps, was_cancelled, output_lines = _run_ffmpeg(
                job_id, ffmpeg_command, duration, progress_callback, should_cancel,
            )

    return (
        return_code,
        was_cancelled,
        output_lines,
        can_resume,
        resume_segment_path,
        processed_seconds,
        current_fps,
        resume_partial_path,
        resume_offset_seconds,
    )


def _handle_qsv_to_vaapi_fallback(
    return_code: int,
    processed_seconds: float | None,
    current_fps: float | None,
    was_cancelled: bool,
    output_lines: list[str],
    selection: EncoderSelection,
    job_tag: str,
    can_resume: bool,
    workspace_path: Path,
    encoder_selected_callback: Callable[[str, bool], None] | None,
    input_path: str,
    resume_position_seconds: float,
    resume_segment_path: Path | None,
    profile: dict[str, Any],
    job_id: int | None,
    remaining_duration: float | None,
    resume_progress_callback: Callable[[dict[str, float | int | None]], None] | None,
    should_cancel: Callable[[], bool] | None,
    resume_offset_seconds: float,
    partial_output_path: Path,
    duration: float | None,
    progress_callback: Callable[[dict[str, float | int | None]], None] | None,
    metrics: OptimizationMetrics,
) -> tuple[int, float | None, float | None, bool, list[str], EncoderSelection, bool]:
    """Handle QSV to VAAPI fallback."""
    vaapi_encoder = _QSV_VAAPI_FALLBACK.get(selection.encoder)
    if vaapi_encoder and _encoder_available(vaapi_encoder) and not selection.is_explicit_preference:
        logger.warning(
            '[%s] QSV encoder %r failed (rc=%s); retrying with VAAPI encoder %r '
            '(same iGPU, no VPL runtime required)',
            job_tag, selection.encoder, return_code, vaapi_encoder,
        )
        vaapi_selection = EncoderSelection(
            codec=selection.codec, encoder=vaapi_encoder, use_qsv=False, use_vaapi=True,
            hw_decode=True,  # mirrors _select_encoder: all VAAPI encoders hw-decode via iHD
        )
        can_resume = _prepare_fallback(can_resume, job_id, input_path, partial_output_path, profile, vaapi_selection)
        if encoder_selected_callback:
            encoder_selected_callback(vaapi_encoder, True)
        if can_resume:
            ffmpeg_command = _build_resume_command(
                input_path, resume_position_seconds, str(resume_segment_path), profile, vaapi_selection,
            )
            return_code, processed_seconds, current_fps, was_cancelled, output_lines = _run_ffmpeg(
                job_id,
                ffmpeg_command,
                remaining_duration,
                resume_progress_callback,
                should_cancel,
                active_position_offset=resume_offset_seconds,
            )
        else:
            ffmpeg_command = _build_command_with_selection(
                input_path, str(partial_output_path), profile, vaapi_selection,
            )
            return_code, processed_seconds, current_fps, was_cancelled, output_lines = _run_ffmpeg(
                job_id,
                ffmpeg_command,
                duration,
                progress_callback,
                should_cancel,
            )
        selection = vaapi_selection
        metrics.used_fallback = True
        metrics.fallback_reason = 'qsv_failed_vaapi_fallback'
        return return_code, processed_seconds, current_fps, was_cancelled, output_lines, selection, can_resume
    return return_code, processed_seconds, current_fps, was_cancelled, output_lines, selection, can_resume


def _handle_vaapi_sw_decode_fallback(
    return_code: int,
    processed_seconds: float | None,
    current_fps: float | None,
    was_cancelled: bool,
    selection: EncoderSelection,
    output_lines: list[str],
    _vaapi_tonemap_failed: bool,
    job_tag: str,
    encoder_selected_callback: Callable[[str, bool], None] | None,
    can_resume: bool,
    workspace_path: Path,
    input_path: str,
    resume_position_seconds: float,
    resume_segment_path: Path | None,
    profile: dict[str, Any],
    job_id: int | None,
    remaining_duration: float | None,
    resume_progress_callback: Callable[[dict[str, float | int | None]], None] | None,
    should_cancel: Callable[[], bool] | None,
    resume_offset_seconds: float,
    partial_output_path: Path,
    duration: float | None,
    progress_callback: Callable[[dict[str, float | int | None]], None] | None,
    metrics: OptimizationMetrics,
) -> tuple[int, float | None, float | None, bool, list[str], EncoderSelection, bool]:
    """Handle VAAPI software decode fallback."""
    _needs_sw_decode_retry = (
        return_code is not None and return_code != 0 and not was_cancelled
        and (
            (selection.use_vaapi and selection.hw_decode and _has_qsv_error(output_lines))
            or _vaapi_tonemap_failed
        )
    )
    if _needs_sw_decode_retry:
        _vaapi_sw_encoder = (
            selection.encoder if selection.use_vaapi
            else _QSV_VAAPI_FALLBACK.get(selection.encoder)
        )
        if _vaapi_sw_encoder:
            sw_decode_selection = EncoderSelection(
                codec=selection.codec, encoder=_vaapi_sw_encoder, use_qsv=False, use_vaapi=True, hw_decode=False,
            )
            _sw_reason = (
                'Encode with hardware decode and tone mapping' if _vaapi_tonemap_failed
                else 'VAAPI hardware decode'
            )
            logger.warning(
                '[%s] %s %s; retrying with software decode + hwupload',
                job_tag, _sw_reason, _ffmpeg_failure_reason(job_id, return_code),
            )
            if encoder_selected_callback:
                encoder_selected_callback(_vaapi_sw_encoder, True)
            can_resume = _prepare_fallback(can_resume, job_id, input_path, partial_output_path, profile, sw_decode_selection)
            if can_resume:
                ffmpeg_command = _build_resume_command(
                    input_path, resume_position_seconds, str(resume_segment_path), profile, sw_decode_selection,
                )
                return_code, processed_seconds, current_fps, was_cancelled, output_lines = _run_ffmpeg(
                    job_id, ffmpeg_command, remaining_duration, resume_progress_callback, should_cancel,
                    active_position_offset=resume_offset_seconds,
                )
            else:
                ffmpeg_command = _build_command_with_selection(
                    input_path, str(partial_output_path), profile, sw_decode_selection,
                )
                return_code, processed_seconds, current_fps, was_cancelled, output_lines = _run_ffmpeg(
                    job_id, ffmpeg_command, duration, progress_callback, should_cancel,
                )
            selection = sw_decode_selection
            metrics.used_fallback = True
            metrics.fallback_reason = (
                'vaapi_tonemap_failed_swdecode_fallback' if _vaapi_tonemap_failed
                else 'vaapi_hwdecode_failed_swdecode_fallback'
            )
            return return_code, processed_seconds, current_fps, was_cancelled, output_lines, selection, can_resume
    return return_code, processed_seconds, current_fps, was_cancelled, output_lines, selection, can_resume


def optimize_video(
    input_path: str,
    settings,
    job_id: int | None = None,
    progress_callback: Callable[[dict[str, float | int | None]], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    encoder_selected_callback: Callable[[str, bool], None] | None = None,
    resume_position_seconds: float | None = None,
) -> OptimizationMetrics:
    run = ActiveRun(resume_offset=float(resume_position_seconds or 0.0))

    def stop_or_cancel_requested() -> bool:
        return run.stop_requested.is_set() or bool(should_cancel and should_cancel())

    if job_id is not None:
        with _ACTIVE_FFMPEG_LOCK:
            _ACTIVE_RUNS[job_id] = run
    try:
        with workspace_lock(_job_workspace_path(settings, job_id)):
            metrics = _run_optimization(
                input_path,
                settings,
                job_id,
                progress_callback,
                stop_or_cancel_requested,
                encoder_selected_callback,
                resume_position_seconds,
            )
    except ProbeFailed as exc:
        logger.error('[job %s] Could not examine the saved progress; keeping it: %s', job_id, exc)
        metrics = OptimizationMetrics(
            input_path=input_path,
            output_path='',
            status='failed',
            skipped_reason='progress_probe_failed',
            error_message='Could not read the saved progress. It was kept for the next attempt.',
        )
    finally:
        if job_id is not None:
            with _ACTIVE_FFMPEG_LOCK:
                if _ACTIVE_RUNS.get(job_id) is run:
                    del _ACTIVE_RUNS[job_id]

    if run.stop_requested.is_set():
        metrics.stop_requested = True
        if metrics.status == 'failed':
            metrics.status = 'cancelled'
            metrics.skipped_reason = None
            metrics.error_message = None
    return metrics


def _run_optimization(
    input_path: str,
    settings,
    job_id: int | None,
    progress_callback: Callable[[dict[str, float | int | None]], None] | None,
    should_cancel: Callable[[], bool],
    encoder_selected_callback: Callable[[str, bool], None] | None,
    resume_position_seconds: float | None,
) -> OptimizationMetrics:
    job_tag = f'job {job_id}' if job_id is not None else 'adhoc'
    profile = _profile_from_settings(settings)
    workspace_path = _job_workspace_path(settings, job_id)
    final_output_path, partial_output_path = _output_paths(input_path, profile, workspace_path)
    metrics = OptimizationMetrics(input_path=input_path, output_path=str(final_output_path), status='pending')

    logger.info(
        '[%s] Starting optimization: file=%r codec=%r encoder_pref=%r bitrate_mode=%r',
        job_tag, input_path,
        profile.get('codec', 'h264'),
        profile.get('preferred_video_encoder', 'auto'),
        profile.get('bitrate_mode', 'cbr'),
    )

    output_conflict_policy = str(profile.get('output_conflict_policy') or 'skip').lower()
    if final_output_path.exists():
        if _same_resolved_path(final_output_path, Path(input_path)):
            metrics.status = 'skipped'
            metrics.skipped_reason = 'output_matches_source'
            return metrics
        # 'overwrite' keeps the existing file until the new encode commits:
        # os.replace in _commit_output_file swaps it in atomically.
        if output_conflict_policy == 'rename':
            final_output_path = _resolve_conflict_target(final_output_path)
            metrics.output_path = str(final_output_path)
        elif output_conflict_policy != 'overwrite':
            metrics.status = 'skipped'
            metrics.skipped_reason = 'output_exists'
            return metrics

    height = _probe_height(input_path)
    metrics.height = height
    if height is None:
        metrics.status = 'failed'
        metrics.skipped_reason = 'ffprobe_failed'
        return metrics

    language_problem = audio_language_problem(input_path, profile)
    if language_problem:
        logger.warning('[%s] %s', job_tag, language_problem)
        metrics.status = 'failed'
        metrics.skipped_reason = 'audio_language_missing'
        metrics.error_message = language_problem
        return metrics

    tone_map_hdr = bool(profile.get('tone_map_hdr'))
    source_is_hdr = bool(profile.get('source_is_hdr'))
    if tone_map_hdr and 'source_is_hdr' not in profile:
        source_is_hdr = is_hdr_video(input_path)
        profile['source_is_hdr'] = source_is_hdr

    minimum_source_resolution = int(profile.get('minimum_source_resolution') or 0)
    target_resolution = int(profile.get('target_resolution') or 1080)
    # Judged by the whole frame: a 3840x1600 film is 2160p, and a 2560x1066 one
    # is larger than a 1080p target although it is not as tall.
    width = _probe_width(input_path)
    if minimum_source_resolution and not meets_minimum_resolution(width, height, minimum_source_resolution):
        metrics.status = 'skipped'
        metrics.skipped_reason = 'source_height_below_threshold'
        return metrics
    if not (tone_map_hdr and source_is_hdr) and not _should_scale_to_target_box(width, height, target_resolution):
        metrics.status = 'skipped'
        metrics.skipped_reason = 'source_height_below_target'
        return metrics

    # Check whether we can resume from a previously saved partial output.
    # A resume is valid when a resume position is given AND the partial file still exists.
    # The given position is only what the job last reported. Continue from what is
    # on disk instead, which also folds in the segment of an earlier interrupted
    # resume; seeking anywhere else leaves a hole in the joined output.
    if resume_position_seconds is not None and resume_position_seconds > 0:
        resume_position_seconds = recover_resume_position(workspace_path, job_id) or 0.0
    existing_partial = _find_partial(workspace_path)
    can_resume = (
        resume_position_seconds is not None
        and resume_position_seconds > 0
        and existing_partial is not None
        and existing_partial.exists()
    )

    if can_resume:
        logger.info(
            '[%s] Resuming from %.1fs — partial file exists at %r',
            job_tag, resume_position_seconds, str(existing_partial),
        )
        # Workspace already has the partial; no clean needed.
        # Re-create the directory if it vanished between the exists() check above
        # and now (e.g. cache volume remount, container restart).  Preserve the
        # partial file — it's what justifies can_resume=True in the first place.
        try:
            workspace_path.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    else:
        if resume_position_seconds is not None:
            logger.info(
                '[%s] Resume position %.1fs requested but no partial output found; encoding from scratch',
                job_tag, resume_position_seconds,
            )
            resume_position_seconds = None
        try:
            _ensure_clean_workspace(workspace_path)
        except OSError:
            metrics.status = 'failed'
            metrics.skipped_reason = 'workspace_prepare_failed'
            metrics.error_message = 'workspace_prepare_failed'
            return metrics

    duration = _probe_duration_seconds(input_path)
    metrics.duration_seconds = duration

    if 'source_is_hdr' not in profile:
        profile['source_is_hdr'] = is_hdr_video(input_path)
    if 'source_hdr_format' not in profile:
        profile['source_hdr_format'] = (
            _detect_hdr_format(input_path) if profile['source_is_hdr'] else None
        )
    if profile['source_is_hdr'] and bool(profile.get('tone_map_hdr')):
        logger.info(
            '[%s] HDR source detected (%s) — tone mapping to SDR will be applied',
            job_tag, profile['source_hdr_format'] or 'hdr',
        )
        if profile['source_hdr_format'] in ('dolby_vision', 'hdr10plus'):
            logger.info(
                '[%s] %s detected — using VAAPI hw-decode + CPU zscale for tone mapping '
                '(tonemap_vaapi/VEBOX unreliable for DV/HDR10+; skipping that path entirely)',
                job_tag, profile['source_hdr_format'],
            )
    elif profile['source_is_hdr']:
        logger.info(
            '[%s] HDR source detected (%s) — preserving HDR (tone mapping disabled)',
            job_tag, profile['source_hdr_format'] or 'hdr',
        )

    selection = _select_encoder(profile)

    if not selection and str(profile.get('codec', 'h264')).lower() == 'av1':
        logger.error('[%s] AV1 encoding requested but no AV1 encoder is available on this host', job_tag)
        metrics.status = 'failed'
        metrics.skipped_reason = 'optimization_failed'
        metrics.error_message = 'AV1 not supported on this host.'
        return metrics
    if not selection:
        profile_codec = str(profile.get('codec', 'h264')).lower()
        fallback_encoder = 'libx264' if profile_codec == 'h264' else 'libx265'
        logger.warning(
            '[%s] No preferred encoder available for codec %r; falling back to software encoder %r',
            job_tag, profile_codec, fallback_encoder,
        )
        selection = EncoderSelection(codec=profile_codec, encoder=fallback_encoder, use_qsv=False)
        metrics.used_fallback = True
        metrics.fallback_reason = f'no_{profile_codec}_hw_encoder'
    else:
        # For DV/HDR10+ content the intended tone-mapping path is always VAAPI
        # hw-decode + libplacebo (Vulkan) or CPU zscale — not vpp_qsv.  When the
        # selected encoder is QSV, swap it to the VAAPI equivalent now so we skip
        # the guaranteed-to-fail vpp_qsv attempt entirely.
        _hdr_fmt_early = profile.get('source_hdr_format')
        _apply_tonemap_early = bool(profile.get('source_is_hdr')) and bool(profile.get('tone_map_hdr'))
        if (
            selection.use_qsv and _apply_tonemap_early
            and _hdr_fmt_early in ('dolby_vision', 'hdr10plus')
            and not selection.is_explicit_preference
        ):
            _vaapi_enc_dv = _QSV_VAAPI_FALLBACK.get(selection.encoder)
            if _vaapi_enc_dv and _encoder_available(_vaapi_enc_dv):
                logger.info(
                    '[%s] %s + tone mapping: switching %r → %r upfront '
                    '(vpp_qsv unreliable for DV/HDR10+; using VAAPI hw-decode + CPU zscale instead)',
                    job_tag, _hdr_fmt_early, selection.encoder, _vaapi_enc_dv,
                )
                selection = EncoderSelection(
                    codec=selection.codec,
                    encoder=_vaapi_enc_dv,
                    use_qsv=False,
                    use_vaapi=True,
                    hw_decode=True,
                    is_explicit_preference=False,
                )
        logger.info('[%s] Encoder selected: %r (codec=%r, hwaccel=%s)', job_tag, selection.encoder, selection.codec, 'qsv' if selection.use_qsv else 'vaapi' if selection.use_vaapi else 'none')

    already_encoded = False
    if can_resume:
        matching_selection = _selection_matching_partial(input_path, partial_output_path, profile, selection)
        if matching_selection is None:
            logger.warning(
                '[%s] The saved part was encoded with other settings, by an older version or from another '
                'source file; encoding from the beginning', job_tag,
            )
            can_resume = False
            resume_position_seconds = None
            try:
                _ensure_clean_workspace(workspace_path)
            except OSError:
                metrics.status = 'failed'
                metrics.skipped_reason = 'workspace_prepare_failed'
                metrics.error_message = 'workspace_prepare_failed'
                return metrics
        else:
            if matching_selection.encoder != selection.encoder:
                logger.info('[%s] Continuing with encoder %r, which wrote the saved part', job_tag, matching_selection.encoder)
                metrics.used_fallback = True
                metrics.fallback_reason = 'resumed_with_saved_encoder'
            selection = matching_selection
            already_encoded = _is_fully_encoded(input_path, duration, resume_position_seconds)

    if encoder_selected_callback:
        encoder_selected_callback(selection.encoder, selection.use_qsv or selection.use_vaapi)

    resume_offset_seconds = float(resume_position_seconds or 0.0) if can_resume else 0.0
    _set_resume_offset(job_id, resume_offset_seconds)
    resume_progress_callback = None
    remaining_duration = None
    resume_segment_path = None

    if already_encoded:
        logger.info('[%s] The saved part covers the whole source; only checking and committing it', job_tag)
        return_code, processed_seconds, current_fps, output_lines = 0, resume_position_seconds, None, []
        was_cancelled = should_cancel()
        ffmpeg_command = []
        partial_output_path = existing_partial
        can_resume = False
    elif can_resume:
        # Encode only the remaining portion into a separate segment file.
        container = _container_from_profile(profile)
        resume_segment_path = workspace_path / f'output.resume.{container}'
        # recover_resume_position() has already merged a usable one into the partial.
        # One that is still here could not be merged; its stretch is encoded again
        # (the command also passes -y, but don't rely on overwriting stale data).
        for _stale in workspace_path.glob('output.resume.*'):
            _stale.unlink(missing_ok=True)
        _record_resume_start(workspace_path, resume_position_seconds)
        ffmpeg_command = _build_resume_command(
            input_path, resume_position_seconds, str(resume_segment_path), profile, selection,
        )
        # Wrap the progress callback to offset progress by the already-encoded portion.
        if progress_callback and duration and duration > 0:
            resume_start_pct = int((resume_position_seconds / duration) * 100)
            remaining_pct_span = 100 - resume_start_pct
            _orig_cb = progress_callback
            def resume_progress_callback_func(update: dict, _start=resume_start_pct, _span=remaining_pct_span, _cb=_orig_cb) -> None:  # type: ignore[misc]
                pct = int(update.get('progress_percent') or 0)
                update['progress_percent'] = min(99, _start + int(pct * _span / 100))
                _cb(update)
            resume_progress_callback = resume_progress_callback_func
        remaining_duration = (duration - resume_position_seconds) if duration else None
        return_code, processed_seconds, current_fps, was_cancelled, output_lines = _run_ffmpeg(
            job_id,
            ffmpeg_command,
            remaining_duration,
            resume_progress_callback,
            should_cancel,
            active_position_offset=resume_offset_seconds,
        )
    else:
        _record_new_encode(input_path, partial_output_path, profile, selection)
        ffmpeg_command = _build_command_with_selection(input_path, str(partial_output_path), profile, selection)
        return_code, processed_seconds, current_fps, was_cancelled, output_lines = _run_ffmpeg(
            job_id,
            ffmpeg_command,
            duration,
            progress_callback,
            should_cancel,
        )

    # VAAPI output-buffer exhaustion recovery.
    (
        return_code,
        was_cancelled,
        output_lines,
        can_resume,
        resume_segment_path,
        processed_seconds,
        current_fps,
        existing_partial,
        resume_offset_seconds,
    ) = _handle_vaapi_buffer_retry(
        return_code,
        was_cancelled,
        output_lines,
        processed_seconds,
        current_fps,
        job_tag,
        job_id,
        should_cancel,
        workspace_path,
        input_path,
        profile,
        selection,
        duration,
        progress_callback,
        ffmpeg_command,
        can_resume=can_resume,
        resume_segment_path=resume_segment_path,
        resume_partial_path=existing_partial,
        resume_offset_seconds=resume_offset_seconds,
    )

    # If the QSV+HDR vpp_qsv path failed (driver too old, unsupported content, etc.)
    # retry with the same QSV encoder but use CPU (zscale) tone mapping instead.
    # This is slower than vpp_qsv but still keeps QSV encoding; it is better than
    # dropping to VAAPI entirely when QSV encoding itself is healthy.
    # Skip this slow CPU path when a VAAPI encoder is available — VAAPI uses GPU
    # tone mapping (tonemap_vaapi) and will be faster; let the VAAPI fallback below
    # handle it instead.
    _apply_tonemap = bool(profile.get('source_is_hdr')) and bool(profile.get('tone_map_hdr'))
    _vaapi_fallback_available = bool(_QSV_VAAPI_FALLBACK.get(selection.encoder) and _encoder_available(_QSV_VAAPI_FALLBACK.get(selection.encoder, '')))
    if (
        return_code is not None and return_code != 0 and not was_cancelled
        and selection.use_qsv and _apply_tonemap and not selection.force_sw_tonemap
        and not _vaapi_fallback_available
    ):
        sw_tonemap_selection = EncoderSelection(
            codec=selection.codec,
            encoder=selection.encoder,
            use_qsv=True,
            use_vaapi=False,
            force_sw_tonemap=True,
            is_explicit_preference=selection.is_explicit_preference,
        )
        logger.warning(
            '[%s] QSV vpp_qsv tonemap failed (rc=%s); retrying with CPU tone mapping + %r encode',
            job_tag, return_code, selection.encoder,
        )
        can_resume = _prepare_fallback(can_resume, job_id, input_path, partial_output_path, profile, sw_tonemap_selection)
        if can_resume:
            ffmpeg_command = _build_resume_command(
                input_path, resume_position_seconds, str(resume_segment_path), profile, sw_tonemap_selection,
            )
            return_code, processed_seconds, current_fps, was_cancelled, output_lines = _run_ffmpeg(
                job_id, ffmpeg_command, remaining_duration, resume_progress_callback, should_cancel,
                active_position_offset=resume_offset_seconds,
            )
        else:
            ffmpeg_command = _build_command_with_selection(
                input_path, str(partial_output_path), profile, sw_tonemap_selection,
            )
            return_code, processed_seconds, current_fps, was_cancelled, output_lines = _run_ffmpeg(
                job_id, ffmpeg_command, duration, progress_callback, should_cancel,
            )
        selection = sw_tonemap_selection
        metrics.used_fallback = True
        metrics.fallback_reason = 'qsv_vpp_tonemap_failed_sw_tonemap'

    if return_code is not None and return_code != 0 and not was_cancelled and selection.use_qsv:
        (
            return_code,
            processed_seconds,
            current_fps,
            was_cancelled,
            output_lines,
            selection,
            can_resume,
        ) = _handle_qsv_to_vaapi_fallback(
            return_code,
            processed_seconds,
            current_fps,
            was_cancelled,
            output_lines,
            selection,
            job_tag,
            can_resume,
            workspace_path,
            encoder_selected_callback,
            input_path,
            resume_position_seconds,
            resume_segment_path,
            profile,
            job_id,
            remaining_duration,
            resume_progress_callback,
            should_cancel,
            resume_offset_seconds,
            partial_output_path,
            duration,
            progress_callback,
            metrics,
        )

    # If VAAPI hw-decode + tonemap_vaapi failed (unusual DV/HDR10+ bitstream, driver
    # limitation, etc.), try the QSV equivalent first.  vpp_qsv=tonemap=1 (Intel VPP)
    # handles DV/HDR10+ dynamic metadata more robustly than VEBOX on the same iGPU,
    # avoiding a fall-back to the slow CPU zscale chain wherever possible.
    _vaapi_tonemap_failed = False
    if (
        return_code is not None and return_code != 0 and not was_cancelled
        and selection.use_vaapi and selection.hw_decode and _apply_tonemap
    ):
        _vaapi_tonemap_failed = True
        qsv_tonemap_encoder = _VAAPI_QSV_FALLBACK.get(selection.encoder)
        # Guard against the circular retry: QSV-vpp fail → VAAPI-tonemap fail →
        # QSV-vpp again (same failure).  When the VAAPI selection was itself a
        # fallback from a QSV failure (fallback_reason == 'qsv_failed_vaapi_fallback'),
        # QSV VPP was already the original encoder and already failed; retrying it
        # achieves nothing.  Go straight to the sw-decode path instead.
        if metrics.fallback_reason == 'qsv_failed_vaapi_fallback':
            qsv_tonemap_encoder = None  # type: ignore[assignment]
        if qsv_tonemap_encoder and _encoder_available(qsv_tonemap_encoder) and not selection.is_explicit_preference:
            logger.warning(
                '[%s] %r with hardware decode and tone mapping %s; retrying with %r + vpp_qsv=tonemap=1 '
                '(Intel VPP — handles DV/HDR10+ dynamic metadata on the same iGPU)',
                job_tag, selection.encoder, _ffmpeg_failure_reason(job_id, return_code), qsv_tonemap_encoder,
            )
            qsv_tonemap_selection = EncoderSelection(
                codec=selection.codec, encoder=qsv_tonemap_encoder, use_qsv=True, use_vaapi=False,
            )
            can_resume = _prepare_fallback(can_resume, job_id, input_path, partial_output_path, profile, qsv_tonemap_selection)
            if encoder_selected_callback:
                encoder_selected_callback(qsv_tonemap_encoder, True)
            if can_resume:
                ffmpeg_command = _build_resume_command(
                    input_path, resume_position_seconds, str(resume_segment_path), profile, qsv_tonemap_selection,
                )
                return_code, processed_seconds, current_fps, was_cancelled, output_lines = _run_ffmpeg(
                    job_id, ffmpeg_command, remaining_duration, resume_progress_callback, should_cancel,
                    active_position_offset=resume_offset_seconds,
                )
            else:
                ffmpeg_command = _build_command_with_selection(
                    input_path, str(partial_output_path), profile, qsv_tonemap_selection,
                )
                return_code, processed_seconds, current_fps, was_cancelled, output_lines = _run_ffmpeg(
                    job_id, ffmpeg_command, duration, progress_callback, should_cancel,
                )
            selection = qsv_tonemap_selection
            metrics.used_fallback = True
            metrics.fallback_reason = 'vaapi_tonemap_failed_qsv_vpp_fallback'

    (
        return_code,
        processed_seconds,
        current_fps,
        was_cancelled,
        output_lines,
        selection,
        can_resume,
    ) = _handle_vaapi_sw_decode_fallback(
        return_code,
        processed_seconds,
        current_fps,
        was_cancelled,
        selection,
        output_lines,
        _vaapi_tonemap_failed,
        job_tag,
        encoder_selected_callback,
        can_resume,
        workspace_path,
        input_path,
        resume_position_seconds,
        resume_segment_path,
        profile,
        job_id,
        remaining_duration,
        resume_progress_callback,
        should_cancel,
        resume_offset_seconds,
        partial_output_path,
        duration,
        progress_callback,
        metrics,
    )

    if return_code is None and not was_cancelled:
        logger.error('[%s] FFmpeg could not be launched (binary missing or not executable)', job_tag)
        metrics.status = 'failed'
        metrics.skipped_reason = 'ffmpeg_unavailable'
        metrics.error_message = 'ffmpeg_unavailable'
        return metrics

    metrics.processed_seconds = processed_seconds + (resume_offset_seconds if can_resume else 0.0)
    metrics.fps = current_fps
    metrics.return_code = return_code
    metrics.encoder_used = selection.encoder
    metrics.codec_used = selection.codec
    metrics.hwaccel_used = selection.use_qsv or selection.use_vaapi

    if was_cancelled:
        metrics.status = 'cancelled'
    elif return_code == 0:
        if can_resume:
            # Concatenate the saved partial and the newly encoded resume segment.
            container = _container_from_profile(profile)
            combined_path = workspace_path / f'output.combined.{container}'
            concat_ok = _concat_partial_and_resume(
                workspace_path, existing_partial, resume_segment_path, combined_path, job_id,
            )
            if not concat_ok:
                metrics.status = 'failed'
                metrics.skipped_reason = 'concat_failed'
                metrics.error_message = 'concat_failed'
                if not _probe_encoded_end(resume_segment_path):
                    # FFmpeg found nothing to encode from here although the source
                    # is longer. Resuming again would end the same way.
                    shutil.rmtree(workspace_path, ignore_errors=True)
            else:
                size_ok, size_error = _encoded_output_passes_size_floor(combined_path, duration, profile)
                duration_ok, duration_error = (
                    _encoded_output_duration_ok(combined_path, duration) if size_ok else (True, None)
                )
                committed = (
                    size_ok and duration_ok and not should_cancel()
                    and _commit_output_file(combined_path, final_output_path, job_id, should_cancel)
                )
                if committed:
                    logger.info('[%s] Resume encode complete; output committed to %r', job_tag, str(final_output_path))
                    metrics.status = 'complete'
                    shutil.rmtree(workspace_path, ignore_errors=True)
                elif should_cancel():
                    # Stopped before the commit: the segments stay for the next run.
                    metrics.status = 'cancelled'
                elif not size_ok:
                    logger.error('[%s] Refusing implausibly small encoded output: %s', job_tag, size_error)
                    metrics.status = 'failed'
                    metrics.skipped_reason = 'output_bitrate_too_low'
                    metrics.error_message = size_error
                elif not duration_ok:
                    logger.error('[%s] Refusing encoded output with wrong duration: %s', job_tag, duration_error)
                    metrics.status = 'failed'
                    metrics.skipped_reason = 'output_duration_mismatch'
                    metrics.error_message = duration_error
                else:
                    logger.error('[%s] Failed to commit concat output %r -> %r', job_tag, str(combined_path), str(final_output_path))
                    metrics.status = 'failed'
                    metrics.skipped_reason = 'commit_failed'
                    metrics.error_message = 'commit_failed'
        else:
            size_ok, size_error = _encoded_output_passes_size_floor(partial_output_path, duration, profile)
            duration_ok, duration_error = (
                _encoded_output_duration_ok(partial_output_path, duration) if size_ok else (True, None)
            )
            committed = (
                size_ok and duration_ok and not should_cancel()
                and _commit_output_file(partial_output_path, final_output_path, job_id, should_cancel)
            )
            if committed:
                logger.info('[%s] Encoding complete; output committed to %r', job_tag, str(final_output_path))
                metrics.status = 'complete'
                shutil.rmtree(workspace_path, ignore_errors=True)
            elif should_cancel():
                # Stopped before the commit: the segments stay for the next run.
                metrics.status = 'cancelled'
            elif not size_ok:
                logger.error('[%s] Refusing implausibly small encoded output: %s', job_tag, size_error)
                metrics.status = 'failed'
                metrics.skipped_reason = 'output_bitrate_too_low'
                metrics.error_message = size_error
            elif not duration_ok:
                logger.error('[%s] Refusing encoded output with wrong duration: %s', job_tag, duration_error)
                metrics.status = 'failed'
                metrics.skipped_reason = 'output_duration_mismatch'
                metrics.error_message = duration_error
            else:
                logger.error('[%s] Failed to commit output file %r -> %r', job_tag, str(partial_output_path), str(final_output_path))
                metrics.status = 'failed'
                metrics.skipped_reason = 'commit_failed'
                metrics.error_message = 'commit_failed'
    else:
        metrics.status = 'failed'
        if selection.use_qsv and _has_qsv_error(output_lines):
            logger.error(
                '[%s] QSV encoding failed (encoder=%r, return_code=%s); '
                'check FFmpeg output above for hardware/driver details',
                job_tag, selection.encoder, return_code,
            )
            metrics.skipped_reason = 'qsv_encode_failed'
            metrics.error_message = 'qsv_encode_failed'
        elif selection.use_qsv:
            # FFmpeg failed with QSV encoder but no QSV-specific pattern was found —
            # could be a device, driver, or filter error. Log prominently.
            logger.error(
                '[%s] FFmpeg failed with QSV encoder %r (return_code=%s) but no QSV error pattern matched; '
                'check FFmpeg output above — possible device or driver issue',
                job_tag, selection.encoder, return_code,
            )
            metrics.skipped_reason = 'qsv_encode_failed'
            metrics.error_message = 'qsv_encode_failed'
        elif selection.codec == 'av1':
            logger.error('[%s] AV1 encoding failed (encoder=%r, return_code=%s)', job_tag, selection.encoder, return_code)
            metrics.skipped_reason = 'av1_encode_failed'
            metrics.error_message = 'av1_encode_failed'
        else:
            logger.error(
                '[%s] Encoding failed (encoder=%r, return_code=%s)',
                job_tag, selection.encoder, return_code,
            )
    if (
        already_encoded
        and metrics.skipped_reason in {'output_bitrate_too_low', 'output_duration_mismatch'}
        and metrics.error_message != _OUTPUT_DURATION_UNKNOWN
    ):
        # There is nothing left to encode, so only a new encode can do better.
        shutil.rmtree(workspace_path, ignore_errors=True)
    if metrics.status == 'failed':
        if not metrics.skipped_reason:
            metrics.skipped_reason = 'optimization_failed'
        if not metrics.error_message:
            metrics.error_message = 'optimization_failed'
        logger.error(
            '[%s] Job marked as failed: reason=%r encoder=%r hwaccel=%s',
            job_tag, metrics.skipped_reason, metrics.encoder_used, metrics.hwaccel_used,
        )

    if progress_callback and metrics.status in {'complete', 'failed'}:
        failed_progress = 0
        if metrics.status == 'failed' and duration and duration > 0:
            failed_progress = max(0, min(99, int((metrics.processed_seconds / duration) * 100)))
        progress_callback(
            {
                'progress_percent': 100 if metrics.status == 'complete' else failed_progress,
                'fps': current_fps,
                'eta_seconds': 0 if metrics.status == 'complete' else None,
            }
        )

    return metrics

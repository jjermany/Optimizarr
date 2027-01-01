from __future__ import annotations

import errno
import json
import logging
import math
import os
import re
import shutil
import threading
import time
import unicodedata
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import func
from sqlalchemy.orm import Session, object_session

from app.core.database import SessionLocal
from app.core.release_keys import guid_release_key, protect_release_key
from app.models.download_job import DownloadJob, DownloadJobStatus
from app.models.download_open_submission import DownloadOpenSubmission
from app.models.job import Job
from app.models.library import DownloadQualityProfileEnum, Library, LibraryProfile
from app.models.settings import QueueSortEnum, Settings
from app.services import audio_language, download_client_service, notification_service, prowlarr_service, release_fetch_service
from app.services import download_ownership_service as ownership
from app.services.job_service import (
    cleanup_replaced_optimized_outputs,
    create_job,
    find_existing_target_artifact_for_identity,
    media_identity_key,
    resume_job,
)
from app.services.media_extras import has_extra_suffix, is_extras_directory_name
from app.services.movie_edition import movie_path_edition, split_movie_edition
from app.services.optimization_service import (
    dimensions_match_target_box,
    is_hdr_video,
    probe_video_codec,
    probe_video_duration,
    probe_video_height,
    probe_video_width,
    stop_active_ffmpeg,
)
from app.services.realtime_service import broker
from app.services.output_naming import (
    existing_output_for_source,
    output_path_for_source,
    resolution_suffix,
    target_satisfying_suffixes,
)

logger = logging.getLogger(__name__)

_stop_event = threading.Event()
# Signalled whenever a new DownloadJob is created so the loop wakes immediately
_wake_event = threading.Event()
_thread: threading.Thread | None = None
# Runs Prowlarr searches on their own thread, separate from the downloading-job
# progress poller below -- a slow/broad Prowlarr search can legitimately take
# up to _SEARCH_TIMEOUT seconds per pass, and must not stall the 1-second
# progress polling that active downloads rely on for timely status updates.
_search_thread: threading.Thread | None = None
# Set while a post-scan recovery run is in progress; blocks new Prowlarr searches
_scan_recovery_event = threading.Event()

# When set, the search pipeline is halted after an import error so the user
# can investigate before more downloads are started.
_download_queue_stopped: bool = False
_download_queue_stop_reason: str = ''

# Track which DownloadJob IDs have had their qBittorrent tag confirmed.
# In-memory only; entries are re-added after restart on the first progress check.
_tagged_job_ids: set[int] = set()
# Track which DownloadJob IDs have had their SABnzbd category confirmed.
# In-memory only; entries are retried on restart/progress checks as needed.
_categorized_sab_job_ids: set[int] = set()
_DEFAULT_DOWNLOAD_MAX_RETRIES = 5
_QBT_MIN_AUTOMATIC_CONFIDENCE = 75

# Download-job statuses polled against the download client each monitor tick.
# 'stalled' is included so rows parked by startup recovery (qBit stalledDL /
# error / missingFiles) still reach the timeout/retry/fallback path.
_ACTIVE_DOWNLOAD_POLL_STATUSES = (
    DownloadJobStatus.checking.value,
    DownloadJobStatus.queued.value,
    DownloadJobStatus.paused.value,
    DownloadJobStatus.downloading.value,
    DownloadJobStatus.repairing.value,
    DownloadJobStatus.unpacking.value,
    DownloadJobStatus.moving.value,
    DownloadJobStatus.stalled.value,
)
_CLIENT_TRACKING_GRACE_SECONDS = 10
# A client can report a download complete a moment before it records where the
# files ended up (SABnzbd lists a job as Completed while its history entry has
# no folder yet). Keep polling this long before treating the missing path as a
# failure. Keyed by DownloadJob id; in-memory only, so a restart waits again.
_COMPLETE_WITHOUT_PATH_GRACE_SECONDS = 120
_complete_without_path_since: dict[int, float] = {}
_CLIENT_DISPLAY_NAMES = {'sabnzbd': 'SABnzbd', 'qbittorrent': 'qBittorrent'}
_QBT_STRIKE_CHECK_INTERVAL_SECONDS = 60
_QBT_METADATA_MAX_STRIKES = 3
_QBT_STALLED_MAX_STRIKES = 3
_QBT_SLOW_MAX_STRIKES = 3
_QBT_SLOW_MIN_SPEED_BPS = 0
_QBT_METADATA_STATES = {'metaDL', 'forcedMetaDL'}
_QBT_STALE_STATES = {'stalledDL', 'missingFiles', 'error', 'stoppedDL'}
# Statuses that mean "a client-side download is actively being tracked for
# this hash/nzo_id" -- used both to look up the DownloadJob backing a client
# item (for strike-based retries) and to score which of several duplicate
# client items to keep during reconciliation. Shared by all three lookups
# below so a future status addition only needs to be made once.
_CLIENT_TRACKED_DOWNLOAD_STATUSES = {
    DownloadJobStatus.checking.value,
    DownloadJobStatus.queued.value,
    DownloadJobStatus.paused.value,
    DownloadJobStatus.downloading.value,
    DownloadJobStatus.repairing.value,
    DownloadJobStatus.unpacking.value,
    DownloadJobStatus.moving.value,
    DownloadJobStatus.stalled.value,
    DownloadJobStatus.importing.value,
    DownloadJobStatus.needs_review.value,
}
_qbt_strike_state: dict[str, dict[str, object]] = {}
_last_qbt_strike_cleanup_monotonic = 0.0
_SAB_ORPHAN_CLEANUP_INTERVAL_SECONDS = 300
_last_sab_orphan_cleanup_monotonic = 0.0
# A release is handed to the download client by Optimizarr itself. Before the
# request is made, what is about to be submitted is saved on the job
# (DownloadJob.pending_submission), so a timeout or a restart can never lead to
# the same release being submitted twice: the download is looked for first.
_PENDING_SUBMITTING = 'submitting'   # saved; the request may or may not have been sent
_PENDING_ANSWERED = 'answered'       # the client answered the request
_PENDING_UNKNOWN = 'unknown'         # the request got no usable answer
_PENDING_LIMITS = 'limits'           # owned and linked; share limits still to be confirmed
# How long a submitted item gets to show up in the client before the
# submission counts as not having happened.
_SUBMIT_SETTLE_ANSWERED_SECONDS = 120
_SUBMIT_SETTLE_UNKNOWN_SECONDS = 300
# Pauses between the lookups made right after an add.
_QBT_ADD_CONFIRM_DELAYS: tuple[float, ...] = (0.5, 1.0, 2.0, 3.0)
# indexer id -> wall-clock time until which nothing is fetched from it (HTTP 429).
_indexer_fetch_blocked_until: dict[int, float] = {}
# job id -> monotonic time before which the job is not searched again.
_search_not_before: dict[int, float] = {}
_INDEXER_SETTINGS_RETRY_SECONDS = 60
_QBT_ONE_TIME_TAG_CLEANUP_INTERVAL_SECONDS = 600
_QBT_ONE_TIME_TAG_MIN_AGE_SECONDS = 1800
_last_qbt_one_time_tag_cleanup_monotonic = 0.0
# job id -> monotonic time of the next attempt to settle what a submission left behind.
_pending_settle_retry_at: dict[int, float] = {}
_PENDING_SETTLE_RETRY_SECONDS = 30
# What is done with the download of a parked submission once it is found:
# what the action that parked it does to a tracked download.
PARKED_KEEP = 'keep'        # the job was deleted: the download stays in the client
PARKED_REMOVE = 'remove'    # the job was reset or cancelled: the download is taken out
_PARKED_RECHECK_SECONDS = 30
_QBT_TOO_OLD_RECHECK_SECONDS = 300
# A download client that could not be read is left alone for this long before
# it is tried again, so an outage does not turn into repeated indexer searches.
_CLIENT_UNREADABLE_WAIT_SECONDS = 300
_client_unreadable_until: dict[str, float] = {}
# Finished-seed removal ("Remove completed") runs on its own short-lived
# thread so slow qBittorrent calls never delay download progress polling.
_QBT_REMOVE_COMPLETED_INTERVAL_SECONDS = 300
_last_qbt_remove_completed_monotonic = 0.0
_qbt_remove_completed_thread: threading.Thread | None = None
_qbt_remove_completed_lock = threading.Lock()
# hash -> wall-clock time the torrent was last seen complete and still seeding.
# Needed to tell an inactive-limit stop from a torrent stopped by hand.
_qbt_last_seen_seeding: dict[str, float] = {}
# A DownloadJob in any other status still needs its torrent.
_QBT_SEED_RELEASED_JOB_STATUSES = {
    DownloadJobStatus.complete.value,
    DownloadJobStatus.file_deleted.value,
    DownloadJobStatus.failed.value,
    DownloadJobStatus.timed_out.value,
}
_DOWNLOAD_ATTEMPTS_CLOSED_STATUSES = {
    DownloadJobStatus.waiting_encode.value,
    DownloadJobStatus.fallback_queued.value,
}


def _download_attempts_are_closed(dj: DownloadJob) -> bool:
    """Return whether automatic download work must never resume for this row."""
    if dj.status in _DOWNLOAD_ATTEMPTS_CLOSED_STATUSES:
        return True
    return bool(
        (dj.encode_job_id is not None or getattr(dj, 'manual_search', False))
        and dj.status in {
            DownloadJobStatus.failed.value,
            DownloadJobStatus.timed_out.value,
        }
    )


def is_download_queue_stopped() -> bool:
    return _download_queue_stopped


def get_download_queue_stop_reason() -> str:
    return _download_queue_stop_reason


def resume_download_queue() -> None:
    global _download_queue_stopped, _download_queue_stop_reason
    _download_queue_stopped = False
    _download_queue_stop_reason = ''
    _wake_event.set()
    logger.info('Download queue resumed by user')


def _stop_download_queue(reason: str) -> None:
    global _download_queue_stopped, _download_queue_stop_reason
    _download_queue_stopped = True
    _download_queue_stop_reason = reason
    logger.warning('Download queue stopped: %s', reason)
    broker.publish_notification(f'Download queue stopped due to error: {reason}')


# Adaptive poll intervals
_POLL_DOWNLOADING_SECONDS = 1   # fast polling while files are transferring
_POLL_SEARCHING_SECONDS = 10    # moderate polling while waiting for Prowlarr
_POLL_IDLE_SECONDS = 30         # slow polling when nothing is active
_IDLE_RECOVERY_INTERVAL_SECONDS = 30
_last_idle_recovery_monotonic = 0.0

# Startup grace period: holds off Prowlarr grabs for this many seconds after a
# restart so the user has time to review / remove queued jobs before they fire.
_STARTUP_GRACE_SECONDS = 60
_startup_grace_until: datetime | None = None

# Optional callback invoked when a download job reaches a terminal state
# (complete or permanently failed / fallback-queued).  Registered at startup by
# main.py so that the discovery service can immediately scan for the next file.
_on_job_complete: Callable[[], None] | None = None


def register_job_complete_callback(fn: Callable[[], None]) -> None:
    global _on_job_complete
    _on_job_complete = fn


# ─────────────────────────────────────────────────────────────────────────────
# Thread lifecycle
# ─────────────────────────────────────────────────────────────────────────────

def start_download_monitor() -> threading.Thread:
    global _thread, _search_thread
    if _thread and _thread.is_alive():
        return _thread

    _stop_event.clear()
    _wake_event.clear()
    _thread = threading.Thread(target=_monitor_loop, name='download-monitor', daemon=True)
    _thread.start()
    _search_thread = threading.Thread(target=_search_loop, name='download-monitor-search', daemon=True)
    _search_thread.start()
    logger.info('Download monitor worker started')
    return _thread


def stop_download_monitor() -> None:
    _stop_event.set()
    _wake_event.set()  # unblock any pending wait immediately


def _search_loop() -> None:
    """Runs Prowlarr searches on their own thread so a slow/broad search pass
    (which can legitimately take up to _SEARCH_TIMEOUT seconds) never delays
    the downloading-job progress poll in _monitor_loop."""
    while not _stop_event.is_set():
        db = SessionLocal()
        sleep_seconds = _POLL_IDLE_SECONDS
        try:
            has_searching = (
                db.query(DownloadJob)
                .filter(DownloadJob.status == DownloadJobStatus.searching.value)
                .count()
            ) > 0
            _process_searching_jobs(db)
            if has_searching:
                sleep_seconds = _POLL_SEARCHING_SECONDS
        except Exception:
            logger.exception('Download monitor search iteration failed')
        finally:
            db.close()

        _wake_event.wait(timeout=sleep_seconds)
        _wake_event.clear()

    logger.info('Download monitor search worker stopped')


def _monitor_loop() -> None:
    global _last_idle_recovery_monotonic, _last_sab_orphan_cleanup_monotonic
    while not _stop_event.is_set():
        db = SessionLocal()
        sleep_seconds = _POLL_IDLE_SECONDS
        try:
            has_downloading = (
                db.query(DownloadJob)
                .filter(DownloadJob.status.in_(_ACTIVE_DOWNLOAD_POLL_STATUSES))
                .count()
            ) > 0
            has_searching = (
                db.query(DownloadJob)
                .filter(DownloadJob.status == DownloadJobStatus.searching.value)
                .count()
            ) > 0

            _process_downloading_jobs(db)
            # Runs whether or not downloads are active, on its own thread.
            _maybe_start_qbt_remove_completed()

            # Safety net: when the pipeline is otherwise idle, periodically
            # reconcile non-active download jobs so completed qBit items that
            # finished after a transient stall/not-found state are imported.
            if not has_downloading and not has_searching and not _download_queue_stopped:
                now_monotonic = time.monotonic()
                if now_monotonic - _last_idle_recovery_monotonic >= _IDLE_RECOVERY_INTERVAL_SECONDS:
                    run_scan_recovery(db)
                    _link_completed_downloads_to_waiting_jobs(db)
                    _last_idle_recovery_monotonic = now_monotonic
                if now_monotonic - _last_sab_orphan_cleanup_monotonic >= _SAB_ORPHAN_CLEANUP_INTERVAL_SECONDS:
                    _cleanup_orphaned_sab_completed_downloads(db)
                    _last_sab_orphan_cleanup_monotonic = now_monotonic

            if has_downloading:
                sleep_seconds = _POLL_DOWNLOADING_SECONDS
            elif has_searching:
                sleep_seconds = _POLL_SEARCHING_SECONDS
        except Exception:
            logger.exception('Download monitor iteration failed')
        finally:
            db.close()

        # Wait for the computed interval OR until woken by a new job / shutdown
        _wake_event.wait(timeout=sleep_seconds)
        _wake_event.clear()

    logger.info('Download monitor worker stopped')


# ─────────────────────────────────────────────────────────────────────────────
# Public helpers used by discovery_service
# ─────────────────────────────────────────────────────────────────────────────

def can_attempt_download(db: Session) -> bool:
    """Return True if Prowlarr is enabled and at least one download client is enabled."""
    prowlarr = prowlarr_service.get_or_create_prowlarr_settings(db)
    if not prowlarr.enabled:
        return False
    qbt = download_client_service.get_or_create_qbt_settings(db)
    sab = download_client_service.get_or_create_sab_settings(db)
    return bool(qbt.enabled or sab.enabled)


def download_job_exists_for_source(db: Session, source_path: str, library_id: int | None = None) -> bool:
    active_statuses = {
        DownloadJobStatus.pending.value,
        DownloadJobStatus.checking.value,
        DownloadJobStatus.searching.value,
        DownloadJobStatus.queued.value,
        DownloadJobStatus.paused.value,
        DownloadJobStatus.downloading.value,
        DownloadJobStatus.repairing.value,
        DownloadJobStatus.unpacking.value,
        DownloadJobStatus.moving.value,
        DownloadJobStatus.stalled.value,
        DownloadJobStatus.importing.value,
        DownloadJobStatus.needs_review.value,
        DownloadJobStatus.waiting_encode.value,
        DownloadJobStatus.complete.value,
        DownloadJobStatus.file_deleted.value,
        DownloadJobStatus.fallback_queued.value,
        DownloadJobStatus.failed.value,
        DownloadJobStatus.timed_out.value,
    }
    rows = (
        db.query(DownloadJob)
        .filter(
            DownloadJob.source_file_path == source_path,
            DownloadJob.status.in_(active_statuses),
        )
        .all()
    )
    for dj in rows:
        if _download_attempts_are_closed(dj):
            return True
        if dj.status in {DownloadJobStatus.failed.value, DownloadJobStatus.timed_out.value}:
            continue
        if dj.status != DownloadJobStatus.complete.value:
            return True
        imported = Path(dj.imported_file_path) if dj.imported_file_path else None
        if imported and imported.exists():
            return True

    identity_key = media_identity_key(source_path)
    if not identity_key or library_id is None:
        return False

    identity_rows = (
        db.query(DownloadJob)
        .filter(
            DownloadJob.library_id == library_id,
            DownloadJob.source_file_path != source_path,
            DownloadJob.status.in_(active_statuses),
        )
        .order_by(DownloadJob.created_at.asc(), DownloadJob.id.asc())
        .all()
    )
    for dj in identity_rows:
        if media_identity_key(dj.source_file_path) != identity_key:
            continue
        if _download_attempts_are_closed(dj):
            return True
        if dj.status in {DownloadJobStatus.failed.value, DownloadJobStatus.timed_out.value}:
            continue
        if dj.status != DownloadJobStatus.complete.value:
            return True
        imported = Path(dj.imported_file_path) if dj.imported_file_path else None
        if imported and imported.exists():
            return True
    return False


_IDENTITY_BLOCKING_DOWNLOAD_STATUSES = {
    DownloadJobStatus.checking.value,
    DownloadJobStatus.searching.value,
    DownloadJobStatus.queued.value,
    DownloadJobStatus.paused.value,
    DownloadJobStatus.downloading.value,
    DownloadJobStatus.repairing.value,
    DownloadJobStatus.unpacking.value,
    DownloadJobStatus.moving.value,
    DownloadJobStatus.stalled.value,
    DownloadJobStatus.importing.value,
    DownloadJobStatus.needs_review.value,
    DownloadJobStatus.waiting_encode.value,
    DownloadJobStatus.fallback_queued.value,
    DownloadJobStatus.failed.value,
    DownloadJobStatus.timed_out.value,
    DownloadJobStatus.complete.value,
}


def _download_job_identity_blocker(db: Session, dj: DownloadJob) -> DownloadJob | None:
    source_path = str(dj.source_file_path or '')
    identity_key = media_identity_key(source_path)
    rows = (
        db.query(DownloadJob)
        .filter(
            DownloadJob.id != dj.id,
            DownloadJob.status.in_(_IDENTITY_BLOCKING_DOWNLOAD_STATUSES),
        )
        .order_by(DownloadJob.created_at.asc(), DownloadJob.id.asc())
        .all()
    )
    for other in rows:
        same_identity = False
        if source_path and other.source_file_path == source_path:
            same_identity = True
        elif identity_key:
            same_identity = media_identity_key(other.source_file_path) == identity_key
        if not same_identity:
            continue

        if _download_attempts_are_closed(other):
            return other
        if other.status in {DownloadJobStatus.failed.value, DownloadJobStatus.timed_out.value}:
            continue
        if other.status != DownloadJobStatus.complete.value:
            return other
        imported = Path(other.imported_file_path) if other.imported_file_path else None
        if imported and imported.exists():
            return other
    return None


def _remove_duplicate_unstarted_download_job(db: Session, dj: DownloadJob, blocker: DownloadJob) -> None:
    job_id = dj.id
    logger.info(
        'Download job %s removed as duplicate of active/completed download job %s for %r',
        job_id,
        blocker.id,
        dj.source_file_path,
    )
    park_open_submission(db, dj, on_found=PARKED_KEEP)
    db.delete(dj)
    db.commit()
    broker.publish_system_event('download_job_removed', download_job_id=job_id)


def _release_identity_key(value: str | None) -> str | None:
    raw = str(value or '').strip()
    if not raw:
        return None
    return media_identity_key(f'/downloads/{raw}.mkv')


def _tv_download_identity_key(value: str | None) -> str | None:
    raw = str(value or '').strip()
    if not raw:
        return None
    season, episode = _extract_season_episode(raw)
    if season is None or episode is None:
        return None

    stem = Path(raw).stem
    clean = re.sub(r'[._-]+', ' ', stem)
    match = re.search(r'\bs\d{1,2}e\d{1,3}\b|\b\d{1,2}x\d{1,3}\b', clean, flags=re.IGNORECASE)
    title_part = clean[:match.start()] if match else clean
    title_part = re.sub(r'\b(?:19|20)\d{2}\b', ' ', title_part)
    tokens = [
        token
        for token in re.findall(r'[a-z0-9]+', title_part.lower())
        if len(token) > 1 and token not in {'the', 'and', 'season', 'series', 'downloads'}
    ]
    if not tokens:
        return None
    return f'tvrel:{" ".join(tokens[:6])}:s{season:02d}:e{episode:03d}'


def _loose_download_identity_key(value: str | None) -> str | None:
    raw = str(value or '').strip()
    if not raw:
        return None
    if _extract_season_episode(raw) != (None, None) or _is_probable_tv_episode_title(raw):
        return None
    year = _extract_year_from_path(raw)
    if year is None:
        return None
    tokens = _extract_title_tokens(raw)
    if not tokens:
        return None
    editions = '+'.join(sorted(movie_path_edition(raw)))
    key = f'loose:{year}:{tokens[0]}'
    return f'{key}:{editions}' if editions else key


def _download_identity_keys(value: str | None) -> set[str]:
    return {
        key
        for key in (
            _tv_download_identity_key(value),
            media_identity_key(value),
            _release_identity_key(value),
            _loose_download_identity_key(value),
        )
        if key
    }


def _client_item_identity_key(name: str | None) -> str | None:
    """Identity of a client item for duplicate removal.

    The loose key (year plus first title word) is left out on purpose: it is
    shared by different films of one year ("Star Trek Beyond" and "Star Wars
    Rogue One", both 2016), and items grouped by this key are deleted.
    """
    if _name_has_unreadable_letters(name):
        return None
    return _tv_download_identity_key(name) or _release_identity_key(name) or media_identity_key(name)


def _name_has_unreadable_letters(value: str | None) -> bool:
    """True for a title in a script the identity keys cannot represent.

    The keys keep only a-z and 0-9, so "Брат 2 (2000)" and "Такси 2 (2000)"
    both reduce to "2" and would look like the same film.
    """
    name = Path(str(value or '')).name
    folded = unicodedata.normalize('NFKD', name)
    return any(char.isalpha() and not char.isascii() for char in folded if not unicodedata.combining(char))


def _years_named(value: str | None) -> set[int]:
    return {int(year) for year in re.findall(r'\b(?:19|20)\d{2}\b', re.sub(r'[._]', ' ', str(value or '')))}


def _names_disagree_on_year(names: list[str | None]) -> bool:
    """True when two of the names each give a year and none is shared.

    A show and its remake ("Ghosts (2019)", "Ghosts (2021)") share every
    identity key for an episode; only the year tells them apart.
    """
    year_sets = [years for years in (_years_named(name) for name in names) if years]
    return any(
        first.isdisjoint(second)
        for index, first in enumerate(year_sets)
        for second in year_sets[index + 1:]
    )


def _torrent_identity_key(torrent: dict) -> str | None:
    return _client_item_identity_key(str(torrent.get('name') or ''))


def _client_item_name_matches_download_job(name: str, dj: DownloadJob) -> bool:
    """True when a client item's name identifies the media of this job.

    A shared loose key alone is not enough; then the name must also pass the
    release title check against the job's source file.
    """
    if _names_disagree_on_year([name, dj.source_file_path]):
        return False
    job_keys = _download_identity_keys(dj.source_file_path) | _download_identity_keys(dj.release_name)
    shared = job_keys & _download_identity_keys(name)
    if not shared:
        return False
    if any(not key.startswith('loose:') for key in shared) and not _name_has_unreadable_letters(name):
        return True
    return _release_matches_source_title(name, dj.source_file_path)


def _qbt_torrent_progress(torrent: dict) -> float:
    try:
        return float(torrent.get('progress') or 0)
    except (TypeError, ValueError):
        return 0.0


def _qbt_torrent_added_on(torrent: dict) -> int:
    try:
        return int(torrent.get('added_on') or 0)
    except (TypeError, ValueError):
        return 0


def _is_incomplete_qbt_torrent(torrent: dict) -> bool:
    state = str(torrent.get('state') or '').strip()
    return state not in download_client_service._QBT_COMPLETE_STATES and _qbt_torrent_progress(torrent) < 1.0


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw_value = os.getenv(name)
    if raw_value is None:
        return default
    try:
        value = int(float(raw_value))
    except ValueError:
        logger.warning('Invalid %s=%r; using %d', name, raw_value, default)
        return default
    return max(minimum, value)


def _env_bool(name: str, default: bool) -> bool:
    raw_value = os.getenv(name)
    if raw_value is None:
        return default
    return str(raw_value).strip().lower() in {'1', 'true', 'yes', 'on'}


def _qbt_settings_int(settings: Settings | None, attr_name: str, env_name: str, default: int, *, minimum: int = 0) -> int:
    if os.getenv(env_name) is not None:
        return _env_int(env_name, default, minimum=minimum)
    if settings is not None:
        value = getattr(settings, attr_name, None)
        if value is not None:
            try:
                return max(minimum, int(value))
            except (TypeError, ValueError):
                pass
    return _env_int(env_name, default, minimum=minimum)


def _qbt_settings_bool(settings: Settings | None, attr_name: str, env_name: str, default: bool) -> bool:
    if os.getenv(env_name) is not None:
        return _env_bool(env_name, default)
    if settings is not None:
        value = getattr(settings, attr_name, None)
        if value is not None:
            return bool(value)
    return _env_bool(env_name, default)


def _download_job_client_item_is_owned(db: Session, dj: DownloadJob, qbt, sab) -> bool:
    """Return True only when Optimizarr owns the client item this job points at."""
    client_type = str(dj.client_type or '').strip().lower()
    client_id = str(dj.download_hash or '').strip()
    if not client_id:
        return False
    if client_type == ownership.SABNZBD:
        return ownership.sab_nzo_is_owned(db, sab, client_id)
    if client_type == ownership.QBITTORRENT and qbt is not None:
        return ownership.qbt_hash_is_owned(db, qbt, client_id)
    return False


def _mark_qbt_download(
    db: Session,
    dj: DownloadJob,
    qbt,
    torrent_hash: str,
    *,
    torrent: dict | None = None,
    max_attempts: int = 5,
) -> None:
    """Tag and categorize a job's torrent, but only when Optimizarr owns it.

    A borrowed torrent (another app added it first) is left exactly as it is.
    The category comes from the ownership record made when it was added, so a
    later settings change never recategorizes an existing download.
    """
    normalized = ownership.normalize_client_id(ownership.QBITTORRENT, torrent_hash)
    if not normalized:
        return
    info = torrent if isinstance(torrent, dict) else download_client_service.get_qbt_torrent(qbt, normalized)
    if info is None:
        return  # not visible in qBittorrent yet; a later poll retries
    if not ownership.qbt_torrent_is_owned(db, qbt, {**info, 'hash': normalized}):
        logger.info(
            'Download job %s: qBittorrent torrent %s was not added by Optimizarr; '
            'leaving its tags and category alone',
            dj.id,
            normalized,
        )
        _tagged_job_ids.add(dj.id)
        return
    row = ownership.get_owned_item(db, ownership.QBITTORRENT, normalized)
    category = str(row.category or '').strip() if row is not None else ''
    if category:
        confirmed = download_client_service.mark_qbt_torrent(
            qbt, normalized, category=category, max_attempts=max_attempts,
        )
    else:
        confirmed = download_client_service.tag_qbt_torrent(qbt, normalized, max_attempts=max_attempts)
    if confirmed:
        _tagged_job_ids.add(dj.id)


def _categorize_sab_download(db: Session, dj: DownloadJob, sab, nzo_id: str) -> None:
    """Set category/priority on a job's NZB, but only when Optimizarr added it."""
    row = ownership.get_owned_item(db, ownership.SABNZBD, nzo_id)
    if row is None:
        logger.info(
            'Download job %s: SABnzbd job %s was not added by Optimizarr; leaving its category alone',
            dj.id,
            nzo_id,
        )
        _categorized_sab_job_ids.add(dj.id)
        return
    category = str(row.category or '').strip() or download_client_service.configured_category(sab)
    if download_client_service.set_sab_category_and_priority(sab, nzo_id, category=category):
        _categorized_sab_job_ids.add(dj.id)


def _qbt_torrent_is_private(torrent: dict) -> bool:
    raw_value = torrent.get('private')
    if isinstance(raw_value, bool):
        return raw_value
    if isinstance(raw_value, (int, float)):
        return raw_value > 0
    if isinstance(raw_value, str):
        return raw_value.strip().lower() in {'1', 'true', 'yes', 'private'}
    return False


def _active_qbt_download_jobs_by_hash(db: Session) -> dict[str, DownloadJob]:
    rows = (
        db.query(DownloadJob)
        .filter(
            DownloadJob.client_type == 'qbittorrent',
            DownloadJob.download_hash.is_not(None),
            DownloadJob.status.in_(_CLIENT_TRACKED_DOWNLOAD_STATUSES),
        )
        .order_by(DownloadJob.created_at.asc(), DownloadJob.id.asc())
        .all()
    )
    jobs_by_hash: dict[str, DownloadJob] = {}
    for row in rows:
        torrent_hash = str(row.download_hash or '').strip().lower()
        if torrent_hash and torrent_hash not in jobs_by_hash:
            jobs_by_hash[torrent_hash] = row
    return jobs_by_hash


def _qbt_torrent_download_speed(torrent: dict) -> int:
    try:
        return max(0, int(float(torrent.get('dlspeed') or 0)))
    except (TypeError, ValueError):
        return 0


def _qbt_torrent_strike_reason(torrent: dict, settings: Settings | None = None) -> tuple[str, int, bool] | None:
    """Strike rule for a torrent. Callers must check ownership first."""
    state = str(torrent.get('state') or '').strip()
    if state in _QBT_METADATA_STATES:
        max_strikes = _qbt_settings_int(
            settings,
            'qbt_metadata_max_strikes',
            'OPTIMIZARR_QBT_METADATA_MAX_STRIKES',
            _QBT_METADATA_MAX_STRIKES,
        )
        if max_strikes <= 0:
            return None
        return ('stuck downloading metadata', max_strikes, False)

    if state in _QBT_STALE_STATES:
        max_strikes = _qbt_settings_int(
            settings,
            'qbt_stalled_max_strikes',
            'OPTIMIZARR_QBT_STALLED_MAX_STRIKES',
            _QBT_STALLED_MAX_STRIKES,
        )
        if max_strikes <= 0:
            return None
        return (f'stalled qBittorrent state {state}', max_strikes, True)

    min_speed_bps = _qbt_settings_int(
        settings,
        'qbt_slow_min_speed_bps',
        'OPTIMIZARR_QBT_SLOW_MIN_SPEED_BPS',
        _QBT_SLOW_MIN_SPEED_BPS,
    )
    if min_speed_bps <= 0:
        return None
    if _qbt_settings_bool(settings, 'qbt_slow_ignore_private', 'OPTIMIZARR_QBT_SLOW_IGNORE_PRIVATE', True) and _qbt_torrent_is_private(torrent):
        return None
    if not _is_incomplete_qbt_torrent(torrent):
        return None
    download_speed_bps = _qbt_torrent_download_speed(torrent)
    if download_speed_bps >= min_speed_bps:
        return None
    max_strikes = _qbt_settings_int(
        settings,
        'qbt_slow_max_strikes',
        'OPTIMIZARR_QBT_SLOW_MAX_STRIKES',
        _QBT_SLOW_MAX_STRIKES,
    )
    if max_strikes <= 0:
        return None
    return (f'slow download below {min_speed_bps} B/s', max_strikes, True)


def _reset_qbt_strike(torrent_hash: str) -> None:
    if torrent_hash:
        _qbt_strike_state.pop(torrent_hash, None)


def _record_qbt_strike(torrent_hash: str, reason: str) -> int:
    state = _qbt_strike_state.get(torrent_hash)
    if not state or state.get('reason') != reason:
        state = {'reason': reason, 'strikes': 0}
    strikes = int(state.get('strikes') or 0) + 1
    state['strikes'] = strikes
    _qbt_strike_state[torrent_hash] = state
    return strikes


def _retry_qbt_download_job_after_strikes(
    db: Session,
    dj: DownloadJob,
    reason: str,
    *,
    client_cleanup_done: bool = False,
) -> None:
    library = db.query(Library).filter(Library.id == dj.library_id).first()
    if library is None or library.profile is None:
        _mark_failed(db, dj, f'{reason}; library or profile not found')
        return
    _retry_failed_download(
        db,
        dj,
        library,
        library.profile,
        reason=reason,
        failed_release_key=_release_selection_key_from_job(dj),
        client_cleanup_done=client_cleanup_done,
    )


def _cleanup_stale_qbt_torrents(db: Session, qbt, *, force: bool = False) -> int:
    global _last_qbt_strike_cleanup_monotonic
    if not getattr(qbt, 'enabled', False):
        return 0

    settings = db.query(Settings).filter(Settings.id == 1).first()
    interval_seconds = _qbt_settings_int(
        settings,
        'qbt_strike_check_interval_seconds',
        'OPTIMIZARR_QBT_STRIKE_CHECK_INTERVAL_SECONDS',
        _QBT_STRIKE_CHECK_INTERVAL_SECONDS,
        minimum=1,
    )
    now_monotonic = time.monotonic()
    if not force and now_monotonic - _last_qbt_strike_cleanup_monotonic < interval_seconds:
        return 0
    _last_qbt_strike_cleanup_monotonic = now_monotonic

    active_jobs_by_hash = _active_qbt_download_jobs_by_hash(db)
    paused_hashes = {
        torrent_hash for torrent_hash, dj in active_jobs_by_hash.items() if dj.status == DownloadJobStatus.paused.value
    }
    seen_hashes: set[str] = set()
    removed = 0
    for torrent in download_client_service.get_all_qbt_torrents(qbt):
        torrent_hash = str(torrent.get('hash') or '').strip().lower()
        if not torrent_hash:
            continue
        seen_hashes.add(torrent_hash)
        strike_rule = _qbt_torrent_strike_reason(torrent, settings)
        if torrent_hash in paused_hashes or (
            torrent_hash in active_jobs_by_hash
            and download_client_service.qbt_state_flags(str(torrent.get('state') or ''))['is_paused']
        ):
            # Paused on purpose, not stuck.
            strike_rule = None
        if strike_rule and not ownership.qbt_torrent_is_owned(db, qbt, torrent):
            strike_rule = None
        if not strike_rule:
            _reset_qbt_strike(torrent_hash)
            continue
        reason, max_strikes, delete_files = strike_rule
        strikes = _record_qbt_strike(torrent_hash, reason)
        logger.warning(
            'qBittorrent strike %s/%s for Optimizarr torrent: hash=%s name=%r reason=%s private=%s',
            strikes,
            max_strikes,
            torrent_hash,
            torrent.get('name'),
            reason,
            _qbt_torrent_is_private(torrent),
        )
        if strikes < max_strikes:
            continue

        if download_client_service.remove_qbt_torrent(qbt, torrent_hash, delete_files=delete_files):
            removed += 1
            _reset_qbt_strike(torrent_hash)
            ownership.forget_owned_item(db, ownership.QBITTORRENT, torrent_hash)
            logger.warning(
                'Removed Optimizarr qBittorrent torrent after %s strikes: hash=%s name=%r delete_files=%s reason=%s',
                max_strikes,
                torrent_hash,
                torrent.get('name'),
                delete_files,
                reason,
            )
            tracked_job = active_jobs_by_hash.get(torrent_hash)
            if tracked_job is not None:
                _retry_qbt_download_job_after_strikes(db, tracked_job, reason, client_cleanup_done=True)

    for stale_hash in set(_qbt_strike_state) - seen_hashes:
        _reset_qbt_strike(stale_hash)
    return removed


def _duplicate_download_groups(db: Session) -> dict[str, str]:
    """Map each identity key of an active download job to its media group.

    Two client items are duplicates only when both carry a key of the same
    job: its source file or the release it grabbed, which may use another
    title for the same film. Loose keys take no part, so different films
    never share a group just because their names start alike.
    """
    groups: dict[str, str] = {}
    for dj in _active_download_job_rows(db):
        keys = sorted(_strict_job_identity_keys(dj))
        if not keys:
            continue
        known = {groups[key] for key in keys if key in groups}
        group = min(known) if known else keys[0]
        for key, existing in list(groups.items()):
            if existing in known:
                groups[key] = group
        for key in keys:
            groups[key] = group
    return groups


def _strict_job_identity_keys(dj: DownloadJob) -> set[str]:
    return {
        key
        for value in (dj.source_file_path, dj.release_name)
        if not _name_has_unreadable_letters(value)
        for key in _download_identity_keys(value)
        if not key.startswith('loose:')
    }


def _duplicate_group_sources(db: Session, groups: dict[str, str]) -> dict[str, list[str]]:
    """Source files of the active jobs behind each duplicate group."""
    sources: dict[str, list[str]] = {}
    for dj in _active_download_job_rows(db):
        for group in {groups[key] for key in _strict_job_identity_keys(dj) if key in groups}:
            sources.setdefault(group, []).append(str(dj.source_file_path or ''))
    return sources


def _active_download_job_rows(db: Session) -> list[DownloadJob]:
    return (
        db.query(DownloadJob)
        .filter(
            DownloadJob.status.in_(
                {
                    DownloadJobStatus.checking.value,
                    DownloadJobStatus.searching.value,
                    DownloadJobStatus.queued.value,
                    DownloadJobStatus.paused.value,
                    DownloadJobStatus.downloading.value,
                    DownloadJobStatus.repairing.value,
                    DownloadJobStatus.unpacking.value,
                    DownloadJobStatus.moving.value,
                    DownloadJobStatus.stalled.value,
                    DownloadJobStatus.importing.value,
                    DownloadJobStatus.needs_review.value,
                }
            )
        )
        .order_by(DownloadJob.created_at.asc(), DownloadJob.id.asc())
        .all()
    )


def _tracked_qbt_hashes_by_identity(db: Session) -> dict[str, set[str]]:
    hashes_by_key: dict[str, set[str]] = {}
    rows = (
        db.query(DownloadJob)
        .filter(
            DownloadJob.client_type == 'qbittorrent',
            DownloadJob.download_hash.is_not(None),
            DownloadJob.status.in_(_CLIENT_TRACKED_DOWNLOAD_STATUSES),
        )
        .all()
    )
    for dj in rows:
        torrent_hash = str(dj.download_hash or '').strip().lower()
        if not torrent_hash:
            continue
        for key in _download_identity_keys(dj.source_file_path) | _download_identity_keys(dj.release_name):
            hashes_by_key.setdefault(key, set()).add(torrent_hash)
    return hashes_by_key


def _active_download_jobs_for_identity(db: Session, identity_key: str) -> list[DownloadJob]:
    active_statuses = {
        DownloadJobStatus.checking.value,
        DownloadJobStatus.searching.value,
        DownloadJobStatus.queued.value,
        DownloadJobStatus.paused.value,
        DownloadJobStatus.downloading.value,
        DownloadJobStatus.repairing.value,
        DownloadJobStatus.unpacking.value,
        DownloadJobStatus.moving.value,
        DownloadJobStatus.stalled.value,
        DownloadJobStatus.importing.value,
        DownloadJobStatus.needs_review.value,
    }
    rows = (
        db.query(DownloadJob)
        .filter(DownloadJob.status.in_(active_statuses))
        .order_by(DownloadJob.created_at.asc(), DownloadJob.id.asc())
        .all()
    )
    matches: list[DownloadJob] = []
    for dj in rows:
        keys = _download_identity_keys(dj.source_file_path) | _download_identity_keys(dj.release_name)
        if identity_key in keys:
            matches.append(dj)
    return matches


def _retarget_download_jobs_to_client_item(
    db: Session,
    identity_key: str,
    *,
    client_type: str,
    download_hash: str,
) -> None:
    if not download_hash:
        return
    jobs = _active_download_jobs_for_identity(db, identity_key)
    if not jobs:
        return

    primary = jobs[0]
    changed = False
    if primary.client_type != client_type:
        primary.client_type = client_type
        changed = True
    if primary.download_hash != download_hash:
        primary.download_hash = download_hash
        changed = True
    if primary.status != DownloadJobStatus.downloading.value:
        primary.status = DownloadJobStatus.downloading.value
        changed = True
    primary.error_message = None

    for duplicate in jobs[1:]:
        if duplicate.download_hash == download_hash:
            continue
        duplicate.download_hash = None
        duplicate.status = DownloadJobStatus.searching.value
        duplicate.error_message = 'Superseded by active client download'
        changed = True

    if changed:
        db.commit()
        for job in jobs:
            db.refresh(job)
            _publish_download_job(job)


def _tracked_sab_nzos_by_identity(db: Session) -> dict[str, set[str]]:
    nzos_by_key: dict[str, set[str]] = {}
    rows = (
        db.query(DownloadJob)
        .filter(
            DownloadJob.client_type == 'sabnzbd',
            DownloadJob.download_hash.is_not(None),
            DownloadJob.status.in_(_CLIENT_TRACKED_DOWNLOAD_STATUSES),
        )
        .all()
    )
    for dj in rows:
        nzo_id = str(dj.download_hash or '').strip()
        if not nzo_id:
            continue
        for key in _download_identity_keys(dj.source_file_path) | _download_identity_keys(dj.release_name):
            nzos_by_key.setdefault(key, set()).add(nzo_id)
    return nzos_by_key


def _reconcile_duplicate_qbt_downloads(db: Session, qbt) -> int:
    if not getattr(qbt, 'enabled', False):
        return 0

    groups = _duplicate_download_groups(db)
    if not groups:
        return 0

    torrents_by_group: dict[str, list[dict]] = {}
    for torrent in download_client_service.get_all_qbt_torrents(qbt):
        torrent_hash = str(torrent.get('hash') or '').strip().lower()
        if not torrent_hash or not _is_incomplete_qbt_torrent(torrent):
            continue
        group = groups.get(_torrent_identity_key(torrent) or '')
        if group is None:
            continue
        torrents_by_group.setdefault(group, []).append(torrent)

    tracked_hashes = _tracked_qbt_hashes_by_identity(db)
    group_sources = _duplicate_group_sources(db, groups)
    removed = 0
    for group, torrents in torrents_by_group.items():
        if len(torrents) <= 1:
            continue
        if _names_disagree_on_year([str(torrent.get('name') or '') for torrent in torrents] + group_sources.get(group, [])):
            # Same name, different years: a remake, not a duplicate.
            continue
        tracked: set[str] = set()
        for torrent in torrents:
            tracked |= tracked_hashes.get(_torrent_identity_key(torrent) or '', set())

        def keep_score(torrent: dict) -> tuple[int, float, int]:
            torrent_hash = str(torrent.get('hash') or '').strip().lower()
            return (
                _qbt_torrent_progress(torrent),
                1 if torrent_hash in tracked else 0,
                -_qbt_torrent_added_on(torrent),
            )

        keep = max(torrents, key=keep_score)
        keep_hash = str(keep.get('hash') or '').strip().lower()
        key = _torrent_identity_key(keep) or ''
        _retarget_download_jobs_to_client_item(
            db,
            key,
            client_type='qbittorrent',
            download_hash=keep_hash,
        )
        for torrent in torrents:
            torrent_hash = str(torrent.get('hash') or '').strip().lower()
            if not torrent_hash or torrent_hash == keep_hash:
                continue
            if not ownership.qbt_torrent_is_owned(db, qbt, torrent):
                # Another app's download of the same title is not ours to remove.
                continue
            if download_client_service.remove_qbt_torrent(qbt, torrent_hash, delete_files=True):
                removed += 1
                ownership.forget_owned_item(db, ownership.QBITTORRENT, torrent_hash)
                logger.warning(
                    'Removed duplicate qBittorrent alternative for %s: hash=%s name=%r; keeping hash=%s',
                    key,
                    torrent_hash,
                    torrent.get('name'),
                    keep_hash,
                )
                duplicate_rows = (
                    db.query(DownloadJob)
                    .filter(
                        DownloadJob.client_type == 'qbittorrent',
                        DownloadJob.download_hash == torrent_hash,
                    )
                    .all()
                )
                for duplicate in duplicate_rows:
                    duplicate.download_hash = None
                    duplicate.status = DownloadJobStatus.searching.value
                    duplicate.error_message = 'Removed duplicate download alternative; retrying search'
                if duplicate_rows:
                    db.commit()
                    for duplicate in duplicate_rows:
                        db.refresh(duplicate)
                        _publish_download_job(duplicate)
    return removed


def _reconcile_duplicate_sab_downloads(db: Session, sab) -> int:
    if not getattr(sab, 'enabled', False):
        return 0

    groups = _duplicate_download_groups(db)
    if not groups:
        return 0

    items_by_group: dict[str, list[dict]] = {}
    for item in download_client_service.get_sab_queue_items(sab):
        nzo_id = str(item.get('nzo_id') or '').strip()
        if not nzo_id:
            continue
        group = groups.get(_client_item_identity_key(str(item.get('name') or '')) or '')
        if group is None:
            continue
        items_by_group.setdefault(group, []).append(item)

    tracked_nzos = _tracked_sab_nzos_by_identity(db)
    group_sources = _duplicate_group_sources(db, groups)
    removed = 0
    for group, items in items_by_group.items():
        if len(items) <= 1:
            continue
        if _names_disagree_on_year([str(item.get('name') or '') for item in items] + group_sources.get(group, [])):
            # Same name, different years: a remake, not a duplicate.
            continue
        tracked: set[str] = set()
        for item in items:
            tracked |= tracked_nzos.get(_client_item_identity_key(str(item.get('name') or '')) or '', set())

        def keep_score(item: dict) -> tuple[int, float, int]:
            nzo_id = str(item.get('nzo_id') or '').strip()
            try:
                percentage = float(item.get('percentage') or 0)
            except (TypeError, ValueError):
                percentage = 0.0
            try:
                index = int(item.get('index') or 0)
            except (TypeError, ValueError):
                index = 0
            return (
                percentage,
                1 if nzo_id in tracked else 0,
                -index,
            )

        keep = max(items, key=keep_score)
        keep_nzo = str(keep.get('nzo_id') or '').strip()
        key = _client_item_identity_key(str(keep.get('name') or '')) or ''
        _retarget_download_jobs_to_client_item(
            db,
            key,
            client_type='sabnzbd',
            download_hash=keep_nzo,
        )
        for item in items:
            nzo_id = str(item.get('nzo_id') or '').strip()
            if not nzo_id or nzo_id == keep_nzo:
                continue
            if not ownership.sab_item_is_owned(db, nzo_id, item.get('category')):
                # Another app's download of the same title is not ours to remove.
                continue
            if download_client_service.remove_sab_job(sab, nzo_id, delete_files=True):
                removed += 1
                ownership.forget_owned_item(db, ownership.SABNZBD, nzo_id)
                logger.warning(
                    'Removed duplicate SABnzbd alternative for %s: nzo=%s name=%r; keeping nzo=%s',
                    key,
                    nzo_id,
                    item.get('name'),
                    keep_nzo,
                )
                duplicate_rows = (
                    db.query(DownloadJob)
                    .filter(
                        DownloadJob.client_type == 'sabnzbd',
                        DownloadJob.download_hash == nzo_id,
                    )
                    .all()
                )
                for duplicate in duplicate_rows:
                    duplicate.download_hash = None
                    duplicate.status = DownloadJobStatus.searching.value
                    duplicate.error_message = 'Removed duplicate download alternative; retrying search'
                if duplicate_rows:
                    db.commit()
                    for duplicate in duplicate_rows:
                        db.refresh(duplicate)
                        _publish_download_job(duplicate)
    return removed


def _find_sab_queue_item_for_download_job(dj: DownloadJob, sab) -> dict | None:
    if not getattr(sab, 'enabled', False):
        return None
    target_keys = _download_identity_keys(dj.source_file_path) | _download_identity_keys(dj.release_name)
    if not target_keys:
        return None

    candidates: list[dict] = []
    expected_edition = _expected_movie_edition(dj.source_file_path)
    for item in download_client_service.get_sab_queue_items(sab):
        name = str(item.get('name') or '')
        if not _release_matches_edition(name, expected_edition):
            continue
        if not _client_item_name_matches_download_job(name, dj):
            continue
        candidates.append(item)

    if not candidates:
        return None

    def score(item: dict) -> tuple[float, int]:
        try:
            percentage = float(item.get('percentage') or 0)
        except (TypeError, ValueError):
            percentage = 0.0
        try:
            index = int(item.get('index') or 0)
        except (TypeError, ValueError):
            index = 0
        return (percentage, -index)

    return max(candidates, key=score)


def _sab_queue_item_for_nzo(sab, nzo_id: str | None) -> dict | None:
    target_nzo = str(nzo_id or '').strip()
    if not target_nzo or not getattr(sab, 'enabled', False):
        return None
    for item in download_client_service.get_sab_queue_items(sab):
        if str(item.get('nzo_id') or '').strip() == target_nzo:
            return item
    return None


def _qbt_torrent_for_hash(qbt, torrent_hash: str | None) -> dict | None:
    target_hash = str(torrent_hash or '').strip().lower()
    if not target_hash or not getattr(qbt, 'enabled', False):
        return None
    for torrent in download_client_service.get_all_qbt_torrents(qbt):
        if str(torrent.get('hash') or '').strip().lower() == target_hash:
            return torrent
    return None


def _tv_identity_keys(keys: set[str]) -> set[str]:
    return {key for key in keys if key.startswith('tv:') or key.startswith('tvrel:')}


def _sab_nzo_mismatches_tv_download_job(dj: DownloadJob, sab) -> bool:
    if str(dj.client_type or '').lower() != 'sabnzbd' or not dj.download_hash:
        return False
    item = _sab_queue_item_for_nzo(sab, dj.download_hash)
    if not item:
        return False
    target_tv_keys = _tv_identity_keys(_download_identity_keys(dj.source_file_path) | _download_identity_keys(dj.release_name))
    if not target_tv_keys:
        return False
    item_tv_keys = _tv_identity_keys(_download_identity_keys(str(item.get('name') or '')))
    return bool(item_tv_keys and target_tv_keys.isdisjoint(item_tv_keys))


def _qbt_hash_mismatches_tv_download_job(dj: DownloadJob, qbt) -> bool:
    if str(dj.client_type or '').lower() != 'qbittorrent' or not dj.download_hash:
        return False
    torrent = _qbt_torrent_for_hash(qbt, dj.download_hash)
    if not torrent:
        return False
    target_tv_keys = _tv_identity_keys(_download_identity_keys(dj.source_file_path) | _download_identity_keys(dj.release_name))
    if not target_tv_keys:
        return False
    torrent_tv_keys = _tv_identity_keys(_download_identity_keys(str(torrent.get('name') or '')))
    return bool(torrent_tv_keys and target_tv_keys.isdisjoint(torrent_tv_keys))


_ACTIVE_DOWNLOAD_STATUSES = (
    DownloadJobStatus.pending.value,
    DownloadJobStatus.checking.value,
    DownloadJobStatus.searching.value,
    DownloadJobStatus.queued.value,
    DownloadJobStatus.paused.value,
    DownloadJobStatus.downloading.value,
    DownloadJobStatus.repairing.value,
    DownloadJobStatus.unpacking.value,
    DownloadJobStatus.moving.value,
    DownloadJobStatus.importing.value,
)


def any_active_download_job(db: Session) -> bool:
    """Return True if any download job is currently searching, downloading, repairing, unpacking, moving, or importing."""
    return db.query(
        db.query(DownloadJob)
        .filter(DownloadJob.status.in_(_ACTIVE_DOWNLOAD_STATUSES))
        .exists()
    ).scalar()


def _profile_value(value: object, default: object = None) -> object:
    if value is None:
        return default
    return getattr(value, 'value', value)


def _download_import_destination(source_path: str, profile: LibraryProfile) -> Path:
    source = Path(source_path)
    container = str(_profile_value(getattr(profile, 'container', None), 'mkv') or 'mkv').lower().strip('.')
    output_suffix = resolution_suffix(getattr(profile, 'target_resolution', None))
    return output_path_for_source(source, output_suffix, container, getattr(profile, 'output_naming', None))


def _skip_policy_existing_output(source_path: str, profile: LibraryProfile) -> Path | None:
    policy = str(_profile_value(getattr(profile, 'output_conflict_policy', None), 'skip') or 'skip').lower()
    if policy != 'skip':
        return None

    dest = _download_import_destination(source_path, profile)
    if dest.exists():
        return dest

    target_resolution = int(getattr(profile, 'target_resolution', 1080) or 1080)
    return find_existing_target_artifact_for_identity(
        source_path,
        target_resolution,
        target_satisfying_suffixes(target_resolution, getattr(profile, 'output_suffix', None)),
    )


def _log_existing_output_skip(source_path: str, existing_output_path: Path) -> None:
    logger.info(
        'Download skipped for %r because optimized output already exists: %r',
        source_path,
        str(existing_output_path),
    )


def create_download_job(db: Session, source_path: str, library: Library, profile: LibraryProfile) -> DownloadJob | None:
    existing = (
        db.query(DownloadJob)
        .filter(
            DownloadJob.library_id == library.id,
            DownloadJob.status.in_({
                DownloadJobStatus.pending.value,
                DownloadJobStatus.checking.value,
                DownloadJobStatus.searching.value,
                DownloadJobStatus.queued.value,
                DownloadJobStatus.paused.value,
                DownloadJobStatus.downloading.value,
                DownloadJobStatus.repairing.value,
                DownloadJobStatus.unpacking.value,
                DownloadJobStatus.moving.value,
                DownloadJobStatus.stalled.value,
                DownloadJobStatus.importing.value,
                DownloadJobStatus.needs_review.value,
                DownloadJobStatus.waiting_encode.value,
                DownloadJobStatus.complete.value,
                DownloadJobStatus.file_deleted.value,
                DownloadJobStatus.fallback_queued.value,
                DownloadJobStatus.failed.value,
                DownloadJobStatus.timed_out.value,
            }),
        )
        .order_by(DownloadJob.created_at.asc(), DownloadJob.id.asc())
        .all()
    )
    for dj in existing:
        if dj.source_file_path != source_path:
            continue
        if _download_attempts_are_closed(dj):
            return dj
        if dj.status in {DownloadJobStatus.failed.value, DownloadJobStatus.timed_out.value}:
            continue
        if dj.status != DownloadJobStatus.complete.value:
            return dj
        imported = Path(dj.imported_file_path) if dj.imported_file_path else None
        if imported and imported.exists():
            return dj

    identity_key = media_identity_key(source_path)
    if identity_key:
        for dj in existing:
            if dj.source_file_path == source_path:
                continue
            if media_identity_key(dj.source_file_path) == identity_key:
                if _download_attempts_are_closed(dj):
                    return dj
                if dj.status in {DownloadJobStatus.failed.value, DownloadJobStatus.timed_out.value}:
                    continue
                if dj.status != DownloadJobStatus.complete.value:
                    return dj
                imported = Path(dj.imported_file_path) if dj.imported_file_path else None
                if imported and imported.exists():
                    return dj

    existing_output = _skip_policy_existing_output(source_path, profile)
    if existing_output is not None:
        _log_existing_output_skip(source_path, existing_output)
        return None

    if recover_completed_artifact_for_source(db, source_path, library, profile):
        recovered = (
            db.query(DownloadJob)
            .filter(
                DownloadJob.library_id == library.id,
                DownloadJob.source_file_path == source_path,
            )
            .order_by(DownloadJob.id.desc())
            .first()
        )
        if recovered is not None:
            return recovered

    dj = DownloadJob(
        library_id=library.id,
        source_file_path=source_path,
        status=DownloadJobStatus.pending.value,
        retry_count=0,
        max_retries=_DEFAULT_DOWNLOAD_MAX_RETRIES,
    )
    db.add(dj)
    db.commit()
    db.refresh(dj)
    _publish_download_job(dj)
    logger.info('Download job %s created for %r', dj.id, source_path)
    # Wake the monitor loop immediately so the Prowlarr search fires now
    _wake_event.set()
    return dj


def download_job_to_dict(dj: DownloadJob, *, client_queue_position: int | None = None) -> dict:
    def _iso_utc(value: datetime | None) -> str | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc).isoformat()
        return value.astimezone(timezone.utc).isoformat()

    return {
        'id': dj.id,
        'library_id': dj.library_id,
        'source_file_path': dj.source_file_path,
        'search_query': dj.search_query,
        'release_name': dj.release_name,
        'indexer_id': dj.indexer_id,
        'indexer_name': dj.indexer_name,
        'selected_release_key': dj.selected_release_key,
        'failed_release_keys': dj.failed_release_keys,
        'retry_count': dj.retry_count,
        'max_retries': dj.max_retries,
        'download_hash': dj.download_hash,
        'client_type': dj.client_type,
        'status': dj.status,
        'progress_percent': dj.progress_percent,
        'progress_observed': bool(dj.progress_observed),
        'eta_seconds': dj.eta_seconds,
        'download_speed_bps': dj.download_speed_bps,
        'client_queue_position': client_queue_position,
        'downloaded_file_path': dj.downloaded_file_path,
        'imported_file_path': dj.imported_file_path,
        'review_data': json.loads(dj.review_data) if dj.review_data else None,
        'error_message': dj.error_message,
        'encode_job_id': dj.encode_job_id,
        'created_at': _iso_utc(dj.created_at),
        'download_started_at': _iso_utc(dj.download_started_at),
        'completed_at': _iso_utc(dj.completed_at),
    }


def _publish_download_job(dj: DownloadJob, *, client_queue_position: int | None = None) -> None:
    broker.publish('download_job_update', download_job_to_dict(dj, client_queue_position=client_queue_position))


def _sync_sab_download_job_state_from_client(db: Session, dj: DownloadJob, sab) -> bool:
    """Refresh a newly linked SAB job from SAB's queue before the next poll tick."""
    if not getattr(sab, 'enabled', False) or not dj.download_hash:
        return False

    status = download_client_service.get_sab_status(sab, dj.download_hash)
    if status.get('status_unavailable'):
        return False
    if status.get('not_found'):
        return False

    progress = status.get('progress_percent', 0)
    try:
        progress = int(float(progress))
    except (TypeError, ValueError):
        progress = 0
    progress = max(0, min(100, progress))

    eta_seconds = status.get('eta_seconds')
    eta_seconds = int(eta_seconds) if isinstance(eta_seconds, (int, float)) and eta_seconds >= 0 else None
    speed_bps = status.get('download_speed_bps')
    speed_bps = int(speed_bps) if isinstance(speed_bps, (int, float)) and speed_bps >= 0 else None

    if status.get('is_waiting'):
        sab_status = str(status.get('sab_status') or '').strip().lower()
        expected_status = DownloadJobStatus.paused.value if sab_status == 'paused' else DownloadJobStatus.queued.value
        eta_seconds = None
        speed_bps = 0
    else:
        is_moving = bool(status.get('is_moving')) and not bool(status.get('is_complete'))
        is_repairing = bool(status.get('is_repairing')) and not bool(status.get('is_complete'))
        is_unpacking = bool(status.get('is_unpacking')) and not bool(status.get('is_complete'))
        if is_moving:
            expected_status = DownloadJobStatus.moving.value
        elif is_repairing:
            expected_status = DownloadJobStatus.repairing.value
            if progress == 0 and int(dj.progress_percent or 0) > 0:
                progress = int(dj.progress_percent or 0)
        elif is_unpacking:
            expected_status = DownloadJobStatus.unpacking.value
            if progress == 0 and int(dj.progress_percent or 0) > 0:
                progress = int(dj.progress_percent or 0)
        else:
            expected_status = DownloadJobStatus.downloading.value

    if (
        dj.status != expected_status
        or int(dj.progress_percent or 0) != progress
        or dj.eta_seconds != eta_seconds
        or dj.download_speed_bps != speed_bps
        or not dj.progress_observed
    ):
        dj.status = expected_status
        dj.progress_percent = progress
        dj.eta_seconds = eta_seconds
        dj.download_speed_bps = speed_bps
        dj.progress_observed = True
        db.commit()
        db.refresh(dj)
        _publish_download_job(dj, client_queue_position=status.get('client_queue_position'))
        return True
    return False


def _link_completed_downloads_to_waiting_jobs(db: Session) -> int:
    """Remove waiting encode placeholders once the download import is complete.

    Download-enabled libraries create an encode queue row as an orchestration
    placeholder. When the download path succeeds and the file is imported, that
    placeholder should disappear rather than creating an "encoded complete"
    history record.
    """
    terminal_waiting_statuses = ('queued', 'paused', 'paused_schedule', 'interrupted')
    active_encode_statuses = ('starting', 'preflight', 'running', 'aborting')
    completed_downloads = (
        db.query(DownloadJob)
        .filter(
            DownloadJob.status == DownloadJobStatus.complete.value,
            DownloadJob.imported_file_path.isnot(None),
        )
        .all()
    )
    if not completed_downloads:
        return 0

    removed_job_ids: list[int] = []
    cancel_requested_job_ids: list[int] = []
    for dj in completed_downloads:
        waiting_jobs = (
            db.query(Job)
            .filter(
                Job.input_path == dj.source_file_path,
                Job.library_id == dj.library_id,
                Job.status.in_(terminal_waiting_statuses),
            )
            .all()
        )
        for job in waiting_jobs:
            removed_job_ids.append(job.id)
            db.delete(job)
        active_jobs = (
            db.query(Job)
            .filter(
                Job.input_path == dj.source_file_path,
                Job.library_id == dj.library_id,
                Job.status.in_(active_encode_statuses),
            )
            .all()
        )
        for job in active_jobs:
            stop_active_ffmpeg(job.id)
            job.cancel_requested = True
            job.error_message = 'Cancelled: completed download imported'
            if job.status in {'starting', 'preflight', 'running'}:
                job.status = 'aborting'
                job.completed_at = None
            cancel_requested_job_ids.append(job.id)

    if not removed_job_ids and not cancel_requested_job_ids:
        return 0

    db.commit()
    for job_id in removed_job_ids:
        broker.publish_system_event('job_removed', job_id=job_id)
    for job_id in cancel_requested_job_ids:
        broker.publish_system_event('job_aborted', job_id=job_id)
    logger.info(
        'Resolved completed-download placeholder conflicts: removed=%s cancel_requested=%s',
        len(removed_job_ids),
        len(cancel_requested_job_ids),
    )
    return len(removed_job_ids) + len(cancel_requested_job_ids)


def _recover_completed_root_for_waiting_queue_jobs(
    db: Session,
    qbt,
    sab,
    qbt_completed_root: str | None,
) -> int:
    """Adopt completed qBit artifacts for queued download-enabled encode jobs.

    This handles restarts/data-gaps where an encode Job exists but its DownloadJob
    row is missing or never persisted.
    """
    if not getattr(qbt, 'enabled', False) or not qbt_completed_root:
        return 0

    waiting_statuses = ('queued', 'paused', 'starting', 'preflight')
    queue_rows = (
        db.query(Job, Library, LibraryProfile)
        .join(Library, Job.library_id == Library.id)
        .join(LibraryProfile, LibraryProfile.library_id == Library.id)
        .filter(
            Job.status.in_(waiting_statuses),
            LibraryProfile.download_enabled.is_(True),
        )
        .all()
    )

    adopted = 0
    for job, library, profile in queue_rows:
        if not job.source_path:
            continue
        if download_job_exists_for_source(db, job.source_path, library_id=library.id):
            logger.info(
                'Queue adoption: skipping source %r because an active/complete download job already exists',
                job.source_path,
            )
            continue

        probe = DownloadJob(
            library_id=library.id,
            source_file_path=job.source_path,
            release_name=None,
            client_type='qbittorrent',
            status=DownloadJobStatus.downloading.value,
        )
        completed_match = _find_completed_download_match(probe, qbt_completed_root)
        if not completed_match:
            continue

        completed_name = Path(completed_match).name
        if not _release_title_matches_profile(completed_name, profile):
            logger.info(
                'Queue adoption: source %r matched completed path %r but failed profile check',
                job.source_path,
                completed_name,
            )
            continue

        dj = DownloadJob(
            library_id=library.id,
            source_file_path=job.source_path,
            release_name=completed_name,
            client_type='qbittorrent',
            status=DownloadJobStatus.downloading.value,
        )
        db.add(dj)
        db.commit()
        db.refresh(dj)

        logger.info(
            'Queue adoption: created download job %s for queued job %s from completed path %r',
            dj.id,
            job.id,
            completed_match,
        )
        _import_file(db, dj, completed_match, library, profile, qbt, sab)
        adopted += 1

    if adopted:
        logger.info('Queue adoption: imported %s completed artifact(s) for waiting queue jobs', adopted)
    return adopted


def recover_completed_artifact_for_source(
    db: Session,
    source_path: str,
    library: Library | None,
    profile: LibraryProfile | None,
    *,
    queue_job_id: int | None = None,
) -> bool:
    """Import a completed client artifact for a single source if present."""
    if library is None or profile is None or not getattr(profile, 'download_enabled', False):
        return False
    if not source_path:
        return False
    if download_job_exists_for_source(db, source_path, library_id=library.id):
        return False

    existing_output = _skip_policy_existing_output(source_path, profile)
    if existing_output is not None:
        _log_existing_output_skip(source_path, existing_output)
        return True

    qbt = download_client_service.get_or_create_qbt_settings(db)
    sab = download_client_service.get_or_create_sab_settings(db)

    if getattr(qbt, 'enabled', False):
        qbt_completed_root = download_client_service.get_qbt_default_save_path(qbt)
        if qbt_completed_root:
            probe = DownloadJob(
                library_id=library.id,
                source_file_path=source_path,
                release_name=None,
                client_type='qbittorrent',
                status=DownloadJobStatus.downloading.value,
            )
            completed_match = _find_completed_download_match(probe, qbt_completed_root)
            if completed_match:
                completed_name = Path(completed_match).name
                if _release_title_matches_profile(completed_name, profile):
                    dj = DownloadJob(
                        library_id=library.id,
                        source_file_path=source_path,
                        release_name=completed_name,
                        client_type='qbittorrent',
                        status=DownloadJobStatus.downloading.value,
                    )
                    db.add(dj)
                    db.commit()
                    db.refresh(dj)
                    logger.info(
                        'Completed-artifact recovery: created download job %s for source %r'
                        ' (queue_job_id=%s) from completed path %r',
                        dj.id,
                        source_path,
                        queue_job_id,
                        completed_match,
                    )
                    _import_file(db, dj, completed_match, library, profile, qbt, sab)
                    return True
                logger.info(
                    'Completed-artifact recovery: source %r matched completed path %r but failed profile check',
                    source_path,
                    completed_name,
                )

    if getattr(sab, 'enabled', False):
        probe = DownloadJob(
            library_id=library.id,
            source_file_path=source_path,
            release_name=None,
            client_type='sabnzbd',
            status=DownloadJobStatus.downloading.value,
        )
        keys = _build_completed_root_match_keys(probe)
        if not keys:
            return False

        completed_items = download_client_service.get_sab_completed_history_items(sab)
        expected_edition = _expected_movie_edition(source_path)
        for item in completed_items:
            name = str(item.get('name') or '')
            name_key = _normalize_release_key(name)
            if not name_key or not _release_matches_edition(name, expected_edition):
                continue
            if not any(k and (k in name_key or name_key in k) for k in keys):
                continue
            if not _release_title_matches_profile(name, profile):
                logger.info(
                    'Completed-artifact recovery: source %r matched completed SAB history %r but failed profile check',
                    source_path,
                    name,
                )
                return False

            save_path = str(item.get('save_path') or '').strip()
            nzo_id = str(item.get('nzo_id') or '').strip()
            if not save_path or not nzo_id:
                return False

            dj = DownloadJob(
                library_id=library.id,
                source_file_path=source_path,
                release_name=name,
                download_hash=nzo_id,
                client_type='sabnzbd',
                status=DownloadJobStatus.downloading.value,
            )
            db.add(dj)
            db.commit()
            db.refresh(dj)
            logger.info(
                'Completed-artifact recovery: created download job %s for source %r'
                ' (queue_job_id=%s) from SAB history %r',
                dj.id,
                source_path,
                queue_job_id,
                name,
            )
            _import_file(db, dj, save_path, library, profile, qbt, sab)
            return True

    return False


def recover_completed_artifact_for_queue_job(
    db: Session,
    job: Job,
    library: Library | None,
    profile: LibraryProfile | None,
) -> bool:
    """Import a completed client artifact for a single queued download-enabled job."""
    return recover_completed_artifact_for_source(
        db,
        job.source_path or '',
        library,
        profile,
        queue_job_id=job.id,
    )


def _recover_sab_completed_for_waiting_queue_jobs(
    db: Session,
    qbt,
    sab,
) -> int:
    """Adopt completed SAB history entries for queued download-enabled encode jobs."""
    if not getattr(sab, 'enabled', False):
        return 0

    completed_items = download_client_service.get_sab_completed_history_items(sab)
    if not completed_items:
        return 0

    waiting_statuses = ('queued', 'paused', 'starting', 'preflight')
    queue_rows = (
        db.query(Job, Library, LibraryProfile)
        .join(Library, Job.library_id == Library.id)
        .join(LibraryProfile, LibraryProfile.library_id == Library.id)
        .filter(
            Job.status.in_(waiting_statuses),
            LibraryProfile.download_enabled.is_(True),
        )
        .all()
    )

    adopted = 0
    for job, library, profile in queue_rows:
        if not job.source_path:
            continue
        if download_job_exists_for_source(db, job.source_path, library_id=library.id):
            logger.info(
                'SAB queue adoption: skipping source %r because an active/complete download job already exists',
                job.source_path,
            )
            continue

        probe = DownloadJob(
            library_id=library.id,
            source_file_path=job.source_path,
            release_name=None,
            client_type='sabnzbd',
            status=DownloadJobStatus.downloading.value,
        )
        keys = _build_completed_root_match_keys(probe)
        if not keys:
            continue

        matched_item = None
        expected_edition = _expected_movie_edition(probe.source_file_path)
        for item in completed_items:
            name = str(item.get('name') or '')
            name_key = _normalize_release_key(name)
            if not name_key or not _release_matches_edition(name, expected_edition):
                continue
            if any(k and (k in name_key or name_key in k) for k in keys):
                matched_item = item
                break
        if not matched_item:
            continue

        matched_name = str(matched_item.get('name') or '')
        if not _release_title_matches_profile(matched_name, profile):
            logger.info(
                'SAB queue adoption: source %r matched completed history %r but failed profile check',
                job.source_path,
                matched_name,
            )
            continue

        save_path = str(matched_item.get('save_path') or '').strip()
        nzo_id = str(matched_item.get('nzo_id') or '').strip()
        if not save_path or not nzo_id:
            continue

        dj = DownloadJob(
            library_id=library.id,
            source_file_path=job.source_path,
            release_name=matched_name,
            download_hash=nzo_id,
            client_type='sabnzbd',
            status=DownloadJobStatus.downloading.value,
        )
        db.add(dj)
        db.commit()
        db.refresh(dj)

        logger.info(
            'SAB queue adoption: created download job %s for queued job %s from history item %r',
            dj.id,
            job.id,
            matched_name,
        )
        _import_file(db, dj, save_path, library, profile, qbt, sab)
        adopted += 1

    if adopted:
        logger.info('SAB queue adoption: imported %s completed artifact(s) for waiting queue jobs', adopted)
    return adopted


def _recover_sab_completed_for_existing_download_jobs(
    db: Session,
    qbt,
    sab,
    *,
    context: str = 'recovery',
) -> int:
    """Import completed SAB history entries into existing unimported DownloadJobs."""
    if not getattr(sab, 'enabled', False):
        return 0

    completed_items = download_client_service.get_sab_completed_history_items(sab)
    if not completed_items:
        return 0

    candidate_rows = (
        db.query(DownloadJob, Library, LibraryProfile)
        .join(Library, DownloadJob.library_id == Library.id)
        .join(LibraryProfile, LibraryProfile.library_id == Library.id)
        .filter(
            DownloadJob.imported_file_path.is_(None),
            DownloadJob.status != DownloadJobStatus.complete.value,
            DownloadJob.status != DownloadJobStatus.importing.value,
            DownloadJob.status != DownloadJobStatus.needs_review.value,
            DownloadJob.status != DownloadJobStatus.pending.value,
        )
        .all()
    )
    if not candidate_rows:
        return 0

    imported = 0
    for dj, library, profile in candidate_rows:
        if _download_attempts_are_closed(dj):
            continue
        # Respect explicit qBit jobs.  Unknown client_type can still be adopted.
        if dj.client_type and dj.client_type != 'sabnzbd':
            continue

        keys = _build_completed_root_match_keys(dj)
        if not keys:
            continue

        matched_idx = None
        matched_item = None
        expected_edition = _expected_movie_edition(dj.source_file_path)
        for idx, item in enumerate(completed_items):
            name = str(item.get('name') or '')
            name_key = _normalize_release_key(name)
            if not name_key or not _release_matches_edition(name, expected_edition):
                continue
            if any(k and (k in name_key or name_key in k) for k in keys):
                matched_idx = idx
                matched_item = item
                break
        if matched_item is None:
            continue

        matched_name = str(matched_item.get('name') or '')
        if not _release_title_matches_profile(matched_name, profile):
            logger.info(
                'SAB %s: download job %s matched completed history %r but failed profile check',
                context,
                dj.id,
                matched_name,
            )
            continue

        save_path = str(matched_item.get('save_path') or '').strip()
        nzo_id = str(matched_item.get('nzo_id') or '').strip()
        if not save_path or not nzo_id:
            continue

        dj.client_type = 'sabnzbd'
        dj.download_hash = nzo_id
        dj.release_name = matched_name
        dj.status = DownloadJobStatus.downloading.value
        dj.error_message = None
        db.commit()
        db.refresh(dj)

        logger.info(
            'SAB %s: importing existing download job %s from completed history %r',
            context,
            dj.id,
            matched_name,
        )
        _import_file(db, dj, save_path, library, profile, qbt, sab)
        imported += 1

        if matched_idx is not None:
            completed_items.pop(matched_idx)

    if imported:
        logger.info('SAB %s: imported %s completed history item(s) into existing download jobs', context, imported)
    return imported


# ─────────────────────────────────────────────────────────────────────────────
# Quality profile helpers
# ─────────────────────────────────────────────────────────────────────────────



def _normalize_release_title(title: str) -> str:
    """Normalize separators and case for quality token matching."""
    return re.sub(r'[._-]+', ' ', title or '').lower()


def _classify_release_quality(title: str) -> str | None:
    """Classify a release title into one of our quality profile buckets."""
    normalized = _normalize_release_title(title)

    has_remux = bool(re.search(r'\b(remux|bdremux)\b', normalized))
    has_web_dl = bool(
        re.search(
            r'\b(web\s?dl|webdl)\b|\b(amzn|nf|dsnp|atvp|hmax|hulu|itunes)\b',
            normalized,
        )
    )
    has_webrip = bool(re.search(r'\b(web\s?rip|webrip|webcap)\b', normalized))
    has_bluray = bool(re.search(r'\b(blu\s?ray|bdrip|bd\s?rip|brrip)\b', normalized))
    has_hdtv = bool(re.search(r'\b(hdtv|pdtv|dsr)\b', normalized))

    # Explicit conflict handling for mixed tags.
    if has_remux and (has_web_dl or has_webrip or has_bluray or has_hdtv):
        return DownloadQualityProfileEnum.remux.value
    if has_web_dl and has_webrip:
        return DownloadQualityProfileEnum.web_dl.value

    if has_remux:
        return DownloadQualityProfileEnum.remux.value
    if has_web_dl:
        return DownloadQualityProfileEnum.web_dl.value
    if has_webrip:
        return DownloadQualityProfileEnum.webrip.value
    if has_bluray:
        return DownloadQualityProfileEnum.bluray.value
    if has_hdtv:
        return DownloadQualityProfileEnum.hdtv.value
    return None


def _classify_release_quality_from_release(release: dict) -> str | None:
    """Classify quality using both the title and any structured quality fields."""
    title_quality = _classify_release_quality(str(release.get('title', '') or ''))
    if title_quality:
        return title_quality

    structured_candidates: list[str] = []
    for key in ('quality', 'qualityName', 'source'):
        value = release.get(key)
        if isinstance(value, str):
            structured_candidates.append(value)
        elif isinstance(value, dict):
            for nested_key in ('name', 'quality', 'source'):
                nested = value.get(nested_key)
                if isinstance(nested, str):
                    structured_candidates.append(nested)

    for candidate in structured_candidates:
        parsed = _classify_release_quality(candidate)
        if parsed:
            return parsed

    return None


def _quality_profile_value(profile: LibraryProfile) -> str:
    raw = getattr(profile, 'download_quality_profile', DownloadQualityProfileEnum.any)
    if isinstance(raw, DownloadQualityProfileEnum):
        return raw.value
    text = str(raw or DownloadQualityProfileEnum.any.value).strip().lower()
    aliases = {
        'webdl': DownloadQualityProfileEnum.web_dl.value,
        'web-dl': DownloadQualityProfileEnum.web_dl.value,
        'web dl': DownloadQualityProfileEnum.web_dl.value,
        'any': DownloadQualityProfileEnum.any.value,
        'remux': DownloadQualityProfileEnum.remux.value,
        'webrip': DownloadQualityProfileEnum.webrip.value,
        'bluray': DownloadQualityProfileEnum.bluray.value,
        'hdtv': DownloadQualityProfileEnum.hdtv.value,
    }
    normalized = aliases.get(text, text)
    if normalized not in {item.value for item in DownloadQualityProfileEnum}:
        logger.warning(
            'Unknown download_quality_profile=%r; defaulting to %r',
            raw,
            DownloadQualityProfileEnum.any.value,
        )
        return DownloadQualityProfileEnum.any.value
    return normalized


def _coerce_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value or '').strip().lower()
    if text in {'1', 'true', 'yes', 'on'}:
        return True
    if text in {'0', 'false', 'no', 'off', ''}:
        return False
    return bool(value)


def _release_matches_target_resolution(release: dict, target_resolution: int) -> bool:
    title_lower = str(release.get('title', '') or '').lower()
    target = int(target_resolution)

    if f'{target}p' in title_lower:
        return True
    if target == 2160 and '4k' in title_lower:
        return True
    if re.search(rf'\b\d{{3,4}}x{target}\b', title_lower):
        return True
    for key in ('resolution', 'quality'):
        value = release.get(key)
        if isinstance(value, str):
            value_lower = value.lower()
            if f'{target}p' in value_lower or (target == 2160 and '4k' in value_lower):
                return True
        elif isinstance(value, dict):
            nested_resolution = value.get('resolution')
            if isinstance(nested_resolution, int) and nested_resolution == target:
                return True
            nested_name = value.get('name')
            if isinstance(nested_name, str):
                nested_name_lower = nested_name.lower()
                if f'{target}p' in nested_name_lower or (target == 2160 and '4k' in nested_name_lower):
                    return True

    return False


def _profile_codec_value(profile: LibraryProfile) -> str:
    raw = getattr(profile, 'codec', 'hevc')
    value = getattr(raw, 'value', raw)
    return str(value or 'hevc').strip().lower()


def _profile_av1_fallback_codec_value(profile: LibraryProfile) -> str | None:
    raw = getattr(profile, 'av1_fallback_codec', None)
    value = getattr(raw, 'value', raw)
    normalized = str(value or '').strip().lower()
    return normalized or None


def _download_codec_value(profile: LibraryProfile) -> str:
    raw = getattr(profile, 'download_codec', None)
    value = getattr(raw, 'value', raw)
    normalized = str(value or '').strip().lower()
    return normalized or _profile_codec_value(profile)


def _download_fallback_codec_value(profile: LibraryProfile) -> str | None:
    raw = getattr(profile, 'download_fallback_codec', None)
    value = getattr(raw, 'value', raw)
    normalized = str(value or '').strip().lower()
    return normalized or None


def _allowed_download_codecs(profile: LibraryProfile) -> set[str]:
    target_codec = _download_codec_value(profile)
    allowed = {target_codec}
    if target_codec == 'av1':
        fallback_codec = _profile_av1_fallback_codec_value(profile)
        if fallback_codec and fallback_codec != 'av1':
            allowed.add(fallback_codec)
    download_fallback_codec = _download_fallback_codec_value(profile)
    if download_fallback_codec and download_fallback_codec != target_codec:
        allowed.add(download_fallback_codec)
    return allowed


def _detect_release_codecs(release: dict) -> set[str]:
    """
    Best-effort codec detection from release metadata/title.
    Returns an empty set when no codec token is detectable.
    """
    candidates: list[str] = [str(release.get('title', '') or '')]
    for key in ('codec', 'videoCodec'):
        value = release.get(key)
        if isinstance(value, str):
            candidates.append(value)
        elif isinstance(value, dict):
            for nested_key in ('name', 'codec', 'videoCodec'):
                nested = value.get(nested_key)
                if isinstance(nested, str):
                    candidates.append(nested)
    for key in ('quality', 'qualityName', 'source'):
        value = release.get(key)
        if isinstance(value, str):
            candidates.append(value)
        elif isinstance(value, dict):
            for nested_key in ('name', 'quality', 'source'):
                nested = value.get(nested_key)
                if isinstance(nested, str):
                    candidates.append(nested)

    detected: set[str] = set()
    for text in candidates:
        normalized = _normalize_release_title(text)
        if re.search(r'\b(av1|av01|svtav1)\b', normalized):
            detected.add('av1')
        if re.search(r'\b(hevc|x265)\b|\bh\s*265\b', normalized):
            detected.add('hevc')
        if re.search(r'\b(h264|x264|avc)\b|\bh\s*264\b', normalized):
            detected.add('h264')
    return detected


# ─────────────────────────────────────────────────────────────────────────────
# Search query construction
# ─────────────────────────────────────────────────────────────────────────────

def _build_search_query(
    source_path: str,
    profile: LibraryProfile,
    *,
    include_resolution: bool | None = None,
) -> str:
    title, year = _extract_source_title_and_year(source_path)
    if include_resolution is None:
        include_resolution = _infer_search_categories(source_path) != [2000]
    resolution = f"{profile.target_resolution}p" if include_resolution else ''
    # Quality term is intentionally excluded from the Prowlarr search so that
    # broad indexer results are returned.  Client-side filtering in
    # _select_best_release() then applies the exact quality class match.
    # Including the quality keyword in the search would silently exclude valid
    # releases when indexers use non-standard naming (e.g. "WEB.DL" instead of
    # "WEB-DL"), producing zero results even when good releases exist.
    return ' '.join(filter(None, [title, str(year) if year else '', resolution]))


def _strip_bracketed_metadata(value: str) -> str:
    cleaned = re.sub(r'\{[^}]*\}', ' ', value or '')
    cleaned = re.sub(r'\[[^\]]*\]', ' ', cleaned)
    cleaned = re.sub(r'\([^)]*(?:imdb|tmdb|tvdb|tvmaze|trakt|rid)[^)]*\)', ' ', cleaned, flags=re.IGNORECASE)
    return re.sub(r'\s+', ' ', cleaned).strip()


def _extract_tagged_ids(source_path: str) -> dict[str, str]:
    normalized = str(source_path or '')
    patterns = {
        'imdbid': r'\bimdb[-_: ]?(tt\d{5,12})\b',
        'tmdbid': r'\btmdb[-_: ]?(\d+)\b',
        'tvdbid': r'\btvdb[-_: ]?(\d+)\b',
        'tvmazeid': r'\btvmaze[-_: ]?(\d+)\b',
        'rid': r'\brid[-_: ]?(\d+)\b',
    }
    extracted: dict[str, str] = {}
    for key, pattern in patterns.items():
        match = re.search(pattern, normalized, flags=re.IGNORECASE)
        if match:
            extracted[key] = match.group(1)
    return extracted


def _format_prowlarr_token(field: str, value: object) -> str:
    field_map = {
        'imdbid': 'ImdbId',
        'tmdbid': 'TmdbId',
        'tvdbid': 'TvdbId',
        'tvmazeid': 'TvMazeId',
        'rid': 'Rid',
        'season': 'Season',
        'episode': 'Episode',
        'year': 'Year',
    }
    return f'{{{field_map.get(field, field)}:{value}}}'


def _extract_tv_episode_details(source_path: str) -> dict[str, object]:
    stem = _strip_bracketed_metadata(Path(source_path or '').stem)
    clean_stem = re.sub(r'[._-]+', ' ', stem)
    clean_stem = re.sub(r'\s+', ' ', clean_stem).strip()
    season: int | None = None
    episode: int | None = None
    title = clean_stem

    match = re.search(r'\bS(?P<season>\d{1,2})E(?P<episode>\d{1,3})\b', clean_stem, flags=re.IGNORECASE)
    if match is None:
        match = re.search(r'\b(?P<season>\d{1,2})x(?P<episode>\d{1,3})\b', clean_stem, flags=re.IGNORECASE)

    if match is not None:
        season = int(match.group('season'))
        episode = int(match.group('episode'))
        title = re.sub(r'[\s()\[\]{}._-]+$', '', clean_stem[:match.start()]).strip()
    else:
        season_dir_match = re.search(r'[\\/]+Season\s*(\d+)\b', str(source_path or ''), flags=re.IGNORECASE)
        episode_match = re.search(r'\bEpisode\s*(\d{1,3})\b', clean_stem, flags=re.IGNORECASE)
        if season_dir_match and episode_match:
            season = int(season_dir_match.group(1))
            episode = int(episode_match.group(1))
            title = re.sub(r'[\s()\[\]{}._-]+$', '', clean_stem[:episode_match.start()]).strip()

    year_match = re.search(r'\b(19|20)\d{2}\b', _strip_bracketed_metadata(str(source_path or '')))
    year = int(year_match.group(0)) if year_match else None

    return {
        'title': title.strip(),
        'season': season,
        'episode': episode,
        'year': year,
        'ids': _extract_tagged_ids(source_path),
    }


def _build_prowlarr_query(
    source_path: str,
    profile: LibraryProfile,
    *,
    include_profile_hints: bool = False,
) -> dict[str, object]:
    categories = _infer_search_categories(source_path)
    base_query = _build_search_query(source_path, profile)
    query = _build_second_pass_search_query(source_path, profile) if include_profile_hints else base_query

    if categories == [5000]:
        details = _extract_tv_episode_details(source_path)
        season = details.get('season')
        episode = details.get('episode')
        title = str(details.get('title') or '').strip()
        if isinstance(season, int) and isinstance(episode, int) and title:
            ids = details.get('ids') if isinstance(details.get('ids'), dict) else {}
            year = details.get('year')
            query_terms = [title, f'{profile.target_resolution}p']
            if include_profile_hints:
                query_terms.extend(_quality_hint_tokens(profile))
                query_terms.extend(_codec_hint_tokens(profile))
                query_terms.extend(_hdr_hint_tokens(profile))

            token_parts: list[str] = []
            for key in ('imdbid', 'rid', 'tvdbid', 'tmdbid', 'tvmazeid'):
                value = ids.get(key) if isinstance(ids, dict) else None
                if value:
                    token_parts.append(_format_prowlarr_token(key, value))
            token_parts.append(_format_prowlarr_token('season', season))
            token_parts.append(_format_prowlarr_token('episode', episode))
            if isinstance(year, int):
                token_parts.append(_format_prowlarr_token('year', year))

            return {
                'query': f'{" ".join(dict.fromkeys(filter(None, query_terms)))} {"".join(token_parts)}'.strip(),
                'categories': categories,
                'search_type': 'tvsearch',
            }

    if categories == [2000]:
        ids = _extract_tagged_ids(source_path)
        year = _extract_source_title_and_year(source_path)[1]
        token_parts = []
        query_prefix = query

        imdb_id = ids.get('imdbid')
        tmdb_id = ids.get('tmdbid')
        if imdb_id:
            query_prefix = ''
            token_parts.append(_format_prowlarr_token('imdbid', imdb_id))
        elif tmdb_id:
            query_prefix = ''
            token_parts.append(_format_prowlarr_token('tmdbid', tmdb_id))

        if not token_parts:
            if tmdb_id:
                token_parts.append(_format_prowlarr_token('tmdbid', tmdb_id))
            if isinstance(year, int):
                token_parts.append(_format_prowlarr_token('year', year))
        elif not imdb_id and isinstance(year, int):
            token_parts.append(_format_prowlarr_token('year', year))

        if token_parts:
            return {
                'query': f'{query_prefix} {"".join(token_parts)}'.strip(),
                'categories': categories,
                'search_type': 'movie',
            }

    return {'query': query, 'categories': categories, 'search_type': None}


def _build_generic_tv_search_query(
    source_path: str,
    profile: LibraryProfile,
    *,
    include_profile_hints: bool = False,
) -> dict[str, object]:
    details = _extract_tv_episode_details(source_path)
    title = str(details.get('title') or '').strip()
    season = details.get('season')
    episode = details.get('episode')
    year = details.get('year')
    if not title or not isinstance(season, int) or not isinstance(episode, int):
        base_query = _build_second_pass_search_query(source_path, profile) if include_profile_hints else _build_search_query(source_path, profile)
        return {'query': base_query, 'categories': [5000], 'search_type': None}

    query_terms = [title]
    if isinstance(year, int):
        query_terms.append(str(year))
    query_terms.append(f'S{season:02d}E{episode:02d}')
    query_terms.append(f'{profile.target_resolution}p')

    if include_profile_hints:
        query_terms.extend(_quality_hint_tokens(profile))
        query_terms.extend(_codec_hint_tokens(profile))
        query_terms.extend(_hdr_hint_tokens(profile))

    return {
        'query': ' '.join(filter(None, query_terms)),
        'categories': [5000],
        'search_type': None,
    }


def _build_generic_movie_search_query(
    source_path: str,
    profile: LibraryProfile,
    *,
    include_profile_hints: bool = False,
) -> dict[str, object]:
    title, _year = _extract_source_title_and_year(source_path)
    title = str(title or '').strip()
    if not title:
        base_query = _build_second_pass_search_query(source_path, profile) if include_profile_hints else _build_search_query(source_path, profile)
        return {'query': base_query, 'categories': [2000], 'search_type': None}

    query_terms = [title, f'{profile.target_resolution}p']
    if include_profile_hints:
        query_terms.extend(_quality_hint_tokens(profile))
        query_terms.extend(_codec_hint_tokens(profile))
        query_terms.extend(_hdr_hint_tokens(profile))

    return {
        'query': ' '.join(filter(None, query_terms)),
        'categories': [2000],
        'search_type': None,
    }


def _quality_hint_tokens(profile: LibraryProfile) -> list[str]:
    quality_val = _quality_profile_value(profile)
    if quality_val == DownloadQualityProfileEnum.web_dl.value:
        return ['WEB-DL']
    if quality_val == DownloadQualityProfileEnum.webrip.value:
        return ['WEBRip']
    if quality_val == DownloadQualityProfileEnum.bluray.value:
        return ['BluRay']
    if quality_val == DownloadQualityProfileEnum.remux.value:
        return ['REMUX']
    if quality_val == DownloadQualityProfileEnum.hdtv.value:
        return ['HDTV']
    return []


def _codec_hint_tokens(profile: LibraryProfile) -> list[str]:
    codec = _download_codec_value(profile)
    if codec == 'hevc':
        return ['HEVC']
    if codec == 'av1':
        return ['AV1']
    if codec == 'h264':
        return ['H264']
    return []


def _hdr_hint_tokens(profile: LibraryProfile) -> list[str]:
    tone_map_hdr = _coerce_bool(getattr(profile, 'tone_map_hdr', False))
    if tone_map_hdr:
        return ['SDR']
    return []


def _build_second_pass_search_query(source_path: str, profile: LibraryProfile) -> str:
    base = _build_search_query(source_path, profile)
    tokens = [base]
    tokens.extend(_quality_hint_tokens(profile))
    tokens.extend(_codec_hint_tokens(profile))
    tokens.extend(_hdr_hint_tokens(profile))
    return ' '.join(filter(None, tokens))


def _infer_search_categories(source_path: str) -> list[int] | None:
    normalized_path = re.sub(r'[._-]+', ' ', str(source_path or '')).lower()
    tv_patterns = (
        r'\bs\d{1,2}e\d{1,3}\b',
        r'\b\d{1,2}x\d{1,3}\b',
        r'\bseason\s*\d+\b',
        r'\bepisode\s*\d+\b',
        r'/season\s*\d+\b',
        r'/series\b',
    )
    if any(re.search(pattern, normalized_path) for pattern in tv_patterns):
        return [5000]

    stem = Path(source_path or '').stem
    clean_stem = re.sub(r'[._-]+', ' ', stem)
    if re.search(r'\b(19|20)\d{2}\b', clean_stem):
        return [2000]

    return None


def _search_passes_for_job(dj: DownloadJob, profile: LibraryProfile) -> list[dict[str, object]]:
    base_search = _build_prowlarr_query(dj.source_file_path, profile, include_profile_hints=False)
    hinted_search = _build_prowlarr_query(dj.source_file_path, profile, include_profile_hints=True)

    search_passes: list[dict[str, object]] = [
        {'name': 'broad', **base_search}
    ]
    if hinted_search.get('query') != base_search.get('query'):
        search_passes.append({'name': 'profile_hint', **hinted_search})

    if base_search.get('categories') == [5000] and base_search.get('search_type') == 'tvsearch':
        generic_tv_search = _build_generic_tv_search_query(dj.source_file_path, profile, include_profile_hints=False)
        if generic_tv_search.get('query') != base_search.get('query'):
            search_passes.append({'name': 'title_fallback', **generic_tv_search})

        generic_tv_hinted_search = _build_generic_tv_search_query(dj.source_file_path, profile, include_profile_hints=True)
        if generic_tv_hinted_search.get('query') not in {base_search.get('query'), hinted_search.get('query'), generic_tv_search.get('query')}:
            search_passes.append({'name': 'title_fallback_profile_hint', **generic_tv_hinted_search})
    elif base_search.get('categories') == [2000]:
        generic_movie_search = _build_generic_movie_search_query(dj.source_file_path, profile, include_profile_hints=False)
        if generic_movie_search.get('query') not in {base_search.get('query'), hinted_search.get('query')}:
            search_passes.append({'name': 'title_fallback', **generic_movie_search})

        generic_movie_hinted_search = _build_generic_movie_search_query(dj.source_file_path, profile, include_profile_hints=True)
        if generic_movie_hinted_search.get('query') not in {
            base_search.get('query'),
            hinted_search.get('query'),
            generic_movie_search.get('query'),
        }:
            search_passes.append({'name': 'title_fallback_profile_hint', **generic_movie_hinted_search})

    if base_search.get('categories') != [5000] and (editions := movie_path_edition(dj.source_file_path)):
        title, year = _extract_source_title_and_year(dj.source_file_path)
        edition_queries = [editions]
        if 'uncut' in editions:
            edition_queries.append((editions - {'uncut'}) | {'uncensored'})
        for labels in edition_queries:
            query = ' '.join([title, *([str(year)] if year else []), *sorted(labels), f'{profile.target_resolution}p'])
            search_passes.append({'name': 'edition', 'query': query, 'categories': [2000], 'search_type': None})
    return search_passes


def _source_year_position(clean_stem: str) -> tuple[int | None, int | None]:
    """Locate the release year in a file name; returns (position, year).

    A title can itself be or contain a year ("1917 (2019)", "Blade Runner
    2049 (2017)", "Wonder Woman 1984 2020"). The year in parentheses wins.
    Otherwise it is the first year that does not start the name, unless
    another year follows it directly: then the first belongs to the title.
    A later year after other words is a remaster date ("1982 Remastered 2007").
    """
    paren_match = re.search(r'\(((?:19|20)\d{2})\)', clean_stem)
    if paren_match and clean_stem[:paren_match.start()].strip():
        return paren_match.start(1), int(paren_match.group(1))
    matches = [
        match
        for match in re.finditer(r'\b(?:19|20)\d{2}\b', clean_stem)
        if clean_stem[:match.start()].strip(' ([{')
    ]
    if not matches:
        return None, None
    chosen = matches[0]
    for following in matches[1:]:
        if clean_stem[chosen.end():following.start()].strip(' ._-'):
            break
        chosen = following
    return chosen.start(), int(chosen.group(0))


def _extract_source_title_and_year(source_path: str) -> tuple[str, int | None]:
    stem = Path(source_path or '').stem
    clean = re.sub(r'[._]', ' ', stem)
    year_start, year = _source_year_position(clean)
    if year_start is not None:
        title = re.sub(r'[\s()\[\]{}._-]+$', '', clean[:year_start]).strip()
    else:
        title = clean.strip()
    if _infer_search_categories(source_path) != [5000]:
        base_title, editions = split_movie_edition(stem)
        if editions:
            title = base_title
    return title, year


def _fold_title_for_matching(value: str, *, split_apostrophes: bool = False) -> str:
    """Normalize a title so spelling variants of one title compare equal.

    Accents are folded ("Amélie" = "Amelie") and dotted acronyms joined
    ("S.H.I.E.L.D." = "SHIELD", "9-1-1" = "911"). Apostrophes are dropped
    ("Schindler's" = "Schindlers") or, with ``split_apostrophes``, treated as
    a separator ("Don.t.Look.Up"); release names use both forms.
    """
    text = unicodedata.normalize('NFKD', str(value or ''))
    text = ''.join(char for char in text if not unicodedata.combining(char))
    text = re.sub(r"['\u2018\u2019\u02bc`\u00b4]", ' ' if split_apostrophes else '', text)
    text = re.sub(r'\s+', ' ', _normalize_release_title(text))
    return re.sub(r'\b[a-z0-9](?: [a-z0-9])+\b', lambda match: match.group(0).replace(' ', ''), text)


def _title_tokens_for_matching(value: str, *, split_apostrophes: bool = False) -> list[str]:
    normalized = _fold_title_for_matching(value, split_apostrophes=split_apostrophes)
    raw_tokens = re.findall(r'[a-z0-9]+', normalized)
    stopwords = {'the', 'a', 'an', 'and', 'movie'}
    tokens = [token for token in raw_tokens if len(token) > 2 and token not in stopwords]

    # Preserve sequel markers so "Part One" / "Part Two" style titles can be
    # distinguished even though short numerals are usually dropped.
    sequel_markers = re.findall(r'\b(?:part|pt)\s*([0-9ivx]+)\b', normalized)
    for marker in sequel_markers:
        token = f'part{marker}'
        if token not in tokens:
            tokens.append(token)
    return tokens


def _is_probable_tv_episode_title(title: str) -> bool:
    normalized = _normalize_release_title(title)
    patterns = (
        r'\bs\d{1,2}e\d{1,3}\b',
        r'\bseason\s*\d+\b',
        r'\bepisode\s*\d+\b',
        r'\bcomplete\s+series\b',
        r'\bseries\s+pack\b',
    )
    return any(re.search(pattern, normalized) for pattern in patterns)


def _extract_season_episode(value: str) -> tuple[int | None, int | None]:
    normalized = _normalize_release_title(value)
    match = re.search(r'\bs(?P<season>\d{1,2})e(?P<episode>\d{1,3})\b', normalized, flags=re.IGNORECASE)
    if match is None:
        match = re.search(r'\b(?P<season>\d{1,2})x(?P<episode>\d{1,3})\b', normalized, flags=re.IGNORECASE)
    if match is None:
        return None, None
    return int(match.group('season')), int(match.group('episode'))


def _release_has_multi_episode_marker(release_title: str) -> bool:
    text = str(release_title or '').lower()
    # Keep hyphens for range detection, but normalize common filename separators.
    text = re.sub(r'[._]+', ' ', text)
    text = re.sub(r'\s+', ' ', text).strip()

    range_patterns = (
        r'\bs\d{1,2}e(?P<start>\d{1,3})\s*(?:-|to|thru|through)\s*e?(?P<end>\d{1,3})\b',
        r'\b\d{1,2}x(?P<start>\d{1,3})\s*(?:-|to|thru|through)\s*(?P<end>\d{1,3})\b',
        r'\b(?:episodes?|eps?)\s*(?P<start>\d{1,3})\s*(?:-|to|thru|through)\s*(?P<end>\d{1,3})\b',
    )
    for pattern in range_patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match and int(match.group('start')) != int(match.group('end')):
            return True

    # Compact multi-episode naming such as S01E01E02 or repeated S01E01 S01E02.
    if re.search(r'\bs\d{1,2}e\d{1,3}(?:\s*e\d{1,3})+\b', text, flags=re.IGNORECASE):
        return True
    episode_codes = re.findall(r'\bs\d{1,2}e\d{1,3}\b|\b\d{1,2}x\d{1,3}\b', text, flags=re.IGNORECASE)
    return len(set(episode_codes)) > 1


_YEAR_TOKEN_PATTERN = r'(?:19|20)\d{2}'


def _source_identity_for_matching(source_path: str) -> tuple[str, int | None, int | None, int | None]:
    """Title, year, season and episode a release must agree with."""
    source_season, source_episode = _extract_season_episode(source_path)
    source_title, source_year = _extract_source_title_and_year(source_path)
    if source_season is not None and source_episode is not None:
        tv_details = _extract_tv_episode_details(source_path)
        tv_title = str(tv_details.get('title') or '').strip()
        if tv_title:
            # "24 (2001) - S02E03": the year is not part of the show's name.
            source_title = re.sub(r'[\s(\[]+(?:19|20)\d{2}[)\]]?$', '', tv_title).strip() or tv_title
        tv_year = tv_details.get('year')
        if isinstance(tv_year, int):
            source_year = tv_year
    return source_title, source_year, source_season, source_episode


def _title_needs_exact_match(source_tokens: list[str]) -> bool:
    """True when word overlap cannot identify the title.

    That is a title with no word longer than two letters ("Up", "It", "24")
    or made only of numbers: a year ("1984", "2012") would match every
    release of that year, and "9-1-1" would match "9-1-1 Lone Star".
    """
    return all(token.isdigit() for token in source_tokens)


def _release_matches_short_source_title(
    release_title: str,
    source_title: str,
    source_year: int | None,
    source_season: int | None,
    source_episode: int | None,
    *,
    split_apostrophes: bool = False,
) -> bool:
    """Match a title that word overlap cannot identify (see above).

    The release must start with exactly the title, followed directly by its
    year (movie) or its episode code (TV). A leading "The" is optional. A
    title with no readable words at all cannot be verified.
    """
    def words(value: str) -> list[str]:
        found = re.findall(r'[^\W_]+', _fold_title_for_matching(value, split_apostrophes=split_apostrophes))
        return found[1:] if len(found) > 1 and found[0] == 'the' else found

    target = ''.join(words(source_title))
    if not target:
        return False
    release_words = words(release_title)
    joined = ''
    rest: list[str] = []
    for index, word in enumerate(release_words):
        joined += word
        if joined == target:
            rest = release_words[index + 1:]
            break
        if not target.startswith(joined):
            return False
    if not rest:
        return False

    if source_season is not None and source_episode is not None:
        if _release_has_multi_episode_marker(release_title):
            return False
        if _extract_season_episode(release_title) != (source_season, source_episode):
            return False
        if re.fullmatch(_YEAR_TOKEN_PATTERN, rest[0]) and len(rest) > 1:
            rest = rest[1:]
        return bool(re.fullmatch(r's\d{1,2}e\d{1,3}|\d{1,2}x\d{1,3}', rest[0]))

    if _is_probable_tv_episode_title(release_title):
        return False
    if not re.fullmatch(_YEAR_TOKEN_PATTERN, rest[0]):
        return False
    return source_year is None or int(rest[0]) == source_year


def _release_matches_source_title(release_title: str, source_path: str) -> bool:
    # Release names write an apostrophe either as nothing ("Dont") or as a
    # separator ("Don.t"); the release may match in either reading.
    return any(
        _release_matches_source_title_reading(release_title, source_path, split_apostrophes=split_apostrophes)
        for split_apostrophes in (False, True)
    )


def _release_matches_source_title_reading(release_title: str, source_path: str, *, split_apostrophes: bool) -> bool:
    source_title, source_year, source_season, source_episode = _source_identity_for_matching(source_path)
    source_tokens = _title_tokens_for_matching(source_title, split_apostrophes=split_apostrophes)
    if _title_needs_exact_match(source_tokens):
        return _release_matches_short_source_title(
            release_title,
            source_title,
            source_year,
            source_season,
            source_episode,
            split_apostrophes=split_apostrophes,
        )

    normalized_release = _fold_title_for_matching(release_title, split_apostrophes=split_apostrophes)
    release_tokens = _title_tokens_for_matching(release_title, split_apostrophes=split_apostrophes)
    if not release_tokens:
        return False

    release_season, release_episode = _extract_season_episode(release_title)
    if source_season is not None and source_episode is not None:
        if _release_has_multi_episode_marker(release_title):
            return False
        if release_season != source_season or release_episode != source_episode:
            return False
    elif _is_probable_tv_episode_title(release_title):
        return False

    if source_year is not None:
        release_years = {int(match) for match in re.findall(r'\b(?:19|20)\d{2}\b', release_title)}
        if release_years and source_year not in release_years:
            return False

    overlap = len(set(source_tokens) & set(release_tokens))
    if len(source_tokens) >= 2:
        # Require stronger overlap for longer multi-word titles to reduce
        # accidental grabs from similarly named releases.
        token_count = len(set(source_tokens))
        required_overlap = min(token_count, max(2, math.ceil(token_count * 0.7)))
        return overlap >= required_overlap

    # Single-word titles are ambiguous ("Wicked", "It", etc.). Require the
    # token to appear near the start of the release title to avoid partial
    # matches from unrelated episode names.
    token = source_tokens[0]
    match = re.search(rf'\b{re.escape(token)}\b', normalized_release)
    if not match:
        return False
    return match.start() <= 12


def _release_lacks_source_movie_year(release_title: str, source_path: str) -> bool:
    """True when a movie source has a year but the release title carries none.

    TV episodes are excluded: their season/episode match is the identity
    check and episode releases routinely omit the series year.
    """
    source_season, source_episode = _extract_season_episode(source_path)
    if source_season is not None and source_episode is not None:
        return False
    _source_title, source_year = _extract_source_title_and_year(source_path)
    if source_year is None:
        return False
    return not re.search(r'\b(?:19|20)\d{2}\b', release_title)


def _is_hdr_release(title_lower: str) -> bool:
    """Return True if the release title indicates HDR content."""
    # 'hdr' catches hdr, hdr10, hdr10+; 'dolby vision' catches full name
    if any(tag in title_lower for tag in ('hdr', 'dolby vision')):
        return True
    # Word-boundary match for standalone 'dv' or 'hlg' to avoid false positives
    return bool(re.search(r'\b(dv|hlg)\b', title_lower))


def _expected_movie_edition(source_path: str) -> frozenset[str] | None:
    if _infer_search_categories(source_path) == [5000]:
        return None
    return movie_path_edition(source_path)


def _release_matches_edition(title: str, expected_edition: frozenset[str] | None) -> bool:
    return expected_edition is None or split_movie_edition(title)[1] == expected_edition


def _release_match_confidence_score(release_title: str, source_path: str) -> int:
    """Score identity evidence separately from availability and file quality."""
    exact_title = _source_identity_for_matching(source_path)[0]
    if _title_needs_exact_match(_title_tokens_for_matching(exact_title)):
        # No words to score ("Up", "24", "1984"): the strict title check that
        # such a title must pass is the identity evidence.
        return 90 if _release_matches_source_title(release_title, source_path) else 0

    source_title, source_year = _extract_source_title_and_year(source_path)
    source_tokens = set(_title_tokens_for_matching(source_title))
    release_tokens = set(_title_tokens_for_matching(release_title))
    if not source_tokens or not release_tokens:
        return 0

    coverage = len(source_tokens & release_tokens) / len(source_tokens)
    score = int(round(45 * coverage))
    normalized_source = _fold_title_for_matching(source_title).strip()
    normalized_release = _fold_title_for_matching(release_title).strip()
    if normalized_source and normalized_release.startswith(normalized_source):
        score += 20

    release_years = {int(value) for value in re.findall(r'\b(?:19|20)\d{2}\b', release_title)}
    if source_year is not None:
        if source_year in release_years:
            score += 25
        elif not release_years:
            score += 8
    else:
        score += 10

    return max(0, min(100, score))


def _rank_candidates(releases: list[dict]) -> list[dict]:
    """
    Prefer identity confidence first. Within comparable matches, prefer SAB
    (its payload can be safely discarded), then indexer quality/availability.
    File size is the final quality signal and is deliberately descending.
    """
    def _safe_int(value: object, default: int = 0) -> int:
        try:
            return int(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return default

    return sorted(
        releases,
        key=lambda r: (
            -_safe_int(r.get('_match_confidence', 0), 0),
            0 if str(r.get('protocol') or '').lower() == 'usenet' else 1,
            _safe_int(r.get('_indexer_priority', 10_000_000), 10_000_000),
            -_safe_int(r.get('seeders', 0), 0),
            -_safe_int(r.get('size', 0), 0),
        ),
    )


def _select_best_release(
    releases: list[dict],
    profile: LibraryProfile,
    qbt_enabled: bool,
    sab_enabled: bool,
    indexer_by_id: dict[int, dict] | None = None,
    source_path: str = '',
) -> dict | None:
    """
    Select the best release at the target resolution, respecting the
    configured quality profile filter, tone-map/HDR policy, and enabled client.

    If tone_map_hdr is enabled, HDR releases are rejected.
    If a specific quality profile is set only releases whose title contains
    a matching keyword are accepted.
    Torrent releases require qBittorrent to be enabled; usenet releases
    require SABnzbd to be enabled.
    """
    quality_val = _quality_profile_value(profile)
    indexer_by_id = indexer_by_id or {}
    candidates: list[dict] = []
    tone_map_hdr = _coerce_bool(getattr(profile, 'tone_map_hdr', False))
    filtered_by_resolution = 0
    filtered_by_tonemap_hdr = 0
    filtered_by_quality = 0
    filtered_by_client = 0
    filtered_by_edition = 0
    filtered_by_codec = 0
    filtered_by_language = 0
    audio_language_preference = str(getattr(profile, 'audio_language', '') or '')
    allowed_codecs = _allowed_download_codecs(profile)
    expected_edition = _expected_movie_edition(source_path)

    for r in releases:
        title = r.get('title', '')
        title_lower = title.lower()
        quality_class = _classify_release_quality_from_release(r)

        # Resolution filter
        if not _release_matches_target_resolution(r, profile.target_resolution):
            filtered_by_resolution += 1
            continue

        is_hdr = _is_hdr_release(title_lower)
        if tone_map_hdr and is_hdr:
            filtered_by_tonemap_hdr += 1
            continue

        if not _release_matches_edition(title, expected_edition):
            filtered_by_edition += 1
            continue

        # A release in another language only is no use; MULTI and dual-language ones are fine.
        if audio_language.release_is_in_another_language(title, audio_language_preference):
            filtered_by_language += 1
            continue

        # Codec filter: if codec is detectable and doesn't match the library
        # target codec set, skip this release. AV1 profiles may explicitly
        # allow their configured fallback codec.
        detected_codecs = _detect_release_codecs(r)
        if detected_codecs and not (detected_codecs & allowed_codecs):
            filtered_by_codec += 1
            continue

        # Quality source filter
        if quality_val != DownloadQualityProfileEnum.any.value and quality_class != quality_val:
            filtered_by_quality += 1
            continue

        # Protocol / client availability filter
        protocol = r.get('protocol', '').lower()
        if protocol == 'torrent' and not qbt_enabled:
            filtered_by_client += 1
            continue
        if protocol == 'usenet' and not sab_enabled:
            filtered_by_client += 1
            continue

        indexer_id_raw = r.get('indexerId')
        try:
            indexer_id = int(indexer_id_raw) if indexer_id_raw is not None else None
        except (TypeError, ValueError):
            indexer_id = None
        indexer_meta = indexer_by_id.get(indexer_id, {}) if indexer_id is not None else {}
        indexer_name = str(r.get('indexer') or indexer_meta.get('name') or '').strip()
        priority_raw = indexer_meta.get('priority')
        try:
            indexer_priority = int(priority_raw)
        except (TypeError, ValueError):
            indexer_priority = 10_000_000

        candidates.append(
            {
                **r,
                '_quality_class': quality_class,
                '_indexer_id': indexer_id,
                '_indexer_name': indexer_name,
                '_indexer_priority': indexer_priority,
                '_match_confidence': _release_match_confidence_score(title, source_path),
            }
        )

    if candidates:
        # Tie-break: prefer exact profile class matches before seed/size ranking.
        if quality_val != DownloadQualityProfileEnum.any.value:
            exact_matches = [r for r in candidates if r.get('_quality_class') == quality_val]
            if exact_matches:
                return _rank_candidates(exact_matches)[0]
        return _rank_candidates(candidates)[0]

    logger.info(
        'Download filtering produced no candidates: total=%d filtered_resolution=%d '
        'filtered_tone_map_hdr=%d filtered_quality=%d '
        'filtered_edition=%d filtered_codec=%d filtered_language=%d '
        'filtered_client=%d profile={target_resolution=%s quality=%s tone_map_hdr=%s} '
        'clients={qbt=%s sab=%s}',
        len(releases),
        filtered_by_resolution,
        filtered_by_tonemap_hdr,
        filtered_by_quality,
        filtered_by_edition,
        filtered_by_codec,
        filtered_by_language,
        filtered_by_client,
        getattr(profile, 'target_resolution', None),
        quality_val,
        tone_map_hdr,
        qbt_enabled,
        sab_enabled,
    )
    return None  # no matching release found; caller falls back to encoding


def _client_type_for_protocol(protocol: str) -> str:
    """Map Prowlarr release protocol to our client_type string."""
    if protocol.lower() == 'torrent':
        return 'qbittorrent'
    return 'sabnzbd'


def _normalize_qbt_info_hash(value: object) -> str:
    candidate = str(value or '').strip().lower()
    return candidate if re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', candidate) else ''


def _extract_qbt_info_hash(value: object) -> str:
    text = str(value or '').strip()
    if not text:
        return ''
    normalized = _normalize_qbt_info_hash(text)
    if normalized:
        return normalized
    btih = re.search(r'btih:([A-Za-z0-9]{32,64})', text, re.IGNORECASE)
    if btih:
        normalized = _normalize_qbt_info_hash(btih.group(1))
        if normalized:
            return normalized
    match = re.search(r'(?<![0-9a-fA-F])([0-9a-fA-F]{40}|[0-9a-fA-F]{64})(?![0-9a-fA-F])', text)
    return match.group(1).lower() if match else ''


def _extract_hash_from_release(release: dict) -> str:
    """Best-effort info-hash extraction from a Prowlarr release payload."""
    if not isinstance(release, dict):
        return ''
    candidates = [
        release.get('infoHash'),
        release.get('downloadId'),
        release.get('hash'),
        release.get('magnetUrl'),
        release.get('downloadUrl'),
        release.get('guid'),
        release.get('infoUrl'),
        release.get('comments'),
    ]
    for raw in candidates:
        extracted = _extract_qbt_info_hash(raw)
        if extracted:
            return extracted
    return ''


def _find_existing_qbt_torrent_for_release(release: dict, torrents: list[dict]) -> dict | None:
    """Return an already-present qBit torrent for a release when safely identifiable.

    Exact infohash matches are preferred because they are stable across retries
    and avoid duplicate grabs of the same underlying torrent. As a fallback,
    reuse an exact-name match only when that torrent is already tagged by
    Optimizarr, which keeps the match conservative and avoids attaching to an
    unrelated manually-added torrent with the same title.
    """
    if not torrents:
        return None

    release_hash = _extract_hash_from_release(release)
    if release_hash:
        release_hash = release_hash.lower()
        for torrent in torrents:
            torrent_hash = str(torrent.get('hash') or '').strip().lower()
            if torrent_hash and torrent_hash == release_hash:
                return torrent

    release_title = str(release.get('title') or '').strip()
    if not release_title:
        return None

    exact_tagged_matches = [
        torrent for torrent in torrents
        if str(torrent.get('name') or '').strip() == release_title and _is_optimizarr_tagged(torrent)
    ]
    if not exact_tagged_matches:
        return None
    return max(exact_tagged_matches, key=lambda torrent: int(torrent.get('added_on') or 0))


def _extract_year_from_path(path: str | None) -> int | None:
    if not path:
        return None
    stem = Path(path).stem
    spaced = re.sub(r'[._]', ' ', stem)
    paren_match = re.search(r'\(((?:19|20)\d{2})\)', spaced)
    if paren_match:
        return int(paren_match.group(1))
    year_match = re.search(r'\b((?:19|20)\d{2})\b', spaced)
    if year_match:
        return int(year_match.group(1))
    return None


def _pending_download_sort_option(db: Session) -> str:
    settings = db.query(Settings).first()
    raw_sort_option = getattr(settings, 'queue_sort', QueueSortEnum.default) if settings is not None else QueueSortEnum.default
    return str(getattr(raw_sort_option, 'value', raw_sort_option))


def _select_next_pending_download_job(db: Session) -> DownloadJob | None:
    sort_option = _pending_download_sort_option(db)
    base_query = db.query(DownloadJob).filter(DownloadJob.status == DownloadJobStatus.pending.value)

    if sort_option == QueueSortEnum.newest.value:
        pending_jobs = base_query.order_by(DownloadJob.created_at.desc(), DownloadJob.id.desc()).all()
    elif sort_option in {QueueSortEnum.default.value, QueueSortEnum.oldest.value}:
        pending_jobs = base_query.order_by(DownloadJob.created_at.asc(), DownloadJob.id.asc()).all()
    else:
        pending_jobs = base_query.all()
    if not pending_jobs:
        return None

    if sort_option not in {QueueSortEnum.default.value, QueueSortEnum.oldest.value, QueueSortEnum.newest.value}:
        def sort_key(job: DownloadJob) -> tuple[int, int]:
            if sort_option == QueueSortEnum.year_newest.value:
                year = _extract_year_from_path(job.source_file_path)
                return (-(year if year is not None else 0), -job.id)
            if sort_option == QueueSortEnum.year_oldest.value:
                year = _extract_year_from_path(job.source_file_path)
                return ((year if year is not None else 9999), job.id)
            created_ts = job.created_at.timestamp() if job.created_at else 0
            return (int(created_ts), job.id)

        pending_jobs.sort(key=sort_key)

    eligible_jobs: list[DownloadJob] = []
    for job in pending_jobs:
        blocker = _download_job_identity_blocker(db, job)
        if blocker is not None:
            _remove_duplicate_unstarted_download_job(db, job, blocker)
            continue
        eligible_jobs.append(job)
    return eligible_jobs[0] if eligible_jobs else None


def _extract_title_tokens(source_path: str) -> list[str]:
    stem = Path(source_path or '').stem.lower()
    stem = re.sub(r'[\._-]+', ' ', stem)
    stem = re.sub(r'\(?(19|20)\d{2}\)?', ' ', stem)
    raw_tokens = re.findall(r'[a-z0-9]+', stem)
    stopwords = {'the', 'a', 'an', 'and', 'part', 'pt', 'movie'}
    tokens = [t for t in raw_tokens if len(t) > 2 and t not in stopwords]
    return tokens[:8]


def _release_selection_key_from_release(release: dict) -> str:
    # The GUID itself is never kept: it can be a link with an API key or passkey in it.
    guid_key = guid_release_key(release.get('guid'))
    if guid_key:
        return guid_key
    title = _normalize_release_key(str(release.get('title') or ''))
    if not title:
        return ''
    idx_raw = release.get('indexerId')
    try:
        indexer_id = int(idx_raw) if idx_raw is not None else 0
    except (TypeError, ValueError):
        indexer_id = 0
    protocol = str(release.get('protocol') or '').strip().lower()
    return f'title:{title}:idx:{indexer_id}:proto:{protocol}'


def _protocol_exclusion_key(protocol: str) -> str:
    return f'protocol:{str(protocol or "").strip().lower()}'


def _load_excluded_protocols(dj: DownloadJob) -> set[str]:
    keys = _load_failed_release_keys(dj)
    excluded: set[str] = set()
    for key in keys:
        if key.startswith('protocol:'):
            excluded.add(key.split(':', 1)[1].strip().lower())
    return {item for item in excluded if item}


def _release_selection_key_from_job(dj: DownloadJob) -> str:
    if dj.selected_release_key:
        return protect_release_key(dj.selected_release_key)
    title = _normalize_release_key(dj.release_name)
    if not title:
        return ''
    indexer_id = int(dj.indexer_id or 0)
    protocol = str(dj.client_type or '').strip().lower()
    return f'title:{title}:idx:{indexer_id}:proto:{protocol}'


def _load_failed_release_keys(dj: DownloadJob) -> set[str]:
    raw = str(dj.failed_release_keys or '').strip()
    if not raw:
        return set()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return set()
    if not isinstance(payload, list):
        return set()
    return {protect_release_key(item) for item in payload if str(item).strip()}


def _client_tracking_grace_active(dj: DownloadJob) -> bool:
    reference = dj.download_started_at or dj.created_at
    if reference is None:
        return False
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    elapsed = datetime.now(timezone.utc) - reference
    return elapsed < timedelta(seconds=_CLIENT_TRACKING_GRACE_SECONDS)


def _store_failed_release_keys(dj: DownloadJob, keys: set[str]) -> None:
    if not keys:
        dj.failed_release_keys = None
        return
    dj.failed_release_keys = json.dumps(sorted(keys))


def _cleanup_download_attempt_before_reset(db: Session, dj: DownloadJob) -> None:
    """Discard an abandoned client attempt without disrupting completed seeds."""
    client_type = str(dj.client_type or '').strip().lower()
    download_hash = str(dj.download_hash or '').strip()
    if not client_type or not download_hash:
        return

    if client_type == 'sabnzbd':
        sab = download_client_service.get_or_create_sab_settings(db)
        if not getattr(sab, 'enabled', False):
            return
        save_path = None
        status = download_client_service.get_sab_status(sab, download_hash)
        if not status.get('status_unavailable'):
            save_path = status.get('save_path')
        _cleanup_download_client(dj, None, sab, save_path=save_path, delete_files=True)
        return

    if client_type == 'qbittorrent':
        qbt = download_client_service.get_or_create_qbt_settings(db)
        if getattr(qbt, 'enabled', False):
            # remove_qbt_torrent deliberately refuses completed payloads. That
            # leaves all seeding policy, including private trackers, to qBit.
            _cleanup_download_client(dj, qbt, None, delete_files=True)


def _retry_failed_download(
    db: Session,
    dj: DownloadJob,
    library: Library,
    profile: LibraryProfile,
    *,
    reason: str,
    failed_release_key: str = '',
    attempted_client_type: str | None = None,
    client_cleanup_done: bool = False,
) -> bool:
    client_type = str(attempted_client_type or dj.client_type or '').strip().lower()
    if not client_cleanup_done:
        _cleanup_download_attempt_before_reset(db, dj)
    configured_max = int(getattr(dj, 'max_retries', _DEFAULT_DOWNLOAD_MAX_RETRIES) or _DEFAULT_DOWNLOAD_MAX_RETRIES)
    if client_type == 'sabnzbd':
        sab_settings = download_client_service.get_or_create_sab_settings(db)
        max_retries = max(0, min(20, int(getattr(sab_settings, 'max_download_retries', 10) or 0)))
    elif client_type == 'qbittorrent':
        qbt_settings = download_client_service.get_or_create_qbt_settings(db)
        max_retries = max(0, min(20, int(getattr(qbt_settings, 'max_download_retries', 1) or 0)))
    else:
        max_retries = configured_max
    retry_next = int(getattr(dj, 'retry_count', 0) or 0) + 1
    dj.max_retries = max_retries

    if failed_release_key:
        keys = _load_failed_release_keys(dj)
        keys.add(failed_release_key)
        _store_failed_release_keys(dj, keys)

    if retry_next <= max_retries:
        dj.retry_count = retry_next
        dj.status = DownloadJobStatus.searching.value
        dj.error_message = f'{reason}; retrying {retry_next}/{max_retries}'
        dj.release_name = None
        dj.indexer_id = None
        dj.indexer_name = None
        dj.selected_release_key = None
        dj.download_hash = None
        dj.client_type = None
        dj.progress_percent = 0
        dj.progress_observed = False
        dj.eta_seconds = None
        dj.download_speed_bps = None
        dj.download_started_at = None
        dj.completed_at = None
        db.commit()
        db.refresh(dj)
        _publish_download_job(dj)
        _wake_event.set()
        logger.warning('Download job %s: %s (auto-retry %s/%s)', dj.id, reason, retry_next, max_retries)
        return True

    if client_type == 'sabnzbd':
        qbt = download_client_service.get_or_create_qbt_settings(db)
        excluded_protocols = _load_excluded_protocols(dj)
        if qbt.enabled and 'usenet' not in excluded_protocols:
            keys = _load_failed_release_keys(dj)
            keys.add(_protocol_exclusion_key('usenet'))
            _store_failed_release_keys(dj, keys)
            dj.retry_count = 0
            dj.max_retries = max_retries
            dj.status = DownloadJobStatus.searching.value
            dj.error_message = f'{reason}; usenet retries exhausted, switching to torrent search'
            dj.release_name = None
            dj.indexer_id = None
            dj.indexer_name = None
            dj.selected_release_key = None
            dj.download_hash = None
            dj.client_type = None
            dj.progress_percent = 0
            dj.progress_observed = False
            dj.eta_seconds = None
            dj.download_speed_bps = None
            dj.download_started_at = None
            dj.completed_at = None
            db.commit()
            db.refresh(dj)
            _publish_download_job(dj)
            _wake_event.set()
            logger.warning(
                'Download job %s: %s; usenet retries exhausted (%s/%s), switching to torrents',
                dj.id,
                reason,
                retry_next - 1,
                max_retries,
            )
            return True

    logger.warning('Download job %s: %s; retries exhausted (%s/%s)', dj.id, reason, retry_next - 1, max_retries)
    # Fallback encoding is the next active stage, not a terminal job failure.
    # _fallback_to_encode atomically removes this row from download processing.
    dj.error_message = f'{reason}; retries exhausted after {max_retries} retries'
    db.commit()
    _fallback_to_encode(db, dj, library, profile)
    return False


def _is_optimizarr_tagged(torrent: dict) -> bool:
    tags_value = str(torrent.get('tags') or '')
    tags = {part.strip().lower() for part in tags_value.split(',') if part.strip()}
    return 'optimizarr' in tags


def _recover_qbt_hash_for_job(dj: DownloadJob, torrents: list[dict]) -> str:
    """Recover a qBit hash for jobs where Prowlarr grab did not return one."""
    if not torrents:
        logger.info('Download job %s hash-recovery: no qBit torrents available', dj.id)
        return ''
    match = _find_qbt_torrent_for_release(dj, torrents)
    if match and match.get('hash'):
        recovered = str(match.get('hash')).lower()
        logger.info('Download job %s hash-recovery: using name-based match hash=%s', dj.id, recovered)
        return recovered

    tokens = _extract_title_tokens(dj.source_file_path)
    if not tokens:
        logger.info('Download job %s hash-recovery: no source tokens extracted from %r', dj.id, dj.source_file_path)
        return ''
    job_ts = dj.download_started_at or dj.created_at
    job_epoch = int(job_ts.replace(tzinfo=timezone.utc).timestamp()) if job_ts else 0

    scored: list[tuple[int, int, int, dict]] = []
    for torrent in torrents:
        name = str(torrent.get('name') or '').lower()
        if not name:
            continue
        overlap = sum(1 for token in tokens if token in name)
        if overlap == 0:
            continue
        added_on = int(torrent.get('added_on') or 0)
        recency_bonus = 1 if added_on >= (job_epoch - 600) else 0
        tagged_bonus = 1 if _is_optimizarr_tagged(torrent) else 0
        scored.append((overlap + recency_bonus, tagged_bonus, added_on, torrent))

    if not scored:
        logger.info(
            'Download job %s hash-recovery: token overlap found no candidates; tokens=%s torrent_count=%d',
            dj.id,
            tokens,
            len(torrents),
        )
        return ''
    scored.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    winner = scored[0][3]
    recovered = str(winner.get('hash') or '').lower()
    top = scored[:3]
    top_preview = [
        {
            'score': item[0],
            'tagged': bool(item[1]),
            'added_on': item[2],
            'hash': str(item[3].get('hash', '')).lower(),
            'name': item[3].get('name'),
        }
        for item in top
    ]
    logger.info(
        'Download job %s hash-recovery: token match selected hash=%s using tokens=%s top_candidates=%s',
        dj.id,
        recovered,
        tokens,
        top_preview,
    )
    return recovered


# ─────────────────────────────────────────────────────────────────────────────
# Processing: searching → downloading
# ─────────────────────────────────────────────────────────────────────────────

def _process_searching_jobs(db: Session) -> None:
    qbt = download_client_service.get_or_create_qbt_settings(db)
    sab = download_client_service.get_or_create_sab_settings(db)
    # Adds whose job was deleted or reset are settled even while the queue is
    # paused or stopped: this searches for nothing, and a cancelled download
    # should not keep running until the queue is resumed.
    _settle_parked_submissions(db, qbt, sab)

    if _download_queue_stopped:
        return
    if _scan_recovery_event.is_set():
        return
    # Keep download searching aligned with the main queue state so manual scans
    # can stage items without immediately starting Prowlarr searches.
    from app.workers.queue import is_queue_paused
    if is_queue_paused():
        return

    prowlarr = prowlarr_service.get_or_create_prowlarr_settings(db)

    # Releases already handed to a download client are settled on their own,
    # so a job waiting for its client's answer never holds up the others.
    _settle_open_submissions(db, qbt, sab)

    if not prowlarr.enabled or (not qbt.enabled and not sab.enabled):
        return

    _cleanup_orphaned_qbt_one_time_tags(db, qbt)

    # Always process an existing searching job first so transient errors
    # can be retried and startup resumes in-flight search work. A job that is
    # waiting out an indexer rate limit, or for a download client to confirm
    # an add, is skipped so it does not hold up the jobs behind it.
    searching_jobs = (
        db.query(DownloadJob)
        .filter(DownloadJob.status == DownloadJobStatus.searching.value)
        .order_by(DownloadJob.created_at.asc())
        .all()
    )
    now_monotonic = time.monotonic()
    searching_ids = {job.id for job in searching_jobs}
    for job_id in [key for key in _search_not_before if key not in searching_ids]:
        _search_not_before.pop(job_id, None)
    searching_job = next(
        (
            job for job in searching_jobs
            if not job.pending_submission and _search_not_before.get(job.id, 0.0) <= now_monotonic
        ),
        None,
    )
    if searching_job is not None:
        _search_not_before.pop(searching_job.id, None)
        _do_search(db, searching_job, prowlarr, qbt, sab)
        return

    global _startup_grace_until
    if _startup_grace_until is not None:
        if datetime.now(timezone.utc) < _startup_grace_until:
            remaining = int((_startup_grace_until - datetime.now(timezone.utc)).total_seconds())
            logger.info(
                'Download monitor: startup grace active; deferring searches for ~%ss (until %s UTC)',
                max(0, remaining),
                _startup_grace_until.strftime('%H:%M:%S'),
            )
            return
        _startup_grace_until = None  # expired — clear and proceed normally

    # Pick the next pending job using the configured queue sort policy,
    # promote it to searching, then run the search.
    dj = _select_next_pending_download_job(db)
    if dj:
        dj.status = DownloadJobStatus.searching.value
        db.commit()
        db.refresh(dj)
        _publish_download_job(dj)
        _do_search(db, dj, prowlarr, qbt, sab)


def _settle_open_submissions(db: Session, qbt, sab) -> None:
    """Find out what became of every add that is still open on a searching job."""
    rows = (
        db.query(DownloadJob)
        .filter(
            DownloadJob.status == DownloadJobStatus.searching.value,
            DownloadJob.pending_submission.is_not(None),
        )
        .order_by(DownloadJob.created_at.asc())
        .all()
    )
    for dj in rows:
        job_id = dj.id
        try:
            pending = _load_pending_submission(dj)
            if pending is None or pending.get('state') == _PENDING_LIMITS:
                _discard_stale_pending_record(db, dj, qbt, pending)
                continue
            library = db.query(Library).filter(Library.id == dj.library_id).first()
            if library is None or library.profile is None:
                # The job cannot go on (its library is gone), but the add it
                # made is still settled. _do_search then reports the job.
                park_open_submission(db, dj, on_found=PARKED_KEEP)
                db.commit()
                continue
            _resolve_pending_submission(db, dj, library, library.profile, qbt, sab, pending)
        except Exception:
            logger.exception('Download job %s: settling its open submission failed', job_id)
            db.rollback()


def _discard_stale_pending_record(db: Session, dj: DownloadJob, qbt, pending: dict | None) -> None:
    """Drop a record that no longer describes an open add on a job that is searching again.

    Seed limits that were still unconfirmed are applied one last time first.
    """
    if pending is not None and pending.get('state') == _PENDING_LIMITS and getattr(qbt, 'enabled', False):
        limits = pending.get('limits') if isinstance(pending.get('limits'), dict) else {}
        torrent_hash = str(pending.get('hash') or '')
        if torrent_hash and ownership.get_owned_item(db, ownership.QBITTORRENT, torrent_hash) is not None:
            download_client_service.ensure_qbt_share_limits(
                qbt, torrent_hash,
                ratio_limit=limits.get('ratio_limit'), seeding_time_limit=limits.get('seeding_time_limit'),
            )
    if dj.pending_submission:
        _store_pending_submission(db, dj, None)


def _do_search(db: Session, dj: DownloadJob, prowlarr, qbt, sab) -> None:
    library = db.query(Library).filter(Library.id == dj.library_id).first()
    if library is None or library.profile is None:
        _mark_failed(db, dj, 'Library or profile not found')
        return

    profile = library.profile

    # A release that was already handed to a download client (or may have
    # been) is settled before anything else: it is never submitted twice.
    pending = _load_pending_submission(dj)
    if pending is not None and pending.get('state') != _PENDING_LIMITS:
        _resolve_pending_submission(db, dj, library, profile, qbt, sab, pending)
        return
    if dj.pending_submission:
        _discard_stale_pending_record(db, dj, qbt, pending)
    # So is an add left open by a job for this file that was deleted or reset.
    if _parked_submission_in_the_way(db, dj, qbt, sab):
        return

    existing_output = _skip_policy_existing_output(dj.source_file_path, profile)
    if existing_output is not None:
        logger.info(
            'Download job %s removed before Prowlarr search because optimized output already exists: %r',
            dj.id,
            str(existing_output),
        )
        download_job_id = dj.id
        park_open_submission(db, dj, on_found=PARKED_KEEP)
        db.delete(dj)
        db.commit()
        broker.publish_system_event('download_job_removed', download_job_id=download_job_id)
        return

    # Check the download clients before asking the indexers anything: without
    # a readable client nothing can be grabbed, and a grab needs a snapshot of
    # what the client already holds.
    qbt_ready, sab_ready = _readable_download_clients(qbt, sab)
    excluded_for_job = _load_excluded_protocols(dj)
    # A qBittorrent that ignores tags sent with a new torrent cannot be used:
    # the one-time tag is what proves a torrent is ours. Nothing is fetched or
    # added through it. A version that cannot be read is an unreachable client.
    qbt_too_old = False
    if qbt_ready:
        api_version = download_client_service.get_qbt_webapi_version(qbt)
        if api_version is None:
            _note_client_unreadable(ownership.QBITTORRENT)
            qbt_ready = False
        elif download_client_service.qbt_webapi_version_is_too_old(api_version):
            qbt_too_old = True
            qbt_ready = False
    qbt_too_old = qbt_too_old and 'torrent' not in excluded_for_job
    if qbt_too_old and not (sab_ready and 'usenet' not in excluded_for_job):
        logger.warning(
            'Download job %s: %s (Web API %s or newer is needed); not searching',
            dj.id, download_client_service.QBT_TOO_OLD_MESSAGE,
            '.'.join(str(part) for part in download_client_service.QBT_MIN_WEBAPI_VERSION),
        )
        _hold_search(db, dj, download_client_service.QBT_TOO_OLD_MESSAGE, _QBT_TOO_OLD_RECHECK_SECONDS)
        return
    if not (qbt_ready and 'torrent' not in excluded_for_job) and not (
        sab_ready and 'usenet' not in excluded_for_job
    ):
        unreadable = [
            label for label, enabled, ready in (
                ('qBittorrent', qbt.enabled and not qbt_too_old, qbt_ready), ('SABnzbd', sab.enabled, sab_ready),
            ) if enabled and not ready
        ]
        if unreadable:
            _wait_for_unreachable_client(db, dj, ' and '.join(unreadable))
            return
    if dj.error_message and (
        str(dj.error_message).endswith(('unreachable; will retry', 'unreadable; will retry'))
        or dj.error_message == download_client_service.QBT_TOO_OLD_MESSAGE
    ):
        dj.error_message = None

    search_passes = _search_passes_for_job(dj, profile)
    dj.search_query = str(search_passes[0]['query'])
    dj.indexer_id = None
    dj.indexer_name = None
    db.commit()
    # None means the indexers could not be read. A torrent is not added then,
    # because its indexer's seed settings are unknown.
    indexers = prowlarr_service.list_indexers(prowlarr)
    indexer_by_id: dict[int, dict] = {}
    for idx in indexers or []:
        if not isinstance(idx, dict):
            continue
        idx_id_raw = idx.get('id')
        try:
            idx_id = int(idx_id_raw)
        except (TypeError, ValueError):
            continue
        indexer_by_id[idx_id] = idx
    failed_release_keys = _load_failed_release_keys(dj)
    excluded_protocols = _load_excluded_protocols(dj)
    best = None
    matched_query = dj.search_query
    candidate_pool_by_key: dict[str, dict] = {}
    successful_passes = 0
    blocked_indexers = _blocked_indexer_ids()
    rate_limited_releases = 0
    for pass_index, search_pass in enumerate(search_passes, start=1):
        query = str(search_pass['query'])
        categories = search_pass.get('categories')
        search_type = search_pass.get('search_type')
        dj.search_query = query
        db.commit()

        logger.info(
            'Download job %s searching Prowlarr for %r (pass=%d/%d strategy=%s categories=%s)',
            dj.id,
            query,
            pass_index,
            len(search_passes),
            search_pass.get('name'),
            categories,
        )
        releases = prowlarr_service.search(
            prowlarr,
            query,
            categories=categories if isinstance(categories, list) else None,
            search_type=str(search_type) if search_type else None,
        )

        # None means a connection/HTTP error — leave the job in 'searching' so the
        # monitor retries on the next poll cycle instead of immediately failing.
        if releases is None:
            logger.warning('Download job %s: Prowlarr search failed on pass %d (connection error); will retry', dj.id, pass_index)
            continue
        successful_passes += 1

        protocol_counts = Counter(
            str(release.get('protocol', '') or '').strip().lower() or 'unknown'
            for release in releases
        )
        logger.info(
            'Download job %s: Prowlarr returned %d release(s) by protocol on pass %d: %s',
            dj.id,
            len(releases),
            pass_index,
            dict(protocol_counts),
        )
        if failed_release_keys:
            pre_filter_count = len(releases)
            releases = [
                release
                for release in releases
                if _release_selection_key_from_release(release) not in failed_release_keys
            ]
            logger.info(
                'Download job %s: excluded %d previously failed release(s) on pass %d; remaining=%d',
                dj.id,
                max(0, pre_filter_count - len(releases)),
                pass_index,
                len(releases),
            )
        if excluded_protocols:
            pre_protocol_filter_count = len(releases)
            releases = [
                release
                for release in releases
                if str(release.get('protocol') or '').strip().lower() not in excluded_protocols
            ]
            logger.info(
                'Download job %s: excluded protocol(s) %s on pass %d; removed=%d remaining=%d',
                dj.id,
                sorted(excluded_protocols),
                pass_index,
                max(0, pre_protocol_filter_count - len(releases)),
                len(releases),
            )
        pre_title_filter_count = len(releases)
        releases = [
            release for release in releases
            if _release_matches_source_title(str(release.get('title') or ''), dj.source_file_path)
        ]
        if pre_title_filter_count != len(releases):
            logger.info(
                'Download job %s: excluded %d release(s) by source-title relevance on pass %d; remaining=%d',
                dj.id,
                pre_title_filter_count - len(releases),
                pass_index,
                len(releases),
            )
        if blocked_indexers:
            # These indexers answered HTTP 429: nothing is fetched from them
            # until their Retry-After has passed. Their releases are not
            # marked as failed. Only releases that are about this title count,
            # so unrelated results cannot keep the job waiting.
            pre_rate_limit_count = len(releases)
            releases = [
                release for release in releases
                if _release_indexer_id(release) not in blocked_indexers
            ]
            rate_limited_releases += pre_rate_limit_count - len(releases)

        for release in releases:
            release_key = _release_selection_key_from_release(release)
            if not release_key:
                release_key = f"title:{_normalize_release_key(str(release.get('title') or ''))}"
            candidate_pool_by_key.setdefault(
                release_key,
                {**release, '_matched_query': query},
            )

        # A high-confidence identity match already satisfies the safeguard.
        # Continue broader passes only while the best available match remains
        # uncertain; this avoids noisy/redundant indexer traffic on obvious hits.
        provisional_best = _select_best_release(
            list(candidate_pool_by_key.values()),
            profile,
            qbt_enabled=qbt_ready,
            sab_enabled=sab_ready,
            indexer_by_id=indexer_by_id,
            source_path=dj.source_file_path,
        )
        if int((provisional_best or {}).get('_match_confidence', 0) or 0) >= 90:
            break

    if successful_passes == 0:
        # Prowlarr unreachable on every pass: keep 'searching' so it retries,
        # surface the reason in the UI, and requeue behind other searching
        # jobs (same created_at convention as the retry routes) so one job
        # can't monopolize the search slot.
        dj.error_message = 'Prowlarr unreachable; will retry'
        dj.created_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(dj)
        _publish_download_job(dj)
        return

    best = _select_best_release(
        list(candidate_pool_by_key.values()),
        profile,
        qbt_enabled=qbt_ready,
        sab_enabled=sab_ready,
        indexer_by_id=indexer_by_id,
        source_path=dj.source_file_path,
    )
    if best is not None:
        matched_query = str(best.get('_matched_query') or dj.search_query or '')

    if best is None and rate_limited_releases:
        wait_seconds = max(1.0, min(blocked_indexers.values()) - time.time())
        logger.info(
            'Download job %s: no release outside rate-limited indexers; searching again in %d s',
            dj.id, int(wait_seconds),
        )
        _hold_search(db, dj, 'Indexer is rate limited; will retry', wait_seconds)
        return
    if best is None and qbt_too_old:
        # SABnzbd had nothing for it, and torrents cannot be used until
        # qBittorrent is updated: wait rather than give up on downloading.
        _hold_search(db, dj, download_client_service.QBT_TOO_OLD_MESSAGE, _QBT_TOO_OLD_RECHECK_SECONDS)
        return
    if best is None:
        logger.info('Download job %s: no matching release found; skipping grab and falling back to encode', dj.id)
        _fallback_to_encode(db, dj, library, profile)
        return
    best_protocol = str(best.get('protocol') or '').strip().lower()
    best_confidence = int(best.get('_match_confidence', 0) or 0)
    if best_protocol == 'torrent' and best_confidence < _QBT_MIN_AUTOMATIC_CONFIDENCE:
        logger.warning(
            'Download job %s: best qBit candidate confidence=%s is below automatic threshold=%s; '
            'skipping torrent grab and falling back to encode',
            dj.id,
            best_confidence,
            _QBT_MIN_AUTOMATIC_CONFIDENCE,
        )
        _fallback_to_encode(db, dj, library, profile)
        return
    if (
        best_protocol == 'usenet'
        and best_confidence < _QBT_MIN_AUTOMATIC_CONFIDENCE
        and _release_lacks_source_movie_year(str(best.get('title') or ''), dj.source_file_path)
    ):
        logger.warning(
            'Download job %s: best SAB candidate %r has no year while the source movie does '
            '(confidence=%s < %s); skipping usenet grab and falling back to encode',
            dj.id,
            best.get('title'),
            best_confidence,
            _QBT_MIN_AUTOMATIC_CONFIDENCE,
        )
        if qbt_too_old:
            # As when usenet has nothing at all: wait for qBittorrent to be updated.
            _hold_search(db, dj, download_client_service.QBT_TOO_OLD_MESSAGE, _QBT_TOO_OLD_RECHECK_SECONDS)
            return
        _fallback_to_encode(db, dj, library, profile)
        return
    if dj.search_query != matched_query:
        dj.search_query = matched_query
        db.commit()

    release_title = str(best.get('title') or '').strip()
    indexer_id = _release_indexer_id(best)
    indexer_name = str(best.get('_indexer_name') or best.get('indexer') or '').strip() or None
    selected_release_key = _release_selection_key_from_release(best)
    release_meta = {
        'title': release_title,
        'key': selected_release_key,
        'indexer_id': indexer_id,
        'indexer_name': indexer_name,
    }

    identity_blocker = _download_job_identity_blocker(db, dj)
    if identity_blocker is not None:
        _remove_duplicate_unstarted_download_job(db, dj, identity_blocker)
        return
    # The very release an earlier, still unanswered add was for: settle that first.
    if _parked_submission_in_the_way(
        db, dj, qbt, sab, release_key=selected_release_key, release_title=release_title,
    ):
        return

    logger.info(
        'Download job %s: selected release %r (protocol=%s)',
        dj.id,
        best.get('title'),
        best_protocol or 'unknown',
    )
    if _client_type_for_protocol(best_protocol) == ownership.QBITTORRENT:
        _submit_torrent_release(
            db, dj, library, profile, prowlarr, qbt, sab, best, release_meta,
            indexer=indexer_by_id.get(indexer_id) if indexers is not None and indexer_id is not None else None,
        )
    else:
        _submit_usenet_release(db, dj, library, profile, prowlarr, qbt, sab, best, release_meta)


# ─────────────────────────────────────────────────────────────────────────────
# Handing a release to the download client
# ─────────────────────────────────────────────────────────────────────────────

def _release_indexer_id(release: dict) -> int | None:
    try:
        raw = release.get('indexerId')
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _release_is_season_pack(title: str) -> bool:
    """True for a whole-season (or whole-series) release rather than one episode."""
    season, episode = _extract_season_episode(title)
    if season is not None and episode is not None:
        return False
    normalized = _normalize_release_title(title)
    return bool(
        re.search(r'\bs\d{1,2}\b', normalized, flags=re.IGNORECASE)
        or re.search(r'\bseasons?\s*\d{1,2}\b', normalized, flags=re.IGNORECASE)
        or re.search(r'\bcomplete\s+series\b', normalized, flags=re.IGNORECASE)
    )


def _blocked_indexer_ids() -> dict[int, float]:
    """Indexers that answered HTTP 429 and must not be fetched from yet."""
    now = time.time()
    for indexer_id in [key for key, until in _indexer_fetch_blocked_until.items() if until <= now]:
        _indexer_fetch_blocked_until.pop(indexer_id, None)
    return dict(_indexer_fetch_blocked_until)


def _hold_search(db: Session, dj: DownloadJob, message: str, seconds: float) -> None:
    """Keep a job searching without searching again for a while."""
    _search_not_before[dj.id] = time.monotonic() + max(1.0, float(seconds))
    if dj.error_message != message:
        dj.error_message = message
        dj.created_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(dj)
        _publish_download_job(dj)


def _load_pending_submission(dj: DownloadJob) -> dict | None:
    raw = str(getattr(dj, 'pending_submission', None) or '').strip()
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) and payload.get('state') else None


def _store_pending_submission(db: Session, dj: DownloadJob, pending: dict | None) -> None:
    dj.pending_submission = json.dumps(pending, sort_keys=True) if pending else None
    db.commit()
    db.refresh(dj)


def _pending_release_meta(pending: dict) -> dict:
    release = pending.get('release')
    return release if isinstance(release, dict) else {}


def _pending_settle_expired(db: Session, dj: DownloadJob, pending: dict) -> bool:
    """True once the client has been readable, without the download, for long enough.

    Call this only after the client was read and did not show the download.
    The time starts at the first such look, not at the submission: while the
    client could not be read nothing was learned, so that time does not count.
    """
    expired, changed = _pending_wait_is_over(pending)
    if changed:
        _store_pending_submission(db, dj, pending)
    return expired


def _pending_wait_is_over(pending: dict) -> tuple[bool, bool]:
    """(the wait is over, ``pending`` was changed and has to be saved)."""
    window = (
        _SUBMIT_SETTLE_ANSWERED_SECONDS if pending.get('state') == _PENDING_ANSWERED
        else _SUBMIT_SETTLE_UNKNOWN_SECONDS
    )
    now = time.time()
    try:
        empty_since = float(pending.get('empty_since') or 0)
    except (TypeError, ValueError):
        empty_since = 0.0
    changed = False
    if empty_since <= 0 or empty_since > now:
        empty_since = now
        pending['empty_since'] = now
        changed = True
    return now - empty_since >= window, changed


# ─────────────────────────────────────────────────────────────────────────────
# Adds that were still unanswered when their job was deleted or reset
# ─────────────────────────────────────────────────────────────────────────────

def park_open_submission(db: Session, dj: DownloadJob, *, on_found: str = PARKED_KEEP) -> bool:
    """Take an add that is still open off a job that is being deleted, cancelled or reset.

    The record moves to its own table, where the settle loop finishes it, so
    the download it may have created is not left in the client untracked.
    ``on_found`` says what the calling action does to a tracked download.
    The caller commits.
    """
    pending = _load_pending_submission(dj)
    if pending is None or pending.get('state') == _PENDING_LIMITS:
        return False
    client_type = ownership.SABNZBD if pending.get('client') == ownership.SABNZBD else ownership.QBITTORRENT
    db.add(DownloadOpenSubmission(
        client_type=client_type,
        source_file_path=dj.source_file_path,
        on_found=PARKED_REMOVE if on_found == PARKED_REMOVE else PARKED_KEEP,
        payload=json.dumps(pending, sort_keys=True),
    ))
    dj.pending_submission = None
    db.flush()
    logger.info(
        'Download job %s: its unanswered %s add is kept on record and settled without the job', dj.id, client_type,
    )
    return True


def park_open_submissions(db: Session, jobs_query, *, on_found: str = PARKED_KEEP) -> int:
    """``park_open_submission`` for every job of a query, before a bulk delete. The caller commits."""
    parked = 0
    for dj in jobs_query.filter(DownloadJob.pending_submission.is_not(None)).all():
        parked += int(park_open_submission(db, dj, on_found=on_found))
    return parked


def delete_download_jobs(db: Session, job_ids) -> None:
    """Delete download jobs, keeping any add that is still open on one of them on record.

    The monitor can save an open add on a job at any moment, so "look, then
    delete" could delete a job whose add was saved in between. The first
    delete only takes jobs without one, and from that write on the database
    lets nobody else write: whatever is left then has an open add that cannot
    change any more, and is parked before it is deleted. The caller commits.
    """
    ids = [int(job_id) for job_id in job_ids]
    if not ids:
        return
    db.flush()
    db.query(DownloadJob).filter(
        DownloadJob.id.in_(ids), DownloadJob.pending_submission.is_(None),
    ).delete(synchronize_session=False)
    remaining = (
        db.query(DownloadJob)
        .filter(DownloadJob.id.in_(ids))
        .populate_existing()
        .with_for_update()
        .all()
    )
    for dj in remaining:
        park_open_submission(db, dj, on_found=PARKED_KEEP)
    db.flush()
    db.query(DownloadJob).filter(DownloadJob.id.in_(ids)).delete(synchronize_session=False)
    # The session must not keep objects for rows that are gone.
    deleted_ids = set(ids)
    for key, obj in list(db.identity_map.items()):
        if key[0] is DownloadJob and key[1][0] in deleted_ids:
            db.expunge(obj)


def _park_open_adds_of_closed_jobs(db: Session, dj: DownloadJob) -> None:
    """Put the open add of a job that has ended (failed, sent to encoding, finished) on record apart from it.

    Such a job no longer stands for its file, so nothing would keep a new job
    for the same title from downloading it again while that add is unanswered.
    """
    closed = (
        db.query(DownloadJob)
        .filter(
            DownloadJob.id != dj.id,
            DownloadJob.pending_submission.is_not(None),
            DownloadJob.status.notin_([
                *_ACTIVE_DOWNLOAD_POLL_STATUSES,
                DownloadJobStatus.pending.value,
                DownloadJobStatus.searching.value,
            ]),
        )
        .all()
    )
    if sum(int(park_open_submission(db, other, on_found=PARKED_KEEP)) for other in closed):
        db.commit()


def _settle_parked_submissions(db: Session, qbt, sab) -> None:
    for row in db.query(DownloadOpenSubmission).order_by(DownloadOpenSubmission.id.asc()).all():
        row_id = row.id
        try:
            _settle_parked_submission(db, row, qbt, sab)
        except Exception:
            logger.exception('Settling parked submission %s failed', row_id)
            db.rollback()


def _drop_parked_submission(db: Session, row: DownloadOpenSubmission) -> None:
    db.delete(row)
    db.commit()


def _settle_parked_submission(db: Session, row: DownloadOpenSubmission, qbt, sab) -> bool:
    """Find out what became of a parked add. Returns True once its record is gone.

    The matching is the same as for a job's own submission: the torrent with
    the one-time tag, or the one new SABnzbd job with the release's name in
    our category. What is found is recorded as ours and then treated as the
    action that parked it treats a tracked download. Nothing happens while the
    client cannot be read; a torrent another app holds is never touched; when
    several SABnzbd jobs match, none is.
    """
    try:
        pending = json.loads(row.payload)
    except (TypeError, ValueError):
        pending = None
    if not isinstance(pending, dict):
        _drop_parked_submission(db, row)
        return True
    is_sab = row.client_type == ownership.SABNZBD
    client = sab if is_sab else qbt
    if not getattr(client, 'enabled', False) or _client_is_waiting(row.client_type):
        return False

    found = [str(item) for item in (pending.get('found') or []) if str(item or '').strip()]
    if not found:
        category = str(pending.get('category') or '').strip() or None
        if is_sab:
            readable, matches = _find_submitted_sab_job(sab, pending)
            if not readable:
                _note_client_unreadable(ownership.SABNZBD)
                return False
            if len(matches) > 1:
                logger.warning(
                    'Parked submission %s: %d new SABnzbd jobs match the uploaded release; none is touched',
                    row.id, len(matches),
                )
                _drop_parked_submission(db, row)
                return True
            found = list(matches)
        else:
            token = str(pending.get('token') or '')
            tagged = download_client_service.find_qbt_torrents_by_tag(qbt, token)
            if tagged is None:
                _note_client_unreadable(ownership.QBITTORRENT)
                return False
            if not tagged:
                all_torrents = download_client_service.list_qbt_torrents(qbt)
                if all_torrents is None:
                    _note_client_unreadable(ownership.QBITTORRENT)
                    return False
                present = _qbt_torrent_with_any_hash(all_torrents, pending.get('hashes'))
                if present is not None and token and token in download_client_service.qbt_torrent_tags(present):
                    # It showed up between the two looks, with our tag: ours.
                    tagged = [present]
                elif present is not None:
                    # In qBittorrent without our one-time tag: another app's torrent. Left alone.
                    download_client_service.clear_qbt_one_time_tag(qbt, token)
                    _drop_parked_submission(db, row)
                    return True
            found = [
                ownership.normalize_client_id(ownership.QBITTORRENT, torrent.get('hash'))
                for torrent in tagged if str(torrent.get('hash') or '').strip()
            ]
        if not found:
            expired, changed = _pending_wait_is_over(pending)
            if expired:
                # The client was readable, without the download, for the normal wait: that add never happened.
                if not is_sab:
                    download_client_service.clear_qbt_one_time_tag(qbt, str(pending.get('token') or ''))
                _drop_parked_submission(db, row)
                return True
            if changed:
                row.payload = json.dumps(pending, sort_keys=True)
                db.commit()
            return False

        for client_id in found:
            ownership.record_owned_item(db, row.client_type, client_id, category=category)
        # What was found is written down before the one-time tag comes off: a
        # stop right here must not leave a download nobody remembers finding.
        pending['found'] = found
        row.payload = json.dumps(pending, sort_keys=True)
        db.commit()
        logger.info(
            'Parked submission %s: found its %s download %s; recorded as ours (%s)',
            row.id, row.client_type, ', '.join(found), row.on_found,
        )

    if not is_sab:
        token = str(pending.get('token') or '')
        limits = pending.get('limits') if isinstance(pending.get('limits'), dict) else {}
        for torrent_hash in found:
            download_client_service.clear_qbt_one_time_tag(qbt, token, torrent_hash)
            download_client_service.ensure_qbt_share_limits(
                qbt, torrent_hash,
                ratio_limit=limits.get('ratio_limit'), seeding_time_limit=limits.get('seeding_time_limit'),
            )
    if row.on_found == PARKED_REMOVE:
        for client_id in found:
            if not _remove_parked_download(db, row, client_id, qbt, sab):
                return False    # still there: the record stays and the removal is tried again
    _drop_parked_submission(db, row)
    return True


def _remove_parked_download(db: Session, row: DownloadOpenSubmission, client_id: str, qbt, sab) -> bool:
    """Take a found download out of the client, as a reset does. True when there is nothing left to do."""
    tracked = (
        db.query(DownloadJob.id)
        .filter(DownloadJob.client_type == row.client_type, DownloadJob.download_hash == client_id)
        .first()
    )
    if tracked is not None:
        # A job is tracking this very download (the add was answered after
        # all, or another job uploaded the same release): it is that job's now.
        logger.info(
            'Parked submission %s: %s download %s is tracked by download job %s; leaving it',
            row.id, row.client_type, client_id, tracked[0],
        )
        return True
    # Exactly the cleanup a reset runs on the download a job points at.
    stand_in = DownloadJob(client_type=row.client_type, download_hash=client_id, source_file_path=row.source_file_path)
    _cleanup_download_attempt_before_reset(db, stand_in)
    db.expire_all()
    if ownership.get_owned_item(db, row.client_type, client_id) is None:
        return True     # removed: the cleanup dropped its record
    # Still on record. A finished torrent is deliberately kept seeding, and a
    # download that is gone needs nothing more; anything else was not removed.
    status = download_client_service.get_download_status(row.client_type, qbt, sab, client_id)
    if status.get('status_unavailable'):
        return False
    if status.get('not_found'):
        return True
    if row.client_type == ownership.QBITTORRENT and (
        status.get('is_complete') or int(status.get('progress_percent') or 0) >= 100
    ):
        return True
    logger.warning(
        'Parked submission %s: %s download %s could not be removed; will try again', row.id, row.client_type, client_id,
    )
    return False


def _parked_submission_in_the_way(
    db: Session, dj: DownloadJob, qbt, sab, *, release_key: str = '', release_title: str = '',
) -> bool:
    """Settle an earlier, unanswered add for this job's title (or this release) before searching.

    Returns True, and keeps the job waiting, while that add is still open:
    searching now could download the same thing a second time. An add whose
    client has been switched off cannot be settled and does not hold the job up.
    """
    _park_open_adds_of_closed_jobs(db, dj)
    source_path = str(dj.source_file_path or '')
    identity_key = media_identity_key(source_path)
    title_key = _normalize_release_key(release_title)
    remaining: list[DownloadOpenSubmission] = []
    for row in db.query(DownloadOpenSubmission).order_by(DownloadOpenSubmission.id.asc()).all():
        client = sab if row.client_type == ownership.SABNZBD else qbt
        if not getattr(client, 'enabled', False):
            continue
        same = bool(row.source_file_path) and (
            row.source_file_path == source_path
            or (bool(identity_key) and media_identity_key(row.source_file_path) == identity_key)
        )
        if not same and (release_key or title_key):
            try:
                parked_release = _pending_release_meta(json.loads(row.payload))
            except (TypeError, ValueError, AttributeError):
                parked_release = {}
            same = bool(
                (release_key and parked_release.get('key') == release_key)
                or (title_key and _normalize_release_key(str(parked_release.get('title') or '')) == title_key)
            )
        if same and not _settle_parked_submission(db, row, qbt, sab):
            remaining.append(row)
    if not remaining:
        return False
    label = 'SABnzbd' if remaining[0].client_type == ownership.SABNZBD else 'qBittorrent'
    _hold_search(db, dj, f'Waiting for {label} to confirm an earlier download', _PARKED_RECHECK_SECONDS)
    return True


def _link_download_job_to_client_item(
    db: Session,
    dj: DownloadJob,
    *,
    client_type: str,
    client_id: str,
    release_meta: dict,
    pending: dict | None = None,
    keep_started_at: bool = False,
) -> None:
    """Point a job at a download-client item and start tracking it."""
    now = datetime.now(timezone.utc)
    dj.indexer_id = release_meta.get('indexer_id')
    dj.indexer_name = release_meta.get('indexer_name')
    dj.release_name = str(release_meta.get('title') or '').strip() or None
    dj.selected_release_key = release_meta.get('key') or None
    dj.download_hash = client_id
    dj.client_type = client_type
    dj.status = DownloadJobStatus.downloading.value
    dj.error_message = None
    dj.download_started_at = (dj.download_started_at or now) if keep_started_at else now
    dj.progress_percent = 0
    dj.progress_observed = False
    dj.eta_seconds = None
    dj.download_speed_bps = None
    dj.pending_submission = json.dumps(pending, sort_keys=True) if pending else None
    db.commit()
    db.refresh(dj)
    _search_not_before.pop(dj.id, None)


def _qbt_torrent_with_any_hash(torrents: list[dict] | None, hashes) -> dict | None:
    """The torrent qBittorrent lists under one of these ids (v1, v2 or truncated v2)."""
    wanted = {str(value or '').strip().lower() for value in (hashes or ()) if str(value or '').strip()}
    if not wanted:
        return None
    for torrent in torrents or []:
        for field_name in ('hash', 'infohash_v1', 'infohash_v2'):
            if str(torrent.get(field_name) or '').strip().lower() in wanted:
                return torrent
    return None


def _borrow_existing_qbt_torrent(db: Session, dj: DownloadJob, qbt, torrent: dict, release_meta: dict) -> None:
    """Track a torrent that is already in qBittorrent instead of adding it again.

    It is tagged only when it is already ours; another app's torrent is
    borrowed for the import and otherwise left alone.
    """
    existing_hash = str(torrent.get('hash') or '').strip().lower()
    logger.warning(
        'Download job %s: using qBit torrent hash=%s that is already there for release %r instead of adding it',
        dj.id,
        existing_hash,
        release_meta.get('title'),
    )
    _link_download_job_to_client_item(
        db, dj, client_type=ownership.QBITTORRENT, client_id=existing_hash,
        release_meta=release_meta, keep_started_at=True,
    )
    _publish_download_job(dj)
    _mark_qbt_download(db, dj, qbt, existing_hash, torrent=torrent)


def _note_indexer_rate_limited(db: Session, dj: DownloadJob, release_meta: dict, retry_after_seconds: float) -> None:
    """HTTP 429 while fetching: leave that indexer alone until Retry-After has passed.

    The release is not marked as failed. The job stays in searching and picks
    a release from another indexer, or waits when there is none.
    """
    indexer_id = release_meta.get('indexer_id')
    label = release_meta.get('indexer_name') or 'The indexer'
    if isinstance(indexer_id, int):
        _indexer_fetch_blocked_until[indexer_id] = time.time() + retry_after_seconds
        message = f'{label} is rate limited; trying other releases'
        if dj.error_message != message:
            dj.error_message = message
            db.commit()
            db.refresh(dj)
            _publish_download_job(dj)
    else:
        _hold_search(db, dj, f'{label} is rate limited; will retry', retry_after_seconds)
    logger.warning(
        'Download job %s: %s answered HTTP 429; not fetching from it for %d s',
        dj.id, label, int(retry_after_seconds),
    )


def _fetch_release_or_handle_failure(
    db: Session, dj: DownloadJob, library: Library, profile: LibraryProfile,
    prowlarr, release: dict, release_meta: dict, *, protocol: str, client_type: str,
):
    try:
        return release_fetch_service.fetch_release(prowlarr, release, protocol=protocol)
    except release_fetch_service.FetchRateLimited as exc:
        _note_indexer_rate_limited(db, dj, release_meta, exc.retry_after_seconds)
    except release_fetch_service.FetchError as exc:
        _retry_failed_download(
            db, dj, library, profile,
            reason=f'Could not fetch the release ({exc.reason})',
            failed_release_key=str(release_meta.get('key') or ''),
            attempted_client_type=client_type,
        )
    return None


def _submit_torrent_release(
    db: Session, dj: DownloadJob, library: Library, profile: LibraryProfile,
    prowlarr, qbt, sab, release: dict, release_meta: dict, *, indexer: dict | None,
) -> None:
    release_title = str(release_meta.get('title') or '')
    release_key = str(release_meta.get('key') or '')
    if not getattr(qbt, 'enabled', False):
        _retry_failed_download(
            db, dj, library, profile, reason='qBittorrent is not enabled',
            failed_release_key=release_key, attempted_client_type=ownership.QBITTORRENT,
        )
        return

    # The indexer's seed settings travel with the torrent. Without them the
    # torrent would seed under the wrong rules, so nothing is added yet.
    if indexer is None:
        logger.warning(
            'Download job %s: seed settings of indexer %s could not be read from Prowlarr; not adding yet',
            dj.id, release_meta.get('indexer_id'),
        )
        _hold_search(db, dj, 'Prowlarr indexer settings unreadable; will retry', _INDEXER_SETTINGS_RETRY_SECONDS)
        return
    limits = prowlarr_service.indexer_seed_settings(indexer, season_pack=_release_is_season_pack(release_title))

    # What qBittorrent already holds. Anything in here was added by someone
    # else (or an earlier add of ours) and is never submitted again.
    existing_torrents = download_client_service.list_qbt_torrents(qbt)
    if existing_torrents is None:
        _note_client_unreadable(ownership.QBITTORRENT)
        _wait_for_unreachable_client(db, dj, 'qBittorrent')
        return
    existing_torrent = _find_existing_qbt_torrent_for_release(release, existing_torrents)
    if existing_torrent is not None and str(existing_torrent.get('hash') or '').strip():
        _borrow_existing_qbt_torrent(db, dj, qbt, existing_torrent, release_meta)
        return

    fetched = _fetch_release_or_handle_failure(
        db, dj, library, profile, prowlarr, release, release_meta,
        protocol='torrent', client_type=ownership.QBITTORRENT,
    )
    if fetched is None:
        return
    existing_torrent = _qbt_torrent_with_any_hash(existing_torrents, fetched.hashes)
    if existing_torrent is not None and str(existing_torrent.get('hash') or '').strip():
        _borrow_existing_qbt_torrent(db, dj, qbt, existing_torrent, release_meta)
        return

    category = download_client_service.configured_category(qbt)
    token = download_client_service.new_qbt_one_time_tag()
    pending = {
        'state': _PENDING_SUBMITTING,
        'client': ownership.QBITTORRENT,
        'token': token,
        'category': category,
        'hashes': sorted(fetched.hashes),
        'limits': limits,
        'release': release_meta,
        'at': time.time(),
    }
    # Saved before the request so a timeout or restart looks for this add
    # instead of making it again.
    _store_pending_submission(db, dj, pending)
    outcome = download_client_service.add_qbt_torrent(
        qbt,
        category=category,
        one_time_tag=token,
        torrent_file=fetched.content if fetched.kind == release_fetch_service.TORRENT else None,
        magnet=fetched.magnet if fetched.kind == release_fetch_service.MAGNET else None,
        ratio_limit=limits.get('ratio_limit'),
        seeding_time_limit=limits.get('seeding_time_limit'),
    )
    if outcome == download_client_service.ADD_NOT_SENT:
        _store_pending_submission(db, dj, None)
        _note_client_unreadable(ownership.QBITTORRENT)
        _wait_for_unreachable_client(db, dj, 'qBittorrent')
        return
    pending['state'] = _PENDING_ANSWERED if outcome == download_client_service.ADD_ANSWERED else _PENDING_UNKNOWN
    pending['at'] = time.time()
    _store_pending_submission(db, dj, pending)

    # The torrent can take a moment to show up, so look a few times right away.
    for delay in (0.0, *_QBT_ADD_CONFIRM_DELAYS):
        if delay:
            time.sleep(delay)
        if _resolve_pending_qbt_submission(db, dj, library, profile, qbt, pending, final=False):
            return
    _resolve_pending_qbt_submission(db, dj, library, profile, qbt, pending, final=True)


def _resolve_pending_qbt_submission(
    db: Session, dj: DownloadJob, library: Library, profile: LibraryProfile, qbt, pending: dict, *, final: bool,
) -> bool:
    """Find out what became of a torrent add. Returns True when it is settled.

    The torrent carrying the one-time tag is ours. When there is none but the
    torrent itself is in qBittorrent, another app added it first and it is
    borrowed. Only when qBittorrent can be read, shows neither, and has had
    time to, does the add count as failed. While qBittorrent cannot be read
    the job waits: nothing is ever submitted again on a guess.
    """
    token = str(pending.get('token') or '')
    release_meta = _pending_release_meta(pending)
    tagged = download_client_service.find_qbt_torrents_by_tag(qbt, token) if getattr(qbt, 'enabled', False) else None
    if tagged is not None:
        tagged = [torrent for torrent in tagged if str(torrent.get('hash') or '').strip()]
    if tagged:
        _finish_owned_qbt_submission(db, dj, qbt, tagged[0], pending)
        return True
    if not final:
        return False
    all_torrents = download_client_service.list_qbt_torrents(qbt) if tagged is not None else None
    if all_torrents is None:
        if getattr(qbt, 'enabled', False):
            _note_client_unreadable(ownership.QBITTORRENT)
        _wait_for_unreachable_client(db, dj, 'qBittorrent')
        return False
    present = _qbt_torrent_with_any_hash(all_torrents, pending.get('hashes'))
    if present is not None and str(present.get('hash') or '').strip():
        if token and token in download_client_service.qbt_torrent_tags(present):
            _finish_owned_qbt_submission(db, dj, qbt, present, pending)
            return True
        # In qBittorrent without our one-time tag: another app added the same
        # torrent first and our add was turned down.
        _store_pending_submission(db, dj, None)
        _borrow_existing_qbt_torrent(db, dj, qbt, present, release_meta)
        return True
    if not _pending_settle_expired(db, dj, pending):
        message = 'Waiting for qBittorrent to confirm the download'
        if dj.error_message != message:
            dj.error_message = message
            db.commit()
            db.refresh(dj)
            _publish_download_job(dj)
        return False
    _store_pending_submission(db, dj, None)
    _retry_failed_download(
        db, dj, library, profile,
        reason='qBittorrent did not add the release',
        failed_release_key=str(release_meta.get('key') or ''),
        attempted_client_type=ownership.QBITTORRENT,
    )
    return True


def _confirm_qbt_share_limits(db: Session, dj: DownloadJob, qbt, torrent_hash: str, limits: object) -> None:
    """Check the indexer's seed limits arrived on the torrent; keep trying when not."""
    wanted = limits if isinstance(limits, dict) else {}
    ratio_limit = wanted.get('ratio_limit')
    seeding_time_limit = wanted.get('seeding_time_limit')
    if ratio_limit is None and seeding_time_limit is None:
        return
    if download_client_service.ensure_qbt_share_limits(
        qbt, torrent_hash, ratio_limit=ratio_limit, seeding_time_limit=seeding_time_limit,
    ):
        if dj.pending_submission:
            _store_pending_submission(db, dj, None)
        return
    logger.warning(
        'Download job %s: seed limits not confirmed on torrent %s yet; will retry', dj.id, torrent_hash,
    )
    _store_pending_submission(db, dj, _limits_pending_record(torrent_hash, wanted))


def _limits_pending_record(torrent_hash: str, limits: object) -> dict | None:
    """What is kept on the job until the indexer's seed limits are confirmed on its torrent."""
    wanted = limits if isinstance(limits, dict) else {}
    if wanted.get('ratio_limit') is None and wanted.get('seeding_time_limit') is None:
        return None
    return {'state': _PENDING_LIMITS, 'hash': torrent_hash, 'limits': wanted}


def _finish_owned_qbt_submission(db: Session, dj: DownloadJob, qbt, torrent: dict, pending: dict) -> None:
    """Record a torrent our add created, link the job to it and drop the one-time tag."""
    # The hash comes from qBittorrent: v1, v2 and hybrid torrents are listed
    # under different ids, so it is never computed here.
    torrent_hash = ownership.normalize_client_id(ownership.QBITTORRENT, torrent.get('hash'))
    token = str(pending.get('token') or '')
    category = str(pending.get('category') or '').strip() or download_client_service.configured_category(qbt)
    ownership.record_owned_item(db, ownership.QBITTORRENT, torrent_hash, category=category)
    # The limits stay on record with the job until they are confirmed, so a
    # restart right here cannot lose them.
    _link_download_job_to_client_item(
        db, dj, client_type=ownership.QBITTORRENT, client_id=torrent_hash,
        release_meta=_pending_release_meta(pending),
        pending=_limits_pending_record(torrent_hash, pending.get('limits')),
    )
    _publish_download_job(dj)
    logger.info('Download job %s now downloading via qbittorrent; hash=%s', dj.id, torrent_hash)
    download_client_service.clear_qbt_one_time_tag(qbt, token, torrent_hash)
    _confirm_qbt_share_limits(db, dj, qbt, torrent_hash, pending.get('limits'))
    if (
        download_client_service._QBT_TAG in download_client_service.qbt_torrent_tags(torrent)
        and str(torrent.get('category') or '') == category
    ):
        _tagged_job_ids.add(dj.id)
    else:
        _mark_qbt_download(db, dj, qbt, torrent_hash, max_attempts=1)
    _reconcile_duplicate_qbt_downloads(db, qbt)


def _submit_usenet_release(
    db: Session, dj: DownloadJob, library: Library, profile: LibraryProfile,
    prowlarr, qbt, sab, release: dict, release_meta: dict,
) -> None:
    release_title = str(release_meta.get('title') or '')
    release_key = str(release_meta.get('key') or '')
    if not getattr(sab, 'enabled', False):
        _retry_failed_download(
            db, dj, library, profile, reason='SABnzbd is not enabled',
            failed_release_key=release_key, attempted_client_type=ownership.SABNZBD,
        )
        return

    known_ids = download_client_service.list_sab_nzo_ids(sab)
    if known_ids is None:
        _note_client_unreadable(ownership.SABNZBD)
        _wait_for_unreachable_client(db, dj, 'SABnzbd')
        return
    existing_nzo = download_client_service.find_sab_nzo_for_release(sab, release_title) if release_title else ''
    if existing_nzo is None:
        # Could not look: whether SABnzbd already has this release is unknown,
        # so nothing is fetched or uploaded until it answers again.
        _note_client_unreadable(ownership.SABNZBD)
        _wait_for_unreachable_client(db, dj, 'SABnzbd')
        return
    if existing_nzo:
        logger.warning(
            'Download job %s: using SABnzbd job %s that is already there for release %r instead of adding it',
            dj.id,
            existing_nzo,
            release_title,
        )
        _link_download_job_to_client_item(
            db, dj, client_type=ownership.SABNZBD, client_id=existing_nzo,
            release_meta=release_meta, keep_started_at=True,
        )
        _publish_download_job(dj)
        _categorize_sab_download(db, dj, sab, existing_nzo)
        _sync_sab_download_job_state_from_client(db, dj, sab)
        return

    fetched = _fetch_release_or_handle_failure(
        db, dj, library, profile, prowlarr, release, release_meta,
        protocol='usenet', client_type=ownership.SABNZBD,
    )
    if fetched is None:
        return

    category = download_client_service.configured_category(sab)
    pending = {
        'state': _PENDING_SUBMITTING,
        'client': ownership.SABNZBD,
        'category': category,
        'known_ids': sorted(known_ids),
        'release': release_meta,
        'at': time.time(),
    }
    _store_pending_submission(db, dj, pending)
    outcome, nzo_id = download_client_service.add_sab_nzb(
        sab, nzb=fetched.content or b'', name=release_title, category=category,
    )
    if outcome == download_client_service.ADD_ACCEPTED and nzo_id:
        _finish_owned_sab_submission(db, dj, sab, nzo_id, pending)
        return
    if outcome == download_client_service.ADD_NOT_SENT:
        _store_pending_submission(db, dj, None)
        _note_client_unreadable(ownership.SABNZBD)
        _wait_for_unreachable_client(db, dj, 'SABnzbd')
        return
    if outcome == download_client_service.ADD_REJECTED:
        _store_pending_submission(db, dj, None)
        _retry_failed_download(
            db, dj, library, profile, reason='SABnzbd rejected the NZB',
            failed_release_key=release_key, attempted_client_type=ownership.SABNZBD,
        )
        return
    pending['state'] = _PENDING_UNKNOWN
    pending['at'] = time.time()
    _store_pending_submission(db, dj, pending)
    _resolve_pending_sab_submission(db, dj, library, profile, sab, pending)


def _find_submitted_sab_job(sab, pending: dict) -> tuple[bool, list[str]]:
    """Look for the SABnzbd job an upload created: (readable, matching ids).

    Ours is a job that was not there before the upload, carries exactly the
    release name it was uploaded under and sits in the category it was
    uploaded with. A job with that name in another app's category is theirs.
    """
    items = download_client_service.list_sab_items(sab) if getattr(sab, 'enabled', False) else None
    if items is None:
        return False, []
    known = {str(value) for value in (pending.get('known_ids') or [])}
    release_key = _normalize_release_key(re.sub(r'\.nzb$', '', str(_pending_release_meta(pending).get('title') or ''), flags=re.IGNORECASE))
    wanted_category = (
        str(pending.get('category') or '').strip() or download_client_service.configured_category(sab)
    ).lower()
    # SABnzbd files an upload under its Default category only when the
    # category it was sent with does not exist there.
    default_is_ours: bool | None = None
    matches: list[str] = []
    if release_key:
        for item in items:
            nzo_id = str(item.get('nzo_id') or '').strip()
            if not nzo_id or nzo_id in known:
                continue
            names = {
                _normalize_release_key(re.sub(r'\.nzb$', '', str(name), flags=re.IGNORECASE))
                for name in (item.get('names') or [])
            }
            if release_key not in names:
                continue
            item_category = str(item.get('category') or '').strip().lower()
            if item_category == wanted_category:
                matches.append(nzo_id)
                continue
            if item_category not in ('', '*', 'default'):
                continue  # another app's job with the same name: never ours
            if default_is_ours is None:
                categories = download_client_service.get_sab_categories(sab)
                if categories is None:
                    return False, []  # cannot tell yet: wait, as for an unreadable client
                default_is_ours = wanted_category not in {name.lower() for name in categories}
            if default_is_ours:
                matches.append(nzo_id)
    return True, matches


def _resolve_pending_sab_submission(
    db: Session, dj: DownloadJob, library: Library, profile: LibraryProfile, sab, pending: dict,
) -> bool:
    """Find out what became of an NZB upload that got no usable answer."""
    readable, matches = _find_submitted_sab_job(sab, pending)
    if not readable:
        if getattr(sab, 'enabled', False):
            _note_client_unreadable(ownership.SABNZBD)
        _wait_for_unreachable_client(db, dj, 'SABnzbd')
        return False
    if len(matches) == 1:
        _finish_owned_sab_submission(db, dj, sab, matches[0], pending)
        return True
    if len(matches) > 1:
        # Several new jobs with this exact name: which one is ours cannot be
        # told, so one is tracked for the import and none is recorded as ours.
        logger.warning(
            'Download job %s: %d new SABnzbd jobs match the uploaded release; tracking %s without owning it',
            dj.id, len(matches), matches[0],
        )
        _link_download_job_to_client_item(
            db, dj, client_type=ownership.SABNZBD, client_id=matches[0],
            release_meta=_pending_release_meta(pending),
        )
        _categorized_sab_job_ids.add(dj.id)
        if not _sync_sab_download_job_state_from_client(db, dj, sab):
            _publish_download_job(dj)
        return True
    if not _pending_settle_expired(db, dj, pending):
        message = 'Waiting for SABnzbd to confirm the download'
        if dj.error_message != message:
            dj.error_message = message
            db.commit()
            db.refresh(dj)
            _publish_download_job(dj)
        return False
    _store_pending_submission(db, dj, None)
    _retry_failed_download(
        db, dj, library, profile,
        reason='SABnzbd did not add the release',
        failed_release_key=str(_pending_release_meta(pending).get('key') or ''),
        attempted_client_type=ownership.SABNZBD,
    )
    return True


def _finish_owned_sab_submission(db: Session, dj: DownloadJob, sab, nzo_id: str, pending: dict) -> None:
    """Record an NZB our upload created and link the job to it."""
    category = str(pending.get('category') or '').strip() or download_client_service.configured_category(sab)
    ownership.record_owned_item(db, ownership.SABNZBD, nzo_id, category=category)
    _link_download_job_to_client_item(
        db, dj, client_type=ownership.SABNZBD, client_id=nzo_id,
        release_meta=_pending_release_meta(pending),
    )
    logger.info('Download job %s now downloading via sabnzbd; nzo=%s', dj.id, nzo_id)
    # The category and priority went in with the upload: nothing to change.
    _categorized_sab_job_ids.add(dj.id)
    _reconcile_duplicate_sab_downloads(db, sab)
    if not _sync_sab_download_job_state_from_client(db, dj, sab):
        _publish_download_job(dj)


def _resolve_pending_submission(
    db: Session, dj: DownloadJob, library: Library, profile: LibraryProfile, qbt, sab, pending: dict,
) -> None:
    """Settle a submission left open by a timeout or a restart before anything else."""
    if pending.get('client') == ownership.SABNZBD:
        if _client_is_waiting(ownership.SABNZBD):
            _wait_for_unreachable_client(db, dj, 'SABnzbd')
            return
        _resolve_pending_sab_submission(db, dj, library, profile, sab, pending)
        return
    if _client_is_waiting(ownership.QBITTORRENT):
        _wait_for_unreachable_client(db, dj, 'qBittorrent')
        return
    _resolve_pending_qbt_submission(db, dj, library, profile, qbt, pending, final=True)


def _settle_pending_submission_of_tracked_job(db: Session, dj: DownloadJob, qbt, sab) -> None:
    """Finish what a submission left behind on a job that is already being tracked.

    Either the seed limits still have to be confirmed on the job's torrent, or
    the job was pointed at another item while its own add was still open; the
    item that add created is then recorded as ours so it is not left behind
    with its one-time tag.
    """
    pending = _load_pending_submission(dj)
    if pending is None:
        if dj.pending_submission:
            _store_pending_submission(db, dj, None)
        return
    now = time.monotonic()
    if now < _pending_settle_retry_at.get(dj.id, 0.0):
        return
    _pending_settle_retry_at[dj.id] = now + _PENDING_SETTLE_RETRY_SECONDS

    if pending.get('state') == _PENDING_LIMITS:
        torrent_hash = str(pending.get('hash') or '')
        # The limits belong to the torrent we added, whatever the job tracks now.
        if not torrent_hash or ownership.get_owned_item(db, ownership.QBITTORRENT, torrent_hash) is None:
            _store_pending_submission(db, dj, None)
            return
        if not getattr(qbt, 'enabled', False):
            return
        limits = pending.get('limits') if isinstance(pending.get('limits'), dict) else {}
        if download_client_service.ensure_qbt_share_limits(
            qbt, torrent_hash,
            ratio_limit=limits.get('ratio_limit'), seeding_time_limit=limits.get('seeding_time_limit'),
        ):
            _store_pending_submission(db, dj, None)
        elif download_client_service.get_qbt_status(qbt, torrent_hash).get('not_found'):
            # The torrent is gone: there is nothing left to put limits on.
            _store_pending_submission(db, dj, None)
        return

    if pending.get('client') == ownership.SABNZBD:
        readable, matches = _find_submitted_sab_job(sab, pending)
        if not readable:
            return
        if len(matches) == 1:
            ownership.record_owned_item(
                db, ownership.SABNZBD, matches[0], category=str(pending.get('category') or '') or None,
            )
        if matches or _pending_settle_expired(db, dj, pending):
            _store_pending_submission(db, dj, None)
        return

    if not getattr(qbt, 'enabled', False):
        return
    token = str(pending.get('token') or '')
    tagged = download_client_service.find_qbt_torrents_by_tag(qbt, token)
    if tagged is None:
        return
    for torrent in tagged:
        torrent_hash = ownership.normalize_client_id(ownership.QBITTORRENT, torrent.get('hash'))
        if not torrent_hash:
            continue
        ownership.record_owned_item(
            db, ownership.QBITTORRENT, torrent_hash, category=str(pending.get('category') or '') or None,
        )
        download_client_service.clear_qbt_one_time_tag(qbt, token, torrent_hash)
        limits = pending.get('limits') if isinstance(pending.get('limits'), dict) else {}
        download_client_service.ensure_qbt_share_limits(
            qbt, torrent_hash,
            ratio_limit=limits.get('ratio_limit'), seeding_time_limit=limits.get('seeding_time_limit'),
        )
    if tagged or _pending_settle_expired(db, dj, pending):
        _store_pending_submission(db, dj, None)


def _qbt_torrent_added_recently(torrent: dict) -> bool:
    try:
        added_on = float(torrent.get('added_on') or 0)
    except (TypeError, ValueError):
        return False
    return added_on > 0 and time.time() - added_on < _QBT_ONE_TIME_TAG_MIN_AGE_SECONDS


def _cleanup_orphaned_qbt_one_time_tags(db: Session, qbt, *, force: bool = False) -> int:
    """Remove one-time tags that no open submission needs any more.

    A one-time tag normally lives for a few seconds. One is left behind when
    removing it failed, or when its job was deleted or closed while the add
    was still open. A torrent still carrying such a tag was added by
    Optimizarr (nothing else uses these tags), so it is recorded as ours
    before the tag is taken off.
    """
    global _last_qbt_one_time_tag_cleanup_monotonic
    if not getattr(qbt, 'enabled', False) or _client_is_waiting(ownership.QBITTORRENT):
        return 0
    now = time.monotonic()
    if not force and now - _last_qbt_one_time_tag_cleanup_monotonic < _QBT_ONE_TIME_TAG_CLEANUP_INTERVAL_SECONDS:
        return 0
    _last_qbt_one_time_tag_cleanup_monotonic = now

    tags = download_client_service.list_qbt_tags(qbt)
    if tags is None:
        return 0
    one_time_tags = sorted({tag.strip().lower() for tag in tags if download_client_service.is_qbt_one_time_tag(tag)})
    if not one_time_tags:
        return 0

    # Read after the tag list: a tag that is in qBittorrent was saved on its
    # job before the add was made, so an open submission is always seen here.
    open_statuses = {
        DownloadJobStatus.pending.value,
        DownloadJobStatus.searching.value,
        *_ACTIVE_DOWNLOAD_POLL_STATUSES,
    }
    in_use: set[str] = set()
    rows = db.query(DownloadJob).filter(DownloadJob.pending_submission.is_not(None)).all()
    for row in rows:
        pending = _load_pending_submission(row)
        if pending and pending.get('token') and row.status in open_statuses:
            in_use.add(str(pending.get('token')).strip().lower())
    for parked in db.query(DownloadOpenSubmission).all():
        try:
            token = str(json.loads(parked.payload).get('token') or '').strip().lower()
        except (TypeError, ValueError, AttributeError):
            token = ''
        if token:
            in_use.add(token)

    removed = 0
    for tag in one_time_tags:
        if tag in in_use:
            continue
        tagged = download_client_service.find_qbt_torrents_by_tag(qbt, tag)
        if tagged is None:
            continue
        if any(_qbt_torrent_added_recently(torrent) for torrent in tagged):
            # Possibly an add that is still being settled, here or by another
            # Optimizarr using this qBittorrent: leave it for a later pass.
            continue
        cleared = True
        for torrent in tagged:
            torrent_hash = ownership.normalize_client_id(ownership.QBITTORRENT, torrent.get('hash'))
            if not torrent_hash:
                continue
            if ownership.get_owned_item(db, ownership.QBITTORRENT, torrent_hash) is None:
                ownership.record_owned_item(
                    db, ownership.QBITTORRENT, torrent_hash,
                    category=str(torrent.get('category') or '').strip() or None,
                )
            cleared = download_client_service.clear_qbt_one_time_tag(qbt, tag, torrent_hash) and cleared
        if not tagged:
            cleared = download_client_service.clear_qbt_one_time_tag(qbt, tag)
        if cleared:
            removed += 1
    if removed:
        logger.info('Removed %d leftover qBittorrent one-time tag(s)', removed)
    return removed


def _note_client_unreadable(client_type: str) -> None:
    _client_unreadable_until[client_type] = time.monotonic() + _CLIENT_UNREADABLE_WAIT_SECONDS


def _client_is_waiting(client_type: str) -> bool:
    until = _client_unreadable_until.get(client_type)
    return until is not None and time.monotonic() < until


def _readable_download_clients(qbt, sab) -> tuple[bool, bool]:
    """Which enabled download clients can be read right now: (qBittorrent, SABnzbd).

    A client that failed is not asked again until its wait is over.
    """
    qbt_ready = False
    if getattr(qbt, 'enabled', False) and not _client_is_waiting(ownership.QBITTORRENT):
        if download_client_service.list_qbt_torrents(qbt) is None:
            _note_client_unreadable(ownership.QBITTORRENT)
        else:
            qbt_ready = True
    sab_ready = False
    if getattr(sab, 'enabled', False) and not _client_is_waiting(ownership.SABNZBD):
        if download_client_service.list_sab_nzo_ids(sab) is None:
            _note_client_unreadable(ownership.SABNZBD)
        else:
            sab_ready = True
    return qbt_ready, sab_ready


def _wait_for_unreachable_client(db: Session, dj: DownloadJob, client_label: str) -> None:
    """Keep a job searching, without searching, while its download client cannot be read.

    Without knowing what is already in the client, a grab could not be told
    apart from another app's download, so nothing is searched for or grabbed
    until the client answers again. Called on every poll during the wait, so
    it only writes when something changes.
    """
    message = f'{client_label} unreachable; will retry'
    if dj.error_message == message:
        return
    dj.error_message = message
    dj.created_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(dj)
    _publish_download_job(dj)
    logger.warning(
        'Download job %s: %s could not be read; not searching until it answers (next try in about %d min)',
        dj.id, client_label, _CLIENT_UNREADABLE_WAIT_SECONDS // 60,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Remove completed: finished qBittorrent seeds
# ─────────────────────────────────────────────────────────────────────────────

def _qbt_path_key(value: object) -> str:
    text = str(value or '').strip().replace('\\', '/')
    while len(text) > 1 and text.endswith('/'):
        text = text[:-1]
    return text


def _qbt_content_path_is_shared(torrent: dict, all_torrents: list[dict]) -> bool:
    """True when another torrent uses the same files (or the path is unknown)."""
    own_hash = str(torrent.get('hash') or '').strip().lower()
    own_path = _qbt_path_key(torrent.get('content_path'))
    if not own_path:
        return True  # cannot prove the files are exclusively ours
    for other in all_torrents:
        if str(other.get('hash') or '').strip().lower() == own_hash:
            continue
        other_path = _qbt_path_key(other.get('content_path'))
        if not other_path:
            save_path = _qbt_path_key(other.get('save_path'))
            name = str(other.get('name') or '').strip()
            if not save_path or not name:
                return True  # cannot rule out that it uses the same files
            other_path = f'{save_path}/{name}'
        if other_path == own_path or other_path.startswith(own_path + '/') or own_path.startswith(other_path + '/'):
            return True
    return False


def _paths_overlap(left: str, right: str) -> bool:
    return bool(left and right) and (
        left == right or left.startswith(right + '/') or right.startswith(left + '/')
    )


def _download_job_still_needs_qbt_torrent(db: Session, torrent: dict) -> bool:
    """True when a DownloadJob that is not finished with it references the torrent.

    Jobs normally reference the hash. A job without a hash (adopted from the
    completed folder, or grabbed without a hash coming back) is matched by
    the files it points at or by title instead.
    """
    torrent_hash = str(torrent.get('hash') or '').strip().lower()
    rows = (
        db.query(DownloadJob.status)
        .filter(func.lower(DownloadJob.download_hash) == torrent_hash)
        .all()
    )
    if any(status not in _QBT_SEED_RELEASED_JOB_STATUSES for (status,) in rows):
        return True

    hashless_jobs = (
        db.query(DownloadJob)
        .filter(
            DownloadJob.download_hash.is_(None),
            DownloadJob.status.notin_(list(_QBT_SEED_RELEASED_JOB_STATUSES) + [DownloadJobStatus.pending.value]),
        )
        .all()
    )
    if not hashless_jobs:
        return False
    content_path = _qbt_path_key(torrent.get('content_path'))
    torrent_keys = _download_identity_keys(str(torrent.get('name') or ''))
    for job in hashless_jobs:
        if str(job.client_type or 'qbittorrent').lower() != 'qbittorrent':
            continue
        job_paths = [_qbt_path_key(job.downloaded_file_path)]
        try:
            review = json.loads(job.review_data or '{}')
        except (TypeError, ValueError):
            review = {}
        if isinstance(review, dict):
            job_paths.append(_qbt_path_key(review.get('save_path')))
            for candidate in review.get('candidates') or []:
                if isinstance(candidate, dict):
                    job_paths.append(_qbt_path_key(candidate.get('path')))
        if any(_paths_overlap(path, content_path) for path in job_paths if path):
            return True
        if job.status == DownloadJobStatus.searching.value:
            continue  # looking for a new release; an old seed of the same title is not needed
        job_keys = _download_identity_keys(job.source_file_path) | _download_identity_keys(job.release_name)
        if torrent_keys and not torrent_keys.isdisjoint(job_keys):
            return True
    return False


def _qbt_finished_seed_removal_decision(
    db: Session,
    qbt,
    torrent: dict,
    all_torrents: list[dict],
    prefs: dict,
    now: float,
) -> tuple[str, bool] | None:
    """Return (limit reached, delete files) when a torrent may be removed.

    Every condition must hold: stopped at 100%, owned by Optimizarr, a seeding
    limit that applies to it was reached, and no DownloadJob still needs it.
    """
    torrent_hash = str(torrent.get('hash') or '').strip().lower()
    if not torrent_hash:
        return None
    if str(torrent.get('state') or '') not in download_client_service.QBT_FINISHED_SEED_STATES:
        return None
    try:
        progress = float(torrent.get('progress'))
    except (TypeError, ValueError):
        return None
    if progress < 1.0:
        return None
    reason = download_client_service.qbt_seeding_limit_reached(
        torrent,
        prefs,
        now=now,
        last_seen_seeding=_qbt_last_seen_seeding.get(torrent_hash),
    )
    if not reason:
        return None  # includes a torrent stopped by hand before its limit
    if not ownership.qbt_torrent_is_owned(db, qbt, torrent):
        return None
    if _download_job_still_needs_qbt_torrent(db, torrent):
        return None
    return reason, not _qbt_content_path_is_shared(torrent, all_torrents)


def _note_seeding_qbt_torrents(torrents: list[dict], now: float) -> None:
    seeding_states = download_client_service._QBT_COMPLETE_STATES - download_client_service.QBT_FINISHED_SEED_STATES
    present: set[str] = set()
    for torrent in torrents:
        torrent_hash = str(torrent.get('hash') or '').strip().lower()
        if not torrent_hash:
            continue
        present.add(torrent_hash)
        if str(torrent.get('state') or '') in seeding_states:
            _qbt_last_seen_seeding[torrent_hash] = now
    for gone in set(_qbt_last_seen_seeding) - present:
        _qbt_last_seen_seeding.pop(gone, None)


def _remove_completed_qbt_torrents(db: Session, qbt=None) -> int:
    """Remove owned torrents (and their files) that qBittorrent finished seeding.

    Mirrors Sonarr/Radarr's "Remove Completed". The library copy is a hard
    link or a copy, so deleting the torrent's files never touches it. If
    preferences or torrents cannot be read the run is skipped: missing data
    is never treated as permission to delete.
    """
    if qbt is None:
        qbt = download_client_service.get_or_create_qbt_settings(db)
    if not getattr(qbt, 'enabled', False) or not getattr(qbt, 'remove_completed', False):
        return 0

    prefs = download_client_service.get_qbt_preferences(qbt)
    torrents = download_client_service.list_qbt_torrents(qbt) if prefs is not None else None
    if prefs is None or torrents is None:
        logger.warning('Remove completed: qBittorrent preferences or torrents unreadable; skipping this run')
        return 0

    now = time.time()
    _note_seeding_qbt_torrents(torrents, now)

    removed = 0
    for torrent in torrents:
        if _qbt_finished_seed_removal_decision(db, qbt, torrent, torrents, prefs, now) is None:
            continue
        torrent_hash = str(torrent.get('hash') or '').strip().lower()

        # Re-read everything right before deleting and check again.
        fresh_prefs = download_client_service.get_qbt_preferences(qbt)
        fresh_torrents = download_client_service.list_qbt_torrents(qbt) if fresh_prefs is not None else None
        if fresh_prefs is None or fresh_torrents is None:
            logger.warning('Remove completed: qBittorrent became unreadable; stopping this run')
            break
        fresh = next(
            (t for t in fresh_torrents if str(t.get('hash') or '').strip().lower() == torrent_hash),
            None,
        )
        decision = (
            _qbt_finished_seed_removal_decision(db, qbt, fresh, fresh_torrents, fresh_prefs, time.time())
            if fresh is not None
            else None
        )
        if decision is None:
            logger.info('Remove completed: torrent %s changed before the delete; leaving it', torrent_hash)
            continue
        reason, delete_files = decision

        def _still_removable(info: dict, _hash=torrent_hash, _torrents=fresh_torrents, _prefs=fresh_prefs) -> bool:
            return _qbt_finished_seed_removal_decision(
                db, qbt, {**info, 'hash': _hash}, _torrents, _prefs, time.time(),
            ) is not None

        if not download_client_service.remove_finished_qbt_seed(
            qbt, torrent_hash, delete_files=delete_files, confirm=_still_removable,
        ):
            continue
        removed += 1
        _qbt_last_seen_seeding.pop(torrent_hash, None)
        ownership.forget_owned_item(db, ownership.QBITTORRENT, torrent_hash)
        logger.info(
            'Remove completed: removed qBittorrent torrent %r (hash=%s) after it reached its seeding limit '
            '(%s); files %s',
            fresh.get('name'),
            torrent_hash,
            reason,
            'deleted' if delete_files else 'kept because another torrent shares them or the path is unknown',
        )
    return removed


def _run_qbt_remove_completed() -> None:
    db = SessionLocal()
    try:
        _remove_completed_qbt_torrents(db)
    except Exception:
        logger.exception('Remove completed run failed')
    finally:
        db.close()


def _maybe_start_qbt_remove_completed(*, force: bool = False) -> bool:
    """Start a finished-seed removal run if one is due and none is running."""
    global _last_qbt_remove_completed_monotonic, _qbt_remove_completed_thread
    with _qbt_remove_completed_lock:
        now_monotonic = time.monotonic()
        if not force and now_monotonic - _last_qbt_remove_completed_monotonic < _QBT_REMOVE_COMPLETED_INTERVAL_SECONDS:
            return False
        if _qbt_remove_completed_thread is not None and _qbt_remove_completed_thread.is_alive():
            return False
        _last_qbt_remove_completed_monotonic = now_monotonic
        _qbt_remove_completed_thread = threading.Thread(
            target=_run_qbt_remove_completed,
            name='qbt-remove-completed',
            daemon=True,
        )
        _qbt_remove_completed_thread.start()
        return True


# ─────────────────────────────────────────────────────────────────────────────
# Processing: downloading → complete/failed/timed_out
# ─────────────────────────────────────────────────────────────────────────────

def _process_downloading_jobs(db: Session) -> None:
    qbt = download_client_service.get_or_create_qbt_settings(db)
    sab = download_client_service.get_or_create_sab_settings(db)
    _cleanup_stale_qbt_torrents(db, qbt)
    _reconcile_duplicate_qbt_downloads(db, qbt)
    _reconcile_duplicate_sab_downloads(db, sab)

    jobs = (
        db.query(DownloadJob)
        .filter(DownloadJob.status.in_(_ACTIVE_DOWNLOAD_POLL_STATUSES))
        .all()
    )

    # Fetch SAB's queue/history once per tick and share it across every
    # tracked job below, instead of each job independently re-fetching SAB's
    # entire queue -- with a large backlog that N+1 pattern means N full-queue
    # HTTP requests per second against SABnzbd's API instead of one.
    sab_snapshot: tuple[dict, dict] | None = None
    if getattr(sab, 'enabled', False) and any(str(dj.client_type or '') == 'sabnzbd' for dj in jobs):
        queue_data, history_data = download_client_service.get_sab_queue_and_history_snapshot(sab)
        if queue_data is not None and history_data is not None:
            sab_snapshot = (queue_data, history_data)

    for dj in jobs:
        # Isolate each job: one failing row must not starve the rest every tick.
        job_id = dj.id
        try:
            _check_download_progress(db, dj, qbt, sab, sab_snapshot=sab_snapshot)
        except Exception:
            logger.exception('Download job %s: progress check failed; continuing with remaining jobs', job_id)
            db.rollback()

    # Seed limits still to be confirmed, or an add left open, on a job that is
    # no longer polled (it finished, failed or was closed in the meantime).
    # Pending and searching jobs are left to the search loop, which links the
    # job to the download its add created.
    leftovers = (
        db.query(DownloadJob)
        .filter(
            DownloadJob.pending_submission.is_not(None),
            DownloadJob.status.notin_([
                *_ACTIVE_DOWNLOAD_POLL_STATUSES,
                DownloadJobStatus.pending.value,
                DownloadJobStatus.searching.value,
            ]),
        )
        .all()
    )
    for dj in leftovers:
        job_id = dj.id
        try:
            _settle_pending_submission_of_tracked_job(db, dj, qbt, sab)
        except Exception:
            logger.exception('Download job %s: settling its submission record failed', job_id)
            db.rollback()


def _rekeyed_owned_qbt_torrent(db: Session, dj: DownloadJob, torrents: list[dict] | None) -> dict | None:
    """Our torrent, when qBittorrent lists it under another id than the one on record.

    A magnet link may name only the v1 hash. When the metadata arrives and
    the torrent turns out to be a hybrid, qBittorrent lists it under its
    (shortened) v2 hash from then on. It is the same torrent, so the
    ownership record moves with it. A torrent added after our record was
    made is someone else's re-add and is left alone.
    """
    old_hash = ownership.normalize_client_id(ownership.QBITTORRENT, dj.download_hash)
    row = ownership.get_owned_item(db, ownership.QBITTORRENT, old_hash) if old_hash else None
    if row is None:
        return None
    for torrent in torrents or []:
        new_hash = ownership.normalize_client_id(ownership.QBITTORRENT, torrent.get('hash'))
        if not new_hash or new_hash == old_hash:
            continue
        v1 = str(torrent.get('infohash_v1') or '').strip().lower()
        v2 = str(torrent.get('infohash_v2') or '').strip().lower()
        if old_hash not in (v1, v2) and not (v2 and v2[:40] == old_hash):
            continue
        if not ownership._row_covers_torrent(row, torrent):
            continue
        category = row.category
        ownership.record_owned_item(db, ownership.QBITTORRENT, new_hash, category=category)
        ownership.forget_owned_item(db, ownership.QBITTORRENT, old_hash)
        pending = _load_pending_submission(dj)
        if pending is not None and pending.get('state') == _PENDING_LIMITS and pending.get('hash') == old_hash:
            pending['hash'] = new_hash
            dj.pending_submission = json.dumps(pending, sort_keys=True)
        logger.info(
            'Download job %s: qBittorrent now lists our torrent %s as %s; ownership record moved',
            dj.id, old_hash, new_hash,
        )
        return torrent
    return None


def _check_download_progress(db: Session, dj: DownloadJob, qbt, sab, *, sab_snapshot: tuple[dict, dict] | None = None) -> None:
    library = db.query(Library).filter(Library.id == dj.library_id).first()
    if library is None or library.profile is None:
        _mark_failed(db, dj, 'Library or profile not found')
        return

    profile = library.profile
    client_type = dj.client_type or 'qbittorrent'
    if dj.pending_submission:
        _settle_pending_submission_of_tracked_job(db, dj, qbt, sab)

    invalid_qbt_hash = False
    if client_type == 'qbittorrent' and dj.download_hash and not _normalize_qbt_info_hash(dj.download_hash):
        logger.warning(
            'Download job %s: stored qBit hash %r is not a valid infohash; recovering from qBit by release/source',
            dj.id,
            dj.download_hash,
        )
        invalid_qbt_hash = True
        dj.download_hash = None
        db.commit()
        db.refresh(dj)

    # If the hash is unknown (grab succeeded but Prowlarr returned no hash),
    # look up the torrent in qBit using the release name stored at grab time.
    if not dj.download_hash and client_type == 'qbittorrent' and qbt.enabled:
        all_torrents = download_client_service.get_all_qbt_torrents(qbt)

        recovered: dict | None = None

        if dj.release_name:
            # Primary strategy: exact name match against the release title
            # Prowlarr sent to qBit.  This is unambiguous regardless of how many
            # other torrents exist in the client.
            name_matches = [t for t in all_torrents if t.get('name') == dj.release_name]
            if len(name_matches) == 1:
                recovered = name_matches[0]
                logger.info(
                    'Download job %s: recovered hash via release name %r',
                    dj.id, dj.release_name,
                )
            elif len(name_matches) > 1:
                # Duplicate torrents with the same name — pick the newest one.
                recovered = max(name_matches, key=lambda t: t.get('added_on', 0))
                logger.info(
                    'Download job %s: %d torrents named %r; picked newest',
                    dj.id, len(name_matches), dj.release_name,
                )
            else:
                # qBit names can differ from the original indexer title (e.g.
                # post-grab metadata normalization). Try fuzzy matching before
                # giving up and waiting.
                recovered = _find_qbt_torrent_for_release(dj, all_torrents)
                if recovered is not None:
                    logger.info(
                        'Download job %s: recovered hash via fuzzy release match for %r',
                        dj.id, dj.release_name,
                    )
                else:
                    if invalid_qbt_hash:
                        _retry_failed_download(
                            db,
                            dj,
                            library,
                            profile,
                            reason='Stored qBittorrent hash was invalid and no matching torrent was found',
                            failed_release_key=_release_selection_key_from_job(dj),
                        )
                        return
                    logger.debug(
                        'Download job %s: release %r not found in qBit yet; waiting',
                        dj.id, dj.release_name,
                    )
                    return
        else:
            # Fallback for jobs grabbed before release_name was stored: use
            # timestamp filtering as before.
            job_ts = dj.created_at.replace(tzinfo=timezone.utc).timestamp()
            recent = [t for t in all_torrents if t.get('added_on', 0) >= job_ts]
            if not recent:
                if invalid_qbt_hash:
                    _retry_failed_download(
                        db,
                        dj,
                        library,
                        profile,
                        reason='Stored qBittorrent hash was invalid and no recent torrent was found',
                        failed_release_key=_release_selection_key_from_job(dj),
                    )
                    return
                logger.debug('Download job %s: no recent qBit torrent found yet; waiting', dj.id)
                return
            if len(recent) == 1:
                recovered = recent[0]
            else:
                logger.warning(
                    'Download job %s: %d recent qBit torrents and no release_name to disambiguate — waiting',
                    dj.id, len(recent),
                )
                recovered_hash = _recover_qbt_hash_for_job(dj, all_torrents)
                if not recovered_hash:
                    if invalid_qbt_hash:
                        _retry_failed_download(
                            db,
                            dj,
                            library,
                            profile,
                            reason='Stored qBittorrent hash was invalid and no matching torrent was found',
                            failed_release_key=_release_selection_key_from_job(dj),
                        )
                        return
                    return
                recovered = next((t for t in all_torrents if str(t.get('hash', '')).lower() == recovered_hash), None)
                if recovered is None:
                    return

        recovered_hash = recovered['hash'].lower()
        logger.info('Download job %s: recovered hash %s', dj.id, recovered_hash)
        dj.download_hash = recovered_hash
        db.commit()
        db.refresh(dj)
        # A torrent found by matching is never recorded as ours: it is tagged
        # only when an ownership record or the legacy rule already covers it.
        _mark_qbt_download(db, dj, qbt, recovered_hash, torrent=recovered)

    # If SAB grab succeeded but Prowlarr didn't return NZO id, recover by
    # matching release name against queue/history and wait until it appears.
    if not dj.download_hash and client_type == 'sabnzbd' and sab.enabled:
        recovered_item = _find_sab_queue_item_for_download_job(dj, sab)
        recovered_nzo = str(recovered_item.get('nzo_id') or '').strip() if recovered_item else ''
        if not recovered_nzo and dj.release_name:
            # None (SABnzbd could not be read) waits below, like "not there yet".
            recovered_nzo = download_client_service.find_sab_nzo_for_release(sab, dj.release_name)
        if recovered_nzo:
            dj.download_hash = recovered_nzo
            db.commit()
            db.refresh(dj)
            logger.info('Download job %s: recovered SABnzbd NZO id %s', dj.id, recovered_nzo)
            _categorize_sab_download(db, dj, sab, recovered_nzo)
        else:
            if dj.release_name:
                logger.debug(
                    'Download job %s: SABnzbd NZO id not found yet for release %r; waiting',
                    dj.id,
                    dj.release_name,
                )
                return
            else:
                logger.debug('Download job %s: no release_name for SABnzbd hash recovery yet; waiting', dj.id)
                return

    # If the initial tag attempt failed (e.g. torrent wasn't indexed in qBit
    # yet when we grabbed it), retry with a few quick attempts each monitoring
    # loop until confirmed.
    if dj.id not in _tagged_job_ids and client_type == 'qbittorrent' and qbt.enabled and dj.download_hash:
        _mark_qbt_download(db, dj, qbt, dj.download_hash, max_attempts=3)
    if dj.id not in _categorized_sab_job_ids and client_type == 'sabnzbd' and sab.enabled and dj.download_hash:
        # New/recovered SAB jobs are categorized at the moment they are linked.
        # After a process restart this in-memory set is empty, but reapplying
        # category/priority to every existing SAB row can perturb SAB's queue.
        _categorized_sab_job_ids.add(dj.id)

    if client_type == 'qbittorrent' and qbt.enabled and _qbt_hash_mismatches_tv_download_job(dj, qbt):
        logger.warning(
            'Download job %s: qBittorrent hash %s belongs to a different TV episode; unlinking and retrying search',
            dj.id,
            dj.download_hash,
        )
        dj.download_hash = None
        dj.status = DownloadJobStatus.searching.value
        dj.progress_percent = 0
        dj.progress_observed = False
        dj.eta_seconds = None
        dj.download_speed_bps = None
        dj.error_message = 'qBittorrent item belongs to a different episode; retrying search'
        db.commit()
        db.refresh(dj)
        _publish_download_job(dj)
        return

    if client_type == 'sabnzbd' and sab.enabled and _sab_nzo_mismatches_tv_download_job(dj, sab):
        logger.warning(
            'Download job %s: SAB NZO %s belongs to a different TV episode; unlinking and retrying search',
            dj.id,
            dj.download_hash,
        )
        dj.download_hash = None
        dj.status = DownloadJobStatus.searching.value
        dj.progress_percent = 0
        dj.progress_observed = False
        dj.eta_seconds = None
        dj.download_speed_bps = None
        dj.error_message = 'SABnzbd item belongs to a different episode; retrying search'
        db.commit()
        db.refresh(dj)
        _publish_download_job(dj)
        return

    if client_type == 'sabnzbd' and sab_snapshot is not None:
        status = download_client_service.get_sab_status_from_snapshot(dj.download_hash or '', sab_snapshot[0], sab_snapshot[1])
    else:
        status = download_client_service.get_download_status(client_type, qbt, sab, dj.download_hash or '')

    if status.get('status_unavailable'):
        logger.warning(
            'Download job %s: %s status unavailable; keeping current state=%s progress=%s',
            dj.id,
            client_type,
            dj.status,
            dj.progress_percent,
        )
        return

    if client_type == 'sabnzbd' and dj.download_hash and not status.get('not_found'):
        _categorized_sab_job_ids.add(dj.id)

    # qBittorrent can occasionally return a stale hash from the grab response.
    # If the lookup appears missing (0% and not complete), try re-matching by
    # release name and continue tracking the real torrent instead of appearing
    # stuck at 0% indefinitely.
    if (
        client_type == 'qbittorrent'
        and qbt.enabled
        and dj.download_hash
        and not status.get('is_complete')
        and not status.get('is_moving')
        and not status.get('is_waiting')
        and int(status.get('progress_percent', 0) or 0) == 0
        # A torrent Optimizarr added itself is known by the hash qBittorrent
        # gave it: it is found and simply has not started. Only hashes from
        # before the ownership records can be stale.
        and (
            status.get('not_found')
            or ownership.get_owned_item(db, ownership.QBITTORRENT, dj.download_hash) is None
        )
    ):
        all_torrents = download_client_service.get_all_qbt_torrents(qbt)
        replacement = (
            _rekeyed_owned_qbt_torrent(db, dj, all_torrents)
            or _find_qbt_torrent_for_release(dj, all_torrents)
        )
        if replacement and replacement.get('hash'):
            replacement_hash = replacement['hash'].lower()
            if replacement_hash != dj.download_hash:
                logger.warning(
                    'Download job %s: replacing stale qBit hash %s with %s via release-name match',
                    dj.id, dj.download_hash, replacement_hash,
                )
                dj.download_hash = replacement_hash
                _tagged_job_ids.discard(dj.id)
                db.commit()
                db.refresh(dj)
                _mark_qbt_download(db, dj, qbt, replacement_hash, torrent=replacement, max_attempts=3)
            status = {
                'progress_percent': int((replacement.get('progress', 0) or 0) * 100),
                'eta_seconds': replacement.get('eta'),
                'download_speed_bps': replacement.get('dlspeed'),
                **download_client_service.qbt_state_flags(replacement.get('state', '')),
                'qbt_state': replacement.get('state', ''),
                'save_path': replacement.get('content_path') or replacement.get('save_path'),
                'not_found': False,
            }

    # If the tracked item was removed/not found in the client, retry by
    # searching for another release instead of immediately falling back.
    if status.get('not_found'):
        if client_type == 'qbittorrent' and qbt.enabled:
            all_torrents = download_client_service.get_all_qbt_torrents(qbt)
            replacement = (
                _rekeyed_owned_qbt_torrent(db, dj, all_torrents)
                or _find_qbt_torrent_for_release(dj, all_torrents)
            )
            if replacement and replacement.get('hash'):
                replacement_hash = str(replacement.get('hash') or '').strip().lower()
                logger.warning(
                    'Download job %s: qBit lookup missed torrent %s; recovered existing torrent %s via release match',
                    dj.id,
                    dj.download_hash,
                    replacement_hash,
                )
                dj.download_hash = replacement_hash
                _tagged_job_ids.discard(dj.id)
                db.commit()
                db.refresh(dj)
                _mark_qbt_download(db, dj, qbt, replacement_hash, torrent=replacement, max_attempts=3)
                status = {
                    'progress_percent': int((replacement.get('progress', 0) or 0) * 100),
                    'eta_seconds': replacement.get('eta'),
                    'download_speed_bps': replacement.get('dlspeed'),
                    **download_client_service.qbt_state_flags(replacement.get('state', '')),
                    'qbt_state': replacement.get('state', ''),
                    'save_path': replacement.get('content_path') or replacement.get('save_path'),
                    'not_found': False,
                }
        elif client_type == 'sabnzbd' and sab.enabled:
            replacement_item = _find_sab_queue_item_for_download_job(dj, sab)
            replacement_nzo = str(replacement_item.get('nzo_id') or '').strip() if replacement_item else ''
            if not replacement_nzo and dj.release_name:
                replacement_nzo = download_client_service.find_sab_nzo_for_release(sab, dj.release_name)
                if replacement_nzo is None:
                    # Could not look. "Not in SABnzbd" is not known, so the job
                    # is not sent off to search again: try on the next poll.
                    logger.warning('Download job %s: SABnzbd could not be read while looking for its job; waiting', dj.id)
                    return
            if replacement_nzo:
                logger.warning(
                    'Download job %s: SAB lookup missed NZO %s; recovered existing NZO %s via release match',
                    dj.id,
                    dj.download_hash,
                    replacement_nzo,
                )
                dj.download_hash = replacement_nzo
                _categorized_sab_job_ids.discard(dj.id)
                db.commit()
                db.refresh(dj)
                _categorize_sab_download(db, dj, sab, replacement_nzo)
                status = download_client_service.get_download_status(client_type, qbt, sab, replacement_nzo)
                if status.get('not_found'):
                    status = {
                        'progress_percent': int(dj.progress_percent or 0),
                        'eta_seconds': dj.eta_seconds,
                        'download_speed_bps': dj.download_speed_bps,
                        'is_complete': False,
                        'is_moving': False,
                        'is_waiting': True,
                        'is_stalled': False,
                        'sab_status': 'Recovered',
                        'save_path': None,
                        'not_found': False,
                    }
        if status.get('not_found'):
            if _client_tracking_grace_active(dj):
                logger.info(
                    'Download job %s: %s item not visible yet; waiting within %ss tracking grace before retrying',
                    dj.id,
                    client_type,
                    _CLIENT_TRACKING_GRACE_SECONDS,
                )
                return
            _retry_failed_download(
                db,
                dj,
                library,
                profile,
                reason=f'Removed from {client_type}',
                failed_release_key=_release_selection_key_from_job(dj),
            )
            return
    progress = status.get('progress_percent', 0)
    try:
        progress = int(float(progress))
    except (TypeError, ValueError):
        progress = 0
    progress = max(0, min(100, progress))

    is_complete = bool(status.get('is_complete'))
    is_moving = bool(status.get('is_moving')) and not is_complete
    is_repairing = bool(status.get('is_repairing')) and not is_complete
    is_unpacking = bool(status.get('is_unpacking')) and not is_complete
    if (is_moving or is_repairing or is_unpacking) and progress == 0 and int(dj.progress_percent or 0) > 0:
        # Clients can report 0% while post-download processing is in progress.
        # Keep the last known progress to avoid UI regressions/jumps.
        progress = int(dj.progress_percent or 0)

    eta_seconds = status.get('eta_seconds')
    eta_seconds = int(eta_seconds) if isinstance(eta_seconds, (int, float)) and eta_seconds >= 0 else None
    speed_bps = status.get('download_speed_bps')
    speed_bps = int(speed_bps) if isinstance(speed_bps, (int, float)) and speed_bps >= 0 else None

    # SAB queue position is authoritative even when an item has partial bytes
    # from an earlier start. qBit can report waiting while bytes are moving, so
    # only suppress qBit waiting when progress is nonzero.
    if client_type == 'sabnzbd':
        is_waiting = bool(status.get('is_waiting'))
    else:
        is_waiting = bool(status.get('is_waiting')) and client_type == 'qbittorrent' and progress <= 0
    # qBittorrent reports a user-initiated pause via its own 'is_paused' flag
    # (a torrent can be paused at any progress level, unlike the qBit
    # is_waiting gate above which only applies at 0% progress).
    is_paused = client_type == 'qbittorrent' and bool(status.get('is_paused'))
    if is_paused:
        expected_status = DownloadJobStatus.paused.value
        eta_seconds = None
        speed_bps = 0
    elif is_waiting:
        sab_status = str(status.get('sab_status') or '').strip().lower()
        expected_status = (
            DownloadJobStatus.paused.value
            if client_type == 'sabnzbd' and sab_status == 'paused'
            else DownloadJobStatus.queued.value
        )
        eta_seconds = None
        speed_bps = 0
    else:
        if is_moving:
            expected_status = DownloadJobStatus.moving.value
        elif is_repairing:
            expected_status = DownloadJobStatus.repairing.value
        elif is_unpacking:
            expected_status = DownloadJobStatus.unpacking.value
        else:
            expected_status = DownloadJobStatus.downloading.value
    should_update = (
        progress != dj.progress_percent
        or eta_seconds != dj.eta_seconds
        or speed_bps != dj.download_speed_bps
        or dj.status != expected_status
        or not dj.progress_observed
    )
    if should_update:
        dj.status = expected_status
        dj.progress_percent = progress
        dj.eta_seconds = eta_seconds
        dj.download_speed_bps = speed_bps
        dj.progress_observed = True
        db.commit()
        db.refresh(dj)
        _publish_download_job(dj, client_queue_position=status.get('client_queue_position'))

    # Always check for completion BEFORE applying the timeout.  A download that
    # finished just as the deadline elapsed should be imported, not discarded.
    if is_complete:
        if dj.eta_seconds != 0:
            dj.eta_seconds = 0
            dj.download_speed_bps = 0
            db.commit()
            db.refresh(dj)
            _publish_download_job(dj, client_queue_position=status.get('client_queue_position'))
        save_path = status.get('save_path')
        if save_path:
            _complete_without_path_since.pop(dj.id, None)
            logger.info('Download job %s complete; save_path=%r', dj.id, save_path)
            _import_file(db, dj, save_path, library, profile, qbt, sab)
            return
        client_name = _CLIENT_DISPLAY_NAMES.get(client_type, client_type or 'The download client')
        client_state = str(status.get('sab_status') or status.get('qbt_state') or '').strip() or 'unknown'
        now_monotonic = time.monotonic()
        waiting_since = _complete_without_path_since.setdefault(dj.id, now_monotonic)
        waited = now_monotonic - waiting_since
        if waited < _COMPLETE_WITHOUT_PATH_GRACE_SECONDS:
            if waited == 0:
                logger.warning(
                    'Download job %s: %s reports the download complete (state=%s) but gave no save path yet; '
                    'waiting up to %ss',
                    dj.id,
                    client_name,
                    client_state,
                    _COMPLETE_WITHOUT_PATH_GRACE_SECONDS,
                )
            return
        _complete_without_path_since.pop(dj.id, None)
        _mark_failed(
            db,
            dj,
            f'{client_name} reported the download complete (state: {client_state}) but gave no save path '
            f'after {_COMPLETE_WITHOUT_PATH_GRACE_SECONDS}s',
        )
        _fallback_to_encode(db, dj, library, profile)
        return

    if status.get('is_failed'):
        # Unlike a transient stall, this means the client has already given up
        # on the item (e.g. SAB moved it to History as "Failed", or qBit
        # reports 'error'/'missingFiles') -- nothing will change without a
        # retry, so don't wait out the generic download timeout.
        # Clean up the abandoned client-side entry first so it doesn't sit
        # there orphaned (and collide as a "duplicate" with whatever gets
        # re-grabbed next for the same title).
        _cleanup_download_client(dj, qbt, sab, delete_files=True)
        _retry_failed_download(
            db,
            dj,
            library,
            profile,
            reason=f'Download failed in {client_type}',
            failed_release_key=_release_selection_key_from_job(dj),
            client_cleanup_done=True,
        )
        return

    if status.get('is_stalled'):
        # Download clients can report transient stalled states even though the
        # item may later resume or the client may still be managing the queue.
        # Keep tracking the same job and rely on the normal timeout path for
        # genuinely long-lived stalls so the eventual completed item can still
        # be imported.
        logger.debug(
            'Download job %s: %s reported stalled state; continuing to monitor before retrying',
            dj.id,
            client_type,
        )

    if is_paused or is_waiting:
        # Client-side queueing/pausing is intentional backpressure, not a bad
        # release. Keep the timeout clock parked while the client isn't
        # actively transferring so a paused or queued job never times out.
        dj.download_started_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(dj)
        state_label = status.get('qbt_state') or status.get('sab_status') or 'queued'
        logger.debug(
            'Download job %s: %s state=%s; %s in client without consuming retry timeout',
            dj.id,
            client_type,
            state_label,
            'paused' if is_paused else 'waiting',
        )
        return

    # Timeout check: only applied when the download is not yet complete.
    # Use download_started_at (when the torrent was sent to the client) as the
    # timeout reference so that jobs created in a previous run don't immediately
    # time out when the app restarts.  Fall back to created_at for rows that
    # pre-date the download_started_at column.
    timeout_minutes = int(getattr(profile, 'download_timeout_minutes', 60) or 60)
    timeout_reference = dj.download_started_at or dj.created_at
    if timeout_reference.tzinfo is None:
        timeout_reference = timeout_reference.replace(tzinfo=timezone.utc)
    elapsed = datetime.now(timezone.utc) - timeout_reference
    if elapsed > timedelta(minutes=timeout_minutes):
        # As above: remove the timed-out item from the client before giving up
        # on it, so it doesn't keep occupying a queue slot (and potentially
        # finish later as an untracked orphan/duplicate) after Optimizarr has
        # already moved on to a different release.
        _cleanup_download_client(dj, qbt, sab, delete_files=True)
        _retry_failed_download(
            db,
            dj,
            library,
            profile,
            reason=f'Download timed out after {timeout_minutes} minutes',
            failed_release_key=_release_selection_key_from_job(dj),
            client_cleanup_done=True,
        )


# ─────────────────────────────────────────────────────────────────────────────
# Import: move downloaded file from complete dir to library
# ─────────────────────────────────────────────────────────────────────────────

def _cleanup_replaced_after_download_import(db: Session, dj: DownloadJob) -> tuple[int, list[int]]:
    removed_files, affected_job_ids, affected_download_job_ids = cleanup_replaced_optimized_outputs(
        db,
        library_id=dj.library_id,
        source_path=dj.source_file_path,
        keep_output_path=dj.imported_file_path,
        current_download_job_id=dj.id,
    )
    if removed_files:
        logger.info(
            'Removed %s replaced artifact(s) for completed download job %s; affected_jobs=%s',
            removed_files,
            dj.id,
            affected_job_ids + affected_download_job_ids,
        )
    return removed_files, affected_download_job_ids


# A sample or extra is only set aside when it is this small next to the
# largest video of the payload; a marked file of similar size stays a candidate.
_SAMPLE_MAX_SIZE_RATIO = 0.3


def _is_sample_or_extra_video(candidate: Path, root: Path) -> bool:
    try:
        folders = candidate.relative_to(root).parts[:-1]
    except ValueError:
        folders = ()
    if any(is_extras_directory_name(folder) for folder in folders):
        return True
    if has_extra_suffix(candidate):
        return True
    return bool(re.search(r'(?:^|[^a-z0-9])(?:sample|trailer)(?:$|[^a-z0-9])', candidate.stem.lower()))


def _video_candidates_in_path(save_path: str) -> list[Path]:
    """Video files of a completed payload, largest first.

    Release samples and extras next to a much larger video are left out, so
    they neither count as a second candidate nor get imported.
    """
    root = Path(save_path)
    if root.is_file():
        return [root] if root.suffix.lower() in download_client_service.MEDIA_SUFFIXES else []
    if not root.is_dir():
        return []
    try:
        sized = sorted(
            (
                (candidate.stat().st_size, candidate)
                for candidate in root.rglob('*')
                if candidate.is_file() and candidate.suffix.lower() in download_client_service.MEDIA_SUFFIXES
            ),
            key=lambda entry: (-entry[0], str(entry[1]).lower()),
        )
    except OSError:
        return []
    if not sized:
        return []
    size_limit = sized[0][0] * _SAMPLE_MAX_SIZE_RATIO
    return [
        candidate
        for index, (size, candidate) in enumerate(sized)
        if index == 0 or size > size_limit or not _is_sample_or_extra_video(candidate, root)
    ]


def _assess_download_for_import(
    dj: DownloadJob,
    save_path: str,
    profile: LibraryProfile,
) -> tuple[Path | None, dict]:
    """Inspect a completed payload without modifying it.

    Automatic import requires independent agreement from the selected release,
    payload filename, actual probed resolution, and candidate count. Anything
    weaker is retained in the download directory for explicit review.
    """
    candidates = _video_candidates_in_path(save_path)
    target_resolution = int(getattr(profile, 'target_resolution', 1080) or 1080)
    release_title = str(dj.release_name or Path(save_path).name or '').strip()
    release_matches = _release_matches_source_title(release_title, dj.source_file_path)
    expected_edition = _expected_movie_edition(dj.source_file_path)
    release_edition_matches = _release_matches_edition(release_title, expected_edition)
    inspected: list[dict] = []
    for candidate in candidates:
        try:
            size_bytes = candidate.stat().st_size
        except OSError:
            size_bytes = None
        height = probe_video_height(str(candidate))
        width = probe_video_width(str(candidate))
        codec = probe_video_codec(str(candidate))
        duration_seconds = probe_video_duration(str(candidate))
        inspected.append(
            {
                'path': str(candidate),
                'name': candidate.name,
                'size_bytes': size_bytes,
                'width': width,
                'height': height,
                'codec': codec,
                'duration_seconds': round(duration_seconds, 1) if duration_seconds is not None else None,
                'title_matches': _release_matches_source_title(candidate.name, dj.source_file_path),
                'edition_matches': expected_edition is None or movie_path_edition(str(candidate)) == expected_edition,
                'resolution_matches': dimensions_match_target_box(width, height, target_resolution),
            }
        )

    reasons: list[str] = []
    if not inspected:
        reasons.append('No supported video file was found')
    if len(inspected) > 1:
        reasons.append(f'{len(inspected)} video files require a selection')
    if not release_matches:
        reasons.append('The completed release title does not confidently match the source title/year')
    if not release_edition_matches:
        reasons.append('The completed release title does not confidently match the source movie edition')

    selected = inspected[0] if inspected else None
    if selected is not None:
        if not selected['title_matches']:
            reasons.append('The downloaded video filename does not confidently match the source title/year')
        if not selected['edition_matches']:
            reasons.append('The downloaded video path does not confidently match the source movie edition')
        if selected['height'] is None:
            reasons.append('The downloaded video resolution could not be verified')
        elif not selected['resolution_matches']:
            actual_resolution = (
                f"{selected['width']}x{selected['height']}"
                if selected.get('width') is not None
                else f"{selected['height']}p"
            )
            reasons.append(
                f"Actual video resolution is {actual_resolution}; expected the {target_resolution}p target box"
            )

    # The job's release name says what was asked for, not what this payload is:
    # recovery can hand over a download another app added. A sequel or remake
    # repeats the title words, so the payload's own file or folder name has to
    # give the film's year before it is imported without a person looking.
    payload_gives_year = selected is None or not all(
        _release_lacks_source_movie_year(name, dj.source_file_path)
        for name in (selected['name'], Path(save_path).name)
    )
    if not payload_gives_year:
        reasons.append(
            "The download's own name does not give the film's year, so it cannot be told apart from a sequel or remake"
        )

    high_confidence = bool(
        len(inspected) == 1
        and payload_gives_year
        and release_matches
        and release_edition_matches
        and selected
        and selected['title_matches']
        and selected['edition_matches']
        and selected['resolution_matches']
    )
    # Reasons that make the payload itself wrong, as opposed to unclear: a
    # release for other media, or a video that is not the wanted resolution.
    # Without a release name the title was read from the folder, which can be
    # obfuscated; a resolution that could not be probed is unknown, not wrong.
    has_release_name = bool(str(dj.release_name or '').strip())
    definitive_mismatch = bool(
        (has_release_name and (not release_matches or not release_edition_matches))
        or (selected is not None and selected['height'] is not None and not selected['resolution_matches'])
    )
    review = {
        'definitive_mismatch': definitive_mismatch,
        'confidence': 'high' if high_confidence else ('low' if any(
            'does not confidently match' in reason or 'Actual video resolution' in reason
            for reason in reasons
        ) else 'medium'),
        'source_file_path': dj.source_file_path,
        'expected_title': _extract_source_title_and_year(dj.source_file_path)[0],
        'expected_year': _extract_source_title_and_year(dj.source_file_path)[1],
        'target_resolution': target_resolution,
        'release_name': release_title or None,
        'save_path': save_path,
        'reasons': reasons,
        'candidates': inspected,
    }
    return (Path(selected['path']) if high_confidence and selected else None), review


def _hold_download_for_review(db: Session, dj: DownloadJob, review: dict) -> None:
    already_awaiting_review = dj.status == DownloadJobStatus.needs_review.value
    dj.status = DownloadJobStatus.needs_review.value
    dj.progress_percent = 100
    dj.eta_seconds = None
    dj.download_speed_bps = None
    dj.review_data = json.dumps(review, separators=(',', ':'))
    reasons = review.get('reasons') or []
    dj.error_message = 'Manual import review required: ' + '; '.join(str(reason) for reason in reasons)
    db.commit()
    db.refresh(dj)
    _publish_download_job(dj)
    logger.warning('Download job %s held for manual import review: %s', dj.id, '; '.join(reasons))
    if not already_awaiting_review:
        notification_service.enqueue_download_needs_review(dj, review)


def _path_is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _hold_failed_import_for_review(
    db: Session,
    dj: DownloadJob,
    review: dict | None,
    video_file: Path,
    save_path: str,
    exc: Exception,
) -> None:
    held = dict(review) if isinstance(review, dict) else {}
    candidates = [candidate for candidate in held.get('candidates') or [] if isinstance(candidate, dict)]
    if str(video_file) not in {str(candidate.get('path') or '') for candidate in candidates}:
        candidates.append({'path': str(video_file), 'name': video_file.name})
    held.update(
        {
            'confidence': 'medium',
            'definitive_mismatch': False,
            'source_file_path': dj.source_file_path,
            'save_path': held.get('save_path') or save_path,
            'reasons': [f'File import failed: {exc}'],
            'candidates': candidates,
        }
    )
    _hold_download_for_review(db, dj, held)


def _import_temp_path(dj: DownloadJob, dest: Path) -> Path:
    return dest.parent / f'.optimizarr-import-{dj.id}-{int(time.time() * 1000)}{dest.suffix}'


def _place_downloaded_file(
    dj: DownloadJob,
    video_file: Path,
    dest: Path,
    save_path: str,
    *,
    keep_source: bool = False,
) -> None:
    """Place the downloaded file at dest, atomically replacing any existing file.

    Strategy differs by download client:
      qBittorrent — hard-link so both the library and the seed directory
                    reference the same inode; the original is never removed,
                    allowing qBit to keep seeding.  Falls back to a copy
                    (without deleting the source) if the library and the seed
                    dir are on different filesystems.
      SABnzbd     — move (rename on same fs, copy+delete across filesystems);
                    SABnzbd manages its own files so removing the original
                    is correct here.
      keep_source — a borrowed download (another app added it): hard-link
                    or copy like qBittorrent and never touch the original.
    New content is always staged at a temp path in dest's directory (or
    renamed directly) and then os.replace()d over dest, so an existing dest
    is never removed before its replacement is in place.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)

    def _copy_then_replace() -> None:
        temp_dest = _import_temp_path(dj, dest)
        try:
            shutil.copy2(video_file, temp_dest)
            os.replace(temp_dest, dest)
        except BaseException:
            temp_dest.unlink(missing_ok=True)
            raise

    if dj.client_type == 'qbittorrent' or keep_source:
        try:
            already_linked = dest.exists() and os.path.samefile(video_file, dest)
        except OSError:
            already_linked = False
        if already_linked:
            # A previous import already hard-linked this exact file. POSIX
            # rename() onto the same inode is a no-op that would leave the temp
            # link behind in the library.
            logger.info('Download job %s: %r is already linked at %r', dj.id, str(video_file), str(dest))
            return
        temp_dest = _import_temp_path(dj, dest)
        try:
            os.link(video_file, temp_dest)
        except OSError:
            # Cross-device or unsupported fs — copy without deleting source
            _copy_then_replace()
            logger.info('Download job %s: copied %r → %r (cross-device, original kept for seeding)',
                        dj.id, str(video_file), str(dest))
            return
        try:
            os.replace(temp_dest, dest)
        except BaseException:
            temp_dest.unlink(missing_ok=True)
            raise
        logger.info('Download job %s: hard linked %r → %r', dj.id, str(video_file), str(dest))
        return

    if _is_same_filesystem(video_file, dest.parent):
        try:
            os.replace(video_file, dest)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
            _copy_then_replace()
            _remove_imported_source(dj, video_file)
            logger.info(
                'Download job %s: copied %r → %r after cross-device rename failure',
                dj.id,
                str(video_file),
                str(dest),
            )
    else:
        _copy_then_replace()
        _remove_imported_source(dj, video_file)
    _cleanup_sab_import_source(save_path, video_file)


def _remove_imported_source(dj: DownloadJob, video_file: Path) -> None:
    """Remove the download's copy once the file is in the library.

    The import is done at this point, so a completed folder that cannot be
    written to must not turn it into a failure.
    """
    try:
        video_file.unlink(missing_ok=True)
    except OSError:
        logger.warning(
            'Download job %s: imported, but could not remove the source %r',
            dj.id,
            str(video_file),
            exc_info=True,
        )


def _import_file(
    db: Session,
    dj: DownloadJob,
    save_path: str,
    library: Library,
    profile: LibraryProfile,
    qbt,
    sab,
    *,
    selected_file_path: str | None = None,
    manual_approval: bool = False,
) -> None:
    """
    Import a completed download into the library.

    The download client moves files from its incomplete directory to its
    complete directory automatically.  Optimizarr only needs access to the
    complete directory; it reads the video file from there and moves/copies
    it to the library's media folder.
    """
    if manual_approval:
        video_file = Path(str(selected_file_path or ''))
        try:
            review = json.loads(dj.review_data or '{}')
        except (TypeError, ValueError, json.JSONDecodeError):
            review = {}
        allowed_paths = {
            str(candidate.get('path') or '')
            for candidate in review.get('candidates', [])
            if isinstance(candidate, dict)
        }
        if str(video_file) not in allowed_paths or not video_file.is_file():
            raise ValueError('Selected review candidate is missing or is not part of this download')
    else:
        video_file, review = _assess_download_for_import(dj, save_path, profile)
        if video_file is None:
            if not review.get('candidates'):
                logger.error('Download job %s: no video file found in %r', dj.id, save_path)
                _cleanup_download_client(dj, qbt, sab, save_path=save_path, delete_files=True)
                _retry_failed_download(
                    db,
                    dj,
                    library,
                    profile,
                    reason=f'No video file found in {save_path}',
                    failed_release_key=_release_selection_key_from_job(dj),
                    client_cleanup_done=True,
                )
                return
            client_type = str(dj.client_type or '').strip().lower()
            # An unclear SABnzbd payload (several videos, an obfuscated file
            # name) is held for review below; only a wrong one is replaced.
            if client_type == 'sabnzbd' and review.get('definitive_mismatch', True):
                reasons = '; '.join(str(reason) for reason in review.get('reasons', []))
                _cleanup_download_client(dj, qbt, sab, save_path=save_path, delete_files=True)
                _retry_failed_download(
                    db,
                    dj,
                    library,
                    profile,
                    reason=f'Completed SAB payload failed import validation: {reasons}',
                    failed_release_key=_release_selection_key_from_job(dj),
                    attempted_client_type='sabnzbd',
                    client_cleanup_done=True,
                )
                return
            if client_type == 'qbittorrent' and review.get('confidence') == 'low':
                reasons = '; '.join(str(reason) for reason in review.get('reasons', []))
                logger.warning(
                    'Download job %s: qBittorrent payload definitively failed validation; '
                    'torrent and payload retained for seeding before applying retry policy: %s',
                    dj.id,
                    reasons,
                )
                dj.error_message = f'qBittorrent payload rejected; retained for seeding: {reasons}'
                db.commit()
                _retry_failed_download(
                    db,
                    dj,
                    library,
                    profile,
                    reason=f'Completed qBittorrent payload failed import validation: {reasons}',
                    failed_release_key=_release_selection_key_from_job(dj),
                    attempted_client_type='qbittorrent',
                )
                return
            _hold_download_for_review(db, dj, review)
            return

    dj.status = DownloadJobStatus.importing.value
    dj.review_data = None
    dj.error_message = None
    dj.eta_seconds = None
    dj.download_speed_bps = None
    db.commit()
    _publish_download_job(dj)

    outcome = 'placed'
    dest: Path | None = None
    try:
        dj.downloaded_file_path = str(video_file)
        db.commit()

        # Build destination path mirroring encoding output naming
        dest = _download_import_destination(dj.source_file_path, profile)

        # Apply output conflict policy
        policy = str(profile.output_conflict_policy.value if hasattr(profile.output_conflict_policy, 'value') else profile.output_conflict_policy).lower()
        if not dest.exists() and policy != 'rename':
            # An output written under an older name (naming style or custom
            # suffix) is the same output: skip, or replace it in place.
            earlier_output = existing_output_for_source(
                dj.source_file_path,
                dest.suffix.lstrip('.'),
                getattr(profile, 'target_resolution', None),
                getattr(profile, 'output_suffix', None),
            )
            if earlier_output is not None:
                dest = earlier_output
        if _same_resolved_path(dest, Path(dj.source_file_path)):
            outcome = 'unsafe'
        elif dest.exists() and policy not in ('overwrite', 'rename'):
            outcome = 'skip'
        else:
            if dest.exists() and policy == 'rename':
                base_dest = dest
                version = 2
                while dest.exists():
                    dest = base_dest.with_name(f'{base_dest.stem}-v{version}{base_dest.suffix}')
                    version += 1
            # policy=overwrite: the new file is os.replace()d over dest, so the
            # existing output survives intact if placement fails part-way.
            # A download Optimizarr does not own is borrowed from another app:
            # link or copy it and leave the original where it is.
            keep_source = dj.client_type != 'qbittorrent' and not _download_job_client_item_is_owned(db, dj, qbt, sab)
            if keep_source:
                logger.info(
                    'Download job %s: %s item %s was not added by Optimizarr; importing a copy and leaving it in place',
                    dj.id,
                    dj.client_type or 'client',
                    dj.download_hash,
                )
            _place_downloaded_file(dj, video_file, dest, save_path, keep_source=keep_source)
    except Exception as exc:
        # Any failure after entering 'importing' must leave that state:
        # 'importing' is not polled, so the row would otherwise be stuck.
        logger.error('Download job %s: failed to import %r → %r: %s', dj.id, video_file, dest, exc)
        db.rollback()
        if _path_is_file(video_file):
            # The finished download is still there. A full or read-only
            # library disk is not a reason to delete it: keep it and let the
            # import be tried again from the review screen.
            _hold_failed_import_for_review(db, dj, review, video_file, save_path, exc)
            _stop_download_queue(f'Import error for job {dj.id}: {exc}')
            return
        _cleanup_download_client(dj, qbt, sab, save_path=save_path, delete_files=True)
        _mark_failed(db, dj, f'File import failed: {exc}')
        _stop_download_queue(f'Import error for job {dj.id}: {exc}')
        _fallback_to_encode(db, dj, library, profile)
        return

    if outcome == 'unsafe':
        logger.error('Download job %s: refusing import because destination matches source path: %r', dj.id, str(dest))
        _cleanup_download_client(dj, qbt, sab, save_path=save_path, delete_files=False)
        _mark_failed(db, dj, 'Import destination matches source path')
        _stop_download_queue(f'Unsafe import destination for job {dj.id}')
        return
    if outcome == 'skip':
        logger.info('Download job %s: output already exists and policy=skip; marking complete without import', dj.id)
        dj.status = DownloadJobStatus.complete.value
        dj.imported_file_path = str(dest)
        dj.eta_seconds = None
        dj.download_speed_bps = None
        dj.completed_at = datetime.now(timezone.utc)
        _, affected_download_job_ids = _cleanup_replaced_after_download_import(db, dj)
        db.commit()
        db.refresh(dj)
        _publish_download_job(dj)
        for affected_download_job in db.query(DownloadJob).filter(DownloadJob.id.in_(affected_download_job_ids)).all():
            _publish_download_job(affected_download_job)
        notification_service.enqueue_download_job_complete(dj)
        _cleanup_download_client(dj, qbt, sab, save_path=save_path, delete_files=True)
        return

    logger.info('Download job %s: imported %r → %r', dj.id, str(video_file), str(dest))
    dj.imported_file_path = str(dest)

    # Post-import validation: check if HDR tone-mapping is needed
    if getattr(profile, 'tone_map_hdr', False) and is_hdr_video(str(dest)):
        logger.info('Download job %s: imported file is HDR and tone_map_hdr=True; queuing encode', dj.id)
        try:
            height = probe_video_height(str(dest))
            encode_job = create_job(
                db,
                str(dest),
                library_id=library.id,
                profile=profile,
                source_resolution=height,
                source_width=probe_video_width(str(dest)),
                source_is_hdr=True,
            )
            dj.encode_job_id = encode_job.id
        except Exception as exc:
            logger.warning('Download job %s: failed to create tone-map encode job: %s', dj.id, exc)

    dj.status = DownloadJobStatus.complete.value
    dj.eta_seconds = None
    dj.download_speed_bps = None
    dj.completed_at = datetime.now(timezone.utc)
    try:
        _, affected_download_job_ids = _cleanup_replaced_after_download_import(db, dj)
        db.commit()
        db.refresh(dj)
        _publish_download_job(dj)
        for affected_download_job in db.query(DownloadJob).filter(DownloadJob.id.in_(affected_download_job_ids)).all():
            _publish_download_job(affected_download_job)
        notification_service.enqueue_download_job_complete(dj)
        _link_completed_downloads_to_waiting_jobs(db)
    except Exception:
        # The file is already placed in the library. Record the import as
        # complete rather than stranding the row in 'importing' (which is not
        # polled); never fall back to encode here.
        logger.exception('Download job %s: post-import bookkeeping failed; recording import as complete', dj.id)
        imported_path = str(dest)
        encode_job_id = dj.encode_job_id
        db.rollback()
        db.refresh(dj)
        dj.status = DownloadJobStatus.complete.value
        dj.imported_file_path = imported_path
        dj.encode_job_id = encode_job_id
        dj.eta_seconds = None
        dj.download_speed_bps = None
        dj.completed_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(dj)
        _publish_download_job(dj)

    # Clean up the download client entry after a successful import
    _cleanup_download_client(dj, qbt, sab, save_path=save_path, delete_files=True)

    # Notify Plex if configured
    try:
        from app.services.plex_service import trigger_scan_after_job
        trigger_scan_after_job(library.id)
    except Exception:
        pass

    # Wake the monitor immediately so the next queued search can begin without
    # waiting for the full idle poll interval.
    _wake_event.set()

    # Notify the discovery service so it can immediately scan for the next
    # eligible file rather than waiting for the next scheduled interval.
    if _on_job_complete:
        try:
            _on_job_complete()
        except Exception:
            pass


def _cleanup_download_client(
    dj: DownloadJob,
    qbt,
    sab,
    *,
    save_path: str | None = None,
    delete_files: bool = False,
) -> None:
    """
    Post-import client cleanup, for items Optimizarr owns only:
    - SABnzbd: remove the queue/history entry and optionally request file deletion.
    - qBittorrent: completed seeds remain untouched here (finished seeds are
      handled separately by _remove_completed_qbt_torrents); incomplete failed
      transfers may be removed when a retry explicitly requests deletion.
    A borrowed item (one another app added) is never changed or removed.
    """
    if not dj.download_hash or dj.client_type not in {'sabnzbd', 'qbittorrent'}:
        return
    if dj.client_type == 'sabnzbd' and sab is None:
        return
    if dj.client_type == 'qbittorrent' and (qbt is None or not delete_files):
        return

    db = object_session(dj)
    own_session = db is None
    if own_session:
        db = SessionLocal()
    try:
        if not _download_job_client_item_is_owned(db, dj, qbt, sab):
            logger.info(
                'Download job %s: leaving %s item %s alone; it was not added by Optimizarr',
                dj.id,
                dj.client_type,
                dj.download_hash,
            )
            return

        if dj.client_type == 'sabnzbd':
            if delete_files:
                removed = download_client_service.remove_sab_job(sab, dj.download_hash, delete_files=True)
                if removed:
                    ownership.forget_owned_item(db, ownership.SABNZBD, dj.download_hash)
                else:
                    # Keep the ownership record so orphan cleanup can retry.
                    download_client_service.delete_sab_history(sab, dj.download_hash)
            else:
                download_client_service.delete_sab_history(sab, dj.download_hash)
                ownership.forget_owned_item(db, ownership.SABNZBD, dj.download_hash)
            if delete_files and save_path:
                _purge_sab_completed_path(save_path, sab)
            return

        # The client service refuses this operation for completed/seeding
        # torrents, so retries can discard only an incomplete failed transfer.
        # A refused (completed) torrent keeps its ownership record so it can
        # be removed once qBittorrent has finished seeding it.
        if download_client_service.remove_qbt_torrent(qbt, dj.download_hash, delete_files=True):
            ownership.forget_owned_item(db, ownership.QBITTORRENT, dj.download_hash)
    finally:
        if own_session:
            db.close()


def _cleanup_orphaned_sab_completed_downloads(db: Session) -> int:
    """Remove completed Optimizarr-owned SAB payloads no active job needs.

    This repairs residue from older retry/import paths while keeping cleanup
    strictly scoped to SAB entries Optimizarr owns. The configured category is
    not proof of ownership: only jobs this app grabbed, or older jobs in the
    literal ``optimizarr`` category, qualify.
    """
    sab = download_client_service.get_or_create_sab_settings(db)
    if not getattr(sab, 'enabled', False):
        return 0

    active_nzo_ids = {
        str(value).strip().lower()
        for (value,) in (
            db.query(DownloadJob.download_hash)
            .filter(
                DownloadJob.client_type == 'sabnzbd',
                DownloadJob.download_hash.is_not(None),
                DownloadJob.status.in_(_CLIENT_TRACKED_DOWNLOAD_STATUSES),
            )
            .all()
        )
        if str(value or '').strip()
    }

    cleaned = 0
    for item in download_client_service.get_sab_completed_history_items(sab):
        nzo_id = str(item.get('nzo_id') or '').strip()
        if not nzo_id or nzo_id.lower() in active_nzo_ids:
            continue
        if not ownership.sab_item_is_owned(db, nzo_id, item.get('category')):
            continue

        removed = download_client_service.remove_sab_job(sab, nzo_id, delete_files=True)
        _purge_sab_completed_path(str(item.get('save_path') or ''), sab)
        if removed:
            cleaned += 1
            ownership.forget_owned_item(db, ownership.SABNZBD, nzo_id)
            logger.info('Removed orphaned Optimizarr SAB completion %s', nzo_id)

    return cleaned


_SAB_UNSAFE_PURGE_DIR_NAMES = {'', '.', '..', 'complete', 'completed', 'downloads', 'nzb', 'usenet'}


def _purge_sab_completed_path(save_path: str, sab=None) -> None:
    """Best-effort removal of a SAB completed path (file or per-release directory).

    A job without its own folder reports a shared folder as its path, so a
    directory is refused when it is SABnzbd's completed folder itself or is
    named like a category folder.
    """
    text = str(save_path or '').strip()
    if not text:
        return
    root = Path(text)
    try:
        if root.is_file():
            root.unlink(missing_ok=True)
            return
        if root.is_dir():
            # Guard against accidental deletion of very broad roots.
            name = root.name.lower()
            unsafe_names = set(_SAB_UNSAFE_PURGE_DIR_NAMES)
            unsafe_names.add(ownership.LEGACY_CATEGORY)
            if sab is None:
                logger.warning('SAB cleanup skipped directory %r: SABnzbd settings unavailable', str(root))
                return
            for part in download_client_service.configured_category(sab).lower().split('/'):
                unsafe_names.add(part)
            if name in unsafe_names:
                logger.warning('SAB cleanup skipped unsafe directory path: %r', str(root))
                return
            # Deleting a directory needs proof it is not a shared folder. If
            # SABnzbd cannot say what its folders are, nothing is deleted.
            completed_dir = download_client_service.get_sab_completed_dir(sab)
            category_folders = download_client_service.get_sab_category_folder_names(sab)
            if not completed_dir or category_folders is None:
                logger.warning('SAB cleanup skipped directory %r: SABnzbd folders could not be read', str(root))
                return
            if name in category_folders:
                logger.warning('SAB cleanup skipped SABnzbd category folder: %r', str(root))
                return
            if (
                _same_resolved_path(root, Path(completed_dir))
                or os.path.normcase(os.path.normpath(text)) == os.path.normcase(os.path.normpath(completed_dir))
            ):
                logger.warning('SAB cleanup skipped SABnzbd completed folder: %r', str(root))
                return
            shutil.rmtree(root)
    except OSError as exc:
        logger.warning('SAB cleanup failed for %r: %s', str(root), exc)


def _cleanup_sab_import_source(save_path: str, imported_source_file: Path) -> None:
    """Ensure SAB/Usenet source files are removed from completed storage.

    The import path already does move semantics for SAB, but this extra cleanup
    guarantees the imported video is not left behind in completed folders when
    edge cases occur. Empty parent folders are pruned conservatively.
    """
    if imported_source_file.exists():
        try:
            imported_source_file.unlink(missing_ok=True)
        except OSError:
            logger.debug('SAB import cleanup: could not remove source file %r', str(imported_source_file))

    root = Path(save_path)
    boundary = root if root.is_dir() else root.parent
    current = imported_source_file.parent
    while current and current.exists() and current.is_dir():
        try:
            current.rmdir()
        except OSError:
            break
        if current == boundary:
            break
        current = current.parent


def _is_same_filesystem(file_path: Path, target_dir: Path) -> bool:
    try:
        return os.stat(file_path).st_dev == os.stat(target_dir).st_dev
    except OSError:
        return False


def _same_resolved_path(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return left == right


def _normalize_release_key(value: str | None) -> str:
    if not value:
        return ''
    return re.sub(r'[^a-z0-9]+', '', value.lower())


def _build_completed_root_match_keys(dj: DownloadJob) -> list[str]:
    """Build broad-to-specific keys for completed-root directory matching.

    The persisted source path often includes metadata tags (imdb id, codec,
    quality blocks) that are not present in the qBit completed folder name.
    Include simplified title/year variants so restarts can still recover files
    like:
      source: Doctor Strange (2016) {imdb-...} [Bluray-2160p]...
      folder: Doctor Strange (2016) IMAX (1080p ...)
    """
    keys: list[str] = []

    # Existing keys.
    keys.append(_normalize_release_key(dj.release_name))

    source_stem = Path(dj.source_file_path).stem if dj.source_file_path else ''
    keys.append(_normalize_release_key(source_stem))

    # Remove bracketed metadata blocks before title/year extraction.
    clean = re.sub(r'\{[^}]*\}', ' ', source_stem)
    clean = re.sub(r'\[[^\]]*\]', ' ', clean)
    clean = re.sub(r'[._-]+', ' ', clean)
    clean = re.sub(r'\s+', ' ', clean).strip()

    year_match = re.search(r'\b(19|20)\d{2}\b', clean)
    if year_match:
        year = year_match.group(0)
        title = re.sub(r'[\s()\[\]{}._-]+$', '', clean[:year_match.start()]).strip()
        title_key = _normalize_release_key(title)
        if title_key:
            keys.append(_normalize_release_key(f'{title} {year}'))
            keys.append(title_key)
    else:
        title_key = _normalize_release_key(clean)
        if title_key:
            keys.append(title_key)

    # De-duplicate while preserving insertion order and prioritize specific
    # keys first to reduce accidental partial matches.
    seen: set[str] = set()
    unique = []
    for key in keys:
        if key and key not in seen:
            seen.add(key)
            unique.append(key)
    unique.sort(key=len, reverse=True)
    return unique


def _find_qbt_torrent_for_release(dj: DownloadJob, torrents: list[dict]) -> dict | None:
    expected_edition = _expected_movie_edition(dj.source_file_path)
    torrents = [t for t in torrents if _release_matches_edition(str(t.get('name') or ''), expected_edition)]
    if not torrents:
        logger.info('Download job %s match: no qBit torrents available for release matching', dj.id)
        return None

    if dj.release_name:
        exact = [t for t in torrents if t.get('name') == dj.release_name]
        if exact:
            # Prefer optimizarr-tagged torrents first, then newest.
            chosen = max(exact, key=lambda t: (1 if _is_optimizarr_tagged(t) else 0, t.get('added_on', 0)))
            logger.info(
                'Download job %s match: exact release-name match (%d candidate(s)); picked hash=%s name=%r',
                dj.id,
                len(exact),
                str(chosen.get('hash', '')).lower(),
                chosen.get('name'),
            )
            return chosen

    candidate_keys = [
        _normalize_release_key(dj.release_name),
        _normalize_release_key(Path(dj.source_file_path).stem),
    ]
    keys = []
    for key in candidate_keys:
        if key and key not in keys:
            keys.append(key)
    if not keys:
        logger.info('Download job %s match: no normalized key available from release/source name', dj.id)
        return None

    for key in keys:
        partial_matches = [
            t for t in torrents
            if key in _normalize_release_key(t.get('name', ''))
        ]
        if partial_matches:
            # Prefer optimizarr-tagged torrents first, then newest.
            chosen = max(partial_matches, key=lambda t: (1 if _is_optimizarr_tagged(t) else 0, t.get('added_on', 0)))
            logger.info(
                'Download job %s match: normalized key=%r matched %d torrent(s); picked hash=%s name=%r',
                dj.id,
                key,
                len(partial_matches),
                str(chosen.get('hash', '')).lower(),
                chosen.get('name'),
            )
            return chosen

    token_sources = [str(dj.release_name or '')]
    source_title, source_year = _extract_source_title_and_year(dj.source_file_path)
    if source_title:
        token_sources.append(source_title)

    token_matches: list[dict] = []
    quality_tokens = {'480p', '720p', '1080p', '2160p', '4k', 'h264', 'h265', 'x264', 'x265', 'hevc', 'av1'}
    for token_source in token_sources:
        source_tokens = {
            token for token in _title_tokens_for_matching(token_source)
            if token not in quality_tokens and not re.fullmatch(r'(?:19|20)\d{2}', token)
        }
        if len(source_tokens) < 2:
            continue
        for torrent in torrents:
            torrent_name = str(torrent.get('name') or '')
            ordered_tokens = _title_tokens_for_matching(torrent_name)
            torrent_tokens = set(ordered_tokens)
            if not source_tokens.issubset(torrent_tokens):
                continue
            # A sequel repeats the title words and adds its own before the
            # year ("28 Years Later" 2025, "28 Years Later The Bone Temple"
            # 2026). A release of the same film may be dated a year apart from
            # the library, so the year alone does not rule a torrent out; a
            # different year together with extra title words does.
            torrent_years = _years_named(torrent_name)
            if source_year is not None and torrent_years and source_year not in torrent_years:
                year_at = next(
                    (i for i, token in enumerate(ordered_tokens) if i and re.fullmatch(r'(?:19|20)\d{2}', token)),
                    len(ordered_tokens),
                )
                if set(ordered_tokens[:year_at]) - source_tokens:
                    continue
            token_matches.append(torrent)

    if token_matches:
        chosen = max(token_matches, key=lambda t: (1 if _is_optimizarr_tagged(t) else 0, t.get('added_on', 0)))
        logger.info(
            'Download job %s match: title-token match (%d candidate(s)); picked hash=%s name=%r',
            dj.id,
            len(token_matches),
            str(chosen.get('hash', '')).lower(),
            chosen.get('name'),
        )
        return chosen

    logger.info(
        'Download job %s match: no qBit name matched normalized keys=%s (release=%r source=%r)',
        dj.id,
        keys,
        dj.release_name,
        dj.source_file_path,
    )
    return None


def _find_completed_download_match(dj: DownloadJob, completed_root: str | None) -> str | None:
    if not completed_root:
        logger.info('Download job %s match: qBit completed root is not configured', dj.id)
        return None

    root = Path(completed_root)
    if not root.exists() or not root.is_dir():
        logger.info('Download job %s match: qBit completed root %r is missing or not a directory', dj.id, completed_root)
        return None

    keys = _build_completed_root_match_keys(dj)
    if not keys:
        logger.info('Download job %s match: no completed-root keys available for path matching', dj.id)
        return None

    expected_edition = _expected_movie_edition(dj.source_file_path)
    try:
        for candidate in root.iterdir():
            name_key = _normalize_release_key(candidate.name)
            if any(k and k in name_key for k in keys) and _release_matches_edition(candidate.name, expected_edition):
                found = download_client_service.find_video_in_path(str(candidate))
                if found:
                    logger.info(
                        'Download job %s match: completed-root match candidate=%r keys=%s',
                        dj.id,
                        str(candidate),
                        keys,
                    )
                    return str(candidate)
    except OSError:
        logger.info('Download job %s match: failed reading completed-root %r', dj.id, completed_root)
        return None
    if dj.id is None:
        logger.debug(
            'Download job %s match: no completed-root entry matched keys=%s in %r',
            dj.id,
            keys,
            completed_root,
        )
    else:
        logger.info(
            'Download job %s match: no completed-root entry matched keys=%s in %r',
            dj.id,
            keys,
            completed_root,
        )
    return None


def _release_title_matches_profile(title: str, profile: LibraryProfile) -> bool:
    title = (title or '').strip()
    if not title:
        return False

    release = {'title': title}
    title_lower = title.lower()
    tone_map_hdr = _coerce_bool(getattr(profile, 'tone_map_hdr', False))
    if not _release_matches_target_resolution(release, profile.target_resolution):
        return False
    if tone_map_hdr and _is_hdr_release(title_lower):
        return False

    allowed_codecs = _allowed_download_codecs(profile)
    detected_codecs = _detect_release_codecs(release)
    if detected_codecs and not (detected_codecs & allowed_codecs):
        return False

    quality_val = _quality_profile_value(profile)
    if quality_val == DownloadQualityProfileEnum.any.value:
        return True

    quality_class = _classify_release_quality_from_release(release)
    return quality_class == quality_val


def _reset_download_job_to_searching(db: Session, dj: DownloadJob) -> None:
    _cleanup_download_attempt_before_reset(db, dj)
    dj.status = DownloadJobStatus.searching.value
    dj.indexer_id = None
    dj.indexer_name = None
    dj.selected_release_key = None
    dj.download_hash = None
    dj.client_type = None
    dj.progress_percent = 0
    dj.progress_observed = False
    dj.eta_seconds = None
    dj.download_speed_bps = None
    db.commit()
    db.refresh(dj)
    _publish_download_job(dj)


# ─────────────────────────────────────────────────────────────────────────────
# Fallback + failure helpers
# ─────────────────────────────────────────────────────────────────────────────

_fallback_in_progress: set[int] = set()
_fallback_in_progress_lock = threading.Lock()
_ENCODE_TERMINAL_STATUSES = {'complete', 'failed', 'skipped', 'cancelled'}


def _requeue_paused_fallback_encode(db: Session, encode_job) -> None:
    """Re-queue a paused encode job that a download row was just handed to.

    create_job reuses any unfinished encode job for the same source. If that
    job was paused earlier, nothing would ever start it and the download row
    would wait forever. Only called at hand-off, so a pause the user makes
    afterwards is respected. Schedule pauses resume on their own.
    """
    if getattr(encode_job, 'status', None) != 'paused':
        return
    resumed = resume_job(db, encode_job.id)
    if resumed is None:
        return
    logger.info('Re-queued paused encode job %s for download fallback', resumed.id)
    broker.publish_job_update(
        {'id': resumed.id, 'status': resumed.status, 'source_path': resumed.source_path},
        throttle_progress=False,
    )
    broker.publish_system_event('job_resumed', job_id=resumed.id)


def reconcile_waiting_encode_downloads(db: Session) -> int:
    """Repair waiting_encode rows whose encode job is gone, terminal or unlinked.

    A waiting_encode row is only closed when its linked encode job reaches a
    terminal state through the worker. Bulk cancels, deletes and stale links
    from retry cycles bypass that, leaving rows that look like they are waiting
    forever. Returns the number of rows changed.
    """
    rows = (
        db.query(DownloadJob)
        .filter(DownloadJob.status == DownloadJobStatus.waiting_encode.value)
        .all()
    )
    changed = 0
    for dj in rows:
        with _fallback_in_progress_lock:
            if dj.id in _fallback_in_progress:
                continue
        linked = db.get(Job, dj.encode_job_id) if dj.encode_job_id is not None else None
        if linked is not None and linked.status not in _ENCODE_TERMINAL_STATUSES:
            continue

        # Prefer an existing live encode job for the same source.
        live = (
            db.query(Job)
            .filter(
                Job.input_path == dj.source_file_path,
                ~Job.status.in_(_ENCODE_TERMINAL_STATUSES),
            )
            .order_by(Job.id.desc())
            .first()
        )
        if live is not None:
            logger.info('Reconcile: relinking waiting_encode download job %s to encode job %s', dj.id, live.id)
            dj.encode_job_id = live.id
            db.commit()
            _requeue_paused_fallback_encode(db, live)
            _publish_download_job(dj)
            changed += 1
            continue

        if linked is not None:
            # The encode finished (or was cancelled) without closing this row.
            if linked.status == 'complete':
                dj.status = DownloadJobStatus.fallback_queued.value
                dj.error_message = None
            else:
                dj.status = DownloadJobStatus.failed.value
                dj.error_message = dj.error_message or f'Fallback encode {linked.status}'
            dj.completed_at = datetime.now(timezone.utc)
            dj.eta_seconds = None
            dj.download_speed_bps = None
            logger.info('Reconcile: closed waiting_encode download job %s as %s (encode %s %s)',
                        dj.id, dj.status, linked.id, linked.status)
            db.commit()
            _publish_download_job(dj)
            changed += 1
            continue

        if dj.encode_job_id is not None:
            # The linked encode row was deleted (e.g. by the user). Don't bring
            # it back; close the download row instead.
            dj.status = DownloadJobStatus.failed.value
            dj.error_message = dj.error_message or 'Fallback encode was removed'
            dj.completed_at = datetime.now(timezone.utc)
            dj.eta_seconds = None
            dj.download_speed_bps = None
            logger.info('Reconcile: closed waiting_encode download job %s; encode job %s no longer exists',
                        dj.id, dj.encode_job_id)
            db.commit()
            _publish_download_job(dj)
            changed += 1
            continue

        if not dj.source_file_path or not Path(dj.source_file_path).exists():
            dj.status = DownloadJobStatus.failed.value
            dj.error_message = 'Fallback encode missing and source file is missing'
            dj.completed_at = datetime.now(timezone.utc)
            db.commit()
            _publish_download_job(dj)
            changed += 1
            continue

        library = db.get(Library, dj.library_id) if dj.library_id is not None else None
        profile = (
            db.query(LibraryProfile).filter(LibraryProfile.library_id == library.id).first()
            if library is not None else None
        )
        try:
            encode_job = create_job(
                db,
                dj.source_file_path,
                library_id=dj.library_id,
                profile=profile,
            )
        except Exception as exc:
            logger.exception('Reconcile: failed to re-create fallback encode for download job %s', dj.id)
            db.rollback()
            dj.status = DownloadJobStatus.failed.value
            dj.error_message = f'Failed to queue fallback encode: {exc}'
            dj.completed_at = datetime.now(timezone.utc)
            db.commit()
            _publish_download_job(dj)
            changed += 1
            continue
        if encode_job.status in _ENCODE_TERMINAL_STATUSES:
            # create_job returned an existing completed job with output on disk.
            dj.status = DownloadJobStatus.fallback_queued.value
            dj.completed_at = datetime.now(timezone.utc)
        dj.encode_job_id = encode_job.id
        db.commit()
        logger.info('Reconcile: re-queued fallback encode job %s for download job %s', encode_job.id, dj.id)
        _publish_download_job(dj)
        changed += 1
    return changed


def _fallback_to_encode(db: Session, dj: DownloadJob, library: Library, profile: LibraryProfile) -> None:
    """Atomically leave download processing and create the source encode job."""
    if getattr(dj, 'manual_search', False):
        _stop_manual_search(db, dj)
        return
    with _fallback_in_progress_lock:
        _fallback_in_progress.add(dj.id)
    try:
        _fallback_to_encode_inner(db, dj, library, profile)
    finally:
        with _fallback_in_progress_lock:
            _fallback_in_progress.discard(dj.id)


MANUAL_SEARCH_STOPPED_MESSAGE = 'No download found'


def _stop_manual_search(db: Session, dj: DownloadJob) -> None:
    """End a search the user asked for after stopping this file's encode.

    The encode is not queued again: the user stopped it. The job is left
    stopped until they choose to encode or to search once more.
    """
    dj.status = DownloadJobStatus.failed.value
    dj.error_message = MANUAL_SEARCH_STOPPED_MESSAGE
    dj.eta_seconds = None
    dj.download_speed_bps = None
    dj.completed_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(dj)
    _publish_download_job(dj)
    broker.publish_system_event(
        'download_search_stopped',
        download_job_id=dj.id,
        name=Path(dj.source_file_path).name,
    )
    logger.info('Download job %s: no release found after the user stopped its encode; not encoding again', dj.id)


def start_encode_for_stopped_search(db: Session, dj: DownloadJob, library: Library, profile: LibraryProfile) -> None:
    """Encode the source of a job that ended without a download, at the user's request."""
    dj.manual_search = False
    dj.encode_job_id = None
    db.commit()
    _fallback_to_encode(db, dj, library, profile)


def _fallback_to_encode_inner(db: Session, dj: DownloadJob, library: Library, profile: LibraryProfile) -> None:
    claimable_statuses = {
        DownloadJobStatus.pending.value,
        DownloadJobStatus.checking.value,
        DownloadJobStatus.searching.value,
        DownloadJobStatus.queued.value,
        DownloadJobStatus.paused.value,
        DownloadJobStatus.downloading.value,
        DownloadJobStatus.repairing.value,
        DownloadJobStatus.unpacking.value,
        DownloadJobStatus.moving.value,
        DownloadJobStatus.stalled.value,
        DownloadJobStatus.importing.value,
        DownloadJobStatus.needs_review.value,
        DownloadJobStatus.failed.value,
        DownloadJobStatus.timed_out.value,
    }
    claimed = (
        db.query(DownloadJob)
        .filter(
            DownloadJob.id == dj.id,
            DownloadJob.status.in_(claimable_statuses),
        )
        .update(
            {
                DownloadJob.status: DownloadJobStatus.waiting_encode.value,
                DownloadJob.error_message: None,
                DownloadJob.eta_seconds: None,
                DownloadJob.download_speed_bps: None,
                DownloadJob.completed_at: None,
            },
            synchronize_session=False,
        )
    )
    db.commit()
    db.refresh(dj)
    if claimed != 1:
        return

    # The status is committed first. Download polling/search queries do not
    # include waiting_encode, so no further download attempt can begin.
    _publish_download_job(dj)
    try:
        height = probe_video_height(dj.source_file_path)
        hdr = is_hdr_video(dj.source_file_path)
        encode_job = create_job(
            db,
            dj.source_file_path,
            library_id=library.id,
            profile=profile,
            source_resolution=height,
            source_width=probe_video_width(dj.source_file_path),
            source_is_hdr=hdr,
        )
        if dj.encode_job_id is None:
            dj.encode_job_id = encode_job.id
        db.commit()
        db.refresh(dj)
        _requeue_paused_fallback_encode(db, encode_job)
        _publish_download_job(dj)
        broker.publish_notification(
            f'Download attempts exhausted for {Path(dj.source_file_path).name}; source encode queued'
        )
        logger.info('Download job %s: fallback encode job %s created', dj.id, encode_job.id)
        if _on_job_complete:
            try:
                _on_job_complete()
            except Exception:
                pass
    except Exception as exc:
        logger.error('Download job %s: failed to create fallback encode job: %s', dj.id, exc)
        _mark_failed(db, dj, f'Failed to queue fallback encode: {exc}')


def _mark_failed(db: Session, dj: DownloadJob, reason: str) -> None:
    dj.status = DownloadJobStatus.failed.value
    dj.error_message = reason
    dj.eta_seconds = None
    dj.download_speed_bps = None
    dj.completed_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(dj)
    _publish_download_job(dj)
    notification_service.enqueue_download_job_failed(dj)
    logger.warning('Download job %s failed: %s', dj.id, reason)


# ─────────────────────────────────────────────────────────────────────────────
# Startup recovery
# ─────────────────────────────────────────────────────────────────────────────

def _arm_startup_grace_if_needed(db: Session) -> None:
    """Set the startup grace period if any searching jobs exist in the DB.

    Called from run_download_startup_recovery() before the monitor loop starts
    so that Prowlarr grabs do not fire the instant the app comes up.  Gives the
    operator 60 s to review / delete jobs they do not want to process.
    """
    global _startup_grace_until
    searching_count = (
        db.query(DownloadJob)
        .filter(DownloadJob.status == DownloadJobStatus.searching.value)
        .count()
    )
    if searching_count > 0:
        _startup_grace_until = datetime.now(timezone.utc) + timedelta(seconds=_STARTUP_GRACE_SECONDS)
        logger.warning(
            'Download startup recovery: %d searching job(s) found; '
            'holding off grabs for %ds (until %s UTC) — remove unwanted jobs now',
            searching_count, _STARTUP_GRACE_SECONDS, _startup_grace_until.strftime('%H:%M:%S'),
        )


def _mark_startup_download_jobs_checking(db: Session, jobs: list[DownloadJob]) -> None:
    changed: list[DownloadJob] = []
    for dj in jobs:
        if dj.status == DownloadJobStatus.checking.value:
            continue
        dj.status = DownloadJobStatus.checking.value
        dj.error_message = 'Checking download client queue after startup'
        changed.append(dj)
    if not changed:
        return
    db.commit()
    for dj in changed:
        db.refresh(dj)
        _publish_download_job(dj)


def run_download_startup_recovery(db: Session) -> dict:
    """Reconcile in-flight download jobs against the download client on startup.

    Handles three scenarios that occur when Optimizarr restarts:

    1. A torrent finished downloading while the app was offline — qBittorrent
       has the file ready but we never ran the import step.  We detect this by
       scanning all 'optimizarr'-tagged torrents in qBit (case-insensitive hash
       match) and importing any that are already in a completed state.

    2. A stored hash can no longer be found in the download client (e.g. the
       torrent was removed manually, or the hash was never tracked correctly).
       Those jobs are reset to 'searching' so Prowlarr retries the search.

    3. Jobs that were marked timed_out or stalled but whose torrent actually
       finished in qBittorrent while Optimizarr was offline.  These are imported
       and their status updated to 'complete' so the history reflects the truth.

    This function runs at startup before worker threads are started so that
    imports complete before the queue resumes processing.

    Returns a summary dict with 'imported' and 'reset_to_searching' counts.
    """
    in_flight_jobs = (
        db.query(DownloadJob)
        .filter(
            DownloadJob.status.in_([
                DownloadJobStatus.queued.value,
                DownloadJobStatus.checking.value,
                DownloadJobStatus.paused.value,
                DownloadJobStatus.downloading.value,
                DownloadJobStatus.repairing.value,
                DownloadJobStatus.unpacking.value,
                DownloadJobStatus.moving.value,
                DownloadJobStatus.importing.value,
            ])
        )
        .all()
    )

    # All other non-imported download jobs regardless of status (except true
    # active/pending states). This allows source-name matching against qBit
    # torrents or completed-root folders even when no hash/release metadata
    # was persisted on the DownloadJob row.
    _skip_statuses = {
        DownloadJobStatus.downloading.value,  # already covered by in_flight_jobs loop
        DownloadJobStatus.repairing.value,
        DownloadJobStatus.unpacking.value,
        DownloadJobStatus.checking.value,
        DownloadJobStatus.queued.value,
        DownloadJobStatus.paused.value,
        DownloadJobStatus.moving.value,
        DownloadJobStatus.needs_review.value,
        DownloadJobStatus.importing.value,     # already covered by in_flight_jobs loop
        DownloadJobStatus.pending.value,       # not yet started — nothing to recover
        DownloadJobStatus.waiting_encode.value,
        DownloadJobStatus.fallback_queued.value,
        DownloadJobStatus.file_deleted.value,
    }
    qbt_candidate_jobs = (
        db.query(DownloadJob)
        .filter(
            DownloadJob.imported_file_path.is_(None),
            DownloadJob.status.notin_(list(_skip_statuses)),
        )
        .all()
    )
    qbt_candidate_jobs = [dj for dj in qbt_candidate_jobs if not _download_attempts_are_closed(dj)]
    logger.info(
        'Download startup recovery: in_flight_jobs=%d candidate_jobs=%d',
        len(in_flight_jobs),
        len(qbt_candidate_jobs),
    )

    # Arm startup grace period if any jobs are already in searching state so
    # that Prowlarr grabs don't fire the instant the monitor loop starts.
    _arm_startup_grace_if_needed(db)

    qbt = download_client_service.get_or_create_qbt_settings(db)
    sab = download_client_service.get_or_create_sab_settings(db)
    qbt_completed_root = download_client_service.get_qbt_default_save_path(qbt) if qbt.enabled else None
    linked_jobs = _link_completed_downloads_to_waiting_jobs(db)
    adopted_queue_jobs = _recover_completed_root_for_waiting_queue_jobs(db, qbt, sab, qbt_completed_root)
    adopted_queue_jobs += _recover_sab_completed_for_waiting_queue_jobs(db, qbt, sab)

    if not in_flight_jobs and not qbt_candidate_jobs and adopted_queue_jobs == 0:
        _cleanup_orphaned_sab_completed_downloads(db)
        logger.info('Download startup recovery: no in-flight or unimported download jobs found')
        return {'imported': 0, 'reset_to_searching': 0, 'linked_jobs': linked_jobs, 'adopted_queue_jobs': 0}

    imported = 0
    reset_count = 0

    original_status_by_id = {dj.id: dj.status for dj in in_flight_jobs}
    _mark_startup_download_jobs_checking(db, in_flight_jobs)

    # Build a hash → torrent_info map covering all qBit torrents (tagged and
    # untagged) so that timed_out/stalled jobs whose tag was never applied can
    # still be matched.  Tagged torrents are preferred when there is a hash
    # conflict, so populate tagged ones first.
    qbt_map: dict[str, dict] = {}
    all_qbt_torrents: list[dict] = []
    # True when qBittorrent did not answer. "Not in qBittorrent" is then not
    # known, and a job is never sent back to searching on a guess: its
    # torrent may well be there, and searching again would download it twice.
    qbt_unreadable = False
    if qbt.enabled:
        listed_torrents = download_client_service.list_qbt_torrents(qbt)
        qbt_unreadable = listed_torrents is None
        for torrent in ([] if qbt_unreadable else download_client_service.get_all_qbt_tagged_torrents(qbt)):
            h = torrent.get('hash', '')
            if h:
                qbt_map[h.lower()] = torrent
        # Supplement with all torrents so timed_out recovery can find
        # downloads that were never tagged (e.g. tag API failed at grab time).
        all_qbt_torrents = listed_torrents or []
        for torrent in all_qbt_torrents:
            h = torrent.get('hash', '').lower()
            if h and h not in qbt_map:
                qbt_map[h] = torrent

    for dj in in_flight_jobs:
        logger.info('Download startup recovery: checking job %s (hash=%s, client=%s)',
                    dj.id, dj.download_hash, dj.client_type)

        library = db.query(Library).filter(Library.id == dj.library_id).first()
        if library is None or library.profile is None:
            _mark_failed(db, dj, 'Library or profile not found during startup recovery')
            continue

        profile = library.profile

        # ── qBittorrent ──────────────────────────────────────────────────────
        if dj.client_type == 'qbittorrent':
            stored_hash = (dj.download_hash or '').lower()

            if qbt_unreadable:
                logger.warning(
                    'Download job %s: qBittorrent could not be read during startup; '
                    'keeping status=downloading for runtime recovery',
                    dj.id,
                )
                dj.status = DownloadJobStatus.downloading.value
                dj.download_started_at = datetime.now(timezone.utc)
                db.commit()
                continue

            torrent_info = qbt_map.get(stored_hash)
            if torrent_info is None and stored_hash:
                # Hash might exist in qBit but wasn't tagged yet; try direct lookup
                direct = download_client_service.get_qbt_status(qbt, stored_hash)
                if direct.get('progress_percent', 0) > 0 or direct.get('is_complete'):
                    # Found it — fabricate a minimal torrent_info for the check below
                    torrent_info = {
                        'hash': stored_hash,
                        'state': 'uploading' if direct['is_complete'] else 'downloading',
                        'content_path': direct.get('save_path'),
                        'save_path': direct.get('save_path'),
                    }

            if torrent_info is None:
                recovered = (
                    _rekeyed_owned_qbt_torrent(db, dj, all_qbt_torrents)
                    or _find_qbt_torrent_for_release(dj, all_qbt_torrents)
                )
                if recovered is None and not stored_hash:
                    recovered_hash = _recover_qbt_hash_for_job(dj, all_qbt_torrents)
                    if recovered_hash:
                        recovered = next(
                            (t for t in all_qbt_torrents if str(t.get('hash', '')).lower() == recovered_hash),
                            None,
                        )
                if recovered:
                    torrent_info = recovered
                else:
                    completed_match = _find_completed_download_match(dj, qbt_completed_root)
                    if completed_match:
                        completed_name = Path(completed_match).name
                        if not _release_title_matches_profile(completed_name, profile):
                            logger.warning(
                                'Download job %s: completed offline artifact %r does not match profile; resetting to searching',
                                dj.id, completed_name,
                            )
                            _reset_download_job_to_searching(db, dj)
                            reset_count += 1
                            continue
                        logger.info(
                            'Download job %s: found completed file in qBit download root while offline; importing',
                            dj.id,
                        )
                        _import_file(db, dj, completed_match, library, profile, qbt, sab)
                        imported += 1
                        continue

                    if not stored_hash:
                        # Hash-less qBit jobs can still be reconciled in the
                        # normal monitor loop via release/source matching.
                        # Keep them downloading instead of forcing a re-search.
                        logger.warning(
                            'Download job %s: no hash yet and no qBit match during startup; '
                            'keeping status=downloading for runtime recovery',
                            dj.id,
                        )
                        dj.status = DownloadJobStatus.downloading.value
                        dj.error_message = None
                        dj.download_started_at = datetime.now(timezone.utc)
                        db.commit()
                        continue

                    logger.warning(
                        'Download job %s: hash %r not found in qBittorrent; resetting to searching',
                        dj.id, dj.download_hash,
                    )
                    _reset_download_job_to_searching(db, dj)
                    reset_count += 1
                    continue

            # Normalise stored hash to lowercase now that we confirmed the torrent exists
            if dj.download_hash != torrent_info.get('hash', stored_hash).lower():
                dj.download_hash = torrent_info.get('hash', stored_hash).lower()
                db.commit()

            state = torrent_info.get('state', '')
            from app.services.download_client_service import _QBT_COMPLETE_STATES
            if state in _QBT_COMPLETE_STATES:
                release_title = str(torrent_info.get('name') or dj.release_name or '')
                if not _release_title_matches_profile(release_title, profile):
                    logger.warning(
                        'Download job %s: completed torrent %r does not match profile; resetting to searching',
                        dj.id, release_title,
                    )
                    _reset_download_job_to_searching(db, dj)
                    reset_count += 1
                    continue
                save_path = torrent_info.get('content_path') or torrent_info.get('save_path')
                if save_path:
                    logger.info('Download job %s: completed while offline, importing now', dj.id)
                    _import_file(db, dj, save_path, library, profile, qbt, sab)
                    imported += 1
                else:
                    _mark_failed(db, dj, 'Torrent complete but no save path available')
            else:
                # Still downloading — reset the timeout clock to now so the job
                # gets a fresh window after the restart instead of immediately
                # timing out because created_at (or an old download_started_at)
                # is already past the threshold.
                logger.info('Download job %s: still in progress (state=%s), resuming monitoring', dj.id, state)
                flags = download_client_service.qbt_state_flags(state)
                if flags.get('is_paused'):
                    dj.status = DownloadJobStatus.paused.value
                elif flags.get('is_waiting'):
                    dj.status = DownloadJobStatus.queued.value
                elif flags.get('is_moving'):
                    dj.status = DownloadJobStatus.moving.value
                elif flags.get('is_stalled'):
                    dj.status = DownloadJobStatus.stalled.value
                else:
                    dj.status = DownloadJobStatus.downloading.value
                dj.error_message = None
                dj.download_started_at = datetime.now(timezone.utc)
                db.commit()

        # ── SABnzbd ──────────────────────────────────────────────────────────
        elif dj.client_type == 'sabnzbd':
            if not dj.download_hash:
                _reset_download_job_to_searching(db, dj)
                reset_count += 1
                continue

            status = download_client_service.get_sab_status(sab, dj.download_hash)
            if status.get('status_unavailable'):
                logger.warning(
                    'Download job %s: SABnzbd status unavailable during startup; keeping job for runtime recovery',
                    dj.id,
                )
                previous_status = original_status_by_id.get(dj.id)
                dj.status = (
                    previous_status
                    if previous_status and previous_status != DownloadJobStatus.checking.value
                    else DownloadJobStatus.downloading.value
                )
                dj.error_message = None
                db.commit()
                db.refresh(dj)
                _publish_download_job(dj)
                continue
            if status.get('is_complete') and status.get('save_path'):
                sab_release = str(dj.release_name or Path(status['save_path']).name)
                if not _release_title_matches_profile(sab_release, profile):
                    logger.warning(
                        'Download job %s: SAB completion %r does not match profile; resetting to searching',
                        dj.id, sab_release,
                    )
                    _reset_download_job_to_searching(db, dj)
                    reset_count += 1
                    continue
                logger.info('Download job %s: SABnzbd completed while offline, importing now', dj.id)
                _import_file(db, dj, status['save_path'], library, profile, qbt, sab)
                imported += 1
            elif status.get('not_found'):
                logger.warning('Download job %s: NZO %r not found in SABnzbd; resetting to searching',
                               dj.id, dj.download_hash)
                _reset_download_job_to_searching(db, dj)
                reset_count += 1
            else:
                progress = status.get('progress_percent', 0)
                try:
                    progress = int(float(progress))
                except (TypeError, ValueError):
                    progress = 0
                progress = max(0, min(100, progress))

                eta_seconds = status.get('eta_seconds')
                eta_seconds = int(eta_seconds) if isinstance(eta_seconds, (int, float)) and eta_seconds >= 0 else None
                speed_bps = status.get('download_speed_bps')
                speed_bps = int(speed_bps) if isinstance(speed_bps, (int, float)) and speed_bps >= 0 else None

                if status.get('is_waiting'):
                    sab_status = str(status.get('sab_status') or '').strip().lower()
                    dj.status = DownloadJobStatus.paused.value if sab_status == 'paused' else DownloadJobStatus.queued.value
                    eta_seconds = None
                    speed_bps = 0
                elif bool(status.get('is_moving')):
                    dj.status = DownloadJobStatus.moving.value
                elif bool(status.get('is_repairing')):
                    dj.status = DownloadJobStatus.repairing.value
                elif bool(status.get('is_unpacking')):
                    dj.status = DownloadJobStatus.unpacking.value
                else:
                    dj.status = DownloadJobStatus.downloading.value

                dj.progress_percent = progress
                dj.progress_observed = True
                dj.eta_seconds = eta_seconds
                dj.download_speed_bps = speed_bps
                dj.error_message = None
                dj.download_started_at = datetime.now(timezone.utc)
                db.commit()
                db.refresh(dj)
                _publish_download_job(dj, client_queue_position=status.get('client_queue_position'))

        else:
            logger.warning('Download job %s: unknown client_type %r; resetting to searching',
                           dj.id, dj.client_type)
            _reset_download_job_to_searching(db, dj)
            reset_count += 1

    # ── Broad qBit recovery (all non-importing statuses) ─────────────────────
    imported += _import_completed_qbt_candidates(
        db,
        qbt,
        sab,
        qbt_completed_root,
        qbt_map,
        all_qbt_torrents,
        qbt_candidate_jobs,
        context='startup',
    )
    imported += _recover_sab_completed_for_existing_download_jobs(db, qbt, sab, context='startup')

    linked_jobs += _link_completed_downloads_to_waiting_jobs(db)
    _cleanup_orphaned_sab_completed_downloads(db)

    logger.info(
        'Download startup recovery complete: imported=%s, reset_to_searching=%s, linked_jobs=%s, adopted_queue_jobs=%s',
        imported, reset_count, linked_jobs, adopted_queue_jobs,
    )
    return {
        'imported': imported,
        'reset_to_searching': reset_count,
        'linked_jobs': linked_jobs,
        'adopted_queue_jobs': adopted_queue_jobs,
    }


# Recovery runs every 30 seconds while idle. A job whose only match is a
# finished download of the wrong quality would be matched, refused and logged
# on every pass, so a refusal is remembered until something it depended on
# changes, or for an hour at most. A match that is still downloading is
# remembered the same way, until it finishes.
_RECOVERY_REFUSAL_SECONDS = 3600
_recovery_refusals: dict[int, tuple[tuple, float]] = {}


def _qbt_torrents_relevant_to_job(dj: DownloadJob, qbt_map: dict) -> frozenset:
    """The torrents that could be this job's download, each with whether it has finished.

    A refusal depends only on these. qBittorrent also holds everything other
    apps added, and those coming and going must not reopen the question.
    """
    from app.services.download_client_service import _QBT_COMPLETE_STATES

    stored_hash = str(dj.download_hash or '').lower()
    release_key = _normalize_release_key(dj.release_name)
    source_title, _source_year = _extract_source_title_and_year(dj.source_file_path)
    title_tokens = set(_title_tokens_for_matching(source_title))
    if not title_tokens and not release_key:
        # Nothing to tell torrents apart by: every one of them counts.
        return frozenset((torrent_hash, True) for torrent_hash in qbt_map)

    relevant = set()
    for torrent_hash, torrent in qbt_map.items():
        name = str(torrent.get('name') or '')
        if not (
            torrent_hash == stored_hash
            or (release_key and release_key in _normalize_release_key(name))
            or (title_tokens and title_tokens.issubset(_title_tokens_for_matching(name)))
        ):
            continue
        relevant.add((torrent_hash, torrent.get('state', '') in _QBT_COMPLETE_STATES))
    return frozenset(relevant)


def _recovery_refusal_signature(dj: DownloadJob, qbt_map: dict, qbt_completed_root: str | None) -> tuple:
    return (
        _qbt_torrents_relevant_to_job(dj, qbt_map),
        str(dj.download_hash or ''),
        str(dj.release_name or ''),
        str(dj.status or ''),
        str(qbt_completed_root or ''),
    )


def _recovery_was_refused(dj: DownloadJob, signature: tuple) -> bool:
    remembered = _recovery_refusals.get(dj.id)
    if remembered is None:
        return False
    if remembered[0] == signature and time.monotonic() - remembered[1] < _RECOVERY_REFUSAL_SECONDS:
        return True
    _recovery_refusals.pop(dj.id, None)
    return False


def _import_completed_qbt_candidates(
    db: Session,
    qbt,
    sab,
    qbt_completed_root: str | None,
    qbt_map: dict,
    all_qbt_torrents: list,
    candidate_jobs: list,
    context: str = 'recovery',
) -> int:
    """Check each candidate DownloadJob against the qBit torrent map and import
    any whose torrent has reached a completed state.

    Used by both startup recovery and post-scan recovery so the logic lives in
    one place.  Returns the number of jobs successfully imported.
    """
    from app.services.download_client_service import _QBT_COMPLETE_STATES

    imported = 0
    for dj in candidate_jobs:
        library = db.query(Library).filter(Library.id == dj.library_id).first()
        if library is None or library.profile is None:
            continue

        profile = library.profile

        if dj.client_type != 'qbittorrent' or not qbt.enabled:
            continue

        refusal_signature = _recovery_refusal_signature(dj, qbt_map, qbt_completed_root)
        if _recovery_was_refused(dj, refusal_signature):
            continue

        stored_hash = (dj.download_hash or '').lower()
        torrent_info = qbt_map.get(stored_hash) if stored_hash else None

        if torrent_info is None:
            torrent_info = _find_qbt_torrent_for_release(dj, all_qbt_torrents)

        if torrent_info is None:
            completed_match = _find_completed_download_match(dj, qbt_completed_root)
            if not completed_match:
                continue
            completed_name = Path(completed_match).name
            if not _release_title_matches_profile(completed_name, profile):
                logger.warning(
                    'Download %s: completed-root match %r for job %s does not match profile; skipping import',
                    context,
                    completed_name,
                    dj.id,
                )
                _recovery_refusals[dj.id] = (refusal_signature, time.monotonic())
                continue
            logger.info(
                'Download %s: job %s matched completed-root path %r; importing now',
                context,
                dj.id,
                completed_match,
            )
            dj.status = DownloadJobStatus.downloading.value
            dj.error_message = None
            db.commit()
            _import_file(db, dj, completed_match, library, profile, qbt, sab)
            imported += 1
            continue

        state = torrent_info.get('state', '')
        if state not in _QBT_COMPLETE_STATES:
            # Still downloading. The signature changes when it finishes, so
            # the job is looked at again then and not on every pass until then.
            _recovery_refusals[dj.id] = (refusal_signature, time.monotonic())
            continue

        release_title = str(torrent_info.get('name') or dj.release_name or '')
        if not _release_title_matches_profile(release_title, profile):
            logger.warning(
                'Download %s: job %s completed release %r does not match profile; skipping import',
                context, dj.id, release_title,
            )
            _recovery_refusals[dj.id] = (refusal_signature, time.monotonic())
            continue

        save_path = torrent_info.get('content_path') or torrent_info.get('save_path')
        if not save_path:
            continue

        logger.info(
            'Download %s: job %s was %s but torrent completed in qBit; importing now',
            context, dj.id, dj.status,
        )
        # Reset to downloading so _import_file can transition it to complete.
        dj.status = DownloadJobStatus.downloading.value
        dj.error_message = None
        if dj.download_hash != torrent_info.get('hash', stored_hash).lower():
            dj.download_hash = torrent_info.get('hash', stored_hash).lower()
        db.commit()
        _import_file(db, dj, save_path, library, profile, qbt, sab)
        imported += 1

    return imported


def run_scan_recovery(db: Session) -> dict:
    """Check all non-active download jobs against qBittorrent after a library scan.

    Mirrors the broad-qBit check performed at startup but runs mid-runtime so
    that torrents which finished while Optimizarr was processing are imported
    before the normal queue picks up fresh work.

    New Prowlarr searches are blocked via ``_scan_recovery_event`` for the
    duration so that the download pipeline cannot advance concurrently with the
    import step.

    Returns a summary dict with an 'imported' count.
    """
    _scan_recovery_event.set()
    try:
        _skip_statuses = {
            DownloadJobStatus.pending.value,
            DownloadJobStatus.checking.value,
            DownloadJobStatus.queued.value,
            DownloadJobStatus.paused.value,
            DownloadJobStatus.downloading.value,
            DownloadJobStatus.repairing.value,
            DownloadJobStatus.unpacking.value,
            DownloadJobStatus.moving.value,
            DownloadJobStatus.needs_review.value,
            DownloadJobStatus.importing.value,
            DownloadJobStatus.waiting_encode.value,
            DownloadJobStatus.fallback_queued.value,
            DownloadJobStatus.file_deleted.value,
        }
        candidate_jobs = (
            db.query(DownloadJob)
            .filter(
                DownloadJob.imported_file_path.is_(None),
                DownloadJob.status.notin_(list(_skip_statuses)),
            )
            .all()
        )

        candidate_jobs = [dj for dj in candidate_jobs if not _download_attempts_are_closed(dj)]

        qbt = download_client_service.get_or_create_qbt_settings(db)
        sab = download_client_service.get_or_create_sab_settings(db)
        qbt_completed_root = download_client_service.get_qbt_default_save_path(qbt) if qbt.enabled else None

        if not candidate_jobs:
            imported = _recover_completed_root_for_waiting_queue_jobs(db, qbt, sab, qbt_completed_root)
            imported += _recover_sab_completed_for_waiting_queue_jobs(db, qbt, sab)
            imported += _recover_sab_completed_for_existing_download_jobs(db, qbt, sab, context='scan')
            logger.debug('Scan recovery: no candidate download jobs; queue adoption imported=%s', imported)
            return {'imported': imported}

        qbt_map: dict[str, dict] = {}
        all_qbt_torrents: list[dict] = []
        if qbt.enabled:
            for torrent in download_client_service.get_all_qbt_tagged_torrents(qbt):
                h = torrent.get('hash', '')
                if h:
                    qbt_map[h.lower()] = torrent
            all_qbt_torrents = download_client_service.get_all_qbt_torrents(qbt)
            for torrent in all_qbt_torrents:
                h = torrent.get('hash', '').lower()
                if h and h not in qbt_map:
                    qbt_map[h] = torrent

        imported = _import_completed_qbt_candidates(
            db,
            qbt,
            sab,
            qbt_completed_root,
            qbt_map,
            all_qbt_torrents,
            candidate_jobs,
            context='scan',
        )
        imported += _recover_completed_root_for_waiting_queue_jobs(db, qbt, sab, qbt_completed_root)
        imported += _recover_sab_completed_for_waiting_queue_jobs(db, qbt, sab)
        imported += _recover_sab_completed_for_existing_download_jobs(db, qbt, sab, context='scan')
        if imported:
            logger.info('Scan recovery complete: imported=%s', imported)
        else:
            logger.debug('Scan recovery complete: no completed downloads imported')
        return {'imported': imported}
    except Exception:
        logger.exception('Scan recovery failed')
        return {'imported': 0}
    finally:
        _scan_recovery_event.clear()
        _wake_event.set()

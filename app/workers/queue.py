from __future__ import annotations

from datetime import UTC, datetime
import json
import logging
from pathlib import Path
import re
import shutil
from threading import Event, Lock, Thread
import time

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.core.resolution import resolution_class
from app.core.security import coerce_workspace_root
from app.models.download_job import DownloadJob, DownloadJobStatus
from app.models.job import Job
from app.models.library import Library, LibraryProfile, SchedulePolicyEnum
from app.models.settings import QueueSortEnum, Settings
from app.services.job_service import _probe_partial_duration, cleanup_replaced_optimized_outputs, prune_job_history
from app.services.notification_service import enqueue_job_complete, enqueue_job_failed, enqueue_low_disk_space_alert, format_display_name, handle_job_terminal_state
from app.services.job_timing_service import start_encode_timing, stop_encode_timing, touch_encode_timing
from app.services.media_extras import has_extra_suffix
from app.services.movie_edition import movie_path_edition
from app.services.plex_service import trigger_scan_after_job
from app.services.optimization_service import (
    dimensions_match_target_box,
    delete_partial_output,
    get_active_position,
    is_hdr_video,
    optimize_video,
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

stop_event = Event()
_pool_lock = Lock()
_active_workers: dict[int, Thread] = {}
# Running jobs the user started by hand, which the library schedule must not
# pause. Guarded by _pool_lock; each id is dropped with its worker.
_manually_started: set[int] = set()
_manager_thread: Thread | None = None
_workers_allowed = True
_queue_paused = False
_queue_pause_reason: str | None = None
_last_prune_at = 0.0
_last_schedule_check_at = 0.0
_last_workers_allowed: bool | None = None
# Diagnostics surfaced to the UI so a queue that isn't moving explains itself.
_last_tick_at: datetime | None = None
_last_error: str | None = None
_last_error_at: datetime | None = None
_hold_reasons: dict[int, str] = {}
_hold_reasons_lock = Lock()
# Longest a worker waits for the caller that stopped its encode to commit the
# job's next status. Stopping FFmpeg takes up to 7s per job, and some callers
# stop several jobs before they commit.
_STOP_STATUS_WAIT_SECS = 30.0

logger = logging.getLogger(__name__)


TERMINAL_STATUSES = {'complete', 'failed', 'skipped', 'cancelled'}
PAUSED_STATUSES = {'paused', 'paused_schedule'}
MIN_SOURCE_HEIGHT = 2000
_disk_space_alert_active = False

BYTES_PER_GB = 1024 * 1024 * 1024


def _get_settings(db: Session) -> Settings:
    settings = db.query(Settings).first()
    if not settings:
        settings = Settings()
        db.add(settings)
        db.commit()
        db.refresh(settings)
    return settings


def _should_cancel(db: Session, job_id: int) -> bool:
    if stop_event.is_set():
        return True
    job = db.query(Job).filter(Job.id == job_id).first()
    if job is None or bool(job.cancel_requested):
        return True
    # API actions such as pause, discard-progress and cancel-to-queue change the
    # status and stop ffmpeg. Treat that as a stop so the encoder fallback chain
    # doesn't launch another ffmpeg for a job that is no longer running.
    return job.status not in {'starting', 'preflight', 'running'}


def _wait_for_stop_status(db: Session, job_id: int) -> None:
    """Give whoever stopped the encode time to commit the job's next status.

    Several callers stop FFmpeg first and commit 'paused', 'queued' or
    'aborting' (or delete the row) afterwards. Finishing the job before that
    would record it as cancelled and close the work linked to it.
    """
    deadline = time.monotonic() + _STOP_STATUS_WAIT_SECS
    while time.monotonic() < deadline:
        db.expire_all()
        if _should_cancel(db, job_id):
            return
        stop_event.wait(0.05)


def _mark_finished(job: Job) -> None:
    if job.status in TERMINAL_STATUSES:
        stop_encode_timing(job)
        job.completed_at = datetime.now(UTC)


def _publish_job(job: Job, *, throttle_progress: bool = True) -> None:
    broker.publish_job_update(
        {
            'id': job.id,
            'status': job.status,
            'source_path': job.source_path,
            'output_path': job.output_path,
            'retry_count': job.retry_count,
            'cancel_requested': job.cancel_requested,
            'progress_percent': job.progress_percent,
            'fps': job.fps,
            'eta_seconds': job.eta_seconds,
            'encoder_used': job.encoder_used,
            'codec_used': job.codec_used,
            'hwaccel_used': job.hwaccel_used,
            'used_fallback': job.used_fallback,
            'fallback_reason': job.fallback_reason,
            'error_message': job.error_message,
            'source_resolution': job.source_resolution,
            'source_width': job.source_width,
            'source_resolution_class': resolution_class(job.source_width, job.source_resolution),
            'source_is_hdr': job.source_is_hdr,
            'encode_duration_seconds': job.encode_duration_seconds,
            'completed_at': job.completed_at.isoformat() if job.completed_at else None,
        },
        throttle_progress=throttle_progress,
    )


def _profile_snapshot(job: Job) -> dict:
    if not job.profile_snapshot_json:
        return {}
    try:
        parsed = json.loads(job.profile_snapshot_json)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _preflight_output_path(job: Job, snapshot: dict) -> str:
    source = Path(job.input_path)
    output_suffix = resolution_suffix(snapshot.get('target_resolution'))
    container = str(snapshot.get('container') or '').strip().lstrip('.')
    extension = container or source.suffix.lstrip('.') or 'mkv'
    return str(output_path_for_source(source, output_suffix, extension, snapshot.get('output_naming')))


def _cache_free_bytes(settings: Settings) -> int:
    workspace_root = str(getattr(settings, 'workspace_root', '') or '').strip()
    workspace_path = Path(coerce_workspace_root(workspace_root)) if workspace_root else None

    probe_path = workspace_path
    while probe_path and not probe_path.exists():
        parent = probe_path.parent
        if parent == probe_path:
            probe_path = None
            break
        probe_path = parent

    target_path = probe_path if probe_path else Path('/')
    return shutil.disk_usage(target_path).free


def _required_cache_free_bytes(settings: Settings) -> int:
    min_free_gb = max(1, int(getattr(settings, 'min_free_gb', 25) or 25))
    return min_free_gb * BYTES_PER_GB


def _pause_queue_for_low_disk_space(settings: Settings, free_bytes: int, job: Job | None = None) -> None:
    global _disk_space_alert_active
    pause_queue(reason='low_disk')

    with _pool_lock:
        if _disk_space_alert_active:
            return
        _disk_space_alert_active = True

    min_free_gb = max(1, int(getattr(settings, 'min_free_gb', 25) or 25))
    free_gb = free_bytes / BYTES_PER_GB
    logger.warning('Queue paused due to low cache space: %.2f GB free < %s GB required', free_gb, min_free_gb)
    library_name = None
    file_name = None
    if job:
        file_name = format_display_name(job.source_path)

    enqueue_low_disk_space_alert(
        min_free_gb=min_free_gb,
        free_gb=free_gb,
        library_name=library_name,
        file_name=file_name,
    )
    broker.publish_notification('queue_paused_low_disk')


def _clear_low_disk_alert() -> None:
    global _disk_space_alert_active
    with _pool_lock:
        _disk_space_alert_active = False


def _apply_output_conflict_policy(job: Job, snapshot: dict) -> bool:
    policy = str(snapshot.get('output_conflict_policy') or 'skip').lower()
    output_path = Path(job.output_path or '')
    source_path = Path(job.input_path or '')
    try:
        output_is_source = output_path.resolve() == source_path.resolve()
    except OSError:
        output_is_source = output_path == source_path
    if output_is_source:
        job.status = 'skipped'
        job.error_message = 'Output path matches source'
        return False

    if not output_path.exists():
        if policy == 'rename':
            # Rename keeps every version, so an older-named output is no conflict.
            return True
        earlier_output = existing_output_for_source(
            source_path,
            output_path.suffix.lstrip('.'),
            snapshot.get('target_resolution'),
            snapshot.get('legacy_output_suffix'),
        )
        if earlier_output is None:
            return True
        if policy == 'overwrite':
            # Replace the output written under an older name (naming style or
            # custom suffix) in place, instead of adding a second copy.
            job.output_path = str(earlier_output)
            snapshot['resolved_output_path'] = job.output_path
            job.profile_snapshot_json = json.dumps(snapshot)
            return True
        job.status = 'skipped'
        job.error_message = 'Output exists'
        return False

    if policy == 'overwrite':
        # Don't delete the existing output up front: if the encode fails it
        # would be lost. The commit step replaces it atomically.
        return True

    if policy == 'rename':
        candidate = output_path
        version = 2
        while candidate.exists():
            candidate = output_path.with_name(f'{output_path.stem}-v{version}{output_path.suffix}')
            version += 1
        job.output_path = str(candidate)
        snapshot['resolved_output_path'] = job.output_path
        job.profile_snapshot_json = json.dumps(snapshot)
        return True

    job.status = 'skipped'
    job.error_message = 'Output exists'
    return False


def preflight_job(job: Job, settings: Settings) -> bool:
    snapshot = _profile_snapshot(job)

    if not Path(job.input_path).exists():
        job.status = 'skipped'
        job.error_message = 'Input missing'
        return False

    height = probe_video_height(job.input_path)
    if height is None:
        job.status = 'failed'
        job.error_message = 'Unable to probe input'
        return False

    hdr_only = bool(snapshot.get('hdr_only'))
    tone_map_hdr = bool(snapshot.get('tone_map_hdr'))
    source_is_hdr = is_hdr_video(job.input_path) if (hdr_only or tone_map_hdr) else False

    if hdr_only and not source_is_hdr:
        job.status = 'skipped'
        job.error_message = 'No longer matches criteria'
        return False

    minimum_source_resolution = int(snapshot.get('minimum_source_resolution') or MIN_SOURCE_HEIGHT)
    if height < minimum_source_resolution:
        job.status = 'skipped'
        job.error_message = 'No longer matches criteria'
        return False

    # Tone-map jobs should still run at or below target resolution because the
    # HDR->SDR conversion itself is the required processing.
    skip_target_check = tone_map_hdr and source_is_hdr
    target_resolution = snapshot.get('target_resolution')
    if not skip_target_check and isinstance(target_resolution, int) and height <= target_resolution:
        job.status = 'skipped'
        job.error_message = 'No longer matches criteria'
        return False

    job.output_path = _preflight_output_path(job, snapshot)
    if not _apply_output_conflict_policy(job, snapshot):
        return False

    free_bytes = _cache_free_bytes(settings)
    if free_bytes < _required_cache_free_bytes(settings):
        _pause_queue_for_low_disk_space(settings, free_bytes, job)
        # Transient condition: put the job back in the queue; it starts again
        # automatically once space is freed.
        job.status = 'queued'
        job.error_message = 'Waiting for cache space'
        return False

    _clear_low_disk_alert()

    return True


def _process_job(job_id: int) -> None:
    db = SessionLocal()
    try:
        job = db.query(Job).filter(Job.id == job_id).first()
        if not job:
            return

        if job.cancel_requested:
            job.status = 'cancelled'
            _mark_finished(job)
            db.commit()
            _publish_job(job, throttle_progress=False)
            return

        settings = _get_settings(db)

        # Capture any saved resume position before the preflight resets job fields.
        resume_position = job.resume_position_seconds

        job.status = 'preflight'
        # Preserve existing progress when resuming so the UI shows the already-done portion.
        if not resume_position:
            job.progress_percent = 0
        job.error_message = None
        job.encoder_used = None
        job.codec_used = None
        job.hwaccel_used = None
        job.used_fallback = None
        job.fallback_reason = None
        db.commit()
        _publish_job(job, throttle_progress=False)

        if not preflight_job(job, settings):
            if job.status == 'queued':
                db.commit()
                _publish_job(job, throttle_progress=False)
                return
            _mark_finished(job)
            db.commit()
            _publish_job(job, throttle_progress=False)
            if job.status == 'failed':
                enqueue_job_failed(job)
            handle_job_terminal_state(job.id, job.status)
            return

        # Clear the resume position from the DB now that we are about to use it;
        # on success it is no longer needed, and on failure the job will be retried
        # from scratch or re-paused with a new position.
        # Refresh only the fields the API may change: preflight has set
        # output_path / profile_snapshot_json without committing, and a full
        # refresh would discard them (and the rename conflict policy with them).
        db.refresh(job, attribute_names=['status', 'cancel_requested'])
        if job.status != 'preflight' or job.cancel_requested:
            # The API cancelled, paused or aborted this job while preflight ran.
            # Respect that state instead of overwriting it with 'running'.
            logger.info('Job %s changed to %s during preflight; not starting encode', job.id, job.status)
            if job.cancel_requested and job.status in {'preflight', 'aborting'}:
                job.status = 'cancelled'
                job.cancel_requested = False
                _mark_finished(job)
                db.commit()
                _publish_job(job, throttle_progress=False)
                handle_job_terminal_state(job.id, job.status)
            return
        job.resume_position_seconds = None
        job.status = 'running'
        start_encode_timing(job)
        db.commit()
        _publish_job(job, throttle_progress=False)

        def on_encoder_selected(encoder_name: str, hwaccel: bool) -> None:
            db.refresh(job)
            if job.status in TERMINAL_STATUSES:
                return
            job.encoder_used = encoder_name
            job.hwaccel_used = hwaccel
            touch_encode_timing(job)
            db.commit()
            _publish_job(job, throttle_progress=False)

        def on_progress(update: dict[str, float | int | None]) -> None:
            db.refresh(job)
            if job.status in TERMINAL_STATUSES or job.status in PAUSED_STATUSES:
                return
            job.progress_percent = int(update.get('progress_percent') or 0)
            fps_val = update.get('fps')
            job.fps = float(fps_val) if isinstance(fps_val, (int, float)) else None
            eta_val = update.get('eta_seconds')
            job.eta_seconds = int(eta_val) if isinstance(eta_val, (int, float)) else None
            touch_encode_timing(job)
            db.commit()
            _publish_job(job, throttle_progress=True)

        settings.profile_snapshot_json = job.profile_snapshot_json
        metrics = optimize_video(
            job.input_path,
            settings,
            job_id=job.id,
            progress_callback=on_progress,
            should_cancel=lambda: _should_cancel(db, job_id),
            encoder_selected_callback=on_encoder_selected,
            resume_position_seconds=resume_position,
        )

        if metrics.stop_requested:
            _wait_for_stop_status(db, job_id)
        db.expire_all()
        job = db.query(Job).filter(Job.id == job_id).first()
        if job is None:
            logger.info('Encode worker for deleted job %s stopped without restoring the queue row', job_id)
            return
        # A stop that arrives once the output is in the library is too late: the
        # job is done, and resuming it would find its own output in the way.
        finished = metrics.status == 'complete' and bool(metrics.output_path) and Path(metrics.output_path).exists()
        if job.status in {'paused', 'paused_schedule'} and not finished:
            db.commit()
            _publish_job(job, throttle_progress=False)
            return
        if job.status == 'queued':
            # A manual action re-queued this item while the current worker was
            # still winding down after FFmpeg stop (for example "restart from
            # beginning" or cancel-to-queue). Preserve that newer queue state
            # instead of letting the stale worker overwrite it as cancelled.
            job.fps = None
            job.eta_seconds = None
            db.commit()
            _publish_job(job, throttle_progress=False)
            return
        # If an abort/cancel request landed while optimize_video was running,
        # never allow final metrics to overwrite it as complete, unless the output
        # was already committed.
        if (job.cancel_requested or job.status in {'aborting', 'cancelled'}) and not finished:
            job.status = 'cancelled'
            job.error_message = job.error_message or 'Aborted by user'
            job.eta_seconds = None
            job.output_path = None
            job.fps = None
            job.cancel_requested = False
            _mark_finished(job)
            db.commit()
            _publish_job(job, throttle_progress=False)
            handle_job_terminal_state(job.id, job.status)
            return
        if job.status == 'failed' and job.error_message == 'Aborted by user':
            _publish_job(job, throttle_progress=False)
            handle_job_terminal_state(job.id, job.status)
            return

        # If the application is shutting down, leave the job in its current
        # DB state (still 'running') so startup recovery can find it and
        # requeue it on next launch.  Committing a terminal status here would
        # move the job to History and it would never be picked up again.
        if stop_event.is_set():
            return

        job.status = metrics.status
        job.output_path = metrics.output_path
        job.fps = metrics.fps
        job.encoder_used = metrics.encoder_used
        job.codec_used = metrics.codec_used
        job.hwaccel_used = metrics.hwaccel_used
        job.used_fallback = metrics.used_fallback
        job.fallback_reason = metrics.fallback_reason
        duplicate_job_ids: list[int] = []
        if metrics.status == 'failed':
            job.error_message = metrics.error_message or metrics.skipped_reason or 'optimization_failed'
            workspace = Path(coerce_workspace_root(settings.workspace_root)) / str(job.id)
            partial_duration = _probe_partial_duration(workspace)
            if partial_duration is not None and partial_duration > 0:
                # Partial output found — save position so progress isn't lost.
                job.resume_position_seconds = partial_duration
                if job.retry_count < 1:
                    # Auto-retry once, resuming from where it left off.
                    job.retry_count += 1
                    job.status = 'queued'
                    job.eta_seconds = None
                    job.completed_at = None
                else:
                    # Already auto-retried — mark failed with position saved.
                    # 'failed' lands in History and shows the Retry button;
                    # resume_position_seconds is preserved so retry picks up
                    # exactly where encoding stopped.
                    job.status = 'failed'
                    _mark_finished(job)
            elif job.retry_count < 1:
                job.retry_count += 1
                job.status = 'queued'
                job.progress_percent = 0
                job.eta_seconds = None
                job.completed_at = None
                job.resume_position_seconds = None
            else:
                _mark_finished(job)
        elif metrics.status == 'complete':
            job.progress_percent = 100
            job.eta_seconds = 0
            job.error_message = None
            job.cancel_requested = False
            job.resume_position_seconds = None
            _mark_finished(job)
            removed_duplicates, duplicate_job_ids, duplicate_download_job_ids = cleanup_replaced_optimized_outputs(
                db,
                library_id=job.library_id,
                source_path=job.input_path,
                keep_output_path=job.output_path,
                current_job_id=job.id,
            )
            if removed_duplicates:
                logger.info(
                    'Removed %s replaced optimized output(s) for completed job %s; affected_jobs=%s',
                    removed_duplicates,
                    job.id,
                    duplicate_job_ids + duplicate_download_job_ids,
                )
        else:
            _mark_finished(job)
        db.commit()
        _publish_job(job, throttle_progress=False)
        if duplicate_job_ids:
            for duplicate_job in db.query(Job).filter(Job.id.in_(duplicate_job_ids)).all():
                _publish_job(duplicate_job, throttle_progress=False)
        _run_post_terminal_side_effects(job)
    except Exception as exc:
        logger.exception('Unhandled exception while processing queued job %s', job_id)
        db.rollback()

        # During application shutdown an exception may be raised by DB or I/O
        # teardown.  Leave the job in its last committed state so startup
        # recovery can requeue it; do not mark it failed.
        if stop_event.is_set():
            return

        _mark_job_failed_after_exception(db, job_id, exc)
    finally:
        db.close()
        with _pool_lock:
            _active_workers.pop(job_id, None)
            _manually_started.discard(job_id)


def _run_post_terminal_side_effects(job: Job) -> None:
    # The terminal state is already committed. A Plex or notification failure
    # here must never rewrite a completed encode as failed.
    for action in (
        (lambda: trigger_scan_after_job(job.library_id)) if job.status == 'complete' else None,
        (lambda: enqueue_job_complete(job)) if job.status == 'complete' else None,
        (lambda: enqueue_job_failed(job)) if job.status == 'failed' else None,
        lambda: handle_job_terminal_state(job.id, job.status),
    ):
        if action is None:
            continue
        try:
            action()
        except Exception:
            logger.exception('Post-processing side effect failed for job %s', job.id)


def _mark_job_failed_after_exception(db: Session, job_id: int, exc: Exception) -> None:
    message = str(exc) or exc.__class__.__name__
    for attempt in range(2):
        session = db if attempt == 0 else SessionLocal()
        try:
            job = session.query(Job).filter(Job.id == job_id).first()
            if job is None or job.status in TERMINAL_STATUSES:
                return
            job.status = 'failed'
            job.error_message = message
            _mark_finished(job)
            session.commit()
            _publish_job(job, throttle_progress=False)
            _run_post_terminal_side_effects(job)
            return
        except Exception:
            logger.exception('Failed to record failure for job %s (attempt %s)', job_id, attempt + 1)
            try:
                session.rollback()
            except Exception:
                pass
        finally:
            if session is not db:
                session.close()


def _is_within_schedule_window(current_hour: int, start_hour: int, end_hour: int) -> bool:
    if start_hour <= end_hour:
        return start_hour <= current_hour < end_hour
    return current_hour >= start_hour or current_hour < end_hour


def _library_job_can_start(settings: Settings, now: datetime, library: Library | None, profile: LibraryProfile | None) -> bool:
    if not settings.enable_optimizer:
        return False

    if library is None:
        return True

    if not library.enabled:
        return False

    if profile is None:
        return True

    if not profile.schedule_enabled:
        return True

    return _is_within_schedule_window(now.hour, profile.schedule_start_hour, profile.schedule_end_hour)


def _library_is_in_schedule_window(now: datetime, profile: LibraryProfile | None) -> bool:
    if profile is None:
        return True
    if not profile.schedule_enabled:
        return True
    return _is_within_schedule_window(now.hour, profile.schedule_start_hour, profile.schedule_end_hour)


def _restart_paused_schedule_jobs(db: Session, settings: Settings, now: datetime) -> None:
    paused_jobs = (
        db.query(Job, LibraryProfile)
        .join(Library, Job.library_id == Library.id)
        .outerjoin(LibraryProfile, LibraryProfile.library_id == Library.id)
        .filter(Job.status == 'paused_schedule')
        .all()
    )

    resumed_jobs: list[Job] = []
    for job, profile in paused_jobs:
        if not _library_is_in_schedule_window(now, profile):
            continue

        # Preserve the partial output so the job can resume from its saved
        # position rather than re-encoding from the start.
        if not job.resume_position_seconds:
            # FFmpeg can go without reporting a position; look at what it wrote.
            workspace = Path(coerce_workspace_root(settings.workspace_root)) / str(job.id)
            job.resume_position_seconds = _probe_partial_duration(workspace)
        job.status = 'queued'
        job.fps = None
        job.eta_seconds = None
        job.output_path = None
        job.error_message = None
        job.cancel_requested = False
        job.completed_at = None
        # resume_position_seconds and progress_percent are kept as-is.
        resumed_jobs.append(job)

    if not resumed_jobs:
        return

    # Commit the whole batch once, then publish, so clients receive the
    # resume transition as one burst instead of a slow row-by-row cascade.
    db.commit()
    for job in resumed_jobs:
        _publish_job(job, throttle_progress=False)
        broker.publish_system_event(
            'schedule_policy_state_changed',
            state='resumed_from_schedule',
            job_id=job.id,
            library_id=job.library_id,
        )


def _enforce_library_schedule_policies(db: Session, settings: Settings, now: datetime) -> None:
    _restart_paused_schedule_jobs(db, settings, now)

    running_jobs = (
        db.query(Job, LibraryProfile)
        .join(Library, Job.library_id == Library.id)
        .outerjoin(LibraryProfile, LibraryProfile.library_id == Library.id)
        .filter(Job.status == 'running')
        .all()
    )

    for job, profile in running_jobs:
        if _library_is_in_schedule_window(now, profile):
            continue
        if profile is None or profile.schedule_policy != SchedulePolicyEnum.pause_current:
            continue

        current_position = get_active_position(job.id)
        db.refresh(job)
        if job.status != 'running':
            continue
        with _pool_lock:
            if job.id in _manually_started:
                continue
        job.status = 'paused_schedule'
        job.cancel_requested = False
        job.eta_seconds = None
        if current_position is not None and current_position > 0:
            job.resume_position_seconds = current_position
        stop_encode_timing(job)
        db.commit()
        stop_active_ffmpeg(job.id)
        _publish_job(job, throttle_progress=False)
        broker.publish_system_event(
            'schedule_policy_state_changed',
            state='paused_schedule',
            job_id=job.id,
            library_id=job.library_id,
        )




def _extract_year_from_path(path: str | None) -> int | None:
    if not path:
        return None

    def extract_year(candidate: str) -> int | None:
        spaced = re.sub(r'[._]', ' ', candidate)
        paren_match = re.search(r'\(((?:19|20)\d{2})\)', spaced)
        if paren_match:
            return int(paren_match.group(1))
        year_match = re.search(r'\b((?:19|20)\d{2})\b', spaced)
        if year_match:
            return int(year_match.group(1))
        return None

    def looks_like_tv_container(candidate: str) -> bool:
        normalized = re.sub(r'[._]', ' ', candidate).strip().lower()
        return bool(
            re.fullmatch(r'season\s*\d+', normalized)
            or re.fullmatch(r'series\s*\d+', normalized)
            or re.fullmatch(r's\d+', normalized)
            or normalized == 'specials'
        )

    resolved = Path(path)
    year = extract_year(resolved.stem)
    if year is not None:
        return year

    direct_parent = resolved.parent.name
    candidate_parent = resolved.parent.parent.name if direct_parent and looks_like_tv_container(direct_parent) else direct_parent
    if candidate_parent:
        year = extract_year(candidate_parent)
        if year is not None:
            return year
    return None


def _coerce_profile_value(profile: LibraryProfile | None, snapshot: dict, name: str, default):
    if profile is not None and hasattr(profile, name):
        value = getattr(profile, name)
        return getattr(value, 'value', value)
    return snapshot.get(name, default)


def _release_matches_target_resolution_label(path: Path, target_resolution: int) -> bool:
    stem_lower = path.stem.lower()
    target = int(target_resolution)
    if f'{target}p' in stem_lower:
        return True
    if target == 1080 and re.search(r'\b2k\b', stem_lower):
        return True
    if target == 2160 and '4k' in stem_lower:
        return True
    if re.search(rf'\b\d{{3,4}}x{target}\b', stem_lower):
        return True
    if re.search(rf'\b{target}i\b', stem_lower):
        return True
    return False


def _candidate_title_prefix(path: Path) -> str:
    stem = path.stem
    for marker in ('[', '{'):
        idx = stem.find(marker)
        if idx > 0:
            return stem[:idx].rstrip(' ._-')

    spaced = re.sub(r'[._-]+', ' ', stem).strip()
    year_match = re.search(r'\b(19|20)\d{2}\b', spaced)
    if year_match and year_match.start() > 0:
        return re.sub(r'[\s()\[\]{}._-]+$', '', spaced[:year_match.start()]).strip()
    return stem


def _normalized_title_key(text: str) -> str:
    return re.sub(r'[^a-z0-9]+', '', str(text or '').lower())


def _is_same_release_family(source_file: Path, candidate: Path) -> bool:
    if movie_path_edition(str(source_file)) != movie_path_edition(str(candidate)):
        return False
    source_prefix = _normalized_title_key(_candidate_title_prefix(source_file))
    candidate_prefix = _normalized_title_key(_candidate_title_prefix(candidate))
    if not source_prefix or not candidate_prefix:
        return False
    return source_prefix in candidate_prefix or candidate_prefix in source_prefix


def _has_existing_target_sdr_sibling(media_file: Path, target_resolution: int) -> bool:
    parent = media_file.parent
    if not parent.exists() or not parent.is_dir():
        return False

    for sibling in parent.iterdir():
        if sibling == media_file or not sibling.is_file() or sibling.suffix.lower() not in {'.mkv', '.mp4'}:
            continue
        if has_extra_suffix(sibling):
            continue
        if not _is_same_release_family(media_file, sibling):
            continue

        matches_target = _release_matches_target_resolution_label(sibling, target_resolution)
        if not matches_target:
            sibling_height = probe_video_height(str(sibling))
            sibling_width = probe_video_width(str(sibling))
            matches_target = dimensions_match_target_box(
                sibling_width,
                sibling_height,
                target_resolution,
            )
        if not matches_target:
            continue

        if is_hdr_video(str(sibling)):
            continue
        return True
    return False


def _skip_stale_queued_job(db: Session, job: Job, reason: str) -> None:
    job.status = 'skipped'
    job.error_message = reason
    job.fps = None
    job.eta_seconds = None
    job.cancel_requested = False
    _mark_finished(job)
    db.commit()
    _publish_job(job, throttle_progress=False)
    handle_job_terminal_state(job.id, job.status)


def _queued_job_still_matches_disk(db: Session, job: Job, profile: LibraryProfile | None) -> bool:
    from app.services.job_service import find_existing_target_artifact_for_identity, has_completed_job_for_identity
    if has_completed_job_for_identity(db, job.input_path, job.library_id):
        logger.info(
            'Queue precheck: skipping job %s because a completed job already exists for this media',
            job.id,
        )
        _skip_stale_queued_job(db, job, 'Completed job already exists')
        return False

    source_path = Path(job.input_path)
    if not source_path.exists():
        logger.info('Queue precheck: skipping job %s because source is missing: %r', job.id, job.input_path)
        _skip_stale_queued_job(db, job, 'Input missing')
        return False

    snapshot = _profile_snapshot(job)
    hdr_required = bool(
        _coerce_profile_value(profile, snapshot, 'hdr_only', False)
        or _coerce_profile_value(profile, snapshot, 'tone_map_hdr', False)
    )
    target_resolution = int(_coerce_profile_value(profile, snapshot, 'target_resolution', 1080) or 1080)
    if not hdr_required:
        existing_artifact = find_existing_target_artifact_for_identity(
            job.input_path,
            target_resolution,
            # Legacy custom suffix: from the profile, or the job's snapshot if the
            # profile is gone (snapshots taken before the derived suffix carry it).
            target_satisfying_suffixes(target_resolution, _coerce_profile_value(profile, snapshot, 'output_suffix', None)),
        )
        if existing_artifact is not None:
            logger.info(
                'Queue precheck: skipping job %s for %r because target artifact already exists: %r',
                job.id,
                job.input_path,
                str(existing_artifact),
            )
            _skip_stale_queued_job(db, job, 'Target optimized file already exists')
            return False
        return True

    if _has_existing_target_sdr_sibling(source_path, target_resolution):
        logger.info(
            'Queue precheck: skipping job %s for %r because a target SDR sibling already exists',
            job.id,
            job.input_path,
        )
        _skip_stale_queued_job(db, job, 'Target SDR file already exists')
        return False

    return True


def _claim_next_queued_job(db: Session, settings: Settings, now: datetime) -> int | None:
    raw_sort_option = getattr(settings, 'queue_sort', QueueSortEnum.default) or QueueSortEnum.default
    sort_option = str(getattr(raw_sort_option, 'value', raw_sort_option))
    base_query = (
        db.query(Job, Library, LibraryProfile)
        .outerjoin(Library, Job.library_id == Library.id)
        .outerjoin(LibraryProfile, LibraryProfile.library_id == Library.id)
        .filter(Job.status == 'queued')
    )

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
        DownloadJobStatus.stalled.value,
        DownloadJobStatus.importing.value,
        DownloadJobStatus.needs_review.value,
    )
    active_download_rows = (
        db.query(DownloadJob.id, DownloadJob.source_file_path, DownloadJob.status)
        .filter(DownloadJob.status.in_(_ACTIVE_DOWNLOAD_STATUSES))
        .all()
    )
    active_download_sources = {
        source_path
        for _, source_path, _ in active_download_rows
        if source_path
    }
    active_download_by_source = {
        source_path: (download_id, status)
        for download_id, source_path, status in active_download_rows
        if source_path
    }

    if sort_option in {QueueSortEnum.default.value, QueueSortEnum.oldest.value, QueueSortEnum.newest.value}:
        if sort_option == QueueSortEnum.newest.value:
            queued = base_query.order_by(Job.created_at.desc(), Job.id.desc()).all()
        else:
            queued = base_query.order_by(Job.created_at.asc(), Job.id.asc()).all()
    else:
        queued = base_query.all()

        def sort_key(row: tuple[Job, Library | None, LibraryProfile | None]) -> tuple:
            job = row[0]
            if sort_option == QueueSortEnum.year_newest.value:
                year = _extract_year_from_path(job.source_path)
                return (-(year if year is not None else 0), -job.id)
            if sort_option == QueueSortEnum.year_oldest.value:
                year = _extract_year_from_path(job.source_path)
                return ((year if year is not None else 9999), job.id)

            return (job.created_at.timestamp() if job.created_at else 0, job.id)

        queued.sort(key=sort_key)

    hold_reasons: dict[int, str] = {}
    try:
        return _claim_from_candidates(
            db, settings, now, queued, active_download_sources, active_download_by_source, hold_reasons,
        )
    finally:
        with _hold_reasons_lock:
            _hold_reasons.clear()
            _hold_reasons.update(hold_reasons)


def _start_blocked_reason(settings: Settings, now: datetime, library: Library | None, profile: LibraryProfile | None) -> str:
    if not settings.enable_optimizer:
        return 'Optimizer is disabled in settings'
    if library is not None and not library.enabled:
        return f'Library "{library.name}" is disabled'
    if profile is not None and profile.schedule_enabled:
        return (
            f'Outside library schedule window '
            f'({profile.schedule_start_hour:02d}:00-{profile.schedule_end_hour:02d}:00)'
        )
    return 'Library cannot start jobs right now'


def _claim_from_candidates(
    db: Session,
    settings: Settings,
    now: datetime,
    queued: list,
    active_download_sources: set,
    active_download_by_source: dict,
    hold_reasons: dict[int, str],
) -> int | None:
    for job, library, profile in queued:
        if not _library_job_can_start(settings, now, library, profile):
            hold_reasons[job.id] = _start_blocked_reason(settings, now, library, profile)
            continue

        if not _queued_job_still_matches_disk(db, job, profile):
            continue

        # If this library uses download mode and the source file is still
        # being searched for or downloaded, hold off on encoding it.
        if getattr(profile, 'download_enabled', False) and job.source_path:
            from app.services.download_monitor_service import (
                can_attempt_download,
                create_download_job,
                recover_completed_artifact_for_queue_job,
                download_job_exists_for_source,
            )
            if recover_completed_artifact_for_queue_job(db, job, library, profile):
                logger.info(
                    'Queue cleanup: removing stale encode placeholder job %s for source %r '
                    'because the download route is already satisfied',
                    job.id,
                    job.source_path,
                )
                placeholder_job_id = job.id
                db.delete(job)
                db.commit()
                broker.publish_system_event('job_removed', job_id=placeholder_job_id)
                continue
            completed_import_row = (
                db.query(DownloadJob.id)
                .filter(
                    DownloadJob.source_file_path == job.source_path,
                    DownloadJob.library_id == job.library_id,
                    DownloadJob.status == DownloadJobStatus.complete.value,
                    DownloadJob.imported_file_path.isnot(None),
                )
                .order_by(DownloadJob.id.desc())
                .first()
            )
            if completed_import_row is not None:
                completed_download_id = int(completed_import_row[0])
                logger.info(
                    'Queue cleanup: removing stale encode placeholder job %s for source %r '
                    'because download job %s already completed import',
                    job.id,
                    job.source_path,
                    completed_download_id,
                )
                placeholder_job_id = job.id
                db.delete(job)
                db.commit()
                broker.publish_system_event('job_removed', job_id=placeholder_job_id)
                continue
            if job.source_path in active_download_sources:
                dj_id, dj_status = active_download_by_source.get(job.source_path, (None, None))
                logger.debug(
                    'Queue hold: encode job %s for %r is waiting on download job %s (%s)',
                    job.id,
                    job.source_path,
                    dj_id,
                    dj_status,
                )
                hold_reasons[job.id] = f'Waiting on download job {dj_id} ({dj_status})'
                continue
            # A download row that has closed its attempts (waiting_encode /
            # fallback_queued) is the explicit signal that this source must be
            # encoded. Start the encode regardless of which job id the row was
            # linked to (retries can leave a stale link) and regardless of
            # whether the download route is currently enabled. Relink the row
            # so it closes when this encode reaches a terminal state.
            fallback_download = (
                db.query(DownloadJob)
                .filter(
                    DownloadJob.source_file_path == job.source_path,
                    or_(DownloadJob.library_id == job.library_id, DownloadJob.library_id.is_(None)),
                    DownloadJob.status.in_([
                        DownloadJobStatus.waiting_encode.value,
                        DownloadJobStatus.fallback_queued.value,
                    ]),
                )
                .order_by(DownloadJob.id.desc())
                .first()
            )
            if fallback_download is not None:
                if fallback_download.encode_job_id != job.id and fallback_download.status == DownloadJobStatus.waiting_encode.value:
                    logger.info(
                        'Queue routing: relinking waiting_encode download job %s from encode job %s to %s',
                        fallback_download.id,
                        fallback_download.encode_job_id,
                        job.id,
                    )
                    fallback_download.encode_job_id = job.id
                logger.info(
                    'Queue routing bypass: queued encode job %s is the fallback for download job %s (%s)',
                    job.id,
                    fallback_download.id,
                    fallback_download.status,
                )
            # Safety net: if a queued encode job exists for a download-enabled
            # library and the download route is available, create the download
            # job now and keep the encode job queued as a placeholder.
            elif can_attempt_download(db):
                terminal_download_row = (
                    db.query(DownloadJob.id, DownloadJob.status)
                    .filter(
                        DownloadJob.source_file_path == job.source_path,
                        DownloadJob.encode_job_id == job.id,
                        DownloadJob.status.in_([
                            DownloadJobStatus.failed.value,
                            DownloadJobStatus.timed_out.value,
                            DownloadJobStatus.waiting_encode.value,
                            DownloadJobStatus.fallback_queued.value,
                        ]),
                    )
                    .order_by(DownloadJob.id.desc())
                    .first()
                )
                if terminal_download_row is not None:
                    terminal_dj_id, terminal_dj_status = terminal_download_row
                    logger.info(
                        'Queue routing bypass: queued encode job %s is linked to terminal download job %s (%s); '
                        'starting encode without re-routing',
                        job.id,
                        terminal_dj_id,
                        terminal_dj_status,
                    )
                    # This queued encode row is the intended fallback path.
                    # Do not re-create a download job for the same source.
                elif not download_job_exists_for_source(db, job.source_path):
                    create_download_job(db, job.source_path, library, profile)
                    logger.info(
                        'Queue routing: created download job for queued encode job %s source=%r',
                        job.id,
                        job.source_path,
                    )
                    # This queued encode row was only a routing placeholder.
                    # Remove it so queue UI does not show a duplicate row.
                    placeholder_job_id = job.id
                    db.delete(job)
                    db.commit()
                    broker.publish_system_event('job_removed', job_id=placeholder_job_id)
                    continue
                else:
                    hold_reasons[job.id] = 'A download job already exists for this source'
                    continue
            elif download_job_exists_for_source(db, job.source_path):
                logger.debug(
                    'Queue hold: encode job %s for %r skipped because a download job already exists',
                    job.id,
                    job.source_path,
                )
                hold_reasons[job.id] = 'A download job already exists for this source'
                continue

        with _pool_lock:
            already_active = job.id in _active_workers
        if already_active:
            hold_reasons[job.id] = 'Previous worker for this job is still shutting down'
            continue
        # Conditional claim: an API action (start/cancel/pause) may have changed
        # the row while the prechecks above ran.
        claimed = (
            db.query(Job)
            .filter(Job.id == job.id, Job.status == 'queued')
            .update({Job.status: 'starting'}, synchronize_session=False)
        )
        db.commit()
        if claimed != 1:
            db.expire(job)
            continue
        db.refresh(job)
        _publish_job(job, throttle_progress=False)
        return job.id

    return None


def _persist_queue_paused(paused: bool) -> None:
    try:
        db = SessionLocal()
        try:
            settings = db.query(Settings).first()
            if settings is not None:
                settings.queue_paused = paused
                db.commit()
        finally:
            db.close()
    except Exception:
        logger.warning('Failed to persist queue pause state', exc_info=True)


def pause_queue(reason: str = 'manual') -> None:
    global _queue_paused, _queue_pause_reason
    if _queue_paused:
        # A manual pause takes precedence over an automatic one.
        if reason == 'manual' and _queue_pause_reason != 'manual':
            _queue_pause_reason = 'manual'
            _persist_queue_paused(True)
        return
    _queue_paused = True
    _queue_pause_reason = reason
    if reason == 'manual':
        _persist_queue_paused(True)
    broker.publish_system_event('queue_paused', reason=reason)


def resume_queue(reason: str = 'manual') -> None:
    global _queue_paused, _queue_pause_reason
    if not _queue_paused:
        return
    # Automatic resumes (scan, low disk) only lift the pause they created;
    # only a manual resume lifts any pause.
    if reason != 'manual' and _queue_pause_reason != reason:
        return
    _queue_paused = False
    _queue_pause_reason = None
    if reason == 'manual':
        _persist_queue_paused(False)
    broker.publish_system_event('queue_resumed', reason=reason)


def is_queue_paused() -> bool:
    return _queue_paused


def _maybe_resume_after_low_disk(settings: Settings) -> None:
    if not _queue_paused or _queue_pause_reason != 'low_disk':
        return
    free_bytes = _cache_free_bytes(settings)
    if free_bytes < _required_cache_free_bytes(settings):
        return
    logger.info('Cache space recovered (%.2f GB free); resuming queue', free_bytes / BYTES_PER_GB)
    _clear_low_disk_alert()
    resume_queue(reason='low_disk')


def start_queued_job(job_id: int, *, manual: bool = False) -> tuple[bool, str | None]:
    db = SessionLocal()
    try:
        settings = _get_settings(db)
        row = (
            db.query(Job, Library, LibraryProfile)
            .outerjoin(Library, Job.library_id == Library.id)
            .outerjoin(LibraryProfile, LibraryProfile.library_id == Library.id)
            .filter(Job.id == job_id)
            .first()
        )
        if row is None:
            return False, 'Job not found'

        job, library, profile = row
        if job.status != 'queued':
            return False, f'Job status is {job.status}'

        if not bool(settings.enable_optimizer) and not manual:
            return False, 'Optimizer is disabled'

        if not manual and not _library_job_can_start(settings, datetime.now(), library, profile):
            return False, 'Library schedule or availability prevents start'

        with _pool_lock:
            if job_id in _active_workers:
                return False, 'Job is already active'
            db.refresh(job)
            if job.status != 'queued':
                return False, f'Job status is {job.status}'

            max_workers = max(1, int(settings.max_workers))
            if len(_active_workers) >= max_workers and not manual:
                return False, 'Maximum workers already running'

            # Claim first so a lost race never preempts a running job for nothing.
            claimed = (
                db.query(Job)
                .filter(Job.id == job_id, Job.status == 'queued')
                .update({Job.status: 'starting'}, synchronize_session=False)
            )
            db.commit()
            if claimed != 1:
                return False, 'Job was claimed by another worker'

            if len(_active_workers) >= max_workers:

                # Manual starts are intentionally preemptive: pause a currently
                # running job so the explicitly selected job can begin.
                running_job = (
                    db.query(Job)
                    .filter(Job.id != job_id, Job.status == 'running')
                    .order_by(Job.created_at.asc())
                    .first()
                )
                if running_job is None:
                    db.query(Job).filter(Job.id == job_id, Job.status == 'starting').update(
                        {Job.status: 'queued'}, synchronize_session=False,
                    )
                    db.commit()
                    return False, 'Maximum workers already running'

                current_position = get_active_position(running_job.id)
                db.refresh(running_job)
                running_job.status = 'paused'
                running_job.cancel_requested = False
                running_job.eta_seconds = None
                if current_position is not None and current_position > 0:
                    running_job.resume_position_seconds = current_position
                stop_encode_timing(running_job)
                db.commit()
                stop_active_ffmpeg(running_job.id)
                _publish_job(running_job, throttle_progress=False)
                broker.publish_system_event('job_paused', job_id=running_job.id)

            db.refresh(job)
            _publish_job(job, throttle_progress=False)

            worker = Thread(target=_process_job, args=(job_id,), daemon=True, name=f'optimizer-job-{job_id}')
            _active_workers[job_id] = worker
            worker.start()
            if manual:
                _manually_started.add(job_id)
        return True, None
    finally:
        db.close()


def _should_workers_run(settings: Settings, now: datetime) -> bool:
    _ = now
    if _queue_paused:
        return False
    return bool(settings.enable_optimizer)


def _reap_dead_workers() -> None:
    with _pool_lock:
        dead = [job_id for job_id, thread in _active_workers.items() if thread.ident is not None and not thread.is_alive()]
        for job_id in dead:
            _active_workers.pop(job_id, None)
            _manually_started.discard(job_id)
    for job_id in dead:
        logger.warning('Queue manager: reaped dead worker entry for job %s', job_id)


def _manager_loop() -> None:
    global _workers_allowed
    global _last_prune_at
    global _last_schedule_check_at
    global _last_workers_allowed
    while not stop_event.is_set():
        loop_sleep_seconds = 0.2
        launched_worker = False
        global _last_tick_at, _last_error, _last_error_at
        _last_tick_at = datetime.now(UTC)
        db = SessionLocal()
        try:
            settings = _get_settings(db)
            _workers_allowed = _should_workers_run(settings, datetime.now())
            if _last_workers_allowed is None:
                _last_workers_allowed = _workers_allowed
            elif _workers_allowed != _last_workers_allowed:
                if not _queue_paused:
                    if _workers_allowed:
                        broker.publish_system_event('queue_resumed', reason='schedule')
                    else:
                        broker.publish_system_event('queue_paused', reason='schedule')
                _last_workers_allowed = _workers_allowed

            now_monotonic = time.monotonic()
            if now_monotonic - _last_prune_at >= 60:
                deleted = prune_job_history(db, int(settings.history_retention_days))
                if deleted:
                    logger.info('Pruned %s stale completed jobs', deleted)
                _last_prune_at = now_monotonic

            if now_monotonic - _last_schedule_check_at >= 60:
                _last_schedule_check_at = now_monotonic
                _enforce_library_schedule_policies(db, settings, datetime.now())
                try:
                    _maybe_resume_after_low_disk(settings)
                except Exception:
                    logger.exception('Low-disk auto-resume check failed')
                try:
                    from app.services.download_monitor_service import reconcile_waiting_encode_downloads
                    repaired = reconcile_waiting_encode_downloads(db)
                    if repaired:
                        logger.info('Repaired %s waiting_encode download rows', repaired)
                except Exception:
                    logger.exception('waiting_encode reconciliation failed')
                    db.rollback()

            max_workers = max(1, int(settings.max_workers))
            _reap_dead_workers()

            if _workers_allowed:
                while True:
                    with _pool_lock:
                        active_count = len(_active_workers)
                    if active_count >= max_workers:
                        break

                    next_job_id = _claim_next_queued_job(db, settings, datetime.now())
                    if not next_job_id:
                        break

                    worker = Thread(target=_process_job, args=(next_job_id,), daemon=True, name=f'optimizer-job-{next_job_id}')
                    # Register before start(): a worker that exits immediately
                    # pops its own entry in finally; registering afterwards would
                    # leak a dead thread into the pool and wedge a worker slot.
                    with _pool_lock:
                        _active_workers[next_job_id] = worker
                    try:
                        worker.start()
                    except Exception:
                        with _pool_lock:
                            _active_workers.pop(next_job_id, None)
                        raise
                    launched_worker = True
            else:
                # Paused/disabled queue: back off to reduce idle DB churn.
                loop_sleep_seconds = 1.0
        except Exception as exc:
            # Never let one bad cycle kill the manager thread: a dead manager
            # leaves every queued job waiting forever with no visible error.
            logger.exception('Queue manager cycle failed; retrying')
            _last_error = f'{type(exc).__name__}: {exc}'
            _last_error_at = datetime.now(UTC)
            try:
                db.rollback()
            except Exception:
                pass
            loop_sleep_seconds = 5.0
        finally:
            db.close()

        if _workers_allowed and not launched_worker:
            # Nothing started this cycle; poll more slowly while idle.
            loop_sleep_seconds = 1.0

        time.sleep(loop_sleep_seconds)


def get_worker_status() -> dict:
    with _pool_lock:
        active_job_ids = sorted(_active_workers.keys())
    with _hold_reasons_lock:
        hold_reasons = dict(_hold_reasons)
    return {
        'manager_alive': bool(_manager_thread and _manager_thread.is_alive()),
        'workers_allowed': bool(_workers_allowed),
        'queue_paused': bool(_queue_paused),
        'low_disk': bool(_disk_space_alert_active),
        'active_job_ids': active_job_ids,
        'last_tick_at': _last_tick_at.isoformat() if _last_tick_at else None,
        'last_error': _last_error,
        'last_error_at': _last_error_at.isoformat() if _last_error_at else None,
        'hold_reasons': {str(job_id): reason for job_id, reason in hold_reasons.items()},
    }


def start_worker() -> Thread:
    global _manager_thread
    if _manager_thread and _manager_thread.is_alive():
        return _manager_thread

    stop_event.clear()
    _manager_thread = Thread(target=_manager_loop, name='optimizer-manager', daemon=True)
    _manager_thread.start()
    return _manager_thread


def _prepare_active_jobs_for_shutdown() -> None:
    with _pool_lock:
        active_job_ids = list(_active_workers.keys())
    if not active_job_ids:
        return

    db = SessionLocal()
    try:
        settings = _get_settings(db)
        requeue_on_restart = bool(getattr(settings, 'requeue_interrupted_jobs', True))
        for job_id in active_job_ids:
            current_position = get_active_position(job_id)
            stop_active_ffmpeg(job_id)
            job = db.query(Job).filter(Job.id == job_id).first()
            if job is None or job.status in TERMINAL_STATUSES:
                continue
            job.cancel_requested = False
            job.eta_seconds = None
            job.fps = None
            job.output_path = None
            job.completed_at = None
            if current_position is not None and current_position > 0:
                job.resume_position_seconds = current_position
            if requeue_on_restart:
                job.status = 'queued'
                job.error_message = 'Interrupted by application shutdown; queued to resume'
                stop_encode_timing(job, include_idle_since_last_activity=False)
            db.commit()
            _publish_job(job, throttle_progress=False)
    except Exception:
        logger.warning('Failed to prepare active jobs for shutdown', exc_info=True)
    finally:
        db.close()


def stop_worker() -> None:
    global _manager_thread
    global _last_workers_allowed
    stop_event.set()
    _prepare_active_jobs_for_shutdown()

    if _manager_thread and _manager_thread.is_alive():
        _manager_thread.join(timeout=5)

    with _pool_lock:
        workers = list(_active_workers.values())
    for worker in workers:
        if worker.is_alive():
            worker.join(timeout=30)

    _manager_thread = None
    _last_workers_allowed = None

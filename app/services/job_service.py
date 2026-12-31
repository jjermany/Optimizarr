from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import re
from typing import Callable

from sqlalchemy.orm import Session

from app.models.download_job import DownloadJob
from app.models.job import Job
from app.models.library import Library, LibraryProfile
from app.models.settings import Settings
from app.services import optimization_service
from app.services.job_timing_service import reset_encode_timing, stop_encode_timing
from app.services.media_extras import has_extra_suffix
from app.services.output_naming import normalize_output_naming, resolution_suffix, target_satisfying_suffixes
from app.services.movie_edition import movie_path_edition, split_movie_edition

TERMINAL_STATUSES = {'complete', 'failed', 'skipped', 'cancelled'}


def _profile_snapshot(profile: LibraryProfile | None) -> str | None:
    if profile is None:
        return None

    return json.dumps(
        {
            'target_resolution': profile.target_resolution,
            'minimum_source_resolution': profile.minimum_source_resolution,
            'codec': profile.codec.value,
            'container': profile.container.value,
            'audio_mode': profile.audio_mode.value,
            'audio_language': str(getattr(profile, 'audio_language', '') or ''),
            'bitrate_mode': profile.bitrate_mode.value,
            'bitrate_mbps': profile.bitrate_mbps,
            'crf': profile.crf,
            'speed_preset': profile.speed_preset.value,
            'hdr_only': profile.hdr_only,
            'tone_map_hdr': profile.tone_map_hdr,
            'max_workers': profile.max_workers,
            'schedule_enabled': profile.schedule_enabled,
            'schedule_start_hour': profile.schedule_start_hour,
            'schedule_end_hour': profile.schedule_end_hour,
            'schedule_policy': profile.schedule_policy.value,
            'output_suffix': resolution_suffix(profile.target_resolution),
            'legacy_output_suffix': str(getattr(profile, 'output_suffix', '') or ''),
            'output_naming': normalize_output_naming(getattr(profile, 'output_naming', None)),
            'output_conflict_policy': profile.output_conflict_policy.value,
            'av1_fallback_codec': profile.av1_fallback_codec.value,
            'preferred_video_encoder': profile.preferred_video_encoder.value,
        }
    )


def create_job(
    db: Session,
    source_path: str,
    library_id: int | None = None,
    profile: LibraryProfile | None = None,
    source_resolution: int | None = None,
    source_is_hdr: bool | None = None,
    status: str = 'queued',
    source_width: int | None = None,
) -> Job:
    existing = get_existing_job_for_source(
        db, source_path, library_id=library_id)
    if existing is not None:
        changed = False
        if existing.library_id is None and library_id is not None:
            existing.library_id = library_id
            changed = True
        if existing.profile_snapshot_json is None and profile is not None:
            existing.profile_snapshot_json = _profile_snapshot(profile)
            changed = True
        if existing.source_resolution is None and source_resolution is not None:
            existing.source_resolution = source_resolution
            changed = True
        if existing.source_width is None and source_width is not None:
            existing.source_width = source_width
            changed = True
        if existing.source_is_hdr is None and source_is_hdr is not None:
            existing.source_is_hdr = source_is_hdr
            changed = True
        if changed:
            db.commit()
            db.refresh(existing)
        return existing

    job = Job(
        input_path=source_path,
        status=status,
        library_id=library_id,
        profile_snapshot_json=_profile_snapshot(profile),
        source_resolution=source_resolution,
        source_width=source_width,
        source_is_hdr=source_is_hdr,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def refresh_queued_job_snapshots(db: Session, library_id: int, profile: LibraryProfile) -> int:
    """Re-snapshot the profile onto every queued job for a library.

    Called after a library profile is updated so that jobs waiting in the queue
    pick up the new settings (e.g. speed_preset, codec, bitrate) rather than
    the stale snapshot that was taken when they were originally created. That
    includes jobs with a saved partial encode: the encoder continues it only if
    the new settings would produce matching streams, and starts over otherwise.

    Returns the number of jobs updated.
    """
    snapshot = _profile_snapshot(profile)
    updated = (
        db.query(Job)
        .filter(Job.library_id == library_id, Job.status == 'queued')
        .all()
    )
    for job in updated:
        job.profile_snapshot_json = snapshot
    if updated:
        db.commit()
    return len(updated)


def job_exists_for_source(db: Session, source_path: str, library_id: int | None = None) -> bool:
    return get_existing_job_for_source(db, source_path, library_id=library_id) is not None


def _path_parts(path_value: str) -> list[str]:
    return [part for part in re.split(r'[\\/]+', str(path_value or '').strip()) if part]


def _normalize_identity_text(value: str) -> str:
    return re.sub(r'[^a-z0-9]+', '', value.lower())


def _strip_release_suffix(value: str) -> str:
    stripped = re.sub(r'\[[^\]]+\]', ' ', value)
    stripped = re.sub(
        r'\([^\)]*(?:2160p|1080p|720p|480p|x264|x265|h264|h265|hevc|av1|web|bluray|remux)[^\)]*\)',
        ' ',
        stripped,
        flags=re.IGNORECASE,
    )
    stripped = re.sub(
        r'\b(?:2160p|1080p|720p|480p|x264|x265|h264|h265|hevc|av1|web|bluray|remux|web-dl|webrip|hdrip|brrip|bdrip|atmos|truehd)\b',
        ' ',
        stripped,
        flags=re.IGNORECASE,
    )
    return stripped.replace('.', ' ').replace('_', ' ').strip()


def media_identity_key(source_path: str) -> str | None:
    parts = _path_parts(source_path)
    if not parts:
        return None

    stem = re.sub(r'\.[^.\\/]+$', '', parts[-1])
    cleaned_stem = _strip_release_suffix(stem)
    episode_match = re.search(
        r'\bS(\d{1,2})\s*E(\d{1,3})\b', cleaned_stem, flags=re.IGNORECASE)
    if episode_match:
        title = cleaned_stem[:episode_match.start()].strip(' ._-')
        if (not title or re.fullmatch(r'(?:season\s*)?\d{1,2}', title, flags=re.IGNORECASE)) and len(parts) >= 3:
            title = parts[-3]
        normalized_title = _normalize_identity_text(title)
        if normalized_title:
            season = int(episode_match.group(1))
            episode = int(episode_match.group(2))
            return f'tv:{normalized_title}:s{season:02d}:e{episode:03d}'

    names = [stem, *parts[-2:-1]]
    for name in names:
        candidate = _strip_release_suffix(name)
        paren_match = re.search(r'\(((?:19|20)\d{2})\)', candidate)
        year_match = paren_match or re.search(r'\b((?:19|20)\d{2})\b', candidate)
        if not year_match:
            continue
        title = candidate[:year_match.start()].strip(' ._-')
        base_title, name_editions = split_movie_edition(name)
        if name_editions:
            title = _strip_release_suffix(base_title)
        normalized_title = _normalize_identity_text(title)
        if normalized_title:
            edition_key = '+'.join(sorted(movie_path_edition(source_path)))
            identity = f'movie:{normalized_title}:{year_match.group(1)}'
            return f'{identity}:{edition_key}' if edition_key else identity

    return None


def _job_blocks_identity_dedupe(job: Job) -> bool:
    return job.status not in TERMINAL_STATUSES


def get_existing_job_for_source(db: Session, source_path: str, library_id: int | None = None) -> Job | None:
    # Completed jobs normally block re-queuing, but stale "complete" rows whose
    # output no longer exists are treated as retryable.
    _RETRYABLE_STATUSES = {'failed', 'skipped', 'cancelled'}
    candidates = (
        db.query(Job)
        .filter(Job.input_path == source_path, ~Job.status.in_(_RETRYABLE_STATUSES))
        .order_by(Job.created_at.asc(), Job.id.asc())
        .all()
    )
    for job in candidates:
        if job.status != 'complete':
            return job
        output = Path(job.output_path) if job.output_path else None
        if output and output.exists():
            return job

    identity_key = media_identity_key(source_path)
    if not identity_key or library_id is None:
        return None

    identity_candidates = (
        db.query(Job)
        .filter(
            Job.input_path != source_path,
            Job.library_id == library_id,
            ~Job.status.in_(TERMINAL_STATUSES),
        )
        .order_by(Job.created_at.asc(), Job.id.asc())
        .all()
    )
    for job in identity_candidates:
        if _job_blocks_identity_dedupe(job) and media_identity_key(job.input_path) == identity_key:
            return job
    return None


def get_job(db: Session, job_id: int) -> Job | None:
    return db.query(Job).filter(Job.id == job_id).first()


def delete_job(db: Session, job_id: int) -> bool:
    job = get_job(db, job_id)
    if not job:
        return False

    settings = _get_settings(db)
    if job.status not in TERMINAL_STATUSES:
        job.cancel_requested = True
        optimization_service.stop_active_ffmpeg(job.id)
        optimization_service.delete_workspace(settings, job.id)
        stop_encode_timing(job)

    db.delete(job)
    db.commit()
    return True


def list_jobs(db: Session) -> list[Job]:
    return db.query(Job).order_by(Job.created_at.desc()).all()


def _get_settings(db: Session) -> Settings:
    settings = db.query(Settings).first()
    if settings:
        return settings

    settings = Settings()
    db.add(settings)
    db.commit()
    db.refresh(settings)
    return settings


def _probe_partial_duration(workspace: Path) -> float | None:
    return optimization_service.saved_resume_position(workspace)


def cancel_job(db: Session, job_id: int) -> Job | None:
    job = get_job(db, job_id)
    if not job:
        return None

    if job.status in TERMINAL_STATUSES:
        return job

    was_running = job.status == 'running'
    if job.status in {'running', 'starting', 'preflight'}:
        optimization_service.stop_active_ffmpeg(job.id)

    if job.status in {'queued', 'running', 'starting', 'preflight'}:
        job.status = 'queued'
        job.error_message = None
        job.eta_seconds = None
        job.fps = None
        job.cancel_requested = False
        job.completed_at = None
        if was_running:
            stop_encode_timing(job)

    db.commit()
    db.refresh(job)
    return job


def retry_job(db: Session, job_id: int) -> Job | None:
    job = get_job(db, job_id)
    if not job:
        return None

    if job.status not in {'failed', 'cancelled'}:
        return job

    settings = _get_settings(db)
    if not job.resume_position_seconds:
        workspace = Path(settings.workspace_root) / str(job.id)
        partial_duration = _probe_partial_duration(workspace)
        if partial_duration and partial_duration > 0:
            job.resume_position_seconds = partial_duration
        else:
            job.progress_percent = 0

    job.status = 'queued'
    job.retry_count = 0
    job.fps = None
    job.eta_seconds = None
    job.output_path = None
    job.error_message = None
    job.cancel_requested = False
    job.completed_at = None
    db.commit()
    db.refresh(job)
    return job


def pause_job(db: Session, job_id: int) -> Job | None:
    job = get_job(db, job_id)
    if not job:
        return None

    if job.status != 'running':
        return job

    # Capture the current encode position before terminating FFmpeg so we can
    # resume from that offset instead of re-encoding from the beginning.
    current_position = optimization_service.get_active_position(job_id)

    job.status = 'paused'
    job.cancel_requested = False
    job.eta_seconds = None
    if current_position is not None and current_position > 0:
        job.resume_position_seconds = current_position
    stop_encode_timing(job)
    # Commit before stopping FFmpeg so the worker finds the new status as soon as
    # the process exits.
    db.commit()
    optimization_service.stop_active_ffmpeg(job_id)
    db.refresh(job)
    return job


def resume_job(db: Session, job_id: int) -> Job | None:
    job = get_job(db, job_id)
    if not job:
        return None

    if job.status not in {'paused', 'paused_schedule'}:
        return job

    # Do NOT delete the partial output — it will be used to resume encoding from
    # the saved position rather than starting over from the beginning.
    if not job.resume_position_seconds:
        # FFmpeg can go without reporting a position; look at what it wrote.
        workspace = Path(_get_settings(db).workspace_root) / str(job.id)
        job.resume_position_seconds = _probe_partial_duration(workspace)
    job.status = 'queued'
    job.fps = None
    job.eta_seconds = None
    job.error_message = None
    job.cancel_requested = False
    job.completed_at = None
    # resume_position_seconds and progress_percent are intentionally preserved so
    # optimize_video knows where to seek and the UI shows existing progress.
    db.commit()
    db.refresh(job)
    return job


def abort_job(db: Session, job_id: int) -> Job | None:
    job = get_job(db, job_id)
    if not job:
        return None

    if job.status in TERMINAL_STATUSES:
        return job

    settings = _get_settings(db)
    was_running = job.status == 'running'
    worker_active = job.status in {'starting', 'preflight', 'running'}
    # Keep the workspace while a running worker is winding down so an in-flight
    # ffmpeg process does not continue writing into a deleted directory.
    # The worker cooperatively observes cancel_requested and finalizes state.
    job.cancel_requested = True
    if job.status == 'queued':
        job.status = 'cancelled'
        job.progress_percent = 0
        job.fps = None
        job.eta_seconds = None
        job.output_path = None
        job.error_message = 'Aborted by user'
        job.cancel_requested = False
        job.completed_at = datetime.now(UTC)
        stop_encode_timing(job)
    elif worker_active:
        job.status = 'aborting'
        job.error_message = 'Aborting by user request'
        job.eta_seconds = None
        job.completed_at = None
        if was_running:
            stop_encode_timing(job)
    else:
        job.status = 'cancelled'
        job.error_message = 'Aborted by user'
        job.progress_percent = 0
        job.fps = None
        job.eta_seconds = None
        job.output_path = None
        job.completed_at = datetime.now(UTC)
        job.cancel_requested = False
        stop_encode_timing(job)
    # Commit before stopping FFmpeg so the worker finds the new status as soon as
    # the process exits.
    db.commit()
    optimization_service.stop_active_ffmpeg(job_id)
    if not worker_active:
        optimization_service.delete_workspace(settings, job_id)
    db.refresh(job)
    return job


def discard_progress_and_requeue(db: Session, job_id: int) -> Job | None:
    """Stop the job (if running), wipe its partial workspace and progress
    data, then return it to the queue so it restarts from the beginning.

    This is offered as an alternative to a full abort when the job is paused
    and has partial progress – the user can choose to keep the item in the
    queue rather than removing it entirely.
    """
    job = get_job(db, job_id)
    if not job:
        return None

    settings = _get_settings(db)
    optimization_service.stop_active_ffmpeg(job_id)
    optimization_service.delete_workspace(settings, job_id)

    job.status = 'queued'
    job.progress_percent = 0
    job.resume_position_seconds = None
    job.fps = None
    job.eta_seconds = None
    job.output_path = None
    job.error_message = None
    job.cancel_requested = False
    job.completed_at = None
    job.retry_count = 0
    reset_encode_timing(job, clear_duration=True)
    db.commit()
    db.refresh(job)
    return job


def prune_job_history(db: Session, retention_days: int) -> int:
    if retention_days <= 0:
        return 0

    cutoff = datetime.now(UTC) - timedelta(days=retention_days)
    stale_jobs = (
        db.query(Job)
        .filter(Job.status.in_(TERMINAL_STATUSES), Job.completed_at.is_not(None), Job.completed_at < cutoff)
        .all()
    )

    deleted_count = len(stale_jobs)
    for stale_job in stale_jobs:
        db.delete(stale_job)

    if deleted_count:
        db.commit()

    return deleted_count


def has_completed_job_for_identity(db: Session, source_path: str, library_id: int) -> bool:
    identity_key = media_identity_key(source_path)
    if not identity_key:
        return False

    # Check for completed encode jobs
    encode_jobs = (
        db.query(Job)
        .filter(
            Job.library_id == library_id,
            Job.status == 'complete'
        )
        .all()
    )
    for job in encode_jobs:
        if media_identity_key(job.input_path) == identity_key:
            if job.output_path and Path(job.output_path).exists():
                return True

    # Check for completed download jobs
    download_jobs = (
        db.query(DownloadJob)
        .filter(
            DownloadJob.library_id == library_id,
            DownloadJob.status == 'complete'
        )
        .all()
    )
    for job in download_jobs:
        if media_identity_key(job.source_file_path) == identity_key:
            if job.imported_file_path and Path(job.imported_file_path).exists():
                return True

    return False


def _same_resolved_path(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return left == right


def _cleanup_profile_values(db: Session, library_id: int | None) -> tuple[int, tuple[str, ...]]:
    if library_id is None:
        return 1080, target_satisfying_suffixes(1080)
    profile = db.query(LibraryProfile).filter(LibraryProfile.library_id == library_id).first()
    if profile is None:
        return 1080, target_satisfying_suffixes(1080)
    target_resolution = int(getattr(profile, 'target_resolution', 1080) or 1080)
    return (
        target_resolution,
        target_satisfying_suffixes(target_resolution, getattr(profile, 'output_suffix', None)),
    )


def _keep_path_is_cleanup_safe(
    keep_path: Path,
    *,
    source_path: str,
    current_job_id: int | None,
    current_download_job_id: int | None,
    target_resolution: int,
    output_suffix: str | tuple[str, ...],
) -> bool:
    if not keep_path.exists() or not keep_path.is_file():
        return False
    if _same_resolved_path(keep_path, Path(str(source_path or '').strip())):
        return False
    if current_job_id is not None:
        return True
    if current_download_job_id is not None:
        return _is_optimized_cleanup_artifact(
            keep_path,
            kind='download',
            target_resolution=target_resolution,
            output_suffix=output_suffix,
        )
    return False


def _all_job_input_paths(db: Session) -> set[str]:
    """Resolved input paths of every job: these are library sources, never outputs."""
    paths: set[str] = set()
    for (input_path,) in db.query(Job.input_path).all():
        value = str(input_path or '').strip()
        if not value:
            continue
        try:
            paths.add(str(Path(value).resolve()))
        except OSError:
            paths.add(value)
    return paths


def _is_job_input_path(path: Path, input_paths: set[str]) -> bool:
    try:
        return str(path.resolve()) in input_paths
    except OSError:
        return str(path) in input_paths


def cleanup_optimized_outputs(db: Session) -> tuple[int, list[int]]:
    # Only completed jobs wrote their output_path. Skipped ("output exists") and
    # failed jobs can record a pre-existing user file there.
    completed_jobs = db.query(Job).filter(
        Job.status == 'complete', Job.output_path.is_not(None)).all()
    job_input_paths = _all_job_input_paths(db)

    artifact_groups: dict[tuple[int | None, str], list[dict]] = {}
    for job in completed_jobs:
        identity_key = media_identity_key(job.input_path)
        if not identity_key:
            continue

        output_path = str(job.output_path or '').strip()
        if not output_path:
            continue

        candidate = Path(output_path)
        if not candidate.exists() or not candidate.is_file():
            continue
        if _same_resolved_path(candidate, Path(str(job.input_path or '').strip())):
            continue
        if _is_job_input_path(candidate, job_input_paths):
            continue
        target_resolution, output_suffix = _cleanup_profile_values(db, job.library_id)
        if not _is_optimized_cleanup_artifact(
            candidate,
            kind='encode',
            target_resolution=target_resolution,
            output_suffix=output_suffix,
        ):
            continue

        artifact_groups.setdefault((job.library_id, identity_key), []).append({
            'path': candidate,
            'completed_at': job.completed_at,
            'record': job,
        })

    removed_files = 0
    removed_job_ids: list[int] = []
    for artifacts in artifact_groups.values():
        unique_by_path = {str(artifact['path']): artifact for artifact in artifacts}
        if len(unique_by_path) <= 1:
            continue

        def sort_key(artifact: dict) -> tuple:
            try:
                size = artifact['path'].stat().st_size
            except OSError:
                size = 0
            return (
                size,
                artifact['completed_at'] is not None,
                artifact['completed_at'],
                str(artifact['path']),
            )

        sorted_artifacts = sorted(unique_by_path.values(), key=sort_key, reverse=True)
        keep_path = str(sorted_artifacts[0]['path'])
        for artifact in sorted_artifacts[1:]:
            candidate = Path(artifact['path'])
            if str(candidate) == keep_path:
                continue

            candidate.unlink(missing_ok=True)
            if not candidate.exists():
                job = artifact['record']
                removed_files += 1
                removed_job_ids.append(job.id)
                job.output_path = None

    if removed_job_ids:
        db.commit()

    return removed_files, removed_job_ids


def cleanup_replaced_optimized_outputs(
    db: Session,
    *,
    library_id: int | None,
    source_path: str,
    keep_output_path: str | None,
    current_job_id: int | None = None,
    current_download_job_id: int | None = None,
) -> tuple[int, list[int], list[int]]:
    """Remove older optimized outputs for the same media after an upgrade wins.

    Radarr/Sonarr upgrades can replace the source path, leaving prior optimized
    outputs behind with a different stem. This runs only after the new output or
    import has completed, and only deletes files recorded as older Optimizarr
    outputs/imports.
    """
    identity_key = media_identity_key(source_path)
    if library_id is None or not identity_key:
        return 0, [], []

    target_resolution, output_suffix = _cleanup_profile_values(db, library_id)
    if not keep_output_path:
        return 0, [], []

    keep_candidate = Path(keep_output_path)
    keep_path = keep_candidate.resolve()
    if not _keep_path_is_cleanup_safe(
        keep_candidate,
        source_path=source_path,
        current_job_id=current_job_id,
        current_download_job_id=current_download_job_id,
        target_resolution=target_resolution,
        output_suffix=output_suffix,
    ):
        return 0, [], []

    removed_files = 0
    affected_job_ids: list[int] = []
    affected_download_job_ids: list[int] = []

    completed_jobs = (
        db.query(Job)
        .filter(
            Job.library_id == library_id,
            Job.status == 'complete',
            Job.output_path.is_not(None),
        )
        .order_by(Job.completed_at.desc(), Job.id.desc())
        .all()
    )
    for job in completed_jobs:
        if current_job_id is not None and job.id == current_job_id:
            continue
        if media_identity_key(job.input_path) != identity_key:
            continue

        output_path_value = str(job.output_path or '').strip()
        if not output_path_value:
            continue
        output_path = Path(output_path_value)

        try:
            if keep_path is not None and output_path.resolve() == keep_path:
                continue
        except OSError:
            pass

        # Never delete a library source file masquerading as an output record.
        if _same_resolved_path(output_path, Path(str(job.input_path or '').strip())):
            continue
        if not output_path.exists() or not output_path.is_file():
            job.output_path = None
            continue

        output_path.unlink(missing_ok=True)
        if output_path.exists():
            continue

        removed_files += 1
        affected_job_ids.append(job.id)
        job.output_path = None

    completed_download_jobs = (
        db.query(DownloadJob)
        .filter(
            DownloadJob.library_id == library_id,
            DownloadJob.status == 'complete',
            DownloadJob.imported_file_path.is_not(None),
        )
        .order_by(DownloadJob.completed_at.desc(), DownloadJob.id.desc())
        .all()
    )
    for download_job in completed_download_jobs:
        if current_download_job_id is not None and download_job.id == current_download_job_id:
            continue
        if media_identity_key(download_job.source_file_path) != identity_key:
            continue

        imported_path_value = str(download_job.imported_file_path or '').strip()
        if not imported_path_value:
            continue
        imported_path = Path(imported_path_value)

        try:
            if keep_path is not None and imported_path.resolve() == keep_path:
                continue
        except OSError:
            pass

        if _same_resolved_path(imported_path, Path(str(download_job.source_file_path or '').strip())):
            continue
        if not imported_path.exists() or not imported_path.is_file():
            download_job.imported_file_path = None
            continue
        if not _is_optimized_cleanup_artifact(
            imported_path,
            kind='download',
            target_resolution=target_resolution,
            output_suffix=output_suffix,
        ):
            continue

        imported_path.unlink(missing_ok=True)
        if imported_path.exists():
            continue

        removed_files += 1
        affected_download_job_ids.append(download_job.id)
        download_job.imported_file_path = None

    return removed_files, affected_job_ids, affected_download_job_ids


DuplicateCleanupProgressCallback = Callable[[int, str], None]


_VIDEO_SUFFIXES = {'.mkv', '.mp4', '.mov', '.m4v', '.avi', '.ts', '.m2ts', '.wmv'}


def _has_exact_resolution_label(path: Path, target_resolution: int) -> bool:
    stem_lower = path.stem.lower()
    target = int(target_resolution)
    if target == 1080 and re.search(r'\b2k\b', stem_lower):
        return False
    if re.search(rf'(?<!\d){target}p(?!\d)', stem_lower):
        return True
    if re.search(rf'(?<!\d){target}i(?!\d)', stem_lower):
        return True
    if re.search(rf'\b\d{{3,4}}x{target}\b', stem_lower):
        return True
    if target == 2160 and re.search(r'\b4k\b', stem_lower):
        return True
    return False


def _is_optimized_cleanup_artifact(
    path: Path,
    *,
    kind: str,
    target_resolution: int,
    output_suffix: str | tuple[str, ...],
) -> bool:
    if kind == 'encode':
        return True
    if output_suffix and path.stem.endswith(output_suffix):
        return True
    if _has_exact_resolution_label(path, target_resolution):
        return True

    height = optimization_service.probe_video_height(str(path))
    width = optimization_service.probe_video_width(str(path))
    return optimization_service.dimensions_match_target_box(width, height, target_resolution)


def find_existing_target_artifact_for_identity(
    source_path: str,
    target_resolution: int,
    output_suffix: str | tuple[str, ...] = '',
) -> Path | None:
    """Find a same-folder artifact for the same media that satisfies the target."""
    identity_key = media_identity_key(source_path)
    source = Path(source_path)
    parent = source.parent
    if not parent.exists() or not parent.is_dir():
        return None

    # A title/year identity is deliberately required for database-wide dedupe,
    # but same-folder artifact detection can safely use a narrower filename
    # fallback.  Some managers omit the year from filenames (or only put it in
    # metadata), which previously disabled this check entirely.
    def local_title_key(path: Path) -> str:
        title, editions = split_movie_edition(path.name)
        if editions:
            return _normalize_identity_text(re.sub(r'\[[^\]]+\]|\{[^}]+\}', ' ', title))
        stem = re.sub(r'\[[^\]]+\]|\{[^}]+\}', ' ', path.stem)
        stem = re.split(
            r'(?i)(?:\b(?:19|20)\d{2}\b|\b(?:2160|1080|720|480)[pi]\b|\b[24]k\b)',
            stem,
            maxsplit=1,
        )[0]
        return _normalize_identity_text(stem)

    source_local_key = local_title_key(source)
    source_edition = movie_path_edition(source_path) if not identity_key else frozenset()

    source_resolved = None
    try:
        source_resolved = source.resolve()
    except OSError:
        source_resolved = None

    for candidate in parent.iterdir():
        if not candidate.is_file() or candidate.suffix.lower() not in _VIDEO_SUFFIXES:
            continue
        # A trailer shares the movie's title and year but is not a copy of it.
        if has_extra_suffix(candidate):
            continue
        try:
            if source_resolved is not None and candidate.resolve() == source_resolved:
                continue
        except OSError:
            if candidate == source:
                continue
        candidate_identity = media_identity_key(str(candidate))
        if identity_key:
            if candidate_identity != identity_key:
                continue
        elif (
            not source_local_key
            or local_title_key(candidate) != source_local_key
            or movie_path_edition(str(candidate)) != source_edition
        ):
            continue
        if output_suffix and candidate.stem.endswith(output_suffix):
            return candidate
        if _has_exact_resolution_label(candidate, target_resolution):
            return candidate
        candidate_height = optimization_service.probe_video_height(str(candidate))
        candidate_width = optimization_service.probe_video_width(str(candidate))
        if optimization_service.dimensions_match_target_box(
            candidate_width,
            candidate_height,
            target_resolution,
        ):
            return candidate
    return None


def cleanup_duplicate_optimized_outputs(
    db: Session,
    progress_callback: DuplicateCleanupProgressCallback | None = None,
) -> tuple[int, list[int]]:
    libraries: list[Library] = []
    for library in db.query(Library).all():
        if library.profile is None:
            continue
        library_path_value = str(library.path or '').strip()
        if not library_path_value:
            continue
        library_path = Path(library_path_value)
        if library_path.exists() and library_path.is_dir():
            libraries.append(library)

    removed_files = 0
    affected_library_ids: list[int] = []
    affected_library_ids_seen: set[int] = set()
    job_input_paths = _all_job_input_paths(db)

    if progress_callback is not None:
        progress_callback(1, 'Starting duplicate optimized output cleanup')

    if not libraries:
        if progress_callback is not None:
            progress_callback(100, 'No libraries found to scan')
        return 0, []

    total_libraries = len(libraries)
    for library_index, library in enumerate(libraries, start=1):
        profile = library.profile
        if profile is None:
            continue

        library_path = Path(str(library.path or '').strip())
        if not library_path.exists() or not library_path.is_dir():
            continue

        library_name = str(library.name or library.path or f'Library {library.id}')
        library_start = int(((library_index - 1) / total_libraries) * 92) + 2
        library_end = int((library_index / total_libraries) * 92) + 2
        library_span = max(1, library_end - library_start)
        records_progress = library_start + max(1, int(library_span * 0.42))
        target_resolution = int(getattr(profile, 'target_resolution', 1080) or 1080)
        output_suffix = target_satisfying_suffixes(target_resolution, getattr(profile, 'output_suffix', None))

        if progress_callback is not None:
            progress_callback(library_start, f'Checking cleanup records in {library_name}')

        if progress_callback is not None:
            progress_callback(records_progress, f'Checking recorded outputs in {library_name}')

        artifact_groups: dict[str, list[dict]] = {}
        completed_encode_jobs = (
            db.query(Job)
            .filter(
                Job.library_id == library.id,
                Job.status == 'complete',
                Job.output_path.is_not(None),
            )
            .all()
        )
        for job in completed_encode_jobs:
            output_path = Path(str(job.output_path or '').strip())
            if not output_path.exists() or not output_path.is_file():
                continue
            if _same_resolved_path(output_path, Path(str(job.input_path or '').strip())):
                continue
            if _is_job_input_path(output_path, job_input_paths):
                continue
            identity_key = media_identity_key(job.input_path)
            if not identity_key:
                continue
            artifact_groups.setdefault(identity_key, []).append({
                'path': output_path,
                'completed_at': job.completed_at,
                'kind': 'encode',
                'record': job,
            })

        completed_download_jobs = (
            db.query(DownloadJob)
            .filter(
                DownloadJob.library_id == library.id,
                DownloadJob.status == 'complete',
                DownloadJob.imported_file_path.is_not(None),
            )
            .all()
        )
        for download_job in completed_download_jobs:
            imported_path = Path(
                str(download_job.imported_file_path or '').strip())
            if not imported_path.exists() or not imported_path.is_file():
                continue
            if _same_resolved_path(imported_path, Path(str(download_job.source_file_path or '').strip())):
                continue
            if _is_job_input_path(imported_path, job_input_paths):
                continue
            # Use the original source path for identity, not the imported path,
            # so downloaded artifacts can be grouped with encoded ones from the
            # same source for duplicate cleanup.
            identity_key = media_identity_key(str(download_job.source_file_path or ''))
            if not identity_key:
                continue
            artifact_groups.setdefault(identity_key, []).append({
                'path': imported_path,
                'completed_at': download_job.completed_at,
                'kind': 'download',
                'record': download_job,
            })

        for artifacts in artifact_groups.values():
            unique_by_path = {
                str(artifact['path']): artifact for artifact in artifacts}
            if len(unique_by_path) <= 1:
                continue

            optimized_artifacts = [
                artifact
                for artifact in unique_by_path.values()
                if _is_optimized_cleanup_artifact(
                    Path(artifact['path']),
                    kind=str(artifact['kind']),
                    target_resolution=target_resolution,
                    output_suffix=output_suffix,
                )
            ]
            if len(optimized_artifacts) <= 1:
                continue

            def sort_key(artifact: dict) -> tuple:
                try:
                    size = artifact['path'].stat().st_size
                except OSError:
                    size = 0
                return (
                    size,
                    artifact['completed_at'] is not None,
                    artifact['completed_at'],
                    str(artifact['path']),
                )

            sorted_artifacts = sorted(optimized_artifacts, key=sort_key, reverse=True)
            keep_path = str(sorted_artifacts[0]['path'])
            for artifact in optimized_artifacts:
                artifact_path = Path(artifact['path'])
                if str(artifact_path) == keep_path:
                    continue
                artifact_path.unlink(missing_ok=True)
                if artifact_path.exists():
                    continue
                removed_files += 1
                if artifact['kind'] == 'encode':
                    artifact['record'].output_path = None
                else:
                    artifact['record'].imported_file_path = None
                if library.id not in affected_library_ids_seen:
                    affected_library_ids.append(library.id)
                    affected_library_ids_seen.add(library.id)

        if progress_callback is not None:
            progress_callback(library_end, f'Finished scanning {library_name}')

    if progress_callback is not None:
        progress_callback(96, 'Saving cleanup results')
    db.commit()

    if progress_callback is not None:
        progress_callback(100, f'Duplicate cleanup complete. Removed {removed_files} file{"s" if removed_files != 1 else ""}')

    return removed_files, affected_library_ids


def abort_all_jobs(db: Session) -> list[Job]:
    targets = db.query(Job).filter(~Job.status.in_(TERMINAL_STATUSES)).all()
    if not targets:
        return []

    settings = _get_settings(db)
    now = datetime.now(UTC)
    # Stopping takes seconds per job. A job retried in the meantime has a new run
    # that must survive, so remember which runs this call is about.
    runs = {job.id: optimization_service.get_active_run(job.id) for job in targets}
    for job in targets:
        job.status = 'cancelled'
        job.progress_percent = 0
        job.fps = None
        job.eta_seconds = None
        job.output_path = None
        job.error_message = 'Aborted by user'
        job.cancel_requested = False
        job.completed_at = now
        stop_encode_timing(job)

    # Commit before stopping FFmpeg so each worker finds its job cancelled as
    # soon as the process exits.
    db.commit()
    for job in targets:
        if runs[job.id] is not None:
            optimization_service.stop_active_ffmpeg(job.id, only_run=runs[job.id])
        db.refresh(job)
        if job.status == 'cancelled':
            optimization_service.delete_workspace(settings, job.id)
    for job in targets:
        db.refresh(job)
    return targets


def remove_all_terminal_jobs(db: Session) -> list[int]:
    terminal_jobs = db.query(Job).filter(
        Job.status.in_(TERMINAL_STATUSES)).all()
    if not terminal_jobs:
        return []

    removed_job_ids = [job.id for job in terminal_jobs]
    for job in terminal_jobs:
        db.delete(job)
    db.commit()
    return removed_job_ids


def cancel_all_queued_jobs(db: Session) -> list[Job]:
    targets = db.query(Job).filter(Job.status == 'queued').all()
    if not targets:
        return []

    now = datetime.now(UTC)
    for job in targets:
        job.status = 'cancelled'
        job.completed_at = now
        stop_encode_timing(job)
    db.commit()
    for job in targets:
        db.refresh(job)
    return targets

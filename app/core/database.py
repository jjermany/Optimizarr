import os
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.orm import declarative_base, sessionmaker

DB_PATH = Path(os.getenv('PLEX_OPTIMIZER_DB_PATH', '/config/plex_optimizer.db'))
DB_PATH.parent.mkdir(parents=True, exist_ok=True)
DATABASE_URL = f"sqlite:///{DB_PATH}"

engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _table_columns(connection, table_name: str) -> set[str]:
    rows = connection.execute(text(f'PRAGMA table_info({table_name})')).fetchall()
    return {row[1] for row in rows}


def _add_column_if_missing(connection, table_name: str, column_name: str, column_ddl: str) -> None:
    existing_columns = _table_columns(connection, table_name)
    if column_name not in existing_columns:
        connection.execute(text(f'ALTER TABLE {table_name} ADD COLUMN {column_ddl}'))


def _hash_stored_release_guids(connection) -> None:
    """Replace release GUIDs saved by older versions with their SHA-256.

    A GUID can be a link carrying an API key or passkey. Keys that are already
    hashed are left as they are, so this is safe to run at every start.
    Releases that already failed keep being skipped: a release's key is
    hashed the same way when it is compared.
    """
    from app.core.release_keys import protect_pending_submission, protect_release_key, protect_release_key_list

    rows = connection.execute(text(
        'SELECT id, selected_release_key, failed_release_keys, pending_submission FROM download_jobs '
        "WHERE selected_release_key LIKE 'guid:%' OR failed_release_keys LIKE '%\"guid:%' "
        "OR pending_submission LIKE '%\"guid:%'"
    )).fetchall()
    for row_id, selected, failed, pending in rows:
        updates: dict[str, str] = {}
        if selected and protect_release_key(selected) != selected:
            updates['selected_release_key'] = protect_release_key(selected)
        converted_failed = protect_release_key_list(failed) if failed else None
        if converted_failed is not None:
            updates['failed_release_keys'] = converted_failed
        converted_pending = protect_pending_submission(pending) if pending else None
        if converted_pending is not None:
            updates['pending_submission'] = converted_pending
        if updates:
            assignments = ', '.join(f'{column} = :{column}' for column in updates)
            connection.execute(text(f'UPDATE download_jobs SET {assignments} WHERE id = :id'), {**updates, 'id': row_id})


def init_db() -> None:
    import app.models  # noqa: F401

    Base.metadata.create_all(bind=engine)

    with engine.begin() as connection:
        _add_column_if_missing(
            connection,
            'settings',
            'history_retention_days',
            'history_retention_days INTEGER NOT NULL DEFAULT 30',
        )
        _add_column_if_missing(
            connection,
            'settings',
            'global_quiet_enabled',
            'global_quiet_enabled BOOLEAN NOT NULL DEFAULT 0',
        )
        _add_column_if_missing(
            connection,
            'settings',
            'global_quiet_start_hour',
            'global_quiet_start_hour INTEGER NOT NULL DEFAULT 22',
        )
        _add_column_if_missing(
            connection,
            'settings',
            'global_quiet_end_hour',
            'global_quiet_end_hour INTEGER NOT NULL DEFAULT 6',
        )


        _add_column_if_missing(
            connection,
            'settings',
            'auto_discovery_enabled',
            'auto_discovery_enabled BOOLEAN NOT NULL DEFAULT 1',
        )
        _add_column_if_missing(
            connection,
            'settings',
            'discovery_method',
            "discovery_method VARCHAR(8) NOT NULL DEFAULT 'interval'",
        )
        _add_column_if_missing(
            connection,
            'settings',
            'discovery_interval_minutes',
            'discovery_interval_minutes INTEGER NOT NULL DEFAULT 30',
        )
        _add_column_if_missing(
            connection,
            'settings',
            'queue_sort',
            "queue_sort VARCHAR(9) NOT NULL DEFAULT 'default'",
        )
        # Reset removed year-based sort options to 'default'
        connection.execute(text(
            "UPDATE settings SET queue_sort = 'default' WHERE queue_sort IN ('year_desc', 'year_asc')"
        ))

        _add_column_if_missing(
            connection,
            'settings',
            'min_free_gb',
            'min_free_gb INTEGER NOT NULL DEFAULT 25',
        )

        _add_column_if_missing(
            connection,
            'settings',
            'workspace_root',
            "workspace_root VARCHAR(512) NOT NULL DEFAULT '/cache/workspaces'",
        )
        _add_column_if_missing(
            connection,
            'settings',
            'scan_probe_workers',
            'scan_probe_workers INTEGER NOT NULL DEFAULT 1',
        )
        _add_column_if_missing(
            connection,
            'settings',
            'requeue_interrupted_jobs',
            'requeue_interrupted_jobs BOOLEAN NOT NULL DEFAULT 1',
        )
        _add_column_if_missing(
            connection,
            'settings',
            'cleanup_workspaces_on_startup',
            'cleanup_workspaces_on_startup BOOLEAN NOT NULL DEFAULT 1',
        )
        _add_column_if_missing(
            connection,
            'settings',
            'queue_paused',
            'queue_paused BOOLEAN NOT NULL DEFAULT 0',
        )
        _add_column_if_missing(
            connection,
            'settings',
            'qbt_strike_check_interval_seconds',
            'qbt_strike_check_interval_seconds INTEGER NOT NULL DEFAULT 60',
        )
        _add_column_if_missing(
            connection,
            'settings',
            'qbt_metadata_max_strikes',
            'qbt_metadata_max_strikes INTEGER NOT NULL DEFAULT 3',
        )
        _add_column_if_missing(
            connection,
            'settings',
            'qbt_stalled_max_strikes',
            'qbt_stalled_max_strikes INTEGER NOT NULL DEFAULT 3',
        )
        _add_column_if_missing(
            connection,
            'settings',
            'qbt_slow_min_speed_bps',
            'qbt_slow_min_speed_bps INTEGER NOT NULL DEFAULT 0',
        )
        _add_column_if_missing(
            connection,
            'settings',
            'qbt_slow_max_strikes',
            'qbt_slow_max_strikes INTEGER NOT NULL DEFAULT 3',
        )
        _add_column_if_missing(
            connection,
            'settings',
            'qbt_slow_ignore_private',
            'qbt_slow_ignore_private BOOLEAN NOT NULL DEFAULT 1',
        )

        _add_column_if_missing(
            connection,
            'notification_settings',
            'notify_on_job_complete',
            'notify_on_job_complete BOOLEAN NOT NULL DEFAULT 0',
        )
        _add_column_if_missing(
            connection,
            'sabnzbd_settings',
            'max_download_retries',
            'max_download_retries INTEGER NOT NULL DEFAULT 10',
        )
        _add_column_if_missing(
            connection,
            'qbittorrent_settings',
            'max_download_retries',
            'max_download_retries INTEGER NOT NULL DEFAULT 1',
        )
        _add_column_if_missing(
            connection,
            'qbittorrent_settings',
            'category',
            "category VARCHAR(255) NOT NULL DEFAULT 'optimizarr'",
        )
        _add_column_if_missing(
            connection,
            'sabnzbd_settings',
            'category',
            "category VARCHAR(255) NOT NULL DEFAULT 'optimizarr'",
        )
        # Off for existing databases so an update never starts deleting
        # torrents on its own; new installs create the column from the model
        # default (on).
        _add_column_if_missing(
            connection,
            'qbittorrent_settings',
            'remove_completed',
            'remove_completed BOOLEAN NOT NULL DEFAULT 0',
        )
        _add_column_if_missing(
            connection,
            'notification_settings',
            'notify_on_job_interrupted',
            'notify_on_job_interrupted BOOLEAN NOT NULL DEFAULT 1',
        )
        _add_column_if_missing(
            connection,
            'notification_settings',
            'notify_on_low_disk_pause',
            'notify_on_low_disk_pause BOOLEAN NOT NULL DEFAULT 1',
        )
        _add_column_if_missing(
            connection,
            'notification_settings',
            'notify_on_recovery_ran',
            'notify_on_recovery_ran BOOLEAN NOT NULL DEFAULT 1',
        )
        _add_column_if_missing(
            connection,
            'notification_settings',
            'notify_on_manual_interaction',
            'notify_on_manual_interaction BOOLEAN NOT NULL DEFAULT 1',
        )
        # Default to enabled for existing installs so already-configured SMTP
        # notifications keep flowing after the toggle is introduced; new
        # installs create the column from the model default (disabled).
        _add_column_if_missing(
            connection,
            'notification_settings',
            'email_enabled',
            'email_enabled BOOLEAN NOT NULL DEFAULT 1',
        )
        _add_column_if_missing(
            connection,
            'notification_settings',
            'pushover_enabled',
            'pushover_enabled BOOLEAN NOT NULL DEFAULT 0',
        )
        _add_column_if_missing(
            connection,
            'notification_settings',
            'pushover_api_token',
            "pushover_api_token TEXT NOT NULL DEFAULT ''",
        )
        _add_column_if_missing(
            connection,
            'notification_settings',
            'pushover_user_key',
            "pushover_user_key TEXT NOT NULL DEFAULT ''",
        )

        _add_column_if_missing(connection, 'jobs', 'library_id', 'library_id INTEGER')
        _add_column_if_missing(connection, 'jobs', 'profile_snapshot_json', 'profile_snapshot_json TEXT')
        _add_column_if_missing(connection, 'jobs', 'encoder_used', 'encoder_used VARCHAR(64)')
        _add_column_if_missing(connection, 'jobs', 'codec_used', 'codec_used VARCHAR(32)')
        _add_column_if_missing(connection, 'jobs', 'hwaccel_used', 'hwaccel_used BOOLEAN')
        _add_column_if_missing(connection, 'jobs', 'used_fallback', 'used_fallback BOOLEAN')
        _add_column_if_missing(connection, 'jobs', 'fallback_reason', 'fallback_reason TEXT')
        _add_column_if_missing(connection, 'jobs', 'error_message', 'error_message TEXT')
        _add_column_if_missing(connection, 'jobs', 'source_resolution', 'source_resolution INTEGER')
        _add_column_if_missing(connection, 'jobs', 'source_width', 'source_width INTEGER')
        _add_column_if_missing(connection, 'jobs', 'source_is_hdr', 'source_is_hdr BOOLEAN')
        _add_column_if_missing(connection, 'jobs', 'resume_position_seconds', 'resume_position_seconds REAL')
        _add_column_if_missing(connection, 'jobs', 'encode_started_at', 'encode_started_at DATETIME')
        _add_column_if_missing(connection, 'jobs', 'last_encode_activity_at', 'last_encode_activity_at DATETIME')
        _add_column_if_missing(connection, 'jobs', 'encode_duration_seconds', 'encode_duration_seconds INTEGER')

        _add_column_if_missing(connection, 'library_profiles', 'minimum_source_resolution', 'minimum_source_resolution INTEGER NOT NULL DEFAULT 2160')
        _add_column_if_missing(connection, 'library_profiles', 'schedule_policy', "schedule_policy VARCHAR(14) NOT NULL DEFAULT 'finish_current'")
        _add_column_if_missing(connection, 'library_profiles', 'schedule_enabled', 'schedule_enabled BOOLEAN NOT NULL DEFAULT 1')

        _add_column_if_missing(
            connection,
            'library_profiles',
            'output_conflict_policy',
            "output_conflict_policy VARCHAR(9) NOT NULL DEFAULT 'skip'",
        )
        # Existing profiles keep their original naming on upgrade; new
        # profiles get the model default ('clean').
        _add_column_if_missing(
            connection,
            'library_profiles',
            'output_naming',
            "output_naming VARCHAR(16) NOT NULL DEFAULT 'source'",
        )
        # Empty keeps the file's default audio track, as before the setting existed.
        _add_column_if_missing(
            connection,
            'library_profiles',
            'audio_language',
            "audio_language VARCHAR(8) NOT NULL DEFAULT ''",
        )
        _add_column_if_missing(
            connection,
            'library_profiles',
            'known_output_suffixes',
            "known_output_suffixes TEXT NOT NULL DEFAULT '[]'",
        )
        _add_column_if_missing(
            connection,
            'library_profiles',
            'preferred_video_encoder',
            "preferred_video_encoder VARCHAR(32) NOT NULL DEFAULT 'auto'",
        )
        _add_column_if_missing(
            connection,
            'library_profiles',
            'tone_map_hdr',
            'tone_map_hdr BOOLEAN NOT NULL DEFAULT 0',
        )

        # plex_settings: remove legacy library_ids NOT NULL column if present.
        # SQLite doesn't support DROP COLUMN reliably across versions, so we
        # recreate the table without it.
        if 'library_ids' in _table_columns(connection, 'plex_settings'):
            connection.execute(text(
                'CREATE TABLE plex_settings_v2 ('
                '  id INTEGER NOT NULL PRIMARY KEY,'
                '  enabled BOOLEAN NOT NULL DEFAULT 0,'
                "  host VARCHAR(255) NOT NULL DEFAULT 'http://localhost',"
                '  port INTEGER NOT NULL DEFAULT 32400,'
                "  token TEXT NOT NULL DEFAULT ''"
                ')'
            ))
            connection.execute(text(
                'INSERT INTO plex_settings_v2 (id, enabled, host, port, token)'
                ' SELECT id, enabled, host, port, token FROM plex_settings'
            ))
            connection.execute(text('DROP TABLE plex_settings'))
            connection.execute(text('ALTER TABLE plex_settings_v2 RENAME TO plex_settings'))

        _add_column_if_missing(
            connection,
            'library_profiles',
            'plex_library_id',
            'plex_library_id VARCHAR(16)',
        )

        _add_column_if_missing(
            connection,
            'library_profiles',
            'download_enabled',
            'download_enabled BOOLEAN NOT NULL DEFAULT 0',
        )
        _add_column_if_missing(
            connection,
            'library_profiles',
            'download_timeout_minutes',
            'download_timeout_minutes INTEGER NOT NULL DEFAULT 60',
        )
        _add_column_if_missing(
            connection,
            'library_profiles',
            'download_codec',
            'download_codec VARCHAR(4)',
        )
        _add_column_if_missing(
            connection,
            'library_profiles',
            'download_fallback_codec',
            'download_fallback_codec VARCHAR(4)',
        )
        _add_column_if_missing(
            connection,
            'library_profiles',
            'download_quality_profile',
            "download_quality_profile VARCHAR(16) NOT NULL DEFAULT 'any'",
        )
        _add_column_if_missing(
            connection,
            'settings',
            'duplicate_cleanup_enabled',
            'duplicate_cleanup_enabled BOOLEAN NOT NULL DEFAULT 0',
        )
        _add_column_if_missing(
            connection,
            'settings',
            'duplicate_cleanup_interval_hours',
            'duplicate_cleanup_interval_hours INTEGER NOT NULL DEFAULT 24',
        )
        _add_column_if_missing(
            connection,
            'download_jobs',
            'client_type',
            'client_type VARCHAR(16)',
        )
        _add_column_if_missing(
            connection,
            'download_jobs',
            'release_name',
            'release_name TEXT',
        )
        _add_column_if_missing(
            connection,
            'download_jobs',
            'indexer_id',
            'indexer_id INTEGER',
        )
        _add_column_if_missing(
            connection,
            'download_jobs',
            'indexer_name',
            'indexer_name VARCHAR(255)',
        )
        _add_column_if_missing(
            connection,
            'download_jobs',
            'selected_release_key',
            'selected_release_key TEXT',
        )
        _add_column_if_missing(
            connection,
            'download_jobs',
            'review_data',
            'review_data TEXT',
        )
        _add_column_if_missing(
            connection,
            'download_jobs',
            'failed_release_keys',
            'failed_release_keys TEXT',
        )
        _add_column_if_missing(
            connection,
            'download_jobs',
            'retry_count',
            'retry_count INTEGER NOT NULL DEFAULT 0',
        )
        _add_column_if_missing(
            connection,
            'download_jobs',
            'max_retries',
            'max_retries INTEGER NOT NULL DEFAULT 5',
        )
        _add_column_if_missing(
            connection,
            'download_jobs',
            'download_started_at',
            'download_started_at DATETIME',
        )
        _add_column_if_missing(
            connection,
            'download_jobs',
            'eta_seconds',
            'eta_seconds INTEGER',
        )
        _add_column_if_missing(
            connection,
            'download_jobs',
            'download_speed_bps',
            'download_speed_bps INTEGER',
        )
        _add_column_if_missing(
            connection,
            'download_jobs',
            'progress_observed',
            'progress_observed BOOLEAN NOT NULL DEFAULT 0',
        )
        _add_column_if_missing(
            connection,
            'download_jobs',
            'pending_submission',
            'pending_submission TEXT',
        )
        _add_column_if_missing(
            connection,
            'download_jobs',
            'manual_search',
            'manual_search BOOLEAN NOT NULL DEFAULT 0',
        )
        _hash_stored_release_guids(connection)

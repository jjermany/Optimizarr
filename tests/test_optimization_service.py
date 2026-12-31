from pathlib import Path
from threading import Event
from unittest.mock import MagicMock

import subprocess

import pytest

from app.services import optimization_service

_REAL_ENCODED_OUTPUT_DURATION_OK = optimization_service._encoded_output_duration_ok


@pytest.fixture(autouse=True)
def _skip_output_duration_probe(monkeypatch):
    """Most tests fake ffmpeg and never write a real output to probe."""
    monkeypatch.setattr(optimization_service, '_encoded_output_duration_ok', lambda *_a, **_k: (True, None))


class DummySettings:
    bitrate_mbps = 8
    workspace_root = '/tmp/optimizarr-test-workspaces'


Path(DummySettings.workspace_root).mkdir(parents=True, exist_ok=True)


class DummyPopen:
    def __init__(self, lines, returncode=0):
        self.stdout = iter(lines)
        self.returncode = returncode

    def wait(self):
        return self.returncode

    def poll(self):
        return self.returncode

    def terminate(self):
        pass


def test_optimize_video_skips_when_output_exists(tmp_path):
    input_path = tmp_path / 'movie.mkv'
    input_path.write_text('placeholder')
    (tmp_path / 'movie-1080p.mkv').write_text('already optimized')

    metrics = optimization_service.optimize_video(str(input_path), DummySettings())

    assert metrics.status == 'skipped'
    assert metrics.skipped_reason == 'output_exists'


def test_optimize_video_never_overwrites_source_path(monkeypatch, tmp_path):
    input_path = tmp_path / 'movie.mkv'
    input_path.write_text('source')

    class UnsafeSettings:
        bitrate_mbps = 8
        workspace_root = DummySettings.workspace_root
        profile_snapshot_json = (
            '{"output_suffix":"-1080p","container":"mkv","output_conflict_policy":"overwrite",'
            '"target_resolution":1080,"minimum_source_resolution":1080}'
        )

    monkeypatch.setattr(
        optimization_service,
        '_output_paths',
        lambda input_path, _profile, workspace_path: (Path(input_path), workspace_path / 'output.partial.mkv'),
    )
    metrics = optimization_service.optimize_video(str(input_path), UnsafeSettings())

    assert metrics.status == 'skipped'
    assert metrics.skipped_reason == 'output_matches_source'
    assert input_path.read_text() == 'source'


def test_optimize_video_skips_low_height(monkeypatch, tmp_path):
    input_path = tmp_path / 'movie.mkv'
    input_path.write_text('placeholder')

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 1080)

    metrics = optimization_service.optimize_video(str(input_path), DummySettings())

    assert metrics.status == 'skipped'
    assert metrics.skipped_reason == 'source_height_below_target'


def test_optimize_video_tonemap_hdr_runs_when_at_target(monkeypatch, tmp_path):
    input_path = tmp_path / 'movie.mkv'
    input_path.write_text('placeholder')

    class HDROnlySettings:
        bitrate_mbps = 8
        workspace_root = DummySettings.workspace_root
        profile_snapshot_json = (
            '{"target_resolution":1080,"minimum_source_resolution":1080,'
            '"hdr_only":true,"tone_map_hdr":true,"container":"mkv","codec":"h264"}'
        )

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 1080)
    monkeypatch.setattr(optimization_service, '_probe_duration_seconds', lambda _: 100.0)
    monkeypatch.setattr(optimization_service, '_encoder_available', lambda _: False)
    monkeypatch.setattr(optimization_service, 'is_hdr_video', lambda _: True)
    monkeypatch.setattr(
        optimization_service,
        '_run_ffmpeg',
        lambda *_args, **_kwargs: (0, 100.0, 30.0, False, []),
    )
    monkeypatch.setattr(optimization_service, '_commit_output_file', lambda *args, **kwargs: True)

    metrics = optimization_service.optimize_video(str(input_path), HDROnlySettings())

    assert metrics.status == 'complete'


def test_optimize_video_runs_and_reports_progress(monkeypatch, tmp_path):
    input_path = tmp_path / 'movie.mkv'
    input_path.write_text('placeholder')

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 1440)
    monkeypatch.setattr(optimization_service, '_probe_duration_seconds', lambda _: 100.0)
    monkeypatch.setattr(optimization_service, '_encoder_available', lambda _: False)
    monkeypatch.setattr(optimization_service, 'is_hdr_video', lambda _: False)
    monkeypatch.setattr(optimization_service, '_probe_audio_streams', lambda _: [])
    monkeypatch.setattr(optimization_service, '_probe_subtitle_codecs', lambda _: [])

    def fake_popen(*args, **kwargs):
        return DummyPopen(
            [
                'fps=59.9\n',
                'out_time_ms=50000000\n',
                'progress=continue\n',
                'out_time_ms=100000000\n',
                'progress=end\n',
            ],
            returncode=0,
        )

    monkeypatch.setattr(optimization_service.subprocess, 'Popen', fake_popen)
    monkeypatch.setattr(optimization_service, '_commit_output_file', lambda *args, **kwargs: True)

    updates = []
    metrics = optimization_service.optimize_video(
        str(input_path),
        DummySettings(),
        progress_callback=lambda payload: updates.append(payload),
    )

    assert metrics.status == 'complete'
    assert metrics.output_path.endswith('-1080p.mkv')
    assert metrics.fps == 59.9
    assert metrics.processed_seconds == 100.0
    assert updates
    assert any(update['progress_percent'] == 50 for update in updates)
    assert updates[-1]['progress_percent'] == 100


def test_optimize_video_failed_progress_uses_percent_not_seconds(monkeypatch, tmp_path):
    input_path = tmp_path / 'movie.mkv'
    input_path.write_text('placeholder')
    workspace_root = tmp_path / 'workspaces'
    workspace_root.mkdir()

    class LocalSettings:
        bitrate_mbps = 8
        workspace_root = ''
    LocalSettings.workspace_root = str(workspace_root)

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 1440)
    monkeypatch.setattr(optimization_service, '_probe_duration_seconds', lambda _: 200.0)
    monkeypatch.setattr(optimization_service, 'is_hdr_video', lambda _: False)
    monkeypatch.setattr(
        optimization_service,
        '_select_encoder',
        lambda _profile: optimization_service.EncoderSelection(codec='h264', encoder='libx264', use_qsv=False),
    )
    monkeypatch.setattr(
        optimization_service,
        '_run_ffmpeg',
        lambda *_args, **_kwargs: (1, 180.0, 30.0, False, ['error: failed']),
    )

    updates = []
    metrics = optimization_service.optimize_video(
        str(input_path),
        LocalSettings(),
        progress_callback=lambda payload: updates.append(payload),
    )

    assert metrics.status == 'failed'
    assert updates
    # 180s processed out of 200s total should report 90% (not clamped second count).
    assert updates[-1]['progress_percent'] == 90


def test_recover_resume_position_merges_partial_and_resume_segments(monkeypatch, tmp_path):
    workspace = tmp_path / 'workspaces' / '42'
    workspace.mkdir(parents=True, exist_ok=True)
    partial = workspace / 'output.partial.mkv'
    resume = workspace / 'output.resume.mkv'
    partial.write_text('partial')
    resume.write_text('resume')
    (workspace / 'encode_state.json').write_text('{"resume_start": 100.0}')
    merged = []

    def fake_concat(workspace_path, partial_path, resume_path, combined_path, job_id):
        assert workspace_path == workspace
        assert partial_path == partial
        assert resume_path == resume
        assert job_id == 42
        combined_path.write_text('merged')
        (workspace / 'concat_list.txt').write_text('temporary')
        merged.append(True)
        return True

    monkeypatch.setattr(optimization_service, '_concat_partial_and_resume', fake_concat)
    monkeypatch.setattr(optimization_service, '_finalise_segment', lambda path: 100.0)
    monkeypatch.setattr(optimization_service, '_probe_encoded_end', lambda path: 155.5 if merged else 100.0)

    recovered = optimization_service.recover_resume_position(workspace, job_id=42)

    assert recovered == 155.5
    assert partial.exists()
    assert not resume.exists()
    assert not (workspace / 'output.partial.recovered.mkv').exists()
    assert not (workspace / 'concat_list.txt').exists()


def test_run_ffmpeg_tracks_absolute_active_position_for_resumed_encode(monkeypatch):
    def fake_popen(*args, **kwargs):
        return DummyPopen(
            [
                'out_time_ms=10000000\n',
                'progress=end\n',
            ],
            returncode=0,
        )

    monkeypatch.setattr(optimization_service.subprocess, 'Popen', fake_popen)

    observed_positions = []

    def on_progress(_payload):
        observed_positions.append(optimization_service.get_active_position(9))

    return_code, processed_seconds, _fps, was_cancelled, _lines = optimization_service._run_ffmpeg(
        9,
        ['ffmpeg', '-version'],
        100.0,
        on_progress,
        None,
        active_position_offset=120.0,
    )

    assert return_code == 0
    assert processed_seconds == 10.0
    assert was_cancelled is False
    assert observed_positions
    assert observed_positions[-1] == 130.0
    assert optimization_service.get_active_position(9) is None


def test_is_hdr_video_detects_hdr_transfer(monkeypatch):
    monkeypatch.setattr(optimization_service, '_run_ffprobe_stream_json', lambda _: None)

    def fake_probe(_input, entry):
        if entry == 'stream=color_transfer':
            return 'smpte2084'
        if entry == 'stream=color_primaries':
            return 'bt709'
        return None

    monkeypatch.setattr(optimization_service, '_run_ffprobe_value', fake_probe)

    assert optimization_service.is_hdr_video('/media/movie.mkv') is True


def test_is_hdr_video_detects_sdr(monkeypatch):
    monkeypatch.setattr(optimization_service, '_run_ffprobe_stream_json', lambda _: None)

    def fake_probe(_input, entry):
        if entry == 'stream=color_transfer':
            return 'bt709'
        if entry == 'stream=color_primaries':
            return 'bt709'
        return None

    monkeypatch.setattr(optimization_service, '_run_ffprobe_value', fake_probe)

    assert optimization_service.is_hdr_video('/media/movie.mkv') is False


def test_is_hdr_video_detects_side_data_metadata(monkeypatch):
    monkeypatch.setattr(
        optimization_service,
        '_run_ffprobe_stream_json',
        lambda _: {
            'streams': [
                {
                    'color_transfer': 'bt709',
                    'color_primaries': 'bt709',
                    'color_space': 'bt709',
                    'side_data_list': [{'side_data_type': 'Mastering display metadata'}],
                },
            ],
        },
    )

    assert optimization_service.is_hdr_video('/media/movie.mkv') is True


def test_is_hdr_video_detects_dolby_vision_side_data(monkeypatch):
    monkeypatch.setattr(
        optimization_service,
        '_run_ffprobe_stream_json',
        lambda _: {
            'streams': [
                {
                    'color_transfer': 'bt709',
                    'color_primaries': 'bt709',
                    'color_space': 'bt709',
                    'side_data_list': [{'side_data_type': 'DOVI configuration record'}],
                },
            ],
        },
    )

    assert optimization_service.is_hdr_video('/media/movie.mkv') is True


def test_is_hdr_video_detects_bt2020_10bit(monkeypatch):
    monkeypatch.setattr(
        optimization_service,
        '_run_ffprobe_stream_json',
        lambda _: {
            'streams': [
                {
                    'color_transfer': 'bt709',
                    'color_primaries': 'bt2020',
                    'color_space': 'bt2020nc',
                    'bits_per_raw_sample': '10',
                    'side_data_list': [],
                },
            ],
        },
    )

    assert optimization_service.is_hdr_video('/media/movie.mkv') is True


def test_build_encoder_command_software_hevc_vbr_crf(monkeypatch):
    profile = {
        'codec': 'hevc',
        'bitrate_mode': 'vbr_crf',
        'speed_preset': 'slow',
        'audio_mode': 'aac',
        'container': 'mp4',
        'target_resolution': 1080,
        'bitrate_mbps': 8,
        'crf': 19,
    }

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 1080)
    monkeypatch.setattr(optimization_service, '_encoder_available', lambda _: False)

    command = optimization_service.build_encoder_command('/media/in.mkv', '/media/out.mp4', profile)

    assert command[:5] == ['ffmpeg', '-nostdin', '-y', '-i', '/media/in.mkv']
    assert 'scale=' not in ' '.join(command)
    assert '-c:v' in command and 'libx265' in command
    assert '-preset' in command and 'slow' in command
    assert '-crf' in command and '19' in command
    assert '-c:a' in command and 'aac' in command
    assert '-b:a' in command and '192k' in command


def test_build_encoder_command_av1_uses_svt_when_qsv_unavailable(monkeypatch):
    profile = {
        'codec': 'av1',
        'bitrate_mode': 'vbr_crf',
        'speed_preset': 'medium',
        'audio_mode': 'eac3',
        'container': 'mkv',
        'target_resolution': 720,
        'bitrate_mbps': 5,
        'crf': 30,
    }

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 1080)

    def fake_encoder_available(name: str) -> bool:
        return name == 'libsvtav1'

    monkeypatch.setattr(optimization_service, '_encoder_available', fake_encoder_available)

    command = optimization_service.build_encoder_command('/media/in.mkv', '/media/out.mkv', profile)

    assert '-vf' in command and 'scale=-2:720' in command
    assert '-c:v' in command and 'libsvtav1' in command
    assert '-preset' in command and '6' in command
    assert '-crf' in command and '30' in command
    assert '-c:a' in command and 'eac3' in command
    assert '-b:a' in command and '768k' in command


def test_build_encoder_command_wide_source_uses_1080p_bounding_box(monkeypatch):
    profile = {
        'codec': 'h264',
        'bitrate_mode': 'cbr',
        'speed_preset': 'medium',
        'audio_mode': 'copy',
        'container': 'mkv',
        'target_resolution': 1080,
        'bitrate_mbps': 8,
        'crf': 23,
    }

    monkeypatch.setattr(optimization_service, '_probe_width', lambda _: 3840)
    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 1608)
    monkeypatch.setattr(optimization_service, '_encoder_available', lambda _: False)

    command = optimization_service.build_encoder_command('/media/in.mkv', '/media/out.mkv', profile)

    assert '-vf' in command and 'scale=1920:-2' in command


def test_build_encoder_command_sixteen_by_nine_source_keeps_target_height(monkeypatch):
    profile = {
        'codec': 'h264',
        'bitrate_mode': 'cbr',
        'speed_preset': 'medium',
        'audio_mode': 'copy',
        'container': 'mkv',
        'target_resolution': 1080,
        'bitrate_mbps': 8,
        'crf': 23,
    }

    monkeypatch.setattr(optimization_service, '_probe_width', lambda _: 3840)
    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 2160)
    monkeypatch.setattr(optimization_service, '_encoder_available', lambda _: False)

    command = optimization_service.build_encoder_command('/media/in.mkv', '/media/out.mkv', profile)

    assert '-vf' in command and 'scale=-2:1080' in command


_HDR_TONEMAP_PREFIX = (
    'zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,'
    'tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p'
)


def test_build_encoder_command_hdr_software_applies_tonemap(monkeypatch):
    profile = {
        'codec': 'h264',
        'bitrate_mode': 'cbr',
        'speed_preset': 'medium',
        'audio_mode': 'copy',
        'container': 'mkv',
        'target_resolution': 1080,
        'bitrate_mbps': 8,
        'crf': 23,
        'source_is_hdr': True,
        'tone_map_hdr': True,
    }

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 1080)
    monkeypatch.setattr(optimization_service, '_encoder_available', lambda _: False)

    command = optimization_service.build_encoder_command('/media/in.mkv', '/media/out.mkv', profile)

    assert '-vf' in command
    vf = command[command.index('-vf') + 1]
    assert vf.startswith(_HDR_TONEMAP_PREFIX)
    assert 'scale=-2:' not in vf  # no scaling needed at same resolution


def test_build_encoder_command_hdr_software_applies_tonemap_and_scale(monkeypatch):
    profile = {
        'codec': 'h264',
        'bitrate_mode': 'cbr',
        'speed_preset': 'medium',
        'audio_mode': 'copy',
        'container': 'mkv',
        'target_resolution': 1080,
        'bitrate_mbps': 8,
        'crf': 23,
        'source_is_hdr': True,
        'tone_map_hdr': True,
    }

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 2160)
    monkeypatch.setattr(optimization_service, '_encoder_available', lambda _: False)

    command = optimization_service.build_encoder_command('/media/in.mkv', '/media/out.mkv', profile)

    assert '-vf' in command
    vf = command[command.index('-vf') + 1]
    assert vf.startswith(_HDR_TONEMAP_PREFIX)
    assert vf.endswith(',scale=-2:1080')


def test_build_encoder_command_vaapi_sets_compression_level(monkeypatch):
    """VAAPI encodes include -compression_level mapped from speed_preset."""
    base_profile = {
        'codec': 'hevc',
        'bitrate_mode': 'cbr',
        'audio_mode': 'copy',
        'container': 'mkv',
        'target_resolution': 1080,
        'bitrate_mbps': 8,
        'crf': 23,
    }

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 1080)
    monkeypatch.setattr(optimization_service, '_encoder_available', lambda name: name == 'hevc_vaapi')

    for speed_preset, expected_level in (('fast', '0'), ('medium', '2'), ('slow', '4')):
        profile = {**base_profile, 'speed_preset': speed_preset}
        command = optimization_service.build_encoder_command('/media/in.mkv', '/media/out.mkv', profile)
        assert '-compression_level' in command, f'missing -compression_level for preset={speed_preset}'
        assert command[command.index('-compression_level') + 1] == expected_level, (
            f'expected compression_level={expected_level} for preset={speed_preset}'
        )


def test_build_encoder_command_hdr_vaapi_applies_tonemap(monkeypatch):
    """Plain HDR10 uses VAAPI hw-decode + tonemap_vaapi (Intel VEBOX) — reliable for static metadata."""
    profile = {
        'codec': 'h264',
        'bitrate_mode': 'cbr',
        'speed_preset': 'medium',
        'audio_mode': 'copy',
        'container': 'mkv',
        'target_resolution': 1080,
        'bitrate_mbps': 8,
        'crf': 23,
        'source_is_hdr': True,
        'source_hdr_format': 'hdr10',
        'tone_map_hdr': True,
    }

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 2160)
    monkeypatch.setattr(optimization_service, '_encoder_available', lambda name: name == 'h264_vaapi')

    command = optimization_service.build_encoder_command('/media/in.mkv', '/media/out.mkv', profile)

    # HDR10 path: VAAPI hw-decode → tonemap_vaapi (VEBOX) → VAAPI encode.
    assert '-hwaccel' in command
    assert 'vaapi' in command
    assert '-hwaccel_output_format' in command
    assert '-vf' in command
    vf = command[command.index('-vf') + 1]
    assert vf.startswith('tonemap_vaapi=')
    assert vf.endswith(',scale_vaapi=-2:1080')


def test_build_encoder_command_hdr_vaapi_dv_uses_cpu_tonemap_chain(monkeypatch):
    """Dolby Vision uses VAAPI hw-decode + CPU zscale tone mapping."""
    profile = {
        'codec': 'h264',
        'bitrate_mode': 'cbr',
        'speed_preset': 'medium',
        'audio_mode': 'copy',
        'container': 'mkv',
        'target_resolution': 1080,
        'bitrate_mbps': 8,
        'crf': 23,
        'source_is_hdr': True,
        'source_hdr_format': 'dolby_vision',
        'tone_map_hdr': True,
    }

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 2160)
    monkeypatch.setattr(optimization_service, '_encoder_available', lambda name: name == 'h264_vaapi')
    command = optimization_service.build_encoder_command('/media/in.mkv', '/media/out.mkv', profile)

    # HW decode must still be active (iGPU decoder is faster than software for 4K).
    assert '-hwaccel' in command
    assert '-hwaccel_output_format' in command
    assert '-vf' in command
    vf = command[command.index('-vf') + 1]
    # Filter chain: hwdownload to CPU → zscale CPU tonemap → hwupload → VAAPI encode.
    assert 'hwdownload,format=p010le' in vf
    assert 'zscale=t=linear' in vf
    assert 'tonemap_vaapi' not in vf
    assert 'libplacebo' not in vf
    assert vf.endswith(',scale_vaapi=-2:1080')


def test_build_encoder_command_hdr_vaapi_dv_falls_back_to_zscale_without_libplacebo(monkeypatch):
    """Dolby Vision falls back to CPU zscale chain when libplacebo is unavailable."""
    profile = {
        'codec': 'h264',
        'bitrate_mode': 'cbr',
        'speed_preset': 'medium',
        'audio_mode': 'copy',
        'container': 'mkv',
        'target_resolution': 1080,
        'bitrate_mbps': 8,
        'crf': 23,
        'source_is_hdr': True,
        'source_hdr_format': 'dolby_vision',
        'tone_map_hdr': True,
    }

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 2160)
    monkeypatch.setattr(optimization_service, '_encoder_available', lambda name: name == 'h264_vaapi')
    monkeypatch.setattr(optimization_service, '_libplacebo_available', lambda: False)

    command = optimization_service.build_encoder_command('/media/in.mkv', '/media/out.mkv', profile)

    # HW decode must still be active (iGPU decoder is faster than software for 4K).
    assert '-hwaccel' in command
    assert '-hwaccel_output_format' in command
    assert '-vf' in command
    vf = command[command.index('-vf') + 1]
    # Filter chain: hwdownload to CPU → zscale CPU tonemap → hwupload → VAAPI encode.
    assert vf.startswith('hwdownload,format=p010le,')
    assert 'zscale=t=linear' in vf
    assert 'tonemap=hable' in vf
    assert 'libplacebo' not in vf
    assert 'tonemap_vaapi' not in vf
    assert vf.endswith(',scale_vaapi=-2:1080')


def test_build_encoder_command_hdr_vaapi_hdr10plus_uses_cpu_tonemap_chain(monkeypatch):
    """HDR10+ uses VAAPI hw-decode + CPU zscale tone mapping."""
    profile = {
        'codec': 'h264',
        'bitrate_mode': 'cbr',
        'speed_preset': 'medium',
        'audio_mode': 'copy',
        'container': 'mkv',
        'target_resolution': 1080,
        'bitrate_mbps': 8,
        'crf': 23,
        'source_is_hdr': True,
        'source_hdr_format': 'hdr10plus',
        'tone_map_hdr': True,
    }

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 2160)
    monkeypatch.setattr(optimization_service, '_encoder_available', lambda name: name == 'h264_vaapi')
    command = optimization_service.build_encoder_command('/media/in.mkv', '/media/out.mkv', profile)

    assert '-hwaccel' in command
    assert '-hwaccel_output_format' in command
    assert '-vf' in command
    vf = command[command.index('-vf') + 1]
    assert 'hwdownload,format=p010le' in vf
    assert 'zscale=t=linear' in vf
    assert 'tonemap_vaapi' not in vf
    assert 'libplacebo' not in vf
    assert vf.endswith(',scale_vaapi=-2:1080')


def test_build_encoder_command_hdr_vaapi_hdr10plus_falls_back_to_zscale_without_libplacebo(monkeypatch):
    """HDR10+ falls back to CPU zscale chain when libplacebo is unavailable."""
    profile = {
        'codec': 'h264',
        'bitrate_mode': 'cbr',
        'speed_preset': 'medium',
        'audio_mode': 'copy',
        'container': 'mkv',
        'target_resolution': 1080,
        'bitrate_mbps': 8,
        'crf': 23,
        'source_is_hdr': True,
        'source_hdr_format': 'hdr10plus',
        'tone_map_hdr': True,
    }

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 2160)
    monkeypatch.setattr(optimization_service, '_encoder_available', lambda name: name == 'h264_vaapi')
    monkeypatch.setattr(optimization_service, '_libplacebo_available', lambda: False)

    command = optimization_service.build_encoder_command('/media/in.mkv', '/media/out.mkv', profile)

    assert '-hwaccel' in command
    assert '-hwaccel_output_format' in command
    assert '-vf' in command
    vf = command[command.index('-vf') + 1]
    assert vf.startswith('hwdownload,format=p010le,')
    assert 'zscale=t=linear' in vf
    assert 'tonemap=hable' in vf
    assert 'libplacebo' not in vf
    assert 'tonemap_vaapi' not in vf
    assert vf.endswith(',scale_vaapi=-2:1080')


def test_build_encoder_command_hdr_qsv_applies_tonemap(monkeypatch):
    profile = {
        'codec': 'h264',
        'bitrate_mode': 'cbr',
        'speed_preset': 'medium',
        'audio_mode': 'copy',
        'container': 'mkv',
        'target_resolution': 1080,
        'bitrate_mbps': 8,
        'crf': 23,
        'source_is_hdr': True,
        'tone_map_hdr': True,
    }

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 2160)
    monkeypatch.setattr(optimization_service, '_encoder_available', lambda name: name == 'h264_qsv')

    command = optimization_service.build_encoder_command('/media/in.mkv', '/media/out.mkv', profile)

    # QSV+HDR uses software decode via the VAAPI→QSV bridge.
    # The VAAPI device is initialised for QSV device enumeration; actual decoding
    # happens on the CPU so tonemap_vaapi (VEBOX) is never involved here.
    assert '-init_hw_device' in command
    hw_device_values = [
        command[i + 1] for i, v in enumerate(command) if v == '-init_hw_device'
    ]
    assert any(v.startswith('vaapi=va:') for v in hw_device_values)
    assert any(v.startswith('qsv=qs@') for v in hw_device_values)
    assert '-filter_hw_device' in command

    # Filter chain: hwupload → vpp_qsv=tonemap=1 (Intel VPP handles DV/HDR10+) → scale.
    assert '-vf' in command
    vf = command[command.index('-vf') + 1]
    assert vf.startswith('hwupload=extra_hw_frames=64,vpp_qsv=tonemap=1')
    assert 'scale_qsv=-1:1080' in vf


def test_build_encoder_command_maps_default_flagged_audio_track(monkeypatch):
    profile = {
        'codec': 'h264',
        'bitrate_mode': 'cbr',
        'speed_preset': 'medium',
        'audio_mode': 'copy',
        'container': 'mkv',
        'target_resolution': 1080,
        'bitrate_mbps': 8,
        'crf': 23,
    }

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 1080)
    monkeypatch.setattr(optimization_service, '_encoder_available', lambda _: False)
    monkeypatch.setattr(
        optimization_service,
        '_probe_audio_streams',
        lambda _: [
            {'index': 1, 'disposition': {'default': 0}, 'tags': {'language': 'spa'}},
            {'index': 2, 'disposition': {'default': 1}, 'tags': {'language': 'eng'}},
        ],
    )
    monkeypatch.setattr(optimization_service, '_probe_subtitle_codecs', lambda _: [])

    command = optimization_service.build_encoder_command('/media/in.mkv', '/media/out.mkv', profile)

    assert '-map' in command
    assert '0:v:0' in command
    assert '0:a:1?' in command


def test_build_encoder_command_maps_first_audio_track_without_default_flag(monkeypatch):
    profile = {
        'codec': 'h264',
        'bitrate_mode': 'cbr',
        'speed_preset': 'medium',
        'audio_mode': 'copy',
        'container': 'mkv',
        'target_resolution': 1080,
        'bitrate_mbps': 8,
        'crf': 23,
    }

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 1080)
    monkeypatch.setattr(optimization_service, '_encoder_available', lambda _: False)
    monkeypatch.setattr(
        optimization_service,
        '_probe_audio_streams',
        lambda _: [
            {'index': 1, 'disposition': {'default': 0}, 'tags': {'language': 'eng'}},
            {'index': 2, 'disposition': {'default': 0}, 'tags': {'language': 'spa'}},
        ],
    )
    monkeypatch.setattr(optimization_service, '_probe_subtitle_codecs', lambda _: [])

    command = optimization_service.build_encoder_command('/media/in.mkv', '/media/out.mkv', profile)

    assert '0:a:0?' in command


def test_build_encoder_command_mkv_copies_and_converts_subtitles(monkeypatch):
    profile = {
        'codec': 'h264',
        'bitrate_mode': 'cbr',
        'speed_preset': 'medium',
        'audio_mode': 'copy',
        'container': 'mkv',
        'target_resolution': 1080,
        'bitrate_mbps': 8,
        'crf': 23,
    }

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 1080)
    monkeypatch.setattr(optimization_service, '_encoder_available', lambda _: False)
    monkeypatch.setattr(optimization_service, '_probe_audio_streams', lambda _: [])
    monkeypatch.setattr(
        optimization_service,
        '_probe_subtitle_codecs',
        lambda _: ['subrip', 'mov_text', 'unknown_codec', 'hdmv_pgs_subtitle'],
    )

    command = optimization_service.build_encoder_command('/media/in.mp4', '/media/out.mkv', profile)

    joined = ' '.join(command)
    assert '-map 0:s:0 -c:s:0 copy' in joined
    assert '-map 0:s:1 -c:s:1 srt' in joined
    # The unsupported codec is dropped; PGS keeps sequential output ordinal 2.
    assert '-map 0:s:2' not in joined
    assert '-map 0:s:3 -c:s:2 copy' in joined
    assert '-map 0:t?' in joined


def test_build_encoder_command_mp4_output_skips_subtitle_mapping(monkeypatch):
    profile = {
        'codec': 'h264',
        'bitrate_mode': 'cbr',
        'speed_preset': 'medium',
        'audio_mode': 'copy',
        'container': 'mp4',
        'target_resolution': 1080,
        'bitrate_mbps': 8,
        'crf': 23,
    }

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 1080)
    monkeypatch.setattr(optimization_service, '_encoder_available', lambda _: False)
    monkeypatch.setattr(optimization_service, '_probe_audio_streams', lambda _: [])

    command = optimization_service.build_encoder_command('/media/in.mkv', '/media/out.mp4', profile)

    joined = ' '.join(command)
    assert '0:v:0' in command
    assert '0:a:0?' in command
    assert '0:s' not in joined
    assert '0:t?' not in joined


def test_refresh_encoder_cache_parses_ffmpeg_encoders(monkeypatch):
    class Result:
        returncode = 0
        stdout = ' V..... h264_qsv\n V..... libx264\n V..... libx265\n'

    monkeypatch.setattr(optimization_service.subprocess, 'run', lambda *args, **kwargs: Result())
    optimization_service._ENCODER_CACHE.clear()

    optimization_service.refresh_encoder_cache()

    assert optimization_service._encoder_available('h264_qsv') is True
    assert optimization_service._encoder_available('hevc_qsv') is False
    assert optimization_service._encoder_available('libx264') is True


def test_optimize_video_fails_when_av1_not_supported(monkeypatch, tmp_path):
    input_path = tmp_path / 'movie.mkv'
    input_path.write_text('placeholder')

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 1440)
    monkeypatch.setattr(optimization_service, '_probe_duration_seconds', lambda _: 30.0)
    monkeypatch.setattr(optimization_service, '_select_encoder', lambda profile: None)

    class AV1Settings:
        profile_snapshot_json = '{"codec":"av1","av1_fallback_codec":"hevc"}'
        workspace_root = '/tmp/optimizarr-test-workspaces'

    metrics = optimization_service.optimize_video(str(input_path), AV1Settings())

    assert metrics.status == 'failed'
    assert metrics.error_message == 'AV1 not supported on this host.'


def test_optimize_video_fails_when_h264_qsv_encode_fails(monkeypatch, tmp_path):
    input_path = tmp_path / 'movie.mkv'
    input_path.write_text('placeholder')

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 1440)
    monkeypatch.setattr(optimization_service, '_probe_duration_seconds', lambda _: 100.0)
    monkeypatch.setattr(
        optimization_service,
        '_select_encoder',
        lambda profile: optimization_service.EncoderSelection(codec='h264', encoder='h264_qsv', use_qsv=True),
    )
    calls = {'count': 0}

    def fake_run_ffmpeg(*args, **kwargs):
        calls['count'] += 1
        return 1, 1.0, None, False, ['qsv init failed']

    monkeypatch.setattr(optimization_service, '_run_ffmpeg', fake_run_ffmpeg)
    metrics = optimization_service.optimize_video(str(input_path), DummySettings())

    assert calls['count'] >= 1
    assert metrics.status == 'failed'
    assert metrics.error_message in {'qsv_encode_failed', 'optimization_failed'}
    if metrics.error_message == 'optimization_failed':
        assert metrics.used_fallback is True
    else:
        assert metrics.used_fallback is False


def test_qsv_to_vaapi_fallback_enables_hw_decode(monkeypatch, tmp_path):
    """When QSV fails and falls back to VAAPI, the VAAPI selection must use hw_decode=True.

    Before the fix, hw_decode was omitted from the fallback EncoderSelection, causing
    the VAAPI retry to use software decode (no -hwaccel) and skip the hardware-decode
    path entirely — defeating the GPU optimisations for HDR content.

    Note: Dolby Vision / HDR10+ triggers a proactive upfront QSV→VAAPI swap before
    any FFmpeg call (vpp_qsv is unreliable for those formats), so the runtime
    QSV-fail→VAAPI path is never reached for DV/HDR10+.  HDR10 is used here so
    the runtime QSV→VAAPI fallback is exercised correctly.
    """
    input_path = tmp_path / 'movie.mkv'
    input_path.write_text('placeholder')

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 2160)
    monkeypatch.setattr(optimization_service, '_probe_duration_seconds', lambda _: 60.0)
    monkeypatch.setattr(optimization_service, 'is_hdr_video', lambda _: True)
    monkeypatch.setattr(optimization_service, '_detect_hdr_format', lambda _: 'hdr10')
    monkeypatch.setattr(optimization_service, '_libplacebo_available', lambda: False)
    # Force QSV as the primary selection so the QSV→VAAPI fallback path is exercised.
    # (Without this, _select_encoder would pick VAAPI first since it is listed before QSV.)
    monkeypatch.setattr(
        optimization_service,
        '_select_encoder',
        lambda profile: optimization_service.EncoderSelection(
            codec='hevc', encoder='hevc_qsv', use_qsv=True, use_vaapi=False,
        ),
    )
    # hevc_vaapi must appear available so the QSV→VAAPI fallback is triggered.
    monkeypatch.setattr(
        optimization_service,
        '_encoder_available',
        lambda name: name in {'hevc_qsv', 'hevc_vaapi'},
    )

    commands_run = []

    def fake_run_ffmpeg(job_id, command, *args, **kwargs):
        commands_run.append(command)
        # QSV fails on first attempt; VAAPI succeeds.
        rc = 1 if len(commands_run) == 1 else 0
        return rc, 60.0, 24.0, False, ['MFX_ERR_DEVICE_FAILED'] if rc == 1 else []

    monkeypatch.setattr(optimization_service, '_run_ffmpeg', fake_run_ffmpeg)
    monkeypatch.setattr(optimization_service, '_commit_output_file', lambda *a, **kw: True)

    class HDRSettings:
        profile_snapshot_json = (
            '{"codec":"hevc","bitrate_mode":"cbr","speed_preset":"medium",'
            '"audio_mode":"copy","container":"mkv","target_resolution":1080,'
            '"bitrate_mbps":8,"crf":23,"tone_map_hdr":true,"hdr_only":true}'
        )
        workspace_root = str(tmp_path / 'workspaces')
        bitrate_mbps = 8

    metrics = optimization_service.optimize_video(str(input_path), HDRSettings())

    assert metrics.status == 'complete'
    assert metrics.used_fallback is True
    assert metrics.fallback_reason == 'qsv_failed_vaapi_fallback'
    assert len(commands_run) == 2

    # The VAAPI fallback command must use hardware decode (-hwaccel vaapi).
    # Prior to the fix, hw_decode was False in the fallback selection, so -hwaccel
    # was absent and the filter chain used slow software decode without hwdownload.
    second_cmd = commands_run[1]
    assert '-hwaccel' in second_cmd, 'VAAPI fallback must enable hardware decode'
    assert '-hwaccel_output_format' in second_cmd
    # HDR10 path: tonemap_vaapi (VEBOX) should be present in the hw-decode filter chain.
    second_vf = second_cmd[second_cmd.index('-vf') + 1]
    assert 'tonemap_vaapi' in second_vf, (
        f'Expected tonemap_vaapi in VAAPI hw-decode filter chain, got: {second_vf!r}'
    )



def test_select_encoder_honors_unavailable_explicit_preference(monkeypatch):
    monkeypatch.setattr(optimization_service, '_encoder_available', lambda name: False)

    selection = optimization_service._select_encoder({'codec': 'h264', 'preferred_video_encoder': 'h264_qsv'})

    assert selection is not None
    assert selection.encoder == 'h264_qsv'
    assert selection.use_qsv is True
    assert selection.is_explicit_preference is True


def test_optimize_video_fails_without_fallback_when_qsv_is_explicitly_selected(monkeypatch, tmp_path):
    input_path = tmp_path / 'movie.mkv'
    input_path.write_text('placeholder')

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 1440)
    monkeypatch.setattr(optimization_service, '_probe_duration_seconds', lambda _: 100.0)
    monkeypatch.setattr(
        optimization_service,
        '_select_encoder',
        lambda profile: optimization_service.EncoderSelection(
            codec='h264',
            encoder='h264_qsv',
            use_qsv=True,
            is_explicit_preference=True,
        ),
    )

    calls = {'count': 0}

    def fake_run_ffmpeg(*args, **kwargs):
        calls['count'] += 1
        return 1, 1.0, None, False, ['qsv init failed']

    monkeypatch.setattr(optimization_service, '_run_ffmpeg', fake_run_ffmpeg)

    metrics = optimization_service.optimize_video(str(input_path), DummySettings())

    assert calls['count'] == 1
    assert metrics.status == 'failed'
    assert metrics.used_fallback is False
    assert metrics.error_message == 'qsv_encode_failed'

def test_optimize_video_writes_partial_in_workspace(monkeypatch, tmp_path):
    media_dir = tmp_path / 'media'
    media_dir.mkdir()
    input_path = media_dir / 'movie.mkv'
    input_path.write_text('placeholder')

    workspace_root = tmp_path / 'workspaces'

    class LocalSettings(DummySettings):
        pass

    LocalSettings.workspace_root = str(workspace_root)

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 1440)
    monkeypatch.setattr(optimization_service, '_probe_duration_seconds', lambda _: 10.0)
    monkeypatch.setattr(optimization_service, '_encoder_available', lambda _: False)

    captured = {}

    def fake_run_ffmpeg(job_id, command, *args, **kwargs):
        captured['job_id'] = job_id
        captured['command'] = command
        return 0, 10.0, 24.0, False, []

    monkeypatch.setattr(optimization_service, '_run_ffmpeg', fake_run_ffmpeg)
    monkeypatch.setattr(optimization_service, '_commit_output_file', lambda *args, **kwargs: True)

    metrics = optimization_service.optimize_video(str(input_path), LocalSettings(), job_id=22)

    assert metrics.status == 'complete'
    assert captured['job_id'] == 22
    assert str(workspace_root / '22' / 'output.partial.mkv') in captured['command']
    assert not (media_dir / 'output.partial.mkv').exists()
    assert not (workspace_root / '22').exists()


def test_commit_output_file_cross_filesystem_path(monkeypatch, tmp_path):
    partial = tmp_path / 'workspace' / 'output.partial.mkv'
    partial.parent.mkdir(parents=True)
    partial.write_text('data')

    destination_dir = tmp_path / 'media'
    destination_dir.mkdir()
    final = destination_dir / 'movie-1080p.mkv'

    monkeypatch.setattr(optimization_service, '_is_same_filesystem', lambda *_args, **_kwargs: False)

    assert optimization_service._commit_output_file(partial, final, 5) is True
    assert final.exists()
    assert not partial.exists()
    assert all('partial' not in p.name and 'temp' not in p.name for p in destination_dir.iterdir())


def test_encoded_output_size_floor_rejects_implausibly_tiny_movie(tmp_path):
    output = tmp_path / 'tiny.mkv'
    output.write_bytes(b'x' * 1024)

    accepted, reason = optimization_service._encoded_output_passes_size_floor(
        output,
        7200,
        {'target_resolution': 1080},
    )

    assert accepted is False
    assert 'safety floor' in reason


def test_encoded_output_size_floor_does_not_judge_short_clips(tmp_path):
    output = tmp_path / 'clip.mkv'
    output.write_bytes(b'x')

    assert optimization_service._encoded_output_passes_size_floor(
        output,
        300,
        {'target_resolution': 1080},
    ) == (True, None)


def test_select_encoder_uses_preferred_when_available(monkeypatch):
    monkeypatch.setattr(optimization_service, '_encoder_available', lambda name: name in {'libx264', 'h264_qsv'})
    selection = optimization_service._select_encoder({'codec': 'h264', 'preferred_video_encoder': 'libx264'})
    assert selection is not None
    assert selection.encoder == 'libx264'
    assert selection.use_qsv is False


def test_select_encoder_honors_preferred_even_when_alternatives_available(monkeypatch):
    monkeypatch.setattr(optimization_service, '_encoder_available', lambda name: name == 'h264_qsv')
    selection = optimization_service._select_encoder({'codec': 'h264', 'preferred_video_encoder': 'libx264'})
    assert selection is not None
    assert selection.encoder == 'libx264'
    assert selection.is_explicit_preference is True


# ---------------------------------------------------------------------------
# _detect_hdr_format tests
# ---------------------------------------------------------------------------

def test_detect_hdr_format_dolby_vision_profile(monkeypatch):
    monkeypatch.setattr(
        optimization_service,
        '_run_ffprobe_stream_json',
        lambda _: {
            'streams': [
                {
                    'color_transfer': 'smpte2084',
                    'color_primaries': 'bt2020',
                    'profile': 'dvhe.08.06',
                    'side_data_list': [],
                },
            ],
        },
    )
    assert optimization_service._detect_hdr_format('/media/dv.mkv') == 'dolby_vision'


def test_detect_hdr_format_dolby_vision_side_data(monkeypatch):
    monkeypatch.setattr(
        optimization_service,
        '_run_ffprobe_stream_json',
        lambda _: {
            'streams': [
                {
                    'color_transfer': 'smpte2084',
                    'color_primaries': 'bt2020',
                    'profile': 'Main 10',
                    'side_data_list': [{'side_data_type': 'DOVI configuration record'}],
                },
            ],
        },
    )
    assert optimization_service._detect_hdr_format('/media/dv.mkv') == 'dolby_vision'


def test_detect_hdr_format_hdr10plus_side_data(monkeypatch):
    monkeypatch.setattr(
        optimization_service,
        '_run_ffprobe_stream_json',
        lambda _: {
            'streams': [
                {
                    'color_transfer': 'smpte2084',
                    'color_primaries': 'bt2020',
                    'profile': 'Main 10',
                    'side_data_list': [
                        {'side_data_type': 'Mastering display metadata'},
                        {'side_data_type': 'HDR Dynamic Metadata SMPTE2094-40'},
                    ],
                },
            ],
        },
    )
    assert optimization_service._detect_hdr_format('/media/hdr10plus.mkv') == 'hdr10plus'


def test_detect_hdr_format_hdr10_transfer(monkeypatch):
    monkeypatch.setattr(
        optimization_service,
        '_run_ffprobe_stream_json',
        lambda _: {
            'streams': [
                {
                    'color_transfer': 'smpte2084',
                    'color_primaries': 'bt2020',
                    'profile': 'Main 10',
                    'side_data_list': [{'side_data_type': 'Mastering display metadata'}],
                },
            ],
        },
    )
    assert optimization_service._detect_hdr_format('/media/hdr10.mkv') == 'hdr10'


def test_detect_hdr_format_hlg_transfer(monkeypatch):
    monkeypatch.setattr(
        optimization_service,
        '_run_ffprobe_stream_json',
        lambda _: {
            'streams': [
                {
                    'color_transfer': 'arib-std-b67',
                    'color_primaries': 'bt2020',
                    'profile': 'Main 10',
                    'side_data_list': [],
                },
            ],
        },
    )
    assert optimization_service._detect_hdr_format('/media/hlg.mkv') == 'hlg'


def test_detect_hdr_format_sdr(monkeypatch):
    monkeypatch.setattr(
        optimization_service,
        '_run_ffprobe_stream_json',
        lambda _: {
            'streams': [
                {
                    'color_transfer': 'bt709',
                    'color_primaries': 'bt709',
                    'profile': 'High',
                    'side_data_list': [],
                },
            ],
        },
    )
    assert optimization_service._detect_hdr_format('/media/sdr.mkv') is None


# ---------------------------------------------------------------------------
# VAAPI tonemap fallback tests
# ---------------------------------------------------------------------------

def test_vaapi_tonemap_failure_falls_back_to_qsv_vpp(monkeypatch, tmp_path):
    """When VAAPI tonemap_vaapi fails for plain HDR10 and QSV is available, retry with vpp_qsv=tonemap=1."""
    input_path = tmp_path / 'movie.mkv'
    input_path.write_text('placeholder')

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 2160)
    monkeypatch.setattr(optimization_service, '_probe_duration_seconds', lambda _: 60.0)
    monkeypatch.setattr(optimization_service, 'is_hdr_video', lambda _: True)
    monkeypatch.setattr(optimization_service, '_detect_hdr_format', lambda _: 'hdr10')
    monkeypatch.setattr(
        optimization_service,
        '_encoder_available',
        lambda name: name in {'h264_vaapi', 'h264_qsv'},
    )

    commands_run = []

    def fake_run_ffmpeg(job_id, command, *args, **kwargs):
        commands_run.append(command)
        # First call: VAAPI hw-decode + tonemap_vaapi — simulate failure.
        # Subsequent calls: success.
        rc = 1 if len(commands_run) == 1 else 0
        return rc, 60.0, 24.0, False, ['Error opening filters'] if rc == 1 else []

    monkeypatch.setattr(optimization_service, '_run_ffmpeg', fake_run_ffmpeg)
    monkeypatch.setattr(optimization_service, '_commit_output_file', lambda *a, **kw: True)

    class HDRSettings:
        profile_snapshot_json = (
            '{"codec":"h264","bitrate_mode":"cbr","speed_preset":"medium",'
            '"audio_mode":"copy","container":"mkv","target_resolution":1080,'
            '"bitrate_mbps":8,"crf":23,"tone_map_hdr":true,"hdr_only":true}'
        )
        workspace_root = str(tmp_path / 'workspaces')
        bitrate_mbps = 8

    metrics = optimization_service.optimize_video(str(input_path), HDRSettings())

    assert metrics.status == 'complete'
    assert metrics.used_fallback is True
    assert metrics.fallback_reason == 'vaapi_tonemap_failed_qsv_vpp_fallback'
    assert len(commands_run) == 2
    # Second command must use vpp_qsv tone mapping (Intel VPP, not VEBOX).
    second_vf = commands_run[1][commands_run[1].index('-vf') + 1]
    assert 'vpp_qsv=tonemap=1' in second_vf
    assert 'tonemap_vaapi' not in second_vf


def test_vaapi_tonemap_failure_falls_back_to_sw_decode_when_qsv_unavailable(monkeypatch, tmp_path):
    """When VAAPI tonemap_vaapi fails for plain HDR10 and QSV is unavailable, fall back to sw-decode (CPU zscale)."""
    input_path = tmp_path / 'movie.mkv'
    input_path.write_text('placeholder')

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 2160)
    monkeypatch.setattr(optimization_service, '_probe_duration_seconds', lambda _: 60.0)
    monkeypatch.setattr(optimization_service, 'is_hdr_video', lambda _: True)
    monkeypatch.setattr(optimization_service, '_detect_hdr_format', lambda _: 'hdr10')
    # Only VAAPI available — no QSV to use as intermediate GPU fallback.
    monkeypatch.setattr(
        optimization_service,
        '_encoder_available',
        lambda name: name == 'h264_vaapi',
    )

    commands_run = []

    def fake_run_ffmpeg(job_id, command, *args, **kwargs):
        commands_run.append(command)
        rc = 1 if len(commands_run) == 1 else 0
        return rc, 60.0, 24.0, False, ['tonemap_vaapi error'] if rc == 1 else []

    monkeypatch.setattr(optimization_service, '_run_ffmpeg', fake_run_ffmpeg)
    monkeypatch.setattr(optimization_service, '_commit_output_file', lambda *a, **kw: True)

    class HDRSettings:
        profile_snapshot_json = (
            '{"codec":"h264","bitrate_mode":"cbr","speed_preset":"medium",'
            '"audio_mode":"copy","container":"mkv","target_resolution":1080,'
            '"bitrate_mbps":8,"crf":23,"tone_map_hdr":true,"hdr_only":true}'
        )
        workspace_root = str(tmp_path / 'workspaces')
        bitrate_mbps = 8

    metrics = optimization_service.optimize_video(str(input_path), HDRSettings())

    assert metrics.status == 'complete'
    assert metrics.used_fallback is True
    assert metrics.fallback_reason == 'vaapi_tonemap_failed_swdecode_fallback'
    assert len(commands_run) == 2
    # Second command must be the sw-decode VAAPI path (uses -vaapi_device, not -hwaccel).
    second_cmd = commands_run[1]
    assert '-vaapi_device' in second_cmd
    assert '-hwaccel' not in second_cmd
    # CPU zscale chain is present in the filter for sw-decode + tone mapping.
    second_vf = second_cmd[second_cmd.index('-vf') + 1]
    assert 'zscale' in second_vf


def test_vaapi_tonemap_failure_does_not_fall_back_to_qsv_when_vaapi_is_explicitly_preferred(monkeypatch, tmp_path):
    """When VAAPI is the explicit encoder preference and tonemap_vaapi fails, the job must NOT fall
    back to QSV even if QSV is available.  The sw-decode VAAPI path should be used instead so the
    user's choice of VAAPI is always honoured."""
    input_path = tmp_path / 'movie.mkv'
    input_path.write_text('placeholder')

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 2160)
    monkeypatch.setattr(optimization_service, '_probe_duration_seconds', lambda _: 60.0)
    monkeypatch.setattr(optimization_service, 'is_hdr_video', lambda _: True)
    monkeypatch.setattr(optimization_service, '_detect_hdr_format', lambda _: 'hdr10')
    # Both VAAPI and QSV are available — without the fix the code would choose QSV as
    # an intermediate GPU fallback when tonemap_vaapi fails.
    monkeypatch.setattr(
        optimization_service,
        '_encoder_available',
        lambda name: name in {'h264_vaapi', 'h264_qsv'},
    )

    commands_run = []

    def fake_run_ffmpeg(job_id, command, *args, **kwargs):
        commands_run.append(command)
        # First call: VAAPI hw-decode + tonemap_vaapi — simulate failure.
        # Second call (sw-decode VAAPI): success.
        rc = 1 if len(commands_run) == 1 else 0
        return rc, 60.0, 24.0, False, ['Error opening filters'] if rc == 1 else []

    monkeypatch.setattr(optimization_service, '_run_ffmpeg', fake_run_ffmpeg)
    monkeypatch.setattr(optimization_service, '_commit_output_file', lambda *a, **kw: True)

    class HDRSettings:
        profile_snapshot_json = (
            '{"codec":"h264","bitrate_mode":"cbr","speed_preset":"medium",'
            '"audio_mode":"copy","container":"mkv","target_resolution":1080,'
            '"bitrate_mbps":8,"crf":23,"tone_map_hdr":true,"hdr_only":true,'
            '"preferred_video_encoder":"h264_vaapi"}'
        )
        workspace_root = str(tmp_path / 'workspaces')
        bitrate_mbps = 8

    metrics = optimization_service.optimize_video(str(input_path), HDRSettings())

    assert metrics.status == 'complete'
    assert metrics.used_fallback is True
    assert metrics.fallback_reason == 'vaapi_tonemap_failed_swdecode_fallback'
    assert len(commands_run) == 2, 'Expected exactly 2 attempts: hw-decode fail then sw-decode success'
    # The second command must be the sw-decode VAAPI path — NOT a QSV command.
    second_cmd = commands_run[1]
    assert 'h264_vaapi' in ' '.join(second_cmd) or '-vaapi_device' in second_cmd, \
        'Second attempt must still use VAAPI encoder'
    assert 'vpp_qsv' not in ' '.join(second_cmd), 'Second attempt must NOT use QSV'
    assert 'h264_qsv' not in second_cmd, 'Second attempt must NOT use QSV encoder'
    assert metrics.encoder_used == 'h264_vaapi', 'Final encoder_used must be VAAPI'


def test_qsv_failure_does_not_fall_back_to_vaapi_when_qsv_is_explicitly_preferred(monkeypatch, tmp_path):
    """When QSV is the explicit encoder preference and the QSV encode fails, the job must NOT
    silently fall back to VAAPI even when VAAPI is available."""
    input_path = tmp_path / 'movie.mkv'
    input_path.write_text('placeholder')

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 1440)
    monkeypatch.setattr(optimization_service, '_probe_duration_seconds', lambda _: 60.0)
    monkeypatch.setattr(optimization_service, 'is_hdr_video', lambda _: False)
    # Both encoders available — without the fix the code would silently switch to VAAPI.
    monkeypatch.setattr(
        optimization_service,
        '_encoder_available',
        lambda name: name in {'h264_vaapi', 'h264_qsv'},
    )

    commands_run = []

    def fake_run_ffmpeg(job_id, command, *args, **kwargs):
        commands_run.append(command)
        return 1, 0.0, None, False, ['MFX init failed']

    monkeypatch.setattr(optimization_service, '_run_ffmpeg', fake_run_ffmpeg)

    class QSVSettings:
        profile_snapshot_json = (
            '{"codec":"h264","bitrate_mode":"cbr","speed_preset":"medium",'
            '"audio_mode":"copy","container":"mkv","target_resolution":1080,'
            '"bitrate_mbps":8,"crf":23,"tone_map_hdr":false,"hdr_only":false,'
            '"preferred_video_encoder":"h264_qsv"}'
        )
        workspace_root = str(tmp_path / 'workspaces')
        bitrate_mbps = 8

    metrics = optimization_service.optimize_video(str(input_path), QSVSettings())

    assert len(commands_run) == 1, 'Only the QSV attempt should run — no VAAPI fallback'
    assert metrics.status == 'failed'
    assert metrics.used_fallback is False


def test_dv_content_does_not_upfront_switch_to_vaapi_when_qsv_is_explicitly_preferred(monkeypatch, tmp_path):
    """When QSV is the explicit encoder preference and the source is Dolby Vision, the upfront
    QSV→VAAPI swap must be skipped so the user's choice is honoured."""
    input_path = tmp_path / 'movie.mkv'
    input_path.write_text('placeholder')

    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 2160)
    monkeypatch.setattr(optimization_service, '_probe_duration_seconds', lambda _: 60.0)
    monkeypatch.setattr(optimization_service, 'is_hdr_video', lambda _: True)
    monkeypatch.setattr(optimization_service, '_detect_hdr_format', lambda _: 'dolby_vision')
    monkeypatch.setattr(optimization_service, '_libplacebo_available', lambda: False)
    monkeypatch.setattr(
        optimization_service,
        '_encoder_available',
        lambda name: name in {'h264_vaapi', 'h264_qsv'},
    )

    commands_run = []

    def fake_run_ffmpeg(job_id, command, *args, **kwargs):
        commands_run.append(command)
        return 0, 60.0, 24.0, False, []

    monkeypatch.setattr(optimization_service, '_run_ffmpeg', fake_run_ffmpeg)
    monkeypatch.setattr(optimization_service, '_commit_output_file', lambda *a, **kw: True)

    class DVSettings:
        profile_snapshot_json = (
            '{"codec":"h264","bitrate_mode":"cbr","speed_preset":"medium",'
            '"audio_mode":"copy","container":"mkv","target_resolution":1080,'
            '"bitrate_mbps":8,"crf":23,"tone_map_hdr":true,"hdr_only":true,'
            '"preferred_video_encoder":"h264_qsv"}'
        )
        workspace_root = str(tmp_path / 'workspaces')
        bitrate_mbps = 8

    metrics = optimization_service.optimize_video(str(input_path), DVSettings())

    assert metrics.status == 'complete'
    assert len(commands_run) == 1, 'Only one attempt — no upfront swap to VAAPI'
    assert 'h264_qsv' in commands_run[0], 'First (and only) command must use QSV encoder'
    assert 'h264_vaapi' not in commands_run[0], 'Must NOT silently switch to VAAPI'
    assert metrics.encoder_used == 'h264_qsv'


# ---------------------------------------------------------------------------
# Watchdog tests
# ---------------------------------------------------------------------------

def test_watchdog_terminates_stalled_process(monkeypatch):
    """Watchdog kills FFmpeg when encode position stops advancing."""
    job_id = 88001
    process = MagicMock()
    process.poll.return_value = None  # Pretend process is still running.
    stop_flag = Event()

    # Speed up the watchdog: tiny poll interval and stall timeout so the test
    # doesn't have to wait 30+ seconds.
    monkeypatch.setattr(optimization_service, '_FFMPEG_WATCHDOG_POLL_SECS', 0.05)
    monkeypatch.setattr(optimization_service, '_FFMPEG_STALL_TIMEOUT_SECS', 0.05)

    with optimization_service._ACTIVE_FFMPEG_LOCK:
        optimization_service._ACTIVE_FFMPEG_POSITIONS[job_id] = 100.0

    try:
        optimization_service._run_ffmpeg_watchdog(job_id, process, 'test-stall', stop_flag)
    finally:
        with optimization_service._ACTIVE_FFMPEG_LOCK:
            optimization_service._ACTIVE_FFMPEG_POSITIONS.pop(job_id, None)

    process.terminate.assert_called_once()


def test_stop_active_ffmpeg_kills_process_after_terminate_timeout():
    job_id = 88005
    process = MagicMock()
    process.poll.return_value = None
    process.wait.side_effect = [
        optimization_service.subprocess.TimeoutExpired(cmd='ffmpeg', timeout=0.1),
        0,
    ]

    with optimization_service._ACTIVE_FFMPEG_LOCK:
        optimization_service._ACTIVE_FFMPEG_PROCESSES[job_id] = process

    try:
        assert optimization_service.stop_active_ffmpeg(job_id, wait_seconds=0.1) is True
    finally:
        with optimization_service._ACTIVE_FFMPEG_LOCK:
            optimization_service._ACTIVE_FFMPEG_PROCESSES.pop(job_id, None)

    process.terminate.assert_called_once()
    process.kill.assert_called_once()


def test_watchdog_does_not_kill_process_that_finished_naturally(monkeypatch):
    """Watchdog exits cleanly when process already exited (poll returns non-None)."""
    job_id = 88002
    process = MagicMock()
    process.poll.return_value = 0  # Process already finished.
    stop_flag = Event()

    monkeypatch.setattr(optimization_service, '_FFMPEG_WATCHDOG_POLL_SECS', 0.05)
    monkeypatch.setattr(optimization_service, '_FFMPEG_STALL_TIMEOUT_SECS', 0.05)

    with optimization_service._ACTIVE_FFMPEG_LOCK:
        optimization_service._ACTIVE_FFMPEG_POSITIONS[job_id] = 50.0

    try:
        optimization_service._run_ffmpeg_watchdog(job_id, process, 'test-finished', stop_flag)
    finally:
        with optimization_service._ACTIVE_FFMPEG_LOCK:
            optimization_service._ACTIVE_FFMPEG_POSITIONS.pop(job_id, None)

    process.terminate.assert_not_called()


def test_watchdog_exits_immediately_when_stop_flag_set():
    """Watchdog returns without doing anything when stop_flag is pre-set."""
    job_id = 88003
    process = MagicMock()
    process.poll.return_value = None
    stop_flag = Event()
    stop_flag.set()  # Already signalled to stop before the loop starts.

    with optimization_service._ACTIVE_FFMPEG_LOCK:
        optimization_service._ACTIVE_FFMPEG_POSITIONS[job_id] = 200.0

    try:
        optimization_service._run_ffmpeg_watchdog(job_id, process, 'test-stop', stop_flag)
    finally:
        with optimization_service._ACTIVE_FFMPEG_LOCK:
            optimization_service._ACTIVE_FFMPEG_POSITIONS.pop(job_id, None)

    process.terminate.assert_not_called()


def test_watchdog_does_not_kill_advancing_process(monkeypatch):
    """Watchdog leaves FFmpeg alone while encode position keeps advancing."""
    job_id = 88004
    process = MagicMock()
    process.poll.return_value = None
    stop_flag = Event()

    monkeypatch.setattr(optimization_service, '_FFMPEG_WATCHDOG_POLL_SECS', 0.05)
    # Stall timeout larger than a single poll so two polls are needed to trigger.
    monkeypatch.setattr(optimization_service, '_FFMPEG_STALL_TIMEOUT_SECS', 10.0)

    with optimization_service._ACTIVE_FFMPEG_LOCK:
        optimization_service._ACTIVE_FFMPEG_POSITIONS[job_id] = 0.0

    import threading

    def advance_and_stop():
        # Advance position twice then signal stop — all within one poll window.
        import time
        time.sleep(0.01)
        with optimization_service._ACTIVE_FFMPEG_LOCK:
            optimization_service._ACTIVE_FFMPEG_POSITIONS[job_id] = 10.0
        time.sleep(0.01)
        with optimization_service._ACTIVE_FFMPEG_LOCK:
            optimization_service._ACTIVE_FFMPEG_POSITIONS[job_id] = 20.0
        stop_flag.set()

    t = threading.Thread(target=advance_and_stop, daemon=True)
    t.start()

    try:
        optimization_service._run_ffmpeg_watchdog(job_id, process, 'test-advance', stop_flag)
    finally:
        with optimization_service._ACTIVE_FFMPEG_LOCK:
            optimization_service._ACTIVE_FFMPEG_POSITIONS.pop(job_id, None)
        t.join(timeout=2)

    process.terminate.assert_not_called()


def _sw_encode_mocks(monkeypatch, duration=100.0):
    monkeypatch.setattr(optimization_service, '_probe_height', lambda _: 2160)
    monkeypatch.setattr(optimization_service, '_probe_width', lambda _: 3840)
    monkeypatch.setattr(optimization_service, '_probe_duration_seconds', lambda _: duration)
    monkeypatch.setattr(optimization_service, '_encoder_available', lambda _: False)
    monkeypatch.setattr(optimization_service, 'is_hdr_video', lambda _: False)
    monkeypatch.setattr(optimization_service, '_probe_audio_streams', lambda _: [])
    monkeypatch.setattr(optimization_service, '_probe_subtitle_codecs', lambda _: [])


def test_overwrite_policy_keeps_existing_target_when_encode_fails(monkeypatch, tmp_path):
    input_path = tmp_path / 'movie.mkv'
    input_path.write_text('source')
    existing = tmp_path / 'movie-1080p.mkv'
    existing.write_text('previous output')

    class OverwriteSettings:
        bitrate_mbps = 8
        workspace_root = str(tmp_path / 'ws')
        profile_snapshot_json = (
            '{"output_suffix":"-1080p","container":"mkv","output_conflict_policy":"overwrite",'
            '"target_resolution":1080,"codec":"h264"}'
        )

    _sw_encode_mocks(monkeypatch)
    monkeypatch.setattr(optimization_service, '_run_ffmpeg', lambda *_a, **_k: (1, 10.0, None, False, ['boom']))

    metrics = optimization_service.optimize_video(str(input_path), OverwriteSettings(), job_id=901)

    assert metrics.status == 'failed'
    assert existing.read_text() == 'previous output'


def test_encode_commands_disable_stdin_and_force_overwrite(monkeypatch):
    _sw_encode_mocks(monkeypatch)
    profile = {'codec': 'h264', 'container': 'mkv', 'target_resolution': 1080}
    selection = optimization_service.EncoderSelection(codec='h264', encoder='libx264', use_qsv=False)

    fresh = optimization_service._build_command_with_selection('/media/in.mkv', '/ws/out.mkv', profile, selection)
    resume = optimization_service._build_resume_command('/media/in.mkv', 42.0, '/ws/resume.mkv', profile, selection)

    for command in (fresh, resume):
        assert command[0] == 'ffmpeg'
        assert '-nostdin' in command
        assert '-y' in command
        assert command.index('-y') < command.index('-i')


def test_vaapi_buffer_retry_on_fresh_run_concats_workspace_partial(monkeypatch, tmp_path):
    input_path = tmp_path / 'movie.mkv'
    input_path.write_text('source')
    settings = DummySettings()
    settings.workspace_root = str(tmp_path / 'ws')
    _sw_encode_mocks(monkeypatch)
    monkeypatch.setattr(optimization_service, '_VAAPI_BUFFER_RETRY_WAITS', (0,))
    monkeypatch.setattr(optimization_service, '_probe_partial_duration', lambda _ws: 40.0)

    calls = []

    def fake_run_ffmpeg(job_id, command, *args, **kwargs):
        calls.append(command)
        Path(command[-1]).write_text('encoded')
        if len(calls) == 1:
            return 1, 40.0, 20.0, False, ['Failed to map output buffers']
        return 0, 60.0, 20.0, False, []

    concat_calls = []

    def fake_concat(workspace, partial, resume, combined, job_id):
        concat_calls.append((partial, resume))
        return True

    monkeypatch.setattr(optimization_service, '_run_ffmpeg', fake_run_ffmpeg)
    monkeypatch.setattr(optimization_service, '_concat_partial_and_resume', fake_concat)
    monkeypatch.setattr(optimization_service, '_commit_output_file', lambda *a, **kw: True)

    metrics = optimization_service.optimize_video(str(input_path), settings, job_id=902)

    assert metrics.status == 'complete'
    assert len(concat_calls) == 1
    partial, resume = concat_calls[0]
    assert partial is not None and partial.name.startswith('output.partial.')
    assert resume is not None and resume.name.startswith('output.resume.')
    assert metrics.processed_seconds == pytest.approx(100.0)


def test_resume_success_without_vaapi_retry_still_concats(monkeypatch, tmp_path):
    input_path = tmp_path / 'movie.mkv'
    input_path.write_text('source')
    settings = DummySettings()
    settings.workspace_root = str(tmp_path / 'ws')
    workspace = tmp_path / 'ws' / 'job-903'
    _sw_encode_mocks(monkeypatch)
    monkeypatch.setattr(optimization_service, '_job_workspace_path', lambda _s, _j: workspace)
    workspace.mkdir(parents=True)
    existing_partial = workspace / 'output.partial.mkv'
    existing_partial.write_text('first half')
    monkeypatch.setattr(optimization_service, 'recover_resume_position', lambda *_a: 40.0)
    monkeypatch.setattr(
        optimization_service, '_selection_matching_partial', lambda _in, _out, _profile, selection: selection)
    monkeypatch.setattr(optimization_service, '_is_fully_encoded', lambda *_a: False)

    monkeypatch.setattr(optimization_service, '_run_ffmpeg', lambda *_a, **_k: (0, 60.0, 20.0, False, []))
    concat_calls = []
    monkeypatch.setattr(
        optimization_service,
        '_concat_partial_and_resume',
        lambda ws, partial, resume, combined, job_id: concat_calls.append((partial, resume)) or True,
    )
    monkeypatch.setattr(optimization_service, '_commit_output_file', lambda *a, **kw: True)

    metrics = optimization_service.optimize_video(
        str(input_path), settings, job_id=903, resume_position_seconds=40.0,
    )

    assert metrics.status == 'complete'
    assert concat_calls == [(existing_partial, workspace / 'output.resume.mkv')]


def _raise_timeout(*args, **kwargs):
    assert kwargs.get('timeout'), 'helper subprocess calls must pass a timeout'
    raise subprocess.TimeoutExpired(cmd=args[0], timeout=kwargs['timeout'])


def test_ffprobe_helpers_time_out_instead_of_hanging(monkeypatch, tmp_path):
    monkeypatch.setattr(optimization_service.subprocess, 'run', _raise_timeout)
    monkeypatch.setattr(optimization_service, '_PROBE_RETRY_WAIT_SECS', 0)

    assert optimization_service._run_ffprobe_value('/media/in.mkv', 'stream=height') is None
    assert optimization_service._probe_media_duration('/media/in.mkv') is None
    assert optimization_service._probe_audio_streams('/media/in.mkv') == []
    assert optimization_service._probe_subtitle_codecs('/media/in.mkv') is None
    assert optimization_service._run_ffprobe_stream_json('/media/in.mkv') is None
    with pytest.raises(optimization_service.ProbeFailed):
        optimization_service._concat_partial_and_resume(
            tmp_path, tmp_path / 'a.mkv', tmp_path / 'b.mkv', tmp_path / 'c.mkv', 1,
        )
    optimization_service.refresh_encoder_cache()


class _HangingPopen:
    def __init__(self):
        self.stdout = iter(['out_time_ms=1000000\n', 'progress=continue\n'])
        self.returncode = None
        self.terminated = False

    def wait(self, timeout=None):
        self.returncode = -15 if self.terminated else 0
        return self.returncode

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.terminated = True


def test_run_ffmpeg_cleans_up_when_progress_callback_raises(monkeypatch):
    process = _HangingPopen()
    monkeypatch.setattr(optimization_service.subprocess, 'Popen', lambda *a, **k: process)

    def bad_callback(_update):
        raise RuntimeError('db went away')

    with pytest.raises(RuntimeError):
        optimization_service._run_ffmpeg(904, ['ffmpeg'], 100.0, bad_callback, None)

    assert process.terminated is True
    assert 904 not in optimization_service._ACTIVE_FFMPEG_PROCESSES
    assert 904 not in optimization_service._ACTIVE_FFMPEG_POSITIONS


def test_optimize_video_rejects_output_with_truncated_duration(monkeypatch, tmp_path):
    input_path = tmp_path / 'movie.mkv'
    input_path.write_text('source')
    settings = DummySettings()
    settings.workspace_root = str(tmp_path / 'ws')
    _sw_encode_mocks(monkeypatch, duration=100.0)
    monkeypatch.setattr(optimization_service, '_encoded_output_duration_ok', _REAL_ENCODED_OUTPUT_DURATION_OK)
    monkeypatch.setattr(optimization_service, '_probe_media_duration', lambda _p: 50.0)
    monkeypatch.setattr(optimization_service, '_run_ffmpeg', lambda *_a, **_k: (0, 100.0, 20.0, False, []))
    committed = []
    monkeypatch.setattr(optimization_service, '_commit_output_file', lambda *a, **kw: committed.append(a) or True)

    metrics = optimization_service.optimize_video(str(input_path), settings, job_id=905)

    assert metrics.status == 'failed'
    assert metrics.skipped_reason == 'output_duration_mismatch'
    assert committed == []


def test_encoded_output_duration_check(monkeypatch, tmp_path):
    output = tmp_path / 'out.mkv'
    monkeypatch.setattr(optimization_service, '_probe_media_duration', lambda _p: 99.5)
    assert _REAL_ENCODED_OUTPUT_DURATION_OK(output, 100.0) == (True, None)
    assert _REAL_ENCODED_OUTPUT_DURATION_OK(output, None) == (True, None)
    ok, _ = _REAL_ENCODED_OUTPUT_DURATION_OK(output, 200.0)
    assert ok is False
    monkeypatch.setattr(optimization_service, '_probe_media_duration', lambda _p: None)
    ok, _ = _REAL_ENCODED_OUTPUT_DURATION_OK(output, 100.0)
    assert ok is False


def test_commit_output_file_same_filesystem_replace_failure_returns_false(monkeypatch, tmp_path):
    partial = tmp_path / 'output.partial.mkv'
    partial.write_text('data')
    final = tmp_path / 'movie-1080p.mkv'
    monkeypatch.setattr(optimization_service, '_is_same_filesystem', lambda *_a, **_k: True)

    def fail_replace(*_a, **_k):
        raise PermissionError('denied')

    monkeypatch.setattr(optimization_service.os, 'replace', fail_replace)

    assert optimization_service._commit_output_file(partial, final, 6) is False


def test_run_ffmpeg_does_not_launch_when_already_cancelled(monkeypatch):
    from app.services import optimization_service as svc
    launched = []
    monkeypatch.setattr(svc.subprocess, 'Popen', lambda *a, **k: launched.append(a) or (_ for _ in ()).throw(AssertionError('launched')))
    rc, processed, fps, was_cancelled, lines = svc._run_ffmpeg(
        5, ['ffmpeg', '-i', 'x'], 100.0, None, lambda: True,
    )
    assert launched == []
    assert was_cancelled is True

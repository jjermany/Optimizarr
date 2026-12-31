"""Pause and resume against a real ffmpeg. Skipped where it is not installed.

These tests stop a live encoder on a timer, so the image build does not
depend on them: the workflow sets OPTIMIZARR_SKIP_REAL_FFMPEG_TESTS.
"""
import json
import os
import shutil
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from app.services import optimization_service as svc

pytestmark = pytest.mark.skipif(
    bool(os.environ.get('OPTIMIZARR_SKIP_REAL_FFMPEG_TESTS'))
    or not (shutil.which('ffmpeg') and shutil.which('ffprobe')),
    reason='needs ffmpeg and ffprobe',
)
SECONDS = 24
FPS = 25


def _packets(path, stream):
    result = subprocess.run(
        ['ffprobe', '-v', 'error', '-select_streams', stream, '-show_entries', 'packet=pts_time',
         '-of', 'csv=p=0', str(path)], capture_output=True, text=True, check=True)
    return sorted(float(line.split(',')[0]) for line in result.stdout.split() if line[0] in '-0123456789')


@pytest.fixture
def source(tmp_path):
    subtitles = tmp_path / 'subtitles.srt'
    subtitles.write_text(''.join(
        f'{i + 1}\n00:00:{s:02d},000 --> 00:00:{s + 3:02d},500\nline {i}\n\n'
        for i, s in enumerate(range(0, SECONDS - 3, 4))))
    path = tmp_path / 'movie.mkv'
    result = subprocess.run([
        'ffmpeg', '-v', 'error', '-nostdin', '-y',
        '-f', 'lavfi', '-i', f'testsrc2=d={SECONDS}:s=640x480:r={FPS}',
        '-f', 'lavfi', '-i', f'sine=d={SECONDS}', '-i', str(subtitles), '-i', str(subtitles),
        '-map', '0', '-map', '1', '-map', '2', '-map', '3',
        '-c:v', 'libx264', '-preset', 'veryfast', '-g', '100', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-c:s', 'srt',
        str(path)], capture_output=True, text=True)
    if result.returncode:
        pytest.skip(f'this ffmpeg cannot build the sample: {result.stderr[-200:]}')
    return path


@pytest.mark.parametrize('kill, audio_mode', [(False, 'copy'), (True, 'copy'), (True, 'aac')])
def test_pausing_twice_loses_nothing(monkeypatch, tmp_path, source, kill, audio_mode):
    for name in ('_build_command_with_selection', '_build_resume_command'):
        def slowed_down(*args, _build=getattr(svc, name)):
            command = _build(*args)
            command[command.index('-i'):command.index('-i')] = ['-readrate', '6']
            return command
        monkeypatch.setattr(svc, name, slowed_down)
    if kill:
        monkeypatch.setattr(subprocess.Popen, 'terminate', subprocess.Popen.kill)
    monkeypatch.setattr(svc, 'coerce_workspace_root', str)
    settings = SimpleNamespace(workspace_root=str(tmp_path / 'ws'), profile_snapshot_json=json.dumps({
        'container': 'mkv', 'target_resolution': 240, 'codec': 'h264', 'preferred_video_encoder': 'libx264',
        'speed_preset': 'medium', 'audio_mode': audio_mode,
    }))
    position = None

    for pause_at in (6, 13, None):
        result = {}
        encode = threading.Thread(target=lambda: result.update(metrics=svc.optimize_video(
            str(source), settings, job_id=1, resume_position_seconds=position)))
        encode.start()
        if pause_at is not None:
            while encode.is_alive() and (svc.get_active_position(1) or 0) < pause_at:
                time.sleep(0.01)
            position = svc.get_active_position(1) or position
            svc.stop_active_ffmpeg(1)
        encode.join(60)
        if result['metrics'].status == 'complete':
            break  # ffmpeg may write everything it had read before it stops

    assert result['metrics'].status == 'complete', result['metrics'].error_message
    output = result['metrics'].output_path
    frames, audio = _packets(output, 'v:0'), _packets(output, 'a:0')
    # Each cut may cost or repeat a frame, never more.
    assert abs(len(frames) - SECONDS * FPS) <= 2
    assert max(b - a for a, b in zip(frames, frames[1:])) < 0.13
    assert abs(len(audio) - len(_packets(source, 'a:0'))) <= 8
    assert abs(audio[-1] - SECONDS) < 0.3
    for stream in ('s:0', 's:1'):
        assert len(_packets(output, stream)) == len(_packets(source, stream))

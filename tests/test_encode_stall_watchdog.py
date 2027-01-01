"""An encode is alive while it produces frames, even if FFmpeg's position stands still.

FFmpeg 7 reports the position of the output stream that is furthest behind. A
subtitle track with few lines stays at its last line for many minutes (and
reports no position at all before its first), while the video is encoded
normally.
"""

import threading
import time
from threading import Event
from unittest.mock import MagicMock

from app.services import optimization_service


class _Popen:
    def __init__(self, lines):
        self.stdout = iter(lines)
        self.returncode = None

    def wait(self, timeout=None):
        self.returncode = 0
        return 0

    def poll(self):
        return self.returncode

    def terminate(self):
        pass


def _progress(frame, out_time_seconds):
    out_time = 'N/A' if out_time_seconds is None else str(int(out_time_seconds * 1_000_000))
    return [f'frame={frame}\n', 'fps=25.0\n', f'out_time_ms={out_time}\n', 'progress=continue\n']


def _run(monkeypatch, lines, *, frame_rate='24000/1001', duration=1000.0, command=None):
    monkeypatch.setattr(optimization_service.subprocess, 'Popen', lambda *a, **k: _Popen(lines))
    monkeypatch.setattr(optimization_service, '_run_ffprobe_value', lambda _path, _entry: frame_rate)
    updates = []
    result = optimization_service._run_ffmpeg(
        None, command or ['ffmpeg', '-i', '/media/film.mkv', 'out.mkv'], duration, updates.append, None,
    )
    return result, updates


def _watch(monkeypatch, job_id, change):
    process = MagicMock()
    process.poll.return_value = None
    stop_flag = Event()
    monkeypatch.setattr(optimization_service, '_FFMPEG_WATCHDOG_POLL_SECS', 0.02)
    monkeypatch.setattr(optimization_service, '_FFMPEG_STALL_TIMEOUT_SECS', 0.15)
    with optimization_service._ACTIVE_FFMPEG_LOCK:
        optimization_service._ACTIVE_FFMPEG_POSITIONS[job_id] = 130.333
        optimization_service._ACTIVE_FFMPEG_FRAMES[job_id] = 3125

    def work():
        # Well past the stall limit, then stop the watchdog.
        for step in range(1, 26):
            time.sleep(0.02)
            with optimization_service._ACTIVE_FFMPEG_LOCK:
                change(job_id, step)
        stop_flag.set()

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    try:
        optimization_service._run_ffmpeg_watchdog(job_id, process, 'test', stop_flag)
    finally:
        stop_flag.set()
        worker.join(timeout=3)
        with optimization_service._ACTIVE_FFMPEG_LOCK:
            optimization_service._ACTIVE_FFMPEG_POSITIONS.pop(job_id, None)
            optimization_service._ACTIVE_FFMPEG_FRAMES.pop(job_id, None)
    return process


def test_watchdog_leaves_an_encode_alone_while_frames_advance(monkeypatch):
    def more_frames(job_id, step):
        optimization_service._ACTIVE_FFMPEG_FRAMES[job_id] = 3125 + step * 13

    process = _watch(monkeypatch, 88101, more_frames)

    process.terminate.assert_not_called()


def test_watchdog_still_stops_an_encode_that_produces_nothing(monkeypatch):
    process = _watch(monkeypatch, 88102, lambda _job_id, _step: None)

    process.terminate.assert_called_once()


def test_progress_follows_the_frames_when_the_position_stands_still(monkeypatch):
    # The position stops at 130 s, as it did in production; the video goes on to about 515 s.
    lines = _progress(3125, 130.333) + _progress(12291, 130.333) + _progress(12356, 130.333)

    (_rc, processed_seconds, *_), updates = _run(monkeypatch, lines)

    assert updates[-1]['progress_percent'] == 51
    assert updates[-1]['eta_seconds'] is not None
    # What FFmpeg reported is returned unchanged; only what is shown follows the frames.
    assert processed_seconds == 130.333


def test_progress_is_shown_before_ffmpeg_reports_any_position(monkeypatch):
    (_rc, processed_seconds, *_), updates = _run(monkeypatch, _progress(2398, None) + _progress(4796, None))

    assert updates[-1]['progress_percent'] == 20
    assert processed_seconds == 0.0


def test_progress_never_goes_backwards(monkeypatch):
    lines = _progress(2400, 100.0) + _progress(2410, 50.0)

    _result, updates = _run(monkeypatch, lines)

    assert [update['progress_percent'] for update in updates][-1] == 10


def test_position_alone_is_used_when_the_frame_rate_cannot_be_told(monkeypatch):
    lines = _progress(12356, 130.0)

    for unusable in (None, '0/0', 'N/A', '90000/1'):
        _result, updates = _run(monkeypatch, lines, frame_rate=unusable)
        assert updates[-1]['progress_percent'] == 13, unusable

    _result, updates = _run(monkeypatch, lines, command=['ffmpeg'])
    assert updates[-1]['progress_percent'] == 13


def test_frame_count_is_cleared_when_the_run_ends(monkeypatch):
    monkeypatch.setattr(optimization_service.subprocess, 'Popen', lambda *a, **k: _Popen(_progress(500, 20.0)))
    monkeypatch.setattr(optimization_service, '_run_ffprobe_value', lambda _path, _entry: '24/1')

    optimization_service._run_ffmpeg(88103, ['ffmpeg', '-i', 'film.mkv'], 100.0, lambda _update: None, None)

    assert 88103 not in optimization_service._ACTIVE_FFMPEG_FRAMES


def test_a_stalled_encode_is_described_as_stalled_not_as_an_encoder_failure(monkeypatch):
    _watch(monkeypatch, 88104, lambda _job_id, _step: None)

    assert optimization_service._ffmpeg_failure_reason(88104, 255) == 'stalled and was stopped'
    assert optimization_service._ffmpeg_failure_reason(88105, 251) == 'failed (rc=251)'


def test_a_new_run_forgets_an_earlier_stall(monkeypatch):
    _watch(monkeypatch, 88106, lambda _job_id, _step: None)
    monkeypatch.setattr(optimization_service.subprocess, 'Popen', lambda *a, **k: _Popen(_progress(500, 20.0)))
    monkeypatch.setattr(optimization_service, '_run_ffprobe_value', lambda _path, _entry: '24/1')

    optimization_service._run_ffmpeg(88106, ['ffmpeg', '-i', 'film.mkv'], 100.0, lambda _update: None, None)

    assert optimization_service._ffmpeg_failure_reason(88106, 1) == 'failed (rc=1)'


def test_failure_output_leaves_out_the_progress_counters():
    lines = []
    for frame in range(20):
        lines += [line.strip() for line in _progress(frame, 1.0)] + ['bitrate=10861.0kbits/s', 'speed=0.83x']
    lines += ['[vf#0:0 @ 0x55] Error while filtering: Input/output error', 'Conversion failed!']

    tail = optimization_service._ffmpeg_failure_tail(lines)

    assert tail == ['[vf#0:0 @ 0x55] Error while filtering: Input/output error', 'Conversion failed!']

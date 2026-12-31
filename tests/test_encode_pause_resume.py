"""Pause, resume and stop behaviour of the encoder, driven through fake ffmpeg processes.

The fakes work at the process level. Each "media file" is a small JSON document
listing which source seconds it holds, so a test can state exactly which parts
of the film ended up in the committed output.
"""
import json
from pathlib import Path
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from app.core.database import SessionLocal
from app.models.job import Job
from app.models.settings import Settings
from app.services import job_service, optimization_service as svc
from app.services.optimization_service import OptimizationMetrics
from app.workers import queue

SOURCE_SECONDS = 100.0


def _write_media(path, spans, finalised=True):
    Path(path).write_text(json.dumps({'spans': spans, 'finalised': finalised}))


def _spans(path):
    return json.loads(Path(path).read_text())['spans']


def _length(spans):
    return sum(end - start for start, end in spans)


class FakeFfmpeg:
    """Stands in for every ffmpeg/ffprobe process the encoder starts."""

    def __init__(self):
        self.encodes = []  # one command per launched encode
        self.concats = []
        self.concat_lists = []
        self.concat_ok = True
        self.stop_at = []  # source second each successive encode is stopped at
        self.finalised = True  # False: ffmpeg was SIGKILLed before the trailer
        self.on_encode = None

    def popen(self, command, **_kwargs):
        self.encodes.append(command)
        start = float(command[command.index('-ss') + 1]) if '-ss' in command else 0.0
        stop_at = self.stop_at.pop(0) if self.stop_at else None
        end = SOURCE_SECONDS if stop_at is None else stop_at
        _write_media(command[-1], [[start, end]], finalised=stop_at is None or self.finalised)
        fake = self

        class Process:
            returncode = None

            def __init__(self):
                self.stdout = self._lines()

            def _lines(self):
                yield f'out_time_ms={int((end - start) * 1_000_000)}\n'
                if fake.on_encode:
                    fake.on_encode()
                self.returncode = 0 if stop_at is None else 255

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                return self.returncode

            def terminate(self):
                self.returncode = 255

            kill = terminate

        return Process()

    def run(self, command, **_kwargs):
        if command[0] == 'ffmpeg':
            return self._concat(command)
        document = json.loads(Path(command[-1]).read_text())
        real_length = _length(document['spans'])
        entries = command[command.index('-show_entries') + 1]
        if 'packet=' in entries:
            out = f'{real_length - 1},1.0\n'
        elif 'format=' in entries:
            # The Matroska header of a killed encode still announces the full
            # length of the source.
            out = f"{real_length if document['finalised'] else SOURCE_SECONDS}\n"
        else:
            tags = {'DURATION': f'00:00:{real_length:012.9f}'} if real_length < 60 else {
                'DURATION': f'00:01:{real_length - 60:012.9f}'}
            stream = {'tags': tags} if document['finalised'] else {}
            out = json.dumps({'streams': [stream]})
        return SimpleNamespace(returncode=0, stdout=out, stderr='')

    def _concat(self, command):
        self.concats.append(command)
        listing = Path(command[command.index('-i') + 1]).read_text()
        self.concat_lists.append(listing)
        if not self.concat_ok:
            Path(command[-1]).write_text('half-written')
            return SimpleNamespace(returncode=1, stdout='', stderr='boom')
        spans = []
        for line in listing.splitlines():
            if line.startswith('file '):
                spans += _spans(line[len("file '"):-1])
        _write_media(command[-1], spans)
        return SimpleNamespace(returncode=0, stdout='', stderr='')


@pytest.fixture
def ffmpeg(monkeypatch):
    fake = FakeFfmpeg()
    monkeypatch.setattr(svc.subprocess, 'Popen', fake.popen)
    monkeypatch.setattr(svc.subprocess, 'run', fake.run)
    monkeypatch.setattr(svc, '_probe_height', lambda _: 2160)
    monkeypatch.setattr(svc, '_probe_width', lambda _: 3840)
    monkeypatch.setattr(svc, '_probe_duration_seconds', lambda _: SOURCE_SECONDS)
    monkeypatch.setattr(svc, '_encoder_available', lambda _: False)
    monkeypatch.setattr(svc, 'is_hdr_video', lambda _: False)
    monkeypatch.setattr(svc, '_probe_audio_streams', lambda _: [])
    monkeypatch.setattr(svc, '_probe_subtitle_codecs', lambda _: [])
    monkeypatch.setattr(svc, '_encoded_output_passes_size_floor', lambda *_a: (True, None))
    return fake


@pytest.fixture
def encode(tmp_path):
    source = tmp_path / 'movie.mkv'
    source.write_text('source')
    settings = SimpleNamespace(
        bitrate_mbps=8,
        workspace_root=str(tmp_path / 'ws'),
        profile_snapshot_json=json.dumps({'container': 'mkv', 'target_resolution': 1080, 'codec': 'h264'}),
    )

    def run(job_id=1, **kwargs):
        return svc.optimize_video(str(source), settings, job_id=job_id, **kwargs)

    run.workspace = tmp_path / 'ws' / '1'
    return run


def _seek(command):
    return float(command[command.index('-ss') + 1])


def _pause_at(ffmpeg, encode, second, **kwargs):
    ffmpeg.stop_at = [second]
    ffmpeg.on_encode = lambda: svc.stop_active_ffmpeg(1)
    metrics = encode(**kwargs)
    ffmpeg.on_encode = None
    assert metrics.status == 'cancelled'


# --- pausing more than once ------------------------------------------------


# The short second stretch loses too little for the final duration check to notice.
@pytest.mark.parametrize('second_pause', [70.0, 41.5])
def test_pausing_twice_keeps_every_part_of_the_film(ffmpeg, encode, second_pause):
    # The position the job reports trails or leads what reached the disk.
    _pause_at(ffmpeg, encode, 40.0)
    _pause_at(ffmpeg, encode, second_pause, resume_position_seconds=38.5)
    metrics = encode(resume_position_seconds=second_pause + 0.5)

    assert metrics.status == 'complete'
    assert [_seek(command) for command in ffmpeg.encodes[1:]] == [40.0, second_pause]
    assert _spans(metrics.output_path) == [[0.0, 40.0], [40.0, second_pause], [second_pause, 100.0]]


def test_resume_uses_the_real_length_of_an_encode_that_was_killed(ffmpeg, encode):
    """A killed encode has no trailer and its header claims the source's length."""
    ffmpeg.finalised = False
    _pause_at(ffmpeg, encode, 40.0)
    metrics = encode(resume_position_seconds=40.0)

    assert metrics.status == 'complete'
    assert _seek(ffmpeg.encodes[1]) == 40.0
    assert _spans(metrics.output_path) == [[0.0, 40.0], [40.0, 100.0]]
    # Without this the second segment is placed after the length in the header.
    assert 'outpoint 40.0' in ffmpeg.concat_lists[-1]


def test_failed_merge_goes_back_to_what_the_first_segment_holds(ffmpeg, encode):
    _pause_at(ffmpeg, encode, 40.0)
    _pause_at(ffmpeg, encode, 70.0, resume_position_seconds=40.0)
    ffmpeg.concat_ok = False
    assert svc.recover_resume_position(encode.workspace, 1) == 40.0
    assert sorted(p.name for p in encode.workspace.iterdir()) == ['output.partial.mkv', 'output.resume.mkv']


def test_unreadable_partial_restarts_from_the_beginning(ffmpeg, encode, monkeypatch):
    _pause_at(ffmpeg, encode, 40.0)
    monkeypatch.setattr(svc, '_probe_encoded_end', lambda _path: None)
    metrics = encode(resume_position_seconds=40.0)

    assert '-ss' not in ffmpeg.encodes[1]
    assert _spans(metrics.output_path) == [[0.0, 100.0]]


def test_pause_before_a_resumed_encode_reports_progress_keeps_the_position(ffmpeg, encode, monkeypatch):
    _pause_at(ffmpeg, encode, 40.0)
    seen = []
    real_popen = ffmpeg.popen

    def popen(command, **kwargs):
        seen.append(svc.get_active_position(1))  # ffmpeg has not started yet
        return real_popen(command, **kwargs)

    monkeypatch.setattr(svc.subprocess, 'Popen', popen)
    encode(resume_position_seconds=40.0)
    assert seen == [40.0]
    assert svc.get_active_position(1) is None


def test_resume_job_finds_saved_progress_that_was_never_reported(monkeypatch):
    monkeypatch.setattr(svc, 'recover_resume_position', lambda *_a: 33.0)
    with SessionLocal() as db:
        db.query(Job).delete()
        db.add(Job(input_path='/media/a.mkv', status='paused'))
        db.commit()
        job = job_service.resume_job(db, db.query(Job).one().id)
        assert (job.status, job.resume_position_seconds) == ('queued', 33.0)


# --- joining segments ------------------------------------------------------


def test_joining_segments_keeps_all_tracks_chapters_and_flags(ffmpeg, tmp_path, monkeypatch):
    partial, resume = tmp_path / 'output.partial.mkv', tmp_path / 'output.resume.mkv'
    _write_media(partial, [[0.0, 40.0]])
    _write_media(resume, [[40.0, 100.0]])
    monkeypatch.setattr(svc, '_disposition_args', lambda _path: ['-disposition:s:1', 'forced'])

    assert svc._concat_partial_and_resume(tmp_path, partial, resume, tmp_path / 'out.mkv', 1)

    command = ffmpeg.concats[0]
    maps = [command[i + 1] for i, arg in enumerate(command) if arg == '-map']
    assert maps == ['0:v', '0:a?', '0:s?', '0:t?']
    # The concat demuxer drops these; they come from the first segment instead.
    assert [command[i + 1] for i, arg in enumerate(command) if arg == '-i'] == [
        str(tmp_path / 'concat_list.txt'), str(partial),
    ]
    assert command[command.index('-map_metadata') + 1] == '1'
    assert command[command.index('-map_chapters') + 1] == '1'
    assert command[command.index('-disposition:s:1') + 1] == 'forced'


def test_disposition_args_number_streams_per_type(monkeypatch):
    streams = [
        {'codec_type': 'video', 'disposition': {'default': 0}},
        {'codec_type': 'audio', 'disposition': {'default': 1}},
        {'codec_type': 'subtitle', 'disposition': {'default': 0, 'forced': 0}},
        {'codec_type': 'subtitle', 'disposition': {'default': 1, 'forced': 1}},
        {'codec_type': 'attachment', 'disposition': {'default': 0}},
    ]
    monkeypatch.setattr(svc.subprocess, 'run', lambda *_a, **_k: SimpleNamespace(
        returncode=0, stdout=json.dumps({'streams': streams}), stderr=''))
    assert svc._disposition_args(Path('x.mkv')) == [
        '-disposition:v:0', '0', '-disposition:a:0', 'default',
        '-disposition:s:0', '0', '-disposition:s:1', 'default+forced',
    ]


def test_resumed_segment_does_not_repeat_copied_audio(ffmpeg):
    """Seeking lands on the keyframe before the cut; copied tracks must not restart there."""
    selection = svc.EncoderSelection(codec='h264', encoder='libx264', use_qsv=False)
    command = svc._build_resume_command('/in.mkv', 40.0, '/out.mkv', {'container': 'mkv'}, selection)
    assert command[command.index('-copypriorss') + 1] == '0'
    assert command.index('-copypriorss') > command.index('-i')


# --- stopping --------------------------------------------------------------


@pytest.fixture
def qsv(monkeypatch):
    monkeypatch.setattr(svc, '_encoder_available', lambda name: name in {'h264_qsv', 'h264_vaapi'})
    monkeypatch.setattr(svc, '_select_encoder', lambda _p: svc.EncoderSelection(
        codec='h264', encoder='h264_qsv', use_qsv=True))


def test_stopping_an_encode_does_not_start_the_encoder_fallbacks(ffmpeg, encode, qsv, caplog):
    """The status is committed after ffmpeg dies, so the database still says 'running'."""
    ffmpeg.stop_at = [40.0]
    ffmpeg.on_encode = lambda: svc.stop_active_ffmpeg(1)

    metrics = encode(should_cancel=lambda: False)

    assert metrics.status == 'cancelled'
    assert metrics.error_message is None
    assert metrics.used_fallback is False
    assert len(ffmpeg.encodes) == 1
    assert _spans(encode.workspace / 'output.partial.mkv') == [[0.0, 40.0]]
    assert 'exited with return code' not in caplog.text
    assert 'failed' not in caplog.text


def test_encoder_fallback_still_runs_for_a_real_failure(ffmpeg, encode, qsv):
    ffmpeg.stop_at = [40.0]
    metrics = encode(should_cancel=lambda: False)
    assert metrics.status == 'complete'
    assert metrics.fallback_reason == 'qsv_failed_vaapi_fallback'


def test_stop_before_ffmpeg_launches_is_not_a_missing_binary(ffmpeg, encode, caplog):
    metrics = encode(encoder_selected_callback=lambda *_a: svc.stop_active_ffmpeg(1))
    assert ffmpeg.encodes == []
    assert (metrics.status, metrics.error_message) == ('cancelled', None)
    assert 'could not be launched' not in caplog.text


def test_missing_ffmpeg_is_still_reported(ffmpeg, encode, monkeypatch):
    def missing(*_a, **_k):
        raise FileNotFoundError('ffmpeg')

    monkeypatch.setattr(svc.subprocess, 'Popen', missing)
    assert encode().error_message == 'ffmpeg_unavailable'


def test_stop_request_does_not_leak_into_the_next_run(ffmpeg, encode):
    svc.stop_active_ffmpeg(1)  # nothing running
    _pause_at(ffmpeg, encode, 40.0)
    svc.stop_active_ffmpeg(1)  # finished
    assert encode().status == 'complete'
    assert svc._ACTIVE_RUNS == {}


def test_stop_flag_is_cleared_when_the_encode_raises(ffmpeg, encode):
    def explode(*_a):
        raise RuntimeError('db went away')

    with pytest.raises(RuntimeError):
        encode(encoder_selected_callback=explode)
    assert svc._ACTIVE_RUNS == {}


# --- worker and API --------------------------------------------------------


def _running_job(tmp_path, status='queued'):
    with SessionLocal() as db:
        db.query(Job).delete()
        db.query(Settings).delete()
        db.add(Settings(workspace_root=str(tmp_path / 'ws')))
        db.add(Job(input_path='/media/a.mkv', status=status))
        db.commit()
        return db.query(Job).one().id


@pytest.fixture
def worker(monkeypatch):
    queue.stop_event.clear()
    monkeypatch.setattr(queue, '_publish_job', lambda *_a, **_k: None)
    monkeypatch.setattr(queue, 'preflight_job', lambda *_a: True)
    terminal = []
    monkeypatch.setattr(queue, 'handle_job_terminal_state', lambda _id, status: terminal.append(status))
    return terminal


@pytest.mark.parametrize('status', ['paused', 'queued'])
def test_worker_waits_for_the_status_of_whoever_stopped_it(worker, monkeypatch, tmp_path, status):
    """ffmpeg can be dead, and the worker done, before the caller commits."""
    job_id = _running_job(tmp_path)

    def commit_late():
        time.sleep(0.3)
        with SessionLocal() as db:
            db.get(Job, job_id).status = status
            db.commit()

    caller = threading.Thread(target=commit_late)

    def stopped_encode(*_a, **_k):
        caller.start()
        return OptimizationMetrics(input_path='', output_path='', status='cancelled', stop_requested=True)

    monkeypatch.setattr(queue, 'optimize_video', stopped_encode)
    queue._process_job(job_id)
    caller.join()

    assert worker == []
    with SessionLocal() as db:
        job = db.get(Job, job_id)
        assert (job.status, job.completed_at) == (status, None)


@pytest.mark.parametrize('action, expected', [
    (job_service.pause_job, 'paused'),
    (job_service.abort_job, 'aborting'),
    (lambda db, _id: job_service.abort_all_jobs(db), 'cancelled'),
])
def test_status_is_committed_before_ffmpeg_is_stopped(monkeypatch, tmp_path, action, expected):
    job_id = _running_job(tmp_path, status='running')
    seen = []

    def stop(_job_id):
        with SessionLocal() as other:
            seen.append(other.get(Job, job_id).status)

    monkeypatch.setattr(svc, 'stop_active_ffmpeg', stop)
    with SessionLocal() as db:
        action(db, job_id)
    assert seen == [expected]

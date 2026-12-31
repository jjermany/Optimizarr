"""Pause, resume and stop behaviour of the encoder, driven through fake ffmpeg processes.

The fakes work at the process level. Each "media file" is a small JSON document
listing which source seconds it holds, so a test can state exactly which parts
of the film ended up in the committed output.
"""
from datetime import datetime
import json
from pathlib import Path
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from app.core.database import SessionLocal
from app.models.job import Job
from app.models.library import Library, LibraryProfile, SchedulePolicyEnum
from app.models.settings import Settings
from app.services import job_service, optimization_service as svc, recovery_service
from app.services.optimization_service import OptimizationMetrics
from app.workers import queue

SOURCE_SECONDS = 100.0


def _write_media(path, spans, finalised=True, layout=None):
    Path(path).write_text(json.dumps({'spans': spans, 'finalised': finalised, 'layout': layout}))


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
        self.broken_encoders = set()  # these stop halfway with an error
        self.probe_fails = False  # ffprobe times out on every saved encode
        self.on_concat = None

    def popen(self, command, **_kwargs):
        self.encodes.append(command)
        start = float(command[command.index('-ss') + 1]) if '-ss' in command else 0.0
        stop_at = self.stop_at.pop(0) if self.stop_at else None
        encoder = command[command.index('-c:v') + 1]
        broken = encoder in self.broken_encoders
        end = SOURCE_SECONDS if stop_at is None else stop_at
        layout = [encoder, *(command[command.index('-vf') + 1:command.index('-vf') + 2] if '-vf' in command else [])]
        _write_media(command[-1], [[start, end]], stop_at is None or self.finalised, layout)
        fake = self

        class Process:
            returncode = None

            def __init__(self):
                self.stdout = self._lines()

            def _lines(self):
                yield f'out_time_ms={int((end - start) * 1_000_000)}\n'
                if fake.on_encode:
                    fake.on_encode()
                self.returncode = 1 if broken else 0 if stop_at is None else 255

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
            return self._close(command) if '-bsf:v' in command else self._concat(command)
        if self.probe_fails:
            raise subprocess.TimeoutExpired(cmd='ffprobe', timeout=60)
        try:
            document = json.loads(Path(command[-1]).read_text())
        except ValueError:
            return SimpleNamespace(returncode=1, stdout='', stderr='Invalid data found when processing input')
        real_length = _length(document['spans'])
        entries = command[command.index('-show_entries') + 1]
        if 'packet=' in entries:
            seconds = [float(second) for second in range(int(real_length))]
            rows = [f'{second},{min(1.0, real_length - second)}' for second in seconds]
            if not document['finalised']:
                # The frame after two that were reordered behind it and never written.
                rows.append(f'{real_length + 2},1.0')
            out = '\n'.join(rows)
        elif 'format=' in entries:
            # The Matroska header of a killed encode still announces the full
            # length of the source.
            out = f"{real_length if document['finalised'] else SOURCE_SECONDS}\n"
        elif 'codec_name' in entries:
            out = json.dumps({'streams': [{'codec_type': 'video', 'codec_name': str(document['layout'])}]})
        else:
            minutes, seconds = divmod(real_length, 60)
            tags = {'DURATION': f'00:{int(minutes):02d}:{seconds:012.9f}'}
            out = json.dumps({'streams': [{'tags': tags} if document['finalised'] else {}]})
        return SimpleNamespace(returncode=0, stdout=out, stderr='')

    def _close(self, command):
        document = json.loads(Path(command[command.index('-i') + 1]).read_text())
        assert command[command.index('-bsf:v') + 1] == f"noise=drop=gte(n\\,{int(_length(document['spans']))})"
        _write_media(command[-1], document['spans'], True, document['layout'])
        return SimpleNamespace(returncode=0, stdout='', stderr='')

    def _concat(self, command):
        self.concats.append(command)
        listing = Path(command[command.index('-i') + 1]).read_text()
        self.concat_lists.append(listing)
        if not self.concat_ok:
            Path(command[-1]).write_text('half-written')
            return SimpleNamespace(returncode=1, stdout='', stderr='boom')
        spans, layout, files = [], None, []
        for line in listing.splitlines():
            if line.startswith('file '):
                files.append([line[len("file '"):-1], None])
            elif line.startswith('outpoint '):
                files[-1][1] = float(line.split()[1])
        for name, outpoint in files:
            document = json.loads(Path(name).read_text())
            layout = layout or document['layout']
            left = float('inf') if outpoint is None else outpoint
            for start, end in document['spans']:
                if left > 0:
                    spans.append([start, min(end, start + left)])
                    left -= end - start
        _write_media(command[-1], spans, True, layout)
        if self.on_concat:
            self.on_concat()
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
    monkeypatch.setattr(svc, '_PROBE_RETRY_WAIT_SECS', 0)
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
    run.settings = settings
    run.source = source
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
    # Without this a subtitle that outlasts the video would push the second segment back.
    assert ffmpeg.concat_lists[-1].splitlines()[1] == 'outpoint 40.0'


def test_failed_merge_goes_back_to_what_the_first_segment_holds(ffmpeg, encode):
    _pause_at(ffmpeg, encode, 40.0)
    _pause_at(ffmpeg, encode, 70.0, resume_position_seconds=40.0)
    ffmpeg.concat_ok = False
    assert svc.recover_resume_position(encode.workspace, 1) == 40.0
    assert sorted(p.name for p in encode.workspace.iterdir()) == [
        'encode_state.json', 'output.partial.mkv', 'output.resume.mkv']


def test_unreadable_partial_restarts_from_the_beginning(ffmpeg, encode):
    _pause_at(ffmpeg, encode, 40.0)
    (encode.workspace / 'output.partial.mkv').write_text('garbage')
    metrics = encode(resume_position_seconds=40.0)

    assert '-ss' not in ffmpeg.encodes[1]
    assert _spans(metrics.output_path) == [[0.0, 100.0]]


def test_failing_ffprobe_does_not_cost_the_saved_progress(ffmpeg, encode):
    _pause_at(ffmpeg, encode, 40.0)
    ffmpeg.probe_fails = True
    metrics = encode(resume_position_seconds=40.0)

    assert (metrics.status, metrics.skipped_reason) == ('failed', 'progress_probe_failed')
    assert len(ffmpeg.encodes) == 1
    position = svc.saved_resume_position(encode.workspace)
    assert position == svc.UNMEASURED_RESUME_POSITION

    ffmpeg.probe_fails = False
    metrics = encode(resume_position_seconds=position)
    assert _spans(metrics.output_path) == [[0.0, 40.0], [40.0, 100.0]]


# --- segments that do not belong together ----------------------------------


@pytest.mark.parametrize('change', [
    {'target_resolution': 720}, {'codec': 'hevc'}, {'speed_preset': 'slow'}, {'crf': 30, 'bitrate_mode': 'crf'},
    {'audio_mode': 'aac'},
])
def test_changed_settings_start_over_instead_of_mixing(ffmpeg, encode, change):
    _pause_at(ffmpeg, encode, 40.0)
    encode.settings.profile_snapshot_json = json.dumps(
        {**json.loads(encode.settings.profile_snapshot_json), **change})
    metrics = encode(resume_position_seconds=40.0)

    assert metrics.status == 'complete'
    assert ffmpeg.concats == []
    assert _spans(metrics.output_path) == [[0.0, 100.0]]


def test_settings_that_do_not_touch_the_output_keep_the_progress(ffmpeg, encode):
    _pause_at(ffmpeg, encode, 40.0)
    encode.settings.profile_snapshot_json = json.dumps(
        {**json.loads(encode.settings.profile_snapshot_json), 'schedule_enabled': True})
    assert _spans(encode(resume_position_seconds=40.0).output_path) == [[0.0, 40.0], [40.0, 100.0]]


def test_replaced_source_file_starts_over(ffmpeg, encode):
    _pause_at(ffmpeg, encode, 40.0)
    encode.source.write_text('a different release')
    assert _spans(encode(resume_position_seconds=40.0).output_path) == [[0.0, 100.0]]


def test_partial_without_a_record_starts_over(ffmpeg, encode):
    _pause_at(ffmpeg, encode, 40.0)
    (encode.workspace / 'encode_state.json').unlink()
    assert _spans(encode(resume_position_seconds=40.0).output_path) == [[0.0, 100.0]]


def test_fallback_during_a_resume_starts_over(ffmpeg, encode, qsv):
    _pause_at(ffmpeg, encode, 40.0)
    ffmpeg.broken_encoders = {'h264_qsv'}
    metrics = encode(resume_position_seconds=40.0)

    assert metrics.status == 'complete'
    assert metrics.encoder_used == 'h264_vaapi'
    assert '-ss' not in ffmpeg.encodes[-1]
    assert _spans(metrics.output_path) == [[0.0, 100.0]]


def test_resume_stays_with_the_fallback_that_wrote_the_partial(ffmpeg, encode, qsv):
    ffmpeg.broken_encoders = {'h264_qsv'}
    ffmpeg.stop_at = [5.0, 40.0]
    ffmpeg.on_encode = lambda: len(ffmpeg.encodes) == 2 and svc.stop_active_ffmpeg(1)
    assert encode().status == 'cancelled'
    ffmpeg.on_encode = None

    metrics = encode(resume_position_seconds=40.0)
    assert metrics.encoder_used == 'h264_vaapi'
    assert _spans(metrics.output_path) == [[0.0, 40.0], [40.0, 100.0]]


def test_segments_with_different_streams_are_never_joined(ffmpeg, tmp_path):
    partial, resume = tmp_path / 'output.partial.mkv', tmp_path / 'output.resume.mkv'
    _write_media(partial, [[0.0, 40.0]], layout=['a'])
    _write_media(resume, [[40.0, 100.0]], layout=['b'])
    assert not svc._concat_partial_and_resume(tmp_path, partial, resume, tmp_path / 'out.mkv', 1)
    assert ffmpeg.concats == []


# --- crashes around a merge ------------------------------------------------


def test_crash_after_the_merge_does_not_merge_the_segment_again(ffmpeg, encode):
    _pause_at(ffmpeg, encode, 40.0)
    _pause_at(ffmpeg, encode, 70.0, resume_position_seconds=40.0)
    leftover = (encode.workspace / 'output.resume.mkv').read_text()
    assert svc.recover_resume_position(encode.workspace, 1) == 70.0
    (encode.workspace / 'output.resume.mkv').write_text(leftover)  # died before deleting it

    metrics = encode(resume_position_seconds=70.0)
    assert _spans(metrics.output_path) == [[0.0, 40.0], [40.0, 70.0], [70.0, 100.0]]


def test_resume_segment_without_its_partial_is_not_used(ffmpeg, encode):
    _pause_at(ffmpeg, encode, 40.0)
    _pause_at(ffmpeg, encode, 70.0, resume_position_seconds=40.0)
    (encode.workspace / 'output.partial.mkv').unlink()

    assert svc.recover_resume_position(encode.workspace, 1) is None
    assert _spans(encode(resume_position_seconds=70.0).output_path) == [[0.0, 100.0]]


def test_half_finished_merge_is_not_taken_for_the_partial(tmp_path):
    (tmp_path / 'output.partial.recovered.mkv').write_text('')
    assert svc._find_partial(tmp_path) is None
    (tmp_path / 'output.partial.mkv').write_text('')
    assert svc._find_partial(tmp_path) == tmp_path / 'output.partial.mkv'


def test_join_that_lost_the_second_segment_is_refused(ffmpeg, tmp_path):
    partial, resume, joined = (tmp_path / name for name in ('output.partial.mkv', 'output.resume.mkv', 'out.mkv'))
    _write_media(partial, [[0.0, 40.0]])
    _write_media(resume, [[40.0, 100.0]])
    ffmpeg.on_concat = lambda: _write_media(joined, [[0.0, 40.0]])
    assert not svc._concat_partial_and_resume(tmp_path, partial, resume, joined, 1)
    assert '-xerror' in ffmpeg.concats[0]


# --- nothing left to encode ------------------------------------------------


@pytest.mark.parametrize('end', [100.0, 99.7])
def test_finished_encode_is_committed_without_encoding_again(ffmpeg, encode, end):
    _pause_at(ffmpeg, encode, end)
    metrics = encode(resume_position_seconds=end)

    assert metrics.status == 'complete'
    assert len(ffmpeg.encodes) == 1
    assert _spans(metrics.output_path) == [[0.0, end]]
    assert not encode.workspace.exists()


def test_restart_during_the_final_join_finishes_the_job(ffmpeg, encode):
    _pause_at(ffmpeg, encode, 40.0)
    ffmpeg.on_concat = lambda: svc.stop_active_ffmpeg(1)
    metrics = encode(resume_position_seconds=40.0)
    assert metrics.status == 'cancelled'
    assert not Path(metrics.output_path).exists()

    ffmpeg.on_concat = None
    metrics = encode(resume_position_seconds=40.0)
    assert metrics.status == 'complete'
    assert len(ffmpeg.encodes) == 2
    assert _spans(metrics.output_path) == [[0.0, 40.0], [40.0, 100.0]]


def test_finished_encode_that_is_rejected_is_not_offered_again(ffmpeg, encode, monkeypatch):
    _pause_at(ffmpeg, encode, 100.0)
    monkeypatch.setattr(svc, '_encoded_output_passes_size_floor', lambda *_a: (False, 'too small'))
    assert encode(resume_position_seconds=100.0).status == 'failed'
    assert svc.saved_resume_position(encode.workspace) is None


def test_stop_while_copying_to_the_library_leaves_no_output(tmp_path, monkeypatch):
    partial, final = tmp_path / 'partial.mkv', tmp_path / 'library' / 'film.mkv'
    partial.write_text('film')
    monkeypatch.setattr(svc, '_is_same_filesystem', lambda *_a: False)
    assert svc._commit_output_file(partial, final, 1, lambda: True) is False
    assert partial.exists() and list(final.parent.iterdir()) == []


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

    def stop(_job_id, **_kwargs):
        with SessionLocal() as other:
            seen.append(other.get(Job, job_id).status)

    monkeypatch.setattr(svc, 'stop_active_ffmpeg', stop)
    monkeypatch.setattr(svc, 'get_active_run', lambda _id: svc.ActiveRun())
    with SessionLocal() as db:
        action(db, job_id)
    assert seen == [expected]


def _add_library_job(status, **fields):
    with SessionLocal() as db:
        for model in (Job, LibraryProfile, Library, Settings):
            db.query(model).delete()
        db.add(Settings(max_workers=1, **fields))
        library = Library(name='Movies', path='/media/movies', enabled=True)
        db.add(library)
        db.commit()
        db.add(LibraryProfile(
            library_id=library.id, schedule_enabled=True, schedule_start_hour=1, schedule_end_hour=2,
            schedule_policy=SchedulePolicyEnum.pause_current,
        ))
        db.add(Job(input_path='/media/movies/a.mkv', status=status, library_id=library.id))
        db.commit()
        return db.query(Job).one().id


def test_schedule_pause_is_committed_before_ffmpeg_is_stopped(monkeypatch):
    job_id = _add_library_job('running')
    seen = []

    def stop(_job_id):
        with SessionLocal() as other:
            seen.append(other.get(Job, job_id).status)

    monkeypatch.setattr(queue, 'stop_active_ffmpeg', stop)
    with SessionLocal() as db:
        queue._enforce_library_schedule_policies(db, db.query(Settings).one(), datetime(2024, 1, 1, 12))
    assert seen == ['paused_schedule']


def test_schedule_resume_finds_saved_progress_that_was_never_reported(monkeypatch, tmp_path):
    job_id = _add_library_job('paused_schedule', workspace_root=str(tmp_path))
    monkeypatch.setattr(svc, 'recover_resume_position', lambda workspace: 33.0 if workspace.name == str(job_id) else None)
    with SessionLocal() as db:
        queue._enforce_library_schedule_policies(db, db.query(Settings).one(), datetime(2024, 1, 1, 1))
    with SessionLocal() as db:
        job = db.get(Job, job_id)
        assert (job.status, job.resume_position_seconds) == ('queued', 33.0)


def test_manual_start_commits_the_pause_before_ffmpeg_is_stopped(monkeypatch, tmp_path):
    running_id = _running_job(tmp_path, status='running')
    with SessionLocal() as db:
        db.query(Settings).one().max_workers = 1
        db.add(Job(input_path='/media/b.mkv', status='queued'))
        db.commit()
        queued_id = db.query(Job).filter(Job.status == 'queued').one().id
    seen = []

    def stop(_job_id):
        with SessionLocal() as other:
            seen.append(other.get(Job, running_id).status)

    monkeypatch.setattr(queue, 'stop_active_ffmpeg', stop)
    monkeypatch.setattr(queue, 'Thread', lambda **_k: SimpleNamespace(start=lambda: None))
    queue._active_workers[running_id] = object()
    try:
        assert queue.start_queued_job(queued_id, manual=True) == (True, None)
    finally:
        queue._active_workers.clear()
    assert seen == ['paused']


def test_abort_all_leaves_a_run_that_started_meanwhile_alone(monkeypatch, tmp_path):
    job_id = _running_job(tmp_path, status='running')
    old_run, new_run = svc.ActiveRun(), svc.ActiveRun()
    monkeypatch.setitem(svc._ACTIVE_RUNS, job_id, old_run)
    (tmp_path / 'ws' / str(job_id)).mkdir(parents=True)
    real_stop = svc.stop_active_ffmpeg

    def retried_first(stopped_id, **kwargs):
        svc._ACTIVE_RUNS[job_id] = new_run
        with SessionLocal() as other:
            other.get(Job, job_id).status = 'running'
            other.commit()
        return real_stop(stopped_id, **kwargs)

    monkeypatch.setattr(svc, 'stop_active_ffmpeg', retried_first)
    with SessionLocal() as db:
        job_service.abort_all_jobs(db)
    assert not new_run.stop_requested.is_set()
    assert (tmp_path / 'ws' / str(job_id)).exists()


@pytest.mark.parametrize('status', ['paused', 'aborting'])
def test_stop_after_the_commit_records_the_job_as_complete(worker, monkeypatch, tmp_path, status):
    job_id = _running_job(tmp_path)
    output = tmp_path / 'film-out.mkv'

    def committed_then_stopped(*_a, **_k):
        output.write_text('film')
        with SessionLocal() as db:
            db.get(Job, job_id).status = status
            db.commit()
        return OptimizationMetrics(input_path='', output_path=str(output), status='complete', stop_requested=True)

    monkeypatch.setattr(queue, 'optimize_video', committed_then_stopped)
    monkeypatch.setattr(queue, 'trigger_scan_after_job', lambda *_a: None)
    queue._process_job(job_id)
    with SessionLocal() as db:
        assert db.get(Job, job_id).status == 'complete'
    assert worker == ['complete']


# --- workspace cleanup -----------------------------------------------------


def _workspace_with_segments(tmp_path, job_id, position):
    with SessionLocal() as db:
        db.get(Job, job_id).resume_position_seconds = position
        db.commit()
    workspace = tmp_path / 'ws' / str(job_id)
    workspace.mkdir(parents=True)
    (workspace / 'output.resume.mkv').write_text('live')
    return workspace


@pytest.mark.parametrize('position', [40.0, None])
def test_cleanup_leaves_a_workspace_in_use_alone(monkeypatch, tmp_path, position):
    job_id = _running_job(tmp_path)
    workspace = _workspace_with_segments(tmp_path, job_id, position)
    monkeypatch.setattr(recovery_service, '_probe_partial_duration', lambda *_a: pytest.fail('must not touch it'))
    held, done = threading.Event(), threading.Event()

    def run_encode():
        with svc.workspace_lock(workspace):
            held.set()
            done.wait(10)

    encode_thread = threading.Thread(target=run_encode)
    encode_thread.start()
    held.wait(10)
    try:
        with SessionLocal() as db:
            recovery_service.run_workspace_cleanup(db)
    finally:
        done.set()
        encode_thread.join()
    assert (workspace / 'output.resume.mkv').exists()


def test_cleanup_checks_the_status_again_before_touching_a_job(monkeypatch, tmp_path):
    job_id = _running_job(tmp_path)
    workspace = _workspace_with_segments(tmp_path, job_id, 40.0)
    real_lock = svc.workspace_lock

    def started_just_before(path, timeout=None):
        with SessionLocal() as other:
            other.get(Job, job_id).status = 'starting'
            other.commit()
        return real_lock(path, timeout)

    monkeypatch.setattr(svc, 'workspace_lock', started_just_before)
    monkeypatch.setattr(recovery_service, '_probe_partial_duration', lambda *_a: pytest.fail('must not touch it'))
    with SessionLocal() as db:
        recovery_service.run_workspace_cleanup(db)
    assert (workspace / 'output.resume.mkv').exists()


def test_encode_holds_its_workspace(ffmpeg, encode):
    free = []

    def try_to_take():
        with svc.workspace_lock(encode.workspace, 0) as acquired:
            free.append(acquired)

    def from_another_thread():
        thread = threading.Thread(target=try_to_take)
        thread.start()
        thread.join()

    ffmpeg.on_encode = from_another_thread
    encode()
    from_another_thread()
    assert free == [False, True]


# ─────────────────────────────────────────────────────────────────────────────
# Started by hand, despite the library schedule
# ─────────────────────────────────────────────────────────────────────────────

NOON = datetime(2024, 1, 1, 12)  # outside the 01:00-02:00 window of _add_library_job


def _hold_worker(monkeypatch):
    """Workers that are registered but only run when the test says so."""
    worker = SimpleNamespace(start=lambda: None, ident=None, is_alive=lambda: False)
    monkeypatch.setattr(queue, 'Thread', lambda **_k: worker)
    monkeypatch.setattr(queue, 'stop_active_ffmpeg', lambda _job_id: None)
    monkeypatch.setattr(queue, 'get_active_position', lambda _job_id: None)


def _enforce(now=NOON):
    with SessionLocal() as db:
        queue._enforce_library_schedule_policies(db, db.query(Settings).one(), now)


def _set_status(job_id, status):
    with SessionLocal() as db:
        db.get(Job, job_id).status = status
        db.commit()


def _state(job_id):
    with SessionLocal() as db:
        job = db.get(Job, job_id)
        return job.status, job.resume_position_seconds


@pytest.mark.parametrize('saved, expected', [(12.0, 12.0), (None, 33.0)])
def test_resume_of_a_schedule_pause_starts_now_from_the_partial(monkeypatch, tmp_path, saved, expected):
    from app.api.routes import start_job_endpoint

    job_id = _add_library_job('paused_schedule', workspace_root=str(tmp_path))
    with SessionLocal() as db:
        db.get(Job, job_id).resume_position_seconds = saved
        db.commit()
    monkeypatch.setattr(svc, 'recover_resume_position', lambda workspace: 33.0 if workspace.name == str(job_id) else None)
    _hold_worker(monkeypatch)

    with SessionLocal() as db:
        start_job_endpoint(job_id, None, db)

    assert _state(job_id) == ('starting', expected)
    _set_status(job_id, 'running')
    _enforce()
    assert _state(job_id)[0] == 'running'


@pytest.mark.parametrize('manual, expected', [(True, 'running'), (False, 'paused_schedule')])
def test_the_schedule_only_leaves_a_job_started_by_hand_alone(monkeypatch, manual, expected):
    job_id = _add_library_job('queued')
    _hold_worker(monkeypatch)
    # A job the queue started ran inside the window before it closed.
    monkeypatch.setattr(queue, '_library_job_can_start', lambda *_a: True)
    assert queue.start_queued_job(job_id, manual=manual) == (True, None)
    _set_status(job_id, 'running')

    _enforce()

    assert _state(job_id)[0] == expected


@pytest.mark.parametrize('ending', ['complete', 'failed', 'paused', 'aborting', 'exception'])
def test_a_job_that_stops_follows_the_schedule_again(monkeypatch, tmp_path, ending):
    job_id = _add_library_job('queued', workspace_root=str(tmp_path))
    _hold_worker(monkeypatch)
    assert queue.start_queued_job(job_id, manual=True) == (True, None)
    assert queue._manually_started == {job_id}

    def encode(*_args, **_kwargs):
        if ending == 'exception':
            raise RuntimeError('boom')
        if ending in {'paused', 'aborting'}:
            _set_status(job_id, ending)
        return OptimizationMetrics(
            status='failed' if ending == 'failed' else 'complete' if ending == 'complete' else 'cancelled', output_path=None,
        )

    monkeypatch.setattr(queue, 'preflight_job', lambda *_a: True)
    monkeypatch.setattr(queue, 'optimize_video', encode)
    monkeypatch.setattr(queue, '_run_post_terminal_side_effects', lambda _job: None)
    monkeypatch.setattr(queue, 'handle_job_terminal_state', lambda *_a: None)
    queue._process_job(job_id)

    assert queue._manually_started == set()
    _set_status(job_id, 'running')
    _enforce()
    assert _state(job_id)[0] == 'paused_schedule'


def test_a_worker_that_died_no_longer_shields_its_job():
    dead = threading.Thread(target=lambda: None)
    dead.start()
    dead.join()
    queue._active_workers[5] = dead
    queue._manually_started.add(5)
    queue._reap_dead_workers()
    assert queue._manually_started == set()

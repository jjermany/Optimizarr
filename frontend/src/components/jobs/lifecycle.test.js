import { describe, expect, it } from 'vitest';

import {
  NO_DOWNLOAD_ENCODE_NOTE,
  describeEncodeWait,
  fileLifecycle,
  isEncodingAfterNoDownload,
  plainReason,
} from './lifecycle';

const path = '/m/Sonic (2020).mkv';
const job = (status, extra = {}) => ({ id: 11, status, source_path: path, progress_percent: 0, ...extra });
const download = (status, extra = {}) => ({ id: 5, status, source_file_path: path, progress_percent: 0, ...extra });
const strip = (life) => life.steps.map((step) => `${step.label}:${step.state}${step.text ? `(${step.text})` : ''}`).join(' ');
const keys = (life) => life.actions.map((action) => action.key);

describe('fileLifecycle for a download', () => {
  it.each([
    ['pending', 'waiting', 'Search:waiting(waiting) Download:upcoming Import:upcoming Done:upcoming', ['remove']],
    ['searching', 'working', 'Search:current Download:upcoming Import:upcoming Done:upcoming', ['stop', 'retry']],
    ['checking', 'working', 'Search:done Download:current Import:upcoming Done:upcoming', ['stop', 'retry']],
    ['queued', 'waiting', 'Search:done Download:waiting(waiting) Import:upcoming Done:upcoming', ['stop', 'retry']],
    ['paused', 'waiting', 'Search:done Download:paused(paused) Import:upcoming Done:upcoming', ['stop', 'retry']],
    ['stalled', 'waiting', 'Search:done Download:paused(stalled) Import:upcoming Done:upcoming', ['stop', 'retry']],
    ['downloading', 'working', 'Search:done Download:current Import:upcoming Done:upcoming', ['stop', 'retry']],
    ['repairing', 'working', 'Search:done Download:current(repairing) Import:upcoming Done:upcoming', ['stop', 'retry']],
    ['unpacking', 'working', 'Search:done Download:current(unpacking) Import:upcoming Done:upcoming', ['stop', 'retry']],
    ['moving', 'working', 'Search:done Download:current(moving) Import:upcoming Done:upcoming', ['stop', 'retry']],
    ['importing', 'working', 'Search:done Download:done Import:current Done:upcoming', ['stop', 'retry']],
    ['needs_review', 'attention', 'Search:done Download:done Import:attention(review) Done:upcoming', ['review', 'remove']],
    ['timed_out', 'attention', 'Search:done Download:failed(timed out) Import:upcoming Done:upcoming', ['retry', 'remove']],
    ['complete', 'history', 'Search:done Download:done Import:done Done:done', ['remove']],
    ['file_deleted', 'history', 'Search:done Download:done Import:done Done:stopped(file deleted)', ['retry', 'remove']],
  ])('%s', (status, group, steps, actions) => {
    const life = fileLifecycle({ downloadJob: download(status) });
    expect(life.group).toBe(group);
    expect(strip(life)).toBe(steps);
    expect(keys(life)).toEqual(actions);
  });

  it('can pause and resume a download once it is in the client', () => {
    const inClient = { download_hash: 'abc', client_type: 'sabnzbd' };
    for (const status of ['queued', 'downloading', 'stalled']) {
      expect(keys(fileLifecycle({ downloadJob: download(status, inClient) })), status).toEqual(['pause', 'stop', 'retry']);
    }
    const paused = fileLifecycle({ downloadJob: download('paused', inClient) });
    expect(keys(paused)).toEqual(['resume', 'stop', 'retry']);
    expect(paused.note.text).toBe('Paused in SABnzbd.');
    for (const status of ['checking', 'repairing', 'unpacking', 'moving', 'importing']) {
      expect(keys(fileLifecycle({ downloadJob: download(status, inClient) })), status).toEqual(['stop', 'retry']);
    }
  });

  it('shows progress, speed, time left, client and indexer while downloading', () => {
    const life = fileLifecycle({
      downloadJob: download('downloading', {
        progress_percent: 58, eta_seconds: 540, download_speed_bps: 11_534_336, client_type: 'qbittorrent', indexer_name: 'IndexerOne',
      }),
    });
    expect(life.progress).toEqual({ percent: 58, tone: 'info' });
    expect(life.detail).toEqual(['11.00 MB/s', '9m 0s left', 'qBittorrent', 'IndexerOne']);
  });

  it('does not claim 0% before the client has reported progress', () => {
    expect(fileLifecycle({ downloadJob: download('downloading') }).progress.percent).toBeNull();
  });

  it('offers to encode when a search the user asked for found nothing', () => {
    const found = download('failed', { error_message: 'No download found', manual_search: true });
    const life = fileLifecycle({ job: job('cancelled'), downloadJob: found });
    expect(strip(life)).toBe('Search:failed(none found) Download:upcoming Import:upcoming Done:upcoming');
    expect(keys(life)).toEqual(['retry', 'encode', 'remove']);
    expect(life.note.text).toMatch(/not being encoded/);
    expect(keys(fileLifecycle({ downloadJob: { ...found, manual_search: false } }))).toEqual(['retry', 'remove']);
  });

  it('puts a failure on the step it happened at', () => {
    const life = fileLifecycle({ downloadJob: download('failed', { release_name: 'Sonic.2020', error_message: 'Torrent error' }) });
    expect(strip(life)).toContain('Download:failed(failed)');
    expect(life.note).toEqual({ tone: 'danger', text: 'Torrent error' });
  });

  it('lets a finished download be retried only while its imported file is known', () => {
    expect(keys(fileLifecycle({ downloadJob: download('complete', { imported_file_path: '/m/x.mkv' }) }))).toEqual(['retry', 'remove']);
  });

  it('says in plain words why a review is needed', () => {
    const review = (reason) => fileLifecycle({ downloadJob: download('needs_review', { review_data: { reasons: [reason] } }) }).note.text;
    expect(review('File import failed: [Errno 28] No space left on device')).toBe('The import failed: no space left on device.');
    expect(review('2 video files require a selection')).toBe('This download has 2 video files; pick the one to import.');
  });
});

describe('fileLifecycle for an encode', () => {
  it.each([
    ['queued', 'waiting', 'Encode:waiting(waiting) Done:upcoming', ['start', 'remove']],
    ['starting', 'working', 'Encode:current(starting) Done:upcoming', ['stop']],
    ['preflight', 'working', 'Encode:current(starting) Done:upcoming', ['stop']],
    ['running', 'working', 'Encode:current Done:upcoming', ['pause', 'stop']],
    ['aborting', 'working', 'Encode:current(stopping) Done:upcoming', ['retry']],
    ['paused', 'waiting', 'Encode:paused(paused) Done:upcoming', ['resume', 'stop']],
    ['paused_schedule', 'waiting', 'Encode:paused(paused) Done:upcoming', ['resume', 'stop']],
    ['interrupted', 'attention', 'Encode:attention(interrupted) Done:upcoming', ['retry', 'remove']],
    ['failed', 'attention', 'Encode:failed(failed) Done:upcoming', ['retry', 'remove']],
    ['cancelled', 'history', 'Encode:stopped(stopped) Done:upcoming', ['retry', 'remove']],
    ['skipped', 'history', 'Encode:skipped(skipped) Done:upcoming', ['remove']],
    ['complete', 'history', 'Encode:done Done:done', ['remove']],
  ])('%s', (status, group, steps, actions) => {
    const life = fileLifecycle({ job: job(status) });
    expect(life.group).toBe(group);
    expect(strip(life)).toBe(steps);
    expect(keys(life)).toEqual(actions);
  });

  it('explains a pause made by the schedule, and that Resume runs it anyway', () => {
    const life = fileLifecycle({ job: job('paused_schedule') });
    expect(life.note.text).toMatch(/resumes by itself/);
    expect(life.actions[0]).toMatchObject({ key: 'resume', label: 'Resume', title: expect.stringMatching(/now.*despite the schedule/) });
  });

  it('shows the search first for a queued file in a download library', () => {
    const life = fileLifecycle({ job: job('queued'), downloadEnabled: true });
    expect(strip(life)).toBe('Search:waiting(waiting) Download:upcoming Import:upcoming Done:upcoming');
    expect(keys(life)).toEqual(['remove']);
  });

  it('marks the search as "none found" when it fell back to encoding', () => {
    const life = fileLifecycle({ job: job('running'), downloadJob: download('waiting_encode'), downloadEnabled: true });
    expect(strip(life)).toBe('Search:skipped(none found) Encode:current Done:upcoming');
    expect(life.note.text).toBe(NO_DOWNLOAD_ENCODE_NOTE);
    expect(strip(fileLifecycle({ job: job('complete'), downloadJob: download('fallback_queued') })))
      .toBe('Search:skipped(none found) Encode:done Done:done');
  });

  it('says why a file that fell back to encoding is still waiting', () => {
    const wait = { tone: 'warn', text: 'On hold: Outside library schedule window' };
    const life = fileLifecycle({ job: job('queued'), downloadJob: download('waiting_encode'), downloadEnabled: true, wait });
    expect(life.note.text).toBe(`${NO_DOWNLOAD_ENCODE_NOTE} ${wait.text}`);
    expect(keys(life)).toEqual(['retry', 'remove']);
    expect(fileLifecycle({ downloadJob: download('waiting_encode') }).note.text).toMatch(/within a minute/);
  });
});

describe('which record a file follows', () => {
  const route = (jobRecord, downloadRecord) => fileLifecycle({ job: jobRecord, downloadJob: downloadRecord }).route;

  it('follows the search after the user stopped the encode', () => {
    expect(route(job('cancelled'), download('pending'))).toBe('download');
    expect(route(job('queued'), download('downloading'))).toBe('download');
  });

  it('follows a running encode over a download that is being closed', () => {
    expect(route(job('running'), download('downloading'))).toBe('encode');
  });

  it('follows the encode when the fallback ended', () => {
    const closed = download('failed', { error_message: 'Fallback encode cancelled', completed_at: '2026-01-02T00:00:00Z' });
    expect(route(job('cancelled', { completed_at: '2026-01-01T00:00:00Z' }), closed)).toBe('encode');
    expect(fileLifecycle({ job: job('cancelled'), downloadJob: closed }).group).toBe('history');
  });

  it('follows whichever ended last', () => {
    const older = { completed_at: '2026-01-01T00:00:00Z' };
    const newer = { completed_at: '2026-01-02T00:00:00Z' };
    expect(route(job('failed', newer), download('failed', older))).toBe('encode');
    expect(route(job('cancelled', older), download('failed', newer))).toBe('download');
  });
});

describe('describeEncodeWait', () => {
  const worker = { manager_alive: true, workers_allowed: true, hold_reasons: {}, active_job_ids: [] };

  it('only speaks about queued encodes', () => {
    expect(describeEncodeWait(job('running'), worker)).toBeNull();
  });

  it.each([
    [{ hold_reasons: { 11: 'Outside library schedule window (01:00-06:00)' } }, 'warn', 'On hold: Outside library schedule window (01:00-06:00)'],
    [{ queue_paused: true }, 'warn', 'Waiting: new jobs are paused.'],
    [{ workers_allowed: false }, 'warn', 'Waiting: the optimizer is disabled in Settings.'],
    [{ active_job_ids: [99] }, 'info', 'Waiting for a free worker (1 busy)'],
    [{ manager_alive: false }, 'info', 'Waiting to start'],
    [{}, 'info', 'Starting shortly'],
  ])('%o', (status, tone, text) => {
    expect(describeEncodeWait(job('queued'), { ...worker, ...status })).toEqual({ tone, text });
  });
});

describe('isEncodingAfterNoDownload', () => {
  it('is true only while an encode stands in for a download', () => {
    expect(isEncodingAfterNoDownload(job('running'), download('waiting_encode'))).toBe(true);
    expect(isEncodingAfterNoDownload(job('running'), undefined)).toBe(false);
    expect(isEncodingAfterNoDownload(job('queued'), download('searching'))).toBe(false);
    expect(isEncodingAfterNoDownload(job('cancelled'), download('waiting_encode'))).toBe(false);
  });
});

describe('plainReason', () => {
  it('passes unknown reasons through and unwraps import errors', () => {
    expect(plainReason('Something else')).toBe('Something else');
    expect(plainReason('Manual import review required: File import failed: [Errno 13] Permission denied')).toBe('The import failed: permission denied.');
    expect(plainReason('Actual video resolution is 1280x720; expected the 1080p target box')).toBe('The video is 1280x720, but this library wants 1080p.');
  });
});

import { describe, expect, it } from 'vitest';

import { reconcileQueueState } from '../../lib/appUtils';
import { buildFileRows, rowMatchesSearch } from './fileRows';

const episode = (code) => `/tv/Severance (2022)/Season 01/Severance (2022) - ${code}.mkv`;
const job = (id, status, source_path, extra = {}) => ({ id, status, source_path, library_id: 1, ...extra });
const download = (id, status, source_file_path, extra = {}) => ({ id, status, source_file_path, library_id: 1, ...extra });
const list = (rows) => [...rows.values()];

describe('buildFileRows', () => {
  it('joins the encode and the download of a file into one row', () => {
    const rows = list(buildFileRows(
      [job(1, 'cancelled', 'C:\\Media\\Movie.mkv')],
      [download(2, 'searching', 'c:/media/movie.mkv')],
    ));
    expect(rows).toHaveLength(1);
    expect(rows[0]).toMatchObject({ route: 'download', group: 'working', jobIds: [1], downloadIds: [2], activeJobIds: [], activeDownloadIds: [2] });
  });

  it('keeps every episode of a show', () => {
    const rows = list(buildFileRows(
      [job(1, 'running', episode('S01E01'))],
      [download(2, 'waiting_encode', episode('S01E02')), download(3, 'waiting_encode', episode('S01E03'))],
    ));
    expect(rows.map((row) => row.group)).toEqual(['working', 'waiting', 'waiting']);
  });

  it('uses the record that is still going, then the latest', () => {
    const path = '/m/a.mkv';
    const [row] = list(buildFileRows([
      job(3, 'complete', path, { completed_at: '2026-01-03T00:00:00Z' }),
      job(4, 'queued', path),
      job(5, 'running', path),
    ], []));
    expect(row.job.id).toBe(5);
    const [ended] = list(buildFileRows([
      job(3, 'failed', path, { completed_at: '2026-01-01T00:00:00Z' }),
      job(4, 'complete', path, { completed_at: '2026-01-03T00:00:00Z' }),
    ], []));
    expect(ended.job.id).toBe(4);
  });

  it('puts a download on the row of the encode that replaced it, even for another copy', () => {
    const rows = list(buildFileRows(
      [job(1, 'running', '/m/Movie 4K.mkv')],
      [download(2, 'waiting_encode', '/m/Movie Remux.mkv', { encode_job_id: 1 })],
    ));
    expect(rows).toHaveLength(1);
    expect(rows[0].downloadJob.id).toBe(2);
  });

  it('hides a placeholder encode of a finished download, and a closed download without its encode', () => {
    expect(list(buildFileRows([job(1, 'queued', '/m/a.mkv')], [download(2, 'complete', '/m/a.mkv')]))[0].group).toBe('history');
    expect(list(buildFileRows([], [download(2, 'fallback_queued', '/m/a.mkv')]))).toEqual([]);
  });

  it('shows an encode that was queued again after its download was closed', () => {
    const [row] = list(buildFileRows([job(1, 'queued', '/m/a.mkv')], [download(2, 'fallback_queued', '/m/a.mkv')]));
    expect(row).toMatchObject({ route: 'encode', group: 'waiting' });
  });

  it('keeps the row object across a refresh that changed nothing about the file', () => {
    const snapshot = (revision, percent) => ({
      type: 'snapshot',
      revision,
      jobs: [job(1, 'running', '/m/a.mkv', { progress_percent: percent }), job(2, 'queued', '/m/b.mkv')],
      downloadJobs: [download(3, 'needs_review', '/m/c.mkv', { review_data: { reasons: ['x'], candidates: [{ path: '/d/c.mkv' }] } })],
    });
    const first = reconcileQueueState(undefined, snapshot(1, 10));
    const firstRows = buildFileRows(first.jobs, first.downloadJobs);

    const same = reconcileQueueState(first, snapshot(2, 10));
    expect(same.jobs).toBe(first.jobs);
    expect(same.downloadJobs).toBe(first.downloadJobs);

    const changed = reconcileQueueState(same, snapshot(3, 11));
    const changedRows = buildFileRows(changed.jobs, changed.downloadJobs, firstRows);
    expect(changedRows.get('/m/a.mkv')).not.toBe(firstRows.get('/m/a.mkv'));
    expect(changedRows.get('/m/b.mkv')).toBe(firstRows.get('/m/b.mkv'));
    expect(changedRows.get('/m/c.mkv')).toBe(firstRows.get('/m/c.mkv'));
  });

  it('still refuses an update that is older than an unchanged snapshot', () => {
    const snapshot = (revision) => ({ type: 'snapshot', revision, jobs: [job(1, 'running', '/m/a.mkv')], downloadJobs: [] });
    const state = reconcileQueueState(reconcileQueueState(undefined, snapshot(1)), snapshot(5));
    const late = reconcileQueueState(state, { type: 'job_update', revision: 3, job: { id: 1, status: 'queued' } });
    expect(late.jobs[0].status).toBe('running');
  });
});

describe('rowMatchesSearch', () => {
  const [row] = list(buildFileRows(
    [job(41, 'failed', '/m/Dune (2021)/Dune (2021).mkv', { error_message: 'No English audio' })],
    [],
  ));

  it.each(['dune', '2021', 'movies', '41', 'failed', 'english audio', ''])('finds a file by "%s"', (search) => {
    expect(rowMatchesSearch(row, search, 'Movies 4K')).toBe(true);
  });

  it('leaves out other files', () => {
    expect(rowMatchesSearch(row, 'arrival', 'Movies 4K')).toBe(false);
  });
});

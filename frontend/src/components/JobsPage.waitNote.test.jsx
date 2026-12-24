import { describe, expect, it } from 'vitest';
import { describeWaitingEncode } from './JobsPage';

const dj = { id: 5, status: 'waiting_encode', encode_job_id: 11, source_file_path: '/m/Sonic.2020.mkv' };

describe('describeWaitingEncode', () => {
  it('ignores rows that are not waiting on an encode', () => {
    expect(describeWaitingEncode({ ...dj, status: 'searching' }, new Map(), new Map(), null)).toBeNull();
  });

  it('warns when no encode job exists', () => {
    const note = describeWaitingEncode(dj, new Map(), new Map(), null);
    expect(note.tone).toBe('warn');
    expect(note.text).toMatch(/No encode job/);
  });

  it('surfaces the worker hold reason for a queued encode', () => {
    const jobs = new Map([[11, { id: 11, status: 'queued' }]]);
    const worker = { hold_reasons: { 11: 'Outside library schedule window (01:00-06:00)' }, active_job_ids: [] };
    expect(describeWaitingEncode(dj, jobs, new Map(), worker).text).toBe(
      'Encode #11 on hold: Outside library schedule window (01:00-06:00)',
    );
  });

  it('offers a resume for a manually paused encode', () => {
    const jobs = new Map([[11, { id: 11, status: 'paused' }]]);
    const note = describeWaitingEncode(dj, jobs, new Map(), null);
    expect(note.text).toBe('Encode #11 is paused.');
    expect(note.resumeJobId).toBe(11);
  });

  it('does not offer a resume for a schedule pause', () => {
    const jobs = new Map([[11, { id: 11, status: 'paused_schedule' }]]);
    const note = describeWaitingEncode(dj, jobs, new Map(), null);
    expect(note.text).toMatch(/paused by the library schedule/);
    expect(note.resumeJobId).toBeUndefined();
  });

  it('falls back to a same-source job when the link is stale', () => {
    const bySource = new Map([[dj.source_file_path, { id: 12, status: 'queued' }]]);
    const worker = { hold_reasons: {}, active_job_ids: [99], workers_allowed: true };
    expect(describeWaitingEncode(dj, new Map(), bySource, worker).text).toMatch(/Encode #12 queued; waiting for a free worker \(1 busy\)/);
  });
});

import { describe, expect, it } from 'vitest';
import { EncodeStoppedButton, describeWaitingEncode, isEncodingAfterNoDownload } from './JobsPage';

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

describe('isEncodingAfterNoDownload', () => {
  const waiting = { id: 5, status: 'waiting_encode' };

  it('is true for an encode that runs because the search found nothing', () => {
    expect(isEncodingAfterNoDownload({ status: 'running' }, waiting)).toBe(true);
    expect(isEncodingAfterNoDownload({ status: 'starting' }, waiting)).toBe(true);
  });

  it('is false for an encode with no download job, or one still being searched', () => {
    expect(isEncodingAfterNoDownload({ status: 'running' }, undefined)).toBe(false);
    expect(isEncodingAfterNoDownload({ status: 'queued' }, { id: 5, status: 'searching' })).toBe(false);
  });

  it('is false once the encode has ended', () => {
    expect(isEncodingAfterNoDownload({ status: 'cancelled' }, waiting)).toBe(false);
  });
});

describe('EncodeStoppedButton', () => {
  const stopped = { id: 7, status: 'failed', manual_search: true };

  it('is offered only for a search the user asked for that found nothing', () => {
    expect(EncodeStoppedButton({ dj: stopped, onEncode: () => {} })).not.toBeNull();
    expect(EncodeStoppedButton({ dj: { ...stopped, manual_search: false }, onEncode: () => {} })).toBeNull();
    expect(EncodeStoppedButton({ dj: { ...stopped, status: 'searching' }, onEncode: () => {} })).toBeNull();
  });
});

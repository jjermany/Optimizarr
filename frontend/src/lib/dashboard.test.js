import { describe, expect, it } from 'vitest';

import { buildAttentionItems, buildNowItems, buildWaitingCounts, formatAgo, itemTitle, lastManualScanAt, reviewReasonText } from './dashboard';

const nowMs = Date.parse('2026-03-10T12:00:00Z');
const hoursAgo = (hours) => new Date(nowMs - hours * 3600000).toISOString();
const movie = (name) => `/media/movies/${name}/${name}.mkv`;
const attention = (state) => buildAttentionItems({ nowMs, ...state });
const keys = (state) => attention(state).map((item) => item.key);
const healthyWorker = { manager_alive: true, last_tick_at: new Date(nowMs - 1000).toISOString() };

describe('reviewReasonText', () => {
  it('puts each backend reason in plain words', () => {
    expect(reviewReasonText('2 video files require a selection')).toBe('The download has 2 video files. Pick the right one.');
    expect(reviewReasonText('The completed release title does not confidently match the source title/year')).toBe('The release name may be for something else.');
    expect(reviewReasonText('The completed release title does not confidently match the source movie edition')).toBe('The release may be a different edition.');
    expect(reviewReasonText('The downloaded video path does not confidently match the source movie edition')).toBe('The video may be a different edition.');
    expect(reviewReasonText('Actual video resolution is 1280x720; expected the 1080p target box')).toBe('The video is 1280x720, but this library wants 1080p.');
    expect(reviewReasonText('File import failed: [Errno 28] No space left on device')).toMatch(/disk is full/);
    expect(reviewReasonText('File import failed: [Errno 5] Input/output error')).toBe('The file could not be copied into the library: Input/output error');
  });

  it('passes an unknown reason through', () => {
    expect(reviewReasonText('Something new')).toBe('Something new');
  });
});

describe('buildAttentionItems', () => {
  it('is empty when all is well', () => {
    expect(attention({
      workerStatus: healthyWorker,
      libraries: [{ enabled: true }],
      jobs: [{ id: 1, status: 'running', source_path: movie('A (2020)') }],
    })).toEqual([]);
  });

  it('reports downloads waiting for a review with their reason', () => {
    const [item] = attention({ downloadJobs: [{
      id: 5, status: 'needs_review', source_file_path: movie('The Gorge (2025)'),
      review_data: { reasons: ['2 video files require a selection'] },
    }] });
    expect(item).toMatchObject({ title: 'The Gorge (2025)', detail: 'The download has 2 video files. Pick the right one.', action: { type: 'review', id: 5 } });
  });

  it('offers a retry for failures of the last day only', () => {
    expect(keys({
      jobs: [
        { id: 1, status: 'failed', source_path: movie('A (2020)'), completed_at: hoursAgo(5) },
        { id: 2, status: 'failed', source_path: movie('B (2020)'), completed_at: hoursAgo(30) },
        { id: 3, status: 'failed', source_path: movie('C (2020)'), completed_at: null },
        { id: 4, status: 'failed', source_path: movie('D (2020)'), completed_at: hoursAgo(1), error_message: 'Aborted by user' },
        { id: 5, status: 'cancelled', source_path: movie('E (2020)'), completed_at: hoursAgo(1) },
      ],
      downloadJobs: [
        { id: 6, status: 'timed_out', source_file_path: movie('F (2020)'), completed_at: hoursAgo(2) },
        { id: 7, status: 'failed', source_file_path: movie('G (2020)'), completed_at: hoursAgo(3) },
      ],
    })).toEqual(['download-6', 'download-7', 'encode-1']);
  });

  it('drops a failure that was replaced or fixed since, and shows a file once', () => {
    const path = movie('A (2020)');
    const failed = { id: 1, status: 'failed', source_path: path, completed_at: hoursAgo(5) };
    expect(keys({ jobs: [failed, { id: 2, status: 'queued', source_path: path }] })).toEqual([]);
    expect(keys({ jobs: [failed], downloadJobs: [{ id: 3, status: 'complete', source_file_path: path, completed_at: hoursAgo(1) }] })).toEqual([]);
    expect(keys({ jobs: [failed], downloadJobs: [{ id: 3, status: 'complete', source_file_path: path, completed_at: hoursAgo(9) }] })).toEqual(['encode-1']);
    expect(keys({ jobs: [failed, { ...failed, id: 4, completed_at: hoursAgo(2) }] })).toEqual(['encode-4']);
  });

  it('reports system problems first, most blocking first', () => {
    expect(keys({
      connectionStatus: 'offline',
      workerStatus: { manager_alive: false },
      queuePaused: true,
      optimizerEnabled: false,
      libraries: [{ enabled: false }],
      downloadJobs: [{ id: 5, status: 'needs_review', source_file_path: movie('A (2020)') }],
    })).toEqual(['offline', 'worker', 'queue-paused', 'optimizer-off', 'libraries-off', 'review-5']);
  });

  it('names the reason for a pause instead of listing it twice', () => {
    expect(keys({ queuePaused: true, workerStatus: { ...healthyWorker, low_disk: true } })).toEqual(['low-disk']);
    expect(keys({ queuePaused: true, manualScanRunning: true })).toEqual([]);
  });

  it('reports a recent worker error and a stalled worker', () => {
    const worker = { ...healthyWorker, last_error: 'Boom' };
    expect(keys({ workerStatus: { ...worker, last_error_at: new Date(nowMs - 60000).toISOString() } })).toEqual(['worker-error']);
    expect(keys({ workerStatus: { ...worker, last_error_at: hoursAgo(1) } })).toEqual([]);
    expect(keys({ workerStatus: { manager_alive: true, last_tick_at: hoursAgo(1) } })).toEqual(['worker-stalled']);
  });
});

describe('buildNowItems and buildWaitingCounts', () => {
  const jobs = [
    { id: 1, status: 'queued', source_path: movie('A (2020)') },
    { id: 2, status: 'running', source_path: movie('B (2020)'), progress_percent: 42, fps: 61.3, eta_seconds: 1260 },
    { id: 3, status: 'paused', source_path: movie('C (2020)') },
    { id: 4, status: 'paused_schedule', source_path: movie('D (2020)') },
  ];
  const downloadJobs = [
    { id: 5, status: 'searching', source_file_path: movie('E (2020)') },
    { id: 6, status: 'downloading', source_file_path: movie('F (2020)'), progress_percent: 58, eta_seconds: 540, download_speed_bps: 1048576 },
    { id: 7, status: 'unpacking', source_file_path: movie('G (2020)'), progress_percent: 100 },
    { id: 8, status: 'needs_review', source_file_path: movie('H (2020)') },
    { id: 9, status: 'pending', source_file_path: movie('I (2020)') },
  ];

  it('lists running work, encodes first, with its numbers', () => {
    const items = buildNowItems({ jobs, downloadJobs, nowMs });
    expect(items.map((item) => item.key)).toEqual(['encode-2', 'download-6', 'download-7', 'download-5']);
    expect(items[0]).toMatchObject({ title: 'B (2020)', step: 'Encoding', progress: 42, speed: '61 fps', eta: '21m 0s' });
    expect(items[1]).toMatchObject({ progress: 58, speed: '1.00 MB/s', eta: '9m 0s' });
    expect(items[2]).toMatchObject({ step: 'Unpacking', progress: null });
  });

  it('counts the rest in words', () => {
    expect(buildWaitingCounts({ jobs, downloadJobs })).toEqual(['1 encode queued', '1 download queued', '1 encode paused', '1 waiting for the schedule']);
    expect(buildWaitingCounts()).toEqual([]);
  });
});

describe('small formatters', () => {
  it('adds the year to a title once', () => {
    expect(itemTitle(movie('Dune Part Two (2024)'))).toBe('Dune Part Two (2024)');
    expect(itemTitle('/media/tv/Severance/Season 01/Severance - S01E01 - Hell.mkv')).toBe('Severance S01E01');
  });

  it('says how long ago', () => {
    expect(formatAgo(hoursAgo(0), nowMs)).toBe('just now');
    expect(formatAgo(hoursAgo(0.5), nowMs)).toBe('30 min ago');
    expect(formatAgo(hoursAgo(5), nowMs)).toBe('5 h ago');
    expect(formatAgo(hoursAgo(72), nowMs)).toBe('3 days ago');
    expect(formatAgo(null, nowMs)).toBeNull();
  });

  it('finds the newest manual scan of a library in the event log', () => {
    const scan = (details, hours) => ({ event_type: 'library_scan_summary', details, created_at: hoursAgo(hours) });
    const logs = [scan({ library_name: 'Movies' }, 8), scan({ library_names: ['Movies', 'TV'] }, 3), scan({ library_name: 'TV' }, 1)];
    expect(lastManualScanAt({ name: 'Movies' }, logs)).toBe(hoursAgo(3));
    expect(lastManualScanAt({ name: 'Anime' }, logs)).toBeNull();
  });
});

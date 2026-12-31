import { describe, expect, it } from 'vitest';

import { appLogText, filterAppLog, findInvalidNumberField, parseNumberInput, resolutionSuffix, sourceResolution } from './appUtils';

describe('numeric input helpers', () => {
  it('parses empty and invalid input to an empty string', () => {
    expect(parseNumberInput('')).toBe('');
    expect(parseNumberInput('abc')).toBe('');
    expect(parseNumberInput('42')).toBe(42);
    expect(parseNumberInput('0')).toBe(0);
  });

  it('finds the first invalid numeric field', () => {
    const fields = [['port', 'Port'], ['days', 'Days']];
    expect(findInvalidNumberField({ port: 80, days: '' }, fields)).toBe('Days');
    expect(findInvalidNumberField({ port: 80, days: 3 }, fields)).toBeNull();
    expect(findInvalidNumberField({ port: 80 }, fields)).toBeNull();
  });
});

import { formatJobError } from './appUtils';

describe('formatJobError', () => {
  it('maps known reason codes to readable text', () => {
    expect(formatJobError('output_duration_mismatch')).toMatch(/protect the original/);
  });
  it('passes free-form messages through', () => {
    expect(formatJobError('Input missing')).toBe('Input missing');
    expect(formatJobError(null)).toBe('');
  });
});

describe('resolutionSuffix', () => {
  it('derives the suffix from the target resolution', () => {
    expect(resolutionSuffix(1080)).toBe('-1080p');
    expect(resolutionSuffix(720)).toBe('-720p');
    expect(resolutionSuffix('1440')).toBe('-1440p');
    expect(resolutionSuffix('')).toBe('-1080p');
    expect(resolutionSuffix(undefined)).toBe('-1080p');
  });
});

describe('application log helpers', () => {
  const entries = [
    { id: 0, time: '2026-12-30 21:00:36', level: 'INFO', logger: 'app.services.download_monitor_service', message: 'Download job 673 match' },
    { id: 1, time: '2026-12-30 21:00:37', level: 'WARNING', logger: 'app.services.download_monitor_service', message: 'job 673 does not match profile' },
    { id: 2, time: '2026-12-30 21:00:38', level: 'ERROR', logger: 'app.workers.queue', message: 'Worker failed\nTraceback' },
    { id: 3, time: '2026-12-30 21:00:39', level: 'DEBUG', logger: 'app.core', message: 'detail' },
  ];

  it('shows everything by default', () => {
    expect(filterAppLog(entries)).toHaveLength(4);
  });

  it('keeps a level and everything more serious', () => {
    expect(filterAppLog(entries, { level: 'WARNING' }).map((entry) => entry.id)).toEqual([1, 2]);
    expect(filterAppLog(entries, { level: 'INFO' }).map((entry) => entry.id)).toEqual([0, 1, 2]);
  });

  it('matches every search word anywhere in the line, ignoring case', () => {
    expect(filterAppLog(entries, { search: 'JOB 673' }).map((entry) => entry.id)).toEqual([0, 1]);
    expect(filterAppLog(entries, { search: 'queue traceback' }).map((entry) => entry.id)).toEqual([2]);
    expect(filterAppLog(entries, { search: 'nothing-like-this' })).toEqual([]);
  });

  it('writes lines back out the way the console prints them', () => {
    expect(appLogText(entries.slice(0, 1))).toBe(
      '2026-12-30 21:00:36 INFO [app.services.download_monitor_service] Download job 673 match',
    );
  });
});

describe('sourceResolution', () => {
  it('names a cropped film by its class and adds its real size', () => {
    expect(sourceResolution({ source_resolution: 1600, source_width: 3840, source_resolution_class: 2160 }))
      .toEqual({ label: '2160p (3840\u00d71600)', detail: '3840\u00d71600' });
  });

  it('leaves a full-height frame as its plain name', () => {
    expect(sourceResolution({ source_resolution: 2160, source_width: 3840, source_resolution_class: 2160 }).label)
      .toBe('2160p');
  });

  it('shows only the height for a job recorded without a width', () => {
    expect(sourceResolution({ source_resolution: 1600, source_width: null, source_resolution_class: 1440 }))
      .toEqual({ label: '1600p', detail: null });
  });

  it('has nothing to show when the source was never measured', () => {
    expect(sourceResolution({ source_resolution: null })).toBeNull();
    expect(sourceResolution(undefined)).toBeNull();
  });
});

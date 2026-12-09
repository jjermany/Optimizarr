import { afterEach, describe, expect, it, vi } from 'vitest';

import { clearLogs, formatErrorDetail, startJob } from './api';

afterEach(() => {
  vi.restoreAllMocks();
});

describe('api request helpers', () => {
  it('calls the clear logs endpoint with DELETE', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ deleted_logs: 2 }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );

    await expect(clearLogs()).resolves.toEqual({ deleted_logs: 2 });
    expect(fetchMock).toHaveBeenCalledWith('/api/logs', expect.objectContaining({ method: 'DELETE' }));
  });
});

describe('api request error handling', () => {
  it('surfaces FastAPI JSON detail for failed requests', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ detail: 'Maximum workers already running' }), {
        status: 409,
        headers: { 'Content-Type': 'application/json' },
      }),
    );

    await expect(startJob(7)).rejects.toMatchObject({
      status: 409,
      message: 'Maximum workers already running',
    });
  });

  it('falls back to response text when detail is missing', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response('backend unavailable', {
        status: 503,
        headers: { 'Content-Type': 'text/plain' },
      }),
    );

    await expect(startJob(99)).rejects.toMatchObject({
      status: 503,
      message: 'backend unavailable',
    });
  });
});

describe('formatErrorDetail', () => {
  it('formats FastAPI validation arrays', () => {
    expect(formatErrorDetail([
      { loc: ['body', 'port'], msg: 'Input should be valid' },
      { loc: ['body', 'name'], msg: 'Field required' },
    ])).toBe('port: Input should be valid; name: Field required');
  });

  it('uses message on object details and trims strings', () => {
    expect(formatErrorDetail({ message: 'Nope' })).toBe('Nope');
    expect(formatErrorDetail('  hi ')).toBe('hi');
    expect(formatErrorDetail({})).toBeUndefined();
  });

  it('surfaces 422 arrays and keeps CSRF/Content-Type when caller supplies headers', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ detail: [{ loc: ['body', 'port'], msg: 'bad' }] }), {
        status: 422,
        headers: { 'Content-Type': 'application/json' },
      }),
    );
    await expect(clearLogs()).rejects.toMatchObject({ status: 422, message: 'port: bad' });
    expect(fetchMock.mock.calls[0][1].headers['Content-Type']).toBe('application/json');
  });
});

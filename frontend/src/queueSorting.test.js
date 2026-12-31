import { describe, expect, it } from 'vitest';

import { buildUnifiedQueueItems } from './queueSorting';

function extractTitleYear(filePath) {
  const match = (filePath || '').match(/(19|20)\d{2}/);
  return { title: filePath || '', year: match ? match[0] : null };
}

const encodeItems = [
  { id: 11, status: 'queued', source_path: '/media/Encode.Movie.2019.mkv' },
  { id: 14, status: 'running', source_path: '/media/Encode.Show.2022.mkv' },
  { id: 9, status: 'queued', source_path: '/media/Encode.Classic.1998.mkv' },
];

const downloadItems = [
  { id: 13, status: 'pending', source_file_path: '/downloads/Download.New.2024.mkv' },
  { id: 10, status: 'importing', source_file_path: '/downloads/Download.Old.2015.mkv' },
  { id: 16, status: 'pending', source_file_path: '/downloads/Download.Unknown.mkv' },
];

describe('buildUnifiedQueueItems', () => {
  it.each([
    ['default', [9, 10, 11, 13, 14, 16]],
    ['newest', [16, 14, 13, 11, 10, 9]],
    ['year_newest', [13, 14, 11, 10, 9, 16]],
    ['year_oldest', [9, 10, 11, 14, 13, 16]],
  ])('sorts mixed encode/download rows for %s', (sortOption, expectedIds) => {
    const items = buildUnifiedQueueItems({
      encodeItems,
      downloadItems,
      sortOption,
      extractTitleYear,
    });

    expect(items.map((item) => item.id)).toEqual(expectedIds);
  });

  it('uses created_at rather than id for date-added ordering', () => {
    const items = buildUnifiedQueueItems({
      encodeItems: [
        { id: 50, status: 'queued', source_path: '/media/Older.Created.mkv', created_at: '2026-03-01T09:00:00Z' },
        { id: 1, status: 'queued', source_path: '/media/Newer.Created.mkv', created_at: '2026-03-01T10:00:00Z' },
      ],
      downloadItems: [],
      sortOption: 'default',
      extractTitleYear,
      pinActiveFirst: false,
    });

    expect(items.map((item) => item.id)).toEqual([50, 1]);
  });

  it('uses created_at rather than id for newest ordering', () => {
    const items = buildUnifiedQueueItems({
      encodeItems: [
        { id: 50, status: 'queued', source_path: '/media/Older.Created.mkv', created_at: '2026-03-01T09:00:00Z' },
        { id: 1, status: 'queued', source_path: '/media/Newer.Created.mkv', created_at: '2026-03-01T10:00:00Z' },
      ],
      downloadItems: [],
      sortOption: 'newest',
      extractTitleYear,
      pinActiveFirst: false,
    });

    expect(items.map((item) => item.id)).toEqual([1, 50]);
  });

  it('pins active downloads and encodes above pending rows', () => {
    const items = buildUnifiedQueueItems({
      encodeItems,
      downloadItems,
      sortOption: 'default',
      extractTitleYear,
      pinActiveFirst: true,
    });

    expect(items.map((item) => item.id)).toEqual([10, 14, 9, 11, 13, 16]);
  });

  it('pins a running encode above pending downloads', () => {
    const items = buildUnifiedQueueItems({
      encodeItems: [
        { id: 5, status: 'running', source_path: '/media/Active.Encode.A.2020.mkv' },
        { id: 2, status: 'queued', source_path: '/media/Queued.Encode.2022.mkv' },
      ],
      downloadItems: [
        { id: 5, status: 'pending', source_file_path: '/downloads/Pending.Download.2021.mkv' },
      ],
      sortOption: 'default',
      extractTitleYear,
      pinActiveFirst: true,
    });

    expect(items.map((item) => `${item._itemType}-${item.id}`)).toEqual([
      'encode-5',
      'encode-2',
      'download-5',
    ]);
  });

  it('pins waiting_encode downloads below active pinned rows in FIFO order', () => {
    const items = buildUnifiedQueueItems({
      encodeItems: [
        { id: 20, status: 'running', source_path: '/media/Active.Encode.2020.mkv' },
        { id: 19, status: 'queued', source_path: '/media/Queued.Encode.2021.mkv' },
      ],
      downloadItems: [
        { id: 31, status: 'downloading', source_file_path: '/downloads/Active.Download.2024.mkv', created_at: '2026-03-01T10:00:00Z' },
        { id: 30, status: 'waiting_encode', source_file_path: '/downloads/Wait.Encode.Older.2022.mkv', created_at: '2026-03-01T09:00:00Z' },
        { id: 32, status: 'waiting_encode', source_file_path: '/downloads/Wait.Encode.Newer.2023.mkv', created_at: '2026-03-01T11:00:00Z' },
      ],
      sortOption: 'newest',
      extractTitleYear,
      pinActiveFirst: true,
    });

    expect(items.map((item) => `${item._itemType}-${item.id}`)).toEqual([
      'download-31',
      'encode-20',
      'download-30',
      'download-32',
      'encode-19',
    ]);
  });

  it('keeps active download rows FIFO across working phases', () => {
    const items = buildUnifiedQueueItems({
      encodeItems: [
        { id: 19, status: 'queued', source_path: '/media/Queued.Encode.2021.mkv', created_at: '2026-03-01T12:00:00Z' },
      ],
      downloadItems: [
        { id: 41, status: 'queued', source_file_path: '/downloads/Queued.Newer.2026.mkv', created_at: '2026-03-01T11:00:00Z' },
        { id: 40, status: 'queued', source_file_path: '/downloads/Queued.Older.2025.mkv', created_at: '2026-03-01T10:00:00Z' },
        { id: 42, status: 'downloading', source_file_path: '/downloads/Active.Download.2024.mkv', created_at: '2026-03-01T09:00:00Z' },
        { id: 43, status: 'importing', source_file_path: '/downloads/Importing.Download.2023.mkv', created_at: '2026-03-01T08:00:00Z' },
        { id: 44, status: 'unpacking', source_file_path: '/downloads/Unpacking.Download.2023.mkv', created_at: '2026-03-01T07:00:00Z' },
        { id: 45, status: 'repairing', source_file_path: '/downloads/Repairing.Download.2023.mkv', created_at: '2026-03-01T06:00:00Z' },
      ],
      sortOption: 'newest',
      extractTitleYear,
      pinActiveFirst: true,
    });

    expect(items.map((item) => `${item._itemType}-${item.id}`)).toEqual([
      'download-45',
      'download-44',
      'download-43',
      'download-42',
      'download-40',
      'download-41',
      'encode-19',
    ]);
  });

  it('orders active SAB downloads by client queue position when available', () => {
    const items = buildUnifiedQueueItems({
      encodeItems: [
        { id: 10, status: 'running', source_path: '/media/Encode.Active.2026.mkv', created_at: '2026-03-01T07:00:00Z' },
        { id: 11, status: 'queued', source_path: '/media/Encode.Queued.2026.mkv', created_at: '2026-03-01T08:00:00Z' },
      ],
      downloadItems: [
        { id: 287, status: 'downloading', source_file_path: '/downloads/Fantastic.Four.2025.mkv', client_type: 'sabnzbd', client_queue_position: 1, created_at: '2026-03-01T11:00:00Z' },
        { id: 294, status: 'downloading', source_file_path: '/downloads/Louis.Theroux.2026.mkv', client_type: 'sabnzbd', client_queue_position: 0, created_at: '2026-03-01T12:00:00Z' },
        { id: 288, status: 'queued', source_file_path: '/downloads/Paddington.in.Peru.2024.mkv', client_type: 'sabnzbd', client_queue_position: 2, created_at: '2026-03-01T09:00:00Z' },
      ],
      sortOption: 'newest',
      extractTitleYear,
      pinActiveFirst: true,
    });

    expect(items.map((item) => `${item._itemType}-${item.id}`)).toEqual([
      'download-294',
      'download-287',
      'encode-10',
      'download-288',
      'encode-11',
    ]);
  });

  it('keeps client queue positions stable below active downloads', () => {
    const items = buildUnifiedQueueItems({
      encodeItems: [],
      downloadItems: [
        { id: 596, status: 'queued', source_file_path: '/downloads/Mission.Impossible.1996.mkv', client_type: 'sabnzbd', client_queue_position: 1, created_at: '2026-03-01T09:00:00Z' },
        { id: 604, status: 'queued', source_file_path: '/downloads/Highest.2.Lowest.2025.mkv', client_type: 'sabnzbd', client_queue_position: 2, created_at: '2026-03-01T10:00:00Z' },
        { id: 544, status: 'downloading', source_file_path: '/downloads/The.Godfather.1972.mkv', client_type: 'qbittorrent', client_queue_position: null, created_at: '2026-03-01T11:00:00Z' },
        { id: 602, status: 'moving', source_file_path: '/downloads/Mission.Impossible.Ghost.Protocol.2011.mkv', client_type: 'qbittorrent', client_queue_position: null, created_at: '2026-03-01T12:00:00Z' },
      ],
      sortOption: 'newest',
      extractTitleYear,
      pinActiveFirst: true,
    });

    expect(items.map((item) => item.id)).toEqual([544, 602, 596, 604]);
  });

  it('pins a checking download over an older client-queued row', () => {
    const items = buildUnifiedQueueItems({
      encodeItems: [],
      downloadItems: [
        { id: 7, status: 'queued', source_file_path: '/downloads/Queued.SAB.2025.mkv', client_type: 'sabnzbd', client_queue_position: 0, created_at: '2026-03-01T09:00:00Z' },
        { id: 8, status: 'checking', source_file_path: '/downloads/Checking.QBit.2024.mkv', client_type: 'qbittorrent', created_at: '2026-03-01T10:00:00Z' },
      ],
      sortOption: 'newest',
      extractTitleYear,
      pinActiveFirst: true,
    });

    expect(items.map((item) => item.id)).toEqual([8, 7]);
  });

  it('moves a download to the top when it starts transferring', () => {
    const before = buildUnifiedQueueItems({
      encodeItems: [],
      downloadItems: [
        { id: 40, status: 'queued', source_file_path: '/downloads/Queued.Older.2025.mkv', created_at: '2026-03-01T10:00:00Z' },
        { id: 41, status: 'queued', source_file_path: '/downloads/Queued.Newer.2026.mkv', created_at: '2026-03-01T11:00:00Z' },
      ],
      sortOption: 'newest',
      extractTitleYear,
      pinActiveFirst: true,
    });
    const after = buildUnifiedQueueItems({
      encodeItems: [],
      downloadItems: [
        { id: 40, status: 'queued', source_file_path: '/downloads/Queued.Older.2025.mkv', created_at: '2026-03-01T10:00:00Z' },
        { id: 41, status: 'downloading', source_file_path: '/downloads/Queued.Newer.2026.mkv', created_at: '2026-03-01T11:00:00Z' },
      ],
      sortOption: 'newest',
      extractTitleYear,
      pinActiveFirst: true,
    });

    expect(before.map((item) => item.id)).toEqual([40, 41]);
    expect(after.map((item) => item.id)).toEqual([41, 40]);
  });

  it.each([
    ['default', [2, 1, 3]],
    ['newest', [2, 3, 1]],
    ['year_newest', [2, 1, 3]],
    ['year_oldest', [2, 3, 1]],
  ])('pins a retrying download above pending jobs with %s sort', (sortOption, expectedIds) => {
    const items = buildUnifiedQueueItems({
      encodeItems: [],
      downloadItems: [
        { id: 1, status: 'pending', source_file_path: '/movies/Mandalorian.2026.mkv' },
        { id: 2, status: 'searching', retry_count: 4, source_file_path: '/movies/Scary.Movie.2026.mkv' },
        { id: 3, status: 'pending', source_file_path: '/movies/Doctor.Strange.2016.IMAX.mkv' },
        { id: 4, status: 'queued', download_hash: 'previous', source_file_path: '/movies/Scary.Movie.2026.mkv' },
      ],
      sortOption,
      extractTitleYear,
      pinActiveFirst: true,
    });

    expect(items.map((item) => item.id)).toEqual(expectedIds);
  });

  it('hides queued encode placeholder rows when an active download row exists for the same source', () => {
    const source = '/media/Clown.in.a.Cornfield.2025.mkv';
    const items = buildUnifiedQueueItems({
      encodeItems: [
        { id: 178, status: 'queued', source_path: source },
      ],
      downloadItems: [
        { id: 16, status: 'downloading', source_file_path: source },
      ],
      sortOption: 'default',
      extractTitleYear,
      pinActiveFirst: true,
    });

    expect(items.map((item) => `${item._itemType}-${item.id}`)).toEqual([
      'download-16',
    ]);
  });

  it('hides queued encode placeholder rows for extra dedupe source paths', () => {
    const source = '/media/Transient.Queue.Placeholder.2026.mkv';
    const items = buildUnifiedQueueItems({
      encodeItems: [
        { id: 210, status: 'queued', source_path: source },
      ],
      downloadItems: [],
      sortOption: 'default',
      extractTitleYear,
      pinActiveFirst: true,
      dedupeSourcePaths: [source],
    });

    expect(items).toEqual([]);
  });

  it('hides waiting_encode download rows when an active encode exists for the same source path', () => {
    const source = '/media/Shadow.of.God.2025.2160p.mkv';
    const items = buildUnifiedQueueItems({
      encodeItems: [
        { id: 202, status: 'running', source_path: source },
      ],
      downloadItems: [
        { id: 209, status: 'waiting_encode', source_file_path: source },
      ],
      sortOption: 'default',
      extractTitleYear,
      pinActiveFirst: true,
    });

    expect(items.map((item) => `${item._itemType}-${item.id}`)).toEqual([
      'encode-202',
    ]);
  });

  it('hides waiting_encode download rows when the encode it is linked to covers another copy', () => {
    const items = buildUnifiedQueueItems({
      encodeItems: [
        { id: 202, status: 'running', source_path: '/movies/Shadow of God (2025).mkv' },
      ],
      downloadItems: [
        { id: 209, status: 'waiting_encode', encode_job_id: 202, source_file_path: '/downloads/Shadow.of.God.2025.1080p.WEB-DL.x264.mkv' },
      ],
      sortOption: 'default',
      extractTitleYear,
      pinActiveFirst: true,
    });

    expect(items.map((item) => `${item._itemType}-${item.id}`)).toEqual([
      'encode-202',
    ]);
  });

  it('keeps every episode visible while another episode of the show is encoding', () => {
    const episode = (code) => `/tv/Severance (2022)/Season 01/Severance (2022) - ${code}.mkv`;
    const items = buildUnifiedQueueItems({
      encodeItems: [{ id: 1, status: 'running', source_path: episode('S01E01') }],
      downloadItems: [
        { id: 2, status: 'waiting_encode', source_file_path: episode('S01E02') },
        { id: 3, status: 'waiting_encode', source_file_path: episode('S01E03') },
      ],
      sortOption: 'default',
      extractTitleYear,
      pinActiveFirst: true,
    });

    expect(items.map((item) => item.id)).toEqual([1, 2, 3]);
  });

  it('treats path case and separators as one routed queue item', () => {
    const items = buildUnifiedQueueItems({
      encodeItems: [{ id: 178, status: 'queued', source_path: 'C:\\Media\\Movie.2025.mkv' }],
      downloadItems: [{ id: 16, status: 'downloading', source_file_path: 'c:/media/movie.2025.mkv' }],
      sortOption: 'default',
      extractTitleYear,
      pinActiveFirst: true,
    });

    expect(items.map((item) => `${item._itemType}-${item.id}`)).toEqual(['download-16']);
  });

  it('shows one logical item when download routing overlaps an active encode', () => {
    const source = '/media/Movie.2025.mkv';
    const items = buildUnifiedQueueItems({
      encodeItems: [{ id: 178, status: 'running', source_path: source }],
      downloadItems: [{ id: 16, status: 'downloading', source_file_path: source }],
      sortOption: 'default',
      extractTitleYear,
      pinActiveFirst: true,
    });

    expect(items.map((item) => `${item._itemType}-${item.id}`)).toEqual(['encode-178']);
    expect(items[0]._routePhase).toBe('encoding');
  });

  it('collapses duplicate backend download rows into the most advanced logical item', () => {
    const items = buildUnifiedQueueItems({
      encodeItems: [],
      downloadItems: [
        { id: 20, library_id: 2, status: 'searching', source_file_path: '/media/Movie.2025.mkv' },
        { id: 21, library_id: 2, status: 'downloading', progress_observed: true, source_file_path: '/MEDIA/movie.2025.mkv' },
      ],
      sortOption: 'default',
      extractTitleYear,
      pinActiveFirst: true,
    });

    expect(items.map((item) => `${item._itemType}-${item.id}`)).toEqual(['download-21']);
  });

  it('keeps an aborting encode visible and hides the waiting_encode placeholder', () => {
    const source = '/movies/War Machine (2026).mkv';
    const items = buildUnifiedQueueItems({
      encodeItems: [
        { id: 210, status: 'aborting', source_path: source, created_at: '2026-03-06T10:00:00Z' },
      ],
      downloadItems: [
        { id: 257, status: 'waiting_encode', source_file_path: source, created_at: '2026-03-06T09:59:00Z' },
      ],
      sortOption: 'default',
      extractTitleYear,
      pinActiveFirst: true,
    });

    expect(items.map((item) => `${item._itemType}-${item.id}`)).toEqual([
      'encode-210',
    ]);
  });

  it('keeps only the preferred encode row when duplicate source paths exist', () => {
    const source = '/movies/War Machine (2026).mkv';
    const items = buildUnifiedQueueItems({
      encodeItems: [
        { id: 210, status: 'running', source_path: source, created_at: '2026-03-06T10:00:00Z' },
        { id: 257, status: 'queued', source_path: source, created_at: '2026-03-06T10:05:00Z' },
      ],
      downloadItems: [],
      sortOption: 'default',
      extractTitleYear,
      pinActiveFirst: true,
    });

    expect(items.map((item) => `${item._itemType}-${item.id}`)).toEqual([
      'encode-210',
    ]);
  });
});

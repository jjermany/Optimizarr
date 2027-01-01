import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, describe, expect, it, vi } from 'vitest';

import JobsPage from './JobsPage';
import { ConfirmDialog, ReviewDialog } from './jobs/JobDialogs';
import { buildFileRows } from './jobs/fileRows';

const noop = () => {};
const page = (props) => renderToStaticMarkup(
  <JobsPage
    jobs={[]}
    downloadJobs={[]}
    libraryById={{ 1: { id: 1, name: 'Movies' } }}
    libraryProfiles={{ 1: { download_enabled: true } }}
    queuePaused={false}
    pendingJobActions={{}}
    pendingDownloadActions={{}}
    onJobAction={noop}
    {...props}
  />,
);

const jobs = [
  { id: 1, status: 'running', source_path: '/m/Dune (2021).mkv', library_id: 1, progress_percent: 42, fps: 61.3, eta_seconds: 60 },
  { id: 2, status: 'failed', source_path: '/m/Heat (1995).mkv', library_id: 1, progress_percent: 0, error_message: 'ffprobe_failed' },
  { id: 3, status: 'complete', source_path: '/m/Alien (1979).mkv', library_id: 1, progress_percent: 100 },
];
const review = {
  id: 7,
  status: 'needs_review',
  library_id: 1,
  source_file_path: '/m/The Gorge (2025).mkv',
  progress_percent: 100,
  review_data: {
    reasons: ['2 video files require a selection'],
    candidates: [
      { path: '/d/a.mkv', name: 'a.mkv', size_bytes: 6_442_450_944, width: 1920, height: 1080, codec: 'hevc', duration_seconds: 7620, title_matches: true, edition_matches: false },
      { path: '/d/b.mkv', name: 'b.mkv' },
    ],
  },
};

describe('JobsPage', () => {
  it('groups the queue by what needs doing, attention first', () => {
    const html = page({ jobs, downloadJobs: [review, { id: 8, status: 'pending', library_id: 1, source_file_path: '/m/Up (2009).mkv', progress_percent: 0 }] });
    const order = ['Needs attention', 'The Gorge', 'Heat', 'Working now', 'Dune', 'Waiting', 'Up'].map((text) => html.indexOf(`>${text}`));
    expect(order.every((position) => position > 0)).toBe(true);
    expect(order).toEqual([...order].sort((a, b) => a - b));
    expect(html).not.toContain('Alien');
    expect(html).toContain('Could not read the source file');
    expect(html).toContain('1 failed');
  });

  it('folds a long list of failures so it does not hide the work in progress', () => {
    const failures = Array.from({ length: 8 }, (_, index) => ({ id: index + 10, status: 'failed', source_path: `/m/Broken ${index}.mkv`, library_id: 1 }));
    const html = page({ jobs: failures });
    expect(html.match(/<h3/g)).toHaveLength(5);
    expect(html).toContain('Show all 8');
  });

  it('puts Pause on a download in the client and Resume on a paused one, with the usual pending text', () => {
    const inClient = { id: 9, library_id: 1, source_file_path: '/m/Up (2009).mkv', progress_percent: 40, download_hash: 'abc', client_type: 'qbittorrent' };
    expect(page({ downloadJobs: [{ ...inClient, status: 'downloading' }] })).toContain('>Pause</button>');
    expect(page({ downloadJobs: [{ ...inClient, status: 'paused' }] })).toContain('>Resume</button>');
    expect(page({ downloadJobs: [{ ...inClient, status: 'downloading' }], pendingDownloadActions: { 9: 'pause' } })).toContain('Working…');
  });

  it('says when the queue is empty', () => {
    expect(page()).toContain('The queue is empty.');
  });
});

describe('ReviewDialog', () => {
  it('shows the reason, the files, their checks and the actions', () => {
    const [row] = buildFileRows([], [review]).values();
    const html = renderToStaticMarkup(<ReviewDialog row={row} onImport={noop} onAction={noop} onClose={noop} />);
    expect(html).toContain('This download has 2 video files; pick the one to import.');
    expect(html).toContain('6.00 GB · 1920×1080 · 2h 7m · hevc');
    expect(html).toContain('Title matches');
    expect(html).toContain('Edition does not match');
    expect(html).toContain('Not checked');
    for (const label of ['Import selected', 'Retry', 'Encode instead', 'Remove']) expect(html).toContain(`>${label}</button>`);
  });
});

describe('ConfirmDialog', () => {
  it('names the file, what is deleted and the choices', () => {
    const html = renderToStaticMarkup(
      <ConfirmDialog
        confirm={{ title: 'Stop this encode?', subject: 'Dune', lines: ['42% is deleted.'], choices: [{ label: 'Stop encode', variant: 'danger', command: {} }] }}
        onChoose={noop}
        onClose={noop}
      />,
    );
    for (const text of ['Stop this encode?', 'Dune', '42% is deleted.', 'Stop encode', 'Cancel']) expect(html).toContain(text);
  });
});

describe('the record number on a row', () => {
  const path = '/m/The Toxic Avenger (2025).mkv';
  const encode = { id: 18, status: 'running', source_path: path, library_id: 1, progress_percent: 5 };

  it('names only the encode while a fallback encode runs', () => {
    const html = page({ jobs: [encode], downloadJobs: [{ id: 1010, status: 'waiting_encode', source_file_path: path, library_id: 1 }] });

    expect(html).toContain('Encode #18');
    expect(html).not.toContain('Download #1010');
  });

  it('names only the download while the file is downloading', () => {
    const html = page({
      jobs: [{ ...encode, status: 'cancelled' }],
      downloadJobs: [{ id: 1010, status: 'downloading', source_file_path: path, library_id: 1, progress_percent: 40 }],
    });

    expect(html).toContain('Download #1010');
    expect(html).not.toContain('Encode #18');
  });

  it('names the search when no encode exists yet', () => {
    const html = page({ downloadJobs: [{ id: 1010, status: 'waiting_encode', source_file_path: path, library_id: 1 }] });

    expect(html).toContain('Download #1010');
  });
});

describe('JobsPage opening view', () => {
  const rememberHistory = () => vi.stubGlobal('window', {
    localStorage: { getItem: () => JSON.stringify({ jobsView: 'history' }), setItem: noop },
  });
  const selectedTab = (html) => html.match(/<button[^>]*aria-selected="true"[^>]*>(Queue|History)/)?.[1];

  afterEach(() => vi.unstubAllGlobals());

  it('reopens on History when that was the last view', () => {
    rememberHistory();
    expect(selectedTab(page({ jobs }))).toBe('History');
  });

  it('opens on the queue when asked to, even if History was the last view', () => {
    rememberHistory();
    expect(selectedTab(page({ jobs, initialView: 'queue' }))).toBe('Queue');
  });
});

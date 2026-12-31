import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';

import JobsPage from '../JobsPage';
import ReleaseDetails from './ReleaseDetails';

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

const download = (extra) => ({
  id: 4, status: 'downloading', library_id: 1, source_file_path: '/m/Furiosa (2024).mkv', progress_percent: 58, ...extra,
});

describe('ReleaseDetails', () => {
  it('is closed until asked for, and says so', () => {
    const html = renderToStaticMarkup(<ReleaseDetails release="Film.2024.1080p.WEB-DL-GRP">qBittorrent</ReleaseDetails>);

    expect(html).toContain('aria-label="Release details"');
    expect(html).toContain('aria-expanded="false"');
    expect(html).toContain('qBittorrent');
    expect(html).not.toContain('Film.2024.1080p.WEB-DL-GRP');
  });

  it('shows the release and where it came from when open', () => {
    const html = renderToStaticMarkup(
      <ReleaseDetails release="Film.2024.1080p.WEB-DL-GRP" indexer="IndexerOne" client="qBittorrent" defaultOpen>line</ReleaseDetails>,
    );

    expect(html).toContain('aria-expanded="true"');
    for (const text of ['Release', 'Film.2024.1080p.WEB-DL-GRP', 'Indexer', 'IndexerOne', 'Client', 'qBittorrent']) {
      expect(html).toContain(text);
    }
  });

  it('leaves out what is not known', () => {
    const html = renderToStaticMarkup(<ReleaseDetails release="Film.2024" defaultOpen>line</ReleaseDetails>);

    expect(html).not.toContain('Indexer');
    expect(html).not.toContain('Client');
  });
});

describe('release details on job rows', () => {
  it('is offered on a download that has a release', () => {
    const html = page({ downloadJobs: [download({ release_name: 'Furiosa.2024.1080p.BluRay.x265-GRP', client_type: 'qbittorrent' })] });

    expect(html).toContain('aria-label="Release details"');
    // The name is behind the button, not in a hover text.
    expect(html).not.toContain('Furiosa.2024.1080p.BluRay.x265-GRP');
  });

  it('is not offered while there is no release yet, or on an encode', () => {
    const html = page({
      downloadJobs: [download({ status: 'searching' })],
      jobs: [{ id: 1, status: 'running', source_path: '/m/Dune (2021).mkv', library_id: 1, progress_percent: 42 }],
    });

    expect(html).not.toContain('Release details');
  });
});

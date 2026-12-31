import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';

import { LoginScreen, SetupScreen, WorkspaceLoadingScreen } from './AuthScreens';
import DashboardPage from './DashboardPage';
import LibrariesPage from './LibrariesPage';
import LibraryProfileEditor from './LibraryProfileEditor';

const noop = () => {};
const library = { id: 1, name: 'Movies', path: '/data/movies', enabled: true, scanning: false };

describe('DashboardPage', () => {
  const status = { tone: 'idle', title: 'Watching for eligible media', detail: 'Ready.', action: 'libraries' };

  it('renders before any metrics arrive', () => {
    const html = renderToStaticMarkup(
      <DashboardPage status={status} queueCount={0} libraries={[]} libraryRuntimeStates={[]} />,
    );
    expect(html).toContain('Watching for eligible media');
    expect(html).toContain('No libraries configured yet.');
  });

  it('offers a resume while new jobs are paused, and lists libraries', () => {
    const html = renderToStaticMarkup(
      <DashboardPage
        status={{ ...status, tone: 'paused' }}
        queuePaused
        queueCount={3}
        libraries={[library]}
        libraryRuntimeStates={[{ library, state: 'Running', queue: 3 }]}
      />,
    );
    expect(html).toContain('Resume New Jobs');
    expect(html).toContain('/data/movies');
  });
});

describe('LibrariesPage', () => {
  it('lists libraries next to the editor it is given', () => {
    const html = renderToStaticMarkup(
      <LibrariesPage
        libraries={[library]}
        jobs={[]}
        downloadJobs={[]}
        selectedLibraryId={1}
        libraryDraft={{ name: '', path: '/data/', enabled: true }}
        libraryFormErrors={{}}
        onSelectLibrary={noop}
      >
        <p>editor here</p>
      </LibrariesPage>,
    );
    expect(html).toContain('Disable Movies');
    expect(html).toContain('editor here');
  });
});

describe('LibraryProfileEditor', () => {
  it('asks for a selection when there is none', () => {
    expect(renderToStaticMarkup(<LibraryProfileEditor />)).toContain('Select a library');
  });

  it('renders every section open and flags unsaved changes', () => {
    const html = renderToStaticMarkup(
      <LibraryProfileEditor
        selectedLibrary={library}
        runtimeState="Running"
        profileDraft={{ codec: 'hevc', bitrate_mode: 'vbr_crf', crf: 23, target_resolution: 1080, max_workers: 1, download_enabled: true }}
        profileErrors={{}}
        profileOverview={{ items: [{ label: 'Codec', value: 'HEVC' }], warnings: [] }}
        profileDirty
        sectionsOpen={{ details: true, processing: true, output: true, plex: true, download: true }}
        availableEncodersByCodec={{ hevc: ['hevc_qsv'] }}
        plexSettings={{ enabled: true }}
        plexLibraries={[]}
      />,
    );
    expect(html).toContain('Unsaved library changes');
    expect(html).toContain('hevc_qsv');
    expect(html).toContain('Plex Library Section');
    expect(html).toContain('Download Timeout');
    expect(html).toContain('Save Profile');
  });
});

describe('screens before sign-in', () => {
  it('asks for a 2FA code only when the account uses one', () => {
    const form = { username: '', password: '', otpCode: '' };
    expect(renderToStaticMarkup(<LoginScreen form={form} onSubmit={noop} setForm={noop} />)).not.toContain('2FA Code');
    expect(renderToStaticMarkup(<LoginScreen form={form} onSubmit={noop} setForm={noop} twoFactorEnabled />)).toContain('2FA Code');
  });

  it('shows setup errors and the workspace retry', () => {
    const form = { bootstrapToken: '', username: 'admin', password: '', confirmPassword: '', enableTwoFactor: false };
    expect(renderToStaticMarkup(<SetupScreen form={form} onSubmit={noop} setForm={noop} error="Passwords do not match." />)).toContain('Passwords do not match.');
    expect(renderToStaticMarkup(<WorkspaceLoadingScreen error="Unreachable" />)).toContain('Retry');
  });
});

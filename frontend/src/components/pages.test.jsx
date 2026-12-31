import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';

import { LoginScreen, SetupScreen, WorkspaceLoadingScreen } from './AuthScreens';
import DashboardPage from './DashboardPage';
import LibrariesPage from './LibrariesPage';
import LibraryProfileEditor from './LibraryProfileEditor';
import Notifications from './Notifications';

const noop = () => {};
const library = { id: 1, name: 'Movies', path: '/data/movies', enabled: true, scanning: false };
const profile = { codec: 'hevc', bitrate_mode: 'vbr_crf', crf: 23, target_resolution: 1080, max_workers: 1, download_enabled: true, audio_language: 'eng' };

describe('DashboardPage', () => {
  const status = { tone: 'idle', title: 'Watching for eligible media', detail: 'Ready.', action: 'libraries' };
  const libraryRuntimeStates = [{ library, state: 'Active', queue: 3 }];

  it('renders before any metrics arrive and offers the first library', () => {
    const html = renderToStaticMarkup(
      <DashboardPage status={{ ...status, title: 'Add your first library' }} libraryRuntimeStates={[]} />,
    );
    expect(html).toContain('Add your first library');
    expect(html).toContain('Add Library');
    expect(html).toContain('Not known yet');
  });

  it('says so when nothing needs the owner', () => {
    const html = renderToStaticMarkup(<DashboardPage status={status} libraryRuntimeStates={libraryRuntimeStates} />);
    expect(html).toContain('Nothing needs you.');
    expect(html).toContain('Watching for eligible media');
    expect(html).toContain('Scan Movies');
    expect(html).toContain('Edit Movies');
  });

  it('lists what needs attention with one action each, and what is running', () => {
    const html = renderToStaticMarkup(
      <DashboardPage
        status={status}
        attentionItems={[
          { key: 'queue-paused', tone: 'warning', title: 'New jobs are paused', detail: 'Why', action: { type: 'resume-queue', label: 'Resume' } },
          { key: 'encode-7', tone: 'danger', kind: 'Encode failed', title: 'Dune (2021)', detail: 'Broken file', action: { type: 'retry-encode', id: 7, label: 'Retry' } },
        ]}
        pendingJobActions={{ 7: 'retry' }}
        nowItems={[{ key: 'download-1', type: 'download', title: 'Wicked', path: '/x', step: 'Downloading', progress: 58, speed: '10 MB/s', eta: '9m 0s' }]}
        waitingCounts={['2 encodes queued']}
        libraryRuntimeStates={libraryRuntimeStates}
      />,
    );
    expect(html).not.toContain('Nothing needs you.');
    expect(html).toContain('>Resume<');
    expect(html).toContain('Working…');
    expect(html).toContain('Downloading · 10 MB/s · 9m 0s left');
    expect(html).toContain('2 encodes queued');
  });
});

describe('LibrariesPage', () => {
  const props = {
    libraryProfiles: { 1: profile },
    selectedLibraryId: 1,
    libraryDraft: { name: '', path: '/data/', enabled: true },
    libraryFormErrors: {},
    onSelectLibrary: noop,
  };

  it('lists what each library does next to the editor it is given', () => {
    const html = renderToStaticMarkup(
      <LibrariesPage {...props} libraryStates={[{ library, state: 'Active', queue: 4 }]}>
        <p>editor here</p>
      </LibrariesPage>,
    );
    expect(html).toContain('Disable Movies');
    expect(html).toContain('Encode to 1080p HEVC · downloads on · English audio');
    expect(html).toContain('4 in queue');
    expect(html).toContain('editor here');
  });

  it('opens on the add form when there is no library yet', () => {
    const html = renderToStaticMarkup(<LibrariesPage {...props} libraryStates={[]}><p>editor here</p></LibrariesPage>);
    expect(html).toContain('Add your first library');
    expect(html).toContain('placeholder="My Movies"');
    expect(html).not.toContain('editor here');
  });
});

describe('LibraryProfileEditor', () => {
  const render = (props) => renderToStaticMarkup(
    <LibraryProfileEditor
      details={library}
      runtimeState="Active"
      profileDraft={profile}
      profileOverview={{ items: [{ label: 'Codec', value: 'HEVC' }], warnings: [] }}
      availableEncodersByCodec={{ hevc: ['hevc_qsv'] }}
      plexSettings={{ enabled: true }}
      plexLibraries={[]}
      {...props}
    />,
  );

  it('asks for a selection when there is none', () => {
    expect(renderToStaticMarkup(<LibraryProfileEditor />)).toContain('Select a library');
  });

  it('shows every section in processing order, with the language in its own section', () => {
    const html = render({ dirty: true });
    const headings = [...html.matchAll(/<h3 id="[^"]*"[^>]*>([^<]*)<\/h3>/g)].map((match) => match[1]);
    expect(headings).toEqual(['Library', 'What to process', 'Encoding', 'Audio &amp; language', 'Downloads', 'Output', 'Integrations']);
    expect(html.indexOf('Audio Language')).toBeGreaterThan(html.indexOf('id="profile-section-audio"'));
    expect(html).toContain('applies to both encodes and downloads');
    expect(html).toContain('Unsaved changes');
    expect(html).toContain('hevc_qsv');
    expect(html).toContain('Plex Library Section');
    expect(html).toContain('Download Timeout');
  });

  it('shows the preset the saved values amount to', () => {
    expect(render()).toContain('<option value="custom" selected="">Custom</option>');
    const balanced = { ...profile, speed_preset: 'medium', container: 'mkv', audio_mode: 'copy' };
    expect(render({ profileDraft: balanced })).toContain('<option value="balanced" selected="">');
  });

  it('shows errors next to the field, in the section list and by the Save button', () => {
    const html = render({ dirty: true, errors: { name: 'Library name is required.' } });
    expect(html).toContain('Library name is required.');
    expect(html).toContain('needs fixing');
    expect(html).toContain('Not saved. Fix the marked fields');
    expect(render({ dirty: true, saveError: 'Library path already exists' })).toContain('Not saved: Library path already exists');
  });
});

describe('Notifications', () => {
  const operation = { title: 'Library Scan: Movies', detail: 'Looking', progress: 40, tone: 'running' };

  it('lets the operation card be dismissed and hides it afterwards', () => {
    expect(renderToStaticMarkup(<Notifications operation={operation} toasts={[]} />)).toContain('Hide this card');
    expect(renderToStaticMarkup(<Notifications operation={{ ...operation, dismissed: true }} toasts={[]} />)).not.toContain('Library Scan');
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

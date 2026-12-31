import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';

import { PAGE_KEYS } from '../lib/appUtils';
import AppShell from './AppShell';
import { PinnedOperation, ToastStack } from './Notifications';

const noop = () => {};

function renderShell(props) {
  return renderToStaticMarkup(
    <AppShell activePage="jobs" onNavigate={noop} username="admin" onLogout={noop} connectionStatus="online" activeCount={2} queueCount={14} {...props}>
      <p>page body</p>
    </AppShell>,
  );
}

describe('AppShell', () => {
  it('links every page and marks only the active one, in both navigations', () => {
    const html = renderShell();
    for (const page of Object.keys(PAGE_KEYS)) {
      expect(html.match(new RegExp(`href="#${page}"`, 'g'))).toHaveLength(2);
    }
    const current = html.match(/<a [^>]*aria-current="page"[^>]*>/g);
    expect(current).toHaveLength(2);
    current.forEach((link) => expect(link).toContain('href="#jobs"'));
  });

  it('shows the page title, connection state, counts, user and content', () => {
    const html = renderShell();
    expect(html).toMatch(/<h1[^>]*>Jobs<\/h1>/);
    expect(html).toContain('Connection status: Live');
    expect(html).toContain('Active jobs: 2');
    expect(html).toContain('Queue items: 14');
    expect(html).toContain('admin');
    expect(html).toContain('page body');
    expect(html).not.toContain('Syncing');
  });

  it('accepts a page title and a refresh indicator', () => {
    const html = renderShell({ title: 'Movies', refreshing: true, connectionStatus: 'offline' });
    expect(html).toMatch(/<h1[^>]*>Movies<\/h1>/);
    expect(html).toContain('Syncing');
    expect(html).toContain('Offline');
  });
});

describe('notifications', () => {
  it('announces errors as alerts', () => {
    const html = renderToStaticMarkup(
      <ToastStack toasts={[{ id: 'a', tone: 'error', message: 'Broke' }, { id: 'b', tone: 'info', message: 'Fine' }]} onDismiss={noop} />,
    );
    expect(html.match(/role="alert"/g)).toHaveLength(1);
    expect(html).toContain('Broke');
  });

  it('renders the pinned operation only while there is one', () => {
    expect(renderToStaticMarkup(<PinnedOperation operation={null} />)).toBe('');
    expect(renderToStaticMarkup(
      <PinnedOperation operation={{ title: 'Library Scan', detail: 'Working', progress: 41.6, tone: 'running' }} />,
    )).toContain('42%');
  });
});

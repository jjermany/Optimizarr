import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, describe, expect, it, vi } from 'vitest';

import SettingsPage from './SettingsPage';
import { SETTINGS_SECTIONS } from './settings/sections';

const noop = () => {};
const props = {
  active: true,
  settings: {
    auto_discovery_enabled: true, discovery_method: 'watcher', discovery_interval_minutes: 60, scan_probe_workers: 2,
    workspace_root: '/cache', min_free_gb: 25, requeue_interrupted_jobs: true, cleanup_workspaces_on_startup: true,
    history_retention_days: 30, duplicate_cleanup_enabled: false, duplicate_cleanup_interval_hours: 24,
    qbt_strike_check_interval_seconds: 60, qbt_metadata_max_strikes: 3, qbt_stalled_max_strikes: 3,
    qbt_slow_min_speed_bps: 0, qbt_slow_max_strikes: 3, qbt_slow_ignore_private: true,
  },
  accountSettings: { username: 'admin', two_factor_enabled: false },
  notificationSettings: {
    email_enabled: false, smtp_host: '', smtp_port: 587, smtp_user: '', smtp_password: '', smtp_tls: true, from_email: '',
    to_emails: [], pushover_enabled: false, pushover_api_token: '', pushover_user_key: '', notify_on: { manual_interaction: true },
  },
  plexSettings: { enabled: false, host: 'http://plex', port: 32400, token: '********' },
  plexLibraries: [{ id: '1', name: 'Films', type: 'movie' }],
  prowlarrSettings: { enabled: true, host: 'http://prowlarr', api_key: '********' },
  qbtSettings: { enabled: true, host: 'http://qbt', port: 8080, username: '', password: '********', max_download_retries: 1, category: 'optimizarr', remove_completed: true },
  sabSettings: { enabled: false, host: 'http://sab', port: 8081, api_key: '********', max_download_retries: 10, category: 'optimizarr' },
  pushToast: noop,
};

function renderTab(tab, extra) {
  vi.stubGlobal('window', { location: { hash: `#settings/${tab}` } });
  return renderToStaticMarkup(<SettingsPage {...props} {...extra} />);
}

afterEach(() => vi.unstubAllGlobals());

describe('SettingsPage', () => {
  it('opens the tab named in the address, and General otherwise', () => {
    expect(renderTab('downloads')).toMatch(/<a [^>]*href="#settings\/downloads"[^>]*aria-current="page"/);
    expect(renderTab('unknown')).toMatch(/<a [^>]*href="#settings\/general"[^>]*aria-current="page"/);
  });

  it('gives every section on a tab exactly one save button', () => {
    for (const tab of ['general', 'downloads', 'notifications', 'integrations', 'account']) {
      const sections = Object.values(SETTINGS_SECTIONS).filter((section) => section.tab === tab);
      expect(renderTab(tab).match(/type="submit"/g)).toHaveLength(sections.length);
    }
  });

  it('orders Downloads as a download flows', () => {
    const html = renderTab('downloads');
    const order = ['Prowlarr Host', 'Enable qBittorrent', 'Enable SABnzbd', 'Remove completed', 'Metadata Strikes'].map((text) => html.indexOf(text));
    expect(order).toEqual([...order].sort((a, b) => a - b));
    expect(order[0]).toBeGreaterThan(-1);
  });

  it('does not offer settings that nothing acts on', () => {
    const html = renderTab('general');
    expect(html).toContain('Requeue Interrupted Jobs on Startup');
    expect(html).toContain('History Retention (days)');
    expect(html).not.toContain('Clean Up Workspaces on Startup');
    expect(html).not.toContain('Duplicate Cleanup');
  });

  it('labels the review trigger by what it is about', () => {
    const html = renderTab('notifications');
    expect(html).toContain('Download Needs Review');
    expect(html).not.toContain('Manual Interaction Needed');
  });

  it('says so when a client\'s settings could not be loaded', () => {
    expect(renderTab('downloads', { sabSettings: undefined })).toContain('could not be loaded');
  });

  it('offers to disable 2FA only when it is on', () => {
    expect(renderTab('account')).toContain('Enable 2FA');
    const html = renderTab('account', { accountSettings: { username: 'admin', two_factor_enabled: true } });
    expect(html).toContain('Disable 2FA');
    expect(html).not.toContain('TOTP Secret');
  });
});

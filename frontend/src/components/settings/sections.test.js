import { describe, expect, it } from 'vitest';

import {
  SETTINGS_SECTIONS,
  SETTINGS_TABS,
  dirtyTabs,
  discardSection,
  editSection,
  mergeSavedSection,
  sectionError,
  sectionFormValues,
  sectionPayload,
  settingsTabFromHash,
  settleSavedSection,
  visibleSectionValues,
} from './sections';

const qbt = {
  enabled: true, host: 'http://old', port: 8080, username: 'admin', password: '********',
  max_download_retries: 1, category: 'optimizarr', remove_completed: false,
};
const notifications = {
  email_enabled: true, smtp_host: 'smtp', smtp_port: 587, smtp_user: '', smtp_password: '', smtp_tls: true,
  from_email: 'a@b.c', to_emails: ['one@x.y', 'two@x.y'],
};

describe('unsaved settings edits', () => {
  it('survive a background refresh, while untouched sections take the new server values', () => {
    const drafts = editSection({}, 'qbittorrent', qbt, { host: 'http://typing' });
    const refreshed = { ...qbt, host: 'http://server', port: 9999, remove_completed: true };

    expect(visibleSectionValues('qbittorrent', refreshed, drafts)).toMatchObject({ host: 'http://typing', port: 8080 });
    expect(visibleSectionValues('seeding', refreshed, drafts)).toEqual({ remove_completed: true });
  });

  it('stay across several edits and end when the values are back where they started', () => {
    let drafts = editSection({}, 'qbittorrent', qbt, { host: 'http://a' });
    drafts = editSection(drafts, 'qbittorrent', { ...qbt, port: 1 }, { username: 'me' });
    expect(drafts.qbittorrent.values).toMatchObject({ host: 'http://a', username: 'me', port: 8080 });
    drafts = editSection(drafts, 'qbittorrent', qbt, { host: qbt.host, username: qbt.username });
    expect(drafts).toEqual({});
  });

  it('mark only their own tab, and can be discarded', () => {
    let drafts = editSection({}, 'qbittorrent', qbt, { port: 1 });
    drafts = editSection(drafts, 'email', notifications, { smtp_port: 25 });
    expect([...dirtyTabs(drafts)].sort()).toEqual(['downloads', 'notifications']);
    expect([...dirtyTabs(discardSection(drafts, 'email'))]).toEqual(['downloads']);
  });
});

describe('saving a section', () => {
  it('sends its own fields and nothing else', () => {
    const settings = Object.fromEntries(
      ['discovery', 'workspace', 'housekeeping', 'strikes'].flatMap((key) => SETTINGS_SECTIONS[key].fields).map((field) => [field, 1]),
    );
    const payload = sectionPayload('strikes', sectionFormValues('strikes', { ...settings, queue_sort: 'default' }));
    expect(Object.keys(payload).every((field) => field.startsWith('qbt_'))).toBe(true);
    expect(sectionPayload('seeding', sectionFormValues('seeding', qbt))).toEqual({ remove_completed: false });
  });

  it('never lists a field in two sections', () => {
    const owned = Object.values(SETTINGS_SECTIONS).flatMap(({ source, fields }) => fields.map((field) => `${source}.${field}`));
    expect(new Set(owned).size).toBe(owned.length);
  });

  it('keeps what was typed while the save was on its way', () => {
    const submitted = editSection({}, 'qbittorrent', qbt, { host: 'http://new', password: 'secret' });
    const values = submitted.qbittorrent.values;
    const saved = { ...qbt, host: 'http://new' };

    expect(settleSavedSection(submitted, 'qbittorrent', values, saved)).toEqual({});

    const typedMore = editSection(submitted, 'qbittorrent', qbt, { category: 'films' });
    const settled = settleSavedSection(typedMore, 'qbittorrent', values, saved);
    expect(settled.qbittorrent.values).toMatchObject({ host: 'http://new', category: 'films', password: '********' });
  });

  it('merges only its own fields into the server copy', () => {
    const merged = mergeSavedSection('seeding', { ...qbt, host: 'http://just-saved' }, { ...qbt, remove_completed: true });
    expect(merged).toMatchObject({ host: 'http://just-saved', remove_completed: true });
  });

  it('lets commas and new lines be typed into the recipients', () => {
    const drafts = editSection({}, 'email', notifications, { to_emails: 'one@x.y, two@x.y,' });
    expect(drafts.email.values.to_emails).toBe('one@x.y, two@x.y,');
    expect(sectionPayload('email', { ...drafts.email.values, to_emails: 'a@x.y,\n b@x.y,' }).to_emails).toEqual(['a@x.y', 'b@x.y']);
  });

  it('can save email fields before there is a mail server, but not turn email on', () => {
    const empty = { ...notifications, email_enabled: false, smtp_host: '' };
    const values = sectionFormValues('email', empty);
    expect(sectionPayload('email', values, empty)).not.toHaveProperty('smtp_host');
    expect(sectionPayload('email', { ...values, email_enabled: true }, empty)).toHaveProperty('smtp_host', '');
    expect(sectionPayload('email', values, notifications)).toHaveProperty('smtp_host', '');
  });

  it('refuses incomplete values', () => {
    const values = sectionFormValues('qbittorrent', qbt);
    expect(sectionError('qbittorrent', values)).toBeNull();
    expect(sectionError('qbittorrent', { ...values, port: '' })).toBe('qBittorrent port must be a number.');
    expect(sectionError('qbittorrent', { ...values, category: ' ' })).toBe('qBittorrent category cannot be empty.');
  });

  it('checks a password change and sends only what changed', () => {
    const account = { username: 'admin', two_factor_enabled: false };
    const values = sectionFormValues('signin', account);
    expect(sectionError('signin', { ...values, newPassword: 'x' })).toBe('Current password is required.');
    const change = { ...values, currentPassword: 'old', newPassword: 'long enough password' };
    expect(sectionError('signin', change)).toBe('New password confirmation does not match.');
    expect(sectionError('signin', { ...change, newPassword: 'short', confirmNewPassword: 'short' })).toBe('New password must be at least 12 characters.');
    expect(sectionError('signin', { ...change, confirmNewPassword: change.newPassword })).toBeNull();
    expect(sectionPayload('signin', change, account)).toEqual({ current_password: 'old', new_password: 'long enough password' });
    expect(sectionPayload('signin', { ...values, currentPassword: 'old', username: ' me ' }, account)).toEqual({ current_password: 'old', username: 'me' });
  });
});

describe('settings tab in the address', () => {
  it('reads known tabs only', () => {
    for (const { key } of SETTINGS_TABS) expect(settingsTabFromHash(`#settings/${key}`)).toBe(key);
    for (const hash of ['', '#settings', '#settings/nope', '#jobs/downloads']) expect(settingsTabFromHash(hash)).toBeNull();
  });
});

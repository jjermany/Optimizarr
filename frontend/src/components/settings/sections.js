import { findInvalidNumberField, settingsValuesEqual } from '../../lib/appUtils';

export const SETTINGS_TABS = [
  { key: 'general', label: 'General' },
  { key: 'downloads', label: 'Downloads' },
  { key: 'notifications', label: 'Notifications' },
  { key: 'integrations', label: 'Integrations' },
  { key: 'account', label: 'Account' },
];

function requireCategory(client) {
  return (values) => (String(values.category ?? '').trim() ? null : `${client} category cannot be empty.`);
}

function validateSignIn(values) {
  if (!values.currentPassword) return 'Current password is required.';
  if (!values.username.trim()) return 'Username is required.';
  if (values.newPassword && values.newPassword !== values.confirmNewPassword) return 'New password confirmation does not match.';
  if (values.newPassword && values.newPassword.length < 12) return 'New password must be at least 12 characters.';
  return null;
}

/*
  A section is one titled card with one Save button. `source` is the settings
  object its fields live in; several sections can share one, and each saves only
  the fields it lists.
    fields    names in the source object
    numbers   [field, label] pairs that must hold a number to be saved
    toForm    source object -> what the inputs hold (default: just the fields)
    toPayload what the inputs hold -> request body (default: as is)
*/
export const SETTINGS_SECTIONS = {
  discovery: {
    tab: 'general',
    source: 'general',
    saved: 'Discovery settings saved.',
    fields: ['auto_discovery_enabled', 'discovery_method', 'discovery_interval_minutes', 'scan_probe_workers'],
    numbers: [['discovery_interval_minutes', 'Discovery interval'], ['scan_probe_workers', 'Scan probe workers']],
  },
  workspace: {
    tab: 'general',
    source: 'general',
    saved: 'Workspace settings saved.',
    fields: ['workspace_root', 'min_free_gb', 'requeue_interrupted_jobs', 'cleanup_workspaces_on_startup'],
    numbers: [['min_free_gb', 'Minimum free disk']],
  },
  housekeeping: {
    tab: 'general',
    source: 'general',
    saved: 'Housekeeping settings saved.',
    fields: ['history_retention_days', 'duplicate_cleanup_enabled', 'duplicate_cleanup_interval_hours'],
    numbers: [['history_retention_days', 'History retention'], ['duplicate_cleanup_interval_hours', 'Duplicate cleanup interval']],
  },
  prowlarr: {
    tab: 'downloads',
    source: 'prowlarr',
    saved: 'Prowlarr settings saved.',
    fields: ['enabled', 'host', 'api_key'],
  },
  qbittorrent: {
    tab: 'downloads',
    source: 'qbittorrent',
    saved: 'qBittorrent settings saved.',
    fields: ['enabled', 'host', 'port', 'username', 'password', 'max_download_retries', 'category'],
    numbers: [['port', 'qBittorrent port'], ['max_download_retries', 'qBittorrent max download retries']],
    validate: requireCategory('qBittorrent'),
  },
  sabnzbd: {
    tab: 'downloads',
    source: 'sabnzbd',
    saved: 'SABnzbd settings saved.',
    fields: ['enabled', 'host', 'port', 'api_key', 'max_download_retries', 'category'],
    numbers: [['port', 'SABnzbd port'], ['max_download_retries', 'SABnzbd max download retries']],
    validate: requireCategory('SABnzbd'),
  },
  seeding: {
    tab: 'downloads',
    source: 'qbittorrent',
    saved: 'Finished torrent settings saved.',
    fields: ['remove_completed'],
  },
  strikes: {
    tab: 'downloads',
    source: 'general',
    saved: 'Stuck torrent rules saved.',
    fields: [
      'qbt_strike_check_interval_seconds',
      'qbt_metadata_max_strikes',
      'qbt_stalled_max_strikes',
      'qbt_slow_min_speed_bps',
      'qbt_slow_max_strikes',
      'qbt_slow_ignore_private',
    ],
    numbers: [
      ['qbt_strike_check_interval_seconds', 'Check interval'],
      ['qbt_metadata_max_strikes', 'Metadata strikes'],
      ['qbt_stalled_max_strikes', 'Stalled strikes'],
      ['qbt_slow_min_speed_bps', 'Slow speed'],
      ['qbt_slow_max_strikes', 'Slow strikes'],
    ],
  },
  triggers: {
    tab: 'notifications',
    source: 'notifications',
    saved: 'Notification triggers saved.',
    fields: ['notify_on'],
  },
  email: {
    tab: 'notifications',
    source: 'notifications',
    saved: 'Email settings saved.',
    fields: ['email_enabled', 'smtp_host', 'smtp_port', 'smtp_user', 'smtp_password', 'smtp_tls', 'from_email', 'to_emails'],
    numbers: [['smtp_port', 'SMTP port']],
    // Held as typed text; splitting on every keystroke would eat each new comma.
    toForm: (values) => ({ ...values, to_emails: (values.to_emails ?? []).join(', ') }),
    toPayload: ({ smtp_host: host, ...values }, server) => ({
      ...values,
      // The server refuses an empty host. With email off and no host set yet,
      // the other fields can still be saved.
      ...((host.trim() || values.email_enabled || server?.smtp_host) && { smtp_host: host }),
      to_emails: values.to_emails.split(/[\n,]/).map((item) => item.trim()).filter(Boolean),
    }),
  },
  pushover: {
    tab: 'notifications',
    source: 'notifications',
    saved: 'Pushover settings saved.',
    fields: ['pushover_enabled', 'pushover_api_token', 'pushover_user_key'],
  },
  plex: {
    tab: 'integrations',
    source: 'plex',
    saved: 'Plex settings saved.',
    fields: ['enabled', 'host', 'port', 'token'],
    numbers: [['port', 'Plex port']],
  },
  signin: {
    tab: 'account',
    source: 'account',
    saved: 'Account settings updated.',
    fields: ['username'],
    toForm: ({ username }) => ({ username: username ?? '', currentPassword: '', newPassword: '', confirmNewPassword: '' }),
    validate: validateSignIn,
    toPayload: (values, server) => ({
      current_password: values.currentPassword,
      ...(values.username.trim() !== server.username && { username: values.username.trim() }),
      ...(values.newPassword && { new_password: values.newPassword }),
    }),
  },
  // Saved by its own Enable / Disable button instead of a Save.
  twofactor: {
    tab: 'account',
    source: 'account',
    fields: [],
    toForm: () => ({ totpSecret: '', totpUri: '', totpCode: '', currentPassword: '' }),
  },
};

/** What the server's copy of a section looks like in its inputs. */
export function sectionFormValues(sectionKey, server) {
  const { fields, toForm } = SETTINGS_SECTIONS[sectionKey];
  const values = Object.fromEntries(fields.map((field) => [field, server?.[field]]));
  return toForm ? toForm(values) : values;
}

/*
  Unsaved edits live beside the server's values, never inside them, so a
  background refresh can replace the latter without touching the former.

  A draft is { base, values }: all of the section's fields as they were when
  editing began and as they are now. A section without unsaved edits has no
  draft and simply shows the server's values.
*/
export function visibleSectionValues(sectionKey, server, drafts) {
  return drafts[sectionKey]?.values ?? sectionFormValues(sectionKey, server);
}

function withDraft(drafts, sectionKey, draft) {
  const { [sectionKey]: _previous, ...others } = drafts;
  return settingsValuesEqual(draft.base, draft.values) ? others : { ...others, [sectionKey]: draft };
}

export function editSection(drafts, sectionKey, server, patch) {
  const base = drafts[sectionKey]?.base ?? sectionFormValues(sectionKey, server);
  const values = { ...(drafts[sectionKey]?.values ?? base), ...patch };
  return withDraft(drafts, sectionKey, { base, values });
}

export function discardSection(drafts, sectionKey) {
  const { [sectionKey]: _discarded, ...others } = drafts;
  return others;
}

/** After a save: drop what was saved, keep anything typed while it was on its way. */
export function settleSavedSection(drafts, sectionKey, submitted, savedServer) {
  const draft = drafts[sectionKey];
  if (!draft) return drafts;
  const base = sectionFormValues(sectionKey, savedServer);
  const values = Object.fromEntries(Object.entries(draft.values).map(([field, value]) => (
    [field, settingsValuesEqual(value, submitted[field]) ? base[field] : value]
  )));
  return withDraft(drafts, sectionKey, { base, values });
}

export function sectionError(sectionKey, values) {
  const { numbers = [], validate } = SETTINGS_SECTIONS[sectionKey];
  const invalidNumber = findInvalidNumberField(values, numbers);
  if (invalidNumber) return `${invalidNumber} must be a number.`;
  return validate?.(values) ?? null;
}

export function sectionPayload(sectionKey, values, server) {
  const { toPayload } = SETTINGS_SECTIONS[sectionKey];
  return toPayload ? toPayload(values, server) : values;
}

/** Only this section's fields, so a slow response cannot undo a neighbour's save. */
export function mergeSavedSection(sectionKey, server, updated) {
  const { fields } = SETTINGS_SECTIONS[sectionKey];
  return { ...server, ...Object.fromEntries(fields.map((field) => [field, updated[field]])) };
}

export function dirtyTabs(drafts) {
  return new Set(Object.keys(drafts).map((sectionKey) => SETTINGS_SECTIONS[sectionKey].tab));
}

/** The tab named by "#settings/<tab>", or null for any other hash. */
export function settingsTabFromHash(hash) {
  const [page, tab] = String(hash ?? '').replace(/^#/, '').split('/');
  return page === 'settings' && SETTINGS_TABS.some(({ key }) => key === tab) ? tab : null;
}

export function settingsTabHash(tab) {
  return `#settings/${tab}`;
}

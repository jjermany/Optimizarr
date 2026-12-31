import { memo, useEffect, useRef, useState } from 'react';

import {
  fetchPlexLibraries,
  sendTestNotification,
  testPlexConnection,
  testProwlarrConnection,
  testQBittorrentConnection,
  testSabnzbdConnection,
  updateAccountSettings,
  updateNotificationSettings,
  updatePlexSettings,
  updateProwlarrSettings,
  updateQBittorrentSettings,
  updateSabnzbdSettings,
  updateSettings,
} from '../api';
import useEventCallback from '../lib/useEventCallback';
import AccountTab from './settings/AccountTab';
import DownloadsTab from './settings/DownloadsTab';
import GeneralTab from './settings/GeneralTab';
import IntegrationsTab from './settings/IntegrationsTab';
import NotificationsTab from './settings/NotificationsTab';
import {
  SETTINGS_SECTIONS,
  SETTINGS_TABS,
  dirtyTabs,
  discardSection,
  editSection,
  mergeSavedSection,
  sectionError,
  sectionPayload,
  settingsTabFromHash,
  settingsTabHash,
  settleSavedSection,
  visibleSectionValues,
} from './settings/sections';
import { SectionCard } from './ui';

function SettingsTabs({ activeTab, unsavedTabs, onSelect }) {
  const activeLinkRef = useRef(null);

  useEffect(() => {
    const link = activeLinkRef.current;
    const strip = link?.closest('nav');
    if (strip) strip.scrollLeft = link.offsetLeft - (strip.clientWidth - link.offsetWidth) / 2;
  }, [activeTab]);

  return (
    <nav
      aria-label="Settings sections"
      className="sticky top-12 z-20 -mx-3 -mt-3 flex overflow-x-auto border-b border-line bg-page px-3 sm:-mx-4 sm:-mt-4 sm:px-4 lg:mx-0 lg:-mt-6 lg:px-0 lg:pt-2"
    >
      {SETTINGS_TABS.map(({ key, label }) => {
        const active = key === activeTab;
        return (
          <a
            key={key}
            ref={active ? activeLinkRef : undefined}
            href={settingsTabHash(key)}
            aria-current={active ? 'page' : undefined}
            onClick={(event) => {
              if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
              event.preventDefault();
              onSelect(key);
            }}
            className={`flex min-h-11 shrink-0 items-center gap-1.5 border-b-2 px-3 text-body font-medium -outline-offset-2 ${
              active ? 'border-accent text-accent' : 'border-transparent text-fg-secondary hover:text-fg'
            }`}
          >
            {label}
            {unsavedTabs.has(key) && (
              <span className="h-2 w-2 rounded-full bg-warning" title="Unsaved changes">
                <span className="sr-only">(unsaved changes)</span>
              </span>
            )}
          </a>
        );
      })}
    </nav>
  );
}

const CONNECTION_TESTS = {
  prowlarr: {
    run: testProwlarrConnection,
    success: (result) => `Prowlarr connected. Found ${result.indexer_count ?? 0} indexer(s).`,
    failure: 'Prowlarr connection failed.',
  },
  qbittorrent: {
    run: testQBittorrentConnection,
    success: (result) => `qBittorrent connected. Version: ${result.version ?? 'unknown'}.`,
    failure: 'qBittorrent connection failed.',
  },
  sabnzbd: {
    run: testSabnzbdConnection,
    success: (result) => `SABnzbd connected. Version: ${result.version ?? 'unknown'}.`,
    failure: 'SABnzbd connection failed.',
  },
  plex: {
    run: testPlexConnection,
    success: () => 'Plex connection successful.',
    failure: 'Plex connection failed.',
  },
  // These throw on failure instead of returning a result.
  email: {
    run: async () => { await sendTestNotification('email'); return { success: true }; },
    success: () => 'Queued a test email.',
    failure: 'Could not queue test email.',
  },
  pushover: {
    run: async () => { await sendTestNotification('pushover'); return { success: true }; },
    success: () => 'Queued a Pushover test notification.',
    failure: 'Could not queue Pushover test notification.',
  },
};

/**
 * The settings props hold what the server last said. Unsaved edits are kept
 * here, per section, on top of them (see settings/sections.js).
 */
function SettingsPage({
  active,
  settings,
  setSettings,
  accountSettings,
  setAccountSettings,
  notificationSettings,
  setNotificationSettings,
  plexSettings,
  setPlexSettings,
  plexLibraries,
  setPlexLibraries,
  prowlarrSettings,
  setProwlarrSettings,
  qbtSettings,
  setQbtSettings,
  sabSettings,
  setSabSettings,
  setAuthStatus,
  duplicateCleanupRunning,
  pushToast,
  onShowQrCode,
  onRecoveryRun,
  onCleanupRun,
  onOptimizedCleanupRun,
  onDuplicateOptimizedCleanupRun,
  onDirtyChange,
  onSaved,
}) {
  const [activeTab, setActiveTab] = useState(() => settingsTabFromHash(window.location.hash) ?? SETTINGS_TABS[0].key);
  const [drafts, setDrafts] = useState({});
  const [saving, setSaving] = useState({});
  const [saveResults, setSaveResults] = useState({});
  const [testing, setTesting] = useState({});
  const [testResults, setTestResults] = useState({});
  const [loadingPlexLibraries, setLoadingPlexLibraries] = useState(false);

  const sources = {
    general: { server: settings, setServer: setSettings, update: updateSettings },
    account: { server: accountSettings, setServer: setAccountSettings, update: updateAccountSettings },
    notifications: { server: notificationSettings, setServer: setNotificationSettings, update: updateNotificationSettings },
    plex: { server: plexSettings, setServer: setPlexSettings, update: updatePlexSettings },
    prowlarr: { server: prowlarrSettings, setServer: setProwlarrSettings, update: updateProwlarrSettings },
    qbittorrent: { server: qbtSettings, setServer: setQbtSettings, update: updateQBittorrentSettings },
    sabnzbd: { server: sabSettings, setServer: setSabSettings, update: updateSabnzbdSettings },
  };
  const sourceOf = (key) => sources[SETTINGS_SECTIONS[key].source];

  const unsavedTabs = dirtyTabs(drafts);
  const hasUnsavedSettings = unsavedTabs.size > 0;

  useEffect(() => {
    onDirtyChange?.(hasUnsavedSettings);
    return () => onDirtyChange?.(false);
  }, [hasUnsavedSettings, onDirtyChange]);

  function confirmLeavingTab() {
    if (!unsavedTabs.has(activeTab)) return true;
    const { label } = SETTINGS_TABS.find(({ key }) => key === activeTab);
    return window.confirm(`Leave ${label} with unsaved changes? Your edits will remain available until you reload Optimizarr.`);
  }

  function selectTab(tab) {
    if (tab === activeTab || !confirmLeavingTab()) return;
    setActiveTab(tab);
    window.location.hash = settingsTabHash(tab);
    window.scrollTo(0, 0);
  }

  // Follows Back/Forward and typed addresses, and completes a bare "#settings".
  const syncWithHash = useEventCallback(() => {
    if (window.location.hash.slice(1).split('/')[0] !== 'settings') return;
    const tab = settingsTabFromHash(window.location.hash);
    if (tab === activeTab) return;
    // Arriving from another page leaves no tab, so there is nothing to confirm.
    if (tab && (!active || confirmLeavingTab())) setActiveTab(tab);
    else window.history.replaceState(null, '', settingsTabHash(activeTab));
  });

  useEffect(() => {
    syncWithHash();
    window.addEventListener('hashchange', syncWithHash);
    return () => window.removeEventListener('hashchange', syncWithHash);
  }, [active, syncWithHash]);

  function edit(key, patch) {
    setDrafts((prev) => editSection(prev, key, sourceOf(key).server, patch));
    setSaveResults((prev) => ({ ...prev, [key]: null }));
    setTestResults((prev) => ({ ...prev, [key]: null }));
  }

  function discard(key) {
    setDrafts((prev) => discardSection(prev, key));
    setSaveResults((prev) => ({ ...prev, [key]: null }));
  }

  async function save(key) {
    if (saving[key]) return;
    const { server, setServer, update } = sourceOf(key);
    const values = visibleSectionValues(key, server, drafts);

    function fail(message) {
      pushToast(message, 'error');
      setSaveResults((prev) => ({ ...prev, [key]: { tone: 'error', message: `Not saved. ${message}` } }));
    }

    const error = sectionError(key, values);
    if (error) {
      fail(error);
      return;
    }

    setSaving((prev) => ({ ...prev, [key]: true }));
    setSaveResults((prev) => ({ ...prev, [key]: null }));
    try {
      const updated = await update(sectionPayload(key, values, server));
      onSaved?.();
      setServer((prev) => mergeSavedSection(key, prev, updated));
      setDrafts((prev) => settleSavedSection(prev, key, values, updated));
      if (key === 'signin') {
        setAuthStatus((prev) => ({ ...prev, username: updated.username, two_factor_enabled: updated.two_factor_enabled }));
      }
      pushToast(SETTINGS_SECTIONS[key].saved, 'success');
      setSaveResults((prev) => ({ ...prev, [key]: { tone: 'success', message: 'Saved.' } }));
    } catch (saveError) {
      fail(saveError.message || 'The server did not accept the change.');
    } finally {
      setSaving((prev) => ({ ...prev, [key]: false }));
    }
  }

  async function loadPlexLibraries() {
    setLoadingPlexLibraries(true);
    try {
      const sections = await fetchPlexLibraries();
      setPlexLibraries(sections ?? []);
    } catch (fetchError) {
      const message = fetchError.message || 'Could not fetch Plex library sections.';
      pushToast(message, 'error');
      setTestResults((prev) => ({ ...prev, plex: { tone: 'error', message } }));
    } finally {
      setLoadingPlexLibraries(false);
    }
  }

  async function runTest(key) {
    const { run, success, failure } = CONNECTION_TESTS[key];
    setTesting((prev) => ({ ...prev, [key]: true }));
    setTestResults((prev) => ({ ...prev, [key]: null }));
    let outcome;
    try {
      const result = await run();
      outcome = result?.success
        ? { tone: 'success', message: success(result), warning: result.warning }
        : { tone: 'error', message: result?.error || failure };
    } catch (testError) {
      outcome = { tone: 'error', message: testError.message || failure };
    }
    setTestResults((prev) => ({ ...prev, [key]: outcome }));
    pushToast(outcome.message, outcome.tone);
    if (outcome.warning) pushToast(outcome.warning, 'warn');
    if (key === 'plex' && outcome.tone === 'success') await loadPlexLibraries();
    setTesting((prev) => ({ ...prev, [key]: false }));
  }

  if (!(settings && accountSettings && notificationSettings && plexSettings)) {
    return (
      <SectionCard>
        <p className="text-body text-fg-secondary">Loading settings...</p>
      </SectionCard>
    );
  }

  const form = {
    available: (key) => Boolean(sourceOf(key).server),
    fields(key) {
      const values = visibleSectionValues(key, sourceOf(key).server, drafts);
      const bindTo = (prop, field) => ({ [prop]: values[field] ?? '', onChange: (value) => edit(key, { [field]: value }) });
      return {
        values,
        edit: (patch) => edit(key, patch),
        input: (field) => bindTo('value', field),
        bind: (field) => bindTo('checked', field),
      };
    },
    section: (key) => ({
      dirty: Boolean(drafts[key]),
      saving: Boolean(saving[key]),
      result: saveResults[key],
      setResult: (result) => setSaveResults((prev) => ({ ...prev, [key]: result })),
      onSave: () => save(key),
      onDiscard: () => discard(key),
    }),
    test: (key) => ({
      dirty: Boolean(drafts[key]),
      busy: Boolean(testing[key]),
      result: testResults[key],
      onTest: () => runTest(key),
    }),
  };

  return (
    <div className="space-y-4">
      <SettingsTabs activeTab={activeTab} unsavedTabs={unsavedTabs} onSelect={selectTab} />
      {activeTab === 'general' && (
        <GeneralTab
          form={form}
          duplicateCleanupRunning={duplicateCleanupRunning}
          onRecoveryRun={onRecoveryRun}
          onCleanupRun={onCleanupRun}
          onOptimizedCleanupRun={onOptimizedCleanupRun}
          onDuplicateOptimizedCleanupRun={onDuplicateOptimizedCleanupRun}
        />
      )}
      {activeTab === 'downloads' && <DownloadsTab form={form} />}
      {activeTab === 'notifications' && <NotificationsTab form={form} notificationSettings={notificationSettings} />}
      {activeTab === 'integrations' && (
        <IntegrationsTab
          form={form}
          plexLibraries={plexLibraries}
          loadingPlexLibraries={loadingPlexLibraries}
          onLoadPlexLibraries={loadPlexLibraries}
        />
      )}
      {activeTab === 'account' && (
        <AccountTab
          form={form}
          accountSettings={accountSettings}
          setAccountSettings={setAccountSettings}
          setAuthStatus={setAuthStatus}
          pushToast={pushToast}
          onShowQrCode={onShowQrCode}
          onSaved={onSaved}
        />
      )}
    </div>
  );
}

export default memo(SettingsPage);
